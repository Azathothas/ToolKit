# PROGRESS.md

The record: the state, the measured baseline, what this session did, what is in
progress, the work order and the open questions. ⛔ **Rewritten every session; it
carries no history**, and the record check refuses a section the model does not
have. [INDEX.md](INDEX.md) lists the entries, [RULES.md](RULES.md) holds the
standing rules and the rulings in force, and history is in git, the entries and
`docs/HISTORY/`.

## State

```text
session started 2026-12-15T12:28:07Z (Windows probe)
baseline        integrated bridge and profile references, all 25 checks passed
head            working tree on main
entries         total 335  open 21  blocked 0  done 314
this session    Reconciled the round 17 review fixes for release dot-bridge-v0.1.0
```

## Baseline

The Windows probe and local gate cover the working tree. The suite results come from
[the tooling record](tooling.md). Other rows retain earlier measurements.

| what | value | read from |
| --- | --- | --- |
| the gate | 25/25 passed, no skips | `pwsh -NoProfile -File scripts/common/check-gate.ps1` |
| `dot_bridge` pytest | 2,741 passed and 16 skipped on each of three consecutive runs | `TOOL-79`, Windows integration |
| Pester | 37/37 passed | `TOOL-79`, profile checks |
| profile suite | 79 passed, 5 live cases skipped | Earlier run of `pwsh -NoProfile -File scripts/cg_profile/tests/cg_profile.tests.ps1` |
| ShellCheck | 0.9.0 and 0.11.0 each passed 67 tracked scripts | `TOOL-79`, `-s sh` |
| manuals and skills | 100% coverage of 94 commands, 211 options, 54 tools, 70 variants and 25 routes. 632 examples. | `TOOL-79`, `dot_bridge.docs --check` |
| mutation rows | 2,161 at `2225272` | `tools/repo/mutations.json` |
| CI | 20 jobs, 3 of them required; a `wsl-toolkit` push 752 to 780 s, its 12 shards at most 736 s | `gh run view` on the last five runs |
| the pre-push proof | ShellCheck, the go job and the added rows in containers, one at a time | `.githooks/pre-push` |
| the acceptance suite | 104 cases quick, 111 full; the full suite 998 s with the installed 9.0.1 on a fresh instance | `acceptance.ps1`; the last run |
| the last release | `wsl-toolkit-v9.0.1`, 22 assets, 19 release jobs green on a second attempt | `gh release view`, `gh run view` |
| this host | Windows 11 Pro 26300, PowerShell 7.7.1, Go 1.27.0, git 2.55.0, ShellCheck 0.11.0, PSScriptAnalyzer 1.25.0, node 26.7.0, uv 0.12.0 | `scripts/doctor/doctor.ps1` |

### This host's state

The inventory below comes from prior checks. The record pass did not change live profiles.

| | what is there, and how to undo it |
| --- | --- |
| the tools | `%USERPROFILE%\bin\wsl-toolkit.exe` 9.0.1, `text-tool.exe`, `cc_profile.{ps1,cmd}`, `ag_profile.{ps1,cmd}`, `gc_profile{,.ps1,.cmd}`, `cg_profile.{ps1,cmd}`, `dot_bridge{,.ps1,.cmd}`, and `dot_executor{,.ps1,.cmd}` |
| distributions | `podman-machine-default`, stopped and WSL's default, its engine empty and its disk sparse. `wsl-toolkit-jobs`, the default base, with no grant, no job and no session |
| WSL's memory | `.wslconfig` caps the VM at `memory=16GB` and `swap=8GB`, with `autoMemoryReclaim=gradual` |
| the podman connection | `podman-machine-default`, the rootless one, is the default again |
| the skills | Check the installed skills, guidance and running server before live acceptance. Restore the copies set aside for the blind trial. |
| the provider | One profile used command authentication. A second kept its built-in provider and used the packaged MCP launcher in a snapshot trial. Verify each with `cg_profile backend NAME status`. |
| herdr in the default base | one workspace, `work`, in the account's home |
| scratch under `.tmp` | `check.exe`, `repo.exe`, `repo-pre-push.exe` and `consumer-wsl-toolkit.exe`, which the gate and the hooks rebuild; `go-tmp`; `bsd67-driver` |
| git | `main` alone, and one worktree, this checkout |
| StormWatch | the task `StormWatch` runs `C:\Program Files\StormWatch\stormwatch.ps1 run` at logon. `stormwatch.ps1 uninstall` removes the task; the folder stays |

## This session

- Reconciled the six round 17 reviews and the seven fix packages for release `dot-bridge-v0.1.0`.
  The four critical findings (`G1`, `R1`, `A01`, `T1`) and the stranded-submission 409 have red-first tests.
- Corrected the bridge manual for the HTTPS relay over SSH and the Messages route. Added the third release train to `docs/AGENTS.md`.
- Closed `TOOL-83`. Ran the full suite, lint, Pester, generated documentation, ShellCheck and the gate.

## In progress

- The public tag has no clean installation proof (`TOOL-81`). The orchestrator closes it after that check.
- Proxy helpers and configuration reporting are fixed offline. Live SSH and named configuration checks remain (`TOOL-84`, `TOOL-85`).
  Existing remote MCP installations must prepare, transfer and set up again for the HTTPS relay.
- The keeper remains a prototype (`TOOL-86`). The third blind trial needs the reviewed build (`TOOL-87`).
- Worker refusals and daily notices do not establish a Dot balance, a worker cap or an exact reset.
- Live checks still need two observers, ownership transfer, all three clients and visible Desktop controls.
  Keep experimental passthrough off. The earlier slot timing failure has no confirmed cause.

## The work order

1. **Recovery and worker interaction.** **Closed:** `TOOL-67`, `TOOL-68` and `TOOL-82`.
2. **Media and clients.** **Closed:** `TOOL-69`, `TOOL-70`, `TOOL-71`, `TOOL-72` and `TOOL-73`.
3. **Routing, integration and cloud.** **Closed:** `TOOL-74`, `TOOL-75`, `TOOL-76`, `TOOL-77`, `TOOL-78`, `TOOL-79` and `TOOL-80`.
4. **Independent review.** **Closed:** `TOOL-83`. Six reviews, 60 dispositions and seven fix packages in round 17.
5. **Cloud access.** Fix SSH settings in `TOOL-84`. Verify the named configuration under `TOOL-85` at rollout.
6. **Release and rollout.** **Closed:** `TOOL-81`. The public tag installed cleanly in an empty container; gateways and skills were refreshed.
7. **Blind trial.** Run `TOOL-87` with the built-in provider. Restore guidance and check the installed copies.
8. **Live acceptance.** Finish observer, recovery, joint-host and Desktop checks in `TOOL-54`, `TOOL-55`, `TOOL-56` and `TOOL-58`.
9. **Managed VM.** Package the keeper and verify loss recovery in `TOOL-86`.
10. **Other bridge checks.** Keep `TOOL-49` and `TOOL-51`. `TOOL-50` retains rest windows, retry budgets and deep health.
11. **Host environment.** Continue `HOST-05`, then `HOST-06` and `HOST-02`. The data disk is `HOST-04`.
12. **Package managers and benchmark.** Decide `HOST-08` before `HOST-03`. Then measure `HOST-07`.
13. **Kernel and measurements.** Continue `HOST-13`, `HOST-12` and `HOST-14`.

## Open questions for the operator

1. `HOST-08`: should `host.sh` install its tools through `bootstrap.sh`'s table? The
   entry recommends doing it once `HOST-03` needs more than apt.
2. One provider's own firewall drops inbound 8022. Only its control panel can open it;
   until then that host keeps port 22.
3. `HOST-13`: run a PVM host kernel of our own, to get VMs on the three hosts without
   nested virtualisation? It costs about 10 to 15 person-days once and 6 to 10 hours a
   month, and PVM's guest-entry buffer clearing is unconfirmed.
