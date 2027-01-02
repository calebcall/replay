import json
import threading
import time
from contextlib import closing
from urllib.parse import urlencode

import requests
from flask import abort, flash, redirect, render_template, request

import access
import connections
import filler
import guide_sync
import history
import integrations
import manager
import providers
import request_channels
import title_lookup
from lineup import Silo

wake = threading.Event()
force = threading.Event()


def silo_guides():
    if not integrations.configured("silo"):
        abort(400, "Connect Silo before choosing a guide.")
    try:
        return guide_sync.sources(connections.view.get())
    except guide_sync.SyncError as exc:
        abort(502, str(exc))


def register(app):
    @app.get("/silo-guides.json")
    def available_guides():
        return {"items": silo_guides()}, 200, {"Cache-Control": "no-store"}

    @app.get("/silo-playlists.json")
    def silo_playlists():
        if not integrations.configured("silo"):
            abort(400)
        with closing(manager.connect()) as db:
            cfg = manager.settings(db)
        try:
            client = Silo()
            sources = request_channels.playlists(client)
            eligible, error = request_channels.selection(cfg, client)
            return (
                {
                    "source": cfg.get("silo_source", ""),
                    "eligible": sorted(eligible),
                    "error": error,
                    "items": [
                        {"id": key, "name": row["name"], "enabled": row["enabled"]}
                        for key, row in sources.items()
                    ],
                },
                200,
                {"Cache-Control": "no-store"},
            )
        except request_channels.ERRORS:
            abort(502)

    @app.post("/match")
    def match_title():
        with closing(manager.connect()) as db:
            report = manager.load(db, "report", {})
            cfg = manager.settings(db)
            j = next(
                (
                    item
                    for item in report.get("proposals", [])
                    if item["key"] == request.form.get("key")
                ),
                None,
            )
            if (
                not j
                or j["provider"] not in title_lookup.ARR
                or cfg[j["kind"]] != j["provider"]
                or j["last_end"] <= time.time()
            ):
                return {"message": "This listing changed. Refresh the guide."}, 409
            approved = cfg["mapping"].get(j["label"], {}).get(j["identifier"])
            if approved:
                match = title_lookup.selected(db, j)
                return {
                    "approved": True,
                    "match": match
                    if match and match["id"] == approved
                    else {"id": approved, "title": j["title"]},
                    "choices": [],
                }
            try:
                if "choice" in request.form:
                    match = title_lookup.choose(db, j, int(request.form["choice"]))
                    return {"match": match, "choices": []}
                term = request.form.get("term", "").strip()[:160]
                choices = title_lookup.lookup(
                    db, j, term, refresh="term" in request.form
                )
                return {"match": title_lookup.selected(db, j), "choices": choices}
            except providers.Hold as exc:
                return {"message": str(exc)}, 409
            except (
                requests.RequestException,
                ValueError,
                KeyError,
                AttributeError,
                TypeError,
            ):
                return {
                    "message": "Could not search the provider. Check its connection and retry."
                }, 502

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
                back = "./requests#history"
                if request.args.get("view") in history.VIEWS:
                    back = "./requests?" + urlencode(
                        {
                            key: request.args.get(key, "")
                            for key in ("view", "q", "page")
                        }
                    )
                if "refresh" in request.form:
                    force.set()
                    wake.set()
                    flash("Guide and import refresh queued.")
                    return redirect(back, 303)
                if "cleanup_selected" in request.form:
                    try:
                        selected = set(request.form.getlist("cleanup_job"))
                        manager.queue_cleanup(db, selected, int(time.time()))
                    except providers.Hold as exc:
                        abort(409, str(exc))
                    wake.set()
                    flash(
                        f"Queued {len(selected)} files for verification. Cleanup requires two eligible scans at least an hour apart."
                    )
                    return redirect(back, 303)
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
                    db.execute(
                        "UPDATE channel_removals SET skip_grace=0 WHERE job=?",
                        (request.form["pin"],),
                    )
                    db.execute(
                        "DELETE FROM manual_cleanup WHERE job=?", (request.form["pin"],)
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
                        section = request.form.get("section")
                        if section is not None and section not in (
                            "channels",
                            "playback",
                            "zone",
                        ):
                            abort(400)
                        if section:
                            new = manager.section_settings(cfg, request.form, section)
                        else:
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
                            "Could not read the channel lineup. Reload Settings and try again."
                            if section == "channels"
                            else "Check the schedule and resync time. Daily resync needs a time zone in Settings → Account."
                            if section == "playback"
                            else "Choose a time zone from the list."
                            if section == "zone"
                            else "Check the numeric limits, provider choices and ID mappings.",
                        )
                    if section == "channels" and "guide_source" in request.form:
                        if not integrations.configured("silo"):
                            abort(400, "Connect Silo before choosing a guide.")
                        guide = request.form["guide_source"]
                        saved = cfg.get("silo_guide", "")
                        if request.form.get("original_guide", saved) != saved:
                            abort(409, "Guide selection changed. Reload before saving.")
                        if (
                            guide
                            and guide != saved
                            and not any(row["id"] == guide for row in silo_guides())
                        ):
                            abort(
                                400,
                                "Choose an enabled Silo guide or turn off guide sync.",
                            )
                        new["silo_guide"] = guide
                    with integrations.lock:
                        if connections.stale():
                            abort(
                                409,
                                "Connections changed. Reload Settings and try again.",
                            )
                        for name in () if section else (new["series"], new["movie"]):
                            if name != "off" and not integrations.configured(name):
                                abort(
                                    400,
                                    f"Connect {integrations.NAMES[name]} in Settings → Connections before choosing it for requests.",
                                )
                        if section == "channels" and request.form.get(
                            "original_channels"
                        ) != ", ".join(cfg["channels"]):
                            abort(409, "Channels changed. Reload before saving.")
                        expedite = False
                        if section not in ("playback", "zone"):
                            source = request.form.get(
                                "silo_source", cfg.get("silo_source", "")
                            )
                            if (
                                source
                                and source != cfg.get("silo_source")
                                and not integrations.configured("silo")
                            ):
                                abort(400, "Connect Silo before choosing a playlist.")
                            new["silo_source"] = source
                            selected = (
                                request.form.getlist("request_channel")
                                if "silo_source" in request.form
                                else cfg.get("request_channels", cfg["channels"])
                            )
                            new["request_channels"] = sorted(
                                set(new["channels"]).intersection(selected)
                            )
                            expedite = request.form.get("clean_removed") == "1"
                        if expedite and request.form.get(
                            "original_channels"
                        ) != ", ".join(cfg["channels"]):
                            abort(
                                409,
                                "Channels changed. Reload before removing channels.",
                            )
                        try:
                            removed = manager.save_channels(
                                db, cfg, new, expedite, int(time.time())
                            )
                        except ValueError as exc:
                            abort(409, str(exc))
                    if removed and expedite:
                        flash(
                            "Channels removed. Unused Replay files will skip retention after guide and ownership checks. Automatic cleanup settings still apply."
                        )
                    else:
                        flash("Settings saved. Guide refresh queued.")
                wake.set()
                return redirect(
                    back
                    if "pin" in request.form
                    else "./settings#playback"
                    if request.form.get("section") == "playback"
                    else "./settings#time-zone"
                    if request.form.get("section") == "zone"
                    else "./settings",
                    303,
                )
            report = manager.load(db, "report", {})
            now = int(time.time())
            activity = (
                history.page(db, report, request.args, now, cfg)
                if request.path != "/settings"
                else {}
            )
            ready = manager.cleanup_ready(cfg, report)
            for j in activity.get("jobs", []):
                j["enabled"] = manager.cleanup_enabled(j["provider"])
                j["selectable"] = ready and manager.can_expedite(j, now)
            missing = sorted(
                set(cfg["channels"]) & set(manager.load(db, "missing_channels", []))
            )
            matches = {
                (r["provider"], r["label"]): r
                for r in db.execute(
                    "SELECT provider,label,choice,results != '[]' AS found FROM title_matches"
                )
            }
            for j in activity.get("visible", []):
                if j["provider"] not in title_lookup.ARR:
                    continue
                j["external"] = cfg["mapping"].get(j["label"], {}).get(j["identifier"])
                row = matches.get((j["provider"], j["label"]))
                if row:
                    j["matched"] = json.loads(row["choice"]) if row["choice"] else None
                    j["found"] = bool(row["found"])
            return render_template(
                "manage.html",
                page="settings" if request.path == "/settings" else "requests",
                cfg=cfg,
                options=manager.OPTIONS,
                limits=manager.LIMITS,
                defaults=manager.DEFAULT,
                zones=manager.RESYNC_ZONES,
                zone=manager.zone(cfg),
                configured=integrations.configured,
                mapping=json.dumps(cfg["mapping"], indent=2),
                report=report,
                missing_channels=missing,
                cleanup_ready=ready,
                now=now,
                **activity,
                admin=True,
                account_exists=bool(access.account())
                if request.path == "/settings"
                else False,
                match=connections.get("MATCH_MODE", "files"),
                dedicated=any(
                    connections.get(p + "_DEDICATED") == "true"
                    for p in ("SONARR", "RADARR")
                ),
                auto=connections.get("AUTO_REQUEST") == "true",
                shared=any(providers.is_shared(p) for p in ("sonarr", "radarr")),
                cleanup=connections.get("AUTO_CLEANUP", "false"),
            )
