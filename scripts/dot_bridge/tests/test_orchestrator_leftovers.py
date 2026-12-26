"""Small fixes that sat outside the fix agents' files (dogfood review, 2026-12-14)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from dot_bridge.arguments import check_model
from dot_bridge.asb import IGNORED_NOTIFICATIONS
from dot_bridge.errors import ValidationError
from dot_bridge.exec_recorder import ExecProtocolDecoder


class _Resolver:
    def get_catalog(self) -> list[dict[str, Any]]:
        return [{"slug": "m", "supported_efforts": ["low", "high"]}]

    def resolve(self, **_: Any) -> Any:  # pragma: no cover - not reached on refusal
        raise AssertionError("refusal must come first")


def test_unsupported_effort_lists_the_valid_values() -> None:
    with pytest.raises(ValidationError) as err:
        check_model(_Resolver(), "m", "turbo", None, None)
    text = str(err.value)
    assert "'turbo'" in text
    assert "low" in text and "high" in text
    assert "Check dot_models" not in text


@pytest.mark.parametrize(
    "argv",
    [
        ["dot_bridge", "serve", "--token", "s3cr3tvalue-abcdef"],
        ["docker", "login", "-u", "me", "--password", "s3cr3tvalue-abcdef"],
        ["tool", "--api-key=s3cr3tvalue-abcdef"],
    ],
)
def test_recorded_argv_redacts_values_after_credential_flags(argv: list[str]) -> None:
    dec = ExecProtocolDecoder()
    dec.decode_frame(
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}), conn_id=1, direction="c2u"
    )
    frame = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "process/start",
        "params": {"processId": "p-1", "argv": argv, "metadata": {"threadId": "t", "toolCallId": "c"}},
    }
    events = dec.decode_frame(json.dumps(frame), conn_id=1, direction="c2u")
    assert events, "process/start must produce an exec event"
    recorded = json.dumps(events)
    assert "s3cr3tvalue-abcdef" not in recorded


def test_command_output_delta_is_a_known_ignored_notification() -> None:
    assert "itemCommandExecutionOutputDelta" in IGNORED_NOTIFICATIONS


# --- tailnet: the join target must be the managed container, never the PC relay or the Dot workspace ---


class _ThreadAsb:
    def __init__(self, env_ids: list[str]) -> None:
        self.env_ids = env_ids

    def read_thread(self, thread_id: str) -> dict[str, Any]:
        return {"thread": {"environments": {"values": [{"environment_id": e} for e in self.env_ids]}}}


class _Computers:
    def __init__(self, env_ids: list[str]) -> None:
        self.env_ids = env_ids

    def list_computers(self, *, include_cloud: bool) -> dict[str, Any]:
        return {"items": [{"environment_id": e} for e in self.env_ids]}


def test_tailnet_environment_skips_the_pc_and_picks_the_container() -> None:
    from dot_bridge.tailnet_worker import verified_environment_id

    asb = _ThreadAsb(["env-pc", "env-container"])
    assert verified_environment_id(asb, _Computers(["env-pc", "env-dot"]), "t") == "env-container"


@pytest.mark.parametrize(
    ("backend", "reason"),
    [(None, "environment_unverified"), (_Computers(["env-pc"]), "environment_unsupported")],
)
def test_tailnet_refuses_an_unverifiable_or_pc_only_environment(backend: Any, reason: str) -> None:
    from dot_bridge.tailnet_worker import TailnetUnavailable, verified_environment_id

    with pytest.raises(TailnetUnavailable) as err:
        verified_environment_id(_ThreadAsb(["env-pc"]), backend, "t")
    assert err.value.reason == reason


def test_tailnet_env_for_refuses_without_a_way_to_list_computers(tmp_path: Any) -> None:
    from dot_bridge.tailnet_worker import TailnetConfig, TailnetUnavailable, TailnetWorkers
    from dot_bridge.worker_plane import WorkerRegistry

    reg = WorkerRegistry(tmp_path / ".dot_bridge" / "workers")
    reg.save({"k" * 64: {"thread_id": "t", "status": "active", "environment": {"mode": "managed"}, "created_at": "x"}})
    workers = TailnetWorkers(tmp_path, _ThreadAsb(["env-pc"]), TailnetConfig())
    with pytest.raises(TailnetUnavailable) as err:
        workers.env_for("k" * 64)
    assert err.value.reason == "environment_unverified"


# --- remote MCP over HTTP: a client can always clean up its own workers ---


def test_agent_close_and_interrupt_are_not_gated_as_destructive() -> None:
    from dot_bridge.mcp_stdio import DESTRUCTIVE_GATED_TOOLS

    assert "worker_close" not in DESTRUCTIVE_GATED_TOOLS
    # Truly destructive tools stay gated on the HTTP gateway.
    assert {"dot_exec_kill", "dot_project_reset", "dot_computer_action"} <= DESTRUCTIVE_GATED_TOOLS


def test_serve_mcp_exposes_agent_tools_and_refuses_files_without_a_root() -> None:
    from dot_bridge.cli import _build_parser

    args = _build_parser().parse_args(["serve", "--port", "18999"])
    assert args.mcp_tool_set == "workers"  # remote clients never see PC- or account-acting tools by default
    assert args.mcp_result_root is None
