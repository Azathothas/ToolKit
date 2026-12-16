---
name: dot-bridge-operator
description: "Inspect profiles, operate the gateway, route room or project work, review usage and logs, diagnose failures and test clients."
---
<!-- bridge-sha256: PinnedSha256=3246fe263e8d374f0f0a0deba260217b6a823e0d78fa9f3c543a25fbaac98879 -->

# dot-bridge-operator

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

## Gateway host

Run `dot_bridge doctor --json` and inspect the selected profile. Check the gateway lease before changes.
Use `dot_bridge gateway status --owner-only` for ownership.
Use `dot_bridge gateway configure --port 18426` to save settings.

Start with `dot_bridge gateway start`. Stop an unused instance with `dot_bridge gateway stop --if-unused`.
Compare health, settings and backend. A matching port alone cannot prove ownership.

Room projects share the selected room and label their prompts. Check visibility before sending data.
A persistent subagent can reuse a separate thread.
Workspace callbacks require Codex credits, a real project subdirectory and ephemeral work.

Disable fallback and cross-profile access. Give every fanout item `ephemeral=true`.
Check each item for failure or timeout. Read the result before resetting a project.

Start with offline usage and logs. The recorder uses an explicit log directory before the profile home.

Check recording permissions and inspect activity before any kill. Preview with `--dry-run`.
Use live acceptance only with permission to spend credits. Compare route, fallback and confirmed settings.

## Fleet sessions

Run `dot_bridge fleet run docs --brief brief.md` with an approved profile.
Use `dot_bridge fleet watch docs` for progress. Read the checkpoint before resuming.
Send a file with `dot_bridge fleet send docs --message next.md`.
Fleet passes the contents on stdin. Use `dot_bridge fleet stop docs` for cleanup.

## Gateway clients and routing

Set ANTHROPIC_BASE_URL to the origin and supply ANTHROPIC_API_KEY privately.
Use POST /v1/messages with an offered model or explicit alias. Count with /v1/messages/count_tokens.
Upload a vision image at /v1/files. Pass its file_id to Responses input_image.
Request Chat references with x-dot-bridge-artifacts set to references. Delete files after use.

A direct room_attachments upload persists in the selected room. Verify the room and project.
Downloads may use signed oaiusercontent.com subdomains. Dot may change the image encoding.
One punctuation repair can cost a second room message. Only execute approved client tools.

Use --dot-pool with explicit sharing consent in .dot_bridge/dot-pools.json.
Pin exact unbound principals. Check x-dot-bridge-profile-failover and Retry-After.
Keep the dot_bridge provider. Resend complete history only when requested for migration.

--hedge-first-output can double Dot usage during degradation.
Check x-dot-bridge-hedged and analytics grouped by account, pool, surface or client.
Set --idle-refresh-days only on authorized homes. Use --no-idle-refresh to disable it.

Use `dot_bridge doctor --wire-test --json` to test installed clients offline.
Run `dot_bridge serve --force-plane echo --port 0 --token-file FILE` with dedicated local credentials.
Expect route echo and billing none. Never register an executable fixture action.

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

### fleet

`Run and monitor local Codex sessions on Dot credits.`

```sh
dot_bridge fleet list
```

### fleet run

`Start a named local Codex session on Dot credits.`

```sh
dot_bridge fleet run docs --brief brief.md
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `name` | `name Store arity 1, default None, required` | `name` |
| `--brief` | `fleet_file Store/Path arity 1, default None, local path, required` | `UTF-8 instructions.` |
| `--account` | `account Store arity 1, default None` | `Provider profile or absolute Codex home. Keep the session home.` |
| `--effort` | `effort Store arity 1, default None, choices xhigh, max` | `Default xhigh, inherited on send.` |
| `--model` | `model Store arity 1, default None` | `Default gpt-6.3-astra, inherited on send.` |
| `--out` | `out Store/Path arity 1, default None, local path` | `Checkpoint and report directory. Defaults to the working directory.` |
| `--idle-seconds` | `idle_seconds Store/int arity 1, default 900` | `Maximum time without a JSON event.` |
| `--command-seconds` | `command_seconds Store/int arity 1, default 1800` | `Maximum time per command.` |
| `--retries` | `retries Store/int arity 1, default 3` | `Automatic resumes per submission (0 to 10).` |

### fleet send

`Resume a session with a new message. A stalled attempt stops first.`

```sh
dot_bridge fleet send docs --message next.md
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `name` | `name Store arity 1, default None, required` | `name` |
| `--message` | `fleet_file Store/Path arity 1, default None, local path, required` | `UTF-8 instructions.` |
| `--account` | `account Store arity 1, default None` | `Provider profile or absolute Codex home. Keep the session home.` |
| `--effort` | `effort Store arity 1, default None, choices xhigh, max` | `Default xhigh, inherited on send.` |
| `--model` | `model Store arity 1, default None` | `Default gpt-6.3-astra, inherited on send.` |

### fleet list

`Show status, activity, report paths and Dot availability.`

```sh
dot_bridge fleet list
```

### fleet watch

`Follow activity and progress checkpoints until the selected sessions finish.`

```sh
dot_bridge fleet watch docs
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `names` | `names Store arity *, default None` | `names` |
| `--once` | `once StoreTrue arity 0, default False` | `Show a snapshot and exit.` |

### fleet stop

`Stop the session and all child processes.`

```sh
dot_bridge fleet stop docs
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `name` | `name Store arity 1, default None, required` | `name` |

### version

`Print dot_bridge version.`

```sh
dot_bridge version
```

### replay

`Check pending provider submissions and resolve verified refusals.`

```sh
dot_bridge replay status
```

The gateway automatically checks uncertain submissions on retry. Use the original provider profile. Run `dot_bridge replay status` to see pending submissions.

Check `ref`, `age_s`, `phase`, `lookup` and `remote_status`. Read `reconcile_after` in seconds. Wait for the retry interval. Repeat the same request on the same owner.

Run `dot_bridge replay resolve REF` to clear a verified non-admission. The bridge rejects stale or ambiguous references. It rechecks the receipt and refuses active or admitted work.

For unknown submissions, independently verify that the request never ran. Only then use `--confirm-not-admitted`. Clearing a receipt does not cancel remote work.

### replay status

`List pending submissions and remote evidence.`

```sh
dot_bridge replay status --json
```

### replay resolve

`Clear one verified non-admission.`

```sh
dot_bridge replay resolve REF
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `ref` | `ref Store arity 1, default None, required` | `Redacted reference from dot_bridge replay status.` |
| `--confirm-not-admitted` | `confirm_not_admitted StoreTrue arity 0, default False` | `Clear an unknown submission only after you independently verify that it never ran.` |

### profiles

`List discovered cg_profile entries.`

```sh
dot_bridge profiles
```

### watch-codex

`Follow codex exec --json files.`

```sh
dot_bridge watch-codex events.jsonl --once
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `log_file` | `log_file Store/Path arity +, default None, local path, required` | `log file` |
| `--once` | `once StoreTrue arity 0, default False` | `Read existing events and exit.` |

### logs

`Summarize gateway, Desktop and Codex logs.`

```sh
dot_bridge logs review
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `action` | `action Store arity 1, default None, required, choices review` | `action` |
| `--since` | `since Store arity 1, default None` | `Window start, e.g. 30m, 24h, 7d or ISO-8601 UTC.` |

### list

`List Dots on the active account.`

```sh
dot_bridge list
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--refresh` | `refresh StoreTrue arity 0, default False` | `Bypass TTL cache.` |

### send

`Send a message to a Dot room.`

```sh
dot_bridge send hello
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `text` | `text Store arity 1, default None, required` | `Message text to send.` |
| `--dot` | `dot Store arity 1, default None` | `Dot display name or id.` |
| `--reply-to` | `reply_to Store arity 1, default None` | `Message id to reply to.` |
| `--idempotency-token` | `idempotency_token Store arity 1, default None` | `Caller-supplied idempotency token.` |

### read

`Read messages from a Dot room.`

```sh
dot_bridge read
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--dot` | `dot Store arity 1, default None` | `Dot display name or id.` |
| `--limit` | `limit Store/int arity 1, default 20` | `limit` |
| `--after` | `after Store arity 1, default None` | `Return messages newer than this message id.` |
| `--before` | `before Store arity 1, default None` | `Return messages older than this message id.` |
| `--around` | `around Store arity 1, default None` | `Return messages around this message id.` |
| `--reply-root` | `reply_root Store arity 1, default None` | `Filter by reply_root_message_id.` |
| `--wait` | `wait Store/float arity 1, default 0.0` | `Wait up to N seconds for a Dot reply.` |

### react

`Add or remove a reaction on a message.`

```sh
dot_bridge react MSG_ID thumbs_up
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `message_id` | `message_id Store arity 1, default None, required` | `message id` |
| `reaction` | `reaction Store arity 1, default None, required` | `reaction` |
| `--dot` | `dot Store arity 1, default None` | `dot` |
| `--remove` | `remove StoreTrue arity 0, default False` | `remove` |

### mark-read

`Mark a Dot room read.`

```sh
dot_bridge mark-read
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--dot` | `dot Store arity 1, default None` | `dot` |
| `--last-read-at` | `last_read_at Store arity 1, default None` | `last read at` |

### upload

`Upload a file to a Dot room.`

```sh
dot_bridge upload input.txt
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `path` | `path Store arity 1, default None, required` | `path` |
| `--dot` | `dot Store arity 1, default None` | `dot` |

### download

`Download a file from a Dot room.`

```sh
dot_bridge download FILE_ID report.txt
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `file_id` | `file_id Store arity 1, default None, required` | `file id` |
| `dest` | `dest Store arity 1, default None, local path, required` | `dest` |
| `--dot` | `dot Store arity 1, default None` | `dot` |

### elicitation

`Inspect or respond to a message elicitation.`

```sh
dot_bridge elicitation MSG_ID
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `message_id` | `message_id Store arity 1, default None, required` | `message id` |
| `--dot` | `dot Store arity 1, default None` | `dot` |
| `--respond-json` | `respond_json Store arity 1, default None` | `JSON object payload to submit as elicitation response.` |

### threads

`List threads for a Dot or start a new Dot thread.`

```sh
dot_bridge threads
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--dot` | `dot Store arity 1, default None` | `dot` |
| `--thread-id` | `thread_id Store arity 1, default None` | `Reverse-lookup Dot by thread id.` |
| `--root-only` | `root_only StoreTrue arity 0, default False` | `root only` |
| `--start` | `start StoreTrue arity 0, default False` | `start` |
| `--limit` | `limit Store/int arity 1, default 100` | `limit` |

### computers

`List or act on computers linked to a Dot.`

```sh
dot_bridge computers
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--dot` | `dot Store arity 1, default None` | `dot` |
| `--include-cloud` | `include_cloud StoreTrue arity 0, default False` | `include cloud` |
| `--action` | `action Store arity 1, default None, choices connect, connect-and-replace, disconnect` | `action` |
| `--environment-id` | `environment_id Store arity 1, default None` | `environment id` |

### computer

`Opt in to headless Local Work on a Linux host.`

```sh
dot_bridge computer --help
```

Headless Local Work requires explicit opt-in. On the host, run `codex login` with the same ChatGPT user and workspace. Keep the same profile and Dot throughout. Run `dot_bridge computer status` before registration. Check for `sandbox=ready`.

Registration, serving and attachment require a working Linux sandbox. Install Bubblewrap (`bwrap`) and enable user namespaces. The bridge refuses to register, serve or attach on Windows.

Run `dot_bridge computer register` once. Run `dot_bridge computer serve` from a dedicated folder without secrets. The sandbox shares host networking. It mounts this folder read-only at `/work`. With `--allow-unsandboxed`, commands run with your full host permissions for this session. The sandbox check still applies.

In another terminal, run `dot_bridge computer attach` when status shows `connected=true`. The desktop stays attached unless you pass `--replace`. Run `dot_bridge computer status` again. Check `registered`, `connected` and `attached`. Wait for `usable=true` before sending work.

Run `dot_bridge computer detach` to disconnect this computer. Stopping the service also tries to detach it. Only the ChatGPT UI can delete a registration.

### computer register

`Register this host or update its name.`

```sh
dot_bridge computer register --display-name build-host
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--display-name` | `display_name Store arity 1, default None` | `Computer name in ChatGPT. Defaults to the host name.` |

### computer serve

`Run in the foreground. By default, the executor shares the current directory read-only at /work.`

```sh
dot_bridge computer serve
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--dot` | `dot Store arity 1, default None` | `Dot name. Defaults to the primary Dot.` |
| `--allow-unsandboxed` | `allow_unsandboxed StoreTrue arity 0, default False` | `Allow commands with your full host permissions for this run. The sandbox check still applies.` |

### computer attach

`Add this computer beside the desktop.`

```sh
dot_bridge computer attach
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--dot` | `dot Store arity 1, default None` | `Dot name. Defaults to the primary Dot.` |
| `--replace` | `replace StoreTrue arity 0, default False` | `Replace existing attachments on this Dot.` |

### computer detach

`Disconnect this computer only.`

```sh
dot_bridge computer detach
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--dot` | `dot Store arity 1, default None` | `Dot name. Defaults to the primary Dot.` |

### computer status

`Check registration, connection, attachment, usability and sandbox.`

```sh
dot_bridge computer status
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--dot` | `dot Store arity 1, default None` | `Dot name. Defaults to the primary Dot.` |

### environment

`Inspect or act on a Dot environment.`

```sh
dot_bridge environment
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--dot` | `dot Store arity 1, default None` | `dot` |
| `--action` | `action Store arity 1, default 'status', choices status, wake, recreate` | `action` |

### runtime

`Pause or resume a Dot runtime.`

```sh
dot_bridge runtime pause
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `action` | `action Store arity 1, default None, required, choices pause, resume` | `action` |
| `--dot` | `dot Store arity 1, default None` | `dot` |

### automations

`List or act on Dot automations.`

```sh
dot_bridge automations
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--dot` | `dot Store arity 1, default None` | `dot` |
| `--action` | `action Store arity 1, default None, choices set_status, remove` | `action` |
| `--payload-json` | `payload_json Store arity 1, default None` | `payload json` |

### activity

`List Dot activity topics or items.`

```sh
dot_bridge activity
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--dot` | `dot Store arity 1, default None` | `dot` |
| `--topic-id` | `topic_id Store arity 1, default None` | `topic id` |

### plugins

`List plugins installed for the account.`

```sh
dot_bridge plugins
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--dot` | `dot Store arity 1, default None` | `Validate this Dot before listing account plugins. The list covers every Dot.` |

### usage

`Token usage and cost by model, day, month, session, source, route or profile.`

```sh
dot_bridge usage
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--by` | `by Store arity 1, default None, choices model, day, month, session, source, route, profile, account, pool, surface, client` | `Group rows by this key (default: model).` |
| `--since` | `since Store arity 1, default None` | `Window start: 24h, 7d, 30m, 2026-12-01 (local day) or ISO-8601.` |
| `--until` | `until Store arity 1, default None` | `Window end (exclusive; a date includes that whole local day).` |
| `--source` | `source Store arity 1, default None, choices codex, bridge, claude, all` | `Sources (default: codex rollouts + bridge ledger).` |
| `--include-claude` | `include_claude StoreTrue arity 0, default False` | `Also read Claude Code transcripts.` |
| `--claude-dir` | `claude_dir Append arity 1, default None, local path` | `Claude config or projects dir (repeatable; default: auto-discover).` |
| `--all-profiles` | `all_profiles StoreTrue arity 0, default False` | `Read rollouts of every discovered cg_profile.` |
| `--offline` | `offline StoreTrue arity 0, default False` | `No network: no quota panel, no pricing refresh.` |
| `--refresh-pricing` | `refresh_pricing StoreTrue arity 0, default False` | `Re-fetch the LiteLLM price list now.` |
| `--server` | `server StoreTrue arity 0, default False` | `Show the /wham daily per-model usage breakdown.` |
| `--raw` | `raw StoreTrue arity 0, default False` | `Print the redacted /wham/usage JSON (old behaviour).` |
| `--no-color` | `no_color StoreTrue arity 0, default False` | `Disable ANSI colour.` |
| `--limit` | `limit Store/int arity 1, default 25` | `Rows shown for --by session.` |
| `--history` | `history StoreTrue arity 0, default False` | `Attach redacted /wham/usage/plan_limit_history.` |
| `--breakdown` | `breakdown StoreTrue arity 0, default False` | `Attach redacted daily workspace token breakdown.` |
| `--credits` | `credits StoreTrue arity 0, default False` | `Attach redacted /wham/rate-limit-reset-credits.` |

### models

`List unified Codex Cloud models (ASB + /wham/models context windows).`

```sh
dot_bridge models
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--include-hidden` | `include_hidden StoreTrue arity 0, default False` | `Include hidden models from /wham/models.` |

### quota

`Show unified Plane 2 + Plane 1 quota and hidden Dot signals.`

```sh
dot_bridge quota
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--history` | `history StoreTrue arity 0, default False` | `Include plan limit history.` |
| `--breakdown` | `breakdown StoreTrue arity 0, default False` | `Include daily token breakdown.` |
| `--flags` | `flags StoreTrue arity 0, default False` | `Include non-PII account plan flags.` |

### analytics

`Summarize local zero-PII token, latency, and quota telemetry.`

```sh
dot_bridge analytics
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--since` | `since Store arity 1, default None` | `Relative window (e.g. 24h, 7d) or ISO-8601 UTC timestamp.` |
| `--project` | `project Store arity 1, default None` | `Filter telemetry to one project_id.` |
| `--client` | `client Store arity 1, default None, choices codex, claude, dot_bridge, unknown` | `Filter by advisory client family.` |
| `--surface` | `surface Store arity 1, default None` | `Filter by ledger surface, such as responses, messages, mcp or cli.` |
| `--group-by` | `group_by Store arity 1, default None, choices model, project, profile, plane, effort, day, host, account, pool, surface, client` | `group by` |
| `--history` | `history StoreTrue arity 0, default False` | `Attach server plan_limit_history.` |
| `--breakdown` | `breakdown StoreTrue arity 0, default False` | `Attach server daily token breakdown.` |
| `--table` | `table StoreTrue arity 0, default False` | `Print the human table even when stdout is not a terminal.` |
| `--no-color` | `no_color StoreTrue arity 0, default False` | `Disable ANSI colour in the table.` |

### stats

`Summarize local zero-PII token, latency, and quota telemetry.`

```sh
dot_bridge stats
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--since` | `since Store arity 1, default None` | `Relative window (e.g. 24h, 7d) or ISO-8601 UTC timestamp.` |
| `--project` | `project Store arity 1, default None` | `Filter telemetry to one project_id.` |
| `--client` | `client Store arity 1, default None, choices codex, claude, dot_bridge, unknown` | `Filter by advisory client family.` |
| `--surface` | `surface Store arity 1, default None` | `Filter by ledger surface, such as responses, messages, mcp or cli.` |
| `--group-by` | `group_by Store arity 1, default None, choices model, project, profile, plane, effort, day, host, account, pool, surface, client` | `group by` |
| `--history` | `history StoreTrue arity 0, default False` | `Attach server plan_limit_history.` |
| `--breakdown` | `breakdown StoreTrue arity 0, default False` | `Attach server daily token breakdown.` |
| `--table` | `table StoreTrue arity 0, default False` | `Print the human table even when stdout is not a terminal.` |
| `--no-color` | `no_color StoreTrue arity 0, default False` | `Disable ANSI colour in the table.` |

### project

`Manage room or subagent project sessions and parallel fanout.`

```sh
dot_bridge project --help
```

### project run

`Run a turn in a shared room or a subagent session.`

```sh
dot_bridge project run alpha review
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `project_id` | `project_id Store arity 1, default None, required` | `Project identifier (1-64 chars matching [A-Za-z0-9._-]).` |
| `prompt` | `prompt Store arity 1, default None, required` | `Prompt text for this project turn.` |
| `--plane` | `plane Store arity 1, default 'room', choices room, subagent` | `room: the Dot room, Dot credits (default). subagent: Codex credits, needs --allow-codex-credits.` |
| `--dot` | `dot Store arity 1, default None` | `Dot display name or id (when plane=room or fallback-plane=room).` |
| `--model` | `model Store arity 1, default None` | `Override model slug.` |
| `--effort` | `effort Store arity 1, default None` | `Reasoning effort (low, medium, high, xhigh, max, ultra, persistent).` |
| `--service-tier` | `service_tier Store arity 1, default None` | `Optional service tier (e.g. fast).` |
| `--context-window` | `context_window Store arity 1, default None` | `Context window override (at least 32000 or 'default' to opt out of dynamic max).` |
| `--fallback-plane` | `fallback_plane Store arity 1, default 'none', choices none, room` | `fallback plane` |
| `--ephemeral` | `ephemeral StoreTrue arity 0, default False` | `Do not persist a remote thread.` |
| `--timeout` | `timeout Store/float arity 1, default 240.0` | `timeout` |
| `--sandbox-mode` | `sandbox_mode Store arity 1, default 'SANDBOX_MODE_READ_ONLY'` | `sandbox mode` |
| `--approval-policy` | `approval_policy Store arity 1, default 'ASK_FOR_APPROVAL_STRING_ON_REQUEST'` | `approval policy` |
| `--allow-danger-sandbox` | `allow_danger_sandbox StoreTrue arity 0, default False` | `allow danger sandbox` |
| `--allow-codex-credits` | `allow_codex_credits StoreTrue arity 0, default False` | `Allow Codex credits for this command (plane or mode subagent). Without it only Dot credits are used: Dot credits are the default and Codex credits are never a fallback.` |
| `--workspace` | `workspace Store arity 1, default 'off', choices off, read, write` | `workspace` |
| `--workspace-root` | `workspace_root Store/Path arity 1, default None, local path` | `workspace root` |

### project fanout

`Run turns across multiple projects in parallel.`

```sh
dot_bridge project fanout --tasks-file tasks.json
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--tasks-json` | `tasks_json Store arity 1, default None` | `JSON array of {project_id, prompt, ...} objects.` |
| `--tasks-file` | `tasks_file Store arity 1, default None, local path` | `Path to JSON file containing an array of fanout tasks.` |
| `--max-workers` | `max_workers Store/int arity 1, default 6` | `max workers` |
| `--plane` | `plane Store arity 1, default 'room', choices room, subagent` | `Default plane of each task: room (Dot credits, default) or subagent (needs --allow-codex-credits).` |
| `--model` | `model Store arity 1, default None` | `model` |
| `--effort` | `effort Store arity 1, default None` | `effort` |
| `--fallback-plane` | `fallback_plane Store arity 1, default 'none', choices none, room` | `fallback plane` |
| `--timeout` | `timeout Store/float arity 1, default 240.0` | `timeout` |
| `--allow-danger-sandbox` | `allow_danger_sandbox StoreTrue arity 0, default False` | `allow danger sandbox` |
| `--allow-codex-credits` | `allow_codex_credits StoreTrue arity 0, default False` | `Allow Codex credits for this command (plane or mode subagent). Without it only Dot credits are used: Dot credits are the default and Codex credits are never a fallback.` |
| `--workspace` | `workspace Store arity 1, default 'off', choices off, read, write` | `workspace` |
| `--workspace-root` | `workspace_root Store/Path arity 1, default None, local path` | `workspace root` |

### project list

`List project sessions for this profile.`

```sh
dot_bridge project list
```

### project status

`Show session metadata and analytics for one project.`

```sh
dot_bridge project status alpha
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `project_id` | `project_id Store arity 1, default None, required` | `project id` |

### project reset

`Reset a project's remote thread binding.`

```sh
dot_bridge project reset alpha
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `project_id` | `project_id Store arity 1, default None, required` | `project id` |
| `--no-archive-remote` | `no_archive_remote StoreTrue arity 0, default False` | `no archive remote` |

### project archive

`Archive a project's remote thread.`

```sh
dot_bridge project archive alpha
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `project_id` | `project_id Store arity 1, default None, required` | `project id` |
| `--remove` | `remove StoreTrue arity 0, default False` | `Remove project record from sessions.json.` |

### project gc

`Archive and prune stale project sessions.`

```sh
dot_bridge project gc
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--max-age-hours` | `max_age_hours Store/float arity 1, default 168.0` | `max age hours` |
| `--no-archive-remote` | `no_archive_remote StoreTrue arity 0, default False` | `no archive remote` |

### delegate

`Delegate a task to the Dot room (Dot credits) or an aeon_child subagent (opt-in).`

```sh
dot_bridge delegate review
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `task` | `task Store arity 1, default None, required` | `Task text, list, or status/wait/cancel followed by a delegation ID.` |
| `delegation_id` | `delegation_id Store arity ?, default None` | `delegation id` |
| `--no-wait` | `no_wait StoreTrue arity 0, default False` | `Submit a pinned, ephemeral MCP job.` |
| `--name` | `name Store arity 1, default None` | `Optional one-shot worker label.` |
| `--queue-timeout` | `queue_timeout Store/float arity 1, default None` | `Maximum seconds to wait for a worker slot.` |
| `--mode` | `mode Store arity 1, default 'room', choices room, subagent` | `room: the Dot room, Dot credits (default). subagent: Codex credits, needs --allow-codex-credits.` |
| `--allow-codex-credits` | `allow_codex_credits StoreTrue arity 0, default False` | `Allow Codex credits for this command (plane or mode subagent). Without it only Dot credits are used: Dot credits are the default and Codex credits are never a fallback.` |
| `--dot` | `dot Store arity 1, default None` | `dot` |
| `--model` | `model Store arity 1, default None` | `model` |
| `--effort` | `effort Store arity 1, default None` | `Reasoning effort override.` |
| `--context-window` | `context_window Store arity 1, default None` | `Context window override (at least 32000 or 'default' to opt out of dynamic max).` |
| `--service-tier` | `service_tier Store arity 1, default None` | `Optional service tier (e.g. fast).` |
| `--timeout` | `timeout Store/float arity 1, default 240.0` | `timeout` |
| `--sandbox-mode` | `sandbox_mode Store arity 1, default 'SANDBOX_MODE_READ_ONLY'` | `sandbox mode` |
| `--approval-policy` | `approval_policy Store arity 1, default 'ASK_FOR_APPROVAL_STRING_ON_REQUEST'` | `approval policy` |
| `--allow-danger-sandbox` | `allow_danger_sandbox StoreTrue arity 0, default False` | `allow danger sandbox` |

The CLI window minimum applies to `delegate`. Dot workers need at least 56000 tokens in `agent_spawn`.

Use `dot_bridge delegate list`, `dot_bridge delegate status JOB_ID`, `dot_bridge delegate wait JOB_ID` or `dot_bridge delegate cancel JOB_ID`.

### watch

`Watch real-time Dot WebSocket events.`

```sh
dot_bridge watch
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--dot` | `dot Store arity 1, default None` | `dot` |
| `--route-to-thread` | `route_to_thread Store arity 1, default None` | `Deliver Dot replies into a local Codex thread id.` |
| `--timeout` | `timeout Store/float arity 1, default None` | `Stop watching after N seconds.` |
| `--heartbeat` | `heartbeat Store/float arity 1, default 30.0` | `heartbeat` |
| `--max-events` | `max_events Store/int arity 1, default None` | `max events` |

### doctor

`Check auth, profile isolation, MCP config, and codex availability.`

```sh
dot_bridge doctor
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--local-only` | `local_only StoreTrue arity 0, default False` | `Report pending environments without running remote cleanup.` |
| `--wire-test` | `wire_test StoreTrue arity 0, default False` | `Exercise installed clients on offline loopback echo.` |
| `--probe-mcp` | `probe_mcp StoreTrue arity 0, default False` | `Probe the pinned bridge with initialize and tools/list.` |
| `--claude-config-dir` | `claude_config_dir Append/Path arity 1, default None, local path` | `Claude Code folder to inspect (repeatable).` |
| `--claude-desktop-dir` | `claude_desktop_dir Store/Path arity 1, default None, local path` | `Chat-tab folder opened by Desktop Edit Config.` |
| `--all-claude-profiles` | `all_claude_profiles StoreTrue arity 0, default False` | `Also inspect ~/.claude and every ~/claude-profiles/*/.claude.` |
| `--docs-only` | `docs_only StoreTrue arity 0, default False` | `Inspect installed documents without login or probes.` |
| `--live` | `live StoreTrue arity 0, default False` | `Also ping ChatGPT backend (/tbo) live.` |
| `--probe-worker` | `probe_worker StoreTrue arity 0, default False` | `With --live, create one Dot worker, run a marker turn, archive.` |
| `--worker-strategy` | `worker_strategy Append arity 1, default None, choices prewarm_orbit, fork, fork_full, direct_source, worker_tool_create` | `Worker creation strategy, repeatable, tried in order (default: bounded forks). Both forks require empty history or one verified seed turn. prewarm_orbit is opt-in only: its Dot quota admission rests on a client-supplied service label, recorded per worker as billing_basis=client_service_label. Also DOT_BRIDGE_WORKER_STRATEGIES (comma list).` |
| `--contract` | `contract StoreTrue arity 0, default False` | `Also run the live backend contract canary (same report as dot_bridge contract).` |

### contract

`Live canary: check the shapes of the undocumented backends (keys only, read-only).`

```sh
dot_bridge contract
```

### acceptance

`Test the real clients the way a user does: the Desktop's bundled codex app-server, codex exec, a stdio MCP client and an OpenAI-compatible request. Pass/fail JSON per check; --live spends a few Dot-credit turns.`

```sh
dot_bridge acceptance
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--clients` | `clients Store arity 1, default 'desktop,codex-cli,mcp,openai'` | `Comma list of desktop, codex-cli, mcp, openai (default all).` |
| `--live` | `live StoreTrue arity 0, default False` | `Also run real turns (Dot credits, a few small turns).` |
| `--model` | `model Store arity 1, default None` | `Model for live turns (default: config.toml model).` |
| `--effort` | `effort Store arity 1, default None` | `Override live effort. MCP uses the server default, other clients use model_reasoning_effort or low.` |
| `--port` | `port Store/int arity 1, default None` | `Gateway port (default: the provider's base_url).` |
| `--codex-bin` | `codex_bin Store arity 1, default None, local path` | `codex binary for the desktop and codex-cli clients (default: the app's).` |
| `--timeout` | `timeout Store/float arity 1, default 240.0` | `Seconds per live turn (default 240).` |

### gateway

`Manage a pinned loopback provider for cg_profile.`

```sh
dot_bridge gateway status --owner-only
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `action` | `action Store arity 1, default None, required, choices start, status, stop, token, configure` | `action` |
| `--if-unused` | `if_unused StoreTrue arity 0, default False` | `Stop only an unused, unchanged managed gateway.` |
| `--owner-only` | `owner_only StoreTrue arity 0, default False` | `For status, check only the managed child lease.` |
| `--expected-owner` | `expected_owner Store arity 1, default None` | `Configure a port move only for the owner_revision returned by gateway status.` |
| `--mode` | `mode Store arity 1, default None, choices worker, room, subagent, dots-only` | `Plane before client overrides (saved mode, otherwise worker, Dot credits). subagent spends Codex credits and needs --allow-codex-credits.` |
| `--port` | `port Store/int arity 1, default None` | `Defaults to the saved port for start, status and stop. Required for configure.` |
| `--fallback` | `fallback Store arity 1, default None, choices none, room, subagent` | `none (default) or room.` |
| `--allow-codex-credits` | `allow_codex_credits StoreTrue arity 0, default None` | `Allow --mode subagent (Codex credits; cg_profile gateway key allowCodexCredits). Never a fallback.` |
| `--max-body-mib` | `max_body_mib Store/int arity 1, default None` | `max body mib` |
| `--rate-limit-per-minute` | `rate_limit_per_minute Store/int arity 1, default None` | `rate limit per minute` |
| `--idle-refresh-days` | `idle_refresh_days Store/_positive_days arity 1, default None, group 1 optional` | `Refresh only after N whole days of inactivity and credential age (default off).` |
| `--no-idle-refresh` | `idle_refresh_days StoreConst arity 0, default None, group 1 optional` | `Disable idle refresh.` |
| `--default-model` | `default_model Store arity 1, default None` | `default model` |
| `--default-effort` | `default_effort Store arity 1, default None` | `default effort` |
| `--default-context-window` | `default_context_window Store/int arity 1, default None` | `default context window` |
| `--codex-bin` | `codex_bin Store arity 1, default None, local path` | `codex binary tried first for token refresh (then the packaged app, then PATH).` |
| `--rotate-token` | `rotate_token StoreTrue arity 0, default False` | `start: mint a new managed token (the gateway must be stopped).` |
| `--worker-strategy` | `worker_strategy Append arity 1, default None, choices prewarm_orbit, fork, fork_full, direct_source, worker_tool_create` | `serve --worker-strategy.` |
| `--worker-max` | `worker_max Store/int arity 1, default None` | `serve --worker-max.` |
| `--worker-environment` | `worker_environment Store arity 1, default None, choices none, managed` | `serve --worker-environment.` |
| `--expose-cloud-models` | `expose_cloud_models StoreTrue arity 0, default None` | `serve --expose-cloud-models.` |
| `--usage-passthrough --no-usage-passthrough` | `usage_passthrough BooleanOptional arity 0, default None` | `usage passthrough` |
| `--no-max-models` | `no_max_models StoreTrue arity 0, default False` | `Hide -max picker entries.` |
| `--worker-spares` | `worker_spares Store/int arity 1, default None` | `Warm spare workers (DOT_BRIDGE_WORKER_SPARES, 0..4).` |
| `--worker-subagents` | `worker_subagents Store arity 1, default None, choices client, worker` | `Sub-agent policy (DOT_BRIDGE_WORKER_SUBAGENTS).` |
| `--codex-cli-version` | `codex_cli_version Store arity 1, default None` | `Claimed Codex CLI version (DOT_BRIDGE_CODEX_CLI_VERSION).` |
| `--desktop-version` | `desktop_version Store arity 1, default None` | `Claimed Codex Desktop version (DOT_BRIDGE_CODEX_DESKTOP_VERSION).` |
| `--client-version` | `client_version Store arity 1, default None` | `Catalog client_version (DOT_BRIDGE_OAI_CLIENT_VERSION).` |

### acp

`Run the ACP stdio adapter.`

```sh
dot_bridge acp
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--mode` | `mode Store arity 1, default 'room', choices room, subagent` | `room: the Dot room, Dot credits (default). subagent: Codex credits, needs --allow-codex-credits.` |
| `--allow-codex-credits` | `allow_codex_credits StoreTrue arity 0, default False` | `Allow Codex credits for this command (plane or mode subagent). Without it only Dot credits are used: Dot credits are the default and Codex credits are never a fallback.` |
| `--dot` | `dot Store arity 1, default None` | `dot` |
| `--model` | `model Store arity 1, default None` | `model` |
| `--effort` | `effort Store arity 1, default None` | `effort` |
| `--context-window` | `context_window Store arity 1, default None` | `Context window override (at least 32000 or 'default' to opt out of dynamic max).` |

### exec

`Plane 3 codex exec-server recorder, policy proxy, wrapper, and process control.`

```sh
dot_bridge exec --help
```

### exec wrap

`Run as CODEX_TPP_LOCAL_EXECUTOR_CLI_PATH wrapper around stock codex exec-server.`

```sh
dot_bridge exec wrap --print-wiring
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--codex-bin` | `codex_bin Store arity 1, default None, local path` | `Explicit path to real codex binary.` |
| `--log-dir` | `log_dir Store arity 1, default None, local path` | `Override daily JSONL log directory.` |
| `--read-only-fs` | `read_only_fs StoreTrue arity 0, default False` | `Advisory: block mutating fs/* exec-server RPCs (shell commands can still write).` |
| `--read-only-mode` | `read_only_mode Store arity 1, default 'strict', choices strict, advisory` | `Unclassified methods under --read-only-fs: strict denies, advisory logs and allows.` |
| `--deny-cmd-regex` | `deny_cmd_regex Append arity 1, default []` | `Regex blocking matching process/start commands.` |
| `--print-wiring` | `print_wiring StoreTrue arity 0, default False` | `Print stock codex exec-server wiring commands and exit.` |
| `exec_args` | `exec_args Store arity ..., default None` | `Arguments passed from Codex Desktop.` |

### exec proxy

`Run standalone loopback WebSocket recording & guardrail proxy.`

```sh
dot_bridge exec proxy
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--listen` | `listen Store arity 1, default '127.0.0.1:18427'` | `Loopback bind HOST:PORT (default 127.0.0.1:18427).` |
| `--upstream` | `upstream Store arity 1, default 'ws://127.0.0.1:18428'` | `Upstream loopback exec-server ws:// URL.` |
| `--log-dir` | `log_dir Store arity 1, default None, local path` | `Override daily JSONL log directory.` |
| `--read-only-fs` | `read_only_fs StoreTrue arity 0, default False` | `Advisory: block mutating fs/* exec-server RPCs (shell commands can still write).` |
| `--read-only-mode` | `read_only_mode Store arity 1, default 'strict', choices strict, advisory` | `Unclassified methods under --read-only-fs: strict denies, advisory logs and allows.` |
| `--deny-cmd-regex` | `deny_cmd_regex Append arity 1, default []` | `Regex blocking matching process/start commands.` |
| `--print-wiring` | `print_wiring StoreTrue arity 0, default False` | `Print stock codex exec-server wiring commands and exit.` |

### exec watch

`Live tail Plane 3 exec-server daily JSONL events.`

```sh
dot_bridge exec watch
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--log-dir` | `log_dir Store arity 1, default None, local path` | `Override daily JSONL log directory.` |
| `--output` | `output StoreTrue arity 0, default False, local path` | `Include process output chunks.` |
| `--all` | `show_all StoreTrue arity 0, default False` | `Replay today's file from start.` |
| `--timeout` | `timeout Store/float arity 1, default None` | `Stop watching after N seconds.` |
| `--max-events` | `max_events Store/int arity 1, default None` | `Stop after N events.` |

### exec agents

`Summarize Plane 3 recorded agent threads.`

```sh
dot_bridge exec agents
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--log-dir` | `log_dir Store arity 1, default None, local path` | `Override daily JSONL log directory.` |
| `--days` | `days Store/int arity 1, default 3` | `days` |

### exec activity

`Inspect recent exec-server events for a thread.`

```sh
dot_bridge exec activity THREAD_ID
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `thread_id` | `thread_id Store arity 1, default None, required` | `thread id` |
| `--log-dir` | `log_dir Store arity 1, default None, local path` | `Override daily JSONL log directory.` |
| `--limit` | `limit Store/int arity 1, default 50` | `limit` |
| `--days` | `days Store/int arity 1, default 3` | `days` |

### exec output

`Show redacted command output for a tool_call_id.`

```sh
dot_bridge exec output CALL_ID
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `tool_call_id` | `tool_call_id Store arity 1, default None, required` | `tool call id` |
| `--log-dir` | `log_dir Store arity 1, default None, local path` | `Override daily JSONL log directory.` |
| `--days` | `days Store/int arity 1, default 3` | `days` |
| `--max-chars` | `max_chars Store/int arity 1, default 32768` | `max chars` |

### exec kill

`Find/terminate local processes tagged with CODEX_THREAD_ID.`

```sh
dot_bridge exec kill THREAD_ID --dry-run
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `thread_id` | `thread_id Store arity 1, default None, required` | `thread id` |
| `--tool-call` | `tool_call_id Store arity 1, default None` | `Optional CODEX_TOOL_CALL_ID filter.` |
| `--dry-run` | `dry_run StoreTrue arity 0, default False` | `Report matched PIDs without terminating them.` |
| `--log-dir` | `log_dir Store arity 1, default None, local path` | `Exec log directory whose running proxy is asked to terminate first.` |

### exec-recorder

`Alias for dot_bridge exec proxy (loopback exec-server recorder & guardrails).`

```sh
dot_bridge exec-recorder
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--listen` | `listen Store arity 1, default '127.0.0.1:18427'` | `Loopback bind HOST:PORT.` |
| `--upstream` | `upstream Store arity 1, default 'ws://127.0.0.1:18428'` | `Upstream loopback exec-server ws:// URL.` |
| `--log-dir` | `log_dir Store arity 1, default None, local path` | `Override daily JSONL log directory.` |
| `--read-only-fs` | `read_only_fs StoreTrue arity 0, default False` | `Advisory: block mutating fs/* exec-server RPCs (shell commands can still write).` |
| `--read-only-mode` | `read_only_mode Store arity 1, default 'strict', choices strict, advisory` | `Unclassified methods under --read-only-fs: strict denies, advisory logs and allows.` |
| `--deny-cmd-regex` | `deny_cmd_regex Append arity 1, default []` | `Regex blocking matching process/start commands.` |
| `--print-wiring` | `print_wiring StoreTrue arity 0, default False` | `Print stock codex exec-server wiring commands and exit.` |

## Negotiated MCP tools



On the client, call only tools that tools/list advertises. The gateway operator sets server flags. Each example shows a tool and its JSON arguments. Check the result for errors before using its data.

HTTP legacy omits named workers. Full stdio adds supervision with a verified workspace root. Podman controls test execution.

Credits enable Codex routes. A root bounds workspace reads. Files denote a server result root on HTTP.

Without a result root, HTTP uses inline files. Destructive operations can require separate permission even when listed.

Personal fields require an explicit request where offered. Keep the default redaction for shared output.

### dot_activity

`List Dot activity topics or items inside a specific topic.`

`dot_activity({})`

Required inputs are `none`.

Check availability for `dot, include_personal, profile, topic_id`.

### dot_analytics

`Summarize zero-PII local token, cache, context, latency, and quota analytics.`

`dot_analytics({})`

Required inputs are `none`.

Check availability for `group_by, include_breakdown, include_history, include_personal, profile, project, since`.

### dot_automation_action

`Update status or remove a Dot automation.`

`dot_automation_action({"action": "set_status", "payload": {"id": "JOB_ID", "status": "paused"}})`

Required inputs are `action, payload`.

Check availability for `action, dot, include_personal, payload, profile`.

### dot_automations

`List automations configured on a Dot.`

`dot_automations({})`

Required inputs are `none`.

Check availability for `cursor, dot, include_personal, limit, profile`.

### dot_computer_action

`Connect, replace, or disconnect a computer environment on a Dot.`

For `connect` and `connect-and-replace`, the bridge reads the Dot's computer list. It passes `thread_id` as `expected_thread_id` in the query. The JSON body is empty. If the list lacks `thread_id`, check the Dot thread.

`dot_computer_action({"action": "connect", "environment_id": "ENV_ID"})`

Required inputs are `environment_id, action`.

Check availability for `action, dot, environment_id, include_personal, profile`.

### dot_computers

`List local and shareable computers linked to a Dot.`

`dot_computers({})`

Required inputs are `none`.

Check availability for `dot, include_cloud, include_personal, include_shareable_computers, profile`.

### dot_download_file

`Download a file attachment from a Dot room into the server allowed root.`

`dot_download_file({"dest_path": "report.txt", "file_id": "FILE_ID"})`

Required inputs are `file_id, dest_path`.

Check availability for `dest_path, dot, file_id, include_personal, max_bytes, profile`.

### dot_elicitation_get

`Inspect an interactive card or elicitation on a Dot message.`

`dot_elicitation_get({"message_id": "MSG_ID"})`

Required inputs are `message_id`.

Check availability for `dot, include_personal, message_id, profile`.

### dot_elicitation_respond

`Submit an approval or form response to a Dot elicitation.`

`dot_elicitation_respond({"message_id": "MSG_ID", "response": {"action": "decline"}})`

Required inputs are `message_id, response`.

Check availability for `dot, include_personal, message_id, profile, response`.

### dot_environment_action

`Wake or recreate a Dot environment.`

`dot_environment_action({"action": "wake"})`

Required inputs are `action`.

Check availability for `action, dot, include_personal, profile`.

### dot_environment_status

`Read the cloud/local runtime environment status for a Dot.`

`dot_environment_status({})`

Required inputs are `none`.

Check availability for `dot, include_personal, profile`.

### dot_exec_activity

`Inspect recent Plane 3 exec-server commands, file operations, and exits for one thread_id.`

`dot_exec_activity({"thread_id": "THREAD_ID"})`

Required inputs are `thread_id`.

Check availability for `days, include_personal, limit, profile, thread_id`.

### dot_exec_agents

`Summarize Plane 3 local exec-server agent threads, running commands, and file/HTTP activity.`

`dot_exec_agents({})`

Required inputs are `none`.

Check availability for `days, include_personal, profile`.

### dot_exec_command_output

`Read bounded redacted stdout/stderr and exit code for one Plane 3 exec-server tool_call_id.`

`dot_exec_command_output({"tool_call_id": "CALL_ID"})`

Required inputs are `tool_call_id`.

Check availability for `days, include_personal, max_chars, profile, tool_call_id`.

### dot_exec_kill

`Find and optionally tree-terminate local exec-server child processes tagged with CODEX_THREAD_ID.`

`dot_exec_kill({"thread_id": "THREAD_ID"})`

Required inputs are `thread_id`.

Check availability for `dry_run, include_personal, profile, thread_id, tool_call_id`.

### dot_list

`List ChatGPT Dots on the active account.`

`dot_list({})`

Required inputs are `none`.

Check availability for `include_personal, profile, refresh`.

### dot_mark_read

`Mark a Dot room read up to an ISO-8601 UTC timestamp.`

`dot_mark_read({})`

Required inputs are `none`.

Check availability for `dot, include_personal, last_read_at, profile`.

### dot_models

`List Codex Cloud models merged with /wham/models context windows and supported efforts.`

`dot_models({})`

Required inputs are `none`.

Check availability for `include_hidden, include_personal, profile`.

### dot_plugins

`List plugins installed for the account.`

`dot_plugins({})`

Required inputs are `none`.

Check availability for `dot, include_personal, profile`.

### dot_project_archive

`Archive a project session and its remote cloud thread.`

`dot_project_archive({"project_id": "alpha"})`

Required inputs are `project_id`.

Check availability for `include_personal, profile, project_id, remove`.

### dot_project_fanout

`Execute turns across multiple projects in parallel.`

`dot_project_fanout({"tasks": [{"project_id": "alpha", "prompt": "Review the parser"}]})`

Required inputs are `tasks`.

Check availability for `allow_cross_profile, effort, fallback_plane, include_personal, max_workers, model, plane, profile, tasks, timeout, workspace`.

### dot_project_list

`List registered persistent project sessions for the active profile.`

`dot_project_list({})`

Required inputs are `none`.

Check availability for `include_personal, profile`.

### dot_project_reset

`Reset a project session, optionally archiving its remote cloud thread.`

`dot_project_reset({"project_id": "alpha"})`

Required inputs are `project_id`.

Check availability for `archive_remote, include_personal, profile, project_id`.

### dot_project_run

`Run a project in a shared Dot room or a subagent session.`

`dot_project_run({"project_id": "alpha", "prompt": "Review the parser"})`

Required inputs are `project_id, prompt`.

Check availability for `allow_cross_profile, context_window, dot, effort, ephemeral, fallback_plane, include_personal, model, plane, profile, project_id, prompt, service_tier, timeout, workspace`.

### dot_project_status

`Inspect one project session and its aggregated local token analytics.`

`dot_project_status({"project_id": "alpha"})`

Required inputs are `project_id`.

Check availability for `include_personal, profile, project_id`.

### dot_quota

`Inspect unified Plane 2 rate limits, credits, and observed Plane 1 hidden Dot quota signals.`

`dot_quota({})`

Required inputs are `none`.

Check availability for `include_breakdown, include_flags, include_history, include_personal, profile`.

### dot_react

`Add or remove an emoji reaction on a Dot room message.`

`dot_react({"message_id": "MSG_ID", "reaction": "thumbs_up"})`

Required inputs are `message_id, reaction`.

Check availability for `attachment_id, attachment_part_id, dot, include_personal, message_id, profile, reaction, remove`.

### dot_read

`Read messages from a Dot room, optionally waiting via WebSocket push.`

`dot_read({})`

Required inputs are `none`.

Check availability for `after, around, before, dot, include_personal, limit, profile, reply_root_message_id, wait_seconds`.

### dot_runtime_action

`Pause or resume a Dot runtime.`

`dot_runtime_action({"action": "resume"})`

Required inputs are `action`.

Check availability for `action, dot, include_personal, profile`.

### dot_send

`Send a message or attachments to a Dot room.`

`dot_send({"text": "Review the parser"})`

Required inputs are `none`.

Check availability for `attachments, dot, idempotency_token, include_personal, profile, reply_to, text`.

### dot_start_thread

`Start a new Codex thread attached to a Dot.`

`dot_start_thread({})`

Required inputs are `none`.

Check availability for `body, dot, include_personal, profile`.

### dot_supervise

`Run a supervised job with an objective and 1-4 explicit worker project IDs, resume an unfinished job, or inspect status without execution. Workers write only to isolated scratch workspaces. No automatic merges. Tests unavailable.`

`dot_supervise({"action": "status", "job_id": "review"})`

Required inputs are `action, job_id`.

Check availability for `action, job_id, objective, project_ids`.

### dot_threads

`List Codex threads owned by a Dot, look up a Dot by thread_id, or fetch its root thread.`

`dot_threads({})`

Required inputs are `none`.

Check availability for `cursor, dot, include_hidden, include_personal, limit, profile, root_only, thread_id`.

### dot_upload_file

`Upload a local file (within server allowed root) to a Dot room.`

`dot_upload_file({"path": "input.txt"})`

Required inputs are `path`.

Check availability for `dot, include_personal, path, profile`.

### dot_usage

`Read ChatGPT/Codex usage quota from /wham/usage with optional history and breakdowns.`

`dot_usage({})`

Required inputs are `none`.

Check availability for `include_breakdown, include_credits, include_history, include_personal, profile`.

## HTTP dispatch

Normal routes check Host and Origin. A principal must match the selected profile. The Desktop relay has its own guard.

An unsupported path returns 404. Reinitialize an expired MCP session. Honor retry delays on quota and rate refusals.

| Gateway setting | Range |
| --- | --- |
| `port` | `(1024, 65535)` |
| `workerMax` | `(1, 64)` |
| `workerSpares` | `(0, 4)` |
| `maxBodyMiB` | `(1, 256)` |
| `rateLimitPerMinute` | `(1, 6000)` |

| Server limit | Default |
| --- | --- |
| `DEFAULT_MAX_CONCURRENT` | `32` |
| `DEFAULT_RATE_LIMIT_PER_MIN` | `600` |
| `MAX_BODY_BYTES` | `67108864` |
| `DEFAULT_SOCKET_TIMEOUT` | `15.0` |
| `DEFAULT_SSE_KEEPALIVE_SECONDS` | `10.0` |
| `SSE_SOCKET_TIMEOUT` | `300.0` |
| `WORKER_TOOL_DEADLINE_S` | `7200.0` |
| `WORKER_TURN_TIMEOUT_S` | `14400.0` |

| Method | Path | Access | Behavior |
| --- | --- | --- | --- |
| `GET` | `/healthz` | `public` | `Public liveness, managed and challenge fields conditional` |
| `GET` | `/readyz` | `principal` | `Local readiness snapshot` |
| `GET` | `/mcp` | `principal` | `Probe only. 405 with Allow POST, DELETE or 404 for an unknown session` |
| `POST` | `/mcp` | `principal` | `JSON-RPC, optional session and SSE progress` |
| `DELETE` | `/mcp` | `principal` | `End matching session with 202 or fail with 404` |
| `GET` | `/v1/models` | `principal` | `Catalog` |
| `GET` | `/v1/codex/models` | `principal` | `Native picker` |
| `GET` | `/v1/codex/models/all` | `principal` | `Force hidden models visible` |
| `GET` | `/v1/codex/usage` | `principal` | `Codex usage view` |
| `GET` | `/v1/analytics` | `principal` | `Ledger rollup` |
| `GET` | `/v1/quota` | `principal` | `Quota snapshot` |
| `GET` | `/v1/projects` | `principal` | `Session list` |
| `GET` | `/v1/projects/{id}` | `principal` | `Project status` |
| `POST` | `/v1/projects/fanout` | `principal` | `Fanout` |
| `POST` | `/v1/projects/{id}/turns` | `principal` | `Project turn` |
| `POST` | `/v1/chat/completions` | `principal` | `Chat JSON or stream` |
| `POST` | `/v1/files` | `authenticated` | `Upload multipart user_data or vision` |
| `GET` | `/v1/files/{id}` | `authenticated` | `Scoped metadata` |
| `GET` | `/v1/files/{id}/content` | `authenticated` | `Download original bytes` |
| `DELETE` | `/v1/files/{id}` | `authenticated` | `Revoke file` |
| `POST` | `/v1/messages` | `Bearer or x-api-key` | `Messages JSON or SSE, including ?beta=true` |
| `POST` | `/v1/messages/count_tokens` | `Bearer or x-api-key` | `Estimated input count, no submission` |
| `POST` | `/v1/responses` | `principal` | `Responses JSON or stream` |
| `ANY` | `/backend-api/*` | `Desktop` | `Optional loopback relay before method lookup. Reject CONNECT and upgrades.` |
| `GET` | `/backend-api/wham/usage` | `Desktop` | `Add the Dot estimate when the signed-in relay is available.` |

## Service dependencies

| Verb | Endpoint | Source |
| --- | --- | --- |
| `GET` | `HTTPS *.oaiusercontent.com (signed room download, pinned, no credentials)` | `backend.py media.py` |
| `GET` | `/tbo` | `backend.py wire.py` |
| `GET` | `/tbo/primary` | `backend.py wire.py` |
| `GET` | `/tbo/{dot}` | `backend.py wire.py` |
| `GET` | `/tbo/{dot}/messaging-room` | `backend.py wire.py` |
| `GET` | `/tbo/{dot}/threads` | `backend.py wire.py` |
| `GET` | `/tbo/by-thread/{thread}` | `backend.py wire.py` |
| `GET` | `/tbo/{dot}/root-thread` | `backend.py wire.py` |
| `POST` | `/tbo/start_dot_thread/{dot}` | `backend.py wire.py` |
| `POST` | `/flora/cca/executor` | `backend.py wire.py` |
| `Codex forward` | `https://codex-cloud-environments.chatgpt.com/api` | `headless.py` |
| `GET` | `/tbo/{dot}/computers` | `backend.py wire.py` |
| `GET` | `/wham/usage` | `backend.py wire.py` |
| `GET` | `/wham/models` | `backend.py wire.py` |
| `GET` | `/wham/usage/plan_limit_history` | `backend.py wire.py` |
| `GET` | `/wham/usage/daily-token-usage-breakdown` | `backend.py wire.py` |
| `GET` | `/wham/usage/daily-workspace-user-token-usage-breakdown` | `backend.py wire.py` |
| `GET` | `/wham/rate-limit-reset-credits` | `backend.py wire.py` |
| `POST` | `/wham/usage/thread_usage/query_v2` | `backend.py wire.py` |
| `GET` | `/accounts/check/v5` | `backend.py wire.py` |
| `POST` | `/messaging/dots/{dot}/dm` | `backend.py` |
| `GET` | `/messaging/rooms/{room}` | `backend.py` |
| `GET` | `/messaging/rooms/{room}/messages` | `backend.py` |
| `POST` | `/messaging/rooms/{room}/messages` | `backend.py wire.py` |
| `POST` | `/messaging/rooms/{room}/live` | `backend.py wire.py` |
| `POST` | `/messaging/rooms/{room}/aeon/prepare` | `backend.py wire.py` |
| `GET` | `/celsius/ws/user` | `backend.py wire.py` |
| `POST` | `/messaging/rooms/{room}/read` | `backend.py` |
| `POST` | `/messaging/rooms/{room}/messages/{message}/reactions` | `backend.py` |
| `DELETE` | `/messaging/rooms/{room}/messages/{message}/reactions` | `backend.py` |
| `POST` | `/messaging/rooms/{room}/files/uploads` | `backend.py` |
| `POST` | `/messaging/rooms/{room}/files/uploads/{upload}/complete` | `backend.py` |
| `GET` | `/messaging/rooms/{room}/files/{file}` | `backend.py` |
| `GET` | `/messaging/rooms/{room}/messages/{message}/elicitation` | `backend.py` |
| `POST` | `/messaging/rooms/{room}/messages/{message}/elicitation/response` | `backend.py` |
| `POST` | `/tbo/{dot}/computers/{env}/{connect,connect-and-replace,disconnect}` | `backend.py` |
| `GET` | `/tbo/{dot}/environment/status` | `backend.py` |
| `POST` | `/tbo/{dot}/environment/{wake,recreate}` | `backend.py` |
| `POST` | `/tbo/{dot}/runtime/{pause,resume}` | `backend.py` |
| `GET` | `/tbo/{dot}/automations` | `backend.py` |
| `POST` | `/tbo/{dot}/automations/{set_status,remove}` | `backend.py` |
| `GET` | `/tbo/{dot}/activity/topics` | `backend.py` |
| `GET` | `/tbo/{dot}/activity/topics/{topic}/items` | `backend.py` |
| `GET` | `/ps/plugins/installed` | `backend.py wire.py` |
| `POST` | `auth.openai.com/oauth/token` | `auth.py` |
| `POST` | `codex-cloud-backend.chatgpt.com/grpc` | `wire.py asb.py` |
| `POST` | `api.tailscale.com/api/v2/oauth/token` | `tailnet_worker.py` |
| `GET` | `api.tailscale.com/api/v2/tailnet/-/acl` | `tailnet_worker.py` |
| `POST` | `api.tailscale.com/api/v2/tailnet/-/acl/validate` | `tailnet_worker.py` |
| `POST` | `api.tailscale.com/api/v2/tailnet/-/acl` | `tailnet_worker.py` |
| `POST` | `api.tailscale.com/api/v2/tailnet/-/keys` | `tailnet_worker.py` |
| `DELETE` | `api.tailscale.com/api/v2/tailnet/-/keys/{id}` | `tailnet_worker.py` |
| `GET` | `api.tailscale.com/api/v2/device/{id}` | `tailnet_worker.py` |
| `DELETE` | `api.tailscale.com/api/v2/device/{id}` | `tailnet_worker.py` |
| `GET` | `api.tailscale.com/api/v2/tailnet/-/devices?fields=all` | `tailnet_worker.py` |
| `GET` | `controlplane.tailscale.com/key?v=130` | `tailnet_worker.py` |
| `GET` | `raw.githubusercontent.com/PodUtils/pods/{commit}/scripts/tailbridge` | `tailnet_worker.py` |
| `GET` | `raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json` | `pricing.py` |
| `POST` | `{--url}` | `mcp_probe.py` |
| `ANY` | `{desktop-upstream}/{suffix}` | `desktop_proxy.py` |

## Wire overrides

| Section | Keys or default |
| --- | --- |
| `asb.add_user_message_fields` | `['approval_policy', 'config', 'developer_instructions', 'environments', 'mode', 'output_schema', 'sandbox_policy', 'summary', 'turn_context', 'turn_trigger']` |
| `asb.admission_outcomes` | `['ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_DENIED', 'ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_QUEUED', 'ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_REFUSED', 'ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_REJECTED', 'ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_STARTED', 'ADD_USER_MESSAGE_RESPONSE_ADMISSION_OUTCOME_STEERED']` |
| `asb.base_url` | `https://codex-cloud-backend.chatgpt.com/grpc` |
| `asb.enums` | `['ADD_USER_MESSAGE_REQUEST_MODE_QUEUE', 'ADD_USER_MESSAGE_REQUEST_MODE_START_IF_IDLE', 'ADD_USER_MESSAGE_REQUEST_MODE_STEER', 'ASK_FOR_APPROVAL_STRING_NEVER', 'ASK_FOR_APPROVAL_STRING_ON_REQUEST', 'IMAGE_DETAIL_AUTO', 'IMAGE_DETAIL_HIGH', 'IMAGE_DETAIL_LOW', 'IMAGE_DETAIL_ORIGINAL', 'REASONING_SUMMARY_STRING2_NONE', 'REASONING_SUMMARY_STRING_AUTO', 'REASONING_SUMMARY_STRING_CONCISE', 'REASONING_SUMMARY_STRING_DETAILED', 'SANDBOX_MODE_DANGER_FULL_ACCESS', 'SANDBOX_MODE_READ_ONLY']` |
| `asb.headers` | `['account_id', 'fedramp', 'originator', 'product_sku']` |
| `asb.ignored_notifications` | `('threadStatusChanged', 'threadEnvironmentConnected', 'turnModerationMetadata', 'mcpServerStartupStatusUpdated', 'serverRequestResolved', 'itemReasoningSummaryPartAdded', 'itemReasoningTextDelta', 'itemCommandExecutionOutputDelta', 'threadSettingsUpdated', 'threadStarted', 'threadNameUpdated', 'accountRateLimitsUpdated', 'turnDiffUpdated', 'turnPlanUpdated', 'itemPlanDelta', 'warning', 'configWarning', 'deprecationNotice', 'guardianWarning', 'hookStarted', 'hookCompleted', 'modelVerification', 'modelSafetyBufferingUpdated', 'threadCompacted')` |
| `asb.media_fields` | `['detail', 'generation', 'generation_call', 'image', 'tool_image', 'tool_url', 'url']` |
| `asb.method_prefix` | `/oaiproto.codex_app_server_backend.` |
| `asb.methods` | `['ADD_USER_MESSAGE', 'ARCHIVE_THREAD', 'ATTACH', 'EXECUTE_COMMAND', 'FORK', 'GET_THREAD_EXECUTION_STATE', 'INTERRUPT_TURN', 'LIST_ITEMS', 'LIST_MODELS', 'LIST_THREADS', 'LIST_TURNS', 'PREWARM', 'READ_ADMISSION_POLICY', 'READ_DIRECTORY', 'READ_ENVIRONMENT_INFO', 'READ_ENVIRONMENT_STATUSES', 'READ_FILE', 'READ_RATE_LIMITS', 'READ_THREAD', 'RESPOND_SERVER_REQUEST', 'RESUME', 'UPDATE_CONFIG', 'UPDATE_THREAD_SETTINGS', 'WRITE_FILE']` |
| `asb.notifications` | `['error', 'itemAgentMessageDelta', 'itemCompleted', 'itemReasoningSummaryTextDelta', 'itemStarted', 'modelRerouted', 'rawResponseItemCompleted', 'threadArchived', 'threadClosed', 'threadDeleted', 'threadTokenUsageUpdated', 'turnCompleted', 'turnStarted']` |
| `asb.originator` | `Codex Desktop` |
| `asb.prewarm_label_fields` | `['client_metadata', 'product_metadata', 'service_name']` |
| `asb.product_sku` | `codex` |
| `asb.server_requests` | `['itemToolCall']` |
| `asb.turn_statuses` | `['CANCELLED', 'COMPLETED', 'FAILED', 'INTERRUPTED', 'IN_PROGRESS', 'TURN_STATUS_CANCELLED', 'TURN_STATUS_COMPLETED', 'TURN_STATUS_FAILED', 'TURN_STATUS_INTERRUPTED', 'TURN_STATUS_IN_PROGRESS']` |
| `asb.unsupported_server_requests` | `('itemCommandExecutionRequestApproval', 'itemFileChangeRequestApproval', 'itemToolRequestUserInput', 'mcpServerElicitationRequest', 'itemPermissionsRequestApproval', 'accountChatgptAuthTokensRefresh', 'attestationGenerate', 'currentTimeRead', 'applyPatchApproval', 'execCommandApproval')` |
| `backend.base_url` | `https://chatgpt.com/backend-api` |
| `backend.dot_fields` | `['id', 'primary', 'room', 'root_thread', 'scope']` |
| `backend.headers` | `['account_id']` |
| `backend.paths` | `['accounts_check', 'daily_token_usage', 'daily_workspace_usage', 'dot', 'dot_activity_items', 'dot_activity_topics', 'dot_automation_action', 'dot_automations', 'dot_by_thread', 'dot_computer_action', 'dot_computers', 'dot_environment_action', 'dot_environment_status', 'dot_room', 'dot_root_thread', 'dot_runtime_action', 'dot_threads', 'dots', 'flora_executor', 'installed_plugins', 'models', 'plan_limit_history', 'primary_dot', 'reset_credits', 'start_dot_thread', 'thread_usage', 'usage']` |
| `backend.room_headers` | `['client_version', 'expected_account', 'thread_route']` |
| `backend.room_message_fields` | `['author', 'created_at', 'deleted_at', 'id', 'metadata', 'request_id', 'turn_trigger', 'updated_at']` |
| `backend.room_paths` | `['live', 'messages', 'prepare', 'ws_url']` |
| `backend.room_send_fields` | `['attachments', 'content', 'idempotency_token', 'reply_message_id', 'reply_target', 'reply_to', 'request_id', 'text', 'timezone_offset_min']` |
| `cloud.managed_cwd` | `/workspace` |
| `cloud.managed_environment_config_id` | `asenvcfg_base` |
| `limits.extra_efforts` | `()` |
| `limits.max_context_window` | `None` |
| `worker.source_originators` | `()` |
| `ws.event_aliases` | `[]` |
| `ws.live_fields` | `['code', 'is_active', 'is_throttled', 'revision', 'stream_state', 'subscription_id', 'threads', 'turn_id', 'turn_status']` |
| `ws.topics` | `['messaging', 'room_live_prefix']` |

| ASB method |
| --- |
| `DiscoveryService/ListModels` |
| `DiscoveryService/ReadAccountRateLimits` |
| `EnvironmentConfigService/ApproveConfigDraft` |
| `EnvironmentConfigService/BeginConfigDraftApproval` |
| `EnvironmentConfigService/BeginOnboardingDraftApproval` |
| `EnvironmentConfigService/CompleteConfigDraftApproval` |
| `EnvironmentConfigService/CreateConfig` |
| `EnvironmentConfigService/CreateOnboardingDraft` |
| `EnvironmentConfigService/DiscardConfigDraft` |
| `EnvironmentConfigService/DiscardOnboardingDraft` |
| `EnvironmentConfigService/ListConfigs` |
| `EnvironmentConfigService/ReadConfig` |
| `EnvironmentConfigService/ReadOnboardingDraft` |
| `EnvironmentConfigService/UpdateConfigDraft` |
| `EnvironmentService/ExecuteCommand` |
| `EnvironmentService/ListSkills` |
| `EnvironmentService/ReadDirectory` |
| `EnvironmentService/ReadEnvironmentInfo` |
| `EnvironmentService/ReadEnvironmentOperation` |
| `EnvironmentService/ReadEnvironmentSpec` |
| `EnvironmentService/ReadEnvironmentStatuses` |
| `EnvironmentService/ReadFile` |
| `EnvironmentService/WriteFile` |
| `ThreadService/AddUserMessage` |
| `ThreadService/ArchiveThread` |
| `ThreadService/Attach` |
| `ThreadService/DotBridgeCanaryNoSuchMethod` |
| `ThreadService/Fork` |
| `ThreadService/ForkThread` |
| `ThreadService/GetThreadExecutionState` |
| `ThreadService/InterruptTurn` |
| `ThreadService/ListItems` |
| `ThreadService/ListThreads` |
| `ThreadService/ListTurns` |
| `ThreadService/Prewarm` |
| `ThreadService/ReadThread` |
| `ThreadService/ReadThreadAdmissionPolicy` |
| `ThreadService/RespondServerRequest` |
| `ThreadService/Resume` |
| `ThreadService/UpdateConfig` |
| `ThreadService/UpdateThreadSettings` |

## Feature selection

| Area | Control | Source |
| --- | --- | --- |
| `Gateway` | `Media conversion, Files API and generated artifacts` | `media documents artifacts responses` |
| `Gateway` | `Claude Code, Messages and estimated counts` | `anthropic hosts` |
| `Gateway` | `Member consent, routing, replay and canaries` | `profiles pool affinity replay` |
| `Gateway` | `First-output hedge and physical attempt accounting` | `hedge analytics` |
| `Gateway` | `Offline echo fixtures and wire tests` | `echo acceptance` |
| `Gateway` | `Opt-in idle refresh and clock advisories` | `idle_refresh auth gateway` |
| `Gateway` | `Room batches, correction and scoped attachments` | `room_protocol delegate` |
| `MCP and worker lifecycle` | `Independent compute, draft cleanup and checkpoints` | `env_access result_files` |
| `MCP and worker lifecycle` | `Fleet, steering and activity cursors` | `fleet agents` |
| `Identity and distribution` | `Explicit home, registry or profile` | `cli profiles` |
| `Identity and distribution` | `Cross-profile permission` | `cli` |
| `Identity and distribution` | `Direct OAuth fallback` | `cli auth` |
| `Identity and distribution` | `Backend and version overrides` | `cli gateway` |
| `Identity and distribution` | `Wire mapping and override path` | `wire` |
| `Identity and distribution` | `Codex multi-home MCP installation and removal` | `cli install_mcp` |
| `Identity and distribution` | `Required startup override` | `install_mcp` |
| `Identity and distribution` | `Claude Code and scoped entries` | `hosts` |
| `Identity and distribution` | `Claude Desktop Chat install` | `hosts` |
| `Identity and distribution` | `Explicit skill installation and force replacement` | `hosts` |
| `Identity and distribution` | `Skill link detachment or uninstall` | `hosts` |
| `Identity and distribution` | `Remote SSH plan plus local preparation` | `remote_mcp` |
| `Identity and distribution` | `Remote helper authentication and dedicated home` | `remote_mcp` |
| `MCP and worker lifecycle` | `Full tool set` | `cli mcp_stdio` |
| `MCP and worker lifecycle` | `Legacy HTTP set` | `cli mcp_stdio` |
| `MCP and worker lifecycle` | `Extended personal fields` | `redaction` |
| `MCP and worker lifecycle` | `Disable file tools on stdio` | `cli` |
| `MCP and worker lifecycle` | `Disable destructive tools on stdio` | `cli` |
| `MCP and worker lifecycle` | `Allow gated mutations on HTTP` | `cli mcp_stdio` |
| `MCP and worker lifecycle` | `HTTP file root and workspace reads` | `mcp_stdio cli` |
| `MCP and worker lifecycle` | `Stdio workspace write permission` | `cli agents` |
| `MCP and worker lifecycle` | `Agent local result paths and extraction` | `agents` |
| `MCP and worker lifecycle` | `HTTP inline-only return or explicit result root` | `mcp_stdio` |
| `MCP and worker lifecycle` | `File input and managed staging` | `agents input_files` |
| `MCP and worker lifecycle` | `Batch assignments with settings` | `agents` |
| `MCP and worker lifecycle` | `Replay via request key` | `agents` |
| `MCP and worker lifecycle` | `Wait controls, progress and partial collection` | `agents` |
| `MCP and worker lifecycle` | `Adoption and close recovery` | `agents` |
| `MCP and worker lifecycle` | `Interrupt and queued follow-up` | `agents` |
| `MCP and worker lifecycle` | `Force capability refresh` | `agents` |
| `Visibility of credentials and routing` | `Codex credits with explicit subagent selection` | `agents cli sessions` |
| `Visibility of credentials and routing` | `Force room, worker or subagent route and header override` | `cli provider_bridge` |
| `Visibility of credentials and routing` | `Room fallback selection` | `gateway cli` |
| `Visibility of credentials and routing` | `Model aliases, exact and prefix` | `model_aliases` |
| `Visibility of credentials and routing` | `Model, effort, tier and context controls` | `cli agents` |
| `Visibility of credentials and routing` | `Default fork seeding overrides` | `worker_plane cli` |
| `Visibility of credentials and routing` | `Custom strategy order and direct source` | `worker_plane` |
| `Visibility of credentials and routing` | `Prewarm as direct worker` | `worker_plane` |
| `Visibility of credentials and routing` | `Reserved worker_tool_create attempt` | `worker_plane` |
| `Visibility of credentials and routing` | `Worker-native subagents` | `worker_plane gateway` |
| `Visibility of credentials and routing` | `Warm spares` | `worker_plane` |
| `Visibility of credentials and routing` | `Redundant turn fields` | `worker_plane` |
| `Visibility of credentials and routing` | `Fork limit` | `worker_plane` |
| `Visibility of credentials and routing` | `Worker probe and registry cleanup` | `worker_plane` |
| `Visibility of credentials and routing` | `Raw worker or configuration identifiers` | `cli` |
| `Managed cloud and tailnet` | `Managed worker with queue and slot release` | `agents` |
| `Managed cloud and tailnet` | `Write permission` | `cloud_env agents` |
| `Managed cloud and tailnet` | `Gateway sandbox network opt-in` | `cli cloud_env` |
| `Managed cloud and tailnet` | `Offline configuration selection and verification` | `cloud_worker_env` |
| `Managed cloud and tailnet` | `Managed configuration override and selection` | `cloud_worker_env cli` |
| `Managed cloud and tailnet` | `Online configuration create, update and snapshot` | `cloud_worker_env` |
| `Managed cloud and tailnet` | `Render script or start skill offline` | `cli` |
| `Managed cloud and tailnet` | `Managed setup checks` | `cloud_worker_env` |
| `Managed cloud and tailnet` | `Cloud session start and status` | `session-start.sh` |
| `Managed cloud and tailnet` | `Rootbox and worker package install` | `rootbox userland.sh` |
| `Managed cloud and tailnet` | `PC read-only worker root` | `cloud_env` |
| `Managed cloud and tailnet` | `Environment header override` | `cli provider_bridge` |
| `Managed cloud and tailnet` | `Direct worker environment commands` | `cli env_access` |
| `Managed cloud and tailnet` | `Direct Dot workspace` | `cli` |
| `Managed cloud and tailnet` | `PC status and info only` | `env_access` |
| `Managed cloud and tailnet` | `Split file transfers and explicit replacement` | `env_access cli` |
| `Managed cloud and tailnet` | `Tailnet at spawn` | `agents` |
| `Managed cloud and tailnet` | `Preview, validate and apply a missing worker tag` | `tailnet_worker` |
| `Managed cloud and tailnet` | `Manual tailnet join` | `tailnet_worker` |
| `Managed cloud and tailnet` | `Live tailnet health` | `tailnet_worker` |
| `Managed cloud and tailnet` | `Tailnet SSH` | `tailnet_worker` |
| `Managed cloud and tailnet` | `Tailnet SCP colon operand` | `tailnet_worker` |
| `Managed cloud and tailnet` | `Leave or reap orphan nodes, including preview` | `tailnet_worker` |
| `Managed cloud and tailnet` | `Relay, tag, pin and stock DERP overrides` | `tailnet_worker` |
| `Provider and gateway` | `Loopback managed service, saved configuration and rotation` | `gateway` |
| `Provider and gateway` | `Owner-only status and conditional stop` | `gateway` |
| `Provider and gateway` | `Custom HTTP listen host, principal mapping and Host allowlist` | `cli` |
| `Provider and gateway` | `Custom provider, endpoints, auth and default selection` | `cli install_mcp` |
| `Provider and gateway` | `Signed-in mode and own credential alternative` | `cli PS` |
| `Provider and gateway` | `Experimental Desktop relay` | `desktop_proxy gateway` |
| `Provider and gateway` | `Cloud model exposure` | `cli` |
| `Provider and gateway` | `Hidden model exposure` | `cli` |
| `Provider and gateway` | `Max models opt-out` | `cli` |
| `Provider and gateway` | `Local catalog pin or opt-out` | `cli` |
| `Provider and gateway` | `Usage URL override and opt-out` | `cli` |
| `Provider and gateway` | `Standard window` | `cli` |
| `Provider and gateway` | `Reasoning summary suppression` | `cli` |
| `Provider and gateway` | `Request logging and timing controls` | `cli` |
| `Provider and gateway` | `SSE streaming and keep-alive comments` | `http_server` |
| `Operations, rooms and projects` | `Direct messages, replies and file attachments` | `cli` |
| `Operations, rooms and projects` | `Reactions and read receipts` | `cli` |
| `Operations, rooms and projects` | `Elicitation response` | `cli` |
| `Operations, rooms and projects` | `Thread creation, computer and runtime actions` | `cli` |
| `Operations, rooms and projects` | `Automation, topic and plugin inspection` | `cli` |
| `Operations, rooms and projects` | `Room preparation and timing` | `backend delegate` |
| `Operations, rooms and projects` | `Background one-shot jobs` | `async_cli` |
| `Operations, rooms and projects` | `Persistent project subagent or ephemeral work` | `sessions` |
| `Operations, rooms and projects` | `Project callbacks, fanout and workspace mode` | `sessions` |
| `Operations, rooms and projects` | `Skip remote archive on reset or collection` | `cli` |
| `Operations, rooms and projects` | `Danger sandbox override` | `cli` |
| `Operations, rooms and projects` | `Supervised project run and recovery` | `mcp_stdio` |
| `Operations, rooms and projects` | `Podman workspace execution` | `workspace workspace_exec` |
| `Operations, rooms and projects` | `Watch relay and thread routing` | `cli` |
| `Operations, rooms and projects` | `ACP sessions and optional subagent mode` | `acp cli` |
| `Operations, rooms and projects` | `Recorder intercept, proxy and read-only controls` | `exec_wrapper exec_recorder` |
| `Operations, rooms and projects` | `Command denial patterns and local control` | `cli exec_proxy` |
| `Operations, rooms and projects` | `Claude and multi-profile usage sources` | `cli usage_sources` |
| `Operations, rooms and projects` | `Price overrides, offline and refresh` | `pricing cli` |
| `Operations, rooms and projects` | `Usage server panels, raw and quota extensions` | `cli` |
| `Operations, rooms and projects` | `Analytics rollups and history` | `cli` |
| `Operations, rooms and projects` | `Codex JSON events and log review` | `cli` |
| `Operations, rooms and projects` | `MCP handshake and live worker probe` | `cli` |
| `Operations, rooms and projects` | `Contract canary` | `cli` |
| `Operations, rooms and projects` | `Live acceptance by client` | `acceptance cli` |
| `Profile workflows` | `Profile aliases, app data and home customization` | `PS` |
| `Profile workflows` | `Shared home or re-isolate` | `PS` |
| `Profile workflows` | `Inherit, scrub or overlay app environment` | `PS` |
| `Profile workflows` | `Application path, argument lists and direct launch` | `PS` |
| `Profile workflows` | `Elevated or restarted launch` | `PS` |
| `Profile workflows` | `Skip launch setup once or persistently` | `PS` |
| `Profile workflows` | `Bypass post-launch check with -NoVerify` | `PS` |
| `Profile workflows` | `Force stop and recoverable purge` | `PS` |
| `Profile workflows` | `Seed inclusion and overwrite` | `PS` |
| `Profile workflows` | `Shortcuts, location, all or removal` | `PS` |
| `Profile workflows` | `Discover and register` | `PS` |
| `Profile workflows` | `Registry editing, backup and restore` | `PS` |
| `Profile workflows` | `Alternate registry and installation destination` | `PS` |
| `Profile workflows` | `Install selection and preview` | `PS` |
| `Profile workflows` | `Shell profile alias and completion` | `PS` |
| `Profile workflows` | `Backend selector, suppress restart, signed-in or own credential` | `PS` |
| `Profile workflows` | `Per-profile setup, default delegation effort and gateway settings` | `PS` |

## Environment and child processes

These names include process inputs and child handoffs. Never print credential values. Explicit gateway arguments take precedence.

The gateway translates `{'DOT_BRIDGE_MODEL': 'default_model', 'DOT_BRIDGE_CONTEXT_WINDOW': 'default_context_window', 'DOT_BRIDGE_CODEX_BIN': 'codex_bin'}`.

The gateway passes selected settings through `{'codex_cli_version': 'DOT_BRIDGE_CODEX_CLI_VERSION', 'desktop_version': 'DOT_BRIDGE_CODEX_DESKTOP_VERSION', 'client_version': 'DOT_BRIDGE_OAI_CLIENT_VERSION', 'base_url': 'DOT_BRIDGE_BASE_URL', 'asb_url': 'DOT_BRIDGE_ASB_URL', 'worker_spares': 'DOT_BRIDGE_WORKER_SPARES', 'worker_subagents': 'DOT_BRIDGE_WORKER_SUBAGENTS'}`.

It removes other bridge variables before setting the managed instance. The child receives the selected home.

| Name | Reader | Purpose | Sensitive |
| --- | --- | --- | --- |
| `ALLUSERSPROFILE` | `PS` | `Clean mode session copy as ALLUSERSPROFILE` | `False` |
| `APPDATA` | `PS` | `Path protection / Clean mode session copy as APPDATA` | `False` |
| `BRIDGE_PROFILE_DIR` | `acceptance` | `Internal acceptance probe` | `False` |
| `BRIDGE_PROFILE_SCRIPT` | `acceptance` | `Internal acceptance probe` | `False` |
| `CG_PROFILES_CONFIG` | `profiles, PS` | `Registry override` | `False` |
| `CG_PROFILE_BRIDGE` | `distribution` | `Pin the bridge launcher for the profile shim` | `False` |
| `CG_PROFILE_PROBE_PIDS` | `PS` | `Internal console probe` | `False` |
| `CG_PROFILE_PROBE_SOURCE` | `PS` | `Internal console probe` | `False` |
| `CLAUDE_CONFIG_DIR` | `hosts, usage_sources` | `Claude config, skills, repair commands and usage` | `False` |
| `CLIENTNAME` | `PS` | `Clean mode session copy as CLIENTNAME` | `False` |
| `CODEX_CA_CERTIFICATE` | `remote_mcp` | `Remote client public relay CA file` | `False` |
| `CODEX_ELECTRON_RESOURCES_PATH` | `runtime_env` | `Codex resources discovery` | `False` |
| `CODEX_EXEC_SERVER_EXIT_ON_STDIN_CLOSE` | `exec_wrapper, headless` | `Wrapper lifetime. Local Work removes this setting before launch.` | `False` |
| `CODEX_HOME` | `profiles, wire, cloud_env, post_install, install_mcp, headless` | `Profile selection, login and checks of older MCP entries. The sandbox uses /tmp/codex.` | `False` |
| `CODEX_THREAD_ID` | `exec_store` | `Process discovery by tag` | `False` |
| `CODEX_TOOL_CALL_ID` | `exec_store` | `Process discovery by tag` | `False` |
| `CODEX_TPP_LOCAL_EXECUTOR_CLI_PATH` | `runtime_env` | `Avoid selecting the wrapper as Codex` | `False` |
| `COMMONPROGRAMFILES` | `PS` | `Clean mode session copy as CommonProgramFiles` | `False` |
| `COMMONPROGRAMFILES(X86)` | `PS` | `Clean mode session copy as CommonProgramFiles(x86)` | `False` |
| `COMMONPROGRAMW6432` | `PS` | `Clean mode session copy as CommonProgramW6432` | `False` |
| `COMPUTERNAME` | `PS` | `Clean mode session copy as COMPUTERNAME` | `False` |
| `COMSPEC` | `gateway` | `Windows child fallback` | `False` |
| `CURL_CA_BUNDLE` | `install.sh` | `Worker CA fallback` | `False` |
| `CW_APT` | `userland.sh` | `Worker setup input or internal facts / Worker setup input or internal facts` | `False` |
| `CW_AS_ROOT` | `userland.sh` | `Worker setup input or internal facts / Worker setup input or internal facts` | `False` |
| `CW_DIR` | `userland.sh` | `Worker setup input or internal facts` | `False` |
| `CW_DONE` | `userland.sh` | `Worker setup input or internal facts` | `False` |
| `CW_FAILED` | `userland.sh` | `Worker setup input or internal facts` | `False` |
| `CW_FINISHED` | `userland.sh` | `Worker setup input or internal facts` | `False` |
| `CW_SETUP_UID` | `userland.sh` | `Worker setup input or internal facts / Worker setup input or internal facts` | `False` |
| `CW_SKILL_DIRS` | `userland.sh` | `Worker setup input or internal facts / Worker setup input or internal facts` | `False` |
| `CW_STARTED` | `userland.sh` | `Worker setup input or internal facts / Worker setup input or internal facts` | `False` |
| `CW_SUDO` | `userland.sh` | `Worker setup input or internal facts / Worker setup input or internal facts` | `False` |
| `CW_SYSTEM_FAILED` | `userland.sh` | `Worker setup input or internal facts / Worker setup input or internal facts` | `False` |
| `CW_TB_PIN` | `userland.sh` | `Worker setup input or internal facts` | `False` |
| `CW_TB_STATE` | `userland.sh` | `Worker setup input or internal facts` | `False` |
| `CW_UID` | `userland.sh` | `Worker setup input or internal facts` | `False` |
| `CW_USER` | `userland.sh` | `Worker setup input or internal facts` | `False` |
| `CW_V_CARGO` | `userland.sh` | `Export for setup facts` | `False` |
| `CW_V_CMAKE` | `userland.sh` | `Export for setup facts` | `False` |
| `CW_V_DOCKER` | `userland.sh` | `Export for setup facts` | `False` |
| `CW_V_FD` | `userland.sh` | `Export for setup facts` | `False` |
| `CW_V_GCC` | `userland.sh` | `Export for setup facts` | `False` |
| `CW_V_GO` | `userland.sh` | `Export for setup facts` | `False` |
| `CW_V_JQ` | `userland.sh` | `Export for setup facts` | `False` |
| `CW_V_NINJA` | `userland.sh` | `Export for setup facts` | `False` |
| `CW_V_NODE` | `userland.sh` | `Export for setup facts` | `False` |
| `CW_V_PYTHON` | `userland.sh` | `Export for setup facts` | `False` |
| `CW_V_RG` | `userland.sh` | `Export for setup facts` | `False` |
| `CW_V_RUST` | `userland.sh` | `Export for setup facts` | `False` |
| `CW_V_SHELLCHECK` | `userland.sh` | `Export for setup facts` | `False` |
| `CW_V_SOAR` | `userland.sh` | `Export for setup facts` | `False` |
| `CW_V_TMUX` | `userland.sh` | `Export for setup facts` | `False` |
| `CW_V_UV` | `userland.sh` | `Export for setup facts` | `False` |
| `CW_V_YQ` | `userland.sh` | `Export for setup facts` | `False` |
| `DOT_BRIDGE_ASB_URL` | `asb, gateway` | `ASB base override` | `False` |
| `DOT_BRIDGE_BASE_URL` | `backend, gateway` | `Room backend base` | `False` |
| `DOT_BRIDGE_CLOUD_ENV_CONFIG` | `cloud_worker_env` | `Online selection before saved choice, wire and named config` | `False` |
| `DOT_BRIDGE_CLOUD_ENV_CONFIG_OFFLINE` | `cloud_worker_env` | `Owned offline selection by name or ID` | `False` |
| `DOT_BRIDGE_CODEX_BIN` | `runtime_env, gateway, headless` | `Codex executable override. Use a native Linux binary for Local Work.` | `False` |
| `DOT_BRIDGE_CODEX_CLI_VERSION` | `runtime_env, contract, gateway` | `CLI version override` | `False` |
| `DOT_BRIDGE_CODEX_DESKTOP_VERSION` | `runtime_env, gateway` | `Desktop version override` | `False` |
| `DOT_BRIDGE_CONTEXT_WINDOW` | `asb, analytics, gateway` | `Context size or default, otherwise model maximum where supported` | `False` |
| `DOT_BRIDGE_CYGPATH` | `msys_paths, dot_bridge` | `MSYS helper path passed by launcher` | `False` |
| `DOT_BRIDGE_DEFAULT_EFFORT` | `agents, acceptance` | `Worker default after --default-effort and before the catalog. Use a supported Dot worker effort.` | `False` |
| `DOT_BRIDGE_ENV_SYNC_FAILED` | `dot_bridge.ps1, dot_bridge, dot_bridge.cmd` | `Internal saved and restored sentinel. Launchers set it on sync failure` | `False` |
| `DOT_BRIDGE_EXEC_LOG_DIR` | `exec_recorder` | `Unpinned recorder only. A resolved home takes precedence` | `False` |
| `DOT_BRIDGE_FANOUT_JITTER_MS` | `sessions` | `Fanout delay, 200 ms, constrained to 0..5000` | `False` |
| `DOT_BRIDGE_FORK_CONCURRENCY` | `worker_plane` | `Cross-process creation limit, 2, valid 1..8` | `False` |
| `DOT_BRIDGE_FORK_SEED` | `worker_plane` | `Missing source policy, auto then explicit alternatives` | `False` |
| `DOT_BRIDGE_HTTP_TOKEN` | `cli, acceptance` | `Gateway or probe credential input. Remote helper reads its private file instead` | `True` |
| `DOT_BRIDGE_LEAD_EFFORT` | `supervise` | `Lead override before general effort` | `False` |
| `DOT_BRIDGE_MANAGED_INSTANCE` | `gateway, http_server` | `Internal child identity` | `False` |
| `DOT_BRIDGE_MAX_CONCURRENT` | `delegate` | `Active delegation cap, 8, clamp 1..32` | `False` |
| `DOT_BRIDGE_MODEL` | `analytics, asb, supervise, gateway` | `Model override for these routes` | `False` |
| `DOT_BRIDGE_MSYS_ARGS` | `msys_paths, dot_bridge` | `Path conversion marker` | `False` |
| `DOT_BRIDGE_OAI_CLIENT_VERSION` | `backend, gateway` | `Catalog client version override` | `False` |
| `DOT_BRIDGE_PC_ROOT` | `cli` | `Read-only PC root` | `False` |
| `DOT_BRIDGE_PODMAN` | `workspace, mcp_stdio, supervise_protocol` | `Enable sandbox tests with 1` | `False` |
| `DOT_BRIDGE_PODMAN_DISTRO` | `workspace_exec` | `Windows distribution, podman-machine-default` | `False` |
| `DOT_BRIDGE_PODMAN_IMAGE` | `workspace_exec` | `Image, localhost/dot-python:1` | `False` |
| `DOT_BRIDGE_PODMAN_PYTHONPATH` | `workspace_exec` | `Sandbox Python path, /work/src` | `False` |
| `DOT_BRIDGE_ROOM_BACKGROUND_LOCK_TIMEOUT` | `delegate` | `Room lock, 2 s, clamp 0..30` | `False` |
| `DOT_BRIDGE_ROOM_PREPARE` | `backend` | `Opt-in prepare request` | `False` |
| `DOT_BRIDGE_ROOM_QUIET_SECONDS` | `delegate, ws` | `Quiet period, 6 s, clamp 0..120` | `False` |
| `DOT_BRIDGE_SSH` | `tailnet_worker` | `SSH executable. SCP is a sibling` | `False` |
| `DOT_BRIDGE_SUPERVISE_EFFORT` | `supervise` | `Lead and worker fallback before medium` | `False` |
| `DOT_BRIDGE_TAILBRIDGE_COMMIT` | `tailnet_worker` | `Paired full revision override` | `False` |
| `DOT_BRIDGE_TAILBRIDGE_SHA256` | `tailnet_worker` | `Paired digest override` | `False` |
| `DOT_BRIDGE_TAILSCALE_CLI` | `tailnet_worker` | `PC client path` | `False` |
| `DOT_BRIDGE_TASKS_ROOT` | `workspace_exec` | `Podman store, ~/.local/share/dot-tasks` | `False` |
| `DOT_BRIDGE_TS_CONTROL_RELAY` | `tailnet_worker, userland.sh` | `Relay override or off` | `False` |
| `DOT_BRIDGE_TS_CREDENTIAL_FILE` | `tailnet_worker` | `Local API token or OAuth file. CLI wins.` | `True` |
| `DOT_BRIDGE_TS_DERP_WS_STOCK` | `tailnet_worker` | `Stock relay mode, on` | `False` |
| `DOT_BRIDGE_TS_OAUTH_FILE` | `tailnet_worker` | `Fallback for DOT_BRIDGE_TS_CREDENTIAL_FILE` | `True` |
| `DOT_BRIDGE_TS_TAG` | `tailnet_worker` | `Tag selection, tag:dot-cloud-workers` | `False` |
| `DOT_BRIDGE_UV_ARGS` | `dot_bridge.ps1` | `Internal argument channel for the launcher` | `False` |
| `DOT_BRIDGE_WIRE_FILE` | `wire` | `Wire override path` | `False` |
| `DOT_BRIDGE_WORKER_EFFORT` | `supervise` | `Worker override before general effort` | `False` |
| `DOT_BRIDGE_WORKER_SPARES` | `worker_plane, gateway` | `Spare target, 1, range 0..4` | `False` |
| `DOT_BRIDGE_WORKER_STRATEGIES` | `worker_plane` | `Comma-separated creation strategies` | `False` |
| `DOT_BRIDGE_WORKER_SUBAGENTS` | `worker_plane, gateway` | `Native worker collaboration opt-in, default client` | `False` |
| `DOT_BRIDGE_WORKER_TURN_REDUNDANCY` | `worker_plane` | `Redundant turn fields on 1` | `False` |
| `DOT_BRIDGE_WORKSPACE_ROOT` | `cli, agents, mcp_stdio` | `Project callbacks and conditional supervision` | `False` |
| `DOT_RECORDER_CODEX` | `runtime_env` | `Codex CLI pin after DOT_BRIDGE_CODEX_BIN` | `False` |
| `DOT_RECORDER_DIR` | `exec_recorder` | `Legacy log directory` | `False` |
| `DRIVERDATA` | `PS` | `Clean mode session copy as DriverData` | `False` |
| `DTN_ID_HELPER` | `tailnet_worker` | `Helper recursion sentinel` | `False` |
| `EDITOR` | `PS, env.sh` | `Fallback editor` | `False` |
| `GOPATH` | `env.sh` | `Go workspace selection` | `False` |
| `HOME` | `dot_bridge, workspace_exec, cloud_worker_env, tailnet_worker, env.sh, rootbox, headless` | `Worker and launcher homes. The Local Work sandbox uses /tmp.` | `False` |
| `HOMEDRIVE` | `PS` | `Clean mode session copy as HOMEDRIVE` | `False` |
| `HOMEPATH` | `PS` | `Clean mode session copy as HOMEPATH` | `False` |
| `HTTPS_PROXY` | `rootbox` | `Proxy pass-through, literal case` | `False` |
| `HTTP_PROXY` | `rootbox` | `Proxy pass-through, literal case` | `False` |
| `LESS` | `env.sh` | `Pager settings` | `False` |
| `LOCALAPPDATA` | `acceptance, hosts, log_review, runtime_env, PS` | `Packages, logs, executable lookup and protected paths / Clean mode session copy as LOCALAPPDATA` | `False` |
| `LOGONSERVER` | `PS` | `Clean mode session copy as LOGONSERVER` | `False` |
| `NO_COLOR` | `usage_table, PS` | `Output color` | `False` |
| `NO_PROXY` | `rootbox` | `Proxy pass-through, literal case` | `False` |
| `NPM_CONFIG_PREFIX` | `env.sh` | `Node prefix` | `False` |
| `OS` | `dot_bridge.ps1` | `Windows_NT launcher branch` | `False` |
| `PAGER` | `env.sh` | `Pager` | `False` |
| `PATH` | `runtime_env, gateway, workspace_exec, dot_bridge.cmd, PS, env.sh, tailnet_worker, headless` | `Discovery and child forwarding. The Local Work sandbox uses /usr/bin:/bin.` | `False` |
| `PATHEXT` | `gateway` | `Windows child fallback` | `False` |
| `PROCESSOR_ARCHITECTURE` | `install.ps1` | `Windows architecture` | `False` |
| `PROCESSOR_ARCHITEW6432` | `install.ps1` | `Native Windows architecture under emulation` | `False` |
| `PROGRAMDATA` | `PS` | `Clean mode session copy as ProgramData` | `False` |
| `PROGRAMFILES` | `runtime_env, PS` | `Installed application roots / Clean mode session copy as ProgramFiles` | `False` |
| `PROGRAMFILES(X86)` | `PS` | `Clean mode session copy as ProgramFiles(x86)` | `False` |
| `PROGRAMW6432` | `PS` | `Clean mode session copy as ProgramW6432` | `False` |
| `PUBLIC` | `PS` | `Clean mode session copy as PUBLIC` | `False` |
| `PWD` | `rootbox, workspace_exec` | `Shell working directory` | `False` |
| `REQUESTS_CA_BUNDLE` | `install.sh` | `Worker CA fallback` | `False` |
| `RUST_LOG` | `acceptance` | `Inherit or warn` | `False` |
| `SESSIONNAME` | `PS` | `Clean mode session copy as SESSIONNAME` | `False` |
| `SSL_CERT_FILE` | `install.sh, rootbox, remote_mcp` | `Worker or remote client CA file` | `False` |
| `SYSTEMDRIVE` | `PS` | `Clean mode session copy as SystemDrive` | `False` |
| `SYSTEMROOT` | `workspace_exec, gateway, PS` | `Windows tools and child fallback / Clean mode session copy as SystemRoot` | `False` |
| `TEMP` | `PS, gateway` | `Temporary path protection and fallback` | `False` |
| `TMP` | `PS, gateway` | `Temporary path protection and fallback` | `False` |
| `TMPDIR` | `workspace_exec` | `Child temporary files` | `False` |
| `TZ` | `runtime_env` | `Time zone override` | `False` |
| `USERDNSDOMAIN` | `PS` | `Clean mode session copy as USERDNSDOMAIN` | `False` |
| `USERDOMAIN` | `PS` | `Clean mode session copy as USERDOMAIN` | `False` |
| `USERDOMAIN_ROAMINGPROFILE` | `PS` | `Clean mode session copy as USERDOMAIN_ROAMINGPROFILE` | `False` |
| `USERNAME` | `PS` | `Clean mode session copy as USERNAME` | `False` |
| `USERPROFILE` | `dot_bridge.ps1, dot_bridge.cmd, PS` | `Home resolution / Clean mode session copy as USERPROFILE` | `False` |
| `UV_OFFLINE` | `install_mcp` | `Forward to Codex MCP when nonempty` | `False` |
| `UV_PROJECT_ENVIRONMENT` | `dot_bridge` | `Shared checkout UV environment` | `False` |
| `UV_PYTHON_INSTALL_DIR` | `install_mcp` | `Forward to Codex MCP when nonempty` | `False` |
| `VISUAL` | `PS` | `Preferred editor` | `False` |
| `WINDIR` | `gateway, PS` | `Windows child fallback / Clean mode session copy as windir` | `False` |
| `XDG_BIN_HOME` | `dot_bridge, dot_bridge.ps1, dot_bridge.cmd` | `uv lookup` | `False` |
| `XDG_DATA_HOME` | `runtime_env` | `Private Codex installation on Unix` | `False` |
| `XDG_RUNTIME_DIR` | `workspace_exec` | `Podman pass-through` | `False` |
| `http_proxy` | `rootbox` | `Proxy pass-through, literal case` | `False` |
| `https_proxy` | `rootbox` | `Proxy pass-through, literal case` | `False` |
| `no_proxy` | `rootbox` | `Proxy pass-through, literal case` | `False` |

## Files and ownership

H means the Codex home. D means its `.dot_bridge` directory. U means the profile data folder. P means the registry sidecar.

L means the launcher folder. A means Claude Code. R means the remote home. W means the worker home.

F and J mean the worker state and share directories under `.local`. Braces and stars mark variable names.

| Location | Scope | Owner | Use |
| --- | --- | --- | --- |
| `$PROFILE.CurrentUserAllHosts` | `Profile` | `PS` | `Managed alias and argument completion` |
| `%LOCALAPPDATA%/Claude*/*/claude-code/*/*/claude.exe` | `Setup and client` | `hosts` | `Claude desktop app's bundled CLI, read-only; install-mcp runs the newest when claude is not on PATH` |
| `%LOCALAPPDATA%/DotBridge/tools/codex.exe` | `Install` | `runtime_env` | `Private Windows CLI` |
| `%LOCALAPPDATA%/DotBridge/tools/codex.exe.lock` | `Install` | `post_install` | `Serialize private Windows CLI replacement and removal` |
| `%LOCALAPPDATA%/Packages/OpenAI.Codex_*/LocalCache/Local/Codex/Logs/????/??/??/*.log` | `Profile` | `acceptance log_review` | `Desktop logs` |
| `--tailscale-credential-file or DOT_BRIDGE_TS_CREDENTIAL_FILE` | `Tailnet` | `tailnet_worker` | `Local API token or OAuth file. Also accepts --tailscale-oauth-file or DOT_BRIDGE_TS_OAUTH_FILE.` |
| `--token-file or probe file` | `Managed gateway, remote plan and logs` | `cli` | `Server or probe credential input` |
| `/etc/apt/{sources.list,sources.list.d/debian.sources,apt.conf.d/90dot-bridge-ca}` | `Worker installation` | `install.sh` | `Root branch` |
| `/etc/profile.d/dot-bridge-cloud-worker.sh` | `Worker installation` | `install.sh` | `Root branch` |
| `/etc/sudoers.d/90-dot-bridge-agent` | `Worker installation` | `install.sh` | `Root branch` |
| `/tmp/.dtn-id-helper` | `Tailnet` | `tailnet_worker` | `Compatibility staging` |
| `/tmp/dot-bridge-cw-install.sh` | `Worker installation` | `cloud_worker_env` | `Bootstrap script` |
| `/tmp/dot_bridge-pull.*/p.* and /tmp/dot_bridge-read.*/head` | `Workers and cloud` | `env_access` | `Split and bounded read scratch` |
| `/workspace/.dot-bridge-inputs` | `Workers and cloud` | `input_files` | `Input readiness` |
| `/workspace/AGENTS.md or /workspace/AGENTS.dot-bridge.md` | `Worker installation` | `userland.sh install.sh` | `Worker hint with alternate destination` |
| `/workspace/NOTES.md` | `Workers and cloud` | `agents` | `Optional continuity notes` |
| `A/CLAUDE.md` | `Install` | `documentation` | `Claude Code instructions` |
| `A/projects/**/*.jsonl and profile or --claude-dir variants` | `Sessions and reporting` | `usage_sources` | `Claude usage input` |
| `A/skills/dot-bridge/SKILL.md` | `Setup and client` | `hosts` | `Claude Code install` |
| `A/skills/{name}/SKILL.md` | `Install` | `documentation` | `Claude Code skills` |
| `D/agents/export-{hash}.lock` | `Workers and cloud` | `agents` | `Export serialization` |
| `D/agents/team.lock` | `Workers and cloud` | `agents` | `Team serialization` |
| `D/agents/{custody-name-sha256}.closed` | `Workers and cloud` | `agents` | `Hash of custody and name. Close receipts and retired key hashes last seven days.` |
| `D/agents/{name-sha256}.closed` | `Workers and cloud` | `agents` | `Legacy close receipt. Check ownership before using it when the current receipt is missing.` |
| `D/agents/{name-sha256}.json` | `Workers and cloud` | `agents` | `Worker, delivery receipts and claims until close` |
| `D/agents/{session}.owner` | `Workers and cloud` | `agents` | `Session lease` |
| `D/analytics.jsonl` | `Sessions and reporting` | `analytics` | `Per-turn telemetry` |
| `D/analytics.lock` | `Sessions and reporting` | `analytics` | `Ledger lock` |
| `D/bindings/links/{sha256}.json` | `Workers and cloud` | `provider_bridge` | `Private response and paused tool lookup` |
| `D/bindings/{hash40}.json` | `Workers and cloud` | `provider_bridge` | `Conversation mapping` |
| `D/catalog.json or config model_catalog_json path` | `Setup and client` | `catalog install_mcp` | `Picker catalog` |
| `D/circuit-*.json` | `Setup and client` | `upstream` | `Open circuit expiry` |
| `D/cloud-config.lock` | `Workers and cloud` | `cloud_worker_env` | `Publication lock` |
| `D/cloud-cooldown.json` | `Workers and cloud` | `container_lock` | `Wait estimate` |
| `D/cloud-snapshot.pending` | `Workers and cloud` | `cloud_worker_env` | `Build marker` |
| `D/cloud_worker_env.json` | `Workers and cloud` | `cloud_worker_env` | `Saved selection` |
| `D/computer.json` | `Local Work` | `headless` | `Private installation, owner digest, executor and active service settings` |
| `D/computer.lock` | `Local Work` | `headless` | `Protect the registration record` |
| `D/computer.serve.lock` | `Local Work` | `headless` | `Allow one service or registration at a time per profile` |
| `D/contract.json` | `Setup and client` | `contract` | `Last contract state` |
| `D/delegations/results.lock` | `Sessions and reporting` | `delegate` | `Result update` |
| `D/delegations/{id}.cancel` | `Sessions and reporting` | `delegate` | `Stop request` |
| `D/delegations/{id}.json` | `Sessions and reporting` | `cli delegate` | `Background result` |
| `D/dot-pools.json` | `Gateway` | `profiles` | `Optional pool membership and consent` |
| `D/dot_worker_limit.json` | `Setup and client` | `dot_limits` | `Worker refusal with an optional retry time from ListTurns` |
| `D/env/audit.jsonl` | `Workers and cloud` | `env_access` | `Direct access ledger` |
| `D/env/audit.lock` | `Workers and cloud` | `env_access` | `Audit lock` |
| `D/env/env-{handle}.lock` | `Workers and cloud` | `env_access` | `Standalone startup and cleanup mutex` |
| `D/env/leases.json` | `Workers and cloud` | `env_access` | `Private handles, lifecycle and cleanup confirmations` |
| `D/env/leases.json.lock` | `Workers and cloud` | `env_access` | `Lease lock before container lock` |
| `D/exec-events-{UTC day}.jsonl or --log-dir` | `Sessions and reporting` | `exec_recorder` | `Daily events. Unpinned fallback directories only` |
| `D/fleet/{name}/*.lock` | `Fleet` | `fleet` | `Submission and supervisor leases` |
| `D/fleet/{name}/state.json` | `Fleet` | `fleet` | `Private session, activity and watchdog state` |
| `D/fleet/{name}/stop` | `Fleet` | `fleet` | `Supervisor stop request` |
| `D/gateway-access.jsonl or --log-file` | `Managed gateway, remote plan and logs` | `cli gateway` | `Request ledger` |
| `D/gateway-child.log[.1 through .3]` | `Managed gateway, remote plan and logs` | `gateway` | `Rotating child output` |
| `D/gateway-settings.json` | `Managed gateway, remote plan and logs` | `gateway` | `Saved settings` |
| `D/gateway-update-{instance}[.draining]` | `Managed gateway, remote plan and logs` | `gateway` | `Queued replacement` |
| `D/gateway.lock` | `Managed gateway, remote plan and logs` | `gateway` | `Lifecycle serialization` |
| `D/gateway.owner` | `Managed gateway, remote plan and logs` | `gateway` | `Child lease` |
| `D/hedge-cleanup/*.json` | `Workers and cloud` | `hedge` | `Private archive receipts` |
| `D/locks/{key}.lock` | `Sessions and reporting` | `sessions` | `Project serialization` |
| `D/managed-container.json[.mutex]` | `Workers and cloud` | `container_lock` | `Slot and mutex` |
| `D/managed-token.txt` | `Managed gateway, remote plan and logs` | `gateway` | `Private provider credential` |
| `D/managed.json` | `Managed gateway, remote plan and logs` | `gateway` | `Active record` |
| `D/model-aliases.json` | `Setup and client` | `model_aliases` | `Optional alias definitions` |
| `D/orbit_daily_limit.json` | `Setup and client` | `dot_limits` | `Private Dot daily notice` |
| `D/pools/*/*.lock` | `Gateway` | `pool` | `Conversation, retry and probe locks` |
| `D/pools/*/affinity.sqlite3*` | `Gateway` | `affinity` | `Private routing state and journals` |
| `D/pricing-cache.json` | `Sessions and reporting` | `pricing` | `Fetched pricing` |
| `D/pricing.json` | `Sessions and reporting` | `pricing` | `Pricing override` |
| `D/quota-preflight.json` | `Sessions and reporting` | `quota_cache` | `Quota cache` |
| `D/refresh-last.json` | `Setup and client` | `auth` | `Refresh report` |
| `D/remote-mcp-{port}-{target-hash}.tls/prepare.lock` | `Managed gateway, remote plan and logs` | `remote_mcp` | `Serialize relay preparation` |
| `D/remote-mcp-{port}-{target-hash}.tls/{ca.pem,server.pem,server.key,relay.py}` | `Managed gateway, remote plan and logs` | `remote_mcp` | `Per-target TLS relay and private server key` |
| `D/remote-mcp-{port}-{target-hash}.token[.lock]` | `Managed gateway, remote plan and logs` | `remote_mcp` | `Prepared private local file and lock` |
| `D/replay/*` | `Setup and client` | `replay` | `Private account-scoped worker turn receipts and locks` |
| `D/room-abandoned.json` | `Sessions and reporting` | `delegate` | `Abandoned turn state` |
| `D/room-replies.json` | `Sessions and reporting` | `delegate` | `Private keyed post and ordered reply digests` |
| `D/room-turn.lock` | `Sessions and reporting` | `delegate` | `Room turn lock` |
| `D/sessions.json` | `Sessions and reporting` | `sessions` | `Project sessions` |
| `D/sessions.lock` | `Sessions and reporting` | `sessions` | `Registry lock` |
| `D/setup-cloud.json` | `Setup and client` | `install_mcp` | `Cloud setup stamp` |
| `D/setup-cloud.lock` | `Setup and client` | `install_mcp` | `Background setup serialization` |
| `D/setup.lock` | `Setup and client` | `install_mcp` | `Configuration updates` |
| `D/stop-{instance}` | `Managed gateway, remote plan and logs` | `gateway` | `Stop signal` |
| `D/tailnet/known_hosts_{node-sha}` | `Tailnet` | `tailnet_worker` | `Host key pin. Node status lives in the worker registry` |
| `D/tailnet/locks/{hash}.lock` | `Tailnet` | `tailnet_worker` | `Membership lock` |
| `D/upstream-last.json` | `Setup and client` | `upstream` | `Failure summary` |
| `D/usage-index-claude.json` | `Sessions and reporting` | `usage_sources usage_report` | `Claude index` |
| `D/usage-index.json` | `Sessions and reporting` | `usage_sources usage_report` | `Codex rollout index` |
| `D/wire.json or DOT_BRIDGE_WIRE_FILE` | `Setup and client` | `wire` | `Wire overrides` |
| `D/workers/drift.json` | `Workers and cloud` | `worker_plane` | `Protocol drift counts` |
| `D/workers/fork-ledger.json` | `Workers and cloud` | `fork_ledger` | `Record slot recovery checks. Prune created thread IDs after six hours and settled attempts after seven days on the next update` |
| `D/workers/fork-ledger.json.lock` | `Workers and cloud` | `fork_ledger` | `Persistent lock for fork ledger updates` |
| `D/workers/fork-slot-{index}.lock` | `Workers and cloud` | `worker_plane` | `Fork capacity` |
| `D/workers/managed-owner.json` | `Workers and cloud` | `worker_plane` | `Account, host, worker, owner and process identity for fork recovery` |
| `D/workers/managed.lock` | `Workers and cloud` | `worker_plane` | `Serialize managed allocation and cleanup` |
| `D/workers/registry.corrupt-{stamp}.json` | `Workers and cloud` | `worker_plane` | `Quarantine` |
| `D/workers/registry.json` | `Workers and cloud` | `worker_plane` | `Worker registry` |
| `D/workers/registry.json.bak` | `Workers and cloud` | `worker_plane` | `Last good copy. Check this if the primary is missing or damaged.` |
| `D/workers/registry.lock` | `Workers and cloud` | `worker_plane` | `Serialization` |
| `D/workers/seed.lock` | `Workers and cloud` | `worker_plane` | `Fork seed` |
| `D/workers/sources.json` | `Workers and cloud` | `worker_plane` | `Source discovery` |
| `D/workers/strategies.json` | `Workers and cloud` | `worker_plane` | `Strategy results` |
| `D/workers/{hash}.acquire.lock` | `Workers and cloud` | `worker_plane` | `Binding acquisition` |
| `D/workers/{owner}.owner` | `Workers and cloud` | `worker_plane` | `Pool lease` |
| `Desktop or Programs/ChatGPT Profiles/ChatGPT (NAME).lnk` | `Profile` | `PS` | `Per-profile shortcuts` |
| `F/bootstrap.{pid,out,rc}` | `Worker installation` | `cloud_worker_env` | `Bootstrap process, output, result` |
| `F/install.log or /var/log/dot-bridge-cloud-worker.log` | `Worker installation` | `install.sh` | `Install log` |
| `F/script.sha256` | `Worker installation` | `cloud_worker_env` | `Bootstrap stamp` |
| `F/setup.json and /workspace/.dot-bridge-setup.json` | `Worker installation` | `userland.sh` | `Installed facts and workspace copy` |
| `F/setup.log` | `Worker installation` | `userland.sh` | `Per-user log` |
| `H/.dot_bridge/docs.json` | `Install` | `documentation` | `Installed hashes for skills and instructions` |
| `H/.dot_bridge/docs.lock` | `Install` | `documentation` | `Serialize local skill updates` |
| `H/.dot_bridge/docs.pending` | `Install` | `documentation` | `Interrupted update journal` |
| `H/AGENTS.md` | `Setup and client` | `install_mcp` | `Delegation hint block` |
| `H/auth.json` | `Setup and client` | `auth PS` | `Sign-in state` |
| `H/auth.lock` | `Setup and client` | `auth` | `Direct refresh lock` |
| `H/config.toml` | `Setup and client` | `install_mcp desktop` | `Provider, MCP and user catalog settings` |
| `H/dot_bridge_refresh.lock` | `Setup and client` | `auth` | `Refresh coordination` |
| `H/logs_2.sqlite` | `Managed gateway, remote plan and logs` | `log_review` | `Codex log review` |
| `H/models_cache.json` | `Setup and client` | `catalog contract` | `Codex model cache` |
| `H/skills/dot-bridge/SKILL.md` | `Setup and client` | `install_mcp cli` | `Codex install` |
| `H/skills/{name}/SKILL.md` | `Install` | `documentation` | `Client skills in a selected home` |
| `H/supervise/{job}.json and {job}.lock` | `Sessions and reporting` | `mcp_stdio supervise_store` | `Supervisor job and lock` |
| `H/{AGENTS.md,skills,rules,prompts} or selected seed` | `Profile` | `PS` | `Seed input and destination, blocked patterns in PS` |
| `H/{sessions,archived_sessions}/**/rollout-*.jsonl[.zst]` | `Sessions and reporting` | `usage_sources` | `Codex usage input` |
| `H/{sqlite,.sandbox,logs,plugins,vendor_imports}/` | `Profile` | `PS` | `Home activity input` |
| `J/installed/{tool}` | `Worker installation` | `userland.sh` | `Installed version marks` |
| `J/pins.tsv` | `Worker installation` | `userland.sh` | `Local pin data` |
| `J/tailbridge.pin` | `Worker installation` | `userland.sh` | `Actual pin` |
| `L/cg_profile.ps1 and L/cg_profile.cmd` | `Profile` | `PS` | `Installed launcher and companion` |
| `L/cg_profile.ps1.previous` | `Profile` | `PS` | `Previous launcher` |
| `L/dot_bridge{,.cmd,.ps1}` | `Setup and client` | `install_mcp` | `Bridge shims` |
| `L/dot_executor{,.cmd,.ps1}` | `Setup and client` | `install_mcp` | `Recorder shims` |
| `OUT/last-NAME.md` | `Fleet` | `fleet` | `Latest Codex report under --out` |
| `OUT/progress-NAME.md` | `Fleet` | `fleet` | `Worker checkpoints under --out` |
| `P/backups/cg_profiles.{stamp}.{reason}.json` | `Profile` | `PS` | `Most recent 30` |
| `P/backups/powershell-profile.{stamp}-{id}.ps1` | `Profile` | `PS` | `Shell profile backup` |
| `P/backups/seed/{stamp-name}*/` | `Profile` | `PS` | `Displaced seed items` |
| `P/edit-{stamp}-{id}.json` | `Profile` | `PS` | `Validated editor scratch` |
| `P/icons/chatgpt.ico` | `Profile` | `PS` | `Stable shortcut icon` |
| `P/launch.log` | `Profile` | `PS` | `Over 1 MiB retains last 2000 lines` |
| `P/state.json` | `Profile` | `PS` | `Last launch data` |
| `R/.incoming-{nonce}[.installed]/{token,SKILL.md,ca.pem}` | `Managed gateway, remote plan and logs` | `remote_mcp` | `Remote staging and cleanup` |
| `R/.install-* and temporary sibling of SKILL.md` | `Managed gateway, remote plan and logs` | `remote_mcp` | `Atomic staging` |
| `R/ca.pem` | `Managed gateway, remote plan and logs` | `remote_mcp` | `Public trust anchor for the client shell` |
| `R/catalog.json` | `Managed gateway, remote plan and logs` | `remote_mcp` | `Remote picker` |
| `R/config.toml` | `Managed gateway, remote plan and logs` | `remote_mcp` | `Remote provider and required MCP` |
| `R/mcp-headers.sh` | `Managed gateway, remote plan and logs` | `remote_mcp` | `Header helper` |
| `R/skills/dot-bridge/SKILL.md` | `Managed gateway, remote plan and logs` | `remote_mcp` | `Remote skill` |
| `R/token` | `Managed gateway, remote plan and logs` | `remote_mcp` | `Private remote provider credential` |
| `U or H sibling .cg-trash/{label}-{leaf?}-{stamp}*` | `Profile` | `PS` | `Recoverable purge` |
| `U/ and U/.codex/` | `Profile` | `PS profiles` | `Separate app data and home unless custom or shared` |
| `U/{Default,Crashpad,sentry,logs,web/Codex}/` | `Profile` | `PS` | `App activity input. Stock app owns its default data root` |
| `U/{Local State,lockfile,browser-sidebar-page-states.json,statsig-state.json}` | `Profile` | `PS` | `Discovery markers` |
| `W/.agents/skills/{cloud-worker-ops,tailbridge}/SKILL.md` | `Worker installation` | `cloud_worker_env userland.sh` | `Worker skills` |
| `W/.cache/dot-bridge-cloud-worker/{digest}` | `Worker installation` | `userland.sh` | `Download cache` |
| `W/.config/dot-bridge-cloud-worker/env.sh` | `Worker installation` | `userland.sh` | `Shell settings` |
| `W/.dtn-k/{key,install.log,up.log,id-helper}` | `Tailnet` | `tailnet_worker` | `Private ephemeral join state` |
| `W/.dtn-tailbridge[.part.*]` | `Tailnet` | `tailnet_worker, userland.sh` | `Verified helper` |
| `W/.dtn/{bridge.sh,environment.sh,ssh-user-bin/id}` | `Tailnet` | `session-start.sh tailnet_worker` | `Rootless node and compatibility helpers` |
| `W/.local/{bin,opt}/ and W/.cargo/bin` | `Worker installation` | `userland.sh` | `Installed tools and links` |
| `W/.profile and W/.bashrc` | `Worker installation` | `userland.sh` | `Startup hooks` |
| `scripts/dot_bridge/.venv or .venv-{os} or UV_PROJECT_ENVIRONMENT` | `Setup and client` | `dot_bridge` | `Local sync state, isolated preview on Windows` |
| `scripts/dot_bridge/cloud_worker/AGENTS.md` | `Package` | `distribution` | `Checkout source` |
| `scripts/dot_bridge/cloud_worker/env.sh` | `Package` | `distribution` | `Checkout source` |
| `scripts/dot_bridge/cloud_worker/install.sh` | `Package` | `distribution` | `Checkout source` |
| `scripts/dot_bridge/cloud_worker/pins.tsv` | `Package` | `distribution` | `Checkout source` |
| `scripts/dot_bridge/cloud_worker/rootbox` | `Package` | `distribution` | `Checkout source` |
| `scripts/dot_bridge/cloud_worker/session-start.sh` | `Package` | `distribution` | `Checkout source` |
| `scripts/dot_bridge/cloud_worker/skills/cloud-worker-ops/SKILL.md` | `Package` | `distribution` | `Checkout source` |
| `scripts/dot_bridge/cloud_worker/start-skill.md` | `Package` | `distribution` | `Checkout source` |
| `scripts/dot_bridge/cloud_worker/userland.sh` | `Package` | `distribution` | `Checkout source` |
| `scripts/dot_bridge/pyproject.toml` | `Package` | `distribution` | `Checkout source` |
| `scripts/dot_bridge/uv.lock` | `Package` | `distribution` | `Checkout source` |
| `skills/dot-bridge/SKILL.md in checkout` | `Setup and client` | `agent_spec hosts` | `Source skill` |
| `uv tool dir/dot-bridge/uv-receipt.toml` | `Tool installation` | `distribution` | `Verify public launchers against the selected installation before setup or removal` |
| `{Claude config}.bridge.lock` | `Setup and client` | `hosts` | `Installer lock` |
| `{Claude config}.dot_bridge-install.json` | `Setup and client` | `hosts` | `Installer record` |
| `{H,A}/.dot_bridge/backups/skill-link-*` | `Setup and client` | `hosts` | `Detached directory link under the chosen host root` |
| `{changed file}.dot_bridge-backup-{UTC}[-N]` | `Setup and client` | `install_mcp hosts` | `Configuration, catalog, hint or skill backup` |
| `{cwd}/.mcp.json` | `Setup and client` | `hosts` | `Claude project config` |
| `{data-home}/dot-bridge/tools/codex.lock` | `Install` | `post_install` | `Lock the private Unix CLI for replacement or removal. Use XDG_DATA_HOME or ~/.local/share.` |
| `{data}/SKILL.md` | `Install` | `distribution` | `Packaged delegation skill` |
| `{data}/cg_profile.ps1` | `Install` | `distribution` | `Packaged profile script` |
| `{data}/cloud_worker/` | `Install` | `distribution` | `Worker payload` |
| `{data}/skills/{name}/SKILL.md` | `Install` | `distribution` | `Package skill sources` |
| `{desktop-dir}/claude_desktop_config.json` | `Setup and client` | `hosts` | `Claude Desktop Chat` |
| `{dir}/.{leaf}.{id}.tmp or {icon}.{id}.tmp` | `Profile` | `PS` | `Same-directory staged writes` |
| `{dir}/.{leaf}.{unique}.tmp` | `Setup and client` | `fileio backend` | `Atomic updates and staged downloads` |
| `{exec log dir}/exec-control.json` | `Sessions and reporting` | `exec_proxy` | `WebSocket control discovery, private` |
| `{install}/AppxManifest.xml and app/resources/*.ico` | `Profile` | `PS` | `MSIX discovery and icon input` |
| `{local-parent}/.{dest}.{unique}.dot_bridge-partial` | `Workers and cloud` | `env_access` | `Pull scratch` |
| `{remote-parent}/.dot_bridge-partial.*` | `Workers and cloud` | `env_access` | `Push/write staging` |
| `{target-parent}/.workspace-* or .dot-bridge-*` | `Workers and cloud` | `workspace result_files` | `Workspace or result staging` |
| `{task root}/{root,run}/` | `Sessions and reporting` | `workspace_exec` | `Podman storage under ~/.local/share/dot-tasks by default` |
| `~/.agents/skills/{name}/SKILL.md` | `Install` | `documentation` | `Shared user skills` |
| `~/.cache/dot_bridge-acceptance/run-*` | `Managed gateway, remote plan and logs` | `acceptance` | `Disposable probe directory` |
| `~/.cg_profiles.json` | `Profile` | `PS profiles` | `Registry. ConfigPath / --config or CG_PROFILES_CONFIG override` |
| `~/.claude.json or {explicit config dir}/.claude.json` | `Setup and client` | `hosts` | `Claude Code config. Also probe ~/claude-profiles/*/.claude (hosts:294)` |
| `~/.config/dot_bridge/control-relay` | `Tailnet` | `tailnet_worker` | `Relay fallback` |
| `~/.dot-bridge-proxy.sh` | `Workers and cloud` | `env_access` | `Guest shell proxy setup` |
| `~/.dot_bridge/compute/{account}/draft.lock` | `Workers and cloud` | `container_lock` | `Owned draft selection lock` |
| `~/.dot_bridge/compute/{account}/fork-{hash}.lock` | `Workers and cloud` | `worker_plane` | `Per-source lock shared across profiles on the account` |
| `~/.dot_bridge/compute/{account}/{slot}/cloud-cooldown.json` | `Workers and cloud` | `container_lock` | `Per-account fork and per-configuration draft slots, mutexes and cooldowns` |
| `~/.dot_bridge/compute/{account}/{slot}/managed-container.json[.mutex]` | `Workers and cloud` | `container_lock` | `Per-account fork and per-configuration draft slots and mutexes` |
| `~/.local/share/dot-bridge/tools/codex` | `Install` | `runtime_env` | `Private Unix CLI` |

## Failure reference

Preserve unknown upstream codes. Check the redacted message. Verify delivery before retrying a write.

| Code | Source | Recovery |
| --- | --- | --- |
| `account_restricted` | `agent_spec` | `Check plan, subscription and regional eligibility.` |
| `admission_denied` | `asb` | `Verify the selected profile and its permissions.` |
| `admission_refused` | `agent_spec` | `The server refused to start the turn. Check agent_list before retrying.` |
| `admission_rejected` | `asb` | `Inspect the redacted cause and operation status before retrying.` |
| `admission_unknown` | `asb` | `Inspect the redacted cause and operation status before retrying.` |
| `artifacts_not_negotiated` | `responses` | `Set x-dot-bridge-artifacts to references for Chat.` |
| `asb_rpc_error` | `agent_spec` | `The worker service returned an error. For submission=unknown, check agent_list. Do not resend unconfirmed work. For a started turn, call agent_wait. After rejection, check request_key_reusable before retrying.` |
| `auth_error` | `agent_spec` | `Authentication failed. Run dot_bridge doctor and sign in again.` |
| `backend_error` | `agent_spec` | `The Dot backend returned an error. For submission=unknown, check agent_list. Do not resend unconfirmed work. For a started turn, call agent_wait. After rejection, check request_key_reusable before retrying.` |
| `batch_aborted` | `agent_spec` | `A sibling could not start. Check member_actions with agent_result on the batch.` |
| `batch_failed` | `agent_spec` | `Every assignment failed. Causes differ. Inspect failed_members. Follow next_call.` |
| `bridge_error` | `errors` | `Inspect the redacted cause and operation status before retrying.` |
| `busy` | `agent_spec` | `The session has no free worker slots or a follow-up already occupies the queue. Call agent_wait before retrying.` |
| `cancelled` | `agent_spec` | `The turn stopped before completion. Call agent_list to check for pending work.` |
| `catalog_busy` | `catalog` | `Check pending work and retry only after the indicated delay.` |
| `cleanup_pending` | `agent_spec` | `Cleanup or a close receipt remains unconfirmed. Follow retry_advice. Retry agent_close or use env gc for standalone leases.` |
| `client_disconnected` | `provider_bridge` | `Inspect worker status before starting another turn.` |
| `closed` | `agent_spec` | `This MCP session is shutting down.` |
| `closed_generation` | `agent_spec` | `This worker closed. You cannot reuse a closed worker's key for seven days. This applies to request_key under the same spawn name. Check key_expires_at. Call agent_spawn with a fresh request_key.` |
| `cloud_env_busy` | `agent_spec` | `The account's cloud container is in use, reserved or cooling down. Check agent_list and dot_bridge doctor. Close an idle worker with agent_close or follow the recovery advice. Wait retry_after_s seconds before retrying.` |
| `cloud_env_config_error` | `agent_spec` | `Run dot_bridge cloudenv verify. For stale content run dot_bridge cloudenv update.` |
| `cloud_env_connecting` | `agent_spec` | `The cloud environment is connecting. Retry in 5 seconds.` |
| `cloud_env_expired` | `agent_spec` | `The worker's cloud container lease expired; it cannot be revived. Close this worker and spawn again.` |
| `cloud_env_offline` | `agent_spec errors` | `Inspect the redacted cause and operation status before retrying.` |
| `codex_credits_disabled` | `agent_spec` | `backend=codex spends Codex credits, which this server does not allow. Use backend=dots (Dot credits). To allow Codex credits: start the MCP server with --allow-codex-credits (for example dot_bridge mcp --tool-set agents --allow-codex-credits), then restart the host. The install-mcp command does not accept this flag.` |
| `completion_mismatch` | `agent_spec` | `The completion does not match this worker and turn. Check agent_wait.` |
| `conflict` | `errors` | `The request conflicts with the current state. Check the resource's status.` |
| `connection_gone` | `exec_proxy` | `Check the session and recover pending results before reconnecting.` |
| `context_window_too_small` | `agent_spec` | `That context_window leaves no room above the worker's preamble. Use at least 56000.` |
| `conversation_conflict` | `provider_bridge` | `Inspect the redacted cause and operation status before retrying.` |
| `delegation_error` | `errors` | `Inspect the redacted cause and operation status before retrying.` |
| `destructive_tool_disabled` | `agent_spec` | `This server blocks mutations. Ask the operator to enable the required tools.` |
| `disabled` | `worker_plane` | `Inspect the redacted cause and operation status before retrying.` |
| `discovery_failed` | `worker_plane` | `Inspect the redacted cause and operation status before retrying.` |
| `dot_worker_limit` | `agent_spec` | `Dot refused this turn at a worker limit. The Dot reset time is unknown. Check quota.limits and honor retry_after when present. Retry later on Dot credits. agent_capabilities reset windows apply only to Codex credits.` |
| `dots_declined` | `agent_spec` | `The Dot room refused the fallback request. Retry once, then report.` |
| `dots_incomplete` | `agent_spec` | `The Dot room returned a partial report. Retry once, then report.` |
| `dots_room_changed` | `agent_spec` | `The Dot room changed while a report was being recovered. Spawn again.` |
| `dots_unconfirmed` | `agent_spec` | `The Dot room did not confirm the request. Check agent_list before retrying.` |
| `duplicate_job` | `mcp_stdio` | `Inspect the redacted cause and operation status before retrying.` |
| `echo_error` | `echo` | `Check the selected offline fixture.` |
| `edge_blocked` | `agent_spec` | `Upstream edge challenge. Check egress, VPN and client version before retrying.` |
| `empty_bearer_token` | `http_server` | `Inspect the redacted cause and operation status before retrying.` |
| `env_bad_response` | `cloud_env env_access` | `Correct the input or enable the required server feature.` |
| `env_command_failed` | `env_access` | `Inspect the redacted cause and operation status before retrying.` |
| `env_integrity` | `env_access` | `Compare both file hashes. Keep the original until verification passes.` |
| `env_target_is_directory` | `env_access` | `Choose a file destination in the remote folder.` |
| `environment` | `worker_plane` | `Inspect the redacted cause and operation status before retrying.` |
| `environment_not_found` | `cloud_env` | `Inspect the redacted cause and operation status before retrying.` |
| `environment_not_ready` | `env_access mcp_stdio` | `Inspect the redacted cause and operation status before retrying.` |
| `environment_unsupported` | `agent_spec` | `That environment is not available to workers. Use environment=managed or none.` |
| `environment_unverified` | `agent_spec` | `The bridge could not verify the cloud environment's identity or receipt, so it did not use it. Run dot_bridge cloudenv verify. Check pending items after dot_bridge env gc.` |
| `error` | `delegate` | `Inspect the redacted cause and operation status before retrying.` |
| `exec_control_error` | `exec_proxy` | `Inspect the redacted cause and operation status before retrying.` |
| `exec_control_missing_target` | `exec_proxy` | `Correct the input or enable the required server feature.` |
| `exec_control_unknown_method` | `exec_proxy` | `Inspect the redacted cause and operation status before retrying.` |
| `execution_deadline` | `agent_spec` | `The worker reached its deadline. Call agent_result to check for a draft.` |
| `exit_code_missing` | `env_access tailnet_worker` | `Correct the input or enable the required server feature.` |
| `expired` | `delegate` | `Inspect the redacted cause and operation status before retrying.` |
| `failed` | `sessions` | `Inspect the redacted cause and operation status before retrying.` |
| `file_auth_required` | `artifacts` | `Authenticate before using files.` |
| `file_not_found` | `artifacts` | `Upload the file again in the same scope.` |
| `file_output_disabled` | `agent_spec` | `save_to and export_artifacts require serve --mcp-result-root DIR. Use extract_files for client-side files.` |
| `file_purpose` | `artifacts` | `Use user_data or vision for images.` |
| `file_store_full` | `artifacts` | `Delete unused files or wait for expiry.` |
| `file_type_mismatch` | `agent_spec` | `The bytes do not match the file extension. Call agent_send to request the correct file in a base64 FILE block.` |
| `forbidden` | `agent_spec` | `Access denied. Check permissions and workspace sharing.` |
| `forbidden_host` | `http_server` | `Check the configured host allowlist and request authority.` |
| `forbidden_origin` | `http_server` | `Use an authorized native client for the loopback endpoint.` |
| `gateway_busy` | `gateway` | `Check pending work and retry only after the indicated delay.` |
| `gateway_record_invalid` | `gateway` | `Check ownership and the managed record before repair.` |
| `gateway_running` | `gateway` | `Check the lease and active requests before changing gateway settings.` |
| `gateway_settings_changed` | `gateway` | `Compare saved and effective settings before a conditional stop.` |
| `gateway_start_failed` | `gateway` | `Read the managed child log. Verify the configured port is free.` |
| `gateway_stop_timeout` | `gateway` | `Check the managed PID and active requests before another stop.` |
| `gateway_unhealthy` | `gateway` | `Check the selected port, ownership and recent child log.` |
| `generation_mismatch` | `agent_spec` | `The worker generation changed. Check agent_list.` |
| `image_generation_failed` | `result_recovery` | `Verify inline bytes and file scope. Try a client tool or managed render.` |
| `incomplete` | `http_server` | `Inspect the redacted cause and operation status before retrying.` |
| `incomplete_body` | `http_server` | `Inspect the redacted cause and operation status before retrying.` |
| `inherited_history` | `worker_plane` | `Discard the fork. Check the seed source and its inherited turns.` |
| `input_file_refused` | `agent_spec` | `Check the root, paths, media format and input limits.` |
| `input_upload_failed` | `agent_spec` | `The input files could not be written into the container. Close and spawn again.` |
| `inputs_not_ready` | `agent_spec` | `File staging has not finished. inputs_ready covers file staging only. It can be true before startup when you send no files. Before execution, check agent_list. Wait for exec_ready=true and inputs_ready=true.` |
| `insufficient_quota` | `http_server` | `Check pending work and retry only after the indicated delay.` |
| `internal_error` | `delegate` | `Inspect the redacted cause and operation status before retrying.` |
| `interrupted` | `asb env_access agents` | `Work stopped or the owner exited. Check agent_result for worker progress. Do not resend while admission remains unknown.` |
| `invalid_argument` | `asb` | `Correct the input or enable the required server feature.` |
| `invalid_bearer_token` | `http_server` | `Correct the input or enable the required server feature.` |
| `invalid_binding` | `provider_bridge replay` | `The binding or turn receipt is invalid. Verify the original result before retrying.` |
| `invalid_compressed_body` | `http_server` | `Correct the input or enable the required server feature.` |
| `invalid_file_upload` | `artifacts` | `Check multipart fields and file size.` |
| `invalid_json` | `http_server` | `Correct the input or enable the required server feature.` |
| `invalid_media` | `agent_spec` | `The media is invalid. Check the indicated field, base64 encoding and MIME type.` |
| `invalid_read_only_mode` | `exec_recorder` | `Correct the input or enable the required server feature.` |
| `invalid_registry` | `agent_spec` | `A local record or backup is invalid. Preserve the files and restore a verified copy before retrying.` |
| `invalid_request_error` | `http_server` | `Correct the input or enable the required server feature.` |
| `invalid_response` | `agent_spec` | `The reply was malformed or the inventory exceeded the page limit. Repeat the read. Run dot_bridge doctor if the limit persists.` |
| `invalid_tool_call` | `room_protocol` | `Check nonce, names, arguments, schema and batch size.` |
| `length_required` | `http_server` | `Send a Content-Length for the complete JSON request.` |
| `local_io` | `env_access` | `Inspect the redacted cause and operation status before retrying.` |
| `lookup_failed` | `capability_cache` | `Inspect the redacted cause and operation status before retrying.` |
| `media_busy` | `media` | `Wait for a free decoder and retry.` |
| `media_timeout` | `media` | `Check encoding and format or convert the attachment locally.` |
| `media_too_large` | `agent_spec` | `The media exceeds a limit. Reduce file size, pixels or duration.` |
| `media_unavailable` | `media` | `Check encoding and format or convert the attachment locally.` |
| `media_url_refused` | `media` | `Use inline data or a file reference.` |
| `method_not_allowed` | `http_server` | `Read the Allow header and select a supported HTTP method.` |
| `missing_bearer_token` | `http_server` | `Correct the input or enable the required server feature.` |
| `missing_host` | `http_server` | `Correct the input or enable the required server feature.` |
| `model_not_found` | `catalog http_server` | `Read the live catalog for this profile before selecting a model.` |
| `name_in_use` | `agent_spec` | `That name is taken. Pick another name for agent_spawn. For recovery, call agent_adopt on the parent after its owner exits.` |
| `network_isolation_unsupported` | `agent_spec` | `The offline config could not be verified. The worker did not start.` |
| `newer_turn_pending` | `agent_spec` | `Older servers refused exports while work was pending. Wait or pin a completed turn.` |
| `no_aeon_id` | `worker_plane` | `Inspect the redacted cause and operation status before retrying.` |
| `no_source` | `worker_plane` | `Check available fork sources and the selected seed policy.` |
| `not_found` | `worker_plane errors` | `The backend has no such resource or route. Run dot_bridge doctor.` |
| `not_implemented` | `worker_plane` | `Inspect the redacted cause and operation status before retrying.` |
| `not_owner` | `agent_spec` | `Another session owns this worker. After the owner exits, call agent_adopt.` |
| `not_submitted` | `agent_spec` | `Recovery found no submission or a verified rejection. Follow next_call. Reuse the original key only if request_key_reusable is true.` |
| `orbit_daily_limit` | `agent_spec` | `Dot reached its daily limit. Check agent_capabilities before retrying.` |
| `out_of_credits` | `agent_spec` | `Codex credits are exhausted until reset_at. Use backend=dots (Dot credits).` |
| `partial_failure` | `agent_spec` | `Some assignments failed. Inspect failed_members. For partial exports, call agent_result with allow_partial=true.` |
| `payload_too_large` | `http_server` | `Reduce the encoded and decoded body sizes before retrying.` |
| `pc_ambiguous` | `cloud_env` | `Inspect the redacted cause and operation status before retrying.` |
| `pc_root_refused` | `cloud_env` | `Inspect the redacted cause and operation status before retrying.` |
| `pc_root_required` | `cloud_env` | `Correct the input or enable the required server feature.` |
| `pool_replay_required` | `pool` | `Send the full history and portable media without previous_response_id.` |
| `pool_unavailable` | `pool` | `Check member capacity and retry after the indicated delay.` |
| `pool_uncertain` | `pool` | `Retry the same request to reattach.` |
| `port_in_use` | `gateway` | `Select an unused loopback port and verify the current owner.` |
| `pricing_fetch` | `pricing` | `Inspect the redacted cause and operation status before retrying.` |
| `pricing_invalid` | `pricing` | `Correct the input or enable the required server feature.` |
| `profile_isolation_error` | `errors` | `Use the selected home or explicitly allow the intended profile.` |
| `purged` | `worker_plane` | `Inspect the redacted cause and operation status before retrying.` |
| `queue_timeout` | `agent_spec` | `The queue wait expired before admission. Check agent_list before retrying.` |
| `rate_limit_exceeded` | `http_server` | `Check pending work and retry only after the indicated delay.` |
| `reauth_required` | `agent_spec` | `The sign-in expired. Run dot_bridge doctor and sign in again.` |
| `refresh_app_server_exited` | `auth` | `Inspect the redacted cause and operation status before retrying.` |
| `refresh_busy` | `auth` | `Check pending work and retry only after the indicated delay.` |
| `refresh_failed` | `auth` | `Inspect the redacted cause and operation status before retrying.` |
| `refresh_spawn_failed` | `auth` | `Inspect the redacted cause and operation status before retrying.` |
| `refresh_timeout` | `auth` | `Check pending work and retry only after the indicated delay.` |
| `refresh_unavailable` | `auth runtime_env` | `Inspect the redacted cause and operation status before retrying.` |
| `registry_busy` | `agent_spec` | `Another process holds the worker registry. Retry shortly.` |
| `registry_unavailable` | `agent_spec` | `The local worker registry could not be written. Retry shortly.` |
| `request_key_conflict` | `agent_spec` | `This key identifies another request. You cannot reuse a closed worker's key for seven days. This applies to request_key under the same spawn name. Use a new request_key for new work with agent_spawn or agent_send.` |
| `request_timeout` | `agent_spec http_server` | `Check pending work and retry only after the indicated delay.` |
| `result_file_refused` | `agent_spec` | `The bridge refused a file operation. Check paths, FILE markers and limits. Retry agent_result with corrected arguments.` |
| `room_busy` | `agent_spec` | `Another Dot room turn is running. Retry shortly.` |
| `room_conflict` | `backend` | `Wait for the active room turn. Check its outcome before retrying.` |
| `room_delivery_rejected` | `backend` | `Inspect the redacted cause and operation status before retrying.` |
| `room_empty_reply` | `ws` | `Read the final turn state and check whether the message arrived.` |
| `room_error` | `backend` | `Inspect the redacted cause and operation status before retrying.` |
| `room_failed` | `http_server` | `Inspect the redacted cause and operation status before retrying.` |
| `room_forbidden` | `backend` | `Check the selected account and room sharing permissions.` |
| `room_not_found` | `backend` | `Check the Dot identity and room access for this profile.` |
| `room_send_uncertain` | `backend` | `Read recent room messages before sending again.` |
| `room_temporarily_unavailable` | `backend` | `Inspect the redacted cause and operation status before retrying.` |
| `room_turn_ended` | `ws` | `Inspect the redacted cause and operation status before retrying.` |
| `room_turn_failed` | `delegate, ws` | `Inspect the redacted cause and operation status before retrying.` |
| `room_turn_interrupted` | `ws` | `Inspect the redacted cause and operation status before retrying.` |
| `room_unavailable` | `backend` | `Inspect the redacted cause and operation status before retrying.` |
| `route_not_found` | `http_server` | `Check the HTTP method and decoded path against the route table.` |
| `rpc_unavailable` | `agent_spec` | `The server no longer offers a method the worker needs. The bridge may need an update.` |
| `seed_turn_failed` | `worker_plane` | `Inspect the redacted cause and operation status before retrying.` |
| `server_busy` | `http_server` | `Check pending work and retry only after the indicated delay.` |
| `session_limit` | `http_server` | `Check pending work and retry only after the indicated delay.` |
| `session_not_found` | `http_server` | `Initialize a fresh MCP session under the same principal.` |
| `strategy_failed` | `worker_plane` | `Check pending work and retry only after the indicated delay.` |
| `stream_lost` | `agent_spec` | `The bridge could not verify the final answer. For a partial draft, call agent_result with save_to and allow_partial=true.` |
| `submission_error` | `async_cli` | `Inspect the redacted cause and operation status before retrying.` |
| `tailnet_credential_auth_key` | `tailnet_worker` | `A join key cannot list or delete devices. Use an API token or OAuth client. Run dot_bridge tailnet setup.` |
| `tailnet_join_failed` | `agent_spec` | `The container could not join the tailnet; the turn itself is unaffected.` |
| `tailnet_leave_unverified` | `agent_spec` | `The tailnet node may still be listed; the operator should check it.` |
| `tailnet_unavailable` | `agent_spec` | `The tailnet join is not configured on this server. Leave tailnet out.` |
| `thread_not_found` | `agent_spec` | `The worker's remote thread is gone. Close this worker and spawn again.` |
| `thread_prefix_ambiguous` | `exec_store` | `Select the complete thread ID from the current roster.` |
| `timeout` | `agent_spec delegate sessions ws` | `Check pending work and retry only after the indicated delay.` |
| `timeout_error` | `agent_spec` | `The server did not answer in time. For submission=unknown, check agent_list. Do not resend unconfirmed work. For a started turn, call agent_wait. After rejection, check request_key_reusable before retrying.` |
| `tool_not_advertised` | `agent_spec` | `The worker called a tool it was not given; the call was refused.` |
| `tool_refusal_failed` | `asb` | `Inspect the redacted cause and operation status before retrying.` |
| `tool_timeout` | `asb` | `Check pending work and retry only after the indicated delay.` |
| `turn_failed` | `asb` | `Inspect the redacted cause and operation status before retrying.` |
| `turn_finished` | `asb provider_bridge` | `Inspect the redacted cause and operation status before retrying.` |
| `turn_stalled` | `asb` | `Inspect the redacted cause and operation status before retrying.` |
| `turn_timeout` | `agent_spec` | `Startup or execution timed out. Check submission and next_call before retrying. The Dot turn timeout starts at admission (turn creation). It sets an approximate limit on model time. Cancellation and cleanup can take longer. For a partial draft, call agent_result with save_to and allow_partial=true.` |
| `unconfirmed` | `worker_plane` | `Inspect the redacted cause and operation status before retrying.` |
| `unexpected` | `contract` | `Inspect the redacted cause and operation status before retrying.` |
| `unexpected_error` | `cli` | `Inspect the redacted cause and operation status before retrying.` |
| `unknown` | `log_review` | `Inspect the redacted cause and operation status before retrying.` |
| `unknown_id` | `agent_spec` | `No worker or resource matches that name or ID. Check agent_list or the resource list.` |
| `unknown_tool_call` | `asb` | `Inspect the redacted cause and operation status before retrying.` |
| `unknown_turn_status` | `asb` | `Inspect the redacted cause and operation status before retrying.` |
| `unsupported` | `worker_plane` | `Correct the input or enable the required server feature.` |
| `unsupported_content_encoding` | `http_server` | `Correct the input or enable the required server feature.` |
| `unsupported_effort` | `agent_spec` | `The model or worker cannot use that effort. Dot workers refuse ultra and persistent. Check agent_capabilities for supported efforts.` |
| `unsupported_media` | `agent_spec` | `Use managed storage or a client tool for unsupported media.` |
| `unsupported_server_request` | `asb` | `Correct the input or enable the required server feature.` |
| `unsupported_service_tier` | `agent_spec` | `Dot routes cannot confirm Fast. Omit service_tier or use default.` |
| `unsupported_transfer_encoding` | `http_server` | `Correct the input or enable the required server feature.` |
| `update_config_unavailable` | `agent_spec` | `The server refused the worker configuration (UpdateConfig). Retry; report it if it repeats.` |
| `upstream_unavailable` | `agent_spec` | `The service was unavailable. If remote_turn_created is true, check agent_result first. Follow next_call. If retry_after_ms applies, wait that long before retrying. For an unknown provider submission, wait reconcile_after seconds and check dot_bridge replay status.` |
| `usage_limit_exceeded` | `agent_spec` | `The Codex quota refused the turn. Use backend=dots or wait for the reset.` |
| `validation_error` | `agent_spec` | `An argument or combination is invalid. Check the named fields and retry.` |
| `wait_deadline` | `async_cli` | `Inspect the redacted cause and operation status before retrying.` |
| `worker_closing` | `agent_spec` | `The worker is closing. Collect outstanding results with agent_wait. Repeat agent_close.` |
| `worker_failed` | `agent_spec` | `The worker gave no reason for the failure. Check agent_list before retrying.` |
| `worker_lost` | `agent_spec` | `The worker cannot continue its history. Follow next_call. Check agent_list before repeating work.` |
| `worker_released` | `agent_spec` | `The worker was released while the turn started. Spawn again.` |
| `worker_unavailable` | `agent_spec` | `No Dot worker could be forked. Tell the user; do not switch backend silently.` |
| `workspace_missing` | `mcp_stdio` | `Correct the input or enable the required server feature.` |
| `workspace_offline` | `mcp_stdio` | `Call dot_environment_action(action='wake'). Wait until dot_environment_status reports connected. Retry the original call.` |

| JSON-RPC | Meaning |
| --- | --- |
| `-32800` | `Request cancelled` |
| `-32700` | `Parse error` |
| `-32603` | `Internal error` |
| `-32602` | `Invalid parameters` |
| `-32601` | `Method missing` |
| `-32600` | `Invalid request` |
| `-32000` | `Server busy, application failure or policy refusal` |

CLI success returns 0. A refused operation normally returns 1. Argument errors return 2. Child processes can return their own status.

After setup, `post-install` runs `doctor --local-only`. Exit 10 means only sign-in remains. Exit 5 means the check failed or other issues remain. Check the report. Run `dot_bridge env gc` for pending cleanup.
