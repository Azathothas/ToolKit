---
name: dot-bridge-remote
description: "Install, update or distribute the bridge. Connect Codex or Claude Code, wire a provider or remote HTTP MCP tunnel and verify client copies."
---
<!-- bridge-sha256: PinnedSha256=196b8122531aa470361782ce35673c9e5cbd5a0c2ae7985ad60e732da8f9a8c1 -->

# dot-bridge-remote

Read this index before choosing a tool. Check tools/list and agent_capabilities when offered. Verify profile, route, fallback, credits, model, effort and file roots. Run operator commands on the gateway host. Workers use their own shell.
- dot-bridge: Delegation, agent_spawn and media. Check progress, needs_input, steering, recovery and close.
- dot-bridge-operator: Gateway, Messages, pools, hedging and echo. Fleet, rooms, logs, doctor and usage.
- dot-bridge-cloud: Managed slots, env start, transfers, cloudenv. Use tailnet status, join, ssh, scp, leave and reap.
- dot-bridge-remote: Installation, Claude Code, HTTP MCP over SSH. Check remote transfers and mcp-probe.
- cg-profile: Windows launch, setup, backend selection, shortcuts, validation, seed and restore.

Install the release with `uv tool install --python 3.13 "git+https://github.com/Azathothas/ToolKit@dot-bridge-v0.1.5#subdirectory=scripts/dot_bridge"`. For an upgrade, add `--force` after `install`. For a checkout, run `uv tool install --python 3.13 ./scripts/dot_bridge` from the ToolKit root.

Put the directory from `uv tool dir --bin` first on PATH. Check `dot_bridge version`. Run `dot_bridge post-install --dry-run` for each CLI home. Review the plan. Run `dot_bridge post-install`. Restart running gateways and affected clients.

Use `dot_bridge --help` or `cg_profile help`.

dot_bridge needs Codex CLI 0.177.4 or newer. Check with `codex --version`. Package managers such as winget can lag behind. `dot_bridge post-install` checks the available versions.

- `DOT_BRIDGE_CODEX_BIN` or `DOT_RECORDER_CODEX` pins the binary. An outdated pin stops setup. Update that binary or unset the pin. Run `dot_bridge post-install` again.
- Without a pin, setup reuses the newest compatible binary it finds.
- If no binary exists, setup downloads a private copy without asking.
- If all unpinned copies are old, setup asks before downloading. Use `--yes` to accept. Declining stops setup with `Upgrade declined.` and exit 1.

Setup downloads Codex CLI 0.177.4 from GitHub (`openai/codex`). It verifies the SHA-256 digest. Windows uses `%LOCALAPPDATA%/DotBridge/tools/codex.exe`. Unix uses `~/.local/share/dot-bridge/tools/codex` by default. If you set `XDG_DATA_HOME`, Unix uses `$XDG_DATA_HOME/dot-bridge/tools/codex`.

The default provider display name is "Dot Bridge". Monthly estimates use the API list price for the same tokens. This estimate is for display only. Dot credits pay for Dot work. Dot publishes no balance.

## Distribution and host wiring

If setup exits with code 10, sign in on that host. Repeat `dot_bridge post-install`.
Preview removal with `dot_bridge post-install --uninstall --dry-run`.
Run `dot_bridge post-install --uninstall` for each home.

Exit 6 means document removal is incomplete. Resolve the reported conflict and repeat the preview.
Detach the homes before `uv tool uninstall dot-bridge`.

For Claude Code select the profile and user configuration folder. Project scope writes the project MCP file.
Local scope uses a project entry in the user configuration. Desktop Chat has no file skills.

Use `dot_bridge install-skill --target agents --dry-run` to inspect shared user skills.
Check for local edits before replacement. Reconnect and compare tools/list.

Run `dot_bridge remote-mcp operator@host` to print a plan. Review the host and port.
Follow its preparation, loopback server, transfer and reverse SSH tunnel steps on the operator PC.

Use a trusted host with Python and OpenSSL 1.1.1 or later. Rebuild older forwards for HTTPS.
Set CODEX_CA_CERTIFICATE and SSL_CERT_FILE in the remote client shell to the staged public CA.
Keep private keys on the operator PC. Renew before the one-year certificate expires.

Run the setup block on the remote host. Compare the printed bundle digest and probe the authenticated endpoint.
The server stamp covers the protocol. Repeat the transfer to check current remote bytes.

Keep credentials out of chat. Stop on a digest mismatch.

## Claude Code as a Messages client

Give a clean child ANTHROPIC_BASE_URL without /v1 and ANTHROPIC_API_KEY from private storage.
Pin ANTHROPIC_MODEL to a gateway model or configured alias. Keep credentials out of MCP settings.
Use /v1/messages for images and tool replies. Test the wire offline before sending private content.

## Command reference

Run on the operator host.

Replace sample IDs, folders and filenames before use. Read the selected profile first.

Each example shows a separate task. Check the returned status before continuing. Review writes and credit use before dispatch.

The tables give parser defaults. Runtime policy can override them.

Shared options apply to each command. An inherited option keeps an earlier value when omitted. A question mark means optional input.

The plus sign requires one or more values. An ellipsis takes the remaining arguments. Each group permits one member.

### Shared controls

`Global controls`

```sh
dot_bridge --help
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `-h --help` | `help Help arity 0, default 'inherited or absent'` | `show this help message and exit` |
| `--json` | `as_json StoreTrue arity 0, default False` | `Emit JSON output.` |
| `--profile` | `profile Store arity 1, default None` | `Target cg_profile name or alias.` |
| `--codex-home` | `codex_home Store arity 1, default None, local path` | `Explicit CODEX_HOME directory (never falls back if missing).` |
| `--config` | `cg_config Store arity 1, default None, local path` | `Override ~/.cg_profiles.json path.` |
| `--allow-cross-profile` | `allow_cross_profile StoreTrue arity 0, default False` | `Permit per-call cross-profile access.` |
| `--allow-direct-refresh` | `allow_direct_refresh StoreTrue arity 0, default False` | `Allow auth.lock direct OAuth refresh.` |
| `--base-url` | `base_url Store arity 1, default None` | `Override Plane 1 ChatGPT backend-api URL.` |
| `--asb-url` | `asb_url Store arity 1, default None` | `Override Plane 2 Codex Cloud ASB gRPC URL.` |

### post-install

`Set up MCP for one CLI home, then run local doctor.`

```sh
dot_bridge post-install --dry-run
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--yes` | `yes StoreTrue arity 0, default False` | `Accept a private Codex CLI download, or remove an older private copy.` |
| `--dry-run` | `dry_run StoreTrue arity 0, default False` | `Print the plan the real run applies. Exit 11: the real run will ask.` |
| `--uninstall` | `uninstall StoreTrue arity 0, default False` | `Detach this command from the selected home.` |

### mcp-probe

`Inspect a Streamable HTTP MCP server.`

```sh
dot_bridge mcp-probe --url http://127.0.0.1:18426/mcp --token-file FILE
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--url` | `url Store arity 1, default None, required` | `url` |
| `--token-file` | `token_file Store/Path arity 1, default None, local path, required` | `token file` |
| `--spawn` | `spawn StoreTrue arity 0, default False` | `Run and close one real worker (spends credits).` |

### remote-mcp

`Print a loopback gateway, reverse SSH tunnel and remote Codex setup.`

```sh
dot_bridge remote-mcp operator@host
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `target` | `target Store arity ?, default 'tailnet-host'` | `SSH destination [user@]host.` |
| `--port` | `port Store/int arity 1, default None` | `Free loopback port (default: first available from 18441).` |
| `--prepare` | `prepare StoreTrue arity 0, default False` | `Create or reuse the dedicated local token.` |

### install-mcp

`Wire [mcp_servers.dot_bridge] into Codex config.toml.`

```sh
dot_bridge install-mcp --dry-run
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--target` | `target Store arity 1, default 'codex', choices codex, claude-code, claude-desktop` | `target` |
| `--claude-config-dir` | `claude_config_dir Store/Path arity 1, default None, local path` | `Claude Code folder (CLAUDE_CONFIG_DIR).` |
| `--claude-desktop-dir` | `claude_desktop_dir Store/Path arity 1, default None, local path` | `Chat-tab folder opened by Desktop Edit Config (claude-desktop).` |
| `--scope` | `scope Store arity 1, default 'user', choices user, project, local` | `Local scope requires the Claude CLI. Use --claude-cli PATH if needed.` |
| `--claude-cli` | `claude_cli Store/Path arity 1, default None, local path` | `Claude CLI to run for claude-code (default: PATH, then the Claude desktop app's bundled CLI).` |
| `--tool-set` | `tool_set Store arity 1, default 'agents', choices agents, full` | `tool set` |
| `--default-effort` | `default_effort Store arity 1, default None` | `Default reasoning effort for delegated workers.` |
| `--required --no-required` | `required BooleanOptional arity 0, default None` | `Codex exec and remote use need required = true (default) to wait for MCP startup. Otherwise: startup still pending; omitted from this turn.` |
| `--all-profiles` | `all_profiles StoreTrue arity 0, default False` | `all profiles` |
| `--uninstall` | `uninstall StoreTrue arity 0, default False` | `uninstall` |
| `--dry-run` | `dry_run StoreTrue arity 0, default False` | `dry run` |

Even a dry run checks the selected Claude CLI. Its `--version` command must exit successfully within five seconds. If the check fails, retry with `--claude-cli PATH`.

### setup-profile

`Reconcile one cg_profile home and prepare its account in the background.`

```sh
dot_bridge --codex-home HOME setup-profile --dry-run
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--tool-set` | `tool_set Store arity 1, default 'agents', choices agents, full` | `Default for profiles without a tool-set pin.` |
| `--port` | `port Store/int arity 1, default None` | `Managed gateway port for a dots profile.` |
| `--default-effort` | `default_effort Store arity 1, default 'xhigh'` | `default effort` |
| `--no-max-models` | `no_max_models StoreTrue arity 0, default False` | `no max models` |
| `--dry-run` | `dry_run StoreTrue arity 0, default False` | `dry run` |
| `--background` | `background StoreTrue arity 0, default False` | `Internal profile setup in the background.` |

### install-provider

`Wire [model_providers.dot_bridge] into Codex config.toml.`

```sh
dot_bridge install-provider --port 18426 --dry-run
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--provider-id` | `provider_id Store arity 1, default 'dot_bridge'` | `Custom model_providers table id.` |
| `--provider-name` | `provider_name Store arity 1, default None` | `Display name in Codex. New providers default to Dot Bridge.` |
| `--port` | `port Store/int arity 1, default 18426` | `Local gateway port (default 18426).` |
| `--provider-base-url` | `provider_base_url Store arity 1, default None` | `Override provider base_url (default http://127.0.0.1:PORT/v1).` |
| `--local-catalog` | `local_catalog StoreTrue arity 0, default None` | `Insist on the managed model_catalog_json (the default whenever the provider is the default).` |
| `--no-local-catalog` | `local_catalog StoreFalse arity 0, default True` | `Do not write model_catalog_json (the Desktop picker then stays empty for this provider).` |
| `--usage-url` | `usage_url Store arity 1, default None` | `Override usage_url (own-token mode adds BASE_URL/codex/usage automatically).` |
| `--no-usage-url` | `no_usage_url StoreTrue arity 0, default False` | `Do not add usage_url in own-token mode.` |
| `--catalog-url` | `catalog_url Store arity 1, default None` | `Override model_catalog_url (default BASE_URL/codex/models).` |
| `--env-key` | `env_key Store arity 1, default 'DOT_BRIDGE_HTTP_TOKEN'` | `Environment variable name holding the gateway bearer token.` |
| `--bearer-token` | `bearer_token Store arity 1, default None` | `Write experimental_bearer_token directly to config.toml instead of env_key (local testing only).` |
| `--requires-openai-auth` | `requires_openai_auth StoreTrue arity 0, default False` | `Set requires_openai_auth = true on the custom provider.` |
| `--expose-hidden-models` | `expose_hidden_models StoreTrue arity 0, default False` | `Use the query-free /codex/models/all catalog path.` |
| `--set-default` | `set_default StoreTrue arity 0, default False` | `Also set top-level model_provider to this provider id.` |
| `--all-profiles` | `all_profiles StoreTrue arity 0, default False` | `all profiles` |
| `--uninstall` | `uninstall StoreTrue arity 0, default False` | `uninstall` |
| `--dry-run` | `dry_run StoreTrue arity 0, default False` | `dry run` |

### use

`Switch a profile's backend: dots (the bridge, Dot credits: own token, usage_url, local catalog) or codex (the built-in provider, Codex credits). status shows the current one. Restart the app to apply.`

```sh
dot_bridge use status
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `backend` | `backend Store arity 1, default None, required, choices dots, codex, status` | `backend` |
| `--signed-in` | `signed_in StoreTrue arity 0, default False` | `dots: keep Desktop signed in. Desktop usage passthrough is experimental and off by default.` |
| `--port` | `port Store/int arity 1, default None` | `dots: gateway port (default: the provider's port, else 18426).` |
| `--dry-run` | `dry_run StoreTrue arity 0, default False` | `dry run` |
| `--no-max-models` | `no_max_models StoreTrue arity 0, default None` | `no max models` |

### install-skill

`Install client skills and managed instructions for one host.`

```sh
dot_bridge install-skill --target codex --dry-run
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--target` | `target Store arity 1, default None, required, choices codex, claude-code, agents` | `target` |
| `--claude-config-dir` | `claude_config_dir Store/Path arity 1, default None, local path` | `claude config dir` |
| `--dry-run` | `dry_run StoreTrue arity 0, default False` | `dry run` |
| `--detach-link` | `detach_link StoreTrue arity 0, default False` | `Back up a shared skill link and install a local copy.` |
| `--uninstall` | `uninstall StoreTrue arity 0, default False` | `uninstall` |
| `--force` | `force StoreTrue arity 0, default False` | `Back up and replace (or with --uninstall remove) a differing copy; refresh a shared link target.` |

### install

`Install launcher shims into ~/bin without editing PATH.`

```sh
dot_bridge install --dry-run
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--dest` | `dest Store arity 1, default None, local path` | `Destination directory (default: ~/bin).` |
| `--dry-run` | `dry_run StoreTrue arity 0, default False` | `dry run` |
| `--setup-plan` | `setup_plan Store/loads arity 1, default None` | `Internal profile migration plan in JSON.` |

### serve

`Run the opt-in Streamable-HTTP /mcp and OpenAI-compat gateway.`

```sh
dot_bridge serve --token-file FILE
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--idle-refresh-days` | `idle_refresh_days Store/_positive_days arity 1, default None, group 1 optional` | `Refresh only after N whole days of inactivity and credential age (default off).` |
| `--no-idle-refresh` | `idle_refresh_days StoreConst arity 0, default None, group 1 optional` | `Disable idle refresh.` |
| `--dot-pool` | `dot_pool Store arity 1, default None` | `Use this consented Dot account pool for worker generation.` |
| `--hedge-first-output` | `hedge_first_output Store/float arity 1, default None` | `Race one eligible spare after N silent seconds. Can cost extra Dot usage.` |
| `--echo-fixture` | `echo_fixture Store arity 1, default None, choices text, tool, media, summary, error, rate-limit, unavailable` | `Fixed offline response for --force-plane echo.` |
| `--host` | `host Store arity 1, default '127.0.0.1'` | `host` |
| `--port` | `port Store/int arity 1, default 18426` | `port` |
| `--token-file` | `token_file Append arity 1, default [], local path` | `File containing newline-separated bearer tokens or sha256:HEX.` |
| `--token` | `token Append arity 1, default []` | `Bearer token (or PROFILE=TOKEN). Prefer --token-file.` |
| `--token-sha256` | `token_sha256 Append arity 1, default []` | `Pre-hashed SHA-256 token (or PROFILE=HASH).` |
| `--allowed-host` | `allowed_host Append arity 1, default []` | `Additional Host header allowlist entry.` |
| `--allowed-file-root` | `allowed_file_root Store arity 1, default None, local path` | `Opt-in root directory for /mcp file tools (disabled by default on serve).` |
| `--enable-destructive-tools` | `enable_destructive_tools StoreTrue arity 0, default False` | `Enable destructive /mcp tools (disabled by default on serve).` |
| `--allow-danger-sandbox` | `allow_danger_sandbox StoreTrue arity 0, default False` | `Allow dangerous sandbox policies on aeon_child.` |
| `--rate-limit-per-minute --rate-limit` | `rate_limit Store/int arity 1, default 600` | `Max requests per minute per principal (--rate-limit is the old spelling).` |
| `--default-plane` | `default_plane Store arity 1, default 'worker', choices worker, room, subagent` | `Plane for requests without a dot: slug or x-dot-bridge-plane header (default worker, Dot credits; subagent spends Codex credits and needs --allow-codex-credits).` |
| `--force-plane` | `force_plane Store arity 1, default None, choices worker, room, subagent, echo` | `Order: cloud alias, x-dot-bridge-plane, forced plane, dot: slug, default. Clients can select the persistent room. Subagent needs --allow-codex-credits.` |
| `--allow-codex-credits` | `allow_codex_credits StoreTrue arity 0, default False` | `Allow the subagent plane (Codex credits): as --default-plane/--force-plane, in the x-dot-bridge-plane header and in /mcp tools. Never used as a fallback. Off by default.` |
| `--dots-only` | `dots_only StoreTrue arity 0, default False` | `Same as --force-plane room. A cloud alias or request header takes priority.` |
| `--fallback-plane` | `fallback_plane Store arity 1, default 'none', choices none, room, subagent` | `Plane tried when the chosen one refuses admission (quota, no worker): none (default, fail closed) or room (Dot credits). subagent is refused: a fallback never spends Codex credits. Always reported in the x-dot-bridge-route and x-dot-bridge-fallback-from headers.` |
| `--default-model` | `default_model Store arity 1, default None` | `Model for requests that name none.` |
| `--default-effort` | `default_effort Store arity 1, default None` | `Reasoning effort for requests that name none.` |
| `--mcp-tool-set` | `mcp_tool_set Store arity 1, default 'agents', choices agents, full, legacy` | `Tools on /mcp: agents (agent_* only, default: safe for remote clients), full (agent_* plus the dot_* tools that act on this PC and the Dot account) or legacy.` |
| `--mcp-result-root` | `mcp_result_root Store arity 1, default None, local path` | `Folder on THIS host for path inputs and result writes over /mcp. Without it, send files as {path, content} objects and use extract_files for client-side writes. save_to requires a root.` |
| `--default-context-window` | `default_context_window Store/int arity 1, default None` | `Context window (at least 32000) for requests that name none; also the advertised window.` |
| `--standard-context-window` | `standard_context_window StoreTrue arity 0, default False` | `Advertise each model's standard catalog window instead of its max (room plane only).` |
| `--worker-strategy` | `worker_strategy Append arity 1, default None, choices prewarm_orbit, fork, fork_full, direct_source, worker_tool_create` | `Worker creation strategy, repeatable, tried in order (default: bounded forks). Both forks require empty history or one verified seed turn. prewarm_orbit is opt-in only: its Dot quota admission rests on a client-supplied service label, recorded per worker as billing_basis=client_service_label. Also DOT_BRIDGE_WORKER_STRATEGIES (comma list).` |
| `--worker-max` | `worker_max Store/int arity 1, default 16` | `Worker turns running at once per profile; turns paused on client tools and warm spares are not counted, and live workers stay under twice this (default 16).` |
| `--worker-turn-timeout` | `worker_turn_timeout Store/float arity 1, default 14400.0` | `Seconds of server time one worker turn may use; time waiting on client tools is not counted (default 14400).` |
| `--tool-deadline` | `tool_deadline Store/float arity 1, default 7200.0` | `Seconds a paused worker turn waits for one client tool result (default 7200).` |
| `--transcript-window-share` | `transcript_window_share Store/float arity 1, default 0.5` | `Share of the worker's token window a rebuilt conversation transcript may fill (0.05..0.9, default 0.5).` |
| `--worker-environment` | `worker_environment Store arity 1, default 'none', choices none, managed, pc_readonly` | `Default environment of worker turns. none: the client's tools only. managed: the worker's own tools in a private Linux container. Profiles share one managed fork per account. Client tools stay off. pc_readonly: the worker's own shell runs ON THIS PC through the desktop exec-server relay, read-only, outside the Plane 3 recorder: it can read anything your desktop user can read. Enable it only for deliberate read-only inspection. The Dot's own workspace cannot host workers.` |
| `--worker-pc-root` | `worker_pc_root Store arity 1, default None, local path` | `pc_readonly only (required there): the one project folder a remote worker may read on this PC. Never the home folder, a drive root, or a folder holding CODEX_HOME or ~/.ssh (default: DOT_BRIDGE_PC_ROOT).` |
| `--allow-environment-header` | `allow_environment_header StoreTrue arity 0, default False` | `Honour x-dot-bridge-environment per request (none or managed, or the --worker-environment default).` |
| `--environment-allow-writes` | `environment_allow_writes StoreTrue arity 0, default False` | `Managed containers: make /workspace writable on every turn (default read-only).` |
| `--environment-network` | `environment_network StoreTrue arity 0, default False` | `Set network access for the turn sandbox. The proxy can work with this flag off. For isolation use MCP agent_spawn with environment=managed and network=false.` |
| `--no-max-models` | `no_max_models StoreTrue arity 0, default False` | `Hide -max picker entries.` |
| `--usage-passthrough` | `usage_passthrough StoreTrue arity 0, default False` | `Relay the signed-in Dot Desktop API.` |
| `--desktop-upstream` | `desktop_upstream Store arity 1, default 'https://chatgpt.com/backend-api'` | `Desktop API base.` |
| `--expose-cloud-models` | `expose_cloud_models StoreTrue arity 0, default False` | `Add <slug>-cloud entries to /v1/codex/models: the same model in a managed container.` |
| `--no-reasoning-summaries` | `no_reasoning_summaries StoreTrue arity 0, default False` | `Drop worker reasoning summaries instead of streaming them as reasoning items.` |
| `--dot` | `dot Store arity 1, default None` | `Default Dot when using room plane.` |
| `--max-body-mib --max-body-mb` | `max_body_mib Store/int arity 1, default 64` | `Max HTTP JSON request body size in MiB (1..256, default 64; --max-body-mb is deprecated).` |
| `--expose-hidden-models` | `expose_hidden_models StoreTrue arity 0, default False` | `Mark hidden models visible in GET /v1/codex/models.` |
| `--log-requests` | `log_requests StoreTrue arity 0, default False` | `Emit zero-PII JSONL request and turn logs to stderr.` |
| `--log-file` | `log_file Store arity 1, default None, local path` | `Append zero-PII JSONL logs here (default: CODEX_HOME/.dot_bridge/gateway-access.jsonl).` |
