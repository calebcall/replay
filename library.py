"""Read-only library index and fallback programming for mounted media."""

import os
from collections import defaultdict
from pathlib import Path

import media_paths
from broadcast import DEFAULT_RULE, smart_choice
from naming import (
    EXTRA,
    VIDEO,
    normalize,
    season_folder,
    show_folder,
    title_year,
)
from naming import episode as parse_episode


def videos(folder, root, *, nested=False, ancestors=()):
    """Yield media and top-level folders using directory entry types on network mounts."""
    target = media_paths.resolve(folder, root)
    if not target or target in ancestors:
        if folder.parent == root:
            raise OSError("Check library mount")
        return
    ancestors = (*ancestors, target)
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.name.startswith("."):
                continue
            path = Path(entry.path)
            video = path.suffix.lower() in VIDEO
            if entry.is_symlink():
                if not media_paths.allow_links():
                    continue
                # Do not stat every video on a remote mount. Check the target
                # when matching, so broken file links report Check mount.
                if video:
                    if not EXTRA.search(path.stem):
                        yield path, False
                    continue
                target = media_paths.resolve(path, root)
                if not target or not target.is_dir():
                    continue
            elif not entry.is_dir(follow_symlinks=False):
                if (
                    video
                    and not EXTRA.search(path.stem)
                    and entry.is_file(follow_symlinks=False)
                ):
                    yield path, False
                continue

            if not nested:
                yield path, True
            elif not EXTRA.search(entry.name) and entry.name.casefold() not in {
                "specials",
                "bdmv",
                "video_ts",
            }:
                yield from videos(path, root, nested=True, ancestors=ancestors)


def playable(path, root):
    target = media_paths.readable(path, root)
    try:
        return target and target.stat().st_size > 0
    except OSError:
        return False


class Library:
    def __init__(self, root, slots):
        self.root = root
        self.files = defaultdict(list)
        self.shows = defaultdict(set)
        wanted = {normalize(s["title"]) for s in slots}
        wanted.discard("")
        self.indexed = wanted
        for folder, directory in videos(root / "TVShows", root):
            if not directory:
                token = parse_episode(folder.stem)
                if token:
                    season, number, (name, year) = token
                    if name in wanted:
                        self.shows[name].add((name, year))
                        self.files[name, season, number].append(folder)
                continue
            title, alias, pack, year = show_folder(folder.name)
            names = {title, alias} & wanted
            if not names:
                continue
            for name in names:
                self.shows[name].add(folder.name if pack is None else (title, year))
            for path, _ in videos(folder, root, nested=True):
                season = pack
                for segment in path.relative_to(folder).parts[:-1]:
                    hint = season_folder(segment)
                    if hint is not None:
                        season = hint
                token = parse_episode(path.stem, season)
                if token:
                    for name in names:
                        self.files[name, token[0], token[1]].append(path)

        for folder, directory in videos(root / "Movies", root):
            name, year = title_year(folder.name if directory else folder.stem)
            if name not in wanted:
                continue
            if not directory:
                if year:
                    self.files[name, year, 0].append(folder)
                continue
            for path, _ in videos(folder, root, nested=True):
                file_name, file_year = title_year(path.stem)
                if year and normalize(path.stem) == name:
                    file_name, file_year = name, year
                if file_year and (file_name != name or (year and year != file_year)):
                    continue
                if year or file_year:
                    self.files[name, year or file_year, 0].append(path)

    def covers(self, slots):
        return all(normalize(s["title"]) in self.indexed for s in slots if s["title"])

    def resolve(self, s):
        name = normalize(s["title"])
        if s["kind"] == "series":
            if len(self.shows[name]) > 1:
                s["status"] = "Ambiguous"
                return
            key = name, s["season"], s["episode"]
        elif s["kind"] == "movie" and s["year"]:
            key = name, s["year"], 0
        else:
            return
        paths = self.files[key]
        s["status"] = "No file match"
        if len(paths) > 1:
            s["status"] = "Ambiguous"
        elif paths:
            p = paths[0]
            s["status"] = "Check mount"
            if playable(p, self.root):
                s.update(path=str(p), status="Ready")


def coverage(lineup, now, hours=48):
    rows = []
    for key, ch in lineup.items():
        slots = [s for s in ch["slots"] if s["end"] > now]

        def duration(s):
            return max(0, min(s["end"], now + hours * 3600) - max(now, s["start"]))

        ready = [s for s in slots if s["path"] and not s.get("bonus")]
        rows.append(
            dict(
                channel=key,
                slots=len(slots),
                matched=len(ready),
                seconds=sum(map(duration, slots)),
                matched_seconds=sum(map(duration, ready)),
                unmatched=sum(s["status"] == "Unmatched" for s in slots),
                shows=sorted(set(s["title"] for s in ready)),
                missing=sorted(
                    set(s["title"] for s in slots if s["status"] == "No file match")
                ),
            )
        )
    return rows


def add_managed_episodes(episodes, managed, wanted=None):
    # Managed folders carry opaque IDs. Use the verified Sonarr identity,
    # keeping separate series with conflicting TVDB IDs out of the pool.
    by_title = defaultdict(list)
    for item in managed:
        by_title[normalize(item["title"])].append(item)
    for title, items in by_title.items():
        if (wanted is not None and title not in wanted) or len(
            {item["external"] for item in items}
        ) != 1:
            continue
        pool = episodes[title]
        known = {(e["season"], e["episode"]) for e in pool}
        for item in sorted(items, key=lambda i: (i["season"], i["episode"])):
            key = item["season"], item["episode"]
            path = Path(item["path"])
            if key in known or not all(key) or path.suffix.lower() not in VIDEO:
                continue
            try:
                stat = path.stat()
                if (
                    path.resolve() != path
                    or not path.is_file()
                    or not os.access(path, os.R_OK)
                    or stat.st_size != item["size"]
                    or f"{stat.st_dev}:{stat.st_ino}:{stat.st_mtime_ns}"
                    != item["identity"]
                ):
                    continue
            except (OSError, RuntimeError):
                continue
            pool.append(dict(path=str(path), season=key[0], episode=key[1], year=0))
            known.add(key)


# Silo distinguishes missing files by request state. Preserve that state for
# acquisition and only substitute for known misses, never ambiguous matches.
MISSING = {"No file match", "Proposed", "Requested", "Active request"}


def schedule_alternates(
    lineup,
    library,
    rules,
    previous_lineup=None,
    now=0,
    catalog=(),
    managed=(),
    other_ready=(),
):
    """Attach playback-only alternatives. Never change the acquisition input."""
    durations = {}
    ready = [
        s
        for ch in lineup.values()
        for s in ch["slots"]
        if s["path"] and s["status"] == "Ready"
    ]
    ready.extend(other_ready)
    paths = {s["path"] for s in ready}
    ready.extend(item for item in catalog if item["path"] not in paths)
    wanted = {
        normalize(s["title"])
        for key, ch in lineup.items()
        if rules.get(key) != "off"
        for s in ch["slots"]
        if s["kind"] == "series" and s["status"] in MISSING
    }
    episodes = defaultdict(list)
    files = library.files if library else {}
    for (name, season, episode), paths in sorted(files.items()):
        if (
            name not in wanted
            or not episode
            or len(paths) != 1
            or len(library.shows[name]) != 1
        ):
            continue
        path = paths[0]
        if playable(path, library.root):
            episodes[name].append(
                dict(path=str(path), season=season, episode=episode, year=0)
            )
    add_managed_episodes(episodes, managed, wanted)
    for key, ch in lineup.items():
        mode = rules.get(key, DEFAULT_RULE)
        if mode == "off":
            continue
        pool = [s for s in ch["slots"] if s["path"] and s["status"] == "Ready"]
        previous = None
        last = None
        aired = {}
        recent = {
            playback(s)["path"]: s["end"]
            for s in (previous_lineup or {}).get(key, {}).get("slots", [])
            if now - 7200 < s["end"] <= now and playback(s)["path"]
        }
        old = {
            s["start"]: s
            for s in (previous_lineup or {}).get(key, {}).get("slots", [])
            if s["start"] <= now < s["end"]
        }
        for s in ch["slots"]:
            s.pop("alternate", None)
            if s["path"]:
                previous = s["path"]
                last = s["title"]
                aired[last] = s["end"]
                recent[previous] = s["end"]
                continue
            if s["status"] not in MISSING:
                continue
            candidates = []
            if s["kind"] == "series":
                candidates = [
                    dict(e, title=s["title"])
                    for e in episodes[normalize(s["title"])]
                    if (e["season"], e["episode"]) != (s["season"], s["episode"])
                ]
            if mode == "smart":
                if s["title"].lower().startswith("live:"):
                    continue
                blocked = {
                    path for path, end in recent.items() if end > s["start"] - 7200
                }
                blocked.update(
                    t["path"]
                    for t in ch["slots"]
                    if t["path"] and s["end"] <= t["start"] < s["end"] + 7200
                )
                prior = old.get(s["start"], {})
                current = (
                    prior.get("alternate", {}).get("path")
                    if prior.get("title") == s["title"]
                    else None
                )
                choice = smart_choice(
                    s,
                    candidates,
                    ready,
                    blocked,
                    last,
                    durations,
                    current,
                    recent,
                    aired,
                )
                if choice:
                    s["alternate"] = choice
                    recent[choice["path"]] = s["end"]
                    last = choice["title"]
                    aired[last] = s["end"]
                continue
            if not candidates and mode == "channel":
                candidates = [
                    {k: t[k] for k in ("path", "title", "season", "episode", "year")}
                    for t in pool
                    if t["kind"] == s["kind"]
                    and t["end"] - t["start"] == s["end"] - s["start"]
                ]
            if candidates:
                choices = [e for e in candidates if e["path"] != previous] or candidates
                season = [
                    e
                    for e in choices
                    if e["title"] == s["title"]
                    and e["season"]
                    and e["season"] == s["season"]
                ]
                choices = season or choices
                s["alternate"] = choices[(s["start"] // 60 // 30) % len(choices)]
                previous = s["alternate"]["path"]


def playback(slot):
    return slot if slot["path"] else slot.get("alternate", slot)
