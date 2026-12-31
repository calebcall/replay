import gzip
import io
import json
import os
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import requests
from defusedxml.ElementTree import fromstring

import connections

env = os.environ
DATA = Path(env.get("DATA_DIR", "data"))
ROOT = Path(env.get("MEDIA_ROOT", "/media"))
SOURCE = connections.get("XMLTV", "")
CHANNELS = set(filter(None, map(str.strip, env.get("CHANNELS", "").split(","))))
LIMIT = 128 * 1024**2


def read_feed(source):
    if source.startswith(("https://", "http://")):
        with requests.get(source, stream=True, timeout=30) as r:
            r.raise_for_status()
            body = bytearray()
            for chunk in r.iter_content(65536):
                body.extend(chunk)
                if len(body) > LIMIT:
                    raise ValueError("guide too large")
    else:
        with open(source, "rb") as f:
            body = f.read(LIMIT + 1)
    if body.startswith(b"\x1f\x8b"):
        body = gzip.GzipFile(fileobj=io.BytesIO(body)).read(LIMIT + 1)
    if len(body) > LIMIT:
        raise ValueError("guide too large")
    return fromstring(bytes(body))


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
        if n.get("system") == "onscreen":
            m = re.fullmatch(r"S(\d+)\s*E(\d+)", val, re.IGNORECASE)
            if m and min(map(int, m.groups())) > 0:
                return "series", int(m[1]), int(m[2])
    if any(
        (c.text or "").strip().lower() in ("movie", "film", "movies")
        for c in p.findall("category")
    ):
        return "movie", 0, 0
    return "", 0, 0


def parse(root, now, channels, hours=48):
    schedule = {}
    for c in root.findall("channel"):
        key = c.get("id", "")
        if re.fullmatch(r"[\w.:-]+", key) and (not channels or key in channels):
            icon = c.find("icon")
            logo = icon.get("src", "") if icon is not None else ""
            schedule[key] = dict(
                logo=re.sub("^http:", "https:", logo)
                if logo.startswith(("http://", "https://"))
                else "",
                name=" ".join(c.findtext("display-name", key).split()),
                slots=[],
            )
    for p in root.findall("programme"):
        key = p.get("channel")
        if key not in schedule:
            continue
        try:
            start, end = stamp(p.get("start", "")), stamp(p.get("stop", ""))
        except (ValueError, IndexError):
            continue
        if end <= max(now, start) or start > now + hours * 3600:
            continue
        kind, season, episode = identify(p)
        year = p.findtext("date", "")[:4]
        schedule[key]["slots"].append(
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
    for ch in schedule.values():
        ch["slots"].sort(key=lambda s: s["start"])
        if any(a["end"] > b["start"] for a, b in zip(ch["slots"], ch["slots"][1:])):
            raise ValueError("overlapping programmes")
    return {k: v for k, v in schedule.items() if v["slots"]}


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
