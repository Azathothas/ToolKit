# SUMMARY.md

⚠ **A SNAPSHOT, AND [`PROGRESS.md`](PROGRESS.md) IS THE AUTHORITY.** A session
that reads this and acts on it is reading what was true last time.

---

## 2026-12-01T08:31:00Z to 2026-12-01T14:46:49Z, issues 46 and 47, and it ends on `HOST-10` and `HOST-11`

| row | measured |
| --- | --- |
| Elapsed | about **six and a half hours** of wall clock, in four rounds of operator asks |
| Commits | 2 on `main` since `92b4599`, `b743083` and this one |
| Released | nothing. No caller fetches `scripts/common/host.sh` yet |
| Work | ⭐ **`HOST-01`, `HOST-09`, `HOST-10` and `HOST-11` done**; `HOST-02` to `HOST-08` filed for what issues 46 and 47 ask and this does not build; `HOST-12` to `HOST-14` open from measurements |
| Driven | ⭐ **five VPSes from four providers**: applied, rebooted, applied again, and `--check --saved` exit 0 on each. Two moved from Debian 12 to 13, one from a cloud kernel to the generic one. A kernel of our own booted on one; four blind agents worked on throwaway machines on them |
| Checks | shellcheck clean on `host.sh`; the gate below; guards planted on one host, each read from the process |
| Health | 10 open, 0 blocked |

⛔ **What the session got wrong.** Its first background drivers were children of a shell
that exited, so four followers died while the runs went on. The `attach` command came
from that. Two settings were first derived from values that move, and one kernel check
built a pattern that could never match. A run on each host found them, before any commit.
Its third comment said AMD lists Zen 5 as unaffected by TSA; AMD lists it as affected, and
`HOST-10` carries the correction. Its first throwaway VM had no swap, and a tester's Rust
build took it down for about ten minutes.

⚠ **What is not measured.** Ubuntu was read, not driven. One provider's own firewall
drops inbound 8022 and outbound 853, 4460 and 123, so that host keeps port 22. Whether
PVM clears CPU buffers before entering a guest was read from code, not tested.
