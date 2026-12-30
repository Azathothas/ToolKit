import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dot_bridge import cli
from dot_bridge.errors import BridgeError
from test_fix26_l4 import manager as manager


def call(manager, monkeypatch, capsys, *args):
    from dot_bridge import env_access

    worker = manager.start()["worker"]
    access = env_access.open_target(manager.home, manager.backend, manager.asb, worker=worker)
    access.service.execute = Mock(return_value=dict(exit_code=0, stdout="", stderr=""))
    monkeypatch.setattr(env_access, "open_target", lambda *a, **kw: access)
    parsed = cli._build_parser().parse_args(["env", "docker", *args, "--json", "--worker", worker])
    return access, lambda: cli._run_env(parsed, SimpleNamespace(codex_home=manager.home), manager.backend, manager.asb)


def test_login(manager, monkeypatch, capsys):
    import io
    import sys

    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"sample-value\r\n")))
    access, run = call(
        manager, monkeypatch, capsys, "configure", "registry.example", "--username", "build", "--password-stdin"
    )
    assert run() == 0
    res = json.loads(capsys.readouterr().out)
    assert res["status"] == "authenticated"
    args, kw = access.service.execute.call_args
    assert "sample-value" not in str(args)
    assert "sample-value" in kw["environment"].values()
    assert "sample-value" not in str((res, access.audit.tail(20)))


def test_login_failure_hides_remote_output(manager, monkeypatch, capsys):
    monkeypatch.setattr("getpass.getpass", lambda *args: "sample-value")
    access, run = call(manager, monkeypatch, capsys, "configure", "registry.example", "--username", "build")
    access.service.execute.side_effect = BridgeError("sample-value")
    with pytest.raises(BridgeError) as err:
        run()
    assert "sample-value" not in str(err.value)
    assert err.value.__suppress_context__


def test_overlay_request(manager, monkeypatch, capsys):
    access, run = call(
        manager,
        monkeypatch,
        capsys,
        "start",
        "--driver",
        "fuse-overlayfs",
        "--data-dir",
        "/mnt/cache",
        "--mirror-url",
        "https://mirror.example",
    )
    access.service.execute.return_value["stdout"] = "fuse-overlayfs\n"
    assert run() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["context"] == "dot-bridge" and result["driver"] == "fuse-overlayfs"
    assert "/mnt/cache" in access.service.execute.call_args.args[1]


def test_overlay_failure(manager, monkeypatch, capsys):
    access, run = call(manager, monkeypatch, capsys, "start")
    access.service.execute.return_value.update(exit_code=20)
    with pytest.raises(BridgeError, match="dockerd-rootless.sh"):
        run()


def test_probe_selected_context(manager):
    from dot_bridge import env_access

    args = cli._build_parser().parse_args(["env", "info", "--docker-context", "dot-bridge"])
    access = env_access.open_target(manager.home, manager.backend, manager.asb, worker=manager.start()["worker"])
    access.service.info = Mock(return_value={})
    access.service.execute = Mock(
        return_value=dict(exit_code=0, stdout="driver overlay2\nfree 10\nImages 4GB\n", stderr="")
    )
    assert access.info(docker_context=args.docker_context)["docker"]["driver"] == "overlay2"
    assert "dot-bridge" in access.service.execute.call_args.args[1]


def test_guest_start_on_exclusive_storage(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys
    import time
    from pathlib import Path
    from dot_bridge import env_docker_guest

    if os.name != "posix":
        pytest.skip("Guest process needs Linux")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    runtime = tmp_path / "run"
    runtime.mkdir()
    daemon = bindir / "dockerd-rootless.sh"
    keep_running = runtime / "test-running"
    keep_running.touch()
    daemon.write_text("""#!/bin/sh
printf '%s\\n' "$@" > "$XDG_RUNTIME_DIR/args"
while test -e "$XDG_RUNTIME_DIR/../test-running"; do sleep 0.05; done
touch "$XDG_RUNTIME_DIR/finished"
""")
    client = bindir / "docker"
    client.write_text("""#!/bin/sh
case "$1 $2" in
"context inspect") cat "$XDG_RUNTIME_DIR/context";;
"context create") printf %s "${5#host=}" > "$XDG_RUNTIME_DIR/context";;
*) test -s "$XDG_RUNTIME_DIR/dot-bridge-docker/args" && echo overlay2;;
esac
""")
    daemon.chmod(0o755)
    client.chmod(0o755)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ["PATH"])
    argv = [
        sys.executable,
        "-c",
        "import os; os.getuid=lambda: 1000\n" + Path(env_docker_guest.__file__).read_text(),
        "overlay2",
        str(tmp_path),
        "https://mirror.example",
    ]
    try:
        result = subprocess.run(argv, capture_output=True, text=True)
        assert (result.stdout.strip(), result.returncode) == ("overlay2", 0), result.stderr
        assert subprocess.run(argv).returncode == 0
        settings = tmp_path / "dot-bridge-docker/daemon.json"
        arguments = (runtime / "dot-bridge-docker/args").read_text().splitlines()
        assert arguments[arguments.index("--config-file") + 1] == str(settings)
        cfg = json.loads(settings.read_text())
        assert cfg == {
            "storage-driver": "overlay2",
            "data-root": str(tmp_path / "dot-bridge-docker/data"),
            "registry-mirrors": ["https://mirror.example"],
            "features": {"containerd-snapshotter": False},
        }
        assert subprocess.run([*argv[:-1], ""]).returncode == 22
    finally:
        keep_running.unlink()
        if (runtime / "dot-bridge-docker/args").exists():
            deadline = time.monotonic() + 5
            while not (runtime / "dot-bridge-docker/finished").exists():
                assert time.monotonic() < deadline, "Fake daemon did not exit"
                time.sleep(0.02)


@pytest.mark.parametrize("fault", ["context", "probe"])
def test_failed_start_reaps_new_daemon(tmp_path, monkeypatch, fault):
    import os
    import signal
    import subprocess
    import sys

    from dot_bridge import env_docker_guest as guest

    if sys.platform != "linux":
        pytest.skip("Rootless daemon runs on Linux")
    runtime = tmp_path / "run"
    runtime.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setattr(os, "getuid", lambda: 1000)
    monkeypatch.setattr(guest.shutil, "which", lambda name: name)
    monkeypatch.setattr(sys, "argv", ["guest", "overlay2", str(tmp_path), ""])
    launched = []
    popen = subprocess.Popen

    def launch(argv, **kwargs):
        proc = popen([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs)
        launched.append(proc)
        return proc

    def client(argv, **kwargs):
        if argv[1] == "--host" and launched:
            if fault == "probe":
                raise subprocess.TimeoutExpired(argv, 5)
            return subprocess.CompletedProcess(argv, 0, stdout="overlay2")
        return subprocess.CompletedProcess(argv, 1, stdout="")

    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setattr(subprocess, "run", client)
    signal_ownership = []
    killpg = os.killpg

    def signal_group(pgid, sig):
        try:
            os.waitid(os.P_PID, pgid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            signal_ownership.append(True)
        except ChildProcessError:
            signal_ownership.append(False)
        killpg(pgid, sig)

    monkeypatch.setattr(os, "killpg", signal_group)
    mask = os.umask(0o077)
    try:
        with pytest.raises((SystemExit, subprocess.TimeoutExpired)):
            guest.main()
        assert len(launched) == 1
        assert launched[0].poll() is not None, "failed start left its daemon running"
        assert all(signal_ownership), "group signalled after releasing its leader PID"
    finally:
        os.umask(mask)
        for proc in launched:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)


def test_login_uses_private_file_modes(manager, tmp_path, monkeypatch, capsys):
    import os
    import subprocess

    import sys

    if os.name != "posix":
        pytest.skip("Guest login runs on Linux")
    client = tmp_path / "docker"
    credential = tmp_path / "credential"
    client.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "from pathlib import Path\n"
        "Path(os.environ['CREDENTIAL']).write_bytes(sys.stdin.buffer.read().removesuffix(b'\\n'))\n"
    )
    client.chmod(0o700)
    monkeypatch.setattr("getpass.getpass", lambda *args: "sample-value")
    access, run = call(manager, monkeypatch, capsys, "configure", "registry", "--username", "build")

    def execute(env_id, argv, *, environment, timeout_ms):
        result = subprocess.run(
            argv,
            env={**environment, "PATH": str(tmp_path) + os.pathsep + os.defpath, "CREDENTIAL": str(credential)},
            capture_output=True,
            umask=0o022,
            timeout=5,
        )
        assert result.stdout == result.stderr == b""
        return {"exit_code": result.returncode}

    access.service.execute.side_effect = execute
    assert run() == 0
    assert credential.stat().st_mode & 0o077 == 0
    assert credential.read_bytes() == b"sample-value"


def test_login_without_exit_code_reports_unknown_outcome(manager, monkeypatch, capsys):
    monkeypatch.setattr("getpass.getpass", lambda *args: "sample-value")
    access, run = call(manager, monkeypatch, capsys, "configure", "registry", "--username", "build")
    access.service.execute.return_value["exit_code"] = None
    with pytest.raises(BridgeError, match="unknown") as error:
        run()
    assert error.value.code == "exit_code_missing"
    assert access.audit.tail(1)[0]["error_code"] == "exit_code_missing"


def test_login_rejects_another_line_after_maximum_token(manager, monkeypatch, capsys):
    import io
    import sys
    from dot_bridge.errors import ValidationError

    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"a" * 65535 + b"\r\nmore")))
    access, run = call(manager, monkeypatch, capsys, "configure", "registry", "--username", "build", "--password-stdin")
    with pytest.raises(ValidationError):
        run()
    access.service.execute.assert_not_called()


def test_failed_config_write_can_be_retried(tmp_path, monkeypatch):
    import errno
    import os
    import subprocess
    import sys
    from pathlib import Path
    from dot_bridge import env_docker_guest as guest

    if sys.platform != "linux":
        pytest.skip("Rootless daemon runs on Linux")
    runtime = tmp_path / "run"
    runtime.mkdir()
    parent = tmp_path / "storage with spaces"
    parent.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setattr(os, "getuid", lambda: 1000)
    monkeypatch.setattr(guest.shutil, "which", lambda name: name)
    monkeypatch.setattr(sys, "argv", ["guest", "overlay2", str(parent), ""])
    # Stop at the existing, conflicting context. No daemon needs to run in this test.
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, stdout="other"))
    original = Path.write_text

    def short_write(path, value, **kwargs):
        original(path, value[:1], **kwargs)
        raise OSError(errno.ENOSPC, "full")

    mask = os.umask(0o077)
    try:
        with monkeypatch.context() as disk:
            disk.setattr(Path, "write_text", short_write)
            with pytest.raises(OSError):
                guest.main()
        with pytest.raises(SystemExit) as result:
            guest.main()
        assert result.value.code == 23
        assert json.loads((parent / "dot-bridge-docker/daemon.json").read_text())["storage-driver"] == "overlay2"
    finally:
        os.umask(mask)


def test_login_can_supply_stdin_without_a_printf_utility(manager, tmp_path, monkeypatch, capsys):
    import os
    import shutil
    import subprocess

    shell = shutil.which("bash")
    if os.name != "posix" or not shell:
        pytest.skip("Needs a guest shell with configurable builtins")
    client = tmp_path / "docker"
    client.write_text('#!/bin/sh\nIFS= read -r line || :\ntest "$line" = sample-value\n')
    client.chmod(0o700)
    monkeypatch.setattr("getpass.getpass", lambda *args: "sample-value")
    access, run = call(manager, monkeypatch, capsys, "configure", "registry", "--username", "build")

    def execute(env_id, argv, *, environment, timeout_ms):
        _, _, script, *args = argv
        # Some guest shells implement printf with a separate executable.
        # Provide only the registry client; no utility should need the password as an operand.
        result = subprocess.run(
            [shell, "-c", "enable -n printf\n" + script, *args],
            env={"PATH": str(tmp_path), **environment},
            capture_output=True,
            timeout=5,
        )
        return {"exit_code": result.returncode}

    access.service.execute.side_effect = execute
    assert run() == 0


@pytest.mark.parametrize("termination", ["kill", "terminate"])
def test_killed_starter_reaps_unready_daemon(tmp_path, monkeypatch, termination):
    import os
    import subprocess
    import sys
    import time
    from pathlib import Path
    from dot_bridge import env_docker_guest

    if sys.platform != "linux":
        pytest.skip("The guest runs Linux")
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (tmp_path / "docker").write_text("#!/bin/sh\nexit 1\n")
    (tmp_path / "dockerd-rootless.sh").write_text(
        '#!/bin/sh\necho $$ > "$XDG_RUNTIME_DIR/testing.pid"\n'
        'while test ! -f "$XDG_RUNTIME_DIR/finish"; do sleep 0.05; done\n'
    )
    for name in ("docker", "dockerd-rootless.sh"):
        (tmp_path / name).chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    source = Path(env_docker_guest.__file__).read_text()
    if termination == "terminate":
        source = "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN)\n" + source
    starter = subprocess.Popen(
        [sys.executable, "-c", "import os; os.getuid=lambda:1000\n" + source, "overlay2", str(tmp_path), ""]
    )
    pidfile = runtime / "dot-bridge-docker/testing.pid"
    try:
        deadline = time.monotonic() + 5
        while not pidfile.exists() or not pidfile.read_text().strip():
            assert time.monotonic() < deadline
            time.sleep(0.02)
        pid = int(pidfile.read_text())
        getattr(starter, termination)()
        starter.wait(timeout=5)
        deadline = time.monotonic() + 6
        while Path(f"/proc/{pid}").exists():
            assert time.monotonic() < deadline, "unready daemon survived its starter"
            time.sleep(0.05)
    finally:
        (pidfile.parent / "finish").touch()
        if starter.poll() is None:
            starter.kill()
        starter.wait(timeout=5)


def test_long_login_password_reaches_client_through_a_pipe(manager, tmp_path, monkeypatch, capsys):
    import os
    import shutil
    import subprocess
    import sys

    shell = shutil.which("bash")
    if os.name != "posix" or not shell:
        pytest.skip("Guest shell fixture requires Bash")
    client = tmp_path / "docker"
    client.write_text(
        f"#!{sys.executable}\n"
        "import os, stat, sys\n"
        "ok = stat.S_ISFIFO(os.fstat(0).st_mode) and 'REGISTRY_PASSWORD' not in os.environ\n"
        "sys.exit(0 if ok and sys.stdin.buffer.read() == b'x' * 60000 + b'\\n' else 1)\n"
    )
    client.chmod(0o700)
    monkeypatch.setattr("getpass.getpass", lambda *args: "x" * 60000)
    access, run = call(manager, monkeypatch, capsys, "configure", "registry", "--username", "build")

    def execute(env_id, argv, *, environment, timeout_ms):
        completed = subprocess.run(
            [shell, *argv[1:]],
            env={**environment, "BASH_COMPAT": "50", "PATH": str(tmp_path) + os.pathsep + os.defpath},
            capture_output=True,
            timeout=10,
        )
        assert completed.stdout == completed.stderr == b""
        return {"exit_code": completed.returncode}

    access.service.execute.side_effect = execute
    assert run() == 0


def test_registry_service_echo_stays_out_of_rpc_logs(manager, monkeypatch, capsys, caplog):
    from dot_bridge import asb

    marker = "fictional registry input"
    monkeypatch.setattr("getpass.getpass", lambda *args: marker)
    access, run = call(manager, monkeypatch, capsys, "configure", "registry", "--username", "build")

    def refused(*args, **kwargs):
        raise asb._unwrap_asb_error("ExecuteCommand", 500, {"error": {"code": "UNKNOWN", "message": marker}})

    access.service.execute.side_effect = refused
    with pytest.raises(BridgeError, match="outcome is unknown"):
        run()
    assert "rpc_unknown" in caplog.text
    assert marker not in caplog.text
    asb._unwrap_asb_error("ReadDirectory", 500, {"error": {"code": "UNKNOWN", "message": "ordinary diagnostic"}})
    assert "ordinary diagnostic" in caplog.text


def test_docker_help_points_to_guest_and_keeps_compatible_start(capsys):
    parser = cli._build_parser()
    with pytest.raises(SystemExit) as help_exit:
        parser.parse_args(["env", "docker", "--help"])
    help_text = " ".join(capsys.readouterr().out.split())
    assert help_exit.value.code == 0
    assert "configure" in help_text and "start" not in help_text.lower()
    assert "dot_bridge compute up NAME" in help_text
    assert parser.parse_args(["env", "docker", "start", "--worker", "HANDLE"]).docker_verb == "start"


@pytest.mark.parametrize("status", [20, 21, 22, 23, 24, 99])
def test_start_errors_name_the_guest(manager, monkeypatch, capsys, status):
    access, run = call(manager, monkeypatch, capsys, "start")
    access.service.execute.return_value.update(exit_code=status, stderr="private diagnostic")
    with pytest.raises(BridgeError) as failure:
        run()
    assert failure.value.code == "env_command_failed"
    assert "guest" in str(failure.value) and "dot_bridge compute up NAME" in str(failure.value)
    assert "private diagnostic" not in str(failure.value)


def test_managed_start_cli_returns_json_or_text(manager, monkeypatch, capsys):
    access, _ = call(manager, monkeypatch, capsys, "start")
    access.service.execute.return_value.update(exit_code=20)
    args = ["--codex-home", str(manager.home), "env", "docker", "start", "--worker", "HANDLE"]
    assert cli.main([*args, "--json"]) == 1
    failure = json.loads(capsys.readouterr().out)
    assert failure["code"] == "env_command_failed" and "subordinate IDs" in failure["error"]
    assert "dot_bridge compute up NAME" in failure["error"]
    assert cli.main(args) == 1
    assert failure["error"] in capsys.readouterr().err
