import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import broadcast
import catalog_pool
import manager
import providers
from library import schedule_alternates
from test_broadcast import slot


class CatalogPoolTests(TestCase):
    def setUp(self):
        self.local = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.roots = Path("/remote"), self.local
        self.enterContext(patch.object(providers, "roots", return_value=self.roots))
        self.enterContext(patch.object(providers, "is_shared", return_value=True))
        self.api = self.enterContext(patch.object(providers, "api"))
        self.enterContext(patch.object(manager, "DATA", self.local))
        self.target = slot()
        self.feed = {"a": {"slots": [self.target]}}
        self.rules = {"a": "smart"}
        self.file = dict(
            path="/remote/file.mkv", size=4, mediaInfo={"runTime": "21:40"}
        )
        (self.local / "file.mkv").write_bytes(b"data")
        self.base = dict(
            id=1,
            title="Off guide",
            year=2000,
            certification="TV-PG",
            genres=["Comedy"],
            statistics={"episodeFileCount": 1},
        )
        self.episode = dict(
            hasFile=True,
            episodeFileId=7,
            episodeFile=self.file,
            seasonNumber=1,
            episodeNumber=2,
            airDate="2002-01-01",
        )

    def serve(self, series=(), movies=(), episodes=()):
        routes = {"/series": series, "/movie": movies, "/episode": episodes}
        self.api.side_effect = lambda provider, method, route, **_: list(routes[route])

    def requested(self, route):
        return sum(c.args[2] == route for c in self.api.call_args_list)

    def test_guide_genre_names(self):
        cartoon = dict(slot(), genres=["animated", "sitcom"], rating="TV-14")
        item = dict(slot(), genres={"animation", "comedy"}, rating="TV-14")
        self.assertEqual(
            broadcast.shared_genres(cartoon, item), {"animation", "comedy"}
        )
        self.assertFalse(broadcast.shared_genres(slot(rating="TV-14"), item))

    def test_off_guide(self):
        self.serve(series=[self.base], episodes=[self.episode])
        pool = catalog_pool.load(self.feed, self.rules)
        self.assertEqual(pool[0]["year"], 2002)
        self.assertEqual({c.args[1] for c in self.api.call_args_list}, {"GET"})
        # An unchanged series is not downloaded again.
        self.assertEqual(catalog_pool.load(self.feed, {}), pool)
        self.assertEqual(self.requested("/episode"), 1)
        self.base["statistics"]["episodeFileCount"] = 2
        catalog_pool.load(self.feed, {})
        self.assertEqual(self.requested("/episode"), 2)
        schedule_alternates(
            self.feed, SimpleNamespace(files={}), self.rules, catalog=pool
        )
        self.assertIsNone(self.target["path"])
        self.assertEqual(self.target["alternate"]["title"], "Off guide")
        self.assertEqual(self.target["alternate"]["runtime"], 1300)

    def test_movie(self):
        self.target.update(kind="movie", genres=["comedy"], end=7200)
        self.file["mediaInfo"]["runTime"] = "1:42:00"
        self.serve(
            movies=[
                dict(self.base, certification="PG", hasFile=True, movieFile=self.file)
            ]
        )
        pool = catalog_pool.load(self.feed, self.rules)
        self.assertEqual(pool[0]["measured"], 6120)
        self.assertEqual(self.api.call_args.args, ("radarr", "GET", "/movie"))

    def test_skip_ineligible(self):
        self.serve(
            series=[
                self.base,
                dict(self.base, certification="TV-MA"),
                dict(self.base, genres=["Animation", "Comedy"]),
            ],
            episodes=[
                self.episode,
                dict(self.episode, episodeNumber=3),
                dict(self.episode, episodeFileId=8, seasonNumber=0),
            ],
        )
        self.assertEqual(catalog_pool.load(self.feed, self.rules), [])
        self.assertEqual(self.requested("/episode"), 1)

    def test_paths(self):
        for path in ["/else/x.mkv", "/remote/../x.mkv", "/remote/x.iso"]:
            self.assertIsNone(
                catalog_pool.candidate({}, dict(self.file, path=path), self.roots)
            )
        entry = catalog_pool.candidate({}, self.file, self.roots)
        self.assertTrue(broadcast.available(entry))
        (self.local / "file.mkv").write_bytes(b"changed")
        self.assertFalse(broadcast.available(entry))
        (self.local / "link.mkv").symlink_to(self.local / "file.mkv")
        self.assertFalse(
            broadcast.available(dict(entry, path=str(self.local / "link.mkv"), size=7))
        )

    def test_no_lookup_and_outage(self):
        self.assertEqual(catalog_pool.load(self.feed, {"a": "off"}), [])
        self.api.assert_not_called()
        self.api.side_effect = providers.Hold("offline")
        with self.assertLogs(level="WARNING"):
            self.assertEqual(catalog_pool.load(self.feed, self.rules), [])

    def test_playable_listings_still_need_fillers(self):
        self.serve(series=[self.base], episodes=[self.episode])
        self.target["path"] = "/media/feature.mkv"
        self.assertEqual(catalog_pool.load(self.feed, self.rules), [])
        self.api.assert_not_called()
        pool = catalog_pool.load(self.feed, self.rules, fill_gaps=True)
        self.assertEqual([s["title"] for s in pool], ["Off guide"])
