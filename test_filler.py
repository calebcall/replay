import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from xml.etree import ElementTree as ET

import app
import connections
import filler
import manager
from test_access import signed_in, token


class BroadcastTests(TestCase):
    def setUp(self):
        self.addCleanup(connections.snapshot)
        self.enterContext(patch.object(connections, "current", {}))
        connections.snapshot()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(manager, "DATA", root))
        self.enterContext(patch.object(filler, "DATA", root))
        self.db = manager.connect()
        self.addCleanup(self.db.close)
        manager.save(self.db, "config", dict(manager.DEFAULT, channels=["a"]))
        self.http = signed_in("secret")
        self.root = root / "filler"
        self.root.mkdir()
        (self.root / "clip.mp4").write_bytes(b"test")
        self.slot = dict(title="Original", start=100, end=200, path=None)
        self.feed = {"a": dict(name="Station", slots=[self.slot])}
        self.enterContext(patch.object(app, "snapshot", self.feed))

    def test_only_feed_channels_exported(self):
        manager.save(
            self.db,
            "studio",
            dict(
                channels={"custom-old": {"enabled": True}},
                fill={"a": "clips"},
                clips=["Filler/clip.mp4"],
            ),
        )
        filler.apply(self.feed, filler.settings(self.db))
        self.assertEqual(list(self.feed), ["a"])
        self.assertEqual(self.http.get("/studio").status_code, 404)
        self.assertEqual(
            self.http.post("/studio", json={"action": "save"}).status_code, 404
        )
        self.assertEqual(self.http.get("/live/custom-old.ts").status_code, 404)
        playlist = self.http.get("/channels.m3u").data
        self.assertIn(b"/live/a.ts", playlist)
        self.assertNotIn(b"custom-old", playlist)
        xml = ET.fromstring(self.http.get("/guide.xml").data)
        self.assertEqual([c.get("id") for c in xml.findall("channel")], ["a"])
        self.assertEqual(xml.findtext("programme/title"), "Intermission")
        self.assertEqual(xml.find("programme").get("stop"), app.xmltime(200))
        self.assertEqual(self.slot["title"], "Original")
        self.assertIsNone(self.slot["path"])

    def test_authenticated_filler_selection(self):
        self.assertEqual(
            self.http.post("/manage", data=dict(filler="browse")).status_code, 403
        )
        (self.root / "escape.mp4").symlink_to(self.root.parent / "rewind.db")
        page = self.http.post(
            "/manage", data=dict(filler="browse", csrf=token(self.http))
        )
        self.assertIn(b"clip.mp4", page.data)
        self.assertNotIn(b"escape.mp4", page.data)
        for ref, code in [("Filler/../rewind.db", 400), ("Filler/clip.mp4", 303)]:
            self.assertEqual(
                self.http.post(
                    "/manage", data=dict(csrf=token(self.http), filler="save", clip=ref)
                ).status_code,
                code,
            )
        self.assertEqual(
            self.http.post(
                "/manage",
                data=dict(
                    csrf=token(self.http), alternate="a", mode="series", fill="clips"
                ),
            ).status_code,
            303,
        )
        (self.root / "clip.mp4").unlink()
        filler.apply(self.feed, filler.settings(self.db))
        self.assertEqual(app.break_title(self.feed["a"]), "Station ID")

    def test_station_settings(self):
        for scope, code in [("bogus", 400), ("a", 303)]:
            response = self.http.post(
                "/manage",
                data=dict(
                    csrf=token(self.http),
                    filler="save",
                    scope=scope,
                    clip="Filler/clip.mp4",
                ),
            )
            self.assertEqual(response.status_code, code)
        for branding, code in [("bad", 400), ("full", 303)]:
            response = self.http.post(
                "/manage",
                data=dict(
                    csrf=token(self.http),
                    alternate="a",
                    mode="smart",
                    branding=branding,
                    fill="clips",
                ),
            )
            self.assertEqual(response.status_code, code)
        self.feed["b"] = {}
        config = filler.settings(self.db)
        config["fill"]["b"] = "clips"
        filler.apply(self.feed, config)
        self.assertEqual(self.feed["a"]["branding"], "full")
        self.assertEqual(len(self.feed["a"]["clips"]), 1)
        self.assertEqual(self.feed["b"]["clips"], [])

    def test_replay_pages(self):
        for route, heading in [
            ("/requests", "Requests"),
            ("/settings", "Settings"),
            ("/manage", "Requests"),
        ]:
            page = self.http.get(route)
            self.assertEqual(page.status_code, 200)
            self.assertIn(f"<h1>{heading}</h1>".encode(), page.data)
            self.assertIn(b"Replay", page.data)
            self.assertNotIn(b"Rewind", page.data)
            self.assertEqual(b'name="mapping"' in page.data, route == "/settings")
        self.assertIn(b'group-title="Replay"', self.http.get("/channels.m3u").data)
