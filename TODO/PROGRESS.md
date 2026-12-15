# PROGRESS.md

The record: the state, the measured baseline, what this session did, what is in
progress, the work order and the open questions. ⛔ **Rewritten every session; it
carries no history**, and the record check refuses a section the model does not
have. [INDEX.md](INDEX.md) lists the entries, [RULES.md](RULES.md) holds the
standing rules and the rulings in force, and history is in git, the entries and
`docs/HISTORY/`.

## State

```text
session started 2026-12-15T07:09:19Z (Windows probe)
baseline        local bridge and profile changes, all 25 checks passed
head            working tree on main
entries         total 327  open 32  blocked 0  done 295
this session    Reconciled the worker, package, documentation and wave 1 record
```

## Baseline

The Windows probe and local gate cover the working tree. The suite results come from
[the tooling record](tooling.md). Other rows retain earlier measurements.

| what | value | read from |
| --- | --- | --- |
| the gate | 25/25 passed, no skips | `pwsh -NoProfile -File scripts/common/check-gate.ps1` |
| `dot_bridge` pytest | 2,215 passed and 16 skipped on each of three consecutive runs | `TOOL-66`, Windows reconciliation |
| Pester | 37/37 passed | `TOOL-65`, Pester 4.10.1 |
| profile suite | 79 passed, 5 live cases skipped | `pwsh -NoProfile -File scripts/cg_profile/tests/cg_profile.tests.ps1` |
| manuals and skills | 100% of the declared inventory, 587 examples | `TOOL-60`, `dot_bridge.docs --check` |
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

- Recorded the self-contained package, generated references, concurrent calls and idle drain.
- Checked remote authentication, privacy defaults, profile previews, alias selection, refresh and usage against the tests.
- Matched the 54 findings to the reconciliation results. Updated the independent trials and filed the remaining work.

## In progress

- `TOOL-55` records an intermittent slot-release failure. The same 111 focused cases passed on rerun.
- `TOOL-58` records the fresh-copy and blind client trials. Cloud staging failed in the blind trial.
  Keep experimental passthrough off. Verify the visible Desktop controls on the current build.
- The Dot limit study found no verified balance or exact reset. Keep worker refusals separate from other credit windows.
- The public tag, clean installation and final rollout remain open.

## The work order

1. **Worker integration.** **Closed:** `TOOL-52`, `TOOL-53` and `TOOL-57`.
2. **Package, documentation and hardening.** **Closed:** `TOOL-59`, `TOOL-60`, `TOOL-61`, `TOOL-62`, `TOOL-63`, `TOOL-64`, `TOOL-65` and `TOOL-66`.
3. **Resilience and worker interaction.** Start `TOOL-67` and `TOOL-68`. Check recovery with `TOOL-55`.
4. **Media foundations.** Start `TOOL-69`, `TOOL-73`, `TOOL-74`, `TOOL-75` and `TOOL-77` on independent paths.
5. **Room protocol and credential care.** Follow resilience with `TOOL-76` and `TOOL-78`.
6. **Media transport and integration.** Connect `TOOL-70`, `TOOL-71` and `TOOL-72`. Review and reconcile before `TOOL-79`.
7. **Cloud lifecycle.** Checkpoint before slot reuse in `TOOL-80`. Test both SSH clients.
8. **Release and rollout.** Verify the public tag in `TOOL-81`. Refresh cloud content, gateways and skills.
9. **Live acceptance.** Repeat observer, recovery, joint-host and Desktop checks under `TOOL-54`, `TOOL-55`, `TOOL-56` and `TOOL-58`.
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
