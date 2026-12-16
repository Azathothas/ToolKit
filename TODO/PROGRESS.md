# PROGRESS.md

The record: the state, the measured baseline, what this session did, what is in
progress, the work order and the open questions. ⛔ **Rewritten every session; it
carries no history**, and the record check refuses a section the model does not
have. [INDEX.md](INDEX.md) lists the entries, [RULES.md](RULES.md) holds the
standing rules and the rulings in force, and history is in git, the entries and
`docs/HISTORY/`.

## State

```text
session started 2026-12-16T10:07:57Z (Windows baseline)
baseline        dot-bridge-v0.1.5, 25 gate checks passed, 100% reference coverage
head            main at f531866 (dot-bridge-v0.1.5), documentation edits in the working tree
entries         total 337  open 23  blocked 0  done 314
this session    Updated the manuals, skills and work record for the published bridge
```

## Baseline

The Windows probe and gate cover this checkout. The documentation checks cover the current edits.
Older suite and host measurements retain their original scope. No live QA has run on 0.1.5.

| what | value | read from |
| --- | --- | --- |
| the gate | 25/25 passed, no skips | `pwsh -NoProfile -File scripts/common/check-gate.ps1` |
| bridge release | Six tags from `dot-bridge-v0.1.0` through `dot-bridge-v0.1.5`. HEAD matches the last tag. | `git tag --list 'dot-bridge-v*'` and `git describe --tags --exact-match` |
| bridge documentation | 52 tests passed. Ruff lint and format checks passed. | `tests/test_docs.py` and `tests/test_doc_facts.py` |
| last recorded full bridge runs | 3,030 passed and 16 skipped twice before 0.1.0 | `TOOL-83` |
| last blind QA | 0.1.4 rubric rounds scored 10.0 and 9.8. The operator scored owner loss 6/10. | `TOOL-87` |
| Pester | 37/37 passed | `TOOL-79`, profile checks |
| profile suite | 79 passed, 5 live cases skipped | Earlier run of `pwsh -NoProfile -File scripts/cg_profile/tests/cg_profile.tests.ps1` |
| ShellCheck | 0.9.0 and 0.11.0 each passed 67 tracked scripts | `TOOL-79`, `-s sh` |
| manuals and skills | 100% coverage. 107 commands, 221 options, 25 profile verbs, 54 tools, 70 variants and 25 routes. 159 inputs, 209 files, 213 codes and 762 examples. | `dot_bridge.docs --check` |
| mutation rows | 2,161 at `2225272` | `tools/repo/mutations.json` |
| CI | 20 jobs, 3 of them required; a `wsl-toolkit` push 752 to 780 s, its 12 shards at most 736 s | `gh run view` on the last five runs |
| the pre-push proof | ShellCheck, the go job and the added rows in containers, one at a time | `.githooks/pre-push` |
| the acceptance suite | 104 cases quick, 111 full; the full suite 998 s with the installed 9.0.1 on a fresh instance | `acceptance.ps1`; the last run |
| last WSL release | `wsl-toolkit-v9.0.1`, 22 assets, 19 release jobs green on a second attempt | `gh release view`, `gh run view` |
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

- Checked the published tag against HEAD. Updated the bridge and Windows profile manuals through their sources.
- Corrected installation, recovery, delivery claims, queue limits, timeout guidance, cloud slots and tailnet credentials.
- Updated the worker instructions and release guidance. Regenerated the client skills. Reviewed every open tooling entry.
- Reopened `TOOL-81` for outstanding public installs and `TOOL-91` for its required release trials. No entry closed in this pass.

## In progress

- 0.1.5 ships owner-loss recovery, delivery claims, orphan release, gateway reconciliation and opt-in headless Local Work.
  `TOOL-91` tracks acceptance. `TOOL-87` holds the trial scores.
- Issues 51 to 53, 55 to 62 and 64 to 68 closed with evidence.
  The release fixes 54, 63 and 69. They await verification and closure. Issue 70 concerns `host.sh`.
- The manual Linux executor ran a command. Only fakes cover `dot_bridge computer`.
  Live acceptance needs Bubblewrap, user namespaces and user sign-in.
- The VPS was unreachable. Clean public installs remain unverified from 0.1.2 onward.
  The earlier public proof covers 0.1.0. Keep the fresh-clone check separate.
- The proxy helper and configuration checks have offline coverage. The named snapshot needs the updated worker files.
  A base image cannot prove the named configuration. Keep experimental passthrough off.
- Dot refusals establish no balance, exact reset or account-wide worker cap. The earlier slot timing failure remains unexplained.

## The work order

1. **Blind QA first.** Run both rubric tracks and the operator's active-crash trial on 0.1.5 for `TOOL-87` and `TOOL-91`.
   Check recovery, claims, orphan release and replay. Record each score. Require at least 9/10 on every track.
2. **Issue verification.** Under `TOOL-91`, verify pending setup cleanup (54), Windows executable checks (63) and lost draft replies (69).
   Close each issue only with evidence.
3. **Linux acceptance.** Exercise the opt-in `computer` commands and confirm desktop continuity under `TOOL-58`.
4. **Public installs.** Verify 0.1.5 in a clean container first. Complete the other missing tags under `TOOL-81`.
5. **Cloud rollout.** Refresh and verify the named snapshot under `TOOL-85`. Repeat live SSH and offline checks under `TOOL-84`.
6. **Live clients.** Finish observer and project checks in `TOOL-54`. Verify two-host recovery in `TOOL-55`.
   Finish joint-host and Desktop acceptance in `TOOL-56` and `TOOL-58`.
7. **Managed VM.** Package the keeper and prove loss recovery under `TOOL-86`.
8. **Other checks.** Prove offline fixtures and guard mutations in `TOOL-49`.
   Finish rest windows, fanout retry budgets and deep health in `TOOL-50`. Check credential patterns and pin expiry in `TOOL-51`.
9. **Deferred work.** Keep D9 with `TOOL-55` and `TOOL-86`. It covers combined recovery, durable jobs, payload checks and project transfers.
   Keep wrapper ranks 3 and 6 deferred. They cover recent room evidence and minimal policy context.
10. **Host environment.** Continue `HOST-05`, then `HOST-06` and `HOST-02`. The data disk is `HOST-04`.
11. **Package managers and benchmark.** Decide `HOST-08` before `HOST-03`. Then measure `HOST-07`.
12. **Kernel and measurements.** Continue `HOST-13`, `HOST-12` and `HOST-14`.
13. **Recovery and worker interaction.** **Closed:** `TOOL-67`, `TOOL-68` and `TOOL-82`.
14. **Media and clients.** **Closed:** `TOOL-69`, `TOOL-70`, `TOOL-71`, `TOOL-72` and `TOOL-73`.
15. **Routing, integration and cloud.** **Closed:** `TOOL-74`, `TOOL-75`, `TOOL-76`, `TOOL-77`, `TOOL-78`, `TOOL-79` and `TOOL-80`.
16. **Integrated review.** **Closed:** `TOOL-83`. Six reviews produced 60 dispositions and seven fix packages.
17. **Release fixes.** **Closed:** `TOOL-88`, `TOOL-89` and `TOOL-90` shipped in 0.1.2, 0.1.3 and 0.1.4 respectively.
   Each release received three trial scores.

## Open questions for the operator

1. `HOST-08`: should `host.sh` install its tools through `bootstrap.sh`'s table? The
   entry recommends doing it once `HOST-03` needs more than apt.
2. One provider's own firewall drops inbound 8022. Only its control panel can open it;
   until then that host keeps port 22.
3. `HOST-13`: run a PVM host kernel of our own, to get VMs on the three hosts without
   nested virtualisation? It costs about 10 to 15 person-days once and 6 to 10 hours a
   month, and PVM's guest-entry buffer clearing is unconfirmed.
