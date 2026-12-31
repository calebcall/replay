"""Read-only candidates from the libraries mounted in file mode."""

import logging
from collections import Counter
from pathlib import Path

import requests

import providers
from broadcast import shared_genres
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


def entries(provider, slots):
    roots = providers.roots(provider)
    series = provider == "sonarr"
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
            continue
        if not (row.get("statistics") or {}).get("episodeFileCount"):
            continue
        episodes = providers.api(
            provider, "GET", "/episode", seriesId=row["id"], includeEpisodeFile="true"
        )
        counts = Counter(e.get("episodeFileId") for e in episodes)
        for e in episodes:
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


def load(channels, rules):
    pool = []
    for kind, provider in (("series", "sonarr"), ("movie", "radarr")):
        slots = [
            s
            for key, ch in channels.items()
            if rules.get(key) == "smart"
            for s in ch["slots"]
            if s["kind"] == kind and s["status"] == "No file match" and s.get("genres")
        ]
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
