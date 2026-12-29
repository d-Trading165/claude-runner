"""Config loading/saving for ClaudeRunner.

All settings live in config.json at the project root. Every channel gets its own
block (auto-disconnect, permissions, general), so channels are fully independent.
Missing keys are filled from the defaults below, so adding new options later
never breaks an existing config.json.
"""
import copy
import json
import os
import re
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.json"
CHANNELS_DIR = ROOT / "channels"

# Number of channels created on first run. Add more later from the dashboard
# ("Add channel") or by adding a block under "channels" in config.json.
DEFAULT_CHANNEL_COUNT = 3

CHANNEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")

DEFAULT_CHANNEL = {
    "autostart": False,              # start this watcher when the dashboard opens
    "poll_interval_sec": 1.0,        # how often the input folder is scanned
    "require_project_tag": True,     # reject files not named <project>__<job>.<ext>
    "auto_release_idle_min": 0,      # release the project lock after N idle minutes (0 = manual only)
    "release_on_disconnect": False,  # release the lock when the watcher stops and the queue is empty
    "auto_disconnect": {
        "idle_minutes": 0,           # stop watching after N minutes without jobs (0 = off)
        "max_session_minutes": 0,    # stop watching N minutes after start (0 = off)
        "max_jobs": 0,               # stop watching after N jobs (0 = off)
        "stop_at": "",               # stop watching at HH:MM (24h, "" = off)
        "stop_when_queue_empty": False,
        "stop_on_error": False,
    },
    "permissions": {
        "admin_enabled": False,
        # Profile used while admin is OFF: normal (non-elevated) PowerShell.
        "user": {
            "allowed_shells": ["powershell"],
            "elevated": False,
            "execution_policy": "RemoteSigned",
            "max_runtime_sec": 300,
            "allow_inline_commands": False,  # JSON jobs with a "command" string
            "allow_custom_cwd": False,
            "inherit_env": False,
        },
        # Profile used while admin is ON: elevated (admin) PowerShell.
        "admin": {
            "allowed_shells": ["powershell", "pwsh", "gitbash", "python"],
            "elevated": True,
            "execution_policy": "Bypass",
            "max_runtime_sec": 3600,
            "allow_inline_commands": True,
            "allow_custom_cwd": True,
            "inherit_env": True,
        },
    },
}

# Shell backends. A job file's extension picks its shell; JSON jobs name one
# with "shell". To add Git Bash later: install Git for Windows, check "exe",
# and set "enabled": true. New shells can be added the same way.
# "extensions" maps job files to the shell; "inline_ext" is the file type used
# when a JSON job's inline "command" is written out as a script.
# Placeholders in exe/script_args: {script} {policy} {python}
DEFAULT_SHELLS = {
    "powershell": {
        "enabled": True,
        "exe": "powershell.exe",
        "extensions": [".ps1"],
        "inline_ext": ".ps1",
        "script_args": ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "{policy}", "-File", "{script}"],
    },
    "pwsh": {
        "enabled": False,
        "exe": "pwsh.exe",
        "extensions": [],
        "inline_ext": ".ps1",
        "script_args": ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "{policy}", "-File", "{script}"],
    },
    "gitbash": {
        "enabled": False,
        "exe": "C:\\Program Files\\Git\\bin\\bash.exe",
        "extensions": [".sh"],
        "inline_ext": ".sh",
        "script_args": ["--noprofile", "--norc", "{script}"],
    },
    "python": {
        "enabled": False,
        "exe": "{python}",
        "extensions": [".py"],
        "inline_ext": ".py",
        "script_args": ["-u", "{script}"],
    },
}

DEFAULT_CONFIG = {
    "python_executable": "",  # blank = the Python running ClaudeRunner
    "shells": DEFAULT_SHELLS,
}


def _merge(defaults, data):
    result = copy.deepcopy(defaults)
    for key, value in (data or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = value
    return result


class ConfigError(Exception):
    pass


class Config:
    def __init__(self, path=CONFIG_PATH):
        self.path = Path(path)
        self._lock = threading.RLock()
        self.data = {}
        self.reload()

    def reload(self):
        raw = {}
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text("utf-8-sig"))
            except ValueError as e:
                raise ConfigError(f"{self.path} is not valid JSON: {e}") from e
        data = _merge(DEFAULT_CONFIG, {k: v for k, v in raw.items() if k != "channels"})
        channels = raw.get("channels") or {
            f"ch{i}": {} for i in range(1, DEFAULT_CHANNEL_COUNT + 1)
        }
        data["channels"] = {name: _merge(DEFAULT_CHANNEL, cfg) for name, cfg in channels.items()}
        with self._lock:
            self.data = data
            self.save()

    def save(self):
        with self._lock:
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self.data, indent=2), "utf-8")
            os.replace(tmp, self.path)

    def channel_names(self):
        with self._lock:
            return list(self.data["channels"])

    def channel(self, name):
        with self._lock:
            return copy.deepcopy(self.data["channels"][name])

    def shells(self):
        with self._lock:
            return copy.deepcopy(self.data["shells"])

    def replace_channel(self, name, cfg):
        with self._lock:
            self.data["channels"][name] = _merge(DEFAULT_CHANNEL, cfg)
            self.save()

    def set_admin(self, name, enabled):
        with self._lock:
            self.data["channels"][name]["permissions"]["admin_enabled"] = bool(enabled)
            self.save()

    def add_channel(self, name=None):
        with self._lock:
            channels = self.data["channels"]
            if not name:
                i = 1
                while f"ch{i}" in channels:
                    i += 1
                name = f"ch{i}"
            if not CHANNEL_NAME_RE.match(name):
                raise ConfigError("Channel names: letters, digits, '-' or '_' (max 32 chars).")
            if name in channels:
                raise ConfigError(f"Channel '{name}' already exists.")
            channels[name] = copy.deepcopy(DEFAULT_CHANNEL)
            self.save()
            return name


def is_elevated():
    """True when this process runs as administrator (elevated)."""
    if os.name != "nt":
        return hasattr(os, "geteuid") and os.geteuid() == 0
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def python_executable(config):
    configured = config.data.get("python_executable")
    if configured:
        return configured
    exe = Path(sys.executable)
    # The dashboard usually runs under pythonw.exe; jobs should use python.exe.
    if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").exists():
        return str(exe.with_name("python.exe"))
    return str(exe)
