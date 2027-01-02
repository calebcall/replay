"""SQLite request journal and fail-closed retention policy."""

import json
import re
import sqlite3
import time
from collections import Counter
from datetime import datetime
from zoneinfo import ZoneInfo, available_timezones

import requests

import connections
import providers
import request_channels
import title_lookup
from lineup import DATA

# Exclude host-dependent files and placeholders from both the UI and form posts.
RESYNC_ZONES = sorted(available_timezones() - {"localtime", "Factory", "posixrules"})

OPTIONS = {
    "series": ["off", "sonarr", "silo", "seerr"],
    "movie": ["off", "radarr", "silo", "seerr"],
}
OPTIONAL_LIMITS = ("daily", "budget", "grace")
LIMITS = {
    "hours": (1, 336),
    "grace": (0, 8760),
    "daily": (0, 500),
    "budget": (0, 100000),
    "series_quality": (1, 10000),
    "movie_quality": (1, 10000),
}
DEFAULT = {
    "series": "off",
    "movie": "off",
    "hours": 48,
    "grace": 48,
    "sonarr_scope": "episode",
    "request_tag": "",
    "daily": 0,
    "timing": "bonus",
    "resync_time": "00:00",
    "resync_zone": "UTC",
    "budget": 500,
    "series_quality": 1,
    "movie_quality": 1,
    "channels": [],
    "mapping": {},
}


def connect():
    DATA.mkdir(exist_ok=True, parents=True)
    db = sqlite3.connect(DATA / "replay.db", timeout=10)
    db.row_factory = sqlite3.Row
    db.executescript("""
    CREATE TABLE IF NOT EXISTS title_matches(provider TEXT,label TEXT,choice TEXT,results TEXT,updated INTEGER,
        PRIMARY KEY(provider,label));
    CREATE TABLE IF NOT EXISTS local_sessions(digest TEXT PRIMARY KEY, username TEXT NOT NULL, expires INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS settings(name TEXT PRIMARY KEY,value TEXT);
    CREATE TABLE IF NOT EXISTS parents(provider TEXT,external INTEGER,url TEXT,remote INTEGER,path TEXT,PRIMARY KEY(provider,external));
    CREATE TABLE IF NOT EXISTS parent_tags(provider TEXT,external INTEGER,tags TEXT NOT NULL,
        PRIMARY KEY(provider,external));
    CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY, key TEXT, provider TEXT,external INTEGER,
      label TEXT,title TEXT,kind TEXT,season INTEGER,episode INTEGER,year INTEGER,state TEXT,created INTEGER,
      last_end INTEGER,remote TEXT,pinned INTEGER DEFAULT 0,file_id INTEGER,path TEXT,size INTEGER DEFAULT 0,
      identity TEXT,reason TEXT DEFAULT '',candidate INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS searches(job INTEGER PRIMARY KEY,once_only INTEGER NOT NULL,
        target INTEGER,started REAL,ended REAL);
    CREATE TABLE IF NOT EXISTS season_jobs(job INTEGER PRIMARY KEY, request_id INTEGER NOT NULL,
        episode_id INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS season_requests ON season_jobs(request_id);
    CREATE TABLE IF NOT EXISTS job_channels(job INTEGER,channel TEXT,last_end INTEGER,
        PRIMARY KEY(job,channel));
    CREATE TABLE IF NOT EXISTS deletion_times(job INTEGER PRIMARY KEY, removed_at INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS manual_cleanup(job INTEGER PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS channel_removals(job INTEGER PRIMARY KEY,removed_at INTEGER,skip_grace INTEGER);
    CREATE UNIQUE INDEX IF NOT EXISTS active_key ON jobs(key) WHERE state!='Removed';
    """)
    return db


def load(db, name, default):
    row = db.execute("SELECT value FROM settings WHERE name=?", (name,)).fetchone()
    return json.loads(row[0]) if row else default


def save(db, name, obj):
    db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (name, json.dumps(obj)))
    db.commit()


def settings(db):
    saved = load(db, "config", {})
    # Carry over the original Sonarr-only setting until the next settings save.
    if "sonarr_tag" in saved:
        saved.setdefault("request_tag", saved.pop("sonarr_tag"))
    return {**DEFAULT, **saved}


def section_settings(cfg, form, section):
    if section == "channels" and "channels" not in form:
        selected = sorted(set(form.getlist("channel_id")))
        # Channel rows are built in the browser, so an empty list alone may be a
        # page that failed to load. Clearing the lineup must be explicit.
        if not selected and form.get("clear_channels") != "1":
            raise ValueError("channels")
        if any(not key.strip() or "," in key for key in selected):
            raise ValueError("channels")
        return dict(cfg, channels=selected)
    fields = {
        "channels": ("channels",),
        "playback": ("timing", "resync_time"),
        # One shared zone for every local time: daily resync and the request limit.
        "zone": ("resync_zone",),
        "requests": ("series", "movie", "hours", "daily", "grace", "budget", "mapping"),
    }[section]
    data = dict(
        cfg, channels=",".join(cfg["channels"]), mapping=json.dumps(cfg["mapping"])
    )
    # Disabled number inputs are omitted from the POST. Zero remains the
    # single source of truth for enforcement, including older forms.
    data.update(
        {
            k: 0
            if k in OPTIONAL_LIMITS and form.get("disable_" + k) == "1"
            else form[k]
            for k in fields
        }
    )
    if section == "requests":
        fields += ("sonarr_scope", "request_tag")
        for key in ("sonarr_scope", "request_tag"):
            if key in form:
                data[key] = form[key]
    # A legacy server-clock selection must not block changes to other sections.
    # Only the fields for this section are copied back to the saved config.
    if section not in ("playback", "zone"):
        data["resync_zone"] = DEFAULT["resync_zone"]
    checked = validate(data, require_channels=section == "channels")
    result = {**cfg, **{k: checked[k] for k in fields}}
    if section == "requests":
        for key in OPTIONAL_LIMITS:
            previous = "previous_" + key
            if checked[key]:
                result.pop(previous, None)
            else:
                value = form.get(previous) or cfg[key] or cfg.get(previous)
                if value:
                    if not 1 <= int(value) <= LIMITS[key][1]:
                        raise ValueError(previous)
                    result[previous] = int(value)
    return result


def validate(data, *, require_channels=True):
    cfg = {
        k: 0 if k in OPTIONAL_LIMITS and data[k] == "" else int(data[k]) for k in LIMITS
    }
    cfg["sonarr_scope"] = data.get("sonarr_scope", "episode")
    cfg["request_tag"] = data.get("request_tag", "").strip().lower()
    if cfg["sonarr_scope"] not in ("episode", "season"):
        raise ValueError("sonarr_scope")
    if not re.fullmatch("[a-z0-9-]{0,64}", cfg["request_tag"]):
        raise ValueError("request_tag")
    for k, (lo, hi) in LIMITS.items():
        if not lo <= cfg[k] <= hi:
            raise ValueError(k)
    for k, opts in OPTIONS.items():
        if data[k] not in opts:
            raise ValueError(k)
        cfg[k] = data[k]
    for field in ("timing", "resync_time", "resync_zone"):
        cfg[field] = data.get(field, DEFAULT[field])
    if cfg["timing"] not in ("fixed", "compact", "bonus", "daily"):
        raise ValueError("timing")
    datetime.strptime(cfg["resync_time"], "%H:%M")
    if not cfg["resync_zone"] and cfg["timing"] != "daily":
        cfg["resync_zone"] = DEFAULT["resync_zone"]
    if cfg["resync_zone"] not in RESYNC_ZONES:
        raise ValueError("resync_zone")
    cfg["channels"] = sorted(
        set(x.strip() for x in data["channels"].split(",") if x.strip())
    )
    if require_channels and not cfg["channels"]:
        raise ValueError("channels")
    m = json.loads(data["mapping"])
    if not isinstance(m, dict) or len(m) > 500:
        raise ValueError("mapping")
    for label, ids in m.items():
        if (
            not label.startswith(("series:", "movie:"))
            or not isinstance(ids, dict)
            or not ids
            or any(
                k not in ("tvdb", "tmdb") or type(v) != int or not 0 < v < 2**31
                for k, v in ids.items()
            )
        ):
            raise ValueError("mapping")
    cfg["mapping"] = m
    return cfg


def label(s):
    return (
        "series:" + s["title"]
        if s["kind"] == "series"
        else f"movie:{s['title']}:{s['year']}"
    )


def record_channels(db, schedule):
    """Remember exact guide identities even when an airing later ages out."""
    jobs = {
        (row["label"], row["season"], row["episode"]): row["id"]
        for row in db.execute(
            "SELECT id,label,season,episode FROM jobs WHERE provider IN ('sonarr','radarr') AND state IN ('Managed','Pending','Failed')"
        )
    }
    season_jobs = {}
    for row in db.execute("""SELECT j.id,label,season FROM jobs j JOIN season_jobs s ON s.job=j.id
            WHERE j.state IN ('Managed','Pending','Failed')"""):
        season_jobs.setdefault((row["label"], row["season"]), set()).add(row["id"])
    ends = {}
    for channel, slots in schedule.items():
        for slot in slots:
            if slot["kind"] not in ("series", "movie"):
                continue
            key = (label(slot), slot["season"])
            matched = set(season_jobs.get(key, ()))
            if episode_job := jobs.get((*key, slot["episode"])):
                matched.add(episode_job)
            for jid in matched:
                ends[jid, channel] = max(ends.get((jid, channel), 0), slot["end"])
    db.executemany(
        """INSERT INTO job_channels VALUES(?,?,?)
        ON CONFLICT(job,channel) DO UPDATE SET last_end=excluded.last_end""",
        [(jid, ch, end) for (jid, ch), end in ends.items()],
    )


def save_channels(db, cfg, new, skip_grace, now):
    """Queue reassessment in the same transaction as the channel selection."""
    db.execute("BEGIN IMMEDIATE")
    if settings(db) != cfg:
        db.rollback()
        raise ValueError("Settings changed. Reload before saving.")
    removed = set(cfg["channels"]) - set(new["channels"])
    if removed:
        # Covers existing installations and requests made since the last scan.
        schedule = load(db, "schedule", {})
        record_channels(
            db, {ch: slots for ch, slots in schedule.items() if ch in cfg["channels"]}
        )
        affected = {}
        for channel in removed:
            for jid, end in db.execute(
                "SELECT job,last_end FROM job_channels WHERE channel=?", (channel,)
            ):
                affected[jid] = max(affected.get(jid, 0), end)
            db.execute("DELETE FROM job_channels WHERE channel=?", (channel,))
        for jid, end in affected.items():
            # A later use by a retained station keeps its own retention period.
            if db.execute(
                "SELECT 1 FROM job_channels WHERE job=? AND last_end>?", (jid, end)
            ).fetchone():
                continue
            db.execute(
                """INSERT OR REPLACE INTO channel_removals
                SELECT id,?,? AND pinned=0 FROM jobs
                WHERE id=? AND state IN ('Managed','Pending','Failed')""",
                (now, skip_grace, jid),
            )
    db.execute("UPDATE jobs SET candidate=0")
    save(db, "config", new)
    return removed


def cleanup_enabled(provider):
    mode = connections.get("AUTO_CLEANUP")
    return provider in ("sonarr", "radarr") and (
        mode == "verified" or (mode == "true" and not providers.is_shared(provider))
    )


def cleanup_ready(cfg, report):
    return bool(
        cfg["channels"]
        and report.get("healthy")
        and report.get("selection") == cfg["channels"]
        and not connections.stale()
    )


def can_expedite(job, now):
    return (
        job["state"] == "Managed"
        and job["reason"] in ("Grace period", "Retention disabled")
        and not job["pinned"]
        and job["last_end"] <= now
        and job["file_id"]
        and job["path"]
        and job["identity"]
        and not job["expedited"]
        and cleanup_enabled(job["provider"])
    )


HISTORY = """SELECT j.*, d.removed_at, m.job IS NOT NULL AS manual,
    EXISTS(SELECT 1 FROM season_jobs WHERE job=j.id) AS season_request,
    (m.job IS NOT NULL OR coalesce(r.skip_grace,0)) AS expedited
    FROM jobs j LEFT JOIN channel_removals r ON j.id=r.job
    LEFT JOIN manual_cleanup m ON j.id=m.job LEFT JOIN deletion_times d ON j.id=d.job"""


def queue_cleanup(db, ids, now):
    """Queue only the explicitly selected files. The worker verifies and deletes."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not ids or not cleanup_ready(settings(db), load(db, "report", {})):
            raise providers.Hold(
                "Wait for a complete guide scan before requesting cleanup."
            )
        for jid in ids:
            job = db.execute(HISTORY + " WHERE j.id=?", (jid,)).fetchone()
            if not job or not can_expedite(job, now):
                raise providers.Hold(
                    "Selection changed or protected. Reload acquisition history."
                )
            db.execute("INSERT INTO manual_cleanup VALUES(?)", (jid,))
            db.execute("UPDATE jobs SET candidate=0 WHERE id=?", (jid,))


def complete(result, cfg, now):
    if not cfg["channels"] or set(result) != set(cfg["channels"]):
        return False
    for ch in result.values():
        end = now
        for s in ch["slots"]:
            if s["start"] > end or not s["title"]:
                return False
            end = s["end"]
        if end < now + cfg["hours"] * 3600:
            return False
    return True


def plan(slots, cfg):
    groups = {}
    for s in sorted(slots, key=lambda x: x["start"]):
        if (
            s["path"]
            or s["status"] not in ("No file match", "Proposed")
            or not s["kind"]
        ):
            continue
        kind = s["kind"]
        provider = cfg[kind]
        lab = label(s)
        typ = "tvdb" if provider == "sonarr" else "tmdb"
        tid = cfg["mapping"].get(lab, {}).get(typ)
        whole = provider == "sonarr" and cfg["sonarr_scope"] == "season"
        ep = s["episode"] if provider == "sonarr" and not whole else 0
        key = json.dumps([lab, s["season"], ep])
        if key in groups:
            if whole and s["episode"] not in groups[key]["season_episodes"]:
                groups[key]["season_episodes"].append(s["episode"])
            groups[key]["last_end"] = max(s["end"], groups[key]["last_end"])
            continue
        groups[key] = {
            "key": key,
            "label": lab,
            "title": s["title"],
            "kind": kind,
            "season": s["season"],
            "episode": ep,
            "year": s["year"],
            "provider": provider,
            "external": tid,
            "quality": cfg[kind + "_quality"],
            "start": s["start"],
            "last_end": s["end"],
            "identifier": typ,
            "source_episode": s["episode"],
            "whole_season": whole,
        }
        if whole:
            groups[key]["season_episodes"] = [s["episode"]]
    return list(groups.values())


def update_job(db, jid, **changes):
    fields = ",".join(k + "=?" for k in changes)
    db.execute("UPDATE jobs SET " + fields + " WHERE id=?", (*changes.values(), jid))
    db.commit()


def sync_seerr(db):
    # These records never enter file ownership, pinning or cleanup.
    rows = db.execute("""SELECT * FROM jobs WHERE provider='seerr' AND remote IS NOT NULL
        AND state NOT IN ('Removed','Available','Declined','Request failed','Deleted in Seerr','Blocked')""").fetchall()
    for row in rows:
        try:
            state = providers.seerr_status(row)
            update_job(
                db, row["id"], state=state, reason="Managed by Seerr", candidate=0
            )
        except (
            providers.Hold,
            KeyError,
            ValueError,
            TypeError,
            requests.RequestException,
        ) as exc:
            reason = (
                str(exc) if isinstance(exc, providers.Hold) else "Unable to check Seerr"
            )
            update_job(db, row["id"], reason=reason, candidate=0)
            if not isinstance(exc, providers.Hold):
                break


def resolve_imports(db, slots, now, pending_only):
    """Verify exact matches once, including imports with no upcoming airing."""
    verified = []
    for row in db.execute(
        "SELECT * FROM jobs WHERE provider!='seerr' AND state IN ('Pending','Failed','Managed')"
    ).fetchall():
        if pending_only and (row["state"] == "Managed" or row["created"] < now - 86400):
            continue
        job = dict(row)
        jid = job["id"]
        try:
            # Minute polls should not deserialize any listings until an import arrives.
            if pending_only:
                f = providers.inspect_file(job, db)
                if not f:
                    update_job(db, jid, reason="Waiting for file", candidate=0)
                    continue
                if callable(slots):
                    slots = slots()
            # Include new repeat airings even when the permanent library now has a copy.
            relevant = [
                s
                for s in slots
                if s["title"].casefold() == job["title"].casefold()
                and (
                    not s["kind"]
                    or (s["season"] == job["season"] and s["episode"] == job["episode"])
                )
            ]
            last = max([job["last_end"]] + [s["end"] for s in relevant])
            if last != job["last_end"]:
                update_job(db, jid, last_end=last)
            if not pending_only:
                f = providers.inspect_file(job, db)
            if not f:
                update_job(db, jid, reason="Waiting for file", candidate=0)
                continue
            fields = {k: f[k] for k in ("path", "size", "identity", "file_id")}
            if job["state"] in ("Pending", "Failed"):
                # Commit the marker with the job transition. A crash before
                # publication must not strand an import outside the guide.
                db.execute(
                    "INSERT OR REPLACE INTO settings VALUES('unpublished_import','true')"
                )
                update_job(
                    db,
                    jid,
                    state="Managed",
                    last_end=max(now, last),
                    reason="Imported",
                    **fields,
                )
            elif any(job[k] != v for k, v in fields.items()):
                update_job(db, jid, state="Review", reason="File changed", candidate=0)
                continue
            for s in relevant:
                if (
                    label(s) == job["label"]
                    and not s["path"]
                    and s["kind"] == job["kind"]
                ):
                    s.update(path=f["path"], status="Managed")
                    s.pop("alternate", None)
            verified.append((job, f, relevant))
        except providers.DownloadFailed as exc:
            update_job(db, jid, state="Failed", reason=str(exc), candidate=0)
        except providers.Hold as exc:
            changes = {}
            if job["state"] == "Failed" and isinstance(exc, providers.ActiveDownload):
                changes["state"] = "Pending"
            update_job(db, jid, reason=str(exc), candidate=0, **changes)
        except Exception:
            update_job(db, jid, reason="Check provider", candidate=0)
    return verified


def reconcile(
    db,
    slots,
    cfg,
    now,
    healthy,
    pending_only=False,
    protected=(),
    select_alternates=None,
    fetched=None,
):
    # Release the snapshot before retention rechecks ownership or deletes files.
    with providers.import_reads():
        verified = resolve_imports(db, slots, now, pending_only)
    # Select before checking retention so even an otherwise expired file is
    # protected if the new guide uses it as a substitute.
    if select_alternates and (verified or not pending_only):
        episodes = []
        for job, file, _ in verified:
            if job["provider"] != "sonarr":
                continue
            expected = cfg["mapping"].get(job["label"], {}).get("tvdb") or (
                title_lookup.selected(db, job) or {}
            ).get("id")
            if not expected or expected == job["external"]:
                episodes.append(dict(job, **file))
        bonuses = select_alternates(episodes) or ()
        protected = [*protected, *bonuses]
    if pending_only:
        return
    playback_slots = [*slots, *protected]
    for job, f, relevant in verified:
        jid = job["id"]
        try:
            uses = [
                s
                for s in playback_slots
                if f["path"] in (s.get("path"), (s.get("alternate") or {}).get("path"))
            ]
            last = job["last_end"]
            skip_grace = False
            if healthy:
                removal = db.execute(
                    "SELECT * FROM channel_removals WHERE job=?", (jid,)
                ).fetchone()
                if removal:
                    # Recalculate only on a complete scan. Preserve the ordinary
                    # deadline for any remaining channel, even after a shorter scan.
                    other = (
                        db.execute(
                            "SELECT max(last_end) FROM job_channels WHERE job=?", (jid,)
                        ).fetchone()[0]
                        or 0
                    )
                    last = max(min(last, removal["removed_at"]), other)
                    skip_grace = bool(
                        removal["skip_grace"]
                        and not (
                            relevant
                            or uses
                            or job["pinned"]
                            or other > removal["removed_at"]
                        )
                    )
                    if not skip_grace:
                        db.execute("DELETE FROM channel_removals WHERE job=?", (jid,))
            manual = db.execute(
                "SELECT 1 FROM manual_cleanup WHERE job=?", (jid,)
            ).fetchone()
            if manual and (
                relevant
                or uses
                or job["pinned"]
                or not cleanup_enabled(job["provider"])
            ):
                db.execute("DELETE FROM manual_cleanup WHERE job=?", (jid,))
                manual = None
            if manual and healthy:
                skip_grace = True
            last = max([last] + [s["end"] for s in relevant + uses])
            if job["state"] != "Managed":
                last = max(now, last)
            update_job(db, jid, last_end=last)
            once = db.execute(
                "SELECT once_only FROM searches WHERE job=?", (jid,)
            ).fetchone()
            approved = (
                cfg["mapping"]
                .get(job["label"], {})
                .get("tvdb" if job["provider"] == "sonarr" else "tmdb")
            )
            if (
                approved is None
                and job["provider"] in title_lookup.ARR
                and not (once and once["once_only"])
            ):
                approved = (title_lookup.selected(db, job) or {}).get("id")
            reason = ""
            if job["pinned"]:
                reason = "Keep forever"
            elif relevant or uses:
                reason = "Scheduled"
            elif not healthy:
                reason = "Guide incomplete"
            elif cfg[job["kind"]] != job["provider"] or (
                approved != job["external"]
                and not (once and once["once_only"] and approved is None)
            ):
                reason = "Configuration changed"
            elif not cfg["grace"] and not skip_grace:
                reason = "Retention disabled"
            elif (not skip_grace and now < last + cfg["grace"] * 3600) or job[
                "state"
            ] in (
                "Pending",
                "Failed",
            ):
                reason = "Grace period"
            if reason:
                update_job(db, jid, reason=reason, candidate=0)
                continue
            enabled = cleanup_enabled(job["provider"])
            if providers.is_shared(job["provider"]):
                providers.verify_shared_file(job, db, f)
            # A saved guide can serve several scans. Confirm with a newer download.
            if (
                not enabled
                or not job["candidate"]
                or now - job["candidate"] < 3600
                or (fetched is not None and fetched <= job["candidate"])
            ):
                update_job(
                    db, jid, reason="Would remove", candidate=job["candidate"] or now
                )
                continue
            # Persist intent before sending any destructive request. Never replay uncertain writes.
            if providers.inspect_file(job, db) != f:
                raise providers.Hold("File changed")
            db.execute("BEGIN IMMEDIATE")
            if (
                not db.execute(
                    "SELECT 1 FROM jobs WHERE id=? AND pinned=0 AND state='Managed' AND candidate=? AND last_end=? AND identity=? AND file_id=?",
                    (jid, job["candidate"], last, job["identity"], job["file_id"]),
                ).fetchone()
                or connections.stale()
                or settings(db) != cfg
            ):
                db.rollback()
                continue
            update_job(db, jid, state="Review", reason="Verify removal")
            providers.remove_verified_file(job, db, f)
            db.execute(
                "INSERT OR REPLACE INTO deletion_times VALUES(?,?)",
                (jid, int(time.time())),
            )
            db.execute("DELETE FROM channel_removals WHERE job=?", (jid,))
            db.execute("DELETE FROM job_channels WHERE job=?", (jid,))
            db.execute("DELETE FROM manual_cleanup WHERE job=?", (jid,))
            update_job(
                db,
                jid,
                state="Removed",
                reason="Manual cleanup"
                if manual
                else "Channel removed"
                if skip_grace
                else "Expired",
                size=0,
                path=None,
            )
        except providers.Hold as exc:
            update_job(db, jid, reason=str(exc), candidate=0)
        except Exception:
            update_job(db, jid, reason="Check provider", candidate=0)


def run(
    db,
    result,
    cfg,
    now,
    valid=True,
    *,
    defer_requests=False,
    previous=None,
    select_alternates=None,
    fetched=None,
    problem="",
):
    slots = [s for ch in result.values() for s in ch["slots"]]
    healthy = valid and complete(result, cfg, now)
    # An unsuccessful scan invalidates any earlier removal confirmation.
    if not healthy:
        db.execute("UPDATE jobs SET candidate=0")
        db.commit()
    if connections.stale() or settings(db) != cfg:
        return
    sync_seerr(db)
    protected = [
        s
        for key, ch in (previous or {}).items()
        if key in cfg["channels"]
        for s in ch["slots"]
        if s["end"] > now
    ]
    db.execute("BEGIN IMMEDIATE")
    if connections.stale() or settings(db) != cfg:
        db.rollback()
        return
    # Capture jobs submitted after the last scan even if their slot has expired.
    prior = load(db, "schedule", {})
    record_channels(db, {key: prior[key] for key in cfg["channels"] if key in prior})
    record_channels(db, {key: ch["slots"] for key, ch in result.items()})
    db.commit()
    reconcile(
        db,
        slots,
        cfg,
        now,
        healthy,
        protected=protected,
        select_alternates=select_alternates,
        fetched=fetched,
    )
    if connections.stale() or settings(db) != cfg:
        return
    save(
        db,
        "schedule",
        {
            key: [
                {
                    k: s[k]
                    for k in (
                        "title",
                        "kind",
                        "season",
                        "episode",
                        "year",
                        "start",
                        "end",
                        "status",
                    )
                }
                for s in ch["slots"]
            ]
            for key, ch in result.items()
        },
    )
    eligible, channel_error = request_channels.selection(cfg)
    if connections.stale() or settings(db) != cfg:
        return
    proposals = plan(slots, cfg)
    automatic_jobs = plan(
        [s for key, ch in result.items() if key in eligible for s in ch["slots"]], cfg
    )
    save(
        db,
        "report",
        {
            "healthy": healthy,
            "scan_valid": valid,
            "selection": cfg["channels"],
            "updated": now,
            "proposals": proposals,
            "request_channels": sorted(eligible),
            "automatic_candidates": len(automatic_jobs),
            "mount_errors": sum(
                s["status"] == "Check mount"
                for key, ch in result.items()
                if key in eligible
                for s in ch["slots"]
            ),
            "silo_source": cfg.get("silo_source", ""),
            "channel_error": channel_error,
            "channels": list(result),
            "providers": providers.provider_status(cfg),
            "problem": problem,
        },
    )
    if not valid or not cfg["channels"]:
        return
    if not defer_requests:
        automatic(db, cfg, now, automatic_jobs)
    return automatic_jobs


def automatic(db, cfg, now, proposals):
    if connections.get("AUTO_REQUEST") == "true":
        counts = submit_proposals(db, cfg, now, proposals, automatic=True)
        if counts:
            with db:
                db.execute("BEGIN IMMEDIATE")
                if not connections.stale() and settings(db) == cfg:
                    report = load(db, "report", {})
                    report["request_results"] = dict(counts)
                    save(db, "report", report)


def request_once(db, key, tid):
    """Authenticate in the handler and use only a current server-side proposal."""
    now = int(time.time())
    cfg = settings(db)
    report = load(db, "report", {})
    providers.require(
        cfg["channels"]
        and now - report.get("updated", 0) < 86400
        and report.get("selection", cfg["channels"]) == cfg["channels"]
        and (report.get("healthy") or report.get("scan_valid")),
        "Refresh the guide before requesting",
    )
    j = next((x for x in report["proposals"] if x["key"] == key), None)
    providers.require(
        j
        and cfg[j["kind"]] == j["provider"]
        and (
            (
                j["provider"] == "seerr"
                and report.get("healthy")
                and (
                    (j["kind"] == "series" and j["season"] > 0)
                    or (j["kind"] == "movie" and j["year"])
                )
            )
            or (
                j["provider"] == "sonarr"
                and j["kind"] == "series"
                and j["season"] > 0
                and j["source_episode"] > 0
                and bool(j.get("whole_season")) == (cfg["sonarr_scope"] == "season")
            )
            or (j["provider"] == "radarr" and j["kind"] == "movie" and j["year"])
        )
        and j["last_end"] > now,
        "No matching upcoming program",
    )
    j = dict(j)
    j["external"] = cfg["mapping"].get(j["label"], {}).get(j["identifier"])
    match = title_lookup.selected(db, j) if j["provider"] in title_lookup.ARR else None
    if match and j["external"] and match["id"] != j["external"]:
        match = None
    if match:
        providers.require(
            tid == match["id"], "The saved match changed. Reload before requesting."
        )
    providers.require(
        0 < tid < 2**31 and (not j["external"] or j["external"] == tid),
        "Check provider ID",
    )
    if j["provider"] == "seerr":
        providers.seerr_payload(dict(j, external=tid))
    else:
        tv = j["provider"] == "sonarr"
        field = "tvdbId" if tv else "tmdbId"
        hits = providers.api(
            j["provider"],
            "GET",
            "/series/lookup" if tv else "/movie/lookup",
            term=f"{j['identifier']}:{tid}",
        )
        providers.require(
            len(hits) == 1
            and hits[0][field] == tid
            and hits[0]["title"].casefold() == (match or j)["title"].casefold()
            and (
                not match
                or not match.get("year")
                or hits[0].get("year") == match["year"]
            )
            and (tv or hits[0].get("year") == j["year"]),
            "Provider title does not match the guide",
        )
    j.update(
        once_only=not bool(j["external"]),
        external=tid,
        quality=cfg[j["kind"] + "_quality"],
    )
    db.execute("BEGIN IMMEDIATE")
    submit_proposals(db, cfg, now, [j])
    if db.in_transaction:
        db.rollback()
        raise providers.Hold("Already requested, settings changed or limit reached")


def zone(cfg):
    """The installation's time zone. A legacy server-clock value counts as UTC."""
    saved = cfg.get("resync_zone")
    return saved if saved in RESYNC_ZONES else "UTC"


def day_start(now, cfg):
    local = datetime.fromtimestamp(now, ZoneInfo(zone(cfg)))
    return int(local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())


def at_limit(db, cfg, now):
    if (
        cfg["daily"]
        and db.execute(
            """SELECT count(*) FROM jobs j LEFT JOIN season_jobs s ON s.job=j.id
               WHERE created>=? AND (s.job IS NULL OR s.request_id=j.id)""",
            (day_start(now, cfg),),
        ).fetchone()[0]
        >= cfg["daily"]
    ):
        return True
    return bool(
        cfg["budget"]
        and db.execute("SELECT coalesce(sum(size),0) FROM jobs").fetchone()[0]
        >= cfg["budget"] * 10**9
    )


def duplicate(db, j):
    return db.execute(
        "SELECT 1 FROM jobs WHERE label=? AND season=? AND (episode=0 OR episode=? OR ?=0) AND state!='Removed'",
        (j["label"], j["season"], j["episode"], j["episode"]),
    ).fetchone()


def record_season(db, request_id, job, search):
    """The reservation protects the whole season until the command is confirmed.
    Keep one daily request and separate file identities for subsequent cleanup.
    """
    with db:
        for index, (number, target) in enumerate(search.episodes):
            key = json.dumps([job["label"], job["season"], number])
            if index == 0:
                jid = request_id
                db.execute(
                    "UPDATE jobs SET key=?,episode=?,remote=?,state='Pending' WHERE id=?",
                    (key, number, search.command, jid),
                )
            else:
                jid = db.execute(
                    """INSERT INTO jobs(key,provider,external,label,title,kind,season,episode,year,last_end,state,created,remote)
                    SELECT ?,provider,external,label,title,kind,season,?,year,last_end,state,created,remote FROM jobs WHERE id=?""",
                    (key, number, request_id),
                ).lastrowid
                db.execute(
                    "INSERT INTO searches(job,once_only) SELECT ?,once_only FROM searches WHERE job=?",
                    (jid, request_id),
                )
            db.execute(
                "INSERT INTO season_jobs VALUES(?,?,?)",
                (jid, request_id, target),
            )


def submit_proposals(db, cfg, now, proposals, *, automatic=False):
    counts = Counter()
    cache = {}
    offline = set()
    for j in proposals:
        p = j["provider"]
        if p == "off":
            counts["provider off"] += 1
            continue
        if p in offline or j["last_end"] <= time.time():
            counts["provider unavailable" if p in offline else "expired"] += 1
            continue
        if connections.stale() or settings(db) != cfg:
            return
        if at_limit(db, cfg, now):
            break
        if duplicate(db, j):
            counts["already tracked"] += 1
            continue
        resolved = not j["external"]
        if not j["external"]:
            if not automatic:
                continue
            try:
                tid = title_lookup.automatic_id(db, j, cache)
            except requests.RequestException:
                offline.add(p)
                counts["provider unavailable"] += 1
                continue
            except providers.ExistingTitle:
                counts["already in provider and protected"] += 1
                continue
            except (providers.Hold, KeyError, TypeError, ValueError, AttributeError):
                counts["failed provider checks"] += 1
                continue
            if not tid or connections.stale() or settings(db) != cfg:
                counts["unmatched"] += 1
                continue
            j = dict(j, external=tid)
        if (DATA / "requests.db").exists() and j["provider"] == "silo":
            legacy = sqlite3.connect(DATA / "requests.db")
            try:
                if legacy.execute(
                    "SELECT 1 FROM sent WHERE key=?",
                    (f"{j['kind']}:{j['external']}:{j['season']}",),
                ).fetchone():
                    counts["already tracked"] += 1
                    continue
            finally:
                legacy.close()
        if automatic:
            # Manual requests and match edits can arrive during a remote lookup.
            db.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            if connections.stale() or settings(db) != cfg or at_limit(db, cfg, now):
                db.rollback()
                return
            if (
                duplicate(db, j)
                or j["last_end"] <= now
                or (
                    resolved
                    and p in title_lookup.ARR
                    and (title_lookup.selected(db, j) or {}).get("id") != j["external"]
                )
            ):
                db.rollback()
                continue
        if (
            p == "sonarr"
            and j.get("whole_season")
            and db.execute(
                "SELECT 1 FROM jobs WHERE provider='sonarr' AND external=? AND season=? AND state!='Removed'",
                (j["external"], j["season"]),
            ).fetchone()
        ):
            if automatic:
                db.rollback()
            counts["already tracked"] += 1
            continue
        if (
            j["provider"] == "seerr"
            and db.execute(
                "SELECT 1 FROM jobs WHERE provider='seerr' AND kind=? AND external=? AND season=? AND state!='Removed'",
                (j["kind"], j["external"], j["season"]),
            ).fetchone()
        ):
            if automatic:
                db.rollback()
            counts["already tracked"] += 1
            continue
        cols = "key,provider,external,label,title,kind,season,episode,year,last_end"
        cur = db.execute(
            f"INSERT INTO jobs({cols},state,created) VALUES(?,?,?,?,?,?,?,?,?,?,'Review',?)",
            (*[j[k] for k in cols.split(",")], now),
        )
        if j["provider"] in ("sonarr", "radarr"):
            db.execute(
                "INSERT INTO searches(job,once_only) VALUES(?,?)",
                (cur.lastrowid, bool(j.get("once_only"))),
            )
        db.commit()
        try:
            request = dict(j, episode=j["source_episode"])
            if p in title_lookup.ARR:
                request["request_tag"] = cfg["request_tag"]
            remote = providers.submit(request, db)
            if isinstance(remote, providers.SeasonSearch):
                record_season(db, cur.lastrowid, j, remote)
                counts["submitted"] += 1
                continue
            update_job(
                db,
                cur.lastrowid,
                remote=remote,
                state={"silo": "Protected", "seerr": "Submitted"}.get(
                    j["provider"], "Pending"
                ),
                reason="Managed by Seerr" if j["provider"] == "seerr" else "",
            )
            counts["submitted"] += 1
        except Exception as e:
            counts["for review"] += 1
            update_job(
                db,
                cur.lastrowid,
                reason=str(e)
                if isinstance(e, providers.Hold)
                else "Verify provider response",
            )
            break
    return counts


def poll_imports(db, lineup, now, select_alternates=None):
    """Check new imports without another EPG fetch, search or cleanup pass."""
    sync_seerr(db)
    if not db.execute(
        "SELECT 1 FROM jobs WHERE state IN ('Pending','Failed') AND created>=?",
        (now - 86400,),
    ).fetchone():
        return
    slots = None

    def load_slots():
        nonlocal slots
        channels = lineup() if callable(lineup) else lineup
        slots = [s for ch in channels.values() for s in ch["slots"]]
        return slots

    cfg = settings(db)
    reconcile(
        db,
        load_slots,
        cfg,
        now,
        False,
        pending_only=True,
        select_alternates=select_alternates,
    )
    if slots is None:
        return
    report = load(db, "report", {})
    if report:
        report["proposals"] = plan([s for s in slots if s["end"] > now], cfg)
        save(db, "report", report)
