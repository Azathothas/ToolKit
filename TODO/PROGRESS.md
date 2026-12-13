# PROGRESS.md

The record: the state, the measured baseline, what this session did, what is in
progress, the work order and the open questions. ⛔ **Rewritten every session; it
carries no history**, and the record check refuses a section the model does not
have. [INDEX.md](INDEX.md) lists the entries, [RULES.md](RULES.md) holds the
standing rules and the rulings in force, and history is in git, the entries and
`docs/HISTORY/`.

## State

```text
session started 2026-12-13T20:59:53Z; it ends on TOOL-48, dot_bridge Plane 3 + hardening and cg_profile expiry/collision checks, for the operator
baseline        aaddbf3, full gate 24/24 ok (80 s, zero skips)
head            this commit on main: Plane 3 exec recorder/guardrails, dynamic defaults, HTTP/2 hardening, and cg_profile expiry/collision diagnostics, TOOL-48 done
entries         total 297  open 13  blocked 0  done 284
this session    Phase 4B integration: dot_bridge Plane 3 + dynamic defaults + hardening, cg_profile expiry/collision checks, docs, future TODOs, gate, push, install, and skill update
```

## Baseline

Measured on this host unless a row says read.

| what | value | read from |
| --- | --- | --- |
| the gate | 24 checks, run at once; 80 s on this host at `aaddbf3` | `tools/check/main.go`; prior session |
| mutation rows | 2,161 at `2225272` | `tools/repo/mutations.json` |
| CI | 20 jobs, 3 of them required; a `wsl-toolkit` push 752 to 780 s, its 12 shards at most 736 s | `gh run view` on the last five runs |
| the pre-push proof | ShellCheck, the go job and the added rows in containers, one at a time | `.githooks/pre-push` |
| the acceptance suite | 104 cases quick, 111 full; the full suite 998 s with the installed 9.0.1 on a fresh instance | `acceptance.ps1`; the last run |
| the last release | `wsl-toolkit-v9.0.1`, 22 assets, 19 release jobs green on a second attempt | `gh release view`, `gh run view` |
| this host | Windows 11 Pro 26300, PowerShell 7.7.1, Go 1.27.0, git 2.55.0, ShellCheck 0.11.0, PSScriptAnalyzer 1.25.0, node 26.7.0, uv 0.12.0 | `scripts/doctor/doctor.ps1` |

### This host's state

| | what is there, and how to undo it |
| --- | --- |
| the tools | `%USERPROFILE%\bin\wsl-toolkit.exe` 9.0.1, `text-tool.exe`, `cc_profile.{ps1,cmd}`, `ag_profile.{ps1,cmd}`, `gc_profile{,.ps1,.cmd}`, `cg_profile.{ps1,cmd}`, `dot_bridge{,.ps1,.cmd}`, and `dot_executor{,.ps1,.cmd}` |
| distributions | `podman-machine-default`, stopped and WSL's default, its engine empty and its disk sparse. `wsl-toolkit-jobs`, the default base, with no grant, no job and no session |
| WSL's memory | `.wslconfig` caps the VM at `memory=16GB` and `swap=8GB`, with `autoMemoryReclaim=gradual` |
| the podman connection | `podman-machine-default`, the rootless one, is the default again |
| the skills | the installed skills match `main` plus the user `dot-bridge` skill linked across default skills folders |
| herdr in the default base | one workspace, `work`, in the account's home |
| scratch under `.tmp` | `check.exe`, `repo.exe`, `repo-pre-push.exe` and `consumer-wsl-toolkit.exe`, which the gate and the hooks rebuild; `go-tmp`; `bsd67-driver` |
| git | `main` alone, and one worktree, this checkout |
| StormWatch | the task `StormWatch` runs `C:\Program Files\StormWatch\stormwatch.ps1 run` at logon. `stormwatch.ps1 uninstall` removes the task; the folder stays |

## This session

- ⭐ **`scripts/dot_bridge/` Plane 3 local executor recorder & guardrails (`exec_*.py`)**: loopback WebSocket recorder between stock `codex exec-server forward` and `codex exec-server --listen` with CSWSH `Origin` 403 rejection, JSON-RPC batch/binary policy filtering, explicit read-only `fs/*` allowlist (`--read-only-fs`), `--deny-cmd-regex`, `dot_bridge exec {wrap,proxy,watch,agents,activity,output,kill}`, `dot_executor` shims, and 4 `dot_exec_*` MCP tools (`dot_exec_kill` destructive-gated).
- ⭐ **Dynamic defaults, `evo13` merge, and cross-repo hardening**: dynamic highest-available context window default (`--context-window default` opt-out) and `effort="medium"`, HTTP/2 (`h2`), dynamic Desktop (`26.1209.5187.0`)/CLI version and IANA timezone (`Asia/Kathmandu`) detection, `dot_delegate_wait_any` (38 core MCP tools + gated `dot_supervise`), 300 s proactive refresh skew, terminal-vs-transient OAuth handling, PEM/credential redaction, uniform OpenAI error envelopes, and SSE keep-alive cancellation.
- ⭐ **`scripts/cg_profile/` expiry & collision diagnostics**: `show`/`doctor` report `plan_active_until`, warn on `<= 7d` expiry, detect `chatgpt_account_id` collisions vs shared workspaces without echoing raw UUIDs, and pass 73 cases (68 offline + 5 live).
- **Verified, filed future TODOs, re-installed, and updated skill**: 417 `dot_bridge` pytest + ruff clean, 73-case `cg_profile` suite, Security/Deep/Live sign-offs, full 24/24 repo gate green, open follow-ups `TOOL-49`/`TOOL-50`/`TOOL-51` recorded, `~/bin` shims refreshed, and `dot-bridge` skill updated.

## In progress

None. `TOOL-48` is closed on `main`. Open entries (`TOOL-49`, `TOOL-50`, `TOOL-51`, and `HOST-*`) wait on the order below.

## The work order, set by the operator on 2026-12-01

The operator asked for the machines this session and left the agent environment for a
later one.

1. **The hosts**: `HOST-01`. **Closed:** five hosts provisioned, rebooted and checked.
2. **The agent environment, in a later session**: `HOST-05`, then `HOST-06`, which
   needs its env file, then `HOST-02`.
3. **The data disk**: `HOST-04`.
4. **More package managers**: `HOST-08` decides the seam, then `HOST-03`.
5. **The benchmark**: `HOST-07`.
6. **Throwaway machines**: `HOST-09`. **Closed:** Incus on all five hosts, Docker inside.
7. **The operator's rulings, then the work**: `HOST-10` and `HOST-11`. **Closed:** both
   ruled and built.
8. **A PVM host kernel**: `HOST-13`.
9. **What the measurements left open**: `HOST-12`, then `HOST-14`.
10. **StormWatch, asked on 2026-12-05**: `TOOL-42`. **Closed:** script, suite, README and
    skill, installed on the operator's PC.
11. **gc_profile, asked on 2026-12-10**: `TOOL-43`. **Closed:** moved with its history, its fixes
    and features driven on runtimes of both accounts, every runtime released.
12. **gc_profile on GPU and TPU runtimes, from issues 48, 49 and 50, recorded on 2026-12-11**: `TOOL-44`. **Closed:** `up --gpu/--tpu`, the
    capacity rule and the reconciliation, driven on runtimes of both accounts.
13. **cg_profile for ChatGPT/Codex desktop, asked on 2026-12-13**: `TOOL-45`. **Closed:** script,
    71-case / 60-mutation suite with hidden-desktop `-Live` isolation, README, deep/security reviews,
    installed into `~/bin`.
14. **dot_bridge and cg_profile default identity, asked on 2026-12-13**: `TOOL-46`. **Closed:**
    `cg_profile default` `web\Codex` fix (72/72 cases, 66/66 mutations proved), `scripts/dot_bridge/`
    multi-profile Dots and `aeon_child` bridge (42/42 pytest, live-verified across both profiles),
    installed into `~/bin` with MCP wiring.
15. **dot_bridge Phase 3 multi-project sessions, quota failover and analytics, asked on 2026-12-13**: `TOOL-47`. **Closed:**
    persistent isolated project sessions (`sessions.py`), merged model context windows, quota
    preflight/failover, zero-PII analytics ledger (`analytics.py`), 33 MCP tools, 51/51 offline
    pytest, 5/5 live verification across both profiles, re-installed into `~/bin`.
16. **dot_bridge Phase 4B local executor recorder, dynamic defaults, and cg_profile expiry/collision checks, asked on 2026-12-13**: `TOOL-48`. **Closed:**
    Plane 3 `exec` proxy/recorder + `dot_executor`, dynamic max-context and `effort="medium"`
    defaults, HTTP/2 + OAuth/HTTP/redaction hardening, 38 core MCP tools + gated `dot_supervise`,
    417 pytest + 73 `cg_profile` cases, re-installed into `~/bin`, `dot-bridge` skill updated.
17. **Future dot_bridge and gate hardening follow-ups**: `TOOL-49` (mutation plants and contract
    fixtures), `TOOL-50` (persistent broker rest windows, retry-budget damping, `/v1/messages`, and
    `/healthz?deep=1`), and `TOOL-51` (`secrets.go` credential-shape sync and pin-expiry check).

## Open questions for the operator

1. `HOST-08`: should `host.sh` install its tools through `bootstrap.sh`'s table? The
   entry recommends doing it once `HOST-03` needs more than apt.
2. One provider's own firewall drops inbound 8022. Only its control panel can open it;
   until then that host keeps port 22.
3. `HOST-13`: run a PVM host kernel of our own, to get VMs on the three hosts without
   nested virtualisation? It costs about 10 to 15 person-days once and 6 to 10 hours a
   month, and PVM's guest-entry buffer clearing is unconfirmed.
