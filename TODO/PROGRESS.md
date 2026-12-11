# PROGRESS.md

The record: the state, the measured baseline, what this session did, what is in
progress, the work order and the open questions. ⛔ **Rewritten every session; it
carries no history**, and the record check refuses a section the model does not
have. [INDEX.md](INDEX.md) lists the entries, [RULES.md](RULES.md) holds the
standing rules and the rulings in force, and history is in git, the entries and
`docs/HISTORY/`.

## State

```text
session started 2026-12-11T08:50:00Z; it ends on TOOL-44, gc_profile, for the operator
baseline        e185030, the gate not run whole (focused checks and the gc_profile suite, then push)
head            this commit on branch ra-gc-accel: GPU and TPU runtimes in gc_profile, TOOL-44 done
entries         total 290  open 10  blocked 0  done 280 (with HOST-20, merged from ra-tailscale-ws)
this session    one ask: GPU and TPU runtimes in gc_profile up, issues #48, #49 and #50
```

## Baseline

Measured on this host unless a row says read.

| what | value | read from |
| --- | --- | --- |
| the gate | 24 checks, run at once; about 145 s a run on an idle host | `tools/check/main.go`; the last four pushes |
| mutation rows | 2,161 at `2225272` | `tools/repo/mutations.json` |
| CI | 20 jobs, 3 of them required; a `wsl-toolkit` push 752 to 780 s, its 12 shards at most 736 s | `gh run view` on the last five runs |
| the pre-push proof | ShellCheck, the go job and the added rows in containers, one at a time: 183 rows in about 9 minutes, one row in 147 s, none in 104 s. 106 of the 183 rows needed no compile | the last five pushes |
| the acceptance suite | 104 cases quick, 111 full; the full suite 998 s with the installed 9.0.1 on a fresh instance | `acceptance.ps1`; the last run |
| the last release | `wsl-toolkit-v9.0.1`, 22 assets, 19 release jobs green on a second attempt | `gh release view`, `gh run view` |
| this host | Windows 11 Pro 26300, PowerShell 7.6.8, WSL 3.0.3.0, git 2.55.0, Go 1.27.0 | the doctor |

### This host's state

| | what is there, and how to undo it |
| --- | --- |
| the tools | `%USERPROFILE%\bin\wsl-toolkit.exe` 9.0.1, from `selfupdate`, and `text-tool.exe` from the same release, each digest checked against `SHA256SUMS`. No previous copy is kept |
| distributions | `podman-machine-default`, stopped and WSL's default, its engine empty and its disk sparse. `wsl-toolkit-jobs`, the default base, with no grant, no job and no session; its disk sparse, the proof's cache and images removed after the last push. No scratch instance is registered |
| WSL's memory | `.wslconfig` caps the VM at `memory=16GB` and `swap=8GB`, with `autoMemoryReclaim=gradual`. The operator approved the cap after the VM reached 19.5 GB |
| the podman connection | `podman-machine-default`, the rootless one, is the default again |
| the package's copy of the state directory | absent. A Bash shell this desktop app starts recreates it when it runs the tool, `WSL-118` |
| the skills | the three the skills manager installed match `main`, and so does this host's profile copy of `wsl-toolkit` |
| herdr in the default base | one workspace, `work`, in the account's home. The muse-code guide's workspace in the demo grant is closed, and the grant revoked |
| scratch under `.tmp` | `check.exe`, `repo.exe`, `repo-pre-push.exe` and `consumer-wsl-toolkit.exe`, which the gate and the hooks rebuild; the empty `go-tmp`; `bsd67-driver`, kept by `WSL-67` |
| git | `main` alone, and one worktree, this checkout |
| StormWatch | the task `StormWatch` runs `C:\Program Files\StormWatch\stormwatch.ps1 run` at logon. `stormwatch.ps1 uninstall` removes the task; the folder stays |

## This session

- ⭐ **`up --gpu LIST | --tpu LIST`**: GPU and TPU runtimes with the CPU runtime's JSON, keep-alive,
  Drive token, labels, failover and ledger; a list is tried in order, then the next profile (#50).
- ⭐ **A capacity refusal is not a throttle**: a 503 on an accelerator is `accelerator_unavailable`,
  backs that accelerator off for 5 minutes and leaves the account's cooldown alone (#48).
- **A slow allocation is reconciled**: a 600 s POST, never repeated, and an assign in doubt for 30
  minutes; a pass-through `colab new` that timed out is found in the listing by `ps` (#49).
- **`cuPerHour`** measured on the meter at the assign; `ps`, `cost` and `shapes` carry it.
- Driven on both accounts; every runtime released and verified gone.

## In progress

None. `TOOL-44` is closed; the branch `ra-gc-accel` waits to be merged. The open entries wait on the order below.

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

## Open questions for the operator

1. `HOST-08`: should `host.sh` install its tools through `bootstrap.sh`'s table? The
   entry recommends doing it once `HOST-03` needs more than apt.
2. One provider's own firewall drops inbound 8022. Only its control panel can open it;
   until then that host keeps port 22.
3. `HOST-13`: run a PVM host kernel of our own, to get VMs on the three hosts without
   nested virtualisation? It costs about 10 to 15 person-days once and 6 to 10 hours a
   month, and PVM's guest-entry buffer clearing is unconfirmed.
