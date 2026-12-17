# PROGRESS.md

On the operator's PC, read `.tmp/t57/HANDOFF.md` for rollout and gateway details.
[INDEX.md](INDEX.md) lists the entries. [RULES.md](RULES.md) holds standing rules.
[tooling.md](tooling.md) records acceptance commands and results.

## State

```text
session started 2026-12-17 UTC
baseline        dot-bridge-v0.1.10 (released), 0.1.11 assembled on main
head            c3be10a plus uncommitted patch
entries         total 345  open 23  blocked 0  done 322
this session    TOOL-99 scorer and CLI audit integration
```

## Baseline

| Check | Result | Evidence |
| --- | --- | --- |
| Released baseline | 0.1.10 at c3be10a | Local tag and main checkout |
| Installed 0.1.10 scores | Codex CLI 9.8/10, operator desktop 7/10 | QA22 and Polaris round 12 reports |
| 0.1.10 Claude Code run | Stopped at the sign-in prompt before scoring | QA23 launcher exit 1 and client transcript |
| Installed 0.1.10 CLI audit | 7.8/10 | CLI round 2 report |
| 0.1.11 checkout | MEASURED locally on 2026-12-18, docs coverage 100%, maximum agents listing 8,020 bytes stdio and 8,039 bytes HTTP | TOOL-99 and INT111 |

## This session

TOOL-99 integrates keyed recovery calls, turn-specific model evidence,
adopter reads, effective account defaults and model and compute inventory.
The release recipe is in `.tmp/t57/release/v0111/` and the integration report
is `.tmp/t57/fix35/INT111-result.md`.

## In progress

The orchestrator owns the release commit, tag, publication and rollout.

## The work order

1. **Rescore installed 0.1.11 (`TOOL-87`).** Verify the installed tag, then run Codex CLI, Claude Code Opus and the operator desktop independently. Run the third model and compute CLI audit. Record all four scores and remaining findings. The scorer target is at least 9/10 each.
2. **Prepare 0.1.12.** Integrate `dot_bridge machine` from `machine-cmd` after its review passes. Complete the R1 rows left open, the update command and gateway autostart.
3. **Continue the 0.2.0 slices on `dot-bridge-020` (`TOOL-94`).** Follow backlog rule 0 and section H. Prove independent route loss and L1 to L9. Preserve every relay, command channel and checkpoint path.

## Open questions for the operator

None for this sequence.
