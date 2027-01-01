import json
import stat

import pytest

from websdr.keep import Keep, config_file, data_dir


def test_values_survive_and_are_private(tmp_path):
    p = tmp_path / "x" / "aprsis.json"
    k = Keep(p, {"show": False, "passcode": None})
    k.update(show=True, passcode=123)
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert Keep(p, {"show": False, "passcode": None, "new": 1}).get() == {"show": True, "passcode": 123, "new": 1}
    with pytest.raises(KeyError):
        k.update(shwo=True)


def test_broken_file_and_demo(tmp_path, monkeypatch):
    p = tmp_path / "a.json"
    p.write_text("{broken")
    assert Keep(p, {"show": False}).get() == {"show": False}
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    assert config_file("a") == tmp_path / "websdr" / "a.json" and config_file("a", demo=True) is None
    assert data_dir("calls") == tmp_path / "websdr" / "calls" and not data_dir("calls").exists()
    d = data_dir("calls", demo=True)
    assert d.is_dir() and tmp_path not in d.parents
    d.rmdir()
    assert json.loads('{"show": true}')["show"]
