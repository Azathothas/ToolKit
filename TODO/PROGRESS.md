# PROGRESS.md

On the operator's PC, read `.tmp/t58/HANDOFF.md` for rollout, gateway and branch details.
[INDEX.md](INDEX.md) lists the entries. [RULES.md](RULES.md) holds standing rules.
[tooling.md](tooling.md) records acceptance commands and results.

## State

```text
session started 2027-01-01 UTC
baseline        dot-bridge-v0.2.4 (released), 0.2.5 stamped
head            376b6b06 plus the record commit
entries         total 368  open 28  blocked 0  done 340
this session    TOOL-122, record of 0.2.5
```

## Baseline

| Check | Result | Evidence |
| --- | --- | --- |
| Released baseline | 0.2.4 at c325f3a0 | Local tag and main checkout |
| Public install | MEASURED on 2026-12-31, 0.2.4 passed on Linux and Windows | TOOL-116 |
| 0.2.5 checkout | MEASURED on 2027-01-01, full suite run on Linux and Windows, each red named in the record | TOOL-122 |
| Client scores | None recorded for 0.2.0. 0.1.18 blind trial 7.7/10, 0.1.13 Codex CLI 9.9/10 | TOOL-87 |

## This session

Stamped 0.2.5 as `TOOL-122`. The release recipe is in `.tmp/t58/release/v0250/`.

## In progress

0.2.5 is stamped. It is published after CI and checked from the public install.

## The work order

1. **Finish what testers of 0.2.4 found (`TOOL-116`).** Start with the plain `update` of #202, then the rest of #209.
2. **Make podssh the normal way into leased machines (`TOOL-117`).** A night passed on 2026-12-31. A sleeping PC and a longer loss of the network are to be proven.
3. **Renew leases while the PC is off (`TOOL-119`).** A keeper beside the leased machine, built from the wire table.
4. **Keep the TLS of a guest whole by default (`TOOL-120`).** 0.2.5 shows it and offers the way. The default waits for a way that is not slower.
5. **Score an installed release (`TOOL-87`).** Run Codex CLI, Claude Code and the operator's agent independently. Run the compute CLI audit. The target is at least 9/10 each on one release.
6. **Finish the public install proof (`TOOL-81`).** Repeated setup, doctor and removal in a clean container.
7. **Decide on local workers (`TOOL-94`).** 0.2.0 does not have them. Its design is locked and still applies. Prove independent route loss and L1 to L9 before a release with it.

## Open questions for the operator

None.
