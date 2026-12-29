# SPDX-License-Identifier: 0BSD
import os
import subprocess
import sys
import time
from pathlib import Path

from dot_bridge import compute_fitness, events
from dot_bridge.env_access import Environments
from dot_bridge.compute_draft import SCHEMA

HANDLE = "env-" + "8" * 32


def manager(home):
    return Environments(home, None, None)


def create(home):
    m = manager(home)
    m.path.parent.mkdir(parents=True, exist_ok=True)
    m._store(
        HANDLE,
        {
            "state": "running",
            "mode": "draft",
            "compute": {"schema": SCHEMA, "class": "dot_draft", "generation": HANDLE, "alias": "sample"},
        },
    )


def set_fitness(m, unfit):
    row = m.record(HANDLE)
    row["compute"]["speed"] = dict(boot="b", at=time.time(), seconds=4, ratio=3 if unfit else 1)
    m._store(HANDLE, row)


def child(home, point):
    result = subprocess.run(
        [sys.executable, __file__, str(home), point], env={**os.environ, "HOME": str(home)}, timeout=10
    )
    assert result.returncode == 17


def visit(home):
    m = manager(home)
    compute_fitness.assess(m, m.records())
    events._flush(5)


def kinds(home):
    return [r["kind"] for r in events.read(home, None, fitness=True)]


def test_next_visit_recovers_the_commit_then_publishes_fit_once(tmp_path):
    create(tmp_path)
    child(tmp_path, "after_commit")
    visit(tmp_path)
    assert kinds(tmp_path) == ["machine.unfit"]
    child(tmp_path, "after_fit_commit")
    visit(tmp_path)
    visit(tmp_path)
    assert kinds(tmp_path) == ["machine.unfit", "machine.fit"]
    assert not events.read(tmp_path, None)


def test_aborted_state_write_never_emits_a_fitness_transition(tmp_path):
    create(tmp_path)
    child(tmp_path, "before_commit")
    visit(tmp_path)
    assert not kinds(tmp_path)


def test_replay_after_the_journal_append_is_idempotent(tmp_path):
    create(tmp_path)
    child(tmp_path, "after_append")
    visit(tmp_path)
    set_fitness(manager(tmp_path), False)
    visit(tmp_path)
    assert kinds(tmp_path) == ["machine.unfit", "machine.fit"]


if __name__ == "__main__":
    m = manager(Path(sys.argv[1]))
    point = sys.argv[2]
    save = m._save

    def fail(data):
        if point != "before_commit":
            save(data)
        os._exit(17)

    if point == "after_append":
        append = events._append

        def stop(*args, **kwargs):
            append(*args, **kwargs)
            os._exit(17)

        events._append = stop
    else:
        m._save = fail
    set_fitness(m, point != "after_fit_commit")
    events._flush(5)


def test_queued_transitions_survive_lease_removal_and_concurrent_replay(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from dot_bridge import fitness_delivery

    create(tmp_path)
    m = manager(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(fitness_delivery, "notify", lambda home: None)
        for value in (True, False, True, False):
            set_fitness(m, value)
        m._store(HANDLE, None)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda _: fitness_delivery.deliver(tmp_path), range(8)))
    assert kinds(tmp_path) == ["machine.unfit", "machine.fit"] * 2
    assert not list(fitness_delivery.directory(tmp_path).glob("*.ready"))


def test_an_intent_of_a_damaged_lease_does_not_stop_the_other_leases(tmp_path):
    import json
    from dot_bridge import fitness_delivery

    create(tmp_path)
    m = manager(tmp_path)
    other = "env-" + "9" * 32
    for damaged in ([], None, 42, {"compute": []}, {"compute": {"event_state": "x"}}):
        rows = json.loads(m.path.read_text())
        rows[other] = damaged
        m.path.write_text(json.dumps(rows))
        fitness_delivery.prepare(tmp_path, other, {}, ("machine.unfit", "other", {"handle": other}), time.time())
        m._store(HANDLE, dict(m._read_lease_map()[HANDLE], last_phase="checked"))
        assert json.loads(m.path.read_text())[other] == damaged
        assert not (fitness_delivery.directory(tmp_path) / "prepare.json").exists()
    assert not kinds(tmp_path)


def test_damaged_items_stop_neither_a_lease_write_nor_later_transitions(tmp_path):
    from dot_bridge import fitness_delivery

    create(tmp_path)
    folder = fitness_delivery.directory(tmp_path)
    folder.mkdir(parents=True, exist_ok=True)
    m = manager(tmp_path)
    for text in ("", "\0" * 40, "[]", "{}", '{"id": "x"}'):
        (folder / "prepare.json").write_text(text)
        (folder / "00000000000000000001-x.ready").write_text(text)
        set_fitness(m, True)
        set_fitness(m, False)
        events._flush(5)
        assert not list(folder.glob("*.ready")) and not (folder / "prepare.json").exists()
    assert kinds(tmp_path) == ["machine.unfit", "machine.fit"] * 5


def test_single_lease_operations_preserve_unrelated_records(tmp_path):
    import json
    import pytest
    from dot_bridge.errors import BridgeError

    create(tmp_path)
    m = manager(tmp_path)
    other = "env-" + "9" * 32
    for damaged in ([], None, 7, {"mode": "draft", "compute": {"schema": "future", "extra": [1]}}):
        rows = json.loads(m.path.read_text())
        rows[other] = damaged
        m.path.write_text(json.dumps(rows))
        assert m._ask_stop(HANDLE, "unrelated owner") is False
        assert HANDLE in m.records(errors={})
        m._store(HANDLE, m.record(HANDLE))
        assert json.loads(m.path.read_text())[other] == damaged
    partial = '{"unfinished":'
    m.path.write_text(partial)
    for operation in (lambda: m.record(HANDLE), lambda: m.records(errors={}), lambda: m._store(HANDLE, None)):
        with pytest.raises(BridgeError) as caught:
            operation()
        assert caught.value.code == "invalid_registry"
        assert m.path.read_text() == partial


def test_fitness_skips_a_newer_receipt(tmp_path):
    import json

    create(tmp_path)
    m = manager(tmp_path)
    other = "env-" + "9" * 32
    future = dict(state="running", mode="draft", compute=dict(schema="future", machine=[1]))
    rows = {**m._read_lease_map(), other: future}
    m.path.write_text(json.dumps(rows))
    assert compute_fitness.assess(m, m.records(errors={})) == {HANDLE: None}
    assert m._read_lease_map()[other] == future
