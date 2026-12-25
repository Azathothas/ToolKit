# SPDX-License-Identifier: 0BSD
"""Submit a one-shot job through a pinned stdio server and return after admission."""

import json
import os
import queue
import subprocess
import sys
import threading

from .asb import DEFAULT_APPROVAL_POLICY, DEFAULT_SANDBOX_MODE
from .credits import require_codex_credits
from .errors import BridgeError, ValidationError
from .registry import process as bridge_env
from .sessions import parse_context_window_arg


def submit(args, home):
    # A detached one-shot job is a subagent (Codex credits): only behind the explicit opt-in.
    if args.mode != "subagent":
        raise ValidationError(
            "--no-wait submits a one-shot subagent job, which spends Codex credits: pass --mode subagent "
            "--allow-codex-credits, or drop --no-wait to delegate to the Dot room (Dot credits)."
        )
    require_codex_credits(args.allow_codex_credits, "delegate --no-wait (mode subagent)")
    if (
        args.mode != "subagent"
        or args.dot
        or args.allow_cross_profile
        or args.allow_direct_refresh
        or args.allow_danger_sandbox
        or args.base_url
        or args.asb_url
        or args.sandbox_mode != DEFAULT_SANDBOX_MODE
        or args.approval_policy != DEFAULT_APPROVAL_POLICY
    ):
        raise ValidationError("--no-wait requires the pinned subagent route and default policies.")
    arguments = {
        "task": args.task,
        "model": args.model,
        "effort": args.effort,
        "name": args.name,
        "service_tier": args.service_tier,
        "context_window": parse_context_window_arg(args.context_window),
        "timeout": args.timeout,
        "queue_timeout": args.queue_timeout,
        "ephemeral": args.ephemeral,
        "wait": False,
        "mode": "subagent",
    }
    requests = [
        {
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {"name": "dot-bridge-cli", "version": "1"},
                "protocolVersion": "2025-06-18",
                "capabilities": {},
            },
        },
        {"method": "notifications/initialized"},
        {
            "id": 2,
            "method": "tools/call",
            "params": {"name": "dot_delegate", "arguments": {k: v for k, v in arguments.items() if v is not None}},
        },
    ]
    env = {**bridge_env.copy(), "CODEX_HOME": str(home)}
    if args.cg_config:
        env["CG_PROFILES_CONFIG"] = args.cg_config
    proc = subprocess.Popen(
        [sys.executable, "-P", "-m", "dot_bridge", "--codex-home", str(home), "mcp", "--allow-codex-credits"],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        encoding="utf-8",
        start_new_session=os.name != "nt",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    replies = queue.Queue()

    def read():
        try:
            for line in proc.stdout:
                message = json.loads(line)
                replies.put(message)
                if message.get("id") == 2:
                    break
        finally:
            replies.put(None)

    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    try:
        for request in requests:
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", **request}) + "\n")
        proc.stdin.flush()
        while True:
            response = replies.get(timeout=45 + (args.queue_timeout or 0))
            if response is None:
                raise BridgeError("Worker disconnected. Check delegate list before retrying.")
            if response.get("id") == 2:
                result = response.get("result", {})
                data = result.get("structuredContent", {})
                if result.get("isError") or not data.get("id"):
                    raise BridgeError(
                        data.get("error", "Submission failed."), code=data.get("code", "submission_error")
                    )
                return data
    except queue.Empty as exc:
        raise BridgeError("Admission timed out. Check delegate list before retrying.", code="wait_deadline") from exc
    finally:
        # EOF makes the stdio owner drain accepted work into its local result store.
        proc.stdin.close()
        threading.Thread(target=proc.wait, daemon=True).start()
