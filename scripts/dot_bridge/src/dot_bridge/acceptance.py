# SPDX-License-Identifier: 0BSD
"""`dot_bridge acceptance`: test the real clients the way a user does.

Unit tests prove the bridge's own logic; this proves what a person sees. Each client is driven
through its real entry point against a profile's home and its gateway:

- desktop: the ChatGPT Desktop's own bundled `codex.exe app-server` (found dynamically), spoken to
  over stdio JSON-RPC exactly as the app does (`initialize` as `codex_desktop` with `experimentalApi`).
  Checks the model picker (`model/list`), the configured model and its efforts, the context window,
  and the running app's composer log alongside `account/rateLimits/read`. `--live` runs one ephemeral thread whose turn
  makes one shell tool call, confirms the requested model and effort in the gateway access log, and
  tries one sub-agent spawn (reported, not required).
- codex-cli: `codex exec` with an explicit model and effort in a disposable folder (`--ephemeral`,
  `-s danger-full-access`: the Windows package sandbox fails outside the app identity). Live only.
- mcp: a generic stdio MCP client on `dot_bridge mcp`: initialize, tools/list, and live
  worker_spawn -> worker_wait -> worker_result -> worker_close (the answer must be in `content[0].text` and
  `structuredContent.text`).
- openai: plain OpenAI-compatible requests to the gateway (`/v1/responses`, `/v1/chat/completions`).

The report is pass/fail JSON per check with timings. It never contains a token, a thread or turn id,
a path or an account name. Nothing in the profile is changed: live threads are ephemeral and the
disposable folders are removed.
"""

from __future__ import annotations

import json
import math
import os
import queue
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .catalog import local_catalog_path, read_local_catalog, resolve_alias, supported_efforts
from .desktop_usage import blocked, rpc_blocked
from .gateway import _reusable_token, gateway_refusal, managed_request, verified_gateway
from .native_exe import windows_image_problem
from .profiles import ProfileContext
from .registry import process as bridge_env
from .worker_plane import short_hash

CLIENTS = ("desktop", "codex-cli", "mcp", "openai")
DESKTOP_CLIENT_INFO = {"name": "codex_desktop", "title": "dot_bridge acceptance", "version": "0.0.0"}
RPC_TIMEOUT_S = 60.0
# The tools a live `mcp` acceptance check runs, in order (the README table is generated from this).
MCP_LIVE_TOOLS = ("worker_spawn", "worker_wait", "worker_result", "worker_close")


@dataclass
class Check:
    client: str
    check: str
    ok: bool | None  # None: skipped
    ms: int = 0
    detail: str = ""
    required: bool = True

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"client": self.client, "check": self.check, "ms": self.ms}
        out["status"] = "skip" if self.ok is None else ("pass" if self.ok else ("fail" if self.required else "warn"))
        if self.detail:
            out["detail"] = self.detail[:400]
        return out


@dataclass
class Report:
    checks: list[Check] = field(default_factory=list)
    mcp_effort: str | None = None
    mcp_effort_source: str | None = None
    credential: str | None = field(default=None, repr=False)
    instruction_canaries: dict[str, str] = field(default_factory=lambda: {"mcp": "not run", "gateway": "not run"})

    def scrub(self, detail: str) -> str:
        return detail.replace(self.credential, "<redacted>") if self.credential else detail

    def run(self, client: str, name: str, fn: Callable[[], tuple[bool | None, str]], *, required: bool = True) -> bool:
        started = time.monotonic()
        try:
            ok, detail = fn()
        except Exception as exc:  # noqa: BLE001 - a crashed check is a failed check, never a crashed report
            ok, detail = False, f"{type(exc).__name__}: {_safe(self.scrub(str(exc)))}"
        self.checks.append(
            Check(client, name, ok, int((time.monotonic() - started) * 1000), self.scrub(detail), required)
        )
        return bool(ok)

    def skip(self, client: str, name: str, why: str) -> None:
        self.checks.append(Check(client, name, None, 0, self.scrub(why)))


def _safe(text: str) -> str:
    """Error text without paths or long opaque values."""
    from .errors import redact_text

    out = redact_text(text)
    home = str(Path.home())
    return out.replace(home, "~").replace(home.replace("\\", "/"), "~")[:300]


# --------------------------------------------------------------------------- environment


def _gateway_credentials(home: Path, base: str) -> tuple[str | None, bool]:
    """Allow the managed token only for the verified listener."""
    local = _reusable_token(home / ".dot_bridge" / "managed-token.txt")
    if local and verified_gateway(home, base):
        return local, True
    explicit = (bridge_env.get("DOT_BRIDGE_HTTP_TOKEN") or "").strip()
    return (explicit if explicit and explicit != local else None), False


def gateway_token(home: Path, base: str) -> str | None:
    return _gateway_credentials(home, base)[0]


def gateway_base(config: dict[str, Any], port: int | None) -> str:
    if port is not None:
        return f"http://127.0.0.1:{int(port)}/v1"
    entry = (config.get("model_providers") or {}).get("dot_bridge") or {}
    return str(entry.get("base_url") or "http://127.0.0.1:18426/v1").rstrip("/")


def desktop_codex(explicit: str | None = None) -> str | None:
    """The app's bundled codex (newest package first); an explicit path wins."""
    if explicit:
        return explicit if Path(explicit).is_file() else None
    from .runtime_env import codex_candidates

    for cand in codex_candidates():
        if cand.source in ("package", "electron", "bundle"):
            return cand.path
    return None


def cli_codex(explicit: str | None = None) -> str | None:
    """The `codex` a person runs: PATH first, then the app's bundled one."""
    if explicit:
        return explicit if Path(explicit).is_file() else None
    from .runtime_env import codex_candidates

    found = codex_candidates(reject_batch_shims=True)
    for cand in found:
        if cand.source == "path":
            return cand.path
    return found[0].path if found else None


ACCEPTANCE_ROOT = Path.home() / ".cache" / "dot_bridge-acceptance"


def disposable_dir(_home: Path | None = None) -> Path:
    """A fresh working folder outside %TEMP% (codex refuses its helper binaries under TEMP) and outside
    every Codex home, so the profile under test is not touched. `remove_dir` deletes it again."""
    ACCEPTANCE_ROOT.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="run-", dir=str(ACCEPTANCE_ROOT)))


def remove_dir(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)
    try:
        ACCEPTANCE_ROOT.rmdir()  # only when empty
    except OSError:
        pass


def agent_status(payload: Any, name: str) -> str | None:
    """The status a tool result reports for one agent, wherever it nests it."""
    if isinstance(payload, dict):
        if payload.get("name") == name and isinstance(payload.get("status"), str):
            return payload["status"]
        values = list(payload.values())
    elif isinstance(payload, list):
        values = payload
    else:
        return None
    for value in values:
        found = agent_status(value, name)
        if found:
            return found
    return None


def access_entries(home: Path, since: float) -> list[dict[str, Any]]:
    """Gateway access-log entries written at or after `since` (epoch seconds)."""
    import datetime as dt

    path = Path(home) / ".dot_bridge" / "gateway-access.jsonl"
    out: list[dict[str, Any]] = []
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 2 * 1024 * 1024))
            lines = fh.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            entry = json.loads(line)
            ts = dt.datetime.fromisoformat(str(entry.get("ts")).replace("Z", "+00:00")).timestamp()
        except (ValueError, TypeError, AttributeError):
            continue
        if ts >= since - 1:
            out.append(entry)
    return out


def confirm_in_log(
    home: Path,
    since: float,
    model: str,
    effort: str | None,
    *,
    want_tool_call: bool = False,
    thread_id: str | None = None,
    turn_id: str | None = None,
) -> tuple[bool, str]:
    """The requested model and effort reached the gateway (and the server confirmed the effort)."""
    model, effort, _ = resolve_alias(model, effort, read_local_catalog(local_catalog_path(home)))
    gens = [
        e
        for e in access_entries(home, since)
        if e.get("path") in ("/v1/responses", "/v1/chat/completions")
        and e.get("status") == 200
        and (thread_id is None or e.get("conv") == short_hash(thread_id))
        and (turn_id is None or e.get("turn") == short_hash(turn_id))
    ]
    if not gens:
        return False, "no successful generation in the gateway access log since the turn started"
    models = sorted({str(e.get("model")) for e in gens})
    efforts = sorted({str(e.get("effort")) for e in gens})
    confirmed = sorted({str(e.get("confirmed_effort")) for e in gens if e.get("confirmed_effort")})
    billing = sorted({str(e.get("billing") or e.get("route") or e.get("plane")) for e in gens})
    conflicts = {
        (e.get("conv"), e.get("turn")) for e in gens if e.get("effective_model") and e["effective_model"] != model
    }
    verified = [
        e
        for e in gens
        if e.get("billing") == "dot"
        and e.get("route") == "dot_worker"
        and e.get("outcome") in ("completed", "tool_pause")
        and not e.get("error_code")
        and e.get("model") == model
        and e.get("requested_model", model) == model
        and (e.get("conv"), e.get("turn")) not in conflicts
        and (effort is None or e.get("effort") == e.get("confirmed_effort") == effort)
    ]
    # A tool pause is an intermediate response. Require a completed generation
    # for that same turn before accepting its tool evidence.
    completed = {(e.get("conv"), e.get("turn")) for e in verified if e["outcome"] == "completed"}
    ok = any(
        (e.get("conv"), e.get("turn")) in completed and (not want_tool_call or int(e.get("tool_calls") or 0) > 0)
        for e in verified
    )
    tools = sum(int(e.get("tool_calls") or 0) for e in gens)
    detail = (
        f"requests={len(gens)} model_conflicts={len(conflicts)} model={','.join(models)} effort={','.join(efforts)} "
        f"confirmed_effort={','.join(confirmed) or 'none'} route={','.join(billing)} tool_calls={tools}"
    )
    return ok, detail


# --------------------------------------------------------------------------- JSON-RPC over stdio


class StdioRpc:
    """A newline-delimited JSON-RPC peer on a child process (codex app-server, an MCP server)."""

    def __init__(self, argv: list[str], *, env: dict[str, str], cwd: str, jsonrpc: bool = False) -> None:
        from .catalog import read_home_config

        self.jsonrpc = jsonrpc
        self.home = Path(env["CODEX_HOME"])
        # Pin the provider the app-server loads. A later config change must not redirect verification.
        self.provider_base = None if jsonrpc else gateway_base(read_home_config(self.home), None)
        self.proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=cwd,
        )
        self.messages: queue.Queue[dict[str, Any]] = queue.Queue()
        self.notifications: list[dict[str, Any]] = []
        self.stderr_lines: list[str] = []
        self._next = 0
        self._lock = threading.Lock()
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._read_err, daemon=True).start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for raw in self.proc.stdout:
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if isinstance(msg, dict):
                self.messages.put(msg)

    def _read_err(self) -> None:
        assert self.proc.stderr is not None
        for raw in self.proc.stderr:
            line = raw.decode("utf-8", errors="replace").strip()
            if line:
                self.stderr_lines.append(line[:500])
                del self.stderr_lines[:-400]

    def send(self, payload: dict[str, Any]) -> None:
        if self.jsonrpc:
            payload = {"jsonrpc": "2.0", **payload}
        assert self.proc.stdin is not None
        with self._lock:
            if payload.get("method") == "turn/start":
                from .errors import ValidationError

                if reason := _dot_refusal(self.home, self.provider_base):
                    raise ValidationError(reason)
            self.proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
            self.proc.stdin.flush()

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        self.send({"method": method, **({"params": params} if params is not None else {})})

    def request(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = RPC_TIMEOUT_S) -> Any:
        self._next += 1
        rid = self._next
        self.send({"id": rid, "method": method, "params": params or {}})
        return self.wait_reply(rid, timeout)

    def wait_reply(self, rid: int, timeout: float) -> Any:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            msg = self.next_message(deadline)
            if msg is None:
                break
            if msg.get("id") == rid and "method" not in msg:
                if "error" in msg:
                    err = msg["error"] if isinstance(msg["error"], dict) else {"message": str(msg["error"])}
                    raise RuntimeError(f"{err.get('message')}")
                return msg.get("result")
        raise TimeoutError(f"no reply within {int(timeout)}s")

    def next_message(self, deadline: float) -> dict[str, Any] | None:
        """The next message; server requests are answered, notifications are kept and returned."""
        while time.monotonic() < deadline:
            if self.proc.poll() is not None and self.messages.empty():
                raise RuntimeError(f"the child exited ({self.proc.returncode})")
            try:
                msg = self.messages.get(timeout=min(0.5, max(0.01, deadline - time.monotonic())))
            except queue.Empty:
                continue
            if "method" in msg and "id" in msg:
                self._answer(msg)
                continue
            if "method" in msg:
                self.notifications.append(msg)
            return msg
        return None

    def _answer(self, msg: dict[str, Any]) -> None:
        """Approve the disposable run's own command and file approvals; refuse anything else."""
        method = str(msg.get("method"))
        if "Approval" in method or "requestApproval" in method:
            self.send({"id": msg["id"], "result": {"decision": "accept"}})
        else:
            self.send({"id": msg["id"], "error": {"code": -32601, "message": "not supported by the acceptance client"}})

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            from .runtime_env import terminate_process_tree

            terminate_process_tree(self.proc)
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def _child_env(home: Path, token: str | None) -> dict[str, str]:
    """Isolate the client from any credentials inherited from a gateway shell."""
    env = {k: v for k, v in bridge_env.items() if not k.upper().startswith(("CODEX_", "DOT_BRIDGE_"))}
    env["CODEX_HOME"] = str(home)
    if token:
        env["DOT_BRIDGE_HTTP_TOKEN"] = token
    env.setdefault("RUST_LOG", "warn")
    return env


# --------------------------------------------------------------------------- desktop


_SEND_BLOCKERS = {"usage-limit", "codex-home-policy", "loading-local-config", "workspace-policy"}
_COMPOSER = re.compile(r"Composer send blocked reasons=([a-z,-]*)")


def _composer_verdict(packages: Path, pid: int, launched: float) -> tuple[bool, str]:
    """Read only logs from the current instance, including rotations over midnight."""
    pattern = "OpenAI.Codex_*/LocalCache/Local/Codex/Logs/????/??/??/*.log"
    logs = []
    try:
        for path in packages.glob(pattern):
            if not re.search(rf"(?:^|-){pid}(?:-t\d+-|[.]log$)", path.name):
                continue
            stat = path.stat()
            if stat.st_mtime >= launched and stat.st_size and (os.name != "nt" or stat.st_birthtime >= launched - 1):
                logs.append((stat.st_mtime, path))
        for _, path in sorted(logs, reverse=True):
            last = None
            with path.open(encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    match = _COMPOSER.search(line)
                    if match:
                        last = set(match[1].split(","))
            if last is not None:
                blockers = sorted(last & _SEND_BLOCKERS)
                if blockers:
                    return False, "Composer send blocked reasons=" + ",".join(blockers)
                return True, "No policy or usage block in the latest composer verdict"
    except OSError:
        return False, "Cannot read the running app's log"
    if not logs:
        return False, "No current Desktop log for the running profile"
    return True, "No composer blocks logged by the running app"


def _running_composer(context: ProfileContext | None) -> tuple[bool, str]:
    if context is None or os.name != "nt" or not bridge_env.get("LOCALAPPDATA"):
        return False, "Cannot verify the running Desktop profile on this host"
    profile = next(
        (p for p in context.discovered if p.name == context.name and p.codex_home == context.codex_home), None
    )
    if profile is None:
        return False, "No Desktop profile matches this Codex home"
    # Reuse cg_profile's process and user-data-dir checks, including Electron child filtering.
    from .distribution import resource

    script = resource("cg_profile.ps1")
    env = dict(
        bridge_env.copy(), BRIDGE_PROFILE_DIR=str(profile.user_data_dir or ""), BRIDGE_PROFILE_SCRIPT=str(script)
    )
    query = """
$ErrorActionPreference = 'Stop'
. $env:BRIDGE_PROFILE_SCRIPT
$view = [pscustomobject]@{ IsDefault = -not $env:BRIDGE_PROFILE_DIR; UserDataDir = $env:BRIDGE_PROFILE_DIR }
$instances = @(Get-ChatGptInstances | Where-Object { Test-InstanceMatch $_ $view })
if ($instances.Count -ne 1) { exit 1 }
$app = $instances[0]
@{ pid = $app.Pid; start = ([datetimeoffset]$app.Started).ToUnixTimeMilliseconds() } | ConvertTo-Json -Compress
"""
    try:
        proc = subprocess.run(
            ["pwsh", "-NoProfile", "-Command", query],
            env=env,
            capture_output=True,
            timeout=15,
            check=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        instance = json.loads(proc.stdout)
        return _composer_verdict(Path(env["LOCALAPPDATA"]) / "Packages", int(instance["pid"]), instance["start"] / 1000)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return False, "Could not identify a single running Desktop app for this profile"


def _desktop(
    report: Report,
    home: Path,
    config: dict[str, Any],
    *,
    live: bool,
    model: str,
    effort: str | None,
    codex_bin: str | None,
    timeout: float,
    token: str | None,
    profile_context: ProfileContext | None = None,
) -> None:
    from .desktop import backend_state, passthrough_status

    client = "desktop"
    relay = passthrough_status(home, backend_state(home, config))
    if relay["configured"]:
        report.run(
            client, "usage_passthrough", lambda: (relay["healthy"], f"matching gateway healthy={relay['healthy']}")
        )
    exe = desktop_codex(codex_bin)
    if not exe:
        report.run(client, "bundled_codex", lambda: (False, "the ChatGPT Desktop's bundled codex was not found"))
        return
    if problem := windows_image_problem(exe):
        report.run(client, "bundled_codex", lambda: (False, problem))
        return
    report.run(client, "bundled_codex", lambda: (True, "found the app's bundled codex"))
    work = disposable_dir(home)
    rpc: StdioRpc | None = None
    try:
        env = _child_env(home, token)
        env.pop("CODEX_API_BASE_URL", None)
        if relay["healthy"]:
            env["CODEX_API_BASE_URL"] = relay["base"]
        rpc = StdioRpc([exe, "-c", "features.code_mode_host=true", "app-server"], env=env, cwd=str(work))
        server = rpc

        def initialize() -> tuple[bool, str]:
            res = server.request(
                "initialize", {"clientInfo": DESKTOP_CLIENT_INFO, "capabilities": {"experimentalApi": True}}
            )
            server.notify("initialized")
            return isinstance(res, dict), "initialize answered"

        if not report.run(client, "initialize", initialize):
            return
        listing: dict[str, Any] = {}

        def model_list() -> tuple[bool, str]:
            res = server.request("model/list", {"includeHidden": True})
            data = res.get("data") if isinstance(res, dict) else None
            listing["rows"] = data if isinstance(data, list) else []
            n = len(listing["rows"])
            return n > 0, f"{n} models (an empty list is the empty 'Custom' picker)"

        report.run(client, "model_list", model_list)

        def configured_model() -> tuple[bool, str]:
            row = next((r for r in listing.get("rows", []) if r.get("model") == model or r.get("id") == model), None)
            if row is None:
                return False, f"{model} is not in model/list"
            efforts = [
                e.get("reasoningEffort") for e in row.get("supportedReasoningEfforts") or [] if isinstance(e, dict)
            ]
            if effort and effort not in efforts:
                return False, f"{model} lists efforts {','.join(map(str, efforts))}; {effort} is missing"
            return True, f"{model} efforts={','.join(map(str, efforts))} default={row.get('defaultReasoningEffort')}"

        report.run(client, "configured_model", configured_model)

        def context_window() -> tuple[bool, str]:
            path = config.get("model_catalog_json")
            rows = read_local_catalog(Path(path)) if isinstance(path, str) else None
            unknown = [line for line in server.stderr_lines if "Unknown model" in line]
            if unknown:
                return False, "codex logged 'Unknown model' (fallback model metadata)"
            row = next((r for r in rows or [] if r.get("slug") == model), None)
            if row is None:
                return False, "no catalog row for the model (model_catalog_json missing or without it)"
            window = row.get("context_window")
            maximum = row.get("max_context_window")
            ok = isinstance(window, int) and (not isinstance(maximum, int) or window >= maximum)
            pct = row.get("effective_context_window_percent")
            return (
                ok,
                f"context_window={window} max={maximum} effective_percent={pct} "
                f"efforts={','.join(supported_efforts(row))}",
            )

        report.run(client, "context_window", context_window)

        def usage_check() -> tuple[bool, str]:
            if relay["configured"]:
                import httpx

                if not relay["healthy"]:
                    return False, "Desktop usage passthrough unavailable"
                with httpx.Client(trust_env=False, timeout=12) as http:
                    response = http.get(relay["base"] + "/wham/usage")
                    if response.status_code != 200:
                        return False, f"Desktop usage HTTP {response.status_code}"
                    usage = response.json()
                if not isinstance(usage, dict) or not isinstance(usage.get("rate_limit"), dict):
                    return False, "Missing Desktop rate limit"
                denied = blocked(usage)
                return not denied, f"Desktop usage passthrough blocked={denied}"
            try:
                res = server.request("account/rateLimits/read", {})
            except RuntimeError as exc:
                return False, f"rate limits unreadable ({_safe(str(exc))}); run `dot_bridge use dots`"
            allowed = res.get("ordinaryUsageAllowed") if isinstance(res, dict) else None
            limits = res.get("rateLimits") if isinstance(res, dict) else None
            reached = isinstance(limits, dict) and limits.get("spendControlReached") is True
            kind = limits.get("rateLimitReachedType") if isinstance(limits, dict) else None
            name = limits.get("limitName") if isinstance(limits, dict) else None
            ok = isinstance(res, dict) and not rpc_blocked(res)
            return ok, f"ordinaryUsageAllowed={allowed} spendControlReached={reached} reachedType={kind} limit={name}"

        def send_enabled() -> tuple[bool, str]:
            composer_ok, verdict = _running_composer(profile_context)
            if not composer_ok:
                return False, verdict
            usage_ok, usage_detail = usage_check()
            return composer_ok and usage_ok, f"{verdict}. {usage_detail}"

        report.run(client, "send_enabled", send_enabled)

        def auth_scope() -> tuple[bool, str]:
            res = server.request("account/read", {})
            signed_in = isinstance(res, dict) and res.get("account") is not None
            if relay["configured"]:
                return signed_in, "signed in with Dot usage" if signed_in else "expected signed-in Desktop"
            return True, "signed in (app reads Codex usage)" if signed_in else "own token (signed-out scope)"

        report.run(client, "auth_scope", auth_scope)
        if not live:
            return
        _desktop_turn(report, server, home, work, model=model, effort=effort, timeout=timeout)
    finally:
        if rpc is not None:
            rpc.close()
        remove_dir(work)


def _await_turn(server: StdioRpc, deadline: float) -> dict[str, Any]:
    """Collect one turn's items until turn/completed."""
    seen: dict[str, Any] = {
        "commands": [],
        "messages": [],
        "collab": 0,
        "windows": set(),
        "status": None,
        "error": None,
    }
    while time.monotonic() < deadline:
        msg = server.next_message(deadline)
        if msg is None:
            break
        method = msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "item/completed":
            item = params.get("item") if isinstance(params.get("item"), dict) else {}
            kind = item.get("type")
            if kind == "commandExecution":
                seen["commands"].append(item)
            elif kind == "agentMessage":
                seen["messages"].append(str(item.get("text") or ""))
            elif kind in ("collabAgentToolCall", "subAgentActivity"):
                seen["collab"] += 1
        elif method == "thread/tokenUsage/updated":
            usage = params.get("tokenUsage") if isinstance(params.get("tokenUsage"), dict) else {}
            if usage.get("modelContextWindow"):
                seen["windows"].add(usage["modelContextWindow"])
        elif method == "turn/completed":
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            seen["status"] = turn.get("status")
            seen["error"] = turn.get("error")
            return seen
        elif method == "error":
            seen["error"] = params.get("error") or params
    seen["status"] = seen["status"] or "timeout"
    return seen


def _desktop_turn(
    report: Report,
    server: StdioRpc,
    home: Path,
    work: Path,
    *,
    model: str,
    effort: str | None,
    timeout: float,
) -> None:
    client = "desktop"
    nonce = "acc" + secrets.token_hex(4)
    thread: dict[str, Any] = {}

    def thread_start() -> tuple[bool, str]:
        res = server.request(
            "thread/start",
            {
                "modelProvider": "dot_bridge",
                "cwd": str(work),
                "ephemeral": True,
                "model": model,
                "approvalPolicy": "never",
                "sandbox": "danger-full-access",
            },
        )
        tid = (res.get("thread") or {}).get("id") if isinstance(res, dict) else None
        thread["id"] = tid
        provider = res.get("modelProvider") if isinstance(res, dict) else None
        if not tid or provider != "dot_bridge":
            return False, "Desktop did not confirm the Dot provider."
        return True, "ephemeral thread on dot_bridge"

    if not report.run(client, "thread_start", thread_start):
        return
    started = time.time()

    def tool_turn() -> tuple[bool, str]:
        for attempt in (1, 2):
            prompt = (
                "This checks shell tool execution. You MUST invoke the shell tool exactly once now. "
                "A text-only response fails the test. Execute this command and no other command:\n"
                f"echo {nonce}\nWait for the tool result, then reply with only its stdout."
            )
            if attempt == 2:
                prompt = "The previous turn had no shell call. " + prompt
            result = server.request(
                "turn/start",
                {
                    "threadId": thread["id"],
                    "input": [{"type": "text", "text": prompt}],
                    "model": model,
                    "effort": effort,
                },
            )
            thread["turn"] = ((result or {}).get("turn") or {}).get("id")
            seen = _await_turn(server, time.monotonic() + timeout)
            if seen["status"] != "completed" or seen["commands"] or seen["error"] or not seen["messages"]:
                break
        ran = [c for c in seen["commands"] if nonce in str(c.get("command") or "") and c.get("exitCode") in (0, None)]
        replied = any(nonce in m for m in seen["messages"])
        ok = seen["status"] == "completed" and bool(ran) and replied
        windows = ",".join(str(w) for w in sorted(seen["windows"])) or "unreported"
        err = f" error={_safe(json.dumps(seen['error']))}" if seen.get("error") else ""
        return (
            ok,
            f"attempts={attempt} status={seen['status']} shell_calls={len(seen['commands'])} "
            f"reply_has_marker={replied} window={windows}{err}",
        )

    report.run(client, "live_tool_turn", tool_turn)
    report.run(
        client,
        "gateway_confirms",
        lambda: confirm_in_log(
            home, started, model, effort, want_tool_call=True, thread_id=thread["id"], turn_id=thread.get("turn")
        ),
    )

    def subagent() -> tuple[bool, str]:
        prompt = (
            "Spawn exactly one sub-agent with your agent-spawning tool. Ask it to reply with the single word "
            f"{nonce}b. Wait for it, then reply with its answer only."
        )
        server.request(
            "turn/start",
            {"threadId": thread["id"], "input": [{"type": "text", "text": prompt}], "model": model, "effort": effort},
        )
        seen = _await_turn(server, time.monotonic() + timeout)
        replied = any(f"{nonce}b" in message for message in seen["messages"])
        ok = seen["status"] == "completed" and seen["collab"] > 0 and replied
        return ok, f"status={seen['status']} collab_items={seen['collab']} reply_has_marker={replied}"

    report.run(client, "live_subagent", subagent, required=False)


# --------------------------------------------------------------------------- codex-cli


def _codex_cli(
    report: Report,
    home: Path,
    *,
    live: bool,
    model: str,
    effort: str | None,
    codex_bin: str | None,
    timeout: float,
    token: str | None,
) -> None:
    client = "codex-cli"
    exe = cli_codex(codex_bin)
    if not exe:
        report.run(client, "codex_binary", lambda: (False, "no codex binary on PATH or in the app"))
        return

    if problem := windows_image_problem(exe):
        report.run(client, "codex_binary", lambda: (False, problem[:80]))
        return

    def version() -> tuple[bool, str]:
        res = subprocess.run(
            [exe, "--version"], capture_output=True, text=True, timeout=30, env=_child_env(home, token)
        )
        return res.returncode == 0, (res.stdout or res.stderr).strip()[:80]

    report.run(client, "codex_binary", version)
    if not live:
        report.skip(client, "live_exec", "needs --live")
        return
    work = disposable_dir(home)
    try:
        nonce = "acc" + secrets.token_hex(4)
        started = time.time()

        thread_id = None

        def exec_turn() -> tuple[bool, str]:
            nonlocal thread_id
            if reason := _client_refusal(home):
                return False, reason
            argv = [exe, "exec", "--json", "--ephemeral", "--skip-git-repo-check", "-s", "danger-full-access"]
            argv += ["-C", str(work), "-m", model, "-c", 'model_provider="dot_bridge"']
            if effort:
                argv += ["-c", f'model_reasoning_effort="{effort}"']
            argv.append(f"Run exactly one shell command: echo {nonce}\nThen reply with only the text it printed.")
            res = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=_child_env(home, token),
                cwd=str(work),
                stdin=subprocess.DEVNULL,
            )
            events = []
            for line in (res.stdout or "").splitlines():
                try:
                    events.append(json.loads(line))
                except ValueError:
                    continue
            thread_id = next(
                (e.get("thread_id") for e in events if isinstance(e, dict) and e.get("type") == "thread.started"), None
            )
            items = [e.get("item") or {} for e in events if isinstance(e, dict) and e.get("type") == "item.completed"]
            ran = any(i.get("type") == "command_execution" and nonce in str(i.get("command")) for i in items)
            replied = any(i.get("type") == "agent_message" and nonce in str(i.get("text")) for i in items)
            ok = res.returncode == 0 and ran and replied
            tail = "" if ok else f" stderr={_safe((res.stderr or '').strip()[-200:])}"
            return ok, f"exit={res.returncode} shell_call={ran} reply_has_marker={replied}{tail}"

        report.run(client, "live_exec", exec_turn)
        report.run(
            client,
            "gateway_confirms",
            lambda: (
                confirm_in_log(home, started, model, effort, thread_id=thread_id, want_tool_call=True)
                if thread_id
                else (False, "CLI did not return a thread ID")
            ),
        )
    finally:
        remove_dir(work)


# --------------------------------------------------------------------------- mcp


def _tool_text(result: Any) -> tuple[str, str]:
    content = result.get("content") if isinstance(result, dict) else None
    first = content[0].get("text") if isinstance(content, list) and content and isinstance(content[0], dict) else ""
    structured = result.get("structuredContent") if isinstance(result, dict) else None
    text = structured.get("text") if isinstance(structured, dict) else ""
    return str(first or ""), str(text or "")


def _mcp_default_effort(config: dict[str, Any]) -> str | None:
    """Mirror just the default effort. Never execute a command or arbitrary flags from config."""
    from .asb import known_efforts
    from .errors import ValidationError
    from .install_mcp import MCP_SERVER_NAME

    servers = config.get("mcp_servers")
    entry = servers.get(MCP_SERVER_NAME) if isinstance(servers, dict) else None
    if not isinstance(entry, dict):
        return None
    env = entry.get("env")
    value = env.get("DOT_BRIDGE_DEFAULT_EFFORT") if isinstance(env, dict) else None
    args = entry.get("args")
    if isinstance(args, list):
        for i, arg in enumerate(args):
            if arg == "--default-effort":
                value = args[i + 1] if i + 1 < len(args) else ""
            elif isinstance(arg, str) and arg.startswith("--default-effort="):
                value = arg.partition("=")[2]
    if value is None:
        return None
    if not isinstance(value, str) or value.strip().lower() not in known_efforts():
        raise ValidationError("Invalid MCP default effort. Check the dot_bridge server entry.")
    return value.strip().lower()


def _mcp(
    report: Report,
    home: Path,
    *,
    live: bool,
    model: str,
    effort: str | None,
    timeout: float,
    default_effort: str | None = None,
) -> None:
    client = "mcp"
    work = disposable_dir(home)
    argv = [sys.executable, "-P", "-m", "dot_bridge", "--codex-home", str(home), "mcp", "--tool-set", "workers"]
    if default_effort:
        argv.extend(["--default-effort", default_effort])
    env = {k: v for k, v in bridge_env.items() if not k.upper().startswith("DOT_BRIDGE_")}
    env["CODEX_HOME"] = str(home)
    rpc = StdioRpc(argv, env=env, cwd=str(work), jsonrpc=True)
    try:

        def initialize() -> tuple[bool, str]:
            res = rpc.request(
                "initialize",
                {
                    "protocolVersion": "2025-06-18",
                    "clientInfo": {"name": "dot_bridge-acceptance", "version": "1"},
                    "capabilities": {},
                },
            )
            rpc.notify("notifications/initialized")
            return isinstance(res, dict) and bool(res.get("protocolVersion")), f"protocol {res.get('protocolVersion')}"

        if not report.run(client, "initialize", initialize):
            return
        wanted = MCP_LIVE_TOOLS

        def tools() -> tuple[bool, str]:
            res = rpc.request("tools/list", {})
            names = {t.get("name") for t in (res or {}).get("tools", []) if isinstance(t, dict)}
            missing = [n for n in wanted if n not in names]
            return not missing, f"{len(names)} tools" + (f"; missing {','.join(missing)}" if missing else "")

        if not report.run(client, "tools_list", tools) or not live:
            if not live:
                report.skip(client, "live_agent_cycle", "needs --live")
            return
        nonce = "acc" + secrets.token_hex(4)
        name = "acceptance-" + nonce
        call_timeout = timeout + 30

        def call(tool: str, args: dict[str, Any]) -> Any:
            return rpc.request("tools/call", {"name": tool, "arguments": args}, timeout=call_timeout)

        def cycle() -> tuple[bool, str]:
            spawn_args: dict[str, Any] = {
                "name": name,
                # Keep the delimiters out of the task. Only the worker instructions supply them.
                "prompt": f"Return only the text file probe.txt containing the single line {nonce} "
                "with a final newline. "
                "Use the exact file format specified in your developer instructions.",
                "backend": "dots",
                "ephemeral": True,
                "model": model,
            }
            if effort:
                spawn_args["effort"] = effort
            spawned = call("worker_spawn", spawn_args)
            if isinstance(spawned, dict) and spawned.get("isError"):
                return False, f"worker_spawn refused: {_safe(_tool_text(spawned)[0])}"
            receipt = spawned.get("structuredContent") or {}
            turn = receipt.get("turn")
            deadline = time.monotonic() + timeout
            status = None
            ready = {}
            while time.monotonic() < deadline:
                waited = call("worker_wait", {"names": [name], "timeout": 30})
                payload = (waited or {}).get("structuredContent") or {}
                if waited.get("isError"):
                    return False, "worker_wait refused"
                ready = next((row for row in payload.get("ready", []) if row.get("name") == name), {})
                status = ready.get("status")
                if status not in (None, "queued", "running", "stopping"):
                    break
            from .mcp_probe import worker_evidence

            result = call("worker_result", {"name": name, "turn": turn or 1, "verbose": True})
            first, structured = _tool_text(result)
            payload = result.get("structuredContent") or {}
            expected = effort or default_effort or receipt.get("effort")
            evidence = worker_evidence(payload, model, expected, name=name, turn=turn)
            source = receipt.get("effort_source") or payload.get("effort_source")
            if effort:
                source = source or "requested"
                sources = ("requested",)
            elif default_effort:
                sources = ("server default",)
            else:
                from .agent_spec import FALLBACK_EFFORT

                sources = ("catalog default", f"default {FALLBACK_EFFORT}")
            evidence["effort_source"] = source if source in sources else "unverified"
            if (
                receipt.get("name") != name
                or receipt.get("status") not in ("queued", "running", "completed")
                or receipt.get("model") != model
                or receipt.get("effort") != expected
                or source not in sources
                or payload.get("effort_source", source) != source
                or type(ready.get("turn")) is not int
                or ready.get("turn") != turn
                or ready.get("error_code")
                or receipt.get("error_code")
            ):
                evidence["verified"] = False
            if evidence["verified"]:
                report.mcp_effort = evidence["effort"]
                report.mcp_effort_source = source
            expected_file = f"=== FILE: probe.txt ===\n{nonce}\n=== END FILE ==="
            marker = nonce in first and structured.strip() == expected_file
            ok = status == "completed" and evidence["verified"] and marker and not result.get("isError")
            return ok, f"wait_completed={status == 'completed'} marker={marker} " + " ".join(
                f"{key}={value}" for key, value in evidence.items()
            )

        passed = report.run(client, "live_agent_cycle", cycle)
        report.instruction_canaries["mcp"] = "pass" if passed else "fail"

        def close() -> tuple[bool, str]:
            res = call("worker_close", {"name": name})
            return not (res or {}).get("isError"), "closed"

        report.run(client, "worker_close", close)
    finally:
        rpc.close()
        remove_dir(work)


# --------------------------------------------------------------------------- openai


def _openai(
    report: Report,
    home: Path,
    base: str,
    token: str | None,
    *,
    live: bool,
    model: str,
    effort: str | None,
    timeout: float,
    managed: bool = False,
    canary_only: bool = False,
) -> None:
    import httpx

    from .asb import known_efforts

    report.credential = token
    client = "openai"
    root = base[: -len("/v1")] if base.endswith("/v1") else base
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with httpx.Client(trust_env=False, timeout=timeout) as http:

        def request(path: str, body: dict | None = None) -> httpx.Response:
            if managed:
                return managed_request(home, base, path, timeout=timeout, dot_only=live, body=body)
            if body is not None:
                return http.post(base + path, headers=headers, json=body)
            return http.get(base + path, headers=headers)

        def healthz() -> tuple[bool, str]:
            res = http.get(root + "/healthz", timeout=5)
            return res.status_code == 200, f"HTTP {res.status_code}"

        if not report.run(client, "healthz", healthz):
            return
        if not token:
            report.run(
                client, "token", lambda: (False, "no gateway token (managed-token.txt or DOT_BRIDGE_HTTP_TOKEN)")
            )
            return

        def models() -> tuple[bool, str]:
            res = request("/codex/models")
            rows = res.json().get("models") if res.status_code == 200 else None
            have = isinstance(rows, list) and any(r.get("slug") == model for r in rows if isinstance(r, dict))
            n = len(rows) if isinstance(rows, list) else 0
            return res.status_code == 200 and have, f"HTTP {res.status_code} models={n} configured_model_listed={have}"

        report.run(client, "codex_models", models)

        def usage() -> tuple[bool, str]:
            res = request("/codex/usage")
            if res.status_code != 200:
                return False, f"HTTP {res.status_code} (a gateway without the usage route)"
            body = res.json()
            periods = body.get("usage_periods")
            ok = isinstance(body.get("reached"), bool) and isinstance(periods, list) and len(periods) == 1
            period = periods[0] if ok and isinstance(periods[0], dict) else {}
            price = period.get("current_usage_amount")
            if period.get("period") != "month" or not isinstance(price, dict) or price.get("unit") != "usd":
                return False, "Invalid monthly usage."
            amount = price.get("amount")
            # The gateway sends fixed-point USD as a decimal string.
            if isinstance(amount, str) and re.fullmatch(r"[0-9]+\.[0-9]{2}", amount):
                amount = float(amount)
            if type(amount) not in (int, float) or not math.isfinite(amount) or amount < 0:
                return False, "Invalid usage amount."
            return True, f"reached={body['reached']} used={amount}"

        report.run(client, "codex_usage", usage)
        if not live:
            report.skip(client, "live_responses", "needs --live")
            return
        nonce = "acc" + secrets.token_hex(4)

        def verdict(res: httpx.Response, marker: bool) -> tuple[bool, str]:
            expected = "room" if res.extensions.get("gateway_mode") == "room" else "dot_worker"
            route = res.headers.get("x-dot-bridge-route")
            billing = res.headers.get("x-dot-bridge-billing")
            confirmed = res.headers.get("x-dot-bridge-confirmed-effort")
            fallback = any(key.startswith("x-dot-bridge-fallback") for key in res.headers)
            if route not in ("dot_worker", "room", "project", "subagent"):
                route = None
            if billing not in ("dot", "codex"):
                billing = None
            if confirmed not in known_efforts():
                confirmed = None
            ok = (
                res.status_code == 200
                and marker
                and route == expected
                and billing == "dot"
                and not fallback
                and (not effort or confirmed == effort)
            )
            return ok, (
                f"HTTP {res.status_code} route={route} billing={billing} fallback={fallback} "
                f"confirmed_effort={confirmed} reply_has_marker={marker}"
            )

        def responses() -> tuple[bool, str]:
            body: dict[str, Any] = {
                "model": model,
                "input": "Return the requested test word.",
                "instructions": f"Use no tools. Reply with exactly: {nonce}",
                "stream": False,
            }
            if effort:
                body["reasoning"] = {"effort": effort}
            res = request("/responses", body)
            data = res.json() if res.status_code == 200 else {}
            marker = (
                data.get("status") == "completed"
                and not data.get("error")
                and any(
                    part.get("type") == "output_text" and str(part.get("text", "")).strip() == nonce
                    for item in data.get("output", [])
                    if item.get("type") == "message"
                    and item.get("role") == "assistant"
                    and item.get("status", "completed") == "completed"
                    for part in item.get("content", [])
                )
            )
            return verdict(res, marker)

        passed = report.run(client, "live_responses", responses)
        report.instruction_canaries["gateway"] = "pass" if passed else "fail"
        if canary_only:
            return

        def chat() -> tuple[bool, str]:
            body: dict[str, Any] = {
                "model": model,
                "messages": [{"role": "user", "content": f"Reply with exactly: {nonce}c"}],
            }
            if effort:
                body["reasoning_effort"] = effort
            res = request("/chat/completions", body)
            data = res.json() if res.status_code == 200 else {}
            marker = not data.get("error") and any(
                choice.get("finish_reason") == "stop"
                and message.get("role") == "assistant"
                and str(message.get("content", "")).strip() == nonce + "c"
                for choice in data.get("choices", [])
                if isinstance(message := choice.get("message"), dict)
            )
            return verdict(res, marker)

        report.run(client, "live_chat_completions", chat)


# --------------------------------------------------------------------------- entry point


def _dot_refusal(home, base):
    from . import gateway
    from .errors import BridgeError

    try:
        gateway.require_dot_settings(gateway._saved_settings(home))
    except BridgeError as exc:
        return str(exc)
    return gateway_refusal(home, base, dot_only=True)


def _client_refusal(home):
    from .catalog import read_home_config

    return _dot_refusal(home, gateway_base(read_home_config(home), None))


def run_acceptance(
    home: Path,
    *,
    profile_context: ProfileContext | None = None,
    clients: str | list[str] = ",".join(CLIENTS),
    live: bool = False,
    model: str | None = None,
    effort: str | None = None,
    port: int | None = None,
    codex_bin: str | None = None,
    timeout: float = 240.0,
    canary_only: bool = False,
) -> dict[str, Any]:
    from .agent_spec import DEFAULT_MODEL
    from .catalog import read_home_config
    from .desktop import backend_state, describe
    from .errors import ValidationError

    home = Path(home).expanduser().resolve()
    wanted = [c.strip() for c in (clients.split(",") if isinstance(clients, str) else clients) if c.strip()]
    unknown = [c for c in wanted if c not in CLIENTS]
    if unknown or not wanted:
        raise ValidationError(f"Unknown client(s) {', '.join(unknown) or '(none)'}; expected {', '.join(CLIENTS)}.")
    config = read_home_config(home)
    state = backend_state(home, config)
    chosen_model = model or state.get("model") or DEFAULT_MODEL
    _, chosen_effort, _ = resolve_alias(
        chosen_model, effort or state.get("effort") or "low", read_local_catalog(local_catalog_path(home))
    )
    base = gateway_base(config, port)
    report = Report()
    started = time.monotonic()

    # Exercise the same credential path as a shell with no gateway variable.
    def permitted(client: str) -> bool:
        if client not in wanted:
            return False
        if not live:
            return True
        if state["backend"] != "dots":
            provider = "openai" if state["backend"] == "codex" else "a custom provider"
            reason = f"Codex uses {provider}. Run dot_bridge use dots for this profile before live checks."
            if client == "openai":
                report.skip(client, "dot_route", reason)
                return False
        else:
            reason = _dot_refusal(home, base)
            if not reason:
                return True
        report.run(client, "dot_route", lambda: (False, reason))
        return False

    if permitted("desktop"):
        if profile_context is None:
            from .profiles import resolve_profile

            profile_context = resolve_profile(codex_home=home)
        _desktop(
            report,
            home,
            config,
            live=live,
            model=chosen_model,
            effort=chosen_effort,
            codex_bin=codex_bin,
            timeout=timeout,
            token=None,
            profile_context=profile_context,
        )
    if permitted("codex-cli"):
        _codex_cli(
            report,
            home,
            live=live,
            model=chosen_model,
            effort=chosen_effort,
            codex_bin=codex_bin,
            timeout=timeout,
            token=None,
        )
    server_effort = _mcp_default_effort(config) if "mcp" in wanted else None
    if "mcp" in wanted:
        _mcp(
            report,
            home,
            live=live,
            model=chosen_model,
            effort=effort,
            timeout=timeout,
            default_effort=server_effort,
        )
    if permitted("openai"):
        from .install_mcp import public_url

        if public_url(base) != base or not (
            base.startswith("https://") or re.fullmatch(r"http://(?:127\.0\.0\.1|localhost|\[::1\]):\d+/v1", base)
        ):
            report.run("openai", "endpoint", lambda: (False, "Use a credential-free HTTPS or loopback gateway URL."))
        else:
            token, managed = _gateway_credentials(home, base)
            if live and not managed:
                token = None
            _openai(
                report,
                home,
                base,
                token,
                managed=live or managed,
                canary_only=canary_only,
                live=live,
                model=chosen_model,
                effort=chosen_effort,
                timeout=timeout,
            )
    checks = [c.to_dict() for c in report.checks]
    failed = [c for c in report.checks if c.required and c.ok is False]
    return {
        "ok": not failed and not any(c.check == "dot_route" and c.ok is None for c in report.checks),
        "live": live,
        "backend": describe(state),
        "model": chosen_model,
        "effort": (report.mcp_effort or effort or server_effort) if wanted == ["mcp"] else chosen_effort,
        "instruction_canaries": report.instruction_canaries,
        "mcp_effort": report.mcp_effort,
        "mcp_effort_source": report.mcp_effort_source,
        "clients": wanted,
        "summary": {
            "pass": sum(1 for c in checks if c["status"] == "pass"),
            "fail": sum(1 for c in checks if c["status"] == "fail"),
            "warn": sum(1 for c in checks if c["status"] == "warn"),
            "skip": sum(1 for c in checks if c["status"] == "skip"),
            "ms": int((time.monotonic() - started) * 1000),
        },
        "checks": checks,
    }


# --------------------------------------------------------------------------- offline wire doctor


def _wire_binary(client):
    from .hosts import claude_candidate

    if client == "claude-code":
        return claude_candidate()
    found = shutil.which("codex")
    if found and (os.name != "nt" or Path(found).suffix.lower() == ".exe"):
        return Path(found), "path"
    binary = cli_codex()
    return (Path(binary), "bundle") if binary else None


def _replay(origin, credential, case, codex, timeout):
    """Fixed requests for client features that cannot safely execute in a doctor."""
    import httpx

    from .echo import FIXTURE_PNG, FIXTURE_TOOL

    headers = {"Authorization": "Bearer " + credential, "anthropic-version": "2023-06-01"}
    with httpx.Client(base_url=origin, headers=headers, trust_env=False, timeout=timeout) as http:
        if case == "usage":
            reply = http.get("/v1/codex/usage")
            return reply.status_code == 200 and reply.json()["usage_periods"][0]["period"] == "month"
        path = "/v1/responses" if codex else "/v1/messages"
        body = {"model": "echo", "max_tokens": 512, "messages": [{"role": "user", "content": "Offline fixture."}]}
        if case == "count_tokens":
            reply = http.post(path + "/count_tokens", json=body)
            return reply.status_code == 200 and reply.json()["input_tokens"] > 0
        if case == "image":
            body["messages"][0]["content"] = [
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": FIXTURE_PNG}}
            ]
            reply = http.post(path, json=body)
            return reply.status_code == 200 and reply.json()["stop_reason"] == "end_turn"
        if case == "thinking":
            # Current Claude Code uses both headers with apiKeyHelper and
            # includes text system reminders inside the message history.
            http.headers["x-api-key"] = credential
            body["messages"].append({"role": "system", "content": [{"type": "text", "text": "Fixture reminder."}]})
            body["thinking"] = {"type": "adaptive", "display": "updates"}
            body["stream"] = True
            reply = http.post(path, json=body)
            return reply.status_code == 200 and "event: message_stop" in reply.text
        schema = {"type": "object", "properties": {}}
        if codex:
            body = {
                "model": "echo",
                "input": [{"role": "user", "content": "Offline fixture."}],
                "tools": [{"type": "function", "name": FIXTURE_TOOL, "parameters": schema}],
            }
        else:
            body["tools"] = [{"name": FIXTURE_TOOL, "input_schema": schema}]
        reply = http.post(path, json=body)
        if reply.status_code != 200:
            return False
        if codex:
            call = reply.json()["output"][0]
            body["input"].extend(
                [call, {"type": "function_call_output", "call_id": call["call_id"], "output": "fixture"}]
            )
        else:
            call = reply.json()["content"][0]
            body["messages"].extend(
                [
                    {"role": "assistant", "content": [call]},
                    {
                        "role": "user",
                        "content": [{"type": "tool_result", "tool_use_id": call["id"], "content": "fixture"}],
                    },
                ]
            )
        reply = http.post(path, json=body)
        return reply.status_code == 200 and (
            reply.json()["status"] == "completed" if codex else reply.json()["stop_reason"] == "end_turn"
        )


def _wire_client(client, case, timeout, binary, evidence):
    """A separate private listener and disposable home per case."""
    import base64

    from .echo import FIXTURE_PNG, create_echo_server
    from .http_server import HttpGatewayConfig, parse_token_specs

    codex = client == "codex-cli"
    fixtures = {
        "summary": "summary",
        "stream-json": "summary",
        "thinking": "summary",
        "tool": "tool",
        "media": "media",
        "image": "media",
    }
    fixture = fixtures.get(case, "text")
    replay = case in {"tool", "image", "thinking", "count_tokens", "usage"}
    evidence["kind"] = "replay" if replay else "client"
    binary = str(binary)
    credential = secrets.token_hex(32)
    config = HttpGatewayConfig(force_plane="echo", port=0, principals=parse_token_specs([credential]))
    with (
        tempfile.TemporaryDirectory(prefix="db-wire-") as scratch,
        create_echo_server(config, fixture=fixture) as server,
    ):
        home = Path(scratch)
        # Codex refuses to install its helper executables inside the child's TEMP.
        temp = home / "tmp"
        temp.mkdir()
        origin = f"http://127.0.0.1:{server.server_port}"
        # No inherited provider settings, credentials, MCP configuration or preload hooks.
        # A client using a proxy for any other origin hits the same non-forwarding listener.
        allowed = {"SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "COMSPEC", "LANG"}
        child = {k: v for k, v in bridge_env.items() if k.upper() in allowed}
        child.update(
            HOME=scratch,
            USERPROFILE=scratch,
            APPDATA=scratch,
            LOCALAPPDATA=scratch,
            TEMP=str(temp),
            TMP=str(temp),
            TMPDIR=str(temp),
            HTTP_PROXY=origin,
            HTTPS_PROXY=origin,
            ALL_PROXY=origin,
            NO_PROXY="127.0.0.1",
            CI="1",
            DO_NOT_TRACK="1",
        )
        if codex:
            image = home / "fixture.png"
            image.write_bytes(base64.b64decode(FIXTURE_PNG))
            child.update(CODEX_HOME=scratch, DOT_BRIDGE_HTTP_TOKEN=credential)
            provider = (
                'model_providers.dot_bridge={name="Offline echo",wire_api="responses",'
                f'base_url="{origin}/v1",env_key="DOT_BRIDGE_HTTP_TOKEN",'
                "supports_websockets=false,request_max_retries=2,stream_max_retries=2}"
            )
            argv = [
                binary,
                "exec",
                "--ephemeral",
                "--skip-git-repo-check",
                "--sandbox",
                "read-only",
                "-c",
                provider,
                "-c",
                'model_provider="dot_bridge"',
                "-c",
                "analytics.enabled=false",
                "-c",
                "check_for_update_on_startup=false",
                "-c",
                "features.code_mode=false",
                "-m",
                "gpt-5.4",
                "-i",
                str(image),
                "--",
                "Offline wire fixture.",
            ]
        else:
            child.update(
                CLAUDE_CONFIG_DIR=scratch,
                ANTHROPIC_BASE_URL=origin,
                ANTHROPIC_API_KEY=credential,
                CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
                DISABLE_AUTOUPDATER="1",
                DISABLE_TELEMETRY="1",
            )
            argv = [
                binary,
                "--bare",
                "-p",
                "--model",
                "claude-sonnet-4-6",
                "--no-session-persistence",
                "--strict-mcp-config",
                "--tools",
                "",
                "--max-turns",
                "1",
                "Offline wire fixture.",
            ]
        if case == "stream-json":
            argv[-1:-1] = ["--output-format", "stream-json", "--verbose"]
        if codex and case != "media":
            del argv[argv.index("-i") : argv.index("--")]
        if case == "resume":
            argv.remove("--ephemeral")
        server.long_output = case == "long"
        thread = threading.Thread(target=server.serve_forever, args=(0.05,))
        thread.start()
        try:

            def run(command, *, probe=False):
                # Keep only a bounded tail in memory, even if the client is noisy.
                with tempfile.TemporaryFile(dir=home) as output:
                    result = subprocess.run(
                        command,
                        cwd=home,
                        env=child,
                        timeout=min(timeout, 8) if probe else timeout,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE if probe else output if case == "long" else subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
                    if case == "long" and not probe:
                        output.seek(max(0, output.tell() - 8192))
                        result.stdout = output.read(8192)
                    return result

            if not evidence.get("version") and Path(binary).is_file():
                if problem := windows_image_problem(binary):
                    return False, f"The installed client failed the header check: {problem}."
                version = run([binary, "--version"], probe=True)
                match = re.search(rb"\b\d{1,4}\.\d{1,4}\.\d{1,6}\b", version.stdout or b"")
                if version.returncode or not match:
                    return False, "Version probe failed. Check the installed client's --version command."
                evidence["version"] = match[0].decode()
            if replay:
                delivered = _replay(origin, credential, case, codex, timeout)
                if case == "image":
                    delivered = delivered and "media" in server.features
                detail = f"offline replay delivered={delivered}"
            else:
                result = run(argv)
                delivered = server.delivered.wait(min(0.5, timeout) if not result.returncode else 0)
                if case == "resume" and delivered and not result.returncode and not server.first_refusal:
                    server.delivered.clear()
                    argv[2:2] = ["resume", "--last"]
                    argv.remove("--sandbox")
                    argv.remove("read-only")
                    argv[4:4] = ["-c", 'sandbox_mode="read-only"']
                    result = run(argv)
                    delivered = server.delivered.wait(min(0.5, timeout) if not result.returncode else 0)
                if case == "long":
                    delivered = delivered and b"ECHO_LONG_END" in result.stdout
                detail = f"exit={result.returncode} delivered={delivered}"
                delivered = delivered and not result.returncode
            if server.first_refusal:
                return (
                    False,
                    f"First refusal: {server.first_refusal} Retry dot_bridge doctor --wire-test after updating.",
                )
            return (
                delivered,
                detail
                if delivered
                else detail + ". Check the client installation and retry dot_bridge doctor --wire-test.",
            )
        finally:
            server.shutdown()
            thread.join()
            evidence["features"] = sorted(server.features)


def run_wire_test(*, timeout: float = 60.0) -> dict[str, Any]:
    """Doctor's standalone offline path. Never run profile discovery or live acceptance."""
    checks = []
    suites = {
        "codex-cli": ["media", "plain", "resume", "long", "tool", "usage"],
        "claude-code": ["summary", "stream-json", "thinking", "tool", "image", "count_tokens"],
    }
    for client, cases in suites.items():
        try:
            candidate = _wire_binary(client)
        except Exception as exc:
            checks.append(Check(client, "discovery", False, detail=_safe(str(exc))).to_dict())
            continue
        if not candidate:
            checks.append(
                Check(client, "discovery", None, detail="Client not installed. Install it to test this wire.").to_dict()
            )
            continue
        binary, source = candidate
        info = {"source": source, "path": _safe(str(binary))}
        if os.name == "nt" and binary.suffix.lower() != ".exe":
            checks.append(
                Check(
                    client,
                    "discovery",
                    False,
                    detail="Install the native executable and retry dot_bridge doctor --wire-test.",
                ).to_dict()
                | info
            )
            continue
        for case in cases:
            info = {k: v for k, v in info.items() if k in ("version", "source", "path")}
            report = Report()
            report.run(client, case, lambda c=client, f=case, b=binary, e=info: _wire_client(c, f, timeout, b, e))
            checks.append(report.checks[-1].to_dict() | info)
            if not info.get("version"):
                break
    failed = any(c["status"] == "fail" for c in checks)
    tested = sum(c["status"] != "skip" for c in checks)
    absent = {c["client"] for c in checks if c["check"] == "discovery" and c["status"] == "skip"}
    expected = sum(len(cases) for client, cases in suites.items() if client not in absent)
    missing = tested != expected or any(not c.get("version") for c in checks if c["client"] not in absent)
    return {
        "ok": not failed and not missing,
        "status": "failed" if failed else "partial" if missing else "passed" if tested else "skipped",
        "tested": tested,
        "route": "echo",
        "billing": "none",
        "live": False,
        "checks": checks,
    }
