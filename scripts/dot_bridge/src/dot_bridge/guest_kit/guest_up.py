"""Manage one UML guest inside a lease-confined mount and PID namespace."""

import argparse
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
import ssh_client  # noqa: E402
import verify  # noqa: E402

LEASE = Path("/workspace/lease")
VM = LEASE / "vm"
INBOX = LEASE / "in"
CONTROL = "guest.sock"
ACTIONS = ("up", "stop", "restart", "kill", "status", "ident")


def run(*argv, **kwargs):
    return subprocess.run(argv, check=True, **kwargs)


def ssh(*cmd, **kwargs):
    return run(
        "/usr/bin/ssh",
        *ssh_client.strict_options(LEASE / "known_hosts"),
        "-i",
        str(VM / "key"),
        "-p",
        "2022",
        "root@127.0.0.1",
        *cmd,
        **kwargs,
    )


def identity():
    key = ssh_client.host_key(INBOX / "debugfs", VM / "root.ext4")
    ssh_client.pin(LEASE, key)
    machine = ssh("cat /etc/machine-id", capture_output=True, text=True).stdout.strip()
    if not re.fullmatch("[0-9a-f]{32}", machine):
        raise ValueError("invalid guest machine identity")
    name = ssh("hostname", capture_output=True, text=True).stdout.strip()
    if name != json.loads((LEASE / "allocation.json").read_bytes())["name"]:
        raise ValueError("guest hostname changed")
    return {"host_key": key.decode(), "machine_id": machine, "name": name}


def boot(network, config):
    verify.verify_kit(INBOX, podnet=network == "podnet")
    allocation = json.loads((LEASE / "allocation.json").read_bytes())
    aff = sorted(os.sched_getaffinity(0))
    if len(aff) < allocation["cpus"]:
        raise ValueError("container affinity fell below the recorded guest size")
    cmd = [
        "taskset",
        "-c",
        ",".join(map(str, aff[: allocation["cpus"]])),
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
    if network == "podnet":
        podnet.save_settings(VM, os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy", ""))
        kit = LEASE / "router-kit"
        kit.mkdir(mode=0o700, exist_ok=True)
        data = (HERE / "podnet.py").read_bytes()
        podnet.atomic_data(kit, "passt", data)
        (kit / "passt").chmod(0o755)
        import hashlib

        rows = []
        for line in (INBOX / "kit.pin").read_text().splitlines():
            if line.startswith("file="):
                name, digest, source = line[5:].split()
                if name != "passt":
                    rows.append(f"{digest} {name} {source}")
        rows.append(hashlib.sha256(data).hexdigest() + " passt -")
        podnet.atomic_data(kit, "SHA256SUMS", ("\n".join(rows) + "\n").encode())
        cmd.extend(["--kit", str(kit)])
    with (LEASE / "installer.log").open("ab") as log:
        run(*cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, timeout=900)
    observed = identity()
    if network == "passt":
        from urllib.parse import urlsplit

        proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy", "")
        host = urlsplit(podnet.proxy_settings(proxy)["https_proxy"])
        port = host.port or (443 if host.scheme == "https" else 80)
        if host.scheme != "http" or host.username is not None or host.password is not None:
            raise ValueError("passt requires an HTTP forward proxy without URL credentials")
        # The master and its reverse forward live only in this guest's PID namespace.
        run(
            "/usr/bin/ssh",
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
    return check_guest(network, config, observed)


def check_guest(network, config, observed=None):
    observed = observed or identity()
    # Supply the certificate as input, never as a command argument.
    cert = (INBOX / "proxy-ca.pem").read_bytes()
    # Fixed program path in the guest is unnecessary. Python reads its program via -c and the PEM via stdin.
    import shlex

    program = (HERE / "trust.py").read_text()
    ssh(shlex.join(["python3", "-I", "-c", program, config["ca_sha256"], network]), input=cert, timeout=120)
    ssh("sync", timeout=30)
    ssh("curl -fsSL --max-time 20 -o /dev/null https://pypi.org/simple/pip/", timeout=30)
    return {**observed, "network": network}


def supervisor():
    # bwrap terminates all remaining processes in its private PID namespace when this command exits.
    if os.getpid() > 2 or Path.cwd() != LEASE or Path("/kit") != HERE:
        raise RuntimeError("invalid guest namespace")
    settings = json.loads((LEASE / "settings.json").read_bytes())
    active = None
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(LEASE / CONTROL))
        listener.listen(1)
        while True:
            conn, _ = listener.accept()
            with conn, conn.makefile("rb") as stream:
                if struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1] != os.getuid():
                    continue
                action = stream.readline(32).strip().decode("ascii")
                try:
                    if action in ("passt", "podnet"):
                        reply = boot(action, settings)
                        active = action
                    elif action == "check" and active:
                        reply = check_guest(active, settings)
                    elif action in ("status", "ident"):
                        reply = identity()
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
                    # Diagnostics must not contain argv, URLs or credentials.
                    reply = {"error": type(exc).__name__}
                try:
                    conn.sendall(json.dumps(reply).encode() + b"\n")
                except BrokenPipeError:
                    pass
                if action in ("stop", "kill") and "error" not in reply:
                    return


def call(root, action):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(1000)
        client.connect(str(root / CONTROL))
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
    if "error" in result:
        raise RuntimeError("guest operation failed: " + result["error"])
    return result


def spawn(root):
    if os.getuid() == 0:
        raise ValueError("guest requires a non-root container user")
    podnet.private_directory(root / "in")
    for sub in ("tmp", "vm"):
        (root / sub).mkdir(mode=0o700, exist_ok=True)
        podnet.private_directory(root / sub)
    # Mount the package read-only. The private installer only sees this lease's PID table and writable files.
    argv = [
        "bwrap",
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
            "COLAB_VM_HOME",
            str(VM),
        ]
    )
    for tool in ("debugfs", "e2fsck", "resize2fs"):
        argv.extend(["--ro-bind", str(root / "in" / tool), "/tools/" + tool])
    # Pass proxy settings through the environment so their values are absent from the process command line.
    env = {
        key: os.environ[key]
        for key in ("PATH", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "SSL_CERT_FILE")
        if key in os.environ
    }
    argv.extend(["/usr/bin/python3", "-IB", "/kit/guest_up.py", "_serve"])
    (root / CONTROL).unlink(missing_ok=True)
    log_fd = os.open(root / "namespace.log", os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(log_fd, "ab") as log:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True, env=env)
    for _ in range(100):
        if proc.poll() is not None:
            raise RuntimeError("guest namespace failed to start")
        if (root / CONTROL).exists():
            return
        time.sleep(0.1)
    proc.terminate()
    raise TimeoutError("guest namespace did not start")


def main():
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
    args = parser.parse_args()
    if not re.fullmatch("env-[0-9a-f]{32}", args.lease):
        parser.error("invalid lease handle")
    root = Path("/workspace") / args.lease
    podnet.private_directory(root)
    os.umask(0o077)
    with os.fdopen(os.open(root / "guest.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        print(json.dumps(lifecycle(root, args)))


def lifecycle(root, args):
    action = args.action
    try:
        # A listening supervisor with an unresponsive guest still owns the namespace.
        if action != "up":
            result = call(root, "stop" if action == "restart" else action)
            if action != "restart":
                return result
        else:
            saved = root / "settings.json"
            if saved.exists():
                config = json.loads(saved.read_bytes())
                for key in ("net", "size", "ram_percent", "ca_sha256"):
                    if getattr(args, key) is not None and getattr(args, key) != config[key]:
                        raise ValueError("guest settings differ from the existing lease")
            return call(root, "check")
    except (FileNotFoundError, ConnectionRefusedError):
        if action in ("kill", "stop", "status"):
            return {"state": "stopped"}
        if action == "ident":
            raise
    settings_path = root / "settings.json"
    if settings_path.exists():
        config = json.loads(settings_path.read_bytes())
        for key in ("net", "size", "ram_percent", "ca_sha256"):
            if getattr(args, key) is not None and getattr(args, key) != config[key]:
                raise ValueError("guest settings differ from the existing lease")
    else:
        if not re.fullmatch(r"[0-9a-f]{64}", args.ca_sha256 or ""):
            raise ValueError("expected independently supplied CA SHA-256")
        config = dict(
            net=args.net or "passt", size=args.size, ram_percent=args.ram_percent or 80, ca_sha256=args.ca_sha256
        )
        podnet.atomic_data(root, settings_path.name, json.dumps(config).encode())
    plan = root / "allocation.json"
    if not plan.exists():
        argv = [sys.executable, "-IB", str(HERE / "sizing.py"), "--ram-percent", str(config["ram_percent"])]
        if config["size"]:
            argv += ["--size", config["size"]]
        data = run(*argv, capture_output=True).stdout
        podnet.atomic_data(root, plan.name, data)
    networks = ["podnet", "passt"] if config["net"] == "podnet" else ["passt"]
    for net in networks:
        try:
            verify.verify_kit(root / "in", podnet=net == "podnet")
        except (ValueError, FileNotFoundError):
            if net == "podnet":
                continue
            raise
        spawn(root)
        try:
            return call(root, net)
        except Exception:
            call(root, "kill")
            if net != "podnet":
                raise
    raise RuntimeError("guest failed on all configured networks")


if __name__ == "__main__":
    main()
