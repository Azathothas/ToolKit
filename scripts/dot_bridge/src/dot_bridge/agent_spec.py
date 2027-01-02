# SPDX-License-Identifier: 0BSD
"""One source of truth for the `worker_*` MCP tools.

Every fact a caller relies on lives here once: defaults, backends, limits, measured overhead, input-file
caps and the error codes with their messages. Generated from it:

* the tool descriptions (agents.specs),
* the MCP server instructions (`server_instructions`, mcp_stdio),
* the `bridge_capabilities` limits block,
* the generated blocks of `skills/dot-bridge/SKILL.md` (`render_skill`; `python -m dot_bridge.agent_spec
  --write-skill` rewrites them, and tests/test_fix_f.py fails on drift).

Keep dependencies limited to package resource resolution.
"""

from __future__ import annotations

import json
import locale
import platform
import re
import sys
from pathlib import Path

from .capabilities import INDEX
from .cloud_env import TOOL_OUTPUT_NOTE
from .errors import PolicyRefusal
from .result_files import MAX_RESULT_FILE_BYTES

# --- defaults ---
DEFAULT_TOOL_TIMEOUT_SEC = 300

DEFAULT_BACKEND = "dots"
BACKENDS = ("dots", "codex")
DEFAULT_MODEL = "gpt-6.2-astra"
# Workers that an earlier version started without a model still run on its default.
FORMER_DEFAULT_MODEL = "gpt-6.3-astra"
# Used when the model's catalog row has no default_reasoning_level (or no catalog can be read).
FALLBACK_EFFORT = "medium"
CODEX_OPT_IN = "--allow-codex-credits"
CODEX_OPT_IN_HOW = (
    "start the MCP server with --allow-codex-credits (for example `dot_bridge mcp --tool-set workers "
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
TIMEOUT_DESCRIPTION = "Model seconds from admission"
TURN_CLOCK = (
    "The timeout starts at admission or after staging, whichever comes later. "
    "It sets an approximate limit on model time. Cancellation and cleanup can take longer."
)
STARTUP_RULE = "Acquisition and fork use a separate startup budget. First-turn input staging has its own budget."
KEY_RULE = (
    "You cannot reuse a closed worker's key for seven days. This applies to request_key under the same spawn name."
)
READINESS_RULE = (
    "inputs_ready covers file staging only. It can be true before startup when you send no files. "
    "Before execution, check worker_list. Wait for exec_ready=true and inputs_ready=true."
)
LAST_SUCCESSFUL_RULE = (
    "last_successful=true selects each member's latest completed turn. "
    "Completion alone does not validate files. "
    "Check artifact_validation for block_format, signatures_only, digest_verified, invalid or no_files."
)
CANCELLED_BY_REQUEST = "cancelled_by_request"
DRAFT_RECOVERY = "For a partial draft, call worker_result with save_to and allow_partial=true."
ADMISSION_CHECK = (
    "For submission=unknown, follow next_call once. Do not resend unconfirmed work. "
    "For a started turn, call worker_wait. After rejection, check request_key_reusable before retrying."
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

# --- input files (worker_spawn / worker_send files=[...]) ---

MAX_INPUT_FILES = 32
# Managed container: each file is written into /workspace through EnvironmentService WriteFile.
MAX_INPUT_FILE_BYTES = 8 * 1024 * 1024
MAX_INPUT_TOTAL_BYTES = 32 * 1024 * 1024
# Workers without a container (forks, backend=codex) get text files inlined in the prompt.
MAX_INLINE_TOTAL_BYTES = 256 * 1024

# --- overhead estimate (input tokens per worker turn; see README "Overhead") ---

# An estimate, not a constant. Measured once, 2026-12-14, on fresh forks of one account (gpt-6.3-astra, effort
# low; .tmp/t57/fixF/overhead_probe.log): a one-line prompt cost 33821 input tokens on turn 1 and 33838 on turn
# 2. Separately estimate today's text worker instructions at ~1,500 characters (~375 tokens).
# Each worker reports its own per-message instruction_tokens_estimate. The rest
# is the forked Dot worker thread itself (persona, built-in tools, the inherited turn), so it differs by account
# and model: GitHub issue 57 reported 9641 to 15206 on another account. ReadTurnInputUsage, which would itemise
# it, is unavailable. Docs and bridge_capabilities show it with this source, never as a fixed cost.
OVERHEAD = {
    "estimate": True,
    "fork_input_tokens": 33821,
    "measured": "first turn on a Dot fork with inherited context, one account, gpt-6.3-astra, low, 2026-12-14",
    "varies_with": "account and model (the Dot's own worker thread is most of it)",
    "fork_ours_tokens": 375,
    "managed_input_tokens": "35000 to 60000",
    "check": "Call worker_result with verbose=true. Compare context.first_input_tokens with turn totals in usage.",
}

# Efforts the catalog offers that a forked Dot worker cannot run. Measured 2026-12-15 (GitHub issue 53, two
# probe turns on gpt-6.3-astra): the server answers `ultra` with configurationUpdate effort xhigh (the
# catalog's multi_agent_reasoning_effort; ultra is the client's automatic delegation mode) and `persistent`
# with effort `disabled`. worker_spawn refuses them with unsupported_effort, and bridge_capabilities lists them
# under worker_unsupported_efforts instead of a model's efforts. Other routes report the difference in
# settings_mismatch.
WORKER_UNSUPPORTED_EFFORTS = {
    level: f"The bridge refuses {level}. Call bridge_capabilities with refresh=true for supported efforts."
    for level in ("ultra", "persistent")
}

# --- managed containers ---

# Per-slot backoff after a capacity refusal, in seconds (container_lock).
MANAGED_COOL_DOWN_S = "5 to 600"
MANAGED_FIRST_TURN_S = "50 to 201"
OFFLINE_CONFIG_NAME = "dot-bridge cloud worker (offline)"

# --- registered Linux machines ---

MACHINE_RULE = (
    "A machine worker does not use the managed slot. Register a Linux machine with dot_bridge machine add NAME, "
    "then call worker_spawn(environment='machine', machine='NAME', workdir='/work/x', name='review', prompt='...')."
)

# --- error codes: one message each, shown in results and in the skill ---

MACHINE_HINT = (
    "For parallel workers, run dot_bridge compute up NAME --add-configuration "
    "and dot_bridge machine add NAME --lease NAME, "
    'then use worker_spawn with environment="machine", machine="NAME" and named assignments.'
)
DRAFT_HINT = "Check bridge_capabilities(slot_only=true) before retrying. " + MACHINE_HINT
# For callers that can start a machine themselves: the command line and the env_* tools.
ENV_DRAFT_HINT = "A separate draft slot may be free for direct commands. Try dot_bridge env start --draft."

# Every error_code a worker_* tool returns. Results show these messages instead of server text (which can
# name internal paths). A code not listed gets UNLISTED_MESSAGE, which still names the code.
ERROR_CODES: dict[str, str] = {
    PolicyRefusal.code: PolicyRefusal.message,
    # credits and backends
    "codex_credits_disabled": "backend=codex spends Codex credits, which this server does not allow. Use "
    "backend=dots (Dot credits). To allow Codex credits: " + CODEX_OPT_IN_HOW + ".",
    "out_of_credits": "Codex credits are exhausted until reset_at. Use backend=dots (Dot credits).",
    "out_of_workspace_credits": "Members share the workspace's Codex credits. Add credits or use Dot credits.",
    "usage_limit_exceeded": "The Codex quota refused the turn. Use backend=dots or wait for the reset.",
    "recovering": "Observe recovery with the generation-pinned wait call, then check permitted actions.",
    "model_unavailable": "Dot refused this model for the account. Choose another model in bridge_capabilities.",
    "orbit_daily_limit": "Dot reached its daily limit. Check bridge_capabilities before retrying.",
    "dot_worker_limit": "Dot refused this turn at a worker limit. "
    "The Dot reset time is unknown. Check quota.limits and honor retry_after when present. "
    "Retry later on Dot credits. "
    "bridge_capabilities reset windows apply only to Codex credits.",
    "inputs_not_ready": "File staging has not finished. " + READINESS_RULE,
    # arguments and names
    "validation_error": "An argument or combination is invalid. Check the named fields and retry.",
    "edge_blocked": "Upstream edge challenge. Check egress, VPN and client version before retrying.",
    "forbidden": "Access denied by the service. Check that this member may use the Dot, project or file named in "
    "the call.",
    "account_restricted": "Check plan, subscription and regional eligibility.",
    "unsupported_effort": "The model or worker cannot use that effort. Dot workers refuse ultra and persistent. "
    "Call bridge_capabilities with refresh=true for supported efforts.",
    "unsupported_service_tier": "Dot routes cannot confirm Fast. Omit service_tier or use default.",
    "name_in_use": "That name is taken. Pick another name for worker_spawn. "
    "For recovery, call worker_adopt on the parent after its owner exits.",
    "partial_failure": "Some assignments failed. Inspect failed_members. "
    "For partial exports, call worker_result with allow_partial=true.",
    "batch_failed": "Every assignment failed. Causes differ. Inspect failed_members. Follow next_call.",
    "batch_aborted": "A sibling could not start. Check member_actions with worker_result on the batch.",
    "newer_turn_pending": "Older servers refused exports while work was pending. Wait or pin a completed turn.",
    "generation_mismatch": "The expected_generation_id ended or was replaced. Check worker_list before new work.",
    "history_temporarily_unavailable": "The pinned history is being recovered. Retry the same generation and turn.",
    "completion_mismatch": "The completion does not match this worker and turn. Check worker_wait.",
    "worker_closing": "The worker is closing. Collect outstanding results with worker_wait. Repeat worker_close.",
    "unknown_id": "No worker or resource matches that name or ID. Check worker_list or the resource list.",
    "not_submitted": "Recovery found no submission or a verified rejection. Follow next_call. "
    "Reuse the original key only if request_key_reusable is true.",
    "not_owner": "The worker or its owner changed. Check worker_list. After the owner exits, call worker_adopt.",
    "closed_generation": f"This worker closed. {KEY_RULE} Check key_expires_at when present. "
    "Call worker_spawn with a fresh request_key.",
    "closed": "This MCP session is shutting down.",
    "busy": "A worker slot, follow-up queue or file transfer is busy. "
    "Follow next_call or check worker_list before retrying.",
    "destructive_tool_disabled": "This server blocks mutations. Ask the operator to enable the required tools.",
    "file_tools_disabled": "This server moves no files. Start it without --disable-file-tools. "
    "A gateway needs --allowed-file-root DIR.",
    "input_file_refused": "Check the root, paths, media format and input limits.",
    "unsupported_media": "Use managed storage or a client tool for unsupported media.",
    "invalid_media": "The media is invalid. Check the indicated field, base64 encoding and MIME type.",
    "media_too_large": "The media exceeds a limit. Reduce file size, pixels or duration.",
    "file_output_disabled": "save_to and export_artifacts require serve --mcp-result-root DIR. "
    "Use extract_files for client-side files.",
    "input_root_ambiguous": "Use the original absolute input path to select the retained attachment.",
    "file_digest_mismatch": "Output missing or SHA-256 differs. Check expected_sha256 before repeating extraction.",
    "result_file_refused": "The bridge refused a file operation. Check paths, FILE markers and limits. "
    "Retry worker_result with corrected arguments.",
    "file_type_mismatch": "The bytes do not match the file extension. "
    "Call worker_send to request the correct file in a base64 FILE block.",
    # cloud containers
    "cloud_env_busy": "The requested fork or draft slot is busy or cooling down. "
    "Check worker_list and dot_bridge doctor. "
    "Close an idle worker with worker_close or follow the recovery advice. Wait retry_after_s seconds before retrying.",
    "cloud_env_expired": "The lease ended or is unavailable to this caller. Check env status from the owner "
    "process. Start a new lease with env start.",
    "cloud_env_connecting": "The cloud environment is connecting. Wait retry_after_s seconds before retrying.",
    "cloud_env_config_error": "Run the command in the message, such as `dot_bridge env gc --recheck ID` for an open "
    "lease. Without one, run `dot_bridge configuration verify`.",
    "environment_unverified": "The bridge could not verify the cloud environment's identity or receipt, so it did "
    "not use it. Run `dot_bridge configuration verify`. Check pending items after `dot_bridge env gc`.",
    "environment_unsupported": "That environment is not available to workers. Use environment=managed or none.",
    "network_isolation_unsupported": "The offline config could not be verified. The worker did not start.",
    "input_upload_failed": "The input files could not be written into the container. Close and spawn again.",
    # workers on registered Linux machines
    "machine_unknown": "This PC registered no machine with that name. Run dot_bridge machine list or machine add.",
    "machine_unreachable": "The machine does not answer over SSH. Its running work goes on. "
    "Call worker_wait again or run dot_bridge machine check NAME.",
    "machine_client_missing": "The coding client or its companion codex-code-mode-host is missing on the machine. "
    "Run dot_bridge machine check NAME --install-client.",
    "machine_not_ready": "Something on the PC or the machine prevents the start. Nothing ran. "
    "Run dot_bridge machine check NAME.",
    "machine_tunnel_down": "The machine cannot reach the gateway on the PC. Nothing ran. The tunnel reconnects by "
    "itself. Run dot_bridge machine check NAME if it stays down.",
    "machine_busy": "Workers still run on the machine. Close them before you remove it.",
    # worker lifecycle
    "worker_unavailable": "No Dot worker could be forked. Tell the user; do not switch backend silently.",
    "worker_lost": "The worker cannot continue its history. Follow next_call. Check worker_list before repeating work.",
    "worker_released": "The worker was released while the turn started. Spawn again.",
    "worker_failed": "The worker gave no reason for the failure. Call worker_list. Do not resend unknown work.",
    "interrupted": "The worker lost contact. Call worker_list to reconcile the existing turn before repeating work.",
    "thread_not_found": "The worker's remote thread is gone. Close this worker and spawn again.",
    "cleanup_pending": "Cleanup or a close receipt remains unconfirmed. Follow retry_advice. Retry "
    "worker_close or use env gc for standalone leases.",
    "invalid_registry": "A local record or backup is invalid. Preserve the files and restore a "
    "verified copy before retrying.",
    "registry_unavailable": "The bridge could not save worker state. Restore storage access. "
    "End this session and use worker_adopt from a new session.",
    "registry_busy": "Another process holds the worker registry. Retry shortly.",
    "execution_deadline": "The worker reached its deadline. Call worker_result to check for a draft.",
    "request_key_retired": f"This worker closed. {KEY_RULE} Call worker_spawn with a fresh request_key.",
    "request_key_conflict": f"This key identifies another request. {KEY_RULE} "
    "Use a new request_key for new work with worker_spawn or worker_send.",
    "stream_lost": "The bridge could not verify the final answer. " + DRAFT_RECOVERY,
    "upstream_unreachable": "Attach fault_code beside error_code. Run dot_bridge doctor --network.",
    "queue_timeout": "The queue wait expired before admission. Follow next_call. Check worker_list for queue position.",
    "turn_timeout": "Startup or execution timed out. Check submission evidence before retrying. "
    + TURN_CLOCK
    + " "
    + DRAFT_RECOVERY,
    "context_window_too_large": "The context_window exceeds the model limit. "
    "Call bridge_capabilities with refresh=true for model bounds.",
    "context_window_too_small": f"That context_window leaves no room above the worker's preamble. Use at least "
    f"{DOTS_CONTEXT_WINDOW_MIN}.",
    "cancelled": "The turn stopped before completion. Call worker_list to check for pending work.",
    # service
    "auth_error": "Authentication failed. Run `dot_bridge doctor` and sign in again.",
    "reauth_required": "The sign-in was revoked. Run `dot_bridge doctor` on this profile's computer for the command.",
    "instructions_not_delivered": "The bridge could not encode developer instructions. Check the message wire map.",
    "instructions_unconfirmed": "Developer instruction delivery is unconfirmed. " + ADMISSION_CHECK,
    "update_config_unavailable": "The server refused the worker configuration (UpdateConfig). Retry; report "
    "it if it repeats.",
    "rpc_unavailable": "The server no longer offers a method the worker needs. The bridge may need an update.",
    "admission_refused": "The server refused to start the turn. Check worker_list before retrying.",
    "invalid_response": "The reply was malformed or the inventory exceeded the page limit. "
    "Repeat the read. Run `dot_bridge doctor` if the limit persists.",
    "backend_error": "The Dot backend returned an error. " + ADMISSION_CHECK,
    "asb_rpc_error": "The worker service returned an error. " + ADMISSION_CHECK,
    "timeout_error": "The server did not answer in time. " + ADMISSION_CHECK,
    "upstream_unavailable": "The service was unavailable. If remote_turn_created is true, check worker_result first. "
    "Follow next_call. If retry_after_ms applies, wait that long before retrying. "
    "For an unknown provider submission, wait reconcile_after seconds and check dot_bridge replay status. "
    "If the gateway says earlier environment work still runs, preview the interruption with dot_bridge replay stop REF. "
    "Use the profile and reference from the warning. Add --yes to request the interruption. "
    "If the service cannot confirm the stop, start a new conversation without a worker environment for independent work.",
    "tool_not_advertised": "The worker called a tool it was not given; the call was refused.",
    # Dot room fallback (route dot_coordinator)
    "room_busy": "Another Dot room turn is running. Retry shortly.",
    "dots_declined": "The room refused the request. Call worker_list. Retry only members proven unsubmitted.",
    "dots_incomplete": "The room report is incomplete. Call worker_list for the existing job. "
    "Keep completed answers with worker_result. Retry only members proven unsubmitted.",
    "dots_unconfirmed": "The room did not confirm the request. Call worker_list. Retry only members proven "
    "unsubmitted.",
    "dots_room_changed": "Room changed. Call worker_list. Keep answers. Retry only proven unsubmitted members.",
    # tailnet (tailnet=true)
    "tailnet_unavailable": "The tailnet join is not configured on this server. Leave tailnet out.",
    "tailnet_join_failed": "The container could not join the tailnet; the turn itself is unaffected.",
    "tailnet_leave_unverified": "The tailnet node may still be listed; the operator should check it.",
}
UNLISTED_MESSAGE = (
    "Worker execution failed ({code}). Call worker_list to reconcile existing work. "
    "Report the code if delivery remains unknown."
)
# Codes whose own message is written by the bridge (never server text), so it is shown as is.
OWN_MESSAGE_CODES = frozenset(
    {
        "busy",
        "execution_deadline",
        "validation_error",
        "unsupported_effort",
        PolicyRefusal.code,
        "model_unavailable",
        "unsupported_service_tier",
        "name_in_use",
        "unknown_id",
        "closed_generation",
        "file_type_mismatch",
        "not_owner",
        "input_file_refused",
        "media_too_large",
        "result_file_refused",
        "network_isolation_unsupported",
        "input_upload_failed",
        "turn_timeout",
        "context_window_too_small",
        "context_window_too_large",
        "request_key_retired",
        "cloud_env_config_error",
    }
)
OWN_MESSAGE_PREFIXES = ("dots_", "worker_", "tailnet_", "machine_")
# Alias spellings some layers use for the same condition.
ERROR_ALIASES = {
    "cloud_env_offline": "cloud_env_connecting",
    "timeout": "timeout_error",
    "request_timeout": "timeout_error",
}


# Only a Codex worker can choose a history-backed thread. Dot workers are always ephemeral and refuse
# ephemeral=false, so only codex workers get this advice.
HISTORY_ROUTE = "For new Codex worker work, use the history-backed default or ephemeral=false."


def error_text(code: str, model_provider: str | None = None) -> str:
    code = ERROR_ALIASES.get(code, code)
    text = ERROR_CODES.get(code) or UNLISTED_MESSAGE.format(code=code)
    if code == "stream_lost" and model_provider == "codex":
        text = text.replace(DRAFT_RECOVERY, HISTORY_ROUTE + " " + DRAFT_RECOVERY)
    return text


# --- tool descriptions ---


SOLO_INPUTS = ("name", "prompt")
BATCH_INPUT = "assignments"
SPAWN_RULE = (
    f"Supply `{SOLO_INPUTS[0]}` and `{SOLO_INPUTS[1]}` for one worker or `{BATCH_INPUT}` for a batch. "
    "Each assignment needs its own name and prompt. A batch can include a shared prompt. "
    "Machine assignments start independent workers by name. Other batches take the first assignment name. "
    "The bridge keeps its first 58 characters and adds `-batch`."
)


def spawn_description() -> str:
    from .worker_plane import fork_concurrency

    return (
        f"Start with {'+'.join(SOLO_INPUTS)} or {BATCH_INPUT}. Machine workers run independently. "
        f"Default: <first assignment>-batch. Dot credits. {MAX_ASSIGNMENTS} per spawn, {MAX_RUNNING_WORKERS} running per session, "
        f"{fork_concurrency()} starting per profile"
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
SEND_DESCRIPTION = "Send a worker or batch its next turn"
LIST_DESCRIPTION = "List workers and unread answers"


WAIT_PREVIEW_CHARS = 160
WAIT_TEXT_DESCRIPTION = "false: only UTF-8 total_bytes."


def wait_description() -> str:
    return "Wait for answers and read them"


# These decisions must survive both structured and text-only compact projections.
COMPACT_STATE_FIELDS = (
    "partial",
    "historical",
    "pending_operations",
    "outstanding_ranges",
    "generation_state",
    "recovery_wait",
    "detail_call",
    "status",
    "question",
    "question_current",
    "release_warning",
    "released",
    "missing_outputs",
    "files_incomplete",
    "repair_call",
    "next_call",
    "next_call_template",
    "read_cursor",
    "ack_gap",
    "outcome",
    "require_fresh",
    "allowed_unchanged",
    "superseded_by",
    "unchanged_since_turn",
    "stale_outputs",
    "freshness_unknown",
    "error_code",
)
COMPACT_DECISION_FIELDS = (
    *COMPACT_STATE_FIELDS,
    "waiting_for_credits",
    "reset_at",
    "reset_in_s",
    "retry_at",
    "retry_in_s",
    "next_call_ref",
    "error",
    "settings_mismatch",
    "settings_warning",
    "suggested_action",
    "retryable",
    "retry_safe",
    "request_key_reusable",
    "terminal_state",
    "retry_after_s",
    "retry_after_ms",
    "permitted_actions",
    "outputs_incomplete",
)


def compact_decisions(entry):
    return {key: entry[key] for key in COMPACT_DECISION_FIELDS if key in entry}


def wait_receipt(page, generation=None):
    """Keep identity, decision flags and a safe continuation for each completion."""
    generation = page.get("generation_id", generation)
    keys = (
        *COMPACT_STATE_FIELDS,
        "name",
        "profile",
        "generation_id",
        "completion_id",
        "fallback",
        "batch",
        "turn",
        "member_turn",
        "batch_turn",
        "confirmed",
        "total_bytes",
        "delivery",
        "legacy_delivery",
        "delivery_modes",
        "duration_ms",
        "queued_ms",
        "staging_ms",
        "turn_deadline",
        "time_left_s",
        "text_omitted",
    )
    receipt = {k: page[k] for k in keys if page.get(k) is not None}
    if page.get("terminal_state") or page.get("error_code") or page.get("status") in ("recovering", "needs_input"):
        receipt.update(compact_decisions(page))
    settings = page.get("settings") or {}
    if settings.get("default_substituted_from") or settings.get("substitutions"):
        receipt["settings"] = {
            k: v
            for k, v in settings.items()
            if k
            in (
                "default_substituted_from",
                "default_substituted_to",
                "refused_model",
                "refused_at",
                "reason",
                "substitutions",
            )
        }
    if generation:
        receipt["generation_id"] = generation
    if mismatch := page.get("settings_mismatch"):
        receipt["settings_mismatch"] = (
            {name: sorted(fields) for name, fields in mismatch.items()} if page.get("assignments") else sorted(mismatch)
        )
    if receipt.get("confirmed"):
        confirmation = receipt["confirmed"].partition(" window ")[0]
        receipt["confirmed"] = confirmation.replace("/? ? effort unverified", "/effort unverified")
    if not receipt.get("next_call") and page.get("suggested_action"):
        receipt["suggested_action"] = page["suggested_action"]
    if receipt.get("status") == "outputs_incomplete":
        receipt.pop("outcome", None)
        receipt.pop("error_code", None)
    if receipt.get("next_call") or len(json.dumps(receipt)) > 450:
        for key in ("text_omitted", "batch"):
            receipt.pop(key, None)
    if parts := page.get("assignments"):
        receipt.pop("confirmed", None)
        receipt["assignments"] = [wait_receipt(part, generation) for part in parts]
    return receipt


NO_FINAL_NEWLINE = "(no final newline)"
NO_FINAL_NEWLINE_NOTE = f"To end a file without a final newline, close it with === END FILE {NO_FINAL_NEWLINE} ===."
# Keep examples in the worker preamble and manuals. The agents tool listing must fit in 8 KiB.
FILE_EXAMPLE = (
    "\n=== FILE: hello.py ===\nprint(1)\n=== END FILE ===\n"
    "=== FILE: b.bin (base64) ===\nAA==\n=== END FILE ===\n"
    f"No final newline: === END FILE {NO_FINAL_NEWLINE} ==="
)
QUESTION_RULE = (
    " Answer questions in text. Return requested files as one complete block per relative path. "
    "Use === FILE: path === for text or === FILE: path (base64) === for binary. "
    "For an exact copy put @input followed by a space and the exact attached path alone in the body "
    "from this assignment, including retained earlier inputs. Either block copies the original bytes. "
    "Put each delimiter on its own line. "
    "Close each block with === END FILE ===. Encode literal FILE markers as base64. Follow these examples."
    + FILE_EXAMPLE
    + "\n"
    + client_platform()
)
_RESULT_OPTIONS = "Read turn, batch or member pages to eof. Save files."
RESULT_DESCRIPTION = _RESULT_OPTIONS
REMOTE_RESULT_DESCRIPTION = _RESULT_OPTIONS + " file_output_disabled? Use extract_files for content"
ADOPT_DESCRIPTION = "Take over a worker whose session ended, or a finished one on your HTTP bearer"
CLOSE_DESCRIPTION = "Archive a worker to free its name"
CAPABILITIES_DESCRIPTION = "List models, limits and file roots. refresh=true for live data"


def fork_observations(ledger):
    """Bound the read and count members, never the batch sum or a follow-up."""
    if not hasattr(ledger, "read_records"):
        return None
    try:
        records = ledger.read_records(max_records=500, max_bytes=2**20)
    except (OSError, ValueError):
        return None
    if not isinstance(records, list):
        return None
    values = []
    for row in records:
        if (
            row.get("plane") != "dot_worker"
            or row.get("request_kind") != "spawn"
            or row.get("environment") == "managed"
            or type(row.get("fork_ms")) is not int
            or row["fork_ms"] <= 0
        ):
            continue
        if row.get("estimated_tokens") or row.get("usage_partial") or row.get("status") != "completed":
            continue
        members = row.get("member_usage") or [row]
        if not isinstance(members, list) or (not row.get("member_usage") and row.get("helper_diagnostics")):
            continue
        for member in members:
            if not isinstance(member, dict):
                continue
            n = member.get("input_tokens")
            if (
                member.get("usage_known")
                and member.get("model_calls") == 1
                and not member.get("usage_partial")
                and member.get("status") == "completed"
                and type(n) is int
                and n > 0
            ):
                values.append(n)
    if values:
        return dict(
            min=min(values),
            max=max(values),
            samples=len(values),
            scope="Profile first turns including prompts, all models.",
        )
    return None


# --- tool names ---


def worker_tool(action: str) -> str:
    """The MCP name of an action. The capabilities report describes the bridge, not a worker."""
    return "bridge_capabilities" if action == "capabilities" else "worker_" + action


def is_worker_tool(name: str) -> bool:
    """One of the eight tools of the default tool set."""
    return name == "bridge_capabilities" or name.startswith("worker_")


# --- server instructions ---


def server_instructions(
    *, allow_codex_credits: bool, max_wait: int, page_chars: int, remote_files: bool = False, tool_set: str = "workers"
) -> str:
    from .worker_plane import fork_concurrency

    codex = "backend=codex requires --allow-codex-credits. "
    if allow_codex_credits:
        codex = "Use backend=codex only when the user requests Codex credits. "
        if tool_set == "full":
            codex = "This server was started with --allow-codex-credits. " + codex
    files = (
        "Without --mcp-result-root, inline files and write locally. "
        if remote_files
        else "Check roots before writing. "
    )
    guide = (
        "Dot delegation or opt-in Codex workers. Dot credits are the default. "
        + codex
        + "Check bridge_capabilities (managed: refresh=true). "
        + files
        + f"Bridge limits: {MAX_ASSIGNMENTS}/worker_spawn. "
        f"worker_list: {MAX_RUNNING_WORKERS} running/MCP session. "
        f"{fork_concurrency()} forks/profile across processes. Session queue ranks. Sampled ETA. "
        f"worker_wait \u2264{max_wait}s. needs_input: worker_send. "
        f"worker_result: {page_chars} chars/page. "
        "Verify route, fallback, settings. worker_adopt after exit. Export before worker_close."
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
                "Limits count decoded base64 bytes. Direct text shares inline_total_bytes across paths and inline. "
                "Media uses media_file_bytes and media_total_bytes. Managed files skip the text limit. "
                "Use unique destinations."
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


WINDOW_DEFAULTS = {
    "omit": "max",
    "default": "max",
    "explicit_default": "standard",
    "integer": "explicit",
    "dots_default_context_window": "per-model maximum after clamp",
    "standard": "model context_window",
    "effective": "95% estimate. Check settings.confirmed.",
    "usual_effective_percent": 95,
    "window_policy": "Mixed? See windows.",
    "resolved_context_window": "Request after clamp, before overhead.",
    "settings.confirmed": "effective window",
}


def capability_summary(report: dict) -> dict:
    """Project the fresh per-call report. Never shorten paths or omit an active refusal."""
    report["details"] = "refresh=true for details."
    report["file_example"] = FILE_EXAMPLE.strip().split("\n=== FILE: b.bin")[0]
    report["credits"] = "Dot default. Codex by opt-in only, never fallback."
    if report["capability_cache"].get("refreshing"):
        report["refreshing"] = True
    for key in ("capability_cache", "freshness", "models_age_s", "models_source", "fork_source_scan"):
        report.pop(key, None)
    codex = report["backends"]["codex"]
    if "opt_in" in codex:
        codex["opt_in"] = CODEX_OPT_IN
    if "advisory" in report:
        report["advisory"] = report["advisory"].replace("`", "")
    if "skill_advisories" in report:
        report["skill_advisory_count"] = len(report.pop("skill_advisories"))
    report["worker_unsupported_efforts"] = list(WORKER_UNSUPPORTED_EFFORTS)
    if patterns := report.get("alias_patterns"):
        # The built-in families are the same in every profile, so the short view names only their targets.
        report["alias_patterns"] = {
            name: {k: rule[k] for k in ("model", "effort") if rule[k]} if rule.get("source") == "builtin" else rule
            for name, rule in patterns.items()
        }
    limits = report["limits"]
    observed = limits["overhead_input_tokens"].get("observed")
    for key in ("managed_tool_output", "managed_cool_down_s", "queue_estimate", "overhead_input_tokens"):
        del limits[key]
    if observed:
        limits["overhead_input_tokens"] = {"observed": observed}
    del limits["timeout_s"]["default_managed"]
    for key in ("delivery", "managed_file_bytes", "managed_total_bytes", "artifact_response_bytes"):
        del limits["files"][key]
    return report


def catalog_views(report):
    """Additional catalog indexes for detailed discovery."""
    if report["models"]:
        # Store the common list once, plus named exceptions for heterogeneous catalogs.
        report["model_names"] = [row["model"] for row in report["models"]]
        common = next((m for m in report["models"] if m["model"] == DEFAULT_MODEL), report["models"][0])
        report["model_efforts"] = {
            "*": common["efforts"],
            **{m["model"]: m["efforts"] for m in report["models"] if m["efforts"] != common["efforts"]},
        }
    if report["models"]:
        windows = {
            m["model"]: [
                m.get("context_window"),
                m["dots_default_context_window"],
                m["estimated_effective_at_max"],
                m["context_window"] * 95 // 100 if m.get("context_window") else None,
            ]
            for m in report["models"]
        }
        if len({tuple(w) for w in windows.values()}) == 1:
            windows = {"*": next(iter(windows.values()))}
        report["model_windows"] = windows
        report["window_columns"] = ["standard", "max", "estimated_effective_at_max", "estimated_explicit_default"]


# --- SKILL.md generated blocks ---


def __getattr__(name):
    # Tool listings need the specification, but only skill readers need package metadata.
    if name == "SKILL_PATH":
        from .distribution import resource

        global SKILL_PATH
        SKILL_PATH = resource("SKILL.md")
        return SKILL_PATH
    raise AttributeError(name)


def _skill_path():
    return sys.modules[__name__].SKILL_PATH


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
    "Check `settings.confirmed` for the effective window. "
    "As a precaution, the bridge caps `gpt-6.2-sol` requests at 272000 tokens. "
    "Check `clamped_from` and `estimated_effective` in the spawn receipt."
)
WINDOW_RULE = (
    "The bridge sets `context_window_mismatch` only when the confirmed window falls below 90% of the request. "
    "A window of exactly 90% passes. An unconfirmed window remains unknown."
)
EFFORT_RULE = (
    f"Check `defaults.model_status` for `{DEFAULT_MODEL}`. "
    "After refusal, only omitted models use the next of its class. "
    "Explicit effort precedes `--default-effort`, then `DOT_BRIDGE_DEFAULT_EFFORT`, then `catalog_effort_hint`. "
    "Fresh `post-install` leaves effort unpinned but upgrades can keep pins. "
    "By default, `setup-profile` and remote setup pin `xhigh`. "
    f"Fallback effort is `{FALLBACK_EFFORT}` when supported, otherwise the first supported effort."
)


MODEL_RULE = (
    "The catalog can list a model that the service does not take for Dot workers. "
    "`worker_status` in `bridge_capabilities` and `models --workers` gives `taken`, `refused` or `untested`. "
    "A refused model that you name fails with `model_unavailable`. The bridge never replaces it."
)
RETURN_RULE = (
    "After a refusal, `bridge_capabilities(refresh=true)` and `dot_bridge doctor --live` can ask again with one "
    "small turn. The checks come 1, 3 and 6 hours apart, then 12. "
    "`dot_bridge dot-worker probe --model MODEL` asks at once. "
    "Check `returned_models` for a model that works again. The default stays the same."
)
# The option for clients that cannot change the name they send.
ALIAS_RULE = (
    "For a client that still names a refused model, you can map it, for example "
    f'`{{"{FORMER_DEFAULT_MODEL}":"{DEFAULT_MODEL}"}}`. '
    "Results give `requested_model` and `effective_model`. The gateway sends `x-dot-bridge-model-alias`. "
    "An alias also applies to Codex workers. An `effort` in the alias replaces the effort of the caller. "
    "Messages also has built-in family aliases."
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
            MODEL_RULE,
            "",
            RETURN_RULE,
            "",
            WINDOW_POLICY,
            "",
            f"If the catalog lacks a maximum, Dot uses {CONTEXT_WINDOW_FALLBACK} tokens.",
            "",
            "Spawn rejects unknown models and efforts. Dot workers do not support `ultra` or `persistent`. "
            "The bridge refuses both with `unsupported_effort`. "
            "Check `bridge_capabilities.worker_unsupported_efforts`. "
            "A different confirmed model or effort triggers `settings_mismatch`.",
            "",
            WINDOW_RULE,
            "Receipts, wait pages, results and roster entries show mismatches by assignment name.",
            "",
            SPAWN_RULE,
            "",
            "The server reads `$CODEX_HOME/.dot_bridge/model-aliases.json`. Map exact names or trailing "
            "`*` patterns to a catalog model, for example "
            f'`{{"claude-*":{{"model":"{DEFAULT_MODEL}","effort":"high","context_window":128000}}}}`. '
            "The longest matching prefix wins after exact names. Alias settings override defaults. "
            "See `bridge_capabilities(refresh=true)` for all models and `alias_patterns` for prefixes. "
            "Check each worker's `settings.confirmed` for `model_alias`.",
            "",
            ALIAS_RULE,
            "",
            "A `request_key` covers one submission within a spawn generation, shared across spawn, batch sends "
            "and assignment sends. Matching normalized arguments and input hashes return `replayed: true`. "
            "Changed arguments return `request_key_conflict` with field names. Keys survive adoption. "
            "Closed workers retire keys with `request_key_retired`.\n\n"
            f"{KEY_RULE} Choose a fresh key for each new generation.",
            "",
            "Set `expect_input=true` on worker_spawn or an assignment to request a first-turn question. "
            "For managed work, spawn each question separately. Managed batches with multiple "
            "assignments reject this option. "
            "Ordinary answers remain literal. "
            "Check `ready` for `status=needs_input` and `question`, including each assignment. "
            "Answer with `worker_send` to the named worker to keep its context.",
            "",
            "Use `worker_wait(activity=true)` to wake on new activity. Pass the last `next_cursor` as `cursor` "
            "for explicit polling. Keep the same selector. Without a cursor the session tracks delivery. "
            "Live events stay in memory, up to 64 per spawn. A host can request progress with `_meta.progressToken`.",
            "",
            "Use `worker_send(name='docs',message='Check links',steer=true)` for guidance. "
            "Check `mode`. A native `steered` message shares the current turn. "
            "`queued_tool_boundary` stops at the next tool boundary, or waits for the turn to end. "
            "`queued_follow_up` waits for completion. An idle worker gets a new turn with `follow_up`. "
            "Check `steering` for each member on mixed delivery. Never replay an unconfirmed steer.",
            "",
            "Waits in one session consume each helper completion once, across member, batch and global selectors. "
            "Early results appear by helper. A fully unread finished turn can arrive as one aggregate with "
            "`completion_id` on each assignment. All views share `turn_id`. Use `worker_result` for repeat reads.",
            "",
            "Reuse `request_key` to check a lost reply. "
            "After a proven rejection, wait for the retry delay. "
            "Repeat the identical send with the same key when `request_key_reusable=true`. "
            "Use a fresh key when retrying one member of a broadcast. Supply `message` for a worker_send template.",
            "",
            "Unkeyed identical sends run twice. Pin `expected_generation_id` on "
            "send, result or close. Use `expected_completion_id` for one result. With newer work pending, "
            "exports require `turn`, a completion ID or explicit `last_completed=true`. A queued or "
            "running export request writes no files. Call `worker_wait` and check the saved turn.",
            "",
            "Use the spawn name for the aggregate (`all=true`). "
            "`partial_failure` means some members failed. A failed batch means every member failed. "
            "Check `failed_members` for completion IDs. Read `member_actions` for each member's next call.",
            "",
            "Use `allow_partial=true` to save any failed or partial draft, even for a single worker. "
            "For strict extraction or managed export, set `expected_files` to the exact paths before adding `dest`. "
            "An incomplete block or manifest mismatch prevents all writes even with `allow_partial=true`. "
            "Use `expected_sha256` with `extract_files` to check bytes by output path.",
            "",
            "Use `@input fixtures/a.txt` alone inside a FILE block. "
            "Base64 blocks copy any attachment's original bytes. "
            "For a completed answer, combine `save_to` and `extract_files` to save both. "
            "Check `newer_pending` before using an unpinned read.",
            "",
            "If close reports `uncertain_members`, work remains active. Collect results with `worker_wait`. "
            "Once closing starts, the bridge blocks new sends and drops queued turns. "
            "Repeat `worker_close` in the same session for the cleanup receipt. "
            "To discard unread results, set `discard_unread=true`.",
            "",
            "`unknown` means evidence is missing. `ambiguous` means the bridge cannot identify the fork safely. "
            "Check `worker_list.fork_cleanup` for bounded background lookups after close. "
            "To stop a lookup use `worker_close` with its name, `expected_generation_id` and "
            "`clear_fork_cleanup=true`. "
            "With `fork_final=true`, review the warning before repeating work. Otherwise follow `retry_advice`.",
            "",
            "`save_to` writes the whole answer unless you supply a positive `offset` or a `limit`. "
            "Check `save_scope: page_only` and `capped_at`. When `eof` is false, continue at `next_offset`.",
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
            "files. Export with `worker_result(name='review',export_artifacts=true)` before close. Restore with "
            "`files` on a fresh worker. Use `setsid` with redirected streams for background jobs. "
            "Queued work can release a container and lose all unexported state.",
        ]
    )


def input_limit_rows() -> list[str]:
    """The manual and the skill use the same per-kind limits as bridge_capabilities."""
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

    o = OVERHEAD
    return "\n".join(
        [
            "| Setting | Value |",
            "| --- | --- |",
            f"| Running workers | {MAX_RUNNING_WORKERS} for each session. Each assignment counts as one worker. "
            "Completed workers that are still open do not count. |",
            "| Forks | Default 2 across processes per profile. Ranks per session. Estimates need samples. |",
            f"| Assignments | 1 to {MAX_ASSIGNMENTS} for each spawn. Read an assignment with `member_turn=2` "
            "for its second answer. To free a rejected name before respawning, use "
            "`worker_close(name='review', release_rejected=true)`. |",
            f"| Wait | Effective cap is the smaller of {DEFAULT_WAIT_S} s and the configured limit "
            f"(`--max-wait-seconds` accepts 1 to {WAIT_CAP_LIMIT_S}). Call `worker_wait` again for more time. |",
            f"| Result page | {DEFAULT_PAGE_CHARS} characters by default |",
            f"| Turn timeout | `timeout_s` on `worker_spawn` and `worker_send`, 1 to {SPAWN_TIMEOUT_MAX_S} s. Default "
            f"{SPAWN_TIMEOUT_DEFAULT_S}, or {MANAGED_TIMEOUT_DEFAULT_S} for a managed worker. A follow-up without "
            f"`timeout_s` inherits the spawn's. {TURN_CLOCK} Check `partial` after `turn_timeout`. |",
            f"| Queue timeout | Set `queue_timeout_s` from 1 to {SPAWN_TIMEOUT_MAX_S} seconds. "
            f"The default is {QUEUE_TIMEOUT_DEFAULT_S} seconds. Expiry returns `queue_timeout`. "
            "Follow-ups inherit the spawn limit unless you override it. |",
            f"| Context window | Dot accepts {DOTS_CONTEXT_WINDOW_MIN} through the model maximum. "
            "A smaller window leaves too little room for the preamble and triggers `context_window_too_small`. |",
            "| Managed tool output | Read up to about 512 KB at a time. Check larger reads against the file. |",
            *input_limit_rows(),
            "| Overhead | An estimate. Check `overhead_input_tokens.observed` for the range and sample count. "
            "First turns include the prompt. "
            f"One fresh fork used {o['fork_input_tokens']} input tokens on its first turn. "
            f"`overhead_input_tokens.measured` reports `{o['measured']}`. "
            f"That includes about {o['fork_ours_tokens']} for the bridge. "
            f"Managed workers used {o['managed_input_tokens']} input tokens. "
            "Check `usage` and `context` with `worker_result(verbose=true, name='review')`. |",
            "| Managed container | Bridge limit: one container fork per workspace member for the bridge host's OS user "
            "and one draft per owned configuration. "
            "Workspace reservations in `managed-container.json` span profiles. Allow about "
            f"{MANAGED_FIRST_TURN_S} s for startup. Capacity refusals can delay a slot for "
            f"{MANAGED_COOL_DOWN_S} s. Managed assignments queue in order. |",
            "| Machine worker | "
            + MACHINE_RULE.replace("worker_spawn(", "`worker_spawn(").replace("').", "')`.").replace("'", '"')
            + " |",
            f"| Host timeout | Codex defaults to `tool_timeout_sec = {DEFAULT_TOOL_TIMEOUT_SEC}`. "
            "Other hosts set their own limits. Poll asynchronous work with `worker_wait`. "
            "Keep synchronous calls like `env_exec` inside the host timeout or raise it first. |",
        ]
    )


def documented_errors() -> dict[str, str]:
    """Include structured delivery outcomes without changing runtime exception messages."""
    errors = ERROR_CODES.copy()
    errors["dot_worker_limit"] = (
        "Check quota.limits.worker for reset_at and retry_after. Without a reset clock, wait for the probe delay. "
        "Use force=true to try once despite a recorded refusal."
    )
    errors["model_unavailable"] = (
        "Dot refused this model for the account. Choose another model in bridge_capabilities. "
        "refused_since and age_s remain visible for one hour after the latest refusal. "
        "A successful turn on that model clears the observation."
    )
    errors["rpc_unavailable"] = "A required worker method is unavailable. Check the bridge version."
    errors["outputs_incomplete"] = (
        "Check missing_outputs. Follow next_call to repair text blocks or recover managed files before close."
    )
    if "input_upload_failed" in errors:
        errors["input_upload_failed"] = (
            "Check the upload phase and next_call. Retry a rejected follow-up only when the receipt permits it. "
            "Never resend an admitted turn."
        )
    return errors


def _errors_block() -> str:
    rows = ["| Code | Meaning and action |", "| --- | --- |"]
    rows += [f"| `{code}` | {text} |" for code, text in documented_errors().items()]
    rows.append(f"| any other | {UNLISTED_MESSAGE.format(code='code')} |")
    return "\n".join(rows)


def _stamp_block() -> str:
    from .agents import spec_hash

    return (
        f"Tool spec `{spec_hash()}`. `worker_list` and `bridge_capabilities` report the running server's "
        "`server_version` (`<version>+<spec>`). Compare this stamp with the suffix. The server checks only "
        "its checkout copy for the advisory.\n\nAfter a server change, reconnect the MCP server. "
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
    for path in paths or [_skill_path()]:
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
    path = Path(args[args.index("--path") + 1]) if "--path" in args else _skill_path()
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
