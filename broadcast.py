"""Runtime and editorial constraints for local broadcast substitutions."""

import os
import re
import subprocess
from functools import lru_cache

RATINGS = {
    "TVY": 0,
    "TVG": 0,
    "G": 0,
    "TVY7": 1,
    "TVY7FV": 1,
    "TVPG": 2,
    "PG": 2,
    "PG13": 3,
    "TV14": 3,
    "TVMA": 4,
    "R": 4,
    "NC17": 5,
}


def runtime(path):
    try:
        stat = os.stat(path)
        return _duration(path, stat.st_mtime_ns, stat.st_size)
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


@lru_cache(maxsize=1024)
def _duration(path, modified, size):
    value = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=nw=1:nk=1",
            path,
        ],
        timeout=5,
        stderr=subprocess.DEVNULL,
    )
    return float(value)


def rating(slot):
    return RATINGS.get(re.sub("[^A-Z0-9]", "", slot.get("rating", "").upper()))


def smart_choice(slot, episodes, pool, blocked, last, durations, current, recent=None):
    seconds = slot["end"] - slot["start"]
    limit = rating(slot)
    genres = set(slot.get("genres", []))
    candidates = []
    for item in episodes:
        if item["season"]:
            same = item["season"] == slot["season"]
            candidates.append(
                (0 if same else 1, 0, 0, item, "Same season" if same else "Same series")
            )
    for item in pool:
        shared = genres.intersection(item.get("genres", []))
        if (
            item["kind"] != slot["kind"]
            or not shared
            or item["title"].lower().startswith("live:")
        ):
            continue
        if limit is not None and rating(item) not in range(limit + 1):
            continue
        years = (
            abs(item["year"] - slot["year"]) if item["year"] and slot["year"] else 100
        )
        candidates.append(
            (
                2,
                -len(shared),
                years,
                item,
                "Shared genre · " + sorted(shared)[0].title(),
            )
        )
    best = None
    probes = 0
    for tier, overlap, years, item, reason in sorted(
        candidates, key=lambda c: (c[3]["path"] != current, *c[:3], c[3]["path"])
    ):
        path = item["path"]
        if path in blocked or (best and tier > best[0][0]):
            continue
        if path not in durations:
            if len(durations) >= 128 or probes >= 8:
                continue
            probes += 1
            durations[path] = runtime(path)
        length = durations[path]
        if not seconds * 0.60 <= length <= seconds:
            continue
        rank = (
            tier,
            overlap,
            (recent or {}).get(path, -1),
            item["title"] == last,
            years // 5,
            seconds - length,
            years,
            path,
        )
        choice = {k: item[k] for k in ("title", "season", "episode", "year", "path")}
        choice.update(reason=reason, runtime=length)
        if path == current:
            return choice
        if best is None or rank < best[0]:
            best = rank, choice
    return best and best[1]


def label(item):
    suffix = f"  S{item['season']} E{item['episode']}" if item.get("season") else ""
    return item["title"][:36] + suffix


def overlay(station, playing, upcoming):
    def safe(text):
        return re.sub(r"[^a-zA-Z0-9 ._-]", " ", text).strip()

    if station.get("branding", "none") == "none":
        return ""
    name = safe(station["name"])[:24]
    filters = [
        f"drawtext=text='{name}':fontsize=17:fontcolor=white@0.78:box=1:boxcolor=black@0.36:boxborderw=7:x=w-tw-35:y=28"
    ]
    if station["branding"] == "full":
        lines = [
            "drawbox=x=38:y=408:w=690:h=92:color=0x101e33@0.92:t=fill",
            "drawbox=x=38:y=408:w=5:h=92:color=0x76edc0:t=fill",
            "drawtext=text='NOW':fontsize=15:fontcolor=0x76edc0:x=62:y=428",
            f"drawtext=text='{safe(label(playing))}':fontsize=21:fontcolor=white:x=135:y=424",
            f"drawtext=text='{'NEXT' if upcoming else 'ON AIR'}':fontsize=15:fontcolor=0x76edc0:x=62:y=466",
            f"drawtext=text='{safe(label(upcoming)) if upcoming else name}':fontsize=18:fontcolor=0xb5c4da:x=135:y=462",
        ]
        filters.extend(line + ":enable='lt(t,6)'" for line in lines)
    return "," + ",".join(filters)
