import json
import tempfile
from contextlib import closing
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

import app
import connections
import guide_sync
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
        self.client = signed_in()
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
                "profiles": {"items": [{"id": "2", "name": "Viewer"}]},
                "filters": {},
                "guide-sources": {
                    "items": [
                        {"id": "guide-1", "name": "TV guide", "enabled": True},
                        {"id": "guide-2", "name": "Disabled", "enabled": False},
                    ]
                },
            }[url.split("/")[-1]],
        )

    def post(self, **kw):
        return self.client.post("/providers", data=dict(self.data, **kw))

    def test_request_providers_require_saved_connections(self):
        form = dict(
            manager.DEFAULT, csrf=token(self.client), channels="a", mapping="{}"
        )
        for provider, count in (
            ("sonarr", 1),
            ("radarr", 1),
            ("silo", 3),
            ("seerr", 2),
        ):
            url, key = integrations.keys(provider)[:2]
            disabled = f'value="{provider}" disabled'.encode()
            with self.subTest(provider=provider), patch.dict(connections.current):
                connections.current[url] = "http://example"
                connections.current.pop(key, None)
                html = self.client.get("/settings").data
                self.assertEqual(html.count(disabled), count)
                self.assertNotIn(b'value="off" disabled', html)
                for kind, choices in manager.OPTIONS.items():
                    if provider in choices:
                        data = {**form, kind: provider}
                        self.assertEqual(
                            self.client.post("/manage", data=data).status_code, 400
                        )
                connections.current[key] = "test-key"
                connections.current.pop(url)
                self.assertEqual(
                    self.client.get("/settings").data.count(disabled), count
                )
                connections.current[url] = "http://example"
                self.assertNotIn(disabled, self.client.get("/settings").data)
                self.assertEqual(
                    self.client.post("/manage", data=data).status_code, 303
                )
                self.assertEqual(
                    self.post(provider=provider, action="remove").status_code, 409
                )
                self.assertEqual(
                    self.client.post("/manage", data=form).status_code, 303
                )
        self.get.assert_not_called()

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
        self.assertNotIn(b"Manage saved connection", html)
        self.assertIn(b"Delete connection", html)
        self.assertNotIn(b"Use deployment settings", html)
        self.assertIn(b'value="4">HD</option>', html)
        self.assertEqual(self.post(action="remove").status_code, 200)
        integrations.restore()
        self.assertIsNone(connections.get("SONARR_KEY"))

    def test_guide_change_warning_and_confirmation(self):
        with closing(manager.connect()) as db:
            manager.save(db, "config", dict(manager.DEFAULT, channels=["previous"]))
        data = dict(
            provider="xmltv", url="https://new.example/guide.xml", interval=1800
        )
        result = dict(message="Missing previous", missing=["previous"], warning=True)
        with patch.object(integrations, "guide_report", return_value=result) as check:
            self.assertTrue(self.post(**data).json["warning"])
            self.assertEqual(self.post(**data, action="save").status_code, 409)
            self.assertFalse(connections.current.get("XMLTV"))
            self.assertEqual(
                self.post(
                    **data, action="save", confirm_missing="previous"
                ).status_code,
                200,
            )
            check.assert_called_once()
        self.assertIn(b"previous", self.client.get("/settings").data)
        self.assertIn(b"Review channels", self.client.get("/providers").data)
        self.assertIn(b"Cleanup paused", self.client.get("/requests").data)
        with closing(manager.connect()) as db:
            self.assertEqual(manager.settings(db)["channels"], ["previous"])

    def test_xmltv_visibility(self):
        for location in ("/app/config/tv.xml", "https://guide.test/tv.xml.gz"):
            connections.current["XMLTV"] = location
            self.assertIn(location.encode(), self.client.get("/providers").data)
        secret = "https://guide.test/guide.xml?token=private"
        connections.current["XMLTV"] = secret
        page = self.client.get("/providers").data
        self.assertNotIn(secret.encode(), page)
        self.assertIn(b"data-reveal", page)
        self.assertEqual(
            self.post(provider="xmltv", action="reveal", csrf="").status_code, 403
        )
        response = self.post(provider="xmltv", action="reveal")
        self.assertEqual(response.json["url"], secret)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(self.post(action="reveal").status_code, 400)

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
        with patch.object(integrations.feed, "read_feed", side_effect=ValueError):
            self.assertEqual(
                self.post(provider="xmltv", action="save", interval=60).status_code, 400
            )
        self.assertEqual(connections.current["SONARR_KEY"], "old-private-key")

    def test_silo_single_profile_discovery_and_save(self):
        form = dict(provider="silo", key="secret", url="http://silo:8080/")
        tested = self.post(**form)
        self.assertEqual(tested.json["selected_profile"], "2")
        self.assertNotIn("SILO_KEY", connections.current)
        profiles, catalog = self.get.call_args_list
        self.assertEqual(profiles.args[0], "http://silo:8080/api/v2/profiles")
        self.assertEqual(profiles.kwargs["headers"], {"Authorization": "Bearer secret"})
        self.assertFalse(profiles.kwargs["allow_redirects"])
        self.assertEqual(catalog.kwargs["headers"]["X-Profile-Id"], "2")
        self.assertEqual(self.post(action="save", **form).status_code, 200)
        self.assertEqual(connections.get("PROFILE_ID"), "2")
        self.assertNotIn(b"secret", self.client.get("/providers").data)

    def save_guide(self, selected):
        return self.client.post(
            "/manage",
            data=dict(
                csrf=token(self.client),
                section="channels",
                original_channels="",
                clear_channels="1",
                guide_source=selected,
            ),
        )

    def test_sync_requires_a_saved_key_and_url(self):
        for url, key in (("http://tv", ""), ("", "secret"), ("http://tv", "  ")):
            with patch.dict(connections.current, SILO_URL=url, SILO_KEY=key):
                self.assertNotIn(
                    b"Automatic guide sync", self.client.get("/settings").data
                )
                self.assertEqual(self.client.get("/silo-guides.json").status_code, 400)
                self.assertEqual(self.save_guide("guide-1").status_code, 400)
                self.assertEqual(
                    self.client.post(
                        "/silo-guide/sync", data={"csrf": token(self.client)}
                    ).status_code,
                    400,
                )
        self.get.assert_not_called()

    def test_guide_sync_source_and_manual_refresh(self):
        form = dict(provider="silo", key="secret", url="http://silo:8080")
        self.assertEqual(self.post(**form, action="save").status_code, 200)
        self.assertNotIn(b"Automatic guide sync", self.client.get("/providers").data)
        self.assertIn(b"Automatic guide sync", self.client.get("/settings").data)
        result = self.client.get("/silo-guides.json")
        self.assertEqual(result.json["items"], [{"id": "guide-1", "name": "TV guide"}])
        self.assertEqual(self.save_guide("guide-2").status_code, 400)
        self.assertEqual(self.save_guide("guide-1").status_code, 303)
        self.assertIn(b'id="sync-guide"', self.client.get("/settings").data)
        with patch.object(
            guide_sync, "sources", side_effect=guide_sync.SyncError("No TV access")
        ) as list_guides:
            self.assertEqual(
                self.post(**form, action="save", guide_source="").status_code, 200
            )
            list_guides.assert_not_called()
            self.assertEqual(guide_sync.target()[1], "guide-1")
            self.assertEqual(self.client.get("/silo-guides.json").status_code, 502)
        path = "/silo-guide/sync"
        data = {"csrf": token(self.client)}
        with (
            patch.object(guide_sync, "enqueue") as enqueue,
            patch.object(app.controls.wake, "is_set", return_value=False),
            patch.object(app.progress, "building", False),
            patch.object(app, "problem", ""),
        ):
            self.assertEqual(self.client.post(path).status_code, 403)
            with patch.object(app, "snapshot", {}):
                self.assertEqual(self.client.post(path, data=data).status_code, 409)
            with patch.object(app, "snapshot", {"test": {}}):
                self.assertEqual(self.client.post(path, data=data).status_code, 202)
            enqueue.assert_called_once()
        self.assertEqual(self.save_guide("").status_code, 303)
        self.assertFalse(guide_sync.target()[1])
        self.assertEqual(self.client.post(path, data=data).status_code, 400)

    def test_upgrade_keeps_guide_until_silo_server_changes(self):
        integrations.restore()
        with closing(manager.connect()) as db:
            values = dict(
                connections.current,
                SILO_URL="http://silo",
                SILO_KEY="secret",
                SILO_GUIDE_ID="guide-1",
            )
            manager.save(
                db,
                "connections",
                integrations.cipher().encrypt(json.dumps(values).encode()).decode(),
            )
            manager.save(db, "config", {"channels": ["a"], "silo_source": "playlist"})
        for _ in range(2):
            integrations.restore()
            self.assertEqual(guide_sync.target(), ("http://silo", "guide-1"))
            self.assertNotIn("SILO_GUIDE_ID", connections.current)
        self.assertEqual(
            self.post(
                provider="silo", key="another", url="http://new", action="save"
            ).status_code,
            200,
        )
        self.assertFalse(guide_sync.target()[1])
        with closing(manager.connect()) as db:
            self.assertEqual(manager.settings(db)["channels"], ["a"])
            self.assertEqual(manager.settings(db)["silo_source"], "playlist")

    def test_silo_account_requires_valid_profile(self):
        profiles = [
            dict(id="p1", name="First", private="hidden"),
            dict(id="p2", name="Second"),
        ]
        self.get.side_effect = lambda url, **kwargs: Mock(
            status_code=200, json=lambda: {"items": profiles}
        )
        for profile in ("", "old-profile"):
            response = self.post(
                provider="silo", action="save", key="secret", profile=profile
            )
            self.assertEqual(response.status_code, 409)
            self.assertEqual(
                response.json["silo_profiles"][0], {"id": "p1", "name": "First"}
            )
            self.assertNotIn(b"hidden", response.data)
            self.assertNotIn("SILO_KEY", connections.current)
        self.assertEqual(self.get.call_count, 2)
        self.assertEqual(
            self.post(
                provider="silo", action="save", key="secret", profile="p2"
            ).status_code,
            200,
        )
        self.assertEqual(connections.get("PROFILE_ID"), "p2")

    def test_silo_errors_are_specific_and_do_not_echo_responses(self):
        for status in (302, 401, 403, 404, 503):
            self.get.side_effect = [Mock(status_code=status, text="secret")]
            response = self.post(provider="silo", key="secret")
            self.assertIn(str(status), response.json["message"])
            self.assertNotIn(b"secret", response.data)
        self.get.side_effect = [
            Mock(
                status_code=200, json=lambda: {"items": [dict(id="p", name="profile")]}
            ),
            Mock(status_code=403),
        ]
        response = self.post(provider="silo", key="secret", action="save")
        self.assertIn("catalog", response.json["message"])
        self.assertNotIn("SILO_KEY", connections.current)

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
