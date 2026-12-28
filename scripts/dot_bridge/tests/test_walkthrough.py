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
