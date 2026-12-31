"""Build a playout timeline without changing the guide used for acquisition."""

import math
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import broadcast
from library import normalize, playback


def series(slot):
    play = playback(slot)
    if (
        slot["kind"] == "series"
        and play.get("season")
        and play.get("episode")
        and play["path"]
    ):
        return normalize(slot["title"]), normalize(play["title"])


def day(timestamp, zone, clock):
    local = datetime.fromtimestamp(timestamp, zone)
    boundary = local.replace(
        hour=clock[0], minute=clock[1], second=0, microsecond=0, fold=0
    )
    return local.date() - timedelta(days=int(timestamp < boundary.timestamp()))


def groups(slots, daily, zone, clock):
    group = []
    for slot in slots:
        key = series(slot)
        if group:
            prev = group[-1]
            split = (
                day(prev["start"], zone, clock) != day(slot["start"], zone, clock)
                if daily
                else key != series(prev)
            )
        if group and (
            not key or not series(prev) or split or slot["start"] != prev["end"]
        ):
            yield group
            group = []
        group.append(slot)
    if group:
        yield group


def idle(start, end):
    return dict(
        start=start,
        end=end,
        title="Off air",
        kind=None,
        season=0,
        episode=0,
        year=0,
        path=None,
        status="Off air",
        idle=True,
    )


def candidates(library):
    pool = defaultdict(list)
    if library:
        for (name, season, episode), paths in sorted(library.files.items()):
            if season and episode and len(paths) == 1 and len(library.shows[name]) == 1:
                pool[name].append((season, episode, str(paths[0])))
    return pool


def pack(group, pool, reserved, length, bonus, cursor):
    boundary = group[-1]["end"]
    # Reserve enough time for all later scheduled files, including longer cuts.
    lengths = [length(playback(s)["path"]) for s in group]
    remaining = sum(lengths)
    for slot, seconds in zip(group, lengths):
        remaining -= seconds
        if not seconds or cursor + seconds > boundary:
            # A bad file or an oversized cut must never start and then get cut off.
            stop = max(cursor, slot["end"])
            if stop > cursor:
                yield dict(idle(cursor, stop), source_end=stop)
            cursor = stop
            continue
        yield dict(slot, start=cursor, end=cursor + seconds, source_end=slot["end"])
        cursor += seconds
        key = series(slot)
        if not bonus or not key:
            continue
        play = playback(slot)
        room = min(slot["end"] - cursor, boundary - cursor - remaining)
        if room <= 0:
            continue
        options = pool.get(key[1], [])

        def rank(item):
            season, episode, _ = item
            return (
                season != play["season"],
                (season, episode) <= (play["season"], play["episode"]),
                season,
                episode,
            )

        # Bound NAS probes for very long series and gaps shorter than a normal episode.
        checked = 0
        for season, episode, path in sorted(options, key=rank):
            if path in reserved:
                continue
            if checked >= 8:
                break
            checked += 1
            try:
                if Path(path).resolve(strict=True) != Path(path):
                    continue
            except (OSError, RuntimeError):
                continue
            seconds = length(path)
            if seconds and seconds <= room:
                reserved.add(path)
                yield dict(
                    start=cursor,
                    end=cursor + seconds,
                    title=play["title"],
                    kind="series",
                    season=season,
                    episode=episode,
                    year=0,
                    path=path,
                    status="Bonus episode",
                    bonus=True,
                    source_end=slot["end"],
                )
                cursor += seconds
                room -= seconds
                if room <= 0:
                    break
    if cursor < boundary:
        yield idle(cursor, boundary)


def schedule(source, library, cfg, previous, now):
    mode = cfg["timing"]
    zone = ZoneInfo(cfg["resync_zone"])
    clock = tuple(map(int, cfg["resync_time"].split(":")))
    pool = candidates(library) if mode in ("bonus", "daily") else {}
    durations = {}

    def length(path):
        if path not in durations:
            value = broadcast.runtime(path)
            durations[path] = (
                math.ceil(value) if math.isfinite(value) and value > 0 else 0
            )
        return durations[path]

    result = {}
    for key, channel in source.items():
        out = []
        result[key] = dict(channel, slots=out)
        # Retain the active file and any bonuses earned by its source slot.
        # Resume at the next unplayed source slot even after an early transition.
        old = previous.get(key, {}).get("slots", [])
        current = next((s for s in old if s["start"] <= now < s["end"]), None)
        cutoff = (
            current.get("source_end", current.get("block_end", 0)) if current else 0
        )
        carry = 0
        if cutoff:
            out.extend(
                s
                for s in old
                if now < s["end"] and (s is current or s.get("source_end") == cutoff)
            )
            carry = out[-1]["end"]
            if cutoff >= current["block_end"] or mode != current.get("timing"):
                if carry < cutoff:
                    out.append(dict(idle(carry, cutoff), block_end=cutoff, timing=mode))
                carry = 0
        slots = [s for s in channel["slots"] if s["start"] >= cutoff]
        reserved = {playback(s)["path"] for s in slots + out}
        reserved.update(playback(s)["path"] for s in old if s["start"] <= now)
        if out and carry and not slots and carry < cutoff:
            out.append(dict(idle(carry, cutoff), block_end=cutoff, timing=mode))
        blocks = (
            groups(slots, mode == "daily", zone, clock)
            if mode != "fixed"
            else ([s] for s in slots)
        )
        for group in blocks:
            first = group[0]
            start = first["start"]
            if carry:
                if (
                    start == cutoff
                    and series(first)
                    and (mode == "daily" or series(first) == series(current))
                ):
                    start = carry
                elif carry < cutoff:
                    out.append(dict(idle(carry, cutoff), block_end=cutoff, timing=mode))
                carry = 0
            if not playback(first)["path"]:
                out.extend(dict(s) for s in group)
                continue
            for s in pack(
                group, pool, reserved, length, mode in ("bonus", "daily"), start
            ):
                out.append(dict(s, block_end=group[-1]["end"], timing=mode))
    return result
