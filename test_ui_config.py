import json
import os
import tempfile
from contextlib import closing
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from xml.etree import ElementTree as ET

import access
import app
import connections
import integrations
import manager
from test_access import signed_in, token


class ConfigTests(TestCase):
    def setUp(self):
        self.addCleanup(connections.snapshot)
        self.enterContext(patch.object(connections, "current", {}))
        connections.snapshot()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(manager, "DATA", self.root))
        self.enterContext(patch.dict(os.environ, {}, clear=True))

    def test_playlist_preview_reads_current_channels_without_admin_changes(self):
        integrations.restore()
        client = signed_in()
        self.assertEqual(client.get("/silo-playlists.json").status_code, 400)
        connections.current.update(SILO_URL="http://silo", SILO_KEY="secret")
        report = dict(silo_source="", request_channels=[], scan_valid=False)
        with closing(manager.connect()) as db:
            manager.save(db, "config", dict(channels=["tbs", "amc"], silo_source="tv"))
            manager.save(db, "report", report)
        tbs = dict(guide_id="tbs", present=True, enabled=True)
        channels = dict(
            items=[
                tbs,
                dict(tbs, guide_id="amc", enabled=False),
                dict(tbs, guide_id="other"),
            ],
            page=dict(has_more=False),
        )
        sources = dict(
            items=[dict(id="tv", name="Replay", kind="playlist", enabled=True)]
        )

        def read(route, **params):
            if route == "/admin/tv/sources":
                return sources
            self.assertEqual(route, "/admin/tv/sources/tv/channels")
            return channels

        with (
            patch("lineup.Silo.get", side_effect=read),
            patch.object(app.controls.wake, "set") as wake,
            patch.object(manager, "automatic") as auto,
        ):
            response = client.get("/silo-playlists.json")
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.json["source"], "tv")
            self.assertEqual(response.json["eligible"], ["tbs"])
            self.assertEqual(response.json["error"], "")
            tbs["enabled"] = False
            self.assertEqual(client.get("/silo-playlists.json").json["eligible"], [])
            tbs["enabled"] = True
            channels["matching"] = 5
            failed = client.get("/silo-playlists.json").json
            self.assertTrue(failed["error"])
            self.assertEqual(failed["eligible"], [])
            wake.assert_not_called()
            auto.assert_not_called()
        with closing(manager.connect()) as db:
            self.assertEqual(manager.load(db, "report", {}), report)

    def test_unconfigured_lineup_is_empty(self):
        integrations.restore()
        client = signed_in()
        for name, value in (
            ("snapshot", {"old": {}}),
            ("catalog", {"old": "Old"}),
            ("updated", 0),
            ("problem", "previous failure"),
            ("DATA", self.root),
        ):
            self.enterContext(patch.object(app, name, value))
        with (
            patch.object(app.controls.wake, "wait", side_effect=StopIteration),
            patch.object(app.subprocess, "run") as run,
        ):
            with self.assertRaises(StopIteration):
                app.refresh()
            run.assert_not_called()
        self.assertEqual(app.catalog, {})
        self.assertEqual(client.get("/coverage.json").json["channels"], [])
        self.assertIn(b"./providers#xmltv", client.get("/").data)
        playlist = client.get("/channels.m3u")
        self.assertEqual(playlist.status_code, 200)
        self.assertTrue(playlist.data.startswith(b"#EXTM3U"))
        self.assertNotIn(b"#EXTINF", playlist.data)
        self.assertEqual(list(ET.fromstring(client.get("/guide.xml").data)), [])
        self.assertEqual(client.get("/live/signal.ts").status_code, 404)
        app.problem = "Invalid feed"
        self.assertEqual(client.get("/guide.xml").status_code, 503)

    def test_clearing_lineup_discards_old_scan_and_loads_new_guide(self):
        integrations.restore()
        client = signed_in()
        source = self.root / "new.xml"
        source.write_text(
            '<tv><channel id="new"><display-name>New</display-name></channel>'
            '<programme channel="new" start="20200101000000 +0000" stop="20200101010000 +0000"/></tv>'
        )
        connections.current["XMLTV"] = str(source)
        connections.snapshot()
        with closing(manager.connect()) as db:
            manager.save(
                db,
                "report",
                dict(
                    healthy=True,
                    selection=["old"],
                    proposals=[{"title": "Old"}],
                    problem="HTTP 429",
                ),
            )
            manager.save(db, "missing_channels", ["old"])
        for name, value in (
            ("snapshot", {"old": {}}),
            ("catalog", {"old": "Old"}),
            ("updated", 0),
            ("problem", "HTTP 429"),
            ("DATA", self.root),
        ):
            self.enterContext(patch.object(app, name, value))
        with patch.object(app.controls.wake, "wait", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                app.refresh()
        self.assertEqual(app.catalog, {"new": "New"})
        self.assertEqual(client.get("/channels.m3u").status_code, 200)
        self.assertIn(b"Select guide channels", client.get("/").data)
        self.assertIn(b"Add channels in Settings", client.get("/requests").data)
        with closing(manager.connect()) as db:
            report = manager.load(db, "report", {})
            self.assertFalse(report["healthy"])
            self.assertEqual(report["proposals"], [])
            self.assertEqual(manager.load(db, "missing_channels", None), [])

    def test_upgrade(self):
        os.environ.update(
            SONARR_URL="http://old",
            SONARR_KEY="old-key",
            SONARR_PROFILE="4",
            SONARR_SHARED="true",
            RADARR_PROFILE="7",
            SEERR_URL="http://requests",
            SEERR_KEY="secret-value",
            AUTH_MODE="proxy",
            TRUSTED_PROXIES="127.0.0.1",
            PROXY_USER_HEADER="Remote-User",
            XMLTV="http://guide",
            CHANNELS="old",
            MATCH_MODE="files",
            AUTO_REQUEST="false",
            AUTO_CLEANUP="false",
            ADMIN_SHA256="retired",
            REFRESH_SECONDS="21600",
        )
        with closing(manager.connect()) as db:
            manager.save(db, "config", dict(series_quality=8, channels=["saved"]))
            manager.save(
                db,
                "connections",
                integrations.cipher()
                .encrypt(
                    json.dumps(
                        dict(SONARR_URL="http://saved", SONARR_KEY="saved-key")
                    ).encode()
                )
                .decode(),
            )
        integrations.restore()
        expected = connections.current.copy()
        self.assertTrue((self.root / "before-ui.sqlite").is_file())
        self.assertNotIn("ADMIN_SHA256", expected)
        self.assertEqual(expected["SONARR_KEY"], "saved-key")
        self.assertEqual(expected["SEERR_KEY"], "secret-value")
        self.assertEqual(expected["SONARR_URL"], "http://saved")
        os.environ.clear()
        integrations.restore()
        self.assertEqual(connections.current, expected)
        with closing(manager.connect()) as db:
            cfg = manager.settings(db)
            self.assertEqual(cfg["channels"], ["saved"])
            self.assertEqual(cfg["series_quality"], 8)
            self.assertEqual(cfg["movie_quality"], 7)
            self.assertEqual(manager.load(db, "refresh_seconds", 0), 21600)
            self.assertNotIn("secret-value", manager.load(db, "connections", ""))
        client = app.app.test_client()
        self.assertEqual(client.get("/settings").status_code, 403)
        self.assertEqual(
            client.get("/settings", headers={"Remote-User": "user"}).status_code, 200
        )
        os.environ.update(AUTH_MODE="local", AUTO_REQUEST="true", SONARR_KEY="stale")
        integrations.restore()
        self.assertEqual(connections.current, expected)

    def test_clean_install_ignores_old_environment(self):
        os.environ.update(
            AUTO_REQUEST="true",
            AUTH_MODE="proxy",
            SONARR_KEY="unused",
            CHANNELS="all",
            SONARR_PROFILE="4",
        )
        integrations.restore()
        self.assertEqual(access.mode(), "local")
        self.assertFalse(connections.get("SONARR_KEY"))
        self.assertFalse(connections.get("AUTO_REQUEST"))
        with closing(manager.connect()) as db:
            self.assertFalse(manager.settings(db)["channels"])

    def test_switch_with_form_open_during_restart(self):
        self.enterContext(patch.dict(app.app.config, SECRET_KEY=None))
        integrations.restore()
        access.restore_sessions(app.app)
        client = signed_in()
        client.get("/settings")
        form = dict(
            csrf=token(client),
            mode="proxy",
            TRUSTED_PROXIES="127.0.0.1",
            PROXY_USER_HEADER="Remote-User",
        )
        app.app.secret_key = None
        integrations.restore()
        access.restore_sessions(app.app)
        headers = {"Remote-User": "admin"}
        self.assertEqual(
            client.post("/authentication", data=form, headers=headers).status_code, 303
        )
        integrations.restore()
        self.assertEqual(access.mode(), "proxy")
        self.assertEqual(
            app.app.test_client().get("/settings", headers=headers).status_code, 200
        )
        with closing(manager.connect()) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM local_sessions").fetchone()[0], 0
            )

    def test_expired_auth_form_explains_unsaved_change(self):
        integrations.restore()
        client = signed_in()
        with closing(manager.connect()) as db, db:
            db.execute("UPDATE local_sessions SET expires=0")
        result = client.post(
            "/authentication", data=dict(csrf=token(client), mode="proxy")
        )
        self.assertEqual(result.status_code, 403)
        self.assertIn(b"Your session expired", result.data)
        self.assertIn(b"previous sign-in method is still active", result.data)
        self.assertEqual(access.mode(), "local")

    def test_proxy_only_shared_profile(self):
        integrations.restore()
        client = signed_in()
        form = dict(csrf=token(client), mode="proxy")
        self.assertEqual(client.post("/authentication", data=form).status_code, 400)
        form.update(TRUSTED_PROXIES="127.0.0.1", PROXY_USERS="alice")
        self.assertEqual(client.post("/authentication", data=form).status_code, 400)
        form.update(PROXY_USERS="")
        self.assertEqual(client.post("/authentication", data=form).status_code, 303)
        integrations.restore()
        first = app.app.test_client()
        self.assertIn(b"Shared administrator", first.get("/settings").data)
        self.assertEqual(
            first.post(
                "/preferences",
                data=dict(field="accent", value="Blue", csrf=token(first)),
            ).status_code,
            303,
        )
        other = app.app.test_client()
        self.assertIn(
            b"--accent: #60a5fa;",
            other.get("/", headers={"X-Forwarded-User": "someone"}).data,
        )
        self.assertEqual(
            other.get(
                "/settings",
                environ_overrides={"REMOTE_ADDR": "10.0.0.2"},
                headers={"X-Forwarded-For": "127.0.0.1"},
            ).status_code,
            403,
        )
        self.assertEqual(
            other.post(
                "/preferences", data=dict(field="accent", value="Rose")
            ).status_code,
            403,
        )
        with patch.dict(connections.current, PROXY_USER_HEADER="Remote-User"):
            self.assertEqual(other.get("/settings").status_code, 403)
            self.assertNotIn(
                b"--accent: #60a5fa;",
                other.get("/", headers={"Remote-User": "Shared administrator"}).data,
            )

    def test_proxy_group_only(self):
        integrations.restore()
        client = signed_in()
        form = dict(
            csrf=token(client),
            mode="proxy",
            TRUSTED_PROXIES="127.0.0.1",
            PROXY_GROUPS="staff",
            PROXY_GROUP_HEADER="Roles",
            PROXY_GROUP_SEPARATOR="|",
        )
        self.assertEqual(client.post("/authentication", data=form).status_code, 403)
        headers = {"Roles": "users|staff"}
        self.assertEqual(
            client.post("/authentication", data=form, headers=headers).status_code, 303
        )
        integrations.restore()
        self.assertEqual(client.get("/settings", headers=headers).status_code, 200)
        self.assertEqual(
            client.get("/settings", headers={"Roles": "users"}).status_code, 403
        )
        self.assertEqual(client.get("/settings").status_code, 403)

    def test_proxy_verification_feedback(self):
        integrations.restore()
        client = signed_in()
        headers = {"Accept": "application/json", "Remote-Principal": "alex"}
        page = client.get("/settings", headers=headers).data
        methods = page.split(b'id="auth-mode">')[1].split(b"</select>")[0]
        self.assertEqual(methods.count(b"<option"), 2)
        self.assertIn(b">Local account</option>", methods)
        self.assertIn(b">Trusted proxy</option>", methods)
        self.assertIn(b'name="PROXY_USER_HEADER" value=""', page)
        form = dict(
            csrf=token(client),
            mode="proxy",
            TRUSTED_PROXIES="127.0.0.1",
            PROXY_USER_HEADER="X-Forwarded-User",
        )
        result = client.post("/authentication", data=form, headers=headers)
        self.assertEqual(result.status_code, 403)
        self.assertIn("X-Forwarded-User", result.json["message"])
        self.assertEqual(access.mode(), "local")
        form.update(PROXY_USER_HEADER="Remote-Principal", PROXY_GROUPS="admins")
        self.assertEqual(
            client.post("/authentication", data=form, headers=headers).status_code, 400
        )
        form.update(PROXY_GROUPS="")
        self.assertEqual(
            client.post(
                "/authentication", data=form, headers={"Accept": "application/json"}
            ).status_code,
            403,
        )
        self.assertTrue(
            client.post("/authentication", data=form, headers=headers).json["saved"]
        )
        self.assertEqual(access.mode(), "proxy")
        integrations.restore()
        self.assertEqual(connections.get("PROXY_USER_HEADER"), "Remote-Principal")
        self.assertEqual(client.get("/settings").status_code, 403)
        self.assertIn(
            b'value="proxy" selected', client.get("/settings", headers=headers).data
        )

    def test_verified_switch(self):
        integrations.restore()
        client = signed_in()
        form = dict(
            csrf=token(client),
            mode="proxy",
            TRUSTED_PROXIES="127.0.0.1",
            PROXY_USER_HEADER="Remote-User",
            PROXY_GROUP_HEADER="Remote-Groups",
            PROXY_GROUP_SEPARATOR="|",
            PROXY_GROUPS="admins",
        )
        headers = {"Remote-User": "person", "Remote-Groups": "staff|admins"}
        self.assertEqual(client.post("/authentication", data=form).status_code, 403)
        self.assertEqual(client.get("/settings").status_code, 200)
        self.assertEqual(
            client.post("/authentication", data=form, headers=headers).status_code, 303
        )
        integrations.restore()
        self.assertEqual(client.get("/settings").status_code, 403)
        self.assertEqual(client.get("/settings", headers=headers).status_code, 200)
        form.update(mode="local", csrf=token(client), username="admin", password="no")
        self.assertEqual(
            client.post("/authentication", data=form, headers=headers).status_code, 403
        )
        self.assertEqual(access.mode(), "proxy")
        form.update(password="test password 123")
        self.assertEqual(
            client.post("/authentication", data=form, headers=headers).status_code, 303
        )
        integrations.restore()
        self.assertEqual(access.mode(), "local")
        self.assertEqual(connections.get("PROXY_USER_HEADER"), "Remote-User")
        self.assertEqual(connections.get("PROXY_GROUP_SEPARATOR"), "|")
        self.assertEqual(client.get("/settings").status_code, 200)
        self.assertEqual(
            app.app.test_client().get("/settings", headers=headers).status_code, 303
        )

    def test_request_settings_allow_blank_or_zero_limits_and_optional_request_tag(self):
        integrations.restore()
        client = signed_in()
        connections.current.update(SONARR_URL="http://sonarr", SONARR_KEY="secret")
        form = dict(
            csrf=token(client),
            section="requests",
            series="sonarr",
            movie="off",
            hours="72",
            daily="2",
            budget="",
            grace="",
            mapping="{}",
            match="files",
            AUTO_REQUEST="true",
            AUTO_CLEANUP="false",
            sonarr_scope="season",
            request_tag="Replay-TV",
        )
        for invalid in (
            dict(grace="-1"),
            dict(budget="-1"),
            dict(request_tag="bad tag"),
            dict(sonarr_scope="all"),
        ):
            self.assertEqual(
                client.post("/operation", data=dict(form, **invalid)).status_code, 400
            )
        for value in ("", "0"):
            self.assertEqual(
                client.post(
                    "/operation", data=dict(form, budget=value, grace=value)
                ).status_code,
                303,
            )
            with closing(manager.connect()) as db:
                cfg = manager.settings(db)
                self.assertEqual((cfg["grace"], cfg["budget"]), (0, 0))
                self.assertEqual(
                    (cfg["sonarr_scope"], cfg["request_tag"]), ("season", "replay-tv")
                )
        with closing(manager.connect()) as db:
            manager.save(db, "config", dict(cfg, channels=["a"]))
            report = dict(
                selection=["a"], scan_valid=True, request_channels=[], proposals=[]
            )
            manager.save(db, "report", report)
            self.assertIn("No eligible channels", client.get("/requests").text)
            manager.save(
                db,
                "report",
                dict(
                    report,
                    request_channels=["a"],
                    request_results={"unmatched": 2},
                ),
            )
            self.assertIn("2 unmatched", client.get("/requests").text)

    def test_unlimited_daily_requests_keep_automation_and_other_limits(self):
        integrations.restore()
        client = signed_in()
        form = dict(
            csrf=token(client),
            section="requests",
            series="off",
            movie="off",
            hours="48",
            budget="150",
            grace="96",
            mapping="{}",
            match="files",
            AUTO_REQUEST="true",
            AUTO_CLEANUP="false",
        )
        for values in [
            dict(disable_daily="1"),
            dict(daily="9"),
            dict(disable_daily="1"),
        ]:
            self.assertEqual(
                client.post("/operation", data=dict(form, **values)).status_code, 303
            )
        with closing(manager.connect()) as db:
            cfg = manager.settings(db)
            self.assertEqual((cfg["daily"], cfg["previous_daily"]), (0, 9))
            self.assertEqual((cfg["budget"], cfg["grace"]), (150, 96))
            self.assertEqual(connections.get("AUTO_REQUEST"), "true")
        self.assertEqual(
            client.post("/operation", data=dict(form, daily="9")).status_code, 303
        )
        with closing(manager.connect()) as db:
            self.assertEqual(manager.settings(db)["daily"], 9)

    def test_storage_and_retention_toggles_are_independent(self):
        integrations.restore()
        client = signed_in()
        form = dict(
            csrf=token(client),
            section="requests",
            series="off",
            movie="off",
            daily="3",
            hours="24",
            mapping="{}",
            match="files",
            AUTO_REQUEST="true",
            AUTO_CLEANUP="false",
        )

        def save(**limits):
            response = client.post("/operation", data=dict(form, **limits))
            self.assertEqual(response.status_code, 303)
            with closing(manager.connect()) as db:
                cfg = manager.settings(db)
            self.assertEqual(cfg["daily"], 3)
            self.assertEqual(connections.get("AUTO_CLEANUP"), "false")
            return cfg

        save(budget="820", grace="72")
        cfg = save(budget="820", disable_grace="1")
        self.assertEqual(
            (cfg["budget"], cfg["grace"], cfg["previous_grace"]), (820, 0, 72)
        )
        cfg = save(disable_budget="1", disable_grace="1")
        self.assertEqual((cfg["budget"], cfg["grace"]), (0, 0))
        self.assertEqual((cfg["previous_budget"], cfg["previous_grace"]), (820, 72))
        cfg = save(disable_budget="1", grace="72", previous_budget="730")
        self.assertEqual(
            (cfg["budget"], cfg["grace"], cfg["previous_budget"]), (0, 72, 730)
        )
        cfg = save(budget="730", grace="72")
        self.assertNotIn("previous_grace", cfg)
        self.assertNotIn("previous_budget", cfg)
        cfg = save(budget="0", grace="")
        self.assertEqual((cfg["previous_budget"], cfg["previous_grace"]), (730, 72))
        self.assertEqual(
            client.post(
                "/operation",
                data=dict(form, disable_budget="1", grace="72", previous_budget="-1"),
            ).status_code,
            400,
        )

    def test_settings_sections_save_independently(self):
        integrations.restore()
        c = signed_in()
        csrf = token(c)
        playback = dict(
            csrf=csrf,
            section="playback",
            timing="daily",
            resync_zone="UTC",
            resync_time="02:30",
        )
        self.assertEqual(
            c.post("/manage", data=playback).location, "./settings#playback"
        )
        form = dict(
            csrf=csrf,
            section="requests",
            series="off",
            movie="off",
            hours="72",
            daily="2",
            budget="100",
            grace="12",
            mapping="{}",
            match="files",
            AUTO_REQUEST="true",
            AUTO_CLEANUP="false",
        )
        self.assertEqual(c.post("/operation", data=form).status_code, 303)
        self.assertEqual(
            c.post(
                "/operation", data=dict(form, hours="0", AUTO_REQUEST="false")
            ).status_code,
            400,
        )
        self.assertEqual(connections.get("AUTO_REQUEST"), "true")
        channels = dict(
            csrf=csrf,
            section="channels",
            original_channels="",
            channel_id=["a", "b", "a"],
            request_channel="a",
            silo_source="",
            hours="24",
        )
        self.assertEqual(c.post("/manage", data=channels).status_code, 303)
        self.assertEqual(c.post("/manage", data=channels).status_code, 409)
        self.assertEqual(
            c.post(
                "/manage", data=dict(playback, channels="c", silo_source="")
            ).status_code,
            303,
        )
        with closing(manager.connect()) as db:
            cfg = manager.settings(db)
            self.assertEqual(cfg["channels"], ["a", "b"])
            self.assertEqual(cfg["request_channels"], ["a"])
            self.assertEqual(cfg["hours"], 72)
            self.assertEqual(cfg["resync_time"], "02:30")

    def test_picker_adds_only_selected_channels_and_queues_refresh(self):
        integrations.restore()
        c = signed_in()
        self.enterContext(patch.object(app, "catalog", {"a": "A", "b": "B", "c": "C"}))
        wake = self.enterContext(patch.object(app.controls, "wake"))
        with closing(manager.connect()) as db:
            manager.save(
                db, "config", dict(channels=["b"], silo_source="tv", silo_guide="guide")
            )
        form = dict(
            csrf=token(c),
            original_channels="b",
            channel_id=["c", "a", "c"],
            request_channel="c",
            silo_source="",
            guide_source="",
            clean_removed="1",
        )
        response = c.post("/channels/add", data=form)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["channels"], ["a", "b", "c"])
        wake.set.assert_called_once()
        with closing(manager.connect()) as db:
            cfg = manager.settings(db)
            self.assertEqual(cfg["channels"], ["a", "b", "c"])
            self.assertEqual(cfg["request_channels"], ["b"])
            self.assertEqual(cfg["silo_source"], "tv")
            self.assertEqual(cfg["silo_guide"], "guide")
        self.assertIn(
            b'name="original_channels" value="a, b, c"', c.get("/settings").data
        )
        self.assertEqual(c.post("/channels/add", data=form).status_code, 409)
        wake.set.assert_called_once()

    def test_picker_validates_entire_selection_before_adding(self):
        integrations.restore()
        c = signed_in()
        self.enterContext(patch.object(app, "catalog", {"a": "A", "x,y": "Invalid"}))
        wake = self.enterContext(patch.object(app.controls, "wake"))
        form = dict(original_channels="", channel_id="a")
        self.assertEqual(c.post("/channels/add", data=form).status_code, 403)
        form["csrf"] = token(c)
        for ids in ([], ["a", "missing"], ["a", "x,y"]):
            invalid = dict(form, channel_id=ids)
            self.assertEqual(c.post("/channels/add", data=invalid).status_code, 400)
        wake.set.assert_not_called()
        self.assertEqual(c.post("/channels/add", data=form).status_code, 200)
        with closing(manager.connect()) as db:
            cfg = manager.settings(db)
            self.assertEqual(cfg["channels"], ["a"])
            self.assertEqual(cfg["request_channels"], [])

    def test_channel_picker(self):
        integrations.restore()
        c = signed_in()
        html = c.get("/settings").data
        self.assertIn(b'id="channel-picker"', html)
        self.assertNotIn(b'name="channels"', html)
        form = dict(
            csrf=token(c), section="channels", original_channels="", silo_source=""
        )
        self.assertEqual(c.post("/manage", data=form).status_code, 400)
        form.update(
            channel_id=["HBO.East", "HBO.West"],
            request_channel=["HBO.East", "unselected"],
        )
        self.assertEqual(c.post("/manage", data=form).status_code, 303)
        with closing(manager.connect()) as db:
            cfg = manager.settings(db)
            self.assertEqual(cfg["channels"], ["HBO.East", "HBO.West"])
            self.assertEqual(cfg["request_channels"], ["HBO.East"])
        clear = dict(
            csrf=form["csrf"],
            section="channels",
            original_channels="HBO.East, HBO.West",
            silo_source="",
        )
        # A page whose lineup never loaded must not wipe the saved channels.
        self.assertEqual(c.post("/manage", data=clear).status_code, 400)
        with closing(manager.connect()) as db:
            self.assertEqual(len(manager.settings(db)["channels"]), 2)
        clear["clear_channels"] = "1"
        self.assertEqual(c.post("/manage", data=clear).status_code, 303)
        with closing(manager.connect()) as db:
            cfg = manager.settings(db)
            self.assertEqual(cfg["channels"], [])
            self.assertEqual(cfg["request_channels"], [])
        form["original_channels"] = ""
        form["request_channel"] = []
        self.assertEqual(c.post("/manage", data=form).status_code, 303)
        with closing(manager.connect()) as db:
            cfg = manager.settings(db)
            self.assertEqual(cfg["channels"], ["HBO.East", "HBO.West"])
            self.assertEqual(cfg["request_channels"], [])

    def test_connections_are_part_of_settings(self):
        integrations.restore()
        c = signed_in()
        for path in ("/settings", "/providers"):
            page = c.get(path).data
            self.assertNotIn(b">Providers</a>", page)
            self.assertIn(b'data-tab="connections"', page)
            self.assertIn(b'href="./settings" aria-current="page"', page)

    def test_operation_and_setup(self):
        integrations.restore()
        c = app.app.test_client()
        c.get("/login")
        self.assertEqual(
            c.post(
                "/login",
                data=dict(
                    csrf=token(c),
                    username="admin",
                    password="long password",
                ),
            ).status_code,
            303,
        )
        self.assertFalse((self.root / "setup-key").exists())
        form = dict(
            csrf=token(c), match="files", AUTO_REQUEST="false", AUTO_CLEANUP="true"
        )
        self.assertEqual(c.post("/operation", data=form).status_code, 400)
        form.update(AUTO_CLEANUP="false", AUTO_REQUEST="true", match="silo")
        self.assertEqual(c.post("/operation", data=form).status_code, 400)
        form.update(match="files")
        self.assertEqual(c.post("/operation", data=form).status_code, 303)
        integrations.restore()
        self.assertEqual(connections.get("AUTO_REQUEST"), "true")
        self.assertEqual(connections.get("AUTO_CLEANUP"), "false")
        form.update(AUTO_REQUEST="false")
        self.assertEqual(c.post("/operation", data=form).status_code, 303)
        self.assertEqual(connections.get("AUTO_REQUEST"), "false")

    def test_shared_cleanup_requires_explicit_opt_in(self):
        integrations.restore()
        c = signed_in()
        data = dict(
            csrf=token(c), match="files", AUTO_REQUEST="false", AUTO_CLEANUP="verified"
        )
        self.assertEqual(c.post("/operation", data=data).status_code, 400)
        connections.current["SONARR_SHARED"] = "true"
        self.assertEqual(
            c.post("/operation", data=dict(data, AUTO_CLEANUP="true")).status_code, 400
        )
        self.assertEqual(c.post("/operation", data=data).status_code, 303)
        integrations.restore()
        self.assertEqual(connections.get("AUTO_CLEANUP"), "verified")
        self.assertIn(b'value="verified" selected', c.get("/settings").data)
        self.assertEqual(
            c.post("/operation", data=dict(data, AUTO_CLEANUP="false")).status_code, 303
        )
        self.assertEqual(connections.get("AUTO_CLEANUP"), "false")
