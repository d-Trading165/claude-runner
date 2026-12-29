"""The watcher thread: picking up files, auto-disconnect, lock release, kill and clear."""
import time
from datetime import datetime

import pytest

from claude_runner import client
from claude_runner.manager import RunnerManager
from conftest import needs_powershell, wait_for

QUICK = "Write-Output 'ok'\n"
FAIL = "exit 1\n"
LONG = "Start-Sleep -Seconds 120\n"


def drop(ch, filename, body=QUICK):
    path = ch.input_dir / filename
    path.write_text(body, "utf-8")
    return path


def statuses(ch):
    return [e["status"] for e in ch.snapshot()["history"]]


def wait_stopped(ch):
    wait_for(lambda: not ch.watching, what="the watcher to stop")
    ch.join(5)
    return ch.stop_reason


# ------------------------------------------------------------- pick-up ----
@needs_powershell
def test_watcher_runs_a_submitted_job(home, config, make_channel, tmp_path):
    ch = make_channel()
    job = tmp_path / "build.ps1"
    job.write_text(QUICK, "utf-8")
    assert ch.start() is True
    assert ch.start() is False                                  # already watching
    client.submit("ch1", "website", job)
    wait_for(lambda: statuses(ch) == ["ok"], what="the job to finish")
    snap = ch.snapshot()
    assert snap["watching"] is True and snap["session_jobs"] == 1 and snap["pending"] == 0
    assert snap["lock"]["project"] == "website" and snap["mode"] == "user" and snap["current"] is None

    ch.stop("test over")
    assert wait_stopped(ch) == "test over"
    assert ch.lock.owner() == "website"                         # stopping does not release the lock


def test_half_written_and_hidden_files_are_left_alone(make_channel):
    ch = make_channel()
    for name in ("website__big.ps1.part", "website__big.ps1.tmp", ".website__x.ps1", "~website__y.ps1"):
        drop(ch, name)
    assert ch.pending_files() == []
    ch.start()
    time.sleep(1.0)
    assert statuses(ch) == [] and len(list(ch.input_dir.iterdir())) == 4


def test_file_dropped_in_by_hand_for_another_project_is_rejected(make_channel):
    ch = make_channel()
    ch.claim("website")
    ch.start()
    drop(ch, "api__deploy.ps1")
    wait_for(lambda: statuses(ch) == ["rejected"], what="the foreign file to be rejected")
    assert ch.pending_files() == [] and list(ch.output_dir.iterdir()) == []
    assert ch.watching is True                                  # a rejection is not a job failure


# ------------------------------------------------------ auto-disconnect ---
@needs_powershell
def test_stops_after_max_jobs_and_leaves_the_rest_queued(make_channel):
    ch = make_channel(auto_disconnect={"max_jobs": 1})
    drop(ch, "website__one.ps1")
    time.sleep(0.05)
    drop(ch, "website__two.ps1")
    ch.start()
    assert wait_stopped(ch) == "auto-disconnect: ran 1 job(s)"
    assert statuses(ch) == ["ok"]
    assert [p.name for p in ch.pending_files()] == ["website__two.ps1"]


@needs_powershell
def test_stops_after_a_failed_job_when_asked_to(make_channel):
    ch = make_channel(auto_disconnect={"stop_on_error": True})
    drop(ch, "website__bad.ps1", FAIL)
    ch.start()
    assert wait_stopped(ch) == "auto-disconnect: a job failed"
    assert statuses(ch) == ["failed"]


@needs_powershell
def test_stops_when_the_queue_empties_but_not_before_the_first_job(make_channel):
    ch = make_channel(auto_disconnect={"stop_when_queue_empty": True})
    ch.start()
    time.sleep(1.0)
    assert ch.watching is True                                  # an empty queue at start is not "done"
    drop(ch, "website__only.ps1")
    assert wait_stopped(ch) == "auto-disconnect: queue empty"
    assert statuses(ch) == ["ok"]


def test_stops_when_idle(make_channel):
    ch = make_channel(auto_disconnect={"idle_minutes": 0.01})   # 0.6 s
    ch.start()
    assert wait_stopped(ch).startswith("auto-disconnect: idle for")


@needs_powershell
def test_session_limit_waits_for_the_running_job(make_channel):
    ch = make_channel(auto_disconnect={"max_session_minutes": 0.01})   # 0.6 s
    drop(ch, "website__slowish.ps1", "Start-Sleep -Seconds 3\nWrite-Output 'finished'\n")
    ch.start()
    assert wait_stopped(ch).startswith("auto-disconnect: session limit")
    assert statuses(ch) == ["ok"]                               # the job was not cut off


def test_stop_at_rolls_over_to_the_next_day(make_channel):
    ch = make_channel()
    ch.started_at = datetime(2026, 1, 5, 14, 30).timestamp()
    assert datetime.fromtimestamp(ch._stop_at_ts("18:00")) == datetime(2026, 1, 5, 18, 0)
    assert datetime.fromtimestamp(ch._stop_at_ts("09:00")) == datetime(2026, 1, 6, 9, 0)
    assert ch._stop_at_ts("") is None and ch._stop_at_ts("25:99") is None and ch._stop_at_ts("soon") is None


def test_auto_disconnect_summary(make_channel, tune):
    ch = make_channel()
    assert ch.auto_disconnect_summary() == "off"
    tune("ch1", auto_disconnect={"max_jobs": 5, "stop_at": "18:00", "stop_on_error": True})
    assert ch.auto_disconnect_summary() == "5 jobs · at 18:00 · on error"


# --------------------------------------------------------- lock release ---
def test_lock_is_released_on_disconnect_when_asked_to(make_channel):
    ch = make_channel(release_on_disconnect=True)
    ch.claim("website")
    ch.start()
    ch.stop("done")
    wait_stopped(ch)
    assert ch.lock.owner() is None


@needs_powershell
def test_lock_is_kept_on_disconnect_while_jobs_are_still_queued(make_channel):
    ch = make_channel(release_on_disconnect=True, auto_disconnect={"max_jobs": 1})
    drop(ch, "website__one.ps1")
    time.sleep(0.05)
    drop(ch, "website__two.ps1")
    ch.start()
    wait_stopped(ch)
    assert len(ch.pending_files()) == 1
    assert ch.lock.owner() == "website"                         # work is still queued for this project


def test_idle_lock_is_auto_released_while_still_watching(make_channel):
    ch = make_channel(auto_release_idle_min=0.01)               # 0.6 s
    ch.claim("website")
    ch.start()
    wait_for(lambda: ch.lock.owner() is None, what="the idle lock to be released")
    assert ch.watching is True


# ---------------------------------------------------------- kill / clear --
@needs_powershell
def test_kill_stops_the_running_job_and_clear_is_refused_meanwhile(make_channel):
    ch = make_channel()
    assert ch.kill_current() is False                           # nothing running
    drop(ch, "website__long.ps1", LONG)
    ch.start()
    wait_for(lambda: (ch.snapshot()["current"] or {}).get("pid"), what="the job to start")

    ok, why = ch.clear()
    assert ok is False and "a job is running" in why
    assert ch.lock.owner() == "website"

    assert ch.kill_current() is True
    wait_for(lambda: statuses(ch) == ["killed"], what="the job to be killed")
    assert ch.watching is True                                  # the watcher survives a kill


def test_clear_releases_the_lock_and_moves_pending_jobs_aside(make_channel):
    ch = make_channel()
    ch.claim("website")
    drop(ch, "website__a.ps1")
    drop(ch, "website__b.ps1")
    assert ch.clear() == (True, "")
    assert ch.lock.owner() is None and ch.pending_files() == []
    reasons = [p for p in ch.rejected_dir.iterdir() if p.name.endswith(".reason.txt")]
    assert len(reasons) == 2 and "channel cleared" in reasons[0].read_text("utf-8")
    assert ch.claim("api") == (True, "")                        # free for the next project


# -------------------------------------------------------------- manager ---
def test_manager_owns_one_channel_per_config_entry(home, config):
    manager = RunnerManager(config)
    assert list(manager.channels) == ["ch1", "ch2", "ch3"]
    assert manager.add_channel() == "ch4"
    assert (home / "channels" / "ch4" / "input").is_dir()
    assert manager.any_running_job() is False

    manager.autostart()
    assert not any(c.watching for c in manager.channels.values())   # autostart is off by default
    manager.start_all()
    assert all(c.watching for c in manager.channels.values())
    manager.stop_all(reason="manager test")
    manager.join_all(10)
    assert all(c.stop_reason == "manager test" for c in manager.channels.values())
