# SUMMARY.md

⚠ **A SNAPSHOT, AND [`PROGRESS.md`](PROGRESS.md) IS THE AUTHORITY.** A session
that reads this and acts on it is reading what was true last time.

---

## 2026-12-13T20:59:53Z, dot_bridge Phase 4B + cg_profile hardening, and it ends on `TOOL-48`

| row | measured |
| --- | --- |
| Commits | this commit on `main` (`TOOL-48`, plus open follow-ups `TOOL-49`, `TOOL-50`, `TOOL-51`) |
| Released | nothing. Re-installed `dot_bridge`, `dot_executor`, and `cg_profile` in `~/bin`; updated `dot-bridge` skill |
| Work | **`TOOL-48` done**: Plane 3 loopback `exec-server` recorder/guardrails (`dot_bridge exec`, `dot_executor`), dynamic max-context (`872000 -> 828400`) and `effort="medium"` defaults, HTTP/2 + dynamic Desktop/CLI version & IANA TZ, OAuth/HTTP/redaction hardening, 38 core MCP tools + gated `dot_supervise`, and `cg_profile` `plan_active_until` + `chatgpt_account_id` collision warnings |
| Driven | ⭐ **live verified**: Desktop `26.1209.5187.0`, `Asia/Kathmandu`, `http2_available: true`, `plan_active_until` parity across both profiles, default `effort: medium` + `872000 -> 828400`, and `dot_bridge exec wrap --print-wiring` |
| Checks | `dot_bridge` 417 passed (14 POSIX-only skipped) + ruff clean, `cg_profile` 73 cases (68 offline passed, 5 live skipped), Security (7/7), Deep (12/12), Live (2/2), and full 24/24 repo gate green |
| Health | 13 open, 0 blocked |

⛔ **What the session got wrong.** Initial Phase 4B code omitted WebSocket `Origin` rejection and JSON-RPC batch/binary frame policy checks in `exec_proxy.py`, used a 5-method `--read-only-fs` denylist instead of an explicit allowlist, double-expanded `--context-window default` in `sessions.py`/`delegate.py`, and dropped `id_token` `chatgpt_subscription_active_until` during claim merging. All 7 security and 12 deep-review items were fixed with regression tests and re-verified before closing.
