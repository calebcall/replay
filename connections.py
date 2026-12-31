"""Immutable per-request and per-refresh views of provider settings."""

import os
from contextvars import ContextVar

current = {}
view = ContextVar("provider_view", default=None)


def snapshot():
    view.set(current)


def get(key, default=None):
    settings = view.get()
    return (current if settings is None else settings).get(
        key, os.environ.get(key, default)
    )
