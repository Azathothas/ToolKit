# SPDX-License-Identifier: 0BSD
"""/wham/models gates models by client_version; validation must follow the requesting client."""

from __future__ import annotations

import pytest

from dot_bridge.catalog import ModelCatalog
from dot_bridge.errors import ValidationError
from dot_bridge.http_server import _client_version_from_user_agent

OLD = [{"slug": "gpt-6.2-sol", "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}]}]
NEW = OLD + [{"slug": "gpt-6.3-astra", "supported_reasoning_levels": [{"effort": "low"}, {"effort": "xhigh"}]}]


def test_model_offered_only_to_newer_client_is_accepted():
    # Observed live: the gateway's PATH CLI (0.177.0) saw no gpt-6.3-astra; the desktop (0.177.4) did.
    row = ModelCatalog.validate_any([OLD, NEW], "gpt-6.3-astra", "xhigh")
    assert row is not None and row["slug"] == "gpt-6.3-astra"


def test_typo_is_still_refused_when_no_catalog_offers_it():
    with pytest.raises(ValidationError) as err:
        ModelCatalog.validate_any([OLD, NEW, []], "gpt-6.3-astar", None)
    assert err.value.code == "model_not_found"


def test_unsupported_effort_from_the_offering_catalog_is_not_masked():
    with pytest.raises(ValidationError) as err:
        ModelCatalog.validate_any([NEW, OLD], "gpt-6.3-astra", "high")
    assert err.value.code == "unsupported_effort"


def test_empty_catalogs_only_check_syntax():
    assert ModelCatalog.validate_any([[], []], "anything", None) is None


@pytest.mark.parametrize(
    ("ua", "want"),
    [
        ("codex_exec/0.177.4 (Windows 10.0.26300; x86_64) xterm-256color (codex_exec; 0.177.4)", "0.177.4"),
        ("codex_cli_rs/0.178.0 (Linux; x86_64)", "0.178.0"),
        ("Codex Desktop/26.1209.5187.0 (Windows; x86_64)", None),
        ("curl/8.0.1", None),
        (None, None),
    ],
)
def test_client_version_from_user_agent(ua, want):
    assert _client_version_from_user_agent(ua) == want
