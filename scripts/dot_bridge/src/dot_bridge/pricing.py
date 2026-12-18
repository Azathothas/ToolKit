# SPDX-License-Identifier: 0BSD
"""Per-model token pricing for usage reports, behind one seam.

Rates are USD per 1M tokens: input (uncached), cache_read, cache_write, cache_write_1h, output,
plus optional long-context tiers keyed by prompt-size threshold in tokens. Sources, highest
priority first:

1. `$CODEX_HOME/.dot_bridge/pricing.json`: user overrides (schema below, validated, fails loud).
2. `$CODEX_HOME/.dot_bridge/pricing-cache.json`: a reduced copy of LiteLLM's public price list,
   refreshed with `--refresh-pricing`, or when older than 7 days and the network is allowed.
3. BUNDLED: models copied verbatim from that list (see BUNDLED_VERIFIED). Never invented.

An unknown model has no price: cost is None and renders as `Unpriced`, never as 0.

Override schema (`pricing.json`)::

    {"schema_version": 1,
     "models": {"my-model": {"input": 2.0, "cache_read": 0.2, "cache_write": 2.5,
                             "cache_write_1h": 4.0, "output": 10.0,
                             "tiers": {"272000": {"input": 4.0, "output": 15.0}}}}}

`input` and `output` are required; the cache rates fall back to `input` (no discount assumed),
`cache_write_1h` to `cache_write`. A tier applies to requests whose prompt exceeds its threshold.

SPDX-License-Identifier: 0BSD
"""

from __future__ import annotations

import datetime as dt
import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import BridgeError, ValidationError
from .fileio import atomic_write_text

PRICING_SCHEMA_VERSION = 1
PRICING_OVERRIDE_FILENAME = "pricing.json"
PRICING_CACHE_FILENAME = "pricing-cache.json"
LITELLM_PRICES_URL = "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
PRICING_CACHE_MAX_AGE = dt.timedelta(days=7)
PRICING_FETCH_TIMEOUT_SECONDS = 20.0
# A fetched list with fewer usable entries than this is treated as broken and not cached.
MIN_LITELLM_ENTRIES = 50

RATE_FIELDS = ("input", "cache_read", "cache_write", "cache_write_1h", "output")
TIER_RATE_FIELDS = ("input", "cache_read", "cache_write", "output")

# Prompt-size classes recorded per usage bucket. A pricing tier only applies when its threshold
# is one of these; a tier at another threshold is applied from the next class at or above it.
CONTEXT_TIER_THRESHOLDS = (32_000, 64_000, 100_000, 128_000, 200_000, 256_000, 272_000, 400_000, 512_000, 1_000_000)

_LITELLM_TIER_RE = re.compile(
    r"^(input_cost_per_token|output_cost_per_token|cache_read_input_token_cost|cache_creation_input_token_cost)"
    r"_above_(\d+)k_tokens$"
)
_LITELLM_TIER_FIELD = {
    "input_cost_per_token": "input",
    "output_cost_per_token": "output",
    "cache_read_input_token_cost": "cache_read",
    "cache_creation_input_token_cost": "cache_write",
}

# Copied from LiteLLM model_prices_and_context_window.json as fetched on BUNDLED_VERIFIED.
# USD per 1M tokens. Regenerate from a fetched list; never edit a number by hand.
BUNDLED_VERIFIED = "2026-12-14"
_T272 = "272000"
BUNDLED_PRICES: dict[str, dict[str, Any]] = {
    "gpt-5.6-sol": {
        "input": 5.0,
        "output": 30.0,
        "cache_read": 0.5,
        "cache_write": 6.25,
        "tiers": {_T272: {"cache_read": 1.0, "cache_write": 12.5, "input": 10.0, "output": 45.0}},
    },
    "gpt-6-sol": {
        "input": 2.0,
        "output": 10.0,
        "cache_read": 0.2,
        "cache_write": 2.5,
        "tiers": {_T272: {"cache_read": 0.4, "cache_write": 5.0, "input": 4.0, "output": 15.0}},
    },
    "gpt-6.1-sol": {
        "input": 2.0,
        "output": 10.0,
        "cache_read": 0.1,
        "cache_write": 2.5,
        "tiers": {_T272: {"cache_read": 0.2, "cache_write": 5.0, "input": 4.0, "output": 15.0}},
    },
    "gpt-6.2-sol": {
        "input": 2.0,
        "output": 10.0,
        "cache_read": 0.1,
        "cache_write": 2.5,
        "tiers": {_T272: {"cache_read": 0.2, "cache_write": 5.0, "input": 4.0, "output": 15.0}},
    },
    "gpt-6-astra": {
        "input": 10.0,
        "output": 50.0,
        "cache_read": 1.0,
        "cache_write": 12.5,
        "tiers": {_T272: {"cache_read": 2.0, "cache_write": 25.0, "input": 20.0, "output": 75.0}},
    },
    "gpt-6.2-astra": {
        "input": 8.0,
        "output": 40.0,
        "cache_read": 0.4,
        "cache_write": 10.0,
        "tiers": {_T272: {"cache_read": 0.8, "cache_write": 20.0, "input": 16.0, "output": 60.0}},
    },
    "gpt-6.3-astra": {
        "input": 8.0,
        "output": 40.0,
        "cache_read": 0.4,
        "cache_write": 10.0,
        "tiers": {_T272: {"cache_read": 0.8, "cache_write": 20.0, "input": 16.0, "output": 60.0}},
    },
    "gpt-6-luna": {
        "input": 0.1,
        "output": 0.5,
        "cache_read": 0.01,
        "cache_write": 0.125,
        "tiers": {_T272: {"cache_read": 0.02, "cache_write": 0.25, "input": 0.2, "output": 0.75}},
    },
    "gpt-6.1-terra": {
        "input": 1.0,
        "output": 5.0,
        "cache_read": 0.05,
        "cache_write": 1.25,
        "tiers": {_T272: {"cache_read": 0.1, "cache_write": 2.5, "input": 2.0, "output": 7.5}},
    },
    "claude-opus-5-5": {"input": 4.0, "output": 20.0, "cache_read": 0.2, "cache_write": 5.0, "cache_write_1h": 8.0},
    "claude-sonnet-5-5": {"input": 2.0, "output": 10.0, "cache_read": 0.1, "cache_write": 2.5, "cache_write_1h": 4.0},
    "claude-haiku-5-5": {
        "input": 0.1,
        "output": 0.5,
        "cache_read": 0.01,
        "cache_write": 0.125,
        "cache_write_1h": 0.2,
        "tiers": {"100000": {"cache_read": 0.05, "cache_write": 0.625, "input": 0.5, "output": 2.5}},
    },
    "claude-opus-4-8": {"input": 5.0, "output": 25.0, "cache_read": 0.5, "cache_write": 6.25, "cache_write_1h": 10.0},
    "claude-opus-5": {"input": 5.0, "output": 25.0, "cache_read": 0.5, "cache_write": 6.25, "cache_write_1h": 10.0},
    "claude-sonnet-5": {"input": 2.0, "output": 10.0, "cache_read": 0.2, "cache_write": 2.5, "cache_write_1h": 4.0},
}


def context_tier(prompt_tokens: int) -> int:
    """Largest CONTEXT_TIER_THRESHOLDS value the prompt exceeds, or 0."""
    tier = 0
    for threshold in CONTEXT_TIER_THRESHOLDS:
        if prompt_tokens > threshold:
            tier = threshold
    return tier


BUCKET_FIELDS = ("input_tokens", "cache_read", "cache_write", "output")


def call_bucket(usage):
    """Normalize one observed prompt to the disjoint counters PriceBook accepts."""
    inp = max(0, int(usage.get("input_tokens") or 0))
    cached = min(inp, max(0, int(usage.get("cached_input_tokens") or 0)))
    write = min(inp - cached, max(0, int(usage.get("cache_write_tokens") or 0)))
    counts = dict(
        input_tokens=inp - cached - write,
        cache_read=cached,
        cache_write=write,
        output=int(usage.get("output_tokens") or 0),
    )
    return {str(context_tier(inp)): counts}


def merge_buckets(target, samples):
    """Copy numeric counters only. Keep snapshots independent of future events."""
    merged = {}
    for sample in samples:
        buckets = sample.get("tier_tokens")
        if not isinstance(buckets, dict):
            return
        for key, counts in buckets.items():
            if key not in {str(n) for n in (0, *CONTEXT_TIER_THRESHOLDS)} or not isinstance(counts, dict):
                return
            row = merged.setdefault(key, dict.fromkeys(BUCKET_FIELDS, 0))
            for counter in BUCKET_FIELDS:
                value = counts.get(counter)
                if type(value) is not int or value < 0:
                    return
                row[counter] += value
    if merged:
        target["tier_tokens"] = merged


def normalize_model(name: str) -> str:
    """Canonical lookup form: no provider prefix, region prefix, date, version or `-latest` suffix."""
    n = (name or "").strip().lower()
    n = re.sub(r"\[[^\]]*\]$", "", n)  # Claude Code context suffix, e.g. "[1m]"
    if "/" in n:
        n = n.rsplit("/", 1)[1]
    n = re.sub(r"@.*$", "", n)  # Vertex "model@version"
    n = re.sub(r"^(?:(?:us|eu|apac|global|au|jp|ca)\.)?(?:openai|anthropic)\.", "", n)
    n = re.sub(r"-v\d+(?::\d+)?$", "", n)
    n = re.sub(r"-latest$", "", n)
    n = re.sub(r"-(?:20\d{6}|20\d{2}-\d{2}-\d{2})$", "", n)
    return n


def _num(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    if math.isnan(f) or math.isinf(f) or f < 0:
        return None
    return f


def rates_from_litellm(entry: Any) -> dict[str, Any] | None:
    """Reduce one LiteLLM entry to per-1M rates; None if it lacks input or output prices."""
    if not isinstance(entry, dict):
        return None
    inp = _num(entry.get("input_cost_per_token"))
    out = _num(entry.get("output_cost_per_token"))
    if inp is None or out is None:
        return None
    rates: dict[str, Any] = {"input": inp * 1e6, "output": out * 1e6}
    cr = _num(entry.get("cache_read_input_token_cost"))
    cw = _num(entry.get("cache_creation_input_token_cost"))
    cw1h = _num(entry.get("cache_creation_input_token_cost_above_1hr"))
    if cr is not None:
        rates["cache_read"] = cr * 1e6
    if cw is not None:
        rates["cache_write"] = cw * 1e6
    if cw1h is not None:
        rates["cache_write_1h"] = cw1h * 1e6
    tiers: dict[str, dict[str, float]] = {}
    for key, val in entry.items():
        m = _LITELLM_TIER_RE.match(str(key))
        price = _num(val)
        if not m or price is None:
            continue
        threshold = str(int(m.group(2)) * 1000)
        tiers.setdefault(threshold, {})[_LITELLM_TIER_FIELD[m.group(1)]] = round(price * 1e6, 6)
    if tiers:
        rates["tiers"] = {k: dict(sorted(tiers[k].items())) for k in sorted(tiers, key=int)}
    return {k: (round(v, 6) if isinstance(v, float) else v) for k, v in rates.items()}


def _validate_rates(model: str, raw: Any, *, origin: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValidationError(f"{origin}: model {model!r} must map to an object of rates.")
    unknown = set(raw) - {*RATE_FIELDS, "tiers"}
    if unknown:
        raise ValidationError(f"{origin}: model {model!r} has unknown fields {sorted(unknown)}.")
    out: dict[str, Any] = {}
    for fld in RATE_FIELDS:
        if fld in raw:
            val = _num(raw[fld])
            if val is None:
                raise ValidationError(f"{origin}: model {model!r} field {fld!r} must be a non-negative number.")
            out[fld] = val
    if "input" not in out or "output" not in out:
        raise ValidationError(f"{origin}: model {model!r} needs both 'input' and 'output' rates.")
    tiers_raw = raw.get("tiers")
    if tiers_raw is not None:
        if not isinstance(tiers_raw, dict):
            raise ValidationError(f"{origin}: model {model!r} 'tiers' must be an object.")
        tiers: dict[str, dict[str, float]] = {}
        for threshold, trates in tiers_raw.items():
            if not str(threshold).isdigit() or not isinstance(trates, dict):
                raise ValidationError(f"{origin}: model {model!r} tier {threshold!r} must be digits -> object.")
            bad = set(trates) - set(TIER_RATE_FIELDS)
            if bad:
                raise ValidationError(f"{origin}: model {model!r} tier {threshold!r} has unknown fields {sorted(bad)}.")
            clean: dict[str, float] = {}
            for fld, val in trates.items():
                num = _num(val)
                if num is None:
                    raise ValidationError(f"{origin}: model {model!r} tier {threshold!r} {fld!r} must be >= 0.")
                clean[fld] = num
            tiers[str(int(threshold))] = clean
        out["tiers"] = tiers
    return out


@dataclass(frozen=True)
class PriceSource:
    name: str  # "override" | "litellm" | "bundled"
    detail: str
    as_of: str | None


@dataclass
class PriceBook:
    """Ordered rate tables; the first table that knows a model prices it."""

    tables: list[tuple[PriceSource, dict[str, dict[str, Any]]]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    _index: list[tuple[PriceSource, dict[str, dict[str, Any]]]] | None = None
    _memo: dict[str, tuple[PriceSource, dict[str, Any]] | None] = field(default_factory=dict)

    def _indexed(self) -> list[tuple[PriceSource, dict[str, dict[str, Any]]]]:
        if self._index is None:
            built = []
            for src, table in self.tables:
                idx: dict[str, dict[str, Any]] = {}
                # Canonical keys (already normalized) win over prefixed or dated variants of the same model.
                for key in sorted(table, key=lambda k: (normalize_model(k) != k.lower(), "." in k.split("-")[0], k)):
                    idx.setdefault(normalize_model(key), table[key])
                built.append((src, idx))
            self._index = built
        return self._index

    def lookup(self, model: str | None) -> tuple[PriceSource, dict[str, Any]] | None:
        if not model:
            return None
        if model in self._memo:
            return self._memo[model]
        found: tuple[PriceSource, dict[str, Any]] | None = None
        raw = model.strip().lower()
        norm = normalize_model(model)
        for (src, table), (_, idx) in zip(self.tables, self._indexed(), strict=True):
            rates = table.get(raw) or idx.get(norm)
            if rates is not None:
                found = (src, rates)
                break
        self._memo[model] = found
        return found

    def cost(
        self,
        model: str | None,
        *,
        input_tokens: int,
        cache_read: int,
        cache_write: int,
        cache_write_1h: int,
        output: int,
        ctx_tier: int = 0,
    ) -> float | None:
        """USD cost, or None when the model is unpriced."""
        hit = self.lookup(model)
        if hit is None:
            return None
        rates = dict(hit[1])
        tiers = rates.get("tiers") or {}
        applicable = sorted((int(t) for t in tiers if int(t) <= ctx_tier), reverse=True)
        for fld in TIER_RATE_FIELDS:
            for t in applicable:
                if fld in tiers[str(t)]:
                    rates[fld] = tiers[str(t)][fld]
                    break
        r_in = rates["input"]
        r_cr = rates.get("cache_read", r_in)
        r_cw = rates.get("cache_write", r_in)
        r_cw1h = rates.get("cache_write_1h", r_cw)
        r_out = rates["output"]
        cw_5m = max(0, cache_write - cache_write_1h)
        usd = (input_tokens * r_in + cache_read * r_cr + cw_5m * r_cw + cache_write_1h * r_cw1h + output * r_out) / 1e6
        return usd

    def describe(self) -> list[dict[str, Any]]:
        return [{"source": s.name, "detail": s.detail, "as_of": s.as_of, "models": len(t)} for s, t in self.tables]


def _read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def _atomic_write_json(path: Path, data: Any) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, separators=(",", ":")))


def load_override(path: Path) -> dict[str, dict[str, Any]] | None:
    """Validated override table, None if the file is absent. A malformed file is an error."""
    if not path.is_file():
        return None
    origin = str(path)
    try:
        data = _read_json(path)
    except (OSError, ValueError) as exc:
        raise ValidationError(f"{origin}: cannot read pricing overrides ({exc}).") from exc
    if not isinstance(data, dict) or data.get("schema_version") != PRICING_SCHEMA_VERSION:
        raise ValidationError(f"{origin}: expected an object with schema_version {PRICING_SCHEMA_VERSION}.")
    unknown = set(data) - {"schema_version", "models", "note"}
    if unknown:
        raise ValidationError(f"{origin}: unknown top-level fields {sorted(unknown)}.")
    models = data.get("models")
    if not isinstance(models, dict):
        raise ValidationError(f"{origin}: 'models' must be an object.")
    return {str(k).strip().lower(): _validate_rates(str(k), v, origin=origin) for k, v in models.items()}


def reduce_litellm(raw: Any) -> dict[str, dict[str, Any]]:
    """Keep provider-unprefixed entries with usable prices; provider/ variants are reached by normalization."""
    if not isinstance(raw, dict):
        raise BridgeError("LiteLLM price list is not a JSON object.", code="pricing_invalid")
    out: dict[str, dict[str, Any]] = {}
    for key, entry in raw.items():
        if not isinstance(key, str) or "/" in key or key == "sample_spec":
            continue
        rates = rates_from_litellm(entry)
        if rates is not None:
            out[key.strip().lower()] = rates
    if len(out) < MIN_LITELLM_ENTRIES:
        raise BridgeError(
            f"LiteLLM price list has only {len(out)} usable entries; refusing to cache it.", code="pricing_invalid"
        )
    return out


def fetch_litellm(http_get: Callable[[str], bytes] | None = None) -> dict[str, dict[str, Any]]:
    if http_get is None:
        import httpx

        resp = httpx.get(LITELLM_PRICES_URL, timeout=PRICING_FETCH_TIMEOUT_SECONDS, follow_redirects=True)
        resp.raise_for_status()
        body = resp.content
    else:
        body = http_get(LITELLM_PRICES_URL)
    try:
        parsed = json.loads(body)
    except ValueError as exc:
        raise BridgeError(f"LiteLLM price list is not JSON: {exc}", code="pricing_invalid") from exc
    return reduce_litellm(parsed)


def _load_cache(path: Path) -> tuple[dict[str, dict[str, Any]], dt.datetime] | None:
    if not path.is_file():
        return None
    try:
        data = _read_json(path)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema_version") != PRICING_SCHEMA_VERSION:
        return None
    if data.get("kind") != "dot_bridge.pricing-cache" or not isinstance(data.get("models"), dict):
        return None
    try:
        fetched = dt.datetime.fromisoformat(str(data.get("fetched_at")).replace("Z", "+00:00"))
    except ValueError:
        return None
    if fetched.tzinfo is None:
        fetched = fetched.replace(tzinfo=dt.UTC)
    models = {k: v for k, v in data["models"].items() if isinstance(v, dict) and "input" in v and "output" in v}
    return models, fetched


def load_pricebook(
    state_dir: Path,
    *,
    offline: bool,
    refresh: bool = False,
    now: dt.datetime | None = None,
    http_get: Callable[[str], bytes] | None = None,
) -> PriceBook:
    """Assemble override > LiteLLM cache > bundled, refreshing the cache only when allowed."""
    if refresh and offline:
        raise ValidationError("--refresh-pricing needs the network; drop --offline.")
    current = now or dt.datetime.now(dt.UTC)
    book = PriceBook()

    override = load_override(state_dir / PRICING_OVERRIDE_FILENAME)
    if override:
        book.tables.append((PriceSource("override", PRICING_OVERRIDE_FILENAME, None), override))

    cache_path = state_dir / PRICING_CACHE_FILENAME
    cached = _load_cache(cache_path)
    stale = cached is None or (current - cached[1]) > PRICING_CACHE_MAX_AGE
    if refresh or (stale and not offline):
        try:
            fresh = fetch_litellm(http_get)
            fetched_at = current.astimezone(dt.UTC)
            _atomic_write_json(
                cache_path,
                {
                    "schema_version": PRICING_SCHEMA_VERSION,
                    "kind": "dot_bridge.pricing-cache",
                    "source_url": LITELLM_PRICES_URL,
                    "fetched_at": fetched_at.isoformat().replace("+00:00", "Z"),
                    "models": fresh,
                },
            )
            cached = (fresh, fetched_at)
        except Exception as exc:  # noqa: BLE001 - any fetch failure degrades to the stale cache or bundled table
            fallback = "stale cache" if cached else "bundled prices"
            book.warnings.append(f"pricing refresh failed ({type(exc).__name__}); using {fallback}")
            if refresh:
                msg = f"--refresh-pricing failed: {type(exc).__name__}: {exc}"
                raise BridgeError(msg, code="pricing_fetch") from exc
    if cached is not None:
        as_of = cached[1].date().isoformat()
        book.tables.append((PriceSource("litellm", "LiteLLM price list (cached)", as_of), cached[0]))
        if (current - cached[1]) > PRICING_CACHE_MAX_AGE:
            book.warnings.append(f"pricing cache is older than {PRICING_CACHE_MAX_AGE.days} days ({as_of})")

    book.tables.append((PriceSource("bundled", "bundled LiteLLM snapshot", BUNDLED_VERIFIED), BUNDLED_PRICES))
    return book
