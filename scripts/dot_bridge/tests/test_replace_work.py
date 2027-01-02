from types import SimpleNamespace

import pytest

from dot_bridge.errors import BridgeError
from guest_files import guest_files  # noqa: F401


def test_conflict_stops_copy_before_write(monkeypatch):
    from dot_bridge import compute_replace_work as work

    item = dict(handle="old", winner="new", candidates={"new": {"handle": "candidate"}}, copied={"file": "b" * 64})

    def remote(manager, item, worker, verb, *args):
        assert verb == "inventory"
        return {"file": ("a" if worker == "old" else "b") * 64}

    from dot_bridge import compute_fleet_end

    monkeypatch.setattr(compute_fleet_end, "holdings", lambda *a: (None, "busy"))
    monkeypatch.setattr(work, "require_movable", lambda *a: None)
    monkeypatch.setattr(work, "remote", remote)
    with pytest.raises(BridgeError, match="conflict"):
        work.copy(SimpleNamespace(record=lambda h: {}), item, lambda: None)


def test_failed_setup_never_gets_a_fresh_request(tmp_path):
    from dot_bridge import compute_replace_work as work

    digest = "a" * 64
    row = {"compute": {"setup_requests": {digest: {"result": {"exit_code": 1}, "failed": True}}}}
    item = dict(handle="old", winner="new", setup=digest, candidates={"new": {"handle": "candidate"}})
    with pytest.raises(BridgeError, match="setup"):
        work.setup(SimpleNamespace(home=tmp_path, record=lambda w: row), item)


@pytest.mark.parametrize("bad", [{"/": "a" * 64}, {"../home": "a" * 64}, {"repo": None}])
def test_scan_never_exempts_an_unverified_path(monkeypatch, bad):
    from dot_bridge import compute_replace_work as work

    monkeypatch.setattr(work, "remote", lambda *args: bad)
    with pytest.raises(BridgeError, match="inventory"):
        work.verify(None, dict(handle="old", winner="new", candidates={"new": {"handle": "n"}}, files=bad))


def test_selected_disk_cannot_be_taken_before_trial(tmp_path):
    from dot_bridge import compute_replace_work as work

    row = {
        "state": "running",
        "compute": {
            "generation": "new",
            "workspace_id": "current",
            "replacement_id": "batch",
            "fleet_was": {"why": "assigned"},
        },
    }
    manager = SimpleNamespace(record=lambda w: row)
    item = dict(
        id="batch",
        handle="old",
        disk="original",
        winner="candidate",
        candidates={"candidate": {"handle": "new", "disk": "current"}},
        trial="work",
        trial_id="0" * 32,
    )
    with pytest.raises(BridgeError, match="no longer reserved"):
        work.trial(manager, item)


def test_trial_inputs_arrive_before_other_work(monkeypatch):
    from dot_bridge import compute_replace_work as work

    item = dict(
        id="a" * 24,
        handle="old",
        winner="spare",
        candidates={"spare": {"handle": "new"}},
        trial="tools/try",
        inputs=["sample"],
    )
    src = {"tools": "a" * 64, "sample": "b" * 64, "work": "c" * 64}
    dst = {}

    def remote(manager, item, worker, verb, *args):
        if verb == "inventory":
            return dict(src if worker == "old" else dst)
        name, digest = args
        if verb == "install":
            dst[name] = digest
        return f"/stage/.cache/dot-bridge/replace-{item['id']}/{digest}.tar"

    monkeypatch.setattr(work, "require_movable", lambda *a: None)
    monkeypatch.setattr(work, "remote", remote)
    monkeypatch.setattr(work.compute_copy, "command", lambda *a: ({}, 0))
    work.copy(None, item, lambda: None)
    assert set(dst) == {"tools", "sample"}
    work.copy(None, item, lambda: None, remaining=True)
    assert dst == src


def test_nested_trial_output_can_coexist_with_verified_input(tmp_path, monkeypatch):
    from dot_bridge import compute_replace_work as work, replace_files as files

    import shutil

    data = tmp_path / "old/tools"
    data.mkdir(parents=True)
    (data / "input").write_bytes(b"original")
    shutil.copytree(tmp_path / "old", tmp_path / "new")
    output = tmp_path / "new" / "tools" / "out" / "trial"
    output.parent.mkdir()
    output.write_bytes(b"verified result")
    item = dict(
        handle="old",
        winner="spare",
        candidates={"spare": {"handle": "new"}},
        files=files.inventory(tmp_path / "old"),
        trial_outputs={"tools/out/trial": files.digest(output)},
        trial_additions=["tools/out"],
    )

    def answer(manager, item, handle, verb, *args):
        root = tmp_path / handle
        if verb == "inventory":
            return files.inventory(root)
        if verb == "recovered":
            return files.inventory(root, additions=args)
        if verb == "repos":
            return {}
        if verb == "expect":
            return files.digest(root / args[0])
        pytest.fail(verb)

    monkeypatch.setattr(work, "remote", answer)
    from types import SimpleNamespace
    from dot_bridge import compute_lifecycle

    manager = SimpleNamespace(record=lambda handle: {"state": "running"})
    monkeypatch.setattr(compute_lifecycle, "grant_deadline", lambda *a: float("inf"))
    work.verify(manager, item)
    (tmp_path / "new/tools/input").write_text("later edit")
    with pytest.raises(BridgeError, match="changed"):
        work.verify(manager, item)


def test_failed_setup_continuation_names_the_existing_job(tmp_path):
    from dot_bridge import compute_replace_work as work, mcp_compute
    from dot_bridge.errors import BridgeError

    digest = "a" * 64
    manager = SimpleNamespace(
        home=tmp_path, record=lambda _: {"compute": {"setup_requests": {digest: {"failed": True}}}}
    )
    item = dict(winner="candidate", setup=digest, candidates={"candidate": {"handle": "new"}})
    with pytest.raises(BridgeError) as caught:
        work.setup(manager, item)
    argv = caught.value.details["next_argv"]
    assert argv[-4:] == ["job", "log", "new", "setup"]
    assert mcp_compute.next_call(argv) == {
        "tool": "compute_job",
        "arguments": {"action": "log", "lease": "new", "name": "setup"},
    }


@pytest.mark.parametrize("verb,expected", [("empty_outputs", False), ("repos", {})])
def test_guest_receives_repository_code_only_for_repository_checks(tmp_path, monkeypatch, verb, expected):
    import json
    import subprocess
    import sys
    from dot_bridge import compute_replace_work as work

    (tmp_path / ".dot-bridge-lease").write_text("disk")
    monkeypatch.setattr(work, "recorded_disk", lambda *a: ({}, {"workspace": "disk"}))

    def on_machine(manager, row, argv, timeout):
        program = argv[3]
        assert ("def git_receipt(" in program) == (verb == "repos")
        program = program.replace('root = Path("/workspace")', "root = Path(" + repr(str(tmp_path)) + ")")
        script = tmp_path / "guest.py"
        script.write_text(program, encoding="utf-8")
        result = subprocess.run(
            [sys.executable, argv[1], script, *argv[4:]], cwd=tmp_path, capture_output=True, check=True, text=True
        )
        assert json.loads(result.stdout) == expected
        return {"exit_code": 0, "stdout": result.stdout}

    monkeypatch.setattr(work.compute_fleet_look, "on_machine", on_machine)
    assert work.remote(None, {"id": "a" * 24, "handle": "old"}, "old", verb) == expected


@pytest.mark.parametrize("code,flag", [("replacement_conflict", True), ("saved_source_changed", "true")])
def test_only_a_typed_source_change_can_restart_an_automatic_copy(monkeypatch, code, flag):
    from types import SimpleNamespace
    from dot_bridge import compute_replace as swap
    from dot_bridge.errors import BridgeError

    calls = []

    def advance(*args):
        calls.append(1)
        raise BridgeError("Files changed.", code=code, details={"copy_again": flag})

    monkeypatch.setattr(swap, "advance", advance)
    with pytest.raises(BridgeError) as caught:
        swap.proceed(None, SimpleNamespace(save=lambda data: None), {}, {"stage": "copy", "handle": "old"})
    assert calls == [1] and caught.value.code == code


def test_an_expired_winner_cannot_pass_the_final_comparison(monkeypatch):
    from types import SimpleNamespace
    from dot_bridge import compute_lifecycle, compute_replace_work as work
    from dot_bridge.errors import BridgeError

    row = dict(state="running", compute={"grant": 9000})
    manager = SimpleNamespace(record=lambda handle: row)
    item = dict(handle="old", winner="slot", candidates={"slot": {"handle": "new"}}, files={})
    monkeypatch.setattr(work, "inventory", lambda *a: {})
    monkeypatch.setattr(work, "remote", lambda *a: {})
    monkeypatch.setattr(compute_lifecycle, "service_time", lambda: 1000)
    monkeypatch.setattr(compute_lifecycle, "grant_deadline", lambda m, r: 999)
    with pytest.raises(BridgeError) as caught:
        work.verify(manager, item)
    assert caught.value.code == "lease_expired"


def test_report_distinguishes_newlines_from_literal_filename_characters():
    from dot_bridge import compute_replace_work as work

    report = work.named_entries(["a\nb", "a?b", "a\\nb"])
    assert report.splitlines() == [report]
    assert len(set(report.split(", "))) == 3


@pytest.mark.parametrize("baseline", [{}, {"file": "c" * 64}])
def test_first_copy_preserves_a_winner_file_without_matching_setup_evidence(monkeypatch, baseline):
    from dot_bridge import compute_fleet_end, compute_replace_work as work
    from dot_bridge.errors import BridgeError

    item = dict(handle="old", winner="slot", candidates={"slot": {"handle": "new"}}, setup_outputs=baseline)
    monkeypatch.setattr(work, "require_movable", lambda *a: None)
    monkeypatch.setattr(work, "inventory", lambda m, i, h, selected: {"file": ("a" if h == "old" else "b") * 64})
    monkeypatch.setattr(compute_fleet_end, "holdings", lambda *a: (dict(containers=[], missed=[]), None))
    monkeypatch.setattr(work, "remote", lambda *a: pytest.fail("started replacing the unique winner file"))
    with pytest.raises(BridgeError, match="/workspace/file") as error:
        work.copy(SimpleNamespace(record=lambda _: {}), item, lambda: None)
    assert error.value.code == "replacement_conflict"


@pytest.mark.parametrize("replay", [False, True])
def test_setup_records_only_entries_created_during_the_observed_run(monkeypatch, replay):
    import hashlib
    from pathlib import Path
    from dot_bridge import compute_replace_work as work

    data = b"echo setup"
    digest = hashlib.sha256(data).hexdigest()
    item = dict(handle="old", winner="slot", setup=digest, candidates={"slot": {"handle": "new"}})
    requests = {digest: {"phase": "received"}} if replay else {}
    manager = SimpleNamespace(record=lambda h: {"compute": {"setup_requests": requests}})
    monkeypatch.setattr(work, "recorded_disk", lambda *a: ({}, {"workspace": "new"}))
    monkeypatch.setattr(work, "remote", lambda *a: "/workspace/.dot-bridge-setup/" + digest + "/install")

    def pull(m, h, original, destination):
        Path(destination).write_bytes(data)
        return {}, 0

    monkeypatch.setattr(work.compute_calls, "pull", pull)
    monkeypatch.setattr(work.compute_job, "setup", lambda *a, **kw: {"exit_code": 0})
    scans = iter([{"existing": "a" * 64}, {"existing": "b" * 64, "new": "c" * 64}])
    monkeypatch.setattr(work, "inventory", lambda *a: next(scans))
    work.setup(manager, item)
    assert item.get("setup_outputs", {}) == ({} if replay else {"new": "c" * 64})


def test_recopied_source_preserves_conflict_found_during_cleanup(monkeypatch):
    from dot_bridge import compute_fleet_end, compute_replace_work as work
    from dot_bridge.errors import BridgeError

    before, after = "a" * 64, "b" * 64
    item = dict(
        handle="old", winner="slot", candidates={"slot": {"handle": "new"}}, files={"work": before}, transferring="work"
    )
    monkeypatch.setattr(work, "require_movable", lambda *a: None)
    monkeypatch.setattr(work, "inventory", lambda m, i, h, names: {"work": after if h == "old" else before})
    monkeypatch.setattr(compute_fleet_end, "holdings", lambda *a: (dict(containers=[], missed=[]), None))

    def remote(m, i, h, verb, *args):
        assert verb == "release", "started another transfer after a displaced save was found"
        if h == "new":
            raise BridgeError(
                "Changed during exchange", code="replacement_unverified", details={"displaced_path": "/workspace/work"}
            )

    monkeypatch.setattr(work, "remote", remote)
    with pytest.raises(BridgeError) as error:
        work.copy(SimpleNamespace(record=lambda _: {}), item, lambda: None)
    assert error.value.details["displaced_path"] == "/workspace/work"
    assert item["transferring"] == "work" and item["files"]["work"] == before


def test_pending_publication_is_reconciled_before_a_new_entry(monkeypatch):
    from dot_bridge import compute_replace_work as work
    from dot_bridge.errors import BridgeError

    item = dict(
        handle="old",
        winner="slot",
        candidates={"slot": {"handle": "new"}},
        files={"waiting": "c" * 64},
        transferring="waiting",
    )
    monkeypatch.setattr(work, "require_movable", lambda *a: None)

    def inventory(m, i, h, names):
        return {"added": "b" * 64, "waiting": "c" * 64} if h == "old" else {"waiting": "c" * 64}

    monkeypatch.setattr(work, "inventory", inventory)

    def remote(m, i, h, verb, name, value):
        assert (verb, name, i["transferring"]) == ("release", "waiting", "waiting")
        if h == "new":
            raise BridgeError(
                "Competing save", code="replacement_unverified", details={"displaced_path": "/workspace/waiting"}
            )

    monkeypatch.setattr(work, "remote", remote)
    with pytest.raises(BridgeError, match="Competing save"):
        work.copy(None, item, lambda: None)
    assert "added" not in item.get("copied", {})


def test_requested_setup_runs_after_copy_on_the_verified_disk(tmp_path, monkeypatch):
    from dot_bridge import cli, compute_replace as swap

    script = tmp_path / "configure.sh"
    script.write_bytes(b"exit 0")
    args = cli._build_parser().parse_args(
        ["compute", "replace", "box", "--setup", str(script), "--setup-timeout", "2m"]
    )
    item = dict(
        stage="inspect",
        winner="winner",
        candidates={"winner": {"handle": "new"}},
        requested_setup={"name": script.name},
        handle="old",
    )
    seen = []
    monkeypatch.setattr(swap.work, "recorded_disk", lambda *a: ({}, {"workspace_id": "disk"}))
    monkeypatch.setattr(swap.compute_job, "setup", lambda *a, **kw: seen.append((a, kw)) or {"exit_code": 1})
    with pytest.raises(BridgeError, match="source keeps its name"):
        swap.work.requested_setup(None, item, args.setup_file.read_bytes(), args.setup_timeout)
    assert seen == [((None, "new", script.name, b"exit 0"), {"once_on": {"workspace_id": "disk"}, "timeout": "2m"})]


def test_replacement_names_the_setup_that_displaced_it(monkeypatch, tmp_path):
    import hashlib
    from pathlib import Path
    from dot_bridge import compute_replace_work as work

    digest = hashlib.sha256(b"true").hexdigest()
    manager = SimpleNamespace(
        home=tmp_path, record=lambda _: {"compute": {"setup_requests": {digest: {"phase": "sent"}}}}
    )
    item = dict(handle="old", winner="new", setup=digest, candidates={"new": {"handle": "candidate"}})
    monkeypatch.setattr(work, "recorded_disk", lambda *a: (None, {"workspace": "disk"}))
    monkeypatch.setattr(work, "remote", lambda *a: f"/workspace/.dot-bridge-setup/{digest}/init")
    monkeypatch.setattr(work.compute_calls, "pull", lambda *a: (Path(a[-1]).write_bytes(b"true"), 0))
    current = "b" * 64
    result = dict(
        state="not_started",
        reason="setup_superseded",
        detail=f"Newer setup {current}",
        next_argv=["job", "list", "candidate"],
    )
    monkeypatch.setattr(work.compute_job, "setup", lambda *a, **kw: result)
    with pytest.raises(BridgeError) as refused:
        work.setup(manager, item)
    assert refused.value.code == "setup_superseded" and current in str(refused.value)
    assert refused.value.details["next_argv"] == result["next_argv"]
