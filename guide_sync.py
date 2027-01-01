"""Ask one configured Silo XMLTV source to read Replay's published guide."""

import logging
import re
import threading
import time
from contextlib import closing

import requests

import connections
import integrations
import manager

pending = threading.Event()
last = None


class SyncError(Exception):
    """Safe to display. Silo response bodies may contain private information."""


def valid_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value))


def request(values, path, *, post=False):
    headers = {"Authorization": "Bearer " + values["SILO_KEY"]}
    if values.get("PROFILE_ID"):
        headers["X-Profile-Id"] = values["PROFILE_ID"]
    send = requests.post if post else requests.get
    try:
        response = send(
            values["SILO_URL"].rstrip("/") + "/api/v2/admin/tv/" + path,
            headers=headers,
            timeout=10,
            allow_redirects=False,
        )
        if response.status_code in (401, 403):
            raise SyncError(
                "Check the Silo API key’s permissions to read and refresh TV guides."
            )
        if response.status_code not in (200, 202):
            raise SyncError(
                f"Silo returned HTTP {response.status_code} during guide sync."
            )
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (requests.RequestException, ValueError) as exc:
        raise SyncError(
            "Could not read the Silo guide API response. Check the connection."
        ) from exc


def sources(values):
    rows = request(values, "guide-sources").get("items")
    if not isinstance(rows, list):
        raise SyncError("Could not read Silo’s guide sources.")
    return [
        {"id": row["id"], "name": row["name"]}
        for row in rows
        if isinstance(row, dict)
        and valid_id(row.get("id"))
        and isinstance(row.get("name"), str)
        and row.get("enabled") is True
        and row.get("config_present", True) is True
    ]


def refresh(values, source):
    if not any(row["id"] == source for row in sources(values)):
        raise SyncError(
            "The saved guide is missing or disabled. Check the guide source in Silo."
        )
    job = request(values, f"guide-sources/{source}/refresh", post=True)
    job_id = job.get("id")
    deadline = time.monotonic() + 60
    while True:
        if (
            not valid_id(job_id)
            or job.get("id") != job_id
            or job.get("target_id") != source
            or job.get("kind") != "guide_refresh"
        ):
            raise SyncError("Silo returned an unexpected guide job.")
        if job.get("terminal") is True:
            break
        if time.monotonic() >= deadline:
            raise SyncError(
                "Silo hasn’t confirmed the guide update yet. Check its guide source."
            )
        time.sleep(1)
        job = request(values, "jobs/" + job_id)
    if job.get("held") is not None:
        raise SyncError(
            "Silo held the update and kept its old listings. Review the guide source in Silo."
        )
    if job.get("state") != "succeeded":
        raise SyncError(
            "Silo could not import the guide. Check that it can read Replay’s guide.xml."
        )
    result = job.get("publish") or {}
    if not isinstance(result, dict) or not all(
        type(result.get(k)) is int for k in ("channels", "programs")
    ):
        raise SyncError("Silo did not confirm how many listings it published.")
    if result["channels"] <= 0 or result["programs"] <= 0:
        raise SyncError(
            "Silo published no listings. Check enabled channels and their XMLTV IDs."
        )
    count = result["channels"]
    programs = result["programs"]
    message = (
        f"Silo published {programs} listing{'s' if programs != 1 else ''} "
        f"on {count} channel{'s' if count != 1 else ''}."
    )
    if result.get("capped"):
        return "warning", message + " Some listings exceeded Silo’s limit."
    return "success", message


def target():
    if not integrations.configured("silo"):
        return None, None
    with closing(manager.connect()) as db:
        return connections.get("SILO_URL"), manager.settings(db).get("silo_guide")


def status():
    key = target()
    if not key[1]:
        return None
    if pending.is_set():
        return {"state": "busy", "message": "Syncing the TV guide with Silo…"}
    result = last
    return result[1] if result and result[0] == key else None


def enqueue():
    if target()[1] and not connections.stale():
        pending.set()


def run():
    """Serialize refreshes. A newer publication during a job gets one more read."""
    global last
    while pending.wait():
        connections.snapshot()
        key = None
        try:
            try:
                key = target()
                if not key[1] or connections.stale():
                    continue
                last = (
                    key,
                    {"state": "busy", "message": "Syncing the TV guide with Silo…"},
                )
            finally:
                pending.clear()
            state, message = refresh(connections.view.get(), key[1])
        except SyncError as exc:
            state, message = "error", str(exc)
        except Exception:
            state, message = "error", "Unexpected error syncing the Silo guide."
        if state == "success":
            print("Silo guide sync:", message)
        else:
            logging.warning("Silo guide sync: %s", message)
        last = (key, {"state": state, "message": message, "at": int(time.time())})
