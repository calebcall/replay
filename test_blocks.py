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
                self.files[str(path)] = 1260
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

    def test_resync_follows_original_show_across_different_substitutes(self):
        alts = [
            dict(
                title=f"Alt {i}",
                season=1,
                episode=1,
                year=2020,
                path=self.add(f"Alt {i}", 1, 1320, False),
            )
            for i in range(4)
        ]
        # Four slots of the same original show with four different substitutes,
        # followed by a new original show that happens to use the same substitute.
        for s, alt in zip(self.slots[:4], alts):
            s.update(
                title="Original",
                path=None,
                status="No file match",
                genres=["comedy"],
                rating="TV-14",
                alternate=alt,
            )
        self.slots[4].update(
            title="Different",
            path=None,
            status="No file match",
            genres=["comedy"],
            rating="TV-14",
            alternate=dict(
                title="Alt 3",
                season=1,
                episode=2,
                year=2020,
                path=self.add("Alt 3", 2, 1320, False),
            ),
        )
        for mode in ("compact", "bonus"):
            slots = self.build(mode)
            self.assertEqual(
                [s["start"] for s in slots],
                [0, 1320, 2640, 3960, 5280, 7200, 8520],
            )
            self.assertEqual(
                [bool(s.get("idle")) for s in slots],
                [False, False, False, False, True, False, True],
            )
            self.assertEqual(slots[4]["end"], 7200)
            self.assertEqual(slots[5]["title"], "Different")

        # In bonus mode with a Smart catalog, the tail of the series block gets
        # a Fill-in instead of a long gap, and refreshes keep the timeline.
        catalog = self.fill_catalog(2, 2)
        built = self.fill("bonus", catalog)
        slots = built["a"]["slots"]
        self.assertEqual(
            [s["start"] for s in slots],
            [0, 1320, 2640, 3960, 5280, 6540, 7200, 8520],
        )
        self.assertTrue(slots[4]["fill"] and slots[4]["bonus"])
        self.assertTrue(slots[5]["idle"])
        self.assertEqual(slots[6]["title"], "Different")
        for now in (1500, 4200, 5500, 6700):
            again = self.fill("bonus", catalog, built, now)["a"]["slots"]
            self.assertEqual(again, [s for s in slots if s["end"] > now])

    def test_refresh_during_substituted_bonus_keeps_original_block(self):
        # Slot 2 substitutes with Example (which has an unused bonus episode);
        # slots 0, 1, 3 substitute with different series under the same show.
        pool_alt = dict(
            title="Example",
            season=1,
            episode=1,
            year=0,
            path=self.slots[0]["path"],
        )
        self.add("Example", 5, 1320, False)
        other_alts = [
            dict(
                title=f"Other {i}",
                season=1,
                episode=1,
                year=2020,
                path=self.add(f"Other {i}", 1, 1320, False),
            )
            for i in range(3)
        ]
        # Keep one Example slot later in the guide so Library indexes Example.
        self.slots[4]["title"] = "Example"
        for idx, alt in zip(
            (0, 1, 2, 3), (other_alts[0], other_alts[1], pool_alt, other_alts[2])
        ):
            self.slots[idx].update(
                title="Marathon",
                path=None,
                status="No file match",
                alternate=alt,
            )
        old = self.build("bonus")
        self.assertEqual(
            [s["start"] for s in old],
            [0, 1320, 2640, 3960, 5280, 6600, 7200, 8520],
        )
        self.assertTrue(old[3]["bonus"])
        self.assertEqual(old[3]["title"], "Example")
        self.assertEqual(old[4]["title"], "Marathon")
        for now in (1600, 3670, 4100, 5300, 6700):
            new = self.build("bonus", previous={"a": {"slots": old}}, now=now)
            self.assertEqual(new, [s for s in old if s["end"] > now])

    def movie(self, room):
        movie = self.root / "Movies" / "Feature (2020).mkv"
        movie.write_bytes(b"movie")
        self.files[str(movie)] = 5400
        self.slots[:] = [
            dict(
                title="Feature",
                kind="movie",
                season=0,
                episode=0,
                year=2020,
                start=0,
                end=5400 + room,
                genres=["comedy"],
                rating="TV-14",
                path=str(movie),
                status="Ready",
            )
        ]

    def test_movie_tail_fits_two_episodes_before_next_start(self):
        self.movie(2763)
        catalog = self.fill_catalog(1, 3)
        for item, seconds in zip(catalog, [2400, 1402, 1361]):
            item["measured"] = seconds - 1
            self.files[item["path"]] = seconds
        self.slots.append(dict(self.slots[0], title="Next", start=8163, end=13563))
        built = self.fill("bonus", catalog)
        slots = built["a"]["slots"]
        self.assertEqual([s["start"] for s in slots], [0, 5400, 6802, 8163])
        self.assertEqual([s["episode"] for s in slots if s.get("fill")], [2, 3])
        self.assertEqual(slots[2]["end"], slots[3]["start"])
        self.assertEqual(slots[3]["title"], "Next")
        for now in (30, 5460, 6900):
            again = self.fill("bonus", catalog, built, now)["a"]["slots"]
            self.assertEqual(again, [s for s in slots if s["end"] > now])
        with patch.object(app, "snapshot", built):
            xml = ET.fromstring(app.app.test_client().get("/guide.xml").data)
        self.assertEqual(
            [p.findtext("desc") for p in xml.findall("programme")],
            [None, "Fill-in program", "Fill-in program", None],
        )

    def test_movie_tail_respects_modes_and_smart_rule(self):
        self.movie(1800)
        catalog = self.fill_catalog(1, 2)
        slots = self.fill("bonus", catalog)["a"]["slots"]
        self.assertTrue(slots[1]["fill"])
        self.assertEqual((slots[2]["start"], slots[2]["end"]), (6660, 7200))
        for mode, rule in (
            ("fixed", "smart"),
            ("compact", "smart"),
            ("bonus", "series"),
            ("bonus", "off"),
        ):
            self.assertFalse(
                any(
                    s.get("fill")
                    for s in self.fill(mode, catalog, rule=rule)["a"]["slots"]
                )
            )

    def test_movie_tail_rechecks_runtime_and_never_repeats_one_file(self):
        self.movie(2520)
        catalog = self.fill_catalog(1, 2)
        self.files[catalog[0]["path"]] = 1260.5
        slots = self.fill("bonus", catalog)["a"]["slots"]
        self.assertEqual(sum(bool(s.get("fill")) for s in slots), 1)
        self.assertTrue(slots[-1]["idle"])
        self.assertEqual(slots[-1]["end"], 7920)
        self.files[catalog[0]["path"]] = 0
        slots = self.fill("bonus", catalog)["a"]["slots"]
        self.assertEqual(
            [s["path"] for s in slots if s.get("fill")], [catalog[1]["path"]]
        )

    def test_movie_tail_compares_single_and_unrelated_pairs(self):
        self.movie(2520)
        catalog = self.fill_catalog(3, 1)
        catalog[0]["measured"] = 2519
        self.files[catalog[0]["path"]] = 2520

        def chosen():
            return [
                s["path"]
                for s in self.fill("bonus", catalog)["a"]["slots"]
                if s.get("fill")
            ]

        self.assertEqual(chosen(), [catalog[0]["path"]])
        catalog[0]["measured"] = 2399
        self.files[catalog[0]["path"]] = 2400
        self.assertCountEqual(chosen(), [c["path"] for c in catalog[1:]])

    def test_oversized_movie_replaced_without_delaying_next_program(self):
        self.movie(0)
        self.slots[0]["end"] = 1800
        self.slots.append(dict(self.slots[0], start=1800, end=7200))
        catalog = self.fill_catalog(1, 1)
        built = self.fill("bonus", catalog)
        slots = built["a"]["slots"]
        self.assertEqual(
            [(s["start"], s["end"]) for s in slots],
            [(0, 1260), (1260, 1800), (1800, 7200)],
        )
        self.assertTrue(slots[0]["fill"])
        self.assertTrue(slots[1]["idle"])
        self.assertEqual(slots[2]["title"], "Feature")
        self.assertEqual(self.fill("bonus", catalog, built, 60)["a"]["slots"], slots)
        self.assertEqual(self.slots[0]["title"], "Feature")
