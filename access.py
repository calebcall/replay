"""Single-admin accounts and explicit reverse-proxy trust."""

import hashlib
import hmac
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

from flask import abort, g, redirect, render_template, request, session
from werkzeug.security import check_password_hash, generate_password_hash

import connections
import manager

PUBLIC = {"static", "live", "playlist", "guide"}
failures = deque()
lock = threading.Lock()
logins = {}


def mode():
    return os.getenv("AUTH_MODE", "local")


def account():
    with closing(manager.connect()) as db:
        return manager.load(db, "account", None)


def setup_hash():
    if os.getenv("ADMIN_SHA256"):
        return os.environ["ADMIN_SHA256"]
    path = manager.DATA / "setup-key"
    if not path.exists():
        with os.fdopen(
            os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
        ) as f:
            f.write(secrets.token_urlsafe(32))
    return hashlib.sha256(path.read_bytes().strip()).hexdigest()


def items(key):
    return {v.strip() for v in os.getenv(key, "").split(",") if v.strip()}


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


def identity_header():
    return os.getenv("PROXY_USER_HEADER", "X-Forwarded-User")


def trusted_user():
    if not proxy_matches(request.remote_addr):
        abort(403, "Untrusted reverse proxy.")
    name = request.headers.get(identity_header(), "").strip()
    if not name or "," in name:
        abort(403, "The proxy must provide a single authenticated username.")
    users, groups = items("PROXY_USERS"), items("PROXY_GROUPS")
    if users and name not in users:
        abort(403)
    if groups:
        value = request.headers.get(
            os.getenv("PROXY_GROUP_HEADER", "X-Forwarded-Groups"), ""
        )
        separator = os.getenv("PROXY_GROUP_SEPARATOR", ",") or ","
        if not groups.intersection(part.strip() for part in value.split(separator)):
            abort(403)
    return name


def login(user):
    session.clear()
    session.permanent = True
    sid = secrets.token_urlsafe()
    session.update(sid=sid, csrf=secrets.token_urlsafe())
    with lock:
        now = time.monotonic()
        for key in list(logins):
            if logins[key][1] <= now:
                logins.pop(key)
        logins[sid] = (user, now + 43200)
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
            user, expires = logins.get(session.get("sid"), (None, 0))
            if user and expires > time.monotonic():
                g.user = user
            elif request.endpoint != "signin":
                if request.method == "POST":
                    abort(403)
                return redirect((base.path.rstrip("/") or "") + "/login", 303)
        else:
            abort(503, "Unknown Replay authentication mode.")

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
            identity_header=identity_header(),
            proxy_restricted=bool(items("PROXY_USERS") or items("PROXY_GROUPS")),
        )

    @app.route("/login", methods=["GET", "POST"])
    def signin():
        if g.get("user"):
            return redirect("./", 303)
        record = account()
        with lock:
            if not record:
                setup_hash()
        if request.method == "GET":
            return render_template("login.html", setup=not record)
        name = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        now = time.monotonic()
        with lock:
            while failures and failures[0] < now - 60:
                failures.popleft()
            if len(failures) >= 10:
                abort(429, "Wait one minute before signing in again.")
            failures.append(now)
            record = account()
            if record:
                if (
                    check_password_hash(record["hash"], password)
                    and name == record["name"]
                ):
                    failures.clear()
                    accepted = True
                else:
                    accepted = False
            else:
                key = request.form.get("setup_key", "")
                accepted = bool(
                    key
                    and hmac.compare_digest(
                        hashlib.sha256(key.encode()).hexdigest(), setup_hash()
                    )
                    and 0 < len(name) <= 64
                    and 12 <= len(password) <= 256
                )
                if accepted:
                    with closing(manager.connect()) as db:
                        manager.save(
                            db,
                            "account",
                            dict(name=name, hash=generate_password_hash(password)),
                        )
                    (manager.DATA / "setup-key").unlink(missing_ok=True)
                    failures.clear()
        if accepted:
            return login(name)
        return render_template("login.html", setup=not record, error=True), 401

    @app.post("/logout")
    def logout():
        with lock:
            logins.pop(session.get("sid"), None)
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
                manager.save(
                    db, "account", dict(name=g.user, hash=generate_password_hash(new))
                )
            logins.clear()
        return login(g.user)
