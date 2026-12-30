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
