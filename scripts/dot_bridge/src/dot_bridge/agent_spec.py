# SPDX-License-Identifier: 0BSD
"""One source of truth for the `agent_*` MCP tools.

Every fact a caller relies on lives here once: defaults, backends, limits, measured overhead, input-file
caps and the error codes with their messages. Generated from it:

* the tool descriptions (agents.specs),
* the MCP server instructions (`server_instructions`, mcp_stdio),
* the `agent_capabilities` limits block,
* the generated blocks of `skills/dot-bridge/SKILL.md` (`render_skill`; `python -m dot_bridge.agent_spec
  --write-skill` rewrites them, and tests/test_fix_f.py fails on drift).

Keep dependencies limited to package resource resolution.
"""

from __future__ import annotations

import locale
import platform
import re
import sys
from pathlib import Path

from .capabilities import INDEX
from .distribution import resource

# --- defaults ---

DEFAULT_BACKEND = "dots"
BACKENDS = ("dots", "codex")
DEFAULT_MODEL = "gpt-6.3-astra"
# Used when the model's catalog row has no default_reasoning_level (or no catalog can be read).
FALLBACK_EFFORT = "medium"
CODEX_OPT_IN = "--allow-codex-credits"
CODEX_OPT_IN_HOW = (
    "start the MCP server with --allow-codex-credits (for example `dot_bridge mcp --tool-set agents "
    "--allow-codex-credits`), then restart the host. The install-mcp command does not accept this flag"
)

# --- limits ---

MAX_ASSIGNMENTS = 4
# Workers one session may run at once. Each assignment of a batch spawn is one worker; completed workers
# that are still open do not count.
MAX_RUNNING_WORKERS = 8
DEFAULT_WAIT_S = 30
WAIT_CAP_LIMIT_S = 120
DEFAULT_PAGE_CHARS = 6000
SPAWN_TIMEOUT_DEFAULT_S = 240
QUEUE_TIMEOUT_DEFAULT_S = 300
# A managed tool loop runs much longer than a text answer (QA round 3: slow turns died at 240 s).
MANAGED_TIMEOUT_DEFAULT_S = 900
SPAWN_TIMEOUT_MAX_S = 1800
TIMEOUT_DESCRIPTION = "Approximate seconds from model admission."
TURN_CLOCK = (
    "The Dot turn timeout starts at admission (turn creation). "
    "It sets an approximate limit on model time. Cancellation and cleanup can take longer."
)
STARTUP_RULE = "Acquisition and fork use a separate startup budget. First-turn input staging uses turn time."
KEY_RULE = (
    "You cannot reuse a closed worker's key for seven days. This applies to request_key under the same spawn name."
)
READINESS_RULE = (
    "inputs_ready covers file staging only. It can be true before startup when you send no files. "
    "Before execution, check agent_list. Wait for exec_ready=true and inputs_ready=true."
)
LAST_SUCCESSFUL_RULE = (
    "last_successful=true selects each member's latest completed turn. "
    "Completion alone does not validate files. Check artifact_validation for valid, invalid or no_files."
)
CANCELLED_BY_REQUEST = "cancelled_by_request"
DRAFT_RECOVERY = "For a partial draft, call agent_result with save_to and allow_partial=true."
ADMISSION_CHECK = (
    "For submission=unknown, check agent_list. Do not resend unconfirmed work. "
    "For a started turn, call agent_wait. After rejection, check request_key_reusable before retrying."
)


def turn_timeout_text(seconds: float | None = None) -> str:
    limit = f"{seconds:g} s " if seconds is not None else ""
    return f"The turn exceeded its {limit}timeout. {TURN_CLOCK} {DRAFT_RECOVERY}"


# The server's own floor; a Dot worker needs more (DOTS_CONTEXT_WINDOW_MIN).
CONTEXT_WINDOW_MIN = 32000
# A forked Dot worker's preamble alone is about 33.8k tokens (36.5k managed) and the server reports 95% of
# the configured window, so 32000 leaves no room at all (QA round 3: 33.7k on a 30.4k window). This keeps
# about 16k of headroom above the managed preamble.
DOTS_CONTEXT_WINDOW_MIN = 56000
CONTEXT_WINDOW_FALLBACK = 872000

# --- input files (agent_spawn / agent_send files=[...]) ---

MAX_INPUT_FILES = 32
# Managed container: each file is written into /workspace through EnvironmentService WriteFile.
MAX_INPUT_FILE_BYTES = 8 * 1024 * 1024
MAX_INPUT_TOTAL_BYTES = 32 * 1024 * 1024
# Workers without a container (forks, backend=codex) get text files inlined in the prompt.
MAX_INLINE_TOTAL_BYTES = 256 * 1024
# Combined UTF-8 content of FILE blocks returned to an HTTP client.
MAX_RESULT_FILE_BYTES = 1024 * 1024

# --- overhead estimate (input tokens per worker turn; see README "Overhead") ---

# An estimate, not a constant. Measured once, 2026-12-14, on fresh forks of one account (gpt-6.3-astra, effort
# low; .tmp/t57/fixF/overhead_probe.log): a one-line prompt cost 33821 input tokens on turn 1 and 33838 on turn
# 2. The bridge's own part is the developer instructions (~700 characters, ~180 tokens) and the prompt. The rest
# is the forked Dot worker thread itself (persona, built-in tools, the inherited turn), so it differs by account
# and model: GitHub issue 57 reported 9641 to 15206 on another account. ReadTurnInputUsage, which would itemise
# it, is unavailable. Docs and agent_capabilities show it with this source, never as a fixed cost.
OVERHEAD = {
    "estimate": True,
    "fork_input_tokens": 33821,
    "measured": "one account, gpt-6.3-astra, effort low",
    "varies_with": "account and model (the Dot's own worker thread is most of it)",
    "fork_ours_tokens": 180,
    "managed_input_tokens": "35000 to 60000",
    "check": "usage and context in a verbose agent_result",
}

# Efforts the catalog offers that a forked Dot worker cannot run. Measured 2026-12-15 (GitHub issue 53, two
# probe turns on gpt-6.3-astra): the server answers `ultra` with configurationUpdate effort xhigh (the
# catalog's multi_agent_reasoning_effort; ultra is the client's automatic delegation mode) and `persistent`
# with effort `disabled`. agent_spawn refuses them with unsupported_effort, and agent_capabilities lists them
# under worker_unsupported_efforts instead of a model's efforts. Other routes report the difference in
# settings_mismatch.
WORKER_UNSUPPORTED_EFFORTS = {
    level: f"the bridge refuses {level}. Choose a supported effort from agent_capabilities"
    for level in ("ultra", "persistent")
}

# --- managed containers ---

# Per-slot backoff after a capacity refusal, in seconds (container_lock).
MANAGED_COOL_DOWN_S = "5 to 600"
MANAGED_FIRST_TURN_S = "50 to 201"
OFFLINE_CONFIG_NAME = "dot-bridge cloud worker (offline)"
# Server-side (the cloud harness's default tool-output limit; the bridge does not set it), measured in QA round 3.
TOOL_OUTPUT_NOTE = (
    "each tool output the worker sees is cut to about 4 KB, and many parallel calls come back as one summary"
)

# --- error codes: one message each, shown in results and in the skill ---

# Every error_code an agent_* tool returns. Results show these messages instead of server text (which can
# name internal paths). A code not listed gets UNLISTED_MESSAGE, which still names the code.
ERROR_CODES: dict[str, str] = {
    # credits and backends
    "codex_credits_disabled": "backend=codex spends Codex credits, which this server does not allow. Use "
    "backend=dots (Dot credits). To allow Codex credits: " + CODEX_OPT_IN_HOW + ".",
    "out_of_credits": "Codex credits are exhausted until reset_at. Use backend=dots (Dot credits).",
    "usage_limit_exceeded": "The Codex quota refused the turn. Use backend=dots or wait for the reset.",
    "orbit_daily_limit": "Dot reached its daily limit. Check agent_capabilities before retrying.",
    "dot_worker_limit": "Dot refused this turn at a worker limit. "
    "The Dot reset time is unknown. Check quota.limits and honor retry_after when present. "
    "Retry later on Dot credits. "
    "agent_capabilities reset windows apply only to Codex credits.",
    "inputs_not_ready": "File staging has not finished. " + READINESS_RULE,
    # arguments and names
    "validation_error": "An argument or combination is invalid. Check the named fields and retry.",
    "edge_blocked": "Upstream edge challenge. Check egress, VPN and client version before retrying.",
    "forbidden": "Access denied. Check permissions and workspace sharing.",
    "account_restricted": "Check plan, subscription and regional eligibility.",
    "unsupported_effort": "The model or worker cannot use that effort. Dot workers refuse ultra and persistent. "
    "Check agent_capabilities for supported efforts.",
    "unsupported_service_tier": "Dot routes cannot confirm Fast. Omit service_tier or use default.",
    "name_in_use": "That name is taken. Pick another name for agent_spawn. "
    "For recovery, call agent_adopt on the parent after its owner exits.",
    "partial_failure": "Some assignments failed. Inspect failed_members. "
    "For partial exports, call agent_result with allow_partial=true.",
    "batch_failed": "Every assignment failed. Causes differ. Inspect failed_members. Follow next_call.",
    "batch_aborted": "A sibling could not start. Check member_actions with agent_result on the batch.",
    "newer_turn_pending": "Older servers refused exports while work was pending. Wait or pin a completed turn.",
    "generation_mismatch": "The worker generation changed. Check agent_list.",
    "completion_mismatch": "The completion does not match this worker and turn. Check agent_wait.",
    "worker_closing": "The worker is closing. Collect outstanding results with agent_wait. Repeat agent_close.",
    "unknown_id": "No worker or resource matches that name or ID. Check agent_list or the resource list.",
    "not_submitted": "Recovery found no submission or a verified rejection. Follow next_call. "
    "Reuse the original key only if request_key_reusable is true.",
    "not_owner": "Another session owns this worker. After the owner exits, call agent_adopt.",
    "closed_generation": f"This worker closed. {KEY_RULE} Check key_expires_at. "
    "Call agent_spawn with a fresh request_key.",
    "closed": "This MCP session is shutting down.",
    "busy": "The session has no free worker slots or a follow-up already occupies the queue. "
    "Call agent_wait before retrying.",
    "destructive_tool_disabled": "This server blocks mutations. Ask the operator to enable the required tools.",
    "input_file_refused": "Check the root, paths, media format and input limits.",
    "unsupported_media": "Use managed storage or a client tool for unsupported media.",
    "invalid_media": "The media is invalid. Check the indicated field, base64 encoding and MIME type.",
    "media_too_large": "The media exceeds a limit. Reduce file size, pixels or duration.",
    "file_output_disabled": "save_to and export_artifacts require serve --mcp-result-root DIR. "
    "Use extract_files for client-side files.",
    "result_file_refused": "The bridge refused a file operation. Check paths, FILE markers and limits. "
    "Retry agent_result with corrected arguments.",
    "file_type_mismatch": "The bytes do not match the file extension. "
    "Call agent_send to request the correct file in a base64 FILE block.",
    # cloud containers
    "cloud_env_busy": "The account's cloud container is in use, reserved or cooling down. "
    "Check agent_list and dot_bridge doctor. "
    "Close an idle worker with agent_close or follow the recovery advice. Wait retry_after_s seconds before retrying.",
    "cloud_env_expired": "The worker's cloud container lease expired; it cannot be revived. Close this worker "
    "and spawn again.",
    "cloud_env_connecting": "The cloud environment is connecting. Retry in 5 seconds.",
    "cloud_env_config_error": "Run `dot_bridge cloudenv verify`. For stale content run `dot_bridge cloudenv update`.",
    "environment_unverified": "The bridge could not verify the cloud environment's identity or receipt, so it did "
    "not use it. Run `dot_bridge cloudenv verify`. Check pending items after `dot_bridge env gc`.",
    "environment_unsupported": "That environment is not available to workers. Use environment=managed or none.",
    "network_isolation_unsupported": "The offline config could not be verified. The worker did not start.",
    "input_upload_failed": "The input files could not be written into the container. Close and spawn again.",
    # worker lifecycle
    "worker_unavailable": "No Dot worker could be forked. Tell the user; do not switch backend silently.",
    "worker_lost": "The worker cannot continue its history. Follow next_call. Check agent_list before repeating work.",
    "worker_released": "The worker was released while the turn started. Spawn again.",
    "worker_failed": "The worker gave no reason for the failure. Check agent_list before retrying.",
    "thread_not_found": "The worker's remote thread is gone. Close this worker and spawn again.",
    "cleanup_pending": "Cleanup or a close receipt remains unconfirmed. Follow retry_advice. Retry "
    "agent_close or use env gc for standalone leases.",
    "invalid_registry": "A local record or backup is invalid. Preserve the files and restore a "
    "verified copy before retrying.",
    "registry_unavailable": "The local worker registry could not be written. Retry shortly.",
    "registry_busy": "Another process holds the worker registry. Retry shortly.",
    "execution_deadline": "The worker reached its deadline. Call agent_result to check for a draft.",
    "request_key_conflict": f"This key identifies another request. {KEY_RULE} "
    "Use a new request_key for new work with agent_spawn or agent_send.",
    "stream_lost": "The bridge could not verify the final answer. " + DRAFT_RECOVERY,
    "queue_timeout": "The queue wait expired before admission. Check agent_list before retrying.",
    "turn_timeout": "Startup or execution timed out. Check submission and next_call before retrying. "
    + TURN_CLOCK
    + " "
    + DRAFT_RECOVERY,
    "context_window_too_small": f"That context_window leaves no room above the worker's preamble. Use at least "
    f"{DOTS_CONTEXT_WINDOW_MIN}.",
    "cancelled": "The turn stopped before completion. Call agent_list to check for pending work.",
    # service
    "auth_error": "Authentication failed. Run `dot_bridge doctor` and sign in again.",
    "reauth_required": "The sign-in expired. Run `dot_bridge doctor` and sign in again.",
    "update_config_unavailable": "The server refused the worker configuration (UpdateConfig). Retry; report "
    "it if it repeats.",
    "rpc_unavailable": "The server no longer offers a method the worker needs. The bridge may need an update.",
    "admission_refused": "The server refused to start the turn. Check agent_list before retrying.",
    "invalid_response": "The reply was malformed or the inventory exceeded the page limit. "
    "Repeat the read. Run `dot_bridge doctor` if the limit persists.",
    "backend_error": "The Dot backend returned an error. " + ADMISSION_CHECK,
    "asb_rpc_error": "The worker service returned an error. " + ADMISSION_CHECK,
    "timeout_error": "The server did not answer in time. " + ADMISSION_CHECK,
    "upstream_unavailable": "The service was unavailable. If remote_turn_created is true, check agent_result first. "
    "Follow next_call. If retry_after_ms applies, wait that long before retrying. "
    "For an unknown provider submission, wait reconcile_after seconds and check dot_bridge replay status.",
    "tool_not_advertised": "The worker called a tool it was not given; the call was refused.",
    # Dot room fallback (route dot_coordinator)
    "room_busy": "Another Dot room turn is running. Retry shortly.",
    "dots_declined": "The Dot room refused the fallback request. Retry once, then report.",
    "dots_incomplete": "The Dot room returned a partial report. Retry once, then report.",
    "dots_unconfirmed": "The Dot room did not confirm the request. Check agent_list before retrying.",
    "dots_room_changed": "The Dot room changed while a report was being recovered. Spawn again.",
    # tailnet (tailnet=true)
    "tailnet_unavailable": "The tailnet join is not configured on this server. Leave tailnet out.",
    "tailnet_join_failed": "The container could not join the tailnet; the turn itself is unaffected.",
    "tailnet_leave_unverified": "The tailnet node may still be listed; the operator should check it.",
}
UNLISTED_MESSAGE = "Worker execution failed ({code}). Check agent_list and retry once; report the code if it repeats."
# Codes whose own message is written by the bridge (never server text), so it is shown as is.
OWN_MESSAGE_CODES = frozenset(
    {
        "busy",
        "execution_deadline",
        "validation_error",
        "unsupported_effort",
        "unsupported_service_tier",
        "name_in_use",
        "unknown_id",
        "closed_generation",
        "file_type_mismatch",
        "not_owner",
        "input_file_refused",
        "result_file_refused",
        "network_isolation_unsupported",
        "input_upload_failed",
        "turn_timeout",
        "context_window_too_small",
        "cloud_env_config_error",
    }
)
OWN_MESSAGE_PREFIXES = ("dots_", "worker_", "tailnet_")
# Alias spellings some layers use for the same condition.
ERROR_ALIASES = {
    "cloud_env_offline": "cloud_env_connecting",
    "timeout": "timeout_error",
    "request_timeout": "timeout_error",
}


def error_text(code: str) -> str:
    code = ERROR_ALIASES.get(code, code)
    return ERROR_CODES.get(code) or UNLISTED_MESSAGE.format(code=code)


# --- tool descriptions ---


SOLO_INPUTS = ("name", "prompt")
BATCH_INPUT = "assignments"
SPAWN_RULE = (
    f"Supply `{SOLO_INPUTS[0]}` and `{SOLO_INPUTS[1]}` for one worker or `{BATCH_INPUT}` for a batch. "
    "Each assignment needs its own name and prompt. A batch can include a shared prompt. "
    "Omitted batch names use the first assignment name. Keep its first 58 characters and append `-batch`."
)


def spawn_description() -> str:
    return (
        f"Start workers. Dot credits by default. Use {' and '.join(SOLO_INPUTS)} or {BATCH_INPUT}. "
        f"{MAX_ASSIGNMENTS} assignments per spawn, {MAX_RUNNING_WORKERS} running workers total. "
        "Batch name defaults to <first assignment>-batch. Lost reply? Reuse request_key."
    )


def client_platform() -> str:
    """Describe the bridge client's default Python subprocess environment, even for a Linux guest."""
    system = platform.system()
    sep, shell = ("\\", "cmd.exe") if system == "Windows" else ("/", "/bin/sh")
    return (
        f"Client OS {system}, path separator '{sep}', default encoding {locale.getpreferredencoding(False)}, "
        f"subprocess shell {shell}. Set encoding explicitly for files and subprocesses."
    )


TURN_RULE = "Turn numbers count across the batch."
SEND_DESCRIPTION = "Send follow-ups. Keep the batch turn. Check request_key_reusable."
LIST_DESCRIPTION = "List workers."


WAIT_PREVIEW_CHARS = 160
WAIT_TEXT_DESCRIPTION = f"false shows {WAIT_PREVIEW_CHARS} chars max and total_bytes (UTF-8)."


def wait_description() -> str:
    return "Collect per session. Poll pending. See total_bytes (UTF-8)."


NO_FINAL_NEWLINE = "(no final newline)"
NO_FINAL_NEWLINE_NOTE = f"To end a file without a final newline, close it with === END FILE {NO_FINAL_NEWLINE} ===."
# tools/list must stay under 8 KiB, so the tool descriptions carry the short form of the note.
FILE_EXAMPLE = (
    "\n=== FILE: hello.py ===\nprint(1)\n=== END FILE ===\n"
    "```text path=a.txt\nhi\n```\n"
    "=== FILE: b.bin (base64) ===\nAA==\n=== END FILE ===\n"
    "```base64 file=c.bin\nAA==\n```\n"
    f"No final newline: === END FILE {NO_FINAL_NEWLINE} ==="
)
QUESTION_RULE = (
    " Return ordinary text. The caller decides whether to follow up. "
    "For files, use separate lines as shown. Use base64 for binary data or literal FILE markers."
    + FILE_EXAMPLE
    + "\n"
    + client_platform()
)
RESULT_DESCRIPTION = "Read a batch turn. extract_files includes hashes." + FILE_EXAMPLE
REMOTE_RESULT_DESCRIPTION = "Read a batch turn. For file_output_disabled, use extract_files for content." + FILE_EXAMPLE
ADOPT_DESCRIPTION = "Take ownership after owner exit."
CLOSE_DESCRIPTION = "Close after collection. Queued sends stop."
CAPABILITIES_DESCRIPTION = "Check credits, models, limits and roots."


# --- server instructions ---


def server_instructions(
    *, allow_codex_credits: bool, max_wait: int, page_chars: int, remote_files: bool = False, tool_set: str = "agents"
) -> str:
    codex = "backend=codex requires --allow-codex-credits. "
    if allow_codex_credits:
        codex = "Use backend=codex only when the user requests Codex credits. "
        if tool_set == "full":
            codex = "This server was started with --allow-codex-credits. " + codex
    files = (
        "Without --mcp-result-root, send inline files. Extract and write locally. "
        if remote_files
        else "Check roots before writing. "
    )
    guide = (
        "Dot credits are the default. "
        + codex
        + "Check agent_capabilities. "
        + files
        + f"Use agent_spawn for up to {MAX_ASSIGNMENTS} assignments. "
        f"Track up to {MAX_RUNNING_WORKERS} running workers with agent_list. "
        f"Poll agent_wait for up to {max_wait} s. Answer needs_input with agent_send. "
        f"Each agent_result page holds {page_chars} characters. "
        "Verify route, fallback and settings. Use agent_adopt after owner exit. Export before agent_close."
    )
    return INDEX + "\n" + guide if tool_set == "full" else guide


# --- capabilities ---


def limits(*, max_wait: int, page_chars: int, max_window: int = CONTEXT_WINDOW_FALLBACK) -> dict:
    from .media import MAX_FILE_BYTES, MAX_TOTAL_BYTES

    return {
        "running_workers": MAX_RUNNING_WORKERS,
        "assignments_per_spawn": MAX_ASSIGNMENTS,
        "wait_cap_s": max_wait,
        "page_chars": page_chars,
        "timeout_s": {
            "default": SPAWN_TIMEOUT_DEFAULT_S,
            "default_managed": MANAGED_TIMEOUT_DEFAULT_S,
            "max": SPAWN_TIMEOUT_MAX_S,
        },
        "context_window": {
            "min": DOTS_CONTEXT_WINDOW_MIN,
            "max": max_window,
            "effective_at_max": max_window * 95 // 100,
        },
        "files": {
            "count": MAX_INPUT_FILES,
            "input_file_bytes": MAX_INPUT_FILE_BYTES,
            "input_total_bytes": MAX_INPUT_TOTAL_BYTES,
            "delivery": (
                "All files count toward the input limits after base64 decoding. "
                "Direct workers share inline_total_bytes across path text, inline text and decoded text. "
                "Media uses media_file_bytes and media_total_bytes. Managed files skip the direct text limit. "
                "Use a unique destination for each file."
            ),
            "managed_file_bytes": MAX_INPUT_FILE_BYTES,
            "managed_total_bytes": MAX_INPUT_TOTAL_BYTES,
            "media_file_bytes": MAX_FILE_BYTES,
            "media_total_bytes": MAX_TOTAL_BYTES,
            "artifact_response_bytes": MAX_INPUT_TOTAL_BYTES,
            "inline_total_bytes": MAX_INLINE_TOTAL_BYTES,
            "http_extract_total_bytes": MAX_RESULT_FILE_BYTES,
        },
        "overhead_input_tokens": dict(OVERHEAD),
        "managed_tool_output": TOOL_OUTPUT_NOTE,
        "managed_cool_down_s": MANAGED_COOL_DOWN_S,
    }


# --- SKILL.md generated blocks ---

SKILL_PATH = resource("SKILL.md")
_BLOCK = re.compile(
    r"(<!-- agent_spec:begin (?P<name>[a-z_]+) -->\n)(?P<body>.*?)(<!-- agent_spec:end (?P=name) -->)", re.S
)


WINDOW_POLICY = (
    "Dot `context_window` choices\n\n"
    "| Policy | Requested | Effective |\n"
    "| --- | --- | --- |\n"
    "| `max` | omit `context_window` | Usually 95% of the maximum (`dots_default_context_window`) |\n"
    '| `standard` | `"default"` | Usually 95% of the standard window |\n'
    "| `explicit` | integer token count | Usually 95% of that count |\n\n"
    "`window_policy` shows the requested policy. `resolved_context_window` gives the token count before adjustment. "
    "A missing standard size gives `unknown`. "
    "For `mixed`, check each assignment's `policy` and `resolved` in `windows`. "
    "Check `settings.confirmed` for the effective window."
)
WINDOW_RULE = (
    "The bridge sets `context_window_mismatch` only when the confirmed window falls below 90% of the request. "
    "A window of exactly 90% passes. An unconfirmed window remains unknown."
)
EFFORT_RULE = (
    f"The default model is `{DEFAULT_MODEL}`. Explicit effort overrides the server default. "
    "The server checks `--default-effort` before the environment setting. "
    "Otherwise Dot selects a catalog effort the worker supports. "
    "Check the server policy in `agent_capabilities.defaults.effort` "
    "and each `catalog_effort_hint` in `agent_capabilities.models`. "
    f"Without catalog data the fallback is `{FALLBACK_EFFORT}`."
)


def _backends_block() -> str:
    return "\n".join(
        [
            "| Backend | Credits | Model, effort, window |",
            "| --- | --- | --- |",
            "| `dots` (default) | Dot credits. One forked Dot worker "
            "for each assignment. | Check route and fallback. Read "
            "`settings.confirmed` when available |",
            f"| `codex` | Codex credits. Refused with `codex_credits_disabled` unless the server was started with "
            f"`{CODEX_OPT_IN}`. Refused with `out_of_credits` and `reset_at` when empty. Never a fallback. | "
            "Requested; `settings` has the same shape, `effort_evidence: requested` |",
            "",
            "Both backends share the same result shape, error codes and paging. "
            "Only Dot supports `environment`, `allow_writes`, `network` and `tailnet`. "
            "Dot accepts `workspace=off` without a root and `service_tier=default` or `auto`. "
            "Use Codex for other tiers or workspace access.",
            "",
            "HTTP limits workspace reads to `--allowed-file-root`. "
            "Dot routes cannot confirm Fast. HTTP rejects nondefault tiers with 400 `unsupported_service_tier`.",
            "",
            EFFORT_RULE,
            "",
            WINDOW_POLICY,
            "",
            f"If the catalog lacks a maximum, Dot uses {CONTEXT_WINDOW_FALLBACK} tokens.",
            "",
            "Spawn rejects unknown models and efforts. Dot workers do not support `ultra` or `persistent`. "
            "The bridge refuses both with `unsupported_effort`. "
            "Check `agent_capabilities.worker_unsupported_efforts`. "
            "A different confirmed model or effort triggers `settings_mismatch`.",
            "",
            WINDOW_RULE,
            "Receipts, wait pages, results and roster entries show mismatches by assignment name.",
            "",
            SPAWN_RULE,
            "",
            "The server reads `$CODEX_HOME/.dot_bridge/model-aliases.json`. Map exact names or trailing "
            "`*` patterns to a catalog model, for example "
            '`{"claude-*":{"model":"gpt-6.3-astra","effort":"high","context_window":128000}}`. '
            "The longest matching prefix wins after exact names. Alias settings override defaults. "
            "See `agent_capabilities.models` for exact names and `alias_patterns` for prefixes. "
            "Check each worker's `settings.confirmed` for `model_alias`.",
            "",
            "A `request_key` covers one submission within a spawn generation, shared across spawn, batch sends "
            "and assignment sends. Matching normalized arguments and input hashes return `replayed: true`. "
            "Changed arguments return `request_key_conflict` with field names. Keys survive adoption.\n\n"
            f"{KEY_RULE} Choose a fresh key for each new generation.",
            "",
            "Set `expect_input=true` on agent_spawn or an assignment to request a first-turn question. "
            "For managed work, spawn each question separately. Managed batches with multiple "
            "assignments reject this option. "
            "Ordinary answers remain literal. "
            "Check `ready` for `status=needs_input` and `question`, including each assignment. "
            "Answer with `agent_send` to the named worker to keep its context.",
            "",
            "Use `agent_wait(activity=true)` to wake on new activity. Pass the last `next_cursor` as `cursor` "
            "for explicit polling. Keep the same selector. Without a cursor the session tracks delivery. "
            "Live events stay in memory, up to 64 per spawn. A host can request progress with `_meta.progressToken`.",
            "",
            "Use `agent_send(name='docs',message='Check links',steer=true)` for guidance. "
            "Check `mode`. A native `steered` message shares the current turn. "
            "`queued_tool_boundary` stops at the next tool boundary, or waits for the turn to end. "
            "`queued_follow_up` waits for completion. An idle worker gets a new turn with `follow_up`. "
            "Check `steering` for each member on mixed delivery. Never replay an unconfirmed steer.",
            "",
            "Waits in one session consume each helper completion once, across member, batch and global selectors. "
            "Early results appear by helper. A fully unread finished turn can arrive as one aggregate with "
            "`completion_id` on each assignment. All views share `turn_id`. Use `agent_result` for repeat reads.",
            "",
            "Reuse `request_key` to check a lost reply. "
            "After a proven rejection, wait for the retry delay. "
            "Repeat the identical send with the same key when `request_key_reusable=true`. "
            "Use a fresh key when retrying one member of a broadcast. Supply `message` for an agent_send template.",
            "",
            "Unkeyed identical sends run twice. Pin `expected_generation_id` on "
            "send, result or close. Use `expected_completion_id` for one result. With newer work pending, "
            "exports require `turn`, a completion ID or explicit `last_completed=true`. A queued or "
            "running export request writes no files. Call `agent_wait` and check the saved turn.",
            "",
            "Use the spawn name for the aggregate (`all=true`). "
            "`partial_failure` means some members failed. A failed batch means every member failed. "
            "Check `failed_members` for completion IDs. Read `member_actions` for each member's next call.",
            "",
            "Use `allow_partial=true` to save any failed or partial draft, even for a single worker. "
            "For strict extraction or managed export, set `expected_files` to the exact paths before adding `dest`. "
            "An incomplete block or manifest mismatch prevents all writes even with `allow_partial=true`. "
            "For a completed answer, combine `save_to` and `extract_files` to save both. "
            "Check `newer_pending` before using an unpinned read.",
            "",
            "If close reports `uncertain_members`, work remains active. Collect results with `agent_wait`. "
            "Once closing starts, the bridge blocks new sends and drops queued turns. "
            "Repeat `agent_close` in the same session for the cleanup receipt. "
            "To discard unread results, set `discard_unread=true`.",
            "",
            "`unknown` means evidence is missing. `ambiguous` means the bridge cannot identify the fork safely. "
            "With `fork_final=true`, review the warning before repeating work. Otherwise follow `retry_advice`.",
            "",
            "`save_to` writes the whole answer unless you supply a positive `offset` or a `limit`. "
            "Either selects a page only. Check `capped_at`. Use `next_offset` for continuation.",
            "",
            "Extraction preserves blank lines and fences between complete marker lines. "
            "Each `source_span` names the worker and uses zero-based Unicode character offsets in that answer. "
            "Offsets include `start` and exclude `end`.",
            "",
            "Over HTTP without `serve --mcp-result-root DIR`, `extract_files=true` returns `files` with "
            "`path`, `content`, `sha256` and `bytes` (1 MiB total). Decode `content` when `encoding` is `base64`. "
            "Check paths before writing locally. "
            'Send UTF-8 files as `files=[{"path":"a.txt","content":"hello"}]` even without a root. '
            "`save_to` and path inputs require a server root. With a root, writes happen on the server.",
            "",
            "Send images as rooted paths or `{path,data_base64,mimeType}`. Managed `outputs` names relative "
            "files. Export with `agent_result(name='review',export_artifacts=true)` before close. Restore with "
            "`files` on a fresh worker. Use `setsid` with redirected streams for background jobs. "
            "Queued work can release a container and lose all unexported state.",
        ]
    )


def input_limit_rows() -> list[str]:
    """The manual and the skill use the same per-kind limits as agent_capabilities."""
    files = limits(max_wait=DEFAULT_WAIT_S, page_chars=DEFAULT_PAGE_CHARS)["files"]
    mib = 1024 * 1024
    text_kib = files["inline_total_bytes"] // 1024
    return [
        f"| Input files | Up to {files['count']} files per call. Use distinct destination paths. "
        f"All types share {files['input_file_bytes'] // mib} MiB per file and "
        f"{files['input_total_bytes'] // mib} MiB total. |",
        f"| Path text | Direct workers count UTF-8 bytes from disk toward the shared {text_kib} KiB text limit. |",
        f"| Inline text | Direct workers count `content` toward the same {text_kib} KiB UTF-8 total. |",
        f"| Base64 | Count decoded bytes. Allow {files['input_file_bytes'] // mib} MiB per file and "
        f"{files['input_total_bytes'] // mib} MiB total. Decoded direct text also counts toward {text_kib} KiB. |",
        f"| Media | {files['media_file_bytes'] // mib} MiB each, {files['media_total_bytes'] // mib} MiB total. "
        "Media skips the text limit. Pixel and duration limits also apply. |",
        f"| Managed files | {files['managed_file_bytes'] // mib} MiB each, "
        f"{files['managed_total_bytes'] // mib} MiB total. Managed workers skip the direct text limit. |",
    ]


def _limits_block() -> str:
    from .install_mcp import DEFAULT_TOOL_TIMEOUT_SEC

    o = OVERHEAD
    return "\n".join(
        [
            "| Setting | Value |",
            "| --- | --- |",
            f"| Running workers | {MAX_RUNNING_WORKERS} for each session. Each assignment counts as one worker. "
            "Completed workers that are still open do not count. |",
            f"| Assignments | 1 to {MAX_ASSIGNMENTS} for each spawn |",
            f"| Wait | Effective cap is the smaller of {DEFAULT_WAIT_S} s and the configured limit "
            f"(`--max-wait-seconds` accepts 1 to {WAIT_CAP_LIMIT_S}). Call `agent_wait` again for more time. |",
            f"| Result page | {DEFAULT_PAGE_CHARS} characters by default |",
            f"| Turn timeout | `timeout_s` on `agent_spawn` and `agent_send`, 1 to {SPAWN_TIMEOUT_MAX_S} s. Default "
            f"{SPAWN_TIMEOUT_DEFAULT_S}, or {MANAGED_TIMEOUT_DEFAULT_S} for a managed worker. A follow-up without "
            f"`timeout_s` inherits the spawn's. {TURN_CLOCK} Check `partial` after `turn_timeout`. |",
            f"| Queue timeout | Set `queue_timeout_s` from 1 to {SPAWN_TIMEOUT_MAX_S} seconds. "
            f"The default is {QUEUE_TIMEOUT_DEFAULT_S} seconds. Expiry returns `queue_timeout`. "
            "Follow-ups inherit the spawn limit unless you override it. |",
            f"| Context window | Dot accepts {DOTS_CONTEXT_WINDOW_MIN} through the model maximum. "
            "A smaller window leaves too little room for the preamble and triggers `context_window_too_small`. |",
            f"| Managed tool output | {TOOL_OUTPUT_NOTE}. Read chunks under 4 KB. |",
            *input_limit_rows(),
            "| Overhead | An estimate. Costs vary by account and model. "
            f"The first turn used {o['fork_input_tokens']} input tokens ({o['measured']}). "
            f"That includes about {o['fork_ours_tokens']} for the bridge. "
            f"Managed workers used {o['managed_input_tokens']} input tokens. "
            "Check `usage` and `context` with `agent_result(verbose=true, name='review')`. |",
            "| Managed container | One managed fork per account and one draft per owned configuration. "
            "Account reservations in `managed-container.json` span profiles. Allow about "
            f"{MANAGED_FIRST_TURN_S} s for startup. Capacity refusals can delay a slot for "
            f"{MANAGED_COOL_DOWN_S} s. Managed assignments queue in order. |",
            f"| Host timeout | Codex defaults to `tool_timeout_sec = {DEFAULT_TOOL_TIMEOUT_SEC}`. "
            "Other hosts set their own limits. Poll asynchronous work with `agent_wait`. "
            "Keep synchronous calls like `env_exec` inside the host timeout or raise it first. |",
        ]
    )


def _errors_block() -> str:
    rows = ["| Code | Meaning and action |", "| --- | --- |"]
    rows += [f"| `{code}` | {text} |" for code, text in ERROR_CODES.items()]
    rows.append(f"| any other | {UNLISTED_MESSAGE.format(code='code')} |")
    return "\n".join(rows)


def _stamp_block() -> str:
    from .agents import spec_hash

    return (
        f"Tool spec `{spec_hash()}`. `agent_list` and `agent_capabilities` report the running server's "
        "`server_version` (`<version>+<spec>`). Compare this stamp with the suffix. The server checks only "
        "its checkout copy for the advisory. After a server change, reconnect the MCP server. "
        "Refresh the client with `dot_bridge install-skill --target codex --force` or "
        "`dot_bridge install-skill --target claude-code --force`. For remote Codex, run "
        "`dot_bridge remote-mcp HOST --prepare` on the gateway host and repeat the transfer and install steps."
    )


SKILL_BLOCKS = {
    "backends": _backends_block,
    "limits": _limits_block,
    "errors": _errors_block,
    "stamp": _stamp_block,
}
_STAMP = re.compile(r"<!-- agent_spec:begin stamp -->\nTool spec `(?P<hash>[0-9a-f]{6,64})`")


def skill_stamp(paths: list[Path] | None = None) -> str | None:
    """The spec hash stamped in the skill (the first readable of `paths`, default the checkout's skill)."""
    for path in paths or [SKILL_PATH]:
        try:
            m = _STAMP.search(Path(path).read_text(encoding="utf-8"))
        except OSError:
            continue
        if m:
            return m.group("hash")
    return None


def render_skill(text: str) -> str:
    """`text` with every generated block replaced by its current content."""

    def sub(m: re.Match) -> str:
        build = SKILL_BLOCKS.get(m.group("name"))
        if build is None:
            return m.group(0)
        return m.group(1) + build() + "\n" + m.group(4)

    text = re.sub(r"(?m)^(description: .*?through )local MCP", r"\1MCP over stdio or HTTP", text)
    return _BLOCK.sub(sub, text)


def skill_block_names(text: str) -> list[str]:
    return [m.group("name") for m in _BLOCK.finditer(text)]


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--write-skill" in args and "--path" not in args:
        from .docs import run

        print(run(write=True))
        return 0
    path = Path(args[args.index("--path") + 1]) if "--path" in args else SKILL_PATH
    text = path.read_text(encoding="utf-8")
    new = render_skill(text)
    if "--write-skill" in args:
        if new != text:
            path.write_text(new, encoding="utf-8", newline="\n")
        print("updated" if new != text else "current")
        return 0
    print("current" if new == text else "stale: run python -m dot_bridge.agent_spec --write-skill")
    return 0 if new == text else 1


if __name__ == "__main__":
    raise SystemExit(main())
