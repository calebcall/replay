"""Read-only filename index for an initial coverage estimate without Silo credentials."""

import os
import re
import unicodedata
from collections import defaultdict
from pathlib import Path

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


def coverage(lineup, now):
    rows = []
    for key, ch in lineup.items():
        slots = [s for s in ch["slots"] if s["end"] > now]

        def duration(s):
            return max(0, min(s["end"], now + 172800) - max(now, s["start"]))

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
