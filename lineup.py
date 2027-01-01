import base64
import gzip
import io
import json
import os
import re
import time
from collections import OrderedDict
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import requests
from defusedxml.ElementTree import iterparse

import connections
from naming import normalize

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


def station(p):
    """Return a usable channel ID with its name and logo."""
    key = p.get("id", "")
    if not re.fullmatch(r"[\w.:()+&/ -]+", key) or key != key.strip():
        return None
    icon = p.find("icon")
    logo = icon.get("src", "") if icon is not None else ""
    return key, dict(
        logo=re.sub("^http:", "https:", logo)
        if logo.startswith(("http://", "https://"))
        else "",
        name=" ".join(p.findtext("display-name", key).split()) or key,
    )


def listing(p, now, until):
    """Return a schedule slot, or None outside the requested window."""
    try:
        start, end = stamp(p.get("start", "")), stamp(p.get("stop", ""))
    except (ValueError, IndexError):
        return None
    if end <= max(now, start) or start > until:
        return None
    kind, season, episode = identify(p)
    year = p.findtext("date", "")[:4]
    return dict(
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


def parse(root, now, channels, hours=48):
    schedule = {}
    listings = {}
    for p in root:
        if p.tag == "channel":
            found = station(p)
            if found and found[0] in channels:
                schedule[found[0]] = found[1]
        elif p.tag == "programme" and p.get("channel") in channels:
            slot = listing(p, now, now + hours * 3600)
            if slot:
                listings.setdefault(p.get("channel"), []).append(slot)
    return arrange(schedule, listings)


def arrange(schedule, listings, stats=None):
    """Order listings and trim minor overlaps. Count conflicts when given stats."""
    result = {}
    if stats is not None:
        stats.update(conflicts=0, adjusted=0)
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


# Keep very broad provider searches bounded. A partial search cannot establish uniqueness.
MAX_SEARCH_PAGES = 32


def matching_season(detail, slot):
    return next(
        (
            season
            for season in detail["seasons"]
            if season["season_number"] == slot["season"]
            and 0 < slot["episode"] <= season["episode_count"]
        ),
        None,
    )


def possible_air_year(detail, season, year):
    """XMLTV dates describe the episode, which can air after the season premiere."""
    if not year:
        return True

    def date_year(date):
        digits = (date or "")[:4]
        return int(digits) if digits.isdigit() else None

    start = date_year(season.get("air_date")) or detail.get("year")
    end = date_year(detail.get("last_air_date"))
    return (not start or start <= year) and (not end or year <= end)


class Silo:
    def __init__(self):
        self.url = connections.get("SILO_URL", "").rstrip("/") + "/api/v2"
        self.session = requests.Session()
        self.session.headers["Authorization"] = "Bearer " + connections.get(
            "SILO_KEY", ""
        )
        if connections.get("PROFILE_ID"):
            self.session.headers["X-Profile-Id"] = connections.get("PROFILE_ID")
        self.cache = OrderedDict()
        self.next_lookup = 0
        mapping = Path(env.get("MAPPING", "config/mapping.json"))
        self.pins = json.loads(mapping.read_text()) if mapping.exists() else {}

    def get(self, route, **params):
        key = (route, tuple(params.items()))
        if key not in self.cache:
            # Catalog hits can return faster than Silo's default 20 requests/second.
            for attempt in range(3):
                delay = self.next_lookup - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                self.next_lookup = time.monotonic() + 0.06
                r = self.session.get(self.url + route, params=params, timeout=15)
                if r.status_code != 429 or attempt == 2:
                    break
                retry = r.headers.get("Retry-After", str(2**attempt))
                if not retry.isdigit() or int(retry) > 60:
                    break
                self.next_lookup = time.monotonic() + max(1, int(retry))
            r.raise_for_status()
            self.cache[key] = r.json()
        self.cache.move_to_end(key)
        if len(self.cache) > 256:
            self.cache.popitem(last=False)
        return self.cache[key]

    def candidates(self, title, kind, year):
        target = normalize(title)
        if not target or (kind == "movie" and not year):
            return set()
        params = {"q": title, "media_type": kind}
        page = self.get("/requests/search", **params)
        pages = page["total_pages"]
        if pages > MAX_SEARCH_PAGES:
            return set()
        ids = set()
        for number in range(1, pages + 1):
            if number > 1:
                page = self.get("/requests/search", **params, page=number)
            if page.get("page", number) != number or page["total_pages"] != pages:
                return set()
            for hit in page["results"]:
                if hit["media_type"] != kind or normalize(hit["title"]) != target:
                    continue
                if kind == "movie" and hit.get("year") != year:
                    continue
                ids.add(hit["tmdb_id"])
        return ids

    def match(self, slot, ids):
        kind = slot["kind"]
        if kind == "movie" and len(ids) != 1:
            return
        match = None
        for tid in sorted(ids):
            detail = self.get(f"/requests/detail/{kind}/{tid}")
            if detail["media_type"] != kind or detail["tmdb_id"] != tid:
                return
            if kind == "series":
                season = matching_season(detail, slot)
                if not season:
                    continue
                if len(ids) > 1 and not possible_air_year(detail, season, slot["year"]):
                    continue
            if match is not None:
                return
            match = detail
        return match

    def resolve(self, s):
        kind, title, year = s["kind"], s["title"], s["year"]
        if not kind or not title:
            return
        label = f"movie:{title}:{year}" if kind == "movie" else f"series:{title}"
        pin = self.pins.get(label)
        ids = {int(pin)} if pin else self.candidates(title, kind, year)
        d = self.match(s, ids)
        if not d:
            return
        tid = s["tmdb"] = d["tmdb_id"]
        item = quote(d.get("library_content_id", ""), safe="")
        missing = d["availability"] == "missing"
        req = d["request"]
        if kind == "series":
            num = s["season"]
            season = matching_season(d, s)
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
