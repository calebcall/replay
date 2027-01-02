"""Durable channel schedules. Readers see either side of a complete publication."""

import hashlib
import json
import os
import sqlite3
from collections.abc import Mapping
from contextlib import closing

import connections
import filler
import manager
import media_paths

# Bump when previously generated schedules can no longer be played as stored.
VERSION = 1
HISTORY = 12 * 3600  # The repeat window used by blocks.FillIn.


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS playout_channels(
            channel TEXT PRIMARY KEY, source TEXT NOT NULL, metadata TEXT NOT NULL,
            policy TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS playout_slots(
            channel TEXT, stop INTEGER, slot TEXT NOT NULL,
            PRIMARY KEY(channel,stop)) WITHOUT ROWID;
    """)


def state(db, source):
    saved = manager.load(db, "playout", {})
    if saved.get("version") == VERSION and saved.get("source") == digest(source):
        return saved
    return {}


def connect():
    # Never run schema setup on the playback path.
    return sqlite3.connect(manager.DATA / "replay.db", timeout=10)


def read_channel(db, key, after=0, limit=-1):
    row = db.execute(
        "SELECT metadata FROM playout_channels WHERE channel=?", (key,)
    ).fetchone()
    if not row:
        raise KeyError(key)
    channel = json.loads(row[0])
    channel["slots"] = [
        json.loads(slot)
        for (slot,) in db.execute(
            "SELECT slot FROM playout_slots WHERE channel=? AND stop>? ORDER BY stop LIMIT ?",
            (key, after, limit),
        )
    ]
    return channel


class Published(Mapping):
    """Only station names stay resident. Read program data on demand."""

    def __init__(self, names):
        self.names = names

    def __iter__(self):
        return iter(self.names)

    def __len__(self):
        return len(self.names)

    def __contains__(self, key):
        return key in self.names

    def __getitem__(self, key):
        if key not in self.names:
            raise KeyError(key)
        with closing(connect()) as db:
            db.execute("BEGIN")
            return read_channel(db, key)

    def playing(self, key, now):
        with closing(connect()) as db:
            db.execute("BEGIN")
            try:
                return read_channel(db, key, now, 2)
            except KeyError:
                return None

    def items(self):
        with closing(connect()) as db:
            db.execute("BEGIN")
            # Read the order and the rows in the same transaction, even if the
            # browser requested a guide during publication.
            for key in manager.load(db, "playout", {})["names"]:
                yield key, read_channel(db, key)


def inputs(db):
    return {
        key: (json.loads(raw), policy)
        for key, raw, policy in db.execute(
            "SELECT channel,source,policy FROM playout_channels"
        )
    }


def purge(db, now):
    db.execute("DELETE FROM playout_slots WHERE stop<=?", (now - HISTORY,))


def publish(db, cfg, info, result, changed, policies, now):
    """Replace only changed stations, including both acquisition and actual airtimes."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        if (
            connections.stale()
            or manager.settings(db) != cfg
            or configuration(
                cfg, manager.load(db, "alternates", {}), filler.settings(db)
            )[2]
            != info["settings"]
        ):
            return None
        existing = {
            row[0] for row in db.execute("SELECT channel FROM playout_channels")
        }
        for key in existing - result.keys() | changed.keys():
            db.execute("DELETE FROM playout_slots WHERE channel=?", (key,))
            db.execute("DELETE FROM playout_channels WHERE channel=?", (key,))
        for key, ch in changed.items():
            metadata = {k: v for k, v in ch.items() if k != "slots"}
            db.execute(
                "INSERT INTO playout_channels VALUES(?,?,?,?)",
                (key, json.dumps(result[key]), json.dumps(metadata), policies[key]),
            )
            db.executemany(
                "INSERT INTO playout_slots VALUES(?,?,?)",
                ((key, slot["end"], json.dumps(slot)) for slot in ch["slots"]),
            )
        purge(db, now)
        db.execute("DELETE FROM settings WHERE name='unpublished_import'")
        names = {key: ch["name"] for key, ch in result.items()}
        db.execute(
            "INSERT OR REPLACE INTO settings VALUES('playout',?)",
            (json.dumps(dict(info, names=names, version=VERSION)),),
        )
    return Published(names)


def pending_mounts(db, now):
    # Look at the source listings. Playback can show idle time or a substitute instead.
    return (
        db.execute(
            """SELECT 1 FROM playout_channels c, json_each(c.source, '$.slots') s
           WHERE instr(c.source, '"Check mount"')
             AND json_extract(s.value, '$.status') = 'Check mount'
             AND json_extract(s.value, '$.end') > ? LIMIT 1""",
            (now,),
        ).fetchone()
        is not None
    )


def valid(db, info, now):
    """An expired station, missing row or truncated schedule needs a new build."""
    rows = db.execute("""SELECT c.channel,max(s.stop) FROM playout_channels c
        LEFT JOIN playout_slots s ON s.channel=c.channel GROUP BY c.channel""")
    ends = dict(rows)
    return ends.keys() == info["names"].keys() and all(
        end and end > now for end in ends.values()
    )


def configuration(cfg, rules, clips):
    # Secrets and credential-bearing URLs never go into the schedule metadata.
    # Keep the existing warm cache for installations using the original defaults.
    mounts = {}
    for key in ("MEDIA_ROOT", "SILO_MEDIA_ROOT"):
        value = os.environ.get(key, "/media")
        if value != "/media":
            mounts[key] = value
    if media_paths.allow_links():
        mounts["links"] = [str(root) for root in media_paths.extra_roots()]
    mount_settings = [mounts] if mounts else []
    match = digest(
        [
            connections.get(k)
            for k in ("MATCH_MODE", "SILO_URL", "PROFILE_ID", "SILO_KEY")
        ]
        + [cfg["mapping"]]
        + mount_settings
    )
    pool = [
        connections.get(p + "_" + k)
        for p in ("SONARR", "RADARR")
        for k in ("URL", "SHARED", "ROOT", "KEY")
    ]
    timing = [cfg[k] for k in ("timing", "resync_time", "resync_zone")]
    policies = {
        key: digest(
            [
                *mount_settings,
                timing,
                pool,
                rules.get(key),
                clips["fill"].get(key),
                clips.get("branding", {}).get(key),
                clips.get("stations", {}).get(key, clips["clips"]),
            ]
        )
        for key in cfg["channels"]
    }
    settings = digest(
        [
            cfg,
            match,
            policies,
            connections.get("AUTO_REQUEST"),
            connections.get("AUTO_CLEANUP"),
            connections.get("SEERR_URL"),
        ]
    )
    return match, policies, settings
