"""Install the selected proxy CA inside the UML guest. Receive PEM data on stdin."""

import hashlib
import os
import re
import ssl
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
    if path.exists() and path.read_bytes() == data:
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
    os.sync()
    if path.read_bytes() != data:
        raise OSError("guest configuration changed during install")
    return True


def main():
    if os.getuid() != 0 or not Path("/sys/block/ubda").is_dir():
        raise ValueError("guest trust setup requires the UML guest")
    fingerprint, net = sys.argv[1:]
    if net not in {"podnet", "passt"}:
        raise ValueError("invalid guest network")
    pem = anchor(sys.stdin.buffer.read(), fingerprint)
    target = Path("/usr/local/share/ca-certificates/compute-proxy.crt")
    install(target, pem)
    subprocess.run(["update-ca-certificates"], check=True)
    # Check presence and validity in the actual trust store, including after an interrupted install.
    anchor(Path(BUNDLE).read_bytes(), fingerprint)
    subprocess.run(["openssl", "verify", "-CAfile", BUNDLE, str(target)], check=True)
    registry = Path("/etc/docker/certs.d/registry-1.docker.io/ca.crt")
    install(registry, pem)
    cfg = Path("/etc/environment")
    settings = VARIABLES.copy()
    if net == "passt":
        proxy = "http://127.0.0.1:3128"
        install(
            Path("/etc/apt/apt.conf.d/91compute-guest-proxy"),
            f'Acquire::http::Proxy "{proxy}";\nAcquire::https::Proxy "{proxy}";\n'.encode(),
        )
        docker_env = f"[Service]\nEnvironment=HTTP_PROXY={proxy} HTTPS_PROXY={proxy} NO_PROXY=localhost,127.0.0.1\n"
        if install(Path("/etc/systemd/system/docker.service.d/compute-guest-proxy.conf"), docker_env.encode()):
            subprocess.run(["systemctl", "daemon-reload"], check=True)
            subprocess.run(["systemctl", "restart", "docker"], check=True, timeout=60)
        settings.update(
            dict.fromkeys(("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"), "http://127.0.0.1:3128")
        )
    install(cfg, environment(cfg.read_text() if cfg.exists() else "", settings).encode())
    os.sync()


if __name__ == "__main__":
    main()
