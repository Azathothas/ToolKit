# SUMMARY.md

⚠ **A SNAPSHOT, AND [`PROGRESS.md`](PROGRESS.md) IS THE AUTHORITY.** A session
that reads this and acts on it is reading what was true last time.

---

## 2026-12-13T08:07:31Z, dot_bridge and cg_profile default identity, and it ends on `TOOL-46`

| row | measured |
| --- | --- |
| Commits | this commit on `main` (`TOOL-46`) |
| Released | nothing. Installed locally into `~/bin` (`cg_profile`, `dot_bridge`) and wired `[mcp_servers.dot_bridge]` into both profiles |
| Work | **`TOOL-46` done**: `cg_profile default` `web\Codex` identity fix (MSIX AUMID + custom-env `argv[0]`) and `scripts/dot_bridge/` multi-profile Dots + `aeon_child` bridge (5 interfaces, 25 MCP tools) |
| Driven | ⭐ **live across both signed-in profiles**: Plane 1 REST (`/tbo`, `/messaging`, `/wham/usage`), Celsius WS (`[connect, subscribe]` batch ACK), Plane 2 ASB (`ListModels` 9 models, `Prewarm` + `Attach` + `AddUserMessage`), stdio MCP (25 tools + cross-profile refusal), HTTP `/mcp` + `/v1/models` (10 models), and ACP (`initialize` + `session/new`) |
| Checks | `dot_bridge` 42/42 offline pytest + ruff/shellcheck/PSScriptAnalyzer/STE, `cg_profile.tests.ps1 -Live -Mutate` (`72/72`, `66/66` proved), and full 24/24 gate green |
| Health | 10 open, 0 blocked |

⛔ **What the session got wrong.** Early live verification caught bare ASB method names (missing `/oaiproto.codex_app_server_backend.` prefix and `inputText` vs `text` in `AddUserMessage`), a bare-object Celsius WebSocket subscribe frame (instead of a JSON-array `[connect, subscribe]` batch), and unnamed primary Dots (`display_name: ""`). All four were fixed, covered with offline tests, and re-verified live before closing.
