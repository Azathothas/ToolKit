# SPDX-License-Identifier: 0BSD
"""Regression checks for operator decisions that option tables alone cannot explain."""

from types import SimpleNamespace

from dot_bridge import doc_spec, docs, reference


def command_text(name):
    commands = docs.cli_text(SimpleNamespace(cli=doc_spec.commands()))
    return commands.split(f"### {name}\n", 1)[1].split("### ", 1)[0]


def test_save_recovery_order():
    from dot_bridge.guest_kit.save_collect import UNREACHED_BYTES, UNREACHED_COUNT

    guide = command_text("compute save")
    assert "patches/REPOSITORY/.saved" in guide
    assert f"{UNREACHED_COUNT:,}" in guide and f"{UNREACHED_BYTES // 2**20} MiB" in guide
    assert "before blobs" in guide and "git fsck --unreachable" in reference.COMPUTE


def test_retirement_scan_scope():
    from dot_bridge.compute_fleet_end import QUICK_S
    from dot_bridge.compute_unsaved import LOOK_S

    guide = command_text("compute down")
    assert f"{LOOK_S} seconds" in guide and f"{QUICK_S} seconds" in guide
    assert "unmarked" in guide and "dependency" in guide and "`.git`" in guide
    assert "This skips\nthe unsaved-work check" not in reference.COMPUTE


def test_pool_charge_and_refusal():
    from dot_bridge import gateway_share

    guide = command_text("serve")
    assert "--codex-model" in guide and "gateway share remove --codex" in guide
    assert "gateway_share_limit" in guide and f"{gateway_share.REST} seconds" in guide
    assert "codex_limit.json" in reference.CLIENTS and "billing: none" in guide
    assert "No caller routing overrides, Codex" not in reference.CLIENTS


def test_share_queue_and_handoff():
    from dot_bridge import gateway, gateway_restart, gateway_share

    guide = reference.GATEWAY_RUN
    assert f"{gateway_share.SILENT} seconds" in guide and "--limit-wait" in guide
    assert f"{gateway.MAX_LIMIT_WAIT:g}" in guide.split("--limit-wait")[1]
    assert f"{gateway_restart.CLOSE_SECONDS} seconds for cleanup" in guide
    assert "did not confirm draining" in guide


def test_reader_deadline_and_repeat():
    from dot_bridge.replay import READER_TIMEOUT_S

    guide = command_text("replay")
    assert f"{READER_TIMEOUT_S // 60} minutes" in guide
    assert "HTTP 410" in guide and "reader_timeout" in guide and "new message" in guide
    assert "reader_timeout" in docs.state_text(SimpleNamespace(errors={}))


def test_pool_window_recovery():
    guide = reference.CLIENTS
    assert "saved context window" in guide and "catalog_busy" in guide
    assert "larger window" in guide and "tool results" in guide
