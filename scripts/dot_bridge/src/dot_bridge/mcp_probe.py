# SPDX-License-Identifier: 0BSD
"""Small Streamable HTTP probe. Keep bearer, session, worker names and response bodies private."""

import ipaddress
import json
import re
import secrets
import time
from collections.abc import Iterator
from pathlib import Path

import httpx

from .agent_spec import is_worker_tool
from .errors import ValidationError, redact_text
from .install_mcp import probe_spec

_PROTOCOL = "2025-06-18"
_AGENT_TOOLS = ("worker_spawn", "worker_wait", "worker_result", "worker_close")


def _messages(response: httpx.Response) -> Iterator[dict]:
    if "text/event-stream" not in response.headers.get("content-type", "").lower():
        response.read()
        yield response.json()
        return
    data = []
    for line in response.iter_lines():
        if line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
        elif not line and data:
            yield json.loads("\n".join(data))
            data.clear()
    if data:
        yield json.loads("\n".join(data))


class _Rejected(ValidationError):
    """The server explicitly declined a request."""


class Peer:
    def __init__(self, client: httpx.Client, url: str):
        self.client = client
        self.url = url
        self.counter = 0
        self.progress = 0

    def request(self, method: str, params: dict) -> dict:
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        notify = method.startswith("notifications/")
        if not notify:
            self.counter += 1
            payload["id"] = self.counter
        label = params["name"] if method == "tools/call" else method
        try:
            with self.client.stream("POST", self.url, json=payload) as response:
                if not response.is_success:
                    raise ValidationError(f"{label}: HTTP {response.status_code}.")
                if notify:
                    return {}
                if method == "initialize" and "Mcp-Session-Id" in response.headers:
                    self.client.headers["Mcp-Session-Id"] = response.headers["Mcp-Session-Id"]
                for msg in _messages(response):
                    if not isinstance(msg, dict):
                        continue
                    if msg.get("method") == "notifications/progress":
                        self.progress += 1
                    if msg.get("id") != self.counter:
                        continue
                    result = msg.get("result")
                    if "error" in msg or (isinstance(result, dict) and result.get("isError") is True):
                        raise _Rejected(f"{label}: MCP request failed.")
                    if not isinstance(result, dict):
                        raise ValidationError(f"{label}: malformed reply.")
                    return result
        except (httpx.HTTPError, ValueError, RecursionError) as exc:
            raise ValidationError(f"{label}: {type(exc).__name__}.") from None
        raise ValidationError(f"{label}: missing matching reply.")

    def tool(self, name: str, /, **arguments) -> dict:
        params = {"name": name, "arguments": arguments}
        if name == "worker_wait":
            params["_meta"] = {"progressToken": self.counter + 1}
        reply = self.request("tools/call", params)
        content = reply.get("content", [])
        if not isinstance(content, list):
            raise ValidationError(f"{name}: invalid content.")
        data = reply.get("structuredContent")
        if isinstance(data, dict):
            return data
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                try:
                    data = json.loads(item["text"])
                except (ValueError, RecursionError):
                    continue
                if isinstance(data, dict):
                    return data
        raise ValidationError(f"{name}: missing structured result.")


def _field(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.@-]{0,30}", value) and redact_text(value) == value:
        return value
    return None


def worker_evidence(
    result: dict,
    model: str | None = None,
    effort: str | None = None,
    *,
    name: str | None = None,
    turn: int | None = None,
) -> dict:
    """Summarize one verbose worker_result. Missing proof is never a successful verification."""
    from .worker_plane import BILLING_BASIS

    settings = result.get("settings") or {}
    confirmation = settings.get("confirmed") or {}
    worker = next(iter(confirmation.values())) if isinstance(confirmation, dict) and len(confirmation) == 1 else {}
    routes = [row.get("route") for row in (result, settings, worker) if row.get("route")]
    route = _field(routes[0]) if routes else None
    fallback = result.get("fallback")
    fallback = fallback if isinstance(fallback, bool) else None
    if any(r in ("dot_worker_shared", "dot_coordinator") for r in routes):
        fallback = True
    guarantees = result.get("guarantees") or {}
    requested = settings.get("requested") or {}
    actual_model = _field(worker.get("model"))
    actual_effort = _field(worker.get("effort"))
    evidence = _field(worker.get("effort_evidence"))
    strategy = _field(worker.get("strategy"))
    if strategy not in BILLING_BASIS:
        strategy = None
    basis = worker.get("billing_basis")
    if basis not in BILLING_BASIS.values():
        basis = None
    verified = (
        route == "dot_worker"
        and strategy in ("fork", "fork_full")
        and basis == "forked_dot_thread"
        and name is not None
        and result.get("name") == name
        and list(confirmation) == [name]
        and type(turn) is int
        and type(result.get("turn")) is int
        and result["turn"] == turn
        and all(r == route for r in routes)
        and fallback is False
        and result.get("status") == "completed"
        and worker.get("status") == "completed"
        and not result.get("error_code")
        and not worker.get("error_code")
        and all(guarantees.get(field, True) is True for field in ("model", "effort"))
        and actual_model is not None
        and actual_model == model
        and requested.get("model", model) == model
        and not worker.get("rerouted_to")
        and worker.get("model_accepted") is True
        and actual_effort is not None
        and actual_effort == effort
        and requested.get("effort", effort) == effort
        and evidence in ("thread_default", "configuration_update", "unchanged_since_confirmed")
    )
    return {
        "route": route,
        "fallback": fallback,
        "model": actual_model,
        "effort": actual_effort,
        "effort_evidence": evidence,
        "strategy": strategy,
        "billing_basis": basis,
        "verified": verified,
    }


def _spawn(peer: Peer) -> dict:
    name = "probe-" + secrets.token_hex(6)
    start = time.monotonic()
    submission = dict(
        name=name, request_key=secrets.token_hex(16), backend="dots", prompt="Reply with exactly REMOTE_OK."
    )

    from .dot_limits import forced

    if forced():
        submission["force"] = True

    def submit():
        data = peer.tool("worker_spawn", **submission)
        if data.get("name") != name or not data.get("status"):
            raise ValidationError("Invalid spawn receipt.")
        return data

    try:
        receipt = submit()
    except _Rejected:
        raise
    except ValidationError as first:
        # The reply may have been lost after admission. Only a successful replay
        # of our unique key establishes ownership. Never close by name alone.
        try:
            receipt = submit()
        except ValidationError:
            raise ValidationError(f"{first} Spawn unconfirmed, cleanup unresolved.") from None
    turn = receipt.get("turn")
    failure = None
    try:
        for _ in range(20):
            wait = peer.tool("worker_wait", names=[name], timeout=30)
            ready = wait.get("ready") or []
            if isinstance(ready, dict):
                ready = [ready]
            matched = next((row for row in ready if isinstance(row, dict) and row.get("name") == name), None)
            if matched:
                if (
                    matched.get("status") not in (None, "completed")
                    or matched.get("error_code")
                    or matched.get("turn", turn) != turn
                ):
                    raise ValidationError("worker_wait: failed or mismatched turn.")
                break
        else:
            raise ValidationError("worker_wait: no result after 20 waits.")
        result = peer.tool("worker_result", name=name, turn=turn or 1, verbose=True)
        evidence = worker_evidence(result, receipt.get("model"), receipt.get("effort"), name=name, turn=turn)
        if (
            matched.get("status") != "completed"
            or type(matched.get("turn")) is not int
            or receipt.get("status") not in ("queued", "running", "completed")
            or receipt.get("error_code")
        ):
            evidence["verified"] = False
        marker = str(result.get("text", "")).strip() == "REMOTE_OK"
        if result.get("status") != "completed" or (evidence["verified"] and not marker):
            raise ValidationError("worker_result: worker failed or returned the wrong marker.")
        summary = {
            **evidence,
            "status": "completed" if evidence["verified"] else "degraded",
            "marker": marker,
            "progress_notifications": peer.progress,
            "elapsed_seconds": round(time.monotonic() - start, 2),
        }
    except Exception as exc:
        failure = exc
        raise
    finally:
        closed = {}
        for attempt in range(10):
            if attempt:
                time.sleep(1)
            try:
                closed = peer.tool("worker_close", name=name)
            except ValidationError:
                continue
            if closed.get("status") == "closed" and closed.get("remote_archive") in ("confirmed", "not_needed"):
                break
            if closed.get("remote_archive") == "failed":
                break
        if not (closed.get("status") == "closed" and closed.get("remote_archive") in ("confirmed", "not_needed")):
            reason = f"{failure} " if isinstance(failure, ValidationError) else ""
            raise ValidationError(reason + "Worker cleanup unresolved.") from failure
    summary["close"] = _field(closed.get("status"))
    summary["archive"] = _field(closed.get("remote_archive"))
    return summary


def _inspect(peer: Peer, spawn: bool) -> dict:
    init = peer.request(
        "initialize",
        {"protocolVersion": _PROTOCOL, "capabilities": {}, "clientInfo": {"name": "dot-bridge-probe", "version": "1"}},
    )
    version = init.get("protocolVersion")
    if not isinstance(version, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", version):
        raise ValidationError("initialize: invalid protocol version.")
    peer.client.headers["MCP-Protocol-Version"] = version
    peer.request("notifications/initialized", {})
    tools = set()
    params = {}
    for _ in range(100):
        page = peer.request("tools/list", params)
        tools.update(t["name"] for t in page["tools"] if isinstance(t, dict) and isinstance(t.get("name"), str))
        if not page.get("nextCursor"):
            break
        params = {"cursor": page["nextCursor"]}
    else:
        raise ValidationError("tools/list: too many pages.")
    info = init.get("serverInfo") or {}
    server_version = info.get("version")
    summary = {
        "protocol": version,
        "server": _field(info.get("name")),
        **probe_spec(info),
        "version": server_version
        if isinstance(server_version, str)
        and re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6}){1,3}(?:\+[a-f0-9]{12})?", server_version)
        else None,
        "tool_count": len(tools),
        "agent_tools": sorted(t for t in tools if is_worker_tool(t) and _field(t)),
        "capabilities": None,
    }
    if "bridge_capabilities" in tools:
        caps = peer.tool("bridge_capabilities")
        defaults = caps.get("defaults") or {}
        selected = {k: _field(defaults.get(k)) for k in ("backend", "model", "effort")}
        effort = defaults.get("effort")
        if isinstance(effort, dict):
            selected["effort"] = _field(effort.get("value"))
            selected["fallback"] = _field(effort.get("fallback"))
            source = effort.get("source")
            if isinstance(source, str) and re.fullmatch(r"[a-zA-Z_ -]{1,48}", source) and redact_text(source) == source:
                selected["effort_source"] = source
        summary["capabilities"] = {
            "defaults": selected,
            "fork_sources": caps.get("fork_sources") if type(caps.get("fork_sources")) is int else None,
            "managed_slot_free": (caps.get("managed_slot") or {}).get("free") is True,
        }
        cache = caps.get("capability_cache")
        if isinstance(caps.get("refreshing"), bool):
            summary["capabilities"]["refreshing"] = caps["refreshing"]
        elif isinstance(cache, dict) and isinstance(cache.get("refreshing"), bool):
            summary["capabilities"]["refreshing"] = cache["refreshing"]
    if spawn:
        if not set(_AGENT_TOOLS).issubset(tools):
            raise ValidationError("Server lacks the full agent lifecycle. No worker started.")
        summary["worker"] = _spawn(peer)
    session = peer.client.headers.get("Mcp-Session-Id")
    if session and session in json.dumps(summary, ensure_ascii=False):
        raise ValidationError("MCP response reflected session credentials.")
    return summary


def probe(url: str, token_file: Path, *, spawn: bool) -> dict:
    try:
        endpoint = httpx.URL(url)
    except httpx.InvalidURL:
        raise ValidationError("Invalid MCP URL.") from None
    if endpoint.scheme not in ("http", "https") or not endpoint.host or endpoint.userinfo:
        raise ValidationError("Expected an HTTP(S) MCP endpoint without embedded credentials.")
    if endpoint.scheme == "http" and endpoint.host != "localhost":
        try:
            loopback = ipaddress.ip_address(endpoint.host).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise ValidationError("Use HTTPS for a non-loopback MCP endpoint.")
    try:
        token = token_file.expanduser().read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError):
        raise ValidationError("Cannot read MCP token file.") from None
    if not re.fullmatch(r"[!-~]+", token):
        raise ValidationError("Expected one raw bearer in the token file.")
    headers = {
        "Authorization": "Bearer " + token,
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": _PROTOCOL,
    }
    try:
        with httpx.Client(headers=headers, trust_env=False, timeout=90) as client:
            report = _inspect(Peer(client, url), spawn)
    except (KeyError, TypeError, AttributeError):
        raise ValidationError("Malformed MCP reply.") from None
    if token in json.dumps(report, ensure_ascii=False):
        raise ValidationError("MCP response reflected credentials.")
    return report
