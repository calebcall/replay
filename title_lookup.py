"""Read-only Arr searches. A title match is never an automatic request approval."""

import json
import logging
import threading
import time
from contextlib import closing

import requests

import connections
import providers
from library import normalize

ARR = {"sonarr": ("/series/lookup", "tvdbId"), "radarr": ("/movie/lookup", "tmdbId")}
pending = threading.Event()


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


def scan(db, proposals):
    seen = set()
    offline = set()
    matched = 0
    for j in proposals:
        if pending.is_set() or connections.stale():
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
                pending.wait(0.5)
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


def worker(connect, load):
    while pending.wait():
        pending.clear()
        connections.snapshot()
        try:
            with closing(connect()) as db:
                scan(db, load(db, "report", {}).get("proposals", []))
        except Exception:
            logging.exception("Could not refresh Replay title matches")


def approvals(cfg, matches):
    choices = {}
    for (provider, label), row in matches.items():
        if not row["choice"]:
            continue
        hit = json.loads(row["choice"])
        field = "tvdb" if provider == "sonarr" else "tmdb"
        name = hit["title"] + (f" ({hit['year']})" if hit.get("year") else "")
        choices[label, field] = dict(
            label=label,
            field=field,
            id=hit["id"],
            title=name,
            provider=provider.capitalize(),
            approved=False,
        )
    for label, ids in cfg["mapping"].items():
        for field, tid in ids.items():
            choice = choices.get((label, field))
            if choice and choice["id"] == tid:
                choice["approved"] = True
            else:
                choices[label, field] = dict(
                    label=label,
                    field=field,
                    id=tid,
                    title=label.split(":", 1)[-1],
                    provider=field.upper(),
                    approved=True,
                )
    return sorted(
        choices.values(), key=lambda c: (not c["approved"], c["title"].casefold())
    )
