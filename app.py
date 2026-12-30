import logging
import subprocess
import threading
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from xml.etree import ElementTree as ET

import requests
from flask import Flask, Response, abort, render_template
from waitress import serve

import controls
import manager
from library import Library, coverage
from lineup import DATA, SOURCE, Silo, env, parse, read_feed

app = Flask(__name__)
controls.register(app)
active_hours = 48
base = env.get("BASE_URL", "http://127.0.0.1:8787").rstrip("/")
snapshot = {}
problem = ""
updated = 0
capacity = threading.BoundedSemaphore(4)


def xmltime(t):
    return datetime.fromtimestamp(t, UTC).strftime("%Y%m%d%H%M%S +0000")


def demo(now):
    path = DATA / "sample.mp4"
    if not path.exists():
        tmp = DATA / "sample.tmp.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=640x360:rate=25",
                "-vf",
                "drawtext=text='REWIND   /   TEST SIGNAL':fontsize=24:fontcolor=white:box=1:boxcolor=black:boxborderw=12:x=32:y=h-60",
                "-t",
                "60",
                "-c:v",
                "libx264",
                "-threads",
                "2",
                "-preset",
                "veryfast",
                str(tmp),
            ],
            check=True,
        )
        tmp.replace(path)
    tv = ET.Element("tv")
    for key, name in [("signal", "Signal Lab"), ("relay", "Relay Two")]:
        ET.SubElement(ET.SubElement(tv, "channel", id=key), "display-name").text = name
        for i in range(12):
            start = now // 60 * 60 + i * 60
            p = ET.SubElement(
                tv,
                "programme",
                channel=key,
                start=xmltime(start),
                stop=xmltime(start + 60),
            )
            ET.SubElement(p, "title").text = (
                "Signal Test"
                if key == "signal" or start // 60 % 2
                else "Missing Sample"
            )
            ET.SubElement(
                p, "episode-num", system="xmltv_ns"
            ).text = f"0.{start // 60 % 12}."
    result = parse(tv, now, set())
    for ch in result.values():
        for s in ch["slots"]:
            if s["title"] == "Signal Test":
                s.update(path=str(path), status="Ready")
            else:
                s["status"] = "Proposed"
    return result


def refresh():
    global snapshot, problem, updated, active_hours
    DATA.mkdir(exist_ok=True, parents=True)
    while True:
        try:
            now = int(time.time())
            if SOURCE:
                with closing(manager.connect()) as db:
                    cfg = manager.settings(db)
                result = parse(
                    read_feed(SOURCE), now, set(cfg["channels"]), cfg["hours"]
                )
                if not result:
                    raise ValueError("No valid upcoming slots")
                slots = [s for ch in result.values() for s in ch["slots"]]
                files = env.get("MATCH_MODE") == "files"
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
                with closing(manager.connect()) as db:
                    manager.run(db, result, cfg, now, not failures)
                active_hours = cfg["hours"]
            else:
                result = demo(now)
            snapshot, updated, problem = result, int(time.time()), ""
        except Exception as exc:
            problem = type(exc).__name__
            if isinstance(exc, requests.HTTPError):
                problem += f" {exc.response.status_code}"
            if isinstance(exc, KeyError):
                problem += " " + str(exc)[:50]
            logging.error("Refresh failed: %s", problem)
            try:
                with closing(manager.connect()) as db:
                    db.execute("UPDATE jobs SET candidate=0")
                    report = manager.load(db, "report", {})
                    manager.save(db, "report", dict(report, healthy=False))
            except Exception:
                logging.error("Cannot update scan status")
        interval = max(60, int(env.get("REFRESH_SECONDS", "1800"))) if SOURCE else 60
        deadline = time.monotonic() + interval
        while not controls.wake.wait(min(60, max(0, deadline - time.monotonic()))):
            if time.monotonic() >= deadline:
                break
            if SOURCE and snapshot and not problem:
                try:
                    with closing(manager.connect()) as db:
                        manager.poll_imports(db, snapshot, int(time.time()))
                except Exception:
                    logging.error("Unable to check pending imports")
        controls.wake.clear()


@app.get("/")
def home():
    return render_template(
        "index.html",
        lineup=snapshot,
        files=env.get("MATCH_MODE") == "files",
        error=problem,
        demo=not SOURCE,
        base=base,
        auto=SOURCE and env.get("AUTO_REQUEST") == "true",
        updated=updated,
        now=time.time(),
    )


@app.get("/coverage.json")
def report():
    return {
        "updated": updated,
        "error": problem,
        "channels": coverage(snapshot, updated, active_hours),
    }, 200 if snapshot else 503


@app.get("/channels.m3u")
def playlist():
    if not snapshot:
        abort(503)
    lines = [f'#EXTM3U url-tvg="{base}/guide.xml"']
    for key, ch in snapshot.items():
        lines += [
            f'#EXTINF:-1 tvg-id="{key}" group-title="Rewind",{ch["name"]}',
            f"{base}/live/{key}.ts",
        ]
    return Response("\n".join(lines) + "\n", mimetype="audio/x-mpegurl")


@app.get("/guide.xml")
def guide():
    tv = ET.Element("tv")
    current = snapshot
    if not current:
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
            ET.SubElement(p, "title").text = s["title"] if s["path"] else "Off air"
            if s["path"] and s["season"]:
                ET.SubElement(
                    p, "episode-num", system="xmltv_ns"
                ).text = f"{s['season'] - 1}.{s['episode'] - 1}."
    return Response(
        ET.tostring(tv, encoding="utf-8", xml_declaration=True),
        mimetype="application/xml",
    )


def encoder(path, seek, duration, offset):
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
        args += ["-f", "lavfi", "-i", "color=c=0x101e33:s=960x540:r=25"]
        video = "drawtext=text='REWIND   /   OFF AIR':fontsize=36:fontcolor=white:x=(w-tw)/2:y=(h-th)/2"
    if not audio:
        args += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
    return args + [
        "-map",
        "0:v:0",
        "-map",
        "0:a:0" if audio else "1:a:0",
        "-vf",
        video,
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
    while key in snapshot:
        now = time.time()
        slot = next((s for s in snapshot[key]["slots"] if s["end"] > now), None)
        active = slot and slot["start"] <= now
        end = (
            slot["end"]
            if active
            else min(now + 30, slot["start"] if slot else now + 30)
        )
        path = slot["path"] if active and slot["start"] != exhausted else None
        if path:
            exhausted = slot["start"]
        if end - now < 0.08:
            time.sleep(0.08)
            continue
        try:
            cmd = encoder(
                path, now - slot["start"] if path else 0, end - now, now - origin
            )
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
                time.sleep(0.14)
        except subprocess.TimeoutExpired:
            logging.warning("Media probe timed out")


@app.get("/live/<key>.ts")
def live(key):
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
    threading.Thread(target=refresh, daemon=True).start()
    serve(
        app,
        host=env.get("HOST", "127.0.0.1"),
        port=int(env.get("HTTP_PORT", "8787")),
        threads=8,
    )
