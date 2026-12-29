# SPDX-License-Identifier: 0BSD
"""Wait release chooses among eligible accounts before ordinary share admission."""

import pytest

from dot_bridge import codex_limits, dot_limits, quota_cache
from dot_bridge.pool import DotPool
from test_w3_f import base, configure, request, run  # noqa: F401


@pytest.mark.parametrize("limits", [dot_limits, codex_limits])
def test_waited_start_accounts_for_the_input_and_window(base, monkeypatch, limits):  # noqa: F811
    config = configure(base)
    pool = DotPool(config, limits=limits)
    seen = []
    monkeypatch.setattr(limits, "health", lambda home: dict(state="unknown", count=0))
    if limits is dot_limits:
        monkeypatch.setattr(
            dot_limits,
            "worker_estimate",
            lambda home: dict(
                tokens=995 if home.name == "one" else 0,
                estimated_limit_tokens=1000,
                estimated_end_at="2040-01-01T00:00:00+00:00" if home.name == "one" else "2040-01-02T00:00:00+00:00",
            ),
        )
    else:
        from datetime import UTC, datetime, timedelta

        now = datetime.now(UTC)
        for member in config.members:
            quota_cache.store_preflight(
                member.profile.codex_home,
                dict(
                    five_hour_window=dict(
                        used_percent=99 if member.profile.name == "one" else 10,
                        reset_at=(now + timedelta(hours=1)).isoformat(),
                    )
                ),
                now=now,
            )
    req = request(text="long input " * 30)
    turn = run(pool, req, waited=True, admit_member=lambda member, conversation: seen.append(member))
    assert turn.member == config.members[1]
    assert seen == [turn.member]
    assert turn.placement_reason == ("expected turn fits the window" if limits is dot_limits else "lower projected use")
    # A waited continuation keeps its owner.
    assert run(pool, req, waited=True).member == turn.member


def test_idle_waited_starts_count_across_gateways(base, monkeypatch):  # noqa: F811
    config = configure(base)
    pools = [DotPool(config), DotPool(config)]
    monkeypatch.setattr(dot_limits, "health", lambda home: dict(state="unknown", count=0))
    members = [run(pool, request(str(i)), waited=True).member for i, pool in enumerate(pools)]
    assert members == list(config.members)


def _place_from_gateway(config, name, both):
    from unittest.mock import patch

    def admitted(member, conversation):
        both.wait(timeout=15)

    with patch.object(dot_limits, "health", return_value={"state": "unknown", "count": 0}):
        turn = run(DotPool(config), request(name), waited=True, admit_member=admitted)
        return turn.member.account


def test_simultaneous_gateway_processes_reserve_different_accounts(base):  # noqa: F811
    from concurrent.futures import ProcessPoolExecutor
    from multiprocessing import get_context

    config = configure(base)
    ctx = get_context("spawn")
    with ctx.Manager() as manager, ProcessPoolExecutor(2, mp_context=ctx) as executor:
        both = manager.Barrier(2)
        results = [executor.submit(_place_from_gateway, config, str(i), both) for i in range(2)]
        assert {result.result(timeout=25) for result in results} == {m.account for m in config.members}


def test_refused_admission_releases_projected_work(base, monkeypatch):  # noqa: F811
    from dot_bridge.gateway_share import ShareLimit

    config = configure(base)
    pool = DotPool(config)
    monkeypatch.setattr(dot_limits, "health", lambda home: dict(state="unknown", count=0))

    def refuse(member, conversation):
        raise ShareLimit("client", "limited", 1, None, 10, 0)

    with pytest.raises(ShareLimit):
        run(pool, request("refused"), waited=True, admit_member=refuse)
    assert run(DotPool(config), request("next"), waited=True).member == config.members[0]
