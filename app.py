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
import media_paths
import playout
import preferences
import progress
import title_lookup
from library import Library, coverage, playback, schedule_alternates
from lineup import DATA, ROOT, Silo, channel_path, env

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


def restore():
    """Serve the latest compatible publication and resume its original deadline."""
    global snapshot, catalog, updated, active_hours, notice, problem
    connections.snapshot()
    source = connections.get("XMLTV", "")
    if not source:
        return 0
    now = int(time.time())
    with closing(manager.connect()) as db:
        playout.initialize(db)
        info = playout.state(db, source)
        if not info or not playout.valid(db, info, now):
            return 0
        cfg = manager.settings(db)
        rules = manager.load(db, "alternates", {})
        interval = manager.load(db, "refresh_seconds", 1800)
        _, _, settings = playout.configuration(cfg, rules, filler.settings(db))
        report = manager.load(db, "report", {})
        if not set(info["names"]).issubset(cfg["channels"]):
            return 0
        snapshot = playout.Published(info["names"])
        updated, active_hours = info["updated"], info["hours"]
        notice, problem = info["warning"], ""
        catalog = feed.catalog(source)
        fetched = feed.fetched(source)
        if (
            settings != info["settings"]
            or manager.load(db, "unpublished_import", False)
            or (cfg["channels"] and not report.get("scan_valid"))
            or fetched != info["fetched"]
            or not 0 <= now - fetched < interval
            or controls.force.is_set()
            or playout.pending_mounts(db, now)
        ):
            return 0
        if not feed.remote(source):
            stat = Path(source).stat()
            if info.get("local") != [stat.st_mtime_ns, stat.st_size]:
                return 0
        logging.info(
            "Restored %d channels from SQLite. Next refresh in %ds.",
            len(snapshot),
            fetched + interval - now,
        )
        return fetched + interval - now


class SiloUnavailable(Exception):
    """A transient failure while reading Silo during guide matching."""


def resolve_silo(matcher, slot, retries):
    # Only retry read-only matching. A request submission may already have succeeded.
    while True:
        try:
            matcher.resolve(slot)
            return
        except requests.exceptions.SSLError:
            raise
        except (requests.ConnectionError, requests.Timeout) as exc:
            delay = next(retries, None)
            if delay is None or connections.stale():
                raise SiloUnavailable from exc
            progress.stage(f"Waiting for Silo · retrying in {delay}s")
            time.sleep(delay)
            progress.stage("Matching your library")


def match_slots(result, prior, recheck, verify_missing, forced, result_mapping):
    """Compare guide fields before resolving titles. Reuse matching work across scans."""
    unresolved = []
    for key, ch in result.items():
        before = {s["start"]: s for s in prior.get(key, {}).get("slots", [])}
        for slot in ch["slots"]:
            old = before.get(slot["start"])
            if (
                not forced
                and old
                and all(
                    old.get(k) == v
                    for k, v in slot.items()
                    if k not in ("status", "path")
                )
                and (not recheck or old["status"] != "Managed")
                and old["status"] != "Check mount"
                and not old["status"].startswith("Silo ")
                and not (
                    (not old["path"] and verify_missing)
                    or (
                        recheck
                        and old["path"]
                        and not media_paths.readable(old["path"])
                    )
                )
            ):
                slot.update(old)
            else:
                for field in ("alternate", "body", "tmdb"):
                    slot.pop(field, None)
                slot.update(status="Unmatched", path=None)
                unresolved.append(slot)
    if not unresolved:
        return 0, None
    files = connections.get("MATCH_MODE", "files") == "files"
    matcher = Library(ROOT, unresolved) if files else Silo()
    if not files:
        matcher.pins.update(
            {k: v["tmdb"] for k, v in result_mapping.items() if "tmdb" in v}
        )
    failures = 0
    # Share the retry budget across the entire scan.
    retries = iter((5, 10, 15))
    for s in unresolved:
        if files:
            matcher.resolve(s)
            continue
        try:
            resolve_silo(matcher, s, retries)
        except requests.HTTPError as e:
            if e.response.status_code not in (404, 409, 422):
                raise
            s["status"] = f"Silo {e.response.status_code}"
            failures += 1
    # Reuse the file index if it covers all titles needed by the scheduler.
    return failures, matcher if files else None


def build_channels(result, keys, cfg, rules, clips, previous, imports, library=None):
    """Only channels whose inputs changed need substitution and block packing."""
    if not keys:
        return {}
    progress.stage("Finding substitutes")
    changed = {k: ch for k, ch in result.items() if k in keys}
    slots = [s for ch in changed.values() for s in ch["slots"]]
    pool = catalog_pool.load(
        changed, rules, fill_gaps=cfg["timing"] in ("bonus", "daily")
    )
    filler.apply(changed, clips)
    if cfg["timing"] in ("daily", "bonus") or any(
        rules.get(k, broadcast.DEFAULT_RULE) != "off" for k in changed
    ):
        if connections.get("MATCH_MODE", "files") == "files" or all(
            (ROOT / d).is_dir() for d in ("Movies", "TVShows")
        ):
            if library is None or not library.covers(slots):
                library = Library(ROOT, slots)
    ready = (
        s
        for key, ch in result.items()
        if key not in keys
        for s in ch["slots"]
        if s["path"] and s["status"] == "Ready"
    )
    now = int(time.time())
    schedule_alternates(
        changed, library, rules, previous, now, pool, imports, other_ready=ready
    )
    return blocks.schedule(
        changed, library, cfg, previous, now, imports, catalog=pool, rules=rules
    )


def needs_update(channel, old, now):
    if not old:
        return True
    before = [s for s in old["slots"] if s["end"] > now]

    # Alternatives are output, never part of the matching input.
    def inputs(slots):
        return [{k: v for k, v in s.items() if k != "alternate"} for s in slots]

    return (
        channel["name"] != old["name"]
        or channel.get("logo") != old.get("logo")
        or inputs(before) != inputs(channel["slots"])
    )


def refresh_once(source, interval):
    global snapshot, problem, notice, updated, active_hours, catalog
    with closing(manager.connect()) as db:
        playout.initialize(db)
        cfg = manager.settings(db)
        clips = filler.settings(db)
        rules = manager.load(db, "alternates", {})
        info = playout.state(db, source)
        existing = playout.inputs(db) if info else {}
    match, policies, settings = playout.configuration(cfg, rules, clips)
    forced = controls.force.is_set()
    controls.force.clear()
    progress.stage("Downloading the guide")
    failure = None
    try:
        fetched = feed.ensure(
            source, min(interval, feed.RECHECK) if forced else interval
        )
        deadline = fetched + interval
    except Exception as exc:
        fetched = feed.fetched(source)
        if not fetched:
            raise
        failure = exc
        deadline = (
            exc.retry if isinstance(exc, feed.RateLimited) else time.time() + interval
        )
    warning = feed.problem(failure) if failure else ""
    if warning:
        logging.error("Guide download failed: %s", warning)
    progress.stage("Loading listings")
    now = int(time.time())
    recheck = fetched != info.get("fetched")
    # A lineup edit should not slide every other channel's window forward.
    # A changed feed, explicit refresh or lookahead change reads the new window.
    reuse = {}
    if (
        not forced
        and not recheck
        and match == info.get("match")
        and info.get("hours") == cfg["hours"]
    ):
        for key in set(existing).intersection(cfg["channels"]):
            old = existing[key][0]
            slots = [dict(s) for s in old["slots"] if s["end"] > now]
            if slots:
                reuse[key] = dict(old, slots=slots)
    result, available = feed.load(
        source, now, set(cfg["channels"]) - reuse.keys(), cfg["hours"]
    )
    result.update(reuse)
    result = {key: result[key] for key in available if key in result}
    if connections.stale():
        return 0
    catalog = available
    prior = {k: v[0] for k, v in existing.items()}
    previous = dict(playout.Published(info["names"]).items()) if info else {}
    # Replay imports are checked every minute. Revisit external Silo misses
    # periodically, even when the listing itself has not changed.
    verify_missing = forced or (
        recheck
        and (
            connections.get("MATCH_MODE", "files") == "files"
            or fetched - info.get("verified", 0) >= interval
        )
    )
    with closing(manager.connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        if connections.stale() or manager.settings(db) != cfg:
            db.rollback()
            return 0
        manager.save(
            db, "missing_channels", sorted(set(cfg["channels"]) - catalog.keys())
        )
    if cfg["channels"] and not result:
        raise failure or ValueError("No valid upcoming slots")
    changed = {}
    proposals = None
    if result:
        progress.stage("Matching your library")
        failures, library = match_slots(
            result,
            prior if match == info.get("match") else {},
            recheck,
            verify_missing,
            forced,
            cfg["mapping"],
        )

        def select_alternates(imports):
            nonlocal changed
            keys = {
                key
                for key, ch in result.items()
                if forced
                or key not in previous
                or not previous[key]["slots"]
                or previous[key]["slots"][-1]["end"] <= now
                or needs_update(ch, prior.get(key), now)
                or policies[key] != existing[key][1]
            }
            changed = build_channels(
                result, keys, cfg, rules, clips, previous, imports, library
            )
            return [s for ch in changed.values() for s in ch["slots"] if s.get("bonus")]

        with closing(manager.connect()) as db:
            proposals = manager.run(
                db,
                result,
                cfg,
                now,
                not failures and not failure,
                defer_requests=True,
                previous=previous,
                select_alternates=select_alternates,
                fetched=fetched,
                problem=warning,
            )
    else:
        with closing(manager.connect()) as db:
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
    stamp = int(time.time())
    new = dict(
        source=playout.digest(source),
        settings=settings,
        match=match,
        updated=stamp,
        hours=cfg["hours"],
        warning=warning,
        fetched=fetched,
        verified=fetched if verify_missing else info.get("verified", 0),
        guide=cfg.get("silo_guide"),
    )
    if not feed.remote(source) and not failure:
        stat = Path(source).stat()
        new["local"] = [stat.st_mtime_ns, stat.st_size]
    with closing(manager.connect()) as db:
        published = playout.publish(db, cfg, new, result, changed, policies, stamp)
    if published is None:
        return 0
    snapshot, updated, active_hours, problem, notice = (
        published,
        stamp,
        cfg["hours"],
        "",
        warning,
    )
    logging.info("Published %d stations (%d rebuilt)", len(snapshot), len(changed))
    if snapshot and (
        changed or previous.keys() != result.keys() or info.get("guide") != new["guide"]
    ):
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
    return max(60, deadline - time.time())


def poll_imports(now):
    global snapshot
    with closing(manager.connect()) as db:
        cfg = manager.settings(db)
        info = playout.state(db, connections.get("XMLTV", ""))
        if not info or set(info["names"]) != set(snapshot):
            return
        if manager.load(db, "unpublished_import", False):
            controls.wake.set()
            return
        existing = {}
        result = {}
        changed = {}

        def load():
            existing.update(playout.inputs(db))
            result.update(
                {
                    k: dict(ch, slots=[dict(s) for s in ch["slots"] if s["end"] > now])
                    for k, (ch, _) in existing.items()
                }
            )
            return result

        def select(imports):
            titles = {job["title"].casefold() for job in imports}
            keys = {
                k
                for k, ch in result.items()
                if needs_update(ch, existing[k][0], now)
                or any(
                    s["title"].casefold() in titles and not s["path"]
                    for s in ch["slots"]
                )
            }
            if not keys:
                with db:
                    db.execute("DELETE FROM settings WHERE name='unpublished_import'")
                return
            rules = manager.load(db, "alternates", {})
            clips = filler.settings(db)
            if playout.configuration(cfg, rules, clips)[2] != info["settings"]:
                controls.wake.set()
                return
            previous = {k: snapshot[k] for k in keys}
            changed.update(
                build_channels(result, keys, cfg, rules, clips, previous, imports)
            )

        manager.poll_imports(db, load, now, select)
        if changed:
            policies = {k: v[1] for k, v in existing.items()}
            published = playout.publish(db, cfg, info, result, changed, policies, now)
            if published is not None:
                snapshot = published
                guide_sync.enqueue()


def wait_for_refresh(delay):
    deadline = time.monotonic() + delay
    cleanup = time.monotonic() + 3600
    while not controls.wake.wait(min(60, max(0, deadline - time.monotonic()))):
        if time.monotonic() >= deadline:
            break
        if snapshot and not problem:
            try:
                now = int(time.time())
                poll_imports(now)
                if time.monotonic() >= cleanup:
                    with closing(manager.connect()) as db, db:
                        playout.purge(db, now)
                    cleanup = time.monotonic() + 3600
            except Exception:
                logging.error("Unable to check pending imports")
    controls.wake.clear()


def startup():
    DATA.mkdir(exist_ok=True, parents=True)
    try:
        return restore()
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        logging.warning("Unable to restore saved guide")
        return 0


def refresh(delay=None):
    global snapshot, problem, notice, updated, catalog
    if delay is None:
        delay = startup()
    if delay:
        progress.stop()
        wait_for_refresh(delay)
    retry_delay = 60
    while True:
        connections.snapshot()
        source = connections.get("XMLTV", "")
        if not source:
            snapshot, catalog, updated, problem, notice = (
                {},
                {},
                int(time.time()),
                "",
                "",
            )
            try:
                feed.clear()
                with closing(manager.connect()) as db, db:
                    playout.initialize(db)
                    db.execute("DELETE FROM playout_channels")
                    db.execute("DELETE FROM playout_slots")
                    db.execute("DELETE FROM settings WHERE name='playout'")
            except (OSError, sqlite3.Error):
                logging.warning("Could not remove saved listings")
            progress.stop()
            controls.wake.wait()
            controls.wake.clear()
            continue
        delay = 1800
        progress.start()
        try:
            with closing(manager.connect()) as db:
                delay = manager.load(db, "refresh_seconds", delay)
            delay = refresh_once(source, delay)
            retry_delay = 60
        except Exception as exc:
            if isinstance(exc, SiloUnavailable):
                delay = min(delay, retry_delay)
                retry_delay = min(900, retry_delay * 2)
                problem = "Silo unavailable during matching, retrying automatically"
            else:
                problem = feed.problem(exc)
            logging.error("Refresh failed (%s): %s", type(exc).__name__, problem)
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
        wait_for_refresh(delay)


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
    current = snapshot
    channel = (
        (current.playing(key, start) or {})
        if isinstance(current, playout.Published)
        else current.get(key, {})
    )
    slot = next((s for s in channel.get("slots", []) if s["start"] == start), None)
    if not slot or not playback(slot)["path"]:
        abort(404)
    target = media_paths.readable(playback(slot)["path"])
    if not target:
        abort(404)
    if not capacity.acquire(False):
        abort(503)
    try:
        duration = min(15, slot["end"] - slot["start"])
        seek = 0
        cmd = encoder(
            str(target),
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
    names = (
        current.names
        if isinstance(current, playout.Published)
        else {k: ch["name"] for k, ch in current.items()}
    )
    for key, name in names.items():
        lines += [
            f'#EXTINF:-1 tvg-id="{key}" group-title="Replay",{name}',
            f"{base}/live/{channel_path(key)}.ts",
        ]
    return Response("\n".join(lines) + "\n", mimetype="audio/x-mpegurl")


@app.get("/guide.xml")
def guide():
    tv = ET.Element("tv")
    current = snapshot
    if not lineup_ready(current):
        abort(503)
    elements = []
    for key, ch in current.items():
        ET.SubElement(ET.SubElement(tv, "channel", id=key), "display-name").text = ch[
            "name"
        ]
        for s in ch["slots"]:
            p = ET.Element(
                "programme",
                channel=key,
                start=xmltime(s["start"]),
                stop=xmltime(s["end"]),
            )
            elements.append(p)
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
    tv.extend(elements)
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
        now = time.time()
        current = snapshot
        channel = (
            current.playing(key, now)
            if isinstance(current, playout.Published)
            else current.get(key)
        )
        if not channel:
            return
        slots = channel["slots"]
        slot = next((s for s in slots if s["end"] > now), None)
        active = slot and slot["start"] <= now
        end = (
            slot["end"]
            if active
            else min(now + 30, slot["start"] if slot else now + 30)
        )
        path = playback(slot)["path"] if active and slot["start"] != exhausted else None
        if path:
            target = media_paths.readable(path)
            path = str(target) if target else None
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
    threading.Thread(target=refresh, args=(startup(),), daemon=True).start()
    serve(
        app,
        host=env.get("HOST", "127.0.0.1"),
        port=int(env.get("HTTP_PORT", "8787")),
        threads=8,
    )
