"""A channel = one watcher + its own input/output folders + a project lock.

Layout per channel (channels/<name>/):
    input/      drop jobs here as <project>__<job>.<ext>
    output/     one folder per job: the job file, stdout.log, stderr.log, result.json
    rejected/   files that were refused (wrong project, not allowed, ...) + reason
    logs/       channel.log and history.jsonl
    channel.lock  present while a project owns the channel

While a project owns the channel, files from any other project are blocked:
submit.py refuses to write them, and anything dropped in by hand is moved to
rejected/ instead of running. The lock is only removed by clearing the channel
(dashboard / submit.py release) or by the auto-release options.
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time
import traceback
from collections import deque
from datetime import datetime, timedelta
from pathlib import Path

from .config import CHANNELS_DIR, is_elevated, python_executable

PROJECT_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_.-]*?)__(.+)$")
IGNORED_PREFIXES = (".", "~")
IGNORED_SUFFIXES = (".part", ".tmp", ".crdownload", ".partial")
WIN = os.name == "nt"
CREATE_NO_WINDOW = 0x08000000 if WIN else 0

# Exit codes used by the elevation launcher.
EXIT_TIMEOUT, EXIT_KILLED, EXIT_LAUNCH_FAILED, EXIT_ELEVATION_FAILED = 124, 137, 125, 126

SAFE_ENV = {
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "TEMP", "TMP",
    "USERPROFILE", "USERNAME", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA", "APPDATA",
    "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS", "PSMODULEPATH", "HOME", "LANG",
}


class JobError(Exception):
    """A job that cannot be run under the channel's current permissions/config."""


def parse_project(filename):
    """'myproj__build.ps1' -> ('myproj', 'build.ps1'); untagged -> (None, filename)."""
    m = PROJECT_RE.match(filename)
    return (m.group(1), m.group(2)) if m else (None, filename)


def valid_project(project):
    m = PROJECT_RE.match(f"{project}__x") if project else None
    return bool(m) and m.group(1) == project


def fmt_duration(seconds):
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


def _num(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _psq(text):
    """Quote a string as a PowerShell single-quoted literal."""
    return "'" + str(text).replace("'", "''") + "'"


def _kill_tree(proc):
    if proc.poll() is not None:
        return
    if WIN:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       capture_output=True, creationflags=CREATE_NO_WINDOW)
    else:
        proc.kill()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


class ChannelLock:
    """File-based lock so separate processes (submit.py) see the same owner."""

    RELEASE_WAIT_SEC = 1.0

    def __init__(self, channel_root):
        self.path = Path(channel_root) / "channel.lock"

    def read(self):
        for _ in range(3):
            try:
                text = self.path.read_text("utf-8")
            except FileNotFoundError:
                return None
            except OSError:
                text = ""
            if text.strip():
                try:
                    return json.loads(text)
                except ValueError:
                    pass
            time.sleep(0.05)  # may be mid-write by another process
        return {"project": "?", "since": None, "by": "unknown (corrupt lock file)"}

    def owner(self):
        info = self.read()
        return info.get("project") if info else None

    def acquire(self, project, by="runner"):
        """Claim the channel. Returns (True, project) if it is (now) ours, else (False, owner)."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            current = self.owner()
            return current == project, current
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps({"project": project, "since": time.time(), "by": by}))
        return True, project

    def release(self):
        """Remove the lock file. True if it was removed, False if there was none (or it stayed busy).

        Windows refuses to delete a file while another thread or process has it open, and the
        dashboard and `submit.py status` open this one to read it. A read lasts well under a
        millisecond, so keep trying for up to a second instead of failing the caller."""
        deadline = time.monotonic() + self.RELEASE_WAIT_SEC
        while True:
            try:
                self.path.unlink()
                return True
            except FileNotFoundError:
                return False
            except PermissionError:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.002)


class Channel:
    def __init__(self, name, config):
        self.name = name
        self.config = config
        self.root = CHANNELS_DIR / name
        self.input_dir = self.root / "input"
        self.output_dir = self.root / "output"
        self.rejected_dir = self.root / "rejected"
        self.logs_dir = self.root / "logs"
        for d in (self.input_dir, self.output_dir, self.rejected_dir, self.logs_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.lock = ChannelLock(self.root)

        self._mutex = threading.RLock()       # guards the state fields below
        self._work_lock = threading.Lock()    # held while a file is being handled
        self._thread = None
        self._stop = threading.Event()
        self._kill = threading.Event()
        self._stop_request = ""
        self._seen = {}
        self._error_flag = False

        self.watching = False
        self.started_at = None
        self.last_activity = time.time()
        self.stop_reason = "not started"
        self.session_jobs = 0
        self.current = None
        self.logs = deque(maxlen=500)
        self.log_seq = 0
        self.history = deque(maxlen=300)
        self.totals = {"ok": 0, "failed": 0, "rejected": 0}
        self._load_history()

    # ---- config helpers -------------------------------------------------
    @property
    def cfg(self):
        return self.config.channel(self.name)

    def active_profile(self):
        perms = self.cfg["permissions"]
        return ("admin", perms["admin"]) if perms.get("admin_enabled") else ("user", perms["user"])

    # ---- logging / history ----------------------------------------------
    def log(self, message):
        now = datetime.now()
        line = f"{now:%H:%M:%S}  {message}"
        with self._mutex:
            self.logs.append(line)
            self.log_seq += 1
        try:
            with open(self.logs_dir / "channel.log", "a", encoding="utf-8") as f:
                f.write(f"{now:%Y-%m-%d} {line}\n")
        except OSError:
            pass

    def _load_history(self):
        path = self.logs_dir / "history.jsonl"
        if not path.exists():
            return
        try:
            for raw in path.read_text("utf-8").splitlines():
                try:
                    entry = json.loads(raw)
                except ValueError:
                    continue
                self.history.append(entry)
                key = "ok" if entry.get("status") == "ok" else (
                    "rejected" if entry.get("status") == "rejected" else "failed")
                self.totals[key] += 1
        except OSError:
            pass

    def _record(self, entry):
        key = "ok" if entry["status"] == "ok" else ("rejected" if entry["status"] == "rejected" else "failed")
        with self._mutex:
            self.history.append(entry)
            self.totals[key] += 1
        try:
            with open(self.logs_dir / "history.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")
        except OSError:
            pass

    # ---- watcher control ------------------------------------------------
    def start(self):
        with self._mutex:
            if self.watching:
                return False
            self._stop.clear()
            self._stop_request = ""
            self._error_flag = False
            self._seen = {}
            self.watching = True
            self.started_at = time.time()
            self.last_activity = time.time()
            self.session_jobs = 0
            self.stop_reason = ""
            self._thread = threading.Thread(target=self._loop, name=f"watcher-{self.name}", daemon=True)
            self._thread.start()
        self.log("Watcher started")
        return True

    def stop(self, reason="stopped from dashboard", kill=False):
        self._stop_request = reason
        self._stop.set()
        if kill:
            self.kill_current()

    def join(self, timeout=None):
        if self._thread:
            self._thread.join(timeout)

    def kill_current(self):
        with self._mutex:
            if self.current:
                self._kill.set()
                return True
        return False

    def _loop(self):
        reason = "stopped"
        try:
            while True:
                if self._stop.is_set():
                    reason = self._stop_request or reason
                    break
                auto = self._auto_disconnect_reason()
                if auto:
                    reason = f"auto-disconnect: {auto}"
                    break
                self._maybe_auto_release()
                path = self._next_ready()
                if path is not None:
                    with self._work_lock:
                        self._process(path)
                    continue
                self._stop.wait(max(0.2, _num(self.cfg.get("poll_interval_sec"), 1.0)))
        except Exception as e:  # keep the dashboard alive no matter what
            reason = f"crashed: {e!r}"
            self.log(traceback.format_exc().strip())
        finally:
            with self._mutex:
                self.watching = False
                self.stop_reason = reason
            self.log(f"Watcher stopped ({reason})")
            if self.cfg.get("release_on_disconnect") and not self.pending_files():
                owner = self.lock.owner()
                if owner and self.lock.release():
                    self.log(f"Lock released from '{owner}' (release on disconnect)")

    # ---- auto-disconnect / auto-release ---------------------------------
    def _stop_at_ts(self, stop_at):
        if not stop_at or not self.started_at:
            return None
        try:
            hh, mm = (int(x) for x in str(stop_at).split(":"))
            base = datetime.fromtimestamp(self.started_at)
            target = base.replace(hour=hh, minute=mm, second=0, microsecond=0)
        except ValueError:
            return None
        if target <= base:
            target += timedelta(days=1)
        return target.timestamp()

    def _auto_disconnect_reason(self):
        ad = self.cfg["auto_disconnect"]
        now = time.time()
        idle = _num(ad.get("idle_minutes"))
        if idle > 0 and now - self.last_activity >= idle * 60:
            return f"idle for {idle:g} min"
        session = _num(ad.get("max_session_minutes"))
        if session > 0 and now - self.started_at >= session * 60:
            return f"session limit {session:g} min"
        max_jobs = int(_num(ad.get("max_jobs")))
        if max_jobs > 0 and self.session_jobs >= max_jobs:
            return f"ran {max_jobs} job(s)"
        stop_ts = self._stop_at_ts(ad.get("stop_at"))
        if stop_ts and now >= stop_ts:
            return f"scheduled stop at {ad['stop_at']}"
        if ad.get("stop_on_error") and self._error_flag:
            return "a job failed"
        if ad.get("stop_when_queue_empty") and self.session_jobs > 0 and not self.pending_files():
            return "queue empty"
        return None

    def auto_disconnect_summary(self):
        ad = self.cfg["auto_disconnect"]
        parts = []
        now = time.time()
        live = self.watching and self.started_at
        idle = _num(ad.get("idle_minutes"))
        if idle > 0:
            parts.append(f"idle {fmt_duration(idle * 60 - (now - self.last_activity))}" if live else f"idle {idle:g}m")
        session = _num(ad.get("max_session_minutes"))
        if session > 0:
            parts.append(f"session {fmt_duration(session * 60 - (now - self.started_at))}" if live else f"session {session:g}m")
        max_jobs = int(_num(ad.get("max_jobs")))
        if max_jobs > 0:
            parts.append(f"{max_jobs - self.session_jobs} job(s) left" if live else f"{max_jobs} jobs")
        if ad.get("stop_at"):
            parts.append(f"at {ad['stop_at']}")
        if ad.get("stop_when_queue_empty"):
            parts.append("when empty")
        if ad.get("stop_on_error"):
            parts.append("on error")
        return " · ".join(parts) if parts else "off"

    def _maybe_auto_release(self):
        minutes = _num(self.cfg.get("auto_release_idle_min"))
        if minutes <= 0:
            return
        info = self.lock.read()
        if not info or self.pending_files():
            return
        since = max(self.last_activity, _num(info.get("since")))
        if time.time() - since >= minutes * 60 and self.lock.release():
            self.log(f"Lock released from '{info.get('project')}' after {minutes:g} min idle")

    # ---- input scanning --------------------------------------------------
    def pending_files(self):
        try:
            entries = [e for e in os.scandir(self.input_dir) if e.is_file()]
        except OSError:
            return []
        files = []
        for e in entries:
            low = e.name.lower()
            if e.name.startswith(IGNORED_PREFIXES) or low.endswith(IGNORED_SUFFIXES):
                continue
            try:
                files.append((e.stat().st_mtime, e.name, Path(e.path)))
            except OSError:
                continue
        files.sort()
        return [p for _, _, p in files]

    def _next_ready(self):
        """Oldest file whose size/mtime has not changed since the last scan."""
        seen, ready = {}, None
        for path in self.pending_files():
            try:
                st = path.stat()
            except OSError:
                continue
            sig = (st.st_size, st.st_mtime_ns)
            seen[str(path)] = sig
            if ready is None and self._seen.get(str(path)) == sig:
                ready = path
        self._seen = seen
        return ready

    # ---- job handling ----------------------------------------------------
    def _reject(self, path, reason, project=None):
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        dest = self.rejected_dir / f"{stamp}__{path.name}"
        try:
            shutil.move(str(path), str(dest))
            dest.with_name(dest.name + ".reason.txt").write_text(reason + "\n", "utf-8")
        except OSError as e:
            self._seen.pop(str(path), None)
            self.log(f"Could not reject {path.name} yet ({e}); will retry")
            return
        self.log(f"✖ Rejected {path.name}: {reason}")
        self._record({
            "id": stamp, "channel": self.name, "project": project or "-", "job": path.name,
            "status": "rejected", "error": reason, "exit_code": None, "profile": "-",
            "started": datetime.now().isoformat(timespec="seconds"), "duration_sec": 0,
            "out_dir": str(self.rejected_dir),
        })

    def _process(self, path):
        cfg = self.cfg
        project, short = parse_project(path.name)
        if project is None:
            if cfg.get("require_project_tag", True):
                return self._reject(path, "missing project tag — name files <project>__<job>.<ext>")
            project = "untagged"

        ok, owner = self.lock.acquire(project)
        if not ok:
            return self._reject(path, f"channel is locked by project '{owner}' — clear the channel first", project)

        profile_name, profile = self.active_profile()
        job_id = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
        out_dir = self.output_dir / f"{job_id}__{project}__{Path(short).stem}"
        out_dir.mkdir(parents=True, exist_ok=True)
        job_file = out_dir / short
        try:
            shutil.move(str(path), str(job_file))
        except OSError as e:
            shutil.rmtree(out_dir, ignore_errors=True)
            self._seen.pop(str(path), None)
            self.log(f"Could not take {path.name} yet ({e}); will retry")
            return

        started = time.time()
        with self._mutex:
            self.current = {"id": job_id, "project": project, "name": short, "started": started,
                            "out_dir": str(out_dir), "profile": profile_name, "shell": "?"}
            self.last_activity = started
        self._kill.clear()

        status, code, error, cmd, shell_name, elevated = "error", None, "", None, "-", False
        try:
            cmd, cwd, env, timeout, shell_name = self._build(job_file, out_dir, project, profile)
            with self._mutex:
                self.current["shell"] = shell_name
            elevated = bool(profile.get("elevated")) or is_elevated()
            self.log(f"▶ {project}/{short}  [{profile_name} · {shell_name}{' · elevated' if elevated else ''}]")
            if profile.get("elevated") and not is_elevated():
                status, code, error = self._run_elevated(cmd, cwd, env, timeout, out_dir)
            else:
                status, code, error = self._run_direct(cmd, cwd, env, timeout, out_dir)
        except JobError as e:
            status, error = "denied", str(e)
        except Exception as e:
            status, error = "error", f"{e!r}"

        finished = time.time()
        result = {
            "id": job_id, "channel": self.name, "project": project, "job": short,
            "profile": profile_name, "shell": shell_name, "elevated": elevated,
            "command": cmd, "status": status, "exit_code": code, "error": error,
            "started": datetime.fromtimestamp(started).isoformat(timespec="seconds"),
            "finished": datetime.fromtimestamp(finished).isoformat(timespec="seconds"),
            "duration_sec": round(finished - started, 2), "out_dir": str(out_dir),
        }
        try:
            (out_dir / "result.json").write_text(json.dumps(result, indent=2), "utf-8")
        except OSError:
            pass
        self._record(result)
        with self._mutex:
            self.current = None
            self.session_jobs += 1
            self.last_activity = time.time()
            if status != "ok":
                self._error_flag = True
        self._kill.clear()
        mark = "✔" if status == "ok" else "✖"
        detail = f" — {error}" if error else ""
        self.log(f"{mark} {project}/{short}: {status} (exit {code}, {fmt_duration(finished - started)}){detail}")

    def _shell(self, shells, name, profile, profile_name):
        shell = shells.get(name)
        if not shell:
            raise JobError(f"unknown shell '{name}'")
        if not shell.get("enabled"):
            raise JobError(f"shell '{name}' is disabled (enable it under \"shells\" in config.json)")
        allowed = [s.lower() for s in profile.get("allowed_shells", [])]
        if "*" not in allowed and name.lower() not in allowed:
            raise JobError(f"shell '{name}' is not allowed in {profile_name} mode")
        return shell

    def _build(self, job_file, out_dir, project, profile):
        shells = self.config.shells()
        profile_name = self.active_profile()[0]
        ext = job_file.suffix.lower()
        timeout = _num(profile.get("max_runtime_sec"))
        cwd = out_dir
        extra_env = {}

        if ext == ".json":
            try:
                spec = json.loads(job_file.read_text("utf-8-sig"))
            except ValueError as e:
                raise JobError(f"invalid JSON job: {e}")
            if not isinstance(spec, dict):
                raise JobError("JSON job must be an object")
            shell_name = spec.get("shell", "powershell")
            shell = self._shell(shells, shell_name, profile, profile_name)
            command = spec.get("command")
            if isinstance(command, list):
                command = "\n".join(str(c) for c in command)
            if not isinstance(command, str) or not command.strip():
                raise JobError("JSON job needs a 'command' (string or list of lines)")
            if not profile.get("allow_inline_commands"):
                raise JobError(f"inline commands are not allowed in {profile_name} mode")
            inline_ext = shell.get("inline_ext") or ".txt"
            script = out_dir / f"inline{inline_ext}"
            # Windows PowerShell 5.1 needs a BOM to read UTF-8 scripts.
            encoding = "utf-8-sig" if inline_ext == ".ps1" else "utf-8"
            with open(script, "w", encoding=encoding, newline="\n" if inline_ext == ".sh" else None) as f:
                f.write(command.rstrip() + "\n")
            if spec.get("cwd"):
                if not profile.get("allow_custom_cwd"):
                    raise JobError(f"custom cwd is not allowed in {profile_name} mode")
                cwd = Path(os.path.expandvars(str(spec["cwd"])))
                if not cwd.is_dir():
                    raise JobError(f"cwd does not exist: {cwd}")
            if "timeout" in spec:
                t = _num(spec["timeout"])
                if t > 0:  # a job may shorten its limit, never extend it
                    timeout = min(t, timeout) if timeout > 0 else t
            env = spec.get("env") or {}
            if not isinstance(env, dict):
                raise JobError("'env' must be an object")
            extra_env = {str(k): str(v) for k, v in env.items()}
        else:
            shell_name = next((n for n, s in shells.items()
                               if s.get("enabled") and ext in [x.lower() for x in s.get("extensions", [])]), None)
            if not shell_name:
                known = sorted({x for s in shells.values() if s.get("enabled") for x in s.get("extensions", [])})
                raise JobError(f"no enabled shell runs '{ext}' files (accepted: {', '.join(known + ['.json'])})")
            shell = self._shell(shells, shell_name, profile, profile_name)
            script = job_file

        fill = {"script": str(script), "policy": profile.get("execution_policy") or "RemoteSigned",
                "python": python_executable(self.config)}
        exe = str(shell["exe"]).format(**fill)
        if not (shutil.which(exe) or Path(exe).is_file()):
            raise JobError(f"'{exe}' for shell '{shell_name}' was not found")
        cmd = [exe] + [str(a).format(**fill) for a in shell.get("script_args", [])]

        if profile.get("inherit_env"):
            env = dict(os.environ)
        else:
            env = {k: v for k, v in os.environ.items() if k.upper() in SAFE_ENV}
        env.update(extra_env)
        env.update({"CLAUDERUNNER_CHANNEL": self.name, "CLAUDERUNNER_PROJECT": project,
                    "CLAUDERUNNER_OUTPUT": str(out_dir), "PYTHONIOENCODING": "utf-8"})
        return cmd, cwd, env, timeout, shell_name

    def _run_direct(self, cmd, cwd, env, timeout, out_dir):
        started = time.time()
        with open(out_dir / "stdout.log", "wb") as so, open(out_dir / "stderr.log", "wb") as se:
            try:
                proc = subprocess.Popen(cmd, cwd=str(cwd), env=env, stdout=so, stderr=se,
                                        stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
            except OSError as e:
                return "error", None, f"failed to start: {e}"
            with self._mutex:
                if self.current:
                    self.current["pid"] = proc.pid
            while True:
                try:
                    code = proc.wait(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if self._kill.is_set():
                    _kill_tree(proc)
                    return "killed", proc.returncode, "killed from dashboard"
                if timeout > 0 and time.time() - started > timeout:
                    _kill_tree(proc)
                    return "timeout", proc.returncode, f"exceeded {timeout:g}s limit"
        return ("ok" if code == 0 else "failed"), code, ""

    def _run_elevated(self, cmd, cwd, env, timeout, out_dir):
        """Run through an admin PowerShell (UAC prompt), capturing output to files.

        outer.ps1 (normal) -> Start-Process -Verb RunAs -> launcher.ps1 (admin)
        -> the job, with stdout/stderr redirected. The launcher enforces the
        timeout and watches for a .kill flag, because a normal process cannot
        kill an elevated one.
        """
        kill_flag = out_dir / ".kill"
        env_lines = "\n".join(f"$env:{k} = {_psq(v)}" for k, v in env.items()
                              if k.startswith("CLAUDERUNNER_") or k == "PYTHONIOENCODING"
                              or k not in os.environ or os.environ.get(k) != v)
        launcher = out_dir / "launcher.ps1"
        launcher.write_text(f"""$ErrorActionPreference = 'Stop'
{env_lines}
try {{
    $p = Start-Process -FilePath {_psq(cmd[0])} -ArgumentList {_psq(subprocess.list2cmdline(cmd[1:]))} `
        -WorkingDirectory {_psq(cwd)} -NoNewWindow -PassThru `
        -RedirectStandardOutput {_psq(out_dir / 'stdout.log')} -RedirectStandardError {_psq(out_dir / 'stderr.log')}
}} catch {{
    $_ | Out-File -LiteralPath {_psq(out_dir / 'launcher_error.log')}
    exit {EXIT_LAUNCH_FAILED}
}}
$null = $p.Handle
$limit = {timeout:g}
$sw = [Diagnostics.Stopwatch]::StartNew()
while (-not $p.HasExited) {{
    if (Test-Path -LiteralPath {_psq(kill_flag)}) {{ taskkill /PID $p.Id /T /F | Out-Null; exit {EXIT_KILLED} }}
    if ($limit -gt 0 -and $sw.Elapsed.TotalSeconds -gt $limit) {{ taskkill /PID $p.Id /T /F | Out-Null; exit {EXIT_TIMEOUT} }}
    Start-Sleep -Milliseconds 300
}}
$p.WaitForExit()
exit $p.ExitCode
""", "utf-8-sig")
        inner_args = f'-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "{launcher}"'
        outer = out_dir / "outer.ps1"
        outer.write_text(f"""try {{
    $p = Start-Process -FilePath 'powershell.exe' -Verb RunAs -WindowStyle Hidden -Wait -PassThru -ArgumentList {_psq(inner_args)}
}} catch {{
    Write-Output "Elevation failed or was declined: $($_.Exception.Message)"
    exit {EXIT_ELEVATION_FAILED}
}}
exit $p.ExitCode
""", "utf-8-sig")

        started = time.time()
        with open(out_dir / "launcher.log", "wb") as log:
            proc = subprocess.Popen(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
                                     "Bypass", "-File", str(outer)], stdout=log, stderr=log,
                                    stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
            with self._mutex:
                if self.current:
                    self.current["pid"] = proc.pid
            killed_at = None
            while True:
                try:
                    code = proc.wait(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if self._kill.is_set() and killed_at is None:
                    kill_flag.touch()
                    killed_at = time.time()
                # Safety net: if the launcher never reacts (e.g. UAC prompt left open).
                if killed_at and time.time() - killed_at > 15:
                    _kill_tree(proc)
                    return "killed", None, "killed from dashboard (elevated job may need manual cleanup)"
                if timeout > 0 and not killed_at and time.time() - started > timeout + 120:
                    _kill_tree(proc)
                    return "timeout", None, "no response from elevated launcher"
        if code == EXIT_ELEVATION_FAILED:
            return "error", code, "UAC elevation was declined or failed (see launcher.log)"
        if code == EXIT_LAUNCH_FAILED:
            return "error", code, "elevated shell could not start the job (see launcher_error.log)"
        if code == EXIT_KILLED or killed_at:
            return "killed", code, "killed from dashboard"
        if code == EXIT_TIMEOUT:
            return "timeout", code, f"exceeded {timeout:g}s limit"
        return ("ok" if code == 0 else "failed"), code, ""

    # ---- manual actions (dashboard) ------------------------------------
    def claim(self, project, by="dashboard"):
        if not valid_project(project):
            return False, "invalid project name (letters, digits, . _ - ; no '__')"
        ok, owner = self.lock.acquire(project, by=by)
        if ok:
            self.log(f"Channel claimed by project '{project}' ({by})")
            return True, ""
        return False, f"already locked by '{owner}'"

    def clear(self):
        """Release the project lock; pending input files are moved to rejected/."""
        if not self._work_lock.acquire(timeout=1.0):
            return False, "a job is running — kill it or wait for it to finish first"
        try:
            pending = self.pending_files()
            for path in pending:
                self._reject(path, "channel cleared before this job ran", parse_project(path.name)[0])
            owner = self.lock.owner()
            self.lock.release()
            self._seen = {}
            with self._mutex:
                self.last_activity = time.time()
            self.log(f"Channel cleared (lock '{owner or '-'}' released, {len(pending)} pending moved to rejected)")
            return True, ""
        finally:
            self._work_lock.release()

    def snapshot(self):
        with self._mutex:
            snap = {
                "name": self.name,
                "watching": self.watching,
                "started_at": self.started_at,
                "stop_reason": self.stop_reason,
                "session_jobs": self.session_jobs,
                "totals": dict(self.totals),
                "current": dict(self.current) if self.current else None,
                "logs": list(self.logs),
                "log_seq": self.log_seq,
                "history": list(self.history),
            }
        snap["lock"] = self.lock.read()
        snap["pending"] = len(self.pending_files())
        snap["mode"] = self.active_profile()[0]
        snap["auto_disconnect"] = self.auto_disconnect_summary()
        return snap
