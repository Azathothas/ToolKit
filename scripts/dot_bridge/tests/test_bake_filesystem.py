"""Exercise the root install in a disposable Linux filesystem with networking disabled."""

import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from dot_bridge import cloud_worker_env as cloud

FIXTURES = Path(__file__).parent / "fixtures"
PROGRAM = b"#!/bin/sh\necho fixture\n"
TAILBRIDGE = b"""#!/bin/sh
case "$1 $2" in
  "cloud install")
    dir=$HOME/.dtn
    release=$(printf '%064d' 0)
    mkdir -p "$dir/releases/$release/bin"
    echo "$release" > "$dir/active"
    touch "$dir/environment.sh" "$dir/bridge.sh"
    for b in tailscale tailscaled podnet; do cp /fixture/program "$dir/releases/$release/bin/$b"; done ;;
  "skill ") echo "name: tailbridge" ;;
esac
"""


def linux_command():
    if os.name == "nt":
        distro = os.environ.get("DOT_BRIDGE_TEST_WSL_DISTRO")
        if not distro:
            pytest.skip("Set DOT_BRIDGE_TEST_WSL_DISTRO to run the isolated Linux root installer test.")
        return ["wsl.exe", "--distribution", distro, "--user", "root", "--exec"]
    if os.geteuid() != 0 or not shutil.which("unshare"):
        pytest.skip("The isolated root install needs chroot and a private Linux mount namespace.")
    return []


@pytest.mark.parametrize("as_root", [True, False], ids=["root", "user"])
def test_manifest_covers_installer_writes(tmp_path, monkeypatch, as_root):
    prefix = linux_command()
    isolation = ["unshare", "--mount", "--propagation", "private", "--net", "--pid", "--fork", "--ipc", "--uts"]
    if subprocess.run([*prefix, *isolation, "true"], capture_output=True).returncode:
        pytest.skip("Linux mount or network namespace unavailable")
    (tmp_path / "install-mode").write_text("root" if as_root else "user")
    source = tmp_path / "source"
    shutil.copytree(cloud.SOURCE_DIR, source)
    monkeypatch.setattr(cloud, "SOURCE_DIR", source)
    (tmp_path / "program").write_bytes(PROGRAM)
    (tmp_path / "tailbridge").write_bytes(TAILBRIDGE)
    pins = (source / "pins.tsv").read_text().splitlines()
    for i, line in enumerate(pins):
        if line.startswith(("tailbridge\t", "tailbridge-fallback\t")):
            cells = line.split("\t")
            cells[3] = "PINNED_SHA256=" + hashlib.sha256(TAILBRIDGE).hexdigest()
            pins[i] = "\t".join(cells)
    (source / "pins.tsv").write_text("\n".join(pins) + "\n", newline="\n")
    shutil.copyfile(source / "pins.tsv", tmp_path / "pins.tsv")
    with tarfile.open(tmp_path / "claude", "w:gz") as archive:
        member = tarfile.TarInfo("package/claude")
        member.size = len(PROGRAM)
        archive.addfile(member, io.BytesIO(PROGRAM))
    packages = []
    for name in ("deb", "claude"):
        file = tmp_path / name
        if name == "deb":
            file.write_bytes(b"offline package")
        packages.append(f"{name}\thttps://fixture/{name}\t{hashlib.sha256(file.read_bytes()).hexdigest()}\n")
    (source / "compute-packages.tsv").write_text("".join(packages), newline="\n")
    (source / "relay/build.sh").write_text("cp /fixture/program dbrelay\n", newline="\n")
    (source / "relay/dbrelay.sha256").write_text(hashlib.sha256(PROGRAM).hexdigest() + "  dbrelay\n")
    helpers = tmp_path / "bin"
    helpers.mkdir()

    def tool(name, body):
        p = helpers / name
        p.write_text("#!/bin/sh\nset -eu\n" + body + "\n", newline="\n")
        p.chmod(0o755)

    tool(
        "apt-get",
        """case "$1" in
      update) grep -q 'https:' /etc/apt/sources.list ;;
      install) mkdir -p /opt/fixture-apt/bin /srv/fixture-config
               install -m755 /fixture/program /opt/fixture-apt/bin/pkg
               echo policy > /srv/fixture-config/pkg.conf ;;
    esac""",
    )
    tool("runuser", 'shift 3; exec /usr/bin/setpriv --reuid=1000 --regid=1000 --clear-groups "$@"')
    tool(
        "curl",
        """if [ "$1" = --version ]; then echo fixture; exit; fi
    while [ "$1" != -o ]; do shift; done
    case "$3" in */claude) input=claude;; */deb) input=deb;; *) input=tailbridge;; esac
    cp "/fixture/$input" "$2" """,
    )
    tool(
        "dpkg-deb",
        """mkdir -p "$3/usr/bin"
    for file in tmux rsync nc.openbsd; do cp /fixture/program "$3/usr/bin/$file"; chmod +x "$3/usr/bin/$file"; done""",
    )
    for name in [
        "rg",
        "jq",
        "node",
        "codex",
        "uv",
        "gh",
        "fd",
        "yq",
        "shellcheck",
        "ninja",
        "cmake",
        "cargo",
        "rustc",
    ]:
        tool(name, "echo fixture")
    # Fixtures that behave like the real tools: each writes its per-user state where the real one does
    # (Go's telemetry, the agent CLI's home, the container runtime's config, gh's and soar's config).
    for name, state in (
        ("go", '"${XDG_CONFIG_HOME:-$HOME/.config}/go/telemetry/local"'),
        ("codex", '"${CODEX_HOME:-$HOME/.codex}"'),
        ("docker", '"${DOCKER_CONFIG:-$HOME/.docker}"'),
        ("gh", '"${XDG_CONFIG_HOME:-$HOME/.config}/gh"'),
        ("soar", '"${XDG_CONFIG_HOME:-$HOME/.config}/soar"'),
    ):
        tool(name, f"mkdir -p {state}\necho fixture")
    sources = cloud.load_sources(source)
    (tmp_path / "installer").write_text(cloud.render_install_script(sources), newline="\n")

    class Capture:
        def execute(self, environment, argv, **kwargs):
            (tmp_path / "argv.json").write_text(json.dumps(argv))
            return {"exit_code": 0, "stdout": "0" * 64}

    cloud.guest_manifest(Capture(), "fixture")
    shutil.copyfile(FIXTURES / "root_bake_check.py", tmp_path / "check.py")
    shutil.copyfile(source / "compute-repair.py", tmp_path / "repair.py")
    shutil.copyfile(FIXTURES / "root_bake_namespace.sh", tmp_path / "namespace.sh")
    # Stream fixtures into a Linux temporary directory. WSL may intentionally have no drive mounts.
    archive_bytes = io.BytesIO()
    with tarfile.open(fileobj=archive_bytes, mode="w") as archive:
        for file in tmp_path.iterdir():
            if file != source:
                archive.add(file, arcname=file.name)
    launch = """import os,sys,tarfile,tempfile,subprocess
from pathlib import Path
with tempfile.TemporaryDirectory() as folder:
    path=Path(folder)
    path.chmod(0o755)
    with tarfile.open(fileobj=sys.stdin.buffer,mode='r|') as tar:
        tar.extractall(path,filter='data')
    for item in [path/'program',*(path/'bin').iterdir()]: item.chmod(0o755)
    sys.exit(subprocess.call([*sys.argv[1:],'sh',str(path/'namespace.sh'),folder]))"""
    proc = subprocess.run(
        [*prefix, "python3", "-IB", "-c", launch, *isolation],
        input=archive_bytes.getvalue(),
        capture_output=True,
        timeout=240,
    )
    assert proc.returncode == 0, (proc.stdout + proc.stderr).decode(errors="replace")
    print(proc.stdout.decode().strip().splitlines()[-1])
