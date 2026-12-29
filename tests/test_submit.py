"""The submission API (claude_runner.client) and the submit.py command line."""
import pytest

import submit as submit_cli
from claude_runner import client
from claude_runner.channel import ChannelLock


@pytest.fixture
def job(tmp_path):
    path = tmp_path / "build.ps1"
    path.write_text("Write-Output 'hi'\n", "utf-8")
    return path


def inputs(home, channel):
    folder = home / "channels" / channel / "input"
    return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []


# ------------------------------------------------------------ client API --
def test_submit_queues_the_file_under_the_project_tag(home, config, job):
    channel, path = client.submit("ch1", "website", job)
    assert channel == "ch1"
    assert path == home / "channels" / "ch1" / "input" / "website__build.ps1"
    assert path.read_text("utf-8") == job.read_text("utf-8")
    assert job.exists()                                    # copied, not moved
    assert inputs(home, "ch1") == ["website__build.ps1"]   # no .part file left behind
    assert ChannelLock(home / "channels" / "ch1").owner() == "website"


def test_second_project_is_blocked_and_writes_nothing(home, config, job):
    client.submit("ch1", "website", job)
    with pytest.raises(client.ChannelBusy, match="website"):
        client.submit("ch1", "api", job)
    assert inputs(home, "ch1") == ["website__build.ps1"]


def test_owner_can_queue_more_jobs_but_not_the_same_name_twice(home, config, job):
    client.submit("ch1", "website", job)
    client.submit("ch1", "website", job, name="test.ps1")
    assert inputs(home, "ch1") == ["website__build.ps1", "website__test.ps1"]
    with pytest.raises(FileExistsError):
        client.submit("ch1", "website", job)


def test_a_file_that_already_carries_the_tag_is_not_tagged_twice(home, config, tmp_path):
    tagged = tmp_path / "website__deploy.ps1"
    tagged.write_text("'x'\n", "utf-8")
    client.submit("ch1", "website", tagged)
    assert inputs(home, "ch1") == ["website__deploy.ps1"]


def test_auto_prefers_the_projects_own_channel_then_the_first_free_one(home, config, job):
    assert client.submit("auto", "website", job)[0] == "ch1"
    assert client.submit("auto", "api", job)[0] == "ch2"
    assert client.submit("auto", "website", job, name="again.ps1")[0] == "ch1"
    assert client.submit("auto", "docs", job)[0] == "ch3"
    with pytest.raises(client.ChannelBusy, match="all channels"):
        client.submit("auto", "fourth", job)


def test_release_needs_the_owner_or_force(home, config):
    client.claim("ch1", "website")
    with pytest.raises(client.ChannelBusy):
        client.release("ch1", "api")
    assert ChannelLock(home / "channels" / "ch1").owner() == "website"
    assert client.release("ch1", "api", force=True) is True
    assert client.release("ch1", "website") is False       # already free
    assert client.claim("ch1", "api") == "ch1"


@pytest.mark.parametrize("project", ["", "a__b", "two words", "-x"])
def test_invalid_project_names_are_refused(home, config, job, project):
    with pytest.raises(ValueError):
        client.submit("ch1", project, job)
    assert inputs(home, "ch1") == []


def test_unknown_channel_and_missing_file(home, config, job, tmp_path):
    with pytest.raises(ValueError, match="unknown channel"):
        client.submit("nope", "website", job)
    with pytest.raises(FileNotFoundError):
        client.submit("ch1", "website", tmp_path / "missing.ps1")
    assert ChannelLock(home / "channels" / "ch1").owner() is None   # a failed submit claims nothing


def test_status_reports_owner_and_queue(home, config, job):
    client.submit("ch2", "api", job)
    (home / "channels" / "ch2" / "input" / ".api__big.ps1.part").write_text("partial", "utf-8")
    rows = {r["channel"]: r for r in client.status()}
    assert rows["ch1"] == {"channel": "ch1", "owner": None, "pending": 0}
    assert rows["ch2"] == {"channel": "ch2", "owner": "api", "pending": 1}   # the .part file is not counted


# ------------------------------------------------------------ submit.py ---
def test_cli_status(home, config, capsys):
    assert submit_cli.main(["status"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 3 and out[0].startswith("ch1") and "free" in out[0]


def test_cli_submit_ok_then_blocked_exit_code_2(home, config, job, capsys):
    assert submit_cli.main(["submit", "ch1", "website", str(job)]) == 0
    assert "queued on ch1" in capsys.readouterr().out
    assert submit_cli.main(["submit", "ch1", "api", str(job)]) == 2
    assert "BLOCKED" in capsys.readouterr().err
    assert inputs(home, "ch1") == ["website__build.ps1"]


def test_cli_errors_exit_code_1(home, config, job, tmp_path, capsys):
    assert submit_cli.main(["submit", "ch1", "website", str(tmp_path / "missing.ps1")]) == 1
    assert submit_cli.main(["submit", "nope", "website", str(job)]) == 1
    assert submit_cli.main(["claim", "ch1", "bad__name"]) == 1
    assert capsys.readouterr().err.count("error:") == 3


def test_cli_claim_and_release(home, config, capsys):
    assert submit_cli.main(["claim", "ch3", "docs"]) == 0
    assert submit_cli.main(["release", "ch3", "api"]) == 2            # not the owner
    assert submit_cli.main(["release", "ch3", "api", "--force"]) == 0
    assert submit_cli.main(["release", "ch3", "docs"]) == 0
    assert "channel was not locked" in capsys.readouterr().out
