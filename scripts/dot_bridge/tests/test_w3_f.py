# SPDX-License-Identifier: 0BSD
"""Dot pool contracts. No real credentials, workers or gateways."""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest

from dot_bridge import auth
from dot_bridge.errors import AuthError, ProfileIsolationError, ValidationError
from dot_bridge.pool import AdmissionError, DotPool, PoolError, ProbeResult
from dot_bridge.profiles import ProfileContext, ProfileInfo, load_dot_pool
from dot_bridge.provider_bridge import RequestDefaults, parse_request

CONFIG = dict(id="dev", members=["one", "two"], principals=["local", "client"], share_history=True)
ANSWER = {"type": "message", "role": "assistant", "content": "daily limit reached"}
CALL = {"type": "function_call", "name": "fetch", "arguments": "{}", "call_id": "c1"}
RESULT = {"type": "function_call_output", "call_id": "c1", "output": "finished"}


@pytest.fixture
def base(tmp_path, monkeypatch):
    def fake_credentials(home):
        return SimpleNamespace(account_id=home.name, claims=SimpleNamespace(chatgpt_account_id=None))

    monkeypatch.setattr(auth, "load_auth_file", fake_credentials)
    profiles = tuple(ProfileInfo(n, tmp_path / n, aliases=(n + "alias",)) for n in ("one", "two"))
    for p in profiles:
        p.codex_home.mkdir()
    (tmp_path / ".dot_bridge").mkdir()
    return ProfileContext("gateway", tmp_path, "test", allow_cross_profile=True, discovered=profiles)


def configure(base, **changes):
    path = base.codex_home / ".dot_bridge" / "dot-pools.json"
    path.write_text(json.dumps([{**CONFIG, **changes}]), encoding="utf-8")
    return load_dot_pool(base, "dev")


@pytest.fixture
def config(base):
    return configure(base)


def request(conv="conversation", text="original task", **changes):
    req = parse_request(
        {
            "model": "gpt-6.3-astra",
            "input": text,
            "context_window": 872000,
            "instructions": "all instructions",
            "reasoning": {"effort": "high"},
        },
        {"thread-id": conv} if conv else {},
        wire="responses",
        defaults=RequestDefaults(),
    )
    return replace(req, **changes)


def dispatch(pool, req, **kw):
    default = dict(principal_id="local", compatible=lambda m, r: True, submit=lambda a: a, full_history=True)
    return pool.dispatch(req, **{**default, **kw})


def run(pool, req, *, response="resp", pending=(), output=(ANSWER,), **kw):
    with dispatch(pool, req, **kw) as turn:
        turn.finish(response_id=response, pending=pending, output_items=output)
        return turn


def refuse(a):
    raise AdmissionError("dot_worker_limit", submission="rejected", retry_after=35)


def test_operator_guard(base, monkeypatch):
    assert load_dot_pool(base, None) is None
    with pytest.raises(ValidationError):
        load_dot_pool(base, "dev")
    for bad in [
        dict(members=["one", "onealias"]),
        dict(members=["one", "dev"]),
        dict(members=["missing"]),
        dict(share_history=1),
        dict(principals=["*"]),
        dict(principals=["loopback-anon"]),
        dict(probe="true"),
        dict(plane="worker"),
        dict(members=[]),
    ]:
        with pytest.raises((ValidationError, ProfileIsolationError)):
            configure(base, **bad)
    first = configure(base)
    assert first.revision == configure(base, members=["onealias", "two"]).revision
    for m in first.members:
        assert not m.profile.allow_cross_profile and m.profile.locked_codex_home == m.profile.codex_home
        with pytest.raises(ProfileIsolationError):
            m.profile.resolve_target("one" if m.profile.name == "two" else "two")
    monkeypatch.setattr(
        auth,
        "load_auth_file",
        lambda _: SimpleNamespace(account_id="same", claims=SimpleNamespace(chatgpt_account_id=None)),
    )
    with pytest.raises(ProfileIsolationError):
        configure(base)
    base.discovered[0].codex_home.rmdir()
    with pytest.raises(ProfileIsolationError):
        configure(base, members=["one"])


def test_serve_profiles_binds_its_bearer_and_slots(base, monkeypatch):
    from dot_bridge import cli

    class Checked(BaseException):
        pass

    monkeypatch.setattr(cli, "resolve_profile", lambda **_: base)
    create = cli.create_http_server

    def check(dispatcher, cfg, *, listener):
        with create(dispatcher, cfg, listener=listener) as server:
            router = server.state.dot_pool
            assert router.config.labels == ("one", "two")
            server.state.shares.set("account", "one", 12, None)
            # The gateway reads the places at most once a second. They do not move a number of the user.
            time.sleep(1.1)
            assert [router._slots(member) for member in router.config.members] == [10, 10]
            assert router.prefer_expiring_windows
            assert router.config.principals == {cfg.principals[0].principal_id}
        raise Checked

    monkeypatch.setattr(cli, "create_http_server", check)
    args = ["serve", "--port", "0", "--pool-profiles", "one,two", "--token", "test-token", "--pool-slots", "10"]
    assert cli.main(args) != 0
    with pytest.raises(Checked):
        cli.main([*args, "--share-history"])


def test_foreground_pool_keeps_grant_and_routes_on_restart(base):
    from dot_bridge.profiles import foreground_pool

    other = configure(base)
    first = foreground_pool(base, ["one", "two"], "bearer")
    assert first.principals == {"bearer"} and first.labels == ("one", "two")
    assert foreground_pool(base, ["one", "two"], "bearer") == load_dot_pool(base, first.id) == first
    assert load_dot_pool(base, other.id) == other
    with pytest.raises(ProfileIsolationError):
        foreground_pool(base, ["one", "onealias"], "bearer")


def test_access_and_compatibility(config):
    pool = DotPool(config)
    for req, kw in [
        (request(), dict(principal_id="stranger")),
        (request(), dict(pinned_profile="one")),
        (request(), dict(artifact_account="nonmember")),
        (request(meta={"profile": "two"}), {}),
        (request(plane_override="worker"), {}),
        (request(plane_override="subagent"), {}),
        (request(model="dot:room"), {}),
        (request(cloud_alias=True), {}),
    ]:
        with pytest.raises(ProfileIsolationError):
            run(pool, req, submit=lambda _: pytest.fail(), **kw)
    found = run(pool, request(), compatible=lambda m, r: m.profile.name == "two" and r.context_window == 872000)
    assert found.member == config.members[1]
    with pytest.raises(PoolError):
        run(pool, request(), compatible=lambda m, r: m.profile.name == "one")


def test_real_request_replay_after_refusal(config):
    pool = DotPool(config)
    initial = request()
    first = run(pool, initial)
    image = {"type": "input_image", "image_url": "data:image/png;base64,AQ==", "detail": "high"}
    items = [
        *initial.items,
        ANSWER,
        CALL,
        RESULT,
        {"type": "message", "role": "user", "content": [image], "id": "remote"},
    ]
    req = request(
        items=items, tools=[{"type": "function", "name": "fetch"}], meta={"thread_id": "remote"}, turn_id="id"
    )
    calls = []

    def submit(a):
        calls.append(a)
        if len(calls) == 1:
            assert a.request.conv_id == first.attempt.request.conv_id
            a.request.items.clear()
            refuse(a)
        return a

    second = run(pool, req, submit=submit, response="second")
    assert second.headers == {"x-dot-bridge-profile-failover": "1"}
    assert [a.member.profile.name for a in calls] == ["one", "two"]
    assert second.attempt.fresh and second.attempt.request.conv_id != first.attempt.request.conv_id
    new = second.attempt.request
    assert new.items[:-1] == items[:-1] and new.items[-1]["content"] == [image]
    assert "id" not in new.items[-1] and not new.meta and not new.turn_id
    assert new.instructions == req.instructions and new.tools == req.tools
    assert new.context_window == 872000 and new.effort == "high"
    resumed = run(DotPool(config), request(None, previous_response_id="second"), full_history=False)
    assert resumed.member == second.member and resumed.attempt.request.conv_id == new.conv_id and not resumed.headers
    data = (config.root / "affinity.sqlite3").read_bytes()
    for secret in (b"original task", b"daily limit reached", b"base64", b"all instructions", b"second"):
        assert secret not in data


def test_replay_required_then_full_retry(config):
    pool = DotPool(config)
    req = request()
    run(pool, req)
    with pytest.raises(PoolError, match="complete client"):
        run(pool, request(None, previous_response_id="resp"), submit=refuse)
    with pytest.raises(PoolError, match="complete client"):
        run(pool, request(text="only delta"))
    replay = request(items=[*req.items, ANSWER, *request(text="next").items])
    assert run(pool, replay).member == config.members[1]


@pytest.mark.parametrize("mode", ["managed", "pending", "file", "orphan", "unresolved"])
def test_pins_and_incomplete_replay(config, mode):
    pool = DotPool(config)
    req = request()
    options = {}
    history = [*req.items, ANSWER]
    if mode == "managed":
        options["environment"] = "managed"
    if mode == "file":
        options["artifact_account"] = config.members[0].account
    run(pool, req, pending=["c1"] if mode == "pending" else [], **options)
    if mode == "orphan":
        history.append(RESULT)
    if mode == "unresolved":
        history.append(dict(type="message", role="user", content=[dict(type="input_file", file_id="local")]))
    attempts = []

    def rejected(a):
        attempts.append(a.member)
        refuse(a)

    with pytest.raises(PoolError):
        run(pool, request(items=history), submit=rejected, **options)
    assert attempts == [config.members[0]]


def test_concurrent_previous_and_isolation(config):
    p1, p2 = DotPool(config), DotPool(config)
    run(p1, request(), response="old")
    for kw in [dict(agent_name="other"), dict(lane="review"), dict(conv_id="other")]:
        with pytest.raises(PoolError):
            run(p2, request(previous_response_id="old", **kw))
    with pytest.raises(PoolError):
        run(p2, request(previous_response_id="old"), principal_id="client")
    entered = threading.Event()
    req = request(None, previous_response_id="old")

    def waiter():
        entered.set()
        return run(p2, req, submit=lambda _: pytest.fail("duplicate resume"))

    with ThreadPoolExecutor(1) as executor:
        with dispatch(p1, req) as turn:
            future = executor.submit(waiter)
            assert entered.wait(2) and not future.done()
            turn.finish(response_id="new", output_items=[ANSWER])
        with pytest.raises(PoolError):
            future.result(4)
    assert run(p2, request(None, previous_response_id="new")).member == turn.member


def test_stateless_prefix_and_ambiguity(config):
    p = DotPool(config)
    initial = request("a")
    first = run(p, initial, output=[CALL], pending=["c1"])
    replay = request(None, items=[*initial.items, CALL, RESULT])
    assert run(DotPool(config), replay).attempt.request.conv_id == first.attempt.request.conv_id
    run(p, request("b"))
    run(p, request("c"))
    with pytest.raises(PoolError):
        run(p, request(None, items=[*initial.items, ANSWER, *request(text="more").items]))


def test_member_removal(base, config):
    req = request()
    run(DotPool(config), req)
    reduced = DotPool(configure(base, members=["two"]))
    with pytest.raises(PoolError):
        run(reduced, request(previous_response_id="resp"))
    with pytest.raises(PoolError):
        run(reduced, req, full_history=False)
    assert run(reduced, request(items=[*req.items, ANSWER, *request(text="more").items])).member.profile.name == "two"


def test_ambiguous_restart(config):
    seen = []

    def timeout(a):
        seen.append(a)
        raise TimeoutError

    with pytest.raises(PoolError, match="reattach"):
        run(DotPool(config), request(), submit=timeout)
    with pytest.raises(PoolError, match="reattach"):
        run(DotPool(config), request(text="new task"))
    turn = run(DotPool(config), request(), submit=lambda _: pytest.fail(), reattach=lambda a: a)
    assert turn.exchange == seen[0]
    assert turn.headers == {}


@pytest.mark.parametrize(
    "submission,output,code",
    [
        ("rejected", False, "policy_denied"),
        ("admitted", False, "dot_worker_limit"),
        ("rejected", True, "dot_worker_limit"),
        ("unknown", False, "dot_worker_limit"),
        ("rejected", False, "admission_refused"),
    ],
)
def test_only_positive_typed_quota_can_move(config, submission, output, code):
    seen = []

    def error(a):
        seen.append(a)
        raise AdmissionError(code, submission=submission, output_seen=output)

    with pytest.raises((AdmissionError, PoolError)):
        run(DotPool(config), request(), submit=error)
    assert len(seen) == 1


def test_auth_quarantine_and_untrusted_prose(config):
    pool = DotPool(config)

    def bad(a):
        raise AuthError("dot_worker_limit")

    with pytest.raises(AuthError):
        run(pool, request(), submit=bad)
    assert run(DotPool(config), request("b"), submit=lambda a: "dot_worker_limit").member == config.members[1]


def test_load_lru_deadline_and_congestion(config):
    p = DotPool(config, capacity=1, queue_s=0.01)
    with dispatch(p, request("busy")) as a:
        with dispatch(p, request("busy2")) as b:
            assert a.member != b.member
            with pytest.raises(PoolError):
                run(p, request("blocked"))
            b.finish()
        a.finish()
    assert run(p, request("fresh")).member == a.member
    with pytest.raises(PoolError):
        run(p, request("past"), deadline=time.monotonic() - 1)


def test_one_saturated_member_and_one_limited_member_is_congestion(config):
    pool = DotPool(config, capacity=1, queue_s=0)
    with dispatch(pool, request("running")) as turn:
        other = next(m for m in config.members if m != turn.member)
        pool._store.note(other.account, code="dot_worker_limit", retry_after=60)
        with pytest.raises(PoolError) as busy:
            run(pool, request("waiting"))
        assert (busy.value.code, busy.value.status_code) == ("pool_unavailable", 503)
        turn.finish()


def prior_canary_failure(config):
    from unittest.mock import patch
    from dot_bridge.affinity import Affinity

    with patch("dot_bridge.affinity.time.time", return_value=time.time() - 7200):
        Affinity(config.root).note(config.members[0].account, code="server_busy")


def test_probe_singleflight_and_sticky_cache(config):
    config = replace(config, members=config.members[:1], probe=True)
    prior_canary_failure(config)
    started, release = threading.Event(), threading.Event()
    probes = []

    def probe(m, r):
        probes.append(r)
        started.set()
        assert release.wait(3)
        return ProbeResult("completed")

    with ThreadPoolExecutor(2) as executor:
        f1 = executor.submit(run, DotPool(config, probe=probe), request("one"))
        assert started.wait(2)
        f2 = executor.submit(run, DotPool(config, probe=probe), request("two"))
        release.set()
        assert f1.result(4).member == f2.result(4).member
    assert len(probes) == 1 and probes[0]["plane"] == "worker" and probes[0]["probe"]


def test_repeated_limit_until_completed_canary(config, monkeypatch):
    config = replace(config, members=config.members[:1], probe=True)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    probes = []

    def probe(m, r):
        probes.append(r)
        if len(probes) < 3:
            return ProbeResult("failed", "dot_worker_limit")
        if len(probes) == 3:
            return ProbeResult("incomplete")
        return ProbeResult("completed")

    prior_canary_failure(config)
    pool = DotPool(config, probe=probe, queue_s=0)
    for delay in [0, 30, 120, 1500]:
        now += delay
        with pytest.raises(PoolError) as info:
            run(pool, request())
        assert (info.value.status_code, info.value.code) == (429, "pool_limited")
    assert len(probes) == 3
    now += 5000
    run(pool, request())
    run(pool, request("cached"))
    assert len(probes) == 4 and len({r["conv_id"] for r in probes}) == 1


@pytest.mark.parametrize(
    "headers, body, kwargs",
    [
        ({"X-Dot-Bridge-Profile": "one"}, {}, {}),
        ({"x-dot-bridge-plane": "worker"}, {}, {}),
        ({}, {"metadata": {"dot_pool": "another"}}, {}),
        ({}, {"backend": "codex"}, {}),
        ({}, {"project_id": "room"}, {}),
        ({}, {}, {"plane": "subagent"}),
        ({}, {}, {"fallback_plane": "room"}),
    ],
)
def test_raw_overrides(headers, body, kwargs):
    from dot_bridge.pool import check_pool_request

    with pytest.raises(ProfileIsolationError):
        check_pool_request(headers, body, **kwargs)


def test_login_change(config):
    config.members[0].verify_account("one")
    with pytest.raises(ProfileIsolationError):
        config.members[0].verify_account("two")


def test_failed_reattach_is_not_a_new_refusal(config):
    seen = []

    def unknown(a):
        seen.append(a.member)
        raise AdmissionError("dot_worker_limit")

    with pytest.raises(PoolError, match="reattach"):
        run(DotPool(config), request(), submit=unknown, reattach=refuse)
    assert seen == [config.members[0]]


def test_terminal_quota_does_not_move_existing_turn(config):
    pool = DotPool(config, queue_s=0)
    with dispatch(pool, request()) as t:
        t.finish(response_id="done", output_items=[ANSWER], error_code="dot_worker_limit", retry_after=120)
    with pytest.raises(PoolError) as info:
        run(pool, request(), submit=lambda _: pytest.fail())
    assert info.value.retry_after >= 119
    assert run(pool, request("other")).member != t.member


def test_identical_stateless_prompts_are_independent(config):
    pool = DotPool(config)
    a = run(pool, request(None), response="first")
    b = run(pool, request(None), response="second")
    assert a.attempt.request.conv_id != b.attempt.request.conv_id
    for response, turn in [("first", a), ("second", b)]:
        c = run(pool, request(None, previous_response_id=response))
        assert c.attempt.request.conv_id == turn.attempt.request.conv_id


def test_expired_and_incomplete_history(base, config, monkeypatch):
    pool = DotPool(config)
    run(pool, request(), response="saved")
    changed = DotPool(configure(base, members=["two"]))
    with pytest.raises(PoolError):
        run(changed, request(text="no earlier answer"))
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 86401)
    with pytest.raises(PoolError):
        run(pool, request(previous_response_id="saved"))
    assert run(pool, request()).attempt.fresh


def test_repeated_real_refusal_recovery(config, monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    config = replace(config, members=config.members[:1])
    pool = DotPool(config, queue_s=0)
    for _ in range(2):
        with pytest.raises(PoolError):
            run(pool, request(), submit=refuse)
        now += 5000
    with pytest.raises(PoolError):
        run(pool, request(), submit=lambda _: pytest.fail())
    probes = []

    def ok(m, r):
        probes.append(r)
        return ProbeResult("completed")

    enabled = DotPool(replace(config, probe=True), probe=ok)
    assert run(enabled, request()).member == config.members[0]
    assert len(probes) == 1


def test_queued_congestion(config):
    pool = DotPool(replace(config, members=config.members[:1]), capacity=1)
    ready = threading.Event()

    def compatible(m, r):
        ready.set()
        return True

    with ThreadPoolExecutor(1) as executor:
        with dispatch(pool, request()) as t:
            waiting = executor.submit(run, pool, request("waiting"), compatible=compatible)
            assert ready.wait(2) and not waiting.done()
            t.finish()
        assert waiting.result(3).member == t.member


def test_replay_missing_emitted_history_cannot_move(config):
    pool = DotPool(config)
    run(pool, request(), output=None)
    with pytest.raises(PoolError, match="complete client"):
        run(pool, request(), submit=refuse)


def test_changed_prefix_never_takes_a_pending_call(config):
    p = DotPool(config)
    first = run(p, request(None), pending=["c1"], output=[CALL])
    altered = request(text="different history").items
    for conv in (None, "new-conversation"):
        # A result without its call belongs to the pause.
        with pytest.raises(PoolError, match="complete client"):
            run(DotPool(config), request(conv, items=[*altered, RESULT]), submit=lambda _: pytest.fail())
        # With its call it is separate work. The original pause stays with its owner.
        other = run(DotPool(config), request(conv, items=[*altered, CALL, RESULT]), response="other")
        assert other.attempt.fresh and other.attempt.request.conv_id != first.attempt.request.conv_id
    assert run(p, request(None, items=[RESULT], previous_response_id="resp")).member == first.member


def test_concurrent_distinct_conversations_reserve_before_io(config):
    pool = DotPool(config)
    together = threading.Barrier(8, timeout=8)

    def submit(a):
        together.wait()
        return a

    def job(i):
        return run(pool, request(f"parallel-{i}"), response=f"r-{i}", submit=submit).member

    with ThreadPoolExecutor(8) as executor:
        members = list(executor.map(job, range(8)))
    assert [members.count(m) for m in config.members] == [4, 4]


def test_recovered_empty_transport_reply(config):
    recovered = run(DotPool(config), request(), submit=lambda a: None, reattach=lambda a: a)
    assert recovered.exchange == recovered.attempt
    assert recovered.headers == {}


def test_quarantine_needs_trusted_identity(config):
    pool = DotPool(config, queue_s=0)
    a, b = config.members
    with dispatch(pool, request()) as turn:
        assert turn.member == a
        turn.finish(error_code="reauth_required")
    with pytest.raises(ProfileIsolationError):
        pool.reauthenticated(a, "two")
    with pytest.raises(PoolError):
        run(pool, request())
    assert run(pool, request("other")).member == b
    pool.reauthenticated(a, "one")
    assert run(pool, request()).member == a


def test_replay_claim_never_crosses_members(config):
    from dot_bridge import replay

    p = DotPool(config)
    with pytest.raises(ProfileIsolationError):
        run(p, request(receipt=object()))
    keys = []

    def submit(a):
        assert a.request.receipt is None
        keys.append(a.receipt_key)
        with replay.claim(a.member.profile.codex_home, a.receipt_key) as receipt:
            assert not receipt.data
            a.request.receipt = receipt
            if not a.failover:
                receipt.rejected()
                refuse(a)
            receipt.save(state="active", turn_id="local-only")
            raise TimeoutError

    req = request(submission_key="client-idempotency-key")
    with pytest.raises(PoolError, match="reattach"):
        run(p, req, submit=submit)
    assert len(set(keys)) == 2

    def recover(a):
        assert a.receipt_key == keys[1]
        with replay.claim(a.member.profile.codex_home, a.receipt_key) as receipt:
            assert receipt.data == dict(state="active", turn_id="local-only")
        return a

    found = run(DotPool(config), req, submit=lambda _: pytest.fail(), reattach=recover)
    assert found.member == config.members[1] and found.headers
    data = (config.root / "affinity.sqlite3").read_bytes()
    assert b"local-only" not in data and b"client-idempotency-key" not in data


def test_foreground_pool_preserves_invalid_saved_configuration(base):
    from dot_bridge.profiles import foreground_pool

    path = base.codex_home / ".dot_bridge" / "dot-pools.json"
    path.write_text("[null]\n")
    with pytest.raises(ValidationError, match="Invalid Dot pool fields"):
        foreground_pool(base, ["one", "two"], "bearer")
    assert path.read_text() == "[null]\n"


def test_standalone_pool_recipe_starts_a_listener(base, monkeypatch, tmp_path):
    import shlex
    from pathlib import Path
    from dot_bridge import cli

    manual = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf8")
    command = manual.split("For a standalone listener use `", 1)[1].split("`", 1)[0]
    program, *args = shlex.split(command)
    assert program == "dot_bridge"
    token_path = tmp_path / "test bearer"
    token_path.write_text("synthetic")
    token_path.chmod(0o600)
    args[args.index("p1,p2")] = "one,two"
    args[args.index("TOKEN_FILE")] = str(token_path)
    monkeypatch.setattr(cli, "resolve_profile", lambda **_: base)
    create = cli.create_http_server

    class Listening(BaseException):
        pass

    def listen(dispatcher, config, *, listener):
        with create(dispatcher, config, listener=listener) as server:
            assert server.state.dot_pool.config.labels == ("one", "two")
        raise Listening

    monkeypatch.setattr(cli, "create_http_server", listen)
    with pytest.raises(Listening):
        cli.main([*args, "--port", "0"])


@pytest.mark.parametrize("existing", [False, True])
def test_slow_limit_probe_respects_the_request_deadline(config, monkeypatch, existing):
    from dot_bridge import affinity, dot_limits, pool

    waits = []
    now = 0.0

    def probe(member, wait):
        nonlocal now
        waits.append(wait)
        now += wait
        return False

    router = DotPool(config, test_limit=probe)
    if existing:
        run(router, request())
    clock = SimpleNamespace(time=time.time, monotonic=lambda: now)
    monkeypatch.setattr(pool, "time", clock)
    monkeypatch.setattr(affinity, "time", clock)
    monkeypatch.setattr(pool, "TEST_WAIT_S", 0.25)
    monkeypatch.setattr(dot_limits, "health", lambda _: {"probe_due": True})
    with pytest.raises(PoolError):
        run(router, request(), deadline=now + 0.1)
    assert waits == [0.1]


def test_enabled_canary_skips_cold_and_idle_members(config, monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    pool = DotPool(replace(config, probe=True), probe=lambda *_: pytest.fail("unnecessary probe"))
    run(pool, request("first"))
    now += 86401
    run(pool, request("second"))


def test_inline_pool_prefers_the_first_window_to_end_with_room(config):
    from dot_bridge import dot_limits
    from dot_bridge.analytics import AnalyticsLedger

    pool = DotPool(config, prefer_expiring_windows=True, capacity=1)
    later, earlier = config.members

    def usage(member, ago, tokens):
        AnalyticsLedger(member.profile.codex_home).record_turn(
            profile=member.profile.name,
            plane="worker",
            status="completed",
            ts=dot_limits._stamp(time.time() - ago),
            usage={"total_tokens": tokens},
        )

    usage(later, 30, 10)
    usage(earlier, 7200, 42)
    with dispatch(pool, request("busy")) as first:
        assert first.member == earlier
        assert run(pool, request("another")).member == later
        first.finish()
    assert run(pool, request("new")).member == earlier
    usage(earlier, 0, 500000000)
    assert run(pool, request("more")).member == later
    assert run(pool, request("new")).member == earlier  # pinned conversation


def test_pool_model_routes_try_requested_model_before_substitution(base):
    model = "gpt-6.3-astra"
    cfg = configure(
        base, model_routes={model: {"first_choice": "two", "instead": {"model": "gpt-6.2-sol", "effort": "low"}}}
    )
    pool = DotPool(cfg)
    available = {"one", "two"}
    for index, expected in enumerate(["two", "one", "two"]):
        turn = run(pool, request(str(index)), compatible=lambda m, r: r.model != model or m.profile.name in available)
        assert turn.member.profile.name == expected
        choice = turn.attempt.request
        assert (choice.model, choice.effort) == ((model, "high") if available else ("gpt-6.2-sol", "low"))
        available.discard(expected)


def test_a_delayed_request_cannot_move_the_latest_arrival_backwards(config):
    pool = DotPool(config, queue_s=0)
    now = time.time()
    owner = run(pool, request(text="latest request", received=now)).member
    # A held request finishes on its owner after the later one.
    assert run(pool, request(text="held first", received=now - 2)).member == owner
    # Another listener admits the middle arrival last. Its own account is
    # unavailable and its text alone would start a new worker there.
    other = DotPool(config, queue_s=0)
    with pytest.raises(PoolError):
        run(
            other,
            request(text="held second", received=now - 1),
            starts_anew=lambda attempt: True,
            compatible=lambda member, candidate: member != owner,
        )


@pytest.mark.parametrize("kind", ["named pool", "serve --pool-profiles"])
def test_a_pool_starts_while_one_member_is_signed_out(base, monkeypatch, kind):
    from dot_bridge.profiles import foreground_pool

    def load():
        return configure(base) if kind == "named pool" else foreground_pool(base, ["one", "two"], "bearer")

    out, read = {"one"}, auth.load_auth_file

    def signed(home):
        if home.name in out:
            raise AuthError("signed out")
        return read(home)

    monkeypatch.setattr(auth, "load_auth_file", signed)
    with pytest.raises(ProfileIsolationError):
        load()  # No start has seen the account of this member, so nothing says what belongs to it.
    out.clear()
    first = load()
    DotPool(first)
    out.add("one")
    assert load() == first
    out.add("two")
    with pytest.raises(ProfileIsolationError):
        load()  # Nobody can serve.


def test_a_member_known_by_its_workspace_does_not_become_one_known_by_its_user(base, monkeypatch):
    DotPool(configure(base))

    def out(*_, **__):
        raise AuthError("signed out")

    monkeypatch.setattr(auth.AuthManager, "read", out)
    with pytest.raises(ProfileIsolationError):
        configure(base, member_key="user")


def _shifted(monkeypatch, seconds):
    from dot_bridge import affinity

    clock = SimpleNamespace(time=lambda: time.time() + seconds, monotonic=time.monotonic)
    monkeypatch.setattr(affinity, "time", clock)


@pytest.mark.parametrize(("days", "stays"), [(2, True), (7, False), (8, False)])
def test_a_route_with_an_open_tool_call_outlives_an_idle_one(config, monkeypatch, days, stays):
    pool = DotPool(config)
    asked = request()
    owner = run(pool, asked, pending=("c1",), output=(CALL,)).member
    _shifted(monkeypatch, days * 86400)
    # The other member has less to do, so it gets whatever is not bound.
    found = run(pool, replace(asked, items=[*asked.items, CALL, RESULT])).member
    assert (found == owner) == stays


def test_a_clock_that_goes_back_does_not_hold_a_new_compaction(config, monkeypatch):
    pool, now = DotPool(config, queue_s=0), time.time()
    owner = run(pool, request(text="before", received=now)).member
    _shifted(monkeypatch, -3600)
    options = dict(starts_anew=lambda attempt: True, compatible=lambda member, candidate: member != owner)
    moved = run(pool, request(text="summary", received=now - 3601), **options).member
    assert moved != owner
    options["compatible"] = lambda member, candidate: member == owner
    with pytest.raises(PoolError):  # The order counts again from the new time on.
        run(pool, request(text="held", received=now - 3650), **options)


def test_inline_pool_explains_how_to_grant_separate_bearers(tmp_path):
    from provider_harness import Harness
    from dot_bridge.http_server import parse_token_specs

    with pytest.raises(ValidationError, match="--dot-pool"):
        Harness(tmp_path, pool_profiles=("one", "two"), principals=parse_token_specs(["first", "second"]))


def test_member_setup_error_points_to_profile(base, monkeypatch):
    missing = {"members": ["one", "missing"]}
    with pytest.raises(ProfileIsolationError, match="dot_bridge profiles"):
        configure(base, **missing)

    def signed_out(_):
        raise AuthError("signed out")

    monkeypatch.setattr(auth, "load_auth_file", signed_out)
    with pytest.raises(ProfileIsolationError, match="one.*sign-in"):
        configure(base)


def test_pool_with_only_revoked_sign_ins_refuses_start(base, monkeypatch):
    revoked = set()
    monkeypatch.setattr(auth, "revoked_sign_in", lambda home: home.name in revoked)
    config = configure(base)
    DotPool(config)
    revoked.add("one")
    assert configure(base) == config
    revoked.add("two")
    with pytest.raises(ProfileIsolationError):
        configure(base)
