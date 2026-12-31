import gzip
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch
from xml.etree.ElementTree import fromstring

import integrations
import lineup
import manager

GUIDE = b"""<tv><channel id="A/B"><display-name>First</display-name></channel>
<programme channel="A/B" start="20260101000000 +0000" stop="20260101003008 +0000">
<title>Example</title><episode-num system="onscreen">S1 E2/6</episode-num></programme>
<programme channel="A/B" start="20260101003000 +0000" stop="20260103000000 +0000">
<title>More</title><episode-num system="SxxExx">S02E03</episode-num></programme></tv>"""


class GuideTests(TestCase):
    def setUp(self):
        self.now = lineup.stamp("20260101000000 +0000")
        self.path = Path(self.enterContext(TemporaryDirectory())) / "guide.xml"
        self.enterContext(patch.object(manager, "DATA", self.path.parent))
        self.enterContext(
            patch.object(integrations.time, "time", return_value=self.now)
        )

    def test_http_and_local_streams(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = GUIDE if self.path == "/plain" else gzip.compress(GUIDE)
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                if self.path == "/encoded":
                    self.send_header("Content-Encoding", "gzip")
                self.end_headers()
                self.wfile.write(body)

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for route in ("plain", "file.gz", "encoded"):
                    source = f"http://127.0.0.1:{server.server_port}/{route}"
                    result = integrations.guide_report(source)
                    self.assertEqual(result["complete"], 1)
                    self.assertEqual(result["identified"], 2)
                    self.assertEqual(result["adjusted"], 1)
            finally:
                server.shutdown()
                thread.join()
        self.path.write_bytes(gzip.compress(GUIDE))
        slots = lineup.parse(lineup.read_feed(str(self.path)), self.now, {"A/B"})[
            "A/B"
        ]["slots"]
        self.assertEqual(slots[0]["end"], slots[1]["start"])
        self.assertEqual([(s["season"], s["episode"]) for s in slots], [(1, 2), (2, 3)])
        with (
            patch.object(lineup, "LIMIT", 100),
            self.assertRaisesRegex(ValueError, "too large"),
        ):
            integrations.guide_report(str(self.path))

    def test_missing_channel_ids(self):
        self.path.write_bytes(GUIDE)
        result = integrations.guide_report(str(self.path), ["A/B", "old"])
        self.assertEqual(result["missing"], ["old"])
        self.assertIn("old", result["message"])
        self.assertTrue(result["warning"])

    def test_conflicts_and_unidentified(self):
        self.path.write_bytes(GUIDE.replace(b"003008", b"003101"))
        result = integrations.guide_report(str(self.path))
        self.assertEqual(result["conflicts"], 1)
        self.assertEqual(result["channels"], 0)
        with self.assertRaisesRegex(ValueError, "overlapping"):
            lineup.parse(fromstring(self.path.read_bytes()), self.now, {"A/B"})
        self.path.write_bytes(GUIDE.replace(b"S1 E2/6", b"E2").replace(b"S02E03", b""))
        result = integrations.guide_report(str(self.path))
        self.assertTrue(result["warning"])
        self.assertEqual(result["identified"], 0)
        self.assertEqual(result["complete"], 1)
