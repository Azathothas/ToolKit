# Compute replacement

This command is not offered yet. `compute_replace_gate.py` is the one place that opens it. The guide and the notes for its users wait at the end of this file.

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
| `handover` | Inspect again, stage SSH identities, then commit both aliases, the previous workspace manifest and the renewal policy in one registry write. |
| `publish` | Refresh SSH aliases and reconcile one extension if the original grant had less than 90 minutes left. |
| `park` | Rename the verified source tailnet device to the journal's temporary name. Check ownership again at claim. |
| `claim` | Rename the verified candidate device to the released name, then check its device ID in the tailnet inventory and peer map. On failure report the holder or restore a free label to the source. |
| `doors` | Publish the candidate's own group keys and pair. Wait for peer receipts, including other profiles, or for a recent service date to establish pair expiry. The old machine's end also closes its door. |
| `withdraw` | Remove the old door by immutable handle and confirm the candidate still serves the group. |
| `retain` | Finish publication with the previous disk reachable by its old-machine alias. Skip retirement. |
| `retire` | Only with `--end-old`. Recheck both disks through guarded shutdown, including on a later reap. Match the source release receipt before releasing the destination fence. |
| `complete` | Return the recorded handles, measurements, timings and disposition. |

The old lease remains available by handle throughout external publication. Repeat the original command after any interruption.

## Recovery and verification

An explicit `compute replace NAME --yes` authorizes one batch of four same-kind candidates. `--unfit` snapshots the affected lease handles and applies the same sequence to each. The timer never selects a replacement.

| Stage | Action | Durable evidence and recovery |
|---|---|---|
| Reserve | Record the source handle and generation, four temporary names, group, assignment and absolute service-clock renewal deadline. | Acquire a lock for the operation. Report the source and all candidate names and handles at every pause. |
| Measure four | Use ordinary admission for each candidate and the original lease settings. Measure CPU, HTTPS outcomes and download throughput together. | Bind the operation ID in each initial allocation record. Resume the same four after a lost reply. Recheck inconclusive network results before selection. |
| Select and set up | Choose the fastest clean candidate for the work, using download speed for a network replacement and CPU time to break ties. Replay the original verified setup. | Persist the selected handle, measurement evidence, script digest and setup request ID. Safely release unused spares through the fleet guard. |
| Copy tools | Transfer the tools and trial inputs directly between immutable handles with `compute copy`. | Persist the manifest and verified destination receipts. An interrupted transfer resumes at the same staging paths. A conflict keeps both copies. |
| Try the work | Run the operator's representative work on the candidate with a recorded job request ID. Verify its exit and expected outputs. | A failed or unknown trial keeps the old lease serving its name. Recover the existing job and candidate when the command repeats. |
| Inspect and recover | After a successful trial, enumerate every remaining work folder, repository, declared output, running job and active copy on the old machine. | Check each repository's commits and refs, then recover and verify staged, unstaged and untracked changes. A known commit alone cannot account for working-tree changes. |
| Hand over | Verify both disk identities and recheck the source inventory under writer exclusion. Commit names, group intent, assignment and time limit in one registry transaction. | Reconcile the registry by handle, republish SSH names and confirm group access with the new host key. A changed source returns to recovery. |
| Retain the old lease | The old alias defaults to `NAME-old`, then `NAME-old-2` and higher. | The timer checks for changes with 30 minutes left and renews once on work or uncertainty. A clean source expires at its service deadline. |
| End the old lease with `--end-old` | Invoke the ordinary guarded `compute down` path on the original handle as the final step. | A running job, unverified file, active copy or incomplete scan keeps the old lease. A retry completes the same retirement after those conditions clear. |

The ten-minute manual swap supplies the acceptance case. Copy 386 MB of tools, run the work successfully, then inspect seven work folders. Verify known commits in all seven and recover the uncommitted changes in two before retirement. Record copy duration separately from the application trial. The observed 46 seconds is an example measurement.

Exercise interruptions on either side of each durable transition, including the trial receipt, recovery of the second dirty folder and alias handover. Run from PowerShell and Linux.

## Guide for users

**Replace a lease**

Preview names, peer updates and expected gaps with `dot_bridge compute replace NAME --dry-run`.
Choose NAME or `--unfit`, back up other files, close shares and stop writers before `--yes` authorizes four paid candidates per source.

A clean candidate must improve every diagnosed fault, including 20 percent less CPU time or 25 percent more download throughput when applicable.
The winner runs the verified setup and receives workspace files through resumable copies. An idle SSH session can stay open.
Use `--trial PROGRAM`, `--input NAME` and `--expect FILE` to test the work before recovering remaining folders.

The SSH alias moves, the tailnet checks the new device ID and group peers receive new keys.
Recover other files with `compute ssh NAME-old` before expiry, using the numbered alias in `compute list` if necessary.

The timer extends once below 90 minutes at handover and once for changes or an incomplete check with 30 minutes left.
Use `compute keep NAME-old` to retain it or `compute down NAME-old` to end it now.

With `--end-old`, retirement follows final checks and a file saved in the last seconds can be lost.
Repeat the original command after interruption, use the reported job wait command, or select the replacement's handle for a fresh batch.
Add `--json` for handles and timings. With MCP call `compute_replace` and review the preview before setting `yes=true`.

**When a replacement stops**

It leases nothing when `/workspace` holds entries that a copy cannot carry over. It names them with their owner.
Files that a container wrote as root are the usual case. A workspace too large for the new disk is refused too.
Leave the folder of a database as it is, because its container would not start with another owner.
Save the data with its own tool, such as pg_dump, and move the folder out of `/workspace`.

Correct everything on the source. A file that changes there makes the copy begin again, on the same new machine.
The new machine refuses logins, copies and jobs until its replacement is closed.

Each profile has one open replacement. A command for another machine is refused and names both ways on.
`compute replace NAME --yes` goes on. `compute down CANDIDATE --yes` gives up and leaves the source as it is.

Giving up needs a source that answers and still has its files. Otherwise the new machine can hold the only copy.
`compute down CANDIDATE --yes --skip-copy` ends it all the same.
An earlier copy of a changed file waits there in `~/.cache/dot-bridge/replace-ID` until the newer one has arrived.
If the source is lost first, it goes back into `/workspace`, as `FILE.before-swap` when the name is taken.

**What stays on NAME-old**

The report lists files that it found only on `NAME-old`, and a copy command when they fit into one archive.
Name an unused destination, because the copy replaces a file that is already there.
The archive holds at most 2,000 files and about 2 GB, without containers and installed packages.

The look has limits: caches, files under 20 MB in `/tmp`, data in `/dev/shm` and everything written after it.
Back these up yourself. In `/workspace`, hard links arrive as separate files.

After a finished replacement, `compute replace NAME --end-old --yes` ends `NAME-old` and buys nothing.
It refuses while something lies only there: files, stopped containers or late changes. It names them.
Copy what you need with the printed commands. Then end the machine with `compute down NAME-old --yes`.

After the copy, `--end-old` still refuses, because the files arrive under another name.
It also refuses when the new machine has ended or lost its disk, because the workspace then exists only on `NAME-old`.
Until you end one of them, both machines live and cost.

The look compares the top level of `/workspace`. A file that is gone from inside a folder of the new machine goes unnoticed.
Login keys that you added count as yours. After two replacements the answer also names an older `NAME-old`.

The output of finished jobs also stays there. Read it with `compute job log NAME-old JOB`.
An `update --to` 0.2.1 or 0.2.0 stops while `NAME-old` lives, because their timers renew it without an end.

## Notes for users

- `dot_bridge compute replace NAME` compares four candidates, copies the workspace with checks and gives your name to the best one.
- The machine before the replacement stays as `NAME-old` until its lease ends, and `--end-old` ends it at once.
- After a finished replacement, `compute replace NAME --end-old --yes` ends the kept machine and leases nothing.
- After that, `--end-old` refuses while something lies only on the old machine: copy it, then use `compute down NAME-old --yes`.
- If the new machine ends or loses its disk, `NAME-old` counts as the only copy of the workspace and is not ended unasked.
- `compute replace` refuses before it leases anything when files in `/workspace` belong to another user, and it names them.
- A file that changes during a replacement starts its copy again, and the machine that you already pay for stays in use.
- `compute replace` also refuses a workspace that is too large for the new machine, with the numbers.
- While a large entry changes during a swap, the new machine needs about three times its size.
- `compute down CANDIDATE --yes` gives up an open replacement and leaves the old machine as it is.
- A second replacement in the same profile is refused while one is open, and the answer names both ways on.
- A new machine is not ended while the old one is silent or without its files, unless you add `--skip-copy`.
- Login keys that you added on the old machine are named before it ends, and an older `NAME-old` from an earlier replacement is named too.
- Each preview of a replacement begins with the number of machines that it buys.
- `dot_bridge events --until machine.replaced_has_changes` tells when work on `NAME-old` was found shortly before its end.
- `dot_bridge compute replace --unfit` snapshots the affected leases, and repeating an interrupted command resumes that batch.
- `--trial PROGRAM`, `--input NAME` and `--expect FILE` let you test representative work before recovering the remaining folders.
- Unfit notices and events now offer the replacement command, and MCP exposes the same operation through `compute_replace`.
- `compute replace NAME --dry-run` lists name changes, possible interruptions, group updates and access that needs attention.
- An enrolled guest keeps its access tag while its tailnet name moves to the verified replacement device.
- Group peers learn the new door through their profile timers, and the old door stays until confirmation or relay pair expiry.
- Close an open share, replace the lease and share again.
- `compute replace` reports progress and checks for active terminal programs, open workspace writers and unsupported files before leasing candidates.
- A replacement preserves symbolic link targets and copies hard links as separate files.
- The report lists examples of work left on the previous machine and gives a copy command when a recovery archive is available.
- To replace the same name again after a successful handover, run `compute measure NAME` first.
- If the source does not answer the initial check, it keeps its name and the report shows the lease deadline when known.
- A direct service tailnet binding keeps its original lease.
- The way back stops while a `NAME-old` lives, because an older timer renews it without an end, and it names two commands for that.
