from test_mcp_compute import call, server, scope
from dot_bridge import mcp_stdio


def test_replace_is_gated_and_session_scoped(tmp_path):
    d = server(tmp_path, destructive=False)
    try:
        assert "compute_replace" in mcp_stdio.DESTRUCTIVE_GATED_TOOLS
        report, failed = call(d, "compute_replace", http=True, scope=scope("one"), unfit=True)
        assert failed and report["code"] == "destructive_tool_disabled"
    finally:
        d.close()


def test_mcp_calls_same_command(tmp_path, monkeypatch):
    from dot_bridge import compute_replace

    received = []

    def apply(manager, target, **opts):
        received.append((target, opts))
        return {"schema": "compute-replace/1", "machines": []}, 0

    monkeypatch.setattr(compute_replace, "command", apply)
    d = server(tmp_path)
    try:
        report, failed = call(d, "compute_replace", unfit=True, dry_run=True)
        assert received[0][1]["dry_run"]
        assert not failed and report["machines"] == []
        assert received[0][0] == "--unfit"
        report, failed = call(d, "compute_replace", unfit=True, lease="sample")
        assert failed and len(received) == 1
    finally:
        d.close()


def test_lease_string_cannot_select_an_unfit_batch(tmp_path, monkeypatch):
    from dot_bridge import compute_replace

    calls = []
    monkeypatch.setattr(compute_replace, "command", lambda *a, **kw: (calls.append(a) or {"machines": []}, 0))
    d = server(tmp_path)
    try:
        report, failed = call(d, "compute_replace", lease="--unfit")
        assert failed and not calls
    finally:
        d.close()


def test_hidden_and_absent_names_have_the_same_scoped_refusal():
    import pytest
    from types import SimpleNamespace
    from dot_bridge import compute_replace
    from dot_bridge.errors import BridgeError

    rows = {"env-" + "f" * 32: {"compute": {"alias": "private"}, "state": "running"}}
    manager = SimpleNamespace(records=lambda: rows)
    failures = []
    for name in ("private", "absent"):
        with pytest.raises(BridgeError) as exc:
            compute_replace.snapshot(manager, name, set())
        failures.append((exc.value.code, str(exc.value)))
    assert failures[0] == failures[1]


def test_kept_and_ended_spares_preserve_session_ownership(tmp_path, monkeypatch):
    from dot_bridge import compute_replace, mcp_compute

    d = server(tmp_path)
    me = scope("one")
    other = scope("two")
    owners = mcp_compute._owners(d, tmp_path)
    owners.update(taken=other, ended=me, old=me)
    row = dict(
        state="replaced",
        source="old",
        candidates=[
            dict(handle="taken", kept=True),
            dict(handle="ended", ended=True),
            dict(handle="unknown", unconfirmed=True),
            dict(handle="new"),
        ],
    )
    monkeypatch.setattr(compute_replace, "command", lambda *a, **kw: ({"machines": [row]}, 0))
    try:
        _, failed = call(d, "compute_replace", http=True, scope=me, unfit=True)
        assert not failed and owners == {"taken": other, "new": me}
    finally:
        d.close()


def test_deleted_lease_preview_observes_the_original_session_scope(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_calls, compute_replace_gate, mcp_compute
    from dot_bridge.env_access import Environments

    handle = "env-" + "1" * 32
    owner = scope("original")
    monkeypatch.setattr(compute_replace_gate, "OFFERED", True)
    dispatcher = server(tmp_path)
    manager = Environments(tmp_path, None, None)
    manager.path.parent.mkdir(parents=True, exist_ok=True)
    manager._store(
        handle,
        dict(
            mode="draft",
            state="running",
            created=1000,
            owner=None,
            compute=dict(generation=handle, alias="work", schema=2, session_bound=True),
        ),
    )
    mcp_compute._owners(dispatcher, tmp_path)[handle] = owner
    monkeypatch.setattr(mcp_compute, "environments", lambda *a: manager)

    def down(m, worker, *args, **options):
        m._remove_released(SimpleNamespace(settled=lambda _: None), worker, confirmed_compute=True)
        return dict(schema="compute/1", state="released", handle=worker), 0

    monkeypatch.setattr(compute_calls, "down", down)
    try:
        _, failed = call(dispatcher, "compute_down", http=True, scope=owner, lease=handle, yes=True)
        assert not failed and not mcp_compute._owners(dispatcher, tmp_path)
        report, failed = call(dispatcher, "compute_replace", http=True, scope=owner, lease=handle, dry_run=True)
        assert not failed and "1 machine" in report["machines"][0]["detail"]
        assert manager.released_status(handle)["replacement_template"]["session_bound"] is True
        for options in (dict(http=True, scope=scope("different")), dict()):
            report, failed = call(dispatcher, "compute_replace", lease=handle, dry_run=True, **options)
            assert failed and report["code"] == "unknown_id"
    finally:
        dispatcher.close()
