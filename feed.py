"""Local copy of XMLTV listings. Rebuildable, so it lives outside replay.db."""

import hashlib
import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import requests

import connections
import manager
from lineup import arrange, listing, read_feed, station

HORIZON = manager.LIMITS["hours"][1] * 3600
RECHECK = 300
lock = threading.Lock()


class RateLimited(requests.RequestException):
    def __init__(self, problem, retry):
        super().__init__(problem)
        self.retry = retry


def connect():
    manager.DATA.mkdir(exist_ok=True, parents=True)
    db = sqlite3.connect(manager.DATA / "guide.db", timeout=30)
    db.row_factory = sqlite3.Row
    # Readers keep the previous listings while a new download is imported.
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS sources(id TEXT PRIMARY KEY,fetched INTEGER DEFAULT 0,
        loaded INTEGER DEFAULT 0,validator TEXT DEFAULT '',total INTEGER DEFAULT 0,
        programs INTEGER DEFAULT 0,retry INTEGER DEFAULT 0,problem TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS channels(source TEXT,id TEXT,name TEXT,logo TEXT,
        PRIMARY KEY(source,id));
    CREATE TABLE IF NOT EXISTS programs(source TEXT,channel TEXT,start INTEGER,
        stop INTEGER,kind TEXT,titled INTEGER,slot TEXT);
    CREATE INDEX IF NOT EXISTS airing ON programs(source,channel,start);
    """)
    return db


def digest(source):
    # Feed addresses can contain credentials.
    return hashlib.sha256(source.encode()).hexdigest()


def remote(source):
    return source.startswith(("https://", "http://"))


def problem(exc):
    if isinstance(exc, RateLimited):
        return str(exc)
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        host = urlsplit(exc.response.url or "").hostname or "provider"
        return f"{host} returned HTTP {exc.response.status_code}"
    text = type(exc).__name__
    if isinstance(exc, KeyError):
        text += " " + str(exc)[:50]
    return text


def retry_at(value, now):
    try:
        delay = int(value)
    except (TypeError, ValueError):
        try:
            delay = parsedate_to_datetime(value).timestamp() - now
        except (TypeError, ValueError):
            delay = 3600
    return int(now + min(86400, max(60, delay)))


def ingest(db, source, sid, validator):
    """Replace one source in a single transaction, only after reading all of it."""
    started = int(time.time())
    declared = set()
    programs = 0

    def rows():
        nonlocal programs
        for item in read_feed(source):
            if item.tag == "channel":
                declared.add(item.get("id", ""))
                found = station(item)
                if found:
                    key, ch = found
                    db.execute(
                        "INSERT OR REPLACE INTO channels VALUES(?,?,?,?)",
                        (sid, key, ch["name"], ch["logo"]),
                    )
            elif item.tag == "programme":
                programs += 1
                slot = listing(item, started, started + HORIZON)
                if slot:
                    yield (
                        sid,
                        item.get("channel"),
                        slot["start"],
                        slot["end"],
                        slot["kind"],
                        bool(slot["title"]),
                        json.dumps(slot),
                    )

    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM channels WHERE source=?", (sid,))
        db.execute("DELETE FROM programs WHERE source=?", (sid,))
        db.executemany("INSERT INTO programs VALUES(?,?,?,?,?,?,?)", rows())
        if not declared or not programs:
            raise ValueError("Missing channels or programs")
        done = int(time.time())
        db.execute(
            "INSERT OR REPLACE INTO sources VALUES(?,?,?,?,?,?,0,'')",
            (sid, done, done, validator, len(declared), programs),
        )
        # Keep the saved source and a source being tested.
        saved = digest(connections.current.get("XMLTV") or "")
        for table, column in (
            ("sources", "id"),
            ("channels", "source"),
            ("programs", "source"),
        ):
            db.execute(f"DELETE FROM {table} WHERE {column} NOT IN (?,?)", (sid, saved))


def ensure(source, max_age):
    """Download the source unless a recent copy exists. Return its download time."""
    with lock, closing(connect()) as db:
        sid = digest(source)
        now = int(time.time())
        row = db.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone()
        validator = ""
        if not remote(source):
            info = os.stat(source)
            validator = f"{info.st_mtime_ns}:{info.st_size}"
            # Reload daily because only the supported lookahead is kept.
            if (
                row
                and row["validator"] == validator
                and 0 <= now - row["loaded"] < 86400
            ):
                with db:
                    db.execute("UPDATE sources SET fetched=? WHERE id=?", (now, sid))
                return now
        elif row:
            if row["fetched"] and 0 <= now - row["fetched"] < max_age:
                return row["fetched"]
            if row["retry"] > now:
                raise RateLimited(row["problem"], row["retry"])
        try:
            ingest(db, source, sid, validator)
        except requests.HTTPError as exc:
            if exc.response is None or exc.response.status_code != 429:
                raise
            limited = RateLimited(
                problem(exc) + " (rate limited)",
                retry_at(exc.response.headers.get("Retry-After"), now),
            )
            with db:
                db.execute(
                    """INSERT INTO sources(id,retry,problem) VALUES(?,?,?)
                    ON CONFLICT(id) DO UPDATE SET retry=excluded.retry,
                    problem=excluded.problem""",
                    (sid, limited.retry, str(limited)),
                )
            raise limited from None
        return db.execute("SELECT fetched FROM sources WHERE id=?", (sid,)).fetchone()[
            0
        ]


def fetched(source):
    with closing(connect()) as db:
        row = db.execute(
            "SELECT fetched FROM sources WHERE id=?", (digest(source),)
        ).fetchone()
        return row[0] if row else 0


def load(source, now, channels, hours):
    """Return the selected schedule and the names of all channels in the source."""
    sid = digest(source)
    schedule, listings, catalog = {}, {}, {}
    with closing(connect()) as db:
        db.execute("BEGIN")
        for row in db.execute(
            "SELECT id,name,logo FROM channels WHERE source=? ORDER BY rowid", (sid,)
        ):
            catalog[row["id"]] = row["name"]
            if row["id"] in channels:
                schedule[row["id"]] = dict(logo=row["logo"], name=row["name"])
        for key in schedule:
            listings[key] = [
                json.loads(row[0])
                for row in db.execute(
                    """SELECT slot FROM programs WHERE source=? AND channel=?
                    AND start<=? AND stop>? ORDER BY start,rowid""",
                    (sid, key, now + hours * 3600, now),
                )
            ]
    return arrange(schedule, listings), catalog


def survey(source, now, hours=48):
    """Return lightweight listings for every channel, for the connection test."""
    sid = digest(source)
    with closing(connect()) as db:
        db.execute("BEGIN")
        row = db.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone()
        stats = dict(total=row["total"], programs=row["programs"])
        catalog = {
            r["id"]: r["name"]
            for r in db.execute("SELECT id,name FROM channels WHERE source=?", (sid,))
        }
        listings = {}
        for r in db.execute(
            """SELECT channel,start,stop,kind,titled FROM programs
            WHERE source=? AND start<=? AND stop>?""",
            (sid, now + hours * 3600, now),
        ):
            listings.setdefault(r["channel"], []).append(
                dict(
                    start=r["start"],
                    end=r["stop"],
                    kind=r["kind"],
                    title=bool(r["titled"]),
                )
            )
    schedule = {key: dict(name=name) for key, name in catalog.items()}
    return arrange(schedule, listings, stats), catalog, stats


def clear():
    with lock, closing(connect()) as db, db:
        for table in ("sources", "channels", "programs"):
            db.execute(f"DELETE FROM {table}")


def catalog(source):
    with closing(connect()) as db:
        return dict(
            db.execute(
                "SELECT id,name FROM channels WHERE source=? ORDER BY rowid",
                (digest(source),),
            )
        )
