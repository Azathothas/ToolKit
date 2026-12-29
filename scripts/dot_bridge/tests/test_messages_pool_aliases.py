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


def test_count_names_only_eligible_substitute(h, monkeypatch, tmp_path):
    from dot_bridge import dot_limits, model_health
    from dot_bridge.profiles import ModelRoute

    _, served = pooled(h, monkeypatch, tmp_path)
    original, other = CATALOG[1]["slug"], CATALOG[0]["slug"]
    h.server.state.dot_pool.config.model_routes[original] = ModelRoute("b", other, "low")
    for name in ("a", "b"):
        member = tmp_path / name
        model_health.observe(member, dot_limits.scope(member), original, accepted=False)

    body = dict(BODY, model="claude-haiku-4")
    count = h.post(COUNT, body, VERSION)
    assert count.status_code == 200 and not served
    assert count.headers["x-dot-bridge-model-alias"] == f"claude-haiku-4->{original}"
    reply = h.post(MESSAGES, body, VERSION)
    assert reply.status_code == 200
    assert count.headers.get("x-dot-bridge-effective-model") == reply.json()["model"] == other


@pytest.mark.parametrize("path", [COUNT, MESSAGES])
def test_family_uses_member_catalog_without_gateway_offer(h, monkeypatch, tmp_path, path):
    _, served = pooled(h, monkeypatch, tmp_path)
    for member in h.server.state.dot_pool.config.members:
        clients = h.dispatcher._get_clients(member.profile)
        clients.backend.get_wham_models = Mock(return_value={"models": CATALOG})
    h.bundle.backend.get_wham_models.return_value = {"models": []}
    reply = h.post(path, dict(BODY, model="claude-haiku-4"), VERSION)
    assert reply.status_code == 200, reply.text
    assert reply.headers["x-dot-bridge-model-alias"].endswith("->" + CATALOG[1]["slug"])
    assert bool(served) == (path == MESSAGES)
