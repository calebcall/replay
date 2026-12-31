import json
import threading
from contextlib import closing

import requests
from flask import abort, flash, redirect, render_template, request

import access
import connections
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
            if request.method == "POST":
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
                        flash("Filler selection saved. Guide refresh queued.")
                        return redirect("./", 303)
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
                    flash(
                        "Request recorded. Check acquisition history for the provider result."
                    )
                    return redirect("./requests#history", 303)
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
                    flash("Playback rule saved. Guide refresh queued.")
                    return redirect("./", 303)
                if "refresh" in request.form:
                    wake.set()
                    flash("Guide and import refresh queued.")
                    return redirect("./requests#history", 303)
                if "pin" in request.form:
                    db.execute(
                        "UPDATE jobs SET pinned=1-pinned,candidate=0 WHERE id=? AND state IN ('Managed','Pending')",
                        (request.form["pin"],),
                    )
                    if not db.execute("SELECT changes()").fetchone()[0]:
                        abort(
                            409,
                            "This item can no longer be pinned. Reload acquisition history.",
                        )
                    pinned = db.execute(
                        "SELECT pinned FROM jobs WHERE id=?", (request.form["pin"],)
                    ).fetchone()[0]
                    db.commit()
                    flash(
                        "Pinned. Replay will keep this file."
                        if pinned
                        else "Pin released. Retention rules apply again."
                    )
                else:
                    try:
                        new = manager.validate(
                            {
                                **request.form,
                                **{
                                    k: cfg[k]
                                    for k in ("series_quality", "movie_quality")
                                },
                            }
                        )
                    except (ValueError, KeyError, TypeError):
                        abort(
                            400,
                            "Check the numeric limits, provider choices and ID mappings.",
                        )
                    db.execute("UPDATE jobs SET candidate=0")
                    manager.save(db, "config", new)
                    flash("Settings saved. Guide refresh queued.")
                wake.set()
                return redirect(
                    "./requests#history" if "pin" in request.form else "./settings", 303
                )
            jobs = db.execute("SELECT * FROM jobs ORDER BY id DESC").fetchall()
            return render_template(
                "manage.html",
                page="settings" if request.path == "/settings" else "requests",
                cfg=cfg,
                options=manager.OPTIONS,
                limits=manager.LIMITS,
                mapping=json.dumps(cfg["mapping"], indent=2),
                report=manager.load(db, "report", {}),
                jobs=jobs,
                admin=True,
                account_exists=bool(access.account())
                if request.path == "/settings"
                else False,
                match=connections.get("MATCH_MODE", "files"),
                dedicated=any(
                    connections.get(p + "_DEDICATED") == "true"
                    for p in ("SONARR", "RADARR")
                ),
                used=sum(j["size"] for j in jobs),
                auto=connections.get("AUTO_REQUEST") == "true",
                shared=any(providers.is_shared(p) for p in ("sonarr", "radarr")),
                cleanup=connections.get("AUTO_CLEANUP", "false"),
            )
