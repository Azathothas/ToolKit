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


def test_retry_after_is_first_whole_second_with_capacity():
    for when, delay in [(10, 50), (10.5, 50), (59, 1)]:
        limiter = SlidingWindowLimiter(limit=1, window_seconds=60)
        assert limiter.allow("busy", now=0)[0]
        assert limiter.allow("busy", now=when) == (False, delay)
        assert limiter.allow("busy", now=when + delay)[0]
