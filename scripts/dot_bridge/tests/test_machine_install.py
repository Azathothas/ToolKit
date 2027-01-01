# SPDX-License-Identifier: 0BSD
"""Exercise the machine installer using local release archives."""

import hashlib
import io
import platform
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

if sys.platform != "linux":
    pytest.skip("The machine installer runs on Linux", allow_module_level=True)

from dot_bridge import machine_agent as agent
from dot_bridge.machine_link import message, parse_line


def release(folder, version):
    items = []
    for name in (agent.CLIENT, agent.COMPANION):
        archive = folder / f"{name}-{version}.tgz"
        with tarfile.open(archive, "w:gz") as bundle:
            content = f"#!/bin/sh\necho codex-cli {version}\n".encode()
            member = tarfile.TarInfo(name)
            member.size = len(content)
            bundle.addfile(member, io.BytesIO(content))
        items.append(dict(name=name, sha256=hashlib.sha256(archive.read_bytes()).hexdigest(), url=archive.as_uri()))
    return items


def test_failed_companion_download_preserves_working_pair(tmp_path):
    root = tmp_path / "installed"
    req = dict(dir=str(root), files={platform.machine(): release(tmp_path, "1.0.0")})
    agent.op_install(req)
    files = release(tmp_path, "2.0.0")
    files[-1]["sha256"] = "0" * 64
    with pytest.raises(agent.Refusal, match="digest"):
        agent.op_install(dict(req, files={platform.machine(): files}))
    path, complete = agent.find_client(root)
    assert complete and agent.client_version(path) == "1.0.0"


def test_concurrent_installers_publish_matching_pairs(tmp_path):
    root = tmp_path / "installed"
    processes = []
    for version in ("1.0.0", "2.0.0"):
        request = dict(op="install", dir=str(root), files={platform.machine(): release(tmp_path, version)})
        # Feed the SSH bootstrap protocol to two independent processes.
        child = subprocess.Popen(
            [sys.executable, "-I", "-c", "import sys;b=sys.stdin.buffer;SOURCE=b.read(int(b.readline()));exec(SOURCE)"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        child.stdin.write(message(request))
        child.stdin.close()
        processes.append((child, version))
    for child, version in processes:
        assert child.wait(15) == 0
        reply = parse_line(child.stdout.read().splitlines()[-1])
        assert reply["result"]["version"] == version
        path = Path(reply["result"]["installed"])
        assert agent.client_version(path) == agent.client_version(path.with_name(agent.COMPANION)) == version


def test_worker_checks_version_before_using_client(tmp_path, monkeypatch):
    root = tmp_path / "installed"
    choices = [tmp_path / "first" / agent.CLIENT, tmp_path / "home" / ".local/bin" / agent.CLIENT]
    for path, version in zip(choices, ("broken", "codex-cli 1.2.3")):
        path.parent.mkdir(parents=True)
        path.write_text('#!/bin/sh\n[ "$1" = --version ] || exit 99\necho "' + version + '"\n')
        path.chmod(0o755)
        path.with_name(agent.COMPANION).touch(mode=0o755)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", str(choices[0].parent))
    assert agent.require_client(root) == str(choices[1])
    with pytest.raises(agent.Refusal, match="version"):
        agent.require_client(root, str(choices[0]))


@pytest.mark.parametrize("chosen", [False, True])
def test_a_client_that_answers_late_is_still_the_client(tmp_path, monkeypatch, chosen):
    """Twenty workers that start at once make a machine slow. That was taken for a broken client: the start was refused,
    or the whole client was downloaded again."""
    path = tmp_path / "bin" / agent.CLIENT
    path.parent.mkdir()
    for name in (agent.CLIENT, agent.COMPANION):
        path.with_name(name).write_text("#!/bin/sh\n")
        path.with_name(name).chmod(0o755)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", str(path.parent))

    def late(argv, **options):
        raise agent.subprocess.TimeoutExpired(argv, options["timeout"])

    monkeypatch.setattr(agent.subprocess, "run", late)
    assert agent.require_client(tmp_path / "root", str(path) if chosen else None) == str(path)
    assert not (tmp_path / "root/client-version.json").exists()


@pytest.mark.parametrize("selected", [None, "/chosen/client"])
def test_worker_prepares_private_release_only_for_discovery(tmp_path, monkeypatch, selected):
    from dot_bridge import machines
    from dot_bridge.errors import BridgeError
    from contextlib import nullcontext

    root = tmp_path / "machines"
    (root / "tls").mkdir(parents=True)
    (root / "tls/ca.pem").write_text("test")
    monkeypatch.setattr(machines, "ensure_supervisor", lambda *_: None)
    monkeypatch.setattr(machines, "supervisor", lambda *_: {"tunnels": {"guest": {"state": "up"}}})
    monkeypatch.setattr(machines, "folder", lambda *_: root)
    monkeypatch.setattr(machines, "tools", lambda: {})
    monkeypatch.setattr(machines, "machine", lambda *_: {"client": selected, "token_sha256": "test"})
    monkeypatch.setattr(machines, "_lock", lambda *_: nullcontext())
    actions = []

    def call(home, name, action, request, **options):
        actions.append(action)
        if len(actions) == 1:
            raise BridgeError("The version of the CLI could not be verified.", code="machine_client_missing")
        if action == "install":
            assert request["files"] == machines.CLIENT_FILES
        return {"ready": True}

    monkeypatch.setattr(machines, "call", call)
    if selected:
        with pytest.raises(BridgeError, match="version"):
            machines.prepare(tmp_path, "guest")
        assert actions == ["prepare"]
    else:
        assert machines.prepare(tmp_path, "guest")["ready"]
        assert actions == ["prepare", "install", "prepare"]


@pytest.mark.parametrize(
    "printed, version",
    [
        ("codex-cli 0.178.0", "0.178.0"),
        ("codex 0.178.0", "0.178.0"),
        ("codex-cli 0.178.0-alpha.3", "0.178.0-alpha.3"),
        ("WARNING: no terminal\ncodex-cli 0.178.0", "0.178.0"),
        ("codex-cli 0.178.0-alpha.3\nA new version 9.9.9 is available.", "0.178.0-alpha.3"),
        ("codex-cli", None),
        ("codex-cli unknown", None),
        ("codex-cli 0.178", None),
        ("node 22.1.0", None),
        ("another codex-cli 0.178.0", None),
        ("codex-cli 0.178.0 is missing", None),
        ("/bin/sh: codex: not found", None),
    ],
)
def test_client_version_reads_the_line_of_the_client(tmp_path, printed, version):
    path = tmp_path / agent.CLIENT
    path.write_text(f"#!/bin/sh\ncat <<'TEXT'\n{printed}\nTEXT\n")
    path.chmod(0o755)
    assert agent.client_version(str(path)) == version
