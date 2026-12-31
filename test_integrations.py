import hashlib
import os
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
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(manager, "DATA", root))
        self.enterContext(
            patch.dict(
                os.environ,
                ADMIN_SHA256=hashlib.sha256(b"secret").hexdigest(),
                SONARR_URL="http://tv",
                SONARR_KEY="old-private-key",
                SONARR_ROOT="/TV",
                SONARR_SHARED="true",
            )
        )
        self.addCleanup(connections.snapshot)
        self.enterContext(patch.object(connections, "current", {}))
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
        self.assertFalse(connections.current)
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
        self.assertNotIn(b"new-private-key", self.client.get("/providers").data)
        self.assertEqual(self.post(action="reset").status_code, 200)
        integrations.restore()
        self.assertEqual(connections.get("SONARR_KEY"), "old-private-key")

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
        self.assertFalse(connections.current)
