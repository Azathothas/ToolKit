# INDEX.md

Every entry, one line each, sorted by id. This is a **list**, not a log and not
an order. ⛔ The work order lives in [`PROGRESS.md`](PROGRESS.md) and nowhere
else.

⛔ **The counts below are checked, not typed.** `scripts/common/check-record.sh`
asserts that they agree with the rows, that every row has an entry and every
entry a row, and that no status disagrees between the two. It runs as a gate.

The record check compares the work order with these rows. Closed items can name only done
entries. An open item with entry references must name at least one unfinished entry.

---

## Counts

```text
total 369  open 28  blocked 0  done 341
```

| priority | open | blocked | done | total |
| --- | --- | --- | --- | --- |
| P0 | 0 | 0 | 12 | 12 |
| P1 | 8 | 0 | 136 | 144 |
| P2 | 13 | 0 | 154 | 167 |
| P3 | 7 | 0 | 39 | 46 |
| **all** | **28** | **0** | **341** | **369** |

---

## Entries

| id | pri | eff | status | title | file |
| --- | --- | --- | --- | --- | --- |
| BSD-01 | P1 | M | done | Run a BSD userland from Windows, with the least friction that works | [`bsd.md`](bsd.md) |
| BSD-02 | P3 | S | done | Whether the other three BSDs can be run, not merely built | [`bsd.md`](bsd.md) |
| BSD-03 | P1 | M | done | A BSD userland an agent can actually reach, from the tool it already runs | [`bsd.md`](bsd.md) |
| DOC-01 | P2 | S | done | A `binfmt_misc` check for the podman machine on WSL2 | [`tooling.md`](tooling.md) |
| DOC-02 | P2 | S | done | The tree broke its own character rule in 164 places | [`docs.md`](docs.md) |
| DOC-03 | P2 | S | done | Seventeen sentences had two homes | [`docs.md`](docs.md) |
| DOC-04 | P1 | S | done | The template skeletons go, and TODO/ becomes the shape the model names | [`docs.md`](docs.md) |
| DOC-05 | P1 | M | done | `docs/AGENTS.md`, and what `README.md` is for | [`docs.md`](docs.md) |
| DOC-06 | P1 | M | done | The documents carry the story of their own fixes | [`docs.md`](docs.md) |
| DOC-07 | P2 | S | done | There are two AGENTS.md files | [`docs.md`](docs.md) |
| DOC-08 | P2 | L | done | The live pages carry dated measurements and the story of their own work again | [`docs.md`](docs.md) |
| DOC-09 | P2 | M | done | The methodology is a month behind TEMPLATE | [`docs.md`](docs.md) |
| DOC-10 | P1 | S | done | The record carries history, a findings list and every session's measurements | [`docs.md`](docs.md) |
| DOC-11 | P3 | S | done | Lessons the old record held have no live page | [`docs.md`](docs.md) |
| DOC-12 | P3 | S | done | The muse-code guide starts an agent named `muse` and then prompts `work` | [`docs.md`](docs.md) |
| DOC-13 | P3 | S | done | The router and the rules count the release and CI wrong | [`docs.md`](docs.md) |
| DOC-14 | P2 | M | done | The skills tell an agent things the tool does not do | [`docs.md`](docs.md) |
| DOC-15 | P3 | S | done | The consumer register misses one consumer and describes another's call wrongly | [`docs.md`](docs.md) |
| DOC-16 | P3 | S | done | Two configuration examples in the manual are refused as whole files | [`docs.md`](docs.md) |
| HOST-01 | P2 | L | done | A server is set up by hand | [`host.md`](host.md) |
| HOST-02 | P3 | M | open | host.sh has no rootless mode | [`host.md`](host.md) |
| HOST-03 | P3 | L | open | host.sh converges only apt and systemd hosts | [`host.md`](host.md) |
| HOST-04 | P2 | M | open | A blank second disk stays unformatted | [`host.md`](host.md) |
| HOST-05 | P2 | L | open | The agent's own environment is still set up by hand | [`host.md`](host.md) |
| HOST-06 | P2 | M | open | A build can starve the agents beside it | [`host.md`](host.md) |
| HOST-07 | P3 | M | open | A host cannot measure its own memory settings | [`host.md`](host.md) |
| HOST-08 | P3 | S | open | host.sh installs through its own helpers, not bootstrap.sh's table | [`host.md`](host.md) |
| HOST-09 | P2 | M | done | An agent host has no disposable instances | [`host.md`](host.md) |
| HOST-10 | P2 | S | done | CPU mitigations a guest cannot rule out cost up to six times on a system call | [`host.md`](host.md) |
| HOST-11 | P3 | S | done | auditd's syscall rules slow every system call | [`host.md`](host.md) |
| HOST-12 | P3 | M | open | Incus VMs under nested KVM fault pages four times slower than a microVM | [`host.md`](host.md) |
| HOST-13 | P2 | L | open | Hosts without nested virtualisation cannot run a VM | [`host.md`](host.md) |
| HOST-14 | P3 | S | open | --check misses what another tuning script left behind | [`host.md`](host.md) |
| HOST-15 | P2 | S | done | A provider's cloud-init rewrites what host.sh converged | [`host.md`](host.md) |
| HOST-16 | P3 | S | done | A host has no telemetry beyond traffic counters | [`host.md`](host.md) |
| HOST-17 | P2 | S | done | Host keys and account keys are not post-quantum | [`host.md`](host.md) |
| HOST-18 | P3 | S | done | A host for someone else cannot be converged before its owner has a key | [`host.md`](host.md) |
| HOST-19 | P2 | S | done | Dropping --incus fails unit firewall on its own route rule | [`host.md`](host.md) |
| HOST-20 | P2 | M | done | A host cannot run the patched Tailscale, nor roll back from it in one run | [`host.md`](host.md) |
| TOOL-01 | P1 | M | done | A record checker, so the counts cannot disagree with the rows | [`tooling.md`](tooling.md) |
| TOOL-02 | P1 | S | done | One command that runs the whole local gate | [`tooling.md`](tooling.md) |
| TOOL-03 | P0 | S | done | `git-sync.ps1` bound a gate string to the author identity | [`tooling.md`](tooling.md) |
| TOOL-04 | P1 | M | done | Two rules the conventions state and nothing checked | [`tooling.md`](tooling.md) |
| TOOL-05 | P1 | S | done | `check-remote-items` reported red for an item that only needed reading | [`tooling.md`](tooling.md) |
| TOOL-06 | P1 | S | done | `check-gate.ps1` skipped six checks on the host it exists for | [`tooling.md`](tooling.md) |
| TOOL-07 | P2 | M | done | The helpers `Azathothas/TEMPLATE` is dropping move here | [`tooling.md`](tooling.md) |
| TOOL-08 | P1 | S | done | The CI step that parses the workflows had never parsed one | [`tooling.md`](tooling.md) |
| TOOL-09 | P1 | S | done | `check-docs.ps1` collapsed `..` with a regex that matches `..` | [`tooling.md`](tooling.md) |
| TOOL-10 | P1 | S | done | `check-no-secrets.ps1` could not match a Windows home path at all | [`tooling.md`](tooling.md) |
| TOOL-11 | P1 | S | done | CI does not run Windows PowerShell 5.1, which is where every P0 has been | [`tooling.md`](tooling.md) |
| TOOL-12 | P2 | S | done | Nothing checks that a published release can be consumed | [`tooling.md`](tooling.md) |
| TOOL-13 | P1 | L | done | The gate took thirteen minutes, and half of it was comparing two copies of every rule | [`tooling.md`](tooling.md) |
| TOOL-14 | P2 | L | done | The last six shell pairs become one program, and `check-twins` goes | [`tooling.md`](tooling.md) |
| TOOL-15 | P1 | M | done | The rule that could only ever speak after the fact | [`tooling.md`](tooling.md) |
| TOOL-16 | P2 | M | done | Evidence that evaporates with the session | [`tooling.md`](tooling.md) |
| TOOL-17 | P1 | L | done | The suite that could not have caught any of them | [`tooling.md`](tooling.md) |
| TOOL-18 | P1 | S | done | The row of the counts that was typed | [`tooling.md`](tooling.md) |
| TOOL-19 | P1 | M | done | The instrument that proves the guards had stopped proving three of them | [`tooling.md`](tooling.md) |
| TOOL-20 | P1 | S | done | The check for the endings could never once have failed | [`tooling.md`](tooling.md) |
| TOOL-21 | P2 | S | done | The sanctioned way to commit on Windows could not name two files | [`tooling.md`](tooling.md) |
| TOOL-22 | P1 | S | done | the runtime column had never once produced an answer | [`tooling.md`](tooling.md) |
| TOOL-23 | P1 | S | done | The bundle rule rebuilt the products it was meant to compare | [`tooling.md`](tooling.md) |
| TOOL-24 | P1 | S | done | The gate printed a check that could not run as a pass | [`tooling.md`](tooling.md) |
| TOOL-25 | P1 | S | done | The secrets rule could not see a Windows home path | [`tooling.md`](tooling.md) |
| TOOL-26 | P1 | S | done | The job that proves every guard cannot finish the table it proves | [`tooling.md`](tooling.md) |
| TOOL-27 | P2 | M | done | The Claude desktop app runs one account per user, and a second instance shares everything with the first | [`tooling.md`](tooling.md) |
| TOOL-28 | P2 | S | done | A carriage return inside a line passes the control-bytes rule | [`tooling.md`](tooling.md) |
| TOOL-29 | P1 | S | done | `PROGRESS.md` grew to 2,776 lines and no check fired | [`tooling.md`](tooling.md) |
| TOOL-30 | P1 | S | done | The docs check's cited-path rule never ran, and it carried another project's rules | [`tooling.md`](tooling.md) |
| TOOL-31 | P3 | S | done | The gate's documented time is 30 seconds, and it takes minutes | [`tooling.md`](tooling.md) |
| TOOL-32 | P2 | M | done | A workflow's own shell has no case | [`tooling.md`](tooling.md) |
| TOOL-33 | P2 | S | done | A Go case that passes only on Windows can reach `main`, because the Linux checks are run by hand | [`tooling.md`](tooling.md) |
| TOOL-34 | P2 | S | done | A PowerShell runner that cannot run can still exit 1 | [`tooling.md`](tooling.md) |
| TOOL-35 | P3 | S | done | The gate's own list says the analyzer covers `scripts/` alone | [`tooling.md`](tooling.md) |
| TOOL-36 | P3 | S | done | A changelog stamp later than the clock passes the gate | [`tooling.md`](tooling.md) |
| TOOL-37 | P3 | S | done | A nightly whose upload fails loses the whole prerelease | [`tooling.md`](tooling.md) |
| TOOL-38 | P3 | M | done | The skills check never matches a text-tool call by its full path, and checks no `wsl-toolkit` flag | [`tooling.md`](tooling.md) |
| TOOL-39 | P1 | L | done | CI takes 23 minutes and a push up to 44, and a mutation row can be proved by a sibling's failure | [`tooling.md`](tooling.md) |
| TOOL-40 | P3 | L | done | Each mutation row's cost tracks the size of one 57k-line package and its serial tests | [`tooling.md`](tooling.md) |
| TOOL-41 | P2 | S | done | One connection reset in herdr's build fails a whole release | [`tooling.md`](tooling.md) |
| TOOL-42 | P2 | M | done | Defender holds several cores for days, and nothing names the loop behind it | [`tooling.md`](tooling.md) |
| TOOL-43 | P2 | L | done | Colab runtimes are driven from a tool that lives outside this tree, and four of its gaps cost the fleet | [`tooling.md`](tooling.md) |
| TOOL-44 | P2 | L | done | gc_profile gives a GPU or TPU runtime none of what a CPU runtime gets, and two refusals cost the account | [`tooling.md`](tooling.md) |
| TOOL-45 | P2 | M | done | The ChatGPT/Codex desktop app runs one account per user, and `--user-data-dir` alone still shares `~/.codex` and `%APPDATA%\Codex` | [`tooling.md`](tooling.md) |
| TOOL-46 | P2 | L | done | `cg_profile default` splits Owl userData from Start Menu, and local sessions have no multi-profile bridge to ChatGPT Dots or `aeon_child` subagents | [`tooling.md`](tooling.md) |
| TOOL-47 | P2 | L | done | `dot_bridge` lacks isolated multi-project sessions, model context windows, quota-aware failover, and zero-PII usage analytics | [`tooling.md`](tooling.md) |
| TOOL-48 | P2 | L | done | `dot_bridge` and `cg_profile` need Plane 3 local executor recording/guardrails, dynamic max-context/effort defaults, HTTP/2 hardening, and plan-expiry/collision diagnostics | [`tooling.md`](tooling.md) |
| TOOL-49 | P2 | M | open | `dot_bridge` has no mutation plants in `tools/repo/mutations.json` and no scrubbed SHA-256 contract fixtures (`dot_bridge doctor --contract`) | [`tooling.md`](tooling.md) |
| TOOL-50 | P2 | M | open | `dot_bridge` lacks persistent cross-profile rest-window broker state, retry-budget damping, and `/v1/messages` plus `/healthz?deep=1` parity on `serve` | [`tooling.md`](tooling.md) |
| TOOL-51 | P3 | S | open | `tools/check/internal/checks/secrets.go` lacks expanded credential-shape sync and a dated pin-expiry check | [`tooling.md`](tooling.md) |
| TOOL-52 | P2 | M | done | `dot_bridge` cannot serve the full Codex model catalog as a native ChatGPT/Codex desktop provider over Dots-only quota | [`tooling.md`](tooling.md) |
| TOOL-53 | P2 | L | done | Native Codex provider over Dots-only quota lacks Responses API tool-call bridging, per-thread context isolation, and managed `cg_profile` gateway lifecycle | [`tooling.md`](tooling.md) |
| TOOL-54 | P1 | S | open | Protect MCP observers, inputs and project state: live observer, fanout and generation runs | [`tooling.md`](tooling.md) |
| TOOL-55 | P1 | L | open | Recover background workers and deliver results across hosts | [`tooling.md`](tooling.md) |
| TOOL-56 | P1 | L | open | Install and verify the bridge for Codex and both Claude tabs | [`tooling.md`](tooling.md) |
| TOOL-57 | P1 | XL | done | dot_bridge worker plane: direct model/effort/context workers on Dot quota | [`tooling.md`](tooling.md) |
| TOOL-58 | P2 | M | open | dot_bridge worker plane: Desktop acceptance and the remaining gaps | [`tooling.md`](tooling.md) |
| TOOL-59 | P1 | L | done | Install a self-contained bridge with `uv tool install` | [`tooling.md`](tooling.md) |
| TOOL-60 | P1 | L | done | Generate and check the bridge and profile references and skills | [`tooling.md`](tooling.md) |
| TOOL-61 | P0 | L | done | Run MCP calls concurrently and drain work before gateway updates | [`tooling.md`](tooling.md) |
| TOOL-62 | P1 | M | done | Authenticate remote MCP in fresh shells and limit default access | [`tooling.md`](tooling.md) |
| TOOL-63 | P0 | L | done | Resolve model aliases once and protect login refresh and room retries | [`tooling.md`](tooling.md) |
| TOOL-64 | P1 | M | done | Count usage once and retain partial measurements | [`tooling.md`](tooling.md) |
| TOOL-65 | P1 | M | done | Preview profile setup and restrict install to the selected profile | [`tooling.md`](tooling.md) |
| TOOL-66 | P0 | XL | done | Close the 54 wave 1 findings across the bridge and profile | [`tooling.md`](tooling.md) |
| TOOL-67 | P1 | XL | done | Recover interrupted requests and report Dot limits accurately (RES) | [`tooling.md`](tooling.md) |
| TOOL-68 | P2 | L | done | Support worker questions, steering and local `fleet` commands (F13) | [`tooling.md`](tooling.md) |
| TOOL-69 | P1 | L | done | Validate multimedia and scope uploaded files (A) | [`tooling.md`](tooling.md) |
| TOOL-70 | P1 | L | done | Carry media through worker turns and recover generated images (B) | [`tooling.md`](tooling.md) |
| TOOL-71 | P1 | L | done | Transfer binary MCP inputs and capture managed outputs (C) | [`tooling.md`](tooling.md) |
| TOOL-72 | P1 | L | done | Preserve media in Chat and Responses history and output (D) | [`tooling.md`](tooling.md) |
| TOOL-73 | P2 | L | done | Translate Anthropic Messages and token counts (E) | [`tooling.md`](tooling.md) |
| TOOL-74 | P2 | L | done | Keep conversation affinity in an opt-in Dot account pool (F) | [`tooling.md`](tooling.md) |
| TOOL-75 | P2 | L | done | Attribute usage and hedge slow first output on request (G) | [`tooling.md`](tooling.md) |
| TOOL-76 | P2 | M | done | Validate room tool batches and explicit attachments (H) | [`tooling.md`](tooling.md) |
| TOOL-77 | P2 | M | done | Exercise clients offline with an echo plane (I) | [`tooling.md`](tooling.md) |
| TOOL-78 | P2 | M | done | Report credential age and offer idle refresh (J) | [`tooling.md`](tooling.md) |
| TOOL-79 | P2 | L | done | Integrate the media routes and verify installed references (K) | [`tooling.md`](tooling.md) |
| TOOL-80 | P2 | M | done | Show cloud release state and preserve checkpoints before slot reuse | [`tooling.md`](tooling.md) |
| TOOL-81 | P2 | M | open | Verify a public bridge release tag from a clean container | [`tooling.md`](tooling.md) |
| TOOL-82 | P0 | L | done | Report partial batches and guard exports, close and cold uploads (QA2fix) | [`tooling.md`](tooling.md) |
| TOOL-83 | P2 | L | done | Review the integrated bridge twice per scope | [`tooling.md`](tooling.md) |
| TOOL-84 | P1 | M | open | Restore proxy and certificate settings in managed SSH sessions | [`tooling.md`](tooling.md) |
| TOOL-85 | P1 | S | open | Refresh and verify the named cloud worker configuration | [`tooling.md`](tooling.md) |
| TOOL-86 | P2 | L | done | Package the managed VM keeper and verify recovery | [`tooling.md`](tooling.md) |
| TOOL-87 | P2 | M | open | Repeat the blind MCP client trial on the reviewed build (round 3) | [`tooling.md`](tooling.md) |
| TOOL-88 | P1 | L | done | Fix the first external user's reports and the round 3 to 5 findings | [`tooling.md`](tooling.md) |
| TOOL-89 | P1 | L | done | Fix the 0.1.2 review and trial findings and GitHub issues 65 to 69 | [`tooling.md`](tooling.md) |
| TOOL-90 | P1 | L | done | Fix the 0.1.3 trial findings and accept the credentials external users have | [`tooling.md`](tooling.md) |
| TOOL-91 | P1 | L | done | Survive owner loss, reconcile uncertain submissions and add opt-in headless Local Work | [`tooling.md`](tooling.md) |
| TOOL-92 | P1 | L | done | Integrate worker recovery, gateway, client and usage fixes for 0.1.6 | [`tooling.md`](tooling.md) |
| TOOL-93 | P1 | L | done | Integrate assignment controls, file delivery and gateway recovery for 0.1.7 | [`tooling.md`](tooling.md) |
| TOOL-94 | P2 | XL | open | Local Dot workers that run inside the bridge, reached by official MCP and ACP only, with a live viewer | [`tooling.md`](tooling.md) |
| TOOL-95 | P1 | M | done | Attribute every gateway token to its credit pool | [`tooling.md`](tooling.md) |
| TOOL-96 | P1 | L | done | Integrate outage recovery, self-healing state, scorer fixes and reporter fixes for 0.1.8 | [`tooling.md`](tooling.md) |
| TOOL-97 | P1 | L | done | Integrate the 0.1.8 scorer findings for 0.1.9: delivery state, account-aware default model, attachment copies, recovery and batch advice | [`tooling.md`](tooling.md) |
| TOOL-98 | P1 | L | done | Integrate the 0.1.9 scorer and CLI audit findings for 0.1.10: default-model retry, file copies, recovery metadata, environment cleanup, model and compute CLI | [`tooling.md`](tooling.md) |
| TOOL-99 | P1 | L | done | Integrate the 0.1.10 scorer and CLI audit findings for 0.1.11: executable next calls, model-selection provenance, adopter reads, account default model, models defaults validation, compute coverage, pool and config lists, tools/list headroom | [`tooling.md`](tooling.md) |
| TOOL-100 | P1 | L | done | Integrate the 0.1.11 scorer findings for 0.1.12: ordered replay of every accepted request, queue-time model selection, effective outcomes, recovery reads, compact replies with decision fields, fork capacity, export acknowledgement and batch labels | [`tooling.md`](tooling.md) |
| TOOL-101 | P1 | L | done | Integrate the 0.1.12 scorer findings for 0.1.13: zone-less reset backoff with a single probe, bounded idle forks with a safe GC, broken file answers caught at completion, smaller capabilities | [`tooling.md`](tooling.md) |
| TOOL-102 | P1 | L | done | Safe Windows update and repair (issue #144), gateway autostart with a self-disabling health check, and the shared-skill warning naming its source (issue #142) | [`tooling.md`](tooling.md) |
| TOOL-103 | P1 | S | done | Windows installer under Windows PowerShell 5.1: deliver the upgrade helper intact | [`tooling.md`](tooling.md) |
| TOOL-104 | P1 | L | done | Address-family racing, diagnostics with levels, honest network health and wire drift (issues #145 to #148); token accounting that matches the ledger (issues #149 to #151); and update repairs for client profiles (rest of issue #142) | [`tooling.md`](tooling.md) |
| TOOL-105 | P1 | M | done | Paused conversations accept each verified tool result once, and worker reset clocks are read in UTC | [`tooling.md`](tooling.md) |
| TOOL-106 | P1 | M | done | Stamp 0.1.18: truthful help in released names, credit and usage diagnostics, duplicate-bind refusal, first recovery hits and history-backed worker threads (issue #152) | [`tooling.md`](tooling.md) |
| TOOL-107 | P1 | L | done | Stamp 0.1.18 again with the stability repairs for the gateway, workers, installer and process stops | [`tooling.md`](tooling.md) |
| TOOL-108 | P1 | L | done | Repair what the live check of 0.1.18 found: the default model (issue #189), sign-in renewals that were cut off (issue #188) and calls that shared a connection | [`tooling.md`](tooling.md) |
| TOOL-109 | P1 | S | done | Accept the cloud configurations of every release and restore the earlier setup (issue #192) | [`tooling.md`](tooling.md) |
| TOOL-110 | P1 | S | done | Send a tool result again that the service did not take, and never answer a call again whose result it has | [`tooling.md`](tooling.md) |
| TOOL-111 | P1 | XL | done | Stamp 0.2.0: leased machines, workers on own machines, a safe sign-in and the final names (issues #153 to #174, #179, #180, #188 to #192) | [`tooling.md`](tooling.md) |
| TOOL-112 | P1 | XL | done | Stamp 0.2.1: jobs, copy and save on leased machines, pooled profiles and workers on own hosts | [`tooling.md`](tooling.md) |
| TOOL-113 | P1 | XL | done | Stamp 0.2.2: notices of weak machines, steadier pooled conversations, and updates that finish by themselves | [`tooling.md`](tooling.md) |
| TOOL-114 | P1 | XL | done | Stamp 0.2.3: machine replacement, faster connections and a pause for one account | [`tooling.md`](tooling.md) |
| TOOL-115 | P1 | XL | done | Stamp 0.2.4: an installer that finds its release | [`tooling.md`](tooling.md) |
| TOOL-116 | P1 | XL | open | Repair what testers of 0.2.4 found | [`tooling.md`](tooling.md) |
| TOOL-117 | P1 | L | open | Reach leased machines through podssh and retire the interim SSH program | [`tooling.md`](tooling.md) |
| TOOL-118 | P2 | M | open | Say early when the service changes an address, a method or a field | [`tooling.md`](tooling.md) |
| TOOL-119 | P2 | L | open | Renew leases while the PC is off | [`tooling.md`](tooling.md) |
| TOOL-120 | P1 | M | open | Keep the TLS of a guest whole, and show when it is not | [`tooling.md`](tooling.md) |
| TOOL-121 | P2 | L | open | Shorten machine start and replacement, and tell others about a lost lease | [`tooling.md`](tooling.md) |
| TOOL-122 | P1 | XL | done | Stamp 0.2.5: a repaired guest kernel, reliable updates and renewals | [`tooling.md`](tooling.md) |
| TOOL-123 | P1 | XL | done | Stamp 0.2.6: first starts beside open clients, client setup and plain updates | [`tooling.md`](tooling.md) |
| WSL-01 | P0 | S | done | `New -Command` must propagate the inner exit code | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-02 | P1 | M | done | Carry the image's OCI configuration into the distro | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-03 | P1 | S | done | Pass `--platform` to pull and create | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-04 | P1 | S | done | A failed delete must not report success | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-05 | P2 | S | done | Report and purge orphaned rootfs tarballs | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-06 | P2 | S | done | Disk-space preflight before import | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-07 | P2 | S | done | Optional systemd via `/etc/wsl.conf` | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-08 | P2 | M | done | A `-Command` channel that survives two shells | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-09 | P3 | S | done | Bound the smoke probe with a timeout | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-10 | P3 | S | done | Retry a generated name on collision | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-11 | P3 | S | done | An `Enter` action | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-12 | P0 | S | done | `-Action New` fails outright on Windows PowerShell 5.1 | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-13 | P2 | M | done | Report what the machine is holding, and offer rather than act | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-14 | P2 | M | done | Answer what a distro reaches the host at, without creating a distro | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-15 | P2 | M | done | A launcher, so one fetch is enough | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-16 | P1 | M | done | The file channel makes a consumer normalise and encode by hand | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-17 | P1 | M | done | The launcher makes every consumer resolve a commit and a digest by hand | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-18 | P1 | L | done | A command that prints nothing is indistinguishable from one that has died | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-19 | P2 | S | done | Nothing bounds the caller's command, so a hung run ends in a kill | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-20 | P2 | S | done | One API host is a single point of failure | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-21 | P2 | L | done | `wsl-ephemeral.ps1` is 2,792 lines in one file | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-22 | P3 | S | done | The stream log has no sink, no colour and no prefix-only mode | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-23 | P3 | M | done | Parameters are silently ignored by the actions they do not apply to | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-24 | P1 | S | done | A list parameter cannot be repeated, and an int list binds a wrong number | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-25 | P2 | M | done | The release digest proves transport, not authorship | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-26 | P2 | M | done | A prepared rootfs is thrown away and paid for again | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-27 | P2 | M | done | The tick can say nothing is happening and never that something is | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-28 | P2 | M | done | A recorded run cannot be re-read or compared | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-29 | P3 | S | done | Every run imports, even when a distro from the same image is registered | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-30 | P2 | XL | done | The mockup's other two thirds: a podman adapter | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-31 | P1 | XL | done | A portable entry point for isolated Linux jobs on Windows | [`issue-6.md`](issue-6.md) |
| WSL-32 | P1 | M | done | Helper routing asks whether `wsl.exe` resolves, not whether it answers | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-33 | P1 | M | done | A failed artifact transfer exits 0 and the output is then destroyed | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-34 | P1 | M | done | Two artifact names that differ only in case become one file | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-35 | P1 | L | done | Output is bounded without saying so and arrives only at the end | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-36 | P1 | M | done | `gc` removes every container before it checks any age | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-37 | P2 | M | done | The helper never releases an upload or an artifact set | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-38 | P2 | S | done | The CLI accepts a trailing word and silently drops what follows it | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-39 | P2 | M | done | An image that could not be pulled counts as a job that ran and failed | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-40 | P1 | M | done | What a second reading of the core found | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-41 | P1 | M | done | What a failure is allowed to hide | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-42 | P1 | L | done | What this tool owns, and how it proves it | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-43 | P1 | L | done | Many agents, many bases | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-44 | P1 | L | done | What a long-lived helper freezes | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-45 | P1 | M | done | A deadline that bounds the caller's wall time | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-46 | P1 | M | done | The answer is exactly what happened | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-47 | P1 | M | done | The boundary the manual promises | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-48 | P1 | M | done | The embedded script tells the truth | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-49 | P1 | L | done | One command to readiness | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-50 | P1 | L | done | Diagnostics and a heartbeat for the base and what runs inside it | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-51 | P1 | L | done | A config the agent does not have to write | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-52 | P2 | L | done | The six commands that make an answer actionable | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-53 | P1 | M | done | The tool updates itself, and readiness says whether it should | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-54 | P2 | S | done | The three answers a diagnostic has to tell apart | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-55 | P2 | S | done | A report that creates the thing it is describing | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-56 | P2 | M | done | What a failed job leaves a reader to ask the machine by hand | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-57 | P1 | S | done | Two selftest cases were written against one host's environment | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-58 | P2 | M | done | `inspect` is the one report the helper route cannot serve | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-59 | P2 | L | done | the podman adapter, on what the matrix says it can be built | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-60 | P2 | M | done | the base accepts a memory limit and does not enforce it | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-61 | P2 | S | done | `base ensure` cannot recover a base whose engine has stale run state | [`wsl-ephemeral.md`](wsl-ephemeral.md) |
| WSL-62 | P2 | S | done | two of this tool sharing one state directory corrupt each other's writes | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-63 | P1 | M | done | A consumer wrote a wrapper for four things this tool should have done | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-64 | P1 | S | done | A native job ran whatever architecture the image store happened to hold | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-65 | P2 | S | done | The generated manual carried a control byte, and its drift check agreed with it | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-66 | P1 | M | done | `--workspace .` resolved against a directory the caller could not see | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-67 | P2 | L | done | A provider's Linux-only CLI, run from Windows as if it were native | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-68 | P2 | M | done | A base that can reach nothing on the host at all | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-69 | P1 | M | done | Muse Code installed, authenticated and driven end to end | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-70 | P2 | L | done | Two package maps become one, and the Go module embeds it | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-71 | P2 | M | done | A portable shell profile this tree owns | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-72 | P2 | S | done | The BSD guest gets a 10 GiB disk, and the languages install on it | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-73 | P1 | XL | done | The PowerShell product retires, and pull request 31 is reviewed before any of it lands | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-74 | P1 | S | done | A named instance acts on whatever base the nearest project file names | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-75 | P2 | L | done | One named base serves every project, and a grant changes without a restart | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-76 | P2 | L | done | herdr replaces Zellij, and the operator watches the agents from Windows | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-77 | P2 | L | done | A provider base rebuilt from a clone in one command, with herdr and Muse as its first adapters | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-78 | P2 | L | done | Muse from any Windows project, and a guide for someone who has never used a coding agent | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-79 | P1 | M | done | A BSD run pays two minutes before its first command, and a comment line ends its script early | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-80 | P1 | M | done | A throwaway command that has finished can leave `distro run` waiting forever | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-81 | P1 | M | done | A FreeBSD guest that panics mid-run leaves `bsd run` waiting out its budget | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-82 | P2 | S | done | A payload that prints a FreeBSD panic's two lines has its `bsd run` ended as a kernel panic | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-83 | P1 | M | done | A FreeBSD kernel panic at poweroff leaves the shared guest image unchecked, and the next run panics on it | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-84 | P1 | M | done | A base reconfigured to read-only drives keeps writable ones, and reports read-only | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-85 | P1 | S | done | A base reconfigured from passwordless sudo to none keeps it, and reports none | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-86 | P1 | M | done | The debian and fedora presets build a base that cannot run a container | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-87 | P1 | S | done | bootstrap.sh's CodeGraph install fails wherever /bin/sh is dash | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-88 | P2 | M | done | The pi adapter, and herdr's first lifecycle authority in this base | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-89 | P2 | M | done | The omp adapter, and the directory collision herdr refuses | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-90 | P2 | L | done | herdr built nightly from its development branch, published here, and followed by the herdr adapter | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-91 | P2 | S | done | The consumer smoke can only break after a release | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-92 | P1 | M | done | text-tool becomes a product an agent downloads, not a script in a checkout | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-93 | P1 | S | done | `--between` is the one edit operation with no required count, and it deletes the most | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-94 | P1 | L | done | A job whose client is gone can be neither stopped, followed nor waited on | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-95 | P2 | M | done | A long base drive has to be held in a foreground client | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-96 | P2 | S | done | A job container cannot be given a host device | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-97 | P2 | S | done | A job takes one payload file, so a second one travels through the workspace and collides | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-98 | P2 | S | done | A workspace copy that fails does not always name the file | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-99 | P2 | S | done | Only `distro` has a channel no shell can reach into, and Git Bash rewrites the rest | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-100 | P2 | S | done | The `base` group accepts flags its subcommands never read | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-101 | P1 | S | done | `--redact` keeps a secret off the screen and writes it to the answer and the transcript | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-102 | P0 | S | done | `gc --via-helper --job ID` plans and applies a cleanup of every job | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-103 | P1 | S | done | Under an instance, `helper serve --detach` never answers, and a detached run would not either | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-104 | P2 | S | done | `--help` and the manual name flags a subcommand refuses, and `helper` and `config` still ignore flags | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-105 | P1 | M | done | Another distribution empties the QEMU handler table, and only a job gets its handler back | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-106 | P1 | S | done | A grant whose Windows directory is gone refuses every command, `base revoke` included | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-107 | P2 | S | done | `base ensure` stops at the first adapter whose read-back finds a problem, and a probe calls an adapter installed that never was | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-108 | P1 | S | done | `shipped cat NAME` and `shipped write NAME` can never succeed | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-109 | P2 | M | done | The space a base frees comes back only with `base recreate` | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-110 | P2 | M | done | WSL's own container tool is on this host, and this tool does not know it | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-111 | P2 | S | done | A Git Bash caller bridges every call through PowerShell | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-112 | P2 | S | done | A workspace copy takes what git ignores, so each project keeps its own exclude list | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-113 | P2 | S | done | Nothing stops two jobs of one project from running at once | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-114 | P2 | S | done | `gc` cannot be limited to one project's jobs | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-115 | P2 | S | done | `gc --job` with an id nothing here belongs to exits 0, having removed nothing | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-116 | P2 | S | done | A printed command drops `--instance`, so it reaches the default instance | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-117 | P1 | S | done | `gc --apply` cannot remove a job's host directory when Windows redirects the state directory | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-118 | P1 | S | done | A caller Windows redirects keeps a second state directory, and nothing says so | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-119 | P1 | S | done | git runs in a tree a container or a helper client wrote, and a setting there runs a program | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-120 | P2 | M | done | A job id is hard to use: a prefix, the container name and one-line JSON are all refused | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-121 | P1 | M | done | An ephemeral job keeps its host record, and a killed caller leaves its job running | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-122 | P2 | M | done | Nothing is cached between jobs, so each job installs its toolchain again | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-123 | P2 | M | done | A job cannot run as an account its image lacks, and `base exec` cannot run as another account | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-124 | P2 | M | done | `base exec` lacks the inputs, artifacts, account and stdin `run` has, and its `--dir` takes guest paths only | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-125 | P2 | M | done | A 9P grant is slow, and nothing copies a checkout into the base | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-126 | P2 | M | done | `stop` does not reach a session's child that left the process group | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-127 | P2 | M | done | The tool's own exit 2 cannot be told from a job's exit 2 | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-128 | P2 | S | done | An input file keeps CRLF and no executable bit | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-129 | P2 | S | done | A project cannot say which version of the tool it needs | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-130 | P2 | L | done | An engine inside a base is set up by hand | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-131 | P2 | M | done | Job defaults are repeated in every wrapper | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-132 | P2 | S | done | Two acceptance cases are not isolated from what they run beside | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-133 | P3 | S | done | `base shell` has no `--private-net` | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-134 | P3 | S | done | A real window's focus event was never produced for herdr's `--remote` signals | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-135 | P3 | S | done | The muse-code guide was never run as one ordered pass from an empty host | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-136 | P2 | M | done | A memory or cpu limit is accepted in a base and enforced by nothing, and nothing caps how many jobs run | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-137 | P2 | M | done | A base stops running containers after a host restart until someone repairs it | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-138 | P2 | M | done | An adapter installs from npm where the provider publishes an official installer | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-139 | P3 | S | done | `base ensure` leaves older herdr nightly clients on disk | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-140 | P2 | S | done | A base build fails when one package mirror stalls, and nothing retries | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-141 | P2 | S | done | The herdr adapter installs 0.9.0 when this repository publishes 0.9.5 | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-142 | P3 | S | done | `base doors --via-helper`'s refusal was never run against a live helper | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-143 | P3 | S | done | The base account's login shell is `/bin/sh` | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-144 | P2 | S | done | An agent pane cannot be started in the project directory | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-145 | P2 | S | done | The adapter contract's example probe passes with no wrapper | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-146 | P3 | S | done | No channel gives an agent an environment variable | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-147 | P1 | S | done | After `base bootstrap`, agents bypass this tool's wrappers | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-148 | P2 | S | done | After a cancelled approval, herdr refuses every prompt, and no guide says how out | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-149 | P2 | S | done | `bootstrap.sh --dry-run` reports a failure on an image without curl | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-150 | P2 | M | done | A base build killed before its marker leaves a distribution only `wsl --unregister` can remove | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-151 | P2 | S | done | A cancelled `bsd run` says its budget ran out and exits 2 | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-152 | P2 | S | done | Four guest errors are named by the wrong line | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-153 | P3 | S | done | An automount-off build logs one translate failure per Windows PATH entry | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-154 | P3 | S | done | bootstrap.sh's cases read it from outside the module, so no mutation row can hold one | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-155 | P2 | S | done | A drive WSL mounts during a long build fails the new base | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-156 | P2 | M | done | `base doors` lists three world-writable device nodes and tries none of them | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-157 | P2 | S | done | The muse probe calls the herdr reporter registered without Muse ever running it | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-158 | P3 | S | done | Without the reporter, herdr shows a Muse pane as idle | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-159 | P2 | M | done | An agent started through herdr runs in the shared network namespace | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-160 | P3 | S | done | Three command groups keep two lists of their subcommands that nothing compares | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-161 | P1 | S | done | A configuration that leaves out `systemd` turns systemd off | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-162 | P3 | S | done | Nothing holds a job container's log driver | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-163 | P3 | S | done | `resources --host-engine` calls the engine outside the deadline door | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-164 | P2 | S | done | `helper`, `distro`, `bsd`, `shipped` and `artifacts` refuse their own `--help` | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-165 | P2 | S | done | `text-tool eol` creates an empty file at a path that does not exist | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-166 | P3 | S | done | `text-tool eol` answers 0 for a path that does not exist | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-167 | P1 | M | done | Two bases named `wsl-toolkit` and `wsl-toolkit-base` are mistaken for each other | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-168 | P0 | S | done | `base ensure` fails registering the QEMU handlers on a base whose root podman has no D-Bus | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-169 | P1 | S | done | `base ensure --force` unregisters a working base before it knows it can build one | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-170 | P1 | M | done | A job that runs podman inside its container can stop the whole base | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-171 | P0 | S | done | A failed re-provision of a registered, marked base unregisters it and deletes its disk | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-172 | P0 | M | done | Nothing serializes base mutation: concurrent builds destroy each other | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-173 | P1 | S | done | `gc --apply` (even a scoped one) compacts the ledger and drops pending `stop` events, so a stopped job runs anyway | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-174 | P1 | M | done | The health probe depends on Docker Hub: a refusal reads as a broken base, which leads to `pacman -Syu`, terminate, and possibly #1 | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-175 | P1 | S | done | Every re-provision ends in `wsl --terminate` whether or not anything changed | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-176 | P2 | S | done | The 4-minute pull "stall" is really a minimum bandwidth, and the message says it is not a slow link | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-177 | P0 | S | done | A build deletes `<home>\base` whenever the configured name is not listed, without asking whose disk it is | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-178 | P1 | M | done | The rootless run root lives on disk-backed `/tmp`, so every distribution or VM restart makes podman's state stale | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-179 | P1 | S | done | A grant or revoke in live mode unmounts every `/workspaces` mount the caller's config does not name | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-180 | P2 | M | done | Nothing watches the host free space that the dynamic VHDX grows into | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-181 | P1 | S | done | The QEMU step is fatal on every ensure, and its root podman call is duplicated with the same D-Bus defect | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-182 | P1 | S | done | The privileged QEMU installer runs from a mutable Docker Hub tag | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-183 | P2 | S | done | A base that cannot start reads as "no identity marker", so remove and recreate refuse it | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-184 | P2 | S | done | Session PIDs are trusted across base restarts | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-185 | P2 | S | done | Ledger compaction is serialized only within one process | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-186 | P2 | M | done | The default base is a tag rebuilt daily, and no digest is recorded | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-187 | P2 | S | done | `--home` and `WSL_TOOLKIT_HOME` skip msysHostPath | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-188 | P2 | M | done | Fourteen smaller hardcoded assumptions the audit found, each cheap to fix | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-189 | P1 | S | done | A grant that fails after it mounts leaves its new mount in place | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-190 | P1 | M | done | The fstab block holds only the last caller's grants, so a restart drops another configuration's mount | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-191 | P2 | S | done | The helper protocol still sends a forced rebuild for a preset switch | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-192 | P2 | S | done | A rebuild whose pull fails does not fall back to a local image | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-193 | P2 | S | done | An instance name that starts with `wsl-` doubles the prefix in its distribution name | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-194 | P2 | S | done | A grant case fails under load and passes alone | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-195 | P3 | S | done | `WSL_TOOLKIT_CACHE` skips msysHostPath, as `--home` did | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-196 | P3 | M | done | A registry mirror or proxy cannot be set from the host | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-197 | P3 | S | done | The presets' measurements were taken on one host with a non-default `.wslconfig` | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-198 | P2 | M | done | On Alpine a restart mounts no grant, and a read-only grant is refused | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-199 | P3 | S | done | `engines.sh` calls `setpriv --reuid`, which BusyBox rejects | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-200 | P2 | S | done | `gc` cleans nothing on the host once the base is gone | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-201 | P2 | M | done | An adapter's root write in the account's home follows a link the account placed | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-202 | P2 | M | done | A root write outside the home follows a path the account made | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-203 | P2 | S | done | A package manager that hangs holds the build with no bound | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-204 | P2 | S | done | Provisioning's limit cuts a bounded package manager try short with no name | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-205 | P2 | S | done | A stand-in a case wrote can be busy when it runs, so the go job fails by chance | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-206 | P2 | S | done | `base status` without `--probe` exits 1 and names nothing | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |
| WSL-207 | P2 | S | done | The acceptance suite's profile probe reads the kernel's shared interop handler as the base's own | [`wsl-toolkit-go.md`](wsl-toolkit-go.md) |

---

## Priorities and effort

Defined once, here, and meant.

| priority | means |
| --- | --- |
| P0 | breaks correctness, loses data, or takes the process down |
| P1 | a documented capability does not work, or a flag does nothing |
| P2 | worth doing; nothing is wrong without it |
| P3 | worth recording so it is not rediscovered |

| effort | means |
| --- | --- |
| S | under a day |
| M | a few days |
| L | a week |
| XL | ⚠ almost always two entries pretending to be one |

---

## ⭐ The argument behind the current order

The operator sets the release acceptance threshold and the order in [PROGRESS.md](PROGRESS.md).
A published fix, a reproducible reporter check and three independent scores answer different
questions. Keep their evidence separate. The local worker design is one P2 feature with 32
independently testable slices. A verified release baseline makes its cost and recovery comparisons
repeatable. The priority table describes impact independently of this sequence.
