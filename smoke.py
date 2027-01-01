"""Decode three short slots with one connection and verify timestamp continuity."""

import subprocess
import tempfile
import time
from contextlib import closing
from pathlib import Path

import app
import filler
import manager
import playout

with tempfile.TemporaryDirectory() as tmp:
    media = str(Path(tmp) / "clip.mp4")
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=320x180:r=25",
            "-f",
            "lavfi",
            "-i",
            "anullsrc",
            "-t",
            "6",
            "-c:v",
            "libx264",
            "-c:a",
            "aac",
            media,
        ],
        check=True,
    )
    start = time.time()
    lineup = {
        "check": {
            "name": "Test Station",
            "filler": "ident",
            "branding": "full",
            "slots": [
                dict(
                    title="Test Pattern",
                    start=start + i * 3,
                    end=start + i * 3 + 3,
                    path=p,
                )
                for i, p in enumerate([None, media, None])
            ],
        }
    }
    manager.DATA = Path(tmp)
    with closing(manager.connect()) as db:
        playout.initialize(db)
        cfg = manager.settings(db)
        _, _, settings = playout.configuration(cfg, {}, filler.settings(db))
        app.snapshot = playout.publish(
            db, cfg, {"settings": settings}, lineup, lineup, {"check": "test"}, start
        )
    stream = app.stream("check")
    ts = bytearray()
    for block in stream:
        ts.extend(block)
        if time.time() - start > 8:
            break
    stream.close()
    for kind in ("v", "a"):
        result = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                kind,
                "-show_packets",
                "-show_entries",
                "packet=pts_time",
                "-of",
                "csv=p=0",
                "pipe:0",
            ],
            input=ts,
        )
        pts = [
            float(line.split(b",")[0])
            for line in result.splitlines()
            if line and line[0:1].isdigit()
        ]
        gaps = [b - a for a, b in zip(pts, pts[1:])]
        print(kind, len(pts), min(gaps), max(gaps))
        assert len(pts) > 150 and min(gaps) > 0 and max(gaps) < 0.7
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-xerror",
            "-i",
            "pipe:0",
            "-t",
            "7",
            "-f",
            "null",
            "-",
        ],
        input=ts,
        check=True,
    )
