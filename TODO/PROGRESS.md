# PROGRESS.md

On the operator's PC, read `.tmp/t57/HANDOFF.md` first: it holds the exact rollout, the gateway ports to
avoid, the worker runner and the release procedure. This file is the public work order.
[INDEX.md](INDEX.md) lists the work. [RULES.md](RULES.md) holds standing rules.
Use [tooling.md](tooling.md) for acceptance commands and results. Paths start at the repository root.

## State

```text
session started 2026-12-17 UTC
baseline        dot-bridge-v0.1.8 (published), 0.1.9 assembled on main
head            5b0086b plus uncommitted patch
entries         total 343  open 23  blocked 0  done 320
this session    TOOL-97 scorer findings and release integration
```

## Baseline

| Check | Result | Evidence |
| --- | --- | --- |
| Released baseline | 0.1.8 at 5b0086b | Local tag and main checkout |
| Installed 0.1.8 scoring | MEASURED 2026-12-17, Codex CLI 6/10, Claude Code Opus 8.7/10, operator desktop 6/10 | QA18, QA19 and Polaris round 10 scorer reports |
| 0.1.9 checkout | MEASURED locally 2026-12-17, docs coverage 100%, eight agent tools, maximum 8,171 bytes stdio and 8,189 bytes HTTP | TOOL-97 and `.tmp/t57/fix33/INT19-result.md` |
| Focused integration | MEASURED locally 2026-12-17, 136 files, 3,543 passed after reruns and 6 POSIX-only skips | INT19 shard and rerun logs |

## This session

TOOL-97 integrates delivery and close, account-specific model observations,
retained attachment copies, recovery and member-specific batch advice. The
release recipe is under `.tmp/t57/release/v019/`.

## In progress

The orchestrator owns publication and rollout. MEASURED 2026-12-17, the GitHub lookup of issue #142 returned `open`.

## The work order

1. **Rescore installed 0.1.9 (`TOOL-87`).** Verify the tagged install, then run Codex CLI, Claude Code Opus and the operator desktop independently. Recheck the three 0.1.8 scorers' findings and record each score. Target at least 9/10 from each.
2. **Prepare 0.1.10.** Address the CLI audit findings for models and compute, the one-command machine design, the remaining R1 rows, the update command and per-profile gateway autostart.
3. **Continue the 0.2.0 slices on `dot-bridge-020` (`TOOL-94`).** Follow the approved design, backlog rule 0 and section H. Prove independent route loss and L1 to L9. Preserve every relay, command channel and checkpoint path.

## Open questions for the operator

None for this sequence.
