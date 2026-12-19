# Compute-only use: dot_bridge with no Dot worker

Stage: naming round 6 (spec v3). Date: 2026-12-19. Read-only research; every claim cites a file and line or says
"not measured". Keys: `R` released 0.1.16 (06a48fa7), `D` compute-dogfood (a4c2219e), `A` c10a, `DC` D's
`cloud_worker`, `DESIGN`, `DOGF` (`kit\DOGFOOD-result.md`), `BENCH` (`kit\dogfood\bench\RESULT.md`), `FRIC`
(`kit\dogfood\FRICTION-LOG.md`), `PODSSH` (`naming\PODSSH-FIT.md`).

Operator ruling (2026-12-19): compute-only use is first class. The operator and their own native subagents (for
example Claude Code subagents) must be able to use dot_bridge purely for compute, with no Dot worker. Section 5 lists
the three REQUIRED 0.2.0 work items.

## 1. The question and the short answer

> Can I, or my own agent (for example Claude Code and its native subagents), use dot_bridge purely for compute, with
> no Dot worker at all?

**Partly today, fully after 0.2.0.** A draft lease and a no-turn fork lease have **no Dot worker and no model turn**,
so they run no model call (drafts: DOGF:70, measured 2026-12-19; forks: created with no turn by forkprobe on
2026-12-19, 4 ran at once, DOGF:93; their token counters were not read). Whether container time counts against any quota is **not measured**.

"No Dot worker" is not "no Dot side". Every draft and every compute up reads the member's Dot computer list from
backend-api first and refuses an incomplete or ambiguous list (R env_access.py:971-1001, 1022-1035; D
compute_draft.py:198-216). So a reachable backend-api and a complete Dot computer list are prerequisites of drafts.

| Way | Status today | Stock guest? | Agents without a shell? |
| --- | --- | --- | --- |
| 1. Env access (exec channel): `env start --draft`, then `env exec\|read\|write\|ls\|push\|pull\|status\|info\|history\|stop` | Released 0.1.16 and both compute branches | Not applicable (no guest; the container itself) | Yes: MCP `env_*` tools, tool set `full` |
| 2. Compute SSH: `compute up`, then `compute ssh\|attach\|ssh-config\|proxy\|checkpoint\|down\|reap`, or plain `ssh NAME.dbr` | compute-dogfood and c10a (0.2.0 work) | **No** today: admission fails R4, R5 and `guest_tls`, so `compute ssh` refuses (DOGF:91). Fixed by R1. | No MCP tool yet; R2 adds them |
| 3. Tailscale SSH access straight to the guest node | Works on compute-dogfood guests with a guest node | Yes: it bypasses bridge admission (BENCH:16) | No |

Two conditions make it truly "no Dot worker":

1. **The driving agent's model must not be a gateway on turn route `dot_worker`.** Claude Code on its own model
   provider, or Codex CLI on its built-in model provider, uses no Dot worker. A gateway-backed agent on the default
   turn route uses one model-only Dot worker per conversation (R gateway.py:55-59; R worker_plane.py:2). The only
   PC-side agent measured in the dogfood was `fleet run`, which is gateway-backed, so it used Dot workers (BENCH:33).
2. **Use a draft when you want no source thread and no container fork slot.** `env start` without `--draft` makes a
   no-turn fork: it needs a source thread of the member's Dot and holds the container fork slot that container Dot
   workers also need (R env_access.py:1316-1324, 1463-1465). Both have no Dot worker and no model turn. `env start
   --draft` and `compute up` use drafts, which need no thread (R env_access.py:1287-1296; D compute_draft.py:180-192).

## 2. The three agent routes (in this order)

| # | Route | Who drives | Uses Dot workers? | Measured |
| --- | --- | --- | --- | --- |
| 1 | **Default: the agent runs inside the guest** and reaches its models through a forwarded gateway; its native subagents run in the same guest. | Codex CLI (or another agent) in the guest; commands run natively there | **Yes, when the forwarded gateway is on turn route `dot_worker`** (the plan's default, R remote_mcp.py:507-509): one model-only Dot worker per conversation, Dot credits (DOGF:40, 56-67). No Dot worker when the gateway is on turn route `room` or the guest agent has its own model provider (F39). | 33.2 s for the 6-step task, 2 commands, 59,283 input tokens (BENCH:32); per model request 0.45 s kept-alive, 1.30-1.59 s fresh (BENCH:23) |
| 2 | **Opt-in: the agent on the PC drives the guest over SSH.** More control: the PC agent sees every command. | Claude Code or Codex CLI on the PC, and their subagents | Only if its model provider is a gateway on `dot_worker` (`fleet run` was, BENCH:33). None on the agent's own provider. | 74 s for the same task (BENCH:33); 3.9-4.4 s per fresh SSH over DERP (BENCH:22) |
| 3 | **A cloud fork worker with no guest.** Limited. | A container Dot worker (`worker_spawn worker_tools=container`) | **Yes, always**: it is a Dot worker on Dot credits. | Not measured as a driver. It runs on the plain container (no guest), holds the container fork slot, and cannot reach a lease without a tag-to-tag tailnet rule the policy lacks (DOGF:89 b-d). |

Route 1 was 2.2x faster on a tiny task, and the gap grows with tool calls (BENCH:35). Route 1 costs: a per-target
bridge token in the guest, Codex CLI plus `codex-code-mode-host` in the guest, one `serve` and one relay process per
guest on the PC (BENCH:37-42; DOGF:89, 111-115).

## 3. Measured service facts this spec relies on

### 3.1 Fork capacity (2026-12-19 05:20-05:24Z)

Two no-turn forks per member on two members of one workspace (ajam, polaris), four at once, none refused, no
`caas_session_limit_reached` (DOGF:93; FRIC:62-67). The bridge keys the container fork slot by workspace
(`sha256(account_id)`, R container_lock.py:64-72; R env_access.py:1526-1527), so it serializes members that the
service ran together: the second member's spawn hit `queue_timeout` while the first held the slot (DOGF:93).

**Fix #5** keys the fork slot by member and keeps the workspace claim beside it (RN-1801-RN-1804, group G18). Slot
folders carry their kind so the two digests never sit side by side unlabelled (RT-20):
`~/.dot_bridge/slots/workspace-{workspace_digest}/draft-*` and `~/.dot_bridge/slots/member-{member_digest}/fork/`.
Every sibling lookup changes with it: today's draft-slot cooldown scan globs `draft-*` beside the fork slot (R
env_access.py:2355-2361) and must look in the workspace folder instead (RN-1803).

### 3.2 Three compute-dogfood fixes to merge into 0.2.0

Branch `compute-dogfood` (a4c2219e, `ToolKit-wt\dogfood`, not pushed), focused tests pass, verified live (DOGF:31-34):

| Commit | Fix | Evidence |
| --- | --- | --- |
| `bcbe3558` | Numbered compute configurations ("dot-bridge compute N") take the guest bake, so more than one guest per member | DOGF:33, 92 (proven with dg2) |
| `b2f07cdb` | The podnet route file is written as podnet's block YAML (podnet refused JSON, the guest fell back to passt silently) | DOGF:34, 90 (3 guests) |
| `a4c2219e` | Admission refusals carry a `detail` field | DOGF:34, 94-98 |

They must be merged into the 0.2.0 line (dependency `merge-020`); every 0.2.0 rename group waits for that merge
(RENAME-PLAN.md section 2).

## 4. What exists today, way by way

### 4.1 Way 1: env access (released)

- **Create:** `env start --draft` creates a draft lease (lease class `draft`) on the worker configuration: the
  selected one, "dot-bridge cloud worker", or a numbered worker configuration "dot-bridge vm-pool N" (R
  cloud_worker_env.py:666-685, 71-74). Measured 34.9 s and 54.6 s to connected (DESIGN.md:12); 39 s in the dogfood
  (FRIC:6).
- **Use:** `env exec`, `env read`/`write` (sha256-verified write), `env ls`, `env push`/`pull` (52 MB in 81 s, about
  0.64 MB/s, FRIC:15), `env status`, `env info`, `env history` (local audit).
- **Remove:** `env stop`, then `env gc`.
- **MCP:** `env_start` (with `draft`), `env_exec`, `env_read`, `env_write`, `env_status`, `env_stop` (R
  mcp_stdio.py:2555-2630), only with tool set `full` (R mcp_stdio.py:1256-1257). Destructive-gated (R
  mcp_stdio.py:85-100): on by default on stdio (R mcp_stdio.py:489); over HTTP the gateway needs
  `--enable-destructive-tools` (R mcp_stdio.py:955-957).
- **Limits:** bridge limit of one draft per configuration (draft slot); numbered configurations add slots. No SSH.

### 4.2 Way 2: compute SSH (compute line)

- **Create:** `compute up` allocates a draft on a compute configuration ("dot-bridge compute" or "dot-bridge compute
  N"), boots a guest by default (`--plain` for none), verifies SSH routes and runs admission (D cli.py:514-540; D
  compute_admission.py:1038-1054).
- **Use:** `compute ssh LEASE -- CMD`, `compute attach`, `compute ssh-config` then `ssh NAME.dbr`, `scp`, `rsync`;
  `compute proxy` and `compute known-host` serve OpenSSH as ProxyCommand and KnownHostsCommand. LEASE is the lease
  handle, the guest name or NAME.dbr (decision D06, RN-0916).
- **Remove:** `compute down`, `compute reap`. Guest names lose their payer segment in 0.2.0 (decision D05,
  RN-0915); these cleanup paths still resolve old names, so no guest is orphaned.
- **What blocks it today:** admission needs R1-R8 plus `guest_tls` and `guest_tailnet` in guest mode, and READY needs
  all of them (D compute_admission.py:376-383, 424, 877-878). A stock guest fails R4 (`git, jq, curl, python3, rg,
  tmux, rsync, nc`), R5 (`node, codex, claude, uv, gh`) and `guest_tls` (DOGF:91; D compute_admission.py:207-208).
- **Prerequisites:** a profile signed in as a member; backend-api reachable and a complete Dot computer list; a
  compute configuration; a guest bake with eight pinned inputs (FRIC:21); the profile timer for R8; OpenSSH on the
  PC; for a guest node, a tailnet credential. No MCP server, no gateway and no Dot worker.
- **Cost of a command:** 5.2-5.4 s per fresh ssh through the portal (DESIGN.md:262); 3.9-4.4 s through DERP
  (BENCH:22).

### 4.3 Way 3: Tailscale SSH access

`ssh agent@<guest name>` over the tailnet reaches the guest's sshd with Tailscale SSH, outside bridge admission
(BENCH:16; FRIC:42). Needs a guest node and a tailnet policy that lets the operator reach `tag:dot-cloud-workers`
(FRIC:26). The only SSH path that worked on stock guests in the dogfood.

## 5. REQUIRED 0.2.0 work items

Each item blocks the 0.2.0 release. Pass tests run on live machines (two members, real configurations, real
tailnet), with raw output saved to an evidence file.

### R1. Stock guest admission

- **Goal:** `compute up` in guest mode, podnet, persistent tailnet node, 80% RAM, on a compute configuration, then
  `compute ssh LEASE -- hostname` succeeds on a guest with **no agent CLIs installed**.
- **Design:** split admission into core checks (R1, R2, R3, R4 base commands including tmux and nc, R6, R7, R8, base
  TLS clients) and tool checks (R5 and agent-CLI TLS clients). Tool checks gate only a guest agent or an attached
  worker. **No check is removed**; each is reported under its group (RN-1908, terms `core_checks`, `tool_checks`).
  The guest bake installs the core tool set (fix #3).
- **Owner area:** compute admission and guest kit.
- **Files likely touched:** D `compute_admission.py` (check table 198-208, READY rule 376-383, 424, 870-878),
  `guest_kit/` (bake inputs, tool install), `cli.py` (compute up output), compute/1 shape, tests under
  `scripts/dot_bridge/tests`.
- **Pass test (live):** `compute up --net podnet --persistent-tailnet --ram-percent 80 --compute-configuration "dot-bridge
  compute"` on a stock guest reaches READY with `admission.core_checks` all passed and `admission.tool_checks`
  reported (failing is allowed); `compute ssh LEASE -- hostname` prints the guest name; `compute down` returns
  `released` and the guest node is gone from the tailnet.

### R2. MCP compute tools

- **Goal:** tool set `compute` with `compute_*` tools beside the `env_*` tools, and `env_*` parity (`env_ls`,
  `env_push`, `env_pull`, `env_info`, `env_history`). Own server instructions (`[shared_texts]
  server_instructions_compute`).
- **Owner area:** MCP server and doc_spec.
- **Files likely touched:** `mcp_stdio.py` (tool sets, 1256-1257; env tools 2555-2630), `doc_spec.py`,
  `agent_spec.py` (instructions), `capabilities.py`, compute-line `compute_*.py` (callable entry points),
  `reference.py`, README generation, tests.
- **Pass test (live):** an MCP-only agent with no shell, on `mcp --tool-set compute`: `compute_up` creates a lease;
  `compute_exec` runs `uname -a`; `compute_push` and `compute_pull` move a file both ways and the sha256 on each side
  matches; `compute_down` tears it down; `compute_list` (and the service listing) shows the draft and the guest node
  gone. Same flow with `env_*` on a draft lease.

### R3. Persistent exec session through podssh

- **Goal:** one warm connection per lease, sessions that outlive a call, and jobs, through podssh (PODSSH:6-11;
  PodUtils/podssh is the operator's own repo: patches, PRs and issues are allowed).
- **podssh change (PR on PodUtils/podssh):** accept a configured `ProxyCommand` or an `exec:` road, and a pinned host
  key source equivalent to `KnownHostsCommand` (today it refuses both, exit 78; PODSSH:14). dot_bridge pins the
  podssh binary by sha256, like podnet (dependency `podssh-road`).
- **dot_bridge change:** `compute exec`, `compute ssh` and agent sessions go through a podssh mux per lease when
  podssh is present (RN-1905). OpenSSH (ControlMaster, or one connection per command) stays the documented fallback
  (F25; never-remove rule).
- **Owner area:** compute transport and session.
- **Files likely touched:** D `compute_session.py` (ssh_config, resolve_handle), `compute_transport.py`, `cli.py`
  (compute exec), pin table beside podnet's, tests; podssh repo: road and host-key code.
- **Pass test (live):** warm per-command latency through the mux, measured against the 3.9-4.4 s DERP baseline
  (BENCH:22) and reported with raw timings; a podssh session survives the client process exiting and is reattached;
  the portal route and the tailnet route both work through podssh; with podssh absent, the OpenSSH fallback runs the
  same commands.

### R4. Lease renewal: `compute extend` and an expiry warning

- **Goal:** a long compute-only job never loses its lease without warning. `compute extend` is in the ruled command
  set (`compute up|ls|status|ssh|attach|extend|down|reap`, operator ruling 2026-12-18) and is not built. An unrenewed
  draft stopped at 6 h despite traffic (DESIGN.md:302).
- **Design:** `compute extend LEASE --ttl D` (RN-1904) and `compute_extend` in tool set `compute`; `compute status`
  and `compute list` show the expiry time; the profile timer warns before expiry.
- **Pass test (live):** a lease extended past its first expiry stays reachable after that time; the warning appears
  before expiry when it is not extended.

### R5. A compute-only recipe for native subagents

- **Goal:** an agent that has never seen dot_bridge can drive compute from the skill alone.
- **Design:** a section in dot-bridge-compute (RN-1701): Claude Code and Codex CLI subagents, one lease per subagent
  or tmux windows, `compute ssh-config` plus `NAME.dbr`, `compute exec`, the MCP `compute_*` flow, JSON `next_argv`,
  always `compute down`. `bridge_capabilities` (and `--json` slot views) name who holds the container fork slot
  (today `slot_only` never says, DOGF:93).
- **Pass test:** a fresh Claude Code subagent given only the skill runs R2's flow and R1's flow end to end.

## 6. Other gaps (not blocking, tracked)

| # | Gap | Proposal | Registry |
| --- | --- | --- | --- |
| 1 | Leases expire with no warning. | Now required item R4. | RN-1904 |
| 2 | Refusals hide the cause (DOGF:94-98). | Keep the `detail` field (a4c2219e) on every compute verb; split codes per raise site. | RN-0308 |
| 3 | `next_argv` names a bare `dot_bridge` (FRIC:23). | Name the running launcher (DESIGN.md:335). | |
| 4 | No skill tells a native subagent how to drive compute. | Now required item R5. | RN-1701 |
| 5 | The forwarded gateway plan pins turn route worker and one model (FRIC:47). | Plan options for turn route and model. | F39 |
| 6 | Help hides all of this ("managed compute", `--worker HANDLE`). | CLI-HELP-AUDIT.md H04, H07-H11, H48-H62, P04-P05. | G01 |

## 7. Recommended flows

**Today (released 0.1.16, no SSH):**

```
dot_bridge --profile P env start --draft --json         # lease handle env-<32 hex>; no Dot worker, no model turn
dot_bridge --profile P env exec --worker env-... -- uname -a   # --lease after RN-0801
dot_bridge --profile P env push --worker env-... ./src /workspace/src
dot_bridge --profile P env stop --worker env-...
```

**After 0.2.0 (R1-R3 done):** `compute up --json`, then each native subagent runs `compute exec LEASE -- CMD` (warm
podssh mux) or `ssh NAME.dbr CMD`, then `compute checkpoint` and `compute down`. An MCP-only agent uses tool set
`compute`. The driving agents keep their own model providers, so no Dot worker and no model turn is involved.

## 8. Evidence index

| Claim | Evidence |
| --- | --- |
| Drafts are threadless; the inventory is read first | D compute_draft.py:180-192, 198-216; R env_access.py:971-1001, 1022-1035, 1287-1296 |
| Drafts spend no model tokens | DOGF:70 |
| Fork capacity: 4 at once over two members | DOGF:93; FRIC:62-67 |
| Fork slot keyed by workspace | R container_lock.py:64-72; R env_access.py:1526-1527 |
| Draft-slot sibling scan | R env_access.py:2355-2361 |
| Routes 1 and 2 timings | BENCH:22-35; DOGF:45 |
| Stock guests fail R4, R5, guest_tls | DOGF:91; D compute_admission.py:207-208 |
| podssh fit and gap | PODSSH:6-31 |
| Dogfood fixes | DOGF:31-34 |
