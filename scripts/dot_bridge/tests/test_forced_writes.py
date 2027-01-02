# SPDX-License-Identifier: 0BSD
"""A forced disk write costs seconds on a loaded disk. An answer forces what says "sent" or "owned", and nothing twice."""

import errno
import json
import os
import sys
import time
from collections import Counter
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dot_bridge import fileio, model_health, replay, worker_plane
from dot_bridge.errors import BridgeError
from test_fix20_g2b import call
from test_fix_f import finish_batch, server, tool
from test_limit_wait import CAP, PATH, clock, completed, follow_up, h, person  # noqa: F401
from test_qa_blind_fixes import make_bundle
from test_round3_core import dispatcher  # noqa: F401
from test_round12_integrity import respond
from test_worker_plane import FakeAsb, FakeBackend, make_pool, notif


def record_forced(monkeypatch, rows):
    real = os.fsync

    def fsync(fd):
        frame = sys._getframe(1)
        if frame.f_code.co_name == "_force_folder":
            frame = None  # The folder of a renamed file, not its content.
        while frame and frame.f_code.co_name != "atomic_write_bytes":
            frame = frame.f_back
        path = frame and frame.f_locals["path"]
        real(fd)
        rows.append((path and (path.parent.name if path.parent.name in ("bindings", "replay") else path.name), frame))
        if frame:
            rows[-1] = (rows[-1][0], frame.f_locals["data"])

    monkeypatch.setattr(os, "fsync", fsync)


def follow(reply):
    more = dict(type="message", role="user", content=[dict(type="input_text", text="more")])
    return CAP["body"] | {"input": [*CAP["body"]["input"], *reply["output"], more]}


def test_an_answer_forces_each_record_once_for_each_step(h, clock, monkeypatch):  # noqa: F811
    reply = completed(h.post(PATH, CAP["body"], person(1)))
    forced, sent = [], []
    record_forced(monkeypatch, forced)
    submit = h.asb.add_user_message

    def add(*args, **kwargs):
        sent.append(list(forced))
        return submit(*args, **kwargs)

    monkeypatch.setattr(h.asb, "add_user_message", add)
    who = person(1) | {"x-codex-turn-id": "second", "turn-id": "second"}
    assert completed(h.post(PATH, follow(reply), who))["output_text"]
    names = Counter(name for name, _ in forced)
    # Not forced: the copy of the registry, the marker of the access log and a repeated "this model works".
    assert "registry.json.bak" not in names and "worker-model-health.json" not in names
    assert names[None] == (0 if os.name == "nt" else 1)  # The folder, for the rename that says "sent".
    # Before the submission, after it, and with the finished answer.
    assert names["bindings"] == 3 and names["replay"] == 5
    # What says "sent" and "owned" is on the disk before the submission.
    (before,) = sent
    receipts = [json.loads(data) for name, data in before if name == "replay"]
    assert [r["phase"] for r in receipts] == ["prepared", "dispatching"] and receipts[-1]["client_message_id"]
    assert "bindings" in dict(before) and "registry.json" in dict(before)


def record_renames(monkeypatch, steps):
    """Each rename, each force of a folder, and on Windows each move that waits for the disk."""
    replace, force = os.replace, os.fsync

    def renamed(src, dst, **options):
        replace(src, dst, **options)
        steps.append(("renamed", Path(dst)))

    def forced(fd):
        force(fd)
        found = os.fstat(fd)
        steps.append(("forced", (found.st_dev, found.st_ino)))

    monkeypatch.setattr(os, "replace", renamed)
    monkeypatch.setattr(os, "fsync", forced)
    if os.name == "nt":
        through = fileio._move_through

        def moved(src, dst):
            through(src, dst)
            steps.append(("renamed", Path(dst)))
            steps.append(("through", Path(dst)))

        monkeypatch.setattr(fileio, "_move_through", moved)


def outlives_a_power_cut(steps, wanted):
    """The last rename of this record is on the disk: a later force took its folder, or Windows moved it through."""
    number, path = [(n, what) for n, (kind, what) in enumerate(steps) if kind == "renamed" and wanted(what)][-1]
    if os.name == "nt":
        return ("through", path) in steps[number:]
    found = path.parent.stat()
    return ("forced", (found.st_dev, found.st_ino)) in steps[number:]


def test_a_receipt_outlives_a_power_cut_before_the_submission(h, clock, monkeypatch):  # noqa: F811
    steps, safe = [], []
    record_renames(monkeypatch, steps)
    submit = h.asb.add_user_message

    def add(*args, **kwargs):
        safe.append(outlives_a_power_cut(steps, lambda path: path.parent.name == "replay"))
        return submit(*args, **kwargs)

    monkeypatch.setattr(h.asb, "add_user_message", add)
    completed(h.post(PATH, CAP["body"], person(1)))
    assert safe == [True]


def test_a_started_worker_outlives_a_power_cut_before_the_submission(dispatcher, monkeypatch):  # noqa: F811
    d, b = dispatcher
    b.asb.script = respond("ok")
    steps, safe = [], []
    record_renames(monkeypatch, steps)
    submit = b.asb.add_user_message

    def add(*args, **kwargs):
        safe.append(outlives_a_power_cut(steps, lambda path: path == d.team._path("team")))
        return submit(*args, **kwargs)

    monkeypatch.setattr(b.asb, "add_user_message", add)
    call(d, "spawn", name="team", prompt="first")
    finish_batch(d, "team")
    call(d, "send", name="team", message="again")
    finish_batch(d, "team", 2)
    assert safe == [True, True]


def test_a_tool_result_outlives_a_power_cut_before_it_is_sent(h, clock, monkeypatch):  # noqa: F811
    h.service.tools = True
    call_ = completed(h.post(PATH, CAP["body"], person(1)))["output"][-1]
    h.service.tools = False
    steps, safe = [], []
    record_renames(monkeypatch, steps)
    answer = h.asb.respond_server_request

    def respond_(*args, **kwargs):
        safe.append(outlives_a_power_cut(steps, lambda path: path.parent.name == "replay"))
        return answer(*args, **kwargs)

    monkeypatch.setattr(h.asb, "respond_server_request", respond_)
    completed(h.post(PATH, follow_up(CAP["body"], call_, "done"), person(1)))
    assert safe == [True]


def test_a_started_codex_worker_outlives_a_power_cut_before_the_submission(tmp_path, monkeypatch):
    asb = FakeAsb()
    bundle = make_bundle(asb)
    bundle.sessions.model_resolver.resolve.return_value = ("gpt-6.3-astra", "medium", 872000)
    bundle.sessions.model_resolver.get_catalog.return_value = []
    steps, safe = [], []

    def run(prompt, **options):
        options["on_thread_ready"]("thread")
        safe.append(outlives_a_power_cut(steps, lambda path: path == d.team._path("team")))
        return SimpleNamespace(status="completed", text="DONE", usage={}, turn_id="turn", thread_id="thread")

    asb.run_turn = run
    d = server(tmp_path, bundle, allow_codex=True, result_root=tmp_path)
    record_renames(monkeypatch, steps)
    assert not tool(d, "spawn", name="team", prompt="first", backend="codex")["isError"]
    finish_batch(d, "team")
    d.close()
    assert safe == [True]


def test_a_rename_that_cannot_be_forced_leaves_the_request_unsent(tmp_path, monkeypatch):
    receipt = replay.Receipt(tmp_path / "receipt.json")
    receipt.save(state="submitting", phase="prepared", created_at=1)
    step = "_move_through" if os.name == "nt" else "_force_folder"
    monkeypatch.setattr(fileio, step, Mock(side_effect=OSError(errno.EIO, "disk")))
    with pytest.raises(OSError, match="disk"):
        receipt.dispatch()
    saved = json.loads(receipt.path.read_text(encoding="utf-8"))
    assert saved["phase"] == receipt.data["phase"] == "prepared" and "client_message_id" not in saved


@pytest.mark.skipif(os.name == "nt", reason="Windows settles the move itself")
@pytest.mark.parametrize("answer", [errno.EINVAL, errno.EBADF, errno.EIO])
def test_a_folder_that_cannot_be_forced_stops_nothing_and_a_broken_disk_does(tmp_path, monkeypatch, answer):
    monkeypatch.setattr(os, "fsync", Mock(side_effect=OSError(answer, "not here")))
    with pytest.raises(OSError) if answer == errno.EIO else nullcontext():
        fileio._force_folder(tmp_path)


@pytest.mark.skipif(os.name != "nt", reason="the flag of a Windows call")
def test_windows_moves_a_settled_file_through_to_the_disk(tmp_path, monkeypatch):
    path, flags, load = tmp_path / "record", [], fileio._move_through
    monkeypatch.setattr(fileio, "_move_through", lambda src, dst: flags.append("through") or load(src, dst))
    fileio.atomic_write_text(path, "one")
    assert not flags
    with fileio.settled():
        fileio.atomic_write_text(path, "two")
    assert flags == ["through"] and path.read_text() == "two" and list(tmp_path.iterdir()) == [path]
    with pytest.raises(FileNotFoundError):
        load(tmp_path / "missing", path)


def test_the_copy_of_the_registry_follows_each_owner_and_is_forced(tmp_path, monkeypatch):
    forced = []
    record_forced(monkeypatch, forced)
    registry = worker_plane.WorkerRegistry(tmp_path)

    def copies(key, **change):
        """How often this change forces the copy."""
        forced.clear()
        registry.update(key, lambda row: {**(row or {}), **change} if change else None)
        assert [name for name, _ in forced].count("registry.json") == 1
        return [name for name, _ in forced].count("registry.json.bak")

    def copied():
        return json.loads(registry.backup.read_text())["workers"]

    assert copies("a", thread_id="t1", status="active", owner="me", turns=0) == 1
    assert copies("a", status="idle", turns=1, last_used_at="later", confirmed={"usage": 5}) == 0
    assert copies("b", thread_id="t2", status="active", owner="me") == 1 and copied()["b"]["thread_id"] == "t2"
    assert copies("a", owner=None) == 1 and copied()["a"]["turns"] == 1
    assert copies("a", confirmed={"environment": "made"}) == 1
    assert copies("a", status="archived") == 1 and copied()["a"]["status"] == "archived"
    assert copies("b") == 1 and "b" not in copied()
    # Without such a change it is renewed once a minute, and a clock that went back does not stop that.
    assert copies("a", turns=2) == 0
    for moved in (-61, 3600):
        os.utime(registry.backup, (time.time() + moved,) * 2)
        assert copies("a", turns=3) == 1
    # The older copy still names every worker if the registry is damaged.
    assert copies("a", turns=4) == 0
    registry.path.write_bytes(b"")
    assert registry.load()["a"]["turns"] == 3 and registry.recovered


def test_a_copy_that_failed_is_made_up_by_the_next_save(tmp_path, monkeypatch):
    registry = worker_plane.WorkerRegistry(tmp_path)
    registry.update("a", lambda _: dict(thread_id="t1", status="idle", owner="me"))
    real = worker_plane._atomic_write_json

    def refused(path, payload):
        if path == registry.backup:
            raise PermissionError("another program has it open")
        real(path, payload)

    with monkeypatch.context() as patch:
        patch.setattr(worker_plane, "_atomic_write_json", refused)
        patch.setattr(type(registry.backup), "unlink", Mock(side_effect=PermissionError("open")))
        registry.update("b", lambda _: dict(thread_id="t2", status="active", owner="me"))
    assert "b" not in json.loads(registry.backup.read_text())["workers"]
    registry.update("a", lambda row: dict(row, turns=1))
    assert json.loads(registry.backup.read_text())["workers"]["b"]["thread_id"] == "t2"


def test_an_older_copy_never_gives_a_worker_away_during_its_turn(tmp_path):
    asb, backend = FakeAsb(), FakeBackend()
    options = dict(source_originators=("orbit_cca", "orbit_cca_web"), tool_deadline_s=900)
    ours, other = (make_pool(tmp_path, backend, asb, **options) for _ in range(2))
    wanted = dict(
        model="gpt-6.3-astra", effort=None, context_window=272000, tools=[], developer_instructions="stay in one thread"
    )
    session = ours.acquire("conversation", **wanted)
    asb.script = lambda thread, turn, text: [
        notif("itemAgentMessageDelta", threadId=thread, turnId=turn, delta="half of the answer")
    ]
    turn = session.start_turn("work", model="gpt-6.3-astra", effort=None)
    try:
        (row,) = json.loads(ours.registry.backup.read_text())["workers"].values()
        assert row["status"] == "idle"  # The copy is from before the turn.
        ours.registry.path.write_bytes(b"{")
        with pytest.raises(BridgeError) as refusal:
            other.acquire("conversation", **wanted)
        # With "idle" the second gateway would ask for the worker and then start another one with the whole history.
        assert refusal.value.code == "busy" and refusal.value.idle is False
    finally:
        turn.interrupt()
        ours.close()
        other.close()


def test_a_working_model_is_noted_once_a_minute(tmp_path, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(model_health.time, "time", lambda: now[0])

    def noted(accepted=True):
        model_health.observe(tmp_path, "account", "model-a", accepted=accepted)
        return model_health._row(tmp_path, "account")["models"]["model-a"]

    assert noted() == {"at": 1000.0}
    now[0] += 59
    assert noted() == {"at": 1000.0}
    now[0] += 1
    assert noted() == {"at": 1060.0}
    now[0] += 1
    assert noted(False) == {"at": 1061.0, "since": 1061.0}  # A refusal is noted at once, and so is its end.
    now[0] += 1
    assert noted() == {"at": 1062.0, "returned": 1062.0}
