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


@pytest.mark.parametrize("ineligible", ["refused", "changed_identity"])
def test_unavailable_member_offer_cannot_choose_the_family_target(h, monkeypatch, tmp_path, ineligible):
    from dot_bridge import dot_limits, model_health

    pooled(h, monkeypatch, tmp_path)
    members = h.server.state.dot_pool.config.members
    for member, rows in zip(members, (CATALOG[:1], CATALOG[1:]), strict=True):
        bundle = h.dispatcher._get_clients(member.profile)
        bundle.backend.get_wham_models = Mock(return_value={"models": rows})
    h.bundle.backend.get_wham_models.return_value = {"models": []}
    first = members[0].profile
    if ineligible == "changed_identity":
        h.dispatcher._get_clients(first).backend.auth.read.return_value.account_id = "different-fixture"
    else:
        model_health.observe(first.codex_home, dot_limits.scope(first.codex_home), CATALOG[0]["slug"], accepted=False)
    count = h.post(COUNT, dict(BODY, model="claude-sonnet"), VERSION)
    assert count.status_code == 200
    assert count.headers["x-dot-bridge-effective-model"] == CATALOG[1]["slug"]


@pytest.mark.parametrize("path", [COUNT, MESSAGES])
def test_family_discovery_does_not_probe_a_paused_member(h, monkeypatch, tmp_path, path):
    from dot_bridge.gateway_share import Shares

    pooled(h, monkeypatch, tmp_path)
    first, second = h.server.state.dot_pool.config.members
    paused = h.dispatcher._get_clients(first.profile).backend
    serving = h.dispatcher._get_clients(second.profile).backend
    paused.get_wham_models = Mock(return_value={"models": CATALOG})
    serving.get_wham_models = Mock(return_value={"models": CATALOG})
    h.bundle.backend.get_wham_models.return_value = {"models": []}
    shares = Shares(h.home)
    shares.pause(first.profile.name, None)
    shares.pause(h.dispatcher.profile_ctx.name, None)
    response = h.post(path, dict(BODY, model="claude-haiku-4"), VERSION)
    assert response.status_code == 200
    h.bundle.backend.get_wham_models.assert_not_called()
    paused.get_wham_models.assert_not_called()
    serving.get_wham_models.assert_called()
