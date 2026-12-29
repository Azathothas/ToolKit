# dot-bridge 0.2.1

## Keep work when a connection breaks

On a ready lease called `dev`, start a job that survives disconnection.

```sh
dot_bridge compute job start dev --name check -- uname -s
dot_bridge compute job log dev check --follow
dot_bridge compute job wait dev check
```

- Resume logs with `--since-last`. Wait returns the job's exit code, 70 for a lost job or 75 on timeout. Stop targets the process group.
- Run `dot_bridge compute save dev` for loose files, Git work and stashes. Use the receipt's `restore_argv` with an empty directory. Review custom `.git` files under `patches/REPOSITORY/.saved`.
- Save skips rebuildable folders such as `node_modules` beside `package.json`. It preserves a nested repository with a commit, stash or file of its own. Save can recover up to 20,000 unreachable Git objects and 16 MiB per store. Even screened saves can contain secrets.
- Before retirement, stop writers and run `dot_bridge compute down dev --save`. A partial save or failed recheck keeps the lease. Ordinary retirement checks unmarked disks but can miss ignored files.
- Copy a tree with `dot_bridge compute copy ./data dev:/workspace/data`. Repeat to reuse verified pieces. Add destinations with `--to`. Files appear individually after verification.
- Between two Linux SSH hosts, copy tries the relay first, then configured rendezvous. Use `--via pc` to forward through this computer. Set `DOT_BRIDGE_UPLOADS_AT_ONCE` from 1 to 64 for shared upload slots. The default is 8. Uploads can proceed after the slot wait expires.

## Share profiles and control costs

- Combine local MCP profiles with `dot_bridge install-mcp --profiles p1,p2`. Workers and leases retain their owners. Check `profile_errors` for missing results. The default single-profile worker tool list stays unchanged. Compute tools gain `compute_job`.
- Start a pool with `dot_bridge serve --pool-profiles p1,p2 --share-history --token-file FILE`. Supply two distinct profiles and a private file containing one unbound bearer. Members supply models even when the gateway home has no sign-in. Set concurrency with `--pool-slots`.
- Eligible Dot accounts with earlier estimated resets get preference. Failover can share full history, including the call and its result. After a partial answer, retry with the original identity and full history.
- Limit conversations with `dot_bridge gateway share set --client NAME --max 3`. Use `--account PROFILE` for Dot places. Waiting streams take places in order. Send `X-Dot-Bridge-Limit-Wait: 0` to decline waiting.
- Add `--allow-codex-credits --codex-model MODEL` to the pool for selected models. Run `dot_bridge gateway share set --codex --max 3` to open three places across members. Only named models spend members' Codex credits. A full cap returns HTTP 429 `gateway_share_limit`. Follow `Retry-After`.
- Check measured tokens and estimates with `dot_bridge quota --all-profiles`. Dot warnings start at 80% and 95%. Before streaming, `dot_worker_limit` returns 400. Daily and Codex limits return 429 with `orbit_daily_limit` and `usage_limit_exceeded` respectively.
- A new message stops a disconnected worker turn. After five minutes without readers, a stopped turn returns HTTP 410 `reader_timeout` on retry. Send a new message.
- Use `dot_bridge gateway restart --graceful` to keep the listener. Set `--drain-seconds` for old requests (default four hours). Separate ports can serve different releases. Keep each conversation on one listener.
- A new worker message accepts up to 32 attachments. Repeated images can reuse verified decodes. A replacement thread can take over after two consecutive confirmed turn failures.
- A policy refusal stops parallel attempts and appears in quota and doctor reports. Responses streams pass through reported token counts.
- An HTTP session with the same bearer can adopt a finished, idle worker. Gateway workers inherit model and effort defaults.

## Manage machines together

- Follow changes with `dot_bridge events --all-profiles --follow`. Resume with `--since` and the last cursor. Rotation can shorten a duration search. Use `--until` to wait for an event. A replacement disk can trigger `machine.new_disk` and exit code 79.
- Batch builds with `dot_bridge configuration create --count 6`. Use `--at-once` to change the default concurrency of eight. Start several named leases with one `--setup` script. A failed setup script leaves its lease available for inspection.
- Use `dot_bridge compute up work --count 3` to select fast machines. Tune candidates with `--over`, `--cpu` and `--tools`. Resume with `--continue LIST` or release unused candidates with `--cancel LIST`.
- Inspect readiness with `compute check`, compare speeds with `compute measure` and review work with `compute unsaved`. During `compute quiet`, renewals continue while checks and copies pause.
- Extend or retire several leases together. With `compute extend --to-most`, `lease_at_most` exits 0 and `lease_not_extended` exits 1.
- Run `dot_bridge compute each -- uptime` across profiles. Label leases with `compute assign`. See loads in `compute top`. Select one lease with `compute ssh-config NAME`. Group SSH allows 64 connections per lease.
- Register Linux hosts with `dot_bridge machine add HOST --install-client`. Select SSH with `--ssh-program`. For remote MCP setup use `remote-mcp`, adding `--windows-host` for Windows.
- Start a worker with `dot_bridge machine run HOST review prompt.md`. Use `--lead` to delegate within a group. Omit the host for automatic placement. Use `--light` for small edits. Agents can launch four named assignments together on a registered lease.
- Check `machine status`, read `machine answer`, follow up with `machine send` or stop with `machine kill`. Use `--handover` after a long conversation ends. Use `machine wait` with selectors for the first worker or job to finish. Exit 75 means no end yet.
- Lease reports distinguish platform uptime from lease age. The timer prioritizes urgent renewals and checks up to four machines per home concurrently.

## Upgrade

Preview with `dot_bridge update --dry-run`. Check `serve_gateways` in `dot_bridge doctor --local-only --json`. Run `dot_bridge update` to upgrade and repair saved client entries, including custom names. For installations predating 0.2.0, check replacement instructions in `dot_bridge doctor`.

On Windows, use the 0.2.1 installer for non-ASCII paths. Open programs can retain the old build. On `publication_deferred`, close the listed programs and retry. Before a forced uv reinstall, stop clients, gateways and lease timers. Afterward run `dot_bridge post-install` and check each timer.

Return with `dot_bridge update --to dot-bridge-v0.2.0`. Restart gateways and check `dot_bridge version --json`. For `older_release`, use `--allow-older-release` only for deliberate rollback. Version 0.2.0 lacks job commands. Avoid earlier versions while holding leases.

## Repaired

- A long pooled conversation could resume with a smaller context window after disconnection.
- Retrying after a broken stream could produce a refusal instead of recovering the original turn.
- Windows installations could fail under non-ASCII user names or after a forced uv installation.
- A lost parallel tool reply could leave the worker waiting despite a retry.
- A missing final item could hide a completed answer.
- Oversized tool results could end a turn without a usable explanation.
- Cleanup could hold a slot after its container ended.
- A failed service check could stop later lease maintenance.
- A failed final copy could leave replacement work stranded.
- A new configuration could lose its slot before the first start.
- Windows shell quoting could change Linux arguments or split paths containing spaces.
- Repeated portal checks could leave dead processes behind.
