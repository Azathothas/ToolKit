# PROGRESS.md

On the operator's PC, read `.tmp/t58/HANDOFF.md` for rollout, gateway and branch details.
[INDEX.md](INDEX.md) lists the entries. [RULES.md](RULES.md) holds standing rules.
[tooling.md](tooling.md) records acceptance commands and results.

## State

```text
session started 2026-12-31 UTC
baseline        dot-bridge-v0.2.4 (released)
head            c325f3a0b plus the record commit
entries         total 367  open 27  blocked 1  done 339
this session    TOOL-116, records after the release of 0.2.4
```

## Baseline

| Check | Result | Evidence |
| --- | --- | --- |
| Released baseline | 0.2.4 at c325f3a0 | Tag and main checkout |
| Public install | MEASURED on 2026-12-31, 0.2.4 passed on Linux and Windows | TOOL-116 |
| 0.2.4 checkout | MEASURED on 2026-12-31, full suite passed on Linux and Windows | TOOL-115 |
| Client scores | None recorded for 0.2.0. 0.1.18 blind trial 7.7/10, 0.1.13 Codex CLI 9.9/10 | TOOL-87 |

## This session

Released 0.2.4. 0.2.3 is withdrawn, because its installers found no release. Recorded the faults that testers found as `TOOL-116` and its issues. Recorded the wishes of the mailbox as `TOOL-117` to `TOOL-121`.

## In progress

Nothing.

## The work order

1. **Repair what testers of 0.2.4 found (`TOOL-116`).** Start with #210, #202, #203, #207, #201 and #208.
2. **Make podssh the normal way into leased machines (`TOOL-117`).** The trial of 2026-12-31 passed. A night, a sleeping PC and a lost network are still to be tried.
3. **Score an installed release (`TOOL-87`).** Run Codex CLI, Claude Code and the operator's agent independently. Run the compute CLI audit. The target is at least 9/10 each on one release.
4. **Finish the public install proof (`TOOL-81`).** Repeated setup, doctor and removal in a clean container.
5. **Decide on local workers (`TOOL-94`).** 0.2.0 does not have them. Its design is locked and still applies. Prove independent route loss and L1 to L9 before a release with it.

## Open questions for the operator

`TOOL-119`: may a second guest renew leases while the PC is off? It sends account keys around the provider's proxy on purpose.
