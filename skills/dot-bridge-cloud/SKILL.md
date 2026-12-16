---
name: dot-bridge-cloud
description: "Manage cloud workers and snapshots. Join, inspect or leave a tailnet. Use tailnet ssh or scp, move files and check slot lifetime."
---
<!-- bridge-sha256: PinnedSha256=19a23e200ac0364a96bbbb8ea0bb41b3a47a37e0886f3021db3eff04fcb593fd -->

# dot-bridge-cloud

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

## Managed worker on the gateway host

Ask for `agent_spawn(name="review", prompt="Print the hostname", environment="managed")` on the client.
Use Dot credits. Check the route. Wait for the first turn.

inputs_ready covers file staging only. It can be true before startup when you send no files. Before execution, check agent_list. Wait for exec_ready=true and inputs_ready=true.

Each account can run one managed fork and one draft per owned configuration.
Profiles on the account share these slots. A capacity refusal delays only the affected slot.

Each profile allows 8 live managed jobs and 64 MiB of input.
Queued follow-ups count towards both limits. Check `queue_reason` and `queued_s` in `agent_list`.
Set `queue_timeout_s` for queueing. The default is 300 seconds.

The Dot turn timeout starts at admission (turn creation). It sets an approximate limit on model time. Cancellation and cleanup can take longer. Acquisition and fork use a separate startup budget. First-turn input staging uses turn time.

Check `managed_slot` in `agent_capabilities`. Run `dot_bridge doctor` for a held reservation.
Use `dot_bridge env gc` to check orphaned reservations. Keep the files if `blocked_check` reports missing evidence.

A worker can keep its container for follow-ups.
A completed batch assignment releases its container. An idle worker can yield to queued work.

Keep-alive traffic cannot reserve a slot. Session expiry, stream heartbeats and container cleanup are separate.
Poll status without spending a model turn. After close, verify both the archive and the stopped container.

Request writes explicitly. The built-in offline setup has a blank installer and start skill.

Check overrides for added skills and setup. Disabled networking can still leave platform proxy variables.
Inspect the selected configuration before building a snapshot. A failed fresh lookup can block admission.

## Tailnet on the operator PC

Select a connected managed worker. Keep one UTF-8 credential file on the operator PC.
Use a Tailscale API access token alone or on an `api_key=` line.
For an OAuth client, put `client_id=` and `client_secret=` on separate lines.
Scope OAuth writes to `auth_keys` and `devices:core` for the worker tag.

The CLI accepts `--tailscale-credential-file` or its alias `--tailscale-oauth-file`.
Either flag overrides `DOT_BRIDGE_TS_CREDENTIAL_FILE` and its fallback `DOT_BRIDGE_TS_OAUTH_FILE`.
Set DOT_BRIDGE_TS_CREDENTIAL_FILE in the MCP server process for automatic joins and cleanup.
A managed gateway removes this variable. Start the MCP server directly for automatic joins.

The bridge uses the credential locally. Only a single-use, ephemeral, preauthorized key reaches the worker.

Reserve the worker tag for this bridge. Reap can delete offline devices with that tag.
Bad credentials can block spawn. A later join error can leave the turn intact.

Preview the tagOwners change with `dot_bridge tailnet setup --tailscale-credential-file FILE --dry-run --json`.
OAuth setup needs `policy_file` access.
Review the proposed line. Repeat with `--yes` instead of `--dry-run` to apply it.
An empty owner list lets Tailscale administrators apply the tag.

After setup, you may replace the API token with scoped OAuth credentials and revoke the token.
An auth key alone cannot list or delete devices for verified teardown.

Only the operator manages membership. Verify the joined peer before SSH or SCP.

The leading colon selects the worker side. Compare the file digest after each transfer.

```sh
dot_bridge tailnet status --worker NAME
dot_bridge tailnet join --worker NAME --tailscale-credential-file FILE
dot_bridge tailnet status --worker NAME --live
dot_bridge tailnet ssh --worker NAME -- hostname
dot_bridge tailnet scp --worker NAME -- input.txt :/workspace/input.txt
dot_bridge tailnet scp --worker NAME -- :/workspace/report.txt report.txt
dot_bridge tailnet leave --worker NAME --tailscale-credential-file FILE
dot_bridge tailnet reap --tailscale-credential-file FILE --dry-run
```

Verify removal.
If leave is unverified, check the node separately before retrying. Review the reap count before deleting anything.

## Compute without model calls

Use `dot_bridge env preflight --target pc` to check readiness without executing anything.
Run `dot_bridge env start --json`. Managed compute uses a separate quota bucket from Dot models.

Substitute the returned worker for HANDLE. Verify running state before exec.
For guest background work use `setsid sh job.sh </dev/null >job.log 2>&1 &`.
Finish with `dot_bridge env stop --worker HANDLE`. Check for deletion.

The full set lists `env_start` and `env_stop` even when the server blocks mutations. Full stdio allows mutations by default. To block them, start `dot_bridge mcp --tool-set full --disable-destructive-tools`. To restore access, restart stdio without that flag. HTTP blocks mutations by default. To allow them, start `dot_bridge serve --mcp-tool-set full --enable-destructive-tools`.

Doctor and env gc retry pending cleanup and preserve running forks and drafts.
Export named outputs before release. Check the SHA-256 digest. Restore via files.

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

### env

`Direct, agent-free access to a cloud environment: a managed worker's container (--worker) or the Dot's own workspace (--target dot-workspace). Every call is audited locally (env history).`

```sh
dot_bridge env --help
```

### env start

`Start managed compute without a model turn.`

```sh
dot_bridge env start
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--draft` | `draft StoreTrue arity 0, default False` | `Threadless owned-config draft. Stop explicitly with env stop.` |
| `--proxy` | `proxy StoreTrue arity 0, default False` | `Install guest shell proxy and trusted CA settings.` |

### env preflight

`Check executor readiness without executing.`

```sh
dot_bridge env preflight --target pc
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--worker` | `worker Store arity 1, default None, group 1 optional` | `worker` |
| `--target` | `target Store arity 1, default None, choices dot-workspace, pc, group 1 optional` | `target` |

### env stop

`Close and verify a standalone environment.`

```sh
dot_bridge env stop --worker HANDLE
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--worker` | `worker Store arity 1, default None, required` | `Handle returned by env start.` |

### env gc

`Retry unfinished cleanup, preserving running leases.`

```sh
dot_bridge env gc
```

### env status

`Connection status and phase.`

```sh
dot_bridge env status --worker NAME
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--worker` | `worker Store arity 1, default None` | `An agent_spawn name, a worker key, or a key-hash prefix from workers list.` |
| `--target` | `target Store arity 1, default None, choices dot-workspace, pc` | `dot-workspace: the Dot's own cloud workspace (explicit opt-in; every verb). pc: this account's connected PC, status and info only: exec, read and write there would run through the cloud relay, outside the desktop app's guard and the Plane 3 recorder, so they are refused.` |

### env info

`Shell and working directory.`

```sh
dot_bridge env info --worker NAME
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--worker` | `worker Store arity 1, default None` | `An agent_spawn name, a worker key, or a key-hash prefix from workers list.` |
| `--target` | `target Store arity 1, default None, choices dot-workspace, pc` | `dot-workspace: the Dot's own cloud workspace (explicit opt-in; every verb). pc: this account's connected PC, status and info only: exec, read and write there would run through the cloud relay, outside the desktop app's guard and the Plane 3 recorder, so they are refused.` |

### env exec

`Run one argv (after --) with no agent.`

```sh
dot_bridge env exec --worker NAME -- hostname
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--worker` | `worker Store arity 1, default None` | `An agent_spawn name, a worker key, or a key-hash prefix from workers list.` |
| `--target` | `target Store arity 1, default None, choices dot-workspace, pc` | `dot-workspace: the Dot's own cloud workspace (explicit opt-in; every verb). pc: this account's connected PC, status and info only: exec, read and write there would run through the cloud relay, outside the desktop app's guard and the Plane 3 recorder, so they are refused.` |
| `--output-bytes-cap` | `output_bytes_cap Store/int arity 1, default None` | `Bytes of stdout/stderr or file data returned (default 65536).` |
| `--cwd` | `cwd Store arity 1, default None` | `Absolute working directory (worker default /workspace).` |
| `--timeout-ms` | `timeout_ms Store/int arity 1, default None` | `Command timeout, 1000..600000 (default 60000).` |
| `argv` | `argv Store arity ..., default None` | `-- COMMAND ARGS...` |

### env read

`Read one file.`

```sh
dot_bridge env read --worker NAME /workspace/in
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--worker` | `worker Store arity 1, default None` | `An agent_spawn name, a worker key, or a key-hash prefix from workers list.` |
| `--target` | `target Store arity 1, default None, choices dot-workspace, pc` | `dot-workspace: the Dot's own cloud workspace (explicit opt-in; every verb). pc: this account's connected PC, status and info only: exec, read and write there would run through the cloud relay, outside the desktop app's guard and the Plane 3 recorder, so they are refused.` |
| `--output-bytes-cap` | `output_bytes_cap Store/int arity 1, default None` | `Bytes of stdout/stderr or file data returned (default 65536).` |
| `path` | `path Store arity 1, default None, required` | `path` |
| `--out` | `out Store arity 1, default None, local path` | `Download the whole file. Omit --output-bytes-cap in this mode.` |
| `--force` | `force StoreTrue arity 0, default False` | `Replace an existing --out file.` |

### env write

`Write one file (verified by sha256).`

```sh
dot_bridge env write --worker NAME /workspace/in --text data
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--worker` | `worker Store arity 1, default None` | `An agent_spawn name, a worker key, or a key-hash prefix from workers list.` |
| `--target` | `target Store arity 1, default None, choices dot-workspace, pc` | `dot-workspace: the Dot's own cloud workspace (explicit opt-in; every verb). pc: this account's connected PC, status and info only: exec, read and write there would run through the cloud relay, outside the desktop app's guard and the Plane 3 recorder, so they are refused.` |
| `path` | `path Store arity 1, default None, required` | `path` |
| `--from` | `from_file Store arity 1, default None, local path, group 1 required` | `Local file to upload.` |
| `--text` | `text Store arity 1, default None, group 1 required` | `Text to write (UTF-8).` |

### env ls

`List a directory.`

```sh
dot_bridge env ls --worker NAME /workspace
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--worker` | `worker Store arity 1, default None` | `An agent_spawn name, a worker key, or a key-hash prefix from workers list.` |
| `--target` | `target Store arity 1, default None, choices dot-workspace, pc` | `dot-workspace: the Dot's own cloud workspace (explicit opt-in; every verb). pc: this account's connected PC, status and info only: exec, read and write there would run through the cloud relay, outside the desktop app's guard and the Plane 3 recorder, so they are refused.` |
| `path` | `path Store arity 1, default None, required` | `path` |

### env push

`Upload a local file (chunked, sha256-verified).`

```sh
dot_bridge env push --worker NAME input.txt /workspace/in
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--worker` | `worker Store arity 1, default None` | `An agent_spawn name, a worker key, or a key-hash prefix from workers list.` |
| `--target` | `target Store arity 1, default None, choices dot-workspace, pc` | `dot-workspace: the Dot's own cloud workspace (explicit opt-in; every verb). pc: this account's connected PC, status and info only: exec, read and write there would run through the cloud relay, outside the desktop app's guard and the Plane 3 recorder, so they are refused.` |
| `local` | `local Store arity 1, default None, required` | `local` |
| `remote` | `remote Store arity 1, default None, required` | `remote` |

### env pull

`Download a remote file (chunked, sha256-verified).`

```sh
dot_bridge env pull --worker NAME /workspace/in output.txt
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--worker` | `worker Store arity 1, default None` | `An agent_spawn name, a worker key, or a key-hash prefix from workers list.` |
| `--target` | `target Store arity 1, default None, choices dot-workspace, pc` | `dot-workspace: the Dot's own cloud workspace (explicit opt-in; every verb). pc: this account's connected PC, status and info only: exec, read and write there would run through the cloud relay, outside the desktop app's guard and the Plane 3 recorder, so they are refused.` |
| `remote` | `remote Store arity 1, default None, required` | `remote` |
| `local` | `local Store arity 1, default None, required` | `local` |
| `--force` | `force StoreTrue arity 0, default False` | `Replace an existing local file.` |

### env history

`Recent direct calls from the local audit log.`

```sh
dot_bridge env history
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--limit` | `limit Store/int arity 1, default 50` | `limit` |

### workers

`Inspect and manage forked Dot workers (backend=dots, worker plane).`

```sh
dot_bridge workers list
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `workers_action` | `workers_action Store arity 1, default None, required, choices list, probe, gc, close` | `workers action` |
| `key` | `key Store arity ?, default None` | `close: the worker key, or a key-hash prefix from workers list.` |
| `--model` | `model Store arity 1, default 'gpt-6.2-sol'` | `probe: requested model.` |
| `--effort` | `effort Store arity 1, default 'low'` | `probe: requested reasoning effort.` |
| `--context-window` | `context_window Store/int arity 1, default None` | `probe: requested context window (at least 32000).` |
| `--older-than` | `older_than Store/float arity 1, default 86400.0` | `gc: idle seconds before archiving.` |
| `--refresh` | `refresh StoreTrue arity 0, default False` | `list: rescan Dot threads instead of the cache.` |
| `--show-ids` | `show_ids StoreTrue arity 0, default False` | `Print raw thread ids and key hashes.` |
| `--worker-strategy` | `worker_strategy Append arity 1, default None, choices prewarm_orbit, fork, fork_full, direct_source, worker_tool_create` | `Worker creation strategy, repeatable, tried in order (default: bounded forks). Both forks require empty history or one verified seed turn. prewarm_orbit is opt-in only: its Dot quota admission rests on a client-supplied service label, recorded per worker as billing_basis=client_service_label. Also DOT_BRIDGE_WORKER_STRATEGIES (comma list).` |

Use `dot_bridge workers probe` to test a fork. Review idle entries before `dot_bridge workers gc`. Use `dot_bridge workers close KEY` for one worker.

### tailnet

`Manage tagged Tailscale nodes for managed workers. Keep the API access token or OAuth client on the operator PC.`

```sh
dot_bridge tailnet --help
```

### tailnet setup

`Check the local credential and preview the tagOwners entry. In Tailscale Settings, open Keys, then Generate access token. Choose 1 to 90 days. The token grants your role's full API permissions. You may revoke it after setup. Keep a valid credential for join, leave and reap. For least privilege, open Trust credentials, then Credential, then OAuth, then Generate credential. Grant auth_keys and devices:core write access only for tag:dot-cloud-workers. OAuth setup needs policy_file access to inspect or edit policy. Ready confirms policy access and the tag definition. Join and cleanup still need the worker scopes. The bridge uses either credential locally. Workers receive only single-use, ephemeral, preauthorized keys.`

```sh
dot_bridge tailnet setup --tailscale-credential-file FILE --dry-run --json
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--tailscale-oauth-file --tailscale-credential-file` | `tailscale_oauth_file Store arity 1, default None, local path` | `Local UTF-8 file with one API access token (optional api_key= prefix) or client_id= and client_secret= lines. Overrides DOT_BRIDGE_TS_CREDENTIAL_FILE and its fallback DOT_BRIDGE_TS_OAUTH_FILE.` |
| `--dry-run` | `dry_run StoreTrue arity 0, default False, group 1 optional` | `Validate without saving changes (default).` |
| `--yes` | `yes StoreTrue arity 0, default False, group 1 optional` | `Apply the validated change if the policy still matches.` |

### tailnet status

`Safe tailnet fields per worker.`

```sh
dot_bridge tailnet status --worker NAME --live
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--tailscale-oauth-file --tailscale-credential-file` | `tailscale_oauth_file Store arity 1, default None, local path` | `Local UTF-8 file with one API access token (optional api_key= prefix) or client_id= and client_secret= lines. Overrides DOT_BRIDGE_TS_CREDENTIAL_FILE and its fallback DOT_BRIDGE_TS_OAUTH_FILE.` |
| `--worker` | `worker Store arity 1, default None` | `Only this worker.` |
| `--live` | `live StoreTrue arity 0, default False` | `Also check the node, this PC's view and a ping.` |

### tailnet join

`Join a managed worker's container.`

```sh
dot_bridge tailnet join --worker NAME --tailscale-credential-file FILE
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--tailscale-oauth-file --tailscale-credential-file` | `tailscale_oauth_file Store arity 1, default None, local path` | `Local UTF-8 file with one API access token (optional api_key= prefix) or client_id= and client_secret= lines. Overrides DOT_BRIDGE_TS_CREDENTIAL_FILE and its fallback DOT_BRIDGE_TS_OAUTH_FILE.` |
| `--worker` | `worker Store arity 1, default None, required` | `An agent_spawn name, a worker key, or a key-hash prefix.` |

### tailnet leave

`Remove the node and verify it is gone.`

```sh
dot_bridge tailnet leave --worker NAME --tailscale-credential-file FILE
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--tailscale-oauth-file --tailscale-credential-file` | `tailscale_oauth_file Store arity 1, default None, local path` | `Local UTF-8 file with one API access token (optional api_key= prefix) or client_id= and client_secret= lines. Overrides DOT_BRIDGE_TS_CREDENTIAL_FILE and its fallback DOT_BRIDGE_TS_OAUTH_FILE.` |
| `--worker` | `worker Store arity 1, default None, required` | `An agent_spawn name, a worker key, or a key-hash prefix.` |

### tailnet reap

`Delete orphaned tagged devices (offline, not held here).`

```sh
dot_bridge tailnet reap --tailscale-credential-file FILE --dry-run
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--tailscale-oauth-file --tailscale-credential-file` | `tailscale_oauth_file Store arity 1, default None, local path` | `Local UTF-8 file with one API access token (optional api_key= prefix) or client_id= and client_secret= lines. Overrides DOT_BRIDGE_TS_CREDENTIAL_FILE and its fallback DOT_BRIDGE_TS_OAUTH_FILE.` |
| `--dry-run` | `dry_run StoreTrue arity 0, default False` | `Count only.` |

### tailnet ssh

`OpenSSH as agent to the worker's node (-- ARGS).`

```sh
dot_bridge tailnet ssh --worker NAME -- hostname
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--tailscale-oauth-file --tailscale-credential-file` | `tailscale_oauth_file Store arity 1, default None, local path` | `Local UTF-8 file with one API access token (optional api_key= prefix) or client_id= and client_secret= lines. Overrides DOT_BRIDGE_TS_CREDENTIAL_FILE and its fallback DOT_BRIDGE_TS_OAUTH_FILE.` |
| `--worker` | `worker Store arity 1, default None, required` | `An agent_spawn name, a worker key, or a key-hash prefix.` |
| `argv` | `argv Store arity ..., default None` | `-- [SSH OPTIONS] [COMMAND]` |

### tailnet scp

`scp with :/remote/path for the node side.`

```sh
dot_bridge tailnet scp --worker NAME -- input.txt :/workspace/input.txt
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--tailscale-oauth-file --tailscale-credential-file` | `tailscale_oauth_file Store arity 1, default None, local path` | `Local UTF-8 file with one API access token (optional api_key= prefix) or client_id= and client_secret= lines. Overrides DOT_BRIDGE_TS_CREDENTIAL_FILE and its fallback DOT_BRIDGE_TS_OAUTH_FILE.` |
| `--worker` | `worker Store arity 1, default None, required` | `An agent_spawn name, a worker key, or a key-hash prefix.` |
| `argv` | `argv Store arity ..., default None` | `-- SRC DST (remote side as :/path)` |

### cloudenv

`The private Codex Cloud environment config managed workers fork onto (toolchains, a logged-out tailnet node, rootbox, skills; no secrets). Sources: scripts/dot_bridge/cloud_worker/.`

```sh
dot_bridge cloudenv --help
```

### cloudenv pool

`Create permanent owned configurations. No upstream delete operation is known.`

```sh
dot_bridge cloudenv pool --help
```

### cloudenv pool add

`Create permanent owned configurations. No upstream delete operation is known.`

```sh
dot_bridge cloudenv pool add 1
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `selection` | `selection Store/int arity 1, default None, required` | `Number of permanent configurations to add.` |

### cloudenv show

`Local spec, live config and the worker resolution.`

```sh
dot_bridge cloudenv show
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--show-ids` | `show_ids StoreTrue arity 0, default False` | `Print raw config and version ids.` |
| `--script` | `script StoreTrue arity 0, default False` | `Print the rendered install script only (offline).` |
| `--start-skill` | `start_skill StoreTrue arity 0, default False` | `Print the start skill only (offline).` |

### cloudenv create

`Create the config once and wait for a ready version.`

```sh
dot_bridge cloudenv create
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--no-wait` | `no_wait StoreTrue arity 0, default False` | `Return before the new version is ready.` |
| `--timeout` | `timeout Store/float arity 1, default 1800.0` | `Seconds to wait for a ready version.` |
| `--show-ids` | `show_ids StoreTrue arity 0, default False` | `Print raw config and version ids.` |

### cloudenv update

`Draft the current sources and approve them.`

```sh
dot_bridge cloudenv update
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--no-wait` | `no_wait StoreTrue arity 0, default False` | `Return before the new version is ready.` |
| `--timeout` | `timeout Store/float arity 1, default 1800.0` | `Seconds to wait for a ready version.` |
| `--show-ids` | `show_ids StoreTrue arity 0, default False` | `Print raw config and version ids.` |

### cloudenv build

`Run the install in an onboarding environment and snapshot it.`

```sh
dot_bridge cloudenv build
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--no-wait` | `no_wait StoreTrue arity 0, default False` | `Return before the new version is ready.` |
| `--timeout` | `timeout Store/float arity 1, default 1800.0` | `Seconds to wait for a ready version.` |

### cloudenv verify

`Check the live config against the sources (exit 1 when not).`

```sh
dot_bridge cloudenv verify
```

### cloudenv offline

`The network-disabled config agent_spawn network=false forks onto: show it, or create it once.`

```sh
dot_bridge cloudenv offline
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `--show-ids` | `show_ids StoreTrue arity 0, default False` | `Print raw config and version ids.` |
| `selection` | `selection Store arity ?, default 'show', choices show, create` | `selection` |

### cloudenv select

`Choose the config workers fork onto.`

```sh
dot_bridge cloudenv select base
```

| Spelling | Binding and arity | Purpose |
| --- | --- | --- |
| `selection` | `selection Store arity 1, default None, required` | `A config name, an asenvcfg_ id, base, or default (clear the choice).` |

## Negotiated MCP tools

Replace HANDLE with the worker value from env_start.

On the client, call only tools that tools/list advertises. The gateway operator sets server flags. Each example shows a tool and its JSON arguments. Check the result for errors before using its data.

HTTP legacy omits named workers. Full stdio adds supervision with a verified workspace root. Podman controls test execution.

Credits enable Codex routes. A root bounds workspace reads. Files denote a server result root on HTTP.

Without a result root, HTTP uses inline files. Destructive operations can require separate permission even when listed.

Personal fields require an explicit request where offered. Keep the default redaction for shared output.

### env_exec

`Run one command (argv) directly in a cloud environment, with no agent. Returns exit_code, stdout and stderr (capped). Targets a managed worker's container or, with target=dot-workspace, the Dot's workspace.`

`env_exec({"argv": ["hostname"], "worker": "review"})`

Required inputs are `argv`.

Check availability for `argv, cwd, output_bytes_cap, target, timeout_ms, worker`.

### env_read

`Read one file from a cloud environment: UTF-8 text, or base64 for binary data (capped).`

`env_read({"path": "/workspace/in", "worker": "review"})`

Required inputs are `path`.

Check availability for `output_bytes_cap, path, target, worker`.

### env_start

`Start managed compute without a model turn. Use worker on direct calls and env_stop.`

`env_start({"draft": false})`

Required inputs are `none`.

Check availability for `draft`.

### env_status

`Status, phase, shell and working directory of a cloud environment (also target=pc).`

`env_status({"worker": "review"})`

Required inputs are `none`.

Check availability for `target, worker`.

### env_stop

`Archive or discard a standalone environment and verify termination.`

`env_stop({"worker": "HANDLE"})`

Required inputs are `worker`.

Check availability for `worker`.

### env_write

`Write one file in a cloud environment (text or data_base64). Written through a partial file, verified by sha256, then renamed into place.`

`env_write({"path": "/workspace/in", "text": "data", "worker": "review"})`

Required inputs are `path`.

Check availability for `data_base64, path, target, text, worker`.

| Worker dependency | Pinned version |
| --- | --- |
| `tailbridge` | `PinnedRef=b91b50123aabc66d5d3cee8f389f3b93fb571560` |
| `tailbridge-fallback` | `PinnedRef=c8deb01374efc59e34ea66dbe5e7d4c2468f494e` |
| `go` | `1.27.5` |
| `rustup` | `1.29.3` |
| `rust` | `1.100.1` |
| `rg` | `16.0.0` |
| `fd` | `10.5.2` |
| `jq` | `1.8.2` |
| `yq` | `4.55.1` |
| `shellcheck` | `0.12.0` |
| `ninja` | `1.13.2` |
| `cmake` | `4.5.1` |
| `soar` | `0.14.2` |
| `rootbox-image` | `trixie-slim` |
