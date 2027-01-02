# SPDX-License-Identifier: 0BSD
import json
import os
from types import SimpleNamespace

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_top import facts

from dot_bridge import cloud_slots, owned_compute, worker_plane
from dot_bridge.container_lock import ContainerLock, compute_root, _hash
from dot_bridge.env_access import Environments
from dot_bridge.sessions import _atomic_write_json

KEY = "a" * 64
SESSION = "v2-" + "b" * 48


def reserve(home, asb=None):
    lock = ContainerLock.compute(compute_root(home, asb))
    held = lock.acquire(client="managed", session=SESSION, worker=KEY)
    registry = worker_plane.WorkerRegistry(home / ".dot_bridge/workers")
    _atomic_write_json(
        registry.root / "managed-owner.json",
        dict(
            account=lock.dir.parent.name,
            worker=KEY,
            session=SESSION,
            owner="c" * 32,
            host=_hash(lock.host),
            pid=os.getpid(),
            process_start="previous",
        ),
    )
    return lock, held, registry


def test_delete_identifies_owner(tmp_path):
    lock, held, _ = reserve(tmp_path)
    reason = cloud_slots._in_use(
        Environments(tmp_path, None, None), lock.dir.parent, tmp_path, dict(id="cfg", name="test")
    )
    for value in (KEY[:12], "profile current", held["acquired_at"], "dead", "dot_bridge compute list --json"):
        assert value in reason
    assert SESSION not in reason
    rows = owned_compute.inventory(tmp_path, None, None, offline=True)["resources"]
    item = next(r for r in rows if r["kind"] == "slot" and r["name"] == "account")
    assert item["owner_liveness"] == "dead" and item["acquired_at"] == held["acquired_at"]


def registered(home, asb=None):
    slot, held, registry = reserve(home, asb)
    registry.update(
        KEY,
        lambda _: dict(
            compute_account=slot.dir.parent.name,
            compute_owner=SESSION,
            status="idle",
            thread_id="thread",
            stop_environment_id="gone",
            environment={"mode": "managed"},
        ),
    )
    return slot, held, registry


def later(monkeypatch, seconds=3600):
    """The next look of a listing is due."""
    from dot_bridge import reservations

    now = reservations.time.time() + seconds
    clock = SimpleNamespace(time=lambda: now, monotonic=reservations.time.monotonic)
    monkeypatch.setattr(reservations, "time", clock)


@pytest.mark.parametrize("answer", ["running", "stopped", "error"])
def test_repeated_listings_ask_once_while_the_answer_is_the_same(tmp_path, monkeypatch, answer):
    from dot_bridge.env_access import doctor_environments
    from dot_bridge.reservations import command
    from dot_bridge.errors import BridgeError

    slot, held, _ = registered(tmp_path)
    calls = []

    def status(self, env, **kw):
        calls.append(env)
        if answer == "error":
            raise BridgeError("The service did not answer.", code="timeout")
        return {"phase": answer}

    monkeypatch.setattr(worker_plane.EnvService, "status", status)
    asb = SimpleNamespace(read_thread=lambda _: {}, unary=lambda *a, **kw: {"data": {"values": []}})
    for _ in range(3):
        owned_compute.inventory(tmp_path, None, asb)
        doctor_environments(tmp_path, None, asb)
    assert calls == ["gone"] and slot.holder() == held
    command(Environments(tmp_path, None, asb))
    assert calls == ["gone"] * 2  # A person who asks for the reservations gets the answer of now.
    later(monkeypatch)
    for _ in range(3):
        owned_compute.inventory(tmp_path, None, asb)
    assert calls == ["gone"] * 3


def test_list_releases_only_deleted(tmp_path, monkeypatch, caplog):
    slot, held, registry = registered(tmp_path)
    monkeypatch.setattr(worker_plane.EnvService, "status", lambda *a, **kw: {"phase": "running"})
    owned_compute.inventory(tmp_path, None, object())
    assert slot.holder() == held
    monkeypatch.setattr(worker_plane.EnvService, "status", lambda *a, **kw: {"phase": "deleted"})
    owned_compute.inventory(tmp_path, None, None, offline=True)
    assert slot.holder() == held
    later(monkeypatch)
    owned_compute.inventory(tmp_path, None, object())
    assert not slot.holder() and registry.load()[KEY]["compute_released"]
    assert caplog.text.count("Released reservation") == 1


def test_confirm_exact_receipt(tmp_path):
    from dot_bridge.reservations import command

    slot, held, registry = registered(tmp_path)
    manager = Environments(tmp_path, None, None)
    report, code = command(manager)
    ref = report["reservations"][0]["ref"]
    assert code == 0 and SESSION not in str(report)
    assert command(manager, ref)[1] == 11 and slot.holder() == held
    slot._write(slot.path, dict(held, since=0))
    assert command(manager, ref, yes=True)[1] == 1 and slot.holder()
    slot._write(slot.path, held)
    assert command(manager, ref, yes=True)[1] == 0 and not slot.holder()
    assert registry.load()[KEY]["status"] == "lost"


def test_two_processes_release_once(tmp_path):
    import subprocess
    import sys

    slot, _, registry = registered(tmp_path)
    code = """
from pathlib import Path
from dot_bridge.container_lock import compute_root
from dot_bridge.reservations import claims, Timeout
from dot_bridge.env_access import Environments
home=Path.home()
claim=next(claims(Environments(home,None,None),compute_root(home,None)))
print("ready",flush=True)
input()
try:
    print(claim.release("operator confirmed"))
except Timeout:
    print(False)
"""
    with (
        subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as a,
        subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as b,
    ):
        for process in (a, b):
            assert process.stdout.readline().strip() == "ready"
        for process in (a, b):
            process.stdin.write("\n")
            process.stdin.flush()
        assert sorted(process.communicate(timeout=30)[0].strip() for process in (a, b)) == ["False", "True"]
    assert not slot.holder() and registry.load()[KEY]["compute_released"]


def test_cut_between_commit_and_unlink(tmp_path, monkeypatch):
    from dot_bridge.reservations import command

    slot, held, _ = registered(tmp_path)
    manager = Environments(tmp_path, None, None)
    ref = command(manager)[0]["reservations"][0]["ref"]

    def cut(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(ContainerLock, "release", cut)
        with pytest.raises(KeyboardInterrupt):
            command(manager, ref, yes=True)
    assert slot.holder() == held
    owned_compute.inventory(tmp_path, None, None)
    assert not slot.holder()


def test_previous_account_manual_only(tmp_path, monkeypatch):
    from dot_bridge.reservations import command

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    identity = SimpleNamespace(account_id="before", claims=SimpleNamespace(chatgpt_user_id="first"))
    asb = SimpleNamespace(auth=SimpleNamespace(read=lambda **kw: identity))
    slot, held, _ = registered(tmp_path, asb)
    identity.account_id = "after"
    identity.claims.chatgpt_user_id = "second"
    manager = Environments(tmp_path, None, asb)
    monkeypatch.setattr(manager.service, "status", lambda *a, **kw: (_ for _ in ()).throw(AssertionError()))
    report, code = command(manager)
    (item,) = report["reservations"]
    assert code == 0 and item["account_changed"] and slot.holder() == held
    assert command(manager, item["ref"], yes=True)[1] == 0 and slot.holder() is None


def test_doctor_releases_deleted_lease(tmp_path, monkeypatch):
    from dot_bridge.env_access import doctor_environments

    manager = Environments(tmp_path, None, object())
    handle = "env-" + "c" * 32
    root = compute_root(tmp_path, manager.asb)
    slot = ContainerLock.compute(root, "cfg")
    slot.acquire(client="env", session=handle, worker=handle)
    manager._save(
        {
            handle: dict(
                account=root.name,
                mode="draft",
                environment_config_id="cfg",
                environment_id="gone",
                state="running",
                created=1.0,
            )
        }
    )
    monkeypatch.setattr(worker_plane.EnvService, "status", lambda *a, **kw: {"phase": "deleted"})
    doctor_environments(tmp_path, None, manager.asb)
    assert not slot.holder() and manager.record(handle) is None


def test_account_change_names_leftovers_without_remote_lookup(tmp_path):
    from dot_bridge import compute_machine, mcp_compute
    from dot_bridge.env_access import doctor_environments

    calls = []
    identity = SimpleNamespace(account_id="earlier")
    asb = SimpleNamespace(auth=SimpleNamespace(read=lambda **kw: identity), read_thread=calls.append)
    slot, held, _ = registered(tmp_path, asb)
    identity.account_id = "different"
    report = owned_compute.inventory(tmp_path, None, asb)
    (item,) = report["previous_reservations"]
    assert item["holder"]["handle"] == KEY[:12] and item["acquired_at"] == held["acquired_at"]
    assert not calls and slot.holder() == held
    assert KEY[:12] in compute_machine.table(report)
    assert doctor_environments(tmp_path, None, asb)["previous_reservations"] == [item]
    for http in (False, True):
        view = mcp_compute._listing(report, 0, verbose=False, http=http, owned=set(), scope_stdio=True)
        assert view.get("previous_reservations", []) == ([] if http else [item])


def test_dead_registered_worker_admission(tmp_path, monkeypatch):
    slot, held, registry = registered(tmp_path)
    asb = object()

    def busy():
        return worker_plane.managed_reservation_status(tmp_path, None, asb, registry.load(), registry=registry)

    monkeypatch.setattr(worker_plane.EnvService, "status", lambda *a, **kw: {"phase": "running"})
    assert busy()["owner_liveness"] == "dead" and held == slot.holder()
    monkeypatch.setattr(worker_plane.EnvService, "status", lambda *a, **kw: {"phase": "deleted"})
    assert busy() is None and not slot.holder()


def test_dead_session_draft_admission(tmp_path, monkeypatch):
    manager = Environments(tmp_path, None, object())
    handle = "env-" + "c" * 32
    root = compute_root(tmp_path, manager.asb)
    slot = ContainerLock.compute(root, "cfg")
    slot.acquire(client="env", session=handle, worker=handle)
    manager._save(
        {
            handle: dict(
                account=root.name,
                mode="draft",
                environment_config_id="cfg",
                environment_id="gone",
                state="running",
                created=1.0,
                owner="absent",
            )
        }
    )
    manager._hold_owner(handle)
    manager.release_owner()
    # A process that dies leaves its lock file. An orderly release takes it away on Windows.
    (manager.path.parent / (handle + ".owner")).touch()
    monkeypatch.setattr(worker_plane.EnvService, "status", lambda *a, **kw: {"phase": "deleted"})
    successor = "env-" + "d" * 32
    manager._claim(None, successor, dict(mode="draft", account=root.name, state="starting"), root, ["cfg"])
    assert slot.owns(successor) and manager.record(handle) is None


def test_cli_review_previous_sign_in(tmp_path, monkeypatch, capsys):
    from contextlib import nullcontext
    from test_fix34_h3b import invoke
    from dot_bridge import cli

    identity = SimpleNamespace(account_id="first")
    asb = SimpleNamespace(auth=SimpleNamespace(read=lambda **kw: identity))
    slot, held, _ = registered(tmp_path, asb)
    identity.account_id = "second"
    monkeypatch.setattr(cli, "AsbClient", lambda *a, **kw: nullcontext(asb))
    monkeypatch.setattr(cli, "DotsBackendClient", lambda *a, **kw: nullcontext(None))
    args = [tmp_path, capsys, "compute", "reservations"]
    code, report = invoke(*args)
    assert code == 0
    ref = report["reservations"][0]["ref"]
    args.extend(["--release", ref])
    code, report = invoke(*args)
    assert code == 11 and report["next_call"].endswith("--yes") and slot.holder() == held
    code, report = invoke(*args, "--yes")
    assert code == 0 and report["state"] == "released" and not slot.holder()


def test_resume_old_account_release_without_new_service_probe(tmp_path, monkeypatch):
    from dot_bridge.reservations import command

    identity = SimpleNamespace(account_id="earlier")
    asb = SimpleNamespace(auth=SimpleNamespace(read=lambda **kw: identity))
    slot, held, _ = registered(tmp_path, asb)
    identity.account_id = "different"
    manager = Environments(tmp_path, None, asb)
    ref = command(manager)[0]["reservations"][0]["ref"]

    def cut(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(ContainerLock, "release", cut)
        with pytest.raises(KeyboardInterrupt):
            command(manager, ref, yes=True)
    assert slot.holder() == held
    assert command(manager, ref, yes=True)[1] == 0 and not slot.holder()


def test_atomic_claim_refusal_has_inspection_step(tmp_path):
    from dot_bridge.errors import CloudEnvBusyError

    slot, held, _ = registered(tmp_path)
    with pytest.raises(CloudEnvBusyError) as refused:
        slot.acquire(client="env", worker="other", session="other")
    text = str(refused.value)
    assert KEY[:12] in text and "owner process dead" in text
    assert held["acquired_at"] in text and "dot_bridge compute list --json" in text


def test_copied_owner_record_cannot_release(tmp_path, monkeypatch):
    import json
    from dot_bridge.reservations import reconcile

    slot, held, registry = registered(tmp_path)
    proof = registry.root / "managed-owner.json"
    _atomic_write_json(proof, dict(json.loads(proof.read_bytes()), host="another host"))
    manager = Environments(tmp_path, None, object())
    monkeypatch.setattr(manager.service, "status", lambda *a, **kw: {"phase": "deleted"})
    reconcile(manager, slot.dir.parent)
    assert slot.holder() == held


def test_starting_worker_cannot_release(tmp_path, monkeypatch):
    from dot_bridge.reservations import reconcile

    slot, held, registry = registered(tmp_path)
    registry.update(KEY, lambda row: dict(row, status="starting"))
    manager = Environments(tmp_path, None, object())
    monkeypatch.setattr(manager.service, "status", lambda *a, **kw: {"phase": "deleted"})
    reconcile(manager, slot.dir.parent)
    assert slot.holder() == held


def test_account_or_holder_changed_during_observation(tmp_path, monkeypatch):
    from dot_bridge.reservations import reconcile

    identity = SimpleNamespace(account_id="initial")
    asb = SimpleNamespace(auth=SimpleNamespace(read=lambda **kw: identity))
    slot, held, _ = registered(tmp_path, asb)
    manager = Environments(tmp_path, None, asb)
    root = compute_root(tmp_path, asb)

    def changed_account(*args, **kwargs):
        identity.account_id = "different"
        return {"phase": "deleted"}

    monkeypatch.setattr(manager.service, "status", changed_account)
    reconcile(manager, root)
    assert slot.holder() == held

    identity.account_id = "initial"
    next_holder = dict(held, worker="d" * 64)

    def changed_holder(*args, **kwargs):
        slot._write(slot.path, next_holder)
        return {"phase": "deleted"}

    monkeypatch.setattr(manager.service, "status", changed_holder)
    reconcile(manager, root)
    assert slot.holder() == next_holder


def unreadable_rows():
    """A lease of 0.1.x without the field `mode`, which each release wrote, and other damage of the same file."""
    old = dict(account="offline", environment_config_id="other", environment_id="e", state="running", created=1.0)
    yield "no mode", old
    yield "unknown mode", dict(old, mode="later")
    yield "no object", ["damaged"]
    yield "compute is no object", dict(old, mode="draft", compute="damaged")
    yield "configuration is a number", dict(old, mode="draft", environment_config_id=7)
    yield "earlier account and a number", dict(old, mode="draft", account="e" * 64, environment_config_id=7)


@pytest.mark.parametrize("damaged", [pytest.param(row, id=name) for name, row in unreadable_rows()])
def test_an_unreadable_record_breaks_no_list_and_hides_no_other(tmp_path, monkeypatch, damaged):
    from dot_bridge.reservations import command, reconcile

    manager = Environments(tmp_path, None, SimpleNamespace(read_thread=lambda _: {}))
    handle, other = "env-" + "c" * 32, "env-" + "d" * 32
    root = compute_root(tmp_path, manager.asb)
    row = dict(account=root.name, mode="draft", environment_config_id="cfg", environment_id="gone", state="running")
    slot, second = ContainerLock.compute(root, "cfg"), ContainerLock.compute(root, "other")
    slot.acquire(client="env", session=handle, worker=handle)
    second.acquire(client="env", session=other, worker=other)
    manager._save({other: damaged, handle: dict(row, created=1.0)})
    monkeypatch.setattr(worker_plane.EnvService, "status", lambda *a, **kw: {"phase": "running"})
    report = owned_compute.inventory(tmp_path, None, manager.asb)
    assert handle in {item["name"] for item in report["resources"]}
    shown, code = command(manager)
    assert code == 0 and [item["holder"]["handle"] for item in shown["reservations"]] == [handle]
    if isinstance(damaged, list) or damaged.get("mode") != "draft" or "compute" in damaged:
        assert list(shown["errors"]) == ["lease " + other]
    monkeypatch.setattr(worker_plane.EnvService, "status", lambda *a, **kw: {"phase": "deleted"})
    reconcile(manager, root)
    assert not slot.holder() and second.holder()["worker"] == other


def test_a_row_without_a_mode_is_passed_over(tmp_path):
    """A caller can hand over rows that nobody checked."""
    from dot_bridge.reservations import claims

    manager = Environments(tmp_path, None, None)
    handle = "env-" + "c" * 32
    root = compute_root(tmp_path, None)
    ContainerLock.compute(root, "cfg").acquire(client="env", session=handle, worker=handle)
    row = dict(account=root.name, environment_config_id="cfg", state="running")
    assert list(claims(manager, root, leases={handle: row})) == []


def test_the_account_is_looked_up_at_each_call(tmp_path, monkeypatch):
    """The module is loaded late. It kept what container_lock held at that moment, for the life of the process."""
    from dot_bridge import container_lock, reservations

    slot, _, _ = registered(tmp_path)
    monkeypatch.setattr(container_lock, "compute_root", lambda home, asb: home / "another")
    assert reservations.command(Environments(tmp_path, None, None))[0]["reservations"] == []
    monkeypatch.undo()
    assert len(reservations.command(Environments(tmp_path, None, None))[0]["reservations"]) == 1
    assert slot.holder()


@pytest.mark.parametrize("view, asked", [("doctor", 1), ("configuration list", 0)])
def test_nothing_asks_twice_about_a_lease(tmp_path, monkeypatch, view, asked):
    from dot_bridge.env_access import doctor_environments

    asb = SimpleNamespace(unary=lambda *a, **kw: {"data": {"values": []}})
    manager = Environments(tmp_path, None, asb)
    root, rows = compute_root(tmp_path, asb), {}
    for letter, extra in (("c", {}), ("d", dict(guarded=True)), ("e", dict(state="cleanup_pending"))):
        handle, config = "env-" + letter * 32, "config-" + letter
        ContainerLock.compute(root, config).acquire(client="env", session=handle, worker=handle)
        rows[handle] = dict(
            dict(account=root.name, mode="draft", state="running", created=1.0),
            environment_config_id=config,
            environment_id="container-" + letter,
            **{k: v for k, v in extra.items() if k != "state"},
        )
        rows[handle].update(extra)
    manager._save(rows)
    calls = []
    monkeypatch.setattr(
        worker_plane.EnvService, "status", lambda self, env, **kw: calls.append(env) or {"phase": "running"}
    )
    if view == "doctor":
        doctor_environments(tmp_path, None, asb)
    else:
        owned_compute.inventory(tmp_path, None, asb, configurations_only=True)
    assert all(calls.count("container-" + letter) <= asked for letter in "cde"), calls


def test_a_listing_of_configurations_finishes_a_release_without_a_request(tmp_path, monkeypatch):
    from dot_bridge.reservations import reconcile

    slot, held, _ = registered(tmp_path)
    manager = Environments(tmp_path, None, object())
    monkeypatch.setattr(worker_plane.EnvService, "status", lambda *a, **kw: pytest.fail("asked the service"))
    reconcile(manager, slot.dir.parent, ask=False)
    assert slot.holder() == held


def test_a_damaged_value_costs_only_its_own_lease(lease, capsys):  # noqa: F811
    """`compute list` ended with the bare name of the missing key, for all leases of the profile."""
    from dot_bridge import cli

    m, other = lease.m, "env-" + "2" * 32
    row = facts(m)
    damaged = json.loads(json.dumps(row))
    damaged["compute"].update(alias="damaged", generation=other)
    del damaged["compute"]["machine"]["disk_used_bytes"]
    m._store(other, damaged)
    for words in ([], ["--json"]):
        code = cli.main(["--codex-home", str(m.home), "compute", "list", "--offline", *words])
        said = capsys.readouterr()
        assert code == 1 and "dev" in said.out
    report = json.loads(said.out)
    rows = {r["name"]: r for r in report["resources"] if r["kind"] == "lease"}
    assert rows[HANDLE]["compute"]["name"] == "dev" and "compute" not in rows[other]
    assert "could not be read" in rows[other]["reason"] and "record " + other in report["errors"]
