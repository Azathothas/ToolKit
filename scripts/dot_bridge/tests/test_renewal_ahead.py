# SPDX-License-Identifier: 0BSD
"""When the bridge renews a sign-in: early and beside the caller, after the official programs, and on purpose.

The stand-ins are those of test_renewal_reuse. A renewal in a process of its own finds the program through `codex_bin`,
because nothing of this process is replaced there."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time

import pytest
from conftest import make_test_jwt, write_auth_json
from test_renewal_reuse import DAYS, SRC, case, closing_job, settle, words  # noqa: F401

from dot_bridge import auth, renewal
from dot_bridge.auth import AuthManager, load_auth_file
from dot_bridge.errors import AuthError, BridgeError
from dot_bridge.runtime_env import CodexCandidate


@pytest.mark.parametrize(("left", "refused"), [(-10, False), (5 * DAYS, True)])
@pytest.mark.parametrize("later", [0.0, 0.7, 1.5])
def test_the_app_goes_first_when_both_notice_it_through_the_same_message(left, refused, later, case):  # noqa: F811
    """Without the head start the used key went out twice for each of these times after our own start."""
    case.key(left).tokens.delay = 0.5
    at = time.time() + 3
    ours, app = case.caller(at=at, wait=20, refused=refused, official=True), case.app(at + later)
    assert words(ours, app) == [["ok rt_1"], []]
    case.used_once(1)


def test_a_401_for_another_reason_renews_the_key_once(case):  # noqa: F811
    said = words(case.key(5 * DAYS).caller(refused=True, times=5))
    assert said == [["ok rt_1", *["auth_error"] * 4]]
    # The next process sees the age of the key on the disk.
    assert words(case.caller(refused=True)) == [["auth_error"]]
    case.used_once(1)


# --- the last day of a key ----------------------------------------------------------------------------------------


def test_a_key_with_more_than_a_day_is_not_touched(case):  # noqa: F811
    assert words(case.key(DAYS + 600).caller(own_process=True, bin=str(case.bin), times=3)) == [["ok rt_0"] * 3]
    time.sleep(2)
    assert case.tokens.n == 0 and not (case.home / ".dot_bridge").exists()


def test_on_the_last_day_the_key_is_renewed_beside_a_command_that_does_not_wait(case):  # noqa: F811
    case.key(DAYS // 2).tokens.delay = 3.0
    child = case.caller(own_process=True, bin=str(case.bin), report_time=True)
    said = words(child)[0]
    assert said[0] == "ok rt_0" and float(said[1]) < 0.5 and child.returncode == 0
    assert case.stored() == "rt_0"  # Nobody waited for the new one.
    settle(case, 1)
    case.used_once(1)
    assert words(case.caller(own_process=True, bin=str(case.bin))) == [["ok rt_1"]]
    assert json.loads((case.home / ".dot_bridge" / auth.REFRESH_REPORT_NAME).read_text())["status"] == "ok"


def test_twenty_processes_on_the_last_day_renew_once(case):  # noqa: F811
    case.key(DAYS // 2).tokens.delay = 1.0
    said = words(*[case.caller(own_process=True, bin=str(case.bin), times=2) for _ in range(20)])
    assert {word for lines in said for word in lines} <= {"ok rt_0", "ok rt_1"}
    settle(case, 1)
    case.used_once(1)


def test_an_early_try_without_a_new_key_is_repeated_after_an_hour(case, monkeypatch):  # noqa: F811
    case.key(DAYS // 2)
    starts, clock = [], [1000.0]
    monkeypatch.setattr(renewal, "start", lambda home, key, reason, **kw: starts.append(reason) or 1)
    monkeypatch.setattr(auth, "_EARLY_NEXT", {})

    def look():
        manager = AuthManager(case.home, monotonic=lambda: clock[0])
        assert manager.read().refresh_token == "rt_0"
        for thread in threading.enumerate():
            if thread.name == "bridge-early":
                thread.join(5)

    look()
    clock[0] += auth.EARLY_LOOK_SECONDS + 1
    look()
    assert starts == ["early"]
    path = case.home / ".dot_bridge" / auth.OPEN_RENEWAL_NAME
    path.write_text(json.dumps({"early": time.time() - auth.EARLY_AGAIN_SECONDS - 1}))
    clock[0] += auth.EARLY_LOOK_SECONDS + 1
    look()
    assert starts == ["early"] * 2


# --- an early renewal that is cut off --------------------------------------------------------------------------------


def later(case):  # noqa: F811
    """More than an hour after the last early try."""
    path = case.home / ".dot_bridge" / auth.OPEN_RENEWAL_NAME
    record = json.loads(path.read_text())
    record["early"] -= auth.EARLY_AGAIN_SECONDS + 1
    path.write_text(json.dumps(record))


@pytest.mark.parametrize("report", [True, False])
def test_a_key_whose_last_try_got_no_answer_is_not_tried_early_again(case, capsys, report):  # noqa: F811
    """The end of a container in the middle of the request. Before the repair the used key went out an hour later, and
    the service ended a sign-in whose access key was still good for half a day."""
    from dot_bridge import cli

    case.key(DAYS // 2).tokens.delay = 4.0
    early = {"own_process": True, "bin": str(case.bin)}
    assert words(case.caller(**early)) == [["ok rt_0"]]
    end = time.monotonic() + 30
    while not case.tokens.n and time.monotonic() < end:
        time.sleep(0.05)
    program = AuthManager(case.home)._open_renewal()
    assert auth._born(program["pid"]) == program["born"]
    auth.terminate_process_tree(program["pid"], started=program["born"])
    last = case.home / ".dot_bridge" / auth.REFRESH_REPORT_NAME
    while not last.exists() and time.monotonic() < end:
        time.sleep(0.05)
    if not report:
        last.unlink()  # The whole container ended, also the process that writes the report.
    case.tokens.delay = 0.0
    for _ in range(2):
        later(case)
        assert words(case.caller(**early)) == [["ok rt_0"]]
        time.sleep(2)
    assert case.tokens.n == 1 and case.tokens.reused is None
    # Nor does the command that renews on purpose.
    assert cli.main(["--codex-home", str(case.home), "renew-sign-in"]) == 1
    assert "got no answer" in capsys.readouterr().out
    assert case.tokens.n == 1 and case.tokens.reused is None and case.stored() == "rt_0"


NO_NEW_KEY = {"strategy": "app_server", "outcome": "not_rotated"}


@pytest.mark.parametrize(
    ("after", "attempts", "lost"),
    [
        (2, [NO_NEW_KEY], False),
        (2, [{"strategy": "app_server", "outcome": "refresh_spawn_failed"}], False),
        (2, [NO_NEW_KEY, {"strategy": "app_server", "outcome": "refresh_app_server_exited"}], True),
        (2, [{"strategy": "app_server", "outcome": "refresh_timeout", "unanswered": "ab"}], True),
        (46, [NO_NEW_KEY], True),  # The official program gave up after 45 s.
        (-3600, [NO_NEW_KEY], True),  # The report of an older try.
        (2, [], True),
        (2, "damaged", True),
        (None, None, True),
    ],
)
def test_only_an_answer_allows_another_early_try(case, monkeypatch, after, attempts, lost):  # noqa: F811
    starts = []
    monkeypatch.setattr(renewal, "start", lambda *a, **kw: starts.append(1))
    creds, now = load_auth_file(case.key(DAYS // 2).home), time.time()
    manager = AuthManager(case.home)
    manager._note_renewal(key=auth.key_mark(creds))
    assert manager.unanswered(creds)  # It is under way.
    if after is not None:
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + after))
        manager._save_report({"status": "failed", "attempts": attempts, "at": at})
    assert manager.unanswered(creds) is lost
    manager._start_early(creds, DAYS // 2)
    assert len(starts) == (0 if lost else 1)
    # Another program writes auth.json with the same key. That is no answer.
    if lost:
        os.utime(case.home / "auth.json", (now + 60, now + 60))
        assert manager.unanswered(creds)
    # The next key is another one.
    new_key(case, days=1)
    assert not manager.unanswered(load_auth_file(case.home))


@pytest.mark.parametrize("text", ["", "[1]", '{"pid": 1'])
def test_a_record_that_nobody_can_read_stops_an_early_try(case, text):  # noqa: F811
    creds = load_auth_file(case.key(DAYS // 2).home)
    (case.home / ".dot_bridge").mkdir()
    (case.home / ".dot_bridge" / auth.OPEN_RENEWAL_NAME).write_text(text)
    assert not AuthManager(case.home)._claim_early(creds)


def test_a_gateway_without_use_does_not_send_a_key_again_either(case, monkeypatch):  # noqa: F811
    from dot_bridge import idle_refresh

    monkeypatch.setattr(idle_refresh, "load_auth_file", load_auth_file)

    creds = load_auth_file(case.key(DAYS // 2).home)
    manager = AuthManager(case.home)
    manager._note_renewal(key=auth.key_mark(creds))
    monkeypatch.setattr(manager, "_refresh_idle", lambda *a: pytest.fail("asked"))
    task = idle_refresh.IdleRefresh(manager, 1)
    with manager._watch_idle(task._stop) as watch:
        watch.last_use -= 2 * DAYS
        assert task._check(watch) == DAYS


def test_a_command_in_a_container_starts_no_early_renewal(case):  # noqa: F811
    case.key(DAYS // 2)
    assert words(case.caller(own_process=True, bin=str(case.bin), container=True)) == [["ok rt_0"]]
    time.sleep(2)
    assert case.tokens.n == 0 and not (case.home / ".dot_bridge" / auth.OPEN_RENEWAL_NAME).exists()


@pytest.mark.skipif(os.name == "nt", reason="A Windows container has jobs.")
def test_the_end_of_a_server_in_a_container_waits_for_its_early_renewal(case):  # noqa: F811
    case.key(DAYS // 2).tokens.delay = 3.0
    child = case.caller(own_process=True, bin=str(case.bin), container=True, server_seconds=0)
    assert child.stdout.readline().strip() == "ok rt_0" and case.stored() == "rt_0"
    child.wait(30)
    case.used_once(1)


@pytest.mark.parametrize(
    ("first", "group", "mark", "ends"),
    [
        ("systemd", "0::/user.slice/user-1000.slice/session-3.scope", False, False),
        ("systemd", "0::/user.slice/user-1000.slice/user@1000.service/app.slice/terminal.scope", False, False),
        ("systemd", "3:cpu:/user.slice\n0::/user.slice/session-3.scope", False, False),
        ("init(Ubuntu)", "0::/", False, False),
        ("systemd", "0::/system.slice/backup.service", False, True),
        ("systemd", "0::/system.slice/backup.service/worker", False, True),
        ("systemd", "0::/user.slice/user-1000.slice/user@1000.service/app.slice/job.service", False, True),
        ("docker-init", "0::/", False, True),
        ("python3", "0::/", False, True),
        ("systemd", "0::/", True, True),  # A container that shows the processes of its host.
        (None, "0::/", False, True),  # /proc of others is hidden.
    ],
)
def test_where_the_end_of_a_command_ends_everything(tmp_path, monkeypatch, first, group, mark, ends):
    monkeypatch.undo()  # The guard of conftest replaces the function.
    monkeypatch.setattr(renewal, "_PROC", tmp_path)
    monkeypatch.setattr(renewal, "_CONTAINER_MARKS", (tmp_path / "mark",))
    monkeypatch.setattr(renewal.sys, "platform", "linux")
    for name in ("1", "self"):
        (tmp_path / name).mkdir()
    if first:
        (tmp_path / "1/comm").write_text(first + "\n")
    (tmp_path / "self/cgroup").write_text(group + "\n")
    if mark:
        (tmp_path / "mark").touch()
    assert renewal.ends_with_us() is ends


# --- a start that Windows refuses --------------------------------------------------------------------------------


@pytest.fixture
def windows(tmp_path, monkeypatch):
    """The call of Windows with a stand-in for PowerShell. `says` is its output."""
    calls = []

    class Windows:
        says = b""

        def run(self, call, **kw):
            calls.append("run")
            return subprocess.CompletedProcess(call, 0, stdout=self.says)

        def popen(self, call, **kw):
            calls.append("popen")

    this = Windows()
    this.calls = calls
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr(renewal.subprocess, "run", this.run)
    monkeypatch.setattr(renewal.subprocess, "Popen", this.popen)
    return this


def aged_note(seconds):
    then = time.time() - seconds
    os.utime(renewal._open_start(), (then, then))


@pytest.mark.parametrize("wait", [True, False])
def test_a_refused_start_is_not_tried_again_for_a_day(windows, wait):
    first = renewal._start_by_windows(["x"], wait=wait)
    assert first == (None if wait else 0) and len(windows.calls) == 1
    aged_note(renewal.START_SECONDS + 1)
    windows.says = b"4711"
    # Each profile of this user sees it, and a caller that is in a hurry goes on without Windows at once.
    assert renewal._start_by_windows(["x"]) is None and renewal._start_by_windows(["y"], wait=False) is None
    assert len(windows.calls) == 1
    aged_note(renewal.REFUSED_SECONDS + 1)
    assert renewal._start_by_windows(["x"]) == 4711 and not renewal._open_start().exists()


@pytest.mark.skipif(os.name != "nt", reason="Other systems remove an open file.")
def test_a_scanner_on_the_new_note_forbids_no_start(windows):
    """It has the file open for a moment. The note stayed, and nothing on this PC was started by Windows for a day."""
    assert renewal._start_by_windows(["x"], wait=False) == 0
    scanner = renewal._open_start().open("rb")
    threading.Timer(0.4, scanner.close).start()
    renewal.runs_by_windows()
    assert not renewal._open_start().exists()


def test_the_new_process_itself_says_that_windows_started_it(windows, case):  # noqa: F811
    case.key(DAYS // 2)
    assert renewal._start_by_windows(["x"], wait=False) == 0 and renewal._open_start().exists()
    assert renewal.main([str(case.home), "another-key", "early"]) == 0 and renewal._open_start().exists()
    assert renewal.main([str(case.home), "another-key", "early", "--by-windows"]) == 0
    assert not renewal._open_start().exists()


@pytest.mark.skipif(os.name != "nt", reason="Only Windows has jobs.")
def test_a_process_in_no_job_needs_no_help_of_windows(monkeypatch):
    """Some companies forbid cmd.exe. That says nothing about a job."""
    monkeypatch.undo()
    monkeypatch.setattr(renewal, "_in_job", lambda process: False)
    monkeypatch.setattr(renewal.subprocess, "Popen", lambda *a, **kw: pytest.fail("started"))
    assert renewal.held_by_job.__wrapped__() is False


# --- the last five minutes -----------------------------------------------------------------------------------------


@pytest.mark.parametrize(("left", "official", "starts"), [(200, True, 0), (200, False, 1), (400, True, 1)])
def test_the_last_five_minutes_belong_to_the_official_programs(case, monkeypatch, left, official, starts):  # noqa: F811
    seen = []
    monkeypatch.setattr(renewal, "start", lambda *a, **kw: seen.append(1) or 1)
    monkeypatch.setattr(renewal, "official_program_runs", lambda: official)
    AuthManager(case.key(left).home)._start_early(load_auth_file(case.home), left)
    assert len(seen) == starts


@pytest.mark.parametrize("answers", [True, False])
def test_a_calm_renewal_asks_one_program_and_never_the_service_itself(case, monkeypatch, answers):  # noqa: F811
    """The key still counts. A second try with a refresh key that is perhaps used up could end the sign-in."""
    asked = []
    monkeypatch.setattr(auth, "codex_candidates", lambda *a: [CodexCandidate(n, n) for n in ("one", "two")])
    monkeypatch.setattr(AuthManager, "_refresh_direct_oauth", lambda *a, **kw: pytest.fail("asked the service"))

    def silent(argv, **kw):
        asked.append(argv[0])
        if answers:
            return {1: {"result": {}}, 2: {"result": {"account": {"type": "x"}}}}
        raise AuthError("No answer.", code="refresh_timeout", details={"unanswered": True})

    monkeypatch.setattr(auth, "run_app_server_rpc", silent)
    manager = AuthManager(case.key(DAYS // 2).home, allow_direct_refresh=True, desktop_wait_seconds=20)
    began = time.monotonic()
    with pytest.raises(AuthError):
        manager.refresh(previous_access_token=load_auth_file(case.home).access_token, refresh_reason="early")
    assert asked == ["one"] and time.monotonic() - began < 5


def windows_starts_programs():
    """Asked without the start of the bridge, so that a fault of that start is a failure and no skip."""
    ask = (
        "$start = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ ShowWindow = [uint16]0 };"
        "$made = Invoke-CimMethod -ClassName Win32_Process -MethodName Create"
        " -Arguments @{ CommandLine = \"$env:SystemRoot\\System32\\cmd.exe /c exit 0\";"
        " ProcessStartupInformation = $start }; exit [int]$made.ReturnValue"
    )
    shell = os.path.join(os.environ["SystemRoot"], "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    argv = [shell, "-NoProfile", "-NonInteractive", "-Command", ask]
    return subprocess.run(argv, creationflags=subprocess.CREATE_NO_WINDOW, timeout=60).returncode == 0


@pytest.mark.skipif(os.name != "nt", reason="Only Windows has jobs.")
def test_the_end_of_a_job_does_not_lose_the_new_key(case, monkeypatch):  # noqa: F811
    """The job forbids programs to leave it and ends all of them when it closes, as an app does that closes."""
    monkeypatch.setenv("LOCALAPPDATA", case.env["LOCALAPPDATA"])
    if not windows_starts_programs():
        pytest.skip("This computer does not let a service of Windows start a process.")
    assert renewal._start_by_windows([sys.executable, "-c", "pass"])
    case.key(-10).tokens.delay = 5.0
    job = closing_job()
    case.way = {"creationflags": 0x4}
    child = case.caller(own_process=True, bin=str(case.bin))
    job.take(child)
    end = time.monotonic() + 40
    while not case.tokens.n and time.monotonic() < end:
        time.sleep(0.05)
    assert case.tokens.n == 1 and case.stored() == "rt_0"
    job.close()
    child.wait(10)
    settle(case, 1)
    case.used_once(1)
    assert "in_job" not in (case.home / ".dot_bridge" / auth.REFRESH_REPORT_NAME).read_text()


def test_a_login_without_a_refresh_key_is_never_renewed_early(case, monkeypatch):  # noqa: F811
    starts = []
    monkeypatch.setattr(renewal, "start", lambda *a, **kw: starts.append(1) or 1)
    path = case.key(DAYS // 2).home / "auth.json"
    for key, wanted in (("", 0), ("rt_0", 1)):
        login = json.loads(path.read_text())
        login["tokens"]["refresh_token"] = key
        path.write_text(json.dumps(login))
        monkeypatch.setattr(auth, "_EARLY_NEXT", {})
        AuthManager(case.home).read()
        for thread in threading.enumerate():
            if thread.name == "bridge-early":
                thread.join(5)
        assert len(starts) == wanted


def test_a_tunnel_in_the_last_five_minutes_gets_the_key_that_still_counts(case, monkeypatch):  # noqa: F811
    """An official program runs, so the bridge renews nothing then. The tunnel has its own login, without a refresh
    key. One that races the portal leaves the login to it, and the portal dials with the same good key."""
    from dot_bridge import compute_platform

    monkeypatch.setattr(renewal, "official_program_runs", lambda: True)
    monkeypatch.setattr(renewal, "start", lambda *a, **kw: pytest.fail("renewed"))
    manager = AuthManager(case.key(200).home)
    login = json.loads((compute_platform.tunnel_home(manager, case.home) / "auth.json").read_text())
    good = load_auth_file(case.home).access_token
    assert login["tokens"]["access_token"] == good and login["tokens"]["refresh_token"] == ""
    with pytest.raises(BridgeError) as due:
        compute_platform.tunnel_home(manager, case.home, renew=False)
    assert due.value.details["reason"] == "login_renewal_due"
    assert manager.read().access_token == good


# --- one renewal on purpose --------------------------------------------------------------------------------------


@pytest.fixture
def renew(case, capsys, monkeypatch):  # noqa: F811
    """The command with two stand-in programs. `answer` is what the first one does."""
    from dot_bridge import cli

    case.key(3 * DAYS)
    case.asked = []
    monkeypatch.setattr(auth, "codex_candidates", lambda *a: [CodexCandidate(n, n) for n in ("one", "two")])

    def call(answer, *more):
        def rpc(argv, **kw):
            case.asked.append(argv[0])
            answer()
            return {1: {"result": {}}, 2: {"result": {"account": {"type": "x"}}}}

        monkeypatch.setattr(auth, "run_app_server_rpc", rpc)
        keys = [load_auth_file(case.home).access_token, "rt_0"]
        code = cli.main(["--codex-home", str(case.home), *more, "renew-sign-in"])
        out = capsys.readouterr()
        keys += [load_auth_file(case.home).access_token, "rt_1"]
        assert not any(key in out.out + out.err for key in keys)
        return code, out.out

    return call


def new_key(case, days=10):  # noqa: F811
    write_auth_json(case.home, access_token=make_test_jwt(exp=int(time.time()) + days * DAYS), refresh_token="rt_1")


def test_the_command_renews_a_good_key_and_shows_both_ends(renew, case):  # noqa: F811
    code, said = renew(lambda: new_key(case), "--json")
    report = json.loads(said)
    assert code == 0 and report["status"] == "renewed" and report["ends_before"] < report["ends_after"]
    assert case.asked == ["one"]


def test_the_command_asks_one_program_and_leaves_a_key_that_nobody_renews(renew, case):  # noqa: F811
    code, said = renew(lambda: None)
    assert code == 1 and "was not renewed. The old access token still ends 20" in said
    assert case.asked == ["one"] and case.stored() == "rt_0"


def test_the_command_says_when_only_a_new_sign_in_helps(renew, case):  # noqa: F811
    def revoked():
        raise AuthError("The refresh token was revoked.", code="reauth_required")

    code, said = renew(revoked)
    assert code == 3 and "revoked" in said


def test_a_key_that_has_run_out_is_not_called_good(renew, case):  # noqa: F811
    case.key(-600)
    code, said = renew(lambda: None)
    assert code == 1 and "The old access token ended 20" in said and "still ends" not in said


@pytest.mark.parametrize(
    ("state", "wanted", "said"),
    [
        ("good", 0, "The sign-in of home was renewed. The old access token would have ended 20"),
        ("has run out", 0, "The sign-in of home was renewed. The old access token ended 20"),
        ("the service is down", 1, "was not renewed. The old access token still ends 20"),
        ("refused by the service", 3, "Sign in again: "),
        ("named as revoked", 3, "was revoked. Sign in again"),
        ("no sign-in", 3, "No ChatGPT login"),
    ],
)
def test_each_exit_code_of_the_command_with_a_real_program(case, state, wanted, said):  # noqa: F811
    manager = AuthManager(case.key(-600 if state == "has run out" else DAYS // 2).home)
    env = {"DOT_BRIDGE_CODEX_BIN": str(case.bin), "PYTHONPATH": str(SRC)}
    if state in ("refused by the service", "named as revoked"):
        case.tokens.reused = ("rt_0", "another program")
    if state == "named as revoked":
        manager.refused("token_revoked", load_auth_file(case.home).access_token)
    case.tokens.down = state == "the service is down"
    if state == "no sign-in":
        (case.home / "auth.json").unlink()
    done = subprocess.run(
        [sys.executable, "-m", "dot_bridge", "--codex-home", str(case.home), "renew-sign-in"],
        env={**case.env, **env},
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert (done.returncode, said in done.stdout) == (wanted, True), done.stdout + done.stderr
    assert ("The old access token ends 20" in done.stdout) is (wanted == 3 and state != "no sign-in")
    assert "None" not in done.stdout and "rt_" not in done.stdout + done.stderr


def test_the_command_names_the_profile_as_the_user_does(renew, case, monkeypatch):  # noqa: F811
    config = case.root / "profiles.json"
    config.write_text(json.dumps({"root": str(case.root), "profiles": {"Work": {}}}))
    monkeypatch.setenv("CG_PROFILES_CONFIG", str(config))
    (case.root / "Work").mkdir()
    case.home = case.home.rename(case.root / "Work" / ".codex")
    code, said = renew(lambda: new_key(case))
    assert code == 0 and said.startswith("The sign-in of Work was renewed. The old access token would have ended ")


def test_the_command_takes_the_key_of_another_program_and_asks_nothing(renew, case, monkeypatch):  # noqa: F811
    """The other one was started before and still runs. Its key comes while the command waits for it."""
    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as other:
        AuthManager(case.home)._note_renewal(other.pid)
        born = auth._born

        def observe(pid):
            started = born(pid)
            if pid == other.pid and not other.stdin.closed:
                # The command has read the old key and found the live renewer.
                assert started is not None
                new_key(case)
                other.stdin.close()
            return started

        monkeypatch.setattr(auth, "_born", observe)
        code, said = renew(lambda: pytest.fail("asked"))
    assert code == 0 and "renewed by another program" in said and case.asked == []
