---
name: dot-bridge-compute
description: "Run compute without a Dot worker. Manage leases, configurations, snapshots and container Dot workers. Join, inspect or leave a tailnet. Use tailnet ssh or scp, move files and check lease lifetime."
---
<!-- bridge-sha256: PinnedSha256=bef168905a95ded3bab83769feaab1d4a0fc34f2dac21c5532e486981805f96c -->

# dot-bridge-compute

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

## Managed worker on the gateway host

Ask for `worker_spawn(name="review", prompt="Print the hostname", environment="managed")` on the client.
Use Dot credits. Check the route. Wait for the first turn.

The first container Dot worker creates the private configuration `dot-bridge cloud worker` at the service.
It stays there until you delete it with `dot_bridge configuration delete NAME`.
The receipt says so in `creates_configuration`.

inputs_ready covers file staging only. It can be true before startup when you send no files. Before execution, check worker_list. Wait for exec_ready=true and inputs_ready=true.

Local reservations on the bridge host: one container fork per workspace member for the OS user and one draft slot per owned configuration. On one account seven drafts and a fork ran together.
MEASURED (forkprobe, DOGF:93): four no-turn forks ran together across two members of one workspace.
A capacity refusal delays only the affected slot.

Bridge limit: 8 running workers per MCP session.
The gateway request body limit defaults to 64 MiB (--max-body-mib).
The profile queue separately allows 8 managed jobs and 64 MiB,
including queued follow-ups.

Queued follow-ups count towards both limits. Check `queue_reason` and `queued_s` in `worker_list`.
Set `queue_timeout_s` for queueing. The default is 300 seconds.

The timeout starts at admission or after staging, whichever comes later. It sets an approximate limit on model time. Cancellation and cleanup can take longer. Acquisition and fork use a separate startup budget. First-turn input staging has its own budget.

Allow up to 210 seconds for first-turn staging. Follow-up uploads precede admission.
Check `input_route` for the transfer and `route` for the worker. The bridge can group three or more files up to
4 MiB each in a verified archive. It uploads larger files individually.

Give a managed worker one bounded job per turn. Ask it to keep state in `/workspace/NOTES.md`.
Use follow-up turns for more work. Check `staging_ms`, the UTC `turn_deadline` and `time_left_s` while running.

Check `managed_slot` for forks in `bridge_capabilities(refresh=true)`.
Poll `bridge_capabilities(slot_only=true)` for the fork alone.
Run `dot_bridge doctor` for a held reservation.
Use `dot_bridge env gc` to check orphaned reservations. Keep the files if `blocked_check` reports missing evidence.

For `cleanup_pending`, follow `next_call`. Use `dot_bridge env gc --recheck HANDLE` after you find new evidence.
Check Docker storage with `dot_bridge env info --worker HANDLE --docker`.

For direct commands, try `dot_bridge env start --draft`. A draft slot may be free.
Use `dot_bridge configuration pool add 1` only if you want another configuration. It stays until you delete it.

`dot_bridge configuration pool update --dry-run` shows which numbered configurations have an older setup.
Without `--dry-run` it names them, asks and updates one after the other. Each one usually takes 2 to 4 minutes.
Press Ctrl+C to stop. Run it again to go on.
Releases before this one cannot use an updated configuration.

The service does not say which configuration a running machine uses. A machine of another computer stays unseen.
Update and delete therefore change only configurations that this computer made, and the question names the risk.
All others stay as they are and usable. You may know that no other computer runs a machine on one of them.
Then name it with `--not-in-use` for `configuration pool update` or `configuration delete`.

`dot_bridge configuration delete NAME` deletes a configuration for good and asks first.
One with a draft, a lease or a selection stays. Then the command deletes none.

Another computer can update the configuration of your lease. Your machine keeps its setup and stays usable.
If somebody deletes the configuration, the machine ends with its grant. The bridge settles the lease then.

A worker can keep its container for follow-ups.
A batch assignment can release its container once the bridge verifies its outputs.
For `outputs_incomplete`, follow `next_call`. Answer questions and read replies before file recovery.

Save verified files with `allow_partial=true`. Keep `unpublished_only=true` when present.
Verify each export before you accept the proposed `abandon` list. Close checks for late files.
An idle worker can yield to queued work.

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

Reserve the worker tag for this bridge.
Reap checks the recorded node and hostname, closed worker, shared reservation and offline age.
Review unknown devices in the Tailscale console.
Bad credentials can block spawn. A later join error can leave the turn intact.

Preview the tagOwners change with `dot_bridge tailnet setup --tailscale-credential-file FILE --dry-run --json`.
OAuth setup needs `policy_file` access.
Review the proposed line. Repeat with `--yes` instead of `--dry-run` to apply it.
An empty owner list lets Tailscale administrators apply the tag.

After setup, you may replace the API token with scoped OAuth credentials and revoke the token.
An auth key alone cannot list or delete devices for verified teardown.

Only the operator manages membership. Verify the joined peer before SSH or SCP.

Tailnet setup only checks tag policy. If registration repeatedly returns 403, ask for a trusted HTTPS control relay.
Set `DOT_BRIDGE_TS_CONTROL_RELAY` or save its URL in `~/.config/dot_bridge/control-relay`. Retry the join below.

The relay carries the joining device's control, DERP and SSH traffic. Key minting and device API calls do not use it.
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


Check a machine file with `dot_bridge compute spec check build.toml`, then use `dot_bridge compute up dev --spec build.toml` and `dot_bridge compute apply dev`.

## Compute only with native subagents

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

## Compute without model calls

Use `dot_bridge env preflight --target pc` to check readiness without executing anything.
Run `dot_bridge env start --json`. This starts compute without a model turn.

Substitute the returned worker for HANDLE. Verify running state before exec.
For transfer to local full stdio, start with `dot_bridge env start --allow-adoption`.
Call `env_start(adopt_worker="HANDLE")` in that session. HTTP clients cannot adopt a handle.

Prefer the originating session. Normal shutdown tries to stop the lease. A crash can leave compute running.

Stop a live MCP lease from its owning session. If a local stdio owner exits and its lease is still
running, another local stdio session can adopt it with `env_start(adopt_worker="HANDLE")`. For a
verified orphan from an HTTP session, use `dot_bridge env stop --recover --worker HANDLE`.
Attachment and inventory times overlap. For writes, `rpc_ms` measures transfer.
`staging_ms` covers preparation, verification, rename and cleanup.

For guest background work use `setsid sh job.sh </dev/null >job.log 2>&1 &`.
Finish with `dot_bridge env stop --worker HANDLE`. Check for deletion.

The full set lists `env_start` and `env_stop` even when the server blocks mutations. Full stdio allows mutations by default. To block them, start `dot_bridge mcp --tool-set full --disable-destructive-tools`. To restore access, restart stdio without that flag.

HTTP blocks mutations by default. To allow them, start `dot_bridge serve --mcp-tool-set full --enable-destructive-tools`. The `compute` set follows the same rule with `--tool-set compute` and `--mcp-tool-set compute`.

Doctor and env gc retry pending cleanup and preserve running forks and drafts.
Export named outputs before release. Check the SHA-256 digest. Restore via files.

## MCP compute tools

An agent without a shell starts `dot_bridge mcp --tool-set compute`. It serves only the `env_*` and `compute_*`
tools, with no Dot worker and no model turn. The `full` set serves them too.
Each `compute_*` tool runs the code of its CLI command, with the same admission checks, evidence and refusals.

Call `compute_up(ttl="2h")` for a lease: a draft on the compute configuration with a guest by default.
It returns the compute/1 report without null fields. Check `state`, `reason` and `next`, the next MCP call.
When `next` lists `missing`, supply those arguments.

Pass the returned `handle` as `lease`. A guest name or NAME.dbr works too.
`compute_exec` runs argv over SSH like `compute ssh LEASE -- CMD` and returns the exit code, stdout and stderr.
For a command that takes longer than one call, use `compute_job` with `action=start`. It goes on without this server.
`action=wait` waits for the end and returns its `exit_code`, `action=log` reads the output. Follow `next`.
`compute_push` and `compute_pull` move one file under the server's file root.

The guest and the bridge each compute the sha256. A mismatch keeps nothing and returns `env_integrity`.
`compute_status` and `compute_list` read the lease and the profile's resources.
Always finish with `compute_down`; `retirement.lease_absent` confirms the record is gone.

`compute_extend` runs `compute extend`. A short grant is an MCP error with `short_grant`,
the effective `expires_at` and `next`, a `compute_checkpoint` call. Copy outputs before that deadline.
`compute_checkpoint` and `compute_reap` run `compute checkpoint` and `compute reap`.

A requested operation (`compute_up`, `compute_extend`, `compute_down`, `compute_checkpoint` and `compute_reap`) that ends with a nonzero CLI exit code
is an MCP error. For a short grant the error names the deadline that now applies and the next step.
A read stays an observation: a degraded `compute_status` or a partial `compute_list` reports `exit_code`.
OpenSSH runs with no inherited stdin; uploads send only the file. Output and transfers are streamed and capped.
An OpenSSH transport failure (`transport_failure`) returns one redacted diagnostic line.

Over HTTP the tools need an initialized MCP session: send its Mcp-Session-Id header.
Since 0.2.0 this holds for every `env_*` tool too; sessionless HTTP requests get `session_not_found`.

A session reaches only the leases it created, and replies list only its own leases and audit rows.
A session that owns a compute lease is not evicted for capacity. When it ends, the lease keeps running
under its own lifetime; the compute CLI on the gateway host still reaches it.
HTTP needs `--enable-destructive-tools` for the set's mutating tools: `compute_away`, `compute_checkpoint`, `compute_down`, `compute_exec`, `compute_extend`, `compute_job`, `compute_pull`, `compute_push`, `compute_reap`, `compute_replace`, `compute_up`, `env_exec`, `env_pull`, `env_push`, `env_start`, `env_stop` and `env_write`.
The other tools of the set only read.


A published snapshot can still have a running onboarding environment.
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
Run `dot_bridge env gc` to reconcile a stopping profile reservation. Local inspection alone cannot release it.

### Docker and packages in a managed container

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

MEASURED in one managed container with RootlessKit and Podman 5.4.2.
The account could create a user namespace and open both FUSE and TUN devices.
It had no subordinate IDs. RootlessKit refused to start.

Podman served a Docker socket using one mapped ID and fuse-overlayfs.
A root-owned image ran with Compose. Plain `docker build` failed because BuildKit needed group 42 to unpack its image.
A build using a non-root user also failed with the legacy builder.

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
Installed packages stay inside the box. Export results from /workspace before stopping the lease.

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

### compute

`Run leases without a Dot worker, and list this profile's leases and the other cloud resources and bridge records it can see.`

```sh
dot_bridge compute list --offline
```

### compute up

`Allocate an owned draft and verify its SSH routes.`

```sh
dot_bridge compute up dev --ttl 2h --json
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `[NAME]` | `optional` | `A name for the lease, for example dev. Every compute command takes it, and ssh takes dev.dbr.` |
| `[NAME ...]` | `optional` | `Additional leases to start in parallel with the same settings and setup script.` |
| `--compute-configuration NAME` | `optional` | `Exact owned configuration name. Default: the first one of this profile without a lease.` |
| `--name NAME` | `optional` | `The same as NAME.` |
| `--add-configuration` | `optional` | `If no configuration is free, create one more and prepare its image, usually 6 to 10 minutes. Bridge limit (fixed): 30 minutes. Several names make theirs side by side. A configuration stays until you delete it with dot_bridge configuration delete.` |
| `--net {passt,podnet}` | `optional` | `UML guest network (default: podnet, with automatic passt fallback).` |
| `--via {warp,out}` | `optional` | `New guest route. Default out uses the platform proxy. warp: that proxy cannot read headers or body. Everyday work is as fast as with out, large downloads are three to four times slower.` |
| `--no-fallback` | `optional` | `Keep only the selected guest route. If it fails the guest loses network access.` |
| `--size SIZE` | `optional` | `Explicit UML allocation such as 4v24g53d.` |
| `--ram-percent {80,90}` | `optional` | `UML guest RAM share (default: 80).` |
| `--persistent-tailnet` | `at most one in group 1` | `Require persistent tagged UML enrollment.` |
| `--ephemeral-tailnet` | `at most one in group 1` | `Select ephemeral tagged UML enrollment.` |
| `--tailscale-credential-file FILE` | `optional` | `Local Tailscale credential file (overrides DOT_BRIDGE_TS_CREDENTIAL_FILE).` |
| `--usable` | `optional` | `Return when a verified guest SSH route is usable. Remaining checks continue on this PC.` |
| `--plain` | `optional` | `Use the existing container SSH mode.` |
| `--direct-tailnet` | `optional` | `Let the container reach your tailnet over direct UDP, through a node that the service runs beside it. Faster than its own Tailscale, but the whole internet of the container then depends on that node.` |
| `--ttl TTL` | `optional, default 2h` | `Lifetime to ask the service for, from allocation, for example 90m. The timer renews the service grant up to then. The lease ends with the last grant, which can be later.` |
| `--keep [DURATION]` | `optional` | `Renew the lease for this long, for example 48h. Without a value: until compute keep --off.` |
| `--output OUTPUT` | `optional, repeatable` | `Workspace-relative checkpoint output. Repeat for multiple paths.` |
| `--route {auto,portal,tailnet}` | `optional, default auto` | `Preferred SSH route.` |
| `--group TEAM` | `optional` | `Let the leases of this group reach each other by name with ssh, scp and rsync, also while this PC is off. Default: dot_bridge.compute.group of the profile. none: no group.` |
| `--resume LEASE` | `optional` | `Verify an existing compute allocation again.` |
| `--setup FILE` | `optional` | `Run a nonblank script of at most 1 MiB without NUL bytes. When the lease is ready, start job setup and wait for it.` |
| `--setup-timeout DURATION` | `optional` | `Limit each setup script on its lease, for example 10m. The default has no limit.` |
| `--count N` | `optional` | `Give out the best N machines (1 to 200), named NAME-1, NAME-2 and so on. Screen the hosts before starting their guests. Run setup and checks on selected machines, then end unused leases.` |
| `--over M` | `optional` | `Target N to 400 machines. Default: 1.6 times N, rounded up. Spares need free configurations.` |
| `--cpu TEXT` | `optional, repeatable` | `With --count: give out only machines whose processor has TEXT in its name, for example 9V74. Repeat it to allow several.` |
| `--tools A,B` | `optional` | `With --count: the programs that the check asks for.` |
| `--continue LIST` | `at most one in group 2` | `Go on with an unfinished --count, by the name of its list.` |
| `--cancel LIST` | `at most one in group 2` | `End the machines of an unfinished --count that were not given out. One with anything on it stays and is named.` |
| `--no-autostart` | `optional` | `For all machines of this profile, until compute autostart enable: never let the scheduler of this PC start the lease timer after a sign-in or a crash.` |
| `--spec FILE` | `optional` | `Allocate and configure from a machine file or saved name.` |
| `--dry-run` | `optional` | `Show machine-file parts before allocation.` |
| `--download-url HTTPS_URL` | `optional` | `Measure the first 1 MB of an HTTPS object. On up, use with --count.` |
| `--probe-url HTTPS_URL` | `optional, repeatable` | `Choose an HTTPS endpoint without credentials, query or fragment. Repeat for up to four endpoints. On up, use with --count.` |

A setup can be interrupted. Then repeat the command with `--resume LEASE --setup FILE`. Use `--continue LIST` for a fleet. The bridge checks the saved setup request ID. 

The outcome can be unknown. Then inspect the lease. Do this before you change the script for a new run.

### compute apply

`Check and apply a lease's machine file.`

```sh
dot_bridge compute apply dev --dry-run
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `NAME` | `required` | `handle` |
| `--spec FILE` | `optional` | `Use a different machine file.` |
| `--only PART` | `optional` | `Select a part or a group such as repo.` |
| `--dry-run` | `optional` | `Inspect the lease without applying changes.` |

### compute spec

`Inspect machine files.`

```sh
dot_bridge compute spec list
```

### compute spec check

`Validate a machine file and its local inputs.`

```sh
dot_bridge compute spec check build.toml
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `FILE\|NAME` | `required` | `Machine file or saved name.` |

### compute spec list

`List named machine files in this profile.`

```sh
dot_bridge compute spec list
```

### compute spec show

`Show the lease's saved machine file and whether its source differs.`

```sh
dot_bridge compute spec show dev
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--file` | `optional` | `Print a reusable machine file with its saved inputs.` |
| `NAME` | `required` | `The name or the handle of a compute lease.` |

### compute spec from

`Export a running lease as TOML.`

```sh
dot_bridge compute spec from dev
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `NAME` | `required` | `The name or the handle of a compute lease.` |

### compute replace

`Try four same-kind candidates and replace the lease after a verified copy.`

```sh
dot_bridge compute replace dev --json
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--dry-run` | `optional` | `Preview name transfers, group notifications and access blockers.` |
| `--yes` | `optional` | `Authorize paid candidates and the reviewed handover.` |
| `--end-old` | `optional` | `End the old lease after final checks. A file saved in the last seconds can be lost.` |
| `--setup FILE` | `optional` | `Run this script on the copied candidate before moving the name.` |
| `--setup-timeout DURATION` | `optional` | `Limit replacement setup, for example 10m.` |
| `[NAME]` | `choose one in group 1` | `The name or the handle of a compute lease.` |
| `--unfit` | `choose one in group 1` | `Replace the leases currently measured as unfit.` |
| `--trial PROGRAM` | `optional` | `Run this workspace-relative executable on the candidate and require exit zero.` |
| `--input NAME` | `optional, repeatable` | `Copy this top-level workspace entry and the trial program first. Repeat for additional inputs.` |
| `--expect FILE` | `optional, repeatable` | `Require this workspace-relative trial output. Repeat for multiple files.` |

### compute guest

`Start, stop or inspect the guest of a lease.`

```sh
dot_bridge compute guest ident LEASE
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `{up,stop,restart,kill,status,ident}` | `required` | `guest action` |
| `LEASE` | `required` | `The name or the handle of a compute lease.` |
| `--net {passt,podnet}` | `optional` | `Guest network selected on first boot.` |
| `--ram-percent {80,90}` | `optional` | `Guest share of the container memory limit.` |
| `--size SIZE` | `optional` | `Explicit allocation such as 4v24g53d.` |

### compute ssh

`Open SSH or run the command after --.`

```sh
dot_bridge compute ssh LEASE -- id -un
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--ssh-target {guest,container}` | `optional, default guest` | `The SSH server to reach: the guest (default), or the container that runs it.` |
| `--ssh-backend {openssh,podssh}` | `optional` | `Choose the SSH client for this command.` |
| `HANDLE` | `required` | `The name or the handle of a compute lease.` |
| `-L SPEC` | `optional, repeatable` | `Forward a local port to the lease, as in ssh: PORT:HOST:HOSTPORT.` |
| `-R SPEC` | `optional, repeatable` | `Forward a port of the lease to this PC, as in ssh: PORT:HOST:HOSTPORT.` |
| `-D SPEC` | `optional, repeatable` | `Open a local SOCKS port through the lease, as in ssh.` |
| `-N` | `optional` | `Run no command, only forward ports.` |
| `--route {auto,portal,tailnet,platform,rendezvous}` | `optional, default auto` | `Select an SSH route. auto takes the portal, and the platform's own tunnel if the portal is slow or fails, then the tailnet.` |

### compute attach

`Attach to tmux main.`

```sh
dot_bridge compute attach LEASE
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `HANDLE` | `required` | `The name or the handle of a compute lease.` |
| `--route {auto,portal,tailnet,platform,rendezvous}` | `optional, default auto` | `Select an SSH route. auto takes the portal, and the platform's own tunnel if the portal is slow or fails, then the tailnet.` |

### compute proxy

`OpenSSH ProxyCommand for a lease: the owner portal, the platform's own tunnel or the rendezvous route.`

```sh
dot_bridge compute proxy LEASE.dbr
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--ssh-target {guest,container}` | `optional, default guest` | `The SSH server to reach: the guest (default), or the container that runs it.` |
| `--route {auto,portal,platform,rendezvous}` | `optional, default auto` | `auto takes the portal, and the platform's own tunnel if the portal is slow or fails.` |
| `--replacement-copy REPLACEMENT_COPY REPLACEMENT_COPY` | `optional` | `Internal destination handle and batch ID for a reserved replacement copy.` |
| `--share WHO` | `optional` | `Carry the login of a receiver of compute share.` |
| `HANDLE` | `required` | `The name or the handle of a compute lease. LEASE.dbr and NAME.dbr work too.` |

### compute known-host

`OpenSSH KnownHostsCommand: print the lease's pinned host key, or nothing.`

```sh
dot_bridge compute known-host LEASE.dbr
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `HANDLE` | `required` | `The name or the handle of a compute lease. LEASE.dbr and NAME.dbr work too.` |

### compute copy

`Copy a file or tree over concurrent verified streams.`

```sh
dot_bridge compute copy dev.dbr:/workspace/file ./file
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `SRC` | `required` | `source` |
| `DST` | `required` | `destination` |
| `--to DST` | `optional, repeatable` | `Copy to this place too. Repeat it. Up to four copies run at once.` |
| `--via {relay,rendezvous,pc}` | `optional` | `The way between two other machines. Without it: the relay, and rendezvous if the relay does not work.` |
| `--streams {1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16}` | `optional` | `Connections at once. Without it: up to 16 over the relay, else 1.` |

You can copy into an existing directory. The bridge keeps files found only at the destination. A tree copy reports their count when it finds any. If the count fails, check `extra_files_error` in the JSON receipt.

### compute ssh-config

`Print an ssh_config stanza so ssh, scp and rsync reach a lease as NAME.dbr or LEASE.dbr. Once is enough for this form: later leases need no new stanza. A file from --all-profiles must be written again after leases change.`

```sh
dot_bridge compute ssh-config
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `[NAME]` | `optional` | `Print only this lease's SSH stanza.` |
| `--all-profiles` | `optional` | `Write one Host block per running lease across profiles. Repeat after changing leases.` |
| `--route {auto,portal,tailnet,platform,rendezvous}` | `optional, default auto` | `Way of the connections. A file cannot use tailnet: connect with compute ssh LEASE --route tailnet.` |
| `--output OUTPUT` | `optional` | `Write an owner-only OpenSSH config file.` |

### compute list

`List this profile's leases, Dot workers, held slots, configurations and gateway pools with their management commands. Inspect the gateway with gateway status.`

```sh
dot_bridge compute list --json
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--offline` | `optional` | `Only inspect local records.` |

A lease list can answer `busy`. Another command may be storing the first lease then. The bridge waits up to 15 seconds for that first write. Wait for the reported holder to finish, then repeat `dot_bridge compute list`.

This profile inventory reads local journals and checks live bindings. Offline coverage skips configurations and live checks. Expect partial status even when local reads succeed.

Run each action in its indicated session. On Windows use `action` in PowerShell or `action_cmd` in cmd.exe. Scripts can pass `action_argv` directly.

### compute reservations

`Inspect local reservations and release one whose container cannot be checked.`

```sh
dot_bridge compute reservations --json
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--release REF` | `optional` | `Show this exact reservation and how to confirm release.` |
| `--yes` | `optional` | `Confirm the container is gone and return only its local slot.` |

### compute assign

`Record who uses a lease in compute top. Grants no access.`

```sh
dot_bridge compute assign LEASE "build team"
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `LEASE` | `required` | `lease` |
| `[WHO]` | `choose one in group 1` | `A local label of up to 80 printable characters.` |
| `--clear` | `choose one in group 1` | `Remove the assignment.` |

### compute each

`Run a command on each leased machine of every profile and print the results as JSON.`

```sh
dot_bridge compute each -- uptime
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--this-profile` | `optional` | `Only the leases of the selected profile.` |
| `ARG ...` | `required` | `Use -- before the remote command and its arguments.` |

### compute measure

`Measure CPU speed, disk writes and HTTPS responses on the named leases at the same time.`

```sh
dot_bridge compute measure dev
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--download-url HTTPS_URL` | `optional` | `Measure the first 1 MB of an HTTPS object. On up, use with --count.` |
| `--probe-url HTTPS_URL` | `optional, repeatable` | `Choose an HTTPS endpoint without credentials, query or fragment. Repeat for up to four endpoints. On up, use with --count.` |
| `LEASE ...` | `required` | `The name or the handle of a compute lease.` |

### compute check

`Check machines before you use them or hand them out, one line for each.`

```sh
dot_bridge compute check dev --json
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `[LEASE ...]` | `optional` | `Names or handles (default: all running leases of this profile).` |
| `--tools A,B` | `optional` | `Programs that must be there (default: git,curl,python3,jq,tmux,rsync).` |

### compute unsaved

`Show in one table what only exists on machines, before you end them.`

```sh
dot_bridge compute unsaved dev
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `[LEASE ...]` | `optional` | `Names or handles (default: all running leases of this profile).` |

### compute job

`Run a long command on a lease that goes on when this PC sleeps, and read its output and exit code later.`

```sh
dot_bridge compute job list
```

### compute job start

`Start a command after -- and return at once.`

```sh
dot_bridge compute job start dev --name check -- uname -s
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `[LEASE]` | `optional` | `The name or the handle of a compute lease.` |
| `--name NAME` | `optional` | `Name of the job (default: job-1, job-2 and so on).` |
| `--request-id REQUEST_ID` | `optional` | `With an explicit lease, reuse these 32 lowercase hexadecimal digits for retries of one start.` |
| `--cpu TEXT` | `optional` | `Without LEASE: choose only among machines whose processor has this text, for example 9V74.` |
| `--dir DIR` | `optional` | `Working directory on the lease. Defaults to /workspace when present, otherwise the login user's home.` |
| `ARG ...` | `required` | `Use -- before the command and its arguments.` |

### compute job list

`Show jobs on one lease or on the running, unreplaced leases of this profile.`

```sh
dot_bridge compute job list
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `[LEASE]` | `optional` | `The name or the handle of a compute lease.` |

### compute job log

`Print the end of the output of a job.`

```sh
dot_bridge compute job log dev check
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `LEASE` | `required` | `The name or the handle of a compute lease.` |
| `JOB` | `required` | `Name of the job, as compute job list shows it.` |
| `--follow` | `optional` | `Print new output until the job ends.` |
| `--since-last` | `optional` | `Go on where the last compute job log of this PC stopped.` |

### compute job wait

`Wait until a job ends, and exit with its exit code.`

```sh
dot_bridge compute job wait dev check
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `LEASE` | `required` | `The name or the handle of a compute lease.` |
| `JOB` | `required` | `Name of the job, as compute job list shows it.` |
| `--timeout DURATION` | `optional` | `Wait limit: 1 to 9,999,999, optionally followed by s, m, h or d. Bare numbers mean seconds. Default: no timeout.` |

### compute job stop

`End a job and the processes it started.`

```sh
dot_bridge compute job stop dev check
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `LEASE` | `required` | `The name or the handle of a compute lease.` |
| `JOB` | `required` | `Name of the job, as compute job list shows it.` |

### compute history

`Show the recorded history of compute leases.`

```sh
dot_bridge compute history --since 30d --markdown
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `[NAME]` | `optional` | `name` |
| `--markdown` | `optional` | `markdown` |
| `--since DURATION` | `optional` | `since` |
| `--show-ids` | `optional` | `show ids` |

### compute find

`Find living and ended machines across profiles.`

```sh
dot_bridge compute find builds --json
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `WORD ...` | `required` | `words` |
| `--show-ids` | `optional` | `show ids` |

### compute note

`Read or set a machine's purpose, rules and guide.`

```sh
dot_bridge compute note LEASE --purpose "nightly builds"
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `NAME` | `required` | `name` |
| `[TEXT]` | `optional` | `text` |
| `--machine` | `optional` | `machine` |
| `--purpose PURPOSE` | `optional` | `purpose` |
| `--rules RULES` | `optional` | `rules` |
| `--guide GUIDE` | `optional` | `guide` |

### compute health

`Report faults from every profile on this PC.`

```sh
dot_bridge compute health --json
```

### compute top

`Show load, memory, disk, processes and network of every lease of every profile on this PC, with the reasons to act before one fails.`

```sh
dot_bridge compute top --json
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--watch [SECONDS]` | `optional` | `Show it again and again until Ctrl-C (default: every 10 seconds). With --json one line for each.` |
| `--this-profile` | `optional` | `Only the leases of the selected profile.` |

### compute extend

`Extend an owned compute lease and verify the service deadline.`

```sh
dot_bridge compute extend LEASE --ttl 90m --json
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `[HANDLE]` | `optional` | `The name or the handle of a compute lease.` |
| `--tailscale-credential-file FILE` | `optional` | `Local Tailscale credential file (overrides DOT_BRIDGE_TS_CREDENTIAL_FILE).` |
| `[LEASE ...]` | `optional` | `More leases. Four run at once.` |
| `--all` | `optional` | `Extend every kept lease across profiles with --to-most.` |
| `--ttl TTL` | `choose one in group 1` | `Requested lifetime from now, for example 90m.` |
| `--to-most` | `choose one in group 1` | `Renew now up to the most that the service grants, whatever is left (seen: 6 hours).` |

### compute status

`Inspect the creation receipt and service deadline for an owned compute draft.`

```sh
dot_bridge compute status LEASE --json
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `HANDLE` | `required` | `The name or the handle of a compute lease.` |
| `--show-ids` | `optional` | `Add the raw id of the container, for tools that open their own connection to it.` |

### compute reap

`Reconcile pending cleanup for one compute draft.`

```sh
dot_bridge compute reap LEASE --json
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `[HANDLE]` | `optional` | `The name or the handle of a compute lease.` |
| `--tailscale-credential-file FILE` | `optional` | `Local Tailscale credential file (overrides DOT_BRIDGE_TS_CREDENTIAL_FILE).` |
| `--dry-run` | `optional` | `Inspect the pending lease without changes.` |

### compute save

`Save unsaved lease work to this PC.`

```sh
dot_bridge compute save dev
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `HANDLE` | `required` | `The name or the handle of a compute lease.` |
| `[DIR]` | `optional` | `Local recovery directory.` |
| `--include-outputs` | `optional` | `Include declared outputs under the save limits.` |
| `--include-credentials` | `optional` | `Include credential-like files, Git objects without a name and all values of Git settings in the save.` |

On `save_step_timeout` or `save_step_failed`, the report names the step and the time spent. Check how many bytes reached this computer. Run `next_argv` to reuse them. It keeps the profile, the directory and your choice of `--include-credentials`, `--include-outputs` or `--skip-copy`. It leaves out `--yes`.

On `no_active_record`, check the lease name with `next_argv`. It runs `dot_bridge compute list --offline` for the same profile.

After restore, inspect custom hooks and other private Git files under `patches/REPOSITORY/.saved`. Restore leaves those hooks inactive.

Save screens unreachable Git objects. It skips unnamed blobs. It masks sensitive Git setting values. Pass `--include-credentials` to turn both off. 

Each store allows 20,000 objects and 16 MiB uncompressed. It takes commits, trees and tags before blobs. Each group goes smallest first. Check the receipt before retirement. Excess objects alone leave the save complete.

### compute checkpoint

`Copy verified workspace outputs to the profile.`

```sh
dot_bridge compute checkpoint LEASE --json
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `HANDLE` | `required` | `The name or the handle of a compute lease.` |

### compute down

`Checkpoint and retire one owned compute draft.`

```sh
dot_bridge compute down dev --save
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `HANDLE` | `required` | `The name or the handle of a compute lease.` |
| `--include-credentials` | `optional` | `Include credential-like files, Git objects without a name and all values of Git settings in the save.` |
| `--tailscale-credential-file FILE` | `optional` | `Local Tailscale credential file (overrides DOT_BRIDGE_TS_CREDENTIAL_FILE).` |
| `[LEASE ...]` | `optional` | `More leases to end with it, after one table and one question.` |
| `--save [DIR]` | `optional` | `Save work and recheck it before retiring. Stop writers before saving because work written after the final check can still be lost.` |
| `--yes` | `optional` | `Stop without a question. One look of at most 15 seconds, for all named leases together, still says at the end what was not saved.` |
| `--skip-copy` | `optional` | `End the lease without a final copy of its outputs. Files that no checkpoint holds are lost.` |

The single-lease scan allows 30 seconds for searching. It allows 45 seconds for a reply. It checks unmarked disks and searches dependency folders for nested repositories. A confirmed empty replacement disk needs no scan.

The scan counts ignored files in their checkout. It skips rebuildable folders. With `--skip-copy`, it counts declared outputs too. A clean scan can miss private `.git` files. It can miss unreachable objects too. 

Stop writers and use `--save` for one lease at a time. Without `--save`, `--yes` allows 15 seconds for one report. The report covers all named leases. It proceeds without confirmation.

### compute share

`Hand leases to another agent, tool or person for ordinary SSH, and take them back.`

```sh
dot_bridge compute share HANDLE --to bob --for 8h --json
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `[NAME ...]` | `optional` | `Names or handles of leases.` |
| `--to WHO` | `optional` | `The receiver, for example bob. One key and folder for each.` |
| `--for DURATION` | `optional` | `How long, from now (default: 24h). Bridge limit (fixed): 30 days.` |
| `--as NAME` | `optional` | `The name that the receiver uses.` |
| `--key FILE` | `optional` | `The receiver's own Ed25519 public key. Then no private key is made or handed over.` |
| `--out DIR` | `optional` | `The folder for the receiver (default: dot-bridge-shares/WHO in your home).` |
| `--tailnet` | `optional` | `For a receiver on another PC of your tailnet. Needs a guest that has joined the tailnet.` |
| `--off` | `optional` | `Take it back now, with all connections and programs of the receiver.` |

### compute group

`Let leases reach each other by name with ssh, scp and rsync, also while this PC is off.`

```sh
dot_bridge compute group HANDLE --join team --json
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `[NAME ...]` | `optional` | `Names or handles of leases.` |
| `--join TEAM` | `at most one in group 1` | `Take the leases into this group. The first one makes it.` |
| `--leave` | `at most one in group 1` | `Take the leases out of their group.` |

### compute grow

`Give the guest of a lease a larger disk while it runs.`

```sh
dot_bridge compute grow HANDLE 80 --json
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `HANDLE` | `required` | `The name or the handle of a compute lease.` |
| `SIZE` | `required` | `The new size of the whole disk in GB, for example 80.` |
| `--at-restart` | `optional` | `For a guest on an older kernel: make the disk longer now. The guest takes it at its next start.` |

### compute repair

`Compare the bridge's own programs on a lease with their bake and restore them. Works while SSH refuses.`

```sh
dot_bridge compute repair LEASE --json
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `HANDLE` | `required` | `The name or the handle of a compute lease.` |
| `--apply` | `optional` | `Restore the programs. Default: only show them.` |
| `--restart` | `optional` | `Only for a container that lost its internet with its tailnet node: start it again without that node. This ends every program in it.` |

### compute connections

`Switch the SSH connections to all leases of this profile off or on, for example for a new sign-in.`

```sh
dot_bridge compute connections status --json
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `{off,on,status}` | `required` | `connections action` |

### compute autostart

`Show, turn off or turn on the start of the lease timer after a sign-in or a crash.`

```sh
dot_bridge compute autostart status --json
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `{enable,disable,status,check,stop}` | `required` | `stop ends this home's running timer. check starts it again when leases need it.` |
| `--dry-run` | `optional` | `Show what would change and change nothing.` |

### compute back

`Read lease changes and completed jobs since the timer last ran.`

```sh
dot_bridge compute back --json
```

### compute away

`Renew running leases across profiles and check work before switching off.`

```sh
dot_bridge compute away --json
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--test DURATION` | `at most one in group 1` | `Pause renewal for this long, then report changes. Leases can expire.` |
| `--until TIME` | `at most one in group 1` | `Check whether every grant reaches this ISO time.` |

### compute quiet

`Pause machine visits and keep renewing the lease until TIME.`

```sh
dot_bridge compute quiet LEASE --until 2027-01-01T12:00Z
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `HANDLE` | `required` | `The name or the handle of a compute lease.` |
| `[LEASE ...]` | `optional` | `More leases for the same quiet period.` |
| `--until TIME` | `required` | `End of the quiet period, in local time or with a UTC offset.` |

### compute keep

`Renew a lease until a time you name, or until you turn it off.`

```sh
dot_bridge compute keep LEASE --for 48h --json
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `HANDLE` | `required` | `The name or the handle of a compute lease.` |
| `--renew-below DURATION` | `optional` | `Renew this lease with 30m to 330m left (default: 3h).` |
| `--for DURATION` | `at most one in group 1` | `Keep it from now, for example 48h.` |
| `--until TIME` | `at most one in group 1` | `Keep it until a time such as 2030-12-31T18:00 (local) or 2030-12-31T18:00Z (UTC).` |
| `--off` | `at most one in group 1` | `Stop renewing. The lease ends with its service grant.` |

### env

`Run commands and move files without a model turn. Use --worker for a lease or container Dot worker, or --target dot-workspace for the Dot cloud computer. For linked PC status and info use --target pc. See env history for the local audit.`

```sh
dot_bridge env --help
```

### env docker

`Set up registry access. Use dot_bridge compute up NAME for a guest with separate storage.`

```sh
dot_bridge env docker --help
```

### env docker start

`Launch a separate daemon inside a container prepared for rootless Docker. Use dot_bridge compute up NAME for separate guest storage.`

```sh
dot_bridge env docker start --help
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--worker WORKER` | `required` | `Lease handle or container Dot worker.` |
| `--driver {overlay2,fuse-overlayfs}` | `optional, default overlay2` | `Storage driver for the separate rootless daemon.` |
| `--data-dir DATA_DIR` | `optional` | `Existing directory on exclusive storage. To keep layers after the container ends, mount persistent storage there.` |
| `--mirror-url MIRROR_URL` | `optional` | `HTTPS Docker Hub pull-through cache.` |

### env docker configure

`Configure private registry access inside the guest with an operator-supplied password.`

```sh
dot_bridge env docker configure REGISTRY --username USER --worker HANDLE
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--worker WORKER` | `required` | `Lease handle or container Dot worker.` |
| `REGISTRY` | `required` | `Registry hostname with optional port.` |
| `--username USERNAME` | `required` | `Username for the selected registry.` |
| `--password-stdin` | `optional` | `Read one password from standard input.` |

### env start

`Start a lease without a model turn. A fork needs a source thread and holds the container fork slot. Use --draft for a draft. Container quota usage is unmeasured. Inspect with compute list or env status and stop with env stop.`

```sh
dot_bridge env start
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--draft` | `optional` | `Start a draft instead of a no-turn fork: a container with no thread on your worker configuration (or a numbered worker configuration). Bridge limit: one draft per configuration (draft slot). Stop it with env stop.` |
| `--config-name NAME` | `optional` | `With --draft, take exactly this worker configuration. Without it a start takes any free one: 'dot-bridge cloud worker' or a numbered one.` |
| `--allow-adoption` | `optional` | `Let a local stdio session take ownership with env_start(adopt_worker=HANDLE).` |
| `--proxy` | `optional` | `Install guest shell proxy and trusted CA settings.` |

### env preflight

`Check executor readiness without executing.`

```sh
dot_bridge env preflight --target pc
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--worker WORKER` | `at most one in group 1` | `worker` |
| `--target {dot-workspace,pc}` | `at most one in group 1` | `target` |

### env stop

`Close and verify a standalone environment.`

```sh
dot_bridge env stop --worker HANDLE
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--worker WORKER` | `required` | `Lease handle (env-<32 hex>) returned by env start.` |
| `--recover` | `optional` | `Stop a verified orphan after its MCP owner exits.` |
| `--yes` | `optional` | `Stop a compute lease without looking for unsaved work and without a question, as in compute down.` |

### env gc

`Retry unfinished cleanup, preserving running leases.`

```sh
dot_bridge env gc
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--forget HANDLE` | `at most one in group 1` | `Clear a locally recorded stopped lease after a status check.` |
| `--dry-run` | `optional` | `Preview --forget without changing the lease.` |
| `--recheck HANDLE` | `at most one in group 1` | `Recheck one pending lease and look again for its original onboarding thread.` |

### env status

`Connection status and phase.`

```sh
dot_bridge env status --worker NAME
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--worker WORKER` | `optional` | `Lease handle from env start, or a container Dot worker's worker_spawn name, worker key or key-hash prefix from dot-worker list.` |
| `--target {dot-workspace,pc}` | `optional` | `dot-workspace: the Dot cloud computer (explicit opt-in, all verbs). pc: linked PC status and info only. The bridge refuses exec, read and write because the relay is outside the desktop guard and exec recorder.` |
| `--show-ids` | `optional` | `Add the raw id of the container, for tools that open their own connection to it.` |

### env info

`Shell and working directory.`

```sh
dot_bridge env info --worker NAME
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--worker WORKER` | `optional` | `Lease handle from env start, or a container Dot worker's worker_spawn name, worker key or key-hash prefix from dot-worker list.` |
| `--target {dot-workspace,pc}` | `optional` | `dot-workspace: the Dot cloud computer (explicit opt-in, all verbs). pc: linked PC status and info only. The bridge refuses exec, read and write because the relay is outside the desktop guard and exec recorder.` |
| `--docker` | `optional` | `Probe daemon driver, disk usage and available workspace space.` |
| `--docker-context {dot-bridge}` | `optional` | `Probe the separate rootless daemon.` |

### env exec

`Run one argv (after --) with no agent.`

```sh
dot_bridge env exec --worker NAME -- hostname
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--worker WORKER` | `optional` | `Lease handle from env start, or a container Dot worker's worker_spawn name, worker key or key-hash prefix from dot-worker list.` |
| `--target {dot-workspace,pc}` | `optional` | `dot-workspace: the Dot cloud computer (explicit opt-in, all verbs). pc: linked PC status and info only. The bridge refuses exec, read and write because the relay is outside the desktop guard and exec recorder.` |
| `--output-bytes-cap N` | `optional` | `Bytes of stdout/stderr or file data returned (default 65536).` |
| `--cwd CWD` | `optional` | `Absolute working directory (worker default /workspace).` |
| `--timeout-ms N` | `optional` | `Command timeout, 1000..600000 (default 60000).` |
| `-- ARGV ...` | `optional` | `-- COMMAND ARGS...` |

### env read

`Read one file.`

```sh
dot_bridge env read --worker NAME /workspace/in
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--worker WORKER` | `optional` | `Lease handle from env start, or a container Dot worker's worker_spawn name, worker key or key-hash prefix from dot-worker list.` |
| `--target {dot-workspace,pc}` | `optional` | `dot-workspace: the Dot cloud computer (explicit opt-in, all verbs). pc: linked PC status and info only. The bridge refuses exec, read and write because the relay is outside the desktop guard and exec recorder.` |
| `--output-bytes-cap N` | `optional` | `Bytes of stdout/stderr or file data returned (default 65536).` |
| `PATH` | `required` | `path` |
| `--out OUT` | `optional` | `Download the whole file. Omit --output-bytes-cap in this mode.` |
| `--force` | `optional` | `Replace an existing --out file.` |

### env write

`Write one file (verified by sha256).`

```sh
dot_bridge env write --worker NAME /workspace/in --text data
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--worker WORKER` | `optional` | `Lease handle from env start, or a container Dot worker's worker_spawn name, worker key or key-hash prefix from dot-worker list.` |
| `--target {dot-workspace,pc}` | `optional` | `dot-workspace: the Dot cloud computer (explicit opt-in, all verbs). pc: linked PC status and info only. The bridge refuses exec, read and write because the relay is outside the desktop guard and exec recorder.` |
| `PATH` | `required` | `path` |
| `--from FROM_FILE` | `choose one in group 1` | `Local file to upload.` |
| `--text TEXT` | `choose one in group 1` | `Text to write (UTF-8).` |

### env ls

`List a directory.`

```sh
dot_bridge env ls --worker NAME /workspace
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--worker WORKER` | `optional` | `Lease handle from env start, or a container Dot worker's worker_spawn name, worker key or key-hash prefix from dot-worker list.` |
| `--target {dot-workspace,pc}` | `optional` | `dot-workspace: the Dot cloud computer (explicit opt-in, all verbs). pc: linked PC status and info only. The bridge refuses exec, read and write because the relay is outside the desktop guard and exec recorder.` |
| `PATH` | `required` | `path` |

### env push

`Upload a local file (chunked, sha256-verified).`

```sh
dot_bridge env push --worker NAME input.txt /workspace/in
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--worker WORKER` | `optional` | `Lease handle from env start, or a container Dot worker's worker_spawn name, worker key or key-hash prefix from dot-worker list.` |
| `--target {dot-workspace,pc}` | `optional` | `dot-workspace: the Dot cloud computer (explicit opt-in, all verbs). pc: linked PC status and info only. The bridge refuses exec, read and write because the relay is outside the desktop guard and exec recorder.` |
| `LOCAL` | `required` | `local` |
| `REMOTE` | `required` | `remote` |

### env pull

`Download a remote file (chunked, sha256-verified).`

```sh
dot_bridge env pull --worker NAME /workspace/in output.txt
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--worker WORKER` | `optional` | `Lease handle from env start, or a container Dot worker's worker_spawn name, worker key or key-hash prefix from dot-worker list.` |
| `--target {dot-workspace,pc}` | `optional` | `dot-workspace: the Dot cloud computer (explicit opt-in, all verbs). pc: linked PC status and info only. The bridge refuses exec, read and write because the relay is outside the desktop guard and exec recorder.` |
| `REMOTE` | `required` | `remote` |
| `LOCAL` | `required` | `local` |
| `--force` | `optional` | `Replace an existing local file.` |

### env history

`Recent direct calls from the local audit log.`

```sh
dot_bridge env history
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--limit N` | `optional, default 50` | `Maximum entries from the end of the local audit log. Values below 1 select one.` |

### dot-worker

`List, probe, clean up or close Dot workers tracked across processes for this profile. Use worker_list for the named workers in one MCP session.`

```sh
dot_bridge dot-worker list
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--force` | `optional` | `Try one worker probe despite a recorded Dot limit.` |
| `{list,probe,gc,close}` | `required` | `dot worker action` |
| `[KEY]` | `optional` | `close: the worker key, or a key-hash prefix from dot-worker list.` |
| `--model MODEL` | `optional, default gpt-6.2-sol` | `probe: requested model.` |
| `--effort EFFORT` | `optional, default low` | `probe: requested reasoning effort.` |
| `--context-window CONTEXT_WINDOW` | `optional` | `Room delegation uses the room-managed window. ASB overrides range from 32000 to 872000. Dot workers: 56000 to the model-specific maximum (models --workers). Use default for the standard window.` |
| `--dry-run` | `optional` | `gc: preview cleanup without applying it.` |
| `--older-than N` | `optional` | `gc: idle seconds before archiving.` |
| `--refresh` | `optional` | `list: rescan Dot threads instead of the cache.` |
| `--show-ids` | `optional` | `Print raw thread ids and key hashes.` |
| `--worker-strategy {prewarm_orbit,fork,fork_full,direct_source,worker_tool_create}` | `optional, repeatable` | `Worker creation strategy, repeatable, tried in order (default: bounded forks). Both forks require empty history or one verified seed turn. prewarm_orbit is opt-in only: its Dot quota admission rests on a client-supplied service label, recorded per worker as billing_basis=client_service_label. Also DOT_BRIDGE_WORKER_STRATEGIES (comma list).` |

Use `dot_bridge dot-worker probe` to test a fork. Review idle entries with `dot_bridge dot-worker gc --dry-run`. Apply with `dot_bridge dot-worker gc`.

These times count after the owner process ended. A later bridge process does the work.

Direct forks expire after an idle hour. Direct forks of unclosed agent workers expire after 24 idle hours. Managed forks expire after 30 minutes. Live owners clear their own idle forks and retain configured spares. Failed archives retry with backoff. Use `dot_bridge dot-worker close KEY` for one worker.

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

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--tailscale-oauth-file, --tailscale-credential-file FILE` | `optional` | `Local UTF-8 file with one API access token (optional api_key= prefix) or client_id= and client_secret= lines. Overrides DOT_BRIDGE_TS_CREDENTIAL_FILE and its fallback DOT_BRIDGE_TS_OAUTH_FILE.` |
| `--dry-run` | `at most one in group 1` | `Validate without saving changes (default).` |
| `--yes` | `at most one in group 1` | `Apply the validated change if the policy still matches.` |

### tailnet status

`Safe tailnet fields per worker.`

```sh
dot_bridge tailnet status --worker NAME --live
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--tailscale-oauth-file, --tailscale-credential-file FILE` | `optional` | `Local UTF-8 file with one API access token (optional api_key= prefix) or client_id= and client_secret= lines. Overrides DOT_BRIDGE_TS_CREDENTIAL_FILE and its fallback DOT_BRIDGE_TS_OAUTH_FILE.` |
| `--worker WORKER` | `optional` | `Only this worker.` |
| `--live` | `optional` | `Also check the node, this PC's view and a ping.` |

### tailnet join

`Join a managed worker's container.`

```sh
dot_bridge tailnet join --worker NAME --tailscale-credential-file FILE
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--tailscale-oauth-file, --tailscale-credential-file FILE` | `optional` | `Local UTF-8 file with one API access token (optional api_key= prefix) or client_id= and client_secret= lines. Overrides DOT_BRIDGE_TS_CREDENTIAL_FILE and its fallback DOT_BRIDGE_TS_OAUTH_FILE.` |
| `--worker WORKER` | `required` | `A worker_spawn name, a worker key, or a key-hash prefix.` |

Tailnet setup checks tag policy. Two registration refusals with HTTP 403 stop the join. Check the control_plane_blocked step. Ask for a trusted HTTPS relay with Tailbridge control support. Set DOT_BRIDGE_TS_CONTROL_RELAY or save its URL in `~/.config/dot_bridge/control-relay`. Retry `dot_bridge tailnet join --worker NAME --tailscale-credential-file FILE`.

### tailnet leave

`Remove the node and verify it is gone.`

```sh
dot_bridge tailnet leave --worker NAME --tailscale-credential-file FILE
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--tailscale-oauth-file, --tailscale-credential-file FILE` | `optional` | `Local UTF-8 file with one API access token (optional api_key= prefix) or client_id= and client_secret= lines. Overrides DOT_BRIDGE_TS_CREDENTIAL_FILE and its fallback DOT_BRIDGE_TS_OAUTH_FILE.` |
| `--worker WORKER` | `required` | `A worker_spawn name, a worker key, or a key-hash prefix.` |

### tailnet reap

`Remove verified offline nodes of closed workers.`

```sh
dot_bridge tailnet reap --tailscale-credential-file FILE --dry-run
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--tailscale-oauth-file, --tailscale-credential-file FILE` | `optional` | `Local UTF-8 file with one API access token (optional api_key= prefix) or client_id= and client_secret= lines. Overrides DOT_BRIDGE_TS_CREDENTIAL_FILE and its fallback DOT_BRIDGE_TS_OAUTH_FILE.` |
| `--dry-run` | `optional` | `Count only.` |

### tailnet ssh

`Open OpenSSH to the container Dot worker's worker node as the agent login (pass OpenSSH arguments after --).`

```sh
dot_bridge tailnet ssh --worker NAME -- hostname
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--tailscale-oauth-file, --tailscale-credential-file FILE` | `optional` | `Local UTF-8 file with one API access token (optional api_key= prefix) or client_id= and client_secret= lines. Overrides DOT_BRIDGE_TS_CREDENTIAL_FILE and its fallback DOT_BRIDGE_TS_OAUTH_FILE.` |
| `--worker WORKER` | `required` | `A worker_spawn name, a worker key, or a key-hash prefix.` |
| `-- ARGV ...` | `optional` | `-- [SSH OPTIONS] [COMMAND]` |

### tailnet scp

`scp with :/remote/path for the node side.`

```sh
dot_bridge tailnet scp --worker NAME -- input.txt :/workspace/input.txt
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--tailscale-oauth-file, --tailscale-credential-file FILE` | `optional` | `Local UTF-8 file with one API access token (optional api_key= prefix) or client_id= and client_secret= lines. Overrides DOT_BRIDGE_TS_CREDENTIAL_FILE and its fallback DOT_BRIDGE_TS_OAUTH_FILE.` |
| `--worker WORKER` | `required` | `A worker_spawn name, a worker key, or a key-hash prefix.` |
| `-- ARGV ...` | `optional` | `-- SRC DST (remote side as :/path)` |

### configuration

`Manage worker configurations, including offline and numbered configurations. Inspect local sources in scripts/dot_bridge/cloud_worker/.`

```sh
dot_bridge configuration --help
```

### configuration list

`List every configuration that you own and mark those linked to this profile.`

```sh
dot_bridge configuration list --json
```

### configuration pool

`Add numbered worker configurations or update their setup. Use configuration select default to clear a selection and configuration delete to remove a configuration.`

```sh
dot_bridge configuration pool --help
```

### configuration pool add

`Create N numbered worker configurations, each with its own draft slot. They stay until you delete them with configuration delete. Use env stop to release a lease.`

```sh
dot_bridge configuration pool add 1
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `N` | `required` | `Number of configurations to add.` |

### configuration pool update

`Give numbered worker configurations the setup of this version, one after the other. Each one usually takes 2 to 4 minutes. Only configurations that this computer made are changed, because the service does not show the machines of other computers (see --not-in-use). One with a draft, a lease or a setup of an unknown version is left alone. Run it again after a break. Earlier releases cannot use an updated configuration.`

```sh
dot_bridge configuration pool update --dry-run
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--timeout TIMEOUT` | `optional, default 1800.0` | `Maximum seconds for one build. The wait for another build before it has a limit of its own, 4 hours.` |
| `[NAME ...]` | `optional` | `Only these. Without a name, every one with an older setup that this computer made.` |
| `--yes` | `optional` | `Update without a question.` |
| `--not-in-use` | `optional` | `I know that no other computer runs a machine on the named ones. Update them although this computer has no record that it made them. A machine that runs there all the same keeps the setup of its start.` |
| `--dry-run` | `optional` | `Show what the update would do. Change nothing.` |

### configuration delete

`Delete worker configurations for good. Only one that this computer made can go, or any with --not-in-use. One that has a draft, a lease or a selection stays, and then none is deleted.`

```sh
dot_bridge configuration delete 'dot-bridge vm-pool 2' --dry-run
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `NAME ...` | `required` | `The full name, such as 'dot-bridge vm-pool 2'.` |
| `--default-configuration` | `optional` | `Allow the name of a default configuration.` |
| `--dry-run` | `optional` | `Show what would be deleted. Delete nothing.` |
| `--yes` | `optional` | `Delete without a question.` |
| `--not-in-use` | `optional` | `I know that no other computer runs a machine on it. Delete it although this computer has no record that it made it. A machine that runs there all the same can no longer be used or stopped.` |

### configuration show

`Show local sources, the published configuration revision and how the worker configuration resolves, including its base configuration fallback.`

```sh
dot_bridge configuration show
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--show-ids` | `optional` | `Print raw config and version ids.` |
| `--script` | `optional` | `Print the rendered install script only (offline).` |
| `--start-skill` | `optional` | `Print the start skill only (offline).` |

### configuration create

`Create the config once and wait for a ready version.`

```sh
dot_bridge configuration create
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--timeout TIMEOUT` | `optional, default 1800.0` | `Maximum seconds for one build. The wait for another build before it has a limit of its own, 4 hours.` |
| `--no-wait` | `optional` | `Return before the new version is ready.` |
| `--show-ids` | `optional` | `Print raw config and version ids.` |
| `--compute-configuration NAME` | `optional` | `Create and publish compute's own configuration ('dot-bridge compute'); never the shared one.` |
| `--count N` | `optional` | `Make N more compute configurations side by side, one for each machine, 6 to 10 minutes each. An addition that was interrupted is finished first and counts as one. They stay until you delete them. It does not go with --compute-configuration or --no-wait.` |
| `--at-once N` | `optional` | `With --count: how many images are made at a time (default: 8).` |

### configuration update

`Upload the current sources as a new configuration revision and publish it. Machines and workers of other computers can run on the configuration. What runs keeps its setup.`

```sh
dot_bridge configuration update
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--timeout TIMEOUT` | `optional, default 1800.0` | `Maximum seconds for one build. The wait for another build before it has a limit of its own, 4 hours.` |
| `--no-wait` | `optional` | `Return before the new version is ready.` |
| `--show-ids` | `optional` | `Print raw config and version ids.` |
| `--compute-configuration NAME` | `optional` | `Update compute's own configuration ('dot-bridge compute'); never the shared one.` |
| `--guest-inbox GUEST_INBOX` | `optional` | `Override the packaged guest bake inputs for the dedicated compute configuration.` |
| `--if-release IF_RELEASE` | `optional` | `Require the published revision offered by configuration verify.` |

### configuration build

`Run the install in an onboarding environment and snapshot it.`

```sh
dot_bridge configuration build
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--timeout TIMEOUT` | `optional, default 1800.0` | `Maximum seconds for one build. The wait for another build before it has a limit of its own, 4 hours.` |

### configuration verify

`Check the live config against the sources (exit 1 when not).`

```sh
dot_bridge configuration verify
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--guest-inbox GUEST_INBOX` | `optional` | `Compare this inbox to the dedicated compute publication.` |
| `--compute-configuration NAME` | `optional` | `Verify compute's own configuration ('dot-bridge compute').` |

### configuration offline

`The network-disabled config worker_spawn network=false forks onto: show it, or create it once.`

```sh
dot_bridge configuration offline
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--show-ids` | `optional` | `Print raw config and version ids.` |
| `[{show,create}]` | `optional, default show` | `selection` |

### configuration select

`Choose the worker configuration by name or asenvcfg_ id. Use base for the base configuration or default to clear the choice.`

```sh
dot_bridge configuration select base
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `CONFIG` | `required` | `A config name, an asenvcfg_ id, base, or default (clear the choice).` |

## Negotiated MCP tools

Replace HANDLE with the worker value from env_start and LEASE with a lease from compute_list.

On the client, call only tools that tools/list advertises. The gateway operator sets server flags. Each example shows a tool and its JSON arguments. Check the result for errors before using its data.

Over HTTP, `serve --mcp-tool-set legacy` omits the named workers. Over stdio, `mcp --tool-set full` adds `dot_supervise` when the variable `DOT_BRIDGE_WORKSPACE_ROOT` names an existing folder by its absolute path. It supervises work under that folder. `DOT_BRIDGE_PODMAN=1` lets supervision run tests.

`--allowed-file-root DIR` is the folder of the tools that move files: `dot_upload_file`, `dot_download_file`, `compute_push`, `compute_pull`, `env_push` and `env_pull`. Over stdio it is the working directory by default, and `--disable-file-tools` disables them. A gateway has them only with the option. A server without them lists them with the description `Disabled` and refuses a call with `file_tools_disabled`. `bridge_capabilities` shows the folder in `file_tools`, and `compute_list` in `file_root` with the tool set `compute`.

In the variant names, `credits` means `--allow-codex-credits`, which enables Codex routes. `root` means `--allowed-file-root`, which bounds workspace reads. `files` means `serve --mcp-result-root` on HTTP.

Without a result root, HTTP uses inline files. Destructive operations can require separate permission even when listed.

Personal fields require an explicit request where offered. Keep the default redaction for shared output.

### compute_away

`Renew visible leases to maximum and check work.`

`compute_away({})`

Required inputs are `none`.

Check availability for `profile, test, until`.

### compute_back

`Lease changes and job exits since timer pass.`

`compute_back({})`

Required inputs are `none`.

Check availability for `profile`.

### compute_checkpoint

`Copy the outputs to the profile as a verified ZIP.`

`compute_checkpoint({"lease": "LEASE"})`

Required inputs are `lease`.

Check availability for `lease, profile, verbose`.

### compute_down

`Copy the outputs and end the lease. Unsaved work needs yes.`

`compute_down({"lease": "LEASE"})`

Required inputs are `lease`.

Check availability for `lease, profile, skip_copy, verbose, yes`.

### compute_exec

`Run argv in a lease over SSH. Returns exit_code, stdout, stderr (capped).`

`compute_exec({"argv": ["uname", "-a"], "lease": "LEASE"})`

Required inputs are `lease, argv`.

Check availability for `argv, lease, output_bytes_cap, profile, route, timeout_ms`.

### compute_extend

`Extend to ttl from now, keep renewed, or grow the guest disk.`

`compute_extend({"lease": "LEASE", "ttl": "90m"})`

Required inputs are `lease`.

Check availability for `disk, keep, lease, profile, ttl, verbose`.

### compute_job

`Lease jobs: start, list, log, wait, stop. Follow next for the same run.`

`compute_job({"action": "start", "argv": ["make", "test"], "lease": "LEASE"})`

Required inputs are `lease, action`.

Check availability for `action, argv, cwd, id, lease, name, profile, request_id, since, timeout_s`.

### compute_list

`List profile leases, cloud resources and bridge records.`

`compute_list({"offline": true})`

Required inputs are `none`.

Check availability for `offline, profile, verbose`.

### compute_pull

`Download from the lease and verify SHA-256.`

`compute_pull({"lease": "LEASE", "local": "output.txt", "remote": "work/out.txt"})`

Required inputs are `lease, remote, local`.

Check availability for `force, lease, local, profile, remote, route, timeout_ms`.

### compute_push

`Upload to the lease and verify SHA-256.`

`compute_push({"lease": "LEASE", "local": "input.txt", "remote": "work/in.txt"})`

Required inputs are `lease, local, remote`.

Check availability for `lease, local, profile, remote, route, timeout_ms`.

### compute_reap

`Finish pending cleanup of one lease (stdio, no lease: of all).`

`compute_reap({"dry_run": true, "lease": "LEASE"})`

Required inputs are `none`.

Check availability for `dry_run, lease, profile, verbose`.

### compute_replace

`Preview replacement of one lease or the unfit leases. Set yes after review. The original stays until expiry unless end_old is true.`

`compute_replace({"lease": "LEASE"})`

Required inputs are `none`.

Check availability for `dry_run, end_old, expect, inputs, lease, profile, trial, unfit, yes`.

### compute_status

`Live proof, routes, checks, deadline and next step of a lease.`

`compute_status({"lease": "LEASE"})`

Required inputs are `lease`.

Check availability for `lease, profile, verbose`.

### compute_up

`Lease a draft with a guest and verify SSH. No model turn. resume rechecks. compute_down removes it.`

`compute_up({"ttl": "2h"})`

Required inputs are `none`.

Check availability for `compute_configuration, group, keep, name, net, no_fallback, outputs, plain, profile, ram_percent, request_key, resume, route, setup, setup_timeout, size, tailnet, ttl, verbose, via`.

### env_exec

`Run one command (argv) directly in a cloud environment, with no agent. Returns exit_code, stdout and stderr (capped).`

`env_exec({"argv": ["hostname"], "worker": "review"})`

Required inputs are `argv`.

Check availability for `argv, cwd, output_bytes_cap, profile, target, timeout_ms, worker`.

### env_history

`Recent direct calls from the local audit log.`

`env_history({"limit": 20})`

Required inputs are `none`.

Check availability for `limit, profile`.

### env_info

`Check the shell, working directory and Docker usage. Lease separate guest storage with compute_up.`

`env_info({"worker": "review"})`

Required inputs are `none`.

Check availability for `docker, docker_context, profile, target, worker`.

### env_ls

`List a directory in a cloud environment.`

`env_ls({"path": "/workspace", "worker": "review"})`

Required inputs are `path`.

Check availability for `path, profile, target, worker`.

### env_pull

`Download in chunks and verify SHA-256.`

`env_pull({"local": "output.txt", "remote": "/workspace/in", "worker": "review"})`

Required inputs are `remote, local`.

Check availability for `force, local, profile, remote, target, worker`.

### env_push

`Upload in chunks and verify SHA-256.`

`env_push({"local": "input.txt", "remote": "/workspace/in", "worker": "review"})`

Required inputs are `local, remote`.

Check availability for `local, profile, remote, target, worker`.

### env_read

`Read one file from a cloud environment: UTF-8 text, or base64 for binary data (capped).`

`env_read({"path": "/workspace/in", "worker": "review"})`

Required inputs are `path`.

Check availability for `output_bytes_cap, path, profile, target, worker`.

### env_start

`Start a lease without a model turn (fork, or draft=true). Container quota usage is unmeasured. Pass its handle as worker to env_* calls and env_stop. Stdio drafts end at session close.`

`env_start({"draft": false})`

Required inputs are `none`.

Check availability for `adopt_worker, draft, profile, request_key`.

### env_status

`Status, phase, shell and working directory of a cloud environment (also target=pc).`

`env_status({"worker": "review"})`

Required inputs are `none`.

Check availability for `profile, target, worker`.

### env_stop

`Archive or discard a standalone environment and verify termination.`

`env_stop({"worker": "HANDLE"})`

Required inputs are `worker`.

Check availability for `profile, worker`.

### env_write

`Write one file in a cloud environment (text or data_base64). Written through a partial file, verified by sha256, then renamed into place.`

`env_write({"path": "/workspace/in", "text": "data", "worker": "review"})`

Required inputs are `path`.

Check availability for `data_base64, path, profile, target, text, worker`.

| Worker dependency | Pinned version |
| --- | --- |
| `tailbridge` | `PinnedRef=b91b50123aabc66d5d3cee8f389f3b93fb571560` |
| `tailbridge-fallback` | `PinnedRef=c8deb01374efc59e34ea66dbe5e7d4c2468f494e` |
| `podportal` | `0.98.0` |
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
