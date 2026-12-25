"""What a client that keeps its connection can rely on: `compute proxy NAME`, its exit codes and its streams."""

from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from portal_peer import Peer
from test_compute_draft import HANDLE, lease  # noqa: F401

from dot_bridge import cli
from dot_bridge import compute_session as session
from dot_bridge.errors import AuthError, BridgeError, ValidationError

ORIGIN = "https://lease.chatgpt.site"


@pytest.fixture
def peer():
    opened = []

    def make(*args, **kwargs):
        opened.append(Peer(*args, **kwargs))
        return opened[-1]

    yield make
    for one in opened:
        one.close()


def refusal(status):
    error = ValidationError(f"Refused (HTTP {status}).")
    error.status_code = status
    error.response = SimpleNamespace(status_code=status)
    return error


CONTRACT = [
    # What went wrong, the exit code, the word on the last line of stderr.
    (refusal(429), 75, "portal_busy"),
    (refusal(502), 75, "machine_offline"),
    (httpx.ConnectError("x"), 75, "service_unreachable"),
    (BridgeError("Restarted.", code="lease_restarted"), 75, "lease_restarted"),
    (BridgeError("Busy.", code="lease_busy"), 75, "lease_busy"),
    (refusal(403), 77, "portal_refused"),
    (refusal(404), 77, "portal_missing"),
    (session.Replaced("Replaced.", code="environment_replaced"), 77, "environment_replaced"),
    (BridgeError("Lease admission incomplete.", code="environment_unverified"), 77, "environment_unverified"),
    (AuthError("Sign in again.", code="reauth_required"), 77, "reauth_required"),
    (BridgeError("Unknown guest name.", code="no_active_record"), 78, "no_active_record"),
    (PermissionError(13, "denied"), 78, "local_io"),
]


@pytest.mark.parametrize("error, code, word", CONTRACT, ids=[f"{c}-{w}" for _, c, w in CONTRACT])
def test_the_exit_code_says_whether_another_try_can_help(lease, monkeypatch, capfd, error, code, word):  # noqa: F811
    home = str(lease.m.home)
    argv = ["--codex-home", home, "compute", "proxy", "dev"]
    monkeypatch.setattr(session, "proxy", Mock(side_effect=error))
    assert cli.main(argv) == code
    out, err = capfd.readouterr()
    last = err.splitlines()[-1]
    assert out == "" and last.startswith(f"dot_bridge compute proxy: {word}: ")
    assert ("Try again." in last) == (code == 75)
