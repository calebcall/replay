"""Immutable per-request and per-refresh views of encrypted application settings."""

from contextvars import ContextVar

current = {}
view = ContextVar("provider_view", default=None)


def snapshot():
    view.set(current)


def stale():
    return view.get() is not None and view.get() is not current


def get(key, default=None):
    settings = view.get()
    return (current if settings is None else settings).get(key, default)
