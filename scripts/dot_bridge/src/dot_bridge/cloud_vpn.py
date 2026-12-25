# SPDX-License-Identifier: 0BSD
"""The service's own VPN of a draft: read it, store a key in it, start the container again with it or without it.

The service runs a Tailscale node beside the container and gives it the stored key. Storing a key also attaches it to
the draft, but a container that runs gets the node only when it starts again. A container whose VPN has no working node
has no internet at all, and the service still calls it healthy (both measured 2026-12-25). A key travels only in the
body of one request. It is never part of a path, an error, a log line or a returned value.
"""

import re
import time

import httpx

from .errors import AsbRpcError, BridgeError
from .upstream import RetryBudget, backoff, check_status, request_deadline, require_identity

PROVIDER, METHOD = "tailscale", "auth_key"
KEY = re.compile(r"tskey-auth-[A-Za-z0-9-]{1,4000}")
TRIES = 3


class VpnUnsupported(BridgeError):
    """The account or its service offers no such node. Trying again does not help."""

    code = "vpn_unsupported"


class VpnConflict(BridgeError):
    """Somebody else changed the VPN or the draft since it was read. Nothing was stored."""

    code = "vpn_conflict"


class VpnRefused(BridgeError):
    """The service refused the request, or its answer cannot be read."""

    code = "vpn_refused"


def _text(value):
    return value if isinstance(value, str) and value and value.strip() == value else None


def _word(value):
    """`tailscale` for tailscale and for ENVIRONMENT_VPN_PROVIDER_TAILSCALE."""
    word = str(value or "").lower()
    for known in (PROVIDER, METHOD):
        if word == known or word.endswith("_" + known):
            return known
    return word


class CloudVpn:
    def __init__(self, asb):
        self.asb = asb

    def _request(self, verb, name, path, body=None, timeout=60.0):
        """One REST call beside the ASB endpoint. Only a read is repeated: a store or an attach may have worked."""
        asb = self.asb
        url = asb.asb_url.rsplit("/grpc", 1)[0] + path
        method = f"{verb} {name}"
        budget = RetryBudget(timeout, None)
        for attempt in range(TRIES):
            with request_deadline(budget.deadline):
                headers, used = asb._headers(accept="application/json")
            again = verb == "GET" and attempt + 1 < TRIES
            try:
                reply = asb._client.request(verb, url, json=body, headers=headers, timeout=budget.remaining())
            except httpx.HTTPError as exc:
                late = {"status_code": 504} if isinstance(exc, httpx.TimeoutException) else {}
                error = AsbRpcError(f"{method} had no answer ({type(exc).__name__}).", method=method, **late)
                if not again:
                    raise error from exc
                budget.retry(error, backoff(attempt), time.sleep)
                continue
            require_identity(reply)
            if reply.status_code == 401 and attempt == 0:
                with request_deadline(budget.deadline):
                    asb.auth.refresh(previous_access_token=used)
                continue
            check_status(asb.auth, reply)
            if reply.status_code in (409, 412):
                raise VpnConflict(
                    "The VPN or the draft changed meanwhile. Nothing was stored. Run the command again.",
                    details={"reason": "vpn_conflict"},
                )
            if reply.status_code < 400:
                break
            # The text of the service is left out: it could repeat a part of the request.
            status = reply.status_code
            error = AsbRpcError(f"{method} failed (HTTP {status}).", method=method, status_code=status)
            if not again or status < 500:
                raise error
            budget.retry(error, backoff(attempt), time.sleep)
        try:
            data = reply.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise VpnRefused("The service gave an unreadable answer about the VPN.", details={"reason": "vpn_answer"})
        return data

    @staticmethod
    def _path(config_id, draft_id):
        for value in (config_id, *([draft_id] if draft_id else [])):
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_~.:-]{1,200}", value):
                raise VpnRefused("Unexpected id of a configuration or a draft.", details={"reason": "vpn_id"})
        return f"/v1/environment-configs/{config_id}/vpn" + (f"?draft_id={draft_id}" if draft_id else "")

    def read(self, config_id, draft_id=None):
        """Whether the service offers it, and the version of the draft that the next request is about."""
        data = self._request("GET", "vpn", self._path(config_id, draft_id))
        offers = data.get("capabilities")
        supported = isinstance(offers, list) and any(
            isinstance(one, dict)
            and _word(one.get("provider")) == PROVIDER
            and METHOD in [_word(way) for way in one.get("auth_methods") or ()]
            for one in offers
        )
        revision = data.get("draft_revision")
        return {
            "supported": supported,
            "base": _text(data.get("base_version_id")),
            "revision": int(revision) if re.fullmatch(r"[0-9]{1,18}", str(revision)) else None,
        }

    @staticmethod
    def require_offer(state):
        if not state["supported"]:
            raise VpnUnsupported(
                "The service offers this account no Tailscale node beside its machines. The other ways stay.",
                details={"reason": "vpn_unsupported"},
            )

    def save(self, config_id, draft_id, key, state):
        """Store a key. `state` is a fresh `read`: nothing is stored if somebody changed the draft since then. A draft
        takes a second key only without the id and the etag of the first one (measured)."""
        self.require_offer(state)
        if not isinstance(key, str) or not KEY.fullmatch(key):
            raise VpnRefused("This is no Tailscale auth key.", details={"reason": "vpn_key"})
        if not state["base"] or state["revision"] is None:
            raise VpnRefused("The service named no version of the draft.", details={"reason": "vpn_answer"})
        body = {
            "draft_id": draft_id,
            "base_version_id": state["base"],
            "expected_draft_revision": state["revision"],
            "provider": PROVIDER,
            "auth_method": METHOD,
            "auth_key": key,
        }
        data = self._request("POST", "vpn", self._path(config_id, draft_id), body, timeout=120.0)
        stored = data.get("connection") if isinstance(data.get("connection"), dict) else {}
        revision = data.get("draft_revision")
        if not _text(stored.get("id")) or not re.fullmatch(r"[0-9]{1,18}", str(revision)):
            raise VpnRefused("The service did not confirm the stored VPN.", details={"reason": "vpn_answer"})
        return {**state, "revision": int(revision)}

    def restart(self, config_id, draft_id, state, *, detach=False):
        """Start the container of a draft again, with the stored VPN beside it or, with `detach`, without any. Its id
        and its files stay, every process in it ends."""
        body = {"base_version_id": state["base"], "expected_revision": state["revision"], "update_container": True}
        if detach:
            body["vpn_connection_id"] = ""
        self._path(config_id, draft_id)
        path = f"/v1/environment-configs/{config_id}/drafts/{draft_id}"
        return self._request("PATCH", "draft", path, body, timeout=180.0)
