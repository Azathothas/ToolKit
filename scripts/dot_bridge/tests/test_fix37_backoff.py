# SPDX-License-Identifier: 0BSD
"""0.1.13: worker reset hints bound the local backoff to one hour."""

from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from conftest import write_auth_json
from test_fix29_m4b import typed
from test_round3_core import dispatcher as dispatcher
from test_worker_plane import fakes as fakes

from dot_bridge import dot_limits as limits

# A refusal late in the UTC day rolls a midday clock hint forward.
REFUSED = datetime(2026, 12, 17, 20, 9, 17, tzinfo=UTC).timestamp()


@pytest.fixture
def account(tmp_path, monkeypatch):
    clock = Mock(return_value=REFUSED)
    monkeypatch.setattr(limits, "time", Mock(time=clock))
    write_auth_json(tmp_path)
    limits.remember_worker(tmp_path, typed("You\u2019ve hit the preview limit. Try again at 12:45 PM."), turn="first")
    return tmp_path, clock


def test_past_worker_clock_rolls_to_tomorrow_utc(account):
    home, _ = account
    state = limits.health(home)
    assert state["reset_at"] == "2026-12-18T12:45:00+00:00", state
    assert "UTC" in state["reset_basis"]
    # The local block ends one hour after the refusal, long before the service clock.
    assert state["retry_after"] == "2026-12-17T21:09:17+00:00"
    assert state["retry_after_source"] == "bridge recheck" and not state["probe_due"]


def test_named_reset_becomes_probably_open_only_after_its_clock(account):
    home, clock = account
    clock.return_value = REFUSED + 3601
    assert limits.health(home)["probe_due"] and "availability" not in limits.health(home)
    clock.return_value = datetime(2026, 12, 18, 12, 45, tzinfo=UTC).timestamp()
    assert limits.snapshot(home)["planes"]["worker"]["availability"] == "probably open again"
    assert limits.health(home)["probe_due"]


def test_refused_within_the_hour_then_one_probe(account):
    home, clock = account
    from dot_bridge.worker_plane import DotWorkerLimitError

    with pytest.raises(DotWorkerLimitError) as err, limits.request(token="a"):
        limits.admit(home, claim=True)
    assert "rechecks within an hour" in str(err.value)
    clock.return_value = REFUSED + 3601
    assert limits.health(home)["probe_due"]
    with limits.request(token="first-probe"):
        limits.admit(home, claim=True)  # one probe is admitted
    with pytest.raises(DotWorkerLimitError), limits.request(token="second-probe"):
        limits.admit(home, claim=True)  # a concurrent second probe is not


def test_success_clears_the_refusal(account):
    home, clock = account
    clock.return_value = REFUSED + 3601
    limits.remember_success(home, limits.scope(home), observed=clock.return_value)
    assert limits.health(home)["state"] == "served"
    with limits.request(token="after"):
        limits.admit(home, claim=True)


def test_a_near_reset_still_uses_the_service_clock(tmp_path, monkeypatch):
    clock = Mock(return_value=datetime(2026, 12, 18, 12, 35, tzinfo=UTC).timestamp())
    monkeypatch.setattr(limits, "time", Mock(time=clock))
    write_auth_json(tmp_path)
    limits.remember_worker(tmp_path, typed("Try again at 12:45 PM."), turn="near")
    state = limits.health(tmp_path)
    assert state["retry_after"] == state["reset_at"] == "2026-12-18T12:45:00+00:00"
    assert state["retry_after_source"] != "bridge recheck"


def test_window_error_names_the_effective_cap(tmp_path):
    """qa26: the refusal for gpt-6.2-sol must agree with bridge_capabilities (effective maximum 272000)."""
    from dot_bridge.dots_workers import validate_dots
    from dot_bridge.errors import ValidationError

    rows = [{"slug": "gpt-6.2-sol", "context_window": 272000, "max_context_window": 872000}]
    with pytest.raises(ValidationError) as err:
        validate_dots(dict(model="gpt-6.2-sol", effort="medium", context_window=1000), tmp_path, lambda: rows)
    assert "run at 272000" in str(err.value) and err.value.details["effective_maximum"] == 272000


def test_roster_entries_carry_member_confirmation(dispatcher):
    """qa26: a completed batch in roster form shows each member's confirmation, as capabilities advertises."""
    from test_fix20_g2b import PAIR, call
    from test_fix_f import finish_batch
    from test_round12_integrity import respond

    d, bundle = dispatcher
    bundle.asb.script = respond("done")
    call(d, "spawn", name="team", prompt="go", assignments=PAIR)
    finish_batch(d, "team")
    for compact in (True, False):
        states = call(d, "list", name="team", compact=compact)["agents"][0]["assignment_status"]
        assert set(states) == {"left", "right"}
        assert all(states[name].get("confirmed") for name in states), states


def test_multibyte_text_survives_chunk_splits():
    """qa27: multibyte text must arrive intact when UTF-8 bytes split across stream chunks."""
    import json as _json
    from types import SimpleNamespace

    from dot_bridge import upstream

    text = "island\u2019s Coru\u00f1a \U0001f600"
    line = (_json.dumps({"delta": text}, ensure_ascii=False) + "\n").encode("utf-8")
    for size in range(1, 9):
        chunks = [line[i : i + size] for i in range(0, len(line), size)]
        response = SimpleNamespace(iter_bytes=lambda chunks=chunks: iter(chunks), close=lambda: None, headers={})
        [decoded] = list(upstream.ndjson_lines(response))
        assert _json.loads(decoded)["delta"] == text


def test_bound_turn_owns_probe_until_evidence(fakes, monkeypatch):
    from dot_bridge.worker_plane import DotWorkerLimitError

    pool, _, _ = fakes
    options = dict(model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
    a, b = (pool.acquire(key, **options) for key in ("a", "b"))
    write_auth_json(pool.home)
    clock = Mock(return_value=REFUSED)
    monkeypatch.setattr(limits, "time", Mock(time=clock))
    limits.remember_worker(pool.home, typed("Try again at 12:45 PM."), turn="initial")
    clock.return_value += 3600
    with monkeypatch.context() as pending:
        pending.setattr(limits, "remember_success", lambda *a, **kw: None)
        with limits.request(token="shared"):
            pool.acquire("a", **options)
            a.start_turn("first", model="m", effort=None)
            with pytest.raises(DotWorkerLimitError):
                b.start_turn("second", model="m", effort=None)
        clock.return_value += 86400
        assert not limits.health(pool.home)["probe_due"]
        assert limits.health(pool.home)["state"] == "unknown"
        with limits.request():
            b.start_turn("late", model="m", effort=None)
    limits.remember_success(pool.home, limits.scope(pool.home))
    assert limits.health(pool.home)["state"] == "served"


def test_legacy_retry_and_pool_delay_are_capped(tmp_path, monkeypatch):
    from dot_bridge import affinity

    clock = Mock(time=Mock(return_value=REFUSED + 3))
    monkeypatch.setattr(limits, "time", clock)
    fields = dict(observed_at=limits._stamp(REFUSED), retry_after=limits._stamp(REFUSED + 21600))
    fields["reset_at"] = fields["retry_after"]
    assert limits.refresh_age(fields)["retry_after_ms"] == 3597000
    monkeypatch.setattr(affinity, "time", clock)
    monkeypatch.setattr(affinity.secrets, "randbelow", lambda n: 200)
    store = affinity.Affinity(tmp_path)
    for _ in range(8):
        store.note("account", code="dot_worker_limit")
    assert store.health("account").until == clock.time() + 3600


def test_h8c_same_account_bound_workers(tmp_path, monkeypatch):
    from test_worker_plane import FakeAsb, FakeBackend, make_pool

    from dot_bridge.worker_plane import DotWorkerLimitError

    pools = []
    workers = []
    clock = Mock(return_value=REFUSED)
    monkeypatch.setattr(limits, "time", Mock(time=clock))
    monkeypatch.setattr(limits, "remember_success", lambda *args, **kwargs: None)
    try:
        for name in ("one", "two"):
            home = tmp_path / name
            write_auth_json(home)
            pool = make_pool(home, FakeBackend(), FakeAsb(), source_originators=("orbit_cca",))
            pools.append(pool)
            workers.append(
                pool.acquire(name, model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
            )
        limits.remember_worker(pools[0].home, typed(), turn="one")
        assert limits.health(pools[1].home) == limits.health(pools[0].home)
        clock.return_value += 3601
        with limits.request(token="one"):
            workers[0].start_turn("probe", model="m", effort=None)
        with limits.request(token="two"), pytest.raises(DotWorkerLimitError):
            workers[1].start_turn("probe", model="m", effort=None)
        assert [len(pool.asb.added) for pool in pools] == [1, 0]
    finally:
        for pool in pools:
            pool.close()


@pytest.mark.parametrize("failure", ["lost", "transport"])
def test_h8c_failed_probe_frees_matching_reservation(fakes, monkeypatch, failure):
    from dot_bridge.worker_plane import AsbTurnDriver, ThreadNotFoundError

    pool, _, _ = fakes
    workers = [
        pool.acquire(k, model="m", effort=None, context_window=None, tools=[], developer_instructions=None)
        for k in ("first", "second")
    ]
    write_auth_json(pool.home)
    clock = Mock(return_value=REFUSED)
    monkeypatch.setattr(limits, "time", Mock(time=clock))
    limits.remember_worker(pool.home, typed(), turn="original")
    clock.return_value += 3601
    error = ThreadNotFoundError("missing") if failure == "lost" else ConnectionError("transport")
    with monkeypatch.context() as m:
        m.setattr(AsbTurnDriver, "start", Mock(side_effect=error))
        with pytest.raises(type(error)), limits.request():
            workers[0].start_turn("probe", model="m", effort=None)
    assert limits.health(pool.home)["state"] == "unknown"
    with limits.request():
        workers[1].start_turn("next", model="m", effort=None)


@pytest.mark.parametrize("refused_newest", [True, False])
@pytest.mark.parametrize("reverse", [True, False])
def test_h8d_legacy_migration(tmp_path, monkeypatch, refused_newest, reverse):
    import json

    from dot_bridge.worker_plane import DotWorkerLimitError

    a, b = (tmp_path / name for name in ("a", "b"))
    for home in (a, b):
        write_auth_json(home)
    key = limits.scope(a)
    clock = Mock(return_value=REFUSED)
    monkeypatch.setattr(limits, "time", Mock(time=clock))
    for home, refused in ((a, False), (b, True)):
        at = REFUSED - (1 if refused == refused_newest else 20)
        row = (
            dict(at=at, count=int(refused), source="ListTurns", first=at)
            if refused
            else dict(at=at, success=at, count=0)
        )
        path = home / ".dot_bridge" / "dot_worker_limit.json"
        path.parent.mkdir()
        path.write_text(json.dumps(dict(version=1, accounts={key: row})))
    homes = (b, a) if reverse else (a, b)
    for home in homes:
        limits.health(home)
    for home in homes:
        assert limits.health(home)["state"] == ("refused" if refused_newest else "served")
    if refused_newest:
        with pytest.raises(DotWorkerLimitError):
            limits.admit(a, dispatch=True)
        clock.return_value += 3601
        with limits.request(token="one"):
            assert limits.admit(a, dispatch=True)
        with pytest.raises(DotWorkerLimitError), limits.request(token="two"):
            limits.admit(b, dispatch=True)
    limits.remember_success(b, key, observed=clock() + 1)
    clock.return_value += 2
    assert limits.health(a)["state"] == "served"


def test_h8d_discovers_newer_refusal_during_shared_probe(two_profiles_env, monkeypatch):
    import json

    from dot_bridge.worker_plane import DotWorkerLimitError

    a, b = (two_profiles_env[name] for name in ("alpha", "beta"))
    for home in (a, b):
        write_auth_json(home)
    key = limits.scope(a)
    clock = Mock(return_value=REFUSED)
    monkeypatch.setattr(limits, "time", Mock(time=clock))
    limits.remember_worker(a, typed(), turn="old")
    clock.return_value += 3601
    with limits.request(token="in-flight"):
        dispatch = limits.admit(a, dispatch=True)
    assert dispatch

    # Only A is consulted. B's legacy evidence is newer, but A still owns the one dispatch.
    at = REFUSED + 1
    path = b / ".dot_bridge" / "dot_worker_limit.json"
    path.parent.mkdir()
    row = dict(at=at, first=at, count=1, source="ListTurns")
    path.write_text(json.dumps(dict(version=1, accounts={key: row})))
    assert limits.health(a)["observed_at"] == limits._stamp(at)
    with limits.request(token="second"), pytest.raises(DotWorkerLimitError):
        limits.admit(b, dispatch=True)
    limits.finish_probe(a, key, dispatch)
    assert limits.health(b)["state"] == "unknown" and not limits.health(b)["probe_due"]


def test_h8d_older_legacy_evidence_with_active_reservation(two_profiles_env, monkeypatch):
    import json

    from dot_bridge.worker_plane import DotWorkerLimitError

    a, b = (two_profiles_env[name] for name in ("alpha", "beta"))
    now = REFUSED + 7200
    monkeypatch.setattr(limits, "time", Mock(time=lambda: now))
    for home in (a, b):
        write_auth_json(home)
    key = limits.scope(a)
    for home, at in ((a, REFUSED), (b, REFUSED + 1)):
        row = dict(at=at, first=at, count=1, source="ListTurns")
        if home == a:
            row.update(probe="existing", probe_until=now + 100)
        path = home / ".dot_bridge" / "dot_worker_limit.json"
        path.parent.mkdir()
        path.write_text(json.dumps(dict(version=1, accounts={key: row})))
    assert limits.health(b)["observed_at"] == limits._stamp(REFUSED + 1)
    with limits.request(token="another"), pytest.raises(DotWorkerLimitError):
        limits.admit(b, dispatch=True)
    with limits.request(token="existing"):
        dispatch = limits.admit(a, dispatch=True)
    assert dispatch
    limits.finish_probe(b, key, dispatch)
    assert not limits.health(a).get("probe_owner")


def test_quota_retry_header_never_precedes_the_recheck(monkeypatch):
    from dot_bridge.http_server import _limit_fields

    fields = dict(observed_at=limits._stamp(REFUSED), retry_after=limits._stamp(REFUSED + 10))
    clock = Mock(return_value=REFUSED + 8.9995)
    monkeypatch.setattr(limits, "time", Mock(time=clock))
    monkeypatch.setattr(limits, "retry_fields", lambda cause: fields.copy())
    assert limits.refresh_age(fields)["retry_after_ms"] == 1001
    headers = {}
    _limit_fields(None, headers)
    assert headers["Retry-After"] == "2"
    clock.return_value += int(headers["Retry-After"])
    assert limits.refresh_age(fields)["retry_after_ms"] == 0


@pytest.mark.parametrize("helper", [False, True])
def test_diagnostics_round_up_partial_milliseconds(helper):
    from dot_bridge import analytics, dots_workers

    if helper:
        row = {"_diagnostics": {"one": {"error_code": "cloud_env_busy"}}}
        data = dots_workers.turn_diagnostics(row, "failed", "cloud_env_busy", None, 1.0005, False)
    else:
        data = analytics.diagnosis(None, "acquire", "cloud_env_busy", retry_after=1.0005)
    assert data["retry_after_ms"] == 1001
