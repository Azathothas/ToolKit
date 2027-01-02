import json
from conftest import write_auth_json
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_lease_locks import live  # noqa: F401
from test_compute_top import facts
from dot_bridge import cli, slot_holders


def test_notes_survive_rename_and_end(live, monkeypatch, capsys):  # noqa: F811
    m = live.m
    write_auth_json(m.home)
    facts(m)
    monkeypatch.setattr(slot_holders, "_profiles", lambda: {m.home: "work"})

    def run(*words):
        code = cli.main(["--codex-home", str(m.home), "compute", *words, "--json"])
        return code, json.loads(capsys.readouterr().out)

    assert run("note", "dev", "nightly builds", "--rules", "serial only")[0] == 0
    row = m.record(HANDLE)
    row["compute"]["alias"] = "runner"
    m._store(HANDLE, row)
    assert run("find", "dev", "serial", "builds")[0] == 0
    m._store(HANDLE, None)
    code, data = run("history", "dev", "--since", "30d")
    assert code == 0 and HANDLE not in json.dumps(data)
    (record,) = data["machines"]
    assert record["names"][-2:] == ["dev", "runner"] and record["ended"] and record["reason"] == "unknown"
    assert run("find", "dev", "missing")[0] == 1
    assert run("history", "--show-ids")[1]["machines"][0]["handle"] == HANDLE


def test_full_history_folder_cannot_block_release(live, monkeypatch):  # noqa: F811
    from dot_bridge import compute_history

    m = live.m
    facts(m)

    def full(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(compute_history, "atomic_write_bytes", full)
    m._store(HANDLE, None)
    assert m.record(HANDLE) is None


def test_bounded_private_ledger_backfills_existing_rows(live, monkeypatch):  # noqa: F811
    import os
    from dot_bridge import compute_history

    m = live.m
    row = facts(m)
    monkeypatch.setattr(compute_history, "LIMIT", 3)
    with m.lock:
        for n in range(6):
            compute_history.capture(m.home, f"env-{n:032x}", row, profile="first")
    paths = list(compute_history.folder(m.home).glob("*.json"))
    assert len(paths) == 3
    if os.name == "posix":
        assert all(p.stat().st_mode & 0o077 == 0 for p in [paths[0].parent, *paths])


def test_end_evidence_prefers_known_replacement_and_records_timer_gap():
    from dot_bridge import compute_history
    import time

    now = time.time()
    member = dict(service_ended=True, grant=now - 100, keep={"until": now + 3600}, timer={"last_tick": now - 7200})
    row = {"compute": member}
    assert "no recorded timer visit" in compute_history.end_reason(row, {})
    member["timer"]["last_tick"] = now - 110
    assert compute_history.end_reason(row, {}) == "service ended the lease"
    member["replacement_old"] = {"new": "next"}
    assert compute_history.end_reason(row, {"next": {"compute": {"alias": "successor"}}}) == "replaced by successor"


def test_note_follows_replacement():
    from test_replace_handover import records, receipt
    from dot_bridge.compute_replace_end import transfer

    rows, item = records(), receipt()
    rows["old"]["compute"]["notes"] = {"purpose": "build", "rules": "serial", "guide": "start here"}
    assert transfer(rows, item)
    assert rows["new"]["compute"]["notes"] == rows["old"]["compute"]["notes"]


def test_registered_machine_notes_and_private_output(tmp_path, monkeypatch, capsys):
    from dot_bridge import machines

    monkeypatch.setattr(slot_holders, "_profiles", lambda: {tmp_path: "work"})
    mark = machines.owner_mark(tmp_path)
    machines._change(
        tmp_path, lambda rows, _: rows.update(builder={"owner": mark, "host": "198.51.100.14", "dir": str(tmp_path)})
    )

    def run(*words):
        assert cli.main(["--codex-home", str(tmp_path), "compute", *words, "--json"]) == 0
        return json.loads(capsys.readouterr().out)

    run("note", "builder", "--machine", "--rules", "serial nightly", "--guide", f"files in {tmp_path}/output")
    data = run("find", "serial", "builder")
    (row,) = data["machines"]
    assert row["kind"] == "machine" and row["rules"] == "serial nightly"
    assert str(tmp_path) not in json.dumps(data) and "198.51.100.14" not in json.dumps(data)


def test_first_rename_preserves_name_of_preexisting_lease(live):  # noqa: F811
    from dot_bridge import compute_history

    m = live.m
    row = facts(m)
    for path in compute_history.folder(m.home).glob("*.json"):
        path.unlink()
    row["compute"]["alias"] = "second"
    m._store(HANDLE, row)
    (path,) = compute_history.folder(m.home).glob("*.json")
    assert json.loads(path.read_bytes())["names"] == ["dev", "second"]


def test_archive_failure_cannot_leave_an_ended_machine_listed_as_active(live, monkeypatch, capsys):  # noqa: F811
    from dot_bridge import compute_history

    m = live.m
    facts(m)
    monkeypatch.setattr(slot_holders, "_profiles", lambda: {m.home: "work"})

    def full(*args, **kwargs):
        raise OSError("disk full")

    with monkeypatch.context() as failure:
        failure.setattr(compute_history, "atomic_write_bytes", full)
        m._store(HANDLE, None)
    assert cli.main(["--codex-home", str(m.home), "compute", "find", "dev", "--json"]) == 0
    (row,) = json.loads(capsys.readouterr().out)["machines"]
    assert row["active"] is False and row["ended"] is None and row["reason"] == "unknown"


def test_plain_expiry_with_no_recent_visit_is_unknown():
    import time
    from dot_bridge.compute_history import end_reason

    now = time.time()
    row = {"compute": {"service_ended": True, "grant": now - 100, "timer": {"last_tick": now - 7200}}}
    assert end_reason(row, {}) == "unknown"


def test_disk_observation_does_not_rewrite_archive(live, monkeypatch):  # noqa: F811
    from unittest.mock import Mock
    from dot_bridge import compute_history

    m = live.m
    facts(m)
    write = Mock(wraps=compute_history.atomic_write_bytes)
    monkeypatch.setattr(compute_history, "atomic_write_bytes", write)
    row = m.record(HANDLE)
    row["compute"]["machine"]["disk_free_bytes"] -= 1
    m._store(HANDLE, row)
    write.assert_not_called()


def test_history_skips_damage_and_releases_map(live, monkeypatch, capsys):  # noqa: F811
    from dot_bridge import compute_history
    from dot_bridge.env_access import Environments

    m = live.m
    facts(m)
    monkeypatch.setattr(slot_holders, "_profiles", lambda: {m.home: "work"})
    bad = compute_history.folder(m.home) / "broken.json"
    bad.write_text("{")
    read = compute_history.read_shared_bytes

    def unlocked(path):
        with Environments(m.home, None, None).lock.acquire(timeout=0):
            return read(path)

    monkeypatch.setattr(compute_history, "read_shared_bytes", unlocked)
    assert cli.main(["--codex-home", str(m.home), "compute", "history", "--json"]) == 0
    out = capsys.readouterr()
    assert "broken.json" in out.err
    assert json.loads(out.out)["machines"][0]["names"] == ["dev"]


def test_startup_skips_history_io(live, monkeypatch):  # noqa: F811
    from unittest.mock import Mock
    from dot_bridge import compute_history, compute_maintenance

    scan = Mock()
    monkeypatch.setattr(compute_history, "capture", scan)
    compute_maintenance.prepare_handover(live.m)
    scan.assert_not_called()


def test_archive_redacts_private_notes_at_rest(live):  # noqa: F811
    from dot_bridge import compute_history

    m = live.m
    row = facts(m)
    row["compute"]["notes"] = {"guide": f"token=exampleSensitive123 {m.home}/private"}
    m._store(HANDLE, row)
    (file,) = compute_history.folder(m.home).glob("*.json")
    archived = file.read_text()
    assert "exampleSensitive123" not in archived and str(m.home) not in archived
    assert m.record(HANDLE)["compute"]["notes"] == row["compute"]["notes"]


def test_failed_release_does_not_archive_a_retirement(live, monkeypatch):  # noqa: F811
    import pytest
    from dot_bridge import compute_history

    m = live.m
    facts(m)
    (file,) = compute_history.folder(m.home).glob("*.json")

    def full(*a):
        raise OSError("full")

    monkeypatch.setattr(m, "_save", full)
    with pytest.raises(OSError):
        m._store(HANDLE, None)
    assert m.record(HANDLE) and json.loads(file.read_bytes())["ended"] is None


def test_history_keeps_each_alias_once(live):  # noqa: F811
    from dot_bridge import compute_history

    m = live.m
    row = facts(m)
    for alias in ("second", "dev", "second"):
        row["compute"]["alias"] = alias
        m._store(HANDLE, row)
    (file,) = compute_history.folder(m.home).glob("*.json")
    assert json.loads(file.read_bytes())["names"] == ["dev", "second"]


def test_history_skips_nonregular_archives(live, monkeypatch, capsys):  # noqa: F811
    from dot_bridge import compute_history

    m = live.m
    facts(m)
    bad = compute_history.folder(m.home) / "irregular.json"
    bad.mkdir()
    read = compute_history.read_shared_bytes

    def regular_only(path):
        assert path != bad, "opening a pipe here would block"
        return read(path)

    monkeypatch.setattr(compute_history, "read_shared_bytes", regular_only)
    rows = compute_history.history_rows(m.home, "work", m.records())
    assert rows and "irregular.json" in capsys.readouterr().err


def test_optional_history_never_opens_a_nonregular_entry_during_release(live, monkeypatch):  # noqa: F811
    from dot_bridge import compute_history

    m = live.m
    facts(m)
    (bad,) = compute_history.folder(m.home).glob("*.json")
    bad.unlink()
    bad.mkdir()
    monkeypatch.setattr(
        compute_history,
        "read_shared_bytes",
        lambda path: (_ for _ in ()).throw(AssertionError("would block on a pipe")),
    )
    m._store(HANDLE, None)
    assert m.record(HANDLE) is None


def test_a_malformed_ended_timestamp_does_not_stop_history(live, monkeypatch, capsys):  # noqa: F811
    from dot_bridge import compute_history

    m = live.m
    facts(m)
    monkeypatch.setattr(slot_holders, "_profiles", lambda: {m.home: "work"})
    directory = compute_history.folder(m.home)
    (directory / "broken.json").write_text(
        json.dumps(dict(handle="old", names=["old"], ended="2020-01-01T00:00:00Z", started=100))
    )
    assert cli.main(["--codex-home", str(m.home), "compute", "history", "--since", "1d", "--json"]) == 0
    result = capsys.readouterr()
    assert "broken.json" in result.err and len(json.loads(result.out)["machines"]) == 1


def test_note_rechecks_the_alias_after_waiting_for_its_lease(live, monkeypatch):  # noqa: F811
    from dot_bridge import compute_history, compute_draft
    from dot_bridge.errors import BridgeError
    from types import SimpleNamespace
    import pytest

    m = live.m
    facts(m)
    state = compute_draft.state

    def renamed(manager, worker, *a, **kw):
        record = m.record(worker)
        record["compute"]["alias"] = "other"
        m._store(worker, record)
        return state(manager, worker, *a, **kw)

    monkeypatch.setattr(compute_draft, "state", renamed)
    args = SimpleNamespace(machine=False, name="dev", text="new purpose", purpose=None, guide=None, rules=None)
    with pytest.raises(BridgeError):
        compute_history.note(m.home, args)
    assert "notes" not in m.record(HANDLE)["compute"]


def test_retention_preserves_unrelated_json(live, monkeypatch):  # noqa: F811
    from dot_bridge import compute_history
    import os

    m = live.m
    row = facts(m)
    folder = compute_history.folder(m.home)
    for name in ("notes.json", "0" * 32 + ".json"):
        personal = folder / name
        personal.write_text('{"purpose":"keep"}')
        os.utime(personal, (1, 1))
    monkeypatch.setattr(compute_history, "LIMIT", 1)
    compute_history.capture(m.home, "second", row)
    assert (folder / "notes.json").read_text() == '{"purpose":"keep"}'
    assert (folder / ("0" * 32 + ".json")).read_text() == '{"purpose":"keep"}'


def test_linked_history_directory_does_not_receive_lease_data(live, tmp_path):  # noqa: F811
    from dot_bridge import compute_history
    import pytest

    m = live.m
    row = facts(m)
    directory = compute_history.folder(m.home)
    real = tmp_path / "saved-ledger"
    directory.rename(real)
    other = tmp_path / "separate"
    other.mkdir()
    try:
        directory.symlink_to(other, target_is_directory=True)
    except OSError as exc:
        pytest.skip(str(exc))
    compute_history.capture(m.home, HANDLE, row)
    assert not list(other.iterdir())


def test_unrepresentable_size_does_not_break_optional_history(live):  # noqa: F811
    from dot_bridge import compute_history

    m = live.m
    row = facts(m)
    row["compute"]["machine"]["disk_bytes"] = 10**400
    compute_history.capture(m.home, HANDLE, row, ended=True)
    assert m.record(HANDLE)


def test_timer_seeds_existing_history_after_first_pass(live, monkeypatch):  # noqa: F811
    import threading
    from dot_bridge import compute_history, compute_maintenance as timer
    from test_lease_repair import run_timer

    m = live.m
    facts(m)
    (file,) = compute_history.folder(m.home).glob("*.json")
    file.unlink()
    visited = threading.Event()
    archived = threading.Event()
    write = compute_history.atomic_write_bytes

    def save(*a, **kw):
        assert visited.is_set()
        write(*a, **kw)
        archived.set()

    monkeypatch.setattr(timer.Visits, "look", lambda _: visited.set() or True)
    monkeypatch.setattr(timer.Home, "gone", lambda _: visited.is_set())
    monkeypatch.setattr(timer, "PASS_S", 0)
    monkeypatch.setattr(compute_history, "atomic_write_bytes", save)
    thread = run_timer(monkeypatch, m)
    thread.join(5)
    assert not thread.is_alive()
    assert archived.wait(2) and json.loads(file.read_bytes())["names"] == ["dev"]


def test_bad_old_lease_cannot_abort_history_seeding(live):  # noqa: F811
    from dot_bridge import compute_history

    m = live.m
    row = facts(m)
    (archive,) = compute_history.folder(m.home).glob("*.json")
    archive.unlink()
    compute_history.seed_existing(m, {"bad": {"compute": "damaged"}, HANDLE: row}, m.path.stat())
    assert archive.is_file()


def test_capture_preserves_a_different_record_at_the_target_name(live):  # noqa: F811
    from dot_bridge import compute_history

    manager = live.m
    row = facts(manager)
    (archive,) = compute_history.folder(manager.home).glob("*.json")
    original = b'{"purpose":"personal record"}'
    archive.write_bytes(original)
    compute_history.capture(manager.home, HANDLE, row, ended=True)
    assert archive.read_bytes() == original
