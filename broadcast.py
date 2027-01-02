"""Runtime and editorial constraints for local broadcast substitutions."""

import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import media_paths
import runtimes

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

# Channels without a saved rule can use similar programming from the library.
DEFAULT_RULE = "smart"
# Guide genres that Sonarr and Radarr name differently.
GENRES = {"animated": {"animation"}, "crime drama": {"crime", "drama"}}

# Keep load on network shares modest.
PROBES = 4


def runtime(path):
    try:
        target = media_paths.readable(path)
        if not target:
            return 0
        path = str(target)
        stat = os.stat(path)
        known = runtimes.get(path, stat.st_mtime_ns, stat.st_size)
        if known is not None:
            return known
        value = _duration(path)
        runtimes.save(path, stat.st_mtime_ns, stat.st_size, value)
        return value
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def measure(paths, progress=None):
    """Read several runtimes at once. Later lookups use the saved values."""
    paths = list(dict.fromkeys(paths))
    if not paths:
        return
    if progress:
        progress(0, len(paths))
    with ThreadPoolExecutor(PROBES) as pool:
        tasks = [pool.submit(runtime, path) for path in paths]
        for done, _ in enumerate(as_completed(tasks), 1):
            if progress:
                progress(done, len(paths))


def _duration(path):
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
        # Parallel reads can take longer on a busy network share.
        timeout=15,
        stderr=subprocess.DEVNULL,
    )
    return float(value)


def rating(slot):
    return RATINGS.get(re.sub("[^A-Z0-9]", "", slot.get("rating", "").upper()))


def available(item):
    path = Path(item["path"])
    if not path.is_relative_to(item["root"]):
        return False
    target = media_paths.readable(path)
    try:
        return target is not None and target.stat().st_size == item["size"]
    except (OSError, RuntimeError):
        return False


def shared_genres(slot, item):
    if item["kind"] != slot["kind"] or item["title"].lower().startswith("live:"):
        return set()
    source = set(slot.get("genres", []))
    source.update(*(GENRES.get(genre, ()) for genre in list(source)))
    genres = set(item.get("genres", []))
    shared = source & genres
    # Sonarr groups sitcoms under comedy. Keep children's and animated shows
    # out of live-action sitcom blocks unless the guide calls for them.
    if "sitcom" in source:
        if (
            genres & {"animation", "children", "children's", "anime"} - source
            or rating(item) == 1
            or item.get("rating", "").replace("-", "").upper() == "TVY"
        ):
            return set()
        if "comedy" in genres:
            shared.add("comedy")
    limit = rating(slot)
    if limit is not None and rating(item) not in range(limit + 1):
        return set()
    return shared


def smart_choice(
    slot, episodes, pool, blocked, last, durations, current, recent=None, aired=None
):
    seconds = slot["end"] - slot["start"]
    candidates = []
    for item in episodes:
        if item["season"]:
            same = item["season"] == slot["season"]
            candidates.append(
                (0 if same else 1, 0, 0, item, "Same season" if same else "Same series")
            )
    for item in pool:
        shared = shared_genres(slot, item)
        if not shared:
            continue
        years = (
            abs(item["year"] - slot["year"]) if item["year"] and slot["year"] else 100
        )
        prefix = "Library" if "root" in item else "Shared genre"
        candidates.append(
            (2, -len(shared), years, item, prefix + " · " + sorted(shared)[0].title())
        )

    def priority(candidate):
        tier, overlap, years, item, _ = candidate
        path = item["path"]
        return (
            path != current,
            tier,
            (recent or {}).get(path, -1),
            item["title"] == last,
            (aired or {}).get(item["title"], -1),
            overlap,
            years // 5,
            years,
            path,
        )

    best = None
    best_group = None
    probes = 0
    for candidate in sorted(candidates, key=priority):
        tier, overlap, years, item, reason = candidate
        path = item["path"]
        order = priority(candidate)
        group = order[:-2]
        if best_group is not None and group > best_group:
            break
        if path in blocked:
            continue
        length = item.get("measured", 0)
        if length and not seconds * 0.60 <= length <= seconds:
            continue
        if not length:
            if "root" in item and not available(item):
                continue
            if path not in durations:
                if len(durations) >= 128 or probes >= 8:
                    continue
                probes += 1
                durations[path] = runtime(path)
            length = durations[path]
        if not seconds * 0.60 <= length <= seconds:
            continue
        rank = (seconds - length, years, path)
        if best and rank >= best[0]:
            continue
        if item.get("measured") and not available(item):
            continue
        choice = {k: item[k] for k in ("title", "season", "episode", "year", "path")}
        choice.update(reason=reason, runtime=length)
        best_group = group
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
            "drawbox=x=38:y=408:w=690:h=92:color=0x141417@0.92:t=fill",
            "drawbox=x=38:y=408:w=5:h=92:color=0xe8e8ec:t=fill",
            "drawtext=text='NOW':fontsize=15:fontcolor=0xe8e8ec:x=62:y=428",
            f"drawtext=text='{safe(label(playing))}':fontsize=21:fontcolor=white:x=135:y=424",
            f"drawtext=text='{'NEXT' if upcoming else 'ON AIR'}':fontsize=15:fontcolor=0xe8e8ec:x=62:y=466",
            f"drawtext=text='{safe(label(upcoming)) if upcoming else name}':fontsize=18:fontcolor=0xa4a4ae:x=135:y=462",
        ]
        filters.extend(line + ":enable='lt(t,6)'" for line in lines)
    return "," + ",".join(filters)
