# PROGRESS.md

On the operator's PC, read `.tmp/t57/HANDOFF.md` for rollout and gateway details.
[INDEX.md](INDEX.md) lists the entries. [RULES.md](RULES.md) holds standing rules.
[tooling.md](tooling.md) records acceptance commands and results.

## State

```text
session started 2026-12-20 UTC
baseline        dot-bridge-v0.1.17 (released), 0.1.18 stamped on help-truth
head            6d56d70 plus the 0.1.18 stamp
entries         total 352  open 23  blocked 0  done 329
this session    TOOL-106 0.1.18 version stamp
```

## Baseline

| Check | Result | Evidence |
| --- | --- | --- |
| Released baseline | 0.1.17 at b566a67 | Local tag and main checkout |
| Installed 0.1.13 scores | Codex CLI 9.9/10 | QA28 report |
| Installed 0.1.10 CLI audit | 7.8/10 | CLI round 2 report |
| 0.1.18 checkout | MEASURED locally on 2026-12-20, docs coverage 100%, 124 released fixtures verified, maximum agents listing 8,013 bytes stdio and 8,040 bytes HTTP | TOOL-106 |

## This session

TOOL-106 stamps the reviewed 0.1.18 candidate.
The release recipe is in `.tmp/t57/release/v0118/`.

## In progress

The independent stamp review and wheel verification come next.
The orchestrator owns promotion, the tag, publication and rollout.

## The work order

1. **Verify and release 0.1.18.** Obtain the independent verdict on the stamp and an isolated wheel installation. Then promote, check CI, publish with Latest unchanged and roll out to all four gateways from the release recipe.
2. **Rescore installed 0.1.18 (`TOOL-87`).** Verify the installed tag, then run Codex CLI, Claude Code Opus and the operator desktop independently. Run the third model and compute CLI audit. Record all four scores and remaining findings. The scorer target is at least 9/10 each.
3. **Prepare 0.1.19.** Fix the three REV-0118c Minors and finish the separate room-refusal review.
4. **Continue the 0.2.0 slices on `dot-bridge-020` (`TOOL-94`).** Follow backlog rule 0 and section H. Prove independent route loss and L1 to L9. Preserve every relay, command channel and checkpoint path.

## Open questions for the operator

None for this sequence.
