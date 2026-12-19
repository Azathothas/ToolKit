"""Install the selected proxy CA inside the UML guest. Receive PEM data on stdin."""

import hashlib
import os
import re
import ssl
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

BUNDLE = "/etc/ssl/certs/ca-certificates.crt"
VARIABLES = dict.fromkeys(
    ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "PIP_CERT"), BUNDLE
)
VARIABLES["UV_NATIVE_TLS"] = "1"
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


def disk_for(engine):
    return {"qemu": "vda", "inproc": "ubda", "smp": "ubda", "one": "ubda"}.get(engine)


def main():
    fingerprint, net, engine, *authorized = sys.argv[1:]
    disk = disk_for(engine)
    if not disk or os.getuid() != 0 or not (Path("/sys/block") / disk).is_dir():
        raise ValueError("guest trust setup requires the UML guest")
    if net not in {"podnet", "passt"}:
        raise ValueError("invalid guest network")
    if authorized:
        # Check effective login keys through the pinned session. Never return their contents.
        import base64

        allowed = set(authorized)
        for home in (Path("/root"), Path("/home/agent")):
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
    ssh_cfg = Path("/etc/ssh/sshd_config.d/00-compute-guest.conf")
    install(
        ssh_cfg,
        b"AuthenticationMethods publickey\nPubkeyAuthentication yes\nPasswordAuthentication no\n"
        b"KbdInteractiveAuthentication no\nGatewayPorts no\n",
    )
    subprocess.run(["/usr/sbin/sshd", "-t"], check=True)
    subprocess.run(["systemctl", "reload", "ssh"], check=True)
    pem = anchor(sys.stdin.buffer.read(), fingerprint)
    target = Path("/usr/local/share/ca-certificates/compute-proxy.crt")
    install(target, pem)
    subprocess.run(["update-ca-certificates"], check=True)
    # Check presence and validity in the actual trust store, including after an interrupted install.
    anchor(Path(BUNDLE).read_bytes(), fingerprint)
    subprocess.run(["openssl", "verify", "-CAfile", BUNDLE, str(target)], check=True)
    registry = Path("/etc/docker/certs.d/registry-1.docker.io/compute-proxy.crt")
    install(registry, pem)
    cfg = Path("/etc/environment")
    settings = VARIABLES.copy()
    proxy = "http://127.0.0.1:3128"
    apt_path = Path("/etc/apt/apt.conf.d/91compute-guest-proxy")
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
            subprocess.run(["systemctl", "daemon-reload"], check=True)
            subprocess.run(["systemctl", "restart", "docker"], check=True, timeout=60)
        settings.update(
            dict.fromkeys(("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"), "http://127.0.0.1:3128")
        )
    else:
        managed = {f"{key}={proxy}" for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")}
        before = "\n".join(line for line in before.splitlines() if line not in managed)
        apt_path.unlink(missing_ok=True)
        if docker_path.exists():
            docker_path.unlink()
            subprocess.run(["systemctl", "daemon-reload"], check=True)
            subprocess.run(["systemctl", "restart", "docker"], check=True, timeout=60)
    install(cfg, environment(before, settings).encode())
    os.sync()


if __name__ == "__main__":
    main()
