import os
import tempfile
import time
from contextlib import closing
from datetime import UTC, datetime
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest import TestCase
from unittest.mock import patch
from xml.etree.ElementTree import ParseError

import app
import broadcast
import connections
import feed
import integrations
import manager
import runtimes
from test_access import signed_in


def guide(title, now, ids=("a", "b")):
    def at(offset):
        return datetime.fromtimestamp(now + offset, UTC).strftime("%Y%m%d%H%M%S +0000")

    return (
        "<tv>"
        + "".join(
            f'<channel id="{i}"><display-name>{i} TV</display-name></channel>'
            for i in ids
        )
        + "".join(
            f'<programme channel="{i}" start="{at(-60)}" stop="{at(80 * 3600)}">'
            f"<title>{title}</title></programme>"
            for i in ids
        )
        + "</tv>"
    ).encode()


class FeedTests(TestCase):
    def setUp(self):
        self.addCleanup(connections.snapshot)
        self.enterContext(patch.object(connections, "current", {}))
        connections.snapshot()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(manager, "DATA", self.root))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.now = int(time.time())
        self.hits = 0
        self.reply = (200, {}, guide("First", self.now))
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                test.hits += 1
                status, headers, body = test.reply
                self.send_response(status)
                for item in headers.items():
                    self.send_header(*item)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.source = f"http://127.0.0.1:{server.server_port}/private-token.xml"
        connections.current["XMLTV"] = self.source

    def age(self, seconds):
        with closing(feed.connect()) as db, db:
            db.execute("UPDATE sources SET fetched=fetched-?", (seconds,))

    def title(self):
        return feed.load(self.source, self.now, {"a"}, 48)[0]["a"]["slots"][0]["title"]

    def test_reuses_recent_download(self):
        feed.ensure(self.source, 1800)
        feed.ensure(self.source, 1800)
        self.assertEqual(self.hits, 1)
        schedule, catalog = feed.load(self.source, self.now, {"b"}, 48)
        self.assertEqual(list(schedule), ["b"])
        self.assertEqual(catalog, {"a": "a TV", "b": "b TV"})
        self.age(1800)
        self.reply = (200, {}, guide("Second", self.now))
        feed.ensure(self.source, 1800)
        self.assertEqual((self.hits, self.title()), (2, "Second"))
        for path in self.root.glob("guide.db*"):
            self.assertNotIn(b"private-token", path.read_bytes())

    def test_incomplete_download_keeps_listings(self):
        feed.ensure(self.source, 1800)
        for body, error in (
            (guide("Broken", self.now)[:-40], ParseError),
            (b"<tv></tv>", ValueError),
        ):
            self.reply = (200, {}, body)
            with self.assertRaises(error):
                feed.ensure(self.source, 0)
            self.assertEqual(self.title(), "First")
            self.assertEqual(len(feed.survey(self.source, self.now)[1]), 2)

    def test_rate_limit_is_remembered(self):
        feed.ensure(self.source, 1800)
        self.reply = (429, {"Retry-After": "7200"}, b"")
        for _ in range(3):
            with self.assertRaises(feed.RateLimited) as caught:
                feed.ensure(self.source, 0)
            self.assertAlmostEqual(caught.exception.retry, self.now + 7200, delta=5)
            self.assertNotIn("private-token", str(caught.exception))
        self.assertEqual(self.hits, 2)
        self.assertEqual(self.title(), "First")
        with closing(feed.connect()) as db, db:
            db.execute("UPDATE sources SET retry=1")
        self.reply = (200, {}, guide("Second", self.now))
        feed.ensure(self.source, 0)
        self.assertEqual(self.title(), "Second")

    def test_retry_after(self):
        date = format_datetime(datetime.fromtimestamp(self.now + 900, UTC))
        self.assertEqual(feed.retry_at(date, self.now), self.now + 900)
        self.assertEqual(feed.retry_at(None, self.now), self.now + 3600)
        self.assertEqual(feed.retry_at("0", self.now), self.now + 60)
        self.assertEqual(feed.retry_at("9999999", self.now), self.now + 86400)

    def test_changed_local_file_is_reloaded(self):
        path = self.root / "local.xml"
        path.write_bytes(guide("First", self.now))
        connections.current["XMLTV"] = self.source = str(path)
        feed.ensure(self.source, 1800)
        path.write_bytes(guide("Changed", self.now))
        feed.ensure(self.source, 1800)
        self.assertEqual(self.title(), "Changed")

    def test_testing_another_source_keeps_the_saved_one(self):
        feed.ensure(self.source, 1800)
        for name in ("one", "two"):
            path = self.root / f"{name}.xml"
            path.write_bytes(guide(name, self.now))
            integrations.guide_report(str(path))
        self.assertEqual(self.title(), "First")
        with closing(feed.connect()) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM sources").fetchone()[0], 2
            )

    def refresh(self):
        """Run one full build with media matching, then stop at the wait."""
        for kind in ("Movies", "TVShows"):
            (self.root / "media" / kind).mkdir(parents=True, exist_ok=True)
        library = app.Library
        with (
            patch.object(
                app, "Library", lambda _, slots: library(self.root / "media", slots)
            ),
            patch.object(app.controls.wake, "wait", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            app.refresh()

    def test_silo_daily_substitutes_and_fills_before_resync(self):
        from test_broadcast import slot

        connections.current.update(MATCH_MODE="silo", AUTO_REQUEST="false")
        client = signed_in()
        self.enterContext(
            patch.multiple(
                app,
                snapshot={},
                catalog={},
                updated=0,
                problem="",
                notice="",
                DATA=self.root,
            )
        )
        resync = datetime.fromtimestamp(self.now + 7200, UTC).strftime("%H:%M")
        with closing(manager.connect()) as db:
            manager.save(
                db,
                "config",
                dict(
                    manager.DEFAULT, channels=["a"], timing="daily", resync_time=resync
                ),
            )
        # Only the first listing is an identified episode. The second needs a fill-in.
        missing = slot(self.now)
        unknown = slot(self.now + 1800, kind=None, status="Unmatched")
        channel = {"name": "FXX", "slots": [missing, unknown]}
        pool = []
        for n in (1, 2):
            path = self.root / f"{n}.mkv"
            path.write_bytes(b"clip")
            pool.append(
                slot(
                    path=str(path),
                    title="Other",
                    episode=n,
                    measured=1350,
                    genres={"comedy"},
                    root=self.root,
                    size=4,
                )
            )

        def resolve(item):
            if item["kind"]:
                item.update(status="Proposed", tmdb=42)

        with (
            patch.object(feed, "load", return_value=({"a": channel}, {"a": "FXX"})),
            patch.object(app.Silo, "resolve", side_effect=resolve),
            patch.object(app.catalog_pool, "load", return_value=pool) as load,
            patch.object(broadcast, "runtime", return_value=1350),
            patch.object(app.title_lookup, "scan"),
            patch.object(
                app.guide_sync,
                "enqueue",
                side_effect=lambda: self.assertIn("a", app.snapshot),
            ) as sync,
        ):
            self.refresh()
        sync.assert_called_once()
        self.assertFalse(app.problem)
        load.assert_called_once()
        self.assertTrue(load.call_args.kwargs["fill_gaps"])
        played = app.snapshot["a"]["slots"]
        self.assertEqual(played[0]["alternate"]["title"], "Other")
        self.assertTrue(played[1]["fill"])
        app.snapshot = {}
        self.assertGreater(app.restore(), 0)
        self.assertEqual(app.snapshot["a"]["slots"], played)
        self.assertLess(played[-1]["end"] - played[-1]["start"], 900)
        self.assertIn(b"editable=true", client.get("/").data)
        self.assertIn(b"<title>Other</title>", client.get("/guide.xml").data)
        with closing(manager.connect()) as db:
            proposals = manager.load(db, "report", {})["proposals"]
        self.assertEqual([p["title"] for p in proposals], ["Missing"])
        self.assertEqual(missing["status"], "Proposed")
        self.assertIsNone(missing["path"])

    def test_restart_during_rate_limit(self):
        integrations.restore()
        connections.current["XMLTV"] = self.source
        client = signed_in()
        for name, value in dict(
            snapshot={}, catalog={}, updated=0, problem="", notice="", DATA=self.root
        ).items():
            self.enterContext(patch.object(app, name, value))
        with closing(manager.connect()) as db:
            manager.save(db, "config", dict(manager.DEFAULT, channels=["a"]))
        self.refresh()
        self.assertEqual(list(app.snapshot), ["a"])
        with closing(manager.connect()) as db:
            self.assertTrue(manager.load(db, "report", {})["healthy"])
        # A restart or a settings change reuses the saved listings.
        app.snapshot = {}
        self.refresh()
        self.assertEqual(self.hits, 1)
        self.assertEqual(list(app.snapshot), ["a"])
        # An overdue download is refused. The guide stays up without cleanup.
        self.age(4000)
        self.reply = (429, {}, b"")
        app.snapshot = {}
        self.refresh()
        self.assertEqual(self.hits, 2)
        self.assertEqual(list(app.snapshot), ["a"])
        self.assertIn(b"Using saved listings", client.get("/").data)
        self.assertEqual(client.get("/channels.m3u").status_code, 200)
        state = client.get("/status.json").json
        self.assertFalse(state["building"])
        self.assertIn("HTTP 429 (rate limited)", state["error"])
        with closing(manager.connect()) as db:
            report = manager.load(db, "report", {})
            self.assertFalse(report["healthy"])
            self.assertFalse(report["scan_valid"])
            self.assertIn("429", report["problem"])


class RuntimeTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(manager, "DATA", self.root))
        self.paths = []
        for n in range(9):
            path = self.root / f"{n}.mkv"
            path.write_bytes(b"x" * (n + 1))
            self.paths.append(str(path))

    def test_saved_across_restarts_until_file_changes(self):
        seen = []
        with patch.object(broadcast, "_duration", side_effect=lambda p: 60.5) as probe:
            broadcast.measure(self.paths * 2, lambda *step: seen.append(step))
            self.assertEqual(probe.call_count, 9)
            self.assertEqual((seen[0], seen[-1]), ((0, 9), (9, 9)))
            with patch.object(runtimes, "location", None):
                self.assertEqual(broadcast.runtime(self.paths[0]), 60.5)
            self.assertEqual(probe.call_count, 9)
            Path(self.paths[0]).write_bytes(b"replaced")
            broadcast.runtime(self.paths[0])
            self.assertEqual(probe.call_count, 10)

    def test_failed_read_is_retried(self):
        with patch.object(broadcast, "_duration", side_effect=[ValueError, 30.0]):
            self.assertEqual(broadcast.runtime(self.paths[0]), 0)
            self.assertEqual(broadcast.runtime(self.paths[0]), 30)
