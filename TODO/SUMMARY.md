# SUMMARY.md

⚠ **A SNAPSHOT, AND [`PROGRESS.md`](PROGRESS.md) IS THE AUTHORITY.** A session
that reads this and acts on it is reading what was true last time.

---

## 2026-12-13T03:36:46Z to 2026-12-13T04:36:53Z, cg_profile, and it ends on `TOOL-45`

| row | measured |
| --- | --- |
| Commits | this commit on `main` (`TOOL-45`) |
| Released | nothing. Installed locally into `~/bin` via `cg_profile.ps1 install` |
| Work | **`TOOL-45` done**: `scripts/cg_profile/` script, 71-case / 60-mutation suite, standalone README, and repo records |
| Driven | ⭐ **live `OpenAI.Codex` `26.1209.2770.0` via `chatgpt-desktop.exe`** on a hidden Win32 desktop (`CreateDesktopW`): 5 live cases + 1 live mutation + 66 offline cases + 59 offline mutations all green |
| Checks | `cg_profile.tests.ps1 -Live -Mutate` (`71/71`, `60/60` proved) and full 24-check gate green |
| Health | 10 open, 0 blocked |

⛔ **What the session got wrong.** The first `-Live -Mutate` run popped throwaway windows onto the
active desktop before hidden-desktop (`CreateDesktopW`) isolation was wired in, and initially
assumed Owl `ChatGPT.exe` attached to a parent console like `Claude.exe` until a direct ConPTY
probe proved it does not. Both were fixed and re-verified before closing.
