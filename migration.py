"""Import pre-UI installations exactly once, before the web and refresh threads start."""

import json
import os
import sqlite3
from contextlib import closing

import manager


def migrate(db, cipher, fields):
    if manager.load(db, "ui_config", False):
        return
    previous = manager.load(db, "connections", None)
    saved = json.loads(cipher.decrypt(previous.encode())) if previous else {}
    existing = db.execute("SELECT 1 FROM settings LIMIT 1").fetchone()
    env = os.environ if existing else {}
    if existing:
        backup = manager.DATA / "before-ui.sqlite"
        if not backup.exists():
            with closing(sqlite3.connect(backup)) as target:
                db.backup(target)
    legacy = {k: env[k] for k in fields if k in env}
    values = {**legacy, **saved}
    cfg = manager.settings(db)
    explicit = manager.load(db, "config", {})
    for provider, kind in (("SONARR", "series"), ("RADARR", "movie")):
        if kind not in explicit and values.get(provider + "_SHARED") == "true":
            cfg[kind] = provider.lower()
        if kind + "_quality" not in explicit and env.get(provider + "_PROFILE"):
            cfg[kind + "_quality"] = int(env[provider + "_PROFILE"])
    if "channels" not in explicit:
        cfg["channels"] = sorted(
            {c.strip() for c in env.get("CHANNELS", "").split(",") if c.strip()}
        )
    if "daily" not in explicit and env.get("DAILY_LIMIT"):
        cfg["daily"] = int(env["DAILY_LIMIT"])
    # Older installations without an explicit matcher used the Silo API.
    if values.get("XMLTV"):
        values.setdefault("MATCH_MODE", "silo")
    interval = manager.load(db, "refresh_seconds", None)
    if interval is None:
        interval = max(60, int(env.get("REFRESH_SECONDS", "1800")))
    encrypted = cipher.encrypt(json.dumps(values).encode()).decode()
    with db:
        db.executemany(
            "INSERT OR REPLACE INTO settings VALUES (?,?)",
            [
                ("config", json.dumps(cfg)),
                ("refresh_seconds", json.dumps(interval)),
                ("connections", json.dumps(encrypted)),
                ("ui_config", "true"),
            ],
        )
