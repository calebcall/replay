import tempfile
import time
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import connections
import manager
import providers


class SharedProviders(TestCase):
    def setUp(self):
        self.addCleanup(connections.snapshot)
        self.enterContext(patch.object(connections, "current", {}))
        connections.snapshot()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.enterContext(patch.object(manager, "DATA", self.folder))
        self.enterContext(
            patch.dict(
                connections.current,
                {
                    "SONARR_SHARED": "true",
                    "RADARR_SHARED": "true",
                    "RADARR_DEDICATED": "false",
                    "SONARR_DEDICATED": "false",
                    "SONARR_ROOT": "/remote/tv",
                    "RADARR_ROOT": "/remote/movies",
                    "SONARR_URL": "https://tv.test",
                    "RADARR_URL": "https://movies.test",
                },
            )
        )
        self.db = manager.connect()
        self.addCleanup(self.db.close)
        self.job = {
            "provider": "sonarr",
            "external": 4,
            "quality": 2,
            "season": 1,
            "episode": 3,
            "state": "Managed",
        }

    def test_existing_titles_untouched(self):
        for provider in ["sonarr", "radarr"]:
            with patch.object(providers, "api", return_value=[{"id": 2}]) as api:
                with self.assertRaisesRegex(providers.Hold, "Existing provider"):
                    providers.submit(
                        dict(self.job, provider=provider, request_tag="replay"), self.db
                    )
                self.assertEqual(api.call_count, 1)
                self.assertEqual(api.call_args.args[1], "GET")

    def test_generic_delete_blocked(self):
        with (
            patch.dict(
                connections.current,
                {"AUTO_CLEANUP": "true", "SONARR_DEDICATED": "true"},
            ),
            patch.object(providers.requests, "request") as request,
        ):
            for p in ["radarr", "sonarr"]:
                with self.assertRaises(providers.Hold):
                    providers.api(p, "DELETE", "/moviefile/1")
            request.assert_not_called()

    def test_provider_naming_and_protection(self):
        created = {}

        def api(p, method, route, body=None, **params):
            if route == "/series/lookup":
                return [
                    {
                        "tvdbId": 4,
                        "path": "/other",
                        "folderName": "other",
                        "seasonFolder": False,
                        "tags": [42],
                    }
                ]
            if route == "/series" and method == "GET":
                return []
            if route == "/series" and method == "POST":
                self.assertNotIn("path", body)
                self.assertNotIn("tags", body)
                self.assertNotIn("folderName", body)
                self.assertFalse(body["seasonFolder"])
                self.assertEqual(body["rootFolderPath"], "/remote/tv")
                created.update(
                    body, id=33, path="/remote/tv/Example (2026) {tvdb-4}", tags=[2]
                )
                return created
            if route == "/series/33":
                return created
            raise AssertionError((method, route))

        with (
            patch.object(providers, "api", side_effect=api),
            patch.object(providers, "check_provider"),
            patch.object(
                providers, "roots", return_value=(Path("/remote/tv"), self.folder)
            ),
        ):
            obj = providers.parent(self.job, self.db, True)
            self.assertEqual(obj["tags"], [2])
            self.assertFalse(obj["monitored"])
            self.assertEqual(obj["qualityProfileId"], 2)
            self.assertEqual(Path(obj["path"]).parent, Path("/remote/tv"))
            connections.current["SONARR_URL"] = "http://sonarr:8989"
            with self.assertRaisesRegex(providers.Hold, "Instance changed"):
                providers.parent(self.job, self.db)
            connections.current["SONARR_PREVIOUS_URL"] = "https://tv.test"
            created["tags"] = []
            with self.assertRaisesRegex(providers.Hold, "Tag changed"):
                providers.parent(self.job, self.db)
            self.assertEqual(
                self.db.execute("SELECT url FROM parents").fetchone()[0],
                "https://tv.test",
            )
            created["tags"] = [2]
            providers.parent(self.job, self.db)
            self.assertEqual(
                self.db.execute("SELECT url FROM parents").fetchone()[0],
                "http://sonarr:8989",
            )

    def test_radarr_movie_uses_saved_tag_and_tracks_original_tags(self):
        manager.save(
            self.db,
            "config",
            dict(
                movie="radarr",
                sonarr_tag="replay",
                mapping={"movie:Example:2024": {"tmdb": 4}},
            ),
        )
        cfg = manager.settings(self.db)
        self.assertEqual(cfg["request_tag"], "replay")
        self.assertNotIn("sonarr_tag", cfg)
        now = int(time.time())
        slot = dict(
            title="Example",
            kind="movie",
            year=2024,
            season=0,
            episode=0,
            path=None,
            status="No file match",
            start=now,
            end=now + 3600,
        )
        movie = dict(
            id=7,
            tmdbId=4,
            path="/remote/movies/Example",
            monitored=False,
            tags=[19, 42],
            hasFile=False,
        )
        with (
            patch.object(
                providers, "roots", return_value=(Path("/remote/movies"), self.folder)
            ),
            patch.object(providers, "check_provider"),
            patch.object(
                providers,
                "api",
                side_effect=[
                    [],
                    [dict(tmdbId=4)],
                    [dict(id=19, label="Replay")],
                    movie,
                    dict(id=9),
                    dict(movie, tags=[42]),
                ],
            ) as api,
        ):
            result = manager.submit_proposals(
                self.db, cfg, now, manager.plan([slot], cfg), automatic=True
            )
            self.assertEqual(result, {"submitted": 1})
            self.assertEqual(api.call_args_list[2].args, ("radarr", "GET", "/tag"))
            self.assertEqual(
                api.call_args_list[3].args[:3], ("radarr", "POST", "/movie")
            )
            self.assertEqual(api.call_args_list[3].args[3]["tags"], [19])
            self.assertEqual(api.call_args_list[4].args[3]["name"], "MoviesSearch")
            with self.assertRaisesRegex(providers.Hold, "Tag changed"):
                providers.parent(dict(self.job, provider="radarr"), self.db)

    def test_radarr_creates_missing_tag_and_stops_if_movie_lacks_it(self):
        job = dict(self.job, provider="radarr", request_tag="replay")
        movie = dict(
            id=7,
            tmdbId=4,
            path="/remote/movies/Example",
            monitored=False,
            tags=[],
            hasFile=False,
        )
        with (
            patch.object(
                providers, "roots", return_value=(Path("/remote/movies"), self.folder)
            ),
            patch.object(providers, "check_provider"),
            patch.object(
                providers,
                "api",
                side_effect=[
                    [],
                    [dict(tmdbId=4)],
                    [],
                    dict(id=17, label="replay"),
                    movie,
                ],
            ) as api,
        ):
            with self.assertRaisesRegex(providers.Hold, "Radarr did not apply"):
                providers.submit(job, self.db)
            self.assertEqual(
                api.call_args_list[3].args,
                ("radarr", "POST", "/tag", {"label": "replay"}),
            )
            self.assertEqual(api.call_args_list[4].args[3]["tags"], [17])
            self.assertEqual(api.call_count, 5)
            self.assertIsNone(self.db.execute("SELECT * FROM parents").fetchone())

    def test_native_movie_folder_without_tags(self):
        job = dict(self.job, provider="radarr")
        folder = "/remote/movies/Title [2020] {tmdb-4}"
        obj = dict(id=7, tmdbId=4, path=folder, monitored=False, tags=[])
        with (
            patch.object(
                providers, "roots", return_value=(Path("/remote/movies"), self.folder)
            ),
            patch.object(providers, "check_provider"),
            patch.object(
                providers, "api", side_effect=[[], [dict(tmdbId=4)], obj, obj]
            ) as api,
        ):
            providers.parent(job, self.db, True)
            body = api.call_args_list[2].args[3]
            for key in ("path", "folderName", "tags", "seasonFolder"):
                self.assertNotIn(key, body)
            self.assertEqual(providers.parent(job, self.db)["path"], folder)
            self.assertEqual(api.call_count, 4)

    def test_unsafe_or_preexisting_path_never_adopted(self):
        (self.folder / "Existing").mkdir()
        (self.folder / "Linked").symlink_to(self.folder / "Existing")
        for path in (
            "/remote/tv",
            "/remote/tv/../outside",
            "/remote/other",
            "/remote/tv/Existing",
            "/remote/tv/Linked",
        ):
            obj = dict(id=7, tvdbId=4, path=path, monitored=False, tags=[])
            with (
                self.subTest(path=path),
                patch.object(
                    providers, "roots", return_value=(Path("/remote/tv"), self.folder)
                ),
                patch.object(providers, "check_provider"),
                patch.object(providers, "api", side_effect=[[], [dict(tvdbId=4)], obj]),
                self.assertRaises(providers.Hold),
            ):
                providers.parent(self.job, self.db, True)
            self.assertIsNone(self.db.execute("SELECT * FROM parents").fetchone())

    def test_failed_attempt_and_later_retry(self):
        def event(n, kind, key):
            return {
                "date": f"2026-12-30T20:00:0{n}Z",
                "eventType": kind,
                "downloadId": key,
                "data": {
                    "downloadClientName": "NZBGet",
                    "message": "Delete Status: HEALTH",
                },
            }

        history = [
            event(3, "downloadFailed", "new"),
            event(1, "grabbed", "old"),
            event(2, "grabbed", "new"),
        ]
        job = dict(self.job, created=1, remote=123)
        queue = [{"downloadId": "old", "status": "downloading", "size": 0}]
        with self.assertRaisesRegex(providers.DownloadFailed, "health check"):
            providers.track_attempt(job, queue, history)
        history.append(event(4, "grabbed", "retry"))
        queue.append(
            {
                "downloadId": "retry",
                "status": "downloading",
                "size": 100,
                "sizeleft": 50,
            }
        )
        with self.assertRaisesRegex(providers.ActiveDownload, "50.0%"):
            providers.track_attempt(job, queue, history)
        with (
            patch.object(providers, "api", return_value={"status": "completed"}),
            self.assertRaisesRegex(providers.Hold, "waiting for file"),
        ):
            providers.track_attempt(job, [], history[:2])

    def test_translate_mount(self):
        target = self.folder / "replay-id"
        target.mkdir()
        file = target / "episode.mkv"
        file.write_bytes(b"fixture")
        remote = "/remote/tv/replay-id"
        with (
            patch.object(providers, "parent", return_value={"path": remote}),
            patch.object(
                providers, "roots", return_value=(Path("/remote/tv"), self.folder)
            ),
            patch.object(providers, "episode", return_value={"episodeFileId": 5}),
            patch.object(
                providers,
                "api",
                return_value={"id": 5, "size": 7, "path": remote + "/episode.mkv"},
            ) as api,
        ):
            self.assertEqual(
                providers.inspect_file(self.job, self.db)["path"], str(file)
            )
            api.return_value["path"] = remote + "/../episode.mkv"
            with self.assertRaises(providers.Hold):
                providers.inspect_file(self.job, self.db)

    def test_read_only_probe(self):
        with (
            patch.object(
                providers, "roots", return_value=(Path("/remote/tv"), self.folder)
            ),
            patch.object(
                providers,
                "api",
                side_effect=[
                    {"appName": "Sonarr", "version": "4"},
                    [{"path": "/remote/tv"}],
                    [{"id": 2, "name": "HD"}],
                ],
            ) as api,
        ):
            self.assertIn("Connected", providers.check_provider("sonarr", 2))
            self.assertTrue(all(c.args[1] == "GET" for c in api.call_args_list))
