# SPDX-License-Identifier: 0BSD
"""Offline first-run failures."""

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
