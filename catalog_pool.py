"""Read-only candidates from shared providers for either matching mode."""

import json
import logging
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from contextvars import copy_context
from pathlib import Path

import requests

import connections
import feed
import providers
from broadcast import DEFAULT_RULE, shared_genres
from library import VIDEO


def duration(value):
    parts = str(value).split(":")
    if len(parts) not in (2, 3) or not all(p.isdigit() for p in parts):
        return 0
    return sum(int(p) * 60**i for i, p in enumerate(reversed(parts)))


def candidate(base, file, roots, episode=None):
    remote, local = roots
    try:
        rel = Path(file.get("path") or "").relative_to(remote)
    except ValueError:
        return
    if ".." in rel.parts or rel.suffix.lower() not in VIDEO or not file.get("size"):
        return
    item = dict(
        base,
        path=str(local / rel),
        root=local,
        size=file["size"],
        measured=duration((file.get("mediaInfo") or {}).get("runTime")),
    )
    if episode:
        year = (episode.get("airDate") or "")[:4]
        item.update(
            season=episode["seasonNumber"],
            episode=episode["episodeNumber"],
            year=int(year) if year.isdigit() else base["year"],
        )
    return item


def episodes(row):
    """Keep only file metadata used for selection, never the raw Sonarr responses."""
    listed = providers.api(
        "sonarr", "GET", "/episode", seriesId=row["id"], includeEpisodeFile="true"
    )
    counts = Counter(e.get("episodeFileId") for e in listed)
    for e in listed:
        fid = e.get("episodeFileId")
        file = e.get("episodeFile")
        if (
            fid
            and counts[fid] == 1
            and e.get("hasFile")
            and file
            and e.get("seasonNumber")
            and e.get("episodeNumber")
        ):
            yield (
                {k: e.get(k) for k in ("seasonNumber", "episodeNumber", "airDate")},
                dict(
                    path=file.get("path"),
                    size=file.get("size"),
                    mediaInfo={"runTime": (file.get("mediaInfo") or {}).get("runTime")},
                ),
            )


def series_files(shows):
    server = feed.digest(connections.get("SONARR_URL") or "")
    now = int(time.time())
    with closing(feed.connect()) as db, ThreadPoolExecutor(4) as workers:
        db.execute("""CREATE TABLE IF NOT EXISTS episode_files(
            server TEXT, series INTEGER, version TEXT, checked INTEGER, files TEXT,
            PRIMARY KEY(server,series))""")
        with db:
            db.execute(
                "DELETE FROM episode_files WHERE server!=? OR checked<?",
                (server, now - 86400),
            )
        # Keep a bounded number of completed responses while fetching in parallel.
        jobs = deque()

        def consume():
            base, key, hit, future = jobs.popleft()
            if hit:
                files = json.loads(hit[0])
            else:
                files = future.result()
                with db:
                    db.execute(
                        "INSERT OR REPLACE INTO episode_files VALUES(?,?,?,?,?)",
                        (*key, now, json.dumps(files)),
                    )
            for episode, file in files:
                yield base, episode, file

        for base, row in shows:
            stats = row["statistics"]
            version = json.dumps([stats["episodeFileCount"], stats.get("sizeOnDisk")])
            key = server, row["id"], version
            hit = db.execute(
                "SELECT files FROM episode_files WHERE server=? AND series=? AND version=?",
                key,
            ).fetchone()
            future = (
                None
                if hit
                else workers.submit(copy_context().run, lambda r=row: list(episodes(r)))
            )
            jobs.append((base, key, hit, future))
            if len(jobs) >= 8:
                yield from consume()
        while jobs:
            yield from consume()


def entries(provider, slots):
    roots = providers.roots(provider)
    series = provider == "sonarr"
    shows = []
    for row in providers.api(provider, "GET", "/series" if series else "/movie"):
        base = dict(
            kind="series" if series else "movie",
            title=row["title"],
            year=row.get("year") or 0,
            rating=row.get("certification") or "",
            genres={g.casefold() for g in row.get("genres") or []},
            season=0,
            episode=0,
        )
        if not any(shared_genres(slot, base) for slot in slots):
            continue
        if not series:
            if row.get("hasFile") and row.get("movieFile"):
                yield candidate(base, row["movieFile"], roots)
        elif (row.get("statistics") or {}).get("episodeFileCount"):
            shows.append((base, row))
    if shows:
        for base, episode, file in series_files(shows):
            yield candidate(base, file, roots, episode)


def load(channels, rules, *, fill_gaps=False):
    """Smart channels can need fill-ins even when every listing has a file."""
    wanted = {}
    for key, ch in channels.items():
        if rules.get(key, DEFAULT_RULE) != "smart" or (
            not fill_gaps and all(s["path"] for s in ch["slots"])
        ):
            continue
        for s in ch["slots"]:
            if s["kind"] and s.get("genres"):
                wanted[tuple(s["genres"]), s.get("rating", "")] = s
    pool = []
    for kind, provider in (("series", "sonarr"), ("movie", "radarr")):
        slots = [dict(s, kind=kind) for s in wanted.values()]
        if not slots or not providers.is_shared(provider):
            continue
        try:
            pool.extend(item for item in entries(provider, slots) if item)
        except (
            providers.Hold,
            requests.RequestException,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
        ) as exc:
            logging.warning(
                "Incomplete %s fallback catalog (%s)", provider, type(exc).__name__
            )
    return pool
