"""Job-file naming rules and the file-based project lock."""
import json
import sys
import threading
import time

import pytest

from claude_runner.channel import ChannelLock, _psq, fmt_duration, parse_project, valid_project


@pytest.mark.parametrize("filename, expected", [
    ("website__build.ps1", ("website", "build.ps1")),
    ("my-proj.v2__deploy.json", ("my-proj.v2", "deploy.json")),
    ("a__b__c.ps1", ("a", "b__c.ps1")),          # the first '__' ends the project tag
    ("build.ps1", (None, "build.ps1")),          # untagged
    ("__build.ps1", (None, "__build.ps1")),      # a tag cannot be empty
    ("-proj__build.ps1", (None, "-proj__build.ps1")),
    ("web__", (None, "web__")),                  # a tag with no job name is not a job
])
def test_parse_project(filename, expected):
    assert parse_project(filename) == expected


@pytest.mark.parametrize("project, ok", [
    ("website", True), ("my-proj.v2", True), ("A1", True),
    ("", False), (None, False), ("a__b", False), ("-web", False), ("two words", False), ("web/..", False),
])
def test_valid_project(project, ok):
    assert valid_project(project) is ok


@pytest.mark.parametrize("seconds, text", [(5, "5s"), (65, "1m05s"), (3700, "1h01m"), (-3, "0s"), (59.9, "59s")])
def test_fmt_duration(seconds, text):
    assert fmt_duration(seconds) == text


def test_powershell_quoting_doubles_single_quotes():
    assert _psq("it's") == "'it''s'"
    assert _psq(r"C:\Program Files\x") == r"'C:\Program Files\x'"


# ---------------------------------------------------------------- lock ----
def test_free_channel_has_no_owner(tmp_path):
    lock = ChannelLock(tmp_path)
    assert lock.read() is None
    assert lock.owner() is None


def test_first_project_takes_the_lock(tmp_path):
    lock = ChannelLock(tmp_path)
    assert lock.acquire("website", by="submit") == (True, "website")
    info = json.loads((tmp_path / "channel.lock").read_text("utf-8"))
    assert info["project"] == "website" and info["by"] == "submit" and info["since"] > 0


def test_same_project_may_reacquire_but_another_is_refused(tmp_path):
    lock = ChannelLock(tmp_path)
    lock.acquire("website")
    assert lock.acquire("website") == (True, "website")
    assert lock.acquire("api") == (False, "website")
    assert lock.owner() == "website"          # the refused attempt changed nothing


def test_lock_is_shared_between_lock_objects(tmp_path):
    """submit.py is a separate process; it sees the lock through the file alone."""
    ChannelLock(tmp_path).acquire("website")
    assert ChannelLock(tmp_path).acquire("api") == (False, "website")


def test_release(tmp_path):
    lock = ChannelLock(tmp_path)
    lock.acquire("website")
    assert lock.release() is True
    assert lock.release() is False            # already free
    assert lock.acquire("api") == (True, "api")


def test_corrupt_lock_file_blocks_instead_of_being_taken_over(tmp_path):
    (tmp_path / "channel.lock").write_text("not json", "utf-8")
    lock = ChannelLock(tmp_path)
    assert lock.read()["project"] == "?"
    assert lock.acquire("website") == (False, "?")


def test_only_one_of_many_racing_projects_wins(tmp_path):
    barrier = threading.Barrier(8)
    results = {}

    def claim(i):
        barrier.wait()
        results[i] = ChannelLock(tmp_path).acquire(f"proj{i}")[0]

    threads = [threading.Thread(target=claim, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    winners = [i for i, won in results.items() if won]
    assert len(winners) == 1
    assert ChannelLock(tmp_path).owner() == f"proj{winners[0]}"


# On Windows a file cannot be deleted while someone has it open, and the dashboard and
# `submit.py status` open the lock file to read it. A release that met a reader used to raise,
# which the watcher reported as a crash, leaving the channel locked.
def hold_open(path, seconds):
    handle = open(path, "r", encoding="utf-8")
    timer = threading.Timer(seconds, handle.close)
    timer.start()
    return timer


def test_release_waits_for_a_reader_to_let_go_of_the_lock_file(tmp_path):
    lock = ChannelLock(tmp_path)
    lock.acquire("website")
    timer = hold_open(lock.path, 0.15)
    try:
        assert lock.release() is True
        assert lock.owner() is None and lock.release() is False
    finally:
        timer.join()


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows keeps an open file from being deleted")
def test_release_gives_up_quietly_when_the_lock_file_stays_busy(tmp_path, monkeypatch):
    monkeypatch.setattr(ChannelLock, "RELEASE_WAIT_SEC", 0.1)
    lock = ChannelLock(tmp_path)
    lock.acquire("website")
    timer = hold_open(lock.path, 0.6)
    try:
        assert lock.release() is False                          # no exception, and the lock is intact
        assert lock.owner() == "website"
    finally:
        timer.join()
    assert lock.release() is True


def test_release_holds_up_under_a_steady_stream_of_readers(tmp_path):
    lock = ChannelLock(tmp_path)
    stop = threading.Event()

    def reader():                                               # what a dashboard refresh does
        while not stop.is_set():
            lock.owner()
            time.sleep(0.001)

    readers = [threading.Thread(target=reader) for _ in range(3)]
    for t in readers:
        t.start()
    try:
        for _ in range(100):
            assert lock.acquire("website") == (True, "website")
            assert lock.release() is True
    finally:
        stop.set()
        for t in readers:
            t.join()
