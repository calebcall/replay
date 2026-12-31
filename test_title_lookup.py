import tempfile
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
        self.client = signed_in("secret")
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
        with patch.object(title_lookup.pending, "wait"):
            title_lookup.scan(self.db, self.jobs)
            title_lookup.scan(self.db, self.jobs)
        self.assertEqual(self.search.call_count, 2)
        self.assertEqual(self.search.call_args_list[0].kwargs["term"], "Example")
        self.assertEqual(title_lookup.selected(self.db, self.jobs[1])["id"], 7)
        self.assertEqual(title_lookup.selected(self.db, self.jobs[2])["id"], 2)
        self.refresh()
        self.submit.assert_not_called()
        self.assertEqual(manager.settings(self.db)["mapping"], {})
        self.assertIn("Sonarr · Matched".encode(), self.client.get("/requests").data)
        self.assertIn(b'data-field="tvdb"', self.client.get("/settings").data)

    def test_manual_choice_and_request(self):
        self.search.return_value = [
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
