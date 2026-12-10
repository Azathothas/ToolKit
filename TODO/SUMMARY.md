# SUMMARY.md

⚠ **A SNAPSHOT, AND [`PROGRESS.md`](PROGRESS.md) IS THE AUTHORITY.** A session
that reads this and acts on it is reading what was true last time.

---

## 2026-12-10T15:40:00Z to 2026-12-10T16:50:00Z, gc_profile, and it ends on `TOOL-43`

| row | measured |
| --- | --- |
| Commits | the 47 replayed commits of gc_profile, and this one |
| Released | nothing. vps-setup runs it by path |
| Work | **`TOOL-43` done**: the move, the four fixes the fleet asked for, and six features |
| Driven | ⭐ **on four standard runtimes of two accounts**, each released and verified gone; Drive by token and by mount, put, get, fetch, the failed-join report |
| Checks | the suite; the tree rules over the new files. ⚠ The whole gate was not run: the operator asked for focused checks |
| Health | 10 open, 0 blocked |

⛔ **What the session got wrong.** The first consent URL it gave the operator belonged to an
earlier authorization round, so that click did not count and a second was needed. Its first
`up --drive-token` failed after the assign; the failure named the runtime, as designed.
