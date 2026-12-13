# `dot_bridge`

Multi-profile bridge connecting local Codex sessions, cloud Codex sessions, and external harnesses with ChatGPT Dots and isolated `aeon_child` subagents.

It runs inside a frozen `uv` environment with a managed CPython interpreter. Every command supports `--json` for structured machine output.

---

## Architecture

`dot_bridge` speaks three planes and exposes six interfaces from one package.

| Plane | Backend protocol | Purpose |
| --- | --- | --- |
| Plane 1 | `https://chatgpt.com/backend-api` and `/celsius/ws/user` | Persistent Dot rooms, memory, files, reactions, read receipts, elicitations, computers, automations, quota endpoints, and runtime controls |
| Plane 2 | `https://codex-cloud-backend.chatgpt.com/grpc` (`aeon_child`) | Parallel isolated subagent turns, multi-project persistent threads, NDJSON streaming, and `dynamicTools` callbacks |
| Plane 3 | Local loopback `codex exec-server` WebSocket | Passive command and filesystem audit recorder plus optional read-only and command-deny guardrails |

| Interface | Command | Purpose |
| --- | --- | --- |
| Stdio MCP server | `dot_bridge mcp` | Primary integration for local Codex and ChatGPT desktop sessions |
| Operator CLI | `dot_bridge list`, `send`, `read`, `delegate`, `project`, `exec`, `analytics`, `quota`, `doctor` | Direct terminal operation and automation scripts |
| Local event relay | `dot_bridge watch` | Zero-port WebSocket watcher with optional local thread routing |
| Local executor wrapper | `dot_bridge exec`, `dot_executor` | Stock `codex exec-server` loopback proxy, recorder, activity inspector, and process killer |
| HTTP gateway | `dot_bridge serve` | Opt-in Streamable-HTTP `/mcp` plus OpenAI-compatible `/v1/chat/completions` and `/v1/responses` |
| ACP stdio adapter | `dot_bridge acp` | Agent Client Protocol JSON-RPC adapter backed directly by Plane 1 or Plane 2 |

---

## Install

`dot_bridge` requires [uv](https://docs.astral.sh/uv/). Launchers sync the locked environment automatically on first use.

```powershell
cd scripts/dot_bridge
.\dot_bridge.ps1 version
```

```bash
cd scripts/dot_bridge
./dot_bridge version
```

To place `dot_bridge` and `dot_executor` launcher shims inside `~/bin` without editing `PATH`, run `install`.

```powershell
.\dot_bridge.ps1 install
```

To register `[mcp_servers.dot_bridge]` in Codex `config.toml` across all discovered `cg_profile` accounts, run `install-mcp`.

```powershell
.\dot_bridge.ps1 install-mcp --all-profiles
```

Each entry writes an explicit `--codex-home` argument, sets `env_vars = ["CODEX_HOME"]`, and raises `tool_timeout_sec` to `300`. A timestamped backup precedes every write.

---

## Profile Isolation and Authentication

`dot_bridge` reads profile definitions from `CG_PROFILES_CONFIG` or `~/.cg_profiles.json` alongside the default `~/.codex` home.

Resolution order follows four strict steps.

1. Use `--codex-home` when provided, and fail if that directory does not exist.
2. Use `--profile` when provided, resolving names and aliases from `~/.cg_profiles.json`.
3. Use the `CODEX_HOME` environment variable when set, and fail if missing.
4. Fall back to `~/.codex` only when no explicit target was requested.

⛔ **Cross-profile access stays locked off by default.** An MCP server or HTTP gateway bound to one profile refuses other profiles unless `--allow-cross-profile` is set.

Credentials load fresh from `$CODEX_HOME/auth.json` on every request so external token rotations take effect immediately. Proactive refresh triggers 300 seconds before token expiry.

On expiry or HTTP 401, `dot_bridge` coordinates refreshes with `dot_bridge_refresh.lock` and prefers `codex app-server` (`account/read`). Direct OAuth refresh behind `auth.lock` runs only when `--allow-direct-refresh` is set.

HTTP clients negotiate HTTP/2 when `h2` is available. Clients also detect local CLI versions, Windows Desktop versions, and IANA time zones dynamically.

Run `doctor` to inspect profile resolution, JWT claims, `plan_active_until`, runtime diagnostics, MCP configuration, and safety advisories without printing secrets.

```powershell
.\dot_bridge.ps1 doctor --json
```

---

## Usage Examples

### Messaging and Files (Plane 1)

```powershell
.\dot_bridge.ps1 list --json
.\dot_bridge.ps1 send "Summarize the latest build report" --dot Intern
.\dot_bridge.ps1 read --dot Intern --after MSG_ID --wait 60
.\dot_bridge.ps1 upload report.txt --dot Intern
.\dot_bridge.ps1 download FILE_ID out.txt --dot Intern
```

`dot_read` normalizes user messages, assistant `raw_messages[]` plus top-level `attachments[]`, and system messages while filtering `message_error` entries. Waiting prefers `/celsius/ws/user` WebSocket push and falls back to jittered polling when push drops.

### Subagent Delegation (Plane 2 and Plane 1)

```powershell
.\dot_bridge.ps1 delegate "Review the parser edge cases" --mode subagent --effort high --context-window 872000
.\dot_bridge.ps1 delegate "Check linked devices" --mode room --dot Intern
```

Subagent mode runs on `aeon_child` with read-only sandbox and on-request approval defaults. Room mode serializes turns per room to prevent shared-thread deadlocks.

Delegation enforces a depth limit of 1, up to 8 active slots (`DOT_BRIDGE_MAX_CONCURRENT`), bounded FIFO queuing, cycle checks, and cascade cancellation.

### Multi-Project Isolated Sessions

```powershell
.\dot_bridge.ps1 project run alpha "Audit parser boundaries" --effort high --context-window 872000
.\dot_bridge.ps1 project fanout --tasks-json '[{"project_id":"alpha","prompt":"Check A"},{"project_id":"beta","prompt":"Check B"}]'
.\dot_bridge.ps1 project list --json
.\dot_bridge.ps1 project status alpha --json
.\dot_bridge.ps1 project reset alpha
.\dot_bridge.ps1 project archive alpha --remove
.\dot_bridge.ps1 project gc --max-age-hours 168
```

Each project binds to its own non-ephemeral Plane 2 thread stored under `$CODEX_HOME/.dot_bridge/sessions.json`. Attach streams filter strictly by `threadId` and `turnId` to prevent cross-project leakage.

Turns on the same project serialize through a per-project lock while distinct projects execute in parallel. Stale or archived remote threads recreate automatically on `ThreadNotFoundError`.

Quota failover stays fail-closed by default. Callers can opt into `--fallback-plane room` or `--allow-cross-profile` when Codex Cloud quota is exhausted.

### Context Windows, Effort, and Models

```powershell
.\dot_bridge.ps1 models --json
.\dot_bridge.ps1 models --include-hidden --json
```

`models` merges `DiscoveryService/ListModels` capabilities with `/wham/models` context limits so every model reports both its default window and its extended ceiling.

- Plane 2 turns default to each model's highest offered `max_context_window` dynamically (for example `872,000` tokens) and default `effort="medium"`.
- To opt out to a model's standard window, pass `--context-window default` (or set `DOT_BRIDGE_CONTEXT_WINDOW=default`).
- Standard windows are `500,000` tokens on `gpt-6.2-sol`, `gpt-6.1-terra`, and `gpt-6.1-sol`. They are `272,000` tokens on `gpt-6.3-astra`, `gpt-6.2-astra`, `gpt-6-astra`, `gpt-6-sol`, `gpt-6-luna`, and `gpt-5.6-luna`.
- The server enforces a 95% effective ceiling on the requested window: `828,400` tokens for `872,000`, `475,000` for `500,000`, and `258,400` for `272,000`.
- Supported reasoning efforts span `low`, `medium`, `high`, `xhigh`, `max`, and `ultra`, with `persistent` also offered on `gpt-6.3-astra`. Pass `--service-tier priority` (or `fast`) when supported.

### Local Executor Recorder and Guardrails (Plane 3)

```powershell
.\dot_bridge.ps1 exec wrap --print-wiring
.\dot_bridge.ps1 exec proxy --listen-port 18427 --upstream ws://127.0.0.1:18428 --read-only-fs
.\dot_bridge.ps1 exec watch
.\dot_bridge.ps1 exec agents --json
.\dot_bridge.ps1 exec activity --limit 50 --json
.\dot_bridge.ps1 exec output CMD_ID --json
.\dot_bridge.ps1 exec kill --dry-run
```

`dot_bridge exec` (alias `exec-recorder`) interposes a loopback WebSocket recorder between stock `codex exec-server forward` and `codex exec-server --listen`. It adds zero custom OpenAI network traffic and logs redacted events into `$CODEX_HOME/.dot_bridge/exec-events-*.jsonl`.

- `dot_executor` (installed in `~/bin`) wraps `dot_bridge exec wrap --` for Desktop integration through `CODEX_TPP_LOCAL_EXECUTOR_CLI_PATH`.
- `exec proxy` binds to loopback only, rejects browser `Origin` headers with HTTP 403, and checks JSON-RPC batch arrays and binary frames.
- `--read-only-fs` enforces an explicit read-only `fs/*` allowlist, and `--deny-cmd-regex` blocks matching shell commands before execution.

### Quota Architecture and Zero-PII Analytics

```powershell
.\dot_bridge.ps1 quota --history --breakdown --flags --json
.\dot_bridge.ps1 usage --history --breakdown --credits --json
.\dot_bridge.ps1 analytics --since 7d --group-by project --json
```

No separate `/tbo/usage` or `/tbo/quota` endpoint exists in the backend. Plane 1 Dot rooms use a separate quota pool from Plane 2 Codex Cloud (`aeon_child`). Hidden Dot limits surface reactively via `message_metadata.server_notice` (`orbit_daily_limit` or `orbit_subagent_throughput_limit`) and `calpico-room-live-state.is_throttled`.

`quota` and `usage` read Plane 2 limits and historical consumption from `DiscoveryService/ReadAccountRateLimits`, `/wham/usage`, `/wham/usage/plan_limit_history`, `/wham/usage/daily-workspace-user-token-usage-breakdown`, `/wham/rate-limit-reset-credits`, and `/accounts/check/v5`, alongside observed Plane 1 throttle notices.

`analytics` (alias `stats`) summarizes `$CODEX_HOME/.dot_bridge/analytics.jsonl` by tokens, cache hit rate, context utilization, and p95 latency across both planes. Neither `sessions.json` nor `analytics.jsonl` ever stores prompts, replies, emails, or tokens.

### Local Watcher and Thread Relay

```powershell
.\dot_bridge.ps1 watch --dot Intern --route-to-thread THREAD_ID --json
```

`watch` opens zero listening ports, reconnects with backoff on drops, and emits periodic liveness heartbeats during quiet intervals. Routed replies deliver through `codex app-server` `turn/steer` over stdin with `.exe`-only `codex queue` fallback.

### Opt-In HTTP Gateway

```powershell
.\dot_bridge.ps1 serve --host 127.0.0.1 --port 18426 --token-file tokens.txt
```

The HTTP gateway binds strictly to `127.0.0.1:18426` by default and refuses to start without bearer tokens. Tokens compare as SHA-256 digests in constant time, and `PROFILE=TOKEN` pins a token to one profile.

On `serve`, file tools and destructive MCP tools stay off by default unless `--allowed-file-root` or `--enable-destructive-tools` is passed. Destructive gated tools are `dot_elicitation_respond`, `dot_computer_action`, `dot_environment_action`, `dot_automation_action`, `dot_project_reset`, `dot_project_archive`, and `dot_exec_kill`.

The server enforces a `Host` allowlist, rejects browser `Origin` and `Transfer-Encoding` headers, caps request bodies at 1 MiB, bounds concurrency, and rate-limits requests. Errors return redacted `{"error": {"message", "type", "code"}}` objects with `X-Request-Id` and `X-Should-Retry: false` on terminal refusals. SSE routes emit `: keep-alive` comments and cancel turns on client disconnect.

| Route | Behavior |
| --- | --- |
| `GET /healthz` | Unauthenticated liveness probe returning `{"status": "ok"}` |
| `POST /mcp` | Streamable-HTTP MCP JSON-RPC endpoint sharing the stdio dispatcher |
| `GET /v1/models` | Lists unified Plane 2 models with context windows plus Plane 1 `dot:NAME` targets |
| `GET /v1/analytics` | Returns zero-PII local analytics rollups and optional server history |
| `GET /v1/quota` | Returns unified Plane 2 and Plane 1 quota status |
| `GET /v1/projects` | Lists isolated project sessions for the bound profile |
| `GET /v1/projects/PROJECT_ID` | Returns session metadata and local analytics for one project |
| `POST /v1/projects/fanout` | Runs isolated multi-project turns in parallel |
| `POST /v1/projects/PROJECT_ID/turns` | Runs one persistent isolated turn for a project |
| `POST /v1/chat/completions` | Chat completions JSON and SSE streaming (`dot:NAME` routes to Plane 1) |
| `POST /v1/responses` | OpenAI Responses API JSON and full SSE event stream |

### Opt-In ACP Adapter

```powershell
.\dot_bridge.ps1 acp --mode subagent --effort high --context-window 872000
```

The ACP stdio server handles `initialize`, `session/new`, `session/prompt`, and `session/cancel`, streaming `session/update` chunks directly from Plane 2 or Plane 1.

---

## MCP Tool Surface

`dot_bridge mcp` exposes 38 core annotated tools returning both `text` and `structuredContent`.

| Group | Tools |
| --- | --- |
| Messaging | `dot_list`, `dot_send`, `dot_read`, `dot_react`, `dot_mark_read`, `dot_upload_file`, `dot_download_file` |
| Elicitations | `dot_elicitation_get`, `dot_elicitation_respond` |
| Orchestration | `dot_threads`, `dot_start_thread`, `dot_computers`, `dot_computer_action`, `dot_environment_status`, `dot_environment_action`, `dot_runtime_action`, `dot_automations`, `dot_automation_action`, `dot_activity`, `dot_plugins`, `dot_usage`, `dot_models`, `dot_quota`, `dot_analytics` |
| Projects | `dot_project_run`, `dot_project_fanout`, `dot_project_list`, `dot_project_status`, `dot_project_reset`, `dot_project_archive` |
| Delegation | `dot_delegate`, `dot_delegate_status`, `dot_delegate_wait_any`, `dot_delegate_cancel` |
| Local Executor | `dot_exec_agents`, `dot_exec_activity`, `dot_exec_command_output`, `dot_exec_kill` |

One more stdio-only `dot_supervise` tool activates only when `DOT_BRIDGE_WORKSPACE_ROOT` points to an existing absolute workspace directory. Sandboxed workspace commands inside Podman containers opt in via `DOT_BRIDGE_PODMAN=1`.

---

## Testing

The offline test suite (417 tests, with POSIX-only symlink/FIFO/chmod cases skipped on Windows) blocks all non-loopback sockets and DNS lookups.

```powershell
cd scripts/dot_bridge
uv run --frozen --no-sync pytest -q -p no:cacheprovider
uv run --frozen --no-sync ruff check --no-cache src tests
```

---

## Known Limits

- ChatGPT `/tbo`, `/messaging`, `/celsius/ws/user`, and Codex Cloud `/grpc` endpoints are undocumented and can change without notice.
- Plane 2 `aeon_child` turns require an account with Codex Cloud access and default to `SANDBOX_MODE_READ_ONLY` unless explicitly overridden.
- Remote Cloud Codex access to `/mcp` requires placing a TLS tunnel in front of `dot_bridge serve` and supplying `--allowed-host`.
