"""Provider adapters. Existing Arr titles are never adopted."""

import os
import time
import uuid
from datetime import datetime
from pathlib import Path

import requests

import connections
from lineup import Silo


class DownloadFailed(Exception):
    """A failed attempt, still eligible for tracking but never automatic resubmission."""


class Hold(Exception):
    """Condition requiring review, never a reason to retry a write."""


class ActiveDownload(Hold):
    """A download is present in the provider queue."""


def require(condition, reason):
    if not condition:
        raise Hold(reason)


def api(provider, method, route, body=None, **params):
    if method.upper() == "DELETE":
        require(
            not is_shared(provider)
            and connections.get(provider.upper() + "_DEDICATED") == "true",
            "Deletion requires a dedicated instance",
        )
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
    series = job["kind"] == "series"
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
    kind = "tv" if series else "movie"
    detail = api("seerr", "GET", f"/{kind}/{tid}")
    require(detail["id"] == tid, "Wrong title")
    info = detail.get("mediaInfo") or {}
    require(
        not info.get("requests") and info.get("status", 1) in (1, 4),
        "Existing Seerr activity",
    )
    payload = {"mediaType": kind, "mediaId": tid}
    if series:
        n = job["season"]
        require(
            any(s["seasonNumber"] == n for s in detail["seasons"]), "Unknown season"
        )
        require(
            not any(
                s["seasonNumber"] == n and s.get("status", 1) != 1
                for s in info.get("seasons", [])
            ),
            "Season already tracked",
        )
        payload["seasons"] = [n]
    return api("seerr", "POST", "/request", payload)["id"]


def is_shared(provider):
    return connections.get(provider.upper() + "_SHARED") == "true"


def roots(provider):
    tv = provider == "sonarr"
    name = "TVShows" if tv else "Movies"
    dedicated = connections.get(provider.upper() + "_DEDICATED") == "true"
    require(is_shared(provider) != dedicated, "Select exactly one instance mode")
    if dedicated:
        path = Path("/rewind") / name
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


def rewind_tag(provider, create=False):
    tags = api(provider, "GET", "/tag")
    match = next((t for t in tags if t["label"] == "rewind"), None)
    if not match and create:
        match = api(provider, "POST", "/tag", {"label": "rewind"})
    require(match and match["label"] == "rewind", "Replay ownership tag missing")
    return match["id"]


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
        path = root + "/rewind-" + uuid.uuid4().hex
        require(
            local.is_dir() and not os.path.lexists(local / Path(path).name),
            "Check temporary mount",
        )
        payload = dict(
            matches[0],
            path=path,
            rootFolderPath=root,
            monitored=False,
            qualityProfileId=job["quality"],
            addOptions={"monitor": "none", "searchForMissingEpisodes": False}
            if tv
            else {"searchForMovie": False},
        )
        if shared_instance:
            payload["tags"] = [rewind_tag(provider, True)]
        if tv:
            payload["seasonFolder"] = True
            for season in payload.get("seasons", []):
                season["monitored"] = False
        obj = api(provider, "POST", route, payload)
        require(
            obj["path"] == path and obj[field] == tid, "Provider changed path or ID"
        )
        db.execute(
            "INSERT INTO parents VALUES(?,?,?,?,?)",
            (provider, tid, url, obj["id"], path),
        )
        db.commit()
    require(Path(obj["path"]).parent == remote, "Root changed")
    if shared_instance:
        require(
            obj.get("tags") == [rewind_tag(provider)], "Tag changed, title protected"
        )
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
    episodes = api("sonarr", "GET", "/episode", seriesId=obj["id"])
    for _ in range(5):
        if not wait or episodes:
            break
        time.sleep(2)
        episodes = api("sonarr", "GET", "/episode", seriesId=obj["id"])
    hits = [
        e
        for e in episodes
        if e["seasonNumber"] == job["season"] and e["episodeNumber"] == job["episode"]
    ]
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


def submit(job, db):
    p = job["provider"]
    if p in ("silo", "seerr"):
        return shared(job)
    obj = parent(job, db, True)
    if p == "sonarr":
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
