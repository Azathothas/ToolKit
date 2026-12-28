# SPDX-License-Identifier: 0BSD
from dot_bridge.http_server import SlidingWindowLimiter


def test_idle_clients_expire_while_a_busy_client_remains_limited():
    limiter = SlidingWindowLimiter(limit=2, window_seconds=60)
    for client in range(5000):
        assert limiter.allow(str(client), now=0)[0]
    assert limiter.allow("busy", now=59)[0]
    assert limiter.allow("busy", now=60)[0]
    assert not limiter.allow("busy", now=61)[0]
    assert len(limiter._hits) == 1
