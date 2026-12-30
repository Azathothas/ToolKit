# SPDX-License-Identifier: 0BSD
import json
from time import time

import pytest

from dot_bridge import codex_limits


@pytest.mark.parametrize("bad", [None, [], {"until": "later"}, {"at": 1, "until": 10**100}, {"until": 10**10}])
def test_damaged_account_does_not_break_other_refusals(tmp_path, monkeypatch, bad):
    path = tmp_path / "codex_limit.json"
    monkeypatch.setattr(codex_limits, "_path", lambda: path)
    monkeypatch.setattr(codex_limits, "scope", lambda home: home)
    now = time()
    valid = {"at": now, "until": now + 300, "named": True}
    path.write_text(json.dumps({"damaged": bad, "existing": valid}))

    assert codex_limits.member_evidence("damaged")["state"] == "unknown"
    codex_limits.remember("new")
    assert codex_limits.member_evidence("existing")["state"] == "refused"
    assert codex_limits.member_evidence("new")["state"] == "refused"


def test_open_store_does_not_look_empty(tmp_path, monkeypatch):
    from dot_bridge import recovery
    from dot_bridge.errors import BridgeError

    path = tmp_path / "codex_limit.json"
    monkeypatch.setattr(codex_limits, "_path", lambda: path)
    monkeypatch.setattr(codex_limits, "scope", lambda home: "a" * 64)
    codex_limits.remember(tmp_path)
    ref = codex_limits.refusals()[0]["ref"]
    original = codex_limits.read_shared

    def read(file):
        if file == path:
            raise PermissionError("private detail")
        return original(file)

    with monkeypatch.context() as patch:
        patch.setattr(codex_limits, "read_shared", read)
        with pytest.raises(BridgeError) as caught:
            codex_limits.admit(tmp_path)
        assert caught.value.before_dispatch and caught.value.code == "server_busy"
        status = recovery.status(tmp_path)
        assert status["status"] == "blocked" and status["codex_limits_error"]
        assert "private detail" not in str(status)
        result = codex_limits.clear(ref, True)
        assert result["status"] == "blocked" and result["next_command"]
    assert codex_limits.refusals()[0]["ref"] == ref


def test_clear_reports_an_unreadable_store_even_before_locking(tmp_path, monkeypatch):
    path = tmp_path / "codex_limit.json"
    path.mkdir()
    monkeypatch.setattr(codex_limits, "_path", lambda: path)

    result = codex_limits.clear("codex-" + "0" * 32, True)
    assert result["status"] == "blocked"
    assert result["next_command"] == "dot_bridge recovery status"
    assert path.is_dir()


def test_recovery_keeps_refusals_and_reports_an_unreadable_usage_schedule(tmp_path, monkeypatch):
    from dot_bridge import recovery

    path = tmp_path / "codex_limit.json"
    monkeypatch.setattr(codex_limits, "_path", lambda: path)
    monkeypatch.setattr(codex_limits, "scope", lambda home: home)
    for key in ("a", "b"):
        codex_limits.remember(key * 64)
    read = codex_limits.read_shared
    checks = []

    def unavailable(file):
        if file == path.with_name("codex_checks.json"):
            checks.append(1)
            raise PermissionError("private diagnostic")
        return read(file)

    monkeypatch.setattr(codex_limits, "read_shared", unavailable)
    status = recovery.status(tmp_path)
    assert len(status["codex_limits"]) == 2
    assert status["status"] == "blocked" and "codex_checks.json" in status["codex_limits_error"]
    assert status["next_command"] == "dot_bridge recovery status"
    assert "private diagnostic" not in str(status)
    assert checks == [1]


def test_admission_uses_the_verified_refusal_under_the_lock(tmp_path, monkeypatch):
    path = tmp_path / "codex_limit.json"
    monkeypatch.setattr(codex_limits, "_path", lambda: path)
    monkeypatch.setattr(codex_limits, "scope", lambda _: "a" * 64)
    codex_limits.remember(tmp_path)
    read = codex_limits.read_shared
    primary_reads = []

    def read_twice(file):
        if file == path:
            primary_reads.append(1)
            if len(primary_reads) > 2:
                raise PermissionError("temporary sharing failure")
        return read(file)

    monkeypatch.setattr(codex_limits, "read_shared", read_twice)
    with pytest.raises(codex_limits.RecordedLimit):
        codex_limits.admit(tmp_path)
    assert len(primary_reads) == 2


def test_a_failed_refusal_replacement_is_blocked_while_the_reference_is_current(tmp_path, monkeypatch):
    path = tmp_path / "codex_limit.json"
    monkeypatch.setattr(codex_limits, "_path", lambda: path)
    monkeypatch.setattr(codex_limits, "scope", lambda _: "a" * 64)
    codex_limits.remember(tmp_path)
    ref = codex_limits.refusals()[0]["ref"]

    def cannot_replace(*args, **kwargs):
        raise FileNotFoundError()

    monkeypatch.setattr(codex_limits, "atomic_write_text", cannot_replace)
    result = codex_limits.clear(ref, True)
    assert result["status"] == "blocked" and result["next_command"] == "dot_bridge recovery status"
    assert codex_limits.refusals()[0]["ref"] == ref


def test_a_failed_schedule_write_preserves_the_confirmed_refusal_deadline(tmp_path, monkeypatch):
    path = tmp_path / "codex_limit.json"
    monkeypatch.setattr(codex_limits, "_path", lambda: path)
    monkeypatch.setattr(codex_limits, "scope", lambda _: "a" * 64)
    write = codex_limits.atomic_write_text

    def cannot_save_checks(file, *args, **kwargs):
        if file == path.with_name("codex_checks.json"):
            raise PermissionError()
        return write(file, *args, **kwargs)

    monkeypatch.setattr(codex_limits, "atomic_write_text", cannot_save_checks)
    deadline = codex_limits.remember(tmp_path)
    evidence = codex_limits.member_evidence(tmp_path)
    assert evidence["state"] == "refused" and deadline == evidence["retry_after"]
