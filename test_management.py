import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import requests

import app
import connections
import manager as m
import providers
from test_access import signed_in, token


class Management(TestCase):
    def setUp(self):
        self.addCleanup(connections.snapshot)
        self.enterContext(patch.object(connections, "current", {}))
        connections.snapshot()
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.object(m, "DATA", self.root))
        self.enterContext(
            patch.dict(
                connections.current,
                {
                    "AUTO_REQUEST": "true",
                    "AUTO_CLEANUP": "false",
                },
            )
        )
        self.db = m.connect()
        self.addCleanup(self.db.close)
        self.now = int(time.time())
        self.cfg = dict(
            m.DEFAULT,
            series="sonarr",
            movie="radarr",
            channels=["a"],
            hours=1,
            grace=1,
            mapping={"series:Example": {"tvdb": 3, "tmdb": 4}},
        )
        m.save(self.db, "config", self.cfg)
        self.slot = dict(
            start=self.now,
            end=self.now + 3600,
            kind="series",
            title="Example",
            year=0,
            season=1,
            episode=5,
            status="No file match",
            path=None,
        )
        self.result = {"a": {"slots": [self.slot]}}

    def test_preview_channels_stay_in_report_only(self):
        self.cfg.update(channels=["a", "b"], request_channels=["b"])
        m.save(self.db, "config", self.cfg)
        self.result["b"] = {"slots": [dict(self.slot, start=self.now + 60)]}
        self.result["a"]["slots"].append(dict(self.slot, episode=6))
        with patch.object(providers, "submit", return_value=10) as submit:
            jobs = m.run(self.db, self.result, self.cfg, self.now)
        self.assertEqual(
            [(j["episode"], j["start"]) for j in jobs], [(5, self.now + 60)]
        )
        submit.assert_called_once()
        report = m.load(self.db, "report", {})
        self.assertEqual(len(report["proposals"]), 2)
        self.assertEqual(report["request_channels"], ["b"])

    def test_follow_enabled_silo_playlist(self):
        self.cfg.update(silo_source="replay", request_channels=[])
        m.save(self.db, "config", self.cfg)
        sources = {"items": [dict(kind="playlist", enabled=True, id="replay")]}

        def page(guide_id, enabled=True, present=True, more=False):
            return dict(
                items=[
                    dict(name="a", guide_id=guide_id, present=present, enabled=enabled)
                ],
                page=dict(has_more=more, next_cursor="second"),
            )

        with (
            patch.dict(connections.current, SILO_URL="http://silo", SILO_KEY="test"),
            patch("request_channels.Silo.get") as get,
            patch.object(providers, "submit", return_value=10) as submit,
        ):
            for response in (
                [sources, page("a", enabled=False)],
                [sources, page("a", present=False)],
                [sources, page("A")],
                [sources, page("a", more=True), requests.Timeout()],
                [dict(items=[])],
            ):
                get.side_effect = response
                self.assertEqual(m.run(self.db, self.result, self.cfg, self.now), [])
                submit.assert_not_called()
            for row, mismatch in [
                (page("old"), True),
                (page("a", enabled=False), False),
            ]:
                get.side_effect = [sources, row]
                m.run(self.db, self.result, self.cfg, self.now)
                self.assertEqual(
                    "no matching channel IDs"
                    in m.load(self.db, "report", {})["channel_error"],
                    mismatch,
                )
            get.side_effect = [sources, page("b", more=True), page("a")]
            m.run(self.db, self.result, self.cfg, self.now)
            get.assert_called_with(
                "/admin/tv/sources/replay/channels", limit=1000, cursor="second"
            )
            submit.assert_called_once()

    def test_channel_addition_is_preview_without_a_key(self):
        http = signed_in()
        form = dict(
            self.cfg,
            csrf=token(http),
            channels="a,b",
            mapping="{}",
            series="off",
            movie="off",
            silo_source="",
            request_channel="a",
        )
        self.assertEqual(http.post("/manage", data=form).status_code, 303)
        self.assertEqual(m.settings(self.db)["request_channels"], ["a"])
        form.pop("request_channel")
        self.assertEqual(http.post("/manage", data=form).status_code, 303)
        self.assertEqual(m.settings(self.db)["request_channels"], [])

    def test_activity_views_and_pagination(self):
        http = signed_in()
        self.db.executemany(
            "INSERT INTO jobs(title,provider,state,reason,size,last_end) VALUES(?,?,?,?,?,?)",
            [
                (
                    f"Series {i:02}",
                    "sonarr",
                    "Managed",
                    "Scheduled",
                    1000000000,
                    self.now,
                )
                for i in range(13)
            ]
            + [("Old movie", "radarr", "Removed", "Expired", 0, self.now)],
        )
        self.db.commit()
        m.save(
            self.db,
            "report",
            {
                "proposals": [
                    dict(
                        title=f"Missing {i:02}",
                        provider="off",
                        season=0,
                        year=2000,
                        start=self.now,
                    )
                    for i in range(22)
                ]
            },
        )
        first = http.get("/requests").data
        self.assertIn(b"Series 12", first)
        self.assertNotIn(b"Series 00", first)
        self.assertNotIn(b"Old movie", first)
        self.assertIn(b"13.00 GB", first)
        second = http.get("/requests?view=acquisitions&page=2").data
        self.assertIn(b"Series 00", second)
        self.assertNotIn(b"Series 12", second)
        self.assertIn(b"Series 01", http.get("/requests?q=series+01").data)
        deleted = http.get("/requests?view=deletions&q=expired").data
        self.assertIn(b"Old movie", deleted)
        self.assertNotIn(b"Series 12", deleted)
        self.assertIn(b"Deletion time unavailable", deleted)
        self.assertNotIn(b'name="pin"', deleted)
        missing = http.get("/requests?view=missing&page=999").data
        self.assertIn(b"Missing 21", missing)
        self.assertNotIn(b"Missing 01", missing)
        self.assertNotIn(b"Series 12", missing)

    def test_daily_limit_resets_at_midnight_in_the_chosen_zone(self):
        noon_utc = 1798804800  # 2027-01-01 12:00 UTC, 05:00 in Denver
        self.assertEqual(m.day_start(noon_utc, {}), noon_utc - 12 * 3600)
        denver = {"resync_zone": "America/Denver"}
        self.assertEqual(m.day_start(noon_utc, denver), noon_utc - 5 * 3600)
        # A legacy server-clock value counts as UTC.
        legacy = {"resync_zone": "localtime"}
        self.assertEqual(m.day_start(noon_utc, legacy), noon_utc - 12 * 3600)
        # Daylight saving: 2027-07-01 12:00 UTC is 06:00 in Denver.
        self.assertEqual(m.day_start(1814443200, denver), 1814443200 - 6 * 3600)
        http = signed_in()
        page = http.get("/settings").get_data(as_text=True)
        self.assertEqual(page.count('name="resync_zone"'), 1)
        self.assertNotIn("limit_zone", page)
        form = dict(csrf=token(http), section="zone")
        self.assertEqual(
            http.post("/manage", data=dict(form, resync_zone="localtime")).status_code,
            400,
        )
        saved = http.post("/manage", data=dict(form, resync_zone="America/Denver"))
        self.assertEqual(saved.location, "./settings#time-zone")
        self.assertEqual(m.settings(self.db)["resync_zone"], "America/Denver")
        self.assertIn(
            "Resets at midnight · America/Denver",
            http.get("/requests").get_data(as_text=True),
        )

    def test_request_summary_uses_the_daily_limit_across_filters(self):
        http = signed_in()
        start = m.day_start(self.now, self.cfg)
        self.db.executemany(
            "INSERT INTO jobs(state,created) VALUES(?,?)",
            [
                ("Removed", start),
                ("Pending", start),
                ("Processing", start),
                ("Managed", start - 1),
                ("Failed", start - 1),
                ("Review", start - 1),
            ],
        )
        m.save(self.db, "config", dict(self.cfg, daily=2))
        self.assertTrue(m.at_limit(self.db, m.settings(self.db), self.now))
        html = http.get("/requests?view=deletions&q=absent").get_data(as_text=True)
        self.assertIn("Total requests</small><strong>6</strong>", html)
        self.assertIn("3 <span>out of 2</span>", html)
        self.assertIn("In progress</small><strong>2</strong>", html)
        self.assertIn("1 failed · 1 to review", html)
        m.save(self.db, "config", dict(self.cfg, daily=0))
        self.assertFalse(m.at_limit(self.db, m.settings(self.db), self.now))
        self.assertIn(
            b"3 <span>out of Unlimited</span>", http.get("/requests?view=missing").data
        )

    def test_grouping(self):
        slots = [self.slot, dict(self.slot, episode=7), self.slot]
        self.assertEqual(len(m.plan(slots, self.cfg)), 2)
        self.assertEqual(len(m.plan(slots, dict(self.cfg, series="seerr"))), 1)
        self.assertEqual(m.plan([dict(self.slot, path="existing")], self.cfg), [])

    def test_channel_removal_scope(self):
        with patch.object(providers, "submit", return_value=10):
            m.run(self.db, self.result, self.cfg, self.now)
        jid = self.db.execute("SELECT id FROM jobs").fetchone()[0]
        self.db.execute(
            "INSERT INTO jobs(label,provider,season,episode,state,last_end) VALUES('series:Unused','sonarr',1,2,'Managed',?)",
            (self.now,),
        )
        self.db.commit()
        http = signed_in()
        data = dict(
            self.cfg,
            csrf=token(http),
            channels="b",
            original_channels="a",
            clean_removed="1",
            mapping="{}",
            series="off",
            movie="off",
        )
        self.assertEqual(http.post("/manage", data=data).status_code, 303)
        rows = self.db.execute("SELECT job,skip_grace FROM channel_removals")
        self.assertEqual([tuple(row) for row in rows], [(jid, 1)])
        self.assertEqual(http.post("/manage", data=data).status_code, 409)

    def test_admin(self):
        http = signed_in()
        self.assertEqual(http.get("/manage").status_code, 200)
        self.assertEqual(http.post("/manage").status_code, 403)
        data = dict(
            self.cfg,
            csrf=token(http),
            channels="b,c",
            mapping="{}",
            series="off",
            movie="off",
        )
        self.assertEqual(
            http.post("/manage", data=dict(data, grace=-5)).status_code, 400
        )
        self.assertEqual(http.post("/manage", data=data).status_code, 303)
        self.assertEqual(m.settings(self.db)["channels"], ["b", "c"])

    def test_unlimited_daily_still_enforces_storage(self):
        http = signed_in()
        data = dict(
            self.cfg,
            csrf=token(http),
            channels="a",
            mapping="{}",
            series="off",
            movie="off",
            daily=0,
        )
        self.assertEqual(http.post("/manage", data=data).status_code, 303)
        cfg = m.settings(self.db)
        self.assertEqual(cfg["daily"], 0)
        self.assertIn(b"no daily limit", http.get("/settings").data)
        self.db.executemany(
            "INSERT INTO jobs(created,size) VALUES(?,0)", [(self.now,)] * 501
        )
        self.assertFalse(m.at_limit(self.db, cfg, self.now))
        self.assertTrue(m.at_limit(self.db, dict(cfg, daily=500), self.now))
        self.db.execute(
            "INSERT INTO jobs(created,size) VALUES(?,?)",
            (self.now, cfg["budget"] * 10**9),
        )
        self.assertTrue(m.at_limit(self.db, cfg, self.now))

    def test_wait_for_target_episode_when_sonarr_returns_partial_list(self):
        ep = dict(seasonNumber=1, episodeNumber=5, monitored=False)
        with (
            patch.object(
                providers, "api", side_effect=[[dict(ep, episodeNumber=2)], [ep]]
            ),
            patch.object(time, "sleep"),
        ):
            self.assertEqual(
                providers.episode({"id": 1}, dict(season=1, episode=5), wait=True), ep
            )

    def test_timing_setting_round_trip(self):
        http = signed_in()
        data = dict(
            self.cfg,
            csrf=token(http),
            channels="a",
            mapping="{}",
            series="off",
            movie="off",
            timing="daily",
            resync_time="02:15",
            resync_zone="America/Denver",
        )
        for changes in (
            dict(timing="unknown"),
            dict(resync_time="26:00"),
            dict(resync_zone="bad/zone"),
            dict(resync_zone="localtime"),
            dict(resync_zone="Factory"),
            dict(resync_zone="posixrules"),
        ):
            self.assertEqual(
                http.post("/manage", data=dict(data, **changes)).status_code, 400
            )
        self.assertEqual(http.post("/manage", data=data).status_code, 303)
        page = http.get("/settings").data
        self.assertIn(b'value="daily" selected', page)
        self.assertIn(b'value="02:15"', page)
        self.assertIn(b"selected>America/Denver", page)

    def test_legacy_server_time_requires_a_named_zone_for_daily_resync(self):
        http = signed_in()
        cfg = dict(self.cfg, timing="daily", resync_zone="localtime")
        m.save(self.db, "config", cfg)
        page = http.get("/settings").data
        self.assertNotIn(b">localtime</option>", page)
        self.assertNotIn(b">Factory</option>", page)
        self.assertIn(b"Choose a time zone", page)
        self.assertIn(b">America/Denver</option>", page)
        # Editing an unrelated setting must preserve the existing schedule.
        self.assertEqual(
            m.section_settings(cfg, dict(channels="b"), "channels")["resync_zone"],
            "localtime",
        )
        form = dict(
            csrf=token(http), section="playback", timing="daily", resync_time="00:00"
        )
        # The schedule cannot be saved until Account has a named zone.
        self.assertEqual(http.post("/manage", data=form).status_code, 400)
        account = dict(csrf=token(http), section="zone")
        for zone in ("localtime", ""):
            self.assertEqual(
                http.post("/manage", data=dict(account, resync_zone=zone)).status_code,
                400,
            )
        self.assertEqual(
            http.post(
                "/manage", data=dict(account, resync_zone="America/Denver")
            ).status_code,
            303,
        )
        self.assertEqual(m.settings(self.db)["resync_zone"], "America/Denver")
        self.assertEqual(http.post("/manage", data=form).status_code, 303)

    def test_action_feedback(self):
        http = signed_in()
        response = http.post("/manage", data={"csrf": token(http), "refresh": ""})
        self.assertEqual(response.location, "./requests#history")
        self.assertIn(b"Guide and import refresh queued.", http.get("/requests").data)
        self.assertNotIn(
            b"Guide and import refresh queued.", http.get("/requests").data
        )
        self.assertEqual(
            http.post("/manage", data={"csrf": token(http), "pin": "42"}).status_code,
            409,
        )
        self.db.execute(
            "INSERT INTO jobs(id,provider,state,last_end) VALUES(42,'sonarr','Managed',1)"
        )
        self.db.commit()
        for message in (b"Pinned. Replay will keep this file.", b"Pin released."):
            response = http.post(
                "/manage",
                data={"csrf": token(http), "pin": "42"},
            )
            self.assertEqual(response.location, "./requests#history")
            self.assertIn(message, http.get("/requests").data)

    def test_seerr(self):
        j = m.plan([self.slot], dict(self.cfg, series="seerr"))[0]
        with patch.object(
            providers,
            "api",
            side_effect=[
                {"id": 4, "name": "Example", "seasons": [{"seasonNumber": 1}]},
                {"id": 12},
            ],
        ) as api:
            self.assertEqual(providers.submit(j, self.db), 12)
            self.assertEqual(
                api.call_args.args[-1], dict(mediaType="tv", mediaId=4, seasons=[1])
            )

    def test_direct_commands(self):
        for p, cmd in [("sonarr", "EpisodeSearch"), ("radarr", "MoviesSearch")]:
            with (
                patch.object(
                    providers, "parent", return_value=dict(id=3, hasFile=False)
                ),
                patch.object(
                    providers,
                    "api",
                    side_effect=lambda *a, **k: (
                        [] if a[2] == "/queue/details" else {"id": 7}
                    ),
                ) as api,
                patch.object(
                    providers, "episode", return_value=dict(id=9, hasFile=False)
                ),
            ):
                self.assertEqual(providers.submit({"provider": p}, self.db), 7)
                self.assertEqual(api.call_args.args[-1]["name"], cmd)

    def test_existing_title(self):
        with (
            patch.dict(connections.current, {"SONARR_DEDICATED": "true"}),
            patch.object(providers, "api", return_value=[{"id": 1}]) as api,
        ):
            with self.assertRaises(providers.Hold):
                providers.parent(dict(provider="sonarr", external=3), self.db, True)
            self.assertEqual(api.call_count, 1)

    def test_shared_file(self):
        with patch.object(
            providers,
            "api",
            return_value=[
                dict(episodeNumber=n, seasonNumber=1, episodeFileId=9, monitored=False)
                for n in [5, 6]
            ],
        ):
            with self.assertRaises(providers.Hold):
                providers.episode({"id": 1}, self.slot)

    def test_no_replay_on_failure(self):
        with patch.object(providers, "submit", side_effect=TimeoutError) as send:
            for i in range(2):
                m.run(self.db, self.result, self.cfg, self.now)
            self.assertEqual(send.call_count, 1)
            self.assertEqual(
                self.db.execute("SELECT state FROM jobs").fetchone()[0], "Review"
            )

    def test_no_writes_by_default(self):
        with (
            patch.dict(connections.current, {"AUTO_REQUEST": "false"}),
            patch.object(providers, "submit") as send,
        ):
            m.run(self.db, self.result, self.cfg, self.now)
            send.assert_not_called()
            self.assertEqual(len(m.load(self.db, "report", {})["proposals"]), 1)

    def test_cleanup_guards(self):
        with patch.object(providers, "submit", return_value=10):
            m.run(self.db, self.result, self.cfg, self.now)
        f = dict(
            file_id=5,
            path="/replay/TVShows/fixture.mkv",
            size=9,
            identity="hash",
            route="/episodefile/5",
        )
        with (
            patch.object(providers, "inspect_file", return_value=f),
            patch.object(providers, "api") as api,
        ):
            m.reconcile(self.db, [self.slot], self.cfg, self.now, True)
            self.assertEqual(self.slot["path"], f["path"])

            def advance(hours, healthy=True):
                m.reconcile(self.db, [], self.cfg, self.now + hours * 3600, healthy)

            advance(1)
            advance(3)
            self.assertEqual(
                self.db.execute("SELECT reason FROM jobs").fetchone()[0], "Would remove"
            )
            connections.current["AUTO_CLEANUP"] = "true"
            advance(5, False)
            advance(7)
            m.update_job(self.db, 1, pinned=1)
            advance(9)
            m.update_job(self.db, 1, pinned=0)
            advance(11)
            api.assert_not_called()
            advance(13)
            api.assert_called_once_with("sonarr", "DELETE", "/episodefile/5")
            self.assertEqual(
                self.db.execute("SELECT state FROM jobs").fetchone()[0], "Removed"
            )

    def test_partial_feed(self):
        self.assertTrue(m.complete(self.result, self.cfg, self.now))
        self.slot["start"] += 300
        self.assertFalse(m.complete(self.result, self.cfg, self.now))

    def test_import_requires_matching_download(self):
        grab = dict(
            eventType="grabbed",
            downloadId="x",
            date="2026-12-01T00:00:00Z",
            episodeId=1,
        )
        imported = dict(
            grab, eventType="downloadFolderImported", data={"importedPath": "file"}
        )
        providers.verify_import([grab, imported], 1, "file", 1)
        for bad in [
            [imported],
            [grab, dict(imported, downloadId="y")],
            [grab, dict(imported, episodeId=2)],
        ]:
            with self.assertRaises(providers.Hold):
                providers.verify_import(bad, 1, "file", 1)

    def test_changed_file_protected(self):
        with patch.object(providers, "submit", return_value=10):
            m.run(self.db, self.result, self.cfg, self.now)
        f = dict(
            file_id=5,
            path="/replay/TVShows/fixture.mkv",
            size=9,
            identity="first",
            route="/episodefile/5",
        )
        with (
            patch.object(
                providers, "inspect_file", side_effect=[f, dict(f, identity="second")]
            ),
            patch.object(providers, "api") as api,
        ):
            m.reconcile(self.db, [self.slot], self.cfg, self.now, True)
            m.reconcile(self.db, [], self.cfg, self.now + 10000, True)
            api.assert_not_called()
            self.assertEqual(
                self.db.execute("SELECT state FROM jobs").fetchone()[0], "Review"
            )

    def test_one_time_sonarr(self):
        http = signed_in()
        result = {"a": {"slots": [self.slot, dict(self.slot, episode=6)]}}
        cfg = dict(self.cfg, mapping={})
        m.save(self.db, "config", cfg)
        with (
            patch.dict(connections.current, {"AUTO_REQUEST": "false"}),
            patch.object(providers, "submit", return_value=37) as submit,
            patch.object(
                providers, "api", return_value=[{"tvdbId": 3, "title": "Example"}]
            ),
        ):
            m.run(self.db, result, cfg, self.now)
            key = m.plan([self.slot], cfg)[0]["key"]
            data = dict(once=key, tvdb=3, csrf=token(http))
            self.assertEqual(
                http.post("/manage", data=dict(data, csrf="")).status_code, 403
            )
            self.assertEqual(
                http.post("/manage", data=dict(data, tvdb=4)).status_code, 409
            )
            self.assertEqual(http.post("/manage", data=data).status_code, 303)
            self.assertEqual(http.post("/manage", data=data).status_code, 409)
            self.assertEqual(m.settings(self.db), cfg)
            submit.assert_called_once()
            self.assertEqual(submit.call_args.args[0]["episode"], 5)

    def test_poll_updates_slot_without_submitting_again(self):
        with patch.object(providers, "submit", return_value=37) as send:
            m.run(self.db, self.result, self.cfg, self.now)
            f = dict(file_id=1, path="/test/file", size=4, identity="expected")
            with (
                patch.object(providers, "inspect_file", return_value=f),
                patch.object(providers, "api") as api,
            ):
                m.poll_imports(self.db, self.result, self.now + 60)
                m.poll_imports(self.db, self.result, self.now + 120)
                self.assertEqual(self.slot["path"], "/test/file")
                self.assertFalse(m.load(self.db, "report", {})["proposals"])
                send.assert_called_once()
                api.assert_not_called()

    def test_movie_request_matches_year_and_id(self):
        slot = dict(self.slot, kind="movie", year=2001, season=0, episode=0)
        with (
            patch.dict(connections.current, {"AUTO_REQUEST": "false"}),
            patch.object(providers, "submit", return_value=91) as send,
            patch.object(providers, "api") as lookup,
        ):
            m.run(self.db, {"a": {"slots": [slot]}}, self.cfg, self.now)
            key = m.plan([slot], self.cfg)[0]["key"]
            http = signed_in()
            data = dict(once=key, provider_id=3, csrf=token(http))
            lookup.return_value = [dict(tmdbId=3, title="Example", year=2002)]
            self.assertEqual(http.post("/manage", data=data).status_code, 409)
            send.assert_not_called()
            lookup.return_value[0]["year"] = 2001
            self.assertEqual(http.post("/manage", data=data).status_code, 303)
            self.assertEqual(send.call_args.args[0]["provider"], "radarr")

    def test_guide_groups_both_bonus_sources_without_counting_exact_matches(self):
        http = signed_in()
        slots = [
            dict(
                self.slot,
                start=self.now + i * 1800,
                end=self.now + (i + 1) * 1800,
                title=title,
                path=f"/media/{i}.mkv",
                status="Bonus",
                bonus=True,
                fill=bool(i),
            )
            for i, title in enumerate(["Example", "Similar"])
        ]
        channel = {"name": "Channel", "slots": slots}
        with (
            patch.object(app, "snapshot", {"a": channel}),
            patch.object(app, "updated", self.now),
        ):
            page = http.get("/").data
            self.assertEqual(page.count(b'data-state="bonus"'), 2)
            self.assertEqual(page.count("Bonus · S1:E5".encode()), 2)
            self.assertNotIn(b"Fill-in", page)
            self.assertIn(b"0%</b> exact coverage", page)
            self.assertIn(b"100%</b> playable", page)
            self.assertEqual(
                http.get("/coverage.json").json["channels"][0]["matched"], 0
            )
            self.assertEqual(
                http.get("/guide.xml").data.count(b"<desc>Bonus</desc>"), 2
            )

    def test_channel_policy_and_guide(self):
        http = signed_in()
        data = dict(alternate="a", mode="channel")
        self.assertEqual(http.post("/manage", data=data).status_code, 403)
        self.assertEqual(
            http.post("/manage", data=dict(data, csrf=token(http))).status_code, 303
        )
        self.assertEqual(m.load(self.db, "alternates", {}), {"a": "channel"})
        self.result["a"]["name"] = "Example network"
        with patch.object(app, "snapshot", self.result):
            self.assertIn("Missing · S1:E5".encode(), http.get("/").data)
        self.slot["alternate"] = dict(
            title="Replacement", path="/private/test.mkv", season=2, episode=4
        )
        with patch.object(app, "snapshot", self.result):
            page = http.get("/").data
            self.assertIn(b'data-title="Example"', page)
            self.assertIn(b'data-alt="Replacement S2 E4"', page)
            self.assertIn(b'data-why="Channel rerun"', page)
            self.assertIn(b'<span class="programme">Replacement</span>', page)
            self.assertIn("S2:E4 · Substitute".encode(), page)
            self.assertNotIn(b"/private/test.mkv", page)
            self.assertIn(b"<title>Replacement</title>", http.get("/guide.xml").data)
            self.assertEqual(http.get("/preview/a/1.mp4").status_code, 404)
