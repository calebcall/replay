"""Intermissions for XMLTV channels. Filler never defines a schedule."""

import manager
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
    clips = []
    if any(modes.get(key) == "clips" for key in channels):
        files = available()
        clips = [files[ref] for ref in config["clips"] if ref in files]
    for key, channel in channels.items():
        mode = modes.get(key, "off")
        channel["filler"] = mode
        channel["clips"] = clips if mode == "clips" else []
