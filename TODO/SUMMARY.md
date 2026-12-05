# SUMMARY.md

⚠ **A SNAPSHOT, AND [`PROGRESS.md`](PROGRESS.md) IS THE AUTHORITY.** A session
that reads this and acts on it is reading what was true last time.

---

## 2026-12-05T10:20:13Z to 2026-12-05T10:45:08Z, StormWatch, and it ends on `TOOL-42`

| row | measured |
| --- | --- |
| Elapsed | about half an hour in this tree, after about two hours finding the cause on the operator's PC |
| Commits | 1 on `main` since `dbaff9e`, this one |
| Released | nothing. No caller fetches `scripts/stormwatch/` |
| Work | ⭐ **`TOOL-42` done**: the script, its suite, its README and the standalone skill |
| Driven | ⭐ **on the operator's PC**: two leaked forking loops found, verified SAFE, killed with their forked children, and verified GONE. The suite 44 of 44 under PowerShell 7 and under Windows PowerShell 5.1 |
| Checks | PSScriptAnalyzer clean on both files with the gate's two exclusions; the gate below |
| Health | 10 open, 0 blocked |

⛔ **What the session got wrong.** Its first `verify` called Explorer SAFE; the run stopped
there, and nothing was killed. Its first live `mitigate` killed one of the operator's own
processes, a detached PowerShell monitor in notify-only mode, because one orphaned script
was taken for a leak. Both rules are fixed and each is a case. Earlier, while finding the
cause, it left a Defender performance recording running for five minutes before it stopped it.

⚠ **What is not measured.** The notification's click was not seen: it was shown, and no
error was logged. WMI's process-start events at thousands a second may drop some, so the
rate is a lower bound. Nothing inside WSL is watched.
