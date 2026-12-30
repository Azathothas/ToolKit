# SPDX-License-Identifier: 0BSD
"""Offline Phase 3 tests: P0 isolation/WS/lifecycle, P1 sessions/FIFO, P2 quota/failover, P3 analytics."""

from __future__ import annotations

import datetime as dt
import io
import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from conftest import write_auth_json

from dot_bridge.acp import AcpAdapter
from dot_bridge.analytics import AnalyticsLedger, QuotaInspector, discover_unified_models, merge_models
from dot_bridge.asb import RPC_METHODS, AsbClient
from dot_bridge.auth import AuthManager
from dot_bridge.backend import DotsBackendClient
from dot_bridge.cli import main as cli_main
from dot_bridge.delegate import MAX_ACTIVE_DELEGATIONS, DelegationManager
from dot_bridge.errors import (
    AsbRpcError,
    DelegationError,
    ThreadNotFoundError,
    UsageLimitExceededError,
    ValidationError,
)
from dot_bridge.http_server import HttpGatewayConfig, create_http_server, parse_token_specs
from dot_bridge.mcp_stdio import DESTRUCTIVE_GATED_TOOLS, McpDispatcher, _ProfileClients
from dot_bridge.messages import normalize_message
from dot_bridge.profiles import resolve_profile
from dot_bridge.sessions import (
    MAX_FANOUT_TASKS,
    ProjectSessionManager,
    ProjectSessionRegistry,
    clamp_timeout,
    validate_project_id,
)
from dot_bridge.ws import DotsWsClient, parse_ws_frames, wait_for_dot_reply

# ---------------------------------------------------------------------------
# Helpers & mock transports
# ---------------------------------------------------------------------------


def _make_auth_home(tmp_path: Path, name: str = "alpha") -> Path:
    home = tmp_path / name / ".codex"
    write_auth_json(
        home,
        email=f"secret_{name}@example.com",
        account_id=f"acct-{name}",
        user_id=f"user-{name}",
        plan_type="pro",
    )
    return home


class _FakeBroadcastAsbState:
    """Simulates Codex Cloud ASB including cross-thread noise, Resume 404, and quota exhaustion."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.thread_seq = 0
        self.turn_seq = 0
        self.active_threads: set[str] = set()
        self.archived_threads: set[str] = set()
        self.prewarm_requests: list[dict[str, Any]] = []
        self.resume_requests: list[dict[str, Any]] = []
        self.add_user_message_requests: list[dict[str, Any]] = []
        self.archive_requests: list[str] = []
        self.thread_prompts: dict[str, list[tuple[str, str]]] = {}
        self.thread_events: dict[str, threading.Event] = {}
        self.exhausted: bool = False
        self.inject_foreign_noise: bool = True
        self.delay_seconds: float = 0.0
        self.concurrent_now = 0
        self.max_concurrent_seen = 0
        self.eof_before_complete_once: bool = False
        self.reconnect_on_eof_mode: str = "list_turns"  # list_turns | reattach
        self._attach_calls_for_turn: dict[str, int] = {}
        self._seen_prompt_count: dict[str, int] = {}

    def make_client(self, auth: AuthManager) -> AsbClient:
        state = self

        def handler(request: httpx.Request) -> httpx.Response:
            envelope = json.loads(request.content.decode("utf-8"))
            rpc = str(envelope.get("method") or "")
            body = envelope.get("request") if isinstance(envelope.get("request"), dict) else {}

            if rpc == RPC_METHODS["LIST_MODELS"]:
                return httpx.Response(
                    200,
                    json={
                        "models": [
                            {
                                "id": "gpt-6.3-astra",
                                "displayName": "GPT-6.3 Astra",
                                "defaultReasoningEffort": "high",
                                "supportedReasoningEfforts": [
                                    {"reasoningEffort": "medium"},
                                    {"reasoningEffort": "high"},
                                    {"reasoningEffort": "persistent"},
                                ],
                                "supportedServiceTiers": ["default", "fast"],
                                "inputModalities": ["text", "image"],
                            },
                            {
                                "id": "gpt-6.2-sol",
                                "displayName": "GPT-6.2 Sol",
                                "defaultReasoningEffort": "medium",
                                "supportedReasoningEfforts": ["low", "medium", "high", "xhigh"],
                            },
                        ]
                    },
                )

            if rpc == RPC_METHODS["READ_RATE_LIMITS"]:
                pct = 100 if state.exhausted else 15
                return httpx.Response(200, json={"rateLimits": {"primary": {"usedPercent": pct}}})

            if rpc == RPC_METHODS["PREWARM"]:
                with state.lock:
                    state.prewarm_requests.append(body)
                    state.thread_seq += 1
                    tid = f"thr-{state.thread_seq}"
                    state.active_threads.add(tid)
                return httpx.Response(200, json={"thread": {"id": tid}})

            if rpc == RPC_METHODS["RESUME"]:
                tid = str(body.get("threadId") or "")
                with state.lock:
                    state.resume_requests.append(body)
                    if tid in state.archived_threads or tid not in state.active_threads:
                        return httpx.Response(404, json={"code": "not_found", "message": "thread not found"})
                return httpx.Response(200, json={"thread": {"id": tid}})

            if rpc == RPC_METHODS["ARCHIVE_THREAD"]:
                tid = str(body.get("threadId") or "")
                with state.lock:
                    state.archive_requests.append(tid)
                    state.archived_threads.add(tid)
                    state.active_threads.discard(tid)
                return httpx.Response(200, json={})

            if rpc == RPC_METHODS["INTERRUPT_TURN"]:
                return httpx.Response(200, json={})

            if rpc == RPC_METHODS["ADD_USER_MESSAGE"]:
                if state.exhausted:
                    return httpx.Response(
                        429,
                        json={
                            "code": "resource_exhausted",
                            "message": "Usage limit exceeded",
                            "codexErrorInfo": "usage_limit_exceeded",
                        },
                    )
                tid = str(body.get("threadId") or "")
                vals = (body.get("input") or {}).get("values") or []
                prompt = ""
                if vals and isinstance(vals[0], dict):
                    prompt = str((vals[0].get("text") or {}).get("text") or "")
                with state.lock:
                    state.add_user_message_requests.append(body)
                    state.turn_seq += 1
                    turn_id = f"turn-{state.turn_seq}"
                    state.thread_prompts.setdefault(tid, []).append((turn_id, prompt))
                    ev = state.thread_events.get(tid)
                    if ev is not None:
                        ev.set()
                return httpx.Response(200, json={"turn": {"id": turn_id}})

            if rpc == RPC_METHODS["LIST_TURNS"]:
                tid = str(body.get("threadId") or "")
                with state.lock:
                    prompts = list(state.thread_prompts.get(tid) or [])
                    last_turn_id, last_p = prompts[-1] if prompts else ("", "")
                if state.reconnect_on_eof_mode == "list_turns":
                    return httpx.Response(
                        200,
                        json={
                            "turns": [
                                {
                                    "id": last_turn_id,
                                    "status": "TURN_STATUS_COMPLETED",
                                    "items": [
                                        {
                                            "type": "agentMessage",
                                            "text": f"RECOVERED_FROM_LIST_TURNS:{last_p}",
                                        }
                                    ],
                                }
                            ]
                        },
                    )
                return httpx.Response(
                    200,
                    json={"turns": [{"id": last_turn_id, "status": "TURN_STATUS_IN_PROGRESS"}]},
                )

            if rpc == RPC_METHODS["ATTACH"]:
                tid = str(body.get("threadId") or "")
                with state.lock:
                    prev_count = len(state.thread_prompts.get(tid) or [])
                    is_reattach = state._seen_prompt_count.get(tid, 0) < prev_count or (
                        prev_count > 0 and state._attach_calls_for_turn.get(state.thread_prompts[tid][-1][0], 0) >= 1
                    )
                    ev = threading.Event()
                    state.thread_events[tid] = ev

                class _AttachByteStream(httpx.SyncByteStream):
                    def __iter__(self):
                        with state.lock:
                            state.concurrent_now += 1
                            if state.concurrent_now > state.max_concurrent_seen:
                                state.max_concurrent_seen = state.concurrent_now
                        try:
                            turn_id = ""
                            prompt = ""
                            if is_reattach:
                                with state.lock:
                                    prompts = state.thread_prompts.get(tid) or []
                                    if prompts:
                                        turn_id, prompt = prompts[-1]
                            else:
                                # Wait for AddUserMessage to arrive right after Attach opens.
                                deadline = time.monotonic() + 5.0
                                while time.monotonic() < deadline:
                                    with state.lock:
                                        prompts = state.thread_prompts.get(tid) or []
                                        if len(prompts) > prev_count:
                                            turn_id, prompt = prompts[-1]
                                            state._seen_prompt_count[tid] = len(prompts)
                                            break
                                    ev.wait(timeout=0.02)

                            if state.delay_seconds > 0:
                                time.sleep(state.delay_seconds)

                            with state.lock:
                                calls = state._attach_calls_for_turn.get(turn_id, 0) + 1
                                state._attach_calls_for_turn[turn_id] = calls
                                should_eof = state.eof_before_complete_once and calls == 1
                                if should_eof:
                                    state.eof_before_complete_once = False

                            frames: list[dict[str, Any]] = []
                            if state.inject_foreign_noise:
                                frames.extend(
                                    [
                                        {
                                            "result": {
                                                "notification": {
                                                    "itemAgentMessageDelta": {
                                                        "params": {
                                                            "threadId": "thr-FOREIGN",
                                                            "turnId": "turn-999",
                                                            "delta": "LEAK_FOREIGN_THREAD ",
                                                        }
                                                    }
                                                }
                                            }
                                        },
                                        {
                                            "result": {
                                                "notification": {
                                                    "turnCompleted": {
                                                        "params": {
                                                            "threadId": "thr-FOREIGN",
                                                            "turn": {
                                                                "id": "turn-999",
                                                                "status": "TURN_STATUS_COMPLETED",
                                                            },
                                                        }
                                                    }
                                                }
                                            }
                                        },
                                        {
                                            "result": {
                                                "notification": {
                                                    "itemAgentMessageDelta": {
                                                        "params": {
                                                            "threadId": tid,
                                                            "turnId": "turn-PRIOR-OLD",
                                                            "delta": "LEAK_PRIOR_TURN ",
                                                        }
                                                    }
                                                }
                                            }
                                        },
                                        {
                                            "result": {
                                                "notification": {
                                                    "turnCompleted": {
                                                        "params": {
                                                            "threadId": tid,
                                                            "turn": {
                                                                "id": "turn-PRIOR-OLD",
                                                                "status": "TURN_STATUS_COMPLETED",
                                                            },
                                                        }
                                                    }
                                                }
                                            }
                                        },
                                    ]
                                )

                            frames.extend(
                                [
                                    {
                                        "result": {
                                            "notification": {
                                                "threadStatusChanged": {"params": {"threadId": tid, "status": "active"}}
                                            }
                                        }
                                    },
                                    {
                                        "result": {
                                            "notification": {
                                                "itemStarted": {
                                                    "params": {
                                                        "threadId": tid,
                                                        "turnId": turn_id,
                                                        "item": {"id": "itm-1"},
                                                    }
                                                }
                                            }
                                        }
                                    },
                                    {
                                        "result": {
                                            "notification": {
                                                "rawResponseItemCompleted": {
                                                    "params": {
                                                        "threadId": tid,
                                                        "turnId": turn_id,
                                                        "item": {"id": "raw-1"},
                                                    }
                                                }
                                            }
                                        }
                                    },
                                    {
                                        "result": {
                                            "notification": {
                                                "turnModerationMetadata": {
                                                    "params": {"threadId": tid, "turnId": turn_id, "flagged": False}
                                                }
                                            }
                                        }
                                    },
                                ]
                            )

                            if should_eof:
                                yield ("\n".join(json.dumps(f) for f in frames) + "\n").encode("utf-8")
                                return

                            reply_text = f"REPLY[{tid}]:{prompt}"
                            frames.extend(
                                [
                                    {
                                        "result": {
                                            "notification": {
                                                "itemAgentMessageDelta": {
                                                    "params": {
                                                        "threadId": tid,
                                                        "turnId": turn_id,
                                                        "delta": reply_text,
                                                    }
                                                }
                                            }
                                        }
                                    },
                                    {
                                        "result": {
                                            "notification": {
                                                "threadTokenUsageUpdated": {
                                                    "params": {
                                                        "threadId": tid,
                                                        "turnId": turn_id,
                                                        "tokenUsage": {
                                                            "last": {
                                                                "inputTokens": 2000,
                                                                "cachedInputTokens": 1200,
                                                                "cacheWriteTokens": 100,
                                                                "outputTokens": 300,
                                                                "reasoningOutputTokens": 80,
                                                                "totalTokens": 2300,
                                                            },
                                                            "modelContextWindow": "828400",
                                                        },
                                                    }
                                                }
                                            }
                                        }
                                    },
                                    {
                                        "result": {
                                            "notification": {
                                                "turnCompleted": {
                                                    "params": {
                                                        "threadId": tid,
                                                        "turn": {
                                                            "id": turn_id,
                                                            "status": "TURN_STATUS_COMPLETED",
                                                            "durationMs": 420,
                                                        },
                                                    }
                                                }
                                            }
                                        }
                                    },
                                ]
                            )
                            yield ("\n".join(json.dumps(f) for f in frames) + "\n").encode("utf-8")
                        finally:
                            with state.lock:
                                state.concurrent_now -= 1

                return httpx.Response(200, stream=_AttachByteStream(), headers={"content-type": "application/x-ndjson"})

            return httpx.Response(404, json={"error": rpc})

        return AsbClient(auth, http_client=httpx.Client(transport=httpx.MockTransport(handler)))


def _make_mock_backend(
    auth: AuthManager,
    *,
    dot_name: str = "Intern",
    usage_exhausted: bool = False,
    primary_used_pct: int = 12,
    server_notice: str | None = None,
) -> DotsBackendClient:
    sent_messages: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        if path == "/backend-api/tbo":
            return httpx.Response(200, json={"items": [{"id": "dot-1", "display_name": dot_name, "is_primary": True}]})
        if path == "/backend-api/tbo/dot-1/messaging-room":
            return httpx.Response(200, json={"id": "room-1", "messaging_room_id": "room-1"})
        if path == "/backend-api/messaging/rooms/room-1" and method == "GET":
            return httpx.Response(
                200,
                json={
                    "id": "room-1",
                    "members": [
                        {"id": "user-alpha", "name": "Tester"},
                        {"id": "dot-1", "name": dot_name, "is_dot": True},
                    ],
                },
            )
        if path == "/backend-api/messaging/rooms/room-1/messages" and method == "POST":
            payload = json.loads(request.content.decode("utf-8"))
            sent_messages.append(payload)
            return httpx.Response(200, json={"id": f"msg-u-{len(sent_messages)}"})
        if path == "/backend-api/messaging/rooms/room-1/messages" and method == "GET":
            last_text = ""
            if sent_messages:
                raw_last = sent_messages[-1]
                last_text = str(raw_last.get("content") or raw_last.get("text") or "")
            meta: dict[str, Any] = {"turn_trigger": "user"}
            if server_notice:
                meta["server_notice"] = server_notice
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": f"msg-a-{len(sent_messages)}",
                            "role": "assistant",
                            "author_name": dot_name,
                            "message_metadata": meta,
                            "raw_messages": [{"content": {"parts": [f"ROOM_REPLY:{last_text}"]}}],
                        }
                    ]
                },
            )
        if path == "/backend-api/wham/models":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "slug": "gpt-6.3-astra",
                            "display_name": "GPT-6.3 Astra",
                            "visibility": "list",
                            "context_window": 272000,
                            "max_context_window": 872000,
                            "effective_context_window_percent": 95,
                        },
                        {
                            "slug": "gpt-6.2-sol",
                            "display_name": "GPT-6.2 Sol",
                            "visibility": "list",
                            "context_window": 500000,
                            "max_context_window": 872000,
                            "effective_context_window_percent": 95,
                        },
                        {
                            "slug": "gpt-hidden-exp",
                            "display_name": "Hidden Exp",
                            "visibility": "hide",
                            "context_window": 500000,
                            "max_context_window": 872000,
                        },
                    ]
                },
            )
        if path == "/backend-api/wham/usage":
            pct = 100 if usage_exhausted else primary_used_pct
            return httpx.Response(
                200,
                json={
                    "plan_type": "pro",
                    "rate_limit": {
                        "allowed": not usage_exhausted,
                        "limit_reached": usage_exhausted,
                        "primary_window": {"used_percent": pct},
                        "secondary_window": {"used_percent": 20},
                    },
                },
            )
        if path == "/backend-api/wham/usage/plan_limit_history":
            return httpx.Response(200, json={"events": [{"window": "primary", "used_percent": 50}]})
        if path == "/backend-api/wham/usage/daily-token-usage-breakdown":
            return httpx.Response(200, json={"days": [{"date": "day-1", "tokens": 12000}]})
        if path == "/backend-api/wham/usage/daily-workspace-user-token-usage-breakdown":
            return httpx.Response(200, json={"days": [{"date": "day-1", "tokens": 12000}]})
        if path == "/backend-api/wham/rate-limit-reset-credits":
            return httpx.Response(200, json={"credits_remaining": 3})
        if path == "/backend-api/wham/usage/thread_usage/query_v2" and method == "POST":
            return httpx.Response(200, json={"items": [{"thread_id": "thr-1", "tokens": 2300}]})
        if path == "/backend-api/accounts/check/v5":
            # Include sensitive fields to verify backend.get_account_plan_flags strips PII.
            return httpx.Response(
                200,
                json={
                    "accounts": {
                        "acct-alpha": {
                            "account": {
                                "plan_type": "pro",
                                "structure": "personal",
                                "is_deactivated": False,
                                "email": "SHOULD_BE_STRIPPED@example.com",
                                "user_id": "SHOULD_BE_STRIPPED_UID",
                            },
                            "entitlement": {
                                "has_active_subscription": True,
                                "subscription_plan": "chatgptpro",
                            },
                            "features": ["orbit_dots", "codex_cloud"],
                        }
                    }
                },
            )
        if path == "/backend-api/celsius/ws/user":
            return httpx.Response(503, json={"error": "ws disabled in mock"})
        return httpx.Response(404, json={"path": path})

    return DotsBackendClient(auth, http_client=httpx.Client(transport=httpx.MockTransport(handler)))


# ---------------------------------------------------------------------------
# P0 Tests: BUG #1, BUG #2, BUG #3
# ---------------------------------------------------------------------------


def test_asb_attach_strict_thread_and_turn_isolation_drops_foreign_and_prior_replays(tmp_path: Path) -> None:
    home = _make_auth_home(tmp_path)
    auth = AuthManager(home)
    state = _FakeBroadcastAsbState()
    asb = state.make_client(auth)

    turn = asb.run_turn(
        "CLEAN_PROMPT",
        model="gpt-6.3-astra",
        effort="xhigh",
        model_context_window=872000,
        service_tier="fast",
        ephemeral=False,
    )

    assert turn.status == "completed"
    assert turn.text == "REPLY[thr-1]:CLEAN_PROMPT"
    assert "LEAK_FOREIGN_THREAD" not in turn.text
    assert "LEAK_PRIOR_TURN" not in turn.text
    assert turn.dropped_cross_thread_events >= 4
    assert turn.effort == "xhigh"
    assert turn.server_duration_ms == 420
    assert turn.usage["input_tokens"] == 2000
    assert turn.usage["cached_input_tokens"] == 1200
    assert turn.usage["cache_write_tokens"] == 100
    assert turn.usage["output_tokens"] == 300
    assert turn.usage["reasoning_tokens"] == 80
    assert turn.usage["total_tokens"] == 2300
    assert turn.usage["model_context_window"] == 828400
    assert turn.usage["context_utilization_pct"] == pytest.approx(round(2000 / 828400 * 100.0, 2))

    # Verify Prewarm received model_context_window + ephemeral=False, and AddUserMessage received effort.
    assert len(state.prewarm_requests) == 1
    pw = state.prewarm_requests[0]
    assert pw["ephemeral"] is False
    assert pw["config"]["model_context_window"] == 872000
    assert state.add_user_message_requests[0]["effort"] == "xhigh"
    assert state.add_user_message_requests[0]["serviceTier"] == {"string": "fast"}


def test_asb_persistent_resume_ephemeral_and_eof_recovery(tmp_path: Path) -> None:
    home = _make_auth_home(tmp_path)
    auth = AuthManager(home)
    state = _FakeBroadcastAsbState()
    asb = state.make_client(auth)

    # First persistent turn creates thr-1.
    t1 = asb.run_turn("turn-one", ephemeral=False)
    assert t1.thread_id == "thr-1"
    assert len(state.resume_requests) == 0

    # Second persistent turn calls Resume on thr-1.
    t2 = asb.run_turn("turn-two", thread_id="thr-1", ephemeral=False)
    assert t2.thread_id == "thr-1"
    assert len(state.resume_requests) == 1

    # Ephemeral turn skips Resume even when thread_id passed.
    asb.run_turn("ephemeral-msg", thread_id="thr-1", ephemeral=True)
    assert len(state.resume_requests) == 1

    # Archived thread raises ThreadNotFoundError on Resume.
    asb.archive_thread("thr-1")
    with pytest.raises(ThreadNotFoundError):
        asb.run_turn("after-archive", thread_id="thr-1", ephemeral=False)

    # Premature Attach EOF recovers cleanly via ListTurns (no Attach reconnect needed).
    state.eof_before_complete_once = True
    state.reconnect_on_eof_mode = "list_turns"
    t3 = asb.run_turn("eof-list-turns", ephemeral=False)
    assert t3.status == "completed"
    assert t3.reattached is False
    assert "RECOVERED_FROM_LIST_TURNS:eof-list-turns" in t3.text

    # Premature Attach EOF when turn still inProgress recovers via single Attach reconnect.
    state.eof_before_complete_once = True
    state.reconnect_on_eof_mode = "reattach"
    t4 = asb.run_turn("eof-reattach", ephemeral=False)
    assert t4.status == "completed"
    assert t4.reattached is True
    assert "eof-reattach" in t4.text

    # Quota exhaustion raises UsageLimitExceededError.
    state.exhausted = True
    with pytest.raises(UsageLimitExceededError):
        asb.run_turn("should-hit-limit", ephemeral=False)


def test_ws_double_nested_celsius_payload_and_last_offset_reconnect(tmp_path: Path) -> None:
    # 1. Double-nested Celsius frame parsing (BUG #3 regression).
    raw_nested = json.dumps(
        {
            "type": "message",
            "channel": "calpico-room-live:room-1",
            "offset": 42,
            "payload": {
                "type": "calpico-room-live",
                "payload": {
                    "type": "calpico-room-live-state",
                    "room_id": "room-1",
                    "is_throttled": True,
                    "threads": [{"thread_id": "t-1", "state": "running"}],
                    "message_metadata": {"server_notice": "orbit_daily_limit"},
                },
            },
        }
    )
    evs = parse_ws_frames(raw_nested)
    assert len(evs) == 1
    ev = evs[0]
    assert ev.topic == "calpico-room-live:room-1"
    assert ev.outer_type == "calpico-room-live"
    assert ev.event_type == "calpico-room-live-state"
    assert ev.room_id == "room-1"
    assert ev.is_throttled is True
    assert ev.server_notice == "orbit_daily_limit"
    assert ev.offset == 42
    assert ev.threads == ({"thread_id": "t-1", "state": "running"},)

    # Deeply nested catchups stops cleanly at bounded recursion depth.
    deep: dict[str, Any] = {"type": "message", "payload": {"type": "calpico-message-add", "room_id": "room-1"}}
    for _ in range(6):
        deep = {"reply": {"type": "subscribe", "topic_id": "calpico-chatgpt-messaging", "catchups": [deep]}}
    assert isinstance(parse_ws_frames(json.dumps(deep)), list)

    # 2. Message normalization captures server_notice + turn_trigger.
    norm = normalize_message(
        {
            "id": "m-1",
            "role": "assistant",
            "author_name": "Intern",
            "message_metadata": {"server_notice": "orbit_subagent_throughput_limit", "turn_trigger": "user"},
            "raw_messages": [{"content": {"parts": ["throttled reply"]}}],
        }
    )
    assert norm is not None
    assert norm["server_notice"] == "orbit_subagent_throughput_limit"
    assert norm["turn_trigger"] == "user"

    # 3. wait_for_dot_reply reconnects with last_offset and captures telemetry_out.
    home = _make_auth_home(tmp_path)
    auth = AuthManager(home)
    reply_ready = threading.Event()

    def _ws_backend_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/backend-api/tbo":
            return httpx.Response(200, json={"items": [{"id": "dot-1", "display_name": "Intern", "is_primary": True}]})
        if path == "/backend-api/tbo/dot-1/messaging-room":
            return httpx.Response(200, json={"id": "room-1", "messaging_room_id": "room-1"})
        if path == "/backend-api/messaging/rooms/room-1":
            return httpx.Response(
                200, json={"id": "room-1", "members": [{"id": "dot-1", "name": "Intern", "is_dot": True}]}
            )
        if path == "/backend-api/messaging/rooms/room-1/messages" and request.method == "POST":
            return httpx.Response(200, json={"id": "msg-u-1"})
        if path == "/backend-api/messaging/rooms/room-1/messages" and request.method == "GET":
            if not reply_ready.is_set():
                return httpx.Response(200, json={"items": []})
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "msg-a-1",
                            "role": "assistant",
                            "author_name": "Intern",
                            "message_metadata": {"server_notice": "orbit_daily_limit"},
                            "raw_messages": [{"content": {"parts": ["hello back"]}}],
                        }
                    ]
                },
            )
        return httpx.Response(404)

    backend = DotsBackendClient(auth, http_client=httpx.Client(transport=httpx.MockTransport(_ws_backend_handler)))
    backend.send_message("hello", dot_name="Intern")

    seen_offsets: list[int | None] = []

    class _FakeWsClient(DotsWsClient):
        def __init__(self) -> None:
            super().__init__(backend)
            self.calls = 0

        def stream_events(self, *, room_id=None, timeout_seconds=60.0, cancel_event=None, last_offset=None):  # type: ignore[override]
            seen_offsets.append(last_offset)
            self.calls += 1
            if self.calls == 1:
                ev1 = parse_ws_frames(raw_nested)[0]
                yield ev1
                raise RuntimeError("simulated ws drop")
            reply_ready.set()
            ev2 = parse_ws_frames(
                json.dumps(
                    {
                        "type": "message",
                        "channel": "calpico-chatgpt-messaging",
                        "offset": 43,
                        "payload": {"type": "calpico-message-add", "room_id": "room-1", "message_id": "msg-a-1"},
                    }
                )
            )[0]
            yield ev2
            # Keep generator open briefly so wakeup proves live-WS trigger rather than post-EOF check.
            time.sleep(2.0)

    telemetry: dict[str, Any] = {}
    msgs = wait_for_dot_reply(
        backend,
        dot={"id": "dot-1", "display_name": "Intern"},
        room_id="room-1",
        after="msg-u-1",
        wait_seconds=5.0,
        ws_client=_FakeWsClient(),
        telemetry_out=telemetry,
    )
    assert len(msgs) == 1
    assert seen_offsets == [None, 42]
    assert telemetry["is_throttled"] is True
    assert telemetry["server_notice"] == "orbit_daily_limit"


# ---------------------------------------------------------------------------
# P1 Tests: Multi-project sessions, zero-PII, parallel fanout, FIFO queue
# ---------------------------------------------------------------------------


def test_project_sessions_isolation_recreate_lifecycle_and_zero_pii(tmp_path: Path) -> None:
    home = _make_auth_home(tmp_path, "alpha")
    auth = AuthManager(home)
    state = _FakeBroadcastAsbState()
    asb = state.make_client(auth)
    backend = _make_mock_backend(auth)
    ledger = AnalyticsLedger(home)
    registry = ProjectSessionRegistry(home)
    # The subagent plane spends Codex credits: this case opts in and names it on every call.
    smgr = ProjectSessionManager(
        backend, asb, profile_name="alpha", ledger=ledger, registry=registry, allow_codex_credits=True
    )

    canary_a = "CANARY_ALPHA_719_TOP_SECRET"
    canary_b = "CANARY_BETA_842_TOP_SECRET"

    # Parallel fanout across two projects with cross-thread broadcast noise active.
    fan = smgr.fanout(
        [
            {"project_id": "proj-alpha", "prompt": canary_a, "effort": "high"},
            {"project_id": "proj-beta", "prompt": canary_b, "effort": "medium"},
        ],
        max_workers=2,
        default_plane="subagent",
    )
    assert fan["total"] == 2
    assert fan["completed"] == 2
    assert fan["failed"] == 0
    by_proj = {r["project_id"]: r for r in fan["results"]}
    assert canary_a in by_proj["proj-alpha"]["text"]
    assert canary_b not in by_proj["proj-alpha"]["text"]
    assert canary_b in by_proj["proj-beta"]["text"]
    assert canary_a not in by_proj["proj-beta"]["text"]
    assert by_proj["proj-alpha"]["thread_id"] != by_proj["proj-beta"]["thread_id"]

    # Second turn on proj-alpha resumes same thread.
    tid_alpha = by_proj["proj-alpha"]["thread_id"]
    r2 = smgr.run("proj-alpha", "FOLLOWUP_ALPHA_999", plane="subagent")
    assert r2["thread_id"] == tid_alpha
    assert r2["recreated"] is False
    assert r2["session"]["turn_count"] == 2

    # Archive remote thread externally -> next run auto-recreates cleanly.
    asb.archive_thread(tid_alpha)
    r3 = smgr.run("proj-alpha", "AFTER_ARCHIVE_RECREATE", plane="subagent")
    assert r3["recreated"] is True
    assert r3["thread_id"] != tid_alpha
    assert r3["session"]["turn_count"] == 1

    # List, status, reset, archive, gc.
    assert len(smgr.list_projects()) == 2
    st = smgr.status("proj-alpha")
    assert st["session"]["project_id"] == "proj-alpha"
    assert st["analytics"]["turns"] == 3

    rst = smgr.reset("proj-alpha")
    assert rst["session"]["thread_id"] is None
    assert rst["session"]["status"] == "reset"

    arc = smgr.archive("proj-beta", remove_record=False)
    assert arc["session"]["status"] == "archived"

    # Backdate proj-alpha and prune via gc.
    old_iso = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=200)).isoformat().replace("+00:00", "Z")
    registry.upsert("proj-alpha", {"last_used": old_iso})
    gc_res = smgr.gc(max_age_hours=168.0)
    assert "proj-alpha" in gc_res["removed_projects"]

    # ZERO-PII ASSERTION: neither sessions.json nor analytics.jsonl contains any prompt/reply/email canary.
    sessions_raw = registry.store_path.read_text(encoding="utf-8")
    analytics_raw = ledger.ledger_path.read_text(encoding="utf-8")
    for secret in (
        canary_a,
        canary_b,
        "FOLLOWUP_ALPHA_999",
        "AFTER_ARCHIVE_RECREATE",
        "REPLY[",
        "secret_alpha@example.com",
    ):
        assert secret not in sessions_raw
        assert secret not in analytics_raw


def test_delegation_default_limit_8_and_fifo_queue(tmp_path: Path) -> None:
    assert MAX_ACTIVE_DELEGATIONS == 8

    home = _make_auth_home(tmp_path)
    auth = AuthManager(home)
    state = _FakeBroadcastAsbState()
    state.delay_seconds = 0.08
    asb = state.make_client(auth)
    backend = _make_mock_backend(auth)
    ledger = AnalyticsLedger(home)
    mgr = DelegationManager(backend, asb, max_active=2, ledger=ledger, profile_name="alpha", allow_codex_credits=True)

    results: list[dict[str, Any]] = []
    errors: list[Exception] = []

    def _worker(idx: int) -> None:
        try:
            res = mgr.delegate(f"queued-task-{idx}", mode="subagent", wait=True, timeout=5.0)
            results.append(res)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert not errors
    assert len(results) == 4
    assert all(r["status"] == "completed" for r in results)
    assert state.max_concurrent_seen <= 2
    # Ledger recorded all 4 subagent turns.
    summary = ledger.summarize()
    assert summary["totals"]["turns"] == 4


# ---------------------------------------------------------------------------
# P2 Tests: Unified models, quota REST endpoints, fail-closed & opt-in failover
# ---------------------------------------------------------------------------


def test_unified_models_quota_rest_and_failover(tmp_path: Path) -> None:
    home_a = _make_auth_home(tmp_path, "alpha")
    home_b = _make_auth_home(tmp_path, "beta")
    auth_a = AuthManager(home_a)
    auth_b = AuthManager(home_b)

    state_a = _FakeBroadcastAsbState()
    asb_a = state_a.make_client(auth_a)
    backend_a = _make_mock_backend(auth_a, dot_name="Intern", usage_exhausted=False)

    # 1. Unified model discovery merges ASB efforts + /wham/models context windows.
    visible = discover_unified_models(backend_a, asb_a, include_hidden=False)
    by_id = {m["id"]: m for m in visible["models"]}
    assert "gpt-hidden-exp" not in by_id
    assert by_id["gpt-6.3-astra"]["context_window"] == 272000
    assert by_id["gpt-6.3-astra"]["max_context_window"] == 872000
    assert "persistent" in by_id["gpt-6.3-astra"]["supported_efforts"]
    assert by_id["gpt-6.2-sol"]["context_window"] == 500000
    assert by_id["gpt-6.2-sol"]["effective_context_window"] == 475000

    all_models = discover_unified_models(backend_a, asb_a, include_hidden=True)
    assert any(m["id"] == "gpt-hidden-exp" for m in all_models["models"])

    # Direct merge_models sanity.
    assert merge_models(None, None) == []

    # 2. All new REST quota endpoints & non-PII account plan flags.
    assert backend_a.get_plan_limit_history()["events"][0]["used_percent"] == 50
    assert backend_a.get_daily_token_usage_breakdown()["days"][0]["tokens"] == 12000
    assert backend_a.get_daily_workspace_user_token_usage_breakdown()["days"][0]["tokens"] == 12000
    assert backend_a.get_rate_limit_reset_credits()["credits_remaining"] == 3
    assert backend_a.query_thread_usage(["thr-1"])["items"][0]["tokens"] == 2300

    flags = backend_a.get_account_plan_flags()
    flags_str = json.dumps(flags)
    assert "SHOULD_BE_STRIPPED" not in flags_str
    assert flags["accounts"][0]["plan_type"] == "pro"
    assert "orbit_dots" in flags["accounts"][0]["flags"]

    # 3. Failover: default is FAIL-CLOSED when Plane 2 is exhausted.
    state_a.exhausted = True
    backend_exhausted = _make_mock_backend(auth_a, dot_name="Intern", usage_exhausted=True)
    ledger_a = AnalyticsLedger(home_a)
    quota_a = QuotaInspector(backend_exhausted, asb_a, ledger_a)

    # Healthy alternate profile beta.
    state_b = _FakeBroadcastAsbState()
    state_b.make_client(auth_b)

    smgr = ProjectSessionManager(
        backend_exhausted,
        asb_a,
        profile_name="alpha",
        ledger=ledger_a,
        quota=quota_a,
        allow_codex_credits=True,
    )

    with pytest.raises(UsageLimitExceededError):
        smgr.run("proj-failclosed", "hello", plane="subagent", fallback_plane="none", allow_cross_profile=False)

    # Opt-in fallback_plane="room" routes to Plane 1 room (Dot credits) with [Project: ...] label.
    res_room = smgr.run(
        "proj-roomfb", "check server", plane="subagent", fallback_plane="room", allow_cross_profile=False
    )
    assert res_room["plane"] == "room"
    assert res_room["status"] == "completed"
    assert "[Project: proj-roomfb]" in res_room["text"]
    assert res_room["failover_used"] == {
        "from": "subagent:preflight_quota",
        "to": "room",
        "profile": "alpha",
    }

    # allow_cross_profile never fails over onto another profile's Codex credits (a Codex-credit fallback):
    # the healthy beta profile is not used and the turn fails closed.
    with pytest.raises(UsageLimitExceededError):
        smgr.run("proj-xprof", "run on beta", plane="subagent", fallback_plane="none", allow_cross_profile=True)
    assert state_b.prewarm_requests == [] and state_b.add_user_message_requests == []


# ---------------------------------------------------------------------------
# P3 Tests: Analytics rollups + MCP + HTTP + ACP + CLI surfaces
# ---------------------------------------------------------------------------


def test_analytics_rollups_mcp_http_acp_and_cli(
    two_profiles_env: dict[str, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    alpha_home = two_profiles_env["alpha"]
    pctx = resolve_profile(
        codex_home=alpha_home,
        strict_profile_mode=True,
        config_path=two_profiles_env["config"],
    )
    state = _FakeBroadcastAsbState()

    def _bundle_factory(ctx: Any) -> _ProfileClients:
        auth = AuthManager(ctx.codex_home)
        backend = _make_mock_backend(auth, dot_name=f"Dot-{ctx.name}")
        asb = state.make_client(auth)
        ws = DotsWsClient(backend)
        ledger = AnalyticsLedger(ctx.codex_home)
        quota = QuotaInspector(backend, asb, ledger)
        delegates = DelegationManager(backend, asb, ws_client=ws, ledger=ledger, profile_name=ctx.name)
        sessions = ProjectSessionManager(backend, asb, profile_name=ctx.name, ws_client=ws, ledger=ledger, quota=quota)
        return _ProfileClients(
            backend=backend,
            asb=asb,
            ws=ws,
            delegates=delegates,
            ledger=ledger,
            quota=quota,
            sessions=sessions,
        )

    # Project turns below run on the subagent plane (Codex credits), named explicitly behind the opt-in.
    dispatcher = McpDispatcher(pctx, client_factory=_bundle_factory, tool_set="legacy", allow_codex_credits=True)

    # 1. MCP Phase 3 tools: dot_project_run, dot_project_fanout, dot_project_list, dot_project_status,
    #    dot_analytics, dot_quota, enriched dot_models & dot_usage, dot_project_reset, dot_project_archive.
    def _mcp_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
        resp = dispatcher.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
        )
        assert resp is not None
        assert resp["result"]["isError"] is False, resp
        return resp["result"]["structuredContent"]

    run_out = _mcp_call(
        "dot_project_run", {"project_id": "mcp-proj", "prompt": "hello mcp", "effort": "high", "plane": "subagent"}
    )
    assert run_out["status"] == "completed"
    assert "hello mcp" in run_out["text"]

    fan_out = _mcp_call(
        "dot_project_fanout",
        {
            "tasks": [{"project_id": "mcp-p1", "prompt": "p1"}, {"project_id": "mcp-p2", "prompt": "p2"}],
            "plane": "subagent",
        },
    )
    assert fan_out["completed"] == 2

    plist = _mcp_call("dot_project_list", {})
    assert plist["count"] == 3

    pstat = _mcp_call("dot_project_status", {"project_id": "mcp-proj"})
    assert pstat["session"]["turn_count"] == 1

    an = _mcp_call("dot_analytics", {"since": "24h", "group_by": "project"})
    assert an["totals"]["turns"] >= 3
    assert an["totals"]["cache_hit_rate_pct"] == pytest.approx(60.0)
    assert an["totals"]["p95_wall_ms"] is not None
    assert "mcp-proj" in an["groups"]

    qt = _mcp_call("dot_quota", {"include_history": True, "include_flags": True})
    assert qt["preflight"]["allowed"] is True
    assert "plan_limit_history" in qt
    assert "account_plan_flags" in qt

    mods = _mcp_call("dot_models", {"include_hidden": False})
    assert any(m["id"] == "gpt-6.2-sol" and m["context_window"] == 500000 for m in mods["models"])

    usg = _mcp_call("dot_usage", {"include_history": True, "include_credits": True})
    assert "plan_limit_history" in usg and "reset_credits" in usg

    _mcp_call("dot_project_reset", {"project_id": "mcp-proj"})
    archived = _mcp_call("dot_project_archive", {"project_id": "mcp-p1", "remove": True})
    assert archived["removed"] is True

    # 2. HTTP Gateway Phase 3 endpoints.
    token = "phase3-secret-token"
    cfg = HttpGatewayConfig(
        host="127.0.0.1",
        port=0,
        principals=parse_token_specs([token]),
        default_plane="subagent",
        allow_codex_credits=True,
    )
    server = create_http_server(dispatcher, cfg)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    try:
        headers = {"Authorization": f"Bearer {token}", "Host": f"127.0.0.1:{port}"}

        def _http_req(method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
            data = json.dumps(body).encode("utf-8") if body is not None else None
            req_headers = dict(headers)
            if data is not None:
                req_headers["Content-Type"] = "application/json"
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}", data=data, headers=req_headers, method=method
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 200
                return json.loads(resp.read().decode("utf-8"))

        h_models = _http_req("GET", "/v1/models")
        sol = next(m for m in h_models["data"] if m["id"] == "gpt-6.2-sol")
        assert sol["context_window"] == 500000

        h_turn = _http_req(
            "POST", "/v1/projects/http-proj/turns", {"prompt": "via http", "effort": "high", "plane": "subagent"}
        )
        assert h_turn["status"] == "completed"
        assert "via http" in h_turn["text"]

        h_fan = _http_req(
            "POST",
            "/v1/projects/fanout",
            {
                "tasks": [{"project_id": "hf-1", "prompt": "one"}, {"project_id": "hf-2", "prompt": "two"}],
                "default_plane": "subagent",
            },
        )
        assert h_fan["completed"] == 2

        h_projs = _http_req("GET", "/v1/projects")
        assert any(p["project_id"] == "http-proj" for p in h_projs["projects"])

        h_pstat = _http_req("GET", "/v1/projects/http-proj")
        assert h_pstat["session"]["project_id"] == "http-proj"

        h_an = _http_req("GET", "/v1/analytics?since=24h&group_by=project&include_history=true")
        assert h_an["totals"]["turns"] >= 6
        assert "server_plan_limit_history" in h_an
        assert "ledger_path" not in h_an

        h_qt = _http_req("GET", "/v1/quota?include_flags=true")
        assert h_qt["preflight"]["allowed"] is True
        assert "account_plan_flags" in h_qt

        h_chat = _http_req(
            "POST",
            "/v1/chat/completions",
            {
                "model": "gpt-6.3-astra",
                "reasoning_effort": "high",
                "context_window": 500000,
                "project_id": "http-proj",
                "messages": [{"role": "user", "content": "via openai chat"}],
            },
        )
        assert "via openai chat" in h_chat["choices"][0]["message"]["content"]
    finally:
        server.shutdown()
        server.server_close()

    # 3. ACP Adapter with effort, context_window, project_id, and ledger recording.
    auth = AuthManager(alpha_home)
    acp_ledger = AnalyticsLedger(alpha_home)
    adapter = AcpAdapter(
        _make_mock_backend(auth),
        state.make_client(auth),
        default_mode="subagent",
        default_effort="high",
        default_context_window=500000,
        profile_name="alpha",
        ledger=acp_ledger,
        allow_codex_credits=True,
    )
    out_stream = io.StringIO()
    snew = adapter.handle_message(
        {"jsonrpc": "2.0", "id": 10, "method": "session/new", "params": {"project_id": "acp-proj", "effort": "xhigh"}},
        emit_notification=lambda n: out_stream.write(json.dumps(n) + "\n"),
    )
    assert snew is not None
    sid = snew["result"]["sessionId"]
    sprompt = adapter.handle_message(
        {"jsonrpc": "2.0", "id": 11, "method": "session/prompt", "params": {"sessionId": sid, "prompt": "hi acp"}},
        emit_notification=lambda n: out_stream.write(json.dumps(n) + "\n"),
    )
    assert sprompt is not None
    assert sprompt["result"]["stopReason"] == "end_turn"
    assert "hi acp" in out_stream.getvalue()
    acp_summary = acp_ledger.summarize(project="acp-proj")
    assert acp_summary["totals"]["turns"] == 1

    # 4. CLI offline commands: analytics (and alias stats), project list/status.
    rc = cli_main(["--codex-home", str(alpha_home), "analytics", "--since", "24h", "--group-by", "project", "--json"])
    assert rc == 0
    cli_an = json.loads(capsys.readouterr().out)
    assert cli_an["totals"]["turns"] >= 7

    rc2 = cli_main(["--codex-home", str(alpha_home), "stats", "--project", "acp-proj", "--json"])
    assert rc2 == 0
    cli_st = json.loads(capsys.readouterr().out)
    assert cli_st["totals"]["turns"] == 1

    rc3 = cli_main(["--codex-home", str(alpha_home), "project", "list", "--json"])
    assert rc3 == 0
    cli_pl = json.loads(capsys.readouterr().out)
    assert cli_pl["count"] >= 3


# ---------------------------------------------------------------------------
# Review Fix Regressions (#54 Security & #55 Deep Correctness)
# ---------------------------------------------------------------------------


def test_review_security_hardening_regressions(two_profiles_env: dict[str, Path]) -> None:
    alpha_home = two_profiles_env["alpha"]
    # 1. PROJECT_ID_RE rejects traversal dots.
    for bad_id in (".", "..", "-leading", ".hidden", "../escape"):
        with pytest.raises(ValidationError):
            validate_project_id(bad_id)
    assert validate_project_id("alpha.1_2-3") == "alpha.1_2-3"

    # 2. clamp_timeout bounds and rejects bool/non-numeric.
    assert clamp_timeout(86400) == 600.0
    assert clamp_timeout(0.1) == 1.0
    with pytest.raises(ValidationError):
        clamp_timeout("abc")
    with pytest.raises(ValidationError):
        clamp_timeout(True)

    # 3. DESTRUCTIVE_GATED_TOOLS includes dot_project_reset and dot_project_archive.
    assert "dot_project_reset" in DESTRUCTIVE_GATED_TOOLS
    assert "dot_project_archive" in DESTRUCTIVE_GATED_TOOLS

    pctx = resolve_profile(
        codex_home=alpha_home,
        strict_profile_mode=True,
        config_path=two_profiles_env["config"],
    )
    state = _FakeBroadcastAsbState()

    def _bundle_factory(ctx: Any) -> _ProfileClients:
        auth = AuthManager(ctx.codex_home)
        backend = _make_mock_backend(auth, dot_name=f"Dot-{ctx.name}")
        asb = state.make_client(auth)
        ws = DotsWsClient(backend)
        ledger = AnalyticsLedger(ctx.codex_home)
        quota = QuotaInspector(backend, asb, ledger)
        delegates = DelegationManager(backend, asb, ws_client=ws, ledger=ledger, profile_name=ctx.name)
        sessions = ProjectSessionManager(backend, asb, profile_name=ctx.name, ws_client=ws, ledger=ledger, quota=quota)
        return _ProfileClients(
            backend=backend, asb=asb, ws=ws, delegates=delegates, ledger=ledger, quota=quota, sessions=sessions
        )

    # 4. Serve-mode MCP blocks dot_project_reset & dot_project_archive when enable_destructive_tools=False.
    dispatcher = McpDispatcher(pctx, client_factory=_bundle_factory, tool_set="legacy", enable_destructive_tools=False)
    for gated in ("dot_project_reset", "dot_project_archive"):
        resp = dispatcher.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": gated, "arguments": {"project_id": "p1"}},
            }
        )
        assert resp is not None
        assert resp["result"]["isError"] is True
        assert "disabled" in resp["result"]["structuredContent"]["error"].lower()

    # 5. fanout rejects oversized batch (> MAX_FANOUT_TASKS).
    auth = AuthManager(alpha_home)
    smgr = ProjectSessionManager(_make_mock_backend(auth), state.make_client(auth), profile_name="alpha")
    with pytest.raises(ValidationError, match="exceeds maximum"):
        smgr.fanout([{"project_id": f"p{i}", "prompt": "hi"} for i in range(MAX_FANOUT_TASKS + 1)])

    # 6. Analytics: truncates error_code/server_notice to 160 chars, computes cache_hit_rate_pct on real turns only,
    #    and merge_models reads supportedServiceTiers.
    ledger = AnalyticsLedger(alpha_home)
    long_err = "E" * 300
    rec_real = ledger.record_turn(
        profile="alpha",
        plane="subagent",
        project_id="an-test",
        status="completed",
        error_code=long_err,
        server_notice="N" * 300,
        usage={"input_tokens": 1000, "cached_input_tokens": 600, "output_tokens": 100, "total_tokens": 1100},
        estimated_tokens=False,
    )
    assert len(rec_real["error_code"]) == 160
    assert len(rec_real["server_notice"]) == 160
    # Add an estimated Plane 1 turn with 1000 input tokens and 0 cached -> must NOT dilute 60.0% cache hit rate!
    ledger.record_turn(
        profile="alpha",
        plane="room",
        project_id="an-test",
        status="completed",
        usage={"input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": 100, "total_tokens": 1100},
        estimated_tokens=True,
    )
    summ = ledger.summarize(project="an-test")
    assert summ["totals"]["cache_hit_rate_pct"] == pytest.approx(60.0)

    merged = merge_models(state.make_client(auth).list_models(), None)
    astra = next(m for m in merged if m["id"] == "gpt-6.3-astra")
    assert astra["service_tiers"] == ["default", "fast"]

    # 7. HTTP malformed numeric fields & boolean context_window return 400 (never drop connection).
    token = "sec-regress-tok"
    cfg = HttpGatewayConfig(host="127.0.0.1", port=0, principals=parse_token_specs([token]))
    server = create_http_server(dispatcher, cfg)
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    try:
        for path, body in (
            ("/v1/projects/p1/turns", {"prompt": "hi", "timeout": "not-a-number"}),
            ("/v1/projects/p1/turns", {"prompt": "hi", "context_window": True}),
            ("/v1/projects/fanout", {"tasks": [{"project_id": "p1", "prompt": "hi"}], "max_workers": "abc"}),
            (
                "/v1/chat/completions",
                {"model": "gpt-6.3-astra", "context_window": True, "messages": [{"role": "user", "content": "hi"}]},
            ),
            ("/v1/responses", {"model": "gpt-6.3-astra", "context_window": True, "input": "hi"}),
        ):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}",
                data=json.dumps(body).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {token}",
                    "Host": f"127.0.0.1:{port}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                urllib.request.urlopen(req, timeout=5)
            assert exc_info.value.code == 400
    finally:
        server.shutdown()
        server.server_close()

    # 8. Cached _ProfileClients separates allow_cross_profile=False vs True on the same codex_home.
    pctx_locked = resolve_profile(
        codex_home=alpha_home,
        allow_cross_profile=False,
        strict_profile_mode=True,
        config_path=two_profiles_env["config"],
    )
    pctx_open = resolve_profile(
        codex_home=alpha_home,
        allow_cross_profile=True,
        strict_profile_mode=True,
        config_path=two_profiles_env["config"],
    )
    disp_real = McpDispatcher(pctx_open)
    b_locked = disp_real._get_clients(pctx_locked)
    b_open = disp_real._get_clients(pctx_open)
    assert b_locked is not b_open
    disp_real.close()


def test_review_correctness_concurrency_regressions(tmp_path: Path) -> None:
    home_a = _make_auth_home(tmp_path, "alpha")
    home_b = _make_auth_home(tmp_path, "beta")
    auth_a = AuthManager(home_a)

    # 1. Pre-turn Attach error aborts BEFORE calling AddUserMessage (no leaked remote turn).
    add_user_called = [0]

    def _fail_attach_handler(request: httpx.Request) -> httpx.Response:
        env = json.loads(request.content.decode("utf-8"))
        rpc = env.get("method")
        if rpc == RPC_METHODS["PREWARM"]:
            return httpx.Response(200, json={"thread": {"id": "thr-pre-fail"}})
        if rpc == RPC_METHODS["ATTACH"]:
            return httpx.Response(503, json={"code": "unavailable", "message": "attach down"})
        if rpc == RPC_METHODS["ADD_USER_MESSAGE"]:
            add_user_called[0] += 1
            return httpx.Response(200, json={"turn": {"id": "turn-leaked"}})
        return httpx.Response(404)

    asb_fail_attach = AsbClient(auth_a, http_client=httpx.Client(transport=httpx.MockTransport(_fail_attach_handler)))
    with pytest.raises(AsbRpcError):
        asb_fail_attach.run_turn("should not send", ephemeral=False)
    assert add_user_called[0] == 0

    # 2. Mid-stream EOF AFTER emitting partial delta recovers cleanly via ListTurns (completed & failed).
    def _make_midstream_eof_asb(list_turns_status: str) -> AsbClient:
        sent_ev = threading.Event()

        def handler(request: httpx.Request) -> httpx.Response:
            env = json.loads(request.content.decode("utf-8"))
            rpc = env.get("method")
            if rpc == RPC_METHODS["PREWARM"]:
                return httpx.Response(200, json={"thread": {"id": "thr-mid"}})
            if rpc == RPC_METHODS["ADD_USER_MESSAGE"]:
                sent_ev.set()
                return httpx.Response(200, json={"turn": {"id": "turn-mid"}})
            if rpc == RPC_METHODS["ATTACH"]:

                class _PartialStream(httpx.SyncByteStream):
                    def __iter__(self):
                        sent_ev.wait(timeout=2.0)
                        frame = {
                            "result": {
                                "notification": {
                                    "itemAgentMessageDelta": {
                                        "params": {"threadId": "thr-mid", "turnId": "turn-mid", "delta": "PARTIAL_"}
                                    }
                                }
                            }
                        }
                        yield (json.dumps(frame) + "\n").encode("utf-8")

                return httpx.Response(200, stream=_PartialStream(), headers={"content-type": "application/x-ndjson"})
            if rpc == RPC_METHODS["LIST_TURNS"]:
                if list_turns_status == "TURN_STATUS_FAILED":
                    return httpx.Response(
                        200,
                        json={
                            "turns": [
                                {
                                    "id": "turn-mid",
                                    "status": "TURN_STATUS_FAILED",
                                    "error": {
                                        "message": "Usage limit exceeded",
                                        "codexErrorInfo": "usage_limit_exceeded",
                                    },
                                }
                            ]
                        },
                    )
                return httpx.Response(
                    200,
                    json={
                        "turns": [
                            {
                                "id": "turn-mid",
                                "status": "TURN_STATUS_COMPLETED",
                                "items": [{"type": "agentMessage", "text": "PARTIAL_AND_COMPLETE"}],
                            }
                        ]
                    },
                )
            return httpx.Response(404)

        return AsbClient(auth_a, http_client=httpx.Client(transport=httpx.MockTransport(handler)))

    deltas_seen: list[str] = []
    rec_turn = _make_midstream_eof_asb("TURN_STATUS_COMPLETED").run_turn(
        "mid-eof", ephemeral=False, on_delta=deltas_seen.append
    )
    assert rec_turn.status == "completed"
    assert rec_turn.text == "PARTIAL_AND_COMPLETE"
    assert "".join(deltas_seen) == "PARTIAL_AND_COMPLETE"

    with pytest.raises(UsageLimitExceededError):
        _make_midstream_eof_asb("TURN_STATUS_FAILED").run_turn("mid-fail", ephemeral=False)

    # 3. Sessions: room failover does NOT clobber plane="subagent"; ephemeral=True does not overwrite thread_id;
    #    there is no cross-profile failover onto another profile's Codex credits.
    state_a = _FakeBroadcastAsbState()
    asb_a = state_a.make_client(auth_a)
    backend_a = _make_mock_backend(auth_a)
    smgr = ProjectSessionManager(backend_a, asb_a, profile_name="alpha", allow_codex_credits=True)

    # Establish persistent subagent project + stream via on_delta.
    streamed: list[str] = []
    r1 = smgr.run("keep-plane", "turn 1", plane="subagent", on_delta=streamed.append)
    assert streamed and "turn 1" in "".join(streamed)
    orig_tid = r1["thread_id"]

    # Ephemeral turn does NOT overwrite persisted thread_id and archives its remote thread.
    r_eph = smgr.run("keep-plane", "scratch", plane="subagent", ephemeral=True)
    assert r_eph["thread_id"] in state_a.archive_requests
    assert smgr.registry.get("keep-plane")["thread_id"] == orig_tid  # type: ignore[index]

    # A limit that only ended the reading leaves the turn running. The room must not get its prompt too.
    lost = UsageLimitExceededError("limit")
    lost.submission = "started"
    with patch.object(asb_a, "run_turn", side_effect=lost), pytest.raises(UsageLimitExceededError):
        smgr.run("keep-plane", "running turn", plane="subagent", fallback_plane="room")

    # Now exhaust primary -> transient room failover must NOT clobber persisted plane="subagent"!
    state_a.exhausted = True
    r_fb = smgr.run("keep-plane", "fallback turn", plane="subagent", fallback_plane="room")
    assert r_fb["plane"] == "room"
    assert smgr.registry.get("keep-plane")["plane"] == "subagent"  # type: ignore[index]

    # No cross-profile failover: another profile's Codex credits are never a fallback (credits.py).
    auth_b = AuthManager(home_b)
    state_b = _FakeBroadcastAsbState()
    state_b.make_client(auth_b)
    smgr_x = ProjectSessionManager(
        _make_mock_backend(auth_a, usage_exhausted=True), asb_a, profile_name="alpha", allow_codex_credits=True
    )
    with pytest.raises(UsageLimitExceededError):
        smgr_x.run("xprof-fallback", "try gamma", plane="subagent", allow_cross_profile=True)
    assert state_b.prewarm_requests == [] and state_b.add_user_message_requests == []

    # 4. Queued delegation is visible in list_active() with status="queued" and cancellable via cancel_by_request().
    state_q = _FakeBroadcastAsbState()
    state_q.delay_seconds = 0.4
    mgr_q = DelegationManager(
        _make_mock_backend(auth_a), state_q.make_client(auth_a), max_active=1, allow_codex_credits=True
    )
    first_res = mgr_q.delegate("blocker", mode="subagent", wait=False)
    assert first_res["status"] == "running"

    queued_err: list[Exception] = []

    def _run_queued() -> None:
        try:
            mgr_q.delegate("queued-one", mode="subagent", wait=True, request_id="req-cancel-q", queue_timeout=5.0)
        except Exception as exc:
            queued_err.append(exc)

    qt = threading.Thread(target=_run_queued, daemon=True)
    qt.start()
    # Wait briefly until queued record appears in list_active().
    deadline = time.monotonic() + 2.0
    saw_queued = False
    while time.monotonic() < deadline:
        actives = mgr_q.list_active()
        if any(a["status"] == "queued" for a in actives):
            saw_queued = True
            break
        time.sleep(0.01)
    assert saw_queued is True

    cancelled = mgr_q.cancel_by_request("req-cancel-q")
    assert len(cancelled) == 1
    qt.join(timeout=2.0)
    assert queued_err and isinstance(queued_err[0], DelegationError)
    mgr_q.cancel(first_res["id"])


@pytest.mark.parametrize("exhausted", [False, True])
def test_project_checks_a_paused_fallback_only_when_needed(tmp_path, exhausted):
    from dot_bridge.gateway_share import AccountPaused, Shares

    home = _make_auth_home(tmp_path, "member")
    auth = AuthManager(home)
    backend = _make_mock_backend(auth, usage_exhausted=exhausted)
    asb = _FakeBroadcastAsbState().make_client(auth)
    manager = ProjectSessionManager(backend, asb, profile_name="member", allow_codex_credits=True)
    shares = Shares(home)
    shares.pause("member", None, "dot")
    args = ("member", "project", manager.run, "project", "ask")
    if exhausted:
        with pytest.raises(AccountPaused):
            shares.call(*args, plane="subagent", fallback_plane="room")
    else:
        assert shares.call(*args, plane="subagent", fallback_plane="room")["plane"] == "subagent"


@pytest.mark.parametrize("paused", ["dot", "codex", "after-first"])
def test_fanout_admits_each_project_on_its_own_credits(tmp_path, monkeypatch, paused):
    from dot_bridge.gateway_share import Shares

    home = _make_auth_home(tmp_path, "member")
    auth = AuthManager(home)
    manager = ProjectSessionManager(
        _make_mock_backend(auth),
        _FakeBroadcastAsbState().make_client(auth),
        profile_name="member",
        allow_codex_credits=True,
    )
    shares = Shares(home)
    calls = []

    def run(project_id, prompt, **options):
        calls.append(project_id)
        if paused == "after-first":
            shares.pause("member", None, "dot")
        return {"project_id": project_id, "status": "completed"}

    monkeypatch.setattr(manager, "run", run)
    if paused != "after-first":
        shares.pause("member", None, paused)
    tasks = [
        {"project_id": "first", "prompt": "ask"},
        {"project_id": "second", "prompt": "ask", "plane": "room" if paused == "after-first" else "subagent"},
    ]
    batch = shares.call(
        "member", "project", manager.fanout, tasks, default_plane="room", max_workers=1, stagger_jitter_ms=0
    )
    assert calls == (["second"] if paused == "dot" else ["first"])
    assert batch["outcome"] == "partial"
    (refused,) = [row for row in batch["results"] if row["status"] == "failed"]
    assert "paused" in refused["error"] and "resume" in refused["error"]
