import tempfile
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from werkzeug.datastructures import MultiDict

import connections
import history
import manager
import providers
from test_broadcast import slot


class SeasonRequests(TestCase):
    def setUp(self):
        self.addCleanup(connections.snapshot)
        self.enterContext(
            patch.object(
                connections,
                "current",
                dict(
                    SONARR_URL="http://sonarr",
                    SONARR_KEY="test",
                    SONARR_SHARED="true",
                    AUTO_REQUEST="true",
                    AUTO_CLEANUP="false",
                ),
            )
        )
        connections.snapshot()
        local = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(manager, "DATA", local))
        self.db = manager.connect()
        self.addCleanup(self.db.close)
        self.enterContext(
            patch.object(providers, "roots", return_value=(Path("/remote"), local))
        )
        self.enterContext(patch.object(providers, "check_provider", return_value="OK"))
        self.enterContext(patch.object(providers, "_request", side_effect=self.respond))
        self.cfg = dict(
            manager.DEFAULT,
            series="sonarr",
            sonarr_scope="season",
            request_tag="replay",
            channels=["a"],
            hours=1,
            mapping={"series:Example": {"tvdb": 7}},
        )
        self.now = int(time.time())
        self.slots = [
            slot(self.now + 1800 * i, title="Example", episode=n)
            for i, n in enumerate([1, 3])
        ]
        self.episodes = [
            dict(
                id=n + 10,
                seasonNumber=2,
                episodeNumber=n,
                seriesId=3,
                monitored=False,
                hasFile=False,
            )
            for n in (3, 2, 1)
        ]
        self.calls = Counter()
        self.tags = []
        self.commands = []
        self.queue = []
        self.parent = None

    def respond(self, provider, method, route, body=None, **query):
        self.calls[method, route] += 1
        if route == "/history/series":
            return []
        if route == "/series/lookup":
            return [dict(title="Example", tvdbId=7, seasons=[dict(seasonNumber=2)])]
        if route == "/series" and method == "GET":
            return [self.parent] if self.parent else []
        if route == "/series" and method == "POST":
            self.parent = dict(body, id=3, path="/remote/Example")
            return self.parent
        if route == "/series/3":
            return self.parent
        if route == "/tag":
            if method == "GET":
                return self.tags
            tag = dict(body, id=8)
            self.tags.append(tag)
            return tag
        if route == "/episode":
            return self.episodes
        if route == "/queue/details":
            return self.queue
        if route == "/command" and method == "POST":
            self.commands.append(body)
            return dict(id=99)
        if route == "/command/99":
            date = datetime.fromtimestamp(self.now + 5, UTC).isoformat()
            return dict(
                id=99,
                status="completed",
                name="EpisodeSearch",
                body=self.commands[0],
                started=date,
                ended=date,
            )
        raise AssertionError((method, route))

    def scan(self):
        manager.save(self.db, "config", self.cfg)
        manager.run(self.db, {"a": dict(slots=self.slots)}, self.cfg, self.now)
        return manager.load(self.db, "report", {})

    def test_one_request_tracks_each_episode_and_verifies_the_command(self):
        report = self.scan()
        self.assertEqual(report["request_results"], {"submitted": 1})
        self.assertEqual(self.tags, [dict(id=8, label="replay")])
        self.assertEqual(self.parent["tags"], [8])
        self.assertFalse(self.parent["monitored"])
        self.assertEqual(
            self.commands, [dict(name="EpisodeSearch", episodeIds=[11, 12, 13])]
        )
        jobs = [
            dict(row) for row in self.db.execute(manager.HISTORY + " ORDER BY j.id")
        ]
        self.assertEqual([j["episode"] for j in jobs], [1, 2, 3])
        self.assertTrue(
            all(j["season_request"] and j["state"] == "Pending" for j in jobs)
        )
        stats = history.page(self.db, report, MultiDict(), self.now, self.cfg)["stats"]
        self.assertEqual(
            (stats["today"], stats["lifetime"], stats["pending"]), (1, 1, 3)
        )
        self.assertTrue(manager.at_limit(self.db, dict(self.cfg, daily=1), self.now))
        self.assertFalse(manager.at_limit(self.db, dict(self.cfg, daily=2), self.now))
        manager.automatic(self.db, self.cfg, self.now, report["proposals"])
        self.assertEqual(len(self.commands), 1)
        manager.record_channels(self.db, {"a": self.slots})
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM job_channels").fetchone()[0], 3
        )
        self.commands[0]["episodeIds"] = [11, 12]
        providers.remember_search(jobs[1], self.db, 12)
        self.assertEqual(
            self.db.execute("SELECT count(ended) FROM searches").fetchone()[0], 0
        )
        self.commands[0]["episodeIds"].append(13)
        providers.remember_search(jobs[1], self.db, 12)
        self.assertEqual(
            [r[0] for r in self.db.execute("SELECT target FROM searches ORDER BY job")],
            [11, 12, 13],
        )

    def test_poll_reads_the_season_once_then_discards_the_snapshot(self):
        self.scan()
        self.calls.clear()
        for n in (1, 2):
            manager.reconcile(
                self.db, [], self.cfg, self.now + 60 * n, False, pending_only=True
            )
            for route in ("/series/3", "/episode", "/history/series", "/queue/details"):
                self.assertEqual(self.calls["GET", route], n, route)
        providers.api("sonarr", "GET", "/episode", seriesId=3)
        self.assertEqual(self.calls["GET", "/episode"], 3)

    def test_manual_season_reuses_tag_and_rejects_stale_scope(self):
        connections.current["AUTO_REQUEST"] = "false"
        self.tags.append(dict(label="Replay", id=19))
        key = self.scan()["proposals"][0]["key"]
        self.assertFalse(self.commands)
        manager.save(self.db, "config", dict(self.cfg, sonarr_scope="episode"))
        with self.assertRaises(providers.Hold):
            manager.request_once(self.db, key, 7)
        manager.save(self.db, "config", self.cfg)
        manager.request_once(self.db, key, 7)
        self.assertEqual(self.parent["tags"], [19])
        self.assertEqual(len(self.tags), 1)
        self.assertEqual(self.commands[0]["episodeIds"], [11, 12, 13])

    def test_episode_default_and_no_retagging(self):
        self.cfg.update(sonarr_scope="episode", request_tag="")
        self.slots = self.slots[:1]
        self.scan()
        self.assertNotIn("tags", self.parent)
        self.cfg["request_tag"] = "new"
        manager.save(self.db, "config", self.cfg)
        manager.automatic(
            self.db,
            self.cfg,
            self.now,
            manager.plan([dict(self.slots[0], episode=3)], self.cfg),
        )
        self.assertEqual([c["episodeIds"] for c in self.commands], [[11], [13]])
        self.assertFalse(self.tags)

    def test_season_protects_existing_files_monitoring_queue_and_partial_metadata(self):
        with patch.object(providers.time, "sleep"):
            for change in [
                dict(hasFile=True),
                dict(monitored=True),
                dict(episodeNumber=2),
                dict(seriesId=4),
                {},
            ]:
                with self.subTest(change=change):
                    saved = self.episodes[0]
                    self.episodes[0] = dict(saved, **change)
                    self.queue = [] if change else [dict(episodeId=12)]
                    with self.assertRaises(providers.Hold):
                        providers.submit_season(
                            dict(id=3),
                            dict(season=2, episode=1, season_episodes=[1, 3]),
                        )
                    self.episodes[0] = saved
        self.assertFalse(self.commands)

    def test_preview_and_mount_diagnostics(self):
        self.cfg.update(request_channels=[])
        self.assertEqual(self.scan()["automatic_candidates"], 0)
        self.cfg.update(request_channels=["a"])
        for s in self.slots:
            s["status"] = "Check mount"
        self.assertEqual(self.scan()["mount_errors"], 2)
        self.assertFalse(self.commands)

    def test_unlimited_storage_does_not_disable_daily_limit(self):
        self.scan()
        self.db.execute("UPDATE jobs SET size=1000000000000")
        self.assertTrue(manager.at_limit(self.db, self.cfg, self.now))
        self.assertFalse(manager.at_limit(self.db, dict(self.cfg, budget=0), self.now))
        self.assertTrue(
            manager.at_limit(self.db, dict(self.cfg, budget=0, daily=1), self.now)
        )
