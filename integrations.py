"""Admin-only connection discovery and encrypted overrides."""

import json
import os
import re
import threading
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit
from xml.etree.ElementTree import ParseError

import requests
from cryptography.fernet import Fernet
from defusedxml.common import DefusedXmlException
from flask import abort, flash, jsonify, redirect, render_template, request
from urllib3.exceptions import HTTPError as StreamError

import connections
import feed
import guide_sync
import manager
import migration
import providers

NAMES = {
    "sonarr": "Sonarr",
    "radarr": "Radarr",
    "silo": "Silo",
    "seerr": "Seerr",
    "xmltv": "XMLTV",
}
QUALITY = {"sonarr": "series_quality", "radarr": "movie_quality"}
lock = threading.Lock()
AUTH_FIELDS = (
    "AUTH_MODE",
    "TRUSTED_PROXIES",
    "PROXY_USER_HEADER",
    "PROXY_GROUP_HEADER",
    "PROXY_GROUP_SEPARATOR",
    "PROXY_GROUPS",
    "PROXY_USERS",
)
OPERATION_FIELDS = ("MATCH_MODE", "AUTO_REQUEST", "AUTO_CLEANUP")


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
        if (
            manager.load(db, "connections", None)
            and not (manager.DATA / "connections.key").exists()
        ):
            raise RuntimeError("Restore connections.key from the Replay state backup")
        fields = [field for name in NAMES for field in keys(name)]
        migration.migrate(
            db,
            cipher(),
            fields
            + list(AUTH_FIELDS + OPERATION_FIELDS)
            + ["SONARR_PREVIOUS_URL", "RADARR_PREVIOUS_URL"],
        )
        data = manager.load(db, "connections", None)
        if not data:
            raise RuntimeError("Missing saved Replay configuration")
        connections.current = json.loads(cipher().decrypt(data.encode()))
        connections.snapshot()
        settings = manager.settings(db)
        print(
            "Replay configuration loaded from SQLite",
            "auth=" + connections.get("AUTH_MODE", "local"),
            "match=" + connections.get("MATCH_MODE", "files"),
            "channels=" + str(len(settings["channels"])),
            "interval=" + str(manager.load(db, "refresh_seconds", 1800)),
            "providers=" + ",".join(name for name in NAMES if configured(name)),
            "shared="
            + ",".join(
                name
                for name in QUALITY
                if connections.get(name.upper() + "_SHARED") == "true"
            ),
            "profiles="
            + ",".join(
                str(settings[key])
                for name, key in QUALITY.items()
                if connections.get(name.upper() + "_URL")
            ),
            "requests=" + connections.get("AUTO_REQUEST", "false"),
            "cleanup=" + connections.get("AUTO_CLEANUP", "false"),
            flush=True,
        )


def keys(name):
    if name == "authentication":
        return AUTH_FIELDS
    if name == "operation":
        return OPERATION_FIELDS
    prefix = name.upper()
    if name == "xmltv":
        return ["XMLTV"]
    keys = [prefix + "_URL", prefix + "_KEY"]
    if name in QUALITY:
        keys.extend([prefix + "_ROOT", prefix + "_SHARED", prefix + "_DEDICATED"])
    if name == "silo":
        keys.extend(["PROFILE_ID", "SILO_GUIDE_ID"])
    return keys


def configured(name):
    """Use the same saved connection criteria for provider status and selection."""
    return all((connections.get(field) or "").strip() for field in keys(name)[:2])


def proposal(name, form):
    fields = keys(name)
    old = connections.get(fields[0], "")
    url = form.get("url", "").strip() or old
    if name == "xmltv" and url.startswith("/app/config/"):
        path = Path(url).resolve()
        if not path.is_relative_to("/app/config") or not path.name.endswith(
            (".xml", ".xml.gz")
        ):
            raise ValueError
        return {"XMLTV": str(path)}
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
        saved = connections.get("SILO_GUIDE_ID", "") if url == old.rstrip("/") else ""
        changes["SILO_GUIDE_ID"] = form.get("guide_source", saved).strip()
    if name in QUALITY:
        mode = form.get("instance", "shared")
        if mode not in ("shared", "dedicated"):
            raise ValueError
        changes[fields[2]] = form.get("root", "").strip()
        changes[fields[3]] = "true" if mode == "shared" else "false"
        changes[fields[4]] = "true" if mode == "dedicated" else "false"
    return changes


def private_guide(url):
    if not url or url.startswith("/app/config/"):
        return False
    parsed = urlsplit(url)
    # Treat query strings, token-like segments and non-file endpoints as private.
    return bool(
        parsed.query
        or not parsed.path.lower().endswith((".xml", ".xml.gz"))
        or re.search(
            r"(?i)(?:/|^)(?:token|key|api|user|password|private|auth)/|[a-f0-9]{16,}|[a-z0-9]{24,}|[%=]",
            parsed.path,
        )
    )


def guide_report(source, selected=()):
    # Saving after a test, and the refresh that follows, reuse this download.
    feed.ensure(source, feed.RECHECK)
    now = int(time.time())
    schedule, catalog, stats = feed.survey(source, now)
    full = sum(
        manager.complete({key: ch}, {"channels": [key], "hours": 48}, now)
        for key, ch in schedule.items()
    )
    total = identified = 0
    for channel in schedule.values():
        for slot in channel["slots"]:
            total += 1
            identified += bool(slot["kind"] and slot["title"])
    message = (
        f"{len(schedule):,} of {stats['total']:,} channels have usable listings. "
        f"{full:,} cover the full 48 hours. "
        f"Episode or movie metadata recognized for {identified:,} of {total:,} listings."
    )
    if stats["adjusted"]:
        message += f" Trimmed {stats['adjusted']:,} minor overlaps."
    if stats["conflicts"]:
        message += (
            f" Excluded {stats['conflicts']:,} channels with conflicting listings."
        )
    if total and not identified:
        message += " No usable episode numbers or movie categories found."
    missing = sorted(set(selected) - catalog.keys())
    if missing:
        message += (
            f" {len(missing)} selected channel IDs are missing from this guide: "
            + ", ".join(missing)
        )
    return dict(
        missing=missing,
        message=message,
        warning=bool(missing) or not identified or not full or bool(stats["conflicts"]),
        channels=len(schedule),
        complete=full,
        identified=identified,
        listings=total,
        **stats,
    )


def discover_silo(values):
    """Resolve the key's accessible profiles before making a viewer-scoped request."""
    base = values["SILO_URL"] + "/api/v2"
    auth = {"Authorization": "Bearer " + values["SILO_KEY"]}

    def fetch(route, headers):
        try:
            response = requests.get(
                base + route, headers=headers, timeout=12, allow_redirects=False
            )
        except requests.exceptions.SSLError as exc:
            raise providers.Hold(
                "Could not verify Silo’s TLS certificate. Check the server URL and certificate."
            ) from exc
        except requests.Timeout as exc:
            raise providers.Hold("Silo did not respond within 12 seconds.") from exc
        except requests.RequestException as exc:
            raise providers.Hold(
                "Replay could not reach Silo. Check the server URL and port."
            ) from exc
        status = response.status_code
        if status == 401:
            raise providers.Hold(
                "Silo rejected the API key (HTTP 401). Check the key and server URL."
            )
        if status == 403:
            access = "list profiles" if route == "/profiles" else "read the catalog"
            raise providers.Hold(
                f"Silo denied access (HTTP 403). Check that this key can {access}."
            )
        if status == 404 and route != "/profiles":
            raise providers.Hold(
                "Silo could not find the selected profile or catalog (HTTP 404). Test the connection again."
            )
        if status == 404 or 300 <= status < 400:
            raise providers.Hold(
                f"Silo API unavailable (HTTP {status}). Enter the Silo server URL without /api/v2 or a login page."
            )
        if status != 200:
            raise providers.Hold(
                f"Silo returned HTTP {status} while checking the connection."
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise providers.Hold(
                "Expected a Silo API response. Check for a proxy login page."
            ) from exc
        if not isinstance(data, dict):
            raise providers.Hold("Unexpected Silo API response. Check the server URL.")
        return data

    # Profile-bound keys list just their profile. Account keys may list several.
    rows = fetch("/profiles", auth).get("items")
    if not isinstance(rows, list):
        raise providers.Hold("Silo returned an invalid profile list.")
    profiles = [
        {"id": row["id"], "name": row["name"]}
        for row in rows
        if isinstance(row, dict)
        and isinstance(row.get("id"), str)
        and row["id"]
        and isinstance(row.get("name"), str)
    ]
    if not profiles or len(profiles) != len(rows):
        raise providers.Hold("Silo returned no usable profiles for this key.")
    selected = values["PROFILE_ID"]
    if not selected and len(profiles) == 1:
        selected = profiles[0]["id"]
    profile = next((item for item in profiles if item["id"] == selected), None)
    if not profile:
        message = "Choose a Silo profile and try again."
        if selected:
            message = "This key cannot use the selected profile. " + message
        return dict(message=message, silo_profiles=profiles, selected_profile="")
    fetch("/catalog/filters", {**auth, "X-Profile-Id": selected})
    # TV admin access is optional for catalog matching and requests.
    try:
        guides = guide_sync.sources(dict(values, PROFILE_ID=selected))
        guide_warning = ""
    except guide_sync.SyncError as exc:
        guides, guide_warning = [], str(exc)
    return dict(
        guides=guides,
        guide_warning=guide_warning,
        message="Connected to Silo as " + profile["name"],
        silo_profiles=profiles,
        selected_profile=selected,
    )


def discover(name, values):
    if name == "xmltv":
        return guide_report(values["XMLTV"])
    if name == "silo":
        return discover_silo(values)
    url, key = (values[k] for k in keys(name)[:2])
    headers = {"X-Api-Key": key}

    def fetch(route):
        r = requests.get(
            url + route, headers=headers, timeout=12, allow_redirects=False
        )
        if r.status_code != 200:
            raise ValueError
        return r.json()

    if name == "seerr":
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
            current = connections.current.get(field, "")
            if values[field] != (
                current.rstrip("/") if field.endswith("_URL") else current
            ):
                return
        key = "options:" + name
        options = provider_options(name, values, result)
        if manager.load(db, key, {}) != options:
            manager.save(db, key, options)


def save(
    name,
    changes,
    quality=None,
    interval=None,
    options=None,
    *,
    account=None,
    request_form=None,
):
    with lock, closing(manager.connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        if connections.stale():
            raise ValueError("Settings changed. Reload before saving.")
        if name in NAMES and not changes:
            cfg = manager.settings(db)
            if name == "silo" and connections.get("MATCH_MODE") == "silo":
                raise providers.Hold(
                    "Switch matching away from Silo before disconnecting it."
                )
            if name in (cfg["series"], cfg["movie"]):
                raise providers.Hold(
                    f"Change the request provider in Settings before disconnecting {NAMES[name]}."
                )
        settings = connections.current.copy()
        for k in keys(name):
            settings.pop(k, None)
        settings.update(changes)
        if (
            name == "seerr"
            and connections.current.get("SEERR_URL") != settings.get("SEERR_URL")
            and db.execute(
                "SELECT 1 FROM jobs WHERE provider='seerr' AND remote IS NOT NULL AND state NOT IN ('Removed','Available','Request failed','Declined','Blocked','Deleted in Seerr') LIMIT 1"
            ).fetchone()
        ):
            raise ValueError("Tracked titles require migration")
        if name in QUALITY:
            for k in (keys(name)[0], keys(name)[2], keys(name)[3]):
                if (
                    connections.current.get(k) != settings.get(k)
                    and db.execute(
                        "SELECT 1 FROM parents WHERE provider=? LIMIT 1", (name,)
                    ).fetchone()
                ):
                    raise ValueError("Tracked titles require migration")

        def write(k, v):
            db.execute(
                "INSERT OR REPLACE INTO settings VALUES(?,?)", (k, json.dumps(v))
            )

        if request_form is not None:
            cfg = manager.section_settings(
                manager.settings(db), request_form, "requests"
            )
            for provider in (cfg["series"], cfg["movie"]):
                if provider != "off" and not configured(provider):
                    abort(
                        400,
                        f"Set up {NAMES[provider]} in Settings → Connections first.",
                    )
            write("config", cfg)
        if account is not None:
            write("account", account)
        if quality is not None:
            cfg = manager.settings(db)
            cfg[QUALITY[name]] = quality
            write("config", cfg)
            write("options:" + name, options or {})
        if interval is not None:
            write("refresh_seconds", interval)
        if name == "xmltv":
            write("missing_channels", options or [])
            report = manager.load(db, "report", {})
            write(
                "report",
                dict(
                    report,
                    healthy=False,
                    scan_valid=False,
                    problem="Waiting for the new guide."
                    if changes
                    else "No guide configured.",
                ),
            )
        write("connections", cipher().encrypt(json.dumps(settings).encode()).decode())
        if name == "authentication":
            db.execute("DELETE FROM local_sessions")
        else:
            db.execute("UPDATE jobs SET candidate=0")
        db.commit()
        connections.current = settings
        connections.snapshot()


def register(app, wake):
    # Test, Save and confirmation can share a successful validation. Never
    # return the source address to the browser as a confirmation token.
    last_check = None

    def validate_guide(source, action):
        nonlocal last_check
        with closing(manager.connect()) as db:
            selected = manager.settings(db)["channels"]
        cached = last_check
        if (
            action == "save"
            and cached
            and cached[:2] == (source, selected)
            and time.monotonic() < cached[2]
        ):
            return cached[3]
        last_check = None
        result = guide_report(source, selected)
        last_check = (source, selected, time.monotonic() + 300, result)
        return result

    @app.post("/operation")
    def operation():
        match = request.form.get("match")
        if match not in ("files", "silo"):
            abort(400)
        if match == "silo" and not configured("silo"):
            abort(
                400, "Connect Silo in Settings → Connections before using API matching."
            )
        values = {"MATCH_MODE": match}
        for field in ("AUTO_REQUEST", "AUTO_CLEANUP"):
            allowed = (
                ("true", "false", "verified")
                if field == "AUTO_CLEANUP"
                else ("true", "false")
            )
            if request.form.get(field) not in allowed:
                abort(400)
            values[field] = request.form[field]
        if values["AUTO_CLEANUP"] == "true" and not any(
            connections.get(n.upper() + "_DEDICATED") == "true" for n in QUALITY
        ):
            abort(400, "Cleanup requires a dedicated Sonarr or Radarr instance.")
        if values["AUTO_CLEANUP"] == "verified" and not any(
            connections.get(n.upper() + "_SHARED") == "true" for n in QUALITY
        ):
            abort(400, "Shared cleanup requires a shared Sonarr or Radarr connection.")
        try:
            save(
                "operation",
                values,
                request_form=request.form
                if request.form.get("section") == "requests"
                else None,
            )
        except (TypeError, KeyError, ValueError) as exc:
            if str(exc).startswith("Settings changed"):
                abort(409, "Settings changed. Reload before saving.")
            abort(400, "Check the request limits, provider choices and ID mappings.")
        wake.set()
        flash("Request settings saved. Guide refresh queued.")
        return redirect("./settings#operation", 303)

    @app.route("/providers", methods=["GET", "POST"])
    def integrations():
        if request.method == "POST":
            name = request.form.get("provider")
            action = request.form.get("action")
            if name == "xmltv" and action == "reveal":
                response = jsonify(url=connections.get("XMLTV", ""))
                response.headers["Cache-Control"] = "no-store"
                return response
            if name not in NAMES or action not in ("test", "save", "remove"):
                abort(400)
            try:
                quality = interval = options = None
                if action == "remove":
                    changes = {}
                    if name in QUALITY:
                        quality = 1
                    if name == "xmltv":
                        interval = 1800
                else:
                    changes = proposal(name, request.form)
                    if name == "xmltv":
                        result = validate_guide(changes["XMLTV"], action)
                        if action == "save":
                            options = result["missing"]
                            if (
                                options
                                and request.form.getlist("confirm_missing") != options
                            ):
                                return jsonify(
                                    missing=options, message=result["message"]
                                ), 409
                    else:
                        result = discover(name, changes)
                        if name == "silo":
                            if not result["selected_profile"]:
                                return jsonify(result), 409
                            changes["PROFILE_ID"] = result["selected_profile"]
                            selected = changes["SILO_GUIDE_ID"]
                            if (
                                action == "save"
                                and selected
                                and not any(
                                    row["id"] == selected for row in result["guides"]
                                )
                            ):
                                raise providers.Hold(
                                    result["guide_warning"]
                                    or "Choose an enabled Silo guide or turn off guide sync."
                                )
                    if action == "test":
                        if name in QUALITY:
                            remember_options(name, changes, result)
                        return jsonify(result)
                    if name in QUALITY:
                        options = provider_options(name, changes, result)
                        quality = int(request.form["quality"])
                        root = changes[name.upper() + "_ROOT"]
                        if (
                            (
                                changes[name.upper() + "_DEDICATED"] == "true"
                                and root
                                != (
                                    "/replay/TVShows"
                                    if name == "sonarr"
                                    else "/replay/Movies"
                                )
                            )
                            or root not in result["roots"]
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
            except providers.Hold as exc:
                return jsonify(message=str(exc)), 409
            except (
                ParseError,
                DefusedXmlException,
                requests.RequestException,
                StreamError,
                EOFError,
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
                OSError,
            ) as exc:
                message = "Check the address, credentials and provider selections."
                if name == "silo":
                    message = "Enter a valid Silo server URL and API key."
                if name == "xmltv":
                    message = "Could not read the XMLTV guide. Check the URL, file format and refresh interval."
                    if isinstance(exc, feed.RateLimited):
                        minutes = max(1, round((exc.retry - time.time()) / 60))
                        message = f"The XMLTV server is rate limiting requests (HTTP 429). Replay can try again in {minutes} minute{'s' * (minutes != 1)}."
                    if str(exc) == "guide too large":
                        message = "The uncompressed XMLTV guide exceeds 512 MiB."
                if str(exc) == "Tracked titles require migration":
                    message = "Tracked titles require migration before changing the server or root."
                return jsonify(message=message), 400
            wake.set()
            return jsonify(message="Saved. Refreshing the guide.")
        with closing(manager.connect()) as db:
            cfg = manager.settings(db)
            missing = sorted(
                set(cfg["channels"]) & set(manager.load(db, "missing_channels", []))
            )
            cached = {name: manager.load(db, "options:" + name, {}) for name in QUALITY}
            interval = manager.load(db, "refresh_seconds", 1800)
        rows = []
        for name in ("xmltv", "silo", "sonarr", "radarr", "seerr"):
            title = NAMES[name]
            fields = keys(name)
            url = connections.get(fields[0], "")
            options = cached.get(name, {})
            if (
                name not in QUALITY
                or options.get("url") != url.rstrip("/")
                or not connections.get(fields[1])
            ):
                options = {}
            hidden = name == "xmltv" and private_guide(url)
            rows.append(
                dict(
                    id=name,
                    title=title,
                    url="" if hidden else url,
                    hidden=hidden,
                    configured=configured(name),
                    saved=bool(url),
                    root=connections.get(name.upper() + "_ROOT", ""),
                    quality=cfg.get(QUALITY.get(name)),
                    profiles=options.get("profiles", {}),
                    roots=options.get("roots", []),
                    dedicated=connections.get(name.upper() + "_DEDICATED") == "true",
                )
            )
        return render_template(
            "providers.html",
            page="providers",
            rows=rows,
            missing_channels=missing,
            interval=interval,
            profile=connections.get("PROFILE_ID", ""),
            guide_source=connections.get("SILO_GUIDE_ID", ""),
        )
