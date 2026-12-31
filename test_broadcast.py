from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from xml.etree import ElementTree

import app
import broadcast
import filler
import lineup
from library import playback, schedule_alternates


def slot(start=0, path=None, **kwargs):
    item = dict(
        title="Missing",
        kind="series",
        season=2,
        episode=1,
        year=2001,
        start=start,
        end=start + 1800,
        genres=["sitcom"],
        rating="TV-PG",
        path=path,
        status="Ready" if path else "No file match",
    )
    return dict(item, **kwargs)


class BroadcastTests(TestCase):
    def test_feed(self):
        root = ElementTree.fromstring(
            """<tv><channel id="a"/><programme channel="a" start="19700101000000" stop="19700101003000"><category>Series</category><category>Sitcom</category><rating><value>TV-PG</value></rating></programme></tv>"""
        )
        item = lineup.parse(root, 0, ["a"])["a"]["slots"][0]
        self.assertEqual(item["genres"], ["sitcom"])
        self.assertEqual(broadcast.rating(item), 2)

    @patch("broadcast.runtime", return_value=1350)
    def test_smart(self, probe):
        slots = [slot(), slot(1800), slot(3600, "soon"), slot(5400, status="Ambiguous")]
        source = [
            slot(path="wrong", genres=["action"]),
            slot(path="adult", rating="TV14"),
            slot(path="movie", kind="movie"),
            slot(path="ok", title="Local"),
            slot(path="far", title="Classic", year=1970),
        ]
        channels = {"a": {"slots": slots}, "b": {"slots": source}}
        schedule_alternates(channels, SimpleNamespace(files={}), {"a": "smart"})
        self.assertEqual(
            [playback(s)["path"] for s in slots], ["ok", "far", "soon", None]
        )
        self.assertIsNone(slots[0]["path"])
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(slots[0]["alternate"]["reason"], "Shared genre · Sitcom")

    @patch("broadcast.runtime", return_value=1350)
    def test_silo_request_states_without_a_filename_index(self, probe):
        for status in (
            "Requested",
            "Active request",
            "Proposed",
            "Check mount",
            "Unmatched",
        ):
            with self.subTest(status=status):
                missing = slot(status=status)
                other = slot(path="available", title="Alternative")
                channels = {"a": {"slots": [missing]}, "b": {"slots": [other]}}
                schedule_alternates(channels, None, {"a": "off"})
                self.assertNotIn("alternate", missing)
                schedule_alternates(channels, None, {})
                self.assertEqual(missing["status"], status)
                self.assertIsNone(missing["path"])
                self.assertEqual(
                    playback(missing)["path"],
                    None if status in ("Check mount", "Unmatched") else "available",
                )

    def test_runtime_and_season(self):
        items = [slot(path=str(i), season=i) for i in range(1, 4)]

        def pick(length):
            return broadcast.smart_choice(
                slot(),
                items,
                [],
                set(),
                None,
                {"1": 1550, "2": length, "3": 1801},
                None,
            )

        self.assertEqual(pick(1250)["season"], 2)
        for length in (0, 1079, 1801):
            self.assertEqual(pick(length)["season"], 1)

    @patch("broadcast.runtime", return_value=1350)
    def test_use_fresh_episodes_before_repeating_after_cooldown(self, probe):
        slots = [slot(i * 1800) for i in range(12)]
        source = [slot(path=str(i), episode=i, title="Other") for i in range(1, 8)]
        channels = {"a": {"slots": slots}, "b": {"slots": source}}
        schedule_alternates(channels, SimpleNamespace(files={}), {"a": "smart"})
        self.assertEqual(
            [playback(s)["episode"] for s in slots],
            [1, 2, 3, 4, 5, 6, 7, 1, 2, 3, 4, 5],
        )

    def test_overlay(self):
        now = slot(path="video", title="Test%':,[]")
        later = slot(1800, alternate=slot(path="other", title="Actual"))
        ch = dict(name="Station", slots=[now, later])
        self.assertEqual(app.presentation(ch, now), "")
        ch["branding"] = "full"
        overlay = app.presentation(ch, now)
        self.assertIn("Actual", overlay)
        self.assertNotIn("Missing", overlay)
        self.assertNotIn("%", overlay)
        self.assertIn("lt(t,6)", overlay)

    def test_break(self):
        ch = dict(
            clips=["long", "one", "two"], lengths={"one": 5, "two": 7, "long": 90}
        )
        self.assertEqual(filler.next_clip(ch, 0, 14, set()), "one")
        self.assertEqual(filler.next_clip(ch, 0, 8, {"one"}), "two")
        self.assertIsNone(filler.next_clip(ch, 0, 7, {"one"}))
        self.assertIsNone(filler.next_clip(ch, 0, 30, {"one", "two"}))
