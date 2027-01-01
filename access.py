"""Single-admin accounts and explicit reverse-proxy trust."""

import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import threading
import time
from collections import deque
from contextlib import closing
from datetime import timedelta
from ipaddress import ip_address, ip_network
from urllib.parse import urlsplit

from flask import abort, flash, g, redirect, render_template, request, session
from werkzeug.security import check_password_hash, generate_password_hash

import connections
import integrations
import manager

PUBLIC = {"static", "live", "playlist", "guide"}
failures = {}
lock = threading.Lock()


def restore_sessions(app):
    """Load the per-installation signing key after the initial settings migration."""
    with closing(manager.connect()) as db:
        db.execute("BEGIN IMMEDIATE")
        cipher = integrations.cipher()
        saved = manager.load(db, "session_signing_key", None)
        if not saved:
            saved = cipher.encrypt(secrets.token_bytes(32)).decode()
            manager.save(db, "session_signing_key", saved)
        app.secret_key = cipher.decrypt(saved.encode())


def session_digest():
    return hashlib.sha256(session.get("sid", "").encode()).hexdigest()


def local_user():
    if not session.get("sid"):
        return None
    with closing(manager.connect()) as db:
        row = db.execute(
            "SELECT username FROM local_sessions WHERE digest=? AND expires>?",
            (session_digest(), time.time()),
        ).fetchone()
        return row[0] if row else None


def mode():
    return connections.get("AUTH_MODE", "local")


def account():
    with closing(manager.connect()) as db:
        return manager.load(db, "account", None)


def items(key):
    return {v.strip() for v in connections.get(key, "").split(",") if v.strip()}


def proxy_matches(address):
    """Match the TCP peer only, never a forwarded address."""
    peer = ip_address(address)
    for allowed in items("TRUSTED_PROXIES"):
        try:
            if peer in ip_network(allowed):
                return True
        except ValueError:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", allowed):
                continue
            try:
                answers = socket.getaddrinfo(allowed, None, type=socket.SOCK_STREAM)
            except OSError:
                continue
            if any(ip_address(addr[4][0]) == peer for addr in answers):
                return True
    return False


def client():
    """Group sign-in attempts by network client, so one cannot lock out another."""
    address = request.remote_addr or ""
    try:
        if proxy_matches(address):
            # Only the configured proxy may name the client. It appends the last hop.
            forwarded = request.headers.get("X-Forwarded-For", "").split(",")[-1]
            address = str(ip_address(forwarded.strip()))
        peer = ip_address(address)
    except ValueError:
        return address
    if peer.version == 6:
        # One IPv6 host usually controls a whole /64.
        return str(ip_network((int(peer) >> 64 << 64, 64)).network_address)
    return str(peer)


def identity_header():
    # Older proxy configurations without this field required X-Forwarded-User.
    # Only an explicitly blank setting opts those installations into sharing.
    return connections.get(
        "PROXY_USER_HEADER", "X-Forwarded-User" if mode() == "proxy" else ""
    )


def trusted_user():
    if not proxy_matches(request.remote_addr):
        abort(403, "Untrusted reverse proxy.")
    header = identity_header()
    name = request.headers.get(header, "").strip() if header else ""
    if header and (not name or "," in name):
        if request.endpoint == "configure_login" and g.get("user"):
            abort(
                403,
                f"Replay expected one username in {header}. Check which header your proxy sends.",
            )
        abort(403, "The proxy must provide a single authenticated username.")
    users, groups = items("PROXY_USERS"), items("PROXY_GROUPS")
    if users and name not in users:
        abort(403, "The proxy username is outside the allowed usernames.")
    if groups:
        value = request.headers.get(
            connections.get("PROXY_GROUP_HEADER", "X-Forwarded-Groups"), ""
        )
        separator = connections.get("PROXY_GROUP_SEPARATOR", ",") or ","
        if not groups.intersection(part.strip() for part in value.split(separator)):
            abort(
                403,
                "The proxy supplied no matching group. Check the header, separator and allowed groups.",
            )
    return name or "Shared administrator"


def login(user, notice=None):
    session.clear()
    session.permanent = True
    if notice:
        flash(notice)
    sid = secrets.token_urlsafe()
    session.update(sid=sid, csrf=secrets.token_urlsafe())
    now = int(time.time())
    with closing(manager.connect()) as db, db:
        db.execute("DELETE FROM local_sessions WHERE expires<=?", (now,))
        db.execute(
            "INSERT INTO local_sessions VALUES(?,?,?)",
            (session_digest(), user, now + 43200),
        )
    return redirect("./", 303)


def register(app):
    base = urlsplit(os.getenv("BASE_URL", ""))
    app.config.update(
        SECRET_KEY=secrets.token_bytes(32),
        SESSION_COOKIE_NAME="replay_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SECURE=base.scheme == "https",
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_PATH=base.path.rstrip("/") or "/",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
        MAX_CONTENT_LENGTH=1024 * 1024,
    )

    @app.before_request
    def authorize():
        connections.snapshot()
        if request.endpoint in PUBLIC or request.endpoint is None:
            return
        if request.method == "POST":
            csrf = session.get("csrf")
            if not csrf or not hmac.compare_digest(
                csrf.encode(), request.form.get("csrf", "").encode()
            ):
                abort(403, "Session expired. Reload Replay and sign in again.")
        session.setdefault("csrf", secrets.token_urlsafe())
        if mode() == "proxy":
            g.user = trusted_user()
            if request.endpoint in ("signin", "logout", "account_page"):
                return redirect("./", 303)
        elif mode() == "local":
            user = local_user()
            if user:
                g.user = user
            elif request.endpoint != "signin":
                if request.method == "POST":
                    abort(403)
                return redirect((base.path.rstrip("/") or "") + "/login", 303)
        else:
            abort(503, "Unknown Replay authentication mode.")

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(409)
    def authentication_error(error):
        if request.endpoint != "configure_login":
            return error
        expired = error.code == 403 and not g.get("user") and mode() == "local"
        if request.accept_mimetypes.best == "application/json":
            return {"message": error.description, "expired": expired}, error.code
        return render_template(
            "auth-error.html", expired=expired, reason=error.description
        ), error.code

    @app.after_request
    def protect(response):
        if request.endpoint not in PUBLIC:
            response.headers.update(
                {
                    "Cache-Control": "no-store",
                    "X-Frame-Options": "DENY",
                    "Referrer-Policy": "no-referrer",
                    "X-Content-Type-Options": "nosniff",
                    "Content-Security-Policy": "frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
                }
            )
        return response

    @app.context_processor
    def identity():
        return dict(
            local_auth=mode() == "local",
            proxy_restricted=bool(items("PROXY_USERS") or items("PROXY_GROUPS")),
            proxy={k: connections.get(k, "") for k in integrations.AUTH_FIELDS}
            | {"PROXY_USER_HEADER": identity_header()},
        )

    @app.post("/authentication")
    def configure_login():
        target = request.form.get("mode")
        values = {
            k: request.form.get(k, "").strip()
            for k in integrations.AUTH_FIELDS
            if k != "AUTH_MODE"
        }
        if target == "local":
            # Keep saved proxy details inactive for a later verified switch.
            values = {k: connections.get(k, "") for k in integrations.AUTH_FIELDS}
            values["PROXY_USER_HEADER"] = identity_header()
        values["AUTH_MODE"] = target
        if target not in ("local", "proxy"):
            abort(400)
        record = None
        if target == "proxy":
            if not values["TRUSTED_PROXIES"]:
                abort(400, "Enter the address or DNS name of your reverse proxy.")
            header = r"[A-Za-z0-9][A-Za-z0-9-]*"
            if values["PROXY_USERS"] and not values["PROXY_USER_HEADER"]:
                abort(400, "Enter a username header to restrict access by username.")
            if values["PROXY_USER_HEADER"] and not re.fullmatch(
                header, values["PROXY_USER_HEADER"]
            ):
                abort(400, "Enter the header name your proxy uses for the username.")
            for key in ("PROXY_USERS", "PROXY_GROUPS"):
                if values[key] and not any(v.strip() for v in values[key].split(",")):
                    abort(400, "Enter a name or leave the access list empty.")
            if values["PROXY_GROUPS"] and not (
                re.fullmatch(header, values["PROXY_GROUP_HEADER"])
                and values["PROXY_GROUP_SEPARATOR"]
            ):
                abort(
                    400,
                    "Enter a group header and separator to restrict access by group.",
                )
            # Check the actual peer and this administrator's headers before committing.
            token = connections.view.set(values)
            try:
                trusted_user()
            finally:
                connections.view.reset(token)
        elif mode() == "proxy":
            existing = account()
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            if existing:
                if (
                    not check_password_hash(existing["hash"], password)
                    or existing["name"] != username
                ):
                    abort(
                        403,
                        "Local credentials failed verification. Proxy login is still enabled.",
                    )
            elif 0 < len(username) <= 64 and 12 <= len(password) <= 256:
                record = {"name": username, "hash": generate_password_hash(password)}
            else:
                abort(400, "Enter a username and a password of at least 12 characters.")
        else:
            return redirect("./settings#authentication", 303)
        try:
            integrations.save("authentication", values, account=record)
        except ValueError:
            abort(409, "Reload Settings before changing authentication.")
        session.clear()
        if target == "local":
            response = login(username, "Local sign-in enabled.")
            if request.accept_mimetypes.best == "application/json":
                return {"saved": True}
            return response
        flash("Trusted proxy sign-in saved.")
        if request.accept_mimetypes.best == "application/json":
            return {"saved": True}
        return redirect("./settings#authentication", 303)

    @app.route("/login", methods=["GET", "POST"])
    def signin():
        if g.get("user"):
            return redirect("./", 303)
        if request.method == "GET":
            return render_template("login.html", setup=not account())
        name = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        now = time.monotonic()
        source = client()
        with lock:
            for key in [k for k, v in failures.items() if v[-1] < now - 60]:
                del failures[key]
            attempts = failures.setdefault(source, deque())
            while attempts and attempts[0] < now - 60:
                attempts.popleft()
            if len(attempts) >= 10:
                abort(429, "Wait one minute before signing in again.")
            attempts.append(now)
            record = account()
            if record:
                if (
                    check_password_hash(record["hash"], password)
                    and name == record["name"]
                ):
                    failures.pop(source, None)
                    accepted = True
                else:
                    accepted = False
            else:
                if not (0 < len(name) <= 64 and 12 <= len(password) <= 256):
                    return render_template("login.html", setup=True, error=True), 400
                # Only the first submission can claim this installation, even
                # when two processes both saw an empty account.
                value = json.dumps(
                    {"name": name, "hash": generate_password_hash(password)}
                )
                with closing(manager.connect()) as db:
                    accepted = (
                        db.execute(
                            "INSERT INTO settings(name,value) VALUES('account',?) ON CONFLICT(name) DO NOTHING",
                            (value,),
                        ).rowcount
                        == 1
                    )
                    db.commit()
                if accepted:
                    failures.pop(source, None)
        if accepted:
            return login(name)
        return render_template("login.html", setup=False, error=True), 401

    @app.post("/logout")
    def logout():
        with closing(manager.connect()) as db, db:
            db.execute("DELETE FROM local_sessions WHERE digest=?", (session_digest(),))
        session.clear()
        return redirect((base.path.rstrip("/") or "") + "/login", 303)

    @app.route("/account", methods=["GET", "POST"])
    def account_page():
        if request.method == "GET":
            return render_template("login.html", change=True)
        new = request.form.get("password", "")
        with lock:
            record = account()
            if not 12 <= len(new) <= 256 or not check_password_hash(
                record["hash"], request.form.get("current", "")
            ):
                return render_template("login.html", change=True, error=True), 400
            with closing(manager.connect()) as db:
                db.execute("DELETE FROM local_sessions")
                manager.save(
                    db, "account", dict(name=g.user, hash=generate_password_hash(new))
                )
        return login(g.user, "Password changed.")
