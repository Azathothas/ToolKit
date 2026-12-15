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
# A managed tool loop runs much longer than a text answer (QA round 3: slow turns died at 240 s).
MANAGED_TIMEOUT_DEFAULT_S = 900
SPAWN_TIMEOUT_MAX_S = 1800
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

# --- measured overhead (input tokens per worker turn; see README "Overhead") ---

# Measured 2026-12-14 on fresh forks (gpt-6.3-astra, low; .tmp/t57/fixF/overhead_probe.log). A one-line
# prompt costs 33821 input tokens on turn 1 (16512 cached) and 33838 on turn 2 (33792 cached). The bridge's own
# part is the developer instructions (~700 characters, ~180 tokens) and the prompt; no dynamic tools. The rest
# is the forked Dot worker thread itself (persona, built-in tools, the one inherited turn). Turning off apps,
# skill instructions and web search through UpdateConfig did not shrink it (34074) and reset the cache for
# that turn; ReadTurnInputUsage, which would itemise it, is unavailable for this account.
OVERHEAD = {
    "fork_input_tokens": 33842,
    "fork_cached_first_turn": 16512,
    "fork_cached_follow_up": 33792,
    "fork_ours_tokens": 180,
    "managed_input_tokens": "35000 to 60000",
}

# --- managed containers ---

# Seconds after a close before the platform admits a new container. QA round 3: refused at 116-124 s,
# worked at 276 s; the bridge learns from each refusal and success (worker_plane cool-down record).
MANAGED_COOL_DOWN_DEFAULT_S = 180
MANAGED_COOL_DOWN_S = "120 to 300"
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
    "dot_worker_limit": "Dot quota refused this turn. The Dot reset time is unknown. Retry later on Dot credits. "
    "agent_capabilities reset windows apply only to Codex credits.",
    "inputs_not_ready": "Wait for inputs_ready=true in agent_list before running a command.",
    # arguments and names
    "validation_error": "An argument is invalid; the message names it and lists the valid values.",
    "edge_blocked": "Upstream edge challenge. Check egress, VPN and client version before retrying.",
    "forbidden": "Access denied. Check permissions and workspace sharing.",
    "account_restricted": "Check plan, subscription and regional eligibility.",
    "unsupported_effort": "That effort is not offered; agent_capabilities lists the valid efforts per model.",
    "unsupported_service_tier": "Dot routes cannot confirm Fast. Omit service_tier or use default.",
    "name_in_use": "That name is taken by a worker or an assignment. Pick another name, or agent_adopt it.",
    "unknown_id": "No worker has that name. Check agent_list.",
    "not_owner": "Another session owns this worker. Only the owner controls it; agent_adopt after it exits.",
    "closed": "This MCP session is shutting down.",
    "busy": "Too many workers are running in this session, or a follow-up is already queued. Wait for a "
    "completion with agent_wait, then retry.",
    "destructive_tool_disabled": "This server was started without destructive tools.",
    "input_file_refused": "An input file is outside the result root, a link, missing, binary for a worker "
    "without a container, or over the size or count cap. The message says which.",
    "file_output_disabled": "save_to requires serve --mcp-result-root DIR. Use extract_files for client-side files.",
    "result_file_refused": "Check the path, existing files, FILE markers and extraction limits.",
    # cloud containers
    "cloud_env_busy": "The account's one cloud container is in use (another managed worker is open, or one "
    "closed moments ago). Close the other managed worker with agent_close and retry after retry_after_s seconds.",
    "cloud_env_expired": "The worker's cloud container lease expired; it cannot be revived. Close this worker "
    "and spawn again.",
    "cloud_env_connecting": "The cloud environment is connecting. Retry in 5 seconds.",
    "cloud_env_config_error": "Run `dot_bridge cloudenv verify`. For stale content run `dot_bridge cloudenv update`.",
    "environment_unsupported": "That environment is not available to workers. Use environment=managed or none.",
    "network_isolation_unsupported": "The offline config could not be verified. The worker did not start.",
    "input_upload_failed": "The input files could not be written into the container. Close and spawn again.",
    # worker lifecycle
    "worker_unavailable": "No Dot worker could be forked. Tell the user; do not switch backend silently.",
    "worker_lost": "The worker's thread is gone and its history cannot continue. Close and spawn again.",
    "worker_released": "The worker was released while the turn started. Spawn again.",
    "worker_failed": "The worker failed without a typed reason. Check agent_list and retry once.",
    "thread_not_found": "The worker's remote thread is gone. Close this worker and spawn again.",
    "cleanup_pending": "The archive was not confirmed. Repeat agent_close.",
    "invalid_registry": "A local worker record is unreadable. It is kept for recovery; use another name.",
    "registry_unavailable": "The local worker registry could not be written. Retry shortly.",
    "registry_busy": "Another process holds the worker registry. Retry shortly.",
    "execution_deadline": "The turn ran past the spawn timeout and was stopped. Raise timeout_s (at most "
    f"{SPAWN_TIMEOUT_MAX_S} s) or split the task.",
    "request_key_conflict": "Check the original request. Use a fresh key for a changed submission.",
    "stream_lost": "The worker's final answer could not be verified. If partial is true, use save_to for the draft.",
    "turn_timeout": "The turn ran past its timeout and was stopped. Check partial for available text. Follow "
    f"up, or pass a longer timeout_s (at most {SPAWN_TIMEOUT_MAX_S} s) to agent_send or agent_spawn.",
    "context_window_too_small": f"That context_window leaves no room above the worker's preamble. Use at least "
    f"{DOTS_CONTEXT_WINDOW_MIN}.",
    "cancelled": "The turn was cancelled (interrupt or close).",
    # service
    "auth_error": "Authentication failed. Run `dot_bridge doctor` and sign in again.",
    "reauth_required": "The sign-in expired. Run `dot_bridge doctor` and sign in again.",
    "update_config_unavailable": "The server refused the worker configuration (UpdateConfig). Retry; report "
    "it if it repeats.",
    "rpc_unavailable": "The server no longer offers a method the worker needs. The bridge may need an update.",
    "admission_refused": "The server refused to start the turn. Retry shortly.",
    "backend_error": "The Dot backend returned an error. Retry once; run `dot_bridge doctor` if it repeats.",
    "asb_rpc_error": "The worker service returned an error (for example a model the server rejects). Retry "
    "once; run `dot_bridge doctor` if it repeats.",
    "timeout_error": "The server did not answer in time. Retry.",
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
        "not_owner",
        "input_file_refused",
        "result_file_refused",
        "network_isolation_unsupported",
        "input_upload_failed",
        "turn_timeout",
        "context_window_too_small",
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


def spawn_description() -> str:
    return (
        "Start work on Dot credits by default. Collect with agent_wait. "
        f"Up to {MAX_ASSIGNMENTS} assignments. Managed workers share one container slot."
    )


SEND_DESCRIPTION = (
    "Follow up by assignment or whole batch. Turn numbers are batch-wide. interrupt=true replaces queued work."
)
LIST_DESCRIPTION = "Roster and unread turns. compact=true omits previews."


WAIT_PREVIEW_CHARS = 160
WAIT_TEXT_DESCRIPTION = f"false returns sizes and first line (max {WAIT_PREVIEW_CHARS} chars)."


def wait_description() -> str:
    return (
        "Collect helpers as they finish. Batch and member waits share a session cursor per completion_id. "
        f"all=true waits for all or timeout ({DEFAULT_WAIT_S} s default cap). Check pending. "
        "HTTP SSE: _meta.progressToken."
    )


FILE_EXAMPLE = " Ask for plain blocks like:\n=== FILE: hello.py ===\nprint(1)\n=== END FILE ==="
RESULT_DESCRIPTION = (
    "save_to writes full text (including partial timeout output), or a page with offset or limit. "
    "extract_files writes entire closed blocks with hashes and source spans." + FILE_EXAMPLE
)
REMOTE_RESULT_DESCRIPTION = (
    "Page an answer. extract_files requires closed blocks, ignores the page limit and returns "
    "path, content, source_span, sha256 and bytes "
    "(1 MiB total) for client writes. "
    "dest prefixes paths. save_to needs --mcp-result-root (file_output_disabled)." + FILE_EXAMPLE
)
ADOPT_DESCRIPTION = "Adopt after the owner exits."
CLOSE_DESCRIPTION = "Stop and archive. Check remote_archive and container."
CAPABILITIES_DESCRIPTION = (
    "Credits, models, efforts, limits, fork sources and seeding, cloud configs and managed slot. "
    "Null means unknown during refresh. Server effort overrides the catalog default. Reset windows are Codex-only."
)


# --- server instructions ---


def server_instructions(
    *, allow_codex_credits: bool, max_wait: int, page_chars: int, remote_files: bool = False
) -> str:
    codex = (
        "this server was started with --allow-codex-credits, so backend=codex is available when the user asks "
        "for Codex credits. "
        if allow_codex_credits
        else "backend=codex is disabled without --allow-codex-credits. See agent_capabilities for opt-in. "
    )
    files = (
        "Send files=[{path, content}]. Use extract_files for files to write locally. "
        "Path inputs and save_to need serve --mcp-result-root DIR."
        if remote_files
        else "Check agent_capabilities for file roots before writing."
    )
    return (
        INDEX + "\nDot credits are the default. " + codex + "Check route, fallback and confirmed settings. "
        f"Run at most {MAX_RUNNING_WORKERS} workers. Repeat agent_wait (cap {max_wait} s) until done. "
        f"Use agent_result beyond {page_chars} characters. Close workers with agent_close. " + files
    )


# --- capabilities ---


def limits(*, max_wait: int, page_chars: int, max_window: int = CONTEXT_WINDOW_FALLBACK) -> dict:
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
            "managed_file_bytes": MAX_INPUT_FILE_BYTES,
            "managed_total_bytes": MAX_INPUT_TOTAL_BYTES,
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
            "Both backends take the same arguments (`prompt`, `assignments`, `model`, `effort`, `context_window`, "
            "`files`, `timeout_s`) and return the same result shape, `error_code` set and paging. Only `backend` "
            "changes. `environment`, `allow_writes`, `network` and `tailnet` are `dots` only; `workspace` and "
            "`service_tier` are `codex` only. HTTP workspace reads are confined to `--allowed-file-root`.",
            "Dot routes cannot confirm Fast. HTTP rejects nondefault tiers with 400 `unsupported_service_tier`.",
            "",
            f"Defaults: model `{DEFAULT_MODEL}`; omitted `effort` uses server default, then catalog default, else "
            f"`{FALLBACK_EFFORT}`. Each Dot worker defaults to its model's catalog maximum window "
            f'({CONTEXT_WINDOW_FALLBACK} if unknown). Pass `context_window="default"` for the standard window. '
            "An unknown model or effort is refused at spawn with the valid values.",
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
            "Changes or unverifiable old keys return `request_key_conflict`. Keys survive adoption and expire "
            "when close removes the worker. Reusing its name then starts a new `generation_id`.",
            "",
            "Waits in one session consume each helper completion once, across member, batch and global selectors. "
            "Early results appear by helper. A fully unread finished turn can arrive as one aggregate with "
            "`completion_id` on each assignment. All views share `turn_id`. Use `agent_result` for repeat reads.",
            "",
            "`save_to` writes the whole answer unless you supply `offset` or `limit`, which selects one page. "
            "Use `next_offset` for continuation and check `capped_at`. Timeout text can be saved when "
            "`partial: true`. Extraction requires complete blocks and preserves everything between marker lines, "
            "including blank lines and fences. Each `source_span` names the source worker with zero-based "
            "Unicode character offsets `start` (inclusive) and `end` (exclusive) in that worker's answer.",
            "",
            "Over HTTP without `serve --mcp-result-root DIR`, `extract_files=true` returns `files` with "
            "`path`, `content`, `sha256` and `bytes` (1 MiB total). Write them locally after checking paths. "
            'Send UTF-8 files as `files=[{"path":"a.txt","content":"hello"}]` even without a root. '
            "`save_to` and path inputs require a server root. With a root, writes happen on the server.",
        ]
    )


def _limits_block() -> str:
    o = OVERHEAD
    return "\n".join(
        [
            "| Setting | Value |",
            "| --- | --- |",
            f"| Running workers | {MAX_RUNNING_WORKERS} for each session. Each assignment is one worker; "
            "completed workers that are still open do not count. |",
            f"| Assignments | 1 to {MAX_ASSIGNMENTS} for each spawn |",
            f"| Wait | Effective cap is the smaller of {DEFAULT_WAIT_S} s and the configured limit "
            f"(`--max-wait-seconds` accepts 1 to {WAIT_CAP_LIMIT_S}). Check `capped_at_s`. |",
            f"| Result page | {DEFAULT_PAGE_CHARS} characters by default |",
            f"| Turn timeout | `timeout_s` on `agent_spawn` and `agent_send`, 1 to {SPAWN_TIMEOUT_MAX_S} s. Default "
            f"{SPAWN_TIMEOUT_DEFAULT_S}, or {MANAGED_TIMEOUT_DEFAULT_S} for a managed worker; a follow-up without "
            "`timeout_s` inherits the spawn's. Timeouts report `turn_timeout`. Check `partial` for output. |",
            f"| Context window | {DOTS_CONTEXT_WINDOW_MIN} to the model's maximum for `dots` (the preamble alone "
            f"is about {OVERHEAD['fork_input_tokens']} tokens); smaller is refused with "
            "`context_window_too_small`. |",
            f"| Managed tool output | Server-side: {TOOL_OUTPUT_NOTE}. The preamble tells the worker to read in "
            "chunks under 4 KB and never claim unseen text. |",
            f"| Input files | {MAX_INPUT_FILES} per call; managed: {MAX_INPUT_FILE_BYTES // (1024 * 1024)} MiB "
            f"each, {MAX_INPUT_TOTAL_BYTES // (1024 * 1024)} MiB in all; inlined (no container): text only, "
            f"{MAX_INLINE_TOTAL_BYTES // 1024} KiB in all |",
            f"| Overhead | About {o['fork_input_tokens']} input tokens per forked worker turn, nearly all "
            f"inherited from the Dot's worker thread (the bridge adds about {o['fork_ours_tokens']}); about "
            f"{o['fork_cached_first_turn']} of them are cached on a first turn and {o['fork_cached_follow_up']} on a "
            f"follow-up. {o['managed_input_tokens']} on a managed one. Batch small questions into one prompt, and "
            "prefer follow-ups on one worker to many fresh workers. |",
            f"| Managed container | One per account, held through a lock file in the profile "
            "(`$CODEX_HOME/.dot_bridge/managed-container.json`) across every MCP server process. First turn "
            f"{MANAGED_FIRST_TURN_S} s while it provisions; the platform frees the slot {MANAGED_COOL_DOWN_S} s "
            "after a close. Managed assignments queue in order. The server waits for the slot and retries. |",
            "| Host timeout | Codex installs `tool_timeout_sec = 300`; Claude Code uses its own MCP tool timeout. "
            "Every tool returns well inside both. |",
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
