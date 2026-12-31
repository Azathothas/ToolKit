# SPDX-License-Identifier: 0BSD
import pytest

from dot_bridge import compute_replace_candidates as candidates
from dot_bridge.errors import BridgeError


def sample(seconds, rate, failed=0):
    return dict(
        seconds=seconds,
        network=dict(asked=8, failed=failed, slow=0),
        download=dict(state="complete", mb_s=rate, target="sample"),
        boot="seen",
    )


def test_clone_selects_fastest_clean_candidate_even_when_source_is_faster():
    speeds = dict(slow=sample(9, 10), quick=sample(6, 20), broken=sample(2, 50, 1))
    assert candidates.select(sample(4, 10), speeds, {}, clone=True) == "quick"
    assert candidates.select(sample(4, 10), speeds, {}) is None


def test_clone_requires_release_receipts_for_every_spare():
    from dot_bridge import compute_clone_operation as operation

    item = dict(
        names=["a", "b", "c", "d"],
        winner="c",
        candidates={name: dict(handle=name, ready=True, ended=name != "c") for name in "abcd"},
    )
    operation.require_spares(item)
    item["candidates"]["d"].update(ended=False, unconfirmed=True)
    with pytest.raises(BridgeError) as caught:
        operation.require_spares(item)
    assert caught.value.code == "cleanup_pending"


def test_paid_cli_and_mcp_use_the_same_clone_entrypoint(monkeypatch):
    from dot_bridge import cli, compute_clone, mcp_compute
    from test_compute_clone import specs

    monkeypatch.setattr(compute_clone, "OFFERED", True)
    parsed = cli._build_parser().parse_args(["compute", "clone", "source", "--name", "branch", "--yes", "--json"])
    assert parsed.yes and parsed.as_json and parsed.name == "branch"
    assert "compute_clone" in mcp_compute.DESTRUCTIVE
    manager = object()
    monkeypatch.setattr(mcp_compute, "environments", lambda *a: manager)
    monkeypatch.setattr(mcp_compute, "http_owner", lambda *a: None)
    monkeypatch.setattr(compute_clone, "command", lambda m, old, **kw: (kw, 0))
    result = specs()["compute_clone"].handler(dict(lease="source", name="branch", yes=True), None)
    assert result["yes"] and result["name"] == "branch"


def test_closed_and_destructive_mcp_gates_precede_purchase(tmp_path, monkeypatch):
    from dot_bridge import compute_clone, mcp_stdio
    from test_mcp_compute import call, server, scope

    monkeypatch.setattr(compute_clone, "OFFERED", True)
    monkeypatch.setattr(compute_clone, "command", lambda *a, **kw: pytest.fail("called paid command"))
    server_without_purchase = server(tmp_path, destructive=False)
    try:
        assert "compute_clone" in mcp_stdio.DESTRUCTIVE_GATED_TOOLS
        report, failed = call(
            server_without_purchase, "compute_clone", http=True, scope=scope("owner"), lease="dev", yes=True
        )
        assert failed and report["code"] == "destructive_tool_disabled"
    finally:
        server_without_purchase.close()


def test_replayed_mcp_clone_receipt_keeps_other_sessions_owners(tmp_path, monkeypatch):
    from dot_bridge import compute_clone, mcp_compute
    from test_mcp_compute import call, server, scope

    monkeypatch.setattr(compute_clone, "OFFERED", True)
    dispatcher = server(tmp_path)
    own, other = scope("first"), scope("second")
    owners = mcp_compute._owners(dispatcher, tmp_path)
    owners.update(old=own, taken=other, released=other)

    def apply(manager, target, **options):
        assert target == "old" and "old" in options["visible"]
        return dict(candidates=[dict(handle="new"), dict(handle="taken"), dict(handle="released", ended=True)]), 0

    monkeypatch.setattr(compute_clone, "command", apply)
    try:
        _, failed = call(dispatcher, "compute_clone", http=True, scope=own, lease="old", yes=True)
        assert not failed and owners == {"old": own, "taken": other, "released": other, "new": own}
    finally:
        dispatcher.close()


@pytest.mark.parametrize("tool", ["compute_replace", "compute_clone"])
def test_paused_gateway_account_cannot_start_reserved_candidates(tmp_path, monkeypatch, tool):
    from types import SimpleNamespace
    from dot_bridge import compute_clone, compute_replace, compute_replace_gate, mcp_compute
    from dot_bridge.gateway_share import Shares
    from test_mcp_compute import call, scope, server

    monkeypatch.setattr(compute_clone, "OFFERED", True)
    monkeypatch.setattr(compute_replace_gate, "OFFERED", True)
    dispatcher = server(tmp_path)
    dispatcher.gateway_shares = Shares(tmp_path)
    dispatcher.gateway_shares.pause(dispatcher.profile_ctx.name, None)
    owner = scope("session")
    mcp_compute._owners(dispatcher, tmp_path)["old"] = owner
    launched = []

    def start(manager, args):
        launched.append(args.name)
        return {"reason": "no_capacity"}, 1

    def apply(*args, **options):
        manager = SimpleNamespace(record=lambda _: {"compute": {}}, records=lambda: {})
        item = dict(handle="old", id="batch", names=["spare"], candidates={}, deadline=10**10)
        candidates.admit(manager, item, lambda: None)
        return {"machines": [], "candidates": []}, 0

    monkeypatch.setattr(candidates.compute_admission, "launch", start)
    monkeypatch.setattr(compute_clone if tool == "compute_clone" else compute_replace, "command", apply)
    try:
        report, failed = call(dispatcher, tool, http=True, scope=owner, lease="old", yes=True)
        assert failed and report["code"] == "gateway_share_limit" and not launched
    finally:
        dispatcher.close()
