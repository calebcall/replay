"""Integration tests for durable publication, restart and incremental scheduling."""

import os
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import requests

import app
import blocks
import connections
import feed
import manager
import playout
import providers
from test_broadcast import slot


class PlayoutTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(connections.snapshot)
        self.enterContext(patch.object(manager, "DATA", self.root))
        self.enterContext(
            patch.multiple(
                app,
                DATA=self.root,
                snapshot={},
                catalog={},
                notice="",
                problem="",
                updated=0,
                active_hours=48,
            )
        )
        self.enterContext(patch.object(app.controls, "wake"))
        self.enterContext(patch.object(app.controls, "force"))
        app.controls.force.is_set.return_value = False
        self.enterContext(
            patch.object(
                connections,
                "current",
                dict(XMLTV="https://source.test/private", MATCH_MODE="silo"),
            )
        )
        connections.snapshot()
        self.source = connections.get("XMLTV")
        self.now = int(time.time())
        self.cfg = dict(manager.DEFAULT, channels=["a", "b"], hours=1, timing="fixed")
        self.db = self.enterContext(closing(manager.connect()))
        manager.save(self.db, "config", self.cfg)
        manager.save(self.db, "refresh_seconds", 21600)
        manager.save(self.db, "alternates", {"a": "off", "b": "off", "c": "off"})
        self.ensure = self.enterContext(
            patch.object(feed, "ensure", return_value=self.now - 1800)
        )
        self.enterContext(patch.object(feed, "fetched", return_value=self.now - 1800))
        self.enterContext(
            patch.object(
                feed, "catalog", return_value={"a": "ABC", "b": "NBC", "c": "CBS"}
            )
        )
        self.titles = dict(a="Alpha", b="Beta", c="Gamma")

        def listings(source, now, keys, hours):
            return {
                k: dict(
                    name=k,
                    slots=[
                        slot(self.now - 10, title=self.titles[k]),
                        slot(
                            self.now + 1790,
                            title=self.titles[k],
                            episode=2,
                            end=self.now + 5400,
                        ),
                    ],
                )
                for k in sorted(keys)
            }, feed.catalog(source)

        self.load = self.enterContext(patch.object(feed, "load", side_effect=listings))
        self.resolve = self.enterContext(patch.object(app.Silo, "resolve"))
        self.sync = self.enterContext(patch.object(app.guide_sync, "enqueue"))
        self.build = self.enterContext(
            patch.object(blocks, "schedule", wraps=blocks.schedule)
        )
        self.enterContext(patch.object(app.title_lookup, "scan"))
        self.enterContext(patch.object(app.broadcast, "runtime", return_value=900))
        self.enterContext(patch.object(app.broadcast, "measure"))
        self.client = app.app.test_client()

    def refresh(self):
        app.refresh_once(self.source, 21600)

    def test_silo_restart_retries_only_interrupted_lookup(self):
        self.resolve.side_effect = [
            None,
            requests.ConnectionError(),
            requests.Timeout(),
            requests.ConnectionError(),
            None,
            None,
            None,
        ]
        with patch.object(app.time, "sleep") as sleep:
            self.refresh()
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [5, 10, 15])
        self.assertEqual(
            [c.args[0]["episode"] for c in self.resolve.call_args_list],
            [1, 2, 2, 2, 2, 1, 2],
        )
        self.ensure.assert_called_once()
        self.build.assert_called_once()
        self.assertFalse(app.problem)

    def test_outage_does_not_take_down_guide_or_wait_six_hours(self):
        self.refresh()
        previous = self.client.get("/guide.xml").data
        self.ensure.return_value = self.now
        self.titles["b"] = "New title"
        self.resolve.side_effect = requests.ConnectionError("private details")
        with (
            patch.object(app.time, "sleep"),
            patch.object(
                app, "wait_for_refresh", side_effect=[None, KeyboardInterrupt]
            ) as wait,
            self.assertLogs(level="ERROR") as logs,
            self.assertRaises(KeyboardInterrupt),
        ):
            app.refresh(delay=0)
        self.assertEqual([c.args[0] for c in wait.call_args_list], [60, 120])
        self.assertIn("Silo", app.problem)
        self.assertNotIn("private details", str(logs.output))
        self.assertEqual(self.client.get("/guide.xml").data, previous)
        self.assertFalse(manager.load(self.db, "report", {})["scan_valid"])
        self.resolve.side_effect = lambda s: s.update(path="video.mkv", status="Ready")
        self.refresh()
        self.assertFalse(app.problem)
        self.assertTrue(manager.load(self.db, "report", {})["scan_valid"])
        self.assertIn(b"New title", self.client.get("/guide.xml").data)

    def test_denied_silo_key_is_not_retried(self):
        response = requests.Response()
        response.status_code = 403
        self.resolve.side_effect = requests.HTTPError(response=response)
        with (
            patch.object(app.time, "sleep") as sleep,
            self.assertRaises(requests.HTTPError),
        ):
            self.refresh()
        sleep.assert_not_called()
        self.resolve.assert_called_once()

    def test_restore_uses_original_deadline_without_a_build_or_sync(self):
        self.refresh()
        before = self.client.get("/guide.xml").data
        stamp = app.updated
        self.assertIsInstance(app.snapshot, playout.Published)
        app.snapshot, app.updated, app.catalog = {}, 0, {}
        self.ensure.reset_mock()
        self.load.reset_mock()
        self.resolve.reset_mock()
        self.build.reset_mock()
        self.sync.reset_mock()
        with (
            patch.object(
                app, "wait_for_refresh", side_effect=KeyboardInterrupt
            ) as wait,
            self.assertRaises(KeyboardInterrupt),
        ):
            app.refresh()
        self.assertAlmostEqual(wait.call_args.args[0], 19800, delta=5)
        self.assertEqual(app.updated, stamp)
        self.assertEqual(self.client.get("/guide.xml").data, before)
        self.assertIn("c", app.catalog)
        for mock in (self.ensure, self.load, self.resolve, self.build, self.sync):
            mock.assert_not_called()
        self.assertNotIn("private", str(manager.load(self.db, "playout", {})))

    def test_restart_retries_only_mount_failure_even_without_new_xmltv(self):
        def resolve(s):
            if s["title"] == "Alpha" and s["episode"] == 1:
                s.update(status="Check mount", path=None)

        self.resolve.side_effect = resolve
        self.refresh()
        self.assertEqual(app.restore(), 0)
        self.assertTrue(app.snapshot)
        self.build.reset_mock()
        self.resolve.reset_mock()
        self.refresh()
        self.resolve.assert_called_once()
        self.build.assert_not_called()
        self.assertEqual(app.restore(), 0)
        self.resolve.reset_mock()
        self.resolve.side_effect = lambda s: s.update(
            path="/media/movie.mkv", status="Ready"
        )
        self.refresh()
        self.resolve.assert_called_once()
        self.assertEqual(set(self.build.call_args.args[0]), {"a"})
        self.assertEqual(app.snapshot["a"]["slots"][0]["status"], "Ready")
        self.assertGreater(app.restore(), 0)
        self.resolve.reset_mock()
        self.refresh()
        self.resolve.assert_not_called()

    def test_mount_policy_change_invalidates_matching_cache(self):
        self.refresh()
        for changes in (
            dict(SILO_MEDIA_ROOT="/mnt/library"),
            dict(ALLOW_SYMLINKS="true"),
            dict(SYMLINK_ROOTS="/mnt/fuse"),
            dict(ALLOW_SYMLINKS="false"),
        ):
            self.enterContext(patch.dict(os.environ, changes))
            self.assertEqual(app.restore(), 0)
            self.resolve.reset_mock()
            self.refresh()
            self.assertEqual(self.resolve.call_count, 4)
            self.assertGreater(app.restore(), 0)

    def test_channel_edits_and_changed_listings_are_selective(self):
        self.refresh()
        self.cfg["channels"].append("c")
        manager.save(self.db, "config", self.cfg)
        self.resolve.reset_mock()
        self.refresh()
        self.assertEqual(set(self.build.call_args.args[0]), {"c"})
        self.assertEqual(self.resolve.call_count, 2)
        self.assertEqual(len(app.snapshot), 3)
        self.build.reset_mock()
        self.resolve.reset_mock()
        self.cfg["channels"].remove("b")
        manager.save(self.db, "config", self.cfg)
        self.refresh()
        self.build.assert_not_called()
        self.resolve.assert_not_called()
        self.assertNotIn("b", app.snapshot)
        self.assertFalse(
            self.db.execute("SELECT 1 FROM playout_slots WHERE channel='b'").fetchone()
        )
        self.titles["c"] = "Updated"
        self.ensure.return_value = self.now
        self.refresh()
        self.assertEqual(set(self.build.call_args.args[0]), {"c"})
        self.assertEqual(self.resolve.call_count, 2)
        self.build.reset_mock()
        self.sync.reset_mock()
        self.refresh()
        self.build.assert_not_called()
        self.sync.assert_not_called()

    def test_interrupted_import_resumes_work_before_the_next_deadline(self):
        self.refresh()
        manager.save(self.db, "unpublished_import", True)
        self.assertEqual(app.restore(), 0)
        self.assertTrue(app.snapshot)
        self.refresh()
        self.assertGreater(app.restore(), 0)

    def test_per_channel_playback_and_request_settings(self):
        self.refresh()
        self.build.reset_mock()
        self.resolve.reset_mock()
        self.cfg["request_channels"] = ["b"]
        manager.save(self.db, "config", self.cfg)
        self.refresh()
        self.build.assert_not_called()
        manager.save(self.db, "alternates", {"a": "series", "b": "off"})
        self.refresh()
        self.assertEqual(set(self.build.call_args.args[0]), {"a"})
        self.resolve.assert_not_called()

    def test_schedule_changes_and_mismatched_sources(self):
        self.refresh()
        self.cfg["timing"] = "bonus"
        manager.save(self.db, "config", self.cfg)
        self.assertEqual(app.restore(), 0)
        self.assertTrue(app.snapshot)
        self.refresh()
        self.assertEqual(set(self.build.call_args.args[0]), {"a", "b"})
        app.snapshot = {}
        connections.current["XMLTV"] = "https://other.test"
        self.assertEqual(app.restore(), 0)
        self.assertFalse(app.snapshot)

    def test_published_programs_index_and_expiration(self):
        self.refresh()
        self.assertEqual(len(app.snapshot.playing("a", self.now)["slots"]), 2)
        self.assertEqual(len(app.snapshot.playing("a", self.now + 1790)["slots"]), 1)
        self.assertEqual(app.snapshot.playing("a", self.now + 5400)["slots"], [])
        self.assertIsNone(app.snapshot.playing("missing", self.now))
        with self.db:
            playout.purge(self.db, self.now + 1790 + playout.HISTORY)
        self.assertEqual(len(app.snapshot["a"]["slots"]), 1)
        self.assertFalse(
            playout.valid(self.db, playout.state(self.db, self.source), self.now + 5401)
        )

    def test_publish_failure_rolls_back_including_removals(self):
        self.refresh()
        before = self.client.get("/guide.xml").data
        self.db.execute("""CREATE TRIGGER broken BEFORE INSERT ON playout_slots
            BEGIN SELECT RAISE(ABORT,'disk write failed'); END""")
        self.titles["a"] = "New"
        self.ensure.return_value = self.now
        self.cfg["channels"] = ["a"]
        manager.save(self.db, "config", self.cfg)
        with self.assertRaises(sqlite3.Error):
            self.refresh()
        self.assertEqual(self.client.get("/guide.xml").data, before)
        self.assertIn("b", playout.inputs(self.db))

    def test_poll_persists_import_only_for_affected_channel(self):
        self.refresh()
        self.build.reset_mock()
        job = dict(
            manager.plan([slot(self.now, title="Alpha", episode=2)], self.cfg)[0],
            provider="sonarr",
            episode=2,
            state="Pending",
            created=self.now,
            external=18,
        )
        keys = "key,label,title,provider,kind,season,episode,state,created,external,last_end"
        self.db.execute(
            f"INSERT INTO jobs({keys}) VALUES({','.join(':' + k for k in keys.split(','))})",
            job,
        )
        self.db.commit()
        with (
            patch.object(providers, "inspect_file", return_value=None),
            patch.object(playout, "inputs") as loads,
        ):
            app.poll_imports(self.now)
            loads.assert_not_called()
        imported = dict(file_id=1, path="/media/test.mkv", size=10, identity="new")
        with patch.object(providers, "inspect_file", return_value=imported):
            app.poll_imports(self.now)
        self.assertEqual(set(self.build.call_args.args[0]), {"a"})
        self.assertGreater(app.restore(), 0)
        self.assertIn(
            "Alpha", [s["title"] for s in app.snapshot["a"]["slots"] if s["path"]]
        )
        with patch.object(playout, "inputs") as loads:
            app.poll_imports(self.now + 60)
            loads.assert_not_called()
