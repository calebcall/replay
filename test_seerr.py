"""Exercise Replay against a local HTTP double. Never submit to a live server."""

import tempfile
import threading
import time
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from flask import Flask, request
from werkzeug.serving import make_server

import app
import connections
import manager
import providers
from test_access import signed_in, token


class SeerrTests(TestCase):
    def setUp(self):
        self.addCleanup(connections.snapshot)
        self.enterContext(patch.object(connections, "current", {}))
        connections.snapshot()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(manager, "DATA", root))
        server = Flask("seerr-test")
        self.posts = []
        self.status = 1
        self.media = 2
        self.history = [dict(seasons=[dict(seasonNumber=2)])]
        self.movie = False

        @server.before_request
        def auth():
            if request.headers.get("X-Api-Key") != "test-key":
                return {}, 401

        @server.get("/api/v1/tv/12")
        def tv():
            return dict(
                id=12,
                name="Example",
                seasons=[dict(seasonNumber=1)],
                mediaInfo=dict(status=4, requests=self.history),
            )

        @server.get("/api/v1/movie/12")
        def movie():
            return dict(id=12, title="Example", releaseDate="2020-03-04")

        @server.post("/api/v1/request")
        def submit():
            self.posts.append(request.json)
            return dict(id=41), 201

        @server.get("/api/v1/request/41")
        def status():
            return dict(
                id=41,
                status=self.status,
                type="movie" if self.movie else "tv",
                seasons=[]
                if self.movie
                else [dict(seasonNumber=1, status=self.status)],
                media=dict(
                    tmdbId=12,
                    status=self.media if self.movie else 4,
                    seasons=[dict(seasonNumber=1, status=self.media)],
                ),
            )

        http = make_server("127.0.0.1", 0, server)
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        threading.Thread(target=http.serve_forever, daemon=True).start()
        self.enterContext(
            patch.dict(
                connections.current,
                SEERR_URL=f"http://127.0.0.1:{http.server_port}",
                SEERR_KEY="test-key",
                AUTO_REQUEST="false",
            )
        )
        self.db = manager.connect()
        self.addCleanup(self.db.close)
        self.now = int(time.time())
        self.cfg = dict(
            manager.DEFAULT, series="seerr", movie="seerr", channels=["a"], hours=1
        )
        manager.save(self.db, "config", self.cfg)
        self.client = signed_in()
        self.slot = dict(
            title="Example",
            kind="series",
            status="No file match",
            year=2020,
            path=None,
            start=self.now,
            end=self.now + 3600,
            season=1,
            episode=3,
        )

    def submit(self):
        lineup = {"a": dict(name="Station", slots=[self.slot])}
        manager.run(self.db, lineup, self.cfg, self.now)
        proposal = manager.plan([self.slot], self.cfg)[0]
        with (
            patch.object(app, "snapshot", lineup),
            patch.dict(connections.current, XMLTV="test"),
            patch.dict(connections.current, MATCH_MODE="files"),
        ):
            self.assertIn(b'data-provider="seerr"', self.client.get("/").data)
        return self.client.post(
            "/manage",
            data=dict(once=proposal["key"], provider_id=12, csrf=token(self.client)),
        )

    def test_season_lifecycle(self):
        self.assertEqual(self.submit().status_code, 303)
        self.assertEqual(self.posts, [dict(mediaType="tv", mediaId=12, seasons=[1])])
        self.assertIn(
            b"Request entire season", self.client.get("/requests?view=missing").data
        )
        self.assertEqual(self.submit().status_code, 409)
        self.assertEqual(len(self.posts), 1)
        for req, state, expected in [
            (1, 2, "Awaiting approval"),
            (2, 3, "Processing"),
            (2, 4, "Partially available"),
            (2, 5, "Available"),
        ]:
            self.status, self.media = req, state
            manager.poll_imports(self.db, {}, self.now)
            row = self.db.execute("select * from jobs").fetchone()
            self.assertEqual(row["state"], expected)
            self.assertEqual(row["candidate"], 0)
        with patch.object(providers, "inspect_file") as inspect:
            manager.reconcile(self.db, [], self.cfg, self.now + 999999, True)
            inspect.assert_not_called()

    def test_movie(self):
        self.movie = True
        self.slot.update(kind="movie", season=0, episode=0, year=2019)
        self.assertEqual(self.submit().status_code, 409)
        self.assertFalse(self.posts)
        self.slot["year"] = 2020
        self.assertEqual(self.submit().status_code, 303)
        self.assertEqual(self.posts, [dict(mediaType="movie", mediaId=12)])
        self.status = 4
        manager.sync_seerr(self.db)
        self.assertEqual(
            self.db.execute("select state from jobs").fetchone()[0], "Request failed"
        )

    def test_remote_duplicate(self):
        self.history = [dict(seasons=[dict(seasonNumber=1)])]
        self.assertEqual(self.submit().status_code, 409)
        self.assertFalse(self.posts)
        self.assertFalse(self.db.execute("select * from jobs").fetchall())

    def test_declined_and_mismatched_identity(self):
        job = dict(kind="series", season=1, remote=41, external=12)
        self.status = 3
        self.assertEqual(providers.seerr_status(job), "Declined")
        with self.assertRaises(providers.Hold):
            providers.seerr_status(dict(job, external=11))
