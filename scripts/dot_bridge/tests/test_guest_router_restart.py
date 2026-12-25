"""The router of a guest starts again: what the guest does and what the bridge does."""

import os
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_routes import admitted_row

from dot_bridge import compute_admission as admission
from dot_bridge import compute_guest as guest
from dot_bridge import compute_guest_tailnet as tailnet
from dot_bridge import compute_lifecycle as lifecycle
from dot_bridge import compute_session as session
from dot_bridge.errors import BridgeError
from dot_bridge.guest_kit import guest_up, trust

LINUX = pytest.mark.skipif(not sys.platform.startswith("linux") or not shutil.which("bash"), reason="Linux shell")
GONE = "eth0: sendmmsg err=-32"


# --- in the guest ------------------------------------------------------------------------------------------------


@pytest.fixture
def link(tmp_path):
    """The program that the kit installs, with stand-ins for the kernel's log and for `ip`."""
    tools = tmp_path / "tools"
    tools.mkdir()
    log, calls = tmp_path / "kmsg", tmp_path / "calls"
    log.write_text("something old\n")
    calls.write_text("")
    # The first attempts to bring the link up fail: the new router does not listen yet.
    ip = f'#!/bin/bash\necho "$*" >> {calls}\n[ "$4" != up ] || [ "$(grep -c up {calls})" -ge 3 ]\n'
    for name, text in (("dmesg", f"#!/bin/bash\nexec tail -n 0 -f {log}\n"), ("ip", ip)):
        (tools / name).write_text(text)
        (tools / name).chmod(0o755)
    program = tmp_path / "link"
    program.write_text(trust.LINK_PROGRAM.decode().replace("192.168.127.1", "127.0.0.1"))
    env = {"PATH": f"{tools}:{os.environ['PATH']}"}
    # As the unit starts it. It needs bash: dash has neither `read -t` nor /dev/udp.
    started = next(line for line in trust.LINK_UNIT.decode().splitlines() if line.startswith("ExecStart="))
    shell, installed = started.removeprefix("ExecStart=").split()
    assert (shell, installed) == ("/bin/bash", "/usr/local/lib/dot-bridge-link")
    running = subprocess.Popen([shell, str(program)], env=env, start_new_session=True)
    time.sleep(1)
    yield SimpleNamespace(log=log, calls=calls, running=running)
    subprocess.run(["pkill", "-KILL", "-s", str(running.pid)], check=False)
    running.wait()


@LINUX
def test_a_quiet_guest_still_hears_the_one_message_about_its_router(link):
    """The driver says it once. The program ended after each quiet 5 s, and mostly it was not there to hear it."""
    for _ in range(12):
        time.sleep(1)
        assert link.running.poll() is None, "the link program ended without a reason"
    with link.log.open("a") as log:
        log.write(f"{GONE}\n")
    until = time.monotonic() + 10
    while link.calls.read_text().count("up") < 3:
        assert time.monotonic() < until, link.calls.read_text()
        time.sleep(0.2)
    time.sleep(7)
    assert link.running.poll() is None and link.calls.read_text().count("down") == 1


@LINUX
def test_the_link_program_ends_when_the_log_of_the_kernel_ends(link):
    """Then systemd starts it again."""
    subprocess.run(["pkill", "-KILL", "-s", str(link.running.pid), "tail"], check=True)
    assert link.running.wait(10) == 1


@LINUX
def test_the_guest_connects_its_link_again_only_when_the_other_end_is_gone(link):
    with link.log.open("a") as log:
        log.write("eth0: sendmmsg err=-11\nusb: sendmmsg err=-32\nanother line\n")
        log.flush()
        time.sleep(1.5)
        assert link.calls.read_text() == ""
        log.write(f"{GONE}\n{GONE}\n")
        log.flush()
        until = time.monotonic() + 15
        while link.calls.read_text().count("up") < 3:
            assert time.monotonic() < until, link.calls.read_text()
            time.sleep(0.2)
        time.sleep(2.5)  # What the kernel said about the old end is no reason for a second time.
    wanted = "link set eth0 "
    assert link.calls.read_text().splitlines() == [wanted + "down", wanted + "up", wanted + "up", wanted + "up"]
    assert link.running.poll() is None


@pytest.mark.parametrize("engine, changed", [("inproc", True), ("inproc", False), ("qemu", True)])
def test_the_link_program_is_enabled_once_and_then_belongs_to_the_user(monkeypatch, engine, changed):
    ran, written = [], {}
    monkeypatch.setattr(trust, "install", lambda path, data: written.update({path.name: data}) or changed)
    monkeypatch.setattr(trust.subprocess, "run", lambda argv, **kw: ran.append(argv[1]))
    trust.follow_router(engine)
    if engine == "qemu":
        assert not written and not ran
    else:
        assert b"/usr/local/lib/dot-bridge-link" in written["dot-bridge-link.service"]
        assert ran == (["daemon-reload", "enable", "restart"] if changed else [])


# --- on the PC ---------------------------------------------------------------------------------------------------

LISTENER = {"port": 2022, "pid": 10, "birth": "100", "boot_id": "m", "host_key": "key", "life": "1000"}


@pytest.mark.parametrize(
    "seen, accepted",
    [
        ({}, True),
        ({"pid": 11, "birth": "200"}, True),
        ({"pid": 11, "birth": "200", "life": "2000"}, False),  # The guest itself started again.
        ({"pid": 11, "birth": "200", "life": None}, False),
        ({"pid": 11, "birth": "200", "port": 2023}, False),
    ],
)
def test_a_new_router_under_the_same_guest_is_the_same_machine(monkeypatch, seen, accepted):
    observed = {**LISTENER, **seen}
    monkeypatch.setattr(guest, "seen", lambda *a, **k: observed)
    row = {"compute": {"generation": HANDLE, "guest_options": {}, "ssh": dict(LISTENER)}}
    if accepted:
        assert session.identity(None, row) is observed
    else:
        with pytest.raises(BridgeError, match="router restarted"):
            session.identity(None, row)


@pytest.mark.parametrize("same_life", [True, False])
def test_the_timer_opens_the_portal_again_without_a_certification(lease, monkeypatch, same_life):  # noqa: F811
    row = admitted_row(lease, guest_options={"net": "podnet"}, uml_identity={"name": "g"}, guest_repair_pending=False)
    row["compute"]["ssh"] = {**LISTENER, "origin": "https://lease.chatgpt.site"}
    row["compute"]["checkpoint"] = {"verified_at": time.time()}
    lease.m._store(HANDLE, row)
    observed = {**LISTENER, "pid": 11, "birth": "200", "life": "1000" if same_life else "2000"}
    admit, portal = Mock(return_value=False), Mock()
    monkeypatch.setattr(guest, "seen", lambda *a, **k: observed)
    monkeypatch.setattr(admission, "admit", admit)
    monkeypatch.setattr(session, "start_portal", portal)
    monkeypatch.setattr(lifecycle, "proof", lambda *a, **k: None)
    monkeypatch.setattr(lifecycle, "guest_deadline", lambda m, w, r, grant, clock: grant)
    monkeypatch.setattr(lifecycle, "grant_deadline", lambda *a: time.time() + 9000)
    live = Mock(return_value=({"boot_id": "m"}, time.time() + 9000))
    monkeypatch.setattr(admission, "live_proof", live)
    lifecycle.maintain(lease.m, HANDLE, lease.m.record(HANDLE))
    member = lease.m.record(HANDLE)["compute"]
    if same_life:
        portal.assert_called_once()
        admit.assert_not_called()
        assert (member["ssh"]["pid"], member["ssh"]["birth"]) == (11, "200") and member["admission"] == "admitted"
        assert member["ssh"]["origin"] == "https://lease.chatgpt.site"
    else:
        admit.assert_called_once()


NODE = {"node_sha": "x"}
KEY = tailnet.tw.TailnetUnavailable("oauth_file_not_configured", "none")
REFUSED = tailnet.tw.TailnetUnavailable("api_devices", "HTTP 403")


@pytest.mark.parametrize("persistent", [True, False])
@pytest.mark.parametrize(
    "node, failure, asked",
    [
        (NODE, KEY, True),  # It is in the tailnet, whatever became of the credential.
        (None, None, True),
        (None, KEY, False),
        (None, REFUSED, False),
        ({"marker": "armed"}, REFUSED, False),  # An enrollment that never came to a node.
    ],
)
def test_warp_opens_only_for_a_guest_that_is_or_can_be_in_a_tailnet(monkeypatch, persistent, node, failure, asked):
    api = SimpleNamespace(tagged_devices=Mock(side_effect=failure, return_value=[]))
    service = SimpleNamespace(require_api=lambda: api, config=SimpleNamespace(tag="tag:x"))
    monkeypatch.setattr(tailnet, "workers", lambda *a: service)
    member = {"guest_options": {"persistent": persistent}, **({"guest_node": node} if node else {})}
    assert tailnet.asked(None, member) is asked


@pytest.mark.parametrize(
    "wish, node, said",
    [
        ("yes", None, "no"),
        ("yes", {"marker": "armed"}, "no"),
        ("yes", NODE, None),
        ("no", None, None),
        ("no", NODE, "yes"),
    ],
)
@pytest.mark.parametrize("new_router", [True, False])
def test_warp_is_closed_when_the_guest_did_not_join(monkeypatch, wish, node, said, new_router):
    member = {"ssh": {**LISTENER, "origin": "https://lease.chatgpt.site"}, "tailnet_wish": wish}
    if node:
        member["guest_node"] = node
    observed = {**LISTENER, **({"pid": 11, "birth": "200"} if new_router else {})}
    calls, portal, manager = [], Mock(), Mock()
    monkeypatch.setattr(guest, "seen", lambda *a, **env: calls.append((a[3], env)) or observed)
    monkeypatch.setattr(session, "start_portal", portal)
    tailnet.settle(manager, HANDLE, {"compute": member})
    assert calls == ([("up", {"DOT_BRIDGE_GUEST_TAILNET": said})] if said else [])
    assert member["tailnet_wish"] == (said or wish)
    assert portal.call_count == int(bool(said) and new_router)
    if portal.call_count:
        assert member["ssh"]["pid"] == 11 and member["ssh"]["origin"] == "https://lease.chatgpt.site"


@pytest.mark.parametrize("outcome", ["unconfigured", "refused"])
def test_an_admission_without_a_tailnet_ends_with_warp_closed(lease, monkeypatch, outcome):  # noqa: F811
    """The real certification: the enrollment is skipped or refused, and then the router hears it."""
    row = admitted_row(lease, admission="certifying", guest_options={"persistent": False, "enrollment_optional": True})
    row["compute"].update(tailnet_wish="yes", ssh={**LISTENER, "origin": "https://lease.chatgpt.site"})
    lease.m._store(HANDLE, row)
    enroll = Mock(return_value="unconfigured", side_effect=None if outcome == "unconfigured" else REFUSED)
    said = []
    monkeypatch.setattr(tailnet, "enroll", enroll)
    monkeypatch.setattr(guest, "seen", lambda *a, **env: said.append(env) or dict(LISTENER))
    monkeypatch.setattr(admission, "owner_check", lambda *a: {"ok": True})
    monkeypatch.setattr(admission, "certify", lambda *a: None)
    monkeypatch.setattr(admission, "guest_checks", lambda *a, **k: {})
    monkeypatch.setattr(admission, "remote", lambda *a, **k: "")
    monkeypatch.setattr(admission.subprocess, "run", Mock())
    admission.certification(lease.m, HANDLE, row)
    assert said == [{"DOT_BRIDGE_GUEST_TAILNET": "no"}] and row["compute"]["tailnet_wish"] == "no"


# --- in the kit --------------------------------------------------------------------------------------------------


@pytest.mark.skipif(os.name != "posix", reason="POSIX files")
@pytest.mark.parametrize(
    "before, answer, again", [("no", "yes", True), ("yes", "yes", False), ("no", "no", False), ("yes", "no", True)]
)
def test_a_guest_that_joins_or_declines_later_gets_a_new_router_and_no_new_start(
    tmp_path, monkeypatch, before, answer, again
):
    (tmp_path / "vm").mkdir(mode=0o700)
    (tmp_path / "vm/tailnet-asked").write_text(before)
    calls = []
    running = {"host_key": "k", "network": "podnet", "route": "out"}
    monkeypatch.setattr(guest_up, "call", lambda root, action: calls.append(action) or running)
    monkeypatch.setenv("DOT_BRIDGE_GUEST_TAILNET", answer)
    assert guest_up.lifecycle(tmp_path, SimpleNamespace(action="up")) is running
    assert calls == (["check", "router"] if again else ["check"])


def test_the_kit_waits_for_the_supervisor_to_start_the_router_again(tmp_path, monkeypatch):
    (tmp_path / "run").mkdir()
    pid, killed, looks = tmp_path / "run/passt.pid", [], []
    pid.write_text("41")
    monkeypatch.setattr(guest_up, "VM", tmp_path)
    monkeypatch.setattr(guest_up.os, "kill", lambda *a: killed.append(a[0]))

    def identity():
        looks.append(1)
        if len(looks) < 3:
            raise subprocess.CalledProcessError(255, "ssh")
        return {"host_key": "k"}

    monkeypatch.setattr(guest_up, "identity", identity)
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 2:
            pid.write_text("42")

    assert guest_up.restart_router(clock=lambda: len(waits), sleep=sleep) == {"host_key": "k"}
    assert killed == [41] and len(looks) == 3 and (tmp_path / "run/router-asked").exists()
    with pytest.raises(RuntimeError, match="did not come back"):
        guest_up.restart_router(clock=lambda: 100 * len(waits), sleep=waits.append)
