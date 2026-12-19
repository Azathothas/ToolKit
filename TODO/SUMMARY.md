# SUMMARY.md

[PROGRESS.md](PROGRESS.md) carries the work order.

## 2026-12-19 Bridge 0.1.17 pause fix

| Area | Result | Evidence |
| --- | --- | --- |
| Checkout | 0.1.17 assembled on main over released 0.1.16 at 06a48fa | TOOL-105 |
| Records | total 351  open 23  blocked 0  done 328 | INDEX.md |
| Documentation | 100% coverage | Package documentation check |
| Discovery | Eight agent tools. Maximum JSON tools result 8,022 bytes stdio and 8,040 bytes HTTP | Local listing measurements |
| Pause conflicts | 180-cell pause matrix and the incident fixtures pass; the released 0.1.16 fails 84 cells | `tests/test_h13_pause.py`, `tests/test_h13_pause_http.py` |
| Worker reset clock | "Try again at 7:17 AM" at 05:12:31Z reads 07:17Z; explicit Retry-After unchanged | `tests/test_h16_worker_clock.py` |
| Integration | Full suite in three shards: 6,368 passed, 26 skipped | `.tmp/t57/fix36/review/rev-0117n3.md` |
| Next | Roll out with update, then 0.1.18 (truthful help and the naming checker) and 0.2.0 | PROGRESS.md |
