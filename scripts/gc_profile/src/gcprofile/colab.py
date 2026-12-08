"""Colab's backend as JSON: balance, runtimes, assign/unassign, keep-alive.

The tunnel API (`colab.research.google.com/tun/m/*`) is what the official CLI
0.8.x uses for allocation and the compute-unit meter; the public API
(`colaboratory.googleapis.com/v1beta`) needs a quota project with the
Colaboratory API enabled and is read only when one is configured.

Every reply is kept raw (minus the XSSI prefix) so new server fields reach
the ledger and `--json` output without a code change.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import dataclass
from typing import Any

import requests

from .errors import GcError

COLAB = "https://colab.research.google.com"
PUBLIC_API = "https://colaboratory.googleapis.com/v1beta"
XSSI = ")]}'\n"
CLIENT_AGENT = "colab-cli"
def _read_timeout() -> float:
    # Honour the official CLI's knob, but never crash on a bad value.
    try:
        value = float(os.environ.get("COLAB_CLI_REQUEST_TIMEOUT", "120"))
    except ValueError:
        return 120.0
    return value if 5 <= value <= 3600 else 120.0


TIMEOUT = (10, _read_timeout())

SHAPES = {"standard": None, "highmem": "hm"}
SHAPE_NAMES = {0: "standard", 1: "highmem"}
VARIANT_NAMES = {0: "cpu", 1: "gpu", 2: "tpu"}
RETRYABLE = {429, 500, 502, 503, 504}


class ColabApiError(GcError):
    def __init__(self, method: str, url: str, status: int, body: str):
        reason = {401: "unauthorized", 403: "forbidden", 404: "not_found", 409: "conflict",
                  412: "too_many_assignments", 429: "rate_limited"}.get(status, "provider_error")
        if status in (502, 503, 504):
            reason = "capacity_or_unavailable"
        path = url.split("?", 1)[0].replace(COLAB, "").replace(PUBLIC_API, "public")
        hint = {
            "unauthorized": "Sign in again: gc_profile login",
            "forbidden": "The account or grant lacks access (Colab terms not yet accepted in a browser, or a disabled API).",
            "too_many_assignments": "Stop a runtime (gc_profile down) or wait; Colab caps concurrent runtimes.",
            "capacity_or_unavailable": "No capacity, or Colab is throttling frequent allocations (observed after "
                                       "~10 assigns in 20 min, lasting ~10 min); wait a few minutes and retry.",
            "rate_limited": "Colab is rate limiting this account; wait before retrying.",
        }.get(reason)
        super().__init__(reason, f"{method} {path} returned HTTP {status}.", hint=hint,
                         details={"status": status, "body": _short(body)})
        self.status = status


def _short(body: str, limit: int = 600) -> str:
    body = (body or "").strip()
    if body.startswith(XSSI):
        body = body[len(XSSI):]
    return body if len(body) <= limit else body[:limit] + "..."


def notebook_hash(value: uuid.UUID | None = None) -> str:
    """The `nbh` a runtime is bound to, encoded exactly as the official CLI does:
    the UUID's text with '-' as '_', padded with '.' to 44 characters."""
    text = str(value or uuid.uuid4())
    return text.replace("-", "_") + "." * (44 - len(text))


@dataclass
class Assignment:
    endpoint: str
    variant: str
    shape: str
    accelerator: str
    url: str | None
    token: str | None
    token_expires_in: int | None
    raw: dict

    @classmethod
    def from_listing(cls, item: dict) -> "Assignment":
        proxy = item.get("runtimeProxyInfo") or {}
        variant = item.get("variant", 0)
        shape = item.get("machineShape", 0)
        return cls(
            endpoint=item.get("endpoint", ""),
            variant=VARIANT_NAMES.get(variant, str(variant)) if isinstance(variant, int) else str(variant).lower(),
            shape=SHAPE_NAMES.get(shape, str(shape)) if isinstance(shape, int) else str(shape).lower(),
            accelerator=str(item.get("accelerator") or "NONE"),
            url=proxy.get("url"),
            token=proxy.get("token"),
            token_expires_in=_int(proxy.get("tokenExpiresInSeconds")),
            raw=item,
        )

    def public(self) -> dict:
        """Everything except the runtime proxy token, which grants kernel access."""
        return {"endpoint": self.endpoint, "variant": self.variant, "shape": self.shape,
                "accelerator": self.accelerator, "url": self.url, "tokenExpiresIn": self.token_expires_in}


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class ColabApi:
    def __init__(self, credentials, *, quota_project: str | None = None, retries: int = 3):
        from google.auth.transport.requests import AuthorizedSession

        self.session = AuthorizedSession(credentials)
        self.quota_project = quota_project
        self.retries = retries

    def close(self) -> None:
        self.session.close()

    def __enter__(self) -> "ColabApi":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    # ---- transport ------------------------------------------------------------------------

    def _request(self, method: str, url: str, *, params: dict | None = None, headers: dict | None = None,
                 body: Any = None, retry: bool = True, timeout=TIMEOUT) -> Any:
        headers = dict(headers or {})
        headers.setdefault("Accept", "application/json")
        params = dict(params or {})
        if url.startswith(COLAB):
            params["authuser"] = "0"
            headers["X-Colab-Client-Agent"] = CLIENT_AGENT
        elif self.quota_project:
            headers["X-Goog-User-Project"] = self.quota_project
        data = None
        if method == "POST":
            # Some Google edges answer a body-less POST with 411.
            data = json.dumps(body if body is not None else {}).encode()
            headers.setdefault("Content-Type", "application/json")
        attempts = self.retries + 1 if retry else 1
        last: Exception | None = None
        for attempt in range(attempts):
            try:
                response = self.session.request(method, url, params=params, headers=headers, data=data,
                                                timeout=timeout, allow_redirects=False)
            except requests.RequestException as error:
                last = error
                if attempt + 1 < attempts:
                    time.sleep(min(2 ** attempt * 2, 20))
                    continue
                raise GcError("network", f"{method} {url.split('?')[0]} failed: {error}") from None
            if 200 <= response.status_code < 300:  # unassign answers 204
                return _decode(response.text, url)
            if retry and response.status_code in RETRYABLE and attempt + 1 < attempts:
                delay = _retry_after(response) or min(2 ** attempt * 3, 30)
                time.sleep(delay)
                continue
            raise ColabApiError(method, url, response.status_code, response.text)
        raise GcError("network", f"{method} {url} failed: {last}")

    # ---- meter ----------------------------------------------------------------------------

    def ccu_info(self) -> dict:
        """Raw `/tun/m/ccu-info`: currentBalance, consumptionRateHourly, assignmentsCount, ..."""
        return self._request("GET", f"{COLAB}/tun/m/ccu-info") or {}

    # ---- runtimes -------------------------------------------------------------------------

    def assignments(self) -> list[Assignment]:
        body = self._request("GET", f"{COLAB}/tun/m/assignments") or {}
        return [Assignment.from_listing(item) for item in body.get("assignments") or []]

    def assign(self, *, shape: str = "standard", nbh: str | None = None, variant: str | None = "DEFAULT",
               accelerator: str | None = "NONE") -> tuple[dict, str]:
        """Two-step assign: GET returns an XSRF token (or an existing runtime), POST allocates.

        Returns (raw response, nbh). A retry after an ambiguous failure first
        re-GETs with the same nbh, so a slow success is adopted, not doubled.
        """
        if shape not in SHAPES:
            raise GcError("bad_shape", f"Unknown shape '{shape}'. Use: {', '.join(SHAPES)}.")
        nbh = nbh or notebook_hash()
        params = {"nbh": nbh}
        if variant:
            params["variant"] = variant
        if accelerator:
            params["accelerator"] = accelerator
        if SHAPES[shape]:
            params["shape"] = SHAPES[shape]
        url = f"{COLAB}/tun/m/assign"
        last: GcError | None = None
        for attempt in range(self.retries + 1):
            probe = self._request("GET", url, params=params, retry=True) or {}
            if probe.get("endpoint"):
                return probe, nbh
            xsrf = probe.get("token")
            if not xsrf:
                raise GcError("assign_unexpected", "Colab's assign preflight returned no token.",
                              details={"keys": sorted(probe)})
            try:
                result = self._request("POST", url, params=params, headers={"X-Goog-Colab-Token": xsrf},
                                       retry=False)
                return result or {}, nbh
            except ColabApiError as error:
                if error.status not in (502, 503, 504):
                    raise
                last = error
            except GcError as error:  # network/timeout: the POST may have landed
                if error.reason != "network":
                    raise
                last = error
            time.sleep(min(10 * 2 ** attempt, 60))
        # Last word: a POST that failed ambiguously may still have landed.
        try:
            landed = self.find(nbh, shape=shape)
        except GcError:
            landed = None
        if landed:
            return landed, nbh
        assert last is not None
        raise last

    def find(self, nbh: str, *, shape: str = "standard") -> dict | None:
        """Reconcile: the assignment bound to `nbh`, if an earlier POST landed."""
        params = {"nbh": nbh, "variant": "DEFAULT", "accelerator": "NONE"}
        if SHAPES.get(shape):
            params["shape"] = SHAPES[shape]
        probe = self._request("GET", f"{COLAB}/tun/m/assign", params=params) or {}
        return probe if probe.get("endpoint") else None

    def unassign(self, endpoint: str) -> bool:
        """Release a runtime. Idempotent: returns False when it was already gone."""
        url = f"{COLAB}/tun/m/unassign/{endpoint}"
        try:
            probe = self._request("GET", url) or {}
        except ColabApiError as error:
            if error.status == 404:
                return False
            raise
        token = probe.get("token")
        headers = {"X-Goog-Colab-Token": token} if token else {}
        for attempt in range(self.retries + 1):
            try:
                self._request("POST", url, headers=headers, retry=False)
                return True
            except ColabApiError as error:
                if error.status == 404:
                    return False
                if error.status not in (500, 502, 503, 504) or attempt == self.retries:
                    raise
            except GcError as error:
                if error.reason != "network" or attempt == self.retries:
                    raise
            time.sleep(min(3 * 2 ** attempt, 20))
        return True

    def keep_alive(self, endpoint: str) -> int:
        """Ping the runtime's keep-alive route; returns the HTTP status.

        This is what the official CLI's (since removed) keep-alive daemon and
        the Colab web UI call. A read timeout is how the route answers when it
        holds the request open, so it counts as a success.
        """
        url = f"{COLAB}/tun/m/{endpoint}/keep-alive/"
        try:
            response = self.session.get(url, params={"authuser": "0"},
                                        headers={"X-Colab-Tunnel": "Google", "X-Colab-Client-Agent": CLIENT_AGENT},
                                        timeout=(10, 20), allow_redirects=False)
        except requests.ReadTimeout:
            return 200
        except requests.RequestException as error:
            raise GcError("network", f"keep-alive ping failed: {error}") from None
        return response.status_code

    # ---- public API (needs a quota project) --------------------------------------------------

    def public(self, path: str) -> Any:
        return self._request("GET", f"{PUBLIC_API}/{path}", retry=False)

    def refresh_proxy(self, endpoint: str) -> Assignment | None:
        for item in self.assignments():
            if item.endpoint == endpoint:
                return item
        return None


def _decode(text: str, url: str = "") -> Any:
    if text.startswith(XSSI):
        text = text[len(XSSI):]
    text = text.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # A login page or an edge error page with HTTP 200 must not read as
        # "no runtimes": callers would prune live sessions on it.
        raise GcError("unexpected_reply", f"{url.split('?')[0] or 'Colab'} answered 200 with non-JSON.",
                      details={"body": _short(text, 300)}) from None


def _retry_after(response) -> float | None:
    value = response.headers.get("Retry-After")
    try:
        return min(float(value), 120.0) if value else None
    except ValueError:
        return None
