# SPDX-License-Identifier: 0BSD
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dot_bridge import replay


@pytest.mark.parametrize("step", [-3600, 3600])
def test_same_boot_uses_elapsed_time(tmp_path, monkeypatch, step):
    wall, mono = Mock(return_value=5000), Mock(return_value=100)
    monkeypatch.setattr(replay, "time", SimpleNamespace(time=wall, monotonic=mono))
    path = tmp_path / ("a" * 64 + ".json")
    replay.Receipt(path).save(state="active", phase="admitted", created_at=4900, turn_id="original")
    for elapsed in (0, 1, 600, 900):
        wall.return_value = 5000 + elapsed + (step if elapsed else 0)
        mono.return_value = 100 + elapsed
        error = replay.Receipt(path).held("Another gateway owns the worker.")
        assert error.code == ("upstream_unavailable" if elapsed < 900 else "conversation_conflict")
        assert replay.Receipt(path).data["turn_id"] == "original"


@pytest.mark.parametrize("step", [100, -3600, 3600])
def test_new_boot_rebases_once(tmp_path, monkeypatch, step):
    wall, mono = Mock(return_value=5000), Mock(return_value=123)
    monkeypatch.setattr(replay, "time", SimpleNamespace(time=wall, monotonic=mono))
    monkeypatch.setattr(replay, "_boot_id", lambda: "first", raising=False)
    path = tmp_path / ("a" * 64 + ".json")
    replay.Receipt(path).save(state="active", phase="admitted", created_at=4900)
    assert replay.Receipt(path).wait_limit() is None
    monkeypatch.setattr(replay, "_boot_id", lambda: "second")
    wall.return_value += step
    mono.return_value = 10
    assert replay.Receipt(path).wait_limit() is None
    mono.return_value += 899 - (step if step == 100 else 0)
    assert replay.Receipt(path).wait_limit() is None
    mono.return_value += 1
    assert replay.Receipt(path).wait_limit().code == "conversation_conflict"
    if step != 100:
        monkeypatch.setattr(replay, "_boot_id", lambda: "third")
        wall.return_value += 3600
        mono.return_value = 0
        assert replay.Receipt(path).wait_limit().code == "conversation_conflict"


def test_small_backward_reboot_step_keeps_the_unknown_interval_allowance(tmp_path, monkeypatch):
    wall, mono = Mock(return_value=5000), Mock(return_value=100)
    monkeypatch.setattr(replay, "time", SimpleNamespace(time=wall, monotonic=mono))
    boot = Mock(return_value="first")
    monkeypatch.setattr(replay, "_boot_id", boot)
    path = tmp_path / ("a" * 64 + ".json")
    replay.Receipt(path).save(state="active", phase="admitted", created_at=4900)
    assert replay.Receipt(path).wait_limit() is None
    boot.return_value = "second"
    wall.return_value -= 1
    assert replay.Receipt(path).wait_limit() is None
    boot.return_value = "third"
    wall.return_value += 3600
    assert replay.Receipt(path).wait_limit() is None
    mono.return_value += 900
    assert replay.Receipt(path).wait_limit().code == "conversation_conflict"
