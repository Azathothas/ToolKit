# PROGRESS.md

On the operator's PC, read `.tmp/t57/HANDOFF.md` first: it holds the exact rollout, the gateway ports to
avoid, the worker runner and the release procedure. This file is the public work order.
[INDEX.md](INDEX.md) lists the work. [RULES.md](RULES.md) holds standing rules.
Use [tooling.md](tooling.md) for acceptance commands and results. Paths start at the repository root.

## State

```text
session started 2026-12-17T08:28:05Z
baseline        dot-bridge-v0.1.7
head            main; commits after the 36ce790 release change only docs and records (git log dot-bridge-v0.1.7..main)
entries         total 341  open 24  blocked 0  done 317
this session    Release record, issue verification list and approved local worker design
```

## Baseline

MEASURED 2026-12-17 UTC on the Windows operator PC unless dated separately.

| Check | Result | Evidence |
| --- | --- | --- |
| Release | Published 08:26:49Z, tag at `36ce790`, main ahead only by documentation and record commits (`36c964d` changed manuals, records, help and error texts), eight bridge tags through 0.1.7 | `git describe --tags --exact-match`, `git log -3`, `git tag -l 'dot-bridge-v*'`, `gh release view dot-bridge-v0.1.7 -R Azathothas/ToolKit` |
| Notes | Published body matches the rendered notes | `.tmp/t57/release/v017/RELEASE_NOTES.md` and `RELEASE_NOTES.rendered.md` |
| Bridge suite | 197 unique files, 5,448 passed, 26 skipped across successful shards. Group 0 rerun covers both failures in `final2.log` | `.tmp/t57/release/v017/suite/`, `g0-rerun.log`, `g1.log` and `g2.log`. See TOOL-93 |
| Release gate | 25/25 passed | `.tmp/t57/release/v017/gate-final.log` |
| Host | Windows 11 Pro 26300.10251, PowerShell 7.7.1, Go 1.27.0, git 2.55.0, Node 26.7.0, uv 0.12.0 | `pwsh -NoProfile -File scripts/doctor/doctor.ps1`, exit 0 |
| Installed tool | At 08:44Z `uv tool list` shows dot-bridge 0.1.6. Five dot_bridge processes. Loopback ports 18426 and 18450 listen | `Get-Process -Name dot_bridge` and `Get-NetTCPConnection -State Listen -LocalPort 18426,18450`. Verify each profile before use |
| Scoring | MEASURED 2026-12-16 UTC on 0.1.6, Codex 9.8, Opus 9.5, operator 7/10 | `.tmp/t57/release/qa14/REPORT.md`, `qa15/REPORT.md` and `.tmp/polaris-qa8/REPORT.md` |

## This session

- TOOL-91 and TOOL-93 are done. TOOL-87 owns release scoring and TOOL-58 owns live Linux CLI acceptance.
- TOOL-94 records the approved 0.2.0 design and its 32 slices. Implementation is open.
- The local gate command is `pwsh -NoProfile -File scripts/common/check-gate.ps1`.
  MEASURED 2026-12-17, initial Windows run 119.84 s, 24/25. See [SUMMARY.md](SUMMARY.md) for the final check.

## In progress

**Operator prerequisite.** Install the published package on this PC, configure the approved Business
pool, then update the cloud image of both homes. Follow `.tmp/t57/HANDOFF.md` sections 1 and 2 exactly:
its rollout script stops every running `dot_bridge` process (MCP servers, the gateways on 18426 and
18450) and both desktop profiles, installs the tag, runs `post-install` for the ajam home and
`cg_profile install` for polaris, starts the ajam gateway and relaunches both desktop profiles. It
continues after an error, so read its output. HANDOFF section 2 also gives the rollback to 0.1.6. Windows cannot replace
a tool that is in use, so a plain `gateway stop` is not enough. The pool commands then run once on the
idle ajam gateway (`.tmp/t57/fix29/M5-result.md`), followed by `cloudenv verify` and, where needed,
`cloudenv update` for each home. Confirm the two consented members and their state. The gateway selection covers gateway traffic.
MCP selection is a separate 0.2.0 deliverable. Preserve all existing channels and fallback paths.

## The work order

1. **Score published 0.1.7 first (`TOOL-87`).** The round awaits the next session by operator decision.
   Before the scorers, prove the clean-container install of 0.1.7 (`TOOL-81`):
   `sh .tmp/t57/release/verify-public-install.sh dot-bridge-v0.1.7` on the operator's new test host (its
   address is in the local `.tmp/t57/INDEX.md`; as user `ubuntu` the container engine may need sudo).
   Add each score as a 0.1.7 row to the score table in `TOOL-87`.
   Check the installed server, profile, credits, roots, route, fallback, model and effort. Keep the
   two blind rubric clients isolated. Collect each scorer's `LIVE-NOTES.md` and `REPORT.md`.
   - Codex CLI, `.tmp/t57/release/qa16/GUIDE.md`. Check the polaris test gateway on loopback 18450.
     Run `pwsh -NoProfile -File .tmp/t57/release/qa16/run-codex.ps1 -DryRun`, then repeat without `-DryRun`.
   - Claude Code with Opus, `.tmp/t57/release/qa17/GUIDE.md`. Set the brief's `RATER_DIR` to
     `(Resolve-Path .tmp/t57/release/qa17).Path`. Record the actual start time.
   - The operator's polaris app agent uses `.tmp/polaris-qa9/GUIDE.md` with installed guidance.
     Record each independent score, fix findings and repeat until **all three reach 9/10** on one release.
   - On this PC, `.tmp/t57/HANDOFF.md` section 3 has the exact steps the scorers need: restart
     `serve-polaris-fixers.ps1` on 18450 after the rollout, create the qa17 hook opt-out file, and run the
     additional CLI crash trial.
   - Beside the scorers, one subagent (`TOOL-95`) finds why `dot_bridge usage` puts most tokens in the "Not recorded"
     credit pool (operator, 2026-12-17). The operator's usage was almost all Dot, yet the report showed
     about 850M for Dot and 3.9B or more not recorded. Read the report code and the ledger first, then fix
     with tests. Evidence: `.tmp/t57/fix30/U1-result.md` and `.tmp/t57/HANDOFF.md` section 3, step 5.
2. **Verify and answer the external reporter.** MEASURED 2026-12-17,
   `gh issue list -R Azathothas/ToolKit --state open --limit 200`. Refresh the list and read each
   `gh issue view NUMBER -R Azathothas/ToolKit --comments`. Reproduce on published 0.1.7 using
   `.tmp/t57/issues/v016/` and `v017/`. Reply with version, steps, observed result and regression guard.
   Close only confirmed fixes. Leave partial cases open with the exact remaining symptom.
   Record each posted reply under a new marker folder `.tmp/t57/verify17/post/`; `verify16/post/` holds
   the markers of the 0.1.6 round and would hide the 0.1.7 replies. Per issue N keep `N.md` (the reply
   text), `N.url` (the posted comment), `N.verdict` (fixed, partial or open) and `N.done` (written last).
   Evidence paths below start at `.tmp/t57/`.
   - `fix26/L4-result.md`, 74 fork rank and timing, 78 visible pages, 81 member turn, 82 disk export,
     84 cost samples, 86 Messages validation logs, 87 optional client probe, 89 guidance opt-out,
     90 queue timing, 91 rejected-member retry. Cross-check 91 against `fix29/M3-result.md`.
   - `verify16/IV1-result.md` and the Windows cold-start fix in `release/v017/RELEASE_NOTES.md`,
     93 Fleet with CLI 0.178.0, 94 managed Claude setup, 95 one-shot Claude launcher.
     `fix26/L4-result.md` covers 96 aliases, 102 backup pruning and 108 version advisory.
   - `fix26/L4-result.md` and `verify16/IV2-result.md`, 110 stale lease recheck, 114 attachment reuse,
     126 Docker storage, 133 non-editable discard and 134 predecessor cleanup. Confirm actual storage
     and termination separately from diagnostics. Check publication and cleanup independently.
   - `fix27/M2-result.md`, 135 assignment isolation and targeted stop, 137 PDF refusal budgets.
     `fix27/M1-result.md`, 136 multi-file staging and 138 truncated follow-up.
     `fix29/M3-result.md`, 139 failed start, 140 staging deadline and 141 same-session reread.
   - Keep feature requests 116 to 125, 127, 130 and 131 separate (`verify16/IV2-result.md`).
3. **Build 0.2.0 (`TOOL-94`).** Follow `.tmp/t57/plan/DESIGN-0.2.0-local-workers.md` in slice order.
   Include `.tmp/t57/review22/BACKLOG-0.2.0.md` rule 0 and section H, operator decision 2026-12-17,
   plus `.tmp/t57/fix29/DET-result.md` change 5 for authorized MCP workers through the pool.
   Start with the delivery benchmark and read-only inspection. Prove route loss and L1 to L9.
   Keep unattended writes off. Other open work stays indexed in [INDEX.md](INDEX.md).

## Open questions for the operator

None for this sequence.
