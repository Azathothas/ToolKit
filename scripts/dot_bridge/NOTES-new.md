# dot-bridge 0.2.1

## Keep work when a connection breaks

Start a job on a ready lease. After reconnecting, read its output or wait for it to finish.

```sh
dot_bridge compute job start dev --name check -- uname -s
dot_bridge compute job log dev check --follow
dot_bridge compute job wait dev check
```

- For a repeatable start, choose 32 random lowercase hex digits before submitting. Reuse the lease and `--request-id ID`. On `request_used`, inspect `dot_bridge compute job list dev --json`. On `stop_unconfirmed` (exit 70), check the lease for surviving processes.
- Resume a log with `--since-last`. Wait returns the job's exit code, 70 for a lost job or 75 on timeout.
- Run `dot_bridge compute save dev` for loose files, Git work and stashes. Restore into an empty directory with the receipt's `restore_argv`. Inspect saved hooks under `patches/REPOSITORY/.saved`.
- Save skips rebuildable folders such as `node_modules` beside `package.json`. It keeps a nested repository with a commit, stash or file of its own. It skips unnamed unreachable blobs and screens Git settings. Use `--include-credentials` to retain unscreened values and blobs. Even screened saves can contain secrets.
- Stop writers before `dot_bridge compute down dev --save`. A partial save or failed recheck keeps the lease.
- Copy with `dot_bridge compute copy ./data dev:/workspace/data`. If the receiver dies, repeat to reuse verified pieces. Add destinations with `--to`. Between two Linux SSH hosts, copy tries the relay, then configured rendezvous. Use `--via pc` to forward through this computer.
- Set `DOT_BRIDGE_UPLOADS_AT_ONCE` from 1 to 64. The default is 8. An upload can proceed when its wait for a slot expires.

## Share profiles and control costs

- Combine local MCP profiles with `dot_bridge install-mcp --profiles p1,p2`. Workers and leases keep their owners. Check `profile_errors` for missing results. The default single-profile worker tool list stays the same. Compute tools gain `compute_job`.
- Run `dot_bridge serve --pool-profiles p1,p2 --share-history --token-file FILE` with distinct profiles and one unbound bearer in a private file. Members supply models even when the gateway home has no sign-in. Set per-member concurrency with `--pool-slots`.
- To move accounts, send the full history, including the call and its result for each tool. After partial output, keep the original request identity. If all members have too small a window, a new worker can omit early entries. Check `x-dot-bridge-history-entries-omitted` for the count.
- If a client resends its user messages without the assistant replies, it stays on its original account even when that account is full. Send both sides to allow a move. Responses clients can use `previous_response_id` to continue on the original account. A client that replaces old messages with a summary can move if its own worker would also start fresh.
- Limit conversations with `dot_bridge gateway share set --client NAME --max 3`. Use `--account PROFILE` for Dot places. Send `X-Dot-Bridge-Limit-Wait: 0` to decline waiting.
- Select models with `--allow-codex-credits --codex-model MODEL`. Open places with `dot_bridge gateway share set --codex --max 3`. At a full cap, machine worker streams queue in order and can move to a member with room. Other requests receive HTTP 429 `gateway_share_limit` with `Retry-After`.
- With `--pool-profiles`, the gateway prefers eligible Dot accounts with earlier estimated resets. Inspect usage with `dot_bridge quota --all-profiles`. Before streaming, a worker limit returns HTTP 400 `dot_worker_limit`. Daily and Codex limits return HTTP 429 with `orbit_daily_limit` and `usage_limit_exceeded`, respectively.
- On HTTP 410 `reader_timeout`, send a new message. A new message can interrupt a disconnected turn. Restart with `dot_bridge gateway restart --graceful`. Set `--drain-seconds` for old requests. Keep each conversation on one listener when serving different releases on separate ports.
- A new worker message accepts up to 32 attachments. After two consecutive confirmed turn failures, a replacement thread can take over. A policy refusal stops parallel tries and appears in quota and doctor reports.
- A Responses stream reports cumulative token usage in extra `response.in_progress` events.
- A second HTTP session with the same bearer can adopt a finished, idle worker. Gateway workers inherit model and effort defaults.

## Manage machines together

- Follow `dot_bridge events --all-profiles --follow`. Resume with `--since` and the last cursor. Rotation can shorten a duration search. An event wait with `--until machine.new_disk` exits 0 on a match. `compute check` reports a replacement disk with exit code 79.
- Batch builds with `dot_bridge configuration create --count 6`. Change the default concurrency of eight with `--at-once`. Use `--setup FILE` on `compute up` to run a script on each lease. A failed setup on a single lease leaves it available.
- Select fast machines with `dot_bridge compute up work --count 3`. Tune with `--over`, `--cpu` and `--tools`. Resume with `--continue LIST`. Use `--cancel LIST` to release unused candidates.
- Inspect readiness with `compute check`, compare speeds with `compute measure` and review work with `compute unsaved`. Renewals continue during `compute quiet`. With `compute extend --to-most`, `lease_at_most` exits 0 and `lease_not_extended` exits 1.
- Run `dot_bridge compute each -- uptime` across profiles. Label leases with `compute assign` and inspect loads with `compute top`. Group SSH allows 64 connections per lease.
- Register a Linux host with `dot_bridge machine add HOST --install-client`. For a Windows PC and Windows SSH host, use `remote-mcp HOST --windows-host`.
- Start a worker with `dot_bridge machine run HOST review prompt.md`. Omit the host for automatic placement. Use `--light` for small edits or `--lead` to delegate within a group. After a long conversation ends, use `machine send HOST review next.md --handover`. With selectors, `machine wait` returns when the first worker or job ends. Exit 75 means the wait expired.

## Upgrade

Write long options in full. Some prefixes now match two options. A signed-out 0.2.0 client can see `auth_error` first on commands that need a login. Run the printed sign-in line for the selected profile in PowerShell, cmd or Git Bash on Windows.

Preview with `dot_bridge update --dry-run`. Inspect `serve_gateways` in `dot_bridge doctor --local-only --json`, then run `dot_bridge update`. Setup, update and uninstall follow settings links to regular files you own and edit their own client entries. If a TOML section needs reformatting, the warning names its backup.

Before you first restart a 0.2.0 gateway, let open tool calls finish. It cannot record a timeout already on its way.

Update every gateway before relying on `gateway share` limits. Older listeners ignore them. On Windows, use the 0.2.1 installer for non-ASCII paths. On `publication_deferred`, close the listed programs and retry. Before you install over an old version with `install.sh` or a forced uv reinstall, stop clients, gateways and lease timers. Then run `dot_bridge post-install` and check each timer.

Roll back with `dot_bridge update --to dot-bridge-v0.2.0`. Restart gateways and check `dot_bridge version --json`. On `older_release`, add `--allow-older-release` to gateway startup only for deliberate rollback. Version 0.2.0 lacks job commands and the gateway version check.

## Repaired

- Client entries, services and scripts with command names from 0.1.x work again, and `dot_bridge update` replaces the old tool set name in client entries.
- Error messages could show a very long login, or a token alone as in `https://TOKEN@host`, so change a login that you shared.
- The bridge now creates owner-only access logs on POSIX, so check the permissions on any existing logs separately.
- A pooled conversation could stay on a full account after the client shortened its history or returned a tool result.
- A new worker could drop early history without reporting how many entries it omitted.
- A long pooled conversation could resume with a smaller context window after disconnection.
- A retry after a broken stream could return a refusal while the original turn still existed.
- Windows installation could fail under non-ASCII user names.
- A lost parallel tool reply could leave the worker waiting.
- A gateway pool could not start while one member was signed out.
- An invalid timer schedule on one lease could stop checks on other leases.
- A failed final copy could let retirement proceed on a replacement machine.
