from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from library import Library, coverage


class LibraryTests(TestCase):
    def test_file_coverage(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            tv = root / "TVShows" / "Example (2020)" / "Season 1"
            tv.mkdir(parents=True)
            (tv / "Example - S01E02.mkv").write_bytes(b"video")
            movie = root / "Movies" / "Sample Film (1998)"
            movie.mkdir(parents=True)
            (movie / "Feature.mkv").write_bytes(b"movie")
            slots = [
                dict(title="Example", kind="series", season=1, episode=2),
                dict(title="Example", kind="series", season=1, episode=3),
                dict(title="Sample Film", kind="movie", year=1998),
            ]
            library = Library(root, slots)
            for i, slot in enumerate(slots):
                slot.update(start=i * 60, end=i * 60 + 60, path=None)
                library.resolve(slot)
            self.assertEqual(
                [s["status"] for s in slots], ["Ready", "No file match", "Ready"]
            )
            report = coverage({"sample": {"slots": slots}}, 10)[0]
            self.assertEqual(report["matched"], 2)
            self.assertEqual(report["matched_seconds"], 110)
            self.assertEqual(report["seconds"], 170)

    def test_playback_substitutes_keep_original_schedule(self):
        from library import schedule_alternates, playback
        from manager import plan, DEFAULT

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            tv = root / "TVShows" / "Example"
            tv.mkdir(parents=True)
            (root / "Movies").mkdir()
            (tv / "Example S01E01.mkv").write_bytes(b"clip")
            slots = [
                dict(
                    title=title,
                    kind="series",
                    season=1,
                    episode=i + 1,
                    year=0,
                    start=i * 1800,
                    end=(i + 1) * 1800,
                    path=None,
                )
                for i, title in enumerate(["Example", "Example", "Another show"])
            ]
            lib = Library(root, slots)
            for slot in slots:
                lib.resolve(slot)
            lineup = {"sample": {"slots": slots}}
            schedule_alternates(lineup, lib, {"sample": "off"})
            self.assertIsNone(playback(slots[1])["path"])
            schedule_alternates(lineup, lib, {"sample": "series"})
            self.assertEqual(playback(slots[1])["episode"], 1)
            self.assertIsNone(playback(slots[2])["path"])
            schedule_alternates(lineup, lib, {"sample": "channel"})
            self.assertEqual(playback(slots[2])["title"], "Example")
            self.assertEqual(coverage(lineup, 0)[0]["matched"], 1)
            self.assertEqual(len(plan(slots, DEFAULT)), 2)
            slots[1]["path"] = "imported.mkv"
            self.assertEqual(playback(slots[1])["path"], "imported.mkv")
