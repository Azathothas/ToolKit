# SUMMARY.md

[PROGRESS.md](PROGRESS.md) is the work order. This table covers HK1 on the Windows checkout.

## 2026-12-17 Bridge release record

| Area | Baseline | Verification |
| --- | --- | --- |
| Elapsed | 08:28:05 UTC | 08:54:03 UTC, 00:25:58 |
| Commits | `main` at `36ce790` | Same HEAD, zero commits or staged paths by HK1 |
| Work | 339 entries, 23 open and 316 done | Four record tasks complete, zero deferred or failed. 341 entries, 24 open, zero blocked and 317 done (TOOL-95 added at the operator's request) |
| Changes | Clean tracked TODO files | Four tracked records (+682, -405) and ignored RESUME.md and HK1-result.md |
| Size | 7,812 lines in the four tracked records | 8089 lines, net +277. Whole-tree size unmeasured |
| Checks | 24/25 in 119.84 s, line endings in `test_fix29_m4b.py` | 25/25 after `scripts/dot_bridge/tests/test_fix29_m4b.py` was converted to LF (the committed copy was already LF). |
| Recovery | `TOOL-91` marked open | 243 focused cases pass in 32.10 s. Issues 54, 63 and 69 closed on GitHub |
| Release | `dot-bridge-v0.1.7` published 08:26:49Z | MEASURED 2026-12-17, suite logs 5,448 passed and 26 skipped across three successful shards including the group 0 rerun. Release gate 25/25 |
| Cost | No live scoring in HK1 | No worker submissions or deployments. Network volume and fees unmeasured |
| Health | Installed uv package 0.1.6 at 08:44 UTC | Dirty shared tree. Operator rollout and pool setup require confirmation. `TOOL-87` tracks release scores. `TOOL-94` open |
