# SPDX-License-Identifier: 0BSD
"""A saved output of `compute ssh-config` goes on working after an update of the bridge."""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from dot_bridge import compute_session as session
from dot_bridge import install_mcp, login_entry, updater
from dot_bridge.compute_keys import binary
from dot_bridge.errors import ValidationError
from dot_bridge.fileio import atomic_write_bytes
from dot_bridge.release_layout import TAG, VERSIONS

ROOT = Path(__file__).resolve().parents[1]
UV_CACHE = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "uv"
EXE = ".exe" if os.name == "nt" else ""
# Each start writes the version that runs, so that the last line names the one that answered.
MARK = """
import os as _os
if _os.environ.get("BRIDGE_TEST_MARK"):
    with open(_os.environ["BRIDGE_TEST_MARK"], "a") as _stream:
        _stream.write(__version__ + "\\n")
"""


@pytest.fixture(scope="module")
def builds(tmp_path_factory):
    """Two versions of this bridge, as folders that uv installs."""
    folder = tmp_path_factory.mktemp("builds")
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "VIRTUAL_ENV", "PYTHONHOME")}
    env["UV_OFFLINE"] = "1"
    if os.name == "posix":
        env.setdefault("UV_CACHE_DIR", str(UV_CACHE))

    def run(*argv, **extra):
        # One text is a command line as it is, for Windows.
        argv = argv if len(argv) > 1 else argv[0]
        out = subprocess.run(
            argv, env=env | extra, cwd=folder, capture_output=True, encoding="utf-8", timeout=120, input=""
        )
        return SimpleNamespace(code=out.returncode, out=out.stdout, err=out.stderr)

    built = run("uv", "build", "--sdist", str(ROOT), "--out-dir", str(folder), "--python", sys.executable)
    assert built.code == 0, built.err[-2000:]
    (sdist,) = folder.glob("*.tar.gz")
    sources = {}
    for version in ("7.0.1", "7.0.2"):
        with tarfile.open(sdist) as archive:
            archive.extractall(folder / version, filter="data")
        (sources[version],) = (folder / version).iterdir()
        init = sources[version] / "src/dot_bridge/__init__.py"
        text = init.read_text(encoding="utf-8")
        line = next(line for line in text.splitlines() if line.startswith("__version__ = "))
        init.write_text(text.replace(line, f'__version__ = "{version}"') + MARK, encoding="utf-8")
    return SimpleNamespace(run=run, sources=sources)


class Installation:
    def __init__(self, builds, folder):
        self.builds, self.folder = builds, folder
        self.home, self.mark = folder / "home", folder / "mark"
        (self.home / ".dot_bridge").mkdir(parents=True)
        self.versions = folder / "tools/dot-bridge" / VERSIONS

    def uv(self, version, root, *options):
        dirs = {"UV_TOOL_DIR": str(root / "tools"), "UV_TOOL_BIN_DIR": str(root / "bin")}
        source = str(self.builds.sources[version])
        done = self.builds.run("uv", "tool", "install", *options, "--python", sys.executable, source, **dirs)
        assert done.code == 0, done.err[-2000:]

    def install(self, version):
        self.uv(version, self.folder, "--force")

    def select(self, version):
        """What `dot_bridge update` leaves behind: a folder for the release, the pointer, and no older release."""
        before = updater.selected(self.versions)
        tag = "dot-bridge-v" + version
        (self.versions / tag).mkdir(parents=True)
        (self.versions / tag / "lease").touch()
        self.uv(version, self.versions / tag)
        updater.point(self.versions, tag)
        if before:
            # Windows deletes no file that a program has loaded, also through another name in the cache of uv.
            (self.versions / before).rename(self.folder / before)

    def save(self):
        """The lines of a saved file that start a program."""
        launcher = str(self.folder / "bin" / ("dot_bridge" + EXE))
        target = self.folder / "saved.conf"
        argv = [launcher, "--codex-home", str(self.home), "compute", "ssh-config", "--output", str(target)]
        done = self.builds.run(*argv)
        assert done.code == 0, done.err
        self.saved = target
        lines = [line.split(None, 1) for line in target.read_text(encoding="utf-8").splitlines()]
        return {word: rest.replace("%%", "%") for word, rest in (line for line in lines if len(line) == 2)}

    def answers(self, *argv):
        """(the version that answered, what it said)"""
        self.mark.unlink(missing_ok=True)
        done = self.builds.run(*argv, BRIDGE_TEST_MARK=str(self.mark))
        return self.mark.read_text().split()[-1] if self.mark.exists() else None, done.err


def words(command):
    """The command line as OpenSSH hands it over: to CreateProcess on Windows, to sh elsewhere."""
    command = command.replace("%n", "nosuch.dbr")
    return [command] if os.name == "nt" else ["sh", "-c", "exec " + command]


@pytest.mark.parametrize("way", ["install", "select"])
def test_a_saved_file_works_with_the_next_build(builds, tmp_path, way):
    pc = Installation(builds, tmp_path / "a folder")
    pc.install("7.0.1")
    if way == "select":  # `dot_bridge update` keeps each release in a folder of its own and removes it later.
        pc.select("7.0.1")
    saved = pc.save()
    for version in ("7.0.1", "7.0.2"):
        if version == "7.0.2":
            getattr(pc, way)(version)
        for word in ("ProxyCommand", "KnownHostsCommand"):
            answered, said = pc.answers(*words(saved[word]))
            assert answered == version and "no_active_record" in said and "nosuch" in said
    # OpenSSH itself reads the file and starts the program of the second build.
    answered, said = pc.answers(binary("ssh"), "-F", str(pc.saved), "nosuch.dbr", "true")
    assert answered == "7.0.2" and "no_active_record" in said


KIT_READER = """
import sys
from dot_bridge import compute_guest as guest
print(len(guest.FILES), flush=True)
sys.stdin.readline()
try:
    guest.read_kit()
    print("as built")
except guest.BridgeError as exc:
    print(exc.details["reason"])
"""


@pytest.mark.skipif(os.name == "nt", reason="Windows replaces no folder with a program that runs.")
@pytest.mark.parametrize(("way", "said"), [("folder of its own", "as built"), ("in place", "program_replaced")])
def test_what_an_update_does_to_the_files_of_a_process_that_runs(builds, tmp_path, way, said):
    """`dot_bridge update` never changes the folder of a release. An installation into the same folder does."""
    pc = Installation(builds, tmp_path / "pc")
    kit = builds.sources["7.0.2"] / "src/dot_bridge/guest_kit/verify.py"
    kit.write_text(kit.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    first = pc.versions / "dot-bridge-v7.0.1" if way == "folder of its own" else pc.folder
    first.mkdir(parents=True, exist_ok=True)
    pc.uv("7.0.1", first, "--force")
    python = first / "tools/dot-bridge/bin/python"
    pipes = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    with subprocess.Popen([str(python), "-I", "-c", KIT_READER], **pipes) as process:
        assert process.stdout.readline() == "12\n"
        if way == "folder of its own":
            (pc.versions / "dot-bridge-v7.0.2").mkdir()
            pc.uv("7.0.2", pc.versions / "dot-bridge-v7.0.2")
            updater.point(pc.versions, "dot-bridge-v7.0.2")
        else:
            pc.uv("7.0.2", first, "--force")
        assert process.communicate("go\n", timeout=60)[0].strip() == said


@pytest.fixture
def switched(tmp_path, monkeypatch):
    """An installation with a selected release, whose Python only says how it was started."""
    release = tmp_path / VERSIONS / "dot-bridge-v7.0.1"
    python = release / "tools/dot-bridge" / Path(*login_entry._PYTHON)
    python.parent.mkdir(parents=True)
    python.touch()
    (release / "lease").touch()
    (tmp_path / VERSIONS / "current").write_text("dot-bridge-v7.0.1\n")
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    started = []
    monkeypatch.setattr(os, "execv", lambda program, argv: started.append(argv))
    monkeypatch.setattr(subprocess, "call", lambda argv: started.append(argv) or 78)
    return SimpleNamespace(root=tmp_path, release=release, python=python, started=started)


LOGIN = ["--codex-home", "HOME", "compute", "proxy", "box.dbr"]


@pytest.mark.parametrize("verb", ["proxy", "known-host"])
def test_a_login_goes_straight_to_the_selected_release(switched, verb):
    argv = [*LOGIN[:3], verb, "box.dbr"]
    assert login_entry.hand_over(argv) == (78 if os.name == "nt" else None)
    assert switched.started == [[str(switched.python), "-I", "-m", "dot_bridge", *argv]]


@pytest.mark.parametrize("code", [0, 78])
def test_login_entry_exits_with_the_selected_release_code(monkeypatch, code):
    from dot_bridge import __main__

    monkeypatch.setattr(sys, "argv", ["dot_bridge", *LOGIN])

    def selected(argv):
        assert argv == LOGIN
        return code

    monkeypatch.setattr(login_entry, "hand_over", selected)
    with pytest.raises(SystemExit) as exit_status:
        __main__.run()
    assert exit_status.value.code == code


def test_a_home_with_the_name_of_a_verb_is_no_login(switched):
    assert login_entry.hand_over(["--codex-home", "proxy", "compute", "list"]) is None
    assert login_entry.hand_over(["--codex-home", "proxy", "compute", "list", "known-host"]) is None
    assert not switched.started


@pytest.mark.parametrize(
    "tag",
    [
        "dot-bridge-v0.2.0",
        "dot-bridge-v10.0.19",
        "..",
        ".",
        "",
        "dot-bridge-v1.2",
        "dot-bridge-v1.2.3/..",
        "dot-bridge-v1.2.x",
    ]
    + [
        "dot-bridge-v1..3",
        "dot-bridge-v1.2.3.4",
        "x-dot-bridge-v1.2.3",
        "dot-bridge-v\u0661.2.3",
        "dot-bridge-v1.2.3-v1.2.3",
    ],
)
def test_the_short_way_and_the_updater_know_the_same_releases(tag):
    assert login_entry._is_release(tag) == bool(TAG.fullmatch(tag))


def test_no_pointer_leads_out_of_the_folder_of_the_releases(switched):
    """Everything that a release has lies one folder higher too."""
    shutil.copytree(switched.release, switched.root, dirs_exist_ok=True)
    (switched.root / VERSIONS / "current").write_text("..")
    assert login_entry.hand_over(LOGIN) is None and not switched.started


@pytest.mark.parametrize("case", ["another command", "not selected", "no such release", "no lease"])
def test_everything_else_goes_the_ordinary_way(switched, case):
    pointer = switched.root / VERSIONS / "current"
    argv = ["--codex-home", "HOME", "compute", "list", "--json"] if case == "another command" else LOGIN
    if case == "not selected":
        pointer.unlink()
    elif case == "no such release":
        pointer.write_text("dot-bridge-v7.0.9")
    elif case == "no lease":
        (switched.release / "lease").unlink()
    assert login_entry.hand_over(argv) is None and not switched.started


@pytest.mark.skipif(os.name == "nt", reason="Windows keeps a folder whose file is open")
def test_no_update_removes_the_release_during_a_login(switched, monkeypatch):
    import fcntl

    with (switched.release / "lease").open("rb") as lease:
        fcntl.flock(lease, fcntl.LOCK_EX)  # An update removes this release now.
        assert login_entry.hand_over(LOGIN) is None and not switched.started
    held = []

    def run(program, argv):
        with (switched.release / "lease").open("rb") as other, pytest.raises(BlockingIOError):
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        held.append(argv)

    monkeypatch.setattr(os, "execv", run)
    login_entry.hand_over(LOGIN)
    assert held


@pytest.mark.parametrize("installed", [True, False])
def test_the_blocks_name_the_command_of_an_installation(tmp_path, monkeypatch, installed):
    launcher = tmp_path / "tools with spaces" / ("dot_bridge" + EXE)
    launcher.parent.mkdir()
    if installed:
        launcher.touch()
        monkeypatch.setattr(install_mcp, "CHECKOUT", {})
        monkeypatch.setattr(install_mcp, "launcher_command", lambda: str(launcher))
    text = session.ssh_config(tmp_path)
    program = (launcher if installed else Path(sys.executable)).as_posix()
    found = [
        shlex.split(line)[1] for line in text.splitlines() if "compute proxy" in line or "compute known-host" in line
    ]
    assert found == [program, program], json.dumps(found)
    if installed:  # The Python of one release would work only until the next update.
        launcher.unlink()
        with pytest.raises(ValidationError, match="which is missing. Install it again"):
            session.ssh_config(tmp_path)


@pytest.mark.parametrize("name", ["with space", "pct %h end", "100% me", "non-ascii \u00e9"])
def test_openssh_finds_the_key_in_every_home(tmp_path, monkeypatch, name):
    """OpenSSH replaces %h in the path of a key, and newer versions also in the Include with the names of the leases."""
    handle = "env-" + "a" * 32
    home = tmp_path / name
    client = home / ".dot_bridge/compute-ssh" / (handle + session.SUFFIX) / "client"
    client.parent.mkdir(parents=True)
    argv = [binary("ssh-keygen"), "-q", "-t", "ed25519", "-N", "", "-f", str(client)]
    subprocess.run(argv, check=True, stdin=subprocess.DEVNULL, timeout=30)
    monkeypatch.setattr(session, "guest_aliases", lambda rows: {"box": handle})
    session.write_ssh_names(home, dict)
    saved = tmp_path / "saved.conf"
    saved.write_text(session.ssh_config(home), encoding="utf-8")
    ends = "ProxyCommand=" + session.command_text([sys.executable, "-c", "pass"])
    for host in (handle, "box"):
        log = tmp_path / f"{host}.log"  # The ssh of Windows never ends with -v and a pipe.
        argv = [binary("ssh"), "-v", "-E", str(log), "-F", str(saved), "-o", ends, host + session.SUFFIX, "true"]
        subprocess.run(argv, capture_output=True, timeout=60, input=b"")
        said = log.read_text(encoding="utf-8", errors="replace")
        used = [line.partition("identity file ")[2] for line in said.splitlines() if "identity file " in line]
        assert any("client type " in line and not line.endswith(" type -1") for line in used), (host, said[-1500:])


def test_openssh_includes_only_the_named_bracketed_profile(tmp_path):
    home = tmp_path / "profile[ab]"
    for profile, port in ((home, 2101), (tmp_path / "profilea", 2102)):
        names = session.names_file(profile)
        names.parent.mkdir(parents=True)
        # As the bridge writes it. Windows OpenSSH refuses an included file that inherited the rights of a test folder.
        atomic_write_bytes(names, f"Host box.dbr\n    Port {port}\n".encode(), require_private=True)
    saved = tmp_path / "saved.conf"
    saved.write_text(session.ssh_config(home, "portal"), encoding="utf-8")
    ssh = os.environ.get("DOT_BRIDGE_TEST_SSH") or binary("ssh")
    settings = subprocess.check_output(
        [ssh, "-G", "-F", saved.as_posix(), "box.dbr"],
        stdin=subprocess.DEVNULL,
        env=session.compute_keys.own_pipes(),
        text=True,
        timeout=15,
    )
    assert "port 2101" in settings.splitlines()
