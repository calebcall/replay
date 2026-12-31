"""Read-only filename index for an initial coverage estimate without Silo credentials."""

import os
import re
import unicodedata
from collections import defaultdict

from broadcast import smart_choice

VIDEO = {".mkv", ".mp4", ".avi", ".m4v", ".ts", ".mov", ".mpg", ".mpeg", ".webm"}
YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
EPISODE = re.compile(r"(?i)(?<![a-z0-9])s(\d{1,3})[ ._-]*e(\d{1,4})(?!\d|e\d|-e?\d)")


def normalize(title):
    return "".join(
        c for c in unicodedata.normalize("NFKD", title).casefold() if c.isalnum()
    )


def title_of(name):
    return normalize(re.split(r"\s*[\[({]|\s+-\s+\d{4}\b", name)[0])


class Library:
    def __init__(self, root, slots):
        self.files = defaultdict(list)
        self.shows = defaultdict(set)
        wanted = {normalize(s["title"]) for s in slots}
        for folder in (root / "TVShows").iterdir():
            name = title_of(folder.name)
            if name not in wanted or not folder.is_dir() or folder.is_symlink():
                continue
            self.shows[name].add(folder.name)
            for path in folder.rglob("*"):
                match = EPISODE.search(path.stem)
                if match and path.suffix.lower() in VIDEO:
                    self.files[name, int(match[1]), int(match[2])].append(path)
        for folder in (root / "Movies").iterdir():
            match = YEAR.search(folder.name, 1)
            if not match or folder.is_symlink():
                continue
            name = normalize(folder.name[: match.start()])
            if name not in wanted:
                continue
            for path in [folder] if folder.is_file() else folder.glob("*"):
                if path.suffix.lower() in VIDEO and not re.search(
                    r"(?i)\b(trailer|sample|featurette)\b", path.stem
                ):
                    self.files[name, int(match[1]), 0].append(path)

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
            if (
                not p.is_symlink()
                and p.is_file()
                and p.stat().st_size
                and os.access(p, os.R_OK)
            ):
                s.update(path=str(p), status="Ready")


def coverage(lineup, now, hours=48):
    rows = []
    for key, ch in lineup.items():
        slots = [s for s in ch["slots"] if s["end"] > now]

        def duration(s):
            return max(0, min(s["end"], now + hours * 3600) - max(now, s["start"]))

        ready = [s for s in slots if s["path"]]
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


def schedule_alternates(
    lineup, library, rules, previous_lineup=None, now=0, catalog=()
):
    """Attach playback-only alternatives. Never change the acquisition input."""
    durations = {}
    ready = [
        s
        for ch in lineup.values()
        for s in ch["slots"]
        if s["path"] and s["status"] == "Ready"
    ]
    paths = {s["path"] for s in ready}
    ready.extend(item for item in catalog if item["path"] not in paths)
    wanted = {
        normalize(s["title"])
        for key, ch in lineup.items()
        if rules.get(key) != "off"
        for s in ch["slots"]
        if s["kind"] == "series" and s["status"] == "No file match"
    }
    episodes = defaultdict(list)
    for (name, season, episode), paths in sorted(library.files.items()):
        if (
            name not in wanted
            or not episode
            or len(paths) != 1
            or len(library.shows[name]) != 1
        ):
            continue
        path = paths[0]
        if (
            not path.is_symlink()
            and path.is_file()
            and path.stat().st_size
            and os.access(path, os.R_OK)
        ):
            episodes[name].append(
                dict(path=str(path), season=season, episode=episode, year=0)
            )
    for key, ch in lineup.items():
        mode = rules.get(key, "series")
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
            if s["status"] != "No file match":
                continue
            candidates = []
            if s["kind"] == "series":
                candidates = [
                    dict(e, title=s["title"]) for e in episodes[normalize(s["title"])]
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
