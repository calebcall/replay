"""Intermissions for XMLTV channels. Filler never defines a schedule."""

import manager
from broadcast import measure, runtime
from library import VIDEO
from lineup import DATA


def settings(db):
    config = manager.load(db, "filler", None)
    if config is None:
        # Carry forward only the old intermission preferences. Never adopt playlists.
        previous = manager.load(db, "studio", {})
        config = {"fill": previous.get("fill", {}), "clips": previous.get("clips", [])}
    return config


def available():
    root = (DATA / "filler").absolute()
    clips = {}
    try:
        for path in sorted(root.rglob("*")):
            if (
                path.suffix.lower() in VIDEO
                and path.is_file()
                and path.resolve() == path
                and path.stat().st_size
            ):
                clips["Filler/" + path.relative_to(root).as_posix()] = str(path)
    except OSError:
        return {}
    return clips


def apply(channels, config):
    modes = config["fill"]
    files = {}
    if any(modes.get(key) == "clips" for key in channels):
        files = available()
    lengths = {}
    for key, channel in channels.items():
        mode = modes.get(key, "off")
        channel["filler"] = mode
        channel["branding"] = config.get("branding", {}).get(key, "none")
        refs = config.get("stations", {}).get(key, config["clips"])
        channel["clips"] = (
            [files[r] for r in refs if r in files] if mode == "clips" else []
        )
        measure(channel["clips"])
        for path in channel["clips"]:
            if path not in lengths:
                lengths[path] = runtime(path)
        channel["lengths"] = lengths


def next_clip(channel, start, remaining, tried):
    clips = channel.get("clips", [])
    if not clips:
        return None
    index = int(start // 60) % len(clips)
    for path in clips[index:] + clips[:index]:
        length = channel.get("lengths", {}).get(path, 0)
        if path not in tried and 0 < length <= remaining - 1:
            return path
    return None
