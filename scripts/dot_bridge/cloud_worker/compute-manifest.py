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


def system_inventory(program):
    command = ["/usr/bin/python3", "-I", "-B", "-S", "-c", program]
    files, denied = json.loads(subprocess.check_output([*command, "inspect"]))
    if denied:
        # Recheck current bytes and permissions under the installed sudo policy.
        # Only the operator-supplied program reads privileged, root-owned paths.
        result = subprocess.check_output(
            ["/usr/bin/sudo", "-n", "--", *command, "protected"], input=json.dumps(denied).encode()
        )
        privileged, remaining = json.loads(result)
        if remaining or set(privileged) != set(denied):
            sys.exit("privileged inventory incomplete")
        files.update(privileged)
    return files


def inventory(expected_files):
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
    # Runtime uses Debian's system tools by absolute path. Bind those exact bytes
    # even when a login PATH contains another program with the same name.
    for name, directory in (("sshd", "/usr/sbin"), ("ssh-keygen", "/usr/bin"), ("ssh-keyscan", "/usr/bin")):
        executable = shutil.which(name, path=directory)
        if executable is None:
            sys.exit(f"required executable missing: {directory}/{name}")
        paths[name] = Path(executable)
    paths["tailbridge"] = home / ".dtn-tailbridge"
    for name in ("lease-sshd.conf", "lease-sshd.py"):
        paths[name] = home / ".local/share/dot-bridge-cloud-worker" / name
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
        link = path.lstat()
        inventory[name] = [
            str(target),
            digests[identity],
            str(path),
            os.readlink(path) if path.is_symlink() else None,
            link.st_mode,
            link.st_uid,
            link.st_gid,
        ]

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
                    inventory[str(item)] = [str(item.resolve()), None, str(item), os.readlink(item)]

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
        ".cargo/bin",
        ".rustup/toolchains",
        ".dtn/bin",
        ".dtn/ssh-user-bin",
        ".dtn/releases",
    ):
        tree(home / relative)
    for relative in (
        ".local/share/dot-bridge-cloud-worker/lease-sshd.conf",
        ".local/share/dot-bridge-cloud-worker/lease-sshd.py",
        ".local/share/dot-bridge-cloud-worker/pins.tsv",
        ".local/share/dot-bridge-cloud-worker/env.sh",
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
        # Legacy, read-only: snapshots baked before C8 keep this file and their startup hooks still source
        # it, so it stays attested when present. This version never writes or deletes it.
        ".config/dot-bridge-cloud-worker/env.sh",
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
    # Keep inherited login aliases visible on an unprivileged rebake as well.
    for alias in Path("/usr/local/bin").glob("*"):
        if (
            alias.is_symlink()
            and (alias.parent / os.readlink(alias)).parent.resolve() == (home / ".local/bin").resolve()
        ):
            add(str(alias), alias)
    record = Path("/var/lib/dot-bridge-cloud-worker/system-files.json")
    if facts["setup"].get("as_root") or record.exists():
        for key, path in ((str(record), record), ("system-sudo", Path("/usr/bin/sudo"))):
            add(key, path)
            if expected_files is not None and expected_files.get(key) != inventory[key]:
                sys.exit("system verifier or recorded write list changed")
        inventory.update(system_inventory(system_program))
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
    guest_inputs = Path("/workspace/compute-guest-in")
    if sys.argv[5:] != ["plain-v1"] and guest_inputs.is_dir():
        if guest_inputs != guest_inputs.resolve(strict=True):
            sys.exit("guest input directory changed")
        for name in ("setup.sh", "kit.pin", "e2fsck", "resize2fs", "debugfs", "proxy-ca.pem", "proxy-ca.sha256"):
            path = guest_inputs / name
            if path != path.resolve(strict=True):
                sys.exit("guest input is a link")
            add("uml/" + name, path)
        if (guest_inputs / "guest-tools.json").is_file():
            add("uml/guest-tools.json", guest_inputs / "guest-tools.json")
        if (guest_inputs / "podnet").is_file():
            add("uml/podnet", guest_inputs / "podnet")
        add("uml/releases", guest_inputs / "releases/index.json")
        add("uml/image-size", guest_inputs / "releases/image-size")
        add("uml/bwrap", guest_inputs / "bwrap")
    return inventory


if pwd.getpwuid(os.getuid()).pw_name != "agent":
    sys.exit("expected the SSH login user")
system_program, mode, relay_pin = sys.argv[1:4]
expected_files = None
if mode == "verify":
    data = marker.read_bytes()
    if hashlib.sha256(data).hexdigest() != sys.argv[4]:
        sys.exit("compute manifest mismatch")
    expected_files = json.loads(data)["files"]
files = inventory(expected_files)
if files["dbrelay"][1] != relay_pin:
    sys.exit("relay digest mismatch")
if mode == "bake":
    reported = {}
    # Version commands run isolated: their config, caches and data go to compute's state directory.
    isolate = [
        "/bin/sh",
        str(home / ".local/share/dot-bridge-cloud-worker/isolate.sh"),
        str(home / ".local/state/dot-bridge-cloud-worker/xdg"),
    ]
    for name, flag in versions.items():
        result = subprocess.run(
            [*isolate, files[name][0], flag], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=30
        )
        if result.returncode and name != "nc":
            sys.exit(f"version check failed for {name}")
        reported[name] = result.stdout.strip().splitlines()[0][:160]
    data = json.dumps({"files": files, "versions": reported}, sort_keys=True).encode()
    marker.write_bytes(data)
elif mode == "verify":
    if expected_files != files:
        sys.exit("compute manifest mismatch")
else:
    sys.exit("invalid mode")
print(hashlib.sha256(data).hexdigest())
