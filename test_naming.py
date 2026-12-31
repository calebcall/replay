"""Mounted library compatibility cases checked against Silo 878cd81."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from library import Library
from naming import episode


class NamingTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        for sub in ("Movies", "TVShows"):
            (self.root / sub).mkdir()

    def add(self, rel):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"video")
        return p

    def resolve(self, title="Example", season=2, number=3, year=0):
        slot = dict(
            title=title,
            kind="movie" if year else "series",
            year=year,
            season=season,
            episode=number,
            path=None,
        )
        Library(self.root, [slot]).resolve(slot)
        return slot

    def test_series(self):
        for path in (
            "Example (2020) {tvdb-123}/Season 02/Example.S02.E03.mkv",
            "Example/Example Season 2 Episode 3.mp4",
            "Example/Example.2x03.x265.avi",
            "Example/Example S2xE03.webm",
            "Example/Season 02/Ep 03 - Title.mkv",
            "Example/Season 02/Example [03].mkv",
            "Example/02/03.mkv",
            "Example/Staffel 2/03 - Title.m2ts",
            "Example/Series 2/Example - 03.mkv",
            "Example/2nd Season/Example.03.1080p.x265.mkv",
            "Example/Season 02/203.mkv",
            "Example/Season 02/2-03.mkv",
            "Example/Example.203.mkv",
            "Example.S02/E03.mkv",
            "Example/Season 01/Example S02E03.mkv",
            "Example.S02E03.mkv",
            "Example (2020) [tvdbid-123].S02E03.mkv",
        ):
            with (
                self.subTest(path=path),
                TemporaryDirectory() as tmp,
                patch.object(self, "root", Path(tmp)),
            ):
                (self.root / "Movies").mkdir()
                p = self.add("TVShows/" + path)
                self.assertEqual(self.resolve()["path"], str(p))

    def test_compact_context(self):
        self.assertEqual(episode("301", 3)[:2], (3, 1))
        self.assertEqual(episode("301", 21)[:2], (21, 301))
        self.assertEqual(episode("Example.S2025E12345")[:2], (2025, 12345))

    def test_reject_ambiguous_numbers(self):
        for stem in (
            "S02E03E04",
            "S02E03-E04",
            "S02E03-04",
            "2x03-04",
            "S02E03.S02E04",
            "S02E03+S02E04",
            "03-04",
            "S02E123456",
            "1920x1080",
            "16x9",
            "2026-03-01",
            "Example.2026_03_01",
            "Example.1080p.x265",
            "Example (2020)",
            "Example S00E03",
        ):
            with self.subTest(stem=stem):
                self.assertIsNone(episode(stem, 2))
        self.assertIsNone(episode("Example - 03"))

    def test_avoid_extras_regions_and_collisions(self):
        for path in (
            "Example/Trailers/S02E03.mkv",
            "Example/Season 2/Extras/03.mkv",
            "Example/Example.S02E03.sample.mkv",
            "Example/Example.S02E03.iso",
        ):
            self.add("TVShows/" + path)
        self.assertEqual(self.resolve()["status"], "No file match")
        self.add("TVShows/Example/Episodes/Example 2x03.mkv")
        self.assertEqual(self.resolve()["status"], "Ready")
        self.add("TVShows/Example (2024)/Example.S02E03.mkv")
        self.assertEqual(self.resolve()["status"], "Ambiguous")

    def test_regional_alias_requires_a_single_show(self):
        p = self.add("TVShows/Example (US)/Example (US) S02E03.mkv")
        self.assertEqual(self.resolve()["path"], str(p))
        self.assertEqual(self.resolve("Example (UK)")["status"], "No file match")
        self.add("TVShows/Example (UK)/Example (UK) S02E03.mkv")
        self.assertEqual(self.resolve()["status"], "Ambiguous")
        self.assertEqual(self.resolve("Example (US)")["path"], str(p))

    def test_movies(self):
        for path, title, year in (
            ("Example.2020.1080p.mkv", "Example", 2020),
            (
                "Blade Runner 2049 (2017)/Blade.Runner.2049.2017.mkv",
                "Blade Runner 2049",
                2017,
            ),
            ("2001.A.Space.Odyssey.1968.2160p.mp4", "2001 A Space Odyssey", 1968),
            ("Arrival/Arrival (2016) [tmdb-329865].mkv", "Arrival", 2016),
            ("Alien (1979) {imdb-tt0078748}/1080p/Alien.mkv", "Alien", 1979),
        ):
            p = self.add("Movies/" + path)
            self.assertEqual(self.resolve(title, year=year)["path"], str(p))
        self.add("Movies/Alien (1979) {imdb-tt0078748}/Trailers/preview.mkv")
        self.assertEqual(self.resolve("Alien", year=1979)["status"], "Ready")
        self.add("Movies/Alien (1979) {imdb-tt0078748}/4K/Alien.mkv")
        self.assertEqual(self.resolve("Alien", year=1979)["status"], "Ambiguous")
