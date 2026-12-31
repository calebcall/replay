"""Build a playout timeline without changing the guide used for acquisition."""

import math
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import broadcast
import progress
from library import add_managed_episodes, normalize, playback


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
            split
            or (
                not daily
                and (not key or not series(prev) or slot["start"] != prev["end"])
            )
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


def candidates(library, managed):
    pool = defaultdict(list)
    if library:
        for (name, season, episode), paths in sorted(library.files.items()):
            if season and episode and len(paths) == 1 and len(library.shows[name]) == 1:
                pool[name].append((season, episode, str(paths[0])))
    extra = defaultdict(list)
    add_managed_episodes(extra, managed)
    for name, episodes in extra.items():
        known = {(s, e) for s, e, _ in pool[name]}
        pool[name].extend(
            (e["season"], e["episode"], e["path"])
            for e in episodes
            if (e["season"], e["episode"]) not in known
        )
    return pool


def daily_pack(
    group,
    pool,
    reserved,
    length,
    cursor,
    recent,
    boundary,
    bonus_length,
    following,
    warm,
):
    """Spend earned time without displacing later playable listings."""
    lengths = [length(playback(s)["path"]) if playback(s)["path"] else 0 for s in group]
    remaining = sum(lengths)
    shows = {}
    upcoming = defaultdict(list)
    offset = 0
    for slot, seconds in zip(group, lengths):
        if seconds:
            upcoming[playback(slot)["path"]].append(offset)
            offset += seconds
    for index, (slot, seconds) in enumerate(zip(group, lengths)):
        remaining -= seconds
        play = playback(slot)
        if seconds:
            upcoming[play["path"]].pop(0)
        if seconds and cursor + seconds <= boundary:
            cursor += seconds
            recent[play["path"]] = cursor
            yield dict(slot, start=cursor - seconds, end=cursor, source_end=slot["end"])
        if series(slot):
            name = normalize(play["title"])
            shows.pop(name, None)
            shows[name] = play
        earned = boundary if index == len(group) - 1 else group[index + 1]["start"]
        limit = min(earned, boundary - remaining)
        while cursor < limit:
            # Prefer fresh episodes, then permit reruns away from nearby airings.
            options = []
            for priority, (name, show) in enumerate(reversed(shows.items())):
                for season, episode, path in pool.get(name, ()):
                    last = recent.get(path, -float("inf"))
                    if path in following and boundary - limit < 7200:
                        continue
                    if (
                        upcoming[path]
                        and upcoming[path][0] - (offset - remaining) < 7200
                    ):
                        continue
                    if cursor - last < 7200:
                        continue
                    options.append(
                        (
                            path in reserved,
                            priority,
                            last,
                            season != show["season"],
                            (season, episode) <= (show["season"], show["episode"]),
                            season,
                            episode,
                            path,
                            show["title"],
                        )
                    )
            choices = sorted(options)[:16]
            for number, (*_, season, episode, path, title) in enumerate(choices):
                if number % broadcast.PROBES == 0:
                    warm(c[-2] for c in choices[number : number + broadcast.PROBES])
                duration = bonus_length(path)
                if not duration or cursor + duration > limit:
                    continue
                reserved.add(path)
                cursor += duration
                recent[path] = cursor
                yield dict(
                    start=cursor - duration,
                    end=cursor,
                    title=title,
                    kind="series",
                    season=season,
                    episode=episode,
                    year=0,
                    path=path,
                    status="Bonus episode",
                    bonus=True,
                    source_end=slot["end"],
                )
                break
            else:
                break
    if cursor < boundary:
        yield idle(cursor, boundary)


def pack(group, pool, reserved, length, bonus, cursor, warm):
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
        choices = [c for c in sorted(options, key=rank) if c[2] not in reserved][:8]
        for number, (season, episode, path) in enumerate(choices):
            if number % broadcast.PROBES == 0:
                warm(c[2] for c in choices[number : number + broadcast.PROBES])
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


def schedule(source, library, cfg, previous, now, managed=()):
    mode = cfg["timing"]
    zone = ZoneInfo(cfg["resync_zone"])
    clock = tuple(map(int, cfg["resync_time"].split(":")))
    pool = candidates(library, managed) if mode in ("bonus", "daily") else {}
    durations = {}

    def length(path):
        if path not in durations:
            value = broadcast.runtime(path)
            durations[path] = (
                math.ceil(value) if math.isfinite(value) and value > 0 else 0
            )
        return durations[path]

    checked = set()

    def direct(path):
        if path not in checked:
            try:
                if Path(path).resolve(strict=True) != Path(path):
                    return False
            except (OSError, RuntimeError):
                return False
            checked.add(path)
        return True

    def bonus_length(path):
        return length(path) if direct(path) else 0

    def warm(paths):
        broadcast.measure(p for p in paths if p not in durations and direct(p))

    broadcast.measure(
        (
            playback(s)["path"]
            for channel in source.values()
            for s in channel["slots"]
            if playback(s)["path"]
        ),
        lambda done, total: progress.stage("Reading video lengths", done, total),
    )
    progress.stage("Building the schedule")

    result = {}
    for key, channel in source.items():
        out = []
        result[key] = dict(channel, slots=out)
        # Retain the active file and any bonuses earned by its source slot.
        # Resume at the next unplayed source slot even after an early transition.
        old = previous.get(key, {}).get("slots", [])
        recent = {
            p: end
            for p, end in previous.get(key, {}).get("recent", {}).items()
            if end > now - 7200
        }
        for s in old:
            if s["start"] <= now and playback(s)["path"]:
                recent[playback(s)["path"]] = s["end"]
        if mode == "daily":
            result[key]["recent"] = recent.copy()
        current = next((s for s in old if s["start"] <= now < s["end"]), None)
        cutoff = (
            current.get("source_end", current.get("block_end", 0)) if current else 0
        )
        carry = 0
        if mode == "daily" and current and current.get("idle"):
            # Newly imported media can replace idle time without replaying
            # source slots already consumed ahead of network time.
            cutoff = current.get("consumed", 0)
            carry = now
        elif cutoff:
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
        for s in out:
            if playback(s)["path"]:
                recent[playback(s)["path"]] = s["end"]
        slots = [
            s
            for s in channel["slots"]
            if s["start"] >= cutoff and (not carry or out or s["end"] > carry)
        ]
        if (
            carry
            and not out
            and (not slots or slots[0]["start"] >= current["block_end"])
        ):
            out.append(dict(current, start=now))
            carry = 0
        reserved = {playback(s)["path"] for s in slots + out}
        reserved.update(playback(s)["path"] for s in old if s["start"] <= now)
        if out and carry and not slots and carry < cutoff:
            out.append(dict(idle(carry, cutoff), block_end=cutoff, timing=mode))
        blocks = (
            groups(slots, mode == "daily", zone, clock)
            if mode != "fixed"
            else ([s] for s in slots)
        )
        blocks = list(blocks)
        for i, group in enumerate(blocks):
            first = group[0]
            start = first["start"]
            if carry:
                if (mode == "daily" and start < current["block_end"]) or (
                    start == cutoff
                    and series(first)
                    and series(first) == series(current)
                    and mode != "daily"
                ):
                    start = carry
                elif carry < cutoff:
                    out.append(dict(idle(carry, cutoff), block_end=cutoff, timing=mode))
                carry = 0
            if mode == "daily":
                boundary = (
                    blocks[i + 1][0]["start"]
                    if i + 1 < len(blocks)
                    else group[-1]["end"]
                )
                following = set()
                if i + 1 < len(blocks):
                    elapsed = 0
                    for next_slot in blocks[i + 1]:
                        path = playback(next_slot)["path"]
                        if path:
                            following.add(path)
                            elapsed += length(path)
                        if elapsed >= 7200:
                            break
                for s in daily_pack(
                    group,
                    pool,
                    reserved,
                    length,
                    start,
                    recent,
                    boundary,
                    bonus_length,
                    following,
                    warm,
                ):
                    if s.get("idle"):
                        s["consumed"] = (
                            out[-1].get("source_end", cutoff) if out else cutoff
                        )
                    out.append(dict(s, block_end=boundary, timing=mode))
                continue
            if not playback(first)["path"]:
                out.extend(dict(s) for s in group)
                continue
            for s in pack(
                group, pool, reserved, length, mode in ("bonus", "daily"), start, warm
            ):
                out.append(dict(s, block_end=group[-1]["end"], timing=mode))
    return result
