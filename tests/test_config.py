"""config.json: defaults, merging, validation and persistence."""
import json

import pytest

from claude_runner.config import Config, ConfigError


def test_first_run_writes_three_channels_with_safe_defaults(tmp_path):
    cfg = Config(tmp_path / "config.json")
    assert cfg.channel_names() == ["ch1", "ch2", "ch3"]
    saved = json.loads((tmp_path / "config.json").read_text("utf-8"))
    assert list(saved["channels"]) == ["ch1", "ch2", "ch3"]

    perms = cfg.channel("ch1")["permissions"]
    assert perms["admin_enabled"] is False
    user, admin = perms["user"], perms["admin"]
    assert user["allowed_shells"] == ["powershell"]
    assert user["elevated"] is False
    assert user["execution_policy"] == "RemoteSigned"
    assert user["max_runtime_sec"] == 300
    assert user["allow_inline_commands"] is False
    assert user["allow_custom_cwd"] is False
    assert user["inherit_env"] is False
    assert admin["elevated"] is True and admin["execution_policy"] == "Bypass"


def test_only_powershell_is_enabled_by_default(tmp_path):
    shells = Config(tmp_path / "config.json").shells()
    assert [name for name, s in shells.items() if s["enabled"]] == ["powershell"]


def test_partial_config_is_filled_from_defaults(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"channels": {"only": {"permissions": {"user": {"max_runtime_sec": 5}}}}}), "utf-8")
    cfg = Config(path)
    assert cfg.channel_names() == ["only"]
    ch = cfg.channel("only")
    assert ch["permissions"]["user"]["max_runtime_sec"] == 5             # kept
    assert ch["permissions"]["user"]["execution_policy"] == "RemoteSigned"  # filled in
    assert ch["permissions"]["admin"]["elevated"] is True
    assert ch["auto_disconnect"]["max_jobs"] == 0
    assert "powershell" in cfg.shells()


def test_unknown_keys_survive_a_reload(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"channels": {"ch1": {"note": "mine"}}, "extra": 1}), "utf-8")
    cfg = Config(path)
    assert cfg.channel("ch1")["note"] == "mine"
    assert json.loads(path.read_text("utf-8"))["extra"] == 1


def test_config_saved_with_a_bom_still_loads(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"channels": {"ch9": {}}}), "utf-8-sig")
    assert Config(path).channel_names() == ["ch9"]


def test_invalid_json_is_reported_not_overwritten(tmp_path):
    path = tmp_path / "config.json"
    path.write_text("{ not json", "utf-8")
    with pytest.raises(ConfigError):
        Config(path)
    assert path.read_text("utf-8") == "{ not json"


def test_channel_returns_a_copy(tmp_path):
    cfg = Config(tmp_path / "config.json")
    cfg.channel("ch1")["permissions"]["admin_enabled"] = True
    assert cfg.channel("ch1")["permissions"]["admin_enabled"] is False


def test_add_channel_names(tmp_path):
    cfg = Config(tmp_path / "config.json")
    assert cfg.add_channel() == "ch4"
    assert cfg.add_channel("build-1") == "build-1"
    assert cfg.channel_names() == ["ch1", "ch2", "ch3", "ch4", "build-1"]
    with pytest.raises(ConfigError):
        cfg.add_channel("ch4")                 # duplicate
    for bad in ("bad name", "../up", "x" * 33, "-lead"):
        with pytest.raises(ConfigError):
            cfg.add_channel(bad)
    assert Config(tmp_path / "config.json").channel_names()[-1] == "build-1"   # persisted


def test_set_admin_is_persisted(tmp_path):
    path = tmp_path / "config.json"
    Config(path).set_admin("ch2", True)
    reloaded = Config(path)
    assert reloaded.channel("ch2")["permissions"]["admin_enabled"] is True
    assert reloaded.channel("ch1")["permissions"]["admin_enabled"] is False   # per channel
