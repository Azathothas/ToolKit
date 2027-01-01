"""Install the selected proxy CA inside the UML guest. Receive PEM data on stdin."""

import hashlib
import os
import re
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BUNDLE = "/etc/ssl/certs/ca-certificates.crt"
VARIABLES = dict.fromkeys(
    ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "PIP_CERT"), BUNDLE
)
VARIABLES["UV_NATIVE_TLS"] = "1"
# A verified HTTPS fetch with the guest's own Python, so that no check needs a program that the user may remove.
# Exit 28 is a timeout, as with curl.
HTTPS_PROBE = """
import os, ssl, sys, urllib.request
bundle = "/etc/ssl/certs/ca-certificates.crt"
context = ssl.create_default_context(cafile=bundle if os.path.exists(bundle) else None)
try:
    with urllib.request.urlopen(sys.argv[1], timeout=20, context=context) as reply:
        sys.exit(0 if reply.status == 200 else 22)
except OSError as exc:
    cause = getattr(exc, "reason", exc)
    print(type(cause).__name__ + ": " + str(cause)[:200], file=sys.stderr)
    sys.exit(28 if isinstance(cause, TimeoutError) else 1)
"""
CERT = re.compile(rb"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", re.S)


def anchor(bundle, fingerprint):
    if not re.fullmatch("[0-9a-f]{64}", fingerprint):
        raise ValueError("invalid CA fingerprint")
    for match in CERT.finditer(bundle):
        pem = match.group() + b"\n"
        der = ssl.PEM_cert_to_DER_cert(pem.decode("ascii"))
        if hashlib.sha256(der).hexdigest() == fingerprint:
            extension = subprocess.run(
                ["openssl", "x509", "-checkend", "0", "-noout", "-ext", "basicConstraints"],
                input=pem,
                capture_output=True,
                check=True,
            )
            if b"CA:TRUE" not in extension.stdout:
                raise ValueError("expected a CA certificate")
            return pem
    raise ValueError("expected proxy CA missing from the bundle")


def digests(path):
    """SHA-256 of each certificate in a PEM file; empty when there is no such file."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return set()
    return {
        hashlib.sha256(ssl.PEM_cert_to_DER_cert(m.group().decode("ascii"))).hexdigest() for m in CERT.finditer(data)
    }


def boot_seconds(name):
    return time.clock_gettime(getattr(time, name))


def refresh_tailscaled(anchor_file):
    """tailscaled reads the trusted certificates only at its own start, and it starts before the proxy's certificate
    is there. Restart one that is older than the certificate (#153)."""
    shown = subprocess.run(
        ["systemctl", "show", "tailscaled", "--property=ActiveState", "--property=ActiveEnterTimestampMonotonic"],
        capture_output=True,
        text=True,
    ).stdout
    unit = dict(line.split("=", 1) for line in shown.splitlines() if "=" in line)
    if unit.get("ActiveState") != "active":
        return False
    started = time.time() - boot_seconds("CLOCK_MONOTONIC") + int(unit["ActiveEnterTimestampMonotonic"]) / 1e6
    if started > anchor_file.stat().st_mtime:
        return False
    subprocess.run(["systemctl", "restart", "tailscaled"], check=False, timeout=60)
    return True


def restart_docker():
    """The user may have removed Docker, or stopped it."""
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    if shutil.which("dockerd"):
        subprocess.run(["systemctl", "try-restart", "docker"], check=True, timeout=60)


def environment(before, settings):
    lines = [
        line
        for line in before.splitlines()
        if line.strip().removeprefix("export ").split("=", 1)[0].strip() not in settings
    ]
    return "\n".join(lines + [f"{key}={value}" for key, value in settings.items()]) + "\n"


def install(path, data):
    if path.resolve() != path or (path.exists() and not path.is_file()):
        raise ValueError("invalid guest configuration path")
    path.parent.mkdir(parents=True, exist_ok=True)

    def matches():
        if not path.exists():
            return False
        info = path.lstat()
        return (
            stat.S_ISREG(info.st_mode)
            and info.st_nlink == 1
            and info.st_uid == os.geteuid()
            and stat.S_IMODE(info.st_mode) == 0o644
            and path.read_bytes() == data
        )

    if matches():
        return False
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            os.fchmod(f.fileno(), 0o644)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    if not matches():
        raise OSError("guest configuration changed during install")
    return True


# The guest's link ends at the router outside. When the router starts again, a guest with an older kernel stays without
# a network until the link goes down and up, and with vec=0 its kernel does not even say that the other end is gone. So
# the installer writes a file into the seed when the new router serves (rejoin in setup.sh), and this looks at it each
# second. The kernels after vm-20261225-dac5838 (mark b10c63f1) connect the link again by themselves.
LINK_PROGRAM = b"""#!/bin/bash
link=eth0 seed=/run/dot-bridge-seed router=
mkdir -p "$seed"
mountpoint -q "$seed" || mount -t hostfs -o ro,/seed none "$seed" || exit 1
look() { read -r router 2>/dev/null < "$seed/router"; }
look; seen=$router
exec 3<> <(:)
while :; do
  read -r -t 1 -u 3  # One second, without a program for it.
  look; [ "$router" != "$seen" ] || continue
  ip link set "$link" down
  until ip link set "$link" up; do sleep 1; done
  seen=$router
done
"""
LINK_UNIT = b"""[Unit]
Description=Connect the network link again after the router outside was started again
[Service]
ExecStart=/bin/bash /usr/local/lib/dot-bridge-link
Restart=always
RestartSec=5
[Install]
WantedBy=multi-user.target
"""


def rejoins(release, version):
    """Does this kernel connect the link again by itself when the router outside has started again?"""
    number = tuple(int(part) for part in re.match(r"(\d+)\.(\d+)", release).groups())
    return number >= (7, 4) and "b10c63f1" not in version


def follow_router(engine):
    """Installed once, or when it changed. After that it belongs to the guest's user, who may disable it. A guest whose
    disk got a newer kernel does not need it any more."""
    if engine == "qemu":
        return
    program, unit = Path("/usr/local/lib/dot-bridge-link"), Path("/etc/systemd/system/dot-bridge-link.service")
    if rejoins(os.uname().release, os.uname().version):
        if unit.exists():
            subprocess.run(["systemctl", "disable", "--now", unit.name], check=False)
            for path in (unit, program):
                path.unlink(missing_ok=True)
            subprocess.run(["systemctl", "daemon-reload"], check=False)
        return
    changed = install(program, LINK_PROGRAM)
    if install(unit, LINK_UNIT) or changed:
        subprocess.run(["systemctl", "daemon-reload"], check=False)
        subprocess.run(["systemctl", "enable", "dot-bridge-link.service"], check=False)
        subprocess.run(["systemctl", "restart", "dot-bridge-link.service"], check=False)


def disk_for(engine):
    return {"qemu": "vda", "inproc": "ubda", "smp": "ubda", "one": "ubda"}.get(engine)


# Login shells source profile.d. SSH commands read the system bashrc before its interactive guard.
EXCHANGE = b"""if [ -f /var/lib/dot-bridge-exchange/pending.json ]; then
  /usr/bin/sudo -n -- /usr/bin/python3 -IB /var/lib/dot-bridge-exchange/recover.py recover </dev/null >/dev/null || {
    echo 'Workspace recovery failed. Inspect the incoming directory before continuing.' >&2
    case $- in *i*) ;; *) exit 1 ;; esac
  }
fi
if [ -f "$HOME/.local/state/dot-bridge-cloud-worker/exchange/pending.json" ]; then
  /usr/bin/python3 -IB "$HOME/.local/state/dot-bridge-cloud-worker/exchange/recover.py" recover </dev/null >/dev/null || {
    echo 'Workspace recovery failed. Inspect the incoming directory before continuing.' >&2
    case $- in *i*) ;; *) exit 1 ;; esac
  }
fi
"""


def exchange_hook():
    install(Path("/etc/profile.d/01-dot-bridge-exchange.sh"), EXCHANGE)
    bashrc = Path("/etc/bash.bashrc")
    if bashrc.is_file():
        before = bashrc.read_bytes()
        if not before.startswith(EXCHANGE):
            install(bashrc, EXCHANGE + before)


def main():
    fingerprint, net, engine, *authorized = sys.argv[1:]
    disk = disk_for(engine)
    if not disk or os.getuid() != 0 or not (Path("/sys/block") / disk).is_dir():
        raise ValueError("guest trust setup requires the UML guest")
    if net not in {"podnet", "passt", "warp"}:
        raise ValueError("invalid guest network")
    target = Path("/usr/local/share/ca-certificates/compute-proxy.crt")
    # Until its first setup is complete, only the bridge has touched this machine. Later it belongs to its user, who
    # may add login keys and change the SSH server: the pinned session that carries this program is the proof then.
    if net == "warp":
        target = target.parent.parent / "compute-proxy.pem"
    first = not target.exists()
    if first:
        exchange_hook()
    if authorized:
        # Check effective login keys through the pinned session. Never return their contents.
        import base64

        allowed = set(authorized)
        for home in (Path("/root"), Path("/home") / "agent") if first else ():
            seen = set()
            for line in (home / ".ssh/authorized_keys").read_text().splitlines():
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                fields = line.split()
                if len(fields) < 2 or fields[0] != "ssh-ed25519":
                    raise ValueError("unexpected guest login key")
                seen.add(hashlib.sha256(base64.b64decode(fields[1], validate=True)).hexdigest())
            if not seen or not seen <= allowed or (home.name == "agent" and authorized[0] not in seen):
                raise ValueError("guest login keys changed")
    # OpenSSH 9.8+ shuts out an address that broke off some logins, and all logins of the bridge come from one address.
    # Every login needs a key anyway. A version that does not know the word would refuse the whole file.
    ask = ["/usr/sbin/sshd", "-G", "-f", "/dev/null", "-o", "PerSourcePenalties=no"]
    knows = subprocess.run(ask, capture_output=True, check=False).returncode == 0
    ssh_cfg = Path("/etc/ssh/sshd_config.d/00-compute-guest.conf")
    changed = install(
        ssh_cfg,
        b"AuthenticationMethods publickey\nPubkeyAuthentication yes\nPasswordAuthentication no\n"
        b"KbdInteractiveAuthentication no\nGatewayPorts no\n"
        # A dead session gives its forwarded port back. With 10 s in place of 15, idle connections of some clients end.
        b"ClientAliveInterval 15\nClientAliveCountMax 2\n"
        # Many logins at the same moment. One that waits takes about 1.2 MB of the guest until it has logged in.
        # The first number is where OpenSSH begins to drop logins. From 10.1 on a single number leaves it at 10.
        b"MaxStartups 200:30:200\nMaxSessions 100\n" + (b"PerSourcePenalties no\n" if knows else b""),
    )
    if changed or first:
        subprocess.run(["/usr/sbin/sshd", "-t"], check=first)
        subprocess.run(["systemctl", "reload", "ssh"], check=first)
    follow_router(engine)
    bundle = Path(BUNDLE)
    if net == "warp":
        # Keep a diagnostic copy outside the system and Docker trust stores.
        if fingerprint in digests(bundle):
            if first:
                raise ValueError("Proxy CA already trusted. Start a new guest with --via warp --no-fallback.")
            # Later the guest is its user's: what he trusts is his choice.
            print(
                "guest-up: warning: this strict guest trusts the certificate of the platform's proxy", file=sys.stderr
            )
        if digests(target) != {fingerprint}:
            install(target, anchor(sys.stdin.buffer.read(), fingerprint))
    else:
        if digests(target) != {fingerprint} or fingerprint not in digests(bundle):
            pem = anchor(sys.stdin.buffer.read(), fingerprint)
            install(target, pem)
            subprocess.run(["update-ca-certificates"], check=True)
            # Check presence and validity in the actual trust store, including after an interrupted install.
            anchor(bundle.read_bytes(), fingerprint)
            subprocess.run(["openssl", "verify", "-CAfile", BUNDLE, str(target)], check=True)
        pem = target.read_bytes()
        refresh_tailscaled(target)
        registry = Path("/etc/docker/certs.d/registry-1.docker.io/compute-proxy.crt")
        install(registry, pem)
    cfg = Path("/etc/environment")
    settings = VARIABLES.copy()
    proxy = "http://127.0.0.1:3128"
    apt_path = Path("/etc/apt/apt.conf.d/91compute-guest-proxy")
    if (
        first
    ):  # Seen: apt-get waited 11 minutes on connections that the other end had closed. Later the file is the user's.
        install(
            Path("/etc/apt/apt.conf.d/92compute-guest-timeouts"),
            b'Acquire::http::Timeout "20";\nAcquire::https::Timeout "20";\nAcquire::Retries "4";\n',
        )
    docker_path = Path("/etc/systemd/system/docker.service.d/compute-guest-proxy.conf")
    before = cfg.read_text() if cfg.exists() else ""
    if net == "passt":
        settings["NODE_USE_ENV_PROXY"] = "1"
        install(
            apt_path,
            f'Acquire::http::Proxy "{proxy}";\nAcquire::https::Proxy "{proxy}";\n'.encode(),
        )
        docker_env = f"[Service]\nEnvironment=HTTP_PROXY={proxy} HTTPS_PROXY={proxy} NO_PROXY=localhost,127.0.0.1\n"
        changed = install(docker_path, docker_env.encode())
        loaded = subprocess.run(
            ["systemctl", "show", "docker", "--property=Environment", "--value"],
            capture_output=True,
            text=True,
            check=True,
        )
        if changed or f"HTTPS_PROXY={proxy}" not in loaded.stdout.split():
            restart_docker()
        settings.update(
            dict.fromkeys(("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"), "http://127.0.0.1:3128")
        )
    else:
        managed = {f"{key}={proxy}" for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")}
        before = "\n".join(line for line in before.splitlines() if line not in managed)
        apt_path.unlink(missing_ok=True)
        if docker_path.exists():
            docker_path.unlink()
            restart_docker()
    install(cfg, environment(before, settings).encode())
    os.sync()


if __name__ == "__main__":
    main()
