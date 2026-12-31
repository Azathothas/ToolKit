# SPDX-License-Identifier: 0BSD
"""A gateway that runs, but would not start again with this version, is named while it still runs."""

import json
import os
import subprocess
import sys
from types import SimpleNamespace

import psutil
import pytest

from dot_bridge import gateway, gateway_lines, updater

PROCESSES = gateway_lines.processes
SERVE_GATEWAYS = updater.serve_gateways
SECRET = "private-token-file.txt"


def line(*words, home="/homes/one"):
    return ["/bin/dot_bridge", "--codex-home", home, "serve", "--port", "18990", "--token-file", SECRET, *words]


def running(monkeypatch, *rows):
    monkeypatch.setattr(gateway_lines, "processes", lambda: iter(rows))


@pytest.mark.parametrize("form", [("--mcp-tool-set", "agents"), ("--mcp-tool-set=agents",)])
def test_a_line_of_an_earlier_release_would_start_again(monkeypatch, form):
    running(monkeypatch, (7, line(*form), None))
    assert gateway_lines.check() == []


@pytest.mark.parametrize("form", [("--mcp-tool-set", "gone"), ("--mcp-tool-set=gone",)])
def test_a_refused_tool_set_is_named_with_the_right_ones(monkeypatch, form):
    running(monkeypatch, (7, line(*form), None))
    (row,) = gateway_lines.check()
    assert (row["state"], row["port"], row["home"], row["pid"]) == ("would be refused", 18990, "/homes/one", 7)
    assert [(o["option"], o["value"]) for o in row["options"]] == [("--mcp-tool-set", "gone")]
    (text,) = gateway_lines.advice([row])
    assert "18990" in text and "--mcp-tool-set gone" in text and "Use one of workers" in text
    assert SECRET not in json.dumps(row) + text


def test_other_refusals_show_no_value_of_the_user(monkeypatch):
    both = line("--mcp-tool-set", "agents", "--gone-option=" + SECRET)
    wrong = line("--max-body-mib", SECRET, home="/homes/two")
    running(monkeypatch, (7, both, None), (8, wrong, None))
    first, second = gateway_lines.check()
    assert [o["option"] for o in first["options"]] == ["--gone-option"]
    assert [o["option"] for o in second["options"]] == ["--max-body-mib"]
    assert SECRET not in json.dumps([first, second]) + "".join(gateway_lines.advice([first, second]))


def test_only_foreground_gateways_that_would_fail(monkeypatch):
    python = [sys.executable, "-I", "release_layout.py", "dot_bridge", "/public/dot_bridge", "--codex-home", "/h"]
    running(
        monkeypatch,
        (1, line("--mcp-tool-set", "full"), None),
        (2, ["/bin/dot_bridge", "mcp", "--tool-set", "agents"], None),
        (3, ["/bin/other", "serve", "--mcp-tool-set", "gone"], None),
        (4, [sys.executable, "-P", "-m", "dot_bridge.gateway", "--codex-home", "/h", "--", "--port", "1"], None),
        (5, ["dot_bridge", "compute", "exec", "m1", "--", "x", "serve", "--mcp-tool-set", "gone"], None),
        (6, [*python, "serve", "--mcp-tool-set", "gone"], None),
        (7, ["/bin/dot_bridge", "serve", "--mcp-tool-set", "gone"], "/from-environment"),
    )
    rows = gateway_lines.check()
    assert {row["pid"] for row in rows} == {6, 7}
    assert {row["home"] for row in rows} == {"/h", "/from-environment"} and {row["port"] for row in rows} == {18426}


def test_a_line_that_cannot_be_read_is_not_checked(monkeypatch, tmp_path):
    record = tmp_path / ".dot_bridge" / "serve-18991.json"
    record.parent.mkdir()
    record.write_text(json.dumps({"pid": 9}))
    running(monkeypatch, (9, None, None))
    monkeypatch.setattr(gateway, "_listener_pid", lambda port: 9)
    (row,) = gateway_lines.check([tmp_path])
    assert (row["state"], row["port"]) == ("not checked", 18991)
    assert "not checked" in gateway_lines.advice([row])[0]
    monkeypatch.setattr(gateway, "_listener_pid", lambda port: None)  # A killed gateway left its record.
    assert gateway_lines.check([tmp_path]) == []


def test_a_real_process_is_found_and_goes_on(monkeypatch, tmp_path):
    monkeypatch.setattr(gateway_lines, "processes", PROCESSES)
    argv = [sys.executable, "-c", "print('up', flush=True); input()", *line("--mcp-tool-set", "gone")]
    with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
        assert proc.stdout.readline().strip() == "up"
        below = {proc.pid, *(child.pid for child in psutil.Process(proc.pid).children(recursive=True))}
        rows = [row for row in gateway_lines.check([tmp_path]) if row["pid"] in below]
        # The update asks the interpreter of the new release.
        report = SERVE_GATEWAYS(sys.executable, [tmp_path])
        assert proc.poll() is None
        proc.communicate("\n", timeout=30)
    assert len(rows) == 1 and rows[0]["port"] == 18990
    assert any("--mcp-tool-set gone" in note for note in report["notes"]) and SECRET not in json.dumps(report)


def test_the_update_report_and_doctor_name_it(monkeypatch, tmp_path, capsys):
    from dot_bridge import cli
    from dot_bridge.errors import BridgeError

    home = tmp_path / "home"
    home.mkdir()
    running(monkeypatch, (7, line("--mcp-tool-set", "gone", home=str(home)), None))
    cli.main(["--codex-home", str(home), "--json", "doctor", "--local-only"])
    report = json.loads(capsys.readouterr().out)
    assert report["serve_gateways"][0]["port"] == 18990
    assert any("--mcp-tool-set gone" in note for note in report["advisories"] if note)

    launcher = tmp_path / ("dot_bridge.exe" if os.name == "nt" else "dot_bridge")
    launcher.touch(mode=0o755)
    (tmp_path / "uv-receipt.toml").touch()
    for name, value in dict(
        release=lambda _: "dot-bridge-v9.0.0",
        install_root=lambda: tmp_path,
        public_launcher=lambda _: launcher,
        base_version=lambda *_: (updater.__version__, None),
        path_launcher=lambda: launcher,
        install_version=lambda *_: None,
        verify=lambda *_: None,
        clients=lambda *_, **__: {},
        find_uv=lambda: "uv",
        resolve_profile=lambda **_: SimpleNamespace(codex_home=home, discovered=[]),
        serve_gateways=lambda _, homes: dict(version="9.0.0", gateways=gateway_lines.check(homes), notes=["note"]),
    ).items():
        monkeypatch.setattr(updater, name, value)
    args = SimpleNamespace(
        to=None, profile=None, cg_config=None, codex_home=home, force=False, unattended=False, dry_run=True
    )
    try:
        preview = updater.update_release(args)
    except BridgeError as exc:
        pytest.fail(str(exc))
    assert "error" not in preview and preview["serve_gateways"]["gateways"][0]["port"] == 18990


def test_doctor_reports_old_versions_for_this_home_only(tmp_path, monkeypatch, capsys):
    import socket
    from filelock import FileLock
    from dot_bridge import cli

    home = tmp_path / "home/user"
    root = home / ".dot_bridge"
    root.mkdir(parents=True)
    calls = []
    monkeypatch.setattr(gateway_lines, "processes", lambda: calls.append(1) or iter(()))
    with socket.socket() as server, FileLock(root / "gateway.owner"):
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        (root / f"serve-{port}.json").write_text(json.dumps(dict(pid=os.getpid(), version="0.2.2")))
        (root / "managed.json").write_text(
            json.dumps(dict(pid=os.getpid(), port=18920, mode="worker", instance="a" * 32, code_version="0.2.3+live"))
        )
        cli.main(["--codex-home", str(home), "doctor", "--local-only", "--json"])
        report = json.loads(capsys.readouterr().out)
        for n, ver in [(port, "0.2.2"), (18920, "0.2.3")]:
            assert any(
                str(n) in line
                and ver in line
                and str(os.getpid()) in line
                and "--graceful" in line
                and "--port" in line
                for line in report["advisories"]
                if line
            )
        assert calls == [1]
    assert gateway_lines.check([home]) == []


def test_same_release_with_build_digest_needs_no_release_restart():
    row = dict(port=18000, pid=12, running_version="0.2.5+build")
    assert not gateway_lines.older_gateways({"/home/user": row}, [], "0.2.5")
