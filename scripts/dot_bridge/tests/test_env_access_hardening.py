# SPDX-License-Identifier: 0BSD
"""Direct environment access hardening from the TOOL-57 dogfood review (items 23-34): unique staging,
`mv -T`, no-follow local writes, no-clobber publish, audit on every exception, cleanup after failures,
capped reads, UTF-8-safe cuts, robust sha256 parsing, mode carry-over, and the managed-container check
for worker targets. Fakes only."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest
from test_cloud_env import EnvAsb, computers_backend

from dot_bridge import env_access as ea
from dot_bridge.env_access import PARTIAL_SUFFIX, AuditLog, EnvAccess, Target, managed_environment_id
from dot_bridge.errors import BridgeError, ValidationError


def make(tmp_path, **kw) -> tuple[EnvAccess, EnvAsb]:
    asb = EnvAsb()
    asb.files["env-1"] = {}
    return EnvAccess(tmp_path, asb, Target("worker", "env-1", worker="abc"), **kw), asb


def staging_left(asb) -> list[str]:
    return [p for p in asb.files["env-1"] if ".dot_bridge-partial" in p or p.startswith("/tmp/")]


# --- 23: a directory target is refused, never written into ---


def test_write_to_an_existing_directory_is_refused(tmp_path):
    access, asb = make(tmp_path)
    asb.files["env-1"]["/workspace/results/a.txt"] = b"a"
    with pytest.raises(BridgeError) as exc:
        access.write("/workspace/results", b"new")
    assert exc.value.code == "env_target_is_directory"
    assert asb.files["env-1"] == {"/workspace/results/a.txt": b"a"} and not staging_left(asb)
    assert "mv -T -f" in ea.PUT_FINALIZE_SCRIPT


# --- 24: a worker target must be the managed container ---


class ThreadAsb:
    def __init__(self, *env_ids):
        self.env_ids = env_ids

    def read_thread(self, tid):
        return {"thread": {"environments": {"values": [{"environmentId": e} for e in self.env_ids]}}}


def test_worker_environment_must_not_be_a_listed_computer():
    pc = computers_backend({"kind": "user", "status": "connected", "environment_id": "pc-env"})
    with pytest.raises(BridgeError) as exc:
        managed_environment_id(ThreadAsb("pc-env"), pc, "t")
    assert exc.value.code == "environment_unsupported"
    assert "environment=managed" in str(exc.value)
    assert managed_environment_id(ThreadAsb("pc-env", "ctr-env"), pc, "t") == "ctr-env"
    assert managed_environment_id(ThreadAsb(), pc, "t") is None


def test_worker_environment_check_fails_closed():
    with pytest.raises(BridgeError) as exc:
        managed_environment_id(ThreadAsb("ctr-env"), None, "t")
    assert exc.value.code == "environment_unverified"
    broken = computers_backend()

    def boom(**kw):
        raise BridgeError("listing failed", code="backend_error")

    broken.list_computers = boom
    with pytest.raises(BridgeError) as exc:
        managed_environment_id(ThreadAsb("ctr-env"), broken, "t")
    assert exc.value.code == "environment_unverified"


# --- 25 and 29: unique staging, cleaned up whatever happens ---


def test_uploads_stage_under_unique_names_and_never_the_predictable_partial(tmp_path):
    access, asb = make(tmp_path)
    asb.files["env-1"]["/workspace/f" + PARTIAL_SUFFIX] = b"someone else's file"
    access.write("/workspace/f", b"one")
    access.write("/workspace/f", b"two")
    stages = [argv[4] for argv in asb.execs if argv[:3] == ["bash", "-c", ea.PUT_FINALIZE_SCRIPT]]
    assert len(set(stages)) == 2 and all(s.startswith("/workspace/.dot_bridge-partial.") for s in stages)
    assert asb.files["env-1"]["/workspace/f" + PARTIAL_SUFFIX] == b"someone else's file"
    assert asb.files["env-1"]["/workspace/f"] == b"two"
    assert not [p for p in asb.files["env-1"] if p.startswith("/workspace/.dot_bridge-partial.")]


def test_a_failed_multipart_upload_removes_its_chunks(tmp_path):
    access, asb = make(tmp_path, chunk_bytes=1024)
    real = access.service.write_file
    calls = {"n": 0}

    def flaky(env, path, data, **kw):
        calls["n"] += 1
        if calls["n"] == 3:
            raise BridgeError("WriteFile failed (HTTP 503)", code="asb_rpc_error")
        return real(env, path, data, **kw)

    access.service.write_file = flaky
    with pytest.raises(BridgeError):
        access.write("/workspace/big", b"x" * 5000)
    assert asb.files["env-1"] == {} and AuditLog(tmp_path).tail()[-1]["ok"] is False


def test_an_integrity_failure_removes_the_staging_directory(tmp_path):
    access, asb = make(tmp_path, chunk_bytes=1024)
    asb.corrupt_cat = True
    with pytest.raises(BridgeError) as exc:
        access.write("/workspace/big", b"x" * 3000)
    assert exc.value.code == "env_integrity" and asb.files["env-1"] == {}


def test_upload_mismatch_can_be_retried_over_existing_contents(tmp_path):
    access, asb = make(tmp_path, chunk_bytes=1024)
    target = "/workspace/result"
    asb.files["env-1"][target] = b"previous"
    asb.corrupt_cat = True
    with pytest.raises(BridgeError, match="destination was not replaced") as error:
        access.write(target, b"x" * 3000)
    assert error.value.code == "env_integrity" and asb.files["env-1"][target] == b"previous"
    asb.corrupt_cat = False
    assert access.write(target, b"x" * 3000)["bytes"] == 3000


def test_pull_into_directory_requests_a_filename(tmp_path):
    access, asb = make(tmp_path)
    asb.files["env-1"]["/file"] = b"contents"
    for force in (False, True):
        with pytest.raises(ValidationError, match="file path"):
            access.pull("/file", tmp_path, force=force)
    assert access.pull("/file", tmp_path / "file")["bytes"] == 8


def test_duplicate_inventory_recovery_is_read_only():
    row = {"kind": "user", "environment_id": "pc"}
    for read in (ea._verified_computers, ea._timed_inventory):
        with pytest.raises(BridgeError, match="dot_bridge dot computers") as error:
            read(computers_backend(row, row))
        assert error.value.code == "environment_unverified"
        assert read(computers_backend(row)) == {"pc"}


def test_nonrunning_lease_names_the_actual_status_command(tmp_path, monkeypatch):
    handle = "env-" + "a" * 32
    manager = ea.Environments(tmp_path, None, None)
    monkeypatch.setattr(manager, "record", lambda worker: {"state": "cleanup_pending"})
    with pytest.raises(BridgeError, match=f"dot_bridge env status --worker {handle}") as error:
        manager.target(handle)
    assert error.value.code == "cloud_env_expired"


def test_a_failed_pull_removes_its_remote_parts(tmp_path):
    access, asb = make(tmp_path, chunk_bytes=1024)
    asb.files["env-1"]["/workspace/f"] = b"z" * 3000
    real = access.service.read_file

    def flaky(env, path, **kw):
        if path.endswith("p.000001"):
            raise BridgeError("ReadFile failed (HTTP 503)", code="asb_rpc_error")
        return real(env, path, **kw)

    access.service.read_file = flaky
    with pytest.raises(BridgeError):
        access.pull("/workspace/f", tmp_path / "out.bin")
    assert list(asb.files["env-1"]) == ["/workspace/f"] and not (tmp_path / "out.bin").exists()


# --- 25 and 26: local writes never follow a planted file and never clobber without --force ---


def test_pull_leaves_a_planted_partial_file_alone(tmp_path):
    access, asb = make(tmp_path)
    asb.files["env-1"]["/workspace/f"] = b"remote"
    dest = tmp_path / "dl" / "f.txt"
    dest.parent.mkdir()
    planted = dest.with_name(dest.name + PARTIAL_SUFFIX)
    planted.write_bytes(b"unrelated")
    access.pull("/workspace/f", dest)
    assert dest.read_bytes() == b"remote" and planted.read_bytes() == b"unrelated"
    assert sorted(p.name for p in dest.parent.iterdir()) == sorted([dest.name, planted.name])


def test_pull_never_replaces_a_destination_that_appeared_during_the_download(tmp_path):
    access, asb = make(tmp_path)
    asb.files["env-1"]["/workspace/f"] = b"remote"
    dest = tmp_path / "f.txt"
    real = access.service.read_file

    def racing(env, path, **kw):
        dest.write_bytes(b"written meanwhile")
        return real(env, path, **kw)

    access.service.read_file = racing
    with pytest.raises(ValidationError):
        access.pull("/workspace/f", dest)
    assert dest.read_bytes() == b"written meanwhile"
    assert [p.name for p in tmp_path.iterdir() if PARTIAL_SUFFIX in p.name] == []
    assert access.pull("/workspace/f", dest, force=True)["bytes"] == 6 and dest.read_bytes() == b"remote"


# --- 27: `..` is refused, not normalized ---


@pytest.mark.parametrize("path", ["/workspace/link/../config", "/a/..", "/../etc/passwd"])
def test_dotdot_paths_are_refused(path):
    with pytest.raises(ValidationError):
        ea.remote_path(path)


def test_plain_paths_still_normalize():
    assert ea.remote_path("/workspace//x/./y.txt") == "/workspace/x/y.txt"
    assert ea.remote_path("/workspace/a..b") == "/workspace/a..b"


# --- 28: every exception is audited ---


def test_a_local_failure_after_remote_work_is_still_audited(tmp_path, monkeypatch):
    access, asb = make(tmp_path)
    asb.files["env-1"]["/workspace/f"] = b"remote"

    def denied(dest, data, *, force):
        raise PermissionError("denied")

    monkeypatch.setattr(ea, "_write_local", denied)
    with pytest.raises(PermissionError):
        access.pull("/workspace/f", tmp_path / "x")
    row = AuditLog(tmp_path).tail()[-1]
    assert row["verb"] == "pull" and row["ok"] is False and row["error_code"] == "PermissionError"
    assert "denied" not in (tmp_path / ".dot_bridge" / "env" / "audit.jsonl").read_text(encoding="utf-8")


def test_a_failing_audit_never_hides_the_original_error(tmp_path, monkeypatch):
    access, asb = make(tmp_path)

    def broken(row):
        raise OSError("disk full")

    monkeypatch.setattr(access.audit, "record", broken)
    with pytest.raises(BridgeError) as exc:
        access.read("/workspace/missing")
    assert exc.value.code == "env_command_failed"


# --- 30 and 33: stat through symlinks, robust sha256 parsing ---


def test_stat_follows_symlinks_and_hashes_stdin():
    assert "stat -L -c %s" in ea.STAT_SCRIPT and 'sha256sum < "$f"' in ea.STAT_SCRIPT
    assert "stat -L -c %s" in ea.READ_PROBE_SCRIPT


def test_sha256_output_with_an_escaped_name_still_parses(tmp_path, monkeypatch):
    access, asb = make(tmp_path)
    data = b"payload"
    asb.files["env-1"]["/workspace/odd\\name"] = data
    digest = hashlib.sha256(data).hexdigest()
    real = asb._exec

    def escaped(fs, argv, req):
        if argv[:2] == ["bash", "-c"] and argv[2] == ea.STAT_SCRIPT:
            return {"exit_code": 0, "stdout": f"{len(data)}\n\\{digest}  odd\\\\name\n", "stderr": ""}
        return real(fs, argv, req)

    monkeypatch.setattr(asb, "_exec", escaped)
    assert access.pull("/workspace/odd\\name", tmp_path / "o.bin")["sha256"] == digest


# --- 31 and 32: capped reads, UTF-8-safe cuts ---


def test_read_downloads_at_most_the_cap(tmp_path):
    access, asb = make(tmp_path)
    asb.files["env-1"]["/workspace/big.log"] = b"a" * 100_000
    out = access.read("/workspace/big.log", output_bytes_cap=1000)
    assert out["truncated"] is True and out["bytes"] == 100_000 and len(out["text"]) == 1000
    reads = [r for n, r in asb.unary_calls if n == "ReadFile"]
    assert len(reads) == 1 and reads[0]["path"].endswith("/head") and not staging_left(asb)


def test_a_cut_inside_a_character_keeps_utf8_text(tmp_path):
    access, asb = make(tmp_path)
    asb.files["env-1"]["/workspace/t.txt"] = "h\u00e9llo w\u00f6rld".encode()
    out = access.read("/workspace/t.txt", output_bytes_cap=2)
    assert out["encoding"] == "utf-8" and out["text"] == "h" and out["truncated"] is True
    blob = bytes(range(128, 256))
    asb.files["env-1"]["/workspace/bin"] = blob
    assert access.read("/workspace/bin", output_bytes_cap=10)["encoding"] == "base64"


# --- 34: file modes ---


def test_write_keeps_an_existing_mode_and_push_carries_the_local_mode(tmp_path):
    assert 'chmod --reference="$t"' in ea.PUT_FINALIZE_SCRIPT
    access, asb = make(tmp_path)
    script = tmp_path / "run.sh"
    script.write_bytes(b"#!/bin/sh\necho hi\n")
    os.chmod(script, 0o755)
    access.push(script, "/workspace/run.sh")
    finalize = next(a for a in asb.execs if a[:2] == ["bash", "-c"] and a[2] == ea.PUT_FINALIZE_SCRIPT)
    assert finalize[-1] == ("755" if os.name != "nt" else "")
    access.write("/workspace/notes.txt", b"x")
    finalize = [a for a in asb.execs if a[:2] == ["bash", "-c"] and a[2] == ea.PUT_FINALIZE_SCRIPT][-1]
    assert finalize[-1] == ""


def test_push_and_pull_round_trip_through_the_new_protocol(tmp_path):
    access, asb = make(tmp_path, chunk_bytes=1024)
    src = tmp_path / "src.bin"
    src.write_bytes(bytes(i % 251 for i in range(5000)))
    assert access.push(src, "/workspace/deep/file.bin")["parts"] == 5
    dest = Path(tmp_path / "back.bin")
    assert access.pull("/workspace/deep/file.bin", dest)["parts"] == 5 and dest.read_bytes() == src.read_bytes()
    assert not staging_left(asb)


@pytest.mark.skipif(os.name == "nt", reason="Uses the Linux container's GNU utilities.")
def test_remote_upload_scripts_publish_and_clean_in_one_call(tmp_path):
    import subprocess

    target = tmp_path / "new directory" / "a $file"
    prefix = str(target.parent / ".dot_bridge-partial.")
    stage = Path(
        subprocess.check_output(
            ["bash", "-c", ea.PUT_STAGE_SCRIPT, "_", str(target.parent), prefix + "XXXXXXXXXX"], text=True
        ).rstrip("\n")
    )
    assert stage.stat().st_mode & 0o777 == 0o700
    (stage / "p.000000").write_bytes(b"ab")
    (stage / "p.000001").write_bytes(b"cd")
    target.write_bytes(b"old")
    target.chmod(0o640)
    subprocess.run(
        [
            "bash",
            "-c",
            ea.PUT_FINALIZE_SCRIPT,
            "_",
            str(stage),
            str(target),
            hashlib.sha256(b"abcd").hexdigest(),
            "2",
            "",
        ],
        check=True,
    )
    assert target.read_bytes() == b"abcd" and target.stat().st_mode & 0o777 == 0o640
    assert not stage.exists()


@pytest.mark.parametrize("exit_code,code", [(None, "exit_code_missing"), (2, "env_command_failed")])
def test_failed_file_probe_gives_the_next_check(tmp_path, monkeypatch, exit_code, code):
    access, _ = make(tmp_path)
    monkeypatch.setattr(access.service, "execute", lambda *args, **kwargs: {"exit_code": exit_code})
    with pytest.raises(BridgeError) as failure:
        access.read("/workspace/file")
    assert failure.value.code == code
    assert "readable" in str(failure.value)


def test_preflight_preserves_a_typed_refusal(tmp_path, monkeypatch):
    def refused(*args, **kwargs):
        raise ValidationError("Choose a worker started with environment=managed.")

    monkeypatch.setattr(ea, "resolve_target", refused)
    result = ea.executor_preflight(tmp_path, None, None, worker="task")
    assert result["error_code"] == "validation_error"
    assert "environment=managed" in result["detail"]


@pytest.mark.parametrize("mode", ["draft", "fork"])
def test_unverified_attachment_points_to_status(mode):
    with pytest.raises(BridgeError) as failure:
        ea._check_attachment({"mode": mode, "thread_id": "t"}, computers_backend(), ThreadAsb())
    assert failure.value.code == "environment_unverified"
    assert "original --worker" in str(failure.value)


def test_attachment_change_points_to_the_original_selector(tmp_path):
    attachment = ea._Attachment(tmp_path)
    attachment.check = lambda: False
    for check in (attachment.validate, lambda: attachment.match(set())):
        with pytest.raises(BridgeError, match="original --worker"):
            check()


def test_invalid_row_points_to_both_inventories():
    with pytest.raises(BridgeError) as failure:
        ea._environment_id({"environmentId": None})
    assert "dot_bridge dot computers" in str(failure.value)
    assert "dot_bridge dot-worker list" in str(failure.value)


@pytest.mark.parametrize("landed", [True, False])
@pytest.mark.parametrize("size", [50, 2500])
def test_push_reconciles_broken_write(tmp_path, monkeypatch, landed, size):
    from dot_bridge import upload_slots

    monkeypatch.setattr(upload_slots, "PAUSES", (0,))
    access, asb = make(tmp_path, chunk_bytes=1024)
    source = tmp_path / "data"
    source.write_bytes(b"x" * size)
    calls = []
    real = access.service.write_file

    def flaky(env, path, data, **kw):
        calls.append(path)
        if len(calls) == 1:
            if landed:
                real(env, path, data, **kw)
            raise ConnectionResetError()
        real(env, path, data, **kw)

    access.service.write_file = flaky
    result = access.push(source, "/workspace/f")
    assert len(calls) == result["parts"] + int(not landed)
    assert asb.files["env-1"] == {"/workspace/f": source.read_bytes()}
    assert sum(e[2:3] == [ea.PUT_FINALIZE_SCRIPT] for e in asb.execs) == 1


@pytest.mark.skipif(os.name != "posix", reason="run the guest probe with bash")
@pytest.mark.parametrize("kind", ["directory", "dangling_link", "shell_error"])
def test_recovery_requires_evidence_of_a_missing_file(tmp_path, monkeypatch, kind):
    import subprocess
    from types import SimpleNamespace
    from dot_bridge import upload_slots

    monkeypatch.setattr(upload_slots, "PAUSES", (0,))
    path = tmp_path / "input"
    if kind == "directory":
        path.mkdir()
    elif kind == "dangling_link":
        path.symlink_to(tmp_path / "unrelated")

    def execute(env, argv, **kwargs):
        if kind == "shell_error":
            return {"exit_code": 2, "stdout": ""}
        done = subprocess.run(argv, capture_output=True, text=True, check=False)
        return {"exit_code": done.returncode, "stdout": done.stdout}

    def write(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionResetError()

    attempts = 0
    with pytest.raises(BridgeError, match="verify"):
        ea.upload_file(SimpleNamespace(execute=execute), "env", str(path), b"input", write)
    assert attempts == 1


def test_upload_with_write_still_running_is_never_reissued(tmp_path, monkeypatch):
    from dot_bridge import upload_slots
    from dot_bridge.errors import AsbRpcError

    monkeypatch.setattr(upload_slots, "PAUSES", (0,))
    access, asb = make(tmp_path)
    path = "/workspace/staged"
    writes = []

    def pending(*args, **kwargs):
        writes.append(path)
        failure = AsbRpcError("request has no reply yet", status_code=504)
        failure.still_running = True
        raise failure

    with pytest.raises(AsbRpcError):
        ea.upload_file(access.service, "env-1", path, b"input", pending)
    assert writes == [path]
    assert not asb.execs
