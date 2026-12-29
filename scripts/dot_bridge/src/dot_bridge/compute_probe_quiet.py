# SPDX-License-Identifier: 0BSD
"""Request admission and bounded draining for the Linux lease-side HTTPS programs."""

import json

from .errors import BridgeError

STATE = r"""
import json, os, stat, subprocess, sys, time
from contextlib import contextmanager
from pathlib import Path

def probe_cache():
    cache = Path.home() / ".cache" / "dot-bridge"
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    return cache

def checked_probe_file(path, flags):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
        os.close(fd)
        raise OSError("invalid probe state")
    return fd

def read_quiet():
    path = Path.home() / ".cache/dot-bridge/network-quiet"
    try:
        fd = checked_probe_file(path, os.O_RDONLY)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        mark = json.loads(stream.read(1024))
    return mark

def quiet_remaining(mark):
    if not mark:
        return 0
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    if boot == mark["boot"]:
        return mark["monotonic_end"] - time.monotonic()
    return mark["wall_end"] - time.time()

def probe_quiet():
    try:
        return quiet_remaining(read_quiet()) > 0
    except (OSError, ValueError, TypeError, KeyError):
        return True

"""

SKIP = r"""
if probe_quiet():
    print(json.dumps({"probe_quiet":True}))
    raise SystemExit
"""

GUEST = (
    STATE
    + r"""
@contextmanager
def request_slot():
    import fcntl
    fd = checked_probe_file(probe_cache()/"network-active", os.O_CREAT|os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH|fcntl.LOCK_NB)
        if probe_quiet():
            raise BlockingIOError("probes are quiet")
        yield fd
    finally:
        os.close(fd)

def run_request(argv, timeout):
    # The child inherits the slot. Even if this supervisor dies, quiet cannot acknowledge
    # admission while curl (or the bounded download interpreter) can still send a request.
    with request_slot() as fd, subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, pass_fds=(fd,)) as child:
        deadline = time.monotonic() + timeout
        try:
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise subprocess.TimeoutExpired(argv[0], timeout)
                if probe_quiet():
                    raise BlockingIOError("probes are quiet")
                try:
                    output, _ = child.communicate(timeout=min(left, 0.25))
                    return subprocess.CompletedProcess(argv[0], child.returncode, output)
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate()

def probe_wait(until):
    while not probe_quiet():
        left = until - time.monotonic()
        if left <= 0:
            return True
        time.sleep(min(left, 0.5))
    return False
"""
)

INSTALL = (
    GUEST
    + r"""
import fcntl, tempfile
def take_exclusive(fd, deadline):
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

def install():
    seconds, requested, previous, *options, token = sys.argv[1:]
    previous = json.loads(previous)
    cache = probe_cache()
    start = time.monotonic()
    deadline = start + 3
    config = checked_probe_file(cache/"network-quiet-config", os.O_CREAT|os.O_RDWR)
    try:
        if not take_exclusive(config, deadline):
            return {"state":"busy"}
        mark = read_quiet()
        if mark and quiet_remaining(mark)>0 and mark["id"] not in [*previous,token] and float(requested)<mark["requested"]:
            return {"state":"longer"}
        corrected = "service-clock" in options and mark and abs(quiet_remaining(mark)-float(seconds)) > 5
        if not mark or mark["id"] != token or corrected:
            left = float(seconds)
            mark = dict(id=token, boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                         requested=float(requested), monotonic_end=time.monotonic()+left, wall_end=time.time()+left)
            with tempfile.NamedTemporaryFile(mode="w",dir=cache,delete=False) as f:
                temp=f.name
                try:
                    json.dump(mark,f)
                    f.flush()
                    os.fsync(f.fileno())
                    os.replace(temp,cache/"network-quiet")
                finally:
                    if os.path.exists(temp): os.unlink(temp)
        # The second lock also drains detached HEAD workers from the previous build.
        for name in ("network-active","network-probe"):
            fd=checked_probe_file(cache/name,os.O_CREAT|os.O_RDWR)
            try:
                if not take_exclusive(fd,deadline):
                    return {"state":"busy"}
            finally:
                os.close(fd)
        return {"state":"drained","id":token,"wait_s":round(time.monotonic()-start,3), "remaining_s":quiet_remaining(mark)}
    finally:
        os.close(config)
print(json.dumps(install()))
"""
)


def sampled_service_clock():
    from .runtime_env import CLOCK_SKEW_TTL_SECONDS, clock_skew_report

    return clock_skew_report().get("age_s", float("inf")) <= CLOCK_SKEW_TTL_SECONDS


def drain(manager, row, worker, end, previous, token, until):
    from .compute_draft import service_time
    from .compute_fleet_look import on_machine

    again = f"Repeat dot_bridge compute quiet {worker} --until {until}."
    # The first response itself can supply a service clock sample. Correct that same
    # guest marker before acknowledging the window, including on a retry after a lost reply.
    for attempt in range(2):
        try:
            reply = on_machine(
                manager,
                row,
                [
                    "/usr/bin/python3",
                    "-IB",
                    "-c",
                    INSTALL,
                    str(max(0, end - service_time())),
                    str(end),
                    json.dumps(previous),
                    *(["service-clock"] if sampled_service_clock() else []),
                    token,
                ],
                5,
                strict=True,
            )
            result = json.loads(reply["stdout"]) if reply.get("exit_code") == 0 else {}
        except (OSError, ValueError, TypeError, KeyError, BridgeError):
            result = {}
        if not isinstance(result, dict):
            result = {}
        if result.get("state") == "longer":
            raise BridgeError(
                "Another controller has a longer quiet window. Use that controller to shorten it.", code="conflict"
            )
        waited = result.get("wait_s")
        if (
            result.get("state") != "drained"
            or result.get("id") != token
            or type(waited) not in (int, float)
            or not 0 <= waited <= 5
        ):
            raise BridgeError(
                f"The local timer is paused. The guest did not confirm its three-second probe drain. {again}",
                code="lease_busy",
            )
        left = end - service_time()
        guest_left = result.get("remaining_s")
        if type(guest_left) in (int, float) and sampled_service_clock() and abs(guest_left - max(left, 0)) > 5:
            if attempt == 0:
                continue
            raise BridgeError(
                f"The local timer is paused. The guest and service deadlines still differ. {again}", code="lease_busy"
            )
        if left <= 0:
            raise BridgeError(
                "The requested quiet window ended during the drain. Choose a later --until.", code="invalid_input"
            )
        return waited
