# dot-bridge 0.2.1

## Keep work when a connection breaks

On a ready lease, start a job and follow it after reconnecting.

```sh
dot_bridge compute job start dev --name check -- uname -s
dot_bridge compute job log dev check --follow
dot_bridge compute job wait dev check
```

- For a repeatable start, choose 32 random lowercase hex digits before the first attempt. Pass the same `--request-id ID` and lease each time. On `request_used`, inspect `dot_bridge compute job list dev --json`. If stop reports `stop_unconfirmed` (exit 70), check the lease for surviving processes.
- Resume logs with `--since-last`. Wait returns the job's exit code, 70 for a lost job or 75 on timeout.
- Run `dot_bridge compute save dev` for loose files, Git work and stashes. Restore into an empty directory with the receipt's `restore_argv`. Inspect saved hooks under `patches/REPOSITORY/.saved`.
- Save skips rebuildable folders such as `node_modules` beside `package.json`. It keeps a nested repository with a commit, stash or file of its own. For unreachable Git objects, it skips blobs with no known filename. It saves only known safe Git setting values by default. Use `--include-credentials` to include them. Even screened saves can contain secrets.
- Before retirement, stop writers and run `dot_bridge compute down dev --save`. A partial save or failed recheck keeps the lease.
- Copy with `dot_bridge compute copy ./data dev:/workspace/data`. If the receiver dies, repeat the command to reuse verified pieces.

  Add destinations with `--to`. Between two Linux SSH hosts, copy tries the relay first, then configured rendezvous. Use `--via pc` to forward through this computer. Set `DOT_BRIDGE_UPLOADS_AT_ONCE` from 1 to 64. The default is 8. Uploads can proceed after the slot wait expires.

## Share profiles and control costs

- Combine MCP profiles with `dot_bridge install-mcp --profiles p1,p2`. Workers and leases keep their owners. Check `profile_errors` for missing results. The default single-profile worker tool list stays the same. Compute tools gain `compute_job`.
- Run `dot_bridge serve --pool-profiles p1,p2 --share-history --token-file FILE` with distinct profiles and a private file containing one unbound bearer. Members supply models even when the gateway home has no sign-in. Set per-member concurrency with `--pool-slots`.
- On failover, send the full history. For each tool, include the call and its result. After partial output, retry with the original identity. If no member can hold the history, a new worker can omit old entries. The response reports how many in `x-dot-bridge-history-entries-omitted`.
- Limit conversations with `dot_bridge gateway share set --client NAME --max 3`. Use `--account PROFILE` for Dot places. Send `X-Dot-Bridge-Limit-Wait: 0` to decline waiting.
- Enable selected models with `--allow-codex-credits --codex-model MODEL`. Open places across members with `dot_bridge gateway share set --codex --max 3`. At a full cap, machine worker streams queue in order and can move to a member with room. Other requests receive HTTP 429 `gateway_share_limit` with `Retry-After`.
- Eligible Dot accounts with earlier estimated resets get preference. Check usage with `dot_bridge quota --all-profiles`. Before streaming, `dot_worker_limit` returns 400. Daily and Codex limits return 429 with `orbit_daily_limit` and `usage_limit_exceeded`.
- A new message stops a disconnected turn. On HTTP 410 `reader_timeout`, send a new message. Restart with `dot_bridge gateway restart --graceful`. Use `--drain-seconds` for old requests. Separate ports can serve different releases. Keep each conversation on one listener.
- Add up to 32 attachments to a new worker message. A replacement thread can take over after two consecutive confirmed turn failures. A policy refusal stops parallel tries and appears in quota and doctor reports.
- An HTTP session with the same bearer can adopt a finished, idle worker. Gateway workers inherit model and effort defaults.

## Manage machines together

- Follow `dot_bridge events --all-profiles --follow`. Resume with `--since` and the last cursor. Rotation can shorten a duration search. With `--until`, a replacement disk can trigger `machine.new_disk` and exit code 79.
- Batch builds with `dot_bridge configuration create --count 6`. Use `--at-once` to change the default concurrency of eight. Start several leases with one `--setup` script. Failed setup leaves the lease available.
- Select fast machines with `dot_bridge compute up work --count 3`. Tune with `--over`, `--cpu` and `--tools`. Resume with `--continue LIST` or release unused candidates with `--cancel LIST`.
- Inspect with `compute check`, compare with `compute measure` and review work with `compute unsaved`. During `compute quiet`, renewals continue. With `compute extend --to-most`, `lease_at_most` exits 0 and `lease_not_extended` exits 1.
- Run `dot_bridge compute each -- uptime` across profiles. Label leases with `compute assign` and inspect loads with `compute top`. Group SSH allows 64 connections per lease. Register a Linux host with `dot_bridge machine add HOST --install-client`. Use `--windows-host` for Windows remote MCP setup.
- Start a worker with `dot_bridge machine run HOST review prompt.md`. Omit the host for automatic placement. Use `--light` for small edits, `--lead` to delegate within a group and `--handover` on a follow-up after a long conversation ends. With selectors, `machine wait` returns when the first worker or job ends. Exit 75 means the wait expired.

## Upgrade

Write long options in full. Some prefixes now match two options. A signed-out 0.2.0 client can see `auth_error` first on commands that need a login. Run the printed sign-in line for that profile. On Windows it runs in PowerShell, cmd and Git Bash.

Preview with `dot_bridge update --dry-run`. Inspect `serve_gateways` in `dot_bridge doctor --local-only --json`, then run `dot_bridge update`. Setup, update and uninstall edit their own client entries and follow settings links to regular files you own. If a TOML section needs reformatting, the warning names its backup.

Update every gateway before relying on `gateway share` limits. Older gateways ignore them. A pooled conversation that 0.2.0 kept at one account can move after its client shortens the history again.

On Windows use the 0.2.1 installer for non-ASCII paths. On `publication_deferred`, close the listed programs and retry. Before a forced uv reinstall, stop clients, gateways and lease timers. Then run `dot_bridge post-install` and check each timer.

Roll back with `dot_bridge update --to dot-bridge-v0.2.0`. Restart gateways and check `dot_bridge version --json`. On `older_release`, add `--allow-older-release` to gateway startup only for deliberate rollback. Version 0.2.0 lacks job commands and the gateway version check.

## Repaired

- Error messages could show a login in a web address if it was a token alone, as in `https://TOKEN@host`, or very long. If you shared such messages, change that login. New gateway access logs on Linux are readable only by their owner; tighten existing ones yourself.
- A pooled conversation could stay at a full account after its client had shortened the history, or while a tool call was open.
- A long conversation could lose early entries without notice when it got a new worker.
- A long pooled conversation could resume with a smaller context window after disconnection.
- A retry after a broken stream could return a refusal while the original turn still existed.
- Windows installation could fail under non-ASCII user names.
- A lost parallel tool reply could leave the worker waiting.
- An invalid timer schedule for one lease could stop checks on other leases.
- A failed final copy could leave replacement work stranded.
