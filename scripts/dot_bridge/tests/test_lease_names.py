"""One name for a lease, plain or guest, in every command that takes a lease."""

import json
import os
import shutil
import subprocess
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_lifecycle import OTHER
from test_compute_routes import admitted_row, args_for, parse
from test_lease_locks import live  # noqa: F401
from test_lease_repair import claim  # noqa: F401

from dot_bridge import cli, owned_compute
from dot_bridge import compute_admission as admission
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_session as session
from dot_bridge.compute_calls import up
from dot_bridge.errors import BridgeError

LONG = "build-machine-of-the-second-team-for-the-nightly-runs-in-winter"


class Started(Exception):
    pass


def recorder(tmp_path, rows=None):
    requests = []

    def start(**options):
        requests.append(options["compute_request"])
        raise Started

    return SimpleNamespace(home=tmp_path, start=start, records=lambda **kw: rows or {}, requests=requests)


def named(live, name="dev"):  # noqa: F811
    row = live.m.record(HANDLE)
    row["compute"]["alias"] = name
    live.m._store(HANDLE, row)
    return row


@pytest.mark.parametrize("words", [["dev"], ["--name", "dev"], ["dev.dbr"], ["dev", "--name", "dev"]])
@pytest.mark.parametrize("kind", [["--plain"], []])
def test_up_names_a_plain_machine_like_a_guest(tmp_path, words, kind):
    args = cli._build_parser().parse_args(["compute", "up", *words, *kind])
    manager = recorder(tmp_path)
    admission.launch(manager, args)
    assert [r["alias"] for r in manager.requests] == ["dev"]
    assert ("guest_options" in manager.requests[0]) == (kind != ["--plain"])


def test_a_name_has_up_to_63_characters(tmp_path):
    assert len(LONG) == 63
    manager = recorder(tmp_path)
    up(manager, plain=True, name=LONG)
    assert manager.requests[0]["alias"] == LONG
    for bad in (LONG + "x", "Dev", "9dev", "dev-", "env-1", "a b"):
        out, code = up(manager, plain=True, name=bad)
        assert code == 1 and out["reason"] == "invalid_input" and "1 to 63 lowercase letters" in out["detail"], bad
    args = cli._build_parser().parse_args(["compute", "up", "dev", "--name", "test", "--plain"])
    out, code = admission.launch(manager, args)
    assert code == 1 and "Two names given: dev and test" in out["detail"]
    assert len(manager.requests) == 1


def test_a_taken_name_is_refused_with_its_holder_before_anything_is_allocated(live):  # noqa: F811
    named(live)
    live.m.start = lambda **options: pytest.fail("allocated")
    for plain in (True, False):
        out, code = up(live.m, plain=plain, name="dev", persistent_tailnet=False)
        assert code == 1 and out["reason"] == "compute_name_taken", out
        assert HANDLE in out["detail"] and "running, expires in" in out["detail"]
        assert out["next_argv"][-2:] == ["status", HANDLE]


@pytest.mark.parametrize("gone", [True, False], ids=["the service proves it", "the service is silent"])
def test_the_name_of_an_ended_lease_is_free_without_its_timer(live, gone):  # noqa: F811
    named(live)
    row = live.m.record(HANDLE)
    row["compute"].update(grant=time.time() - 3600, checkpoint_required=False)
    live.m._store(HANDLE, row)
    live.m.service.status.return_value = {"phase": "deleted"}
    live.m.service.status.side_effect = None if gone else ConnectionError("no route")
    live.m._stop = lambda worker, row, **options: live.m._store(worker, None) or {"state": "released"}
    live.m.start = Mock(side_effect=BridgeError("reached", code="probe"))
    out, code = up(live.m, plain=True, name="dev")
    assert code == 1 and out["reason"] == ("probe" if gone else "compute_name_taken"), out
    assert live.m.start.called == gone and (live.m.record(HANDLE) is None) == gone


def test_two_starts_at_once_cannot_take_one_name(claim, lease):  # noqa: F811
    """The check before the allocation can miss a parallel start. The one under the lock decides."""
    row = admitted_row(lease, alias="dev")
    row["environment_config_id"] = "another"
    lease.m._store(HANDLE, row)
    root = claim.slot.dir.parent
    second = json.loads(json.dumps(row))
    second.update(state="starting", create_intent=False)
    second["compute"].update(alias="dev", generation=OTHER)
    with pytest.raises(BridgeError) as refused:
        lease.m._claim(None, OTHER, second, root, ["third"])
    assert refused.value.code == "compute_name_taken" and refused.value.details["holder"] == HANDLE
    assert lease.m.record(OTHER) is None


def test_every_command_takes_the_name(live, monkeypatch):  # noqa: F811
    named(live)
    out, code = lifecycle.command(live.m, "status", "dev")
    assert code == 0 and (out["handle"], out["name"]) == (HANDLE, "dev")
    assert parse(out["ssh_argv"]).handle == "dev" and parse(out["attach_argv"]).handle == "dev"
    assert lifecycle.compute_extend(live.m, "dev", "2h")[1] == 0
    out, code = lifecycle.keep(live.m, "dev", duration="48h")
    assert code == 0 and out["name"] == "dev"
    args = args_for()
    args.handle = "dev"
    assert admission.connect(live.m, args) == (None, 0)
    assert admission.authorize(live.m, "dev.dbr", purpose="proxy")[0] == HANDLE
    assert session.known_host(live.m, "dev.dbr").startswith("dev.dbr ssh-ed25519")
    listing = owned_compute.inventory(live.m.home, live.backend, live.m.asb, offline=True)
    rows = {r["name"]: r for r in listing["resources"] if r["kind"] == "lease"}
    assert rows[HANDLE]["compute"]["name"] == "dev"
    live.m.stop = None
    monkeypatch.setattr(live.m, "_stop", lambda worker, row: {"worker": worker, "phase": "deleted"})
    out, code = lifecycle.command(live.m, "down", "dev", skip_copy=True)
    assert code == 0 and out["handle"] == HANDLE


def test_an_unknown_name_says_where_the_names_are(live):  # noqa: F811
    out, code = lifecycle.command(live.m, "status", "nobody")
    assert code == 1 and "named nobody" in out["detail"] and "compute list" in out["detail"]


def test_the_ssh_config_reaches_a_lease_that_was_named_later(live, tmp_path, capsys):  # noqa: F811
    """The user makes the config once. A name that a later `compute up` gives works with it."""
    config = tmp_path / "generated.conf"
    assert cli.main(["--codex-home", str(live.m.home), "compute", "ssh-config", "--output", str(config)]) == 0
    before = config.read_bytes()
    named(live)
    admission.publish_names(live.m)
    assert config.read_bytes() == before
    if not shutil.which("ssh"):
        pytest.skip("OpenSSH")

    def settings(ssh, host):
        return subprocess.check_output([ssh, "-G", "-F", str(config), host], text=True, stdin=subprocess.DEVNULL)

    for ssh in {shutil.which("ssh"), session.compute_keys.binary("ssh")}:  # Git's and that of Windows
        text = settings(ssh, "dev.dbr")
        keys = [line for line in text.splitlines() if line.startswith("identityfile")]
        assert len(keys) == 1 and f"{HANDLE}.dbr/client" in keys[0] and "compute proxy" in text, ssh
        text = settings(ssh, HANDLE + ".dbr")
        assert "user agent" in text.splitlines() and "compute-ssh/%n/client" in text.replace(HANDLE + ".dbr", "%n")
        assert "compute proxy" not in settings(ssh, "example.com")


def test_a_session_does_not_learn_whose_lease_holds_the_name(live):  # noqa: F811
    """An MCP session that may not see the holder gets the refusal without its handle."""
    from dot_bridge import mcp_compute

    named(live)
    out, _ = up(live.m, plain=True, name="dev")
    assert out["holder"]["handle"] == HANDLE
    dispatcher = SimpleNamespace(_team_lock=nullcontext(), _standalone={}, _stdio_owner="second")
    ctx = SimpleNamespace(http_client=("client", "1"), profile_ctx=SimpleNamespace(codex_home=live.m.home))
    dispatcher._env_owner = lambda ctx: json.dumps(["first", "session"])
    mcp_compute.scope_slot_refusal(dispatcher, ctx, live.m, out)
    assert HANDLE not in json.dumps(out) and "does not manage" in out["detail"] and out["next_argv"][-1] == "list"


def test_plain_lease_reports_an_explicit_null_guest_name(lease):  # noqa: F811
    assert lifecycle.projection(lease.m.home, HANDLE, lease.row)["guest_name"] is None


@pytest.mark.parametrize(
    ("has_drive", "has_lease", "other", "kind"),
    [
        (False, True, "./src", "lease"),
        (True, True, "./src", None),
        (True, False, "./src", None),
        (True, False, "C:/src", None),
        (False, False, "./src", None),
        (True, False, "other:/src", "local"),
    ],
)
def test_windows_copy_one_letter_destination(tmp_path, monkeypatch, has_drive, has_lease, other, kind):
    from dot_bridge import compute_copy as copy
    from dot_bridge.errors import ValidationError

    manager = recorder(tmp_path, {HANDLE: {"compute": {"alias": "a"}}} if has_lease else {})
    args = cli._build_parser().parse_args(["compute", "copy", other, "a:/workspace/x"])
    monkeypatch.setattr(copy, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(copy, "windows_drive_present", lambda letter: has_drive)
    monkeypatch.setattr(copy, "routes", lambda manager: nullcontext((None, None)))
    run = Mock(return_value=({}, 0))
    monkeypatch.setattr(copy, "one", run)
    if kind is None:
        with pytest.raises(ValidationError, match=r"a\.dbr:/workspace/x"):
            copy.command(manager, args)
    else:
        assert copy.command(manager, args)[1] == 0
        dest = run.call_args.args[0][1]
        assert dest == (
            copy.Endpoint("lease", "/workspace/x", "a.dbr")
            if kind == "lease"
            else copy.Endpoint("local", "a:/workspace/x")
        )


def test_windows_up_announces_copy_spelling_before_allocation(tmp_path, monkeypatch):
    args = cli._build_parser().parse_args(["compute", "up", "a", "--plain"])
    notes = []
    args.progress = notes.append
    manager = recorder(tmp_path)

    def start(**options):
        notes.append("allocation")
        raise Started

    manager.start = start
    # Only this module: a real Windows call of another one does not exist here.
    monkeypatch.setattr(admission, "sys", SimpleNamespace(**dict(vars(sys), platform="win32")))
    admission.launch(manager, args)
    assert any("a.dbr:/path" in note for note in notes[: notes.index("allocation")])


STARTS = """
import random, sys, time
from pathlib import Path
from dot_bridge import compute_admission, fileio
from dot_bridge.env_access import Environments
home, mine = Path(sys.argv[1]), int(sys.argv[2])
write = fileio.atomic_write_bytes
def slow(path, *args, **options):  # A busy disk between the read and the write of the names.
    if Path(path).name == "names.conf":
        time.sleep(random.uniform(0, 0.1))
    return write(path, *args, **options)
fileio.atomic_write_bytes = slow
manager = Environments(home, None, None)
def together(what):
    (home / f"{what}-{mine}").touch()
    while len(list(home.glob(what + "-*"))) < 8:
        time.sleep(0.005)
for n in range(10):
    together(f"start{n}")
    row = dict(mode="draft", state="running", created=1.0, compute={"schema": 2, "alias": f"m{mine}-{n}"})
    manager._store(f"env-{mine:016x}{n:016x}", row)
    compute_admission.publish_names(manager)
    together(f"wrote{n}")
    if f"Host m{mine}-{n}.dbr" not in (home / ".dot_bridge/compute-ssh/names.conf").read_text():
        print(f"m{mine}-{n}")  # Everybody has written, and this name is not there.
    together(f"looked{n}")
"""


def test_eight_starts_at_once_lose_no_name(tmp_path):
    """Each start stores its lease and then writes the names of all of them for ssh."""
    (tmp_path / ".dot_bridge/env").mkdir(parents=True)
    env = {**os.environ, "PYTHONPATH": str(Path(session.__file__).parents[1])}
    argv = [sys.executable, "-c", STARTS, str(tmp_path)]
    pipes = dict(stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    starts = [subprocess.Popen([*argv, str(n)], env=env, **pipes) for n in range(8)]
    said = [one.communicate(timeout=120) for one in starts]
    assert not any(one.returncode for one in starts), said
    assert not (lost := [name for out, _ in said for name in out.split()]), lost


def test_ssh_config_name_prints_one_self_contained_host(live, capsys):  # noqa: F811
    named(live)
    for name in ("dev", "dev.dbr", HANDLE):
        assert cli.main(["--codex-home", str(live.m.home), "compute", "ssh-config", name]) == 0
        config = capsys.readouterr().out
        assert [line for line in config.splitlines() if line.startswith("Host ")] == [
            "Host " + name.removesuffix(".dbr") + ".dbr"
        ]
        assert f'{HANDLE}.dbr/client"' in config and "Include " not in config
        assert "KnownHostsCommand " in config and "ProxyCommand " in config


def test_list_reads_shared_clone_notice_once_per_inventory(live, monkeypatch):  # noqa: F811
    from dot_bridge import compute_replace_plan as plan
    from copy import deepcopy

    source = named(live)
    dest = deepcopy(dict(source))
    source["compute"]["replacement_source_claim"] = "op"
    dest["compute"].update(alias="candidate", generation=OTHER, replacement_id="op", fleet="op")
    live.m._store(HANDLE, source)
    live.m._store(OTHER, dest)
    item = dict(handle=HANDLE, operation="clone", stage="copy", id="op")
    calls = []

    def lookup(folder, ident):
        calls.append(ident)
        return {"target": "dev", "sources": [item], "finished": False}, item

    monkeypatch.setattr(plan.Plan, "by_id", lookup)
    for expected in (1, 2):
        listing = owned_compute.inventory(live.m.home, live.backend, live.m.asb, offline=True)
        rows = [r["compute"] for r in listing["resources"] if r["kind"] == "lease"]
        assert len(rows) == 2 and all("compute clone dev --yes" in row["warning"] for row in rows)
        assert calls == ["op"] * expected
