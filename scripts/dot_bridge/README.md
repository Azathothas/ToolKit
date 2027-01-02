# `dot_bridge`

<!-- bridge-docs:begin people -->
A **Dot** is a personal assistant inside ChatGPT that stays. It has its own chat room and can have a
computer in the cloud. `dot_bridge` lets the programs on your computer use it. Codex, Claude Code, ChatGPT Desktop and
any program that speaks the OpenAI or Anthropic API can give work to **Dot workers**. These are separate helpers. They
use the credits of your Dot, not your Codex credits.

**You need** a ChatGPT account that has a Dot. Without one, no Dot worker can start. You also need Windows, macOS or
Linux. The Windows installer can supply uv and works without Git. The Git command below needs uv and Git. For `uv: command not found`, [install uv](https://docs.astral.sh/uv/getting-started/installation/) first.

**New here?** Start with [First success in five steps](#first-success-in-five-steps).

A profile keeps one sign-in and its settings. A gateway lets other programs connect to the bridge.
A lease is a temporary cloud computer. Before copying from a lease, check its name with
`dot_bridge compute list --offline`. Use the `.dbr` suffix to require a lease. Without it, an unknown name can select an SSH host.

| I want to ... | Type this |
| --- | --- |
| Set up a client after installation | `dot_bridge post-install` |
| Connect Claude Code to the worker tools | `dot_bridge install-mcp --target claude-code` |
| Run a worker from a written brief | `dot_bridge fleet run review --brief brief.md` |
| Read messages in a Dot room | `dot_bridge dot read` |
| [Watch for changes across my profiles](#follow-changes) | `dot_bridge events --all-profiles --follow` |
| [Your first gateway](#your-first-gateway) | `dot_bridge serve --token-file client.token` |
| [Share a gateway across profiles](#pool-consent-and-cost) | `dot_bridge serve --pool-profiles p1,p2 --share-history --token-file FILE` |
| Print the remote MCP setup steps | `dot_bridge remote-mcp HOST` |
| [Start a cloud lease](#standalone-compute-and-checkpoints) | `dot_bridge compute up dev` |
| Bring a file back from a lease | `dot_bridge compute copy dev.dbr:/workspace/result.txt ./result.txt` |
| Run a shell command on every lease | `dot_bridge compute each -- uptime` |
| [Run a long job on a lease](#run-a-long-job-on-a-lease) | `dot_bridge compute job start dev --name check -- uname -s` |
| See lease health and assignments | `dot_bridge compute top` |
| Note who uses a lease | `dot_bridge compute assign dev "build team"` |
| Save unfinished work to this PC | `dot_bridge compute save dev` |
| Save my work and end the lease | `dot_bridge compute down dev --save` |
| Register a Linux SSH host and install the worker client | `dot_bridge machine add HOST --install-client` |
| [Start a worker on that host](#run-workers-on-your-linux-machine) | `dot_bridge machine run HOST review prompt.md` |
| Check my workers on that host | `dot_bridge machine status HOST` |
| Read a worker's answer | `dot_bridge machine answer HOST review` |
| Give the worker a follow-up | `dot_bridge machine send HOST review next.md` |
| Stop its current turn | `dot_bridge machine kill HOST review` |
| Compare quota across profiles | `dot_bridge quota --all-profiles` |
| [Review recent usage](#usage-and-quota) | `dot_bridge usage --since 7d` |
| [Diagnose a problem](#diagnostics-and-resilience) | `dot_bridge doctor` |

Moving to a new PC? Copy the entire save directory. From that copy on Linux, run `sh ./restore.sh EMPTY_DIRECTORY SNAPSHOT` with the snapshot from `restore_argv[2]`. Follow setup below to sign in.

For a first lease, [prepare the compute configuration](#standalone-compute-and-checkpoints).
Without a configured credential, the guest starts without a tailnet. To join later, run `dot_bridge compute up --resume LEASE --tailscale-credential-file FILE`.
For a larger job, see [Twenty machines for an afternoon](#twenty-machines-for-an-afternoon).

### First success in five steps

1. On Windows, use the [verified setup script](#install) and open a new terminal. For a direct uv installation, run this command.

   ```sh
   uv tool install --python 3.13 "git+https://github.com/Azathothas/ToolKit@dot-bridge-v0.2.7#subdirectory=scripts/dot_bridge"
   ```

   To install this checkout instead, run `uv tool install --python 3.13 ./scripts/dot_bridge` from the repository root.

   If a direct uv installation leaves `dot_bridge` outside your PATH, run `uv tool update-shell` and open a new window.

   Without a network, this install fails and uv names a Git command. Connect and run the same command again.

2. Add the tools to Codex (setup installs a private CLI if needed).

   ```sh
   dot_bridge post-install
   ```

3. Sign in. If local setup succeeds and nobody is signed in, step 2 ends with exit code 10.
   It then prints the exact command.
   Run it on this computer, then repeat `dot_bridge post-install`.
4. Check it. Look for a successful catalog check. A default model marked `unverified` does not confirm sign-in.

   ```sh
   dot_bridge models --workers
   ```

5. Restart Codex and ask it for a first worker, for example with this text.

   > Start a Dot worker named hello and let it say what it can do.

The answer takes 10 to 30 seconds and uses [Dot credits](#credit-rule).
If the worker stays silent, ask the client to check `worker_list` before sending the task again.
See [worker failure diagnostics](#worker-failure-diagnostics).

For Claude Code, run `dot_bridge install-mcp --target claude-code` after step 3 and restart it.

### How is it going?

Use the same profile that started the work. For the first row, ask the client to use the named tools.
For terminal commands, substitute your own names and create a file named next.md with your follow-up.

| What you started | Look | Message | Stop | Who pays |
| --- | --- | --- | --- | --- |
| First worker in your client | `worker_list`, then `worker_result` | `worker_send` | `worker_close` also archives the thread | Dot credits by default |
| Fleet session | `dot_bridge fleet watch review --once` | `dot_bridge fleet send review --message next.md` | `dot_bridge fleet stop review` | Gateway account's Dot credits |
| Worker on a Linux machine | `dot_bridge machine status HOST` | `dot_bridge machine send HOST review next.md` | `dot_bridge machine kill HOST review` stops the turn | Gateway profile's Dot credits by default |
| Shell job on a lease | `dot_bridge compute job log dev check` | No chat | `dot_bridge compute job stop dev check` leaves the lease running | No model turn for the job itself |

Check `dot_bridge quota` for available credit information. The list-price estimates in
`dot_bridge usage` do not tell you how many credits were deducted.

See [Exit codes](#exit-codes) for command and installer results. The rest of this file is the full reference, written for operators and for the agents that use these tools.
<!-- bridge-docs:end people -->

On a terminal, `profiles`, `machine list` and `fleet list` print a table. Use `--json` or pipe stdout for JSON.

## For agents

<!-- bridge-docs:begin index -->
Skip these skills for ordinary local work.
Use dot-bridge for worker_spawn. Choose dot-bridge-operator for gateways. Choose dot-bridge-compute for leases, configurations and the tailnet. Use dot-bridge-remote for remote setup. Choose cg-profile for Windows profiles.

Before delegation, check tools/list and bridge_capabilities if available. Verify profile, credits and file roots. Check the confirmed route, fallback, model and effort. Run operator commands on the gateway host. A Dot worker with a container uses its shell.
<!-- bridge-docs:end index -->

Env access and compute leases run without a model turn.

The default gateway requests a separate fork for each conversation. It sends the selected model, effort and context window to the worker. The access log distinguishes model acceptance, explicit configuration updates and reroutes. Effort and context can remain unconfirmed. By default, the client runs tools. A managed worker runs its own tools in a cloud container.

Every command accepts `--json`. Checkout launchers can use installed packages if frozen sync fails. PowerShell previews use an isolated path.

| Interface | Command | Use |
| --- | --- | --- |
| Stdio MCP server | `dot_bridge mcp` | Named workers (`worker_*`) for Codex and Claude Code |
| HTTP gateway | `dot_bridge serve`, `dot_bridge gateway status` | Streamable HTTP `/mcp`, `/v1/responses`, `/v1/chat/completions`, `/v1/messages` and `/v1/messages/count_tokens` |
| Operator CLI | `dot`, `delegate`, `project`, `usage`, `quota`, `models`, `dot-worker`, `env`, `tailnet`, `configuration`, `local-work`, `replay`, `contract`, `doctor` | Direct terminal use and scripts |
| Plane 3 recorder | `dot_bridge exec --help`, `dot_executor` | Loopback recorder and guard for the PC's `codex exec-server` |
| Event relay | `dot_bridge dot watch` | Zero-port WebSocket watcher with optional thread routing |
| ACP adapter | `dot_bridge acp` | Agent Client Protocol over stdio |

Run `dot_bridge --help` for the command list. See [headless Local Work](#local-work) for Linux setup. See [replay](#replay) for pending provider requests. See the generated reference below for private controls and parser defaults.

### Answers for programs

With `--json`, a refused command prints one JSON object on stdout. Decide by its `code` and the exit code, never by the words in `error`.

- A command line that the parser refuses exits with 2. It has `code`, `error`, `argument`, `expected` and `pre_admission: true`. `next.command` shows the help of that command. Nothing was started.
- A value that a later check refuses exits with 1 and has the same `code` and `next`.
- Each refusal and partial answer of a `compute` command has `code` beside its `state`, `reason` and `detail`. In a list, each part that failed has its own `code`. The whole has the same one, or `partial_result` when the parts differ. A command of yours that ended badly on a machine has its `exit_code` and no `code`, because nothing was refused.
- `compute list` with `status: partial` still shows what it could read. Its `code` is the cause of the missing part, for example `auth_error`, and `errors` names the sources.
- `--json` behind `--` belongs to the command that you run on the other machine.
- Without `--json`, most `compute` commands still print JSON when stdout is no terminal, also for a refusal. A command line that the parser refuses is text on stderr. Ask for `--json` and read stdout only.
- An empty `--profile` or `--codex-home` counts as not given. Of a repeated option the last one wins.
- `events --json` writes one event on each line. A refused argument is one line with `code` on stdout. An expired cursor or an unreadable journal leaves stdout empty and puts `code` on stderr.
- `serve --json` prints one line on stdout when it listens, with `url` and `port`. With `--port 0` that is the port it chose. A graceful restart prints it again.
- `--help` prints text, also with `--json`.

The MCP server answers in two forms.

- A wrong argument, a refusal and a failed call are a tool result with `isError: true`. `structuredContent.code` is stable. That includes a missing argument.
- A request that is no valid call is a JSON-RPC error: `-32600` for a wrong version or an `id` that is no string or integer, `-32601` for an unknown method and `-32602` for an unknown tool, a wrong field of `initialize` or a cursor. Every list comes whole, so no cursor is valid.
- The server also answers a request before `initialize`, a second `initialize`, a request without `jsonrpc` and `arguments: null`. Tools that need an MCP session over HTTP refuse without one.
- `correlation_id` names an incident in the logs. The same refusal within a minute keeps the same one, so match answers by the JSON-RPC `id`.
- Over HTTP, a body that is no JSON gets status 400 with `invalid_json`, a wrong token 401 and an ended session 404 with `session_not_found`. On stdio a line that is no JSON gets `-32700`, and the server reads on.
- A stdio server exits with 0 when its input ends and with 1 when its client no longer reads. It writes one line to stderr either way.

---

## Routes

A turn reaches the backend by one of three routes. The route decides the quota, whether the model is selectable, and what you can trust about the result.

### Credit rule

⭐ **The bridge uses Dot credits by default.** A Codex-credit route requires both a process opt-in and an explicit route selection. The bridge never selects it as a fallback.

| Credits | Routes | Default for |
| --- | --- | --- |
| Dot credits | `worker` (forked Dot worker threads, including managed cloud containers on them) and `room` (the Dot itself) | `serve`, `gateway`, `worker_spawn`, `delegate`, `project`, `acp` |
| Codex credits | `subagent` (fresh Prewarm threads) | Nothing. An explicit opt-in only. |

Codex routes require `--allow-codex-credits`. Without it the bridge returns `codex_credits_disabled`. For `cg_profile`, use `allowCodexCredits: true`. Fallback accepts only `none` or `room`.
- Server options include `serve --default-plane subagent` and `--force-plane subagent`.
- HTTP accepts `x-dot-bridge-plane: subagent`. Gateway mode accepts `subagent`.
- MCP accepts `worker_spawn backend=codex`.
- CLI routes include `delegate --mode subagent`, `project run alpha review --plane subagent --allow-codex-credits` and `acp --mode subagent`.

The opt-in is a process flag, not a call argument. A model or a remote client cannot turn on Codex credits for itself. `doctor` shows `codex_credits: disabled` or `enabled(<where>)`.

| Route | Backend | Credits | Model, effort, window | Use |
| --- | --- | --- | --- | --- |
| `worker` | A fork of a Dot-managed worker thread, over the Codex Cloud ASB gRPC protocol | Dot credits | Sent per turn. Check the reported evidence. | The default for `serve`, the managed gateway and `worker_spawn` |
| `room` | The Dot itself, in its persistent room | Dot credits | Not carried. Labelled `dot:NAME`, never the picker model. | The default for `delegate`, `project` and `acp`. Also `--force-plane room`. |
| `subagent` | A fresh `aeon_child` thread (Prewarm) | Codex credits | Sent per turn. Needs credits. | Only with `--allow-codex-credits` |

backend-api serves Dots, rooms and threads. The ASB API creates forks, drafts and containers. The exec recorder records Codex CLI exec-server threads.

### Fallback rules

- A refusal never switches routes silently. The gateway default for `--fallback-plane` is `none`. The only other value is `room`.
- A fallback never spends Codex credits, except in a pool whose operator names `--codex-fallback-model`. `--fallback-plane subagent` and the gateway key `fallback: subagent` are refused.
- With a fallback enabled, every re-routed response carries `x-dot-bridge-route`, `x-dot-bridge-fallback-from` and `x-dot-bridge-fallback-reason`.
- MCP has a separate fallback. If a fork is unavailable, an eligible `backend=dots` request can reach the persistent room. Check `route: dot_coordinator` and `fallback: true`. The room cannot guarantee model or effort. Managed workers require a fork.
- `worker_spawn backend=codex` never falls back. With exhausted Codex credits it refuses with `out_of_credits` and the reset time.
- Project sessions stay on their selected profile. Gateway pools apply to eligible worker requests.
- The gateway checks the cloud alias (worker), `x-dot-bridge-plane`, `--force-plane`, the `dot:` slug (room) and the default, in that order. A client can send history to the persistent room even with a forced worker and no fallback. The header value `subagent` is honoured only on a gateway started with `--allow-codex-credits`. Otherwise the request fails with HTTP 403 `codex_credits_disabled`.

### Worker creation strategies

`--worker-strategy` is repeatable and tried in order. The environment variable `DOT_BRIDGE_WORKER_STRATEGIES` takes a comma list.

| Strategy | Default | What it does | Billing basis |
| --- | --- | --- | --- |
| `fork` | yes | Forks a Dot worker thread through its first turn | `forked_dot_thread` |
| `fork_full` | yes, second | Retries without a turn ID. The same clean seed check applies | `forked_dot_thread` |
| `direct_source` | no | Uses the Dot's own worker thread in place: shared history, no client tools, no window control | `shared_dot_thread` |
| `prewarm_orbit` | no | A fresh Prewarm thread. Admission relies on a service label the client supplies. About 5.4k base tokens. | `client_service_label` |
| `worker_tool_create` | no | Reserved. It always reports "not implemented". | none |

⚠ Using `direct_source` or `prewarm_orbit` to run a worker directly requires opt-in. Automatic seeding uses `prewarm_orbit` only to create a reusable fork source. Dot quota admission for `prewarm_orbit` rests on a label the client claims, so the server does not prove it.

`dot-worker list` shows the fork sources. On an empty list, the bridge first tries to [create a source](#worker_spawn) unless you disable that step. If the service refuses a seed or history check, creation stops with `cyber_policy`. If the strategies are exhausted, the pool reports `worker_unavailable` with the reasons.

### Sub-agents

Sub-agents run where their parent runs. The default policy is `client`: the worker's built-in collaboration tools are forbidden, and Codex `collaboration.spawn_agent` calls reach the client as tool calls. Each one gets its own binding and worker.

`DOT_BRIDGE_WORKER_SUBAGENTS=worker` (or `gateway --worker-subagents worker`) lets the worker spawn cloud sub-agents instead. It is off by default.

The server cannot disable its own collaboration tools. The worker thread runs with `agents.max_threads=1` and `max_depth=1`, and the preamble forbids them.

---

## Install

<!-- bridge-docs:begin requirements -->
Install the release with `uv tool install --python 3.13 "git+https://github.com/Azathothas/ToolKit@dot-bridge-v0.2.7#subdirectory=scripts/dot_bridge"`. Preview the upgrade and repairs with `dot_bridge update --dry-run`. Run `dot_bridge update` to upgrade and repair managed profiles. This includes Codex and Claude profiles. Forwarding PATH wrappers identify their launcher with `version --json`.

On Windows, open PowerShell in the folder containing the verified installer. Run `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Ref dot-bridge-v0.2.7`.

The Windows installer and updater use ZIP archives from 0.2.4. Each archive matches the release commit. The 0.2.2 updater still needs Git. Without Git, run the verified `install.ps1` above with `-Yes`. The release page gives the script's hash, not a ZIP's. A ZIP's copy has CRLF line ends and another hash.

A Windows user folder can have non-ASCII letters. Then use the installer from 0.2.1 or later. For a checkout, start at the ToolKit root. Run `uv tool install --python 3.13 ./scripts/dot_bridge`.

0.2.0 changes the `env_*` tools over HTTP. Each call needs an initialized MCP session. Sessionless calls get `session_not_found`. Call `initialize` first. Then send its Mcp-Session-Id header. Stdio is unchanged.

On Windows, `install.ps1` prepares the new version alongside the old one. It leaves open programs running. Restart clients to load the new version. 

Routine cleanup waits at least 24 hours. Explicit uninstall removes idle versions immediately. Close the listed programs. Then run the installer again to retry cleanup.

When install.ps1 reports `publication_deferred`, a launcher is in use. An update waiting for launcher replacement exits with 13. `dot_bridge update --json` reports `finished: true` after a successful update. Previews report `false`.

The updaters before 0.2.5 have no such field. Check that `path_version` names the new version. `profile_errors` must be 0. `status` must not say `publication_deferred`.

Preview waiting launchers and their holders with `dot_bridge update --dry-run`. Use `dot_bridge update` while clients and gateways stay running. To roll back, use `dot_bridge update --to TAG`. Launchers forward immediately and finish replacement automatically when free. `dot_bridge version --json` reports any mixed launchers during rollback.

If the 0.2.2 guard refuses, get the verified installer. Use version 0.2.7 or newer. From its folder, run `.\install.ps1 -Ref dot-bridge-v0.2.7`.

An update can replace the first installation in the background. On Linux and macOS, a second update waits for it. Windows updates and rollbacks continue while a launcher is busy. During preparation, retry the printed command after a minute. During rollback, follow the printed recovery instructions.

For running Windows leases, prefer `dot_bridge update` or `install.ps1`. Before a forced uv reinstall, close clients and stop gateways. Stop each home's timer for this installation. Replace PATH_TO_HOME with its full profile directory. `dot_bridge --codex-home "PATH_TO_HOME" compute autostart stop`. On `lease_busy`, inspect the timer before retrying.

A broken launcher may report `ModuleNotFoundError` or `Connection closed`. List the timers in PowerShell. `Get-CimInstance Win32_Process | Where-Object CommandLine -Match 'dot_bridge[.]compute_maintenance' | Format-List ProcessId, CommandLine`. Find the damaged installation's executable. Match its final argument to the full profile directory.

Enter that row's process ID. `$timerProcessId = [int](Read-Host 'Timer process ID')`. Run `Stop-Process -Id $timerProcessId -Confirm`. Repeat for each affected home.

Reinstall with `uv tool install --force --python 3.13 "git+https://github.com/Azathothas/ToolKit@dot-bridge-v0.2.7#subdirectory=scripts/dot_bridge"`. Restart each affected home's timer. `dot_bridge --codex-home "PATH_TO_HOME" compute autostart check`.

Upgrading from 0.1.15? If its updater missed a profile, run `dot_bridge update` for that profile. Register older custom Claude profiles again with `install-mcp`. An installation that began before 0.2.0 refuses `configuration update` and `configuration pool update`.

Updating to this release replaces the older first installation and leaves its open programs running. If a Windows program holds a launcher, publication resumes after the program releases it. On POSIX, `dot_bridge version` shows the public version while `uv tool list` can still show the retained installation. An unused version goes away after 24 hours, at the next start after its last client closed. The POSIX installer checks the published commands and uses the original uv receipt for uninstall.

If an installation was interrupted, update and doctor list unowned staging directories with a removal command. An earlier updater can report no change for client entries it repairs. From 0.1.14 through 0.1.17, the scheduled gateway check can also start that first version.

Preview client repairs and automatic gateway restarts with `dot_bridge update --dry-run`. Use `dot_bridge update --keep-gateways` to leave gateways running and list profiles still using earlier versions. While a launcher replacement is pending, running gateways keep their current versions. Run `dot_bridge gateway autostart enable` to re-enable a task disabled in Task Scheduler.

On Windows, the update moves the enabled, unedited gateway check from 0.2.2 to pythonw.exe. The gateway and lease checks run without opening a console window.

For the bootstrap scripts below, use `--ref dot-bridge-v0.2.7` on Unix or `-Ref dot-bridge-v0.2.7` on Windows.

Put the directory from `uv tool dir --bin` first on PATH. Check `dot_bridge version`. Repeat setup for each CLI home after an upgrade.

For Windows profiles, preview `cg_profile install -Profile NAME -DryRun`. Apply with `cg_profile install -Profile NAME`. For Claude Code, refresh the skill with `dot_bridge install-skill --target claude-code`. Restart running gateways and MCP clients after setup.

dot_bridge needs Codex CLI 0.177.4 or newer. Check with `codex --version`. Package managers such as winget can lag behind. `dot_bridge post-install` checks the available versions.

- `DOT_BRIDGE_CODEX_BIN` or `DOT_RECORDER_CODEX` pins the binary. An outdated or unverifiable pin stops setup. Update that binary or unset the pin. Run `dot_bridge post-install` again.
- Without a pin, setup reuses the newest compatible binary it finds.
- Setup downloads a private copy without asking in two cases. No CLI is found, or its version is not readable.
- If all unpinned copies are old, setup asks before downloading. Use `--yes` to accept. Declining stops setup with `Upgrade declined.` and exit 1.

Setup downloads Codex CLI 0.177.4 from GitHub (`openai/codex`). It verifies the SHA-256 digest. Windows uses `%LOCALAPPDATA%/DotBridge/tools/codex.exe`. Unix uses `~/.local/share/dot-bridge/tools/codex` by default. If you set `XDG_DATA_HOME`, Unix uses `$XDG_DATA_HOME/dot-bridge/tools/codex`.

`dot_bridge post-install --dry-run` exits 11 when local CLI setup would ask. It skips the signed-in cloud check. `dot_bridge doctor` reports the selected binary's path and version. When a newer binary replaces the private copy, setup reports the unused copy. Run `dot_bridge post-install --yes` to remove it. It leaves the cloud worker configuration alone. To decide separately, run `dot_bridge post-install` interactively.
<!-- bridge-docs:end requirements -->

Run `dot_bridge update --dry-run` first. Read each gateway's `preview` before applying. An owned, pinned gateway on an older version restarts automatically when it has been idle for five seconds. The updater checks again before stopping it.

When two releases share a PC, update skips Codex and Claude Code entries pinned to another existing bridge launcher. To switch a client deliberately, run the desired launcher's `install-mcp`. `status` shows the running gateway's recorded version and launcher. For a lease marked "other build" in `compute list`, run `compute status HANDLE` with the installation that created it.

```sh
dot_bridge post-install --dry-run
dot_bridge post-install
```

The wheel includes the client skills, worker files and the Windows profile manager. The tool runs independently of the checkout.

For one-step setup, use a trusted local script. Verify the SHA-256 of a downloaded script against an independently trusted copy first. From the repository root, run `sh scripts/dot_bridge/install.sh` or `powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts/dot_bridge/install.ps1`. The policy applies only to that process. The scripts verify pinned uv downloads.

On Windows, the script adds the public command directory to your user PATH. Open a new terminal. Uninstall removes the entry the script added.

In Windows PowerShell 5.1, the installer prepends the built-in modules directory to `PSModulePath` for that process.

The Windows installer records its selected store in `.dot-bridge-store`, inside the directory printed by `uv tool dir`.
An existing installation keeps its recorded location. New installations normally use `%USERPROFILE%/.db/`.
With redirected local app data on the tools volume, the installer uses `%LOCALAPPDATA%/db/`.
If local app data is on another volume, the installer creates `db/` beside the uv tools directory.

Verified release wheels are cached under `%LOCALAPPDATA%/DotBridge/wheels/` on Windows.
On Linux, the cache is `$XDG_DATA_HOME/dot-bridge/wheels/` or, by default, `~/.local/share/dot-bridge/wheels/`.

Pass the release tag with `--ref` on Unix or `-Ref` on Windows. The installer compares the archive's files and executable bits with the release site's Git tree before building. For an independent checksum, pass `--sha256 DIGEST` or `-Sha256 DIGEST` from a trusted publisher. Use `--source FILE.zip` or `-Source FILE.zip` with that digest for a local mirror copy. The installer keeps the verified wheel in its per-user wheels directory.

Preview with `--dry-run` or `-DryRun`. Only an existing installation can preview setup. The preview uses that version. Rerun without the preview flag to replace the tool.

Windows asks `Continue [y/N]` before replacement. Type `y` to continue or `n` to decline. Use `--yes` or `-Yes` to accept upgrades unattended.

On Windows, finish open work before removing the tool. Release updates can run beside open clients. Before removal, run `dot_bridge gateway stop` and quit Codex and Claude Code.
If `install.ps1` detects a process in the installed tool directory, it exits with code 12.
Close the listed processes before you retry.

Exit code 13 means that the release is installed and only a check has something left. Exit code 14 on Linux and macOS means that another installer or update is at work.
Exit code 15 means dot_bridge is installed and the Codex CLI download failed. Run `dot_bridge post-install` when the release site is reachable.

Post-install reuses a compatible Codex CLI or provisions the private copy described above. It registers stdio MCP in `CODEX_HOME` or `~/.codex`, defaults to `workers`, preserves existing tool choices and runs local doctor. Exit 10 means setup succeeded and sign-in remains. Sign in on that host. Repeat `dot_bridge post-install`.

After sign-in, `post-install` checks for a recognized cloud worker upgrade. The dry run checks local setup only.
Use `--yes` for local changes only. To accept a cloud upgrade, run `dot_bridge post-install` interactively and confirm the offer. Exit 11 means a decision needs confirmation.

For a manual review, check `dot_bridge configuration verify --json` and inspect any custom changes.
Use `dot_bridge configuration update --if-release REVISION` with the reported `upgrade_revision` to guard the update.

In Windows PowerShell 5.1, `>` can write wrong letters for names with an umlaut. Run `[Console]::OutputEncoding = [Text.Encoding]::UTF8` first, or use PowerShell 7.

Use `post-install --no-agents-md` or `setup-profile --no-agents-md` to remove the managed guidance and keep the skills.
The installer remembers this choice. Resolve conflicts in edited guidance separately.

For removal, preview each CLI home with `dot_bridge post-install --uninstall --dry-run`. Run `dot_bridge post-install --uninstall` in each home. Exit 6 means detach is incomplete. Resolve document conflicts and repeat the preview before removing the tool.

Stop `serve` with Ctrl-C and close every client before you remove the tool. On Windows a running program leaves half of the tool behind. The uninstall preview names the clients that still need it. Check shortcuts too.

On Windows run `install.ps1 -Uninstall`, because uv does not know the tool any more 24 hours after an update. On Linux and macOS run `install.sh --uninstall`. Without write access to the command folder or the tool folder it changes nothing and names the folder. If a removal stopped half way, run it again: it removes the commands that are left. Without a bootstrap installation or an update, `uv tool uninstall dot-bridge` is enough.

The bootstrap's `--uninstall` or `-Uninstall` combines the last home's detach and tool removal. It verifies the selected receipt and bin directory before detach and removal. Shared prerequisites stay installed.

### Developer checkout

To use the checkout launchers and set up signed-in Windows profiles from source, run in PowerShell 7.5+:

```powershell
pwsh -NoProfile -File scripts/cg_profile/cg_profile.ps1 install -DryRun
pwsh -NoProfile -File scripts/cg_profile/cg_profile.ps1 install
```

Check the per-profile preview before applying. `-WhatIf` also previews. Append `-Profile NAME` or `-Profile NAME,OTHER` to both commands to limit setup.

By default a second checkout repoints every signed-in home to its MCP launcher and updates managed provider commands. Install reports the count and both paths. An MCP `cwd` matching the old launcher directory moves with the command. Other working directories stay in place.

Running clients keep the old path until restarted. Restart them before deleting the old checkout and keep any checkout still referenced by other profiles.

**Claude Code requires one extra step.** Run `& "$HOME/bin/dot_bridge.ps1" install-mcp --target claude-code --profile NAME` after install and after switching checkouts. `cg_profile install` updates the shared launchers and Codex homes only. Claude Code wiring installs the skills and a managed `CLAUDE.md` hint. Reconnect the client.

Keep this checkout in place. The installer puts both tools in `~/bin` and leaves `PATH` alone. If necessary, run `& "$HOME/bin/cg_profile.ps1" help` and `& "$HOME/bin/dot_bridge.ps1" --help`.

Choose the setup for each Codex home.

| Goal | Action |
| --- | --- |
| Add MCP workers to the current provider | Leave out `gateway`. Run `cg_profile setup NAME -DryRun`, then `cg_profile setup NAME`. |
| Use Dot workers for ChatGPT Desktop and Codex CLI chats too | [Configure a gateway](../cg_profile/README.md#loopback-gateway) with a separate port. Run `cg_profile backend NAME dots`. This can restart the app. |
| Check the selection | Run `cg_profile backend NAME status`. For a managed gateway, check `dot_bridge gateway status --profile NAME` too. |

Use `default` for the stock home. Install runs setup for signed-in homes. After first sign-in, repeat install or use setup for that profile.

`setup-profile` installs the client skills and guidance. It pins MCP effort to `xhigh` by default. It also schedules cloud preparation.
A local `no change` says nothing about cloud readiness. Check `bridge_capabilities(refresh=true)` for the account state.

For launcher shims alone, run `./scripts/dot_bridge/dot_bridge install` on Unix or `.\scripts\dot_bridge\dot_bridge.ps1 install` on Windows. The shims point to this checkout. The examples with `.\dot_bridge.ps1` start in `scripts/dot_bridge`. Use `dot_bridge install --dry-run` to preview the shim paths.

### MCP server

```powershell
.\dot_bridge.ps1 install-mcp --target codex --profile NAME
.\dot_bridge.ps1 install-mcp --target claude-code --claude-config-dir DIR --tool-set workers
.\dot_bridge.ps1 install-mcp --target claude-desktop --claude-desktop-dir DIR
```

| Flag | Meaning |
| --- | --- |
| `--required`, `--no-required` | Codex only. Wait for MCP at startup (default) or allow optional startup. Reinstall and profile setup retain an explicit choice. |
| `--target` | `codex` (default), `claude-code` or `claude-desktop` (the Chat tab) |
| `--claude-config-dir DIR` | Claude Code folder (`CLAUDE_CONFIG_DIR`) |
| `--claude-desktop-dir DIR` | The folder that Claude Desktop "Edit Config" opens |
| `--scope` | Claude Code supports `user`, `project` and `local`. Local scope needs the Claude CLI. Use `--claude-cli PATH` if needed. |
| `--default-effort xhigh` | Write the delegated worker effort into the server arguments. A request can override it. |
| `--tool-set` | `workers` (the `worker_*` tools and `bridge_capabilities`) is the default for a new entry. Use `full` for room, project, account and environment tools, or `compute` for the `env_*` and `compute_*` tools alone. |
| `--all-profiles` | Every discovered `cg_profile` account |
| `--uninstall`, `--dry-run` | Remove the entry, or print the plan |

The Codex entry pins the absolute home with `--codex-home`. It omits `CODEX_HOME` from the forwarded environment. Setup forwards `UV_OFFLINE` and `UV_PYTHON_INSTALL_DIR` only when they have values.

The default tool timeout is <!--fact:codex.host_timeout_s-->300<!--/fact--> seconds. Poll workers with `worker_wait`. Keep synchronous `env_exec` calls within the host timeout or raise it first.
Profile setup adds `--tool-set workers` to unpinned entries and preserves an explicit `full` selection.

The installer backs up an existing configuration before a change. If the settings file is a symbolic link to a file you own, the installer updates its target and keeps the link.
Use `install-mcp --uninstall` with the same target and scope to remove the entry. To remove the skills and the managed text, too, use `dot_bridge install-skill --target codex --uninstall`.
For the other client, the target is `claude-code`. A Claude folder of your own needs `--claude-config-dir DIR`.

Reconnect the server in the host after a change. Check the [skill stamp](#mcp-agents) if a host still shows old tools.

Use `required = true` under `[mcp_servers.dot_bridge]` for `codex exec` and remote clients. Otherwise a short turn can begin before MCP starts and report "startup still pending; omitted from this turn". Run `dot_bridge install-mcp --required` for a local launcher. For HTTP, set the key alongside `url` as in the remote setup below.

### Claude Code on Dot credits

Run `dot_bridge use --help` for credential conflicts. See [Claude Code setup and recovery](../../skills/dot-bridge-remote/SKILL.md#claude-code-on-dot-credits).

### Provider for native clients

To select the provider directly for an existing home, run this command. See [Switching backends](#switching-backends) for the profile launcher.

```powershell
.\dot_bridge.ps1 use dots --profile NAME
```

`install-provider` is the lower-level form:

```powershell
.\dot_bridge.ps1 install-provider --profile NAME --port 18426 --expose-hidden-models --set-default
```

The standard loopback provider uses own-token mode by default. `--set-default` selects it for chats.

- `requires_openai_auth = false`. The managed provider's `auth.command` invokes the absolute launcher with `--codex-home HOME gateway token`. It starts the gateway on demand under a lock with the saved profile settings, verifies health and writes only the bearer to stdout. Codex refreshes it after rotation. A plain shell, Start menu and taskbar need no token variable.
- Codex reads Dot usage at `BASE_URL/codex/usage` through `usage_url`. A policy block can still disable Send.
- The managed `model_catalog_json` points at `<home>/.dot_bridge/catalog.json`. ChatGPT Desktop needs the local catalog to populate its picker. A user catalog takes precedence.

`--requires-openai-auth` keeps ChatGPT Desktop signed in. The local provider omits `env_key`, so plain `codex` and `codex exec` use the profile's ChatGPT login.
In this mode the app normally checks Codex account limits for Send. See [ChatGPT Desktop acceptance](#chatgpt-desktop-acceptance) for the experimental relay.

| Flag | Meaning |
| --- | --- |
| `--provider-id`, `--provider-name` | Table id (default `dot_bridge`) and display name |
| `--port` | Gateway port (default 18426) |
| `--provider-base-url` | Override `base_url` (default `http://127.0.0.1:PORT/v1`) |
| `--env-key NAME` | Variable that holds the gateway token, for example for `dot_bridge serve`. Without it the local provider uses `dot_bridge gateway token`. |
| `--bearer-token` | Write `experimental_bearer_token` into `config.toml`. Local testing only. |
| `--requires-openai-auth` | Signed-in mode. No `usage_url` (Codex refuses one without the provider's own authentication). |
| `--usage-url`, `--no-usage-url` | Override, or leave out, the own-token `usage_url` |
| `--expose-hidden-models` | Use the query-free `/codex/models/all` catalog path |
| `--local-catalog`, `--no-local-catalog` | The managed `model_catalog_json` is the default whenever the provider is the default. `--local-catalog` insists, and refuses a user-owned file or a home without catalog rows. `--no-local-catalog` opts out. |
| `--catalog-url` | Override `model_catalog_url` |
| `--all-profiles`, `--uninstall`, `--dry-run` | As for `install-mcp`. `--uninstall` keeps unrelated settings. |

The installer preserves a user-owned `model_catalog_json`. When no rows are cached, `cg_profile setup NAME` requests a catalog in the background after sign-in.
The gateway refreshes the managed file at startup and whenever its upstream catalog changes.

With a configured `gateway`, `cg_profile` manages the loopback gateway. To switch back from OpenAI, run `cg_profile backend NAME dots`. The [cg_profile README](../cg_profile/README.md) owns those keys.

`dot_bridge gateway status --mode worker --port 18426` is the entry point that `cg_profile` calls. `--mode` defaults to `worker`. `--mode subagent` needs `--allow-codex-credits`, which the gateway passes on to `serve`. `gateway start` starts a `serve` child that holds a lease file, keeps a token in `managed-token.txt` and reports `healthy`, `settings_match`, `advisories` and `backend`.

Use `configure` with a port to save settings. Only `status` takes `--owner-only`. Only `stop` takes `--if-unused`.

Without `--port`, `gateway start` and `gateway status` use the saved `.dot_bridge/gateway-settings.json`. Status reports the running child's mode and port even when the requested settings differ. Stop uses the active lease and recorded instance even if configuration files are invalid. Before moving a running gateway with `use dots --port PORT`, stop it. The switch preserves the other saved gateway options.

`install-provider --all-profiles` keeps each saved port. Assign distinct ports before a bulk install. The `--no-max-models` option on `use dots` and `setup-profile` also applies on the next gateway start. Managed provider URLs, including `usage_url`, must share the gateway's loopback origin.

The provider calls `gateway token` under the lifecycle lock. It can replace an unhealthy managed child. It retries a busy probe and refuses a foreign listener. Keep this command out of logs. Its output is a credential.

A healthy gateway with older code keeps serving active requests. The provider queues an update. The child exits after five idle seconds with no requests in flight. The next provider call can start the replacement. Older children without this support need a planned idle restart. Check `running_version`, `checkout_version` and `update_pending` in gateway status.

### Switching backends

```powershell
.\dot_bridge.ps1 use status --profile NAME
.\dot_bridge.ps1 use dots --profile NAME --dry-run
.\dot_bridge.ps1 use dots --profile NAME
.\dot_bridge.ps1 use codex --profile NAME
```

| Backend | `config.toml` | Credits |
| --- | --- | --- |
| `dots` | `model_provider = "dot_bridge"`, own-token mode with `usage_url`, and the managed `model_catalog_json`. The switch tries the gateway, then the model cache or an existing local catalog. `--signed-in` sets `requires_openai_auth = true` and drops `usage_url`. | Dot credits |
| `codex` | `model_provider = "openai"`, the built-in provider. The `dot_bridge` provider table is kept, and the managed `model_catalog_json` is removed. | Codex credits, the user's explicit choice |

`use` backs up `config.toml` before each change and reports `before`, `after` and `restart_required`.
These are alternative selections. `use` changes the home directly. It does not edit the profile registry or restart ChatGPT Desktop.
For profiles with a `gateway` object, use [cg_profile backend](../cg_profile/README.md#switching-backends) to apply the profile settings and manage the app.
Check the selection with `use status --profile NAME`. Use `--port PORT` to set the loopback port or `--no-max-models` to hide Max entries.

<a id="desktop-acceptance"></a>

### ChatGPT Desktop acceptance

Own-token mode turns off Remote Control and other sign-in features in ChatGPT Desktop. The app may log "Workspace routing is unavailable" or "Sign in to ChatGPT to check remote control authorization".

Signed-in mode is explicit. The experimental `/backend-api` passthrough defaults off even with `-SignedIn`. ⚠ Keep `gateway.usagePassthrough` off. The relay can break workspace loading and block Send. See `TOOL-58` for the live failure. On opt-in, the launcher checks the gateway before it sets `CODEX_API_BASE_URL`.

Only `GET /backend-api/wham/usage` gets the monthly Dot estimate and refusal state from the gateway. An upstream failure gives a local snapshot. Other limits and usage history retain their upstream values.

Run the profile's ChatGPT Desktop instance before acceptance. In addition to the usage check, `send_enabled` reads the latest composer verdict in that process's app logs. An empty composer can show `caller-disabled`. The check fails on `usage-limit`, `codex-home-policy`, `loading-local-config`, `workspace-policy`, or missing process/log evidence.

⚠ The relay returns HTTP 502 for WebSocket upgrades. Features that require a backend-api socket cannot connect through it. Remote-control enrollment checks the challenge origin against the API base and can fail with the loopback origin.

### Profile model aliases

For a client with fixed model names, save a JSON object at `$CODEX_HOME/.dot_bridge/model-aliases.json` on the server. The gateway and MCP read it for each request, including servers configured by `install-mcp`. Use real slugs from that profile's catalog.

```json
{
  "claude-*": {"model": "gpt-6.2-astra", "effort": "high", "context_window": 128000},
  "gpt-5*": "gpt-6.2-sol",
  "o3": "gpt-6.2-astra"
}
```

Names are case sensitive. Exact aliases win, then the longest prefix ending in `*`. Exact names ending in `-cloud` or `-max` take precedence over picker suffixes. An alias pins any supplied effort and window. Omit either field to use normal request settings.

Targets resolve once and must pass catalog validation. Use visible models and supported settings. If the JSON is invalid, the bridge warns once for that revision and serves the base catalog. An unknown model returns the valid names and configured aliases. Delete an entry to remove it.

`GET /v1/models` and `GET /v1/codex/models` identify aliases with `dot_bridge_alias` and `alias_of`. Responses and Chat report `x-dot-bridge-model-alias: requested->resolved` and log `model_alias`. The lists and `bridge_capabilities` publish wildcard rules under `alias_patterns`. Send a concrete matching name.

<!--fact:agents.alias_rule-->For a client that still names a refused model, you can map it, for example `{"gpt-6.3-astra":"gpt-6.2-astra"}`. Results give `requested_model` and `effective_model`. The gateway sends `x-dot-bridge-model-alias`. An alias also applies to Codex workers. An `effort` in the alias replaces the effort of the caller. Messages also has built-in family aliases.<!--/fact-->

Check `helper_settings` on spawn and `settings.confirmed.<name>.model_alias` on the completed worker. The room route carries its own Dot label and has no selectable worker model.

The picker lists `SLUG-max` when the model offers Max, plus `SLUG-cloud` and `SLUG-max-cloud` when cloud entries are enabled. Upstream model names win collisions. Legacy `@max`, `@cloud` and combined requests still work. Explicit `@effort` overrides the client's default. Tool follow-ups log `effort_evidence=carried` when the worker's last confirmation still applies.

```powershell
.\dot_bridge.ps1 acceptance --profile NAME
.\dot_bridge.ps1 acceptance --profile NAME --live --clients desktop,codex-cli,mcp,openai
```

`acceptance` reports each check and its duration as JSON. A required failure gives exit 1. ChatGPT Desktop probe drives the bundled app-server and reads app logs. Verify the visible picker and a real chat separately.

For an MCP-only profile, use `acceptance --profile NAME --clients mcp --live`. MCP acceptance starts the test server with the profile's MCP default effort and omits effort from the spawn. Check `mcp_effort` and `mcp_effort_source` for the verified result.

Fresh `post-install` can report `low` and `catalog default`. A profile pin can give `xhigh` and `server default`. Pass `--effort` to test an explicit request. Other clients use the app setting or `low`.

Live provider checks require this home's active managed gateway with `dot_bridge` selected and Codex credits disabled. The MCP check runs independently. For a separate HTTPS endpoint, supply its own `DOT_BRIDGE_HTTP_TOKEN` for read-only checks. The managed file is used only after matching the loopback port and running instance.

| Client | What it drives | Checks |
| --- | --- | --- |
| `desktop` | The bundled `codex.exe app-server` uses the profile's `CODEX_HOME` and selected authentication mode. It runs `initialize` as `codex_desktop` with `experimentalApi`, then `initialized` over stdio JSON-RPC. | Check the model, effort, full context window and Send state. With `--live`, an ephemeral thread runs one `echo` in a disposable folder. Check the requested model and confirmed effort in `gateway-access.jsonl`. A conflicting effective model fails acceptance. A failed sub-agent spawn gives a warning. |
| `codex-cli` | `codex exec --json --ephemeral -s danger-full-access` with an explicit model and effort in a disposable folder. The Windows package sandbox fails outside the app identity. | `--version`. With `--live`: the reply and the gateway confirmation. |
| `mcp` | A generic stdio MCP client on `dot_bridge mcp --tool-set workers` | Initialization and tool discovery. Live checks run <!--fact:tools.mcp_live-->`worker_spawn`, `worker_wait`, `worker_result` and `worker_close`<!--/fact-->. The marker must appear in both text fields. The verbose result must confirm a completed `dot_worker` turn, the requested model and effort, and `fallback=false`. |
| `openai` | Plain HTTP to the gateway | `/healthz`, `/v1/codex/models`, `/v1/codex/usage`. With `--live`: `/v1/responses` and `/v1/chat/completions`. |

Run `dot_bridge acceptance --clients desktop` for the app-server probes. The picker uses `model/list`. With the app running and the composer check passing, standard usage checks call `account/rateLimits/read`. A live `live_tool_turn` reports `attempts` and retries once if the model answers without running the shell command.

Disposable folders live under `~/.cache/dot_bridge-acceptance` (outside `%TEMP%`, because codex refuses its helper binaries there) and are removed afterwards. Live turns spend a few small Dot-credit turns.

For ChatGPT Desktop 26.1209.5187 with bundled Codex 0.177.4, use these checks.

- The app runs `codex.exe -c features.code_mode_host=true app-server` with `CODEX_HOME` set to the profile home.
- Set `model_catalog_json` at the top level for custom providers. With only `model_catalog_url`, `model/list` stays empty even if `models_cache.json` exists. Check for an empty picker and `Unknown model ... fallback model metadata` in the log.
- Without the relay, signed-in ChatGPT Desktop reads Codex usage. An exhausted account gives `ordinaryUsageAllowed: false` and greys out Send.
- Codex accepts `usage_url` only when the provider handles authentication. In this mode `account/read` returns no account. The `account/rateLimits/read` call sends `GET <usage_url>` with the provider token.
- Return a Boolean `reached` and exactly one UTC month in `usage_periods`. Each period needs `period: "month"`, epoch seconds for `period_start` and `period_end`, and `effective_usage_limit: null`. Express `current_usage_amount` as `{"amount":"0.00","unit":"usd"}`. Other formats cause "Invalid monthly usage response from the gateway".
- The bridge sets `reached` only for a verified provider-wide block. Individual refusals leave Send enabled.
- <!--fact:provider.usage-->The default provider display name is "Dot Bridge". Monthly estimates use the API list price for the same tokens. Each measured prompt is priced at its context tier. `DOT_BRIDGE_PRICING_BASIS=base` restores the original ChatGPT Desktop rate basis. This estimate is for display only. Dot credits pay for Dot work. The estimate gives no remaining balance.<!--/fact-->
- The provider estimate excludes models without prices. The advisory `dot` object excludes Codex WHAM usage. Month end does not indicate a daily reset.
- Without `usage_url`, own-token mode makes `account/rateLimits/read` fail ("codex account authentication required").
- The slider filters efforts through `enabled-reasoning-efforts`. It can label `ultra` as "Max" for eligible signed-in accounts. The catalog alias requests the literal effort `max`.
- `-c model_providers.X.field=...` overrides fail on provider tables ("provider name must not be empty"). Test configuration variants in a scratch `CODEX_HOME` outside `%TEMP%`.

### Skill

```powershell
.\dot_bridge.ps1 install-skill --target codex --dry-run
.\dot_bridge.ps1 install-skill --target claude-code --claude-config-dir DIR --force
```

| Flag | Meaning |
| --- | --- |
| `--target` | `codex` or `claude-code` |
| `--detach-link` | Back up a shared skill link and install a local copy |
| `--force` | Back up and replace a differing copy. Refresh a shared link target. With `--uninstall`, remove a differing copy. |
| `--uninstall`, `--dry-run` | Remove the copy, or print the plan |

Use `dot_bridge doctor --docs-only --json` for one selected home. Use `dot_bridge doctor --all-claude-profiles --json` for Claude discovery.

The user scope uses the Claude configuration folder. Project scope uses `.mcp.json`. Local scope stores a project entry under the user configuration.
Project and local skills use the project `.claude` folder. Claude Desktop Chat supports server entries only.

```sh
dot_bridge install-skill --target agents --dry-run
dot_bridge install-skill --target claude-code --claude-config-dir DIR --dry-run
dot_bridge --codex-home HOME install-skill --target codex --dry-run
```

Review the selected paths. Omit `--dry-run` to apply. For a shared link, refresh the owner first or detach the skill folder explicitly.
Setup upgrades recognized stock copies. A changed hash or malformed hint needs review.

Doctor checks each skill and the managed hint against the package. It normalizes UTF-8 BOMs and line endings for content comparisons. Review local edits before forced replacement. Reconnect after repair.

---

## Profiles and authentication

`dot_bridge` reads profiles from `CG_PROFILES_CONFIG` or `~/.cg_profiles.json`, next to the default `~/.codex` home. Resolution follows four steps.

1. Use `--codex-home` when given. Fail if the folder is missing.
2. Use `--profile` when given. Names and aliases come from `~/.cg_profiles.json`.
3. Use `CODEX_HOME` when set. Fail if the folder is missing.
4. Use `~/.codex` only when no target was requested.

Commands that only look at local records, such as `status`, `events` and `backups list`, also answer for a missing folder. `status --json` and `backups list --json` then say `profile_home: missing` and give the setup command in `next_command`.

⛔ An MCP server or gateway bound to one profile refuses other profiles unless `--allow-cross-profile` is set.

Credentials load from `$CODEX_HOME/auth.json` on every request, so an external rotation applies at once. Expiry is judged on the server's clock. The proactive refresh window is 300 seconds before expiry.

### Token refresh ladder

An upstream 403 never triggers login recovery. Direct OAuth saves rotated refresh credentials atomically under the profile lock even when the access token is missing. The refresh report records `refresh_token_rotated` separately from success.

One refresh runs at a time for each `CODEX_HOME`. Concurrent 401 responses with the same token share it. The ladder stops at the first step that rotates `auth.json`, and `$CODEX_HOME/.dot_bridge/refresh-last.json` records every step.

| Step | What runs |
| --- | --- |
| 1 | `codex app-server` `account/read` with `refreshToken` uses the pinned CLI or the newest detected CLI. |
| 2 | When the token has already expired, a bounded wait for ChatGPT Desktop to rotate `auth.json` |
| 3 | The same handshake with every other discovered codex binary. Not while the access token still counts and step 1 got no answer. |
| 4 | Direct OAuth refresh behind `auth.lock`. Only with `--allow-direct-refresh`. |

A failed early refresh changes nothing for the caller, because the token still works. An expired token always raises. For 20 seconds the same expired token gets the same answer without another ladder. Errors are `reauth_required`, `refresh_unavailable`, `refresh_failed` and `refresh_busy`. The coordination lock is `dot_bridge_refresh.lock`.

### Revoked sign-in

The service can answer HTTP 401 with a code that names the key as revoked, such as `token_revoked`. Then the bridge makes one try with one codex binary and does not wait for ChatGPT Desktop. A command waits 10 seconds for it (Bridge limit, fixed). The try goes on beside it, and a new key that comes later ends the refusal. If the key stays the same, every command answers `The sign-in of PROFILE was revoked. Sign in again: COMMAND` with the code `reauth_required`.

`refresh-last.json` records the refusal for the `auth.json` that is on the disk. `status` and `doctor` read it without a network call. Other commands answer from it for 300 seconds and then ask the service again. A new sign-in writes `auth.json` and ends the record at once.

| Fault | What the bridge says |
| --- | --- |
| The service names the key as revoked or refused | The sentence above |
| The key expired, or the clock of this PC is wrong | Nothing. The refresh ladder repairs it. If the ladder fails, the error names each step and does not say revoked. |
| HTTP 401 without a code | `HTTP 401 without a reason from the service. A proxy can answer like this.` |
| HTTP 403 | The code of the refusal, such as `forbidden` |
| No connection | `Could not reach ChatGPT` |

A client of the gateway gets HTTP 401 with the state and the advice to ask the person who runs the gateway. It gets no command and no path of that computer.

### One renewal per refresh token

A refresh token is good for one renewal. A service can end the whole sign-in when a used one comes again. So the bridge does not cut off a renewal that has begun, and it renews early and alone.

- **Early.** The bridge renews on the last day of an access token, or in the last quarter of a shorter one. A command that uses the profile starts this and does not wait for it. It uses the token that still works. A try without a new token is repeated after one hour at the earliest.
- **No answer.** If the last request for a token got no answer, its refresh token is perhaps used up. Then the bridge does not renew it early again, and `renew-sign-in` asks nothing. The access token stays in use until it ends.
- **Containers and services.** On Linux the end of a container or of a systemd service ends every program in it. There only a process that has run for 60 seconds renews early, and its end waits for the renewal. Shorter commands leave the token alone until it ends.
- **The last 5 minutes.** All codex programs renew then, without a lock for the request. The bridge starts nothing in that time if one of them runs.
- **After expiry or HTTP 401.** If a codex program or ChatGPT Desktop runs, the bridge gives it 3 seconds and then reads `auth.json` before it asks. A token younger than 10 minutes that gets HTTP 401 is refused for another reason. The error says so.
- The codex program runs outside the process tree of the bridge. A command can end before it. The program then stores the new token by itself.
- On Windows, a job of the app that started the bridge can hold every program. Then a service of Windows starts the renewal outside that job. It gets the same environment, such as proxy settings. If such a start brings no process, no profile of that user tries it again for 24 hours.
- The file `$CODEX_HOME/.dot_bridge/refresh-open.json` names the process of that program. It holds no token. Every other bridge process waits for the program and then reads `auth.json`.
- The program has 60 seconds to start and 60 seconds to answer. Then the bridge ends it.

Run `dot_bridge renew-sign-in --profile NAME` to renew one profile on purpose, for example before a long unattended run. The answer names the time at which each of the two access tokens ends. If another program renews at the same time, it waits and asks nothing. Do not sign in to that profile while it runs.

| Exit code | Meaning |
| --- | --- |
| 0 | Renewed, by this command or by another program |
| 1 | Not renewed. The message has the reason and says when the old token ends or ended. |
| 3 | Sign in again. The message has the command and says when the old token ends if it still works. A profile without a sign-in gets this code too. |

Sign in to each `CODEX_HOME` separately. Never copy or link one `auth.json` into two homes. Each home renews by itself, so the second one sends a used refresh token.

Known limits:

- Some companies forbid a start by that service of Windows. Then the renewal runs inside the job. If the job ends during it, the new token can be lost. The field `in_job` in `refresh-last.json` says that the program ran inside a job. Not every job ends its programs.
- A service or container that is stopped in the middle of a renewal also ends the codex program. So does a logout on a Linux system that ends the processes of the user.
- Several codex programs that start at the same moment can renew at the same moment. They share no lock for the request, so the same refresh token can go out twice. Start them one after the other. The bridge cannot prevent that.
- If no command uses the profile on the last day of a token, nobody renews it early.
- `--allow-direct-refresh` asks inside the bridge process. If that process ends before the answer, the new token is lost.
- dot_bridge 0.1.17 and older do not read `refresh-open.json`. Update every copy that uses the same home.

### Version detection

The bridge claims a Codex CLI and ASB client version in its user agent, and `/wham/models` gates models by `client_version`.

| Value | Order of sources |
| --- | --- |
| CLI version | `DOT_BRIDGE_CODEX_CLI_VERSION`, then the highest version among every discovered codex binary, then a built-in default |
| ASB client version | `DOT_BRIDGE_CODEX_DESKTOP_VERSION`, then the Windows registry, then the `WindowsApps` folder, then a built-in default |
| Catalog `client_version` | `DOT_BRIDGE_OAI_CLIENT_VERSION`, or the CLI version |

Detection repeats every 600 seconds. A built-in default is an advisory in `doctor` and `gateway status`, never silent. HTTP clients use HTTP/2 when `h2` is installed.

---

## Operator diagnostics

Use these commands from a shell with the launchers on `PATH`. Replace the file names, profile, port and SSH alias before use.

```powershell
dot_bridge watch-codex first.jsonl second.jsonl --once
dot_bridge logs review --profile NAME --since 30m
dot_bridge mcp-probe --url http://127.0.0.1:PORT/mcp --token-file FILE --json
```

**Follow a local run.** Give `watch-codex` one or more files from `codex exec --json`.
Omit `--once` to follow new events until Ctrl+C. Use `--json` for one JSON object per displayed event.
The output includes command names, short redacted messages, file changes and tool activity. It omits command arguments, command output and tool payloads.
When available, it shows the roster and worker tokens separately from the coordinator total.

**Review recent failures.** `logs review` includes cumulative worker and room drift counts from `workers/drift.json`. Room categories begin with `ws:`.

The command counts gateway statuses, routes, billing labels, errors and unconfirmed efforts.
It groups WARN and ERROR records by target in the profile's `logs_2.sqlite`.
ChatGPT Desktop counts include all local Codex packages. Check the composer reasons. A lone `caller-disabled` is normal for empty input.

Use minutes, hours, days or an ISO timestamp for `--since`. The filter excludes undated gateway rows and reports `undated_excluded`. Omit it for all records.

**Check an HTTP server.** Give `mcp-probe` a file with one raw bearer. Use HTTPS outside loopback.
It initializes MCP, lists tools and reads `bridge_capabilities` if available.
`skill_matches_server` compares the server stamp with this checkout. A null value means a stamp is missing.

Add `--spawn` to spend one Dot turn and test the worker lifecycle. The probe counts progress notifications and checks the same worker and turn through completion.

⚠ Read `worker.status` even after exit 0. A reply can have `status=degraded` if the worker lacks proof or uses a fallback.
Look for `completed`, `verified=true`, `marker=true`, a fork strategy and `billing_basis=forked_dot_thread`. Check `close` and `archive` for cleanup.

### Run workers on your Linux machine

Create prompt.md on the PC with the instructions for the worker. From the signed-in profile, replace `HOST` with the SSH alias of a Linux machine running Python 3.10 or newer and `NAME` with a new worker name. Run the second command once the first reports ready.

```sh
dot_bridge machine add HOST --install-client
dot_bridge machine run HOST NAME prompt.md
```

The first command installs Codex and its code-mode companion and checks the tunnel and gateway. Use `--ssh-program PROGRAM` to select an OpenSSH-compatible executable and `--ssh-config FILE` to select its host configuration. Workers share one gateway per profile and run on the machine with the SSH user's permissions. A running loopback `serve` with a single local principal and a raw `--token-file` can supply the worker gateway. Otherwise the profile can start its own managed worker gateway. The local client can keep its current provider.

A `cyber_policy` decision ends the machine turn. The supervisor returns the saved refusal on a repeat.
On `gateway_busy`, retry the readiness check. On `invalid_registry`, preserve the worker record and check its format and permissions. On `name_in_use`, choose another worker name.

Check progress with `dot_bridge machine status HOST` and read the result with `dot_bridge machine answer HOST NAME`. Put the next prompt in next.md and run `dot_bridge machine send HOST NAME next.md`. Use `dot_bridge machine kill HOST NAME` to stop the current turn. Enable `dot_bridge gateway autostart enable` to restore the connections after sign-in.

### Remote MCP over SSH

Each plan writes a new `remote-plan-*` folder under `.dot_bridge` in the profile. Delete old folders after the remote setup works. Keep the folder whose `serve` and `connect` scripts you still run.

A prepared remote MCP plan keeps a copy of its skill for later transfers. If a plan saved by an older release fails skill verification after an update, rerun its `remote-mcp --prepare` command and use the new transfer and setup steps.

The helper prints a plan. It does not run SSH or change the remote machine.
Use a local shell with `dot_bridge`, SSH, SCP and OpenSSL 1.1.1 or later. The remote host needs Python 3.8+ and Codex.
For a Windows SSH host, run the plan from PowerShell 7 on the client and add `--windows-host`. The host needs Windows PowerShell and `python` in its SSH session.

```powershell
dot_bridge remote-mcp TARGET --profile NAME
```

1. Preview the plan. The helper selects a free local loopback port from 18441. Use `--port PORT` to pin it.
2. Run the printed `--prepare` command. It creates or reuses a private token for this home, destination and port. It also creates a private certificate authority and server certificate for this target. Prepare renews the one-year certificate before it expires.
3. Use only the new plan. Each plan has its own transfer directory.
4. Start its agents-only `serve` command in the first local terminal. Keep that terminal open.
5. In the second terminal, run the transfer and the TLS relay command. The transfer stages the public `ca.pem`, token, skill and setup script. Leave the relay and its SSH reverse forward running.
6. From the SSH user's home directory, source the printed setup file in the remote shell. On a Windows host, start PowerShell if SSH opened Command Prompt. After the verification receipt appears, run `codex` in that shell.

SSH checks every 15 seconds and exits after three missed checks or a forwarding failure. Retries back off to 30 seconds. A tailnet SSH name also works with the same loopback forward. Remote setup and the MCP header helper retry briefly. Reconnect MCP after a longer outage.

The remote port carries only HTTPS. The local relay ends TLS and forwards to the loopback gateway. The forward binds loopback at both ends. Both remote clients use `https://127.0.0.1:PORT` and trust only the public CA of this target. The remote block exports `CODEX_CA_CERTIFICATE` and `SSL_CERT_FILE` for that shell. There is no plaintext or insecure fallback.

Installations from before this change used a plaintext forward. Stop the older forward, then run prepare, transfer and setup again from one new plan.

The remote block verifies TLS, the skill digest, gateway challenge, catalog, model and effort.
It sets `CODEX_HOME` to a dedicated `$HOME/.dot-bridge-remote-PORT-ID` and installs the skill there.
It selects `gpt-6.2-astra` at `high` for Codex. Remote setup pins omitted MCP worker effort to `xhigh`.

On Windows the setup script loads the token from the ACL-protected directory into the current PowerShell session for both clients. On POSIX the provider reads the token with `cat`. Required MCP uses `http_headers_helper` to run the private
`mcp-headers.sh` (mode 700). Both read the same token file by absolute path at startup.
Plans now include the originating PC in the remote home name.

When upgrading an older plan, keep its remote home for existing conversations. Use different `--port` values for simultaneous tunnels from two PCs to the same host. In a fresh remote shell, source the setup script again before starting Codex.
The local `install-mcp` command uses a stdio launcher and needs no HTTP token.

Compare the remote receipt with the plan digest. Repeat the transfer for updates. Setup preserves unknown edits and stops. The server stamp covers wire metadata only.
To refresh it, back up the old file and move it aside. Repeat the transfer and setup from one new plan.

An authenticated `GET /mcp` normally returns `405` with `Allow: POST, DELETE`. Progress arrives on the `POST` response. Put the progress token in `params._meta.progressToken` alongside `arguments` and include `text/event-stream` in `Accept`. A `404` on GET or POST means the supplied session ID is unknown for this bearer. Initialize again without the expired ID.

`bridge_capabilities` caches quota, fork sources and cloud configuration for 20 seconds. The next call starts a background refresh. While `capability_cache.refreshing` is true, `capability_cache.age_s` gives the age of the previous snapshot.

A null age means the remote data is pending. Use `refresh:true` to wait for fresh checks. Each call checks workspace roots and running counts. Call `bridge_capabilities(refresh=true)` for slot availability, cloud checks and model settings.

The roster's `next_wait_hint_seconds` suggests when to poll for progress. A queued worker's `retry_after_s` estimates when it can try for the managed slot again. Leave the job queued while you poll.

### File locations and remote transfers

Before writing, call `bridge_capabilities({})`. Check `result_root` for the default directory and `workspace_roots` for the available absolute paths. With multiple local roots, pass the zero-based `root_index` to select one. For example, `worker_result({"name":"build","root_index":1,"extract_files":true,"dest":"out"})` writes under `out` in the second root.

Check the destination before using `overwrite:true`. With progress enabled, `worker_result` announces the directory just before writing. Both `extract_files` and `save_to` report the selected `result_root` alongside the relative paths in `written`.

HTTP workspace callbacks are a separate server permission. Codex workers require the credit opt-in and `--allowed-file-root DIR` for read access. Requests must stay under that root.

Over HTTP, a configured `serve --mcp-result-root DIR` points to a directory on the **server**. Without it, send UTF-8 text directly in `worker_spawn` or `worker_send`, for example `"files":[{"path":"src/main.py","content":"print(42)\n"}]`. Use relative names. Workers without a container accept up to <!--fact:agents.inline_kib-->256<!--/fact--> KiB of text in total. To bring changes back, use `extract_files:true`, validate each returned path under your client workspace and check its SHA-256 before writing. Path inputs and `save_to` require a server root.

## Follow changes

The lease timer, gateway and workers record changes in each profile's home. The feed reads those local files. A line identifies the profile and the affected machine, worker, gateway port or sign-in. A machine restart includes its restart count. After the PC wakes, a timer visit records `lease.ended` when the service confirms the machine was deleted or its grant ended.

Lost contact, recovery, disk above 90% and high memory use require two observations. The three model endpoints record a limit and the first successful model completion after it for the affected profile. The gateway records orderly shutdowns. For a managed gateway, its supervisor also records a listener crash before restarting it. Sign-in warnings appear when the bridge uses a sign-in in its final 30 minutes.

Follow new changes across all configured profiles. Press Ctrl-C to finish.

```sh
dot_bridge events --all-profiles --follow
```

Show what happened in the selected profile over the last 24 hours, with one JSON object per change.

```sh
dot_bridge events --since 1d --json
```

Wait for a machine to answer again. Replace `NAME` with its lease alias or, for an unnamed lease, its handle. The command prints new changes and exits successfully after printing the matching recovery.

```sh
dot_bridge events --until machine.back=NAME
```

| Wait for | Event kinds for `--until` |
| --- | --- |
| Machine | `machine.lost`, `machine.back`, `machine.restarted`, `machine.replaced`, `machine.new_disk`, `machine.disk_unknown`, `machine.unfit`, `machine.fit` |
| Guest falls back or returns to its requested route | `machine.route_fallback`, `machine.route_restored` |
| Work or an incomplete check on the previous machine | `machine.replaced_has_changes` |
| Service, one event for many machines | `service.outage`, `service.outage_ended` |
| Change of what a renewal depends on, once for an account | `service.contract_changed`, `service.contract_restored` |
| Quiet measurement window | `lease.quiet`, `lease.quiet_ended` |
| Lease | `lease.checks_failed`, `lease.renewed`, `lease.renewal_failed`, `lease.journal_failed`, `lease.ended`, `lease.ending`, `lease.closing`, `lease.revived` |
| Disk | `disk.high` |
| Memory | `memory.high` |
| Job of `compute job` | `job.finished`, `job.lost`. The subject is `LEASE/JOB`. They come with the next look at the machine, within about 4 minutes |
| Worker | `worker.finished`, `worker.failed`, `worker.question` |
| Quota | `quota.estimate80`, `quota.estimate95` |
| Gateway | `gateway.started`, `gateway.stopped`, `gateway.limited`, `gateway.open`, `gateway.credit_change` |
| Signin | `signin.ending`, `signin.ended` |

Save the last line's cursor and pass it to `--since` with the same profiles to resume after that line. You can combine `--since` and `--follow` to catch up first.

Recording runs in the background. A stalled or full disk, a full 1,024-event queue, or process exit can leave gaps. Each profile retains the current 512 KiB journal and its previous generation for each stream. Notices about unfit and replaced machines have their own sequence in the `fitness` stream. The cursor resumes both streams.

An expired cursor returns `validation_error` and exits 1. With `--json`, stderr carries `code` and `error`. Run `dot_bridge events` to read the history still available. For automation, pipe `--json` output to your program.

## Gateway

```powershell
.\dot_bridge.ps1 serve --host 127.0.0.1 --port 18426 --token-file tokens.txt --force-plane worker
```

The gateway binds `127.0.0.1:18426` by default and refuses to start without a bearer token. A non-loopback `--host` starts with a warning, because the token then travels over plain HTTP.

See [Restart a gateway without a pause](#restart-a-gateway-without-a-pause), [Limit the conversations of one client](#limit-the-conversations-of-one-client) and [Two gateways or two releases on one profile](#two-gateways-or-two-releases-on-one-profile).

Tokens come from `--token-file`, `--token-sha256`, `--token` or `DOT_BRIDGE_HTTP_TOKEN`. They compare as SHA-256 digests in constant time. `PROFILE=TOKEN` pins a token to one profile.

A signed-in loopback provider with one unmapped gateway token also accepts its own profile's current ChatGPT access token.
The gateway checks the configured port and reads the login again on each managed-token mismatch.

### Serve flags

| Flag | Default | Meaning |
| --- | --- | --- |
| `--default-plane` | `worker` | Plane for requests with no `dot:` model slug and no `x-dot-bridge-plane` header. `subagent` needs `--allow-codex-credits`. |
| `--force-plane` | none | A cloud alias and the request header take priority. The flag takes priority over a `dot:` slug and the default. `--dots-only` is the same as `--force-plane room`. `subagent` needs `--allow-codex-credits`. |
| `--fallback-plane` | `none` | Plane tried when the chosen one refuses admission: `none` or `room`. `subagent` is refused. |
| `--allow-codex-credits` | off | Allow the `subagent` plane (Codex credits) as the default or forced plane, in the `x-dot-bridge-plane` header and in the `/mcp` tools. Without it the gateway refuses `subagent` at startup. |
| `--default-model`, `--default-effort` | none | Used when a request names none |
| `--default-context-window N` | none | At least <!--fact:agents.server_context_window_min-->32000<!--/fact-->. The server advertises this default and uses it when requests omit the window. |
| `--standard-context-window` | off | Advertise each model's standard window. Room plane only. |
| `--worker-strategy` | `fork`, `fork_full` | See the strategy table |
| `--worker-max` | 16 | Worker turns running at once for each profile. Live workers stay under twice this. |
| `--worker-turn-timeout` | 14400 | Seconds of server time for one worker turn. Time spent waiting on client tools is not counted. |
| `--tool-deadline` | 7200 | Seconds a paused turn waits for one client tool result |
| `--transcript-window-share` | 0.5 | Share of the worker window that a rebuilt transcript may fill (0.05 to 0.9) |
| `--worker-environment` | `none` | `none`, `managed` or `pc_readonly`. See the cloud environment section. |
| `--worker-pc-root PATH` | `DOT_BRIDGE_PC_ROOT` | `pc_readonly` only: the one folder the worker may read |
| `--allow-environment-header` | off | Honour `x-dot-bridge-environment: managed` for each request. The value `none` needs no permission. |
| `--environment-allow-writes` | off | Managed containers: `/workspace` is writable on every turn |
| `--environment-network` | off | Controls the turn sandbox. The proxy can still work with this flag off. For isolation use `worker_spawn({"name":"check","prompt":"Reply OK","environment":"managed","network":false})`. |
| `--expose-cloud-models` | off | Add a `SLUG-cloud` model for each model: the same model in a managed container |
| `--no-max-models` | off | Hide Max picker entries while keeping explicit effort suffixes available |
| `--usage-passthrough` | off | Experimental usage passthrough. Can block workspace loading and Send. |
| `--desktop-upstream` | `https://chatgpt.com/backend-api` | Base URL for signed-in requests to backend-api for `serve`. Use a trusted HTTPS endpoint or loopback HTTP for offline tests. |
| `--no-reasoning-summaries` | off | Drop worker reasoning summaries instead of streaming them |
| `--dot NAME` | primary | Default Dot for the room plane |
| `--max-body-mib` | 64 | Request body cap, 1 to 256. `--max-body-mb` is a deprecated alias. |
| `--rate-limit-per-minute` | 600 | Requests for each principal each minute. `--rate-limit` is the old name. |
| `--allowed-host` | none | Add a `Host` header value if a proxy changes it. The loopback SSH plan keeps the local value. |
| `--mcp-tool-set` | `workers` | Expose worker tools over HTTP. `full` also exposes account and computer tools. `compute` has the env and compute tools. `legacy` selects the older set. |
| `--mcp-result-root DIR` | none | Permit agent file paths and result writes in a server directory. See [remote transfers](#file-locations-and-remote-transfers). |
| `--allowed-file-root`, `--enable-destructive-tools` | off | Opt in to `/mcp` file tools and destructive tools |
| `--allow-danger-sandbox` | off | Allow dangerous sandbox policies on `aeon_child` |
| `--expose-hidden-models` | off | Mark hidden models visible in the catalog |
| `--log-requests`, `--log-file PATH` | `$CODEX_HOME/.dot_bridge/gateway-access.jsonl` | Redacted JSONL access log. `--log-requests` also logs to stderr. |

Use `dot_bridge gateway --help` for the managed options. Managed gateways accept `none` or `managed` for the worker environment. For read-only PC access use `serve --worker-environment pc_readonly --worker-pc-root PATH`. Stop the gateway before `--rotate-token`. Command-auth clients refresh automatically. Update clients that hold a static token.

### Response headers

Send the request header `X-Dot-Bridge-Limit-Wait: 0` to receive a Dot worker limit refusal immediately.

Every worker response reports what happened.

| Header | Value |
| --- | --- |
| `x-dot-bridge-route` | `dot_worker`, `room`, `project`, `subagent` or `local` (for example, a title shortcut) |
| `x-dot-bridge-billing` | `dot` or `codex`: the credits the route spends. `none` for local titles, replay and local Codex pool refusals before dispatch. The access log has the same `billing` field. |
| `x-dot-bridge-binding` | How the conversation was bound. See the binding table. |
| `x-dot-bridge-usage` | `reported` for measured usage, `estimated` for local room estimates or `pending` when usage is unknown at header time. Room estimates set `usage.estimated`. Chat streams with `stream_options.include_usage` send a usage chunk before `[DONE]`. |
| `x-dot-bridge-confirmed-effort` | The effort the server reported, or `unconfirmed` |
| `x-dot-bridge-context-window` | The window the server reported, or `unconfirmed` |
| `x-dot-bridge-instructions` | How your instructions (the system prompt) reached the worker: `message` was sent with this message, `retained` means that this worker thread already has the same text, `unverified` means that the bridge has no proof. A refusal reports `not_delivered` or `unconfirmed` |
| `x-dot-bridge-worker-generation` | Worker generation. It increases when the history diverges. |
| `x-dot-bridge-billing-basis` | `forked_dot_thread`, `shared_dot_thread`, `client_service_label` or `codex_credits` |
| `x-dot-bridge-environment` | `none`, `managed` or `pc_readonly` |
| `x-dot-bridge-fallback-from`, `-fallback-reason` | Present only when a fallback re-routed the turn |
| `x-dot-bridge-catalog-source` | On catalog responses: where the catalog came from |

`unconfirmed` means the server had not reported the value when the response started. The wait for confirmation is 8 seconds. The request headers `x-dot-bridge-plane`, `x-dot-bridge-effort`, `x-dot-bridge-context-window` and `x-dot-bridge-environment` select per request.

The bridge sends your instructions with the first message of a worker thread. It sends them again when the text changes, after a compaction, and whenever it cannot prove that the thread still has them. The values describe delivery, not whether the model obeys. `acceptance --live` and `doctor --live` check that with a test rule, for an MCP worker and for the gateway.

When a worker pauses for a client tool before reporting counters, the gateway returns `usage: null` and logs `usage_pending: true`. Later counters reflect what the worker reports. They do not establish the cost of each individual tool call.

### Conversation binding

A conversation maps to one worker. The key includes the profile, principal, conversation, agent and lane. The id comes from the first source that exists. While the gateway runs, it archives the worker after the idle time shown. The workers of a gateway that stopped stay open until a later bridge process archives them. See [workers](#dot-worker).

| `x-dot-bridge-binding` | Source of the id | Idle time |
| --- | --- | --- |
| `previous_response` | `previous_response_id` through the local response table. Any supplied conversation id must match. | Original binding lifetime |
| `header` | `thread-id` header, turn metadata `thread_id`, or `session-id` | 24 h |
| `prefix` | Matching history and an outstanding tool call from this worker | 30 min |
| `one_shot` | None. A new binding for each request. | 30 min |

The gateway releases an idle managed binding after 30 minutes. It holds the account's managed fork slot.

A paused turn keeps its billing plane and environment. If the original worker is replaced, resend the full conversation without `previous_response_id`. Requests requiring worker-owned tools cannot use `project_id` or room fallback.

Only hashes, opaque call ids and tool names persist, under `$CODEX_HOME/.dot_bridge/bindings/`. No message content is stored there.

### Tool loop

1. The client replays its whole conversation on each request. The bridge delivers only the new suffix, found by per-item hashes.
2. Each worker tool call becomes a client `function_call` or `custom_tool_call` with a fresh call id. Namespaces from Codex `additional_tools` items are kept.
3. The client runs the tool and sends the `*_call_output`. The bridge routes it by call id to the paused turn, which streams into the next response.
4. A prefix mismatch (edit, rewind or compaction) starts a new generation with a transcript of the input.
5. After a restart, a saved tool pause uses Attach to verify the outstanding request IDs before sending results. Older bindings without a receipt can need a recovery turn.

Limits: a rebuilt transcript is capped by `--transcript-window-share`, one item is cut at 60,000 characters, and media has separate decode limits. Whole tool pairs stay together.

Room response history lives in memory. Worker requests can recover the latest stored response after a restart by supplying the same explicit conversation header. A cache hint alone cannot select a worker. Set `store=false` to skip it. Reasoning summaries stream as reasoning items.

### Catalog and `client_version`

Dot workers and rooms cannot confirm Fast. The picker omits Fast on Dot routes. Omit `service_tier` or use `default` or `auto`. Other values return HTTP 400 with `unsupported_service_tier`, including on room fallback. Codex routes keep their own tiers.

`GET /v1/codex/models` serves the Codex-native catalog. `/wham/models` gates models by `client_version`, so the catalog cache is keyed by home and version. It lives 300 seconds, and an outage fallback retries after 30 seconds.

A request is validated against every catalog that applies. These are the user agent version, the version seen on catalog requests, the detected version and the local `models_cache.json`. A model is refused with `model_not_found` only when no catalog offers it.

Worker and subagent requests use each model's advertised `max_context_window`, with <!--fact:agents.context_window_fallback-->872000<!--/fact--> tokens as the fallback. Pass `--default-context-window` to change the advertised and default value. `--standard-context-window` keeps catalog windows on the room plane only.

### Routes

| Route | Behavior |
| --- | --- |
| `GET /readyz` | Authenticated local readiness. Usable or refreshable credentials return 200. Unavailable or revoked credentials, and expired ones without refresh, return 503 with reasons, `code` and `next`. The response includes refresh status, cache age and worker source count. It includes drift counters, credit policy and cached network timings. The check performs no network probe or refresh. |
| `GET /healthz` | Unauthenticated liveness. Returns `{"status": "ok"}`. |
| `POST /mcp` | Streamable-HTTP MCP JSON-RPC, sharing the stdio dispatcher |
| `DELETE /mcp` | Send `Mcp-Session-Id` with the same principal. Success returns 202. An unknown or expired session returns 404. |
| `GET /v1/models` | Unified models, and the Dots as `dot:NAME` |
| `GET /v1/codex/models`, `/v1/codex/models/all` | Codex-native catalog. The second includes hidden models. |
| `GET /v1/codex/usage` | The own-token `usage_url`: Dot quota as one monthly period, in the shape Codex decodes (see [ChatGPT Desktop acceptance](#chatgpt-desktop-acceptance)) |
| `/backend-api/*` | Signed-in usage passthrough on loopback only. The app supplies its own authentication. Browser Origin requests are refused. See [ChatGPT Desktop acceptance](#chatgpt-desktop-acceptance). |
| `POST /v1/responses` | OpenAI Responses API, JSON and SSE |
| `POST /v1/responses/compact` | Returns 404 |
| `POST /v1/messages` | Messages API, JSON and SSE |
| `POST /v1/messages/count_tokens` | Estimate the input token count |
| `POST /v1/chat/completions` | Chat Completions, JSON and SSE. `dot:NAME` models use the room plane. |
| `GET /v1/analytics`, `GET /v1/quota` | Zero-PII rollups and unified quota |
| `GET /v1/projects`, `GET /v1/projects/ID` | Project sessions |
| `POST /v1/projects/fanout`, `POST /v1/projects/ID/turns` | Project turns in the selected plane. The default plane is `room` (Dot credits). |

For ordinary JSON the server checks the `Host` header against an allowlist, rejects browser `Origin` and `Transfer-Encoding` headers, bounds concurrency (32) and rate-limits each principal. Bodies may use bounded `gzip` or `deflate`. The usage passthrough accepts one chunked encoding without a competing length.

Errors use `{"error": {"message", "type", "code"}}` with `X-Request-Id`. For a service policy refusal, stop on HTTP 400 or a terminal stream error. A stream can report `invalid_prompt` with `reason=cyber_policy`. Terminal HTTP refusals include `X-Should-Retry: false`.

Streams send keep-alive comments. An identified worker Responses request continues after a disconnect. Anonymous requests without retry identity retain disconnect cancellation.

### Gateway checks and streaming

See [Gateway checks, refusal handling and recovery](../../skills/dot-bridge-operator/SKILL.md#gateway-checks-and-streaming).

### Recovery and limits

Provider installers fill missing `request_max_retries = 4`, `stream_max_retries = 6` and `stream_idle_timeout_ms = 90000`. Explicit values, including zero retries, survive reinstall. We tested Codex 0.177.4 on loopback with two request retries and one stream retry. HTTP 503 got six tries. HTTP 429 and idle SSE each got two. The 90-second default leaves room for keep-alives and slow tool starts.

For worker Responses retries, keep the same turn ID, distinct client request ID or `Idempotency-Key`, conversation headers, prompt cache key and body. Use a fresh ID for new work. Session IDs alone cannot distinguish repeated questions. A repeat of a request that still runs waits and gets the same answer.

Without a retry identity, identical requests start independent work unless an eligible hedged stream is still running in the same explicit conversation.
Clients that retry automatically should send the same `Idempotency-Key` or the same session and turn IDs from the first call onward.
A retry key must be present on the original call.
Check uncertain unkeyed work before you submit another request.

Private `.dot_bridge/replay/` receipts include tool arguments and response content. Treat them as sensitive. A full replay uses the original response ID and event sequence for one hour. The bridge periodically removes old receipts.

After a crash, the gateway checks the original worker and turn on retry. It can recover an answer or reattach to running work. It can clear a confirmed non-admission.

Before streaming, an unknown submission returns HTTP 503. Wait for `Retry-After` or `reconcile_after` seconds. Retry with the original identity on the same owner. Use `dot_bridge replay status` to inspect pending work. See [replay](#replay) before clearing a receipt.

The managed lease holder restarts a crashed listener after 0.2 seconds and doubles the delay on repeated failures. Five failures within one minute stop the loop. Check `crash_count` in health and gateway status. Stop and idle update exits stay final.

After three failed upstream operations, that client's affected circuit opens for ten seconds. Check `upstream_circuits` in health or doctor and wait for the reported retry delay. An uncertain mutation needs reconciliation before retry.

ASSUMED pending verification of the observation date and call. Nine sessions coincided with a daily refusal. This count does not establish a concurrency limit.

On the tested Astra catalog, `tool_mode=code_mode_only` sends the client dispatcher and `direct` sends individual tools even when both `features.code_mode` and `features.code_mode_host` are toggled. The gateway uses the tool definitions in the request, including developer `additional_tools`. In Code Mode use `local__functions__exec` with JavaScript input and `local__functions__wait` for yielded cells. The outer dispatcher transports client calls. Worker-local execution remains disabled.

⚠ The room route sends developer instructions, conversation history, client tool definitions and tool results into the Dot's persistent room. See the security section.

---

## MCP agents

<!-- bridge-docs:begin toolsets -->
`dot_bridge mcp` defaults to `workers` and serves 8 tools. The `full` set serves 72: the 8 worker tools (`worker_*` and `bridge_capabilities`), 11 `env_*` tools, 39 `dot_*` tools and 14 `compute_*` tools. Rooted stdio adds `dot_supervise` (73 in all). The HTTP `legacy` set serves 38. The `compute` set serves only the 25 `env_*` and `compute_*` tools, for compute with no Dot worker, with its own server instructions. Run `dot_bridge doctor --probe-mcp --json` for a live count and handshake, after `dot_bridge install-mcp` made the entry.
<!-- bridge-docs:end toolsets -->

Rooted stdio also offers `dot_supervise` in the full set. The `dot_*` tools hide personal fields by default. Where offered, `include_personal=true` opts in for one call. Worker answers and file contents can still contain personal text.

The MCP server uses Dot credits by default. `dot_bridge mcp --allow-codex-credits` is the server-level opt-in for `worker_spawn backend=codex`, `dot_delegate mode=subagent` and `dot_project_run plane=subagent`. No tool argument can turn it on, so a model cannot opt itself in. The server instructions state which of the two applies.

| Tool | Purpose |
| --- | --- |
| `worker_spawn` | Start a named worker. The receipt can show queued or starting work. |
| `worker_wait` | Collect each completion once per session. Check `delivery` for `first`, `reread` in the collecting session or `redelivered` in another session. Claim the result before taking external action. Use `include_text=false` for status and `total_bytes` in UTF-8. Add `verbose=true` for delivery details, `total_chars` and `first_line` up to <!--fact:agents.wait_preview_chars-->160<!--/fact--> characters. Use `worker_result(name="tests", save_to="report.txt")` for the complete answer. `names` filters the roster. `all=true` waits until completion or timeout. Collect any `pending` batch turn numbers on the next poll. With `_meta.progressToken`, receive phases, summary updates, tool names and output previews about once a second. At most `--max-wait-seconds` (<!--fact:agents.wait_s-->30<!--/fact--> s) per call. The server refuses longer waits. Call `worker_wait` again to keep waiting. |
| `worker_result` | Read a page of a finished answer (<!--fact:agents.page_chars-->6000<!--/fact--> characters), one assignment's answer (`name` = assignment), or extract files. HTTP without a result root returns files for the client to write. |
| `worker_send` | Follow up with a worker or a single assignment. <!--fact:agents.turn_rule-->Turn numbers count across the batch.<!--/fact--> Use `interrupt=true` for one member only when the backend supports separate cancellation. |
| `worker_list` | List the profile roster, owners and unread turns. Use `compact=true` for status without previews. |
| `worker_adopt` | Adopt after owner exit or, over HTTP with the same bearer, when the worker is finished and idle. Use the batch name for a batch. |
| `worker_close` | Stop work, archive the remote thread and report `remote_archive`. Adopts a worker whose owner process exited. |
| `bridge_capabilities` | Check backends, models, efforts, windows, limits and workspace roots. Only Codex reports quota windows. Use `refresh=true` to update them. Inspect fork sources, seed state and `server_version`. Use `refresh=true` for cloud readiness. Use `slot_only=true` to poll `managed_slot.free` alone. A capacity refusal can produce `state: cooldown` and `retry_after_s`. |

[`agent_spec.py`](src/dot_bridge/agent_spec.py) defines the defaults, limits, overhead estimates and error codes. It supplies tool descriptions, server instructions and the generated skill blocks. Run `python -m dot_bridge.docs --write` to refresh the manuals and skills. Run `python -m dot_bridge.docs --check` to check coverage.

Compare the skill stamp with `<version>+<spec hash>` from `initialize` (`serverInfo.server_version`), `worker_list` or `bridge_capabilities`. The server checks the skill in its own checkout. A mismatch adds an `advisory`, also on the first `worker_spawn`. Check the installed client copy separately. Restart the MCP server or select MCP servers > dot_bridge > Reconnect.

### `worker_spawn`

| Parameter | Meaning |
| --- | --- |
| `name` | <!--fact:agents.spawn_rule-->Supply `name` and `prompt` for one worker or `assignments` for a batch. Each assignment needs its own name and prompt. A batch can include a shared prompt. Machine assignments start independent workers by name. Other batches take the first assignment name. The bridge keeps its first 58 characters and adds `-batch`.<!--/fact--> Names match `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`. |
| `prompt` | Solo workers need a prompt. Batches can use a shared preamble. |
| `backend` | `dots` (default, Dot credits) or `codex` (Codex credits). `codex` is refused with `codex_credits_disabled` unless the MCP server was started with `--allow-codex-credits`; the refusal says how to opt in. Both backends share a result shape, error codes and paging. On `codex`, `effort_evidence` is `requested`. |
| `assignments` | 1 to <!--fact:agents.assignments-->4<!--/fact--> items of `{name, prompt}` with optional `files`, `model`, `effort`, `context_window` and `ephemeral` (only `true`; `false` is refused). Each item gets its own worker (on `codex`, its own thread), run in parallel except for managed containers. |
| `model`, `effort` | <!--fact:agents.effort_rule-->Check `defaults.model_status` for `gpt-6.2-astra`. After refusal, only omitted models use the next of its class. Explicit effort precedes `--default-effort`, then `DOT_BRIDGE_DEFAULT_EFFORT`, then `catalog_effort_hint`. Fresh `post-install` leaves effort unpinned but upgrades can keep pins. By default, `setup-profile` and remote setup pin `xhigh`. Fallback effort is `medium` when supported, otherwise the first supported effort.<!--/fact--> Check `bridge_capabilities` for valid choices. |
| `files` | Up to <!--fact:agents.input_files-->32<!--/fact--> paths under the result root (no `..`, links or junctions) or inline UTF-8 objects with `path` and `content`. The same limits apply to `worker_send`. Use `data_base64` and `mimeType` for binary data. |
| Assignment inputs | Top-level files go to all workers. Add `assignments[].files` for one worker. Check `assignment_files` in the receipt. Each worker needs unique paths. Private files exclude shared room fallback. |
| `outputs` | Declare relative paths on spawn or send. Text workers return FILE blocks. Managed workers write files under `/workspace`. |
| File sizes | Allow <!--fact:agents.managed_file_mib-->8<!--/fact--> MiB per file and <!--fact:agents.managed_total_mib-->32<!--/fact--> MiB total. The bridge counts decoded bytes. |
| Direct inputs | Path text and inline text share <!--fact:agents.inline_kib-->256<!--/fact--> KiB in UTF-8. Media uses separate limits. The Dot room can retain text on fallback. |
| Managed inputs | A fork receives files at `/workspace/<path>` through EnvironmentService WriteFile, even with `network=false`. On turn one it waits for `/workspace/.dot-bridge-inputs`. Request outputs before release. |
| Upload method | Check `input_route` for the transfer and `route` for the worker. The bridge can archive three or more files of up to 4 MiB each. It verifies the archive before publishing the ready marker. Larger files transfer separately. |
| Staging connection | Check `staging` in the roster for progress. Connection takes up to <!--fact:agents.staging_connect_s-->120<!--/fact--> seconds. |
| Staging step | Allow <!--fact:agents.staging_step_s-->30<!--/fact--> seconds for each directory step, file and marker. |
| Staging total | First-turn uploads have a separate budget of up to <!--fact:agents.staging_total_s-->210<!--/fact--> seconds. Follow-up uploads precede admission. Check `staging_ms`, the UTC `turn_deadline` and `time_left_s` while running. |
| `context_window` | Each Dot worker uses its model's catalog maximum unless you pass a token count or `default` for the standard window. Values below <!--fact:agents.context_window_min-->56000<!--/fact--> return `context_window_too_small`: the worker's preamble needs room, and its size depends on the sign-in and model. Auto-compaction starts at 75% of the configured window. |
| `environment` | `dots` only: `none` (default) or `managed` |
| `allow_writes` | `managed` only. Without it the whole container file system is read-only. |
| `network` | Managed workers use the platform proxy by default. With `false`, the server creates the offline configuration on first use. It verifies isolation before starting the turn. |
| `tailnet` | Managed workers only. The bridge attempts a join after the first turn. Supply an API access token or OAuth client on the operator PC. |
| `timeout_s` (alias `timeout`) | 1 to <!--fact:agents.timeout_max_s-->1800<!--/fact--> seconds. The default is <!--fact:agents.timeout_default_s-->240<!--/fact-->, or <!--fact:agents.timeout_managed_s-->900<!--/fact--> for `environment=managed`. A follow-up inherits the spawn timeout unless you set `timeout_s` on `worker_send`. <!--fact:agents.turn_clock-->The timeout starts at admission or after staging, whichever comes later. It sets an approximate limit on model time. Cancellation and cleanup can take longer.<!--/fact--> <!--fact:agents.startup_rule-->Acquisition and fork use a separate startup budget. First-turn input staging has its own budget.<!--/fact--> |
| `queue_timeout_s` | Set the queue wait separately on spawn or send. Choose 1 to <!--fact:agents.timeout_max_s-->1800<!--/fact--> seconds. The default is <!--fact:agents.queue_default_s-->300<!--/fact--> seconds. Follow-ups inherit the spawn value unless you override it. Expiry returns `queue_timeout`. |
| `request_key` | Spawn and send share keys. Repeat the identical request to check a lost reply. A match returns `replayed: true`. Changed requests can give `request_key_conflict`. For `request_key_retired`, check `key_expires_at`. <!--fact:agents.key_rule-->You cannot reuse a closed worker's key for seven days. This applies to request_key under the same spawn name.<!--/fact--> |
| `expect_input` | Request a first-turn question on a spawn or assignment. Managed batches with multiple assignments reject this option. Spawn each question separately. |
| `workspace`, `workspace_root`, `service_tier` | Dot accepts `workspace=off` without a root and `service_tier=default` or `auto`. Use Codex for workspace access or other tiers. |

A spawn receipt can show `route: null` while the worker starts. Verify settings after the turn finishes. Batch receipts show `turn_scope=batch`. <!--fact:agents.turn_rule-->Turn numbers count across the batch.<!--/fact--> The roster gives each worker's `billing` as `dot` or `codex`.

- Use `verbose=true` with `worker_wait` or `worker_result` to check `settings.requested`, `settings.confirmed` and `settings.route`. <!--fact:agents.window_rule-->The bridge sets `context_window_mismatch` only when the confirmed window falls below 90% of the request. A window of exactly 90% passes. An unconfirmed window remains unknown.<!--/fact-->
- Compact answers show `confirmed`. With `timing: buffered`, treat missing durations as unknown. For example, `gpt-6.2-astra/high ok window 828400` confirms the effort. A rejected model gives `unconfirmed`. Missing effort evidence gives `? effort unverified`.
- The `effort_evidence` field distinguishes a switch (`configuration_update`) from the original thread setting (`thread_default`). The bridge reads that setting with `ReadThread` when it creates the fork. Other values include `unchanged_since_confirmed` and `unverified`. The initial count in `fork_inherited_turns` stays fixed.

Send to the batch with `worker_send` or address one worker with `worker_send name=NAME`. Use `worker_wait names=[NAME]` for that worker's answers. Check `assignments[].confirmed` for each helper. Each row reports status and available timing. For different efforts the roster shows `effort: mixed` and an `assignments` map.

A wait can deliver a helper while others run. Global, batch and helper waits share one inbox per session. Use `all=true` on the first wait for a complete batch, subject to timeout. Use `worker_result` to reread a finished batch.

For a PDF, send up to 40 pages per file. Keep all converted media within 40 parts and 64 million pixels.
For `media_too_large`, check the reported budget and split the input across calls.
ASSUMED for planning, 36 rendered pages can add about 64,456 tokens per recipient at one token per 32 by 32 patch plus 520 text tokens.

For `input_upload_failed`, inspect the upload phase, path and `next_call`. Verify admission before retrying.
If `inputs_used=false`, the answer came before the files were ready. Check `input_note`.
After cancellation, `input_commit=uncertain` means the marker write may have succeeded.

A committed upload alone does not prove that the worker read the inputs.
For `instructions_unconfirmed`, `admission_unknown` or `stream_lost`, inspect the original turn. Avoid duplicate submissions.

Use verbose receipts to check `delivery` on each completion. Fresh entries show `first` and the wait summary shows `collected`. After confirmation, the collecting session sees `reread` with `legacy_delivery=redelivered`. Another session or a pending or interrupted receipt can give `redelivered`. Redelivery takes precedence over rereads. Check `first_delivered_at`, `first_delivered_by` and `delivery_pending` before acting.

A plain result read leaves delivery unchanged. Use `worker_result` with `ack=true` to collect it.
A short wait can collect a turn without displaying its answer. For `unread_results`, follow the pinned reads through the last page.
Check each batch member and export outstanding files before closing.

For an exclusive claim, also set `expected_completion_id` to the returned `completion_id`. Act only on `claimed=true`. A lost reply preserves the claim. Check `claimed_by` and `claimed_at` before manual recovery.

A prior member claim blocks a batch claim. Confirm an interruption and its recovered answer separately. They share one claim.

Set `interrupt=true` to replace a queued follow-up. An interrupted managed upload releases the container. Check `worker_wait` for the cancelled turn and any numbered `follow_up: dropped` result. For `cleanup_pending`, follow `retry_advice` after `retry_after_s` seconds.

To correct one direct member, use `worker_send(name="tests", interrupt=true, message="Check again")`. This keeps the thread.
For fresh history, collect its unread answers and call `worker_close(name="tests")`.
Wait for queued broadcasts first. Use the batch name for managed or shared room cancellation.

If close returns `stopping`, repeat it with `expected_generation_id`. Reuse a name only after `name_free=true`.
Start new work with a fresh key. Address the remaining workers individually.
For a verified rejection before admission, use `worker_close(name="tests", release_rejected=true)`.

For example, send a follow-up to the `tests` assignment in a batch named `build`.
Use `worker_send({"name":"tests","message":"Check empty input."})` and keep the returned turn number.
If the reply identifies turn 3, request `worker_result({"name":"tests","turn":3,"extract_files":true})` after completion.
A wait can report the parent batch name. Match the turn before you extract files.

For HTTP `/mcp`, echo the `Mcp-Session-Id` returned by `initialize` to retain the client name and version in `owner_host`. Send `Accept: application/json, text/event-stream` and `params._meta.progressToken` on `worker_wait` for per-assignment progress before the final reply. In `bridge_capabilities`, `defaults.effort.value` overrides `catalog_effort_hint` unless you specify an effort.

Without `serve --mcp-result-root DIR`, HTTP `worker_result(name="tests", extract_files=true)` returns `structuredContent.files` with `path`, `content`, `bytes` and `sha256` for each file. Decode `content` when `encoding` is `base64`.

The combined limit before base64 encoding is <!--fact:agents.http_extract_mib-->1<!--/fact--> MiB. `dest` prefixes the paths. Check them against your local workspace before writing. Path inputs and `save_to` require a server root. Check `bridge_capabilities.workspace_roots` before writing. Server writes report the selected `result_root`.

Read worker text from `structuredContent.text` or the `text` field of each ready row in `worker_wait`. The first `content` block repeats the text. One metadata line follows. Check `structuredContent` if the client hides the text block.

By default, `worker_result save_to=PATH` writes the whole answer. A positive `offset` or a `limit` sets `save_scope: page_only`. Check `eof` after each save.

When false, pass `next_offset` as `offset` with a new output path. Even `eof=true` only confirms the end. Omit both parameters for `save_scope: full_answer`. To save a draft after a timeout, call `worker_result` with `save_to` and `allow_partial=true`.

For `extract_files=true`, close each `=== FILE: relative/path ===` block with `=== END FILE ===`, or use a closed fence with a path label. To end a file without a final newline, close it with `=== END FILE (no final newline) ===`. The bridge preserves line endings, blank lines and literal fences inside FILE blocks. An incomplete block prevents extraction even with `allow_partial=true`. Use base64 for binary files and literal FILE markers. Each receipt includes a `source_span` with the helper name and character offsets (start inclusive, end exclusive).

Use `worker_result(name="tests", member_turn=2)` for that assignment's second turn. Omit `turn` and `snapshot`.

Batch extraction lists paths absent from the current file set in `omitted_from_earlier_turns`.
If another member supplies the same path, the list can omit a member's version.
Read that member's original turn separately. Use a distinct `dest` for each version.

To copy an attached image, put `@input photo.png` alone in a base64 block. Use the exact input path.

For a text worker, inspect `missing_outputs` on `outputs_incomplete`. Resolve conflicting FILE paths. Follow the proposed repair once for the complete set.

`unchanged_since_turn` identifies turns with matching file bytes. Managed files also need matching modification times.
Use `require_fresh=true` with `extract_files=true` or `export_artifacts=true`. Omit `save_to`.
The bridge refuses unchanged or undeclared files and paths in `stale_outputs` or `freshness_unknown` before writing.

Inputs and writes use the first local MCP workspace root. Select another with `root_index` (zero-based in `bridge_capabilities.workspace_roots`). Use exact relative input paths with forward slashes. Clients without roots use `mcp --result-root DIR` or the working directory. Absolute output paths, `..`, links and reparse points, `.git` and reserved Windows names are refused (`result_file_refused`); an existing file is kept unless `overwrite=true`. The reply lists each file with `bytes` and `sha256` and omits the text.

After a stdio crash, the next agent call reclaims orphaned workers through the adoption path when the profile, host name and initialization `_meta.sessionId` match. Codex may also supply `CODEX_THREAD_ID`. Only a digest is stored. Without a stable session identifier, inspect `worker_list` and use `worker_adopt` explicitly. A live lease prevents adoption.

Adoption and result reads check the saved submission against the exact remote turn. Look for `recovered=true` on a recovered answer. A missing turn alone cannot prove rejection. Never resend while `submission=unknown`. Check `next_call` and `retry_safe`.

An authenticated HTTP session DELETE or one hour of inactivity starts draining the session. A gateway shutdown detaches workers without a container so a new process can resume their history. The janitor archives idle forks that nobody adopts. Managed workers must release the fork slot.

`worker_close` archives each fork and reports `remote_archive` as `confirmed`, `not_needed`, `pending` or `failed`. For a managed container it also reports `container: stopped` after the server confirms it. For `remote_archive: pending` or `status: cleanup_pending`, check `worker_list`. A fork or its slot can still need cleanup. Follow `retry_advice`. Repeat close after `retry_after_s`.

A missing row cannot confirm a stop. For `unknown` or `ambiguous`, inspect the fork warning. If close reports `uncertain_members`, call `worker_wait` before closing again.

When a profile has no fork source, `auto` tries `prewarm_orbit` first and then the Dot room. Concurrent sessions share the profile lock and reuse the source. Select `auto` (default), `prewarm`, `room` or `off` with `mcp --fork-seed` or `DOT_BRIDGE_FORK_SEED`. `bridge_capabilities` reports `fork_sources`, `fork_seed` and `cloud_configs`. A room fallback reports `guarantees.model` and `guarantees.effort` as false. Check `effort_source` for the requested or default effort.

Dot workers without an environment answer from the prompt and files. Use `environment=managed` to run commands. <!--fact:agents.readiness_rule-->inputs_ready covers file staging only. It can be true before startup when you send no files. Before execution, check worker_list. Wait for exec_ready=true and inputs_ready=true.<!--/fact--> Check `env_status` before direct `env_exec`.

For incomplete managed outputs, check `missing_outputs`. Poll `worker_list` during adoption. Follow the latest `next_call`.
Answer current questions and read outstanding replies. Keep the generation and any requested outputs in the call.

For a partial export, use the proposed `export_artifacts=true`, `allow_partial=true` and `inline_artifacts=false`. Omit `ack`.
Keep the proposed `dest`. With `unpublished_only=true`, export one member and turn.
The bridge skips paths with matching export receipts. Verify `written` and check the files on disk.

For a destination conflict, choose a fresh `dest`. Use `overwrite=true` only to replace existing files.
For a retry template, supply the original fields in `required`. Never repeat a submission with an uncertain outcome.

To give up missing files, use the exact proposed `worker_close` call. Keep `expected_generation_id` and the `abandon` list.
The bridge checks for late files before close. Do not combine `abandon` with `discard_unread`.

Use `worker_adopt` after owner exit. Use `worker_result` with `export_artifacts=true` for the verified files. Use `strip_prefix` to remove a matching folder prefix. Batch exports keep assignment folders.

A `setup_warning` identifies incomplete setup even on a completed turn. Worker usage includes cached input and excludes the coordinator.

The roster's `workspace` describes local callbacks. HTTP Codex workspace reads require both credit opt-in and `serve --allowed-file-root DIR`. The directory bounds `workspace_root` on spawn and follow-up. The separate `--mcp-result-root` controls input paths and result writes.

Records live under `$CODEX_HOME/.dot_bridge/agents` until close. Close receipts and retired key hashes remain for seven days. Only the owner can control a worker. A session runs at most eight workers at once (each assignment is one worker; completed open workers do not count). Each new MCP process starts a fresh inbox, and `worker_list` shows the profile roster.

Read the [capabilities index](../../skills/CAPABILITIES.md) and the [skills catalog](../../skills/README.md).
The [delegation skill](../../skills/dot-bridge/SKILL.md) covers the worker lifecycle.

### Maintain the reference

Use PowerShell 7.5 or later and Python 3.13. Run these commands from the ToolKit root.

```sh
uv sync --project scripts/dot_bridge --locked --python 3.13
uv run --project scripts/dot_bridge --frozen --offline --no-sync python -I -B -m dot_bridge.docs --write
uv run --project scripts/dot_bridge --frozen --offline --no-sync python -I -B -m dot_bridge.docs --check
```

The gate only checks. Update the owning recipe and registry before regeneration.
[The extractor](src/dot_bridge/doc_spec.py) reads the parser, PowerShell metadata, routes and tool advertisements.
[The audit](src/dot_bridge/doc_audit.py) checks reviewed declarations against [the contract](src/dot_bridge/doc_contract.json).
Use the [mutation tests](tests/test_docs.py) to check failures.

### Full set groups

<!-- bridge-docs:begin toolgroups -->
| Group | Tools |
| --- | --- |
| Messaging | `dot_list`, `dot_send`, `dot_read`, `dot_react`, `dot_mark_read`, `dot_upload_file`, `dot_download_file` |
| Elicitations | `dot_elicitation_get`, `dot_elicitation_respond` |
| Orchestration | `dot_threads`, `dot_start_thread`, `dot_computers`, `dot_computer_action`, `dot_cloud_computer_status`, `dot_cloud_computer_action`, `dot_runtime_action`, `dot_automations`, `dot_automation_action`, `dot_activity`, `dot_plugins`, `dot_usage`, `dot_models`, `dot_quota`, `dot_analytics` |
| Projects | `dot_project_run`, `dot_project_fanout`, `dot_project_list`, `dot_project_status`, `dot_project_reset`, `dot_project_archive` |
| Delegation | `dot_delegate`, `dot_delegate_status`, `dot_delegate_wait_any`, `dot_delegate_cancel`, `dot_delegate_list` |
| Supervision (rooted stdio only) | `dot_supervise` |
| Local executor | `dot_exec_agents`, `dot_exec_activity`, `dot_exec_command_output`, `dot_exec_kill` |
| Environments | `env_start`, `env_status`, `env_exec`, `env_read`, `env_write`, `env_stop`, `env_ls`, `env_push`, `env_pull`, `env_info`, `env_history` |
| Compute | `compute_up`, `compute_list`, `compute_status`, `compute_exec`, `compute_job`, `compute_push`, `compute_pull`, `compute_back`, `compute_away`, `compute_extend`, `compute_replace`, `compute_down`, `compute_checkpoint`, `compute_reap` |

The full set lists `env_start` and `env_stop` even when the server blocks mutations. Full stdio allows mutations by default. To block them, start `dot_bridge mcp --tool-set full --disable-destructive-tools`. To restore access, restart stdio without that flag.

HTTP blocks mutations by default. To allow them, start `dot_bridge serve --mcp-tool-set full --enable-destructive-tools`. The `compute` set follows the same rule with `--tool-set compute` and `--mcp-tool-set compute`.

On HTTP these tools require `--enable-destructive-tools`:

- `dot_elicitation_respond`, `dot_computer_action`, `dot_cloud_computer_action`, `dot_automation_action`, `dot_project_reset`, `dot_project_archive`, `dot_delegate_cancel` and `dot_exec_kill`
- `env_start`, `env_exec`, `env_write`, `env_stop`, `env_push` and `env_pull`
- `compute_up`, `compute_exec`, `compute_job`, `compute_push`, `compute_pull`, `compute_away`, `compute_extend`, `compute_replace`, `compute_down`, `compute_checkpoint` and `compute_reap`
<!-- bridge-docs:end toolgroups -->

A `dot_supervise` tool appears on stdio only when `DOT_BRIDGE_WORKSPACE_ROOT` names an existing absolute folder. `dot_start_thread` is onboarding-only on some accounts and may be refused.

On `serve`, `--allowed-file-root` enables local file tools and `--mcp-result-root` enables path-based agent file inputs and server-side result writes.

---

## Cloud environments

On leased machines, use `dot_bridge compute each -- uptime` to check every lease and
`dot_bridge compute copy dev.dbr:/workspace/data ./data` to bring a result back to this PC.

Choose where to run your commands.

- The Dot has its own workspace. Reach it with `--target dot-workspace`. Workers cannot use it.
- Bridge limit: one container fork per workspace member across profiles for the bridge host's OS user. Both `worker_spawn environment=managed` and `dot_bridge env start` use this slot. This cap is ours: in a probe the service started two forks for each of two members at once. See the [forkprobe results](naming/spec/COMPUTE-ONLY.md#31-fork-capacity-forkprobe-dogf93).
- The bridge tracks a separate draft slot for each owned configuration. Use `dot_bridge env start --draft` to run commands without a model. Stop the draft with `dot_bridge env stop --worker HANDLE`.

`managed_slot.free` reports fork capacity only. A busy fork can leave room for a draft.
`dot_bridge configuration pool add 1` creates a persistent configuration. Stop its leases before removal.

### Parallel workers on a leased machine

1. Use one signed-in profile throughout. The machine uses its worker gateway and the local client can keep its selected provider. The PC needs OpenSSH. For the first lease, prepare the private image as described in [Standalone compute and checkpoints](#standalone-compute-and-checkpoints).
2. Run `dot_bridge compute up dev --json`. Without a tailnet credential, the guest starts without enrollment. Supply a credential for persistent enrollment. Save the handle. Wait for `state=ready`. If admission is incomplete, follow `next_argv` on the same lease.
3. Run `dot_bridge machine add dev --lease dev --install-client --json` to install the pinned client and companion and check the tunnel. Omit `--install-client` when both programs are already installed. If the reply has `registered=true` and `ready=false`, follow its repair and repeat `dot_bridge machine check dev --json`. Continue when `ready=true`.
4. From PowerShell in the local project directory, stage the input first with `dot_bridge compute copy . dev.dbr:/workspace/project`. Use a fresh destination and check the copy succeeded. Give each assignment /workspace/project as its absolute input path. Under /workspace/outputs, give each one its own output directory. Enter the following call in the MCP client with the workers or full tool set. One call starts up to four independently named workers in their own default folders on the registered machine.

   `worker_spawn(environment="machine", machine="dev", request_key="run-1", assignments=[{"name":"build","prompt":"Build the project in /workspace/project. Save results under /workspace/outputs/build."},{"name":"review","prompt":"Review the design in /workspace/project. Save results under /workspace/outputs/review."},{"name":"test","prompt":"Run the tests in /workspace/project. Save results under /workspace/outputs/test."},{"name":"docs","prompt":"Check the documentation in /workspace/project. Save results under /workspace/outputs/docs."}])`

   Include those paths in each prompt. Omit the batch name and workdir. The folders share the machine user's permissions. The receipt lists each submission and a wait call for the accepted names. Repeat a lost reply with the same assignments and request key. Read, send to or close each worker by its own name.
5. Save the files you want to keep. Checkpoints cover declared paths under `/workspace`, so have workers write their deliverables there. After collecting the results, close the workers, run `dot_bridge machine remove dev` and then `dot_bridge compute down dev --json`.

A forked worker normally has no environment. The client's tools are its only tools. Three modes change that, and in each the worker uses its own built-in tools, so client tools are not registered.

| Mode | Where the worker's tools run | How to select it |
| --- | --- | --- |
| `none` | Nowhere. Client tools only. | Default, or the header `x-dot-bridge-environment: none` |
| `managed` | A private Linux container (user `agent`, `/workspace`). It provisions on the first turn. | `worker_spawn environment=managed`, `serve --worker-environment managed`, a `SLUG-cloud` model, or the `x-dot-bridge-environment` header |
| `pc_readonly` | This PC, through the desktop exec-server relay. Read-only, outside the Plane 3 recorder. | `serve --worker-environment pc_readonly --worker-pc-root PATH` only |

`dot_workspace` is not available for workers. A fork cannot attach the Dot's own workspace, so the request fails with `environment_unsupported`. Reach that workspace with `env --target dot-workspace` instead.

**Long tool loops.** The bridge sends `model_auto_compact_token_limit` at 75% of each configured window. The `context` report includes request count, `context_tokens`, first and peak input, and cumulative usage across requests. The bridge counts `compactions` from `threadCompacted`, compaction items or a sharp drop in input.

After a managed turn compacts, the next turn starts with a recap of the first and latest turns. The local record keeps truncated prompts for this purpose. Check `recap_chars` for the recap size. The bridge flags `context_reset` if initial input falls below 60% of the previous compacting turn's final context. This check excludes compaction before the first request.

With writes enabled, the managed preamble asks the worker to keep state in `/workspace/NOTES.md`. Read up to about 512 KB per command, less to save tokens. For larger reads, check the middle with a separate range read. See the output check in `TOOL-93`.

**Fork reservation.** Profiles of the same OS user share a fork reservation for the workspace member under `~/.dot_bridge/compute/members/{member}/{account}/fork/`. An unresolved member or outstanding legacy claim uses the workspace reservation. Each owned draft configuration has a separate slot. The lock records the client, session prefix, process ID, worker and time. Close releases the lock after a confirmed stop. Otherwise the lock enters `stopping`.

Owner exit alone cannot release a reservation. Run `dot_bridge doctor` to inspect the holder. Run `dot_bridge env gc` to check for orphans. The bridge checks ownership, local references and remote inventory before release. If a check fails, inspect `blocked_check`. Keep the reservation files.

Each slot has its own `cloud-cooldown.json`. A capacity refusal starts a delay of <!--fact:agents.cooldown_s-->5 to 600<!--/fact--> seconds. Repeated refusals can double the delay. Successful provisioning clears the refusal. Closing a worker alone starts no delay.

Check `settings.confirmed` for the effective context window. A catalog limit of <!--fact:agents.context_window_fallback-->872000<!--/fact--> with a 95 percent allowance gives <!--fact:agents.context_window_fallback_effective-->828400<!--/fact--> tokens. Queue time and container setup add to worker time. After close, check `managed_slot.free` with `bridge_capabilities(refresh=true)`. A cooldown can persist.

**Writes.** By default the sandbox makes the entire container read-only, including `/tmp` and `~`. To install tools, enable `allow_writes` or `--environment-allow-writes`. The bridge requests workspace writes on each turn and sets `SANDBOX_MODE_WORKSPACE_WRITE` on the thread through `UpdateConfig`. Check `environment_config.thread_sandbox` for `workspace_write` or `refused:<code>`.

If `/workspace` becomes read-only, the preamble directs the worker to stop with `WRITE_ACCESS_LOST`. Check the result for `write_access_lost`. The cause of the observed failure remains uncertain.

**Network.** The online configuration can still reach the egress proxy through `HTTP_PROXY`, `HTTPS_PROXY` or `ALL_PROXY` when `network_access` is off. The gateway flag `--environment-network` controls the turn policy and preamble only.

For network isolation use `worker_spawn environment=managed network=false`. The built-in offline configuration has `network_policy: disabled`, no install script and no start skill. It creates the default offline configuration on first use. Here `offline` means that the worker has no network. `compute list --offline` means something else: it reads only local records. You can prepare it with `dot_bridge configuration offline create` or select one through `DOT_BRIDGE_CLOUD_ENV_CONFIG_OFFLINE`. If verification fails, the spawn fails.

Overrides must match the selected identity, owner, disabled network and ready state. This check permits other setup scripts and skills.

The platform can still supply proxy variables such as `https_proxy` and a `GH_TOKEN` in the offline container. The bridge sets neither. Treat credentials as sensitive. `network=false` verifies the platform's disabled network policy at fork time. It does not scrub environment variables or independently test egress on every run. The proxy may acknowledge CONNECT and refuse data during TLS. Bridge file transfers use the platform control service and remain available.

`pc_readonly` needs one explicit project folder. The bridge refuses a drive root, the home folder, any folder above it, and any folder that holds or sits inside `CODEX_HOME` or `~/.ssh` (`pc_root_refused`). The bridge requests a read-only sandbox. Live enforcement by the ChatGPT Desktop exec-server remains unverified (`TOOL-58`).

Managed assignments queue in order across batches and spawns. Each profile allows <!--fact:agents.managed_jobs-->8<!--/fact--> live managed jobs and <!--fact:agents.managed_queue_mib-->64<!--/fact--> MiB of input. Queued follow-ups count towards both limits. Excess requests return `busy`.

The queue is shared across processes. `worker_list` shows `assignment_status`, `queue_position` and `retry_after_s`. Set `queue_timeout_s` for the managed queue and fork capacity waits. Startup can reach its own deadline first. Check `queue_reason` and `queued_s` in `worker_list`.

A missing cloud configuration builds in the background during `preparing cloud environment`. This creates the private configuration `dot-bridge cloud worker`. It outlives the worker. `dot_bridge configuration delete "dot-bridge cloud worker" --default-configuration` removes it. A failed build reports `cloud_env_config_error`. <!--fact:agents.turn_clock-->The timeout starts at admission or after staging, whichever comes later. It sets an approximate limit on model time. Cancellation and cleanup can take longer.<!--/fact-->

Each managed batch assignment can release its container after the bridge verifies its required outputs. A single worker keeps the container for follow-ups until another job needs the slot or you close it. After release, read saved results with `worker_result` and spawn a fresh worker for more work. Busy managed requests through the provider API can return HTTP 429. The MCP queue also applies to `/mcp` over HTTP.

**Worker setup.** The default online selection is the private [dot-bridge cloud worker](cloud_worker/README.md) configuration. Check `settings.confirmed.*.environment_config` for `cwd`, `source`, the configuration hash in `config` (eight characters) and the name when available. A base fallback shows `config: asenvcfg_base` and `fallback: true`. Check `detail` for the reason.

A fork inherits the source thread's skill list. The bridge supplies the start skill and paths to `~/.agents/skills/cloud-worker-ops/SKILL.md` and `~/.agents/skills/tailbridge/SKILL.md` in the preamble. After the first turn it runs `bootstrap` and `cw-session-start` for the bridge environment. Check `environment_setup` and `setup_warning`.

During startup, `connecting` describes the container connection. Check `retry_after_s` before the next poll. The network policy is a separate setting.
After close, check `container: stopped` and the slot state. A confirmed archive alone cannot prove the container stopped.

### Direct `env` commands

| I want to | Use this |
| --- | --- |
| Run one command on a retained container | `dot_bridge env exec --worker HANDLE -- make test`. A standalone `env start --draft` takes a draft slot and runs commands without model turns. |
| Run a control job and several workers side by side (#117) | For shell jobs, use one standalone draft per free owned worker configuration. For model turns, use `environment="machine"` with named assignments on a registered lease. Each worker gets its own folder. Give a timing job a separately named lease for its own guest resources. Managed fork workers still queue and can release their containers after a turn. [Parallel worker setup](#parallel-workers-on-a-leased-machine) |
| Choose CPU, RAM and disk (#116) | Request a UML guest with `dot_bridge compute up dev --size 4v24g53d`. Admission checks what fits. A managed fork has no size selector. Inspect its actual limits with `dot_bridge env exec --worker HANDLE -- cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/memory.max`. Neither route guarantees a particular physical CPU model. |
| Keep outputs after release (#118) | For a managed container, pull files before release. On a lease, write under `/workspace/outputs` or declare workspace-relative paths with `compute up --output`. Run `dot_bridge compute checkpoint dev --json` and verify the local ZIP. A checkpoint saves declared files. Whole-disk restore, shared named volumes and persistent Docker caches across lease retirement remain open. |
| Disconnect from a long shell job and return (#120) | For a batch job on a ready lease, run `dot_bridge compute job start dev --name check -- uname -s`. Read its [log or exit code](#run-a-long-job-on-a-lease) after reconnecting. For an interactive shell, use `dot_bridge compute attach dev` and detach with Ctrl-B then D. On a retained managed container, redirect the output and save the exit code in a file. |
| Sync a tree or copy between machines (#121) | Copy a tree from a lease with `dot_bridge compute copy dev.dbr:/workspace/data ./data`. Repeat the command after an interruption. See [Copy a file or directory](#copy-a-file-or-directory) for remote destinations. Use rsync over lease SSH for ongoing synchronization with exclusions. A managed container supports single files through `env push` and `env pull`. |
| Stage a project, build it and collect results (#122) | Copy the local project to a ready lease with `dot_bridge compute copy ./project dev.dbr:/workspace/project`. Build it with `dot_bridge compute ssh dev -- make -C /workspace/project test`, then copy the result directory back. For a managed container, push an archive, unpack and build it there, then pull the results. |
| Inspect Docker or choose its storage (#126) | Inspect the default daemon with `dot_bridge env info --worker HANDLE --docker`. For separate storage, lease a guest with `dot_bridge compute up NAME`. See [Docker and packages in a managed container](#docker-and-packages-in-a-managed-container) for build results and `env docker configure`. |

```powershell
.\dot_bridge.ps1 env exec --worker my-agent -- python3 -m unittest -q
.\dot_bridge.ps1 env push .\data.bin /workspace/data.bin --worker my-agent
.\dot_bridge.ps1 env status --target dot-workspace
.\dot_bridge.ps1 env history
```

`env status|info|exec|read|write|ls|push|pull|history` uses no model turn. History reads the local log. Transfers can make several service calls.

The target is a managed worker's container or the Dot's own workspace (`--target dot-workspace`). Use `--worker` with an environment handle, an agent name, a worker key or a key-hash prefix. For `pc`, use `status`, `info` or `dot_bridge env preflight --target pc`. These checks run no command on the PC. Exec, read and write there would bypass the desktop guard and the recorder.

| Limit | Value |
| --- | --- |
| Output cap | <!--fact:env.output_cap_kib-->64<!--/fact--> KiB default, <!--fact:env.output_cap_max_mib-->8<!--/fact--> MiB maximum (`--output-bytes-cap`) |
| Command timeout | 1000 to <!--fact:env.timeout_ms_max-->600000<!--/fact--> ms, default <!--fact:env.timeout_ms_default-->60000<!--/fact--> (`--timeout-ms`) |
| One `WriteFile` or `ReadFile` call | MEASURED. Both calls passed at 32 and 47 MiB. At 48 MiB the write returned 413 and the read returned 500. |
| `push` and `pull` | 4 MiB parts. The whole file's size and sha256 are verified. |
| Writes | Through a partial file, verified by sha256, then renamed |

Exec, read, write, list and transfers use audited operations. Status, info, history and early refusals can skip this log. Each audited call appends a zero-PII row to `$CODEX_HOME/.dot_bridge/env/audit.jsonl`: the verb, target kind, hashes, exit code, bytes and duration. The MCP `full` set adds the `env_*` tools listed in [Full set groups](#full-set-groups). From Git Bash, set `MSYS_NO_PATHCONV=1` so a remote path such as `/workspace` arrives unchanged.

### Managed container inventory

MEASURED with `ExecuteCommand`. The direct output cap accepted 1 MiB and rejected 1 MiB plus one byte and 8 MiB. Use a file for larger logs. The table above gives bridge validation bounds.

MEASURED with `ExecuteCommand`. With `timeout_ms=960000` on a direct service call, a 15-minute job finished in 903.619 seconds. With a ten-minute timeout, it returned 124.

ASSUMED for planning. The table preserves an older inventory sample (original date and call unverified). Check the selected image with `dot_bridge env info --worker HANDLE`.

| | Managed container | Dot workspace |
| --- | --- | --- |
| OS, kernel | Debian 13, 6.18 | Debian 13, 6.18 |
| CPU | AMD EPYC 7763, 4 CPUs by cgroup | Intel Xeon Platinum 8573C, 9 visible |
| Memory | 16 GiB limit | 9.7 GiB |
| Storage | 32 GB overlay, 30 GB free | 63 GB persistent `/workspace`, 57 GB free |
| Languages | Python 3.12 with uv 0.13, Node 24 with npm 11, OpenJDK 21 | Python 3.12 with uv, Node 24, OpenJDK 21 |
| Build tools | git 2.56, gcc and g++ 14, make, Docker CLI 29 | git, gcc 14, make. No Docker. |
| Missing | cmake, go, rust | cmake, go, rust |
| User | `agent` (uid 1000), no sudo, no capabilities | `agent` |
| Egress | Proxied. A request to pypi answered 200 only at the 8 s timeout. | HTTP 200 in 7.3 s |
| Speed | sha256 of 2M updates in 0.17 s. Sum to 10M in 0.70 s. | 0.12 s and 0.74 s |
| Reachable by | A managed worker, and `env --worker` | The Dot's own threads, and `env --target dot-workspace` |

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

See [managed container build limits](../../skills/dot-bridge-compute/SKILL.md#docker-and-packages-in-a-managed-container).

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

### Cloud worker environment (dot-bridge cloud worker)

Ordinary env and pool drafts also start on a configuration that an earlier release published. To enable compute on a configuration, run `dot_bridge configuration verify --compute-configuration NAME` and use its guarded update command to publish the compute manifest.

An unavailable explicit selection blocks admission. The implicit default can fall back to the base image. Check `source` and `fallback`. For stale content, run `dot_bridge configuration update` (usually 80 to 140 seconds).

With a signed-in account, `post-install` offers this update only for a verified private configuration that matches a published bridge release. It checks the revision again before writing. Review custom changes before running a manual update, which replaces the installer and start skill.

Only interactive confirmation starts the offered cloud build. With `--yes` or JSON output, the offer stays pending. Exit 11 applies when local setup needs confirmation. The snapshot build uses the configuration's draft slot. Verify the snapshot before retrying.

Run `dot_bridge configuration show` to compare the local specification with the selected environment. Use `dot_bridge configuration verify` to check for drift. The snapshot adds Go, Rust, build tools and skills. Run `cw-session-start --status` inside the worker to check setup. See the [environment sources and build steps](cloud_worker/README.md).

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

### Tailnet (opt-in)

A managed worker can join the operator's tailnet. This is off by default. Request it with `worker_spawn ... environment=managed tailnet=true`, or join a running worker with `dot_bridge tailnet join --worker NAME`.

```powershell
.\dot_bridge.ps1 tailnet status --tailscale-credential-file FILE --live
.\dot_bridge.ps1 tailnet join --worker my-agent --tailscale-credential-file FILE
.\dot_bridge.ps1 tailnet ssh --worker my-agent --tailscale-credential-file FILE -- hostname
dot_bridge tailnet scp --worker my-agent -- input.txt :/workspace/input.txt
dot_bridge tailnet scp --worker my-agent -- :/workspace/report.txt report.txt
.\dot_bridge.ps1 tailnet leave --worker my-agent --tailscale-credential-file FILE
.\dot_bridge.ps1 tailnet reap --tailscale-credential-file FILE --dry-run
```

Requirements:

- The tailnet policy defines `tag:dot-cloud-workers`. The tag should be reached and never reaching: it must not open connections to admin devices.
- Keep one UTF-8 credential file on the operator PC. The bridge uses it only locally. Use `--tailscale-credential-file FILE` or the existing `--tailscale-oauth-file FILE`.
- For an API access token, open Tailscale Settings, then Keys, then Generate access token. Choose 1 to 90 days. Save the token alone or on an `api_key=` line. It grants your role's full API rights.
- Run `dot_bridge tailnet setup --tailscale-credential-file FILE --dry-run --json`. Review the proposed `tagOwners` entry. Replace `--dry-run` with `--yes` to apply it. OAuth setup needs `policy_file` access. A ready policy does not establish join or cleanup permissions. If setup cannot preserve HuJSON or check the policy version, add the suggested line by hand.
- For least privilege, open Trust credentials, then Credential, then OAuth, then Generate credential. Grant `auth_keys` and `devices:core` write access only for `tag:dot-cloud-workers`. Save `client_id=` and `client_secret=` on separate lines. You may revoke the API token after setup. Keep a valid credential for join, leave and reap.
- For `worker_spawn tailnet=true`, set `DOT_BRIDGE_TS_CREDENTIAL_FILE` on the MCP server. The bridge also accepts `DOT_BRIDGE_TS_OAUTH_FILE` as a fallback.
- A managed gateway removes both variables from its child environment. For automatic joins, start the MCP server directly with the variable set. Missing or malformed credentials can block spawn. A later join failure can leave the completed turn intact. Only the operator manages membership.

How it works: the bridge installs a pinned tailbridge in the container. It mints a single-use, ephemeral, pre-authorized key for the tag, writes it into the container and joins. The same command removes the key. No model turn sees the key. Leaving (close, `dot-worker gc` or `tailnet leave`) logs out in the container. Then the bridge deletes the device through the API and verifies it is gone.

| Setting | Variable | Default |
| --- | --- | --- |
| Tag | `DOT_BRIDGE_TS_TAG` | `tag:dot-cloud-workers` |
| Tailbridge pin | `DOT_BRIDGE_TAILBRIDGE_COMMIT` and `DOT_BRIDGE_TAILBRIDGE_SHA256` (set together) | `PodUtils/pods` `b91b501` (the `tailbridge` row of `cloud_worker/pins.tsv`). When it cannot be fetched or verified, the join uses main `c8deb01` (`tailbridge-fallback`) with the bridge's workarounds and reports `tailbridge_pin: fallback`. |
| Control relay | `DOT_BRIDGE_TS_CONTROL_RELAY` or one HTTPS URL in `~/.config/dot_bridge/control-relay`. The environment wins, including `off`. | None (stock Tailscale and DERP) |
| Stock DERP over WebSocket | `DOT_BRIDGE_TS_DERP_WS_STOCK` | on |

What is verified:

- A join through the relay reaches `Running` with exactly the tag.
- An admin device pings the node through DERP over WebSocket, and HTTP to a node service answers.
- Rootless Tailscale SSH, PTY and scp work as `agent`. Root SSH is denied by policy.
- The node cannot reach admin ports 22, 445 and 3389.
- Teardown is verified: 404 after delete, no tagged device left, and the node absent from this PC's view.
- A node stayed up for more than 16 minutes.

The container proxy permits WebSocket upgrades, so the bridge uses stock DERP over WebSocket. The primary pin includes the sealed-runner and stock DERP changes from [PodUtils/pods#14](https://github.com/PodUtils/pods/pull/14) and [#15](https://github.com/PodUtils/pods/pull/15). The fallback uses the bridge's `id` helper and `setsid` supervisor.

---

## Room transport

The room route and the Dot messaging commands share one transport.

- To retry a room request through Responses or Chat, repeat its `Idempotency-Key` header or Codex turn metadata `turn_id`. The same principal, room and effective request share one submission. Reordering tools preserves the key. A cache hint, thread or session alone starts fresh work.
- Completion comes from the room's live state. When the live view never shows the turn, a quiet period (6 s default) without a new or edited Dot message ends the wait.
- A typed daily refusal that belongs to the turn fails it, whatever answer or other notice came first. A message belongs to the turn when it replies to our post or to a reply of this turn. A keyed receipt keeps a refusal that a message of the turn or a linked push proves. A retry with the same key returns it without a post or a read. A pushed refusal that names no message fails the turn too, but a retry reads the room again and can still return the answer.
- One room turn runs at a time (`room_turn_lock`). A background request that cannot get the lock in time fails fast with `room_busy` (HTTP 429 with a retry hint).
- If delivery is uncertain, the bridge checks the request reference before retrying with the same key. An unresolved send returns `room_send_uncertain`.
- The WebSocket (`/celsius/ws/user`) is preferred. Polling with jitter takes over when push drops. Page limits are capped at 32.
- Requests send `X-OpenAI-Expected-Account-Id`.

| Variable | Meaning |
| --- | --- |
| `DOT_BRIDGE_ROOM_BACKGROUND_LOCK_TIMEOUT` | Seconds a background turn waits for the room lock (0 to 30, default 2) |
| `DOT_BRIDGE_ROOM_QUIET_SECONDS` | Quiet period that ends a wait (0 to 120) |
| `DOT_BRIDGE_ROOM_PREPARE` | Set to `1` to ask the room prepare route for a thread route and send it with each message |

The `delegate` result adds `complete`, `completion`, `reconciled`, `deduplicated`, `error_code` and `retry_after`. A turn with `complete: false` is a failure.

Room cancellation does not interrupt the Dot. A message sent by another trigger during our turn can appear in the reply.

---

## Messaging, delegation and projects

```powershell
.\dot_bridge.ps1 dot list --json
.\dot_bridge.ps1 dot send "Summarize the latest build report" --dot Intern
.\dot_bridge.ps1 dot read --dot Intern --after MSG_ID --wait 60
.\dot_bridge.ps1 dot upload report.txt --dot Intern
.\dot_bridge.ps1 dot download FILE_ID out.txt --dot Intern
.\dot_bridge.ps1 delegate "Check linked devices" --dot Intern
.\dot_bridge.ps1 delegate "Review the parser edge cases" --mode subagent --allow-codex-credits --effort high
.\dot_bridge.ps1 delegate "Review the parser" --no-wait --mode subagent --allow-codex-credits --name review
.\dot_bridge.ps1 delegate list
```

`delegate` and `project` use the `room` plane (Dot credits) by default. They cannot use the worker plane. `--mode subagent` or `--plane subagent` spends Codex credits and needs `--allow-codex-credits`. Subagent mode runs on `aeon_child` with a read-only sandbox and on-request approval. Room mode serializes turns for each room. `delegate --no-wait` submits a one-shot subagent job, so it needs `--mode subagent --allow-codex-credits`.

Delegation has a depth limit of 1 and 8 active slots by default (`DOT_BRIDGE_MAX_CONCURRENT` clamps to 1 through 32). Named MCP workers have a separate limit. It also has bounded FIFO queuing, cycle checks and cascade cancel. `delegate status ID`, `wait ID --timeout 30` and `cancel ID` follow a background job. A cancel request does not confirm a remote stop, so check the status again.

```powershell
.\dot_bridge.ps1 project run alpha "Audit parser boundaries"
.\dot_bridge.ps1 project run beta "Audit the lexer" --plane subagent --allow-codex-credits --effort high
.\dot_bridge.ps1 project fanout --tasks-json '[{"project_id":"alpha","prompt":"Check A"},{"project_id":"beta","prompt":"Check B"}]'
.\dot_bridge.ps1 project list --json
.\dot_bridge.ps1 project status alpha --json
.\dot_bridge.ps1 project reset alpha
.\dot_bridge.ps1 project archive alpha --remove
.\dot_bridge.ps1 project gc --max-age-hours 168
```

Room projects share the selected Dot room. A project label prefixes the prompt. Anyone with room access can see that work.

Only persistent subagent projects reuse separate threads. Ephemeral runs skip session storage. A second call to a busy project returns `busy`. A stale remote thread is recreated on `ThreadNotFoundError`.

A subagent quota failure stays fail-closed unless you pass `--fallback-plane room`. A turn that can still run never moves to the room. There is no failover to another profile.

Use an existing project subdirectory under an absolute workspace root. Disable cross-profile access and fallback. Set `ephemeral=true` on each fanout item.

```sh
dot_bridge project run alpha review --plane subagent --allow-codex-credits --workspace read --workspace-root /work --ephemeral
```

Fanout returns aggregate counts for completed, failed, cancelled and timed-out tasks. Check them even when delivery succeeds.

```powershell
.\dot_bridge.ps1 dot watch --dot Intern --route-to-thread THREAD_ID --json
.\dot_bridge.ps1 acp --dot Intern
```

`dot watch` opens no listening port, reconnects with backoff and emits heartbeats. Routed replies go through `codex app-server` `turn/steer`, with a `codex queue` fallback on Windows. The ACP server handles `initialize`, `session/new`, `session/prompt` and `session/cancel`. Its sessions use the Dot room by default. `acp --mode subagent --allow-codex-credits` and a `session/new` with `mode: subagent` on such a server use Codex credits.

### Models, efforts and context windows

```powershell
.\dot_bridge.ps1 models --json
.\dot_bridge.ps1 models --include-hidden --json
```

`models` merges `DiscoveryService/ListModels` with the `/wham/models` limits. Requested windows run from 32,000 tokens to the model's catalog maximum, and the server reports an effective window of about 95 percent of the request. Efforts are `low`, `medium`, `high`, `xhigh`, `max` and `ultra`, with `persistent` on some models. `--service-tier priority` applies when the model supports it.

| Requested window | Effective window | Seen on |
| --- | --- | --- |
| 872,000 | 828,400 | Fork of a worker thread |
| 500,000 | 475,000 | `gpt-6.2-sol` |
| 272,000 | 258,400 | `gpt-6.3-astra` |

ASB uses `medium` as a fallback.

<!--fact:agents.effort_rule-->Check `defaults.model_status` for `gpt-6.2-astra`. After refusal, only omitted models use the next of its class. Explicit effort precedes `--default-effort`, then `DOT_BRIDGE_DEFAULT_EFFORT`, then `catalog_effort_hint`. Fresh `post-install` leaves effort unpinned but upgrades can keep pins. By default, `setup-profile` and remote setup pin `xhigh`. Fallback effort is `medium` when supported, otherwise the first supported effort.<!--/fact-->

<!--fact:agents.model_rule-->The catalog can list a model that the service does not take for Dot workers. `worker_status` in `bridge_capabilities` and `models --workers` gives `taken`, `refused` or `untested`. A refused model that you name fails with `model_unavailable`. The bridge never replaces it.<!--/fact-->

<!--fact:agents.return_rule-->After a refusal, `bridge_capabilities(refresh=true)` and `dot_bridge doctor --live` can ask again with one small turn. The checks come 1, 3 and 6 hours apart, then 12. `dot_bridge dot-worker probe --model MODEL` asks at once. Check `returned_models` for a model that works again. The default stays the same.<!--/fact-->

Use `--context-window default` or `DOT_BRIDGE_CONTEXT_WINDOW=default` for the standard window. The catalog is the source of truth, so treat these numbers as measurements.

---

## Plane 3 exec recorder

```powershell
.\dot_bridge.ps1 exec wrap --print-wiring
.\dot_bridge.ps1 exec proxy --listen 127.0.0.1:18427 --upstream ws://127.0.0.1:18428 --read-only-fs --read-only-mode strict
.\dot_bridge.ps1 exec watch --timeout 30
.\dot_bridge.ps1 exec agents --json
.\dot_bridge.ps1 exec activity THREAD_ID --limit 50 --json
.\dot_bridge.ps1 exec output TOOL_CALL_ID --json
.\dot_bridge.ps1 exec kill THREAD_ID --dry-run
```

`dot_bridge exec proxy` puts a loopback WebSocket proxy between stock `codex exec-server forward` and `codex exec-server --listen`. It adds no network traffic to OpenAI. It writes redacted events to `exec-events-DATE.jsonl` in `$CODEX_HOME/.dot_bridge` (`--log-dir` wins. Only unpinned readers consult `DOT_BRIDGE_EXEC_LOG_DIR`). `exec-recorder` is an alias for `exec proxy`.

`dot_executor` wraps `exec wrap --` for ChatGPT Desktop through `CODEX_TPP_LOCAL_EXECUTOR_CLI_PATH`.

| Flag | Meaning |
| --- | --- |
| `--listen HOST:PORT` | Loopback bind (default `127.0.0.1:18427`) |
| `--upstream URL` | Loopback `ws://` URL of the real exec-server |
| `--read-only-fs` | Advisory: deny mutating `fs/*` RPCs |
| `--read-only-mode` | For methods it cannot classify: `strict` (default) denies, `advisory` logs and allows |
| `--deny-cmd-regex` | Block matching `process/start` commands. Repeatable. |
| `--print-wiring` | Print the three-terminal wiring commands and exit |

⚠ **The guard is advisory.** It sees only exec-server JSON-RPC. A shell command can still write files, and a regex over argv is easy to evade. `process/*`, `http/request` and session methods are outside the read-only guard.

The proxy binds loopback only, rejects browser `Origin` headers (HTTP 403), checks batch arrays and binary frames, and allows 64 MiB messages. It forwards first and decodes best effort. Frames it cannot parse pass unchanged.

- **Protocol-level kill.** `exec kill THREAD_ID --log-dir DIR` asks the running proxy to inject `process/terminate` through `/dot-bridge/control`. The token sits in a mode-0600 file `exec-control.json` in the log folder. Without a proxy, `exec kill` falls back to process-tree termination by `CODEX_THREAD_ID`.
- **Drift logging.** The first sighting of an unknown method logs `rpc_unknown` with its parameter key names. `initialize` records its key names too. Values are never recorded.

---

## Usage and quota

Run `dot_bridge quota --all-profiles` to compare Dot worker availability, observed usage and Codex windows across profiles. Worker probes record their status, error code and usage in the profile ledger.

```powershell
.\dot_bridge.ps1 usage
.\dot_bridge.ps1 usage --by month
.\dot_bridge.ps1 usage --by day --since 7d --offline
.\dot_bridge.ps1 usage --include-claude --by month
.\dot_bridge.ps1 usage --json
.\dot_bridge.ps1 quota --history --breakdown --flags --json
.\dot_bridge.ps1 analytics --since 7d --group-by project --json
```

| Command | Shows |
| --- | --- |
| `usage` | Overview by model, day and credit pool. Add `--notes` for details. |
| `usage --view` | Choose `overview`, `activity` or `health`. |
| `usage --by` | Group by window, payer, model, day, hour, month, session, effort, status, source, route, profile, account, pool, surface or client. |
| `usage --source` | `codex`, `bridge`, `claude` or `all`. The default is Codex rollouts plus the bridge ledger. |
| `usage --include-claude` | Adds Claude Code transcripts from `~/.claude` and `~/claude-profiles/*/.claude` |
| `usage --offline` | No network: no quota panel and no price refresh |
| `usage --server`, `--history`, `--breakdown`, `--credits` | Redacted `/wham` daily breakdown, plan history and reset credits |
| `quota` | Unified Plane 2 and Plane 1 quota, history and plan flags |
| `analytics` (alias `stats`) | Same usage report as `usage`. Use `--table` for a plain table or `--json` for usage and bridge telemetry. |

### Reading the usage report

See [Usage reports and billing evidence](../../skills/dot-bridge-operator/SKILL.md#reading-the-usage-report).

`usage` reads token counts locally. Codex rollouts come from `$CODEX_HOME/sessions` and `archived_sessions`, including `.jsonl.zst`. The combined report joins response digests within a profile and uses the ledger timestamp, route and counters for each match. It keeps unmatched responses and warns about possible overlap in older records. `--source bridge` reads only the ledger. A rollout counts each `token_usage_record` once. Cumulative counters need a known baseline or per-call usage.

A turn covers one client submission through its terminal outcome. A tool pause ends an HTTP exchange and leaves the turn open. A batch can include several model calls. The table shows observed calls and exchanges, every status and separate latency samples. Older rows can lack these measurements.

An unmatched start indicates work still running or an outcome the ledger missed. Check the reported range and any gaps in coverage.

Output includes reasoning. A missing reasoning count appears as null in the ledger. Responses omits unknown cache and reasoning details. Measured zeros stay zero.

Messages estimates missing input and output counts. Check `estimated`. Check `partial_reasons` when a summary reports partial coverage. Check `unknown_reasoning_rows` before comparing reasoning across efforts.

For batches with assignment measurements, `dot_analytics` groups model and effort by assignment. Each assignment contributes its own usage and duration. Overall totals count the batch once. Rows without assignment measurements retain their batch groups.

Cache hit uses only measured input. A question mark or JSON null means unknown. Room estimates divide prompt and reply characters by four and round each count up. These reports describe recorded usage. The report gives no remaining Dot balance.

Input is uncached input. OpenAI `input_tokens` include cached tokens, so the table subtracts them. Total is Input plus Output plus Cache Create plus Cache Read.

Cost is the API-equivalent list price. The sources in order are `.dot_bridge/pricing.json` overrides, a 7-day cache of the LiteLLM price list (`--refresh-pricing`) and a bundled snapshot. An unknown model shows `Unpriced`, never `$0`. Parsed files are cached in `.dot_bridge/usage-index.json` and `usage-index-claude.json`.

`--raw` prints the redacted `/wham/usage` JSON. No output mode prints an email, user, account or workspace identifier. `sessions.json` and `analytics.jsonl` never store prompts, replies, emails or tokens.

Check `server_notice` and `is_throttled` separately. A daily limit notice fails the room turn. Check `error_code` and `error` for details.

The bridge reports recent refusals in `bridge_capabilities.quota.limits`. See the Dot worker refusals section for reset evidence and force options.

ASSUMED pending verification of the observation date and call. One worker turn ran with the Codex meter at 100 percent and no recorded movement. A meter reading alone cannot establish billing.

---

## Diagnostics and resilience

For a new guest, omit `--size` to fit the available CPU, memory and disk. On an existing guest, omit the
overrides to keep its saved settings. If startup exhausts its network routes, run
`dot_bridge compute guest status LEASE` to inspect the last guest exit. For a plain container lease, use
`dot_bridge compute ssh LEASE`. When SSH or attach offers a recovery command, the terminal prints it on stderr.

Doctor checks the configured MCP executable at its saved path. A different installation can serve that profile. To probe its protocol, run that installation's `doctor --probe-mcp`.

Doctor keeps released reservations under `unverified_stopped`. No cleanup is due for those records. To preview removing a retained record, run its `dot_bridge env gc --forget HANDLE --dry-run` command.

### Worker failure diagnostics

Run `dot_bridge analytics --since 1h --json` for `failures.by_stage` and `failures.top_causes`. Use `dot_bridge logs review --since 1h` for a local review. Records without a stage use `unknown`.

During startup, `worker_list` and `worker_wait` report the current phase. For a parallel batch, inspect each helper in `assignment_status`.

Two forks per profile can be in creation or verification at once across processes. Set `DOT_BRIDGE_FORK_CONCURRENCY` consistently across servers to change this limit (1 through 8). Forks from one source still serialize. Transient reads and safe admissions get up to three tries per operation with jitter within the turn budget. An uncertain fork or message submission stops automatic replay.

The local `.dot_bridge/analytics.jsonl` ledger adds optional fields to agent records.

| Field | Meaning |
| --- | --- |
| `worker`, `request_kind` | Local worker or assignment label and operation, including `spawn`, `send` and `interrupt`. |
| `correlation_id` | Random local reference shared with the MCP stderr failure line. |
| `error_stage`, `error_detail`, `upstream` | Phase such as validation, queue, acquire, fork, verify, start, run or close. The detail contains up to 300 characters of redacted upstream text or a local code. The upstream field gives the service and available HTTP or RPC code. |
| `attempts`, `retry_after_ms`, `retryable` | Tries at the failed operation (peak on success), minimum delay when known and whether a retry is appropriate. Refusals before dispatch have zero tries and `status=refused`. They count separately from turns. |
| `prior_attempts` | Up to two managed admission refusals with cleanup outcomes. The total in `attempts` includes these tries. A session limit after admission stops replay. |
| `queue_ms`, `acquire_ms`, `fork_ms` | Time queued, elapsed worker acquisition and time inside fork calls. Acquisition includes fork locks and RPCs, so these values overlap. |
| `first_event_ms`, `run_ms`, `close_ms` | Time from admission to the first matching event, elapsed execution after admission and cleanup performed within the operation. Missing timings mean the phase was unobserved. |
| `remote_thread_created`, `remote_turn_created`, `remote_archive` | Creation during this operation is true, false or null for unknown. Archive state is `confirmed`, `not_needed`, `pending`, `failed` or `unknown`. |
| `retry_safe`, `suggested_action` | Whether resubmission risks duplicate work or unresolved cleanup, and how to proceed. |
| `helper_diagnostics` | Individual helper records within one batch usage entry. A failed helper appears in the failure summary even when another helper completed. |

One decision table in `src/dot_bridge/advice.py` supplies `next_call` and `suggested_action` for compact and detailed worker replies. After a failed start, the bridge checks turn history. Wait for confirmed running work. Follow the inspection call once for unknown admission. If it stays uncertain, stop.

Retry only with `retry_safe=true` and `retryable=true`. Execute `next_call` directly. Fill missing `next_call_template` fields from the original arguments and check `request_key_reusable`. Check the archive receipt if fork verification fails. For `remote_archive=unknown`, inspect remote work before resubmitting. A worker without acquired history refuses a follow-up and returns the acquisition details.

### `doctor`

```powershell
.\dot_bridge.ps1 doctor --json
.\dot_bridge.ps1 doctor --probe-mcp --all-claude-profiles --json
.\dot_bridge.ps1 doctor --live --probe-worker --contract --json
```

| Section | Content |
| --- | --- |
| `profile`, `runtime` | Resolution, versions with their source, HTTP/2, time zone, server clock skew |
| `token_refresh_last` | The last refresh ladder outcome |
| `wire` | Path of `wire.json`, the active overrides, or the refusal reason |
| `auth` | Safe JWT claims, plan expiry and days since the last recorded refresh when available. |
| `hosts` | Codex and inspected Claude Code folders show skill state. Claude Desktop Chat has no file skills. Remote state requires a fresh receipt. |
| `mcp_config`, `model_provider_config` | The `config.toml` entries |
| `codex_quota` | Cached preflight, or live with `--live` |
| `codex_credits` | `disabled`, or `enabled(<where>)` naming each MCP server entry (`mcp:codex`, `mcp:claude-code:...`) and the managed `gateway` started with `--allow-codex-credits` |
| `worker_source_discovery` | Source count, state and severity. Offline checks read the last good cache and warn when stale. Use `--live` for current scan failures and fallback reasons. |
| `live_ping`, `worker_plane` | With `--live`: Dot list, worker sources, and with `--probe-worker` one marker turn |
| `contract` | With `--contract`: the canary report |
| `desktop` | The backend (`dots` or `codex`, own-token or signed-in), the ChatGPT Desktop picker's catalog file and whether Send is enabled |
| `advisories` | Fallbacks, overrides, stale skills, guessed versions, exhausted quota |

For a profile without a gateway entry, both doctors flag a running managed gateway. Setup uses `gateway stop --if-unused` to recheck the active provider and gateway owner under lock. If the provider uses the gateway or ownership changes, setup warns and keeps the gateway running.

Exhausted Codex credits cause an advisory. For ChatGPT Desktop in signed-in dots mode without a healthy relay, `doctor` fails and suggests switching to own-token mode.

When the bridge is the default provider, the `desktop` check requires `model_catalog_json`. A missing or empty catalog fails the check. The catalog must include the configured `model`. The check warns about a managed file older than one day, missing models from the last fetch or an unavailable effort.

Options include `--probe-mcp`, `--claude-config-dir`, `--claude-desktop-dir`, `--all-claude-profiles`, `--live`, `--probe-worker`, `--worker-strategy` and `--contract`.

### Contract canary

`dot_bridge contract` (and `doctor --contract`) calls the undocumented backends read-only and checks response shapes by key path. It records key names only, never values.

| Kind | Checks |
| --- | --- |
| Shape | `dots.list`, `dots.primary`, `dots.threads`, `room.messages`, `usage.wham`, `models.wham`, `ws.url`, `asb.models`, `asb.list_threads`, `dots.computers`, and the optional `asb.read_thread`, `asb.list_turns`, `asb.environment_statuses` |
| Liveness | 22 ASB methods, each sent `{}`. A refusal that proves the method parsed counts as served. `404` or `UNIMPLEMENTED` means renamed or removed. Methods that act on `{}` or stream are not probed. |
| Catalog gating | `models.gating`: `/wham/models` for each candidate client version, reporting slugs that only some versions see |
| Value sets | `values.enums` (optional): originators, thread sources, statuses and environment kinds. A new value is a warning. |

Each status is `ok`, `drift`, `warn`, `error` or `skipped`. The exit code is 0 unless a check is `drift` or `error`. A shape fingerprint for each check is saved in `$CODEX_HOME/.dot_bridge/contract.json`, so a later run names the keys that appeared or vanished.

### `wire.json` overrides

When a backend renames an endpoint, RPC or field, override it without a code change. The file is `$CODEX_HOME/.dot_bridge/wire.json`, or the path in `DOT_BRIDGE_WIRE_FILE`.

```json
{"version": 1, "asb": {"methods": {"FORK": "ThreadService/ForkThread"}}}
```

- `version` is required and must be 1.
- Every key must be known. An unknown key refuses the whole file.
- Every value is validated by kind: RPC name, path placeholders, header token, enum.
- Base URLs must stay on `chatgpt.com` or `openai.com`, because the bearer token travels to them.
- The file is limited to <!--fact:wire.max_kib-->256<!--/fact--> KiB. It reloads when its size or mtime changes.
- A file that fails any rule is ignored as a whole. The measured defaults stay active and the refusal is logged.

`doctor` shows the path, the active override keys, or the refusal reason. The sections are `asb`, `backend`, `ws`, `limits`, `worker` and `cloud`.

### Typed errors

| Code | Meaning and action |
| --- | --- |
| `out_of_credits` | Codex credits are exhausted on an opt-in Codex-credit route. `reset_at` is in the details. The default Dot-credit routes still run. |
| `codex_credits_disabled` | A Codex-credit route was asked for without `--allow-codex-credits` (gateway key `allowCodexCredits`). HTTP 403. Use a Dot-credit route, or start the process with the opt-in. |
| `usage_limit_exceeded` | Codex usage refusal. Check the Codex credit limit windows. |
| `dot_worker_limit` | Dot refused a worker. Check `quota.limits` and honor `retry_after` when present. |
| `orbit_daily_limit` | Dot reported a daily limit. Check `bridge_capabilities` before retrying. |
| `worker_unavailable` | No worker could be created. Reasons are listed for each strategy. |
| `worker_lost` | Worker history is unavailable. Check `next_call` and `worker_list` before retrying. |
| `worker_released` | The worker closed during startup. Spawn again. |
| `closed_generation` | The worker closed. Check `key_expires_at`. Spawn with a fresh `request_key`. |
| `file_type_mismatch` | The file header does not match its extension. Use `worker_send` to request valid bytes in a base64 block. |
| `tailnet_credential_auth_key` | A join key cannot list or delete devices. Run `dot_bridge tailnet setup` with an API token or OAuth client. |
| `cloud_env_busy` | The requested slot lacks capacity. HTTP 429. Check `retry_after_s`. For direct commands when the fork is busy, try `dot_bridge env start --draft`. |
| `queue_timeout` | The queue deadline expired. Check `next_call` and `request_key_reusable`. |
| `turn_timeout` | Startup or execution exceeded its budget. Check `submission` and `next_call` before retrying. |
| `network_isolation_unsupported` | `network=false` without a ready, owned, network-disabled offline config (`dot_bridge configuration offline create`). |
| `file_output_disabled` | HTTP `save_to` needs `serve --mcp-result-root DIR`. |
| `result_file_refused` | Unsafe path, existing file, missing blocks or extraction limit exceeded. |
| `input_file_refused` | A path, format or size violates the input rules. Check the file roots and limits with `bridge_capabilities`. |
| `input_upload_failed` | The upload failed. Check staging with `worker_list`. |
| `cloud_env_expired` | The container's lease ended. HTTP 410. It cannot be revived. |
| `cloud_env_offline` | The environment is not connected. HTTP 503. |
| `environment_unsupported` | The mode is not available for workers, such as `dot_workspace` |
| `pc_root_required`, `pc_root_refused` | `pc_readonly` needs a safe project folder |
| `room_busy` | Another room turn holds the lock. HTTP 429. Retry. |
| `room_send_uncertain` | The send may or may not be stored. It is reconciled. |
| `dots_declined`, `dots_incomplete` | The room coordinator declined or returned a partial report |
| `model_not_found` | The catalog lacks this model. Check `bridge_capabilities`. |
| `unsupported_effort` | The model or worker cannot use that effort. Dot workers refuse `ultra` and `persistent`. Check `bridge_capabilities` for supported efforts. |
| `unsupported_service_tier` | Omit `service_tier` or use `default` on a Dot route |
| `edge_blocked` | HTTP 503 with retry guidance. Check egress, VPN and client version. `doctor` flags the last upstream edge block. |
| `forbidden` | HTTP 403. Check workspace permissions and Dot sharing. |
| `account_restricted` | HTTP 403. Check plan, region and account eligibility. |
| `reauth_required` | The sign-in was revoked. The message or `dot_bridge doctor` has the command. |
| `refresh_failed` | The key could not be renewed. Check the network, then sign in again. |
| `not_owner` | After owner exit, call `worker_adopt`. A second HTTP session with the same bearer can also adopt a finished, idle worker. |
| `unknown_id` | No worker or resource matches. Check `worker_list` or the resource list. |
| `name_in_use` | A worker already uses that name. Choose another name for `worker_spawn`. |
| `rpc_unavailable` | The server does not serve this RPC. See the contract canary. |
| `tailnet_unavailable`, `tailnet_join_failed`, `tailnet_leave_unverified` | Tailnet lifecycle failures. The details name the step. |
| `registry_unavailable` | The bridge could not write the registry. Restore storage access. End the session and adopt from a new one. |
| `invalid_registry` | Preserve the damaged registry or backup. Restore a verified copy before retrying. |

The Errors table of the `dot-bridge` skill gives default guidance. A result can include more specific instructions.

Errors and logs are redacted. Bearer tokens, JWTs, API keys, Tailscale keys, account and organization identifiers, emails, signed URLs and private keys are replaced before they print.

### Gateway advisories

`doctor`, `gateway status` and `gateway start` print advisories for these conditions:

- A fallback plane is on.
- Environment overrides are active.
- The gateway dies with the terminal that started it.
- No codex binary is available for token refresh.
- The token file is not owner-only.
- The last refresh failed or needed a fallback.
- The CLI or ASB client version is a guess.

---

## Security

- **Loopback and token.** The gateway binds loopback by default and refuses to start without a token. Tokens compare as digests. A browser `Origin` is rejected.
- **Local permissions.** The managed token, exec control file and ledger use owner-only permissions (0600 on POSIX, a protected owner-only ACL on Windows). On Linux and macOS the bridge creates a new profile home with 0700, and folders and private files under `$CODEX_HOME/.dot_bridge` with 0700 and 0600. Codex writes its own databases in the home with the mode that your umask gives, so the mode of the home protects them. Existing folders keep their permissions. Run `dot_bridge doctor` to list a `chmod` command, or on Windows a PowerShell command, for each path that needs repair. A file system without ACLs is reported.
- **Worker data.** The worker route sends prompts, history, developer instructions, tool definitions and results to a forked Dot worker thread. The Dot listing omits this thread. Close archives it. The subagent route sends the same data to a fresh `aeon_child` thread. Gateway bindings store hashes and opaque IDs.
- **Inherited history.** A new fork must be empty or carry only the inert seed turn. The bridge checks the inherited count and accepts a single turn from its dedicated prewarm seed or a verified seed exchange. It archives other forks before sending work. The same rule applies to `fork_full`.
- ⛔ **Room messages persist.** The room route and `delegate --mode room` post into the Dot's persistent room. Anyone with the room can read them, and the bridge cannot erase them. Send only material you mean to share there.
- **Files.** The platform can upload `files` from `worker_spawn` and `worker_send` and data from `env write`, `env_write` or `env push` even with worker downloads disabled. Managed file requests require a fork. Other workers can send inline text to the persistent room on coordinator fallback. `workspace: off` limits local tools. File transfers and write access to the remote `/workspace` have separate controls. Keep credentials out of prompts, tasks and files.
- **Dot computer feature.** The desktop app registers this PC with the cloud through `codex exec-server`. Anyone who holds the ChatGPT login can run commands on the connected PC through that registration, with no model involved. Direct `ExecuteCommand` on the PC environment worked in testing. The bridge refuses `exec`, `read` and `write` for `--target pc` and records its own calls in the audit log.
  - The lever you control is the local forwarder. Quit the desktop app, or do not launch it with `CODEX_TPP_LOCAL_EXECUTOR_CLI_PATH`. Then confirm that no `codex exec-server forward` process remains, because a fallback to the bundled executor is not verified.
  - `dot_bridge dot computers --action disconnect --environment-id ID` detaches the PC from the Dot. Whether that blocks direct execution is not verified.
  - Own-token mode disables account-linked Remote Control. Check device registration separately.
- **Redaction.** Logs, errors, the ledger and the access log carry no prompts, replies, emails, tokens or environment identifiers. Compare requested settings with the route, billing label and confirmed fields. The label alone cannot establish a per-turn charge.
- **Tailnet.** A worker node is tagged and policy-limited. The model shares the node's user, so treat the node as hostile.

Supervisor checkpoints under `$CODEX_HOME/supervise`, and agent and delegation records under `.dot_bridge`, hold prompts, workspace paths and short previews. Protect them like the workspace.

---

## Known limits

- The `/tbo`, `/messaging`, `/celsius/ws/user` and `/grpc` endpoints are undocumented and can change. The contract canary and `wire.json` exist for that reason.
- A fork needs a Dot-managed worker thread. If automatic seeding fails, check `bridge_capabilities.fork_seed` and the fallback guarantees above.
- A first answer usually takes 10 to 30 seconds. A cloud container or a busy service can take some minutes. Check startup progress with `worker_list`.
- `x-dot-bridge-confirmed-effort` and `-context-window` can read `unconfirmed` on a first response.
- On an existing non-fork thread, check the confirmed window. Each turn requests `model_context_window` again. <!--fact:agents.window_rule-->The bridge sets `context_window_mismatch` only when the confirmed window falls below 90% of the request. A window of exactly 90% passes. An unconfirmed window remains unknown.<!--/fact-->
- Treat desktop logs as private. They can show worker traffic.
- Headless [Local Work](#local-work) requires Linux, Bubblewrap, user namespaces and user sign-in. Test the executor on the selected host before you rely on it.
- `delegate` and `project` cannot use the worker plane.
- Room route: the model picker is cosmetic, cancellation does not interrupt the Dot, and messages from other triggers can appear in a reply.
- Forks cannot use the Dot's own workspace. The bridge shares the account fork slot across profiles. Each owned configuration has a draft slot. See [cloud environments](#cloud-environments) for proxy and PC access limits.
- Online containers use an egress proxy. Verify installed tools on the selected image.
- A start whose request got no answer can leave a machine that nobody can find or end. It ends by itself at most about 6 hours later. The start says so with the time.
- Check recent refusals in `bridge_capabilities.quota.limits`. They give no account balance.
- The Codex-credit quota gate uses a cached preflight. After the credit reset time shown by `doctor`, the cache may still refuse until it expires. Recheck with `doctor --live`.
- Each spawn accepts up to <!--fact:agents.assignments-->4<!--/fact--> assignments. Each MCP session can run up to <!--fact:agents.running_workers-->8<!--/fact--> workers.
- Check `tailbridge_pin` for fallback to the older build and its compatibility helpers.
- Explicit settings win over translated gateway variables. The child gets selected overrides, profile home and managed instance. Other bridge variables are stripped.
- `/v1/messages` and `/v1/messages/count_tokens` are offered. A deep health check is not. `/healthz` is liveness only and `/readyz` makes no network probe.
- For an SSH client, use the [HTTPS relay over SSH](#remote-mcp-over-ssh). It needs local OpenSSL. For other HTTPS clients, use a TLS proxy before `serve` and allow the forwarded `Host` if necessary.

---

## Environment variables

| Variable | Meaning |
| --- | --- |
| `CODEX_HOME`, `CG_PROFILES_CONFIG` | Home and profile list |
| `DOT_BRIDGE_HTTP_TOKEN` | Gateway bearer token |
| `DOT_BRIDGE_DEFAULT_EFFORT`, `DOT_BRIDGE_FORK_SEED` | MCP effort and missing source policy. Explicit server options take precedence. |
| `DOT_BRIDGE_MODEL`, `DOT_BRIDGE_CONTEXT_WINDOW`, `DOT_BRIDGE_CODEX_BIN` | Default model, default window (or `default`), and the codex binary |
| `DOT_BRIDGE_CODEX_CLI_VERSION`, `DOT_BRIDGE_CODEX_DESKTOP_VERSION`, `DOT_BRIDGE_OAI_CLIENT_VERSION` | Version claims |
| `DOT_BRIDGE_BASE_URL`, `DOT_BRIDGE_ASB_URL`, `DOT_BRIDGE_WIRE_FILE` | Backend URLs and the wire override file |
| `DOT_BRIDGE_WORKER_STRATEGIES`, `DOT_BRIDGE_WORKER_SPARES`, `DOT_BRIDGE_WORKER_SUBAGENTS` | Worker plane. Spares default to 1 and range 0 to 4. |
| `DOT_BRIDGE_WORKER_TURN_REDUNDANCY` | Set to `1` to add `turnContext` and `START_IF_IDLE` to each turn |
| `DOT_BRIDGE_PC_ROOT` | Default `--worker-pc-root` |
| `DOT_BRIDGE_MAX_CONCURRENT` | Delegation slots (1 to 32, default 8) |
| `DOT_BRIDGE_WORKSPACE_ROOT`, `DOT_BRIDGE_TASKS_ROOT`, `DOT_BRIDGE_PODMAN` | Workspace projects and Podman sandboxes |
| `DOT_BRIDGE_EXEC_LOG_DIR` | Unpinned exec recorder log folder |
| `DOT_BRIDGE_ROOM_*` | Room transport. See that section. |
| `DOT_BRIDGE_TS_CREDENTIAL_FILE`, its fallback `DOT_BRIDGE_TS_OAUTH_FILE` and the other tailnet variables | See the tailnet section |

---

## Testing

The offline suite redirects both home variables to test folders and blocks non-loopback sockets and DNS.

```powershell
cd scripts/dot_bridge
uv run --frozen --no-sync pytest -q -p no:cacheprovider
uv run --frozen --no-sync ruff check --no-cache src tests
```

Run `pytest --collect-only -q` for the current test count.

For `pytest tests/test_portal_relay.py -k release_relay`, set `DOT_BRIDGE_TEST_PODPORTAL` to the file pinned in the podportal row of `cloud_worker/pins.tsv` and `DOT_BRIDGE_TEST_PODPORTAL_OTHER` to the podportal asset of podcrates v0.101.0. Verify both with `sha256sum`, against `PINNED_SHA256` and the `SHA256SUMS` of that release.

<!-- bridge-docs:begin commands -->
## Command reference

Run these commands on the gateway host. Client tool calls accept only the fields in tools/list.

Replace sample IDs, folders and filenames before use. Read the selected profile first.

Each example shows a separate task. Check the returned status before continuing. Review writes and credit use before dispatch.

Shared options apply to each command. Brackets mark optional input. An ellipsis allows more values.

Explicit flags override saved settings. The tables name environment and profile defaults where applicable.

### Exit codes

Read the code with the command. `env exec` and `compute job wait` can pass through the
program's own code (0 to 255). SSH, client wrappers and installers can also pass through child exits.
A timeout or a disconnected terminal does not prove that remote work stopped.

| Exit | Meaning and next step |
| --- | --- |
| `0` | Completed or reported local information. Check for partial results and empty selections. |
| `1` | Failed or refused. Read the reason before repeating a command. A wait can also report failed work. |
| `2` | Check command syntax and the error. Also used for unexpected failures, truncated env read output and partial saves. |
| `3` | Sign in again after renew-sign-in. During installation this can mean the prompt was declined. |
| `4` | The bootstrap installer could not download or verify its prerequisite. |
| `5` | Setup or its checks failed. Inspect the report. The installer can also refuse an installation it cannot verify. |
| `6` | Detach is incomplete. Resolve conflicts before removing the tool. |
| `10` | Local setup succeeded. Run the sign-in command it printed. |
| `11` | A decision is pending. Review the plan interactively. |
| `12` | The installer found a process using the installation. Close the listed programs and retry. |
| `13` | The release is installed. Launcher replacement, doctor checks or client repairs remain. Follow the last lines. |
| `14` | The POSIX installer timed out waiting for another writer. Wait for the named operation to finish and retry. |
| `15` | The optional Codex CLI download failed. When the release site is reachable, run `dot_bridge post-install`. |
| `70` | The job was lost. Check its last recorded output. |
| `75` | A wait has no final result, a connection is temporarily unavailable or copy retries ran out. Check state before resuming. |
| `77` | The lease refused the connection. Check its status. |
| `78` | The connection helper needs a local change. Check the name, profile and prerequisites. |
| `79` | A machine has a new disk. Check its contents before continuing. |
| `130` | Interrupted. Some local watchers instead exit successfully on Ctrl-C. |
| `255` | SSH can report connection failure. Check stderr because a remote command can also return this code. |

These codes can also appear inside a report or diagnostic from a helper.
The bridge can translate them into a different process exit.

| Helper code | Meaning |
| --- | --- |
| `20` | Rootless setup is unavailable. A separate daemon needs a non-root user, docker, dockerd-rootless.sh, a runtime directory and subordinate IDs. For separate storage, lease a guest with dot_bridge compute up NAME. |
| `21` | Another daemon start holds the lock. For separate storage, lease a guest with dot_bridge compute up NAME. |
| `22` | The storage directory is missing or has different daemon settings. For separate storage, lease a guest with dot_bridge compute up NAME. |
| `23` | Docker could not select the dot-bridge context. For separate storage, lease a guest with dot_bridge compute up NAME. |
| `24` | The requested storage driver did not become ready. Details are in dot-bridge-docker/daemon.log under the runtime directory. For separate storage, lease a guest with dot_bridge compute up NAME. |
| `76` | The guest kit changed. |
| `78` | A newer version on this PC looks after the guest. |
| `79` | Another version began to change the guest kit and has not finished. |
| `86` | File checksum mismatch. |
| `87` | The file destination is a directory. |
| `88` | The source is not a regular file. |
| `89` | The source exceeds the transfer limit. |
| `124` | A workspace command timed out. |
| `127` | A required remote command was unavailable. |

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

Start from the project directory. Fleet uses the selected Codex home's loopback `dot_bridge` provider and its auth command. No token variable is needed.

Use `--account` with a profile or absolute home to change accounts on run or send. The provider name, session home and original working directory stay fixed. Fleet keeps the profile's sandbox and context window. Child input is closed.

Repeat the same file revision to check an active or completed submission. Edit the message file before you send another turn.

Keep briefs free of credentials. Fleet sends UTF-8 briefs and messages through file-backed stdin. Fleet asks each worker to append checkpoints to `progress-NAME.md`. Fleet verifies the selected account's Dot gateway before each try. Fleet publishes a verified answer to `last-NAME.md` only after a clean exit. Protect both files.

For `report_failed`, check the session and progress file. Do not repeat the turn. For `check_delivery`, check the session first. Stopping preserves uncertainty.

Watch for stalls after 15 minutes without events or 30 minutes on one command. Use `--idle-seconds` and `--command-seconds` to change these limits. Use `fleet stop NAME` to stop the process tree. Nudge with `fleet send NAME --message next.md`.

A lost stream, nonzero exit or stall permits up to three resumes with exponential backoff. Set `--retries 0` for manual recovery. A resume requires a recorded session. A normal completion or an explicit stop ends supervision.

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

`Preview removal of one recorded Codex limit.`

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

A stream can be cut. Then repeat the identical keyed request. That recovers the original worker turn. 

Outside worker environments, an unfinished turn can have no reader for 5 minutes. The gateway then tries to stop it. This also holds across restarts. A new message in that conversation stops the disconnected turn sooner. An answer completed before cleanup remains available on retry.

HTTP 410 `reader_timeout` means the gateway stopped the turn. Send a new message in the same conversation.

The gateway automatically checks uncertain submissions on retry. Use the original provider profile. Run `dot_bridge replay status` to see pending submissions.

Check `ref`, `age_s`, `phase`, `lookup` and `remote_status`. Read `reconcile_after` in seconds. Wait for the retry interval. Repeat the same request on the same owner.

Run `dot_bridge replay resolve REF` to check one submission. The bridge clears verified non-admission. It rejects stale or ambiguous references. For admitted work or lost tool replies, request recovery. Retry the identical request.

Use `--confirm-not-admitted` to require proof of non-admission. This option cannot override uncertain evidence.

If the gateway crashes after recording an uncertain submission, it checks the original turn before continuing. The gateway retains receipts for verified running environment work. Other unattended submissions keep their 24-hour recovery window. Even after an hour of silence, use `dot_bridge replay stop REF` to preview an explicit stop. Repeat with `--yes` to request it.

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

`Preview stopping an earlier environment turn.`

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

Offline upgrade checks read old homes. The oldest is from 0.1.20. The newest is from 0.2.1. The checks cover worker, lease and checkpoint records. To select an older release, use `dot_bridge update --to dot-bridge-v0.2.6`.

Preview a downgrade with `--dry-run --json`. The `guest_kits` list names incompatible or unconfirmed guests in configured profiles. Answer yes at the terminal or add `--yes` to accept this warning. Scripts and JSON mode require the flag. Run the update on the PC where the bridge is installed.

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

### env

`Run commands and move files without a model turn. Use --worker for a lease or container Dot worker, or --target dot-workspace for the Dot cloud computer. For linked PC status and info use --target pc. See env history for the local audit.`

```sh
dot_bridge env --help
```

### env docker

`Configure registry access. For separate storage, lease a guest with dot_bridge compute up NAME.`

```sh
dot_bridge env docker --help
```

### env docker start

`Start a separate daemon in a container prepared for rootless Docker. For separate storage, lease a guest with dot_bridge compute up NAME.`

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

### mcp

`Run the stdio MCP server.`

```sh
dot_bridge mcp
```

| Usage | Requirement and default | Purpose |
| --- | --- | --- |
| `--profiles NAME,...` | `optional` | `Serve the listed profiles together over local stdio.` |
| `--tool-set {workers,full,compute}` | `optional, default workers` | `workers (worker_* and bridge_capabilities, default), full (workers plus dot_*, env_* and compute_*) or compute (env_* and compute_* only, for compute without a Dot worker).` |
| `--default-effort DEFAULT_EFFORT` | `optional, environment, then model catalog` | `Worker effort when omitted (DOT_BRIDGE_DEFAULT_EFFORT, then catalog).` |
| `--default-model DEFAULT_MODEL` | `optional, environment, then built-in default` | `Dot worker model when omitted (DOT_BRIDGE_DEFAULT_MODEL, then built-in).` |
| `--fork-seed {auto,room,prewarm,off}` | `optional` | `Missing source policy (DOT_BRIDGE_FORK_SEED, default auto: prewarm then room).` |
| `--max-wait-seconds N` | `optional, default 30` | `Bridge limit for worker_wait: accept 1 to 120 seconds, cap each wait at 30.` |
| `--max-result-chars N` | `optional, default 6000` | `Characters of one worker_result page, 1 to 100000 (default: 6000).` |
| `--allow-workspace-write` | `optional` | `Allow Codex workers to write in the absolute workspace_root from the request or DOT_BRIDGE_WORKSPACE_ROOT.` |
| `--allow-codex-credits` | `optional` | `Allow tools to spend Codex credits (worker_spawn backend=codex, dot_delegate mode=subagent, project plane=subagent). Without it every tool uses Dot credits only.` |
| `--allowed-file-root ALLOWED_FILE_ROOT` | `optional` | `Root directory permitted for dot_upload_file/dot_download_file (default: CWD).` |
| `--result-root RESULT_ROOT` | `optional` | `Root for agent files when the client has no MCP roots capability (default: current directory). Output paths must be relative. Links and '..' are refused.` |
| `--disable-file-tools` | `optional` | `Disable file upload/download MCP tools.` |
| `--disable-destructive-tools` | `optional` | `Disable destructive MCP mutation tools.` |
| `--allow-danger-sandbox` | `optional` | `Allow dangerous sandbox policies on aeon_child.` |

Run `dot_bridge mcp --profiles a,b,c` or register it with `dot_bridge install-mcp --profiles a,b,c`. Use configured names separated by commas. Here each name must resolve to a distinct home. Omit `auto` from this list.

A worker keeps its account for life. Choose a profile at spawn or use the default `auto`. The receipt gives the profile and reason.

Automatic selection uses local limit and load observations. A keyed spawn saves its chosen home before submission. A definite pre-admission refusal can move that choice. It then goes to the next home. 

A lost admission reply pins retries. They stay with the same home and login. On `request_key_conflict` after a login change, restore the original sign-in. An older key can get `submission_unresolved`. Then inspect the original submission in that profile.

Each profile keeps its own sign-in, worker history and artifacts. List and wait cover every selected profile. With `--tool-set compute` or `--tool-set full`, `compute_up` and `env_start` also accept `profile` (default `auto`). Auto uses local configuration and refusal records. The receipt names the profile.

Set `request_key` on a new lease. With that key, another entry can recover its original start receipt. That entry must serve the same homes. A replay reports the original outcome. Check current status before using the handle.

For `submission_unresolved`, the original start has no confirmed receipt. Inspect the named profile before starting again.

For `compute_name_taken`, the requested lease name belongs to another profile. Select its owning profile. For `missing_home`, check that the configured profile directory exists. Then repeat the read.

A lease stays in that account for its lifetime. Use its name or handle for later calls. That includes resume and adoption. If two profiles have the same name or handle, supply `profile`.

`compute_list` labels each row with its profile. Supply `profile` for account-wide operations. Examples are `compute_reap` without a lease and `env_history`. An explicit environment target needs `profile` too.

The combined server checks the selected homes at startup. Their wire overrides must match. Keep separate entries for homes with different overrides. Or set `DOT_BRIDGE_WIRE_FILE` in the combined entry. It selects one file for all workers. Restart the entry after editing the settings.

### Move existing worker entries

1. Finish outstanding turns and collect their results. Run `dot_bridge profiles` and identify the four names. Save the four complete client entries. Include arguments, environment settings and scope.

   Codex stores them in the client home's `config.toml` under `mcp_servers`. Claude Code uses `mcpServers` in its user settings or the project's `.mcp.json`. Keep the profile homes in place.
2. In the client home receiving the combined entry, run `dot_bridge install-mcp --profiles a,b,c,d`. For Claude Code run `dot_bridge install-mcp --target claude-code --profiles a,b,c,d` in the intended scope. Use `--scope project` for a project entry. With a custom profile file or client home, add `--config PATH` and `--codex-home DIR`. Put them before `install-mcp`.

   The installer manages the entry named `dot_bridge`. Remove or disable saved worker entries with other names there. Keep any separately needed compute entries.
3. Restart or reconnect the client. Call `bridge_capabilities` and check the four profile labels.

   A client with this entry sees results from all four homes. Use distinct sign-ins for distinct upstream identities. Two homes can use the same sign-in. They share the remote account and its member limit. Use an explicit profile for work of a particular account. For an aggregate read, inspect `profile_errors` and retry an omitted home with `profile`.
4. To go back, uninstall with the same home and scope. For Codex run `dot_bridge install-mcp --uninstall`, then `dot_bridge install-skill --target codex --uninstall`. For Claude Code run `dot_bridge install-mcp --target claude-code --uninstall`, then `dot_bridge install-skill --target claude-code --uninstall`. For a custom Claude directory, add `--claude-config-dir DIR`. For project or local scope, use the project's `.claude` directory.

   Then restore or re-enable the saved entries. Include any original entry named `dot_bridge`. Reconnect the client. Restore individual entries to preserve intervening unrelated settings.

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

Pools use Dot credits by default. Pair `--allow-codex-credits` with repeatable `--codex-model MODEL`. Those models use Codex credits by default. Use `--dot-model-member MODEL=PROFILE` to assign Dot credits on a member.

Open places across those models with `dot_bridge gateway share set --codex --max 3`. Use 0 to 9223372036854775807. Zero, expiry or `dot_bridge gateway share remove --codex` closes new Codex admissions. Running turns keep their places through tool calls. An idle place stays reserved for 60 seconds, but another conversation takes it at once.

If every place is at work, requests wait in arrival order up to `--limit-wait`. `X-Dot-Bridge-Limit-Wait: N` sets a shorter wait in seconds, and 0 declines it. After it the answer is HTTP 429 `gateway_share_limit`. Follow `Retry-After` when present (at most 60 seconds). 

A closed cap has no Retry-After and no queue. Ask the gateway operator to reopen admissions. Local refusals before dispatch report `x-dot-bridge-billing: none`.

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
<!-- bridge-docs:end commands -->

<!-- bridge-docs:begin mcp -->
## Negotiated MCP tools

Replace HANDLE with the worker value from env_start and LEASE with a lease from compute_list.

On the client, call only tools that tools/list advertises. The gateway operator sets server flags. Each example shows a tool and its JSON arguments. Check the result for errors before using its data.

Over HTTP, `serve --mcp-tool-set legacy` omits the named workers. Over stdio, `mcp --tool-set full` adds `dot_supervise` when the variable `DOT_BRIDGE_WORKSPACE_ROOT` names an existing folder by its absolute path. It supervises work under that folder. `DOT_BRIDGE_PODMAN=1` lets supervision run tests.

`--allowed-file-root DIR` is the folder of the tools that move files: `dot_upload_file`, `dot_download_file`, `compute_push`, `compute_pull`, `env_push` and `env_pull`. Over stdio it is the working directory by default, and `--disable-file-tools` disables them. A gateway has them only with the option. A server without them lists them with the description `Disabled` and refuses a call with `file_tools_disabled`. `bridge_capabilities` shows the folder in `file_tools`, and `compute_list` in `file_root` with the tool set `compute`.

In the variant names, `credits` means `--allow-codex-credits`, which enables Codex routes. `root` means `--allowed-file-root`, which bounds workspace reads. `files` means `serve --mcp-result-root` on HTTP.

Without a result root, HTTP uses inline files. Destructive operations can require separate permission even when listed.

Personal fields require an explicit request where offered. Keep the default redaction for shared output.

Text clients get the refusal code, stage and correlation. A service policy refusal ends the turn with `cyber_policy`. This includes fork checks and batch work. Its outcome is `refused` and `retry_safe` is false. Stop retrying the request.

For worker calls, `isError=true` means the call failed without a usable result. Check `outcome` for `rpc_failure` (call failed), `worker_failure` (work failed), `cancelled_by_request` (caller stopped work) or `usable_draft` (partial answer).

### bridge_capabilities

`List models, limits and file roots. refresh=true for live data`

The default reply covers direct workers. Check `status`, `unknown` and `stale` for incomplete checks.

Check `defaults.model_status` and `defaults.model_observed_at`. `defaults.accepted_alternative` identifies a recently accepted catalog model. After a definite rejection, fallback tries the latest accepted model first. Remaining compatible models follow in catalog order. Refused and unsuitable models are skipped. An uncertain submission stops fallback. Named models stay pinned.

Account observations stay fresh for one hour. A refusal can affect default selection for six hours. Run `dot_bridge recovery reconcile REF` with `defaults.clear_ref` to clear that refusal. A later acceptance also clears it.

With `refresh=true`, check `models_source` and `models_age_s` for cached catalog results. Follow `next_call` once. If the refresh still lacks current evidence, run `dot_bridge doctor`.

Cached and refreshed replies list every catalog entry in `models`. Call `bridge_capabilities(refresh=true)` for model settings, examples, overhead and cloud details. This waits for quota, fork and cloud probes. The model catalog can refresh in the background.

If cloud data is missing, `capability_cache.cloud_config_last_known` can show prior checks and ages. Partial lists preserve prior checks. The detailed reply puts history at the top level. Use only current `cloud_config_state` and `managed_slot.free` for managed forks.

Use `bridge_capabilities(slot_only=true)` for the workspace member's fork slot alone. Check `retry_after_s` before retrying. The slot check excludes drafts.

Detailed replies give `freshness` by section. The catalog and capability caches have independent ages. A retry decision includes `retry_after_s`.

Check `settings_paths` for requested and confirmed fields per operation. Spawn reports selected settings in `helper_settings` for a batch. Check `confirmation_fields` for results. Use verbose waits and results for `settings.requested`.

Use a relative directory for `worker_result.dest`. Read `confirmed` on compact results and `assignments[].confirmed` on batch results. Roster rows give each member's line at `assignment_status.<name>.confirmed`. For details, call `worker_result` with `verbose=true`. Look up each worker by name in `settings.confirmed`.

`bridge_capabilities({})`

Required inputs are `none`.

Available with `stdio-profiles/full` (any options), `stdio-profiles/workers` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":false,"readOnlyHint":true},"description":"List models, limits and file roots. refresh=true for live data Profiles report local capacity.","inputSchema":{"additionalProperties":false,"properties":{"refresh":{"type":"boolean"},"slot_only":{"type":"boolean"}},"type":"object"},"name":"bridge_capabilities"}
```

Available with `http/full` (any options), `http/workers` (any options), `stdio/full` (any options), `stdio/workers` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":false,"readOnlyHint":true},"description":"List models, limits and file roots. refresh=true for live data","inputSchema":{"additionalProperties":false,"properties":{"refresh":{"type":"boolean"},"slot_only":{"type":"boolean"}},"type":"object"},"name":"bridge_capabilities"}
```

### compute_away

`Renew visible leases to maximum and check work.`

`compute_away({})`

Required inputs are `none`.

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Renew visible leases to maximum and check work.","inputSchema":{"additionalProperties":false,"properties":{"test":{"description":"Pause renewals, for example 10m, and report. Leases can expire.","type":"string"},"until":{"description":"ISO time.","type":"string"}},"type":"object"},"name":"compute_away"}
```

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Renew visible leases to maximum and check work.","inputSchema":{"additionalProperties":false,"properties":{"profile":{"enum":["a","b","c","d"],"type":"string"},"test":{"description":"Pause renewals, for example 10m, and report. Leases can expire.","type":"string"},"until":{"description":"ISO time.","type":"string"}},"type":"object"},"name":"compute_away"}
```

### compute_back

`Lease changes and job exits since timer pass.`

`compute_back({})`

Required inputs are `none`.

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":true},"description":"Lease changes and job exits since timer pass.","inputSchema":{"additionalProperties":false,"properties":{},"type":"object"},"name":"compute_back"}
```

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"readOnlyHint":true},"description":"Lease changes and job exits since timer pass.","inputSchema":{"additionalProperties":false,"properties":{"profile":{"enum":["a","b","c","d"],"type":"string"}},"type":"object"},"name":"compute_back"}
```

### compute_checkpoint

`Copy the outputs to the profile as a verified ZIP.`

`compute_checkpoint({"lease": "LEASE"})`

Required inputs are `lease`.

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Copy the outputs to the profile as a verified ZIP.","inputSchema":{"additionalProperties":false,"properties":{"lease":{"description":"Handle or name.","type":"string"},"verbose":{"description":"Full report.","type":"boolean"}},"required":["lease"],"type":"object"},"name":"compute_checkpoint"}
```

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Copy the outputs to the profile as a verified ZIP.","inputSchema":{"additionalProperties":false,"properties":{"lease":{"description":"Handle or name.","type":"string"},"profile":{"enum":["a","b","c","d"],"type":"string"},"verbose":{"description":"Full report.","type":"boolean"}},"required":["lease"],"type":"object"},"name":"compute_checkpoint"}
```

### compute_down

`Copy the outputs and end the lease. Unsaved work needs yes.`

`compute_down({"lease": "LEASE"})`

Required inputs are `lease`.

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Copy the outputs and end the lease. Unsaved work needs yes.","inputSchema":{"additionalProperties":false,"properties":{"lease":{"description":"Handle or name.","type":"string"},"skip_copy":{"description":"Skip the final output copy. Unsaved or unknown work blocks this even with yes. Files without a checkpoint are lost.","type":"boolean"},"verbose":{"description":"Full report.","type":"boolean"},"yes":{"description":"Stop anyway.","type":"boolean"}},"required":["lease"],"type":"object"},"name":"compute_down"}
```

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Copy the outputs and end the lease. Unsaved work needs yes.","inputSchema":{"additionalProperties":false,"properties":{"lease":{"description":"Handle or name.","type":"string"},"profile":{"enum":["a","b","c","d"],"type":"string"},"skip_copy":{"description":"Skip the final output copy. Unsaved or unknown work blocks this even with yes. Files without a checkpoint are lost.","type":"boolean"},"verbose":{"description":"Full report.","type":"boolean"},"yes":{"description":"Stop anyway.","type":"boolean"}},"required":["lease"],"type":"object"},"name":"compute_down"}
```

### compute_exec

`Run argv in a lease over SSH. Returns exit_code, stdout, stderr (capped).`

`compute_exec({"argv": ["uname", "-a"], "lease": "LEASE"})`

Required inputs are `lease, argv`.

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Run argv in a lease over SSH. Returns exit_code, stdout, stderr (capped).","inputSchema":{"additionalProperties":false,"properties":{"argv":{"items":{"type":"string"},"minItems":1,"type":"array"},"lease":{"description":"Handle or name.","type":"string"},"output_bytes_cap":{"maximum":8388608,"minimum":1,"type":"integer"},"route":{"default":"auto","enum":["auto","portal","tailnet","rendezvous"],"type":"string"},"timeout_ms":{"maximum":600000,"minimum":1000,"type":"integer"}},"required":["lease","argv"],"type":"object"},"name":"compute_exec"}
```

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Run argv in a lease over SSH. Returns exit_code, stdout, stderr (capped).","inputSchema":{"additionalProperties":false,"properties":{"argv":{"items":{"type":"string"},"minItems":1,"type":"array"},"lease":{"description":"Handle or name.","type":"string"},"output_bytes_cap":{"maximum":8388608,"minimum":1,"type":"integer"},"profile":{"enum":["a","b","c","d"],"type":"string"},"route":{"default":"auto","enum":["auto","portal","tailnet","rendezvous"],"type":"string"},"timeout_ms":{"maximum":600000,"minimum":1000,"type":"integer"}},"required":["lease","argv"],"type":"object"},"name":"compute_exec"}
```

### compute_extend

`Extend to ttl from now, keep renewed, or grow the guest disk.`

`compute_extend({"lease": "LEASE", "ttl": "90m"})`

Required inputs are `lease`.

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Extend to ttl from now, keep renewed, or grow the guest disk.","inputSchema":{"additionalProperties":false,"properties":{"disk":{"description":"New size in GB.","type":"string"},"keep":{"description":"48h, ISO time, on or off.","type":"string"},"lease":{"description":"Handle or name.","type":"string"},"ttl":{"description":"Like 90m.","type":"string"},"verbose":{"description":"Full report.","type":"boolean"}},"required":["lease"],"type":"object"},"name":"compute_extend"}
```

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false},"description":"Extend to ttl from now, keep renewed, or grow the guest disk.","inputSchema":{"additionalProperties":false,"properties":{"disk":{"description":"New size in GB.","type":"string"},"keep":{"description":"48h, ISO time, on or off.","type":"string"},"lease":{"description":"Handle or name.","type":"string"},"profile":{"enum":["a","b","c","d"],"type":"string"},"ttl":{"description":"Like 90m.","type":"string"},"verbose":{"description":"Full report.","type":"boolean"}},"required":["lease"],"type":"object"},"name":"compute_extend"}
```

### compute_job

`Lease jobs: start, list, log, wait, stop. Follow next for the same run.`

`compute_job({"action": "start", "argv": ["make", "test"], "lease": "LEASE"})`

Required inputs are `lease, action`.

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Lease jobs: start, list, log, wait, stop. Follow next for the same run.","inputSchema":{"additionalProperties":false,"properties":{"action":{"enum":["start","list","log","wait","stop"],"type":"string"},"argv":{"description":"For start.","items":{"type":"string"},"minItems":1,"type":"array"},"cwd":{"description":"For start.","type":"string"},"id":{"pattern":"^[0-9a-f]{8}$","type":"string"},"lease":{"description":"Handle or name.","type":"string"},"name":{"description":"Job.","type":"string"},"request_id":{"description":"For start retries.","pattern":"^[0-9a-f]{32}$","type":"string"},"since":{"description":"Log: next_since.","minimum":0,"type":"integer"},"timeout_s":{"default":25,"maximum":120,"minimum":1,"type":"integer"}},"required":["lease","action"],"type":"object"},"name":"compute_job"}
```

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Lease jobs: start, list, log, wait, stop. Follow next for the same run.","inputSchema":{"additionalProperties":false,"properties":{"action":{"enum":["start","list","log","wait","stop"],"type":"string"},"argv":{"description":"For start.","items":{"type":"string"},"minItems":1,"type":"array"},"cwd":{"description":"For start.","type":"string"},"id":{"pattern":"^[0-9a-f]{8}$","type":"string"},"lease":{"description":"Handle or name.","type":"string"},"name":{"description":"Job.","type":"string"},"profile":{"enum":["a","b","c","d"],"type":"string"},"request_id":{"description":"For start retries.","pattern":"^[0-9a-f]{32}$","type":"string"},"since":{"description":"Log: next_since.","minimum":0,"type":"integer"},"timeout_s":{"default":25,"maximum":120,"minimum":1,"type":"integer"}},"required":["lease","action"],"type":"object"},"name":"compute_job"}
```

### compute_list

`List profile leases, cloud resources and bridge records.`

`compute_list({"offline": true})`

Required inputs are `none`.

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":true},"description":"List profile leases, cloud resources and bridge records.","inputSchema":{"additionalProperties":false,"properties":{"offline":{"description":"Local records only.","type":"boolean"},"verbose":{"description":"Full report.","type":"boolean"}},"type":"object"},"name":"compute_list"}
```

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"readOnlyHint":true},"description":"List profile leases, cloud resources and bridge records.","inputSchema":{"additionalProperties":false,"properties":{"offline":{"description":"Local records only.","type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"},"verbose":{"description":"Full report.","type":"boolean"}},"type":"object"},"name":"compute_list"}
```

### compute_pull

`Download from the lease and verify SHA-256.`

`compute_pull({"lease": "LEASE", "local": "output.txt", "remote": "work/out.txt"})`

Required inputs are `lease, remote, local`.

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Download from the lease and verify SHA-256.","inputSchema":{"additionalProperties":false,"properties":{"force":{"type":"boolean"},"lease":{"description":"Handle or name.","type":"string"},"local":{"description":"Below --allowed-file-root. Use /.","type":"string"},"remote":{"type":"string"},"route":{"default":"auto","enum":["auto","portal","tailnet","rendezvous"],"type":"string"},"timeout_ms":{"maximum":600000,"minimum":1000,"type":"integer"}},"required":["lease","remote","local"],"type":"object"},"name":"compute_pull"}
```

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Download from the lease and verify SHA-256.","inputSchema":{"additionalProperties":false,"properties":{"force":{"type":"boolean"},"lease":{"description":"Handle or name.","type":"string"},"local":{"description":"Below --allowed-file-root. Use /.","type":"string"},"profile":{"enum":["a","b","c","d"],"type":"string"},"remote":{"type":"string"},"route":{"default":"auto","enum":["auto","portal","tailnet","rendezvous"],"type":"string"},"timeout_ms":{"maximum":600000,"minimum":1000,"type":"integer"}},"required":["lease","remote","local"],"type":"object"},"name":"compute_pull"}
```

### compute_push

`Upload to the lease and verify SHA-256.`

`compute_push({"lease": "LEASE", "local": "input.txt", "remote": "work/in.txt"})`

Required inputs are `lease, local, remote`.

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Upload to the lease and verify SHA-256.","inputSchema":{"additionalProperties":false,"properties":{"lease":{"description":"Handle or name.","type":"string"},"local":{"description":"Below --allowed-file-root. Use /.","type":"string"},"remote":{"type":"string"},"route":{"default":"auto","enum":["auto","portal","tailnet","rendezvous"],"type":"string"},"timeout_ms":{"maximum":600000,"minimum":1000,"type":"integer"}},"required":["lease","local","remote"],"type":"object"},"name":"compute_push"}
```

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Upload to the lease and verify SHA-256.","inputSchema":{"additionalProperties":false,"properties":{"lease":{"description":"Handle or name.","type":"string"},"local":{"description":"Below --allowed-file-root. Use /.","type":"string"},"profile":{"enum":["a","b","c","d"],"type":"string"},"remote":{"type":"string"},"route":{"default":"auto","enum":["auto","portal","tailnet","rendezvous"],"type":"string"},"timeout_ms":{"maximum":600000,"minimum":1000,"type":"integer"}},"required":["lease","local","remote"],"type":"object"},"name":"compute_push"}
```

### compute_reap

`Finish pending cleanup of one lease (stdio, no lease: of all).`

`compute_reap({"dry_run": true, "lease": "LEASE"})`

Required inputs are `none`.

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Finish pending cleanup of one lease (stdio, no lease: of all).","inputSchema":{"additionalProperties":false,"properties":{"dry_run":{"type":"boolean"},"lease":{"description":"Handle or name.","type":"string"},"verbose":{"description":"Full report.","type":"boolean"}},"type":"object"},"name":"compute_reap"}
```

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Finish pending cleanup of one lease (stdio, no lease: of all).","inputSchema":{"additionalProperties":false,"properties":{"dry_run":{"type":"boolean"},"lease":{"description":"Handle or name.","type":"string"},"profile":{"description":"Required for profile-wide reap.","enum":["a","b","c","d"],"type":"string"},"verbose":{"description":"Full report.","type":"boolean"}},"type":"object"},"name":"compute_reap"}
```

### compute_replace

`Preview replacement of one lease or the unfit leases. Set yes after review. The original stays until expiry unless end_old is true.`

`compute_replace({"lease": "LEASE"})`

Required inputs are `none`.

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Preview replacement of one lease or the unfit leases. Set yes after review. The original stays until expiry unless end_old is true.","inputSchema":{"additionalProperties":false,"properties":{"dry_run":{"description":"Preview access handover without leasing candidates.","type":"boolean"},"end_old":{"type":"boolean"},"expect":{"items":{"type":"string"},"type":"array"},"inputs":{"items":{"type":"string"},"type":"array"},"lease":{"description":"Handle or name.","type":"string"},"trial":{"type":"string"},"unfit":{"type":"boolean"},"yes":{"type":"boolean"}},"type":"object"},"name":"compute_replace"}
```

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Preview replacement of one lease or the unfit leases. Set yes after review. The original stays until expiry unless end_old is true.","inputSchema":{"additionalProperties":false,"properties":{"dry_run":{"description":"Preview access handover without leasing candidates.","type":"boolean"},"end_old":{"type":"boolean"},"expect":{"items":{"type":"string"},"type":"array"},"inputs":{"items":{"type":"string"},"type":"array"},"lease":{"description":"Handle or name.","type":"string"},"profile":{"enum":["a","b","c","d"],"type":"string"},"trial":{"type":"string"},"unfit":{"type":"boolean"},"yes":{"type":"boolean"}},"type":"object"},"name":"compute_replace"}
```

### compute_status

`Live proof, routes, checks, deadline and next step of a lease.`

`compute_status({"lease": "LEASE"})`

Required inputs are `lease`.

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":true},"description":"Live proof, routes, checks, deadline and next step of a lease.","inputSchema":{"additionalProperties":false,"properties":{"lease":{"description":"Handle or name.","type":"string"},"verbose":{"description":"Full report.","type":"boolean"}},"required":["lease"],"type":"object"},"name":"compute_status"}
```

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"readOnlyHint":true},"description":"Live proof, routes, checks, deadline and next step of a lease.","inputSchema":{"additionalProperties":false,"properties":{"lease":{"description":"Handle or name.","type":"string"},"profile":{"enum":["a","b","c","d"],"type":"string"},"verbose":{"description":"Full report.","type":"boolean"}},"required":["lease"],"type":"object"},"name":"compute_status"}
```

### compute_up

`Lease a draft with a guest and verify SSH. No model turn. resume rechecks. compute_down removes it.`

`compute_up({"ttl": "2h"})`

Required inputs are `none`.

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Lease a draft with a guest and verify SSH. No model turn. resume rechecks. compute_down removes it.","inputSchema":{"additionalProperties":false,"properties":{"compute_configuration":{"description":"Name.","type":"string"},"group":{"description":"ssh NAME among its leases.","type":"string"},"keep":{"description":"Auto-renew: 48h or on.","type":"string"},"name":{"description":"dev gives dev.dbr.","type":"string"},"net":{"enum":["passt","podnet"],"type":"string"},"no_fallback":{"type":"boolean"},"outputs":{"description":"Checkpoint paths.","items":{"type":"string"},"type":"array"},"plain":{"description":"No guest.","type":"boolean"},"ram_percent":{"enum":[80,90],"type":"integer"},"resume":{"description":"Handle or name.","type":"string"},"route":{"default":"auto","enum":["auto","portal","tailnet"],"type":"string"},"setup":{"description":"Setup script below the server file root.","type":"string"},"setup_timeout":{"description":"Setup time limit, e.g. 10m. Default unlimited.","type":"string"},"size":{"description":"Like 4v24g53d.","type":"string"},"tailnet":{"enum":["persistent","ephemeral"],"type":"string"},"ttl":{"default":"2h","type":"string"},"verbose":{"description":"Full report.","type":"boolean"},"via":{"enum":["warp","out"],"type":"string"}},"type":"object"},"name":"compute_up"}
```

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Lease a draft with a guest and verify SSH. No model turn. resume rechecks. compute_down removes it.","inputSchema":{"additionalProperties":false,"properties":{"compute_configuration":{"description":"Name.","type":"string"},"group":{"description":"ssh NAME among its leases.","type":"string"},"keep":{"description":"Auto-renew: 48h or on.","type":"string"},"name":{"description":"dev gives dev.dbr.","type":"string"},"net":{"enum":["passt","podnet"],"type":"string"},"no_fallback":{"type":"boolean"},"outputs":{"description":"Checkpoint paths.","items":{"type":"string"},"type":"array"},"plain":{"description":"No guest.","type":"boolean"},"profile":{"default":"auto","enum":["auto","a","b","c","d"],"type":"string"},"ram_percent":{"enum":[80,90],"type":"integer"},"request_key":{"description":"Replay the original start receipt.","maxLength":128,"minLength":1,"type":"string"},"resume":{"description":"Handle or name.","type":"string"},"route":{"default":"auto","enum":["auto","portal","tailnet"],"type":"string"},"setup":{"description":"Setup script below the server file root.","type":"string"},"setup_timeout":{"description":"Setup time limit, e.g. 10m. Default unlimited.","type":"string"},"size":{"description":"Like 4v24g53d.","type":"string"},"tailnet":{"enum":["persistent","ephemeral"],"type":"string"},"ttl":{"default":"2h","type":"string"},"verbose":{"description":"Full report.","type":"boolean"},"via":{"enum":["warp","out"],"type":"string"}},"type":"object"},"name":"compute_up"}
```

### dot_activity

`List Dot activity topics or items inside a specific topic.`

`dot_activity({})`

Required inputs are `none`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":true},"description":"List Dot activity topics or items inside a specific topic.","inputSchema":{"additionalProperties":false,"properties":{"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"},"topic_id":{"type":"string"}},"type":"object"},"name":"dot_activity"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"readOnlyHint":true},"description":"List Dot activity topics or items inside a specific topic.","inputSchema":{"additionalProperties":false,"properties":{"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"},"topic_id":{"type":"string"}},"type":"object"},"name":"dot_activity"}
```

### dot_analytics

`Summarize usage, quota and latency. Group by client for hourly counts.`

`dot_analytics({})`

Required inputs are `none`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":true},"description":"Summarize usage, quota and latency. Group by client for hourly counts.","inputSchema":{"additionalProperties":false,"properties":{"group_by":{"enum":["model","project","profile","plane","effort","day","host","account","pool","surface","client"],"type":"string"},"include_breakdown":{"type":"boolean"},"include_history":{"type":"boolean"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"},"project":{"type":"string"},"since":{"type":"string"}},"type":"object"},"name":"dot_analytics"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"readOnlyHint":true},"description":"Summarize usage, quota and latency. Group by client for hourly counts.","inputSchema":{"additionalProperties":false,"properties":{"group_by":{"enum":["model","project","profile","plane","effort","day","host","account","pool","surface","client"],"type":"string"},"include_breakdown":{"type":"boolean"},"include_history":{"type":"boolean"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"},"project":{"type":"string"},"since":{"type":"string"}},"type":"object"},"name":"dot_analytics"}
```

### dot_automation_action

`Update status or remove a Dot automation.`

`dot_automation_action({"action": "set_status", "payload": {"id": "JOB_ID", "status": "paused"}})`

Required inputs are `action, payload`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Update status or remove a Dot automation.","inputSchema":{"additionalProperties":false,"properties":{"action":{"enum":["set_status","remove"],"type":"string"},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"payload":{"description":"For remove, pass id from dot_automations. For set_status, pass id and status. Check any field details in the error.","type":"object"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"}},"required":["action","payload"],"type":"object"},"name":"dot_automation_action"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Update status or remove a Dot automation.","inputSchema":{"additionalProperties":false,"properties":{"action":{"enum":["set_status","remove"],"type":"string"},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"payload":{"description":"For remove, pass id from dot_automations. For set_status, pass id and status. Check any field details in the error.","type":"object"},"profile":{"enum":["a","b","c","d"],"type":"string"}},"required":["action","payload"],"type":"object"},"name":"dot_automation_action"}
```

### dot_automations

`List automations configured on a Dot.`

`dot_automations({})`

Required inputs are `none`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":true},"description":"List automations configured on a Dot.","inputSchema":{"additionalProperties":false,"properties":{"cursor":{"type":"string"},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"limit":{"type":"integer"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"}},"type":"object"},"name":"dot_automations"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"readOnlyHint":true},"description":"List automations configured on a Dot.","inputSchema":{"additionalProperties":false,"properties":{"cursor":{"type":"string"},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"limit":{"type":"integer"},"profile":{"enum":["a","b","c","d"],"type":"string"}},"type":"object"},"name":"dot_automations"}
```

### dot_cloud_computer_action

`Wake or recreate a Dot environment.`

`dot_cloud_computer_action({"action": "wake"})`

Required inputs are `action`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Wake or recreate a Dot environment.","inputSchema":{"additionalProperties":false,"properties":{"action":{"enum":["wake","recreate"],"type":"string"},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"}},"required":["action"],"type":"object"},"name":"dot_cloud_computer_action"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Wake or recreate a Dot environment.","inputSchema":{"additionalProperties":false,"properties":{"action":{"enum":["wake","recreate"],"type":"string"},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"}},"required":["action"],"type":"object"},"name":"dot_cloud_computer_action"}
```

### dot_cloud_computer_status

`Read the cloud/local runtime environment status for a Dot.`

`dot_cloud_computer_status({})`

Required inputs are `none`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":true},"description":"Read the cloud/local runtime environment status for a Dot.","inputSchema":{"additionalProperties":false,"properties":{"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"}},"type":"object"},"name":"dot_cloud_computer_status"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"readOnlyHint":true},"description":"Read the cloud/local runtime environment status for a Dot.","inputSchema":{"additionalProperties":false,"properties":{"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"}},"type":"object"},"name":"dot_cloud_computer_status"}
```

### dot_computer_action

`Connect, replace or disconnect one of a Dot's computers.`

For `connect` and `connect-and-replace`, the bridge reads the Dot's computer list. It passes `thread_id` as `expected_thread_id` in the query. The JSON body is empty. If the list lacks `thread_id`, check the Dot thread.

`dot_computer_action({"action": "connect", "environment_id": "ENV_ID"})`

Required inputs are `environment_id, action`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Connect, replace or disconnect one of a Dot's computers.","inputSchema":{"additionalProperties":false,"properties":{"action":{"enum":["connect","connect-and-replace","disconnect"],"type":"string"},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"environment_id":{"type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"}},"required":["environment_id","action"],"type":"object"},"name":"dot_computer_action"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Connect, replace or disconnect one of a Dot's computers.","inputSchema":{"additionalProperties":false,"properties":{"action":{"enum":["connect","connect-and-replace","disconnect"],"type":"string"},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"environment_id":{"type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"}},"required":["environment_id","action"],"type":"object"},"name":"dot_computer_action"}
```

### dot_computers

`List local and shareable computers linked to a Dot.`

`dot_computers({})`

Required inputs are `none`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":true},"description":"List local and shareable computers linked to a Dot.","inputSchema":{"additionalProperties":false,"properties":{"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_cloud":{"type":"boolean"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"include_shareable_computers":{"type":"boolean"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"}},"type":"object"},"name":"dot_computers"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"readOnlyHint":true},"description":"List local and shareable computers linked to a Dot.","inputSchema":{"additionalProperties":false,"properties":{"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_cloud":{"type":"boolean"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"include_shareable_computers":{"type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"}},"type":"object"},"name":"dot_computers"}
```

### dot_delegate

`Delegate to the persistent Dot room (default) or an isolated subagent (Codex credit opt-in).`

`dot_delegate({"task": "Review the parser", "wait": false})`

Required inputs are `task`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Delegate to the persistent Dot room (default) or an isolated subagent (Codex credit opt-in).","inputSchema":{"additionalProperties":false,"properties":{"context_window":{"description":"Tokens; the upper bound is the catalog's largest window (see dot_models).","oneOf":[{"minimum":32000,"type":"integer","x-catalog":"context_window"},{"const":"default"}]},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"effort":{"type":"string"},"ephemeral":{"type":"boolean"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"mode":{"default":"room","enum":["room","subagent"],"type":"string"},"model":{"type":"string"},"name":{"minLength":1,"type":"string"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"},"queue_timeout":{"maximum":120,"minimum":0,"type":"number"},"service_tier":{"type":"string"},"task":{"minLength":1,"type":"string"},"timeout":{"type":"number"},"wait":{"default":true,"type":"boolean"}},"required":["task"],"type":"object"},"name":"dot_delegate"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false},"description":"Delegate to the persistent Dot room (default) or an isolated subagent (Codex credit opt-in).","inputSchema":{"additionalProperties":false,"properties":{"context_window":{"description":"Tokens; the upper bound is the catalog's largest window (see dot_models).","oneOf":[{"minimum":32000,"type":"integer","x-catalog":"context_window"},{"const":"default"}]},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"effort":{"type":"string"},"ephemeral":{"type":"boolean"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"mode":{"default":"room","enum":["room","subagent"],"type":"string"},"model":{"type":"string"},"name":{"minLength":1,"type":"string"},"profile":{"enum":["a","b","c","d"],"type":"string"},"queue_timeout":{"maximum":120,"minimum":0,"type":"number"},"service_tier":{"type":"string"},"task":{"minLength":1,"type":"string"},"timeout":{"type":"number"},"wait":{"default":true,"type":"boolean"}},"required":["task"],"type":"object"},"name":"dot_delegate"}
```

### dot_delegate_cancel

`Cancel an active delegation and interrupt its backend turn.`

`dot_delegate_cancel({"id": "JOB_ID"})`

Required inputs are `id`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Cancel an active delegation and interrupt its backend turn.","inputSchema":{"additionalProperties":false,"properties":{"id":{"type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"}},"required":["id"],"type":"object"},"name":"dot_delegate_cancel"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Cancel an active delegation and interrupt its backend turn.","inputSchema":{"additionalProperties":false,"properties":{"id":{"type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"}},"required":["id"],"type":"object"},"name":"dot_delegate_cancel"}
```

### dot_delegate_list

`List this profile's recent background or saved delegations.`

`dot_delegate_list({})`

Required inputs are `none`.

Available with `http/full` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":false,"readOnlyHint":true},"description":"List this profile's recent background or saved delegations.","inputSchema":{"additionalProperties":false,"properties":{"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"}},"type":"object"},"name":"dot_delegate_list"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":false,"readOnlyHint":true},"description":"List this profile's recent background or saved delegations.","inputSchema":{"additionalProperties":false,"properties":{"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"}},"type":"object"},"name":"dot_delegate_list"}
```

### dot_delegate_status

`Poll or wait for the status of an active or completed delegation.`

`dot_delegate_status({"id": "JOB_ID"})`

Required inputs are `id`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":false,"readOnlyHint":true},"description":"Poll or wait for the status of an active or completed delegation.","inputSchema":{"additionalProperties":false,"properties":{"id":{"minLength":1,"type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"},"timeout":{"type":"number"},"wait":{"default":false,"type":"boolean"}},"required":["id"],"type":"object"},"name":"dot_delegate_status"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":false,"readOnlyHint":true},"description":"Poll or wait for the status of an active or completed delegation.","inputSchema":{"additionalProperties":false,"properties":{"id":{"minLength":1,"type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"},"timeout":{"type":"number"},"wait":{"default":false,"type":"boolean"}},"required":["id"],"type":"object"},"name":"dot_delegate_status"}
```

### dot_delegate_wait_any

`Poll in input order by default. Wait up to 120 seconds. Repeat with remaining IDs for more answers.`

`dot_delegate_wait_any({"ids": ["JOB_ID"]})`

Required inputs are `ids`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":false,"readOnlyHint":true},"description":"Poll in input order by default. Wait up to 120 seconds. Repeat with remaining IDs for more answers.","inputSchema":{"additionalProperties":false,"properties":{"ids":{"items":{"minLength":1,"type":"string"},"maxItems":32,"minItems":1,"type":"array"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"},"timeout":{"default":0,"maximum":120,"minimum":0,"type":"number"}},"required":["ids"],"type":"object"},"name":"dot_delegate_wait_any"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":false,"readOnlyHint":true},"description":"Poll in input order by default. Wait up to 120 seconds. Repeat with remaining IDs for more answers.","inputSchema":{"additionalProperties":false,"properties":{"ids":{"items":{"minLength":1,"type":"string"},"maxItems":32,"minItems":1,"type":"array"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"},"timeout":{"default":0,"maximum":120,"minimum":0,"type":"number"}},"required":["ids"],"type":"object"},"name":"dot_delegate_wait_any"}
```

### dot_download_file

`Download a file attachment from a Dot room into the server allowed root.`

`dot_download_file({"dest_path": "report.txt", "file_id": "FILE_ID"})`

Required inputs are `file_id, dest_path`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Download a file attachment from a Dot room into the server allowed root.","inputSchema":{"additionalProperties":false,"properties":{"dest_path":{"type":"string"},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"file_id":{"type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"max_bytes":{"type":"integer"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"}},"required":["file_id","dest_path"],"type":"object"},"name":"dot_download_file"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Download a file attachment from a Dot room into the server allowed root.","inputSchema":{"additionalProperties":false,"properties":{"dest_path":{"type":"string"},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"file_id":{"type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"max_bytes":{"type":"integer"},"profile":{"enum":["a","b","c","d"],"type":"string"}},"required":["file_id","dest_path"],"type":"object"},"name":"dot_download_file"}
```

### dot_elicitation_get

`Inspect an interactive card or elicitation on a Dot message.`

`dot_elicitation_get({"message_id": "MSG_ID"})`

Required inputs are `message_id`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":true},"description":"Inspect an interactive card or elicitation on a Dot message.","inputSchema":{"additionalProperties":false,"properties":{"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"message_id":{"type":"string"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"}},"required":["message_id"],"type":"object"},"name":"dot_elicitation_get"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"readOnlyHint":true},"description":"Inspect an interactive card or elicitation on a Dot message.","inputSchema":{"additionalProperties":false,"properties":{"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"message_id":{"type":"string"},"profile":{"enum":["a","b","c","d"],"type":"string"}},"required":["message_id"],"type":"object"},"name":"dot_elicitation_get"}
```

### dot_elicitation_respond

`Submit an approval or form response to a Dot elicitation.`

`dot_elicitation_respond({"message_id": "MSG_ID", "response": {"action": "decline"}})`

Required inputs are `message_id, response`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Submit an approval or form response to a Dot elicitation.","inputSchema":{"additionalProperties":false,"properties":{"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"message_id":{"type":"string"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"},"response":{"type":"object"}},"required":["message_id","response"],"type":"object"},"name":"dot_elicitation_respond"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Submit an approval or form response to a Dot elicitation.","inputSchema":{"additionalProperties":false,"properties":{"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"message_id":{"type":"string"},"profile":{"enum":["a","b","c","d"],"type":"string"},"response":{"type":"object"}},"required":["message_id","response"],"type":"object"},"name":"dot_elicitation_respond"}
```

### dot_exec_activity

`Inspect recent Plane 3 exec-server commands, file operations, and exits for one thread_id.`

`dot_exec_activity({"thread_id": "THREAD_ID"})`

Required inputs are `thread_id`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":false,"readOnlyHint":true},"description":"Inspect recent Plane 3 exec-server commands, file operations, and exits for one thread_id.","inputSchema":{"additionalProperties":false,"properties":{"days":{"maximum":30,"minimum":1,"type":"integer"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"limit":{"maximum":500,"minimum":1,"type":"integer"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"},"thread_id":{"type":"string"}},"required":["thread_id"],"type":"object"},"name":"dot_exec_activity"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":false,"readOnlyHint":true},"description":"Inspect recent Plane 3 exec-server commands, file operations, and exits for one thread_id.","inputSchema":{"additionalProperties":false,"properties":{"days":{"maximum":30,"minimum":1,"type":"integer"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"limit":{"maximum":500,"minimum":1,"type":"integer"},"profile":{"enum":["a","b","c","d"],"type":"string"},"thread_id":{"type":"string"}},"required":["thread_id"],"type":"object"},"name":"dot_exec_activity"}
```

### dot_exec_agents

`Summarize Plane 3 local exec-server agent threads, running commands, and file/HTTP activity.`

`dot_exec_agents({})`

Required inputs are `none`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":false,"readOnlyHint":true},"description":"Summarize Plane 3 local exec-server agent threads, running commands, and file/HTTP activity.","inputSchema":{"additionalProperties":false,"properties":{"days":{"maximum":30,"minimum":1,"type":"integer"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"}},"type":"object"},"name":"dot_exec_agents"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":false,"readOnlyHint":true},"description":"Summarize Plane 3 local exec-server agent threads, running commands, and file/HTTP activity.","inputSchema":{"additionalProperties":false,"properties":{"days":{"maximum":30,"minimum":1,"type":"integer"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"}},"type":"object"},"name":"dot_exec_agents"}
```

### dot_exec_command_output

`Read bounded redacted stdout/stderr and exit code for one Plane 3 exec-server tool_call_id.`

`dot_exec_command_output({"tool_call_id": "CALL_ID"})`

Required inputs are `tool_call_id`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":false,"readOnlyHint":true},"description":"Read bounded redacted stdout/stderr and exit code for one Plane 3 exec-server tool_call_id.","inputSchema":{"additionalProperties":false,"properties":{"days":{"maximum":30,"minimum":1,"type":"integer"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"max_chars":{"maximum":262144,"minimum":256,"type":"integer"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"},"tool_call_id":{"type":"string"}},"required":["tool_call_id"],"type":"object"},"name":"dot_exec_command_output"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":false,"readOnlyHint":true},"description":"Read bounded redacted stdout/stderr and exit code for one Plane 3 exec-server tool_call_id.","inputSchema":{"additionalProperties":false,"properties":{"days":{"maximum":30,"minimum":1,"type":"integer"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"max_chars":{"maximum":262144,"minimum":256,"type":"integer"},"profile":{"enum":["a","b","c","d"],"type":"string"},"tool_call_id":{"type":"string"}},"required":["tool_call_id"],"type":"object"},"name":"dot_exec_command_output"}
```

### dot_exec_kill

`Find and optionally tree-terminate local exec-server child processes tagged with CODEX_THREAD_ID.`

`dot_exec_kill({"thread_id": "THREAD_ID"})`

Required inputs are `thread_id`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":false,"readOnlyHint":false},"description":"Find and optionally tree-terminate local exec-server child processes tagged with CODEX_THREAD_ID.","inputSchema":{"additionalProperties":false,"properties":{"dry_run":{"type":"boolean"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"},"thread_id":{"type":"string"},"tool_call_id":{"type":"string"}},"required":["thread_id"],"type":"object"},"name":"dot_exec_kill"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"openWorldHint":false},"description":"Find and optionally tree-terminate local exec-server child processes tagged with CODEX_THREAD_ID.","inputSchema":{"additionalProperties":false,"properties":{"dry_run":{"type":"boolean"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"},"thread_id":{"type":"string"},"tool_call_id":{"type":"string"}},"required":["thread_id"],"type":"object"},"name":"dot_exec_kill"}
```

### dot_list

`List ChatGPT Dots on the active account.`

`dot_list({})`

Required inputs are `none`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":true},"description":"List ChatGPT Dots on the active account.","inputSchema":{"additionalProperties":false,"properties":{"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"},"refresh":{"type":"boolean"}},"type":"object"},"name":"dot_list"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"readOnlyHint":true},"description":"List ChatGPT Dots on the active account.","inputSchema":{"additionalProperties":false,"properties":{"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"},"refresh":{"type":"boolean"}},"type":"object"},"name":"dot_list"}
```

### dot_mark_read

`Mark a Dot room read up to an ISO-8601 UTC timestamp.`

`dot_mark_read({})`

Required inputs are `none`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":false},"description":"Mark a Dot room read up to an ISO-8601 UTC timestamp.","inputSchema":{"additionalProperties":false,"properties":{"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"last_read_at":{"type":"string"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"}},"type":"object"},"name":"dot_mark_read"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true},"description":"Mark a Dot room read up to an ISO-8601 UTC timestamp.","inputSchema":{"additionalProperties":false,"properties":{"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"last_read_at":{"type":"string"},"profile":{"enum":["a","b","c","d"],"type":"string"}},"type":"object"},"name":"dot_mark_read"}
```

### dot_models

`List Codex Cloud models merged with /wham/models context windows and supported efforts.`

`dot_models({})`

Required inputs are `none`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":true},"description":"List Codex Cloud models merged with /wham/models context windows and supported efforts.","inputSchema":{"additionalProperties":false,"properties":{"include_hidden":{"type":"boolean"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"}},"type":"object"},"name":"dot_models"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"readOnlyHint":true},"description":"List Codex Cloud models merged with /wham/models context windows and supported efforts.","inputSchema":{"additionalProperties":false,"properties":{"include_hidden":{"type":"boolean"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"}},"type":"object"},"name":"dot_models"}
```

### dot_plugins

`List installed plugins visible to this profile's sign-in.`

`dot_plugins({})`

Required inputs are `none`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":true},"description":"List installed plugins visible to this profile's sign-in.","inputSchema":{"additionalProperties":false,"properties":{"dot":{"description":"Validate this Dot without filtering the list.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"}},"type":"object"},"name":"dot_plugins"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"readOnlyHint":true},"description":"List installed plugins visible to this profile's sign-in.","inputSchema":{"additionalProperties":false,"properties":{"dot":{"description":"Validate this Dot without filtering the list.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"}},"type":"object"},"name":"dot_plugins"}
```

### dot_project_archive

`Archive a project session and its remote cloud thread.`

`dot_project_archive({"project_id": "alpha"})`

Required inputs are `project_id`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Archive a project session and its remote cloud thread.","inputSchema":{"additionalProperties":false,"properties":{"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"},"project_id":{"type":"string"},"remove":{"type":"boolean"}},"required":["project_id"],"type":"object"},"name":"dot_project_archive"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Archive a project session and its remote cloud thread.","inputSchema":{"additionalProperties":false,"properties":{"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"},"project_id":{"type":"string"},"remove":{"type":"boolean"}},"required":["project_id"],"type":"object"},"name":"dot_project_archive"}
```

### dot_project_fanout

`Execute turns across multiple projects in parallel.`

`dot_project_fanout({"tasks": [{"project_id": "alpha", "prompt": "Review the parser"}]})`

Required inputs are `tasks`.

Available with `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Execute turns across multiple projects in parallel.","inputSchema":{"additionalProperties":false,"properties":{"allow_cross_profile":{"type":"boolean"},"effort":{"type":"string"},"fallback_plane":{"enum":["none","room"],"type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"max_workers":{"type":"integer"},"model":{"type":"string"},"plane":{"default":"room","description":"room uses Dot credits by default. subagent requires Codex credit opt-in.","enum":["room","subagent"],"type":"string"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"},"tasks":{"items":{"additionalProperties":false,"properties":{"context_window":{"description":"Tokens; the upper bound is the catalog's largest window (see dot_models).","oneOf":[{"minimum":32000,"type":"integer","x-catalog":"context_window"},{"const":"default"}]},"dot":{"type":"string"},"effort":{"description":"A reasoning effort the catalog offers.","type":"string","x-catalog":"effort"},"ephemeral":{"default":false,"type":"boolean"},"fallback_plane":{"enum":["none","room"],"type":"string"},"model":{"type":"string"},"model_context_window":{"description":"Tokens; the upper bound is the catalog's largest window (see dot_models).","oneOf":[{"minimum":32000,"type":"integer","x-catalog":"context_window"},{"const":"default"}]},"plane":{"enum":["room","subagent"],"type":"string"},"project_id":{"minLength":1,"type":"string"},"prompt":{"minLength":1,"type":"string"},"service_tier":{"type":"string"},"timeout":{"maximum":600,"minimum":1,"type":"number"}},"required":["project_id","prompt"],"type":"object"},"maxItems":32,"minItems":1,"type":"array"},"timeout":{"type":"number"},"workspace":{"default":"off","description":"Local callbacks require ephemeral subagent turns with fallback and cross-profile access off. Fanout uses one mode for all tasks, each requiring ephemeral=true.","enum":["off","read","write"],"type":"string"}},"required":["tasks"],"type":"object"},"name":"dot_project_fanout"}
```

Available with `http/full +credits +root, http/full +credits +root +files, http/full +root, http/full +root +files`, `http/legacy +credits +root, http/legacy +credits +root +files, http/legacy +root, http/legacy +root +files`.

```json
{"annotations":{"destructiveHint":false,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Execute turns across multiple projects in parallel.","inputSchema":{"additionalProperties":false,"properties":{"allow_cross_profile":{"type":"boolean"},"effort":{"type":"string"},"fallback_plane":{"enum":["none","room"],"type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"max_workers":{"type":"integer"},"model":{"type":"string"},"plane":{"default":"room","description":"room uses Dot credits by default. subagent requires Codex credit opt-in.","enum":["room","subagent"],"type":"string"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"},"tasks":{"items":{"additionalProperties":false,"properties":{"context_window":{"description":"Tokens; the upper bound is the catalog's largest window (see dot_models).","oneOf":[{"minimum":32000,"type":"integer","x-catalog":"context_window"},{"const":"default"}]},"dot":{"type":"string"},"effort":{"description":"A reasoning effort the catalog offers.","type":"string","x-catalog":"effort"},"ephemeral":{"default":false,"type":"boolean"},"fallback_plane":{"enum":["none","room"],"type":"string"},"model":{"type":"string"},"model_context_window":{"description":"Tokens; the upper bound is the catalog's largest window (see dot_models).","oneOf":[{"minimum":32000,"type":"integer","x-catalog":"context_window"},{"const":"default"}]},"plane":{"enum":["room","subagent"],"type":"string"},"project_id":{"minLength":1,"type":"string"},"prompt":{"minLength":1,"type":"string"},"service_tier":{"type":"string"},"timeout":{"maximum":600,"minimum":1,"type":"number"}},"required":["project_id","prompt"],"type":"object"},"maxItems":32,"minItems":1,"type":"array"},"timeout":{"type":"number"},"workspace":{"default":"off","description":"Read project under --allowed-file-root with an ephemeral Codex subagent, no fallback or cross-profile access.","enum":["off","read"],"type":"string"}},"required":["tasks"],"type":"object"},"name":"dot_project_fanout"}
```

Available with `http/full, http/full +credits, http/full +credits +files, http/full +files`, `http/legacy, http/legacy +credits, http/legacy +credits +files, http/legacy +files`.

```json
{"annotations":{"destructiveHint":false,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Execute turns across multiple projects in parallel.","inputSchema":{"additionalProperties":false,"properties":{"allow_cross_profile":{"type":"boolean"},"effort":{"type":"string"},"fallback_plane":{"enum":["none","room"],"type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"max_workers":{"type":"integer"},"model":{"type":"string"},"plane":{"default":"room","description":"room uses Dot credits by default. subagent requires Codex credit opt-in.","enum":["room","subagent"],"type":"string"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"},"tasks":{"items":{"additionalProperties":false,"properties":{"context_window":{"description":"Tokens; the upper bound is the catalog's largest window (see dot_models).","oneOf":[{"minimum":32000,"type":"integer","x-catalog":"context_window"},{"const":"default"}]},"dot":{"type":"string"},"effort":{"description":"A reasoning effort the catalog offers.","type":"string","x-catalog":"effort"},"ephemeral":{"default":false,"type":"boolean"},"fallback_plane":{"enum":["none","room"],"type":"string"},"model":{"type":"string"},"model_context_window":{"description":"Tokens; the upper bound is the catalog's largest window (see dot_models).","oneOf":[{"minimum":32000,"type":"integer","x-catalog":"context_window"},{"const":"default"}]},"plane":{"enum":["room","subagent"],"type":"string"},"project_id":{"minLength":1,"type":"string"},"prompt":{"minLength":1,"type":"string"},"service_tier":{"type":"string"},"timeout":{"maximum":600,"minimum":1,"type":"number"}},"required":["project_id","prompt"],"type":"object"},"maxItems":32,"minItems":1,"type":"array"},"timeout":{"type":"number"},"workspace":{"description":"Workspace off.","enum":["off"],"type":"string"}},"required":["tasks"],"type":"object"},"name":"dot_project_fanout"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false},"description":"Execute turns across multiple projects in parallel.","inputSchema":{"additionalProperties":false,"properties":{"allow_cross_profile":{"type":"boolean"},"effort":{"type":"string"},"fallback_plane":{"enum":["none","room"],"type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"max_workers":{"type":"integer"},"model":{"type":"string"},"plane":{"default":"room","description":"room uses Dot credits by default. subagent requires Codex credit opt-in.","enum":["room","subagent"],"type":"string"},"profile":{"enum":["a","b","c","d"],"type":"string"},"tasks":{"items":{"additionalProperties":false,"properties":{"context_window":{"description":"Tokens; the upper bound is the catalog's largest window (see dot_models).","oneOf":[{"minimum":32000,"type":"integer","x-catalog":"context_window"},{"const":"default"}]},"dot":{"type":"string"},"effort":{"description":"A reasoning effort the catalog offers.","type":"string","x-catalog":"effort"},"ephemeral":{"default":false,"type":"boolean"},"fallback_plane":{"enum":["none","room"],"type":"string"},"model":{"type":"string"},"model_context_window":{"description":"Tokens; the upper bound is the catalog's largest window (see dot_models).","oneOf":[{"minimum":32000,"type":"integer","x-catalog":"context_window"},{"const":"default"}]},"plane":{"enum":["room","subagent"],"type":"string"},"project_id":{"minLength":1,"type":"string"},"prompt":{"minLength":1,"type":"string"},"service_tier":{"type":"string"},"timeout":{"maximum":600,"minimum":1,"type":"number"}},"required":["project_id","prompt"],"type":"object"},"maxItems":32,"minItems":1,"type":"array"},"timeout":{"type":"number"},"workspace":{"default":"off","description":"Local callbacks require ephemeral subagent turns with fallback and cross-profile access off. Fanout uses one mode for all tasks, each requiring ephemeral=true.","enum":["off","read","write"],"type":"string"}},"required":["tasks"],"type":"object"},"name":"dot_project_fanout"}
```

### dot_project_list

`List registered persistent project sessions for the active profile.`

`dot_project_list({})`

Required inputs are `none`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":false,"readOnlyHint":true},"description":"List registered persistent project sessions for the active profile.","inputSchema":{"additionalProperties":false,"properties":{"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"}},"type":"object"},"name":"dot_project_list"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":false,"readOnlyHint":true},"description":"List registered persistent project sessions for the active profile.","inputSchema":{"additionalProperties":false,"properties":{"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"}},"type":"object"},"name":"dot_project_list"}
```

### dot_project_reset

`Reset a project session, optionally archiving its remote cloud thread.`

`dot_project_reset({"project_id": "alpha"})`

Required inputs are `project_id`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Reset a project session, optionally archiving its remote cloud thread.","inputSchema":{"additionalProperties":false,"properties":{"archive_remote":{"type":"boolean"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"},"project_id":{"type":"string"}},"required":["project_id"],"type":"object"},"name":"dot_project_reset"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Reset a project session, optionally archiving its remote cloud thread.","inputSchema":{"additionalProperties":false,"properties":{"archive_remote":{"type":"boolean"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"},"project_id":{"type":"string"}},"required":["project_id"],"type":"object"},"name":"dot_project_reset"}
```

### dot_project_run

`Run a project in a shared Dot room or a subagent session.`

`dot_project_run({"project_id": "alpha", "prompt": "Review the parser"})`

Required inputs are `project_id, prompt`.

Available with `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Run a project in a shared Dot room or a subagent session.","inputSchema":{"additionalProperties":false,"properties":{"allow_cross_profile":{"type":"boolean"},"context_window":{"description":"Tokens; the upper bound is the catalog's largest window (see dot_models).","oneOf":[{"minimum":32000,"type":"integer","x-catalog":"context_window"},{"const":"default"}]},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"effort":{"type":"string"},"ephemeral":{"type":"boolean"},"fallback_plane":{"enum":["none","room"],"type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"model":{"type":"string"},"plane":{"default":"room","description":"room uses Dot credits by default. subagent requires Codex credit opt-in.","enum":["room","subagent"],"type":"string"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"},"project_id":{"type":"string"},"prompt":{"type":"string"},"service_tier":{"type":"string"},"timeout":{"type":"number"},"workspace":{"default":"off","description":"Local callbacks require ephemeral subagent turns with fallback and cross-profile access off. Fanout uses one mode for all tasks, each requiring ephemeral=true.","enum":["off","read","write"],"type":"string"}},"required":["project_id","prompt"],"type":"object"},"name":"dot_project_run"}
```

Available with `http/full +credits +root, http/full +credits +root +files, http/full +root, http/full +root +files`, `http/legacy +credits +root, http/legacy +credits +root +files, http/legacy +root, http/legacy +root +files`.

```json
{"annotations":{"destructiveHint":false,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Run a project in a shared Dot room or a subagent session.","inputSchema":{"additionalProperties":false,"properties":{"allow_cross_profile":{"type":"boolean"},"context_window":{"description":"Tokens; the upper bound is the catalog's largest window (see dot_models).","oneOf":[{"minimum":32000,"type":"integer","x-catalog":"context_window"},{"const":"default"}]},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"effort":{"type":"string"},"ephemeral":{"type":"boolean"},"fallback_plane":{"enum":["none","room"],"type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"model":{"type":"string"},"plane":{"default":"room","description":"room uses Dot credits by default. subagent requires Codex credit opt-in.","enum":["room","subagent"],"type":"string"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"},"project_id":{"type":"string"},"prompt":{"type":"string"},"service_tier":{"type":"string"},"timeout":{"type":"number"},"workspace":{"default":"off","description":"Read project under --allowed-file-root with an ephemeral Codex subagent, no fallback or cross-profile access.","enum":["off","read"],"type":"string"}},"required":["project_id","prompt"],"type":"object"},"name":"dot_project_run"}
```

Available with `http/full, http/full +credits, http/full +credits +files, http/full +files`, `http/legacy, http/legacy +credits, http/legacy +credits +files, http/legacy +files`.

```json
{"annotations":{"destructiveHint":false,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Run a project in a shared Dot room or a subagent session.","inputSchema":{"additionalProperties":false,"properties":{"allow_cross_profile":{"type":"boolean"},"context_window":{"description":"Tokens; the upper bound is the catalog's largest window (see dot_models).","oneOf":[{"minimum":32000,"type":"integer","x-catalog":"context_window"},{"const":"default"}]},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"effort":{"type":"string"},"ephemeral":{"type":"boolean"},"fallback_plane":{"enum":["none","room"],"type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"model":{"type":"string"},"plane":{"default":"room","description":"room uses Dot credits by default. subagent requires Codex credit opt-in.","enum":["room","subagent"],"type":"string"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"},"project_id":{"type":"string"},"prompt":{"type":"string"},"service_tier":{"type":"string"},"timeout":{"type":"number"},"workspace":{"description":"Workspace off.","enum":["off"],"type":"string"}},"required":["project_id","prompt"],"type":"object"},"name":"dot_project_run"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false},"description":"Run a project in a shared Dot room or a subagent session.","inputSchema":{"additionalProperties":false,"properties":{"allow_cross_profile":{"type":"boolean"},"context_window":{"description":"Tokens; the upper bound is the catalog's largest window (see dot_models).","oneOf":[{"minimum":32000,"type":"integer","x-catalog":"context_window"},{"const":"default"}]},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"effort":{"type":"string"},"ephemeral":{"type":"boolean"},"fallback_plane":{"enum":["none","room"],"type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"model":{"type":"string"},"plane":{"default":"room","description":"room uses Dot credits by default. subagent requires Codex credit opt-in.","enum":["room","subagent"],"type":"string"},"profile":{"enum":["a","b","c","d"],"type":"string"},"project_id":{"type":"string"},"prompt":{"type":"string"},"service_tier":{"type":"string"},"timeout":{"type":"number"},"workspace":{"default":"off","description":"Local callbacks require ephemeral subagent turns with fallback and cross-profile access off. Fanout uses one mode for all tasks, each requiring ephemeral=true.","enum":["off","read","write"],"type":"string"}},"required":["project_id","prompt"],"type":"object"},"name":"dot_project_run"}
```

### dot_project_status

`Inspect one project session and its aggregated local token analytics.`

`dot_project_status({"project_id": "alpha"})`

Required inputs are `project_id`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":false,"readOnlyHint":true},"description":"Inspect one project session and its aggregated local token analytics.","inputSchema":{"additionalProperties":false,"properties":{"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"},"project_id":{"type":"string"}},"required":["project_id"],"type":"object"},"name":"dot_project_status"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":false,"readOnlyHint":true},"description":"Inspect one project session and its aggregated local token analytics.","inputSchema":{"additionalProperties":false,"properties":{"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"},"project_id":{"type":"string"}},"required":["project_id"],"type":"object"},"name":"dot_project_status"}
```

### dot_quota

`Show reported Codex credit windows from backend-api usage, ASB or response headers, and locally observed Dot worker and room signals for this profile. Member or workspace scope is not measured.`

`dot_quota({})`

Required inputs are `none`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":true},"description":"Show reported Codex credit windows from backend-api usage, ASB or response headers, and locally observed Dot worker and room signals for this profile. Member or workspace scope is not measured.","inputSchema":{"additionalProperties":false,"properties":{"include_breakdown":{"type":"boolean"},"include_flags":{"type":"boolean"},"include_history":{"type":"boolean"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"}},"type":"object"},"name":"dot_quota"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"readOnlyHint":true},"description":"Show reported Codex credit windows from backend-api usage, ASB or response headers, and locally observed Dot worker and room signals for this profile. Member or workspace scope is not measured.","inputSchema":{"additionalProperties":false,"properties":{"include_breakdown":{"type":"boolean"},"include_flags":{"type":"boolean"},"include_history":{"type":"boolean"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"}},"type":"object"},"name":"dot_quota"}
```

### dot_react

`Add or remove an emoji reaction on a Dot room message.`

`dot_react({"message_id": "MSG_ID", "reaction": "thumbs_up"})`

Required inputs are `message_id, reaction`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":false},"description":"Add or remove an emoji reaction on a Dot room message.","inputSchema":{"additionalProperties":false,"properties":{"attachment_id":{"type":"string"},"attachment_part_id":{"type":"string"},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"message_id":{"type":"string"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"},"reaction":{"type":"string"},"remove":{"type":"boolean"}},"required":["message_id","reaction"],"type":"object"},"name":"dot_react"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true},"description":"Add or remove an emoji reaction on a Dot room message.","inputSchema":{"additionalProperties":false,"properties":{"attachment_id":{"type":"string"},"attachment_part_id":{"type":"string"},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"message_id":{"type":"string"},"profile":{"enum":["a","b","c","d"],"type":"string"},"reaction":{"type":"string"},"remove":{"type":"boolean"}},"required":["message_id","reaction"],"type":"object"},"name":"dot_react"}
```

### dot_read

`Read messages from a Dot room, optionally waiting via WebSocket push.`

`dot_read({})`

Required inputs are `none`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":true},"description":"Read messages from a Dot room, optionally waiting via WebSocket push.","inputSchema":{"additionalProperties":false,"properties":{"after":{"type":"string"},"around":{"type":"string"},"before":{"type":"string"},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"limit":{"type":"integer"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"},"reply_root_message_id":{"type":"string"},"wait_seconds":{"type":"number"}},"type":"object"},"name":"dot_read"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"readOnlyHint":true},"description":"Read messages from a Dot room, optionally waiting via WebSocket push.","inputSchema":{"additionalProperties":false,"properties":{"after":{"type":"string"},"around":{"type":"string"},"before":{"type":"string"},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"limit":{"type":"integer"},"profile":{"enum":["a","b","c","d"],"type":"string"},"reply_root_message_id":{"type":"string"},"wait_seconds":{"type":"number"}},"type":"object"},"name":"dot_read"}
```

### dot_runtime_action

`Pause or resume a Dot runtime.`

`dot_runtime_action({"action": "resume"})`

Required inputs are `action`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Pause or resume a Dot runtime.","inputSchema":{"additionalProperties":false,"properties":{"action":{"enum":["pause","resume"],"type":"string"},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"}},"required":["action"],"type":"object"},"name":"dot_runtime_action"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Pause or resume a Dot runtime.","inputSchema":{"additionalProperties":false,"properties":{"action":{"enum":["pause","resume"],"type":"string"},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"}},"required":["action"],"type":"object"},"name":"dot_runtime_action"}
```

### dot_send

`Send a message or attachments to a Dot room.`

`dot_send({"text": "Review the parser"})`

Required inputs are `none`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Send a message or attachments to a Dot room.","inputSchema":{"additionalProperties":false,"properties":{"attachments":{"items":{"type":"object"},"type":"array"},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"idempotency_token":{"type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"},"reply_to":{"type":"string"},"text":{"type":"string"}},"type":"object"},"name":"dot_send"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false},"description":"Send a message or attachments to a Dot room.","inputSchema":{"additionalProperties":false,"properties":{"attachments":{"items":{"type":"object"},"type":"array"},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"idempotency_token":{"type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"},"reply_to":{"type":"string"},"text":{"type":"string"}},"type":"object"},"name":"dot_send"}
```

### dot_start_thread

`Start a new thread owned by a Dot.`

`dot_start_thread({})`

Required inputs are `none`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Start a new thread owned by a Dot.","inputSchema":{"additionalProperties":false,"properties":{"body":{"type":"object"},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"}},"type":"object"},"name":"dot_start_thread"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false},"description":"Start a new thread owned by a Dot.","inputSchema":{"additionalProperties":false,"properties":{"body":{"type":"object"},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"}},"type":"object"},"name":"dot_start_thread"}
```

### dot_supervise

`Run requires objective and 1-4 project_ids. Resume or inspect job status. Each project writes to its own scratch folder. No automatic merges. Tests unavailable.`

`dot_supervise({"action": "status", "job_id": "review"})`

Required inputs are `action, job_id`.

Available with `stdio/full +credits +root +podman, stdio/full +root +podman`.

```json
{"annotations":{"destructiveHint":false,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Run requires objective and 1-4 project_ids. Resume or inspect job status. Each project writes to its own scratch folder. No automatic merges. Tests available.","inputSchema":{"additionalProperties":false,"properties":{"action":{"enum":["run","resume","status"],"type":"string"},"job_id":{"pattern":"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$","type":"string"},"objective":{"type":"string"},"project_ids":{"items":{"pattern":"^(?!svlead-)[A-Za-z0-9][A-Za-z0-9_-]{0,47}$","type":"string"},"maxItems":4,"minItems":1,"type":"array","uniqueItems":true}},"required":["action","job_id"],"type":"object"},"name":"dot_supervise"}
```

Available with `stdio/full +credits +root, stdio/full +root`.

```json
{"annotations":{"destructiveHint":false,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Run requires objective and 1-4 project_ids. Resume or inspect job status. Each project writes to its own scratch folder. No automatic merges. Tests unavailable.","inputSchema":{"additionalProperties":false,"properties":{"action":{"enum":["run","resume","status"],"type":"string"},"job_id":{"pattern":"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$","type":"string"},"objective":{"type":"string"},"project_ids":{"items":{"pattern":"^(?!svlead-)[A-Za-z0-9][A-Za-z0-9_-]{0,47}$","type":"string"},"maxItems":4,"minItems":1,"type":"array","uniqueItems":true}},"required":["action","job_id"],"type":"object"},"name":"dot_supervise"}
```

Available with `stdio-profiles/full +credits +root +podman, stdio-profiles/full +root +podman`.

```json
{"annotations":{"destructiveHint":false},"description":"Run requires objective and 1-4 project_ids. Resume or inspect job status. Each project writes to its own scratch folder. No automatic merges. Tests available.","inputSchema":{"additionalProperties":false,"properties":{"action":{"enum":["run","resume","status"],"type":"string"},"job_id":{"pattern":"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$","type":"string"},"objective":{"type":"string"},"project_ids":{"items":{"pattern":"^(?!svlead-)[A-Za-z0-9][A-Za-z0-9_-]{0,47}$","type":"string"},"maxItems":4,"minItems":1,"type":"array","uniqueItems":true}},"required":["action","job_id"],"type":"object"},"name":"dot_supervise"}
```

Available with `stdio-profiles/full +credits +root, stdio-profiles/full +root`.

```json
{"annotations":{"destructiveHint":false},"description":"Run requires objective and 1-4 project_ids. Resume or inspect job status. Each project writes to its own scratch folder. No automatic merges. Tests unavailable.","inputSchema":{"additionalProperties":false,"properties":{"action":{"enum":["run","resume","status"],"type":"string"},"job_id":{"pattern":"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$","type":"string"},"objective":{"type":"string"},"project_ids":{"items":{"pattern":"^(?!svlead-)[A-Za-z0-9][A-Za-z0-9_-]{0,47}$","type":"string"},"maxItems":4,"minItems":1,"type":"array","uniqueItems":true}},"required":["action","job_id"],"type":"object"},"name":"dot_supervise"}
```

### dot_threads

`List Codex threads owned by a Dot, look up a Dot by thread_id, or fetch its root thread.`

`dot_threads({})`

Required inputs are `none`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":true},"description":"List Codex threads owned by a Dot, look up a Dot by thread_id, or fetch its root thread.","inputSchema":{"additionalProperties":false,"properties":{"cursor":{"type":"string"},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_hidden":{"type":"boolean"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"limit":{"type":"integer"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"},"root_only":{"type":"boolean"},"thread_id":{"type":"string"}},"type":"object"},"name":"dot_threads"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"readOnlyHint":true},"description":"List Codex threads owned by a Dot, look up a Dot by thread_id, or fetch its root thread.","inputSchema":{"additionalProperties":false,"properties":{"cursor":{"type":"string"},"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_hidden":{"type":"boolean"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"limit":{"type":"integer"},"profile":{"enum":["a","b","c","d"],"type":"string"},"root_only":{"type":"boolean"},"thread_id":{"type":"string"}},"type":"object"},"name":"dot_threads"}
```

### dot_upload_file

`Upload a local file (within server allowed root) to a Dot room.`

`dot_upload_file({"path": "input.txt"})`

Required inputs are `path`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Upload a local file (within server allowed root) to a Dot room.","inputSchema":{"additionalProperties":false,"properties":{"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"path":{"minLength":1,"type":"string"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"}},"required":["path"],"type":"object"},"name":"dot_upload_file"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false},"description":"Upload a local file (within server allowed root) to a Dot room.","inputSchema":{"additionalProperties":false,"properties":{"dot":{"description":"Dot display name or id. Defaults to the primary Dot.","type":"string"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"path":{"minLength":1,"type":"string"},"profile":{"enum":["a","b","c","d"],"type":"string"}},"required":["path"],"type":"object"},"name":"dot_upload_file"}
```

### dot_usage

`Read ChatGPT/Codex usage quota from /wham/usage with optional history and breakdowns.`

`dot_usage({})`

Required inputs are `none`.

Available with `http/full` (any options), `http/legacy` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":true},"description":"Read ChatGPT/Codex usage quota from /wham/usage with optional history and breakdowns.","inputSchema":{"additionalProperties":false,"properties":{"include_breakdown":{"type":"boolean"},"include_credits":{"type":"boolean"},"include_history":{"type":"boolean"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"description":"Optional cg_profile name (only allowed when server started with --allow-cross-profile).","type":"string"}},"type":"object"},"name":"dot_usage"}
```

Available with `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"readOnlyHint":true},"description":"Read ChatGPT/Codex usage quota from /wham/usage with optional history and breakdowns.","inputSchema":{"additionalProperties":false,"properties":{"include_breakdown":{"type":"boolean"},"include_credits":{"type":"boolean"},"include_history":{"type":"boolean"},"include_personal":{"default":false,"description":"Include personal account and contact fields for this call only. Credentials stay hidden.","type":"boolean"},"profile":{"enum":["a","b","c","d"],"type":"string"}},"type":"object"},"name":"dot_usage"}
```

### env_exec

`Run one command (argv) directly in a cloud environment, with no agent. Returns exit_code, stdout and stderr (capped).`

`env_exec({"argv": ["hostname"], "worker": "review"})`

Required inputs are `argv`.

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Run one command (argv) directly in a cloud environment, with no agent. Returns exit_code, stdout and stderr (capped).","inputSchema":{"additionalProperties":false,"properties":{"argv":{"items":{"type":"string"},"minItems":1,"type":"array"},"cwd":{"description":"Absolute directory (worker default /workspace).","type":"string"},"output_bytes_cap":{"description":"Bytes returned (default 65536).","maximum":8388608,"minimum":1,"type":"integer"},"target":{"description":"dot-workspace: the Dot's cloud workspace (opt-in). pc: env_status, env_info only.","enum":["dot-workspace","pc"],"type":"string"},"timeout_ms":{"default":60000,"maximum":600000,"minimum":1000,"type":"integer"},"worker":{"description":"Lease handle, or a container Dot worker's name, key or key-hash prefix.","type":"string"}},"required":["argv"],"type":"object"},"name":"env_exec"}
```

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Run one command (argv) directly in a cloud environment, with no agent. Returns exit_code, stdout and stderr (capped).","inputSchema":{"additionalProperties":false,"properties":{"argv":{"items":{"type":"string"},"minItems":1,"type":"array"},"cwd":{"description":"Absolute directory (worker default /workspace).","type":"string"},"output_bytes_cap":{"description":"Bytes returned (default 65536).","maximum":8388608,"minimum":1,"type":"integer"},"profile":{"description":"Required without a worker.","enum":["a","b","c","d"],"type":"string"},"target":{"description":"Opt in to the Dot workspace. pc: status only.","enum":["dot-workspace","pc"],"type":"string"},"timeout_ms":{"default":60000,"maximum":600000,"minimum":1000,"type":"integer"},"worker":{"description":"Lease handle, or a container Dot worker's name, key or key-hash prefix.","type":"string"}},"required":["argv"],"type":"object"},"name":"env_exec"}
```

### env_history

`Recent direct calls from the local audit log.`

`env_history({"limit": 20})`

Required inputs are `none`.

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":false,"readOnlyHint":true},"description":"Recent direct calls from the local audit log.","inputSchema":{"additionalProperties":false,"properties":{"limit":{"default":50,"maximum":1000,"minimum":1,"type":"integer"},"profile":{"description":"Required without a worker.","enum":["a","b","c","d"],"type":"string"}},"type":"object"},"name":"env_history"}
```

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":false,"readOnlyHint":true},"description":"Recent direct calls from the local audit log.","inputSchema":{"additionalProperties":false,"properties":{"limit":{"default":50,"maximum":1000,"minimum":1,"type":"integer"}},"type":"object"},"name":"env_history"}
```

### env_info

`Shell, directory and Docker usage. For separate storage, lease a guest with compute_up.`

`env_info({"worker": "review"})`

Required inputs are `none`.

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":true},"description":"Shell, directory and Docker usage. For separate storage, lease a guest with compute_up.","inputSchema":{"additionalProperties":false,"properties":{"docker":{"type":"boolean"},"docker_context":{"description":"Probe this daemon.","enum":["dot-bridge"],"type":"string"},"target":{"description":"Dot cloud workspace or linked PC.","enum":["dot-workspace","pc"],"type":"string"},"worker":{"description":"Lease handle, or a container Dot worker's name, key or key-hash prefix.","type":"string"}},"type":"object"},"name":"env_info"}
```

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"readOnlyHint":true},"description":"Shell, directory and Docker usage. For separate storage, lease a guest with compute_up.","inputSchema":{"additionalProperties":false,"properties":{"docker":{"type":"boolean"},"docker_context":{"description":"Probe this daemon.","enum":["dot-bridge"],"type":"string"},"profile":{"description":"Required without a worker.","enum":["a","b","c","d"],"type":"string"},"target":{"description":"Opt in to the Dot workspace. pc: status only.","enum":["dot-workspace","pc"],"type":"string"},"worker":{"description":"Lease handle, or a container Dot worker's name, key or key-hash prefix.","type":"string"}},"type":"object"},"name":"env_info"}
```

### env_ls

`List a directory in a cloud environment.`

`env_ls({"path": "/workspace", "worker": "review"})`

Required inputs are `path`.

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":true},"description":"List a directory in a cloud environment.","inputSchema":{"additionalProperties":false,"properties":{"path":{"type":"string"},"target":{"description":"dot-workspace: the Dot's cloud workspace (opt-in). pc: env_status, env_info only.","enum":["dot-workspace","pc"],"type":"string"},"worker":{"description":"Lease handle, or a container Dot worker's name, key or key-hash prefix.","type":"string"}},"required":["path"],"type":"object"},"name":"env_ls"}
```

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"readOnlyHint":true},"description":"List a directory in a cloud environment.","inputSchema":{"additionalProperties":false,"properties":{"path":{"type":"string"},"profile":{"description":"Required without a worker.","enum":["a","b","c","d"],"type":"string"},"target":{"description":"Opt in to the Dot workspace. pc: status only.","enum":["dot-workspace","pc"],"type":"string"},"worker":{"description":"Lease handle, or a container Dot worker's name, key or key-hash prefix.","type":"string"}},"required":["path"],"type":"object"},"name":"env_ls"}
```

### env_pull

`Download in chunks and verify SHA-256.`

`env_pull({"local": "output.txt", "remote": "/workspace/in", "worker": "review"})`

Required inputs are `remote, local`.

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Download in chunks and verify SHA-256.","inputSchema":{"additionalProperties":false,"properties":{"force":{"type":"boolean"},"local":{"description":"Below --allowed-file-root. Use /.","type":"string"},"remote":{"type":"string"},"target":{"description":"dot-workspace: the Dot's cloud workspace (opt-in). pc: env_status, env_info only.","enum":["dot-workspace","pc"],"type":"string"},"worker":{"description":"Lease handle, or a container Dot worker's name, key or key-hash prefix.","type":"string"}},"required":["remote","local"],"type":"object"},"name":"env_pull"}
```

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Download in chunks and verify SHA-256.","inputSchema":{"additionalProperties":false,"properties":{"force":{"type":"boolean"},"local":{"description":"Below --allowed-file-root. Use /.","type":"string"},"profile":{"description":"Required without a worker.","enum":["a","b","c","d"],"type":"string"},"remote":{"type":"string"},"target":{"description":"Opt in to the Dot workspace. pc: status only.","enum":["dot-workspace","pc"],"type":"string"},"worker":{"description":"Lease handle, or a container Dot worker's name, key or key-hash prefix.","type":"string"}},"required":["remote","local"],"type":"object"},"name":"env_pull"}
```

### env_push

`Upload in chunks and verify SHA-256.`

`env_push({"local": "input.txt", "remote": "/workspace/in", "worker": "review"})`

Required inputs are `local, remote`.

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Upload in chunks and verify SHA-256.","inputSchema":{"additionalProperties":false,"properties":{"local":{"description":"Below --allowed-file-root. Use /.","type":"string"},"remote":{"type":"string"},"target":{"description":"dot-workspace: the Dot's cloud workspace (opt-in). pc: env_status, env_info only.","enum":["dot-workspace","pc"],"type":"string"},"worker":{"description":"Lease handle, or a container Dot worker's name, key or key-hash prefix.","type":"string"}},"required":["local","remote"],"type":"object"},"name":"env_push"}
```

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Upload in chunks and verify SHA-256.","inputSchema":{"additionalProperties":false,"properties":{"local":{"description":"Below --allowed-file-root. Use /.","type":"string"},"profile":{"description":"Required without a worker.","enum":["a","b","c","d"],"type":"string"},"remote":{"type":"string"},"target":{"description":"Opt in to the Dot workspace. pc: status only.","enum":["dot-workspace","pc"],"type":"string"},"worker":{"description":"Lease handle, or a container Dot worker's name, key or key-hash prefix.","type":"string"}},"required":["local","remote"],"type":"object"},"name":"env_push"}
```

### env_read

`Read one file from a cloud environment: UTF-8 text, or base64 for binary data (capped).`

`env_read({"path": "/workspace/in", "worker": "review"})`

Required inputs are `path`.

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":true},"description":"Read one file from a cloud environment: UTF-8 text, or base64 for binary data (capped).","inputSchema":{"additionalProperties":false,"properties":{"output_bytes_cap":{"description":"Bytes returned (default 65536).","maximum":8388608,"minimum":1,"type":"integer"},"path":{"type":"string"},"target":{"description":"dot-workspace: the Dot's cloud workspace (opt-in). pc: env_status, env_info only.","enum":["dot-workspace","pc"],"type":"string"},"worker":{"description":"Lease handle, or a container Dot worker's name, key or key-hash prefix.","type":"string"}},"required":["path"],"type":"object"},"name":"env_read"}
```

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"readOnlyHint":true},"description":"Read one file from a cloud environment: UTF-8 text, or base64 for binary data (capped).","inputSchema":{"additionalProperties":false,"properties":{"output_bytes_cap":{"description":"Bytes returned (default 65536).","maximum":8388608,"minimum":1,"type":"integer"},"path":{"type":"string"},"profile":{"description":"Required without a worker.","enum":["a","b","c","d"],"type":"string"},"target":{"description":"Opt in to the Dot workspace. pc: status only.","enum":["dot-workspace","pc"],"type":"string"},"worker":{"description":"Lease handle, or a container Dot worker's name, key or key-hash prefix.","type":"string"}},"required":["path"],"type":"object"},"name":"env_read"}
```

### env_start

`Start a lease without a model turn (fork, or draft=true). Container quota usage is unmeasured. Pass its handle as worker to env_* calls and env_stop. Stdio drafts end at session close.`

`env_start({"draft": false})`

Required inputs are `none`.

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Start a lease without a model turn (fork, or draft=true). Container quota usage is unmeasured. Pass its handle as worker to env_* calls and env_stop. Stdio drafts end at session close.","inputSchema":{"additionalProperties":false,"properties":{"adopt_worker":{"description":"Local stdio only. Take over a CLI opt-in or a lease after its stdio process exits.","pattern":"^env-[a-f0-9]{32}$","type":"string"},"draft":{"description":"Use a separate draft slot on a configuration you own. Stop it with env_stop.","type":"boolean"}},"type":"object"},"name":"env_start"}
```

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Start a lease without a model turn (fork, or draft=true). Container quota usage is unmeasured. Pass its handle as worker to env_* calls and env_stop. Stdio drafts end at session close.","inputSchema":{"additionalProperties":false,"properties":{"adopt_worker":{"description":"Local stdio only. Take over a CLI opt-in or a lease after its stdio process exits.","pattern":"^env-[a-f0-9]{32}$","type":"string"},"draft":{"description":"Use a separate draft slot on a configuration you own. Stop it with env_stop.","type":"boolean"},"profile":{"default":"auto","enum":["auto","a","b","c","d"],"type":"string"},"request_key":{"description":"Replay the original start receipt.","maxLength":128,"minLength":1,"type":"string"}},"type":"object"},"name":"env_start"}
```

### env_status

`Status, phase, shell and working directory of a cloud environment (also target=pc).`

`env_status({"worker": "review"})`

Required inputs are `none`.

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":true},"description":"Status, phase, shell and working directory of a cloud environment (also target=pc).","inputSchema":{"additionalProperties":false,"properties":{"target":{"description":"dot-workspace: the Dot's cloud workspace (opt-in). pc: env_status, env_info only.","enum":["dot-workspace","pc"],"type":"string"},"worker":{"description":"Lease handle, or a container Dot worker's name, key or key-hash prefix.","type":"string"}},"type":"object"},"name":"env_status"}
```

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"readOnlyHint":true},"description":"Status, phase, shell and working directory of a cloud environment (also target=pc).","inputSchema":{"additionalProperties":false,"properties":{"profile":{"description":"Required without a worker.","enum":["a","b","c","d"],"type":"string"},"target":{"description":"Opt in to the Dot workspace. pc: status only.","enum":["dot-workspace","pc"],"type":"string"},"worker":{"description":"Lease handle, or a container Dot worker's name, key or key-hash prefix.","type":"string"}},"type":"object"},"name":"env_status"}
```

### env_stop

`Archive or discard a standalone environment and verify termination.`

`env_stop({"worker": "HANDLE"})`

Required inputs are `worker`.

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Archive or discard a standalone environment and verify termination.","inputSchema":{"additionalProperties":false,"properties":{"worker":{"description":"Lease handle from env_start.","pattern":"^env-[a-f0-9]{32}$","type":"string"}},"required":["worker"],"type":"object"},"name":"env_stop"}
```

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Archive or discard a standalone environment and verify termination.","inputSchema":{"additionalProperties":false,"properties":{"profile":{"enum":["a","b","c","d"],"type":"string"},"worker":{"description":"Lease handle from env_start.","pattern":"^env-[a-f0-9]{32}$","type":"string"}},"required":["worker"],"type":"object"},"name":"env_stop"}
```

### env_write

`Write one file in a cloud environment (text or data_base64). Written through a partial file, verified by sha256, then renamed into place.`

`env_write({"path": "/workspace/in", "text": "data", "worker": "review"})`

Required inputs are `path`.

Available with `http/compute` (any options), `http/full` (any options), `stdio/compute` (any options), `stdio/full` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Write one file in a cloud environment (text or data_base64). Written through a partial file, verified by sha256, then renamed into place.","inputSchema":{"additionalProperties":false,"properties":{"data_base64":{"type":"string"},"path":{"type":"string"},"target":{"description":"dot-workspace: the Dot's cloud workspace (opt-in). pc: env_status, env_info only.","enum":["dot-workspace","pc"],"type":"string"},"text":{"type":"string"},"worker":{"description":"Lease handle, or a container Dot worker's name, key or key-hash prefix.","type":"string"}},"required":["path"],"type":"object"},"name":"env_write"}
```

Available with `stdio-profiles/compute` (any options), `stdio-profiles/full` (any options).

```json
{"annotations":{},"description":"Write one file in a cloud environment (text or data_base64). Written through a partial file, verified by sha256, then renamed into place.","inputSchema":{"additionalProperties":false,"properties":{"data_base64":{"type":"string"},"path":{"type":"string"},"profile":{"description":"Required without a worker.","enum":["a","b","c","d"],"type":"string"},"target":{"description":"Opt in to the Dot workspace. pc: status only.","enum":["dot-workspace","pc"],"type":"string"},"text":{"type":"string"},"worker":{"description":"Lease handle, or a container Dot worker's name, key or key-hash prefix.","type":"string"}},"required":["path"],"type":"object"},"name":"env_write"}
```

### worker_adopt

`Take over a worker whose session ended, or a finished one on your HTTP bearer`

Over HTTP, reconnect to the same gateway with the same bearer. Wait until the worker is finished and idle. Then `worker_adopt` continues with it, and `worker_close` closes it directly. Use the parent name for a batch.

Over stdio, another process can still hold the owner lock. Check `worker_list` again after one second. Once orphaned, call `worker_adopt` with the parent name. The bridge checks each interrupted turn and assignment. Use `worker_wait` while recovery follows active work.

Check `recovery_summary` for `safe_completions`, `pending`, `dropped`, `superseded`, `unresolved` and `files_to_rescue`. Adoption verifies stored files against their hashes. It retrieves missing workspace files without a model turn. If the original bytes are missing from the workspace, check `missing_outputs`.

Check unresolved work once with `verbose=true`. Never repeat an uncertain submission. `usage_partial` flags gaps in recovered usage. Check the original ledger entry.

For `interrupted`, read the original turn with `worker_result`. Do not resend uncertain work. For `not_submitted`, fill any `next_call_template.required` fields from the original request. Keep the member selection. Reuse the key only with `request_key_reusable=true`.

**Unattended decisions**

Another session can collect and claim a completion. Ownership controls the worker. Owner loss can drop queued sends. Files may remain only in the workspace.

Check `isError` first. Then check each worker's status and outcome. A completed activity event can precede collection. Wait for `ready`. A claim alone cannot prove file delivery.

| Decision | Evidence | Action |
| --- | --- | --- |
| Wait | Running or recovering | Call `worker_wait`. Stop at a terminal result with null `next_call`. |
| Recover | Owner lost or `outputs_incomplete` | Adopt orphaned work. Follow `next_call` to recover files before delivery. |
| Retry | `retry_safe=true` and `retryable=true` | Follow the targeted call. Reuse the key only with `request_key_reusable=true`. Otherwise use a fresh key for a safe replacement. Never replay unknown or superseded work. |
| Deliver | Successful result | Export files from each completed turn immediately. Verify local hashes. Claim verified results with `ack=true` and `expected_completion_id`. Act only on `claimed=true`. Even `acknowledged=true` can accompany `claimed=false`. Deduplicate by `completion_id`. |
| Close | All work settled and results collected | Verify exported bytes and hashes. Call `worker_close` on the parent. |

`worker_adopt({"name": "review"})`

Required inputs are `name`.

Available with `http/full` (any options), `http/workers` (any options), `stdio/full` (any options), `stdio/workers` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":false},"description":"Take over a worker whose session ended, or a finished one on your HTTP bearer","inputSchema":{"additionalProperties":false,"properties":{"expected_generation_id":{"type":"string"},"name":{"type":"string"}},"required":["name"],"type":"object"},"name":"worker_adopt"}
```

Available with `stdio-profiles/full` (any options), `stdio-profiles/workers` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true},"description":"Take over a worker whose session ended, or a finished one on your HTTP bearer","inputSchema":{"additionalProperties":false,"properties":{"expected_generation_id":{"type":"string"},"name":{"type":"string"},"profile":{"enum":["a","b","c","d"]}},"required":["name"],"type":"object"},"name":"worker_adopt"}
```

### worker_close

`Archive a worker to free its name`

Adopt by batch name. Close a direct member by name. Its peers keep running. Wait for a queued broadcast first. Close managed or shared room work by batch name. After a member leaves, send to the remaining members individually.

Use `release_rejected=true` only for a member with verified rejection before admission. For `stopping`, repeat close with `expected_generation_id`. Wait for `name_free=true` before reuse.

Resolve questions and read each answer. Follow the proposed partial export without `ack`. To give up missing files, copy the proposed close call. Keep the exact `abandon` list and generation. The bridge rechecks the workspace for late files.

Collect outstanding results with `worker_wait` before closing the batch. For `unread_results`, read all pages with `ack=true` and export outstanding files. For `outputs_incomplete`, follow `next_call` before closing. The last copy may still live in the workspace. Only use `discard_unread=true` if you accept losing those files.

During recovery, `remote_cancel=unavailable` means the bridge cannot cancel remote work. With `discard_unread=true` it stops local observation.

A close that stays `cleanup_pending` is retried in the background. `worker_list` shows `cleanup_age_s`. After one day without proof the bridge ends the record. It frees the name and reports the last known state. It keeps a record that holds an unread answer. One closing member of a batch follows the same rules.

After close, `worker_list.fork_cleanup` shows direct fork checks. They stop after one hour or four attempts. The bridge archives only with a creation receipt. A source and timestamp alone leave candidates untouched. To stop checking a closed generation, use `worker_close` with its name, `expected_generation_id` and `clear_fork_cleanup=true`.

Use a new generation for new work. You cannot reuse a closed worker's key for seven days. This applies to request_key under the same spawn name. Check `key_expires_at` after `request_key_retired`. A new send to a closed worker returns `closed_generation`. Use a fresh key with `worker_spawn` for new work.

`worker_close({"name": "review"})`

Required inputs are `name`.

Available with `http/full` (any options), `http/workers` (any options), `stdio/full` (any options), `stdio/workers` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":false},"description":"Archive a worker to free its name","inputSchema":{"additionalProperties":false,"properties":{"abandon":{"items":{"type":"string"},"type":"array"},"clear_fork_cleanup":{"type":"boolean"},"discard_unread":{"description":"Close with unread answers.","type":"boolean"},"expected_generation_id":{"type":"string"},"name":{"type":"string"},"release_rejected":{"type":"boolean"}},"required":["name"],"type":"object"},"name":"worker_close"}
```

Available with `stdio-profiles/full` (any options), `stdio-profiles/workers` (any options).

```json
{"annotations":{"idempotentHint":true},"description":"Archive a worker to free its name","inputSchema":{"additionalProperties":false,"properties":{"abandon":{"items":{"type":"string"},"type":"array"},"clear_fork_cleanup":{"type":"boolean"},"discard_unread":{"description":"Close with unread answers.","type":"boolean"},"expected_generation_id":{"type":"string"},"name":{"type":"string"},"profile":{"enum":["a","b","c","d"]},"release_rejected":{"type":"boolean"}},"required":["name"],"type":"object"},"name":"worker_close"}
```

### worker_list

`List workers and unread answers`

inputs_ready covers file staging only. It can be true before startup when you send no files. Before execution, check worker_list. Wait for exec_ready=true and inputs_ready=true.

For managed work, `exec_ready` marks the run phase. Release clears readiness. Check `env_status` for a connection before `env_exec`.

Filter `worker_list` by `name` and `generation_id`. A mismatched generation returns no rows. Use `current=true` for compact rows from this session and orphans outside cleanup. Set `mine=true` to restrict results to this session.

Managed rows give a pinned list call for age and activity. Compact text preserves the recovery decision. Use `detail_call` for a pinned inspection. Check `queue_reason`, `queue_position` and `queued_s` for the cause, place and elapsed seconds. `queue_holder` names the worker in the container slot. It shows the age, the state and what frees the slot.

A finished worker keeps its container for follow-ups. It gives up the slot when other work needs it. An unread answer does not hold the slot. Uncaptured files hold it for ten minutes. A turn with an unknown end does too.

Check `assignment_status` for each worker's phase and `queue_estimate_s`. Check `limits.fork_concurrency` and `limits.fork_scope` in `bridge_capabilities`. Processes share two fork slots per profile by default. Set `DOT_BRIDGE_FORK_CONCURRENCY` from 1 through 8.

The estimate stays null until this queue has timing samples. It uses the median time, queue position and available slots. For forks, `queue_scope=session_observed` describes local order.

Other processes compete for the same profile slots. Global rank and start time remain unknown. Check each assignment for route and fallback. `release_after_s` counts down to zero. Use `retry_after_s` as the recheck delay.

During `phase=capture`, inspect `capture.files_done`, `files_total` and `bytes`. Only verified files count toward `capture.bytes`. Check `current_bytes` for the active file. Use `staging` for uploads. Check `last_remote_observation` and `workspace_reachable` before recovery.

Check `missing_evidence` in each recovered member's verbose confirmation. Checkpoint events can show counts and a 64-digit hexadecimal hash. The bridge redacts generic text previews.

Check `bridge_capabilities.limits` for `running_now`, `acquiring_now` and `queued_now`. With `refresh=true`, `cloud_config_last_known` and `age_s` show history only. Recheck before forking.

`worker_list({})`

Required inputs are `none`.

Available with `stdio-profiles/full` (any options), `stdio-profiles/workers` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":false,"readOnlyHint":true},"description":"List workers and unread answers","inputSchema":{"additionalProperties":false,"properties":{"compact":{"type":"boolean"},"current":{"type":"boolean"},"expected_generation_id":{"type":"string"},"generation_id":{"type":"string"},"mine":{"type":"boolean"},"name":{"type":"string"},"profile":{"enum":["a","b","c","d"]}},"type":"object"},"name":"worker_list"}
```

Available with `http/full` (any options), `http/workers` (any options), `stdio/full` (any options), `stdio/workers` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":true,"openWorldHint":false,"readOnlyHint":true},"description":"List workers and unread answers","inputSchema":{"additionalProperties":false,"properties":{"compact":{"type":"boolean"},"current":{"type":"boolean"},"expected_generation_id":{"type":"string"},"generation_id":{"type":"string"},"mine":{"type":"boolean"},"name":{"type":"string"}},"type":"object"},"name":"worker_list"}
```

### worker_result

Read turn, batch or member pages to eof. Save files.

    === FILE: hello.py ===
    print(1)
    === END FILE ===
    === FILE: b.bin (base64) ===
    AA==
    === END FILE ===
    No final newline: === END FILE (no final newline) ===

Settle pending work and dropped submissions. Alternatively, pin a finished turn before export. Neither `allow_partial` nor `overwrite` bypasses this check.

Batch reads combine the latest finished turns. Use `all=true` with the batch name. The `turn` argument uses the batch turn, also labelled `batch_turn` on member receipts.

Use one assignment name with `member_turn` to select by its own sequence. Start at 1. Omit `turn` and `snapshot`. Check `omitted_from_earlier_turns` for separate file reads.

The values in `member_turns`, `assignments[].turn` and `source_span.turn` are batch turns. During recovery, `generation_state` and `recovery_wait` accompany available historical results. After export, follow the pinned acknowledgement call. For sparse reads, follow `outstanding_ranges` in order. Pin each member separately to claim results from different turns.

Absent members show `not_in_this_turn` and the other turn number. A wrong member pin returns `available_turns`. Use `last_completed=true` for the latest finish. This includes failures even during newer work. Use `last_successful=true` for each member's latest completed turn. Members share the page limit.

A turn that ended without answer text returns its `status`, `error` and `next_call`. With `save_to` or `extract_files` it also returns `written=[]`. Stop polling that turn.

Without declared `outputs`, an answer without any complete FILE block is text. `marker_warning` names the markers that it quotes. With declared `outputs`, only the declared paths count.

Completion alone does not validate files. Check `artifact_validation` for `block_format`, `digest_verified`, `signatures_only`, `invalid` or `no_files`.

For the last extractable answer, combine `last_successful=true` with `extract_files=true`. There is no separate `last_extractable` option. Use `expected_files` to require an exact set of paths. An invalid FILE block gives `status=invalid_files` on the selected answer. For one worker, select a specific turn for extraction.

Use `last_successful=true` with `export_artifacts=true` to select the last exportable managed files. `digest_verified` means the stored bytes matched their recorded hashes. The bridge checks the stored bytes and requested paths before export. Check `selected_turn` and `skipped_turns` before using any historical result.

`selected_turn` maps members to turn numbers when they differ. `status=historical` means the bridge skipped newer work. A batch checks the complete manifest across the selected turns. `signatures_only` checks file headers without decoding pixels or verifying archives.

Owners can preview declared outputs during managed work. This snapshot permits reads only. Call `worker_result(name="build", turn=1, snapshot=true)` with the actual assignment and turn.

Check `observed_at`, `files` and `missing_outputs`. Files can change during the read. Each file has its own observation. The inline limit is 1 MiB. Snapshots never claim, write or complete results. Wait for final capture before delivery.

Declare `outputs` on spawn or send. Text workers must return matching FILE blocks. For `outputs_incomplete`, inspect `missing_outputs` and check for conflicting paths. Follow the proposed repair once. If files remain missing, review the answer.

For an exact copy, put the attached path alone after `@input `. Either FILE block copies the original bytes.

Use the same member and generation. The receipt names the source turn. Use forward slashes and match each component's spelling. Each generation holds up to 256 files and 128 MiB. New attachments can evict whole oldest turns. Retained inputs expire after one hour or at close.

`unchanged_since_turn` identifies the turns with matching bytes for each path. Managed files also need matching modification times. Set `require_fresh=true` on spawn for every turn, on send for one. It also applies to extraction and export. Use `require_fresh=false` on a send when unchanged output is acceptable.

Check `allowed_unchanged` for matching bytes. Omit `save_to`. The bridge refuses unchanged, stale or unverified files before writing. Check `stale_outputs` and `freshness_unknown`.

For managed outputs, the bridge retains verified bytes until close. Other sessions need matching profile and custody for historical exports. The owner can remain active.

Check `available` and `missing_outputs`. A total transfer failure reports `failed` with `phase=outputs_incomplete`. Later batch assignments may still await submission.

To retry collection without a model turn, specify `turn` and `export_artifacts=true`. Restore changed bytes first. Choose a fresh `dest` if needed. Older keyed records can have only a path hash. Supply `expected_files` in the original order. Old unkeyed records without metadata cannot reveal their paths.

Use `allow_partial=true` to export available files. A failed export leaves the claim untouched.

For a partial export, retain the proposed `dest` and `unpublished_only=true` when present. Pin one assignment and turn. The bridge skips matching exports by path and hash. Verify local copies before close. For a collision, choose a fresh destination.

For older receipts, `verified_existing` confirms the bytes at the requested path. The original destination is unknown.

An ordinary read leaves delivery unchanged. Set `ack=true` to collect the result. Verify the output before claiming it. To claim it across sessions, also set `expected_completion_id` to its `completion_id`. Only the first claimant gets `claimed=true`. Check `claimed_by` and `claimed_at` for the winner.

With `claimed=false`, skip the external action. A lost reply leaves the claim in place. Even with `acknowledged=true`, act only on `claimed=true`.

An interrupted export can report paths in `written`. Check every hash before using those files.

A batch claim covers all members together. A prior member claim blocks the batch claim. See `blocking_member` and `claimed_by`. Other members remain available.

Keep external actions idempotent by `completion_id`.

Pin the generation, member and turn for historical reads. `later_turns` lists newer work separately. If `next_call` is empty, stop polling that result.

With a positive `offset` or a `limit`, `save_to` writes a page only. Check `save_scope: page_only` and `capped_at`. If `eof=false`, use `next_offset` as `offset` on a new path. `eof=true` confirms the end even when you skipped the beginning. For `save_scope: full_answer`, omit both `offset` and `limit`. To save a nonempty page, choose an offset from zero through `total_chars - 1`. To save a failed or partial draft, set `allow_partial=true` with `save_to`.

An acknowledged save credits the written answer range. Check `unread_turn_count` and resume `first_read` if present.

Check `delivery_modes` for supported result options. `extract_files` scans the whole answer, even when `save_to` writes one page. Check `extract_scope` for `full_answer`. Use base64 for binary files or literal FILE markers. Each `source_span` gives the worker and character offsets. Include the start and exclude the end.

Put each delimiter on its own line. For a fence, put the language first. Use one `path=`, `file=` or `filename=` label. Quote paths that contain spaces. Use the same fence character to close. Match or exceed the opening length.

`expected_files` checks the complete path list. It does not filter the answer. For `extract_files`, map selected paths to SHA-256 hex digests in `expected_sha256`. Name each path after prefix removal and before `dest`. Missing or different bytes fail before any write.

`sha256_checked` lists verified paths. `manifest_checked` refers to names. `block_format` alone checks syntax. An incomplete block prevents extraction even with `allow_partial=true`. Use `save_to` alone to inspect the raw answer.

Use `strip_prefix` with `extract_files=true` or `export_artifacts=true`. It removes a matching folder. `export_artifacts=true` writes the files under the result root. Set `inline_artifacts=true` to also return them as image and resource blocks. If the bridge omits requested inline copies, check `inline_incomplete`.

An otherwise completed export reports `status=partial`. Read the files listed in `written` under `result_root`. If no path matches, the export fails.

List expected paths after `strip_prefix` and before `dest`. Include any assignment folders. A mismatch prevents all writes. Choose a `save_to` path distinct from every extracted path.

`worker_result({"name": "review", "offset": 0})`

Required inputs are `name`.

Available with `http/full, http/full +credits, http/full +credits +root, http/full +root`, `http/workers, http/workers +credits, http/workers +credits +root, http/workers +root`.

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Read turn, batch or member pages to eof. Save files. file_output_disabled? Use extract_files for content","inputSchema":{"additionalProperties":false,"properties":{"ack":{"description":"Mark as read.","type":"boolean"},"all":{"type":"boolean"},"allow_partial":{"type":"boolean"},"dest":{"description":"Relative folder.","type":"string"},"expected_completion_id":{"type":"string"},"expected_files":{"items":{"type":"string"},"type":"array"},"expected_generation_id":{"description":"Refuse a replaced worker.","type":"string"},"expected_sha256":{"additionalProperties":{"type":"string"},"type":"object"},"export_artifacts":{"description":"Save files to dest.","type":"boolean"},"extract_files":{"description":"Write FILE blocks to dest.","type":"boolean"},"inline_artifacts":{"type":"boolean"},"last_completed":{"description":"Last finished turn.","type":"boolean"},"last_successful":{"type":"boolean"},"limit":{"type":"integer"},"member_turn":{"type":"integer"},"name":{"type":"string"},"offset":{"description":"From next_offset.","type":"integer"},"overwrite":{"type":"boolean"},"require_fresh":{"type":"boolean"},"root_index":{"type":"integer"},"save_to":{"description":"New file. With offset or limit only that page.","type":"string"},"snapshot":{"type":"boolean"},"strip_prefix":{"type":"string"},"turn":{"description":"Default: latest.","type":"integer"},"unpublished_only":{"type":"boolean"},"verbose":{"type":"boolean"}},"required":["name"],"type":"object"},"name":"worker_result"}
```

Available with `http/full +credits +files, http/full +credits +root +files, http/full +files, http/full +root +files`, `http/workers +credits +files, http/workers +credits +root +files, http/workers +files, http/workers +root +files`, `stdio/full` (any options), `stdio/workers` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Read turn, batch or member pages to eof. Save files.","inputSchema":{"additionalProperties":false,"properties":{"ack":{"description":"Mark as read.","type":"boolean"},"all":{"type":"boolean"},"allow_partial":{"type":"boolean"},"dest":{"description":"Relative folder.","type":"string"},"expected_completion_id":{"type":"string"},"expected_files":{"items":{"type":"string"},"type":"array"},"expected_generation_id":{"description":"Refuse a replaced worker.","type":"string"},"expected_sha256":{"additionalProperties":{"type":"string"},"type":"object"},"export_artifacts":{"description":"Save files to dest.","type":"boolean"},"extract_files":{"description":"Write FILE blocks to dest.","type":"boolean"},"inline_artifacts":{"type":"boolean"},"last_completed":{"description":"Last finished turn.","type":"boolean"},"last_successful":{"type":"boolean"},"limit":{"type":"integer"},"member_turn":{"type":"integer"},"name":{"type":"string"},"offset":{"description":"From next_offset.","type":"integer"},"overwrite":{"type":"boolean"},"require_fresh":{"type":"boolean"},"root_index":{"type":"integer"},"save_to":{"description":"New file. With offset or limit only that page.","type":"string"},"snapshot":{"type":"boolean"},"strip_prefix":{"type":"string"},"turn":{"description":"Default: latest.","type":"integer"},"unpublished_only":{"type":"boolean"},"verbose":{"type":"boolean"}},"required":["name"],"type":"object"},"name":"worker_result"}
```

Available with `stdio-profiles/full` (any options), `stdio-profiles/workers` (any options).

```json
{"annotations":{},"description":"Read turn, batch or member pages to eof. Save files.","inputSchema":{"additionalProperties":false,"properties":{"ack":{"description":"Mark as read.","type":"boolean"},"all":{"type":"boolean"},"allow_partial":{"type":"boolean"},"dest":{"description":"Relative folder.","type":"string"},"expected_completion_id":{"type":"string"},"expected_files":{"items":{"type":"string"},"type":"array"},"expected_generation_id":{"description":"Refuse a replaced worker.","type":"string"},"expected_sha256":{"additionalProperties":{"type":"string"},"type":"object"},"export_artifacts":{"description":"Save files to dest.","type":"boolean"},"extract_files":{"description":"Write FILE blocks to dest.","type":"boolean"},"inline_artifacts":{"type":"boolean"},"last_completed":{"description":"Last finished turn.","type":"boolean"},"last_successful":{"type":"boolean"},"limit":{"type":"integer"},"member_turn":{"type":"integer"},"name":{"type":"string"},"offset":{"description":"From next_offset.","type":"integer"},"overwrite":{"type":"boolean"},"profile":{"enum":["a","b","c","d"]},"require_fresh":{"type":"boolean"},"root_index":{"type":"integer"},"save_to":{"description":"New file. With offset or limit only that page.","type":"string"},"snapshot":{"type":"boolean"},"strip_prefix":{"type":"string"},"turn":{"description":"Default: latest.","type":"integer"},"unpublished_only":{"type":"boolean"},"verbose":{"type":"boolean"}},"required":["name"],"type":"object"},"name":"worker_result"}
```

### worker_send

`Send a worker or batch its next turn`

Suppose helpers `edge` and `copy` finished their first turn together. Each send returns a batch turn number (`turn_scope=batch`). Keep each helper name with the returned `turn`.

- Send `worker_send(name="edge", message="Check the boundary")`. If it returns turn 2, read `worker_result(name="edge", turn=2)` after completion.
- Send `worker_send(name="copy", message="Check the wording")`. If it returns turn 3, read `worker_result(name="copy", turn=3)` after completion.

For `submission=unknown`, check `worker_list`. Never resend unconfirmed work. For a started turn, call `worker_wait`. After rejection, wait for the retry delay. Repeat the same send with the same key only when `request_key_reusable=true`.

An unkeyed accepted spawn or send gets its own recovery key. A fresh unkeyed call starts an independent operation.

A dropped send never ran. Execute its `next_call` as given. If it has `next_call_template` instead, supply the listed original arguments. Check `request_key_reusable`.

Preserve all arguments when retrying a reusable key. Keep a rejected batch key for replay only. Use a fresh key for a rejected member's targeted retry.

Check `superseded_by` for a verified replacement. Inspect unrelated later work separately. Never infer a retry from answer text. Stop polling when `next_call` is null.

To restart one assignment, send it a message with `interrupt=true`. The interrupted turn reports `outcome=cancelled_by_request`. Check `partial` for a draft. If the backend shares cancellation, queue the message with `interrupt=false`.

`worker_send({"message": "Check the empty case", "name": "review"})`

Required inputs are `name, message`.

Available with `http/full, http/full +credits, http/full +credits +root, http/full +root`, `http/workers, http/workers +credits, http/workers +credits +root, http/workers +root`.

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Send a worker or batch its next turn","inputSchema":{"additionalProperties":false,"properties":{"expected_generation_id":{"type":"string"},"files":{"description":"Inline only.","items":{"properties":{"content":{},"data":{},"data_base64":{},"detail":{},"mimeType":{},"path":{},"resource":{"type":"object"},"type":{}},"type":"object"},"type":"array"},"force":{"type":"boolean"},"interrupt":{"description":"Stop the running turn first.","type":"boolean"},"message":{"type":"string"},"name":{"type":"string"},"outputs":{"items":{"type":"string"},"type":"array"},"queue_timeout_s":{"maximum":1800,"type":"number"},"request_key":{"type":"string"},"require_fresh":{"type":"boolean"},"root_index":{"type":"integer"},"steer":{"description":"Add to the running turn.","type":"boolean"},"timeout_s":{"description":"Model seconds from admission","maximum":1800,"type":"number"}},"required":["name","message"],"type":"object"},"name":"worker_send"}
```

Available with `http/full +credits +files, http/full +credits +root +files, http/full +files, http/full +root +files`, `http/workers +credits +files, http/workers +credits +root +files, http/workers +files, http/workers +root +files`, `stdio/full` (any options), `stdio/workers` (any options).

```json
{"annotations":{"destructiveHint":true,"idempotentHint":false,"openWorldHint":true,"readOnlyHint":false},"description":"Send a worker or batch its next turn","inputSchema":{"additionalProperties":false,"properties":{"expected_generation_id":{"type":"string"},"files":{"items":{"anyOf":[{"type":"string"},{"properties":{"content":{},"data":{},"data_base64":{},"detail":{},"mimeType":{},"path":{},"resource":{"type":"object"},"type":{}},"type":"object"}]},"type":"array"},"force":{"type":"boolean"},"interrupt":{"description":"Stop the running turn first.","type":"boolean"},"message":{"type":"string"},"name":{"type":"string"},"outputs":{"items":{"type":"string"},"type":"array"},"queue_timeout_s":{"maximum":1800,"type":"number"},"request_key":{"type":"string"},"require_fresh":{"type":"boolean"},"root_index":{"type":"integer"},"steer":{"description":"Add to the running turn.","type":"boolean"},"timeout_s":{"description":"Model seconds from admission","maximum":1800,"type":"number"}},"required":["name","message"],"type":"object"},"name":"worker_send"}
```

Available with `stdio-profiles/full` (any options), `stdio-profiles/workers` (any options).

```json
{"annotations":{},"description":"Send a worker or batch its next turn","inputSchema":{"additionalProperties":false,"properties":{"expected_generation_id":{"type":"string"},"files":{"items":{"anyOf":[{"type":"string"},{"properties":{"content":{},"data":{},"data_base64":{},"detail":{},"mimeType":{},"path":{},"resource":{"type":"object"},"type":{}},"type":"object"}]},"type":"array"},"force":{"type":"boolean"},"interrupt":{"description":"Stop the running turn first.","type":"boolean"},"message":{"type":"string"},"name":{"type":"string"},"outputs":{"items":{"type":"string"},"type":"array"},"profile":{"enum":["a","b","c","d"]},"queue_timeout_s":{"maximum":1800,"type":"number"},"request_key":{"type":"string"},"require_fresh":{"type":"boolean"},"root_index":{"type":"integer"},"steer":{"description":"Add to the running turn.","type":"boolean"},"timeout_s":{"description":"Model seconds from admission","maximum":1800,"type":"number"}},"required":["name","message"],"type":"object"},"name":"worker_send"}
```

### worker_spawn

`Start with name+prompt or assignments. Machine workers run independently. Default: <first assignment>-batch. Dot credits. 4 per spawn, 8 running per session, 2 starting per profile`

Use paths or inline objects for `files`. Worker network access is proxied unless disabled.

Dot workers accept `context_window` from 56000 to the model maximum. Spawn and wait report `fork_capacity`. Its limit applies during fork acquisition. Before queue events, counts use selected acquisitions and that limit. Workers that already hold a fork keep running.

After a default refusal, omitted models use a compatible alternative. Check `model_refusals` for account evidence on explicit models. For `context_window_too_small` or `context_window_too_large`, use the reported bounds. The timeout starts at admission or after staging, whichever comes later. It sets an approximate limit on model time. Cancellation and cleanup can take longer.

Acquisition and fork use a separate startup budget. First-turn input staging has its own budget.

Set `queue_timeout_s` on `worker_spawn` or `worker_send` to bound queue time separately. Choose 1 to 1800 seconds for `timeout_s` and `queue_timeout_s`. The default queue limit is 300 seconds. Follow-ups inherit the spawn limit unless you override it. If the wait exceeds that limit, the bridge returns `queue_timeout`.

Use `unsent_members` to retry rejected assignments. Follow `next_call` and check `request_key_reusable` before retrying.

A member retry uses its retained attachments. Resupply expired files with the original paths and bytes. Check the SHA-256 values in `attachments` on the retry template.

A new spawn key preserves an omitted model. Keep the same model selection when replaying that key.

Top-level `files` go to each worker. Add `assignments[].files` for one member. Check the combined paths in `assignment_files`. Use unique paths within each member. The call shares the file count and byte limits. Private inputs exclude shared room fallback.

Give a managed worker one bounded job per turn. Ask it to keep state in `/workspace/NOTES.md`. Use follow-up turns for more work. Check `staging_ms`, the UTC `turn_deadline` and `time_left_s` while running.

For managed uploads, check `input_route` for `archive`, `archive+per_file`, `per_file` or `per_file_fallback`. The bridge stops on ambiguous unpack results. Check `route` separately for the worker. For `input_upload_failed`, inspect the phase and path. Follow `next_call` and check admission before any retry.

Check `input_note` if the worker finishes early. With `inputs_used=false`, review the answer separately. After cancellation, `input_commit` can be `uncertain` or `committed`. Never assume that the worker read the uploaded files.

Managed workers use a proxy by default. Set `network=false` to block network traffic. Use `allow_writes=true` for a writable `/workspace`. With `tailnet=true`, the bridge tries to join after turn one.

Convert UTF-16 and UTF-32 text to UTF-8 first. Then encode it for `data_base64`. Direct workers can read small binary files as base64 text in `content`. Use managed storage for raw bytes.

`worker_spawn({"context_window": 56000, "name": "review", "prompt": "Review the parser"})`

Supply `name` and `prompt` for one worker or `assignments` for a batch. Each assignment needs its own name and prompt. A batch can include a shared prompt. Machine assignments start independent workers by name. Other batches take the first assignment name. The bridge keeps its first 58 characters and adds `-batch`.

Dot `context_window` choices

| Policy | Requested | Effective |
| --- | --- | --- |
| `max` | omit `context_window` | Usually 95% of the maximum (`dots_default_context_window`) |
| `standard` | `"default"` | Usually 95% of the standard window |
| `explicit` | integer token count | Usually 95% of that count |

`window_policy` shows the requested policy. `resolved_context_window` gives the token count before adjustment. A missing standard size gives `unknown`. For `mixed`, check each assignment's `policy` and `resolved` in `windows`. Check `settings.confirmed` for the effective window. As a precaution, the bridge caps `gpt-6.2-sol` requests at 272000 tokens. Check `clamped_from` and `estimated_effective` in the spawn receipt.

| Input | Limit |
| --- | --- |
| Input files | Up to 32 files per call. Use distinct destination paths. All types share 8 MiB per file and 32 MiB total. |
| Path text | Direct workers count UTF-8 bytes from disk toward the shared 256 KiB text limit. |
| Inline text | Direct workers count `content` toward the same 256 KiB UTF-8 total. |
| Base64 | Count decoded bytes. Allow 8 MiB per file and 32 MiB total. Decoded direct text also counts toward 256 KiB. |
| Media | 8 MiB each, 32 MiB total. Media skips the text limit. Pixel and duration limits also apply. |
| Managed files | 8 MiB each, 32 MiB total. Managed workers skip the direct text limit. |

Available with `http/full +credits +root`, `http/workers +credits +root`.

```json
{"annotations":{"destructiveHint":true,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":false},"description":"Start with name+prompt or assignments. Machine workers run independently. Default: <first assignment>-batch. Dot credits. 4 per spawn, 8 running per session, 2 starting per profile","inputSchema":{"additionalProperties":false,"properties":{"allow_writes":{"type":"boolean"},"assignments":{"items":{"additionalProperties":false,"properties":{"context_window":{"$ref":"#/properties/context_window"},"effort":{"type":"string"},"ephemeral":{"type":"boolean"},"expect_input":{"type":"boolean"},"files":{"$ref":"#/properties/files"},"model":{"type":"string"},"name":{"$ref":"#/properties/name"},"prompt":{"type":"string"}},"required":["name","prompt"],"type":"object"},"maxItems":4,"type":"array"},"backend":{"default":"dots","enum":["dots","codex"]},"context_window":{"oneOf":[{"minimum":32000,"type":"integer"},{"const":"default"}]},"effort":{"type":"string"},"environment":{"default":"none","enum":["none","managed","machine"]},"ephemeral":{"description":"Default true unless Codex worker","type":"boolean"},"expect_input":{"type":"boolean"},"expected_generation_id":{"type":"string"},"files":{"description":"Inline only.","items":{"properties":{"content":{},"data":{},"data_base64":{},"detail":{},"mimeType":{},"path":{},"resource":{"type":"object"},"type":{}},"type":"object"},"type":"array"},"force":{"description":"Try once despite a known limit.","type":"boolean"},"machine":{"type":"string"},"model":{"type":"string"},"name":{"pattern":"^[A-Za-z0-9][\\w.-]{0,63}$","type":"string"},"network":{"type":"boolean"},"outputs":{"description":"Files it must return.","items":{"type":"string"},"type":"array"},"prompt":{"type":"string"},"queue_timeout_s":{"maximum":1800,"type":"number"},"request_key":{"description":"Repeat it after a lost reply.","type":"string"},"require_fresh":{"description":"Refuse unchanged outputs.","type":"boolean"},"root_index":{"type":"integer"},"service_tier":{"type":"string"},"tailnet":{"type":"boolean"},"timeout_s":{"description":"Model seconds from admission","maximum":1800,"type":"number"},"workdir":{"type":"string"},"workspace":{"description":"--allowed-file-root","enum":["off","read"]},"workspace_root":{"type":"string"}},"type":"object"},"name":"worker_spawn"}
```

Available with `http/full +credits`, `http/workers +credits`.

```json
{"annotations":{"destructiveHint":true,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":false},"description":"Start with name+prompt or assignments. Machine workers run independently. Default: <first assignment>-batch. Dot credits. 4 per spawn, 8 running per session, 2 starting per profile","inputSchema":{"additionalProperties":false,"properties":{"allow_writes":{"type":"boolean"},"assignments":{"items":{"additionalProperties":false,"properties":{"context_window":{"$ref":"#/properties/context_window"},"effort":{"type":"string"},"ephemeral":{"type":"boolean"},"expect_input":{"type":"boolean"},"files":{"$ref":"#/properties/files"},"model":{"type":"string"},"name":{"$ref":"#/properties/name"},"prompt":{"type":"string"}},"required":["name","prompt"],"type":"object"},"maxItems":4,"type":"array"},"backend":{"default":"dots","enum":["dots","codex"]},"context_window":{"oneOf":[{"minimum":32000,"type":"integer"},{"const":"default"}]},"effort":{"type":"string"},"environment":{"default":"none","enum":["none","managed","machine"]},"ephemeral":{"description":"Default true unless Codex worker","type":"boolean"},"expect_input":{"type":"boolean"},"expected_generation_id":{"type":"string"},"files":{"description":"Inline only.","items":{"properties":{"content":{},"data":{},"data_base64":{},"detail":{},"mimeType":{},"path":{},"resource":{"type":"object"},"type":{}},"type":"object"},"type":"array"},"force":{"description":"Try once despite a known limit.","type":"boolean"},"machine":{"type":"string"},"model":{"type":"string"},"name":{"pattern":"^[A-Za-z0-9][\\w.-]{0,63}$","type":"string"},"network":{"type":"boolean"},"outputs":{"description":"Files it must return.","items":{"type":"string"},"type":"array"},"prompt":{"type":"string"},"queue_timeout_s":{"maximum":1800,"type":"number"},"request_key":{"description":"Repeat it after a lost reply.","type":"string"},"require_fresh":{"description":"Refuse unchanged outputs.","type":"boolean"},"root_index":{"type":"integer"},"service_tier":{"type":"string"},"tailnet":{"type":"boolean"},"timeout_s":{"description":"Model seconds from admission","maximum":1800,"type":"number"},"workdir":{"type":"string"},"workspace":{"description":"Workspace off. Inline files OK.","enum":["off"]}},"type":"object"},"name":"worker_spawn"}
```

Available with `stdio/full +credits, stdio/full +credits +podman, stdio/full +credits +root, stdio/full +credits +root +podman`, `stdio/workers +credits, stdio/workers +credits +podman, stdio/workers +credits +root, stdio/workers +credits +root +podman`.

```json
{"annotations":{"destructiveHint":true,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":false},"description":"Start with name+prompt or assignments. Machine workers run independently. Default: <first assignment>-batch. Dot credits. 4 per spawn, 8 running per session, 2 starting per profile","inputSchema":{"additionalProperties":false,"properties":{"allow_writes":{"type":"boolean"},"assignments":{"items":{"additionalProperties":false,"properties":{"context_window":{"$ref":"#/properties/context_window"},"effort":{"type":"string"},"ephemeral":{"type":"boolean"},"expect_input":{"type":"boolean"},"files":{"$ref":"#/properties/files"},"model":{"type":"string"},"name":{"$ref":"#/properties/name"},"prompt":{"type":"string"}},"required":["name","prompt"],"type":"object"},"maxItems":4,"type":"array"},"backend":{"default":"dots","enum":["dots","codex"]},"context_window":{"oneOf":[{"minimum":32000,"type":"integer"},{"const":"default"}]},"effort":{"type":"string"},"environment":{"default":"none","enum":["none","managed","machine"]},"ephemeral":{"description":"Default true unless Codex worker","type":"boolean"},"expect_input":{"type":"boolean"},"expected_generation_id":{"type":"string"},"files":{"items":{"anyOf":[{"type":"string"},{"properties":{"content":{},"data":{},"data_base64":{},"detail":{},"mimeType":{},"path":{},"resource":{"type":"object"},"type":{}},"type":"object"}]},"type":"array"},"force":{"description":"Try once despite a known limit.","type":"boolean"},"machine":{"type":"string"},"model":{"type":"string"},"name":{"pattern":"^[A-Za-z0-9][\\w.-]{0,63}$","type":"string"},"network":{"type":"boolean"},"outputs":{"description":"Files it must return.","items":{"type":"string"},"type":"array"},"prompt":{"type":"string"},"queue_timeout_s":{"maximum":1800,"type":"number"},"request_key":{"description":"Repeat it after a lost reply.","type":"string"},"require_fresh":{"description":"Refuse unchanged outputs.","type":"boolean"},"root_index":{"type":"integer"},"service_tier":{"type":"string"},"tailnet":{"type":"boolean"},"timeout_s":{"description":"Model seconds from admission","maximum":1800,"type":"number"},"workdir":{"type":"string"},"workspace":{"default":"off","enum":["off","read","write"]},"workspace_root":{"type":"string"}},"type":"object"},"name":"worker_spawn"}
```

Available with `http/full +credits +root +files`, `http/workers +credits +root +files`.

```json
{"annotations":{"destructiveHint":true,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":false},"description":"Start with name+prompt or assignments. Machine workers run independently. Default: <first assignment>-batch. Dot credits. 4 per spawn, 8 running per session, 2 starting per profile","inputSchema":{"additionalProperties":false,"properties":{"allow_writes":{"type":"boolean"},"assignments":{"items":{"additionalProperties":false,"properties":{"context_window":{"$ref":"#/properties/context_window"},"effort":{"type":"string"},"ephemeral":{"type":"boolean"},"expect_input":{"type":"boolean"},"files":{"$ref":"#/properties/files"},"model":{"type":"string"},"name":{"$ref":"#/properties/name"},"prompt":{"type":"string"}},"required":["name","prompt"],"type":"object"},"maxItems":4,"type":"array"},"backend":{"default":"dots","enum":["dots","codex"]},"context_window":{"oneOf":[{"minimum":32000,"type":"integer"},{"const":"default"}]},"effort":{"type":"string"},"environment":{"default":"none","enum":["none","managed","machine"]},"ephemeral":{"description":"Default true unless Codex worker","type":"boolean"},"expect_input":{"type":"boolean"},"expected_generation_id":{"type":"string"},"files":{"items":{"anyOf":[{"type":"string"},{"properties":{"content":{},"data":{},"data_base64":{},"detail":{},"mimeType":{},"path":{},"resource":{"type":"object"},"type":{}},"type":"object"}]},"type":"array"},"force":{"description":"Try once despite a known limit.","type":"boolean"},"machine":{"type":"string"},"model":{"type":"string"},"name":{"pattern":"^[A-Za-z0-9][\\w.-]{0,63}$","type":"string"},"network":{"type":"boolean"},"outputs":{"description":"Files it must return.","items":{"type":"string"},"type":"array"},"prompt":{"type":"string"},"queue_timeout_s":{"maximum":1800,"type":"number"},"request_key":{"description":"Repeat it after a lost reply.","type":"string"},"require_fresh":{"description":"Refuse unchanged outputs.","type":"boolean"},"root_index":{"type":"integer"},"service_tier":{"type":"string"},"tailnet":{"type":"boolean"},"timeout_s":{"description":"Model seconds from admission","maximum":1800,"type":"number"},"workdir":{"type":"string"},"workspace":{"description":"--allowed-file-root","enum":["off","read"]},"workspace_root":{"type":"string"}},"type":"object"},"name":"worker_spawn"}
```

Available with `http/full +credits +files`, `http/workers +credits +files`.

```json
{"annotations":{"destructiveHint":true,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":false},"description":"Start with name+prompt or assignments. Machine workers run independently. Default: <first assignment>-batch. Dot credits. 4 per spawn, 8 running per session, 2 starting per profile","inputSchema":{"additionalProperties":false,"properties":{"allow_writes":{"type":"boolean"},"assignments":{"items":{"additionalProperties":false,"properties":{"context_window":{"$ref":"#/properties/context_window"},"effort":{"type":"string"},"ephemeral":{"type":"boolean"},"expect_input":{"type":"boolean"},"files":{"$ref":"#/properties/files"},"model":{"type":"string"},"name":{"$ref":"#/properties/name"},"prompt":{"type":"string"}},"required":["name","prompt"],"type":"object"},"maxItems":4,"type":"array"},"backend":{"default":"dots","enum":["dots","codex"]},"context_window":{"oneOf":[{"minimum":32000,"type":"integer"},{"const":"default"}]},"effort":{"type":"string"},"environment":{"default":"none","enum":["none","managed","machine"]},"ephemeral":{"description":"Default true unless Codex worker","type":"boolean"},"expect_input":{"type":"boolean"},"expected_generation_id":{"type":"string"},"files":{"items":{"anyOf":[{"type":"string"},{"properties":{"content":{},"data":{},"data_base64":{},"detail":{},"mimeType":{},"path":{},"resource":{"type":"object"},"type":{}},"type":"object"}]},"type":"array"},"force":{"description":"Try once despite a known limit.","type":"boolean"},"machine":{"type":"string"},"model":{"type":"string"},"name":{"pattern":"^[A-Za-z0-9][\\w.-]{0,63}$","type":"string"},"network":{"type":"boolean"},"outputs":{"description":"Files it must return.","items":{"type":"string"},"type":"array"},"prompt":{"type":"string"},"queue_timeout_s":{"maximum":1800,"type":"number"},"request_key":{"description":"Repeat it after a lost reply.","type":"string"},"require_fresh":{"description":"Refuse unchanged outputs.","type":"boolean"},"root_index":{"type":"integer"},"service_tier":{"type":"string"},"tailnet":{"type":"boolean"},"timeout_s":{"description":"Model seconds from admission","maximum":1800,"type":"number"},"workdir":{"type":"string"},"workspace":{"description":"Workspace off. Inline files OK.","enum":["off"]}},"type":"object"},"name":"worker_spawn"}
```

Available with `http/full +root`, `http/workers +root`.

```json
{"annotations":{"destructiveHint":true,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":false},"description":"Start with name+prompt or assignments. Machine workers run independently. Default: <first assignment>-batch. Dot credits. 4 per spawn, 8 running per session, 2 starting per profile","inputSchema":{"additionalProperties":false,"properties":{"allow_writes":{"type":"boolean"},"assignments":{"items":{"additionalProperties":false,"properties":{"context_window":{"oneOf":[{"minimum":56000,"type":"integer"},{"const":"default"}]},"effort":{"type":"string"},"ephemeral":{"default":true,"type":"boolean"},"expect_input":{"type":"boolean"},"files":{"$ref":"#/properties/files"},"model":{"type":"string"},"name":{"$ref":"#/properties/name"},"prompt":{"type":"string"}},"required":["name","prompt"],"type":"object"},"maxItems":4,"type":"array"},"backend":{"default":"dots","enum":["dots","codex"]},"context_window":{"oneOf":[{"minimum":56000,"type":"integer"},{"const":"default"}]},"effort":{"type":"string"},"environment":{"default":"none","enum":["none","managed","machine"]},"ephemeral":{"default":true,"description":"Omit for Dot workers.","type":"boolean"},"expect_input":{"type":"boolean"},"expected_generation_id":{"type":"string"},"files":{"description":"Inline only.","items":{"properties":{"content":{},"data":{},"data_base64":{},"detail":{},"mimeType":{},"path":{},"resource":{"type":"object"},"type":{}},"type":"object"},"type":"array"},"force":{"description":"Try once despite a known limit.","type":"boolean"},"machine":{"type":"string"},"model":{"type":"string"},"name":{"pattern":"^[A-Za-z0-9][\\w.-]{0,63}$","type":"string"},"network":{"type":"boolean"},"outputs":{"description":"Files it must return.","items":{"type":"string"},"type":"array"},"prompt":{"type":"string"},"queue_timeout_s":{"maximum":1800,"type":"number"},"request_key":{"description":"Repeat it after a lost reply.","type":"string"},"require_fresh":{"description":"Refuse unchanged outputs.","type":"boolean"},"root_index":{"type":"integer"},"service_tier":{"type":"string"},"tailnet":{"type":"boolean"},"timeout_s":{"description":"Model seconds from admission","maximum":1800,"type":"number"},"workdir":{"type":"string"},"workspace":{"description":"--allowed-file-root","enum":["off","read"]},"workspace_root":{"type":"string"}},"type":"object"},"name":"worker_spawn"}
```

Available with `http/full`, `http/workers`.

```json
{"annotations":{"destructiveHint":true,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":false},"description":"Start with name+prompt or assignments. Machine workers run independently. Default: <first assignment>-batch. Dot credits. 4 per spawn, 8 running per session, 2 starting per profile","inputSchema":{"additionalProperties":false,"properties":{"allow_writes":{"type":"boolean"},"assignments":{"items":{"additionalProperties":false,"properties":{"context_window":{"oneOf":[{"minimum":56000,"type":"integer"},{"const":"default"}]},"effort":{"type":"string"},"ephemeral":{"default":true,"type":"boolean"},"expect_input":{"type":"boolean"},"files":{"$ref":"#/properties/files"},"model":{"type":"string"},"name":{"$ref":"#/properties/name"},"prompt":{"type":"string"}},"required":["name","prompt"],"type":"object"},"maxItems":4,"type":"array"},"backend":{"default":"dots","enum":["dots","codex"]},"context_window":{"oneOf":[{"minimum":56000,"type":"integer"},{"const":"default"}]},"effort":{"type":"string"},"environment":{"default":"none","enum":["none","managed","machine"]},"ephemeral":{"default":true,"description":"Omit for Dot workers.","type":"boolean"},"expect_input":{"type":"boolean"},"expected_generation_id":{"type":"string"},"files":{"description":"Inline only.","items":{"properties":{"content":{},"data":{},"data_base64":{},"detail":{},"mimeType":{},"path":{},"resource":{"type":"object"},"type":{}},"type":"object"},"type":"array"},"force":{"description":"Try once despite a known limit.","type":"boolean"},"machine":{"type":"string"},"model":{"type":"string"},"name":{"pattern":"^[A-Za-z0-9][\\w.-]{0,63}$","type":"string"},"network":{"type":"boolean"},"outputs":{"description":"Files it must return.","items":{"type":"string"},"type":"array"},"prompt":{"type":"string"},"queue_timeout_s":{"maximum":1800,"type":"number"},"request_key":{"description":"Repeat it after a lost reply.","type":"string"},"require_fresh":{"description":"Refuse unchanged outputs.","type":"boolean"},"root_index":{"type":"integer"},"service_tier":{"type":"string"},"tailnet":{"type":"boolean"},"timeout_s":{"description":"Model seconds from admission","maximum":1800,"type":"number"},"workdir":{"type":"string"},"workspace":{"description":"Workspace off. Inline files OK.","enum":["off"]}},"type":"object"},"name":"worker_spawn"}
```

Available with `stdio/full, stdio/full +podman, stdio/full +root, stdio/full +root +podman`, `stdio/workers, stdio/workers +podman, stdio/workers +root, stdio/workers +root +podman`.

```json
{"annotations":{"destructiveHint":true,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":false},"description":"Start with name+prompt or assignments. Machine workers run independently. Default: <first assignment>-batch. Dot credits. 4 per spawn, 8 running per session, 2 starting per profile","inputSchema":{"additionalProperties":false,"properties":{"allow_writes":{"type":"boolean"},"assignments":{"items":{"additionalProperties":false,"properties":{"context_window":{"oneOf":[{"minimum":56000,"type":"integer"},{"const":"default"}]},"effort":{"type":"string"},"ephemeral":{"default":true,"type":"boolean"},"expect_input":{"type":"boolean"},"files":{"$ref":"#/properties/files"},"model":{"type":"string"},"name":{"$ref":"#/properties/name"},"prompt":{"type":"string"}},"required":["name","prompt"],"type":"object"},"maxItems":4,"type":"array"},"backend":{"default":"dots","enum":["dots","codex"]},"context_window":{"oneOf":[{"minimum":56000,"type":"integer"},{"const":"default"}]},"effort":{"type":"string"},"environment":{"default":"none","enum":["none","managed","machine"]},"ephemeral":{"default":true,"description":"Omit for Dot workers.","type":"boolean"},"expect_input":{"type":"boolean"},"expected_generation_id":{"type":"string"},"files":{"items":{"anyOf":[{"type":"string"},{"properties":{"content":{},"data":{},"data_base64":{},"detail":{},"mimeType":{},"path":{},"resource":{"type":"object"},"type":{}},"type":"object"}]},"type":"array"},"force":{"description":"Try once despite a known limit.","type":"boolean"},"machine":{"type":"string"},"model":{"type":"string"},"name":{"pattern":"^[A-Za-z0-9][\\w.-]{0,63}$","type":"string"},"network":{"type":"boolean"},"outputs":{"description":"Files it must return.","items":{"type":"string"},"type":"array"},"prompt":{"type":"string"},"queue_timeout_s":{"maximum":1800,"type":"number"},"request_key":{"description":"Repeat it after a lost reply.","type":"string"},"require_fresh":{"description":"Refuse unchanged outputs.","type":"boolean"},"root_index":{"type":"integer"},"service_tier":{"type":"string"},"tailnet":{"type":"boolean"},"timeout_s":{"description":"Model seconds from admission","maximum":1800,"type":"number"},"workdir":{"type":"string"},"workspace":{"default":"off","enum":["off","read","write"]},"workspace_root":{"type":"string"}},"type":"object"},"name":"worker_spawn"}
```

Available with `http/full +root +files`, `http/workers +root +files`.

```json
{"annotations":{"destructiveHint":true,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":false},"description":"Start with name+prompt or assignments. Machine workers run independently. Default: <first assignment>-batch. Dot credits. 4 per spawn, 8 running per session, 2 starting per profile","inputSchema":{"additionalProperties":false,"properties":{"allow_writes":{"type":"boolean"},"assignments":{"items":{"additionalProperties":false,"properties":{"context_window":{"oneOf":[{"minimum":56000,"type":"integer"},{"const":"default"}]},"effort":{"type":"string"},"ephemeral":{"default":true,"type":"boolean"},"expect_input":{"type":"boolean"},"files":{"$ref":"#/properties/files"},"model":{"type":"string"},"name":{"$ref":"#/properties/name"},"prompt":{"type":"string"}},"required":["name","prompt"],"type":"object"},"maxItems":4,"type":"array"},"backend":{"default":"dots","enum":["dots","codex"]},"context_window":{"oneOf":[{"minimum":56000,"type":"integer"},{"const":"default"}]},"effort":{"type":"string"},"environment":{"default":"none","enum":["none","managed","machine"]},"ephemeral":{"default":true,"description":"Omit for Dot workers.","type":"boolean"},"expect_input":{"type":"boolean"},"expected_generation_id":{"type":"string"},"files":{"items":{"anyOf":[{"type":"string"},{"properties":{"content":{},"data":{},"data_base64":{},"detail":{},"mimeType":{},"path":{},"resource":{"type":"object"},"type":{}},"type":"object"}]},"type":"array"},"force":{"description":"Try once despite a known limit.","type":"boolean"},"machine":{"type":"string"},"model":{"type":"string"},"name":{"pattern":"^[A-Za-z0-9][\\w.-]{0,63}$","type":"string"},"network":{"type":"boolean"},"outputs":{"description":"Files it must return.","items":{"type":"string"},"type":"array"},"prompt":{"type":"string"},"queue_timeout_s":{"maximum":1800,"type":"number"},"request_key":{"description":"Repeat it after a lost reply.","type":"string"},"require_fresh":{"description":"Refuse unchanged outputs.","type":"boolean"},"root_index":{"type":"integer"},"service_tier":{"type":"string"},"tailnet":{"type":"boolean"},"timeout_s":{"description":"Model seconds from admission","maximum":1800,"type":"number"},"workdir":{"type":"string"},"workspace":{"description":"--allowed-file-root","enum":["off","read"]},"workspace_root":{"type":"string"}},"type":"object"},"name":"worker_spawn"}
```

Available with `http/full +files`, `http/workers +files`.

```json
{"annotations":{"destructiveHint":true,"idempotentHint":true,"openWorldHint":true,"readOnlyHint":false},"description":"Start with name+prompt or assignments. Machine workers run independently. Default: <first assignment>-batch. Dot credits. 4 per spawn, 8 running per session, 2 starting per profile","inputSchema":{"additionalProperties":false,"properties":{"allow_writes":{"type":"boolean"},"assignments":{"items":{"additionalProperties":false,"properties":{"context_window":{"oneOf":[{"minimum":56000,"type":"integer"},{"const":"default"}]},"effort":{"type":"string"},"ephemeral":{"default":true,"type":"boolean"},"expect_input":{"type":"boolean"},"files":{"$ref":"#/properties/files"},"model":{"type":"string"},"name":{"$ref":"#/properties/name"},"prompt":{"type":"string"}},"required":["name","prompt"],"type":"object"},"maxItems":4,"type":"array"},"backend":{"default":"dots","enum":["dots","codex"]},"context_window":{"oneOf":[{"minimum":56000,"type":"integer"},{"const":"default"}]},"effort":{"type":"string"},"environment":{"default":"none","enum":["none","managed","machine"]},"ephemeral":{"default":true,"description":"Omit for Dot workers.","type":"boolean"},"expect_input":{"type":"boolean"},"expected_generation_id":{"type":"string"},"files":{"items":{"anyOf":[{"type":"string"},{"properties":{"content":{},"data":{},"data_base64":{},"detail":{},"mimeType":{},"path":{},"resource":{"type":"object"},"type":{}},"type":"object"}]},"type":"array"},"force":{"description":"Try once despite a known limit.","type":"boolean"},"machine":{"type":"string"},"model":{"type":"string"},"name":{"pattern":"^[A-Za-z0-9][\\w.-]{0,63}$","type":"string"},"network":{"type":"boolean"},"outputs":{"description":"Files it must return.","items":{"type":"string"},"type":"array"},"prompt":{"type":"string"},"queue_timeout_s":{"maximum":1800,"type":"number"},"request_key":{"description":"Repeat it after a lost reply.","type":"string"},"require_fresh":{"description":"Refuse unchanged outputs.","type":"boolean"},"root_index":{"type":"integer"},"service_tier":{"type":"string"},"tailnet":{"type":"boolean"},"timeout_s":{"description":"Model seconds from admission","maximum":1800,"type":"number"},"workdir":{"type":"string"},"workspace":{"description":"Workspace off. Inline files OK.","enum":["off"]}},"type":"object"},"name":"worker_spawn"}
```

Available with `stdio-profiles/full +credits, stdio-profiles/full +credits +podman, stdio-profiles/full +credits +root, stdio-profiles/full +credits +root +podman`, `stdio-profiles/workers +credits, stdio-profiles/workers +credits +podman, stdio-profiles/workers +credits +root, stdio-profiles/workers +credits +root +podman`.

```json
{"annotations":{"idempotentHint":true},"description":"Start with name+prompt or assignments. Machine workers run independently. Default: <first assignment>-batch. Dot credits. 4 per spawn, 8 running per session, 2 starting per profile","inputSchema":{"additionalProperties":false,"properties":{"allow_writes":{"type":"boolean"},"assignments":{"items":{"additionalProperties":false,"properties":{"context_window":{"$ref":"#/properties/context_window"},"effort":{"type":"string"},"ephemeral":{"type":"boolean"},"expect_input":{"type":"boolean"},"files":{"$ref":"#/properties/files"},"model":{"type":"string"},"name":{"$ref":"#/properties/name"},"prompt":{"type":"string"}},"required":["name","prompt"],"type":"object"},"maxItems":4,"type":"array"},"backend":{"default":"dots","enum":["dots","codex"]},"context_window":{"oneOf":[{"minimum":32000,"type":"integer"},{"const":"default"}]},"effort":{"type":"string"},"environment":{"default":"none","enum":["none","managed","machine"]},"ephemeral":{"description":"Default true unless Codex worker","type":"boolean"},"expect_input":{"type":"boolean"},"expected_generation_id":{"type":"string"},"files":{"items":{"anyOf":[{"type":"string"},{"properties":{"content":{},"data":{},"data_base64":{},"detail":{},"mimeType":{},"path":{},"resource":{"type":"object"},"type":{}},"type":"object"}]},"type":"array"},"force":{"description":"Try once despite a known limit.","type":"boolean"},"machine":{"type":"string"},"model":{"type":"string"},"name":{"pattern":"^[A-Za-z0-9][\\w.-]{0,63}$","type":"string"},"network":{"type":"boolean"},"outputs":{"description":"Files it must return.","items":{"type":"string"},"type":"array"},"profile":{"default":"auto","enum":["auto","a","b","c","d"]},"prompt":{"type":"string"},"queue_timeout_s":{"maximum":1800,"type":"number"},"request_key":{"description":"Repeat it after a lost reply.","type":"string"},"require_fresh":{"description":"Refuse unchanged outputs.","type":"boolean"},"root_index":{"type":"integer"},"service_tier":{"type":"string"},"tailnet":{"type":"boolean"},"timeout_s":{"description":"Model seconds from admission","maximum":1800,"type":"number"},"workdir":{"type":"string"},"workspace":{"default":"off","enum":["off","read","write"]},"workspace_root":{"type":"string"}},"type":"object"},"name":"worker_spawn"}
```

Available with `stdio-profiles/full, stdio-profiles/full +podman, stdio-profiles/full +root, stdio-profiles/full +root +podman`, `stdio-profiles/workers, stdio-profiles/workers +podman, stdio-profiles/workers +root, stdio-profiles/workers +root +podman`.

```json
{"annotations":{"idempotentHint":true},"description":"Start with name+prompt or assignments. Machine workers run independently. Default: <first assignment>-batch. Dot credits. 4 per spawn, 8 running per session, 2 starting per profile","inputSchema":{"additionalProperties":false,"properties":{"allow_writes":{"type":"boolean"},"assignments":{"items":{"additionalProperties":false,"properties":{"context_window":{"oneOf":[{"minimum":56000,"type":"integer"},{"const":"default"}]},"effort":{"type":"string"},"ephemeral":{"default":true,"type":"boolean"},"expect_input":{"type":"boolean"},"files":{"$ref":"#/properties/files"},"model":{"type":"string"},"name":{"$ref":"#/properties/name"},"prompt":{"type":"string"}},"required":["name","prompt"],"type":"object"},"maxItems":4,"type":"array"},"backend":{"default":"dots","enum":["dots","codex"]},"context_window":{"oneOf":[{"minimum":56000,"type":"integer"},{"const":"default"}]},"effort":{"type":"string"},"environment":{"default":"none","enum":["none","managed","machine"]},"ephemeral":{"default":true,"description":"Omit for Dot workers.","type":"boolean"},"expect_input":{"type":"boolean"},"expected_generation_id":{"type":"string"},"files":{"items":{"anyOf":[{"type":"string"},{"properties":{"content":{},"data":{},"data_base64":{},"detail":{},"mimeType":{},"path":{},"resource":{"type":"object"},"type":{}},"type":"object"}]},"type":"array"},"force":{"description":"Try once despite a known limit.","type":"boolean"},"machine":{"type":"string"},"model":{"type":"string"},"name":{"pattern":"^[A-Za-z0-9][\\w.-]{0,63}$","type":"string"},"network":{"type":"boolean"},"outputs":{"description":"Files it must return.","items":{"type":"string"},"type":"array"},"profile":{"default":"auto","enum":["auto","a","b","c","d"]},"prompt":{"type":"string"},"queue_timeout_s":{"maximum":1800,"type":"number"},"request_key":{"description":"Repeat it after a lost reply.","type":"string"},"require_fresh":{"description":"Refuse unchanged outputs.","type":"boolean"},"root_index":{"type":"integer"},"service_tier":{"type":"string"},"tailnet":{"type":"boolean"},"timeout_s":{"description":"Model seconds from admission","maximum":1800,"type":"number"},"workdir":{"type":"string"},"workspace":{"default":"off","enum":["off","read","write"]},"workspace_root":{"type":"string"}},"type":"object"},"name":"worker_spawn"}
```

### worker_wait

`Wait for answers and read them`

After 60 seconds without a worker event following admission, `stream_status=no_events` flags silence. The turn can still finish. Its execution deadline stays in force. Check `silent_s` and `last_event_at` for the last event of a running worker. After five quiet minutes, `silence_check` reports the turn state at the service. The check never ends or repeats work.

`registry_busy=true` means other sessions held the worker registry. `agents` then shows the last saved state, and the wait collected nothing. Call it again. Check `counts` for completed, failed and cancelled members. `failed` includes `outputs_incomplete`. Count `needs_input` separately. Ignore questions with `question_current=false`.

Success with failure or cancellation gives `outcome=mixed`. A text-free wait consumes the notification. An answer stays available for its first claim.

Another session can receive the same `completion_id`. Check each entry for `delivery=first`, `delivery=reread` in the first session or `delivery=redelivered` in another. A reread includes `legacy_delivery=redelivered`. The wait summary shows `collected` for fresh results. Redelivery takes precedence over rereads.

Pending or interrupted receipts can show `delivery=redelivered` in the same session. `delivery_pending=true` means the bridge still awaits delivery confirmation.

`first_delivered_at` records the first collection time in UTC. `first_delivered_by` gives the session label. Legacy receipts can show a null time and an unknown label. Confirm an interruption and its recovered answer separately. Both share one claim.

Check `undelivered` and `unread_turn_count` across all turns. Resume `first_read` with `ack=true`. If a name fails validation, check `valid_names` before retrying.

Default waits include answer pages, which can be large.

Use `include_text=false` for short receipts with status and UTF-8 `total_bytes`. Add `verbose=true` for `total_chars`, `first_line`, delivery details and `timing_scope`. Compact text keeps decision fields and a pinned `detail_call`. Compact ready waits omit empty `agents`, `closed` and `unknown` lists. Incomplete outputs keep their error and retry guidance. Follow the member's `next_call` to read long questions or repair files.

`run_ms` measures admission through the terminal event. First-turn uploads can overlap execution. `member_ready_ms` measures queue entry to the member's collectible result. `batch_collection_ms` measures that same start to collection of the whole batch.

These times overlap. An early member can be ready before the batch time exists. Follow-up uploads precede admission. Turn duration includes synchronous cleanup. Later exports count separately. History can omit measurements.

Check `usage_unknown` and `measurement_note`. Verified configuration updates can survive owner exit.

With `timing: buffered`, output may arrive in a batch. Work under one millisecond can look identical. Treat missing `run_ms`, `duration_ms` or `first_output_ms` as unknown. For overruns, compare `requested_timeout_ms` with `run_ms`. `timeout_overrun_ms` measures extra time beyond the requested limit.

`worker_wait({"names": ["review"], "timeout": 25})`

Required inputs are `none`.

Available with `http/full` (any options), `http/workers` (any options), `stdio/full` (any options), `stdio/workers` (any options).

```json
{"annotations":{"destructiveHint":false,"idempotentHint":false,"openWorldHint":false,"readOnlyHint":true},"description":"Wait for answers and read them","inputSchema":{"additionalProperties":false,"properties":{"activity":{"type":"boolean"},"all":{"type":"boolean"},"cursor":{"type":"integer"},"expected_generation_id":{"type":"string"},"include_text":{"default":true,"description":"false: only UTF-8 total_bytes.","type":"boolean"},"mine":{"type":"boolean"},"names":{"items":{"type":"string"},"maxItems":32,"minItems":1,"type":"array"},"timeout":{"default":30,"maximum":30,"type":"number"},"verbose":{"type":"boolean"}},"type":"object"},"name":"worker_wait"}
```

Available with `stdio-profiles/full` (any options), `stdio-profiles/workers` (any options).

```json
{"annotations":{"destructiveHint":false,"openWorldHint":false,"readOnlyHint":true},"description":"Wait for answers and read them","inputSchema":{"additionalProperties":false,"properties":{"activity":{"type":"boolean"},"all":{"type":"boolean"},"cursor":{"type":"integer"},"expected_generation_id":{"type":"string"},"include_text":{"default":true,"description":"false: only UTF-8 total_bytes.","type":"boolean"},"mine":{"type":"boolean"},"names":{"items":{"type":"string"},"maxItems":32,"minItems":1,"type":"array"},"profile":{"enum":["a","b","c","d"]},"timeout":{"default":30,"maximum":30,"type":"number"},"verbose":{"type":"boolean"}},"type":"object"},"name":"worker_wait"}
```
<!-- bridge-docs:end mcp -->

<!-- bridge-docs:begin network -->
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

## Images, documents and generated files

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
`{"claude-sonnet-4-6":"gpt-6.2-astra"}`.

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


## Run a gateway

### Your first gateway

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
To go back on purpose, add `--allow-older-release` once to `serve` or `dot_bridge gateway start`.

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
   dot_bridge compute ssh dev -- sh -c 'export LC_ALL=C QUOTING_STYLE=shell-escape-always && cd /workspace && find . -mindepth 1 \( -path ./.dot-bridge-lease -o -path ./.dot-bridge-setup -o -path ./.dot-bridge-setup.json -o -path ./compute-guest-in \) -prune -o \( -exec stat -c %f:%u:%g:%N -- {} + , -type f -exec sha256sum -- {} + \) > /tmp/dot-bridge-move-dev.old.list && sort -o /tmp/dot-bridge-move-dev.old.list /tmp/dot-bridge-move-dev.old.list'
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
   dot_bridge compute ssh dev-2 -- sh -c 'export LC_ALL=C QUOTING_STYLE=shell-escape-always && cd /workspace && find . -mindepth 1 \( -path ./.dot-bridge-lease -o -path ./.dot-bridge-setup -o -path ./.dot-bridge-setup.json -o -path ./compute-guest-in \) -prune -o \( -exec stat -c %f:%u:%g:%N -- {} + , -type f -exec sha256sum -- {} + \) > /tmp/dot-bridge-move-dev.new.list && sort -o /tmp/dot-bridge-move-dev.new.list /tmp/dot-bridge-move-dev.new.list && diff /tmp/dot-bridge-move-dev.old.list /tmp/dot-bridge-move-dev.new.list && echo SAME || echo NOT SAME'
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

A drive path such as `C:\Work` is local in Windows PowerShell. With a one-letter lease name, use `a.dbr:/path`.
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
docker run -v $SSL_CERT_FILE:$SSL_CERT_FILE:ro -e SSL_CERT_FILE -e CURL_CA_BUNDLE -e REQUESTS_CA_BUNDLE \
  -e NODE_EXTRA_CA_CERTS IMAGE
docker build --secret id=ca,src=$SSL_CERT_FILE .
```

In the Dockerfile each step that downloads over HTTPS names the secret. The image keeps nothing of it:

```dockerfile
RUN --mount=type=secret,id=ca,target=/etc/ssl/certs/ca-certificates.crt,mode=0444 pip install -r requirements.txt
RUN --mount=type=secret,id=ca,target=/etc/ssl/certs/ca-certificates.crt,mode=0444 \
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

UML defaults to podnet `unix-eth:` with v0.4.0-beta.34 (`f3d6e3e5`) and `via: out`, the host proxy with the guest CA.
A snapshot baked with a build before it, such as `d3484c73`, still works.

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

The full set lists `env_start` and `env_stop` even when the server blocks mutations. Full stdio allows mutations by default. To block them, start `dot_bridge mcp --tool-set full --disable-destructive-tools`. To restore access, restart stdio without that flag.

HTTP blocks mutations by default. To allow them, start `dot_bridge serve --mcp-tool-set full --enable-destructive-tools`. The `compute` set follows the same rule with `--tool-set compute` and `--mcp-tool-set compute`.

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
Capture uses 512 KiB chunks for one path and 736 KiB for several paths.

Use `worker_result(name="rotate",export_artifacts=true,dest="checkpoint")` before close.

Pin expected_generation_id and expected_completion_id. Exports are atomic per file and grouped by assignment.

Restore via files on a fresh spawn. Session memory holds 256 items or 128 MiB for up to one hour.

Compact listings show lifecycle, activity and a five-second release_warning. Released workers reject sends with
worker_lost.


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
<!-- bridge-docs:end network -->

<!-- bridge-docs:begin state -->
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

The per-user file `~/.dot_bridge/accounts/codex_limit.json` records Codex refusals. The adjacent `codex_checks.json` stores usage check times and early retry evidence. `codex_limit.json.lock` serializes writes to both files. Pool routing files for these models live under `D/pools/*/codex/`.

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
<!-- bridge-docs:end state -->

A worker may pause for a tool before the service sends token counts. The gateway records
any counts already reported for this exchange. Otherwise it estimates the paused exchange
from the request and output and marks the ledger row with `estimated_tokens: true`.
In `dot_bridge quota --json`, `dot.worker_usage.estimated_tokens` gives the estimated
portion of the window total when present. Both portions contribute to the 80% and 95% warnings.

Clients of Responses, Chat Completions and Messages receive `dot_worker_limit` for an
exhausted worker quota. The message gives the service reset when known. A bridge
recheck time is labelled separately.

Use `dot_bridge quota --all-profiles` for the
account evidence. A fresh worker observation can move a named reset earlier, including
a correction for the same refused turn. Run `dot_bridge quota` to refresh the Codex
five-hour and weekly windows. Admission and local `dot_bridge status` use that reading.
A streaming request can wait under the existing `--limit-wait` setting.

A pool retries a portable request on another eligible member if quota runs out before
the answer starts, including buffered requests and streams with limit waiting disabled.
After part of the answer has streamed, the gateway closes the stream without a completion
event. Retry with the same identity and the full history. An open tool call or an
account-bound artifact still needs its original member.

In a named pool entry in `.dot_bridge/dot-pools.json`, add an optional routing table.
Replace the model and member names below with entries from your pool and worker catalogs.

```json
{
  "model_routes": {
    "requested-model": {
      "first_choice": "primary",
      "instead": {"model": "substitute-model", "effort": "high"}
    }
  }
}
```

Start the listener with `dot_bridge serve --dot-pool POOL --token-file FILE`.
The pool prefers the requested model on its first-choice member, then other eligible
members. The substitute uses its own configured effort. Responses identify the model
that ran.

Run `dot_bridge --profile PROFILE models --workers` for account observations.

A catalog listing can coexist with a worker refusal. An omitted model cannot start a
new gateway worker turn on a default the account currently records as refused.
A worker spawn that inherits a configured Dot model also checks the account's recorded
refusal at dispatch. Naming the model explicitly still lets the caller try it again.
