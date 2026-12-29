# dot-bridge 0.2.2

## Machines

- A damaged neighbouring lease no longer blocks operations that address one valid lease.
- `dot_bridge compute replace NAME` compares four candidates, copies the workspace with checks and gives your name to the best one.
- The machine before the replacement stays as `NAME-old` until its lease ends, and `--end-old` ends it at once.
- After a finished replacement, `compute replace NAME --end-old --yes` ends the kept machine and leases nothing.
- After that, `--end-old` refuses while something lies only on the old machine: copy it, then use `compute down NAME-old --yes`.
- If the new machine ends or loses its disk, `NAME-old` counts as the only copy of the workspace and is not ended unasked.
- `compute replace` refuses before it leases anything when files in `/workspace` belong to another user, and it names them.
- A file that changes during a replacement starts its copy again, and the machine that you already pay for stays in use.
- `compute replace` also refuses a workspace that is too large for the new machine, with the numbers.
- While a large entry changes during a swap, the new machine needs about three times its size.
- `compute down CANDIDATE --yes` gives up an open replacement and leaves the old machine as it is.
- A second replacement in the same profile is refused while one is open, and the answer names both ways on.
- A new machine is not ended while the old one is silent or without its files, unless you add `--skip-copy`.
- Login keys that you added on the old machine are named before it ends, and an older `NAME-old` from an earlier replacement is named too.
- Each preview of a replacement begins with the number of machines that it buys.
- `dot_bridge events --until machine.replaced_has_changes` tells when work on `NAME-old` was found shortly before its end.
- `dot_bridge compute replace --unfit` snapshots the affected leases, and repeating an interrupted command resumes that batch.
- `--trial PROGRAM`, `--input NAME` and `--expect FILE` let you test representative work before recovering the remaining folders.
- Unfit notices and events now offer the replacement command, and MCP exposes the same operation through `compute_replace`.
- `compute replace NAME --dry-run` lists name changes, possible interruptions, group updates and access that needs attention.
- An enrolled guest keeps its access tag while its tailnet name moves to the verified replacement device.
- Group peers learn the new door through their profile timers, and the old door stays until confirmation or relay pair expiry.
- Close an open share, replace the lease and share again.
- `compute replace` reports progress and checks for active terminal programs, open workspace writers and unsupported files before leasing candidates.
- A replacement preserves symbolic link targets and copies hard links as separate files.
- The report lists examples of work left on the previous machine and gives a copy command when a recovery archive is available.
- To replace the same name again after a successful handover, run `compute measure NAME` first.
- If the source does not answer the initial check, it keeps its name and the report shows the lease deadline when known.
- A direct service tailnet binding keeps its original lease.
- `compute up --count` now measures the network of each machine for about 80 seconds before it chooses, so a start takes that much longer.
- `dot_bridge compute measure work-1 work-2` now also tests HTTPS answers for about 80 seconds and the download speed, and `--probe-url` and `--download-url` choose the addresses.
- `dot_bridge compute ssh LEASE --ssh-backend podssh -- id` requests a shared login for one command.
- Under `[dot_bridge.compute]`, `ssh_backend = "podssh"` selects it for CLI and MCP commands and `podssh_reuse = false` requests fresh logins.
- If the pinned client is unavailable before dispatch, the bridge names the reason and uses OpenSSH.
- If a command may have run, the bridge asks you to check its result before repeating it.
- A lease with a slow processor or a flaky network is marked unfit in `dot_bridge compute top`, and `dot_bridge events --until machine.unfit` waits for such a notice.
- Measurements compare up to 216 HTTPS answers per machine with peers on the same account, including fast proxy refusals.
- The lease timer sends up to 60 small HTTPS requests every four minutes from each lease, and `dot_bridge compute status LEASE --json` counts them.
- The timer needs three leases or more to name a flaky machine soon, and a fault of ten minutes can stay unseen.
- An unfit notice names the cause, and `machine.fit` tells when the machine is good again.
- `dot_bridge compute quiet LEASE --until TIME` now waits until the background requests of that lease have ended.
- `dot_bridge compute up work --count 3` fills the count when every candidate fails on the same address, and it names that address.
- Addresses from `--probe-url` and `--download-url` stay out of reports, events and logs, but the private lease records keep them.
- `dot_bridge compute up work --count 3` gives you fit machines first and names the reason when it leaves a spare out.
- `dot_bridge compute down dev` and `dot_bridge env stop --worker HANDLE` keep the lease while a copy, an upload or a command of your profile still uses it.
- The answer `lease_writer_active` repeats your options in its next command, so run that command after the transfer has ended.
- A lease near its end is renewed even while the disk of your PC is full, and commands warn you to free space.
- The 0.2.0 and 0.2.1 timers read the same requested deadline as this version on running leases written by it.
- An older journal that is already full at handover can still leave a second timer unaware of an emergency renewal.
- A second `env stop` leaves a lease running while the first stop waits for the service to confirm the lease.
- An idle SSH connection can stay open during retirement, and `--yes` can end an active SSH command after the final copy.
- Linux recovers a lease lock left without permissions if its creator died before setting its mode.
- Setup checks the identity of its job history before repeating a request after a lost reply.
- A job start with a lost reply keeps the lease open until the machine accounts for it or you cancel it with `compute down LEASE --yes`.
- A job started after a save requires a fresh save before retirement.
- A wrong clock on your PC no longer makes the lease timer miss a renewal.
- A quiet window corrects its guest deadline if the first service clock sample arrives during the drain.
- `dot_bridge env docker start --worker HANDLE` starts a second Docker daemon with overlay storage where rootless Docker is installed, which today's managed container lacks.
- For large builds, lease a guest with `dot_bridge compute up NAME`, because its own Docker daemon shares image layers.
- Interrupting a daemon start before readiness stops the daemon created by that attempt.
- `dot_bridge env docker configure REGISTRY --username USER --worker HANDLE` passes the password through the guest environment and a pipe to Docker.
- `dot_bridge usage --managed --since 7d` lists the hours of the standalone leases that this profile recorded.
- `dot_bridge usage --managed` shows the last recorded capacity refusal even after later activity fills the audit tail.

## Workers on machines

- A slow refusal body no longer holds back the gateway status indefinitely.
- A worker whose lead died ends after one hour without a sign of that lead, and its status shows the deadline.
- A worker and its lead see the UTC reset and remaining duration separately from any earlier recheck.
- A worker on a machine names the Dot limit and its reset time also when its client leaves before it read the whole answer.
- Two `dot_bridge machine wait` calls at once on a lead machine no longer report the same end twice.

## Gateway and models

- `dot_bridge usage --by client --since 24h` adds hourly request, refusal and measured token counts from the gateway access log.
- Streaming machine requests wait in order for their client's conversation share, and `X-Dot-Bridge-Limit-Wait: 0` requests an immediate answer.
- After a limit on all pool accounts, waiting conversations spread over the accounts by window end and expected use.
- Such a conversation can move to another account after a finished turn, if that saves more than sending its history again.
- `dot_bridge gateway status` shows the latest of these placements with its reason as `last_placement`.
- A gateway started with `serve --pool-profiles` can restart gracefully while its open requests finish.
- A gateway reads only new usage records after a worker turn, so a long history no longer costs gigabytes of memory.
- Simultaneous gateway identity checks briefly wait for their turn, and a single busy reply can be retried.
- A pooled conversation can continue when its client disconnects and the gateway encounters a local error before delivering the answer.
- If 0.2.1 keeps saying the prior request owns the conversation, restart the gateway and repeat the original request with the same turn ID.
- A conversation still waiting for its owner after 15 minutes returns a final refusal with the replay command to check the turn.
- A repeated request whose turn still runs is told since when it runs and when to ask again.
- If lost work in a worker environment still runs after 15 minutes, one refusal warns you, then a new worker takes the next message.
- Messages requests accept family names such as `claude-sonnet` or `claude-haiku` without setup, and the answer names the model that worked.
- Set `{"builtin": false}` in `model-aliases.json` to turn these family names off.
- When the gateway profile has no model list, Messages resolves built-in family names from the pool members' live offers.
- A pool accepts a tool result that names only `previous_response_id` for a week, also after a restart.
- A tool result is no longer lost when the disk is full at the moment of a timeout during a graceful restart.

## Files and messages

- On Linux, new state folders and locks of a profile are private to you, and `dot_bridge doctor` lists the `chmod` command for older ones.
- Two installs that reach one settings file through links no longer overwrite each other.
- Error messages hide a whole bearer token and the home folder of a leased machine, and ordinary sentences about bearer tokens stay readable.
- `dot_bridge compute job log dev check --since-last` no longer skips output after a write that a full disk cut short.

## Upgrade

- Preview with `dot_bridge update --dry-run` and then run `dot_bridge update`.
- Exit code 13 from an installer or `dot_bridge update` means that the release is installed and a check still has something to say.
- `dot_bridge update` also replaces an older first installation, so a scheduled check starts the selected release and no older one.
- A second `dot_bridge update` right after the first waits on Linux, and on Windows it tells you to repeat it in a minute.
- `dot_bridge update --dry-run` names each gateway that will restart, and `--keep-gateways` leaves them running.
- On Windows remove the tool with `install.ps1 -Uninstall`, because uv does not know it any more 24 hours after an update.
- `install.sh` waits for a running update and ends with exit code 14 if that takes too long.
- Stop an older gateway before this one uses the same profile, because the old one can remove a newer conversation record.
- Let copies and commands that an older version started finish before you end their lease, because only this version sees its own.
- An older lease timer can repeat or miss a renewal that this version began, so update every installation that shares a profile.
- Roll back with `dot_bridge update --to dot-bridge-v0.2.1`.
- After that, a gateway that you start by hand needs `--allow-older-release` once.
- The way back stops while a `NAME-old` lives, because an older timer renews it without an end, and it names two commands for that.

## Updates

- `dot_bridge doctor` identifies first installations whose scheduled checks can start an older gateway.
- `dot_bridge update --dry-run` previews client repairs with the target release and describes automatic gateway restarts.
- `dot_bridge update --keep-gateways` leaves gateways running and lists profiles using an earlier version.
- Updating replaces an older first installation while open programs keep running, and a held Windows launcher is replaced automatically after release.
- Existing scheduled gateway checks use the selected release while the first installation is being replaced.
- `dot_bridge gateway autostart enable` checks whether Task Scheduler enabled the task and reports when it remains disabled.
