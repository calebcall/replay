"""Local channel scheduling. Only the authenticated editor can browse media."""

import hashlib
import hmac
import json
import math
import os
import random
import re
import subprocess
import time
import uuid
from contextlib import closing
from pathlib import Path

from flask import abort, render_template, request

import manager
from library import EPISODE, VIDEO, YEAR
from lineup import DATA, ROOT


def roots():
    return {
        "TVShows": ROOT / "TVShows",
        "Movies": ROOT / "Movies",
        "Filler": (DATA / "filler").absolute(),
    }


def resolve(ref):
    folder, _, tail = ref.partition("/")
    root = roots()[folder]
    path = root / tail
    if (
        not tail
        or tail.startswith(("/", "rewind-", "."))
        or not path.is_relative_to(root)
        or path.resolve() != path.absolute()
        or ".." in path.parts
    ):
        raise ValueError("Invalid library selection")
    return path


def playable(path):
    return (
        path.suffix.lower() in VIDEO
        and not path.is_symlink()
        and path.is_file()
        and not re.search(r"(?i)\b(sample|trailer|featurette)\b", path.stem)
    )


def folders():
    items = []
    for group, root in roots().items():
        if not root.is_dir():
            continue
        with os.scandir(root) as entries:
            for f in entries:
                if f.name.startswith((".", "rewind-")) or f.is_symlink():
                    continue
                if f.is_dir() or Path(f.name).suffix.lower() in VIDEO:
                    items.append(
                        dict(
                            ref=group + "/" + f.name,
                            name=Path(f.name).stem if f.is_file() else f.name,
                            group=group,
                        )
                    )
    return sorted(items, key=lambda i: i["name"].casefold())


def describe(ref):
    group, folder, *_ = ref.split("/")
    path = resolve(ref)
    if not playable(path):
        raise ValueError("Media unavailable")
    tv = group == "TVShows"
    match = EPISODE.search(path.stem) if tv else None
    if tv and not match:
        raise ValueError("No episode number")
    title = folder if "/" in ref.split("/", 1)[1] else path.stem
    year = YEAR.search(title, 1)
    if year and not tv:
        title = title[: year.start()].rstrip(" .-([")
    title = re.split(r"\s+[\[{]", title)[0].replace(".", " ").strip() or path.stem
    return dict(
        ref=ref,
        title=title,
        kind="series" if tv else "movie",
        season=int(match[1]) if match else 0,
        episode=int(match[2]) if match else 0,
        year=int(year[1]) if year and not tv else 0,
    )


def browse(ref):
    if ref.count("/") != 1:
        raise ValueError("Select a title")
    folder = resolve(ref)
    items = []
    for path in folder.rglob("*") if folder.is_dir() else [folder]:
        if not playable(path):
            continue
        try:
            items.append(
                describe(
                    ref if path == folder else ref + "/" + str(path.relative_to(folder))
                )
            )
        except ValueError:
            continue
    return sorted(items, key=lambda i: (i["season"], i["episode"], i["ref"]))


def measure(db, ref):
    item = describe(ref)
    path = resolve(ref)
    stat = path.stat()
    key = hashlib.sha256(ref.encode()).hexdigest()
    stamp = f"{stat.st_size}:{stat.st_mtime_ns}"
    cache = manager.load(db, "duration:" + key, {})
    if cache.get("stamp") != stamp:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=index:format=duration",
                "-of",
                "csv=p=0",
                str(path),
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        lines = result.stdout.strip().splitlines()
        if len(lines) < 2:
            raise ValueError("No video track")
        length = math.ceil(float(lines[-1]))
        if not 1 <= length <= 86400:
            raise ValueError("Unsupported runtime")
        cache = dict(stamp=stamp, seconds=length)
        db.execute(
            "INSERT OR REPLACE INTO settings VALUES(?,?)",
            ("duration:" + key, json.dumps(cache)),
        )
    return dict(item, seconds=cache["seconds"])


def programme(spec, now, hours):
    ordered = spec["items"].copy()
    if spec["shuffle"]:
        random.Random(spec["seed"]).shuffle(ordered)
    gap = spec["gap"]
    period = sum(i["seconds"] + gap for i in ordered)
    t = now - (now - spec["anchor"]) % period
    slots = []
    available = {}
    while t < now + hours * 3600:
        for item in ordered:
            cut = t + item["seconds"]
            end = cut + gap
            if end > now and t < now + hours * 3600:
                ref = item["ref"]
                if ref not in available:
                    try:
                        path = resolve(ref)
                        available[ref] = str(path) if playable(path) else None
                    except (OSError, ValueError):
                        available[ref] = None
                path = available[ref]
                slots.append(
                    dict(
                        item,
                        start=t,
                        end=end,
                        cut=cut,
                        path=path,
                        status="Ready" if path else "File unavailable",
                    )
                )
            t = end
    return dict(name=spec["name"], slots=slots, custom=True)


def compose(lineup, settings, now, hours):
    result = {k: dict(ch) for k, ch in lineup.items()}
    for key, spec in settings.get("channels", {}).items():
        if spec["enabled"] and key not in result:
            result[key] = programme(spec, now, hours)
    for key, ch in result.items():
        mode = settings.get("fill", {}).get(key, "off")
        if mode == "clips":
            paths = []
            for ref in settings.get("clips", []):
                try:
                    path = resolve(ref)
                    if playable(path):
                        paths.append(str(path))
                except (OSError, ValueError):
                    continue
            ch["clips"] = paths
        ch["filler"] = mode
    return result


def edit(db, data, stations):
    action = data["action"]
    if action == "browse":
        return dict(items=browse(data["ref"]))
    if action == "probe":
        result = measure(db, data["ref"])
        db.commit()
        return result
    if action == "list":
        return dict(
            settings=manager.load(db, "studio", {}),
            folders=folders(),
            stations=stations,
        )
    db.execute("BEGIN IMMEDIATE")
    state = manager.load(db, "studio", {})
    channels = state.setdefault("channels", {})
    fills = state.setdefault("fill", {})
    key = data.get("key", "")
    if data.get("version", 0) != state.get("version", 0):
        abort(409, "Settings changed. Reopen Studio.")
    if action == "clips":
        refs = data["refs"]
        if len(refs) > 40 or any(not r.startswith("Filler/") for r in refs):
            raise ValueError("Invalid filler list")
        state["clips"] = [measure(db, r)["ref"] for r in refs]
    elif action == "delete" and key in channels:
        del channels[key]
        fills.pop(key, None)
    elif action in ("save", "fill"):
        mode = data["fill"]
        if mode not in ("off", "ident", "clips"):
            raise ValueError("Unknown filler")
        if action == "fill":
            if key not in stations:
                raise ValueError("Unknown station")
        else:
            if key and key not in channels:
                raise ValueError("Unknown channel")
            name = data["name"].strip()
            if (
                not 1 <= len(name) <= 60
                or not name.isprintable()
                or any(c in name for c in '<>"#')
            ):
                raise ValueError("Check channel name")
            if not key and len(channels) >= 20:
                raise ValueError("Channel limit reached")
            if not 1 <= len(data["refs"]) <= 500:
                raise ValueError("Choose 1 to 500 items")
            items = [measure(db, r) for r in data["refs"]]
            if any(i["seconds"] < 60 or i["ref"].startswith("Filler/") for i in items):
                raise ValueError("Programmes must be at least one minute long")
            gap = int(data["gap"])
            if gap not in (0, 15, 30, 60, 120, 300):
                raise ValueError("Invalid break")
            key = key or "custom-" + uuid.uuid4().hex[:12]
            old = channels.get(key, {})
            spec = dict(
                name=name,
                items=items,
                gap=gap,
                shuffle=bool(data["shuffle"]),
                enabled=bool(data["enabled"]),
            )
            if any(spec[k] != old.get(k) for k in ("items", "gap", "shuffle")):
                spec.update(anchor=int(time.time()), seed=uuid.uuid4().hex)
            else:
                spec.update(anchor=old["anchor"], seed=old["seed"])
            channels[key] = spec
        fills[key] = mode
    else:
        raise ValueError("Unknown action")
    state["version"] = state.get("version", 0) + 1
    manager.save(db, "studio", state)
    return dict(settings=state, key=key)


def register(app, stations, apply):
    @app.route("/studio", methods=["GET", "POST"])
    def studio():
        if request.method == "GET":
            return render_template("studio.html")
        digest = os.getenv("ADMIN_SHA256", "")
        if not digest or not hmac.compare_digest(
            digest,
            hashlib.sha256(
                request.headers.get("X-Rewind-Key", "").encode()
            ).hexdigest(),
        ):
            abort(403)
        data = request.get_json()
        try:
            with closing(manager.connect()) as db:
                result = edit(db, data, stations())
        except (
            KeyError,
            TypeError,
            AttributeError,
            ValueError,
            OSError,
            subprocess.SubprocessError,
        ):
            return {
                "error": "Check the selected media, runtime and channel settings."
            }, 400
        if data["action"] in ("save", "fill", "clips", "delete"):
            apply()
        return result, 200, {"Cache-Control": "no-store"}
