import tempfile
from contextlib import closing
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

import connections
import integrations
import manager
import providers
from test_access import signed_in, token


class ProviderTests(TestCase):
    def setUp(self):
        self.addCleanup(connections.snapshot)
        self.enterContext(patch.object(connections, "current", {}))
        connections.snapshot()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(manager, "DATA", root))
        self.enterContext(
            patch.dict(
                connections.current,
                SONARR_URL="http://tv",
                SONARR_KEY="old-private-key",
                SONARR_ROOT="/TV",
                SONARR_SHARED="true",
            )
        )
        self.client = signed_in("secret")
        self.data = dict(
            provider="sonarr",
            url="http://tv",
            csrf=token(self.client),
            root="/TV",
            quality="4",
            action="test",
        )
        self.get = self.enterContext(patch.object(integrations.requests, "get"))
        self.get.side_effect = lambda url, **kw: Mock(
            status_code=200,
            json=lambda: {
                "status": {"appName": "Sonarr"},
                "rootfolder": [{"path": "/TV"}],
                "qualityprofile": [{"name": "HD", "id": 4}],
                "me": {"id": 1},
                "request?take=1": {"results": []},
                "filters": {},
            }[url.split("/")[-1]],
        )

    def post(self, **kw):
        return self.client.post("/providers", data=dict(self.data, **kw))

    def test_discovery_and_storage(self):
        self.assertNotIn(b"old-private-key", self.client.get("/providers").data)
        self.assertEqual(self.post().json["roots"], ["/TV"])
        self.assertEqual(connections.current["SONARR_KEY"], "old-private-key")
        self.assertEqual(self.post(action="save", quality=8).status_code, 400)
        self.assertEqual(
            self.post(action="save", key="new-private-key").status_code, 200
        )
        with closing(manager.connect()) as db:
            self.assertNotIn("new-private-key", manager.load(db, "connections", ""))
            self.assertEqual(manager.settings(db)["series_quality"], 4)
        integrations.restore()
        self.assertEqual(connections.get("SONARR_KEY"), "new-private-key")
        self.assertTrue(providers.is_shared("sonarr"))
        html = self.client.get("/providers").data
        self.assertNotIn(b"new-private-key", html)
        self.assertIn(b'<details class="remove-connection">', html)
        self.assertIn(b"disconnects Sonarr.", html)
        self.assertNotIn(b"Use deployment settings", html)
        self.assertIn(b'value="4">HD</option>', html)
        self.assertEqual(self.post(action="remove").status_code, 200)
        integrations.restore()
        self.assertIsNone(connections.get("SONARR_KEY"))

    def test_secret_binding(self):
        self.assertEqual(self.post(url="http://another").status_code, 400)
        self.assertEqual(self.post(csrf="").status_code, 403)
        self.assertEqual(self.post(provider="xmltv", url="/etc/file").status_code, 400)
        self.get.assert_not_called()

    def test_other_clients(self):
        for provider in ("seerr", "silo"):
            self.assertEqual(
                self.post(provider=provider, key="secret", profile="2").status_code, 200
            )
        self.assertEqual(self.get.call_args.kwargs["headers"]["X-Profile-Id"], "2")
        with patch.object(integrations, "read_feed", side_effect=ValueError):
            self.assertEqual(
                self.post(provider="xmltv", action="save", interval=60).status_code, 400
            )
        self.assertEqual(connections.current["SONARR_KEY"], "old-private-key")

    def test_options_follow_saved_server_and_survive_outage(self):
        with closing(manager.connect()) as db:
            manager.save(db, "config", {"series_quality": 4})
        self.assertIn(b"data-discover", self.client.get("/providers").data)
        self.get.assert_not_called()
        result = dict(
            message="Connected",
            roots=["/TV", "/Anime"],
            profiles=[dict(id=4, name="HD & UHD"), dict(id=9, name="Ultra")],
        )
        with patch.object(integrations, "discover", return_value=result):
            self.assertEqual(self.post().status_code, 200)
        self.get.side_effect = integrations.requests.Timeout()
        self.assertEqual(self.post().status_code, 400)
        html = self.client.get("/providers").data
        self.assertIn(b'value="4">HD &amp; UHD</option>', html)
        self.assertIn(b'value="9">Ultra</option>', html)
        self.assertIn(b'value="/Anime"', html)
        self.assertNotIn(b"old-private-key", html)
        with patch.dict(connections.current, SONARR_URL="http://other"):
            self.assertNotIn(b"HD &amp; UHD", self.client.get("/providers").data)
        with patch.object(
            integrations,
            "discover",
            return_value=dict(result, profiles=[dict(id=4, name="Renamed")]),
        ):
            self.post(url="http://other", key="unsaved")
            self.assertNotIn(b"Renamed", self.client.get("/providers").data)
            self.post()
            self.assertIn(
                b'value="4">Renamed</option>', self.client.get("/providers").data
            )
        self.assertEqual(connections.current["SONARR_KEY"], "old-private-key")

    def test_radarr_save_and_remove_options(self):
        with patch.dict(
            connections.current, RADARR_URL="http://films", RADARR_KEY="films-key"
        ):
            result = dict(
                message="Connected",
                roots=["/Movies"],
                profiles=[dict(id=4, name="Cinema")],
            )
            with patch.object(integrations, "discover", return_value=result):
                response = self.post(
                    provider="radarr", url="http://films", root="/Movies", action="save"
                )
            self.assertEqual(response.status_code, 200)
            html = self.client.get("/providers").data
            self.assertEqual(html.count(b'value="4">Cinema</option>'), 1)
            self.assertEqual(
                self.post(provider="radarr", action="remove").status_code, 200
            )
            self.assertNotIn(b"Cinema</option>", self.client.get("/providers").data)

    def test_dedicated_requires_own_root(self):
        self.assertEqual(
            self.post(action="save", instance="dedicated").status_code, 400
        )
        result = dict(
            message="Connected",
            roots=["/replay/TVShows"],
            profiles=[dict(id=4, name="HD")],
        )
        with patch.object(integrations, "discover", return_value=result):
            self.assertEqual(
                self.post(
                    action="save", instance="dedicated", root="/replay/TVShows"
                ).status_code,
                200,
            )
        self.assertFalse(providers.is_shared("sonarr"))
        self.assertEqual(connections.get("SONARR_DEDICATED"), "true")
        self.assertIn(b'value="dedicated" selected', self.client.get("/providers").data)
