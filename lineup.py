import base64
import gzip
import io
import json
import os
import re
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import requests
from defusedxml.ElementTree import iterparse

import connections

env = os.environ
DATA = Path(env.get("DATA_DIR", "data"))
ROOT = Path(env.get("MEDIA_ROOT", "/media"))

LIMIT = 512 * 1024**2
OVERLAP_SECONDS = 60


def read_feed(source):
    """Yield one top-level element at a time, releasing parsed XML immediately."""
    with ExitStack() as stack:
        if source.startswith(("https://", "http://")):
            response = stack.enter_context(
                requests.get(source, stream=True, timeout=30)
            )
            response.raise_for_status()
            response.raw.decode_content = True
            # BufferedReader must be able to read EOF after urllib3 releases the socket.
            response.raw.auto_close = False
            stream = stack.enter_context(io.BufferedReader(response.raw))
        else:
            stream = stack.enter_context(open(source, "rb"))
        if stream.peek(2).startswith(b"\x1f\x8b"):
            stream = stack.enter_context(gzip.GzipFile(fileobj=stream))

        class Bounded:
            total = 0

            def read(self, size):
                chunk = stream.read(size)
                self.total += len(chunk)
                if self.total > LIMIT:
                    raise ValueError("guide too large")
                return chunk

        events = iterparse(Bounded(), events=("start", "end"))
        _, root = next(events)
        if root.tag != "tv":
            raise ValueError("Expected XMLTV")
        depth = 0
        for event, element in events:
            if event == "start":
                depth += 1
            else:
                if depth == 1:
                    yield element
                    root.remove(element)
                    element.clear()
                depth -= 1


def channel_path(key):
    if re.fullmatch(r"[\w.:()+-]+", key):
        return key
    return "~" + base64.urlsafe_b64encode(key.encode()).decode().rstrip("=")


def stamp(s):
    s = s.strip()
    if s.isdigit():
        s += " +0000"
    for digits, fmt in [(14, "%Y%m%d%H%M%S %z"), (12, "%Y%m%d%H%M %z")]:
        if len(s.split()[0]) == digits:
            return int(datetime.strptime(s, fmt).timestamp())
    raise ValueError("invalid xmltv date")


def identify(p):
    for n in p.findall("episode-num"):
        val = (n.text or "").strip()
        if n.get("system") == "xmltv_ns":
            m = re.fullmatch(
                r"(\d+)(?:/\d+)?\.(\d+)(?:/\d+)?\.(?:0(?:/1)?)?", val.replace(" ", "")
            )
            if m:
                return "series", int(m[1]) + 1, int(m[2]) + 1
        if n.get("system", "").lower() in ("onscreen", "sxxexx"):
            m = re.fullmatch(r"S(\d+)(?:/\d+)?\s*E(\d+)(?:/\d+)?", val, re.IGNORECASE)
            if m and min(map(int, m.groups())) > 0:
                return "series", int(m[1]), int(m[2])
    if any(
        (c.text or "").strip().lower() in ("movie", "film", "movies")
        for c in p.findall("category")
    ):
        return "movie", 0, 0
    return "", 0, 0


def parse(root, now, channels, hours=48, *, catalog=None, stats=None):
    schedule = {}
    listings = {}
    declared = set()
    for p in root:
        if p.tag == "channel":
            key = p.get("id", "")
            declared.add(key)
            if not re.fullmatch(r"[\w.:()+&/ -]+", key) or key != key.strip():
                continue
            name = " ".join(p.findtext("display-name", key).split()) or key
            if catalog is not None:
                catalog[key] = name
            if channels is not None and key not in channels:
                continue
            icon = p.find("icon")
            logo = icon.get("src", "") if icon is not None else ""
            schedule[key] = dict(
                logo=re.sub("^http:", "https:", logo)
                if logo.startswith(("http://", "https://"))
                else "",
                name=name,
            )
            continue
        if p.tag != "programme":
            continue
        if stats is not None:
            stats["programs"] = stats.get("programs", 0) + 1
        key = p.get("channel")
        if channels is not None and key not in channels:
            continue
        try:
            start, end = stamp(p.get("start", "")), stamp(p.get("stop", ""))
        except (ValueError, IndexError):
            continue
        if end <= max(now, start) or start > now + hours * 3600:
            continue
        kind, season, episode = identify(p)
        slots = listings.setdefault(key, [])
        if stats is not None:
            slots.append(
                dict(
                    start=start,
                    end=end,
                    kind=kind,
                    title=bool(p.findtext("title", "").strip()),
                )
            )
            continue
        year = p.findtext("date", "")[:4]
        slots.append(
            dict(
                start=start,
                end=end,
                title=p.findtext("title", "").strip(),
                description=p.findtext("desc", "").strip()[:900],
                subtitle=p.findtext("sub-title", "").strip()[:160],
                genres=sorted(
                    {(c.text or "").strip().casefold() for c in p.findall("category")}
                    - {
                        "",
                        "series",
                        "movie",
                        "movies",
                        "film",
                        "tv",
                        "show",
                        "entertainment",
                    }
                ),
                rating=p.findtext("rating/value", "").strip(),
                kind=kind,
                season=season,
                episode=episode,
                year=int(year) if year.isdigit() else 0,
                status="Unmatched",
                path=None,
            )
        )
    result = {}
    if stats is not None:
        stats.update(total=len(declared), conflicts=0, adjusted=0)
    for key, ch in schedule.items():
        slots = listings.get(key)
        if not slots:
            continue
        slots.sort(key=lambda s: s["start"])
        for left, right in zip(slots, slots[1:]):
            overlap = left["end"] - right["start"]
            if overlap <= 0:
                continue
            if (
                overlap <= OVERLAP_SECONDS
                and left["start"] < right["start"]
                and left["end"] < right["end"]
            ):
                left["end"] = right["start"]
                if stats is not None:
                    stats["adjusted"] += 1
            elif stats is None:
                raise ValueError("overlapping programs")
            else:
                stats["conflicts"] += 1
                break
        else:
            result[key] = dict(ch, slots=slots)
    return result


def local_file(files):
    for f in files:
        if f.get("unreadable") or not f.get("file_path"):
            continue
        try:
            rel = Path(f["file_path"]).relative_to(env.get("SILO_MEDIA_ROOT", "/media"))
            path = (ROOT / rel).resolve()
            if (
                path.is_relative_to(ROOT.resolve())
                and path.is_file()
                and os.access(path, os.R_OK)
            ):
                return str(path)
        except (ValueError, OSError):
            continue


class Silo:
    def __init__(self):
        self.url = connections.get("SILO_URL", "").rstrip("/") + "/api/v2"
        self.session = requests.Session()
        self.session.headers["Authorization"] = "Bearer " + connections.get(
            "SILO_KEY", ""
        )
        if connections.get("PROFILE_ID"):
            self.session.headers["X-Profile-Id"] = connections.get("PROFILE_ID")
        self.cache = {}
        mapping = Path(env.get("MAPPING", "config/mapping.json"))
        self.pins = json.loads(mapping.read_text()) if mapping.exists() else {}

    def get(self, route, **params):
        key = (route, tuple(params.items()))
        if key not in self.cache:
            r = self.session.get(self.url + route, params=params, timeout=15)
            r.raise_for_status()
            self.cache[key] = r.json()
        return self.cache[key]

    def resolve(self, s):
        kind, title, year = s["kind"], s["title"], s["year"]
        if not kind or not title:
            return
        label = f"movie:{title}:{year}" if kind == "movie" else f"series:{title}"
        pin = self.pins.get(label)
        if pin:
            tid = int(pin)
        else:
            if kind == "movie" and not year:
                return
            page = self.get("/requests/search", q=title, media_type=kind)
            hits = [
                x
                for x in page["results"]
                if x["media_type"] == kind
                and x["title"].casefold() == title.casefold()
                and (kind == "series" or x.get("year") == year)
            ]
            if len(hits) != 1 or page["total_pages"] > 1:
                return
            tid = hits[0]["tmdb_id"]
        d = self.get(f"/requests/detail/{kind}/{tid}")
        if d["media_type"] != kind or d["tmdb_id"] != tid:
            return
        s["tmdb"] = tid
        item = quote(d.get("library_content_id", ""), safe="")
        missing = d["availability"] == "missing"
        req = d["request"]
        if kind == "series":
            num = s["season"]
            season = next((x for x in d["seasons"] if x["season_number"] == num), None)
            if not season or s["episode"] > season["episode_count"]:
                return
            if item and season["availability"] != "missing":
                episodes = self.get(f"/catalog/series/{item}/seasons/{num}/episodes")[
                    "items"
                ]
                for e in episodes:
                    if (
                        e["episode_number"]
                        <= s["episode"]
                        <= e.get("episode_number_end", e["episode_number"])
                    ):
                        if (
                            e.get("episode_number_end", e["episode_number"])
                            != e["episode_number"]
                        ):
                            s["status"] = "Multi-episode file"
                            return
                        s["path"] = local_file(e.get("files", []))
                        if not s["path"]:
                            item_id = quote(e["content_id"], safe="")
                            s["path"] = local_file(
                                self.get("/catalog/items/" + item_id)["versions"]
                            )
                        s["status"] = "Ready" if s["path"] else "Check mount"
                        return
            missing = season["availability"] == "missing" or (
                season["availability"] == "partial" and bool(item)
            )
            if season["requested"]:
                s["status"] = "Requested"
                return
        elif item:
            s["path"] = local_file(self.get("/catalog/items/" + item)["versions"])
            s["status"] = "Ready" if s["path"] else "Check mount"
            return
        if req.get("request_id"):
            s["status"] = "Active request"
        elif missing and req["requestable"]:
            s["status"] = "Proposed"
            if pin:
                s["body"] = dict(media_type=kind, tmdb_id=tid, title=d["title"])
                if kind == "series":
                    s["body"]["seasons"] = [s["season"]]
        else:
            s["status"] = "Check Silo"
