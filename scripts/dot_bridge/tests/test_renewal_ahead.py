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
from test_renewal_reuse import DAYS, case, closing_job, settle, words  # noqa: F401

from dot_bridge import auth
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
    from dot_bridge import renewal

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


@pytest.mark.parametrize(("left", "official", "starts"), [(200, True, 0), (200, False, 1), (400, True, 1)])
def test_the_last_five_minutes_belong_to_the_official_programs(case, monkeypatch, left, official, starts):  # noqa: F811
    from dot_bridge import renewal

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


@pytest.mark.skipif(os.name != "nt", reason="Only Windows has jobs.")
def test_the_end_of_a_job_does_not_lose_the_new_key(case):  # noqa: F811
    """The job forbids programs to leave it and ends all of them when it closes, as an app does that closes."""
    from dot_bridge import renewal

    if renewal._start_by_windows([sys.executable, "-c", "pass"]) is None:
        pytest.skip("This computer does not let a service of Windows start a process.")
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
    from dot_bridge import renewal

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
    from dot_bridge import compute_platform, renewal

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


def test_the_command_takes_the_key_of_another_program_and_asks_nothing(renew, case, monkeypatch):  # noqa: F811
    """The other one was started before and still runs. Its key comes while the command waits for it."""
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(2)"])
    AuthManager(case.home)._note_renewal(other.pid)
    timer = threading.Timer(1.0, lambda: new_key(case))
    timer.start()
    code, said = renew(lambda: pytest.fail("asked"))
    timer.join()
    other.wait(10)
    assert code == 0 and "renewed by another program" in said and case.asked == []
