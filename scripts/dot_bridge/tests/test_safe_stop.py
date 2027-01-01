"""`compute down` tells what would be lost before it ends a machine."""

import base64
import hashlib
import io
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from machine_program import from_file
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_lease_locks import live  # noqa: F401

from dot_bridge import cli, compute_calls, compute_guest, compute_unsaved, runtime_env
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge.compute_job import _compute_command
from dot_bridge.compute_unsaved import LOOK, guard
from dot_bridge.errors import AsbRpcError, AuthError, BridgeError

EMPTY = dict(looked_in=["/workspace", "/user"], complete=True, unfinished=[], repositories=[], data=[])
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

    def service(answer):
        live.m.service.status.side_effect = answer if isinstance(answer, Exception) else None
        live.m.service.status.return_value = answer

    state.service = service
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
    assert box.m.record(HANDLE)["state"] == "running" and report["next_argv"][-2:] == ["save", "dev"]
    line = _compute_command(box.m, "save", "dev")  # With the profile: another shell can have another one.
    assert "--codex-home" in line and f"Save them with {line}\n" in err and f"Save with {line}," in report["detail"]


def test_the_names_on_a_machine_give_the_terminal_no_orders(box, capsys):
    """Whoever can write a file there chooses its name: one that clears the screen would hide what is lost."""
    name = "/workspace/caf\u00e9\x1b[2J\nStop\x07\u202e"
    repo = {**WORK["repositories"][0], "files": [name], "branch": name, "problem": name}
    left = dict(complete=False, unfinished=[name], repositories=[repo], data=[{**WORK["data"][0], "path": name}])
    box.reply = {"exit_code": 0, "stdout": json.dumps({**WORK, **left})}
    assert box.main() == 1
    out, err = capsys.readouterr()
    assert err.count("/workspace/caf\u00e9?[2J?Stop??") == 5 and not set("\x1b\x07\u202e") & set(err), err
    assert json.loads(out)["unsaved"]["data"][0]["path"] == "/workspace/caf\u00e9?[2J?Stop??"


@pytest.mark.parametrize(
    "answer",
    [
        json.dumps({**WORK, "data": [{"path": "/w", "files": 1, "bytes": float("inf")}]}),
        json.dumps({**WORK, "data": [{"path": "/w", "files": 1, "bytes": float("nan")}]}),
        json.dumps({**WORK, "data": [{"path": 7, "files": "x", "bytes": None}]}),
        json.dumps({**WORK, "data": [5]}),
        json.dumps({**WORK, "repositories": [{"uncommitted": 1}]}),
        "[" * 100_000,
        "[]",
    ],
)
def test_a_senseless_answer_is_an_unknown_state_and_never_a_crash(box, capsys, answer):
    box.reply = {"exit_code": 0, "stdout": answer}
    assert box.main() == 1 and not box.stopped
    report = json.loads(capsys.readouterr().out)
    assert (report["reason"], report["cause"]) == ("unsaved_unknown", "search_failed")
    assert box.main("--yes") == 0


def test_a_file_that_claims_to_be_huge_is_still_a_file(box, capsys):
    box.reply = {"exit_code": 0, "stdout": json.dumps({**WORK, "data": [dict(path="/w", files=1, bytes=10**400)]})}
    assert box.main() == 1 and json.loads(capsys.readouterr().out)["reason"] == "unsaved_work"


def test_yes_stops_without_a_question(box, capsys):
    assert box.main("--yes") == 0
    assert box.stopped == [(HANDLE, {})] and len(box.asked) == 2
    assert "[y/N]" not in capsys.readouterr().err  # What it says of the files: test_compute_fleet_look.


def test_nothing_unsaved_needs_no_yes(box):
    box.reply = {"exit_code": 0, "stdout": json.dumps(EMPTY)}
    assert box.main() == 0 and box.main("--skip-copy") == 0
    assert box.stopped == [(HANDLE, {}), (HANDLE, {"skip_copy": True})]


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


# --- only a machine that is proven to be gone ends without a question ---------------------------------------


GRANT_OVER = {"grant": 1.0}


@pytest.mark.parametrize(
    "fields,service",
    [
        ({}, {"phase": "deleted"}),
        (GRANT_OVER, {"phase": "stopped"}),
        ({"stopped_since": 1.0, "service_stopped_since": 1.0}, {"phase": "stopped"}),
        (GRANT_OVER, AsbRpcError("gone", rpc_code="NOT_FOUND", status_code=404)),
    ],
    ids=["deleted", "stopped after its end", "stopped for long", "forgotten after its end"],
)
def test_a_machine_that_is_proven_to_be_gone_needs_no_question(box, monkeypatch, fields, service):
    monkeypatch.setattr(lifecycle, "grant_deadline", lambda *a: fields.get("grant", time.time() + 9000))
    box.change(**fields)
    box.service(service)
    assert guard(box.m, "dev", say=box.said.append) is None and not box.asked
    assert "gone at the service" in box.said[-1]


def outage():
    return httpx.ConnectError("no route")


UNKNOWN = {
    "no answer": dict(reply=BridgeError("offline", code="cloud_env_offline"), cause="no_answer"),
    "no SSH to the guest": dict(guest={"exit_code": 255, "stderr": "refused"}, cause="no_answer"),
    "guest stopped by its user": dict(fields={"guest_options": {}, "guest_stopped": True}, cause="guest_stopped"),
    "service silent": dict(service=outage(), cause="service_unreachable"),
    "signed out": dict(service=AuthError("Sign in again."), cause="auth_error"),
    "stopped for now": dict(service={"phase": "stopped"}, cause="container_stopped"),
    "not found before its end": dict(
        service=AsbRpcError("gone", rpc_code="NOT_FOUND", status_code=404), cause="asb_rpc_error"
    ),
    "no Python": dict(reply={"exit_code": 127, "stdout": ""}, cause="search_failed"),
    "killed": dict(reply={"exit_code": None, "stdout": ""}, cause="search_failed"),
    "a login text": dict(reply={"exit_code": 0, "stdout": "motd"}, cause="search_failed"),
    "time over": dict(
        reply={
            "exit_code": 0,
            "stdout": json.dumps({**EMPTY, "complete": False, "unfinished": ["/big (no time left)"]}),
        },
        cause="search_incomplete",
    ),
    "replaced and silent": dict(
        fields={"replaced": {"at": 1.0}}, reply=BridgeError("x", code="cloud_env_offline"), cause="no_answer"
    ),
}


@pytest.fixture(params=UNKNOWN)
def doubt(request, box, monkeypatch):
    case = UNKNOWN[request.param]
    monkeypatch.setattr(compute_unsaved, "ANSWER_S", 0.05)
    box.change(**case.get("fields", {}))
    if "reply" in case:
        box.reply = case["reply"]
    if "guest" in case:
        box.change(guest_options={})
        monkeypatch.setattr(compute_guest, "direct", lambda *a, **k: case["guest"])
    if "service" in case:
        box.service(case["service"])
    box.cause = case["cause"]
    return box


def test_an_unknown_state_stops_nothing_without_a_yes(doubt, capsys):
    assert doubt.main() == 1 and not doubt.stopped
    out = json.loads(capsys.readouterr().out)
    assert (out["state"], out["reason"], out["cause"]) == ("refused", "unsaved_unknown", doubt.cause), out
    assert "Nothing was stopped" in out["detail"] and "--yes" in out["detail"] and out["error_class"] == "transient"
    assert doubt.m.record(HANDLE)["state"] == "running"  # nothing is left for the timer to end later
    assert doubt.main("--yes") == 0 and doubt.stopped


def test_an_agent_gets_the_unknown_state_too(doubt):
    out, code = compute_calls.down(doubt.m, "dev", doubt.said.append)
    assert code == 1 and out["reason"] == "unsaved_unknown" and not doubt.stopped


@pytest.mark.parametrize("answer,stops", [("y\n", True), ("\n", False)])
def test_a_terminal_is_asked_about_an_unknown_state(doubt, monkeypatch, capsys, answer, stops):
    keyboard = io.StringIO(answer)
    keyboard.isatty = lambda: True
    monkeypatch.setattr(sys, "stdin", keyboard)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True, raising=False)
    assert doubt.main() == int(not stops) and bool(doubt.stopped) == stops
    assert "is unknown, because" in (err := capsys.readouterr().err) and "Stop dev all the same? [y/N]" in err


def test_a_short_silence_is_asked_again(box):
    answers = [BridgeError("offline", code="cloud_env_offline"), {"exit_code": 0, "stdout": json.dumps(EMPTY)}]
    box.m.service.execute.side_effect = answers
    assert guard(box.m, "dev") is None and box.m.service.execute.call_count == 2


def test_an_unreadable_lease_map_stops_nothing(box, monkeypatch):
    real, failed = box.m.record, []

    def record(worker):
        if not failed:
            failed.append(1)
            raise BridgeError("Cannot read environment leases.", code="invalid_registry")
        return real(worker)

    monkeypatch.setattr(box.m, "record", record)
    assert box.main() == 1 and not box.stopped


def test_a_guest_that_nobody_could_enter_yet_needs_no_question(box):
    box.change(guest_options={}, admission="incomplete", admitted_at=None)
    assert guard(box.m, "dev") is None and not box.asked


def test_a_plain_machine_is_searched_before_its_first_admission_too(box):
    box.change(admission="incomplete", admitted_at=None)  # env exec works on it
    assert guard(box.m, "dev")[1] == 1 and box.asked


def test_the_clock_of_the_pc_does_not_end_a_machine(box, monkeypatch):
    """The PC is 7 hours ahead. By the clock of the service the grant still runs."""
    box.change(grant=time.time() - 3600)
    box.service({"phase": "stopped"})
    runtime_env.note_clock_offset(-7 * 3600, "test")
    assert guard(box.m, "dev")[0]["cause"] == "container_stopped"


def test_a_guest_is_searched_inside(box, monkeypatch):
    box.change(guest_options={})
    direct = Mock(return_value=box.reply)
    monkeypatch.setattr(compute_guest, "direct", direct)
    assert guard(box.m, "dev")[1] == 1
    assert direct.call_args.args[2][3] == "guest=True\n" + LOOK and not box.asked


def test_an_agent_reads_the_list_and_can_confirm(box):
    out, code = compute_calls.down(box.m, "dev", box.said.append)
    assert code == 1 and out["unsaved"]["data"] and not box.stopped
    assert compute_calls.down(box.m, "dev", box.said.append, yes=True)[1] == 0 and box.stopped


def test_skip_copy_names_the_outputs_that_it_leaves_behind(box, capsys):
    outputs = {**EMPTY, "data": [dict(path="/workspace/outputs", files=4, bytes=2000)], "data_entries": 1}
    box.reply = {"exit_code": 0, "stdout": json.dumps(outputs)}
    assert box.main("--skip-copy") == 1 and not box.stopped
    argv = box.asked[-1][0]
    assert json.loads(argv[4]) == []  # the outputs are searched like everything else
    out, err = capsys.readouterr()
    assert "compute save dev --include-outputs" in err
    assert "4 files that --skip-copy leaves behind" in json.loads(out)["detail"]
    assert "/workspace/outputs: 4 files, 2.0 kB, not copied because of --skip-copy" in err
    assert box.main("--skip-copy", "--yes") == 0 and box.stopped == [(HANDLE, {"skip_copy": True})]
    assert "Skipping the final copy of the outputs." in capsys.readouterr().err


def test_env_stop_asks_by_the_same_rule(box, monkeypatch, capsys):
    stopped = Mock(return_value={"worker": HANDLE, "lifecycle": {"state": "released"}})
    monkeypatch.setattr(box.m, "stop", stopped)
    argv = ["--codex-home", str(box.m.home), "env", "stop", "--worker", HANDLE, "--json"]
    assert cli.main(argv) == 1 and not stopped.called
    assert json.loads(capsys.readouterr().out)["reason"] == "unsaved_work"
    assert cli.main([*argv, "--yes"]) == 0 and stopped.call_count == 1
    row = box.m.record(HANDLE)
    box.m._store(HANDLE, {k: v for k, v in row.items() if k != "compute"})  # an ordinary draft is not looked at
    assert cli.main(argv) == 0 and stopped.call_count == 2


@pytest.mark.parametrize("cut", ["platform stop", "signed out"])
def test_the_timer_never_ends_a_machine_that_nobody_looked_at(lease, monkeypatch, cut):  # noqa: F811
    """The whole way with the real stop: `down` meets a short trouble, the machine is back, the timer visits it."""
    from test_compute_routes import admitted_row
    from test_lease_repair import MARK

    m = lease.m
    admitted_row(lease, admitted_at=time.time() - 60, workspace_id=MARK, checkpoint_required=True)
    healthy = {"phase": "running", "status": "connected"}
    m.service.status.return_value = {"phase": "stopped"}
    if cut == "signed out":
        m.service.status.side_effect = AuthError("Sign in again.")
    monkeypatch.setattr(m, "_stop", Mock(side_effect=AssertionError("the machine was ended")))
    out, code = compute_calls.down(m, HANDLE, lambda text: None)
    assert code == 1 and out["reason"] == "unsaved_unknown" and m.record(HANDLE)["state"] == "running"
    m.service.status.side_effect, m.service.status.return_value = None, healthy
    monkeypatch.setattr(lifecycle, "maintain", lambda *a, **k: False)
    assert not m._check_lease(HANDLE, m.record(HANDLE)) and m.record(HANDLE)["state"] == "running"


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

    def look(outputs=("outputs",), budget=30):
        argv = [
            sys.executable,
            "-IB",
            "-c",
            LOOK,
            json.dumps(list(outputs)),
            str(budget),
            HANDLE,
            str(folder),
            str(tmp_path / "shm"),
        ]
        argv = from_file(argv, tmp_path)
        return json.loads(subprocess.run(argv, env=env, capture_output=True, text=True, check=True).stdout)

    # The host key that the first start of the machine made, by the machine's clock.
    key = home / ".local/state/dot-bridge-cloud-worker/leases" / HANDLE / "host"
    key.parent.mkdir(parents=True)
    key.write_text("key")
    os.utime(key, (1, 1))
    return SimpleNamespace(home=home, folder=folder, look=look, key=key)


def elsewhere(repo):
    """Its remote does not lie on this machine, and never did. A folder is none: what only that has goes with it."""
    git(repo, "config", "remote.origin.url", "https://example.invalid/app.git")
    folder = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=repo, check=True, capture_output=True
    )
    store = Path(os.fsdecode(folder.stdout).rstrip("\n"))
    (store / "FETCH_HEAD").unlink(missing_ok=True)
    for log in (store / "logs/HEAD", *store.glob("logs/refs/remotes/*/HEAD")):
        if log.exists():
            log.write_bytes(
                re.sub(rb"clone: from .*", b"clone: from https://example.invalid/app.git", log.read_bytes())
            )


def here(repo, remote):
    """For a push or fetch without a network. Call elsewhere() after it."""
    git(repo, "config", "remote.origin.url", str(remote))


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
        elsewhere(folder)
    return folder


def test_a_clean_pushed_repository_and_the_outputs_are_no_loss(work, tmp_path):
    repository(work.folder / "app", tmp_path / "remote.git")
    (work.folder / "outputs").mkdir()
    (work.folder / "outputs/result").write_text("copied by the stop")
    (work.folder / ".dot-bridge-lease").write_text("mark")
    (work.home / ".cache").mkdir()
    (work.home / ".cache/x").write_text("hidden folders of the home are no work")
    found = work.look()
    assert found["complete"] and not found["repositories"] and not found["data"], found
    assert found["repositories_checked"] == 1


def test_a_machine_that_nobody_has_used_is_empty(work, tmp_path):
    """The platform keeps sockets and tokens of its own in shared memory, and sudo and podman leave a mark. With them
    every new machine seemed to hold unsaved work (seen live on 28 December 2026: 0 bytes on each of three)."""
    own = tmp_path / "shm/codex-orbit-desktop/foreground"
    own.mkdir(parents=True)
    (own / "token").write_text("of the platform")
    (own.parent / "lock").write_text("")
    (tmp_path / "shm/libpod_lock").write_text("locks")
    (work.home / ".sudo_as_admin_successful").write_text("")
    found = work.look(outputs=())
    assert found["complete"] and not found["data"] and not found["repositories"], found
    (tmp_path / "shm/mine").write_text("work")
    assert [item["path"] for item in work.look()["data"]] == [str(tmp_path / "shm/mine")]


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
        (str(work.folder / "node_modules"), 1, 100),  # No package manifest can reproduce it.
        (str(work.folder / "old"), 1, 100),
        (str(work.folder / "notes.txt"), 1, 10),
    ]
    later = time.time() + 60
    os.utime(work.key, (later, later))
    assert not work.look()["data"]


def test_skipped_outputs_are_searched_like_everything_else(work):
    (work.folder / "outputs").mkdir()
    (work.folder / "outputs/result").write_text("12345")
    assert not work.look()["data"]
    assert [(row["files"], row["bytes"]) for row in work.look(outputs=())["data"]] == [(1, 5)]


def test_the_look_ends_in_time_and_says_what_it_did_not_reach(work):
    repository(work.folder / "app")
    found = work.look(budget=0)
    assert not found["complete"] and "no time left" in found["unfinished"][0]


def by_path(found):
    return {row["path"]: row for row in found["repositories"]}


def test_a_worktree_in_an_ignored_folder_of_its_repository_is_found(work, tmp_path):
    app = repository(work.folder / "app", tmp_path / "remote.git")
    (app / ".git/info/exclude").write_text("ignored/\n")
    side = app / "ignored/wt/topic"
    git(app, "worktree", "add", "-q", "-b", "topic", str(side))
    (side / "a").write_text("changed")
    (side / "new").write_text("new")
    rows = by_path(work.look())
    assert set(rows) == {str(side)} and rows[str(side)]["uncommitted"] == 2 and rows[str(side)]["branch"] == "topic"


def test_another_repository_in_an_ignored_folder_is_found(work, tmp_path):
    app = repository(work.folder / "app", tmp_path / "remote.git")
    (app / ".git/info/exclude").write_text("vendor/\nnode_modules/\n")
    for name in ("vendor", "node_modules"):
        (app / name).mkdir()
        repository(app / name / "tool")
    rows = by_path(work.look())
    assert {row["unpushed"] for row in rows.values()} == {1} and len(rows) == 2


@pytest.mark.parametrize(
    "tree,markers,home",
    [
        (".venv", (".venv/pyvenv.cfg", "pyproject.toml"), False),
        ("node_modules", ("package.json",), False),
        (".cargo/registry", (), True),
    ],
)
def test_down_finds_only_repositories_with_work_inside_dependency_trees(work, tree, markers, home):
    root = work.home if home else work.folder
    deps = root / tree
    deps.mkdir(parents=True)
    for marker in markers:
        (root / marker).touch()
    (deps / "generated").write_text("installed")
    nested = deps / ".config"
    nested.mkdir()
    dirty = repository(nested / "auth-lib")
    clean = repository(deps / "other")
    git(clean, "update-ref", "refs/remotes/origin/main", "HEAD")
    elsewhere(clean)
    found = work.look()
    assert found["complete"] and found["repositories_checked"] == 2
    assert list(by_path(found)) == [str(dirty)] and by_path(found)[str(dirty)]["unpushed"] == 1
    assert {item["path"] for item in found["data"]} == {str(root / name) for name in markers if "/" not in name}


def test_a_worktree_outside_the_searched_folders_is_found(work, tmp_path):
    app = repository(work.folder / "app", tmp_path / "remote.git")
    git(app, "worktree", "add", "-q", "-b", "far", str(tmp_path / "elsewhere"))
    git(tmp_path / "elsewhere", "commit", "-q", "--allow-empty", "-m", "only here")
    (tmp_path / "elsewhere/new").write_text("new")
    rows = by_path(work.look())
    # The commit belongs to a branch of the repository, and is counted once.
    assert rows[str(app)]["unpushed"] == 1 and rows[str(tmp_path / "elsewhere")]["uncommitted"] == 1
    assert rows[str(tmp_path / "elsewhere")]["unpushed"] == 0


def test_the_worktrees_of_a_bare_repository_are_found_with_its_branches(work, tmp_path):
    repository(tmp_path / "source")
    bare = tmp_path / "hidden/app.git"
    bare.parent.mkdir()
    subprocess.run(["git", "clone", "-q", "--bare", str(tmp_path / "source"), str(bare)], check=True)
    git(bare, "worktree", "add", "-q", "-b", "topic", str(work.folder / "topic"))
    git(work.folder / "topic", "commit", "-q", "--allow-empty", "-m", "only here")
    git(work.folder / "topic", "checkout", "-q", "--detach")
    rows = by_path(work.look())
    assert rows[str(bare)]["unpushed"] == 2 and "problem" not in rows[str(bare)]


def test_the_users_settings_do_not_hide_a_new_file(work, tmp_path):
    app = repository(work.folder / "app", tmp_path / "remote.git")
    git(app, "config", "status.showUntrackedFiles", "no")
    (app / "new").write_text("new")
    assert by_path(work.look())[str(app)]["files"] == ["new"]


def test_a_new_branch_without_a_commit_does_not_hide_the_others(work, tmp_path):
    app = repository(work.folder / "app", tmp_path / "remote.git")
    git(app, "commit", "-q", "--allow-empty", "-m", "only here")
    git(app, "checkout", "-q", "--orphan", "fresh")
    git(app, "rm", "-q", "-r", "--cached", ".")
    (app / "a").unlink()
    row = by_path(work.look())[str(app)]
    assert row["unpushed"] == 1 and row["commits"][0].endswith("only here") and "problem" not in row


def test_a_damaged_repository_inside_another_one_is_not_called_clean(work, tmp_path):
    app = repository(work.folder / "app", tmp_path / "remote.git")
    (app / ".git/info/exclude").write_text("vendor/\n")
    (app / "vendor").mkdir()
    inner = repository(app / "vendor/tool")
    (inner / ".git/HEAD").unlink()
    rows = by_path(work.look())
    assert set(rows) == {str(inner)} and rows[str(inner)]["problem"]


def test_a_commit_that_only_a_tag_keeps_is_found_and_the_tags_of_a_clone_are_not(work, tmp_path):
    remote = tmp_path / "remote.git"
    app = repository(work.folder / "app", remote)
    old = {**os.environ, "GIT_COMMITTER_DATE": "2001-01-01T00:00:00Z", "GIT_AUTHOR_DATE": "2001-01-01T00:00:00Z"}
    git(app, "checkout", "-q", "--detach")
    argv = ["git", "-C", str(app), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q"]
    subprocess.run([*argv, "--allow-empty", "-m", "an old release"], env=old, check=True)
    git(app, "tag", "v1")
    git(app, "checkout", "-q", "-")
    os.utime(work.key, (time.time() - 3600,) * 2)
    assert str(app) not in by_path(work.look())
    git(app, "checkout", "-q", "--detach")
    git(app, "commit", "-q", "--allow-empty", "-m", "only here")
    git(app, "tag", "mine")
    git(app, "checkout", "-q", "-")
    row = by_path(work.look())[str(app)]
    assert row["unpushed"] == 1 and row["commits"][0].endswith("only here")


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_a_change_that_git_was_told_to_skip_is_found(work, tmp_path, flag):
    app = repository(work.folder / "app", tmp_path / "remote.git")
    git(app, "update-index", flag, "a")
    assert str(app) not in by_path(work.look())
    (app / "a").write_text("changed quietly")
    assert by_path(work.look())[str(app)]["files"] == ["a"]
    (app / "a").unlink()  # as in a sparse checkout
    assert str(app) not in by_path(work.look())


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs names that are not UTF-8")
def test_a_name_that_is_not_utf8_does_not_break_the_report(work):
    with open(os.fsencode(work.folder) + b"/caf\xe9", "w") as file:
        file.write("x")
    found = work.look()
    json.dumps(found, ensure_ascii=False).encode("utf-8")
    assert found["data"][0]["path"].endswith("/caf?") and found["data"][0]["files"] == 1


def test_an_empty_repository_is_no_loss(work):
    (work.folder / "new").mkdir()
    git(work.folder / "new", "init", "-q")
    found = work.look()
    assert found["complete"] and not found["repositories"] and found["repositories_checked"] == 1, found


@pytest.mark.skipif(os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0, reason="POSIX permissions")
@pytest.mark.parametrize("place", ["database", "app/ignored"])
def test_a_folder_that_cannot_be_read_makes_the_look_incomplete(work, tmp_path, place):
    app = repository(work.folder / "app", tmp_path / "remote.git")
    (app / ".git/info/exclude").write_text("ignored/\n")
    closed = work.folder / place
    closed.mkdir()
    (closed / "file").write_text("x")
    closed.chmod(0)
    try:
        found = work.look()
    finally:
        closed.chmod(0o700)
    assert not found["complete"] and str(closed) in found["unfinished"][0] and not found["repositories"], found


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or os.stat("/dev/shm").st_dev == os.stat("/dev").st_dev,
    reason="needs a mounted folder",
)
def test_a_folder_on_another_file_system_makes_the_look_incomplete(work):
    argv = [sys.executable, "-IB", "-c", LOOK, "[]", "30", HANDLE, "/dev", str(work.folder / "shm")]
    env = {**os.environ, "HOME": str(work.home)}
    found = json.loads(subprocess.run(argv, env=env, capture_output=True, text=True, check=True).stdout)
    assert not found["complete"] and "/dev/shm (another file system)" in found["unfinished"], found


def test_a_repository_that_git_cannot_read_is_not_called_clean(work):
    (work.folder / "broken").mkdir()
    (work.folder / "broken/.git").write_text("gitdir: /nowhere")
    (row,) = work.look()["repositories"]
    assert row["problem"] and "not checked" in compute_unsaved.repository_line(row)


@pytest.mark.parametrize("yes", [False, True])
@pytest.mark.parametrize("save_code", [0, 1, 2])
def test_down_only_retires_after_a_complete_requested_save(box, tmp_path, monkeypatch, save_code, yes):
    guard = {"token": "a" * 32, "sha256": "b" * 64}
    save = Mock(return_value=({"handle": HANDLE, "path": str(tmp_path), "saved_source": guard}, save_code))
    monkeypatch.setattr("dot_bridge.compute_save.save", save)
    assert box.main("--save", str(tmp_path), *(["--yes"] if yes else [])) == save_code
    save.assert_called_once_with(
        box.m, "dev", str(tmp_path), credentials=False, for_retirement=True, **({"allow_job_loss": True} if yes else {})
    )
    assert box.stopped == ([] if save_code else [(HANDLE, {"saved_source": guard})])
    assert not box.asked


def test_down_save_warns_about_writers_in_help_guide_and_command(box, capsys, tmp_path, monkeypatch):
    warning = "Stop writers before saving because work written after the final check can still be lost."
    with pytest.raises(SystemExit) as help_exit:
        cli.main(["compute", "down", "--help"])
    assert help_exit.value.code == 0 and warning in " ".join(capsys.readouterr().out.split())
    assert warning in " ".join((Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8").split())
    monkeypatch.setattr("dot_bridge.compute_save.save", lambda *a, **kw: ({"state": "partial"}, 2))
    assert box.main("--save", str(tmp_path)) == 2
    assert warning in capsys.readouterr().err


def test_small_ignored_result_in_clean_clone_needs_confirmation(work, tmp_path):
    app = repository(work.folder / "app", tmp_path / "remote.git")
    (app / ".git/info/exclude").write_text("result.txt\n")
    (app / "result.txt").write_text("only copy")
    found = work.look()
    assert found["complete"]
    assert compute_unsaved.summary(found, False)


@pytest.mark.parametrize("damage_after_resolving", [True, False])
def test_unreadable_registry_offers_a_runnable_list_command(box, monkeypatch, damage_after_resolving):
    def unreadable(*args):
        raise BridgeError("Cannot read environment leases.", code="invalid_registry")

    if damage_after_resolving:
        monkeypatch.setattr(box.m, "record", unreadable)
    else:
        monkeypatch.setattr("dot_bridge.compute_session.resolve_handle", unreadable)
    report, code = guard(box.m, HANDLE)
    assert code == 1
    assert report["next_argv"][-2:] == ["compute", "list"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the program runs on Linux")
def test_job_without_an_exit_receipt_blocks_unconfirmed_stop(work, box):
    job = work.home / ".local/state/dot-bridge/jobs/run"
    job.mkdir(parents=True)
    (job / "job.json").write_text("{}")
    end = job / "end.json"
    end.write_bytes(b" " * 512)

    def inspect():
        box.reply = {"exit_code": 0, "stdout": json.dumps(work.look())}
        return guard(box.m, HANDLE)

    out, code = inspect()
    assert code == 1 and out["reason"] == "unsaved_work" and out["next_argv"][-3:] == ["wait", HANDLE, "run"]
    (job / "job.json").write_text(json.dumps({"boot": "before the restart"}))
    assert inspect() is None  # Nothing of it runs any more, and it never gets an exit code.
    (job / "job.json").write_text("{}")
    end.write_text('{"exit_code": 0}')
    assert inspect() is None


JOBS = {**EMPTY, "unfinished_jobs": ["train"]}


def test_a_running_job_names_one_command_and_yes_ends_it(box, capsys):
    from dot_bridge.mcp_compute import compact, next_call

    box.reply = {"exit_code": 0, "stdout": json.dumps(JOBS)}
    assert box.main() == 1 and not box.stopped
    report = json.loads(capsys.readouterr().out)
    assert report["reason"] == "unsaved_work" and report["error_class"] == "local_precondition"
    assert report["detail"] == (
        "Nothing was stopped, because this still runs on dev: job train. Wait for it with "
        f"{_compute_command(box.m, 'job', 'wait', 'dev', 'train')}, or stop it anyway with --yes."
    )
    step = {"tool": "compute_job", "arguments": {"action": "wait", "lease": "dev", "name": "train"}}
    assert next_call(report["next_argv"]) == step
    remote = json.dumps(compact(report, 1, http=True))  # Another person: the folder of the profile is not his.
    assert "compute job wait dev train" in remote and "codex-home" not in remote and str(box.m.home) not in remote
    box.reply = {"exit_code": 0, "stdout": json.dumps({**JOBS, "unfinished_jobs": ["a", "b"]})}
    assert guard(box.m, "dev")[0]["next_argv"][-3:] == ["job", "list", "dev"]
    assert box.main("--yes") == 0 and box.stopped


@pytest.mark.parametrize("answer", [True, False])
@pytest.mark.parametrize("found", [JOBS, {**WORK, "unfinished_jobs": ["train"]}], ids=["job", "job and files"])
def test_a_person_gets_one_question_for_jobs_and_files(box, found, answer):
    from dot_bridge.compute_fleet_end import lost_text

    box.reply, asked, seen = {"exit_code": 0, "stdout": json.dumps(found)}, [], {}
    refused = guard(box.m, "dev", ask=lambda text: asked.append(text) or answer, say=box.said.append, seen=seen)
    assert len(asked) == 1 and "job train" in "\n".join(box.said) and "running job train" in lost_text(seen)
    assert refused is None if answer else refused[0]["reason"] == "not_confirmed"


@pytest.mark.parametrize(
    "home", ["/plain", "'/with a blank/x'", '"C:\\with a blank"', "'it'\"'\"'s here'", "'it''s here'"]
)
def test_a_remote_caller_reads_no_profile_folder(home):
    from dot_bridge.redaction import tool_error

    fault = BridgeError(
        f"No machine x. Run dot_bridge --codex-home {home} machine add x on the PC.", code="machine_unknown"
    )
    assert home in tool_error("worker_spawn", fault)["error"]
    remote = tool_error("worker_spawn", fault, http=True)["error"]
    assert remote == "No machine x. Run dot_bridge machine add x on the PC."


@pytest.mark.skipif(not sys.platform.startswith("linux") or os.getuid() == 0, reason="needs Unix permission checks")
def test_unreadable_job_directory_prevents_retirement(work, box):
    from test_compute_job import Machine

    machine = Machine(work.home)
    assert machine.sh("sleep 60", name="build")["state"] == "running"
    job = machine.folder("build")
    job.chmod(0)
    try:
        found = work.look()
    finally:
        job.chmod(0o700)
        machine("stop", name="build")
    box.reply = {"exit_code": 0, "stdout": json.dumps(found)}
    assert box.main() == 1 and not box.stopped
    assert "build" in " ".join(found["unfinished"])


def test_env_stop_keeps_the_inspection_through_dispatch(box, monkeypatch):
    from dot_bridge.compute_writers import activity

    box.reply = {"exit_code": 0, "stdout": json.dumps(EMPTY)}

    def stop(*args, **kwargs):
        with pytest.raises(BridgeError) as refused:
            with activity(box.m, HANDLE, "copy"):
                pass
        assert refused.value.code == "lease_closing"
        return {"worker": HANDLE}

    monkeypatch.setattr(box.m, "stop", stop)
    assert cli.main(["--codex-home", str(box.m.home), "env", "stop", "--worker", HANDLE]) == 0


def test_down_reports_verified_copy_and_still_requires_confirmation(box, monkeypatch, capsys, tmp_path):
    from dot_bridge import compute_copy

    destination = tmp_path / "saved"
    ends = [
        compute_copy.Endpoint("lease", "/workspace/data", "dev.dbr"),
        compute_copy.Endpoint("local", str(destination)),
    ]
    receipt = {"bytes": 12, "source_path": "/workspace/data", "destination_path": str(destination)}
    monkeypatch.setattr(compute_copy, "_one", lambda *args: (receipt, 0))
    compute_copy.one(ends, None, None, 1, manager=box.m)
    assert box.main() == 1
    out, err = capsys.readouterr()
    report = json.loads(out)
    assert not box.stopped and "--yes" in report["detail"]
    assert str(destination) in err and "These exist only" not in err
    assert report["unsaved"]["verified_copies"] == [{"source": "/workspace/data", "destination": str(destination)}]
    remote, code = compute_calls.down(box.m, "dev", box.said.append, show_copy_destinations=False)
    assert code == 1
    assert str(destination) not in json.dumps(remote["unsaved"]["verified_copies"])
    assert all(str(destination) not in line for line in box.said)


@pytest.mark.parametrize("destination", ["removed", "edited", "ended:/workspace/archive"])
def test_copy_history_warns_about_partial_or_stale_copies(box, capsys, tmp_path, destination):
    if ":" not in destination:
        path = tmp_path / destination
        path.write_bytes(b"original")
        if destination == "removed":
            path.unlink()
        else:
            path.write_bytes(b"different")
        destination = str(path)
    change(box.m, {"verified_copies": [{"source": "/workspace/data/one", "destination": destination}]})
    assert box.main() == 1 and not box.stopped
    out, err = capsys.readouterr()
    found = json.loads(out)["unsaved"]
    assert "not rechecked" in err and "only part" in err
    assert found["copy_warning"] in err and destination in err
    assert found["copy_warning"] in compute_unsaved.copy_history(found)


def test_stop_names_new_configuration_and_local_files(work):
    for name in [
        ".config/editor/draft",
        ".local/share/notes/plan",
        ".local/lib/node_modules/tool/index.js",
        ".local/share/uv/python/runtime",
    ]:
        path = work.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("new")
    found = work.look()
    assert found["complete"], found
    assert {r["path"]: r["files"] for r in found["data"]} == {
        str(work.home / ".config"): 1,
        str(work.home / ".local"): 1,
    }


def test_stop_discloses_unexamined_home_folders_without_start_mark(work):
    work.key.unlink()
    (work.home / ".config").mkdir()
    (work.home / ".config" / "draft").touch()
    found = work.look()
    assert not found["complete"]
    assert ".config" in str(found["unfinished"]) and ".local" in str(found["unfinished"])


on_linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the program runs on Linux")
PIP_SCRIPT = """#!/usr/bin/python3
# -*- coding: utf-8 -*-
import re
import sys
from cowsay.__main__ import cli
if __name__ == '__main__':
    sys.argv[0] = re.sub(r'(-script\\.pyw|\\.exe)?$', '', sys.argv[0])
    sys.exit(cli())
"""
PATH_SCRIPT = """#!/bin/sh
# add binaries to PATH if they aren't added yet
# affix colons on either side of $PATH to simplify matching
case ":${PATH}:" in
    *:"$HOME/.local/bin":*)
        ;;
    *)
        # Prepending path in case a system-installed binary needs to be overridden
        export PATH="$HOME/.local/bin:$PATH"
        ;;
esac
"""
PATH_FISH = """if not contains "$HOME/.local/bin" $PATH
    # Prepending path in case a system-installed binary needs to be overridden
    set -x PATH "$HOME/.local/bin" $PATH
end
"""
ELF = b"\x7fELF of a large program"  # made() makes it 21 MB.
WHEEL = b"\x7fELF of a wheel"
BY_TOOLS = {
    # The installer of uv, a tool of uv, pip and npm.
    ".config/uv/uv-receipt.json": '{"binaries":["uv","uvx"],"version":"0.13.9"}',
    ".config/fish/conf.d/uv.env.fish": 'source "$HOME/.local/bin/env.fish"\n',
    ".local/bin/uv": ELF,
    ".local/bin/uvx": b"\x7fELF",
    ".local/bin/env": PATH_SCRIPT,
    ".local/bin/env.fish": PATH_FISH,
    ".local/share/uv/tools/ruff/bin/ruff": ELF,
    ".local/share/uv/python/cpython-3.13/bin/python3.13": ELF,
    ".local/lib/python3.12/site-packages/cowsay/__init__.py": "",
    ".local/lib/python3.12/site-packages/wheel_tool-1.dist-info/RECORD": "../../../bin/wheel-tool,sha256="
    + base64.urlsafe_b64encode(hashlib.sha256(WHEEL).digest()).decode().rstrip("=")
    + f",{len(WHEEL)}\nwheel_tool/__init__.py,,\n",
    ".local/bin/cowsay": PIP_SCRIPT,
    ".local/bin/wheel-tool": WHEEL,
    ".local/lib/node_modules/prettier/bin/prettier.cjs": "x",
    ".config/configstore/update-notifier-npm.json": "{}",
    # gh and git, code-server, nvim, fish, zsh, tmux, and the enrollment of the guest.
    ".config/gh/config.yml": "git_protocol: https\n",
    ".config/gh/hosts.yml": "github.com:\n",
    ".local/state/gh/state.yml": "x",
    ".local/share/gh/extensions/gh-x/manifest.yml": "x",
    ".local/share/gh/extensions/gh-x/gh-x": ELF,
    ".config/git/config": '[credential "https://github.com"]\n\thelper = !/usr/bin/gh auth git-credential\n[user]\n\tname = x\n',
    ".config/code-server/config.yaml": "auth: password\n",
    ".local/share/code-server/User/globalStorage/state.vscdb": "x",
    ".local/share/code-server/extensions/a.b-1/package.json": "{}",
    ".local/share/nvim/lazy/plugin/init.lua": "x",
    ".local/state/nvim/shada/main.shada": "x",
    ".local/state/nvim/lsp.log": "x",
    ".config/fish/config.fish": "if status is-interactive\n    # Commands to run in interactive sessions can go here\nend\n",
    ".config/fish/fish_variables": "x",
    ".local/share/fish/fish_history": "x",
    ".config/zsh/.zcompdump-host-5.9": "x",
    ".local/state/zsh/history": "x",
    ".local/share/tmux/resurrect/last.txt": "x",
    ".config/systemd/user/cloud-agent-0123456789ab.service": "[Service]\nExecStart=/home/user/.dtn/bridge.sh run\n",
    ".cache/uv/sdists-v11/.git": "",
}
LINKS = {
    ".local/bin/ruff": "../share/uv/tools/ruff/bin/ruff",
    ".local/bin/python3.13": "../share/uv/python/cpython-3.13/bin/python3.13",
    ".local/bin/prettier": "../lib/node_modules/prettier/bin/prettier.cjs",
    ".config/systemd/user/default.target.wants/cloud-agent-0123456789ab.service": "../cloud-agent-0123456789ab.service",
}
BY_THE_USER = {
    ".config/myapp/settings.json": "{}",
    ".config/git/ignore": "*.tmp\n",
    ".config/nvim/init.lua": "x",
    ".config/tmux/tmux.conf": "set -g mouse on\n",
    ".config/systemd/user/mine.service": "[Service]\nExecStart=/bin/true\n",
    ".local/bin/my-script": "#!/bin/sh\necho hello\n",
    ".local/bin/my-python": "#!/usr/bin/env python3\nimport sys\nfrom cowsay import cow\nprint(cow(sys.argv[1]))\n",
    ".local/bin/big-program": ELF,
    ".local/share/code-server/User/settings.json": "{}",
    ".local/share/code-server/Machine/settings.json": '{"editor.tabSize": 8}',
    ".local/share/code-server/User/History/abc123/revision.py": "work kept in local history",
    ".local/state/nvim/swap/%home%user%draft.swp": "x",
    ".local/share/notes/plan": "x",
}


def made(home, files):
    for name, content in files.items():
        path = home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
        if content is ELF:
            os.truncate(path, 21_000_000)


def large_files(work):
    from dot_bridge.compute_fleet_end import HOLDINGS

    argv = [sys.executable, "-IB", "-c", HOLDINGS, HANDLE, "30", str(work.home / "no.sock"), str(work.folder)]
    env = {**os.environ, "HOME": str(work.home)}
    found = json.loads(subprocess.run(argv, env=env, capture_output=True, text=True, check=True).stdout)
    return {path for path, _ in found["files"]}


@on_linux
def test_what_tools_write_into_the_home_is_no_work(work):
    made(work.home, BY_TOOLS)
    for name, target in LINKS.items():
        (work.home / name).parent.mkdir(parents=True, exist_ok=True)
        (work.home / name).symlink_to(target)
    found = work.look()
    assert found["complete"] and not found["data"] and not found["repositories"], found
    assert not large_files(work)


@on_linux
@pytest.mark.parametrize("name", BY_THE_USER)
def test_files_of_the_user_beside_them_count(work, name):
    made(work.home, BY_TOOLS)
    made(work.home, {name: BY_THE_USER[name]})
    found = work.look()
    top = str(work.home / name.split("/")[0])
    assert [(row["path"], row["files"]) for row in found["data"]] == [(top, 1)], found
    assert large_files(work) == ({str(work.home / name)} if BY_THE_USER[name] is ELF else set())


@on_linux
@pytest.mark.parametrize(
    "name, content",
    [
        (".local/bin/wheel-tool", WHEEL.replace(b"wheel", b"other")),
        (".local/bin/cowsay", PIP_SCRIPT + "print('mine')\n"),
        (".local/bin/env", PATH_SCRIPT + "export TOKEN=1\n"),
        (".config/git/config", "[alias]\n\tst = status\n"),
        (".config/fish/config.fish", "if status is-interactive\n    set -x EDITOR vim\nend\n"),
        (".config/fish/conf.d/uv.env.fish", 'source "$HOME/mine.fish"\n'),
    ],
)
def test_a_file_of_a_tool_that_the_user_changed_counts(work, name, content):
    made(work.home, {**BY_TOOLS, name: content})
    found = work.look()
    assert [row["files"] for row in found["data"]] == [1], found


@on_linux
def test_a_guest_dates_its_home_by_its_own_first_start(work, monkeypatch):
    """No other mark is in a guest. So its settings were never looked at, and an empty one had no end without --yes."""
    seen = []

    def direct(manager, row, argv, **options):
        seen.append(argv[3])
        return {"exit_code": 0, "stdout": "{}"}

    monkeypatch.setattr("dot_bridge.compute_guest.direct", direct)
    compute_unsaved.ask_machine(None, {"compute": {"guest_options": {}, "generation": HANDLE}}, [])
    work.key.unlink()
    made(work.home, {".config/myapp/settings.json": "{}"})
    ssh = "/etc/ssh/ssh_host_ed25519_key"
    key = work.folder.parent / "ssh_host_key"
    key.write_text("made at the first start")
    os.utime(key, (time.time() - 60,) * 2)
    assert ssh in seen[0]
    program = seen[0].replace(ssh, str(key))
    argv = [sys.executable, "-IB", "-c", program, "[]", "30", HANDLE, str(work.folder), str(work.home / "shm")]
    env = {**os.environ, "HOME": str(work.home), "GIT_CONFIG_GLOBAL": os.devnull}
    found = json.loads(subprocess.run(argv, env=env, capture_output=True, text=True, check=True).stdout)
    assert found["complete"] and [row["files"] for row in found["data"]] == [1], found
    argv[3] = program.removeprefix("guest=True\n")
    alone = json.loads(subprocess.run(argv, env=env, capture_output=True, text=True, check=True).stdout)
    assert not alone["complete"] and not alone["data"]  # A container does not trust that key: the image can have it.


@on_linux
def test_the_report_names_settings_and_what_it_did_not_see(work):
    """`compute unsaved` and `compute down` have one look. The report named only the three largest entries of it."""
    from dot_bridge import compute_fleet_end

    made(work.home, {name: "x" * 5000 for name in ("one", "two", "three", "four")})
    made(work.home, {".config/myapp/settings.json": "{}", ".local/bin/my-script": "#!/bin/sh\n"})
    seen = {"state": "found", "unsaved": work.look(), "holdings": None}
    (text,) = compute_fleet_end.everything(seen)
    assert ".config 2 bytes" in text and ".local 10 bytes" in text and "6 files" in text
    assert ".config 2 bytes" in compute_fleet_end.table({"dev": seen})
    work.key.unlink()
    seen = {"state": "found", "unsaved": work.look(), "holdings": None}
    told = compute_fleet_end.everything(seen)
    assert any(line.startswith("not looked at: ") and ".config" in line for line in told), told




@on_linux
@pytest.mark.parametrize("size, algorithm", [(12, "sha512"), (64_000_001, "sha256")])
def test_wheel_receipt_size_alone_does_not_hide_user_changes(work, size, algorithm):
    path = work.home / ".local/bin/sample"
    made(work.home, {".local/bin/sample": "original"})
    os.truncate(path, size)
    with path.open("rb") as stream:
        digest = base64.urlsafe_b64encode(hashlib.file_digest(stream, algorithm).digest()).decode().rstrip("=")
    record = ".local/lib/python3.13/site-packages/sample.dist-info/RECORD"
    made(work.home, {record: f"../../../bin/sample,{algorithm}={digest},{size}\n"})
    with path.open("r+b") as stream:
        stream.write(b"modified")
    assert [row["files"] for row in work.look()["data"]] == [1]


@on_linux
def test_work_inventory_counts_named_pipes_without_waiting_for_a_writer(work, monkeypatch):
    from functools import partial

    folder = work.home / ".local/bin"
    folder.mkdir(parents=True)
    os.mkfifo(folder / "events")
    monkeypatch.setattr(subprocess, "run", partial(subprocess.run, timeout=3))
    found = work.look()
    assert found["complete"] and [row["files"] for row in found["data"]] == [1]
