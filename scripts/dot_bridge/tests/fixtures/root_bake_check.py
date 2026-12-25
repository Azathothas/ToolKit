"""Independent comparison of a root install's persistent writes inside its disposable filesystem."""

import base64
import gzip
import hashlib
import json
import os
import subprocess
from pathlib import Path

fixture = Path("/fixture")
home = Path("/home") / "agent"


def put(path, contents):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(contents)


def snapshot():
    # /usr is the fixture's read-only tool provider. /usr/local is a separate
    # writable mount. All other persistent fixture destinations are discoverable.
    result = {}
    for root in ("/", "/usr/local"):
        for parent, dirs, files in os.walk(root):
            parent = Path(parent)
            if parent == Path("/"):
                dirs[:] = [
                    d for d in dirs if d not in {"usr", "fixture", "proc", "dev", "tmp", "bin", "sbin", "lib", "lib64"}
                ]
            for name in files + [d for d in dirs if (parent / d).is_symlink()]:
                p = parent / name
                if p.is_symlink():
                    result[str(p)] = ["link", os.readlink(p)]
                elif p.is_file():
                    result[str(p)] = ["file", hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mode]
    return result


def user(*args, **kwargs):
    env = {**os.environ, "HOME": str(home), "USER": "agent", "LOGNAME": "agent"}
    return subprocess.run(
        ["/usr/bin/setpriv", "--reuid=1000", "--regid=1000", "--clear-groups", *args], env=env, **kwargs
    )


put("/etc/passwd", f"root:x:0:0:root:/root:/bin/sh\nagent:x:1000:1000:agent:{home}:/bin/sh\n")
put("/etc/group", "root:x:0:\nagent:x:1000:\n")
put("/etc/nsswitch.conf", "passwd: files\ngroup: files\nhosts: files\n")
put("/etc/hosts", "127.0.0.1 localhost " + os.uname().nodename + "\n")
put(
    "/etc/pam.d/sudo",
    "auth sufficient pam_permit.so\naccount sufficient pam_permit.so\nsession sufficient pam_permit.so\n",
)
put("/etc/sudoers", "root ALL=(ALL:ALL) ALL\n@includedir /etc/sudoers.d\n")
os.chmod("/etc/sudoers", 0o440)
put("/etc/apt/sources.list", "deb http://deb.debian.org/debian stable main\n")
put("/etc/apt/sources.list.d/debian.sources", "URIs: http://security.debian.org/debian-security\n")
put("/etc/test-ca.pem", "fixture proxy CA\n")
for d in ["/etc/sudoers.d", "/etc/profile.d", "/etc/apt/apt.conf.d", "/workspace", "/var/log", "/root", home]:
    Path(d).mkdir(exist_ok=True, parents=True)
os.chown(home, 1000, 1000)
os.chown("/workspace", 1000, 1000)
# The external toolchains are preinstalled. Run the real installer and userland
# functions with pinned offline inputs and a package manager fixture.
for row in (fixture / "pins.tsv").read_text().splitlines():
    if row and not row.startswith("#"):
        name, version, *_ = row.split("\t")
        p = home / ".local/share/dot-bridge-cloud-worker/installed" / name
        user("mkdir", "-p", str(p.parent), check=True)
        user("sh", "-c", 'printf "%s\\n" "$1" > "$2"', "_", version, str(p), check=True)
user("mkdir", "-p", str(home / ".cargo/bin"), check=True)
user("cp", "/fixture/program", str(home / ".cargo/bin/cargo"), check=True)
user("chmod", "+x", str(home / ".cargo/bin/cargo"), check=True)
before = snapshot()
as_root = (fixture / "install-mode").read_text() == "root"
if as_root:
    subprocess.run(["sh", "/fixture/installer"], check=True)
else:
    user("sh", "/fixture/installer", check=True)
facts = json.loads((home / ".local/state/dot-bridge-cloud-worker/setup.json").read_bytes())
assert facts["setup"]["as_root"] == as_root and not facts["setup"]["steps_failed"], facts["setup"]
after = snapshot()
writes = {k: v for k, v in after.items() if before.get(k) != v}
# These are the only non-installation outputs of the offline fixture.
logs = {
    str(home / ".local/state/dot-bridge-cloud-worker/install.log"),
    str(home / ".local/state/dot-bridge-cloud-worker/setup.log"),
    str(home / ".local/state/dot-bridge-cloud-worker/bake-started"),  # marks the bake start (empty)
    "/var/log/dot-bridge-cloud-worker.log",
    "/run/sudo/ts/1000",  # sudo timestamp from the rootless capability probe
}
# The platform's own dot directories and /tmp exec directories are never written (tools run isolated).
PLATFORM = (".config", ".codex", ".docker")


def platform_writes():
    found = [str(p) for d in PLATFORM for p in [home / d, *(home / d).rglob("*")] if p.exists()]
    return found + [str(p) for p in Path("/tmp").glob("codex-*")]


assert not platform_writes(), platform_writes()
isolated = str(home / ".local/state/dot-bridge-cloud-worker/xdg") + "/"
assets = {
    k: v
    for k, v in writes.items()
    if k not in logs
    and not k.startswith(str(home / ".cache/dot-bridge-cloud-worker") + "/")
    and not k.startswith(isolated)
}
for name in ("lease-sshd.py", "lease-sshd.conf"):
    assert str(home / ".local/share/dot-bridge-cloud-worker" / name) in assets
rule = Path("/etc/sudoers.d/90-dot-bridge-agent")
alias = Path("/usr/local/bin/dbrelay")
if as_root:
    assert str(rule) in assets and assets[str(alias)] == ["link", str(home / ".local/bin/dbrelay")]
    assert user("test", "-r", str(rule)).returncode != 0
argv = json.loads((fixture / "argv.json").read_bytes())
bake = user(*argv, text=True, capture_output=True)
assert bake.returncode == 0, bake.stderr
assert not platform_writes(), platform_writes()  # the manifest's version commands run isolated too
marker = home / ".local/share/dot-bridge-cloud-worker/compute-manifest.json"
data = json.loads(marker.read_bytes())["files"]
for name in ("sshd", "ssh-keygen", "ssh-keyscan"):
    path = Path("/usr/sbin" if name == "sshd" else "/usr/bin") / name
    assert data[name][2] == str(path) and data[name][1] == hashlib.sha256(path.read_bytes()).hexdigest()
share = home / ".local/share/dot-bridge-cloud-worker"
programs = [share / n for n in ("lease-sshd.py", "lease-sshd.conf", "isolate.sh", "env.sh", "pins.tsv")]
programs += [home / ".local/bin" / n for n in ("dbrelay", "rootbox", "cw-session-start")]
entries = {v[2]: v for v in data.values()}
for program in programs:
    target, digest, _, link, *_ = entries[str(program)]
    assert digest == hashlib.sha256(program.read_bytes()).hexdigest(), program
    if as_root:
        # The login user can read the program and cannot change it.
        assert target == link == "/opt/dot-bridge-cloud-worker/" + program.name
        assert user("test", "-w", target).returncode != 0 and user("test", "-r", target).returncode == 0
    else:
        assert link is None and target == str(program)
argv[-2] = "verify"
argv.append(bake.stdout.strip())


def verified():
    return user(*argv, capture_output=True).returncode == 0


assert verified()
# Whatever the user installs or edits is not attested, with root as well.
for path in (".bashrc", ".rustup/toolchains/new/bin/rustc", ".cargo/bin/hexyl", ".local/bin/go"):
    user("mkdir", "-p", str((home / path).parent), check=True)
    user("sh", "-c", 'rm -f "$1"; echo mine > "$1"', "_", str(home / path), check=True)
assert verified()
if as_root:
    put("/var/lib/dpkg/status", "another package\n")
    rule.write_bytes(rule.read_bytes() + b"# the user's policy\n")
    assert verified()
    profile = Path("/etc/profile.d/dot-bridge-cloud-worker.sh")
    original = profile.read_bytes()
    profile.write_bytes(b"changed\n")
    assert not verified()
    profile.write_bytes(original)
    assert verified()
relay = home / ".local/bin/dbrelay"
destination = entries[str(relay)][0]
relay.unlink()
relay.symlink_to("/fixture/program")  # the same bytes through another file
assert not verified()
relay.unlink()
if as_root:
    relay.symlink_to(destination)
    os.chown(relay, 1000, 1000, follow_symlinks=False)
    assert verified()
    # Repair reaches the root-owned directory through sudo and leaves the owner and the link as baked.
    moved = Path("/opt/dot-bridge-cloud-worker/rootbox")
    text = moved.read_text()
    moved.write_text("changed\n")
    assert not verified()
    path = str(home / ".local/bin/rootbox")
    item = {"path": path, "target": str(moved), "link": str(moved), "mode": 0o755, "text": text}
    item["digest"] = hashlib.sha256(text.encode()).hexdigest()
    request = gzip.compress(json.dumps({"files": [item], "relay": {}}).encode())
    repair = ["/usr/bin/python3", "-IB", "/fixture/repair.py", argv[-1], argv[-2], base64.b64encode(request).decode()]
    done = user(*repair, text=True, capture_output=True)
    assert done.returncode == 0 and json.loads(done.stdout) == {path: None}, done.stdout + done.stderr
    assert verified() and moved.stat().st_uid == 0
print(f"verified {len(programs)} attested programs and the user's freedom beside them")
