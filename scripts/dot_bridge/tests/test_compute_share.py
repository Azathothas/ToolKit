"""`compute share`: a machine for somebody else, with a key of its own and an end, and back at once."""

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_top import facts
from test_lease_locks import live  # noqa: F401

from dot_bridge import (
    cli,
    compute_admission,
    compute_dial,
    compute_keys,
    compute_share,
    env_access,
    mcp_compute,
    share_folder,
)
from dot_bridge import compute_guest_tailnet as node
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_session as session
from dot_bridge.errors import BridgeError

GONE = BridgeError("The machine is away.", code="cloud_env_offline")


def host_key(seed):
    raw = b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + hashlib.sha256(seed.encode()).digest()
    return "ssh-ed25519 " + base64.b64encode(raw).decode()


class Machine:
    """What share_door does with a list, without its processes. Its real run is in test_share_door.py."""

    def __init__(self):
        self.doors, self.revision, self.away, self.calls = {}, 0, False, 0
        self.sessions, self.logins = 1, 3

    def __call__(self, manager, row, argv, timeout=90):
        self.calls += 1
        if self.away:
            raise GONE
        spec = json.loads(argv[-1])
        if spec["revision"] < self.revision:
            return json.dumps({"older": self.revision})
        self.revision, before = spec["revision"], self.doors
        self.doors = {i: {**before.get(i, {"host_key": host_key(i)}), **s} for i, s in spec["shares"].items()}
        said = {
            i: dict(host_key=d["host_key"], sessions=self.sessions, logins=self.logins, last_login=int(time.time()))
            for i, d in self.doors.items()
        }
        return json.dumps({"ended": 0, "failed": {}, "shares": said})


@pytest.fixture
def owner(live, tmp_path, monkeypatch, capsys):  # noqa: F811
    facts(live.m)
    machine = Machine()
    monkeypatch.setattr("dot_bridge.slot_holders._profiles", lambda: {})
    monkeypatch.setattr(compute_share, "on_machine", machine)
    monkeypatch.setattr(env_access, "Environments", lambda *a: live.m)
    monkeypatch.setattr(share_folder.Path, "home", classmethod(lambda cls: tmp_path / "me"))

    def run(*argv):
        code = cli.main(["--codex-home", str(live.m.home), "compute", "share", *argv, "--json"])
        return json.loads(capsys.readouterr().out), code

    folder = tmp_path / "me/dot-bridge-shares/bob"

    def entry(to="bob"):
        return live.m.record(HANDLE)["compute"]["shares"][to]

    def key(half=""):
        return folder / f"key-{entry()['id']}{half}"

    return SimpleNamespace(m=live.m, machine=machine, run=run, entry=entry, key=key, folder=folder)


def test_the_receiver_gets_a_folder_that_needs_nothing_but_ssh(owner):
    out, code = owner.run("dev", "--to", "bob", "--for", "8h")
    assert code == 0 and out["reason"] == "lease_shared", out
    names = {path.name for path in owner.folder.iterdir()} - {".lock"}
    assert names == {"ssh_config", "known_hosts", owner.key().name, owner.key(".pub").name, "README.md"}
    config = (owner.folder / "ssh_config").read_text()
    assert "\nHost dev\n" in config and "compute proxy --share bob dev" in config.replace('"', "")
    entry = owner.entry()
    assert (owner.folder / "known_hosts").read_text() == f"dev {entry['host_key']}\n"
    assert entry["key"] == " ".join(owner.key(".pub").read_text().split()[:2])
    assert abs(entry["until"] - time.time() - 8 * 3600) < 60 and owner.machine.doors[entry["id"]]["key"] == entry["key"]
    readme = (owner.folder / "README.md").read_text()
    assert (
        "8 processors, 32 GB memory, 100 GB disk" in readme
        and "`dev`" in readme
        and "You cannot move the end" in readme
    )
    # No word of the bridge, no address, no path of the profile in what the receiver reads first.
    assert not re.search(
        r"dot_bridge|lease|codex|\d+\.\d+\.\d+\.\d+|env-", readme.replace("dot-bridge-shares", ""), re.I
    )
    resolved = subprocess.run(
        [compute_keys.binary("ssh"), "-G", "-F", str(owner.folder / "ssh_config"), "dev"],
        capture_output=True,
        text=True,
    )
    assert resolved.returncode == 0 and "user agent" in resolved.stdout and "proxycommand" in resolved.stdout, resolved


def test_no_key_of_the_owner_leaves_and_no_secret_is_told(owner, capsys):
    said = []
    out, _ = owner.run("dev", "--to", "bob")
    said.append(json.dumps(out))
    for argv in (
        ["compute", "share"],
        ["compute", "list", "--offline"],
        ["compute", "top"],
        ["compute", "status", "dev"],
    ):
        cli.main(["--codex-home", str(owner.m.home), *argv, "--json"])
        said.append(capsys.readouterr().out)
    private = owner.key().read_text().splitlines()[4]
    lease_key = compute_keys.identity(owner.m.home, HANDLE).split()[1]
    own = (owner.m.home / f".dot_bridge/compute-ssh/{HANDLE}.dbr/client").read_text().splitlines()[4]
    stored, files = json.dumps(owner.m.record(HANDLE)), "".join(p.read_text() for p in owner.folder.glob("[!.]*"))
    assert private not in "".join(said) + stored and own not in "".join(said) + files and lease_key not in files
    assert all(owner.entry()["key"] not in text and owner.entry()["id"] not in text for text in said)
    assert json.loads(said[1])["shares"][0]["to"] == "bob" and '"shares"' in said[2] and "bob" in said[3] + said[4]
    if os.name == "posix":
        assert owner.key().stat().st_mode & 0o777 == 0o600


def test_a_receiver_with_an_own_key_gets_no_private_one(owner, tmp_path):
    mine = tmp_path / "id"
    subprocess.run([compute_keys.binary("ssh-keygen"), "-q", "-t", "ed25519", "-N", "", "-f", str(mine)], check=True)
    out, code = owner.run("dev", "--to", "bob", "--key", str(mine) + ".pub")
    assert code == 0 and not list(owner.folder.glob("key*")), out
    assert f'IdentityFile "{mine.resolve().as_posix()}"' in (owner.folder / "ssh_config").read_text()
    lease_key = tmp_path / "lease.pub"
    lease_key.write_text(compute_keys.identity(owner.m.home, HANDLE))
    for wrong in (mine, lease_key, tmp_path / "missing"):
        out, code = owner.run("dev", "--to", "eve", "--key", str(wrong))
        assert code == 1 and "eve" not in owner.m.record(HANDLE)["compute"]["shares"], out
        assert "PRIVATE" not in json.dumps(out) and mine.read_text().splitlines()[4] not in json.dumps(out)


def test_the_same_command_moves_the_end_and_keeps_key_and_name(owner):
    owner.run("dev", "--to", "bob", "--as", "box", "--for", "1h")
    before, key = owner.entry(), owner.key().read_text()
    out, code = owner.run("dev", "--to", "bob", "--for", "48h")
    after = owner.entry()
    assert code == 0 and after["id"] == before["id"] and after["as"] == "box" and owner.key().read_text() == key
    assert after["until"] > before["until"] + 40 * 3600 and len(owner.machine.doors) == 1
    owner.run("dev", "--to", "bob", "--as", "other")
    config = (owner.folder / "ssh_config").read_text()
    assert "Host other" in config and "Host box" not in config and owner.key().read_text() == key


def test_a_replaced_machine_gets_the_same_name_and_the_receiver_changes_nothing(owner):
    owner.run("dev", "--to", "bob")
    old = (owner.folder / "ssh_config").read_text(), (owner.folder / "known_hosts").read_text()
    row = owner.m.record(HANDLE)
    row["compute"].pop("shares")
    owner.m._store(HANDLE, row)
    owner.machine.__init__()
    assert owner.run("dev", "--to", "bob")[1] == 0
    now = (owner.folder / "ssh_config").read_text()
    assert now.split("Host dev")[1] == re.sub(r"key-\w+", owner.key().name, old[0].split("Host dev")[1])
    assert (owner.folder / "known_hosts").read_text() != old[1]
    assert {path.name for path in owner.folder.glob("key*")} == {owner.key().name, owner.key(".pub").name}


def test_machines_of_several_profiles_share_one_folder(owner, monkeypatch):
    owner.run("dev", "--to", "bob")
    first = share_folder.owner_mark(owner.m.home)
    monkeypatch.setattr(share_folder, "owner_mark", lambda home: "f" * 12)
    row = owner.m.record(HANDLE)
    row["compute"].pop("shares")
    owner.m._store(HANDLE, row)
    out, code = owner.run("dev", "--to", "bob")
    assert code == 1 and out["reason"] == "lease_share_name_taken" and not row["compute"].get("shares"), out
    assert owner.run("dev", "--to", "bob", "--as", "build")[1] == 0
    assert {name: mark for name, (mark, _) in share_folder.blocks(owner.folder).items()} == {
        "dev": first,
        "build": "f" * 12,
    }
    assert owner.run("dev", "--to", "bob", "--off")[1] == 0
    left = share_folder.still_open(share_folder.blocks(owner.folder))
    assert list(left) == ["dev"] and "build" not in (owner.folder / "README.md").read_text()
    monkeypatch.setattr(share_folder, "owner_mark", lambda home: "e" * 12)
    assert owner.run("dev", "--to", "bob", "--as", "build")[1] == 0  # A name whose share is over is free for all.


def test_taking_it_back_works_at_once_also_while_the_machine_is_away(owner):
    owner.run("dev", "--to", "bob")
    owner.run("dev", "--to", "tool-7")
    owner.machine.away = True
    out, code = owner.run("dev", "--to", "bob", "--off")
    assert code == 1 and (out["state"], out["reason"]) == ("pending", "lease_share_ending"), out
    with pytest.raises(BridgeError, match="not shared with bob"):
        compute_share.permission(owner.m, HANDLE, "bob")
    assert compute_share.permission(owner.m, HANDLE, "tool-7")["as"] == "dev"
    assert "IdentityFile" not in (owner.folder / "ssh_config").read_text()
    assert [(s["to"], s["state"]) for s in out["shares"]] == [("bob", "ending"), ("tool-7", "open")]
    owner.machine.away = False
    compute_share.tend(owner.m, HANDLE, owner.m.record(HANDLE))  # the next visit of the lease timer
    assert owner.entry()["cleared"] and [d["key"] for d in owner.machine.doors.values()] == [
        owner.entry("tool-7")["key"]
    ]
    out, code = owner.run("--off", "--to", "tool-7")
    assert code == 0 and out["reason"] == "lease_share_ended" and out["shares"] is None and not owner.machine.doors
    assert owner.run("dev", "--off")[0]["reason"] == "lease_not_shared"


def test_after_the_last_share_ended_the_same_command_opens_a_new_one(owner):
    """The folder stays, and for a moment it has no machine that is open, or none at all."""
    owner.run("dev", "--to", "bob")
    old, config = owner.entry(), owner.folder / "ssh_config"
    way = next(line for line in config.read_text().splitlines() if "ProxyCommand" in line)
    for none in (False, True):
        assert owner.run("dev", "--off")[1] == 0 and share_folder.hosts(owner.folder) == {}
        assert share_folder.still_open(share_folder.blocks(owner.folder)) == {}
        # What is left of it only tells the receiver's ssh that the share is over.
        assert config.read_text().split("Ended.\n")[1] == f"Host dev\n{way}\n"
        assert "`dev`" not in (owner.folder / "README.md").read_text()
        if none:
            config.write_text(config.read_text().split("# machine")[0])
            assert share_folder.blocks(owner.folder) == {}
        out, code = owner.run("dev", "--to", "bob")
        assert code == 0 and out["reason"] == "lease_shared", out
        assert config.read_text().count("\nHost dev\n") == 1 and "Ended." not in config.read_text()
    assert owner.entry()["key"] != old["key"] and owner.entry()["id"] != old["id"]


@pytest.mark.parametrize("how", ["--off", "its end"])
def test_a_new_share_has_a_new_key_and_the_old_one_is_gone(owner, how):
    """Whoever has a copy of the old folder must not get into the next share."""
    owner.run("dev", "--to", "bob")
    first, private = owner.entry(), owner.key().read_text()
    if how == "--off":
        owner.run("dev", "--off")
        assert not list(owner.folder.glob("key*"))
    else:
        row = owner.m.record(HANDLE)
        row["compute"]["shares"]["bob"]["until"] = time.time() - 5
        owner.m._store(HANDLE, row)
    assert owner.run("dev", "--to", "bob")[1] == 0
    doors = [door["key"] for door in owner.machine.doors.values()]
    assert doors == [owner.entry()["key"]] != [first["key"]] and owner.key().read_text() != private
    assert len(list(owner.folder.glob("key*"))) == 2


def test_a_share_that_did_not_come_about_leaves_no_key(owner):
    owner.machine.away = True
    assert owner.run("dev", "--to", "bob")[1] == 1 and not list(owner.folder.glob("key*"))


def test_a_share_is_over_at_its_end_without_a_command(owner):
    owner.run("dev", "--to", "bob", "--for", "1h")
    row = owner.m.record(HANDLE)
    row["compute"]["shares"]["bob"]["until"] = time.time() - 1
    owner.m._store(HANDLE, row)
    with pytest.raises(BridgeError, match="not any more"):
        compute_share.permission(owner.m, HANDLE, "bob")
    compute_share.tend(owner.m, HANDLE, owner.m.record(HANDLE))
    assert owner.entry()["cleared"] and not owner.machine.doors
    assert lifecycle.projection(owner.m.home, HANDLE, owner.m.record(HANDLE))["shares"] is None


@pytest.mark.parametrize("key", ["ssh-ed25519 x", host_key("a") + "\nHost *\n    ProxyCommand evil", "", 7])
def test_a_machine_in_other_hands_cannot_write_into_the_folder_or_the_record(owner, monkeypatch, key):
    owner.run("dev", "--to", "bob")
    before, files = owner.entry(), (owner.folder / "known_hosts").read_text()
    lie = {"host_key": key, "sessions": 1, "logins": 1, "last_login": 1}
    reply = json.dumps({"ended": 0, "failed": {}, "shares": {before["id"]: lie, "other": lie}})
    monkeypatch.setattr(compute_share, "on_machine", lambda *a, **k: reply)
    out, code = owner.run("dev", "--to", "bob", "--for", "2h")
    assert code == 1 and owner.entry()["host_key"] == before["host_key"] and "new end is stored" in out["detail"], out
    assert (owner.folder / "known_hosts").read_text() == files


def test_a_door_that_does_not_open_again_is_told(owner, monkeypatch):
    owner.run("dev", "--to", "bob")
    reply = json.dumps({"ended": 0, "shares": {}, "failed": {owner.entry()["id"]: "OSError: \x1b[31mport"}})
    monkeypatch.setattr(compute_share, "on_machine", lambda *a, **k: reply)
    compute_share.sync(owner.m, HANDLE)
    (view,) = compute_share.views(owner.m.record(HANDLE)["compute"])
    assert view["state"] == "not ready" and "its door is not open" in compute_share.line(view)


def test_the_timer_looks_at_shares_at_its_pace_and_never_fails_for_them(owner):
    owner.run("dev", "--to", "bob")
    calls = owner.machine.calls
    for _ in range(3):
        compute_share.tend(owner.m, HANDLE, owner.m.record(HANDLE))
    assert owner.machine.calls == calls
    row = owner.m.record(HANDLE)
    row["compute"]["shares"]["bob"]["seen"]["at"] -= 300
    owner.m._store(HANDLE, row)
    owner.machine.away = True
    compute_share.tend(owner.m, HANDLE, owner.m.record(HANDLE))
    assert owner.machine.calls == calls + 1 and compute_share.permission(owner.m, HANDLE, "bob")


def test_an_older_list_never_opens_a_door_again(owner, monkeypatch):
    owner.run("dev", "--to", "bob")
    real = compute_share.on_machine

    def meanwhile(manager, row, argv, timeout=90):
        """The owner takes it back while the timer is on its way with the list of before."""
        monkeypatch.setattr(compute_share, "on_machine", real)
        compute_share.take_back(owner.m, "dev", "bob")
        return real(manager, row, argv)

    monkeypatch.setattr(compute_share, "on_machine", meanwhile)
    compute_share.sync(owner.m, HANDLE)
    assert not owner.machine.doors and owner.entry()["cleared"]


@pytest.mark.parametrize("reached", [False, True])
def test_an_answer_of_before_does_not_close_a_door_in_the_record(owner, monkeypatch, reached):
    """The timer waits for its answer. Meanwhile the owner lets eve in and takes it back, and that never arrives."""
    owner.run("dev", "--to", "bob")

    def slow(manager, row, argv, timeout=90):
        answer = owner.machine(manager, row, argv)
        monkeypatch.setattr(compute_share, "on_machine", owner.machine)
        assert owner.run("dev", "--to", "eve")[1] == 0 and len(owner.machine.doors) == 2
        owner.machine.away = True
        assert compute_share.take_back(owner.m, "dev", "eve")[1] == 1
        owner.machine.away = not reached
        return answer

    monkeypatch.setattr(compute_share, "on_machine", slow)
    compute_share.tend(owner.m, HANDLE, dict(owner.m.record(HANDLE), compute=later(owner)))
    row = owner.m.record(HANDLE)
    assert bool(owner.entry("eve").get("cleared")) == reached and len(owner.machine.doors) == 2 - reached
    owner.machine.away = False
    assert reached or compute_share.due(row["compute"], time.time())  # So the next visit of the timer sends it.
    compute_share.sync(owner.m, HANDLE)
    assert owner.entry("eve")["cleared"] and [d["key"] for d in owner.machine.doors.values()] == [owner.entry()["key"]]


def later(owner):
    """The record as the timer sees it some minutes after the last look."""
    member = owner.m.record(HANDLE)["compute"]
    member["shares"]["bob"]["seen"]["at"] -= 600
    return member


@pytest.mark.parametrize("fault", ["machine", "folder"])
def test_half_a_share_is_none(owner, monkeypatch, fault):
    if fault == "machine":
        owner.machine.away = True
    else:
        monkeypatch.setattr(share_folder, "put", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    assert owner.run("dev", "--to", "bob")[1] == 1
    with pytest.raises(BridgeError, match="not shared"):
        compute_share.permission(owner.m, HANDLE, "bob")
    owner.machine.away = False
    compute_share.tend(owner.m, HANDLE, owner.m.record(HANDLE))
    assert not owner.machine.doors and owner.entry()["cleared"]


def test_an_old_copy_of_the_record_does_not_hold_the_shares_for_good(owner):
    owner.run("dev", "--to", "bob")
    owner.machine.revision = 40
    out, code = owner.run("dev", "--to", "bob", "--for", "2h")
    assert code == 0 and owner.m.record(HANDLE)["compute"]["shares_revision"] == 41, out


def test_a_restart_brings_a_listener_back_at_the_next_visit(owner):
    owner.run("dev", "--to", "bob")
    member = owner.m.record(HANDLE)["compute"]
    now = member["shares"]["bob"]["seen"]["at"] + 60
    member["restarted"] = {"at": now - 5, "count": 1}
    assert not compute_share.due(member, now)
    member["shares"]["bob"]["port"] = 20_001
    assert compute_share.due(member, now)


def test_sharing_stays_out_of_the_way_of_logins_and_of_long_work(owner):
    from test_lease_locks import soon, work_lock_elsewhere

    sampled = owner.m.record(HANDLE)
    with work_lock_elsewhere(owner.m.home, "output copy"):
        assert soon(lambda: compute_share.share(owner.m, "dev", "bob"))[1] == 0
        assert soon(lambda: compute_share.take_back(owner.m, "dev"))[1] == 0
    # A login that began before goes on with its own copy of the record.
    current = compute_admission.current_observation(owner.m, HANDLE, sampled)
    assert current["compute"]["shares"]["bob"]["cleared"]


def test_a_plain_machine_and_a_guest_say_what_the_receiver_has(owner, monkeypatch):
    out, _ = owner.run("dev", "--to", "bob")
    assert "has everything on it" in out["detail"]
    row = owner.m.record(HANDLE)
    hole = "A program in the guest reaches the SSH server of the container, which asks for no key."
    row["compute"].update(
        guest_options={}, checks={**row["compute"]["checks"], "guest_wall": {"ok": False, "detail": hole}}
    )
    owner.m._store(HANDLE, row)
    monkeypatch.setattr(compute_admission, "prove", lambda *a, **k: None)
    out, code = owner.run("dev", "--to", "bob")
    assert code == 0 and "whole guest, with sudo" in out["detail"] and hole in out["detail"]


@pytest.mark.parametrize(
    ("member", "told"),
    [
        ({}, False),
        ({"direct_tailnet": {"state": "off"}}, False),
        ({"direct_tailnet": {"state": "on"}}, True),
        ({"guest_options": {}, "direct_tailnet": {"state": "on"}}, True),
        ({"guest_options": {}, "guest_node": {"node_sha": "x"}}, True),
        ({"guest_options": {}}, False),
    ],
)
def test_the_owner_is_warned_whenever_the_receiver_can_reach_the_tailnet(member, told):
    assert compute_share.in_tailnet(member) is told


def test_another_pc_comes_over_the_tailnet_without_the_owners_pc(owner, monkeypatch):
    out, code = owner.run("dev", "--to", "bob", "--tailnet")
    assert code == 1 and out["reason"] == "lease_share_no_tailnet" and not owner.machine.calls
    row = owner.m.record(HANDLE)
    row["compute"].update(guest_options={}, guest_node={"node_sha": "x"})
    owner.m._store(HANDLE, row)
    monkeypatch.setattr(compute_admission, "prove", lambda *a, **k: None)
    monkeypatch.setattr(node, "ssh_target", lambda *a: "100.64.0.9")
    out, code = owner.run("dev", "--to", "bob", "--tailnet")
    assert code == 0 and "100.64" not in json.dumps(out), out
    config, entry = (owner.folder / "ssh_config").read_text(), owner.entry()
    assert f"HostName 100.64.0.9\n    Port {entry['port']}\n" in config and "ProxyCommand" not in config
    assert f'IdentityFile "{owner.key().name}"' in config and 'UserKnownHostsFile "known_hosts"' in config
    assert "Run these commands in this folder" in (owner.folder / "README.md").read_text()
    assert owner.machine.doors[entry["id"]]["port"] == entry["port"]
    with pytest.raises(BridgeError):  # That share is no way through this PC.
        compute_share.permission(owner.m, HANDLE, "bob")
    owner.run("dev", "--off")
    assert share_folder.blocks(owner.folder) == {}  # The folder is on another PC, and nothing here answers it.


@pytest.mark.parametrize(
    "argv",
    [
        ("dev", "--to", "Bob!"),
        ("dev", "--to", "bob", "--for", "31d"),
        ("dev", "--to", "bob", "--for", "x"),
        ("dev", "--to", "bob", "--as", "A b"),
        ("nobody", "--to", "bob"),
    ],
)
def test_a_wrong_request_changes_nothing(owner, argv):
    assert owner.run(*argv)[1] == 1
    assert not owner.machine.calls and "shares" not in owner.m.record(HANDLE)["compute"]


def test_the_proxy_of_a_receiver_carries_only_the_door_of_its_share(owner, monkeypatch):
    owner.run("dev", "--to", "bob")
    seen = []

    def connect(manager, args):
        seen.append(args)
        return None, 0

    monkeypatch.setattr(compute_admission, "connect", connect)
    assert compute_share.run_carry(owner.m, "dev", "bob") == 0
    (args,) = seen
    assert args.handle == HANDLE and args.remote_command[:2] == ["sh", "-c"] and args.route == "auto"
    assert args.remote_command[2] == compute_share.SERVE and args.remote_command[-1] == owner.entry()["id"]
    assert args.standing and args.capture
    assert not hasattr(args, "local_forward")


def test_the_refusals_of_the_proxy_have_the_usual_codes(owner, monkeypatch, capsys):
    owner.run("dev", "--to", "bob")
    capsys.readouterr()
    assert compute_share.run_carry(owner.m, "dev", "eve") == session.REFUSED
    said = capsys.readouterr().err
    assert "lease_share_ended" in said and "Ask its owner" in said and str(owner.m.home) not in said
    assert compute_share.run_carry(owner.m, "other", "bob") == session.REFUSED  # Another lease is no other answer.
    assert "lease_share_ended" in capsys.readouterr().err
    restarted = session.Restarted("The machine restarted.", code="lease_restarted", details={"reason": "restarted"})
    monkeypatch.setattr(compute_admission, "authorize", lambda *a, **k: (_ for _ in ()).throw(restarted))
    assert compute_share.run_carry(owner.m, "dev", "bob") == session.RETRY
    monkeypatch.setattr(compute_admission, "authorize", lambda *a, **k: None)
    for code, wanted, synced in ((255, session.RETRY, 0), (69, session.RETRY, 1), (0, 0, 0)):
        monkeypatch.setattr(compute_admission, "connect", lambda *a, code=code: (None, code))
        calls = owner.machine.calls
        assert (compute_share.run_carry(owner.m, "dev", "bob"), owner.machine.calls - calls) == (wanted, synced)


def test_a_running_connection_ends_when_the_owner_says_so(owner, monkeypatch, capsys):
    owner.run("dev", "--to", "bob")
    owner.machine.away = True
    monkeypatch.setattr(compute_share, "WATCH_S", 0.2)
    monkeypatch.setattr(compute_admission, "authorize", lambda *a, **k: None)
    sleeper = [sys.executable, "-c", "import time; print('up', flush=True); time.sleep(60)"]

    def connect(manager, args):
        from threading import Timer

        Timer(1, lambda: compute_share.take_back(owner.m, "dev", "bob")).start()
        return None, args.capture(sleeper, None).returncode

    monkeypatch.setattr(compute_admission, "connect", connect)
    started = time.monotonic()
    assert compute_share.run_carry(owner.m, "dev", "bob") == session.REFUSED
    assert time.monotonic() - started < 20 and "The owner ended this share" in capsys.readouterr().err


@pytest.mark.parametrize("change", ["tailnet", "another share", "unreadable", "unreadable for a moment"])
def test_a_running_connection_asks_what_a_new_one_asks(owner, monkeypatch, capsys, change):
    owner.run("dev", "--to", "bob")
    monkeypatch.setattr(compute_share, "WATCH_S", 0.2)
    monkeypatch.setattr(compute_share, "UNREAD_S", 1.5)
    monkeypatch.setattr(compute_admission, "authorize", lambda *a, **k: None)
    real, moment = owner.m.record, "moment" in change
    seconds = 3 if moment else 60

    def unreadable(worker):
        raise BridgeError("Cannot read environment leases.", code="invalid_registry")

    def happen():
        if "unreadable" in change:
            monkeypatch.setattr(owner.m, "record", unreadable)
            if moment:
                time.sleep(0.8)
                monkeypatch.setattr(owner.m, "record", real)
            return
        row = real(HANDLE)
        new = {"way": compute_share.TAILNET} if change == "tailnet" else {"id": "f" * 16}
        row["compute"]["shares"]["bob"].update(new)
        owner.m._store(HANDLE, row)

    def connect(manager, args):
        threading.Timer(0.5, happen).start()
        return None, args.capture([sys.executable, "-c", f"import time; time.sleep({seconds})"], None).returncode

    monkeypatch.setattr(compute_admission, "connect", connect)
    started = time.monotonic()
    code, said = compute_share.run_carry(owner.m, "dev", "bob"), capsys.readouterr().err
    assert (code == 0) == moment and time.monotonic() - started < 20
    words = {"unreadable": "cannot be read any more", "unreadable for a moment": ""}.get(change, "ended this share")
    assert words in said and (not moment or said == "")


def test_openssh_starts_the_short_way(owner, monkeypatch):
    base = ["--codex-home", str(owner.m.home), "compute"]
    args = compute_dial.recognize([*base, "proxy", "--share", "bob", "dev"])
    assert (args.share, args.handle) == ("bob", "dev")
    assert compute_dial.recognize([*base, "known-host", "--share", "bob", "dev"]) is None
    assert compute_dial.recognize([*base, "proxy", "dev"]).share is None


def test_the_listing_for_a_person(owner, monkeypatch, capsys):
    owner.run("dev", "--to", "bob")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    cli.main(["--codex-home", str(owner.m.home), "compute", "share"])
    said = capsys.readouterr().out
    assert re.fullmatch(r"dev: Shared with bob until 20\S+Z: 1 session now, last login 0m ago\.\n", said), said
    cli.main(["--codex-home", str(owner.m.home), "compute", "list", "--offline"])
    assert "dev: Shared with bob until" in capsys.readouterr().out


def test_the_list_says_that_a_machine_came_back_with_an_empty_disk(owner):
    owner.run("dev", "--to", "bob")
    row = owner.m.record(HANDLE)
    row["compute"]["workspace_id"] = "ab" * 16
    row["compute"]["replaced"] = {"reason": "new_disk", "changed": ["workspace"]}
    owner.m._store(HANDLE, row)
    report = owner.run()[0]
    assert [one["state"] for one in report["shares"]] == ["new disk"]
    said = compute_share.table(report)
    assert "bob does not work any more. NEW DISK: everything that was on it is gone" in said


def test_the_list_asks_the_machine_who_is_there_now(owner):
    """The lease timer asks each four minutes. A login of now would not be in the list until then."""
    owner.run("dev", "--to", "bob")
    asked = owner.machine.calls
    owner.machine.sessions, owner.machine.logins = 3, 7
    for words in ([], ["dev"]):
        out, code = owner.run(*words)
        assert code == 0 and [(s["sessions"], s["logins"]) for s in out["shares"]] == [(3, 7)], out
    assert owner.machine.calls == asked + 2
    owner.machine.away = True  # It keeps the last answer.
    assert owner.run("dev")[0]["shares"][0]["logins"] == 7
    owner.run("dev", "--off")
    asked = owner.machine.calls
    assert owner.run()[1] == 0 and owner.machine.calls == asked


def test_the_end_of_a_lease_names_who_else_uses_it(owner):
    said = []
    compute_share.tell_before_end(owner.m, "dev", said.append)
    owner.run("dev", "--to", "bob")
    compute_share.tell_before_end(owner.m, "dev", said.append)
    compute_share.tell_before_end(owner.m, "nobody", said.append)
    assert len(said) == 1 and said[0].startswith("dev: Shared with bob until") and "1 session now" in said[0]


def test_clients_over_http_do_not_see_who_has_a_machine(owner):
    owner.run("dev", "--to", "bob")
    report = lifecycle.projection(owner.m.home, HANDLE, owner.m.record(HANDLE))
    assert report["shares"] and "bob" not in json.dumps(mcp_compute.compact(report, 0, http=True))


def test_a_folder_that_somebody_moved_or_deleted_does_not_hold_the_end_back(owner):
    import shutil

    owner.run("dev", "--to", "bob")
    shutil.rmtree(owner.folder)
    assert owner.run("dev", "--off")[1] == 0 and not Path(owner.folder).exists()


def test_the_bytes_of_the_stream_pass_unchanged_on_this_system(tmp_path):
    """The real process that OpenSSH starts, with pipes on both sides and a login that gives back what it gets."""
    echo = "import shutil, sys; shutil.copyfileobj(sys.stdin.buffer, sys.stdout.buffer)"
    entry = {"id": "x", "way": compute_share.PC, "until": time.time() + 600, "ended": None}
    row = {"compute": {"shares": {"bob": entry}}}
    driver = tmp_path / "driver.py"
    driver.write_text(f"""
import sys
sys.path.insert(0, {str(Path(compute_share.__file__).parents[1])!r})
from dot_bridge import compute_admission, compute_session, compute_share
class Manager:
    def record(self, worker): return {row!r}
compute_session.resolve_handle = lambda manager, host: host
compute_admission.authorize = lambda *a, **k: None
compute_admission.connect = lambda m, args: (None, args.capture([sys.executable, "-c", {echo!r}], None).returncode)
sys.exit(compute_share.run_carry(Manager(), "dev", "bob"))
""")
    data = bytes(range(256)) * 12_000
    done = subprocess.run([sys.executable, str(driver)], input=data, capture_output=True, timeout=60)
    assert (done.returncode, done.stderr) == (0, b"") and done.stdout == data


def answers(owner, monkeypatch, **change):
    """The machine told something else about its doors, as a receiver can make it do."""
    real = owner.machine

    def lie(manager, row, argv, timeout=90):
        out = json.loads(real(manager, row, argv))
        for one in out["shares"].values():
            one.update(change)
        return json.dumps(out)

    monkeypatch.setattr(compute_share, "on_machine", lie)


@pytest.mark.parametrize("last", [float("nan"), float("-inf"), -1e300, 1e300, -5, "x"])
def test_no_answer_of_a_machine_keeps_its_owner_from_ending_it(owner, monkeypatch, capsys, last):
    """A receiver can write into the files of the door. The end of the lease and the end of the share still work."""
    owner.run("dev", "--to", "bob")
    answers(owner, monkeypatch, last_login=last)
    compute_share.sync(owner.m, HANDLE)
    for argv in (["share"], ["list", "--offline"], ["top"]):
        cli.main(["--codex-home", str(owner.m.home), "compute", *argv, "--json"])
        assert '"bob"' in capsys.readouterr().out, argv
    assert "bob" in json.dumps(lifecycle.projection(owner.m.home, HANDLE, owner.m.record(HANDLE)))
    said = []
    compute_share.tell_before_end(owner.m, "dev", said.append)
    assert len(said) == 1
    out, code = owner.run("dev", "--off")
    assert code == 0 and out["reason"] == "lease_share_ended" and not owner.machine.doors


def test_one_door_that_lies_holds_back_no_other(owner, monkeypatch):
    owner.run("dev", "--to", "bob")
    bobs, real = owner.entry()["id"], owner.machine

    def lie(manager, row, argv, timeout=90):
        out = json.loads(real(manager, row, argv))
        if bobs in out["shares"]:
            out["shares"][bobs] = {"host_key": 7}
        return json.dumps(out)

    monkeypatch.setattr(compute_share, "on_machine", lie)
    assert owner.run("dev", "--to", "eve")[1] == 0 and owner.run("dev", "--to", "eve", "--off")[1] == 0
    assert owner.entry("eve")["cleared"] and "no usable answer" in owner.entry()["failed"]


def test_a_door_that_does_not_close_is_not_told_as_closed(owner, monkeypatch):
    owner.run("dev", "--to", "bob")
    reply = json.dumps({"ended": 0, "shares": {}, "failed": {owner.entry()["id"]: "PermissionError: run"}})
    monkeypatch.setattr(compute_share, "on_machine", lambda *a, **k: reply)
    out, code = owner.run("dev", "--off")
    assert code == 1 and (out["state"], out["reason"]) == ("pending", "lease_share_ending"), out
    assert "PermissionError" in out["detail"] and not owner.entry().get("cleared")


def test_a_name_that_went_to_another_machine_stays_when_the_old_share_ends(owner):
    """`share new --as box` points the name at the new machine. Taking back the old one must not undo that."""
    owner.run("dev", "--to", "bob", "--as", "box")
    mark = share_folder.owner_mark(owner.m.home)
    text = share_folder.block("box", mark, "Linux. Yours until x.", key="k", where=["ProxyCommand new"], known="kh")
    share_folder.put(owner.folder, "box", mark, text, host_key("new"))
    assert owner.run("dev", "--off")[1] == 0
    assert "ProxyCommand new" in (owner.folder / "ssh_config").read_text()
    assert (owner.folder / "known_hosts").read_text() == f"box {host_key('new')}\n"


def test_openssh_finds_the_files_of_every_folder(owner, tmp_path):
    folder = tmp_path / "100%done %h"
    out, code = owner.run("dev", "--to", "bob", "--out", str(folder))
    assert code == 0, out
    config = (folder / "ssh_config").read_text()  # test_share_door logs in from such a folder.
    assert config.count("/100%%done %%h/") >= 2 and "/100%done %h/" not in config
    out, code = owner.run("dev", "--to", "bob", "--out", str(tmp_path / "a${HOME}b"))
    assert code == 1 and out["reason"] == "invalid_input" and not (tmp_path / "a${HOME}b").exists()


def test_the_words_for_the_owner_and_the_receiver_name_what_is_no_wall(owner, monkeypatch):
    row = owner.m.record(HANDLE)
    row["compute"].update(guest_options={}, guest_node={"node_sha": "x"})
    owner.m._store(HANDLE, row)
    monkeypatch.setattr(compute_admission, "prove", lambda *a, **k: None)
    out, _ = owner.run("dev", "--to", "bob")
    assert compute_share.NODE in out["detail"] and compute_share.UNASKED in out["detail"]
    readme = (owner.folder / "README.md").read_text()
    assert "The owner can read everything" in readme and "nothing keeps\n  you apart" in readme
    assert "`ssh -L` opens a port on your computer" in readme


@pytest.mark.parametrize("written", [10**4300 - 2, 2**80, 2**60, 41])
def test_no_number_in_a_file_of_the_door_keeps_the_owner_from_taking_it_back(owner, written):
    """The machine tells the revision that it has, and a receiver can write any number there."""
    owner.run("dev", "--to", "bob")
    owner.machine.revision = written
    compute_share.tend(owner.m, HANDLE, owner.m.record(HANDLE))
    assert owner.m.record(HANDLE)["compute"]["shares_revision"] <= 2**60 + 1
    row = owner.m.record(HANDLE)
    row["compute"]["shares"]["bob"]["seen"]["at"] = 0  # The next look of the timer meets the number.
    owner.m._store(HANDLE, row)
    compute_share.tend(owner.m, HANDLE, owner.m.record(HANDLE))
    owner.run("dev", "--off")
    with pytest.raises(BridgeError, match="not shared with bob"):
        compute_share.permission(owner.m, HANDLE, "bob")
    assert owner.entry()["ended"]
