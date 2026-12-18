# PROGRESS.md

On the operator's PC, read `.tmp/t57/HANDOFF.md` for rollout and gateway details.
[INDEX.md](INDEX.md) lists the entries. [RULES.md](RULES.md) holds standing rules.
[tooling.md](tooling.md) records acceptance commands and results.

## State

```text
session started 2026-12-17 UTC
baseline        dot-bridge-v0.1.14 (released), 0.1.15 assembled on main
head            4005c3e plus uncommitted patch
entries         total 349  open 23  blocked 0  done 326
this session    TOOL-103 installer under Windows PowerShell 5.1
```

## Baseline

| Check | Result | Evidence |
| --- | --- | --- |
| Released baseline | 0.1.14 at 4005c3e | Local tag and main checkout |
| Installed 0.1.13 scores | Codex CLI 9.9/10 | QA28 report |
| Installed 0.1.10 CLI audit | 7.8/10 | CLI round 2 report |
| 0.1.15 checkout | MEASURED locally on 2026-12-18, docs coverage 100%, maximum agents listing 8,022 bytes stdio and 8,040 bytes HTTP | TOOL-103 |

## This session

TOOL-103 fixes the 0.1.14 Windows installer under Windows PowerShell 5.1,
which blocked the first upgrade from 0.1.13 (issue #144).
The release recipe is in `.tmp/t57/release/v0115/`.

## In progress

The orchestrator owns the release commit, tag, publication and rollout.

## The work order

1. **Rescore installed 0.1.15 (`TOOL-87`).** Verify the installed tag, then run Codex CLI, Claude Code Opus and the operator desktop independently. Run the third model and compute CLI audit. Record all four scores and remaining findings. The scorer target is at least 9/10 each.
2. **Prepare 0.1.12.** Integrate `dot_bridge machine` from `machine-cmd` after its review passes. Complete the R1 rows left open, the update command and gateway autostart.
3. **Continue the 0.2.0 slices on `dot-bridge-020` (`TOOL-94`).** Follow backlog rule 0 and section H. Prove independent route loss and L1 to L9. Preserve every relay, command channel and checkpoint path.

## Open questions for the operator

None for this sequence.
