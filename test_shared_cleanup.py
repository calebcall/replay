"""Exercise the real journal, file checks and simulated Arr responses without live deletes."""

import tempfile
import time
from datetime import datetime, UTC
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import connections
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

    def setup_job(self, p="sonarr", capture=True):
        tv = p == "sonarr"
        kind = "series" if tv else "movie"
        name = "replay-" + "a" * 32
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
            tags=[8],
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

    def scan(self, t, slots=None, healthy=True):
        manager.reconcile(self.db, slots or [], self.cfg, self.now + t, healthy)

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

    def test_movie(self):
        self.setup_job("radarr")
        connections.current["AUTO_CLEANUP"] = "verified"
        self.scan(5000)
        self.scan(9000)
        self.scan(15000)
        self.assertEqual(self.deletes, [("radarr", "/moviefile/5")])

    def test_unverified_command(self):
        self.setup_job(capture=False)
        connections.current["AUTO_CLEANUP"] = "verified"
        self.scan(5000)
        self.scan(9000)
        self.assertIn("unverified", self.job()["reason"])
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
