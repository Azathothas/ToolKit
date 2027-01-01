"""`compute group`: who is in the list, what each machine is told, and who is kept out. The machine's part with real
OpenSSH is in test_group_door.py."""

import contextlib
import json
import sys
import time
from types import SimpleNamespace

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_share import host_key
from test_compute_top import facts
from test_lease_locks import live  # noqa: F401

from dot_bridge import (
    cli,
    compute_admission,
    compute_calls,
    compute_group,
    compute_guest,
    compute_keys,
    compute_machine,
    compute_share,
    compute_top,
    mcp_compute,
)
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_session as session
from dot_bridge.errors import BridgeError

AWAY = BridgeError("The machine is away.", code="cloud_env_offline")
OTHER = "env-" + "b" * 32


def answer(seed, up=True, **pair):
    made = {"name": "p-" + seed * 8, "token": "secret-of-" + seed * 8, "expires": int(time.time()) + 259_200, **pair}
    keys = {"client": host_key("client" + seed), "host": host_key("host" + seed)}
    return {**keys, "pair": made, "up": up, "why": None if up else "podnet: no way out"}


class Machine:
    """What group_door does with its orders, without its processes."""

    def __init__(self):
        self.list, self.calls, self.away, self.says, self.files = None, [], False, answer("dev"), {}

    def shell(self, manager, row, argv):
        self.calls.append(argv)
        if self.away:
            raise AWAY
        return "/private/" + argv[-1]

    def write(self, manager, row, path, data):
        self.files[path] = json.loads(data)

    def run(self, manager, row, argv, timeout=90, *, given="", what=""):
        self.calls.append(argv)
        if self.away:
            raise AWAY
        if given:
            (self.list,) = self.files.values()
            assert next(iter(self.files)) in given
            self.files.clear()
        elif argv[-2:] == ["leave", "0"]:
            self.list = None
            return ""
        elif self.list is None:
            raise BridgeError("The lease could not bring its group in line.", code="environment_unverified")
        return json.dumps(self.says)


@pytest.fixture
def owner(live, tmp_path, monkeypatch, capsys):  # noqa: F811
    facts(live.m)
    machine = Machine()
    monkeypatch.setattr("dot_bridge.slot_holders._profiles", lambda: {})
    monkeypatch.setattr(compute_group, "_unread", {})
    monkeypatch.setattr(compute_share, "on_machine", machine.run)
    monkeypatch.setattr(session, "shell", machine.shell)
    monkeypatch.setattr(session, "write_guest", machine.write)
    real = compute_group.leases
    extra = []
    monkeypatch.setattr(compute_group, "leases", lambda home: ((r := real(home))[0] + extra, r[1]))
    from dot_bridge import env_access

    made = env_access.Environments

    def environments(home, *clients):
        return live.m if home == live.m.home else made(home, *clients)

    monkeypatch.setattr(env_access, "Environments", environments)

    def run(*argv):
        code = cli.main(["--codex-home", str(live.m.home), "compute", *argv, "--json"])
        return json.loads(capsys.readouterr().out), code

    def member(label="box2", seed="two", name="team", **change):
        """A machine of another profile that is in a group."""
        place, worker = tmp_path / f"other-{seed}", "env-" + (seed.encode().hex() * 16)[:32]
        place.mkdir(exist_ok=True)
        said = answer(seed)
        data = json.dumps(said["pair"]).encode()
        with (
            compute_keys.directory(place, worker, create=True) as folder,
            folder.stage("group-pair", data, overwrite=True) as staged,
        ):
            staged[0]()
        note = {"name": name, "since": 1.0, "client": said["client"], "host": said["host"]}
        note |= {"pair": said["pair"]["name"], "expires": said["pair"]["expires"]}
        compute = {"alias": label, "grant": time.time() + 3600, "group": note}
        row = {"state": "running", "compute": compute}
        row.update(change)
        extra.append((place, worker, row))
        return row

    def note():
        return live.m.record(HANDLE)["compute"].get("group")

    return SimpleNamespace(m=live.m, machine=machine, run=run, note=note, member=member, extra=extra)


def visit(owner, later=0, monkeypatch=None):
    """The part of a timer visit that looks after the group."""
    row = owner.m.record(HANDLE)
    if later:
        row["compute"]["group"].update(at=time.time() - later, tried=0)
        owner.m._store(HANDLE, row)
    before = len(owner.machine.calls)
    compute_group.tend(owner.m, HANDLE, owner.m.record(HANDLE))
    return len(owner.machine.calls) - before


def test_a_machine_gets_the_others_by_name_with_their_keys_and_they_get_it(owner):
    owner.member()
    out, code = owner.run("group", "dev", "--join", "team")
    assert code == 0 and out["reason"] == "lease_group_joined", out
    assert out["group"]["state"] == "ready" and out["group"]["with"] == ["box2"], out
    told = owner.machine.list
    # The second list has the machine itself too, so that a loop over all names works everywhere.
    assert told["known_hosts"] == f"box2 {host_key('hosttwo')}\ndev {host_key('hostdev')}\n"
    rows = told["authorized_keys"].splitlines()
    assert rows == [f"restrict,pty {host_key('clienttwo')}", f"restrict,pty {host_key('clientdev')}"]
    assert "\nHost box2\n" in told["ssh_config"] and "group_door.py dial box2\n" in told["ssh_config"]
    assert told["pairs"]["box2"]["token"] == "secret-of-" + "two" * 8
    crew, whole = compute_group.members(owner.m.home, "team")
    assert whole and set(crew) == {"dev", "box2"} and owner.note()["told"] == compute_group.digest(crew)


def test_the_secret_of_a_pair_is_only_in_private_files(owner, capsys):
    owner.member()
    said = [json.dumps(owner.run("group", "dev", "--join", "team")[0])]
    for argv in (["group"], ["list", "--offline"], ["top"], ["status", "dev"]):
        said.append(json.dumps(owner.run(*argv)[0]))
    said += [json.dumps(owner.machine.calls), json.dumps(owner.m.record(HANDLE))]
    assert not any("secret-of-" in text for text in said)
    assert ['"team"' in text for text in said[:5]] == [True] * 5
    assert "secret-of-dev" in (owner.m.home / f".dot_bridge/compute-ssh/{HANDLE}.dbr/group-pair").read_text()
    compute_keys.erase(owner.m.home, HANDLE)
    assert not (owner.m.home / f".dot_bridge/compute-ssh/{HANDLE}.dbr").exists()


@pytest.mark.parametrize(
    "gone",
    [
        {"state": "cleanup_pending"},
        {"replaced": True},
        {"replaced": {"reason": "new_disk"}},
        {"grant": 1000.0},
        {"group": {"name": "other"}},
        {"group": {"name": "team", "leaving": True}},
    ],
)
def test_a_machine_that_ended_left_or_was_replaced_is_in_no_list(owner, gone):
    row = owner.member()
    owner.run("group", "dev", "--join", "team")
    assert not visit(owner)
    if "state" in gone:
        row["state"] = gone["state"]
    elif "group" in gone:
        row["compute"]["group"] |= gone["group"]
    else:
        row["compute"] |= gone
    assert visit(owner)  # at the next visit of the timer, without a command
    told = owner.machine.list
    assert host_key("clienttwo") not in told["authorized_keys"] and "box2" not in told["ssh_config"] + str(
        told["pairs"]
    )
    assert owner.note()["others"] == [] and not visit(owner)


def test_the_new_machine_of_a_name_takes_its_place(owner):
    owner.member()
    owner.run("group", "dev", "--join", "team")
    owner.extra.clear()
    owner.member(seed="new")
    assert visit(owner)
    assert owner.machine.list["known_hosts"].startswith(f"box2 {host_key('hostnew')}\n")
    assert host_key("clienttwo") not in json.dumps(owner.machine.list)


def test_a_whole_visit_of_the_timer_looks_after_the_group(owner, monkeypatch):
    owner.member()
    owner.run("group", "dev", "--join", "team")
    owner.extra.clear()
    monkeypatch.setattr(compute_machine, "observe", lambda *a: None)
    monkeypatch.setattr("dot_bridge.compute_checkpoint.copy_outputs", lambda *a: None)
    row = owner.m.record(HANDLE)
    row["compute"]["proof"] = {"wall": time.time()}
    owner.m._store(HANDLE, row)
    lifecycle.maintain(owner.m, HANDLE, owner.m.record(HANDLE))
    assert "box2" not in owner.machine.list["pairs"] and owner.note()["others"] == []


def test_a_look_starts_what_ended_and_learns_a_new_pair(owner):
    owner.run("group", "dev", "--join", "team")
    assert not visit(owner)
    owner.machine.says = answer("dev", name="p-the-next-pair", token="secret-of-the-next")
    assert visit(owner, later=300) == 1 and owner.machine.calls[-1][-2] == "look"
    assert owner.note()["pair"] == "p-the-next-pair"
    assert compute_group.pair_of(owner.m.home, HANDLE)["token"] == "secret-of-the-next"
    assert visit(owner)  # The own list names the own machine too.
    row = owner.m.record(HANDLE)
    row["compute"]["restarted"] = {"at": time.time() + 1, "count": 1}
    owner.m._store(HANDLE, row)
    assert visit(owner) == 1


def test_a_machine_that_lost_its_home_gets_the_whole_list_again(owner):
    owner.member()
    owner.run("group", "dev", "--join", "team")
    owner.machine.list = None
    assert visit(owner, later=300)
    assert "box2" in owner.machine.list["pairs"] and not owner.note()["failed"]


def test_a_silent_machine_costs_nothing_and_is_tried_again(owner):
    owner.machine.away = True
    out, code = owner.run("group", "dev", "--join", "team")
    assert code == 1 and out["state"] == "pending" and "timer goes on" in out["detail"], out
    assert owner.note()["failed"] == "The machine is away." and not visit(owner)
    owner.machine.away = False
    row = owner.m.record(HANDLE)
    row["compute"]["group"]["tried"] -= 120
    owner.m._store(HANDLE, row)
    assert visit(owner) and compute_group.view(owner.m.record(HANDLE)["compute"])["state"] == "ready"


def test_a_door_that_is_not_open_is_told(owner):
    owner.machine.says = answer("dev", up=False)
    out, code = owner.run("group", "dev", "--join", "team")
    assert code == 1 and out["group"]["state"] == "not ready" and "no way out" in out["group"]["detail"]


def test_leaving_deletes_the_key_there_and_here_and_a_late_list_does_not_undo_it(owner):
    owner.run("group", "dev", "--join", "team")
    owner.machine.away = True
    out, code = owner.run("group", "dev", "--leave")
    assert (
        code == 1
        and out["reason"] == "lease_group_leaving"
        and "dev" not in compute_group.members(owner.m.home, "team")[0]
    )
    owner.machine.away = False
    compute_group.heard(owner.m, HANDLE, json.dumps(owner.machine.says), "team")  # A list that was on its way.
    assert owner.machine.calls[-1][-2:] == ["leave", "0"] and owner.machine.list is None
    row = owner.m.record(HANDLE)
    row["compute"]["group"]["tried"] = 0
    owner.m._store(HANDLE, row)
    assert visit(owner) and owner.note() is None
    assert not (owner.m.home / f".dot_bridge/compute-ssh/{HANDLE}.dbr/group-pair").exists()
    assert owner.run("group", "dev", "--leave")[0]["reason"] == "lease_not_in_group"


def test_a_shared_machine_comes_into_no_group_and_a_member_is_not_shared(owner, monkeypatch, tmp_path):
    entry = {"id": "a", "until": time.time() + 600, "ended": None, "as": "dev", "way": compute_share.PC}
    row = owner.m.record(HANDLE)
    row["compute"]["shares"] = {"bob": entry}
    owner.m._store(HANDLE, row)
    out, code = owner.run("group", "dev", "--join", "team")
    assert code == 1 and out["reason"] == "lease_group_shared" and "bob" in out["detail"] and not owner.note()
    row = owner.m.record(HANDLE)
    row["compute"]["shares"]["bob"].update(ended=time.time(), cleared=True)
    owner.m._store(HANDLE, row)
    out, code = owner.run("group", "dev", "--join", "team")
    assert code == 0 and "It was shared before" in out["detail"]
    out, code = owner.run("share", "dev", "--to", "eve", "--out", str(tmp_path / "eve"))
    assert code == 1 and out["reason"] == "lease_share_in_group" and "--leave" in out["detail"], out
    assert "eve" not in owner.m.record(HANDLE)["compute"]["shares"] and not (tmp_path / "eve").exists()


def test_one_name_one_machine_and_one_group(owner):
    owner.member(label="dev")
    out, code = owner.run("group", "dev", "--join", "team")
    assert code == 1 and out["reason"] == "lease_group_name_taken" and not owner.note()
    assert owner.run("group", "dev", "--join", "blue")[1] == 0
    out, code = owner.run("group", "dev", "--join", "red")
    assert code == 1 and out["reason"] == "lease_group_other" and owner.note()["name"] == "blue"
    for wrong in ("Team", "-x", "a b", "none", "../x"):
        assert owner.run("group", "dev", f"--join={wrong}")[1] != 0


def test_a_profile_that_cannot_be_read_ends_no_session(owner, monkeypatch, tmp_path):
    owner.member()
    owner.run("group", "dev", "--join", "team")
    damaged = tmp_path / "damaged"
    (damaged / ".dot_bridge/env").mkdir(parents=True)
    (damaged / ".dot_bridge/env/leases.json").write_text("{")
    homes = compute_top.homes
    monkeypatch.setattr(compute_top, "homes", lambda home: {**homes(home), damaged: "damaged"})
    owner.extra.clear()  # Its machines are missing, and nobody knows whether they ended.
    assert not visit(owner) and "box2" in owner.machine.list["pairs"]
    monkeypatch.setitem(compute_group._unread, damaged, time.monotonic() - 700)
    assert visit(owner) and "box2" not in owner.machine.list["pairs"]


@pytest.mark.parametrize(
    "lie",
    [
        {"client": "ssh-ed25519 AAAA\nssh-ed25519 more"},
        {"host": 'command="x" ' + host_key("x")},
        {"pair": {"name": "--listen=0:22", "token": "x" * 32, "expires": 1}},
        {"pair": {"name": "p-" + "a" * 20, "token": "x\ny" * 9, "expires": 1}},
        {"pair": None},
    ],
)
def test_nothing_that_a_machine_says_reaches_the_others_unchecked(owner, lie):
    owner.machine.says = {**answer("dev"), **lie}
    out, code = owner.run("group", "dev", "--join", "team")
    assert code == 1 and out["state"] == "pending" and not owner.note().get("client"), out


def test_the_default_of_the_profile_and_none(owner):
    home = owner.m.home
    assert compute_group.asked(home, None) is None and compute_group.asked(home, "team") == "team"
    (home / "config.toml").write_text('[dot_bridge.compute]\ngroup = "team"\n')
    assert compute_group.asked(home, None) == "team" and compute_group.asked(home, "none") is None


def test_a_new_lease_asks_for_its_group_and_a_taken_name_costs_no_machine(owner, tmp_path):
    from test_lease_names import recorder

    manager = recorder(owner.m.home)
    compute_calls.up(manager, plain=True, name="new", group="team")
    compute_calls.up(manager, plain=True, name="new")
    (owner.m.home / "config.toml").write_text('[dot_bridge.compute]\ngroup = "blue"\n')
    compute_calls.up(manager, plain=True, name="new")
    compute_calls.up(manager, plain=True, name="new", group="none")
    assert [asked.get("group", {}).get("name") for asked in manager.requests] == ["team", None, "blue", None]
    owner.member("new")
    out, code = compute_calls.up(manager, plain=True, name="new", group="team")
    assert code == 1 and out["reason"] == "lease_group_name_taken" and len(manager.requests) == 4


def test_up_takes_a_lease_into_the_group_and_a_failure_costs_no_lease(owner):
    owner.member()
    args = SimpleNamespace(resume=HANDLE, config_name=None, group="team")
    out, code = compute_admission.launch(owner.m, args)
    assert code == 0 and out["state"] == "ready" and out["group"]["with"] == ["box2"], out
    assert "reaches box2" in out["advice"][-1]
    owner.run("group", "dev", "--leave")
    owner.machine.away = True
    out, code = compute_admission.launch(owner.m, args)
    assert code == 0 and out["state"] == "ready" and out["group"]["state"] == "joining", out
    assert "The machine is away. The lease timer goes on with it." in out["advice"][-1]


def test_a_session_comes_to_no_machine_of_another_one(owner):
    owner.run("group", "dev", "--join", "blue")
    compute_group.only_own(owner.m, "blue", {HANDLE}, "me")
    compute_group.only_own(owner.m, "new", set(), "me")
    with pytest.raises(BridgeError) as refused:
        compute_group.only_own(owner.m, "blue", {OTHER}, "me")
    assert refused.value.code == "lease_group_foreign"
    owner.member()
    with pytest.raises(BridgeError):
        compute_group.only_own(owner.m, "team", {HANDLE}, "me")
    report = lifecycle.projection(owner.m.home, HANDLE, owner.m.record(HANDLE))
    assert mcp_compute.compact(report, 0, http=True)["group"] == {"name": "blue", "state": "ready"}


def test_two_sessions_that_start_at_the_same_time_do_not_come_into_one_group(owner):
    """The machine of the other session is on its way: it has no key yet, so it is in no list."""
    row = owner.member()
    row["compute"]["group"] = {"name": "team", "since": time.time(), "by": "somebody"}
    for state in ("starting", "running"):
        row["state"] = state
        with pytest.raises(BridgeError):
            compute_group.only_own(owner.m, "team", set(), "me")
        compute_group.only_own(owner.m, "team", set(), "somebody")
    # Both looked before either was in a record. The first one has the name.
    for later, code in ((1, 1), (-1, 0)):
        mine = owner.m.record(HANDLE)
        mine["compute"]["group"] = {"name": "team", "since": time.time() + later, "by": "me"}
        owner.m._store(HANDLE, mine)
        row["compute"]["group"]["since"] = time.time()
        out, found = owner.run("group", "dev", "--join", "team")
        assert found == code and (owner.note() is None) == bool(code), out
        assert not code or out["reason"] == "lease_group_foreign"


def test_a_later_list_of_another_command_is_no_failure(owner, monkeypatch):
    owner.run("group", "dev", "--join", "team")
    owner.member()

    def later(*args):
        row = owner.m.record(HANDLE)
        row["compute"]["group"]["revision"] += 1
        owner.m._store(HANDLE, row)
        return json.dumps({"older": 9})

    monkeypatch.setattr(compute_group, "send", later)
    compute_group.attempt(compute_group.sync, owner.m, HANDLE)
    assert not owner.note()["failed"]
    monkeypatch.setattr(compute_group, "send", lambda *args: json.dumps({"older": 9}))
    with pytest.raises(BridgeError):
        compute_group.attempt(compute_group.sync, owner.m, HANDLE)


def test_the_list_of_the_owner(owner):
    assert "No group" in compute_group.table(owner.run("group")[0])
    owner.run("group", "dev", "--join", "team")
    report, code = owner.run("group")
    assert code == 0 and [one["machine"] for one in report["members"]] == ["dev"]
    assert compute_group.table(report) == "dev (current): In the group team."
    assert owner.run("group", "other")[0]["members"] == []


def test_the_list_says_that_a_machine_came_back_with_an_empty_disk(owner):
    owner.run("group", "dev", "--join", "team")
    row = owner.m.record(HANDLE)
    row["compute"]["workspace_id"] = "ab" * 16
    row["compute"]["replaced"] = {"reason": "new_disk", "changed": ["workspace"]}
    owner.m._store(HANDLE, row)
    report = owner.run("group")[0]
    assert report["members"][0]["state"] == "new disk"
    text = compute_group.table(report)
    assert (
        "It is out of the group team. NEW DISK: everything that was on it is gone" in text
        and "tries it again" not in text
    )


def test_a_guest_reads_the_list_from_a_private_file_of_its_container(monkeypatch):
    calls = []

    def execute(ident, argv, **options):
        calls.append(argv)
        return {"exit_code": 0, "stdout": "/workspace/env-x/group-1" if argv[0] == "sh" else argv[6] + "\n[]\n"}

    written = {}
    service = SimpleNamespace(execute=execute, write_file=lambda ident, path, data: written.update({path: data}))
    monkeypatch.setattr(compute_guest, "local", lambda *a: None)
    member = {"generation": OTHER, "guest_options": {}, "uml_identity": {"host_key": host_key("guest")}}
    row = {"environment_id": "env", "compute": member}
    said = compute_group.send(
        SimpleNamespace(service=service), OTHER, row, {"pairs": {"box2": {"token": "secret-of-it"}}}
    )
    assert said.strip() == "[]" and list(written) == ["/workspace/env-x/group-1"]
    assert calls[0][4:6] == [f"/workspace/{OTHER}", f"{session.LEASE_DIR}/{OTHER}"]
    program = calls[1][3]  # It opens the file, deletes it, and gives it to the ssh into the guest.
    compile(program, "direct", "exec")
    assert program.index("os.dup2(f,0)") < program.index("os.execv(") and "secret-of-it" not in str(calls)


@pytest.mark.skipif(__import__("sys").platform != "linux", reason="The group door runs on Linux")
def test_group_close_reports_its_configured_capacity(monkeypatch, capsys):
    from unittest.mock import MagicMock
    from dot_bridge import group_door

    monkeypatch.setattr(group_door, "stored", lambda _: {"peer": {"expires": time.time() + 10}})
    monkeypatch.setattr(group_door, "way_in", lambda *args: [])
    monkeypatch.setattr(group_door.signal, "signal", lambda *args: None)
    monkeypatch.setattr(group_door, "first_byte", lambda *args: b"")
    child = MagicMock(returncode=0)
    child.wait.return_value = 0
    child.stderr.read.return_value = b""
    monkeypatch.setattr(group_door.subprocess, "Popen", lambda *args, **kwargs: child)
    group_door.dial("peer")
    assert f"{group_door.CONNECTIONS} connections" in capsys.readouterr().err


@pytest.mark.skipif(__import__("sys").platform != "linux", reason="The group door runs on Linux")
@pytest.mark.parametrize("duration", [0.25, 60])
@pytest.mark.parametrize("status", [69, 74])
def test_a_cut_session_is_an_error_and_is_not_repeated(monkeypatch, capsys, duration, status):
    """podnet v0.4.0-beta.31 to beta.32 end with 69 for a session that was cut, and beta.34 with 74."""
    import io
    from dot_bridge import group_door

    clock, started = [100.0], []

    class Session(contextlib.nullcontext):
        stdin = io.BytesIO()
        returncode, stderr = None, io.BytesIO(b"podnet: the session was cut\n")

        def __init__(self, *args, **kwargs):
            super().__init__()
            started.append(args)

        def wait(self, timeout=None):
            self.returncode = status
            return status

    monkeypatch.setattr(group_door, "stored", lambda _: {"peer": {"expires": time.time() + 10}})
    monkeypatch.setattr(group_door, "way_in", lambda *args: [])
    monkeypatch.setattr(group_door.signal, "signal", lambda *args: None)

    def answer(*args):
        clock[0] += duration
        return b""

    monkeypatch.setattr(group_door, "first_byte", answer)
    monkeypatch.setattr(group_door.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(group_door.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr(group_door.os, "dup2", lambda *args: None)
    monkeypatch.setattr(group_door.subprocess, "Popen", Session)
    assert group_door.dial("peer") == 69 and len(started) == 1
    said = capsys.readouterr().err
    assert said.startswith("Cut or failed: the connection to peer over the relay") and "session was cut" in said
    assert "command may have run" in said and "before repeating" in said


def test_leave_retries_a_local_cleanup_failure(owner, monkeypatch):
    from pathlib import Path

    assert owner.run("group", "dev", "--join", "team")[1] == 0
    pair = owner.m.home / f".dot_bridge/compute-ssh/{HANDLE}.dbr/group-pair"
    original = Path.unlink

    def read_only(path, *args, **kwargs):
        if path == pair:
            raise PermissionError("read-only directory")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", read_only)
        result, code = owner.run("group", "dev", "--leave")
    assert code == 1 and result["reason"] == "lease_group_leaving"
    assert owner.note()["leaving"] and pair.exists()
    assert owner.run("group", "dev", "--leave")[1] == 0
    assert not pair.exists() and owner.note() is None


def test_old_reply_leaves_current_group_operational(owner):
    assert owner.run("group", "dev", "--join", "first")[1] == 0
    old = json.dumps(owner.machine.says)
    assert owner.run("group", "dev", "--leave")[1] == 0
    assert owner.run("group", "dev", "--join", "second")[1] == 0
    compute_group.heard(owner.m, HANDLE, old, "first")
    assert owner.machine.list is not None
    assert owner.note()["name"] == "second"


@pytest.mark.skipif(__import__("sys").platform != "linux", reason="the group helper runs on Linux")
@pytest.mark.parametrize("help_exit", [0, 64])
def test_the_group_dials_once_with_the_installed_routers_options(tmp_path, monkeypatch, help_exit):
    from dot_bridge import group_door

    program = tmp_path / "podnet"
    program.write_text(f"#!/bin/sh\n[ \"$*\" = 'relay connect --wait 0 --help' ] || exit 1\nexit {help_exit}\n")
    program.chmod(0o700)
    monkeypatch.setattr(group_door, "PODNET", program)
    command = group_door.way_in({"name": "pair"}, tmp_path / "token")
    assert command[:4] == [str(program), "relay", "connect", "pair"]
    assert ("--wait" in command) == (help_exit == 0)
    assert "--resume" in command


@pytest.mark.skipif(__import__("sys").platform != "linux", reason="the group helper runs on Linux")
def test_a_cut_router_download_keeps_the_last_working_group(tmp_path, monkeypatch):
    import hashlib
    from dot_bridge import group_door

    monkeypatch.setattr(group_door, "TOP", tmp_path)
    monkeypatch.setattr(group_door, "alone", contextlib.nullcontext)
    binary = tmp_path / "podnet"
    binary.write_bytes(b"previous router")
    monkeypatch.setattr(group_door, "PODNET", binary)
    monkeypatch.setattr(group_door, "ssh_config", lambda text: None)
    previous = {"revision": "1", "name": "old", "pairs": "{}", "proxy": "{}", "authorized_keys": "old access"}
    for name, value in previous.items():
        (tmp_path / name).write_text(value)

    def cut(argv, **options):
        from pathlib import Path

        Path(argv[argv.index("-o") + 1]).write_bytes(b"cut")

    monkeypatch.setattr(group_door.subprocess, "run", cut)
    spec = dict(
        revision=2,
        name="new",
        pairs={},
        ssh_config="",
        authorized_keys="",
        known_hosts="",
        podnet={"sha256": hashlib.sha256(b"complete").hexdigest(), "sources": ["unused"]},
    )
    with pytest.raises(OSError, match="podnet"):
        group_door.apply(spec)
    assert {name: (tmp_path / name).read_text() for name in previous} == previous
    assert binary.read_bytes() == b"previous router" and not binary.with_suffix(".new").exists()


@pytest.mark.skipif(__import__("sys").platform != "linux", reason="the group helper runs on Linux")
def test_published_pairs_need_no_parser_process_at_login(tmp_path, monkeypatch):
    import hashlib
    from dot_bridge import group_door

    program = tmp_path / "podnet"
    program.write_bytes(b"router")
    monkeypatch.setattr(group_door, "TOP", tmp_path)
    monkeypatch.setattr(group_door, "PODNET", program)
    monkeypatch.setattr(group_door, "alone", contextlib.nullcontext)
    monkeypatch.setattr(group_door, "ssh_config", lambda text: None)
    monkeypatch.setattr(group_door, "state", lambda: {})
    probes = []

    def help_result(*args, **kwargs):
        probes.append(1)
        return SimpleNamespace(returncode=0 if program.read_bytes() == b"router" else 64)

    monkeypatch.setattr(group_door.subprocess, "run", help_result)
    group_door.apply(
        dict(
            revision=2,
            name="example",
            authorized_keys="",
            known_hosts="",
            ssh_config="",
            pairs={"peer": {"name": "pair", "token": "fixture"}},
            podnet={"sha256": hashlib.sha256(program.read_bytes()).hexdigest(), "sources": []},
        )
    )
    pair = group_door.stored("pairs")["peer"]
    probes.clear()
    for _ in range(2):
        assert "--wait" in group_door.way_in(pair, tmp_path / "token")
    assert probes == []
    # A replacement between group updates needs its own capability check.
    program.write_bytes(b"previous router")
    assert "--wait" not in group_door.way_in(pair, tmp_path / "token")
    assert probes == [1]


def test_group_keeps_both_ways_private(owner):
    token = "layer-ways1+\n" + "private_second-line" * 250
    owner.machine.says = answer("dev", token=token)
    out, code = owner.run("group", "dev", "--join", "team")
    assert code == 0
    assert compute_group.pair_of(owner.m.home, HANDLE)["token"] == token
    assert owner.machine.list["pairs"]["dev"]["token"] == token
    assert "private_second" not in json.dumps([out, owner.machine.calls, owner.m.record(HANDLE)])


@pytest.mark.skipif(__import__("sys").platform != "linux", reason="the group helper runs on Linux")
def test_missing_operator_file_names_the_group_update(monkeypatch, capsys):
    import io
    from dot_bridge import group_door

    monkeypatch.setattr(group_door, "stored", lambda _: {"peer": {"expires": time.time() + 10}})
    monkeypatch.setattr(group_door, "way_in", lambda *args: [])
    monkeypatch.setattr(group_door.signal, "signal", lambda *args: None)
    monkeypatch.setattr(group_door, "first_byte", lambda *args: b"")
    from unittest.mock import MagicMock

    child = MagicMock(stderr=io.BytesIO(b"private-path"))
    child.wait.return_value = 66
    monkeypatch.setattr(group_door.subprocess, "Popen", lambda *a, **kw: child)
    assert group_door.dial("peer") == 66
    said = capsys.readouterr().err
    assert "token file" in said and "group" in said and "private-path" not in said


def test_login_pair_is_checked_and_kept_private(owner):
    token = "layer-ways1+\n" + "private-second-line" * 30
    login = {"name": "p-login-relay", "token": "private-login-token"}
    owner.machine.says = answer("dev", token=token, login=login)
    out, code = owner.run("group", "dev", "--join", "team")
    assert code == 0
    assert owner.machine.list["pairs"]["dev"]["login"] == login
    assert login["token"] not in json.dumps([out, owner.machine.calls, owner.m.record(HANDLE)])
    for bad in (dict(login, name="--help"), dict(login, token=token)):
        with pytest.raises(BridgeError):
            compute_group.checked(answer("dev", token=token, login=bad))


@pytest.mark.skipif(__import__("sys").platform != "linux", reason="group helper runs on Linux")
@pytest.mark.parametrize("reply", [False, True])
def test_group_retry_never_reads_caller_before_answer(tmp_path, reply):
    import subprocess, sys

    # A refused helper tries to take a byte. Only the answering attempt may get any input.
    program = """
import os,sys
from pathlib import Path
log=Path(sys.argv[1])
if not log.exists():
    if int(sys.argv[2]):
        os.write(1,b'S')
    import select
    log.write_bytes(os.read(0,1) if select.select([0],[],[],0)[0] else b'')
    sys.exit(75)
os.write(1,b'R')
os.write(1,sys.stdin.buffer.read())
"""
    start = """
import sys,time
from dot_bridge import group_door as door
door.environment=lambda:None
door.stored=lambda _: {'peer':{'expires':time.time()+60}}
door.way_in=lambda *a:[sys.executable,'-c',*sys.argv[1:]]
sys.exit(door.dial('peer'))
"""
    log = tmp_path / "seen"
    proc = subprocess.run(
        [sys.executable, "-c", start, program, str(log), str(int(reply))],
        input=b"payload",
        capture_output=True,
        timeout=20,
    )
    if reply:
        assert (proc.returncode, proc.stdout) == (75, b"S")
    else:
        assert log.read_bytes() == b""
        assert (proc.returncode, proc.stdout) == (0, b"Rpayload"), proc.stderr


@pytest.mark.skipif(__import__("sys").platform != "linux", reason="group helper runs on Linux")
def test_every_attempt_gets_the_ssh_identification_before_the_server_speaks(tmp_path):
    """scp, rsync and a group without a login pair: no extra round trip, and a busy door costs no byte."""
    import subprocess, sys

    program = """
import os,select,sys
from pathlib import Path
log=Path(sys.argv[1])
got=b''
while not got.endswith(b'\\n') and select.select([0],[],[],10)[0] and (byte:=os.read(0,1)):
    got+=byte
before=log.read_bytes() if log.exists() else b''
log.write_bytes(before+got)
if not before:
    sys.exit(75)
os.write(1,b'R')
os.write(1,sys.stdin.buffer.read())
"""
    start = """
import sys,time
from dot_bridge import group_door as door
door.environment=lambda:None
door.stored=lambda _: {'peer':{'expires':time.time()+60}}
door.way_in=lambda *a:[sys.executable,'-c',*sys.argv[1:]]
sys.exit(door.dial('peer'))
"""
    banner = b"SSH-2.0-client\r\n"
    proc = subprocess.run(
        [sys.executable, "-c", start, program, str(tmp_path / "seen")],
        input=banner + b"key exchange",
        capture_output=True,
        timeout=60,
    )
    assert (proc.returncode, proc.stdout) == (0, b"Rkey exchange"), proc.stderr
    assert (tmp_path / "seen").read_bytes() == banner * 2


@pytest.mark.skipif(__import__("sys").platform != "linux", reason="group helper runs on Linux")
def test_group_retry_budget_includes_backoff(monkeypatch):
    from unittest.mock import MagicMock
    from dot_bridge import group_door

    clock = [0]
    monkeypatch.setattr(group_door.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(group_door.time, "sleep", lambda delay: clock.__setitem__(0, group_door.TRY_S))
    monkeypatch.setattr(group_door, "stored", lambda _: {"peer": {"expires": time.time() + 60}})
    monkeypatch.setattr(group_door, "way_in", lambda *a: [])
    monkeypatch.setattr(group_door.signal, "signal", lambda *a: None)
    monkeypatch.setattr(group_door, "first_byte", lambda *a: b"")
    launch = MagicMock()
    launch.return_value.wait.return_value = 75
    launch.return_value.stderr.read.return_value = b"busy"
    monkeypatch.setattr(group_door.subprocess, "Popen", launch)
    assert group_door.dial("peer") == 75
    launch.assert_called_once()
    assert clock[0] == group_door.TRY_S


@pytest.mark.skipif(sys.platform != "linux", reason="The group programs run on Linux")
@pytest.mark.parametrize("first", ["old", "new"])
def test_interrupted_group_program_update_keeps_a_usable_door(tmp_path, first):
    import subprocess
    import history

    names = ("share_door.py", "group_door.py")
    old = history.unpack(tmp_path / "old", "dot-bridge-v0.2.4", *["src/dot_bridge/" + name for name in names])
    releases = {
        "old": {name: (old / "src/dot_bridge" / name).read_text(encoding="utf-8") for name in names},
        "new": compute_group.programs(),
    }
    for name, source in releases[first].items():
        (tmp_path / name).write_text(source, encoding="utf-8")
    following = releases["new" if first == "old" else "old"]
    for name, source in following.items():
        if name == "group_door.py":
            break
        (tmp_path / name).write_text(source, encoding="utf-8")
    (tmp_path / "runs").write_text("999999999-1")
    command = "import group_door as g; from pathlib import Path; g.TOP=Path.cwd(); assert g.running() is None"
    subprocess.run([sys.executable, "-B", "-c", command], cwd=tmp_path, check=True)
