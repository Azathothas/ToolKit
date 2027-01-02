# SPDX-License-Identifier: 0BSD
"""Zero-PII local token/quota analytics ledger, unified model discovery, and quota preflight.

Stores append-only turn telemetry at `<codex_home>/.dot_bridge/analytics.jsonl` behind a
dedicated `analytics.lock` (NEVER touches `auth.lock`; mode 0600 on POSIX). Strictly enforces
an allowlisted field set so prompt text, reply text, emails, and tokens are never written.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import atexit
import collections
import datetime as dt
import hashlib
import json
import logging
import math
import os
import re
import secrets
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from pathlib import Path
from typing import TYPE_CHECKING, Any

from filelock import Timeout

from .profile_locks import FileLock
from . import __version__, ledger_sync, network
from .agent_spec import ERROR_CODES
from .credits import workspace_credits, workspace_exhausted, workspace_text
from .errors import (
    FORBIDDEN_MESSAGES,
    GRPC_NAMES,
    AsbRpcError,
    BackendError,
    BridgeError,
    ModelUnavailableError,
    ValidationError,
    redact_text,
)
from .fileio import _chmod_private, _ensure_private_dir, atomic_write_text
from .registry import FAILURES
from .registry import process as bridge_env

if TYPE_CHECKING:
    from .asb import AsbClient
    from .backend import DotsBackendClient

log = logging.getLogger(__name__)

STATE_DIR_NAME = ".dot_bridge"
ANALYTICS_FILENAME = "analytics.jsonl"
ANALYTICS_LOCK_NAME = "analytics.lock"
DEFAULT_QUOTA_CACHE_TTL = 20.0
MAX_LEDGER_TEXT_LEN = 160
MAX_LEDGER_READ_BYTES = 16 * 1024 * 1024  # 16 MiB tail window
MAX_LEDGER_RECORDS = 50_000
LEDGER_ROTATE_BYTES = 32 * 1024 * 1024

ATTEMPT_GROUPS = ("account", "pool", "surface", "client")
ALLOWED_GROUP_BY = frozenset({"model", "project", "profile", "plane", "effort", "day", "host", *ATTEMPT_GROUPS})
SURFACES = frozenset({"responses", "chat", "messages", "mcp", "cli", "room", "probe"})
ATTEMPT_REASONS = frozenset({"primary", "hedge", "failover", "retry", "probe"})

ACQUISITION_TIMINGS = (
    "queue_ms",
    "admission_queue_ms",
    "fork_queue_ms",
    "acquire_ms",
    "fork_ms",
    "verify_ms",
    "attach_ms",
)
TIMINGS = (*ACQUISITION_TIMINGS, "first_event_ms", "first_output_ms", "run_ms", "close_ms")
DIAGNOSTICS = frozenset(
    {
        "error_stage",
        "error_detail",
        "refusal_reason",
        "repeats",
        "fault_code",
        "legacy_upstream",
        "phase",
        "address_family",
        "connect_ms",
        "upstream",
        "retryable",
        "attempts",
        "retry_after_ms",
        "correlation_id",
        "worker",
        "request_kind",
        "remote_thread_created",
        "remote_turn_created",
        "remote_archive",
        "retry_safe",
        "suggested_action",
        *TIMINGS,
    }
)
ALLOWED_LEDGER_FIELDS = DIAGNOSTICS | frozenset(
    {
        "ts",
        "turn_started_at",
        "bridge_version",
        *ATTEMPT_GROUPS,
        "metadata_incomplete",
        "client_scope",
        "logical_request_digest",
        "attempt_digest",
        "reason",
        "winner",
        "probe",
        "response_digest",
        "measured_input_tokens",
        "model_calls",
        "turn_ms",
        "model_ms",
        "usage_known",
        "usage_partial",
        "submission_digest",
        "tier_tokens",
        "peak_input_tokens",
        "helper_diagnostics",
        "member_usage",
        "route",
        "output_tokens_known",
        "prior_attempts",
        "host",
        "host_version",
        "profile",
        "plane",
        "environment",
        "project_id",
        "thread_id",
        "conv",
        "turn_id",
        "model",
        "effort",
        "service_tier",
        "status",
        "error_code",
        "server_notice",
        "is_throttled",
        "failover_from",
        "wall_ms",
        "server_duration_ms",
        "input_tokens",
        "cached_input_tokens",
        "cache_write_tokens",
        "output_tokens",
        "reasoning_tokens",
        "total_tokens",
        "model_context_window",
        "context_utilization_pct",
        "estimated_tokens",
    }
)


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat().replace("+00:00", "Z")


def estimate_tokens(text: str | None) -> int:
    """Conservative char/4 estimate used only for Plane 1 turns where server omits token counts."""
    if not text:
        return 0
    return max(1, (len(text) + 3) // 4)


def _clean_bounded_text(val: Any, *, max_len: int = MAX_LEDGER_TEXT_LEN) -> str | None:
    if not val:
        return None
    cleaned = redact_text(str(val)).strip()
    if not cleaned:
        return None
    if len(cleaned) > max_len:
        return cleaned[: max_len - 3] + "..."
    return cleaned


def _parse_since_ts(since: str | None) -> dt.datetime | None:
    if not since or not since.strip():
        return None
    raw = since.strip()
    # Support relative shorthands like "24h", "7d", "30m".
    if len(raw) >= 2 and raw[:-1].isdigit() and raw[-1].lower() in ("m", "h", "d"):
        amount = int(raw[:-1])
        unit = raw[-1].lower()
        delta = (
            dt.timedelta(minutes=amount)
            if unit == "m"
            else dt.timedelta(hours=amount)
            if unit == "h"
            else dt.timedelta(days=amount)
        )
        return dt.datetime.now(dt.UTC) - delta
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.UTC)
        return parsed.astimezone(dt.UTC)
    except ValueError as exc:
        raise ValidationError(f"Invalid since timestamp or duration: {since!r}") from exc


def _percentile(values: list[int], pct: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return ordered[idx]


# Error envelopes are untrusted. Keep ordinary diagnostic words, discarding quoted
# data, paths, opaque handles and identifier values even when the key is camelCase.
_PRIVATE_DETAIL = re.compile(
    r"""(?ix)https?://\S+|(?<!\S)\S*@\S+|["'][^"']*["']|[\\/]\S+|"""
    r"""\b(?:[a-z_-]*?(?:token|secret|key)|[a-z_-]*?[_-]id|id|bearer|authorization|"""
    r"""(?:thread|turn|request|session|account|user|room|worker|project|workspace|conversation|message|"""
    r"""environment|trace|client|org|dot|aeon)(?:[\s_-]*id)?)"""
    r"""(?:\s*[:=]\s*|\s+)[\w.+/=-]+|"""
    r"""\b(?:thread|turn|msg|req|user|org|acct|session|conv|env|sk|tok|dot)[_-][\w.-]+|"""
    r"""\b[a-f0-9]{8,}\b|\b[\w.-]{24,}|(?<!\S)\S*\d{5,}\S*"""
)


# ModelUnavailableError.reason: a typed code and model names, which the records hold anyway.
_MODEL_DETAIL = re.compile(
    r"modelNotFound(?:: the service refused [a-z0-9][a-z0-9._-]{0,63}"
    r"(?:, the turn asked for [a-z0-9][a-z0-9._-]{0,63})?)?"
)


def safe_detail(value: object) -> str:
    if isinstance(value, str) and _MODEL_DETAIL.fullmatch(value) and redact_text(value) == value:
        return value
    # Remove whole values before clipping. Clipping can hide the delimiter which
    # identifies a secret or leave the start of a hostname in the retained prefix.
    text = redact_text(str(value))
    text = re.sub(r"(?i)(?<!\S)\S*(?:%[a-f0-9]{2}|@)\S*|(?:[\w-]+\.)+[\w-]+\b(?::\d+)?\S*", "<redacted>", text)
    text = re.sub(r"[\[({<][^\])}>]*(?:[\])}>]|$)", "<redacted>", text)
    text = re.sub(r"(?i)\b(?:token|secret|key|password|bearer|id)\s+is\s+\S+", "<redacted>", text)
    text = re.sub(
        r"(?i)\b(?:prompt|input|message_text|response_body|reply|output)\s*[:=].*", "<redacted>", text, flags=re.S
    )
    text = re.sub(r"\b[A-Za-z]+Id\b", "id", text)
    return " ".join(_PRIVATE_DETAIL.sub("<redacted>", text).split())[:300]


# Only diagnostic vocabulary can pass from an upstream exception into local records.
_DIAGNOSTIC_WORDS = frozenset(
    [
        "asb",
        "rpc",
        "http",
        "websocket",
        "upstream",
        "downstream",
        "backend",
        "service",
        "unavailable",
        "failed",
        "failure",
        "internal",
        "timed",
        "out",
        "timeout",
        "deadline",
        "expired",
        "exceeded",
        "waiting",
        "on",
        "external",
        "environment",
        "unavailable",
        "invalid",
        "argument",
        "quota",
        "rate",
        "limit",
        "exceeded",
        "permission",
        "denied",
        "authentication",
        "refused",
        "rejected",
        "busy",
        "aborted",
        "retry",
        "later",
        "resource",
        "exhausted",
        "server",
        "error",
        "gateway",
        "temporary",
        "temporarily",
        "network",
        "transport",
        "connection",
        "connect",
        "reset",
        "closed",
        "disconnected",
        "refused",
        "lost",
        "response",
        "reply",
        "unexpected",
        "eof",
        "end",
        "stream",
        "read",
        "write",
        "send",
        "replica",
        "lag",
        "cluster",
        "overloaded",
        "capacity",
        "worker",
        "fork",
        "seed",
        "attach",
        "resume",
        "prewarm",
        "listturns",
        "readthread",
        "listthreads",
        "addusermessage",
        "updateconfig",
        "session",
        "container",
        "creation",
        "admission",
        "start",
        "turn",
        "thread",
        "found",
        "missing",
        "history",
        "verification",
        "the",
        "a",
        "an",
        "in",
        "is",
        "was",
        "before",
        "after",
        "for",
        "of",
        "to",
        "from",
        "with",
        "no",
        "not",
        "could",
        "be",
        "while",
        "and",
        "by",
        "cancelled",
        "unknown",
        "supported",
        "deleted",
        "archived",
        "expired",
        "unexpected",
        "response",
        "malformed",
        "payload",
        "conflict",
        "unable",
        "complete",
        "request",
        "processing",
        "overloaded",
        "interrupted",
        "errors",
        "status",
        "caas_session_limit_reached",
    ]
)


def upstream_detail(value):
    words = safe_detail(value).split()
    kept = []
    for word in words:
        clean = word.strip(".,:;!?").lower()
        if clean in _DIAGNOSTIC_WORDS:
            kept.append(clean)
        elif not kept or kept[-1] != "<redacted>":
            kept.append("<redacted>")
    return " ".join(kept)[:300]


def worker_label(name: object) -> str:
    if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", name):
        return safe_detail(name)
    return "unknown"


def diagnosis(exc, stage, code, *, attempts=1, retry_after=None):
    """Extract the originating typed error through strategy and batch wrappers."""
    fault = {}
    for _ in range(8):
        details = getattr(exc, "details", {})
        if details.get("fault_code") == "upstream_unreachable":
            fault = {k: details.get(k) for k in ("fault_code", "phase", "address_family", "connect_ms")}
        if isinstance(exc, (AsbRpcError, BackendError)) or not getattr(exc, "__cause__", None):
            break
        exc = exc.__cause__
    upstream = "local"
    if isinstance(exc, AsbRpcError):
        upstream = "asb"
    elif isinstance(exc, BackendError):
        upstream = "websocket" if "websocket" in str(exc).lower() else "backend"
    elif type(exc).__module__.startswith("websockets"):
        upstream = "websocket"
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and 100 <= status <= 599:
        upstream += f" HTTP {status}"
    rpc = str(getattr(exc, "rpc_code", ""))
    if re.fullmatch(r"-?\d{1,6}", rpc) or rpc in GRPC_NAMES[1:]:
        upstream += " RPC " + rpc
    # Local validation messages can contain entire caller-supplied values.
    detail = upstream_detail(exc) if exc and upstream != "local" else safe_detail(getattr(exc, "code", code))
    if code == "cyber_policy" or isinstance(exc, ValidationError):
        detail = safe_detail(code)
    elif isinstance(exc, ModelUnavailableError):
        detail = safe_detail(exc.reason)
    data = dict(error_stage=stage, upstream=upstream, attempts=attempts)
    if detail and detail != "<redacted>":
        data["error_detail"] = detail
    if code == "orbit_daily_limit":
        data["source"] = "server_notice"
    elif code == "dot_worker_limit":
        from .dot_limits import retry_fields

        data.update(retry_fields(exc))
    retry = retry_after if retry_after is not None else getattr(exc, "retry_after", None)
    if isinstance(retry, (int, float)) and math.isfinite(retry) and retry >= 0:
        data["retry_after_ms"] = math.ceil(min(retry, 86400) * 1000)
    if fault:
        data.update(fault, upstream="network", legacy_upstream=upstream)
    return data


def action_for(data):
    code = data.get("error_code")
    if code == "cyber_policy":
        from .errors import PolicyRefusal

        return PolicyRefusal.message
    if data.get("remote_archive") == "failed":
        return "Retry worker_close to confirm cleanup before resubmitting."
    if data.get("remote_archive") == "unknown" or (
        "remote_turn_created" in data and data["remote_turn_created"] is None
    ):
        return "Reconcile remote work and cleanup before resubmitting."
    if data.get("error_stage") == "close":
        return "Check worker_list and retry worker_close once the worker is idle."
    if code == "model_unavailable":
        return "Choose another model from bridge_capabilities."
    if code == "worker_lost":
        return "Close the worker and spawn again after checking the original failure."
    if code in ("auth_error", "reauth_required", "forbidden", "edge_blocked"):
        return "Check profile access and connectivity."
    if code == "cloud_env_busy":
        return "Wait for the managed slot and observe the retry delay."
    if data.get("fault_code") == "upstream_unreachable" or (
        code == "turn_timeout" and data.get("remote_turn_created") is False
    ):
        return "Worker start failed before admission. Check both families with dot_bridge doctor --network."
    if code == "turn_timeout":
        return "Call worker_result to check for a draft. Follow next_call before sending more work."
    if data.get("error_stage") == "validation":
        return "Correct the tool arguments and retry."
    if data.get("error_stage") == "queue":
        return "Check active workers and retry after capacity frees up."
    if data.get("retry_safe") and data.get("retryable"):
        if (data.get("next_call") or {}).get("tool") == "worker_send":
            return (
                "Repeat worker_send after the retry delay. "
                "Reuse the same request_key only when request_key_reusable is true."
            )
        return "Call worker_close, then repeat worker_spawn after the retry delay."
    if data.get("error_stage") in ("acquire", "fork", "verify"):
        return "Check fork sources with bridge_capabilities and verify cleanup."
    return "Inspect worker_result before sending more work."


def start_failure_advisory(home):
    """Count the most recent consecutive worker starts that failed at the same network phase."""
    records = AnalyticsLedger(home).read_records(max_bytes=1 << 20, max_records=512)
    phase = first = None
    count = 0
    for record in reversed(records):
        if (
            record.get("plane") not in ("agent", "dot_worker")
            or record.get("probe")
            or record.get("status") == "started"
        ):
            continue
        for item in reversed(record.get("helper_diagnostics") or [record]):
            if not isinstance(item, dict):
                continue
            current = item.get("phase")
            if (
                item.get("remote_turn_created") is not False
                or item.get("upstream") != "network"
                or current not in ("connect", "tls", "headers", "first_event")
                or phase not in (None, current)
            ):
                return dict(phase=phase, count=count, first_seen=first) if count >= 3 else None
            count += 1
            phase, first = current, record.get("ts")
    return dict(phase=phase, count=count, first_seen=first) if count >= 3 else None


def failure_summary(records):
    stages = collections.Counter()
    causes = collections.Counter()
    for record in records:
        if record.get("probe") or record.get("winner") is False:
            continue
        helpers = record.get("helper_diagnostics")
        failures = (
            [h for h in helpers[:8] if isinstance(h, dict) and h.get("error_stage")]
            if isinstance(helpers, list)
            else []
        )
        if (record.get("error_stage") or record.get("status") in ("failed", "error", "timeout", "refused")) and (
            not failures or all(h.get("correlation_id") != record.get("correlation_id") for h in failures)
        ):
            failures.append(record)
        attempts = helpers if isinstance(helpers, list) else [record]
        for helper in attempts[:8]:
            if isinstance(helper, dict) and isinstance(helper.get("prior_attempts"), list):
                failures.extend(a for a in helper["prior_attempts"][:2] if isinstance(a, dict))
        for item in failures:
            stage = safe_detail(item.get("error_stage") or "unknown")[:32]
            raw_code = item.get("error_code")
            code = (
                raw_code
                if isinstance(raw_code, str) and raw_code in ERROR_CODES
                else safe_detail(raw_code or "unknown")[:64]
            )
            if code in ("dot_worker_limit", "orbit_daily_limit", "usage_limit_exceeded", "out_of_workspace_credits"):
                if stage == "unknown":
                    stage = "limit"
                upstream = "Codex" if code in ("usage_limit_exceeded", "out_of_workspace_credits") else "Dot"
            else:
                upstream = safe_detail(item.get("upstream") or "unknown")[:64]
            detail = item.get("error_detail")
            cause = safe_detail(detail) if detail and detail != code else code
            stages[stage] += refusal_count(item)
            action = ERROR_CODES.get(code)
            if code == "turn_timeout" and item.get("remote_turn_created") is False:
                action = action_for(item)
            causes[(stage, code, upstream, cause, action)] += refusal_count(item)
    return {
        "by_stage": dict(stages),
        "top_causes": [
            dict(stage=stage, error_code=code, upstream=upstream, cause=cause, count=n, suggested_action=action)
            for (stage, code, upstream, cause, action), n in causes.most_common(10)
        ],
    }


def refusal_reason(exc) -> str:
    """The bridge function that refused. A code such as validation_error covers many different checks."""
    reason = "unknown"
    frame = exc.__traceback__
    while frame:
        module = frame.tb_frame.f_globals.get("__name__", "")
        if module.startswith("dot_bridge."):
            reason = f"{module.removeprefix('dot_bridge.')}.{frame.tb_frame.f_code.co_name}"
        frame = frame.tb_next
    return reason


REFUSAL_WINDOW_S = 60
_refusals: dict[tuple, dict[str, Any]] = {}
_refusals_lock = threading.Lock()


def _write_refusal(entry):
    profile, code, data = entry["profile"], entry["code"], entry["data"]
    try:
        AnalyticsLedger(profile.codex_home).record_turn(
            profile=profile.name, plane="agent", status="refused", error_code=code, diagnostics=data
        )
    except Exception:
        log.warning("Could not record tool refusal correlation_id=%s", data["correlation_id"])


def refusal_count(record) -> int:
    """A row can stand for several identical refusals."""
    repeats = record.get("repeats")
    return repeats if type(repeats) is int and repeats > 0 else 1


def flush_refusals(*, now=None):
    """Write the repeats of each refusal whose window ended as one row. Without `now`, write all of them."""
    with _refusals_lock:
        ended = [key for key, entry in _refusals.items() if now is None or now >= entry["until"]]
        rows = [_refusals.pop(key) for key in ended]
    for entry in rows:
        if entry["repeats"]:
            entry["data"] = dict(entry["data"], repeats=entry["repeats"])
            entry["context"].run(_write_refusal, entry)


atexit.register(flush_refusals)


def record_refusal(profile, tool, arguments, exc):
    if tool not in (
        "worker_spawn",
        "worker_send",
        "worker_close",
        "worker_wait",
        "worker_result",
        "worker_adopt",
        "bridge_capabilities",
        "worker_list",
    ):
        return {}
    args = arguments if isinstance(arguments, dict) else {}
    kind = "interrupt" if tool == "worker_send" and args.get("interrupt") is True else tool.partition("_")[2]
    stage = "validation" if isinstance(exc, ValidationError) else "queue"
    if tool == "worker_close" and stage != "validation":
        stage = "close"
    now = time.monotonic()
    flush_refusals(now=now)
    # A client that repeats a refused call in a loop gets one row at first and one row for each window.
    member = worker_label(args.get("name"))
    reason = refusal_reason(exc)
    same = (str(profile.codex_home), profile.name, current_client(), kind, member, exc.code, reason, str(exc))
    with _refusals_lock:
        if known := _refusals.get(same):
            known["repeats"] += 1
            return {key: known["data"][key] for key in ("correlation_id", "error_stage")}
    data = diagnosis(exc, stage, exc.code, attempts=0)
    data.update(
        worker=worker_label(args.get("name")),
        request_kind=kind,
        correlation_id=secrets.token_hex(12),
        retryable=False,
        error_code=exc.code,
        refusal_reason=reason,
    )
    data["suggested_action"] = action_for(data)
    entry = dict(profile=profile, code=exc.code, data=data, repeats=0, until=now + REFUSAL_WINDOW_S)
    # A later call of another client can write the repeats.
    entry["context"] = copy_context()
    with _refusals_lock:
        _refusals[same] = entry
    _write_refusal(entry)
    return {"correlation_id": data["correlation_id"], "error_stage": data["error_stage"]}


def _ledger_diagnostic(item, *, emit=True):
    fields = {key: item[key] for key in DIAGNOSTICS if key in item}
    for key in TIMINGS:
        if key in fields and (type(fields[key]) is not int or fields[key] < 0):
            fields.pop(key)
    if "worker" in fields:
        fields["worker"] = worker_label(fields["worker"])
    for key in ("error_detail", "upstream"):
        if key in fields:
            fields[key] = safe_detail(fields[key])
    if fields.get("error_detail") == "<redacted>":
        fields.pop("error_detail")
    if "refusal_reason" in fields and not re.fullmatch(r"[\w.<>]{1,120}", str(fields["refusal_reason"])):
        fields.pop("refusal_reason")
    if "suggested_action" in fields:
        fields["suggested_action"] = action_for(item)
    if item.get("prior_attempts"):
        fields["prior_attempts"] = [
            {**_ledger_diagnostic(a), "error_code": _clean_bounded_text(a.get("error_code"))}
            for a in item["prior_attempts"][:2]
        ]
    if emit and fields.get("error_stage"):
        refusal = fields.get("error_stage") == "validation"
        log.log(
            # The row for the repeats of a refusal has the count. Its line was written for the first one.
            logging.DEBUG if refusal or item.get("repeats") else logging.WARNING,
            "worker %s correlation_id=%s stage=%s code=%s upstream=%s detail=%s reason=%s",
            "refusal" if refusal else "failure",
            fields.get("correlation_id"),
            fields["error_stage"],
            item.get("error_code"),
            fields.get("upstream"),
            fields.get("error_detail"),
            fields.get("refusal_reason"),
        )
    return fields


HASH_NAMESPACE = b"dot_bridge.usage.v1\x00"


def hash_id(value: Any) -> str:
    """Stable one-way key for an identifier. Empty for a missing one, unchanged for a key from the ledger."""
    if value is None or value == "":
        return ""
    if isinstance(value, str) and re.fullmatch("[0-9a-f]{16}", value):
        return value
    return hashlib.sha256(HASH_NAMESPACE + str(value).encode("utf-8", "replace")).hexdigest()[:16]


def response_digest(value: str) -> str:
    """Join only within the same home and profile. Never store the wire identifier."""
    return hashlib.sha256(b"dot_bridge.response.v1\0" + value.encode()).hexdigest() if value else ""


def _repair_ledger_tail(fd: int, size: int | None) -> None:
    """Under the writer lock, keep a complete last object or discard a torn append."""
    if size:
        # The lock normally keeps the observed end stable. Reading two bytes
        # checks both the newline and EOF, including after an external edit.
        if hasattr(os, "pread"):
            tail = os.pread(fd, 2, size - 1)
        else:
            os.lseek(fd, size - 1, os.SEEK_SET)
            tail = os.read(fd, 2)
        if tail == b"\n":
            return
    end = os.lseek(fd, 0, os.SEEK_END)
    if not end:
        return
    os.lseek(fd, -1, os.SEEK_END)
    if os.read(fd, 1) == b"\n":
        return
    start = end
    while start:
        size = min(start, 8192)
        start -= size
        os.lseek(fd, start, os.SEEK_SET)
        offset = os.read(fd, size).rfind(b"\n")
        if offset >= 0:
            start += offset + 1
            break
    if end - start <= MAX_LEDGER_READ_BYTES:
        os.lseek(fd, start, os.SEEK_SET)
        try:
            complete = isinstance(json.loads(os.read(fd, end - start)), dict)
        except (ValueError, RecursionError):
            complete = False
        if not complete:
            os.ftruncate(fd, start)
            return
    if os.write(fd, b"\n") != 1:
        raise OSError("Could not terminate analytics record")


def _digest(kind: str, value: str) -> str:
    return hashlib.sha256(f"dot_bridge.{kind}.v1\0{value}".encode()).hexdigest() if value else ""


def client_scope(home: Path) -> str:
    """Join across ledgers without writing the client's home path."""
    return _digest("client-home", os.path.normcase(str(Path(home).expanduser().resolve())))


def client_family(name: object) -> str:
    """Only exact product names select a family. Never persist a raw client label."""
    if not isinstance(name, str):
        return "unknown"
    name = name.strip().casefold()
    if name in {"codex", "codex_cli_rs", "codex-cli", "codex_cli", "codex desktop", "codex_desktop", "codex_vscode"}:
        return "codex"
    if name in {"claude", "claude-code", "claude code", "claude-cli", "claude_code", "claude desktop"}:
        return "claude"
    if name in {"dot_bridge", "dot-bridge"}:
        return "dot_bridge"
    return "unknown"


_client = ContextVar("dot_bridge_client", default=None)


# The gateway conversation of the request in progress, as the access log names it.
_conversation = ContextVar("dot_bridge_conversation", default=None)


def current_conversation() -> str | None:
    return _conversation.get()


def set_conversation(conv: str | None) -> None:
    """Name the conversation for the rest of the enclosing client_context."""
    _conversation.set(conv)


def current_client() -> str:
    return _client.get() or "unknown"


@contextmanager
def client_context(name: object):
    token = _client.set(client_family(name))
    # A kept-alive connection serves several conversations on one thread.
    conversation = _conversation.set(None)
    try:
        yield
    finally:
        _conversation.reset(conversation)
        _client.reset(token)


def _normalize_record(obj):
    # Normalize historical refusals too, without rewriting the ledger.
    if obj.get("error_code") == "unsupported_effort":
        obj["status"] = "refused"
    if obj.get("status") == "refused":
        obj.pop("effort", None)
    # Legacy gateways substituted profile names for verified accounts.
    if obj.get("account") == _digest("account", obj.get("profile") or "default"):
        obj["account"] = ""
    obj["client"] = client_family(obj.get("client"))


def _ledger_identity(row):
    # Old rows without an attempt are the implicit primary. Include the home-local
    # profile and account so that member leases can reuse e.g. "primary".
    profile = str(row.get("profile") or "")
    logical = row.get("logical_request_digest")
    attempt = row.get("attempt_digest")
    if isinstance(logical, str) and logical and isinstance(attempt, str) and attempt:
        return (
            profile,
            str(row.get("account") or ""),
            str(row.get("pool") or ""),
            str(row.get("client_scope") or ""),
            bool(row.get("probe")),
            logical,
            attempt,
        )
    for kind in ("response_digest", "submission_digest"):
        digest = row.get(kind)
        if isinstance(digest, str) and digest.strip():
            logical = digest if kind == "response_digest" else _digest("submission", digest)
            return profile, "", "", "", False, logical, _digest("attempt", "primary")
    return None


def _resolve_attempts(ring, scope, with_turn_starts):
    # Resolve persisted events once, before stats or a rollout join can consume them.
    # An exchange can have multiple attempts. Each has one immutable terminal.
    seen = {}
    starts = {}
    rows = []
    for row in ring:
        key = _ledger_identity(row)
        if key is None:
            rows.append(row)
            continue
        if with_turn_starts and row.get("status") == "started":
            starts.setdefault(key, row.get("ts"))
        prior = seen.get(key)
        if prior is None:
            seen[key] = row
        elif row.get("status") == "started":
            continue
        elif prior.get("status") == "started":
            seen[key] = row
        else:
            # Preserve the first terminal. A repeated write can change only its append time.
            if prior == row or {**prior, "ts": row.get("ts")} == row:
                scope["duplicate_terminals"] += 1
            else:
                scope["conflicting_terminals"] += 1
            continue
        rows.append(row)
    rows = [row for row in rows if row.get("status") != "started" or seen.get(_ledger_identity(row), row) is row]
    if starts:
        for row in rows:
            if row.get("status") != "started" and (started := starts.get(_ledger_identity(row))):
                row["turn_started_at"] = started
    return rows


def _resolve_winners(rows, scope):
    # A crashed loser can leave "started" behind, or two independent
    # writers can claim selection. Account for all the work, but expose
    # only the first selected terminal to stats and rollout matching.
    winners = {}
    for row in rows:
        if row.get("winner") is not True or not row.get("logical_request_digest"):
            continue
        key = _ledger_identity(row)
        if not key:
            continue
        scope_key = key[:-1]
        prior = winners.get(scope_key)
        if prior is None:
            winners[scope_key] = row
        elif prior.get("status") == "started" and row.get("status") != "started":
            prior["winner"] = False
            winners[scope_key] = row
        else:
            row["winner"] = False
            if row.get("status") != "started":
                scope["conflicting_winners"] += 1


def _member_record(item):
    """Keep only grouping fields and bounded counters. Never persist worker prompts or names."""
    sample = item.get("usage") or {}
    known = not sample.get("usage_unknown") and any(
        type(sample.get(k)) is int and sample[k] >= 0 for k in ("input_tokens", "output_tokens", "total_tokens")
    )

    def count(value):
        return value if type(value) is int and value >= 0 else None

    record = {
        "usage_known": known,
        "usage_partial": bool(item.get("usage_partial")),
        "wall_ms": count(item.get("wall_ms")),
        "model_calls": count(item.get("model_calls")),
        "status": _clean_bounded_text(item.get("status")),
    }
    if item.get("error_code") == "cyber_policy":
        record["error_code"] = "cyber_policy"
    if item.get("route") in ("dot_worker", "dot_worker_shared", "dot_coordinator", "codex_subagent"):
        record["route"] = item["route"]
    for axis in ("model", "effort"):
        record[axis] = _clean_bounded_text(item.get(axis))
        record[axis + "_source"] = "confirmed" if item.get(axis + "_source") == "confirmed" else "requested"
    for field in (
        "input_tokens",
        "output_tokens",
        "cached_input_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
        "total_tokens",
    ):
        record[field] = count(sample.get(field)) if known else None
    if known and record["total_tokens"] is None:
        record["total_tokens"] = (record["input_tokens"] or 0) + (record["output_tokens"] or 0)
    if record["cached_input_tokens"] is not None:
        record["measured_input_tokens"] = count(
            sample.get("cache_input_tokens", sample.get("measured_input_tokens", record["input_tokens"]))
        )
    return record


def ledger_metadata(handle):
    """Identity, size and modification times of an open ledger file."""
    stat = os.fstat(handle.fileno())
    if os.name == "nt":
        # Python 3.13 exposes the creation time as st_ctime on Windows.
        import ctypes
        import msvcrt
        from ctypes import wintypes

        class FileBasicInfo(ctypes.Structure):
            _fields_ = [(field, ctypes.c_longlong) for field in ("created", "accessed", "written", "changed")]
            _fields_ += [("attributes", wintypes.DWORD)]

        info = FileBasicInfo()
        native = wintypes.HANDLE(msvcrt.get_osfhandle(handle.fileno()))
        ok = ctypes.windll.kernel32.GetFileInformationByHandleEx(native, 0, ctypes.byref(info), ctypes.sizeof(info))
        # FILETIME counts 100 ns intervals from 1601. Compare both systems in Unix nanoseconds.
        changed = (info.changed - 116_444_736_000_000_000) * 100 if ok and info.changed else 0
    else:
        changed = stat.st_ctime_ns
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, changed


def recent_change(changed):
    # A second write can share the change time of a just-closed file. Cover even
    # two-second filesystem ticks. A future timestamp is also ambiguous.
    return time.time_ns() - changed < 2_000_000_000


def segment_digest(handle, skip=0):
    """Check the indexed bytes without decoding rows or retaining their contents."""
    handle.seek(max(0, skip - 1))
    try:
        return hashlib.file_digest(handle, "sha256").digest()
    finally:
        handle.seek(0)


def _save_window(path, identity, proof, newest, malformed):
    try:
        fields = f"{identity}|{proof}|{newest}|{malformed}"
        checksum = hashlib.sha256(fields.encode("ascii")).hexdigest()
        atomic_write_text(path, f"{fields}|{checksum}", private=True)
    except OSError:
        pass


def _read_window(bounds, identity):
    """Verified timestamp bound and malformed count for this file identity."""
    try:
        fields, checksum = bounds.read_text(encoding="ascii").rsplit("|", 1)
        if hashlib.sha256(fields.encode("ascii")).hexdigest() != checksum:
            return None
        saved, proof, latest, malformed = fields.rsplit("|", 3)
        if saved == identity:
            return proof, float(latest), int(malformed)
    except (ValueError, OSError):
        pass
    return None


def _outside_window(handle, bounds, identity, recent, cutoff, known):
    """Return the damaged line count if the entire segment can be skipped."""
    proof, latest, count = known
    if latest < cutoff.timestamp():
        if proof == "-":
            return count
        try:
            if segment_digest(handle).hex() == proof:
                if not recent:
                    _save_window(bounds, identity, "-", latest, count)
                return count
        except OSError:
            pass
    return None


class AnalyticsLedger:
    """Per-profile locked append-only zero-PII JSONL analytics store."""

    def __init__(self, codex_home: Path) -> None:
        self.codex_home = codex_home.expanduser().resolve()
        self.state_dir = self.codex_home / STATE_DIR_NAME
        self.host = self.host_version = None
        self.ledger_path = self.state_dir / ANALYTICS_FILENAME
        self.lock_path = self.state_dir / ANALYTICS_LOCK_NAME
        self._writer = threading.Lock()
        self._append_file_lock = None
        self._writer_pid = None

    def record_turn(
        self,
        *,
        profile: str,
        plane: str,
        status: str,
        project_id: str | None = None,
        thread_id: str | None = None,
        conv: str | None = None,
        turn_id: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        service_tier: str | None = None,
        error_code: str | None = None,
        server_notice: str | None = None,
        is_throttled: bool = False,
        failover_from: str | None = None,
        wall_ms: int = 0,
        server_duration_ms: int | None = None,
        usage: dict[str, Any] | None = None,
        member_usage: list[dict] | None = None,
        route: str | None = None,
        estimated_tokens: bool = False,
        ts: str | None = None,
        environment: str | None = None,
        diagnostics: dict | None = None,
        response_id: str | None = None,
        submission_id: str | None = None,
        model_calls: int | None = None,
        turn_ms: int | None = None,
        model_ms: list[int] | None = None,
        account: str | None = None,
        pool: str | None = None,
        surface: str | None = None,
        client: str | None = None,
        client_home: Path | None = None,
        logical_request_id: str | None = None,
        attempt_id: str | None = None,
        reason: str = "primary",
        winner: bool = True,
        probe: bool = False,
        metadata_incomplete: bool = False,
        first_output_ms: int | None = None,
        first_event_ms: int | None = None,
        turn_started: float | None = None,
        quota_log=None,
    ) -> dict[str, Any]:
        """Append one zero-PII telemetry record to analytics.jsonl."""
        if error_code == "unsupported_effort":
            status = "refused"
        if status == "refused":
            effort = None
        conv = conv or current_conversation()
        u = usage or {}
        raw_input = u.get("input_tokens") if u.get("input_tokens") is not None else u.get("prompt_tokens")
        inp = int(raw_input or 0)
        cached = u.get("cached_input_tokens")
        measured = u.get("cache_input_tokens", u.get("measured_input_tokens", inp))
        if estimated_tokens or type(measured) is not int or not 0 < measured <= inp or cached is None:
            measured, cached = 0, None
        else:
            cached = max(0, min(measured, int(cached)))
        cache_write = int(u.get("cache_write_tokens") or 0)
        out = int(u.get("output_tokens") or u.get("completion_tokens") or 0)
        reasoning = u.get("reasoning_tokens")
        total = int(u.get("total_tokens") or (inp + out))
        mcw_raw = u.get("model_context_window")
        mcw = int(mcw_raw) if isinstance(mcw_raw, (int, float)) and mcw_raw > 0 else None
        util_raw = u.get("context_utilization_pct")
        util: float | None = None
        if isinstance(util_raw, (int, float)):
            util = round(float(util_raw), 2)
        elif mcw and inp > 0:
            util = round((inp / mcw) * 100.0, 2)

        if surface is None:
            if submission_id or plane == "agent":
                surface = "mcp"
            elif plane == "room":
                surface = "room"
            elif response_id:
                surface = "chat" if response_id.startswith("chatcmpl-") else "responses"
            else:
                surface = "cli"
        probe = bool(probe or surface == "probe" or reason == "probe")
        logical = response_digest(logical_request_id or response_id or "")
        if not logical and submission_id:
            logical = _digest("submission", response_digest(submission_id))
        if not logical:
            # Preserve distinct unkeyed legacy writes.
            logical = _digest("request", attempt_id or secrets.token_hex(16))
        raw_entry: dict[str, Any] = {
            "account": _digest("account", account) if account and account != profile else "",
            "client_scope": client_scope(client_home) if client_home else "",
            "client": client_family(client if client is not None else _client.get() or self.host),
            "pool": _digest("pool", pool or ""),
            "surface": "probe" if probe else surface if surface in SURFACES else "unknown",
            "logical_request_digest": logical,
            "attempt_digest": _digest("attempt", attempt_id or "primary"),
            "reason": "probe" if probe else reason if reason in ATTEMPT_REASONS else "unknown",
            "winner": bool(winner and not probe),
            "probe": probe,
            "ts": ts or _utc_now_iso(),
            "bridge_version": __version__,
            "host": client_family(self.host) if self.host else None,
            "host_version": self.host_version
            if isinstance(self.host_version, str)
            and re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,5}){1,3}", self.host_version)
            else None,
            "profile": redact_text(str(profile or "default")),
            "plane": str(plane or "unknown"),
            # A worker's environment mode (none, managed, pc_readonly); never an environment id.
            "environment": environment if environment in ("none", "managed", "pc_readonly") else None,
            "project_id": str(project_id) if project_id else None,
            # Short one-way hashes. They join rows of one thread without naming it.
            "thread_id": hash_id(thread_id) or None,
            # The conversation hash of the gateway access log. Never the client's own id.
            "conv": conv if isinstance(conv, str) and re.fullmatch(r"[0-9a-f]{12}", conv) else None,
            "turn_id": hash_id(turn_id) or None,
            "model": str(model) if model else None,
            "effort": str(effort) if effort else None,
            "service_tier": str(service_tier) if service_tier else None,
            "status": str(status or "unknown"),
            "error_code": _clean_bounded_text(error_code),
            "server_notice": _clean_bounded_text(server_notice),
            "is_throttled": bool(is_throttled),
            "failover_from": _clean_bounded_text(failover_from),
            "wall_ms": max(0, int(wall_ms)),
            "server_duration_ms": int(server_duration_ms) if server_duration_ms is not None else None,
            "input_tokens": max(0, inp) if raw_input is not None else None,
            "cached_input_tokens": cached,
            "measured_input_tokens": measured,
            "usage_known": bool(u) and not u.get("usage_unknown") and not (status == "tool_pause" and not total),
            "model_calls": model_calls if model_calls is not None else u.get("model_calls"),
            "model_ms": model_ms or [],
            "turn_ms": turn_ms,
            "response_digest": response_digest(response_id or ""),
            "submission_digest": response_digest(submission_id or ""),
            "usage_partial": bool(u.get("usage_partial")),
            "cache_write_tokens": max(0, cache_write),
            "output_tokens": max(0, out),
            "reasoning_tokens": max(0, reasoning) if type(reasoning) is int else None,
            "total_tokens": max(0, total),
            "model_context_window": mcw,
            "context_utilization_pct": util,
            "estimated_tokens": bool(estimated_tokens),
        }
        from .pricing import merge_buckets

        if type(peak := u.get("peak_input_tokens")) is int and peak >= 0:
            raw_entry["peak_input_tokens"] = peak
        if raw_entry["usage_known"]:
            merge_buckets(raw_entry, [u])
        if route in ("dot_worker", "dot_worker_shared", "dot_coordinator", "codex_subagent"):
            raw_entry["route"] = route
        if raw_input is not None and out == 0:
            # Older single-turn records used zero for both a missing count and a reported zero.
            raw_entry["output_tokens_known"] = (
                u.get("output_tokens") is not None or u.get("completion_tokens") is not None
            )
        if turn_started is not None:
            raw_entry["turn_started_at"] = dt.datetime.fromtimestamp(turn_started, dt.UTC).isoformat()
        if member_usage:
            raw_entry["member_usage"] = [_member_record(item) for item in member_usage[:4]]
        if not raw_entry["usage_known"]:
            raw_entry["cached_input_tokens"] = None
            raw_entry["measured_input_tokens"] = 0
            for key in ("input_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens", "total_tokens"):
                raw_entry[key] = None
        if metadata_incomplete:
            raw_entry["metadata_incomplete"] = True
        if diagnostics:
            helpers = diagnostics.get("helper_diagnostics")
            if helpers:
                raw_entry["helper_diagnostics"] = [
                    {**_ledger_diagnostic(h), "error_code": _clean_bounded_text(h.get("error_code"))}
                    for h in helpers[:8]
                ]
                raw_entry.update(
                    _ledger_diagnostic(
                        diagnostics,
                        emit=all(h.get("correlation_id") != diagnostics.get("correlation_id") for h in helpers),
                    )
                )
            else:
                raw_entry.update(_ledger_diagnostic(diagnostics))
        for key, value in (("first_event_ms", first_event_ms), ("first_output_ms", first_output_ms)):
            diagnostic = raw_entry.pop(key, None)
            if value is None:
                value = diagnostic
            if type(value) is int and value >= 0:
                raw_entry[key] = value
        if error_code == "orbit_daily_limit":
            raw_entry["server_notice"] = server_notice = error_code
        if error_code == "dot_worker_limit" or server_notice == "orbit_daily_limit":
            raw_entry["error_detail"] = "dot_worker_limit" if error_code == "dot_worker_limit" else server_notice
        # Strict allowlist filter guarantees zero prompt/reply/PII leakage.
        entry = {k: v for k, v in raw_entry.items() if k in ALLOWED_LEDGER_FIELDS}
        if entry.get("environment") is None:
            entry.pop("environment", None)
        if entry.get("conv") is None:
            entry.pop("conv", None)

        _ensure_private_dir(self.state_dir)
        line_bytes = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            with self._append_lock():
                self._append(line_bytes)
        except Timeout:
            # A stalled writer retains exclusive ownership of rollover. Publish a separate immutable segment.
            name = f"analytics.pending-{time.time_ns()}-{secrets.token_hex(12)}.jsonl"
            atomic_write_text(self.state_dir / name, line_bytes.decode("utf8"), private=True)
        self._quota_warning(entry, quota_log)
        return entry

    @contextmanager
    def _append_lock(self):
        # Wake other threads using this ledger as soon as the append finishes. Only one polls the filesystem.
        deadline = time.monotonic() + 0.1
        if not self._writer.acquire(timeout=0.1):
            raise Timeout(str(self.lock_path))
        try:
            # FileLock instances belong to their creating process. The local writer serializes reuse.
            pid = os.getpid()
            if self._writer_pid != pid:
                self._append_file_lock = FileLock(str(self.lock_path), thread_local=False)
                self._writer_pid = pid
            lock = self._append_file_lock
            try:
                with lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
                    yield
            except BaseException:
                if lock.is_locked:
                    # A failed release must not let the next writer inherit a recursive hold.
                    self._append_file_lock = self._writer_pid = None
                    lock.release(force=True)
                raise
        finally:
            self._writer.release()

    def _append(self, line_bytes):
        try:
            size = self.ledger_path.stat().st_size
        except FileNotFoundError:
            size = None
        if size is not None and size >= LEDGER_ROTATE_BYTES:
            # Writers hold the same lock across rollover and append. Never reuse a segment.
            segments = self._segments()
            serial = int(segments[-1].stem.split(".")[-1]) + 1 if segments else 1
            try:
                self.ledger_path.rename(self.state_dir / f"analytics.{serial:012d}.jsonl")
            except PermissionError:
                # Windows readers can hold the file open. Retry on the next append.
                log.debug("Postponing analytics rotation while file is open")
            else:
                size = None
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        path = str(self.ledger_path)
        fd = os.open(path, flags, 0o600)
        try:
            _repair_ledger_tail(fd, size)
            pending = line_bytes
            while True:
                written = os.write(fd, pending)
                if written == len(pending):
                    break
                if written <= 0:
                    raise OSError("Short analytics write")
                pending = memoryview(pending)[written:]
            ledger_sync.sync(fd, path)
        finally:
            os.close(fd)
        if size is None:
            _chmod_private(self.ledger_path)

    def _quota_warning(self, entry, quota_log):
        from .dot_limits import warn_after_turn

        try:
            warn_after_turn(self.codex_home, entry, quota_log)
        except Exception:
            log.debug("Could not update Dot quota warnings", exc_info=True)

    def _segments(self):
        if not self.state_dir.exists():
            return []
        return sorted(p for p in self.state_dir.iterdir() if re.fullmatch(r"analytics\.\d{12}\.jsonl", p.name))

    def _paths(self):
        """Read order across retained segments, the active file and deferred appends."""
        segments = self._segments()
        paths = segments + ([self.ledger_path] if self.ledger_path.exists() else [])
        overflow = sorted(
            p
            for p in self.state_dir.glob("analytics.pending-*.jsonl")
            if re.fullmatch(r"analytics[.]pending-[0-9]+-[0-9a-f]{24}[.]jsonl", p.name) and not p.is_symlink()
        )
        if overflow:
            paths = sorted(paths + overflow, key=lambda path: path.stat().st_mtime_ns)
        return segments, paths

    def _records(self, scope, max_bytes, cutoff):
        """Stream immutable segments oldest first, applying an optional byte budget across files."""
        segments, paths = self._paths()
        scope["segments"] = len(paths)
        skip = max(0, sum(p.stat().st_size for p in paths) - max_bytes) if max_bytes else 0
        scope["truncated_bytes"] = bool(skip)
        closed = set(segments)
        for path in paths:
            try:
                with path.open("rb") as handle:
                    bounds = None
                    digest = None
                    if path in closed and not max_bytes:
                        device, inode, size, modified, changed = ledger_metadata(handle)
                        if changed and inode:
                            bounds = path.with_suffix(".window")
                    if bounds:
                        # Older bounds have no proof that an edit in the same tick was visible.
                        identity = f"v3 {device} {inode} {changed} {modified} {size}"
                        recent = recent_change(changed)
                        known = _read_window(bounds, identity)
                        if cutoff is not None and known is not None:
                            count = _outside_window(handle, bounds, identity, recent, cutoff, known)
                            if count is not None:
                                scope["malformed"] += count
                                continue
                        if known and known[0] == "-":
                            bounds = None  # The existing stable bound also serves an unfiltered read.
                        elif recent:
                            digest = hashlib.sha256()
                        newest = -math.inf
                        bad_before = scope["malformed"]
                    if skip:
                        size = os.fstat(handle.fileno()).st_size
                        if skip >= size:
                            skip -= size
                            continue
                        handle.seek(skip - 1)
                        handle.readline()
                        skip = 0
                    for line in handle:
                        if digest is not None:
                            digest.update(line)
                        stripped = line.decode("utf-8", errors="replace").strip()
                        if not stripped:
                            continue
                        try:
                            obj = json.loads(stripped)
                        except ValueError:
                            obj = None
                        if not isinstance(obj, dict):
                            scope["malformed"] += 1
                            continue
                        if bounds:
                            at = _epoch(obj.get("ts"))
                            if at is not None:
                                newest = max(newest, at)
                        yield obj
                    if bounds:
                        proof = digest.hexdigest() if digest is not None else "-"
                        malformed = scope["malformed"] - bad_before
                        if known != (proof, newest, malformed):
                            _save_window(bounds, identity, proof, newest, malformed)
            except OSError:
                scope["read_error"] = True
        # A rollover between listing and opening the active file can leave a gap.
        if segments != self._segments():
            scope["read_error"] = True

    def read_records(
        self,
        *,
        since: str | None = None,
        project: str | None = None,
        limit: int | None = None,
        client: str | None = None,
        surface: str | None = None,
        with_turn_starts: bool = False,
        max_bytes: int = 0,
        max_records: int = 0,
        scope: dict[str, Any] | None = None,
        fields: tuple[str, ...] | None = None,
        recent: tuple[float, list] | None = None,
    ) -> list[dict[str, Any]]:
        """Read retained history by default. Positive caps request an explicit tail.

        `fields` keeps only these keys of each row, without empty ones. It must name those of _ledger_identity, and two different
        terminals of one attempt can then count as duplicates in `scope`."""
        if scope is None:
            scope = {}
        scope.pop("read_error", None)
        scope.update(
            max_bytes=max_bytes,
            max_records=max_records,
            truncated_bytes=False,
            truncated_rows=False,
            malformed=0,
            duplicate_terminals=0,
            conflicting_terminals=0,
            conflicting_winners=0,
            since=since,
            first=None,
            last=None,
        )
        cutoff = _parse_since_ts(since)
        ring: collections.deque[dict[str, Any]] = collections.deque(maxlen=max_records or None)
        try:
            for obj in self._records(scope, max_bytes, cutoff):
                if project and str(obj.get("project_id") or "") != project:
                    continue
                if cutoff is not None:
                    ts_raw = obj.get("ts")
                    if not isinstance(ts_raw, str):
                        continue
                    try:
                        rec_dt = dt.datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                        if rec_dt.tzinfo is None:
                            rec_dt = rec_dt.replace(tzinfo=dt.UTC)
                        if rec_dt < cutoff:
                            continue
                    except ValueError:
                        continue
                if len(ring) == ring.maxlen:
                    scope["truncated_rows"] = True
                _normalize_record(obj)
                ring.append(obj if fields is None else {k: v for k in fields if (v := obj.get(k)) is not None})
        except OSError:
            scope["read_error"] = True

        if recent is not None:
            since_ts, output = recent
            recent_rows = (r for r in ring if (_epoch(r.get("ts")) or 0) >= since_ts)
            output.extend(_resolve_attempts(recent_rows, collections.Counter(), False))
        rows = _resolve_attempts(ring, scope, with_turn_starts)
        _resolve_winners(rows, scope)
        if client is not None:
            rows = [r for r in rows if r["client"] == client_family(client)]
        if surface is not None:
            rows = [r for r in rows if r.get("surface") == surface]
        if limit and limit > 0:
            scope["truncated_rows"] |= len(rows) > limit
            rows = rows[-limit:]
        # ISO strings with different offsets or fractional seconds do not sort chronologically.
        first = last = None
        for row in rows:
            raw = row.get("ts")
            if not isinstance(raw, str):
                continue
            try:
                instant = dt.datetime.fromisoformat(raw)
                if instant.tzinfo is None:
                    instant = instant.replace(tzinfo=dt.UTC)
            except ValueError:
                continue
            if first is None or instant < first:
                first, scope["first"] = instant, raw
            if last is None or instant > last:
                last, scope["last"] = instant, raw
        return rows

    def summarize(
        self,
        *,
        since: str | None = None,
        project: str | None = None,
        group_by: str | None = None,
        client: str | None = None,
        surface: str | None = None,
    ) -> dict[str, Any]:
        if group_by is not None and group_by not in ALLOWED_GROUP_BY:
            raise ValidationError(f"Unsupported group_by {group_by!r}; expected one of {sorted(ALLOWED_GROUP_BY)}.")
        scope = {}
        records = self.read_records(since=since, project=project, scope=scope, client=client, surface=surface)
        return self.summarize_records(records, scope, since, project, group_by, client, surface)

    def summarize_records(self, records, scope, since, project, group_by, client, surface):
        """Use the same read and window as the combined report."""
        summary: dict[str, Any] = {
            "ledger_path": str(self.ledger_path),
            "scope": scope,
            "filters": {"since": since, "project": project, "group_by": group_by},
            "totals": _aggregate_bucket(records),
            "probes": _aggregate_bucket(records, probes=True),
            "failures": failure_summary(records),
        }
        if warning := ledger_sync.current(self.codex_home):
            summary["ledger_sync"] = warning
        if client is not None:
            summary["filters"]["client"] = client_family(client)
        if surface is not None:
            summary["filters"]["surface"] = surface
        if group_by:
            buckets: dict[str, list[dict[str, Any]]] = {}
            for rec in records:
                if rec.get("probe"):
                    continue
                members = rec.get("member_usage") if group_by in ("model", "effort") else None
                for sample in members or [rec]:
                    key = _group_key(sample, group_by)
                    buckets.setdefault(key, []).append(sample)
            summary["groups"] = {k: _aggregate_bucket(v) for k, v in sorted(buckets.items())}
            if group_by in ("model", "effort"):
                for key, group in summary["groups"].items():
                    group["requested_setting_rows"] = sum(
                        sample.get(group_by + "_source") == "requested" for sample in buckets[key]
                    )
        coverage = ("unknown_usage_rows", "partial_usage_rows", "unknown_reasoning_rows", "requested_setting_rows")
        measured = (summary["totals"], summary["probes"], *summary.get("groups", {}).values())
        reasons = [key for key in coverage if any(group.get(key) for group in measured)]
        reasons.extend(
            key
            for key in (
                "read_error",
                "malformed",
                "truncated_bytes",
                "truncated_rows",
                "conflicting_terminals",
                "conflicting_winners",
            )
            if scope.get(key)
        )
        summary["status"] = "partial" if reasons else "complete" if records else "empty"
        if reasons:
            summary["partial_reasons"] = reasons
        return summary

    def recent_dot_signals(self, *, since: str = "24h", records: list | None = None) -> dict[str, Any]:
        if records is None:
            records = self.read_records(since=since)
        notices: dict[str, int] = {}
        throttled_count = 0
        last_notice: str | None = None
        last_notice_ts: str | None = None
        for rec in records:
            if rec.get("probe"):
                continue
            if rec.get("is_throttled"):
                throttled_count += 1
            notice = rec.get("server_notice")
            if isinstance(notice, str) and notice:
                notices[notice] = notices.get(notice, 0) + 1
                last_notice = notice
                last_notice_ts = str(rec.get("ts") or "")
        return {
            "window": since,
            "throttled_events": throttled_count,
            "server_notices": notices,
            "last_notice": last_notice,
            "last_notice_ts": last_notice_ts,
        }


def _epoch(stamp):
    try:
        found = dt.datetime.fromisoformat(stamp)
        return (found if found.tzinfo else found.replace(tzinfo=dt.UTC)).timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _group_key(rec: dict[str, Any], group_by: str) -> str:
    if group_by == "day":
        ts = str(rec.get("ts") or "")
        return ts[:10] if len(ts) >= 10 else "unknown"
    if group_by == "project":
        return str(rec.get("project_id") or "(unassigned)")
    return str(rec.get(group_by) or "unknown")


def _aggregate_bucket(records: list[dict[str, Any]], *, probes: bool = False) -> dict[str, Any]:
    # Report user outcomes once, but bill every physical attempt with counters,
    # even when the loser finished or reported usage before a refusal.
    attempts = [r for r in records if bool(r.get("probe")) == probes]
    outcomes = [r for r in attempts if probes or r.get("winner") is not False]
    exchanges = [r for r in outcomes if r.get("response_digest")]
    refusals = sum(refusal_count(r) for r in outcomes if r.get("status") == "refused")
    outcomes = [r for r in outcomes if r.get("status") != "refused"]
    records = [
        r
        for r in attempts
        if r.get("status") != "refused"
        or r.get("usage_known")
        or r.get("total_tokens")
        or r.get("input_tokens")
        or r.get("output_tokens")
    ]
    terminal = [
        r
        for r in outcomes
        if r.get("status")
        in (
            "completed",
            "cancelled",
            "interrupted",
            "failed",
            "partial_failure",
            "timeout",
            "error",
            "incomplete",
            "expired",
        )
    ]
    turns = len(terminal)
    measured = [r for r in records if not r.get("estimated_tokens") and r.get("cached_input_tokens") is not None]
    calls = [r["model_calls"] for r in records if isinstance(r.get("model_calls"), int)]
    turn_times = [r.get("turn_ms") if r.get("response_digest") else r.get("wall_ms") for r in terminal]
    exchange_times = [r.get("wall_ms") for r in exchanges if r.get("status") != "started"]
    model_times = [ms for r in records for ms in r.get("model_ms") or []]

    def latency(samples, *, minimum=1):
        values = [ms for ms in samples if type(ms) is int and ms >= minimum]
        return {"samples": len(values), "p50_ms": _percentile(values, 50), "p95_ms": _percentile(values, 95)}

    completed = sum(1 for r in outcomes if r.get("status") == "completed")
    failed = sum(1 for r in outcomes if r.get("status") in ("failed", "partial_failure", "error", "timeout"))
    cancelled = sum(1 for r in outcomes if r.get("status") == "cancelled")
    failovers = sum(1 for r in outcomes if r.get("failover_from") or r.get("reason") == "failover")
    throttled = sum(1 for r in outcomes if r.get("is_throttled"))
    estimated = sum(1 for r in outcomes if r.get("estimated_tokens"))

    inp = sum(int(r.get("input_tokens") or 0) for r in records)
    real_inp = sum(int(r.get("measured_input_tokens", r.get("input_tokens")) or 0) for r in measured)
    real_cached = sum(int(r.get("cached_input_tokens") or 0) for r in measured)
    cached = real_cached if real_inp else None
    cache_write = sum(int(r.get("cache_write_tokens") or 0) for r in records)
    out = sum(int(r.get("output_tokens") or 0) for r in records)
    unknown_reasoning = sum(r.get("reasoning_tokens") is None for r in records)
    reasoning = None if unknown_reasoning or not records else sum(r["reasoning_tokens"] for r in records)
    total = sum(
        int(r.get("total_tokens") or (r.get("input_tokens") or 0) + (r.get("output_tokens") or 0)) for r in records
    )

    cache_hit_pct = round((real_cached / real_inp) * 100.0, 2) if real_inp > 0 else None
    utils = [
        float(r["context_utilization_pct"])
        for r in records
        if isinstance(r.get("context_utilization_pct"), (int, float))
    ]
    walls = [ms for ms in turn_times if isinstance(ms, int) and ms > 0]
    srv_durs = [
        int(r["server_duration_ms"])
        for r in records
        if isinstance(r.get("server_duration_ms"), (int, float)) and r["server_duration_ms"] > 0
    ]

    notices: dict[str, int] = {}
    for r in records:
        n = r.get("server_notice")
        if isinstance(n, str) and n:
            notices[n] = notices.get(n, 0) + 1

    return {
        "turns": turns,
        "attempts": len(attempts),
        "attempt_statuses": dict(collections.Counter(str(r.get("status") or "unknown") for r in attempts)),
        "loser_tokens": sum(
            int(r.get("total_tokens") or 0) for r in records if not probes and r.get("winner") is False
        ),
        "statuses": dict(collections.Counter(str(r.get("status") or "unknown") for r in outcomes))
        | ({"refused": refusals} if refusals else {}),
        "http_exchanges": len(exchanges),
        "tool_pauses": sum(r.get("status") == "tool_pause" for r in outcomes),
        "interrupted": sum(r.get("status") == "interrupted" for r in outcomes),
        "model_calls": sum(calls) if calls else None,
        "unknown_model_call_rows": len(records) - len(calls),
        "unknown_usage_rows": sum(
            r.get("usage_known") is False
            or (
                "usage_known" not in r
                and not (r.get("total_tokens") or r.get("input_tokens") or r.get("output_tokens"))
            )
            for r in records
        ),
        "partial_usage_rows": sum(bool(r.get("usage_partial")) for r in records),
        "measured_input_tokens": real_inp,
        "latency": {
            "turn": latency(turn_times),
            "http": latency(exchange_times),
            "model": latency(model_times),
            "first_output": latency((r.get("first_output_ms") for r in records), minimum=0),
            **{
                key.removesuffix("_ms"): latency((r.get(key) for r in records), minimum=0)
                for key in ACQUISITION_TIMINGS
                if any(key in r for r in records)
            },
        },
        "refused": refusals,
        "completed": completed,
        "failed": failed,
        "cancelled": cancelled,
        "failovers": failovers,
        "throttled_turns": throttled,
        "estimated_turns": estimated,
        "estimated_tokens": sum(int(r.get("total_tokens") or 0) for r in records if r.get("estimated_tokens")),
        "legacy_rows": sum("usage_known" not in r for r in records),
        "input_tokens": inp,
        "cached_input_tokens": cached,
        "cache_write_tokens": cache_write,
        "output_tokens": out,
        "reasoning_tokens": reasoning,
        "unknown_reasoning_rows": unknown_reasoning,
        "total_tokens": total,
        "cache_hit_rate_pct": cache_hit_pct,
        "avg_context_utilization_pct": round(sum(utils) / len(utils), 2) if utils else None,
        "max_context_utilization_pct": round(max(utils), 2) if utils else None,
        "avg_wall_ms": round(sum(walls) / len(walls), 1) if walls else None,
        "p95_wall_ms": _percentile(walls, 95.0),
        "avg_server_duration_ms": round(sum(srv_durs) / len(srv_durs), 1) if srv_durs else None,
        "p95_server_duration_ms": _percentile(srv_durs, 95.0),
        "server_notices": notices,
    }


def model_hidden(row: dict[str, Any]) -> bool:
    # Keep offline ledger reads independent of the ASB and HTTP clients.
    from .asb import model_hidden as hidden

    return hidden(row)


def _asb_models(response):
    from .asb import extract_models_from_response

    # ListModels also supplies a filtered models list. The original RPC reply
    # retains the restrictions needed when WHAM advertises the same model.
    raw = response.get("raw")
    payload = raw if isinstance(raw, dict) else response
    return extract_models_from_response(payload, include_hidden=True)


def merge_models(asb_res: dict[str, Any] | None, wham_res: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Merge DiscoveryService/ListModels and GET /wham/models into one enriched model catalog."""
    by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def _ensure(mid: str) -> dict[str, Any]:
        if mid not in by_id:
            by_id[mid] = {
                "id": mid,
                "display_name": mid,
                "visibility": "list",
                "context_window": None,
                "max_context_window": None,
                "effective_context_window": None,
                "supported_efforts": [],
                "default_effort": None,
                "service_tiers": [],
                "input_modalities": [],
            }
            order.append(mid)
        return by_id[mid]

    for m in _asb_models(asb_res or {}):
        mid = str(m.get("id") or m.get("model") or m.get("slug") or "").strip()
        if not mid:
            continue
        entry = _ensure(mid)
        if model_hidden(m):
            entry.update(hidden=True, visibility="hide")
        if m.get("displayName"):
            entry["display_name"] = str(m["displayName"])
        if m.get("defaultReasoningEffort"):
            entry["default_effort"] = str(m["defaultReasoningEffort"]).lower()
        asb_cw = m.get("contextWindow") if "contextWindow" in m else m.get("context_window")
        asb_mcw = m.get("maxContextWindow") if "maxContextWindow" in m else m.get("max_context_window")
        if isinstance(asb_cw, (int, float)) and not isinstance(asb_cw, bool) and asb_cw > 0:
            entry["context_window"] = int(asb_cw)
        if isinstance(asb_mcw, (int, float)) and not isinstance(asb_mcw, bool) and asb_mcw > 0:
            entry["max_context_window"] = int(asb_mcw)

        eff_raw = m.get("supportedReasoningEfforts")
        eff_vals = eff_raw.get("values") if isinstance(eff_raw, dict) else eff_raw
        if isinstance(eff_vals, list):
            efforts = []
            for e in eff_vals:
                val = e.get("reasoningEffort") if isinstance(e, dict) else e
                if isinstance(val, str) and val.strip():
                    low = val.strip().lower()
                    if low not in efforts:
                        efforts.append(low)
            if efforts:
                entry["supported_efforts"] = efforts

        tiers: list[str] = []
        for tk in ("supportedServiceTiers", "serviceTiers", "additionalSpeedTiers"):
            tr = m.get(tk)
            tv = tr.get("values") if isinstance(tr, dict) else tr
            if isinstance(tv, list):
                for item in tv:
                    val = item.get("id") if isinstance(item, dict) else item
                    if isinstance(val, str) and val.strip() and val.strip() not in tiers:
                        tiers.append(val.strip())
        if tiers:
            entry["service_tiers"] = tiers

        mod_raw = m.get("inputModalities")
        mod_vals = mod_raw.get("values") if isinstance(mod_raw, dict) else mod_raw
        if isinstance(mod_vals, list):
            entry["input_modalities"] = [str(x).lower() for x in mod_vals if x]

        if m.get("multiAgentVersion"):
            entry["multi_agent_version"] = str(m["multiAgentVersion"])

    wham_list = (wham_res or {}).get("models") if isinstance(wham_res, dict) else None
    if isinstance(wham_list, list):
        for wm in wham_list:
            if not isinstance(wm, dict):
                continue
            mid = str(wm.get("slug") or wm.get("id") or "").strip()
            if not mid:
                continue
            entry = _ensure(mid)
            if wm.get("display_name") and entry["display_name"] == mid:
                entry["display_name"] = str(wm["display_name"])
            if model_hidden(wm):
                entry.update(hidden=True, visibility="hide")
            elif wm.get("visibility") and not model_hidden(entry):
                entry["visibility"] = str(wm["visibility"])
            cw = wm.get("context_window")
            mcw = wm.get("max_context_window")
            pct = wm.get("effective_context_window_percent") or 95
            if isinstance(cw, (int, float)) and cw > 0:
                entry["context_window"] = int(cw)
                entry["effective_context_window"] = int(int(cw) * (float(pct) / 100.0))
            if isinstance(mcw, (int, float)) and mcw > 0:
                entry["max_context_window"] = int(mcw)
            if not entry["default_effort"] and wm.get("default_reasoning_level"):
                entry["default_effort"] = str(wm["default_reasoning_level"]).lower()
            if not entry["supported_efforts"] and isinstance(wm.get("supported_reasoning_levels"), list):
                effs = []
                for lvl in wm["supported_reasoning_levels"]:
                    val = lvl.get("effort") if isinstance(lvl, dict) else lvl
                    if isinstance(val, str) and val.strip() and val.strip().lower() not in effs:
                        effs.append(val.strip().lower())
                entry["supported_efforts"] = effs
            if not entry["input_modalities"] and isinstance(wm.get("input_modalities"), list):
                entry["input_modalities"] = [str(x).lower() for x in wm["input_modalities"] if x]

    return [by_id[mid] for mid in order]


DEFAULT_MODEL_CACHE_TTL = 300.0


class ModelCapabilityResolver:
    """Cached dynamic model-capability resolver (ZERO SPOF, offline-safe).

    Resolves:
    - Default model: explicit > DOT_BRIDGE_MODEL > first discovered visible model > offline fallback.
    - Default context window: explicit > DOT_BRIDGE_CONTEXT_WINDOW ('default' opts out) >
      highest offered max_context_window (or context_window) for the target model.
    - Default effort: explicit > 'medium', degrading gracefully if unsupported by the model.
    """

    def __init__(
        self,
        backend: DotsBackendClient | None,
        asb: AsbClient | None,
        *,
        cache_ttl: float = DEFAULT_MODEL_CACHE_TTL,
    ) -> None:
        self.backend = backend
        self.asb = asb
        self.cache_ttl = max(1.0, float(cache_ttl))
        self.empty_cache_ttl = min(5.0, self.cache_ttl)
        self._lock = threading.Lock()
        self._cached_at: float = 0.0
        self._models: list[dict[str, Any]] | None = None

    def invalidate(self) -> None:
        with self._lock:
            self._cached_at = 0.0
            self._models = None

    def get_catalog(self, *, use_cache: bool = True) -> list[dict[str, Any]]:
        # One refresh per resolver. Invalidation cannot be undone by an older, slower fetch.
        with self._lock:
            if use_cache and self._models is not None:
                ttl = self.cache_ttl if self._models else self.empty_cache_ttl
                if time.monotonic() - self._cached_at < ttl:
                    return list(self._models)
            self._models = self._fetch_catalog()
            self._cached_at = time.monotonic()
            return list(self._models)

    def _fetch_catalog(self) -> list[dict[str, Any]]:
        from .asb import register_catalog_limits

        asb_res: dict[str, Any] | None = None
        wham_res: dict[str, Any] | None = None
        if self.asb is not None:
            try:
                asb_res = self.asb.list_models()
            except Exception:
                asb_res = None
        if self.backend is not None:
            try:
                wham_res = self.backend.get_wham_models()
            except Exception:
                wham_res = None
        merged = merge_models(asb_res, wham_res)
        widest = max(
            (m.get("max_context_window") or m.get("context_window") or 0 for m in merged if not model_hidden(m)),
            default=0,
        )
        register_catalog_limits((), widest)
        return merged

    def resolve(
        self,
        *,
        model: str | None = None,
        effort: str | None = None,
        context_window: int | str | None = None,
    ) -> tuple[str, str, int | None]:
        """Return (effective_model, effective_effort, effective_context_window)."""
        from .asb import DEFAULT_ASB_EFFORT, DEFAULT_ASB_MODEL, MIN_MODEL_CONTEXT_WINDOW

        catalog = self.get_catalog(use_cache=True)
        by_id = {str(m["id"]): m for m in catalog if m.get("id")}
        visible = [m for m in catalog if not model_hidden(m) and m.get("id")]

        env_model = (bridge_env.get("DOT_BRIDGE_MODEL") or "").strip() or None
        effective_model = (model or "").strip() or env_model
        if not effective_model:
            if DEFAULT_ASB_MODEL in by_id and not model_hidden(by_id[DEFAULT_ASB_MODEL]):
                effective_model = DEFAULT_ASB_MODEL
            elif visible:
                effective_model = str(visible[0]["id"])
            elif by_id:
                raise ValidationError("No visible model is available.")
            else:
                effective_model = DEFAULT_ASB_MODEL

        entry = by_id.get(effective_model)
        if entry and model_hidden(entry):
            raise ValidationError("The selected model is unavailable.")

        # Effort resolution: explicit > 'medium', degrading gracefully if model omits 'medium'.
        effective_effort = (effort or "").strip().lower()
        if not effective_effort:
            supported = [str(e).lower() for e in (entry.get("supported_efforts") or [])] if entry else []
            if not supported or DEFAULT_ASB_EFFORT in supported:
                effective_effort = DEFAULT_ASB_EFFORT
            else:
                fallback_eff = str(entry.get("default_effort") or "").lower() if entry else ""
                effective_effort = fallback_eff if fallback_eff in supported else supported[0]

        # Context window resolution: explicit int > 'default' opt-out > env > highest offered for model.
        effective_cw: int | None
        if isinstance(context_window, str) and context_window.strip().lower() == "default":
            effective_cw = None
        elif isinstance(context_window, int) and not isinstance(context_window, bool):
            effective_cw = context_window
        else:
            env_cw = (bridge_env.get("DOT_BRIDGE_CONTEXT_WINDOW") or "").strip().lower()
            if env_cw == "default":
                effective_cw = None
            elif env_cw.isdigit():
                effective_cw = max(MIN_MODEL_CONTEXT_WINDOW, int(env_cw))
            elif entry is not None:
                raw_max = entry.get("max_context_window") or entry.get("context_window")
                if isinstance(raw_max, (int, float)) and int(raw_max) >= 32_000:
                    effective_cw = int(raw_max)
                else:
                    effective_cw = None
            else:
                effective_cw = None

        return effective_model, effective_effort, effective_cw


def discover_unified_models(
    backend: DotsBackendClient,
    asb: AsbClient,
    *,
    include_hidden: bool = False,
    worker_rows: list | None = None,
    login_command: str = "codex login",
) -> dict[str, Any]:
    """Fetch and merge Plane 2 ASB models and /wham/models with graceful fallback."""
    warnings = []
    sources = {}

    def fetch(name, load):
        try:
            response = load()
        except BridgeError as exc:
            code = exc.code
            if code not in ERROR_CODES and code not in FAILURES and code not in FORBIDDEN_MESSAGES:
                code = BridgeError.code
            status = getattr(exc, "status_code", None)
            sources[name] = {
                "ok": False,
                "code": code,
                "error_code": code,
                "status_code": status if type(status) is int else None,
            }
            warnings.append(f"{name} unavailable ({code})")
            return None
        rows = _asb_models(response) if name == "asb" else response.get("models") or []
        sources[name] = {"ok": True, "count": len(rows)}
        return response

    asb_result = fetch("asb", asb.list_models)
    wham_result = fetch("wham", backend.get_wham_models)
    if worker_rows is not None and wham_result:
        worker_rows.extend(
            r for r in wham_result.get("models", []) if isinstance(r, dict) and isinstance(r.get("slug"), str)
        )
    merged = merge_models(asb_result, wham_result)
    if not include_hidden:
        merged = [m for m in merged if not model_hidden(m)]
    out: dict[str, Any] = {"models": merged, "count": len(merged), "sources": sources}
    successes = sum(source["ok"] for source in sources.values())
    out["status"] = "complete" if successes == len(sources) else "partial" if successes else "failed"
    if warnings:
        out["warnings"] = warnings
        if not successes:
            codes = [source["code"] for source in sources.values()]
            out["error_code"] = codes[0] if len(set(codes)) == 1 else "catalog_unavailable"
        if any(source.get("code") in ("auth_error", "reauth_required") for source in sources.values()):
            out["next_command"] = login_command
    return out


FIVE_HOUR_WINDOW_MAX_SECONDS = 21600  # 6 hours (<= 360 min) -> 5h slot; > 6 hours -> weekly slot


def _clamp_pct(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float, str)):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if f != f:  # NaN
        return None
    return round(max(0.0, min(100.0, f)), 2)


def _compute_reset_iso(
    reset_at: Any = None, reset_after_seconds: Any = None, *, now: float | None = None
) -> str | None:
    cur = time.time() if now is None else now
    if isinstance(reset_at, str) and reset_at.strip():
        raw = reset_at.strip()
        if raw.isdigit():
            try:
                return dt.datetime.fromtimestamp(int(raw), tz=dt.UTC).isoformat().replace("+00:00", "Z")
            except (OSError, ValueError):
                return None
        return raw
    if isinstance(reset_at, (int, float)) and not isinstance(reset_at, bool) and reset_at > 0:
        try:
            return dt.datetime.fromtimestamp(float(reset_at), tz=dt.UTC).isoformat().replace("+00:00", "Z")
        except (OSError, ValueError):
            return None
    if isinstance(reset_after_seconds, (int, float, str)) and not isinstance(reset_after_seconds, bool):
        try:
            delta = float(reset_after_seconds)
            if delta == delta and delta >= 0:
                return dt.datetime.fromtimestamp(cur + delta, tz=dt.UTC).isoformat().replace("+00:00", "Z")
        except (OSError, ValueError):
            return None
    return None


def _parse_window_entry(
    win: dict[str, Any],
    *,
    position: str | None = None,
    now: float | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """Use duration first. Only standard Codex windows have a positional fallback."""
    if not isinstance(win, dict) or not win:
        return None
    pct = _clamp_pct(win.get("used_percent") if "used_percent" in win else win.get("usedPercent"))
    dur_s = None
    for key, scale in (
        ("limit_window_seconds", 1),
        ("limitWindowSeconds", 1),
        ("window_minutes", 60),
        ("windowDurationMins", 60),
    ):
        value = win.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        seconds = value * scale
        if seconds >= 1 and (isinstance(seconds, int) or math.isfinite(seconds)):
            dur_s = int(seconds)
            break
    reset_iso = _compute_reset_iso(
        win.get("reset_at") if "reset_at" in win else win.get("resetsAt"),
        win.get("reset_after_seconds") if "reset_after_seconds" in win else win.get("resetAfterSeconds"),
        now=now,
    )
    if pct is None and dur_s is None and reset_iso is None:
        return None
    if dur_s is not None:
        slot = "five_hour" if dur_s <= FIVE_HOUR_WINDOW_MAX_SECONDS else "weekly"
    else:
        slot = {"primary": "five_hour", "secondary": "weekly"}.get(position, "unknown")
    return slot, {
        "used_percent": pct,
        "window_seconds": dur_s,
        "reset_at": reset_iso,
    }


def parse_codex_rate_limit_headers(
    headers: dict[str, str],
    *,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Parse inline `x-codex-*` rate-limit headers into duration-classified slots (ignoring imagegen*)."""
    if not headers:
        return None
    low = {k.lower(): v for k, v in headers.items()}
    active_limit = (low.get("x-codex-active-limit") or "").strip().lower()
    if active_limit.startswith("imagegen"):
        return None

    slots: dict[str, dict[str, Any]] = {}
    for prefix in ("primary", "secondary"):
        mins_raw = low.get(f"x-codex-{prefix}-window-minutes")
        parsed = _parse_window_entry(
            {
                "used_percent": low.get(f"x-codex-{prefix}-used-percent"),
                "window_minutes": int(mins_raw) if mins_raw and mins_raw.strip().isdecimal() else None,
                "reset_at": low.get(f"x-codex-{prefix}-reset-at"),
                "reset_after_seconds": low.get(f"x-codex-{prefix}-reset-after-seconds"),
            },
            position=prefix,
            now=now,
        )
        if parsed is not None:
            slot, info = parsed
            slots[slot] = info

    if not slots:
        return None
    out: dict[str, Any] = {"slots": slots}
    if active_limit:
        out["active_limit"] = active_limit
    if "x-codex-credits-has-credits" in low:
        out["has_credits"] = low["x-codex-credits-has-credits"].strip().lower() == "true"
    return out


_QUOTA_FIELDS = frozenset(
    [
        "plan_type",
        "rate_limit",
        "rateLimits",
        "primary",
        "secondary",
        "primary_window",
        "secondary_window",
        "rate_limit_reached_type",
        "allowed",
        "limit_reached",
        "type",
        "used_percent",
        "usedPercent",
        "limit_window_seconds",
        "limitWindowSeconds",
        "window_minutes",
        "windowDurationMins",
        "reset_at",
        "resetsAt",
        "reset_after_seconds",
        "resetAfterSeconds",
        "credits",
        "has_credits",
        "unlimited",
        "overage_limit_reached",
        "balance",
        "rate_limit_reset_credits",
        "credits_remaining",
        "available_count",
        "history",
        "events",
        "limit",
        "window",
        "date",
        "days",
        "data",
        "tokens",
        "total_tokens",
        "input_tokens",
        "output_tokens",
        "cached_input_tokens",
        "units",
        "group_by",
        "usage",
        "total",
        "plan",
        "is_paid",
        "is_team",
        "models",
        "speed",
        "model",
    ]
)


def quota_fields(value, field=None):
    """Only documented quota containers, counters and short enum/date values may leave the client."""
    if isinstance(value, dict):
        return {k: quota_fields(v, k) for k, v in value.items() if k in _QUOTA_FIELDS}
    if isinstance(value, list):
        return [quota_fields(item) for item in value if isinstance(item, dict)]
    if isinstance(value, (int, float, bool)):
        return value if isinstance(value, int) or math.isfinite(value) else None
    if (
        field
        in (
            "plan_type",
            "type",
            "rate_limit_reached_type",
            "window",
            "date",
            "units",
            "group_by",
            "model",
            "speed",
            "reset_at",
            "resetsAt",
        )
        and isinstance(value, str)
        and re.fullmatch(r"[a-zA-Z0-9_.:+-]{1,64}", value)
    ):
        return redact_text(value)
    return None


def component_error(report, field, exc):
    """Keep source failures visible without returning upstream text or arbitrary codes."""
    public = {
        "auth_error",
        "reauth_required",
        "refresh_failed",
        "forbidden",
        "backend_error",
        "upstream_unavailable",
        "rate_limit_exceeded",
        "timeout",
        "asb_rpc_error",
        "usage_limit_exceeded",
    }
    if workspace_exhausted(exc):
        report[field] = "out_of_workspace_credits"
    else:
        report[field] = exc.code if exc.code in public else "backend_error"
    report.update(network.failure(exc))
    report["status"] = "partial"
    report.setdefault("partial_reasons", []).append(field)


def attach_usage_sources(report, backend, *, history, breakdown, prefix="", redact=quota_fields):
    """Preserve usable local totals when one requested server component fails."""

    def attach(name, read):
        field = prefix + name
        try:
            value = read()
            if not isinstance(value, (dict, list)):
                component_error(report, field + "_error", BackendError("Missing usage data. Retry the report."))
            else:
                report[field] = redact(value)
        except BridgeError as exc:
            component_error(report, field + "_error", exc)

    if history:
        attach("plan_limit_history", backend.get_plan_limit_history)
    if breakdown:
        attach("daily_token_breakdown", backend.get_daily_workspace_user_token_usage_breakdown)


def _codex_fields(raw):
    # Recognize explicit refusal messages before the quota allowlist drops free text.
    fields = quota_fields(raw)
    if isinstance(fields, dict) and workspace_exhausted(raw):
        fields["workspace_credits"] = workspace_credits(raw)
    return fields


def _asb_quota_fields(raw):
    """Normalize only the Codex entry. Other limit IDs and their metadata stay private."""
    if isinstance(raw, dict) and not raw.get("rateLimits"):
        by_id = raw.get("rateLimitsByLimitId")
        values = by_id.get("values") if isinstance(by_id, dict) else None
        if isinstance(values, dict) and isinstance(values.get("codex"), dict):
            raw = {**raw, "rateLimits": values["codex"]}
    return _codex_fields(raw)


def _asb_nulls(asb):
    limits = asb.get("rateLimits", asb) if isinstance(asb, dict) else None
    if not isinstance(limits, dict):
        return isinstance(asb, dict) and "rateLimits" in asb and limits is None
    return any(
        field in window and window[field] is None
        for slot in ("primary", "secondary")
        if isinstance(window := limits.get(slot), dict)
        for field in ("usedPercent", "windowDurationMins")
    )


def quota_window(data, slot):
    """Positional counters are a fallback for old snapshots without classified windows."""
    window = data.get(slot + "_window")
    if isinstance(window, dict):
        return window
    if any(isinstance(data.get(key), dict) for key in ("five_hour_window", "weekly_window")):
        return {}
    legacy = "primary" if slot == "five_hour" else "secondary"
    return {"used_percent": data.get(legacy + "_used_percent")}


def codex_summary(preflight, asb=None, *, wham=None):
    """Preserve missing counters and distinguish a plan-wide refusal from a full window."""
    limits = wham.get("rate_limit") if isinstance(wham, dict) else None
    data = {**preflight, **(preflight.get("diagnostic_windows") or {})}
    if isinstance(limits, dict):
        data["limit_reached"] = limits.get("limit_reached")
        for position in ("primary", "secondary"):
            if parsed := _parse_window_entry(limits.get(position + "_window"), position=position):
                slot, info = parsed
                data[slot + "_window"] = dict(info, source="wham_usage")
    reached = data.get("limit_reached")
    result = {
        "limit_reached": reached if isinstance(reached, bool) else None,
        "asb_nulls": _asb_nulls(asb) or preflight.get("asb_nulls") is True,
        "workspace_credits": workspace_credits(preflight, wham, asb),
    }
    for key, slot in (("window_5h", "five_hour"), ("window_week", "weekly")):
        win = quota_window(data, slot)
        pct = _clamp_pct(win.get("used_percent"))
        result[key] = dict(
            used_percent=pct,
            resets_at=win.get("reset_at"),
            limit_reached=None if pct is None else pct >= 100,
            source=win.get("source"),
        )
    return result


def add_workspace_history(summary, home):
    """A member-only refresh cannot confirm or clear a past workspace refusal.

    Use only the selected home's recent ledger tail. This advisory is never
    written to preflight or used to reject a turn.
    """
    records = AnalyticsLedger(home).read_records(since="24h", max_bytes=256 * 1024)
    latest = None
    for row in records:
        if row.get("probe") or row.get("error_code") != "out_of_workspace_credits":
            continue
        try:
            stamp = dt.datetime.fromisoformat(row["ts"]).astimezone(dt.UTC)
        except (KeyError, TypeError, ValueError, OSError, OverflowError):
            continue
        if stamp <= dt.datetime.now(dt.UTC) and (latest is None or stamp > latest):
            latest = stamp
    if latest:
        summary["workspace_credits"]["last_refusal"] = {
            "code": "out_of_workspace_credits",
            "observed_at": latest.isoformat(),
        }


def codex_text(summary):
    def window(key):
        win = summary[key]
        pct = win["used_percent"]
        text = "?" if pct is None else f"{pct:g}%"
        if reset := win["resets_at"]:
            text += f" resets {reset}"
        if source := win.get("source"):
            text += f" ({source})"
        return text

    reached = {True: "yes", False: "no", None: "unknown"}[summary["limit_reached"]]
    text = f"5h {window('window_5h')}, weekly {window('window_week')}, limit reached {reached}"
    text += ". " + workspace_text(summary)
    if limit := summary.get("recorded_limit"):
        if limit.get("early_retry"):
            text += " One early pool retry is available."
        else:
            text += f" Pool retry at {limit['until']}. Preview removal with {limit['command']}."
    if summary["asb_nulls"]:
        text += " ASB returned null usage or duration fields."
    return text


class QuotaInspector:
    """Unified Plane 2 + Plane 1 quota inspector with short-TTL preflight cache."""

    def __init__(
        self,
        backend: DotsBackendClient,
        asb: AsbClient,
        ledger: AnalyticsLedger,
        *,
        cache_ttl: float = DEFAULT_QUOTA_CACHE_TTL,
    ) -> None:
        self.backend = backend
        self.asb = asb
        self.ledger = ledger
        self.cache_ttl = cache_ttl
        self._lock = threading.Lock()
        self._publish_lock = threading.Lock()
        self._cached_at: float = 0.0
        self._cached_preflight: dict[str, Any] | None = None

        self._observed = None
        self._flight = None

    def invalidate(self) -> None:
        with self._lock:
            self._cached_at = 0.0
            self._cached_preflight = None
            if self._flight:
                self._flight[0].set()
                self._flight = None

    def preflight(self, *, use_cache: bool = True, _report: dict[str, Any] | None = None) -> dict[str, Any]:
        """Coalesce reads without holding the admission lock across disk or network I/O."""
        from .quota_cache import reset_due

        while True:
            with self._lock:
                now = time.monotonic()
                observed = dt.datetime.now(dt.UTC)
                if (
                    use_cache
                    and _report is None
                    and self._cached_preflight is not None
                    and now - self._cached_at < self.cache_ttl
                    and not reset_due(self._cached_preflight, self._observed, observed)
                ):
                    return dict(self._cached_preflight)
                if self._flight is None or now >= self._flight[1]:
                    done = threading.Event()
                    self._flight = (done, now + DEFAULT_QUOTA_CACHE_TTL)
                    break
                done, until = self._flight
            if not done.wait(max(0, until - time.monotonic())):
                raise BridgeError("Quota check is still running. Retry shortly.", code="quota_busy")
            use_cache = True
        try:
            from .recovery import track

            with track(getattr(self.ledger, "codex_home", None), "quota_refresh"):
                snap = self._fetch_preflight(now) if _report is None else self._fetch_preflight(now, _report)
            # Serialize publication to memory and disk. Readers can still use the
            # memory cache while a writer persists it.
            with self._publish_lock:
                with self._lock:
                    if not self._flight or self._flight[0] is not done:
                        raise BridgeError("Quota check superseded. Retry.", code="quota_busy")
                    self._cached_preflight = snap
                    self._cached_at = time.monotonic()
                    self._observed = observed
                if snap.get("source") not in (None, "none") or workspace_exhausted(snap):
                    from .quota_cache import store_preflight

                    try:
                        store_preflight(self.ledger.codex_home, snap)
                    except OSError:
                        pass  # Failure to save local advisories must not fail admission.
            return dict(snap)
        finally:
            with self._lock:
                if self._flight and self._flight[0] is done:
                    self._flight = None
            done.set()

    def after_refusal(self) -> dict[str, Any]:
        """The windows right after a refusal. An older reading counts only if it already shows a full window."""
        from .quota_cache import full_windows

        with self._lock:
            cached = self._cached_preflight if time.monotonic() - self._cached_at < self.cache_ttl else None
        if cached is not None and full_windows(cached)[1]:
            return dict(cached)
        return self.preflight(use_cache=False)

    def _fetch_preflight(self, now: float, report: dict[str, Any] | None = None) -> dict[str, Any]:
        from .upstream import ask_once

        allowed: bool | None = None
        limit_reached: bool | None = None
        primary_used_pct: float | None = None
        secondary_used_pct: float | None = None
        five_hour_window: dict[str, Any] | None = None
        weekly_window: dict[str, Any] | None = None
        plan_type: str | None = None
        rate_limit_type: str | None = None
        source = "none"
        asb_nulls = False
        diagnostic_windows = {}

        def _ingest_windows(raw_windows: list[tuple[str, dict[str, Any]]]) -> None:
            nonlocal five_hour_window, weekly_window, primary_used_pct, secondary_used_pct
            for fallback_name, win in raw_windows:
                if not isinstance(win, dict) or not win:
                    continue
                pct_val = _clamp_pct(win.get("used_percent") if "used_percent" in win else win.get("usedPercent"))
                if fallback_name == "primary" and pct_val is not None:
                    primary_used_pct = pct_val
                elif fallback_name == "secondary" and pct_val is not None:
                    secondary_used_pct = pct_val
                parsed = _parse_window_entry(win, position=fallback_name)
                if parsed is not None:
                    slot, info = parsed
                    info["source"] = source
                    if slot == "five_hour":
                        five_hour_window = info
                    else:
                        weekly_window = info

        try:
            raw = self.backend.get_usage()
            wham = _codex_fields(raw) or {}
            if report is not None:
                report["wham_usage"] = wham
            exhausted = workspace_exhausted(raw)
            source = "wham_usage" if wham else "none"
            plan_type = wham.get("plan_type")
            rl = wham.get("rate_limit") if isinstance(wham.get("rate_limit"), dict) else {}
            if isinstance(rl.get("allowed"), bool):
                allowed = bool(rl["allowed"])
            if isinstance(rl.get("limit_reached"), bool):
                limit_reached = bool(rl["limit_reached"])
            pw = rl.get("primary_window") if isinstance(rl.get("primary_window"), dict) else {}
            sw = rl.get("secondary_window") if isinstance(rl.get("secondary_window"), dict) else {}
            _ingest_windows([("primary", pw), ("secondary", sw)])
            rate_limit_type = wham.get("rate_limit_reached_type")
        except BridgeError as exc:
            if exc.code == "reauth_required":
                raise  # Every other source of the quota has the same key.
            exhausted = workspace_exhausted(exc)
            if report is not None:
                component_error(report, "wham_usage_error", exc)
            try:
                # Without a connection to the first service, one look at the second is enough.
                with ask_once(bool(network.failure(exc))):
                    raw = self.asb.read_account_rate_limits()
                # Admission uses the original envelope. The by-ID view is diagnostic only.
                asb_rl = quota_fields(raw) or {}
                diagnostic = _asb_quota_fields(raw) or {}
                if report is not None:
                    report["asb_rate_limits"] = diagnostic
                exhausted |= workspace_exhausted(diagnostic)
                source = "asb_rate_limits"
                asb_nulls = _asb_nulls(diagnostic)
                if isinstance(diagnostic, dict) and diagnostic != asb_rl:
                    limits = diagnostic.get("rateLimits", {})
                    for position in ("primary", "secondary"):
                        if parsed := _parse_window_entry(limits.get(position), position=position):
                            slot, info = parsed
                            diagnostic_windows[slot + "_window"] = dict(info, source=source)
                rl = asb_rl.get("rateLimits") if isinstance(asb_rl.get("rateLimits"), dict) else asb_rl
                pw = rl.get("primary") if isinstance(rl.get("primary"), dict) else {}
                sw = rl.get("secondary") if isinstance(rl.get("secondary"), dict) else {}
                _ingest_windows([("primary", pw), ("secondary", sw)])
                if primary_used_pct is not None:
                    allowed = primary_used_pct < 100.0
                    limit_reached = primary_used_pct >= 100.0
            except BridgeError as fallback:
                exhausted |= workspace_exhausted(fallback)
                if report is not None:
                    component_error(report, "asb_rate_limits_error", fallback)
        else:
            if report is not None:
                try:
                    diagnostic = _asb_quota_fields(self.asb.read_account_rate_limits())
                    report["asb_rate_limits"] = diagnostic
                    asb_nulls = _asb_nulls(diagnostic)
                    exhausted |= workspace_exhausted(diagnostic)
                except BridgeError as exc:
                    component_error(report, "asb_rate_limits_error", exc)
                    exhausted |= workspace_exhausted(exc)

        # Enrich passively from inline x-codex-* headers captured on recent backend responses (zero extra calls).
        inline_parsed: dict[str, Any] | None = None
        get_hdrs = getattr(self.backend, "get_last_codex_rate_limit_headers", None)
        if callable(get_hdrs):
            hdrs, hdr_ts = get_hdrs()
            if hdrs and (now - hdr_ts) <= max(self.cache_ttl * 3.0, 60.0):
                inline_parsed = parse_codex_rate_limit_headers(hdrs)
                if inline_parsed:
                    slots = inline_parsed["slots"]
                    if five_hour_window is None and "five_hour" in slots:
                        five_hour_window = dict(slots["five_hour"], source="x_codex_headers")
                    if weekly_window is None and "weekly" in slots:
                        weekly_window = dict(slots["weekly"], source="x_codex_headers")
                    if (
                        primary_used_pct is None
                        and five_hour_window
                        and five_hour_window.get("used_percent") is not None
                    ):
                        primary_used_pct = five_hour_window["used_percent"]
                    if secondary_used_pct is None and weekly_window and weekly_window.get("used_percent") is not None:
                        secondary_used_pct = weekly_window["used_percent"]
                    if source == "none":
                        source = "x_codex_headers"
                        if primary_used_pct is not None:
                            allowed = primary_used_pct < 100.0
                            limit_reached = primary_used_pct >= 100.0

        snap: dict[str, Any] = {
            "source": source,
            "plan_type": plan_type,
            "allowed": allowed,
            "limit_reached": limit_reached,
            "primary_used_percent": primary_used_pct,
            "secondary_used_percent": secondary_used_pct,
            "five_hour_window": five_hour_window,
            "weekly_window": weekly_window,
            "rate_limit_reached_type": rate_limit_type,
        }
        if diagnostic_windows:
            snap["diagnostic_windows"] = diagnostic_windows
        if asb_nulls:
            snap["asb_nulls"] = True
        if inline_parsed:
            snap["inline_headers"] = inline_parsed
        if exhausted:
            snap["workspace_credits"] = workspace_credits("out_of_workspace_credits")
        return snap

    def snapshot(
        self,
        *,
        include_history: bool = False,
        include_breakdown: bool = False,
        include_flags: bool = False,
        cost_rows: list | None = None,
    ) -> dict[str, Any]:
        """Full multi-source quota & hidden Dot signals report."""
        from .dot_limits import QUOTA_FIELDS, snapshot
        from .upstream import ask_once

        sources: dict[str, Any] = {}
        preflight = self.preflight(use_cache=False, _report=sources)
        # One read for all parts of the report. The command takes the rows for its cost estimate too.
        scope: dict[str, Any] = {}
        recent = []
        rows = self.ledger.read_records(
            scope=scope,
            with_turn_starts=True,
            fields=QUOTA_FIELDS,
            recent=(_parse_since_ts("24h").timestamp(), recent),
        )
        if cost_rows is not None:
            cost_rows.extend(rows)
        out = {
            "preflight": preflight,
            "dot": snapshot(self.ledger.codex_home, records=rows, scope=scope),
            "dot_hidden_quota_signals": self.ledger.recent_dot_signals(since="24h", records=recent),
            **sources,
        }
        # Reuse the service readings that determined admission for this report.
        with ask_once(out["preflight"]["source"] == "none"):
            self._add_parts(
                out,
                include_history=include_history,
                include_breakdown=include_breakdown,
                include_flags=include_flags,
            )
        return out

    def _add_parts(self, out, *, include_history, include_breakdown, include_flags):
        from . import codex_limits

        out["codex"] = codex_summary(out["preflight"], out.get("asb_rate_limits"))
        if (before := codex_limits.ticket(self.ledger.codex_home)) and (limit := codex_limits._public(*before)):
            out["codex"]["recorded_limit"] = limit
        add_workspace_history(out["codex"], self.ledger.codex_home)
        try:
            out["reset_credits"] = quota_fields(self.backend.get_rate_limit_reset_credits())
        except BridgeError as exc:
            component_error(out, "reset_credits_error", exc)
        attach_usage_sources(out, self.backend, history=include_history, breakdown=include_breakdown)
        if include_flags:
            try:
                out["account_plan_flags"] = quota_fields(self.backend.get_account_plan_flags())
            except BridgeError as exc:
                component_error(out, "account_plan_flags_error", exc)
