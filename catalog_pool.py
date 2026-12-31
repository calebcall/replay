"""Read-only candidates from shared providers for either matching mode."""

import logging
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path

import requests

import connections
import providers
from broadcast import DEFAULT_RULE, shared_genres
from library import VIDEO

cached = {}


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
    """Return a series' episodes, reusing them until its files change."""
    stats = row["statistics"]
    key = connections.get("SONARR_URL"), row["id"]
    version = stats["episodeFileCount"], stats.get("sizeOnDisk")
    if key not in cached or cached[key][0] != version:
        cached[key] = (
            version,
            providers.api(
                "sonarr",
                "GET",
                "/episode",
                seriesId=row["id"],
                includeEpisodeFile="true",
            ),
        )
    return cached[key][1]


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
    # Worker threads need this refresh's view of the connection settings.
    tasks = [(copy_context(), row) for _, row in shows]
    with ThreadPoolExecutor(4) as workers:
        found = workers.map(lambda task: task[0].run(episodes, task[1]), tasks)
        for (base, _), listed in zip(shows, found):
            counts = Counter(e.get("episodeFileId") for e in listed)
            for e in listed:
                fid = e.get("episodeFileId")
                if (
                    fid
                    and counts[fid] == 1
                    and e.get("hasFile")
                    and e.get("episodeFile")
                    and e.get("seasonNumber")
                    and e.get("episodeNumber")
                ):
                    yield candidate(base, e["episodeFile"], roots, e)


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
