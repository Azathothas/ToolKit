"""`compute grow`: a guest gets a larger disk while it runs, and nothing else can happen to its disk."""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_top import facts, reasons
from test_lease_locks import live  # noqa: F401

from dot_bridge import cli, compute_admission, compute_grow, compute_guest, compute_machine, env_access, mcp_compute
from dot_bridge import compute_session as session
from dot_bridge.errors import BridgeError

GB = 10**9


@pytest.fixture(autouse=True)
def one_profile(monkeypatch):
    monkeypatch.setattr("dot_bridge.slot_holders._profiles", lambda: {})


@pytest.fixture
def guest(live, monkeypatch, capsys):  # noqa: F811
    """A guest with a disk of 53 GB, of which 45 are written, in a container with 60 GB left."""
    row = facts(live.m, disk_bytes=52 * GB, disk_used_bytes=45 * GB, disk_free_bytes=7 * GB, grows=True)
    row["compute"].update(guest_options={}, uml_identity={"name": "x"}, guest_engine="inproc")
    row["compute"]["machine"].update(host_free_bytes=60 * GB, image_bytes=53 * GB, image_used_bytes=45 * GB)
    live.m._store(HANDLE, row)
    state = SimpleNamespace(
        m=live.m, image=53 * GB, written=45 * GB, free=60 * GB, fs=52 * GB, check=0, takes=True, proven=0, calls=[]
    )

    def execute(manager, sampled, argv, timeout, **options):
        """The same decision as EXTEND, whose real run is tested on Linux below."""
        assert argv[3] == compute_grow.EXTEND and argv[4] == HANDLE
        want, spare = int(argv[5]), int(argv[6])
        before, most = state.image, max(state.image, state.written + state.free - spare)
        state.calls.append("extend")
        answer = "smaller" if want < before else "same" if want == before else "no_room" if want > most else "longer"
        state.image = want if answer == "longer" else before
        return json.dumps(dict(answer=answer, before=before, bytes=state.image, most=most))

    def direct(manager, sampled, argv, **options):
        if compute_machine.OBSERVE in argv:  # Behind the one line that gives /workspace to the user.
            argv = argv[-4:]
        if argv[2] == compute_grow.CHECK:
            state.calls.append("check")
            return {"exit_code": state.check, "stdout": f"{state.fs // 4096} 4096\n", "stderr": ""}
        if argv[2] == compute_grow.TAKE:
            state.calls.append("take")
            state.fs = state.image * 98 // 100 if state.takes else state.fs
            return {"exit_code": 0, "stdout": f"{state.fs}\n"}
        assert argv[3] == compute_machine.OBSERVE
        seen = dict(cpus=4, memory_bytes=24 * 2**30, disk_bytes=state.fs, disk_used_bytes=45 * GB, processes=90)
        seen.update(disk_free_bytes=state.fs - 45 * GB, process_limit=32_768, kernel="7.4", portal=False, grows=True)
        return {"exit_code": 0, "stdout": json.dumps(seen)}

    def proof(*args, **options):
        state.proven += 1

    monkeypatch.setattr(compute_guest, "execute", execute)
    monkeypatch.setattr(compute_guest, "direct", direct)
    monkeypatch.setattr(compute_guest, "seen", lambda *a, **k: {})
    monkeypatch.setattr(compute_grow, "proof", proof)
    monkeypatch.setattr(env_access, "Environments", lambda *a: live.m)

    def run(*argv):
        code = cli.main(["--codex-home", str(live.m.home), "compute", "grow", *argv, "--json"])
        return json.loads(capsys.readouterr().out), code

    state.run = run
    return state


@pytest.mark.parametrize("size", ["80", "80g", "80GB"])
def test_a_running_guest_gets_a_larger_disk_and_ls_shows_it_at_once(guest, size):
    assert "compute grow dev 78 makes it larger" in reasons(guest.m)["disk_high"]
    out, code = guest.run("dev", size)
    assert code == 0 and out["reason"] == "lease_disk_grown" and guest.proven == 1, out
    assert guest.calls == ["check", "extend", "take"]
    disk = out["disk"]
    assert (disk["before_bytes"], disk["bytes"], disk["most_bytes"]) == (53 * GB, 80 * GB, 103 * GB)
    assert disk["file_system_bytes"] > 78 * GB and "Nothing was restarted" in out["detail"]
    assert out["machine"]["disk_used_percent"] < 60 and "disk_high" not in reasons(guest.m)


def test_the_same_size_again_changes_nothing_and_finishes_what_was_interrupted(guest):
    assert guest.run("dev", "80")[1] == 0
    out, code = guest.run("dev", "80")
    assert code == 0 and out["reason"] == "lease_disk_unchanged" and guest.image == 80 * GB
    guest.fs = 52 * GB  # the first command ended after the file was longer
    out, code = guest.run("dev", "80")
    assert code == 0 and out["reason"] == "lease_disk_grown" and guest.fs > 78 * GB


def test_a_disk_never_gets_smaller(guest):
    out, code = guest.run("dev", "40")
    assert code == 1 and (out["state"], out["reason"]) == ("refused", "lease_disk_smaller")
    assert guest.image == 53 * GB and guest.calls == ["check", "extend"] and "Nothing was changed" in out["detail"]


def test_a_size_without_room_in_the_container_names_the_largest_one(guest):
    out, code = guest.run("dev", "200")
    assert code == 1 and out["reason"] == "lease_disk_no_room" and "at most 103 GB" in out["detail"], out
    assert guest.image == 53 * GB and out["next_argv"][-3:] == ["grow", HANDLE, "103"]
    assert mcp_compute.next_call(out["next_argv"]) == {
        "tool": "compute_extend",
        "arguments": {"lease": HANDLE, "disk": "103"},
    }
    guest.free = 0
    out, code = guest.run("dev", "80")
    assert code == 1 and "at most 53 GB" in out["detail"] and out["next_argv"][-2:] != ["grow", HANDLE]


@pytest.mark.parametrize("check", [compute_grow.OLD_IMAGE, compute_grow.OLD_KERNEL])
def test_an_older_guest_is_refused_with_the_way_out_before_anything_changes(guest, check):
    guest.check = check
    out, code = guest.run("dev", "80")
    assert code == 1 and (out["state"], out["reason"]) == ("refused", "lease_disk_fixed"), out
    assert guest.calls == ["check"] and guest.image == 53 * GB
    assert "compute up NEW --size 8v32g80d" in out["detail"] and "compute down dev" in out["detail"]
    assert ("--at-restart" in out["detail"]) == (check == compute_grow.OLD_KERNEL)


def test_an_older_kernel_takes_the_disk_at_its_next_start(guest):
    from dot_bridge.msys_paths import bridge_command

    guest.check = compute_grow.OLD_KERNEL
    out, code = guest.run("dev", "80", "--at-restart")
    assert code == 0 and (out["state"], out["reason"]) == ("pending", "lease_disk_at_restart"), out
    assert guest.image == 80 * GB and guest.calls == ["check", "extend"]
    assert out["next_argv"][-3:] == ["guest", "restart", HANDLE] and "Login waits for admission." in out["detail"]
    assert bridge_command(out["next_argv"]) in out["detail"]
    assert "--resume" not in out["detail"]
    guest.check, guest.calls[:] = compute_grow.OLD_IMAGE, []
    out, code = guest.run("dev", "90", "--at-restart")  # An older image would never take it.
    assert code == 1 and out["reason"] == "lease_disk_fixed" and guest.image == 80 * GB


def test_a_guest_that_does_not_take_the_room_is_not_a_success(guest):
    guest.takes = False
    out, code = guest.run("dev", "80")
    assert code == 1 and (out["state"], out["reason"]) == ("pending", "lease_disk_not_taken")
    assert "still has 52.0 GB" in out["detail"] and out["next_argv"][-3:] == ["grow", HANDLE, "80"]


@pytest.mark.parametrize("size", ["", "0", "-5", "+20", "1.5", "80T", "abc", "80;x"])
def test_a_wrong_size_asks_nobody(guest, size):
    out, code = compute_grow.grow(guest.m, "dev", size)
    assert code == 1 and out["reason"] == "invalid_input" and not guest.calls and not guest.proven


def test_a_plain_machine_says_whose_disk_it_is(guest):
    row = guest.m.record(HANDLE)
    row["compute"].pop("guest_options")
    guest.m._store(HANDLE, row)
    out, code = guest.run("dev", "80")
    assert code == 1 and out["reason"] == "lease_disk_fixed" and not guest.calls
    assert "has no guest" in out["detail"] and "--size 8v32g80d" in out["detail"]


def test_a_replaced_guest_is_not_touched(guest, monkeypatch):
    replaced = session.Replaced("The UML guest identity changed.", code="environment_replaced", details={})
    monkeypatch.setattr(compute_guest, "seen", lambda *a, **k: (_ for _ in ()).throw(replaced))
    out, code = guest.run("dev", "80")
    assert code == 1 and out["reason"] == "environment_replaced" and not guest.calls


def test_a_guest_whose_admission_failed_can_still_get_room(guest):
    """A full disk can be what keeps it from its admission."""
    row = guest.m.record(HANDLE)
    row["compute"]["admission"] = "incomplete"
    guest.m._store(HANDLE, row)
    assert guest.run("dev", "80")[1] == 0


def test_the_growth_goes_on_beside_other_work_on_the_lease(guest):
    from test_lease_locks import soon, work_lock_elsewhere

    with work_lock_elsewhere(guest.m.home, "output copy"):
        out, code = soon(lambda: compute_grow.grow(guest.m, "dev", "80"))
    assert code == 0 and out["reason"] == "lease_disk_grown"


def test_the_tool_for_agents_grows_the_disk_too(guest, monkeypatch):
    from test_mcp_compute import call, server

    monkeypatch.setattr(mcp_compute, "environments", lambda *a: guest.m)
    d = server(guest.m.home)
    try:
        out, failed = call(d, "compute_extend", lease="dev", disk="80")
        assert not failed and out["reason"] == "lease_disk_grown" and out["disk"]["bytes"] == 80 * GB
        out, failed = call(d, "compute_extend", lease="dev", disk="500")
        assert failed and out["next"]["arguments"] == {"lease": HANDLE, "disk": "103"}
        assert call(d, "compute_extend", lease="dev", disk="80", ttl="1h")[1]
    finally:
        d.close()


def test_the_first_answer_names_the_disk_and_how_to_grow_it(guest):
    out = dict(handle=HANDLE, name="dev", route_chosen="portal", ssh_argv=["x"], expires_at="t", advice=[])
    out["allocation"] = {"disk_bytes": 53 * GB}
    assert compute_admission.ready_line(out).endswith("note: The guest has a disk of 53 GB.")
    line = compute_admission.ready_line({**out, "machine": {"disk_can_grow_to_bytes": 103 * GB}})
    assert "compute grow dev SIZE makes it larger while it runs, up to 103 GB" in line
    old = {"preferred": "inproc", "selected": "smp"}
    assert "grow" not in compute_admission.ready_line({**out, "allocation": {}, "engine_fallback": old})


def test_the_ready_answer_names_the_disk_of_today(guest):
    row = guest.m.record(HANDLE)
    row["compute"]["guest_allocation"] = {"disk_bytes": 30 * GB}  # The size of the first start. compute grow gave more.
    assert compute_admission.derive(guest.m, HANDLE, row)["allocation"]["disk_bytes"] == 53 * GB


# --- the programs themselves --------------------------------------------------------------------------------

linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="The programs run on Linux")


@pytest.fixture
def container(tmp_path):
    """A lease folder with a real file with holes for the disk."""
    root = tmp_path / HANDLE
    (root / "vm").mkdir(parents=True)
    image = root / "vm/root.ext4"
    with image.open("wb") as f:
        f.write(b"first")
        f.seek(300 * 2**20 - 4)
        f.write(b"last")
    program = compute_grow.EXTEND.replace('"/workspace"', repr(str(tmp_path)))

    def extend(want, spare=0):
        done = subprocess.run(
            [sys.executable, "-IB", "-c", program, HANDLE, str(want), str(spare)], capture_output=True, text=True
        )
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    def whole():
        with image.open("rb") as f:
            first = f.read(5)
            f.seek(300 * 2**20 - 4)
            return first == b"first" and f.read(4) == b"last"

    return SimpleNamespace(image=image, extend=extend, whole=whole)


@linux
def test_the_file_only_ever_gets_longer(container):
    size = 300 * 2**20
    seen = container.extend(2 * size)
    assert (seen["answer"], seen["before"], seen["bytes"]) == ("longer", size, 2 * size)
    assert container.image.stat().st_blocks * 512 < 2**20  # still a file with holes
    for want, answer in ((2 * size, "same"), (2 * size + 1, "same"), (size, "smaller"), (1, "smaller")):
        assert container.extend(want)["answer"] == answer
        assert container.image.stat().st_size == 2 * size
    assert container.whole()


@linux
def test_the_room_that_the_container_has_is_the_limit(container):
    room = os.statvfs(container.image.parent)
    free = room.f_bavail * room.f_frsize
    seen = container.extend(free + 2**32)
    assert seen["answer"] == "no_room" and container.image.stat().st_size == 300 * 2**20
    assert abs(seen["most"] - free) < 2**30
    spared = container.extend(free - 2**28, spare=2**32)
    assert spared["answer"] == "no_room" and abs(seen["most"] - spared["most"] - 2**32) < 2**30


@linux
def test_many_at_once_leave_the_largest(container):
    sizes = [(300 + 50 * n) * 2**20 for n in range(1, 13)]
    with ThreadPoolExecutor(12) as pool:
        answers = list(pool.map(container.extend, sizes))
    assert container.image.stat().st_size == max(sizes) and container.whole()
    assert {a["answer"] for a in answers} <= {"longer", "smaller"}


@linux
def test_a_link_in_place_of_the_disk_is_refused(container):
    real = container.image.with_name("other")
    container.image.rename(real)
    container.image.symlink_to(real)
    with pytest.raises(AssertionError):
        container.extend(2**30)
    assert real.stat().st_size == 300 * 2**20


@linux
@pytest.mark.parametrize("right", [True, False])
def test_the_scripts_for_the_guest(tmp_path, right):
    """With the right to it the file system takes the room at once. Without it the image does so by itself."""
    tools, seed = tmp_path / "bin", tmp_path / "vm-seed"
    tools.mkdir()
    (tmp_path / "block/ubda").mkdir(parents=True)
    (tmp_path / "blocks").write_text("1000 4096\n")
    for name, body in {
        "sleep": f'echo "$1" >> "{tmp_path}/polls"; echo "2000 4096" > "{tmp_path}/blocks"',
        "findmnt": "echo /dev/ubda",
        "stat": f"cat {tmp_path}/blocks",
        "sudo": 'shift; exec "$@"' if right else "exit 1",
    }.items():
        (tools / name).write_text(f"#!/bin/sh\n{body}\n")
        (tools / name).chmod(0o755)
    env = {**os.environ, "PATH": f"{tools}:{os.environ['PATH']}"}

    def run(script, *argv):
        script = script.replace("/usr/lib/podos/vm-seed", str(seed)).replace("/sys/class/block", f"{tmp_path}/block")
        return subprocess.run(["sh", "-c", script, "_", *argv], capture_output=True, text=True, env=env)

    assert run(compute_grow.CHECK).returncode == compute_grow.OLD_IMAGE
    seed.write_text(f'#!/bin/sh\n[ "$1" = grow ] && echo "2000 4096" > {tmp_path}/blocks\n')
    seed.chmod(0o755)
    assert run(compute_grow.CHECK).returncode == compute_grow.OLD_KERNEL
    (tmp_path / "block/ubda/rescan").touch()
    found = run(compute_grow.CHECK)
    assert (found.returncode, found.stdout.split()) == (0, ["1000", "4096"])
    polls = tmp_path / "polls"
    polls.touch()
    done = run(compute_grow.TAKE, str(2000 * 4096), "30")
    assert (done.returncode, done.stdout.split()) == (0, [str(2000 * 4096)])
    assert polls.read_text().splitlines() == ([] if right else ["1"])
    polls.write_text("")
    assert run(compute_grow.TAKE, str(3000 * 4096), "1").stdout.split()[-1] == str(2000 * 4096)
    assert polls.read_text().splitlines() == ["1"]


def test_a_lost_answer_is_told_as_what_it_is(guest, monkeypatch):
    busy = BridgeError("The UML guest is busy.", code="cloud_env_busy")
    monkeypatch.setattr(compute_guest, "execute", lambda *a, **k: (_ for _ in ()).throw(busy))
    out, code = guest.run("dev", "80")
    assert code == 1 and out["reason"] == "cloud_env_busy" and out["error_class"] == "transient"
