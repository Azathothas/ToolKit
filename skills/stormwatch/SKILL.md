---
name: stormwatch
description: "Triage a StormWatch alert or report on Windows, and find what keeps Microsoft Defender (MsMpEng) busy. StormWatch is a resident watchdog that finds process-spawn storms, leaked copies of a script loop, a running Defender scan and trace sessions left recording, and writes a report with the processes to stop. Use when the user shows a StormWatch notification or report, asks whether a process it names is safe to kill, says Defender or MsMpEng is using a lot of CPU, disk or fan, or asks to install, check or tune StormWatch. Do not use for malware triage: StormWatch finds load, not threats."
---

# stormwatch

StormWatch is one PowerShell script that runs as a hidden logon task on a Windows PC. It
watches for what makes Microsoft Defender use a lot of CPU, and writes a report that says
what to stop. It never kills anything by itself, unless the user turned that on.

⛔ **Never kill a pid that a report names, until `verify` says it is SAFE.** A process can
exit, and Windows then gives its pid to an unrelated process. `verify` checks that each
process is still the same one: the same pid, start time and command line.

⛔ **Never kill a process that `verify` calls OWNED, ORPHANED or PROTECTED without the
user's yes.** OWNED belongs to a running program, such as another agent session.
ORPHANED can be a background job somebody started on purpose. PROTECTED is not a script,
for example Explorer.

---

## 1. Find the tool

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File "C:\Program Files\StormWatch\stormwatch.ps1" status
```

Exit 0 and `task: Running` means that it is installed and running. The script prints its
own reference with `help`, and `README.md` beside it is the whole reference.

If it is not installed, it comes from the `Azathothas/ToolKit` repository, at
`scripts/stormwatch/`. Install it from a clone, in an elevated shell:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\stormwatch\stormwatch.ps1 install
```

`install`, `uninstall`, `diagnose` and `run` need elevation. With `gsudo` on the machine,
put `gsudo` in front of the command. Otherwise, ask the user to run it in a terminal
opened with Run as administrator. `status`, `verify` and `mitigate` need no elevation for
the user's own processes.

## 2. Triage an alert

The user usually pastes a notification, or a report path such as
`C:\Program Files\StormWatch\reports\stormwatch-20260101-120000.md`. Each report is a pair:
the `.md` for a person and the `.json` for the commands. Give either one, or `latest`.

1. **Verify.** It reads the live system and kills nothing:

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File "C:\Program Files\StormWatch\stormwatch.ps1" verify latest
   ```

   Exit 0 means nothing is left to act on: say so, and stop. Exit 1 means a finding is
   still live. Add `-Json` to read the result as data.

2. **Read each verdict.**

   | verdict | meaning | action |
   | --- | --- | --- |
   | SAFE | one of several identical copies of a script. No live process started it, and it is the same process the report saw | `mitigate` kills it |
   | ORPHANED | one script, and no live process started it. It can be a detached job | show the user its command line. With their yes, add `-IncludeOrphaned` |
   | OWNED | a running program started it, for example an agent session | ask the user, naming that program. With their yes, add `-IncludeOwned` |
   | PROTECTED | not a script interpreter | never kill it |
   | REUSED | the pid belongs to a different process now | never kill it |
   | GONE | it exited | nothing |

3. **Mitigate.** It runs `verify` again and kills only what is allowed:

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File "C:\Program Files\StormWatch\stormwatch.ps1" mitigate latest
   ```

   It kills each process with its tree, and the children forked while it dies. Exit 0
   means everything it was allowed to kill is gone. Exit 1 lists what is still alive, or
   what it left for the user to decide.

4. **Confirm.** Run `verify latest` again: every finding should be RESOLVED. Then measure
   once more, elevated, to see the load fall:

   ```powershell
   gsudo powershell -NoProfile -ExecutionPolicy Bypass -File "C:\Program Files\StormWatch\stormwatch.ps1" diagnose -NoToast
   ```

5. **Find the cause, and tell the user.** A killed loop comes back when a program
   restarts it. A report names the program above each loop. The usual cause is a tool
   that restarts a watch loop without stopping the old copy: an agent's background
   monitor, a scheduled task or a terminal profile.
   - **The fix belongs in the loop:** one instance at a time, with a pid file that a
     new start replaces, and an exit when its parent is gone.
   - **Second, fewer processes on each pass:** one `jq` over many, and shell built-ins
     over `sed`, `tr` and `cut` on one line.

## 3. What each finding means

| kind | what it found | what usually fixes it |
| --- | --- | --- |
| `leak` | two or more identical copies of a script, with no live parent | `mitigate`, then the single-instance fix in the loop |
| `spawn` | more process starts a second than the threshold, grouped by the script behind them | stop or slow that script. Its owner is named |
| `scan` | a Defender scan is running | let it finish, or cancel it with `MpCmdRun.exe -Scan -Cancel` from the Defender folder in Program Files |
| `trace` | a `WPR_initiated_*` trace session left recording | `mitigate` stops it with `logman stop NAME -ets` |
| `files` | Defender is scanning files, and nothing above explains it | the report lists the top files and the programs that write them. Fix that program; exclude a folder only as a last resort |

## 4. Why folder exclusions do not help with this

Defender inspects every process when it starts. A folder exclusion skips scans of the
files in that folder. It does not skip the inspection of a process that starts from it.
The scan CPU limit applies to scheduled scans only. So for a process storm, removing the
storm is the fix, and an exclusion only lowers protection.

⚠ A script in Git Bash, MSYS2 or Cygwin starts a new Windows process for each `$(...)`,
each pipe stage and each external command. A loop that is cheap on Linux can start
hundreds of processes a second here.

## 5. Settings

`config.json` in the install folder. The watchdog reads it when it starts, so restart
the task after a change:

```powershell
gsudo powershell -NoProfile -Command "Stop-ScheduledTask StormWatch; Start-ScheduledTask StormWatch"
```

The keys people change: `DefenderCpuPct` (100, percent of one core), `SpawnRatePerSec`
(60), `OrphanMinAgeMin` (10), `OrphanIgnore` (regular expressions on a command line that
is never flagged), `CooldownMin` (30), `NtfyUrl` (an ntfy topic for phone alerts), and
`AutoKillOrphans` (false). `README.md` in the install folder lists them all.
