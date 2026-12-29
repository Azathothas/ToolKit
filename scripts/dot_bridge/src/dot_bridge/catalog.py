# SPDX-License-Identifier: 0BSD
"""One model catalog: the rows `/v1/codex/models` advertises are the rows requests are validated against.

Rows come from `/wham/models` (cached per profile and client version), else the local
`models_cache.json`. Advertising and validation both read `ModelCatalog.rows`, so a model or an
effort the gateway offers is exactly a model or an effort it accepts.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import dot_limits
from .fileio import read_shared
from .asb import MAX_MODEL_CONTEXT_WINDOW, known_efforts, register_catalog_limits
from .credits import billing_of
from .errors import BridgeError, PolicyRefusal, UpstreamForbidden, ValidationError
from .model_aliases import project_aliases

# Fallback only when a worker model has no advertised maximum.
WORKER_CONTEXT_WINDOW = MAX_MODEL_CONTEXT_WINDOW
EFFECTIVE_WINDOW_PERCENT = 95
MAX_CACHED_CATALOGS = 128
CATALOG_TTL_S = 300.0
# Expired live rows are served for at most this long while one background refresh runs.
CATALOG_STALE_MAX_S = 3600.0
# A request waiting for another request's fetch of the same catalog gives up after this long.
CATALOG_FETCH_WAIT_S = 30.0
# Planes whose turns run on a thread the gateway creates with an explicit window.
EXPLICIT_WINDOW_PLANES = frozenset({"worker", "subagent"})


_cache_lock = threading.Lock()
# models_cache.json path -> ((mtime_ns, size), rows). The file is hundreds of KB; it is parsed again
# only when Codex rewrites it.
_cached_files: dict[str, tuple[tuple[int, int], list[dict[str, Any]]]] = {}


def cached_models(home: Path) -> list[dict[str, Any]]:
    """Rows of Codex's own models_cache.json (parsed once per file version). Treat rows as read-only."""
    path = home / "models_cache.json"
    try:
        st = path.stat()
    except OSError:
        return []
    if not 0 <= time.time() - st.st_mtime < LOCAL_CATALOG_STALE_S:
        return []
    stamp = (st.st_mtime_ns, st.st_size)
    key = str(path)
    with _cache_lock:
        hit = _cached_files.get(key)
        if hit is not None and hit[0] == stamp:
            return list(hit[1])
    try:
        data = json.loads(read_shared(path, encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    raw = data.get("models") if isinstance(data, dict) else None
    rows = [m for m in raw if isinstance(m, dict) and m.get("slug")] if isinstance(raw, list) else []
    _register(rows)
    with _cache_lock:
        _cached_files.pop(key, None)
        _cached_files[key] = (stamp, rows)
        if len(_cached_files) > MAX_CACHED_CATALOGS:
            del _cached_files[next(iter(_cached_files))]
    return list(rows)


def _register(rows: list[dict[str, Any]]) -> None:
    """Efforts and windows a catalog offers become acceptable everywhere (asb.known_efforts)."""
    efforts: set[str] = set()
    widest = 0
    for row in rows:
        efforts.update(supported_efforts(row))
        for key in ("max_context_window", "context_window"):
            value = row.get(key)
            if type(value) is int and value > widest:
                widest = value
    register_catalog_limits(efforts, widest or None)


def worker_window(row: dict[str, Any] | None, *, standard=False, dot=True) -> int | None:
    if standard:
        size = (row or {}).get("context_window")
        if type(size) is not int or size <= 0:
            return None
        if dot:
            from .dots_workers import dot_window

            return min(size, dot_window(row.get("slug"), row))
        return size
    maximum = (row or {}).get("max_context_window")
    return maximum if type(maximum) is int and maximum > 0 else WORKER_CONTEXT_WINDOW


def codex_models(
    rows, *, expose_hidden=False, standard_window=False, window: int | str | None = None, worker=False, dot=True
):
    """Rows as Codex's ModelsResponse expects them.

    `window` pins every advertised context window (the worker plane's fork window, or an operator
    default); otherwise a row advertises its max window unless `standard_window` keeps the standard one.
    """
    result = []
    for row in rows:
        entry = dict(row)
        if expose_hidden:
            # Inspection changes the picker display only. A serialized picker
            # may later be used for admission when the upstream is offline.
            if entry.get("visibility") == "hide":
                entry["hidden"] = True
            entry["visibility"] = "list"
        elif entry.get("hidden"):
            entry["visibility"] = "hide"
        maximum = entry.get("max_context_window")
        standard = entry.get("context_window")
        if window == "default":
            if worker:
                if (size := worker_window(row, standard=True, dot=dot)) is not None:
                    entry["context_window"] = size
                entry.setdefault("effective_context_window_percent", EFFECTIVE_WINDOW_PERCENT)
        elif window is not None or worker:
            entry["context_window"] = window or worker_window(row)
            entry.setdefault("effective_context_window_percent", EFFECTIVE_WINDOW_PERCENT)
        elif not standard_window and type(maximum) is int and type(standard) is int and maximum > standard > 0:
            entry["context_window"] = maximum
        result.append(entry)
    return result


CLOUD_SUFFIX = "-cloud"
MAX_SUFFIX = "-max"


def base_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # A Codex cache can contain our own output. Never discard a real "-max" or "-cloud" model.
    raw = []
    for row in rows:
        if row.get("dot_bridge_alias"):
            original = row.get("dot_bridge_original")
            if (
                not isinstance(original, dict)
                or original.get("slug") != row["slug"]
                or original.get("dot_bridge_alias")
            ):
                continue
            row = original
        if not str(row["slug"]).endswith(("@cloud", "@max")):
            raw.append(row)
    return raw


CLOUD_DESCRIPTION = (
    "Runs in a private managed Linux cloud container (Dot quota). Your local tools and files are not used; "
    "the worker reports what it did in the container."
)


def filter_dot_tiers(rows, plane):
    """Strip Fast from projected Dot routes without altering shared upstream rows."""

    def fast(value):
        if isinstance(value, dict):
            return any(fast(value.get(k)) for k in ("id", "name", "tier", "value", "service_tier", "type"))
        return isinstance(value, str) and value.lower() in ("fast", "priority")

    filtered = []
    for row in rows:
        cloud = row.get("dot_bridge_alias") and not row.get("alias_of") and str(row.get("slug")).endswith(CLOUD_SUFFIX)
        if cloud or billing_of(plane) == "dot" or str(row.get("id", "")).startswith("dot:"):
            row = dict(row)
            for key in ("service_tiers", "additional_speed_tiers"):
                if isinstance(row.get(key), list):
                    row[key] = [tier for tier in row[key] if not fast(tier)]
        filtered.append(row)
    return filtered


def cloud_alias_row(row: dict[str, Any]) -> dict[str, Any]:
    """`<slug>-cloud`: the same model, effort and window, run as a managed-container worker."""
    entry = dict(row)
    entry["slug"] = str(row["slug"]) + CLOUD_SUFFIX
    entry["dot_bridge_alias"] = True
    name = row.get("display_name")
    entry["display_name"] = f"{name or row['slug']} (cloud)"
    entry["description"] = CLOUD_DESCRIPTION
    return entry


def supported_efforts(row: dict[str, Any]) -> list[str]:
    levels = row.get("supported_reasoning_levels")
    out: list[str] = []
    for level in levels if isinstance(levels, list) else []:
        effort = level.get("effort") if isinstance(level, dict) else level
        if isinstance(effort, str) and effort:
            out.append(effort)
    return out


def resolve_alias(
    model: str, effort: str | None, rows: list[dict[str, Any]] | None = None, *, configured=()
) -> tuple[str, str | None, bool]:
    """Resolve legacy @ suffixes and picker slugs, preferring an exact upstream name at each step."""
    base, *suffixes = model.split("@")
    cloud = "cloud" in suffixes
    if cloud:
        suffixes.remove("cloud")
    if "@" in model and (not base or len(suffixes) > 1 or any(not s or s == "cloud" for s in suffixes)):
        raise ValidationError("Expected model[@effort][@cloud].", code="model_not_found")
    real = {row["slug"] for row in base_rows(rows or [])} | set(configured)
    if base not in real and base.endswith(CLOUD_SUFFIX):
        if cloud:
            raise ValidationError("Duplicate cloud suffix.", code="model_not_found")
        base = base.removesuffix(CLOUD_SUFFIX)
        cloud = True
    if base not in real and base.endswith(MAX_SUFFIX):
        base = base.removesuffix(MAX_SUFFIX)
        effort = "max"
    return base, suffixes[0] if suffixes else effort, cloud


def max_alias_row(row: dict[str, Any]) -> dict[str, Any]:
    levels = row["supported_reasoning_levels"]
    level = next(item for item in levels if (item.get("effort") if isinstance(item, dict) else item) == "max")
    return dict(
        row,
        slug=row["slug"] + MAX_SUFFIX,
        dot_bridge_alias=True,
        display_name=f"{row.get('display_name') or row['slug']} Max",
        supported_reasoning_levels=[level],
        default_reasoning_level="max",
    )


_CatalogKey = tuple[str, str | None, str]


class _CatalogFetch(threading.Event):
    refusal_reason: str | None = None


class ModelCatalog:
    """Per-profile cache of catalog rows. A failed live fetch falls back to the local cache file."""

    def __init__(
        self,
        *,
        ttl_s: float = CATALOG_TTL_S,
        clock: Callable[[], float] = time.monotonic,
        stale_max_s: float = CATALOG_STALE_MAX_S,
        background: bool = True,
    ) -> None:
        self.ttl_s = float(ttl_s)
        self.stale_max_s = float(stale_max_s)
        self.clock = clock
        self.background = bool(background)
        self._lock = threading.Lock()
        self._rows: dict[_CatalogKey, tuple[float, list[dict[str, Any]], str]] = {}
        # Single flight: one fetch per (home, account, client_version); concurrent callers wait for it.
        self._inflight: dict[_CatalogKey, _CatalogFetch] = {}
        self._started = {}
        self.fetches = 0
        # Called with the home after every live fetch, outside the lock (the gateway keeps the
        # managed catalog file in step with it). A failing hook never fails a catalog request.
        self.on_live: Callable[[Path], None] | None = None

    def cache_age(self, home: Path) -> int | None:
        scope = (str(home), dot_limits.scope(home))
        with self._lock:
            stamps = [
                at for key, (at, rows, source) in self._rows.items() if key[:2] == scope and rows and source == "live"
            ]
        if stamps:
            return max(0, int(self.clock() - max(stamps)))
        try:
            return max(0, int(time.time() - (home / "models_cache.json").stat().st_mtime))
        except OSError:
            return None

    def live_rows(self, home: Path) -> list[list[dict[str, Any]]]:
        """Every live row set cached for this home, newest first."""
        scope = (str(home), dot_limits.scope(home))
        with self._lock:
            now = self.clock()
            for key, (at, _, _) in list(self._rows.items()):
                if now - at >= self.stale_max_s:
                    del self._rows[key]
            hits = [hit for key, hit in self._rows.items() if key[:2] == scope and hit[2] == "live"]
        return [list(rows) for _at, rows, _src in sorted(hits, key=lambda h: h[0], reverse=True)]

    def fresh_rows(self, home: Path, client_version: str) -> list[dict[str, Any]]:
        """Use observed model availability for an optional move without scheduling a refresh."""
        key = (str(home), dot_limits.scope(home), client_version or "")
        with self._lock:
            hit = self._rows.get(key)
            if hit and hit[2] == "live" and self.clock() - hit[0] < self.ttl_s:
                return list(hit[1])
        return []

    def rows(
        self,
        backend: Any,
        home: Path,
        client_version: str | None,
        on_refusal: Callable[[], None] | None = None,
        fresh: bool = False,
    ) -> tuple[list[dict[str, Any]], str]:
        """(rows, source) where source is live, local_cache or none.

        Fresh rows are served from memory. Expired live rows (younger than stale_max_s) are served at
        once while one background refresh runs. Otherwise one caller fetches and concurrent callers
        for the same key wait for that fetch instead of starting their own. Callers requiring fresh rows
        join the refresh before selecting a model.
        """
        while True:
            key = (str(home), dot_limits.scope(home), client_version or "")
            now = self.clock()
            with self._lock:
                hit = self._rows.get(key)
                age = None if hit is None else now - hit[0]
                if hit is not None and age is not None and age < self.ttl_s:
                    if hit[2] != "local_cache":
                        return list(hit[1]), hit[2]
                    # Check the file revision and its original timestamp, even during fallback TTL.
                    local = True
                else:
                    local = False
                waiter = self._inflight.get(key)
                if waiter and now - self._started[key] >= CATALOG_FETCH_WAIT_S:
                    waiter.set()
                    waiter = None
                stale_ok = (
                    not fresh and hit is not None and hit[2] == "live" and age is not None and age < self.stale_max_s
                )
                if local:
                    owner = False
                elif waiter is None:
                    self._started[key] = now
                    waiter = _CatalogFetch()
                    self._inflight[key] = waiter
                    owner = True
                else:
                    owner = False
            if local:
                rows = cached_models(home)
                return rows, "local_cache" if rows else "none"
            assert waiter is not None
            if owner and stale_ok and self.background:
                try:
                    threading.Thread(
                        target=self._refresh,
                        args=(backend, home, client_version, key, waiter, on_refusal),
                        kwargs={"background": True},
                        daemon=True,
                    ).start()
                except (RuntimeError, OSError):
                    self._finish(key, waiter)
                assert hit is not None
                return list(hit[1]), hit[2] + "_stale"
            if owner:
                return self._refresh(backend, home, client_version, key, waiter, on_refusal)
            if stale_ok:
                assert hit is not None
                return list(hit[1]), hit[2] + "_stale"
            if not waiter.wait(CATALOG_FETCH_WAIT_S):
                # The other fetch hangs; fetching again would only pile onto the same slow backend.
                raise BridgeError("The model catalog fetch is still running; retry shortly.", code="catalog_busy")
            if waiter.refusal_reason is not None:
                raise PolicyRefusal(waiter.refusal_reason, replayed=True)

    def _refresh(
        self,
        backend: Any,
        home: Path,
        client_version: str | None,
        key: _CatalogKey,
        done: _CatalogFetch,
        on_refusal: Callable[[], None] | None,
        *,
        background: bool = False,
    ) -> tuple[list[dict[str, Any]], str]:
        try:
            from .recovery import track

            with track(home, "catalog_refresh"):
                return self._fetch(backend, home, client_version, key, done)
        except PolicyRefusal as exc:
            done.refusal_reason = exc.service_reason
            if on_refusal and not exc.replayed:
                on_refusal()
            if background:
                # The stale reader already returned. Waiting readers receive the decision via done.
                return [], "none"
            raise
        finally:
            self._finish(key, done)

    def _finish(self, key, done):
        with self._lock:
            if self._inflight.get(key) is done:
                del self._inflight[key]
                self._started.pop(key, None)
        done.set()

    def _fetch(
        self, backend: Any, home: Path, client_version: str | None, key: _CatalogKey, done
    ) -> tuple[list[dict[str, Any]], str]:
        now = self.clock()
        with self._lock:
            self.fetches += 1
        rows: list[dict[str, Any]] = []
        source = "none"
        from . import model_health
        from .asb import model_hidden

        account = key[1]
        try:
            res = backend.get_wham_models(client_version=client_version)
            if isinstance(res, dict) and isinstance(res.get("models"), list):
                rows = [m for m in res["models"] if isinstance(m, dict) and m.get("slug")]
                source = "live" if rows else "none"
        except (PolicyRefusal, UpstreamForbidden):
            raise
        except BridgeError:
            rows = []
        if not rows:
            rows = cached_models(home)
            source = "local_cache" if rows else "none"
        current_account = dot_limits.scope(home)
        with self._lock:
            if current_account != account or self._inflight.get(key) is not done:
                raise BridgeError("Catalog refresh superseded. Retry.", code="catalog_busy")
            # A fallback is cached briefly so a backend outage is retried soon.
            ttl_now = now if source == "live" else now - self.ttl_s + min(self.ttl_s, 30.0)
            self._rows.pop(key, None)
            self._rows[key] = (ttl_now, list(rows), source)
            if len(self._rows) > MAX_CACHED_CATALOGS:
                del self._rows[next(iter(self._rows))]
        if source == "live":
            _register(rows)
            model_health.remember_catalog(home, account, (r["slug"] for r in base_rows(rows) if not model_hidden(r)))
        hook = self.on_live
        if source == "live" and hook is not None:
            try:
                hook(home)
            except Exception:  # noqa: BLE001 - the catalog file is a convenience; the route must still answer
                pass
        return rows, source

    @staticmethod
    def advertise(
        rows: list[dict[str, Any]],
        *,
        plane: str,
        expose_hidden: bool = False,
        standard_window: bool = False,
        default_context_window: int | str | None = None,
        cloud_aliases: bool = False,
        max_aliases: bool = True,
        home: Path | None = None,
        alias_patterns: dict | None = None,
    ) -> list[dict[str, Any]]:
        rows = base_rows(rows)
        slugs = {r["slug"] for r in rows}
        if max_aliases:
            rows += [
                max_alias_row(r) for r in rows if "max" in supported_efforts(r) and r["slug"] + MAX_SUFFIX not in slugs
            ]
            slugs.update(r["slug"] for r in rows)
        out = codex_models(
            rows,
            expose_hidden=expose_hidden,
            standard_window=standard_window,
            window=default_context_window,
            worker=plane in EXPLICIT_WINDOW_PLANES,
            dot=plane == "worker",
        )
        if cloud_aliases:
            worker = codex_models(rows, expose_hidden=expose_hidden, window=default_context_window, worker=True)
            out.extend(cloud_alias_row(row) for row in worker if row["slug"] + CLOUD_SUFFIX not in slugs)
        models, patterns = project_aliases(home, rows, normalized=out)
        if alias_patterns is not None:
            alias_patterns.update(patterns)
        return filter_dot_tiers(models, plane)

    @staticmethod
    def validate_any(row_sets: list[list[dict[str, Any]]], model: str, effort: str | None) -> dict[str, Any] | None:
        """Validate against several catalogs, e.g. one per candidate client version.

        /wham/models gates models by client_version, so the gateway's own CLI version can see a
        smaller catalog than the requesting client (observed: 0.177.0 lacks gpt-6.3-astra while
        0.177.4 offers it). A model is refused only when no candidate catalog offers it; the first
        catalog that offers the model decides the effort check.
        """
        model, effort, _ = resolve_alias(model, effort, merged_rows(row_sets))
        first_error: ValidationError | None = None
        offered = [rows for rows in row_sets if rows]
        if not offered:
            # No catalog at all (backend down and no local cache): syntax-only, as validate() does.
            return ModelCatalog.validate([], model, effort)
        for rows in offered:
            try:
                return ModelCatalog.validate(rows, model, effort)
            except ValidationError as exc:
                if exc.code != "model_not_found":
                    raise
                first_error = first_error or exc
        if first_error is not None:
            raise first_error
        return None

    @staticmethod
    def validate(rows: list[dict[str, Any]], model: str, effort: str | None) -> dict[str, Any] | None:
        """Refuse a model or effort the catalog does not offer.

        The model's catalog row decides its efforts (an effort the catalog offers is accepted even when
        this bridge has never seen it). Without a row stating efforts, the known set decides
        (asb.known_efforts: the fallback, every catalog-offered effort, wire.json extras).
        """
        row = next((r for r in rows if r.get("slug") == model), None) if rows else None
        efforts = supported_efforts(row) if row is not None else []
        if effort is not None and not efforts and effort not in known_efforts():
            raise ValidationError(
                f"Unsupported reasoning effort {effort!r}; expected one of {sorted(known_efforts())}.",
                code="unsupported_effort",
            )
        if not rows:
            return None
        if row is None:
            raise ValidationError(f"Unknown model {model!r}; see /v1/codex/models.", code="model_not_found")
        if effort is not None and efforts and effort not in efforts:
            raise ValidationError(
                f"Model {model!r} does not offer reasoning effort {effort!r}; offered: {', '.join(efforts)}.",
                code="unsupported_effort",
            )
        return row


# --------------------------------------------------------------------------- local catalog file
#
# ChatGPT Desktop fills its model picker from `model/list`, and with a custom provider only a
# top-level `model_catalog_json` file populates it (measured on codex 0.177.4: `model_catalog_url`
# alone leaves the picker empty). The bridge owns one such file per home, holding exactly the
# document the gateway's catalog route serves; the gateway rewrites it whenever its upstream
# catalog refreshes, but only while config.toml points at it.

LOCAL_CATALOG_DIR = ".dot_bridge"
LOCAL_CATALOG_NAME = "catalog.json"
# The gateway refreshes the file at least this often while it runs (CATALOG_TTL_S); older is stale.
LOCAL_CATALOG_STALE_S = 24 * 3600.0


def local_catalog_path(home: Path) -> Path:
    return Path(home) / LOCAL_CATALOG_DIR / LOCAL_CATALOG_NAME


def _same_file(a: str | Path, b: str | Path) -> bool:
    try:
        return Path(a).expanduser().resolve() == Path(b).expanduser().resolve()
    except (OSError, ValueError):
        return str(a).replace("\\", "/").casefold() == str(b).replace("\\", "/").casefold()


def is_managed_catalog(home: Path, configured: Any) -> bool:
    """True when a config's `model_catalog_json` value is this home's managed catalog file."""
    return isinstance(configured, str) and bool(configured) and _same_file(configured, local_catalog_path(home))


def read_home_config(home: Path) -> dict[str, Any]:
    """config.toml as a dict; {} when it is missing or unreadable (callers that must refuse parse it themselves)."""
    import tomllib

    try:
        return tomllib.loads(read_shared((Path(home) / "config.toml"), encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


def catalog_document(models: list[dict[str, Any]]) -> str:
    """The exact bytes of a catalog file: the route's `{"models": [...]}` body."""
    return json.dumps({"models": models}, ensure_ascii=False)


def write_local_catalog(home: Path, models: list[dict[str, Any]]) -> bool:
    """Atomically write the managed catalog when its content changes. Returns whether it changed.

    An empty model list is never written: it is exactly the empty picker this file exists to prevent.
    """
    from .fileio import atomic_write_text

    if not models:
        return False
    path = local_catalog_path(home)
    text = catalog_document(models)
    try:
        if read_shared(path) == text:
            return False
    except (OSError, UnicodeDecodeError):
        pass
    atomic_write_text(path, text)
    return True


def read_local_catalog(path: Path) -> list[dict[str, Any]] | None:
    """The rows of a catalog file, or None when it is missing or not a catalog."""
    try:
        data = json.loads(read_shared(Path(path), encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    rows = data.get("models") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return None
    return [r for r in rows if isinstance(r, dict) and r.get("slug")]


def merged_rows(row_sets: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Every slug any catalog offers, first occurrence first (the order of the first set wins).

    /wham/models gates models by client_version, and the gateway validates against every candidate
    catalog (ModelCatalog.validate_any), so the file lists every model the gateway would accept.
    """
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for rows in row_sets:
        for row in rows:
            slug = row.get("slug")
            if isinstance(slug, str) and slug not in seen:
                seen.add(slug)
                out.append(row)
    return out


def catalog_url_exposes_hidden(provider: Any) -> bool:
    """Whether a provider entry's model_catalog_url is the query-free `/all` path."""
    url = provider.get("model_catalog_url") if isinstance(provider, dict) else None
    return isinstance(url, str) and url.split("?", 1)[0].rstrip("/").endswith("/codex/models/all")
