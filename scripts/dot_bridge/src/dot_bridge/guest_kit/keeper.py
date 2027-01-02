#!/usr/bin/python3 -I
"""Container-side start and stop for a sealed keeper. Only a start pipe conveys its identity."""

import base64
import contextlib
import fcntl
import grp
import hashlib
import json
import os
import pwd
import re
import resource
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

RUN = Path("/run/dot-bridge-keeper")
STORE = Path("/var/lib/dot-bridge-keeper")
USER = "dot-bridge-keeper"
BOOT = Path("/proc/sys/kernel/random/boot_id")


def authority(url):
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
        or not re.fullmatch(r"[a-z0-9.-]+", host)
    ):
        raise ValueError("Invalid wire URL. Supply the signed generation's base URL.")
    return f"{host}:{parsed.port or 443}"


def router_config(run, url):
    return f"""state_dir: {run}/router
control: unix:{run}/control
networks:
  warp: warp
guests:
  - wire: unix-eth:{run}/net.sock
    name: keeper
    net: 192.168.127.0/24
    via: warp
    mtu: 1500
    dns: fake
    egress: restricted
    block_host: true
    allow_domains:
      - {authority(url)}
    publish:
      - 127.0.0.1:7070=192.168.127.2:7070
"""


def private(path):
    path.mkdir(mode=0o711, exist_ok=True)
    info = path.lstat()
    if path.resolve() != path or not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError("Unsafe keeper directory. Restore root ownership and permissions.")
    path.chmod(0o711)


def stage(source, target, digest, mode):
    """Hash exactly the copy that will run, including when the guest changes a kit file."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with (
        os.fdopen(os.open(source, flags), "rb") as src,
        tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as out,
    ):
        try:
            if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
                raise ValueError(f"{target.name} is not a regular file. Reinstall the pinned payload.")
            shutil.copyfileobj(src, out)
            out.flush()
            out.seek(0)
            if hashlib.file_digest(out, "sha256").hexdigest() != digest:
                raise ValueError(f"{target.name} digest mismatch. Reinstall the pinned payload.")
            os.fchmod(out.fileno(), mode)
            os.replace(out.name, target)
        finally:
            Path(out.name).unlink(missing_ok=True)


def kernel_identity(guest_uid):
    try:
        entry = pwd.getpwnam(USER)
    except KeyError:
        subprocess.run(
            ["useradd", "--system", "--user-group", "--no-create-home", "--shell", "/usr/sbin/nologin", USER],
            check=True,
        )
        entry = pwd.getpwnam(USER)
    if entry.pw_uid in (0, guest_uid) or entry.pw_shell != "/usr/sbin/nologin":
        raise ValueError("Keeper UID is shared or permits login. Provision its dedicated system user.")
    # UML re-execs. Distinct unprivileged real/effective GIDs keep secure-exec
    # dump protection on each exec, including an executable on a memfd.
    real_group = USER + "-real"
    try:
        real = grp.getgrnam(real_group)
    except KeyError:
        subprocess.run(["groupadd", "--system", real_group], check=True)
        real = grp.getgrnam(real_group)
    if real.gr_gid in (0, entry.pw_gid) or real.gr_mem or any(p.pw_gid == real.gr_gid for p in pwd.getpwall()):
        raise ValueError("Keeper real group is shared. Provision a private system group.")
    if (
        entry.pw_gid == 0
        or grp.getgrgid(entry.pw_gid).gr_mem
        or any(p.pw_name != USER and (p.pw_uid == entry.pw_uid or p.pw_gid == entry.pw_gid) for p in pwd.getpwall())
    ):
        raise ValueError("Keeper account is shared. Provision a private system user and group.")
    return entry.pw_uid, entry.pw_gid, real.gr_gid


def proc_fields(pid):
    return (Path("/proc") / str(pid) / "stat").read_bytes().rsplit(b")", 1)[1].split()


def birth(pid):
    return proc_fields(pid)[19].decode("ascii")


def guest(root):
    pid = int((root / "vm/run/linux.pid").read_text())
    proc = Path("/proc") / str(pid)
    if not (proc / "exe").samefile(root / "vm/bin/linux"):
        raise ValueError("No running kit guest at this lease. Start its guest before the keeper.")
    return int(next(s.split()[2] for s in (proc / "status").read_text().splitlines() if s.startswith("Uid:")))


def mounts():
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        fields = line.split()
        if fields[fields.index("-") + 1] == "tmpfs":
            yield fields[2], Path(fields[4]), fields[5].split(",")


def memory_backing(pid):
    """Check the full physical memory mapping, before releasing a console receipt."""
    ram = {tuple(map(int, dev.split(":"))) for dev, _, _ in mounts()}
    for line in (Path("/proc") / str(pid) / "maps").read_text().splitlines():
        fields = line.split(maxsplit=5)
        if len(fields) != 6:
            continue
        span, perm, offset, device, _, name = fields
        first, last = (int(v, 16) for v in span.split("-"))
        if last - first == 128 << 20 and perm[3] == "s" and int(offset, 16) == 0:
            if name.startswith("/memfd:") or tuple(int(v, 16) for v in device.split(":")) in ram:
                return
    raise ValueError("UML RAM is unverified. Provide an executable tmpfs for keeper memory.")


def memory_directory(uid, gid, stack):
    if len(Path("/proc/swaps").read_text().splitlines()) > 1:
        raise ValueError("Swap is enabled. Disable disk swap before starting a credential keeper.")
    for _, path, options in mounts():
        if path in (RUN, Path("/run"), Path("/dev/shm"), Path("/tmp")) and "noexec" not in options:
            temp = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=path)))
            os.chown(temp, uid, gid)
            return temp
    # The pinned kernel may allocate a memfd. Do not supply a disk directory as TMPDIR.
    return Path("/proc/keeper-no-disk")


@contextlib.contextmanager
def child(argv, **kwargs):
    p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, start_new_session=True, **kwargs)
    try:
        yield p
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(p.pid, signal.SIGKILL)
        p.wait()


def exited(process):
    # Leave the leader waitable until child() removes its whole process group.
    return os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


def life(cfg, announce):
    root, payload = Path(cfg["lease_root"]), Path(cfg["payload"])
    uid, gid, real_gid = kernel_identity(guest(root))
    if Path("/proc/sys/fs/suid_dumpable").read_text().strip() != "0":
        raise ValueError("Protected executables are dumpable. Set fs.suid_dumpable to 0.")
    drop = [
        "setpriv",
        "--reuid",
        str(uid),
        "--rgid",
        str(real_gid),
        "--egid",
        str(gid),
        "--clear-groups",
        "--pdeathsig",
        "SIGKILL",
        "--no-new-privs",
        "--inh-caps=-all",
        "--ambient-caps=-all",
        "--bounding-set=-all",
    ]
    subprocess.run([*drop, "true"], check=True)
    for name, src, mode in (
        ("linux", root / "vm/bin/linux", 0o111),
        ("podnet", root / "in/podnet", 0o500),
        ("keeper", payload / "keeper", 0o555),
        ("keeper.cpio.gz", payload / "keeper.cpio.gz", 0o444),
    ):
        stage(src, STORE / name, cfg["digests"][name], mode)
    with contextlib.ExitStack() as stack:
        vm = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=RUN)))
        os.chown(vm, uid, gid)
        mem = memory_directory(uid, gid, stack)
        wire = RUN / "net.sock"
        ready = RUN / "ready.json"
        for p in (ready, wire, RUN / "control"):
            p.unlink(missing_ok=True)
        route = RUN / "route.yml"
        route.write_text(router_config(RUN, cfg["base_url"]))
        router = stack.enter_context(
            child(
                [
                    "setpriv",
                    "--pdeathsig",
                    "SIGKILL",
                    STORE / "podnet",
                    "route",
                    "--config",
                    route,
                    "--ready-file",
                    ready,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        )
        deadline = time.monotonic() + 90
        while not ready.is_file() or not wire.is_socket():
            if exited(router) or time.monotonic() >= deadline:
                raise ValueError("Restricted router did not start. Verify the kit and WARP connectivity.")
            time.sleep(0.05)
        os.chown(wire, uid, gid)
        wire.chmod(0o600)
        kernel = stack.enter_context(
            child(
                [
                    *drop,
                    STORE / "linux",
                    "mem=128M",
                    "seccomp=on",
                    f"initrd={STORE}/keeper.cpio.gz",
                    "rdinit=/init",
                    f"uml_dir={vm}",
                    "umid=keeper",
                    "con0=null,fd:1",
                    "con=null",
                    "quiet",
                    "panic=1",
                    f"keeper.pc={cfg['pc']}",
                    f"keeper.authority={authority(cfg['base_url'])}",
                    f"vec0:transport=bess,dst={wire},mac=5a:94:ef:e4:0c:ef,mtu=1500",
                ],
                cwd=vm,
                env={"PATH": "/usr/bin:/bin", "HOME": str(vm), "TMPDIR": str(mem)},
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
        )
        record_pid(RUN / "kernel.json", kernel.pid)
        with selectors.DefaultSelector() as events:
            events.register(kernel.stdout, selectors.EVENT_READ)
            buffer = b""
            hello = False
            deadline = time.monotonic() + 90
            while not exited(router) and not exited(kernel):
                if not hello and time.monotonic() >= deadline:
                    raise ValueError("Keeper boot timed out. Verify the kernel and image pins.")
                if not events.select(0.2):
                    continue
                chunk = os.read(kernel.stdout.fileno(), 4096)
                if not chunk:
                    break
                lines = (buffer + chunk).split(b"\n")
                buffer = lines.pop()[-4096:]
                for line in lines:
                    if hello or not line.startswith(b'{"ok":true,'):
                        continue
                    record = json.loads(line)
                    if (
                        not record["status"]["empty"]
                        or hashlib.sha256(base64.b64decode(record["public"], validate=True)).hexdigest()
                        != record["start"]
                    ):
                        raise ValueError("Invalid keeper start receipt. Replace the keeper image.")
                    memory_backing(kernel.pid)
                    if (Path("/proc") / str(kernel.pid) / "environ").stat().st_uid != 0:
                        raise ValueError("Keeper kernel is dumpable. Check its execute-only permissions.")
                    record.update(pid=kernel.pid, birth=birth(kernel.pid), boot=BOOT.read_text().strip())
                    announce(record)
                    hello = True
            if not hello:
                raise ValueError("Keeper ended before its receipt. Verify the kit kernel and restricted router.")


def write_record(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data))
    temporary.replace(path)


def record_pid(path, pid):
    write_record(path, [pid, birth(pid)])


@contextlib.contextmanager
def lifecycle_lock(deadline=None):
    with (RUN / "lifecycle.lock").open("a") as lock:
        if deadline is None:
            fcntl.flock(lock, fcntl.LOCK_EX)
        else:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ValueError(
                            "Keeper stop unconfirmed while another operation holds the lock. Inspect the keeper."
                        )
                    time.sleep(min(remaining, 0.05))
        yield


def supervise(cfg):
    if os.geteuid() != 0:
        raise ValueError("Separate keeper UID requires container root. Use a guest host with setpriv rights.")
    if len(base64.b64decode(cfg["pc"], validate=True)) != 32:
        raise ValueError("Invalid PC public key. Supply the Ed25519 verification key.")
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    private(RUN)
    private(STORE)
    with (RUN / "lock").open("a") as lock:
        with lifecycle_lock():
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            stop_recorded(RUN / "kernel.json", signal.SIGKILL)
            state = RUN / "supervisor.json"
            record_pid(state, os.getpid())

        def stop(*_):
            raise SystemExit(0)

        signal.signal(signal.SIGTERM, stop)
        first = True

        def announce(data):
            nonlocal first
            write_record(
                RUN / "event",
                {
                    "event": "keeper_empty",
                    "time": int(time.time()),
                    **{key: data[key] for key in ("boot", "pid", "birth", "start")},
                },
            )
            if first:
                print(json.dumps(data), flush=True)
                sys.stdout.close()
                first = False

        try:
            while True:
                try:
                    life(cfg, announce)
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    if first:
                        raise
                    write_record(
                        RUN / "event", {"event": "restart_failed", "time": int(time.time()), "error": str(exc)[:512]}
                    )
                time.sleep(5)
        finally:
            state.unlink(missing_ok=True)


def group_live(pgid):
    for proc in Path("/proc").iterdir():
        if proc.name.isdecimal():
            try:
                if os.getpgid(int(proc.name)) == pgid:
                    fields = proc_fields(proc.name)
                    if int(fields[2]) == pgid and fields[0] not in (b"Z", b"X"):
                        return True
            except (ProcessLookupError, FileNotFoundError):
                continue
    return False


def stop_recorded(state, sig, deadline=None):
    if deadline is None:
        deadline = time.monotonic() + 15
    if not state.exists():
        return
    pid, started = json.loads(state.read_text())
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        if sig == signal.SIGKILL and group_live(pid):
            raise ValueError("Keeper helpers survived the recorded kernel. End the lease and reconcile its grant.")
        return
    try:
        if birth(pid) == started:
            # PIDFD_SIGNAL_PROCESS_GROUP targets the group of this verified
            # leader, including UML helpers that share its memory backing.
            flags = 1 << 2 if sig == signal.SIGKILL else 0
            signal.pidfd_send_signal(fd, sig, None, flags)
            with selectors.DefaultSelector() as events:
                events.register(fd, selectors.EVENT_READ)
                if not events.select(max(0, deadline - time.monotonic())):
                    raise ValueError("Keeper stop unconfirmed. End the lease and reconcile its grant.")
            if sig == signal.SIGKILL:
                deadline = min(deadline, time.monotonic() + 1)
                while group_live(pid):
                    if time.monotonic() >= deadline:
                        raise ValueError("Keeper helpers still running. End the lease and reconcile its grant.")
                    time.sleep(0.02)
    except (ProcessLookupError, FileNotFoundError):
        if sig == signal.SIGKILL and group_live(pid):
            raise ValueError("Keeper helpers survived the recorded kernel. End the lease and reconcile its grant.")
    finally:
        os.close(fd)


def stop_supervisor():
    if RUN.exists():
        deadline = time.monotonic() + 15
        with lifecycle_lock(deadline):
            stop_recorded(RUN / "supervisor.json", signal.SIGTERM, deadline)
            stop_recorded(RUN / "kernel.json", signal.SIGKILL, deadline)


def main(args):
    os.umask(0o077)
    if args == ["inspect"]:
        try:
            record = json.loads((RUN / "event").read_text())
        except FileNotFoundError:
            record = {"event": "absent"}
        live = False
        if record.get("boot") == BOOT.read_text().strip():
            with contextlib.suppress(FileNotFoundError, ProcessLookupError):
                fields = proc_fields(record["pid"])
                live = fields[0] not in (b"Z", b"X") and fields[19].decode("ascii") == record["birth"]
        print(json.dumps({**record, "live": live}))
    elif args == ["stop"]:
        stop_supervisor()
    elif args == ["supervise"]:
        supervise(json.load(sys.stdin))
    elif args == ["start"]:
        cfg = json.load(sys.stdin)
        p = subprocess.Popen(
            [sys.executable, "-I", __file__, "supervise"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        p.stdin.write(json.dumps(cfg).encode())
        p.stdin.close()
        line = p.stdout.readline(8192)
        p.stdout.close()
        if not line or not json.loads(line).get("ok"):
            p.wait()
            raise ValueError(json.loads(line)["error"] if line else "Keeper supervisor ended. Check container rights.")
        sys.stdout.buffer.write(line)
    else:
        raise ValueError("Usage: keeper.py start | inspect | stop")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (ValueError, OSError, KeyError, subprocess.SubprocessError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)[:512]}))
        sys.exit(1)
