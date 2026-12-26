# PROGRESS.md

On the operator's PC, read `.tmp/t57/HANDOFF.md` for rollout and gateway details.
[INDEX.md](INDEX.md) lists the entries. [RULES.md](RULES.md) holds standing rules.
[tooling.md](tooling.md) records acceptance commands and results.

## State

```text
session started 2026-12-26 UTC
baseline        dot-bridge-v0.1.19 (released), 0.1.20 stamped with one repair
head            8aa0d396 plus the record commit
entries         total 356  open 23  blocked 0  done 333
this session    TOOL-110, record of 0.1.20
```

## Baseline

| Check | Result | Evidence |
| --- | --- | --- |
| Released baseline | 0.1.19 at f06001af | Local tag and main checkout |
| 0.1.18 blind test | 7.7/10, no blocker | Test of the public release on 2026-12-25 |
| Installed 0.1.13 scores | Codex CLI 9.9/10 | QA28 report |
| Installed 0.1.10 CLI audit | 7.8/10 | CLI round 2 report |
| 0.1.18 checkout | MEASURED on 2026-12-25, docs coverage 100%, 124 released fixtures verified, full suite passed on Linux and Windows | TOOL-107, TOOL-108 |

## This session

TOOL-107 records the stability repairs in the 0.1.18 stamp.
TOOL-108 records the repairs of the live check. Its stamp replaces the stamp of TOOL-107, which was not published.
TOOL-109 repairs the refusal of older cloud configurations. It is the only change in 0.1.19.
TOOL-110 repairs a tool result that the gateway could lose. It is the only change in 0.1.20.
The release recipe is in `.tmp/t58/release/v0120/`.

## In progress

The stamp review and wheel verification come next.
The orchestrator owns promotion, the tag and publication.

## The work order

1. **Verify and release 0.1.20.** Verify the record commit and an isolated wheel installation. Then promote, check CI, publish with Latest unchanged and verify a public install.
2. **Rescore installed 0.1.20 (`TOOL-87`).** Verify the installed tag, then run Codex CLI, Claude Code Opus and the operator desktop independently. Run the third model and compute CLI audit. Record all four scores and remaining findings. The scorer target is at least 9/10 each.
3. **Carry the open repair issues into 0.2.0** (#158, #174, #178, #182, #186, #188, #189) with the findings of the blind test.
4. **Continue the 0.2.0 slices on `dot-bridge-020` (`TOOL-94`).** Follow backlog rule 0 and section H. Prove independent route loss and L1 to L9. Preserve every relay, command channel and checkpoint path.

## Open questions for the operator

None for this sequence.
