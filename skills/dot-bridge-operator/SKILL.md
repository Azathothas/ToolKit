---
name: dot-bridge-operator
description: "Inspect profiles, operate the gateway, route room or project work, review usage and logs, diagnose failures and test clients."
---
<!-- bridge-sha256: PinnedSha256=725b4335c42406d6f5df44815fde0eeead08de1120da3875dcb9419f99ae1d75 -->

# dot-bridge-operator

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

## Gateway host

Run `dot_bridge doctor --json` and inspect the selected profile. Check the gateway lease before changes.
Use `dot_bridge gateway status --owner-only` for ownership.
Use `dot_bridge gateway configure --port 18426` to save settings.

Start with `dot_bridge gateway start`. Stop an unused instance with `dot_bridge gateway stop --if-unused`.
Compare health, settings and backend. A matching port alone cannot prove ownership.
`dot_bridge gateway status --json` reports `in_flight` and `idle_seconds`. Null means unverified.
`dot_bridge gateway stop --if-idle 60` requires a full minute of inactivity. A refusal exits 1.

Use `dot_bridge recovery status --json` to inspect local blockers and managed reservations for this profile.
For a recorded Codex limit, preview removal with `dot_bridge recovery clear REF`. Add `--apply` to remove that refusal.
Send `x-dot-bridge-force: 1` for one try without clearing it first.
Use a refusal's `clear_ref` to clear that observation.

Run `dot_bridge recovery reconcile REF` with the exact reference from that list.
For managed references this runs the same verified recheck as `dot_bridge env gc --recheck REF`.
A stale reference or inconclusive check leaves the reservation in place. Never resend an uncertain post.

Room projects share the selected room and label their prompts. Check visibility before sending data.
A persistent subagent can reuse a separate thread.
Workspace callbacks require Codex credits, a real project subdirectory and ephemeral work.

Disable fallback and cross-profile access. Give every fanout item `ephemeral=true`.
Check each item for failure or timeout. Read the result before resetting a project.

Start with offline usage and logs. The recorder uses an explicit log directory before the profile home.

Check recording permissions and inspect activity before any kill. Preview with `--dry-run`.
Use live acceptance only with permission to spend credits. Compare route, fallback and confirmed settings.

## Workers on a Linux machine

A machine is an SSH host or a compute lease with sshd, Python 3.10 and the coding client.
Run `dot_bridge machine add build1` for a host of your own SSH configuration.
Add `--ssh-config FILE` for another configuration file, or `--lease LEASE` for a lease of this profile.

`dot_bridge machine check build1` says what is missing and what to do.
Register and check in one step with `dot_bridge machine add HOST --install-client`.
Use `--ssh-program PROGRAM` for another OpenSSH client or `--ssh-config FILE` for a separate host list.
The machine reuses a verified loopback worker gateway of this profile. A foreground `serve` with a single local
principal and a raw `--token-file` also qualifies.

Otherwise the profile can start a managed worker gateway.
The local client keeps its provider.
Start work with `dot_bridge machine run HOST NAME prompt.md --dir '~/project'` (quote the remote path).
Use `machine status HOST`, `machine answer HOST NAME`, `machine send HOST NAME next.md` and `machine kill HOST NAME`.
With `--install-client` it installs the client and its companion from the official release, checked by digest.

`machine wait` and `machine answer` tell a program how it went. Exit code 0: it finished well. 1: it ended badly, and
the state says how. 75: no end yet. With `--json` the field `verdict` says finished, ended_badly or no_end_yet.
Take a name out of the next wait after its end: a wait returns at once for a worker that has ended already.
If a machine is away, the wait says since when and goes on. Without `--timeout` it ends after 24 hours with 75.

`machine status` gives the reason of each stop: credit limit with the time when it opens again, restarted machine,
new disk, refusal by policy, result too large. `machine send` goes on after a limit and after a restart.

Then ask for
`worker_spawn(name="review", prompt="Print the hostname", environment="machine", machine="build1", workdir="/work/x")`.
Such a worker spends Dot credits and does not use the managed slot.
It has all rights of the machine's user. Say in the prompt what it must not touch, and give each worker its own folder.

The worker goes on when SSH, the tunnel or this PC goes away. Its model requests wait for the PC for up to 24 hours.
A turn has no time limit unless you set `timeout_s`.

After a restart of the machine it reports `interrupted`. Files written in the last minute may be lost or empty. Run sync or fsync important files before an outage. Use `worker_send` to continue.
`worker_close` stops a running job and keeps its files.

One supervisor process keeps the tunnels of all machines. Run `dot_bridge gateway autostart enable` once,
so that the tunnels come back after sign-in. The gateway runs 16 model turns at once unless you raise `--worker-max`.
The PC also lets 10 model requests of one machine run at once and 200 start in a minute. More of them wait.

Use `dot_bridge machine remove build1` to revoke the machine's token.
A copy of this profile cannot use the machines of the first one. Register them anew there with `machine add`.

Machines are for the owner of this profile. Other people reach them only through a shared HTTP server with
`--enable-destructive-tools`. Their workers run as the same Linux user and can read each other's files.
Nothing counts the use of each person. Revoking a person's key does not stop a job that already runs.
So give that access only to people who may have a shell on your machines.

### A lead worker

A worker on one machine can start and follow workers on other machines, without this PC in between.
Put the leases into one group with `dot_bridge compute group NAME --join TEAM`, and register each one with
`dot_bridge machine add NAME --lease NAME`. Then run `dot_bridge machine run NAME boss order.md --lead`.
Inside its turn the lead has the same machine commands (run, status, wait, answer, send, kill and list) for the
machines of the group. Its first order shows them. This PC shows the same workers in `machine status`.

Say in the order of a lead: wait in a loop, and do not end the turn while a worker runs.
After a start without an answer the state is unknown, because the worker can be running. `dot_bridge machine status`
settles it, and the same command again starts nothing twice. The workers of one handover never run in one folder together.
Each machine keeps its own token and its own tunnel to the gateway on this PC.
The machines of a group trust each other: a lead has a shell on every one.

## Fleet sessions

Run `dot_bridge fleet run docs --brief brief.md` with an approved profile.
Use `dot_bridge fleet watch docs` for progress. Read the checkpoint before resuming.
Send a file with `dot_bridge fleet send docs --message next.md`.
Fleet passes the contents on stdin. Use `dot_bridge fleet stop docs` for cleanup.

Fleet defaults to `xhigh`. Choose a supported effort. A follow-up inherits settings unless overridden.
Fleet inherits the profile sandbox. Use `--sandbox workspace-write` for working directory writes.

`--out` selects report paths. Check `dot_bridge replay status` before resending an uncertain submission.
If the CLI rejects the directory, try a trusted repository. Use `--skip-git-repo-check` only in trusted folders.

## Gateway clients and routing

For Claude Code on Dot credits, preview `dot_bridge claude --dry-run`. Start with `dot_bridge claude`.
For a manual SDK client, set ANTHROPIC_BASE_URL to the origin. Supply ANTHROPIC_API_KEY privately.

Messages accepts family aliases by default. Use `--claude-aliases recommended` on `serve` to select the preset for Messages, Responses and Chat Completions. Check `alias_patterns` in `/v1/models`.
Send `Idempotency-Key` from the first call. Without a retry identity, identical requests can run twice.

During a quiet continuation after a tool call, the gateway keeps the started turn attached.
Retry recovery can wait up to 45 seconds within the request deadline. For HTTP 409, check
`dot_bridge replay status` and the original result before retrying with the same identity.

Use POST /v1/messages with an offered model or explicit alias. Count with /v1/messages/count_tokens.

Upload a vision image at /v1/files. Pass its file_id to Responses input_image.
Request Chat references with x-dot-bridge-artifacts set to references. Delete files after use.

A direct room_attachments upload persists in the selected room. Verify the room and project.
Downloads may use signed oaiusercontent.com subdomains. Dot may change the image encoding.
One punctuation repair can cost a second room message. Only execute approved client tools.

For a managed gateway, get consent from distinct users of the same workspace to share conversation history.
Run `dot_bridge pool create team --members primary,secondary --same-workspace --share-history`.
When idle, run `dot_bridge gateway stop`, `dot_bridge gateway configure --dot-pool team` and `dot_bridge gateway start`.
Check `dot_bridge gateway status`. To disable pooling, repeat with `dot_bridge gateway configure --no-dot-pool`.

A move sends history to the other user's private thread. The gateway skips blocked members for portable work.
It keeps started turns on their owner.

For a standalone listener, use --dot-pool with explicit sharing consent in .dot_bridge/dot-pools.json.
Pin exact unbound principals. Check x-dot-bridge-profile-failover and Retry-After.
Keep the dot_bridge provider. Resend complete history only when requested for migration.

--hedge-first-output reserves a spare during degradation. A confirmed overload can cost a second attempt.
Check x-dot-bridge-hedged and analytics grouped by account, pool, surface or client.

Set --idle-refresh-days only on authorized homes. Use --no-idle-refresh to disable it.

The bridge renews a sign-in on the last day of its access token, beside the command that uses the profile.
To renew one profile earlier, run `dot_bridge renew-sign-in --profile demo`. Running work goes on.
It shows the end of the old access token and of the new one. After exit code 3, sign in again.

Use `dot_bridge doctor --wire-test --json` to test installed clients offline.
Run `dot_bridge serve --force-plane echo --port 0 --token-file FILE` with dedicated local credentials.
Expect route echo and billing none. Never register an executable fixture action.


### Gateway checks and streaming

Run `dot_bridge status` for provider and gateway details. Check quotas, MCP entries, Fleet and compute there.
Use `dot_bridge status --json` for scripts. Inspect partial or stale data before acting.
Use `dot_bridge status --live` to check the recorded loopback listener only. This check gives no remaining balance.

Check `dot_bridge quota --json` for `codex.window_5h` and `codex.window_week`.
Each window shows usage, reset time and whether it is full. Check `codex.limit_reached` for the plan.

`dot_bridge quota` and `dot_bridge doctor` show the number and last time of service policy refusals
in the past seven days from retained worker records.

Check `codex.workspace_credits` separately. An `out_of_workspace_credits` refusal applies to the workspace
and is shared by members even when a member window is below 100%. An unknown state gives no assurance of credit.

Usage, stats and analytics show this under `quota.workspace_credits` or `cached_quota.workspace_credits`
and show past rollout refusals separately. Codex credits require explicit opt-in with `--allow-codex-credits`.
Doctor and status can show cached values. Null ASB counters are distinct from zero usage.

In usage, stats and analytics, check `views.rollout_payers` for tokens by model provider and payer.
A matched ledger entry takes precedence. The model provider default for `dot_bridge` is an estimate
when billing evidence is absent.

Run `dot_bridge doctor --network` for fresh DNS, TCP and TLS timings.
Samples follow proxy settings. Authenticated proxies skip the credential-free sample.
Use `--address-family 4` or `--address-family 6` to compare families.
Live doctor treats sample failures as advisories.

Gateway status and /readyz report cached timings by family.
Sample failures never change readiness.

Use `--log-level debug` for RPC timings. With `trace`, each call also lists its HTTP `steps` with their times.
Warnings also reach stderr.
MCP and gateway diagnostics rotate under .dot_bridge/logs.
Doctor and status report MCP and gateway log paths.
Contract reports response-header wait as server_ms.
Use `dot_bridge contract --slow-limit 0` for functional checks alone.

A local snapshot gives partial results. It cannot confirm authenticated health or account capacity.
Cached Codex credit limit windows become stale after reset or one hour.
Check the version with `dot_bridge -V` or `dot_bridge --version`.

Preview uses local catalog inputs. Apply can fetch a newer gateway catalog. Catalog repairs count as changes.
Doctor explains the ASB client version fallback. A generic transport failure cannot establish a version refusal.

Fleet uses the profile sandbox by default. Use `--sandbox workspace-write` to allow edits.
The `--out` option selects report paths. Use `--skip-git-repo-check` only for a trusted directory.

### Dot worker refusals

Check `dot_bridge quota`, `dot_bridge doctor`, `dot_bridge gateway status` or `bridge_capabilities(refresh=true)`.
Inspect `quota.limits.worker` in the capability result. Check `first_hit_at`, `count`, `observed_at` and `age_s`.
Worker and room records are separate. Success clears the corresponding refusal.
Evidence expires after a day. `local_active_workers` counts local active forks.

The bridge checks the stream and `ListTurns` for structured `USAGE_LIMIT_EXCEEDED` errors.
Tool output alone cannot trigger a refusal. Without a wait, `dot_worker_limit` gives HTTP 400 before streaming.

Worker quota errors use `dot_worker_limit` across Responses, Chat and Messages. The message includes the service reset when known.
If the limit comes after the first words, the stream ends without a last event. Retry with full portable history. Another eligible pool member can continue when one is available. The access log names `dot_worker_limit`.

| Limit | Before the stream | In a stream |
|---|---|---|
| Dot worker | HTTP 400 `dot_worker_limit` | The error event has `dot_worker_limit`. |
| Dot room | HTTP 400 `dot_worker_limit` | The error event has `dot_worker_limit`. |
| Dot, daily | HTTP 429 `orbit_daily_limit` | Chat and Messages have the same code. Responses has `invalid_prompt` with the code in `reason`. |
| Codex credits | HTTP 429 `usage_limit_exceeded` | Chat and Messages have the same code. Responses has `invalid_prompt` with the code in `reason`. |

After a Codex refusal, the gateway reads the usage windows again. Check `full_windows`, `windows`, `reset_at` and
`retry_after` in the error. `service_code` keeps the code of the service, which can be `out_of_workspace_credits`
for a full window. If no window is full or readable, that code is the public code and the message says so.
For these two limits, HTTP 429 on Responses has the type `usage_limit_reached`, so Codex CLI stops and shows the text.
The daily notice has no reset time, and the message says so.
An unclassified refusal while a worker takes a tool result keeps HTTP 429 `usage_limit_exceeded`: the turn is still open,
and the same request can deliver the result again.

A reset clock of the present minute, or up to 5 minutes before it, means now. The bridge checks again after 45 seconds.

The gateway holds a streaming request while the limit lasts. Protocol events keep the client connected.
When a check is due, the gateway sends one small test turn for all waiting requests. This turn can spend Dot credits.
After the limit ends, the waiting requests continue in order, one per second.

A pool that should go on when its Dot credits are used up takes `--codex-fallback-model`. Everything else takes a credit
order: Codex first, another order for one model, a gateway without a pool, or a cap for one run. One gateway uses one of the two.

For worker requests, start with `dot_bridge serve --credits dot,codex --allow-codex-credits` and your usual authentication options.
Use `--credits-for MODEL=codex,dot` to reverse the order for one resolved model. Repeat for more models.
A single credit (`dot` or `codex`) pins a model. To name a different model on the second credit,
use `--credits-for MODEL=dot,codex:OTHERMODEL`. An unavailable target leaves the original credit selected.
Managed gateways use `gateway start --credit-order dot,codex --allow-codex-credits`.
An order containing `codex` requires fresh permission at startup. Pools also need open places from
`gateway share set --codex --max N`. Keep legacy `--codex-model` assignments separate from ordered routing.

The gateway tries eligible accounts on the first credit before the next credit. It can change after
a typed usage refusal before output when the client supplied the complete portable history.
Send the transcript with each turn. A previous response ID alone cannot move between accounts.
No message is paid by both kinds of credits. If its answer was lost, or its turn may have done anything, it stays with the
credits that took it, also after a restart and for other gateways of the profile. Send the same request again for the
original answer, or check what was done and send the task in other words. A message with a conversation ID keeps its
credits for seven days, another one for an hour and the time that a turn may take.

The gateway knows a repeat by its `Idempotency-Key`, its turn ID or a request ID of its own. Codex sends a turn ID. Without
one of them, two programs that send the same message at the same moment can start two turns, and both are paid. So can a
client that breaks off an answer and sends it again. The same words sent again directly after an answer can be refused
once. The next try works.
When both credits are limited, a streaming request can wait for either one. The next turn checks the preferred credit again.

Use `--codex-cap TOKENS` for a run. Completed turns report the tokens. Already admitted work can exceed the cap.
With `--codex-cap PERCENT%`, either the five-hour or weekly usage reading can close admission.
Missing measurements close capped admission. Check `credit_order` in `gateway status` and group usage with
`usage --by payer`. A switch writes a `credit_change` access event and a `gateway.credit_change` journal event.

Set `--limit-wait SECONDS` on `serve`, `gateway start` or `gateway configure --port PORT`. The default is 4500.
Send `X-Dot-Bridge-Limit-Wait: 0` for an immediate refusal on one request, or a number of seconds from 2 for a
shorter wait.
Zero gives the refusal at once.

A named reset after the end of the wait also gives the refusal at once.
Requests without streaming and forced requests do not wait. A started turn that runs its own tools does not wait.

After the wait, a Responses stream ends with `response.failed` and code `dot_worker_limit`.
Check `reset_at` for a service reset and `retry_after` for the next check.

Check `limit_wait` in `gateway status` for `waiting`, `since`, `next_try` and the `reasons` with their counts.

After all pooled accounts were unavailable, `last_placement` in `gateway status` names the conversation,
account and reason for its latest placement. Eligible accounts with measured room for the expected turn rank by
earliest window end, then lowest projected use. If no fit can be confirmed, accounts with uncertain room come
before accounts projected to run over budget. Within each group the lower projected use comes first.
The estimate uses local observations for the selected credits.

After a finished turn, a conversation placed this way can move when its owner is projected to run out
and the reduction in peak use exceeds the cost of replaying the full client history. A pending tool
call keeps its worker while its account can serve it. Missing usage evidence keeps the current owner.

For a standalone listener on loopback, check `limit_wait` in `/healthz`. The access log records the reason, and the
retry time when known, when the wait starts, when the reason changes and every ten minutes while it lasts.
The access log records `limit_wait_ms` for each request that waited. Each test turn has a `limit_test` event.

A pool that has started once also starts while a member is signed out, as long as another member can serve.
An open tool call of that member waits for its sign-in. An idle conversation with its full history can move.
After the sign-in the member serves again without a restart.
Check `signed_out_members` in `/healthz` on loopback for the member positions. `gateway status` shows the state `signed_out`.

Use `dot_bridge quota --all-profiles` for the worker state, reset or recheck, observed tokens and Codex windows.
The Dot worker estimate starts a 24-hour window at the first observed turn, including a successful probe.
Used tokens include cached input. The service names no size. The estimate takes the median of the windows that it served this
profile up to a retained refusal, or a 500 million token fallback. Real windows differ by about a fifth. The time at
which the window is full counts the measured use of the last hour as a whole hour, so it comes too late for work that
began a few minutes ago. If a window grows beyond the usual one, there is no such time. After a refusal
`limit_met` is true and the level is 100 %.

Missing turns and counters affect all estimates. Three operator observations support this rule.
Quota, the gateway log and `dot_bridge events` warn once at each estimated level of 80% and 95%.
On Responses streams, `response.in_progress` carries cumulative usage when the worker supplies a token sample.

A zone-less worker clock is read in UTC.
A zone-less room clock uses this PC time zone.
Check `reset_at`, `reset_source` and `reset_precision`.
A probe becomes eligible at that time or after one hour.
Eligible pool requests can move to another member.

Without a clock, the delay starts at 10 minutes.
A refusal after the due time doubles it. The longest delay is 60 minutes.
A refusal before the due time does not move that time.
Check `retry_after` and `probe_due`. Homes with the same account and user share one probe.

After one hour without fresh evidence, check for `probe_due`. Run `dot_bridge dot-worker probe` in that profile.
The worker probe records its status, error code and usage in the profile ledger. It can spend Dot credits. An unknown state means there is no current evidence.

If all known workspace members are refused, compare their next checks with the earliest recovery estimate.
Local checks do not guarantee recovery.
A pending probe has a separate ten-minute reservation.

To try once, set `force=true` on `worker_spawn` or `worker_send`.
For the gateway, send `x-dot-bridge-force: 1`.
For the CLI, add `--force` to `fleet run`, `fleet send`, `dot-worker probe`,
`doctor --live --probe-worker` or `mcp-probe --spawn`. Fleet applies it to the first request only.

A forced request can spend Dot credits. Replay keys still apply.
Check the original submission before retrying. Use a fresh key only for separate work.

### Fleet and room checks

Fleet defaults to xhigh effort. A send inherits settings unless you override them.
Check the selected account's model and effort before switching. Check replay status after an uncertain exit.

Room jobs remain discoverable until process exit or history pruning.
Only saved background subagents support restart recovery.

The bridge fills a thread page across up to eight requests. Follow `next_call` on a partial page.
Only supplied counts contribute to `hidden_count`. Treat message identifiers as opaque.
Explicit room errors keep their classification.

List configuration and catalog backups with `dot_bridge backups list`.
Preview removals with `dot_bridge backups prune --dry-run`. Apply with `dot_bridge backups prune`.
Rotation preserves the oldest verified copy and five newest copies.
This default applies to each configuration and catalog.

Use `--keep-backups 0` for unlimited retention on one invocation. The bridge checks `.dot_bridge/backup-index.json`.
Legacy, replaced, edited and linked copies remain unverified. Rotation skips these and Claude restore copies.

For older regular files run `dot_bridge backups prune --include-unindexed`. Review `would_remove` for each target.
Repeat with the displayed `--confirm CODE` to remove that list. A change to a candidate requires a new review.

Use `post-install --no-agents-md` or `setup-profile --no-agents-md` to remove the managed block and remember the choice.
Resolve conflicts separately if you edited the block. The skills remain installed.

After sign-in, `post-install` can offer a cloud update. The setup of an older release works without it.
Review custom changes manually.
For a guarded update use `dot_bridge configuration update --if-release REVISION`.
Use the `upgrade_revision` from `configuration verify --json`. Verify again if the configuration changes.

Check `dot_bridge gateway status`, `dot_bridge use status` or `dot_bridge doctor` before sending private requests.
Check the port in a foreign listener warning. Look for the process ID and executable.
A busy challenge alone cannot establish ownership. Managed HTTP calls verify the listener on the request connection.

Codex CLI can still send a prompt after its helper fails. Close the client first.
Choose a free port, for example `dot_bridge use dots --port 18427`.
Check the failed gateway condition before reopening the client.

Streaming waits up to eight seconds for confirmation before headers.
Set `--confirm-wait-seconds` on `serve`, `gateway start` or `gateway configure --port PORT` to change the wait.
Zero skips confirmation read-ahead. Admission and active hedge selection can still delay headers.
The gateway waits through admission to preserve typed failures and `Retry-After`.

Early failures can still return an HTTP error. After headers, inspect the stream for errors and late confirmation.

Check the access log for `confirmed_effort` and `effort_evidence`.
A recovered generic failure can retain `response.failed`. The gateway can stream buffered output.

New gateway conversations share the profile fork limit with MCP.
`x-dot-bridge-queue` and `x-dot-bridge-fork-queue-ms` report measured waits when headers go out.
Check `gateway status` for current fork waiters. The access log records `queue_position` at entry within the gateway.
When measured, `queue_ms` includes `admission_queue_ms` and `fork_queue_ms`.

Unknown model names use `model_digest`. Hash the UTF-8 label with SHA-256. Compare the first 16 hex digits.
To log a public diagnostic label literally, add `--log-model-name LABEL` to `serve` or `gateway configure`.
Repeat the flag for each exact public label. Keep private names out of the log.

Check `attempt_timings` for retries and hedges. Analytics and log review show stage percentiles.
`attach_ms` measures turn startup. `first_output_ms` measures from the start of each try.
For each try, check `acquire_ms`, `fork_ms` and `verify_ms` when present.

Acquisition includes fork queue time, the fork call and verification. Reused sessions can skip acquisition.
These intervals overlap. Missing timings remain unknown.

### Run a shared gateway

The manual has the steps: [Run a gateway](https://github.com/Azathothas/ToolKit/blob/main/scripts/dot_bridge/README.md#run-a-gateway).
It covers a first gateway, client tokens, limits and shared listeners.

- `dot_bridge gateway restart --graceful` loads new files without a pause.
- `dot_bridge gateway share set` caps a client or a member.
- `dot_bridge gateway share list` shows each cap.
- `dot_bridge gateway share remove` ends a cap.
- `dot_bridge gateway token` prints the bearer of a managed gateway. Keep it out of logs.

### Reading the usage report

Run `dot_bridge usage`, `dot_bridge analytics` or `dot_bridge stats` for the same overview.
Check the pool rows to separate Dot and Codex activity. Check worker refusals and reset evidence separately from costs.
Use `dot_bridge stats --table` or `dot_bridge analytics --table` for a plain table grouped by route by default.
Choose `--json` separately. For `stats` and `analytics`, JSON includes bridge telemetry and `ledger_totals`.

The headline shows API cost estimates, tokens, turns and sessions.
It includes active days, cache reads and success rate.
Model rows separate uncached input, cache reads, cache writes and output.

Input excludes measured cache reads and writes. Output includes reasoning. Cache rates use measured input.

API estimates use list prices. The route determines which credits paid for work. Unknown routes stay separate.
Usage reports label each home anonymously. The terminal also labels accounts and configured pools anonymously.

Pool details split by billing route. Partial reports name missing sources above the selected view.

A question mark marks a day without coverage. A plus after worker completions marks a lower bound.
Offline reports skip requested server checks and mark the result partial. Omit `--offline` to run them.

Use `dot_bridge usage --view activity` for the calendar, peak day, longest streak and hourly profile.

Run `dot_bridge usage --source bridge --view health` for errors, trends, throttling, hedging and slow models.
Health reads the ledger. Check `gateway-access.jsonl` or your access log for early refusals.
See [gateway checks](https://github.com/Azathothas/ToolKit/blob/main/scripts/dot_bridge/README.md#your-first-gateway) for log retention and interrupted streams.
Look for `503 upstream_unavailable` on retries. Those requests do not enter the turn count.

For both payers by member and model, run the first command. The next two select
12-hour Dot windows and 5-hour Codex credit windows separately.

```powershell
dot_bridge usage --all-profiles --by window --align quota --then-by payer --then-by model
dot_bridge usage --all-profiles --by window --window 12h --align quota --payer dot --then-by model
dot_bridge usage --all-profiles --by window --window 5h --align quota --payer codex --then-by model
```

Use `--by payer` for totals. The estimate uses the serving ledger route first.
Ambiguous billing stays unknown. Unmatched `dot_bridge` rollouts default to Dot credits and `openai` rollouts to
Codex credits. Rollouts with a custom or missing provider have an unknown payer.

Direct Claude transcripts count
as Claude. The `--by pool` report still flags unmatched gateway traffic. Use `--source all` to include Claude.

Quota grouping separates serving profiles and payers. The Codex credit report uses the five-hour
WHAM reset (cached offline). Dot uses the midpoint between a worker refusal
and the first observed recovery. The 12-hour span is a reporting choice.

Both grids project one anchor across history. A fixed fallback ends at
`--until` or now. Omit `--align quota` for fixed windows of any duration.
Try `--window 24h --then-by account --then-by model` with `--by window`.

Window reports count events from the start up to the exclusive end, show
occupied intervals in UTC and local time, and clip counts to the selected
range. Relative starts count back from the report end. Add `--json` for
exact counts and alignment. Calls marked `~` use requests where model calls
were unrecorded.

Used alone, `--by account` combines usage with the same recorded identity
across profile homes and keeps unattributed usage under unknown. For profile estimates,
use `--by profile --then-by payer`. With multiple grouping levels, labels distinguish
profile homes and separate recorded identities within each one. Member totals use the
serving profile home when a ledger matches.

Choose a grouping instead with `dot_bridge usage --by effort` or `dot_bridge usage --by status`.
Use either `--by` or `--view`. The default window spans 30 days. Monthly groups default to all time.
An `--until` date includes that local day. Hour rows include the date.

Activity groups dates by local hour. The calendar shows recent weeks.
Events count selected exchanges and transcript requests. The longest streak counts consecutive active dates.
Ties favor the earliest date or hour.

Turns include selected ledger outcomes. Codex turns need recorded boundaries.
Average tokens per turn uses turns with measured counters. Fail/known shows failures and the known outcome count.
Rates use known terminal outcomes. They exclude caller input errors.

Health groups limits, refused input, upstream faults and cancellations. Throttled counts explicit flags.
The chart groups tokens by credit pool over 14 local days.
Failures include failed, timeout and error outcomes. Health shares use selected errors.

Each error trend scales to its own 14-day peak. Probes stay separate.
Losing branches contribute only tokens and cost. Overview and detail shares use known tokens.
First-output percentiles use nearest ranks for measured winners. Zero milliseconds counts.

The bridge reads ledger segments for the requested window. Check coverage before comparing totals.
The report labels inferred matches between gateway records and Codex sessions. Ambiguous pairs stay separate.

Add `--notes` for data limits, conflicts and pricing gaps. A plus sign marks an incomplete total.
A question mark means unknown. A tilde marks estimated tokens or clipped labels. `Unpriced` means no price.

The overview keeps compact quota details when available. Use `--offline` to skip online lookups.
Wider terminals show more columns. Capable terminals use blocks. Pipes use ASCII across 100 columns.
Set `NO_COLOR` or pass `--no-color` to disable color.

For scripts, add `--json`. Schema v1 retains metered rows. Check `status` for incomplete coverage.
Use `views` for the summary, models, pools, details, activity, health and notes.
Read `views.details` for groups without token measurements. Fractions range from zero to one.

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

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `NAME` | `required` | `name` |
| `--force` | `optional` | `Try the first request even though the bridge has recorded a Dot worker limit for this member.` |
| `--brief FILE` | `required` | `UTF-8 instructions.` |
| `--account ACCOUNT` | `optional` | `Profile whose profile gateway the fleet session uses: a cg_profile name or an absolute profile home. Keep it for the life of the fleet session.` |
| `--effort EFFORT` | `optional, default xhigh` | `Reasoning effort, if the model offers it.` |
| `--model MODEL` | `optional, default gpt-6.2-astra` | `Select the worker model.` |
| `--out OUT` | `optional` | `Checkpoint and report directory. Defaults to the working directory.` |
| `--skip-git-repo-check` | `optional` | `Explicitly allow a non-repository working directory.` |
| `--sandbox {read-only,workspace-write}` | `optional` | `Override the profile sandbox for the working directory. --out only selects report paths.` |
| `--idle-seconds N` | `optional, default 900` | `Maximum time without a JSON event.` |
| `--command-seconds N` | `optional, default 1800` | `Maximum time per command.` |
| `--retries N` | `optional, default 3` | `Automatic resumes per submission (0 to 10).` |

### fleet send

`Resume a session with a new message. A stalled attempt stops first.`

```sh
dot_bridge fleet send docs --message next.md
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `NAME` | `required` | `name` |
| `--force` | `optional` | `Try the first request even though the bridge has recorded a Dot worker limit for this member.` |
| `--message FILE` | `required` | `UTF-8 instructions.` |
| `--account ACCOUNT` | `optional` | `Profile whose profile gateway the fleet session uses: a cg_profile name or an absolute profile home. Keep it for the life of the fleet session.` |
| `--effort EFFORT` | `optional, inherits saved value` | `Reasoning effort, if the model offers it.` |
| `--model MODEL` | `optional, inherits saved value` | `Select the worker model.` |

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

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `[NAME ...]` | `optional` | `names` |
| `--once` | `optional` | `Show a snapshot and exit.` |

### fleet stop

`Stop the session and all child processes.`

```sh
dot_bridge fleet stop docs
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `NAME` | `required` | `name` |

### machine

`Register Linux machines on which workers run natively.`

```sh
dot_bridge machine list
```

### machine add

`Register a Linux machine for worker_spawn environment=machine.`

```sh
dot_bridge machine add HOST --install-client
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `NAME` | `required` | `Name for worker_spawn. Also the SSH host unless --host names one.` |
| `--host HOST` | `optional` | `SSH host alias or [user@]hostname.` |
| `--ssh-config FILE` | `optional` | `OpenSSH config file that defines the host.` |
| `--ssh-program PROGRAM` | `optional` | `OpenSSH-compatible executable that knows this host.` |
| `--install-client` | `optional` | `Install the pinned client and companion, then check readiness.` |
| `--lease LEASE` | `optional` | `Use a compute lease of this profile, by handle or guest name.` |
| `--dir FOLDER` | `optional` | `Folder on the machine for worker files. Must survive a restart.` |
| `--client PROGRAM` | `optional` | `Coding client on the machine, if it is not in PATH.` |

### machine list

`Show machines, tunnels and running workers. Contacts no machine.`

```sh
dot_bridge machine list --json
```

### machine check

`Say what is missing on a machine and what to do.`

```sh
dot_bridge machine check build1
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `NAME` | `required` | `name` |
| `--install-client` | `optional` | `Install client 0.177.4 from its official release into the machine's worker folder, checked by digest.` |

The bridge asks the gateway for `GET /v1/codex/models`. The machine can answer while the gateway has no model list. If that lasts 8 seconds, run `dot_bridge doctor --network`. On `gateway_busy`, check `dot_bridge gateway status`. A pool home can lack a sign-in and a listener. Then repeat the original `dot_bridge serve` command.

### machine run

`Start a detached worker with a prompt file.`

```sh
dot_bridge machine run HOST NAME prompt.md
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `[MACHINE]` | `optional` | `name` |
| `WORKER` | `required` | `worker` |
| `PROMPT_FILE` | `required` | `prompt file` |
| `--workdir, --dir WORKDIR` | `optional` | `Working directory on the machine.` |
| `--model MODEL` | `optional` | `model` |
| `--effort EFFORT` | `optional` | `effort` |
| `--lead` | `optional` | `Let this worker start and follow workers on the other machines of its group (compute group). Its order gets the commands and the advice to wait in a loop.` |
| `--light` | `optional` | `It only reads, writes text or makes small edits. Without MACHINE, a machine gets one heavy worker or three light ones for each 4 processors before another one is full.` |

Use up to 64 ASCII characters for a machine name. The same holds for a worker name. Start with a letter or digit. Later characters may also include periods, underscores and hyphens.

Save a nonempty UTF-8 prompt file on this computer. Use an absolute remote path or a path starting with `~/` for `--dir`. Omit `--model` to use the selected worker model. Omit `--effort` to use the configured worker effort.

### machine status

`List workers on a registered machine.`

```sh
dot_bridge machine status HOST
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `[MACHINE]` | `optional` | `name` |

### machine answer

`Read the latest turn of a worker. Exit code 0: it finished well. 1: it ended badly, and the state says how (failed, stopped, limit, lost). 75: no end yet. With --json the field verdict says finished, ended_badly or no_end_yet. Exit code 1 without a verdict: the command itself failed.`

```sh
dot_bridge machine answer HOST NAME
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `MACHINE` | `required` | `name` |
| `WORKER` | `required` | `worker` |

### machine send

`Continue a worker with another prompt file.`

```sh
dot_bridge machine send HOST NAME next.md
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `MACHINE` | `required` | `name` |
| `WORKER` | `required` | `worker` |
| `PROMPT_FILE` | `required` | `prompt file` |
| `--handover` | `optional` | `Start a new worker in the same folder instead, with this order, the way to the old answer and the git state. It costs less when the table shows LONG. The old worker must have ended, and it stays.` |

### machine kill

`Stop a worker's current work and keep its conversation.`

```sh
dot_bridge machine kill HOST NAME
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `MACHINE` | `required` | `name` |
| `WORKER` | `required` | `worker` |

### machine wait

`Return when any selected worker or job ends. Exit code 0: it finished well. 1: it ended badly, and the state says how (failed, stopped, limit, lost). 75: no end yet. With --json the field verdict says finished, ended_badly or no_end_yet. Exit code 1 without a verdict: the command itself failed.`

```sh
dot_bridge machine wait worker/HOST/NAME job/LEASE/JOB --timeout 30m
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `[KIND/MACHINE/NAME ...]` | `optional` | `Work shown by machine status. Without it: any worker, also one that a lead started. Each end is told once.` |
| `--timeout DURATION` | `optional` | `Maximum wait, for example 30m. Without it the wait ends after 24 hours with exit code 75.` |

### machine remove

`Revoke the machine's token and forget it. Files stay.`

```sh
dot_bridge machine remove build1
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `NAME` | `required` | `name` |
| `--force` | `optional` | `Remove it even while workers run there.` |

### version

`Print dot_bridge version. The aliases are --version and -V.`

```sh
dot_bridge version
```

### status

`Summarize local configuration, cached quota and activity without changing state.`

```sh
dot_bridge status --json
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--live` | `optional` | `Check the recorded local gateway port.` |

Status reads local records. It labels stale quota and incomplete results. Use --live to check the local listener. Run dot_bridge gateway status to verify gateway health.

### backups

`Manage this home's config and catalog backups.`

```sh
dot_bridge backups list
```

Rotation protects the oldest and newest verified copies of each file. Rotation skips unverified copies. Review legacy files with `backups prune --include-unindexed`.

### backups list

`List backup names and rotation candidates.`

```sh
dot_bridge backups list
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--keep-backups N` | `optional, default 5` | `Keep the oldest and N newest verified backups per target. Zero keeps all.` |

### backups prune

`Remove only verified older backups.`

```sh
dot_bridge backups prune --dry-run
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--include-unindexed` | `optional` | `Review legacy backups too. Confirm the listed removals separately.` |
| `--confirm CONFIRM` | `optional` | `Confirmation code from the reviewed backup list.` |
| `--dry-run` | `optional` | `Preview removals without changing files.` |
| `--keep-backups N` | `optional, default 5` | `Keep the oldest and N newest verified backups per target. Zero keeps all.` |

### recovery

`Inspect local blockers and recheck one generation.`

```sh
dot_bridge recovery status
```

### recovery status

`Show local recovery evidence without changing it.`

```sh
dot_bridge recovery status --json
```

### recovery clear

`Review a recorded Codex refusal before clearing it.`

```sh
dot_bridge recovery clear REF
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `REF` | `required` | `Codex limit reference from recovery status.` |
| `--apply` | `optional` | `Remove this refusal if it has not changed.` |

### recovery reconcile

`Recheck one blocker and preserve uncertain work.`

```sh
dot_bridge recovery reconcile REF
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `REF` | `required` | `Generation reference from recovery status.` |

### replay

`Check pending submissions and request recovery.`

```sh
dot_bridge replay status
```

Retry a broken stream with its original key and profile. Use `dot_bridge replay status` to inspect pending work. Wait `reconcile_after` seconds before retrying. Run `dot_bridge replay resolve REF` to recover admitted work or lost tool replies. Only use `--confirm-not-admitted` when the service proves the request never started.

Outside worker environments, the gateway tries to stop unread turns after five minutes or when a new message arrives. The timer survives restarts. Retry to recover completed answers. After HTTP 410 `reader_timeout`, send a new message.

If the gateway crashes, recovery checks the original worker before resubmission. Running environment turns retain their receipts beyond the usual 24 hours. An hour of silence does not prove completion. Inspect the warning and preview interruption with `dot_bridge replay stop REF`. Repeat that command with `--yes` to confirm.

### replay status

`List pending submissions and remote evidence.`

```sh
dot_bridge replay status --json
```

### replay resolve

`Request recovery or clear a verified refusal.`

```sh
dot_bridge replay resolve REF
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `REF` | `required` | `Redacted reference from dot_bridge replay status.` |
| `--confirm-not-admitted` | `optional` | `Require verified non-admission. This flag cannot override uncertain evidence.` |

### replay stop

`Check which environment turn would stop before confirming.`

```sh
dot_bridge replay stop REF
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `REF` | `required` | `Reference from the warning or replay status.` |
| `--yes` | `optional` | `Ask the service to stop this turn.` |

### renew-sign-in

`Renew this profile's sign-in now, while its access token still works.`

```sh
dot_bridge renew-sign-in --profile demo
```

### events

`Read changes already recorded by this profile.`

```sh
dot_bridge events --all-profiles --follow
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--all-profiles` | `optional` | `Include every discovered profile.` |
| `--since CURSOR\|DURATION` | `optional` | `Resume after a cursor or look back, e.g. 30m.` |
| `--follow` | `optional` | `Wait for new changes until interrupted.` |
| `--until KIND[=SUBJECT]` | `optional` | `Follow through the first matching change.` |

For `--since`, use a cursor from the same profiles. It can also be one to ten digits with `s`, `m`, `h` or `d`. The requested period can begin before the retained history. The command can still succeed then. After rotation it reports the oldest retained event on standard error. Without `--since`, both `--follow` and `--until` start with new events.

### profiles

`List discovered cg_profile entries.`

```sh
dot_bridge profiles
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--show-ids` | `optional` | `Print e-mail addresses in full.` |

### watch-codex

`Follow codex exec --json files.`

```sh
dot_bridge watch-codex events.jsonl --once
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `FILE ...` | `required` | `log file` |
| `--once` | `optional` | `Read existing events and exit.` |

### logs

`Summarize gateway, ChatGPT Desktop and Codex CLI logs.`

```sh
dot_bridge logs review
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `{review}` | `required` | `action` |
| `--since SINCE` | `optional` | `Window start, e.g. 30m, 24h, 7d or ISO-8601 UTC.` |

### dot

`Read and act on this profile's Dots: messages, threads, computers, automations and runtime.`

```sh
dot_bridge dot --help
```

### dot list

`List the Dots of the member this profile is signed in as.`

```sh
dot_bridge dot list
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--refresh` | `optional` | `Bypass TTL cache.` |

### dot send

`Send a message to a Dot room.`

```sh
dot_bridge dot send hello
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `TEXT` | `required` | `Message text to send.` |
| `--dot DOT` | `optional` | `Dot display name or id.` |
| `--reply-to REPLY_TO` | `optional` | `Message id to reply to.` |
| `--idempotency-token IDEMPOTENCY_TOKEN` | `optional` | `Caller-supplied idempotency token.` |

### dot read

`Read messages from a Dot room.`

```sh
dot_bridge dot read
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--dot DOT` | `optional` | `Dot display name or id.` |
| `--limit N` | `optional, default 20` | `limit` |
| `--after AFTER` | `optional` | `Return messages newer than this message id.` |
| `--before BEFORE` | `optional` | `Return messages older than this message id.` |
| `--around AROUND` | `optional` | `Return messages around this message id.` |
| `--reply-root REPLY_ROOT` | `optional` | `Filter by reply_root_message_id.` |
| `--wait N` | `optional, default 0.0` | `Wait up to N seconds for a Dot reply.` |

### dot react

`Add or remove a reaction on a message.`

```sh
dot_bridge dot react MSG_ID thumbs_up
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `MESSAGE_ID` | `required` | `message id` |
| `REACTION` | `required` | `reaction` |
| `--dot DOT` | `optional` | `dot` |
| `--remove` | `optional` | `remove` |

### dot mark-read

`Mark a Dot room read.`

```sh
dot_bridge dot mark-read
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--dot DOT` | `optional` | `dot` |
| `--last-read-at LAST_READ_AT` | `optional` | `Time in UTC up to which it is read, like 2030-12-31T18:00:00Z (default: now).` |

### dot upload

`Upload a file to a Dot room.`

```sh
dot_bridge dot upload input.txt
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `PATH` | `required` | `path` |
| `--dot DOT` | `optional` | `dot` |

### dot download

`Download a file from a Dot room.`

```sh
dot_bridge dot download FILE_ID report.txt
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `FILE_ID` | `required` | `file id` |
| `DEST` | `required` | `dest` |
| `--dot DOT` | `optional` | `dot` |

### dot elicitation

`Inspect or respond to a message elicitation.`

```sh
dot_bridge dot elicitation MSG_ID
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `MESSAGE_ID` | `required` | `message id` |
| `--dot DOT` | `optional` | `dot` |
| `--respond-json RESPOND_JSON` | `optional` | `JSON object payload to submit as elicitation response.` |

### dot threads

`List a Dot's threads, or start a new thread owned by the Dot.`

```sh
dot_bridge dot threads
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--dot DOT` | `optional` | `dot` |
| `--thread-id THREAD_ID` | `optional` | `Reverse-lookup Dot by thread id.` |
| `--root-only` | `optional` | `Show the one root thread of the Dot and not the list.` |
| `--start` | `optional` | `start` |
| `--limit N` | `optional, default 100` | `limit` |

### dot computers

`List or act on a Dot's computers: linked PCs, the Dot cloud computer and Local Work hosts.`

```sh
dot_bridge dot computers
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--dot DOT` | `optional` | `dot` |
| `--include-cloud` | `optional` | `Also list computers in the cloud, not only linked ones.` |
| `--action {connect,connect-and-replace,disconnect}` | `optional` | `Attach the computer of --environment-id, attach it in place of the attached ones, or detach it.` |
| `--environment-id ENVIRONMENT_ID` | `optional` | `environment id` |

### dot cloud-computer

`Show, wake or recreate the Dot cloud computer.`

```sh
dot_bridge dot cloud-computer
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--dot DOT` | `optional` | `dot` |
| `[{status,wake,recreate}]` | `optional, default status` | `action` |

### dot runtime

`Pause or resume a Dot runtime.`

```sh
dot_bridge dot runtime pause
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `{pause,resume}` | `required` | `action` |
| `--dot DOT` | `optional` | `dot` |

### dot automations

`List or act on Dot automations.`

```sh
dot_bridge dot automations
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--dot DOT` | `optional` | `dot` |
| `--action {set_status,remove}` | `optional` | `Change the status of one automation, or delete it. --payload-json names the automation.` |
| `--payload-json PAYLOAD_JSON` | `optional` | `payload json` |

### dot activity

`List Dot activity topics or items.`

```sh
dot_bridge dot activity
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--dot DOT` | `optional` | `dot` |
| `--topic-id TOPIC_ID` | `optional` | `List the items of this topic. Without it the command lists the topics with their ids.` |

### dot plugins

`List installed plugins visible to this profile's sign-in.`

```sh
dot_bridge dot plugins
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--dot DOT` | `optional` | `Validate this Dot before listing account plugins. The list covers every Dot.` |

### dot watch

`Watch real-time Dot WebSocket events.`

```sh
dot_bridge dot watch
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--dot DOT` | `optional` | `dot` |
| `--route-to-thread ROUTE_TO_THREAD` | `optional` | `Deliver Dot replies into a local Codex thread id.` |
| `--timeout N` | `optional` | `Stop watching after N seconds.` |
| `--heartbeat N` | `optional, default 30.0` | `Seconds without an event after which one line says that the watch lives (default: 30, 0: never).` |
| `--max-events N` | `optional` | `max events` |

### local-work

`Serve Local Work from this Linux computer for a Dot, without a desktop app.`

```sh
dot_bridge local-work --help
```

Headless Local Work requires explicit opt-in. On the host, run `codex login` with the same ChatGPT user and workspace. Keep the same profile and Dot throughout. Run `dot_bridge local-work status` before registration. Check for `sandbox=ready`.

Registration, serving and attachment require a working Linux sandbox. Install Bubblewrap (`bwrap`) and enable user namespaces. The bridge refuses to register, serve or attach on Windows.

Run `dot_bridge local-work register` once. Run `dot_bridge local-work serve` from a dedicated folder without secrets. The sandbox shares host networking. It mounts this folder read-only at `/work`. With `--allow-unsandboxed`, commands run with your full host permissions for this session. The sandbox check still applies.

In another terminal, run `dot_bridge local-work attach` when status shows `connected=true`. The desktop stays attached unless you pass `--replace`. Run `dot_bridge local-work status` again. Check `registered`, `connected` and `attached`. Wait for `usable=true` before sending work.

Run `dot_bridge local-work detach` to disconnect this computer. Stopping the service also tries to detach it. Only the ChatGPT UI can delete a registration.

### local-work register

`Register this host or update its name.`

```sh
dot_bridge local-work register --display-name build-host
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--display-name DISPLAY_NAME` | `optional` | `Computer name in ChatGPT. Defaults to the host name.` |

### local-work serve

`Run in the foreground. By default, the executor shares the current directory read-only at /work.`

```sh
dot_bridge local-work serve
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--dot DOT` | `optional` | `Dot name. Defaults to the primary Dot.` |
| `--allow-unsandboxed` | `optional` | `Allow commands with your full host permissions for this run. The sandbox check still applies.` |

### local-work attach

`Add this computer beside the desktop.`

```sh
dot_bridge local-work attach
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--dot DOT` | `optional` | `Dot name. Defaults to the primary Dot.` |
| `--replace` | `optional` | `Replace existing attachments on this Dot.` |

### local-work detach

`Disconnect this computer only.`

```sh
dot_bridge local-work detach
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--dot DOT` | `optional` | `Dot name. Defaults to the primary Dot.` |

### local-work status

`Check registration, connection, attachment, usability and sandbox.`

```sh
dot_bridge local-work status
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--dot DOT` | `optional` | `Dot name. Defaults to the primary Dot.` |

### usage

`Review token usage, API costs, activity and failures.`

```sh
dot_bridge usage
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--managed` | `optional` | `Show locally recorded standalone managed lease time by UTC day. Filter with --since and --until.` |
| `--by {model,day,hour,month,session,effort,status,source,route,payer,window,profile,account,pool,surface,client}` | `at most one in group 1` | `Show a detailed table grouped by this key.` |
| `--view {overview,activity,health}` | `at most one in group 1` | `Select a report (default: overview).` |
| `--then-by {window,payer,model,profile,account}` | `optional, repeatable` | `Add a grouping level to one of these keys (repeatable).` |
| `--window WINDOW` | `optional` | `Fixed window length, e.g. 5h, 12h (default), 24h or 30m.` |
| `--align {fixed,quota}` | `optional` | `End at --until or now, or align each member's report to Codex credit resets and Dot worker recoveries.` |
| `--payer {dot,codex,claude}` | `optional` | `Filter by estimated payer.` |
| `--notes` | `optional` | `Expand data notes, ledger limits and quota details.` |
| `--since SINCE` | `optional` | `Window start: 24h, 7d, 30m, 2026-12-01 (local day) or ISO-8601.` |
| `--until UNTIL` | `optional` | `Window end (exclusive; a date includes that whole local day).` |
| `--source {codex,bridge,claude,all}` | `optional` | `Sources (default: codex rollouts + bridge ledger).` |
| `--include-claude` | `optional` | `Also read Claude Code transcripts.` |
| `--wire {messages}` | `optional` | `Filter bridge usage by wire. Session grouping uses Claude transcripts.` |
| `--claude-dir CLAUDE_DIR` | `optional, repeatable` | `Claude config or projects dir (repeatable; default: auto-discover).` |
| `--all-profiles` | `optional` | `Combine discovered profiles and show member totals.` |
| `--offline` | `optional` | `No network: no quota panel, no pricing refresh.` |
| `--refresh-pricing` | `optional` | `Re-fetch the LiteLLM price list now.` |
| `--server` | `optional` | `Show the /wham daily per-model usage breakdown.` |
| `--raw` | `optional` | `Print the redacted /wham/usage JSON.` |
| `--no-color` | `optional` | `Disable ANSI colour.` |
| `--limit N` | `optional, default 25` | `Rows shown for --by session.` |
| `--history` | `optional` | `Attach redacted /wham/usage/plan_limit_history.` |
| `--breakdown` | `optional` | `Attach redacted daily workspace token breakdown.` |
| `--credits` | `optional` | `Attach redacted /wham/rate-limit-reset-credits.` |

### analytics

`Review usage and bridge telemetry.`

```sh
dot_bridge analytics
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--by {model,day,hour,month,session,effort,status,source,route,payer,window,profile,account,pool,surface,client}` | `at most one in group 1` | `Show a detailed table grouped by this key.` |
| `--view {overview,activity,health}` | `at most one in group 1` | `Select a report (default: overview).` |
| `--then-by {window,payer,model,profile,account}` | `optional, repeatable` | `Add a grouping level to one of these keys (repeatable).` |
| `--window WINDOW` | `optional` | `Fixed window length, e.g. 5h, 12h (default), 24h or 30m.` |
| `--align {fixed,quota}` | `optional` | `End at --until or now, or align each member's report to Codex credit resets and Dot worker recoveries.` |
| `--payer {dot,codex,claude}` | `optional` | `Filter by estimated payer.` |
| `--notes` | `optional` | `Expand data notes, ledger limits and quota details.` |
| `--since SINCE` | `optional` | `Window start: 24h, 7d, 30m, 2026-12-01 (local day) or ISO-8601.` |
| `--until UNTIL` | `optional` | `Window end (exclusive; a date includes that whole local day).` |
| `--source {codex,bridge,claude,all}` | `optional` | `Sources (default: codex rollouts + bridge ledger).` |
| `--include-claude` | `optional` | `Also read Claude Code transcripts.` |
| `--wire {messages}` | `optional` | `Filter bridge usage by wire. Session grouping uses Claude transcripts.` |
| `--claude-dir CLAUDE_DIR` | `optional, repeatable` | `Claude config or projects dir (repeatable; default: auto-discover).` |
| `--all-profiles` | `optional` | `Combine discovered profiles and show member totals.` |
| `--offline` | `optional` | `No network: no quota panel, no pricing refresh.` |
| `--refresh-pricing` | `optional` | `Re-fetch the LiteLLM price list now.` |
| `--server` | `optional` | `Show the /wham daily per-model usage breakdown.` |
| `--raw` | `optional` | `Print the redacted /wham/usage JSON.` |
| `--no-color` | `optional` | `Disable ANSI colour.` |
| `--limit N` | `optional, default 25` | `Rows shown for --by session.` |
| `--history` | `optional` | `Attach redacted /wham/usage/plan_limit_history.` |
| `--breakdown` | `optional` | `Attach redacted daily workspace token breakdown.` |
| `--credits` | `optional` | `Attach redacted /wham/rate-limit-reset-credits.` |
| `--project PROJECT` | `optional` | `Filter telemetry to one project_id.` |
| `--client {codex,claude,dot_bridge,unknown}` | `optional` | `Filter by advisory client family.` |
| `--surface SURFACE` | `optional` | `Filter by ledger surface, such as responses, messages, mcp or cli.` |
| `--group-by {model,project,profile,plane,effort,day,host,account,pool,surface,client}` | `optional` | `Group by one of the listed keys. Member and profile pool groups both use digests.` |
| `--table` | `optional` | `Print the plain usage table (by route by default).` |

### stats

`Review usage and bridge telemetry.`

```sh
dot_bridge stats
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--by {model,day,hour,month,session,effort,status,source,route,payer,window,profile,account,pool,surface,client}` | `at most one in group 1` | `Show a detailed table grouped by this key.` |
| `--view {overview,activity,health}` | `at most one in group 1` | `Select a report (default: overview).` |
| `--then-by {window,payer,model,profile,account}` | `optional, repeatable` | `Add a grouping level to one of these keys (repeatable).` |
| `--window WINDOW` | `optional` | `Fixed window length, e.g. 5h, 12h (default), 24h or 30m.` |
| `--align {fixed,quota}` | `optional` | `End at --until or now, or align each member's report to Codex credit resets and Dot worker recoveries.` |
| `--payer {dot,codex,claude}` | `optional` | `Filter by estimated payer.` |
| `--notes` | `optional` | `Expand data notes, ledger limits and quota details.` |
| `--since SINCE` | `optional` | `Window start: 24h, 7d, 30m, 2026-12-01 (local day) or ISO-8601.` |
| `--until UNTIL` | `optional` | `Window end (exclusive; a date includes that whole local day).` |
| `--source {codex,bridge,claude,all}` | `optional` | `Sources (default: codex rollouts + bridge ledger).` |
| `--include-claude` | `optional` | `Also read Claude Code transcripts.` |
| `--wire {messages}` | `optional` | `Filter bridge usage by wire. Session grouping uses Claude transcripts.` |
| `--claude-dir CLAUDE_DIR` | `optional, repeatable` | `Claude config or projects dir (repeatable; default: auto-discover).` |
| `--all-profiles` | `optional` | `Combine discovered profiles and show member totals.` |
| `--offline` | `optional` | `No network: no quota panel, no pricing refresh.` |
| `--refresh-pricing` | `optional` | `Re-fetch the LiteLLM price list now.` |
| `--server` | `optional` | `Show the /wham daily per-model usage breakdown.` |
| `--raw` | `optional` | `Print the redacted /wham/usage JSON.` |
| `--no-color` | `optional` | `Disable ANSI colour.` |
| `--limit N` | `optional, default 25` | `Rows shown for --by session.` |
| `--history` | `optional` | `Attach redacted /wham/usage/plan_limit_history.` |
| `--breakdown` | `optional` | `Attach redacted daily workspace token breakdown.` |
| `--credits` | `optional` | `Attach redacted /wham/rate-limit-reset-credits.` |
| `--project PROJECT` | `optional` | `Filter telemetry to one project_id.` |
| `--client {codex,claude,dot_bridge,unknown}` | `optional` | `Filter by advisory client family.` |
| `--surface SURFACE` | `optional` | `Filter by ledger surface, such as responses, messages, mcp or cli.` |
| `--group-by {model,project,profile,plane,effort,day,host,account,pool,surface,client}` | `optional` | `Group by one of the listed keys. Member and profile pool groups both use digests.` |
| `--table` | `optional` | `Print the plain usage table (by route by default).` |

### models

`List the models advertised in the ASB API and model catalog, their context windows and Messages family aliases.`

```sh
dot_bridge models --workers
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--workers` | `optional` | `Compare catalog limits, worker policy, account observations and pre-job costs.` |
| `--include-hidden` | `optional` | `Include hidden models from /wham/models.` |

Use `--workers` to compare completed turns recorded in the profile ledger. Rows group token ranges and counts by route and environment. Dot debit requires a per-turn billing observation. USD estimates use separate fields.

### models defaults

`Show, set or reset this profile's Codex client model and effort.`

```sh
dot_bridge models defaults --model gpt-6.2-sol --effort low --dry-run
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--model MODEL` | `optional` | `Profile model slug.` |
| `--effort EFFORT` | `optional` | `Profile reasoning effort.` |
| `--reset [{model,effort,both}]` | `optional` | `Remove one override or both (default).` |
| `--dry-run` | `optional` | `Show the proposed defaults.` |

Run `dot_bridge models defaults` to show Codex client overrides. Model changes require a catalog match. Inspect the account observation and its age before saving.

A profile can need a login. Then run the printed sign-in line. On Windows it works in PowerShell, cmd and Git Bash.

Set either field with `--model` or `--effort`. Use `--reset model`, `--reset effort`, or `--reset` for both. Preview changes with `--dry-run`.

Fleet sets its own model and effort at spawn. Sends inherit that selection. MCP uses the worker default and server effort override. Check `bridge_capabilities` for the current selection. The gateway uses request settings and its configured defaults.

### quota

`Show reported Codex credit windows from backend-api usage, ASB or response headers, and locally observed Dot worker and room signals for this profile. Member or workspace scope is not measured.`

```sh
dot_bridge quota --all-profiles
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--all-profiles` | `optional` | `Show Dot usage estimates and Codex windows for every discovered profile.` |
| `--history` | `optional` | `Include plan limit history.` |
| `--breakdown` | `optional` | `Include daily token breakdown.` |
| `--flags` | `optional` | `Include non-PII account plan flags.` |

Use `dot_bridge quota --all-profiles` for measured tokens, estimated Dot usage and account windows. A worker refusal before streaming returns HTTP 400 with `dot_worker_limit`. A daily refusal returns HTTP 429 with `orbit_daily_limit`.

After a credit refusal, check `full_windows` and `reset_at` in the error. Use `retry_after` for the next check. An unreadable window has no verified reset.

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

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `PROJECT_ID` | `required` | `Project identifier (1-64 chars matching [A-Za-z0-9._-]).` |
| `PROMPT` | `required` | `Prompt text for this project turn.` |
| `--plane {room,subagent}` | `optional, default room` | `room: the Dot room, Dot credits (default). subagent: Codex credits, needs --allow-codex-credits.` |
| `--dot DOT` | `optional` | `Dot display name or id (when plane=room or fallback-plane=room).` |
| `--model MODEL` | `optional` | `Override model slug.` |
| `--effort EFFORT` | `optional` | `Reasoning effort, if the model offers it: low, medium, high, xhigh, max, ultra, persistent. Bridge limit: the bridge refuses ultra and persistent for Dot workers. Room turns carry no effort.` |
| `--service-tier SERVICE_TIER` | `optional` | `Optional service tier (e.g. fast).` |
| `--context-window CONTEXT_WINDOW` | `optional` | `Context window in tokens, or 'default'. Bridge limit: 32000 through the largest catalog or configured maximum (872000 if neither is set), subject to the selected model's limit. Room turns validate this value but omit it from the request.` |
| `--fallback-plane {none,room}` | `optional, default none` | `fallback plane` |
| `--ephemeral` | `optional` | `Do not persist a remote thread.` |
| `--timeout N` | `optional, default 240.0` | `timeout` |
| `--sandbox-mode SANDBOX_MODE` | `optional, default SANDBOX_MODE_READ_ONLY` | `sandbox mode` |
| `--approval-policy APPROVAL_POLICY` | `optional, default ASK_FOR_APPROVAL_STRING_ON_REQUEST` | `approval policy` |
| `--allow-danger-sandbox` | `optional` | `allow danger sandbox` |
| `--allow-codex-credits` | `optional` | `Allow Codex credits for this command (plane or mode subagent). Without it only Dot credits are used: Dot credits are the default and Codex credits are never a fallback.` |
| `--workspace {off,read,write}` | `optional, default off` | `workspace` |
| `--workspace-root WORKSPACE_ROOT` | `optional, uses DOT_BRIDGE_WORKSPACE_ROOT when set` | `workspace root` |

### project fanout

`Run turns across multiple projects in parallel.`

```sh
dot_bridge project fanout --tasks-file tasks.json
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--tasks-json TASKS_JSON` | `optional` | `JSON array of {project_id, prompt, ...} objects.` |
| `--tasks-file TASKS_FILE` | `optional` | `Path to JSON file containing an array of fanout tasks.` |
| `--max-workers N` | `optional, default 6` | `max workers` |
| `--plane {room,subagent}` | `optional, default room` | `Default plane of each task: room (Dot credits, default) or subagent (needs --allow-codex-credits).` |
| `--model MODEL` | `optional` | `model` |
| `--effort EFFORT` | `optional` | `effort` |
| `--fallback-plane {none,room}` | `optional, default none` | `fallback plane` |
| `--timeout N` | `optional, default 240.0` | `timeout` |
| `--allow-danger-sandbox` | `optional` | `allow danger sandbox` |
| `--allow-codex-credits` | `optional` | `Allow Codex credits for this command (plane or mode subagent). Without it only Dot credits are used: Dot credits are the default and Codex credits are never a fallback.` |
| `--workspace {off,read,write}` | `optional, default off` | `workspace` |
| `--workspace-root WORKSPACE_ROOT` | `optional, uses DOT_BRIDGE_WORKSPACE_ROOT when set` | `workspace root` |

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

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `PROJECT_ID` | `required` | `project id` |

### project reset

`Reset a project's remote thread binding.`

```sh
dot_bridge project reset alpha
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `PROJECT_ID` | `required` | `project id` |
| `--no-archive-remote` | `optional` | `Forget the session here only. Its thread stays open at the service instead of being archived.` |

### project archive

`Archive a project's remote thread.`

```sh
dot_bridge project archive alpha
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `PROJECT_ID` | `required` | `project id` |
| `--remove` | `optional` | `Remove project record from sessions.json.` |

### project gc

`Archive and prune stale project sessions.`

```sh
dot_bridge project gc
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--max-age-hours N` | `optional, default 168.0` | `max age hours` |
| `--no-archive-remote` | `optional` | `Forget the session here only. Its thread stays open at the service instead of being archived.` |

### delegate

`Delegate a task to the Dot room (Dot credits) or an aeon_child subagent (opt-in).`

```sh
dot_bridge delegate review
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `TASK` | `required` | `Task text, list, or status/wait/cancel followed by a delegation ID.` |
| `[DELEGATION_ID]` | `optional` | `delegation id` |
| `--no-wait` | `optional` | `Return at once. Requires --mode subagent --allow-codex-credits. For a Dot worker use worker_spawn over MCP.` |
| `--name NAME` | `optional` | `Optional delegation label.` |
| `--queue-timeout N` | `optional` | `Maximum seconds a delegation waits in the delegation queue before it starts.` |
| `--mode {room,subagent}` | `optional, default room` | `room: the Dot room, Dot credits (default). subagent: Codex credits, needs --allow-codex-credits.` |
| `--allow-codex-credits` | `optional` | `Allow Codex credits for this command (plane or mode subagent). Without it only Dot credits are used: Dot credits are the default and Codex credits are never a fallback.` |
| `--ephemeral` | `optional` | `Use an ephemeral subagent thread.` |
| `--dot DOT` | `optional` | `dot` |
| `--model MODEL` | `optional` | `model` |
| `--effort EFFORT` | `optional` | `Reasoning effort override.` |
| `--context-window CONTEXT_WINDOW` | `optional` | `Room delegation uses the room-managed window. ASB overrides range from 32000 to 872000. Dot workers: 56000 to the model-specific maximum (models --workers). Use default for the standard window.` |
| `--service-tier SERVICE_TIER` | `optional` | `Optional service tier (e.g. fast).` |
| `--timeout N` | `optional, default 240.0` | `timeout` |
| `--sandbox-mode SANDBOX_MODE` | `optional, default SANDBOX_MODE_READ_ONLY` | `sandbox mode` |
| `--approval-policy APPROVAL_POLICY` | `optional, default ASK_FOR_APPROVAL_STRING_ON_REQUEST` | `approval policy` |
| `--allow-danger-sandbox` | `optional` | `allow danger sandbox` |

Use `dot_delegate_list` for `wait=false` room jobs. Server exit or history pruning removes them. Only saved background subagent jobs survive a restart. The bridge retries an archive with `remote_archive=unconfirmed` for a day. `delegate status ID`, a later `delegate` turn or a server with `--tool-set full` starts the retry. `cleanup_retry_at` shows the next attempt.

The CLI window minimum applies to `delegate`. Dot workers need at least 56000 tokens in `worker_spawn`.

Use `dot_bridge delegate list`, `dot_bridge delegate status JOB_ID`, `dot_bridge delegate wait JOB_ID` or `dot_bridge delegate cancel JOB_ID`.

### doctor

`Check auth, profile isolation, bridge wiring, gateways, configuration readiness and slots. Use --network or --live to check the network. With --live it also runs short Dot worker turns (spends Dot credits).`

```sh
dot_bridge doctor
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--local-only` | `optional` | `Report pending environments without running remote cleanup.` |
| `--network` | `optional` | `Sample fresh TCP and TLS connections per address family.` |
| `--wire-test` | `optional` | `Exercise installed clients on offline loopback echo.` |
| `--probe-mcp` | `optional` | `Probe the pinned bridge with initialize and tools/list.` |
| `--claude-config-dir CLAUDE_CONFIG_DIR` | `optional, repeatable` | `Claude Code folder to inspect (repeatable).` |
| `--claude-desktop-dir CLAUDE_DESKTOP_DIR` | `optional` | `Chat-tab folder opened by Edit Config in Claude Desktop.` |
| `--all-claude-profiles` | `optional` | `Also inspect ~/.claude and every ~/claude-profiles/*/.claude.` |
| `--show-ids` | `optional` | `Print the e-mail address and the IDs of the login in full.` |
| `--docs-only` | `optional` | `Inspect installed documents without login or probes.` |
| `--live` | `optional` | `Ping the backend and test MCP and gateway instructions with short Dot-credit turns.` |
| `--probe-worker` | `optional` | `With --live, create one Dot worker, run a marker turn, archive.` |
| `--worker-strategy {prewarm_orbit,fork,fork_full,direct_source,worker_tool_create}` | `optional, repeatable` | `Worker creation strategy, repeatable, tried in order (default: bounded forks). Both forks require empty history or one verified seed turn. prewarm_orbit is opt-in only: its Dot quota admission rests on a client-supplied service label, recorded per worker as billing_basis=client_service_label. Also DOT_BRIDGE_WORKER_STRATEGIES (comma list).` |
| `--contract` | `optional` | `Also run the live backend contract canary (same report as dot_bridge contract).` |
| `--force` | `optional` | `Try one worker probe despite a recorded Dot limit.` |

Run `dot_bridge doctor --local-only --json` to inspect local client and gateway configuration. It also lists gateways on other versions. Each has its port, process number and graceful restart command. Check `serve_gateways` for running listeners whose saved arguments would fail on restart. Use the reported replacement arguments when restarting that listener.

### contract

`Live canary: check the shapes of the undocumented backends (keys only, read-only).`

```sh
dot_bridge contract
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--slow-limit N` | `optional` | `Fail after this many slow checks. Zero disables this limit.` |

### acceptance

`Test the clients: ChatGPT Desktop's bundled codex app-server, codex exec, a stdio MCP client and an OpenAI-compatible request. Pass/fail JSON per check; --live spends a few Dot-credit turns.`

```sh
dot_bridge acceptance
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--clients CLIENTS` | `optional, default desktop,codex-cli,mcp,openai` | `Comma list of desktop, codex-cli, mcp, openai (default all).` |
| `--live` | `optional` | `Also run real turns (Dot credits, a few small turns).` |
| `--model MODEL` | `optional` | `Model for live turns (default: config.toml model).` |
| `--effort EFFORT` | `optional` | `Override live effort. MCP uses the server default, other clients use model_reasoning_effort or low.` |
| `--port N` | `optional` | `Gateway port (default: the provider's base_url).` |
| `--codex-bin CODEX_BIN` | `optional` | `codex binary for the desktop and codex-cli clients (default: the app's).` |
| `--timeout N` | `optional, default 240.0` | `Seconds per live turn (default 240).` |

### gateway

`Start, stop, configure and inspect this profile's profile gateway on its fixed loopback port.`

```sh
dot_bridge gateway status --owner-only
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `{start,status,stop,restart,share,token,configure,autostart}` | `required` | `Profile gateway operation, including token management and autostart registration.` |
| `[{enable,disable,status,check,set,list,remove,pause,resume,grant}]` | `optional` | `Autostart registration or share operation. Pause an account to stop new turns on both credit types. Resume to restore its limit.` |
| `--credits {dot,codex,both}` | `optional` | `Credits to pause or resume for this account (default both).` |
| `--allow-last` | `optional` | `Confirm pausing the last account for the selected credits.` |
| `--token-file FILE` | `at most one in group 1, repeatable` | `Show pool principal IDs for this file with gateway share grant. Repeat for more files.` |
| `--client CLIENT` | `at most one in group 1` | `Name of a bearer token for gateway share.` |
| `--account ACCOUNT` | `at most one in group 1` | `Pool member profile name for gateway share.` |
| `--codex` | `at most one in group 1` | `For gateway share: the models of serve --codex-model, over all accounts. Closed until you set --max.` |
| `--max N` | `optional` | `Maximum active conversations. Zero closes new admissions.` |
| `--until UNTIL` | `optional` | `Expire the share limit at this ISO 8601 time with UTC offset.` |
| `--graceful` | `optional` | `Restart on the same listening socket and drain active requests.` |
| `--drain-seconds SECONDS` | `optional` | `For restart --graceful: end requests that still run on the old process after this time (default 14400). The new process serves all new requests at once.` |
| `--dry-run` | `optional` | `Preview autostart registration or an account pause or resume.` |
| `--if-unused` | `at most one in group 2` | `Stop only an unused, unchanged managed gateway.` |
| `--if-idle SECONDS` | `at most one in group 2` | `Stop only after this many idle seconds and zero requests in flight. Exit 1 on refusal.` |
| `--owner-only` | `optional` | `For status, check only the managed child lease.` |
| `--expected-owner EXPECTED_OWNER` | `optional` | `Configure a port move only for the owner_revision returned by gateway status.` |
| `--mode {worker,room,subagent,dots-only}` | `optional, uses saved settings when available` | `Turn route before client overrides: saved mode or worker. worker and room spend Dot credits. subagent spends Codex credits and needs --allow-codex-credits.` |
| `--port N` | `optional, uses saved settings when available` | `Configure requires a port unless changing the pool on a configured gateway.` |
| `--codex-fallback-model MODEL` | `at most one in group 3` | `When every pool member is limited, paused or switched off at the service, continue new requests on Codex credits. Uses the same model if Codex has it, otherwise MODEL. Requires --allow-codex-credits.` |
| `--no-codex-fallback` | `at most one in group 3` | `Turn off pool fallback to Codex credits.` |
| `--codex-daily-limit N` | `optional` | `Most messages per UTC day that Codex credits answer for --codex-fallback-model, over all gateways of this home. Without it there is no such number, and none takes one away. 0 switches the step off. Each message that Codex answers counts as one, also each separate request of a program, like a title. One message can cost any amount.` |
| `--codex-model MODEL` | `at most one in group 5, repeatable` | `Configure a pool model billed to Codex. Repeat for more models. Requires --allow-codex-credits.` |
| `--no-codex-models` | `at most one in group 5` | `Clear the pool's Codex models.` |
| `--dot-pool DOT_POOL` | `at most one in group 4` | `Profile pool this profile gateway uses from its next start.` |
| `--no-dot-pool` | `at most one in group 4` | `Configure single-profile routing.` |
| `--fallback {none,room,subagent}` | `optional` | `Fallback turn route: none (default) or room (Dot credits). Use --credit-order for usage refusals, or --codex-fallback-model for a pool.` |
| `--allow-codex-credits` | `optional` | `Allow Codex credits for --mode subagent, an explicit credit order or configured pool routes.` |
| `--max-body-mib N` | `optional` | `Bridge limit for request bodies in MiB (default 64, range 1-256).` |
| `--rate-limit-per-minute N` | `optional` | `Bridge limit on requests per minute per principal (default 600).` |
| `--idle-refresh-days N` | `at most one in group 6` | `Refresh only after N whole days of inactivity and credential age (default off).` |
| `--no-idle-refresh` | `at most one in group 6` | `Disable idle refresh.` |
| `--confirm-wait-seconds CONFIRM_WAIT_SECONDS` | `optional` | `Set the streaming confirmation wait in seconds (default 8). Use 0 to skip the wait.` |
| `--codex-cap TOKENS\|PERCENT` | `optional` | `Stop admitting new ordered Codex turns after this many reported tokens, or when a usage window reaches this percentage. Resets on gateway start.` |
| `--credit-order ORDER` | `optional` | `Try dot, codex, dot,codex or codex,dot in order on usage refusals. Codex requires --allow-codex-credits.` |
| `--credits-for MODEL=ORDER` | `optional, repeatable` | `Override the credit order for one model. Repeat for more models. Append :OTHERMODEL to name a replacement on the second credit.` |
| `--limit-wait SECONDS` | `optional` | `Hold a streaming request this long while a Dot usage limit lasts, then send it (default 4500). Use 0 to refuse it at once.` |
| `--worker-turn-timeout N` | `optional` | `Worker turn limit in seconds, excluding client tool waits (default 14400).` |
| `--default-model DEFAULT_MODEL` | `optional` | `Model used when the client omits it.` |
| `--default-effort DEFAULT_EFFORT` | `optional` | `Reasoning effort used when the client omits it.` |
| `--default-context-window DEFAULT_CONTEXT_WINDOW` | `optional` | `Context window used when the client omits it.` |
| `--codex-bin CODEX_BIN` | `optional` | `codex binary tried first for token refresh (then the packaged app, then PATH).` |
| `--rotate-token` | `optional` | `start: mint a new managed token (the gateway must be stopped).` |
| `--allow-older-release` | `optional` | `Start although a newer dot_bridge served this home last. Its newer settings and limits then do not apply.` |
| `--worker-strategy {prewarm_orbit,fork,fork_full,direct_source,worker_tool_create}` | `optional, repeatable` | `Worker strategies to try in order. Repeat as for serve --worker-strategy.` |
| `--worker-max N` | `optional` | `Bridge limit on concurrent Dot worker turns per profile (default 16). See serve --worker-max.` |
| `--worker-environment {none,managed}` | `optional` | `Choose client tools only or tools in the Dot worker container. For pc_readonly use serve.` |
| `--log-model-name LOG_MODEL_NAMES` | `optional, repeatable` | `Allow this exact public label in access logs even on refusal. Repeat for multiple names.` |
| `--expose-cloud-models` | `optional` | `Also list <slug>-cloud models in /v1/codex/models for container Dot worker turns (Dot credits). See serve --expose-cloud-models.` |
| `--usage-passthrough, --no-usage-passthrough` | `optional` | `Relay signed-in ChatGPT Desktop /backend-api/* requests and patch the usage response (experimental, off by default).` |
| `--no-max-models` | `optional` | `Hide -max picker entries.` |
| `--worker-spares N` | `optional` | `Warm spare workers (DOT_BRIDGE_WORKER_SPARES, 0..4).` |
| `--worker-subagents {client,worker}` | `optional` | `Sub-agent policy (DOT_BRIDGE_WORKER_SUBAGENTS).` |
| `--codex-cli-version CODEX_CLI_VERSION` | `optional` | `Claimed Codex CLI version (DOT_BRIDGE_CODEX_CLI_VERSION).` |
| `--desktop-version DESKTOP_VERSION` | `optional` | `ASB client version in the user agent (DOT_BRIDGE_CODEX_DESKTOP_VERSION).` |
| `--client-version CLIENT_VERSION` | `optional` | `Catalog client_version (DOT_BRIDGE_OAI_CLIENT_VERSION).` |

### pool

`Create, list and remove profile pools: consented sets of profiles one gateway may use to create Dot workers.`

```sh
dot_bridge pool --help
```

### pool list

`List saved gateway pools and the selected pool.`

```sh
dot_bridge pool list --json
```

### pool remove

`Remove a saved gateway pool.`

```sh
dot_bridge pool remove team
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `NAME` | `required` | `name` |

### pool create

`History sharing is inside dot_bridge only. On failover, dot_bridge sends this conversation's history to the other member's account as that user's own private thread. Nothing is shared in the ChatGPT workspace.`

```sh
dot_bridge pool create team --members primary,secondary --same-workspace --share-history
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `NAME` | `required` | `name` |
| `--members MEMBERS` | `required` | `Comma-separated cg_profile names or aliases.` |
| `--same-workspace` | `required` | `Require distinct users of one workspace.` |
| `--share-history` | `required` | `History sharing is inside dot_bridge only. On failover, dot_bridge sends this conversation's history to the other member's account as that user's own private thread. Nothing is shared in the ChatGPT workspace.` |

A conversation can move to another account. Send both sides of the history. Send each tool call and result too. A client may resend user messages without assistant replies. That conversation stays on the original account. Responses clients can continue there with `previous_response_id`.

### acp

`Run the ACP stdio adapter.`

```sh
dot_bridge acp
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--mode {room,subagent}` | `optional, default room` | `room: the Dot room, Dot credits (default). subagent: Codex credits, needs --allow-codex-credits.` |
| `--allow-codex-credits` | `optional` | `Allow Codex credits for this command (plane or mode subagent). Without it only Dot credits are used: Dot credits are the default and Codex credits are never a fallback.` |
| `--dot DOT` | `optional` | `dot` |
| `--model MODEL` | `optional` | `model` |
| `--effort EFFORT` | `optional` | `effort` |
| `--context-window CONTEXT_WINDOW` | `optional` | `Context window in tokens, or 'default'. Bridge limit: 32000 through the largest catalog or configured maximum (872000 if neither is set), subject to the selected model's limit. Room turns validate this value but omit it from the request.` |

### exec

`Exec recorder: record, proxy, wrap and control Codex CLI exec-server threads.`

```sh
dot_bridge exec --help
```

### exec wrap

`Run as CODEX_TPP_LOCAL_EXECUTOR_CLI_PATH wrapper around stock codex exec-server.`

```sh
dot_bridge exec wrap --print-wiring
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--codex-bin CODEX_BIN` | `optional` | `Explicit path to real codex binary.` |
| `--log-dir LOG_DIR` | `optional` | `Override daily JSONL log directory.` |
| `--read-only-fs` | `optional` | `Advisory: block mutating fs/* exec-server RPCs (shell commands can still write).` |
| `--read-only-mode {strict,advisory}` | `optional, default strict` | `Unclassified methods under --read-only-fs: strict denies, advisory logs and allows.` |
| `--deny-cmd-regex DENY_CMD_REGEX` | `optional, repeatable` | `Regex blocking matching process/start commands.` |
| `--print-wiring` | `optional` | `Print stock codex exec-server wiring commands and exit.` |
| `-- EXEC_ARGS ...` | `optional` | `Arguments passed from ChatGPT Desktop.` |

### exec proxy

`Run standalone loopback WebSocket recording & guardrail proxy.`

```sh
dot_bridge exec proxy
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--listen LISTEN` | `optional, default 127.0.0.1:18427` | `Loopback bind HOST:PORT (default 127.0.0.1:18427).` |
| `--upstream UPSTREAM` | `optional, default ws://127.0.0.1:18428` | `Upstream loopback exec-server ws:// URL.` |
| `--log-dir LOG_DIR` | `optional` | `Override daily JSONL log directory.` |
| `--read-only-fs` | `optional` | `Advisory: block mutating fs/* exec-server RPCs (shell commands can still write).` |
| `--read-only-mode {strict,advisory}` | `optional, default strict` | `Unclassified methods under --read-only-fs: strict denies, advisory logs and allows.` |
| `--deny-cmd-regex DENY_CMD_REGEX` | `optional, repeatable` | `Regex blocking matching process/start commands.` |
| `--print-wiring` | `optional` | `Print stock codex exec-server wiring commands and exit.` |

### exec watch

`Live tail Plane 3 exec-server daily JSONL events.`

```sh
dot_bridge exec watch
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--log-dir LOG_DIR` | `optional` | `Override daily JSONL log directory.` |
| `--output` | `optional` | `Include process output chunks.` |
| `--all` | `optional` | `Replay today's file from start.` |
| `--timeout N` | `optional` | `Stop watching after N seconds.` |
| `--max-events N` | `optional` | `Stop after N events.` |

### exec agents

`Summarize the recorded threads.`

```sh
dot_bridge exec agents
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--log-dir LOG_DIR` | `optional` | `Override daily JSONL log directory.` |
| `--days N` | `optional, default 3` | `days` |

### exec activity

`Inspect recent exec-server events for a thread.`

```sh
dot_bridge exec activity THREAD_ID
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `THREAD_ID` | `required` | `thread id` |
| `--log-dir LOG_DIR` | `optional` | `Override daily JSONL log directory.` |
| `--limit N` | `optional, default 50` | `limit` |
| `--days N` | `optional, default 3` | `days` |

### exec output

`Show redacted command output for a tool_call_id.`

```sh
dot_bridge exec output CALL_ID
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `TOOL_CALL_ID` | `required` | `tool call id` |
| `--log-dir LOG_DIR` | `optional` | `Override daily JSONL log directory.` |
| `--days N` | `optional, default 3` | `days` |
| `--max-chars N` | `optional, default 32768` | `max chars` |

### exec kill

`Find/terminate local processes tagged with CODEX_THREAD_ID.`

```sh
dot_bridge exec kill THREAD_ID --dry-run
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `THREAD_ID` | `required` | `thread id` |
| `--tool-call TOOL_CALL_ID` | `optional` | `Optional CODEX_TOOL_CALL_ID filter.` |
| `--dry-run` | `optional` | `Report matched PIDs without terminating them.` |
| `--log-dir LOG_DIR` | `optional` | `Exec log directory whose running proxy is asked to terminate first.` |

### exec-recorder

`Alias for dot_bridge exec proxy (loopback exec-server recorder & guardrails).`

```sh
dot_bridge exec-recorder
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--listen LISTEN` | `optional, default 127.0.0.1:18427` | `Loopback bind HOST:PORT.` |
| `--upstream UPSTREAM` | `optional, default ws://127.0.0.1:18428` | `Upstream loopback exec-server ws:// URL.` |
| `--log-dir LOG_DIR` | `optional` | `Override daily JSONL log directory.` |
| `--read-only-fs` | `optional` | `Advisory: block mutating fs/* exec-server RPCs (shell commands can still write).` |
| `--read-only-mode {strict,advisory}` | `optional, default strict` | `Unclassified methods under --read-only-fs: strict denies, advisory logs and allows.` |
| `--deny-cmd-regex DENY_CMD_REGEX` | `optional, repeatable` | `Regex blocking matching process/start commands.` |
| `--print-wiring` | `optional` | `Print stock codex exec-server wiring commands and exit.` |

## Negotiated MCP tools



On the client, call only tools that tools/list advertises. The gateway operator sets server flags. Each example shows a tool and its JSON arguments. Check the result for errors before using its data.

Over HTTP, `serve --mcp-tool-set legacy` omits the named workers. Over stdio, `mcp --tool-set full` adds `dot_supervise` when the variable `DOT_BRIDGE_WORKSPACE_ROOT` names an existing folder by its absolute path. It supervises work under that folder. `DOT_BRIDGE_PODMAN=1` lets supervision run tests.

`--allowed-file-root DIR` is the folder of the tools that move files: `dot_upload_file`, `dot_download_file`, `compute_push`, `compute_pull`, `env_push` and `env_pull`. Over stdio it is the working directory by default, and `--disable-file-tools` disables them. A gateway has them only with the option. A server without them lists them with the description `Disabled` and refuses a call with `file_tools_disabled`. `bridge_capabilities` shows the folder in `file_tools`, and `compute_list` in `file_root` with the tool set `compute`.

In the variant names, `credits` means `--allow-codex-credits`, which enables Codex routes. `root` means `--allowed-file-root`, which bounds workspace reads. `files` means `serve --mcp-result-root` on HTTP.

Without a result root, HTTP uses inline files. Destructive operations can require separate permission even when listed.

Personal fields require an explicit request where offered. Keep the default redaction for shared output.

### dot_activity

`List Dot activity topics or items inside a specific topic.`

`dot_activity({})`

Required inputs are `none`.

Check availability for `dot, include_personal, profile, topic_id`.

### dot_analytics

`Summarize usage, quota and latency. Group by client for hourly counts.`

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

### dot_cloud_computer_action

`Wake or recreate a Dot environment.`

`dot_cloud_computer_action({"action": "wake"})`

Required inputs are `action`.

Check availability for `action, dot, include_personal, profile`.

### dot_cloud_computer_status

`Read the cloud/local runtime environment status for a Dot.`

`dot_cloud_computer_status({})`

Required inputs are `none`.

Check availability for `dot, include_personal, profile`.

### dot_computer_action

`Connect, replace or disconnect one of a Dot's computers.`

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

`List installed plugins visible to this profile's sign-in.`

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

`Show reported Codex credit windows from backend-api usage, ASB or response headers, and locally observed Dot worker and room signals for this profile. Member or workspace scope is not measured.`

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

`Start a new thread owned by a Dot.`

`dot_start_thread({})`

Required inputs are `none`.

Check availability for `body, dot, include_personal, profile`.

### dot_supervise

`Run requires objective and 1-4 project_ids. Resume or inspect job status. Each project writes to its own scratch folder. No automatic merges. Tests unavailable.`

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

Normal routes check Host and Origin. A principal must match the selected profile. The backend-api relay has its own guard.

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
| `ANY` | `/backend-api/*` | `ChatGPT Desktop` | `Optional loopback relay before method lookup. Reject CONNECT and upgrades.` |
| `GET` | `/backend-api/wham/usage` | `ChatGPT Desktop` | `Add the Dot estimate when the signed-in relay is available.` |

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
| `GET` | `codex-cloud-backend.chatgpt.com/v1/environment-configs/{id}/vpn` | `cloud_vpn.py` |
| `POST` | `codex-cloud-backend.chatgpt.com/v1/environment-configs/{id}/vpn` | `cloud_vpn.py` |
| `PATCH` | `codex-cloud-backend.chatgpt.com/v1/environment-configs/{id}/drafts/{id}` | `cloud_vpn.py` |
| `DELETE` | `codex-cloud-backend.chatgpt.com/v1/environment-configs/{id}` | `cloud_slots.py` |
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
| `asb.lease_end_path` | `leaseExpiresAt` |
| `asb.lease_running_phase` | `PHASE_RUNNING` |
| `asb.lease_state_path` | `phase` |
| `asb.media_fields` | `['detail', 'generation', 'generation_call', 'image', 'tool_image', 'tool_url', 'url']` |
| `asb.method_prefix` | `/oaiproto.codex_app_server_backend.` |
| `asb.methods` | `['ADD_USER_MESSAGE', 'ARCHIVE_THREAD', 'ATTACH', 'EXECUTE_COMMAND', 'FORK', 'GET_THREAD_EXECUTION_STATE', 'INTERRUPT_TURN', 'LIST_ITEMS', 'LIST_MODELS', 'LIST_THREADS', 'LIST_TURNS', 'PREWARM', 'READ_ADMISSION_POLICY', 'READ_DIRECTORY', 'READ_ENVIRONMENT_INFO', 'READ_ENVIRONMENT_SPEC', 'READ_ENVIRONMENT_STATUSES', 'READ_FILE', 'READ_RATE_LIMITS', 'READ_THREAD', 'RESPOND_SERVER_REQUEST', 'RESUME', 'RESUME_MANAGED_ENVIRONMENT', 'UPDATE_CONFIG', 'UPDATE_THREAD_SETTINGS', 'WRITE_FILE']` |
| `asb.notifications` | `['error', 'itemAgentMessageDelta', 'itemCompleted', 'itemReasoningSummaryTextDelta', 'itemStarted', 'modelRerouted', 'rawResponseItemCompleted', 'threadArchived', 'threadClosed', 'threadDeleted', 'threadTokenUsageUpdated', 'turnCompleted', 'turnStarted']` |
| `asb.originator` | `Codex Desktop` |
| `asb.prewarm_label_fields` | `['client_metadata', 'product_metadata', 'service_name']` |
| `asb.product_sku` | `codex` |
| `asb.server_requests` | `['itemToolCall']` |
| `asb.turn_statuses` | `['CANCELLED', 'COMPLETED', 'FAILED', 'INTERRUPTED', 'IN_PROGRESS', 'RUNNING', 'TURN_STATUS_CANCELLED', 'TURN_STATUS_COMPLETED', 'TURN_STATUS_FAILED', 'TURN_STATUS_INTERRUPTED', 'TURN_STATUS_IN_PROGRESS', 'TURN_STATUS_RUNNING']` |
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
| `EnvironmentConfigService/CompleteOnboardingDraftApproval` |
| `EnvironmentConfigService/CreateConfig` |
| `EnvironmentConfigService/CreateOnboardingDraft` |
| `EnvironmentConfigService/DiscardConfigDraft` |
| `EnvironmentConfigService/DiscardOnboardingDraft` |
| `EnvironmentConfigService/ListConfigs` |
| `EnvironmentConfigService/ReadConfig` |
| `EnvironmentConfigService/ReadOnboardingDraft` |
| `EnvironmentConfigService/UpdateConfigDraft` |
| `EnvironmentService/ExecuteCommand` |
| `EnvironmentService/ListPortals` |
| `EnvironmentService/ListSkills` |
| `EnvironmentService/ReadDirectory` |
| `EnvironmentService/ReadEnvironmentInfo` |
| `EnvironmentService/ReadEnvironmentOperation` |
| `EnvironmentService/ReadEnvironmentSpec` |
| `EnvironmentService/ReadEnvironmentStatuses` |
| `EnvironmentService/ReadFile` |
| `EnvironmentService/ResumeManagedEnvironment` |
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
| `Managed cloud and tailnet` | `Direct way from a leased container into the tailnet` | `direct_tailnet tailnet_dial` |
| `Managed cloud and tailnet` | `Leases that reach each other by name` | `compute_group group_door` |
| `Provider and gateway` | `Loopback managed service, saved configuration and rotation` | `gateway` |
| `Provider and gateway` | `Owner-only status and conditional stop` | `gateway` |
| `Provider and gateway` | `Custom HTTP listen host, principal mapping and Host allowlist` | `cli` |
| `Provider and gateway` | `Custom provider, endpoints, auth and default selection` | `cli install_mcp` |
| `Provider and gateway` | `Signed-in mode and own credential alternative` | `cli PS` |
| `Provider and gateway` | `Experimental usage passthrough` | `desktop_proxy gateway` |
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

The gateway passes selected settings through `{'codex_cli_version': 'DOT_BRIDGE_CODEX_CLI_VERSION', 'desktop_version': 'DOT_BRIDGE_CODEX_DESKTOP_VERSION', 'client_version': 'DOT_BRIDGE_OAI_CLIENT_VERSION', 'base_url': 'DOT_BRIDGE_BASE_URL', 'asb_url': 'DOT_BRIDGE_ASB_URL', 'address_family': 'DOT_BRIDGE_ADDRESS_FAMILY', 'log_level': 'DOT_BRIDGE_LOG_LEVEL', 'diagnostic_log_file': 'DOT_BRIDGE_LOG_FILE', 'worker_spares': 'DOT_BRIDGE_WORKER_SPARES', 'worker_subagents': 'DOT_BRIDGE_WORKER_SUBAGENTS'}`.

It removes other bridge variables before setting the managed instance. The child receives the selected home.

| Name | Reader | Purpose | Sensitive |
| --- | --- | --- | --- |
| `ALLUSERSPROFILE` | `PS` | `Clean mode session copy as ALLUSERSPROFILE` | `False` |
| `ANTHROPIC_API_KEY` | `claude` | `Remove competing child credentials` | `True` |
| `ANTHROPIC_AUTH_TOKEN` | `claude` | `Remove competing child credentials` | `True` |
| `ANTHROPIC_BASE_URL` | `claude` | `Child loopback gateway` | `False` |
| `ANTHROPIC_DEFAULT_HAIKU_MODEL` | `claude` | `Haiku target` | `False` |
| `ANTHROPIC_DEFAULT_OPUS_MODEL` | `claude` | `Opus target` | `False` |
| `ANTHROPIC_DEFAULT_SONNET_MODEL` | `claude` | `Sonnet target` | `False` |
| `ANTHROPIC_MODEL` | `claude` | `Child model` | `False` |
| `APPDATA` | `PS` | `Path protection / Clean mode session copy as APPDATA` | `False` |
| `BRIDGE_PROFILE_DIR` | `acceptance` | `Internal acceptance probe` | `False` |
| `BRIDGE_PROFILE_SCRIPT` | `acceptance` | `Internal acceptance probe` | `False` |
| `CG_PROFILES_CONFIG` | `profiles, PS` | `Registry override` | `False` |
| `CG_PROFILE_BRIDGE` | `distribution` | `Pin the bridge launcher for the profile shim` | `False` |
| `CG_PROFILE_PROBE_PIDS` | `PS` | `Internal console probe` | `False` |
| `CG_PROFILE_PROBE_SOURCE` | `PS` | `Internal console probe` | `False` |
| `CG_PROFILE_RUN` | `distribution` | `Carry the command of cg_profile run to the profile manager` | `False` |
| `CLAUDE_CODE_OAUTH_TOKEN` | `claude` | `Remove competing child credentials` | `True` |
| `CLAUDE_CODE_SUBAGENT_MODEL` | `claude` | `Detect competing subagent models` | `False` |
| `CLAUDE_CODE_USE_BEDROCK` | `claude` | `Detect competing Bedrock routing` | `False` |
| `CLAUDE_CODE_USE_FOUNDRY` | `claude` | `Detect competing Foundry routing` | `False` |
| `CLAUDE_CODE_USE_VERTEX` | `claude` | `Detect competing Vertex routing` | `False` |
| `CLAUDE_CONFIG_DIR` | `hosts, usage_sources, claude` | `Claude config, skills, repair and usage` | `False` |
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
| `DOT_BRIDGE_ADDRESS_FAMILY` | `network` | `TCP address family: auto races IPv6 and IPv4, pin 4 or 6, or use system for native sequential connections` | `False` |
| `DOT_BRIDGE_ASB_URL` | `asb, gateway` | `ASB base override` | `False` |
| `DOT_BRIDGE_BASE_URL` | `backend, gateway` | `Room backend base` | `False` |
| `DOT_BRIDGE_CLOUD_ENV_CONFIG` | `cloud_worker_env` | `Online selection before saved choice, wire and named config` | `False` |
| `DOT_BRIDGE_CLOUD_ENV_CONFIG_OFFLINE` | `cloud_worker_env` | `Owned offline selection by name or ID` | `False` |
| `DOT_BRIDGE_CODEX_BIN` | `runtime_env, gateway, headless` | `Codex executable override. Use a native Linux binary for Local Work.` | `False` |
| `DOT_BRIDGE_CODEX_CLI_VERSION` | `runtime_env, contract, gateway` | `CLI version override` | `False` |
| `DOT_BRIDGE_CODEX_DESKTOP_VERSION` | `runtime_env, gateway` | `ASB client version override` | `False` |
| `DOT_BRIDGE_COMPUTE_TICKET` | `compute proxy, compute known-host` | `Scoped one-caller ticket that compute up and compute ssh pass to their own OpenSSH process` | `True` |
| `DOT_BRIDGE_CONTEXT_WINDOW` | `asb, analytics, gateway` | `Context size or default, otherwise model maximum where supported` | `False` |
| `DOT_BRIDGE_CYGPATH` | `msys_paths, dot_bridge` | `MSYS helper path passed by launcher` | `False` |
| `DOT_BRIDGE_DEFAULT_EFFORT` | `agents, acceptance` | `Worker default after --default-effort and before the catalog. Use a supported Dot worker effort.` | `False` |
| `DOT_BRIDGE_DEFAULT_MODEL` | `agents` | `Dot worker model after --default-model and before the built-in default. A named model is never replaced.` | `False` |
| `DOT_BRIDGE_ENV_SYNC_FAILED` | `dot_bridge.ps1, dot_bridge, dot_bridge.cmd` | `Internal saved and restored sentinel. Launchers set it on sync failure` | `False` |
| `DOT_BRIDGE_EXEC_LOG_DIR` | `exec_recorder` | `Unpinned recorder only. A resolved home takes precedence` | `False` |
| `DOT_BRIDGE_FANOUT_JITTER_MS` | `sessions` | `Fanout delay, 200 ms, constrained to 0..5000` | `False` |
| `DOT_BRIDGE_FORK_CONCURRENCY` | `worker_plane` | `Cross-process creation limit, 2, valid 1..8` | `False` |
| `DOT_BRIDGE_FORK_SEED` | `worker_plane` | `Missing source policy, auto then explicit alternatives` | `False` |
| `DOT_BRIDGE_GUEST_PODNET_VIA` | `compute_guest` | `New UML guest route: out (default) or warp` | `False` |
| `DOT_BRIDGE_GUEST_ROAD` | `guest_up` | `Set by the bridge at a start with --direct-tailnet: the end of the tailnet's names` | `False` |
| `DOT_BRIDGE_GUEST_TAILNET` | `guest_up` | `Set by the bridge at each guest start: yes or no, asked to join a tailnet` | `False` |
| `DOT_BRIDGE_HTTP_TOKEN` | `cli, acceptance` | `Gateway or probe credential input. Remote helper reads its private file instead` | `True` |
| `DOT_BRIDGE_LEAD_EFFORT` | `supervise` | `Lead override before general effort` | `False` |
| `DOT_BRIDGE_LOG_FILE` | `rpc_log` | `Rotating log path, - for stderr or inherit for the existing Python logging configuration` | `False` |
| `DOT_BRIDGE_LOG_LEVEL` | `rpc_log` | `Diagnostic level: error, warning (default), info, debug, trace` | `False` |
| `DOT_BRIDGE_MANAGED_INSTANCE` | `gateway, http_server` | `Internal child identity` | `False` |
| `DOT_BRIDGE_MAX_CONCURRENT` | `delegate` | `Active delegation cap, 8, clamp 1..32` | `False` |
| `DOT_BRIDGE_MEDIA_DECODERS` | `documents` | `Concurrent attachment decoders. The default is one per processor, bounded to 2 to 8. Positive integers above 32 use 32. A zero or invalid value uses the default.` | `False` |
| `DOT_BRIDGE_MODEL` | `analytics, asb, supervise, gateway` | `Model override for these routes` | `False` |
| `DOT_BRIDGE_MSYS_ARGS` | `msys_paths, dot_bridge, events` | `Launcher marker for Windows path conversion` | `False` |
| `DOT_BRIDGE_NO_NOTICES` | `events` | `Any value: show no desktop notice about an ending lease` | `False` |
| `DOT_BRIDGE_OAI_CLIENT_VERSION` | `backend, gateway` | `Catalog client version override` | `False` |
| `DOT_BRIDGE_PC_ROOT` | `cli` | `Read-only PC root` | `False` |
| `DOT_BRIDGE_PODMAN` | `workspace, mcp_stdio, supervise_protocol` | `Enable sandbox tests with 1` | `False` |
| `DOT_BRIDGE_PODMAN_DISTRO` | `workspace_exec` | `Windows distribution, podman-machine-default` | `False` |
| `DOT_BRIDGE_PODMAN_IMAGE` | `workspace_exec` | `Image, localhost/dot-python:1` | `False` |
| `DOT_BRIDGE_PODMAN_PYTHONPATH` | `workspace_exec` | `Sandbox Python path, /work/src` | `False` |
| `DOT_BRIDGE_PRICING_BASIS` | `usage_sources` | `Bridge pricing: per-call (default), cumulative (legacy report), or base (legacy app rate basis only)` | `False` |
| `DOT_BRIDGE_RENEWAL_COMMAND` | `renewal` | `Set by the bridge for one call that starts a renewal outside a Windows job` | `False` |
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
| `DOT_BRIDGE_UPLOADS_AT_ONCE` | `upload_slots` | `Shared upload slots on this PC. Default 8, range 1 to 64. Uploads proceed when the slot wait expires.` | `False` |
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
| `MALLOC_ARENA_MAX` | `gateway_restart` | `Linux gateway allocator arena limit (default 2)` | `False` |
| `MSYSTEM` | `msys_paths, events` | `Git Bash environment for native launcher path conversion` | `False` |
| `NO_COLOR` | `usage_table, PS` | `Output color` | `False` |
| `NO_PROXY` | `rootbox` | `Proxy pass-through, literal case` | `False` |
| `NPM_CONFIG_PREFIX` | `env.sh` | `Node prefix` | `False` |
| `OS` | `dot_bridge.ps1, save_restore` | `Windows_NT launcher branch and offline restore filename check` | `False` |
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
| `UV_TOOL_BIN_DIR` | `updater` | `Version-specific uv launchers` | `False` |
| `UV_TOOL_DIR` | `updater` | `Version-specific uv tool environment` | `False` |
| `VISUAL` | `PS` | `Preferred editor` | `False` |
| `WINDIR` | `gateway, PS` | `Windows child fallback / Clean mode session copy as windir` | `False` |
| `XDG_BIN_HOME` | `dot_bridge, dot_bridge.ps1, dot_bridge.cmd` | `uv lookup` | `False` |
| `XDG_CONFIG_HOME` | `user_scheduler` | `systemd user unit directory` | `False` |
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
| `%LOCALAPPDATA%/DotBridge/installs/*/` | `Install` | `upgrade_install` | `Verified builds, owner.json, plan.json and blocked launcher details in pending.json` |
| `%LOCALAPPDATA%/DotBridge/renewal-start-open` | `Setup and client` | `renewal` | `Last start of a renewal by Windows that brought no process` |
| `%LOCALAPPDATA%/DotBridge/tools/codex.exe` | `Install` | `runtime_env` | `Private Windows CLI` |
| `%LOCALAPPDATA%/DotBridge/tools/codex.exe.lock` | `Install` | `post_install` | `Serialize private Windows CLI replacement and removal` |
| `%LOCALAPPDATA%/Packages/OpenAI.Codex_*/LocalCache/Local/Codex/Logs/????/??/??/*.log` | `Profile` | `acceptance log_review` | `ChatGPT Desktop logs` |
| `--tailscale-credential-file or DOT_BRIDGE_TS_CREDENTIAL_FILE` | `Tailnet` | `tailnet_worker` | `Local API token or OAuth file. Also accepts --tailscale-oauth-file or DOT_BRIDGE_TS_OAUTH_FILE.` |
| `--token-file or probe file` | `Managed gateway, remote plan and logs` | `cli` | `Server or probe credential input` |
| `/dev/shm/dot-bridge-copy-{uid}-{unique}/` | `Workers and cloud` | `relay_copy` | `Pairs and socket of one running copy over the relay. The copy deletes it, also after a kill` |
| `/etc/apt/{sources.list,sources.list.d/debian.sources,apt.conf.d/90dot-bridge-ca}` | `Worker installation` | `install.sh` | `Root branch` |
| `/etc/profile.d/dot-bridge-cloud-worker.sh` | `Worker installation` | `install.sh` | `Root branch` |
| `/etc/sudoers.d/90-dot-bridge-agent` | `Worker installation` | `install.sh` | `Root branch` |
| `/opt/dot-bridge-cloud-worker/{program}` | `Worker installation` | `install.sh` | `Root branch: the bridge's own programs, linked from the home` |
| `/tmp/.dtn-id-helper` | `Tailnet` | `tailnet_worker` | `Compatibility staging` |
| `/tmp/dot-bridge-cw-{run}.sh` | `Worker installation` | `cloud_worker_env` | `Bootstrap script` |
| `/tmp/dot-bridge-save-{nonce}/ on the lease` | `Workers and cloud` | `compute_save` | `Temporary inventory and transfer data, removed after the save when reachable.` |
| `/tmp/dot_bridge-pull.*/p.* and /tmp/dot_bridge-read.*/head` | `Workers and cloud` | `env_access` | `Split and bounded read scratch` |
| `/workspace/.dot-bridge-inputs` | `Workers and cloud` | `input_files` | `Input readiness` |
| `/workspace/AGENTS.md or /workspace/AGENTS.dot-bridge.md` | `Worker installation` | `userland.sh` | `Worker guide without replacing existing instructions` |
| `/workspace/NOTES.md` | `Workers and cloud` | `agents` | `Optional continuity notes` |
| `A/CLAUDE.md` | `Install` | `documentation` | `Claude Code instructions` |
| `A/projects/**/*.jsonl and profile or --claude-dir variants` | `Sessions and reporting` | `usage_sources` | `Claude usage input` |
| `A/settings.json` | `Setup and client` | `claude` | `Claude user settings` |
| `A/skills/dot-bridge/SKILL.md` | `Setup and client` | `hosts` | `Claude Code install` |
| `A/skills/{name}/SKILL.md` | `Install` | `documentation` | `Claude Code skills` |
| `D/agents/export-{hash}.lock` | `Workers and cloud` | `agents` | `Export serialization` |
| `D/agents/team.lock` | `Workers and cloud` | `agents` | `Team serialization` |
| `D/agents/{custody-name-sha256}.closed` | `Workers and cloud` | `agents` | `Hash of custody and name. Close receipts and retired key hashes last seven days.` |
| `D/agents/{generation-hash}-input-{attachment-hash}.blob` | `Workers and cloud` | `retained_inputs` | `Private attachment bytes until close, oldest-turn eviction or one-hour expiry` |
| `D/agents/{generation-hash}-{artifact-hash}.blob` | `Workers and cloud` | `agents` | `Private verified turn bytes until worker close` |
| `D/agents/{name-sha256}.closed` | `Workers and cloud` | `agents` | `Legacy close receipt. Check ownership before using it when the current receipt is missing.` |
| `D/agents/{name-sha256}.json` | `Workers and cloud` | `agents` | `Worker, delivery receipts and claims until close` |
| `D/agents/{session}.owner` | `Workers and cloud` | `agents` | `Session lease` |
| `D/analytics.jsonl` | `Sessions and reporting` | `analytics` | `Per-turn telemetry` |
| `D/analytics.jsonl.fsync and analytics.jsonl.fsync-{cause}` | `Sessions and reporting` | `analytics, status, doctor` | `Storage error from the last ledger sync. A successful sync clears the warning.` |
| `D/analytics.lock` | `Sessions and reporting` | `analytics` | `Ledger lock` |
| `D/analytics.pending-*.jsonl` | `Sessions and reporting` | `analytics` | `Pending analytics records` |
| `D/analytics.{serial}.jsonl` | `Sessions and reporting` | `analytics` | `Rotated telemetry with a 12-digit serial` |
| `D/analytics.{serial}.window` | `Sessions and reporting` | `analytics` | `Newest record time and damaged line count of a closed segment` |
| `D/backup-index.good.json` | `Setup and client` | `install_mcp` | `Checksummed backup index for verified repair` |
| `D/backup-index.json` | `Setup and client` | `install_mcp` | `Ownership of config and catalog backups` |
| `D/bindings/links/{sha256}.json` | `Workers and cloud` | `provider_bridge` | `Private response and paused tool lookup` |
| `D/bindings/{hash3}.lock` | `Workers and cloud` | `provider_bridge` | `Conversation mapping writes and cleaning` |
| `D/bindings/{hash3}.publish.lock` | `Workers and cloud` | `provider_bridge` | `Conversation mapping publication and final removal` |
| `D/bindings/{hash40}.json` | `Workers and cloud` | `provider_bridge` | `Conversation mapping` |
| `D/catalog.json or config model_catalog_json path` | `Setup and client` | `catalog install_mcp` | `Picker catalog` |
| `D/circuit-*.json` | `Setup and client` | `upstream` | `Open circuit expiry` |
| `D/claude-profiles/{root-hash}.json` | `Setup and client` | `hosts` | `Claude Code user config directory` |
| `D/claude-settings-{digest}.json` | `Setup and client` | `claude` | `Original Claude settings and managed fields` |
| `D/cloud-config.lock` | `Workers and cloud` | `cloud_worker_env` | `Publication lock` |
| `D/cloud-config.work` | `Workers and cloud` | `compute_record` | `Which process builds an image now` |
| `D/cloud-cooldown.json` | `Workers and cloud` | `container_lock` | `Wait estimate` |
| `D/cloud-readiness.json` | `Workers and cloud` | `capability_cache` | `Configuration readiness and publications. D/cloud-readiness.json.lock protects updates.` |
| `D/cloud-snapshot.pending` | `Workers and cloud` | `cloud_worker_env` | `Build marker` |
| `D/cloud-snapshot.{sha16}.lock` | `Workers and cloud` | `cloud_worker_env` | `Publication lock of a named compute configuration. A .work note identifies its holder.` |
| `D/cloud-snapshot.{sha16}.pending` | `Workers and cloud` | `cloud_worker_env` | `Build marker of a compute or numbered configuration (one per name; recovered by the timer and env gc)` |
| `D/cloud_worker_env.json` | `Workers and cloud` | `cloud_worker_env` | `Saved selection` |
| `D/compute-fleets/{list}.json[.lock]` | `Workers and cloud` | `compute_fleet` | `One call of compute up --count: names, options and whom it gave out. The last 20 stay.` |
| `D/compute-ssh/connections-off` | `Workers and cloud` | `compute_switch` | `Present while connections are off` |
| `D/compute-ssh/names.conf` | `Workers and cloud` | `compute_session` | `Lease names for compute ssh-config` |
| `D/compute-ssh/names.conf.lock` | `Workers and cloud` | `compute_session` | `One writer of names.conf at a time` |
| `D/compute-ssh/{handle}.dbr/group-pair` | `Workers and cloud` | `compute_group` | `What the relay asks of those who connect to this lease of a group` |
| `D/computer.json` | `Local Work` | `headless` | `Private installation, owner digest, executor and active service settings` |
| `D/computer.lock` | `Local Work` | `headless` | `Protect the registration record` |
| `D/computer.serve.lock` | `Local Work` | `headless` | `Allow one service or registration at a time per profile` |
| `D/contract.json` | `Setup and client` | `contract` | `Last contract state` |
| `D/delegations/results.lock` | `Sessions and reporting` | `delegate` | `Result update` |
| `D/delegations/{id}.cancel` | `Sessions and reporting` | `delegate` | `Stop request` |
| `D/delegations/{id}.json` | `Sessions and reporting` | `cli delegate` | `Background result` |
| `D/dot-pools.json` | `Gateway` | `profiles` | `Optional pool membership and consent` |
| `D/dot_worker_limit.json` | `Setup and client` | `dot_limits` | `Legacy scoped worker outcomes and profile-local unscoped evidence` |
| `D/dot_worker_limit.json.lock` | `Setup and client` | `dot_limits` | `Serializes worker outcome updates` |
| `D/env/attachment.json` | `Workers and cloud` | `env_access` | `Short-lived inventory verification digests` |
| `D/env/audit.jsonl` | `Workers and cloud` | `env_access` | `Direct access ledger` |
| `D/env/audit.lock` | `Workers and cloud` | `env_access` | `Audit lock` |
| `D/env/autostart.{off\|lock}` | `Workers and cloud` | `compute_autostart` | `The user turned the start of the lease timer off; one registration at a time` |
| `D/env/away-test.json` | `Workers and cloud` | `compute_away` | `Temporary renewal pause with an automatic end for compute away --test` |
| `D/env/compute-configuration.lock` | `Workers and cloud` | `compute_configurations` | `One added configuration at a time` |
| `D/env/compute-replace-batch.json[.lock]` | `Workers and cloud` | `compute_replace_plan` | `The pinned selection for an unfit batch.` |
| `D/env/compute-replace-claims.lock` | `Workers and cloud` | `compute_replace_plan` | `Serialize selection of overlapping lease handles before purchase.` |
| `D/env/compute-replace-members/{id}.json` | `Workers and cloud` | `compute_replace_plan` | `The journal for one source in an unfit batch.` |
| `D/env/compute-replace-{digest}.json[.lock]` | `Workers and cloud` | `compute_replace_plan` | `The named replacement and its operation lock.` |
| `D/env/compute-replace.json[.lock]` | `Workers and cloud` | `compute_replace_plan` | `One explicit replacement batch, its immutable lease handles, current step and verified copy receipts.` |
| `D/env/compute-timer.restart` | `Workers and cloud` | `compute_maintenance` | `Restart request addressed to one timer incarnation and its affected generations.` |
| `D/env/compute-timer.{lock\|work}` | `Workers and cloud` | `compute_maintenance` | `The one lease timer of a profile; which process it is and which records it reads` |
| `D/env/ended/{handle}` | `Workers and cloud` | `compute_revive` | `The open looks of the lease timer at a machine that was ended. Removed after the last look.` |
| `D/env/env-{handle}.lock` | `Workers and cloud` | `env_access` | `Standalone startup and cleanup mutex` |
| `D/env/env-{handle}.look` | `Workers and cloud` | `compute_maintenance` | `A connection that broke: the timer looks now` |
| `D/env/env-{handle}.owner` | `Workers and cloud` | `env_access` | `Local stdio lease ownership lock` |
| `D/env/env-{handle}.stop` | `Workers and cloud` | `env_access` | `A stop that met another operation of the lease` |
| `D/env/env-{handle}.work` | `Workers and cloud` | `compute_record` | `What the holder of a lease mutex does now` |
| `D/env/env-{handle}.{first\|cut}.lock` | `Workers and cloud` | `compute_record` | `Held by a command of the user while it waits for the lease timer. cut also ends a copy of the outputs` |
| `D/env/env-{handle}.{state\|rendezvous\|tunnel0-7}.lock` | `Workers and cloud` | `env_access` | `Short lease mutexes for logins` |
| `D/env/fault-program-error.json` | `Workers and cloud` | `compute_notify` | `Last notification program failure or timeout.` |
| `D/env/fault-scan-error.json` | `Workers and cloud` | `compute_notify` | `Failure of the latest notification scan.` |
| `D/env/fault-transitions.json` | `Workers and cloud` | `compute_notify` | `Faults announced by this profile's timer.` |
| `D/env/fault-{transitions\|delivery}.lock` | `Workers and cloud` | `compute_notify` | `Serialize fault observations and delivery across timer restarts.` |
| `D/env/history/{digest}.json` | `Sessions and reporting` | `compute_history` | `Private lease names, notes, assignments, resource observations and end reasons. Up to 5,000 rows.` |
| `D/env/last-look.json` | `Workers and cloud` | `compute_maintenance` | `Last timer pass and pre-gap grants for compute back` |
| `D/env/leases.json` | `Workers and cloud` | `env_access` | `Private handles, lifecycle, assignments and cleanup confirmations. D/env/released/{handle} holds a release receipt.` |
| `D/env/leases.json.lock` | `Workers and cloud` | `env_access` | `Lease lock before container lock` |
| `D/env/managed-usage/{digest}.json` | `Sessions and reporting` | `managed_usage` | `Completed standalone managed lease intervals, keyed by a digest.` |
| `D/env/{handle}.renewal-warning` | `Workers and cloud` | `lease_space` | `Empty. The PC had no space to record a renewal, and commands warn until the next one is stored.` |
| `D/env/{handle}.replacement-grant.lock` | `Workers and cloud` | `compute_replace_old` | `Serialize recovery grant decisions between the timer and handover.` |
| `D/env/{handle}.{renewal\|ended}.lock` | `Workers and cloud` | `compute_revive` | `A renewal that is being sent, and one look at an ended machine at a time.` |
| `D/events.jsonl, events.1, events.jsonl.lock, signin.*.stamp` | `Local changes` | `events` | `Two journal generations and their lock. events-fitness.jsonl and events-fitness.1 carry fitness notices. events-contract.jsonl and events-contract.1 record renewal contract changes and recoveries, with service.contract_*.stamp for duplicate suppression. events-route.jsonl and events-route.1 record route changes, revived leases and lease journal failures. machine.{unfit,fit}.stamp keep each of them from being written twice. signin.*.stamp and quota.estimate{80,95}.stamp suppress duplicate warnings.` |
| `D/exec-events-{UTC day}.jsonl or --log-dir` | `Sessions and reporting` | `exec_recorder` | `Daily events. Unpinned fallback directories only` |
| `D/fitness-outbox/{prepare.json,*.ready,sender.lock}` | `Local changes` | `fitness_delivery` | `Fitness notices between the lease list and their journal. A damaged one is dropped.` |
| `D/fleet/{name}/*.lock` | `Fleet` | `fleet` | `Submission and supervisor leases` |
| `D/fleet/{name}/state.json` | `Fleet` | `fleet` | `Private session, activity and watchdog state` |
| `D/fleet/{name}/stop` | `Fleet` | `fleet` | `Supervisor stop request` |
| `D/gateway-access.jsonl or --log-file` | `Managed gateway, remote plan and logs` | `cli gateway` | `Request ledger` |
| `D/gateway-child.log[.1 through .3]` | `Managed gateway, remote plan and logs` | `gateway` | `Rotating child output` |
| `D/gateway-exit.json` | `Managed gateway, remote plan and logs` | `gateway` | `Supervisor exit and retry record` |
| `D/gateway-listening.port` | `Local changes` | `gateway` | `Port of the supervised listener` |
| `D/gateway-release.json` | `Managed gateway, remote plan and logs` | `gateway` | `Release and start time of the last gateway on this home` |
| `D/gateway-restart.lock` | `Managed gateway, remote plan and logs` | `gateway_restart` | `Serialize graceful restart requests` |
| `D/gateway-run-{process}.activity` | `Managed gateway, remote plan and logs` | `gateway_share` | `Active account claims and last observed finishes before a pause or recovery` |
| `D/gateway-run-{process}.lock` | `Managed gateway, remote plan and logs` | `gateway_share` | `Shows that a gateway tracking account activity or Codex turns still runs` |
| `D/gateway-settings.good.json` | `Managed gateway, remote plan and logs` | `gateway` | `Checksummed settings for verified repair` |
| `D/gateway-settings.json` | `Managed gateway, remote plan and logs` | `gateway` | `Saved settings` |
| `D/gateway-shares.sqlite3` | `Managed gateway, remote plan and logs` | `gateway_share` | `Operator limits, recent visits, running turns and waiting order` |
| `D/gateway-update-{instance}.idle or .checking` | `Managed gateway, remote plan and logs` | `gateway` | `One-shot idle stop request and listener claim` |
| `D/gateway-update-{instance}[.draining]` | `Managed gateway, remote plan and logs` | `gateway` | `Queued replacement` |
| `D/gateway.lock` | `Managed gateway, remote plan and logs` | `gateway` | `Lifecycle serialization` |
| `D/gateway.owner` | `Managed gateway, remote plan and logs` | `gateway` | `Child lease` |
| `D/hedge-cleanup/*.json` | `Workers and cloud` | `hedge` | `Private archive receipts` |
| `D/hedge-refusals/{hash}` | `Gateway` | `hedge` | `An exact marker replays the refusal for seven days. Conversation markers suppress another race. Overflow records can return conversation_conflict when the original decision cannot be verified.` |
| `D/job-cursors.json` | `Workers and cloud` | `compute_job` | `Byte offsets for the last 200 job logs read on this PC. Concurrent readers update them under D/job-cursors.lock.` |
| `D/locks/{key}.lock` | `Sessions and reporting` | `sessions` | `Project serialization` |
| `D/logs/bridge.log` | `Diagnostics` | `rpc_log` | `Rotating diagnostic log` |
| `D/logs/bridge.log.lock` | `Diagnostics` | `rpc_log` | `Log rotation lock` |
| `D/machines/lease-ssh-config` | `Machines` | `machines` | `Owner-only SSH config of machines that are compute leases` |
| `D/machines/outcomes/{name-hash}-{turn}.json` | `Machines` | `machine_supervisor` | `Last typed refusal of a machine worker's turn` |
| `D/machines/supervisor{.json,.log,-start.log,.stop-*}` | `Machines` | `machine_supervisor` | `State with the secret of the local control channel, log and stop request` |
| `D/machines/tls/` | `Machines` | `remote_mcp` | `Private issuer and server key of the tunnel end` |
| `D/machines/workers/{name-hash}.json, {turn}.md` | `Machines` | `machine_workers` | `Records and collected answers of machine workers` |
| `D/machines/{machines.json,*.lock,wake-*}` | `Machines` | `machines` | `Registered Linux machines with the digest of each token, locks and wake requests` |
| `D/managed-container.json[.mutex]` | `Workers and cloud` | `container_lock` | `Slot and mutex` |
| `D/managed-token.txt` | `Managed gateway, remote plan and logs` | `gateway` | `Private provider credential` |
| `D/managed.json` | `Managed gateway, remote plan and logs` | `gateway` | `Active record` |
| `D/mcp-front/*.json` | `Setup and client` | `mcp_front` | `Tool listing for the next MCP session` |
| `D/model-aliases.json` | `Setup and client` | `model_aliases` | `Optional alias definitions` |
| `D/network-health.json` | `Gateway` | `network_health` | `Latest credential-free TCP/TLS sample` |
| `D/orbit_daily_limit.json` | `Setup and client` | `dot_limits` | `Per-account room outcomes and daily notices` |
| `D/orbit_daily_limit.json.lock` | `Setup and client` | `dot_limits` | `Serializes room outcome updates` |
| `D/podssh/active.json` | `Workers and cloud` | `podssh_pool` | `Process identities and lease bindings for cleanup` |
| `D/podssh/install.lock` | `Workers and cloud` | `podssh_package` | `Serialize installation and mux registry changes` |
| `D/podssh/missing.warned` | `Workers and cloud` | `podssh_login` | `Suppress repeated missing-client notices` |
| `D/podssh/purging.json` | `Workers and cloud` | `podssh_pool` | `Process moving the profile to its recovery folder` |
| `D/podssh/{generation}/` | `Workers and cloud` | `podssh_pool` | `Private mux state and temporary command results` |
| `D/podssh/{version-digest}/` | `Workers and cloud` | `podssh_package` | `Verified client and installation marker` |
| `D/pool-waits/{pid}-{port}.json` | `Managed gateway, remote plan and logs` | `limit_wait` | `Live process identity, number of waiting requests and earliest pool retry` |
| `D/pools/*/*.lock` | `Gateway` | `pool` | `Conversation, retry and probe locks` |
| `D/pools/*/*.wait` | `Gateway` | `replay` | `Since when an equal request waits for the one that owns its key` |
| `D/pools/*/affinity.sqlite3*` | `Gateway` | `affinity` | `Private routing state and journals. Codex routes use the codex subdirectory.` |
| `D/pricing-cache.json` | `Sessions and reporting` | `pricing` | `Fetched pricing` |
| `D/pricing.json` | `Sessions and reporting` | `pricing` | `Pricing override` |
| `D/quota-preflight.json` | `Sessions and reporting` | `quota_cache` | `Quota cache` |
| `D/quota-{quota,gateway}.json[.lock]` | `Sessions and reporting` | `dot_limits` | `Estimated usage warnings already delivered this window, per output.` |
| `D/recovery-live.json` | `Managed gateway, remote plan and logs` | `recovery` | `Local activity sample for recovery status` |
| `D/recovery-live.lock` | `Managed gateway, remote plan and logs` | `recovery` | `Serializes activity samples` |
| `D/refresh-last.json` | `Setup and client` | `auth` | `Refresh report` |
| `D/refresh-open.json` | `Setup and client` | `auth` | `Last started renewal` |
| `D/remote-mcp-{port}-{target-hash}.tls/prepare.lock` | `Managed gateway, remote plan and logs` | `remote_mcp` | `Serialize relay preparation` |
| `D/remote-mcp-{port}-{target-hash}.tls/{ca.pem,server.pem,server.key,relay.py}` | `Managed gateway, remote plan and logs` | `remote_mcp` | `Per-target TLS relay and private server key` |
| `D/remote-mcp-{port}-{target-hash}.token[.lock]` | `Managed gateway, remote plan and logs` | `remote_mcp` | `Prepared private local file and lock` |
| `D/replay/*` | `Setup and client` | `replay` | `Private turn receipts and locks. detached/ indexes disconnected turns. *.index.lock protects index changes.` |
| `D/reservation-looks.json` | `Workers and cloud` | `reservations` | `When compute list or doctor last asked the service about a reservation whose owner is gone.` |
| `D/restart-{generation}` | `Managed gateway, remote plan and logs` | `gateway_restart` | `Request to replace this serving generation` |
| `D/restart-{port}.json` | `Managed gateway, remote plan and logs` | `gateway_restart` | `Port, supervisor identity and current serving generation` |
| `D/room-abandoned.json` | `Sessions and reporting` | `delegate` | `Abandoned turn state` |
| `D/room-abandoned.lock` | `Sessions and reporting` | `delegate` | `Serializes abandoned turn updates` |
| `D/room-replies/{digest}.json` | `Sessions and reporting` | `delegate` | `Per-key dispatch intent, post and reply digests, refusal` |
| `D/room-turn-{digest}.lock` | `Sessions and reporting` | `delegate` | `Per-room admission lock` |
| `D/room-turn.lock` | `Sessions and reporting` | `delegate` | `Room turn lock` |
| `D/saves/{handle}/ or DIR` | `Workers and cloud` | `compute_save` | `Keep the whole directory. manifest.json selects the latest snapshot. restore.sh uses objects/ and recipes/{snapshot}/{manifest.json,steps,files.tar}.` |
| `D/serve-{port}.json` | `Managed gateway, remote plan and logs` | `gateway` | `Process ID of a running serve command` |
| `D/sessions.json` | `Sessions and reporting` | `sessions` | `Project sessions` |
| `D/sessions.lock` | `Sessions and reporting` | `sessions` | `Registry lock` |
| `D/setup-cloud.json` | `Setup and client` | `install_mcp` | `Cloud setup stamp` |
| `D/setup-cloud.lock` | `Setup and client` | `install_mcp` | `Background setup serialization` |
| `D/setup.lock` | `Setup and client` | `install_mcp` | `Configuration updates` |
| `D/specs/{name}.toml` | `Workers and cloud` | `compute_spec` | `Named machine file for compute up and apply.` |
| `D/stop-{instance}` | `Managed gateway, remote plan and logs` | `gateway` | `Stop signal` |
| `D/tailnet/known_hosts_{node-sha}` | `Tailnet` | `tailnet_worker` | `Host key pin. Node status lives in the worker registry` |
| `D/tailnet/left/{handle}.json` | `Tailnet` | `direct_tailnet` | `A node that tailnet reap still has to delete` |
| `D/tailnet/locks/{hash}.lock` | `Tailnet` | `tailnet_worker` | `Membership lock` |
| `D/tunnel/auth.json` | `Workers and cloud` | `compute_platform` | `Access key for tunnels of the platform route` |
| `D/tunnel/program.json` | `Workers and cloud` | `compute_platform` | `The client program that was new enough` |
| `D/upstream-last.json` | `Setup and client` | `upstream` | `Failure summary` |
| `D/usage-index-claude.json` | `Sessions and reporting` | `usage_sources usage_report` | `Claude index` |
| `D/usage-index.json` | `Sessions and reporting` | `usage_sources usage_report` | `Codex rollout index` |
| `D/wire.json or DOT_BRIDGE_WIRE_FILE` | `Setup and client` | `wire` | `Wire overrides` |
| `D/worker-model-health.json` | `Setup and client` | `model_health` | `Recent per-account Dot model outcomes and catalog` |
| `D/worker-model-health.json.lock` | `Setup and client` | `model_health` | `Serializes model observation updates` |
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
| `D/{lock}.queue/{register.lock\|number.ticket}` | `Workers and cloud` | `compute_repeat` | `The line of those who wait for a publication lock. Each waiter keeps its ticket locked` |
| `DIR/{.save.lock,.lease-HANDLE,.includes-credentials}` | `Workers and cloud` | `compute_save` | `Save lock, lease identity (formerly .lease) and persistent credential opt-in marker.` |
| `Desktop or Programs/ChatGPT Profiles/ChatGPT (NAME).lnk` | `Profile` | `PS` | `Per-profile shortcuts` |
| `F/bootstrap.{lock,out,tmp,rc,pid}` | `Worker installation` | `cloud_worker_env` | `Installer lock, output, temporary and final receipts, legacy process ID` |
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
| `J/AGENTS.md or J/AGENTS-*.md` | `Worker installation` | `userland.sh` | `Fallback guide when workspace paths conflict. Check setup.instructions_path` |
| `J/installed/{tool}` | `Worker installation` | `userland.sh` | `Installed version marks` |
| `J/pins.tsv` | `Worker installation` | `userland.sh` | `Local pin data` |
| `J/tailbridge.pin` | `Worker installation` | `userland.sh` | `Actual pin` |
| `L/cg_profile.ps1 and L/cg_profile.cmd` | `Profile` | `PS` | `Installed launcher and companion` |
| `L/cg_profile.ps1.previous` | `Profile` | `PS` | `Previous launcher` |
| `L/dot_bridge{,.cmd,.ps1}` | `Setup and client` | `install_mcp` | `Bridge shims` |
| `L/dot_executor{,.cmd,.ps1}` | `Setup and client` | `install_mcp` | `Recorder shims` |
| `OUT/.last-NAME.md.*.tmp` | `Fleet` | `fleet` | `Staged report for one Codex attempt` |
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
| `W/.config/dot-bridge-cloud-worker/env.sh` | `Worker installation` | `pre-C8 userland.sh (legacy)` | `Shell settings in snapshots baked before C8; still sourced by their startup hooks, never written or deleted by this version` |
| `W/.config/systemd/user/cloud-agent-{id}.service` | `Tailnet` | `session-start.sh tailnet_worker` | `Unit that starts ~/.dtn/bridge.sh, with its link in default.target.wants` |
| `W/.dtn-k/{key,install.log,up.log,id-helper}` | `Tailnet` | `tailnet_worker` | `Private ephemeral join state` |
| `W/.dtn-tailbridge[.part.*]` | `Tailnet` | `tailnet_worker, userland.sh` | `Verified helper` |
| `W/.dtn/{bridge.sh,environment.sh,ssh-user-bin/id}` | `Tailnet` | `session-start.sh tailnet_worker` | `Rootless node and compatibility helpers` |
| `W/.local/share/dot-bridge-cloud-worker/env.sh` | `Worker installation` | `userland.sh` | `Shell settings` |
| `W/.local/share/dot-bridge-cloud-worker/isolate.sh` | `Worker installation` | `userland.sh` | `Runs tools with their config, caches and data outside the platform's dot directories` |
| `W/.local/share/tailscale/tailscaled.log.conf` | `Tailnet` | `session-start.sh tailnet_worker` | `Log identity of the tailscaled in ~/.dtn` |
| `W/.local/state/dot-bridge-cloud-worker/replaced/{file}` | `Worker installation` | `compute repair` | `Changed programs that a repair replaced` |
| `W/.local/state/dot-bridge-cloud-worker/{xdg,leases/HANDLE/xdg}` | `Worker installation` | `userland.sh, compute-manifest.py, compute admission` | `Isolated tool state for the bake and for each lease's version checks` |
| `W/.local/{bin,opt}/ and W/.cargo/bin` | `Worker installation` | `userland.sh` | `Installed tools and links` |
| `W/.local/{share,state}/dot-bridge-cloud-worker/compute-manifest.json` | `Worker installation` | `compute-manifest.py` | `Attested record of the bake and its copy for compute repair` |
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
| `uv/.dot-bridge-active` | `Install` | `upgrade_install` | `Current Windows bootstrap generation` |
| `uv/.dot-bridge-install-*/` | `Install` | `upgrade_install` | `Generation of an earlier installer. Moved when no program uses it.` |
| `uv/.dot-bridge-rollback/` | `Install` | `upgrade_install` | `Transaction of an earlier installer. The next install finishes it.` |
| `uv/.dot-bridge-store` | `Install` | `upgrade_install` | `Path of the Windows bootstrap generations` |
| `uv/dot-bridge/.bridge-first-publication.lock` | `Install` | `updater` | `Serialize the replacement of the first installation after an update` |
| `uv/dot-bridge/.bridge-first/` | `Install` | `posix_install` | `First installation on Linux and macOS: its generations, the selected commands, readers and installer-pending.json` |
| `uv/dot-bridge/.bridge-versions/` | `Install` | `updater` | `Verified release directories, selection and interrupted-update recovery` |
| `{Claude config}.bridge.lock` | `Setup and client` | `hosts` | `Installer lock` |
| `{Claude config}.dot_bridge-install.json` | `Setup and client` | `hosts` | `Installer record` |
| `{H,A}/.dot_bridge/backups/skill-link-*` | `Setup and client` | `hosts` | `Detached directory link under the chosen host root` |
| `{changed file}.dot_bridge-backup-{UTC}[-N]` | `Setup and client` | `install_mcp hosts` | `Configuration, catalog, hint or skill backup` |
| `{cwd}/.claude/settings.json` | `Setup and client` | `claude` | `Claude project settings` |
| `{cwd}/.claude/settings.local.json` | `Setup and client` | `claude` | `Claude local settings` |
| `{cwd}/.mcp.json` | `Setup and client` | `hosts` | `Claude project config` |
| `{data-home}/dot-bridge/tools/codex.lock` | `Install` | `post_install` | `Lock the private Unix CLI for replacement or removal. Use XDG_DATA_HOME or ~/.local/share.` |
| `{data}/SKILL.md` | `Install` | `distribution` | `Packaged delegation skill` |
| `{data}/cg_profile.ps1` | `Install` | `distribution` | `Packaged profile script` |
| `{data}/cloud_worker/` | `Install` | `distribution` | `Worker payload` |
| `{data}/skills/{name}/SKILL.md` | `Install` | `distribution` | `Package skill sources` |
| `{desktop-dir}/claude_desktop_config.json` | `Setup and client` | `hosts` | `Claude Desktop Chat` |
| `{dest-parent}/.dot-bridge-copy-{hash}/{lock,data}` | `Workers and cloud` | `copy_files` | `Destination lock and resumable file data for compute copy` |
| `{dir}/.{leaf}.{id}.tmp or {icon}.{id}.tmp` | `Profile` | `PS` | `Same-directory staged writes` |
| `{dir}/.{leaf}.{unique}.tmp` | `Setup and client` | `fileio backend` | `Atomic updates and staged downloads` |
| `{exec log dir}/exec-control.json` | `Sessions and reporting` | `exec_proxy` | `WebSocket control discovery, private` |
| `{install}/AppxManifest.xml and app/resources/*.ico` | `Profile` | `PS` | `MSIX discovery and icon input` |
| `{local-parent}/.{dest}.{unique}.dot_bridge-partial` | `Workers and cloud` | `env_access` | `Pull scratch` |
| `{remote-home}/.cache/dot-bridge/podnet-{sha256}` | `Workers and cloud` | `relay_copy` | `The relay program for compute copy between two machines. You can delete it, and the next copy downloads it again` |
| `{remote-home}/.cache/dot-bridge/replace-{id}/*.tar` | `Workers and cloud` | `compute_replace_work and replace_left` | `Workspace transfers use {digest}.tar and {digest}.receipt. A temporary .incoming receipt identifies unfinished extraction by directory and inode. Optional left.tar holds selected files outside the workspace.` |
| `{remote-home}/.local/state/dot-bridge-group/` | `Workers and cloud` | `group_door` | `Group keys, members, podnet and relay pairing. ssh-files records the original SSH paths and managed include line.` |
| `{remote-home}/.local/state/dot-bridge-shares/` | `Workers and cloud` | `share_door` | `On a shared lease: keys, ends and connections of its receivers` |
| `{remote-home}/.ssh/dot-bridge-group.conf` | `Workers and cloud` | `group_door` | `On a lease in a group: the names of the others for ssh, scp and rsync` |
| `{remote-parent}/.dot_bridge-partial.*` | `Workers and cloud` | `env_access` | `Push/write staging` |
| `{settings}.dot-bridge.lock` | `Setup and client` | `claude` | `Serialize writes to one Claude settings file` |
| `{target-parent}/.workspace-* or .dot-bridge-*` | `Workers and cloud` | `workspace result_files` | `Workspace or result staging` |
| `{task root}/{root,run}/` | `Sessions and reporting` | `workspace_exec` | `Podman storage under ~/.local/share/dot-tasks by default` |
| `~/.agents/skills/{name}/SKILL.md` | `Install` | `documentation` | `Shared user skills` |
| `~/.cache/dot_bridge-acceptance/run-*` | `Managed gateway, remote plan and logs` | `acceptance` | `Disposable probe directory` |
| `~/.cg_profiles.json` | `Profile` | `PS profiles` | `Registry. ConfigPath / --config or CG_PROFILES_CONFIG override` |
| `~/.claude.json or {explicit config dir}/.claude.json` | `Setup and client` | `hosts` | `Claude Code config. Also probe ~/claude-profiles/*/.claude (hosts:294)` |
| `~/.config/dot_bridge/control-relay` | `Tailnet` | `tailnet_worker` | `Relay fallback` |
| `~/.dot-bridge-proxy.sh` | `Workers and cloud` | `env_access` | `Guest shell proxy setup` |
| `~/.dot_bridge/accounts/dot_worker_limit.json` | `Setup and client` | `dot_limits` | `Worker evidence and probe reservations shared by profile homes, keyed by account and user digest` |
| `~/.dot_bridge/accounts/dot_worker_limit.json.lock` | `Setup and client` | `dot_limits` | `Serializes per-user worker evidence and probe reservations` |
| `~/.dot_bridge/compute/{account}/draft.lock` | `Workers and cloud` | `container_lock` | `Owned draft selection lock` |
| `~/.dot_bridge/compute/{account}/fork-{hash}.lock` | `Workers and cloud` | `worker_plane` | `Per-source lock shared by the bridge host's OS user across profiles for this workspace` |
| `~/.dot_bridge/compute/{account}/made-configurations/{hash}` | `Workers and cloud` | `cloud_worker_env` | `Record that this computer made a configuration. Only such a one is updated or deleted` |
| `~/.dot_bridge/compute/{account}/service-contract.json[.lock]` | `Workers and cloud` | `service_drift` | `Read-only probe budget, pending observations and confirmed renewal contract changes` |
| `~/.dot_bridge/compute/{account}/start-{hash}.lock` | `Workers and cloud` | `compute_configurations` | `Reserve a configuration by name from publication through the first start` |
| `~/.dot_bridge/compute/{account}/{slot}/cloud-cooldown.json` | `Workers and cloud` | `container_lock` | `Per-account fork and per-configuration draft slots, mutexes and cooldowns` |
| `~/.dot_bridge/compute/{account}/{slot}/managed-container.json[.mutex]` | `Workers and cloud` | `container_lock` | `Per-account fork and per-configuration draft slots and mutexes` |
| `~/.dot_bridge/machine/{pc}-{name}/ on the machine` | `Machines` | `machine_agent` | `Client and tunnel files. bin/install.lock protects .installing and the switch from .next to current. Workers have submission.lock and per-turn stop.json receipts. tools/ holds the commands of a lead, disk the id of this disk. A worker has worker.json (name, starter), a turn refusal.json (typed refusal of the gateway), and a lead crew.json (what it started).` |
| `~/.dot_bridge/registries/*.root` | `Workers` | `worker_plane` | `Locates local worker registries for physical thread ownership checks` |
| `~/.dot_bridge/registries/publication.lock` | `Workers` | `worker_plane` | `Serializes fork publication and archive claims across profile homes` |
| `~/.dot_bridge/settings/*.lock` | `Setup and client` | `fileio` | `One writer for each client settings file, also when links lead to it` |
| `~/.dot_bridge/uploads/*.lock` | `Workers and cloud` | `upload_slots` | `One place each among the uploads that all programs of this user run at once` |
| `~/.local/share/dot-bridge/tools/codex` | `Install` | `runtime_env` | `Private Unix CLI` |
| `~/.local/state/dot-bridge/jobs/{name}/ on the lease` | `Workers and cloud` | `job_remote` | `A job of compute job: job.json has the command and its processes, end.json the exit code, log-* the output.` |
| `~/.local/state/dot_bridge/autostart/` | `Profile` | `user_scheduler` | `Each task keeps its registration in receipt.json and records persistent launcher failures in failures.json. On Windows, last-log.json records the last failure digest and log time.` |
| `~/dot-bridge-shares/{receiver}/` | `Workers and cloud` | `share_folder` | `ssh_config, known_hosts, key and README.md for a receiver of compute share` |

Check refusals in `~/.dot_bridge/accounts/codex_limit.json`. See `codex_checks.json` beside it for usage check times and evidence of an early reset. Both writers use `codex_limit.json.lock`. Look in `D/pools/*/codex/` for routing records.

On Windows, `uv/.dot-bridge-update.lock` prevents simultaneous installations. Another installer can hold it. Then wait for that run to finish. Retry after that.

## Failure reference

HTTP 410 `reader_timeout` means the gateway stopped a turn. That turn had no reader for five minutes. Send a new message in the same conversation. Do not retry that request.

A keyed gateway request can end with `stream_lost`. Then repeat the original request. Keep its identity and full history. For `invalid_binding`, check the original result and `dot_bridge replay status` before sending more.

Follow the turn-specific `next_call` before generic advice. Check admission before repeating an upload.

| Code | Source | Recovery |
| --- | --- | --- |
| `account_restricted` | `agent_spec` | `Check plan, subscription and regional eligibility.` |
| `admission_denied` | `asb` | `Verify the selected profile and its permissions.` |
| `admission_refused` | `agent_spec` | `The server refused to start the turn. Check worker_list before retrying.` |
| `admission_rejected` | `asb` | `Inspect the redacted cause and operation status before retrying.` |
| `admission_unknown` | `asb` | `Inspect the redacted cause and operation status before retrying.` |
| `another_run` | `compute` | `The original run was removed or replaced. Find the retained names with dot_bridge compute job list LEASE.` |
| `artifacts_not_negotiated` | `responses` | `Set x-dot-bridge-artifacts to references for Chat.` |
| `asb_rpc_error` | `agent_spec` | `The worker service returned an error. For submission=unknown, follow next_call once. Do not resend unconfirmed work. For a started turn, call worker_wait. After rejection, check request_key_reusable before retrying.` |
| `auth_error` | `agent_spec` | `Authentication failed. Run dot_bridge doctor and sign in again.` |
| `backend_error` | `agent_spec` | `The Dot backend returned an error. For submission=unknown, follow next_call once. Do not resend unconfirmed work. For a started turn, call worker_wait. After rejection, check request_key_reusable before retrying.` |
| `batch_aborted` | `agent_spec` | `A sibling could not start. Check member_actions with worker_result on the batch.` |
| `batch_failed` | `agent_spec` | `Every assignment failed. Causes differ. Inspect failed_members. Follow next_call.` |
| `bridge_error` | `errors` | `Inspect the redacted cause and operation status before retrying.` |
| `busy` | `agent_spec` | `A worker slot, follow-up queue or file transfer is busy. Follow next_call or check worker_list before retrying.` |
| `cancelled` | `agent_spec` | `The turn stopped before completion. Call worker_list to check for pending work.` |
| `catalog_busy` | `catalog` | `Respect any retry delay. Repeat the same request when the model catalog is available.` |
| `cleanup_pending` | `agent_spec` | `Cleanup or a close receipt remains unconfirmed. Follow retry_advice. Retry worker_close or use env gc for standalone leases.` |
| `client_disconnected` | `provider_bridge` | `Inspect worker status before starting another turn.` |
| `closed` | `agent_spec` | `This MCP session is shutting down.` |
| `closed_generation` | `agent_spec` | `This worker closed. You cannot reuse a closed worker's key for seven days. This applies to request_key under the same spawn name. Check key_expires_at when present. Call worker_spawn with a fresh request_key.` |
| `cloud_env_busy` | `agent_spec` | `The requested fork or draft slot is busy or cooling down. Check worker_list and dot_bridge doctor. Close an idle worker with worker_close or follow the recovery advice. Wait retry_after_s seconds before retrying.` |
| `cloud_env_config_error` | `agent_spec` | `Run the command in the message, such as dot_bridge env gc --recheck ID for an open lease. Without one, run dot_bridge configuration verify.` |
| `cloud_env_connecting` | `agent_spec` | `The cloud environment is connecting. Wait retry_after_s seconds before retrying.` |
| `cloud_env_expired` | `agent_spec` | `The lease ended or is unavailable to this caller. Check env status from the owner process. Start a new lease with env start.` |
| `cloud_env_offline` | `agent_spec errors` | `Inspect the redacted cause and operation status before retrying.` |
| `codex_credits_disabled` | `agent_spec` | `backend=codex spends Codex credits, which this server does not allow. Use backend=dots (Dot credits). To allow Codex credits: start the MCP server with --allow-codex-credits (for example dot_bridge mcp --tool-set workers --allow-codex-credits), then restart the host. The install-mcp command does not accept this flag.` |
| `command_outcome_unknown` | `compute` | `The command may have run. Check lease status and verify the result before repeating it.` |
| `command_too_long` | `cloud_env compute_admission` | `Send long data as a file, for example with dot_bridge env push.` |
| `completion_mismatch` | `agent_spec` | `The completion does not match this worker and turn. Check worker_wait.` |
| `compute_slot_held` | `compute_configurations` | `Use another configuration or wait for the current holder to finish.` |
| `confirmation_required` | `compute` | `Review replacement exclusions before authorizing the handover with --yes.` |
| `conflict` | `errors` | `The request conflicts with the current state. Check the resource's status.` |
| `connection_gone` | `exec_proxy` | `Check the session and recover pending results before reconnecting.` |
| `context_window_too_large` | `agent_spec` | `The context_window exceeds the model limit. Call bridge_capabilities with refresh=true for model bounds.` |
| `context_window_too_small` | `agent_spec` | `That context_window leaves no room above the worker's preamble. Use at least 56000.` |
| `conversation_conflict` | `provider_bridge replay` | `Conversation or delivery evidence conflicts. Check the prior result and replay status before resending.` |
| `cyber_policy` | `agent_spec` | `The service declined this request under its rules. You can ask for help with a different task.` |
| `delegation_error` | `errors` | `Inspect the redacted cause and operation status before retrying.` |
| `destructive_tool_disabled` | `agent_spec` | `This server blocks mutations. Ask the operator to enable the required tools.` |
| `disabled` | `worker_plane` | `Inspect the redacted cause and operation status before retrying.` |
| `discovery_failed` | `worker_plane` | `Inspect the redacted cause and operation status before retrying.` |
| `dot_worker_limit` | `agent_spec` | `Check quota.limits.worker for reset_at and retry_after. Without a reset clock, wait for the probe delay. Use force=true to try once despite a recorded refusal.` |
| `dots_declined` | `agent_spec` | `The room refused the request. Call worker_list. Retry only members proven unsubmitted.` |
| `dots_incomplete` | `agent_spec` | `The room report is incomplete. Call worker_list for the existing job. Keep completed answers with worker_result. Retry only members proven unsubmitted.` |
| `dots_room_changed` | `agent_spec` | `Room changed. Call worker_list. Keep answers. Retry only proven unsubmitted members.` |
| `dots_unconfirmed` | `agent_spec` | `The room did not confirm the request. Call worker_list. Retry only members proven unsubmitted.` |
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
| `environment_not_ready` | `env_access mcp_stdio` | `The lease cannot run commands yet. Check env status in the owning session.` |
| `environment_unsupported` | `agent_spec` | `That environment is not available to workers. Use environment=managed or none.` |
| `environment_unverified` | `agent_spec` | `The bridge could not verify the cloud environment's identity or receipt, so it did not use it. Run dot_bridge configuration verify. Check pending items after dot_bridge env gc.` |
| `error` | `delegate` | `Inspect the redacted cause and operation status before retrying.` |
| `exchange_recovery_unverified` | `compute` | `Use a guest started with the current kit.` |
| `exec_control_error` | `exec_proxy` | `Inspect the redacted cause and operation status before retrying.` |
| `exec_control_missing_target` | `exec_proxy` | `Correct the input or enable the required server feature.` |
| `exec_control_unknown_method` | `exec_proxy` | `Inspect the redacted cause and operation status before retrying.` |
| `execution_deadline` | `agent_spec` | `The worker reached its deadline. Call worker_result to check for a draft.` |
| `exit_code_missing` | `env_access tailnet_worker` | `Correct the input or enable the required server feature.` |
| `expired` | `delegate` | `Inspect the redacted cause and operation status before retrying.` |
| `failed` | `sessions` | `Inspect the redacted cause and operation status before retrying.` |
| `file_auth_required` | `artifacts` | `Authenticate before using files.` |
| `file_digest_mismatch` | `agent_spec` | `Output missing or SHA-256 differs. Check expected_sha256 before repeating extraction.` |
| `file_not_found` | `artifacts` | `Upload the file again in the same scope.` |
| `file_output_disabled` | `agent_spec` | `save_to and export_artifacts require serve --mcp-result-root DIR. Use extract_files for client-side files.` |
| `file_purpose` | `artifacts` | `Use user_data or vision for images.` |
| `file_store_full` | `artifacts` | `Delete unused files or wait for expiry.` |
| `file_tools_disabled` | `agent_spec` | `This server moves no files. Start it without --disable-file-tools. A gateway needs --allowed-file-root DIR.` |
| `file_type_mismatch` | `agent_spec` | `The bytes do not match the file extension. Call worker_send to request the correct file in a base64 FILE block.` |
| `forbidden` | `agent_spec` | `Access denied by the service. Check that this member may use the Dot, project or file named in the call.` |
| `forbidden_host` | `http_server` | `Check the configured host allowlist and request authority.` |
| `forbidden_origin` | `http_server` | `Use an authorized native client for the loopback endpoint.` |
| `gateway_busy` | `gateway` | `Run dot_bridge gateway status. If a pool home has no sign-in or listener, repeat its original serve command.` |
| `gateway_port_in_use` | `gateway` | `Run dot_bridge gateway status and stop the other instance.` |
| `gateway_record_invalid` | `gateway` | `Check ownership and the managed record before repair.` |
| `gateway_running` | `gateway` | `Check the lease and active requests before changing gateway settings.` |
| `gateway_settings_changed` | `gateway` | `Compare saved and effective settings before a conditional stop.` |
| `gateway_share_limit` | `gateway_share` | `Continue an existing conversation or retry a new one after Retry-After.` |
| `gateway_start_failed` | `gateway` | `Read the managed child log. Verify the configured port is free.` |
| `gateway_stop_timeout` | `gateway` | `Check the managed PID and active requests before another stop.` |
| `gateway_unhealthy` | `gateway` | `The gateway failed verification. Check the selected port, ownership and recent child log.` |
| `generation_mismatch` | `agent_spec` | `The expected_generation_id ended or was replaced. Check worker_list before new work.` |
| `history_temporarily_unavailable` | `agent_spec` | `The pinned history is being recovered. Retry the same generation and turn.` |
| `image_generation_failed` | `result_recovery` | `Verify inline bytes and file scope. Try a client tool or managed render.` |
| `incomplete` | `http_server` | `Inspect the redacted cause and operation status before retrying.` |
| `incomplete_body` | `http_server` | `Inspect the redacted cause and operation status before retrying.` |
| `inherited_history` | `worker_plane` | `Discard the fork. Check the seed source and its inherited turns.` |
| `input_file_refused` | `agent_spec` | `Check the root, paths, media format and input limits.` |
| `input_root_ambiguous` | `agent_spec` | `Use the original absolute input path to select the retained attachment.` |
| `input_upload_failed` | `agent_spec` | `Check the upload phase and next_call. Retry a rejected follow-up only when the receipt permits it. Never resend an admitted turn.` |
| `inputs_not_ready` | `agent_spec` | `File staging has not finished. inputs_ready covers file staging only. It can be true before startup when you send no files. Before execution, check worker_list. Wait for exec_ready=true and inputs_ready=true.` |
| `instructions_not_delivered` | `agent_spec` | `The bridge could not encode developer instructions. Check the message wire map.` |
| `instructions_unconfirmed` | `agent_spec` | `Developer instruction delivery is unconfirmed. For submission=unknown, follow next_call once. Do not resend unconfirmed work. For a started turn, call worker_wait. After rejection, check request_key_reusable before retrying.` |
| `insufficient_quota` | `http_server` | `Check pending work and retry only after the indicated delay.` |
| `internal_error` | `delegate` | `Inspect the redacted cause and operation status before retrying.` |
| `interrupted` | `agent_spec` | `The worker lost contact. Call worker_list to reconcile the existing turn before repeating work.` |
| `invalid_argument` | `asb` | `Correct the input or enable the required server feature.` |
| `invalid_bearer_token` | `http_server` | `Check the authentication headers. If the gateway rejected the token, ask its operator for your current client token.` |
| `invalid_binding` | `provider_bridge replay` | `The binding or turn receipt is invalid. Verify the original result before retrying.` |
| `invalid_command` | `compute` | `Put the program and its arguments after --.` |
| `invalid_compressed_body` | `http_server` | `Correct the input or enable the required server feature.` |
| `invalid_file_upload` | `artifacts` | `Check multipart fields and file size.` |
| `invalid_json` | `http_server` | `Correct the input or enable the required server feature.` |
| `invalid_media` | `agent_spec` | `The media is invalid. Check the indicated field, base64 encoding and MIME type.` |
| `invalid_name` | `compute` | `Start with an ASCII letter or digit. Use up to 48 ASCII letters, digits, hyphens or underscores. For retained runs, use the name from compute job list.` |
| `invalid_read_only_mode` | `exec_recorder` | `Correct the input or enable the required server feature.` |
| `invalid_registry` | `agent_spec` | `A local record or backup is invalid. Preserve the files and restore a verified copy before retrying.` |
| `invalid_request_error` | `http_server` | `Correct the input or enable the required server feature.` |
| `invalid_response` | `agent_spec` | `The reply was malformed or the inventory exceeded the page limit. Repeat the read. Run dot_bridge doctor if the limit persists.` |
| `invalid_tool_call` | `room_protocol` | `Check nonce, names, arguments, schema and batch size.` |
| `job_failed` | `compute` | `The machine returned an invalid job reply. Run dot_bridge compute status LEASE.` |
| `job_refused` | `compute` | `The machine refused the request without a specific code. Check the recorded jobs with dot_bridge compute job list LEASE.` |
| `job_runs` | `compute` | `Stop the job that runs, or start the new one under another name.` |
| `lease_busy` | `compute` | `Check the reported holder or timer and retry when idle.` |
| `lease_closing` | `compute` | `Check the lease with dot_bridge compute status HANDLE.` |
| `lease_inspection_active` | `compute` | `Wait for the open retirement inspection to finish.` |
| `lease_writer_active` | `compute` | `Retry retirement after the local operation finishes.` |
| `length_required` | `http_server` | `Send a Content-Length for the complete JSON request.` |
| `local_io` | `env_access` | `Inspect the redacted cause and operation status before retrying.` |
| `lookup_failed` | `capability_cache` | `Inspect the redacted cause and operation status before retrying.` |
| `machine_busy` | `agent_spec` | `Workers still run on the machine. Close them before you remove it.` |
| `machine_client_missing` | `agent_spec` | `The coding client or its companion codex-code-mode-host is missing on the machine. Run dot_bridge machine check NAME --install-client.` |
| `machine_not_ready` | `agent_spec` | `Something on the PC or the machine prevents the start. Nothing ran. Run dot_bridge machine check NAME.` |
| `machine_tunnel_down` | `agent_spec` | `The machine cannot reach the gateway on the PC. Nothing ran. The tunnel reconnects by itself. Run dot_bridge machine check NAME if it stays down.` |
| `machine_unknown` | `agent_spec` | `This PC registered no machine with that name. Run dot_bridge machine list or machine add.` |
| `machine_unreachable` | `agent_spec` | `The machine does not answer over SSH. Its running work goes on. Call worker_wait again or run dot_bridge machine check NAME.` |
| `media_busy` | `media` | `Wait for a free decoder and retry.` |
| `media_timeout` | `media` | `Check encoding and format or convert the attachment locally.` |
| `media_too_large` | `agent_spec` | `The media exceeds a limit. Reduce file size, pixels or duration.` |
| `media_unavailable` | `media` | `Check encoding and format or convert the attachment locally.` |
| `media_url_refused` | `media` | `Use inline data or a file reference.` |
| `method_not_allowed` | `http_server` | `Read the Allow header and select a supported HTTP method.` |
| `missing_bearer_token` | `http_server` | `Configure your client to send its gateway token.` |
| `missing_host` | `http_server` | `Correct the input or enable the required server feature.` |
| `model_not_found` | `catalog http_server` | `The selected route cannot resolve this model. Check the profile catalog and aliases.` |
| `model_unavailable` | `agent_spec` | `Dot refused this model for the account. Choose another model in bridge_capabilities. refused_since and age_s remain visible for one hour after the latest refusal. A successful turn on that model clears the observation.` |
| `name_in_use` | `agent_spec` | `That name is taken. Pick another name for worker_spawn. For recovery, call worker_adopt on the parent after its owner exits.` |
| `network_isolation_unsupported` | `agent_spec` | `The offline config could not be verified. The worker did not start.` |
| `newer_turn_pending` | `agent_spec` | `Older servers refused exports while work was pending. Wait or pin a completed turn.` |
| `no_aeon_id` | `worker_plane` | `Inspect the redacted cause and operation status before retrying.` |
| `no_source` | `worker_plane` | `Check available fork sources and the selected seed policy.` |
| `no_such_folder` | `compute` | `Make the folder on the lease, or choose another --dir.` |
| `no_such_job` | `compute` | `Look at the names with compute job list LEASE.` |
| `not_found` | `worker_plane errors` | `The backend has no such resource or route. Run dot_bridge doctor.` |
| `not_implemented` | `worker_plane` | `Inspect the redacted cause and operation status before retrying.` |
| `not_in_this_version` | `compute` | `Follow the numbered steps in the message.` |
| `not_owner` | `agent_spec` | `The worker or its owner changed. Check worker_list. After the owner exits, call worker_adopt.` |
| `not_started` | `compute` | `Check the executable, its working directory and free space for the job record.` |
| `not_submitted` | `agent_spec` | `Recovery found no submission or a verified rejection. Follow next_call. Reuse the original key only if request_key_reusable is true.` |
| `older_release` | `gateway` | `Start the newer release, or add --allow-older-release once to go back on purpose.` |
| `orbit_daily_limit` | `agent_spec` | `Dot reached its daily limit. Check bridge_capabilities before retrying.` |
| `out_of_credits` | `agent_spec` | `Codex credits are exhausted until reset_at. Use backend=dots (Dot credits).` |
| `out_of_workspace_credits` | `agent_spec` | `Members share the workspace's Codex credits. Add credits or use Dot credits.` |
| `outputs_incomplete` | `agent_spec` | `Check missing_outputs. Follow next_call to repair text blocks or recover managed files before close.` |
| `partial_failure` | `agent_spec` | `Some assignments failed. Inspect failed_members. For partial exports, call worker_result with allow_partial=true.` |
| `payload_too_large` | `http_server` | `Reduce the encoded and decoded body sizes before retrying.` |
| `pc_ambiguous` | `cloud_env` | `Inspect the redacted cause and operation status before retrying.` |
| `pc_root_refused` | `cloud_env` | `Inspect the redacted cause and operation status before retrying.` |
| `pc_root_required` | `cloud_env` | `Correct the input or enable the required server feature.` |
| `pool_limited` | `pool` | `Retry after the indicated delay.` |
| `pool_replay_required` | `pool` | `Send the full history and portable media without previous_response_id.` |
| `pool_unavailable` | `pool` | `Check member capacity and retry after the indicated delay.` |
| `pool_uncertain` | `pool` | `Retry the same request. The gateway ends this state by itself.` |
| `port_in_use` | `gateway` | `Select an unused loopback port and verify the current owner.` |
| `pricing_fetch` | `pricing` | `Inspect the redacted cause and operation status before retrying.` |
| `pricing_invalid` | `pricing` | `Correct the input or enable the required server feature.` |
| `profile_isolation_error` | `errors` | `Use the selected home or explicitly allow the intended profile.` |
| `purged` | `worker_plane` | `Inspect the redacted cause and operation status before retrying.` |
| `queue_timeout` | `agent_spec` | `The queue wait expired before admission. Follow next_call. Check worker_list for queue position.` |
| `rate_limit_exceeded` | `http_server` | `Check pending work and retry only after the indicated delay.` |
| `reauth_required` | `agent_spec` | `The sign-in was revoked. Run dot_bridge doctor on this profile's computer for the command.` |
| `recovering` | `agent_spec` | `Observe recovery with the generation-pinned wait call, then check permitted actions.` |
| `refresh_app_server_exited` | `auth` | `Inspect the redacted cause and operation status before retrying.` |
| `refresh_busy` | `auth` | `Check pending work and retry only after the indicated delay.` |
| `refresh_failed` | `auth` | `Inspect the redacted cause and operation status before retrying.` |
| `refresh_spawn_failed` | `auth` | `Inspect the redacted cause and operation status before retrying.` |
| `refresh_timeout` | `auth` | `Check pending work and retry only after the indicated delay.` |
| `refresh_unavailable` | `auth runtime_env` | `Inspect the redacted cause and operation status before retrying.` |
| `registry_busy` | `agent_spec` | `Another process holds the worker registry. Retry shortly.` |
| `registry_unavailable` | `agent_spec` | `The bridge could not save worker state. Restore storage access. End this session and use worker_adopt from a new session.` |
| `replacement_access_in_use` | `compute` | `Inspect the existing access with compute status LEASE.` |
| `replacement_busy` | `compute` | `Wait for the current replacement to finish.` |
| `replacement_conflict` | `compute` | `Rename the named entry on the machine that you replace, then repeat the command.` |
| `replacement_copy_incomplete` | `compute` | `Repeat the replacement to resume its verified copy.` |
| `replacement_disk_changed` | `compute` | `See both leases in dot_bridge compute list.` |
| `replacement_group_pending` | `compute` | `Wait for the group timers, then repeat compute replace.` |
| `replacement_name_propagating` | `compute` | `Wait for the tailnet name, then repeat compute replace.` |
| `replacement_pending` | `compute` | `Resume the replacement named in the receipt.` |
| `replacement_unverified` | `compute` | `Look on the machine that you replace. The message names the entry and the command.` |
| `request_key_conflict` | `agent_spec` | `This key identifies another request. You cannot reuse a closed worker's key for seven days. This applies to request_key under the same spawn name. Use a new request_key for new work with worker_spawn or worker_send.` |
| `request_key_retired` | `agent_spec` | `This worker closed. You cannot reuse a closed worker's key for seven days. This applies to request_key under the same spawn name. Call worker_spawn with a fresh request_key.` |
| `request_timeout` | `agent_spec http_server` | `Check pending work and retry only after the indicated delay.` |
| `result_file_refused` | `agent_spec` | `The bridge refused a file operation. Check paths, FILE markers and limits. Retry worker_result with corrected arguments.` |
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
| `rpc_unavailable` | `agent_spec` | `A required worker method is unavailable. Check the bridge version.` |
| `saved_job_changed` | `compute` | `Repeat compute down LEASE --save to inventory the newer job.` |
| `seed_turn_failed` | `worker_plane` | `Inspect the redacted cause and operation status before retrying.` |
| `server_busy` | `http_server` | `Check pending work and retry only after the indicated delay.` |
| `session_limit` | `http_server` | `Check pending work and retry only after the indicated delay.` |
| `session_not_found` | `http_server` | `Initialize a fresh MCP session under the same principal.` |
| `setup_failed` | `compute` | `Inspect the candidate with compute job log LEASE setup.` |
| `setup_history_changed` | `compute` | `Inspect the lease jobs before explicitly running setup again.` |
| `setup_history_unknown` | `compute` | `Inspect the lease jobs before explicitly running setup again.` |
| `setup_unverified` | `compute` | `Inspect the original setup receipt before resuming.` |
| `ssh_command_active` | `compute` | `Repeat retirement with --yes if the reported SSH command may end.` |
| `start_unconfirmed` | `compute` | `Inspect the recorded jobs with compute job list LEASE.` |
| `still_runs` | `compute` | `Inspect the job with compute job list LEASE after an unconfirmed stop.` |
| `strategy_failed` | `worker_plane` | `Check pending work and retry only after the indicated delay.` |
| `stream_lost` | `agent_spec` | `The bridge could not verify the final answer. For a partial draft, call worker_result with save_to and allow_partial=true.` |
| `submission_error` | `async_cli` | `Inspect the redacted cause and operation status before retrying.` |
| `tailnet_credential_auth_key` | `tailnet_worker` | `A join key cannot list or delete devices. Use an API token or OAuth client. Run dot_bridge tailnet setup.` |
| `tailnet_join_failed` | `agent_spec` | `The container could not join the tailnet; the turn itself is unaffected.` |
| `tailnet_leave_unverified` | `agent_spec` | `The tailnet node may still be listed; the operator should check it.` |
| `tailnet_unavailable` | `agent_spec` | `The tailnet join is not configured on this server. Leave tailnet out.` |
| `thread_not_found` | `agent_spec` | `The worker's remote thread is gone. Close this worker and spawn again.` |
| `thread_prefix_ambiguous` | `exec_store` | `Select the complete thread ID from the current roster.` |
| `timeout` | `agent_spec delegate sessions ws` | `Check pending work and retry only after the indicated delay.` |
| `timeout_error` | `agent_spec` | `The server did not answer in time. For submission=unknown, follow next_call once. Do not resend unconfirmed work. For a started turn, call worker_wait. After rejection, check request_key_reusable before retrying.` |
| `tool_not_advertised` | `agent_spec` | `The worker called a tool it was not given; the call was refused.` |
| `tool_refusal_failed` | `asb` | `Inspect the redacted cause and operation status before retrying.` |
| `tool_timeout` | `asb` | `Check pending work and retry only after the indicated delay.` |
| `trial_failed` | `compute` | `Inspect the candidate trial and its required outputs.` |
| `trial_unverified` | `compute` | `Inspect the recorded trial with compute job list LEASE.` |
| `turn_failed` | `asb` | `Inspect the redacted cause and operation status before retrying.` |
| `turn_finished` | `asb provider_bridge` | `Inspect the redacted cause and operation status before retrying.` |
| `turn_stalled` | `asb` | `Three checks could not confirm the turn. Check the original result before retrying the same request.` |
| `turn_timeout` | `agent_spec` | `Startup or execution timed out. Check submission evidence before retrying. The timeout starts at admission or after staging, whichever comes later. It sets an approximate limit on model time. Cancellation and cleanup can take longer. For a partial draft, call worker_result with save_to and allow_partial=true.` |
| `unconfirmed` | `worker_plane` | `Inspect the redacted cause and operation status before retrying.` |
| `unexpected` | `contract` | `Inspect the redacted cause and operation status before retrying.` |
| `unexpected_error` | `cli` | `Inspect the redacted cause and operation status before retrying.` |
| `unknown` | `log_review` | `Inspect the redacted cause and operation status before retrying.` |
| `unknown_id` | `agent_spec` | `No worker or resource matches that name or ID. Check worker_list or the resource list.` |
| `unknown_tool_call` | `asb` | `Inspect the redacted cause and operation status before retrying.` |
| `unknown_turn_status` | `asb` | `Inspect the redacted cause and operation status before retrying.` |
| `unsafe_folder` | `compute` | `Use a real job directory owned by the login user. Remove group and other write permission.` |
| `unsupported` | `worker_plane` | `Correct the input or enable the required server feature.` |
| `unsupported_content_encoding` | `http_server` | `Correct the input or enable the required server feature.` |
| `unsupported_effort` | `agent_spec` | `The model or worker cannot use that effort. Dot workers refuse ultra and persistent. Call bridge_capabilities with refresh=true for supported efforts.` |
| `unsupported_media` | `agent_spec` | `Use managed storage or a client tool for unsupported media.` |
| `unsupported_server_request` | `asb` | `Correct the input or enable the required server feature.` |
| `unsupported_service_tier` | `agent_spec` | `Dot routes cannot confirm Fast. Omit service_tier or use default.` |
| `unsupported_transfer_encoding` | `http_server` | `Correct the input or enable the required server feature.` |
| `update_config_unavailable` | `agent_spec` | `The server refused the worker configuration (UpdateConfig). Retry; report it if it repeats.` |
| `upstream_unavailable` | `agent_spec` | `The service was unavailable. If remote_turn_created is true, check worker_result first. Follow next_call. If retry_after_ms applies, wait that long before retrying. For an unknown provider submission, wait reconcile_after seconds and check dot_bridge replay status. If the gateway says earlier environment work still runs, preview the interruption with dot_bridge replay stop REF. Use the profile and reference from the warning. Add --yes to request the interruption. If the service cannot confirm the stop, start a new conversation without a worker environment for independent work.` |
| `upstream_unreachable` | `agent_spec` | `Attach fault_code beside error_code. Run dot_bridge doctor --network.` |
| `usage_limit_exceeded` | `agent_spec` | `The Codex quota refused the turn. Use backend=dots or wait for the reset.` |
| `validation_error` | `agent_spec` | `An argument or combination is invalid. Check the named fields and retry.` |
| `wait_deadline` | `async_cli` | `Inspect the redacted cause and operation status before retrying.` |
| `worker_closing` | `agent_spec` | `The worker is closing. Collect outstanding results with worker_wait. Repeat worker_close.` |
| `worker_failed` | `agent_spec` | `The worker gave no reason for the failure. Call worker_list. Do not resend unknown work.` |
| `worker_lost` | `agent_spec` | `The worker cannot continue its history. Follow next_call. Check worker_list before repeating work.` |
| `worker_released` | `agent_spec` | `The worker was released while the turn started. Spawn again.` |
| `worker_unavailable` | `agent_spec` | `No Dot worker could be forked. Tell the user; do not switch backend silently.` |
| `workspace_missing` | `mcp_stdio` | `Correct the input or enable the required server feature.` |
| `workspace_offline` | `mcp_stdio` | `Call dot_cloud_computer_action(action='wake'). Wait until dot_cloud_computer_status reports connected. Retry the original call.` |

| JSON-RPC | Meaning |
| --- | --- |
| `-32800` | `Request cancelled` |
| `-32700` | `Parse error` |
| `-32603` | `Internal error` |
| `-32602` | `Invalid parameters` |
| `-32601` | `Method missing` |
| `-32600` | `Invalid request` |
| `-32000` | `Server busy, application failure or policy refusal` |

CLI success returns 0. A refused operation normally returns 1. An error that the command line parser finds returns 2. A command can refuse a value later, like a bad `--since`. It then returns 1. Child processes can return their own status.

After setup, `post-install` runs `doctor --local-only`. Exit 10 means only sign-in remains. Exit 5 can indicate a failed cloud update. Check the report. Exit 11 requires confirmation. Run `dot_bridge env gc` for pending cleanup.

The first stopped observation starts a 24-hour grace period. A live phase resets it. Release requires a fresh stopped check.

Unresolved approvals or identity conflicts keep their reservation. A released record shows `unverified_stopped`. Preview local removal with `env gc --forget HANDLE --dry-run`. Clearing requires a fresh stopped or deleted observation.
