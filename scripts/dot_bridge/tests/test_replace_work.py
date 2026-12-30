from types import SimpleNamespace

import pytest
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
    with pytest.raises(Exception, match="conflict"):
        work.copy(SimpleNamespace(record=lambda h: {}), item, lambda: None)


def test_failed_setup_never_gets_a_fresh_request(tmp_path):
    from dot_bridge import compute_replace_work as work

    digest = "a" * 64
    row = {"compute": {"setup_requests": {digest: {"result": {"exit_code": 1}, "failed": True}}}}
    item = dict(handle="old", winner="new", setup=digest, candidates={"new": {"handle": "candidate"}})
    with pytest.raises(Exception, match="setup"):
        work.setup(SimpleNamespace(home=tmp_path, record=lambda w: row), item)


@pytest.mark.parametrize("bad", [{"/": "a" * 64}, {"../home": "a" * 64}, {"repo": None}])
def test_scan_never_exempts_an_unverified_path(monkeypatch, bad):
    from dot_bridge import compute_replace_work as work

    monkeypatch.setattr(work, "remote", lambda *args: bad)
    with pytest.raises(Exception, match="inventory"):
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
    with pytest.raises(Exception, match="no longer reserved"):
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

    for root in (tmp_path / "old", tmp_path / "new"):
        data = root / "tools"
        data.mkdir(parents=True)
        (data / "input").write_bytes(b"original")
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
    work.verify(None, item)
    (tmp_path / "new/tools/input").write_text("later edit")
    with pytest.raises(Exception, match="changed"):
        work.verify(None, item)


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
