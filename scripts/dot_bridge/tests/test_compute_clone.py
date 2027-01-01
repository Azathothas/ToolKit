# SPDX-License-Identifier: 0BSD
from types import SimpleNamespace

import pytest
from dot_bridge import cli, compute_clone, mcp_compute
from dot_bridge.errors import BridgeError


def specs():
    return {
        spec.name: spec
        for spec in mcp_compute.compute_tool_specs(
            None,
            lambda name, desc, props, required, hints, handler: SimpleNamespace(name=name, handler=handler),
            {},
            {},
        )
    }


def test_gate_precedes_access(monkeypatch):
    assert not compute_clone.OFFERED
    assert "compute_clone" not in specs()
    with pytest.raises(BridgeError, match="live checks"):
        compute_clone.command(None, "old", dry_run=True)
    with pytest.raises((BridgeError, SystemExit)):
        cli._build_parser().parse_args(["compute", "clone", "old"])


def test_preview_uses_source_only(monkeypatch):
    monkeypatch.setattr(compute_clone, "OFFERED", True)
    args = cli._build_parser().parse_args(["compute", "clone", "old", "--name", "new", "--dry-run", "--json"])
    assert args.as_json and args.compute_action == "clone"
    assert "compute_clone" in specs()
    calls = []

    def inspect(manager, old, with_secrets):
        calls.append((manager, old, with_secrets))
        return {"schema": "compute-clone-inventory/1", "files": [], "unknown": []}

    monkeypatch.setattr(compute_clone, "inspect", inspect)
    report, code = compute_clone.command(None, args.handle, name=args.name, dry_run=args.dry_run)
    assert code == 0 and report["destination"] == "new" and report["purchases"] == 0
    assert calls == [(None, "old", False)]


def test_clone_returns_inventory_and_price_before_purchase(monkeypatch):
    monkeypatch.setattr(compute_clone, "OFFERED", True)
    seen = {"schema": "compute-clone-inventory/1", "files": [], "unknown": []}
    monkeypatch.setattr(compute_clone, "inspect", lambda *args: seen)
    report, code = compute_clone.command(None, "old", name="new")
    assert (
        code
        and report["reason"] == "confirmation_required"
        and report["purchases"] == 0
        and report["inventory"] is seen
    )
    assert report["planned_purchases"] == 4 and "This buys 4 machines" in report["detail"]


def test_human_preview_shows_sizes_secrets_and_access():
    observed = {
        "files": [dict(path="/home/user/.env", bytes=19, reason="secret excluded", kind="file")],
        "secret_files": 1,
        "access": "Only paths writable by the destination login can be restored.",
        "unknown": ["/opt/app"],
        "packages": {},
        "users": [],
        "groups": [],
        "units": [],
        "crontabs": [],
        "containers": {},
        "processes": [],
    }
    shown = compute_clone.display(dict(inventory=observed, source="old", destination="new", purchases=0))
    assert "0 leases" in shown and "/home/user/.env" in shown and "19 bytes" in shown
    assert "secret excluded" in shown and "/opt/app" in shown and observed["access"] in shown


def test_mcp_authorizes_each_lease_and_returns_cli_inventory(monkeypatch):
    monkeypatch.setattr(compute_clone, "OFFERED", True)
    manager = object()
    monkeypatch.setattr(mcp_compute, "environments", lambda *args: manager)
    monkeypatch.setattr(mcp_compute, "http_owner", lambda *args: "session")
    checked = []

    def authorize(dispatcher, ctx, target, lease):
        assert target is manager
        checked.append(lease)
        return lease + "-handle"

    monkeypatch.setattr(mcp_compute, "_authorize", authorize)
    monkeypatch.setattr(
        compute_clone, "compare_machines", lambda m, old, fresh, secrets: dict(old=old, reference=fresh, opt_in=secrets)
    )
    report = specs()["compute_clone"].handler(
        dict(lease="old", name="new", compare_to="fresh", with_secrets=True, dry_run=True), None
    )
    assert checked == ["old", "fresh"] and report["purchases"] == 0
    assert report["inventory"] == dict(old="old-handle", reference="fresh-handle", opt_in=True)


def test_reserved_source_and_destination_fence_before_guest_dispatch(monkeypatch):
    import hashlib
    from dot_bridge import compute_clone_wire, compute_replace_work, compute_session

    monkeypatch.setattr(compute_clone, "OFFERED", True)
    item = dict(id="a" * 24, stage="copy", handle="old", winner="winner", candidates={"winner": {"handle": "new"}})
    checked = []

    def disk(m, plan, handle):
        checked.append(handle)
        return {}, {"workspace": handle}

    monkeypatch.setattr(compute_replace_work, "recorded_disk", disk)
    monkeypatch.setattr(compute_session, "ssh_invocation", lambda *args: (["fake"], None))
    monkeypatch.setattr(compute_clone_wire, "call", lambda argv, request, **kw: request)
    request = compute_clone.stage_reserved(None, item, "config", {"direct": "dest"})
    assert checked == ["old", "new"] and request["verb"] == "stage"
    assert request["disk_hash"] == hashlib.sha256(b"old").hexdigest()
    assert request["body"]["target"]["disk_hash"] == hashlib.sha256(b"new").hexdigest()


def test_optional_third_lease_is_named_before_measurement(monkeypatch):
    from dot_bridge import compute_fleet_look

    monkeypatch.setattr(compute_clone, "OFFERED", True)
    args = cli._build_parser().parse_args(["compute", "clone", "old", "--via", "middle", "--dry-run"])
    calls = []

    def running(m, name):
        calls.append(name)
        return name + "-handle", {}

    monkeypatch.setattr(compute_fleet_look, "running", running)
    monkeypatch.setattr(compute_clone, "inspect", lambda *args: {"files": [], "unknown": []})
    report, code = compute_clone.command(None, args.handle, dry_run=args.dry_run, via=args.via)
    assert code == 0 and report["transfer"]["via"] == "middle-handle"
    assert report["transfer"]["measurements"] == [] and report["purchases"] == 0


def test_mcp_default_clone_previews_cost_and_inventory(monkeypatch):
    from dot_bridge.mcp_stdio import _reports_failure

    monkeypatch.setattr(compute_clone, "OFFERED", True)
    monkeypatch.setattr(mcp_compute, "environments", lambda *args: None)
    monkeypatch.setattr(mcp_compute, "http_owner", lambda *args: None)
    monkeypatch.setattr(compute_clone, "inspect", lambda *args: {"files": [], "unknown": []})
    result = specs()["compute_clone"].handler({"lease": "old"}, None)
    assert _reports_failure("compute_clone", result) and result["code"] == result["reason"] == "confirmation_required"
    assert result["planned_purchases"] == 4 and result["exit_code"] == 1 and "inventory" in result


def test_incomplete_inventory_receipt_is_a_typed_refusal(monkeypatch):
    from dot_bridge import compute_fleet_look, compute_session, ssh_family

    monkeypatch.setattr(compute_fleet_look, "running", lambda *args: ("old", {}))
    monkeypatch.setattr(compute_session, "ssh_invocation", lambda *args: (["stub"], None))
    monkeypatch.setattr(
        ssh_family,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0, stdout=b'{"schema":"compute-clone-inventory/1","extra":"private fixture"}'
        ),
    )
    with pytest.raises(BridgeError) as exc:
        compute_clone.inspect(None, "old", False)
    assert exc.value.code == "clone_inventory_failed" and "private fixture" not in str(exc.value)


def test_reading_closed_clone_gate_skips_guest_inventory_import():
    import subprocess
    import sys

    subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            "import sys; from dot_bridge import compute_clone; "
            "assert not compute_clone.OFFERED and 'dot_bridge.compute_clone_guest' not in sys.modules",
        ],
        check=True,
    )


def test_compact_preview_and_staging_keep_complete_private_report(tmp_path, monkeypatch):
    import json
    import tempfile
    from pathlib import Path

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    rows = [dict(path=str(i), reason=r, bytes=2) for i in range(33) for r in ("first", "second")]
    source = dict(
        inventory=dict(files=rows, root_sizes={"/work": {"logical_bytes": 132}}),
        copy=dict(proof=dict(equal=list(range(33)), missing=rows)),
    )
    compact = compute_clone.summary(source)
    assert len(compact["inventory"]["files"]) == 40
    assert compact["inventory"]["root_sizes"] == source["inventory"]["root_sizes"]
    assert len(compact["copy"]["proof"]["missing"]) == 40
    assert compact["counts"]["copy.proof.equal"]["total"] == 33
    assert json.loads(Path(compact["full_report"]).read_text()) == source
    monkeypatch.setattr(compute_clone, "OFFERED", True)
    assert cli._build_parser().parse_args(["compute", "clone", "old", "--full"]).full


def test_clone_offered_and_list_resume_words(tmp_path, monkeypatch):
    from dot_bridge import compute_replace_plan as plan

    monkeypatch.setattr(compute_clone, "OFFERED", True)
    assert compute_clone.OFFERED and "compute_clone" in specs()
    item = dict(operation="clone", stage="copy", handle="source", destination="branch", id="op")
    data = dict(target="dev", sources=[item])
    monkeypatch.setattr(plan.Plan, "by_id", lambda *a: (data, item))
    assert "compute clone dev --name branch --yes" in plan.clone_notice(tmp_path, dict(replacement_source_claim="op"))
    assert "compute clone dev --name branch --yes" in plan.clone_notice(tmp_path, dict(replacement_id="op", fleet="op"))


def test_failed_summary_leaves_no_partial_private_report(tmp_path, monkeypatch):
    import tempfile
    import errno

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    def interrupted(report, stream):
        stream.write("partial inventory")
        raise OSError(errno.ENOSPC, "full")

    monkeypatch.setattr(compute_clone.json, "dump", interrupted)
    report = {"files": list(range(21))}
    result = compute_clone.summary(report)
    assert result["files"] == report["files"] and result["report_warning"]
    assert not list(tmp_path.iterdir())
