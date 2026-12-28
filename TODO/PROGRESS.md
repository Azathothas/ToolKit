# PROGRESS.md

On the operator's PC, read `.tmp/t58/HANDOFF.md` for rollout, gateway and branch details.
[INDEX.md](INDEX.md) lists the entries. [RULES.md](RULES.md) holds standing rules.
[tooling.md](tooling.md) records acceptance commands and results.

## State

```text
session started 2026-12-28 UTC
baseline        dot-bridge-v0.2.0 (released)
head            74439f05 plus the record commits
entries         total 357  open 23  blocked 0  done 334
this session    bridge records and documents brought to 0.2.0
```

## Baseline

| Check | Result | Evidence |
| --- | --- | --- |
| Released baseline | 0.2.0 at 74439f05, published 2026-12-27 05:09 UTC | Tag `dot-bridge-v0.2.0` |
| Public install | MEASURED on 2026-12-27, passed on Linux and Windows | TOOL-81 |
| 0.2.0 checkout | MEASURED on 2026-12-27, docs coverage 100%, 133 fixtures of 0.2.0 verified, full suite passed on Linux and Windows | TOOL-111 |
| Client scores | None recorded for 0.2.0. 0.1.18 blind trial 7.7/10, 0.1.13 Codex CLI 9.9/10 | TOOL-87 |

## This session

Checked every open bridge entry against the 0.2.0 code. None could be closed. `TOOL-50` and `TOOL-81`
were cut to what is left. The others carry a dated note of what 0.2.0 has and what remains.
Corrected the hand-written parts of the bridge manual and the consumer register.

## In progress

0.2.1 is built on branch `int-021`. It is not released.

## The work order

1. **Finish and release 0.2.1.** Live tests of the branch decide what still needs repair.
2. **Score an installed release (`TOOL-87`).** Run Codex CLI, Claude Code and the operator's agent independently. Run the compute CLI audit. The target is at least 9/10 each on one release.
3. **Work on what 0.2.0 leaves open.** The list is in `.tmp/t58/release/v0200/ISSUES.md`: #167 (events), #172, #174, #178, #182, #183 and #186, and the wishes for managed environments.
4. **Finish the public install proof (`TOOL-81`).** Repeated setup, doctor and removal in a clean container.
5. **Decide on local workers (`TOOL-94`).** 0.2.0 does not have them. Its design is locked and still applies. Prove independent route loss and L1 to L9 before a release with it.

## Open questions for the operator

1. Drop the clean-container check of the tags 0.1.2 to 0.1.7 in `TOOL-81`? They are superseded.
2. Keep `TOOL-86`? Compute leases cover renewal and checkpoints. Only replacement and restore are left.
