# SPDX-License-Identifier: 0BSD
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from provider_harness import CATALOG
from test_fix22_g4 import BODY, COUNT, MESSAGES, VERSION
from test_limit_wait import clock as clock, h as h, pooled
from test_qa_blind_fixes import write_catalog


@pytest.mark.parametrize("path", [COUNT, MESSAGES])
def test_pool_needs_a_live_offer_from_dispatch_member(h, monkeypatch, tmp_path, path):
    pooled(h, monkeypatch, tmp_path)
    for name in ("a", "b"):
        member = tmp_path / name
        bundle = h.dispatcher._get_clients(SimpleNamespace(codex_home=member))
        bundle.backend.get_wham_models = Mock(return_value={"models": CATALOG[:1]})
        write_catalog(member, CATALOG)
    reply = h.post(path, dict(BODY, model="claude-haiku-4"), VERSION)
    assert reply.status_code >= 400, (reply.headers.get("x-dot-bridge-model-alias"), reply.text)
    assert not h.asb.added
