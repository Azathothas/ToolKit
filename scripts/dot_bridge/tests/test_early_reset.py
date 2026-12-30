# SPDX-License-Identifier: 0BSD
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dot_bridge import codex_limits as limits
from dot_bridge.backend import DotsBackendClient


@pytest.fixture
def closed(tmp_path, monkeypatch):
    monkeypatch.setattr(limits, "_path", lambda: tmp_path / "codex_limit.json")
    monkeypatch.setattr(limits, "scope", lambda home: home.name)
    clock = SimpleNamespace(time=Mock(return_value=1800000000), monotonic=Mock(return_value=1000))
    monkeypatch.setattr(limits, "time", clock)
    home = Path("/home/user")
    limits.remember(home)
    return home, clock


def usage(percent):
    window = dict(used_percent=percent)
    return dict(
        rate_limit=dict(
            allowed=percent < 100, limit_reached=percent >= 100, primary_window=window, secondary_window=window
        )
    )


def read(home, fetch):
    client = SimpleNamespace(auth=SimpleNamespace(codex_home=home), request_json=fetch)
    return DotsBackendClient.get_usage(client)


def test_rolling_reset(closed):
    home, clock = closed
    for percent in [100, 100, 0, 100, 100, 100, 0, 100, 100, 100, 100, 0]:
        clock.monotonic.return_value += 60
        read(home, Mock(return_value=usage(percent)))
        assert limits.blocked(limits.health(home))
    read(home, Mock(return_value=usage(0)))
    assert limits.blocked(limits.health(home))
    clock.monotonic.return_value += 10
    read(home, Mock(return_value=usage(0)))
    assert limits.health(home)["state"] == "unknown"


def test_shared_probe_budget(closed):
    home, clock = closed
    other = home / "other"
    limits.remember(other)
    assert limits.reserve([home, other]) == home
    for _ in range(10):
        assert limits.reserve([other]) is None
    clock.monotonic.return_value += 300
    assert limits.reserve([home, other]) == other
