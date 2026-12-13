# SPDX-License-Identifier: 0BSD
"""Zero-PII local token/quota analytics ledger, unified model discovery, and quota preflight.

Stores append-only turn telemetry at `<codex_home>/.dot_bridge/analytics.jsonl` behind a
dedicated `analytics.lock` (NEVER touches `auth.lock`; mode 0600 on POSIX). Strictly enforces
an allowlisted field set so prompt text, reply text, emails, and tokens are never written.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import collections
import datetime as dt
import json
import math
import os
import threading
import time
from pathlib import Path
from typing import Any

from filelock import FileLock

from .asb import (
    DEFAULT_ASB_EFFORT,
    DEFAULT_ASB_MODEL,
    MAX_MODEL_CONTEXT_WINDOW,
    AsbClient,
    extract_models_from_response,
)
from .backend import DotsBackendClient
from .errors import BridgeError, ValidationError, redact_text

STATE_DIR_NAME = ".dot_bridge"
ANALYTICS_FILENAME = "analytics.jsonl"
ANALYTICS_LOCK_NAME = "analytics.lock"
DEFAULT_QUOTA_CACHE_TTL = 20.0
MAX_LEDGER_TEXT_LEN = 160
MAX_LEDGER_READ_BYTES = 16 * 1024 * 1024  # 16 MiB tail window
MAX_LEDGER_RECORDS = 50_000

ALLOWED_GROUP_BY = frozenset({"model", "project", "profile", "plane", "effort", "day"})

ALLOWED_LEDGER_FIELDS = frozenset(
    {
        "ts",
        "profile",
        "plane",
        "project_id",
        "thread_id",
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


def _chmod_private(path: Path, *, mode: int = 0o600) -> None:
    if os.name != "nt":
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _chmod_private(path, mode=0o700)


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


class AnalyticsLedger:
    """Per-profile locked append-only zero-PII JSONL analytics store."""

    def __init__(self, codex_home: Path) -> None:
        self.codex_home = codex_home.expanduser().resolve()
        self.state_dir = self.codex_home / STATE_DIR_NAME
        self.ledger_path = self.state_dir / ANALYTICS_FILENAME
        self.lock_path = self.state_dir / ANALYTICS_LOCK_NAME

    def record_turn(
        self,
        *,
        profile: str,
        plane: str,
        status: str,
        project_id: str | None = None,
        thread_id: str | None = None,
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
        estimated_tokens: bool = False,
        ts: str | None = None,
    ) -> dict[str, Any]:
        """Append one zero-PII telemetry record to analytics.jsonl."""
        u = usage or {}
        inp = int(u.get("input_tokens") or u.get("prompt_tokens") or 0)
        cached = int(u.get("cached_input_tokens") or 0)
        cache_write = int(u.get("cache_write_tokens") or 0)
        out = int(u.get("output_tokens") or u.get("completion_tokens") or 0)
        reasoning = int(u.get("reasoning_tokens") or 0)
        total = int(u.get("total_tokens") or (inp + out))
        mcw_raw = u.get("model_context_window")
        mcw = int(mcw_raw) if isinstance(mcw_raw, (int, float)) and mcw_raw > 0 else None
        util_raw = u.get("context_utilization_pct")
        util: float | None = None
        if isinstance(util_raw, (int, float)):
            util = round(float(util_raw), 2)
        elif mcw and inp > 0:
            util = round((inp / mcw) * 100.0, 2)

        raw_entry: dict[str, Any] = {
            "ts": ts or _utc_now_iso(),
            "profile": redact_text(str(profile or "default")),
            "plane": str(plane or "unknown"),
            "project_id": str(project_id) if project_id else None,
            "thread_id": str(thread_id) if thread_id else None,
            "turn_id": str(turn_id) if turn_id else None,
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
            "input_tokens": max(0, inp),
            "cached_input_tokens": max(0, cached),
            "cache_write_tokens": max(0, cache_write),
            "output_tokens": max(0, out),
            "reasoning_tokens": max(0, reasoning),
            "total_tokens": max(0, total),
            "model_context_window": mcw,
            "context_utilization_pct": util,
            "estimated_tokens": bool(estimated_tokens),
        }
        # Strict allowlist filter guarantees zero prompt/reply/PII leakage.
        entry = {k: v for k, v in raw_entry.items() if k in ALLOWED_LEDGER_FIELDS}

        _ensure_private_dir(self.state_dir)
        line_bytes = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")
        with FileLock(str(self.lock_path), timeout=15):
            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
            if hasattr(os, "O_BINARY"):
                flags |= os.O_BINARY
            fd = os.open(str(self.ledger_path), flags, 0o600)
            try:
                os.write(fd, line_bytes)
                try:
                    os.fsync(fd)
                except OSError:
                    pass
            finally:
                os.close(fd)
            _chmod_private(self.ledger_path, mode=0o600)
        return entry

    def read_records(
        self,
        *,
        since: str | None = None,
        project: str | None = None,
        limit: int | None = None,
        max_bytes: int = MAX_LEDGER_READ_BYTES,
        max_records: int = MAX_LEDGER_RECORDS,
    ) -> list[dict[str, Any]]:
        """Stream JSONL records with bounded memory/tail cap without blocking writers."""
        if not self.ledger_path.is_file():
            return []
        cutoff = _parse_since_ts(since)
        effective_max = min(limit, max_records) if (limit is not None and limit > 0) else max_records
        ring: collections.deque[dict[str, Any]] = collections.deque(maxlen=max(1, effective_max))
        try:
            with self.ledger_path.open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                if max_bytes > 0 and size > max_bytes:
                    handle.seek(size - max_bytes)
                    handle.readline()  # Discard partial leading line.
                else:
                    handle.seek(0)
                for raw_line in handle:
                    stripped = raw_line.decode("utf-8", errors="replace").strip()
                    if not stripped:
                        continue
                    try:
                        obj = json.loads(stripped)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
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
                    ring.append(obj)
        except OSError:
            return []
        return list(ring)

    def summarize(
        self,
        *,
        since: str | None = None,
        project: str | None = None,
        group_by: str | None = None,
    ) -> dict[str, Any]:
        if group_by is not None and group_by not in ALLOWED_GROUP_BY:
            raise ValidationError(f"Unsupported group_by {group_by!r}; expected one of {sorted(ALLOWED_GROUP_BY)}.")
        records = self.read_records(since=since, project=project)
        summary: dict[str, Any] = {
            "ledger_path": str(self.ledger_path),
            "filters": {"since": since, "project": project, "group_by": group_by},
            "totals": _aggregate_bucket(records),
        }
        if group_by:
            buckets: dict[str, list[dict[str, Any]]] = {}
            for rec in records:
                key = _group_key(rec, group_by)
                buckets.setdefault(key, []).append(rec)
            summary["groups"] = {k: _aggregate_bucket(v) for k, v in sorted(buckets.items())}
        return summary

    def recent_dot_signals(self, *, since: str = "24h") -> dict[str, Any]:
        records = self.read_records(since=since)
        notices: dict[str, int] = {}
        throttled_count = 0
        last_notice: str | None = None
        last_notice_ts: str | None = None
        for rec in records:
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


def _group_key(rec: dict[str, Any], group_by: str) -> str:
    if group_by == "day":
        ts = str(rec.get("ts") or "")
        return ts[:10] if len(ts) >= 10 else "unknown"
    if group_by == "project":
        return str(rec.get("project_id") or "(unassigned)")
    return str(rec.get(group_by) or "unknown")


def _aggregate_bucket(records: list[dict[str, Any]]) -> dict[str, Any]:
    turns = len(records)
    completed = sum(1 for r in records if r.get("status") == "completed")
    failed = sum(1 for r in records if r.get("status") in ("failed", "error", "timeout"))
    cancelled = sum(1 for r in records if r.get("status") == "cancelled")
    failovers = sum(1 for r in records if r.get("failover_from"))
    throttled = sum(1 for r in records if r.get("is_throttled"))
    estimated = sum(1 for r in records if r.get("estimated_tokens"))

    inp = sum(int(r.get("input_tokens") or 0) for r in records)
    real_inp = sum(int(r.get("input_tokens") or 0) for r in records if not r.get("estimated_tokens"))
    real_cached = sum(int(r.get("cached_input_tokens") or 0) for r in records if not r.get("estimated_tokens"))
    cached = sum(int(r.get("cached_input_tokens") or 0) for r in records)
    cache_write = sum(int(r.get("cache_write_tokens") or 0) for r in records)
    out = sum(int(r.get("output_tokens") or 0) for r in records)
    reasoning = sum(int(r.get("reasoning_tokens") or 0) for r in records)
    total = sum(int(r.get("total_tokens") or 0) for r in records)

    cache_hit_pct = round((real_cached / real_inp) * 100.0, 2) if real_inp > 0 else 0.0
    utils = [
        float(r["context_utilization_pct"])
        for r in records
        if isinstance(r.get("context_utilization_pct"), (int, float))
    ]
    walls = [int(r["wall_ms"]) for r in records if isinstance(r.get("wall_ms"), (int, float)) and r["wall_ms"] > 0]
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
        "completed": completed,
        "failed": failed,
        "cancelled": cancelled,
        "failovers": failovers,
        "throttled_turns": throttled,
        "estimated_turns": estimated,
        "input_tokens": inp,
        "cached_input_tokens": cached,
        "cache_write_tokens": cache_write,
        "output_tokens": out,
        "reasoning_tokens": reasoning,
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

    for m in extract_models_from_response(asb_res or {}):
        mid = str(m.get("id") or m.get("model") or m.get("slug") or "").strip()
        if not mid:
            continue
        entry = _ensure(mid)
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
            if wm.get("visibility"):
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
        now = time.monotonic()
        if use_cache:
            with self._lock:
                if self._models is not None:
                    ttl = self.cache_ttl if self._models else self.empty_cache_ttl
                    if (now - self._cached_at) < ttl:
                        return list(self._models)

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
        with self._lock:
            self._cached_at = now
            self._models = list(merged)
        return merged

    def resolve(
        self,
        *,
        model: str | None = None,
        effort: str | None = None,
        context_window: int | str | None = None,
    ) -> tuple[str, str, int | None]:
        """Return (effective_model, effective_effort, effective_context_window)."""
        catalog = self.get_catalog(use_cache=True)
        by_id = {str(m["id"]): m for m in catalog if m.get("id")}
        visible = [m for m in catalog if m.get("visibility") != "hide" and m.get("id")]

        env_model = (os.environ.get("DOT_BRIDGE_MODEL") or "").strip() or None
        effective_model = (model or "").strip() or env_model
        if not effective_model:
            if DEFAULT_ASB_MODEL in by_id:
                effective_model = DEFAULT_ASB_MODEL
            elif visible:
                effective_model = str(visible[0]["id"])
            else:
                effective_model = DEFAULT_ASB_MODEL

        entry = by_id.get(effective_model)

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
            env_cw = (os.environ.get("DOT_BRIDGE_CONTEXT_WINDOW") or "").strip().lower()
            if env_cw == "default":
                effective_cw = None
            elif env_cw.isdigit():
                effective_cw = max(32_000, min(int(env_cw), MAX_MODEL_CONTEXT_WINDOW))
            elif entry is not None:
                raw_max = entry.get("max_context_window") or entry.get("context_window")
                if isinstance(raw_max, (int, float)) and int(raw_max) >= 32_000:
                    effective_cw = min(int(raw_max), MAX_MODEL_CONTEXT_WINDOW)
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
) -> dict[str, Any]:
    """Fetch and merge Plane 2 ASB models and /wham/models with graceful fallback."""
    asb_res: dict[str, Any] | None = None
    wham_res: dict[str, Any] | None = None
    warnings: list[str] = []
    try:
        asb_res = asb.list_models()
    except BridgeError as exc:
        warnings.append(f"ASB ListModels unavailable: {exc}")
    try:
        wham_res = backend.get_wham_models()
    except BridgeError as exc:
        warnings.append(f"/wham/models unavailable: {exc}")

    merged = merge_models(asb_res, wham_res)
    if not include_hidden:
        merged = [m for m in merged if m.get("visibility") != "hide"]
    out: dict[str, Any] = {"models": merged, "count": len(merged)}
    if warnings:
        out["warnings"] = warnings
    return out


FIVE_HOUR_WINDOW_MAX_SECONDS = 21600  # 6 hours (<= 360 min) -> 5h slot; > 6 hours -> weekly slot
FIVE_HOUR_WINDOW_MAX_MINUTES = 360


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
    now: float | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """Classify one rate-limit window by duration (<=21600s -> five_hour, else weekly)."""
    if not isinstance(win, dict) or not win:
        return None
    pct = _clamp_pct(win.get("used_percent") if "used_percent" in win else win.get("usedPercent"))
    dur_s_raw = win.get("limit_window_seconds")
    if dur_s_raw is None:
        dur_s_raw = win.get("limitWindowSeconds")
    if dur_s_raw is None:
        mins_raw = win.get("window_minutes") if "window_minutes" in win else win.get("windowDurationMins")
        if isinstance(mins_raw, (int, float)) and not isinstance(mins_raw, bool):
            dur_s_raw = int(mins_raw) * 60
    dur_s = (
        int(dur_s_raw)
        if isinstance(dur_s_raw, (int, float)) and not isinstance(dur_s_raw, bool) and dur_s_raw > 0
        else None
    )
    reset_iso = _compute_reset_iso(
        win.get("reset_at") if "reset_at" in win else win.get("resetsAt"),
        win.get("reset_after_seconds") if "reset_after_seconds" in win else win.get("resetAfterSeconds"),
        now=now,
    )
    if pct is None and dur_s is None and reset_iso is None:
        return None
    slot = "five_hour" if (dur_s is not None and dur_s <= FIVE_HOUR_WINDOW_MAX_SECONDS) else "weekly"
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
        pct = _clamp_pct(low.get(f"x-codex-{prefix}-used-percent"))
        mins_raw = low.get(f"x-codex-{prefix}-window-minutes")
        mins: int | None = None
        if mins_raw and mins_raw.strip().isdigit():
            mins = int(mins_raw.strip())
        reset_iso = _compute_reset_iso(
            low.get(f"x-codex-{prefix}-reset-at"),
            low.get(f"x-codex-{prefix}-reset-after-seconds"),
            now=now,
        )
        if pct is None and mins is None and reset_iso is None:
            continue
        slot = (
            "five_hour"
            if (mins is not None and mins <= FIVE_HOUR_WINDOW_MAX_MINUTES)
            else ("five_hour" if (mins is None and prefix == "primary") else "weekly")
        )
        slots[slot] = {
            "used_percent": pct,
            "window_seconds": mins * 60 if mins is not None else None,
            "reset_at": reset_iso,
        }

    if not slots:
        return None
    out: dict[str, Any] = {"slots": slots}
    if active_limit:
        out["active_limit"] = active_limit
    if "x-codex-credits-has-credits" in low:
        out["has_credits"] = low["x-codex-credits-has-credits"].strip().lower() == "true"
    return out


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
        self._cached_at: float = 0.0
        self._cached_preflight: dict[str, Any] | None = None

    def invalidate(self) -> None:
        with self._lock:
            self._cached_at = 0.0
            self._cached_preflight = None

    def preflight(self, *, use_cache: bool = True) -> dict[str, Any]:
        """Lightweight quota check for Plane 2 admission and failover decisions."""
        now = time.monotonic()
        if use_cache:
            with self._lock:
                if self._cached_preflight is not None and (now - self._cached_at) < self.cache_ttl:
                    return dict(self._cached_preflight)

        allowed: bool | None = None
        limit_reached: bool | None = None
        primary_used_pct: float | None = None
        secondary_used_pct: float | None = None
        five_hour_window: dict[str, Any] | None = None
        weekly_window: dict[str, Any] | None = None
        plan_type: str | None = None
        rate_limit_type: str | None = None
        source = "none"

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
                parsed = _parse_window_entry(win)
                if parsed is not None:
                    slot, info = parsed
                    if info["window_seconds"] is None:
                        # Fall back to positional hint only when duration is absent.
                        slot = "five_hour" if fallback_name == "primary" else "weekly"
                    if slot == "five_hour":
                        five_hour_window = info
                    else:
                        weekly_window = info

        try:
            wham = self.backend.get_usage()
            source = "wham_usage"
            plan_type = wham.get("plan_type")
            rl = wham.get("rate_limit") if isinstance(wham.get("rate_limit"), dict) else {}
            if "allowed" in rl:
                allowed = bool(rl["allowed"])
            if "limit_reached" in rl:
                limit_reached = bool(rl["limit_reached"])
            pw = rl.get("primary_window") if isinstance(rl.get("primary_window"), dict) else {}
            sw = rl.get("secondary_window") if isinstance(rl.get("secondary_window"), dict) else {}
            _ingest_windows([("primary", pw), ("secondary", sw)])
            rate_limit_type = wham.get("rate_limit_reached_type")
        except BridgeError:
            try:
                asb_rl = self.asb.read_account_rate_limits()
                source = "asb_rate_limits"
                rl = asb_rl.get("rateLimits") if isinstance(asb_rl.get("rateLimits"), dict) else asb_rl
                pw = rl.get("primary") if isinstance(rl.get("primary"), dict) else {}
                sw = rl.get("secondary") if isinstance(rl.get("secondary"), dict) else {}
                _ingest_windows([("primary", pw), ("secondary", sw)])
                if primary_used_pct is not None:
                    allowed = primary_used_pct < 100.0
                    limit_reached = primary_used_pct >= 100.0
            except BridgeError:
                pass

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
                        five_hour_window = slots["five_hour"]
                    if weekly_window is None and "weekly" in slots:
                        weekly_window = slots["weekly"]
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
            "allowed": True if allowed is None else allowed,
            "limit_reached": False if limit_reached is None else limit_reached,
            "primary_used_percent": primary_used_pct,
            "secondary_used_percent": secondary_used_pct,
            "five_hour_window": five_hour_window,
            "weekly_window": weekly_window,
            "rate_limit_reached_type": rate_limit_type,
        }
        if inline_parsed:
            snap["inline_headers"] = inline_parsed
        with self._lock:
            self._cached_at = now
            self._cached_preflight = dict(snap)
        return snap

    def snapshot(
        self,
        *,
        include_history: bool = False,
        include_breakdown: bool = False,
        include_flags: bool = False,
    ) -> dict[str, Any]:
        """Full multi-source quota & hidden Dot signals report."""
        out: dict[str, Any] = {
            "preflight": self.preflight(use_cache=False),
            "dot_hidden_quota_signals": self.ledger.recent_dot_signals(since="24h"),
        }
        try:
            out["wham_usage"] = self.backend.get_usage()
        except BridgeError as exc:
            out["wham_usage_error"] = str(exc)
        try:
            out["asb_rate_limits"] = self.asb.read_account_rate_limits()
        except BridgeError as exc:
            out["asb_rate_limits_error"] = str(exc)
        try:
            out["reset_credits"] = self.backend.get_rate_limit_reset_credits()
        except BridgeError as exc:
            out["reset_credits_error"] = str(exc)
        if include_history:
            try:
                out["plan_limit_history"] = self.backend.get_plan_limit_history()
            except BridgeError as exc:
                out["plan_limit_history_error"] = str(exc)
        if include_breakdown:
            try:
                out["daily_token_breakdown"] = self.backend.get_daily_workspace_user_token_usage_breakdown()
            except BridgeError as exc:
                out["daily_token_breakdown_error"] = str(exc)
        if include_flags:
            try:
                out["account_plan_flags"] = self.backend.get_account_plan_flags()
            except BridgeError as exc:
                out["account_plan_flags_error"] = str(exc)
        return out
