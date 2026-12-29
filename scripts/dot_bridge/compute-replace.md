# Proposed `compute replace`

An explicit `compute replace NAME` authorizes one batch of four same-kind candidates. `--unfit` snapshots the affected lease handles and applies the same sequence to each. The timer only records evidence.

| Stage | Action | Durable evidence and recovery |
|---|---|---|
| Reserve | Record the source handle and generation, four temporary names, group, assignment and absolute service-clock renewal deadline. | Acquire a lock for the operation. Report the source and all candidate names and handles at every pause. |
| Measure four | Use ordinary admission for each candidate and the original lease settings. Measure CPU, HTTPS outcomes and download throughput together. | Bind the operation ID in each initial allocation record. Resume the same four after a lost reply. Recheck inconclusive network results before selection. |
| Select and set up | Choose the fastest clean candidate for the work, using download speed for a network replacement and CPU time to break ties. Replay the original verified setup. | Persist the selected handle, measurement evidence, script digest and setup request ID. Safely release unused spares through the fleet guard. |
| Copy tools | Transfer the tools and trial inputs directly between immutable handles with `compute copy`. | Persist the manifest and verified destination receipts. An interrupted transfer resumes at the same staging paths. A conflict keeps both copies. |
| Try the work | Run the operator's representative work on the candidate with a recorded job request ID. Verify its exit and expected outputs. | A failed or unknown trial keeps the old lease serving its name. Recover the existing job and candidate when the command repeats. |
| Inspect and recover | After a successful trial, enumerate every remaining work folder, repository, declared output, running job and active copy on the old machine. | Check each repository's commits and refs, then recover and verify staged, unstaged and untracked changes. A known commit alone cannot account for working-tree changes. |
| Hand over | Verify both disk identities and recheck the source inventory under writer exclusion. Commit names, group intent, assignment and time limit in one registry transaction. | Reconcile the registry by handle, republish SSH names and confirm group access with the new host key. A changed source returns to recovery. |
| End the old lease | Invoke the ordinary guarded `compute down` path on the original handle as the final step. | A running job, unverified file, active copy or incomplete scan keeps the old lease. A retry completes the same retirement after those conditions clear. |

The ten-minute manual swap supplies the acceptance case. Copy 386 MB of tools, run the work successfully, then inspect seven work folders. Verify known commits in all seven and recover the uncommitted changes in two before retirement. Record copy duration separately from the application trial. The observed 46 seconds is an example measurement.

Exercise interruptions on either side of each durable transition, including the trial receipt, recovery of the second dirty folder and alias handover. Run from PowerShell and Linux. The active-copy regression currently observes the mocked discard RPC before its source transfer has finished.

## Durable states in this checkout

The profile journal records the next state for each source handle. Each repeat reads the same batch under the profile lock.

| State | What a repeat does |
|---|---|
| `reserve` | Check the source disk, admission, capacity, setup receipt, access bindings, running jobs and local writers. |
| `admit` | Bind each handle before dispatch. Recover a confirmed start on that handle. Send an uncertain start through guarded cleanup. |
| `measure` | Probe the same targets across the batch, recheck incomplete candidates, and persist the measurements and selection. |
| `spares` | Release each unused candidate through the fleet guard and record any spare that another caller took. |
| `setup` | Check the original script digest. Recover the same setup request on the selected disk. |
| `copy` | Copy verified workspace trees between the recorded handles. Explicit trial inputs go first. |
| `trial` | Recover the trial by request ID, require a successful exit, and verify each declared output. Without a trial, use the candidate check. |
| `inspect` | Recover remaining folders. Check repository objects and refs, disk identities, file digests, holdings and writers. |
| `handover` | Inspect again, stage SSH identities, then commit both alias mappings and supported lease settings in one registry write. |
| `publish` | Refresh the SSH aliases from the committed registry. |
| `park` | Rename the verified source tailnet device to the journal's temporary name. Confirm the published name is free. |
| `claim` | Rename the verified candidate device to the released name, then check its device ID in the tailnet inventory and peer map. |
| `doors` | Publish the candidate’s own group keys and pair. Wait for peer receipts, including other profiles, or for the old pair to expire. |
| `withdraw` | Remove the old door by immutable handle and confirm the candidate still serves the group. |
| `retain` | Finish publication with the previous disk reachable by its old-machine alias. Skip retirement. |
| `retire` | Only with `--end-old`.  Recheck both disks through guarded shutdown, including on a later reap. Match the source release receipt before releasing the destination fence. |
| `complete` | Return the recorded handles, measurements, timings and disposition. |

The old lease remains available by handle throughout external publication. Repeat the original command after any interruption.
