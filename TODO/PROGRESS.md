# PROGRESS.md

On the operator's PC, read `.tmp/t57/HANDOFF.md` first: it holds the exact rollout, the gateway ports to
avoid, the worker runner and the release procedure. This file is the public work order.
[INDEX.md](INDEX.md) lists the work. [RULES.md](RULES.md) holds standing rules.
Use [tooling.md](tooling.md) for acceptance commands and results. Paths start at the repository root.

## State

```text
session started 2026-12-17 UTC
baseline        dot-bridge-v0.1.7 (published), 0.1.8 assembled on main
head            705be71 plus uncommitted patch
entries         total 342  open 23  blocked 0  done 319
this session    TOOL-95 usage attribution and TOOL-96 release integration
```

## Baseline

| Check | Result | Evidence |
| --- | --- | --- |
| Published release | 0.1.7, tag at 36ce790 | TOOL-93 |
| Installed 0.1.7 scoring | MEASURED 2026-12-17, Opus 8/10, Codex CLI 6/10, operator desktop 6/10 | QA17, QA16 and QA9 findings in `.tmp/t57/fix32/` |
| 0.1.8 checkout | Docs coverage 100%. Eight agent tools, maxima 8,171 bytes stdio and 8,189 HTTP | TOOL-96 and `.tmp/t57/fix32/INT18-result.md` |
| Focused integration | 5,444 passed, 5 failed and 12 skipped after reruns. Remote TLS setup fails its positive control on both revisions | INT18 shard and base-comparison logs |
| Usage replay | MEASURED locally 2026-12-17, 2,435,950,141 tokens attributed across homes, total unchanged | TOOL-95 |

## This session

TOOL-95 and TOOL-96 are done. The patch includes worker delivery (#143), setup and gateway activity (#142 findings 2 to 6), outage retries and proof-checked recovery. The orchestrator handles publication and rollout from `.tmp/t57/release/v018/`.

## In progress

Resolve the baseline TLS certificate failure before publishing. Independent scoring and the live seven-minute outage drill require a published, installed 0.1.8 and a disposable gateway. Preserve all relay, command and checkpoint paths when proving recovery.

## The work order

1. **Rescore 0.1.8 (`TOOL-87`).** Verify the published install (`TOOL-81`), profile, roots, model, effort, credits and route. Run Opus, Codex CLI and the operator desktop independently. Record all three scores and check the QA16 silent byte-change case. Target at least 9/10 for each. Run the disposable outage drill with correlated receipts and same-thread resume. Verify #142 findings 2 to 6 and #143 on the installed tag before reporting closure.
2. **Prepare 0.1.9.** Carry forward the open R1, G2b and G2c rows, including cross-home ownership, lost operation receipts, process identity and ambiguous room delivery. Add the update command and per-profile autostart.
3. **Continue the 0.2.0 slices on `dot-bridge-020` (`TOOL-94`).** Follow the approved design, backlog rule 0 and section H, and the consented MCP pool decision. Prove independent route loss and L1 to L9. Keep unattended writes off.
4. **Verify the earlier reporter backlog.** MEASURED 2026-12-17,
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

## Open questions for the operator

None for this sequence.
