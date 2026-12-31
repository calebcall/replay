import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from flask import Flask, request
from werkzeug.serving import make_server

import app
import connections
import lineup
import manager


class TestReplay(unittest.TestCase):
    def setUp(self):
        self.addCleanup(connections.snapshot)
        self.enterContext(patch.object(connections, "current", {}))
        connections.snapshot()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        (root / "show.mp4").touch()
        self.posts = []
        self.hidden = False
        fake = Flask("silo")

        @fake.before_request
        def auth():
            if request.headers.get("Authorization") != "Bearer test":
                return "", 401

        @fake.get("/api/v2/requests/search")
        def search():
            return dict(
                total_pages=1,
                results=[dict(title="Example", tmdb_id=42, media_type="series")],
            )

        @fake.get("/api/v2/requests/detail/series/42")
        def detail():
            return dict(
                media_type="series",
                tmdb_id=42,
                title="Example",
                availability="available",
                library_content_id="series:example",
                request=dict(requestable=True),
                seasons=[
                    dict(
                        season_number=1,
                        episode_count=5,
                        availability="partial",
                        requested=False,
                    )
                ],
            )

        @fake.get("/api/v2/catalog/series/series:example/seasons/1/episodes")
        def episodes():
            return dict(
                items=[
                    dict(
                        content_id="episode:1",
                        episode_number=1,
                        files=[dict(file_id="123")],
                    )
                ]
            )

        @fake.get("/api/v2/catalog/items/episode:1")
        def item():
            return dict(
                versions=[{} if self.hidden else dict(file_path="/media/show.mp4")]
            )

        @fake.post("/api/v2/requests")
        def post():
            self.posts.append(request.json)
            return {}, 201

        server = make_server("127.0.0.1", 0, fake)
        threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.enterContext(patch.multiple(lineup, ROOT=root, DATA=root))
        self.enterContext(
            patch.dict(
                connections.current,
                dict(
                    SILO_URL=f"http://127.0.0.1:{server.server_port}",
                    SILO_KEY="test",
                    MAPPING=str(root / "empty"),
                    AUTO_REQUEST="false",
                    SILO_MEDIA_ROOT="/media",
                ),
            )
        )
        self.client = lineup.Silo()
        self.slot = dict(
            title="Example",
            year=0,
            season=1,
            episode=1,
            kind="series",
            start=0,
            end=time.time() + 100,
            path=None,
            status="Unmatched",
        )

    def test_episode(self):
        self.client.resolve(self.slot)
        self.assertEqual(self.slot["status"], "Ready")
        self.hidden = True
        lineup.Silo().resolve(self.slot)
        self.assertEqual(self.slot["status"], "Check mount")
        self.assertNotIn("body", self.slot)

    def test_requests(self):
        s = dict(self.slot, episode=2)
        self.client.resolve(s)
        self.assertNotIn("body", s)
        self.client.pins = {"series:Example": 42}
        self.client.resolve(s)
        with patch.object(manager, "DATA", lineup.DATA):
            db = manager.connect()
            self.addCleanup(db.close)
            cfg = dict(
                manager.DEFAULT,
                series="silo",
                channels=["a"],
                mapping={"series:Example": {"tmdb": 42}},
            )
            manager.save(db, "config", cfg)
            result = {"a": {"slots": [s]}}
            manager.run(db, result, cfg, int(time.time()))
            self.assertFalse(self.posts)
            connections.current["AUTO_REQUEST"] = "true"
            manager.run(db, result, cfg, int(time.time()))
            manager.run(db, result, cfg, int(time.time()))
        self.assertEqual(
            self.posts,
            [dict(media_type="series", title="Example", tmdb_id=42, seasons=[1])],
        )

    def test_feed(self):
        tv = ET.fromstring(
            '<tv><channel id="a"><display-name>A &amp; B</display-name></channel><programme channel="a" start="20261229190000 -0700" stop="20261230030000 +0000"><title>Example</title><episode-num system="xmltv_ns">0.1/5.</episode-num></programme></tv>'
        )
        now = lineup.stamp("20261230020000 +0000")
        schedule = lineup.parse(tv, now, {"a"})
        s = schedule["a"]["slots"][0]
        self.assertEqual((s["start"], s["season"], s["episode"]), (now, 1, 2))
        with patch.object(app, "snapshot", schedule):
            http = app.app.test_client()
            self.assertIn(b'tvg-id="a"', http.get("/channels.m3u").data)
            self.assertEqual(
                ET.fromstring(http.get("/guide.xml").data).findtext("programme/title"),
                "Off air",
            )
        tv.append(tv.find("programme"))
        with self.assertRaises(ValueError):
            lineup.parse(tv, now, {"a"})

    def test_pacific_channels_round_trip(self):
        selected = {
            "FXX.HD.(Pacific).us2",
            "HBO.(Pacific).us2",
            "Paramount+.with.Showtime.HD.(Pacific).us2",
        }
        selected.update({"a/b", "Fix.&.Foxi.de", "Channel HD"})
        unsafe = {'a"b', "a?b", "a#b", "a\nb", "a%2fb"}
        tv = ET.Element("tv")
        start = "20261230020000 +0000"
        for key in selected | unsafe | {"Unselected"}:
            channel = ET.SubElement(tv, "channel", id=key)
            ET.SubElement(channel, "display-name").text = key
            listing = ET.SubElement(
                tv, "programme", channel=key, start=start, stop="20261230030000 +0000"
            )
            ET.SubElement(listing, "title").text = "Example"
        schedule = lineup.parse(tv, lineup.stamp(start), selected | unsafe)
        self.assertEqual(set(schedule), selected)
        with patch.object(app, "snapshot", schedule):
            http = app.app.test_client()
            playlist = http.get("/channels.m3u").get_data(as_text=True)
            guide = ET.fromstring(http.get("/guide.xml").data)
            self.assertEqual({c.get("id") for c in guide.findall("channel")}, selected)
            self.assertEqual(
                {p.get("channel") for p in guide.findall("programme")}, selected
            )
            for key in selected:
                self.assertIn(f'tvg-id="{key}"', playlist)
                self.assertIn(f"/live/{lineup.channel_path(key)}.ts", playlist)
                self.assertEqual(app.channel_key(lineup.channel_path(key)), key)

    def test_traversal(self):
        self.assertIsNone(lineup.local_file([{"file_path": "/media/../../etc/passwd"}]))
