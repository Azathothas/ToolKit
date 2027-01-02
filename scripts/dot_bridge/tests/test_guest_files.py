# SPDX-License-Identifier: 0BSD
"""A start uses the guest files of the program, not those of an old image."""

import hashlib
import json
import re
import socket
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import history
import pytest
from test_cloud_worker_env import FakeAsb as ConfigAsb
from test_compute_config import ready_config
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_guest_supervisor import bash, vm  # noqa: F401

from dot_bridge import cloud_worker_env as cwe
from dot_bridge import compute_guest as guest
from dot_bridge import compute_guest_bake as bake
from dot_bridge import compute_repeat, updater
from dot_bridge.errors import BridgeError
from dot_bridge.guest_kit import release_cache

linux = pytest.mark.skipif(sys.platform != "linux", reason="These programs run in the container.")
NAME = cwe.COMPUTE_CONFIG_NAME
CA = "c" * 64
KERNEL = b"the repaired kernel" * 1000
# What changed since the images of 0.2.4. The disk and one list have another address and the same digest.
ASSETS = {
    "uml-inproc-linux": KERNEL,
    "passt-linux-amd64": b"passt",
    "uml-inproc-modules.builtin.modinfo": b"modinfo",
}
OLD_KERNEL = "e50f96ed036180240d4f1870450d1ba0e632e7737bce00b6585d30c64e2a984b"  # PinnedSha256
FETCHED = ["linux", "passt", "linux.modules.builtin.modinfo"]
sha = lambda data: hashlib.sha256(data).hexdigest()  # noqa: E731
ROUTER, EARLIER_ROUTER, ROUTER_ASSET = b"podnet", b"an earlier podnet", "podnet-x86_64-unknown-linux-musl"

# In place of /usr/bin/curl: it writes what the address names, or it fails as curl does.
CURL = """#!{python}
import sys
from pathlib import Path
here=Path(__file__).parent
url,target=sys.argv[-1],sys.argv[sys.argv.index("-o")+1]
with (here/"asked").open("a") as log: log.write(url.rsplit("/",1)[1]+"\\n")
body=here/url.rsplit("/",1)[1]
if not body.is_file():
    print("curl: (22) The requested URL returned error: 404",file=sys.stderr); sys.exit(22)
Path(target).write_bytes(body.read_bytes())
"""
# In place of guest_up.py: it notes each action and the kernel line that the guest would start with.
GUEST_UP = b"""
import hashlib,json,sys
from pathlib import Path
def main(receipt):
    root=Path(__file__).parent.parent
    line=next(l for l in (root/"in/kit.pin").read_text().splitlines() if l.startswith("file=linux "))
    with (root/"actions").open("a") as log: log.write(sys.argv[1]+" "+line.split()[1]+"\\n")
    (root/"vm").mkdir(exist_ok=True); (root/"vm/engine").write_text("inproc\\n")
    router=hashlib.sha256((root/"in/podnet").read_bytes()).hexdigest()
    told={"state":"stopped"} if sys.argv[1]=="stop" else {"state":"up","host_key":"k","podnet_sha256":router}
    print(json.dumps(told))
"""


@pytest.fixture
def program(monkeypatch):
    """This program with a changed kernel line in its manifest, as a release with a new kernel has it."""
    own = bake.packaged_inputs()
    text = own["kit.pin"].decode()
    for name, body in ASSETS.items():
        line = re.search(rf"(?m)^file=\S+ \S+ {re.escape(name)} .*$", text)[0]
        text = text.replace(line, line.replace(line.split()[1], sha(body)))
    text = re.sub(r"(?m)^podnet=\w{64}", "podnet=" + sha(ROUTER), text)
    own["kit.pin"] = text.encode()
    files = guest.payload()
    pins = files["pins.env"].decode()
    for name, key in (("setup.sh", "SETUP_SH"), ("kit.pin", "KIT_PIN")):
        pins = re.sub(rf"(?m)^PIN_{key}=\S+", f"PIN_{key}={sha(own[name])}", pins)
    monkeypatch.setattr(bake, "packaged_inputs", lambda: dict(own))
    read = dict(line.split()[0].split("=", 1) for line in pins.splitlines() if line.startswith("PIN_"))
    monkeypatch.setattr(bake, "read_pins", lambda: read)
    return SimpleNamespace(own=own, files={**files, "pins.env": pins.encode(), "guest_up.py": GUEST_UP})


def released(tmp_path):
    folder = history.unpack(tmp_path / "0.2.4", "dot-bridge-v0.2.4", "src/dot_bridge/guest_kit/vm")
    files = folder / "src/dot_bridge/guest_kit/vm"
    return {
        "setup.sh": (files / "setup.bash").read_bytes().replace(b"\r\n", b"\n"),
        "kit.pin": (files / "kit.pin").read_bytes().replace(b"\r\n", b"\n"),
    }


@pytest.fixture
def machine(lease, program, tmp_path, monkeypatch):  # noqa: F811
    """A lease on an image of 0.2.4. The commands for its container run here, in folders of their own."""
    f = lease
    workspace, home = tmp_path / "w", tmp_path / "home"
    baked = workspace / "compute-guest-in"
    (baked / "releases").mkdir(parents=True, mode=0o755)
    f.old, f.program, f.workspace, f.root = released(tmp_path), program, workspace, workspace / HANDLE
    pins = program.files["pins.env"].decode()

    def image(contents):
        for name, data in contents.items():
            (baked / name).write_bytes(data)
        for name, (digest, _) in release_cache.wanted(contents["kit.pin"].decode()).items():
            if name != "podnet":  # It lies beside the installer.
                (baked / "releases" / digest).write_bytes(b"cached")
        names = ("setup.sh", "kit.pin", "debugfs", "resize2fs", "e2fsck", "proxy-ca.pem", "proxy-ca.sha256")
        entries = {"uml/" + name: [name, sha((baked / name).read_bytes())] for name in (*names, "podnet")}
        raw = json.dumps({"files": {**entries, "uml/bwrap": [], "uml/releases": []}}).encode()
        path = home / ".local/share/dot-bridge-cloud-worker/compute-manifest.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        f.row["compute"]["publication"]["manifest"] = sha(raw)

    for name, key in (("resize2fs", "RESIZE2FS"), ("debugfs", "DEBUGFS"), ("e2fsck", "E2FSCK"), ("podnet", "PODNET")):
        (baked / name).write_bytes(name.encode())
        pins = re.sub(rf"(?m)^PIN_{key}=\S+", f"PIN_{key}=" + sha(name.encode()), pins)
    program.files["pins.env"] = pins.encode()
    (baked / "proxy-ca.pem").write_bytes(b"pem")
    (baked / "proxy-ca.sha256").write_text(CA)
    f.image = image
    image(f.old)
    f.curl = tmp_path / "curl"
    f.curl.mkdir()
    (f.curl / "curl").write_text(CURL.replace("{python}", sys.executable))
    (f.curl / "curl").chmod(0o755)
    for name, body in (*ASSETS.items(), (ROUTER_ASSET, ROUTER)):
        (f.curl / name).write_bytes(body)

    def earlier_router(contents):
        """An image with these files, which was baked with an earlier network program."""
        (baked / "podnet").write_bytes(EARLIER_ROUTER)
        pins = program.files["pins.env"].decode()
        pins = re.sub(r"(?m)^PIN_PODNET_PREVIOUS=\S+", f"PIN_PODNET_PREVIOUS={sha(EARLIER_ROUTER)}", pins)
        program.files["pins.env"] = pins.encode()
        monkeypatch.setattr(guest, "KIT_DIGEST", guest.kit_digest({n: sha(b) for n, b in program.files.items()}))
        image(contents)
        f.m._store(HANDLE, f.row)

    f.earlier_router = earlier_router
    monkeypatch.setattr(guest, "payload", lambda: dict(program.files))
    monkeypatch.setattr(guest, "KIT_DIGEST", guest.kit_digest({n: sha(b) for n, b in program.files.items()}))
    monkeypatch.setattr(guest.compute_keys, "identity", lambda *a: "ssh-ed25519 " + "A" * 68)
    monkeypatch.setattr(guest, "lease_proxy_ca", lambda manager, worker, row, published: published)
    f.row["compute"]["guest_options"] = {"net": "podnet", "ram_percent": 80}
    f.m._store(HANDLE, f.row)
    f.sent = []

    def execute(environment, argv, **options):
        f.sent.append(argv)
        code = argv[3].replace('"/workspace', f'"{workspace}').replace('"/usr/bin/curl"', repr(str(f.curl / "curl")))
        env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
        done = subprocess.run([sys.executable, *argv[1:3], code, *argv[4:]], capture_output=True, text=True, env=env)
        return {"exit_code": done.returncode, "stdout": done.stdout, "stderr": done.stderr}

    f.m.service.execute = execute
    f.asked = lambda: (f.curl / "asked").read_text().split() if (f.curl / "asked").exists() else []
    f.inbox = lambda: {name: (f.root / "in" / name).read_bytes() for name in ("setup.sh", "kit.pin")}
    f.actions = lambda: [tuple(line.split()) for line in (f.root / "actions").read_text().splitlines()]
    f.prepare = lambda: guest.prepare(f.m, HANDLE, f.row, "podnet")
    return f


@contextmanager
def guest_runs(f):
    path = f.root / "guest.sock"
    with socket.socket(socket.AF_UNIX) as listener:
        import os

        before = os.getcwd()
        os.chdir(path.parent)
        try:
            listener.bind(path.name)
        finally:
            os.chdir(before)
        listener.listen(8)
        try:
            yield
        finally:
            path.unlink()


@linux
def test_an_old_image_starts_with_the_files_of_this_program(machine):
    f, said = machine, []
    with compute_repeat.telling(said.append):
        assert f.prepare() == CA
    assert f.inbox() == f.program.own and OLD_KERNEL not in f.inbox()["kit.pin"].decode()
    assert f.asked() == list(ASSETS)  # Not the disk of 431 MB, which the image has under another address.
    assert (f.root / "fetched" / sha(KERNEL)).read_bytes() == KERNEL
    (line,) = said
    assert f.row["compute"]["publication"]["name"] in line and "49 MB" in line and "linux" in line
    stored = f.m.record(HANDLE)["compute"]["guest_fetch"]
    assert stored["files"] == FETCHED and stored["megabytes"] == 0.0 and stored["seconds"] >= 0
    f.prepare()
    assert f.asked() == list(ASSETS) and len(said) == 1  # The lease has it now.


@linux
def test_a_current_image_costs_nothing_more(machine):
    f = machine
    f.image(f.program.own)
    f.m._store(HANDLE, f.row)
    assert f.prepare() == CA and f.inbox() == f.program.own and not f.asked()
    assert len(f.sent) == 2 and "guest_fetch" not in f.m.record(HANDLE)["compute"]
    from dot_bridge.guest_kit import stage

    assert stage.received(f.sent[1][6]).keys() == f.program.files.keys()
    assert all(len(word) < 131_071 for argv in f.sent for word in argv)


@linux
def test_an_older_installer_alone_needs_no_fetch(machine):
    f = machine
    f.image({"setup.sh": f.old["setup.sh"], "kit.pin": f.program.own["kit.pin"]})
    f.m._store(HANDLE, f.row)
    f.prepare()
    assert f.inbox() == f.program.own and not f.asked() and len(f.sent) == 2


@linux
@pytest.mark.parametrize("fault", ["absent", "another file"])
def test_a_fetch_that_fails_starts_nothing(machine, fault):
    f = machine
    (f.curl / "uml-inproc-linux").unlink()
    if fault == "another file":
        (f.curl / "uml-inproc-linux").write_bytes(b"another kernel")
    with pytest.raises(BridgeError) as refused:
        f.prepare()
    text = str(refused.value)
    assert "newer linux" in text and "uml-inproc-linux" in text and f"compute up --resume {HANDLE}" in text
    assert refused.value.details["reason"] == "guest_files_unavailable"
    assert not (f.root / "in").exists() and not list((f.root / "fetched").iterdir())


@linux
def test_a_running_guest_keeps_its_files_until_its_restart(machine):
    f = machine
    f.prepare()
    for name, data in f.old.items():
        (f.root / "in" / name).write_bytes(data)
    for path in (f.root / "fetched").iterdir():
        path.unlink()
    with guest_runs(f):
        f.prepare()
        assert f.inbox() == f.old and f.asked() == list(ASSETS)
        guest.control(f.m, HANDLE, f.row, "up")
        assert f.actions() == [("up", OLD_KERNEL)]
    (f.curl / "uml-inproc-linux").rename(f.curl / "away")
    with guest_runs(f), pytest.raises(BridgeError, match="goes on as it is"):
        guest.control(f.m, HANDLE, f.row, "restart")
    assert f.inbox() == f.old and len(f.actions()) == 1  # Nobody stopped it.
    (f.curl / "away").rename(f.curl / "uml-inproc-linux")
    guest.control(f.m, HANDLE, f.row, "restart")
    assert f.actions()[1:] == [("stop", OLD_KERNEL), ("up", sha(KERNEL))] and f.inbox() == f.program.own
    guest.control(f.m, HANDLE, f.row, "restart")
    assert f.actions()[3:] == [("restart", sha(KERNEL))]  # With current files it is one call, as before.


@linux
@pytest.mark.parametrize("image", ["of 0.2.4", "with every other file of today"])
def test_a_start_never_takes_the_earlier_network_program_of_the_image(machine, image):
    f, said = machine, []
    f.earlier_router(f.old if image == "of 0.2.4" else f.program.own)
    with compute_repeat.telling(said.append):
        f.prepare()
        assert (f.root / "in/podnet").read_bytes() == ROUTER
        before = f.asked()
        f.prepare()
    assert (
        before == [*(ASSETS if image == "of 0.2.4" else ()), ROUTER_ASSET] == f.asked()
    )  # The second fetches nothing.
    (line,) = said
    assert "podnet" in line and ("113 MB" if image == "of 0.2.4" else "64 MB") in line
    assert f.m.record(HANDLE)["compute"]["guest_fetch"]["files"][-1] == "podnet"


@linux
def test_without_the_network_program_of_today_nothing_starts(machine):
    f = machine
    f.earlier_router(f.program.own)
    (f.curl / ROUTER_ASSET).unlink()
    with pytest.raises(BridgeError, match="was not started: this program needs a newer podnet") as refused:
        f.prepare()
    assert refused.value.details["reason"] == "guest_files_unavailable" and not (f.root / "in").exists()
    guest.prepare(f.m, HANDLE, f.row, "passt")  # That network does not use it.
    assert not (f.root / "in/podnet").exists()


@linux
@pytest.mark.parametrize("fault", ["absent", "another file"])
def test_the_second_address_of_the_network_program_serves_a_start(machine, fault):
    f = machine
    f.earlier_router(f.program.own)
    _, (_, second) = release_cache.current_router(f.program.own["kit.pin"].decode())
    (f.curl / ROUTER_ASSET).rename(f.curl / second.rsplit("/", 1)[1])
    if fault == "another file":
        (f.curl / ROUTER_ASSET).write_bytes(EARLIER_ROUTER)
    f.prepare()
    assert (f.root / "in/podnet").read_bytes() == ROUTER
    assert f.asked() == [ROUTER_ASSET, second.rsplit("/", 1)[1]] and len(list((f.root / "fetched").iterdir())) == 1


@linux
def test_a_restart_brings_the_network_program_and_a_running_guest_keeps_its_own(machine):
    f = machine
    f.earlier_router(f.program.own)
    f.prepare()
    (f.root / "in/podnet").write_bytes(EARLIER_ROUTER)
    (f.root / "fetched" / sha(ROUTER)).unlink()
    with guest_runs(f):
        f.prepare()
        assert (f.root / "in/podnet").read_bytes() == EARLIER_ROUTER and f.asked() == [ROUTER_ASSET]
    (f.curl / ROUTER_ASSET).rename(f.curl / "away")
    with guest_runs(f), pytest.raises(BridgeError, match="goes on as it is"):
        guest.start_current(f.m, HANDLE, f.row, "restart")
    assert (f.root / "in/podnet").read_bytes() == EARLIER_ROUTER and not (f.root / "actions").exists()
    (f.curl / "away").rename(f.curl / ROUTER_ASSET)
    guest.start_current(f.m, HANDLE, f.row, "restart")
    assert (f.root / "in/podnet").read_bytes() == ROUTER and [what for what, _ in f.actions()] == ["stop", "up"]


def old_release_runs(f):
    """A guest that 0.2.4 started and that runs: the files of its start, and a record without its kernel."""
    f.prepare()
    for name, data in f.old.items():
        (f.root / "in" / name).write_bytes(data)
    f.row["compute"].update(alias="dev", uml_identity={"name": "g", "machine_id": "1" * 32, "host_key": "k"})
    f.m._store(HANDLE, f.row)


@linux
@pytest.mark.parametrize("fault", ["the fetch", "the stop"])
def test_a_restart_that_fails_leaves_the_record_as_the_guest_is(machine, monkeypatch, fault):
    """A failure before the stop changes nothing. After it nobody knows whether the guest runs: the timer starts it."""
    from dot_bridge import compute_draft

    f = machine
    old_release_runs(f)
    member = f.row["compute"]
    f.cfg["name"] = member["publication"]["name"] = NAME
    member.update(admission="admitted", admitted_at=1, routes={"portal": {"ok": True}}, guest_kit="0" * 64)
    f.m._store(HANDLE, f.row)
    before = f.m.record(HANDLE)["compute"]
    monkeypatch.setattr(compute_draft, "access", lambda *a: None)
    if fault == "the fetch":
        for path in (f.root / "fetched").iterdir():
            path.unlink()
        (f.curl / "uml-inproc-linux").unlink()
    else:
        control = guest.control

        def refused(manager, worker, row, action, *options, **more):
            if action == "stop":
                raise BridgeError("The guest did not confirm.", code="environment_unverified")
            return control(manager, worker, row, action, *options, **more)

        monkeypatch.setattr(guest, "control", refused)
    args = SimpleNamespace(handle=HANDLE, guest_action="restart", net=None, size=None, ram_percent=None)
    with guest_runs(f), pytest.raises(BridgeError, match="goes on as it is" if fault == "the fetch" else "confirm"):
        guest.command(f.m, args)
    after = f.m.record(HANDLE)["compute"]
    if fault == "the fetch":
        assert after == before and after["admission"] == "admitted" and not (f.root / "actions").exists()
    else:
        assert after["guest_stopped"] is False and after["guest_repair_pending"]
        assert after["admission"] == "incomplete" and "routes" not in after


@linux
def test_the_user_learns_that_a_guest_started_with_the_old_kernel(machine, monkeypatch):
    from dot_bridge import compute_top

    f = machine
    old_release_runs(f)
    line = updater.old_kernels_line(f.m.home)
    assert line == (
        "1 guest started with a kernel that can show old memory in a mapped file, and runs an older network program. "
        "The lease timer has not looked at the running kernel since. dot_bridge compute guest restart dev ends its "
        "programs in the guest and starts the new ones."
    )
    monkeypatch.setattr(compute_top, "homes", lambda home: {home: "current"})
    with guest_runs(f):
        for action in ("ident", "up"):  # A look of the timer, and `compute guest up` of a guest that runs.
            guest.control(f.m, HANDLE, f.row, action)
        assert f.m.record(HANDLE)["compute"]["guest_kernel"] == OLD_KERNEL
        line = updater.old_kernels_line(f.m.home)  # Now it is known that the network program is the current one.
        assert line.startswith("1 guest started with a kernel that can show old memory in a mapped file. ")
        assert "has not looked at the running one" in line and "compute guest restart dev ends its programs" in line
        answer = compute_top.look(f.m.home)
        row = answer["machines"][0]
        assert row["router_old"] is False
        assert row["kernel_old"] is None and row["kernel_started_old"] is True
        assert compute_top.table(answer).splitlines()[-1] == line
    guest.control(f.m, HANDLE, f.row, "restart")
    assert f.m.record(HANDLE)["compute"]["guest_kernel"] == sha(KERNEL)
    assert updater.old_kernels_line(f.m.home) is None
    assert "old memory" not in compute_top.table(compute_top.look(f.m.home))


OLD_RUNS, NEW_RUNS = "#1.7a5171f6 SMP Sun Dec 20 20:38:16 UTC 2026", "#1.9e46e857 SMP Sun Dec 20 20:38:16 UTC 2026"


@pytest.mark.parametrize(
    "file, runs, seen, restart, expected",
    [
        (OLD_KERNEL, OLD_RUNS, 20, {"restarted": {"at": 10}}, "runs"),
        (OLD_KERNEL, NEW_RUNS, 20, {"restarted": {"at": 10}}, None),
        (None, NEW_RUNS, 20, {}, None),
        (None, OLD_RUNS, 20, {}, "runs"),
        ("new", OLD_RUNS, 20, {}, "runs"),
        ("new", OLD_RUNS, 20, {"restart": {"at": 30}}, None),
        (OLD_KERNEL, NEW_RUNS, 20, {"restarted": {"at": 30}}, "started with"),
        (OLD_KERNEL, "", 20, {}, "started with"),
        (OLD_KERNEL, "#45-Ubuntu SMP", 20, {}, None),
    ],
    ids=[
        "reboot inside the guest keeps the file",
        "file replaced by hand, then a reboot inside",
        "the same without a note of the start",
        "file replaced by hand, no reboot yet",
        "new file, no restart yet",
        "compute guest restart after the last look",
        "restarted after the last look",
        "looked at by the timer of 0.2.4",
        "another kernel",
    ],
)
def test_the_running_kernel_counts_and_not_the_file(file, runs, seen, restart, expected):
    member = {
        "guest_options": {},
        "uml_identity": {"name": "g"},
        "machine": {"at": seen, "kernel": "7.4.0-podos", "kernel_build": runs},
        **restart,
    }
    if file:
        member["guest_kernel"] = sha(KERNEL) if file == "new" else file
    lines = guest.old_kernel_lines([("dev", guest.old_kernel({"state": "running", "compute": member}))])
    assert [line.split(" a kernel")[0].removeprefix("1 guest ") for line in lines] == ([expected] if expected else [])


def test_the_look_of_the_timer_reads_the_running_kernel():
    from dot_bridge import compute_machine

    assert "kernel_build=os.uname().version" in compute_machine.OBSERVE
    assert set(guest.OLD_BUILDS) == {"b10c63f1", "646fc802", "7a5171f6"} and len(guest.OLD_KERNELS) == 3


def test_several_guests_share_one_line():
    (text,) = guest.old_kernel_lines([("b", (True, True)), ("a", (True, False)), ("c", (False, True))])
    both = guest.old_kernel_lines([("dev", (True, True), True)])
    assert both == [
        "1 guest runs a kernel that can show old memory in a mapped file and an older network program. dot_bridge "
        "compute guest restart dev ends its programs in the guest and starts the new ones."
    ]
    assert guest.old_kernel_lines(
        [("a", (False, False), True), ("b", (False, False), False), ("c", (False, False), True)]
    ) == [
        "2 guests run an older network program. dot_bridge compute guest restart NAME ends the programs in the guest and "
        "starts the new one. NAME: a, c."
    ]
    assert text.startswith("2 guests run a kernel") and text.endswith("NAME: a, b.") and "\n" not in text
    assert len(guest.old_kernel_lines([("a", (True, True)), ("b", (None, True)), ("c", (None, False))])) == 2
    for member in ({"guest_engine": "smp"}, {"guest_kernel": "f" * 64}, {"guest_stopped": True}):
        row = {"state": "running", "compute": {"guest_options": {}, "uml_identity": {"name": "g"}, **member}}
        assert not guest.old_kernel_lines([("a", guest.old_kernel(row))])


@linux
def test_the_timer_starts_a_guest_that_is_down_with_the_current_files(machine):
    """A restart of the container ends the guest. The timer only says `up`."""
    f = machine
    f.prepare()
    for name, data in f.old.items():
        (f.root / "in" / name).write_bytes(data)
    before = len(f.sent)
    guest.control(f.m, HANDLE, f.row, "up")
    assert f.actions() == [("up", sha(KERNEL))]
    f.sent.clear()
    guest.control(f.m, HANDLE, f.row, "up")
    assert before and len(f.sent) == 1


@linux
def test_an_outage_of_the_download_does_not_keep_a_guest_down(machine):
    """The container started again, and the timer brings its guest back with the files that it ran before."""
    f = machine
    old_release_runs(f)
    for path in (f.root / "fetched").iterdir():
        path.unlink()
    (f.curl / "uml-inproc-linux").rename(f.curl / "away")
    guest.control(f.m, HANDLE, f.row, "up")
    member = f.m.record(HANDLE)["compute"]
    assert f.actions() == [("up", OLD_KERNEL)] and f.inbox() == f.old
    assert member["guest_kernel"] == OLD_KERNEL and "uml-inproc-linux" in member["guest_fetch_failed"]["detail"]
    assert "compute guest restart dev" in updater.old_kernels_line(f.m.home)
    with pytest.raises(BridgeError, match="was not started"):
        f.prepare()  # As `compute up` and `compute guest up` do.
    (f.curl / "away").rename(f.curl / "uml-inproc-linux")
    guest.control(f.m, HANDLE, f.row, "up")
    member = f.m.record(HANDLE)["compute"]
    assert f.actions()[1:] == [("up", sha(KERNEL))] and "guest_fetch_failed" not in member
    assert updater.old_kernels_line(f.m.home) is None


@linux
def test_an_outage_leaves_the_earlier_network_program_until_the_next_start(machine, monkeypatch):
    """As with the kernel: the timer brings the guest back, the lines name it, and the next start takes the new one."""
    from dot_bridge import compute_machine

    f = machine
    f.earlier_router(f.old)
    old_release_runs(f)
    (f.root / "in/podnet").write_bytes(EARLIER_ROUTER)
    for path in (f.root / "fetched").iterdir():
        path.unlink()
    (f.curl / ROUTER_ASSET).rename(f.curl / "away")
    guest.control(f.m, HANDLE, f.row, "up")
    assert f.actions() == [("up", OLD_KERNEL)] and (f.root / "in/podnet").read_bytes() == EARLIER_ROUTER
    member = f.m.record(HANDLE)["compute"]
    assert member["guest_router"] == sha(EARLIER_ROUTER) and "podnet" in member["guest_fetch_failed"]["detail"]
    monkeypatch.setattr(compute_machine, "OLD_ROUTERS", {sha(EARLIER_ROUTER)})
    assert "and runs an older network program" in guest.older_programs(HANDLE, f.row)["older_programs"]
    (f.curl / "away").rename(f.curl / ROUTER_ASSET)
    guest.control(f.m, HANDLE, f.row, "up")
    member = f.m.record(HANDLE)["compute"]
    assert (f.root / "in/podnet").read_bytes() == ROUTER and member["guest_router"] == sha(ROUTER)
    assert f.actions()[1:] == [("up", sha(KERNEL))] and "guest_fetch_failed" not in member
    assert "network program" not in str(guest.older_programs(HANDLE, f.row))


@linux
@pytest.mark.parametrize("missing", ["an earlier life", "a file of the earlier kit"])
def test_without_a_whole_earlier_kit_the_outage_still_refuses(machine, missing):
    f = machine
    old_release_runs(f)
    for path in (f.root / "fetched").iterdir():
        path.unlink()
    (f.curl / "uml-inproc-linux").unlink()
    if missing == "an earlier life":
        del f.row["compute"]["uml_identity"]
        f.m._store(HANDLE, f.row)
    else:
        (f.root / "kit/verify.py").unlink()
    with pytest.raises(BridgeError) as refused:
        guest.control(f.m, HANDLE, f.row, "up")
    assert not (f.root / "actions").exists()
    wanted = "guest_files_unavailable" if missing == "an earlier life" else "guest_kit_changed"
    assert refused.value.details["reason"] == wanted


@linux
def test_the_installer_gets_a_fetched_release_from_the_lease(machine, tmp_path):
    """It asks for the address in kit.pin and knows nothing of the two places."""
    f = machine
    f.prepare()
    url = release_cache.wanted(f.program.own["kit.pin"].decode())["linux"][1]
    text = Path(release_cache.__file__).read_text(encoding="utf8").replace("/workspace/lease", str(f.root))
    text = text.replace('"/releases"', repr(str(f.workspace / "compute-guest-in/releases")))
    target = f.root / "kernel"
    subprocess.run([sys.executable, "-IB", "-c", text, "-fsSL", "-o", target, url], check=True)
    assert target.read_bytes() == KERNEL and f.asked() == list(ASSETS)
    disk = release_cache.wanted(f.program.own["kit.pin"].decode())["root.ext4.zst"]
    assert disk[1] not in f.old["kit.pin"].decode() and "vm-20261226" not in disk[1]
    body = f.workspace / "compute-guest-in/releases" / disk[0]
    text = text.replace('"sha256").hexdigest() != digest', '"sha256").hexdigest() == ""')  # It is a stand-in.
    done = subprocess.run([sys.executable, "-IB", "-c", text, "-fsSL", disk[1]], capture_output=True, check=True)
    assert done.stdout == body.read_bytes() == b"cached" and f.asked() == list(ASSETS)


@linux
def test_a_reboot_from_inside_keeps_the_kernel_of_the_start(vm):  # noqa: F811
    """The supervisor in the container starts the same program again. It reads no manifest and fetches nothing."""
    (vm / "bin/linux").write_bytes(b"the old kernel")
    (vm.parent / "kit.pin").write_text(f"url=https://new\nfile=linux {sha(KERNEL)} uml-inproc-linux\n")
    body = """
watch() { :; }; enough() { :; }; ended() { :; }; curl() { echo fetched >> "$W"/lives; }
machine() { sha256sum < "$W"/bin/linux >> "$W"/lives; : > "$R"/console
  [ "$(wc -l < "$W"/lives)" -ge 2 ] && { touch "$R"/stop; return 0; }; return 10; }
run
"""
    code, said = bash(vm, body, timeout=30)
    assert code == 0, said
    assert (vm / "lives").read_text().split()[::2] == [sha(b"the old kernel")] * 2


def receipt(cfg, **files):
    spec = cwe.build_spec()
    return dict(
        config=cfg["id"],
        name=cfg["name"],
        version=cfg["version_id"],
        revision=int(cfg["version_revision"]),
        manifest="1" * 64,
        recipe=sha(spec.install_script.encode()),
        guest_inbox="2" * 64,
        guest_inbox_core="3" * 64,
        **files,
    )


@pytest.fixture
def account(tmp_path, monkeypatch):
    from dot_bridge import container_lock

    cfg = ready_config(name=NAME, version_revision=4)
    asb = ConfigAsb([cfg])
    monkeypatch.setattr(container_lock, "compute_root", lambda home, asb: home / "account")
    monkeypatch.setattr(cwe, "_show_cleanup", lambda *a: None)

    def publish(**files):
        path = tmp_path / ".dot_bridge/cloud-readiness.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"account": "account", "publications": {cfg["id"]: receipt(cfg, **files)}}))

    def verify():
        args = SimpleNamespace(configuration_action="verify", config_name=NAME)
        with bake.requested(args):
            return cwe.cloudenv_command(asb, tmp_path, "verify", config_name=NAME)

    return SimpleNamespace(home=tmp_path, asb=asb, cfg=cfg, publish=publish, verify=verify)


def test_verify_says_that_an_older_image_works_and_what_a_start_fetches(account, program, monkeypatch):
    monkeypatch.setattr(bake, "inputs", lambda folder=None: {**program.own, "proxy-ca.sha256": b""})
    account.publish()
    report, code = account.verify()
    assert code == 0 and report["ok"] and report["checks"]["manifest_published"]
    assert report["guest_image"] == {"state": "older", "start_fetches": [*FETCHED, "podnet"], "start_fetches_mb": 113}
    assert "it works" in report["action"] and "113 MB more" in report["action"]
    assert report["next_argv"][-5:-1] == ["update", "--compute-configuration", NAME, "--if-release"]
    account.publish(guest_files={"setup.sh": sha(program.own["setup.sh"]), "kit.pin": sha(program.own["kit.pin"])})
    report, code = account.verify()
    assert "guest_image" not in report


def test_an_update_names_the_older_images_once(account, program, capsys):
    account.publish()
    line = updater.older_images_line(account.home, "dot_bridge")
    assert line.startswith("1 of 1 published images are older than this program. They work") and "113 MB" in line
    assert "configuration update --compute-configuration" in line and "\n" not in line
    path = account.home / ".dot_bridge/cloud-readiness.json"
    saved = json.loads(path.read_text())
    row = next(iter(saved["publications"].values()))
    saved["publications"]["other"] = {**row, "config": "other", "name": f"{NAME} 7", "recipe": "0" * 64}
    path.write_text(json.dumps(saved))
    line = updater.older_images_line(account.home, "dot_bridge")
    assert "1 of 2 published images are older than this program. They work" in line
    assert "1 of 2 published images have the setup of an earlier version. A start on them is refused." in line
    assert f"{NAME} 7" in line.rpartition("--compute-configuration")[2]
    held = {"setup.sh": sha(program.own["setup.sh"]), "kit.pin": sha(program.own["kit.pin"]), "releases": []}
    account.publish(guest_files=held)
    assert updater.older_images_line(account.home, "dot_bridge") is None
    assert updater.older_images_line(account.home / "none", "dot_bridge") is None


def test_the_receipt_of_a_new_image_names_its_files():
    with bake.requested(SimpleNamespace(configuration_action="update", config_name=NAME)):
        held = bake.image_files()
    assert bake.older_image({"guest_inbox_core": "x", "guest_files": held}) is None
    assert set(held["releases"]) == {d for d, _ in release_cache.wanted(bake.inputs()["kit.pin"].decode()).values()}


def test_a_refused_publication_names_the_command(lease):  # noqa: F811
    from dot_bridge import compute_draft

    with pytest.raises(BridgeError, match="Stale or foreign") as refused:
        compute_draft.verify_publication(lease.m, lease.cfg["id"], lease.cfg, None, cwe.build_spec())
    assert f'configuration update --compute-configuration "{lease.cfg["name"]}"' in str(refused.value)


STRICT = {"net": "podnet", "ram_percent": 80, "via": "warp", "fallback": False}


@linux
@pytest.mark.parametrize("action", ["up", "restart"])
def test_a_strict_guest_with_older_files_stays_strict_when_its_way_is_down(machine, monkeypatch, action):
    """The timer or a command starts it again with the files of this program, and WARP does not answer."""
    f = machine
    old_release_runs(f)
    body = GUEST_UP.replace(
        b"    print(json.dumps(told))",
        b'    if sys.argv[1]!="stop":\n'
        b'        told={"error":"guest_network_offline"} if (root/"away").exists() else '
        b'{**told,"network":"podnet","route":"warp"}\n'
        b"    print(json.dumps(told))",
    )
    f.program.files["guest_up.py"] = body
    monkeypatch.setattr(guest, "KIT_DIGEST", guest.kit_digest({n: sha(b) for n, b in f.program.files.items()}))
    monkeypatch.setattr(
        guest,
        "PREVIOUS_KITS",
        (
            guest.kit_digest({n: sha(b) for n, b in {**f.program.files, "guest_up.py": GUEST_UP}.items()}),
            *guest.PREVIOUS_KITS,
        ),
    )
    f.row["compute"].update(guest_options=dict(STRICT), admitted_at=1, admission="admitted")
    f.m._store(HANDLE, f.row)
    (f.root / "away").touch()
    with pytest.raises(BridgeError) as failed:
        guest.control(f.m, HANDLE, f.row, action)
    assert failed.value.details["reason"] == "guest_network_offline" and failed.value.code == "upstream_unavailable"
    member = f.m.record(HANDLE)["compute"]
    assert member["guest_options"] == STRICT and member["guest_retry"]["count"] == 1
    assert member["guest_route"]["way"] == "offline" and f.inbox() == f.program.own
    (f.root / "away").unlink()
    guest.record_network(f.row["compute"], guest.control(f.m, HANDLE, f.row, "up"))
    member = f.row["compute"]
    assert member["guest_route"]["way"] == "warp" and "guest_retry" not in member
    assert f.actions()[-1] == ("up", sha(KERNEL)) and member["guest_kernel"] == sha(KERNEL)


def test_the_first_note_of_the_kernel_refuses_no_command():
    """After an update the timer notes the kernel of each guest once, also while a command decides about the lease."""
    from dot_bridge.compute_admission import _authority

    row = {"state": "running", "compute": {"admission": "admitted"}}
    for note in ({"guest_kernel": "f" * 64}, {"guest_fetch": {"at": 1}}, {"guest_fetch_failed": {"at": 1}}):
        assert _authority({**row, "compute": {**row["compute"], **note}}) == _authority(row)


def test_the_first_report_of_the_way_refuses_no_command():
    """The timer stores it for each guest after an update, and again when a way fails or comes back."""
    from dot_bridge.compute_admission import _authority

    member = {"admission": "admitted", "guest_options": {"net": "podnet"}, "guest_net": "podnet"}
    before = {"state": "running", "compute": member}
    after = {**member, "guest_options": dict(member["guest_options"])}
    status = {"networks": [{"name": "warp", "fallback": "out"}]}
    told = {"network": "podnet", "route": "warp", "wish": "warp", "route_status": status, "engine": "inproc"}
    guest.record_network(after, {**told, "birth": "1", "podnet_sha256": "b" * 64, "proxy_trusted": False})
    assert {"guest_route", "guest_optional_route", "guest_trusts_proxy"} <= after.keys()
    assert after["guest_options"]["via"] == "warp"
    assert _authority({**before, "compute": after}) == _authority(before)
    after["guest_options"]["net"] = "passt"
    assert _authority({**before, "compute": after}) != _authority(before)


# In front of a program for the lease: a connect that could wait for ever ends it at once. No clock is needed.
NEVER_BLOCKS = """
import socket
connect = socket.socket.connect
def guarded(self, address):
    if self.gettimeout() is None: raise SystemExit("a connect that can block")
    return connect(self, address)
socket.socket.connect = guarded
"""


@linux
@pytest.mark.parametrize("probe", ["image", "kit"])
def test_full_supervisor_queue_still_counts_as_running(machine, monkeypatch, probe):
    f = machine
    execute = f.m.service.execute
    f.m.service.execute = lambda environment, argv, **options: execute(
        environment, [*argv[:3], NEVER_BLOCKS + argv[3], *argv[4:]], **options
    )
    old_release_runs(f)
    monkeypatch.chdir(f.root)
    with socket.socket(socket.AF_UNIX) as listener, socket.socket(socket.AF_UNIX) as pending:
        listener.bind("guest.sock")
        listener.listen(0)
        pending.connect("guest.sock")
        if probe == "image":
            _, status = guest.look_at_image(f.m, HANDLE, f.row, f.program.files, "podnet")
            assert status["runs"] is True
        else:
            guest.control(f.m, HANDLE, f.row, "up")
            assert f.actions() == [("up", OLD_KERNEL)]


@linux
def test_a_retried_fetch_can_overlap_the_lost_reply(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    from threading import Event

    first, release = Event(), Event()
    digest, sources = sha(KERNEL), {sha(KERNEL): "test-release"}

    def download(url, target):
        target.write_bytes(KERNEL)
        if not first.is_set():
            first.set()
            assert release.wait(10)

    monkeypatch.setattr(release_cache, "fetch_release", download)
    with ThreadPoolExecutor(2) as pool:
        earlier = pool.submit(release_cache.fetch_missing, tmp_path, sources, [digest])
        assert first.wait(10)
        retry = pool.submit(release_cache.fetch_missing, tmp_path, sources, [digest])
        try:
            retry.result(timeout=1)
        except TimeoutError:
            pass  # A retry may wait for the first transfer to finish.
        finally:
            release.set()
        assert earlier.result()["bytes"] == retry.result()["bytes"] == len(KERNEL)
    assert (tmp_path / "fetched" / digest).read_bytes() == KERNEL


@linux
def test_restart_checks_a_damaged_cached_kernel_before_stopping(machine):
    f = machine
    old_release_runs(f)
    (f.root / "fetched" / sha(KERNEL)).write_bytes(b"")
    (f.curl / "uml-inproc-linux").unlink()
    with guest_runs(f), pytest.raises(BridgeError) as refused:
        guest.control(f.m, HANDLE, f.row, "restart")
    assert refused.value.details["reason"] == "guest_files_unavailable"
    assert not (f.root / "actions").exists()


def test_the_record_of_a_guest_names_its_network_program():
    from dot_bridge.compute_machine import OLD_ROUTERS, old_router
    from dot_bridge.guest_kit import verify

    pins = verify.read_pins()
    assert OLD_ROUTERS == verify.accepted(pins, "PODNET") - {pins["PIN_PODNET"]}
    member = {"guest_options": {"net": "podnet"}, "uml_identity": {"name": "g"}}
    row = {"state": "running", "compute": member}
    assert old_router(row)  # A version that did not note it started this guest.
    for network, digest, old in (
        ("podnet", pins["PIN_PODNET"], False),
        ("podnet", pins["PIN_PODNET_PREVIOUS"], True),
        ("passt", None, False),
    ):
        told = {"host_key": "k", "network": network, **({"podnet_sha256": digest} if digest else {})}
        assert guest.note_programs(member, told, "") and old_router(row) is old
        assert not guest.note_programs(member, told, "")
    assert not guest.note_programs(member, {"state": "stopped"}, "")
    assert not old_router(
        {**row, "compute": {**member, "guest_router": next(iter(OLD_ROUTERS)), "guest_stopped": True}}
    )
    from dot_bridge import compute_admission

    assert "guest_router" in compute_admission.PARALLEL


@linux
@pytest.mark.parametrize("name", ["setup.sh", "kit.pin"])
def test_a_file_of_an_unknown_version_in_the_image_is_refused_with_the_way_out(machine, monkeypatch, name):
    f = machine
    baked = f.workspace / "compute-guest-in"
    (baked / name).write_bytes((baked / name).read_bytes() + b"# of a later version\n")
    # The guest ran at the look, so its image was to stay as it is, and it ended before the next call.
    seen = {"older": [name], "have": [], "runs": True}
    monkeypatch.setattr(guest, "look_at_image", lambda *args: (CA, seen))
    with pytest.raises(BridgeError) as refused:
        f.prepare()
    text, config = str(refused.value), f.row["compute"]["publication"]["name"]
    assert "was made by a newer version of dot_bridge. Use that version, or make" in text
    assert f'dot_bridge configuration update --compute-configuration "{config}".' in text
    assert "ValueError" not in text and refused.value.details["reason"] == "guest_unavailable"
    assert not (f.root / "in" / name).exists()
