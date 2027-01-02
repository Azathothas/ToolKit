# SPDX-License-Identifier: 0BSD
"""Reviewed integration points outside argparse and MCP."""

import re
from pathlib import Path

from . import compute_clone, compute_replace_gate, wire
from .agent_spec import DEFAULT_MODEL
from .result_files import CAPTURE_MULTI_KIB, CAPTURE_SINGLE_KIB

# The router of a guest, as the pins of the kit name it: the build, its release, and the build before it.
PODNET = re.search(
    r"^podnet=(-|\w{8}).*/download/([^/]+)/.*^podnet-previous=(\w{8})",
    (Path(__file__).with_name("guest_kit") / "vm/kit.pin").read_text(encoding="utf-8"),
    re.M | re.S,
).groups()

MUTATION_POLICY = (
    "The full set lists `env_start` and `env_stop` even when the server blocks mutations. "
    "Full stdio allows mutations by default. "
    "To block them, start `dot_bridge mcp --tool-set full --disable-destructive-tools`. "
    "To restore access, restart stdio without that flag.\n\n"
    "HTTP blocks mutations by default. "
    "To allow them, start `dot_bridge serve --mcp-tool-set full --enable-destructive-tools`. "
    "The `compute` set follows the same rule with `--tool-set compute` and `--mcp-tool-set compute`."
)


CLAUDE_GUIDE = """### Claude Code on Dot credits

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
To restore native Codex after finishing Dot work, run `dot_bridge use codex`."""

CLOUD_CLEANUP = """A published snapshot can still have a running onboarding environment.
Create a missing worker configuration with `dot_bridge configuration create`.
Clear a broken saved selection with `dot_bridge configuration select default`.

The bridge calls `EnvironmentConfigService/CompleteOnboardingDraftApproval` to finish approval.
Snapshots request an onboarding thread with `start_thread=true`. Standalone drafts use `start_thread=false`.
Neither path makes a model request. The bridge completes approval with the original thread and `continue_draft=false`.

It archives that thread and checks the exact environment for deletion.
A settled new publication reports `status=published` and `cleanup.phase=deleted`.
`published_cleanup_pending` means publication succeeded and cleanup still needs confirmation.

Check `cleanup.phase`, `cleanup.observed_at` and `cleanup.observation`. A stale observation cannot prove deletion.
Check `previous_cleanup` even after the newest deletion. Follow the top-level `suggested_action`.
Use `dot_bridge env gc` to recheck pending cleanup. See `cleanup.recovery` for the individual lease.

Never discard an approved draft or remove reservation files by hand.
Check `dot_bridge doctor` for blocked profile and account reservations. Age alone cannot release them.
Select by full name or complete scoped ID. Output uses hashes unless you request IDs.

Run `dot_bridge configuration update` to resume approval. The bridge reuses the key and operation.
Keep the journal and lease. Run `dot_bridge env status --worker HANDLE` to inspect pending work.
Pending leases cannot execute commands. Only verified deletion retires a provisioned lease.

The bridge stores short-lived verification digests in `.dot_bridge/env/attachment.json`.
For `environment_unverified`, check `env status` and the original worker binding.
Run `dot_bridge env info --worker HANDLE --docker` for the driver, Docker usage and free workspace bytes.
Commands can reuse an inventory check for 20 seconds. Forks still check the live thread on each attachment.

Run `dot_bridge usage --managed --since 7d` for standalone fork and draft lease hours of this profile.
Days use UTC. Open leases accrue until their release is observed. Older running leases use their recorded creation time.
The service allowance, remaining hours and reset are unknown. A capacity refusal records the retry delay at that time.

A legacy lease can lack the original thread. Never substitute a fork.
After new evidence, use `dot_bridge env gc --recheck HANDLE`. Verify the original binding.
For `cleanup_pending`, follow `next_call`. Without the original binding, ask support to verify deletion.

After deletion, run `dot_bridge env gc`. Updates retain prior receipts. The server controls admission.


Doctor checks approved drafts at 30-second intervals. Explicit garbage collection can check sooner.
After a change of sign-in, `dot_bridge compute list` and doctor name the reservations left behind under `previous_reservations`. The new sign-in cannot verify them.
When admission finds a dead worker or session, it checks for a deleted container. Process exit and elapsed time alone never return a durable slot.
`dot_bridge compute list`, doctor and the deletion of a configuration return a reservation when the service confirms deletion. Offline views leave it alone. `compute list` and doctor ask once an hour about the same reservation. `dot_bridge compute reservations`, a start that needs the slot and the deletion of a configuration ask at once.
If the service cannot confirm its state, run `dot_bridge compute reservations`, then `dot_bridge compute reservations --release REF`. Check the holder and verify the container is gone before repeating with `--yes`. This releases only that local claim. A lease record that cannot be read keeps its slot and is named under `errors`.
Run `dot_bridge compute list --json` to see the verified holder, profile, acquisition time and owner liveness. Unknown means the evidence is missing or ambiguous.
Run `dot_bridge env gc` to reconcile a stopping profile reservation. Local inspection alone cannot release it."""

GATEWAY_GUIDE = """### Gateway checks and streaming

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
These intervals overlap. Missing timings remain unknown."""

USAGE_GUIDE = """### Reading the usage report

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
Read `views.details` for groups without token measurements. Fractions range from zero to one."""

MANAGED_BUILD = """MEASURED in one managed container with RootlessKit and Podman 5.4.2.
The account could create a user namespace and open both FUSE and TUN devices.
It had no subordinate IDs. RootlessKit refused to start.

Podman served a Docker socket using one mapped ID and fuse-overlayfs.
A root-owned image ran with Compose. Plain `docker build` failed because BuildKit needed group 42 to unpack its image.
A build using a non-root user also failed with the legacy builder."""

MANAGED_PACKAGES = (
    r"""### Docker and packages in a managed container

ASSUMED for planning. One inventory sample reports no GPU (date and call unverified).
The bridge offers no GPU selector. Check the devices in the selected guest.
For CPU PyTorch in a virtual environment, run `uv pip install torch --index-url https://download.pytorch.org/whl/cpu`.

Check `docker info` inside the container. Without a daemon, ask for a prepared image.
MEASURED on a fork and draft with `ExecuteCommand`. Both ran rootless Docker `29.9.2` and Compose `v2.40.3`.
Its socket linked `/var/run/docker.sock` to `/run/codex-docker/docker.sock`.

Pulls, builds, Compose and guest-local port publishing worked there. Test published ports inside the guest.
The operator PC needs separate access.
Tests covered `--memory`, `--cpus`, `--network none`, `--read-only` and `memory.peak`.

CPU quota can differ from visible cores. Do not assume CPU pinning, privileged access or physical host networking.

Check `docker info --format '{{.Driver}}'` for the daemon storage driver.
The guest used an overlay filesystem, but Docker used `vfs`. It copies whole layers.
ASSUMED for planning. A 119 MB image used 419 MB. The sample lacks a verified date and call.

Check image and build cache usage with `docker system df`. Check guest space with `df -h /workspace`.
The provider controls the default daemon.

For large builds, lease a guest with `dot_bridge compute up NAME`. It has a Docker daemon of its own.
MEASURED in one guest with `docker info`. The storage driver was `overlayfs`, which shares image layers.
Build there with `dot_bridge compute ssh NAME -- docker build DIRECTORY`.

"""
    + MANAGED_BUILD
    + r"""

Run `dot_bridge env docker configure REGISTRY --username USER --worker HANDLE` in your terminal for a hidden prompt.
Use `--password-stdin` to pipe a short-lived token. The guest process environment carries the password to the login command.
Docker may save reversible credentials in its Docker configuration file. A credential helper prevents this.

Check `command -v rootbox` first. Each call starts a fresh inner container with a shared `/workspace`.
Run the update, install and tool together. Read the output in the guest shell.

```sh
rootbox sh -ec 'apt-get update && apt-get install -y jq && jq --version > /workspace/jq-version.txt'
cat /workspace/jq-version.txt
```

Without the helper, use rootless Docker. Enable networking and workspace writes.

```sh
docker run --rm -e http_proxy -e https_proxy -v /workspace:/workspace -w /workspace debian:trixie-slim \
  sh -ec 'apt-get update && apt-get install -y jq && jq --version > /workspace/jq-version.txt'
```

Match the image tag to the locked Playwright version.
For Playwright `1.55.0`, use a trusted npm project in `/workspace`.

```sh
rootbox --image mcr.microsoft.com/playwright:v1.55.0-noble sh -ec 'npm ci && npx playwright test'
```

`--image` changes only the inner container. `--keep` retains a stopped container. Later calls still start fresh.
Installed packages stay inside the box. Export results from /workspace before stopping the lease."""
)


# The original manuals mix generated sections with hand-written prose. Upgrade just the old
# passages on regeneration. Keep the new inline facts editable through the normal marker mechanism.
def manual_prose(text):
    replacements = (
        (
            "`none` for a local title shortcut.",
            "`none` for local titles, replay and local Codex pool refusals before dispatch.",
        ),
        ("or `local` (a title shortcut)", "or `local` (for example, a title shortcut)"),
        (
            "4. Use the workers or full MCP tool set. One call starts up to four independently named workers",
            "4. From PowerShell in the local project directory, stage the input first with "
            "`dot_bridge compute copy . dev.dbr:/workspace/project`. Use a fresh destination and check the copy succeeded. "
            "Give each assignment /workspace/project as its absolute input path. "
            "Under /workspace/outputs, give each one its own output directory. Enter the following call in the MCP client with the workers or full tool set. "
            "One call starts up to four independently named workers",
        ),
        (
            "Stage any required inputs first. Omit the batch name and workdir.",
            "Include those paths in each prompt. Omit the batch name and workdir.",
        ),
        (
            '"name":"build","prompt":"Build the project"',
            '"name":"build","prompt":"Build the project in /workspace/project. Save results under /workspace/outputs/build."',
        ),
        (
            '"name":"review","prompt":"Review the design"',
            '"name":"review","prompt":"Review the design in /workspace/project. Save results under /workspace/outputs/review."',
        ),
        (
            '"name":"test","prompt":"Run the tests"',
            '"name":"test","prompt":"Run the tests in /workspace/project. Save results under /workspace/outputs/test."',
        ),
        (
            '"name":"docs","prompt":"Check the documentation"',
            '"name":"docs","prompt":"Check the documentation in /workspace/project. Save results under /workspace/outputs/docs."',
        ),
        (
            "Neither route exposes the requested `env job` handles or log cursors.",
            "For a named lease job with a log cursor, see [Run a long job on a lease](#run-a-long-job-on-a-lease).",
        ),
        ("It no longer forwards `CODEX_HOME`.", "It omits `CODEX_HOME` from the forwarded environment."),
        (
            "Check `delivery` for first delivery or redelivery.",
            "Check `delivery` for `first`, `reread` in the collecting session or `redelivered` in another session.",
        ),
        ("Successful provisioning clears the earlier refusal.", "Successful provisioning clears the refusal."),
        ("the list can omit the earlier version", "the list can omit a member's version"),
        ("lists earlier turns with matching file bytes", "identifies turns with matching file bytes"),
        (
            "Adding a key on retry cannot identify an earlier unkeyed call.",
            "A retry key must be present on the original call.",
        ),
        ("the cost of each earlier tool call", "the cost of each individual tool call"),
        ("Up to two earlier managed admission refusals", "Up to two managed admission refusals"),
        ("The Dot balance is unavailable.", "The report gives no remaining Dot balance."),
        ("No Dot-specific quota endpoint was found. ", ""),
        (
            "The bridge converts a ListTurns retry clock to the next matching UTC time in `retry_after`.",
            "See the Dot worker refusals section for reset evidence and force options.",
        ),
        ("A dash or JSON null means the cache count is unknown.", "A question mark or JSON null means unknown."),
        ("Unpriced models contribute zero.", "The provider estimate excludes models without prices."),
        (
            "Check `managed_slot.free` after close because a cooldown can outlast the last worker.",
            "After close, check `managed_slot.free` with `bridge_capabilities(refresh=true)`. A cooldown can persist.",
        ),
        (
            "Check `missing_outputs` for absent files. Export available files with `worker_result` "
            "and `export_artifacts=true`.",
            "Check `missing_outputs`. For `outputs_incomplete`, follow `next_call` to retry collection. "
            "Keep the workspace until the bridge verifies every file. Use `worker_adopt` after owner exit. "
            "Use `worker_result` with `export_artifacts=true` for the verified files.",
        ),
        (
            "Each managed batch assignment releases its container when it finishes.",
            "Each managed batch assignment can release its container after the bridge verifies its required outputs.",
        ),
        (
            "Setup adds the client skills and managed guidance, sets the MCP effort to `xhigh` by default "
            "and schedules cloud preparation.",
            "`setup-profile` installs the client skills and guidance. It pins MCP effort to `xhigh` by default. "
            "It also schedules cloud preparation.",
        ),
        (
            "Check `bridge_capabilities` for the account state.",
            "Check `bridge_capabilities(refresh=true)` for the account state.",
        ),
        (
            "for the verified result (normally `xhigh` and `server default`).",
            "for the verified result. Fresh `post-install` can report `low` and `catalog default`. "
            "A profile pin can give `xhigh` and `server default`.",
        ),
        (
            "The server defaults omitted worker effort to `xhigh`.",
            "Remote setup pins omitted MCP worker effort to `xhigh`.",
        ),
        ("Setup normally sets `xhigh`. ", ""),
        (
            "The server checks workspace roots, running counts and managed slot availability on each call.",
            "Each call checks workspace roots and running counts. "
            "Call `bridge_capabilities(refresh=true)` for slot availability, cloud checks and model settings.",
        ),
        (
            "A positive `offset` or a `limit` selects one page.",
            "A positive `offset` or a `limit` sets `save_scope: page_only`. "
            "Check `eof` after each save. When false, pass `next_offset` as `offset` with a new output path. "
            "Even `eof=true` only confirms the end. Omit both parameters for `save_scope: full_answer`.",
        ),
        (
            "Inspect fork sources, seed state, cloud readiness and `server_version`.",
            "Inspect fork sources, seed state and `server_version`. Use `refresh=true` for cloud readiness.",
        ),
        (
            "Check `queue_reason` and `queued_s` in `worker_list`. A missing cloud configuration",
            "Check `queue_reason` and `queued_s` in `worker_list`.\n\nA missing cloud configuration",
        ),
        (
            "For `remote_archive: pending`, wait for the active turn to finish and repeat close. "
            "For `status: cleanup_pending`, repeat close to check the stop.",
            "For `remote_archive: pending` or `status: cleanup_pending`, check `worker_list`. "
            "A fork or its slot can still need cleanup. Follow `retry_advice`. Repeat close after `retry_after_s`.",
        ),
        (
            "Collect unread completions once, answer in `text`.",
            "Collect each completion once per session. Check `delivery` before acting on a result.",
        ),
        (
            "Close reserves keys for seven days.",
            "<!--fact:agents.key_rule--><!--/fact-->",
        ),
        (
            "Before direct `env_exec`, check `inputs_ready`.",
            "<!--fact:agents.readiness_rule--><!--/fact--> Check `env_status` before direct `env_exec`.",
        ),
        (
            "The server waits through the cool-down and retries container admission.",
            "Set `queue_timeout_s` for the managed queue and fork capacity waits. "
            "Startup can reach its own deadline first. Check `queue_reason` and `queued_s` in `worker_list`.",
        ),
        (
            "The turn timeout starts after preparation.",
            "<!--fact:agents.turn_clock--><!--/fact-->",
        ),
        (
            "- A Tailscale OAuth client limited to that tag (scopes `auth_keys` and `devices:core`). "
            "Put its `client_id=` and `client_secret=` lines in a file and pass it with `--tailscale-oauth-file` "
            "or `DOT_BRIDGE_TS_OAUTH_FILE`. There is no default path.\n"
            "- The `worker_spawn tailnet=true` path reads `DOT_BRIDGE_TS_OAUTH_FILE` from the MCP server's "
            "environment.",
            "- Keep one UTF-8 credential file on the operator PC. The bridge uses it only locally. "
            "Use `--tailscale-credential-file FILE` or the existing `--tailscale-oauth-file FILE`.\n"
            "- For an API token, open Tailscale Settings, then Keys, then Generate access token. "
            "Choose 1 to 90 days. Save the token alone or on an `api_key=` line. "
            "It grants your role's full API rights.\n"
            "- Run `dot_bridge tailnet setup --tailscale-credential-file FILE --dry-run --json`. "
            "Review the proposed `tagOwners` entry. Replace `--dry-run` with `--yes` to apply it. "
            "Setup needs policy access. If setup cannot preserve HuJSON or check the policy version, "
            "add the suggested line by hand.\n"
            "- For least privilege, open Trust credentials, then Credential, then OAuth, then Generate credential. "
            "Grant `auth_keys` and `devices:core` write access only for `tag:dot-cloud-workers`. "
            "Save `client_id=` and `client_secret=` on separate lines. "
            "You may revoke the API token after setup. Keep a valid credential for join, leave and reap.\n"
            "- For `worker_spawn tailnet=true`, set `DOT_BRIDGE_TS_CREDENTIAL_FILE` on the MCP server. "
            "The bridge also accepts `DOT_BRIDGE_TS_OAUTH_FILE` as a fallback."
            "\n- A managed gateway removes both variables from its child environment. "
            "For automatic joins, start the MCP server directly with the variable set.",
        ),
        (
            "Check `settings.requested`, `settings.confirmed` and `settings.route` on the first answer.",
            "Use `verbose=true` with `worker_wait` or `worker_result` to check "
            "`settings.requested`, `settings.confirmed` and `settings.route`.",
        ),
        (
            " Use `verbose=true` with `worker_wait` or `worker_result` to see full settings again.",
            "",
        ),
        (
            "Later answers include `confirmed`, `duration_ms` and `completed_at`.",
            "Compact answers include `confirmed`, `duration_ms` and `completed_at`.",
        ),
        (
            "Compact answers include `confirmed`, `duration_ms` and `completed_at`.",
            "Compact answers show `confirmed`. With `timing: buffered`, treat missing durations as unknown.",
        ),
        (
            "Each `assignments` row gives `status`, `confirmed`, `duration_ms` and `completed_at`.",
            "Check `assignments[].confirmed` for each helper. Each row reports status and available timing.",
        ),
        (
            "The combined UTF-8 content limit is <!--fact:agents.http_extract_mib-->",
            "Decode `content` when `encoding` is `base64`.\n\nThe combined limit before base64 encoding is "
            "<!--fact:agents.http_extract_mib-->",
        ),
        (
            "In `bridge_capabilities`, the server's `defaults.effort.value` overrides each model's "
            "`catalog_default_effort` unless you specify an effort.",
            "In `bridge_capabilities`, `defaults.effort.value` overrides `catalog_effort_hint` "
            "unless you specify an effort.",
        ),
        (
            "`worker_send timeout_s` sets one follow-up's limit; without it a follow-up inherits the spawn's. "
            "A turn that runs out ends with `turn_timeout` and keeps its partial text.",
            "A follow-up inherits the spawn timeout unless you set `timeout_s` on `worker_send`. "
            "<!--fact:agents.turn_clock--><!--/fact--> <!--fact:agents.startup_rule--><!--/fact-->",
        ),
        (
            "With `offset` or `limit`, it writes the selected page. "
            "You can save partial timeout text when `partial=true`.",
            "A positive `offset` or a `limit` selects one page. "
            "To save a draft after a timeout, call `worker_result` with `save_to` and `allow_partial=true`.",
        ),
        (
            "Incomplete blocks prevent all writes.",
            "An incomplete block prevents extraction even with `allow_partial=true`. "
            "Use base64 for binary files and literal FILE markers.",
        ),
        (
            "The installer passes through `UV_PYTHON_INSTALL_DIR` and `UV_OFFLINE` if set. It backs up",
            "The installer backs up",
        ),
        (
            "A Codex entry passes an explicit `--codex-home` and `CODEX_HOME` to the server. ",
            "The Codex entry pins the absolute home with `--codex-home`. It omits `CODEX_HOME` "
            "from the forwarded environment. "
            "Setup forwards `UV_OFFLINE` and `UV_PYTHON_INSTALL_DIR` only when they have values.\n\n",
        ),
        (
            "Both backends take the same arguments and return the same result shape, `error_code` "
            "set and paging; on `codex`,",
            "Both backends share a result shape, error codes and paging. On `codex`,",
        ),
        (
            "Only the owner controls a worker.",
            "Close receipts and retired key hashes remain for seven days. Only the owner can control a worker.",
        ),
        (
            "Check `inputs_ready` before direct `env_exec`. ",
            "<!--fact:agents.readiness_rule--><!--/fact--> Check `env_status` before direct `env_exec`.\n\n"
            "Check `missing_outputs` for absent files. "
            "Export available files with `worker_result` and `export_artifacts=true`. "
            "Use `strip_prefix` to remove a matching folder prefix. Batch exports keep assignment folders.\n\n",
        ),
        (
            " A missing row gives no stop confirmation.",
            "\n\nA missing row cannot confirm a stop. For `unknown` or `ambiguous`, inspect the fork warning. "
            "If close reports `uncertain_members`, call `worker_wait` before closing again.",
        ),
        (
            "Bridge limit: one container fork slot per workspace for the bridge host's OS user. "
            "MCP processes in one profile share `$CODEX_HOME/.dot_bridge/managed-container.json`.",
            "Profiles of the same OS user share a fork reservation for the workspace member under "
            "`~/.dot_bridge/compute/members/{member}/{account}/fork/`. An unresolved member or outstanding legacy claim uses the workspace reservation. Each owned draft "
            "configuration has a separate slot.",
        ),
        (
            "Dot limits show up as `server_notice` metadata and `is_throttled` room state. ",
            "Check `server_notice` and `is_throttled` separately. A daily limit notice fails the room turn. "
            "Check `error_code` and `error` for details.\n\n"
            "The bridge reports recent refusals in `bridge_capabilities.quota.limits`. "
            "See the Dot worker refusals section for reset evidence and force options.\n\n",
        ),
        (
            "s) per call; a longer `timeout` returns `capped_at_s`.",
            "s) per call. The server refuses longer waits. Call `worker_wait` again to keep waiting.",
        ),
        (
            "At least 32000. Applied to requests that name none, and advertised.",
            "At least <!--fact:agents.server_context_window_min--><!--/fact-->. The server advertises "
            "this default and uses it when requests omit the window.",
        ),
        (
            "The combined UTF-8 content limit is 1 MiB.",
            "The combined UTF-8 content limit is <!--fact:agents.http_extract_mib--><!--/fact--> MiB.",
        ),
        (
            "with 872,000 tokens as the fallback when missing",
            "with <!--fact:agents.context_window_fallback--><!--/fact--> tokens as the fallback",
        ),
        (
            "Look for `context_window_mismatch` if the server reports a different window.",
            "<!--fact:agents.window_rule--><!--/fact-->",
        ),
        (
            "Each turn re-asserts `model_context_window`, and `context_window_mismatch` reports a difference.",
            "Each turn requests `model_context_window` again. <!--fact:agents.window_rule--><!--/fact-->",
        ),
        (
            " Named workers use explicit effort, server setting, environment, catalog default, then `medium`. ",
            "\n\n<!--fact:agents.effort_rule--><!--/fact-->\n\n",
        ),
        (
            "Required. Matches `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`.",
            "<!--fact:agents.spawn_rule--><!--/fact--> Names match `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`.",
        ),
        (
            "Required without `assignments`; with them, an optional shared preamble.",
            "Solo workers need a prompt. Batches can use a shared preamble.",
        ),
        (
            "Follow up on the same worker thread, or on one assignment of a batch.",
            "Follow up with a worker or a single assignment. <!--fact:agents.turn_rule--><!--/fact-->",
        ),
        (
            "for status, byte and character counts and a first line capped at",
            "for a preview. Use `total_bytes` for UTF-8 file size. `total_chars` counts characters. "
            "The first line shows up to",
        ),
        (
            "Check the completed turn before you rely on its settings.",
            "Verify settings after the turn finishes. Batch receipts show `turn_scope=batch`. "
            "<!--fact:agents.turn_rule--><!--/fact-->",
        ),
        (
            "The default tool timeout is 300 seconds.",
            "The default tool timeout is <!--fact:codex.host_timeout_s--><!--/fact--> seconds. Poll "
            "workers with `worker_wait`. Keep synchronous `env_exec` calls within the host timeout or "
            "raise it first.",
        ),
        (
            "Install with [uv](https://docs.astral.sh/uv/). From the ToolKit root, use the local source. For"
            " a published revision, replace the local path with "
            '`"git+https://github.com/Azathothas/ToolKit@REF#subdirectory=scripts/dot_bridge"` and '
            "substitute a trusted commit or tag for `REF`.\n\n",
            "",
        ),
        (
            "uv tool install --python 3.13 ./scripts/dot_bridge\ndot_bridge post-install --dry-run",
            "dot_bridge post-install --dry-run",
        ),
        (
            "Put the directory from `uv tool dir --bin` first on PATH. Check `dot_bridge version` for the "
            "source and install type. The wheel includes five client skills, worker files and Windows "
            "profile manager.",
            "The wheel includes the client skills, worker files and the Windows profile manager.",
        ),
        (
            "Use `--ref REF` or `-Ref REF` for a published revision.",
            "Pass the release tag with `--ref` on Unix or `-Ref` on Windows.",
        ),
        (
            "Pass the release tag with `--ref` on Unix or `-Ref` on Windows. Preview with",
            "Pass the release tag with `--ref` on Unix or `-Ref` on Windows. "
            "The installer compares the archive's files and executable bits with the release site's Git tree before building. "
            "For an independent checksum, pass `--sha256 DIGEST` or `-Sha256 DIGEST` from a trusted publisher. "
            "Use `--source FILE.zip` or `-Source FILE.zip` with that digest for a local mirror copy. "
            "The installer keeps the verified wheel in its per-user wheels directory.\n\nPreview with",
        ),
        (
            "On Windows, finish open work before upgrading or removing the tool. Run `dot_bridge gateway stop`",
            "On Windows, finish open work before removing the tool. Release updates can run beside open clients. Before removal, run `dot_bridge gateway stop`",
        ),
        (
            "Rerun to replace the tool.",
            "Only an existing installation can preview setup. The preview uses that version. "
            "Rerun without the preview flag to "
            "replace the tool.",
        ),
        (
            "Install the packaged command with uv and PowerShell 7.5+ (`winget install --id "
            "Microsoft.PowerShell`). From the ToolKit root:\n\n```powershell\nuv tool install --python 3.13 "
            "./scripts/dot_bridge",
            "Install uv and Git. Use PowerShell 7.5 or later (`winget install --id Microsoft.PowerShell`).\n\n"
            "<!-- bridge-docs:begin installation -->\n<!-- bridge-docs:end installation -->\n\nPut the uv tool "
            "directory first on PATH. Check `dot_bridge version`. Sign in before profile setup.\nAfter "
            "installation or an upgrade, review the preview before running the second command.\n\n"
            "```powershell",
        ),
        (
            "Sign in once with Codex before profile setup. The [bridge install "
            "guide](../dot_bridge/README.md#install) covers a published Git ref, bootstraps, single-home MCP"
            " setup and removal. Keep the uv tool directory first on PATH. The packaged manager points "
            "profiles at the installed bridge.",
            "The [bridge install guide](../dot_bridge/README.md#install) covers bootstraps, single-home MCP "
            "setup and removal. The packaged manager points profiles at the installed bridge.",
        ),
        (
            'Run `& "$HOME/bin/dot_bridge.ps1" install-mcp --target claude-code --profile NAME` for the '
            "desired Codex home.",
            "For the packaged tool, run `dot_bridge install-mcp --target claude-code --profile NAME`. For "
            'checkout shims, use `& "$HOME/bin/dot_bridge.ps1"` in place of `dot_bridge`.',
        ),
        (
            "Streamable-HTTP `/mcp`, `/v1/responses` and `/v1/chat/completions` for a native client",
            "Streamable HTTP `/mcp`, `/v1/responses`, `/v1/chat/completions`, `/v1/messages` and "
            "`/v1/messages/count_tokens`",
        ),
        (
            "`models`, `dot-worker`, `env`, `tailnet`, `configuration`, `contract`",
            "`models`, `dot-worker`, `env`, `tailnet`, `configuration`, `local-work`, `replay`, `contract`",
        ),
        (
            "Run `dot_bridge --help` and `dot_bridge tailnet ssh --help`.",
            "Run `dot_bridge --help` for the command list. See [headless Local Work](#local-work) for Linux "
            "setup. See [replay](#replay) for pending provider requests.",
        ),
        (
            "After a crash, the bridge checks the worker generation and turn ID and recovers through "
            "ListTurns or Attach. An unconfirmed submission returns a conflict. Inspect the original worker "
            "before issuing new work.",
            "After a crash, the gateway checks the original worker and turn on retry. It can recover an "
            "answer or reattach to running work. It can clear a confirmed non-admission.\n\n"
            "Before streaming, an unknown submission returns HTTP 503. Wait for `Retry-After` or "
            "`reconcile_after` seconds. Retry the same request on the "
            "same owner. Use `dot_bridge replay status` to inspect pending work. See [replay](#replay) "
            "before clearing a receipt.",
        ),
        (
            "Check `delivery` before acting on a result.",
            "Check `delivery` for `first`, `reread` or `redelivered`. Claim the result before external action.",
        ),
        (
            "After release, the managed slot reports `state: cooldown` and `retry_after_s`.",
            "Check `managed_slot.free`. A capacity refusal can produce `state: cooldown` and `retry_after_s`.",
        ),
        (
            "Start a named worker. Returns at once (`phase: starting`).",
            "Start a named worker. The receipt can show queued or starting work.",
        ),
        (
            "Run `python -m dot_bridge.agent_spec --write-skill` to refresh those blocks. The drift test "
            "lives in `tests/test_fix_f.py`.",
            "Run `python -m dot_bridge.docs --write` to refresh the manuals and skills. Run `python -m "
            "dot_bridge.docs --check` to check coverage.",
        ),
        (
            "The shorter of <!--fact:agents.staging_total_s-->210<!--/fact--> seconds and the remaining turn"
            " budget applies.",
            "Allow up to <!--fact:agents.staging_total_s--><!--/fact--> seconds separately for first-turn staging."
            " Follow-up uploads precede admission.",
        ),
        (
            "`managed` only: join the operator's tailnet after the first turn",
            "Managed workers only. The bridge attempts a join after the first turn. Supply an API access "
            "token or OAuth client on the operator PC.",
        ),
        (
            "seconds; default <!--fact:agents.timeout_default_s-->",
            "seconds. The default is <!--fact:agents.timeout_default_s-->",
        ),
        (
            "| `request_key` | Spawn and send share keys. Repeat an identical request to check delivery.",
            "| `queue_timeout_s` | Set the queue wait separately on spawn or send. Choose 1 to "
            "<!--fact:agents.timeout_max_s--><!--/fact--> seconds. The default is "
            "<!--fact:agents.queue_default_s--><!--/fact--> seconds. Follow-ups inherit the spawn value "
            "unless you override it. Expiry returns `queue_timeout`. |\n| `request_key` | Spawn and send "
            "share keys. Repeat the identical request to check a lost reply.",
        ),
        (
            "After collecting a helper, use `worker_result` to read the whole finished batch again.",
            "Use `worker_result` to reread a finished batch.\n\nCheck `delivery` on each completion. Another "
            "session can receive `redelivered` after the first collection. The same session sees `reread` "
            "with `legacy_delivery=redelivered`. Check `first_delivered_at` and `first_delivered_by` for the first"
            " receipt. A pending confirmation sets `delivery_pending=true`.\n\nA plain result read leaves "
            "delivery unchanged. Use `worker_result` with `ack=true` to collect it. For an exclusive claim, "
            "also set `expected_completion_id` to the returned `completion_id`. Act only on `claimed=true`. "
            "A lost reply preserves the claim. Check `claimed_by` and `claimed_at` before manual recovery.\n\n"
            "A prior member claim blocks a batch claim. Confirm an interruption and its recovered answer "
            "separately. They share one claim.",
        ),
        (
            "A live lease always wins.",
            "A live lease prevents adoption.\n\nAdoption and result reads check the saved submission against "
            "the exact remote turn. Look for `recovered=true` on a recovered answer. A missing turn alone "
            "cannot prove rejection. Never resend while `submission=unknown`. Check `next_call` and "
            "`retry_safe`.",
        ),
        (
            "`remote_archive` as `confirmed`, `not_needed` or `failed`.",
            "`remote_archive` as `confirmed`, `not_needed`, `pending` or `failed`.",
        ),
        (
            "A free session lease or a dead local process can make a lock stale.",
            "Owner exit alone cannot release a reservation. Run `dot_bridge doctor` to inspect the holder. "
            "Run `dot_bridge env gc` to check for orphans. The bridge checks ownership, local references and"
            " remote inventory before release. If a check fails, inspect `blocked_check`. Keep the "
            "reservation files.",
        ),
        (
            "The adjacent `cloud-cooldown.json` stores the last close time and the estimated wait. The "
            "estimate starts at 180 seconds. A refusal raises it past the observed delay. A successful start"
            " can lower it. Only worker starts affect the estimate. See `TOOL-57` for the onboarding "
            "comparison.",
            "Each slot has its own `cloud-cooldown.json`. A capacity refusal starts a delay of "
            "<!--fact:agents.cooldown_s--><!--/fact--> seconds. Repeated refusals can double the delay. "
            "Successful provisioning clears the refusal. Closing a worker alone starts no delay.",
        ),
        (
            "Each profile allows eight live managed jobs and 64 MiB of input, including queued follow-ups.",
            "Each profile allows <!--fact:agents.managed_jobs--><!--/fact--> live managed jobs and "
            "<!--fact:agents.managed_queue_mib--><!--/fact--> MiB of input. Queued follow-ups count towards "
            "both limits.",
        ),
        (
            "The bridge checks the named online configuration before queueing a managed spawn. For stale "
            "content, run `dot_bridge configuration update` once and retry. The update takes the profile lock and"
            " publishes a snapshot using the single container slot.",
            "An unavailable explicit selection blocks admission. The implicit default can fall back to the "
            "base image. Check `source` and `fallback`. The setup of any earlier release is usable. For a setup of an "
            "unknown version, run `dot_bridge configuration update`."
            " The snapshot build uses the configuration's draft slot. Verify the snapshot before retrying.",
        ),
        (
            "This is the stock environment `asenvcfg_base` (the Orbit base environment). The Dot's own "
            "workspace is shown for comparison. Source: TOOL-57.",
            "`TOOL-57` measured the stock base and the Dot workspace below. Images vary. Check the setup "
            "report for available tools.",
        ),
        (
            "--tailscale-oauth-file oauth.txt",
            "--tailscale-credential-file FILE",
        ),
        (
            "For an API token, open Tailscale Settings",
            "For an API access token, open Tailscale Settings",
        ),
        (
            "`DOT_BRIDGE_TS_OAUTH_FILE` and the tailnet variables",
            "`DOT_BRIDGE_TS_CREDENTIAL_FILE`, its fallback `DOT_BRIDGE_TS_OAUTH_FILE` and the other tailnet variables",
        ),
        (
            "- ChatGPT Desktop logs show worker traffic. Full picker, helper and sub-agent acceptance remains open. "
            "`TOOL-58` also tracks the pending Claude Code blind QA round and fresh-clone test.",
            "- ChatGPT Desktop logs show worker traffic. `TOOL-58` tracks visible controls and the fresh-clone test."
            " `TOOL-87` tracks blind trials separately.",
        ),
        (
            "- Codex `exec`'s own Windows sandbox fails outside the app package identity. That is client-side.",
            "- Headless [Local Work](#local-work) requires Linux, Bubblewrap, user namespaces and user "
            "sign-in. The manual executor ran a command on Linux. The `local-work` commands have tests with "
            "fakes. Live command acceptance remains open.",
        ),
        (
            "Each account has one managed slot.",
            "Profiles for the same workspace member share a fork slot. Each owned configuration has a draft slot.",
        ),
        (
            "Container egress uses a proxy. The stock base lacks CMake, Go and Rust.",
            "Online containers use an egress proxy. Verify installed tools on the selected image.",
        ),
        (
            "Each spawn accepts up to four assignments. Each MCP session can run up to eight workers.",
            "Each spawn accepts up to <!--fact:agents.assignments--><!--/fact--> assignments. Each MCP "
            "session can run up to <!--fact:agents.running_workers--><!--/fact--> workers.",
        ),
        (
            "Billing is proven only as availability. Per-turn Dot quota accounting is not attributed.",
            "Check recent refusals in `bridge_capabilities.quota.limits`. They give no account balance.",
        ),
        (
            "A managed container binding is released after 30 idle minutes, because it holds "
            "the account's one container.",
            "The gateway releases an idle managed binding after 30 minutes. It holds the account's managed fork slot.",
        ),
        (
            "Setup needs policy access.",
            "OAuth setup needs `policy_file` access. A ready policy does not establish join or cleanup permissions.",
        ),
        (
            "Sign in yourself and repeat `dot_bridge post-install`.",
            "Sign in on that host. Repeat `dot_bridge post-install`.",
        ),
        (
            "For removal, run `dot_bridge post-install --uninstall --dry-run` and then "
            "`dot_bridge post-install --uninstall` in each CLI home.",
            "For removal, preview each CLI home with `dot_bridge post-install --uninstall --dry-run`. "
            "Run `dot_bridge post-install --uninstall` in each home.",
        ),
        (
            "| `POST /v1/responses/compact` | Returns 404 by design |",
            "| `POST /v1/responses/compact` | Returns 404 |\n"
            "| `POST /v1/messages` | Messages API, JSON and SSE |\n"
            "| `POST /v1/messages/count_tokens` | Estimate the input token count |",
        ),
        (
            "The flag `--worker` takes an agent name, a worker key or a key-hash prefix.",
            "Use `--worker` with an environment handle, an agent name, a worker key or a key-hash prefix.",
        ),
        (
            "The target `pc` offers `status` and `info` only.",
            "For `pc`, use `status`, `info` or `dot_bridge env preflight --target pc`. These "
            "checks run no command on the PC.",
        ),
        (
            "A fork or its slot can still need cleanup. Follow `retry_advice` and repeat close after `retry_after_s`.",
            "A fork or its slot can still need cleanup. Follow `retry_advice`. Repeat close after `retry_after_s`.",
        ),
        (
            "The server retries container admission within `queue_timeout_s`.",
            "Set `queue_timeout_s` for the managed queue and fork capacity waits. "
            "Startup can reach its own deadline first.",
        ),
        (
            "Otherwise the lock enters `stopping`. Owner exit alone",
            "Otherwise the lock enters `stopping`.\n\nOwner exit alone",
        ),
    )
    for old, new in replacements:
        text = text.replace(old, new)

    for anchor, guide in (
        ("### Tailnet (opt-in)", CLOUD_CLEANUP),
        (
            "Cache hit uses only measured input.",
            "Output includes reasoning. A missing reasoning count appears as null in the ledger. "
            "Responses omits unknown cache and reasoning details. Measured zeros stay zero.\n\n"
            "Messages estimates missing input and output counts. Check `estimated`. "
            "Check `partial_reasons` when a summary reports partial coverage. "
            "Check `unknown_reasoning_rows` before comparing reasoning across efforts.\n\n"
            "For batches with assignment measurements, `dot_analytics` groups model and effort by assignment. "
            "Each assignment contributes its own usage and duration. Overall totals count the batch once. "
            "Rows without assignment measurements retain their batch groups.",
        ),
        (
            "### Provider for native clients",
            "### Claude Code on Dot credits\n\nRun `dot_bridge use --help` for credential conflicts. See [Claude "
            "Code setup and recovery](../../skills/dot-bridge-remote/SKILL.md#claude-code-on-dot-credits).",
        ),
        (
            "`usage` reads token counts locally.",
            "### Reading the usage report\n\nSee [Usage reports and billing "
            "evidence](../../skills/dot-bridge-operator/SKILL.md#reading-the-usage-report).",
        ),
        (
            "### Recovery and limits",
            "### Gateway checks and streaming\n\nSee [Gateway checks, refusal handling and "
            "recovery](../../skills/dot-bridge-operator/SKILL.md#gateway-checks-and-streaming).",
        ),
        (
            "### Cloud worker environment (dot-bridge cloud worker)",
            MANAGED_PACKAGES.replace(
                MANAGED_BUILD,
                "See [managed container build limits](../../skills/dot-bridge-compute/SKILL.md#docker-and-packages-in-a-managed-container).",
            ),
        ),
    ):
        # Refresh the whole guide up to its fixed boundary, including older generated prose.
        before, boundary, after = text.partition(anchor)
        if boundary:
            start = "\n" + guide.splitlines()[0].partition(". ")[0]
            if start in before:
                before = before.partition(start)[0] + "\n"
            text = before + guide + "\n\n" + boundary + after

    # The old errors note split a Markdown table. Anchor it after the final contiguous row.
    note = "The agent tools' full code list, with the message each result shows, is `ERROR_CODES` "
    rows = []
    pending_note = False
    for line in text.splitlines():
        if line.startswith(note):
            if rows and not rows[-1]:
                rows.pop()
            pending_note = True
            continue
        if pending_note and not line.startswith("|"):
            rows.extend(
                [
                    "",
                    "The Errors table of the `dot-bridge` skill gives default guidance. "
                    "A result can include more specific instructions.",
                ]
            )
            pending_note = False
        for prefix, replacement in MANUAL_ROWS:
            if line.startswith(prefix):
                line = replacement
                break
        if line.startswith("| `model`, `effort` | Default "):
            line = (
                "| `model`, `effort` | <!--fact:agents.effort_rule--><!--/fact--> "
                "Check `bridge_capabilities(refresh=true)` for valid choices. |"
            )
        if line.startswith("| `files` | Up to ") and "Connection has <!--fact:" in line:
            line = line.split("A managed worker gets them")[0] + INPUT_ROWS
        rows.append(line)
    return "\n".join(rows) + "\n"


INPUT_ROWS = (
    "The same limits apply to `worker_send`. Use `data_base64` and `mimeType` for binary data. |\n"
    "| File sizes | Allow <!--fact:agents.managed_file_mib--><!--/fact--> MiB per file and "
    "<!--fact:agents.managed_total_mib--><!--/fact--> MiB total. The bridge counts decoded bytes. |\n"
    "| Direct inputs | Path text and inline text share <!--fact:agents.inline_kib--><!--/fact--> KiB "
    "in UTF-8. Media uses separate limits. The Dot room can retain text on fallback. |\n"
    "| Managed inputs | A fork receives files at `/workspace/<path>` through EnvironmentService "
    "WriteFile, even with `network=false`. On turn one it waits for `/workspace/.dot-bridge-inputs`. "
    "Request outputs before release. |\n"
    "| Staging connection | Check `staging` in the roster for progress. Connection takes up to "
    "<!--fact:agents.staging_connect_s--><!--/fact--> seconds. |\n"
    "| Staging step | Allow <!--fact:agents.staging_step_s--><!--/fact--> seconds for each directory "
    "step, file and marker. |\n"
    "| Staging total | First-turn staging has its own <!--fact:agents.staging_total_s--><!--/fact--> seconds. "
    "Check `staging_ms`, the UTC `turn_deadline` and `time_left_s` while running. |"
)


MANUAL_ROWS = (
    (
        "MEASURED with `ExecuteCommand`. The direct output cap",
        "MEASURED with `ExecuteCommand`. The direct output cap accepted 1 MiB and rejected "
        "1 MiB plus one byte and 8 MiB. Use a file for larger logs. "
        "The table above gives bridge validation bounds.",
    ),
    (
        "With `timeout_ms=960000` on a direct service call",
        "MEASURED with `ExecuteCommand`. With `timeout_ms=960000` on a direct service call, "
        "a 15-minute job finished in 903.619 seconds. With a ten-minute timeout, it returned 124.",
    ),
    (
        "| `cloud_env_busy` | The requested slot",
        "| `cloud_env_busy` | The requested slot lacks capacity. HTTP 429. Check `retry_after_s`. "
        "For direct commands when the fork is busy, try `dot_bridge env start --draft`. |",
    ),
    (
        "| `queue_timeout` | The queue deadline expired.",
        "| `queue_timeout` | The queue deadline expired. Check `next_call` and `request_key_reusable`. |",
    ),
    ("Codex 0.177.4 treats streamed", "See the Dot worker refusals section for HTTP and stream errors."),
    (
        "- Project sessions do not fail over",
        "- Project sessions stay on their selected profile. Gateway pools apply to eligible worker requests.",
    ),
    (
        "Use verbose receipts to check `delivery`",
        "Use verbose receipts to check `delivery` on each completion. Fresh entries show `first` and "
        "the wait summary shows `collected`. After confirmation, the collecting session sees `reread` "
        "with `legacy_delivery=redelivered`. Another session or a pending or interrupted receipt can give "
        "`redelivered`. Redelivery takes precedence over rereads. Check `first_delivered_at`, "
        "`first_delivered_by` and `delivery_pending` before acting.",
    ),
    (
        "One decision table in `src/dot_bridge/advice.py` supplies",
        "One decision table in `src/dot_bridge/advice.py` supplies `next_call` and `suggested_action` for compact and "
        "detailed worker replies. After a failed start, the bridge checks turn history. Wait for confirmed "
        "running work. Follow the inspection call once for unknown admission. If it stays uncertain, stop.",
    ),
    (
        "Retry only with `retry_safe=true` and `retryable=true`. Fill the template",
        "Retry only with `retry_safe=true` and `retryable=true`. Execute `next_call` directly. "
        "Follow a repeated retry's `next_call_ref` within structuredContent. "
        "Fill missing `next_call_template` fields from the original arguments "
        "and check `request_key_reusable`. Check the archive receipt if fork verification fails. "
        "For `remote_archive=unknown`, inspect remote work before resubmitting. "
        "A worker without acquired history refuses a follow-up and returns the acquisition details.",
    ),
    (
        "| One `WriteFile` or `ReadFile` call |",
        "| One `WriteFile` or `ReadFile` call | MEASURED. Both calls passed at 32 and 47 MiB. "
        "At 48 MiB the write returned 413 and the read returned 500. |",
    ),
    (
        "A worker turn was admitted with the Codex meter",
        "ASSUMED pending verification of the observation date and call. One worker turn ran with the Codex "
        "meter at 100 percent and no recorded movement. A meter reading alone cannot establish billing.",
    ),
    ("Use `dot_bridge quota` for `dot`,", "Check `dot_bridge quota` for worker and room evidence."),
    (
        "A daily reset estimate requires",
        "ASSUMED pending verification of the observation date and call. Nine sessions coincided with a daily "
        "refusal. This count does not establish a concurrency limit.",
    ),
    (
        "| `analytics` (alias `stats`) |",
        "| `analytics` (alias `stats`) | Same usage report as `usage`. Use `--table` for a plain table "
        "or `--json` for usage and bridge telemetry. |",
    ),
    (
        "An unmatched start indicates",
        "An unmatched start indicates work still running or an outcome the ledger missed. "
        "Check the reported range and any gaps in coverage.",
    ),
    (
        "Run `dot_bridge analytics --since 1h` or",
        "Run `dot_bridge analytics --since 1h --json` for failure stages and causes. "
        "Inspect `failures.by_stage` and `failures.top_causes`. "
        "Records without a stage use `unknown`. "
        "Review failures with `dot_bridge logs review --since 1h`. "
        "That report includes diagnostic levels and dated wire drift.\n\n"
        "Run `dot_bridge doctor --network` for fresh family timings. "
        "Samples measure DNS, TCP and verified TLS. "
        "Samples follow proxy settings and skip proxies requiring credentials. "
        "Live doctor treats sample failures as advisories. "
        "Gateway status and /readyz report the latest background sample. "
        "Sample failures never change readiness.\n\n"
        "Contract reports response-header wait as server_ms. "
        "Use `dot_bridge contract --slow-limit 0` for functional checks alone. "
        "Compare `--address-family 4` and `--address-family 6` with automatic racing. "
        "Select `system` for the native connector.\n\n"
        "Use `--log-level debug` for RPC phase timings. "
        "MCP and gateway diagnostics rotate under .dot_bridge/logs. "
        "Warnings also reach stderr. Use global `--log-file -` for stderr. "
        "Use `--log-file inherit` for existing handlers.\n\n"
        "Place the global log path before `serve`. "
        "The existing `serve --log-file` option selects the access log.",
    ),
    (
        "| Staging total |",
        "| Staging total | First-turn uploads have a separate budget of up to "
        "<!--fact:agents.staging_total_s--><!--/fact--> seconds. Follow-up uploads precede admission. "
        "Check `staging_ms`, the UTC `turn_deadline` and `time_left_s` while running. |",
    ),
    (
        "| Upload method |",
        "| Upload method | Check `input_route` for the transfer and `route` for the worker. "
        "The bridge can archive three or more files of up to 4 MiB each. It verifies the archive "
        "before publishing the ready marker. Larger files transfer separately. |",
    ),
    (
        "| `usage` | Quota panel,",
        "| `usage` | Overview by model, day and credit pool. Add `--notes` for details. |\n"
        "| `usage --view` | Choose `overview`, `activity` or `health`. |\n"
        "| `usage --by` | Group by window, payer, model, day, hour, month, session, effort, status, source, route, "
        "profile, account, pool, surface or client. |",
    ),
    (
        "| `cloud_env_busy` | The account's one container",
        "| `cloud_env_busy` | The requested slot lacks capacity. HTTP 429. "
        "Check `retry_after_s` and the slot state before retrying. |\n"
        "| `queue_timeout` | The queue deadline expired. Check `next_call` and `request_key_reusable`. |\n"
        "| `turn_timeout` | Startup or execution exceeded its budget. "
        "Check `submission` and `next_call` before retrying. |",
    ),
    (
        "| `worker_lost`, `worker_released` |",
        "| `worker_lost` | Worker history is unavailable. Check `next_call` and `worker_list` before retrying. |\n"
        "| `worker_released` | The worker closed during startup. Spawn again. |\n"
        "| `closed_generation` | The worker closed. Call `worker_spawn` with a fresh `request_key`. |\n"
        "| `file_type_mismatch` | The file header does not match its extension. "
        "Use `worker_send` to request valid bytes in a base64 block. |\n"
        "| `tailnet_credential_auth_key` | A join key cannot list or delete devices. "
        "Run `dot_bridge tailnet setup` with an API token or OAuth client. |",
    ),
    (
        "| `worker_adopt` | Take ownership after the previous owner disconnected",
        "| `worker_adopt` | Adopt after owner exit or, over HTTP with the same bearer, when the worker is finished and idle. Use the batch name for a batch. |",
    ),
    (
        "| `worker_send` | Follow up with a worker or a single assignment.",
        "| `worker_send` | Follow up with a worker or a single assignment. <!--fact:agents.turn_rule--><!--/fact--> "
        "Use `interrupt=true` for one member only when the backend supports separate cancellation. |",
    ),
    (
        "| `request_key` | Spawn and send share keys until close.",
        "| `request_key` | Spawn and send share keys. Repeat an identical request to check delivery. "
        "A reserved match returns `replayed: true`. Changed arguments cause `request_key_conflict`. "
        "A closed worker's key returns `request_key_retired`. "
        "<!--fact:agents.key_rule--><!--/fact--> |\n"
        "| `expect_input` | Request a first-turn question on a spawn or assignment. "
        "Managed batches with multiple assignments reject this option. Spawn each question separately. |",
    ),
    (
        "| `workspace`, `workspace_root`, `service_tier` | `codex` only.",
        "| `workspace`, `workspace_root`, `service_tier` | Dot accepts `workspace=off` without a root "
        "and `service_tier=default` or `auto`. Use Codex for workspace access or other tiers. |",
    ),
    (
        "| `dot_worker_limit` | Retryable Dot worker refusal.",
        "| `dot_worker_limit` | Dot refused a worker. Check `quota.limits` and honor `retry_after` when present. |\n"
        "| `orbit_daily_limit` | Dot reported a daily limit. Check `bridge_capabilities` before retrying. |",
    ),
    (
        "| `registry_unavailable`, `invalid_registry` |",
        "| `registry_unavailable` | The bridge could not write the registry. Restore storage access. "
        "End the session and adopt from a new one. |\n"
        "| `invalid_registry` | Preserve the damaged registry or backup. Restore a verified copy before retrying. |",
    ),
    (
        "- Only a verified current provider-wide block can set `reached`.",
        "- The bridge sets `reached` only for a verified provider-wide block. "
        "Individual refusals leave Send enabled.\n- <!--fact:provider.usage--><!--/fact-->\n- "
        "The provider estimate excludes models without prices. The advisory `dot` object excludes Codex WHAM usage. "
        "Month end does not indicate a daily reset.",
    ),
    (
        "| 1 | `codex app-server` `account/read` with `refreshToken`, using the first codex binary",
        "| 1 | `codex app-server` `account/read` with `refreshToken` uses the pinned CLI or the newest detected CLI. |",
    ),
    (
        "| `--scope` | Claude Code scope:",
        "| `--scope` | Claude Code supports `user`, `project` and `local`. Local scope needs the Claude CLI. "
        "Use `--claude-cli PATH` if needed. |",
    ),
    (
        "| `profiles.<name>.delegateEffort` | effort for MCP workers",
        "| `profiles.<name>.delegateEffort` | Dot workers default to `xhigh`. Choose `low`, `medium`, "
        "`high`, `xhigh` or `max`. |",
    ),
    (
        "| `bridge_capabilities` | Backends and Codex-only",
        "| `bridge_capabilities` | Check backends, models, efforts, windows, limits and workspace "
        "roots. Only Codex reports quota windows. Use `refresh=true` to update them. Inspect fork "
        "sources, seed state, cloud readiness and `server_version`. After release, the managed slot "
        "reports `state: cooldown` and `retry_after_s`. |",
    ),
    (
        "| `network` | `managed` only. Omitted",
        "| `network` | Managed workers use the platform proxy by default. With `false`, the server "
        "creates the offline configuration on first use. It verifies isolation before starting the "
        "turn. |",
    ),
    (
        "| `input_file_refused`, `input_upload_failed` | `files=",
        "| `input_file_refused` | A path, format or size violates the input rules. Check the file "
        "roots and limits with `bridge_capabilities`. |\n"
        "| `input_upload_failed` | The upload failed. Check staging with `worker_list`. |",
    ),
    (
        "| `not_owner`, `unknown_id`, `name_in_use` |",
        "| `not_owner` | After owner exit, call `worker_adopt`. A second HTTP session with the same bearer can also adopt a finished, idle worker. |\n"
        "| `unknown_id` | No worker or resource matches. Check `worker_list` or the resource list. |\n"
        "| `name_in_use` | A worker already uses that name. Choose another name for `worker_spawn`. |",
    ),
    (
        "| `model_not_found`, `unsupported_effort` |",
        "| `model_not_found` | The catalog lacks this model. Check `bridge_capabilities`. |\n"
        "| `unsupported_effort` | The model or worker cannot use that effort. Dot workers refuse "
        "`ultra` and `persistent`. Check `bridge_capabilities(refresh=true)` for supported efforts. |",
    ),
    (
        "Use `dot_bridge analytics --since 1h` or `dot_bridge logs review --since 1h` to see failures",
        "Run `dot_bridge analytics --since 1h` or `dot_bridge logs review --since 1h`. Both show "
        "failures by stage, the ten most common causes and suggested actions. JSON readers can use "
        "`failures.by_stage` and `failures.top_causes`. Older records use stage `unknown`.",
    ),
    (
        "The Codex-credit routes are",
        "Codex routes require `--allow-codex-credits`. Without it the bridge returns "
        "`codex_credits_disabled`. For `cg_profile`, use `allowCodexCredits: true`. Fallback accepts "
        "only `none` or `room`.\n"
        "- Server options include `serve --default-plane subagent` and `--force-plane subagent`.\n"
        "- HTTP accepts `x-dot-bridge-plane: subagent`. Gateway mode accepts `subagent`.\n"
        "- MCP accepts `worker_spawn backend=codex`.\n"
        "- CLI routes include `delegate --mode subagent`, `project run alpha review --plane subagent "
        "--allow-codex-credits` and `acp --mode subagent`.",
    ),
    (
        "- `status` prints `MODE (fallback F) port P` followed",
        "- `status` prints `MODE (fallback F) port P` and `healthy`, `UNHEALTHY` or `stopped`. "
        "`status -Json` returns the same object.\n"
        "  - An active opt-in adds `, Codex credits enabled`.\n"
        "  - Changed profile keys add `, settings changed: restart to apply`.",
    ),
    (
        "- **Orphaned parent:** `launch.via",
        '- With `launch.via = "cmd"`, a hidden `cmd.exe /d /v:off /s /c "start ..."` wrapper exits '
        "immediately. This breaks the parent link for `taskkill /T`. Arguments containing percent "
        "signs, quotes or newlines bypass the wrapper.",
    ),
    (
        "- Calling through `pwsh -File` or `cg_profile.cmd`",
        "- `pwsh -File` and `cg_profile.cmd` pass comma-separated lists as one string.\n"
        "  - `-Alias`, `-RemoveAlias`, `-UnsetEnv`, `-Include`, `alias` and `unalias` split on "
        "commas.\n"
        "  - `-AppArgs` and `-ProfileArgs` preserve commas.",
    ),
)


OUTBOUND = [
    ("GET", "HTTPS *.oaiusercontent.com (signed room download, pinned, no credentials)", "backend.py media.py"),
    ("GET", "/tbo", "backend.py wire.py"),
    ("GET", "/tbo/primary", "backend.py wire.py"),
    ("GET", "/tbo/{dot}", "backend.py wire.py"),
    ("GET", "/tbo/{dot}/messaging-room", "backend.py wire.py"),
    ("GET", "/tbo/{dot}/threads", "backend.py wire.py"),
    ("GET", "/tbo/by-thread/{thread}", "backend.py wire.py"),
    ("GET", "/tbo/{dot}/root-thread", "backend.py wire.py"),
    ("POST", "/tbo/start_dot_thread/{dot}", "backend.py wire.py"),
    ("POST", wire.default_value("backend.paths")["flora_executor"], "backend.py wire.py"),
    ("Codex forward", "https://codex-cloud-environments.chatgpt.com/api", "headless.py"),
    ("GET", "/tbo/{dot}/computers", "backend.py wire.py"),
    ("GET", "/wham/usage", "backend.py wire.py"),
    ("GET", "/wham/models", "backend.py wire.py"),
    ("GET", "/wham/usage/plan_limit_history", "backend.py wire.py"),
    ("GET", "/wham/usage/daily-token-usage-breakdown", "backend.py wire.py"),
    ("GET", "/wham/usage/daily-workspace-user-token-usage-breakdown", "backend.py wire.py"),
    ("GET", "/wham/rate-limit-reset-credits", "backend.py wire.py"),
    ("POST", "/wham/usage/thread_usage/query_v2", "backend.py wire.py"),
    ("GET", "/accounts/check/v5", "backend.py wire.py"),
    ("POST", "/messaging/dots/{dot}/dm", "backend.py"),
    ("GET", "/messaging/rooms/{room}", "backend.py"),
    ("GET", "/messaging/rooms/{room}/messages", "backend.py"),
    ("POST", "/messaging/rooms/{room}/messages", "backend.py wire.py"),
    ("POST", "/messaging/rooms/{room}/live", "backend.py wire.py"),
    ("POST", "/messaging/rooms/{room}/aeon/prepare", "backend.py wire.py"),
    ("GET", "/celsius/ws/user", "backend.py wire.py"),
    ("POST", "/messaging/rooms/{room}/read", "backend.py"),
    ("POST", "/messaging/rooms/{room}/messages/{message}/reactions", "backend.py"),
    ("DELETE", "/messaging/rooms/{room}/messages/{message}/reactions", "backend.py"),
    ("POST", "/messaging/rooms/{room}/files/uploads", "backend.py"),
    ("POST", "/messaging/rooms/{room}/files/uploads/{upload}/complete", "backend.py"),
    ("GET", "/messaging/rooms/{room}/files/{file}", "backend.py"),
    ("GET", "/messaging/rooms/{room}/messages/{message}/elicitation", "backend.py"),
    ("POST", "/messaging/rooms/{room}/messages/{message}/elicitation/response", "backend.py"),
    ("POST", "/tbo/{dot}/computers/{env}/{connect,connect-and-replace,disconnect}", "backend.py"),
    ("GET", "/tbo/{dot}/environment/status", "backend.py"),
    ("POST", "/tbo/{dot}/environment/{wake,recreate}", "backend.py"),
    ("POST", "/tbo/{dot}/runtime/{pause,resume}", "backend.py"),
    ("GET", "/tbo/{dot}/automations", "backend.py"),
    ("POST", "/tbo/{dot}/automations/{set_status,remove}", "backend.py"),
    ("GET", "/tbo/{dot}/activity/topics", "backend.py"),
    ("GET", "/tbo/{dot}/activity/topics/{topic}/items", "backend.py"),
    ("GET", wire.default_value("backend.paths")["installed_plugins"], "backend.py wire.py"),
    ("POST", "auth.openai.com/oauth/token", "auth.py"),
    ("POST", "codex-cloud-backend.chatgpt.com/grpc", "wire.py asb.py"),
    ("GET", "codex-cloud-backend.chatgpt.com/v1/environment-configs/{id}/vpn", "cloud_vpn.py"),
    ("POST", "codex-cloud-backend.chatgpt.com/v1/environment-configs/{id}/vpn", "cloud_vpn.py"),
    ("PATCH", "codex-cloud-backend.chatgpt.com/v1/environment-configs/{id}/drafts/{id}", "cloud_vpn.py"),
    ("DELETE", "codex-cloud-backend.chatgpt.com/v1/environment-configs/{id}", "cloud_slots.py"),
    ("POST", "api.tailscale.com/api/v2/oauth/token", "tailnet_worker.py"),
    ("GET", "api.tailscale.com/api/v2/tailnet/-/acl", "tailnet_worker.py"),
    ("POST", "api.tailscale.com/api/v2/tailnet/-/acl/validate", "tailnet_worker.py"),
    ("POST", "api.tailscale.com/api/v2/tailnet/-/acl", "tailnet_worker.py"),
    ("POST", "api.tailscale.com/api/v2/tailnet/-/keys", "tailnet_worker.py"),
    ("DELETE", "api.tailscale.com/api/v2/tailnet/-/keys/{id}", "tailnet_worker.py"),
    ("GET", "api.tailscale.com/api/v2/device/{id}", "tailnet_worker.py"),
    ("DELETE", "api.tailscale.com/api/v2/device/{id}", "tailnet_worker.py"),
    ("GET", "api.tailscale.com/api/v2/tailnet/-/devices?fields=all", "tailnet_worker.py"),
    ("GET", "controlplane.tailscale.com/key?v=130", "tailnet_worker.py"),
    ("GET", "raw.githubusercontent.com/PodUtils/pods/{commit}/scripts/tailbridge", "tailnet_worker.py"),
    ("GET", "raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json", "pricing.py"),
    ("POST", "{--url}", "mcp_probe.py"),
    ("ANY", "{desktop-upstream}/{suffix}", "desktop_proxy.py"),
]
FEATURES = [
    ("Gateway", "Media conversion, Files API and generated artifacts", "media documents artifacts responses"),
    ("Gateway", "Claude Code, Messages and estimated counts", "anthropic hosts"),
    ("Gateway", "Member consent, routing, replay and canaries", "profiles pool affinity replay"),
    ("Gateway", "First-output hedge and physical attempt accounting", "hedge analytics"),
    ("Gateway", "Offline echo fixtures and wire tests", "echo acceptance"),
    ("Gateway", "Opt-in idle refresh and clock advisories", "idle_refresh auth gateway"),
    ("Gateway", "Room batches, correction and scoped attachments", "room_protocol delegate"),
    ("MCP and worker lifecycle", "Independent compute, draft cleanup and checkpoints", "env_access result_files"),
    ("MCP and worker lifecycle", "Fleet, steering and activity cursors", "fleet agents"),
    ("Identity and distribution", "Explicit home, registry or profile", "cli profiles"),
    ("Identity and distribution", "Cross-profile permission", "cli"),
    ("Identity and distribution", "Direct OAuth fallback", "cli auth"),
    ("Identity and distribution", "Backend and version overrides", "cli gateway"),
    ("Identity and distribution", "Wire mapping and override path", "wire"),
    ("Identity and distribution", "Codex multi-home MCP installation and removal", "cli install_mcp"),
    ("Identity and distribution", "Required startup override", "install_mcp"),
    ("Identity and distribution", "Claude Code and scoped entries", "hosts"),
    ("Identity and distribution", "Claude Desktop Chat install", "hosts"),
    ("Identity and distribution", "Explicit skill installation and force replacement", "hosts"),
    ("Identity and distribution", "Skill link detachment or uninstall", "hosts"),
    ("Identity and distribution", "Remote SSH plan plus local preparation", "remote_mcp"),
    ("Identity and distribution", "Remote helper authentication and dedicated home", "remote_mcp"),
    ("MCP and worker lifecycle", "Full tool set", "cli mcp_stdio"),
    ("MCP and worker lifecycle", "Legacy HTTP set", "cli mcp_stdio"),
    ("MCP and worker lifecycle", "Extended personal fields", "redaction"),
    ("MCP and worker lifecycle", "Disable file tools on stdio", "cli"),
    ("MCP and worker lifecycle", "Disable destructive tools on stdio", "cli"),
    ("MCP and worker lifecycle", "Allow gated mutations on HTTP", "cli mcp_stdio"),
    ("MCP and worker lifecycle", "HTTP file root and workspace reads", "mcp_stdio cli"),
    ("MCP and worker lifecycle", "Stdio workspace write permission", "cli agents"),
    ("MCP and worker lifecycle", "Agent local result paths and extraction", "agents"),
    ("MCP and worker lifecycle", "HTTP inline-only return or explicit result root", "mcp_stdio"),
    ("MCP and worker lifecycle", "File input and managed staging", "agents input_files"),
    ("MCP and worker lifecycle", "Batch assignments with settings", "agents"),
    ("MCP and worker lifecycle", "Replay via request key", "agents"),
    ("MCP and worker lifecycle", "Wait controls, progress and partial collection", "agents"),
    ("MCP and worker lifecycle", "Adoption and close recovery", "agents"),
    ("MCP and worker lifecycle", "Interrupt and queued follow-up", "agents"),
    ("MCP and worker lifecycle", "Force capability refresh", "agents"),
    ("Visibility of credentials and routing", "Codex credits with explicit subagent selection", "agents cli sessions"),
    (
        "Visibility of credentials and routing",
        "Force room, worker or subagent route and header override",
        "cli provider_bridge",
    ),
    ("Visibility of credentials and routing", "Room fallback selection", "gateway cli"),
    ("Visibility of credentials and routing", "Model aliases, exact and prefix", "model_aliases"),
    ("Visibility of credentials and routing", "Model, effort, tier and context controls", "cli agents"),
    ("Visibility of credentials and routing", "Default fork seeding overrides", "worker_plane cli"),
    ("Visibility of credentials and routing", "Custom strategy order and direct source", "worker_plane"),
    ("Visibility of credentials and routing", "Prewarm as direct worker", "worker_plane"),
    ("Visibility of credentials and routing", "Reserved worker_tool_create attempt", "worker_plane"),
    ("Visibility of credentials and routing", "Worker-native subagents", "worker_plane gateway"),
    ("Visibility of credentials and routing", "Warm spares", "worker_plane"),
    ("Visibility of credentials and routing", "Redundant turn fields", "worker_plane"),
    ("Visibility of credentials and routing", "Fork limit", "worker_plane"),
    ("Visibility of credentials and routing", "Worker probe and registry cleanup", "worker_plane"),
    ("Visibility of credentials and routing", "Raw worker or configuration identifiers", "cli"),
    ("Managed cloud and tailnet", "Managed worker with queue and slot release", "agents"),
    ("Managed cloud and tailnet", "Write permission", "cloud_env agents"),
    ("Managed cloud and tailnet", "Gateway sandbox network opt-in", "cli cloud_env"),
    ("Managed cloud and tailnet", "Offline configuration selection and verification", "cloud_worker_env"),
    ("Managed cloud and tailnet", "Managed configuration override and selection", "cloud_worker_env cli"),
    ("Managed cloud and tailnet", "Online configuration create, update and snapshot", "cloud_worker_env"),
    ("Managed cloud and tailnet", "Render script or start skill offline", "cli"),
    ("Managed cloud and tailnet", "Managed setup checks", "cloud_worker_env"),
    ("Managed cloud and tailnet", "Cloud session start and status", "session-start.sh"),
    ("Managed cloud and tailnet", "Rootbox and worker package install", "rootbox userland.sh"),
    ("Managed cloud and tailnet", "PC read-only worker root", "cloud_env"),
    ("Managed cloud and tailnet", "Environment header override", "cli provider_bridge"),
    ("Managed cloud and tailnet", "Direct worker environment commands", "cli env_access"),
    ("Managed cloud and tailnet", "Direct Dot workspace", "cli"),
    ("Managed cloud and tailnet", "PC status and info only", "env_access"),
    ("Managed cloud and tailnet", "Split file transfers and explicit replacement", "env_access cli"),
    ("Managed cloud and tailnet", "Tailnet at spawn", "agents"),
    ("Managed cloud and tailnet", "Preview, validate and apply a missing worker tag", "tailnet_worker"),
    ("Managed cloud and tailnet", "Manual tailnet join", "tailnet_worker"),
    ("Managed cloud and tailnet", "Live tailnet health", "tailnet_worker"),
    ("Managed cloud and tailnet", "Tailnet SSH", "tailnet_worker"),
    ("Managed cloud and tailnet", "Tailnet SCP colon operand", "tailnet_worker"),
    ("Managed cloud and tailnet", "Leave or reap orphan nodes, including preview", "tailnet_worker"),
    ("Managed cloud and tailnet", "Relay, tag, pin and stock DERP overrides", "tailnet_worker"),
    ("Managed cloud and tailnet", "Direct way from a leased container into the tailnet", "direct_tailnet tailnet_dial"),
    ("Managed cloud and tailnet", "Leases that reach each other by name", "compute_group group_door"),
    ("Provider and gateway", "Loopback managed service, saved configuration and rotation", "gateway"),
    ("Provider and gateway", "Owner-only status and conditional stop", "gateway"),
    ("Provider and gateway", "Custom HTTP listen host, principal mapping and Host allowlist", "cli"),
    ("Provider and gateway", "Custom provider, endpoints, auth and default selection", "cli install_mcp"),
    ("Provider and gateway", "Signed-in mode and own credential alternative", "cli PS"),
    ("Provider and gateway", "Experimental usage passthrough", "desktop_proxy gateway"),
    ("Provider and gateway", "Cloud model exposure", "cli"),
    ("Provider and gateway", "Hidden model exposure", "cli"),
    ("Provider and gateway", "Max models opt-out", "cli"),
    ("Provider and gateway", "Local catalog pin or opt-out", "cli"),
    ("Provider and gateway", "Usage URL override and opt-out", "cli"),
    ("Provider and gateway", "Standard window", "cli"),
    ("Provider and gateway", "Reasoning summary suppression", "cli"),
    ("Provider and gateway", "Request logging and timing controls", "cli"),
    ("Provider and gateway", "SSE streaming and keep-alive comments", "http_server"),
    ("Operations, rooms and projects", "Direct messages, replies and file attachments", "cli"),
    ("Operations, rooms and projects", "Reactions and read receipts", "cli"),
    ("Operations, rooms and projects", "Elicitation response", "cli"),
    ("Operations, rooms and projects", "Thread creation, computer and runtime actions", "cli"),
    ("Operations, rooms and projects", "Automation, topic and plugin inspection", "cli"),
    ("Operations, rooms and projects", "Room preparation and timing", "backend delegate"),
    ("Operations, rooms and projects", "Background one-shot jobs", "async_cli"),
    ("Operations, rooms and projects", "Persistent project subagent or ephemeral work", "sessions"),
    ("Operations, rooms and projects", "Project callbacks, fanout and workspace mode", "sessions"),
    ("Operations, rooms and projects", "Skip remote archive on reset or collection", "cli"),
    ("Operations, rooms and projects", "Danger sandbox override", "cli"),
    ("Operations, rooms and projects", "Supervised project run and recovery", "mcp_stdio"),
    ("Operations, rooms and projects", "Podman workspace execution", "workspace workspace_exec"),
    ("Operations, rooms and projects", "Watch relay and thread routing", "cli"),
    ("Operations, rooms and projects", "ACP sessions and optional subagent mode", "acp cli"),
    (
        "Operations, rooms and projects",
        "Recorder intercept, proxy and read-only controls",
        "exec_wrapper exec_recorder",
    ),
    ("Operations, rooms and projects", "Command denial patterns and local control", "cli exec_proxy"),
    ("Operations, rooms and projects", "Claude and multi-profile usage sources", "cli usage_sources"),
    ("Operations, rooms and projects", "Price overrides, offline and refresh", "pricing cli"),
    ("Operations, rooms and projects", "Usage server panels, raw and quota extensions", "cli"),
    ("Operations, rooms and projects", "Analytics rollups and history", "cli"),
    ("Operations, rooms and projects", "Codex JSON events and log review", "cli"),
    ("Operations, rooms and projects", "MCP handshake and live worker probe", "cli"),
    ("Operations, rooms and projects", "Contract canary", "cli"),
    ("Operations, rooms and projects", "Live acceptance by client", "acceptance cli"),
    ("Profile workflows", "Profile aliases, app data and home customization", "PS"),
    ("Profile workflows", "Shared home or re-isolate", "PS"),
    ("Profile workflows", "Inherit, scrub or overlay app environment", "PS"),
    ("Profile workflows", "Application path, argument lists and direct launch", "PS"),
    ("Profile workflows", "Elevated or restarted launch", "PS"),
    ("Profile workflows", "Skip launch setup once or persistently", "PS"),
    ("Profile workflows", "Bypass post-launch check with -NoVerify", "PS"),
    ("Profile workflows", "Force stop and recoverable purge", "PS"),
    ("Profile workflows", "Seed inclusion and overwrite", "PS"),
    ("Profile workflows", "Shortcuts, location, all or removal", "PS"),
    ("Profile workflows", "Discover and register", "PS"),
    ("Profile workflows", "Registry editing, backup and restore", "PS"),
    ("Profile workflows", "Alternate registry and installation destination", "PS"),
    ("Profile workflows", "Install selection and preview", "PS"),
    ("Profile workflows", "Shell profile alias and completion", "PS"),
    ("Profile workflows", "Backend selector, suppress restart, signed-in or own credential", "PS"),
    ("Profile workflows", "Per-profile setup, default delegation effort and gateway settings", "PS"),
]


# The operator skill names the commands and links to the manual, which is the one home of the steps.
GATEWAY_POINTER = """### Run a shared gateway

The manual has the steps: [Run a gateway](https://github.com/Azathothas/ToolKit/blob/main/scripts/dot_bridge/README.md#run-a-gateway).
It covers a first gateway, client tokens, limits and shared listeners.

- `dot_bridge gateway restart --graceful` loads new files without a pause.
- `dot_bridge gateway share set` caps a client or a member.
- `dot_bridge gateway share list` shows each cap.
- `dot_bridge gateway share remove` ends a cap.
- `dot_bridge gateway token` prints the bearer of a managed gateway. Keep it out of logs."""

# In the manual.
GATEWAY_RUN = """### Your first gateway

You can check the local connection while signed out. Sign in before starting a worker.

Outside the checkout, save one long random bearer from a password manager in a private UTF-8 file named `client.token`.
Allow only your user to read it. Use the same directory and profile in both terminals.

1. Start the gateway in the first terminal and leave it running.

```sh
dot_bridge serve --token-file client.token
```

2. Check for the tool list from the second terminal. This spends no worker turn.

```sh
dot_bridge mcp-probe --url http://127.0.0.1:18426/mcp --token-file client.token
```

Behind an HTTP proxy, set `HTTPS_PROXY` to its URL in the gateway shell and include the loopback host in `NO_PROXY`.
Check the route with `dot_bridge doctor --network`. If the local port is busy, set `serve --port` and the probe URL to the same free port.

For a managed gateway, `dot_bridge gateway status` uses the saved port. If none is saved,
supply its port with `--port`. Stop the foreground server with Ctrl-C in the first terminal.

On POSIX, Ctrl-C or SIGTERM stops the foreground supervisor and its listener.
The default access log rotates at 32 MiB and keeps one previous file. Log review reads both files.
Choose a different filename with `serve --log-file` to manage rotation yourself.
On POSIX the bridge creates access logs with mode 0600. Check permissions on existing logs separately.

Managed `gateway status` searches the last 256 KiB across both files. It shows up to 10 requests for the current pool revision.
Live acceptance checks search the last 2 MiB for the requested model and effort.

To investigate a friend's failure yesterday, ask for the response's `X-Request-Id` and approximate time.
Run `dot_bridge logs review --since 2d` in the gateway profile for counts by status and cause.
For the individual request, search for that ID as `req_id` in `gateway-access.jsonl` and, if present,
`gateway-access.jsonl.previous` in the gateway home's `.dot_bridge` directory. With a custom
`--log-file`, search that file and its retained archives. Read the matching timestamp, `status`,
`error_code` and `reason` when recorded. Rotation can remove records before yesterday.

If a listener exits during a stream, a listener using the same log can record `stream_lost` with reason `listener_exited`.
Check the prior turn result before submitting again.

### Restart a gateway without a pause

A running gateway can load new code, tokens or files. Run `dot_bridge gateway restart --graceful` for that.
`dot_bridge gateway stop` cuts requests that still run. For a change without a cut use `restart --graceful`.
Use another terminal and the same profile as the managed gateway or foreground `serve`.
The offline echo listener runs separately. Stop and relaunch it to reload tokens or code.

With several listeners, choose one with `--port PORT`. The new process starts with the original arguments.
The successor takes the existing listening socket. It also takes the pending connection queue.
It has 30 seconds to get ready. If it does not, the old process keeps serving.

By default accepted requests get four hours to finish.
Set `--drain-seconds SECONDS` from 0 to 86400 seconds, inclusive. Zero cuts outstanding requests immediately.

The supervisor allows another 10 seconds for cleanup. Then it forces the old process to exit.
If the old gateway did not confirm draining, read the status. The replacement can already be serving.
Run `dot_bridge gateway status` before trying another restart.

It moves each idle conversation to the new process. A conversation is idle when no request uses it. The worker stays the same.
A kept connection gets one more answer with `Connection: close`. The next connection reaches the new process.

An MCP session belongs to the process that made it. The new process answers HTTP 404 `session_not_found`.
Initialize a new session, as the MCP rules say.

Before you send a pending tool call again, check its outcome.
After the old process ends, take its unfinished workers with `worker_adopt`.
Some gateways were started by releases up to 0.2.0. Such a gateway needs one ordinary restart first.

The bearer of a managed gateway stays the same. `dot_bridge gateway token` prints it for a client that reads it by command. Keep it out of logs.

### Limit the conversations of one client

Give each client a bearer of its own. Put it alone in a token file with its own name.
`dot_bridge serve --token-file client.token` names that bearer `client`. Repeat `--token-file` for more clients.

The bearer of a managed gateway has the name `managed-token`.
Raw tokens and multi-entry files still work without a file-based client name.
For per-client limits, use separate single-entry files with distinct stems and distinct bearers.
A managed gateway's clients all present the same managed token. To distinguish friends on a pool,
use the named standalone pool and token files in the bridge manual's 'Pool consent and cost' section.

A streaming machine request waits in order when its client share is full.
Send `X-Dot-Bridge-Limit-Wait: 0` to receive the refusal immediately.

Run `dot_bridge usage --by client --since 24h` for requests, refusals and measured tokens per client and UTC hour.
The report reads retained gateway access logs in the selected profile.
Refusals count HTTP 4xx responses except disconnects, and metered requests have at least one measured token count.
A hedged request counts only the tokens of the try that answered. The account ledger has both.

In MCP, call `dot_analytics` with `group_by="client"` and `since="24h"`.
An authenticated HTTP caller sees hourly counts for its own token-file name.

Run `dot_bridge gateway share set --client NAME --max 3` in the profile of the gateway.
Use `--account PROFILE` for a member's Dot conversations. Client limits apply across both credit types.

For all capped models together, use `dot_bridge gateway share set --codex --max 3`.
Start the pool with `--allow-codex-credits --codex-model MODEL`. Repeat `--codex-model` for each further model.
Removal or expiry closes admission for new Codex conversations. Running turns keep their places.

Either name has 1 to 128 ASCII characters. Use letters, digits, underscores, periods or hyphens.

Choose a whole number from 0 to 9223372036854775807 for `--max`.
By default the limit lasts until you change or remove it.
Use a future ISO 8601 time with a UTC offset for `--until`.

For four members with two Dot slots each, a maximum of four conversations caps one client at half the
nominal slot count. It limits new admissions without reserving capacity. Member availability and active visits can reduce
what the client can start. To give another client two and close a third to new conversations until tomorrow,
replace MIDNIGHT with tomorrow's date and time including your UTC offset, then run in the gateway profile:

```sh
dot_bridge gateway share set --client a --max 4
dot_bridge gateway share set --client b --max 2
dot_bridge gateway share set --client c --max 0 --until MIDNIGHT
```

Expiry removes the client cap. To give that client a positive cap instead, set the desired maximum.

See all limits with `dot_bridge gateway share list`.
End one with `dot_bridge gateway share remove --client NAME` or `--account PROFILE`.
A change applies to the next turn. No restart is needed, and a restart keeps the limits.

A client or Dot account visit counts for three minutes. The time starts at its last admission.
If nothing of the conversation runs, another one takes its place at once, the longest idle place first.
The same conversation can renew its visit within fifteen minutes. That holds even after the maximum falls to zero.
A zero account limit also suppresses Dot test turns. Codex places use separate timers.

Preview the change with `dot_bridge gateway share pause --account PROFILE --dry-run` in the gateway profile.
Remove `--dry-run` to pause both credit types. Choose one with `--credits dot` or `--credits codex`.
Add `--until TIME` for a future ISO 8601 time with a UTC offset.
Pausing the last available member in a saved pool requires `--allow-last`.
Add `--json` for a machine-readable result.

Running answers can finish, including pending tool calls on the original account.
New conversations use other open accounts on the same credits.
To continue elsewhere, send the complete conversation, including answers and tool results.
For account-bound environments and files, resume the original account.

Check `dot_bridge gateway status` for paused credits, running turns and unconfirmed work after a reader disconnects.
Run `dot_bridge gateway share resume --account PROFILE` to reopen both credits or select one with `--credits`.
Gateways using this version share the setting across restarts and graceful handoffs.

Earlier versions can close new Dot conversations through their ordinary zero limit.
A temporary pause preserves any older cap that must outlast it. Use updated gateways for full pause enforcement.
The pause leaves direct MCP connections and apps with separate sign-ins unchanged.

A full client share returns HTTP 429 `gateway_share_limit`. At a full Codex share or Dot account, requests wait.

Check `max`, `until` and `retry_at`. Follow `Retry-After` when present. An indefinite closure has no Retry-After.
Ask the gateway operator to reopen admissions.

Set the longest wait with `--limit-wait` from 0 to 86400 seconds (default 4500).
Use zero or send `X-Dot-Bridge-Limit-Wait: 0` to decline the wait. A number of seconds from 2 makes it shorter.
A request without a stream waits too, without a sign of life. It leaves the queue when its client hangs up.
An indefinite closure without alternatives refuses at once.

The oldest waiting conversation gets that account's next place. This holds across gateways in the same profile.
Later requests cannot jump the queue. Disconnecting normally removes the request.

For a standalone listener on the gateway computer, run `curl -sS http://localhost:18426/healthz`
using the listener's port. While streams wait on a limit, `limit_wait` gives the count, earliest wait,
reasons and next check. A managed gateway reports this in `dot_bridge gateway status`.

The counts do not identify friends by name. Look for `event=limit_wait` in the access log for individual
waits. For an account share, `reason=account_full` and `waits_for` can identify the member indexes.
A waiting client can leave the stream open. The next check is an estimate of when the gateway can try again.

After gateway loss, retry the same conversation soon. Within 10 seconds of its last queue update, it keeps priority.
In `/mcp`, each session counts as one conversation of its client.

### Connect a client to a shared listener

Give each friend only their own bearer through a private channel. In the client's environment, load it
from private storage. These examples use port 18426. Choose the port of the listener or its SSH forward.

- For Codex, load the bearer into `FRIEND_TOKEN`. In the friend's client profile run
  `dot_bridge install-provider --port 18426 --env-key FRIEND_TOKEN --set-default`. It connects to the Responses API.
- For Claude Code or a Messages SDK, set `ANTHROPIC_BASE_URL=http://localhost:18426` and load the bearer
  into `ANTHROPIC_API_KEY` in a clean client environment. Select a model offered by the pool.
- With curl in a POSIX shell, read the raw token from the friend's single-line file and list the models:

```sh
sed 's/^/Authorization: Bearer /' c.token | curl -sS -i -H @- http://localhost:18426/v1/models
```

From a second computer with authorized SSH forwarding access to the gateway host, run
`ssh -N -o ExitOnForwardFailure=yes -L localhost:18426:localhost:18426 GATEWAY_HOST` there.
Keep that terminal open and use the same localhost URLs on the friend's computer. If its port is busy,
change the first port in the forward and in the client URL. Close the forward with Ctrl-C.

### Two gateways or two releases on one profile

A gateway takes its port before it opens any record. A second one that does not get the port changes nothing.
It names the process, version and start of the living gateway. A supervisor can leave that one running.
`/healthz` gives `version` and `started_at` to callers on the same computer. A release up to 0.2.0 gives neither.

Two gateways running this release can use one profile on two ports. Stop older listeners before sharing the profile.
A 0.2.0 listener can erase a newer response ID when it cleans up an idle conversation.
Send each conversation to one of them. Its gateway can end. The other one then goes on with the same worker.

A worker can be idle in the other gateway. A request for it waits three seconds.
It then continues from its full history on a new worker. While a turn runs there, it gets HTTP 429 `busy`.
Limits of `gateway share` hold only in a release that knows them. Give each gateway its own `--log-file`.

A newer version may have served the profile last. This release then refuses to start with `older_release`.
Version 0.2.0 does not check this.
To go back on purpose, add `--allow-older-release` once to `serve` or `dot_bridge gateway start`."""

CLIENTS = """## Images, documents and generated files

The default install includes Pillow, pypdfium2 and PyAV. PDF rendering and video decoding increase download and disk
size.

One new worker message can contain up to 32 source attachments. Size and decoded-media limits also apply.
A longer conversation can contain more. When rebuilt history exceeds the message budget, notices replace older attachments.
Repeated pictures can reuse a verified decode within the same caller scope.

Send Responses input_image with image_url and detail, or input_file with file_data.

Chat image_url takes an object with url and detail. Use inline data URLs or a scoped file ID.

CLI image input and view_image tool replies preserve order alongside text.

POST multipart file and purpose (user_data or image-only vision) to /v1/files.

Use the returned id in `{"type":"input_image","file_id":"file-ID","detail":"high"}`.

GET metadata at /v1/files/{id}, append /content for bytes and DELETE the metadata URL after use.

Authenticate every time with the same principal and account. Pool uploads use the first configured member and pin that
input.

Metadata includes a synthetic filename, MIME type, byte length, SHA-256, purpose and creation and expiry times.

Server memory holds 256 files or 128 MiB for one hour at most. Restart clears them.

Deletion cannot recall resolved inputs or upstream copies. Re-upload generated files to use them as new input.

One message can hold 32 source attachments and 40 converted media parts. Keep each stage within 8 MiB per part and
32 MiB total. A Messages user message shares these limits across its tool results and other content.
A new worker gets the newest attachments that fit, with a note in place of each older attachment omitted for size.

Across the request, expanded attachment bytes must fit the gateway's `--max-body-mib` setting (64 MiB by default).
A 413 error reports the expanded size and limit. Shorten the history or reduce the attachments before retrying.

Multipart overhead has 32 KiB extra. Validate strict base64, actual format and decoded dimensions.

Server paths, URI fetches and opaque binary input are refused. Use explicit managed storage for other formats.

PNG, JPEG, WebP and static GIF allow 8192 pixels per side, 16 MP each and 64 MP total.

The gateway runs one isolated decoder per processor, from 2 to 8. Set `DOT_BRIDGE_MEDIA_DECODERS` for another number.
Each decoder has 15 seconds and 768 MiB. An attachment waits up to 10 seconds for one.
For HTTP 413 `media_timeout`, reduce the resolution or length, or split the document.

Only trusted library callers can enable public HTTPS, pinned per hop on 443 with three redirects, ten seconds and no
proxy or credentials.

UTF-8 text passes directly. PDF conversion accepts up to 40 pages per file and 1 MiB of labelled text.
Keep converted media within 40 parts and 64 million pixels in total.
Each page adds a PNG up to 2048 pixels per side at up to 2x scale. Long documents share the pixel budget.
For HTTP 413 `media_too_large`, check the budget and split the document across requests.

ASSUMED for planning, 36 pages at 1171 by 1516 pixels can add about 64,456 input tokens per recipient.
This estimate uses one token per 32 by 32 patch and 520 text tokens. Check actual usage for your model.

MP4 and WebM allow 60 seconds, 1800 frames and one billion decoded pixels.

Conversion discloses up to eight timestamped samples and any mono 16 kHz WAV.

PCM WAV and MP3 allow 120 seconds total. Use managed storage for audio until transport support is verified.

Worker input.values uses image.image.url and detail. Dynamic tool results use inputImage.imageUrl.

Use a client function such as render_chart or a managed render. Native generation requests stay disabled pending route
and billing evidence.

The passive values.enums probe classifies imageGeneration shapes without testing entitlement. Codex media and
generation have fixture coverage only.

A verified inline result produces a Responses image_generation_call, including image-only replies.

Streamed items progress through in_progress, generating and completed. Recovery deduplicates turn and item IDs.

The bridge never opens returned host paths. Truncated item history can fail with stream_lost.

Chat requires `x-dot-bridge-artifacts: references` for file_id entries in message.artifacts or delta.artifacts.

Messages returns authenticated download links.

Version 2 bindings hash ordered roles, call IDs, bytes and detail. Changed images break prefix reuse.

Resend complete history without previous_response_id after migration. Trimming keeps tool pairs together.

Bindings retain worker_key and emitted image digests. Generated bytes stay out of persistent receipts.

## Claude Code and Messages

For the managed launcher, see "Claude Code on Dot credits" above.
For manual SDK clients, set ANTHROPIC_BASE_URL to the gateway origin without /v1.
Inject ANTHROPIC_API_KEY from private storage into a clean child.

Use hosts.claude_env and pin ANTHROPIC_MODEL plus the default Sonnet, Opus and Haiku models.

Keep keys out of arguments, logs and MCP configuration. Remove competing credentials.

Choose an offered model or explicitly map it in .dot_bridge/model-aliases.json, for example
`{"claude-sonnet-4-6":"DEFAULT_MODEL"}`.

Try `claude --bare -p --model claude-sonnet-4-6 --tools Read --allowedTools Read -- "Read a.png"`.

SDK clients use messages.create or messages.stream with positive max_tokens.

POST /v1/messages accepts ?beta=true and anthropic-version `2023-06-01` or `2026-10-21`.
Messages and count accept Bearer or x-api-key. When using both headers, supply identical helper values.
The gateway rejects conflicts and repeated headers.

X-Claude-Code-Session-Id scopes the conversation. POST /v1/messages/count_tokens estimates input without submitting a
turn.

The count endpoint checks models and aliases without claiming a receipt, reserving a worker or billing a turn.
Without a catalog, the generation route checks syntax only. Room routing keeps its own model rules.
Estimates use roughly four characters per unit with framing and 1600 per rendered image.

Usage separates uncached input, cache reads and writes, and cumulative output. Missing counts carry estimated=true.

Send text system blocks, images, documents and input_schema tools. Choices are auto, none, any or a named tool.

Preserve parallel IDs, nested tool_result media and is_error. Return every result once. disable_parallel_tool_use
limits replies to one call.

SSE carries message_start, indexed blocks, text or JSON deltas, message_delta and message_stop. After headers an error
ends the stream.

The claude-code-20250219 and `interleaved-thinking-2025-05-14` betas cover client tools and display summaries.
`context-management-2025-06-27` supports only clear_thinking_20251015 with keep=all.
`effort-2025-11-24` maps output_config.effort. `thinking-token-count-2026-05-13` and cache_control are advisory.

Exact budgets, compaction and unsupported edits fail validation.

Enabled thinking defaults high. Adaptive uses catalog defaults.
Claude Code can send `thinking-display-updates-2026-08-18`.
For signed summaries, set `thinking.display` to `summarized` or `updates`. Use `omitted` to suppress them.

Signed thinking covers only display summaries scoped to principal, model and session. Process signatures expire on
restart.

Replay verifies then drops them. Stop reasons include end_turn, tool_use, max_tokens and stop_sequence.

Up to 32 stops of 1024 characters apply across chunks. The cap charges one unit per UTF-8 byte and can stop early.

Tool batches remain whole. Use origin-form paths without fragments. Token counts never start workers.

An attached document stays an attachment after text conversion, including inside tool results. It cannot enter a
persistent room through worker fallback. Choose the target and files explicitly with room_attachments.

## Retry identity and local titles

Use Idempotency-Key for a retry. Next in priority are a turn ID and a request ID distinct from the conversation.
The gateway checks the signed-in account before lookup. Changing accounts requires fresh clients.

Keep the same session, input, tools, output limits, stops, thinking and wire format.
For automatic retries, supply Idempotency-Key or stable session and turn IDs on the first request.
Without a retry identity, repeated requests normally run independently.

After a stream breaks, repeat the identical keyed request promptly to resume the original worker turn.
Outside worker environments, a new user message stops the disconnected turn before the next one starts.
After five minutes without a reader, the gateway checks those turns and tries to stop any still running.

This deadline survives a gateway restart. Completed answers remain available for replay.
If the gateway stopped the turn, repeats receive HTTP 410 `reader_timeout`. Send a new message in the same conversation.

With --hedge-first-output, matching worker streams can share a live response in the same explicit conversation.
This exception requires a conversation header, no tools and environment mode none.
A service policy refusal on either worker cancels the other. A reader may already have received text.
A saved refusal suppresses later races for matching input or conversation across restarts.

Receipts contain private responses and recovery metadata. Generated image bytes stay out of receipts.

For an unknown submission, wait the number of seconds in `reconcile_after` or `Retry-After`.
Retry only with the original identity on the same owner. Check unkeyed work before sending more.
The gateway checks the original worker before it sends anything again.
Run `dot_bridge replay status --codex-home HOME` for pending references, ages, phases and remote evidence.

Run `dot_bridge replay resolve REF --codex-home HOME` to clear verified non-admission or request recovery.
Retry the original request after recovery_requested. `--confirm-not-admitted` requires verified non-admission.
If resolution reports `blocked`, check the original turn and tool results. Never resend on missing evidence.

If the gateway crashes after recording an uncertain submission, it checks the original turn before continuing.
The gateway keeps the receipt while earlier environment work is known to be running. Other unattended submissions keep their 24-hour recovery window.
A warning shows when the work was submitted and when the gateway last observed progress.

Even after an hour of silence, use `dot_bridge replay stop REF` to preview an explicit stop.
Repeat with `--yes` to request the stop. Check the original result if the service cannot confirm it.
If the service no longer shows a turn that the bridge asked it to stop, this conversation stays closed. Start a new conversation.

For independent work, start a new conversation without a worker environment. Use a regular model and the header `x-dot-bridge-environment: none`.
Retrying a warning leaves the running turn alone.

The gateway reserves eight reader slots beyond producer capacity. A full reader pool can still refuse joins.
Stored replies and joins appear in the access log as local work without billing.

Identical streaming retries join the running request on the same gateway. Keep the same request key.
With hedging, identical concurrent tool-free requests in one explicit conversation can share the winning stream.

After the last reader leaves, an identical retry can rejoin the live stream for 12 seconds.
The gateway then detaches the reader. That interval counts toward the five minutes for recovering the original turn.
Responses sends response.in_progress and Messages sends ping during silence. A missing terminal means delivery failed.

For a quiet continuation after a tool call, the gateway keeps the started turn attached.
On retry, recovery can wait up to 45 seconds within the request deadline for that turn's answer.
If you receive HTTP 409, check the original result and `dot_bridge replay status` before resending.
Keep the same owner and retry identity.

Every 45 seconds without an event, the worker checks the original turn.
A running turn continues. The worker reconnects a lost attachment and delivers confirmed results or errors.
Three consecutive missing or unreadable checks trigger recovery. A running result or turn event resets the count.

A background tool can report progress and later report completion with the same call ID.
Send the later output in the conversation as usual. The first result answers the tool call.
The worker sees each later output, also an error or an attachment, as a message in the conversation.
The Messages API accepts a later `tool_result` in the same way.

While the call is still open, a success and an error for it in one request are refused. Send one result.

For HTTP, set `--worker-turn-timeout` on `serve`, `gateway start` or `gateway configure --port PORT`.
The default is 14,400 seconds of worker time. Client tool waits have a separate limit.
Hedge branches share one request deadline. The gateway interrupts timed-out turns and names the limit in the error.

MCP workers use the assignment's `timeout_s`. A `worker_wait` timeout ends only that wait.

For a missing tool pause, the gateway checks up to three times. Each wait takes up to five seconds.
Backoff adds up to six seconds. Worker acquisition and service calls can take longer.

The gateway checks an uncertain submission up to three times. It waits two seconds, then four.
After 20 seconds it skips further backoff. A lost tool reply can add a one-second retry delay.

Live retries share frames only in the same gateway process. Another lock owner can cause a conflict after five seconds.
A local Attach refusal can trigger two waits within 20 seconds. A shorter request deadline takes priority.
Check `rpc_method`, `grpc_status`, `cause_class` and `operator_action` in the access log.

It can redeliver results for verified open calls or rebuild once from a full client transcript.
Automatic rebuild excludes abbreviated requests and server-side actions such as managed work.
Check replay_outcome in the access log.

For explicit tool-free title requests, the gateway can return a local title from the first user text in JSON or SSE.
Structured output honors the title and optional description bounds. The access log separates title_generation,
title_fallback and title_rename. Rename stays unknown when the client owns persistence. A visible title or a
transport upgrade gives no evidence of free generation.

## Pool consent and cost

Keep provider dot_bridge. Pooling is off by default. For distinct users of one Business workspace, use profile names
or aliases from CG_PROFILES_CONFIG or ~/.cg_profiles.json. Each must resolve to one distinct signed-in home.
Check the resolved names, homes and auth_exists with `dot_bridge profiles --json`. In a custom registry,
`profiles` is an object keyed by name. Each entry can set `codexHomeDir` to its home.

On failover dot_bridge sends conversation history to the other account as that user's private thread.
The bridge does not publish a shared thread to the workspace.

Run `dot_bridge pool create business --members p1,p2 --same-workspace --share-history` in the gateway home.
This adds consent to .dot_bridge/dot-pools.json for the managed gateway's authenticated principal.
When idle, run `dot_bridge gateway stop`, `dot_bridge gateway configure --dot-pool business`, then
`dot_bridge gateway start`. Use `dot_bridge gateway status` for member limits, resets and recent requests
(newest first). To disable, use the same stop and start sequence with `dot_bridge gateway configure --no-dot-pool`.

For a standalone listener use `dot_bridge serve --pool-profiles p1,p2 --share-history --pool-slots 4 --token-file TOKEN_FILE`.
Give `--pool-profiles` at least two distinct profile names. Use it with `--share-history` and one unbound bearer.
The pool lists models from its members even when the gateway home has no sign-in.

For new Dot conversations the listener prefers the eligible member with room whose estimated window ends first.
Replace p1,p2 with profile names. Replace TOKEN_FILE with a private file containing one unbound bearer on its own line. The gateway saves its pool for restart and replay inspection.
`--pool-slots` accepts integers of 1 or more. It limits concurrent requests per member separately for each credit type.
Without it a member serves 8 at once for each credit type. If you open places with `gateway share set --account` or
`--codex`, their number decides instead, and a message beyond the last place waits for one.
With `--credits`, a number that you set with `--pool-slots` counts for both credit types together.

Without places and without `--pool-slots`, the ninth message at once on the Dot credits of an account gets HTTP 503
after about two seconds: `No compatible Dot worker is available. Retry shortly.` It does not wait. Beyond about 40
messages at once a gateway answers 503 `Server busy: too many concurrent requests` at once. This room has no option of
its own. It grows with the places that you open and with `--pool-slots`. `--pool-slots` is an option of `serve`.

It identifies seats of one workspace by user. Codex credits need a model name and a number of their own, see below.
Existing standalone grants still work with `dot_bridge serve --dot-pool dev`.
Use `dot_bridge quota --all-profiles` to see each profile's measured tokens and estimated usage.
For an immediate limit refusal on a streaming request, send the HTTP header `X-Dot-Bridge-Limit-Wait: 0`.

For users of one workspace, set `member_key` to `workspace_user` in the standalone pool entry.

```json
[{"id":"dev","members":["p1","p2"],"principals":["local"],
  "member_key":"workspace_user","share_history":true,"probe":false}]
```

For separate client limits, add this entry to the array in the gateway home's `.dot_bridge/dot-pools.json`.
List all four profile names in `members`. In `principals`, replace `"local"` with the three IDs for the clients.
Print the IDs with `dot_bridge gateway share grant --token-file a.token --token-file b.token --token-file c.token`.
Copy the returned `principals` array into the pool entry.

Start it with `dot_bridge serve --dot-pool dev --pool-slots 2 --token-file a.token --token-file b.token --token-file c.token`.
The pool grant uses the token IDs. Share limits use the filename stems. When rotating a raw bearer, replace
its ID in the grant and its private token file before the graceful restart. Give the client the new bearer privately.

Use a distinct signed-in home for each member.
If some members share a workspace and others do not, set `member_key` to `user`. `--pool-profiles` chooses the key by itself.

Consent shares instructions, history, tools, results and portable media.

Pools reject caller routing overrides, projects, rooms and fallback.

By default a pool spends only its members' Dot credits.
For a managed pool run `dot_bridge gateway configure --dot-pool business --allow-codex-credits --codex-model MODEL`.
Use `dot_bridge gateway configure --no-codex-models` to clear the list.
Run `dot_bridge gateway restart --graceful` to apply saved settings while older requests finish.
The scheduled start uses the same settings. Programs keep using `dot_bridge gateway token`.
Check the active and saved models with `dot_bridge doctor`.
For a standalone pool, add `--allow-codex-credits --codex-model MODEL` to `dot_bridge serve`.
Repeat `--codex-model` for more models. The gateway matches the resolved model name.

A named model uses Codex credits unless you assign Dot credits to specific members.
Add `--dot-model-member MODEL=PROFILE` for each member that should serve that model on Dot credits.
Other members serve the named model on Codex credits. Other models use Dot credits.
The gateway selects an available member within these assignments. A refusal cannot authorize a new payer.

To let a pool go on with Codex credits when its Dot credits end, name a model for that case.
For any other order of the credits use `--credits` or `--credits-for`. One gateway uses one of the two ways.
Run `dot_bridge gateway configure --dot-pool business --allow-codex-credits --codex-fallback-model MODEL`.
This is off by default. Turn it off again with `dot_bridge gateway configure --no-codex-fallback`.
For a standalone pool, add `--allow-codex-credits --codex-fallback-model MODEL` to `dot_bridge serve`.

The pool starts a new request on Codex credits only if every member is limited, paused or switched off at the service.
A busy place, a missing sign-in, a lost connection or a model that Dot does not offer never changes the payer.
Codex uses the requested model if it has it. Otherwise it uses MODEL, and the answer names that model.
Another open Dot account of the pool always comes first.
Dot often accepts a message and then ends it with the usage limit. If that turn provably did nothing, the same message
goes on with Codex. A message that Dot did some work for, or may have, never runs on Codex credits as well. This holds
until its finished answer went to the client, and else for a week in a conversation, or for an equal message
without a conversation as long as a turn can run and one hour more. After its answer the same words are a new message.
An equal message whose turn on Codex got lost stays there for one hour only, for Dot may be open again.
A message whose answer from Codex got lost stays with Codex in the same way. Only when the conversation returns to Dot,
as described below, Dot can run it again.
A message that waits for the end of the Dot limit goes on with Codex as soon as a place opens, unless Dot returns
within a minute.

The conversation then stays on Codex credits. After 15 minutes without use it returns to Dot, if Dot is open and the
client sends its complete history. It returns at once if Codex cannot serve it. Each change starts a new worker from
that history. An open tool call stays where it began.

A new conversation with Codex starts cold. It took about 12,000 tokens before the first answer, most of them for the
instructions and tools of Codex: 23 very short messages, each a new conversation, took 280,000 tokens and 16 % of a
five-hour window on 2 January 2027.

There is no limit on these messages unless you set one. `--codex-daily-limit N` allows N per UTC day, over all gateways
of the home. 0 switches the step off, and `none` takes the number away again. Each message that Codex answers counts
as one, also each separate request of a program, like a title. One message can cost any amount. The result of a tool
call does not count, nor does a message that Codex refuses.
After the last one the pool gives the usual Dot refusal with the time of its reset, and says that the messages for
today are used. If every place on Codex credits is at work, the message waits for one. The same holds for the slots of
the accounts if you set their number with `--pool-slots` or `--worker-max`. Without these options the places alone
decide, and `gateway status` shows both numbers. If Codex credits are at their
limit too, the refusal names that time as well, or the next try if the service named none. A stream waits for whichever
credits open first within its time.
A conversation on Codex credits then returns to Dot at once if it can.
With a limit, a gateway that cannot read or write the count sends nothing on Codex credits.
`--allow-codex-credits` also lets programs start Codex workers over `/mcp`. They are not part of this number.

In the managed gateway the consent holds for the accounts that are members when you give it. A member that joins later, or a profile that signs
in with another account, serves Dot only. `gateway status` names it. Another pool needs the consent again.
To allow all present members, repeat `gateway configure` with `--allow-codex-credits`.
A gateway that runs writes its record again if something damages it. If a crash took that memory too, nobody pays with
something that nobody chose. Codex credits need the record and the saved settings, and Dot credits the saved settings.
If that leaves nobody, as in the mode `subagent`, the gateway runs and refuses each message. The answer, its log and
`after_crash` in `gateway status` name the cause and the one command that repairs it.
In a standalone `serve` the option holds for every member, also for one that joins later.
Release 0.2.5 and earlier do not know these settings. After going back to one, run `dot_bridge gateway start` once.
The pool then uses Dot only.

While Dot is still open, `gateway status` shows `expected_at` under `codex_fallback`. This is an estimate of when the
last Dot account is full at the pace of the last hour. It takes the usual full window of each account, for
the service names no size. Without such a time the field is missing. Nothing decides by it.

`dot_bridge gateway status` shows under `codex_fallback` if it is on, when it started, how many messages Codex answered
today for each reason, and with a limit how many are left. Each answer names its payer in the header `x-dot-bridge-billing` and the reason in
`x-dot-bridge-fallback-reason`: `limit`, `paused`, `switched_off`, or `continuation` for the next messages of a
conversation. The access log has both as `billing` and `fallback_reason`.

Codex places start closed. Run `dot_bridge gateway share set --codex --max 3` in the gateway profile.
All members share that cap for Codex conversations. Dot conversations use the member's account cap.
Changes take effect without restarting.

Zero, removal or expiry closes new Codex admissions. Existing conversations can continue while holding a place.
A turn keeps its place while running or waiting for tools. Then the place stays reserved for its conversation for one
minute, or for fifteen after a failure. But if another conversation needs a place, it takes the longest idle one at
once. The conversation that lost it goes on with the same worker when it gets a place again.
After detection of gateway loss nobody knows if the turn ended, so its place stays taken for fifteen minutes.

If every place is at work, requests wait in arrival order up to `--limit-wait`. A waiting stream can move to a
member with room. If all credit windows are full, it can wait for one to open.

The pool reports its earliest eligible retry. A refusing member can have a later reset.
An indefinite pause removes that member from the calculation.
For a timed pause, the member must wait for both the pause and the credit window to end.
An early reset leaves the pause in force.
Run `dot_bridge status --json` for the local count and earliest check under `gateway.limit_wait`.

During a wait, a named pool picks up added members from its existing grant.
Changing the principals, removing members or changing a routing rule requires restarting the listener.
A listener started with `--pool-profiles` uses the list supplied at startup.
Machine status shows the credits and updates the recheck time while the stream waits.

`gateway status` shows under `limit_wait` how many wait, since when and for what (`codex_full`). A request without a
stream waits as well. Send `X-Dot-Bridge-Limit-Wait: N` to wait at most N seconds, from 2, or 0 to decline.
When the wait is over, the answer is HTTP 429 `gateway_share_limit`. Follow `Retry-After` when present (at most 60 seconds).
A closed cap has no Retry-After and no queue. Ask the gateway operator to reopen admissions.

A full credit window returns HTTP 429 `usage_limit_exceeded`. Another member may take the next portable turn.
The pool skips that account until reset, with a minimum scheduled delay of one minute or fifteen minutes without a reset.
A successful turn clears the refusal early.

Two consecutive open usage readings at least five seconds apart let one real request try early.
The pool keeps the refusal until a turn succeeds or the deadline passes.
While requests wait or receive this refusal, gateways sharing a home can check usage once every five minutes.
The gateway sends no Codex test turn.
Send `x-dot-bridge-force: 1` for one try through the recorded limit. The operator's cap still applies.

Run `dot_bridge recovery status --json` to find the account fingerprint, refusal time, deadline, reason and reference.
Preview one removal with `dot_bridge recovery clear REF`. Add `--apply` to clear that same refusal.
The MCP tool `dot_quota` shows the selected account's refusal under `codex.recorded_limit`.

Local cap and recorded quota refusals before dispatch report `x-dot-bridge-billing: none`.
The per-user file `~/.dot_bridge/accounts/codex_limit.json` stores account refusals. Its `.lock` file serializes updates.
The adjacent `codex_checks.json` shares the lock and records usage check times.

While that lock is busy, `codex_pending/` records closed readings and completed retries. The next journal access applies them to the matching refusal.
The pool stores separate routing records and locks under `D/pools/*/codex/`, inside the gateway profile's bridge directory.
Models with member-specific credit assignments keep their routing records under `D/pools/*/credits/`.

For Dot credits, a named pool prefers the least busy eligible member, then the least recently used. With `--pool-profiles`,
those rules break ties after the window estimate. A member with an unknown window comes before one at its
estimated limit. The default is eight slots per member, or the places that you open for it, and one second of queuing.

MCP ownership stays separate. Environments, unanswered calls and scoped files stay pinned.
A continuation can move when its member is blocked and another has room.
Send the complete portable history, including the call and its result.

A conversation keeps the context window that it began with. A member that offers the model with a smaller window
is passed over while another one can serve. If only smaller ones are free, a history that fits goes on there. The
header `x-dot-bridge-context-window-reduced` then names both sizes, for example `872000-to-272000`, and so does
`context_window_reduced` in the access log. A longer history waits for a member that can hold it, up to `--limit-wait`.

If no member can hold the whole history, a new worker can start without the oldest entries.
The response header `x-dot-bridge-history-entries-omitted` gives their count. The access log calls it `history_entries_omitted`.

If a client resends its user messages but omits the assistant replies, the conversation stays on its account even when that account is full.
To allow a move, send both sides of the conversation, including attachments and tool results. With the Responses API, use `previous_response_id` to continue on the original account.
If the client replaces earlier messages with a summary, another member can use it when the original worker would also start fresh.
For `pool_replay_required`, send portable history without `previous_response_id`.

The gateway skips members with a recorded worker block when work can move.
A portable turn can move after a confirmed quota rejection or a proven empty model refusal before output.
Once answer content has streamed, a quota refusal closes that stream. Retry with full history.

When a Dot worker limit is due for a check, the gateway sends its own small test turn.
If the check is inconclusive, a later request may establish the member's state.

Honor Retry-After on 429 or 503. After pool_uncertain, retry the same request. For pool_replay_required send complete
paired history within 64 MiB.

After 2 consecutive confirmed turn failures, the gateway can replace a broken thread using complete history.
An unresolved tool call stays with its worker. Repeating the same request allows only one replacement thread.
If parallel tool replies lose their acknowledgement, repeat the request with the original calls and results.
The bridge can deliver outstanding results without rerunning completed calls.

If the final text item is missing, the bridge checks the original turn history for the answer.
When the service rejects an oversized tool result, the worker can receive a short notice and continue.

A lost answer blocks only its own conversation. While the member can find the turn, a repeat follows it there.
If nothing was sent or the turn is over, the conversation goes on at once.

A turn that nobody can verify gets 20 seconds. It gets 15 minutes if the service or the member does not answer.
Then the gateway interrupts it and starts anew from the full history on a free member.
The access log shows this as `isolated_rebuild` in replay_outcome.

If earlier environment work still runs, a warning names the original submission time and any observed progress.
The gateway keeps new requests and automatic repeats waiting for that turn to end.
Run the stop preview from the warning to review the effect of interrupting the turn.
When the service cannot verify earlier work, check its files before continuing.

Run `dot_bridge replay status` in the gateway home. It lists each open turn with its member and the next command.

Private SQLite affinity stores hashes, bindings, generations, pending intent and health. Membership changes invalidate
aliases. Completed retry ownership is separate from the current conversation. Replay leaves that pointer unchanged.

A retry lock precedes the conversation lock and the member receipt. The index excludes prompts and generated bytes.
For generated images, retry can recover only the same active turn on its verified member.
If the turn cannot be verified, check the original result before retrying pool_uncertain.

Idle routes expire after 24 hours or 30 minutes for environments. Authentication failures quarantine the member.

After sign-in, an authenticated same-account read can clear quarantine. Restart alone cannot.
Optional probe=true requires environment-free workers and spends Dot usage on a sticky low-effort canary.
A cold or idle member serves the real request.

A recorded failure can trigger one recovery canary after backoff.
A successful probe can start the estimated 24-hour window. Shutdown cancels probes.

Failures back off from 15 seconds or 420 after repeated quota, up to 3600 plus 20 percent jitter or longer server
delays.

Check `reset_at` for a recorded worker clock. Without one, `retry_after` can reflect bridge backoff.

Opt in with `--hedge-first-output 8` only with approval for extra Dot spend.
A silent primary keeps sole ownership of its request. A spare may submit after the service ends the primary with an overload before output.

A slow first output or overload in the previous 20 minutes can enable one spare reservation after eight silent seconds.

Only fresh isolated tool-free Dot turns without environment, retry or fallback qualify.

An immediately ready same-account spare shares the primary's deadline. A policy decision ends the request.

When a spare has submitted before headers, x-dot-bridge-hedged is 1. Disconnect cancels outstanding work. Startup retries
guarded archive receipts.

Use `dot_bridge analytics --group-by surface` or `dot_bridge usage --offline --source bridge --by account`.

Use `dot_bridge stats --group-by client --surface responses` to compare client families on one surface.
Filter with --client. HTTP analytics accepts client and surface. Client family is advisory and limited to codex,
claude, dot_bridge or unknown.

Missing account evidence is unknown. A hashed client home joins unique winners
to local records. Ambiguous overlaps remain separate. Missing loser diagnostics set metadata_incomplete.

The member ledger hashes account, pool, logical request and physical call IDs.
It records reason, winner and first-event and first-output times.

Totals include loser costs and one selected outcome. Inspect `attempts`, `attempt_statuses`, `loser_tokens` and
latency.first_output.

Probes are separate. Only winners match rollout responses.

## Room visibility

Only direct authenticated room turns accept
`"room_attachments":{"room_id":"ROOM","project_id":null,"file_ids":["file-ID"]}`.

Use the exact project ID for projects. Room retention applies even after partial upload failure.

Projects sharing a room share visibility. Attachments do not establish vision support.

Room downloads can use pinned HTTPS subdomains of oaiusercontent.com without credentials, redirects or proxies. Dot
can re-encode images.

Return one nonce-bound call or a calls array of up to eight independent calls, one with parallelism disabled.

The client executes validated calls. Duplicate keys, stale nonces, invalid schemas and partial batches fail together.

Replies allow a single fence or label, 256 KiB and depth 40. Local references and bounds use 16384 visits per call.

Remote references and regex assertions fail closed. One correlated punctuation correction may cost another persistent
message under the same deadline.

It preserves intent and nonce with a separate correction ID and no repeat attachments. Keyed requests bind the
principal, account, target, project, validated uploads and payload. Batch position distinguishes identical calls.
The private room-replies folder keeps one receipt per key with post and ordered reply digests. If proof is missing or
mismatched, check the room before using a new key after room_send_uncertain. Downloads require identity encoding.

## Offline wire checks and credential care

Run `dot_bridge doctor --wire-test --json` for installed Codex and Claude Code in disposable homes.

Try `dot_bridge serve --force-plane echo --port 0 --token-file FILE --echo-fixture summary`.

Use dedicated unbound credentials on loopback, including health. Echo reports route echo and billing none.

It has no profile, live fallback, tools executor, file API or MCP.
Use echo to check client wiring. It skips pool admission, client share limits and the gateway access log.
To load a changed token file in echo mode, stop the foreground listener and start it again.

Text returns ECHO_OK. Tool accepts only dot_bridge_echo_fixture with empty arguments. Never bind a real action.

Media uses a fixed PNG. Error returns 500. Rate-limit and unavailable return 429 or 503 once per principal before
success.

Doctor reports last_refresh_days, last_refresh_status and last_refresh_advisory. Age cannot predict sign-in lifetime.

Unknown timestamps or clock skew suppress rotation. Check the clock before retrying.

Use `--idle-refresh-days 7` on serve or managed gateway settings to require seven days of age and observed inactivity.

Default off. Disable with `--no-idle-refresh`. Restart to apply saved settings and restart observation.

Observation covers this process per home. Checks use jitter and locked generation checks, with transient backoff from
one to 24 hours.

Direct OAuth requires separate permission. Reauthentication stops maintenance until restart. Shutdown waits for issued
rotations.
""".replace("DEFAULT_MODEL", DEFAULT_MODEL)

COMPUTE_ONLY = """## Compute only with native subagents

Run Claude Code or Codex CLI on your PC. Use its own model provider, also for its native subagents.
A gateway with turn route `dot_worker` uses Dot workers for model calls.

The commands below only start a draft. They give no task to a Dot worker. Use the same profile throughout.
If the private compute configuration needs setup, create it once. This command also publishes it:
`dot_bridge configuration create --compute-configuration "dot-bridge compute"`.

Before allocation, check these points:

- The selected member profile is signed in.
- Its computer inventory is reachable and complete.
- The private configuration has a verified publication.

Without a local tailnet credential, a guest starts without enrollment. See the tailnet setup guidance to join later.
Set `DOT_BRIDGE_TS_CREDENTIAL_FILE` to the credential file. The launcher, the maintenance timer and the cleanup
process need it.

If enrollment returns HTTP 403, ask the operator. The operator checks tag ownership and permission to issue auth keys.
R8 needs a fresh profile timer tick. Use an installed OpenSSH client for the SSH steps.

1. Check `dot_bridge compute list --json`. On an occupied slot, read `holder.handle`, `holder.profile` and
   `holder.kind`. Leave an unverified holder alone. Check `acquired_at` and `owner_liveness` before using the
   reported `inspect_command`. To review a previous sign-in, run `dot_bridge compute reservations` in the holder's profile.
   - Use a separate lease per subagent when draft slots permit.
   - Otherwise the subagents share one guest. Give each a separate tmux window and output directory.
   - Put each output directory under `outputs`, the default checkpoint path. Or declare it at allocation.
   - Choose one owner for the shared lease. After all windows finish, the owner checkpoints and closes it.
2. The owner runs `dot_bridge compute up dev --ttl 2h --json`. Save the returned `handle` as LEASE
   immediately, including on partial setup. Replace LEASE in the commands below with that handle. Or use the name dev. Wait for `state` to be `ready`. On failure, read `reason`,
   `detail` and `next_argv`.
   - For a stale publication, use `dot_bridge configuration verify --compute-configuration "dot-bridge compute"` to get
   the current
     recovery step. If publication used a custom guest inbox, verify with that inbox. Do this before any update.
   - Correct the reported credential, timer or trust prerequisite first. Then resume the same handle.
   - Stop if the cause is unclear. Keep the handle for cleanup. A refusal can leave a lease allocated.
   - Read the proposed action before running it. In PowerShell, with the parsed receipt in `$receipt`,
     use `$exe, $arguments = $receipt.next_argv` then `& $exe @arguments`. This preserves the selected
     profile and paths containing spaces.
3. Run one command with `dot_bridge compute ssh LEASE -- uname -a`. The MCP tool for it is `compute_exec`.
   - Write the OpenSSH file once with `dot_bridge compute ssh-config --output ./compute.conf`.
     Windows OpenSSH requires owner-only permissions for included files. The command sets them.
     A profile path can contain a dollar sign or an ampersand. Git's SSH can misread it. On Windows, use Windows OpenSSH then.
   - Run `ssh -F ./compute.conf dev.dbr uname -a` to use the file directly.
     For `ssh NAME.dbr`, add its `Include` near the top of your SSH configuration.
     The command shows the whole line. Take it as it is.

     On Windows the user SSH configuration is `$HOME/.ssh/config`. Check the effective configuration with
     `ssh -G dev.dbr`, then connect with `ssh dev.dbr`. Type `exit` to return to PowerShell.
   - The bridge keeps the names of later leases up to date. Keep the bridge route available if stock SSH fails.
     Install job tools in a separate work directory. Leave the verified snapshot and its executables intact.
4. Read `expires_at` in `dot_bridge compute status LEASE --json`.
   - Checkpoint declared outputs regularly with `dot_bridge compute checkpoint LEASE --json` and verify copies on
     the PC.
   - Before expiry, request more time with `dot_bridge compute extend LEASE --ttl 90m --json`. This requests
     90 minutes from now. Check the returned deadline.
   - If the lease changed during observation, request status again.
   - Files written in the last minute may be lost or empty. Run sync or fsync important files before an outage. On a warning or short grant, checkpoint immediately. Then retrieve the remaining files.
5. Always run `dot_bridge compute down LEASE --json` in cleanup. Do this also after a failed command. Do it too
   after an interrupted setup that returned a lease. Add `--yes` once you have saved what it lists as `unsaved`.
   - Direct cleanup reports `retirement.lease_absent`. A delayed or repeated cleanup can return `state=released`
     without that field.
   - Confirm the handle is absent with `dot_bridge --profile PROFILE compute list --json` for the original profile.
     A failed or incomplete list cannot prove absence.
   - If cleanup is pending, keep the handle. Respect the retry delay and follow the returned reap step.
   - An operation is incomplete until its result confirms it. Look for the release or the new deadline.

### Try a lease from PowerShell

Treat this as a separate walkthrough. Work in an empty local directory. It uses a new plain Linux lease
and Windows OpenSSH. It uses the currently selected signed-in profile. The profile may lack its private
compute configuration. Then use the creation step above once.

Choose an unused lease name and use it throughout.
Run one command at a time. Keep the handle if any step fails.

```powershell
$reply = dot_bridge compute up dev --plain --ttl 2h --json
$receipt = $reply | ConvertFrom-Json
$receipt | Select-Object state,handle,reason,detail,next_argv
```

Continue when the receipt says `ready`. The following commands create an input on the PC.
They upload it and read it in a job. Then they copy it back.

Both copies should contain the same line. All commands run from
PowerShell. Paths starting with `/workspace` belong to Linux.

```powershell
Set-Content -LiteralPath './lease note.txt' -Value 'hello from the PC' -Encoding ascii
dot_bridge compute copy './lease note.txt' dev.dbr:/workspace/lease-note.txt
dot_bridge compute job start dev --name check -- cat /workspace/lease-note.txt
dot_bridge compute job wait dev check
$LASTEXITCODE
dot_bridge compute job log dev check
dot_bridge compute copy dev.dbr:/workspace/lease-note.txt './returned note.txt'
Get-Content -LiteralPath './returned note.txt'
dot_bridge compute each --this-profile -- uptime
```

Wait should return 0. In the last response, inspect `machines` and `errors`.
`machines` shows the lease and its exit code. `errors` shows unreadable registries.
Without `--this-profile`, each includes leases of other profiles.

Quote a Linux shell expression on the PC. An example is
`dot_bridge compute each --this-profile -- sh -c 'echo $PWD'`.

```powershell
$reply = dot_bridge compute save dev './lease save'
$saveExit = $LASTEXITCODE
$save = $reply | ConvertFrom-Json
$save | Select-Object state,path,excluded,detail,recovery
```

Read `$saveExit`. A zero exit means a completed save. Inspect exclusions before retirement. With exit 2, inspect the
partial receipt. While the lease runs, copy anything else you need. With exit 1 correct the
reported cause before trying again.

You can test the offline snapshot on Windows. Use a WSL Linux distribution with Git, tar, sh and sha256sum.
Keep the entire save directory together. The following commands convert its Windows script path.
They restore into a new directory in your Linux home. The last command should print the original line.

```powershell
$scriptPath = wsl.exe --exec wslpath -a ($save.restore_argv[0])
$target = wsl.exe --cd '~' --exec mktemp -d './lease-restore.XXXXXXXX'
wsl.exe --cd '~' --exec sh $scriptPath $target ($save.restore_argv[2])
wsl.exe --cd '~' --exec cat "$target/workspace/lease-note.txt"
```

After verifying the files, run `dot_bridge compute down dev --json`. It may list unsaved files.
Answer no while anything you need is missing.

Verify every needed file first. Then confirm at the prompt, or repeat with `dot_bridge compute down dev --yes --json`. Use `dot_bridge compute list --json` in the same profile.
Check that the successful, complete inventory lacks the handle.

### MCP from a native subagent

Configure the client to start `dot_bridge mcp --tool-set compute` over stdio. Use one session throughout.

1. Call `compute_up(ttl="2h")`, replace LEASE with the returned handle and check `compute_status(lease="LEASE")`.
2. Once ready, call `compute_exec(lease="LEASE", argv=["uname", "-a"])` and check `exit_code`.
3. Create input.txt first. Put it in the configured file root of the MCP server. In PowerShell, run
   `Set-Content -LiteralPath ./input.txt -Value hello`. Use paths relative to that root. Try
   `compute_push(lease="LEASE", local="input.txt", remote="/tmp/input.txt")`
   and `compute_pull(lease="LEASE", remote="/tmp/input.txt", local="copy.txt")` with a new destination.
4. Use `compute_extend(lease="LEASE", ttl="90m")` before expiry and check `expires_at`. Follow `next` on errors.
5. Call `compute_checkpoint(lease="LEASE")` for declared outputs. Always finish with `compute_down(lease="LEASE")`
   (`yes=true` after saving its `unsaved` list) and verify removal with `compute_list()`.

If the session ends early, tell the owner. Do the same if the list is partial. Give the owner the handle and the
original profile. The owner then cleans up and verifies with the CLI.
"""

COMPUTE = (
    COMPUTE_ONLY
    + """
## Standalone compute and checkpoints

The shipped guest image retains a known limitation from 0.2.0.
Programs with very many memory areas can read incorrect data from a mapped file.

For a start-to-finish example of `compute copy`, jobs, `compute each` and offline save, see [Try a lease from PowerShell](#try-a-lease-from-powershell).
The sections below describe individual operations on a ready lease. Retirement ends that lease.

compute uses its own private configuration, `dot-bridge compute`, and never the worker configuration that managed
workers and released bridges share. Create and publish it once with
`dot_bridge configuration create --compute-configuration "dot-bridge compute"`. Numbered compute configurations such as
`dot-bridge compute 2` work with create, update, verify and compute up.

Start a UML draft with `dot_bridge compute up dev --ttl 2h --json`. Use `--plain` for the container SSH daemon. It
allocates a draft on that configuration, starts the lease's own key-only SSH daemon and the bundled relay, and runs
the R1 to R8 readiness checks over the owner portal.

Check `core_checks` for admission and `tool_checks` before running optional tools. R8 needs a current tick of the
profile timer. The result includes the handle, the checks and a profile-qualified `next_argv`. Without --json a
ready lease prints one READY line.

Open a shell or run a command with `dot_bridge compute ssh LEASE -- id -un`, or attach to tmux `main` with
`dot_bridge compute attach LEASE`.

A login needs a live proof of the lease: owner, container, host key, portal
and grant. A complete proof that the timer or another login made in the last 3 minutes stands for a new one. Bridge
limit (fixed): 180 s.

A refusal, a restart or a replacement that anybody saw ends it. If the portal does not take the connection, the lease
is proven again before the next try, so a replaced container is named. Programs (`--json`, MCP) always make a new
proof.

The pinned host key is checked on every connection. The portal's session is kept beside the
keys of the lease for at most an hour, readable by you alone.

OpenSSH is the default. To try a shared login for commands, run
`dot_bridge compute ssh LEASE --ssh-backend podssh -- id -un`.
For CLI and MCP commands, set `ssh_backend = "podssh"` under `[dot_bridge.compute]` in the profile's config.toml.

The first use downloads the pinned client, 35 to 61 MB, checks its checksum and says how large it is.
A version that no command used for a day is removed.
A short command can wait behind a large upload on the same shared login.
Set `podssh_reuse = false` in the same section for a fresh login per command.
The client waits up to 20 seconds to send a command through a shared login.
If the connection breaks after dispatch, the bridge never repeats the command automatically.

Each command checks the lease and host key again.
A command leaves only after the machine has answered. That costs one round trip more, 0.27 s at 285 ms. A command that
still waits on your PC never starts after `compute down`. One that is already on a slow line can start until `down` is done.

If the client is unavailable before dispatch, the bridge tells you why and uses OpenSSH.
If this PC is silent for about a minute, for example because a notebook sleeps, a login ends with exit code 255. A
program that prints to the login ends then. One that prints nothing runs on, and nobody watches it. So look on the
machine before you start it again, and use tmux or `compute job` for long work.

If a command may have run, check its result before repeating it. A command that a signal ended gives exit code 255 and the
name of the signal on stderr.

Shells, tmux, forwards, direct tailnet sessions, file transfers and saved SSH configurations keep using OpenSSH.
Choose `--ssh-backend openssh` for one command or set `ssh_backend = "openssh"` to switch back.

Each OpenSSH call starts a fresh process, whose ProxyCommand is `dot_bridge compute proxy LEASE.dbr`. It opens one
owner-portal WebSocket with the per-lease token, or the platform route. The relay behind the portal accepts at most
32 connections at once. A new boot with the same lease host key and workspace is a restart: the timer admits the
lease again and status shows `restarted`.

Another host key or workspace marks the lease `replaced`. It is never
reconnected. Automatic renewal stops, including an unlimited keep. Run `dot_bridge compute down LEASE` in the
owning profile to copy declared outputs and retire it.

If the copy fails while files may still be recoverable,
the timer retries during the remaining service grant. Repeat the command to retry now. To give up the final copy
explicitly, run `dot_bridge compute down LEASE --skip-copy`. Earlier verified checkpoints remain available.

After a restart status shows `lease_restarted` until all checks passed again. The timer repeats a pass that failed, at
first after about 2 minutes and then after longer waits. Bridge limit (fixed): 30 minutes. `compute up --resume`
starts a pass at once. `compute down` also copies the outputs of a restarted lease that is not admitted again.

`dot_bridge compute ssh-config NAME` prints a self-contained stanza for just NAME.dbr.
`dot_bridge compute ssh-config` prints a `Host *.dbr` stanza for ssh_config. Its KnownHostsCommand,
`dot_bridge compute known-host LEASE.dbr`, prints the pinned key, so stock ssh, scp and rsync reach a lease as
LEASE.dbr without a known_hosts file. A saved file names the installed command, so it stays valid after an update.

They get the same decision as `compute ssh`: nothing before the first full admission or after the proof is dropped.
The KnownHostsCommand of a connection accepts the proof that its ProxyCommand used for another 60 s. While the
service cannot be reached, a proof of the last 300 s is used, but only if it matches this lease, portal, host key
and boot.

For several profiles, run `dot_bridge compute ssh-config --all-profiles --output FILE`.
The command lists each running lease and writes a separate Host block for it.
If two leases share a name, the command adds the profile name and, when necessary, a number.

Use the printed names with `ssh -F FILE NAME.dbr`, `scp -F FILE NAME.dbr:PATH .` or `rsync -e "ssh -F FILE" NAME.dbr:PATH .`.
Quote paths with spaces. You can also put the printed Include line first in your SSH configuration.
Repeat after adding, renaming or ending leases. Only the marked section changes when you update the file.
Each entry uses the original lease handle, even if a new machine takes its name.

Logins, status, extend and keep never wait for a repair, a checkpoint or a timer visit of the lease. A command that
must wait, such as `compute down`, names the holder and since when. `compute up --resume` joins a running repair and
shows its steps. On an admitted lease it returns at once. A failed `compute proxy`, `known-host` or `ssh` prints one
line on stderr with a reason code.

The proxy repeats the portal handshake through a short failure. Bridge limit (fixed): 60 s, within its setup budget.
Nothing reaches the SSH stream before that decision. If the portal does not reach a guest, because its router or the
relay started again, the proxy first starts the relay for the router that serves now.

Any program can use `dot_bridge compute proxy NAME` as its connection. Its stdin and stdout carry the SSH bytes and
nothing else.

It ends with 0, or with the reason as the last line of stderr and one of these codes:
75, try again soon. Every fault of the network, of names, of a web proxy or of the service ends like this, and a
connection that is lost later, too. So does everything that ends without you: a guest or container that restarted
until the timer has admitted it again, a guest that does not answer, a container that the platform stopped.
77, the login, the portal or the lease refused, for example a replaced container or a guest that you stopped.
78, the name, the profile or this PC is wrong. After 77 and 78 another try fails too, until somebody changes something.

A silent portal is a lost connection. Bridge limits (fixed): 60 s, and 15 minutes while an upload waits for a guest or
container that stands still, if the relay does not say by itself that it lives.

Forward ports with `dot_bridge compute ssh LEASE -L 8080:127.0.0.1:80`, also `-R`, `-D` and `-N`. With the generated
stanza, stock ssh does the same on every route: `ssh -N -L 8080:127.0.0.1:80 dev.dbr` opens one port of the lease on
this PC, `ssh -N -D 1080 dev.dbr` opens a SOCKS port that reaches every port of the lease, and
`ssh -W 127.0.0.1:80 dev.dbr` connects stdin and stdout with one port.

A guest busy with heavy disk or CPU work can answer its checks late. Status
then reports `degraded` with the transient reason `cloud_env_busy`. The lease keeps its admission and last proof, and
the timer checks again after 30 s.

Once the guest answers, the lease is ready again without a resume. Checks use the host key pinned from the guest disk
at first boot instead of reading the disk image again.

`compute guest restart LEASE` proves the same guest and one login over the portal, and then says after how many seconds
a login works. So does `compute guest up LEASE` after a stop. The timer makes the other checks behind it, and a check
that fails closes the lease again. Without that first login the command ends and the timer admits the guest.
A login that names another route waits for its check.

`compute guest restart`, `stop`, `kill` and `up` and `compute down` go before the timer's own check. The command says
what it waits for, the timer ends its check at the next step, and it begins again later. A copy of the outputs that has
begun ends first. Only `restart` and `kill` cut it: the files stay on the guest's disk, the last verified copy stays on
this PC, and the timer copies again after the restart. MCP servers and gateways leave a lease to a timer that runs.
For write-heavy work such as test worktrees, prefer the guest's tmpfs (`/dev/shm`), which a restart clears.
Routes: the portal, `platform`, `tailnet` for an enrolled guest, and rendezvous by name.

An enrolled guest also offers `--route tailnet` after its node, key, login and transfers pass verification. A login
without `--route` takes the tailnet by itself, beside the others, when the portal and `platform` do not open. Use
`compute ssh LEASE --ssh-target container` for an interactive session on the separately pinned container daemon.

The route `platform` is the tunnel of the official client program, `codex tcp-tunnel`. It needs Codex 0.177.0 or later
on this PC, and neither the portal nor the relay. The platform's SSH server on port 22 of the container only passes
the connection on to the SSH server of the lease, where the pinned host key and the client key are checked as on every
route.

A login starts with the portal. If the portal is not open after 3 seconds, this route starts beside it, and it starts
at once if the portal refuses or cannot be reached. The first open one is used, and one line on stderr names the fault
of the portal. The next logins to that lease start with this route for 5 minutes, or until the portal opens again.

A login takes as long as over the portal. Choose this route yourself for one large upload: 64 MB went up with 46
Mbit/s, and with 25 over the portal (median of 3 each, and some uploads ran at 10 to 15). Several uploads at once were
faster over the portal, and downloads were the same. `dot_bridge compute ssh-config --route platform --output up.conf`
makes a file for it, and then `scp -F up.conf FILE dev.dbr:/workspace/` uses it.

After a failure this route is left out for 1 minute, and for twice as long after each further one. Bridge limit
(fixed): 10 minutes. `--route platform` selects it at any time, and `--route portal` only the portal. Status and ls
show its last use under `routes`, or null, and warn if a login used it because the portal failed.

Its tunnels never renew the login of the profile. They get the access key alone, in `.dot_bridge/tunnel` of the
profile, and only the bridge renews. If no other route passes an admission, the checks run over this one. Status then
says `portal_closed`, logins return to the portal as soon as it opens, and `compute up --resume` checks it again.

`dot_bridge compute connections off` ends all SSH connections of one profile and keeps new ones away until `compute
connections on`, for example while you sign in again. Other profiles go on, and so does the lease timer. A client that
keeps its connection gets exit code 75 meanwhile and comes back by itself.

NAME is optional, for a guest and for a plain container: 1 to 63 lowercase letters, digits and hyphens with a letter
first. Every compute command takes it in place of the handle, and stock ssh takes `dev.dbr`. A name that another lease
of the profile holds is refused with that lease.

In this version the bridge puts one lease on each configuration. That is its own rule: on 2 January 2027, 30 machines
ran at once on one configuration, and the service refused none. Without `--compute-configuration` a start takes the
first configuration of the profile without one: `dot-bridge compute`, then `dot-bridge compute 2` and so on. If none is
free, `--add-configuration` creates one more and prepares its image. A configuration stays until you delete it, so the
bridge never adds one without this option.

A fault of the moment, such as a server error, a lost connection, WinError 10035 or a partial list of computers, is
repeated on the same lease. Bridge limits (fixed): 5 tries of one step within about 30 seconds, 3 of the checks. The
request for a container is sent again only if it never reached the service, so one start never makes two containers.

A restart keeps the SSH key and the lease, and in almost all cases the disk. It ends running programs, background jobs
and /dev/shm, and a guest starts again from its disk. Status and ls say so with the time and the number of restarts.
Files written in the last minute may be lost or empty. Run sync or fsync important files before an outage.

On a plain
machine, run `sync` at build checkpoints without root. For a newly created or renamed file, programs should fsync the
file and its parent directory. New guest kits begin writeback after about five seconds. If only the bridge's SSH server
in a plain container ended, the timer or `compute up --resume` starts it again on the same boot, host key and workspace.

After each return the bridge compares two marks on the disk: the name of its workspace and the SSH host key. If both are
gone, the state is `new_disk` and the event is `machine.new_disk`. A compute command that names such a machine, or that
is about all machines, exits with 79, also if it did its part, such as `extend` and `keep`. `compute list` and
`compute top` show it and keep their exit code. `compute proxy` ends with 77.

The text begins
with "NEW DISK: everything that was on it is gone". No login, job or copy goes on there by itself. The timer keeps the
grant, so you decide: `compute down NAME`, then `compute up NAME`. Seen once in 50 restarts. Keep what matters elsewhere,
for example with `compute save`. `compute repair`, `copy`, `grow`, `guest`, `measure`, `quiet` and `unsaved` refuse there.

A machine that could never store a mark has nothing to compare. If its key is gone after a restart, the text says that the
disk may be new, the event is `machine.disk_unknown`, and `compute down` still looks for the outputs. In doubt a lease is
renewed.

The service can restart many machines in one evening. On 27 December 2026 it was 49 times on 14 machines, 3 to 72
minutes each, and most went away again after about 20 minutes. There is nothing to do meanwhile. The timer looks again
within 1 to 2 minutes, repairs a machine as often as it comes back while the grant lasts, and renews the grant also
while the machine is away.

It never replaces or deletes a machine. `dot_bridge events` tells the wave as one
`service.outage` and its end as `service.outage_ended`, beside the events of each machine. If the service refuses one
renewal for the moment, the reason is `renewal_refused`. The lease goes on, and the timer asks again after 2 minutes.

For matching failures within three minutes, `compute ssh`, `compute check` and `compute list` report the problem once.
Connection failures can come from the network of this PC or the service.
The message gives the last good contact and a time to try again. A key refusal or an expired lease still gets its own explanation.

The lease timer samples the fields used for renewal about hourly. Per account it can also make three read-only
checks per rolling day, plus three for failed renewals or confirmation. Matching observations at least 15 minutes apart
confirm an address, RPC, field or TLS change. A proxy-route TLS failure leaves the origin certificate unconfirmed.
Read the confirmed evidence in `doctor`, `compute top` and `compute list`. JSON and MCP inventory include
`service_drift` with the expected and observed values. The events feed records `service.contract_changed` and
`service.contract_restored` once per transition.
The timer sends credentials only to the configured endpoint. It records a redirect as evidence and never adopts its destination.
An expired sign-in, lost connection or temporary service failure does not establish a contract change. Commands read local findings.

Repeated portal checks reuse the existing portal keeper. They start one if it is missing.

The port of a machine can be another one after a new disk. Keep no copy of it in your own programs, and use NAME.dbr.
`compute proxy` reads the record at each connection, and a saved `ssh-config` file calls `compute proxy`. The door of a
share for another PC has a port of its own, which stays the same after a restart.

### How compute configurations are built

The bridge puts one lease on each compute configuration, so with this version several machines need as many
configurations. To make six more:

```sh
dot_bridge configuration create --count 6
```

Use positive integers for `--count` and `--at-once`. With `--count`, the command chooses free names and waits for completion.
Omit `--compute-configuration` and `--no-wait` in this mode. The default concurrency is eight images. One image usually takes 6 to 10 minutes.

A temporary capacity refusal allows at most 5 tries per image, including the first.
After two consecutive build failures, queued builds stay unstarted. Active builds finish.
For a partial batch, use the command in `next_call` to request the missing count.
Read `tries` for the count of tries, `waited_seconds` for retry delays and `stages` for time spent building.

`dot_bridge compute up a b c --add-configuration` makes the missing configurations in the same way. Before anything
starts it says how many configurations are free. A start with a guest takes 5 to 9 minutes
after that.

Each configuration gets an image of its own, because the service does not take the image of another one.
`configuration pool add` is quick because it makes worker configurations without an image.

Builds of different compute configurations do not wait for each other. Two builds of one name do, and so do all builds
of worker configurations, under `cloud-config.lock`. Who waits stands in a line in the order of arrival and reads its
place and the likely time. Bridge limits (fixed): 4 hours for the wait. The limit of the build, `--timeout`, begins after
it, 30 minutes if you give none.

A build that is stopped by its limit ends its helper machine and says what is left and which command goes on with it. No
other configuration waits for it.

### Run a long job on a lease

Start a command that goes on when this PC sleeps, the login ends or the bridge is updated:

```sh
dot_bridge compute job start dev --name check -- uname -s
```

This example names the job `check` and needs only the Linux uname command. Read its output or wait for its exit code:

```sh
dot_bridge compute job log dev check
```

```sh
dot_bridge compute job wait dev check
```

`compute job wait` exits with the exit code of the job. It exits with 70 if the job was lost, and with 75 if the timeout expires
without a final status. An unconfirmed wait reports `unknown` in JSON. Repeat the wait to check. It reconnects after a broken connection.

Without a timeout, the CLI sets no time limit. For `--timeout`, use 1 to 9,999,999 without leading zeros.
Bare numbers mean seconds. The optional suffixes are `s`, `m`, `h` and `d`.

Use `dot_bridge compute job log dev check --since-last` to read only what is new since your last look. A CLI page holds up to 64 KiB and reports the remaining bytes.
The MCP job log returns up to 16 KiB per page. `--follow` starts at the retained tail, then prints new output until the job ends. Add `--since-last` to resume at your cursor.

Create nightly.sh on the PC first. In PowerShell, use
`Set-Content -LiteralPath ./nightly.sh -Encoding ascii -Value 'uname -s # Linux'` for a one-line example.

Run `dot_bridge machine status` to list workers and jobs in this profile. Copy selectors from the WORK column.
Use `dot_bridge machine wait worker/HOST/NAME job/LEASE/JOB --timeout 30m` to wait for the first selected item to end.

A child started by a lead has one hour from its start or the last confirmation of its lead. It checks the lead every
five minutes. A restarted lead can continue following the child during that hour. While the child runs, status shows
the UTC deadline and JSON includes `lead_deadline`. An explicit turn timeout can end it sooner.

For a worker waiting for a gateway place, status reports `waiting_since`. A quota refusal can include
`error_code`, `retry_at` and `suggested_action`.

Give a positive whole number of up to seven digits. Use seconds or add `s`, `m`, `h` or `d`.
The default timeout is 24 hours. Standard error reports when a machine goes away or returns.

Exit codes 0, 1 and 75 mean success, failure and no end yet.
A reported worker outcome includes the corresponding `verdict` string in JSON.
Without selectors, `dot_bridge machine wait` reports each newly ended worker once, including workers started by a lead.
When all ends were reported and no worker runs, it returns exit code 0 and an empty `ended` list in JSON.

On a lead machine, overlapping waits for the same end give it to one reader. If that reader dies before printing,
the next wait can report the end. A later wait with an explicit selector can still read the outcome again.

TOKENS shows the current request size. For a LONG conversation, use `dot_bridge machine send HOST NAME next.md --handover` after the worker ends.
The new worker uses the same folder and receives the old answer path and Git state.

From 44 hours of lease age, `dot_bridge compute list` and `dot_bridge doctor` warn that outages may be more frequent. Five outages were observed at lease ages of 46 to 62 hours, including one just 3.6 hours after restart. A younger machine is not safe: others were restarted at an age of 13 hours. For long work, use `compute save` and start a fresh machine.

Start several machines with `dot_bridge compute up NAME1 NAME2 NAME3 --setup ./setup.sh --json`. Up to four start in parallel, or eight with `--add-configuration`. Each ready machine runs the same script and reports its setup exit code. A failed start or setup makes the command exit unsuccessfully after all results are in.

Before a timed measurement, run `dot_bridge compute quiet LEASE --until 2027-01-01T12:00Z` with your end time. The command marks the lease before acknowledging quiet and cancels current background HTTPS transfers. It waits up to three seconds on the lease for probes to drain. A successful reply gives the drain time. If the reply is lost or the lease is still busy, the local timer stays paused and the command asks you to repeat it.

Other controllers check the same mark before each request. During the window the timer renews the grant and skips checks, repairs and output copies.

Job lists, worker polls and program repair also skip the quiet machine. A machine call can report `lease_quiet`. Retry after the quiet deadline. Ordinary maintenance resumes automatically, using the existing keep setting. Check the deadline with `compute status`, `compute list` or `events`.

Before switching off, run `dot_bridge compute away --until 2027-01-01T08:00Z` or omit `--until` for the longest grants alone. Give an ISO date and time, local unless you add an offset. The final line shows the earliest confirmed end in local time. Exit 1 means a renewal failed or a grant misses the target. An unchanged verified grant that covers an explicit target satisfies the check. Check the individual UTC ends with `--json`. This includes running compute leases without keep in every profile. Leases already ending or being replaced are flagged. Nothing is stopped. Copy work before expiry, including outputs. The check visits each machine briefly unless quiet and reports incomplete searches and pending updates. MCP `compute_away` covers visible leases of the calling profile. HTTP omits local update details and file lists.

To try a real gap, `dot_bridge compute away --test 10m` pauses renewals on this PC for ten minutes, waits and prints the `compute back` report for that interval. Use `--json` for the same records. MCP `compute_away` with `test` pauses only visible leases of this profile. A test makes no extension. Leases can expire, so save work first. An already dispatched renewal can still arrive. Cancelling the MCP request releases its pause. The timer also resumes renewal when the test process exits, the PC restarts, or the requested interval ends. Only the leases that the command found at its start are paused. A machine made during the test is renewed as always. Use a timer from this release for the test.

On Windows, use your own shutdown shortcut or a scheduled task before your usual shutdown time. Run it as the signed-in lease owner while the network is still up. For a windowless shortcut save these lines as `away.vbs` and point the shortcut at `wscript.exe` with the quoted script path as its argument. Use the full installed launcher path if it is outside PATH. The script waits for the check and only offers shutdown after a successful renewal. Set your actual return time. Run the command in a terminal first to check for unsaved work.

```vbscript
Set shell = CreateObject("WScript.Shell")
result = shell.Run("dot_bridge.exe compute away --until 2027-01-01T08:00", 0, True)
If result = 0 Then
  If MsgBox("Work saved and ready to shut down?", vbYesNo) = vbYes Then shell.Run "shutdown.exe /s /t 0", 0, False
Else
  MsgBox "Run compute away in a terminal and check lease ends before shutdown."
End If
```

The timer saves one small mark per profile when a lease or a grant changes, and otherwise once a minute. So the gap can have begun a little later than the report says: `since_within_seconds` names the most, 65 seconds. After a gap of more than three timer intervals, the mark keeps the last look before the gap even when the timer starts automatically at sign-in.

On return, `dot_bridge compute back` reads the records, the service and available job receipts. Use `--json` for each machine or MCP `compute_back` for visible leases. A longer grant without a matching local renewal indicates renewal elsewhere. A confirmed deletion or release time may be later than the actual loss. Unreachable disks cannot tell you job exits. Without a timer mark the start is unknown and all available job ends are shown. This check does not renew or repair anything.

Several leases go in one command: `dot_bridge compute quiet dev test --until 2027-01-01T12:00Z` and `dot_bridge compute extend dev test --to-most`. Each gives one table with the old and the new end. `--to-most` renews now up to the most that the service grants, seen as 6 hours. If the end does not move, the reason is `lease_at_most` with exit 0, or `lease_not_extended` with exit 1. A renewal on request also works in quiet time. It asks only the service, so nothing runs on the machine and nobody logs in.

At worker start, the bridge installs the pinned private client if discovery finds no usable client.
A client selected with `--client` must return a valid version.

While the PC is off, the timer cannot renew leases.
`compute keep` reports the current service deadline. Before switching the PC off, run `dot_bridge compute extend LEASE --to-most`.

The timer spreads the renewals of many leases over the hours before their ends. With enough time left it begins one each 10 seconds. The most urgent ones go first.

Renewal uses the time from a service response. Without a current date, the bridge asks the service first.
A journal write failure does not prevent a renewal request. The bridge checks the service grant before repeating a timer request.
Free space on a full journal volume. For an I/O error, check the volume before relying on the recorded expiry.

`compute down` puts a lease into the state `closing` at once, and `events` says `lease.closing`. A program that watches your machines then raises no alarm.

A renewal that arrives late can start an ended machine again at the service. The lease timer therefore looks at each ended machine three times in the first minutes.
If the machine runs, the timer ends it again, and `events` says `lease.revived`. Until then `compute list` names it in a warning. `compute down HANDLE` ends it at once.

Omit the target in `dot_bridge compute job start -- COMMAND ARG` or `dot_bridge machine run WORKER prompt.md` to choose within this profile. A machine takes one heavy worker or job, or three light workers, for each 4 processors. Add `--light` for a worker that only reads or writes text.

Placement takes machines with room first, then compares running work, load per CPU and memory use. If every machine is full, it takes the least loaded one and says so. The receipt includes the counts and measurements. Concurrent automatic starts on this PC take turns choosing.

Use `compute job start --cpu 9V74 -- COMMAND` to choose only among machines whose processor has this text. The commands `compute list` and `compute top` show the processor and the time of `compute measure`, where less is faster. The `compute top` command also counts the jobs and workers that run on each machine, such as `2j 1w`, `-` for none and `?` for unknown.

Bridge uploads share eight slots across this user's programs on this PC.
Set `DOT_BRIDGE_UPLOADS_AT_ONCE` to a number from 1 to 64 to change the slot count.
An upload waits up to 120 seconds for a slot, or less under a deadline.
It proceeds without a slot if the wait expires or the lock directory is unusable.
Repeatable upload steps can retry after a temporary transport or service failure.

For several commands, first copy your local script with `dot_bridge compute copy ./nightly.sh dev.dbr:/workspace/nightly.sh`, then start it: `dot_bridge compute job start dev --name nightly -- sh /workspace/nightly.sh`.
The job starts in `/workspace` if it exists, otherwise in the login user's home on the lease.
Use `--dir` to choose an existing working directory there. Use an absolute Linux path for predictable results.

A new job name starts with an ASCII letter or digit and contains up to 48 ASCII letters, digits, hyphens or
underscores. Without `--name`, the lease picks the next number above its retained `job-N` names.
Reusing an ended name keeps the older run as `NAME.1`, then `NAME.2` and so on. Copy the exact name from
`dot_bridge compute job list dev` into log, wait or stop. A job inherits the lease login environment and
gets `DOT_BRIDGE_JOB` set to its original name. Lookup accepts up to 64 characters and also allows a dot
after the first letter or digit for archive suffixes.

The lease login user's home contains `.local/state/dot-bridge/jobs/`. Its `.lock` serializes starts.
For repeatable starts, generate 32 random lowercase hexadecimal digits before submitting work. Pass the same
`--request-id ID` and lease on each CLI try, or the same `request_id` and lease to MCP.

A fresh invocation
without an ID chooses a new one. The machine reserves each ID in `.requests/` before launching work. A replay
returns `request_used`; inspect `compute job list LEASE --json` for that ID. A receipt survives output pruning
and reserves the ID even when a refusal or an interruption prevents the launch. Such a receipt can exist without a listed job.
A setup script that the lease replaced with a newer one before its start answers `setup_superseded` and never starts.

On `start_unconfirmed`, inspect the job list on the original lease and profile before starting more work.
Over HTTP MCP, use the suggested `compute_job` list call in the same session. Ask the gateway operator for steps that need local access.

Each run directory contains `job.json` (command, directory, process identities and start time),
`end.json` (reserved at startup for the exit result), `log-*` (combined output, named by starting byte
offset), and a reserved `stop.pending` entry. An explicit stop removes that entry. Older jobs use a `stop`
marker created on request. Temporary dot-prefixed files stage record updates.

While a job runs, the named pipe `stream` carries its output to the keeper.
The keeper checks Linux boot and process identities before reporting a job as running. Deleting these
records can lose output and the ability to stop a job by name.

A job reply with `machine_error` reports an operating system error on the lease.
Check permissions and free space in the lease job directory. If the listing itself failed, look at the lease with `dot_bridge compute status LEASE`.

On the PC, `.dot_bridge/job-cursors.json` under the selected profile home holds byte offsets by run ID for
the last 200 logs read. Concurrent readers update offsets under `job-cursors.lock`. A missing cursor starts `--since-last` at byte zero of that run, subject to log rotation.
If the saved offset is unreadable, damaged or past the end of the log, stderr says so and the log starts at byte zero.
If another program holds the file, the bridge tries for about two seconds after it has printed the log. Then stderr says that the offset was not saved, and the next read can repeat text.

### Machine files

Save this as `build.toml` to install one package.

```toml
version = 1
[system]
packages = ["ripgrep"]
```

Check it with `dot_bridge compute spec check build.toml`. Preview the new lease with
`dot_bridge compute up dev --spec build.toml --dry-run`, then omit `--dry-run` to allocate.
A bare name selects a TOML file in the profile's `.dot_bridge/specs/` directory.
`dot_bridge compute spec list` lists those names. Explicit allocation flags win over the file.
An existing `--setup` script runs before the machine-file job.

This example also configures a checkout. Replace the example remote and supply a local
`project.env` with ordinary settings alongside the TOML file.

```toml
version = 1

[machine]
size = "4v24g53d"
ttl = "2h"

[system]
packages = ["git", "ripgrep"]
limits = { nofile = 65536 }

[git]
name = "Project contributors"
email = "dev@example.invalid"

[[file]]
from = "project.env"
to = "/workspace/project.env"
mode = "0640"

[[repo]]
url = "https://example.invalid/project.git"
path = "/workspace/project"
ref = "main"
hooks = ".githooks"
setup = "make bootstrap"
proof = "test -f .bootstrap-complete"

[[step]]
name = "smoke"
cwd = "/workspace/project"
run = "make smoke && touch /workspace/smoke-passed"
proof = "test -f /workspace/smoke-passed"
timeout = "5m"

[note]
purpose = "Build and test the project"
rules = "Keep release artifacts under /workspace/outputs"
```

`dot_bridge compute spec show dev` shows the saved definition, the explicit allocation options
and whether the source or an included file has changed. `dot_bridge compute apply dev --dry-run`
checks the guest and skips user shell proofs. Ordinary apply executes those proofs. Use only machine files you trust. Run
`dot_bridge compute apply dev` to apply the verified inputs or the saved copy if the source is absent.
Print a reusable TOML definition with `dot_bridge compute spec show dev --file`, and redirect it to a file, while the
profile still has the lease record. Included files travel as base64 in each file table and receive the same input checks.
After editing a file, review its inputs and select it again with `dot_bridge compute apply dev --spec build.toml`. Select one part with `dot_bridge compute apply dev --only "step smoke"`.
A command runs as long as it needs. A step or repository can set `timeout` for its setup and proof.
The keeper verifies machine input through an unnamed file before starting. A disconnect leaves no staging directory.
The keeper continues after a disconnect. Lines over 64 KiB are omitted from the job log.
A service that outlives setup writes redacted output to service-output.log in its job directory. To choose a different log, use
`nohup ./server </dev/null >server.log 2>&1 &`. A failed part leaves the lease available and exits 1.
For a step without a proof, the guest remembers successful completion of that definition.
Give a step an observable proof if its command can be interrupted after its effects take place.

Shebang scripts with a CRLF interpreter line are deployed with Unix line endings. Other files retain their bytes.
When apply replaces a guest file it keeps the displaced version at `NAME.before-dot-bridge`, adding a number if needed.
Replacing an existing file requires Linux atomic rename exchange support on the destination filesystem.
Guest paths resolve from `/workspace`. The README at `/workspace/MACHINE.md` preserves an existing file.
`dot_bridge compute spec from dev` prints reusable TOML. Redirect it to a file to keep the result.
Comments identify observations the exporter could not make. Allocation options describe a new
lease. Use a new name to change its allocation. Version 1 reserves secrets and replacement carry paths.

For `compute up --setup FILE`, the PC stages a private copy and uploads the script to
`/workspace/.dot-bridge-setup/{sha256}/{filename}`. The digest identifies the uploaded script. The job name is `setup`.

Use `--setup-timeout 10m` to bound each machine's setup script. The default has no limit.
After a timeout, the job keeper collects detached child processes before recording the result.
Continue or cancel a timed fleet with a version that supports setup deadlines.
For separate limits inside the script, prefix individual commands with `timeout --kill-after=5s 2m`.

`dot_bridge compute job list` shows jobs on the selected profile's running leases, excluding replaced machines. Unreadable records and unreachable leases appear as errors. `dot_bridge compute job stop dev check` ends
a running job and its descendants, including processes that create a new session. When the job ends on its own,
a detached server in a separate session stays. If the keeper dies, stop can report `stop_unconfirmed`
with exit 70. Inspect the process list on the lease for surviving descendants.

If the keeper dies, stop can refuse with `still_runs` when it cannot prove that the running program is the job's.
Inspect the process list on the lease and end it there.

A job ends with its first process, and what that left in the background (`program &`) ends with it. Start a server that
stays with `systemctl` or `docker run -d`. For a service launched with `setsid`, redirect its input and output and wait
for the service to confirm startup before the script exits.

If the machine restarts, the job does not
start again and is called lost. Each job log rotates in 100 MiB parts. The machine keeps up to two parts per job and retains the last 50 ended jobs. If its disk is full, output gets lost, and the end of the job says how much. The exit code stays.

### Check a lease and its workers

A damaged neighbouring record no longer blocks a valid lease addressed by name or handle.
When no fresh service time is available, `compute quiet` reports that its deadline uses the PC clock.
A gateway identity check waits briefly for a concurrent check to finish and retries one busy reply.

`compute measure` and `compute up --count` sample up to 216 HTTPS HEAD requests per machine over roughly 80 seconds. Fleet starts finish measuring hosts before staging guest inputs.
One look across 18 machines sends up to 3,888 HEAD requests and reads up to 18,000,000 measured download body bytes.
Retries, proxy headers and TLS add traffic.
Only selected hosts proceed to guest admission.

The fleet records rejected hosts before release. Its lease timer can continue their retirement after an interruption.
Use `compute up --cancel LIST` to release outstanding spares. A service outage can delay confirmation.

Fleet checks compare fast proxy refusals with probes on the same endpoint from peers on the same account.
A shared account failure alone leaves those candidates eligible. A separate fault can rule out a host while its peers are healthy.

A capacity refusal counts identified leases in the checked profiles and names visible profiles with locally available configurations.
In `compute list`, an external lease offers inspection. Its owning program manages its lifetime.

After 20 minutes and at least three failed tunnel connections, `machine list` and `machine status` show when contact was lost.
The supervisor retries every 30 minutes. Run `dot_bridge machine check HOST` to retry now. Starting or continuing work also retries.
If the machine is gone for good, run `dot_bridge machine remove HOST`.

During an account wait, `machine status` shows the known UTC reset and the time remaining.
After a refusal, `machine wait` gives the worker and its lead the same deadlines.
In JSON, `reset_in_s` counts seconds to `reset_at`, and `retry_in_s` counts seconds to `retry_at`.
A bridge recheck can precede the service reset.

### Twenty machines for an afternoon

One command leases them, and only good ones reach you:

```powershell
$reply = dot_bridge compute up work --count 20 --setup ./setup.sh --keep 6h --group team --json
$names = ($reply | ConvertFrom-Json).given_out
```

1. **Lease and measure the fastest machines.**

   Choose 1 to 200 machines with `--count N`. The default target rounds 1.6 times N up to a whole machine.
   Set `--over M` to choose a target from N through 400. The example targets 32 machines.
   With 25 free configurations, it plans 25 machines. If counting fails, it tries the target.

   Below 20 free configurations, this example stops before leasing.
   Add `--add-configuration` to create configurations for the missing requested machines. Spares use existing free configurations.

   Each machine runs two measurements. The fastest candidates run setup and checks until 20 qualify or candidates run out.
   Use `--cpu 9V74` to select processor names containing that text. Use `--tools git,node` to check those programs.

   Only current measurements count toward the ranking. A temporary error gets one more try.
   Names such as `work-1` and `work-2` can have gaps.
2. **Stopped with Ctrl-C, or some are missing?** You get the list as it is and two commands.
   `dot_bridge compute up --continue LIST` goes on with the machines that are there, and
   `dot_bridge compute up --cancel LIST` ends those that were not given out. Neither one touches a machine that was
   given out, or one from before.

   Until then list and top call a machine `spare, will be ended`, and a job without a
   named machine never goes there. Use one by its name, with ssh, a job, a copy or `compute keep`, and it is an ordinary
   lease that stays. The same holds for one with a file, a job, a container or a volume on it, also a file that your
   setup script left before the check failed. The command names it, and `compute down` ends it. One that does not
   answer is not ended either.

   `--continue LIST` does not start a machine again that you use by name. A good spare one takes its place. Without
   a spare one, yours counts as given out: it is in `used_by_name` and `kept`, not in `given_out`, and the `--keep`
   and `--group` of the list do not apply to it.

   The service ends every machine with its grant, after at most 6 hours, also with a shorter `--ttl`: that only says how long
   the grant is renewed. The table says when the first one ends.
3. **Look again later.** `dot_bridge compute check` has one line for each machine: login, programs, free disk and
   memory, open files, the way to GitHub and PyPI, Docker, and whether it is still the same disk. Its exit code is 0
   only if all are good. After a restart by the service a machine can be on another host, so
   `dot_bridge compute measure work-1 work-2` measures again. Its time compares only machines of one call.
   Run measurements while timed jobs are idle.

   When every checked candidate reports a confirmed failure on the same endpoint, a fleet can still fill its count.
   The table names the shared default endpoint or the position of the custom `--probe-url`. Each selected lease
   must pass its login, disk, tools and other readiness checks.

   Measurements send HTTPS HEAD requests and time up to one megabyte of response data through the lease's proxy.
   Use `--download-url HTTPS_URL` to choose a small object or a server supporting byte ranges.
   Repeat `--probe-url HTTPS_URL` to choose up to four HEAD endpoints on `measure` or `up --count`.
   Use public URLs. The controller saves custom addresses, including their paths, in lease or fleet records.
   Keep private object identifiers and credentials out of both options.

   On a metered connection, allow for automatic probes even without a manual measurement. At the default
   four-minute interval, each background visit sends up to 60 small HEAD requests over roughly 224 seconds.
   The default two endpoints receive up to 30 each. The low-priority worker skips rounds while the lease uses
   at least 90% of its CPU capacity. Fresh connections exercise proxy setup.

   This is up to 21,600 HEAD requests per lease per day. At 1 KiB of headers per exchange, headers alone would be
   about 21 MiB per day on the lease. Read the measured HTTP request and response-header bytes in
   `compute status LEASE --json` under `network_day.http_bytes`; `byte_samples` counts requests with byte
   measurements. TLS and proxy overhead depend on the route. The PC sends the timer command and receives timing
   and status data.

   The timer reserves one download every six hours, including failed tries, for up to 4 MB of measured download bodies
   per lease per day. Headers, TLS and controller traffic add to that total. Manual measurements use more traffic.
   Quiet leases skip timer visits. Controllers observing the same running lease share its probe budget.

   Each lease contributes one rate to the same-target median, using the measured group or peers sampled in the past day.
   Two looks at or below one-third of the median mark the download slow. They need at least three leases sampled
   within thirty seconds. A daily median alone is informational. The comparison excludes looks with failures or body
   timeouts on more than 40 percent of participants.

   When more than 40 percent of participating leases have failed or slow HEAD requests, the endpoint cannot identify
   a single lease. Measurements during the first thirty seconds after admission or a recorded restart remain visible.
   Fitness comparisons exclude them. Manual measurements can flag repeated corroborated failures, including a failure
   rate of at least three percent over ten minutes.

   Timer visits compare a lease with peers that sampled the same endpoint around a failed request. Successful peer
   probes at most 24 seconds apart must bracket the failure, so leases can sample at different seconds. A similarly
   degraded peer rate makes that address inconclusive.

   An intermittent fault that the whole fleet shares can still name a healthy lease. This happened in one of 200
   simulated fleets of four. Compare the counts of the other leases before you replace one.

   With only one lease, failures must span two addresses, with another address answering in the same round. The
   verdict identifies this as lower confidence.

   Timer evidence accumulates over up to six hours of hourly buckets. Its sequential likelihood compares a 1.5% fault
   rate with the healthy upper bound of about 0.11% (zero failures in 2,700 requests). Clean requests reduce the score.
   The default timer sends about 150 HEAD requests in ten minutes. A brief fault can clear before enough failures
   have been seen to name the lease. Read the daily counts with `dot_bridge compute status LEASE --json`.

   For sparse faults, the timer also checks that most comparison leases have a low recent error rate. A failed request
   needs a peer sampling the same endpoint around that time. With two leases, only one peer can supply the comparison
   requests. Confirming a sparse fault can take longer than thirty minutes. In larger fleets, two or more staggered
   peers can supply this evidence sooner.

   These percentages describe the sampled probe requests. The day rule also detects corroborated faults across six
   four-minute periods affecting at least one percent of requests. CPU comparisons use the median of idle
   measurements for the same processor. They expire at the next comparable measurement or boot.

   Read transfer rates, medians and verdicts with `compute list`, `compute top`, `compute check` or `compute status NAME --json`.
   `dot_bridge events --until machine.unfit` waits for a transition. `machine.fit` reports recovery.
   The lease registry records a transition intent before publishing its new state. The next visit delivers any
   committed transition left by an interrupted writer. The fitness journal deduplicates delivery on restart.

"""
    + (
        """
   **Replace a lease**

   When the timer reports a slow or unreliable machine, preview the move with `dot_bridge compute replace NAME --dry-run`.
   Use `--unfit` instead of NAME to select all affected leases. Review the cost for each source before you agree.

   Budget for four new machines side by side for about half an hour while you still pay for the original.
   One measured run took 24 minutes. After the move you pay for two machines until the old lease ends.

   Close shares and terminals, stop writers and wait for jobs. Back up work outside `/workspace`.
   Running jobs, active writers, open terminal sessions, containers or volumes can block the purchase.
   The bridge also stops for incomplete checks, files it cannot move, insufficient archive or disk space, or fewer than four free configurations. The number four is our choice and not a limit of the service.

   A direct tailnet connection or a group membership change also blocks replacement.
   A silent source, an incompatible lease timer or an unverified setup can also stop the purchase.
   Guests need login-time exchange recovery. The bridge checks tailnet access before purchase.

   To run a local setup script after copying the workspace and before the trial and name transfer, add
   `--setup FILE` and optionally `--setup-timeout 10m`. A failed setup leaves the name on the source.
   Resume with the reported command after correcting a confirmed failure. A new replacement runs setup only when requested.

   Run `dot_bridge compute replace NAME --yes` to start four candidates of the same kind.
   The bridge measures them and keeps the best qualifying machine. If none qualifies, the original keeps its name.
   For a slow processor it requires 20 percent less CPU time. For slow downloads it requires 25 percent more throughput.
   Use `--trial PROGRAM`, repeated `--input NAME` and `--expect FILE` to check a program on the candidate.

   The bridge verifies the files in `/workspace`, including links, modes, modification times and owners.
   It moves the name, group membership, keep setting, quiet time and tailnet name. Check the new device ID and SSH key.
   The previous lease becomes `NAME-old`. Check `dot_bridge compute list` for a numbered name if that name was taken.

   The move leaves running programs, memory, open sessions, containers, installed packages and the home folder behind.
   The report lists files found in selected folders outside the workspace. It does not compare packages.
   When an archive is available, run the single `compute copy` command in the report (`copy_left` in JSON).
   Choose an unused destination and check the archive. Save skipped files and container data separately before expiry.

   After an interruption, repeat the same command with the original options on the same PC.
   Before handover, use the candidate named in the recovery message to give up with `dot_bridge compute down CANDIDATE --yes`.
   This ends the candidates and leaves the source in place. The source must answer and still have its files.

   Run `dot_bridge compute replace NAME --end-old --yes` after checking the new machine.
   Edits, commits and deletions on the new machine do not block retirement.
   This refuses to end the old lease if work remains only there. Stop writers first. A save in the last seconds can escape detection.

   If you need more time, run `dot_bridge compute keep SOURCE_HANDLE`. Use the `source` handle from the completed replacement report.

   Add `--json` for handles and timings. In MCP, preview with `compute_replace` and set `yes=true` only after review.
"""
        if compute_replace_gate.OFFERED
        else ""
    )
    + """
   **Move your work to another machine**

   The [clone guide](compute-clone.md) describes a command that this version does not have.
   The timer names an unfit lease and never moves anything by itself.

   Use `compute replace` first where it fits. It compares every file and keeps the old machine as `NAME-old`.
   It buys four machines, so preview the cost with `dot_bridge compute replace dev --dry-run`.
   For one folder, `dot_bridge compute copy dev.dbr:/workspace/project dev-2.dbr:/workspace/project` compares SHA-256 at both ends.
   It names what it leaves behind.

   To move all of `/workspace` to a machine that you start yourself, use the steps below.
   The same lines work in PowerShell and in a POSIX shell. Use the installed `dot_bridge` command.
   The checkout's `dot_bridge.cmd` reads `&` and `|` itself.

   First stop everything that writes in `/workspace` on `dev`: jobs, containers and terminals.
   Then start `dev-2`, pack the files and record their checksum and inventory:

   ```powershell
   dot_bridge compute up dev-2
   dot_bridge compute ssh dev -- tar -C /workspace --exclude=./.dot-bridge-lease --exclude=./.dot-bridge-setup --exclude=./.dot-bridge-setup.json --exclude=./compute-guest-in -cf /tmp/dot-bridge-move-dev.tar .
   dot_bridge compute ssh dev -- sh -c 'cd /tmp && sha256sum dot-bridge-move-dev.tar > dot-bridge-move-dev.sha256'
   dot_bridge compute ssh dev -- sh -c 'export LC_ALL=C QUOTING_STYLE=shell-escape-always && cd /workspace && find . -mindepth 1 \\( -path ./.dot-bridge-lease -o -path ./.dot-bridge-setup -o -path ./.dot-bridge-setup.json -o -path ./compute-guest-in \\) -prune -o \\( -exec stat -c %f:%u:%g:%N -- {} + , -type f -exec sha256sum -- {} + \\) > /tmp/dot-bridge-move-dev.old.list && sort -o /tmp/dot-bridge-move-dev.old.list /tmp/dot-bridge-move-dev.old.list'
   ```

   Stop if packing, checksumming or listing fails. Fix the error and repeat before copying.
   The tar of an ordinary user cannot read some files of containers, for example those of a database. A container
   can: mount the folder into one with `docker run -v` and run tar there.
   The tar file needs as much free room as the workspace. It keeps links and executable bits.

   The four entries that tar leaves out belong to the first machine.
   Copy the tar file, its checksum and the list, then check the tar file:

   ```powershell
   dot_bridge compute copy dev.dbr:/tmp/dot-bridge-move-dev.tar dev-2.dbr:/tmp/dot-bridge-move-dev.tar
   dot_bridge compute copy dev.dbr:/tmp/dot-bridge-move-dev.sha256 dev-2.dbr:/tmp/dot-bridge-move-dev.sha256
   dot_bridge compute copy dev.dbr:/tmp/dot-bridge-move-dev.old.list dev-2.dbr:/tmp/dot-bridge-move-dev.old.list
   dot_bridge compute ssh dev-2 -- sh -c 'cd /tmp && sha256sum -c dot-bridge-move-dev.sha256 && echo SAME || echo NOT SAME'
   ```

   Go on only when it prints `SAME`. Check that extraction succeeds, then compare paths, modes, owners, link targets and regular file contents:

   ```powershell
   dot_bridge compute ssh dev-2 -- tar -C /workspace --no-overwrite-dir -xpf /tmp/dot-bridge-move-dev.tar
   dot_bridge compute ssh dev-2 -- ls -la /workspace
   dot_bridge compute ssh dev-2 -- sh -c 'export LC_ALL=C QUOTING_STYLE=shell-escape-always && cd /workspace && find . -mindepth 1 \\( -path ./.dot-bridge-lease -o -path ./.dot-bridge-setup -o -path ./.dot-bridge-setup.json -o -path ./compute-guest-in \\) -prune -o \\( -exec stat -c %f:%u:%g:%N -- {} + , -type f -exec sha256sum -- {} + \\) > /tmp/dot-bridge-move-dev.new.list && sort -o /tmp/dot-bridge-move-dev.new.list /tmp/dot-bridge-move-dev.new.list && diff /tmp/dot-bridge-move-dev.old.list /tmp/dot-bridge-move-dev.new.list && echo SAME || echo NOT SAME'
   ```

   It prints `SAME` or `NOT SAME`. Above `NOT SAME`, a line that starts with `<` is only in the old list.
   A line that starts with `>` is only on `dev-2`.

   End `dev` only when both checks printed `SAME`, or when you do not need what differs.
   Your home folder, installed packages and containers stay on `dev`, so save what you need from them first.

   ```powershell
   dot_bridge compute down dev
   ```

   During measurement, `env_command_failed` means the benchmark exited unsuccessfully.
   With `env_bad_response`, the benchmark returned unusable measurements.
   Check the affected lease with `dot_bridge compute status LEASE` before measuring again.

4. **Spread your code from one machine**, not twenty times over the upload line of your PC. Copy it once, then let that
   machine send it on. The group gives it the names and the keys:

```powershell
$first, $rest = $names
dot_bridge compute copy ./code "${first}.dbr:/workspace/code"
foreach ($name in $rest) {
    dot_bridge compute ssh $first -- rsync -a /workspace/code/ "${name}:/workspace/code/"
}
```

   Fetch external dependencies in the setup script so each machine downloads its own copies.
5. **One heavy job for each machine.** Two of them share the processors, and both take longer:

```powershell
foreach ($name in $names) {
    dot_bridge compute job start $name --name run -- sh /workspace/code/run.sh
}
```

6. **Bring results off the machines every 10 minutes**. The service can restart a machine or give it an empty disk at
   any time. Let the job write finished files to `/workspace/results`:

```powershell
while ($true) {
    foreach ($name in $names) {
        dot_bridge compute copy "${name}.dbr:/workspace/results" "./results/$name"
    }
    Start-Sleep 600
}
```

7. **End them.** `dot_bridge compute unsaved` shows in one table what only exists on the machines: containers that run,
   volumes, Git work, files outside the outputs, large new files. `dot_bridge compute down work-1 work-2` shows the same
   for these two, asks once, and says at the end what was not saved. With `--yes` it does not ask, and it looks for at
   most 15 seconds. You can repeat the same command: a name that has ended already is said and left out.

### A saved lease could not finish retirement

With multiple leases, save each lease separately before running `compute down`.
For retirement, `--include-credentials` requires `--save`.

With `saved_source_changed`, files changed after the save. Retirement was cancelled. Repeat the save to capture those changes.
With `saved_source_unverified`, the bridge could not confirm the saved files. Retirement was cancelled. Repeat the save.

With `saved_discard_unconfirmed`, an earlier discard request has an unknown outcome.
Run `dot_bridge compute status LEASE` before taking further action.

### Copy a file or directory

Give the source first and the destination second. Reverse the operands to copy the other way.

In the examples, data must already exist on the source. The names dev, other and build refer to ready
leases in the same profile. The .dbr suffix requires a lease. An unqualified name such as box1 can select an ordinary SSH host.

Use the suffix for a single-letter lease on Windows, for example `a.dbr:/workspace/data`.
Quote each operand with spaces as one PowerShell argument. Use single quotes for literal dollar signs.

| From and to | Command |
| --- | --- |
| Lease to PC | `dot_bridge compute copy dev.dbr:/workspace/data ./data` |
| Lease to lease | `dot_bridge compute copy dev.dbr:/workspace/data other.dbr:/workspace/data` |
| Lease to outside Linux | `dot_bridge compute copy dev.dbr:/workspace/data ssh://host/data` |
| Any two Linux machines that SSH reaches | `dot_bridge compute copy box1:/srv/data box2:/srv/data` |
| PC to several leases | `dot_bridge compute copy ./data dev.dbr:/workspace/data --to build.dbr:/workspace/data` |

A PC copy uses SSH from this PC. Between two other machines, the file goes over the public relay
of podnet, straight from one to the other. SSH carries only setup and progress through the PC, so keep the
command running there. The first line says which way the copy takes, and the last line says how fast it was.
`--via` chooses the way:

| `--via` | Way between two other machines | Needs |
| --- | --- | --- |
| `relay` | The public relay. This is the default. | OpenSSL and curl on the source, curl on the target, x86_64 on both |
| `rendezvous` | The rendezvous Worker. It is the next way if the relay does not start. | The configured operator store on the PC |
| `pc` | Through this PC, with at most two streams. It is slow and never chosen by itself. | SSH forwarding on both machines |

With `--via rendezvous`, the receiver asks for several batches at once. As it verifies each batch it requests
another, keeping the sender within the relay's buffer limits.

For the relay, the source machine makes the pairs.
A new pair can use both the relay and a public DERP server.
The transfer can continue over either one if the other goes away.
The target receives the pair secrets inside your SSH session. TLS between the two machines hides the content from the relay.

When the copy ends or an end is killed, the machines give the pairs back and
delete everything of the copy. Only the podnet program stays, in `~/.cache/dot-bridge` under its SHA-256. The first copy
downloads it.

You can also stage a copy on the PC. For example, run
`dot_bridge compute copy dev.dbr:/workspace/data ./staged-data`, then
`dot_bridge compute copy ./staged-data other.dbr:/workspace/data`.
An outside host needs a known host key and noninteractive login. Use its alias or `ssh://user@host:port/path`.
SSH starts a temporary helper with Python 3.10 or later on Linux. The command supplies the helper.

With `--to`, all endpoint arguments must pass validation before any copy starts.
Once transfers start, each copy is complete in itself, and up to four run at once. One that fails
stops no other. The command then names the places that are missing and prints the command for them. The source is read and
sent once for each place.

A file goes to the named path, or into an existing directory under its source name. A directory's contents go into
the named directory. A tree keeps internal symbolic links, hard links, empty directories and sparse files.

Copy names links whose targets are missing or outside the tree. Machine-specific bridge state and SSH host keys stay behind.
The receipt lists excluded files and directories in `omitted_state`, including PID and port files.
The final warning counts omitted entries and names up to three. Use `--json` for the full lists.
Special files and top-level symbolic links are refused.

Copy accepts a file with hard links outside the source. Names inside the copied tree remain linked to one another.
Hard links to known machine state stay behind. If copy cannot check machine state, it omits hard links with unaccounted names and warns you.

Windows can deny permission to create symbolic links. Copy continues and lists those names in both `omitted_links` and `links_requiring_privilege`.
Enable Developer Mode on the destination and repeat the copy to include them.
If Windows refuses to restore a link's timestamps, the link keeps its new times.

Windows volumes without sparse-file support store the full contents. The receipt counts these files in `expanded_sparse_files`.

Copy verifies each file separately. A file with matching content keeps its inode, and copy changes only its owner, time and mode.
That needs permission for the change, no ACL or file capabilities and no hard link outside the copy.
Other files are replaced from a verified stage. An interrupted tree can contain completed files alongside older files.

A cut during a metadata-only update can leave only some of the new owner, time and mode values. File contents do not change. Repeat the copy.

Before creating directories, the receiver checks staging bytes and available inodes on each destination volume.
It refuses only what does not fit into the free space. Metadata-only updates need no staging room.
Sparse data and hard-link groups count once. When necessary, one replacement finishes before the next stage opens.
If capacity or the allocation of an interrupted stage is unknown, the transfer proceeds with its usual checks.

Copy keeps files found only at the destination. When you copy a tree into an existing directory, the receipt reports any extra files.
If the bridge cannot count them, the copy can still succeed. Check `extra_files_error` in the receipt.

A file that a program writes at the moment can arrive in a mixed state, for example a database. Stop the program first.

Use a fresh destination directory when you need a separate copy. Tree copies preserve access and modification times and ordinary POSIX permission bits.
Existing destination directories keep their POSIX permissions.
On POSIX, if an existing directory denies timestamp changes, copy reports `directory_time_warning` and keeps the verified files.
A standalone file is published privately on POSIX.

Quote paths containing spaces. Prefix a local name that starts with a dash with `./`. Encode a newline in an SSH URL as `%0A`.

A drive path such as `C:\\Work` is local in Windows PowerShell. With a one-letter lease name, use `a.dbr:/path`.
Windows also accepts `a:/path` when this profile has that lease and the drive letter is unused.

On other machines use Linux paths. A path without a leading slash starts in the home folder. The relay uses up to 16 connections by default, depending on data size, file count and available processors.
Other routes default to one stream. Use `--streams` to request 1 to 16.
The `--via pc` route caps an explicit request at 2 streams.

Stderr shows verified bytes, total bytes and the payload rate. With several destinations, the terminal shows their progress together on one line.
Narrow terminals show the combined byte count and number finished. After an interruption the copy reconnects by itself and stops after three interruptions without progress.
If a machine cannot be reached then, the copy tries for two minutes. A new try ends what the one before left running there.

If the receiver dies while creating its staging lock, repeat the same command.
Copy resumes from the private partial file beside the destination. The receiver checks the SHA-256 of each reused piece, reads
each written piece back and removes partial state after publication. At the end both machines compare one checksum of the
whole copy. Exit 0 confirms completion, 75 means a retryable stream cut exhausted
its retries, and 130 means interruption at the keyboard. Other failures return a nonzero status.

For a bulk transfer, select the resumable Worker with `dot_bridge compute ssh LEASE --route rendezvous`. For stock
SSH, scp or rsync, run `dot_bridge compute ssh-config --route rendezvous --output ./bulk.conf` and pass
`-F ./bulk.conf` to OpenSSH. This also sets the required file permissions on Windows. To select rendezvous for auto sessions and generated stanzas in one profile, set
`bulk_route = "rendezvous"` under `[dot_bridge.compute]` in its config.toml. Select --route portal to use the owner
portal explicitly.

The first bulk connection uses the admitted lease's remaining lifetime to mint a Worker lease. The operator's DPAPI
store is under %USERPROFILE%/.dbr-rendezvous/state. RDV_STATE_DIR overrides it.
For SSH and copy, the PC tries once more after HTTP 503, a connection break or a timeout while creating the lease.
The first attempt has up to five seconds and the second one up to 30, within the remaining setup time.
If no answer came, the Worker may have made a lease that nobody can use. The PC notes each request before it is sent,
and the operator's `revoke-all` names the ones without an answer and when they end at the latest.
If the PC loses its connection while waiting for a partner, it redials the same lease within the original wait.
On a direct connection it tries another address when DNS offers one.

RDV_WORKER=v0100 selects protocol 2 and the frozen Worker. The default build supports RDV_COALESCE=0 and
RDV_PROXY_DETACH=0 on the PC, -linger-park and -no-ready-cap on the guest, and READY_MS=0 on the Worker. A Worker
setup outage before streaming falls back to a newly authorized portal connection.

Wrapped bulk SSH allows 600 seconds to connect. Initial admission and preparation share 210 seconds. Pairing gets
120 seconds for four opens, backoff and a 35-second PC wait that covers the 30-second Worker wait. Fresh portal
admission gets 210 seconds, with 60 seconds for startup and the handshake. After streaming starts, retry a failed
transfer explicitly to avoid replaying a remote command.

Retirement revokes the Worker lease and erases its local credentials.

`dot_bridge compute up NAME --direct-tailnet` gives a container or guest a faster way out into your tailnet. The service
runs its own Tailscale node beside the container, and TCP to 100.64.0.0/10 and to names in .ts.net goes through it over
direct UDP. If that way does not answer within 3 s, the connection goes over the Tailscale inside the lease. Everything
else stays with that one: UDP, and every way in. `direct_tailnet = "auto"` under `[dot_bridge.compute]` in config.toml
asks for it with each lease. `off` is the default.

It needs the credential of `dot_bridge tailnet setup`. The node has the same tag as the Tailscale inside the lease, so
the same rules of your policy decide what it reaches.

- **ssh, scp, rsync and git over ssh:** as usual. A block at the end of `~/.ssh/config` in the lease does it, and your
  own settings there count first.
- **curl and git over https:** `dbr-dial run curl https://box.tail1234.ts.net/`. The proxy is for this one command and
  for the tailnet only.
- **Any program in a guest:** as usual, but only to names in .ts.net, because the guest's router knows those. It has no
  fallback of its own, so use `dbr-dial run` where you need one, and for an address. If you start the `tailscaled`
  service of the guest's image yourself, everything goes through that one and not over the direct way.

A guest needs the network podnet. With `--net passt` the option is refused, and `auto` leaves such a guest without it.

**The price: the whole internet of the lease depends on that node.** If the node is lost, git, pip and everything else
get HTTP 503, and the service still calls the container running. The key of the node works once, so a restart by the
platform always loses it. The lease timer then starts the container once more without the node, before anything starts
in it. The normal internet is back then, and the direct way is gone for this lease. While this PC sleeps that has to
wait, and it also ends what somebody started meanwhile through the service's own client.

If the node is lost while programs run, the bridge restarts nothing. `compute status` then says `no_internet`. Save your
work and run `dot_bridge compute repair LEASE --restart`, which ends every program in the container.

`compute status` and `compute list` show `direct_tailnet` as direct or relayed, as this PC measured the path to the
node,
`up` if it could not measure it, or `off` with a reason. The end of the lease deletes the node, and `tailnet reap`
finishes what Tailscale did not accept then.

The exec-tunnel route remains reserved. Tailnet requires a verified enrolled guest. No session runs on the platform's
own SSH server.

### Update an existing guest configuration

On Windows or Linux, check the named configuration with the same profile that created it.

```sh
dot_bridge configuration verify --compute-configuration "dot-bridge compute" --json
```

For a numbered configuration, use its full name. If you supplied a custom guest inbox, include `--guest-inbox DIR`.
When verification offers an update, run its `next_call`. It uses the reported `upgrade_revision` in place of REVISION.

```sh
dot_bridge configuration update --compute-configuration "dot-bridge compute" --if-release REVISION
```

An image of an earlier version still works. A start on it takes the installer, the kernel and
the network program of this version.
The bridge fetches what the image does not hold, and says so. For an image of 0.2.4 that is about 113 MB. `guest_fetch` in the report has the size and the time.

If the fetch fails, the guest does not start, and the message names the file and the command.
Only the lease timer then starts a guest that ran before with its earlier files. The next start tries the fetch again.

`configuration verify` says what a start on the image fetches, and `configuration list` counts such images.
A start on an image with the setup of an earlier version is refused. `compute up` takes it only if no other one is free.

A running lease keeps its snapshot, guest kit and router. If its slot is occupied, the bake reports busy.
After the lease ends, verify again and run the offered update. New leases use the published snapshot.

### Guest bake inputs

A waited create, update or verify of `dot-bridge compute` or `dot-bridge compute N` uses the packaged installer and
release manifest by default. The bake fetches digest-pinned filesystem tools and the default podnet router. If both
verified router downloads are unavailable, the bake still caches the VM and passt releases, and each start
fetches podnet. Neither takes an earlier podnet. The bake verifies
bubblewrap from the host or the static release, with a pinned Debian package and apt mirror fallback.

The public-trust path uses the stock guest trust bundle and the release-pinned ISRG Root X1 certificate. For a
TLS-inspecting proxy, get its CA and DER fingerprint independently from the proxy administrator. Each guest checks
that pin against the approved publication before installing the CA.

To select a CA from a bundle or override the packaged inputs, run
`configuration verify --compute-configuration "dot-bridge compute" --guest-inbox DIR` for the guarded update command.
Supply
proxy-ca.pem and proxy-ca.sha256 together to select a different trust anchor. The filesystem tools are optional
overrides. The same `DIR` can also supply pinned podnet, setup.sh and kit.pin.

A CA or inventory change requires a new publication. The bake verifies the inputs and caches the pinned kernel,
image and alternate engines. The packaged inventory identifies the stock disk by SHA-256.

A guest belongs to its user: install, upgrade or remove any program in it. Its /workspace is the folder of the user
`agent`, as on a plain lease. Guest READY needs its host key and system
identity, an SSH login and the profile timer, and the tailnet node when the lease was created with one. Everything
else is reported and never refuses: `advice` in status has one line for each part that does not work as delivered,
and tool_checks has each program, with `attested` for the one from the image. Attach needs tmux in the guest and
says so when it is missing.

For the first verified SSH login, run `dot_bridge compute up dev --usable`. The command returns the handle and
the certified route while a process on this PC finishes admission. An ordinary start waits for READY.
`compute status` shows `usable_seconds` and `ready_seconds` from allocation. A later failed check appears in
status, in the machine state in `compute top`, and as a `lease.checks_failed` event.

**What a guest brings.** Ubuntu with git, Docker, Podman, Python 3, Node.js, a C and C++ compiler, make, curl, jq, rsync and
tmux. It has no `rg`, `gh`, `uv`, Codex or Claude Code. `sudo apt-get install -y ripgrep gh` adds the first two. Programs
stay on its disk until the lease ends. To set up each new machine the same way, keep one script on the PC:

```sh
dot_bridge compute up dev --setup ./setup-tools.sh
```

When the lease is ready, the bridge runs the script as the job `setup`. It uses the `#!` interpreter of the script, or `sh`.
It shows the output and waits for the exit code. If the script fails on a single lease, the command exits with 1 and keeps the lease.

To run a program on this PC when a lease is admitted or a replacement completes, configure the program and
its arguments in the profile’s `config.toml`.

```toml
[dot_bridge.compute]
after_up = ["lease-notify", "up"]
after_replace = ["lease-notify", "replace"]
```

Each program reads one JSON line containing `name`, `old_handle` (null for a start), `new_handle`, `profile`,
`group`, and `ways` (the verified route names). Use an executable that accepts stdin directly. A program
runs as long as it needs. The command waits for it and says each minute how long it has run. The lease timer does
not wait, so renewals go on. `program_timeout = "10m"` in the same table sets a limit. A failure adds a warning to
the answer and the lease status. The lease stays available.

When you recover a run, the bridge can report its saved exit code even after the machine removes the output.
Use `dot_bridge compute up --resume LEASE --setup FILE` for one lease or `dot_bridge compute up --continue LIST` for a fleet.
After a confirmed failure, the same command runs the script again. An end by a signal is a confirmed failure too.

If the PC stopped before the script started, the same command starts it now. The machine starts each request only once.
If the result is unknown, the report says what happened and names one command that goes on.
An older fleet list may have neither a setup request ID nor an exit code. The bridge leaves that setup alone.

**HTTPS in containers of a guest.** The network around a guest ends HTTPS and makes certificates of its own. The guest
trusts them, and a container in it does not: `pip`, `npm` or `curl` there say `self-signed certificate in certificate
chain`, `wget` of busybox (Alpine) only `Connection reset by peer`, and `advice` has a line `container_https`. Image pulls and `apt` over http work. Docker has no setting that
hands a certificate to every container and build, so give them the list of the guest:

```sh
docker run -v $SSL_CERT_FILE:$SSL_CERT_FILE:ro -e SSL_CERT_FILE -e CURL_CA_BUNDLE -e REQUESTS_CA_BUNDLE \\
  -e NODE_EXTRA_CA_CERTS IMAGE
docker build --secret id=ca,src=$SSL_CERT_FILE .
```

In the Dockerfile each step that downloads over HTTPS names the secret. The image keeps nothing of it:

```dockerfile
RUN --mount=type=secret,id=ca,target=/etc/ssl/certs/ca-certificates.crt,mode=0444 pip install -r requirements.txt
RUN --mount=type=secret,id=ca,target=/etc/ssl/certs/ca-certificates.crt,mode=0444 \\
  NODE_EXTRA_CA_CERTS=/etc/ssl/certs/ca-certificates.crt npm ci
```

A step that installs or updates the package ca-certificates writes that file itself, so it goes without the secret.

A guest-tools.json in the inbox replaces the packaged list of image programs. `guest_end` in status says when and
why the guest last ended, for example a kernel fault or no sign of life. The bridge supplies a fresh lease public
key. The bake copies bubblewrap or extracts it from the distribution's verified package, then probes unprivileged
namespaces.

A guest keeps the files that started it. `compute guest restart LEASE` and a start by the lease timer take the current ones.
`compute guest restart` ends the programs that run in the guest.
A reboot inside the guest keeps its kernel and its network program. An old kernel can show old memory in a mapped file.
`compute top`, `doctor` and the end of an update name the guests that run one. The lease timer reads the running kernel.
"Started with" means that it has not looked since the last start.

On the PC, use `dot_bridge compute guest ident LEASE` to inspect or manage an existing UML lease. After a
restart, `compute up --resume LEASE` certifies its new listener and the same guest identity. Both `compute up` and
`compute guest` take `--net`, `--size` and `--ram-percent`.

The guest hostname is reported under `guest_name`. Every compute command and stock ssh also take that name. The
Linux UML kit also has a container-side entry point, `guest-up ACTION --lease HANDLE`. Its actions are `up`, `stop`,
`restart`, `kill`, `status` and `ident`. A planned restart syncs the disk and waits for poweroff. Use `kill` only to
simulate sudden process loss.

Place the digest-pinned private installer, kit manifest, e2fsprogs, public authorized_keys and proxy-ca.pem in the
lease's private /workspace/HANDLE/in directory. The kit uses the dedicated snapshot's verified release cache in
/workspace/compute-guest-in/releases. For podnet, include the pinned podnet executable. Supply the expected
certificate fingerprint with `--ca-sha256 HEX` on first boot.

The container needs Linux cgroup v2, taskset, Python 3.11+, OpenSSH and bubblewrap. The namespace gives the
installer its own PID table and maps temporary files into the lease.

UML defaults to podnet `unix-eth:` with PODNET_TAG (`PODNET_BUILD`) and `via: out`, the host proxy with the guest CA.
A snapshot baked with a build before it, such as `PODNET_BEFORE`, still works.

Under `via: out` a guest that is to join a tailnet
gets a WARP session for Tailscale's names and for connections to bare addresses, because the proxy refuses them. Stock
tailscaled then works in the guest, and a configured control relay is used only where that fails. The router does not
wait for the session. While it is down, these connections take the host proxy too, and the router tries it again.

The container has the file `/workspace/HANDLE/vm/user.rules` for your own rules, for example
`domain:example.org=reject`. They come before the rules of the bridge, count within seconds and stay after a restart.
No rule opens the private networks: the router keeps every guest away from them.

The credential is tried first. If the guest does not join, because it is skipped or refused, its router starts again
without the session. On the out route, a guest without credentials or a request to join opens no WARP session and
registers no device. To join later, run
`compute up --resume LEASE --tailscale-credential-file FILE`: its router starts again with the session, and the guest goes on.

On the default route, `out`, the platform proxy ends each TLS connection and opens another one to the destination.
It can read the address, headers and body, including access tokens. We have no evidence that it keeps any of them.
Plain machines use this proxy by default. The passt route also uses it.

On one guest with podnet beta.32, `out` was faster for one large download.
A single 25 MB download reached 35 to 56 MB/s on `out`.
WARP reached 10 to 11 MB/s on one stream and 41 to 43 MB/s downloading 1 GB across 16 streams.

Both routes in turns on 1 January 2027, the middle of four rounds. This is one guest on one evening:

| Work | `out` | `warp` |
| --- | --- | --- |
| Login from the PC | 5.2 s | 5.3 s |
| Small HTTPS request | 200 ms | 215 ms |
| `git clone` of cpython at depth 1 | 9.4 s | 7.8 s |
| `pip install` of jupyterlab | 41.7 s | 42.2 s |
| 240 MB in one download | 49 MB/s | 9 MB/s |
| 240 MB in 8 parallel downloads | 45 MB/s | 34 MB/s |

For a new guest, run `dot_bridge compute up dev --via warp`. WARP carries TCP, UDP and DNS through a tunnel.
On this route, TLS stays intact between the guest and the destination. The platform proxy cannot read the headers or body.
Podnet uses its relay behind the proxy and keeps the WARP device across restarts.

Choose `--via out` to use the proxy directly. The MCP tool `compute_up` takes `via` and `no_fallback`.
An explicit route overrides DOT_BRIDGE_GUEST_PODNET_VIA, which overrides `guest_via` in `[dot_bridge.compute]`.
An existing disk keeps its route. A replacement inherits the original choice.

If WARP fails at startup or loses connectivity, the guest tries out, then passt.
Run `dot_bridge compute up dev --via warp --no-fallback` to keep the guest offline when WARP fails.
This guest does not trust the proxy certificate. With `--via out`, `--no-fallback` rules out passt.

Set `guest_fallback = false` in the same table to disable fallback for new guests.
A guest without fallback that runs is not ended when its way fails. Its status says offline, and its router is tried again.
While its router is down the supervisor spaces retries farther apart with a random delay. Between retries it checks the configured proxy every 10 to 15 seconds. A TCP connection starts another attempt immediately.
This version restarts a guest on the QEMU kernel to give it a new router.

If such a guest is gone, the timer starts it again on the chosen way. It waits longer each time, up to 15 minutes.
Until it runs, declared outputs are not copied to this PC.

If it stays offline, run `dot_bridge compute guest kill dev`, then `dot_bridge compute guest up dev`. That ends its programs.
The timer does not repeat a first start that finds no network. Try `dot_bridge compute guest restart dev`.

The TLS column in `dot_bridge compute top` shows the result of a handshake from inside the machine.
`READABLE` means the proxy certificate verified the connection. `whole` means public roots verified it without that certificate.
`?` means the check could not tell. A check covers the tested connection only.
It runs at admission, every six hours and after a guest start or route change.

Use `dot_bridge compute status dev --json` to see the issuer, check time, actual route and requested route under `tls`.
The same details appear in `compute top --json` and `compute check dev --json`.
Top flags a fallback, and a proxy certificate on the WARP route. Check then says that the machine is not good.
A fallback from out to passt is only shown: the proxy can read both.
`dot_bridge events` reports a fallback and the return to the chosen route. `dot_bridge doctor` counts readable machines.

When the router ends, its supervisor starts it again alone. The guest connects its network link to it by itself, and
programs in the guest go on. Connections through the router end. If the guest has no network after 60 s, or the router
ends again within 60 s, the guest and the router both start again. In a guest with an older kernel a small service,
dot-bridge-link, connects the link.

The reply of `compute guest` lists each skipped route and its cause under `fallback`. Use `--net passt` to select passt
directly or `--plain` for the container. A configured credential selects persistent enrollment by default.
`--persistent-tailnet`, `--route tailnet` and `--direct-tailnet` need a credential before anything starts. With
`--ephemeral-tailnet` and no credential, the guest starts without the tailnet, as it does with no option at all.

Persistent enrollment uses device posture attribute write access to mark the node and device posture attribute read
access to recover its ID after an interrupted join. Reap can also cancel an armed handoff on the original guest and
revoke its key by ID. A missing journal, an already dispatched key or an ambiguous device marker leaves cleanup
pending. Ephemeral enrollment uses the original single-use tagged request without a posture attribute.

Both networks publish the guest SSH service on 127.0.0.1:2022. The launcher stores the podnet proxy settings under
the lease with mode 0600. `--ram-percent 80` is the default and `--ram-percent 90` selects the larger allocation.

CPU count follows affinity and quota. Disk is 90% of free workspace bytes, rounded down to whole decimal GB.
`--size 4v24g53d` requests four vCPUs, 24 GiB RAM and 53 GB disk. The saved allocation and UTC millisecond name
survive restarts.

`dot_bridge compute grow HANDLE 80` makes the disk of a guest larger while it runs, to 80 GB in all. No program ends and
no file changes. A disk never gets smaller. The new size has to fit into the container, whose size the platform sets,
with 2 GB to spare. The default disk already takes most of that room, so this helps a guest that was started with a
smaller `--size`. A size without room is refused with the largest one that fits.

It works for guests of the present image and kernel. An older guest is refused and nothing changes: start a second
lease with a larger `--size`, copy the files and end the first one. If only the kernel is an older one, `--at-restart`
makes the disk longer now, and the guest takes it at its next start. The MCP tool `compute_extend` takes `disk`.

Run tls_drill.sh inside the guest to check curl, Python, requests, Node, pip, uv and a Docker
registry pull.

Measured on the tested route: IPv6 curl, ping, QUIC and git-over-SSH to ports 22 and 443 failed. DNS over UDP returned
answers. Use HTTPS Git for this route.

The lease SSH policy requires a fresh client key for portal and exec connections. Its private half stays on the
operator's PC. The client pins the lease daemon's host key through the exec channel before READY.

The tailnet control route uses Tailscale SSH. Tailnet identity and the tailnet SSH policy authorize the login. Port
22 on each tailnet address must present the enrolled node's Tailscale SSH identity. The lease daemon listens on
loopback and its port must be unreachable through either tailnet address.

List profile-owned resources with `dot_bridge compute list --offline`. For a compute draft, inspect its receipt and
service deadline with `dot_bridge compute status LEASE --json`. Use `compute extend LEASE --ttl 90m` to request 90
minutes from now. The original allocation time stays fixed. The bridge verifies the current grant, resumes once if
needed, and reports the observed expiry and any shortfall.

To renew a lease without further commands, use `compute up --keep 48h` or `compute keep LEASE --for 48h`,
`--until TIME` or `--off`. The lease timer renews the service grant without an open terminal.
The service grant alone ends a lease; the requested `--ttl` never does. Status and list show `kept until` or
`expires in`, and warn 30 minutes before the end. SSH and attach print the same warning on stderr.

### Before you switch the PC off

A kept machine keeps running while this PC is off. In this version only the computer that runs the lease timer renews its service grant. If the grant expires,
the machine ends with its files. Copies already saved to this PC survive.

Before a longer pause, run
`dot_bridge compute extend --all --to-most` to renew the kept machines of every profile, or
`dot_bridge compute extend NAME --to-most` for one machine. Check each returned end before switching off:
the service grants at most 6 hours from renewal. Use `dot_bridge compute save NAME` before a longer absence.

While this PC is on and renewal succeeds, the timer normally keeps at least 3 hours left, within one timer visit.
The reports promise this only while it holds and otherwise say why not, for example a keep that ends before the
grant, a failed renewal or no running timer.

A timed keep stops renewing once the grant covers its requested end. The keep and status reports show the current
grant end and renewal lead. Top and doctor show the earliest end. Set `keep_lead = "5h"` under
`[dot_bridge.compute]` in the profile's `config.toml`, or use `dot_bridge compute keep NAME --renew-below 5h`
to override it for one lease.

Use one number with one unit from `30m` through `330m`. A later `keep` keeps the
lead of the lease until `--off`. A wrong `keep_lead` in the file is not used: 3 hours apply, and status, top and
doctor show a warning. If the stored end of a keep is damaged, the lease is renewed until `--off`, and status and top
name the repair. `extend --all` lists an ending, replaced or expired lease as skipped.

### Lease expiry warnings

The timer checks for unsaved work outside declared outputs at most once every 15 minutes.
Each check has three seconds. A missed check leaves the previous measurement in place.
Warnings show bytes, files, the age of the measurement and whether the check finished.
The count covers the checked folders. Later writes, other folders, and container storage can hold more work.

A zero count still warns before the lease ends.
Before an unrenewed lease ends, look for `lease.ending` in `dot_bridge events` or a desktop notification.
Run `dot_bridge compute save NAME` to save the work on this PC.

The timer does not renew a start that never passed its checks. That machine ends with its first grant, and the report
of the start says when. If only the timer was missing, it finishes the start itself within 10 minutes after the checks.
Later, `compute status` and `list` say that all checks pass now. Then `compute up --resume NAME` finishes the start.

Each profile's timer renews every due grant independently, even during a repair or copy. It checks up to four leases
at once, taking the least recently checked due leases first. Status reports `lease_timer_down` when the timer is down. Then `compute up`, `keep`, `extend`, `checkpoint`, `ssh`, `attach` and `proxy` start it again.

After an update, a new purchase waits for the previous lease timer to finish its work and hand over.
If another installation holds the profile with an incompatible timer, the command returns `lease_busy` before requesting a machine.
Follow its process-specific recovery command, then repeat the purchase.

Two installations can share a profile. The timer that runs visits the machines of both if it reads their records. If it
does not, `compute up`, `status`, `list` and `doctor` say so. They name its process if it is known, or a command that
shows it. End that process, and then run `compute up --resume NAME`.

Copy regular files under /workspace/outputs with `dot_bridge compute checkpoint LEASE --json`. The guest checks
available space in the checkpoint directory before writing a second copy of the ZIP as numbered parts. The result
gives the verified ZIP path and SHA-256. Publish finished guest files before copying.

After a successful checkpoint, a running profile recovery service checks the deadline and schedules another copy
within five minutes. Check the last tick in compute status. A failed final copy retains the lease;
`compute down LEASE --skip-copy` ends it without one. An expired lease frees its configuration without a command.

The service can stop a machine and start it again from its workspace, so a stopped lease stays until its grant is over. To
free its configuration earlier, use `compute down`. It waits up to 15 minutes for the machine to come back, so that
the timer can copy the outputs. Then it ends the lease without a copy.

Use `dot_bridge compute down LEASE --json` to checkpoint and retire a running draft. Progress goes to stderr. After
an acknowledged discard, the command waits up to six minutes until the service calls the machine deleted. A pending
result includes the cause and recovery command.

Use `dot_bridge compute reap LEASE --dry-run` to inspect pending cleanup, then
`dot_bridge compute reap LEASE --json` to retry that handle. An absent row reports no active record.

In a terminal `dot_bridge compute list` prints a table of the leases: size, disk, processes, age, end, kernel and
profile. A program gets the JSON report. Size, disk, processes and kernel are what the lease timer last saw, and the
column SEEN tells how long ago, so ls opens no connection. If the platform has started the machine again,
AGE also tells since when it runs, as in `2d4h, up 3h55m`. In JSON that is `platform_up_seconds`.

`dot_bridge compute top` shows every lease of every profile on this PC: processors, load, memory, disk, processes and
network, and below the table the reasons to act before one fails. It reads what the lease timers stored and needs no
sign-in. `--this-profile` leaves out the other profiles, `--watch` shows it again every 10 seconds, and `--json` has
the same keys for each lease, with `null` for an unknown value.

### Compute health

Run `dot_bridge compute health` to check the last observations across profiles on this PC. Exit 0 means every
profile was readable and there are no faults. Exit 1 means a lease or this installation needs attention. Exit 2
means a record could not be read, even if other faults were found. Remarks include local process memory usage.
Use `--json` to read the profile, cause, observation time and repair arguments for each fault.
A null timestamp means the record has no time for that observation. A null repair command means a person must act.

```json
{"schema":"compute-health/1","at":"2026-01-01T12:00:00Z","ok":true,"faults":[],"remarks":[{"code":"local_memory","rss_bytes":10485760,"text":"Local bridge processes use 10 MiB of resident memory."}],"unread":[],"counts":{"machines":0,"profiles":1,"faults":0,"unread":0},"oldest_visit":null}
```

| Fault code | What to do |
|---|---|
| `notification_failed` | Check the on_fault program in config.toml and run it with a sample notification. |
| `timer_missing` | The lease timer is stopped. Run `dot_bridge compute autostart check`. |
| `timer_stale` | The running timer missed its visits. Run `dot_bridge compute autostart check`. |
| `autostart_off` | Automatic timer restart is disabled. Run `dot_bridge compute autostart enable`. |
| `ends_soon` | The grant ends soon. Choose whether to keep the lease or save its outputs. |
| `renewal_failed` | The last renewal failed. Run `dot_bridge compute extend NAME --ttl 1h`. |
| `lost` | Contact was lost. Check the machine and recover its outputs when it returns. |
| `new_disk` | The disk identity changed. Check saved outputs before retiring the machine. |
| `lease_unfit` | The machine failed its fitness checks. Run `dot_bridge compute replace NAME --yes`. |
| `replaced` | Another machine has this identity. Verify its owner before reconnecting. |
| `start_incomplete` | Start did not finish. Run `dot_bridge compute up --resume NAME`. |
| `down_incomplete` | Retirement did not finish. Run `dot_bridge compute reap NAME`. |
| `disk_high` | Free disk space or move files off the machine. |
| `host_disk_high` | Delete unused files to free space in the host container. |
| `disk_filling` | Stop the growing writer or move its files. |
| `memory_high` | Stop or reduce the largest memory consumer. |
| `processes_high` | End surplus processes on the machine. |
| `relay_down` | The portal relay failed to start. Run `dot_bridge compute up --resume NAME`. |
| `no_answer` | The machine missed repeated visits. Check its load and available space. |
| `timer_hindered` | Inspect the reported timer failure and resolve its cause. |
| `replacement_old` | Inspect the old machine and save remaining outputs before retirement. |
| `signin_ended` | Sign in again for this profile. |
| `signin_ending` | Renew this profile's sign-in before its grant needs renewal. |
| `traffic_readable` | A guest that asked for WARP has readable traffic. Traffic is readable. Configure an encrypted route before sending private data. |
| `contract_changed` | The service answers a renewal in another way than this version expects. |
| `publication_deferred` | Close the programs holding the previous launchers so publication can finish. |

To receive changes, set `on_fault = ["program", "arg"]` under `[dot_bridge.compute]` in the profile's
`config.toml`. While the lease timer runs, it checks for changes at most once a minute and sends each observed
transition as one JSON line on standard input. A transition is claimed before the program starts. A crash
between the claim and delivery can lose the notification. Use `compute health` for the current state. The line contains the fault fields and a `state` of `begun` or `ended`. Handles and private paths are
redacted. Read the full repair arguments with `compute health --json` in the affected profile. The timer remembers
previous observations across restarts. It runs the argument list directly, one program after the other, and each as long as it needs.
`compute health` has a remark while one runs. `program_timeout = "10m"` beside `on_fault` sets a limit.

### Compute history

Run `dot_bridge compute history dev --since 30d --markdown` for a table covering any lease that used the
name dev and was active during the last 30 days. Omit the name to include every lease. Each profile retains
up to 5,000 rows. History starts with leases present at installation. An end reason of `unknown` means the
records do not establish what ended the lease. Use `--show-ids` to include handles.

```json
{"machines":[]}
```

### Compute find

Run `dot_bridge compute find nightly builds --json` to search current and former names, notes, profiles,
processors and sizes. Every word must match. Current leases and registered machines come first. Exit 1
means nothing matched.

```json
{"machines":[{"names":["builder"],"kind":"machine","active":true,"profile":"default","ended":null,"processor":null,"size":null,"purpose":"nightly builds","rules":null,"guide":null}]}
```

### Compute note

Run `dot_bridge compute note dev "nightly builds"` to set the purpose of dev. Use `--purpose`, `--rules`,
or `--guide` to update individual fields. Read a note by omitting the text. Add `--machine` to address a
registered host. Notes on a lease pass to its replacement.

```json
{"name":"dev","purpose":"nightly builds"}
```

To label a lease in this profile, run `dot_bridge compute assign LEASE "build team"`. The label appears in
`compute top` and grants no access. Remove it with `dot_bridge compute assign LEASE --clear`.

Run `dot_bridge compute each -- uptime` across profiles. To limit it to this profile,
use `dot_bridge compute each --this-profile -- uptime`. It leaves out the spare machines of `compute up --count` and
names them as `left_out_spare`. The bridge runs up to four commands at a time. Put each argument after
`--` as a separate shell word.

Commands receive EOF on stdin. After SSH starts, its deadline is 60 seconds.
Check remote work before repeating a timed-out command.

Read `machines` in the JSON response for each profile, name, handle and exit code or refusal reason. Exit 255
can come from SSH or the command. The CLI exits 1 if any machine failed or a registry could not be read,
and 0 on success, including when no leases were found. Check that `machines` contains each expected lease. Each output stream keeps up to 64 KiB.

Check `stdout_truncated` and `stderr_truncated`.
Invalid UTF-8 uses base64 in the corresponding field with `stdout_encoding` or `stderr_encoding` set to
`base64`. On exit 255, stderr contains a redacted SSH diagnostic.

The timer looks every 4 minutes, and every minute if there is a warning. A value older than 15 minutes has a `?`, and
its warning says "was". CPU and network are the mean between the last two looks.

Each entry of `warnings` has a `reason` for programs and a `text`. Status and ls show the texts of the first group too:
- `disk_high` and `memory_high` from 85 percent, `processes_high` from 60 percent of the limit
- `disk_filling`, full within 45 minutes if the disk goes on to fill as in the last minutes
- `host_disk_high`, less than 2 GB left in the container below a guest
- `busy`, `no_answer` and `relay_down`
- only in top: `ends_soon`, `timer_silent`, `timer_hindered` and `other_build`

`dot_bridge compute share dev --to bob --for 8h` hands a lease to another agent, tool or person for ordinary SSH. It
writes the folder `dot-bridge-shares/bob` in your home (`--out DIR` for another one) with an ssh_config, a
key for this share alone, the pinned host key and a README. Give bob the folder. Bob needs only ssh:
`ssh -F DIR/ssh_config dev`, also with scp, sftp, rsync and `-L`. Nothing in it names your profile's sign-in, the key
of the lease or another lease.

One folder is for one receiver. Leases of several profiles and builds can go into it, each under a name of its own
(`--as NAME`). The same command again moves the end. After you replaced a lease under the same name, it points that name
at the new one, and bob changes nothing. With `--key FILE.pub` bob gives you a public key, and no private key is made.

`compute share` lists who has what: the end, the sessions that run now and the last login. Status, ls and top show it
too.

`compute share dev --off` takes it back: every connection of bob through this PC ends within 2 seconds, and all
programs that bob started on the lease end, also those of sudo and those in the background. A later login of bob with
that folder says that the share is over. Containers and services
that bob made stay, because the machine runs them. If it does not answer, or a program does not end, the lease timer
repeats that part.
`--off --to bob` takes back everything that bob has. Without `--for` a share lasts 24 hours. Bridge limit (fixed): 30
days.

Bob cannot move that end, extend or end the lease, log in to another lease or use your sign-in. But know what you hand
over:
- On a plain lease bob has everything on it, as you have. In a guest bob has the whole guest, with sudo, and the
  network keeps the guest away from the container around it.
- Everybody who has the same lease can read the files of the others there.
- A guest that has joined your tailnet is a node of it, and bob has that node. So the tag of the guest must have no
  access in your tailnet policy.
- Bob can change what he has, so something of bob's can stay on it: files, containers, services, a key of bob's own. No
  way through this PC is left after the end. If you do not trust bob, end the lease afterwards and start a new one.
- While this PC is off, no way through it is open. A share with `--tailnet` and a group do not need it. Sessions still end at their time, and with them the programs that
  bob left in the background.
- Each share has a key of its own. After `--off` or its end the old folder opens nothing any more, also not the next
  share with bob, so give bob the new one. A key that bob gave you with `--key` is bob's, and opens each share for it.
- On this PC bob's ssh runs `dot_bridge compute proxy --share bob dev` with your profile. Every program that
  runs as you can read your files, also without a share. Somebody whom you do not trust needs another PC.
- The connections of bob count with yours for the limit of the relay.

For a receiver on another PC of your tailnet add `--tailnet`. It needs a guest that has joined the tailnet, and the
rules of the tailnet must let the receiver through to the port in the ssh_config. This way works while your PC is off.
Then the guest alone keeps the end, and whoever has a guest can change that.

`dot_bridge compute up box2 --group team` lets the leases of a group reach each other by name. On box1 `ssh box2`,
`scp file box2:/workspace/` and `rsync` work at once, and the same the other way. For a lease that runs, use
`compute group box2 --join team` or `compute group box2 --leave`. `compute group` lists the groups. With
`group = "team"` under `[dot_bridge.compute]` in config.toml each new lease of the profile joins that group, also one
that an agent starts, and `--group none` leaves one out. The name counts for all profiles on this PC, so leases of two
profiles can be in one group.

Each lease downloads podnet and checks its pinned SHA-256.
New pairs use a public relay and, when available, a public DERP server.

For a new group login, SSH tries the relay alone first when the lease has a separate relay pair.
This saves one extra round trip. If no byte comes back, SSH can try both ways once before sending a command.
An established relay-only login stays on the relay.
Transfers with scp, sftp, rsync and `compute copy` start with both ways and can switch during the transfer.
Existing pairs keep their original way until renewal.

SSH checks pinned host keys. Each lease keeps its private keys.
The relay sees no content, and this PC is in no connection. A lease outside of the group has no key and no name. The group
never uses your tailnet.

What works while this PC is off or asleep, and what waits for it:
- Every connection between the leases goes on, and new ones work too.
- News waits: a lease that joined, ended or was replaced. With the PC on, the others know it within about a minute.
- After a restart of the lease, a guest opens its door again by itself. A plain lease needs the lease timer for that.
- The relay lets others reach a lease for 72 hours. The lease timer renews that in the last hour, which ends the
  connections to the lease that run then. If this PC is away for longer, `ssh box2` stops, and works again some minutes
  after the PC is back.
- Each lease still ends with its last service grant, and only this PC renews that (`compute keep`).

A lease keeps its name and its keys over a restart. A new lease with the name of an ended one takes its place.
When a lease ends or leaves, each other lease closes its sessions within seconds of receiving the new list.
Other members stay connected. Updated group doors leave detached jobs running.

A former member may still know the relay token. It reaches only the SSH server, which refuses the removed key.
While this PC is off, nobody is taken out.

On the lease, the bridge adds `Include dot-bridge-group.conf` at the start of `~/.ssh/config`.
An existing host name with its own `HostName` or proxy keeps its route.
Leaving the group removes the managed include and group file while preserving your edits.
If the lease confirms removal but its local group key remains on the PC, leave reports pending cleanup.
Check the lease directory on the PC. The lease timer retries.

**Whoever controls one lease of a group controls all of them.** The key opens a shell on each, with sudo in a guest, and
with it everything that is there. It opens no port forwarding, no way to this PC, no sign-in and no lease outside of the
group. So use one group for work that you trust alike. No lease is in a group unless you ask, and a lease in a group
cannot be shared with `compute share`: the receiver could use its key.

After a share has ended, a lease can join, but what the receiver left there can use the group too. If somebody else
controlled a lease, `--leave` is not enough, because the keys of the others were open to that person. End all leases of
the group then.

The group door accepts up to 64 connections per lease. `ControlMaster` of OpenSSH puts several sessions into one connection.
Both login tries share 12 seconds. If neither answers, ssh names the slower way through this PC:
`scp -3 box1.dbr:FILE box2.dbr:FILE`, with the names of `compute ssh-config`. That needs no group and no relay.

The first `compute up` registers a check in the user's scheduler and reports registration at the end. The check uses a scheduled task on Windows, a systemd user timer on Linux, a launch agent on macOS. It
runs at each sign-in and every 5 minutes, opens no window and needs no administrator. The end of the last lease removes
it. After a move of the installation status says `outdated`, and the next `compute up` registers it again.

After `dot_bridge update` or an installer of the release, the running timer notices the new program within about 10
seconds. It ends its visits between two steps and starts the new timer. A guest that boots at that moment delays this. A
command that finds a lease in the hands of the old timer says so and waits 3 minutes at most.

On Windows, a direct `uv tool install --force` cannot replace the files of a running timer. The installation text at the
start of this document has the command that ends the timer first.

If the sign-in was revoked, the timer asks again every 5 minutes. It goes on at once after a new sign-in, without a
command. Until then `compute list` and `compute status` say since when it waits.

`dot_bridge compute autostart status` shows the registration. `compute autostart disable` and
`compute up --no-autostart` turn it off for good for the profile, and `compute autostart enable` allows it again. MCP
tools never register it.

For one lease, ordinary `compute down` checks /workspace, the home directory and /dev/shm.
It checks worktrees, uncommitted changes, local commits, stashes and recent loose files outside declared outputs.
It compares commits with local remote-tracking references. It never contacts the remote to check for missing commits.
With `--skip-copy`, the outputs count as unsaved too.

In MCP, `compute_down` with `skip_copy` checks for unsaved work even with `yes`. Use the command line to override a refusal.
When inspected paths overlap an earlier verified `compute copy`, the report names the source and destination.
The copy records where those files went at the time. Later edits still need saving, and retirement still needs confirmation.

The check counts recent files in `~/.local` and `~/.config`.
Packages, state and histories that package managers, shells and editors write there do not count.
If the lease has no start mark, it names the directories it could not check.
It can count credential-like names without inspecting their contents. Hidden credentials directly under the home may escape the count.
For containers, volumes and large files, run `dot_bridge compute unsaved` before ending a single lease.

Save unfinished work with `dot_bridge compute save dev`, or save and end the lease with
`dot_bridge compute down dev --save`. Both use PROFILE/.dot_bridge/saves/HANDLE. To choose a directory, run
`dot_bridge compute save dev ./recovery` or `dot_bridge compute down dev --save ./recovery`.

Save prints its current step, transferred bytes, total bytes to fetch and transfer rate on stderr. The JSON receipt goes to stdout.
After an interruption, repeat the command with the same directory to reuse verified blocks.

Run the receipt's `restore_argv` with an empty directory in place of EMPTY_DIRECTORY. The program makes it if it is not there.
It selects the saved snapshot even after a later save. For Windows path conversion and a WSL restore, see [Try a lease from PowerShell](#try-a-lease-from-powershell).

Names containing a colon or backslash need a POSIX filesystem on restore. Restore needs Git, tar, a POSIX shell and sha256sum or shasum.

The receipt lists what was left out. More than 10 entries for one reason are summed by folder. `manifest.json` in the save
directory names each one. A partial save exits with 2 and keeps the lease running, including with `--yes`. Its `detail`
says what is missing and gives the command that goes on. A failed save exits with 1.

Your new and changed files are saved, also those that Git ignores, settings such as `.vscode` and `~/.config`, and folders such as
`build` and `dist`. A link is saved as a link, and new files in the place that it leads to are saved too. A save can be partial if files look like credentials, exceed limits, change during the save or cannot be read.
Unfinished Git operations and work outside the saved folders can also make it partial.

A growing log can allow retirement when the final check verifies that its saved bytes still form the start of the same file.
A running bridge job may continue writing its output on the same file. The job ends with the machine, and later output can be lost.
For credentials, the name of a link counts and the whole path that it leads to.

The receipt also lists routine exclusions. These alone leave the save complete.
They include unchanged installation files in the home, sockets, running platform state and directories that tools can rebuild.
Manual edits inside these directories may be lost:
`node_modules` beside a `package.json`, `.venv` and `venv` with a `pyvenv.cfg` beside a `pyproject.toml`, `uv.lock`, `Pipfile` or
requirements file, `target` beside a `Cargo.toml`, `__pycache__`, `.pytest_cache`, `.ruff_cache`, `.mypy_cache`, `~/.cache` and the
caches of npm, Cargo and Go. A Git repository inside them is saved if it has a commit, stash or file of its own.

In a bare clone with worktrees beside it, only what Git itself made there is left to Git. Your own files are saved, also below names
such as `logs` and `info`.

Hooks, more local settings and your own files in a working repository's `.git` directory, for example an edited
`info/exclude`, a changed sample hook or the message of a commit that a hook refused, are kept to be read below
`patches/REPOSITORY/.saved`. The restore never puts them into force. A setting that can hold a password or run a program, such as
an alias, a filter or a credential helper, is there with its name and `(not saved)` in place of its value.

A login in an address is
`(taken out)`. The receipt counts these values, and they do not make the save partial. A working directory inside `.git` goes to `external/`, with `dot.git` in its path. A submodule without its work directory is named, and makes the save partial if it has commits or stashes of its own.

Git objects that no reference, reflog or index reaches, for example a dropped stash, come back in the restored repository: `git cat-file -p NAME` and `git fsck --lost-found` find them. A save takes up to 20,000 of
them and 16 MiB for each repository, the small ones first. The receipt gives the number and size of the rest. They do not make the
save partial, because Git itself deletes them after some time.

A file that you staged once and dropped has no name, so nobody can tell whether it is a credential.
The receipt gives the number and size of such files, and only `--include-credentials` saves them.

A remote is one that lies outside this machine. A directory, `file://`, `localhost`, an address or a name of the machine, an SSH
alias that leads to it and a host name without a dot are none.

This holds for `compute down` without `--save` too. After
`git remote set-url` from a directory to a server, a branch counts as outside once Git has noted a push or fetch.
A commit that is on no branch of a remote is searched for credentials, files over the limit and LFS files. What a remote has
already is saved as it is there. If the history does not fit into the limits of a save, it begins at the commits that the remote has.

The receipt says so, your own commits are complete, and `git fetch --unshallow` brings the rest back. New and changed files are
saved before any history. LFS payloads are never saved: those of commits that no remote has make the save partial.

A save takes /workspace, the home directory and, after all that, your new files in `/tmp`, `/var/tmp` and `/dev/shm`. Files of
the platform, links, sockets and empty lock files there are left out. It names what it finds elsewhere and does not take it:
volumes and running containers, and new files in `/srv`, `/opt`, `/mnt`, `/media`, `/root`, `/usr/local`, `/var/www`, the usual
database directories and directories of your own below `/`. Unless they are empty, they make the save partial. The receipt
counts stopped containers. Changes in `/etc` and installed system packages are not looked at.

Bridge limit (fixed): 256 MiB for one save and 128 MiB for one file. A second copy of the same content does not count.
/workspace and Git repositories go first, then the home directory, then files that Git ignores, then tools, then temporary files, and in each of
them the small files first. Exceeding these general limits makes the save partial.

Restore applies selected Git settings for identity, branches, remotes, fetch, pull and push.
SSH usernames are allowed. By default, save excludes HTTP URLs with login details or query strings and remote URLs containing passwords.
The receipt counts withheld setting values as routine exclusions. Use `--include-credentials` only if the destination can hold secrets.
Other custom settings stay under `patches/REPOSITORY/.saved` for inspection.

A completed save with routine exclusions reports
`saved_with_exclusions`. Declared outputs normally travel through retirement. Use `dot_bridge compute save dev --include-outputs`
to put them in the offline save. Credential screening uses filename patterns. File contents and Git history can contain
secrets.

Use `--include-credentials` to include credential-like files, Git objects without a name and all values of Git settings. Choose a fresh directory when switching back
to a credential-excluding save. Before discard, `down --save` checks the saved files again and keeps the lease if they changed.
Stop writers before saving because work written after the final check can still be lost.

A copy to or from the lease, an upload, or a foreground command started by this version in the same profile keeps the lease open. Repeat retirement after it finishes.
Finish commands started by older versions before retiring the lease.
Stop writers on the machine and transfers from other computers before saving because this PC cannot see them.

Released compute timers share one profile lock and use the allocation timestamp in a running lease to calculate its requested lifetime.
The current timer stores a verified renewal with its grant, so a successor can recover after the caller exits.
Free space before handing an already full, older journal to the current timer, because an emergency renewal can otherwise be requested twice.

An idle SSH shell, master connection, or recognized editor server can stay open during retirement.
`ssh_command_active` names active SSH work and hides private argument values.
Repeat `compute down LEASE --yes` to end that work, including during the final copy.

`compute down` does not see a program that left its login wholly, in a session or a container runtime of its own.
List such work first with `dot_bridge compute job list LEASE` and `dot_bridge compute ssh LEASE -- docker ps`.

If a job start went unanswered, retirement with `--yes` reserves its request ID before discard.
A new job start after a save requires another `compute down LEASE --save`.

For setup, `setup_result_missing` means the machine has the request receipt but lacks its result.
After `setup_request_missing`, automatic replay requires the original receipt directory and matching disk marks.
The disk mark is `/workspace/.dot-bridge-lease`, or `/etc/machine-id` in a guest.
A changed disk or history returns `setup_disk_changed` or `setup_history_changed` and leaves the next decision to you.

If work would be lost, `compute down` lists it and asks whether to continue. Without a terminal it returns
`unsaved_work` and exit 1. A clean scan lets retirement proceed without a prompt. If the scan cannot finish,
`unsaved_unknown` gives the cause. Fix it and retry while the lease is available.

A job that still runs also counts as work. The answer names it and the command that waits for it, for example
`dot_bridge compute job wait dev train`. `down --save` saves the files first and then keeps the machine for the job.
Repeat either command with `--yes` to end the job with the machine. A job that has ended does not hold the machine.

To keep the work, stop writers and run `dot_bridge compute down dev --save`, using your lease name in place of dev.
Use `--yes` on ordinary retirement only when you have saved what you need or intend to discard it. `env stop` checks compute leases too. Its `--yes` skips that check entirely.

If the request for a machine gets no answer, one may exist that nobody can find. No read of the service names it, and no
record extends it. It ends by itself with its first grant, at most about 6 hours after the start. The start, `compute
reap HANDLE` and `compute down LEASE` say so with the time. Bridge limit (fixed): 180 seconds after the request, the
lease timer or `compute reap LEASE` frees the name and the configuration, and you can start again.

If the configuration shows a container, the bridge looks into it first, because another computer of yours can have
started it. The lease of another computer is left alone, and this start is over. A container with programs or new
files, or one that does not answer, is left alone too, and the start stays open until that container ends. A stopped
container can come back with its files, so it counts as ended only when its grant is over. Only a container from the
time of the request that nobody marked or used within 10 minutes is ended.

That look sees /workspace, the visible part of the home directory, `.ssh`, `.bash_history` and `.local/state`. It does
not see other hidden folders or /tmp. Every start marks its container with a lease folder, but older versions of the
bridge do not mark an `env start --draft`. Update the bridge on all your computers, or keep work in /workspace.

In each container the platform runs an SSH server of its own on port 22 of every address, and it asks for no key. So
every program that reaches the network of the container gets a shell in it. On a plain lease this includes each program
of a nested container, for example of Docker or rootbox: run no image there that you do not trust.

A guest is kept away from it. Both of its networks close all private, shared, link-local and loopback addresses, and
podnet gets a rule for any other address of the container.
The new router also blocks the host's own addresses by default.
The admission asks the guest whether that holds. If not,
`advice` has a line `container`. Containers inside the guest use the network of the guest, so the same holds for them.

This closes the network. It is no wall against somebody who attacks the guest kernel: that kernel is a program of the
container's user, and whoever takes it over has the container.

The home directory of a direct host (`--plain`) belongs to its user. Toolchains, packages and dotfiles never affect
admission: a missing tool gives a line under `advice`, and only a new host also needs network, clock and rootbox.

The bridge attests only its own programs, sshd and the CA files. If one of them changed, connections are refused
with its path. `dot_bridge compute repair LEASE` shows what differs and `--apply` restores it from the installer of
that lease. It works while SSH refuses and keeps a replaced file.

Status of a direct host counts its processes and warns from 60 percent of the limit of about 32,000. It reports
`reaped: false` when nothing on the host reaps ended sessions. Forwarded ports of a direct host listen on loopback
only.

Check the selected slot before you start. Export results before you stop the lease.

Run `dot_bridge env start --json` and use the returned lease handle.

The default starts a no-turn fork with a container. No model heartbeat is needed.

Check `dot_bridge env status --worker HANDLE`, then `dot_bridge env exec --worker HANDLE -- echo OK`.

For a background job in the guest use `setsid sh job.sh </dev/null >job.log 2>&1 &`.

Always run `dot_bridge env stop --worker HANDLE` in cleanup and verify termination. Retry cleanup_pending.

""".replace("PODNET_TAG", PODNET[1])
    .replace("PODNET_BUILD", PODNET[0])
    .replace("PODNET_BEFORE", PODNET[2])
    + MUTATION_POLICY
    + """

Normal MCP shutdown tries to stop its handles. A crash can leave compute running.
Local stdio can adopt a supported lease once its previous stdio process exits.
Use the originating session while its owner runs.

If an older HTTP lease lacks an owner lock, use the original session or ask cloud support.

After an MCP owner exits, run `dot_bridge env stop --recover --worker HANDLE` in the original profile.
The CLI checks the account, owner lock and remote state before cleanup.
A completed worker can release its container. Use a new managed worker for fresh compute.

Attachment and inventory timings overlap. For writes, `rpc_ms` measures transfer.
`staging_ms` covers preparation, verification, rename and cleanup.

CLI handles survive exit. Use --draft for a container with no thread on your worker configuration.

Doctor and `dot_bridge env gc` check pending cleanup and preserve running forks and drafts.
Check `managed_slot` for the fork reservation, owner status and retry delay. Follow the recovery command.
If the bridge cannot verify a release, check `blocked_check` and the inventory. Keep the reservation files.

Stop MCP handles in the same session. Use `env_stop` for a pending setup lease that belongs to that session.
Run `dot_bridge env start --allow-adoption` for CLI transfer.
Use `env_start(adopt_worker="HANDLE")` on local full stdio.

Pass only `adopt_worker`. The bridge checks the account and ownership. HTTP clients cannot adopt a handle.

Check the original setup error. If creation lost its reply, the bridge checks the owned configuration and inventory.
It keeps the reservation when it cannot verify the draft. Retry `dot_bridge env gc` after the reported delay.

Check configuration.source and configuration.fallback in the start result. Drafts report owned:draft.

If a concurrent start reserves the configuration, `compute_slot_held` means to wait or choose another configuration.
Local reservations on the bridge host: one container fork per workspace member for the OS user and one draft slot for each configuration. On one account seven drafts and a fork ran together.
Each slot has its own cooldown.
Use `dot_bridge env preflight --target pc` for redacted readiness without execution. A refusal exits nonzero.

The --proxy option on env start and tailnet join setup install a guest shell helper.

Run `dot_bridge configuration pool add 1` only when you want another configuration.
Plan for persistent configurations. Stop their machines before removal.
Contention never adds configurations automatically.

Numbered worker configurations are named 'dot-bridge vm-pool N'. Each adds a draft slot.
`env start --draft` takes any free worker configuration, numbered ones included. `--config-name NAME` takes that one.
The bridge silently skips records without an owner principal and records owned by another principal.
For check_delivery, inspect the original submission before retrying. Fleet keeps unresolved briefs and reports
teardown_error when cleanup fails.

Request named outputs before release.

```text
worker_spawn(name="rotate",environment="managed",allow_writes=true,files=["a.png"],
            outputs=["out.png"],prompt="Rotate a.png clockwise into /workspace/out.png")
```
Read native images or resources and the artifacts manifest on page zero of wait or result.

Fetch individual members for deferred batches over 32 MiB. Capture verifies generation, containment and SHA-256.
"""
    + f"Capture uses {CAPTURE_SINGLE_KIB} KiB chunks for one path and {CAPTURE_MULTI_KIB} KiB for several paths."
    + """

Use `worker_result(name="rotate",export_artifacts=true,dest="checkpoint")` before close.

Pin expected_generation_id and expected_completion_id. Exports are atomic per file and grouped by assignment.

Restore via files on a fresh spawn. Session memory holds 256 items or 128 MiB for up to one hour.

Compact listings show lifecycle, activity and a five-second release_warning. Released workers reject sends with
worker_lost.
"""
)

# The README "Full set groups" table. docs --check fails when a full-set tool is missing here or a name is unknown.
TOOL_GROUPS = (
    (
        "Messaging",
        ("dot_list", "dot_send", "dot_read", "dot_react", "dot_mark_read", "dot_upload_file", "dot_download_file"),
    ),
    ("Elicitations", ("dot_elicitation_get", "dot_elicitation_respond")),
    (
        "Orchestration",
        (
            "dot_threads",
            "dot_start_thread",
            "dot_computers",
            "dot_computer_action",
            "dot_cloud_computer_status",
            "dot_cloud_computer_action",
            "dot_runtime_action",
            "dot_automations",
            "dot_automation_action",
            "dot_activity",
            "dot_plugins",
            "dot_usage",
            "dot_models",
            "dot_quota",
            "dot_analytics",
        ),
    ),
    (
        "Projects",
        (
            "dot_project_run",
            "dot_project_fanout",
            "dot_project_list",
            "dot_project_status",
            "dot_project_reset",
            "dot_project_archive",
        ),
    ),
    (
        "Delegation",
        ("dot_delegate", "dot_delegate_status", "dot_delegate_wait_any", "dot_delegate_cancel", "dot_delegate_list"),
    ),
    ("Supervision (rooted stdio only)", ("dot_supervise",)),
    ("Local executor", ("dot_exec_agents", "dot_exec_activity", "dot_exec_command_output", "dot_exec_kill")),
    (
        "Environments",
        (
            "env_start",
            "env_status",
            "env_exec",
            "env_read",
            "env_write",
            "env_stop",
            "env_ls",
            "env_push",
            "env_pull",
            "env_info",
            "env_history",
        ),
    ),
    # R2: also served alone by tool set compute (with the Environments group).
    (
        "Compute",
        (
            "compute_up",
            "compute_list",
            "compute_status",
            "compute_exec",
            "compute_job",
            "compute_push",
            "compute_pull",
            "compute_back",
            "compute_away",
            "compute_extend",
            *(("compute_clone",) if compute_clone.OFFERED else ()),
            *(("compute_replace",) if compute_replace_gate.OFFERED else ()),
            "compute_down",
            "compute_checkpoint",
            "compute_reap",
        ),
    ),
)

# Hand-written lines may repeat a fact's value only when the line states another fact with that value. Each
# entry is (fact, phrase on the line). Keep the reason next to it.
FACT_EXEMPT = (
    ("codex.host_timeout_s", "proactive refresh window"),
    ("codex.host_timeout_s", "catalog cache is keyed"),
    ("codex.host_timeout_s", "characters of redacted upstream text"),
    # These limits belong to other surfaces, outside the named-worker facts.
    ("limit", "one item is cut at 60,000 characters"),
    ("limit", "Page limits are capped at 32."),
    ("limit", "Delegation has a depth limit of 1"),
    ("limit", "300 characters of redacted upstream text"),
    ("limit", "up to 128 characters | model for requests"),
    ("codex.minimum", "bundled Codex"),  # the Codex version a tested Desktop build bundles
    ("codex.minimum", "treats streamed"),  # observed behavior of one Codex release
    ("codex.minimum", "tested Codex"),  # the Codex release a gateway test used
    # A sample `confirmed` line in a code span, where an inline fact marker would show as text.
    ("agents.context_window_fallback_effective", "ok window"),
)
