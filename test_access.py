import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import access
import app
import connections
import manager


def token(client):
    with client.session_transaction() as s:
        return s["csrf"]


def signed_in():
    client = app.app.test_client()
    client.get("/login")
    response = client.post(
        "/login",
        data=dict(
            username="admin",
            password="test password 123",
            csrf=token(client),
        ),
    )
    assert response.status_code == 303
    return client


class AccessTests(TestCase):
    def setUp(self):
        self.addCleanup(connections.snapshot)
        self.enterContext(patch.object(connections, "current", {}))
        connections.snapshot()
        self.enterContext(
            patch.object(
                manager, "DATA", Path(self.enterContext(tempfile.TemporaryDirectory()))
            )
        )
        self.enterContext(
            patch.dict(
                connections.current,
                AUTH_MODE="local",
            )
        )
        self.client = app.app.test_client()
        access.failures.clear()

    def test_failed_sign_ins_from_one_address_do_not_lock_out_another(self):
        good = dict(username="admin", password="correct horse battery")
        owner = app.app.test_client()
        owner.get("/login")
        with owner.session_transaction() as state:
            good["csrf"] = state["csrf"]
        self.assertEqual(owner.post("/login", data=good).status_code, 303)
        owner = app.app.test_client()
        owner.get("/login")
        with owner.session_transaction() as state:
            good["csrf"] = state["csrf"]
        other = {"REMOTE_ADDR": "10.9.9.9"}
        self.client.get("/login", environ_overrides=other)
        with self.client.session_transaction() as state:
            bad = dict(username="x", password="y", csrf=state["csrf"])
        codes = [
            self.client.post("/login", data=bad, environ_overrides=other).status_code
            for _ in range(11)
        ]
        self.assertEqual(codes, [401] * 10 + [429])
        # A forged header from an untrusted peer does not move it to a new bucket.
        forged = self.client.post(
            "/login",
            data=bad,
            environ_overrides=other,
            headers={"X-Forwarded-For": "10.1.1.1"},
        )
        self.assertEqual(forged.status_code, 429)
        self.assertEqual(owner.post("/login", data=good).status_code, 303)

    def test_sign_in_limit_uses_the_client_named_by_a_trusted_proxy(self):
        with patch.dict(connections.current, TRUSTED_PROXIES="10.0.0.1"):
            connections.snapshot()
            proxy = {"REMOTE_ADDR": "10.0.0.1"}
            self.client.get("/login", environ_overrides=proxy)
            with self.client.session_transaction() as state:
                bad = dict(username="x", password="y", csrf=state["csrf"])

            def attempt(address):
                return self.client.post(
                    "/login",
                    data=bad,
                    environ_overrides=proxy,
                    headers={"X-Forwarded-For": "203.0.113.5, " + address},
                ).status_code

            for _ in range(10):
                attempt("198.51.100.7")
            self.assertEqual(attempt("198.51.100.7"), 429)
            self.assertNotEqual(attempt("198.51.100.8"), 429)
            # IPv6 clients share a limit across their /64.
            for _ in range(10):
                attempt("2001:db8:1:2::1")
            self.assertEqual(attempt("2001:db8:1:2:ffff::9"), 429)

    def test_gate(self):
        for url in (
            "/",
            "/requests",
            "/settings",
            "/providers",
            "/manage",
            "/catalog.json",
            "/coverage.json",
        ):
            self.assertEqual(self.client.get(url).status_code, 303, url)
        self.assertEqual(
            self.client.post("/manage", data={"password": "secret"}).status_code, 403
        )
        self.client.get("/login")
        data = dict(
            username="me",
            password="short",
            csrf=token(self.client),
        )
        self.assertEqual(self.client.post("/login", data=data).status_code, 400)
        c = signed_in()
        self.assertNotIn(b"Management key", c.get("/settings").data)
        self.assertEqual(
            c.post(
                "/account",
                data=dict(
                    current="test password 123",
                    password="replacement password",
                    csrf=token(c),
                ),
            ).status_code,
            303,
        )
        self.assertEqual(c.post("/logout", data=dict(csrf=token(c))).status_code, 303)
        self.assertEqual(c.get("/requests").status_code, 303)
        self.assertEqual(
            self.client.post(
                "/login",
                data=dict(data, username="admin", password="replacement password"),
            ).status_code,
            303,
        )

    def test_first_admin_cannot_be_replaced_by_stale_setup(self):
        page = self.client.get("/login")
        self.assertIn(b"Create administrator", page.data)
        self.assertNotIn(b"setup_key", page.data)
        data = dict(username="other", password="another password")
        self.assertEqual(self.client.post("/login", data=data).status_code, 403)
        data.update(csrf=token(self.client))
        signed_in()
        # Simulate a competing process creating the account after our read.
        with patch.object(access, "account", return_value=None):
            self.assertEqual(self.client.post("/login", data=data).status_code, 401)
        self.assertEqual(access.account()["name"], "admin")
        self.assertNotIn(b"Create administrator", self.client.get("/login").data)
        self.assertEqual(self.client.post("/login", data=data).status_code, 401)
        self.assertEqual(self.client.get("/settings").status_code, 303)

    def test_proxy(self):
        with patch.dict(
            connections.current,
            AUTH_MODE="proxy",
            TRUSTED_PROXIES="127.0.0.1",
            PROXY_USERS="owner",
        ):
            headers = {"X-Forwarded-User": "owner"}
            self.assertEqual(self.client.get("/settings").status_code, 403)
            self.assertEqual(
                self.client.get(
                    "/settings",
                    headers=headers,
                    environ_overrides={"REMOTE_ADDR": "10.0.1.2"},
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.get("/settings", headers=headers).status_code, 200
            )
            self.assertEqual(
                self.client.post("/manage", headers=headers).status_code, 403
            )

    def test_proxy_delegation_and_optional_groups(self):
        with (
            patch.dict(
                connections.current,
                AUTH_MODE="proxy",
                TRUSTED_PROXIES="gateway",
                PROXY_USER_HEADER="Remote-User",
                PROXY_USERS="",
                PROXY_GROUPS="",
            ),
            patch(
                "access.socket.getaddrinfo",
                return_value=[(None, None, None, None, ("127.0.0.1", 0))],
            ),
        ):
            headers = {"Remote-User": "new-user"}
            self.assertEqual(
                self.client.get("/settings", headers=headers).status_code, 200
            )
            connections.current.update(
                PROXY_GROUPS="admins",
                PROXY_GROUP_HEADER="Remote-Groups",
                PROXY_GROUP_SEPARATOR="|",
            )
            self.assertEqual(
                self.client.get("/settings", headers=headers).status_code, 403
            )
            headers["Remote-Groups"] = "staff|admins"
            self.assertEqual(
                self.client.get("/settings", headers=headers).status_code, 200
            )
            connections.current["TRUSTED_PROXIES"] = ""
            self.assertEqual(
                self.client.get("/settings", headers=headers).status_code, 403
            )

    def test_preferences_follow_identity(self):
        with patch.dict(
            connections.current,
            AUTH_MODE="proxy",
            TRUSTED_PROXIES="127.0.0.1",
            PROXY_USER_HEADER="Remote-User",
            PROXY_USERS="",
            PROXY_GROUPS="",
        ):
            headers = {"Remote-User": "alice"}
            self.client.get("/", headers=headers)

            def save(field, value, **extra):
                return self.client.post(
                    "/preferences",
                    headers=headers,
                    data=dict(
                        field=field, value=value, csrf=token(self.client), **extra
                    ),
                ).status_code

            self.assertEqual(
                self.client.post("/preferences", headers=headers).status_code, 403
            )
            self.assertEqual(save("accent", "bogus"), 400)
            self.assertEqual(save("accent", "Blue"), 303)
            self.assertEqual(save("compact", "true"), 204)
            self.assertEqual(save("favorite", "true", channel="abc"), 204)
            other = app.app.test_client()
            for url in ("/", "/settings", "/requests", "/providers"):
                self.assertIn(
                    b"--accent: #60a5fa;", other.get(url, headers=headers).data
                )
                self.assertNotIn(
                    b"--accent: #60a5fa;",
                    other.get(url, headers={"Remote-User": "bob"}).data,
                )
            self.assertIn(
                b'class="scroll compact"', other.get("/", headers=headers).data
            )
            self.assertNotIn(
                b'class="scroll compact"',
                other.get("/", headers={"Remote-User": "bob"}).data,
            )
            with manager.connect() as db:
                self.assertEqual(
                    manager.load(db, "preferences:proxy:alice", {})["favorites"],
                    ["abc"],
                )
        self.assertNotIn(b"--accent: #60a5fa;", signed_in().get("/").data)
