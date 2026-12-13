# SUMMARY.md

⚠ **A SNAPSHOT, AND [`PROGRESS.md`](PROGRESS.md) IS THE AUTHORITY.** A session
that reads this and acts on it is reading what was true last time.

---

## 2026-12-13T12:52:11Z, dot_bridge Phase 3 multi-project sessions, quota failover and analytics, and it ends on `TOOL-47`

| row | measured |
| --- | --- |
| Commits | this commit on `main` (`TOOL-47`) |
| Released | nothing. Re-installed locally into `~/bin` via `dot_bridge.ps1 install` |
| Work | **`TOOL-47` done**: persistent isolated multi-project sessions (`sessions.py`), strict ASB `(threadId, turnId)` stream isolation + EOF recovery, merged model context windows (`872000` override), quota preflight + fail-closed failover, zero-PII analytics ledger (`analytics.py`), 33 MCP tools, HTTP `/v1/projects*` + `/v1/quota` + `/v1/analytics`, ACP streaming, and CLI subcommands |
| Driven | ⭐ **live across both signed-in profiles (5/5 pass)**: `models` (9 models with `500000`/`272000` context windows + `872000` max), `quota` + `usage` (4 server sections), parallel 2-project `fanout` + turn-2 `Resume` (`model_context_window: 828400`, `dropped_cross_thread_events: 2`, 99.3% cache hit, 0% leakage, clean `ArchiveThread`), zero-PII disk audit, 33 MCP tools, and loopback HTTP gateway |
| Checks | `dot_bridge` 51/51 offline pytest + ruff/shellcheck/PSScriptAnalyzer/STE, Security Review (10/10), Deep Review (12/12), and full 24/24 repo gate green |
| Health | 10 open, 0 blocked |

⛔ **What the session got wrong.** Initial Phase 3 code allowed unbounded `fanout` batches and caller timeouts, exposed `ledger_path` on remote `GET /v1/analytics`, loaded `analytics.jsonl` under lock, froze `allow_cross_profile` in cached MCP clients, and could latch onto replayed `turnId`s or abort mid-stream recovery after partial deltas. All 10 security findings and 12 deep-review findings were fixed with regression tests and re-verified before closing.
