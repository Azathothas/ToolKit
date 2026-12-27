# SPDX-License-Identifier: 0BSD
from bench_copy_portal import fixture, measure, snapshot


def test_two_receivers_share_bounded_protocol_work(tmp_path):
    size = 33 << 20
    src = fixture(tmp_path, size, 500)
    for first in (True, False):
        metrics = measure(tmp_path, src, login=0, rtt=0, rate=1e12)
        assert metrics["exchanges"] <= 14
        assert metrics["forwards"] + metrics["control_logins"] == 4
        assert metrics["payload"] == (2 * (size + 499 * 8) if first else 0)
        assert snapshot(src) == snapshot(tmp_path / "first") == snapshot(tmp_path / "second")
