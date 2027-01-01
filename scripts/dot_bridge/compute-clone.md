# Clone a lease

This version does not have `compute clone`, and the program rejects the word.
The command waits for Windows checks and paid live drills. This page describes it for those checks.

Preview the source inventory with `dot_bridge compute clone OLD --dry-run`.
This buys 4 machines when confirmed. The preview costs nothing.
Running programs, memory and sessions stay on the original machine. Start required programs on the verified clone.

Check the listed credential paths, package managers, unreadable files and external mounts.
Use `--with-secrets` to include eligible credential files. Each machine keeps its own login and network identity.
Use `--compare-to FRESH` to compare with a fresh lease of the same publication and kind.

Run `dot_bridge compute clone OLD --yes` to start.
The fastest suitable candidate stays after the other three releases are confirmed.
The copy measures available paths and stream counts. Add `--via LEASE` to measure a third lease as a hop.

Keep working during the first pass. Save changes and close writers and SSH sessions before the last pass. If a login is still open, the clone stops before that pass. Close the session and repeat the same clone command.
During the second pass the source stops active systemd timers and freezes eligible local services and cron until handover. It restores services before timers, including on a dropped control connection. Check `writers.unpaused` for inaccessible managers, system services and other writers outside this protection. Stop those writers yourself before cloning. After a hard interruption inspect the reported paused units with `systemctl status`.
A second pass copies changes. The command checks live files, enabled services and fresh logins before moving the name.
The guest router must restart on the same guest before its new login is accepted.
The active lease timer renews the original under the reported source name until you end it.
Use `dot_bridge compute down SOURCE_NAME` when you have finished with it.

Run `dot_bridge compute clone OLD --name NEW --yes` for a fork. Both names remain usable.
After interruption, repeat the same command from the initiating profile.

To cancel an open fork, run `dot_bridge compute clone OLD --name NEW --cancel`.
For a clone without a fork name, run `dot_bridge compute clone OLD --cancel`.
After publication the new disk can contain later work. Only add `--cancel-handle NEW_HANDLE` if you want to discard that disk and all its changes. Otherwise resume with `--yes`.
Cancellation checks candidate ownership, confirms releases and clears abandoned source archives. A private receipt prevents delayed transfers from reopening a cancelled copy. Open leases continue to cost until their release.

Add `--json` for candidate handles, release receipts, copy coverage and the outcome. Large reports show counts, folder sizes and up to 20 rows per reason.
Find the complete JSON on the initiating computer at `full_report`. It can contain private filenames. Delete it when finished.
Use `--full` for every row inline.
The MCP tool `compute_clone` takes `lease`, `name`, `dry_run`, `yes`, `cancel`, `cancel_handle`, `with_secrets`, `compare_to`, `via` and `full`.
It returns the same report. The purchase total counts confirmed candidates across the operation.
The report lists unconfirmed starts separately.

## Operator checks

Use a disposable source and an active lease timer. Each drill requires explicit authorization to buy four machines.
The copy drill needs apt, systemd and sudo inside the disposable guest.
It enables a test unit and marks one installed dependency manual. A successful drill removes both test changes.

Run `python tests/live_clone_copy.py --buy-four OLD` to interrupt and resume a move.
Add an unused name after OLD to exercise a fork.
Run `python tests/live_clone_cancel.py --buy-four OLD NEW` to interrupt staging and cancel.
A successful copy drill leaves the original and clone running. Inspect their names and end them when finished.

Each handle still identifies its own disk after a name moves.
A plain login can restore only the files, owners and groups available to that login.
The coverage report names skipped files, external mounts and package inventory limits.
Empty login storage and container images already on the candidate are listed as intentional omissions.
Unresolved machine identity, differing account settings or container data can block handover.
