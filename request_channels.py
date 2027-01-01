"""Channel selection for automatic requests only. Never narrow the published guide."""

from urllib.parse import quote

import requests

import connections
from lineup import Silo

ERRORS = (requests.RequestException, KeyError, TypeError, ValueError, AttributeError)


def playlists(client):
    return {
        row["id"]: row
        for row in client.get("/admin/tv/sources")["items"]
        if row["kind"] == "playlist"
    }


def playlist_ids(client, source):
    if not connections.get("SILO_URL") or not connections.get("SILO_KEY"):
        raise ValueError
    if playlists(client)[source]["enabled"] is not True or source in (".", ".."):
        raise ValueError
    route = f"/admin/tv/sources/{quote(source, safe='')}/channels"
    present = set()
    enabled = set()
    seen = set()
    count = 0
    params = {"limit": 1000}
    while True:
        result = client.get(route, **params)
        if not seen:
            expected = result.get("matching")
        count += len(result["items"])
        for row in result["items"]:
            if row["present"] is True and row.get("guide_id"):
                present.add(row["guide_id"])
                if row["enabled"] is True:
                    enabled.add(row["guide_id"])
        page = result["page"]
        if page["has_more"] is False:
            if expected is not None and count != expected:
                raise ValueError
            return present, enabled
        cursor = page["next_cursor"]
        if not cursor or cursor in seen:
            raise ValueError
        seen.add(cursor)
        params["cursor"] = cursor


def selection(cfg, client=None):
    channels = set(cfg["channels"])
    source = cfg.get("silo_source")
    if not source:
        # On upgrade, retain only the lineup already saved before the first edit.
        return channels.intersection(cfg.get("request_channels", channels)), ""
    try:
        present, enabled = playlist_ids(client or Silo(), source)
        if channels and not channels.intersection(present):
            return set(), (
                "Silo is connected, but the selected playlist has no matching channel IDs. "
                "Refresh the Replay playlist in Silo and check the selected channels."
            )
        return channels.intersection(enabled), ""
    except ERRORS:
        return (
            set(),
            "Automatic requests paused. Check the Silo connection and enabled playlist.",
        )
