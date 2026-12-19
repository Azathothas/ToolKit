# Dot and Codex glossary, spec v3

Stage: naming round 6 (spec v3, after the round 6 red team and the operator decisions of 2026-12-19). Date: 2026-12-19. Design work only: no code changed, no live call, no secret read.
Help text was read from the `naming` (0.1.16) and `dogfood` venv parser dumps, read-only.

- **Source of truth:** `terms.toml` in this folder. This file explains it. Sections between
  `<!-- generated:... -->` markers are produced from the registry by `checks/gen_docs.py`, and
  `checks/validate.py --docs .` fails when they drift. Hand-written text sits outside the markers.
- **Companions:** `NAMING-RULES.md` (how names are formed), `CLI-HELP-AUDIT.md`, `RENAME-PLAN.md`, `NO-REMOVAL.md`,
  `COMPUTE-ONLY.md`, `CHECKER-SPEC.md`.
- **Code keys:** `R` = released 0.1.16 (`ToolKit\scripts\dot_bridge\src\dot_bridge`, main 06a48fa7). `D` = compute-dogfood
  (`ToolKit-wt\dogfood`, a4c2219e). `A` = c10a rendezvous (`ToolKit-wt\c10a`, 39792de9). `DC` = `D\..\cloud_worker`.
  `DESIGN` = `.tmp\t57\compute\DESIGN.md`. `DOGF` = `kit\DOGFOOD-result.md`. `BENCH` = `kit\dogfood\bench\RESULT.md`.
  `FRIC` = `kit\dogfood\FRICTION-LOG.md`. `CGP` = `scripts\cg_profile\cg_profile.ps1`. `CGR` = its README.
- **Status words:** *defined* = exists today; *planned* = in DESIGN, not built; *proposed* = new in this spec.
  Every decision is decided (section 13); renames of approved decisions are `confirmed`, the rest `proposed`.
  `CHANGES.md` lists every change from v2.

## 1. The model on one page

Old names mixed six separate questions. Each question now has its own word, and none of the words is reused.

| Question | Canonical word | Values | Not to be confused with |
| --- | --- | --- | --- |
| Who is acting, and where is state kept? | workspace, member, profile, Windows user | one workspace holds many members; a profile signs in as one member | "account" (retired) |
| Who answers a model turn? | **turn route** | `room`, `dot_worker`, `codex_worker` (`echo` for tests) | SSH route, worker strategy |
| Who pays for it? | **Dot credits** or **Codex credits** | decided by the turn route; never a fallback between them | lease class |
| Where do a Dot worker's own tools run? | **worker tools** | `none`, `container`, `pc_readonly` | compute mode |
| Where do commands run in a lease? | **compute mode** and **SSH target** | `guest` or `plain`; `guest` or `container` sshd | worker tools |
| How do SSH bytes get there? | **SSH route** | `portal`, `tailnet`, `rendezvous`, `tunnel` (reserved); `auto` is a policy | turn route |
| Which launch path got the container? | **lease class** | `draft`, `build_draft`, `fork`, `codex_cloud_task` (planned), `local_wsl` (planned); each value says who pays at launch | turn route; no value says Dot |
| Who decides, when an agent drives compute? | **drive pattern** | PC agent, guest agent, container Dot worker, attached worker (planned) | turn route |

Three facts the old names hid:

1. The auth `account_id` is the **workspace** id. ajam and polaris are two **members** of one workspace. The bridge keys
   its container fork slot by workspace (R container_lock.py:64-72), so it serializes two members that the service
   ran side by side (DOGF:93, FRIC:62-67).
2. A draft lease or a no-turn fork lease runs **no model turn**, so it spends no model tokens (drafts measured
   2026-12-19, DOGF:70; forks created with no turn by forkprobe the same day, token counters not read). Whether container time counts against a
   quota is **not measured**. A planned `codex_cloud_task` lease would spend Codex credits behind explicit opt-in.
   Model turns spend credits, and the turn route decides which.
3. An agent whose model provider is a gateway is not "free of Dot workers": on the default turn route `dot_worker`
   every conversation is a model-only Dot worker (R remote_mcp.py:507-509; R worker_plane.py:2).

## 2. Relationship diagram

```
 OPENAI SERVICE (upstream)                                  THE PC (one Windows user)
 =========================                                  ==========================
 workspace  (upstream id chatgpt_account_id)                profile  (cg_profile entry | default | --codex-home)
   | contains 1..n                                            | has one
   v                                                          v
 member     (upstream id chatgpt_user_id) <--signed in as--- profile home (CODEX_HOME; may be shared: shareCodexHome)
   |                                                          |-- profile state  $CODEX_HOME/.dot_bridge
   |-- owns --> Dot                                           |     leases, profile gate, profile queue,
   |             |-- room (main conversation)                 |     fork creation slots, gateway records
   |             |-- source threads (orbit_cca* originator)   |-- profile gateway (serve on a fixed loopback port)
   |             |-- Dot cloud computer   Dot runtime         |     /v1  <-- model provider entry <-- agent
   |             `-- Dot computers: linked PC, Local Work host|     /mcp <-- MCP entry <-- agent
   |                                                          `-- MCP server (stdio) <-- MCP entry <-- agent
   |   source thread --fork (ThreadService/Fork)--> fork             worker_spawn --> Dot worker | Codex worker
   |                                                 |-- turns ---------> Dot worker --pays--> Dot credits
   |                                                 `-- + configuration -> container
   |                                                     (container Dot worker, or a no-turn fork held by a lease)
   |
   |-- owns --> configuration (asenvcfg_) --revision--> snapshot (made by a bake in a build draft)
   |              |  CreateOnboardingDraft = onboarding draft
   |              |-- start_thread=false --> draft ------------> container
   |              `-- start_thread=true  --> build draft ------> container (bake only)
   |                                                               |  guest mode
   |                                                               v
   |                                                             guest (UML Ubuntu: root, systemd, Docker)
   |                                                               `-- guest node --> tailnet (Tailscale)
   |-- may run --> Codex worker (billing basis codex_credits) --pays--> Codex credits   (opt-in, never a fallback)
   `-- quota: Dot credits | Codex credits (separate)

 shared state  ~/.dot_bridge  (every profile of THIS Windows user on THIS PC)
   container fork slot   bridge limit: 1 per workspace today, per member after fix #5
   draft slot            bridge limit: 1 per configuration
   cooldown, Dot worker limit records (member)

 lease (lease handle env-<32 hex>; bridge record) --records--> one container (of a draft, build draft or no-turn fork)
   `-- compute record (compute up only): admission R1-R8 (+ guest_tls, guest_tailnet), SSH routes, compute mode,
       SSH target, guest, checkpoint
```

## 3. The ways an agent can drive compute

```
 (1) PC agent                       (2) guest agent                        (3) container Dot worker
 your agent on the PC               an agent installed in the guest        a Dot worker with worker tools container
 Claude Code / Codex CLI            Codex CLI (codex + code-mode host)     worker_spawn(worker_tools=container)
 + their native subagents             | model calls over HTTPS               | its tools run in its OWN fork's
   |                                  v                                      v container (not a lease)
   | (a) compute ssh / NAME.dbr     reverse forward (ssh -R) over an       to reach a lease it needs its worker node,
   |     portal | tailnet |         SSH path that allows it:               a guest node and a tag-to-tag tailnet
   |     rendezvous (admission!)    Tailscale SSH access today              rule the current policy lacks
   | (b) env access (exec channel)    v
   | (c) Tailscale SSH access       forward relay (TLS) on the PC
   v                                  v
 lease -> container [-> guest]      forwarded gateway (fresh serve)         holds the container fork slot
                                    turn route dot_worker by default        (workspace scope today)
 per command: 3.9-4.4 s Tailscale   commands run natively in the guest
 SSH via DERP (BENCH:22); 5.2-5.4 s measured 33 s against 74 s for (1)     (4) attached worker: planned, increments
 portal (DESIGN:262)                (BENCH:24-33)                              3-4 in 0.2.x (DESIGN:320)
 Dot worker? only if its model      Dot worker? YES on turn route dot_worker:
 provider is a gateway on           one model-only Dot worker per conversation.
 dot_worker (fleet run was)         None with turn route room or its own provider.
```

`compute ssh` refuses every stock guest today: admission fails R4, R5 and `guest_tls` (DOGF:91). Tailscale SSH access
works on stock guests because it bypasses admission (BENCH:16). `COMPUTE-ONLY.md` has the full answer.

## 4. The operator's pairs, side by side

### 4.1 workspace, account, member, profile, Windows user

| Term | Is | Is not |
| --- | --- | --- |
| **workspace** | The ChatGPT space that holds members and billing. For a personal plan it is that person's own space. Upstream id: `chatgpt_account_id` (auth field `account_id`). | A profile, a folder, the Dot cloud computer, a file root, `/workspace`. |
| **member** | One ChatGPT user in a workspace (`chatgpt_user_id`). Owns Dots and configurations. | An assignment, a profile, the operator. |
| **profile** | The identity the bridge acts as: a profile home plus launch settings. From a cg_profile entry, the `default` profile or `--codex-home`. | A member. Two profiles can be two members of one workspace (ajam, polaris). Two profiles can also share one profile home on purpose (`shareCodexHome`). |
| **Windows user** | One Windows sign-in on the PC. Shared state, and so every bridge slot, belongs to it. | A member. Another Windows user or PC has its own slots for the same workspace. |
| account | Retired. It meant workspace, member, profile, a pool id or a Linux login. | Anything of ours. Upstream literals keep it in code font. |

### 4.2 Dot, Codex, and who pays

| Term | Is | Is not |
| --- | --- | --- |
| **Dot** | A ChatGPT Dot: a persistent assistant owned by a member, with a room, its own upstream threads, a Dot cloud computer, a Dot runtime and Dot computers. | A credit pool, a turn route value, or an adjective for a resource ("Dot draft", "Dot compute"). |
| **Dot credits** | The quota for room turns and Dot worker turns. The default. | Codex credits. There is no fallback between them. |
| **Codex CLI**, **ChatGPT Desktop**, **Codex Cloud** | Three products. ChatGPT Desktop is the app cg_profile launches (decision D03). | Bare "Codex" (retired); Codex Desktop, Codex app, Dot Desktop and bare Desktop (banned). The product name says nothing about who pays. |
| **Codex credits** | The Codex quota: plan usage limits and purchased Codex credits. Opt-in for bridge calls (`--allow-codex-credits`). Scope not measured. | A fallback. |
| **lease class** | The launch path of a lease's container: `draft`, `build_draft`, `fork`, `codex_cloud_task` (planned), `local_wsl` (planned). Each value says who pays at launch. | A product or a Dot: no value says Dot (decision D05). |

A Codex CLI session whose model provider is a gateway spends the credits of the gateway's turn route: Dot credits by
default, Codex credits only on `codex_worker` with `--allow-codex-credits`.

### 4.3 fork, draft, build draft, container, guest, lease

| Term | Is | Is not |
| --- | --- | --- |
| **fork** | A thread copied from a source thread (ThreadService/Fork). With a configuration it also gets a container. | A container. |
| **no-turn fork** | A fork used only for its container (`env start`, lease class `fork`). Needs a source thread; holds the container fork slot. No Dot worker and no model turn. | A Dot worker. |
| **onboarding draft** | What `CreateOnboardingDraft` returns: a container from a configuration, with or without a thread. | A configuration. |
| **draft** | An onboarding draft with no thread (`start_thread=false`), lease class `draft`. No Dot worker and no model turn can run in it. Needs backend-api and a complete Dot computer list. `env start --draft`, `compute up`. | A partial answer; a verb; a "Dot draft". |
| **build draft** | An onboarding draft with a thread, made by a bake. Held by a lease of class `build_draft`; occupies the draft slot. | Never written as bare "draft"; never lease class `draft`. |
| **container** | The platform's Linux sandbox of a fork or an onboarding draft (`ccarenv_`). No lifetime guarantee. | A VM, a machine, a host, the guest. |
| **guest** | Our UML Ubuntu computer inside a container in guest mode. | The container. On the released line "guest" still means the container in old text; that text is rewritten before 0.2.0. |
| **lease** | The bridge's record of one container it created (lease handle `env-<32 hex>`). | The container; a process lock (that is an owner lock). |

### 4.4 MCP server, MCP endpoint, gateway, model provider, MCP entry

| Term | Is | Is not |
| --- | --- | --- |
| **MCP server** | `dot_bridge mcp`, a stdio process for one client, for one profile by default (`--allow-cross-profile` and the per-call `profile` field widen it). Tool sets `workers`, `full`, `compute` (0.2.0). | A gateway. |
| **MCP endpoint** | `/mcp` on a gateway. Tool sets `workers`, `full`, `legacy`. Destructive tools need `--enable-destructive-tools`. | A separate process. |
| **gateway** | A running `dot_bridge serve`: model API at `/v1` plus an MCP endpoint at `/mcp`. Its turn route decides who answers and pays. | A model provider; a network gateway. |
| **profile gateway** | The gateway one profile keeps on a fixed loopback port (`gateway start`, `cg_profile launch`). Needs an isolated profile home. | "managed gateway", "pinned loopback provider". |
| **forwarded gateway** | A fresh gateway a remote host reaches through a forward relay and a reverse forward (`forwarded-gateway plan`, today `remote-mcp`). | The profile gateway; "only MCP" (it also wires a model provider). |
| **model provider** | A client setting that sends model calls to a gateway's `/v1` (`bridge`), or to the client's own provider (`builtin`: OpenAI for Codex CLI and ChatGPT Desktop, Anthropic for Claude Code). | A gateway, a billing choice, bare "provider". |
| **MCP entry** | A client setting that starts the MCP server or points at an MCP endpoint. | A model provider. |

### 4.5 Dot worker, Dot agent, Dot compute

| Term | Is | Is not |
| --- | --- | --- |
| **Dot worker** | A Dot thread the bridge drives to run turns on Dot credits. Usually a fork of a source thread (`fork`, `fork_full`); also a directly created thread (`prewarm_dot`, opt-in, no source thread) or the source used in place (`source_in_place`, off by default). Created by the MCP server, an MCP endpoint, a gateway, or `workers probe`, `doctor --live`, `mcp-probe --spawn`, `acceptance --live`. | The Dot itself (that is the room); a lease; an agent. |
| model-only Dot worker | A Dot worker with worker tools `none`. Every gateway conversation on turn route `dot_worker` is one. | A free path: it spends Dot credits, and a fork creation slot under the fork strategies. |
| container Dot worker | A Dot worker with worker tools `container`: its own fork's container. | A lease. |
| Dot agent | Retired: no such thing. Say Dot (in its room), Dot worker, or gateway-backed agent. | |
| Dot compute | Retired. Say lease (lease class `draft` or `fork`). "Dot capacity" is not a term either (decision D05). | |

### 4.6 Codex worker, Codex agent, Codex compute

| Term | Is | Is not |
| --- | --- | --- |
| **Codex worker** | A thread the bridge creates to run turns on Codex credits: billing basis `codex_credits`, no Dot service labels (R worker_plane.py:141-147). Two drivers: `worker_spawn turn_route=codex_worker` (reported `codex_worker`) and a gateway on turn route `codex_worker` (reported `codex_worker_prewarm`). Needs `--allow-codex-credits`. Delegations and project sessions use it. | A native subagent; a fallback; any thread marked `aeon_child` (prewarm_dot Dot workers carry it too, R asb.py:1679). |
| Codex agent | Retired. Say Codex CLI agent or ChatGPT Desktop agent, and name its model provider (a gateway, or the client's own model provider). | |
| Codex compute | Retired. Say a Codex Cloud task lease (lease class `codex_cloud_task`, planned, increment 6; Codex credits behind explicit opt-in). | |

### 4.7 subagent, worker, agent

| Term | Is | Is not |
| --- | --- | --- |
| **agent** | An AI agent runtime the operator runs: Claude Code, Codex CLI, ChatGPT Desktop. | A Dot worker; the `agent` login (code font). |
| **subagent** | A child agent an agent runtime starts natively (Claude Code subagents, Codex CLI `multi_agent`, a Dot worker's collaboration subagents). | A Codex worker. |
| **worker** | A model thread the bridge drives: a Dot worker or a Codex worker. | A process, a Cloudflare Worker, a configuration, a lease, a fleet session, a delegation. |

### 4.8 worker_spawn, delegation, project session, fleet session, room turn

| Work unit | Started by | Who answers | Uses a Dot worker? | Pays |
| --- | --- | --- | --- | --- |
| spawn | `worker_spawn` (MCP) | Dot worker or Codex worker | yes (turn route `dot_worker`) | Dot credits; Codex credits opt-in |
| delegation | `delegation start` / `delegation_start` | room or Codex worker | never | Dot credits or Codex credits |
| project session | `project run` / `project_*` | room or Codex worker | never | Dot credits or Codex credits |
| fleet session | `fleet run` | a local Codex CLI session on the profile gateway | yes, on the gateway's default turn route | gateway's turn route |
| room turn | `dot send`, a gateway on turn route `room` | the Dot in its room | no | Dot credits |

### 4.9 env access versus compute

| | env access | compute |
| --- | --- | --- |
| Creates | `env start` (no-turn fork) or `env start --draft` (draft) on the worker configuration | `compute up`: a draft on a compute configuration, guest by default |
| Record | lease | lease with a compute record (compute lease) |
| Transport | exec channel (no SSH) | SSH routes `portal`, `tailnet`, `rendezvous` |
| Admission | none | R1-R8, plus `guest_tls`, `guest_tailnet` in guest mode |
| MCP tools | `env_start`, `env_exec`, `env_read`, `env_write`, `env_status`, `env_stop` (tool set `full`); `env_ls`, `env_push`, `env_pull`, `env_info`, `env_history` added in 0.2.0 | none yet; tool set `compute` is required for 0.2.0 (COMPUTE-ONLY.md R2) |
| Removal | `env stop`, then `env gc` | `compute down`, then `compute reap` |
| Line | released 0.1.16 and both compute branches | compute line only |

### 4.10 PC, linked PC, gateway host, remote host, Dot cloud computer, container, guest, local WSL

| Term | Is |
| --- | --- |
| **PC** | The operator's Windows computer. |
| **linked PC** | A PC linked to a Dot as one of its Dot computers. |
| **gateway host** | The computer that runs a gateway (normally the PC). |
| **remote host** | A computer that reaches a forwarded gateway through a reverse forward. |
| **Local Work host** | A Linux computer serving Local Work for a Dot. |
| **Dot cloud computer** | The Dot's own persistent cloud computer. Never a lease. |
| **container** / **guest** | The platform sandbox of a fork or draft / our UML computer inside it. |
| local WSL | A planned lease class on the PC (`local_wsl`, increment 5). |

### 4.11 default, fallback, redundancy, alias

| Word | Meaning here |
| --- | --- |
| default | What happens when no option is given. A changed default names the kept alternative and how to select it. |
| fallback | What runs automatically when the primary path fails (for example passt behind podnet). |
| redundancy | A second way to do the same thing, kept on purpose (for example env access beside compute SSH). |
| alias | A second spelling of one option or command. Kept, renamed to a clean spelling, or merged only with approval. |

`NO-REMOVAL.md` lists every one of them.

## 5. Prerequisites: who needs what

Read "Needs first" as "must exist before". "Needs free at runtime" lists bridge locks that must be free when the
thing is created; a busy lock is a bridge limit, never a service fact.

The chains the operator asked about, in order (each step must exist or be free before the next):

| Thing | Chain |
| --- | --- |
| Model-only Dot worker | profile signed in as a member -> the member's Dot -> a usable source thread (or a seed by the source seed policy; none needed for `prewarm_dot`) -> an MCP server, MCP endpoint or gateway, or a CLI command that creates one (`workers probe`, `doctor --live`, `mcp-probe --spawn`, `acceptance --live`) -> a free fork creation slot (fork strategies only). Spends Dot credits. |
| Container Dot worker | all of the above -> worker configuration (or the base configuration fallback; the offline configuration for `network=false`) -> free profile gate -> profile queue turn -> no cooldown -> free container fork slot (workspace scope today). |
| PC read-only Dot worker | model-only chain -> `serve` with `--worker-tools pc_readonly` and `--worker-pc-root` -> a linked PC reachable through the ChatGPT Desktop exec relay. |
| Codex worker | profile signed in -> `--allow-codex-credits` on the server or call. No Dot needed. Spends Codex credits. |
| Draft lease (`env start --draft`) | profile signed in -> backend-api reachable and the member's Dot computer list complete -> a verified worker configuration (or numbered worker configuration) with no current upstream draft -> a free draft slot. No thread, no Dot worker, no model turn. |
| No-turn fork lease (`env start`) | profile signed in -> a source thread -> worker configuration (or base) -> free profile gate -> free container fork slot. No Dot worker, no model turn. |
| Compute lease (`compute up`) | profile signed in -> backend-api reachable and the member's Dot computer list complete -> compute configuration (created once with `cloudenv create --config-name "dot-bridge compute"`; never deleted) -> guest bake with eight pinned inputs (guest mode) -> profile timer (R8) -> a free draft slot -> admission R1-R8, plus `guest_tls` and `guest_tailnet` in guest mode -> SSH routes. OpenSSH on the PC. No Dot worker, no model turn. |
| Guest node | guest -> tailnet credential (`DOT_BRIDGE_TS_CREDENTIAL_FILE`) -> tag policy for `tag:dot-cloud-workers`; ephemeral by default, persistent with `--persistent-tailnet`. |
| Tailscale SSH access | guest node -> a tailnet policy that lets the operator reach the tag. Outside admission. |
| Profile gateway | profile with an isolated profile home (not `shareCodexHome`) -> the cg_profile `gateway` object with a port -> a token. |
| Forwarded gateway (guest agent) | a fresh gateway on the PC (turn route `dot_worker` by default) -> forward relay (TLS; OpenSSL 1.1.1+ on the PC) -> an SSH path to the remote host that allows a loopback reverse forward (Tailscale SSH access today; the guest sshd once admission passes; never the lease sshd) -> a per-target token on the remote host -> on the remote host: POSIX shell, Python 3.8+, Codex CLI (`codex` plus `codex-code-mode-host`). |
| Fleet session | profile gateway -> the profile's model provider set to it -> Codex CLI. Spends the gateway's turn route credits. |
| Profile pool | two or more profiles: distinct members of one workspace (`member` kind) or distinct workspaces (`workspace` kind) -> explicit consent -> a gateway that uses it. |
| Worker node (`tailnet join`) | a container Dot worker -> tailnet credential -> tag policy. |

<!-- generated:glossary_prerequisites -->
| Thing | Owner | Needs first | Needs free at runtime | Status |
| --- | --- | --- | --- | --- |
| operator | operator | nothing |  | defined |
| PC | operator_pc | nothing |  | defined |
| Windows user | operator_pc | PC |  | defined |
| workspace | openai_service | nothing |  | defined |
| member | chatgpt_workspace | workspace |  | defined |
| profile | operator_pc | profile home |  | defined |
| profile home | operator_pc | nothing |  | defined |
| profile state | dot_bridge | profile home |  | defined |
| shared state | dot_bridge | Windows user |  | defined |
| profiles file | operator_pc | nothing |  | defined |
| principal | dot_bridge | gateway |  | defined |
| gateway host | operator_pc | gateway |  | defined |
| remote host | operator | nothing |  | defined |
| OpenAI service | openai_service | nothing |  | defined |
| backend-api | openai_service | nothing |  | defined |
| ASB API | openai_service | nothing |  | defined |
| exec recorder | dot_bridge | Codex CLI |  | defined |
| Codex CLI | codex_cli | nothing |  | defined |
| ChatGPT Desktop | codex_cli | profile |  | defined |
| Codex Cloud | openai_service | member |  | defined |
| Claude Code | claude_code | nothing |  | defined |
| Dot credits | openai_service | member |  | defined |
| Codex credits | openai_service | member |  | defined |
| quota | openai_service | member |  | defined |
| billing basis | dot_bridge | worker strategy |  | defined |
| service limit | openai_service | nothing |  | defined |
| bridge limit | dot_bridge | nothing |  | defined |
| limit window | openai_service | quota |  | defined |
| context window | openai_service | nothing |  | defined |
| Dot | openai_service | member |  | defined |
| room | openai_service | Dot |  | defined |
| source thread | openai_service | Dot |  | defined |
| source seed policy | dot_bridge | profile |  | defined |
| Dot cloud computer | openai_service | Dot |  | defined |
| Dot runtime | openai_service | Dot |  | defined |
| Dot computer | openai_service | Dot |  | defined |
| linked PC | openai_service | Dot; PC |  | defined |
| Local Work | openai_service | Dot; member |  | defined |
| Local Work host | operator | Local Work |  | defined |
| room fallback | dot_bridge | room |  | defined |
| thread | openai_service | nothing |  | defined |
| turn | openai_service | thread |  | defined |
| fork | openai_service | source thread |  | defined |
| no-turn fork | openai_service | source thread; one of: worker configuration or base configuration | container fork slot, profile gate | defined |
| configuration | openai_service | member |  | defined |
| configuration revision | openai_service | configuration |  | defined |
| snapshot | openai_service | configuration revision; bake |  | defined |
| bake | dot_bridge | configuration | draft slot | defined |
| guest bake | dot_bridge | compute configuration; guest kit |  | defined |
| onboarding draft | openai_service | configuration |  | defined |
| draft | openai_service | configuration; backend-api; Dot computer | draft slot | defined |
| build draft | openai_service | configuration | draft slot | defined |
| container | openai_service | one of: fork or onboarding draft |  | defined |
| guest | dot_bridge | compute lease; guest bake; profile timer |  | defined |
| compute mode | dot_bridge | compute lease |  | defined |
| SSH target | dot_bridge | compute lease |  | defined |
| guest name | dot_bridge | guest |  | defined |
| SSH host alias | dot_bridge | lease |  | defined |
| guest network | dot_bridge | guest |  | defined |
| guest kit | dot_bridge | nothing |  | defined |
| lease class | dot_bridge | lease |  | defined |
| worker configuration | openai_service | configuration |  | defined |
| base configuration | openai_service | nothing |  | defined |
| offline configuration | openai_service | configuration |  | defined |
| compute configuration | openai_service | configuration |  | defined |
| numbered configuration | openai_service | configuration |  | defined |
| lease sshd | dot_bridge | compute lease |  | defined |
| guest sshd | dot_bridge | guest |  | defined |
| lease | dot_bridge | profile; one of: draft or build draft or no-turn fork |  | defined |
| lease handle | dot_bridge | lease |  | defined |
| compute lease | dot_bridge | lease; compute configuration; profile timer |  | defined |
| compute record | dot_bridge | lease |  | defined |
| profile timer | dot_bridge | profile |  | defined |
| slot | dot_bridge | nothing |  | defined |
| container fork slot | dot_bridge | shared state; workspace |  | defined |
| draft slot | dot_bridge | shared state; configuration |  | defined |
| fork creation slot | dot_bridge | profile state |  | defined |
| profile gate | dot_bridge | profile state |  | defined |
| profile queue | dot_bridge | profile state |  | defined |
| container admission | dot_bridge | profile gate; profile queue; cooldown; container fork slot |  | defined |
| cooldown | dot_bridge | shared state |  | defined |
| admission | dot_bridge | compute record |  | defined |
| core checks | dot_bridge | admission |  | proposed |
| tool checks | dot_bridge | admission |  | proposed |
| checkpoint | dot_bridge | lease |  | defined |
| owner process | dot_bridge | nothing |  | defined |
| owner lock | dot_bridge | owner process |  | defined |
| agent | operator | nothing |  | defined |
| subagent | operator | agent |  | defined |
| gateway-backed agent | operator | agent; model provider |  | defined |
| worker | dot_bridge | profile |  | defined |
| Dot worker | dot_bridge | profile; Dot | fork creation slot | defined |
| Codex worker | dot_bridge | profile; Codex credits |  | defined |
| worker tools | dot_bridge | Dot worker |  | defined |
| turn route | dot_bridge | nothing |  | defined |
| spawn | dot_bridge | one of: MCP server or MCP endpoint |  | defined |
| assignment | dot_bridge | spawn |  | defined |
| batch | dot_bridge | spawn |  | defined |
| spare worker | dot_bridge | gateway; Dot worker |  | defined |
| Dot worker set | dot_bridge | profile |  | defined |
| worker strategy | dot_bridge | nothing |  | defined |
| worker generation | dot_bridge | spawn |  | defined |
| delegation | dot_bridge | one of: room or Codex worker |  | defined |
| project session | dot_bridge | one of: room or Codex worker |  | defined |
| fleet session | dot_bridge | profile gateway; Codex CLI; model provider |  | defined |
| compute | dot_bridge | profile |  | defined |
| compute-only use | operator | profile; one of: env access or compute lease or Tailscale SSH access |  | defined |
| env access | dot_bridge | one of: lease or Dot worker or Dot cloud computer or linked PC |  | defined |
| drive pattern | operator | nothing |  | defined |
| PC agent | operator | agent; one of: compute lease or env access or Tailscale SSH access |  | defined |
| guest agent | operator | guest; Codex CLI; forwarded gateway; one of: Tailscale SSH access or SSH route |  | defined |
| attached worker | dot_bridge | Dot worker; guest |  | planned |
| Tailscale SSH access | tailscale | guest node |  | defined |
| MCP server | dot_bridge | profile |  | defined |
| MCP endpoint | dot_bridge | gateway |  | defined |
| MCP session | dot_bridge | one of: MCP server or MCP endpoint |  | defined |
| MCP entry | codex_cli | one of: MCP server or MCP endpoint |  | defined |
| tool set | dot_bridge | nothing |  | defined |
| gateway | dot_bridge | profile |  | defined |
| profile gateway | dot_bridge | gateway; profile home |  | defined |
| forwarded gateway | dot_bridge | gateway; forward relay; reverse forward; remote host |  | defined |
| container model alias | dot_bridge | gateway |  | defined |
| room model prefix | dot_bridge | gateway; room |  | defined |
| model provider | codex_cli | gateway |  | defined |
| profile pool | dot_bridge | profile; gateway |  | defined |
| bridge wiring | dot_bridge | profile |  | defined |
| usage passthrough | dot_bridge | profile gateway |  | defined |
| ChatGPT Desktop auth mode | codex_cli | profile gateway |  | defined |
| file root | dot_bridge | one of: MCP server or gateway |  | defined |
| SSH route | dot_bridge | compute lease |  | defined |
| owner portal | openai_service | container |  | defined |
| portal relay | dot_bridge | compute configuration; owner portal |  | defined |
| rendezvous relay | cloudflare | nothing |  | defined |
| forward relay | dot_bridge | gateway |  | defined |
| reverse forward | dot_bridge | forward relay |  | defined |
| exec channel | openai_service | container |  | defined |
| ChatGPT Desktop exec relay | codex_cli | linked PC; ChatGPT Desktop |  | defined |
| tailnet | tailscale | nothing |  | defined |
| tailnet node | tailscale | tailnet |  | defined |
| guest node | tailscale | guest; tailnet |  | defined |
| worker node | tailscale | Dot worker; tailnet |  | defined |
| DERP relay | tailscale | tailnet |  | defined |
| control relay | dot_bridge | tailnet |  | defined |
<!-- /generated:glossary_prerequisites -->

## 6. How to talk about limits

- **Two kinds only.** A *bridge limit* is a lock or cap dot_bridge enforces itself. A *service limit* is a refusal the
  OpenAI service returns. Every sentence that states a cap names its kind.
- **Bridge limit sentence:** "Bridge limit: at most N THING per SCOPE. Change it with SETTING." If there is no setting,
  say "fixed". Scope words: member, workspace, profile, configuration, MCP session, Windows user, gateway. Never
  "account".
- **Service limit sentence:** "Service limit (measured YYYY-MM-DD): ..." with a file:line, or "Service limit (not
  measured): ...".
- **Measured versus assumed.** A measurement names the date, the evidence file and what was run. Anything else is an
  assumption and says so ("bridge assumption, not measured").
- **Scope is per Windows user.** Every slot lives in shared state of one Windows user on one PC. Another PC or Windows
  user has its own slots for the same workspace (R container_lock.py:64-72).
- **Holding, not reserving.** A slot is held. Nothing is reserved upstream. A slot has no lifetime; a lease does.
- **Name the lock that refused.** Container admission checks the profile gate, the cooldown, the profile queue and
  then the container fork slot; a refusal names which one and its scope (R agents.py:3540-3568).
- **Do not borrow a service word for a bridge refusal.** `cloud_env_busy` is raised for bridge slot refusals, a
  bridge cooldown after a service refusal, the service's own `caas_session_limit_reached`, the bridge limit of 8
  running workers per MCP session, and an exhausted retry budget. It splits per raise site (RN-0301): `slot_busy`
  (with a `cause`), `cooldown_active`, `service_capacity_refused`, `worker_capacity_busy`,
  `container_admission_retry_exhausted`. A bridge lock refusal never says "container capacity".

<!-- generated:glossary_limits -->
| Lock or limit | Kind | What it is | Measured service behaviour |
| --- | --- | --- | --- |
| service limit | service | A limit the OpenAI service enforces, seen as a refusal (for example caas_session_limit_reached, the Dot's daily limit, a Codex quota limit). Help says Service limit, with the measurement date or not measured. |  |
| bridge limit | bridge | A limit dot_bridge enforces itself: slots, the profile gate, 4 assignments per spawn, 8 running workers per MCP session, the 30 s wait cap. Help says Bridge limit and names the setting that changes it, or says fixed. |  |
| slot | bridge | A bridge-local lock file that lets at most N holders use something at once. Holding a slot is holding, never reserving. A slot is never a service fact and has no lifetime of its own. |  |
| container fork slot | bridge | Bridge limit: one fork with a container at a time per workspace today (per member after fix #5), counted only among the profiles of one Windows user on this PC. Container Dot workers and no-turn forks share it. Service behaviour measured 2026-12-19: 2 forks per member and 4 at once ran with no refusal. | 2026-12-19: 2 no-turn forks per member, 4 at once, no refusal (DOGF:93; FRIC:62-67). 2026-12-16: an ajam fork and a polaris fork together (V1-report.md:48). |
| draft slot | bridge | Bridge limit: one draft or build draft per configuration, in shared state. Service facts: two drafts did run together on one configuration (V1-report.md:6); a simultaneous create was refused with HTTP 409 (V1-report.md:22); the configuration record names one current draft. Numbered configurations add draft slots. | V1-report.md:6, 22 (2026-12-16). |
| fork creation slot | bridge | Bridge limit: fork creations at once per profile across processes, default 2 (range 1-8), set by DOT_BRIDGE_FORK_CREATION_SLOTS (today DOT_BRIDGE_FORK_CONCURRENCY). Only the fork and fork_full worker strategies take one. |  |
| profile gate | bridge | Bridge limit: one container request in flight per profile (lock file D/profile-gate.json, today `D/managed-container.json`). A second request is refused at once; the profile queue orders waiting requests. |  |
| profile queue | bridge | The on-disk first-in first-out queue of container requests of one profile (reason `managed_fifo` today). queue_timeout_s bounds the wait. |  |
| container admission | bridge | The bridge's ordered checks before a container fork starts: the profile gate, the cooldown, the profile queue, then the container fork slot. Results report which lock blocked and that lock's scope (today the field `managed_slot`). |  |
| cooldown | bridge | Bridge backoff after a service capacity refusal, 5 to 600 s, kept in shared state (and a wait estimate in profile state). |  |
<!-- /generated:glossary_limits -->

Measured service facts to quote (and only these):

| Fact | Evidence |
| --- | --- |
| 2 no-turn forks per member and 4 at once ran with no refusal and no `caas_session_limit_reached`. | 2026-12-19, DOGF:93, FRIC:62-67 |
| An ajam fork and a polaris fork ran together. | 2026-12-16, V1-report.md:48 |
| Two drafts ran together on one configuration. | V1-report.md:6 |
| A simultaneous create on one configuration was refused (HTTP 409, RPC 10). | V1-report.md:22 |
| An unrenewed draft stopped at its original 6 h deadline despite exec traffic. | DESIGN.md:302 (FOSS finding #4) |
| Not measured: the service scope of Dot credits, Codex credits and container slots (member or workspace). | DESIGN.md:322 |

## 7. Canonical entries

Each entry: **canonical** (`id`). Definition. Owner. Needs. Relations. Measured facts. Never mix with. Retired words it
takes over. Forms (the spellings on each surface; `NAMING-RULES.md` says how they are derived). Evidence.

<!-- generated:glossary_entries -->
### Identity and scope

- **operator** (`operator`). The person who owns the PC, the profiles and the decisions. MCP text calls this person the user, because MCP clients do; docs and help say operator or you.
  - *Owner:* The human operator.
  - *Needs first:* nothing.
  - *Relations:* owns profile.
  - *Never mix with:* member (The operator is the human; a member is a ChatGPT user); agent (The operator is the human; an agent is software).
- **PC** (`pc`). The operator's Windows computer, where dot_bridge, cg_profile and the clients run.
  - *Owner:* The operator's Windows PC, its Windows users and their files (cg_profile, profile homes).
  - *Needs first:* nothing.
  - *Relations:* has Windows user.
  - *Never mix with:* linked PC (Every linked PC is a PC; the operator's PC is a linked PC only if linked to a Dot); gateway host (The gateway host is usually the PC, but a gateway can run elsewhere).
  - *Takes over from retired words:* host (bare), machine.
- **Windows user** (`windows_user`). One Windows sign-in on the PC. Shared state, and so every bridge slot, is per Windows user: another Windows user or another PC has its own slots for the same workspace.
  - *Owner:* The operator's Windows PC, its Windows users and their files (cg_profile, profile homes).
  - *Needs first:* PC.
  - *Relations:* has shared state.
  - *Never mix with:* member (Shared state is per Windows user; slots were keyed by workspace; neither is a member).
  - *Evidence:* R container_lock.py:64-72 (Path.home() / .dot_bridge / compute / sha256(workspace id)).
- **workspace** (`workspace`). The ChatGPT space that holds members and billing: a team or business workspace, or the single-person space of a personal plan. Upstream calls its id `chatgpt_account_id` (auth field `account_id`).
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* nothing.
  - *Relations:* contains member.
  - *Never mix with:* member (A workspace contains members; the auth account_id is the workspace id, not a member id); profile (A profile is a local identity; several profiles can sign in to one workspace); Dot cloud computer (The Dot cloud computer was called the Dot workspace); file root (workspace=off|read|write meant file access, not the ChatGPT workspace).
  - *Takes over from retired words:* account.
  - *Forms:* plural `workspaces`; id_field `workspace_id`; digest_field `workspace_digest`.
  - *Evidence:* R auth.py:100-108, 143-146.
- **member** (`member`). One ChatGPT user inside a workspace (upstream claim `chatgpt_user_id`). Its identity is the workspace id plus the user id. A member owns Dots and configurations. The bridge keys its Dot worker limit records by member.
  - *Owner:* The ChatGPT workspace and its admins.
  - *Needs first:* workspace.
  - *Relations:* part of workspace; owns Dot; owns configuration; pays with Dot credits; pays with Codex credits.
  - *Never mix with:* workspace (A workspace contains members; the auth account_id is the workspace id, not a member id); profile (A profile signs in as a member; two profiles can be two members of one workspace (ajam, polaris)); assignment (A batch unit is an assignment, never a member); operator (The operator is the human; a member is a ChatGPT user); Windows user (Shared state is per Windows user; slots were keyed by workspace; neither is a member).
  - *Takes over from retired words:* account, user (for a workspace member).
  - *Forms:* plural `members`; id_field `member_id`; digest_field `member_digest`.
  - *Evidence:* Service scope of Dot credits per member: bridge assumption, not measured (R dot_limits.py:189-203).
- **profile** (`profile`). The identity the bridge acts as: one profile home (CODEX_HOME) and its launch settings. Named by a cg_profile entry, the built-in default profile, or an explicit --codex-home. Several profiles can sign in as different members of one workspace. Several profiles can share one profile home (cg_profile shareCodexHome); such a profile cannot run a profile gateway.
  - *Owner:* The operator's Windows PC, its Windows users and their files (cg_profile, profile homes).
  - *Needs first:* profile home.
  - *Relations:* has profile home; signed in as member.
  - *Never mix with:* workspace (A profile is a local identity; several profiles can sign in to one workspace); member (A profile signs in as a member; two profiles can be two members of one workspace (ajam, polaris)).
  - *Takes over from retired words:* account.
  - *Forms:* cli_flag `--profile`; mcp_field `profile`.
  - *Evidence:* CGP:153, 1135, 1214-1219.
- **profile home** (`profile_home`). The CODEX_HOME folder of a profile: auth.json, config.toml and profile state. Path key H. The default profile home is ~/.codex.
  - *Owner:* The operator's Windows PC, its Windows users and their files (cg_profile, profile homes).
  - *Needs first:* nothing.
  - *Relations:* has profile state.
  - *Never mix with:* shared state (~/.codex and ~/.dot_bridge both live in the Windows user's home folder).
  - *Takes over from retired words:* home (bare).
  - *Forms:* cli_flag `--codex-home`; env_var `CODEX_HOME`; path_key `H`.
- **profile state** (`profile_state`). The bridge folder inside one profile home, $CODEX_HOME/.dot_bridge: leases, the profile gate, the profile queue, fork creation slots and profile gateway records. Path key D.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* profile home.
  - *Relations:* part of profile home.
  - *Never mix with:* shared state (Same folder name .dot_bridge; one per profile home, one per Windows user).
  - *Forms:* path `$CODEX_HOME/.dot_bridge`; path_key `D`.
- **shared state** (`shared_state`). The bridge folder ~/.dot_bridge in the Windows user's home folder, shared by every profile of that Windows user on this PC: container fork slots, draft slots, cooldowns and Dot worker limit records.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* Windows user.
  - *Relations:* has container fork slot; has draft slot.
  - *Never mix with:* profile state (Same folder name .dot_bridge; one per profile home, one per Windows user); profile home (~/.codex and ~/.dot_bridge both live in the Windows user's home folder).
  - *Forms:* path `~/.dot_bridge`.
- **profiles file** (`profiles_file`). The cg_profile JSON file that lists profiles and their settings (default ~/.cg_profiles.json). cg_profile backup copies it.
  - *Owner:* The operator's Windows PC, its Windows users and their files (cg_profile, profile homes).
  - *Needs first:* nothing.
  - *Relations:* contains profile.
  - *Never mix with:* configuration (cg_profile's config file is the profiles file; a configuration is an upstream recipe).
  - *Forms:* cli_flag `--profiles-file`; cg_profile_key `-ProfilesFile`; path `~/.cg_profiles.json`.
- **principal** (`principal`). The identity of a gateway caller: tok:<digest>:<profile>, loopback-anon, or the profile gateway itself (value `managed-gateway` today, `profile-gateway` proposed).
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* gateway.
  - *Relations:* part of gateway.
  - *Never mix with:* owner process (A gateway caller versus a local process).
  - *Forms:* value_of `principal_kind.tok`.
  - *Evidence:* R profiles.py:390, 500.
- **gateway host** (`gateway_host`). The computer that runs a gateway, normally the PC. Operator commands for that gateway run there.
  - *Owner:* The operator's Windows PC, its Windows users and their files (cg_profile, profile homes).
  - *Needs first:* gateway.
  - *Relations:* has gateway.
  - *Never mix with:* PC (The gateway host is usually the PC, but a gateway can run elsewhere); remote host (A remote host reaches a forwarded gateway that runs on the gateway host).
  - *Takes over from retired words:* host (bare).
- **remote host** (`remote_host`). A computer that reaches a forwarded gateway through a reverse forward: a guest, a server, or another PC. It needs a POSIX shell and Python 3.8 or newer (3.11 for a custom remote config file).
  - *Owner:* The human operator.
  - *Needs first:* nothing.
  - *Relations:* reached through reverse forward.
  - *Never mix with:* gateway host (A remote host reaches a forwarded gateway that runs on the gateway host).
  - *Takes over from retired words:* host (bare).
  - *Evidence:* README:529; R remote_mcp.py:408-412.

### Products and APIs

- **OpenAI service** (`openai_service`). OpenAI's servers as a whole: backend-api, the ASB API and Codex Cloud. Short form: the service.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* nothing.
  - *Relations:* has backend-api; has ASB API.
- **backend-api** (`backend_api`). The ChatGPT backend-api: Dots, rooms, threads and Dot computers.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* nothing.
  - *Relations:* part of OpenAI service.
  - *Takes over from retired words:* backend (bare), plane.
  - *Forms:* env_var `DOT_BRIDGE_BACKEND_API_URL`; cli_flag `--backend-api-url`.
- **ASB API** (`asb_api`). The Codex Cloud gRPC API (upstream name ASB). It creates forks, onboarding drafts, configurations and containers. Calling it does not by itself spend Codex credits.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* nothing.
  - *Relations:* part of OpenAI service.
  - *Takes over from retired words:* plane.
  - *Forms:* cli_flag `--asb-url`; env_var `DOT_BRIDGE_ASB_URL`; error_prefix `asb`.
- **exec recorder** (`exec_recorder`). The bridge's local recorder, policy proxy and wrapper for Codex CLI exec-server threads (the recorder command family).
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* Codex CLI.
  - *Relations:* records thread.
  - *Takes over from retired words:* plane.
  - *Forms:* cli_family `recorder`; mcp_tool_prefix `recorder`.
- **Codex CLI** (`codex_cli`). OpenAI's command-line coding agent (codex). Version 0.177.4 has native subagents (feature multi_agent on by default, multi_agent_v2 opt-in).
  - *Owner:* Codex CLI and ChatGPT Desktop, and their settings files.
  - *Needs first:* nothing.
  - *Relations:* kind of agent.
  - *Never mix with:* ChatGPT Desktop (Two products).
  - *Takes over from retired words:* Codex (bare), Dot agent / Codex agent.
- **ChatGPT Desktop** (`chatgpt_desktop`). The ChatGPT desktop app that cg_profile launches, one isolated instance per profile (product name: decision D03, 2026-12-19).
  - *Owner:* Codex CLI and ChatGPT Desktop, and their settings files.
  - *Needs first:* profile.
  - *Relations:* kind of agent.
  - *Never mix with:* Codex CLI (Two products).
  - *Takes over from retired words:* Codex (bare).
  - *Evidence:* R and D carry 6 'Codex app', 3 'Dot Desktop' and 24 'Codex Desktop' hits in src and README (2026-12-19), for example R cli.py:1356, 1420; R cloud_worker_env.py:777-808; R acceptance.py:7, 508 (RN-0107).
- **Codex Cloud** (`codex_cloud`). OpenAI's cloud coding product. Its own docs call a configuration an `environment`. A Codex Cloud task as a lease (lease class codex_cloud_task) is planned (DESIGN increment 6); it would spend Codex credits behind explicit opt-in.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* member.
  - *Relations:* pays with Codex credits.
  - *Never mix with:* container model alias (A -cloud model is a container Dot worker on Dot credits, not Codex Cloud (RT-05)); Codex credits (A product versus a quota; Codex in a product name says nothing about who pays).
  - *Takes over from retired words:* Codex (bare).
- **Claude Code** (`claude_code`). Anthropic's command-line coding agent. It has native subagents. dot_bridge can wire it to a gateway (dot_bridge claude, use bridge --client claude-code).
  - *Owner:* Claude Code and its settings files.
  - *Needs first:* nothing.
  - *Relations:* kind of agent.
  - *Forms:* value_of `client.claude-code`.

### Quotas, credits and limits

- **Dot credits** (`dot_credits`). The quota that pays room turns and Dot worker turns. The default for every bridge call. The bridge never falls back from Dot credits to Codex credits.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* member.
  - *Relations:* part of quota.
  - *Never mix with:* lease class (Each lease class says who pays at launch: draft and fork run no model turn; codex_cloud_task spends Codex credits); Codex credits (Two separate quotas).
- **Codex credits** (`codex_credits`). The Codex quota: plan usage limits and any purchased Codex credits. Codex workers and the client's built-in OpenAI model provider spend it. Opt-in for bridge calls with --allow-codex-credits. Scope (member or workspace): not measured.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* member.
  - *Relations:* part of quota.
  - *Never mix with:* Dot credits (Two separate quotas); Codex Cloud (A product versus a quota; Codex in a product name says nothing about who pays).
  - *Takes over from retired words:* Codex (bare).
  - *Forms:* cli_flag `--allow-codex-credits`; cg_profile_key `gateway.allowCodexCredits`.
- **quota** (`quota`). The model-use allowance the service reports for a profile's sign-in: Dot credits and Codex credits, each with limit windows. The quota command shows both.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* member.
  - *Relations:* has limit window.
  - *Measured:* Scope (member or workspace): not measured (DESIGN.md:322). Never call it this member's quota (RT-19).
  - *Never mix with:* bridge limit (The quota is the service's allowance; bridge limits are local).
  - *Forms:* cli_family `quota`; mcp_tool_prefix `quota`.
- **billing basis** (`billing_basis`). What Dot quota admission rests on for a worker strategy: client_service_label (prewarm_dot), forked_dot_thread (fork, fork_full), shared_dot_thread (source_in_place) or codex_credits (Prewarm Codex workers).
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* worker strategy.
  - *Relations:* part of worker strategy.
  - *Never mix with:* turn route (What quota admission rests on versus who answers).
  - *Forms:* json_field `billing_basis`.
  - *Evidence:* R worker_plane.py:141-147.
- **service limit** (`service_limit`). A limit the OpenAI service enforces, seen as a refusal (for example caas_session_limit_reached, the Dot's daily limit, a Codex quota limit). Help says Service limit, with the measurement date or not measured.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* nothing.
  - *Never mix with:* slot (A slot is a bridge lock, never a service fact); bridge limit (Help must say which one it states).
- **bridge limit** (`bridge_limit`). A limit dot_bridge enforces itself: slots, the profile gate, 4 assignments per spawn, 8 running workers per MCP session, the 30 s wait cap. Help says Bridge limit and names the setting that changes it, or says fixed.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* nothing.
  - *Never mix with:* service limit (Help must say which one it states); quota (The quota is the service's allowance; bridge limits are local).
- **limit window** (`limit_window`). A quota reset period, such as five hours or a week.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* quota.
  - *Relations:* part of quota.
  - *Never mix with:* context window (Both were 'window').
  - *Takes over from retired words:* window (bare).
  - *Forms:* json_field `limit_window`.
- **context window** (`context_window`). The number of tokens a model can hold for one thread. 872000 is the bridge's fallback maximum when the model maximum is unknown.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* nothing.
  - *Never mix with:* limit window (Both were 'window').
  - *Takes over from retired words:* window (bare).
  - *Forms:* cli_flag `--context-window`; json_field `context_window`.
  - *Evidence:* R agent_spec.py:92.

### The Dot side

- **Dot** (`dot`). A ChatGPT Dot: a persistent assistant owned by a member, with one room, its own upstream threads, a Dot cloud computer and linked PCs.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* member.
  - *Relations:* has room; has source thread; has Dot cloud computer; has Dot runtime.
  - *Never mix with:* room (The room is the Dot's main conversation; a room turn is the Dot answering itself).
  - *Takes over from retired words:* Orbit, dots (identifier or value).
  - *Forms:* plural `Dots`; cli_family `dot`; cli_flag `--dot`; mcp_tool_prefix `dot`.
- **room** (`room`). The Dot's persistent main conversation. A room turn is the Dot answering itself; room turns are serialized per Dot.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* Dot.
  - *Relations:* part of Dot; pays with Dot credits.
  - *Never mix with:* Dot (The room is the Dot's main conversation; a room turn is the Dot answering itself); Dot worker (Both pay Dot credits; the room is serialized, Dot workers are separate threads); source thread (Forks copy source threads, not the room).
  - *Takes over from retired words:* Dot agent / Codex agent, Orbit, coordinator, dots (identifier or value).
  - *Forms:* value_of `turn_route.room`; error_prefix `room`.
- **source thread** (`source_thread`). A thread of the Dot's own worker (upstream originator orbit_cca*) with a first turn, which forks copy. The Dot creates these. The bridge seeds one only when none is usable, by the source seed policy. Source threads belong to the member's Dot, so every profile of that member shares them.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* Dot.
  - *Relations:* part of Dot.
  - *Never mix with:* room (Forks copy source threads, not the room); Dot worker (A Dot worker is usually a fork of a source thread; source_in_place uses the source itself).
  - *Takes over from retired words:* Orbit.
  - *Forms:* json_field `source_thread`.
  - *Evidence:* R worker_plane.py:131, 3184, 3246; R env_access.py:1316-1321, 1634.
- **source seed policy** (`source_seed_policy`). How the bridge seeds a source thread when none is usable: auto, room, prewarm or off. env start never seeds.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* profile.
  - *Relations:* creates source thread.
  - *Forms:* cli_flag `--source-seed`; env_var `DOT_BRIDGE_SOURCE_SEED`; value_of `source_seed_policy.auto`.
- **Dot cloud computer** (`dot_cloud_computer`). The Dot's own persistent cloud computer (upstream computer kind openai_cloud; API /tbo/{dot}/environment: status, wake, recreate). It cannot run workers and is never a lease.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* Dot.
  - *Relations:* part of Dot; kind of Dot computer.
  - *Never mix with:* workspace (The Dot cloud computer was called the Dot workspace); container (The Dot cloud computer is never a lease container); Dot runtime (Separate upstream resources until a probe ties them together).
  - *Takes over from retired words:* environment (bare).
  - *Forms:* cli_family `dot cloud-computer`; cli_flag `--dot-cloud-computer`; mcp_tool_prefix `dot_cloud_computer`; error_prefix `dot_cloud_computer`; value_of `env_target.dot_cloud_computer`.
- **Dot runtime** (`dot_runtime`). An upstream resource of a Dot that can be paused and resumed (API /tbo/{dot}/runtime). Its relation to the Dot cloud computer is not verified, so it keeps its own name and commands.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* Dot.
  - *Relations:* part of Dot.
  - *Never mix with:* Dot cloud computer (Separate upstream resources until a probe ties them together).
  - *Forms:* cli_family `dot runtime`; mcp_tool_prefix `dot_runtime`.
  - *Evidence:* R wire.py:393; R backend.py:1715-1754 (critique B12).
- **Dot computer** (`dot_computer`). Any computer linked to a Dot: a linked PC, the Dot cloud computer, or a Local Work host. The dot computers command lists them.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* Dot.
  - *Relations:* part of Dot.
  - *Never mix with:* linked PC (A linked PC is one kind of Dot computer).
  - *Forms:* plural `Dot computers`.
- **linked PC** (`linked_pc`). A PC linked to a Dot as one of its Dot computers. env --pc reaches it through the ChatGPT Desktop exec relay for status and info only.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* Dot; PC.
  - *Relations:* kind of Dot computer.
  - *Never mix with:* PC (Every linked PC is a PC; the operator's PC is a linked PC only if linked to a Dot); Dot computer (A linked PC is one kind of Dot computer); Local Work host (Both are Dot computers; Local Work runs with no window on Linux).
  - *Forms:* cli_flag `--pc`; value_of `env_target.pc`.
- **Local Work** (`local_work`). The upstream feature that lets a Dot run tools on a Linux computer with no desktop app open, signed in as the same member (local-work serve, today computer serve).
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* Dot; member.
  - *Relations:* uses Local Work host.
  - *Forms:* cli_family `local-work`.
- **Local Work host** (`local_work_host`). A Linux computer that serves Local Work for a Dot. It is a Dot computer, not a lease.
  - *Owner:* The human operator.
  - *Needs first:* Local Work.
  - *Relations:* kind of Dot computer.
  - *Never mix with:* linked PC (Both are Dot computers; Local Work runs with no window on Linux).
  - *Takes over from retired words:* host (bare).
- **room fallback** (`room_fallback`). Answering a turn in the room when a Dot worker cannot: the gateway's fallback turn route room, or a spawn that reports fallback true. Its refusals are room_fallback_declined, room_fallback_incomplete, room_fallback_unconfirmed and room_fallback_changed.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* room.
  - *Relations:* falls back to room.
  - *Never mix with:* Codex worker (The only fallback is the room; Codex credits are never a fallback).
  - *Forms:* error_prefix `room_fallback`.

### Threads and turns

- **thread** (`thread`). An upstream conversation. Kinds we meet: the room, source threads, forks, build-draft threads, Codex workers (`aeon_child`) and recorded exec-server threads.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* nothing.
  - *Forms:* json_field `thread_id`.
- **turn** (`turn`). One model exchange on a thread. A batch turn number counts the turns of one batch.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* thread.
  - *Relations:* part of thread.
- **fork** (`fork`). A new thread copied from a source thread (upstream ThreadService/Fork). With a configuration attached it also gets a container; without one it has none.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* source thread.
  - *Relations:* created from source thread.
  - *Never mix with:* container (A fork is a thread; it gets a container only with a configuration); no-turn fork (A no-turn fork is a fork used only for its container); draft (A fork has a thread; a draft has none).
- **no-turn fork** (`no_turn_fork`). A fork used only for its container: no model turn ever runs in it. env start without --draft creates one (lease class fork). It needs a source thread and holds the container fork slot that container Dot workers also need.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* source thread; one of: worker configuration or base configuration. *Needs free at runtime:* container fork slot, profile gate.
  - *Relations:* kind of fork.
  - *Never mix with:* Dot worker (Both are forks with containers; a no-turn fork never runs a model turn); fork (A no-turn fork is a fork used only for its container).
  - *Forms:* value_of `lease_class.fork`.
  - *Evidence:* R env_access.py:1316-1324, 1463-1473.

### Cloud resources

- **configuration** (`configuration`). An upstream install script plus baked files, with published revisions (`EnvironmentConfig`, id `asenvcfg_`). Created under a member's sign-in. This CLI never deletes one.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* member.
  - *Relations:* has configuration revision.
  - *Never mix with:* profiles file (cg_profile's config file is the profiles file; a configuration is an upstream recipe); snapshot (A snapshot is the image of one configuration revision).
  - *Takes over from retired words:* environment (bare), recipe.
  - *Forms:* plural `configurations`; cli_family `configuration`; cli_flag `--configuration`; json_field `configuration`; id_field `configuration_id`; error_prefix `configuration`.
- **configuration revision** (`configuration_revision`). One published version of a configuration (for example rev 12).
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* configuration.
  - *Relations:* part of configuration.
  - *Forms:* json_field `configuration_revision`.
- **snapshot** (`snapshot`). The published image of a configuration revision, made by a bake. Containers start from it.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* configuration revision; bake.
  - *Relations:* part of configuration revision.
  - *Never mix with:* configuration (A snapshot is the image of one configuration revision); checkpoint (A checkpoint copies outputs to the profile; a snapshot is a configuration image); profiles file backup (cg_profile backups were called registry snapshots).
  - *Forms:* json_field `snapshot`.
- **bake** (`bake`). Build a configuration revision's snapshot in a build draft and publish it (configuration bake, today cloudenv build).
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* configuration. *Needs free at runtime:* draft slot.
  - *Relations:* creates snapshot; uses build draft.
  - *Never mix with:* build draft (A bake uses a build draft; a build draft is not a bake); guest bake (A guest bake is a bake of a compute configuration with the guest kit).
- **guest bake** (`guest_bake`). A bake of a compute configuration that also installs the guest kit and its eight pinned inputs, so compute up can boot a guest (configuration update --configuration "dot-bridge compute" --guest-inbox DIR).
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* compute configuration; guest kit.
  - *Relations:* kind of bake.
  - *Never mix with:* bake (A guest bake is a bake of a compute configuration with the guest kit).
  - *Forms:* cli_flag `--guest-inbox`.
  - *Evidence:* FRIC:21 (8 inputs).
- **onboarding draft** (`onboarding_draft`). What upstream `CreateOnboardingDraft` returns: a container from a configuration, with a thread (`start_thread` true) or without one. A configuration record names one current onboarding draft.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* configuration.
  - *Relations:* created from configuration.
  - *Never mix with:* draft (A draft is the threadless kind of onboarding draft).
- **draft** (`draft`). An onboarding draft with no thread (`start_thread` false), so no Dot worker and no model turn can run in it. env start --draft and compute up create drafts (lease class draft). It needs a verified owned configuration with no current upstream draft, a free draft slot, a reachable backend-api and a complete Dot computer list: the bridge reads the member's computer inventory before every draft and refuses an incomplete or ambiguous list.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* configuration; backend-api; Dot computer. *Needs free at runtime:* draft slot.
  - *Relations:* kind of onboarding draft.
  - *Never mix with:* fork (A fork has a thread; a draft has none); build draft (Both are onboarding drafts; a build draft has a thread and serves a bake); onboarding draft (A draft is the threadless kind of onboarding draft); partial answer (Answer text cut short is a partial answer).
  - *Forms:* cli_flag `--draft`; id_field `draft_id`; value_of `lease_class.draft`.
  - *Evidence:* D compute_draft.py:180-192, 198-216; R env_access.py:971-1001, 1022-1035, 1287-1296 (RT-15).
- **build draft** (`build_draft`). An onboarding draft with a thread, made by a bake. Like a draft it is held by a lease and occupies the configuration's draft slot, so no draft can start on that configuration during a bake. Lease class build_draft, never draft (RT-14).
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* configuration. *Needs free at runtime:* draft slot.
  - *Relations:* kind of onboarding draft.
  - *Never mix with:* draft (Both are onboarding drafts; a build draft has a thread and serves a bake); bake (A bake uses a build draft; a build draft is not a bake).
  - *Forms:* value_of `lease_class.build_draft`.
  - *Evidence:* R cloud_worker_env.py:2299-2315; R env_access.py:1292-1296.
- **container** (`container`). The platform's Linux sandbox of a fork or an onboarding draft (upstream `environment_id`, prefix `ccarenv_`). We call it the container. Its isolation technology is not documented, and it has no lifetime guarantee. /workspace inside it survives restarts until the fork or draft is deleted (operator ruling, DESIGN.md:236).
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* one of: fork or onboarding draft.
  - *Relations:* part of fork.
  - *Never mix with:* file root (/workspace in a container is a folder, not a file root); fork (A fork is a thread; it gets a container only with a configuration); guest (The guest runs inside the container in guest mode); lease (A lease is the bridge's record; the container is the service's sandbox); Dot cloud computer (The Dot cloud computer is never a lease container); platform sandbox (We call the sandbox the container; its hosting technology is unknown).
  - *Takes over from retired words:* VM, box, environment (bare), machine.
  - *Forms:* error_prefix `container`; value_of `ssh_target.container`.
  - *Evidence:* V1-report.md:3, 7.
- **guest** (`guest`). Our UML Ubuntu computer that runs inside a container in guest mode: root, systemd, Docker. It gets most of the container's CPU, RAM and disk; its disk lives in /workspace/.vm and dies with the container.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* compute lease; guest bake; profile timer.
  - *Relations:* runs in container.
  - *Never mix with:* container (The guest runs inside the container in guest mode).
  - *Takes over from retired words:* VM, machine.
  - *Forms:* cli_family `compute guest`; json_field `guest`; value_of `compute_mode.guest`.
  - *Evidence:* DESIGN.md:220-249, 314-316.
- **compute mode** (`compute_mode`). Where commands run in a compute lease: guest (default: a guest inside the container) or plain (SSH into the container itself, compute up --plain).
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* compute lease.
  - *Relations:* part of compute record.
  - *Never mix with:* SSH target (A guest-mode lease has both a guest sshd and a lease sshd); worker tools (Where commands run in a lease versus where a Dot worker's tools run); lease class (Launch path (draft, fork, ...) versus guest or plain).
  - *Forms:* json_field `compute_mode`; value_of `compute_mode.guest`.
- **SSH target** (`ssh_target`). Which sshd an SSH connection reaches inside a guest-mode lease: the guest sshd (default) or the lease sshd in the container. Not the compute mode: a guest-mode lease has both.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* compute lease.
  - *Relations:* part of compute record.
  - *Never mix with:* SSH route (How bytes travel versus which sshd they reach); compute mode (A guest-mode lease has both a guest sshd and a lease sshd).
  - *Takes over from retired words:* plane.
  - *Forms:* cli_flag `--ssh-target`; json_field `ssh_target`; value_of `ssh_target.guest`.
  - *Evidence:* D compute_lifecycle.py:354; D compute_admission.py:1131 (execution_target uml|container); D cli.py:553, 562 (--host).
- **guest name** (`guest_name`). The guest's fixed name, <cpus>v<ram>g<disk>d-<kind>-<UTC ms>, for example 4v25g57d-draft-20261219031300123. It is the guest hostname and its tailnet hostname. The kind segment is the lease class with hyphens: draft, fork, codex-cloud-task, local-wsl. It is not the lease handle. Names made before 0.2.0 carry one more segment; only compute down, compute reap and env gc still recognize them.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* guest.
  - *Relations:* part of guest.
  - *Never mix with:* lease handle (env-<32 hex> versus the guest's fixed name); SSH host alias (GUESTNAME.dbr is one alias form; human aliases differ).
  - *Forms:* json_field `guest_name`; format `<cpus>v<ram>g<disk>d-<kind>-<YYYYMMDDHHMMSSmmm>`.
  - *Evidence:* Decision D05 (2026-12-19) drops the payer segment of the DESIGN.md:244-249 ruling. D guest_kit/sizing.py:47-48, 62 build names today; the recognizer D compute_session.py:360 (and compute_guest.py:290-291) accepts only dots-draft names, narrower than what the planner makes: fix it with RN-0915. Decision D06: lease handle, guest name and SSH host alias are three forms one positional LEASE accepts.
- **SSH host alias** (`ssh_host_alias`). A name ending in .dbr that compute ssh-config maps to a lease: HANDLE.dbr, GUESTNAME.dbr, or a human alias such as dev.dbr (compute up --name dev). Plain ssh, scp and rsync use it.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* lease.
  - *Relations:* reached through SSH route.
  - *Never mix with:* lease handle (NAME.dbr maps to a lease; it is not the handle); guest name (GUESTNAME.dbr is one alias form; human aliases differ).
  - *Forms:* cli_flag `--name`; suffix `.dbr`.
- **guest network** (`guest_network`). How the guest reaches the network: podnet (default by operator ruling) or passt. passt is the automatic fallback when podnet fails and a selectable option. Both stay. The compute-dogfood code still defaults to passt until dependency podnet-default closes.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* guest.
  - *Relations:* part of guest.
  - *Forms:* cli_flag `--net`; value_of `guest_network.podnet`.
  - *Evidence:* DESIGN.md:264, 316; D cli.py:528; DOGF:77, 83.
- **guest kit** (`guest_kit`). Our software that boots and manages the guest (guest_kit/, compute guest actions up, stop, restart, kill, status, ident).
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* nothing.
  - *Forms:* py_module `guest_kit`.
- **lease class** (`lease_class`). The launch path of a lease's container, the one capacity axis: draft, build_draft, fork, codex_cloud_task (planned) or local_wsl (planned). Each value says who pays at launch. A lease class is never named after a Dot.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* lease.
  - *Relations:* part of lease.
  - *Never mix with:* compute mode (Launch path (draft, fork, ...) versus guest or plain); Dot worker (Lease class draft or fork names a container with no Dot worker in it; a draft has no thread at all (RT-03)); Dot credits (Each lease class says who pays at launch: draft and fork run no model turn; codex_cloud_task spends Codex credits).
  - *Takes over from retired words:* Dot compute / Codex compute, backend (bare).
  - *Forms:* json_field `lease_class`; cli_flag `--lease-class`; value_of `lease_class.draft`.
  - *Evidence:* Decision D05 (Q1, Q2 of redteam-spec.md): the axis is named by launch path, not by product. Replaces the v2 terms capacity source and capacity kind and the guest-name payer segment. DESIGN.md:12-16, 24.
- **worker configuration** (`worker_configuration`). The owned configuration that container Dot workers, no-turn forks and env start --draft use. It is the selected one (configuration select, DOT_BRIDGE_WORKER_CONFIGURATION), by default the member's own 'dot-bridge cloud worker'. Each member owns one. If it does not resolve, forks fall back to the base configuration and report fallback true.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* configuration.
  - *Relations:* kind of configuration; falls back to base configuration.
  - *Never mix with:* compute configuration (compute up never uses the worker configuration); base configuration (The base configuration is the fallback when the worker configuration does not resolve); offline configuration (network=false spawns use the offline one).
  - *Forms:* env_var `DOT_BRIDGE_WORKER_CONFIGURATION`; state_path `D/worker-configuration.json`.
  - *Evidence:* R cloud_worker_env.py:666-704; R worker_plane.py:4136-4166.
- **base configuration** (`base_configuration`). The upstream base configuration `asenvcfg_base`. Forks use it when the worker configuration does not resolve (fallback true, with the reason in detail). configuration select base chooses it on purpose.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* nothing.
  - *Relations:* kind of configuration.
  - *Never mix with:* worker configuration (The base configuration is the fallback when the worker configuration does not resolve).
  - *Evidence:* R cloud_worker_env.py:81; R worker_plane.py:4145-4166; README:1138.
- **offline configuration** (`offline_configuration`). A worker configuration with network disabled, used by worker_spawn network=false (configuration offline show|create).
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* configuration.
  - *Relations:* kind of worker configuration.
  - *Never mix with:* worker configuration (network=false spawns use the offline one).
  - *Forms:* env_var `DOT_BRIDGE_WORKER_CONFIGURATION_OFFLINE`.
- **compute configuration** (`compute_configuration`). A configuration dedicated to compute leases: 'dot-bridge compute' or 'dot-bridge compute N'. It takes the guest bake; the worker configuration is never used for compute up.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* configuration.
  - *Relations:* kind of configuration.
  - *Never mix with:* worker configuration (compute up never uses the worker configuration).
  - *Forms:* display_name `dot-bridge compute`.
  - *Evidence:* D cloud_worker_env.py:79-95; FRIC:4.
- **numbered configuration** (`numbered_configuration`). An extra configuration with a number in its name, created to get one more draft slot: worker configurations named 'dot-bridge vm-pool N' (configuration add --count N, today `cloudenv pool add`) and compute configurations named 'dot-bridge compute N'. Existing names are recognized forever.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* configuration.
  - *Relations:* kind of configuration.
  - *Never mix with:* profile pool (Both were called pools).
  - *Takes over from retired words:* pool (bare).
  - *Forms:* display_name `dot-bridge vm-pool N, dot-bridge compute N`.
  - *Evidence:* R cloud_worker_env.py:68, 73; R cli.py:872-879; DOGF:92.
- **lease sshd** (`lease_sshd`). The OpenSSH daemon each compute lease starts in the container as the agent login, on a loopback port, key-only, with a per-lease host key pinned before READY. It sets DisableForwarding, so it cannot carry a reverse forward.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* compute lease.
  - *Relations:* runs in container.
  - *Never mix with:* Tailscale SSH access (Tailscale SSH lands on the guest's own sshd identity, not the lease sshd); guest sshd (Container side versus guest side).
  - *Forms:* value_of `ssh_target.container`.
  - *Evidence:* DESIGN.md:217; DC lease-sshd.conf:15.
- **guest sshd** (`guest_sshd`). The OpenSSH daemon inside the guest on 127.0.0.1:2022, key-only, host key pinned before READY. It allows a loopback reverse forward (GatewayPorts no).
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* guest.
  - *Relations:* runs in guest.
  - *Never mix with:* lease sshd (Container side versus guest side).
  - *Forms:* value_of `ssh_target.guest`.
  - *Evidence:* DESIGN.md:221; D guest_kit/trust.py:115-120.

### Bridge-local records and locks

- **lease** (`lease`). The bridge's local record of one container it created, from a draft, a build draft or a no-turn fork. It holds the lease handle, lease class, state, cleanup confirmations and, for compute, a compute record. A lease is not the container: removing the record never removes the container, and env stop or compute down removes both.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* profile; one of: draft or build draft or no-turn fork.
  - *Relations:* records container.
  - *Never mix with:* Dot worker (env start creates a lease with no worker; --worker HANDLE mixed them); container (A lease is the bridge's record; the container is the service's sandbox); owner lock (Child, session and pool leases were process locks).
  - *Takes over from retired words:* managed, standalone.
  - *Forms:* plural `leases`; cli_flag `--lease`; cli_positional `lease`; mcp_field `lease`; json_field `lease`; error_prefix `lease`; state_path `D/env/leases.json`.
  - *Evidence:* R env_access.py:1606-1616.
- **lease handle** (`lease_handle`). The opaque id of a lease, env-<32 hex>. Bare 'handle' is allowed only in a sentence that already names the lease. Compute commands take a positional LEASE that accepts the lease handle, the guest name or the SSH host alias NAME.dbr (decision D06).
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* lease.
  - *Relations:* part of lease.
  - *Never mix with:* guest name (env-<32 hex> versus the guest's fixed name); SSH host alias (NAME.dbr maps to a lease; it is not the handle).
  - *Forms:* format `env-<32 hex>`.
- **compute lease** (`compute_lease`). A lease that compute up created, with a compute record: admission, SSH routes, compute mode, guest and checkpoint. It is a draft lease today; no-turn fork compute leases are planned (DESIGN increment 3).
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* lease; compute configuration; profile timer.
  - *Relations:* kind of lease; has compute record.
  - *Forms:* plural `compute leases`.
- **compute record** (`compute_record`). The part of a lease row that compute up adds: admission verdicts, SSH routes, compute mode, SSH target, guest and checkpoint state (schema compute/1).
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* lease.
  - *Relations:* part of compute lease.
  - *Forms:* json_field `compute`.
- **profile timer** (`profile_timer`). The per-profile scheduled job that keeps compute leases alive and checkpointed and reconciles cleanup. Admission check R8 needs it armed and alive.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* profile.
  - *Relations:* uses compute lease.
  - *Evidence:* FRIC:4; DOGF:133; DESIGN.md:95.
- **slot** (`slot`). A bridge-local lock file that lets at most N holders use something at once. Holding a slot is holding, never reserving. A slot is never a service fact and has no lifetime of its own.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* nothing.
  - *Relations:* kind of bridge limit.
  - *Never mix with:* service limit (A slot is a bridge lock, never a service fact).
  - *Takes over from retired words:* reservation.
  - *Forms:* plural `slots`.
- **container fork slot** (`container_fork_slot`). Bridge limit: one fork with a container at a time per workspace today (per member after fix #5), counted only among the profiles of one Windows user on this PC. Container Dot workers and no-turn forks share it. Service behaviour measured 2026-12-19: 2 forks per member and 4 at once ran with no refusal.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* shared state; workspace.
  - *Relations:* guards no-turn fork; kind of slot.
  - *Measured:* 2026-12-19: 2 no-turn forks per member, 4 at once, no refusal (DOGF:93; FRIC:62-67). 2026-12-16: an ajam fork and a polaris fork together (V1-report.md:48).
  - *Never mix with:* fork creation slot (Both were 'fork slot': one container fork per workspace versus 2 fork creations per profile); draft slot (Forks and drafts are limited separately); profile gate (Per profile versus per workspace; both are part of container admission).
  - *Takes over from retired words:* fork slot (ambiguous).
  - *Forms:* json_field `container_fork_slot`; state_path `~/.dot_bridge/slots/{workspace_digest}/fork/container-fork-slot.json`.
  - *Evidence:* R container_lock.py:64-72; R worker_plane.py:4884-4890.
- **draft slot** (`draft_slot`). Bridge limit: one draft or build draft per configuration, in shared state. Service facts: two drafts did run together on one configuration (V1-report.md:6); a simultaneous create was refused with HTTP 409 (V1-report.md:22); the configuration record names one current draft. Numbered configurations add draft slots.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* shared state; configuration.
  - *Relations:* guards draft; kind of slot.
  - *Measured:* V1-report.md:6, 22 (2026-12-16).
  - *Never mix with:* container fork slot (Forks and drafts are limited separately).
  - *Forms:* state_path `~/.dot_bridge/slots/{workspace_digest}/{configuration}/draft-slot.json`.
  - *Evidence:* R cloud_worker_env.py:677-682; R env_access.py:1515-1531.
- **fork creation slot** (`fork_creation_slot`). Bridge limit: fork creations at once per profile across processes, default 2 (range 1-8), set by DOT_BRIDGE_FORK_CREATION_SLOTS (today DOT_BRIDGE_FORK_CONCURRENCY). Only the fork and fork_full worker strategies take one.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* profile state.
  - *Relations:* guards fork; kind of slot.
  - *Never mix with:* container fork slot (Both were 'fork slot': one container fork per workspace versus 2 fork creations per profile).
  - *Takes over from retired words:* fork slot (ambiguous).
  - *Forms:* env_var `DOT_BRIDGE_FORK_CREATION_SLOTS`; json_field `fork_creation_slots`; state_path `D/workers/fork-creation-slot-{index}.lock`.
  - *Evidence:* R registry.py:163; R worker_plane.py:895-899.
- **profile gate** (`profile_gate`). Bridge limit: one container request in flight per profile (lock file D/profile-gate.json, today `D/managed-container.json`). A second request is refused at once; the profile queue orders waiting requests.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* profile state.
  - *Relations:* kind of slot.
  - *Never mix with:* container fork slot (Per profile versus per workspace; both are part of container admission).
  - *Forms:* state_path `D/profile-gate.json`.
  - *Evidence:* R container_lock.py:147-188.
- **profile queue** (`profile_queue`). The on-disk first-in first-out queue of container requests of one profile (reason `managed_fifo` today). queue_timeout_s bounds the wait.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* profile state.
  - *Relations:* part of container admission.
  - *Evidence:* R agents.py:525-545, 2805-2821.
- **container admission** (`container_admission`). The bridge's ordered checks before a container fork starts: the profile gate, the cooldown, the profile queue, then the container fork slot. Results report which lock blocked and that lock's scope (today the field `managed_slot`).
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* profile gate; profile queue; cooldown; container fork slot.
  - *Relations:* guards no-turn fork.
  - *Never mix with:* admission (Compute readiness checks versus locks before a container fork).
  - *Forms:* json_field `container_admission`.
  - *Evidence:* R agents.py:3540-3568.
- **cooldown** (`cooldown`). Bridge backoff after a service capacity refusal, 5 to 600 s, kept in shared state (and a wait estimate in profile state).
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* shared state.
  - *Relations:* part of container admission.
  - *Forms:* state_path `~/.dot_bridge/slots/{workspace_digest}/{slot}/cooldown.json`.
  - *Evidence:* R container_lock.py:30-31, 164-166.
- **admission** (`admission`). The bridge's readiness checks on a compute lease before READY: R1 to R8 for every compute lease, plus guest_tls and guest_tailnet in guest mode. A stock guest fails R4, R5 and guest_tls today, so compute ssh refuses it.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* compute record.
  - *Relations:* part of compute record.
  - *Never mix with:* container admission (Compute readiness checks versus locks before a container fork).
  - *Forms:* json_field `checks`.
  - *Evidence:* D compute_admission.py:207-208, 376-383, 424, 870-878; DOGF:91.
- **core checks** (`core_checks`, proposed). Proposal: the admission checks every compute lease needs, whatever runs in it: R1 identity, R2 SSH and data, R3 tmux, R4 base commands (including tmux and nc), R6 clock and network, R7 privileges, R8 remaining life, and the guest_tls checks for base clients.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* admission.
  - *Relations:* part of admission.
  - *Never mix with:* tool checks (Proposed split of admission).
- **tool checks** (`tool_checks`, proposed). Proposal, not built: R5 agent CLIs and the agent-CLI clients of guest_tls (`node`, `uv` and the like) become tool checks, required only for a lease meant for a guest agent or an attached worker. No check is removed; each keeps its evidence.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* admission.
  - *Relations:* part of admission.
  - *Never mix with:* core checks (Proposed split of admission).
  - *Evidence:* Critique A5: R4 lists tmux, which R3 uses, and nc for the plain-mode probe, so R4 stays core.
- **checkpoint** (`checkpoint`). Copy a compute lease's declared outputs (under /workspace) to a folder in the profile, verified by hash (compute checkpoint; compute down checkpoints first).
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* lease.
  - *Relations:* part of compute record.
  - *Never mix with:* snapshot (A checkpoint copies outputs to the profile; a snapshot is a configuration image).
  - *Forms:* cli_flag `--output`.
- **owner process** (`owner_process`). The local process that owns a lease or a gateway record. Leases taken over after it exits use worker_adopt or env_start adopt_lease.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* nothing.
  - *Never mix with:* owner lock (The process versus its lock file); principal (A gateway caller versus a local process).
  - *Takes over from retired words:* owner (bare).
  - *Forms:* json_field `owner_pid`.
- **owner lock** (`owner_lock`). A process lock file that says which owner process holds a gateway, an MCP session's workers or a lease (`D/gateway.owner`, `D/agents/{mcp session}.owner`, `D/workers/{owner}.owner`, `D/env/env-{handle}.owner`). Not a lease.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* owner process.
  - *Relations:* part of owner process.
  - *Never mix with:* owner process (The process versus its lock file); lease (Child, session and pool leases were process locks).
  - *Takes over from retired words:* owner (bare).
  - *Forms:* suffix `.owner`.
  - *Evidence:* R registry.py:563, 792, 832, 909-910.

### Actors and work

- **agent** (`agent`). An AI agent runtime the operator runs, such as Claude Code, Codex CLI or ChatGPT Desktop, on the PC or in a guest. Name its model provider whenever credits matter. Write the container's Linux login in code font: the `agent` login.
  - *Owner:* The human operator.
  - *Needs first:* nothing.
  - *Relations:* uses model provider.
  - *Never mix with:* worker (An agent is the operator's runtime; a worker is a model thread the bridge drives); Dot worker (agent_spawn created Dot workers, not agents); operator (The operator is the human; an agent is software).
  - *Forms:* plural `agents`.
- **subagent** (`subagent`). A child agent that an agent runtime starts natively: Claude Code subagents, Codex CLI multi_agent subagents, or a Dot worker's own collaboration subagents (--worker-subagents client|worker). Never a Codex worker.
  - *Owner:* The human operator.
  - *Needs first:* agent.
  - *Relations:* part of agent.
  - *Never mix with:* Dot worker (A subagent is native to an agent runtime; a Dot worker is a bridge-driven Dot thread); Codex worker (The Codex-credit child thread was called a subagent).
  - *Forms:* cli_flag `--worker-subagents`; env_var `DOT_BRIDGE_WORKER_SUBAGENTS`; value_of `worker_subagents.client`.
- **gateway-backed agent** (`gateway_backed_agent`). An agent whose model provider is a gateway: fleet sessions, guest agents, dot_bridge claude. Each of its conversations spends the credits of the gateway's turn route; on the default turn route dot_worker each conversation is a model-only Dot worker.
  - *Owner:* The human operator.
  - *Needs first:* agent; model provider.
  - *Relations:* kind of agent; uses gateway.
  - *Takes over from retired words:* Dot agent / Codex agent.
- **worker** (`worker`). A model thread the bridge creates or drives to run turns: a Dot worker or a Codex worker. Nothing else is a worker in our text; the Dot's own upstream threads that forks copy are source threads to us.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* profile.
  - *Never mix with:* agent (An agent is the operator's runtime; a worker is a model thread the bridge drives).
  - *Forms:* plural `workers`; cli_family `worker`; cli_flag `--worker`; mcp_tool_prefix `worker`; error_prefix `worker`.
- **Dot worker** (`dot_worker`). A Dot thread that the bridge drives to run model turns on Dot credits. Usually a fork of a source thread (worker strategies fork, fork_full); it can also be a Dot thread created directly (prewarm_dot, opt-in, no source thread needed) or the source thread used in place (source_in_place, disabled by default, reported as dot_worker_shared). Only the fork strategies need a source thread and take a fork creation slot. The MCP server, an MCP endpoint and a gateway create Dot workers, and so do the CLI commands workers probe, doctor --live, mcp-probe --spawn and acceptance --live. Its worker tools are none, container or pc_readonly.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* profile; Dot. *Needs free at runtime:* fork creation slot.
  - *Relations:* kind of worker; pays with Dot credits; created from source thread.
  - *Never mix with:* room (Both pay Dot credits; the room is serialized, Dot workers are separate threads); source thread (A Dot worker is usually a fork of a source thread; source_in_place uses the source itself); Codex worker (Dot credits versus Codex credits; never a fallback from one to the other); subagent (A subagent is native to an agent runtime; a Dot worker is a bridge-driven Dot thread); agent (agent_spawn created Dot workers, not agents); no-turn fork (Both are forks with containers; a no-turn fork never runs a model turn); lease (env start creates a lease with no worker; --worker HANDLE mixed them); lease class (Lease class draft or fork names a container with no Dot worker in it; a draft has no thread at all (RT-03)); room model prefix (A dot: model answers in the room; no Dot worker runs).
  - *Takes over from retired words:* Dot agent / Codex agent, dots (identifier or value).
  - *Forms:* plural `Dot workers`; value_of `turn_route.dot_worker`; error_prefix `dot_worker`.
  - *Evidence:* R worker_plane.py:134-139, 3901-3913, 3955-3964, 3986-3988; R cli.py:356, 697-699, 796, 1070 (CLI creators, RT-27). The fork creation slot is free-at-runtime only for fork strategies.
- **Codex worker** (`codex_worker`). A thread that the bridge creates to run turns on Codex credits: billing basis codex_credits, with no Dot service labels. Two drivers make one: worker_spawn turn_route=codex_worker (reported codex_worker) and a gateway on turn route codex_worker, which binds a Prewarm-origin thread (reported codex_worker_prewarm). Delegations and project sessions use it too. Needs --allow-codex-credits. Never a fallback.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* profile; Codex credits.
  - *Relations:* kind of worker; pays with Codex credits.
  - *Never mix with:* Dot worker (Dot credits versus Codex credits; never a fallback from one to the other); subagent (The Codex-credit child thread was called a subagent); room fallback (The only fallback is the room; Codex credits are never a fallback).
  - *Takes over from retired words:* Codex (bare).
  - *Forms:* plural `Codex workers`; value_of `turn_route.codex_worker`.
  - *Evidence:* RT-02. Billing basis table R worker_plane.py:141-147 (prewarm = codex_credits, prewarm_orbit = client_service_label). Drivers: R agents.py:3634, 3766; R provider_bridge.py:90, 94, 1423-1424; R worker_plane.py:133, 173. The thread source aeon_child (R asb.py:1679) marks every Prewarm thread, Dot workers included, so it never identifies a Codex worker.
- **worker tools** (`worker_tools`). Where a Dot worker's own tools run: none, container or pc_readonly. A gateway may also take it per request from the worker tools header, and a container model alias selects container. Not the compute mode and not the turn route.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* Dot worker.
  - *Relations:* part of Dot worker.
  - *Never mix with:* compute mode (Where commands run in a lease versus where a Dot worker's tools run).
  - *Forms:* cli_flag `--worker-tools`; mcp_field `worker_tools`; json_field `worker_tools`; cg_profile_key `gateway.workerTools`; error_prefix `worker_tools`; value_of `worker_tools.none`.
- **turn route** (`turn_route`). Who answers a model turn: room (Dot credits), dot_worker (Dot credits) or codex_worker (Codex credits, opt-in), plus echo for tests. It decides who pays. A room model prefix selects room. Your own agent is not a turn route; it is the caller.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* nothing.
  - *Never mix with:* SSH route (Both were 'route': who answers a model turn versus how SSH bytes travel); worker strategy (Both were 'worker plane'); billing basis (What quota admission rests on versus who answers).
  - *Takes over from retired words:* backend (bare), mode (for the turn route), plane, route (bare).
  - *Forms:* cli_flag `--turn-route, --default-turn-route, --force-turn-route, --fallback-turn-route`; mcp_field `turn_route`; json_field `turn_route`; cg_profile_key `gateway.defaultTurnRoute`; http_header `x-dot-bridge-turn-route`; error_prefix `turn_route`; value_of `turn_route.dot_worker`.
- **spawn** (`spawn`). Create workers with worker_spawn (today agent_spawn): one name with one prompt, or a batch of assignments.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* one of: MCP server or MCP endpoint.
  - *Relations:* creates worker.
  - *Never mix with:* delegation (A delegation never uses a Dot worker).
- **assignment** (`assignment`). One prompt in a spawn, served by one worker.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* spawn.
  - *Relations:* part of spawn.
  - *Never mix with:* member (A batch unit is an assignment, never a member).
  - *Takes over from retired words:* helper (as a unit of work).
  - *Forms:* json_field `assignments`.
- **batch** (`batch`). A spawn with two or more assignments.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* spawn.
  - *Relations:* kind of spawn.
  - *Forms:* error_prefix `batch`.
- **spare worker** (`spare_worker`). A Dot worker a gateway creates ahead of need (--worker-spares), part of its Dot worker set. With --hedge-first-output a spare can race the first answer.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* gateway; Dot worker.
  - *Relations:* kind of Dot worker; part of Dot worker set.
  - *Never mix with:* Dot worker set (A spare worker is one member of a Dot worker set).
  - *Takes over from retired words:* pool (bare).
  - *Forms:* cli_flag `--worker-spares`; env_var `DOT_BRIDGE_WORKER_SPARES`.
- **Dot worker set** (`dot_worker_set`). One process's set of Dot workers and spare workers for a profile, with its worker strategies and owner lock (class `WorkerPool` today).
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* profile.
  - *Relations:* has Dot worker.
  - *Never mix with:* spare worker (A spare worker is one member of a Dot worker set); profile pool (Both were 'pool').
  - *Takes over from retired words:* pool (bare).
  - *Forms:* py_class `DotWorkerSet`; py_module `dot_worker_set`.
- **worker strategy** (`worker_strategy`). How a Dot worker set creates Dot workers, tried in order: prewarm_dot, fork, fork_full, source_in_place, worker_tool_create (reserved: refused until built).
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* nothing.
  - *Relations:* part of Dot worker set.
  - *Never mix with:* turn route (Both were 'worker plane').
  - *Forms:* cli_flag `--worker-strategy`; cg_profile_key `gateway.workerStrategy`; env_var `DOT_BRIDGE_WORKER_STRATEGIES`; value_of `worker_strategy.fork`.
- **worker generation** (`worker_generation`). The generation id of a spawn, used to recheck or recover it.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* spawn.
  - *Relations:* part of spawn.
  - *Forms:* mcp_field `generation`.
- **delegation** (`delegation`). A one-shot job (delegation start, MCP delegation_start): a room turn (Dot credits) or a Codex worker turn (Codex credits, opt-in). It never uses a Dot worker.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* one of: room or Codex worker.
  - *Never mix with:* spawn (A delegation never uses a Dot worker); project session (One-shot job versus persistent project conversation).
  - *Forms:* plural `delegations`; cli_family `delegation`; mcp_tool_prefix `delegation`.
- **project session** (`project_session`). A persistent project conversation that runs on the room or on a Codex worker, with optional parallel fanout and supervision (project run, MCP project_*).
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* one of: room or Codex worker.
  - *Never mix with:* delegation (One-shot job versus persistent project conversation); fleet session (Room or Codex worker versus a local Codex CLI session on a gateway).
  - *Takes over from retired words:* session (bare).
  - *Forms:* cli_family `project`; mcp_tool_prefix `project`.
- **fleet session** (`fleet_session`). A named local Codex CLI session started by fleet run, whose model provider is the profile gateway. A gateway-backed agent: it spends the credits of the gateway's turn route (Dot credits by default).
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* profile gateway; Codex CLI; model provider.
  - *Relations:* kind of gateway-backed agent.
  - *Never mix with:* project session (Room or Codex worker versus a local Codex CLI session on a gateway); MCP session (Both were 'session').
  - *Takes over from retired words:* session (bare).
  - *Forms:* cli_family `fleet`.
  - *Evidence:* R fleet.py:92-139.

### Compute and drive patterns

- **compute** (`compute`). The compute command family and its compute leases. For the general idea say lease: compute down and compute status serve only compute leases, not env start leases. A compute lease runs no model turn.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* profile.
  - *Relations:* uses compute lease.
  - *Never mix with:* env access (Two command families that both reach leases: env (exec channel) and compute (SSH)).
  - *Takes over from retired words:* Dot compute / Codex compute.
  - *Forms:* cli_family `compute`; mcp_tool_prefix `compute`; value_of `tool_set.compute`.
- **compute-only use** (`compute_only_use`). Using dot_bridge only for leases, with no Dot worker and no bridge model turn, so your agents and their native subagents drive the compute. It needs a driving agent whose model is not a gateway on turn route dot_worker.
  - *Owner:* The human operator.
  - *Needs first:* profile; one of: env access or compute lease or Tailscale SSH access.
- **env access** (`env_access`). No-model command access to a lease, a container Dot worker, the Dot cloud computer or (status and info only) a linked PC: the env command family and the env_* MCP tools. Every call is audited locally (env history). It uses the exec channel, or the ChatGPT Desktop exec relay for a linked PC. env is short for env access, never for anything else.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* one of: lease or Dot worker or Dot cloud computer or linked PC.
  - *Relations:* uses exec channel.
  - *Never mix with:* exec channel (Env access is the bridge feature; the exec channel is the service transport); compute (Two command families that both reach leases: env (exec channel) and compute (SSH)).
  - *Takes over from retired words:* direct, environment (bare).
  - *Forms:* cli_family `env`; mcp_tool_prefix `env`; error_prefix `env`; value_of `env_target.lease`.
- **drive pattern** (`drive_pattern`). Who decides and where commands run when an agent drives compute: PC agent, guest agent, container Dot worker, attached worker (planned).
  - *Owner:* The human operator.
  - *Needs first:* nothing.
- **PC agent** (`pc_agent`). Your agent on the PC (Claude Code, Codex CLI and their native subagents) driving a lease from outside, one SSH round trip or env access call per command. It uses no Dot worker only when its model provider is not a gateway on turn route dot_worker.
  - *Owner:* The human operator.
  - *Needs first:* agent; one of: compute lease or env access or Tailscale SSH access.
  - *Relations:* kind of drive pattern.
  - *Measured:* 3.9-4.4 s per command over Tailscale SSH through DERP (BENCH:22); 5.2-5.4 s per fresh ssh through the owner portal (DESIGN.md:262). The measured PC agent was a fleet session (gateway-backed, Dot workers): 74 s (BENCH:33).
  - *Never mix with:* guest agent (Driving from the PC versus running in the guest).
- **guest agent** (`guest_agent`). An agent installed in the guest (Codex CLI today) whose model provider is a forwarded gateway; commands run natively in the guest. On the default turn route dot_worker each conversation is a model-only Dot worker behind the gateway, spending Dot credits and a fork creation slot. To use no Dot worker, run the gateway on turn route room or give the guest agent its own model provider. A manual procedure today, not a bridge command.
  - *Owner:* The human operator.
  - *Needs first:* guest; Codex CLI; forwarded gateway; one of: Tailscale SSH access or SSH route.
  - *Relations:* kind of drive pattern; kind of gateway-backed agent.
  - *Measured:* 33.2 s against 74 s for the PC agent on the same task (BENCH:24-33).
  - *Never mix with:* PC agent (Driving from the PC versus running in the guest); attached worker (An agent on a forwarded gateway versus a planned Dot worker inside the guest); container Dot worker (Both were called guest workers or cloud workers).
  - *Evidence:* R remote_mcp.py:507-509 (--default-plane worker); R worker_plane.py:2; DOGF:89; FRIC:44-49.
- **attached worker** (`attached_worker`, planned). Planned: a Dot worker owned by or lent to a compute lease that works inside its guest (DESIGN increments 3 and 4, 0.2.x). compute up --agent and --fork are not built.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* Dot worker; guest.
  - *Relations:* kind of Dot worker; kind of drive pattern.
  - *Never mix with:* guest agent (An agent on a forwarded gateway versus a planned Dot worker inside the guest).
  - *Evidence:* DESIGN.md:320, 340; DOGF:89.
- **Tailscale SSH access** (`tailscale_ssh_access`). SSH straight to a guest node with Tailscale SSH, as the agent login, outside bridge admission. It works on stock guests today. It needs a guest node and a tailnet policy that lets the operator reach tag:dot-cloud-workers. It is not an SSH route of the bridge.
  - *Owner:* The operator's tailnet on Tailscale.
  - *Needs first:* guest node.
  - *Relations:* reached through tailnet.
  - *Measured:* 3.9-4.4 s per fresh SSH over DERP (BENCH:16, 22; FRIC:42).
  - *Never mix with:* SSH route (Tailscale SSH access bypasses admission; it is not an SSH route of the bridge); lease sshd (Tailscale SSH lands on the guest's own sshd identity, not the lease sshd).

### Serving and wiring

- **MCP server** (`mcp_server`). dot_bridge mcp: a stdio process that offers MCP tools (tool sets workers, full and compute) to one client, for one profile by default; --allow-cross-profile and the per-call profile field widen it.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* profile.
  - *Relations:* serves tool set.
  - *Never mix with:* gateway (stdio process versus HTTP server); MCP endpoint (Same tools; process versus /mcp on a gateway).
  - *Forms:* cli_family `mcp`.
- **MCP endpoint** (`mcp_endpoint`). /mcp on a gateway: the same tools over HTTP (tool sets workers, full, legacy). Destructive tools need --enable-destructive-tools there.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* gateway.
  - *Relations:* part of gateway.
  - *Never mix with:* MCP server (Same tools; process versus /mcp on a gateway).
  - *Forms:* path `/mcp`.
- **MCP session** (`mcp_session`). One client connection to an MCP server or MCP endpoint. Named workers belong to it; 8 running workers per MCP session is a bridge limit.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* one of: MCP server or MCP endpoint.
  - *Never mix with:* fleet session (Both were 'session').
  - *Takes over from retired words:* session (bare).
- **MCP entry** (`mcp_entry`). An entry in a client's settings that starts the MCP server or points at an MCP endpoint (the Codex CLI table `[mcp_servers.dot_bridge]`, Claude Code settings). install-mcp writes it.
  - *Owner:* Codex CLI and ChatGPT Desktop, and their settings files.
  - *Needs first:* one of: MCP server or MCP endpoint.
  - *Relations:* configures MCP server.
  - *Never mix with:* model provider (Two client entries: model calls versus tools).
- **tool set** (`tool_set`). A named group of MCP tools: workers (today agents), full, legacy (HTTP only), compute (proposed). Server instructions differ per tool set.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* nothing.
  - *Forms:* cli_flag `--tool-set, --mcp-tool-set`; value_of `tool_set.workers`.
- **gateway** (`gateway`). A running dot_bridge serve: an HTTP server with a model API at /v1 (Responses, Chat Completions, Anthropic Messages) and an MCP endpoint at /mcp. Its turn route decides who answers and pays. It can also have file roots.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* profile.
  - *Relations:* has MCP endpoint.
  - *Never mix with:* MCP server (stdio process versus HTTP server); model provider (The model provider is a client setting that points at a gateway); profile gateway (A profile gateway is the gateway one profile keeps on a fixed port).
  - *Takes over from retired words:* provider (bare).
  - *Forms:* cli_family `gateway`; error_prefix `gateway`.
  - *Evidence:* R http_server.py:831.
- **profile gateway** (`profile_gateway`). The gateway one profile keeps on a fixed loopback port (for example 18426), started and stopped by dot_bridge gateway or by cg_profile launch and stop. It needs an isolated profile home (not shareCodexHome).
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* gateway; profile home.
  - *Relations:* kind of gateway.
  - *Never mix with:* gateway (A profile gateway is the gateway one profile keeps on a fixed port); forwarded gateway (A forwarded gateway is fresh; its plan never touches the profile gateway).
  - *Takes over from retired words:* managed.
  - *Forms:* cg_profile_key `gateway`; env_var `DOT_BRIDGE_PROFILE_GATEWAY_CHILD`; state_path `D/profile-gateway.json, D/profile-gateway-token.txt`.
  - *Evidence:* CGP:1135.
- **forwarded gateway** (`forwarded_gateway`). A fresh gateway on the PC that a remote host reaches through a forward relay and a reverse forward. forwarded-gateway plan (today `remote-mcp`) prints the plan; it never touches the profile gateway. The plan also wires the remote host's model provider, and runs on turn route dot_worker with tool set workers by default.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* gateway; forward relay; reverse forward; remote host.
  - *Relations:* kind of gateway.
  - *Never mix with:* profile gateway (A forwarded gateway is fresh; its plan never touches the profile gateway).
  - *Forms:* cli_family `forwarded-gateway`; py_module `forwarded_gateway`.
  - *Evidence:* R remote_mcp.py:500-522.
- **container model alias** (`container_model_alias`). A model name <slug>-cloud that a gateway lists in /v1/codex/models: the same model run as a container Dot worker (worker tools container), on Dot credits. serve --expose-cloud-models adds them. It is a second way to choose worker tools container; the older <slug>@cloud suffix also works. Nothing about Codex Cloud.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* gateway.
  - *Relations:* uses worker tools; pays with Dot credits.
  - *Never mix with:* Codex Cloud (A -cloud model is a container Dot worker on Dot credits, not Codex Cloud (RT-05)).
  - *Forms:* format `<slug>-cloud`.
  - *Evidence:* RT-05. R cli.py:1358-1362; R catalog.py:130, 150-155, 168-173, 178-186, 432-434; R http_server.py:2751-2762; R provider_bridge.py:98 (@cloud).
- **room model prefix** (`room_model_prefix`). A model name dot:<Dot> (or dot:primary) sent to a gateway: the gateway answers in that Dot's room (turn route room), on Dot credits. It is a second way to choose turn route room; /v1/models lists one per Dot.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* gateway; room.
  - *Relations:* uses turn route; pays with Dot credits.
  - *Never mix with:* Dot worker (A dot: model answers in the room; no Dot worker runs).
  - *Forms:* format `dot:<Dot>`.
  - *Evidence:* RT-05. R http_server.py:2481, 2751-2762, 4148-4239; R cli.py:1239-1243 (turn-route precedence: cloud alias, x-dot-bridge-plane, forced plane, dot: slug, default).
- **model provider** (`model_provider`). An entry in a client's settings that sends the client's model calls somewhere: to a gateway's /v1 (the Codex CLI table `[model_providers.dot_bridge]`, Claude Code settings), or to the client's built-in OpenAI model provider. use bridge|openai and cg_profile model-provider switch it.
  - *Owner:* Codex CLI and ChatGPT Desktop, and their settings files.
  - *Needs first:* gateway.
  - *Relations:* configures gateway.
  - *Never mix with:* gateway (The model provider is a client setting that points at a gateway); MCP entry (Two client entries: model calls versus tools).
  - *Takes over from retired words:* backend (bare), provider (bare).
  - *Forms:* cg_profile_command `model-provider`; value_of `model_provider_choice.bridge`.
- **profile pool** (`profile_pool`). A consented set of profiles one gateway may use to create Dot workers. Two kinds: member (profiles signed in as distinct members of one workspace; what profile-pool create writes) and workspace (profiles in distinct workspaces; hand-written profile pool files). Both stay.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* profile; gateway.
  - *Relations:* contains profile.
  - *Never mix with:* numbered configuration (Both were called pools); Dot worker set (Both were 'pool').
  - *Takes over from retired words:* pool (bare).
  - *Forms:* cli_family `profile-pool`; cli_flag `--profile-pool`; json_field `profile_pool`; error_prefix `profile_pool`; state_path `D/profile-pools.json`; value_of `profile_pool_member_key.member`.
  - *Evidence:* R profiles.py:379-387, 460-468, 488-504.
- **bridge wiring** (`bridge_wiring`). The bridge-owned blocks in a client: MCP entry, model provider entry, skills, AGENTS.md or CLAUDE.md block, Claude settings. A wired profile has them.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* profile.
  - *Relations:* configures MCP entry.
  - *Takes over from retired words:* managed.
  - *Forms:* value_of `client.codex`.
- **usage passthrough** (`usage_passthrough`). The experimental passing of signed-in ChatGPT Desktop API calls through a profile gateway. Off by default; it can block Send (CGR:378).
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* profile gateway.
  - *Relations:* part of profile gateway.
  - *Forms:* cli_flag `--usage-passthrough`; cg_profile_key `gateway.usagePassthrough`.
- **ChatGPT Desktop auth mode** (`desktop_auth_mode`). How ChatGPT Desktop authenticates to its profile gateway: own_token (default; turns Remote Control off) or signed_in (its own ChatGPT sign-in). cg_profile model-provider PROFILE bridge -OwnToken|-SignedIn chooses it.
  - *Owner:* Codex CLI and ChatGPT Desktop, and their settings files.
  - *Needs first:* profile gateway.
  - *Relations:* part of profile gateway.
  - *Forms:* value_of `desktop_auth_mode.own_token`.
  - *Evidence:* CGP:172, 3764-3777; CGR:377.
- **file root** (`file_root`). A local folder that an MCP server or gateway lets workers read or write through file callbacks (file_access=read|write, --file-root, --allow-file-write; gateways also --allowed-file-root and --mcp-result-root).
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* one of: MCP server or gateway.
  - *Never mix with:* workspace (workspace=off|read|write meant file access, not the ChatGPT workspace); container (/workspace in a container is a folder, not a file root).
  - *Forms:* cli_flag `--file-root`; mcp_field `file_access`; json_field `file_roots`; env_var `DOT_BRIDGE_FILE_ROOT`; py_module `file_root`; value_of `file_access.read`.

### SSH routes, relays and the tailnet

- **SSH route** (`ssh_route`). How SSH bytes reach a compute lease's sshd: portal (default), tailnet (guest mode, when a guest node exists), rendezvous (opt-in bulk route, c10a), tunnel (reserved). auto is the selection policy, not an SSH route. READY needs portal verified.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* compute lease.
  - *Relations:* reached through owner portal.
  - *Never mix with:* turn route (Both were 'route': who answers a model turn versus how SSH bytes travel); SSH target (How bytes travel versus which sshd they reach); Tailscale SSH access (Tailscale SSH access bypasses admission; it is not an SSH route of the bridge); reverse forward (The reverse forward is the ssh -R leg of a forwarded gateway, not a tunnel route).
  - *Takes over from retired words:* route (bare).
  - *Forms:* cli_flag `--ssh-route`; json_field `ssh_route_requested, ssh_route_chosen, ssh_route_reason, ssh_routes`; error_prefix `ssh_route`; value_of `ssh_route.portal`.
  - *Evidence:* D compute_transport.py:21-23; D compute_admission.py:397, 424, 838-847; A cli.py:519-555.
- **owner portal** (`owner_portal`). The service's per-container web portal (*.chatgpt.site, path /_portals/native-session) that the portal SSH route uses.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* container.
  - *Relations:* part of container.
- **portal relay** (`portal_relay`). Our portal relay binary (`dbrelay`) baked into a compute configuration, which carries portal SSH route bytes to the lease sshd or the guest sshd. Modes stream, ws-serve and ws-dial.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* compute configuration; owner portal.
  - *Relations:* runs in container.
  - *Never mix with:* forward relay (Remote host to PC versus owner portal to container).
  - *Takes over from retired words:* relay (bare).
- **rendezvous relay** (`rendezvous_relay`). The operator's Cloudflare Worker that carries container-dialed WebSocket legs for the rendezvous SSH route: dbr-rendezvous (production), dbr-rendezvous-next (staging) and dbr-rendezvous-v0100 (frozen 0.10.0). Opt-in for bulk transfer.
  - *Owner:* The operator's Cloudflare account (rendezvous relay).
  - *Needs first:* nothing.
  - *Never mix with:* forward relay (Both are relays; qualify every relay).
  - *Takes over from retired words:* relay (bare).
  - *Forms:* value_of `ssh_route.rendezvous`.
  - *Evidence:* A rendezvous/rdv.py:4-23; A compute_rendezvous.py:67-89; DESIGN.md:291.
- **forward relay** (`forward_relay`). A TLS process on the PC that carries a remote host's model and MCP calls to a forwarded gateway.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* gateway.
  - *Relations:* part of forwarded gateway.
  - *Never mix with:* portal relay (Remote host to PC versus owner portal to container); rendezvous relay (Both are relays; qualify every relay).
  - *Takes over from retired words:* relay (bare).
- **reverse forward** (`reverse_forward`). The ssh -R leg of a forwarded gateway, from the remote host back to the forward relay. It needs an SSH path that allows a loopback reverse forward: Tailscale SSH access, or the guest sshd once admission passes. The lease sshd cannot carry it.
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* forward relay.
  - *Relations:* part of forwarded gateway.
  - *Never mix with:* SSH route (The reverse forward is the ssh -R leg of a forwarded gateway, not a tunnel route).
- **exec channel** (`exec_channel`). The service's command channel into a container (ASB `EnvironmentService` exec, read, write). Env access and admission use it; the reserved tunnel SSH route would ride on it.
  - *Owner:* OpenAI's backend: ChatGPT backend-api, ASB API, Codex Cloud.
  - *Needs first:* container.
  - *Relations:* part of container.
  - *Never mix with:* env access (Env access is the bridge feature; the exec channel is the service transport).
- **ChatGPT Desktop exec relay** (`desktop_exec_relay`). The ChatGPT Desktop exec-server path to a linked PC. Worker tools pc_readonly use it (with --worker-pc-root), and env --pc uses it for status and info only.
  - *Owner:* Codex CLI and ChatGPT Desktop, and their settings files.
  - *Needs first:* linked PC; ChatGPT Desktop.
  - *Takes over from retired words:* relay (bare).
- **tailnet** (`tailnet`). The operator's Tailscale network. Tailnet nodes the bridge makes carry tag:dot-cloud-workers; the policy allows only non-root Tailscale SSH into that tag, and the tag reaches nothing (FRIC:26).
  - *Owner:* The operator's tailnet on Tailscale.
  - *Needs first:* nothing.
  - *Forms:* cli_family `tailnet`; error_prefix `tailnet`; value_of `ssh_route.tailnet`.
- **tailnet node** (`tailnet_node`). One computer or container on the tailnet. Kinds the bridge makes: guest node and worker node.
  - *Owner:* The operator's tailnet on Tailscale.
  - *Needs first:* tailnet.
  - *Relations:* part of tailnet.
  - *Takes over from retired words:* device, node (bare).
  - *Forms:* json_field `tailnet_node`.
- **guest node** (`guest_node`). The guest's own tagged tailnet node, named by the guest name: ephemeral by default when a tailnet credential is configured, persistent with --persistent-tailnet (the ruled default, not yet the code default). compute down deletes it and verifies it is gone.
  - *Owner:* The operator's tailnet on Tailscale.
  - *Needs first:* guest; tailnet.
  - *Relations:* kind of tailnet node.
  - *Never mix with:* worker node (Two kinds of tailnet node).
  - *Takes over from retired words:* node (bare).
  - *Forms:* cli_flag `--persistent-tailnet`.
  - *Evidence:* D compute_guest_tailnet.py:18-24, 93-98, 143; DESIGN.md:316.
- **worker node** (`worker_node`). A container Dot worker's tagged tailnet node, made by tailnet join and removed by tailnet leave or tailnet reap.
  - *Owner:* The operator's tailnet on Tailscale.
  - *Needs first:* Dot worker; tailnet.
  - *Relations:* kind of tailnet node.
  - *Never mix with:* guest node (Two kinds of tailnet node).
  - *Takes over from retired words:* node (bare).
- **DERP relay** (`derp_relay`). A Tailscale DERP relay server, used when two tailnet nodes have no direct path.
  - *Owner:* The operator's tailnet on Tailscale.
  - *Needs first:* tailnet.
  - *Relations:* part of tailnet.
  - *Takes over from retired words:* relay (bare).
- **control relay** (`control_relay`). The bridge's optional control relay for Tailscale coordination traffic from a container (DOT_BRIDGE_TS_CONTROL_RELAY).
  - *Owner:* dot_bridge processes and their local state, including software the bridge puts in a guest or a configuration.
  - *Needs first:* tailnet.
  - *Relations:* part of tailnet.
  - *Takes over from retired words:* relay (bare).
  - *Forms:* env_var `DOT_BRIDGE_TS_CONTROL_RELAY`.
<!-- /generated:glossary_entries -->

## 8. Registered phrases

Compounds and replacement phrases. Every replacement the checker suggests is a term or one of these.

<!-- generated:glossary_phrases -->
| Phrase | Form of | Meaning |
| --- | --- | --- |
| model-only Dot worker | Dot worker | A Dot worker with worker tools none. |
| container Dot worker | Dot worker | A Dot worker with worker tools container: its own fork's container. Also the drive pattern where it drives compute; reaching a lease from it needs its worker node, a guest node and a tag-to-tag tailnet rule the current policy lacks. |
| PC read-only Dot worker | Dot worker | A Dot worker with worker tools pc_readonly (serve only today). |
| default profile home | profile home | ~/.codex, used by the built-in default profile and by shareCodexHome profiles. |
| draft lease | lease | A lease of lease class draft (threadless). |
| fork lease | lease | A lease of lease class fork (a no-turn fork). |
| build draft lease | lease | A lease of lease class build_draft, held while a bake runs. |
| lease container | container | The container a lease records. |
| container shell proxy | container | The proxy and CA settings env --proxy installs in a container. |
| rendezvous grant | rendezvous relay | A time-limited token the rendezvous relay issues for one lease (today `Worker lease`). |
| recorded threads | exec recorder | Codex CLI exec-server threads the exec recorder saw. |
| ChatGPT Desktop app-server process | ChatGPT Desktop | A codex.exe process that ChatGPT Desktop runs (today called `codex.exe workers`). |
| profiles file backup | profiles file | A copy of the profiles file made by cg_profile backup. |
| quota cache | quota | The bridge's last saved quota reading. |
| partial answer | turn | Text a worker produced before its turn ended or was cut (today `partial draft`). |
| admission attempt | admission | One run of admission on a compute lease (today `admission generation`). |
| report directory | fleet session | Where fleet run writes progress and reports (--out). |
| final answer record | spawn | The saved final answer of an assignment (today `terminal checkpoint`). |
| delegation label | delegation | The optional name of a delegation (--label, today --name). |
| delegation queue | delegation | Where a delegation waits before it starts (--queue-timeout). |
| blocker reference | worker generation | The reference recovery uses to recheck one blocked generation. |
| profile without a gateway | profile | A profile with an MCP entry but no profile gateway (today `MCP-only profile`). |
| wired profile | bridge wiring | A profile whose clients carry bridge wiring. |
| launch variables | profile | Environment variables cg_profile sets on every launch (today $script:ManagedEnv). |
| model provider entry | model provider | The settings block of a model provider in a client. |
| gateway owner | principal | The principal that started a profile gateway (`owner_revision`, `--expected-owner`, `--owner-only`). |
| batch turn number | turn | The count of turns within one batch (today 'batch turn'). |
| orchestrator session | agent | Our own orchestrating agent run that coordinates other agents (briefs call it `coordinator session`). |
| SSH session | SSH route | One OpenSSH connection to a lease. |
| tmux session | compute lease | The tmux session main that compute attach opens in a lease. |
| HTTP route | gateway | A path the gateway serves, such as /v1/responses or /mcp. |
| network path | gateway | How a network health probe reached its target: through an HTTP proxy, or not (today field `route` in network health rows). |
| usage origin | quota | Which client path produced a usage record: claude_code or claude_subagent (today usage record `route` values `claude-code` and `claude-subagent`). |
| platform sandbox | container | Whatever technology runs each container upstream. It is not documented, so we never name it. |
| profile pool health key | profile pool | The existing health row digest selected by the profile pool member_key. It identifies a workspace or a member within a workspace. |
| slot hold | slot | The record that one holder holds a slot (today `reservation`). Its holder field holds the identity. holder_kind distinguishes a lease handle, worker name or worker key. holder_label preserves the independent display text (RN-0808). |
| scratch folder | project session | The isolated folder a supervised project session writes to (project_supervise). |
| independent process | owner process | A process that outlives the command that started it (today a `standalone` proxy process). |
| API call | OpenAI service | One raw call to backend-api or the ASB API. |
| max model entries | model provider | Model list entries that expose each model's maximum context window (--no-max-models turns them off). |
| Dot worker limit record | member | The bridge's record of a member's Dot worker refusals for quota, in shared state (service limit seen, bridge record kept). |
<!-- /generated:glossary_phrases -->

## 9. Never-mix pairs

<!-- generated:glossary_confusables -->
| Term | Never mix with | Why |
| --- | --- | --- |
| workspace | member | A workspace contains members; the auth account_id is the workspace id, not a member id. |
| workspace | profile | A profile is a local identity; several profiles can sign in to one workspace. |
| member | profile | A profile signs in as a member; two profiles can be two members of one workspace (ajam, polaris). |
| member | assignment | A batch unit is an assignment, never a member. |
| member | operator | The operator is the human; a member is a ChatGPT user. |
| workspace | Dot cloud computer | The Dot cloud computer was called the Dot workspace. |
| workspace | file root | workspace=off\|read\|write meant file access, not the ChatGPT workspace. |
| file root | container | /workspace in a container is a folder, not a file root. |
| Windows user | member | Shared state is per Windows user; slots were keyed by workspace; neither is a member. |
| PC | linked PC | Every linked PC is a PC; the operator's PC is a linked PC only if linked to a Dot. |
| PC | gateway host | The gateway host is usually the PC, but a gateway can run elsewhere. |
| gateway host | remote host | A remote host reaches a forwarded gateway that runs on the gateway host. |
| profile state | shared state | Same folder name .dot_bridge; one per profile home, one per Windows user. |
| profile home | shared state | ~/.codex and ~/.dot_bridge both live in the Windows user's home folder. |
| profiles file | configuration | cg_profile's config file is the profiles file; a configuration is an upstream recipe. |
| Dot | room | The room is the Dot's main conversation; a room turn is the Dot answering itself. |
| room | Dot worker | Both pay Dot credits; the room is serialized, Dot workers are separate threads. |
| room | source thread | Forks copy source threads, not the room. |
| source thread | Dot worker | A Dot worker is usually a fork of a source thread; source_in_place uses the source itself. |
| Dot worker | Codex worker | Dot credits versus Codex credits; never a fallback from one to the other. |
| Dot worker | subagent | A subagent is native to an agent runtime; a Dot worker is a bridge-driven Dot thread. |
| Codex worker | subagent | The Codex-credit child thread was called a subagent. |
| worker | agent | An agent is the operator's runtime; a worker is a model thread the bridge drives. |
| agent | Dot worker | agent_spawn created Dot workers, not agents. |
| agent | operator | The operator is the human; an agent is software. |
| Dot worker | no-turn fork | Both are forks with containers; a no-turn fork never runs a model turn. |
| Dot worker | lease | env start creates a lease with no worker; --worker HANDLE mixed them. |
| fork | container | A fork is a thread; it gets a container only with a configuration. |
| fork | no-turn fork | A no-turn fork is a fork used only for its container. |
| fork | draft | A fork has a thread; a draft has none. |
| draft | build draft | Both are onboarding drafts; a build draft has a thread and serves a bake. |
| draft | onboarding draft | A draft is the threadless kind of onboarding draft. |
| draft | partial answer | Answer text cut short is a partial answer. |
| container | guest | The guest runs inside the container in guest mode. |
| container | lease | A lease is the bridge's record; the container is the service's sandbox. |
| container | Dot cloud computer | The Dot cloud computer is never a lease container. |
| container | platform sandbox | We call the sandbox the container; its hosting technology is unknown. |
| lease handle | guest name | env-<32 hex> versus the guest's fixed name. |
| lease handle | SSH host alias | NAME.dbr maps to a lease; it is not the handle. |
| guest name | SSH host alias | GUESTNAME.dbr is one alias form; human aliases differ. |
| configuration | snapshot | A snapshot is the image of one configuration revision. |
| snapshot | checkpoint | A checkpoint copies outputs to the profile; a snapshot is a configuration image. |
| snapshot | profiles file backup | cg_profile backups were called registry snapshots. |
| worker configuration | compute configuration | compute up never uses the worker configuration. |
| worker configuration | base configuration | The base configuration is the fallback when the worker configuration does not resolve. |
| worker configuration | offline configuration | network=false spawns use the offline one. |
| numbered configuration | profile pool | Both were called pools. |
| bake | build draft | A bake uses a build draft; a build draft is not a bake. |
| bake | guest bake | A guest bake is a bake of a compute configuration with the guest kit. |
| MCP server | gateway | stdio process versus HTTP server. |
| MCP server | MCP endpoint | Same tools; process versus /mcp on a gateway. |
| gateway | model provider | The model provider is a client setting that points at a gateway. |
| gateway | profile gateway | A profile gateway is the gateway one profile keeps on a fixed port. |
| profile gateway | forwarded gateway | A forwarded gateway is fresh; its plan never touches the profile gateway. |
| model provider | MCP entry | Two client entries: model calls versus tools. |
| turn route | SSH route | Both were 'route': who answers a model turn versus how SSH bytes travel. |
| turn route | worker strategy | Both were 'worker plane'. |
| SSH route | SSH target | How bytes travel versus which sshd they reach. |
| compute mode | SSH target | A guest-mode lease has both a guest sshd and a lease sshd. |
| compute mode | worker tools | Where commands run in a lease versus where a Dot worker's tools run. |
| lease class | compute mode | Launch path (draft, fork, ...) versus guest or plain. |
| lease class | Dot worker | Lease class draft or fork names a container with no Dot worker in it; a draft has no thread at all (RT-03). |
| lease class | Dot credits | Each lease class says who pays at launch: draft and fork run no model turn; codex_cloud_task spends Codex credits. |
| container model alias | Codex Cloud | A -cloud model is a container Dot worker on Dot credits, not Codex Cloud (RT-05). |
| room model prefix | Dot worker | A dot: model answers in the room; no Dot worker runs. |
| container fork slot | fork creation slot | Both were 'fork slot': one container fork per workspace versus 2 fork creations per profile. |
| container fork slot | draft slot | Forks and drafts are limited separately. |
| profile gate | container fork slot | Per profile versus per workspace; both are part of container admission. |
| admission | container admission | Compute readiness checks versus locks before a container fork. |
| core checks | tool checks | Proposed split of admission. |
| slot | service limit | A slot is a bridge lock, never a service fact. |
| bridge limit | service limit | Help must say which one it states. |
| quota | bridge limit | The quota is the service's allowance; bridge limits are local. |
| limit window | context window | Both were 'window'. |
| Dot credits | Codex credits | Two separate quotas. |
| Codex CLI | ChatGPT Desktop | Two products. |
| Codex Cloud | Codex credits | A product versus a quota; Codex in a product name says nothing about who pays. |
| delegation | spawn | A delegation never uses a Dot worker. |
| delegation | project session | One-shot job versus persistent project conversation. |
| project session | fleet session | Room or Codex worker versus a local Codex CLI session on a gateway. |
| MCP session | fleet session | Both were 'session'. |
| PC agent | guest agent | Driving from the PC versus running in the guest. |
| guest agent | attached worker | An agent on a forwarded gateway versus a planned Dot worker inside the guest. |
| guest agent | container Dot worker | Both were called guest workers or cloud workers. |
| env access | exec channel | Env access is the bridge feature; the exec channel is the service transport. |
| env access | compute | Two command families that both reach leases: env (exec channel) and compute (SSH). |
| Dot cloud computer | Dot runtime | Separate upstream resources until a probe ties them together. |
| Dot computer | linked PC | A linked PC is one kind of Dot computer. |
| Local Work host | linked PC | Both are Dot computers; Local Work runs with no window on Linux. |
| guest node | worker node | Two kinds of tailnet node. |
| Tailscale SSH access | SSH route | Tailscale SSH access bypasses admission; it is not an SSH route of the bridge. |
| Tailscale SSH access | lease sshd | Tailscale SSH lands on the guest's own sshd identity, not the lease sshd. |
| lease sshd | guest sshd | Container side versus guest side. |
| forward relay | portal relay | Remote host to PC versus owner portal to container. |
| forward relay | rendezvous relay | Both are relays; qualify every relay. |
| reverse forward | SSH route | The reverse forward is the ssh -R leg of a forwarded gateway, not a tunnel route. |
| owner process | owner lock | The process versus its lock file. |
| owner lock | lease | Child, session and pool leases were process locks. |
| principal | owner process | A gateway caller versus a local process. |
| room fallback | Codex worker | The only fallback is the room; Codex credits are never a fallback. |
| spare worker | Dot worker set | A spare worker is one member of a Dot worker set. |
| profile pool | Dot worker set | Both were 'pool'. |
| billing basis | turn route | What quota admission rests on versus who answers. |
<!-- /generated:glossary_confusables -->

## 10. Retired words

These words have no concept of their own. Prose matching ignores code spans, URLs, paths and upstream literals;
identifier matching works on word tokens (snake, kebab, camel and Pascal case).

<!-- generated:glossary_retired -->
| Retired word | Say instead | Enforce | Note |
| --- | --- | --- | --- |
| account | workspace, member, profile | baseline | account_id, chatgpt_account_id and ChatGPT-Account-Id are upstream literals. |
| managed | container Dot worker, profile gateway, bridge wiring, lease, launch variables | baseline | Upstream: managed settings (Claude Code), ResumeManagedEnvironment, the fork request field managed. |
| unmanaged | default profile home | after |  |
| plane | turn route, backend-api, ASB API, exec recorder, SSH target | baseline | Upstream: Tailscale control plane. |
| backend (bare) | turn route, model provider, backend-api, lease class | baseline |  |
| mode (for the turn route) | turn route | after | compute mode, guest mode, plain mode, ChatGPT Desktop auth mode and --read-only-mode stay. |
| direct | model-only Dot worker, env access, API call | baseline | --allow-direct-refresh (OAuth refresh) stays; direct_source is renamed (RN-0502). |
| standalone | lease, independent process | baseline |  |
| VM | container, guest, platform sandbox | baseline | The display name 'dot-bridge vm-pool N' is an upstream literal: its recognizer stays. |
| machine | container, guest, PC | baseline |  |
| Orbit | Dot, room, source thread | baseline | Upstream: orbit_cca*, orbit_daily_limit (server notice), aeon_kind value orbit. |
| coordinator | room, orchestrator session | baseline |  |
| recipe | configuration | review |  |
| reservation | slot, slot hold | baseline |  |
| helper (as a unit of work) | assignment | review | helper stays for small programs (DTN_ID_HELPER, helper scripts). |
| Codex (bare) | Codex CLI, ChatGPT Desktop, Codex Cloud, Codex credits, Codex worker | baseline |  |
| dots (identifier or value) | Dot worker, room, Dot | after | The guest-name segment -dots- is an operator-ruled literal (decision D05). |
| provider (bare) | model provider, gateway | review |  |
| route (bare) | turn route, SSH route, HTTP route, network path | review | podnet route is an upstream literal. |
| relay (bare) | portal relay, forward relay, rendezvous relay, DERP relay, control relay, ChatGPT Desktop exec relay | review |  |
| session (bare) | MCP session, fleet session, project session, SSH session, tmux session, orchestrator session | review |  |
| pool (bare) | profile pool, numbered configuration, spare worker, Dot worker set | baseline |  |
| home (bare) | profile home, default profile home | review | CODEX_HOME and --codex-home stay (upstream variable). |
| window (bare) | context window, limit window | review | Case-sensitive: Windows (the OS) is fine. |
| user (for a workspace member) | member | baseline |  |
| Dot compute / Codex compute | compute, lease class | baseline |  |
| Dot agent / Codex agent | Dot worker, room, gateway-backed agent, Codex CLI | baseline |  |
| box | container | review |  |
| fork slot (ambiguous) | container fork slot, fork creation slot | baseline |  |
| environment (bare) | container, configuration, Dot cloud computer, env access | baseline | Upstream: EnvironmentService, EnvironmentConfig, environment_id, environment_config_id, ccarenv_, /tbo/{dot}/environment. Codex Cloud's own docs call a configuration an environment: quote it in code font. |
| owner (bare) | owner process, owner lock, gateway owner | review |  |
| node (bare) | tailnet node, guest node, worker node | review | Case-sensitive. The node CLI (Node.js) appears in code font. |
| host (bare) | gateway host, remote host, Local Work host, PC | review |  |
| device | tailnet node | review |  |
<!-- /generated:glossary_retired -->

## 11. Upstream and ruled literals

Exact strings that belong to OpenAI, Codex CLI, Claude Code, Tailscale, Cloudflare, or to an operator ruling. Code
keeps them; checks never flag them. Local variables that hold them use our words (`workspace_id = creds.account_id`).

<!-- generated:glossary_upstream -->
| Literal | Owner | Upstream object | Our term | Where |
| --- | --- | --- | --- | --- |
| `account_id` | openai_service | Auth field: the workspace id. | workspace | R auth.py:100-108, asb.py, backend.py, ws.py, wire.py, pool.py, profiles.py, http_server.py |
| `chatgpt_account_id` | openai_service | JWT claim: the workspace id. | workspace | R auth.py:143-146 |
| `chatgpt_user_id` | openai_service | JWT claim: the member id. | member | R auth.py:105 |
| `ChatGPT-Account-Id` | openai_service | Request header carrying the workspace id. | workspace | R backend.py:601-603, ws.py:575-576 |
| `expected_account` | openai_service | ROOM_HEADERS key. | workspace | R wire.py:213, 419 |
| `orbit_cca` | openai_service | Thread originator of a Dot's own worker thread. | source thread | R worker_plane.py:131 |
| `orbit_cca_web` | openai_service | Thread originator. | source thread | R worker_plane.py:131 |
| `orbit_cca_desktop` | openai_service | Thread originator and the prewarm_dot service name. | source thread | R worker_plane.py:131, 146 |
| `orbit_cca_mobile` | openai_service | Thread originator. | source thread | R worker_plane.py:131 |
| `orbit_daily_limit` | openai_service | Upstream server_notice value for the Dot's daily limit. | room | R ws.py:286, messages.py:232 |
| `aeon_kind` | openai_service | Client metadata key; value orbit marks a prewarm_dot thread. | Dot worker | R worker_plane.py:147 |
| `aeon_child` | openai_service | Thread source that asb.prewarm() sends by default for every Prewarm-created thread: Codex workers, prewarm_dot Dot workers and the prewarm source seed alike. It does not say who pays; the billing basis does. | thread | R asb.py:1667-1679; R worker_plane.py:141-147, 3075-3076, 3915-3926, 4173-4184 |
| `Prewarm` | openai_service | Thread creation origin used for Codex workers, prewarm_dot Dot workers and the prewarm source seed. | thread | R worker_plane.py:139-147, 3075-3076 |
| `EnvironmentService` | openai_service | ASB service that runs containers. | container | R asb.py; D compute_lifecycle.py:163 |
| `ResumeManagedEnvironment` | openai_service | EnvironmentService method. | container | D compute_lifecycle.py:163 |
| `EnvironmentConfig` | openai_service | ASB configuration resource. | configuration | R cloud_worker_env.py |
| `environment_id` | openai_service | ASB id of a container (ccarenv_). | container | R env_access.py:1302 |
| `environment_config_id` | openai_service | ASB id of a configuration (asenvcfg_). | configuration | R env_access.py:1292 |
| `ccarenv_` | openai_service | Container id prefix. | container | upstream ids |
| `asenvcfg_` | openai_service | Configuration id prefix. | configuration | upstream ids |
| `asenvcfg_base` | openai_service | The upstream base configuration. | base configuration | R cloud_worker_env.py:81; README:1138 |
| `CreateOnboardingDraft` | openai_service | ASB call that creates an onboarding draft. | onboarding draft | R env_access.py:1291 (CREATE_ONBOARDING) |
| `start_thread` | openai_service | CreateOnboardingDraft field. | onboarding draft | R env_access.py:1292; D compute_draft.py:187-188 |
| `/tbo/{dot}/environment` | openai_service | Dot cloud computer API path (status, wake, recreate). | Dot cloud computer | R wire.py:391-392 |
| `/tbo/{dot}/runtime` | openai_service | Dot runtime API path (pause, resume). | Dot runtime | R wire.py:393 |
| `openai_cloud` | openai_service | Computer kind of the Dot cloud computer. | Dot cloud computer | R computers listing |
| `/_portals/native-session` | openai_service | Owner portal path. | owner portal | D compute_portal.py |
| `caas_session_limit_reached` | openai_service | Service capacity refusal. | service limit | CMN:7 |
| `managed settings` | claude_code | Claude Code admin settings. | Claude Code | Claude Code docs |
| `Tailscale control plane` | tailscale | Tailscale coordination server. | tailnet | Tailscale docs |
| `model_providers` | codex_cli | Codex config.toml table. | model provider | Codex config.toml |
| `mcp_servers` | codex_cli | Codex config.toml table. | MCP entry | Codex config.toml |
| `workspace-write` | codex_cli | Codex sandbox mode. | Codex CLI | fleet --sandbox |
| `~/.agents/skills` | codex_cli | Shared skills folder read by several clients. | bridge wiring | install-skill --client agents |
| `multi_agent` | codex_cli | Codex CLI native subagent feature (on by default; multi_agent_v2 opt-in). | subagent | FRIC:69 |
| `codex-code-mode-host` | codex_cli | Codex CLI companion binary needed for shell tools. | Codex CLI | DOGF:89; BENCH:39 |
| `Cloudflare Worker` | cloudflare | Cloudflare product. | rendezvous relay | A rendezvous/ |
| `Durable Object` | cloudflare | Cloudflare product. | rendezvous relay | A rendezvous/ |
| `dbr-rendezvous` | cloudflare | Production rendezvous relay deployment. | rendezvous relay | A rendezvous/rdv.py:4-23 |
| `tag:dot-cloud-workers` | tailscale | Tailnet tag of bridge nodes. | tailnet node | FRIC:26 |
| `dot-bridge cloud worker` | dot_bridge | Display name of today's default worker configuration (persistent upstream object). | worker configuration | R cloud_worker_env.py:71-74 |
| `dot-bridge vm-pool` | dot_bridge | Display name prefix of existing numbered worker configurations ('dot-bridge vm-pool N'). | numbered configuration | R cloud_worker_env.py:68, 73 |
| `dot-bridge compute` | dot_bridge | Display name of the compute configuration; numbered copies 'dot-bridge compute N'. | compute configuration | D cloud_worker_env.py:79-95 |
| `-dots-` | dot_bridge | Payer segment of guest names made before 0.2.0 (D guest_kit/sizing.py:47-48, 62). New guest names drop it (decision D05). | guest name | D guest_kit/sizing.py:62; D compute_session.py:360; D compute_guest.py:290-291 |
| `podnet route` | dot_bridge | podnet command and route file (podnet-route.yml). | guest network | D guest_kit/podnet.py |
| `X-Dot-Plane` | dot_bridge | Baked portal relay header (value host = container sshd). | SSH target | D compute_transport.py:57-59; DC relay/main.go:271 |
| `X-Dot-Lease-Token` | dot_bridge | Baked portal relay header. | lease | D compute_transport.py:57-59 |
| `ws-dial` | dot_bridge | Portal relay mode beside stream and ws-serve. | portal relay | DESIGN.md:291 |
<!-- /generated:glossary_upstream -->

## 12. Value sets (enums)

One value set per concept, spelled the same on every surface.

<!-- generated:glossary_enums -->
- **turn_route** (term turn route; default `dot_worker`): `room`: The Dot answers in its room. Spends Dot credits. Serialized per Dot.; `dot_worker`: A Dot worker answers. Spends Dot credits.; `codex_worker`: A Codex worker answers. Spends Codex credits; needs --allow-codex-credits.; `echo`: Test turn route: the gateway echoes the request. Spends no Dot credits and no Codex credits.
- **fallback_turn_route** (term turn route; default `none`): `none`: No fallback: the request fails with the turn route's own error.; `room`: Answer in the room when the default turn route cannot. Spends Dot credits.; `codex_worker` (refused): Always refused: Codex credits are never a fallback.
- **turn_route_taken** (term turn route; default ``): `room`: Answered in the room.; `project_session` (proposed): Answered by a project session turn (header value project today, R http_server.py:4224).; `dot_worker`: Answered by a Dot worker.; `dot_worker_shared`: The source thread used in place answered (worker strategy source_in_place). An internal WorkerSession value today; not sent in the header (R worker_plane.py:1064).; `codex_worker`: A Codex worker that worker_spawn turn_route=codex_worker started answered (today `codex_subagent`, R agents.py:3634, 3766).; `codex_worker_prewarm`: A Codex worker that a gateway on turn route codex_worker bound from a Prewarm-origin thread answered (today header value `subagent` and internal value `codex_prewarm`; R provider_bridge.py:90, 94; R worker_plane.py:133, 173).; `local`: Answered by the gateway itself with no model turn (replays, refusals, local outcomes; billing none).; `echo`: Test turn route.
- **worker_tools** (term worker tools; default `none`): `none`: No container and no shell of its own. Over MCP it can still use the bridge's file tools on a file root (file_access=read|write). In a gateway, its tool calls go back to the client agent.; `container`: Its fork's own cloud container. Bridge limit: one container fork at a time per workspace on this Windows user (per member after fix #5); the profile gate also applies.; `pc_readonly`: A read-only shell on this PC through the ChatGPT Desktop exec relay, outside the exec recorder. serve only today; needs --worker-pc-root.; `dot_cloud_computer` (refused): Header value only (today `dot_workspace`): parsed, then always refused per request (R provider_bridge.py:2147). It stays offered and refused.
- **worker_strategy** (term worker strategy; default `fork,fork_full`): `prewarm_dot`: Create a new Dot thread directly (Prewarm origin). Opt-in. Billing basis client_service_label.; `fork`: Fork a source thread. Default, first. Takes a fork creation slot.; `fork_full`: Fork a source thread with its full history. Default, second. Takes a fork creation slot.; `source_in_place`: Use the source thread itself, sharing history with the Dot's own worker. Disabled by default. Reported as dot_worker_shared.; `worker_tool_create` (reserved): Reserved: refused until built.
- **source_seed_policy** (term source seed policy; default `auto`): `auto`: Seed a source thread only when none is usable, by the default order.; `room`: Seed through a room turn. Spends Dot credits.; `prewarm`: Seed through a Prewarm-origin thread. Spends Dot credits.; `off`: Never seed; fail when no source thread is usable (env start always uses off).
- **ssh_route** (term SSH route; default `auto`): `auto`: Selection policy, not an SSH route: portal first, then tailnet when a guest node exists.; `portal`: Through the owner portal to the portal relay in the container. Default.; `tailnet`: Straight to the guest node over the tailnet. Guest mode only; offered when a guest node is enrolled (compute-dogfood).; `rendezvous`: Through your rendezvous relay. Opt-in bulk route (c10a, plain mode).; `tunnel` (reserved): Through the exec channel. Reserved: refused until built.
- **ssh_target** (term SSH target; default `guest`): `guest`: The guest sshd (127.0.0.1:2022 in the guest). Default in guest mode.; `container`: The lease sshd in the container itself.
- **compute_mode** (term compute mode; default `guest`): `guest`: Boot a guest inside the container and SSH into it. Default.; `plain`: No guest: SSH into the container itself (compute up --plain).
- **guest_network** (term guest network; default `podnet`): `podnet`: podnet's unix-eth network: the guest reaches the network with no proxy settings inside it.; `passt`: passt user-mode networking. The automatic fallback when podnet fails, and a selectable option.
- **lease_class** (term lease class; default `draft`): `draft`: A threadless onboarding draft on a configuration (CreateOnboardingDraft, start_thread false). At launch: no model turn and no model tokens (measured 2026-12-19, DOGF:70). Container time against any quota: not measured.; `build_draft`: The threaded onboarding draft a bake uses (start_thread true; R env_access.py:1285-1316). At launch: the bake sends no model turn; whether its thread runs one, and container time against any quota: not measured.; `fork`: A no-turn fork of a Dot source thread with a container (ThreadService/Fork plus a configuration). At launch: no model turn (created with no turn by forkprobe 2026-12-19, 4 ran at once, DOGF:93; token counters not read). Container time against any quota: not measured.; `codex_cloud_task` (planned): A Codex Cloud task (DESIGN increment 6). At launch: Codex credits, only behind explicit opt-in (--allow-codex-credits).; `local_wsl` (planned): A local WSL guest on the PC (DESIGN increment 5). At launch: no service capacity and no credits.; `auto` (planned): Selection policy for compute up --lease-class, not a lease class: draft first, local_wsl after an eligible capacity refusal (DESIGN increment 5).
- **tool_set** (term tool set; default `workers`): `workers`: Only the worker_* tools.; `full`: Every tool: worker_*, env_*, dot_* and the rest.; `legacy`: HTTP only: the older full set without delegation_list.; `compute` (proposed): Only compute and env access tools, for compute-only use. Spends no Dot credits and no Codex credits.
- **profile_pool_member_key** (term profile pool; default `workspace`): `member`: Profiles signed in as distinct members of one workspace. What profile-pool create --same-workspace writes.; `workspace`: Profiles in distinct workspaces. Hand-written profile pool files. Default when absent.
- **desktop_auth_mode** (term ChatGPT Desktop auth mode; default `own_token`): `own_token`: The profile gateway uses its own token. Default. Remote Control off (CGR:377).; `signed_in`: ChatGPT Desktop's own ChatGPT sign-in is used.
- **model_provider_choice** (term model provider; default `status`): `bridge`: Model calls go to this profile's gateway. Spends the credits of the gateway's turn route (Dot credits by default).; `builtin`: The client's own model provider: OpenAI for Codex CLI and ChatGPT Desktop (your plan's Codex quota), Anthropic for Claude Code.; `status`: Show the current choice and change nothing.
- **client** (term bridge wiring; default `codex`): `codex`: Codex CLI and ChatGPT Desktop (config.toml in the profile home).; `claude-code`: Claude Code.; `claude-desktop`: Claude Desktop (install-mcp only).; `agents`: The shared ~/.agents/skills folder that several clients read (install-skill only).
- **usage_client** (term quota; default ``): `codex`: Rows from Codex CLI or ChatGPT Desktop.; `claude`: Rows from Claude Code.; `dot_bridge`: Rows from the bridge itself.; `unknown`: Rows with no client family.
- **file_access** (term file root; default `off`): `off`: No file callbacks.; `read`: Workers may read inside the file root.; `write`: Workers may read and write inside the file root (needs --allow-file-write).
- **slot_busy_cause** (term slot; default ``): `slot_held` (proposed): A bridge slot is held by another holder.; `lock_contention` (proposed): Another process holds the slot mutex.; `lease_check` (proposed): Existing lease rows must be rechecked first.; `configuration_has_draft` (proposed): Every verified configuration already names an upstream draft.; `stop_unverified` (proposed): A stop was not verified, so the slot stays held (R container_lock.py:200-203).
- **worker_subagents** (term subagent; default `client`): `client`: Collaboration subagents of a Dot worker run in the client agent.; `worker`: Collaboration subagents run inside the Dot worker.
- **effort** (term Dot worker; default `xhigh`): `low`; `medium`; `high`; `xhigh`; `max`; `ultra` (refused): Bridge limit: refused for Dot workers.; `persistent` (refused): Bridge limit: refused for Dot workers.
- **principal_kind** (term principal; default ``): `tok`: A token caller: tok:<digest>:<profile>.; `loopback-anon`: An unauthenticated loopback caller where allowed.; `profile_gateway` (proposed): The profile gateway itself. New values use snake case; tok and loopback-anon keep their existing spelling (RT-25).
- **address_family** (term gateway; default `auto`): `auto`: Race IPv6 and IPv4.; `4`: IPv4 only.; `6`: IPv6 only.; `system`: The system resolver order.
- **env_target** (term env access; default `lease`): `lease`: A lease (--lease HANDLE).; `worker`: A container Dot worker (--worker NAME|KEY|PREFIX).; `dot_cloud_computer`: The Dot cloud computer (--dot-cloud-computer).; `pc`: This profile's linked PC: status and info only (--pc).
<!-- /generated:glossary_enums -->

## 13. Decisions for the operator

<!-- generated:glossary_decisions -->
| Id | Question | Decision | Decided by | Renames affected |
| --- | --- | --- | --- | --- |
| D01 | Rename the eight agent_* MCP tools to worker_* (agent_capabilities to bridge_capabilities) and tool set agents to workers? | Approved. Old names dropped, no aliases. Ships in 0.2.0 (G02). | operator, 2026-12-19 | RN-0201, RN-0202, RN-0203 |
| D02 | Move the 14 top-level Dot commands, environment and runtime under dot? | Approved. Old names dropped, no aliases. Ships in 0.2.0 (G10). | operator, 2026-12-19 | RN-1001, RN-1002, RN-1003 |
| D03 | Product name for the desktop app that cg_profile launches. | ChatGPT Desktop. Banned: Codex Desktop, Codex app, Dot Desktop, bare Desktop. So ChatGPT Desktop auth mode, ChatGPT Desktop exec relay, ChatGPT Desktop agent. | operator, 2026-12-19 | RN-0107, RN-0710 |
| D04 | State migration for renamed state files, stored fields and saved cg_profile keys? | One-time migration on update and on first start, idempotent, with a backup; afterwards the old names are gone. No reader kept for old names. | session default, 2026-12-19 | RN-1501, RN-1502, RN-1503, RN-1504, RN-1505, RN-1506, RN-1507, RN-1508, RN-1509, RN-1510, RN-0411, RN-0504, RN-1203, RN-1606 |
| D05 | Capacity axis and guest-name payer segment (Q1, Q2)? | Lease class values draft, build_draft, fork, codex_cloud_task (planned), local_wsl (planned); no value says Dot. Guest names <cpus>v<ram>g<disk>d-<kind>-<UTC ms>, payer segment dropped. Each class states who pays at launch. Cleanup paths (down, reap, gc) still find old names; nothing else does. | operator, 2026-12-19 | RN-0803, RN-0908, RN-0913, RN-0915 |
| D06 | Lease handle env-<32 hex>, guest name, NAME.dbr SSH host alias: confirm the three names and one positional? | Confirmed. Every compute command takes all three through a positional named LEASE. | session default, 2026-12-19 | RN-0916, RN-1906 |
| D07 | Rename skill dot-bridge-cloud to dot-bridge-compute? | Yes. | session default, 2026-12-19 | RN-1701 |
| D08 | Alias merges: gateway --mode dots-only into room; cloud_env_offline into container_connecting; compute up --config and --config-name; cg_profile adopt into discover? | Merged: dots-only (R gateway.py:56), compute up --config/--config-name (D cli.py:526), cg_profile adopt (CGP:142). Not merged: cloud_env_offline is not a duplicate and is split per raise site. | session default, 2026-12-19 | RN-0304, RN-0406, RN-0603, RN-1605 |
| D09 | compute list keeps listing Dot workers, slots, configurations and gateways after leases. One command or two? | One command with an honest first sentence; nothing removed. | session default, 2026-12-19 | RN-0807 |
| D10 | Refused choices stay offered? | Yes: they stay offered and the help says why they are refused. | session default, 2026-12-19 | RN-0404 |
| D11 | Compute-only first class (tool set compute, MCP env parity, compute exec, admission split)? | Yes, and R1-R3 of COMPUTE-ONLY.md are required 0.2.0 work. | session default, 2026-12-19 | RN-1902, RN-1903, RN-1905, RN-1908 |
| D12 | Q3: may error codes split per raise site, even where that adds codes? | Yes. | session default, 2026-12-19 | RN-0301, RN-0303, RN-0304, RN-0305, RN-0306, RN-0307, RN-0308 |
| D13 | Q4: use builtin instead of use openai? | Yes: builtin replaces openai and covers each client's own provider. | session default, 2026-12-19 | RN-1106, RN-1601 |
| D14 | Timing of help fixes and renames? | Help-truth fixes for today's commands ship as a 0.1.x patch (G01), true per release line. Every rename ships in 0.2.0 with the compute-only work. | operator, 2026-12-19 | RN-0101, RN-0807 |
| D15 | Backward compatibility for old names? | No aliases, no legacy readers. Never remove a capability, fallback, route or redundant path; document each. State and saved keys migrate once. | operator, 2026-12-19 |  |
<!-- /generated:glossary_decisions -->

## 14. What changed from draft v1 (critique disposition)

| Critique item | Change in v2 |
| --- | --- |
| Accuracy A1 (guest agent uses Dot workers) | guest agent and PC agent definitions say so; section 3 diagram; COMPUTE-ONLY.md. |
| A2 (4 s was Tailscale SSH) | New term Tailscale SSH access; measured numbers attributed (BENCH:22, DESIGN:262). |
| A3 (reverse forward needs an SSH path that allows -R) | reverse forward, lease sshd and guest sshd terms; guest agent needs. |
| A4 (env_* MCP tools exist) | env access term; COMPUTE-ONLY.md path 1 includes MCP. |
| A5 (stock guest fails R4, R5 and guest_tls) | admission definition; core checks and tool checks are a proposal; R4 stays core. |
| A6 (container worker cannot reach a lease today) | container Dot worker phrase states the missing tailnet rule. |
| B1 (Dot worker is not always a fork) | Dot worker definition lists all strategies; worker_tool_create reserved. |
| B2 (podnet default by ruling only) | guest network term and dependency `podnet-default`. |
| B3 (tailnet route enabled in compute-dogfood, guest mode only) | SSH route term and enum per line. |
| B4 (guest node ephemeral by default) | guest node term; fallback F10. |
| B5 (two pool kinds) | profile pool term; enum `profile_pool_member_key`. |
| B6 (profile is not always a cg_profile entry) | profile term. |
| B7 (worker configuration per member; base fallback) | worker configuration and base configuration terms; F17. |
| B8 (build draft is a lease and holds the draft slot) | build draft and lease terms. |
| B9 (worker tools none can have file tools) | enum help for `none`. |
| B10 (source thread belongs to the Dot) | source thread and source seed policy terms. |
| B11 (env --pc is status and info only) | linked PC and the exec relay (now ChatGPT Desktop exec relay). |
| B12 (Dot runtime is separate) | Dot runtime term; `dot runtime` keeps its own commands. |
| B13 (small slips) | workspace (personal plan), container (no lifetime guarantee), principal value, file root on gateways. |
| C1-C5 (limits) | container fork slot scope per Windows user; container admission composite; profile gate and queue; draft slot service facts; bridge limits may be fixed. |
| E1-E7 (upstream words) | upstream literal table; `environment` retired with upstream exceptions; `managed` upstream literals; Prewarm maps to thread; `eligibility_restricted`; Codex credits defined as the Codex quota. |
| F1-F5 (error and field renames) | (v2) a busy code with a cause, split per raise site in v3; `lease_ended`; per-site split of `environment_unverified`; keep workspace_digest beside member_digest; ssh_target, capacity_source, relay_protocol surface. |
| G1-G3 (help rules) | refused choices stay offered and explained; shared args are templates with {choices}; numeric enum values exempt. |
| H1-H6 (checker) | lookbehinds accept space, hyphen and underscore; self-ban check over 4,299 registry strings; say ids must resolve; renames have ids and groups. |
| Consistency A1-A8 | `[phrases]` table; Dot worker variants as phrases; "lease handle"; compute lease term; env access term; `[settings]`; `--client`; one place per pattern. |
| Consistency B1-B10 | capacity axis (lease class only in v3); `environment` retired; missing terms added (MCP session, Windows user, core checks, PC, gateway host, remote host, MCP entry, quota, billing basis); Dot computer; project session; Codex Desktop name is decision D03; Codex credit scope "not measured". |
| Consistency C1-C11 | closed verb list only for new commands; error prefixes registered; MCP prefix and action lists; `cg_profile model-provider`; `DefaultProfileHome`; no `dot_worker_pool`; prerequisites generated from the registry; retired rows all in the registry; texts that wait for fix #5 carry `requires`; handle ruling is decision D06. |
| Consistency D1-D14 | token matching for identifiers; self-ban; registry_doc surface; upstream literals; JSON fields from declared shapes; narrower limit trigger; env var prefix only on bridge rows; review rules in diff mode; paragraph matching; rename ids; version-scoped bans (`until`); closed forms keys; enums own values; confusables as symmetric pairs. |
| Consistency E (inventory conflicts) | covered in CLI-HELP-AUDIT.md and RENAME-PLAN.md (`--force`, `--live`, `--target`, field families, batch turn number, route labels, owner flags). |
| Consistency F (pairs) | section 4.8-4.11 and the axes table in section 1. |
| Consistency G1-G12 | `quota_status`, `usage_report`, `model_list`, `analytics_report`; `forwarded-gateway plan`; `bridge_capabilities`; CLI and MCP scopes stated; "the user" in MCP text; honest `compute list`; `configuration add --count`; `eligibility_restricted`; per-parser choices; `use` help names the payer; server instructions per tool set; credits rule fed by `[commands]`. |
| Consistency H1-H6 | `[fallbacks]` (46 rows), migrations on every state and key rename, legacy recognizers kept as upstream literals, `[aliases]` with dispositions, refused choices kept, context-window ranges proven before sharing text. |

## 15. What changed in v3 (red team disposition)

Every finding RT-01..RT-30 of `r5/redteam-spec.md` was verified against code and applied; `CHANGES.md` has one row per
finding and per operator decision. In short: error codes split per raise site; `aeon_child` is not a credit marker;
one capacity axis, lease class, named by launch path, with who pays at launch per class; lease sentences say "no
model turn, no model tokens; container time not measured"; ChatGPT Desktop is the product name; `use builtin`;
`dot-worker` CLI family; positional LEASE; one-time migrations with no old-name readers; help findings carry
`requires`.

## 16. Verification

`python -I checks/validate.py terms.toml --docs .` on 2026-12-19 (full output in `CHECKER-SPEC.md` section 9):
143 terms, 40 phrases, 103 never-mix pairs, 34 retired words, 128 banned entries, 182 renames in 19 groups, 51
fallbacks, 20 aliases, 31 commands, 24 enums, 48 upstream literals, 15 decisions (all decided), 183 regexes, and 4,385
registry strings plus 115 proposed help texts (23 with `requires`) checked against every banned and retired pattern:
0 self-ban hits. `checks/test_validate.py`: 32 tests pass.
