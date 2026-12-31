# SPDX-License-Identifier: 0BSD
"""Starting the supervisor and bringing up its listener are separate waits."""

import time
from unittest.mock import Mock

import pytest
from test_managed_gateway import _free_port, _wired_home

from dot_bridge import gateway
from dot_bridge.errors import BridgeError


@pytest.mark.parametrize("owns,serves", [(True, True), (True, False), (False, False)])
def test_start_follows_the_owner_and_listener(tmp_path, monkeypatch, owns, serves):
    port = _free_port()
    home = _wired_home(tmp_path, port)
    clock = Mock(wraps=time)
    elapsed = 0.0
    child = Mock(pid=123, **{"poll.return_value": None})

    def advance(seconds):
        nonlocal elapsed
        assert seconds > 0 and elapsed < 45
        elapsed += seconds

    clock.monotonic.side_effect = lambda: elapsed
    clock.sleep.side_effect = advance
    monkeypatch.setattr(gateway, "time", clock)
    monkeypatch.setattr(gateway, "_spawn_child", lambda *args: (child, None))
    monkeypatch.setattr(gateway, "windows_start", lambda pid: 1.0)
    monkeypatch.setattr(gateway, "_active", lambda root: owns and elapsed >= 15)
    monkeypatch.setattr(gateway, "_probe", lambda *args: serves and elapsed >= 30)
    monkeypatch.setattr(gateway, "_wait_inactive", lambda *args: True)
    stop = Mock()
    monkeypatch.setattr(gateway, "terminate_process_tree", stop)

    if serves:
        assert gateway.manage(home, "start", "worker", port)["healthy"]
        stop.assert_not_called()
    else:
        with pytest.raises(BridgeError) as refused:
            gateway.manage(home, "start", "worker", port)
        assert refused.value.code == "gateway_start_failed"
        stop.assert_called_once_with(child)
        assert elapsed < (36 if owns else 21)
