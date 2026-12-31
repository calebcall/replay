"""Measured file lengths, saved across restarts. Rebuildable from the media files."""

import logging
import sqlite3
import threading

lock = threading.Lock()
location = None
known = {}
db = None


def restore():
    # Imported here because manager reaches this module through library matching.
    import manager

    global location, known, db
    target = manager.DATA / "runtimes.db"
    if location == target:
        return
    if db:
        db.close()
    location, known, db = target, {}, None
    try:
        manager.DATA.mkdir(exist_ok=True, parents=True)
        db = sqlite3.connect(target, timeout=10, check_same_thread=False)
        # Avoid a disk sync for every file. Any lost row is measured again.
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute(
            """CREATE TABLE IF NOT EXISTS runtimes(path TEXT PRIMARY KEY,
            modified INTEGER,size INTEGER,seconds REAL)"""
        )
        known = {row[0]: row[1:] for row in db.execute("SELECT * FROM runtimes")}
    except (OSError, sqlite3.Error):
        logging.warning("Saved file lengths are unavailable")


def get(path, modified, size):
    with lock:
        restore()
        row = known.get(path)
    return row[2] if row and row[:2] == (modified, size) else None


def save(path, modified, size, seconds):
    with lock:
        restore()
        known[path] = modified, size, seconds
        if not db:
            return
        try:
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO runtimes VALUES(?,?,?,?)",
                    (path, modified, size, seconds),
                )
        except sqlite3.Error:
            logging.warning("Could not save a file length")
