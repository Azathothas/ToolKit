# stormwatch

A resident watchdog for Windows. It finds what keeps Microsoft Defender busy, says
what to stop, and checks that a process is still safe to stop before anything kills it.

⚠ **Windows only.** The notification needs Windows PowerShell 5.1, which every Windows
has. `run`, `install`, `uninstall` and `diagnose` need an elevated shell.

---

## Read this first if a StormWatch notification sent you here

1. Open the report the notification names. It is a pair in the install folder's
   `reports` folder: `stormwatch-STAMP.md` for a person and `stormwatch-STAMP.json` for
   the commands below.
2. ⛔ **Never kill a pid from the report directly.** A process can exit, and Windows gives
   its pid to a new process. Run `verify` first:

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File "C:\Program Files\StormWatch\stormwatch.ps1" verify latest
   ```

3. Read the verdict of each finding and each process, from the table below.
4. ⭐ Kill only what `verify` calls SAFE, with `mitigate`. It runs `verify` again itself and
   kills nothing else:

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File "C:\Program Files\StormWatch\stormwatch.ps1" mitigate latest
   ```

5. Find what started the loop, and fix it there. A loop that a program restarts comes
   back after every kill and every reboot.

| verdict | what it means | what to do |
| --- | --- | --- |
| SAFE | one of several identical copies of a script. It is the same process the report saw, it still runs, and no live process started it | `mitigate` kills it |
| ORPHANED | one script with no live process that started it. A detached background job looks the same | read its command line, then `mitigate -IncludeOrphaned` if it is a stray |
| OWNED | a running program, such as an agent session or a terminal, started it | stopping it ends work that program does. Ask the person who runs it, then `mitigate -IncludeOwned` |
| PROTECTED | not a script interpreter: Explorer, a service, an application | never killed, by any flag |
| REUSED | a different process now has that pid | nothing. ⛔ Never kill it |
| GONE | it exited | nothing |

A finding is SAFE TO KILL, ORPHANED or OWNED from its worst process, and RESOLVED when
nothing in it still runs. `verify` exits 1 while a finding is still live, and 0 when
nothing is left.

---

## Why Defender gets busy

⛔ **Defender inspects every process that starts.** A folder exclusion does not change
that, and the scan CPU limit applies to scheduled scans only.

So a script loop that starts many short processes costs Defender CPU on every one.
Git Bash, MSYS2 and Cygwin make this common: each `$(...)`, each pipe stage and each
`grep`, `sed`, `jq` or `tr` is a new Windows process. What is free on Linux costs a fork
emulation and an inspection here. Task Manager then shows only `MsMpEng.exe`.

⚠ **The usual cause is a leak, not one loop.** A tool restarts a watch loop, and the old
copy keeps running with nobody reading its output. Each restart adds a copy. Duplicated
copies with no live parent are the signature StormWatch looks for.

---

## What it watches

| check | how often | what trips it |
| --- | --- | --- |
| Defender's CPU | every `IntervalSec` | `MsMpEng` above `DefenderCpuPct` percent of one core, averaged over `DefenderWindowSec` |
| process starts | a 10 s sample every `SpawnCheckEveryMin` | more than `SpawnRatePerSec` starts a second |
| leaked copies | every `OrphanCheckEveryMin` | `OrphanMinCopies` identical interpreter command lines, older than `OrphanMinAgeMin`, with no live parent |
| trace sessions | every `TraceCheckEveryMin` | a `WPR_initiated_*` session seen on two checks in a row |

When one trips, it measures everything once. That takes about 20 s, and 30 s more for a
Defender scan trace when nothing else explains the load. It writes the report pair. It
alerts in three ways:

- a Windows notification that opens the report;
- an Application event, source `StormWatch`, event 1000;
- an ntfy message, when `NtfyUrl` is set.

The same finding alerts once in `CooldownMin`.

Its own cost is about 0.5 percent of one core and about 140 MB, at below-normal
priority. ⭐ It runs as one instance: a second one exits at once.

### How it tells a leaked copy from a live one

- **A script interpreter only.** `bash`, `sh`, `node`, `python`, `pwsh`, `powershell`,
  `cmd` and a few more. Anything else is PROTECTED.
- **No live parent.** For a native process, its parent is gone, or the pid now holds a
  younger process.
- ⚠ **For an MSYS process, its own process table decides.** Git Bash starts each program
  through a short stub, so the Windows parent of almost every MSYS process is gone. The
  table comes from `ps.exe -el` beside `bash.exe`. A parent pid of 1 means that a native
  program started it. A parent pid not in the table means the parent is gone.
- **Duplicates.** Two or more identical command lines make a leak finding, and only those
  are SAFE.

A spawn finding names the script process each start comes from. It also names the
program above it, for example an agent session. Its targets are only the scripts that
carry at least a quarter of `SpawnRatePerSec`.

---

## Commands

| command | what it does | elevated |
| --- | --- | --- |
| `install` | copies the script and this page to `C:\Program Files\StormWatch` (or `-Destination DIR`), writes `config.json` if there is none, and registers and starts the logon task `StormWatch` | yes |
| `uninstall` | removes the task and stops the watchdog of this folder. A watchdog that runs from another folder is named and left running. The folder and its reports stay | yes |
| `status` | the task state, the newest reports and the last log lines. Exit 1 when the task is not running | no |
| `diagnose` | measures once now, writes a report pair, and shows a notification. Prints both paths | yes |
| `verify REPORT` | checks every process in a report against the live system, and kills nothing | no |
| `mitigate REPORT` | kills what `verify` calls SAFE, with each one's process tree and the children forked while it dies. `-IncludeOrphaned` and `-IncludeOwned` widen it. A target it did not stop is listed as `skipped` with a reason: `already_gone`, `pid_reused`, `not_stopped` or `not_verified` | no, for your own processes |
| `run` | the resident loop that the task runs | yes |
| `test-toast` | shows a test notification | no |

`REPORT` is a report's `.json`, its `.md`, or the word `latest`. `-Json` prints one JSON
document for `status`, `diagnose`, `verify` and `mitigate`. `-NoToast` turns the
notification off for one command.

Exit codes: 0 done, or nothing left to act on. 1 failed, or a finding is still live.
2 could not run: a bad argument, not Windows, or not elevated where it must be.

## Install

From a clone of this repository, in an elevated shell:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\stormwatch\stormwatch.ps1 install
```

⚠ **The install folder is in Program Files on purpose.** The task runs elevated, so its
script must sit where only an administrator can change it. A copy in the user's own
folders could be changed by any program the user runs.

The task starts at logon, hidden, at below-normal priority. It restarts after a failure,
with no time limit. Run `install` again to update: it keeps `config.json`.

## Settings

`config.json` in the install folder. A key that is absent takes its default, and the
watchdog reads the file when it starts.

| key | default | what it sets |
| --- | --- | --- |
| `IntervalSec` | 15 | seconds between two readings of Defender's CPU |
| `DefenderCpuPct` | 100 | percent of one core that trips a diagnosis |
| `DefenderWindowSec` | 180 | the window that percent is averaged over |
| `SpawnRatePerSec` | 60 | process starts a second that make a storm |
| `SpawnSampleSec` | 15 | length of the spawn sample inside a diagnosis |
| `SpawnCheckEveryMin` | 10 | minutes between two routine spawn samples |
| `OrphanCheckEveryMin` | 2 | minutes between two leak checks |
| `OrphanMinCopies` | 2 | identical orphaned command lines that make a leak |
| `OrphanMinAgeMin` | 10 | minutes an orphan must have run before it counts |
| `OrphanIgnore` | none | regular expressions on a command line that is never flagged |
| `TraceCheckEveryMin` | 15 | minutes between two trace-session checks |
| `DefenderTraceSec` | 30 | length of the Defender scan trace |
| `CooldownMin` | 30 | minutes before the same finding alerts again |
| `AutoKillOrphans` | false | kill leaked copies at once instead of only reporting them |
| `NtfyUrl` | empty | an ntfy topic URL to post each alert to. Use a topic nobody can guess |
| `ReportRetentionDays` | 14 | days a report is kept |

## Files

| path, under the install folder | what it is |
| --- | --- |
| `stormwatch.ps1`, `README.md` | the script and this page |
| `config.json` | the settings |
| `reports\stormwatch-STAMP.md` and `.json` | one pair for each diagnosis |
| `stormwatch.log` | what the watchdog did, rotated at 5 MB |
| `state.json` | when each finding last alerted |

## Limits

- It sees what runs on this machine, in every session the user can see. It does not see
  inside WSL distributions.
- A process-start sample uses WMI. A storm of thousands of starts a second can lose
  events, so the rate it reports is a lower bound.
- It finds a loop and the program that started it. It cannot say why that program
  restarts the loop. The fix belongs in that program.

## Tests

```powershell
pwsh -NoProfile -File scripts/stormwatch/tests/stormwatch.tests.ps1
```

Each case reads built process tables and kills nothing. The command cases run the
script as its own process. It exits 0 when every case passes, 1 when one fails, and 2
when it cannot run.
