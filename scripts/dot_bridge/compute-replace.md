# Compute replacement

Preview the move with `dot_bridge compute replace NAME --dry-run`. See the [guide](README.md#standalone-compute-and-checkpoints) for costs and recovery.

| State | Workspace location and charges | What a repeat does |
|---|---|---|
| `reserve` | NAME holds the source. No candidates have been bought. | Check the source disk, admission, capacity, setup receipt, access bindings, running jobs and local writers. |
| `admit` | NAME holds the source. Each confirmed candidate costs from allocation. | Bind each handle before dispatch. Recover a confirmed start on that handle. Send an uncertain start through guarded cleanup. |
| `measure` | NAME holds the source. Allocated candidates also cost. | Probe the same targets across the batch, recheck incomplete candidates, and persist the measurements and selection. |
| `spares` | NAME holds the source. Unconfirmed releases may still cost. | Release each unused candidate through the fleet guard and record any spare that another caller took. |
| `setup` | NAME holds the source. The named winner runs setup. Both leases cost. | Check the original script digest. Recover the same setup request on the selected disk. |
| `copy` | NAME serves the source. Verified entries also live under their own names on the paid winner. | Copy verified workspace trees between the recorded handles. Explicit trial inputs go first. |
| `trial` | NAME holds the source. Trial inputs and results live on the paid winner. | Recover the trial by request ID, require a successful exit, and verify each declared output. Without a trial, use the candidate check. |
| `inspect` | NAME holds the source. The winner receives the remaining entries. Both cost. | Recover remaining folders and prepare the tailnet name. |
| `handover` | Both disks are paid. NAME moves to the winner in one registry write. The source keeps its handle. | Check holdings, writers, repository objects and file digests. Publish both aliases in one registry write. |
| `publish` | NAME belongs to the winner. Both disks remain paid while SSH names are published. | Refresh SSH aliases and reconcile one extension if the original grant had less than 90 minutes left. |
| `park` | Both handles reach their paid disks while the tailnet name moves. | Rename the verified source tailnet device to the journal's temporary name. Check ownership again at claim. |
| `claim` | Both disks remain paid. Use their recorded handles if the tailnet name is unavailable. | Rename the verified candidate device to the released name, then check its device ID in the tailnet inventory and peer map. On failure report the holder or restore a free label to the source. |
| `doors` | NAME reaches the winner. Both disks remain paid while peers update. | Publish the candidate's own group keys and pair. Wait for peer receipts, including other profiles, or for a recent service date to establish pair expiry. The old machine's end also closes its door. |
| `withdraw` | The previous disk remains paid until its grant expires or its release is confirmed. | Remove the old door by immutable handle and confirm the candidate still serves the group. |
| `retain` | NAME reaches the winner. NAME-old or its numbered variant reaches the previous disk. Both cost. | Finish publication with the previous disk reachable by its old-machine alias. Skip retirement. |
| `retire` | NAME reaches the winner. The previous handle may still cost until release is confirmed. | Only with `--end-old`. Recheck both disks through guarded shutdown, including on a later reap. Match the source release receipt before releasing the destination fence. |
| `complete` | On success NAME reaches the winner. A retained source costs until its grant ends or the user ends it. | Return the recorded handles, measurements, timings and disposition. |

The old lease remains available by handle throughout external publication. Repeat the original command after any interruption.

## Commands during recovery

Before handover, NAME reaches the source. Each paid candidate has its own name.
After the registry commits, NAME reaches the winner. The previous handle still reaches the source until confirmed release.
Billing follows each live lease through interruptions. A missing local record cannot prove that billing ended.

| Command or event | Admission and measurement | Setup, copy and trial | Handover and publication | After completion |
|---|---|---|---|---|
| Repeat | Resume the same four requests. | Reuse the winner and compare arrived entries. | Read both registry receipts and finish pending name changes. | Return the receipt until a new measurement requests another batch. |
| Down on source | Keep the open source. Resume by name. | Keep the source and its workspace. | Before commit, keep the source. After commit, use its guarded previous handle. | Inspect the previous disk before ending it. |
| Down on winner | A release can cancel the selection. | Compare both workspaces before giving up the winner. A changed file or trial output can exist only there. | Resolve immutable handles before ending either lease. | Ordinary shutdown checks apply. |
| Down on spare | A confirmed release settles that candidate. | Spares already require release evidence. | Inspect an unconfirmed handle before treating it as ended. | A kept spare remains an ordinary paid lease. |
| Down with save | The open source stays. | Saving does not override the only-copy guard. | An incomplete save cannot authorize retirement. | The normal save checks apply. |
| Login | The source accepts work. Reserved candidates refuse. | Use the source. A lost source releases the candidate for recovery. | Use the reported handle while aliases change. | NAME reaches the winner. |
| Timer | Existing grants run. | Both grants run during a pause. | Check the previous grant after publishing. | An active timer keeps paying for the previous disk while work or its copy remains unverified. |
| PC stops | Repeat with the same profile. | Repeat and compare the public entries. | Registry receipts identify the committed owner. | A lost reply returns the recorded outcome. |
| Silent source | Stop before buying when preflight cannot read it. | Keep both disks paid. | Stop at the first unverified step. | Inspect the previous disk before requesting retirement. |
| Source permanently lost | Resolve candidate releases. | Keep the named winner with the entries that arrived. | Reconcile the registry and any confirmed release. | The winner retains its copy. |
| Winner gone | Reconcile the pending allocation. | Keep the source and report any unconfirmed lease. | Check the handover receipt and restore access to the surviving source. | The timer checks the winner's disk and grant before allowing the previous grant to expire. |
| Winner grant expires | Reconcile its recorded handle before buying again. | Source keeps NAME and costs. Inspect the winner's release status. | Check the committed names and use the surviving source handle. | The previous lease stays paid while its timer sees an equal or earlier winner deadline. |
| Second PC | Require the existing lease reservation. | With a missing or unreadable receipt, the candidate stays paid. Use the PC that started the replacement. | Require matching disk and publication receipts. | Use the normal reservation and access checks. |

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
| Retain the old lease | The old alias defaults to `NAME-old`, then `NAME-old-2` and higher. | The timer checks with 30 minutes left and renews while work or uncertainty remains. After a clean scan, it checks again with 15 minutes left. |
| End the old lease with `--end-old` | Invoke the ordinary guarded `compute down` path on the original handle as the final step. | A running job, unverified file, active copy or incomplete scan keeps the old lease. A retry completes the same retirement after those conditions clear. |

The ten-minute manual swap supplies the acceptance case. Copy 386 MB of tools, run the work successfully, then inspect seven work folders. Verify known commits in all seven and recover the uncommitted changes in two before retirement. Record copy duration separately from the application trial. The observed 46 seconds is an example measurement.

Exercise interruptions on either side of each durable transition, including the trial receipt, recovery of the second dirty folder and alias handover. Run from PowerShell and Linux.

## Two-guest drills

Run from the package directory with two fresh disposable guests of this build. Allow 2 GB free on each.
Use aliases without the `.dbr` suffix. Run one drill at a time with no concurrent replacement.

- `python tests/live_replace_copy.py FIRST SECOND` transfers 386 MB, runs a trial and verifies seven repositories, including two with local changes.
- `python tests/live_replace_exchange.py FIRST SECOND` interrupts both transfer directions. It checks recovery by the surviving process, SSH login, file command and job keeper.

Both guests need login-time exchange recovery and an unused recovery directory. The drill runs as the login user.
Each script prints PASS or FAIL and returns zero only on success.
On failure inspect the reported path and its sibling ending in `-work` before removing test files.
Neither script changes the lifetime of either guest. Both continue to cost money.

## Guide for users

**Replace a lease**

Preview names, peer updates and expected gaps with `dot_bridge compute replace NAME --dry-run`.
Choose NAME or `--unfit`, back up other files, close shares and stop writers before `--yes` authorizes four paid candidates per source.

A clean candidate must improve every diagnosed fault, including 20 percent less CPU time or 25 percent more download throughput when applicable.
The winner receives verified setup and workspace files. Running programs, memory and sessions stay on the original machine.
Use `--trial PROGRAM`, `--input NAME` and `--expect FILE` to test the work before recovering remaining folders.

The SSH alias moves, the tailnet checks the new device ID and group peers receive new keys.
Read the completed replacement report. In JSON, each entry in `machines` gives the previous disk’s handle in `source` and its current alias in `source_name`. Use that handle for SOURCE_HANDLE below. Recover other files with `compute ssh SOURCE_HANDLE` before expiry.

Below 90 minutes at handover, the timer extends once. With 30 minutes left, unresolved work keeps the previous lease paid at each expiry.
Use `compute keep SOURCE_HANDLE` to retain it or `compute down SOURCE_HANDLE` to end it now.

With `--end-old`, retirement follows final checks and a file saved in the last seconds can be lost.
Repeat the original command after interruption, use the reported job wait command, or select the replacement's handle for a fresh batch.
Add `--json` for handles and timings. With MCP call `compute_replace` and review the preview before setting `yes=true`.

**When a replacement stops**

Guests need login-time exchange recovery. The command checks before buying candidates and checks the winner before exchanging an existing file.
Use guests started with the current kit.

For a confirmed deleted disk, preview the original handle with `dot_bridge compute replace HANDLE --dry-run`.
A release receipt recording the machine kind allows one fresh two-hour lease. Repeat with `--yes` to buy it.
The old files, login identity, sessions and services cannot be recovered from that receipt. Restore saved work on the fresh lease.

A silent guest can return with its disk. Silence alone authorizes no purchase.

It leases nothing when `/workspace` holds entries that a copy cannot carry over. It names them with their owner.
On guests with passwordless sudo, the copy preserves numeric owners, groups, access lists and extended attributes. The source archive directory and the estimated new disk must both have enough space before purchase.
Leave the folder of a database as it is, because its container would not start with another owner.
Save the data with its own tool, such as pg_dump, and move the folder out of `/workspace`.

Correct everything on the source. A file that changes there makes the copy begin again, on the same new machine.
The new machine refuses logins, copies and jobs until its replacement is closed.

Each selected machine has its own journal. An interrupted batch keeps its selection. Independent names can proceed.
`compute replace NAME --yes` goes on. `compute down CANDIDATE --yes` gives up and leaves the source as it is.

Giving up needs a source that answers and still has its files. Otherwise the new machine can hold the only copy.
`compute down CANDIDATE --yes --skip-copy` ends it all the same.

After setup, the replacement records new entries on the winner. A conflicting entry without a matching receipt stays in place.
The winner keeps each verified entry under its original workspace name. A checked replacement takes that name in one exchange.
The installer records both names, inodes and digests on disk before the exchange.
If a save coincides with the exchange and the installer dies, a keeper restores the name, usually within milliseconds.

If both die, the next bridge service command on the reserved winner, guest login or job keeper startup checks for pending recovery.
After a restart, the same check runs at the first such opportunity once the machine is up again.
Recovery runs before the requested work. If recovery fails, commands stop and an interactive guest login warns you.
Inspect both disks before continuing.

If you use your own SSH client on a plain machine, run this command first after an interrupted exchange.

```sh
/usr/bin/python3 -IB "$HOME/.local/state/dot-bridge-cloud-worker/exchange/recover.py" recover
```

If the command fails, stop and inspect both disks before changing workspace files.

**What stays on NAME-old**

The source file `/workspace/MOVED-TO-THE-NEW-MACHINE.txt` identifies the winner by handle.
A login to the previous handle shows the destination and the latest finding.
After a clean scan, the timer checks again about 15 minutes before expiry.

Changes keep the source for another paid grant. Check `compute list` or `compute status SOURCE_HANDLE` for affected workspace entries.
Copy newer work yourself. A write after the final clean check can disappear when the lease expires.

The report lists files that it found only on `NAME-old`, and a copy command when they fit into one archive.
Name an unused destination, because the copy replaces a file that is already there.
The archive holds at most 2,000 files and about 2 GB, without containers and installed packages.

The look has limits: caches, files under 20 MB in `/tmp`, data in `/dev/shm` and everything written after it.
Back these up yourself. Keep all names for one hard-linked file under a single top-level workspace entry.

After a finished replacement, `compute replace NAME --end-old --yes` ends `NAME-old` and buys nothing.
It refuses while something lies only there: files, stopped containers or late changes. It names the changed entries in `/workspace` and counts other files or containers that do not fit the list.
Copy what you need with the printed commands and verify the saved files. Check the source handle with `compute status SOURCE_HANDLE`. Then end that machine with `compute down SOURCE_HANDLE --yes`.

After the copy, `--end-old` still refuses, because the files arrive under another name.
It also refuses when the new machine has ended or lost its disk, because the workspace then exists only on `NAME-old`.
Until you end one of them, both machines live and cost.

Before retirement, the bridge verifies the replacement disk and checks the previous workspace against the verified copy.
Edits, commits and deletions on the new machine can continue after handover.
Login keys that you added count as yours. After two replacements the answer also names an older `NAME-old`.

The output of finished jobs also stays there. Read it with `compute job log SOURCE_HANDLE JOB`.
With a replacement open, versions 0.2.1 and 0.2.2 can retire the source while it still holds the only copy.
Finish the replacement on the initiating PC before using an older version to end either lease.
Use the current version while you rely on the timer to check `NAME-old`.
A downgrade can warn about indefinite renewal on machines retained by a previous version.

## Notes for users

- `dot_bridge compute replace NAME` compares four candidates, copies the workspace with checks and gives your name to the best one.
- The machine before the replacement stays as `NAME-old` until its lease ends, and `--end-old` ends it at once.
- After a finished replacement, `compute replace NAME --end-old --yes` ends the kept machine and leases nothing.
- After that, `--end-old` refuses while something lies only on the old machine: copy it, then use `compute down SOURCE_HANDLE --yes`.
- If the new machine ends or loses its disk, `NAME-old` counts as the only copy of the workspace and is not ended unasked.
- Without sudo, a different owner or access list blocks purchase. The preview names the affected paths.
- A file that changes during a replacement starts its copy again, and the machine that you already pay for stays in use.
- `compute replace` also refuses a workspace that is too large for the new machine, with the numbers.
- While a large entry changes during a swap, the new machine needs about three times its size.
- `compute down CANDIDATE --yes` gives up an open replacement and leaves the old machine as it is.
- Independent names can resume their own replacements. Overlapping selections wait for the existing operation.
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
- Workspace copies preserve symbolic link targets, hard links within one entry, file modes and modification times.
- A file with other names outside its entry becomes a separate copy. Names inside that entry stay linked.
- Verification preserves access times on regular files and directories when the guest filesystem allows it. Reading a symbolic link can advance its access time.
- Sparse allocations are preserved on filesystems that expose data extents.
- The report lists examples of work left on the previous machine and gives a copy command when a recovery archive is available.
- To replace the same name again after a successful handover, run `compute measure NAME` first.
- If the source does not answer the initial check, it keeps its name and the report shows the lease deadline when known.
- A direct service tailnet binding keeps its original lease.
- A requested keep moves to the winner. The previous machine follows the inspection schedule unless you request a new keep there.
