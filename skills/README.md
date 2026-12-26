# skills/

Choose a skill by task. Read the [bridge capabilities](CAPABILITIES.md) before selecting a tool.

| skill | what it is for |
| --- | --- |
| [`dot-bridge/`](dot-bridge/SKILL.md) | Run, follow up, recover or close Dot workers or opt-in Codex workers over stdio or HTTP. Check credits, assignments, file results and route evidence. |
| [`dot-bridge-operator/`](dot-bridge-operator/SKILL.md) | Inspect profiles, operate the gateway, route room or project work, review usage and logs, diagnose failures and test clients. |
| [`dot-bridge-compute/`](dot-bridge-compute/SKILL.md) | Run compute without a Dot worker. Manage leases, configurations, snapshots and container Dot workers. Join, inspect or leave a tailnet. Use tailnet ssh or scp, move files and check lease lifetime. |
| [`dot-bridge-remote/`](dot-bridge-remote/SKILL.md) | Install, update or distribute the bridge. Connect Codex or Claude Code, wire a provider or remote HTTP MCP tunnel and verify client copies. |
| [`cg-profile/`](cg-profile/SKILL.md) | Create and isolate Windows ChatGPT profiles, select a backend, set up MCP, install launchers, recover settings and verify shortcuts. |
| [`wsl-toolkit/`](wsl-toolkit/SKILL.md) | building and operating a base: the configuration, `base ensure`, grants, `base exec`, and attacking the base rather than trusting a page |
| [`wsl-toolkit-agents/`](wsl-toolkit-agents/SKILL.md) | driving Muse Code, pi and omp through herdr, from Windows and from inside the base, including the model and the effort each one starts on |
| [`stormwatch/`](stormwatch/SKILL.md) | triaging a StormWatch alert: `verify` before any kill, what each verdict allows, `mitigate`, and finding the program that restarts a loop |
| [`text-tool/`](text-tool/SKILL.md) | writing and editing files from a shell that would otherwise mangle the payload. It covers the safe channels, `--expect`, many files at once, and the `eol` mode |

⛔ **Each one stands alone.** It is handed to an agent with no other context, so it
repeats what it needs rather than pointing into this tree.

⛔ **Each one says how to get its tool and how to print its own reference.** That is
`wsl-toolkit man --no-pager`, `herdr agent --help`, `text-tool --help`,
`stormwatch.ps1 help` and `dot_bridge --help`. Each is generated from what the
executable really has, and a pasted list is wrong the day after it is written.

⚠ **No skill hardcodes a `wsl-toolkit` or herdr flag list. `text-tool/` keeps two
short ones**, the common operations and the `eol` forms. They stay because the
check below reads every `text-tool` flag in them against the program's own usage
text, so they cannot drift silently. Every other flag is left to `text-tool --help`.

⭐ **These properties are checked, not promised.** `sh scripts/common/check.sh skills`
refuses a skill whose prose links out of this directory. In fenced lines only, it
refuses a `wsl-toolkit` command the generated manual does not document, a flag
that command's form does not list there, and a `text-tool` flag its usage text
does not document.

⛔ **The command check is the one a weak agent depends on.** A capable agent reads a
refusal and recovers. A weak one runs what the page said, gets exit 2, and reports
the task as impossible.

The Windows tool reference covers [wsl-toolkit](../tools/windows/wsl-toolkit/wsl-toolkit.md). Each bridge skill includes its own command reference.
