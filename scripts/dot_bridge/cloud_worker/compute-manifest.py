"""Attest the bridge's own programs on a lease. Runs as the login user.

bake     record the attested files and the installed tools, write the manifest and print its digest
verify   refuse unless every attested file equals its record; print the manifest digest
inspect  print what differs as JSON (`compute repair`)

The login user's home belongs to the user. Only the programs below are attested there, never an installation
root, a dotfile or a tool. The other recorded tools are evidence of the bake and are not compared again.
"""

import hashlib
import json
import os
import pwd
import shutil
import stat
import subprocess
import sys
from pathlib import Path

home = Path.home()
share = home / ".local/share/dot-bridge-cloud-worker"
state = home / ".local/state/dot-bridge-cloud-worker"
marker = share / "compute-manifest.json"
# `compute repair` restores a lost manifest from this copy.
spare = state / "compute-manifest.json"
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
# A bake without one of these tools is not published.
recorded = (
    *versions,
    *("docker", "sh", "awk", "sed", "setsid", "fd", "yq", "shellcheck", "ninja", "cmake", "soar"),
    *("go", "rustc", "cargo"),
)
# The keys equal those of earlier manifests, so an earlier bake is held to the same narrow set.
programs = {
    "lease-sshd.py": share / "lease-sshd.py",
    "lease-sshd.conf": share / "lease-sshd.conf",
    "dbrelay": home / ".local/bin/dbrelay",
    "rootbox": home / ".local/bin/rootbox",
    "cw-session-start": home / ".local/bin/cw-session-start",
    "podportal": home / ".local/bin/podportal",
    **{str(share / name): share / name for name in ("isolate.sh", "env.sh", "pins.tsv")},
}
# Written only by a bake that had root.
etc = (Path("/etc/profile.d/dot-bridge-cloud-worker.sh"), Path("/etc/apt/apt.conf.d/90dot-bridge-ca"))
FIELDS = ("target", "digest", "path", "link", "mode", "uid", "gid")
CA_FILES = ("SSL_CERT_FILE", "CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE", "GIT_SSL_CAINFO", "NODE_EXTRA_CA_CERTS")


def entry(path):
    """The lookup name as well as the final target, or None: a link to other bytes or another file differs."""
    try:
        target = path.resolve(strict=True)
        if not stat.S_ISREG(target.stat().st_mode):
            return None
        with target.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        link = path.lstat()
        shown = os.readlink(path) if path.is_symlink() else None
    except (OSError, RuntimeError):
        return None
    return [str(target), digest, str(path), shown, link.st_mode, link.st_uid, link.st_gid]


def attested(plane, expected):
    files = {}
    # Runtime uses Debian's system tools by absolute path, whatever a login PATH holds.
    for name, directory in (("sshd", "/usr/sbin"), ("ssh-keygen", "/usr/bin"), ("ssh-keyscan", "/usr/bin")):
        executable = shutil.which(name, path=directory)
        files[name] = entry(Path(executable)) if executable else None
    files.update({name: entry(path) for name, path in programs.items()})
    if "podportal" not in expected and (files["podportal"] is None or expected):
        del files["podportal"]  # A bake with an open pin has none. One that the user put there is the user's.
    files.update({str(path): entry(path) for path in etc})
    # The platform selects its CA files through the environment. Bind the selection and the bytes, so a selection
    # of the bake that is gone now differs as well.
    files.update({key: None for key in expected if key in CA_FILES or key.startswith("SSL_CERT_DIR:")})
    files["system-ca"] = entry(Path("/etc/ssl/certs/ca-certificates.crt"))
    for key in CA_FILES:
        if value := os.environ.get(key):
            files[key] = entry(Path(value))
    for value in filter(None, os.environ.get("SSL_CERT_DIR", "").split(os.pathsep)):
        directory = Path(value)
        files["SSL_CERT_DIR:" + value] = [str(directory.resolve()), "directory"]
        files.update({str(path): entry(path) for path in directory.glob("*")})
        files.update({key: None for key in expected if Path(key).parent == directory and key not in files})
    # The guest's inputs lie in /workspace. On a direct host that directory belongs to the user.
    inputs = Path("/workspace/compute-guest-in")
    if plane == "guest" and (inputs.is_dir() or any(key.startswith("uml/") for key in expected)):
        for name in ("setup.sh", "kit.pin", "e2fsck", "resize2fs", "debugfs", "proxy-ca.pem", "proxy-ca.sha256"):
            files["uml/" + name] = unlinked(inputs / name)
        for name in ("guest-tools.json", "podnet"):
            files["uml/" + name] = entry(inputs / name)
        files["uml/releases"] = entry(inputs / "releases/index.json")
        files["uml/image-size"] = entry(inputs / "releases/image-size")
        files["uml/bwrap"] = entry(inputs / "bwrap")
    return files


def unlinked(path):
    found = entry(path)
    return found if found and found[0] == str(path) else None


def changed(key, before, now):
    """The fields that differ. A bridge program is its bytes, its own link, its owner and its permissions.

    Where the directories of the home lead, the group, and permissions that the user took from others do not count."""
    fields = [field for field, x, y in zip(FIELDS, before, now, strict=False) if x != y]
    if key in programs:
        narrower = now[4] | (before[4] & 0o077) == before[4]
        fields = [f for f in fields if f not in ("target", "gid") and not (f == "mode" and narrower)]
    return fields


def differences(files, expected):
    found = []
    for key, now in files.items():
        before = expected.get(key)
        # An earlier bake recorded a dangling link in a CA directory without a digest.
        before = before if before and before[1] else None
        if before and now:
            how = ",".join(changed(key, before, now))
        else:
            how = "missing" if before else "new" if now else ""
        path = ((before or now or [])[2:3] or [key])[0]
        if how == "missing" and key in CA_FILES and not os.environ.get(key):
            how, path = "unset", key
        if how:
            found.append({"key": key, "path": path, "how": how, "expected": before})
    return found


def refuse(reason, found=()):
    # Names only, never digests or contents.
    names = [f"{item['path']} ({item['how']})" for item in found]
    print(
        "manifest-difference: " + json.dumps({"reason": reason, "entries": names[:4], "count": len(names)}),
        file=sys.stderr,
    )
    sys.exit(reason)


def read(path, pin):
    try:
        data = path.read_bytes()
    except OSError:
        return "missing", None
    return ("ok", data) if hashlib.sha256(data).hexdigest() == pin else ("changed", None)


if pwd.getpwuid(os.getuid()).pw_name != "agent":
    sys.exit("expected the SSH login user")
plane, mode, relay_pin = sys.argv[1:4]
if mode == "bake":
    files = attested("guest", {})
    # The other absolute paths are files in /etc and the members of a CA directory.
    optional = ("system-ca", "uml/guest-tools.json", "uml/podnet")
    required = [key for key in files if key in programs or not Path(key).root and key not in optional]
    if absent := [key for key in required if files[key] is None]:
        sys.exit("manifest requires a regular file: " + ", ".join(absent))
    if files["dbrelay"][1] != relay_pin:
        sys.exit("relay digest mismatch")
    for name in recorded:
        found = files.get(name) or entry(Path(shutil.which(name) or ""))
        if found is None:
            sys.exit(f"required executable missing: {name}")
        files[name] = found
    files = {key: value for key, value in files.items() if value is not None}
    reported = {}
    # Version commands run isolated: their config, caches and data go to compute's state directory.
    isolate = ["/bin/sh", str(share / "isolate.sh"), str(state / "xdg")]
    for name, flag in versions.items():
        result = subprocess.run(
            [*isolate, files[name][0], flag], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=30
        )
        if result.returncode and name != "nc":
            sys.exit(f"version check failed for {name}")
        reported[name] = result.stdout.strip().splitlines()[0][:160]
    contents = {str(path): path.read_text() for path in etc if str(path) in files}
    data = json.dumps({"files": files, "versions": reported, "contents": contents}, sort_keys=True).encode()
    marker.write_bytes(data)
    spare.write_bytes(data)
    print(hashlib.sha256(data).hexdigest())
elif mode in ("verify", "inspect"):
    pin = sys.argv[4]
    status, data = read(marker, pin)
    if mode == "verify" and data is None:
        refuse(f"compute manifest {status}")
    copy, other = read(spare, pin)
    data = data or other
    manifest = json.loads(data) if data else {}
    expected = manifest.get("files", {})
    found = differences(attested(plane, expected), expected) if data else []
    if mode == "inspect":
        contents = manifest.get("contents", {})
        print(json.dumps({"manifest": status, "copy": copy, "differences": found, "contents": contents}))
    elif found:
        refuse("compute manifest mismatch", found)
    elif expected["dbrelay"][1] != relay_pin:
        refuse("relay digest mismatch")
    else:
        print(pin)
else:
    sys.exit("invalid mode")
