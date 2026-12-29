"""What happens to one job file: run, reject or deny, and what is left on disk."""
import json
import sys
import time
from pathlib import Path

import pytest

import claude_runner.channel as channel_mod
from conftest import needs_powershell, read_log

ALLOW_INLINE = {"permissions": {"user": {"allow_inline_commands": True}}}


def job_dir(entry):
    return Path(entry["out_dir"])


# --------------------------------------------------------- running jobs ---
@needs_powershell
def test_ok_job_leaves_script_output_and_result(make_channel, run_job):
    ch = make_channel()
    entry = run_job(ch, "website__build.ps1", "Write-Output 'built 61 pages'\n")

    assert entry["status"] == "ok" and entry["exit_code"] == 0
    assert entry["project"] == "website" and entry["job"] == "build.ps1"
    assert entry["profile"] == "user" and entry["shell"] == "powershell"
    # "elevated" records the rights the job really had: true when the runner itself is an admin process
    assert entry["elevated"] is channel_mod.is_elevated()
    out = job_dir(entry)
    assert out.parent == ch.output_dir and out.name.endswith("__website__build")
    assert (out / "build.ps1").exists()                       # the job file travels with its output
    assert "built 61 pages" in read_log(out / "stdout.log")
    assert json.loads((out / "result.json").read_text("utf-8")) == entry
    assert ch.pending_files() == []
    assert ch.lock.owner() == "website"                       # the first job locks the channel
    assert ch.totals == {"ok": 1, "failed": 0, "rejected": 0}


@needs_powershell
def test_job_runs_in_its_output_folder_and_knows_where_it_is(make_channel, run_job):
    ch = make_channel()
    entry = run_job(ch, "website__where.ps1", "\n".join([
        'Write-Output "$env:CLAUDERUNNER_CHANNEL|$env:CLAUDERUNNER_PROJECT"',
        "if ((Get-Location).Path -eq $env:CLAUDERUNNER_OUTPUT) { Write-Output 'cwd-ok' }",
        "'made here' | Out-File -FilePath (Join-Path $env:CLAUDERUNNER_OUTPUT 'artifact.txt')",
    ]) + "\n")
    out = read_log(job_dir(entry) / "stdout.log")
    assert "ch1|website" in out and "cwd-ok" in out
    assert (job_dir(entry) / "artifact.txt").exists()


@needs_powershell
def test_failing_job_records_its_exit_code_and_stderr(make_channel, run_job):
    ch = make_channel()
    entry = run_job(ch, "website__lint.ps1", "[Console]::Error.WriteLine('2 problems')\nexit 3\n")
    assert entry["status"] == "failed" and entry["exit_code"] == 3
    assert "2 problems" in read_log(job_dir(entry) / "stderr.log")
    assert ch.totals["failed"] == 1


@needs_powershell
def test_job_over_its_time_limit_is_killed(make_channel, run_job):
    ch = make_channel(permissions={"user": {"max_runtime_sec": 1}})
    started = time.time()
    entry = run_job(ch, "website__slow.ps1", "Start-Sleep -Seconds 60\n")
    assert entry["status"] == "timeout" and "exceeded 1s limit" in entry["error"]
    assert time.time() - started < 30


@needs_powershell
def test_user_mode_job_does_not_see_the_callers_environment(make_channel, run_job, monkeypatch):
    monkeypatch.setenv("CR_TEST_SECRET", "s3cret")
    ch = make_channel()
    script = "if ($env:CR_TEST_SECRET) { Write-Output 'LEAKED' } else { Write-Output 'clean' }\n"
    assert "clean" in read_log(job_dir(run_job(ch, "website__env.ps1", script)) / "stdout.log")


@needs_powershell
def test_inline_json_job_runs_when_the_profile_allows_it(make_channel, run_job):
    ch = make_channel(**ALLOW_INLINE)
    spec = {"shell": "powershell", "command": ["Write-Output 'line one'", "Write-Output $env:EXAMPLE_FLAG"],
            "env": {"EXAMPLE_FLAG": "flag-7"}}
    entry = run_job(ch, "website__inline.json", json.dumps(spec))
    assert entry["status"] == "ok"
    out = read_log(job_dir(entry) / "stdout.log")
    assert "line one" in out and "flag-7" in out
    assert (job_dir(entry) / "inline.ps1").exists()


def test_python_shell_runs_once_enabled_and_allowed(config, make_channel, run_job):
    config.data["shells"]["python"]["enabled"] = True
    config.data["python_executable"] = sys.executable
    config.save()
    ch = make_channel(permissions={"user": {"allowed_shells": ["powershell", "python"]}})
    entry = run_job(ch, "website__hello.py", "print('hi from python')\n")
    assert entry["status"] == "ok" and entry["shell"] == "python"
    assert "hi from python" in read_log(job_dir(entry) / "stdout.log")


# ----------------------------------------------------------- rejections ---
def test_untagged_file_is_rejected_with_a_reason_and_never_run(make_channel, run_job):
    ch = make_channel()
    entry = run_job(ch, "build.ps1", "Write-Output 'should not run'\n")
    assert entry["status"] == "rejected" and "missing project tag" in entry["error"]
    moved = [p.name for p in ch.rejected_dir.iterdir()]
    assert len(moved) == 2
    reason = next(p for p in ch.rejected_dir.iterdir() if p.name.endswith(".reason.txt"))
    assert "missing project tag" in reason.read_text("utf-8")
    assert list(ch.output_dir.iterdir()) == []
    assert ch.lock.owner() is None and ch.pending_files() == []
    assert ch.totals["rejected"] == 1


@needs_powershell
def test_untagged_file_runs_when_the_tag_is_not_required(make_channel, run_job):
    ch = make_channel(require_project_tag=False)
    entry = run_job(ch, "build.ps1", "Write-Output 'ran'\n")
    assert entry["status"] == "ok" and entry["project"] == "untagged"
    assert ch.lock.owner() == "untagged"


def test_another_projects_file_is_rejected_while_the_channel_is_locked(make_channel, run_job):
    ch = make_channel()
    assert ch.claim("website") == (True, "")
    entry = run_job(ch, "api__deploy.ps1", "Write-Output 'should not run'\n")
    assert entry["status"] == "rejected" and "locked by project 'website'" in entry["error"]
    assert entry["project"] == "api"
    assert list(ch.output_dir.iterdir()) == []
    assert ch.lock.owner() == "website"


def test_claim_rejects_bad_names_and_second_owners(make_channel):
    ch = make_channel()
    assert ch.claim("bad__name")[0] is False
    assert ch.claim("website") == (True, "")
    ok, why = ch.claim("api")
    assert ok is False and "website" in why


# -------------------------------------------------- permission profiles ---
def denied(ch, run_job, filename, body):
    entry = run_job(ch, filename, body)
    assert entry["status"] == "denied", entry
    assert not (job_dir(entry) / "stdout.log").exists()        # nothing was started
    assert json.loads((job_dir(entry) / "result.json").read_text("utf-8"))["status"] == "denied"
    return entry["error"]


def test_inline_commands_are_denied_in_user_mode(make_channel, run_job):
    ch = make_channel()
    error = denied(ch, run_job, "website__inline.json", json.dumps({"command": "Write-Output 'x'"}))
    assert error == "inline commands are not allowed in user mode"
    assert ch.totals["failed"] == 1


def test_custom_working_directory_is_denied_unless_allowed(make_channel, run_job, tmp_path):
    ch = make_channel(**ALLOW_INLINE)
    spec = json.dumps({"command": "Get-Location", "cwd": str(tmp_path)})
    assert denied(ch, run_job, "website__cwd.json", spec) == "custom cwd is not allowed in user mode"


@pytest.mark.parametrize("body, message", [
    ("{ not json", "invalid JSON job"),
    ("[1, 2]", "JSON job must be an object"),
    ('{"shell": "powershell"}', "JSON job needs a 'command'"),
    ('{"command": "   "}', "JSON job needs a 'command'"),
    ('{"shell": "zsh", "command": "x"}', "unknown shell 'zsh'"),
    ('{"shell": "pwsh", "command": "x"}', "shell 'pwsh' is disabled"),
    ('{"command": "x", "env": ["A=1"]}', "'env' must be an object"),
])
def test_malformed_json_jobs_are_denied(make_channel, run_job, body, message):
    ch = make_channel(**ALLOW_INLINE)
    assert message in denied(ch, run_job, "website__bad.json", body)


def test_shell_must_be_enabled_and_allowed_for_the_profile(config, make_channel, run_job):
    ch = make_channel()
    assert "no enabled shell runs '.py' files" in denied(ch, run_job, "website__a.py", "print(1)\n")
    assert "no enabled shell runs '.txt' files" in denied(ch, run_job, "website__notes.txt", "hello\n")

    config.data["shells"]["python"]["enabled"] = True
    config.save()
    assert denied(ch, run_job, "website__b.py", "print(1)\n") == "shell 'python' is not allowed in user mode"


def test_missing_shell_executable_is_denied(config, make_channel, run_job):
    config.data["shells"]["powershell"]["exe"] = "no-such-shell-for-tests.exe"
    config.save()
    ch = make_channel()
    assert "was not found" in denied(ch, run_job, "website__build.ps1", "Write-Output 'x'\n")


# ------------------------------------------- how a job's command is built --
def build(ch, tmp_path, filename, body):
    job_file = tmp_path / filename
    job_file.write_text(body, "utf-8")
    profile_name, profile = ch.active_profile()
    return (profile_name,) + ch._build(job_file, tmp_path, "website", profile)


@needs_powershell
def test_powershell_command_line_carries_the_profiles_execution_policy(make_channel, tune, tmp_path):
    ch = make_channel()
    _, cmd, cwd, _, timeout, shell = build(ch, tmp_path, "build.ps1", "'x'\n")
    assert cmd[0] == "powershell.exe" and cmd[-2:] == ["-File", str(tmp_path / "build.ps1")]
    assert cmd[cmd.index("-ExecutionPolicy") + 1] == "RemoteSigned"
    assert "-NonInteractive" in cmd and cwd == tmp_path and timeout == 300 and shell == "powershell"

    tune("ch1", permissions={"user": {"execution_policy": "AllSigned"}})
    assert build(ch, tmp_path, "build.ps1", "'x'\n")[1][cmd.index("-ExecutionPolicy") + 1] == "AllSigned"


@needs_powershell
def test_environment_is_minimal_unless_the_profile_inherits_it(make_channel, tune, tmp_path, monkeypatch):
    monkeypatch.setenv("CR_TEST_SECRET", "s3cret")
    ch = make_channel()
    env = build(ch, tmp_path, "build.ps1", "'x'\n")[3]
    assert "CR_TEST_SECRET" not in env
    assert env["CLAUDERUNNER_CHANNEL"] == "ch1" and env["CLAUDERUNNER_PROJECT"] == "website"
    assert env["CLAUDERUNNER_OUTPUT"] == str(tmp_path)
    assert any(k.upper() == "PATH" for k in env)               # enough left for the shell to start

    tune("ch1", permissions={"user": {"inherit_env": True}})
    assert build(ch, tmp_path, "build.ps1", "'x'\n")[3]["CR_TEST_SECRET"] == "s3cret"


@needs_powershell
def test_a_job_may_shorten_its_time_limit_but_never_extend_it(make_channel, tmp_path):
    ch = make_channel(**ALLOW_INLINE)

    def limit(spec_timeout):
        spec = {"command": "x"}
        if spec_timeout is not None:
            spec["timeout"] = spec_timeout
        return build(ch, tmp_path, "t.json", json.dumps(spec))[4]

    assert limit(None) == 300
    assert limit(5) == 5
    assert limit(9999) == 300
    assert limit(0) == 300 and limit(-1) == 300 and limit("soon") == 300


@needs_powershell
def test_admin_switch_selects_the_admin_profile(config, make_channel, tmp_path):
    # the admin profile is made non-elevated here so the test can build a command without UAC
    ch = make_channel(permissions={"admin": {"elevated": False}})
    assert ch.active_profile()[0] == "user"
    config.set_admin("ch1", True)
    name, cmd, cwd, env, timeout, _ = build(ch, tmp_path, "t.json", json.dumps({"command": "x", "cwd": str(tmp_path)}))
    assert name == "admin"
    assert cmd[cmd.index("-ExecutionPolicy") + 1] == "Bypass"
    assert timeout == 3600 and cwd == tmp_path
    assert config.channel("ch2")["permissions"]["admin_enabled"] is False    # other channels stay in user mode


# -------------------------------------------------------------- history ---
def test_history_and_totals_survive_a_restart(config, make_channel, run_job):
    ch = make_channel()
    run_job(ch, "build.ps1", "'x'\n")                                           # rejected: no tag
    run_job(ch, "website__inline.json", json.dumps({"command": "x"}))           # denied
    assert ch.totals == {"ok": 0, "failed": 1, "rejected": 1}

    again = make_channel()
    assert again.totals == {"ok": 0, "failed": 1, "rejected": 1}
    assert [e["status"] for e in again.history] == ["rejected", "denied"]


# ------------------------------------------------- runner already admin ---
@needs_powershell
def test_runner_that_is_already_admin_runs_jobs_directly(monkeypatch, config, make_channel, run_job):
    """Started "as administrator" (or on a CI machine), there is no UAC prompt to raise: both profiles
    run in the runner's own process tree, and history records that the job had admin rights."""
    monkeypatch.setattr(channel_mod, "is_elevated", lambda: True)
    ch = make_channel()
    entry = run_job(ch, "website__as_user.ps1", "Write-Output 'ok'\n")
    assert entry["status"] == "ok" and entry["profile"] == "user" and entry["elevated"] is True

    config.set_admin("ch1", True)
    entry = run_job(ch, "website__as_admin.ps1", "Write-Output 'ok'\n")      # never_elevate would fail a UAC attempt
    assert entry["status"] == "ok" and entry["profile"] == "admin" and entry["elevated"] is True
