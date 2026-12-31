import hashlib
import hmac
import json
import os
import threading
from contextlib import closing

import requests
from flask import abort, redirect, render_template, request

import filler
import manager
import providers

wake = threading.Event()


def register(app):
    @app.get("/requests")
    @app.get("/settings")
    @app.route("/manage", methods=["GET", "POST"])
    def manage():
        with closing(manager.connect()) as db:
            cfg = manager.settings(db)
            digest = os.environ.get("ADMIN_SHA256", "")
            if request.method == "POST":
                if not digest or not hmac.compare_digest(
                    digest,
                    hashlib.sha256(
                        request.form.get("password", "").encode()
                    ).hexdigest(),
                ):
                    abort(403, "A valid Replay management key is required.")
                if "filler" in request.form:
                    config = filler.settings(db)
                    scope = request.form.get("scope", "")
                    if scope and scope not in cfg["channels"]:
                        abort(400)
                    files = filler.available()
                    if request.form["filler"] == "save":
                        refs = list(dict.fromkeys(request.form.getlist("clip")))
                        if len(refs) > 40 or any(ref not in files for ref in refs):
                            abort(400, "Choose up to 40 available clips.")
                        if scope:
                            overrides = config.setdefault("stations", {})
                            if refs:
                                overrides[scope] = refs
                            else:
                                overrides.pop(scope, None)
                        else:
                            config["clips"] = refs
                        manager.save(db, "filler", config)
                        wake.set()
                        return redirect("./?saved=1", 303)
                    return (
                        render_template(
                            "filler.html",
                            files=files,
                            scope=scope,
                            selected=config.get("stations", {}).get(scope, [])
                            if scope
                            else config["clips"],
                        ),
                        200,
                        {"Cache-Control": "no-store"},
                    )
                if "once" in request.form:
                    try:
                        manager.request_once(
                            db,
                            request.form["once"],
                            int(
                                request.form.get("provider_id") or request.form["tvdb"]
                            ),
                        )
                    except providers.Hold as exc:
                        abort(409, str(exc))
                    except (ValueError, requests.RequestException):
                        abort(400, "Check the provider ID and connection")
                    wake.set()
                    return redirect("./requests", 303)
                if "alternate" in request.form:
                    channel = request.form["alternate"]
                    mode = request.form.get("mode")
                    if channel not in cfg["channels"] or mode not in (
                        "off",
                        "series",
                        "channel",
                        "smart",
                    ):
                        abort(400)
                    if "fill" in request.form:
                        fill = request.form["fill"]
                        if fill not in ("off", "ident", "clips"):
                            abort(400)
                        config = filler.settings(db)
                        if "branding" in request.form:
                            branding = request.form["branding"]
                            if branding not in ("none", "station", "full"):
                                abort(400)
                            config.setdefault("branding", {})[channel] = branding
                        config["fill"][channel] = fill
                        manager.save(db, "filler", config)
                    rules = manager.load(db, "alternates", {})
                    rules[channel] = mode
                    manager.save(db, "alternates", rules)
                    wake.set()
                    return redirect("./?saved=1", 303)
                if "refresh" in request.form:
                    wake.set()
                    return redirect("./requests", 303)
                if "pin" in request.form:
                    db.execute(
                        "UPDATE jobs SET pinned=1-pinned,candidate=0 WHERE id=? AND state IN ('Managed','Pending')",
                        (request.form["pin"],),
                    )
                    db.commit()
                else:
                    try:
                        new = manager.validate(request.form)
                        interval = int(
                            request.form.get(
                                "interval", os.getenv("REFRESH_SECONDS", "1800")
                            )
                        )
                        if not 60 <= interval <= 86400:
                            raise ValueError("Invalid interval")
                    except (ValueError, KeyError, TypeError):
                        abort(
                            400,
                            "Check the numeric limits, provider choices and ID mappings.",
                        )
                    db.execute("UPDATE jobs SET candidate=0")
                    manager.save(db, "refresh_seconds", interval)
                    manager.save(db, "config", new)
                wake.set()
                return redirect(
                    "./requests" if "pin" in request.form else "./settings?saved=1", 303
                )
            jobs = db.execute("SELECT * FROM jobs ORDER BY id DESC").fetchall()
            return render_template(
                "manage.html",
                page="settings" if request.path == "/settings" else "requests",
                cfg=cfg,
                interval=manager.load(
                    db, "refresh_seconds", os.getenv("REFRESH_SECONDS", "1800")
                ),
                options=manager.OPTIONS,
                limits=manager.LIMITS,
                mapping=json.dumps(cfg["mapping"], indent=2),
                report=manager.load(db, "report", {}),
                jobs=jobs,
                saved=request.args.get("saved"),
                admin=bool(digest),
                used=sum(j["size"] for j in jobs),
                auto=os.getenv("AUTO_REQUEST") == "true",
                cleanup=os.getenv("AUTO_CLEANUP") == "true",
                connected={
                    p: bool(
                        os.getenv(p.upper() + "_URL") and os.getenv(p.upper() + "_KEY")
                    )
                    for p in ("silo", "seerr", "sonarr", "radarr")
                },
            )
