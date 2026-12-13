# `dot_bridge`

Multi-profile bridge connecting local Codex sessions, cloud Codex sessions, and external harnesses with ChatGPT Dots and isolated `aeon_child` subagents.

It runs inside a frozen `uv` environment with a managed CPython interpreter. Every command supports `--json` for structured machine output.

---

## Architecture

`dot_bridge` speaks two backend planes and exposes five interfaces from one package.

| Plane | Backend protocol | Purpose |
| --- | --- | --- |
| Plane 1 | `https://chatgpt.com/backend-api` and `/celsius/ws/user` | Persistent Dot rooms, memory, files, reactions, read receipts, elicitations, computers, automations, and runtime controls |
| Plane 2 | `https://codex-cloud-backend.chatgpt.com/grpc` (`aeon_child`) | Parallel, isolated subagent turns with NDJSON streaming and `dynamicTools` callbacks |

| Interface | Command | Purpose |
| --- | --- | --- |
| Stdio MCP server | `dot_bridge mcp` | Primary integration for local Codex and ChatGPT desktop sessions |
| Operator CLI | `dot_bridge list`, `send`, `read`, `delegate`, `doctor` | Direct terminal operation and automation scripts |
| Local event relay | `dot_bridge watch` | Zero-port WebSocket watcher with optional local thread routing |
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

To place launcher shims inside `~/bin` without editing `PATH`, run the `install` subcommand.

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

Credentials load fresh from `$CODEX_HOME/auth.json` on every request so external token rotations take effect immediately.

On expiry or HTTP 401, `dot_bridge` coordinates refreshes with `dot_bridge_refresh.lock` and prefers `codex app-server` (`account/read`). Direct OAuth refresh behind `auth.lock` runs only when `--allow-direct-refresh` is set.

Run `doctor` to inspect profile resolution, JWT claims, MCP configuration, and optional live reachability without printing any secrets.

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
.\dot_bridge.ps1 delegate "Review the parser edge cases" --mode subagent
.\dot_bridge.ps1 delegate "Check linked devices" --mode room --dot Intern
```

Subagent mode runs on `aeon_child` with read-only sandbox and on-request approval defaults. Room mode serializes turns per room to prevent shared-thread deadlocks.

Delegation enforces a depth limit of 1, at most 4 active delegations, self-delegation cycle checks, and cascade cancellation on `notifications/cancelled` or `session/cancel`.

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

On `serve`, file tools and destructive MCP tools stay off by default unless `--allowed-file-root` or `--enable-destructive-tools` is passed.

The server enforces a `Host` allowlist, rejects browser `Origin` and `Transfer-Encoding` headers, caps request bodies at 1 MiB, bounds concurrency, and rate-limits requests.

| Route | Behavior |
| --- | --- |
| `POST /mcp` | Streamable-HTTP MCP JSON-RPC endpoint sharing the stdio dispatcher |
| `GET /v1/models` | Lists Plane 2 Codex Cloud models and Plane 1 `dot:NAME` targets |
| `POST /v1/chat/completions` | Chat completions JSON and SSE streaming (`dot:NAME` routes to Plane 1) |
| `POST /v1/responses` | OpenAI Responses API JSON and full SSE event stream |

### Opt-In ACP Adapter

```powershell
.\dot_bridge.ps1 acp --mode subagent
```

The ACP stdio server handles `initialize`, `session/new`, `session/prompt`, and `session/cancel`, streaming `session/update` chunks directly from Plane 2 or Plane 1.

---

## MCP Tool Surface

`dot_bridge mcp` exposes 25 annotated tools returning both `text` and `structuredContent`.

| Group | Tools |
| --- | --- |
| Messaging | `dot_list`, `dot_send`, `dot_read`, `dot_react`, `dot_mark_read`, `dot_upload_file`, `dot_download_file` |
| Elicitations | `dot_elicitation_get`, `dot_elicitation_respond` |
| Orchestration | `dot_threads`, `dot_start_thread`, `dot_computers`, `dot_computer_action`, `dot_environment_status`, `dot_environment_action`, `dot_runtime_action`, `dot_automations`, `dot_automation_action`, `dot_activity`, `dot_plugins`, `dot_usage`, `dot_models` |
| Delegation | `dot_delegate`, `dot_delegate_status`, `dot_delegate_cancel` |

---

## Testing

The offline test suite blocks all non-loopback sockets and DNS lookups so accidental network calls fail immediately.

```powershell
cd scripts/dot_bridge
uv run --frozen --no-sync pytest -q -p no:cacheprovider
uv run --frozen --no-sync ruff check src tests
```

---

## Known Limits

- ChatGPT `/tbo`, `/messaging`, `/celsius/ws/user`, and Codex Cloud `/grpc` endpoints are undocumented and can change without notice.
- Plane 2 `aeon_child` turns require an account with Codex Cloud access and default to `SANDBOX_MODE_READ_ONLY` unless explicitly overridden.
- Remote Cloud Codex access to `/mcp` requires placing a TLS tunnel in front of `dot_bridge serve` and supplying `--allowed-host`.
