"""Provider adapters. Existing Arr titles are never adopted."""

import json
import os
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

import requests

import connections
from lineup import Silo


class DownloadFailed(Exception):
    """A failed attempt, still eligible for tracking but never automatic resubmission."""


class Hold(Exception):
    """Condition requiring review, never a reason to retry a write."""


class ExistingTitle(Hold):
    """A title already in the provider without a Replay ownership record."""


class ActiveDownload(Hold):
    """A download is present in the provider queue."""


def require(condition, reason):
    if not condition:
        raise Hold(reason)


_import_reads = ContextVar("import_reads", default=None)


@contextmanager
def import_reads():
    """Reuse series-wide results only within a single read-only import pass."""
    reader = lru_cache(maxsize=12)(_request)
    token = _import_reads.set(reader)
    try:
        yield
    finally:
        _import_reads.reset(token)
        reader.cache_clear()


def api(provider, method, route, body=None, **params):
    # A shared instance never accepts a generic delete. Only the retention
    # worker may remove a verified file, via remove_verified_file below.
    if method.upper() == "DELETE":
        require(
            not is_shared(provider)
            and connections.get(provider.upper() + "_DEDICATED") == "true",
            "Shared provider requires verified file ownership",
        )
    reader = _import_reads.get()
    if (
        reader is not None
        and provider == "sonarr"
        and method == "GET"
        and body is None
        and (
            route in ("/episode", "/queue/details", "/history/series")
            or route.startswith(("/series/", "/command/"))
        )
    ):
        return reader(provider, method, route, body, **params)
    return _request(provider, method, route, body, **params)


def _request(provider, method, route, body=None, **params):
    prefix = provider.upper()
    url = connections.get(prefix + "_URL", "").rstrip("/")
    key = connections.get(prefix + "_KEY")
    require(url and key, "Missing provider settings")
    version = "/api/v1" if provider == "seerr" else "/api/v3"
    r = requests.request(
        method,
        url + version + route,
        params=params,
        json=body,
        headers={"X-Api-Key": key},
        timeout=20,
        allow_redirects=False,
    )
    require(
        200 <= r.status_code < 300, f"Provider {method} {route} HTTP {r.status_code}"
    )
    return r.json() if r.content else {}


def shared(job):
    tid = job["external"]
    if job["provider"] == "silo":
        slot = dict(job, body=None)
        silo = Silo()
        silo.pins = {job["label"]: tid}
        silo.resolve(slot)
        require(slot.get("body"), "Silo did not offer request")
        r = silo.session.post(
            silo.url + "/requests", json=slot["body"], timeout=20, allow_redirects=False
        )
        require(r.status_code == 201, f"Silo HTTP {r.status_code}")
        return r.json().get("id")
    payload = seerr_payload(job)
    result = api("seerr", "POST", "/request", payload)
    require(
        type(result.get("id")) is int and result["id"] > 0,
        "Check Seerr for an unconfirmed request",
    )
    return result["id"]


def seerr_payload(job):
    """Re-check remote availability immediately before submitting."""
    series = job["kind"] == "series"
    kind = "tv" if series else "movie"
    tid = job["external"]
    detail = api("seerr", "GET", f"/{kind}/{tid}")
    title = detail.get("name" if series else "title") or ""
    require(
        detail.get("id") == tid
        and title.strip().casefold() == job["title"].strip().casefold(),
        "Seerr title does not match the guide",
    )
    info = detail.get("mediaInfo") or {}
    requests_for_title = info.get("requests") or []
    payload = {"mediaType": kind, "mediaId": tid}
    if not series:
        require(
            job["year"] and (detail.get("releaseDate") or "")[:4] == str(job["year"]),
            "Seerr release year does not match the guide",
        )
        require(
            not requests_for_title and info.get("status", 1) == 1,
            "Movie already available, requested or unavailable for requests",
        )
        return payload
    number = job["season"]
    require(
        number > 0 and any(s["seasonNumber"] == number for s in detail["seasons"]),
        "Unknown season",
    )
    require(
        info.get("status", 1) in (1, 2, 3, 4),
        "Series already available or unavailable for requests",
    )
    for existing in requests_for_title:
        seasons = existing.get("seasons")
        require(
            seasons
            and all(s.get("seasonNumber") not in (None, number) for s in seasons),
            "Season already requested in Seerr",
        )
    require(
        not any(
            s["seasonNumber"] == number and s.get("status") != 1
            for s in info.get("seasons") or []
        ),
        "Season already tracked in Seerr",
    )
    if info.get("status") in (2, 3, 4):
        require(
            requests_for_title or info.get("seasons"),
            "Cannot verify Seerr season availability",
        )
    payload["seasons"] = [number]
    return payload


def seerr_status(job):
    remote = int(job["remote"])
    data = api("seerr", "GET", f"/request/{remote}")
    media = data["media"]
    tv = job["kind"] == "series"
    require(
        data["id"] == remote
        and data["type"] == ("tv" if tv else "movie")
        and media["tmdbId"] == job["external"]
        and not data.get("is4k"),
        "Verify Seerr request identity",
    )
    state = data["status"]
    availability = media["status"]
    if tv:
        n = job["season"]
        season = next((s for s in data["seasons"] if s["seasonNumber"] == n), None)
        require(season, "Verify requested season in Seerr")
        if state == 2 and season.get("status") in (3, 4, 5):
            state = season["status"]
        availability = next(
            (s["status"] for s in media.get("seasons", []) if s["seasonNumber"] == n),
            5 if availability == 5 else 1,
        )
    if state in (3, 4):
        return "Declined" if state == 3 else "Request failed"
    if state == 5 or availability == 5:
        return "Available"
    if state == 1:
        return "Awaiting approval"
    require(state == 2, "Unknown Seerr request status")
    return {
        1: "Approved",
        2: "Approved",
        3: "Processing",
        4: "Partially available",
        6: "Blocked",
        7: "Deleted in Seerr",
    }.get(availability, "Check Seerr")


def is_shared(provider):
    return connections.get(provider.upper() + "_SHARED") == "true"


def roots(provider):
    tv = provider == "sonarr"
    name = "TVShows" if tv else "Movies"
    dedicated = connections.get(provider.upper() + "_DEDICATED") == "true"
    require(is_shared(provider) != dedicated, "Select exactly one instance mode")
    if dedicated:
        path = Path("/replay") / name
        return path, path
    root = Path(connections.get(provider.upper() + "_ROOT", ""))
    require(
        root.is_absolute() and root != Path("/") and ".." not in root.parts,
        "Missing or invalid provider root",
    )
    return root, Path("/media") / name


def check_provider(provider, quality):
    remote, local = roots(provider)
    status = api(provider, "GET", "/system/status")
    require(status["appName"].lower() == provider, "Unexpected provider")
    folders = api(provider, "GET", "/rootfolder")
    require(
        any(Path(f["path"]) == remote and f.get("accessible", True) for f in folders),
        "Check provider root",
    )
    require(local.is_dir() and not local.is_symlink(), "Check local mount")
    profiles = api(provider, "GET", "/qualityprofile")
    profile = next((p for p in profiles if p["id"] == quality), None)
    require(profile, "Unknown quality profile")
    return f"Connected · {status['version']} · {profile['name']}"


def provider_status(cfg):
    results = {}
    for kind, provider in (("series", "sonarr"), ("movie", "radarr")):
        if not is_shared(provider):
            continue
        try:
            results[provider] = check_provider(provider, cfg[kind + "_quality"])
        except Hold as exc:
            results[provider] = str(exc)
        except Exception:
            results[provider] = "Could not verify connection"
    return results


def original_tags(provider, tid, path, db):
    row = db.execute(
        "SELECT tags FROM parent_tags WHERE provider=? AND external=?", (provider, tid)
    ).fetchone()
    if row:
        return json.loads(row["tags"])
    # Only older installs created a Replay directory and tag. Never infer
    # ownership of an untagged title from a missing database record.
    require(
        re.fullmatch(r"replay-[0-9a-f]{32}", path.name),
        "Protected · missing ownership record",
    )
    tags = api(provider, "GET", "/tag")
    legacy = [t["id"] for t in tags if t["label"] == "replay"]
    require(len(legacy) == 1, "Replay ownership tag missing")
    return legacy


def title_folder(path, remote, local):
    folder = Path(path)
    require(
        folder != remote and folder.is_relative_to(remote) and ".." not in folder.parts,
        "Root changed",
    )
    mounted = local / folder.relative_to(remote)
    require(mounted.resolve() == mounted, "Title folder contains a symlink")
    return mounted


def tag_id(provider, label):
    require(re.fullmatch("[a-z0-9-]{1,64}", label), "Invalid provider tag")
    tags = api(provider, "GET", "/tag")
    matches = [t for t in tags if t["label"].lower() == label]
    require(len(matches) <= 1, "Ambiguous provider tag")
    tag = matches[0] if matches else api(provider, "POST", "/tag", {"label": label})
    require(
        tag.get("label", "").lower() == label
        and type(tag.get("id")) is int
        and tag["id"] > 0,
        "Cannot verify provider tag",
    )
    return tag["id"]


def parent(job, db, create=False):
    provider = job["provider"]
    tv = provider == "sonarr"
    route = "/series" if tv else "/movie"
    field = "tvdbId" if tv else "tmdbId"
    tid = job["external"]
    remote, local = roots(provider)
    root = str(remote)
    shared_instance = is_shared(provider)
    url = connections.get(provider.upper() + "_URL", "").rstrip("/")
    row = db.execute(
        "SELECT * FROM parents WHERE provider=? AND external=?", (provider, tid)
    ).fetchone()
    if row:
        previous = connections.get(provider.upper() + "_PREVIOUS_URL", "").rstrip("/")
        require(
            row["url"] == url
            or (shared_instance and previous and row["url"] == previous),
            "Instance changed",
        )
        obj = api(provider, "GET", route + "/" + str(row["remote"]))
        require(
            obj["id"] == row["remote"] and obj["path"] == row["path"],
            "Ownership changed",
        )
    else:
        require(create, "No ownership record")
        require(
            not api(provider, "GET", route, **{field: tid}),
            "Existing provider title protected",
        )
        lookup = "tvdb" if tv else "tmdb"
        results = api(provider, "GET", route + "/lookup", term=f"{lookup}:{tid}")
        matches = [m for m in results if m.get(field) == tid and not m.get("id")]
        require(len(matches) == 1, "Unknown or existing title")
        if shared_instance:
            check_provider(provider, job["quality"])
        require(local.is_dir() and not local.is_symlink(), "Check library mount")
        # A provider can create an empty directory during the POST. Remember
        # existing names first so unmanaged library folders stay protected.
        existing = set(os.listdir(local))
        payload = dict(
            matches[0],
            rootFolderPath=root,
            monitored=False,
            qualityProfileId=job["quality"],
            addOptions={"monitor": "none", "searchForMissingEpisodes": False}
            if tv
            else {"searchForMovie": False},
        )
        # Let the provider build its own path and keep its season-folder default.
        for key in ("path", "folderName", "tags"):
            payload.pop(key, None)
        if job.get("request_tag"):
            payload["tags"] = [tag_id(provider, job["request_tag"])]
        if tv:
            for season in payload.get("seasons", []):
                season["monitored"] = False
        obj = api(provider, "POST", route, payload)
        require(
            obj[field] == tid and obj.get("id") and obj.get("path"),
            "Unexpected provider title",
        )
        if job.get("request_tag"):
            require(
                payload["tags"][0] in obj.get("tags", []),
                f"{provider.capitalize()} did not apply the requested tag",
            )
        mounted = title_folder(obj["path"], remote, local)
        require(
            (
                mounted.name not in existing
                if mounted.parent == local
                else not mounted.exists()
            )
            and not obj.get("hasFile")
            and not obj.get("movieFileId")
            and not (obj.get("statistics") or {}).get("episodeFileCount"),
            "Existing library folder protected",
        )
        with db:
            db.execute(
                "INSERT INTO parents VALUES(?,?,?,?,?)",
                (provider, tid, url, obj["id"], obj["path"]),
            )
            db.execute(
                "INSERT INTO parent_tags VALUES(?,?,?)",
                (provider, tid, json.dumps(sorted(obj.get("tags", [])))),
            )
    if row:
        title_folder(obj["path"], remote, local)
    if shared_instance:
        expected = original_tags(provider, tid, Path(obj["path"]), db)
        require(sorted(obj.get("tags", [])) == expected, "Tag changed, title protected")
        require(
            not any(s.get("monitored") for s in obj.get("seasons", [])),
            "Season monitored",
        )
    require(obj[field] == tid and not obj["monitored"], "Protected or monitored title")
    if row and row["url"] != url:
        # Only rebind an explicitly approved shared endpoint after all ownership checks.
        db.execute(
            "UPDATE parents SET url=? WHERE provider=? AND external=? AND url=?",
            (url, provider, tid, row["url"]),
        )
        db.commit()
    return obj


def episode(obj, job, wait=False):
    # Sonarr can return a partial episode list while importing a new series.
    for attempt in range(16 if wait else 1):
        if attempt:
            time.sleep(2)
        episodes = api("sonarr", "GET", "/episode", seriesId=obj["id"])
        hits = [
            e
            for e in episodes
            if e["seasonNumber"] == job["season"]
            and e["episodeNumber"] == job["episode"]
        ]
        if hits:
            break
    require(
        len(hits) == 1 and not hits[0]["monitored"], "Episode unavailable or monitored"
    )
    ep = hits[0]
    if ep.get("episodeFileId"):
        require(
            sum(e.get("episodeFileId") == ep["episodeFileId"] for e in episodes) == 1,
            "Shared episode file",
        )
    return ep


class SeasonSearch(NamedTuple):
    command: int
    episodes: list[tuple[int, int]]


def submit_season(obj, job):
    """Search one unmonitored season. Establish each missing target before the write."""
    series, number = obj["id"], job["season"]
    require(number > 0, "Choose a numbered season")
    expected = set(job.get("season_episodes", [job["episode"]]))
    total = next(
        (
            (s.get("statistics") or {}).get("totalEpisodeCount", 0)
            for s in obj.get("seasons", [])
            if s["seasonNumber"] == number
        ),
        0,
    )
    for attempt in range(16):
        if attempt:
            time.sleep(2)
        rows = api("sonarr", "GET", "/episode", seriesId=series, seasonNumber=number)
        episodes = [row for row in rows if row["seasonNumber"] == number]
        if len(episodes) >= total and expected.issubset(
            e["episodeNumber"] for e in episodes
        ):
            break
    else:
        raise Hold("Season metadata incomplete")
    targets = [(e["episodeNumber"], e["id"]) for e in episodes]
    require(
        job["episode"] in expected
        and all(
            type(n) is int and n > 0 and type(t) is int and t > 0 for n, t in targets
        )
        and len({n for n, _ in targets})
        == len(targets)
        == len({t for _, t in targets}),
        "Season metadata unavailable or ambiguous",
    )
    require(
        all(
            e.get("seriesId", series) == series
            and e["monitored"] is False
            and e["hasFile"] is False
            and not e.get("episodeFileId")
            for e in episodes
        ),
        "Season contains monitored or existing episodes",
    )
    queued = api("sonarr", "GET", "/queue/details", seriesId=series)
    ids = {t for _, t in targets}
    require(
        all(
            i.get("episodeId")
            and i["episodeId"] not in ids
            and not i.get("isFullSeason")
            and not i.get("episodeIds")
            for i in queued
        ),
        "Season already has an active or unidentified download",
    )
    require(not connections.stale(), "Settings changed")
    # Sonarr's SeasonSearch filters out unmonitored episodes. Explicit IDs
    # let us request the entire season without changing monitoring settings.
    targets.sort()
    cmd = {"name": "EpisodeSearch", "episodeIds": [target for _, target in targets]}
    command = api("sonarr", "POST", "/command", cmd)["id"]
    require(
        type(command) is int and command > 0,
        "Check Sonarr for an unconfirmed season search",
    )
    return SeasonSearch(command, targets)


def submit(job, db):
    p = job["provider"]
    if p in ("silo", "seerr"):
        return shared(job)
    obj = parent(job, db, True)
    if p == "sonarr":
        if job.get("whole_season"):
            return submit_season(obj, job)
        ep = episode(obj, job, wait=True)
        require(not ep["hasFile"], "Already on disk")
        queued = api("sonarr", "GET", "/queue/details", seriesId=obj["id"])
        require(
            not any(i.get("episodeId") in (None, 0, ep["id"]) for i in queued),
            "Episode already has an active download",
        )
        cmd = {"name": "EpisodeSearch", "episodeIds": [ep["id"]]}
    else:
        require(not obj["hasFile"], "Already on disk")
        cmd = {"name": "MoviesSearch", "movieIds": [obj["id"]]}
    return api(p, "POST", "/command", cmd)["id"]


def track_attempt(job, queued, history):
    # Match failures to grabs for this request, independent of API sort order.
    events = sorted(
        (datetime.fromisoformat(r["date"]).timestamp(), r.get("id", 0), n, r)
        for n, r in enumerate(history)
        if r.get("downloadId") and r["eventType"] in ("grabbed", "downloadFailed")
    )
    grabs = {}
    failed = {}
    for stamp, _, _, r in events:
        if stamp < job["created"]:
            continue
        key = r["downloadId"]
        if r["eventType"] == "grabbed":
            grabs[key] = stamp
            failed.pop(key, None)
        elif key in grabs:
            failed[key] = r
    latest = max(grabs, key=grabs.get, default=None)
    for item in sorted(
        queued, key=lambda i: grabs.get(i.get("downloadId"), 0), reverse=True
    ):
        key = item.get("downloadId")
        size = item.get("size", 0)
        if key in failed or (
            latest in failed
            and key in grabs
            and not size
            and item.get("status") == "downloading"
        ):
            continue
        status = item.get("status", "pending")
        if status == "failed" or item.get("trackedDownloadState") == "failed":
            continue
        pct = (
            f" · {100 * (1 - item['sizeleft'] / size):.1f}%"
            if size and item.get("sizeleft") is not None
            else ""
        )
        raise ActiveDownload(
            f"{job['provider'].capitalize()} queue · {status} · {item.get('trackedDownloadState', '')}{pct}"
        )
    if latest in failed:
        data = failed[latest].get("data") or {}
        reason = (
            "health check failed"
            if "Delete Status: HEALTH" in data.get("message", "")
            else "download failed"
        )
        raise DownloadFailed(
            f"{data.get('downloadClientName') or job['provider']} · {reason}"
        )
    if queued:
        raise DownloadFailed("Download client reported failure")
    status = api(job["provider"], "GET", "/command/" + str(int(job["remote"])))[
        "status"
    ]
    if status in ("failed", "aborted", "cancelled"):
        raise DownloadFailed("Search " + status)
    raise Hold("Search " + status + " · waiting for file")


def remember_search(job, db, target):
    """Capture command timing while Arr still has its short-lived command record."""
    if not is_shared(job["provider"]) or not job.get("remote"):
        return
    row = db.execute("SELECT ended FROM searches WHERE job=?", (job["id"],)).fetchone()
    if not row or row["ended"] is not None:
        return
    try:
        command = api(job["provider"], "GET", "/command/" + str(int(job["remote"])))
        if command["status"] != "completed" or command["id"] != int(job["remote"]):
            return
        name, field = (
            ("EpisodeSearch", "episodeIds")
            if job["provider"] == "sonarr"
            else ("MoviesSearch", "movieIds")
        )
        members = db.execute(
            """SELECT member.job, member.episode_id FROM season_jobs member
            JOIN season_jobs src ON src.request_id=member.request_id
            WHERE src.job=? ORDER BY member.job""",
            (job["id"],),
        ).fetchall()
        targets = dict(members) if members else {job["id"]: target}
        if (
            targets[job["id"]] != target
            or command["name"] != name
            or command["body"][field] != list(targets.values())
        ):
            return
        start, end = (
            datetime.fromisoformat(command[k]).timestamp() for k in ("started", "ended")
        )
        if job["created"] <= start <= end:
            db.executemany(
                "UPDATE searches SET started=?,ended=?,target=? WHERE job=? AND ended IS NULL",
                [(start, end, episode_id, jid) for jid, episode_id in targets.items()],
            )
            db.commit()
    except (Hold, requests.RequestException, ValueError, KeyError, TypeError):
        # Missing proof prevents cleanup, not import tracking.
        return


# Arr does not carry the original command ID into automatic retries.
# Require a short handoff plus explicit failure and search evidence.
RETRY_HANDOFF_SECONDS = 120


def verified_import(events, proof):
    """Trace a single imported download through consecutive failed attempts."""

    def stamp(event):
        return datetime.fromisoformat(event["date"]).timestamp()

    history = sorted(
        (
            e
            for e in events
            if e["eventType"] in ("grabbed", "downloadFailed", "downloadFolderImported")
        ),
        key=stamp,
    )
    ambiguous = "Protected · missing or ambiguous download history"
    require(history and len(history) % 2 == 0, ambiguous)
    seen = set()
    failed_at = None
    for i in range(0, len(history), 2):
        grab, outcome = history[i : i + 2]
        download = grab.get("downloadId")
        final = i + 2 == len(history)
        require(
            grab["eventType"] == "grabbed"
            and isinstance(download, str)
            and download.strip()
            and download not in seen
            and outcome.get("downloadId") == download
            and outcome["eventType"]
            == ("downloadFolderImported" if final else "downloadFailed")
            and stamp(grab) <= stamp(outcome),
            ambiguous,
        )
        seen.add(download)
        data = grab.get("data") or {}
        if failed_at is None:
            require(
                proof["started"] <= stamp(grab) <= proof["ended"],
                "Protected · grab outside Replay search",
            )
            if not final:
                require(
                    data.get("releaseSource") == "UserInvokedSearch",
                    "Protected · unverified initial search",
                )
        else:
            require(
                data.get("releaseSource") == "Search"
                and 0 < stamp(grab) - failed_at <= RETRY_HANDOFF_SECONDS,
                "Protected · unverified automatic retry",
            )
        if final:
            return outcome
        failed_at = stamp(outcome)


def verify_shared_file(job, db, file):
    p = job["provider"]
    proof = db.execute("SELECT * FROM searches WHERE job=?", (job["id"],)).fetchone()
    require(
        proof and proof["ended"] is not None, "Protected · unverified Replay search"
    )
    obj = parent(job, db)
    remote, local = roots(p)
    tv = p == "sonarr"
    target = episode(obj, job)["id"] if tv else obj["id"]
    require(proof["target"] == target, "Protected · search target changed")
    params = {"seriesId": obj["id"]} if tv else {"movieId": obj["id"]}
    queue = api(p, "GET", "/queue/details", **params)
    require(isinstance(queue, list), "Protected · unexpected provider queue")
    if tv:
        # Unknown targets (including season packs) may contain this episode.
        for item in queue:
            episode_id = item.get("episodeId")
            require(
                type(episode_id) is int
                and episode_id > 0
                and not item.get("isFullSeason")
                and not item.get("episodeIds"),
                "Protected · Sonarr queue target unclear",
            )
            require(
                episode_id != target, "Protected · this episode is in Sonarr’s queue"
            )
    else:
        require(not queue, "Protected · active provider queue")
    if tv:
        params["seasonNumber"] = job["season"]
    history = api(p, "GET", "/history/series" if tv else "/history/movie", **params)
    events = [
        r
        for r in history
        if r.get("episodeId" if tv else "movieId") == target
        and datetime.fromisoformat(r["date"]).timestamp() >= job["created"]
    ]
    imported = verified_import(events, proof)
    data = imported["data"]
    original = remote / Path(file["path"]).relative_to(local)
    require(
        str(data.get("fileId")) == str(file["file_id"])
        and data.get("importedPath") == str(original),
        "Protected · import does not match Replay search",
    )


def remove_verified_file(job, db, file):
    p = job["provider"]
    fid = file["file_id"]
    require(
        p in ("sonarr", "radarr") and type(fid) is int and fid > 0,
        "Invalid file target",
    )
    route = ("/episodefile/" if p == "sonarr" else "/moviefile/") + str(fid)
    require(
        file["route"] == route and not connections.stale(), "File or settings changed"
    )
    if is_shared(p):
        require(
            connections.get("AUTO_CLEANUP") == "verified"
            and connections.get(p.upper() + "_DEDICATED") != "true",
            "Shared cleanup disabled",
        )
        verify_shared_file(job, db, file)
        require(inspect_file(job, db) == file, "File changed")
        require(
            not connections.stale()
            and db.execute(
                "SELECT 1 FROM jobs WHERE id=? AND state='Review' AND pinned=0 AND candidate=? AND file_id=? AND path=? AND size=? AND identity=?",
                (
                    job["id"],
                    job["candidate"],
                    fid,
                    file["path"],
                    file["size"],
                    file["identity"],
                ),
            ).fetchone(),
            "Retention settings or file changed",
        )
        _request(p, "DELETE", route)
    else:
        api(p, "DELETE", route)


def inspect_file(job, db):
    p = job["provider"]
    obj = parent(job, db)
    if p == "sonarr":
        ep = episode(obj, job)
        fid = ep.get("episodeFileId")
        route = "/episodefile/"
    else:
        fid = obj.get("movieFileId") or (obj.get("movieFile") or {}).get("id")
        route = "/moviefile/"
    if job["state"] in ("Pending", "Failed"):
        remember_search(job, db, ep["id"] if p == "sonarr" else obj["id"])
    if not fid:
        if job.get("remote") and job["state"] != "Managed":
            if p == "sonarr":
                queued = api(p, "GET", "/queue/details", seriesId=obj["id"])
                queued = [i for i in queued if i.get("episodeId") == ep["id"]]
                history = api(
                    p,
                    "GET",
                    "/history/series",
                    seriesId=obj["id"],
                    seasonNumber=job["season"],
                )
                history = [r for r in history if r.get("episodeId") == ep["id"]]
            else:
                queued = api(p, "GET", "/queue/details", movieId=obj["id"])
                queued = [i for i in queued if i.get("movieId") == obj["id"]]
                history = api(p, "GET", "/history/movie", movieId=obj["id"])
            track_attempt(job, queued, history)
        return None
    file = api(p, "GET", route + str(fid))
    original = Path(file["path"])
    remote, local = roots(p)
    require(
        original.is_relative_to(obj["path"]) and ".." not in original.parts,
        "Outside provider title",
    )
    path = local / original.relative_to(remote)
    require(
        file["id"] == fid
        and path.is_absolute()
        and path.resolve() == path
        and path.is_relative_to(local)
        and path.is_file(),
        "File outside managed directory",
    )
    if job["state"] in ("Pending", "Failed"):
        history = (
            api(
                p,
                "GET",
                "/history/series",
                seriesId=obj["id"],
                seasonNumber=job["season"],
            )
            if p == "sonarr"
            else api(p, "GET", "/history/movie", movieId=obj["id"])
        )
        verify_import(
            history, job["created"], str(original), ep["id"] if p == "sonarr" else None
        )
    stat = path.stat()
    require(stat.st_size == file["size"] and stat.st_size > 0, "File changing")
    return {
        "file_id": fid,
        "path": str(path),
        "size": stat.st_size,
        "identity": f"{stat.st_dev}:{stat.st_ino}:{stat.st_mtime_ns}",
        "route": route + str(fid),
    }


def verify_import(history, created, path, episode_id):
    def relevant(row):
        return (
            row.get("downloadId")
            and (episode_id is None or row.get("episodeId") == episode_id)
            and datetime.fromisoformat(row["date"]).timestamp() >= created
        )

    downloads = {
        r["downloadId"] for r in history if r["eventType"] == "grabbed" and relevant(r)
    }
    require(
        any(
            r["eventType"] == "downloadFolderImported"
            and relevant(r)
            and r["downloadId"] in downloads
            and r["data"].get("importedPath") == path
            for r in history
        ),
        "No matching download and import history",
    )
