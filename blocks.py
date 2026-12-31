"""Build a playout timeline without changing the guide used for acquisition."""

import math
import zlib
from bisect import bisect_right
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
        return normalize(slot.get("source_title", slot["title"]))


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


class FillIn:
    """Choose library programs for long gaps, similar to the channel's own listings."""

    # Do not repeat a program within half a day.
    REPEAT = 43200
    # Leave short breaks alone and skip shorts and trailers.
    SHORTEST = 900

    def __init__(self, catalog, slots, previous, day):
        self.catalog = catalog
        self.day = day
        self.guide = [
            s for s in slots if s["kind"] in ("series", "movie") and s.get("genres")
        ]
        # Keep earlier picks so a refresh does not reshuffle the published guide.
        self.prior = {s["start"]: s["path"] for s in previous if s.get("fill")}
        self.scheduled = {playback(s)["path"] for s in slots}
        self.aired = {}
        self.matches = {}
        self.unavailable = set()

    def similar(self, slot, kind):
        key = kind, tuple(slot["genres"]), slot.get("rating", "")
        if key not in self.matches:
            wanted = dict(slot, kind=kind)
            self.matches[key] = [
                (len(shared), item)
                for item in self.catalog
                if item["path"] not in self.scheduled
                and item.get("measured", 0) >= self.SHORTEST
                and (shared := broadcast.shared_genres(wanted, item))
            ]
        return key, self.matches[key]

    def best_fit(self, items, start, room, recent, durations):
        """Compare singles and pairs by runtime without trying every combination."""
        buckets = defaultdict(list)
        episodes = {}
        seen = set()
        for overlap, item in items:
            path = item["path"]
            seconds = durations.get(path, item["measured"] + 1)
            if (
                path in seen
                or path in self.unavailable
                or start - recent.get(path, -math.inf) < self.REPEAT
                or not self.SHORTEST <= seconds <= room
            ):
                continue
            seen.add(path)
            rank = self.rank(start, overlap, item)
            buckets[seconds].append((rank, item))
            if item["kind"] == "series":
                episodes[item["title"], item["season"], item["episode"]] = (
                    seconds,
                    rank,
                    item,
                )
        if not buckets:
            return ()

        # Only two distinct files per duration are needed, even for equal halves.
        times = sorted(buckets)
        best = None
        choice = ()

        def consider(seconds, priority, *entries):
            nonlocal best, choice
            ranks = tuple(entry[0] for entry in entries)
            score = (ranks[0][0], room - seconds, priority, ranks)
            if best is None or score < best:
                best = score
                choice = tuple(entry[1] for entry in entries)

        for seconds in times:
            buckets[seconds].sort(key=lambda entry: entry[0])
            consider(seconds, 0, buckets[seconds][0])
        # Favor consecutive episodes in playback order over unrelated pairs.
        for (title, season, episode), (seconds, rank, item) in episodes.items():
            nxt = episodes.get((title, season, episode + 1))
            if nxt and seconds + nxt[0] <= room and item["path"] != nxt[2]["path"]:
                consider(seconds + nxt[0], 1, (rank, item), nxt[1:])
        for seconds in times:
            first = buckets[seconds][0]
            index = bisect_right(times, room - seconds) - 1
            if index >= 0 and times[index] == seconds and len(buckets[seconds]) == 1:
                index -= 1
            if index >= 0:
                other = times[index]
                second = buckets[other][int(other == seconds)]
                consider(seconds + other, 2, first, second)
        return choice

    def tail(self, start, end, recent, length, warm):
        """Use provider estimates for selection, then verify only the chosen files."""
        durations = {}
        # Bound repeated NAS probes if files disappeared or runtimes are stale.
        retries = 8
        tried = set()
        for slot in sorted(self.guide, key=lambda s: abs(s["start"] - start)):
            if end - start <= self.SHORTEST:
                return
            key = tuple(slot["genres"]), slot.get("rating", "")
            if key in tried:
                continue
            tried.add(key)
            items = self.similar(slot, "movie")[1] + self.similar(slot, "series")[1]
            while end - start > self.SHORTEST and retries:
                picks = self.best_fit(items, start, end - start, recent, durations)
                if not picks:
                    break
                paths = [item["path"] for item in picks]
                for item in picks:
                    if not broadcast.available(item):
                        self.unavailable.add(item["path"])
                if any(path in self.unavailable for path in paths):
                    retries -= 1
                    continue
                warm(paths)
                for path in paths:
                    durations[path] = length(path)
                if (
                    any(durations[path] < self.SHORTEST for path in paths)
                    or sum(durations[path] for path in paths) > end - start
                ):
                    retries -= 1
                    continue
                for item in picks:
                    seconds = durations[item["path"]]
                    self.aired[item["title"]] = start
                    yield item, seconds
                    start += seconds

    def pick(self, start, end, recent):
        if end - start <= self.SHORTEST:
            return None
        nearest = sorted(self.guide, key=lambda s: abs(s["start"] - start))
        tried = set()
        for other in (False, True):
            for slot in nearest:
                kind = slot["kind"]
                if other:
                    kind = "movie" if kind == "series" else "series"
                key, items = self.similar(slot, kind)
                if key in tried:
                    continue
                tried.add(key)
                options = [
                    (overlap, item)
                    for overlap, item in items
                    # Round up because Sonarr and Radarr report whole seconds.
                    if start + item["measured"] + 1 <= end
                    and item["path"] not in self.unavailable
                    and start - recent.get(item["path"], -math.inf) >= self.REPEAT
                ]
                while options:
                    best = min(options, key=lambda o: self.rank(start, *o))
                    item = best[1]
                    if broadcast.available(item):
                        self.aired[item["title"]] = start
                        return item
                    self.unavailable.add(item["path"])
                    options.remove(best)

    def rank(self, start, overlap, item):
        path = item["path"]
        return (
            path != self.prior.get(start),
            self.aired.get(item["title"], -1),
            -overlap,
            zlib.crc32(f"{self.day(start)}{path}".encode()),
            path,
        )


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
    fill=None,
):
    """Spend earned time without displacing later playable listings."""
    lengths = [length(playback(s)["path"]) if playback(s)["path"] else 0 for s in group]
    remaining = sum(lengths)
    shows = {}
    streak = 0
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
        if seconds:
            streak = 0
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
            options.sort()

            def bonus(choices):
                for number, (*_, season, episode, path, title) in enumerate(choices):
                    if number % broadcast.PROBES == 0:
                        warm(c[-2] for c in choices[number : number + broadcast.PROBES])
                    duration = bonus_length(path)
                    if duration and cursor + duration <= limit:
                        return dict(
                            title=title,
                            kind="series",
                            season=season,
                            episode=episode,
                            year=0,
                            path=path,
                            status="Bonus episode",
                        ), duration

            def fill_in():
                item = fill and fill.pick(cursor, limit, recent)
                if item:
                    keys = ("title", "kind", "season", "episode", "year", "path")
                    return dict(
                        {k: item[k] for k in keys}, status="Fill-in", fill=True
                    ), item["measured"] + 1

            if fill:
                # Vary long gaps, and prefer unused library programs over reruns.
                fresh = [o for o in options if not o[0]]
                reruns = [o for o in options if o[0]]
                choice = None
                if streak < 4:
                    choice = bonus(fresh[:16])
                choice = choice or fill_in() or bonus((fresh + reruns)[:16])
            else:
                choice = bonus(options[:16])
            if not choice:
                break
            program, duration = choice
            streak = 0 if program.get("fill") else streak + 1
            reserved.add(program["path"])
            cursor += duration
            recent[program["path"]] = cursor
            yield dict(
                program,
                start=cursor - duration,
                end=cursor,
                bonus=True,
                source_end=slot["end"],
            )
    if cursor < boundary:
        yield idle(cursor, boundary)


def pack(group, pool, reserved, length, bonus, cursor, warm, recent=None, fill=None):
    boundary = group[-1]["end"]
    if recent is None:
        recent = {}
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
        play = playback(slot)
        recent[play["path"]] = cursor
        key = series(slot)
        if not bonus or not key:
            continue
        room = min(slot["end"] - cursor, boundary - cursor - remaining)
        if room <= 0:
            continue
        options = pool.get(normalize(play["title"]), [])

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
                    source_title=slot["title"],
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
                recent[path] = cursor
                room -= seconds
                if room <= 0:
                    break
    if bonus and fill:
        for item, duration in fill.tail(cursor, boundary, recent, length, warm):
            reserved.add(item["path"])
            cursor += duration
            recent[item["path"]] = cursor
            yield dict(
                {
                    k: item[k]
                    for k in ("title", "kind", "season", "episode", "year", "path")
                },
                start=cursor - duration,
                end=cursor,
                status="Fill-in",
                bonus=True,
                fill=True,
                source_end=boundary,
            )
    if cursor < boundary:
        yield idle(cursor, boundary)


def schedule(source, library, cfg, previous, now, managed=(), catalog=(), rules=None):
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
            if end > now - FillIn.REPEAT
        }
        for s in old:
            if s["start"] <= now and playback(s)["path"]:
                recent[playback(s)["path"]] = s["end"]
        if mode in ("bonus", "daily"):
            result[key]["recent"] = recent.copy()
        fill = None
        if (
            catalog
            and mode in ("bonus", "daily")
            and (rules or {}).get(key, broadcast.DEFAULT_RULE) == "smart"
        ):
            fill = FillIn(
                catalog, channel["slots"], old, lambda start: day(start, zone, clock)
            )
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
                    fill,
                ):
                    if s.get("idle"):
                        s["consumed"] = (
                            out[-1].get("source_end", cutoff) if out else cutoff
                        )
                    out.append(dict(s, block_end=boundary, timing=mode))
                continue
            if not playback(first)["path"]:
                end = group[-1]["end"]
                filled = []
                if fill:
                    filled = list(
                        daily_pack(
                            group,
                            {},
                            reserved,
                            length,
                            start,
                            recent,
                            end,
                            bonus_length,
                            set(),
                            warm,
                            fill,
                        )
                    )
                if any(s.get("fill") for s in filled):
                    # Keep the gap's end so a refresh retains the whole block.
                    out.extend(
                        dict(s, block_end=end, source_end=end, timing=mode)
                        for s in filled
                    )
                else:
                    out.extend(dict(s) for s in group)
                continue
            for s in pack(
                group,
                pool,
                reserved,
                length,
                mode in ("bonus", "daily"),
                start,
                warm,
                recent,
                fill,
            ):
                out.append(dict(s, block_end=group[-1]["end"], timing=mode))
    return result
