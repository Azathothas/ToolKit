# SUMMARY.md

⚠ **A SNAPSHOT, AND [`PROGRESS.md`](PROGRESS.md) IS THE AUTHORITY.** A session
that reads this and acts on it is reading what was true last time.

---

## 2026-12-01T08:31:00Z to 2026-12-01T12:09:31Z, issues 46 and 47, and it ends on `HOST-09`

| row | measured |
| --- | --- |
| Elapsed | about **six hours** of wall clock, in three rounds of operator asks |
| Commits | 1 on `main` since `92b4599`, this one |
| Released | nothing. `scripts/common/host.sh` is new and no caller fetches it yet |
| Work | ⭐ **`HOST-01` and `HOST-09` done**; `HOST-02` to `HOST-08` filed for what issues 46 and 47 ask and this does not build; `HOST-10` to `HOST-14` filed from measurements |
| Driven | ⭐ **five VPSes from four providers**: applied, rebooted, applied again, and `--check --saved` exit 0 on each. Two moved from Debian 12 to 13, one from a cloud kernel to the generic one |
| Checks | shellcheck clean on `host.sh`; the gate below; guards planted on one host, each read from the process |
| Health | 12 open, 0 blocked |

⛔ **What the session got wrong.** Its first background drivers were children of a shell
that exited, so four followers died while the runs went on. The `attach` command came
from that. Two settings were first derived from values that move, and one kernel check
built a pattern that could never match. A run on each host found them, before any commit.

⚠ **What is not measured.** Ubuntu was read, not driven. One provider's own firewall
drops inbound 8022 and outbound 853, 4460 and 123, so that host keeps port 22.
