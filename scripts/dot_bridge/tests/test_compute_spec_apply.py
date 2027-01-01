# SPDX-License-Identifier: 0BSD
import sys
import pytest
from types import SimpleNamespace

from dot_bridge.cli import _build_parser


@pytest.mark.parametrize("option", ["--ttl", "--tt"])
def test_explicit_even_when_equal_to_default(tmp_path, option):
    from dot_bridge.compute_spec_apply import prepare

    p = tmp_path / "m.toml"
    p.write_text('version=1\n[machine]\nttl="4h"\nroute="portal"\n')
    args = _build_parser().parse_args(["compute", "up", "box", "--spec", str(p), option, "2h"])
    prepare(SimpleNamespace(home=tmp_path), args)
    assert args.ttl == "2h" and args.route == "portal"
    assert args.machine_spec["overrides"] == {"ttl": "2h"}


@pytest.mark.skipif(sys.platform != "linux", reason="Executes the Linux guest")
def test_keeper_roundtrip(tmp_path, monkeypatch):
    from test_compute_job import Machine
    from dot_bridge import compute_job, compute_spec_job
    from dot_bridge.compute_spec import load

    p = tmp_path / "m.toml"
    p.write_text('version=1\n[[step]]\nname="ok"\nrun="cat diagnostic"\n')

    private = "ghp_" + "q" * 30
    (tmp_path / "diagnostic").write_text("progress line\n" + private + "\n")

    from pathlib import Path

    read_bytes = Path.read_bytes

    def local_guest(path):
        data = read_bytes(path)
        if path.name == "compute_spec_guest.py":
            return data.replace(b'workspace="/workspace"', ("workspace=" + repr(str(tmp_path))).encode())
        return data

    monkeypatch.setattr(Path, "read_bytes", local_guest)
    guest = Machine(tmp_path)
    programs = []

    def start(manager, lease, verb, stdin_bytes, **kw):
        import json
        import subprocess

        programs.append(stdin_bytes)
        reply = subprocess.run(guest.argv(verb, kw), env=guest.env, input=stdin_bytes, capture_output=True, check=True)
        return json.loads(reply.stdout), 0

    def follow(manager, lease, name, receive, job_id):
        replies = guest("follow", name=name, id=job_id, output=True)
        for line in replies:
            if page := line.get("output"):
                for byte in compute_job.page_bytes(page):
                    receive(bytes([byte]), page["dropped"])
        return replies[-1]["job"], 0

    for name, fn in (("ask", start), ("follow", follow)):
        monkeypatch.setattr(compute_job, name, fn)
    result, code = compute_spec_job.run(None, "lease", load(tmp_path, p))
    assert code == 0 and result["parts"][0]["state"] == "done"
    log = guest.text(result["job"])
    assert "progress line" in log
    assert private not in log
    assert len(programs) == 1 and not list(tmp_path.rglob("machine-file-*.py"))
    assert all(programs[0] not in path.read_bytes() for path in tmp_path.rglob("*") if path.is_file())


def test_up_dry_does_not_allocate(tmp_path):
    from dot_bridge.compute_up import command

    p = tmp_path / "m.toml"
    p.write_text('version=1\n[[step]]\nname="a"\nrun="true"\n')
    args = _build_parser().parse_args(["compute", "up", "box", "--dry-run", "--spec", str(p), "--json"])
    report, code = command(SimpleNamespace(home=tmp_path), args)
    assert code == 0 and report["parts"][0]["part"] == "step a"


def test_apply_existing_lease_and_reload_edit(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from dot_bridge import compute_draft, compute_fleet_look, compute_spec_apply, compute_spec_job
    from dot_bridge.compute_spec import differs

    row = {"compute": {"ttl_seconds": 7200, "keep": {"set_at": 10, "until": 7210}}}
    manager = SimpleNamespace(home=tmp_path, record=lambda handle: row)
    monkeypatch.setattr(compute_draft, "side_lock", lambda *args: nullcontext())
    monkeypatch.setattr(compute_fleet_look, "running", lambda *args: ("handle", row))
    monkeypatch.setattr(compute_fleet_look, "change", lambda manager, handle, edit: edit(row["compute"]))
    changes = []

    def job(manager, handle, saved, **kwargs):
        changes.append((saved["spec"]["step"][0]["run"], kwargs["dry"]))
        return {"parts": []}, 0

    monkeypatch.setattr(compute_spec_job, "run", job)
    path = tmp_path / "m.toml"
    path.write_text('version=1\n[machine]\nttl="7200s"\nkeep="2h"\n[[step]]\nname="test"\nrun="true"')
    parser = _build_parser()

    def apply(*opts):
        args = parser.parse_args(["compute", "apply", "box", "--json", *opts])
        assert compute_spec_apply.apply(manager, args)[1] == 0

    apply("--spec", str(path), "--dry-run")
    assert "machine_spec" not in row["compute"]
    apply("--spec", str(path))
    before = row["compute"]["machine_spec"]
    path.write_text(path.read_text().replace('run="true"', 'run="pwd"'))
    assert differs(before)
    from dot_bridge.errors import ValidationError

    with pytest.raises(ValidationError, match="--spec"):
        apply("--only", "step")
    assert changes == [("true", True), ("true", False)]
    apply("--spec", str(path), "--only", "step")
    assert changes == [("true", True), ("true", False), ("pwd", False)]
    path.unlink()
    apply()
    assert changes[-1] == ("pwd", False)
    assert row["compute"]["machine_spec_created"]["sha256"] == before["sha256"]


def test_resume_uses_recorded_inputs(tmp_path, monkeypatch):
    from dot_bridge import compute_admission, compute_spec_apply, compute_up

    saved = {"source": str(tmp_path / "absent.toml"), "spec": {"version": 1}, "files": []}
    from contextlib import contextmanager
    from dot_bridge import compute_draft

    member = {"machine_spec": {"spec": {"version": 1}, "files": ["old"]}}
    manager = SimpleNamespace(record=lambda h: {"compute": member})

    @contextmanager
    def locked(m, handle, family):
        assert family == "machine-spec"
        member["machine_spec"] = saved
        yield

    monkeypatch.setattr(compute_draft, "side_lock", locked)
    args = _build_parser().parse_args(["compute", "up", "--resume", "box", "--json"])
    args.progress = lambda msg: None
    monkeypatch.setattr(compute_admission, "launch", lambda *a: ({"state": "ready", "handle": "box"}, 0))
    received = []

    def run(m, handle, spec, **kw):
        received.append((handle, spec))
        return {"parts": []}, 0

    monkeypatch.setattr(compute_spec_apply, "converge", run)
    report, code = compute_up.start(manager, args, None)
    assert code == 0 and received == [("box", saved)] and "machine_spec" in report


@pytest.mark.parametrize("where", ["source", "override"])
def test_sensitive_input_never_recorded(tmp_path, where):
    from dot_bridge.compute_spec_apply import prepare
    from dot_bridge.errors import ValidationError

    value = "ghp_" + "Z" * 30
    path = tmp_path / (value + ".toml" if where == "source" else "m.toml")
    path.write_text("version=1\n")
    flags = ["--output", value] if where == "override" else []
    args = _build_parser().parse_args(["compute", "up", "box", "--spec", str(path), *flags])
    with pytest.raises(ValidationError) as error:
        prepare(SimpleNamespace(home=tmp_path), args)
    assert value not in str(error.value)
    assert not hasattr(args, "machine_spec")


def test_restore_recorded_file_after_source_loss(tmp_path, monkeypatch):
    import tomllib
    from dot_bridge import compute_session, compute_spec

    p = tmp_path / "machine.toml"
    p.write_text('version=1\n[[step]]\nname="hello"\nrun="echo hello"')
    saved = compute_spec.load(tmp_path, p)
    p.unlink()
    monkeypatch.setattr(compute_session, "resolve_handle", lambda *a: "lost")
    manager = SimpleNamespace(record=lambda handle: {"compute": {"machine_spec": saved}})
    args = _build_parser().parse_args(["compute", "spec", "show", "lost", "--file"])
    text, code = compute_spec.command(manager, args)
    assert code == 0 and tomllib.loads(text) == saved["spec"]


@pytest.mark.skipif(sys.platform != "linux", reason="Runs the guest keeper")
def test_interrupted_machine_input_never_starts(tmp_path):
    import hashlib, json, subprocess
    from test_compute_job import Machine

    machine = Machine(tmp_path)
    data = b"print('whole program')"
    spec = dict(name="machine-file-test", argv=["python3", "-IB", "-"], input_sha256=hashlib.sha256(data).hexdigest())
    reply = subprocess.run(
        machine.argv("start", spec), input=data[:3], env=machine.env, capture_output=True, check=True
    )
    assert json.loads(reply.stdout)["code"] == "not_started"
    assert not machine.folder("machine-file-test").exists()


def test_recovered_toml_supplies_missing_included_bytes(tmp_path, monkeypatch):
    from dot_bridge import compute_spec, compute_session

    original = tmp_path / "original.toml"
    original.write_text('version=1\n[[file]]\nfrom="included"\nto="work.bin"\n')
    included = tmp_path / "included"
    included.write_bytes(b"work\x00bytes")
    saved = compute_spec.load(tmp_path, original)
    original.unlink()
    included.unlink()
    monkeypatch.setattr(compute_session, "resolve_handle", lambda *args: "gone")
    manager = SimpleNamespace(record=lambda handle: {"compute": {"machine_spec": saved}})
    args = _build_parser().parse_args(["compute", "spec", "show", "old", "--file"])
    recovered = tmp_path / "recovered.toml"
    recovered.write_text(compute_spec.command(manager, args)[0])
    restored = compute_spec.load(tmp_path, recovered)
    assert restored["files"] == saved["files"] and not compute_spec.differs(restored)
