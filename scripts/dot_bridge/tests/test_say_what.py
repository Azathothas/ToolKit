# SPDX-License-Identifier: 0BSD
"""What a user reads when a step takes too long: its name, never the command line of this program."""

import ast
import json
import subprocess
from pathlib import Path

import pytest
from test_compute_draft import HANDLE, lease  # noqa: F401
from test_compute_save_pc import pc  # noqa: F401

import dot_bridge
from dot_bridge import cli, compute_errors, compute_fleet_end, compute_save, compute_unsaved
from dot_bridge.compute_calls import scrub

ARGV = [
    "C:/tool/.venv/Scripts/python.exe",
    "-IB",
    "-c",
    "import json\nprint('x')",
    "/tmp/dot-bridge-save-1",
]
INNER = ("python", "-IB", "import json", "Command '", "Command [", "Traceback", "TimeoutExpired", "CalledProcess")


def late(*args, **kw):
    raise subprocess.TimeoutExpired(ARGV, 300)


def broken(*args, **kw):
    raise subprocess.CalledProcessError(1, ARGV, stderr=b"fatal: no space left")


def plain(text):
    assert not [word for word in INNER if word in text], text
    return text


STEPS = {
    "check_machine": "The check of the machine",
    "run_in_target": "Looking for files and collecting them on the machine",
    "download": "The transfer to this PC",
    "verify_repos": "The check of the saved files on this PC",
    "recheck": "The last look at the files on the machine",
    "prepare_restore": "Writing the save on this PC",
}


@pytest.mark.parametrize("retiring", [False, True])
@pytest.mark.parametrize("place", STEPS)
def test_a_step_of_a_save_that_does_not_end(pc, monkeypatch, capsys, place, retiring):  # noqa: F811
    monkeypatch.setattr(compute_save, place, late)
    report, code = compute_save.save(pc.manager, "work", pc.dest, for_retirement=retiring)
    said = plain(json.dumps(report)) and plain(capsys.readouterr().err) and report["detail"]
    assert code == 1 and report["state"] == "failed" and report["step"] == STEPS[place]
    assert said.startswith(STEPS[place] + " took too long and was ended after ") and "work keeps running." in said
    assert report["waited_s"] >= 1 and f"{report['waited_s']} second" in said
    assert report["next_argv"][-3:] == (
        ["work", "--save", str(pc.dest)] if retiring else ["save", "work", str(pc.dest)]
    )
    assert report["recovery"].startswith("Run ") and report["recovery"].endswith(" again.")
    have, whole = report["saved"]["bytes"], report["saved"]["of"]
    if place in ("check_machine", "run_in_target"):
        assert "Nothing of this save is on this PC yet" in said and have == 0 and whole is None
    elif place == "download":
        assert have == 0 and whole > 0 and "Nothing of the " in said
    else:
        assert have == whole > 0 and "are not sent again" in said
    assert not (pc.dest / "manifest.json").exists()


def test_a_transfer_that_ends_in_the_middle_says_how_far_it_came(pc, monkeypatch):  # noqa: F811
    assert compute_save.save(pc.manager, "work", pc.dest)[1] in (0, 2)
    published = (pc.dest / "manifest.json").read_bytes()
    largest = max((pc.dest / "objects").iterdir(), key=lambda path: path.stat().st_size)
    gone = largest.stat().st_size
    largest.unlink()
    monkeypatch.setattr(compute_save, "_download", late)
    report, code = compute_save.save(pc.manager, "work", pc.dest)
    assert code == 1 and report["saved"]["of"] - report["saved"]["bytes"] == gone
    assert f"The earlier save in {pc.dest} is as it was." in report["detail"]
    assert (pc.dest / "manifest.json").read_bytes() == published


def test_a_command_that_fails_is_named_by_its_step(pc, monkeypatch):  # noqa: F811
    monkeypatch.setattr(compute_save, "check_machine", broken)
    report, code = compute_save.save(pc.manager, "work", pc.dest)
    said = plain(json.dumps(report)) and report["detail"]
    assert (
        code == 1 and "The check of the machine failed" in said and "exit status 1" in said and "no space left" in said
    )


def test_the_time_of_our_own_limits_is_told_the_same_way(pc, monkeypatch):  # noqa: F811
    for error in (
        ValueError("Save time limit reached. Repeat it."),
        TimeoutError("Save stopped making progress. Repeat it."),
    ):
        monkeypatch.setattr(compute_save, "download", lambda *a, error=error: (_ for _ in ()).throw(error))
        report, code = compute_save.save(pc.manager, "work", pc.dest)
        assert code == 1 and report["reason"] == "save_step_timeout" and report["detail"].count("Repeat") == 0
        assert ("stopped making progress" if isinstance(error, TimeoutError) else "took too long") in report["detail"]


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize("fault", [late, broken])
def test_the_last_handler_of_the_command_line_shows_no_command(lease, monkeypatch, capsys, as_json, fault):  # noqa: F811
    monkeypatch.setattr(compute_fleet_end, "command", fault)
    argv = ["--codex-home", str(lease.m.home), *(["--json"] if as_json else []), "compute", "unsaved", HANDLE]
    code = cli.main(argv)
    out, err = capsys.readouterr()
    said = plain(out + err)
    assert code and ("within 300 seconds" in said if fault is late else "exit status 1" in said)
    assert "dot_bridge compute " in said and "repeat the command" in said and "unexpected error" not in said
    if as_json:
        assert json.loads(out)["error"]


@pytest.mark.parametrize("guest", [False, True])
def test_a_look_that_gets_no_answer_in_time(lease, monkeypatch, guest):  # noqa: F811
    from dot_bridge import compute_guest

    row = lease.m.record(HANDLE)
    row["compute"].pop("guest_options", None)
    if guest:
        row["compute"]["guest_options"] = {}
    monkeypatch.setattr(compute_guest, "direct", late)
    monkeypatch.setattr(lease.m.service, "execute", late)
    monkeypatch.setattr(compute_unsaved, "RETRY_S", 0.01)
    with pytest.raises(compute_unsaved.Undecided) as fault:
        compute_unsaved.look(lease.m, row, [], limit=0.1)
    assert "too slow" in plain(str(fault.value)) and fault.value.cause == "no_answer"


def test_what_else_a_machine_holds_is_told_without_a_word_of_python(lease, monkeypatch):  # noqa: F811
    monkeypatch.setattr(compute_fleet_end.fleet_look, "on_machine", late)
    assert compute_fleet_end.holdings(lease.m, lease.m.record(HANDLE)) == (None, "that took too long")


@pytest.mark.parametrize("say", ["said", "told", "scrub", "stderr_detail"])
@pytest.mark.parametrize(
    ("fault", "words"),
    [
        (subprocess.TimeoutExpired(ARGV, 30), "within 30 seconds"),
        (subprocess.TimeoutExpired("python -c 'a b'", 1.5), "within 2 seconds"),
        (subprocess.CalledProcessError(7, ARGV), "status 7"),
        (subprocess.CalledProcessError(-9, ARGV), ""),
        (ValueError(f"The look failed: {subprocess.TimeoutExpired(ARGV, 30)}"), "within 30 seconds"),
    ],
)
def test_no_function_that_makes_a_text_shows_a_command_line(say, fault, words):
    if say == "stderr_detail":
        text = compute_errors.stderr_detail(str(fault))
    else:
        text = scrub(fault) if say == "scrub" else getattr(compute_errors, say)(fault)
    assert words in plain(text)


SAFE = {"said", "told", "scrub", "stderr_detail", "cause_text", "failure", "failure_line", "_refused", "input_failure"}
WIDE = ("Exception", "BaseException", "TimeoutExpired", "CalledProcessError", "SubprocessError")


def test_no_handler_of_the_compute_commands_prints_such_a_fault_raw():
    """A look over the source: str(exc) or {exc} below a handler that also gets the fault of a command."""
    found = []
    folder = Path(dot_bridge.__file__).parent
    names = ("compute*.py", "save_*.py", "machine_work*.py")
    for path in sorted(path for name in names for path in folder.glob(name)):
        for handler in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(handler, ast.ExceptHandler) or not handler.name:
                continue
            if not any(word in ast.unparse(handler.type) for word in WIDE):
                continue
            covered = set()
            for node in ast.walk(handler):
                if isinstance(node, ast.Call) and ast.unparse(node.func).split(".")[-1] in SAFE:
                    covered |= set(ast.walk(node))
            for node in ast.walk(handler):
                raw = isinstance(node, ast.FormattedValue) and getattr(node.value, "id", None) == handler.name
                raw |= isinstance(node, ast.Call) and ast.unparse(node) == f"str({handler.name})"
                if raw and node not in covered:
                    found.append(f"{path.name}:{node.lineno}")
    assert not found


def test_the_sweep_sees_a_raw_text(tmp_path, monkeypatch):
    """The look above must find what it is made for."""
    (tmp_path / "compute_x.py").write_text("try:\n    pass\nexcept Exception as exc:\n    print(f'{exc}', str(exc))\n")
    monkeypatch.setattr(dot_bridge, "__file__", str(tmp_path / "__init__.py"))
    with pytest.raises(AssertionError, match="compute_x.py:4"):
        test_no_handler_of_the_compute_commands_prints_such_a_fault_raw()


def test_transfer_transport_timeout_has_a_save_receipt(pc, monkeypatch):  # noqa: F811
    import httpx

    def expired(*args, **kwargs):
        raise httpx.ReadTimeout("read deadline")

    monkeypatch.setattr(compute_save, "download", expired)
    code, receipt = pc.command("down")
    assert code == 1 and receipt["reason"] == "save_step_timeout"
    assert receipt["step"] == compute_save.TRANSFER
    assert receipt["saved"]["bytes"] == 0
    assert receipt["next_argv"][-3:] == ["work", "--save", str(pc.dest)]


@pytest.mark.parametrize("prefix,separator", [("/home/", "/"), ("/Users/", "/"), ("C:\\Users\\", "\\")])
def test_child_failure_does_not_publish_a_home_directory(prefix, separator):
    location = prefix + "private directory" + separator + "cache"
    fault = subprocess.CalledProcessError(1, ARGV, stderr="could not read " + location)
    result = compute_errors.said(fault)
    assert "could not read" in result and "status 1" in result
    assert "private directory" not in result
    # The reason stays, also where no file follows the folder. An address on the web is no folder.
    for path in (prefix + "somebody", (prefix + "somebody").replace("\\", "\\\\")):
        fault = subprocess.CalledProcessError(
            1, ARGV, stderr=f"cannot open '{path}': No such file, see https://x/users/y"
        )
        assert compute_errors.said(fault).endswith("cannot open '<home>': No such file, see https://x/users/y.")
    # Our own words go through the same function, and a command to repeat names the profile.
    assert (
        compute_errors.stderr_detail(f"Run dot_bridge --codex-home {prefix}me list")
        == f"Run dot_bridge --codex-home {prefix}me list"
    )


@pytest.mark.parametrize(
    "nested,kept",
    [
        (str(subprocess.CalledProcessError(7, "internal-tool --private")), "status 7"),
        ("Command ['internal-tool', '--private'] returned non-zero exit status 7.", "status 7"),
        (str(subprocess.CalledProcessError(-9, "internal-tool --private")), "ended by the system"),
        ("first line\nCommand 'internal-tool\n--private' returned non-zero exit status 7.", "status 7"),
    ],
)
def test_child_stderr_hides_nested_command(nested, kept):
    fault = subprocess.CalledProcessError(1, ["outer-tool"], stderr=nested)
    for message in (compute_errors.said(fault), compute_errors.stderr_detail(nested), compute_errors.said(nested)):
        assert kept in message and "internal-tool" not in message and "private" not in message


def test_a_long_log_with_commands_costs_one_pass():
    import time

    for text in (
        "Command 'a' failed\n" * 40_000,
        "x' returned non-zero exit status 1\n" * 30_000,
        "Command '" * 80_000,
    ):
        began = time.thread_time()
        assert compute_errors._without_commands(text, compute_errors._ended) == text
        assert time.thread_time() - began < 1


def test_save_lock_timeout_keeps_profile_and_flags(pc, monkeypatch):  # noqa: F811
    from filelock import FileLock

    pc.dest.mkdir(parents=True)
    with FileLock(pc.dest / ".save.lock"):
        code, report = pc.command("down", "--include-credentials")
    assert code == 1 and report["reason"] == "save_step_timeout"
    assert report["step"] == compute_save.WAIT and report["saved"] == {"bytes": 0, "of": None}
    assert report["next_argv"][-4:] == ["work", "--save", str(pc.dest), "--include-credentials"]


@pytest.mark.parametrize("diagnostic", ["transfer", "admission"])
def test_transport_diagnostic_masks_the_remote_home(monkeypatch, diagnostic):
    from dot_bridge import compute_admission, compute_calls, compute_session

    location = "/home/" + "private directory/cache"
    detail = ("cannot read " + location).encode()
    if diagnostic == "transfer":
        message = compute_calls.transport_detail(detail)
    else:
        reply = subprocess.CompletedProcess([], 1, b"", detail)
        monkeypatch.setattr(compute_session, "ssh", lambda *args, **kwargs: reply)
        with pytest.raises(compute_admission.BridgeError) as caught:
            compute_admission.remote(None, None, {}, None, ["true"])
        message = str(caught.value)
    assert "cannot read <home>/cache" in message
    assert "private directory" not in message
