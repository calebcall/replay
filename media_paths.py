"""Read-only path policy for library playback. Never use for provider writes."""

import os
from pathlib import Path


def allow_links():
    return os.environ.get("ALLOW_SYMLINKS", "").strip().lower() == "true"


def extra_roots():
    return tuple(
        root
        for value in os.environ.get("SYMLINK_ROOTS", "").split(os.pathsep)
        if (root := Path(value)).is_absolute()
        and root != Path(root.anchor)
        and ".." not in root.parts
    )


def resolve(path, root=None):
    """Keep logical library names for matching, validate the final target at use."""
    path = Path(path)
    if ".." in path.parts:
        return None
    try:
        target = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if target == path:
        return path
    root = root or Path(os.environ.get("MEDIA_ROOT", "/media"))
    if (
        allow_links()
        and path.is_relative_to(root)
        and any(target.is_relative_to(base) for base in (root, *extra_roots()))
    ):
        return target
    return None


def readable(path, root=None):
    target = resolve(path, root)
    try:
        if target and target.is_file() and os.access(target, os.R_OK):
            return target
    except OSError:
        pass
    return None
