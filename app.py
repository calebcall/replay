import logging
import re
import sqlite3
import subprocess
import threading
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from xml.etree import ElementTree as ET

import requests
from flask import Flask, Response, abort, render_template, request
from waitress import serve

import access
import blocks
import broadcast
import catalog_pool
import connections
import controls
import feed
import filler
import guide_sync
import integrations
import manager
import preferences
import progress
import title_lookup
from library import Library, coverage, playback, schedule_alternates
from lineup import DATA, Silo, channel_path, env

app = Flask(__name__)
access.register(app)
preferences.register(app)
controls.register(app)
integrations.register(app, controls.wake)
active_hours = 48
base = env.get("BASE_URL", "http://127.0.0.1:8787").rstrip("/")
snapshot = {}
problem = ""
notice = ""
updated = 0
catalog = {}
capacity = threading.BoundedSemaphore(4)


def xmltime(t):
    return datetime.fromtimestamp(t, UTC).strftime("%Y%m%d%H%M%S +0000")


def refresh():
    global snapshot, problem, notice, updated, active_hours, catalog
    DATA.mkdir(exist_ok=True, parents=True)
    while True:
        connections.snapshot()
        source = connections.get("XMLTV", "")
        if not source:
            snapshot, catalog, updated, problem = {}, {}, int(time.time()), ""
            notice = ""
            try:
                feed.clear()
            except (OSError, sqlite3.Error):
                logging.warning("Could not remove saved listings")
            progress.stop()
            controls.wake.wait()
            controls.wake.clear()
            continue
        interval = delay = 1800
        progress.start()
        try:
            with closing(manager.connect()) as db:
                cfg = manager.settings(db)
                rules = manager.load(db, "alternates", {})
                interval = manager.load(db, "refresh_seconds", interval)
            delay = interval
            forced = controls.force.is_set()
            controls.force.clear()
            progress.stage("Downloading the guide")
            failure = None
            try:
                fetched = feed.ensure(
                    source, min(interval, feed.RECHECK) if forced else interval
                )
                delay = fetched + interval - int(time.time())
            except Exception as exc:
                fetched = feed.fetched(source)
                if isinstance(exc, feed.RateLimited):
                    delay = exc.retry - int(time.time())
                if not fetched:
                    raise
                failure = exc
            delay = max(60, delay)
            warning = feed.problem(failure) if failure else ""
            if warning:
                logging.error("Guide download failed: %s", warning)
            progress.stage("Loading listings")
            now = int(time.time())
            result, available = feed.load(
                source, now, set(cfg["channels"]), cfg["hours"]
            )
            if connections.stale():
                continue
            catalog = available
            with closing(manager.connect()) as db:
                db.execute("BEGIN IMMEDIATE")
                if connections.stale() or manager.settings(db) != cfg:
                    db.rollback()
                    continue
                manager.save(
                    db,
                    "missing_channels",
                    sorted(set(cfg["channels"]) - catalog.keys()),
                )
            if not cfg["channels"]:
                with closing(manager.connect()) as db:
                    # Drop results from the previous lineup.
                    manager.save(
                        db,
                        "report",
                        dict(
                            healthy=False,
                            scan_valid=False,
                            selection=[],
                            updated=now,
                            proposals=[],
                            request_channels=[],
                        ),
                    )
                snapshot, updated, problem, notice = {}, now, "", warning
                progress.stop()
                controls.wake.wait(delay)
                controls.wake.clear()
                continue
            if not result:
                raise failure or ValueError("No valid upcoming slots")
            progress.stage("Matching your library")
            slots = [s for ch in result.values() for s in ch["slots"]]
            files = connections.get("MATCH_MODE", "files") == "files"
            silo = Library(Path("/media"), slots) if files else Silo()
            if not files:
                silo.pins.update(
                    {k: v["tmdb"] for k, v in cfg["mapping"].items() if "tmdb" in v}
                )
            failures = 0
            for s in slots:
                try:
                    silo.resolve(s)
                except requests.HTTPError as e:
                    if e.response.status_code not in (404, 409, 422):
                        raise
                    s["status"] = f"Silo {e.response.status_code}"
                    failures += 1
            managed = {}
            progress.stage("Finding substitutes")
            pool = catalog_pool.load(
                result, rules, fill_gaps=cfg["timing"] in ("bonus", "daily")
            )

            active_hours = cfg["hours"]
            with closing(manager.connect()) as db:
                filler.apply(result, filler.settings(db))
            library = silo if files else None
            if (
                not files
                and (
                    cfg["timing"] in ("daily", "bonus")
                    or any(
                        rules.get(k, broadcast.DEFAULT_RULE) != "off" for k in result
                    )
                )
                and all(Path("/media", d).is_dir() for d in ("Movies", "TVShows"))
            ):
                library = Library(Path("/media"), slots)
            timeline = None

            def select_alternates(imports):
                nonlocal timeline
                managed.update((item["id"], item) for item in imports)
                schedule_alternates(
                    result,
                    library,
                    rules,
                    snapshot,
                    int(time.time()),
                    pool,
                    managed.values(),
                )
                timeline = blocks.schedule(
                    result,
                    library,
                    cfg,
                    snapshot,
                    int(time.time()),
                    managed.values(),
                    catalog=pool,
                    rules=rules,
                )
                return [
                    s for ch in timeline.values() for s in ch["slots"] if s.get("bonus")
                ]

            with closing(manager.connect()) as db:
                proposals = manager.run(
                    db,
                    result,
                    cfg,
                    now,
                    not failures and not failure,
                    defer_requests=True,
                    previous=snapshot,
                    select_alternates=select_alternates,
                    fetched=fetched,
                    problem=warning,
                )
            if timeline is None:
                continue
            snapshot, updated, problem = timeline, int(time.time()), ""
            notice = warning
            if snapshot:
                guide_sync.enqueue()
            progress.stop()
            if proposals:
                try:
                    with closing(manager.connect()) as db:
                        title_lookup.scan(db, proposals, controls.wake)
                        if not controls.wake.is_set():
                            manager.automatic(db, cfg, int(time.time()), proposals)
                except Exception:
                    logging.exception("Could not process Replay requests")
        except Exception as exc:
            problem = feed.problem(exc)
            logging.error("Refresh failed: %s", problem)
            try:
                with closing(manager.connect()) as db:
                    db.execute("UPDATE jobs SET candidate=0")
                    report = manager.load(db, "report", {})
                    manager.save(
                        db,
                        "report",
                        dict(
                            report,
                            healthy=False,
                            scan_valid=False,
                            problem=problem,
                            failed_at=int(time.time()),
                        ),
                    )
            except Exception:
                logging.error("Cannot update scan status")
        progress.stop()
        deadline = time.monotonic() + delay
        while not controls.wake.wait(min(60, max(0, deadline - time.monotonic()))):
            if time.monotonic() >= deadline:
                break
            if snapshot and not problem:
                try:
                    with closing(manager.connect()) as db:
                        manager.poll_imports(
                            db, result, int(time.time()), select_alternates
                        )
                    if timeline is not snapshot and timeline:
                        snapshot = timeline
                        guide_sync.enqueue()
                except Exception:
                    logging.error("Unable to check pending imports")
        controls.wake.clear()


@app.get("/")
def home():
    now = int(time.time())
    with closing(manager.connect()) as db:
        cfg = manager.settings(db)
        report = manager.load(db, "report", {})
        jobs = db.execute("SELECT * FROM jobs ORDER BY id DESC").fetchall()
        rules = manager.load(db, "alternates", {})
    rows = []
    for key, ch in snapshot.items():
        slots = [s for s in ch["slots"] if s["end"] > now]

        def duration(s):
            return max(
                0, min(s["end"], now + active_hours * 3600) - max(now, s["start"])
            )

        rows.append(
            dict(
                key=key,
                route=channel_path(key),
                filler=ch.get("filler", "off"),
                branding=ch.get("branding", "none"),
                name=ch["name"],
                logo=ch.get("logo", ""),
                slots=slots,
                seconds=sum(map(duration, slots)),
                matched=sum(
                    duration(s) for s in slots if s["path"] and not s.get("bonus")
                ),
                playable=sum(duration(s) for s in slots if playback(s)["path"]),
            )
        )
    return render_template(
        "index.html",
        rows=rows,
        report=report,
        jobs=jobs,
        cfg=cfg,
        rules=rules,
        default_rule=broadcast.DEFAULT_RULE,
        playback=playback,
        admin=True,
        hours=active_hours,
        label=manager.label,
        proposals={
            (j["label"], j["season"], j["episode"]): j
            for j in report.get("proposals", [])
        },
        error=problem,
        notice=notice,
        needs_channels=bool(connections.get("XMLTV")) and not cfg["channels"],
        needs_provider=not connections.get("XMLTV"),
        base=base,
        auto=connections.get("XMLTV", "") and connections.get("AUTO_REQUEST") == "true",
        updated=updated,
        now=now,
    )


@app.get("/catalog.json")
def channels():
    return catalog


@app.post("/channels/add")
def add_channels():
    """Merge picker choices without submitting other edits on the Channels tab."""
    ids = set(request.form.getlist("channel_id"))
    with integrations.lock, closing(manager.connect()) as db:
        cfg = manager.settings(db)
        saved = cfg["channels"]
        if connections.stale() or request.form.get("original_channels") != ", ".join(
            saved
        ):
            abort(409)
        if not ids or any(
            not key.strip() or "," in key or key not in catalog for key in ids
        ):
            abort(400)
        if ids.issubset(saved):
            return {"channels": saved}
        new = dict(
            cfg,
            channels=sorted(ids.union(saved)),
            # Older lineups implicitly allowed requests for every saved channel.
            request_channels=cfg.get("request_channels", saved),
        )
        try:
            manager.save_channels(db, cfg, new, False, int(time.time()))
        except ValueError:
            abort(409)
    controls.wake.set()
    return {"channels": new["channels"]}


def channel_key(route):
    if route.startswith("~"):
        return next((k for k in snapshot if channel_path(k) == route), None)
    return route


@app.get("/preview/<key>/<int:start>.mp4")
def preview(key, start):
    key = channel_key(key)
    channel = snapshot.get(key, {})
    slot = next((s for s in channel.get("slots", []) if s["start"] == start), None)
    if not slot or not playback(slot)["path"]:
        abort(404)
    if not capacity.acquire(False):
        abort(503)
    try:
        duration = min(15, slot["end"] - slot["start"])
        seek = 0
        cmd = encoder(
            playback(slot)["path"],
            seek,
            min(duration, slot["end"] - start - seek),
            0,
            graphics=presentation(channel, slot),
        )
        del cmd[cmd.index("-re") : cmd.index("-re") + 3]
        cmd = cmd[: cmd.index("-output_ts_offset")] + [
            "-movflags",
            "frag_keyframe+empty_moov+default_base_moof",
            "-f",
            "mp4",
            "pipe:1",
        ]
        clip = subprocess.run(cmd, capture_output=True, timeout=30, check=True)
        return Response(
            clip.stdout, mimetype="video/mp4", headers={"Cache-Control": "no-store"}
        )
    except subprocess.SubprocessError:
        abort(503)
    finally:
        capacity.release()


def lineup_ready(current):
    # A successful empty refresh is valid. Keep signaling startup and feed failures.
    return bool(current) or (bool(updated) and not problem)


@app.get("/coverage.json")
def report():
    return {
        "updated": updated,
        "error": problem,
        "channels": coverage(snapshot, updated, active_hours),
    }, 200 if lineup_ready(snapshot) else 503


@app.get("/status.json")
def status():
    return (
        dict(
            progress.current,
            building=progress.building or controls.wake.is_set(),
            updated=updated,
            channels=len(snapshot),
            error=problem or notice,
            guide_sync=guide_sync.status(),
        ),
        200,
        {"Cache-Control": "no-store"},
    )


@app.post("/silo-guide/sync")
def sync_guide():
    if not guide_sync.target()[1]:
        abort(400, "Save a Silo guide source first.")
    if not snapshot or progress.building or controls.wake.is_set() or problem:
        abort(409, "Wait for a successful guide build before syncing.")
    guide_sync.enqueue()
    return {"queued": True}, 202


@app.get("/channels.m3u")
def playlist():
    current = snapshot
    if not lineup_ready(current):
        abort(503)
    lines = [f'#EXTM3U url-tvg="{base}/guide.xml"']
    for key, ch in current.items():
        lines += [
            f'#EXTINF:-1 tvg-id="{key}" group-title="Replay",{ch["name"]}',
            f"{base}/live/{channel_path(key)}.ts",
        ]
    return Response("\n".join(lines) + "\n", mimetype="audio/x-mpegurl")


@app.get("/guide.xml")
def guide():
    tv = ET.Element("tv")
    current = snapshot
    if not lineup_ready(current):
        abort(503)
    for key, ch in current.items():
        ET.SubElement(ET.SubElement(tv, "channel", id=key), "display-name").text = ch[
            "name"
        ]
    for key, ch in current.items():
        for s in ch["slots"]:
            p = ET.SubElement(
                tv,
                "programme",
                channel=key,
                start=xmltime(s["start"]),
                stop=xmltime(s["end"]),
            )
            s = playback(s)
            ET.SubElement(p, "title").text = (
                s["title"] if s["path"] or s.get("idle") else break_title(ch)
            )
            if s.get("bonus"):
                ET.SubElement(p, "desc").text = "Bonus"
            if s["path"] and s["season"]:
                ET.SubElement(
                    p, "episode-num", system="xmltv_ns"
                ).text = f"{s['season'] - 1}.{s['episode'] - 1}."
    return Response(
        ET.tostring(tv, encoding="utf-8", xml_declaration=True),
        mimetype="application/xml",
    )


def break_title(ch):
    if ch.get("filler") == "clips" and ch.get("clips"):
        return "Intermission"
    return "Station ID" if ch.get("filler", "off") != "off" else "Off air"


def presentation(channel, slot):
    upcoming = next(
        (
            playback(s)
            for s in channel["slots"]
            if s["start"] == slot["end"] and playback(s)["path"]
        ),
        None,
    )
    return broadcast.overlay(channel, playback(slot), upcoming)


def encoder(path, seek, duration, offset, ident=None, graphics=""):
    args = [
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        "-threads",
        "2",
        "-re",
        "-readrate_initial_burst",
        "0",
    ]
    audio = False
    if path:
        probe = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=index",
                "-of",
                "csv=p=0",
                path,
            ],
            capture_output=True,
            timeout=10,
        )
        audio = bool(probe.stdout.strip())
        args += ["-ss", f"{seek:.6f}", "-i", path]
        video = "scale=960:540:force_original_aspect_ratio=decrease,pad=960:540:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=25"
    else:
        args += ["-f", "lavfi", "-i", "color=c=0x141417:s=960x540:r=25"]
        video = "drawtext=text='REPLAY   /   OFF AIR':fontsize=36:fontcolor=white:x=(w-tw)/2:y=(h-th)/2"
        if ident:
            # Do not interpolate arbitrary XMLTV or channel text into FFmpeg syntax.
            name, upcoming = [re.sub(r"[^a-zA-Z0-9 ._-]", " ", t)[:34] for t in ident]
            video = (
                "drawbox=x=80:y=170:w=6:h=200:color=0xe8e8ec:t=fill,"
                "drawtext=text='REPLAY    /    INTERMISSION':fontsize=18:fontcolor=0xe8e8ec:x=116:y=175,"
                f"drawtext=text='{name}':fontsize=38:fontcolor=white:x=116:y=235,"
                f"drawtext=text='UP NEXT    {upcoming}':fontsize=22:fontcolor=0xa4a4ae:x=116:y=323"
            )
    if not audio:
        args += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
    return args + [
        "-map",
        "0:v:0",
        "-map",
        "0:a:0" if audio else "1:a:0",
        "-vf",
        video + graphics,
        "-af",
        "apad",
        "-shortest",
        "-t",
        f"{duration:.6f}",
        "-c:v",
        "libx264",
        "-threads",
        "2",
        "-preset",
        "veryfast",
        "-tune",
        "zerolatency",
        "-pix_fmt",
        "yuv420p",
        "-g",
        "50",
        "-c:a",
        "aac",
        "-ac",
        "2",
        "-ar",
        "48000",
        "-output_ts_offset",
        f"{offset:.6f}",
        "-mpegts_flags",
        "+initial_discontinuity",
        "-muxdelay",
        "0",
        "-f",
        "mpegts",
        "pipe:1",
    ]


def stream(key):
    origin = time.time()
    exhausted = None
    break_id = None
    tried = set()
    while True:
        channel = snapshot.get(key)
        if not channel:
            return
        now = time.time()
        slots = channel["slots"]
        slot = next((s for s in slots if s["end"] > now), None)
        active = slot and slot["start"] <= now
        end = (
            slot["end"]
            if active
            else min(now + 30, slot["start"] if slot else now + 30)
        )
        path = playback(slot)["path"] if active and slot["start"] != exhausted else None
        ident = None
        graphics = ""
        seek = 0
        if path:
            exhausted = slot["start"]
            seek = now - slot["start"]
            graphics = presentation(channel, slot)
        elif channel.get("filler", "off") != "off" and not (
            active and slot.get("block_end")
        ):
            token = (slot["start"] if slot else 0, bool(active))
            if token != break_id:
                tried.clear()
                break_id = token
            path = filler.next_clip(channel, token[0], end - now, tried)
            if path:
                tried.add(path)
            else:
                upcoming = next(
                    (
                        broadcast.label(playback(s))
                        for s in slots
                        if s["start"] > now and playback(s)["path"]
                    ),
                    "More programming",
                )
                ident = (channel["name"], upcoming)
        if end - now < 0.08:
            time.sleep(0.08)
            continue
        try:
            cmd = encoder(path, seek, end - now, now - origin, ident, graphics)
            with subprocess.Popen(cmd, stdout=subprocess.PIPE) as proc:
                try:
                    while chunk := proc.stdout.read1(32768):
                        yield chunk
                finally:
                    if proc.poll() is None:
                        proc.kill()
                if proc.wait() and not path:
                    return
                # FFmpeg may finish a fraction early. Avoid a second encoder for that tail.
                remaining = end - time.time()
                if 0 < remaining < 0.8:
                    time.sleep(remaining)
                # Leave room for trailing AAC frames and the next encoder delay.
                time.sleep(0.08)
        except subprocess.TimeoutExpired:
            logging.warning("Media probe timed out")


@app.get("/live/<key>.ts")
def live(key):
    key = channel_key(key)
    if key not in snapshot:
        abort(404)
    if not capacity.acquire(False):
        abort(503)
    response = Response(
        stream(key), mimetype="video/mp2t", headers={"Cache-Control": "no-store"}
    )
    response.call_on_close(capacity.release)
    return response


if __name__ == "__main__":
    integrations.restore()
    access.restore_sessions(app)
    threading.Thread(target=guide_sync.run, daemon=True).start()
    threading.Thread(target=refresh, daemon=True).start()
    serve(
        app,
        host=env.get("HOST", "127.0.0.1"),
        port=int(env.get("HTTP_PORT", "8787")),
        threads=8,
    )
