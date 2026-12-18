"""Run as the guest login user. Verification only reads files and emits a digest."""

import hashlib
import json
import os
import pwd
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path

home = Path.home()
marker = home / ".local/share/dot-bridge-cloud-worker/compute-manifest.json"
versions = {
    "tmux": "-V",
    "rsync": "--version",
    "nc": "-h",
    "claude": "--version",
    "dbrelay": "version",
    "git": "--version",
    "jq": "--version",
    "curl": "--version",
    "python3": "--version",
    "rg": "--version",
    "node": "--version",
    "codex": "--version",
    "uv": "--version",
    "gh": "--version",
}


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inventory():
    tools = (
        *versions,
        "rootbox",
        "cw-session-start",
        "docker",
        "sh",
        "awk",
        "sed",
        "setsid",
        "fd",
        "yq",
        "shellcheck",
        "ninja",
        "cmake",
        "soar",
        "go",
        "rustc",
        "cargo",
    )
    paths = {name: Path(shutil.which(name) or "") for name in tools}
    paths["tailbridge"] = home / ".dtn-tailbridge"
    active = (home / ".dtn/active").read_text().strip()
    if len(active) != 64 or any(c not in "0123456789abcdef" for c in active):
        sys.exit("invalid tailbridge release")
    for name in ("tailscale", "tailscaled", "podnet"):
        paths[name] = home / ".dtn/releases" / active / "bin" / name
    # Keep the lookup name as well as the final target. A same-content symlink
    # redirected to a different tool or trust store changes the inventory.
    inventory = {}
    digests = {}

    def add(name, path):
        target = path.resolve(strict=True)
        attrs = target.stat()
        if not stat.S_ISREG(attrs.st_mode):
            sys.exit("manifest requires a regular file")
        identity = (attrs.st_dev, attrs.st_ino or str(target), attrs.st_size, attrs.st_mtime_ns)
        if identity not in digests:
            digests[identity] = digest(target)
        inventory[name] = [str(target), digests[identity], str(path)]

    def tree(path):
        if not path.exists():
            return
        visited = set()
        root = path.resolve(strict=True)
        for directory, dirs, files in os.walk(path, followlinks=True, onerror=fail_walk):
            target = Path(directory).resolve(strict=True)
            if not target.is_relative_to(root):
                sys.exit("installation directory link leaves its root")
            if target in visited:
                dirs.clear()
                continue
            visited.add(target)
            for name in dirs + files:
                item = Path(directory) / name
                if item == marker:
                    continue
                if item.is_file():
                    add(str(item), item)
                elif item.is_symlink():
                    inventory[str(item)] = ["symlink", os.readlink(item)]

    def fail_walk(error):
        raise error

    for name, path in paths.items():
        add(name, path)
    # These are installation roots. Daemon sockets, membership, build caches
    # and logs are runtime state and are outside these directories.
    for relative in (
        ".local/bin",
        ".local/opt",
        ".local/share/dot-bridge-cloud-worker",
        ".config/dot-bridge-cloud-worker",
        ".cargo/bin",
        ".rustup/toolchains",
        ".dtn/bin",
        ".dtn/ssh-user-bin",
        ".dtn/releases",
    ):
        tree(home / relative)
    for relative in (
        ".local/share/dot-bridge-cloud-worker/pins.tsv",
        ".config/dot-bridge-cloud-worker/env.sh",
        ".dtn/environment.sh",
        ".dtn/bridge.sh",
    ):
        path = home / relative
        add(str(path), path)
    for relative in (
        ".profile",
        ".bashrc",
        ".gitconfig",
        ".config/git/config",
        ".cargo/env",
        ".rustup/settings.toml",
        ".dtn/active",
        ".dtn/bridge.sh",
        ".dtn/bridge.py",
        ".dtn/config.sh",
        ".dtn/environment.sh",
        ".dtn/installation",
        ".dtn/transport.yaml",
    ):
        path = home / relative
        if path.is_file():
            add(str(path), path)

    facts_path = home / ".local/state/dot-bridge-cloud-worker/setup.json"
    add(str(facts_path), facts_path)
    facts = json.loads(facts_path.read_bytes())
    instructions = Path(facts["setup"]["instructions_path"])
    add("instructions", instructions)
    for skill_dir in facts["skills"]:
        directory = Path(skill_dir).expanduser()
        for skill in ("cloud-worker-ops", "tailbridge"):
            tree(directory / skill)
    for path in (
        Path("/workspace/.dot-bridge-setup.json"),
        Path("/etc/profile.d/dot-bridge-cloud-worker.sh"),
        Path("/etc/apt/apt.conf.d/90dot-bridge-ca"),
    ):
        if path.is_file():
            add(str(path), path)

    # Rootbox selects SSL_CERT_FILE at runtime. Bind the actual selection
    # and bytes at both bake and use, including proxy and native TLS overrides.
    for key in ("SSL_CERT_FILE", "CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE", "GIT_SSL_CAINFO", "NODE_EXTRA_CA_CERTS"):
        if value := os.environ.get(key):
            add(key, Path(value))
    cert_dirs = [os.environ.get("SSL_CERT_DIR", "")]
    for line in (home / ".dtn/environment.sh").read_text().splitlines():
        if line.startswith(("export SSL_CERT_FILE=", "export SSL_CERT_DIR=")):
            declaration = shlex.split(line)
            if len(declaration) != 2 or declaration[0] != "export":
                sys.exit("invalid tailbridge trust configuration")
            name, value = declaration[1].split("=", 1)
            if name == "SSL_CERT_FILE" and value:
                add("tailbridge-ca", Path(value))
            elif name == "SSL_CERT_DIR":
                cert_dirs.append(value)
    for value in filter(None, os.pathsep.join(cert_dirs).split(os.pathsep)):
        directory = Path(value)
        inventory["SSL_CERT_DIR:" + value] = [str(directory.resolve(strict=True)), "directory"]
        tree(directory)
    default_ca = Path("/etc/ssl/certs/ca-certificates.crt")
    if default_ca.is_file():
        add("system-ca", default_ca)
    return inventory


if pwd.getpwuid(os.getuid()).pw_name != "agent":
    sys.exit("expected the SSH login user")
files = inventory()
if files["dbrelay"][1] != sys.argv[2]:
    sys.exit("relay digest mismatch")
if sys.argv[1] == "bake":
    reported = {}
    for name, flag in versions.items():
        result = subprocess.run(
            [files[name][0], flag], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=30
        )
        if result.returncode and name != "nc":
            sys.exit(f"version check failed for {name}")
        reported[name] = result.stdout.strip().splitlines()[0][:160]
    data = json.dumps({"files": files, "versions": reported}, sort_keys=True).encode()
    marker.write_bytes(data)
elif sys.argv[1] == "verify":
    data = marker.read_bytes()
    if hashlib.sha256(data).hexdigest() != sys.argv[3] or json.loads(data)["files"] != files:
        sys.exit("compute manifest mismatch")
else:
    sys.exit("invalid mode")
print(hashlib.sha256(data).hexdigest())
