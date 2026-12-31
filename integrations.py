"""Admin-only connection discovery and encrypted overrides."""

import json
import os
import threading
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit
from xml.etree.ElementTree import ParseError

import requests
from cryptography.fernet import Fernet
from defusedxml.common import DefusedXmlException
from flask import abort, jsonify, render_template, request

import connections
import manager
from lineup import read_feed

NAMES = {
    "sonarr": "Sonarr",
    "radarr": "Radarr",
    "silo": "Silo",
    "seerr": "Seerr",
    "xmltv": "XMLTV",
}
QUALITY = {"sonarr": "series_quality", "radarr": "movie_quality"}
lock = threading.Lock()


def cipher():
    path = manager.DATA / "connections.key"
    if not path.exists():
        with os.fdopen(
            os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
        ) as f:
            f.write(Fernet.generate_key())
    return Fernet(path.read_bytes())


def restore():
    with closing(manager.connect()) as db:
        data = manager.load(db, "connections", None)
        connections.current = (
            json.loads(cipher().decrypt(data.encode())) if data else {}
        )
        connections.snapshot()


def keys(name):
    prefix = name.upper()
    if name == "xmltv":
        return ["XMLTV"]
    keys = [prefix + "_URL", prefix + "_KEY"]
    if name in QUALITY:
        keys.extend([prefix + "_ROOT", prefix + "_SHARED"])
    if name == "silo":
        keys.append("PROFILE_ID")
    return keys


def proposal(name, form):
    fields = keys(name)
    old = connections.get(fields[0], "")
    url = form.get("url", "").strip() or old
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.fragment
        or "\\" in url
    ):
        raise ValueError
    if name == "xmltv":
        if not url.startswith(("http://", "https://")):
            raise ValueError
        return {"XMLTV": url}
    if parsed.query:
        raise ValueError
    url = url.rstrip("/")
    key = form.get("key", "").strip()
    if not key and url == old.rstrip("/"):
        key = connections.get(fields[1])
    if not key:
        raise ValueError
    changes = {fields[0]: url, fields[1]: key}
    if name == "silo":
        changes["PROFILE_ID"] = form.get("profile", "").strip()
    if name in QUALITY:
        if os.getenv(name.upper() + "_DEDICATED") == "true":
            raise ValueError
        changes[fields[2]] = form.get("root", "").strip()
        changes[fields[3]] = "true"
    return changes


def discover(name, values):
    if name == "xmltv":
        root = read_feed(values["XMLTV"])
        count = len(root.findall("channel"))
        if not count or root.find("programme") is None:
            raise ValueError
        return dict(message=f"Connected · {count} channels")
    url, key = (values[k] for k in keys(name)[:2])
    headers = {"X-Api-Key": key}
    if name == "silo":
        headers = {"Authorization": "Bearer " + key}
        if values["PROFILE_ID"]:
            headers["X-Profile-Id"] = values["PROFILE_ID"]

    def fetch(route):
        r = requests.get(
            url + route, headers=headers, timeout=12, allow_redirects=False
        )
        if r.status_code != 200:
            raise ValueError
        return r.json()

    if name == "silo":
        if not isinstance(fetch("/api/v2/catalog/filters"), dict):
            raise ValueError
    elif name == "seerr":
        if not fetch("/api/v1/auth/me").get("id") or not isinstance(
            fetch("/api/v1/request?take=1").get("results"), list
        ):
            raise ValueError
    else:
        if fetch("/api/v3/system/status")["appName"].lower() != name:
            raise ValueError
        roots = [
            r["path"] for r in fetch("/api/v3/rootfolder") if r.get("accessible", True)
        ]
        profiles = [
            dict(id=int(p["id"]), name=p["name"])
            for p in fetch("/api/v3/qualityprofile")
        ]
        if not roots or not profiles:
            raise ValueError
        return dict(message="Connected", roots=roots, profiles=profiles)
    return dict(message="Connected")


def provider_options(name, values, result):
    return {
        "url": values[name.upper() + "_URL"],
        "roots": result["roots"],
        "profiles": {str(p["id"]): p["name"] for p in result["profiles"]},
    }


def remember_options(name, values, result):
    # Discovery can finish after another administrator has saved a different server.
    with lock, closing(manager.connect()) as db:
        for field in keys(name)[:2]:
            current = connections.current.get(field, os.getenv(field, ""))
            if values[field] != (
                current.rstrip("/") if field.endswith("_URL") else current
            ):
                return
        key = "options:" + name
        options = provider_options(name, values, result)
        if manager.load(db, key, {}) != options:
            manager.save(db, key, options)


def save(name, changes, quality=None, interval=None, options=None):
    with lock, closing(manager.connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        settings = connections.current.copy()
        for k in keys(name):
            settings.pop(k, None)
        settings.update(changes)
        if (
            name == "seerr"
            and connections.current.get("SEERR_URL", os.getenv("SEERR_URL"))
            != settings.get("SEERR_URL", os.getenv("SEERR_URL"))
            and db.execute(
                "SELECT 1 FROM jobs WHERE provider='seerr' AND remote IS NOT NULL AND state NOT IN ('Removed','Available','Request failed','Declined','Blocked','Deleted in Seerr') LIMIT 1"
            ).fetchone()
        ):
            raise ValueError("Tracked titles require migration")
        if name in QUALITY:
            for k in keys(name)[::2]:
                if (
                    connections.current.get(k, os.getenv(k))
                    != settings.get(k, os.getenv(k))
                    and db.execute(
                        "SELECT 1 FROM parents WHERE provider=? LIMIT 1", (name,)
                    ).fetchone()
                ):
                    raise ValueError("Tracked titles require migration")

        def write(k, v):
            db.execute(
                "INSERT OR REPLACE INTO settings VALUES(?,?)", (k, json.dumps(v))
            )

        if quality is not None:
            cfg = manager.settings(db)
            cfg[QUALITY[name]] = quality
            write("config", cfg)
            write("options:" + name, options or {})
        if interval is not None:
            write("refresh_seconds", interval)
        write("connections", cipher().encrypt(json.dumps(settings).encode()).decode())
        db.execute("UPDATE jobs SET candidate=0")
        db.commit()
        connections.current = settings


def register(app, wake):
    @app.route("/providers", methods=["GET", "POST"])
    def integrations():
        if request.method == "POST":
            name = request.form.get("provider")
            action = request.form.get("action")
            if name not in NAMES or action not in ("test", "save", "reset"):
                abort(400)
            try:
                quality = interval = options = None
                if action == "reset":
                    changes = {}
                    if name in QUALITY:
                        quality = int(os.getenv(name.upper() + "_PROFILE", "1"))
                    if name == "xmltv":
                        interval = int(os.getenv("REFRESH_SECONDS", "1800"))
                else:
                    changes = proposal(name, request.form)
                    result = discover(name, changes)
                    if action == "test":
                        if name in QUALITY:
                            remember_options(name, changes, result)
                        return jsonify(result)
                    if name in QUALITY:
                        options = provider_options(name, changes, result)
                        quality = int(request.form["quality"])
                        root = changes[name.upper() + "_ROOT"]
                        if (
                            root not in result["roots"]
                            or not Path(root).is_absolute()
                            or root == "/"
                            or ".." in Path(root).parts
                            or quality not in [p["id"] for p in result["profiles"]]
                        ):
                            raise ValueError
                    if name == "xmltv":
                        interval = int(request.form["interval"])
                        if not 60 <= interval <= 86400:
                            raise ValueError
                save(name, changes, quality, interval, options)
            except (
                ParseError,
                DefusedXmlException,
                requests.RequestException,
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
                OSError,
            ) as exc:
                message = "Check the address, credentials and provider selections."
                if str(exc) == "Tracked titles require migration":
                    message = "Tracked titles require migration before changing the server or root."
                return jsonify(message=message), 400
            wake.set()
            return jsonify(message="Saved. Refreshing the guide.")
        with closing(manager.connect()) as db:
            cfg = manager.settings(db)
            cached = {name: manager.load(db, "options:" + name, {}) for name in QUALITY}
            interval = manager.load(
                db, "refresh_seconds", os.getenv("REFRESH_SECONDS", "1800")
            )
        rows = []
        for name, title in NAMES.items():
            fields = keys(name)
            url = connections.get(fields[0], "")
            options = cached.get(name, {})
            if (
                name not in QUALITY
                or options.get("url") != url.rstrip("/")
                or not connections.get(fields[1])
            ):
                options = {}
            rows.append(
                dict(
                    id=name,
                    title=title,
                    url=url if name != "xmltv" else "",
                    configured=bool(
                        url and (name == "xmltv" or connections.get(fields[1]))
                    ),
                    overridden=fields[0] in connections.current,
                    deployed=bool(
                        os.getenv(fields[0])
                        and (name == "xmltv" or os.getenv(fields[1]))
                    ),
                    root=connections.get(name.upper() + "_ROOT", ""),
                    quality=cfg.get(QUALITY.get(name)),
                    profiles=options.get("profiles", {}),
                    roots=options.get("roots", []),
                    dedicated=os.getenv(name.upper() + "_DEDICATED") == "true",
                )
            )
        return render_template(
            "providers.html",
            page="providers",
            rows=rows,
            interval=interval,
            profile=connections.get("PROFILE_ID", ""),
        )
