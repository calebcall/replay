"""Provider adapters. Direct Arr instances are reserved for Rewind."""

import os
import uuid
import time
from datetime import datetime
from pathlib import Path

import requests

from lineup import Silo

env = os.environ


class Hold(Exception):
    """Condition requiring review, never a reason to retry a write."""


def require(condition, reason):
    if not condition:
        raise Hold(reason)


def api(provider, method, route, body=None, **params):
    prefix = provider.upper()
    url = env.get(prefix + "_URL", "").rstrip("/")
    key = env.get(prefix + "_KEY")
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
    require(200 <= r.status_code < 300, f"Provider HTTP {r.status_code}")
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


def parent(job, db, create=False):
    provider = job["provider"]
    tv = provider == "sonarr"
    route = "/series" if tv else "/movie"
    field = "tvdbId" if tv else "tmdbId"
    tid = job["external"]
    root = "/rewind/" + ("TVShows" if tv else "Movies")
    require(
        env.get(provider.upper() + "_DEDICATED") == "true",
        "Dedicated instance required",
    )
    url = env.get(provider.upper() + "_URL", "").rstrip("/")
    row = db.execute(
        "SELECT * FROM parents WHERE provider=? AND external=?", (provider, tid)
    ).fetchone()
    if row:
        require(row["url"] == url, "Instance changed")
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
        path = root + "/rewind-" + uuid.uuid4().hex
        require(
            Path(root).is_dir() and not Path(path).exists(), "Check temporary mount"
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
    require(obj[field] == tid and not obj["monitored"], "Protected or monitored title")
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
        cmd = dict(name="EpisodeSearch", episodeIds=[ep["id"]])
    else:
        require(not obj["hasFile"], "Already on disk")
        cmd = dict(name="MoviesSearch", movieIds=[obj["id"]])
    return api(p, "POST", "/command", cmd)["id"]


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
        return None
    file = api(p, "GET", route + str(fid))
    path = Path(file["path"])
    require(
        file["id"] == fid
        and path.is_absolute()
        and path.resolve() == path
        and path.is_relative_to(obj["path"])
        and path.is_file(),
        "File outside managed directory",
    )
    if job["state"] == "Pending":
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
            history, job["created"], str(path), ep["id"] if p == "sonarr" else None
        )
    stat = path.stat()
    require(stat.st_size == file["size"] and stat.st_size > 0, "File changing")
    return dict(
        file_id=fid,
        path=str(path),
        size=stat.st_size,
        identity=f"{stat.st_dev}:{stat.st_ino}:{stat.st_mtime_ns}",
        route=route + str(fid),
    )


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
