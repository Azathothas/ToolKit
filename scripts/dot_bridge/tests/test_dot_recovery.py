# SPDX-License-Identifier: 0BSD
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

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
