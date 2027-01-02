import json
import tempfile
import threading
import time
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import connections
import manager
import providers
import title_lookup
from test_access import signed_in, token


class TitleTests(TestCase):
    def setUp(self):
        self.addCleanup(connections.snapshot)
        self.enterContext(
            patch.object(
                connections,
                "current",
                dict(SONARR_KEY="secret", RADARR_KEY="secret", AUTO_REQUEST="true"),
            )
        )
        connections.snapshot()
        self.enterContext(
            patch.object(
                manager, "DATA", Path(self.enterContext(tempfile.TemporaryDirectory()))
            )
        )
        self.db = manager.connect()
        self.addCleanup(self.db.close)
        self.client = signed_in()
        self.cfg = dict(
            manager.DEFAULT, channels=["a", "b"], series="sonarr", movie="radarr"
        )
        manager.save(self.db, "config", self.cfg)
        self.now = int(time.time())
        self.slot = dict(
            title="Example",
            kind="series",
            season=2,
            episode=3,
            year=2024,
            start=self.now,
            end=self.now + 3600,
            status="No file match",
            path=None,
        )
        self.movie = dict(self.slot, kind="movie", season=0, episode=0, title="Film")
        self.search = self.enterContext(patch.object(providers, "api"))
        self.submit = self.enterContext(
            patch.object(providers, "submit", return_value=42)
        )
        self.refresh()

    def refresh(self):
        slots = [self.slot, dict(self.slot, episode=4), self.movie]
        manager.run(self.db, {"a": {"slots": slots}}, self.cfg, self.now)
        self.jobs = manager.load(self.db, "report", {})["proposals"]

    def data(self, i=0):
        return dict(key=self.jobs[i]["key"], csrf=token(self.client))

    def test_automatic_without_approval(self):
        self.search.side_effect = [
            [dict(title="EXAMPLE", tvdbId=7, year=2012)],
            [
                dict(title="Film", year=1981, tmdbId=1),
                dict(title="Film", year=2024, tmdbId=2),
            ],
        ]
        cancel = threading.Event()
        with patch.object(cancel, "wait"):
            title_lookup.scan(self.db, self.jobs, cancel)
            title_lookup.scan(self.db, self.jobs, cancel)
        self.assertEqual(self.search.call_count, 2)
        self.assertEqual(self.search.call_args_list[0].kwargs["term"], "Example")
        self.assertEqual(title_lookup.selected(self.db, self.jobs[1])["id"], 7)
        self.assertEqual(title_lookup.selected(self.db, self.jobs[2])["id"], 2)
        self.search.side_effect = [
            [
                dict(
                    title="EXAMPLE", tvdbId=7, year=2012, seasons=[dict(seasonNumber=2)]
                )
            ],
            [dict(title="Film", year=2024, tmdbId=2)],
        ]
        manager.automatic(self.db, self.cfg, self.now, self.jobs)
        manager.automatic(self.db, self.cfg, self.now, self.jobs)
        self.assertEqual(
            [
                (c.args[0]["external"], c.args[0]["episode"])
                for c in self.submit.call_args_list
            ],
            [(7, 3), (7, 4), (2, 0)],
        )
        self.assertEqual(manager.settings(self.db)["mapping"], {})
        self.assertNotIn(b"Approved titles", self.client.get("/settings").data)

    def test_incompatible_season_existing_series_and_ambiguous_movie(self):
        hit = dict(title="Example", tvdbId=7, year=1995, seasons=[dict(seasonNumber=1)])
        self.search.return_value = [hit]
        title_lookup.lookup(self.db, self.jobs[0])
        self.search.return_value = [
            dict(title="Film", year=2024, tmdbId=i) for i in (1, 2)
        ]
        title_lookup.lookup(self.db, self.jobs[2])
        self.search.return_value = [hit]
        self.refresh()
        hit.update(id=51, seasons=[dict(seasonNumber=2)])
        self.refresh()
        report = manager.load(self.db, "report", {})
        self.assertEqual(
            report["request_results"],
            {"already in provider and protected": 2, "unmatched": 1},
        )
        self.submit.assert_not_called()
        self.assertFalse(self.db.execute("SELECT 1 FROM jobs").fetchone())

    def test_automatic_requires_enabled_valid_scan_and_respects_limit(self):
        hit = dict(title="Example", tvdbId=7, seasons=[dict(seasonNumber=2)])
        self.search.return_value = [hit]
        title_lookup.lookup(self.db, self.jobs[0])
        with patch.dict(connections.current, AUTO_REQUEST="false"):
            self.refresh()
        manager.run(
            self.db, {"a": {"slots": [self.slot]}}, self.cfg, self.now, valid=False
        )
        self.submit.assert_not_called()
        self.cfg["daily"] = 1
        manager.save(self.db, "config", self.cfg)
        self.refresh()
        self.submit.assert_called_once()

    def test_manual_request_during_lookup_prevents_duplicate(self):
        hit = dict(title="Example", tvdbId=7, seasons=[dict(seasonNumber=2)])
        self.search.return_value = [hit]
        j = self.jobs[0]
        title_lookup.lookup(self.db, j)

        def concurrent_request(*args, **kwargs):
            manager.submit_proposals(self.db, self.cfg, self.now, [dict(j, external=7)])
            return [hit]

        self.search.side_effect = concurrent_request
        manager.automatic(self.db, self.cfg, self.now, [j])
        self.submit.assert_called_once()
        self.assertFalse(self.db.in_transaction)

    def test_silo_uses_resolved_requestable_season(self):
        j = dict(self.jobs[0], provider="silo", episode=0)
        with patch.object(providers, "Silo") as silo:
            silo.return_value.resolve.side_effect = lambda slot: slot.update(
                status="Proposed", tmdb=123
            )
            self.assertEqual(title_lookup.automatic_id(self.db, j, {}), 123)
            self.assertEqual(silo.return_value.resolve.call_args.args[0]["episode"], 3)

    def test_seerr_movie_requires_unique_year_and_availability(self):
        j = dict(self.jobs[2], provider="seerr")
        hits = [
            dict(mediaType="movie", id=i, title="Film", releaseDate="2024-01-01")
            for i in (1, 2)
        ]
        self.search.return_value = dict(results=hits, totalPages=1)
        self.assertIsNone(title_lookup.automatic_id(self.db, j, {}))
        self.search.side_effect = [dict(results=hits[:1], totalPages=1), hits[0]]
        self.assertEqual(title_lookup.automatic_id(self.db, j, {}), 1)

    def test_full_title_beats_regional_editions_and_spinoffs(self):
        self.slot.update(title="Impractical Jokers", season=12, episode=5)
        self.refresh()
        self.search.return_value = [
            dict(title="Impractical Jokers (UK)", tvdbId=1),
            dict(title="Impractical Jokers (QC)", tvdbId=2),
            dict(title="Impractical Jokers: Dinner Party", tvdbId=3),
            dict(title="Impractical Jokers", tvdbId=4, year=2011, network="TBS"),
            dict(title="Aussie Jokers", tvdbId=5),
        ]
        result = self.client.post("/match", data=self.data()).json
        self.assertEqual(result["match"]["id"], 4)
        self.assertEqual(result["choices"], [result["match"]])
        alternate = self.client.post(
            "/match", data=dict(self.data(), term="Impractical Jokers (UK)")
        ).json
        self.assertEqual([c["id"] for c in alternate["choices"]], [1])
        self.assertEqual(alternate["match"]["id"], 4)
        self.client.post("/match", data=dict(self.data(), choice=1))
        again = self.client.post(
            "/match", data=dict(self.data(), term=self.slot["title"])
        ).json
        self.assertEqual(again["match"]["id"], 1)
        self.submit.assert_not_called()

    def test_cached_friends_results_are_reconsidered_without_search(self):
        self.slot.update(title="Friends", season=6, episode=18)
        self.refresh()
        results = [
            dict(id=i, title=t)
            for i, t in enumerate(
                ["Friends (2021)", "Friends (1979)", "LEGO Friends", "Friends"], 1
            )
        ]
        results[-1].update(year=1994, network="NBC")
        self.db.execute(
            "INSERT INTO title_matches(provider,label,results,updated) VALUES(?,?,?,?)",
            ("sonarr", self.jobs[0]["label"], json.dumps(results), self.now),
        )
        self.db.commit()
        for i in (0, 1):
            result = self.client.post("/match", data=self.data(i)).json
            self.assertEqual(result["match"], results[-1])
            self.assertEqual(result["choices"], [results[-1]])
        self.search.assert_not_called()
        self.submit.assert_not_called()

    def test_search_again_keeps_only_exact_cheers(self):
        self.slot.update(title="Cheers", season=1, episode=12)
        self.refresh()
        self.search.return_value = [
            dict(title="Cheers", tvdbId=1, year=1982, network="NBC"),
            dict(title="Cheer", tvdbId=2),
            dict(title="Cheers (España)", tvdbId=3),
            dict(title="Cheers to Me", tvdbId=4),
        ]
        result = self.client.post("/match", data=dict(self.data(), term="Cheers")).json
        self.assertEqual(result["match"]["year"], 1982)
        self.assertEqual(result["choices"], [result["match"]])
        self.submit.assert_not_called()

    def test_manual_choice_and_request(self):
        self.search.return_value = [
            dict(title="Example (UK)", tvdbId=6),
            dict(title="Example", tvdbId=7, year=1997),
            dict(title="Example", tvdbId=8, year=2009),
        ]
        result = self.client.post("/match", data=self.data()).json
        self.assertIsNone(result["match"])
        self.assertEqual(len(result["choices"]), 2)
        self.assertEqual(
            self.client.post("/match", data=dict(self.data(), choice=99)).status_code,
            409,
        )
        self.assertEqual(
            self.client.post("/match", data=dict(self.data(), choice=8)).json["match"][
                "id"
            ],
            8,
        )
        self.assertEqual(
            self.client.post("/match", data=self.data(1)).json["match"]["year"], 2009
        )
        self.submit.assert_not_called()
        data = dict(csrf=token(self.client), once=self.jobs[1]["key"], provider_id=8)
        self.search.return_value = [dict(title="Example", tvdbId=8, year=2009)]
        self.assertEqual(
            self.client.post("/manage", data=dict(data, provider_id=7)).status_code, 409
        )
        self.assertEqual(self.client.post("/manage", data=data).status_code, 303)
        self.submit.assert_called_once()
        self.assertEqual(self.submit.call_args.args[0]["episode"], 4)
        self.assertEqual(manager.settings(self.db)["mapping"], {})

    def test_empty_and_failed_scan(self):
        self.search.return_value = []
        self.assertEqual(
            self.client.post("/match", data=self.data()).json["choices"], []
        )
        self.assertEqual(
            self.client.post("/match", data=dict(self.data(), csrf="")).status_code, 403
        )
        self.search.return_value = [dict(title="Sample", year=2024, tmdbId=2)]
        self.client.post("/match", data=dict(self.data(2), term="Sample"))
        self.assertEqual(self.search.call_args.kwargs["term"], "Sample")
        self.assertIsNone(title_lookup.selected(self.db, self.jobs[2]))
        report = manager.load(self.db, "report", {})
        manager.save(self.db, "report", dict(report, scan_valid=False))
        with self.assertRaises(providers.Hold):
            manager.request_once(self.db, self.jobs[2]["key"], 2)
        self.submit.assert_not_called()

    def test_silo_unavailable(self):
        self.assertIn(b'value="silo" disabled', self.client.get("/settings").data)
        connections.current.update(
            SILO_KEY="key", SILO_URL="http://server", MATCH_MODE="silo"
        )
        self.assertNotIn(b'value="silo" disabled', self.client.get("/settings").data)
        self.assertEqual(
            self.client.post(
                "/providers",
                data=dict(csrf=token(self.client), provider="silo", action="remove"),
            ).status_code,
            409,
        )
