import os
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
import manager
import providers


class SharedProviders(TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.enterContext(patch.object(manager, "DATA", self.folder))
        self.enterContext(
            patch.dict(
                os.environ,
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
        self.job = dict(
            provider="sonarr",
            external=4,
            quality=2,
            season=1,
            episode=3,
            state="Managed",
        )

    def test_existing_titles_untouched(self):
        for provider in ["sonarr", "radarr"]:
            with patch.object(providers, "api", return_value=[{"id": 2}]) as api:
                with self.assertRaisesRegex(providers.Hold, "Existing provider"):
                    providers.submit(dict(self.job, provider=provider), self.db)
                self.assertEqual(api.call_count, 1)
                self.assertEqual(api.call_args.args[1], "GET")

    def test_delete_always_blocked(self):
        with (
            patch.dict(
                os.environ, {"AUTO_CLEANUP": "true", "SONARR_DEDICATED": "true"}
            ),
            patch.object(providers.requests, "request") as request,
        ):
            for p in ["radarr", "sonarr"]:
                with self.assertRaises(providers.Hold):
                    providers.api(p, "DELETE", "/moviefile/1")
            request.assert_not_called()

    def test_new_tagged_title_and_protection(self):
        created = {}

        def api(p, method, route, body=None, **params):
            if route == "/series/lookup":
                return [{"tvdbId": 4}]
            if route == "/series" and method == "GET":
                return []
            if route == "/tag":
                return [{"id": 2, "label": "rewind"}]
            if route == "/series" and method == "POST":
                created.update(body, id=33)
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
            created["tags"] = []
            with self.assertRaisesRegex(providers.Hold, "Tag changed"):
                providers.parent(self.job, self.db)

    def test_translate_mount(self):
        target = self.folder / "rewind-id"
        target.mkdir()
        file = target / "episode.mkv"
        file.write_bytes(b"fixture")
        remote = "/remote/tv/rewind-id"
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
