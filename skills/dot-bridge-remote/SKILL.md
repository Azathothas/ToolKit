---
name: dot-bridge-remote
description: "Install, update or distribute the bridge. Connect Codex or Claude Code, wire a provider or remote HTTP MCP tunnel and verify client copies."
---
<!-- bridge-sha256: PinnedSha256=f4d17e966e61a70eea9101c7891bd15b79afea46bb32206d96dd41d1edbd65de -->

# dot-bridge-remote

Skip these skills for ordinary local work.
Use dot-bridge for worker_spawn. Choose dot-bridge-operator for gateways. Choose dot-bridge-compute for leases, configurations and the tailnet. Use dot-bridge-remote for remote setup. Choose cg-profile for Windows profiles.

Before delegation, check tools/list and bridge_capabilities if available. Verify profile, credits and file roots. Check the confirmed route, fallback, model and effort. Run operator commands on the gateway host. A Dot worker with a container uses its shell.

For a direct installation, run `uv tool install --python 3.13 "git+https://github.com/Azathothas/ToolKit@dot-bridge-v0.2.7#subdirectory=scripts/dot_bridge"`. On Windows, verify the setup script. From its folder, run `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Ref dot-bridge-v0.2.7`. The installer registers its command directory on the user PATH. Start a fresh terminal after installation.

Upgrading from 0.2.2 requires Git or the verified `install.ps1`. Preview changes with `dot_bridge update --dry-run`. Use `dot_bridge update` to apply them. Explicit removal cleans up idle installations and unregisters the directory added during setup.

For a busy launcher or a damaged installation, follow the [installation and timer recovery instructions](https://github.com/Azathothas/ToolKit/blob/dot-bridge-v0.2.7/scripts/dot_bridge/README.md#install).

Put the directory from `uv tool dir --bin` first on PATH. Check `dot_bridge version`. Run `dot_bridge post-install --dry-run` for each CLI home. Review the plan. Run `dot_bridge post-install`. Restart running gateways and affected clients.

Use `dot_bridge --help` or `cg_profile help`.

dot_bridge needs Codex CLI 0.177.4 or newer. Check with `codex --version`. Package managers such as winget can lag behind. `dot_bridge post-install` checks the available versions.

- `DOT_BRIDGE_CODEX_BIN` or `DOT_RECORDER_CODEX` pins the binary. An outdated or unverifiable pin stops setup. Update that binary or unset the pin. Run `dot_bridge post-install` again.
- Without a pin, setup reuses the newest compatible binary it finds.
- Setup downloads a private copy without asking in two cases. No CLI is found, or its version is not readable.
- If all unpinned copies are old, setup asks before downloading. Use `--yes` to accept. Declining stops setup with `Upgrade declined.` and exit 1.

Setup downloads Codex CLI 0.177.4 from GitHub (`openai/codex`). It verifies the SHA-256 digest. Windows uses `%LOCALAPPDATA%/DotBridge/tools/codex.exe`. Unix uses `~/.local/share/dot-bridge/tools/codex` by default. If you set `XDG_DATA_HOME`, Unix uses `$XDG_DATA_HOME/dot-bridge/tools/codex`.

The default provider display name is "Dot Bridge". Monthly estimates use the API list price for the same tokens. Each measured prompt is priced at its context tier. `DOT_BRIDGE_PRICING_BASIS=base` restores the original ChatGPT Desktop rate basis. This estimate is for display only. Dot credits pay for Dot work. The estimate gives no remaining balance.

## Distribution and host wiring

If setup exits with code 10, sign in on that host. Repeat `dot_bridge post-install`.
After sign-in, setup can offer an update for a recognized cloud release. Review custom edits manually.

Use `post-install --no-agents-md` to omit the managed guidance and keep the skills.
Setup keeps edited skills, reports local line counts and continues with the other targets.
Retained edits alone give exit 1. Review `dot_bridge post-install --force --dry-run` before using
`dot_bridge post-install --force` to back up and replace edited managed documents.

Preview removal with `dot_bridge post-install --uninstall --dry-run`.
Run `dot_bridge post-install --uninstall` for each home.

Exit 6 means document removal is incomplete. Resolve the reported conflict and repeat the preview.
Detach the homes, then remove the tool with `install.ps1 -Uninstall` on Windows or `install.sh --uninstall` elsewhere.
On Windows uv does not know the tool any more 24 hours after an update.

For Claude Code select the profile and user configuration folder. Project scope writes the project MCP file.
The installer maps `--claude-config-dir ~/.claude` to `~/.claude.json` and preserves the existing tool set
unless you specify `--tool-set`. Imported guidance stays in its source file.
Local scope uses a project entry in the user configuration. Claude Desktop Chat has no file skills.

Use `dot_bridge install-skill --target agents --dry-run` to inspect shared user skills.
Check for local edits before replacement. Reconnect and compare tools/list.

Run `dot_bridge remote-mcp operator@host` to print a plan. Review the host and port.
Follow its preparation, loopback server, transfer and reverse SSH tunnel steps on the operator PC.
For a Windows PC and Windows SSH host, add `--windows-host`.

Use PowerShell 7 locally and Python 3 on the host.
Use `HOST:PORT` or `--ssh-port` for another SSH port, `--ssh-config FILE` for a separate client configuration and
`--ssh-option KEY=VALUE` for one option. Raise `--connect-timeout` for a host that answers slowly.

Updates keep Claude tool sets and refresh shared skills once.
Unattended updates stop for edited skills.
Use `dot_bridge update --unattended --json` for scheduled updates. To register the pinned gateway for a profile,
run `dot_bridge gateway autostart enable`. Inspect it with `dot_bridge gateway autostart status` and remove it
with `dot_bridge gateway autostart disable`.

Use a trusted host with Python and OpenSSL 1.1.1 or later. Rebuild older forwards for HTTPS.
Set CODEX_CA_CERTIFICATE and SSL_CERT_FILE in the remote client shell to the staged public CA.
Keep private keys on the operator PC. Renew before the one-year certificate expires.

Source the staged setup file in the remote login shell. The plan prints its path. Compare the printed bundle digest and probe the authenticated endpoint.
The server stamp covers the protocol. Repeat the transfer to check current remote bytes.

Keep credentials out of chat. Stop on a digest mismatch.


### Claude Code on Dot credits

Install the native Claude Code CLI. Select the same profile for each step.
Run `dot_bridge use dots` to configure the local provider.
Gateway starts never inherit Codex credit consent. Check saved and active credit policies with `dot_bridge doctor`.

On-demand clients require a Dot-only gateway. Stop a paid gateway before configuring worker mode.
For a single session, preview `dot_bridge claude --dry-run`. Start with `dot_bridge claude`.
Pass client arguments after `--`. The launcher starts the managed gateway and supplies a key helper.

Keep credentials out of command arguments and settings. Keep the Dot provider selected while using the helper.
Neither Claude command switches the Codex provider. The helper verifies the loopback origin and Dot-only ownership.
Run `dot_bridge use --help` for common Claude credential and provider conflicts.

Clear shell and Claude overrides before persistent setup.

For persistent settings, preview `dot_bridge use claude --dry-run`. Apply with `dot_bridge use claude`.
Check `dot_bridge use claude --status`. Restore with `dot_bridge use claude --rollback`.
User scope is the default.

Project scope writes `.claude/settings.json`. Local scope writes `.claude/settings.local.json`.

Repeat the same `--scope` or user-level `--isolated-config DIR` selection for checks and rollback.
Rollback preserves unrelated edits. Restore modified managed fields before retrying a blocked rollback.
Check user, project and local overrides together. After an interrupted write, repeat the same setup or rollback command.


Use `--model` for a visible Dot model or configured alias.
Use `--haiku-model` for a separate model that supports low effort. Omit the effort suffix.

On a configured gateway, run `claude -p "Say OK"` with its normal family name.
Messages and token counting use catalog-backed family aliases by default, after profile aliases.
Inspect the profile's `alias_patterns` with `dot_bridge models --json`, `GET /v1/models` or `bridge_capabilities`.
If a pool's gateway profile has no model list, send the family name to `/v1/messages/count_tokens` and read `x-dot-bridge-effective-model`.
Set `{"builtin": false}` in the profile's `model-aliases.json` to disable the built-in rules.

Use `dot_bridge use claude --claude-aliases recommended` to pin the preset in client settings.
With `serve --claude-aliases recommended`, Messages, Responses and Chat Completions use the selected preset.
For worker token counts, `x-dot-bridge-effective-model` names the model that passed validation. The answer names the model reported by the worker when available.

Sonnet uses the selected profile default when available. Opus requests high effort if supported.
Haiku uses a distinct low-effort model when available. Explicit profile aliases win.
Check `alias_patterns` in `/v1/models`.

Setup records the preset in `.dot_bridge/claude-settings-{digest}.json`. Scopes share it until the last rollback.
Check `ANTHROPIC_DEFAULT_SONNET_MODEL`, `ANTHROPIC_DEFAULT_OPUS_MODEL` and `ANTHROPIC_DEFAULT_HAIKU_MODEL`.
`ANTHROPIC_MODEL` selects the scope model. An explicit `--haiku-model` overrides Haiku for that scope.

Claude shows its list prices. Bridge estimates use API prices. The estimate gives no remaining balance.

Run `dot_bridge usage --source bridge --wire messages --by session --offline` for local estimates.
Use `--claude-dir DIR` for custom transcripts. Use `--include-claude` for combined reporting.
Unverified overlaps remain separate and can inflate partial totals.

Conflicting session claims leave the Messages session unknown. The report counts the gateway winner once.

Run `dot_bridge doctor --wire-test --json` for offline loopback checks in disposable homes.
Absent clients skip their suites. Check for `skipped` when neither is installed. Replays use inert functions.
Check each case's kind, features, version and first refusal.

Select the Dot provider for ChatGPT Desktop, Codex CLI and OpenAI checks. Verify the Dot-only gateway first.
Live MCP acceptance runs independently. Mixed checks can spend a Dot turn despite provider failures.
To restore native Codex after finishing Dot work, run `dot_bridge use codex`.

## Manual Messages clients

Give a clean child ANTHROPIC_BASE_URL without /v1 and ANTHROPIC_API_KEY from private storage.
Pin ANTHROPIC_MODEL to a gateway model or configured alias. Keep credentials out of MCP settings.
Use /v1/messages for images and tool replies. Test the wire offline before sending private content.

## Command reference

Run on the operator host.

Replace sample IDs, folders and filenames before use. Read the selected profile first.

Each example shows a separate task. Check the returned status before continuing. Review writes and credit use before dispatch.

Shared options apply to each command. Brackets mark optional input. An ellipsis allows more values.

Explicit flags override saved settings. The tables name environment and profile defaults where applicable.

### Shared controls

`Global controls`

```sh
dot_bridge --help
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `-h, --help` | `optional` | `show this help message and exit` |
| `--json` | `optional` | `Emit JSON output.` |
| `--profile PROFILE` | `optional` | `Target cg_profile name or alias.` |
| `--codex-home CODEX_HOME` | `optional, profile, then CODEX_HOME, then ~/.codex` | `Explicit CODEX_HOME directory (never falls back if missing).` |
| `--config CG_CONFIG` | `optional` | `Override ~/.cg_profiles.json path.` |
| `--allow-cross-profile` | `optional` | `Permit per-call cross-profile access.` |
| `--allow-direct-refresh` | `optional` | `Allow auth.lock direct OAuth refresh.` |
| `--address-family {auto,4,6,system}` | `optional` | `Select the TCP address family.` |
| `--log-level {error,warning,info,debug,trace}` | `optional` | `Diagnostic verbosity.` |
| `--log-file DIAGNOSTIC_LOG_FILE` | `optional` | `Rotating diagnostic log path.` |
| `--base-url BASE_URL` | `optional` | `Override Plane 1 ChatGPT backend-api URL.` |
| `--asb-url ASB_URL` | `optional` | `Override Plane 2 Codex Cloud ASB gRPC URL.` |
| `-V, --version` | `optional` | `Print dot_bridge version and exit.` |

### update

`Install a verified bridge release and refresh profile setup.`

```sh
dot_bridge update --dry-run
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--to TAG` | `optional` | `Pin a stable dot-bridge-vX.Y.Z release.` |
| `--dry-run` | `optional` | `Show the install and repair plan.` |
| `--keep-gateways` | `optional` | `Leave gateways running and list profiles still using an older version.` |
| `--unattended` | `optional` | `Require idle workers, gateways and unedited skills.` |
| `--yes` | `optional` | `Accept the guest kit warning when selecting an older release.` |
| `--force` | `optional` | `Back up and refresh edited documents.` |

Run `dot_bridge update --dry-run` to see proposed client repairs and gateway restarts. Read `older_gateways` in JSON for listeners still running another release. Each entry includes a graceful restart command. Setup, update and uninstall edit their own entries. A settings link must point to a regular file. That file must be owned by you.

A permissions change can happen during the edit. Then review the file and retry. A TOML section can need reformatting. Then check the warning for the backup path.

The updater also checks saved MCP entries with custom names. It reads the known client files. It identifies the installation by its launcher. Entries owned by another installed copy keep their launcher. Run `dot_bridge doctor` for the reason a saved entry cannot start.

Offline upgrade checks read old homes. The oldest is from 0.1.20. The newest is from 0.2.1. The checks cover worker, lease and checkpoint records. Choose the earlier version on the installation PC with `dot_bridge update --to dot-bridge-v0.2.6`.

First add `--dry-run --json` and inspect `guest_kits` for incompatible or unconfirmed guests across configured profiles. Accept the warning interactively or pass `--yes`. Include `--yes` in scripts and JSON mode.

### post-install

`Set up MCP for one CLI home, then run local doctor.`

```sh
dot_bridge post-install --dry-run
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--yes` | `optional` | `Accept the private Codex CLI install or cleanup. The cloud worker configuration stays as it is.` |
| `--dry-run` | `optional` | `Preview local setup only. Exit 11 if CLI installation needs confirmation.` |
| `--uninstall` | `optional` | `Detach this command from the selected home.` |
| `--force` | `optional` | `Back up and replace edited managed documents during setup.` |
| `--no-agents-md` | `optional` | `Remove or omit the managed AGENTS.md block and remember this preference.` |
| `--keep-backups N` | `optional, default 5` | `Keep the oldest and N newest verified backups per target. Zero keeps all.` |

### mcp-probe

`Inspect a Streamable HTTP MCP server.`

```sh
dot_bridge mcp-probe --url http://127.0.0.1:18426/mcp --token-file FILE
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--url URL` | `required` | `url` |
| `--token-file TOKEN_FILE` | `required` | `token file` |
| `--spawn` | `optional` | `Run and close one real Dot worker. Spends Dot credits.` |
| `--force` | `optional` | `Try one worker probe despite a recorded Dot limit.` |

### remote-mcp

`Print a loopback gateway, reverse SSH tunnel and remote Codex setup.`

```sh
dot_bridge remote-mcp HOST
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `[TARGET]` | `optional, default tailnet-host` | `SSH destination [user@]host[:port] (default tailnet-host).` |
| `--windows-host` | `optional` | `Generate PowerShell steps for a Windows PC and a Windows SSH host with Python.` |
| `--ssh-config FILE` | `optional` | `OpenSSH client configuration file for this host.` |
| `--ssh-port N` | `optional` | `SSH port of the host.` |
| `--ssh-option KEY=VALUE` | `optional, repeatable` | `OpenSSH option, repeatable. Options that start a program work only from --ssh-config.` |
| `--connect-timeout SECONDS` | `optional` | `SSH connect timeout (default 60 for the tunnel).` |
| `--port N` | `optional` | `Free loopback port (default: first available from 18441).` |
| `--prepare` | `optional` | `Create or reuse the dedicated local token.` |

### install-mcp

`Wire [mcp_servers.dot_bridge] into Codex config.toml.`

```sh
dot_bridge install-mcp --dry-run
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--profiles NAME,...` | `optional` | `Serve the listed profiles together over local stdio.` |
| `--target {codex,claude-code,claude-desktop}` | `optional, default codex` | `target` |
| `--claude-config-dir CLAUDE_CONFIG_DIR` | `optional` | `Claude Code folder (CLAUDE_CONFIG_DIR).` |
| `--claude-desktop-dir CLAUDE_DESKTOP_DIR` | `optional` | `Chat-tab folder opened by Edit Config in Claude Desktop (claude-desktop).` |
| `--scope {user,project,local}` | `optional, default user` | `Local scope requires the Claude CLI. Use --claude-cli PATH if needed.` |
| `--claude-cli CLAUDE_CLI` | `optional` | `Claude CLI to run for claude-code (default: PATH, then the Claude desktop app's bundled CLI).` |
| `--tool-set {workers,full,compute}` | `optional` | `Keep an existing Claude tool set by default. New entries use workers. compute pins the env_* and compute_* tools only, for compute without a Dot worker.` |
| `--default-effort DEFAULT_EFFORT` | `optional` | `Default reasoning effort for workers started with worker_spawn.` |
| `--default-model DEFAULT_MODEL` | `optional` | `Default Dot worker model for worker_spawn.` |
| `--required, --no-required` | `optional` | `Codex exec and remote use need required = true (default) to wait for MCP startup. Otherwise: startup still pending; omitted from this turn.` |
| `--all-profiles` | `optional` | `all profiles` |
| `--uninstall` | `optional` | `uninstall` |
| `--dry-run` | `optional` | `dry run` |
| `--keep-backups N` | `optional, default 5` | `Keep the oldest and N newest verified backups per target. Zero keeps all.` |

Even a dry run checks the selected Claude CLI. Its `--version` command must exit successfully within five seconds. If the check fails, retry with `--claude-cli PATH`.

### setup-profile

`Update one profile's MCP entry, skills and instructions. Configure the model provider only when the profile uses the Dot gateway. Check cloud configurations in the background when due. If a fork has no source thread, use env start --draft.`

```sh
dot_bridge --codex-home HOME setup-profile --dry-run
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--tool-set {workers,full}` | `optional, default workers` | `Default for profiles without a tool-set pin.` |
| `--port N` | `optional` | `Managed gateway port for a dots profile.` |
| `--default-effort DEFAULT_EFFORT` | `optional, default xhigh` | `default effort` |
| `--no-max-models` | `optional` | `no max models` |
| `--dry-run` | `optional` | `dry run` |
| `--no-agents-md` | `optional` | `Remove or omit the managed AGENTS.md block and remember this preference.` |
| `--background` | `optional` | `Internal profile setup in the background.` |
| `--keep-backups N` | `optional, default 5` | `Keep the oldest and N newest verified backups per target. Zero keeps all.` |

### install-provider

`Wire [model_providers.dot_bridge] into Codex config.toml.`

```sh
dot_bridge install-provider --port 18426 --dry-run
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--provider-id PROVIDER_ID` | `optional, default dot_bridge` | `Custom model_providers table id.` |
| `--provider-name PROVIDER_NAME` | `optional` | `Display name in Codex. New providers default to Dot Bridge.` |
| `--port N` | `optional, default 18426` | `Local gateway port (default 18426).` |
| `--provider-base-url PROVIDER_BASE_URL` | `optional` | `Override provider base_url (default http://127.0.0.1:PORT/v1).` |
| `--local-catalog` | `optional` | `Insist on the managed model_catalog_json (the default whenever the provider is the default).` |
| `--no-local-catalog` | `optional` | `Skip writing the bridge's model catalog and preserve any existing model_catalog_json setting.` |
| `--usage-url USAGE_URL` | `optional` | `Override usage_url (own-token mode adds BASE_URL/codex/usage automatically).` |
| `--no-usage-url` | `optional` | `Do not add usage_url in own-token mode.` |
| `--catalog-url CATALOG_URL` | `optional` | `Override model_catalog_url (default BASE_URL/codex/models).` |
| `--env-key NAME` | `optional` | `Let the client read the gateway bearer token from the environment variable NAME, for example for dot_bridge serve. The local provider uses dot_bridge gateway token by default.` |
| `--bearer-token BEARER_TOKEN` | `optional` | `Write experimental_bearer_token directly to config.toml instead of env_key (local testing only).` |
| `--requires-openai-auth` | `optional` | `Set requires_openai_auth = true on the custom provider.` |
| `--expose-hidden-models` | `optional` | `Use the query-free /codex/models/all catalog path.` |
| `--set-default` | `optional` | `Also set top-level model_provider to this provider id.` |
| `--all-profiles` | `optional` | `all profiles` |
| `--uninstall` | `optional` | `uninstall` |
| `--dry-run` | `optional` | `dry run` |
| `--keep-backups N` | `optional, default 5` | `Keep the oldest and N newest verified backups per target. Zero keeps all.` |

### use

`Choose a model provider. dots uses the profile gateway (Dot credits by default). codex uses the client's own provider. claude configures Claude Code for Dot credits. status shows the choice. Restart the client to apply. Claude Code displays list prices. Use dot_bridge usage --source bridge --wire messages --by session for bridge estimates.`

```sh
dot_bridge use status
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--model MODEL` | `optional` | `Dot model or configured alias. Defaults to the profile model.` |
| `--haiku-model HAIKU_MODEL` | `optional` | `Opt in to a separate Haiku target at low effort.` |
| `--isolated-config CLAUDE_CONFIG_DIR` | `optional` | `Claude Code configuration directory.` |
| `--status` | `at most one in group 1` | `Check managed Claude settings.` |
| `--rollback` | `at most one in group 1` | `Restore the previous Claude settings.` |
| `--scope {user,project,local}` | `optional, default user` | `Claude settings scope.` |
| `{dots,codex,status,claude}` | `required` | `backend` |
| `--signed-in` | `optional` | `dots: keep ChatGPT Desktop signed in. Usage passthrough is experimental and off by default.` |
| `--port N` | `optional` | `dots: gateway port (default: the provider's port, else 18426).` |
| `--dry-run` | `optional` | `dry run` |
| `--no-max-models` | `optional` | `no max models` |
| `--keep-backups N` | `optional, default 5` | `Keep the oldest and N newest verified backups per target. Zero keeps all.` |
| `--claude-aliases {recommended}` | `optional` | `Pin the catalog-backed family preset in client settings for use claude.` |

### claude

`Run Claude Code on Dot credits. Pass client arguments after --.`

```sh
dot_bridge claude --dry-run
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--model MODEL` | `optional` | `Dot model or configured alias. Defaults to the profile model.` |
| `--haiku-model HAIKU_MODEL` | `optional` | `Opt in to a separate Haiku target at low effort.` |
| `--isolated-config CLAUDE_CONFIG_DIR` | `optional` | `Claude Code configuration directory.` |
| `--dry-run` | `optional` | `Preview the gateway and model settings.` |
| `--key-helper ORIGIN` | `optional` | `Internal Claude Code key helper for the managed gateway origin.` |
| `-- CLAUDE_ARGS ...` | `optional` | `Pass Claude Code arguments after --.` |

### install-skill

`Install client skills and managed instructions for one host.`

```sh
dot_bridge install-skill --target codex --dry-run
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--target {codex,claude-code,agents}` | `required` | `Install for Codex CLI, Claude Code or the shared ~/.agents/skills folder (agents).` |
| `--claude-config-dir CLAUDE_CONFIG_DIR` | `optional` | `claude config dir` |
| `--dry-run` | `optional` | `dry run` |
| `--detach-link` | `optional` | `Back up a shared skill link and install a local copy.` |
| `--uninstall` | `optional` | `uninstall` |
| `--force` | `optional` | `Back up and replace (or with --uninstall remove) a differing copy; refresh a shared link target.` |

### install

`Install launcher shims into ~/bin without editing PATH.`

```sh
dot_bridge install --dry-run
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--dest DEST` | `optional` | `Destination directory (default: ~/bin).` |
| `--dry-run` | `optional` | `dry run` |
| `--setup-plan SETUP_PLAN` | `optional` | `Internal profile migration plan in JSON.` |

### serve

`Run a gateway in the foreground: a model API at /v1 (Responses, Chat Completions, Anthropic Messages) and an MCP endpoint at /mcp. Spends the credits of its turn route (Dot credits by default). Stop it with Ctrl-C or Ctrl-Break. Idle workers stay for the next server of this profile.`

```sh
dot_bridge serve --token-file FILE
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--claude-aliases {recommended}` | `optional` | `Use the family preset for Messages, Responses and Chat Completions. Messages has built-in family aliases by default.` |
| `--log-model-name LOG_MODEL_NAME` | `optional, repeatable` | `Allow this exact diagnostic label in access logs. Other unknown models retain only a SHA-256 prefix.` |
| `--codex-fallback-model MODEL` | `at most one in group 1` | `When every pool member is limited, paused or switched off at the service, continue new requests on Codex credits. Uses the same model if Codex has it, otherwise MODEL. Requires --allow-codex-credits.` |
| `--codex-daily-limit N` | `optional` | `Most messages per UTC day that Codex credits answer for --codex-fallback-model, over all gateways of this home. Without it there is no such number, and none takes one away. 0 switches the step off. Each message that Codex answers counts as one, also each separate request of a program, like a title. One message can cost any amount.` |
| `--idle-refresh-days N` | `at most one in group 2` | `Refresh only after N whole days of inactivity and credential age (default off).` |
| `--no-idle-refresh` | `at most one in group 2` | `Disable idle refresh.` |
| `--confirm-wait-seconds CONFIRM_WAIT_SECONDS` | `optional, default 8.0` | `Set the streaming confirmation wait in seconds (default 8). Use 0 to skip the wait.` |
| `--codex-cap TOKENS\|PERCENT` | `optional` | `Stop admitting new ordered Codex turns after this many reported tokens, or when a usage window reaches this percentage. Resets on gateway start.` |
| `--credits ORDER` | `optional` | `Try dot, codex, dot,codex or codex,dot in order on usage refusals. Codex requires --allow-codex-credits.` |
| `--credits-for MODEL=ORDER` | `optional, repeatable` | `Override the credit order for one model. Repeat for more models. Append :OTHERMODEL to name a replacement on the second credit.` |
| `--limit-wait SECONDS` | `optional, default 4500.0` | `Hold a streaming request this long while a Dot usage limit lasts, then send it (default 4500). Use 0 to refuse it at once.` |
| `--allow-older-release` | `optional` | `Start although a newer dot_bridge served this home last. Its newer settings and limits then do not apply.` |
| `--pool-slots N` | `optional` | `Concurrent requests per pool member and credit type (default 8, or the places you open with gateway share).` |
| `--dot-pool DOT_POOL` | `at most one in group 3` | `Profile pool this gateway may use to create Dot workers.` |
| `--pool-profiles A,B` | `at most one in group 3` | `Serve these profiles with --share-history and one unbound bearer. For separate client bearers use --dot-pool NAME.` |
| `--share-history` | `optional` | `Allow portable conversation history to follow a request across the named pool profiles.` |
| `--codex-model MODEL` | `optional, repeatable` | `In a pool: this model spends Codex credits of the members. Needs --allow-codex-credits. It stays closed until gateway share set --codex --max N. Use --dot-model-member to assign Dot credits on specific members.` |
| `--codex-accounts DIGESTS` | `optional` | `Pool accounts whose Codex credits were allowed, or none. The managed gateway passes this. Without it, --allow-codex-credits holds for every member, also for one that joins later.` |
| `--dot-model-member MODEL=PROFILE` | `optional, repeatable` | `For a --codex-model, allow this member to serve the same model on Dot credits. Other members use Codex credits.` |
| `--hedge-first-output N` | `optional` | `Reserve a spare after N silent seconds. Submit only after a confirmed terminal overload.` |
| `--echo-fixture {text,tool,media,summary,error,rate-limit,unavailable}` | `optional` | `Fixed offline response for --force-plane echo.` |
| `--host HOST` | `optional, default 127.0.0.1` | `host` |
| `--port N` | `optional, default 18426` | `port` |
| `--token-file TOKEN_FILE` | `optional, repeatable` | `File containing newline-separated bearer tokens or sha256:HEX. For client limits, repeat this option with one unbound bearer per file. The filename stem is the client name.` |
| `--token TOKEN` | `optional, repeatable` | `Bearer token (or PROFILE=TOKEN). Prefer --token-file.` |
| `--token-sha256 TOKEN_SHA256` | `optional, repeatable` | `Pre-hashed SHA-256 token (or PROFILE=HASH).` |
| `--allowed-host ALLOWED_HOST` | `optional, repeatable` | `Additional Host header allowlist entry.` |
| `--allowed-file-root ALLOWED_FILE_ROOT` | `optional` | `Opt-in root directory for /mcp file tools (disabled by default on serve).` |
| `--enable-destructive-tools` | `optional` | `Enable destructive /mcp tools (disabled by default on serve).` |
| `--allow-danger-sandbox` | `optional` | `Allow dangerous sandbox policies on aeon_child.` |
| `--rate-limit-per-minute, --rate-limit N` | `optional, default 600` | `Max requests per minute per principal (--rate-limit is the old spelling).` |
| `--default-plane {worker,room,subagent}` | `optional, default worker` | `Plane for requests without a dot: slug or x-dot-bridge-plane header (default worker, Dot credits; subagent spends Codex credits and needs --allow-codex-credits).` |
| `--force-plane {worker,room,subagent,echo}` | `optional` | `Order: cloud alias, x-dot-bridge-plane, forced plane, dot: slug, default. Clients can select the persistent room. Subagent needs --allow-codex-credits.` |
| `--allow-codex-credits` | `optional` | `Allow the subagent plane (Codex credits): as --default-plane/--force-plane, in the x-dot-bridge-plane header, in explicit credit orders, with --codex-fallback-model and in /mcp tools. Off by default.` |
| `--dots-only` | `optional` | `Same as --force-plane room. A cloud alias or request header takes priority.` |
| `--fallback-plane {none,room,subagent}` | `optional, default none` | `Plane tried when the chosen one refuses admission (quota, no worker): none (default, fail closed) or room (Dot credits). Use --credits to order payers. Plane fallback is reported in the x-dot-bridge-route and x-dot-bridge-fallback-from headers.` |
| `--default-model DEFAULT_MODEL` | `optional` | `Model for requests that name none.` |
| `--default-effort DEFAULT_EFFORT` | `optional` | `Reasoning effort for requests that name none.` |
| `--mcp-tool-set {workers,full,legacy,compute}` | `optional, default workers` | `Tools on /mcp: workers (worker_* and bridge_capabilities, default: safe for remote clients), full (workers plus dot_* tools that act on this PC and the Dot account), legacy, or compute (env_* and compute_* only).` |
| `--mcp-result-root MCP_RESULT_ROOT` | `optional` | `Folder on THIS host for path inputs and result writes over /mcp. Without it, send files as {path, content} objects and use extract_files for client-side writes. save_to requires a root.` |
| `--default-context-window DEFAULT_CONTEXT_WINDOW` | `optional` | `Default and advertised window. Use a token count of at least 32000 or default for the standard window.` |
| `--standard-context-window` | `optional` | `Advertise each model's standard catalog window instead of its max (room plane only).` |
| `--worker-strategy {prewarm_orbit,fork,fork_full,direct_source,worker_tool_create}` | `optional, repeatable` | `Worker creation strategy, repeatable, tried in order (default: bounded forks). Both forks require empty history or one verified seed turn. prewarm_orbit is opt-in only: its Dot quota admission rests on a client-supplied service label, recorded per worker as billing_basis=client_service_label. Also DOT_BRIDGE_WORKER_STRATEGIES (comma list).` |
| `--worker-max N` | `optional` | `Worker turns running at once per profile; turns paused on client tools and warm spares are not counted, and live workers stay under twice this (default 16, and more for more places).` |
| `--worker-turn-timeout N` | `optional, default 14400.0` | `Seconds of server time one worker turn may use; time waiting on client tools is not counted (default 14400).` |
| `--tool-deadline N` | `optional, default 7200.0` | `Seconds a paused worker turn waits for one client tool result (default 7200).` |
| `--transcript-window-share N` | `optional, default 0.5` | `Share of the worker's token window a rebuilt conversation transcript may fill (0.05..0.9, default 0.5).` |
| `--worker-environment {none,managed,pc_readonly}` | `optional, default none` | `none: client tools only. managed: Dot worker tools in its own container, client tools off. Bridge limit: one container fork per workspace member for the bridge host's OS user. The profile gate also applies. pc_readonly: read-only access through the ChatGPT Desktop exec relay outside the exec recorder. Set the root with --worker-pc-root or DOT_BRIDGE_PC_ROOT. The Dot cloud computer cannot host workers.` |
| `--worker-pc-root WORKER_PC_ROOT` | `optional` | `pc_readonly only (required there): the one project folder a remote worker may read on this PC. Never the home folder, a drive root, or a folder holding CODEX_HOME or ~/.ssh (default: DOT_BRIDGE_PC_ROOT).` |
| `--allow-environment-header` | `optional` | `Honour x-dot-bridge-environment: managed per request. The value none needs no permission.` |
| `--environment-allow-writes` | `optional` | `Managed containers: make /workspace writable on every turn (default read-only).` |
| `--environment-network` | `optional` | `Set network access for the turn sandbox. The proxy can work with this flag off. For isolation use MCP worker_spawn with environment=managed and network=false.` |
| `--no-max-models` | `optional` | `Hide -max picker entries.` |
| `--usage-passthrough` | `optional` | `Relay signed-in /backend-api/* requests and patch the usage response.` |
| `--desktop-upstream DESKTOP_UPSTREAM` | `optional, default https://chatgpt.com/backend-api` | `Base URL for signed-in requests to backend-api.` |
| `--expose-cloud-models` | `optional` | `Add <slug>-cloud entries to /v1/codex/models: the same model in a managed container.` |
| `--no-reasoning-summaries` | `optional` | `Drop worker reasoning summaries instead of streaming them as reasoning items.` |
| `--dot DOT` | `optional` | `Default Dot when using room plane.` |
| `--max-body-mib, --max-body-mb N` | `optional, default 64` | `Max HTTP JSON request body size in MiB (1..256, default 64; --max-body-mb is deprecated).` |
| `--expose-hidden-models` | `optional` | `Mark hidden models visible in GET /v1/codex/models.` |
| `--log-requests` | `optional` | `Emit zero-PII JSONL request and turn logs to stderr.` |
| `--log-file, --access-log-file LOG_FILE` | `optional` | `Append zero-PII JSONL logs here (default: CODEX_HOME/.dot_bridge/gateway-access.jsonl).` |
| `--test-faults` | `optional` | `Test-only loopback outage drill. Enable private process-local fault controls. Off by default.` |

Select `--allow-codex-credits` and repeat `--codex-model MODEL` for models that should use Codex credits. The remaining models draw on Dot credits. To keep a specific member on Dot credits, pass `--dot-model-member MODEL=PROFILE`.

Set a shared cap with `dot_bridge gateway share set --codex --max 3` (0 to 9223372036854775807). A zero or expired cap blocks new Codex admissions, as does `dot_bridge gateway share remove --codex`. Running turns keep their places through tool calls. An idle place stays reserved for 60 seconds, but another conversation takes it at once.

If every place is at work, requests wait in arrival order up to `--limit-wait`. `X-Dot-Bridge-Limit-Wait: N` sets a shorter wait in seconds, and 0 declines it. After it the answer is HTTP 429 `gateway_share_limit`. Follow `Retry-After` when present (at most 60 seconds). 

A closed cap has no Retry-After and no queue. Ask the gateway operator to reopen admissions. Local refusals before dispatch report `x-dot-bridge-billing: none`.
