# SPDX-License-Identifier: 0BSD
"""Token usage readers: Codex rollouts, the bridge ledger and Claude Code transcripts.

Each reader yields the same normalized `UsageRecord`. Token fields are table semantics:

- `input`: uncached input. OpenAI-style `input_tokens` INCLUDES cached and cache-write tokens,
  so Codex input = input_tokens - cached_input_tokens - cache_write_input_tokens (clamped at 0).
  Anthropic `input_tokens` already excludes cache tokens and is used as is.
- `cached_input`: cache reads. `cache_write`: cache creation (`cache_write_1h` is the 1-hour
  subset, priced separately when the price list has a rate for it).
- `output`: includes reasoning; `reasoning` is the informational subset.
- `total` = input + cached_input + cache_write + output.

Identifiers (session, thread, turn, message ids) only ever leave this module hashed.

Parsed files are cached in a versioned JSON index (path + size + mtime_ns -> parsed rows) so a
repeat run only re-reads files that changed.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .windows_console import BACKGROUND
from .analytics import STATE_DIR_NAME, AnalyticsLedger, hash_id, response_digest
from .credits import CODEX_CREDIT_NAMES, workspace_exhausted
from .fileio import atomic_write_text
from .pricing import context_tier
from .registry import process as bridge_env

INDEX_SCHEMA_VERSION = 1
# Reparse both v7 layouts for provider categories and workspace refusal events.
CODEX_PARSER_VERSION = 8
CLAUDE_PARSER_VERSION = 5
CODEX_INDEX_FILENAME = "usage-index.json"
CLAUDE_INDEX_FILENAME = "usage-index-claude.json"
CONVERSATION = "conversation:"
UNKNOWN_MODEL = "unknown"
DECOMPRESS_TIMEOUT_SECONDS = 120
_ROLLOUT_TYPES = (b'"token_usage_record"', b'"token_count"', b'"turn_context"', b'"session_meta"', b'"error"')


_DOT_CREDIT_HINTS = {
    "worker",
    "dot_worker",
    "dot_worker_shared",
    "dot_coordinator",
    "dot",
    "room",
    "dot_room",
    "dots",
    "forked_dot_thread",
    "shared_dot_thread",
    "dot_credits",
}
_CODEX_CREDIT_HINTS = CODEX_CREDIT_NAMES | {"codex-review", "codex-subagent", "codex_credits"}


def ledger_credit(route, event):
    # A gateway can use either backend. A configured pool digest proves neither.
    hints = (
        route,
        event.get("billing_basis"),
        event.get("route"),
        event.get("provider"),
        event.get("model_provider"),
    )
    dot = codex = False
    for value in hints:
        if isinstance(value, str):
            dot |= value in _DOT_CREDIT_HINTS
            codex |= value in _CODEX_CREDIT_HINTS
    if dot == codex:
        return "Unknown"
    return "Dot" if dot else "Codex"


def credit_pool(rec):
    """Keep unmatched gateway estimates out of the evidence-only pool view."""
    return rec.ledger_payer or ledger_credit(rec.route, {})


def conversation_key(row: dict[str, Any]) -> str:
    """The session key of a gateway conversation, for rows that no local session explains.

    The Messages route has none: its worker conversation is not the client's own session.
    """
    conv = row.get("conv")
    return CONVERSATION + conv if isinstance(conv, str) and conv and row.get("surface") != "messages" else ""


@dataclass(slots=True)
class UsageRecord:
    ts: str  # ISO-8601 UTC of the first event in the bucket
    source: str  # "codex" | "bridge" | "claude"
    profile: str
    model: str
    effort: str | None
    route: str | None
    input: int
    cached_input: int
    cache_write: int
    output: int
    reasoning: int | None
    total: int
    session_key: str
    turn_key: str
    cache_write_1h: int = 0
    requests: int = 1
    ctx_tier: int | None = 0
    estimated: bool = False
    response_key: str = ""
    cache_known: bool = True
    measured_input: int | None = None
    legacy: bool = False
    tier_tokens: dict | None = None
    rollout_provider: str | None = None

    # None means unmatched. "Unknown" means inconclusive evidence and prevents guessing.
    ledger_payer: str | None = None

    @property
    def attribution(self) -> tuple[str, str]:
        """Use ledger evidence, including uncertainty, before any provider estimate."""
        if self.ledger_payer is not None:
            return self.ledger_payer, "ledger"
        if self.source == "claude":
            return "Claude", "provider"
        if self.source == "codex" and self.rollout_provider == "dot_bridge":
            return "Dot", "provider default"
        if self.source == "codex" and self.rollout_provider != "openai":
            return "Unknown", "unknown provider"
        return credit_pool(self), "provider" if self.source == "codex" else "ledger"

    @property
    def payer(self) -> str:
        return self.attribution[0].lower()

    def cost(self, book):
        if self.total != self.input + self.cached_input + self.cache_write + self.output:
            return None
        if isinstance(self.tier_tokens, dict) and self.tier_tokens:
            from .pricing import merge_buckets

            checked = {}
            merge_buckets(checked, [{"tier_tokens": self.tier_tokens}])
            buckets = checked.get("tier_tokens", {})
            if buckets and sum(sum(b.values()) for b in buckets.values()) == self.total:
                costs = [book.cost(self.model, ctx_tier=int(t), cache_write_1h=0, **b) for t, b in buckets.items()]
                return sum(costs) if all(value is not None for value in costs) else None
        return book.cost(
            self.model,
            input_tokens=self.input,
            cache_read=self.cached_input,
            cache_write=self.cache_write,
            cache_write_1h=self.cache_write_1h,
            output=self.output,
            ctx_tier=self.ctx_tier or 0,
        )

    def to_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__slots__} | {"payer": self.payer}


@dataclass
class ScanStats:
    files_total: int = 0
    files_parsed: int = 0
    files_cached: int = 0
    files_undecodable: int = 0
    bad_lines: int = 0
    duplicates_dropped: int = 0
    unkeyed: int = 0
    scope: dict[str, Any] = field(default_factory=dict)
    ledger_rows: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _iso_from_epoch(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch, tz=dt.UTC).isoformat().replace("+00:00", "Z")


def _epoch_from_iso(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.timestamp()


def _int(val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return 0
    return max(0, int(val))


# --------------------------------------------------------------------------- decompression seam


def _decoder_stdlib() -> Callable[[Path], bytes] | None:
    try:
        from compression import zstd  # type: ignore[import-not-found]  # Python 3.14+ only
    except ImportError:
        return None
    return lambda p: zstd.decompress(p.read_bytes())


def _decoder_zstandard() -> Callable[[Path], bytes] | None:
    try:
        import zstandard  # type: ignore[import-not-found]  # optional; not a declared dependency
    except ImportError:
        return None

    def _dec(p: Path) -> bytes:
        with p.open("rb") as fh:
            return zstandard.ZstdDecompressor().stream_reader(fh).read()

    return _dec


def _decoder_cli() -> Callable[[Path], bytes] | None:
    zstd_bin = shutil.which("zstd")
    if zstd_bin:
        return lambda p: _run_decoder([zstd_bin, "-dc", "--", str(p)])
    seven = shutil.which("7z") or shutil.which("7za")
    if seven:
        return lambda p: _run_decoder([seven, "e", "-so", "-bd", "-tzstd", "--", str(p)])
    return None


def _run_decoder(argv: list[str]) -> bytes:
    proc = subprocess.run(argv, capture_output=True, timeout=DECOMPRESS_TIMEOUT_SECONDS, check=False, **BACKGROUND)
    if proc.returncode != 0:
        raise OSError(f"{Path(argv[0]).name} exited {proc.returncode}")
    return proc.stdout


_ZSTD_DECODER: list[Callable[[Path], bytes] | None] = []


def zstd_decoder() -> Callable[[Path], bytes] | None:
    """First available of: stdlib compression.zstd, zstandard, `zstd` CLI, 7-Zip CLI."""
    if not _ZSTD_DECODER:
        found = None
        for probe in (_decoder_stdlib, _decoder_zstandard, _decoder_cli):
            found = probe()
            if found is not None:
                break
        _ZSTD_DECODER.append(found)
    return _ZSTD_DECODER[0]


class UndecodableError(OSError):
    """A compressed file with no decoder available; never cached, retried next run."""


def read_bytes(path: Path) -> bytes:
    if path.name.endswith(".zst"):
        dec = zstd_decoder()
        if dec is None:
            raise UndecodableError(f"no zstd decoder for {path.name}")
        return dec(path)
    return path.read_bytes()


# --------------------------------------------------------------------------- index cache


class UsageIndex:
    """Versioned JSON cache: absolute path -> {size, mtime_ns, parser, ...parsed payload}."""

    def __init__(self, path: Path, *, kind: str, parser_version: int) -> None:
        self.path = path
        self.kind = kind
        self.parser_version = parser_version
        self.files: dict[str, dict[str, Any]] = {}
        self.dirty = False
        self._load()

    def _load(self) -> None:
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        if (
            isinstance(data, dict)
            and data.get("schema_version") == INDEX_SCHEMA_VERSION
            and data.get("kind") == self.kind
            and data.get("parser_version") == self.parser_version
            and isinstance(data.get("files"), dict)
        ):
            self.files = data["files"]

    def get(self, path: Path, st: os.stat_result) -> dict[str, Any] | None:
        entry = self.files.get(str(path))
        if entry and entry.get("size") == st.st_size and entry.get("mtime_ns") == st.st_mtime_ns:
            return entry
        return None

    def put(self, path: Path, st: os.stat_result, payload: dict[str, Any]) -> None:
        self.files[str(path)] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, **payload}
        self.dirty = True

    def prune(self, roots: Iterable[Path], keep: set[str]) -> None:
        """Drop entries under scanned roots whose files are gone; leave other roots untouched."""
        prefixes = tuple(os.path.normcase(str(r)) + os.sep for r in roots)
        for key in list(self.files):
            if key not in keep and os.path.normcase(key).startswith(prefixes):
                del self.files[key]
                self.dirty = True

    def save(self) -> None:
        if not self.dirty:
            return
        body = {
            "schema_version": INDEX_SCHEMA_VERSION,
            "kind": self.kind,
            "parser_version": self.parser_version,
            "files": self.files,
        }
        # dumps is the one-shot C encoder; json.dump streams through Python and is ~5x slower here.
        atomic_write_text(self.path, json.dumps(body, separators=(",", ":")))
        self.dirty = False


class _Progress:
    """Throttled stderr progress for first-time indexing; silent when stderr is not a terminal."""

    def __init__(self, label: str, total: int) -> None:
        self.label = label
        self.total = total
        self.enabled = bool(getattr(sys.stderr, "isatty", lambda: False)()) and total > 0
        self.last = 0.0
        self.shown = False

    def tick(self, done: int) -> None:
        now = time.monotonic()
        if self.enabled and now - self.last > 0.5:
            self.last = now
            self.shown = True
            sys.stderr.write(f"\rindexing {self.label}: {done}/{self.total} files")
            sys.stderr.flush()

    def close(self) -> None:
        if self.shown:
            sys.stderr.write("\r" + " " * 60 + "\r")
            sys.stderr.flush()


# --------------------------------------------------------------------------- Codex rollouts


@dataclass(frozen=True)
class CodexHome:
    profile: str
    codex_home: Path


def gateway_token_counts(usage):
    """Keep measured counters, including a total when the service reports only that."""
    if not usage or usage.get("estimated") or usage.get("usage_unknown"):
        return {}
    reported = {
        "input_tokens": usage["input_tokens"] if usage.get("input_tokens") is not None else usage.get("prompt_tokens"),
        "output_tokens": usage["output_tokens"]
        if usage.get("output_tokens") is not None
        else usage.get("completion_tokens"),
        "total_tokens": usage.get("total_tokens"),
    }
    counts = {name: value for name, value in reported.items() if type(value) is int and value >= 0}
    if counts and "total_tokens" not in counts:
        counts["total_tokens"] = sum(counts.values())
    return counts


def _usage_files(root, pattern, warnings):
    def failed(exc):
        if warnings is not None:
            warnings.append("Cannot scan a usage directory. Check file permissions and retry dot_bridge usage.")

    for folder, _, names in root.walk(on_error=failed):
        for name in names:
            path = folder / name
            if path.match(pattern):
                if path.is_file():
                    yield path
                else:
                    failed(None)


def discover_rollouts(codex_home: Path, *, warnings=None) -> list[Path]:
    """Rollouts under sessions/ and archived_sessions/, one per rollout name.

    Codex compresses old rollouts to `.jsonl.zst` and moves archived ones; when the same rollout
    exists twice the uncompressed copy wins (a compressed sibling may still be being written),
    then the most recently modified.
    """
    best: dict[str, tuple[tuple[int, int], Path]] = {}
    for sub in ("sessions", "archived_sessions"):
        root = codex_home / sub
        if not root.is_dir():
            continue
        for p in _usage_files(root, "rollout-*.jsonl*", warnings):
            name = p.name
            if not (name.endswith(".jsonl") or name.endswith(".jsonl.zst")):
                continue
            stem = name[: -len(".zst")] if name.endswith(".zst") else name
            try:
                mtime = p.stat().st_mtime_ns
            except OSError:
                if warnings is not None:
                    warnings.append("Cannot inspect a rollout. Check file permissions and retry dot_bridge usage.")
                continue
            rank = (0 if name.endswith(".zst") else 1, mtime)
            if stem not in best or rank > best[stem][0]:
                best[stem] = (rank, p)
    return sorted(p for _, p in best.values())


def _route_for_session(meta: dict[str, Any]) -> str:
    if str(meta.get("model_provider") or "") == "dot_bridge":
        return "gateway"
    src = str(meta.get("thread_source") or "")
    if src == "subagent":
        return "codex-subagent"
    if src == "guardian_review":
        return "codex-review"
    if meta.get("parent_thread_id"):
        return "codex-subagent"
    return "codex"


def parse_rollout(data: bytes) -> dict[str, Any]:
    """Keep responses individually joinable. Bucket only unkeyed events together.

    Counting rule (no double counting):
    - `token_usage_record` lines are per-response usage. Each is counted once, deduped by
      response_id within the file, attributed to its own `model`.
    - `event_msg/token_count` carries cumulative `total_token_usage` and repeats the same totals
      (e.g. after a rate-limit refresh). It is counted only as the delta from the previous
      token_count's total, and only when no token_usage_record arrived since that previous
      token_count (Codex writes the record first, then the token_count, for the same response).
      Older rollouts have token_count only, so the deltas are the sole source there.
    - The first token_count in a file counts `last_token_usage`, not the cumulative total: a
      resumed or forked thread starts a new file with the previous file's total carried over.
    - A cumulative total that goes backwards is treated as a reset: `last_token_usage` counts.
    - token_count usage is attributed to the model of the latest preceding `turn_context`.
    - A token_count whose input and output deltas are both zero counts nothing (carried-over
      totals arrive with an all-zero `last_token_usage`).
    - Usage seen before the first `turn_context` with no model of its own (a compaction replayed
      at the start of a forked or review thread) is attributed to the file's first turn model.
    """
    buckets: dict[tuple[Any, ...], list[Any]] = {}
    meta: dict[str, Any] = {}
    session_key = ""
    model = UNKNOWN_MODEL
    first_model: str | None = None
    effort: str | None = None
    turn_key = ""
    turn_keys: set[str] = set()
    workspace_refusals = []
    seen_responses: set[str] = set()
    record_since_tc = False
    prev_total: dict[str, int] | None = None
    bad = 0

    def add(ts_raw: Any, mdl: str, usage: dict[str, int], tkey: str, digest: str = "") -> None:
        nonlocal bad
        epoch = _epoch_from_iso(ts_raw)
        if epoch is None:
            bad += 1
            return
        # A reset can split two events in one turn, even within the same hour.
        inp = usage["input_tokens"]
        cached = min(usage["cached_input_tokens"], inp)
        cw = min(usage["cache_write_input_tokens"], max(0, inp - cached))
        tier = context_tier(inp)
        key = (epoch, tkey, mdl, effort, tier, digest, usage["cache_known"])
        b = buckets.get(key)
        if b is None:
            b = buckets[key] = [epoch, 0, 0, 0, 0, 0, 0]
        b[0] = min(b[0], epoch) if b[0] else epoch
        b[1] += 1
        b[2] += inp - cached - cw
        b[3] += cached
        b[4] += cw
        b[5] += usage["output_tokens"]
        b[6] = b[6] + usage["reasoning_output_tokens"] if b[6] is not None and usage["reasoning_known"] else None

    def usage_of(raw: Any) -> dict[str, int] | None:
        if not isinstance(raw, dict):
            return None
        values = {
            k: _int(raw.get(k))
            for k in (
                "input_tokens",
                "cached_input_tokens",
                "cache_write_input_tokens",
                "output_tokens",
                "reasoning_output_tokens",
                "total_tokens",
            )
        }

        reasoning = raw.get("reasoning_output_tokens")
        values["reasoning_known"] = int(type(reasoning) is int and reasoning >= 0)
        values["cache_known"] = int(raw.get("cached_input_tokens") is not None)
        return values

    for line in data.splitlines():
        if not line.strip() or not any(t in line for t in _ROLLOUT_TYPES):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if not isinstance(obj, dict):
            bad += 1
            continue
        typ = obj.get("type")
        payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
        if typ == "session_meta":
            if not meta:
                meta = payload
                session_key = hash_id(payload.get("id") or payload.get("session_id"))
        elif typ == "turn_context":
            model = str(payload.get("model") or model)
            if first_model is None and model != UNKNOWN_MODEL:
                first_model = model
            effort = str(payload["effort"]) if payload.get("effort") else effort
            turn_key = hash_id(payload.get("turn_id"))
            if turn_key:
                turn_keys.add(turn_key)
        elif typ == "token_usage_record":
            usage = usage_of(payload.get("usage"))
            if usage is None:
                bad += 1
                continue
            rid = str(payload.get("response_id") or "")
            if rid and rid in seen_responses:
                record_since_tc = True
                continue
            if rid:
                seen_responses.add(rid)
            tkey = hash_id(payload.get("turn_id")) or turn_key
            if tkey:
                turn_keys.add(tkey)
            add(obj.get("timestamp"), str(payload.get("model") or model), usage, tkey, response_digest(rid))
            record_since_tc = True
        elif typ == "event_msg" and payload.get("type") == "error":
            if workspace_exhausted(payload) and (stamp := _epoch_from_iso(obj.get("timestamp"))) is not None:
                workspace_refusals.append(_iso_from_epoch(stamp))
        elif typ == "event_msg" and payload.get("type") == "token_count":
            info = payload.get("info")
            if not isinstance(info, dict):
                continue  # rate-limit-only event
            total = usage_of(info.get("total_token_usage"))
            last = usage_of(info.get("last_token_usage"))
            if total is None:
                bad += 1
                continue
            if prev_total is None or any(
                total[k] < prev_total[k] for k in ("input_tokens", "output_tokens", "total_tokens")
            ):
                if last is None:
                    prev_total = total
                    record_since_tc = False
                    bad += 1
                    continue
                delta = last
            else:
                delta = {k: max(0, total[k] - prev_total[k]) for k in total}
                delta["reasoning_known"] = total["reasoning_known"] and prev_total["reasoning_known"]
                delta["cache_known"] = total["cache_known"] and prev_total["cache_known"]
            prev_total = total
            if record_since_tc:
                record_since_tc = False
                continue
            if delta["input_tokens"] > 0 or delta["output_tokens"] > 0:
                add(obj.get("timestamp"), model, delta, turn_key)

    merged: dict[tuple[Any, ...], list[Any]] = {}
    for key, b in buckets.items():
        if key[2] == UNKNOWN_MODEL and first_model:
            key = (key[0], key[1], first_model, *key[3:])
        m = merged.get(key)
        if m is None:
            merged[key] = list(b)
        else:
            m[0] = min(m[0], b[0])
            for i in range(1, len(b)):
                m[i] = m[i] + b[i] if m[i] is not None and b[i] is not None else None
    ordered = sorted(merged.items(), key=lambda kv: kv[1][0])
    rows = [[b[0], key[1], key[2], key[3], key[4], b[1], b[2], b[3], b[4], b[5], b[6]] for key, b in ordered]
    provider = meta.get("model_provider")
    return {
        "session_key": session_key,
        "route": _route_for_session(meta),
        "provider": provider if provider in ("dot_bridge", "openai") else ("custom" if provider else "unknown"),
        "workspace_refusals": workspace_refusals,
        "gateway": str(meta.get("model_provider") or "") == "dot_bridge",
        "turn_keys": sorted(turn_keys),
        "response_keys": [key[5] for key, _ in ordered],
        "cache_known": [bool(key[6]) for key, _ in ordered],
        "bad_lines": bad,
        "rows": rows,
    }


def _scan_files(
    files: list[Path],
    index: UsageIndex,
    parse: Callable[[bytes], dict[str, Any]],
    stats: ScanStats,
    label: str,
) -> Iterator[tuple[Path, dict[str, Any]]]:
    progress = _Progress(label, len(files))
    try:
        for i, path in enumerate(files):
            stats.files_total += 1
            try:
                st = path.stat()
            except OSError:
                continue
            entry = index.get(path, st)
            if entry is None:
                progress.tick(i)
                try:
                    data = read_bytes(path)
                except UndecodableError:
                    stats.files_undecodable += 1
                    continue
                except (OSError, subprocess.SubprocessError) as exc:
                    stats.warnings.append(
                        f"Could not read a usage file ({type(exc).__name__}). Check file permissions."
                    )
                    continue
                payload = parse(data)
                index.put(path, st, payload)
                entry = index.files[str(path)]
                stats.files_parsed += 1
            else:
                stats.files_cached += 1
            stats.bad_lines += int(entry.get("bad_lines") or 0)
            yield path, entry
    finally:
        progress.close()


@dataclass
class CodexScan:
    records: list[UsageRecord]
    stats: ScanStats
    workspace_refusals: list[tuple[str, str]] = field(default_factory=list)


def read_codex(homes: list[CodexHome], index: UsageIndex) -> CodexScan:
    stats = ScanStats()
    records: list[UsageRecord] = []
    roots: list[Path] = []
    keep: set[str] = set()
    refusals = []
    for number, home in enumerate(homes, 1):
        seen = set()
        roots += [home.codex_home / "sessions", home.codex_home / "archived_sessions"]
        if not any(p.is_dir() for p in roots[-2:]) or any(p.exists() and not p.is_dir() for p in roots[-2:]):
            stats.warnings.append("Missing Codex rollout directories. Check the selected profile.")
        files = discover_rollouts(home.codex_home, warnings=stats.warnings)
        keep.update(str(p) for p in files)
        for _path, entry in _scan_files(files, index, parse_rollout, stats, f"codex rollouts ({home.profile})"):
            refusals.extend((f"Member {number}", stamp) for stamp in entry.get("workspace_refusals", []))
            skey = str(entry.get("session_key") or "")
            route = str(entry.get("route") or "codex")
            for row, digest, cache_known in zip(
                entry["rows"], entry["response_keys"], entry["cache_known"], strict=True
            ):
                if digest and digest in seen:
                    stats.duplicates_dropped += 1
                    continue
                if digest:
                    seen.add(digest)
                epoch, tkey, mdl, eff, tier, reqs, inp, cached, cw, out, reasoning = row
                records.append(
                    UsageRecord(
                        ts=_iso_from_epoch(epoch),
                        source="codex",
                        profile=home.profile,
                        model=mdl,
                        effort=eff,
                        route=route,
                        rollout_provider=entry.get("provider"),
                        input=inp,
                        cached_input=cached,
                        cache_write=cw,
                        output=out,
                        reasoning=reasoning,
                        total=inp + cached + cw + out,
                        session_key=skey,
                        turn_key=tkey,
                        requests=reqs,
                        response_key=digest,
                        cache_known=cache_known,
                        ctx_tier=tier,
                    )
                )
    index.prune(roots, keep)
    if stats.files_undecodable:
        stats.warnings.append(
            f"{stats.files_undecodable} compressed rollout(s) skipped: no zstd decoder "
            "(Python 3.14+, the zstandard package, zstd or 7-Zip on PATH)"
        )
    return CodexScan(records, stats, refusals)


# --------------------------------------------------------------------------- bridge ledger


DOT_LEDGER_PLANES = frozenset({"worker", "dot_worker", "dot_worker_shared", "room"})


def historical_peaks(home, rows):
    """Join pre-bucket worker receipts by exact submission digest, within this home."""
    missing = {
        r["submission_digest"]
        for r in rows
        if r.get("submission_digest")
        and r.get("input_tokens")
        and r.get("model_calls") != 1
        and not r.get("tier_tokens")
        and r.get("peak_input_tokens") is None
        and not r.get("context")
    }
    peaks = {}
    if not missing:
        return peaks
    for path in (Path(home) / STATE_DIR_NAME / "agents").glob("*.json"):
        if len(path.stem) != 64 or any(c not in "0123456789abcdef" for c in path.stem) or path.is_symlink():
            continue
        try:
            turns = json.loads(path.read_bytes())["turns"]
            for turn in turns:
                confirmed = (turn.get("settings") or {}).get("confirmed") or {}
                members = turn.get("submission_evidence") or {}
                observed = {}
                for name, receipt in members.items():
                    key = response_digest(receipt.get("submission_id") or "")
                    if key in missing:
                        context = confirmed.get(name, {}).get("context") or {}
                        observed.setdefault(key, []).append(context.get("peak_input_tokens"))
                for key, values in observed.items():
                    if all(type(v) is int and v >= 0 for v in values):
                        peaks[key] = max(values)
                        missing.discard(key)
        except (OSError, TypeError, KeyError, AttributeError, ValueError):
            continue
        if not missing:
            break
    return peaks


def bridge_record(rec, profile, peaks=None):
    plane = str(rec.get("plane") or "unknown")
    tkey = hash_id(rec.get("turn_id"))
    skey = conversation_key(rec) or hash_id(rec.get("thread_id"))
    raw_in = _int(rec.get("input_tokens"))
    cached = 0 if rec.get("estimated_tokens") else min(_int(rec.get("cached_input_tokens")), raw_in)
    cw = min(_int(rec.get("cache_write_tokens")), max(0, raw_in - cached))
    inp = raw_in - cached - cw
    out = _int(rec.get("output_tokens"))
    if not (raw_in or out or rec.get("total_tokens")):
        return None
    context = rec.get("context")
    peak = rec.get("peak_input_tokens")
    if peak is None and isinstance(context, dict):
        peak = context.get("peak_input_tokens")
    if peak is None and peaks:
        peak = peaks.get(rec.get("submission_digest"))
    if type(peak) is not int or peak < 0:
        peak = raw_in if rec.get("model_calls") == 1 else None
    buckets = rec.get("tier_tokens")
    basis = bridge_env.get("DOT_BRIDGE_PRICING_BASIS", "per-call")
    if basis in ("cumulative", "base"):
        peak, buckets = (raw_in if basis == "cumulative" else 0), None
    elif basis != "per-call":
        from .errors import ValidationError

        raise ValidationError("DOT_BRIDGE_PRICING_BASIS accepts per-call, cumulative, or base.")
    return UsageRecord(
        ts=str(rec.get("ts") or ""),
        source="bridge",
        profile=str(rec.get("profile") or profile),
        model=str(rec.get("model") or "").strip() or UNKNOWN_MODEL,
        effort=str(rec["effort"]) if rec.get("effort") else None,
        route=plane,
        ledger_payer=ledger_credit(plane, rec),
        input=inp,
        cached_input=cached,
        cache_write=cw,
        output=out,
        reasoning=_int(rec["reasoning_tokens"]) if rec.get("reasoning_tokens") is not None else None,
        total=_int(rec.get("total_tokens")) or raw_in + out,
        response_key=rec.get("response_digest") or "",
        legacy=not (rec.get("response_digest") or rec.get("submission_digest")),
        cache_known=rec.get("cached_input_tokens") is not None and not rec.get("estimated_tokens"),
        measured_input=rec.get("measured_input_tokens"),
        session_key=skey,
        turn_key=tkey,
        ctx_tier=context_tier(peak) if peak is not None else 0 if rec.get("input_tokens") is not None else None,
        tier_tokens=buckets,
        estimated=bool(rec.get("estimated_tokens")),
    )


def month_bounds(ts: float) -> tuple[int, int]:
    """(start, end) epoch seconds of the UTC calendar month holding `ts`."""
    day = dt.datetime.fromtimestamp(ts, dt.UTC)
    start = dt.datetime(day.year, day.month, 1, tzinfo=dt.UTC)
    end = dt.datetime(day.year + (day.month == 12), day.month % 12 + 1, 1, tzinfo=dt.UTC)
    return int(start.timestamp()), int(end.timestamp())


def monthly_dot_estimate(home, start=None, *, records=None):
    from .pricing import load_pricebook

    start, end = month_bounds(time.time() if start is None else start)
    from .errors import ValidationError

    window = {"start": _iso_from_epoch(start), "end": _iso_from_epoch(end)}
    try:
        if bridge_env.get("DOT_BRIDGE_PRICING_BASIS", "per-call") not in ("per-call", "cumulative", "base"):
            raise ValidationError("DOT_BRIDGE_PRICING_BASIS accepts per-call, cumulative, or base.")
        book = load_pricebook(Path(home) / ".dot_bridge", offline=True)
    except (ValidationError, OSError) as exc:
        return {"cost_usd": None, "status": "unavailable", "window": window, "error": str(exc)}
    costs = []
    unpriced = False
    # Resolve terminal replays before applying the window, as the usage report does.
    rows = [
        row
        for row in (AnalyticsLedger(Path(home)).read_records() if records is None else records)
        if row.get("plane") in DOT_LEDGER_PLANES
        and not row.get("probe")
        and (at := _epoch_from_iso(row.get("ts"))) is not None
        and start <= at < end
    ]
    peaks = historical_peaks(home, rows)
    without_tier_evidence = 0
    for row in rows:
        executed = row.get("status") in ("completed", "tool_pause") or any(
            row.get(k) for k in ("turn_id", "model_calls", "server_duration_ms")
        )
        if row.get("usage_partial") or (
            row.get("usage_known") is False and executed and row.get("status") != "started"
        ):
            unpriced = True
        if rec := bridge_record(row, "default", peaks):
            cost = rec.cost(book)
            if cost is None:
                unpriced = True
            else:
                costs.append(cost)
                context = row.get("context")
                if (
                    row.get("model_calls") != 1
                    and not row.get("tier_tokens")
                    and row.get("peak_input_tokens") is None
                    and not (isinstance(context, dict) and context.get("peak_input_tokens") is not None)
                    and row.get("submission_digest") not in peaks
                ):
                    without_tier_evidence += 1
    return {
        "rows_without_tier_evidence": without_tier_evidence,
        "cost_usd": round(sum(costs), 6) if costs else None,
        "status": ("partial" if unpriced else "estimated") if costs else "unavailable",
        "window": window,
    }


def read_bridge(codex_home: Path, profile: str) -> tuple[list[UsageRecord], ScanStats]:
    """Read all ledger usage. Only the combined report can remove matched responses."""
    stats = ScanStats()
    records: list[UsageRecord] = []
    ledger = AnalyticsLedger(codex_home)
    stats.ledger_rows = ledger.read_records(scope=stats.scope, with_turn_starts=True)
    if not stats.ledger_rows and not stats.scope.get("segments") and not stats.scope.get("read_error"):
        stats.scope["missing"] = True
    peaks = historical_peaks(codex_home, stats.ledger_rows)
    for rec in stats.ledger_rows:
        stats.files_total = 1
        if record := bridge_record(rec, profile, peaks):
            records.append(record)
    return records, stats


# --------------------------------------------------------------------------- Claude Code transcripts


@dataclass(frozen=True)
class ClaudeDir:
    profile: str
    projects: Path


def discover_claude_dirs(
    explicit: list[str] | None = None, *, home: Path | None = None, warnings: list[str] | None = None
) -> list[ClaudeDir]:
    """`--claude-dir` values, else ~/.claude plus every ~/claude-profiles/*/.claude."""
    base = home or Path.home()
    candidates: list[Path] = []
    if explicit:
        candidates = [Path(os.path.expandvars(os.path.expanduser(e))) for e in explicit]
    else:
        env_dir = bridge_env.get("CLAUDE_CONFIG_DIR")
        if env_dir:
            candidates.append(Path(env_dir))
        candidates.append(base / ".claude")
        prof_root = base / "claude-profiles"
        if prof_root.is_dir():
            candidates += sorted(p / ".claude" for p in prof_root.iterdir() if p.is_dir())
    out: list[ClaudeDir] = []
    seen: set[str] = set()
    for c in candidates:
        projects = c if c.name == "projects" else c / "projects"
        root = projects.parent
        if not projects.is_dir():
            if warnings is not None and (explicit or c == candidates[0] and bridge_env.get("CLAUDE_CONFIG_DIR")):
                warnings.append("Missing Claude projects directory. Check each --claude-dir.")
            continue
        key = os.path.normcase(str(projects.resolve()))
        if key in seen:
            continue
        seen.add(key)
        if root.name != ".claude":
            profile = root.name
        elif os.path.normcase(str(root.resolve())) == os.path.normcase(str((base / ".claude").resolve())):
            profile = "default"
        else:
            profile = root.parent.name  # ~/claude-profiles/<name>/.claude, or any <name>/.claude
        out.append(ClaudeDir(profile=profile, projects=projects.resolve()))
    return out


def parse_claude_transcript(data: bytes) -> dict[str, Any]:
    """Per-message usage rows from one Claude Code transcript.

    An assistant message is split across one line per content block, each repeating the same
    usage. Resumed sessions copy earlier messages into a new file. Hash the bridge
    response or native (message.id, requestId) pair to drop copies across files.
    Keep unkeyed usage and skip synthetic messages.
    """
    rows: list[list[Any]] = []
    seen: set[str] = set()
    bad = 0
    responses = {}
    reasoning = {}
    for line in data.splitlines():
        if b'"usage"' not in line or b'"assistant"' not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if not isinstance(obj, dict) or obj.get("type") != "assistant":
            continue
        msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        usage = msg.get("usage")
        model = str(msg.get("model") or "")
        if not isinstance(usage, dict) or not model or model == "<synthetic>":
            continue
        mid, rid = msg.get("id"), obj.get("requestId")
        bridge = isinstance(mid, str) and mid.startswith("msg_resp_")
        # Bridge response identifiers are unique even if the client omitted requestId.
        key = hash_id(mid) if bridge else hash_id(f"{mid}:{rid}") if mid and rid else ""
        if key:
            candidate = key + (hash_id(obj.get("sessionId")) if bridge else "")
            if candidate in seen:
                continue
            seen.add(candidate)
        inp = _int(usage.get("input_tokens"))
        cr = _int(usage.get("cache_read_input_tokens"))
        cw = _int(usage.get("cache_creation_input_tokens"))
        detail = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
        cw1h = min(cw, _int(detail.get("ephemeral_1h_input_tokens")))
        out = _int(usage.get("output_tokens"))
        epoch = _epoch_from_iso(obj.get("timestamp"))
        if epoch is None:
            bad += 1
            continue
        side = 1 if obj.get("isSidechain") else 0
        if bridge:
            responses[str(len(rows))] = [response_digest(mid.removeprefix("msg_")), hash_id(obj.get("sessionId"))]
        count = usage.get("reasoning_output_tokens")
        if type(count) is int and 0 <= count <= out:
            reasoning[str(len(rows))] = count
        rows.append([key, epoch, model, side, context_tier(inp + cr + cw), inp, cr, cw, cw1h, out])
    return {"bad_lines": bad, "rows": rows, "responses": responses, "reasoning": reasoning}


def read_claude(dirs: list[ClaudeDir], index: UsageIndex) -> tuple[list[UsageRecord], ScanStats]:
    stats = ScanStats()
    owner: set[str] = set()
    sessions: dict[str, set[str]] = {}
    buckets: dict[tuple[Any, ...], list[Any]] = {}
    keep: set[str] = set()
    for cdir in dirs:
        files = sorted(_usage_files(cdir.projects, "*.jsonl", stats.warnings))
        keep.update(str(p) for p in files)
        for path, entry in _scan_files(files, index, parse_claude_transcript, stats, f"claude ({cdir.profile})"):
            session_key = hash_id(path.stem)
            for index_in_file, row in enumerate(entry.get("rows") or []):
                response, session = entry.get("responses", {}).get(str(index_in_file), ("", ""))
                key, epoch, model, side, tier, inp, cr, cw, cw1h, out = row
                if response:
                    sessions.setdefault(response, set()).add(session or session_key)
                if key:
                    if key in owner:
                        stats.duplicates_dropped += 1
                        continue
                    owner.add(key)
                else:
                    stats.unkeyed += 1
                bkey = (
                    cdir.profile,
                    session or session_key,
                    epoch,
                    model,
                    side,
                    tier,
                    response,
                    key if response else "",
                )
                b = buckets.get(bkey)
                if b is None:
                    b = buckets[bkey] = [epoch, 0, 0, 0, 0, 0, 0, 0]
                b[0] = min(b[0], epoch)
                b[1] += 1
                b[2] += inp
                b[3] += cr
                b[4] += cw
                b[5] += cw1h
                b[6] += out
                count = entry.get("reasoning", {}).get(str(index_in_file))
                b[7] = b[7] + count if b[7] is not None and count is not None else None
    index.prune([d.projects for d in dirs], keep)
    conflicts = {key for key, claims in sessions.items() if len(claims) > 1}
    if conflicts:
        stats.warnings.append(
            "Multiple Claude sessions claim the same response. Check transcripts before assigning costs."
        )
    records = [
        UsageRecord(
            ts=_iso_from_epoch(b[0]),
            source="claude",
            profile=profile,
            model=model,
            effort=None,
            route="claude-subagent" if side else "claude-code",
            response_key=response,
            input=b[2],
            cached_input=b[3],
            cache_write=b[4],
            cache_write_1h=b[5],
            output=b[6],
            reasoning=b[7],
            total=b[2] + b[3] + b[4] + b[6],
            session_key="" if response in conflicts else session_key,
            turn_key="",
            requests=b[1],
            ctx_tier=tier,
        )
        for (profile, session_key, _epoch, model, side, tier, response, _key), b in buckets.items()
    ]
    return records, stats


def state_dir(codex_home: Path) -> Path:
    return codex_home / STATE_DIR_NAME
