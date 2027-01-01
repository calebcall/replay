import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import connections
import guide_sync as sync
import manager


def response(body, status=200):
    return Mock(status_code=status, json=lambda: body)


class GuideSyncTests(unittest.TestCase):
    def setUp(self):
        self.values = dict(
            SILO_URL="http://silo",
            SILO_KEY="secret",
            PROFILE_ID="abc",
        )
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(manager, "DATA", root))
        self.db = manager.connect()
        self.addCleanup(self.db.close)
        manager.save(self.db, "config", {"silo_guide": "epg-2"})
        self.addCleanup(connections.snapshot)
        self.enterContext(patch.object(connections, "current", self.values))
        connections.snapshot()
        self.enterContext(patch.object(sync, "pending", threading.Event()))
        self.enterContext(patch.object(sync, "last", None))
        self.get = self.enterContext(patch.object(requests, "get"))
        self.post = self.enterContext(patch.object(requests, "post"))
        self.enterContext(patch.object(sync.time, "sleep"))
        self.guides = response(
            {
                "items": [
                    {"id": "epg-1", "name": "Another", "enabled": True},
                    {"id": "epg-2", "name": "My channels", "enabled": True},
                ]
            }
        )
        self.job = dict(
            id="my-job",
            kind="guide_refresh",
            target_id="epg-2",
            terminal=False,
            state="queued",
        )
        self.post.return_value = response(self.job, 202)
        self.done = dict(
            self.job,
            terminal=True,
            state="succeeded",
            publish={"programs": 108, "channels": 1, "capped": 0},
        )

    def test_follow_job_and_report_actual_publication(self):
        self.get.side_effect = [self.guides, response(self.job), response(self.done)]
        state, message = sync.refresh(self.values, "epg-2")
        self.assertEqual(state, "success")
        self.assertIn("108 listings on 1 channel", message)
        self.assertEqual(
            self.post.call_args.args,
            ("http://silo/api/v2/admin/tv/guide-sources/epg-2/refresh",),
        )
        self.assertFalse(self.post.call_args.kwargs["allow_redirects"])
        self.assertEqual(
            self.get.call_args.args, ("http://silo/api/v2/admin/tv/jobs/my-job",)
        )
        self.assertEqual(self.get.call_args.kwargs["headers"]["X-Profile-Id"], "abc")

    def test_no_guide_or_stale_settings(self):
        manager.save(self.db, "config", {})
        sync.enqueue()
        self.assertIsNone(sync.status())
        self.assertFalse(sync.pending.is_set())
        manager.save(self.db, "config", {"silo_guide": "epg-2"})
        with patch.dict(self.values, SILO_KEY="  "):
            sync.enqueue()
            self.assertIsNone(sync.status())
            self.assertFalse(sync.pending.is_set())
        with patch.object(connections, "current", self.values.copy()):
            sync.enqueue()
        self.assertFalse(sync.pending.is_set())
        sync.enqueue()
        self.assertEqual(sync.status()["state"], "busy")

    def test_never_force_or_report_a_held_failed_or_empty_job_as_published(self):
        for change in [
            dict(held={"code": "shrank"}),
            dict(state="failed"),
            dict(publish={"programs": 0, "channels": 0}),
            dict(target_id="epg-1"),
            dict(kind="source_refresh"),
        ]:
            with self.subTest(change=change):
                self.get.side_effect = [
                    self.guides,
                    response(dict(self.done, **change)),
                ]
                with self.assertRaises(sync.SyncError):
                    sync.refresh(self.values, "epg-2")
        self.assertEqual(self.post.call_count, 5)

    def test_disabled_and_unauthorized_sources_are_not_refreshed(self):
        for reply in [
            response({"items": [{"id": "epg-2", "name": "old", "enabled": False}]}),
            response({"error": "secret"}, 403),
            response({}, 302),
        ]:
            self.get.return_value = reply
            with self.assertRaises(sync.SyncError) as raised:
                sync.refresh(self.values, "epg-2")
            self.assertNotIn("secret", str(raised.exception))
        self.post.assert_not_called()

    def test_background_failure_does_not_block_the_next_guide(self):
        self.get.side_effect = [requests.Timeout(), self.guides, response(self.done)]
        with (
            patch.object(sync.pending, "wait", side_effect=[True, True, False]),
            self.assertLogs(level="WARNING"),
        ):
            sync.run()
        self.assertEqual(sync.status()["state"], "success")
        self.post.assert_called_once()
