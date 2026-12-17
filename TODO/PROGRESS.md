# PROGRESS.md

On the operator's PC, read `.tmp/t57/HANDOFF.md` first: it holds the exact rollout, the gateway ports to
avoid, the worker runner and the release procedure. This file is the public work order.
[INDEX.md](INDEX.md) lists the work. [RULES.md](RULES.md) holds standing rules.
Use [tooling.md](tooling.md) for acceptance commands and results. Paths start at the repository root.

## State

```text
session started 2026-12-17 UTC
baseline        dot-bridge-v0.1.9 (released), 0.1.10 assembled on main
head            f478094 plus uncommitted patch
entries         total 344  open 23  blocked 0  done 321
this session    TOOL-98 scorer and CLI audit integration
```

## Baseline

| Check | Result | Evidence |
| --- | --- | --- |
| Released baseline | 0.1.9 at f478094 | Local tag and main checkout |
| 0.1.9 scorers | Codex CLI 8.6/10, Claude Code Opus 8.4/10, operator desktop 8/10 | QA20, QA21 and Polaris round 11 scorecards |
| 0.1.9 CLI audit | 7.0/10 | CLI round 1 scorecard |
| 0.1.10 checkout | MEASURED locally 2026-12-17, docs coverage 100%, agents listing maximum 8,173 bytes stdio and 8,191 bytes HTTP | TOOL-98 and INT110 results |

## This session

TOOL-98 integrates default-model retry, exact attachment copies, recovery
receipts, environment cleanup and CLI discovery. The release recipe is under
`.tmp/t57/release/v0110/`. The integration report is `.tmp/t57/fix34/INT110-result.md`.

## In progress

The H3e/f review holds publication. The keyed-replay regression passes. The orchestrator owns disposition of five CLI and inventory findings, publication and rollout.

## The work order

1. **Rescore installed 0.1.10 (`TOOL-87`).** Verify the tagged install. Repeat the Codex CLI, Claude Code Opus and operator desktop runs independently, then run a second model and compute CLI audit. Record all four scores and any remaining findings. The scorer target is at least 9/10 each.
2. **Prepare 0.1.11.** Integrate the `dot_bridge machine` command from `machine-cmd`, the remaining open R1 rows, the update command and gateway autostart.
3. **Continue the 0.2.0 slices on `dot-bridge-020` (`TOOL-94`).** Follow backlog rule 0 and section H. Prove independent route loss and L1 to L9. Preserve every relay, command channel and checkpoint path.

## Open questions for the operator

None for this sequence.
