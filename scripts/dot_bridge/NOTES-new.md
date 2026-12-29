# dot-bridge 0.2.1

Leave a job running on a lease, copy a tree or bring unfinished work home. One feed shows changes across your profiles. One MCP server can use several profiles.

## New

### Long jobs on a leased machine

On a ready lease called `dev`, start a named job and come back for its output.

```sh
dot_bridge compute job start dev --name check -- uname -s
dot_bridge compute job log dev check --follow
dot_bridge compute job wait dev check
```

The job survives a lost connection. Add `--since-last` to the log command to resume reading. Wait returns the job's exit code, 70 for a lost job, or 75 when the wait expires without a final result. Stop ends the job's process group. Agents can use the MCP tool `compute_job`.

### A new machine with your tools

Write your setup commands in a local file. Then `dot_bridge compute up dev --setup ./setup-tools.sh` uploads the file, runs it when the lease is ready and waits. If the script fails, the lease stays available. In one test, the new machine was ready and its script had finished after 238 seconds.

### Copy files and folders

Set `DOT_BRIDGE_UPLOADS_AT_ONCE` from 1 to 64 to control concurrent machine uploads across your programs. The default is 8.

These examples use a local folder called `data` and ready leases called `dev`, `other` and `build`.

```sh
dot_bridge compute copy ./data dev:/workspace/data
dot_bridge compute copy dev:/workspace/data other:/workspace/data
dot_bridge compute copy ./data dev:/workspace/data --to build:/workspace/data
```

Each finished file appears after verification. Repeat an interrupted copy to reuse verified pieces. A failed destination leaves the others running. The receipt tells you which ones to retry.

In one test, a 104.9 MB file went from a PC to a lease in 21.5 seconds. With `scp`, it took 22.4 seconds. In one test, 104.9 MB in 502 files went from one lease to another in 24.2 seconds.

### Save unfinished work

Save skips a `node_modules` directory beside its `package.json`. It preserves a nested repository with a commit, stash or file of its own.

`dot_bridge compute save dev` brings back loose files and Git work, including unpushed commits and stashes. Read the receipt for omissions and use its `restore_argv` with an empty directory. Credential-like filenames are excluded by default. File contents and Git history can still hold secrets.

Stop writers before using `dot_bridge compute down dev --save`. It checks the saved work again before ending the lease. A failed or partial save keeps the lease. In one test on Windows, `restore.sh` restored all 9,032 files of a save with equal checksums.

### See what changed

A duration such as `--since 1d` reads retained events. If rotation removed part of that period, standard error identifies the oldest available event.

`dot_bridge events --all-profiles --follow` shows recorded changes to machines, leases, jobs, workers, gateways, quota and sign-ins. Use `dot_bridge events --until machine.back=dev` to wait for a recovery in the current profile. Add `--json` for JSON Lines. Pass the last cursor to `--since` with the same profiles to resume. A full disk or a stopped writer can leave gaps.

### One command on every machine

- Use `dot_bridge compute check` to inspect machine readiness. Compare machines in one run with `dot_bridge compute measure work-1 work-2`.
- Resume an interrupted batch with `dot_bridge compute up --continue LIST`. Use the list identifier in the receipt.
- Run `dot_bridge compute unsaved` before ending a fleet. It lists work that exists only on the machines.
- Use `compute quiet` during a timed measurement. The timer keeps renewing the grant during the quiet period.

`dot_bridge compute each -- uptime` reports each lease's result across your profiles, including machines it could not reach. Add `--this-profile` before the command separator to limit the run. `dot_bridge compute assign dev "build team"` adds a local label visible in `dot_bridge compute top`.

### Workers on your own Linux machine

- For small text edits, pass `--light` to automatic placement. Four processors can take one heavy worker or three light workers before another machine is preferred.
- For a finished LONG worker, run `dot_bridge machine send HOST review next.md --handover`. The new worker keeps the folder and receives the old answer path.

- Start a lead with `dot_bridge machine run HOST review prompt.md --lead`. It can assign work to other group members.
- Use `dot_bridge machine wait --timeout 30m` to collect worker outcomes. Exit 75 means the wait expired while work was outstanding.

Put the brief in `prompt.md` on the PC. Replace `HOST` with a Linux SSH alias with Python 3.10 or newer. From a signed-in profile, wait for registration to report ready, then run the worker and check its status before reading the answer.

```sh
dot_bridge machine add HOST --install-client
dot_bridge machine run HOST review prompt.md
dot_bridge machine status HOST
dot_bridge machine answer HOST review
```

Send a follow-up from a file or stop the current turn. On a registered lease, agents can start up to four named assignments in separate folders in one call. In one test, one PC ran workers on several Linux machines at the same time.

### Gateway and profiles

- A pool lists models from its members when the gateway home has no sign-in. New conversations favor an available member whose estimated window ends soonest.

- Check `profile_errors` on combined reads. Retry the omitted home by profile name. Named worker retries stay with their owning home.

- Create several configurations with `dot_bridge configuration create --count 6`. Eight builds can run at once by default.

- Use `dot_bridge gateway share set --client NAME --max 3` to limit active conversations immediately. Use `--account PROFILE` for a pool member.

- If a pool member hits its usage limit, another available member can continue from complete portable history containing the call and its result.

- Run `dot_bridge gateway restart --graceful` to keep the listening socket during restart. Existing requests get four hours to finish by default.

- Use one local MCP server for several homes with `dot_bridge install-mcp --profiles p1,p2`. Substitute configured profile names. A worker or lease keeps its owning profile.
- Share a model gateway with `dot_bridge serve --pool-profiles p1,p2 --share-history --token-file TOKEN_FILE`. Supply a private file with one unbound bearer. Failover can send the conversation history to another member. Use `--pool-slots` to set concurrency per member.
- See measured tokens and estimated Dot usage with `dot_bridge quota --all-profiles`. Warnings mark 80% and 95% of the estimate. Responses streams pass on token counts when the service supplies them.
- Send the HTTP header `X-Dot-Bridge-Limit-Wait: 0` for an immediate streaming limit refusal. Workers started through the gateway inherit its model and effort defaults.
- Set up a remote client from the short plan printed by `dot_bridge remote-mcp HOST`. For a Windows SSH host, use `dot_bridge remote-mcp HOST --windows-host`.

## Better

- With `compute extend --to-most`, `lease_at_most` means the existing grant already reaches the service maximum. It exits 0.
- If the service accepts the request without extending the grant, `lease_not_extended` exits 1.

- Watch for `machine.new_disk` after a service restart. Commands that detect a replacement disk can return exit code 79. Check the lease before resuming work.

- Before streaming, a worker limit returns HTTP 400 with `dot_worker_limit`. The daily limit returns HTTP 429 with `orbit_daily_limit`.
- A full Codex usage window returns `usage_limit_exceeded`. Check the reported reset before retrying.
- A worker limit after partial output closes the stream. Retry with full history.

- Long conversations can keep using pictures. The limit is 32 in one new worker message. Repeated pictures can reuse a verified decode.
- After two confirmed failed turns, the gateway can start a replacement thread from complete history. An unresolved tool call stays on its worker.
- A service policy refusal ends the turn. The gateway reports it once, ends any parallel first-output try and counts the refusal in quota and doctor.
- Leases show platform uptime after a restart. A home checks up to four machines at once while due renewals run independently.

## Repaired

- The Windows installer works with a user name outside ASCII. It also works again after a direct `uv tool install --force`.
- Retrying a request after a lost parallel tool reply can deliver the outstanding results without running a completed call twice.
- A missing final text item can be recovered from the turn history. When the service rejects a tool result for its size, the worker can continue with a short notice.
- A worker stuck in cleanup can release its slot when the bridge verifies the container ended. A reconnected HTTP client with the same bearer can reclaim a finished, idle worker.
- A failed service check no longer stops later timer visits. After sleep the timer can report a confirmed lease expiry.
- A replacement lease keeps its checkpoint and remaining grant when the final copy fails. The operator can retry while the grant lasts.
- A new compute configuration checks account inventory before creation and stays reserved for the first start. A slot refusal tells you when to wait.
- On Windows, quoted paths and Linux command arguments survive the trip through Git Bash. Remote setup preserves paths with spaces.
- Repeated portal checks reuse the guest's running keeper. They no longer leave an ended process behind on each visit.

## Before you upgrade

- Two gateway releases can use separate ports in one profile. Send each conversation to one listener.
- A release that detects a newer gateway record refuses startup with `older_release`. For a deliberate rollback, pass `--allow-older-release` on that start.

- Inspect `serve_gateways` in `dot_bridge doctor --local-only --json` for running listeners that need different arguments on restart.

- Run `dot_bridge update --dry-run` to preview client repairs and gateway restarts. Custom entry names are supported.
- If your first installation predates 0.2.0, run `dot_bridge doctor` for the replacement command when configuration updates are refused.

- The default single-profile worker tool list stays the same. The compute tool set gains `compute_job`. Serving several profiles is opt-in.
- In tests on Linux, upgrades from 0.1.17, 0.1.20 and 0.2.0 kept workers, leases and conversations. Returning to the old version also kept them.
- Upgrade with `dot_bridge update` or the installer. After `uv tool install --force`, run `dot_bridge post-install` to repair saved client entries.
- On Windows, `dot_bridge update` works while clients and gateways run. The installer keeps the old version until you close the open clients. Close them and run it again.
- On Windows, close all clients and gateways before `uv tool install --force`. With one open, uv removes part of the program and stops. Close it and repeat the command.
- On Windows, do not go back with the installer of 0.1.17. Use `dot_bridge update --to dot-bridge-v0.1.17` or the 0.2.1 installer with `-Ref dot-bridge-v0.1.17`. Before 0.2.0 there is no lease timer, so the update refuses while you have a leased machine.
- If your Windows user name has letters outside ASCII, use only the 0.2.1 installer. Older installers can damage the installation. `dot_bridge update` of an older version can stop with an encoding error and keeps the old version.
- If an interrupted update from 0.1.17 fails again with `WinError 2`, stop the gateway and repeat the update.
- To return to 0.2.0, run `dot_bridge update --to dot-bridge-v0.2.0`. Then restart your gateways and check `dot_bridge version --json`.
- Version 0.2.0 lists your leases but has no `compute job` command.

## Known limits

- Group SSH access accepts up to 64 connections per lease. OpenSSH connection sharing can carry multiple sessions over one connection.

- The guest image is the one shipped with 0.2.0. Its limit on very large numbers of memory areas still applies.
- Copy directly between two Linux SSH hosts. The public relay is the default for remote pairs.
- If relay setup fails, the bridge can use a configured rendezvous store. Select `--via pc` to forward through the PC.
- A tree is published one file at a time. With `--to`, each destination reads the source again.
