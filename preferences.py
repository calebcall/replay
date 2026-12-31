"""Replay appearance and guide preferences for the signed-in account."""

from contextlib import closing

from flask import abort, flash, g, redirect, request

import access
import manager

ACCENTS = {
    "Violet": "#8b5cf6",
    "Blue": "#60a5fa",
    "Teal": "#2dd4bf",
    "Green": "#4ade80",
    "Amber": "#fbbf24",
    "Rose": "#fb7185",
    "Neutral": "#e8e8ec",
}


def key():
    if access.mode() == "proxy" and not access.identity_header():
        return "preferences:shared-proxy"
    return f"preferences:{access.mode()}:{g.user}"


def register(app):
    @app.context_processor
    def appearance():
        prefs = {}
        if g.get("user"):
            with closing(manager.connect()) as db:
                prefs = manager.load(db, key(), {})
        return {
            "accents": ACCENTS,
            "accent": ACCENTS.get(prefs.get("accent"), ACCENTS["Violet"]),
            "favorites": prefs.get("favorites", []),
            "compact": prefs.get("compact", False),
        }

    @app.post("/preferences")
    def update_preferences():
        field = request.form.get("field")
        value = request.form.get("value")
        with closing(manager.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            prefs = manager.load(db, key(), {})
            if field == "accent" and value in ACCENTS:
                prefs[field] = value
            elif field == "compact" and value in ("true", "false"):
                prefs[field] = value == "true"
            elif field == "favorite" and value in ("true", "false"):
                channel = request.form.get("channel", "")
                if not channel or len(channel) > 512:
                    abort(400)
                selected = set(prefs.get("favorites", []))
                if value == "true":
                    selected.add(channel)
                else:
                    selected.discard(channel)
                prefs["favorites"] = sorted(selected)
            else:
                abort(400)
            manager.save(db, key(), prefs)
        if field == "accent":
            flash(f"{value} accent saved.")
            return redirect("./settings#appearance", 303)
        return "", 204
