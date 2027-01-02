"""Read-only media links, including targets mounted outside the library."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from werkzeug.exceptions import NotFound

import app
import broadcast
import lineup
import media_paths
import providers
from library import Library, schedule_alternates
from test_broadcast import slot


class MediaLinks(TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.base / "media"
        self.fuse = self.base / "fuse"
        self.series = self.root / "TVShows" / "Example"
        self.movies = self.root / "Movies"
        for folder in (self.fuse, self.series, self.movies):
            folder.mkdir(parents=True)
        self.target = self.fuse / "release.mkv"
        self.target.write_bytes(b"video")
        self.link = self.series / "S02E01.mkv"
        self.link.symlink_to(self.target)
        self.enterContext(patch.object(lineup, "ROOT", self.root))
        self.enterContext(
            patch.dict(
                os.environ,
                MEDIA_ROOT=str(self.root),
                SILO_MEDIA_ROOT="/silo",
                SYMLINK_ROOTS=str(self.fuse),
            )
        )
        os.environ.pop("ALLOW_SYMLINKS", None)

    def silo(self):
        return lineup.local_file([dict(file_path="/silo/TVShows/Example/S02E01.mkv")])

    def episode(self):
        s = slot(title="Example")
        Library(self.root, [s]).resolve(s)
        return s

    def test_file_and_silo_matching_need_opt_in_and_mounted_target(self):
        self.assertIsNone(self.silo())
        self.assertIsNone(self.episode()["path"])
        os.environ["ALLOW_SYMLINKS"] = "true"
        for roots in (
            "",
            "/",
            "relative",
            str(self.fuse) + "-other",
            str(self.fuse) + "/..",
        ):
            with self.subTest(roots=roots), patch.dict(os.environ, SYMLINK_ROOTS=roots):
                self.assertIsNone(self.silo())
                self.assertEqual(self.episode()["status"], "Check mount")
        self.assertEqual(self.silo(), str(self.link))
        self.assertEqual(self.episode()["path"], str(self.link))
        self.target.unlink()
        self.assertIsNone(self.silo())
        self.assertEqual(self.episode()["status"], "Check mount")

    def test_directory_links_preserve_names_and_skip_cycles(self):
        os.environ.update(ALLOW_SYMLINKS="true", SYMLINK_ROOTS="")
        folder = self.root / "files"
        folder.mkdir()
        (folder / "loop").symlink_to(folder)
        (folder / "feature.mkv").write_bytes(b"film")
        movie = self.movies / "Example (2001)"
        movie.symlink_to(folder)
        item = slot(title="Example", kind="movie", year=2001)
        Library(self.root, [item]).resolve(item)
        self.assertEqual(item["path"], str(movie / "feature.mkv"))
        self.assertEqual(media_paths.readable(item["path"]), folder / "feature.mkv")
        self.assertRaises(
            providers.Hold,
            providers.title_folder,
            "/remote/Example (2001)",
            Path("/remote"),
            self.movies,
        )

    def test_substitutes_and_retargeted_link(self):
        os.environ.update(ALLOW_SYMLINKS="true")
        missing = slot(title="Example", episode=2)
        library = Library(self.root, [missing])
        schedule_alternates({"a": {"slots": [missing]}}, library, {"a": "series"})
        self.assertEqual(missing["alternate"]["path"], str(self.link))
        candidate = dict(path=str(self.link), root=self.series, size=5)
        self.assertTrue(broadcast.available(candidate))
        self.target.unlink()
        outside = self.base / "fuse-other.mkv"
        outside.write_bytes(b"video")
        self.target.symlink_to(outside)
        self.assertFalse(broadcast.available(candidate))
        with patch.object(broadcast, "_duration") as probe:
            self.assertEqual(broadcast.runtime(str(self.link)), 0)
            probe.assert_not_called()
        with (
            patch.object(app, "snapshot", {"a": {"slots": [missing]}}),
            patch.object(app, "encoder") as encode,
            app.app.test_request_context(),
        ):
            self.assertRaises(NotFound, app.preview, "a", 0)
            encode.assert_not_called()
