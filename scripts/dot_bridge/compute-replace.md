# Proposed `compute replace`

Replacement starts only on an explicit `compute replace NAME` or `compute replace --unfit`. The timer records evidence. It has no authority to lease or end a replacement.

| Stage | Durable action | After interruption |
|---|---|---|
| Select | Resolve NAME to its immutable lease handle. For `--unfit`, snapshot unfit handles and unfinished replacements in this profile. | Resume the recorded handles even if a name moves or a verdict expires. Skip a healthy lease outside that snapshot. |
| Reserve | Under the profile registry lock, reserve temporary names and persist an operation ID, original handle, generation, group, assignment and service-clock renewal deadline. | Take the operation lock and reconcile the registry before acting. Every response includes both names, known handles, stage and the original command. |
| Lease | Use ordinary compute admission with the original plain or guest settings, size, network and declared outputs. Bind the operation ID in the first allocation record. | Recover the existing candidate by ID and generation. An unconfirmed service allocation stays pending. |
| Measure | Run the same CPU and HTTPS measurements, compare with contemporaneous controls, then check admission and disk identity. | Recheck the same candidate. Report an unfit candidate and preserve both leases. Additional paid attempts need an explicit choice. |
| Set up | Verify the original normalized script digest and recover its bytes from the pinned source. Use the existing setup job and stable request ID. | Query the recorded request before dispatch. Missing bytes, an ambiguous older receipt or an unexpected disk keeps both machines. |
| Copy | Inventory user files and outputs with the save rules. Transfer between immutable handles with `compute copy`, stable staging paths and verified receipts. | Reuse verified ranges. Stage links, modes and repository state in a verified archive where a direct tree copy cannot preserve them. Report exclusions. |
| Hand over | Under writer exclusion, verify both disks and the source inventory again. Commit both aliases, assignment and renewal intent in one registry write. | Reconcile by handle and operation ID. Republish SSH names and reconcile group membership with the new host key before declaring delivery. |
| End | Re-enter the same guarded retirement as `compute down` on the old handle. A running job, unsaved work, a copy or incomplete inspection keeps it. | Continue guarded retirement or reap its confirmed result. Return success only after the successor is usable and the old lease has ended. |

The transaction preserves the original absolute time limit and separately honors the grant already issued to each machine. A changed source or a conflicting destination keeps its data. Machine identity files and service credentials belong to their original machine.

Acceptance exercises a break before and after each durable write, a lost allocation reply, concurrent replacement attempts, a late writer, and a changed host key. Run the two entry points from PowerShell as well as Linux. The current red guard test observes the mocked discard RPC while a source transfer is held open.
