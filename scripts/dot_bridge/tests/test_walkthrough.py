# SPDX-License-Identifier: 0BSD
"""Offline first-run failures."""

import errno
import os
from urllib.error import URLError

import pytest

from dot_bridge import post_install
from dot_bridge.errors import ValidationError


@pytest.mark.parametrize("failure", [URLError(ConnectionRefusedError()), TimeoutError()])
def test_setup_download_failure(tmp_path, monkeypatch, failure):
    def unavailable(*args, **kwargs):
        raise failure

    monkeypatch.setattr(post_install.urllib.request, "urlopen", unavailable)
    target = tmp_path / "client"
    with pytest.raises(ValidationError, match=r"download.*connection.*dot_bridge post-install"):
        post_install._provision_codex(target, post_install._CodexPlan())
    assert not target.exists()


@pytest.mark.parametrize("as_json", [False, True])
def test_watch_missing_login_stops_immediately(as_json, capsys):
    from dot_bridge.errors import AuthError
    from dot_bridge.watch import watch_events

    class SignedOut:
        def stream_events(self, **kwargs):
            raise AuthError("Sign in with `codex login`.")

    assert watch_events(None, ws_client=SignedOut(), as_json=as_json, sleep_fn=lambda _: pytest.fail("retried")) == 1
    output = capsys.readouterr().out
    assert "codex login" in output
    assert "reconnect" not in output


def test_stop_without_lease_preserves_refusal(monkeypatch):
    from types import SimpleNamespace

    from dot_bridge import compute_job

    refusal = {"state": "refused", "reason": "no_active_record", "detail": "Run dot_bridge compute list."}
    monkeypatch.setattr(compute_job, "ask", lambda *args, **kwargs: (refusal, 1))
    args = SimpleNamespace(job_action="stop", name="check", lease="missing", as_json=False)
    assert compute_job.command(None, args) == (refusal, 1)


@pytest.mark.parametrize(("action", "option"), [("run", "--brief"), ("send", "--message")])
def test_missing_fleet_input(tmp_path, action, option):
    from types import SimpleNamespace

    from dot_bridge import fleet

    args = SimpleNamespace(fleet_action=action, name="review", fleet_file=tmp_path / "missing.md")
    with pytest.raises(ValidationError, match=f"File not found.*{option}"):
        fleet.run(args, tmp_path, None)


@pytest.mark.parametrize("pin", [None, "dot-bridge-v0.2.0"])
def test_offline_update_preview_stays_a_preview(tmp_path, monkeypatch, pin):
    from types import SimpleNamespace

    from dot_bridge import updater

    def offline(tag):
        raise URLError(ConnectionRefusedError())

    (tmp_path / "uv-receipt.toml").touch()
    monkeypatch.setattr(updater, "install_root", lambda: tmp_path)
    monkeypatch.setattr(updater, "release", offline)
    result = updater.update_release(SimpleNamespace(to=pin, dry_run=True))
    expected = "dot_bridge update" + (f" --to {pin}" if pin else "")
    assert result["retry"] == expected + " --dry-run"
    assert "release" in result["error"]


@pytest.mark.parametrize(
    ("number", "hint"), [(errno.EACCES, "write access"), (errno.EROFS, "read-only"), (errno.ENOSPC, "space")]
)
def test_setup_directory_unavailable(tmp_path, monkeypatch, number, hint):
    from dot_bridge import analytics, install_mcp

    def blocked(path):
        raise OSError(number, "unavailable")

    monkeypatch.setattr(analytics, "_ensure_private_dir", blocked)
    with pytest.raises(ValidationError, match=hint):
        install_mcp.config_lock(tmp_path)


@pytest.mark.parametrize("installed", [True, False])
def test_doctor_leads_with_sign_in_step(tmp_path, monkeypatch, capsys, installed):
    from dot_bridge import cli

    report = dict(
        ok=False,
        auth={"ok": False, "error": "Missing sign-in."},
        codex_binary=str(tmp_path / "client") if installed else None,
    )
    monkeypatch.setattr(cli, "_run_doctor", lambda *args: report)
    monkeypatch.setattr(cli, "_emit_quota_report", lambda *args: print("quota"))
    argv = ["--codex-home", str(tmp_path), "doctor"]
    assert cli.main(argv) == 1
    first = capsys.readouterr().err.splitlines()[0]
    assert ("login" if installed else "post-install") in first
    assert str(tmp_path) in first
    assert cli.main([*argv, "--json"]) == 1
    assert capsys.readouterr().out == "quota\n"


def test_install_guide_keeps_cloud_approval_separate():
    from pathlib import Path

    manual = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")
    install = manual.split("## Install\n", 1)[1].split("### Developer checkout", 1)[0]
    assert "Use `--yes` for local changes only" in install


def test_first_page_setup_and_lease_prerequisites():
    from dot_bridge.docs import people_text

    text = people_text({"bridge.tag": "release"})
    assert "uv tool install --python 3.13 ./scripts/dot_bridge" in text
    assert "repeat `dot_bridge post-install`" in text
    assert "compute list --offline" in text
    assert "SSH" in text.split("compute copy", 1)[0]


@pytest.mark.parametrize("action", ["status", "reset", "archive"])
def test_unknown_project_points_to_cli(tmp_path, capsys, action):
    from dot_bridge import cli

    assert cli.main(["--codex-home", str(tmp_path), "project", action, "missing"]) == 1
    assert "dot_bridge project list" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [[], ["modles"]])
def test_first_command_offers_help(argv, capsys):
    from dot_bridge import cli

    with pytest.raises(SystemExit) as exit:
        cli.main(argv)
    assert exit.value.code == 2
    error = capsys.readouterr().err.splitlines()[-1]
    assert "dot_bridge --help" in error
    if argv:
        assert argv[0] in error


@pytest.mark.parametrize("words", [["exec", "proxy"], ["exec-recorder"], ["exec", "wrap"]])
def test_recorder_restores_backup_setting(tmp_path, monkeypatch, words):
    from dot_bridge import cli
    from dot_bridge.install_mcp import keep_backups

    monkeypatch.setattr(cli.ExecWsProxy, "serve_forever", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli, "run_exec_wrapper", lambda *args, **kwargs: 0)
    token = keep_backups.set(17)
    try:
        assert cli.main(["--codex-home", str(tmp_path), *words]) == 0
        assert keep_backups.get() == 17
    finally:
        keep_backups.reset(token)


def test_intro_copy_targets_a_lease_even_before_setup():
    import shlex
    from types import SimpleNamespace

    from dot_bridge.compute_copy import endpoint
    from dot_bridge.docs import people_text
    from dot_bridge.recipes import OWNERS

    first = people_text({"bridge.tag": "release"}).split("`dot_bridge compute copy ", 1)[1].split("`", 1)[0]
    recipe = OWNERS["dot-bridge-compute"]["examples"]["compute copy"]
    empty = SimpleNamespace(records=lambda: {})
    for source in [shlex.split(first)[0], shlex.split(recipe)[2]]:
        assert endpoint(source, empty).kind == "lease"


@pytest.mark.parametrize("words", [["each", "--", "uptime"], ["job", "list"]])
def test_no_selection_is_explicit_only_at_terminal(tmp_path, words, monkeypatch, capsys):
    import json
    import sys

    from dot_bridge import cli

    args = ["--codex-home", str(tmp_path), "compute", *words]
    for terminal, flags in [(False, []), (True, ["--json"]), (True, [])]:
        monkeypatch.setattr(sys.stdout, "isatty", lambda: terminal)
        assert cli.main(flags + args) == 0
        text = capsys.readouterr().out
        if terminal and not flags:
            assert "No leases selected. Nothing ran." in text and "dot_bridge compute top" in text
        else:
            assert json.loads(text)["machines"] == []


@pytest.mark.parametrize(
    "words",
    [
        ["typo_1.dbr:/input", "file"],
        ["Mistake.dbr:/input", "file"],
    ],
)
def test_missing_copy_lease_never_starts_ssh(tmp_path, words, monkeypatch, capsys):
    from dot_bridge import cli, compute_copy

    monkeypatch.setattr(compute_copy, "routes", lambda *_: pytest.fail("started SSH setup"))
    assert cli.main(["--codex-home", str(tmp_path), "compute", "copy", *words]) == 1
    text = capsys.readouterr().err
    assert "No lease" in text and "dot_bridge compute list" in text
    assert len(text.splitlines()) == 1


@pytest.mark.parametrize(
    "words",
    [
        ["none.dbr:/input", "file"],
        ["file", "none.dbr:/out"],
        ["file", "env-" + "a" * 32 + ".dbr:/out"],
    ],
)
def test_missing_copy_lease_after_ssh_lookup(tmp_path, words, monkeypatch, capsys):
    from dot_bridge import cli, compute_copy

    def refused(ends, *args, **kwargs):
        lease = next(e for e in ends if e.kind == "lease")
        raise compute_copy.TransferError(compute_copy.no_start(lease), [255])

    monkeypatch.setattr(compute_copy, "transfer", refused)
    assert cli.main(["--codex-home", str(tmp_path), "compute", "copy", *words]) == 1
    text = capsys.readouterr().err
    assert "No lease" in text and "dot_bridge compute list" in text
    assert len(text.splitlines()) == 1


def test_missing_status_at_terminal(tmp_path, monkeypatch, capsys):
    import json
    import sys

    from dot_bridge import cli

    args = ["--codex-home", str(tmp_path), "compute", "status", "missing"]
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert cli.main(args) == 1
    text = capsys.readouterr().out
    assert text.startswith("No lease") and "missing" in text and "compute list" in text
    assert cli.main([*args, "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == "no_active_record"


@pytest.mark.parametrize("installed", [True, False])
@pytest.mark.parametrize(
    "words",
    [
        ["models", "--workers"],
        ["dot", "read"],
        ["local-work", "register"],
        ["contract"],
        ["quota"],
        ["dot", "watch"],
        ["models", "defaults", "--model", "example", "--dry-run"],
    ],
)
def test_one_profile_step(tmp_path, capfd, monkeypatch, words, installed):
    if os.name == "nt" and words[0] == "local-work":
        pytest.skip("Local work is served from Linux only, and says that first.")
    from dot_bridge import cli, headless, runtime_env
    from dot_bridge.post_install import _login_command, _shell_path

    # Local work says first what its sandbox lacks. Some computers have no bubblewrap, or no user namespaces for it.
    monkeypatch.setattr(headless, "_sandbox", lambda: "bwrap")
    home = tmp_path / "new profile"
    home.mkdir()
    client = tmp_path / "a client"
    monkeypatch.setattr(runtime_env, "find_codex_binary", lambda: str(client) if installed else None)
    expected = (
        _login_command(home, client) if installed else f"dot_bridge --codex-home {_shell_path(home)} post-install"
    )
    assert cli.main(["--codex-home", str(home), *words]) == 1
    out, err = capfd.readouterr()
    assert expected in out + err
    assert "codex login` for this profile" not in out + err


@pytest.mark.parametrize(
    ("words", "code", "field"),
    [
        (["quota", "--all-profiles"], 0, "profiles"),
        (["dot-worker", "list"], 0, "registry"),
        (["compute", "list"], 1, "resources"),
        (["configuration", "list"], 1, "configurations"),
        (["usage", "--no-color"], 0, "warnings"),
    ],
)
def test_partial_results_keep_local_data(tmp_path, monkeypatch, words, code, field, capsys):
    import json

    from dot_bridge import cli, runtime_env

    monkeypatch.setattr(runtime_env, "find_codex_binary", lambda: None)
    home = tmp_path / ".codex"
    home.mkdir(exist_ok=True)
    argv = ["--codex-home", str(home), *words]
    assert cli.main(argv) == code
    out, text = capsys.readouterr()
    assert "Partial result: no sign-in" not in out
    if words[0] in ("configuration", "dot-worker"):
        assert field in json.loads(out)
    assert text.splitlines()[0] == "Partial result: no sign-in for default"
    assert "post-install" in text.splitlines()[1]
    assert cli.main(["--json", *argv]) == code
    assert field in json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("installed", [False, True])
def test_compute_up_sign_in_before_enrollment(tmp_path, monkeypatch, capsys, installed):
    import json

    from dot_bridge import cli, runtime_env
    from dot_bridge.post_install import sign_in_step

    monkeypatch.setattr(runtime_env, "find_codex_binary", lambda: str(tmp_path / "my client") if installed else None)
    step = sign_in_step(tmp_path)
    args = ["--codex-home", str(tmp_path), "compute", "up", "dev"]
    assert cli.main(args) == 1
    text = capsys.readouterr().err
    assert step.command in text.splitlines()[0] and "tailnet" not in text
    assert cli.main([*args, "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["schema"] == "compute/1" and result["reason"] == "auth_error"
    assert result["next_argv"] == step.argv and step.command in result["detail"]


def test_unknown_profile_lists_command(tmp_path, capsys):
    from dot_bridge import cli

    assert cli.main(["--profile", "typo", "dot", "read"]) == 1
    assert "dot_bridge profiles lists them" in capsys.readouterr().err


@pytest.mark.parametrize("source", ["flag", "env", "profile"])
def test_missing_home_has_exact_setup(tmp_path, source, monkeypatch, capsys):
    from dot_bridge import cli
    from dot_bridge.post_install import _shell_path

    home = tmp_path / "missing home"
    opts = []
    if source == "env":
        monkeypatch.setenv("CODEX_HOME", str(home))
    elif source == "profile":
        opts = ["--profile", "default"]
        home = tmp_path / ".codex"
    else:
        opts = ["--codex-home", str(home)]
    assert cli.main([*opts, "dot", "read"]) == 1
    assert f"dot_bridge --codex-home {_shell_path(home)} post-install" in capsys.readouterr().err
    assert not home.exists()


@pytest.mark.parametrize("words", [["gateway", "status"], ["serve", "--token-file", "missing.token"], ["serve"]])
def test_gateway_prerequisite_links(tmp_path, words, capsys, monkeypatch):
    from dot_bridge import cli

    monkeypatch.delenv("DOT_BRIDGE_HTTP_TOKEN", raising=False)
    assert cli.main(["--codex-home", str(tmp_path), *words]) == 1
    assert "Your first gateway" in capsys.readouterr().err


def test_first_gateway_commands_match():
    import shlex

    from dot_bridge.cli import _build_parser
    from dot_bridge.reference import GATEWAY_RUN

    assert "### Your first gateway" in GATEWAY_RUN
    intro = GATEWAY_RUN.split("### Your first gateway")[1].split("\n### ")[0]
    parser = _build_parser()
    start, check = [
        parser.parse_args(shlex.split(line)[1:]) for line in intro.splitlines() if line.startswith("dot_bridge ")
    ]
    assert start.command == "serve" and check.command == "mcp-probe"
    assert start.token_file == [str(check.token_file)]
    assert check.url == f"http://{start.host}:{start.port}/mcp"
    assert "--port" in intro and "--spawn" not in intro


def test_first_task_has_progress_and_cost_table():
    import re
    import shlex

    from dot_bridge.cli import _build_parser
    from dot_bridge.docs import people_text

    first = people_text({"bridge.tag": "release"})
    assert "### How is it going?" in first
    table = first.split("### How is it going?")[1].split("\n\nThe rest")[0]
    for label in [
        "What you started",
        "Look",
        "Message",
        "Stop",
        "Who pays",
        "worker_list",
        "worker_send",
        "worker_close",
        "Dot credits",
        "compute job stop",
        "machine kill",
        "fleet stop",
    ]:
        assert label in table
    parser = _build_parser()
    for command in re.findall(r"`dot_bridge ([^`]+)`", table):
        parser.parse_args(shlex.split(command))


def test_profiles_with_quotes_have_executable_login_argv(tmp_path):
    import os

    from dot_bridge.post_install import sign_in_step

    home = tmp_path / "one's folder"
    client = tmp_path / "client path"
    step = sign_in_step(home, client)
    if os.name == "nt":
        assert step.argv[-1] in step.command and "one''s folder" in step.command
    else:
        assert step.argv == ["env", f"CODEX_HOME={home}", str(client), "login"]
        assert step.sh == step.command


def test_exit_table_covers_cli_and_installer_codes():
    """Check literal status returns, named exit constants and both bootstrap programs."""
    import ast
    import re

    from dot_bridge import docs

    def values(node):
        # POSIX exit statuses use one byte. HTTP response codes are separate.
        if isinstance(node, ast.Constant) and type(node.value) is int and 0 <= node.value <= 255:
            yield node.value
        elif isinstance(node, ast.IfExp):
            yield from values(node.body)
            yield from values(node.orelse)
        elif isinstance(node, ast.Tuple) and node.elts:
            yield from values(node.elts[-1])

    text = docs.exit_codes_text()
    documented = {int(v) for v in re.findall(r"^\| `(\d+)` \|", text, re.M)}
    assert "0 to 255" in text
    codes = set()
    for path in docs.HERE.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Return):
                codes.update(values(node.value))
            elif (
                isinstance(node, ast.Call)
                and node.args
                and ast.unparse(node.func) in ("exit", "sys.exit", "SystemExit")
            ):
                codes.update(values(node.args[0]))
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
                        pairs = zip(target.elts, node.value.elts)
                    else:
                        pairs = [(target, node.value)]
                    for key, value in pairs:
                        if isinstance(key, ast.Name) and re.fullmatch(
                            r"code|exit_code|rc|returncode|exit_status|EXIT(_.*)?|.*_EXIT|STILL_RUNS|LOST|INTERRUPTED|REFUSED|RETRY|UNUSABLE|SSH_FAILED|NEEDS_CONFIRMATION|SIGN_IN_REQUIRED|SIGN_IN_AGAIN|SETUP_FAILED|INCOMPLETE_DETACH",
                            key.id,
                        ):
                            codes.update(values(value))
    for name in ("install.sh", "install.ps1", "dot_bridge", "dot_bridge.ps1", "dot_bridge.cmd"):
        script = (docs.BRIDGE / name).read_text(encoding="utf-8-sig")
        codes.update(map(int, re.findall(r"(?i)\bexit\s+(?:/b\s+)?(\d+)", script)))
        codes.update(map(int, re.findall(r'\bfail "[^"\n]*" (\d+)', script)))
    assert not codes - documented, sorted(codes - documented)


def test_setup_exit_matches_cloud_confirmation_policy(tmp_path, monkeypatch):
    import json
    import subprocess

    from dot_bridge import docs, post_install

    report = {"issues": ["missing sign-in"], "auth": {"error": "missing sign-in"}}
    monkeypatch.setattr(
        post_install.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess([], 1, json.dumps(report))
    )
    status = post_install._check_sign_in({}, tmp_path, tmp_path / "client")
    assert f"| `{status}` | Local setup succeeded." in docs.exit_codes_text()
    manual = (docs.BRIDGE / "README.md").read_text(encoding="utf-8")
    assert "Only an affirmative answer or `--yes` starts the offered build." not in manual


def test_local_link_uses_heading_being_generated():
    from dot_bridge import docs
    from dot_bridge.doc_examples import citations

    path = docs.BRIDGE / "README.md"
    citations(path, "[new section](#freshly-rendered-example)\n### Freshly rendered example\n")
    with pytest.raises(ValueError, match="Missing anchor"):
        citations(path, "[removed section](#install)\n")


def test_explicit_ssh_url_remains_available():
    from types import SimpleNamespace

    from dot_bridge.compute_copy import endpoint

    empty = SimpleNamespace(records=dict)
    assert endpoint("ssh://other.dbr/input", empty).kind == "ssh"
    assert endpoint("other:/input", empty).kind == "ssh"


@pytest.mark.parametrize(("flags", "code"), [(["--json"], 0), (["--raw"], 1)])
def test_usage_returns_next_command_without_exposing_identifiers(tmp_path, monkeypatch, capsys, flags, code):
    import json

    from dot_bridge import cli, runtime_env

    monkeypatch.setattr(runtime_env, "find_codex_binary", lambda: None)
    for label in ("ordinary", "hidden@example.invalid"):
        home = tmp_path / label
        home.mkdir()
        assert cli.main(["--codex-home", str(home), "usage", *flags]) == code
        text = capsys.readouterr().out
        reply = json.loads(text)
        if label == "ordinary":
            assert "post-install" in reply["next_command"]
        else:
            assert label not in text
            assert "doctor" in reply["next_command"]


def test_first_gateway_explains_which_check_works_signed_out():
    from dot_bridge.reference import GATEWAY_RUN

    first = GATEWAY_RUN.split("### Restart", 1)[0]
    assert "signed out" in first
    assert "HTTPS_PROXY" in first and "NO_PROXY" in first
    assert "doctor --network" in first


def test_start_page_covers_missing_installer_and_moving_saved_files():
    from dot_bridge.docs import people_text

    page = people_text({"bridge.tag": "release"})
    assert "uv: command not found" in page
    assert "restore_argv" in page and "new PC" in page


def test_move_uses_the_copy_of_the_restore_script():
    from dot_bridge.docs import people_text

    page = people_text({"bridge.tag": "release"})
    assert "sh ./restore.sh" in page and "restore_argv[2]" in page


def test_setup_reports_interrupted_cli_download_as_an_incomplete_setup(tmp_path, monkeypatch, capsys):
    import json

    plan = post_install._CodexPlan(action="install_private", confirm=False, download={"path": str(tmp_path / "cli")})
    monkeypatch.setattr(post_install, "plan_post_install", lambda *_, **__: {"codex_cli": plan})
    monkeypatch.setattr(post_install, "_check_private_plan", lambda _: None)

    def interrupted(*_, **__):
        raise URLError("connection interrupted")

    monkeypatch.setattr(post_install.urllib.request, "urlopen", interrupted)
    code = post_install.post_install(tmp_path, yes=True, dry_run=False, uninstall=False, as_json=True)
    report = json.loads(capsys.readouterr().out)
    assert report["exit_code"] == code == 15
    assert report["status"] == "codex_download_failed" and "dot_bridge post-install" in report["error"]


def test_unsigned_doctor_keeps_details_in_json(tmp_path, monkeypatch, capsys):
    import json
    from dot_bridge import cli

    import sys

    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    report = dict(
        ok=False,
        auth={"error": "Missing sign-in."},
        codex_binary=str(tmp_path / "client"),
        codex={},
        issues=["Missing sign-in.", "Another check failed."],
    )
    monkeypatch.setattr(cli, "_run_doctor", lambda *_: report)
    args = ["--codex-home", str(tmp_path), "doctor"]
    assert cli.main(args) == 1
    output = capsys.readouterr()
    assert "login" in output.err and "Another check failed." in output.out
    assert "{" not in output.out and "--json" in output.out
    assert cli.main([*args, "--json"]) == 1
    assert json.loads(capsys.readouterr().out) == report


def test_unsigned_worker_list_has_no_empty_table(tmp_path, capsys):
    import json
    from dot_bridge import cli

    args = ["--codex-home", str(tmp_path), "models", "--workers"]
    assert cli.main(args) == 1
    output = capsys.readouterr()
    assert "sign-in" in output.err and not output.out.strip()
    assert cli.main([*args, "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "failed"
