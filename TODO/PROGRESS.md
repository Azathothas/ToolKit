# PROGRESS.md

On the operator's PC, read `.tmp/t58/HANDOFF.md` for rollout, gateway and branch details.
[INDEX.md](INDEX.md) lists the entries. [RULES.md](RULES.md) holds standing rules.
[tooling.md](tooling.md) records acceptance commands and results.

## State

```text
session started 2026-12-29 UTC
baseline        dot-bridge-v0.2.0 (released), 0.2.1 stamped
head            726d7bd9 plus the record commit
entries         total 358  open 22  blocked 0  done 336
this session    TOOL-112, record of 0.2.1
```

## Baseline

| Check | Result | Evidence |
| --- | --- | --- |
| Released baseline | 0.2.0 at 74439f05 | Local tag and main checkout |
| Public install | MEASURED on 2026-12-27, passed on Linux and Windows | TOOL-81 |
| 0.2.1 checkout | MEASURED on 2026-12-29, full suite passed on Linux and Windows | TOOL-112 |
| Client scores | None recorded for 0.2.0. 0.1.18 blind trial 7.7/10, 0.1.13 Codex CLI 9.9/10 | TOOL-87 |

## This session

Stamped 0.2.1 as `TOOL-112`. The release recipe is in `.tmp/t58/release/v0210/`.

## In progress

0.2.1 is stamped. It is published after CI and checked from the public install.

## The work order

1. **Verify and release 0.2.1.** Verify the record commit and an isolated wheel installation. Then check CI, publish with Latest unchanged and verify a public install.
2. **Score an installed release (`TOOL-87`).** Run Codex CLI, Claude Code and the operator's agent independently. Run the compute CLI audit. The target is at least 9/10 each on one release.
3. **Work on what 0.2.1 leaves open.** The list is in `.tmp/t58/release/v0210/issues/`.
4. **Finish the public install proof (`TOOL-81`).** Repeated setup, doctor and removal in a clean container.
5. **Decide on local workers (`TOOL-94`).** 0.2.0 does not have them. Its design is locked and still applies. Prove independent route loss and L1 to L9 before a release with it.

## Open questions for the operator

None.
