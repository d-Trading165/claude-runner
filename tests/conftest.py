"""Shared fixtures. Every test gets its own ClaudeRunner home under tmp_path:
its own config.json and channels/ folder, so nothing touches a real install.
"""
import shutil
import sys
import time
from functools import partial
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from claude_runner import channel as channel_mod  # noqa: E402
from claude_runner import client as client_mod  # noqa: E402
from claude_runner.channel import Channel  # noqa: E402
from claude_runner.config import Config  # noqa: E402

needs_powershell = pytest.mark.skipif(
    shutil.which("powershell.exe") is None, reason="these tests run real PowerShell jobs (Windows only)")


def wait_for(predicate, timeout=30.0, interval=0.05, what="condition"):
    """Poll until predicate() is truthy; fail the test if it never is."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    pytest.fail(f"timed out after {timeout:g}s waiting for {what}")


def read_log(path):
    """Job output as text. PowerShell 5.1 writes redirected output in the OEM code page."""
    return Path(path).read_bytes().decode("utf-8", "replace")


@pytest.fixture(autouse=True)
def never_elevate(monkeypatch):
    """No test may raise a UAC prompt, whatever profile it configures."""
    def refuse(self, *args, **kwargs):
        raise AssertionError("a test tried to run an elevated job")
    monkeypatch.setattr(Channel, "_run_elevated", refuse)


@pytest.fixture
def home(tmp_path, monkeypatch):
    channels = tmp_path / "channels"
    monkeypatch.setattr(channel_mod, "CHANNELS_DIR", channels)
    monkeypatch.setattr(client_mod, "CHANNELS_DIR", channels)
    # client.py and submit.py build their own Config(); point that at this home too
    monkeypatch.setattr(client_mod, "Config", partial(Config, tmp_path / "config.json"))
    return tmp_path


@pytest.fixture
def config(home):
    return Config(home / "config.json")


@pytest.fixture
def tune(config):
    """tune("ch1", permissions={"user": {"max_runtime_sec": 1}}) deep-merges into a channel's settings."""
    def merge(dst, src):
        for key, value in src.items():
            if isinstance(value, dict) and isinstance(dst.get(key), dict):
                merge(dst[key], value)
            else:
                dst[key] = value

    def apply(name="ch1", **changes):
        cfg = config.channel(name)
        merge(cfg, changes)
        config.replace_channel(name, cfg)
    return apply


@pytest.fixture
def make_channel(config, tune):
    """Build a Channel with a fast poll; any watcher left running is stopped afterwards."""
    made = []

    def make(name="ch1", **changes):
        tune(name, poll_interval_sec=0.2, **changes)
        ch = Channel(name, config)
        made.append(ch)
        return ch

    yield make
    for ch in made:
        if ch.watching:
            ch.stop("test teardown", kill=True)
            ch.join(20)


@pytest.fixture
def run_job():
    """Write a job file into the channel's input and handle it synchronously, as the watcher would."""
    def run(ch, filename, body, encoding="utf-8"):
        path = ch.input_dir / filename
        path.write_text(body, encoding)
        ch._process(path)
        return ch.history[-1]
    return run
