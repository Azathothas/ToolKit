"""`compute down` tells what would be lost before it ends a machine."""

import io
import json
import os
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_lease_locks import live  # noqa: F401

from dot_bridge import cli, compute_calls, compute_guest, compute_unsaved
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge.compute_unsaved import LOOK, guard
from dot_bridge.errors import AsbRpcError, BridgeError

EMPTY = dict(looked_in=["/workspace", "/home/agent"], complete=True, unfinished=[], repositories=[], data=[])
WORK = {
    **EMPTY,
    "repositories": [
        dict(
            path="/workspace/app",
            branch="main",
            uncommitted=3,
            files=["a", "b", "c"],
            unpushed=2,
            commits=[],
            stashes=1,
        )
    ],
    "data": [dict(path="/workspace/data", files=12, bytes=3_400_000_000)],
    "data_entries": 1,
}


@pytest.fixture
def box(live, monkeypatch):  # noqa: F811
    """A used machine whose answer to the look is `box.reply`, and a record of what the stop did."""
    row = live.m.record(HANDLE)
    row["compute"].update(admitted_at=time.time() - 3600, alias="dev")
    live.m._store(HANDLE, row)
    state = SimpleNamespace(m=live.m, stopped=[], asked=[], said=[], reply={"exit_code": 0, "stdout": json.dumps(WORK)})

    def execute(env, argv, **options):
        state.asked.append((argv, options))
        if isinstance(state.reply, Exception):
            raise state.reply
        return state.reply

    def down(manager, worker, progress, **options):
        state.stopped.append((worker, options))
        return {"schema": "compute/1", "state": "released", "reason": "lease_reconciled"}, 0

    monkeypatch.setattr(live.m.service, "execute", Mock(side_effect=execute))
    monkeypatch.setattr(lifecycle, "down", down)
    monkeypatch.setattr(compute_unsaved, "RETRY_S", 0.01)
    state.change = lambda **fields: change(live.m, fields)
    state.main = lambda *argv: cli.main(["--codex-home", str(live.m.home), "compute", "down", "dev", *argv])
    monkeypatch.setattr("dot_bridge.env_access.Environments", lambda *a: live.m)
    return state


def change(m, fields):
    row = m.record(HANDLE)
    row["compute"].update(fields)
    m._store(HANDLE, row)


def test_a_stop_without_a_terminal_refuses_with_the_list(box, capsys):
    assert box.main() == 1 and not box.stopped
    out, err = capsys.readouterr()
    report = json.loads(out)
    assert report["state"] == "refused" and report["reason"] == "unsaved_work"
    assert report["unsaved"]["repositories"][0]["path"] == "/workspace/app"
    for words in ("3 uncommitted files", "2 unpushed commits", "1 stash", "12 files outside the outputs", "--yes"):
        assert words in report["detail"], report["detail"]
    assert "/workspace/app (branch main): 3 uncommitted files (a, b, c), 2 commits that no remote has, 1 stash" in err
    assert "/workspace/data: 12 files, 3.4 GB, outside the outputs (outputs)" in err and "at most 45 s" in err
    assert box.m.record(HANDLE)["state"] == "running" and report["next_argv"][-2:] == ["ssh", "dev"]


def test_yes_stops_without_a_look(box):
    assert box.main("--yes") == 0
    assert box.stopped == [("dev", {})] and not box.asked


def test_nothing_unsaved_needs_no_yes(box):
    box.reply = {"exit_code": 0, "stdout": json.dumps(EMPTY)}
    assert box.main() == 0 and box.main("--skip-copy") == 0
    assert box.stopped == [("dev", {}), ("dev", {"skip_copy": True})]


@pytest.mark.parametrize("answer,stops", [("y\n", True), ("yes\n", True), ("\n", False), ("no\n", False), ("", False)])
def test_a_terminal_asks_and_a_yes_stops(box, monkeypatch, capsys, answer, stops):
    keyboard = io.StringIO(answer)
    keyboard.isatty = lambda: True
    monkeypatch.setattr(sys, "stdin", keyboard)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True, raising=False)
    assert box.main() == int(not stops) and bool(box.stopped) == stops
    out, err = capsys.readouterr()
    assert "Stop dev and lose this? [y/N]" in err and "[y/N]" not in out
    if not stops:
        assert json.loads(out)["reason"] == "not_confirmed"


@pytest.mark.parametrize(
    "fields",
    [{"replaced": {"at": 1}}, {"grant": 1.0}, {"admitted_at": None}],
    ids=["replaced", "expired", "never admitted"],
)
def test_a_machine_that_ended_needs_no_question(box, fields):
    box.change(**fields)
    assert guard(box.m, "dev") is None and not box.asked


def test_a_machine_that_the_service_stopped_needs_no_question(box):
    box.m.service.status.return_value = {"phase": "stopped"}
    assert guard(box.m, "dev", say=box.said.append) is None and not box.asked
    assert "already stopped" in box.said[-1]


@pytest.mark.parametrize("kind", ["plain", "guest"])
def test_a_machine_that_does_not_answer_never_blocks(box, monkeypatch, kind):
    monkeypatch.setattr(compute_unsaved, "ANSWER_S", 0.1)
    if kind == "guest":
        box.change(guest_options={})
        monkeypatch.setattr(compute_guest, "direct", lambda *a, **k: {"exit_code": 255, "stderr": "refused"})
    else:
        box.reply = BridgeError("offline", code="cloud_env_offline")
    started = time.monotonic()
    assert guard(box.m, "dev", say=box.said.append) is None
    assert time.monotonic() - started < 5 and "does not answer" in box.said[-1] and "unknown" in box.said[-1]
    assert kind == "guest" or len(box.asked) > 1  # a short fault is no silence


def test_an_outage_of_the_service_stops_nothing(box):
    box.m.service.status.side_effect = httpx.ConnectError("no route")
    out, code = guard(box.m, "dev")
    assert code == 1 and out["reason"] == "service_unreachable" and out["error_class"] == "transient"
    assert "Nothing was stopped" in out["detail"] and "--yes" in out["detail"] and not box.asked
    box.m.service.status.side_effect = AsbRpcError("gone", rpc_code="NOT_FOUND", status_code=404)
    assert guard(box.m, "dev") is None  # the service forgot it: the stop itself settles that


@pytest.mark.parametrize(
    "reply,words",
    [
        ({"exit_code": 127, "stdout": ""}, "Python is missing"),
        ({"exit_code": None, "stdout": ""}, "did not finish"),
        ({"exit_code": 0, "stdout": "motd"}, "could not be read"),
        (
            {"exit_code": 0, "stdout": json.dumps({**EMPTY, "complete": False, "unfinished": ["/big"]})},
            "30 s",
        ),
    ],
)
def test_a_machine_that_answers_but_cannot_be_searched_is_not_called_empty(box, reply, words):
    box.reply = reply
    out, code = guard(box.m, "dev", say=box.said.append)
    assert code == 1 and out["reason"] == "unsaved_work" and "could not be looked at" in out["detail"]
    assert words in box.said[-1], box.said


def test_a_stopped_guest_is_not_ended_without_a_word(box):
    box.change(guest_options={}, guest_stopped=True)
    out, code = guard(box.m, "dev", say=box.said.append)
    assert code == 1 and "guest is stopped" in box.said[-1] and not box.asked


def test_a_guest_is_searched_inside(box, monkeypatch):
    box.change(guest_options={})
    direct = Mock(return_value=box.reply)
    monkeypatch.setattr(compute_guest, "direct", direct)
    assert guard(box.m, "dev")[1] == 1
    assert direct.call_args.args[2][3] == LOOK and not box.asked


def test_an_agent_reads_the_list_and_can_confirm(box):
    out, code = compute_calls.down(box.m, "dev", box.said.append)
    assert code == 1 and out["unsaved"]["data"] and not box.stopped
    assert compute_calls.down(box.m, "dev", box.said.append, yes=True)[1] == 0 and box.stopped


# --- the program on the machine ---------------------------------------------------------------------------


def git(folder, *argv):
    settings = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", *settings, *argv], cwd=folder, check=True, capture_output=True)


@pytest.fixture
def work(tmp_path, monkeypatch):
    if not shutil.which("git"):
        pytest.skip("git")
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)
    home, folder = tmp_path / "home", tmp_path / "workspace"
    home.mkdir()
    folder.mkdir()
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "GIT_CONFIG_GLOBAL": os.devnull}

    def look(outputs=("outputs",), since=0.0, budget=30):
        argv = [sys.executable, "-IB", "-c", LOOK, json.dumps(list(outputs)), str(since), str(budget), str(folder)]
        return json.loads(subprocess.run(argv, env=env, capture_output=True, text=True, check=True).stdout)

    return SimpleNamespace(home=home, folder=folder, look=look)


def repository(folder, remote=None):
    folder.mkdir()
    git(folder, "init", "-q", "-b", "main")
    (folder / "a").write_text("1")
    git(folder, "add", "a")
    git(folder, "commit", "-q", "-m", "first")
    if remote:
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        git(folder, "remote", "add", "origin", str(remote))
        git(folder, "push", "-q", "-u", "origin", "main")
    return folder


def test_a_clean_pushed_repository_and_the_outputs_are_no_loss(work, tmp_path):
    repository(work.folder / "app", tmp_path / "remote.git")
    (work.folder / "outputs").mkdir()
    (work.folder / "outputs/result").write_text("copied by the stop")
    (work.folder / ".dot-bridge-lease").write_text("mark")
    (work.home / ".cache").mkdir()
    (work.home / ".cache/x").write_text("hidden folders of the home are no work")
    found = work.look()
    assert compute_unsaved.is_empty(found) and found["repositories_checked"] == 1, found


def test_uncommitted_unpushed_and_stashed_work_is_found(work, tmp_path):
    app = repository(work.folder / "app", tmp_path / "remote.git")
    (app / "a").write_text("2")
    git(app, "stash")
    (app / "b").write_text("new")
    git(app, "checkout", "-q", "-b", "topic")
    git(app, "commit", "-q", "--allow-empty", "-m", "second")
    git(app, "checkout", "-q", "main")
    alone = repository(work.home / "alone")  # no remote at all, in the home
    found = work.look()
    rows = {row["path"]: row for row in found["repositories"]}
    row = rows[str(app)]
    assert (row["branch"], row["uncommitted"], row["files"]) == ("main", 1, ["b"])
    assert (row["unpushed"], row["stashes"]) == (1, 1)
    assert row["commits"][0].endswith("second") and rows[str(alone)]["unpushed"] == 1


def test_a_detached_commit_and_a_worktree_are_found(work, tmp_path):
    app = repository(work.folder / "app", tmp_path / "remote.git")
    git(app, "worktree", "add", "-q", "--detach", str(work.folder / "side"))
    git(work.folder / "side", "commit", "-q", "--allow-empty", "-m", "only here")
    rows = {row["path"]: row for row in work.look()["repositories"]}
    assert set(rows) == {str(work.folder / "side")} and rows[str(work.folder / "side")]["unpushed"] == 1


def test_files_outside_the_outputs_count_only_if_they_are_newer_than_the_machine(work):
    for name in ("data", "old", "node_modules"):
        (work.folder / name).mkdir()
        (work.folder / name / "file").write_text("x" * 100)
    (work.folder / "notes.txt").write_text("y" * 10)
    found = work.look()
    assert [(row["path"], row["files"], row["bytes"]) for row in found["data"]] == [
        (str(work.folder / "data"), 1, 100),
        (str(work.folder / "old"), 1, 100),
        (str(work.folder / "notes.txt"), 1, 10),
    ]
    assert not work.look(since=time.time() + 60)["data"]


def test_the_look_ends_in_time_and_says_what_it_did_not_reach(work):
    repository(work.folder / "app")
    found = work.look(budget=0)
    assert not found["complete"] and found["unfinished"] and not compute_unsaved.is_empty(found)
