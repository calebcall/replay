"""Read-only Arr searches. Resolve missing titles before automatic requests."""

import json
import logging
import time

import requests

import connections
import providers
from library import normalize

ARR = {"sonarr": ("/series/lookup", "tvdbId"), "radarr": ("/movie/lookup", "tmdbId")}


def selected(db, j):
    row = db.execute(
        "SELECT choice FROM title_matches WHERE provider=? AND label=?",
        (j["provider"], j["label"]),
    ).fetchone()
    return json.loads(row[0]) if row and row[0] else None


def search(j, term):
    route, field = ARR[j["provider"]]
    rows = providers.api(j["provider"], "GET", route, term=term)
    providers.require(isinstance(rows, list), "Unexpected provider response")
    found = {}
    for item in rows:
        tid = item.get(field)
        title = item.get("title")
        if (
            type(tid) != int
            or not 0 < tid < 2**31
            or not isinstance(title, str)
            or not title.strip()
        ):
            continue
        year = item.get("year") or None
        if j["provider"] == "radarr" and j["year"] and year != j["year"]:
            continue
        found[tid] = dict(
            id=tid,
            title=title,
            year=year,
            network=item.get("network") or item.get("studio") or "",
        )
    return list(found.values())


def lookup(db, j, term="", refresh=False):
    key = (j["provider"], j["label"])
    row = db.execute(
        "SELECT * FROM title_matches WHERE provider=? AND label=?", key
    ).fetchone()
    if row and not refresh and row["choice"]:
        return [json.loads(row["choice"])]
    cached = row and not refresh and row["updated"] > time.time() - 21600
    query = term or j["title"]
    results = json.loads(row["results"]) if cached else search(j, query)
    # Keep region and year qualifiers. Filename parsing discards both.
    target = normalize(query)
    exact = [c for c in results if target and normalize(c["title"]) == target]
    choices = exact or results
    original = target == normalize(j["title"])
    # XMLTV episode years are air dates, not series premiere years.
    unique = original and len(exact) == 1 and (j["provider"] == "sonarr" or j["year"])
    choice = json.dumps(exact[0]) if unique else None
    if cached and not choice and choices == results:
        return choices
    updated = row["updated"] if cached else (int(time.time()) if original else 0)
    providers.require(not connections.stale(), "Connection changed. Retry the search.")
    db.execute(
        """INSERT INTO title_matches(provider,label,choice,results,updated)
        VALUES(?,?,?,?,?) ON CONFLICT(provider,label) DO UPDATE SET
        results=excluded.results, updated=excluded.updated,
        choice=coalesce(title_matches.choice,excluded.choice)""",
        (*key, choice, json.dumps(choices), updated),
    )
    db.commit()
    return choices


def choose(db, j, tid):
    db.execute("BEGIN IMMEDIATE")
    row = db.execute(
        "SELECT results FROM title_matches WHERE provider=? AND label=?",
        (j["provider"], j["label"]),
    ).fetchone()
    choice = (
        next((c for c in json.loads(row[0]) if c["id"] == tid), None) if row else None
    )
    providers.require(choice, "Results changed. Search again and choose a title.")
    db.execute(
        "UPDATE title_matches SET choice=? WHERE provider=? AND label=?",
        (json.dumps(choice), j["provider"], j["label"]),
    )
    db.commit()
    return choice


def scan(db, proposals, cancel):
    seen = set()
    offline = set()
    matched = 0
    for j in proposals:
        if cancel.is_set() or connections.stale():
            break
        p = j["provider"]
        if (
            p not in ARR
            or p in offline
            or j["external"]
            or j["label"] in seen
            or not connections.get(p.upper() + "_KEY")
            or j["last_end"] <= time.time()
        ):
            continue
        seen.add(j["label"])
        try:
            before = db.total_changes
            lookup(db, j)
            if selected(db, j):
                matched += 1
            if db.total_changes != before:
                cancel.wait(0.5)
        except (
            requests.RequestException,
            providers.Hold,
            ValueError,
            TypeError,
            AttributeError,
        ):
            offline.add(p)
            logging.warning("Title lookup paused for %s until the next scan", p)

    print(
        f"Replay title lookup checked={len(seen)} matched={matched} offline={len(offline)}",
        flush=True,
    )


def automatic_id(db, j, cache):
    """Only use an identified title with a compatible season or movie year."""
    p = j["provider"]
    series = j["kind"] == "series"
    if series:
        if not j["season"] or not j["source_episode"]:
            return
    elif not j["year"]:
        return
    if p == "silo":
        if p not in cache:
            cache[p] = providers.Silo()
        slot = dict(j, episode=j["source_episode"])
        cache[p].resolve(slot)
        if slot.get("status") == "Proposed":
            return slot["tmdb"]
        return
    if p == "seerr":
        key = (p, j["label"])
        if key not in cache:
            page = providers.api(p, "GET", "/search", query=j["title"], page=1)
            hits = {
                hit["id"]
                for hit in page["results"]
                if hit["mediaType"] == ("tv" if series else "movie")
                and (hit.get("name" if series else "title") or "").strip().casefold()
                == j["title"].strip().casefold()
                and (series or (hit.get("releaseDate") or "")[:4] == str(j["year"]))
            }
            cache[key] = (
                hits.pop() if len(hits) == 1 and page["totalPages"] == 1 else None
            )
        tid = cache[key]
        if type(tid) is int and tid > 0:
            providers.seerr_payload(dict(j, external=tid))
            return tid
        return
    match = selected(db, j)
    if not match:
        return
    tid = match["id"]
    route, field = ARR[p]
    key = (p, tid)
    if key not in cache:
        hits = providers.api(p, "GET", route, term=f"{j['identifier']}:{tid}")
        cache[key] = hits[0] if len(hits) == 1 else {}
    hit = cache[key]
    if (
        hit.get(field) != tid
        or hit.get("title", "").casefold() != match["title"].casefold()
        or (match.get("year") and match["year"] != hit.get("year"))
    ):
        return
    if series:
        if not any(s["seasonNumber"] == j["season"] for s in hit.get("seasons", [])):
            return
    elif hit.get("year") != j["year"]:
        return
    if (
        hit.get("id")
        and not db.execute(
            "SELECT 1 FROM parents WHERE provider=? AND external=? AND remote=?",
            (p, tid, hit["id"]),
        ).fetchone()
    ):
        raise providers.ExistingTitle("Existing provider title protected")
    return tid
