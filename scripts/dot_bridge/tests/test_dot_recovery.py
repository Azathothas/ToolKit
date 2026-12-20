# SPDX-License-Identifier: 0BSD
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from conftest import write_auth_json

from dot_bridge import dot_limits as limits
from dot_bridge.worker_plane import workers_command


def test_recovery_keeps_first_hit_for_its_login(tmp_path):
    home = tmp_path / "first"
    other = tmp_path / "other"
    write_auth_json(home)
    write_auth_json(other, user_id="other")
    key = limits.scope(home)
    start = int(time.time()) - 300

    def refuse(at, turn):
        error = SimpleNamespace(codex_error_info=limits.SERVICE_CODE, retry_observed=at)
        limits.remember_worker(home, error, turn=turn)

    refuse(start, "first")
    refuse(start + 60, "last")
    limits.remember_success(home, key, observed=start + 90)
    bounds = [limits._stamp(start + 60), limits._stamp(start + 90)]

    pool = Mock(home=home, last_scan={}, last_janitor={})
    pool.discover_sources.return_value = []
    pool.list_registry.return_value = []
    pool.registry.recovered = []

    def check_recovery():
        # Each view reloads the account store from disk.
        for view in (
            limits.quota(home)["limits"]["worker"],
            limits.snapshot(home)["planes"]["worker"],
            workers_command(pool, "list"),
        ):
            assert view["last_recovery_bounds"] == bounds
            assert view["last_recovery_first_hit_at"] == limits._stamp(start)

    check_recovery()
    before = limits.health(home)
    refuse(start - 45, "late earlier observation")
    check_recovery()
    assert limits.health(home) == before
    assert before["state"] == "served" and before["count"] == 0
    limits.remember_success(home, key, observed=start + 120)
    check_recovery()
    assert "last_recovery_first_hit_at" not in limits.snapshot(other)["planes"]["worker"]
    refuse(start + 180, "new episode")
    assert limits.health(home)["first_hit_at"] == limits._stamp(start + 180)
    check_recovery()
    limits.remember_success(home, key, observed=start + 210)
    assert limits.health(home)["last_recovery_first_hit_at"] == limits._stamp(start + 180)


def test_legacy_recovery_pair_without_first_hit(tmp_path):
    write_auth_json(tmp_path)
    key = limits.scope(tmp_path)
    now = int(time.time())
    bounds = [now - 80, now - 40]
    path = limits._path(tmp_path, limits.WORKER)
    path.parent.mkdir(parents=True, exist_ok=True)
    row = dict(at=bounds[1], success=bounds[1], count=0, recovery=bounds)
    path.write_text(json.dumps(dict(version=1, accounts={key: row})), encoding="utf-8")
    limits.remember_success(tmp_path, key, observed=now)
    view = limits.snapshot(tmp_path)["planes"]["worker"]
    assert view["last_recovery_bounds"] == list(map(limits._stamp, bounds))
    assert "last_recovery_first_hit_at" not in view


@pytest.mark.parametrize("missing", ["at", "count", None])
def test_workers_list_with_legacy_recovery_row(tmp_path, missing):
    write_auth_json(tmp_path)
    now = int(time.time())
    bounds = [now - 80, now - 40]
    row = dict(at=now, success=now, count=0, recovery=bounds)
    if missing:
        del row[missing]
    path = limits._path(tmp_path, limits.WORKER)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(version=1, accounts={limits.scope(tmp_path): row})), encoding="utf-8")
    pool = Mock(home=tmp_path, last_scan={"cached": True}, last_janitor={})
    pool.discover_sources.return_value = []
    pool.list_registry.return_value = [{"status": "idle"}]
    pool.registry.recovered = ["retained"]
    view = workers_command(pool, "list")
    assert view["registry"] == pool.list_registry.return_value
    assert view["registry_recovered"] == ["retained"]
    assert view["strategies"] == pool.strategy_status.return_value
    assert view["spares"] == pool.spare_status.return_value
    assert view["scan"] == {"cached": True} and "counts" in view and "sources" in view
    assert "last_recovery_first_hit_at" not in view
    if missing:
        assert view["recovery_error"]
        assert "last_recovery_bounds" not in view
    else:
        assert view["last_recovery_bounds"] == list(map(limits._stamp, bounds))
        assert "recovery_error" not in view
