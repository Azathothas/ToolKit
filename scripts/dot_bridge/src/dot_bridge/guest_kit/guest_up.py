"""Manage one UML guest inside a lease-confined mount and PID namespace."""

import argparse
import contextlib
import json
import os
import re
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

# Also runs as a standalone, isolated Python program copied into the container.
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import podnet  # noqa: E402
import portal  # noqa: E402
import ssh_client  # noqa: E402
import verify  # noqa: E402

LEASE = Path("/workspace/lease")
VM = LEASE / "vm"
INBOX = LEASE / "in"
CONTROL = "guest.sock"
ACTIONS = ("up", "stop", "restart", "kill", "status", "ident", "router")
# Supervisor networks that run podnet route, and the route each one selects. "warp" is podnet with
# `via: warp`; "podnet" is podnet with `via: out` through the host proxy. passt is the last fallback.
ROUTES = {"warp": "warp", "podnet": "out"}
DEFAULT_VIA = "out"


STEP = {"name": None}
# A time of day comes first: 05:12:33 has the form of a part of an IPv6 address, and it is none.
_UNSAFE = re.compile(
    r"(?P<time>(?<![\w:])(?:\d{4}-\d\d-\d\dT)?[0-2]?\d:[0-5]\d:[0-5]\d(?=[.,+Z\s\])-]|$))|[a-z][a-z0-9+.-]*://\S+|\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b|\b[0-9a-f]{0,4}(?::[0-9a-f]{0,4}){2,7}\b|\S+@\S+",
    re.I,
)


def step(name):
    """Name the stage a later failure belongs to. Diagnostics report it beside the exception type."""
    STEP["name"] = name


def scrubbed(text, limit=240):
    """One bounded line without URLs, addresses or user@host forms."""
    if isinstance(text, bytes):
        text = text.decode(errors="replace")
    line = " ".join(_UNSAFE.sub(lambda found: found["time"] or "[redacted]", str(text or "")).split())
    return line[:limit]


def describe(exc):
    """Failing program, exit status and a scrubbed stderr tail; never argv, URLs or credentials."""
    if isinstance(exc, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
        cmd = exc.cmd if isinstance(exc.cmd, (list, tuple)) else [str(exc.cmd)]
        program = Path(str(cmd[0])).name if cmd else "command"
        if program == "ssh" and cmd and cmd[-1] != "root@127.0.0.1":
            words = str(cmd[-1]).split()
            program += " " + (Path(words[0]).name if words else "guest")
        if isinstance(exc, subprocess.TimeoutExpired):
            detail = f"{program} timed out after {int(exc.timeout or 0)} s"
        else:
            detail = f"{program} exited {exc.returncode}"
        stderr = (exc.stderr or b"") if isinstance(exc.stderr, bytes) else (exc.stderr or "").encode()
        lines = [scrubbed(line, 160) for line in stderr.decode(errors="replace").splitlines() if line.strip()]
        if lines:
            detail += ": " + " | ".join(lines[-2:])
    else:
        detail = scrubbed(str(exc)) or type(exc).__name__
    cause = exc.__cause__
    if cause is not None and cause is not exc and not isinstance(exc, subprocess.SubprocessError):
        detail += " (cause: " + type(cause).__name__ + ": " + describe(cause) + ")"
    return detail[:400]


class PodnetUnavailable(RuntimeError):
    """The optional router could not start or provide verified HTTPS egress."""

    def __init__(self, *args, network=None):
        super().__init__(*args)
        self.network = network


class NetworkOffline(RuntimeError):
    """The only permitted network failed. `running`: the guest goes on without it."""

    def __init__(self, *args, running=False):
        super().__init__(*args)
        self.running = running


class CapacityLost(ValueError):
    """The recorded guest no longer fits its parent cgroup or task affinity."""


class GuestStopped(RuntimeError):
    """The owned namespace is alive but its recorded guest kernel has exited."""


class GuestBusy(RuntimeError):
    """A check of the running guest got no answer in time because the guest is saturated (heavy disk or CPU work).

    Nothing about the guest changed: the caller keeps its last proof and asks again later (CMP-40)."""


# EX_TEMPFAIL. The PC maps it to a transient answer that keeps the lease's proof (compute_guest.GUEST_BUSY_EXIT).
BUSY_EXIT = 75
# Set while the supervisor answers check, ident or status for a guest that is already running.
PERIODIC = {"on": False}
SSH_CONNECT_S = 20
SSH_TRIES = 3
OUTPUT = "dot-bridge-output-6f0c1f9e"
_SSH_BUSY = ("timed out", "banner exchange", "connection reset", "connection closed by", "broken pipe")


def run(*argv, **kwargs):
    return subprocess.run(argv, check=True, **kwargs)


# A historical, digest-approved installer may still report a tailnet address.
# Filter its pipe before any bytes reach the lease log, including on failure.
FILTER_INSTALLER = r"""
import re,sys
endpoint = re.compile(rb"\b(?:100\.(?:6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])(?:\.[0-9]{1,3}){2}\b|"
                      rb"fd7a:115c:a1e0:[a-f0-9:.]+)", re.I)
source = sys.stdin.buffer
limit = 65536
while line := source.readline(limit + 1):
    if len(line) > limit:
        while line and not line.endswith(b"\n"):
            line = source.readline(limit)
        line = b"[oversized installer diagnostic omitted]\n"
    sys.stdout.buffer.write(endpoint.sub(b"[redacted]",line))
    sys.stdout.buffer.flush()
"""


def run_installer(cmd, log):
    with subprocess.Popen([sys.executable, "-IB", "-c", FILTER_INSTALLER], stdin=subprocess.PIPE, stdout=log) as scrub:
        try:
            run(*cmd, stdin=subprocess.DEVNULL, stdout=scrub.stdin, stderr=subprocess.STDOUT, timeout=900)
        finally:
            scrub.stdin.close()
            try:
                scrub.wait(timeout=5)
            except subprocess.TimeoutExpired:
                # An old installer may leave a descendant holding the write end.
                scrub.kill()
                scrub.wait()
            else:
                if scrub.returncode:
                    raise RuntimeError("guest installer log filter failed")


def ssh(*cmd, **kwargs):
    """One command in the guest over the pinned channel.

    A guest busy with heavy disk work can take longer than a few seconds to accept a connection or send its banner,
    so the connect budget is SSH_CONNECT_S (OpenSSH keeps the first -o value it reads). In a periodic check of a
    running guest, a connection that stays unanswered after SSH_TRIES attempts, or a command that runs past its
    timeout, raises GuestBusy instead of an error that reads as a changed or broken guest (CMP-40). A boot keeps the
    original errors, so podnet still falls back to passt."""
    if not kwargs.get("capture_output") and "stderr" not in kwargs:
        kwargs["stderr"] = subprocess.PIPE
    if kwargs.get("text"):
        cmd = (f"echo {OUTPUT};", *cmd)
    argv = [
        "/usr/bin/ssh",
        "-o",
        f"ConnectTimeout={SSH_CONNECT_S}",
        *ssh_client.strict_options(LEASE / "known_hosts"),
        "-i",
        str(VM / "key"),
        "-p",
        "2022",
        "root@127.0.0.1",
        *cmd,
    ]
    tries = SSH_TRIES if PERIODIC["on"] else 1
    for attempt in range(tries):
        try:
            result = run(*argv, **kwargs)
            if kwargs.get("text") and result.stdout:
                # The user's login files can print something before the command does.
                result.stdout = result.stdout.rpartition(OUTPUT + "\n")[2]
            return result
        except subprocess.TimeoutExpired as exc:
            if PERIODIC["on"]:
                raise GuestBusy(describe(exc)) from exc
            raise
        except subprocess.CalledProcessError as exc:
            if not PERIODIC["on"] or exc.returncode != 255 or not _busy_text(exc.stderr):
                raise
            if attempt + 1 == tries:
                raise GuestBusy("guest SSH did not answer: " + describe(exc)) from exc
            time.sleep(2)


def _busy_text(stderr):
    text = stderr.decode(errors="replace") if isinstance(stderr, bytes) else str(stderr or "")
    return any(reason in text.lower() for reason in _SSH_BUSY)


HOST_KEY_QUIET_S = 90
HOST_KEY_LIMIT_S = 600


def guest_progress():
    """A changing mark while the guest is still booting and writing its disk; None once its kernel is gone."""
    try:
        pid = int((VM / "run/linux.pid").read_text())
        if not (Path("/proc") / str(pid)).exists():
            return None
    except (FileNotFoundError, ValueError):
        return None
    mark = []
    for path in (VM / "root.ext4", VM / "run/console"):
        try:
            info = path.stat()
            mark.append((info.st_size, info.st_mtime_ns))
        except FileNotFoundError:
            mark.append(None)
    return tuple(mark)


def disk_host_key(clock=time.monotonic, sleep=time.sleep, progress=guest_progress):
    """Read the guest's host key from its disk once the guest has written it back (CMP-21, CMP-37).

    The key is created inside the running guest at first boot; debugfs on the disk image sees it only after
    the guest writes it back, which can take minutes. Keep waiting while the guest kernel runs and its disk
    or console keeps changing; give up after HOST_KEY_QUIET_S without progress, at HOST_KEY_LIMIT_S, or
    as soon as the kernel stops."""
    start = clock()
    quiet_since, last = start, progress()
    while True:
        try:
            # The image writes its public host keys into the seed before its SSH server starts. An older image does
            # not, and there only the disk has them.
            told = VM / "seed/rw/ssh-host-keys"
            if told.is_file():
                return ssh_client.told_key(told)
            return ssh_client.host_key(INBOX / "debugfs", VM / "root.ext4")
        except (ValueError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            now, mark = clock(), progress()
            waited = int(now - start)
            if mark is None:
                raise ValueError(f"guest kernel stopped before its SSH host key reached the disk ({waited} s)") from exc
            if mark != last:
                quiet_since, last = now, mark
            if now - quiet_since >= HOST_KEY_QUIET_S:
                raise ValueError(
                    f"guest SSH host key not on the guest disk after {waited} s; "
                    f"the guest made no progress for {int(now - quiet_since)} s"
                ) from exc
            if now - start >= HOST_KEY_LIMIT_S:
                raise ValueError(f"guest SSH host key not on the guest disk within {HOST_KEY_LIMIT_S} s") from exc
            sleep(2)


def pinned_key():
    """The guest host key pinned from the guest disk at first boot, or None before the first pin."""
    path = LEASE / "known_hosts"
    if path.is_symlink():
        raise ValueError("guest host key pin is not a regular file")
    try:
        line = path.read_bytes()
    except FileNotFoundError:
        return None
    fields = line.split()
    if (
        not line.endswith(b"\n")
        or len(fields) != 3
        or fields[0] != b"[127.0.0.1]:2022"
        or not re.fullmatch(rb"ssh-ed25519 [A-Za-z0-9+/]{68}", b" ".join(fields[1:]))
    ):
        raise ValueError("guest host key pin is damaged")
    return b" ".join(fields[1:])


def identity():
    # The guest disk is read once, before the first pin (CMP-21, CMP-37). Every later connection is checked against
    # that pin by OpenSSH (StrictHostKeyChecking=yes), which proves the running guest still holds the key. Reading the
    # disk image again while the guest wrote heavily stalled checks for minutes and failed them (CMP-40).
    key = pinned_key()
    if key is None:
        key = disk_host_key()
        ssh_client.pin(LEASE, key)
    machine = ssh("cat /etc/machine-id", capture_output=True, text=True, timeout=60).stdout.strip()
    if not re.fullmatch("[0-9a-f]{32}", machine):
        raise ValueError("invalid guest machine identity")
    # The host key and the machine id are the identity. The hostname is the user's: `name` is the allocated one.
    return {
        "host_key": key.decode(),
        "machine_id": machine,
        "name": json.loads((LEASE / "allocation.json").read_bytes())["name"],
    }


def measured_cpus(allocation):
    import sizing

    limits, affinity = sizing.measure(LEASE)
    if limits[0] < allocation["cpus"] or limits[1] < allocation["mem_mib"] * sizing.MIB:
        raise CapacityLost("container limits fell below the recorded guest size")
    return sorted(affinity)[: allocation["cpus"]]


def check_capacity():
    allocation = json.loads((LEASE / "allocation.json").read_bytes())
    intended = measured_cpus(allocation)
    try:
        pid = int((VM / "run/linux.pid").read_text())
        process = Path("/proc") / str(pid)
        owns_kernel = (process / "exe").samefile(VM / "bin/linux")
    except FileNotFoundError as exc:
        raise GuestStopped("guest kernel stopped") from exc
    if not owns_kernel:
        raise ValueError("running guest kernel ownership changed")
    if set(intended) != os.sched_getaffinity(pid):
        raise CapacityLost("guest affinity changed; restart with the recorded disk")


def guest_engine():
    engine = (VM / "engine").read_text().strip()
    if engine not in {"inproc", "smp", "one", "qemu"}:
        raise ValueError("unrecognized guest engine")
    return engine


def router_message():
    """Why the installer could not start the network program; empty when that was not the fault."""
    try:
        return ": " + scrubbed((VM / "run/router").read_text(), 200)
    except (OSError, UnicodeError):
        return ""


def kernel_arguments():
    """Words for a kernel that is older than every pin: a container that was baked before still starts its guest.
    That kernel patches system calls in the programs of the guest, and damages static musl programs after a signal
    handler returned (PodUtils/podnet#1029)."""
    words = (line.split() for line in (INBOX / "kit.pin").read_text().splitlines())
    kernel = next((row[1] for row in words if row[:1] == ["file=linux"]), None)
    return "" if kernel in verify.accepted(verify.read_pins(), "LINUX") else "uml_patch=0"


def seed_ca(config):
    """The proxy's certificate for the first boot too: the image takes it before the network, Docker and tailscaled
    start (podos vm/SEED.md). An older image ignores the file, and trust.py looks after the certificate in both."""
    import trust

    pem = trust.anchor((INBOX / "proxy-ca.pem").read_bytes(), config["ca_sha256"])
    folder = VM / "share/seed/ca"
    folder.mkdir(mode=0o755, parents=True, exist_ok=True)
    podnet.atomic_data(folder, "compute-proxy.crt", pem)
    (folder / "compute-proxy.crt").chmod(0o644)


def boot(network, config):
    step(f"verify guest inputs ({network})")
    verify.verify_kit(INBOX, podnet=network in ROUTES)
    allocation = json.loads((LEASE / "allocation.json").read_bytes())

    minimum_disk = int(Path("/releases/image-size").read_text())
    if minimum_disk <= 0 or allocation["disk_bytes"] < minimum_disk:
        raise ValueError("requested disk is smaller than the pinned guest image")
    aff = measured_cpus(allocation)
    cmd = [
        "taskset",
        "-c",
        ",".join(map(str, aff[: allocation["cpus"]])),
        "env",
        # The installer keeps the last arguments, so none has to be said too.
        "VM_CMDLINE=" + (kernel_arguments() or " "),
        "bash",
        str(INBOX / "setup.sh"),
        "up",
        "--ssh-port",
        "2022",
        "--keys",
        str(INBOX / "authorized_keys"),
        "--mem",
        str(allocation["mem_mib"]) + "M",
        "--disk",
        str(allocation["disk_bytes"]),
        "--name",
        allocation["name"],
        "--sync",
        "safe",
        "--engine",
        "inproc,smp,one,qemu",
    ]
    if (VM / "root.ext4").exists() and not (VM / "conf").is_file():
        raise RuntimeError("existing guest disk has no configuration")
    if network != "warp" or config.get("fallback", True):
        seed_ca(config)
    if network in ROUTES:
        podnet.save_settings(
            VM,
            os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy", ""),
            via=ROUTES[network],
            fallback=config.get("fallback", True),
        )
        kit = LEASE / "router-kit"
        kit.mkdir(mode=0o700, exist_ok=True)
        data = (HERE / "podnet.py").read_bytes()
        podnet.atomic_data(kit, "passt", data)
        (kit / "passt").chmod(0o755)
        import hashlib

        rows = []
        for line in (INBOX / "kit.pin").read_text().splitlines():
            if line.startswith("file="):
                name, digest, source = line[5:].split()[:3]
                if name != "passt":
                    rows.append(f"{digest} {name} {source}")
        rows.append(hashlib.sha256(data).hexdigest() + " passt -")
        podnet.atomic_data(kit, "SHA256SUMS", ("\n".join(rows) + "\n").encode())
        cmd.extend(["--kit", str(kit)])
    step(f"start guest ({network})")
    with portal.open_log(LEASE, "installer.log") as log:
        try:
            run_installer(cmd, log)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            if network in ROUTES:
                raise PodnetUnavailable(
                    f"guest did not start with podnet via {ROUTES[network]}{router_message()}"
                ) from exc
            raise
    if network == "passt":
        step("guest identity")
        identity()
        step("proxy forward (passt)")
        start_forward()
    return check_guest(network, config)


def retire_legacy_forward():
    """Retire the previous release's exact SSH client in this lease's PID namespace."""
    import signal

    if os.getpid() > 2 or Path.cwd() != LEASE or Path("/kit") != HERE:
        raise RuntimeError("cannot verify the guest proxy namespace")
    ssh_binary = Path("/usr/bin/ssh")
    before = [
        str(ssh_binary),
        *ssh_client.strict_options(LEASE / "known_hosts"),
        "-i",
        str(VM / "key"),
        "-p",
        "2022",
        "-o",
        "ExitOnForwardFailure=yes",
        "-fNT",
        "-R",
    ]
    for proc in Path("/proc").iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            fd = os.pidfd_open(int(proc.name))
        except ProcessLookupError:
            continue
        try:
            if not (proc / "exe").samefile(ssh_binary):
                continue
            argv = os.fsdecode((proc / "cmdline").read_bytes()).rstrip("\0").split("\0")
            if argv[:-2] == before and argv[-1] == "root@127.0.0.1" and argv[-2].startswith("127.0.0.1:3128:"):
                signal.pidfd_send_signal(fd, signal.SIGTERM)
                return True
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        finally:
            os.close(fd)
    return False


def start_forward():
    from urllib.parse import urlsplit

    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy", "")
    host = urlsplit(podnet.proxy_settings(proxy)["https_proxy"])
    port = host.port or (443 if host.scheme == "https" else 80)
    if host.scheme != "http" or host.username is not None or host.password is not None:
        raise ValueError("passt requires an HTTP forward proxy without URL credentials")
    # Retire only the master bound to our lease-private control socket.
    control_path = str(LEASE / "proxy-ssh.sock")
    retired_master = Path(control_path).is_socket()
    if retired_master:
        retired = subprocess.run(
            ["/usr/bin/ssh", "-F", "/dev/null", "-S", control_path, "-O", "exit", "root@127.0.0.1"],
            capture_output=True,
            timeout=10,
        )
        if retired.returncode:
            # A namespace exit can leave a socket inode with no listening master.
            # Never unlink a socket another process can still answer.
            with socket.socket(socket.AF_UNIX) as check:
                check.settimeout(2)
                try:
                    check.connect(control_path)
                except ConnectionRefusedError:
                    Path(control_path).unlink(missing_ok=True)
                except FileNotFoundError:
                    pass
                else:
                    raise RuntimeError("guest proxy master refused to retire")
    elif ssh("ss -Hltn 'sport = :3128'", capture_output=True, text=True, timeout=5).stdout.strip():
        retired_master = retire_legacy_forward()
        if not retired_master:
            raise RuntimeError("guest proxy port 3128 is occupied by an unverified listener")
    if retired_master:
        until = time.monotonic() + 10
        while ssh("ss -Hltn 'sport = :3128'", capture_output=True, text=True, timeout=5).stdout.strip():
            if time.monotonic() >= until:
                raise RuntimeError("previous guest proxy forward still owns port 3128")
            time.sleep(0.1)
    # The master and its reverse forward live only in this guest's PID namespace.
    run(
        "/usr/bin/ssh",
        "-M",
        "-S",
        control_path,
        *ssh_client.strict_options(LEASE / "known_hosts"),
        "-i",
        str(VM / "key"),
        "-p",
        "2022",
        "-o",
        "ExitOnForwardFailure=yes",
        "-fNT",
        "-R",
        f"127.0.0.1:3128:{host.hostname}:{port}",
        "root@127.0.0.1",
        timeout=20,
    )


def record_router(proc=Path("/proc")):
    """Record the passt process that this guest's installer started, for the listener proof (endpoint.py, PNT-1).

    The installer wrote passt's PID in this namespace. This adds its start time and the listeners on the guest SSH
    port while passt serves the guest."""
    import endpoint

    run_dir = VM / "run"
    spawned = int((run_dir / "passt.pid").read_text())
    text = (proc / str(spawned) / "stat").read_text()
    if not text[text.index("(") + 1 : text.rindex(")")].startswith("passt"):
        raise ValueError("guest router is not the spawned passt")
    found = endpoint.listeners(proc / "net")
    record = {"pid": spawned, "birth": endpoint.birth_of(text), "listeners": sorted(s[8:-1] for s in found)}
    podnet.atomic_data(run_dir, Path(endpoint.SPAWN_RECORD).name, json.dumps(record).encode())
    return record


def check_guest(network, config, observed=None):
    step(f"router ({network})")
    if network == "passt":
        record_router()
    if network in ROUTES:
        router_pid = VM / "run/passt.pid"
        try:
            alive = router_pid.is_file() and (Path("/proc") / str(int(router_pid.read_text())) / "exe").exists()
        except (OSError, ValueError):
            # A reused process ID that this user cannot inspect is not the router this lease started (PODNET1 drill:
            # the PermissionError escaped the fallback and ended the guest).
            alive = False
        if not alive:
            raise PodnetUnavailable(f"owned router stopped (podnet via {ROUTES[network]})")
    if observed is None:
        step("guest identity")
        try:
            observed = identity()
        except subprocess.CalledProcessError as exc:
            message = exc.stderr or ""
            if isinstance(message, bytes):
                message = message.decode(errors="replace")
            if network in ROUTES and any(
                reason in message.lower()
                for reason in ("connection refused", "connection timed out", "no route to host")
            ):
                raise PodnetUnavailable("guest router connectivity lost") from exc
            raise
    if network == "passt":
        step("proxy forward (passt)")
        probe = ssh("ss -Hltn 'sport = :3128'", capture_output=True, text=True, timeout=10)
        if not probe.stdout.strip():
            start_forward()
    step("guest trust")
    engine = guest_engine()
    # Supply the certificate as input, never as a command argument.
    cert = (INBOX / "proxy-ca.pem").read_bytes()
    # Fixed program path in the guest is unnecessary. Python reads its program via -c and the PEM via stdin.
    import shlex

    program = (HERE / "trust.py").read_text()
    import base64
    import hashlib

    allowed = []
    for path in (INBOX / "authorized_keys", VM / "key.pub"):
        fields = path.read_text().strip().split()
        if len(fields) < 2 or fields[0] != "ssh-ed25519":
            raise ValueError("invalid guest login key")
        allowed.append(hashlib.sha256(base64.b64decode(fields[1], validate=True)).hexdigest())
    argv = ["/usr/bin/python3", "-I", "-c", program, config["ca_sha256"], "passt" if network == "passt" else "podnet"]
    strict_warp, trusted = network == "warp" and not config.get("fallback", True), {}
    if strict_warp:
        argv[-1] = "warp"
    try:
        done = ssh(
            shlex.join([*argv, engine, *allowed]),
            input=cert,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=120,
        )
        said = getattr(done, "stderr", None)
        warned = [
            line
            for line in (said.decode(errors="replace").splitlines() if isinstance(said, bytes) else ())
            if line.startswith("guest-up: warning:")
        ]
        for line in warned:
            print(scrubbed(line), file=sys.stderr)
        if strict_warp:  # Its one warning. The PC shows it: stderr of the supervisor reaches nobody.
            trusted = {"proxy_trusted": bool(warned)}
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 127:
            raise
        # The user removed it. The guest and its SSH server still work, and its certificates stay as they are.
        print("guest-up: /usr/bin/python3 is missing in the guest: its settings were not checked", file=sys.stderr)
    # Under heavy writeback a sync can take minutes; in a periodic check that is a busy guest, not a failure.
    ssh("sync", timeout=120 if PERIODIC["on"] else 30)
    step(f"guest HTTPS egress ({network})")
    egress(network)
    if network in ROUTES:
        return {**observed, **trusted, "network": "podnet", "route": ROUTES[network], "engine": engine}
    return {**observed, "network": network, "engine": engine}


def watch_guest(network, config, observed=None):
    """check_guest for a guest that already runs. Without fallback a failed network is a report: nothing ends or
    restarts the guest for it, and the router connects again by itself."""
    try:
        return check_guest(network, config, observed)
    except (PodnetUnavailable, GuestBusy, subprocess.SubprocessError) as exc:
        # A way that drops packets ends in a timeout, which the probe alone would call a busy guest.
        egress_step = STEP["name"] == f"guest HTTPS egress ({network})"
        if config.get("fallback", True) or not (isinstance(exc, PodnetUnavailable) or egress_step):
            raise
        detail = describe(exc)[:180]
        try:
            seen = observed or identity()
        except (GuestStopped, GuestBusy):
            raise
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
            raise exc from None
        if network in ROUTES:
            seen = {**seen, "network": "podnet", "route": ROUTES[network]}
        else:
            seen = {**seen, "network": network}
        return {**seen, "engine": guest_engine(), "offline": detail}


def installer_tries():
    """The installer's supervisor in this namespace goes on trying to start the router and the guest."""
    if (VM / "run/stop").exists() or (VM / "run/off").exists():
        return False
    try:
        pid = int((VM / "run/super.pid").read_text())
        return b"_run" in (Path("/proc") / str(pid) / "cmdline").read_bytes().split(b"\0")
    except (OSError, ValueError):
        return False


def way_out(name):
    return (
        f"If it stays so, run dot_bridge compute guest kill {name}, then compute guest up {name}. "
        "That ends its programs."
    )


def strict(root):
    try:
        return not json.loads((root / "settings.json").read_bytes()).get("fallback", True)
    except (OSError, ValueError):
        return False


# The guest's packages are its user's: take the program that is there.
FETCH = (
    'if [ -x /usr/bin/python3 ]; then exec /usr/bin/python3 -I -c "$1" "$2"; fi; '
    'exec curl -fsSL --max-time 20 -o /dev/null "$2"'
)


def egress(network):
    """Verified HTTPS from inside the guest."""
    import shlex

    import trust

    try:
        ssh(
            shlex.join(["sh", "-c", FETCH, "_", trust.HTTPS_PROBE, "https://pypi.org/simple/pip/"]),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=30,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        if isinstance(exc, subprocess.CalledProcessError) and exc.returncode == 127:
            # The user removed both programs. That says nothing about the router, and no other network can do better.
            print("guest-up: python3 and curl are missing in the guest: its HTTPS was not checked", file=sys.stderr)
            return
        egress_failure(network, exc)


def egress_failure(network, exc):
    """Raise for a failed egress probe. Only a periodic check treats curl's own timeout (exit 28) as a busy guest:
    restarting a saturated guest on passt would end its work (CMP-40). Other failures keep the podnet fallback."""
    if PERIODIC["on"] and isinstance(exc, subprocess.CalledProcessError) and exc.returncode == 28:
        raise GuestBusy("guest HTTPS egress timed out: " + describe(exc)) from exc
    if network in ROUTES:
        raise PodnetUnavailable(f"podnet egress unavailable via {ROUTES[network]}") from exc
    raise exc


ROUTER_AGAIN_S = 240


def restart_router(clock=time.monotonic, sleep=time.sleep):
    """End the router. Only the installer's supervisor starts it again, with a new route file. The guest goes on."""
    import signal

    pid = VM / "run/passt.pid"
    before = pid.read_text()
    import endpoint

    fd = os.pidfd_open(int(before))
    try:
        if endpoint.router(LEASE, verify.read_pins())["pid"] != int(before):
            raise ValueError("The recorded process is not this guest's router. Check the guest status.")
        (VM / "run/router-asked").touch()
        signal.pidfd_send_signal(fd, signal.SIGTERM)
    finally:
        os.close(fd)
    until = clock() + ROUTER_AGAIN_S
    while True:
        sleep(1)
        try:
            if pid.read_text() != before:
                return identity()
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            pass
        if clock() >= until:
            raise RuntimeError("guest router did not come back")


def supervisor():
    # bwrap terminates all remaining processes in its private PID namespace when this command exits.
    if os.getpid() > 2 or Path.cwd() != LEASE or Path("/kit") != HERE:
        raise RuntimeError("invalid guest namespace")
    settings = json.loads((LEASE / "settings.json").read_bytes())
    active, down = None, None
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(LEASE / CONTROL))
        listener.listen(1)
        while True:
            conn, _ = listener.accept()
            with conn, conn.makefile("rb") as stream:
                if struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1] != os.getuid():
                    continue
                action = stream.readline(32).strip().decode("ascii")
                # A check of a guest that is already up reports a saturated guest as busy (CMP-40); a boot does not.
                PERIODIC["on"] = action in ("check", "status", "ident")
                try:
                    if action in ("passt", *ROUTES):
                        reply = boot(action, settings)
                        active, down = action, None
                    elif action == "check":
                        if active:
                            verify.verify_kit(INBOX, podnet=active in ROUTES)
                            try:
                                check_capacity()
                            except GuestStopped:
                                # Between two lives. A kill here would end the installer's own retries.
                                if not (strict(LEASE) and installer_tries()):
                                    raise
                                reply = {"state": "starting"}
                            else:
                                if active == "passt":
                                    identity()
                                    start_forward()
                                reply = watch_guest(active, settings)
                                down = reply.get("offline")
                        else:
                            reply = {"state": "idle"}
                    elif action == "router":
                        reply = watch_guest(active, settings, restart_router())
                        down = reply.get("offline")
                    elif action in ("status", "ident"):
                        reply = identity()
                        if active:
                            reply["network"] = active
                        if down:
                            reply["offline"] = down  # Only a check says that the network is back.
                        if active == "passt":
                            record_router()
                    elif action == "stop":
                        ssh("sync", timeout=30)
                        ssh("systemctl --no-block poweroff", timeout=30)
                        until = time.monotonic() + 100
                        while not (VM / "run/off").exists():
                            if time.monotonic() >= until:
                                raise RuntimeError("guest did not confirm poweroff")
                            time.sleep(0.2)
                        reply = {"state": "stopped"}
                    elif action == "kill":
                        reply = {"state": "killed"}
                    else:
                        raise ValueError("unknown command")
                except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
                    # Diagnostics must not contain argv, URLs or credentials: describe() keeps the
                    # program name, exit status, the stage and a scrubbed stderr tail only.
                    reply = {"error": type(exc).__name__, "detail": describe(exc), "step": STEP["name"] or action}
                    if isinstance(exc, PodnetUnavailable):
                        reply["network"] = action if action in ROUTES else active
                    print(
                        f"guest-up: {action} failed at {reply['step']}: {reply['detail']}", file=sys.stderr, flush=True
                    )
                STEP["name"] = None
                PERIODIC["on"] = False
                try:
                    conn.sendall(json.dumps(reply).encode() + b"\n")
                except BrokenPipeError:
                    pass
                if action in ("stop", "kill") and "error" not in reply:
                    return


def last_end(root):
    """How the last life of this guest ended, from the installer's own bounded record; None when there is none."""
    try:
        with (root / "vm/ends.jsonl").open("rb") as stream:
            stream.seek(max(0, os.fstat(stream.fileno()).st_size - 8192))
            row = json.loads(stream.read().splitlines()[-1])
        return {
            "at": scrubbed(row["at"], 20),
            "lived_s": int(row["lived_s"]),
            "cause": scrubbed(row["cause"], 300),
            "console": scrubbed(row["console"], 300),
            "evidence": scrubbed(row["evidence"], 60),
        }
    except (OSError, ValueError, LookupError, TypeError):
        return None


SUPERVISOR_QUEUE_S = 60


def call(root, action, *, clock=time.monotonic, sleep=time.sleep):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(1000)
        until = clock() + SUPERVISOR_QUEUE_S
        while True:
            try:
                client.connect(str(root / CONTROL))
                break
            except BlockingIOError as exc:
                # The supervisor answers one request at a time and its queue is full: it is still working on another
                # request for this guest. That is a busy guest, not a failed one (CMP-40).
                if clock() >= until:
                    raise GuestBusy("the guest supervisor is still answering another request") from exc
                sleep(1)
        pid, uid, _ = struct.unpack("3i", client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        proc = Path("/proc") / str(pid)
        if uid != os.getuid() or not (proc / "cwd").samefile(root) or (proc / "ns/pid").samefile("/proc/self/ns/pid"):
            raise ValueError("guest supervisor ownership changed")
        import select

        # Acquire a stable process reference before asking this specific supervisor to exit.
        fd = os.pidfd_open(pid)
        try:
            client.sendall(action.encode() + b"\n")
            with client.makefile("rb") as response:
                result = json.loads(response.readline(4096))
            if "error" not in result and action in ("kill", "stop") and not select.select([fd], [], [], 10)[0]:
                raise TimeoutError("guest supervisor did not exit")
        finally:
            os.close(fd)
    raise_for(result)
    return result


def raise_for(result):
    """Turn a supervisor error reply into the matching exception, keeping its stage and detail."""
    where = f" at {result['step']}" if result.get("step") else ""
    detail = f": {result['detail']}" if result.get("detail") else ""
    if result.get("error") == "CapacityLost":
        raise CapacityLost("guest allocation or effective affinity changed" + detail)
    if result.get("error") == "GuestStopped":
        raise GuestStopped("guest kernel stopped" + detail)
    if result.get("error") == "GuestBusy":
        raise GuestBusy("guest busy" + where + detail)
    if result.get("error") == "PodnetUnavailable":
        network = result.get("network") if result.get("network") in ROUTES else None
        raise PodnetUnavailable("podnet egress or startup failed" + where + detail, network=network)
    if "error" in result:
        raise RuntimeError("guest operation failed: " + result["error"] + where + detail)


def _ppid(stat_text):
    # "pid (comm) state ppid ..." where comm may contain spaces or parentheses.
    return int(stat_text.rsplit(")", 1)[1].split()[1])


def stale_namespaces(root, proc_root=Path("/proc")):
    """Namespace sessions of this lease: the bwrap monitors whose argv binds this lease's private tmp."""
    marker = os.fsencode(str(root / "tmp"))
    found = []
    for proc in proc_root.iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            if proc.stat().st_uid != os.getuid():
                continue
            argv = (proc / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if argv and Path(os.fsdecode(argv[0])).name == "bwrap" and marker in argv:
            found.append(int(proc.name))
    return sorted(found)


def reap_namespaces(root, proc_root=Path("/proc"), kill=os.kill):
    """End leftover sessions of this lease before a new one starts (CMP-18).

    A namespace's first process is the bwrap monitor's direct child; killing it makes the kernel end every
    process in that PID namespace (guest kernel, router, RAM decoys, proxy forward). Then the monitor goes."""
    import signal

    monitors = stale_namespaces(root, proc_root)
    if not monitors:
        return []
    children = []
    for proc in proc_root.iterdir():
        if proc.name.isdecimal():
            try:
                if _ppid((proc / "stat").read_text()) in monitors:
                    children.append(int(proc.name))
            except (OSError, ValueError, IndexError):
                continue
    for pid in [*children, *monitors]:
        try:
            kill(pid, getattr(signal, "SIGKILL", 9))
        except ProcessLookupError:
            pass
    return monitors


def spawn(root):
    if os.getuid() == 0:
        raise ValueError("guest requires a non-root container user")
    podnet.private_directory(root / "in")
    for sub in ("tmp", "vm"):
        (root / sub).mkdir(mode=0o700, exist_ok=True)
        podnet.private_directory(root / sub)
    # Mount the package read-only. The private installer only sees this lease's PID table and writable files.
    baked_helper = root.parent / "compute-guest-in/bwrap"
    argv = [
        str(baked_helper) if baked_helper.is_file() else "bwrap",
        "--unshare-user",
        "--uid",
        str(os.getuid()),
        "--gid",
        str(os.getgid()),
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--new-session",
        "--cap-drop",
        "ALL",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
    ]
    for name in ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc", "/sys"):
        if Path(name).exists():
            argv.extend(["--ro-bind", name, name])
    argv.extend(
        [
            "--bind",
            str(root),
            str(LEASE),
            "--ro-bind",
            str(root / "in"),
            str(INBOX),
            "--ro-bind",
            str(HERE),
            "/kit",
            "--ro-bind",
            str(HERE / "ssh_client.py"),
            "/tools/ssh",
            "--ro-bind",
            str(HERE / "pins.env"),
            str(LEASE / "pins.env"),
            "--bind",
            str(root / "tmp"),
            "/tmp",
            "--chdir",
            str(LEASE),
            "--setenv",
            "PATH",
            "/tools:/usr/bin:/bin",
            "--setenv",
            "HOME",
            str(LEASE),
            "--setenv",
            "DOT_BRIDGE_GUEST_HOME",
            str(VM),
        ]
    )
    # The original private installer defaults to a fixed directory beneath HOME.
    # Mount the compatibility path only for its accepted digest.
    import hashlib

    if hashlib.sha256((root / "in/setup.sh").read_bytes()).hexdigest() != verify.read_pins()["PIN_SETUP_SH"]:
        argv.extend(["--bind", str(root / "vm"), str(LEASE / ".colab-vm")])
    for tool in ("debugfs", "e2fsck", "resize2fs"):
        argv.extend(["--ro-bind", str(root / "in" / tool), "/tools/" + tool])
    # Pass proxy settings through the environment so their values are absent from the process command line.
    env = {
        key: os.environ[key]
        for key in ("PATH", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "SSL_CERT_FILE")
        if key in os.environ
    }
    cache = root.parent / "compute-guest-in/releases"
    podnet.private_directory(cache)
    argv.extend(["--ro-bind", str(cache), "/releases", "--ro-bind", str(HERE / "release_cache.py"), "/tools/curl"])
    if env.get("SSL_CERT_FILE"):
        bundle = Path(env["SSL_CERT_FILE"]).resolve(strict=True)
        if not bundle.is_file():
            raise ValueError("invalid container certificate bundle")
        argv.extend(["--ro-bind", str(bundle), "/tls/bundle.pem", "--setenv", "SSL_CERT_FILE", "/tls/bundle.pem"])
    argv.extend(["/usr/bin/python3", "-IB", "/kit/guest_up.py", "_serve"])
    (root / CONTROL).unlink(missing_ok=True)
    with portal.open_log(root, "namespace.log") as log:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True, env=env)
    for _ in range(100):
        if proc.poll() is not None:
            raise RuntimeError("guest namespace failed to start")
        if (root / CONTROL).exists():
            return proc
        time.sleep(0.1)
    proc.terminate()
    raise TimeoutError("guest namespace did not start")


def main(*, receipt=False):
    import fcntl

    if sys.argv[1:] == ["_serve"]:
        supervisor()
        return
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=ACTIONS)
    parser.add_argument("--lease", required=True)
    parser.add_argument("--net", choices=("passt", "podnet"))
    parser.add_argument("--ram-percent", type=int, choices=(80, 90))
    parser.add_argument("--size")
    parser.add_argument("--ca-sha256")
    parser.add_argument("--no-fallback", dest="fallback", action="store_false", default=None)
    parser.add_argument("--via", choices=podnet.VIAS)
    args = parser.parse_args()
    if not re.fullmatch("env-[0-9a-f]{32}", args.lease):
        parser.error("invalid lease handle")
    root = Path("/workspace") / args.lease
    podnet.private_directory(root)
    os.umask(0o077)
    with os.fdopen(os.open(root / "guest.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = answer(root, args, receipt=receipt)
        if (end := last_end(root)) is not None:
            result["guest_end"] = end
        if "host_key" in result:
            import endpoint

            result.update(endpoint.router(root, verify.read_pins()))
            with contextlib.suppress(OSError, ValueError):
                result["wish"] = json.loads((root / "settings.json").read_bytes()).get("via", "out")
            # Which life of the guest this is: the installer notes its start. A new router alone does not change it.
            with contextlib.suppress(OSError):
                result["life"] = (root / "vm/life").read_text().strip()
            if not receipt:
                import base64
                import hashlib

                wire = base64.b64decode(result.pop("host_key").split()[1], validate=True)
                result["host_fingerprint"] = "SHA256:" + base64.b64encode(
                    hashlib.sha256(wire).digest()
                ).decode().rstrip("=")
        print(json.dumps(result))


def answer(root, args, *, receipt=False):
    """Run one lifecycle action. A busy guest ends the program with BUSY_EXIT and a one-line reason (CMP-40)."""
    try:
        return lifecycle(root, args)
    except NetworkOffline as exc:
        if not receipt:
            raise
        return {"error": "guest_network_offline", **({"running": True} if exc.running else {})}
    except CapacityLost:
        if not receipt:
            raise
        return {"error": "guest_capacity_changed"}
    except GuestBusy as exc:
        print(
            "guest-up: busy: " + scrubbed(str(exc), 300) + ". Wait 30 seconds and retry.", file=sys.stderr, flush=True
        )
        raise SystemExit(BUSY_EXIT) from None


SETTINGS = ("net", "size", "ram_percent", "ca_sha256", "via", "fallback")


def check_settings(config, args):
    # Settings saved before the route choice existed used podnet via the host proxy.
    for key in SETTINGS:
        saved = config.get(key, {"via": "out", "fallback": True}.get(key))
        if getattr(args, key, None) is not None and getattr(args, key) != saved:
            if key == "fallback":
                raise ValueError("This disk allows fallback. Use compute up --no-fallback on a new lease.")
            if key == "via":
                raise ValueError(
                    "Guest route settings differ from the existing lease. Use compute up --via on a new lease to change routes, or omit --via to keep this disk’s route."
                )
            if key == "ca_sha256":
                raise ValueError("Guest CA differs from the existing lease. Verify the original CA fingerprint.")
            flag = "--" + key.replace("_", "-")
            raise ValueError(
                f"Guest settings differ from the existing lease. For this disk, omit {flag} to keep its saved value."
            )


def chain(config, failed=None):
    """The networks to try in order: podnet via WARP (when selected), podnet via the host proxy, then passt."""
    if config["net"] != "podnet":
        return ["passt"]
    networks = (["warp"] if config.get("via", "out") == "warp" else []) + ["podnet", "passt"]
    if not config.get("fallback", True):
        return [] if failed else networks[:1]
    if failed is not None:
        networks = networks[networks.index(failed) + 1 :] if failed in networks else ["passt"]
    return networks


def tailnet_changed(root, action):
    """The bridge says whether this guest is in a tailnet or about to join one (podnet.ASKED)."""
    answer, road = os.environ.get("DOT_BRIDGE_GUEST_TAILNET"), os.environ.get("DOT_BRIDGE_GUEST_ROAD")
    if action == "up" and road:
        (root / "vm").mkdir(mode=0o700, exist_ok=True)
        podnet.atomic_data(root / "vm", podnet.ROAD, road.encode())  # For the next start of the router.
    if action != "up" or answer not in ("yes", "no"):
        return False
    (root / "vm").mkdir(mode=0o700, exist_ok=True)
    return podnet.ask_tailnet(root / "vm", answer)


def lifecycle(root, args):
    action = args.action
    changed = tailnet_changed(root, action)
    failed = None
    failures = []
    try:
        # A listening supervisor with an unresponsive guest still owns the namespace.
        if action != "up":
            result = call(root, "stop" if action == "restart" else action)
            if action != "restart":
                return result
        else:
            saved = root / "settings.json"
            if saved.exists():
                check_settings(json.loads(saved.read_bytes()), args)
            result = call(root, "check")
            if result.get("state") == "starting":
                raise NetworkOffline(
                    "Guest has no network. Its installer starts the router and the guest again by itself. "
                    + way_out(root.name)
                )
            if result.get("state") != "idle":
                # Its router has to open a WARP session, or to give up the one it has.
                return call(root, "router") if changed and result.get("route") == "out" else result
            call(root, "kill")
    except GuestStopped:
        if action != "up":
            raise
        call(root, "kill")
    except PodnetUnavailable as exc:
        if action != "up":
            raise
        if strict(root):  # Only a running guest is asked to check: it stays.
            raise NetworkOffline(
                f"Guest has no network. {str(exc)[:300]}. It keeps running and its router connects again by itself. "
                + way_out(root.name),
                running=True,
            ) from exc
        call(root, "kill")
        failed = exc.network or "podnet"
        failures.append({"route": ROUTES[failed], "detail": str(exc)[:400]})
    except (FileNotFoundError, ConnectionRefusedError):
        if action in ("kill", "stop", "status"):
            if action != "status":
                reap_namespaces(root)
            return {"state": "stopped"}
        if action in ("ident", "router"):
            raise
    settings_path = root / "settings.json"
    if settings_path.exists():
        config = json.loads(settings_path.read_bytes())
        check_settings(config, args)
    else:
        if not re.fullmatch(r"[0-9a-f]{64}", args.ca_sha256 or ""):
            raise ValueError("expected independently supplied CA SHA-256")
        config = dict(
            net=args.net or "podnet",
            size=args.size,
            ram_percent=args.ram_percent or 80,
            ca_sha256=args.ca_sha256,
            via=getattr(args, "via", None) or DEFAULT_VIA,
            fallback=getattr(args, "fallback", None) is not False,
        )
        if (root / "vm/root.ext4").exists():
            raise ValueError("existing guest disk lost its settings")
        import trust

        trust.anchor((root / "in/proxy-ca.pem").read_bytes(), config["ca_sha256"])
    plan = root / "allocation.json"
    if not plan.exists():
        argv = [sys.executable, "-IB", str(HERE / "sizing.py"), "--ram-percent", str(config["ram_percent"])]
        if config["size"]:
            argv += ["--size", config["size"]]
        data = run(*argv, capture_output=True).stdout
        podnet.atomic_data(root, plan.name, data)
    if not settings_path.exists():
        podnet.atomic_data(root, settings_path.name, json.dumps(config).encode())
    inspect_exit = f"Run dot_bridge compute guest status {root.name} on the PC to inspect the last guest exit."
    for net in chain(config, failed):
        try:
            verify.verify_kit(root / "in", podnet=net in ROUTES)
        except (ValueError, FileNotFoundError):
            if net in ROUTES:
                failures.append({"route": ROUTES[net], "detail": "podnet inputs unverified"})
                continue
            raise
        reap_namespaces(root)
        spawn(root)
        try:
            result = call(root, net)
            if failures:
                # Each skipped route and its cause, so the status names why this guest runs on a fallback.
                result["fallback"] = failures
            return result
        except PodnetUnavailable as exc:
            call(root, "kill")
            reap_namespaces(root)
            if net not in ROUTES:
                raise PodnetUnavailable(f"{exc}. {inspect_exit}", network=exc.network) from exc
            failures.append({"route": ROUTES[net], "detail": str(exc)[:400]})
        except Exception as exc:
            call(root, "kill")
            reap_namespaces(root)
            if isinstance(exc, (CapacityLost, GuestBusy, GuestStopped)):
                raise
            if failures:
                # The fallback hides the earlier causes; report them too.
                causes = "; ".join(f"podnet via {f['route']} failed: {f['detail']}" for f in failures)
                raise RuntimeError(f"{causes[:280]}; {net} fallback failed: {str(exc)[:240]}. {inspect_exit}") from exc
            raise RuntimeError(f"{net} startup failed: {str(exc)[:400]}. {inspect_exit}") from exc
    if not config.get("fallback", True):
        raise NetworkOffline(
            f"Guest has no network. {failures[-1]['detail']}. Run dot_bridge compute guest restart {root.name}."
        )
    raise RuntimeError(f"Guest failed on all configured networks. {inspect_exit}")


if __name__ == "__main__":
    main()
