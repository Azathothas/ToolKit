"""Colab's backends as JSON: balance, runtimes, assign/unassign, keep-alive.

Two backends with one interface:

* `ColabApi` (tunnel): `colab.research.google.com/tun/m/*`, what the official
  CLI 0.8.x uses for allocation and the compute-unit meter. Google announced
  (google-colab-cli#289) that it "will likely be turned down".
* `PublicApi`: `colaboratory.googleapis.com/v1beta/runtimes`, the
  replacement. It needs a GCP quota project with the Colaboratory API
  enabled (`gc_profile set NAME --quota-project P`). UNVERIFIED: no account
  of ours has reached it yet (403 SERVICE_DISABLED); the operation `:wait`
  URL, the `connectionInfo`/`runtimeSpec` field names and DELETE semantics
  are read from the announcement, not observed. There is no public meter:
  `ccu_info` still calls the tunnel, so when the tunnel goes, every
  meter-based check reports `meter_unavailable` instead of guessing, and it
  is never a "gone" signal for a public runtime (`meter_agrees`). There
  is no public keep-alive route either: keep-alive uses kernel activity.

`api_for(profile)` picks one: profile `backend` (tunnel|public|auto), else
`GC_PROFILE_BACKEND`, else tunnel. `auto` uses the tunnel until it answers
404/410/3xx on its listing route, then the public API.

Every reply is decoded strictly: a listing in an unexpected shape raises
`schema_changed` instead of reading as "no runtimes" (which would make the
callers forget runtimes that are still running and billing).
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import requests

from .errors import GcError

COLAB = "https://colab.research.google.com"
PUBLIC_HOST = "https://colaboratory.googleapis.com"
PUBLIC_API = f"{PUBLIC_HOST}/v1beta"
CLIENT_AGENT = "colab-cli"
_XSSI = re.compile(r"^\)\]\}'\s*,?\s*")


def _read_timeout() -> float:
    # Honour the official CLI's knob, but never crash on a bad value.
    try:
        value = float(os.environ.get("COLAB_CLI_REQUEST_TIMEOUT", "120"))
    except ValueError:
        return 120.0
    return value if 5 <= value <= 3600 else 120.0


TIMEOUT = (10, _read_timeout())

SHAPES = {"standard": None, "highmem": "hm"}
PUBLIC_SHAPES = {"standard": "SHAPE_STANDARD", "highmem": "SHAPE_HIGHMEM"}
SHAPE_NAMES = {0: "standard", 1: "highmem", "SHAPE_STANDARD": "standard", "SHAPE_HIGHMEM": "highmem"}
VARIANT_NAMES = {0: "cpu", 1: "gpu", 2: "tpu", "VARIANT_CPU": "cpu", "VARIANT_GPU": "gpu", "VARIANT_TPU": "tpu"}
RETRYABLE = {429, 500, 502, 503, 504}
# google.rpc.ErrorInfo reasons that deserve their own slug and advice.
ERROR_INFO = {
    "SERVICE_DISABLED": ("public_api_disabled",
                         "Enable the Colaboratory API in the quota project, or use the tunnel backend."),
    "USER_PROJECT_DENIED": ("quota_project_denied",
                            "The account may not bill this quota project; pick one it can use."),
    "ACCESS_TOKEN_SCOPE_INSUFFICIENT": ("scope_insufficient",
                                        "Sign in again and grant every requested scope: gc_profile login"),
    "RATE_LIMIT_EXCEEDED": ("rate_limited", "Wait before retrying."),
}
# Long-running-operation status codes (google.rpc.Code) from the public API's create operation. 8
# (RESOURCE_EXHAUSTED) on an allocation is the account's throttle: `throttled`, which starts the cooldown
# and fails over, as the tunnel's 503/429 on assign does.
LRO_CODES = {9: "too_many_assignments", 8: "throttled", 7: "forbidden", 3: "invalid_argument",
             5: "not_found", 14: "capacity_or_unavailable"}


class ColabApiError(GcError):
    def __init__(self, method: str, url: str, status: int, body: str, *, headers=None, context: str = ""):
        content_type = (headers or {}).get("Content-Type", "") if headers is not None else ""
        reason = {401: "unauthorized", 403: "forbidden", 404: "not_found", 409: "conflict", 410: "gone_route",
                  412: "too_many_assignments", 429: "rate_limited"}.get(status, "provider_error")
        if status in (502, 503, 504):
            reason = "unavailable"
            # Observed live: a per-account throttle answers POST assign with
            # 503 and Google's generic HTML page, for 10-30 minutes.
            if context == "assign" and status == 503:
                reason = "throttled"
            # Measured: an accelerator assign Colab has no capacity for answers 503 while the account can
            # still assign (a T4 in 12 s a minute earlier); not the account's throttle (accelerators.py).
            if context == "assign_accelerator" and status == 503:
                reason = "accelerator_unavailable"
        if context in ("assign", "assign_accelerator") and status == 429:
            # Should Google move the throttle to 429, the cooldown must follow it.
            reason = "throttled"
        if 300 <= status < 400:
            location = (headers or {}).get("Location", "") if headers is not None else ""
            reason = "auth_redirect" if "accounts.google.com" in location else "redirected"
        info = _error_info(body)
        # On an allocating request the throttle wins: it is what starts the cooldown and fails over. Its
        # ErrorInfo (e.g. RATE_LIMIT_EXCEEDED on a 429) stays in details.errorInfo.
        keep_throttle = reason == "throttled"
        if info and info in ERROR_INFO and not keep_throttle:
            reason = ERROR_INFO[info][0]
        path = url.split("?", 1)[0].replace(COLAB, "").replace(PUBLIC_HOST, "public")
        hint = {
            "unauthorized": "Sign in again: gc_profile login",
            "forbidden": "The account or grant lacks access (Colab terms not accepted in a browser yet, or a disabled API).",
            "too_many_assignments": "Stop a runtime (gc_profile down) or use another profile; Colab caps CPU runtimes "
                                    "at 3 per account.",
            "throttled": "This account is throttled for new runtimes (observed: 10-30 min after a burst of 6-10 "
                         "assigns). Use another profile (gc_profile up --profiles a,b) or wait.",
            "unavailable": "Colab was unavailable or had no capacity; retry in a minute.",
            "accelerator_unavailable": "Colab has no capacity for this accelerator right now; try another "
                                       "accelerator or profile, or retry later. The account is not throttled.",
            "rate_limited": "Colab is rate limiting this account; wait before retrying.",
            "redirected": "Colab redirected an API call: the route may have moved. Run gc_profile doctor.",
            "auth_redirect": "Colab sent the call to a sign-in page: sign in again (gc_profile login).",
            "gone_route": "This Colab API route is gone; try the public backend (gc_profile set NAME --backend public).",
        }.get(reason)
        if info in ERROR_INFO and not keep_throttle:
            hint = ERROR_INFO[info][1]
        details = {"status": status, "contentType": content_type.split(";")[0] or None}
        if info:
            details["errorInfo"] = info
        if "html" in content_type.lower() or (body or "").lstrip().lower().startswith("<!doctype html"):
            title = re.search(r"<title>(.*?)</title>", body or "", re.I | re.S)
            details["title"] = title.group(1).strip()[:120] if title else None
        else:
            details["body"] = _short(body)
        super().__init__(reason, f"{method} {path} returned HTTP {status}.", hint=hint, details=details)
        self.status = status
        self.retry_after = _retry_after(headers or {})


def refuses(error: ColabApiError) -> bool:
    """A 4xx answer to an allocating request: it was not carried out (409 says it already was)."""
    return 400 <= error.status < 500 and error.status not in (408, 409)


def _error_info(body: str) -> str | None:
    try:
        data = json.loads(_strip(body or ""))
    except (ValueError, TypeError):
        return None
    for detail in ((data or {}).get("error") or {}).get("details") or []:
        if isinstance(detail, dict) and detail.get("reason"):
            return str(detail["reason"])
    return None


def meter_count(info: dict | None) -> int | None:
    """The runtime count a meter reply vouches for, or None when it says nothing.

    JSON omits a zero count, so a reply that has the meter's rate but no
    `assignmentsCount` means 0. One with neither (a literal `{}` from a
    degraded edge) is no information: it must never count as "0 runtimes",
    the second signal that a runtime is gone.
    """
    if not isinstance(info, dict):
        return None
    count = info.get("assignmentsCount")
    if count is None and "consumptionRateHourly" not in info:
        return None
    count = count or 0
    return count if isinstance(count, int) and not isinstance(count, bool) else None


def _strip(text: str) -> str:
    return _XSSI.sub("", text or "", count=1)


def _short(body: str, limit: int = 600) -> str:
    body = _strip(body).strip()
    return body if len(body) <= limit else body[:limit] + "..."


def _assign_params(nbh: str, shape: str, variant: str | None, accelerator: str | None) -> dict:
    params = {"nbh": nbh}
    if variant:
        params["variant"] = variant
    if accelerator:
        params["accelerator"] = accelerator
    if SHAPES.get(shape):
        params["shape"] = SHAPES[shape]
    return params


def _accelerator_timeout() -> float:
    from .accelerators import read_timeout

    return read_timeout()


def notebook_hash(value: uuid.UUID | None = None) -> str:
    """The `nbh` a runtime is bound to, encoded exactly as the official CLI does:
    the UUID's text with '-' as '_', padded with '.' to 44 characters."""
    text = str(value or uuid.uuid4())
    return text.replace("-", "_") + "." * (44 - len(text))


def runtime_id_for(nbh: str) -> str:
    """The public API's runtime id for an nbh's UUID (`r-<uuid>`); tunnel runtimes have none."""
    return "r-" + nbh.rstrip(".").replace("_", "-")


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
    runtime_id: str | None = None
    extra: dict = field(default_factory=dict)

    @classmethod
    def from_listing(cls, item: dict) -> "Assignment":
        if not isinstance(item, dict):
            raise GcError("schema_changed", "A runtime in Colab's listing is not an object.")
        proxy = item.get("runtimeProxyInfo") or {}
        endpoint = item.get("endpoint") or ""
        if not endpoint and not proxy.get("url"):
            raise GcError("schema_changed", "A runtime in Colab's listing has neither an endpoint nor a URL.",
                          hint="Colab changed its API; run gc_profile doctor and report it.",
                          details={"keys": sorted(item)})
        variant = item.get("variant", 0)
        shape = item.get("machineShape", 0)
        return cls(
            endpoint=endpoint,
            variant=VARIANT_NAMES.get(variant, str(variant).lower()),
            shape=SHAPE_NAMES.get(shape, str(shape).lower()),
            accelerator=str(item.get("accelerator") or "NONE"),
            url=proxy.get("url"),
            token=proxy.get("token"),
            token_expires_in=_int(proxy.get("tokenExpiresInSeconds")),
            raw=item,
        )

    @classmethod
    def from_runtime(cls, runtime: dict) -> "Assignment":
        """Map a public-API Runtime onto the same shape."""
        if not isinstance(runtime, dict) or not runtime.get("name"):
            raise GcError("schema_changed", "A runtime in the public API listing has no name.")
        connection = runtime.get("connectionInfo") or {}
        spec = runtime.get("runtimeSpec") or {}
        runtime_id = str(runtime["name"]).rsplit("/", 1)[-1]
        expires = None
        if connection.get("expireTime"):
            try:
                moment = datetime.fromisoformat(str(connection["expireTime"]).replace("Z", "+00:00"))
                expires = max(0, int((moment - datetime.now(timezone.utc)).total_seconds()))
            except ValueError:
                expires = None
        return cls(
            endpoint=connection.get("endpoint") or runtime_id,
            variant=VARIANT_NAMES.get(spec.get("variant"), str(spec.get("variant", "cpu")).lower()),
            shape=SHAPE_NAMES.get(spec.get("shape"), str(spec.get("shape", "standard")).lower()),
            accelerator=str(spec.get("accelerator") or "NONE"),
            url=connection.get("url"),
            token=connection.get("token"),
            token_expires_in=expires,
            raw=runtime,
            runtime_id=runtime_id,
        )

    def response(self) -> dict:
        """The same dict an assign returns, for code that writes sessions."""
        return {"endpoint": self.endpoint, "machineShape": 1 if self.shape == "highmem" else 0,
                "accelerator": self.accelerator, "runtimeId": self.runtime_id,
                "runtimeProxyInfo": {"url": self.url, "token": self.token,
                                     "tokenExpiresInSeconds": self.token_expires_in}}

    def public(self) -> dict:
        """Everything except the runtime proxy token, which grants kernel access."""
        return {"endpoint": self.endpoint, "variant": self.variant, "shape": self.shape,
                "accelerator": self.accelerator, "url": self.url, "tokenExpiresIn": self.token_expires_in,
                "runtimeId": self.runtime_id}

    def matches(self, endpoint: str | None = None, url: str | None = None, runtime_id: str | None = None) -> bool:
        return bool((endpoint and self.endpoint == endpoint) or (url and _same_url(self.url, url))
                    or (runtime_id and self.runtime_id == runtime_id))


def _same_url(a: str | None, b: str | None) -> bool:
    return bool(a and b and a.rstrip("/").lower() == b.rstrip("/").lower())


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class ColabApi:
    """The tunnel backend."""

    backend = "tunnel"
    # An empty listing is believed only if the meter agrees; on the tunnel the
    # meter is the same service, so "meter unreachable" also refuses.
    meter_required = True
    # Whether the last assign() reached its allocating request: an assign that
    # failed before it cannot have created anything (and did not feed the
    # throttle). True until an assign says otherwise, so callers that never
    # assigned through this object assume the worst.
    assign_posted = True
    # Whether the last assign() failed with a definite refusal of its only allocating request (a 4xx
    # but 408/409, a throttle, a finished operation's error): nothing can land under its nbh.
    assign_refused = False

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
                 body: Any = None, retry: bool = True, timeout=TIMEOUT, context: str = "",
                 expect_json: bool = True) -> Any:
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
                return _decode(response.text, url) if expect_json else response.text
            if retry and response.status_code in RETRYABLE and attempt + 1 < attempts:
                delay = _retry_after(response.headers) or min(2 ** attempt * 3, 30)
                time.sleep(delay)
                continue
            raise ColabApiError(method, url, response.status_code, response.text, headers=response.headers,
                                context=context)
        raise GcError("network", f"{method} {url} failed: {last}")

    # ---- meter ----------------------------------------------------------------------------

    def ccu_info(self) -> dict:
        """Raw `/tun/m/ccu-info`: currentBalance, consumptionRateHourly, assignmentsCount, ..."""
        body = self._request("GET", f"{COLAB}/tun/m/ccu-info")
        if not isinstance(body, dict):
            raise GcError("schema_changed", "Colab's meter answered with something other than an object.")
        if not ({"currentBalance", "consumptionRateHourly", "assignmentsCount"} & body.keys()) and body:
            raise GcError("meter_schema_changed", "Colab's meter no longer has the expected fields.",
                          hint="Colab changed its API; report it. Runtimes may still work.",
                          details={"keys": sorted(body)})
        return body

    # ---- runtimes -------------------------------------------------------------------------

    def assignments(self) -> list[Assignment]:
        body = self._request("GET", f"{COLAB}/tun/m/assignments")
        if body is None or body == {} or body == {"assignments": []}:
            return self._empty_listing()
        if not isinstance(body, dict) or ("assignments" not in body) or not isinstance(body["assignments"], list):
            raise GcError("schema_changed", "Colab's runtime listing has an unexpected shape.",
                          hint="Colab changed its API. Nothing was pruned; run gc_profile doctor and report it.",
                          details={"keys": sorted(body) if isinstance(body, dict) else type(body).__name__})
        return [Assignment.from_listing(item) for item in body["assignments"]]

    def _empty_listing(self) -> list[Assignment]:
        """No runtimes, but only when the meter agrees.

        A degraded edge answering an empty 2xx must not read as "nothing is
        running": `down --all` would release nothing and report success, `ps`
        would prune. JSON omits zero counts, so a missing count means 0.
        """
        try:
            count = meter_count(self.ccu_info())
            why = "no rate or count in its reply" if count is None else None
        except GcError as error:
            count, why = None, error.reason
        if count is None:
            if not self.meter_required:
                return []
            raise GcError("listing_unverified", "Colab listed no runtimes and its meter cannot confirm that.",
                          hint="Nothing was pruned or released; retry in a minute, or run gc_profile doctor.",
                          details={"meter": why})
        if count > 0:
            raise GcError("listing_unverified", f"Colab listed no runtimes but its meter counts {count}.",
                          hint="Nothing was pruned or released; retry in a minute, or run gc_profile doctor.",
                          details={"assignmentsCount": count})
        return []

    def assign(self, *, shape: str = "standard", nbh: str | None = None, variant: str | None = "DEFAULT",
               accelerator: str | None = "NONE") -> tuple[dict, str]:
        """Two-step assign: GET returns an XSRF token (or an existing runtime), POST allocates.

        Returns (response, nbh). Deliberately gentle with a throttled account:
        a throttled POST is not repeated (every attempt extends the window);
        it only re-reads the same nbh once, in case it landed anyway. An
        accelerator (GPU/TPU) POST waits up to accelerators.ACCELERATOR_READ_TIMEOUT
        and is never repeated: a 5xx or a lost reply leaves its outcome unknown
        (the caller's intent stays open and is reconciled by nbh), and a 503 is
        `accelerator_unavailable`, not the account's throttle.
        """
        self.assign_posted = self.assign_refused = False
        if shape not in SHAPES:
            raise GcError("bad_shape", f"Unknown shape '{shape}'. Use: {', '.join(SHAPES)}.")
        nbh = nbh or notebook_hash()
        params = _assign_params(nbh, shape, variant, accelerator)
        accelerated = bool(accelerator) and accelerator != "NONE"
        context = "assign_accelerator" if accelerated else "assign"
        timeout = (TIMEOUT[0], _accelerator_timeout()) if accelerated else TIMEOUT
        url = f"{COLAB}/tun/m/assign"
        last: GcError | None = None
        for attempt in range(1 if accelerated else 2):
            probe = self._request("GET", url, params=params, retry=True) or {}
            if not isinstance(probe, dict):
                raise GcError("schema_changed", "Colab's assign preflight is not an object.")
            if probe.get("endpoint"):
                return probe, nbh
            xsrf = probe.get("token")
            if not xsrf:
                raise GcError("assign_unexpected", "Colab's assign preflight returned no token.",
                              details={"keys": sorted(probe)})
            try:
                self.assign_posted = True
                result = self._request("POST", url, params=params, headers={"X-Goog-Colab-Token": xsrf},
                                       retry=False, context=context, timeout=timeout) or {}
                if not result.get("endpoint"):
                    # A 2xx without an endpoint: check whether it landed before giving up.
                    landed = self._find_quietly(nbh, shape, variant, accelerator)
                    if landed:
                        return landed, nbh
                    raise GcError("assign_unexpected", "Colab's assign reply had no endpoint.",
                                  details={"keys": sorted(result)})
                return result, nbh
            except ColabApiError as error:
                if error.reason in ("throttled", "accelerator_unavailable"):
                    landed = self._find_quietly(nbh, shape, variant, accelerator)
                    if landed:
                        return landed, nbh
                    self.assign_refused = last is None
                    raise
                if error.status not in (502, 504) and error.reason != "unavailable":
                    self.assign_refused = last is None and refuses(error)
                    raise
                last = error
            except GcError as error:  # network/timeout: the POST may have landed
                if error.reason != "network":
                    raise
                last = error
            landed = self._find_quietly(nbh, shape, variant, accelerator)
            if landed:
                return landed, nbh
            if not accelerated:
                time.sleep(10 * (attempt + 1))
        assert last is not None
        raise last

    def _find_quietly(self, nbh: str, shape: str, variant: str | None = "DEFAULT",
                      accelerator: str | None = "NONE") -> dict | None:
        try:
            return self.find(nbh, shape=shape, variant=variant, accelerator=accelerator)
        except GcError:
            return None

    def find(self, nbh: str, *, shape: str = "standard", variant: str | None = "DEFAULT",
             accelerator: str | None = "NONE") -> dict | None:
        """Reconcile: the assignment bound to `nbh`, if an earlier POST landed. Asked with the variant and
        accelerator the assign was made with: the preflight is the same request."""
        params = _assign_params(nbh, shape, variant or "DEFAULT", accelerator or "NONE")
        probe = self._request("GET", f"{COLAB}/tun/m/assign", params=params) or {}
        return probe if isinstance(probe, dict) and probe.get("endpoint") else None

    def unassign(self, endpoint: str, *, runtime_id: str | None = None) -> bool | None:
        """Release a runtime.

        True: released now. None: the route answered 404 - the runtime may be
        gone, or the route may be; callers must confirm against the listing
        before treating it as gone.
        """
        url = f"{COLAB}/tun/m/unassign/{endpoint}"
        try:
            probe = self._request("GET", url) or {}
        except ColabApiError as error:
            if error.status == 404:
                return None
            raise
        token = probe.get("token") if isinstance(probe, dict) else None
        return self._release("POST", url, headers={"X-Goog-Colab-Token": token} if token else {})

    def _release(self, method: str, url: str, *, headers: dict | None = None,
                 statuses=(500, 502, 503, 504)) -> bool | None:
        """Send a release, retrying a 5xx or 429 (`statuses`, after its Retry-After) or a network error.

        True: released. None: the route answered 404 with no earlier request
        that may have taken effect (see unassign): gone, or the route moved.
        A 404 after a 5xx or a lost reply is that request having taken effect
        (it reached Colab): released, not already gone. A 429 was refused
        unprocessed, so a 404 after it means the same as a first one.
        """
        maybe_released = False
        for attempt in range(self.retries + 1):
            delay = min(3 * 2 ** attempt, 20)
            try:
                self._request(method, url, headers=headers, retry=False)
                return True
            except ColabApiError as error:
                if error.status == 404:
                    return True if maybe_released else None
                if error.status not in statuses or attempt == self.retries:
                    raise
                maybe_released = maybe_released or error.status != 429
                delay = error.retry_after or delay
            except GcError as error:
                if error.reason != "network" or attempt == self.retries:
                    raise
                maybe_released = True
            time.sleep(delay)
        return True

    def keep_alive(self, endpoint: str) -> str:
        """Ping the runtime's keep-alive route (what the Colab web UI sends).

        Returns "ok", "unknown" (the route held the request past the read
        timeout), "redirected" or "http-NNN"; never treats a redirect as ok.
        """
        url = f"{COLAB}/tun/m/{endpoint}/keep-alive/"
        try:
            response = self.session.get(url, params={"authuser": "0"},
                                        headers={"X-Colab-Tunnel": "Google", "X-Colab-Client-Agent": CLIENT_AGENT},
                                        timeout=(10, 20), allow_redirects=False)
        except requests.ReadTimeout:
            return "unknown"
        except requests.RequestException as error:
            raise GcError("network", f"keep-alive ping failed: {error}") from None
        if 200 <= response.status_code < 300:
            return "ok"
        if 300 <= response.status_code < 400:
            return "redirected"
        return f"http-{response.status_code}"

    def public(self, path: str) -> Any:
        """GET a public-API path (needs a quota project)."""
        return self._request("GET", f"{PUBLIC_API}/{path}", retry=False)

    def refresh_proxy(self, endpoint: str, *, url: str | None = None, runtime_id: str | None = None) -> Assignment | None:
        for item in self.assignments():
            if item.matches(endpoint, url, runtime_id):
                return item
        return None

    # ---- liveness, from two independent signals ---------------------------------------------

    def proxy_alive(self, url: str | None, token: str | None, expires: datetime | None = None) -> bool | None:
        """Ask the runtime itself (its Jupyter API through Colab's proxy).

        True when it answers, False only on 404/410 (no such runtime behind
        the proxy), None when it could not be asked. 401/403 are what an
        expired proxy token gets (it lasts about an hour) and 5xx what a busy
        edge gets: neither says the runtime is gone. A token known to be
        expired is not even tried on the tunnel, where the meter stands in;
        on the public backend, which has no meter, it is: a 404/410 still
        says gone, and its 401/403 is unknown as ever.
        """
        if not url or not token:
            return None
        if expires is not None and self.backend != "public":
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
            if expires <= datetime.now(timezone.utc):
                return None
        try:
            response = requests.get(url.rstrip("/") + "/api/kernels",
                                    params={"authuser": "0", "colab-runtime-proxy-token": token},
                                    headers={"X-Colab-Runtime-Proxy-Token": token, "X-Colab-Client-Agent": CLIENT_AGENT},
                                    timeout=(10, 20), allow_redirects=False)
        except requests.RequestException:
            return None
        if response.status_code == 200:
            return True
        if response.status_code in (404, 410):
            return False
        return None

    def confirm_gone(self, *, endpoint: str, url: str | None = None, token: str | None = None,
                     runtime_id: str | None = None, expires: datetime | None = None) -> bool | None:
        """Whether two independent signals agree the runtime is gone.

        Signal 1: it is missing from the listing. Signal 2: its own proxy
        answers 404/410, or - only when the proxy cannot be asked - the
        meter's runtime count is not higher than what the listing shows. A
        proxy that answers 200 means alive: the listing and the meter come
        from the same Colab service, so one glitch can fool both, and the
        proxy is the only independent check. (It does linger after an
        unassign, 200 for a minute or more, 404 from about 2.3 min: a
        release gc_profile made is the ledger's to settle, runtimes._ended;
        one made elsewhere is seen a few minutes later.) The meter counts only
        on the backend it belongs to (the tunnel). True: gone. False: listed,
        answering, or the meter counts more. None: missing from the listing
        but no second signal is available.
        """
        signal = self.gone_signal(endpoint=endpoint, url=url, token=token, runtime_id=runtime_id, expires=expires)
        return signal if signal in (False, None) else True

    def gone_signal(self, *, endpoint: str, url: str | None = None, token: str | None = None,
                    runtime_id: str | None = None, expires: datetime | None = None) -> str | bool | None:
        """confirm_gone, saying which second signal agreed: "proxy" (its 404/410: gone, at once) or "meter" (one
        check only: the listing and the meter are one Colab service, so callers wait for a second miss,
        runtimes.judge_gone). False and None as in confirm_gone."""
        live = self.assignments()
        if any(item.matches(endpoint, url, runtime_id) for item in live):
            return False
        alive = self.proxy_alive(url, token, expires)
        if alive is not None:
            return False if alive else "proxy"
        agrees = self.meter_agrees(len(live))
        return "meter" if agrees else agrees

    def meter_agrees(self, listed: int) -> bool | None:
        """Whether the meter counts no more runtimes than the `listed` ones (a second signal that one missing
        from the listing is gone); None when it cannot say: no reply, a reply without a rate or a count (`{}`),
        or a meter that belongs to another backend than the listing (the public one's is the tunnel's)."""
        if self.backend != "tunnel":
            return None
        try:
            count = meter_count(self.ccu_info())
        except GcError:
            return None
        return None if count is None else count <= listed


class PublicApi(ColabApi):
    """The public backend (colaboratory.googleapis.com), shaped like the tunnel one."""

    backend = "public"
    # The meter is tunnel-only; once the tunnel is gone it cannot vouch for an empty listing.
    meter_required = False

    def assignments(self) -> list[Assignment]:
        body = self._request("GET", f"{PUBLIC_API}/runtimes")
        if body is None or body == {} or body == {"runtimes": []}:
            return self._empty_listing()
        if not isinstance(body, dict) or not isinstance(body.get("runtimes", []), list):
            raise GcError("schema_changed", "The public API's runtime listing has an unexpected shape.",
                          details={"keys": sorted(body) if isinstance(body, dict) else type(body).__name__})
        return [Assignment.from_runtime(item) for item in body.get("runtimes") or []]

    def get_runtime(self, runtime_id: str) -> Assignment | None:
        try:
            return Assignment.from_runtime(self._request("GET", f"{PUBLIC_API}/runtimes/{runtime_id}"))
        except ColabApiError as error:
            if error.status == 404:
                return None
            raise

    def assign(self, *, shape: str = "standard", nbh: str | None = None, variant: str | None = None,
               accelerator: str | None = None) -> tuple[dict, str]:
        self.assign_posted = self.assign_refused = False
        if shape not in PUBLIC_SHAPES:
            raise GcError("bad_shape", f"Unknown shape '{shape}'. Use: {', '.join(PUBLIC_SHAPES)}.")
        nbh = nbh or notebook_hash()
        runtime_id = runtime_id_for(nbh)
        public_variant = {"GPU": "VARIANT_GPU", "TPU": "VARIANT_TPU"}.get((variant or "").upper(), "VARIANT_CPU")
        body = {"runtimeSpec": {"variant": public_variant,
                                "accelerator": accelerator if public_variant != "VARIANT_CPU" and accelerator
                                else "NONE", "shape": PUBLIC_SHAPES[shape]}}
        self.assign_posted = True
        try:
            operation = self._request("POST", f"{PUBLIC_API}/runtimes",
                                      params={"runtimeId": runtime_id, "requestId": str(uuid.uuid4())},
                                      body=body, retry=False, context="assign") or {}
        except GcError as error:
            if error.reason == "network":
                found = self.get_runtime(runtime_id)
                if found:
                    return found.response(), nbh
            self.assign_refused = isinstance(error, ColabApiError) and refuses(error)
            raise
        deadline = time.monotonic() + 600
        while not operation.get("done"):
            if time.monotonic() > deadline or not operation.get("name"):
                found = self.get_runtime(runtime_id)
                if found:
                    return found.response(), nbh
                raise GcError("assign_timeout", "The public API's create operation did not finish in 10 minutes.",
                              details={"operation": operation.get("name")})
            operation = self._request("GET", f"{PUBLIC_HOST}/v1/{operation['name']}:wait",
                                      params={"timeout": "30s"}) or {}
        error = operation.get("error")
        if error:
            code = error.get("code")
            if code == 6:  # ALREADY_EXISTS: the same id landed earlier
                found = self.get_runtime(runtime_id)
                if found:
                    return found.response(), nbh
            reason = LRO_CODES.get(code, "provider_error")
            self.assign_refused = True
            raise GcError(reason, f"The public API refused the runtime: {error.get('message') or code}.",
                          hint=("This account is throttled for new runtimes. Use another profile "
                                "(gc_profile up --profiles a,b) or wait." if reason == "throttled" else None),
                          details={"code": code})
        runtime = operation.get("response") or {}
        found = Assignment.from_runtime(runtime) if runtime.get("name") else self.get_runtime(runtime_id)
        if not found:
            raise GcError("assign_unexpected", "The public API's create operation returned no runtime.")
        return found.response(), nbh

    def find(self, nbh: str, *, shape: str = "standard", variant: str | None = None,
             accelerator: str | None = None) -> dict | None:
        found = self.get_runtime(runtime_id_for(nbh))
        return found.response() if found else None

    def unassign(self, endpoint: str, *, runtime_id: str | None = None) -> bool | None:
        if not runtime_id:
            for item in self.assignments():
                if item.endpoint == endpoint:
                    runtime_id = item.runtime_id
                    break
        if not runtime_id:
            return None
        # A first 404 is unproven, as on the tunnel: the caller confirms with the listing.
        return self._release("DELETE", f"{PUBLIC_API}/runtimes/{runtime_id}", statuses=RETRYABLE)

    def keep_alive(self, endpoint: str) -> str:
        return "unsupported"  # no public keep-alive route; keepalive.py switches to exec


def configured_backend(profile, backend: str | None = None) -> str:
    """tunnel | public | auto: the argument, then the profile's `backend`, then GC_PROFILE_BACKEND."""
    choice = (backend or (profile.raw.get("backend") if getattr(profile, "raw", None) else None)
              or os.environ.get("GC_PROFILE_BACKEND") or "tunnel").lower()
    if choice not in ("tunnel", "public", "auto"):
        raise GcError("bad_backend", f"Unknown backend '{choice}'. Use tunnel, public or auto.", exit_code=2)
    return choice


def api_for(profile, credentials=None, *, retries: int = 3, backend: str | None = None):
    """The backend for a profile: profile `backend`, then GC_PROFILE_BACKEND, then tunnel."""
    from .oauth import load_credentials

    choice = configured_backend(profile, backend)
    credentials = credentials or load_credentials(profile)
    if choice == "public":
        return PublicApi(credentials, quota_project=profile.quota_project, retries=retries)
    tunnel = ColabApi(credentials, quota_project=profile.quota_project, retries=retries)
    if choice == "tunnel":
        return tunnel
    try:
        tunnel.assignments()
        return tunnel
    except GcError as error:
        if error.reason in ("not_found", "gone_route", "redirected", "schema_changed") and profile.quota_project:
            tunnel.close()
            return PublicApi(credentials, quota_project=profile.quota_project, retries=retries)
        return tunnel


def _decode(text: str, url: str = "") -> Any:
    text = _strip(text).strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # A login page or an edge error page with HTTP 200 must not read as
        # "no runtimes": callers would prune live sessions on it.
        raise GcError("unexpected_reply", f"{url.split('?')[0] or 'Colab'} answered 2xx with non-JSON.",
                      details={"body": _short(text, 300)}) from None


def _retry_after(headers) -> float | None:
    """A reply's Retry-After in seconds (at most 120), or None."""
    value = headers.get("Retry-After")
    try:
        return min(float(value), 120.0) if value else None
    except ValueError:
        return None
