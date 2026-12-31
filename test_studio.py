import hashlib
import os
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from xml.etree import ElementTree as ET

import app
import manager
import studio


class Studio(TestCase):
    def setUp(self):
        scratch = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(scratch)
        for obj, name in [(manager, "DATA"), (studio, "DATA"), (studio, "ROOT")]:
            self.enterContext(patch.object(obj, name, root))
        self.enterContext(
            patch.dict(os.environ, ADMIN_SHA256=hashlib.sha256(b"secret").hexdigest())
        )
        self.enterContext(patch.object(app, "source_channels", {}))
        self.enterContext(patch.object(app, "snapshot", {}))
        self.enterContext(patch.object(app, "active_hours", 1))
        self.http = app.app.test_client()
        self.ref = "TVShows/Example/Example.S01E02.mp4"
        self.video = root / self.ref
        self.video.parent.mkdir(parents=True)
        self.video.write_bytes(b"fixture")
        self.data = dict(
            action="save",
            name="My TV",
            refs=[self.ref],
            enabled=True,
            gap=30,
            shuffle=False,
            fill="ident",
        )

    def post(self, **kwargs):
        return self.http.post(
            "/studio", json=kwargs, headers={"X-Rewind-Key": "secret"}
        )

    def test_permissions_and_paths(self):
        self.assertEqual(self.http.get("/studio").status_code, 200)
        self.assertEqual(
            self.http.post("/studio", json={"action": "list"}).status_code, 403
        )
        self.assertEqual(
            self.post(
                action="probe", ref="Movies/../TVShows/Example/Example.S01E02.mp4"
            ).status_code,
            400,
        )
        link = self.video.parent / "Link.S01E01.mp4"
        link.symlink_to(self.video)
        self.assertEqual(
            self.post(action="probe", ref="TVShows/Example/" + link.name).status_code,
            400,
        )
        self.assertEqual(
            len(self.post(action="browse", ref="TVShows/Example").json["items"]), 1
        )

    def test_publish_breaks_draft_and_delete(self):
        with patch.object(studio.subprocess, "run") as probe:
            probe.return_value.stdout = "0\n121.25\n"
            saved = self.post(**self.data).json
            key = saved["key"]
            self.assertEqual(self.post(**self.data).status_code, 409)
            self.assertNotIn(key, app.source_channels)
            self.assertIn(key.encode(), self.http.get("/channels.m3u").data)
            root = ET.fromstring(self.http.get("/guide.xml").data)
            p = root.findall("programme")
            self.assertEqual(p[0].findtext("title"), "Example")
            self.assertEqual(p[1].findtext("title"), "Station ID")
            self.assertEqual(p[0].get("stop"), p[1].get("start"))
            self.assertEqual(p[1].get("stop"), p[2].get("start"))
            self.assertNotIn(self.ref.encode(), self.http.get("/").data)
            spec = saved["settings"]["channels"][key]
            view = studio.programme(spec, spec["anchor"] + 152 * 10 + 5, 1)
            self.assertEqual(view["slots"][0]["start"], spec["anchor"] + 152 * 10)
            draft = self.post(**dict(self.data, key=key, enabled=False, version=1))
            self.assertEqual(draft.status_code, 200)
            self.assertNotIn(key, app.snapshot)
            self.assertEqual(probe.call_count, 1)
            self.assertEqual(
                self.post(action="delete", key=key, version=2).status_code, 200
            )
            self.assertTrue(self.video.exists())

    def test_filler_fails_closed(self):
        source = {"a": {"name": "Station", "slots": []}}
        state = {"fill": {"a": "clips"}, "clips": ["Filler/missing.mp4"]}
        result = studio.compose(source, state, 0, 1)
        self.assertEqual(app.break_title(result["a"]), "Station ID")
        self.assertNotIn("filler", source["a"])
