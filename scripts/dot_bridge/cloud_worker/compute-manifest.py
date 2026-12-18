"""Run as the guest login user. Verification only reads files and emits a digest."""
import hashlib
import json
import os
from pathlib import Path
import pwd
import shutil
import subprocess
import sys

home = Path.home()
marker = home / ".local/share/dot-bridge-cloud-worker/compute-manifest.json"
versions = {
    "tmux": "-V", "rsync": "--version", "nc": "-h", "claude": "--version",
    "dbrelay": "version", "git": "--version", "jq": "--version", "curl": "--version",
    "python3": "--version", "rg": "--version", "node": "--version", "codex": "--version",
    "uv": "--version", "gh": "--version",
}
def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()

def inventory():
    paths = {name: Path(shutil.which(name) or "") for name in (*versions, "rootbox")}
    paths["tailbridge"] = home / ".dtn-tailbridge"
    active = (home / ".dtn/active").read_text().strip()
    if len(active) != 64 or any(c not in "0123456789abcdef" for c in active):
        sys.exit("invalid tailbridge release")
    for name in ("tailscale", "tailscaled", "podnet"):
        paths[name] = home / ".dtn/releases" / active / "bin" / name
    packages = home / ".local/opt/compute-packages/usr"
    for directory in ("bin", "lib"):
        for path in (packages / directory).rglob("*"):
            if path.is_file():
                paths[str(path.relative_to(packages))] = path
    return {name: [str(path.resolve(strict=True)), digest(path)] for name, path in paths.items()}

if pwd.getpwuid(os.getuid()).pw_name != "agent":
    sys.exit("expected the SSH login user")
files = inventory()
if files["dbrelay"][1] != sys.argv[2]:
    sys.exit("relay digest mismatch")
if sys.argv[1] == "bake":
    reported = {}
    for name, flag in versions.items():
        result = subprocess.run([files[name][0], flag], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, timeout=30)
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
