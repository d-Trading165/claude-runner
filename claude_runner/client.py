"""Submission API for projects. Use this (or submit.py) instead of copying files
into input/ by hand: it refuses to inject into a channel another project owns.
"""
import os
import shutil
from pathlib import Path

from .channel import ChannelLock, parse_project, valid_project
from .config import CHANNELS_DIR, Config


class ChannelBusy(Exception):
    """The channel is owned by another project; injection is blocked."""


def _root(channel, config):
    if channel not in config.channel_names():
        raise ValueError(f"unknown channel '{channel}' (have: {', '.join(config.channel_names())})")
    return CHANNELS_DIR / channel


def _check_project(project):
    if not valid_project(project):
        raise ValueError(f"invalid project name '{project}' (letters, digits, . _ - ; no '__')")


def status(config=None):
    config = config or Config()
    rows = []
    for name in config.channel_names():
        root = CHANNELS_DIR / name
        info = ChannelLock(root).read()
        pending = 0
        if (root / "input").is_dir():
            pending = sum(1 for p in (root / "input").iterdir() if p.is_file() and not p.name.startswith("."))
        rows.append({"channel": name, "owner": info.get("project") if info else None, "pending": pending})
    return rows


def claim(channel, project, config=None):
    config = config or Config()
    _check_project(project)
    ok, owner = ChannelLock(_root(channel, config)).acquire(project, by="submit")
    if not ok:
        raise ChannelBusy(f"channel '{channel}' is in use by project '{owner}' — blocked until it is cleared")
    return channel


def release(channel, project, force=False, config=None):
    config = config or Config()
    lock = ChannelLock(_root(channel, config))
    owner = lock.owner()
    if owner and owner != project and not force:
        raise ChannelBusy(f"channel '{channel}' belongs to '{owner}', not '{project}'")
    return lock.release()


def find_channel(project, config=None):
    """Channel already owned by `project`, else claim the first free one."""
    config = config or Config()
    _check_project(project)
    names = config.channel_names()
    for name in names:
        if ChannelLock(CHANNELS_DIR / name).owner() == project:
            return name
    for name in names:
        ok, _ = ChannelLock(CHANNELS_DIR / name).acquire(project, by="submit")
        if ok:
            return name
    raise ChannelBusy("all channels are in use by other projects")


def submit(channel, project, file, name=None, config=None):
    """Copy `file` into the channel's input as <project>__<name>. Returns (channel, path)."""
    config = config or Config()
    _check_project(project)
    src = Path(file)
    if not src.is_file():
        raise FileNotFoundError(src)
    channel = find_channel(project, config) if channel == "auto" else claim(channel, project, config)
    job_name = name or src.name
    if parse_project(job_name)[0] == project:
        job_name = parse_project(job_name)[1]
    input_dir = CHANNELS_DIR / channel / "input"
    input_dir.mkdir(parents=True, exist_ok=True)
    final = input_dir / f"{project}__{job_name}"
    if final.exists():
        raise FileExistsError(f"{final} is already queued")
    tmp = input_dir / f".{final.name}.part"  # hidden from the watcher until complete
    shutil.copyfile(src, tmp)
    os.replace(tmp, final)
    return channel, final
