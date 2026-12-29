# Move lease logins to podssh

Bundle a pinned client on the operator PC. Make it the default only after lease revocation, tool compatibility and latency pass on Linux and Windows. One profile setting, `ssh_backend = "openssh"` under `[dot_bridge.compute]`, selects the existing path throughout. This setting is proposed.

**Evidence.** READ means inspected code, manual or issue report. ASSUME means a proposed integration or an upstream capability requiring a release test. Bridge line numbers refer to `96b5aa889414`, under `src/dot_bridge/` unless indicated. Upstream references are the [main manual](https://github.com/PodUtils/podssh/blob/2d66b8a188a1/docs/cli.md), [main SSH options](https://github.com/PodUtils/podssh/blob/2d66b8a188a1/crates/podssh-cli/src/ssh/options.rs#L265) and [PR 464 at the inspected head](https://github.com/PodUtils/podssh/tree/e2f7306a5b8e/crates/podssh-cli/src).

| Today | File and lines | podssh evidence | What can go when verified |
|---|---|---|---|
| Fresh SSH per command or PTY. Alias include, strict pin, KnownHostsCommand and ProxyCommand authorize stock tools. | `compute_session.py:1333-1440,1462-1560`; README 7276-7286 | READ main accepts its own proxy. PR adds command-line `exec:` and keyed mux. | Fresh process/login per managed command. Keep generated Host blocks for external callers. |
| Owner portal authenticates a WebSocket, detects stalls during blocked writes and pumps bytes. Guest and plain container launch and supervise pinned podportal or legacy dbrelay. | `compute_transport.py:48-88`; `compute_socket.py:75-248`; `guest_kit/portal.py:156-211,257-395,427-533` | READ PR consumes a helper's duplex stream. ASSUME a native portal dialer could match it later. | Repeated upgrades on warm sessions. Retire the pump only after header, redirect, stall and legacy-peer parity. Keep the remote listener. |
| Platform tunnel, staggered route race and cooldown. Enrolled guest offers inbound tailnet. Direct-tailnet helper separately routes outbound SSH and HTTPS. | `compute_platform.py:74-185,421-592`; `direct_tailnet.py:70-205,246-375`; README 7919-7935 | READ PR accepts one exec road. | Repeated tunnel setup. Bridge keeps policy, enrollment, cleanup and `dbr-dial run`. |
| Disabled open-ahead helper holds a lazy portal socket and serves framed local requests. | `compute_spare.py:3-16,155-408`; `compute_ask.py:2-12,183-295` | READ main mux reuses authenticated SSH. | Retire spare startup and its framing after parity. Preserve common binary stdio. |
| Group members get revocable doors and managed SSH includes. Shares export separate keys and pins. | `group_door.py:130-208,246-352,370-460`; `share_folder.py:171-220` | ASSUME equivalent membership and receiver isolation would need independent proof. | Only redundant owner-side login setup. Keep group and receiver access independent of the PC mux. |
| Copy uses SSH for setup/progress, peer TLS over podnet for payload, rendezvous or explicit PC forwarding, with verified resume. | `compute_copy.py:337-469,514-646`; `copy_peer.py:134-161,213-315,386-425`; `relay_copy.py:70-99,202-283,385-426` | READ main documents file copy. ASSUME parity with bridge resume and cleanup requires testing. | Per-transfer lease login. Keep verified data path and outside hosts' own SSH configuration. |

## The boundary at each login

**ASSUME: bridge contract.** Resolve alias to profile, immutable lease, target plane and generation. Call `compute_admission.authorize` (1042-1061) before each cold or warm channel, forward or reconnect. Preserve admission-only tickets, fresh proof for programmatic callers, the 180 s standing proof, 60 s known-host grace and matched 300 s outage allowance. Bind the mux to profile, handle, boot, plane, identity, pin, requested route and binary generation.

Compare under the lease lock at dispatch. A changed pin/workspace or invalid proof closes admission immediately. A restarted generation needs readmission.

Give podssh one authorized byte stream. The bridge helper receives the route selector and handle. For auto it races portal first, platform after 3 s or an earlier dial failure, then certified tailnet. Respect platform pauses and its 5-minute preference after portal trouble. Cancel losing dials. Keep explicit routes, certification scope, container-only portal and rendezvous setup fallback.

Only the authorized origin receives the cached/refreshed portal cookie and per-lease token in `Cookie` and `X-Dot-Lease-Token`; host plane adds `X-Dot-Plane`. Reject redirects. Keep these values inside the bridge dialer, out of podssh arguments, logs, configuration and other routes.

**READ: PR only.** Start with `mux start --mux-key KEY -F none -i CLIENT`, strict host checking, one private UserKnownHostsFile, GlobalKnownHostsFile=none and HostKeyAlias matching the plane's pin. Supply `-o ProxyCommand=exec:HELPER ... %n` on argv. The program is literal, substitutions occupy whole arguments, Windows requires a native executable, and config-file exec is refused. Repeated start checks binding and pin bytes. A warm exec uses the existing login. [Exec road](https://github.com/PodUtils/podssh/blob/e2f7306a5b8e/crates/podssh-cli/src/ssh/exec_proxy.rs) | [PR limitations](https://github.com/PodUtils/podssh/pull/464)

**ASSUME: results and teardown.** Keep stdout/stderr binary-clean. Use a private side channel from the helper for bridge status, e.g. `{"v":1,"route":"portal","phase":"before_dispatch","code":75,"reason":"connection_lost","next_argv":["dot_bridge","compute","status","LEASE"]}` (schematic). On completion carry remote status separately, including 75 or 255.

Retry only a typed transient before dispatch within budget. For uncertain dispatch, report "Connection lost. Command may have started. Check its result before repeating." Preserve proxy codes 75 transient, 77 refusal and 78 configuration. READ main mux check/list emit tabular records. Lease JSON and dispatch certainty belong to the adapter.

On down, fence ordinary work first and allow only the scoped final checkpoint. Then stop the owned mux and helper, wait for exit and remove state. Fence also on expiry, replacement and profile connections-off. Enforce the deadline independently of the foreground caller.

Track OS process ownership outside the disposable mux home and reap by verified identity after a crash. READ #466 reports an unreachable live master after home deletion. Same-user local software is inside the mux trust boundary.

## Independently shippable steps and release gates

1. **Package, inactive.** Pin platform/architecture, version and SHA-256 beside existing pins. Verify before atomic install in a versioned directory. Test concurrent installs, bad digest, offline reuse and scanner quarantine. On quarantine, report the unavailable binary and the stock switch.

   Keep the previous verified binary until its processes exit. Roll back the manifest.
2. **Cold login, opt-in.** Require a released build passing the PR exec-road tests. Run a fake helper through real sshd for command, PTY, quoting and binary streams. Add distinct guest/container pins, expired proof and explicit routes. Compare remote exit 255 with transport loss. Roll back with the profile switch.
3. **Warm commands, opt-in.** Serialize first start per binding. Authorize every channel. Serialize revocation with dispatch and stop active forwards when authorization is withdrawn. Bound idle masters and queues across 60 leases. Test two profiles with the same alias and two versions during upgrade. Test pin rotation, deleted home, deadline, disconnect and simultaneous down/start.

   Drain with the binary that started each master before changing versions. Disable reuse independently.
4. **External tools and default.** Gate each supported entry point on the same switch. Keep `dot_bridge compute ssh LEASE -- COMMAND`, `ssh -F FILE NAME.dbr`, scp, sftp, rsync, git, jobs, shares and copy. Test PTY resize, interrupt, `-L/-R/-D/-N/-W`, saved configurations and separate profile files. A proposed stock-client endpoint must authorize each connection and preserve end-to-end host identity.

   Keep existing ProxyCommand until that passes. Flip default last. The switch restores stock behavior for the next call without regenerating the configuration. Users see route, reason and one recovery action on failure. Mux handles, tokens and internal ports stay private.

**READ: open upstream gates.**

| Issue | Gate |
|---|---|
| #455 | Windows duplex hang. Compare 3 and 64 MB byte-for-byte |
| #456 | extra RTT |
| #457 | session ceiling. Test 40 against MaxSessions 10 |
| #458 | connection loss |
| #459 | Windows stock-client/PTY endpoint |
| #460 | reverse forwarding |
| #461 | prediction against stock sshd. Keep prediction off |
| #462 | file consent. Use argv |
| #463 | comparative timings |
| #464 | unmerged road |
| #465 | version-dependent `ssh -G` boolean spelling |
| #466 | orphan cleanup |

READ #463 reports 605 ms median warm and 2.424 s median cold on its 290 ms RTT path. Reproduce on the pinned build and record the RTT alongside each target. [Issue series, starting at 455](https://github.com/PodUtils/podssh/issues/455) | [Benchmark overview](https://github.com/PodUtils/podssh/issues/463) | [Orphan report](https://github.com/PodUtils/podssh/issues/466)

**ASSUME: acceptance protocol.** On the same route, RTT and sshd, time from caller launch through remote exit, including proof. Alternate backends, record raw samples, p50/p95, failures and RTT. Require warm p50 at most 0.28 s and first login p50 <2 s with no master. All 40 synchronized warm commands must be correct within 0.33 s wall time. Repeat across 60 leases with bounded process/socket counts. After the last lease ends require zero owned login processes or listeners, including after a parent crash.

On Windows repeat under native OpenSSH, PowerShell and Git SSH with spaced paths, pipe ACLs, two installed versions and an active scanner. Repeat portal login behind a corporate CONNECT proxy with its trusted CA, proxy refusal and blocked upgrades. Only route-specific credentials may reach each dialer. These are targets awaiting measurement.
