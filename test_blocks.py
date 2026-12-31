import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

import app
import blocks
import manager
from library import Library


class Blocks(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        (self.root / "Movies").mkdir()
        self.files = {}
        self.slots = []
        for n in range(1, 5):
            self.add("Example", n, 1320)
        self.add("Next", 1, 1320)
        self.source = {"a": dict(name="Network", slots=self.slots)}
        self.enterContext(
            patch.object(
                blocks.broadcast, "runtime", side_effect=lambda p: self.files.get(p, 0)
            )
        )

    def add(self, title, n, seconds, scheduled=True):
        p = self.root / "TVShows" / title / f"S01E{n:02d}.mkv"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"episode")
        self.files[str(p)] = seconds
        if scheduled:
            start = len(self.slots) * 1800
            self.slots.append(
                dict(
                    title=title,
                    season=1,
                    episode=n,
                    kind="series",
                    year=0,
                    start=start,
                    end=start + 1800,
                    path=str(p),
                    status="Ready",
                )
            )
        return str(p)

    def build(self, mode="bonus", previous=None, now=0, **extra):
        library = Library(self.root, self.slots)
        return blocks.schedule(
            self.source,
            library,
            dict(manager.DEFAULT, timing=mode, **extra),
            previous or {},
            now,
        )["a"]["slots"]

    def test_bonus_when_earned_and_export(self):
        self.add("Example", 5, 1320, False)
        slots = self.build()
        self.assertEqual([s["episode"] for s in slots], [1, 2, 3, 5, 4, 0, 1, 0])
        self.assertEqual(
            [s["start"] for s in slots], [0, 1320, 2640, 3960, 5280, 6600, 7200, 8520]
        )
        self.assertEqual(self.slots[3]["start"], 5400)
        self.assertEqual(len(self.slots), 5)
        with patch.object(
            app,
            "snapshot",
            {"a": dict(name="Network", slots=slots, filler="clips", clips=["x"])},
        ):
            xml = ET.fromstring(app.app.test_client().get("/guide.xml").data)
        programmes = xml.findall("programme")
        self.assertEqual(programmes[3].findtext("episode-num"), "0.4.")
        self.assertEqual(programmes[3].findtext("desc"), "Bonus episode")
        self.assertEqual(programmes[5].findtext("title"), "Off air")
        self.assertEqual(
            [(p.get("start"), p.get("stop")) for p in programmes],
            [(app.xmltime(s["start"]), app.xmltime(s["end"])) for s in slots],
        )

    def test_daily_local_boundary(self):
        base = int(
            datetime(2026, 7, 1, 22, 30, tzinfo=ZoneInfo("America/Denver")).timestamp()
        )
        for s in self.slots:
            s["start"] += base
            s["end"] += base
        self.slots[1]["title"] = "Second"
        slots = self.build("daily", resync_zone="America/Denver", resync_time="23:50")
        self.assertEqual(slots[1]["start"], base + 1320)
        self.assertEqual(slots[3]["end"], base + 5400)
        self.assertTrue(slots[3]["idle"])
        self.assertEqual(slots[4]["start"], base + 5400)
        self.assertEqual(slots[5]["start"], base + 5400 + 1320)

    def test_refresh_preserves_early_episode_and_bonus(self):
        self.add("Example", 5, 1320, False)
        old = self.build()
        for now in (1600, 3670, 4100, 5300, 6700):
            self.slots[:] = [s for s in self.slots if s["end"] > now]
            new = self.build(previous={"a": {"slots": old}}, now=now)
            self.assertEqual(new, [s for s in old if s["end"] > now])

    def test_no_repeats_fixed_and_compact(self):
        self.assertFalse(any(s.get("bonus") for s in self.build()))
        self.add("Example", 5, 1200, False)
        self.assertEqual(self.build("compact")[4]["start"], 5280)
        self.assertEqual(self.build("fixed")[2]["start"], 1800)

    def test_longer_cut_reserved_unknown_and_overrun_skipped(self):
        self.add("Example", 5, 1320, False)
        self.files[self.slots[3]["path"]] = 2100.1
        slots = self.build()
        self.assertFalse(any(s.get("bonus") for s in slots))
        self.assertEqual(slots[3]["end"] - slots[3]["start"], 2101)
        self.files[self.slots[4]["path"]] = 2000
        self.files[self.slots[0]["path"]] = 0
        slots = self.build()
        self.assertTrue(slots[-1]["idle"])
        self.assertTrue(slots[0]["idle"])

    def test_missing_slot_splits_group(self):
        self.slots[1].update(path=None, status="No file match")
        slots = self.build()
        self.assertEqual(slots[2], self.slots[1])
        self.assertEqual(slots[3]["start"], 3600)

    def test_daily_marathon_all_episodes_reserved(self):
        self.slots.pop()
        for n in range(5, 49):
            self.add("Example", n, 1320)
        slots = self.build("daily")
        self.assertEqual(sum(bool(s.get("bonus")) for s in slots), 17)
        self.assertEqual(slots[-1]["end"], 86400)
        self.assertLess(slots[-1]["end"] - slots[-1]["start"], 1320)
        aired = {}
        for s in slots[:-1]:
            self.assertEqual(s["end"] - s["start"], 1320)
            if s["path"] in aired:
                self.assertGreaterEqual(s["start"] - aired[s["path"]], 7200)
            aired[s["path"]] = s["end"]

    def test_daily_missing_movie_gap_and_refresh(self):
        Path(self.slots[1]["path"]).unlink()
        self.slots[1].update(path=None, status="Unmatched")
        self.slots[2].update(kind="movie", season=0, episode=0)
        self.slots[3]["start"] += 120
        old = self.build("daily")
        self.assertEqual([s["start"] for s in old], [0, 1320, 2640, 3960, 5280])
        self.assertEqual(old[1]["kind"], "movie")
        new = self.build("daily", previous={"a": {"slots": old}}, now=1600)
        self.assertEqual(new, old[1:])

    def fill_catalog(self, shows=5, count=8):
        folder = self.root / "TVShows"
        items = []
        for show in range(shows):
            for n in range(1, count + 1):
                path = folder / f"Library {show}" / f"S01E{n:02d}.mkv"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"episode")
                items.append(
                    dict(
                        title=f"Library {show}",
                        kind="series",
                        season=1,
                        episode=n,
                        year=2000,
                        path=str(path),
                        root=self.root,
                        size=7,
                        measured=1259,
                        rating="TV-PG",
                        genres={"comedy"},
                    )
                )
        return items

    def fill(self, mode, catalog, previous=None, now=0, rule="smart"):
        return blocks.schedule(
            self.source,
            Library(self.root, self.slots),
            dict(manager.DEFAULT, timing=mode),
            previous or {},
            now,
            catalog=catalog,
            rules={"a": rule},
        )

    def test_library_programs_fill_long_gaps(self):
        catalog = self.fill_catalog()
        for s in self.slots:
            s.update(genres=["comedy"], rating="TV-14")
        # Six hours where no listing has a file, including one without details.
        for n, s in enumerate(self.slots):
            s.update(start=n * 5400, end=(n + 1) * 5400, path=None, status="Unmatched")
        self.slots[2].update(kind="", genres=[])
        for mode in ("daily", "bonus"):
            built = self.fill(mode, catalog)
            slots = built["a"]["slots"]
            self.assertEqual((slots[0]["start"], slots[-1]["end"]), (0, 27000))
            for left, right in zip(slots, slots[1:]):
                self.assertEqual(left["end"], right["start"])
            gaps = [s["end"] - s["start"] for s in slots if not s["path"]]
            self.assertLess(max(gaps, default=0), 1260)
            filled = [s for s in slots if s["path"]]
            self.assertTrue(all(s["fill"] and s["bonus"] for s in filled))
            self.assertEqual(len({s["path"] for s in filled}), len(filled))
            self.assertEqual(len({s["title"] for s in filled[:5]}), 5)
            # A refresh keeps what is playing and what was already published.
            now = filled[2]["start"] + 60
            again = self.fill(mode, catalog, built, now)["a"]["slots"]
            self.assertEqual(
                [(s["start"], s["path"]) for s in again],
                [(s["start"], s["path"]) for s in slots if s["end"] > now],
            )
        for mode, rule in (("fixed", "smart"), ("compact", "smart"), ("daily", "off")):
            slots = self.fill(mode, catalog, rule=rule)["a"]["slots"]
            self.assertFalse(any(s["path"] for s in slots))

    def test_fill_skips_changed_files_and_scheduled_programs(self):
        catalog = self.fill_catalog(1, 3)
        for s in self.slots:
            s.update(genres=["comedy"], rating="TV-14")
        self.slots[2].update(path=None, status="No file match")
        self.slots[4].update(path=catalog[0]["path"])
        self.files[catalog[0]["path"]] = 1259
        Path(catalog[1]["path"]).write_bytes(b"replaced file")
        slots = self.fill("bonus", catalog)["a"]["slots"]
        self.assertEqual(
            [s["path"] for s in slots if s.get("fill")], [catalog[2]["path"]]
        )

    def test_daily_managed_bonus_and_new_import_during_idle(self):
        p = Path(self.add("Example", 8, 1320, False))
        st = p.stat()
        item = dict(
            path=str(p),
            title="Example",
            external=1,
            season=1,
            episode=8,
            size=st.st_size,
            identity=f"{st.st_dev}:{st.st_ino}:{st.st_mtime_ns}",
        )
        cfg = dict(manager.DEFAULT, timing="daily")
        old = blocks.schedule(self.source, None, cfg, {}, 0, [item])
        self.assertEqual(old["a"]["slots"][3]["episode"], 8)
        self.assertTrue(old["a"]["slots"][3]["bonus"])
        missing = dict(self.slots[0], path=None)
        idle = blocks.schedule({"a": {"slots": [missing]}}, None, cfg, {}, 0)
        new = blocks.schedule({"a": {"slots": self.slots[:1]}}, None, cfg, idle, 100)
        self.assertEqual(new["a"]["slots"][0]["start"], 100)
        self.assertEqual(new["a"]["slots"][0]["episode"], 1)
