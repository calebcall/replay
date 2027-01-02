"""Exercise the real journal, file checks and simulated Arr responses without live deletes."""

import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import connections
import library
import manager
import providers


class SharedCleanup(TestCase):
    def setUp(self):
        self.addCleanup(connections.snapshot)
        self.enterContext(
            patch.object(
                connections,
                "current",
                {
                    "SONARR_SHARED": "true",
                    "RADARR_SHARED": "true",
                    "AUTO_CLEANUP": "false",
                    "SONARR_URL": "http://tv",
                    "RADARR_URL": "http://movies",
                },
            )
        )
        connections.snapshot()
        self.local = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(manager, "DATA", self.local))
        self.db = manager.connect()
        self.addCleanup(self.db.close)
        self.cfg = dict(
            manager.DEFAULT, series="sonarr", movie="radarr", channels=["a"], grace=1
        )
        manager.save(self.db, "config", self.cfg)
        self.now = int(time.time())
        self.deletes = []
        self.queue = []
        self.enterContext(
            patch.object(providers, "roots", return_value=(Path("/remote"), self.local))
        )
        self.enterContext(patch.object(providers, "_request", side_effect=self.respond))

    def respond(self, p, method, route, body=None, **query):
        if method == "DELETE":
            self.deletes.append((p, route))
            return {}
        return {
            "/tag": [dict(id=8, label="replay")],
            "/series/3": self.parent,
            "/movie/3": self.parent,
            "/episode": self.episodes,
            "/command/99": self.command,
            "/history/series": self.history,
            "/history/movie": self.history,
            "/episodefile/5": self.file,
            "/moviefile/5": self.file,
            "/queue/details": self.queue,
        }[route]

    def setup_job(self, p="sonarr", capture=True, native=False):
        tv = p == "sonarr"
        kind = "series" if tv else "movie"
        name = "Sample (2024)" if native else "replay-" + "a" * 32
        self.path = self.local / name / "test.mkv"
        self.path.parent.mkdir()
        self.path.write_bytes(b"clip")
        remote = "/remote/" + name
        self.parent = dict(
            id=3,
            tvdbId=7,
            tmdbId=7,
            path=remote,
            monitored=False,
            tags=[] if native else [8],
            movieFileId=5,
        )
        self.episodes = [
            dict(
                id=9, seasonNumber=1, episodeNumber=2, episodeFileId=5, monitored=False
            )
        ]
        self.file = dict(id=5, path=remote + "/test.mkv", size=4)
        self.db.execute(
            "INSERT INTO parents VALUES(?,?,?,?,?)",
            (p, 7, connections.get(p.upper() + "_URL"), 3, remote),
        )
        if native:
            self.db.execute("INSERT INTO parent_tags VALUES(?,?,?)", (p, 7, "[]"))
        self.db.commit()
        self.slot = dict(
            title="Sample",
            year=2024,
            kind=kind,
            season=int(tv),
            episode=2 if tv else 0,
            start=self.now,
            end=self.now + 900,
            path=None,
            status="No file match",
        )
        proposal = manager.plan([self.slot], self.cfg)[0]
        with patch.object(providers, "submit", return_value=99):
            manager.submit_proposals(
                self.db,
                self.cfg,
                self.now,
                [dict(proposal, external=7, once_only=True)],
            )

        def date(seconds):
            return datetime.fromtimestamp(self.now + seconds, UTC).isoformat()

        self.command = dict(
            id=99,
            status="completed",
            name="EpisodeSearch" if tv else "MoviesSearch",
            body={"episodeIds": [9], "movieIds": [3]},
            started=date(1),
            ended=date(6),
        )
        common = dict(episodeId=9, movieId=3, downloadId="abc")
        self.history = [
            dict(common, eventType="grabbed", date=date(4)),
            dict(
                common,
                eventType="downloadFolderImported",
                date=date(30),
                data=dict(importedPath=self.file["path"], fileId="5"),
            ),
        ]
        if not capture:
            self.command["body"]["episodeIds"] = [42]
        self.scan(60, slots=[self.slot])
        self.assertEqual(self.job()["state"], "Managed")

    def job(self):
        return self.db.execute("SELECT * FROM jobs").fetchone()

    def scan(self, t, slots=None, healthy=True, fetched=None):
        manager.reconcile(
            self.db,
            slots or [],
            self.cfg,
            self.now + t,
            healthy,
            fetched=None if fetched is None else self.now + fetched,
        )

    def missing_slot(self):
        return dict(
            self.slot,
            episode=3,
            path=None,
            status="No file match",
            start=self.now + 9000,
            end=self.now + 13000,
        )

    def test_zero_retention_keeps_files_until_explicit_cleanup(self):
        self.setup_job()
        self.cfg["grace"] = 0
        manager.save(self.db, "config", self.cfg)
        connections.current["AUTO_CLEANUP"] = "verified"
        self.scan(5000)
        self.scan(9000)
        self.assertEqual(self.job()["reason"], "Retention disabled")
        self.assertEqual(self.job()["candidate"], 0)
        self.assertFalse(self.deletes)
        manager.save(self.db, "report", dict(healthy=True, selection=["a"]))
        manager.queue_cleanup(self.db, [self.job()["id"]], self.now + 9001)
        self.scan(10000)
        self.scan(14000)
        self.assertEqual(self.deletes, [("sonarr", "/episodefile/5")])

    def test_unrelated_episode_in_queue_does_not_block_deletion(self):
        self.setup_job()
        connections.current["AUTO_CLEANUP"] = "verified"
        self.queue.append(dict(episodeId=10, trackedDownloadState="importBlocked"))
        self.scan(5000)
        self.scan(8600)
        self.assertEqual(self.deletes, [("sonarr", "/episodefile/5")])

    def test_reused_guide_cannot_confirm_deletion(self):
        self.setup_job()
        connections.current["AUTO_CLEANUP"] = "verified"
        self.scan(5000, fetched=4990)
        self.scan(9000, fetched=4990)
        self.assertFalse(self.deletes)
        self.assertEqual(self.job()["candidate"], self.now + 5000)
        self.scan(9100, fetched=9090)
        self.assertEqual(self.deletes, [("sonarr", "/episodefile/5")])

    def test_unknown_queue_target_protects_files(self):
        self.setup_job()
        connections.current["AUTO_CLEANUP"] = "verified"
        for item in (
            {},
            {"episodeId": 0},
            {"episodeId": 10, "isFullSeason": True},
            {"episodeId": 9},
        ):
            self.queue[:] = [item]
            self.scan(5000)
            self.scan(8600)
            self.assertFalse(self.job()["candidate"])
            self.assertFalse(self.deletes)

    def test_movie_queue_protects_movie(self):
        self.setup_job("radarr")
        connections.current["AUTO_CLEANUP"] = "verified"
        self.queue.append({"movieId": 3})
        self.scan(5000)
        self.scan(8600)
        self.assertFalse(self.deletes)

    def prepare_manual(self):
        self.setup_job()
        self.cfg["grace"] = 48
        manager.save(self.db, "config", self.cfg)
        manager.save(
            self.db, "report", dict(healthy=True, selection=self.cfg["channels"])
        )
        connections.current["AUTO_CLEANUP"] = "verified"
        self.scan(1800)

    def test_manual_cleanup_verification(self):
        self.prepare_manual()
        manager.queue_cleanup(self.db, [1], self.now + 1801)
        self.scan(1900)
        self.scan(5499)
        self.assertFalse(self.deletes)
        self.scan(5500)
        self.assertEqual(self.deletes, [("sonarr", "/episodefile/5")])
        self.assertEqual(self.job()["reason"], "Manual cleanup")

    def test_manual_cleanup_protections(self):
        self.prepare_manual()
        for ids in ([1, 99], []):
            with self.assertRaises(providers.Hold):
                manager.queue_cleanup(self.db, ids, self.now + 1801)
        self.assertFalse(self.db.execute("SELECT * FROM manual_cleanup").fetchall())
        with patch.dict(connections.current, AUTO_CLEANUP="false"):
            with self.assertRaises(providers.Hold):
                manager.queue_cleanup(self.db, [1], self.now + 1801)
        manager.queue_cleanup(self.db, [1], self.now + 1801)
        self.queue.append({"episodeId": 9})
        self.scan(2000)
        self.assertFalse(self.job()["candidate"])
        self.queue.clear()
        self.scan(2100, healthy=False)
        self.assertFalse(self.job()["candidate"])
        self.scan(2200, [dict(self.slot, end=self.now + 2500)])
        self.scan(6000)
        self.assertEqual(self.job()["reason"], "Grace period")
        self.assertFalse(self.deletes)

    def test_bonus_selected_before_cleanup_is_protected(self):
        self.setup_job()
        self.scan(5000)
        connections.current["AUTO_CLEANUP"] = "verified"
        manager.reconcile(
            self.db,
            [],
            self.cfg,
            self.now + 9000,
            True,
            select_alternates=lambda imports: [
                dict(path=imports[0]["path"], end=self.now + 14000, bonus=True)
            ],
        )
        self.assertEqual(self.job()["reason"], "Scheduled")
        self.assertEqual(self.job()["last_end"], self.now + 14000)
        self.assertFalse(self.deletes)

    def test_managed_substitute_protected_before_cleanup(self):
        self.setup_job()
        self.scan(5000)
        connections.current["AUTO_CLEANUP"] = "verified"
        slot = self.missing_slot()
        lineup = {"a": {"slots": [slot]}}
        self.cfg.update(hours=1)
        manager.save(self.db, "config", self.cfg)
        proposals = manager.run(
            self.db,
            lineup,
            self.cfg,
            self.now + 9000,
            defer_requests=True,
            select_alternates=lambda imports: library.schedule_alternates(
                lineup, SimpleNamespace(files={}), {"a": "series"}, managed=imports
            ),
        )
        self.assertEqual(library.playback(slot)["path"], str(self.path))
        self.assertEqual(library.playback(slot)["episode"], 2)
        self.assertIsNone(slot["path"])
        self.assertEqual([p["episode"] for p in proposals], [3])
        self.assertEqual(self.job()["reason"], "Scheduled")
        self.assertEqual(self.job()["last_end"], slot["end"])
        self.assertFalse(self.job()["candidate"])
        self.assertFalse(self.deletes)

    def test_managed_substitute_import_poll_and_exact_priority(self):
        self.setup_job()
        manager.update_job(self.db, 1, state="Pending", path=None)
        slot = self.missing_slot()
        exact = dict(slot, episode=2, alternate={"path": "old"})
        lineup = {"a": {"slots": [slot, exact]}}
        manager.poll_imports(
            self.db,
            lineup,
            self.now + 120,
            lambda imports: library.schedule_alternates(
                lineup, SimpleNamespace(files={}), {"a": "series"}, managed=imports
            ),
        )
        self.assertEqual(slot["alternate"]["path"], str(self.path))
        self.assertEqual(exact["path"], str(self.path))
        self.assertNotIn("alternate", exact)

    def test_managed_substitute_exclusions(self):
        self.setup_job()
        slot = self.missing_slot()
        job = dict(self.job())

        def select(imports, mode="series"):
            library.schedule_alternates(
                {"a": {"slots": [slot]}},
                SimpleNamespace(files={}),
                {"a": mode},
                managed=imports,
            )
            self.assertNotIn("alternate", slot)

        select([job], "off")
        select([job, dict(job, external=42)])
        select([dict(job, title="Another")])
        select([dict(job, identity="changed")])
        select([dict(job, path=str(self.path.with_suffix(".iso")))])
        self.cfg["mapping"] = {"series:Sample": {"tvdb": 123}}
        manager.reconcile(
            self.db, [slot], self.cfg, self.now + 500, True, select_alternates=select
        )
        self.path.unlink()
        select([job])

    def test_episode_pins_fallback_and_confirmation(self):
        self.setup_job()
        self.scan(1800)
        self.assertEqual(self.job()["reason"], "Grace period")
        self.scan(5000)
        self.scan(9000)
        self.assertEqual(self.job()["reason"], "Would remove")
        connections.current["AUTO_CLEANUP"] = "true"
        self.scan(13000)
        self.assertFalse(self.deletes)
        self.scan(
            14000,
            [
                dict(
                    self.slot,
                    title="Other",
                    path=None,
                    alternate=dict(path=str(self.path)),
                    end=self.now + 15000,
                )
            ],
        )
        self.assertEqual(self.job()["reason"], "Scheduled")
        connections.current["AUTO_CLEANUP"] = "verified"
        self.scan(18000)
        self.assertEqual(self.job()["reason"], "Grace period")
        self.scan(20000)
        self.scan(24000, healthy=False)
        self.scan(25000)
        manager.update_job(self.db, 1, pinned=1)
        self.scan(29000)
        self.assertEqual(self.job()["reason"], "Keep forever")
        manager.update_job(self.db, 1, pinned=0)
        self.scan(30000)
        self.scan(33599)
        self.assertFalse(self.deletes)
        self.scan(33600)
        self.assertEqual(self.deletes, [("sonarr", "/episodefile/5")])
        self.assertEqual(self.job()["state"], "Removed")
        self.assertTrue(self.db.execute(manager.HISTORY).fetchone()["removed_at"])

    def remove_channel(self, fast=True):
        self.cfg.update(channels=["a", "b"], grace=48)
        manager.save(self.db, "config", self.cfg)
        manager.save(
            self.db, "schedule", {"a": [dict(self.slot, end=self.now + 86400)], "b": []}
        )
        manager.update_job(self.db, 1, last_end=self.now + 86400)
        new = dict(self.cfg, channels=["b"])
        manager.save_channels(self.db, self.cfg, new, fast, self.now + 100)
        self.cfg = new

    def test_removal_only_rebases_deadline_by_default(self):
        self.setup_job()
        self.remove_channel(False)
        self.scan(150)
        self.assertEqual(self.job()["last_end"], self.now + 100)
        self.assertEqual(self.job()["reason"], "Grace period")
        self.assertFalse(self.deletes)

    def test_removal_bypasses_only_grace(self):
        self.setup_job()
        connections.current["AUTO_CLEANUP"] = "verified"
        self.remove_channel()
        self.scan(120)
        self.assertEqual(self.job()["reason"], "Would remove")
        self.scan(200, healthy=False)
        self.assertFalse(self.job()["candidate"])
        self.scan(300)
        self.scan(3899)
        self.assertFalse(self.deletes)
        self.scan(3900)
        self.assertEqual(self.deletes, [("sonarr", "/episodefile/5")])
        self.assertEqual(self.job()["reason"], "Channel removed")

    def test_removal_respects_dry_run_and_reuse(self):
        self.setup_job("radarr")
        self.remove_channel()
        self.scan(120)
        self.scan(3900)
        self.assertFalse(self.deletes)
        connections.current["AUTO_CLEANUP"] = "verified"
        self.scan(4000, [dict(self.slot, end=self.now + 5000)])
        self.scan(9000)
        self.assertEqual(self.job()["reason"], "Grace period")
        self.assertFalse(self.deletes)

    def test_removal_protects_playout_and_pins(self):
        self.setup_job()
        connections.current["AUTO_CLEANUP"] = "verified"
        self.remove_channel()
        manager.reconcile(
            self.db,
            [],
            self.cfg,
            self.now + 120,
            True,
            protected=[dict(path=str(self.path), end=self.now + 600)],
        )
        self.assertEqual(self.job()["reason"], "Scheduled")
        self.scan(4500)
        self.assertEqual(self.job()["reason"], "Grace period")
        self.remove_channel()
        manager.update_job(self.db, 1, pinned=1)
        self.scan(5000)
        self.assertEqual(self.job()["reason"], "Keep forever")
        self.assertFalse(self.deletes)

    def test_removal_does_not_bypass_shared_ownership(self):
        self.setup_job(capture=False)
        self.remove_channel()
        connections.current["AUTO_CLEANUP"] = "verified"
        self.scan(120)
        self.scan(3900)
        self.assertIn("unverified", self.job()["reason"])
        self.assertFalse(self.deletes)

    def test_movie(self):
        self.setup_job("radarr")
        connections.current["AUTO_CLEANUP"] = "verified"
        self.scan(5000)
        self.scan(9000)
        self.scan(15000)
        self.assertEqual(self.deletes, [("radarr", "/moviefile/5")])

    def test_cleanup_native_path_without_tag(self):
        self.setup_job(native=True)
        connections.current["AUTO_CLEANUP"] = "verified"
        self.scan(5000)
        self.scan(8600)
        self.assertEqual(self.deletes, [("sonarr", "/episodefile/5")])

    def test_missing_tag_record_never_adopts_native_folder(self):
        self.setup_job(native=True)
        connections.current["AUTO_CLEANUP"] = "verified"
        self.db.execute("DELETE FROM parent_tags")
        self.db.commit()
        self.scan(5000)
        self.scan(8600)
        self.assertFalse(self.deletes)
        self.assertIn("missing ownership", self.job()["reason"])

    def test_unverified_command(self):
        self.setup_job(capture=False)
        connections.current["AUTO_CLEANUP"] = "verified"
        self.scan(5000)
        self.scan(9000)
        self.assertIn("unverified", self.job()["reason"])
        self.assertFalse(self.deletes)

    def retries(self):
        def event(seconds, kind, download, source=None):
            return dict(
                episodeId=9,
                movieId=3,
                eventType=kind,
                downloadId=download,
                date=datetime.fromtimestamp(self.now + seconds, UTC).isoformat(),
                data={"releaseSource": source},
            )

        return [
            event(4, "grabbed", "first", "UserInvokedSearch"),
            event(100, "downloadFailed", "first"),
            event(107, "grabbed", "second", "Search"),
            event(300, "downloadFailed", "second"),
            event(364, "grabbed", "abc", "Search"),
            dict(
                self.history[-1],
                date=datetime.fromtimestamp(self.now + 400, UTC).isoformat(),
            ),
        ]

    def test_automatic_retries_keep_ownership(self):
        self.setup_job()
        self.history = self.retries()[::-1]
        connections.current["AUTO_CLEANUP"] = "verified"
        self.scan(5000)
        self.assertTrue(self.job()["candidate"])
        self.scan(8599)
        self.assertFalse(self.deletes)
        self.scan(8600)
        self.assertEqual(self.deletes, [("sonarr", "/episodefile/5")])

    def test_retry_chain_must_be_unambiguous(self):
        self.setup_job()
        events = self.retries()
        proof = self.db.execute("SELECT * FROM searches WHERE job=1").fetchone()
        for index, change in [
            (0, dict(data={})),
            (0, dict(date=events[1]["date"])),
            (1, dict(downloadId="unknown")),
            (2, dict(data={"releaseSource": "UserInvokedSearch"})),
            (2, dict(date=events[1]["date"])),
            (3, dict(eventType="downloadFolderImported")),
            (4, dict(data={})),
            (4, dict(data={"releaseSource": "RssSync"})),
            (5, dict(downloadId="different")),
        ]:
            history = events.copy()
            history[index] = dict(history[index], **change)
            with self.subTest(change=change), self.assertRaises(providers.Hold):
                providers.verified_import(history, proof)
        duplicate = [
            dict(e, downloadId="first") if e["downloadId"] == "abc" else e
            for e in events
        ]
        late = events[:2] + events[-2:]
        for history in (
            duplicate,
            late,
            events[2:],
            events[:1] + events[2:],
            events + events[-1:],
        ):
            with self.assertRaises(providers.Hold):
                providers.verified_import(history, proof)

    def test_retry_import_revalidated_before_removal(self):
        self.setup_job("radarr")
        self.history = self.retries()
        connections.current["AUTO_CLEANUP"] = "verified"
        self.scan(5000)
        self.assertTrue(self.job()["candidate"])
        self.history[-1]["data"]["importedPath"] = "/remote/other.mkv"
        self.scan(8600)
        self.assertFalse(self.job()["candidate"])
        self.assertFalse(self.deletes)

    def test_adoption_replacement_and_ambiguous_history(self):
        self.setup_job()
        connections.current["AUTO_CLEANUP"] = "verified"
        for field, value in [
            ("tags", [8, 9]),
            ("monitored", True),
            ("seasons", [{"monitored": True}]),
        ]:
            with patch.dict(self.parent, {field: value}):
                self.scan(5000)
                self.assertFalse(self.job()["candidate"])
        self.queue.append({"episodeId": 9})
        self.scan(6000)
        self.assertFalse(self.job()["candidate"])
        self.queue.clear()
        self.history.append(self.history[0])
        self.scan(6500)
        self.assertFalse(self.job()["candidate"])
        self.history.pop()
        self.scan(7000)
        self.assertTrue(self.job()["candidate"])
        self.history[1]["data"]["fileId"] = "10"
        self.scan(12000)
        self.assertFalse(self.job()["candidate"])
        self.history[1]["data"]["fileId"] = "5"
        self.scan(13000)
        self.path.rename(self.path.with_suffix(".old"))
        self.path.write_bytes(b"copy")
        self.scan(17000)
        self.assertEqual(self.job()["state"], "Review")
        self.assertFalse(self.deletes)
