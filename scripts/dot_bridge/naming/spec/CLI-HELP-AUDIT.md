# CLI help audit (dot_bridge released and compute lines, cg_profile)

Stage: naming round 6 (spec v3). Date: 2026-12-19. Read-only: help came from parser dumps (`cli._build_parser()` walk in
each line's venv, `python -I`) and MCP tool dumps (`doc_spec.listings()`), plus the cg_profile source. Nothing ran
that creates, starts, stops, updates or deletes anything.

Lines: **R** released 0.1.16 (main 06a48fa7), **D** compute-dogfood (a4c2219e), **A** c10a (39792de9; CLI unchanged
since the fb12fa83 dump), **C** cg_profile (released tree). Renames are allowed without aliases; nothing is removed.

## 1. How to read this audit

- Section 2 lists the registry facts every help text must carry: first sentences of commands that start turns or
  create resources, shared argument templates and one-stem settings. They are generated from `terms.toml`, so the
  code, the docs and this audit say the same words.
- Section 3 lists every help string judged inaccurate or misleading, with the exact current text, where it is, the
  proposed text in canonical terms, and why. `checks/validate.py` runs every proposed text through the registry's
  banned and retired patterns: all 115 pass. Each finding says which renames it needs (column Requires); a finding
  with none is a G01 text for the 0.1.x patch, true per release line (H04 for the released line, H62 for the compute
  line). `validate.py` fails when a text names a rename target without requiring it (RT-16).
- Section 4 lists CLI surface design problems (wrong noun, verb or flag shape, hidden capability) and the fix. Each
  fix renames or adds; none removes a capability.
- Section 5 counts options with no help. Appendix A is the mechanical scan: the registry applied to every help
  string and tool description of the three lines (150 distinct strings flagged).

Help rules applied (`NAMING-RULES.md` section 7): first sentence says what the command does to what; every cap names
its kind (bridge limit with its setting or "fixed", or service limit with a date); every command that can start a
turn or a container names the credits it spends; every resource it creates is named with where it is listed and what
removes it; refused choices stay offered and say why; defaults and kept fallbacks are named.

## 2. Registry facts help must carry

### 2.1 Proposed first sentences

<!-- generated:command_table -->
| Command (proposed) | Today | Spends | Creates | Removed by | MCP partner | Proposed first sentence |
| --- | --- | --- | --- | --- | --- | --- |
| worker_spawn | agent_spawn | route | fork, container | worker_close | worker_spawn | Start Dot workers (or Codex workers when allowed): one name with one prompt, or a batch of up to 4 assignments. Spends Dot credits by default; Codex credits only with turn_route=codex_worker and --allow-codex-credits. |
| worker_send | agent_send | route |  |  | worker_send | Send a follow-up or an answer to a named worker of this MCP session. Spends the credits of its turn route. |
| dot-worker list | workers list | none |  |  |  | List every Dot worker this profile tracks, across processes, with its strategy and billing basis. Dot workers only: for the named workers of one MCP session use worker_list. Spends no Dot credits and no Codex credits. |
| dot-worker probe | workers probe | dot |  |  |  | Probe one Dot worker with a short turn. Spends Dot credits. |
| delegation start | delegate | route |  |  | delegation_start | Start a one-shot delegation: a room turn or a Codex worker turn. It never uses a Dot worker. Spends Dot credits on the room; spends Codex credits on a Codex worker (needs --turn-route codex_worker --allow-codex-credits). |
| project run | project run | route |  | project archive | project_run | Run a turn in a persistent project session on the room or a Codex worker. Spends Dot credits on the room; spends Codex credits on a Codex worker (opt-in). |
| project fanout | project fanout | route |  | project archive | project_fanout | Run up to N project session turns in parallel on the room or Codex workers. Spends the credits of the turn route. |
| fleet run | fleet run | route |  | fleet stop |  | Start a named local Codex CLI session whose model provider is the profile gateway. Spends the credits of the gateway's turn route (Dot credits by default). |
| fleet send | fleet send | route |  |  |  | Send a message to a running fleet session. Spends the credits of the gateway's turn route. |
| serve | serve | route |  | process exit |  | Run a gateway in the foreground: a model API at /v1 (Responses, Chat Completions, Anthropic Messages) and an MCP endpoint at /mcp. Spends the credits of its turn route (Dot credits by default). |
| gateway start | gateway start | route |  | gateway stop |  | Start this profile's profile gateway on its fixed loopback port. Spends the credits of its turn route (Dot credits by default). |
| forwarded-gateway plan | remote-mcp | route |  | stop the printed processes |  | Print a plan that starts a fresh gateway, a forward relay and a reverse forward so a remote host can use this PC's gateway for models and tools. It does not touch the profile gateway. The printed command spends nothing itself; the gateway it starts spends the credits of its turn route (dot_worker, Dot credits, unless you change it). |
| env start | env start | none | no-turn fork, draft, container | env stop | env_start | Start a lease: a no-turn fork with a container (needs a source thread; holds the container fork slot), or a draft with --draft. Runs no model turn, so no model tokens; container time against a quota is not measured. compute list and env status show it; env stop removes it. |
| env exec | env exec | none |  |  | env_exec | Run one command in a lease, a container Dot worker or the Dot cloud computer through the exec channel. Runs no model turn. |
| compute up | compute up | none | draft, container, guest, guest node | compute down | compute_up | Create a compute lease: a draft on a compute configuration, with a guest inside by default (--plain for none), then verify its SSH routes and admission. Runs no model turn, so no model tokens; container time against a quota is not measured. compute list shows it; compute down removes it. |
| compute ssh | compute ssh | none |  |  | compute_exec | Open SSH to an admitted compute lease, or run the command after --. LEASE is the lease handle, the guest name or NAME.dbr. Refuses a lease that has not passed admission. |
| compute down | compute down | none |  |  | compute_down | Checkpoint a compute lease, then delete its draft, guest node and lease record, and verify they are gone. |
| compute list | compute ls | none |  |  | compute_list | List this profile's leases, then every other cloud resource and bridge record it can see: Dot workers, slots held, configurations and gateways, each with its removal command. |
| compute ls | compute ls | none |  |  |  | List this profile's leases and the other cloud resources and bridge records it can see. |
| configuration create | cloudenv create | none | configuration | none (persistent; this CLI never deletes configurations) |  | Create a configuration once and wait for a published revision. Configurations are persistent: this CLI never deletes them. |
| configuration offline | cloudenv offline | none | configuration | none (persistent) |  | Show the offline configuration (network disabled) that worker_spawn network=false uses, or create it once. |
| configuration add | cloudenv pool add | none | configuration | none (persistent) |  | Create N numbered worker configurations ('dot-bridge vm-pool N'), one more draft slot each. For a numbered compute configuration use configuration create --compute-configuration 'dot-bridge compute N'. Configurations are persistent: this CLI never deletes them. |
| configuration bake | cloudenv build | none | build draft | automatic after publish |  | Bake a snapshot of the current configuration revision in a build draft and publish it. Holds the configuration's draft slot while it runs. The bake sends no model turn; whether the build draft's thread runs one, and container time against a quota, are not measured. |
| tailnet join | tailnet join | none | worker node | tailnet leave |  | Give a container Dot worker a tagged worker node on your tailnet. tailnet leave or tailnet reap removes it. |
| doctor | doctor | dot |  |  |  | Check auth, profile isolation, bridge wiring, gateways, configuration readiness, slots and the network. With --live it also runs short Dot worker turns (spends Dot credits). |
| mcp-probe | mcp-probe | dot |  |  |  | Inspect a Streamable HTTP MCP server. With --spawn it runs and closes one real Dot worker (spends Dot credits). |
| acceptance | acceptance | dot |  |  |  | Test the real clients the way a user does. With --live it runs a few Dot worker turns and spends Dot credits. |
| claude | claude | route |  |  |  | Run Claude Code with this profile's gateway as its model provider. Spends the credits of the gateway's turn route (Dot credits by default). |
| acp | acp | route |  |  |  | Run the ACP stdio adapter on the room or a Codex worker. Spends Dot credits on the room; spends Codex credits on a Codex worker (opt-in). |
| dot send | send | dot |  |  | dot_send | Send a message to a Dot's room; the Dot answers there. Spends Dot credits. |
| use | use | none |  |  |  | Choose where a client's model calls go: bridge (this profile's gateway; Dot credits by default) or builtin (the client's own model provider: OpenAI for Codex CLI and ChatGPT Desktop, Anthropic for Claude Code). status shows the choice. --client names the client (codex by default, or claude-code). Restart the client to apply. |
<!-- /generated:command_table -->

### 2.2 Shared argument templates

`{choices}` is rendered per parser from that parser's real choices and the enum help, so a shared text never lists a
value the parser does not offer (critique G2).

<!-- generated:shared_args -->
| Argument | Enum | Help template | Note |
| --- | --- | --- | --- |
| --profile |  | cg_profile name or alias of the profile to act on. |  |
| --codex-home |  | Profile home (CODEX_HOME) to act on, for a profile with no cg_profile entry. Never falls back to another profile home. |  |
| --profiles-file |  | Path of the cg_profile profiles file (default ~/.cg_profiles.json). |  |
| --json |  | Print one JSON object on stdout. |  |
| --allow-codex-credits |  | Allow this call to spend Codex credits. Without it the bridge refuses Codex-credit turns. The bridge never falls back from Dot credits to Codex credits. |  |
| handle |  | Lease handle (env-<32 hex>), guest name, or SSH host alias NAME.dbr, as compute list shows them. | Today guest-up and ssh accept HANDLE.dbr and guest names but say so nowhere (IA H55). Accepting the same forms on every compute command is additive. |
| --ssh-route | ssh_route | SSH route to the lease: {choices}. auto tries portal first, then tailnet when a guest node exists. | Rendered per parser: compute up offers auto\|portal\|tailnet on compute-dogfood and auto\|portal on c10a; compute proxy offers portal\|rendezvous on c10a. tunnel is reserved and, when offered, its help says 'reserved: refused until built'. |
| --ssh-target | ssh_target | Which sshd to reach inside a guest-mode lease: {choices}. Default guest. |  |
| --turn-route | turn_route | Who answers the model turn: {choices}. | Rendered per parser. delegation start and project run offer room\|codex_worker; serve and gateway --default-turn-route offer dot_worker (default)\|room\|codex_worker; serve --force-turn-route also offers echo (tests); --fallback-turn-route offers none (default)\|room\|codex_worker, and codex_worker is always refused there (policy: Codex credits are never a fallback). |
| --worker-tools | worker_tools | Where a Dot worker's own tools run: {choices}. | Enum help for container must state today's lock truthfully: 'Bridge limit: one container fork at a time per workspace on this Windows user (per member after fix #5); the profile gate also applies.' |
| --context-window |  | Context window in tokens, or 'default'. Bridge limit: {minimum} through the largest catalog or configured maximum (872000 if neither is set), subject to the selected model's limit. Room turns validate this value but omit it from the request. | {minimum} is per parser: 32000 for gateway and project turns, 56000 for Dot worker turns (IA C53). The spec round proves each parser's accepted range before sharing the text; a range change is a behaviour change, not a rename. |
| --effort | effort | Reasoning effort, if the model offers it: {choices}. Bridge limit: the bridge refuses ultra and persistent for Dot workers. Room turns carry no effort. |  |
| --lease |  | Lease handle (env-<32 hex>) returned by env start or compute up. |  |
| --worker |  | A container Dot worker: its worker_spawn name, worker key, or a key-hash prefix from worker list. |  |
| --dry-run |  | Show what would change and change nothing. |  |
<!-- /generated:shared_args -->

### 2.3 One stem per setting

<!-- generated:settings -->
| Setting | Flag | Environment variable | cg_profile key | config key | JSON field | Default | Help |
| --- | --- | --- | --- | --- | --- | --- | --- |
| fork_creation_slots |  | DOT_BRIDGE_FORK_CREATION_SLOTS |  |  | fork_creation_slots | 2 (range 1-8) | Bridge limit: fork creations at once per profile, across processes. |
| worker_configuration | configuration select | DOT_BRIDGE_WORKER_CONFIGURATION |  |  | worker_configuration | the member's own 'dot-bridge cloud worker' | Configuration that container Dot workers, no-turn forks and env start --draft use. |
| worker_configuration_offline | configuration offline | DOT_BRIDGE_WORKER_CONFIGURATION_OFFLINE |  |  |  | the member's own offline configuration | Configuration with network disabled, used by worker_spawn network=false. |
| source_seed | --source-seed | DOT_BRIDGE_SOURCE_SEED |  |  | source_seed | auto | Source seed policy: how the bridge seeds a source thread when none is usable. |
| file_root | --file-root | DOT_BRIDGE_FILE_ROOT |  |  | file_root | none | Local folder that workers may read or write through file callbacks. |
| default_turn_route | --default-turn-route |  | gateway.defaultTurnRoute |  | default_turn_route | dot_worker | Turn route before client overrides. |
| fallback_turn_route | --fallback-turn-route |  | gateway.fallbackTurnRoute |  | fallback_turn_route | none | Turn route when the default one cannot answer: none or room. codex_worker is always refused (policy). |
| worker_tools | --worker-tools |  | gateway.workerTools |  | worker_tools | none | Where a Dot worker's own tools run. |
| spawn_effort | mcp --spawn-effort; install-mcp --spawn-effort | DOT_BRIDGE_SPAWN_EFFORT | spawnEffort |  | spawn_effort | xhigh | Default reasoning effort for workers started with worker_spawn. |
| supervise_effort |  | DOT_BRIDGE_SUPERVISE_EFFORT |  |  |  | medium | Fallback reasoning effort of supervised project sessions, for the lead and for each supervised project session, before medium. |
| supervise_lead_effort |  | DOT_BRIDGE_SUPERVISE_LEAD_EFFORT |  |  |  | DOT_BRIDGE_SUPERVISE_EFFORT | Reasoning effort of the supervising lead (project_supervise). Falls back to DOT_BRIDGE_SUPERVISE_EFFORT. |
| supervise_session_effort |  | DOT_BRIDGE_SUPERVISE_SESSION_EFFORT |  |  |  | DOT_BRIDGE_SUPERVISE_EFFORT | Reasoning effort of each supervised project session. Falls back to DOT_BRIDGE_SUPERVISE_EFFORT. |
| backend_api_url | --backend-api-url | DOT_BRIDGE_BACKEND_API_URL |  |  |  | the ChatGPT backend-api | Base URL of the ChatGPT backend-api. |
| asb_url | --asb-url | DOT_BRIDGE_ASB_URL |  |  |  | the ASB API | Base URL of the ASB API. |
| profiles_file | --profiles-file |  | -ProfilesFile |  |  | ~/.cg_profiles.json | Path of the cg_profile profiles file. |
| client | --client |  |  |  | client | codex | Client to wire: codex, claude-code, claude-desktop or agents (the shared ~/.agents/skills folder). |
| usage_client | analytics --usage-client |  |  |  | usage_client | all | Filter usage rows by advisory client family: codex, claude, dot_bridge or unknown. |
| bulk_ssh_route |  |  |  | [dot_bridge.compute] bulk_ssh_route |  | portal | SSH route for bulk transfers: portal or rendezvous (c10a). |
| tailnet_credential_file | --tailscale-credential-file | DOT_BRIDGE_TS_CREDENTIAL_FILE |  |  |  | none | Tailscale API access token or OAuth client file, kept on the PC. |
| rendezvous_url |  | DOT_BRIDGE_RENDEZVOUS_URL |  |  |  | set by the bridge for its child proxy | Set by the bridge for its own rendezvous child proxy from a DPAPI-protected record. Not an operator input. |
| rendezvous_token |  | DOT_BRIDGE_RENDEZVOUS_TOKEN |  |  |  | set by the bridge for its child proxy | Set by the bridge for its own rendezvous child proxy from a DPAPI-protected record. Carries the grant value, not a path. |
<!-- /generated:settings -->

## 3. Judged findings: current text and proposed text

<!-- generated:help_findings -->
#### top level

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| H01 | RDA | R cli.py:281 (program description) | Multi-profile bridge for ChatGPT Dots and isolated aeon_child subagents. | Bridge between your agents and ChatGPT Dots, per profile: Dot workers and room turns over MCP or a gateway (/v1 and /mcp), env access and compute leases with no model turn, and opt-in Codex workers. | Names an opt-in feature by upstream jargon as a headline; omits gateway, compute and env access. | G01 | IA H1 |
| H02 | RDA | R cli.py:367 (list) | List Dots on the active account. | List the Dots of the member this profile is signed in as. | Undefined 'account'. | G01 | IA H2 |
| H03 | RDA | R cli.py:474 (plugins) | List plugins installed for the account. | List the plugins installed for the member this profile is signed in as. | Undefined 'account'. | G01 | IA H3 |
| H05 | RDA | R cli.py:518 (models) | List unified Codex Cloud models (ASB + /wham/models context windows). | List the models Dot workers and Codex workers can use, with their context windows (from the ASB API and the model catalog). | Jargon; does not say these are the Dot worker models. | G01 | IA H5 |
| H06 | RDA | R cli.py:544 (quota) | Show unified Plane 2 + Plane 1 quota and hidden Dot signals. | Show the quota the service reports for this profile's sign-in: Codex credit limits from the ASB API and Dot credit signals from backend-api, with their limit windows. Its scope (member or workspace) is not measured. | Undefined term; scope is not measured (RT-19). | G01 | IA H6 |

#### compute

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| H04 | R | R cli.py:513 (compute; released subcommands: ls only, R cli.py:513-517) | Inspect compute owned by this profile. | List this profile's leases and the other cloud resources and bridge records it can see. | The released family only lists (RT-06); 'compute' alone reads as cloud capacity, and the listing shows more than compute leases. | G01 | IA H4 |
| H62 | DA | D cli.py:514 (compute) | Inspect compute owned by this profile. | Create, reach, inspect and remove compute leases: drafts with a guest by default. Runs no model turn, so no model tokens; container time against a quota is not measured. | On the compute line the family also creates and removes leases. Lease cost scoped to what was measured (RT-04). | G01 | IA H4 |
| H48 | DA | D cli.py:524 (compute up) | Allocate an owned draft and verify its SSH routes. | Create a compute lease: a draft on a compute configuration, with a guest inside by default (--plain for none), then verify its SSH routes and admission. Runs no model turn, so no model tokens; container time against a quota is not measured. compute list shows it; compute down removes it. | The default boots a guest; the help does not say so. | RN-0807 | IA H48 |
| H49 | D | D cli.py:534 (compute up --plain) | Use the existing container SSH mode. | Plain mode: no guest; SSH reaches the lease sshd in the container itself. | 'existing' is ambiguous. | G01 | IA H49 |
| H50 | DA | D cli.py:526 (compute up --config/--config-name) | Exact owned configuration name. | Compute configuration to use: 'dot-bridge compute' or 'dot-bridge compute N'. | Only compute configurations work; it hides the global --config. | G01 | IA H50 |
| H51 | D | D cli.py:532 (compute up --persistent-tailnet) | Enroll a persistent, single-use tagged UML node. | Give the guest a persistent tagged guest node, enrolled with a single-use key. Without it the guest node is ephemeral (when a tailnet credential is configured). | 'UML node'; 'single-use' describes the key. | G01 | IA H51 |
| H52 | D | D cli.py:518, 539; D compute_transport.py:3-5 (--route) | Preferred SSH route. (comment: The tailnet and exec-tunnel routes are reserved for a later increment) | SSH route to the lease: auto (portal first, then tailnet when a guest node exists), portal, tailnet (guest mode only). | Help offers tailnet while two code comments say it is refused. | G01 | IA H52 |
| H53 | D | D cli.py:542 (compute guest-up) | Manage the UML guest of an owned draft. | Start, stop, restart, kill, show or identify the guest of a compute lease (compute guest ACTION LEASE). | Named up but has six actions; guest_action has no help. | RN-0916 | IA H53 |
| H54 | D | D cli.py:553, 562 (compute ssh --host, compute proxy --host) | Connect to the certified container control plane.; Select the certified container listener. | SSH target inside a guest-mode lease: guest (default) or container (the lease sshd). | One switch, two descriptions; 'control plane'. | G01 | IA H54 |
| H55 | DA | D cli.py:544, 555, 563, 569, 589 (handle) | Compute lease handle.; The compute lease handle.; The compute lease handle, or HANDLE.dbr.; Exact handle from this profile's compute inventory. | LEASE: the lease handle (env-<32 hex>), the guest name, or the SSH host alias NAME.dbr, as compute list shows them. | The positional takes three forms; name it lease (decision D06, RT-22). | RN-0807, RN-0916 | IA H55 |
| H56 | D | D cli.py:975, 981, 994 (cloudenv create/update/verify --config-name) | Create and publish compute's own configuration ('dot-bridge compute'); never the shared one. | Compute configuration to create, update or verify: 'dot-bridge compute' or 'dot-bridge compute N'. The worker configuration is never touched. | The code also accepts 'dot-bridge compute N'. | G01 | IA H56 |
| H57 | D | D cli.py:984 (cloudenv update --guest-inbox) | Directory of pinned private UML inputs for the dedicated compute bake. | Folder with the eight pinned private inputs of the guest bake (setup.sh, kit.pin, resize2fs, debugfs, e2fsck, podnet, proxy-ca.pem, proxy-ca.sha256). | 'bake' undefined; the eight inputs are not named (FRIC:21). | G01 | IA H57 |
| H58 | DA | D cli.py:576 (compute ls) | List profile resources, reservations and their management commands. | List this profile's leases, then every other cloud resource and bridge record it can see: Dot workers, slots held, configurations and gateways, each with its removal command. | Slots are per workspace; the list includes non-compute rows. | G01 | IA H58 |
| H59 | DA | D cli.py:582 (compute checkpoint) | Copy verified workspace outputs to the profile. | Copy the lease's declared outputs under /workspace to a folder in the profile, verified by hash. | 'workspace' and 'the profile' are vague. | G01 | IA H59 |
| H60 | A | A cli.py:542, 555 (compute proxy --route, compute ssh-config --route) | (no help) | SSH route: portal (default) or rendezvous (opt-in bulk route through your rendezvous relay). | Missing help. | G01 | IA H60 |
| H61 | A | A cli.py:531 (compute up --route) | Preferred SSH route. | SSH route to verify at creation: auto or portal. The rendezvous SSH route is chosen later per command (compute ssh, attach, proxy, ssh-config). | Other commands offer rendezvous; the difference is not explained. | G01 | IA H61 |

#### env

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| H07 | RDA | R cli.py:727 (env) | Direct, agent-free access to a cloud environment: a managed worker's container (--worker) or the Dot's own workspace (--target dot-workspace). Every call is audited locally (env history). | Env access with no model turn: run commands and move files in a lease (--lease), a container Dot worker (--worker) or the Dot cloud computer (--dot-cloud-computer); status and info of a linked PC (--pc). Every call is audited locally (env history). | Omits leases from env start (compute-only path) and the pc target; 'agent-free', 'managed', 'workspace'. | RN-0801, RN-0802 | IA H7 |
| H08 | RDA | R env_access.py:2937; D env_access.py:3204 (env start) | Start managed compute without a model turn. | Start a lease: a no-turn fork with a container (needs a source thread; holds the container fork slot), or a draft with --draft. Runs no model turn, so no model tokens; container time against a quota is not measured. compute list and env status show it; env stop removes it. | 'managed' means three other things; no worker exists. | RN-0807 | IA H8 |
| H09 | RDA | R env_access.py:2941; D env_access.py:3208 (env start --draft) | Start a VM in the separate draft slot of a configuration you own. Stop it with env stop. | Start a draft instead of a no-turn fork: a container with no thread on your worker configuration (or a numbered worker configuration). Bridge limit: one draft per configuration (draft slot). Stop it with env stop. | It is a container, not a VM; does not say which configuration. | G01 | IA H9 |
| H10 | RDA | R env_access.py:2954 (env stop --worker) | Handle returned by env start. | Lease handle (env-<32 hex>) returned by env start or compute up. | Flag is named for a worker; the value is a lease handle (flag becomes --lease, RN-0801). | G01 | IA H10 |
| H11 | RDA | R cli.py:736 (env --worker) | An agent_spawn name, a worker key, or a key-hash prefix from `workers list`. | A container Dot worker: its worker_spawn name, worker key, or a key-hash prefix from worker list. For a lease, use --lease. | Omits leases, which the flag also accepts today; CLI and MCP disagree. | RN-0201, RN-0801 | IA H11 |
| H12 | RDA | R cli.py:742 (env --target) | ... pc: this account's connected PC, status and info only ... | --pc: this profile's linked PC, through the ChatGPT Desktop exec relay; status and info only (exec, read and write are refused there). | Undefined 'account'; env preflight --worker and --target have no help. | G01 | IA H12 |

#### workers

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| H13 | RDA | R cli.py:793 (workers) | Inspect and manage forked Dot workers (backend=dots, worker plane). | List, probe, clean up and close every Dot worker this profile tracks, across processes (Dot workers only). For the named workers of one MCP session, use worker_list. | Jargon; does not say how it relates to MCP names or leases. | RN-0201 | IA H13 |

#### tailnet

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| H14 | RDA | R cli.py:855 (tailnet ssh) | OpenSSH as agent to the worker's node (-- ARGS). | Open OpenSSH to the container Dot worker's worker node as the agent login (pass OpenSSH arguments after --). | 'as agent' reads as acting as an agent. | G01 | IA H14 |

#### configuration

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| H15 | RDA | R cli.py:866 (cloudenv) | The private Codex Cloud environment config managed workers fork onto (toolchains, a logged-out tailnet node, rootbox, skills; no secrets). Sources: scripts/dot_bridge/cloud_worker/. | Manage your configurations: the worker configuration container Dot workers and env start use, the offline configuration, numbered configurations and compute configurations. Configurations are persistent: this CLI never deletes them. | The family manages four kinds of configuration; the source path exists only in a checkout. | G01 | IA H15 |
| H16 | RDA | R cli.py:872 (cloudenv pool, pool add) | Persistent configurations cannot be deleted by this CLI. Use cloudenv select default to clear a selection. Use env stop for standalone compute. | Create N numbered worker configurations ('dot-bridge vm-pool N' today), one more draft slot each. Configurations are persistent: this CLI never deletes them; configuration select default clears a selection. | A warning, not a description; the count argument's dest is selection. | RN-0601 | IA H16 |
| H17 | RDA | R cli.py:904 (cloudenv update) | Draft the current sources and approve them. | Upload the current sources as a new configuration revision and publish it. | Verb 'draft' beside the noun draft. | G01 | IA H17 |
| H18 | RDA | R cli.py:919, 896 (cloudenv select, show) | Choose the config workers fork onto.; Local spec, live config and the worker resolution. | Choose the worker configuration: a configuration name, an asenvcfg_ id, base (the base configuration) or default (clear the choice).; Show the local sources, the published configuration revision and how the worker configuration resolves (including a base configuration fallback). | Drafts also use the selected configuration; base is undocumented. | G01 | IA H18 |

#### gateway

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| H19 | RDA | R cli.py:1101 (gateway) | Manage a pinned loopback provider for cg_profile. | Start, stop, configure and inspect this profile's profile gateway on its fixed loopback port. | It manages the profile gateway; 'provider' collides with model provider. | G01 | IA H19 |
| H20 | RDA | R gateway.py:2081 (gateway --fallback) | none (default) or room. | Turn route when the default one cannot answer: none (default) or room (spends Dot credits). codex_worker is always refused: Codex credits are never a fallback. | subagent is offered and always refused, with no word about it. | RN-0402 | IA H20 |
| H21 | RDA | R gateway.py:2068-2071 (gateway --mode) | Plane before client overrides (saved mode, otherwise worker, Dot credits). ... | Turn route before client overrides: dot_worker (default; Dot credits), room (Dot credits) or codex_worker (Codex credits; needs --allow-codex-credits). | dots-only is an undocumented duplicate of room; calls the turn route a plane. | RN-0402 | IA H21 |
| H22 | RDA | R gateway.py:2111-2121 (gateway configure cross-references) | serve --worker-strategy.; serve --worker-max.; serve --worker-environment.; serve --expose-cloud-models. | Worker strategies to try, in order (default fork, fork_full). Same values as serve --worker-strategy.; Bridge limit: Dot worker turns running at once in this gateway (default 16). Same as serve --worker-max.; Where a Dot worker's own tools run: none or container. pc_readonly is offered only on serve today.; Also list <slug>-cloud models in /v1/codex/models: the same model run as a container Dot worker (Dot credits). Same as serve --expose-cloud-models. | Cross-references alone are not help. The cloud models are container model aliases on Dot credits, not Codex Cloud (RT-05). | G01 | IA H22 |
| H23 | RDA | R gateway.py:2052-2053, 2088-2089 (gateway options) | (no help) action, registration, --max-body-mib, --rate-limit-per-minute, --default-model, --default-effort, --default-context-window, --usage-passthrough | action: start, stop, status, configure, autostart.; --max-body-mib: Bridge limit: largest request body in MiB (default 64, range 1-256).; --rate-limit-per-minute: Bridge limit: requests per minute per principal (default 600).; --default-model: Model used when the client names none.; --default-effort: Reasoning effort used when the client names none.; --default-context-window: Context window used when the client names none.; --usage-passthrough: Pass signed-in ChatGPT Desktop API calls through the profile gateway (experimental; off by default). | Missing help on a primary command. | G01 | IA H23 |

#### profile pool

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| H24 | RDA | R cli.py:1105; R gateway.py:2078; R cli.py:1187 | Manage consented Dot gateway pools.; Configure a consented worker pool for the next gateway start.; Use this consented Dot account pool for worker generation. | Create, list and remove profile pools: consented sets of profiles one gateway may use to create Dot workers.; Profile pool this profile gateway uses from its next start.; Profile pool this gateway may use to create Dot workers. | Three names for one object; members are not accounts. | G01 | IA H24 |

#### serve

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| H25 | RDA | R cli.py:1172 (serve) | Run the opt-in Streamable-HTTP /mcp and OpenAI-compat gateway. | Run a gateway in the foreground: a model API at /v1 (Responses, Chat Completions, Anthropic Messages) and an MCP endpoint at /mcp. Spends the credits of its turn route (Dot credits by default). | Omits /v1/messages and the model provider role; --host and --port have no help. | G01 | IA H25 |
| H26 | RDA | R cli.py:1326-1327 (serve --worker-environment) | ... managed: the worker's own tools in a private Linux container. Profiles share one managed fork per account. ... | container: the Dot worker's own fork's container. Bridge limit: one container fork at a time per workspace on this Windows user; the profile gate also applies. | Local lock stated as a fact about forks and accounts. | G01 | IA H26 |

#### probe

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| H27 | RDA | R cli.py:356 (mcp-probe --spawn) | Run and close one real worker (spends credits). | Run and close one real Dot worker. Spends Dot credits. | Does not say which credits; --url and --token-file have no help. | G01 | IA H27 |

#### forwarded gateway

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| H28 | RDA | R cli.py:359 (remote-mcp target, default tailnet-host) | SSH destination [user@]host. | SSH target of the remote host, [user@]name. Required: there is no default. | The default is a placeholder; the command also wires a model provider. | G01 | IA H28 |

#### delegation

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| H29 | RDA | R cli.py:646-647 (delegate --name, --queue-timeout) | Optional one-shot worker label.; Maximum seconds to wait for a worker slot. | Optional delegation label.; Maximum seconds a delegation waits in the delegation queue before it starts. | Room delegation runs no worker. | G01 | IA H29 |
| H30 | RDA | R cli.py:644 (delegate --no-wait) | Requires --mode subagent --allow-codex-credits. For Dot workers use agent_spawn. | Return at once. Needs --turn-route codex_worker --allow-codex-credits. Delegations never use Dot workers; for a Dot worker use worker_spawn over MCP. | Implies room delegation is a Dot worker. | RN-0201, RN-0402, RN-0407 | IA H30 |

#### fleet

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| H31 | RDA | R fleet.py:66 (fleet run/send --account) | Provider profile or absolute Codex home. Keep the session home. | Profile whose profile gateway the fleet session uses: a cg_profile name or an absolute profile home. Keep it for the life of the fleet session. | The value is a profile or profile home, not an account. | G01 | IA H31 |
| H32 | RDA | R fleet.py:56 (fleet --force) | Try the first request despite this account's recorded Dot limit. | Try the first request even though the bridge has recorded a Dot worker limit for this member. | The record is per member. | G01 | IA H32 |
| H33 | RDA | R fleet.py:68 (fleet --effort) | Use a worker effort offered by the model. Default xhigh, inherited on send. | Reasoning effort, if the model offers it. Default xhigh; fleet send reuses it. | Fleet sessions are local Codex CLI sessions. | G01 | IA H33 |

#### doctor

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| H34 | RDA | R cli.py:675 (doctor) | Check auth, profile isolation, MCP config, and codex availability. | Check auth, profile isolation, bridge wiring, gateways, configuration readiness, slots and the network. With --live it also runs short Dot worker turns (spends Dot credits). | Doctor checks far more. | G01 | IA H34 |

#### install

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| H35 | RDA | R cli.py:338 (post-install --yes) | Accept private Codex CLI installation or cleanup and an offered cloud worker update (80 to 140 seconds). | Accept the private Codex CLI install or cleanup, and an offered worker configuration update (80 to 140 seconds). | It updates a configuration, not a worker. | RN-0601 | IA H35 |
| H36 | RDA | R cli.py:957 (setup-profile) | Reconcile one cg_profile home and prepare its account in the background. | Reconcile one profile home (MCP entry, skills, instruction block, model provider) and prepare its worker configuration and source thread in the background. | 'prepare its account' is undefined. | G01 | IA H36 |
| H43 | RDA | R cli.py:946 (install-mcp --default-effort) | Default reasoning effort for delegated workers. | Default reasoning effort for workers started with worker_spawn. | One stem for setting spawn_effort (RT-07). | RN-0201 | IA H43 |
| H47 | RDA | R cli.py:1081 (install-skill --target) | (no help) | Client to install skills for: codex, claude-code, or agents (the shared ~/.agents/skills folder several clients read). | agents means a folder, not agent tools. | G01 | IA H47 |

#### project

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| H37 | RDA | R cli.py:590, 1169 (project run, acp --context-window) | Context window override (at least 32000 or 'default' to opt out of dynamic max). | Context window in tokens, or 'default'. Bridge limit: at least 32000 for this command; at most the model's maximum (872000 when the model maximum is unknown). Room turns use the room's own context window and ignore this. | Room turns ignore it; ranges differ by command. | G01 | IA H37 |
| H38 | RDA | R cli.py:586 (project run --effort) | Reasoning effort (low, medium, high, xhigh, max, ultra, persistent). | Reasoning effort, if the model offers it: low, medium, high, xhigh, max, ultra, persistent. Bridge limit: the bridge refuses ultra and persistent for Dot workers. Room turns carry no effort. | Hard-coded list; the bridge refuses two values for Dot workers. | G01 | IA H38 |

#### Dot commands

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| H39 | RDA | R cli.py:409; R mcp_stdio.py:1933 (threads, dot_start_thread) | List threads for a Dot or start a new Dot thread.; Start a new Codex thread attached to a Dot. | List a Dot's threads, or start a new thread owned by the Dot.; Start a new thread owned by a Dot. | Same operation, two names. | G01 | IA H39 |
| H40 | RDA | R cli.py:416, 422, 457 (computers, computer, environment) | List or act on computers linked to a Dot.; Opt in to headless Local Work on a Linux host.; Inspect or act on a Dot environment. | List a Dot's computers (linked PCs, the Dot cloud computer, Local Work hosts) or act on one.; Serve Local Work from this Linux computer for a Dot, with no desktop app (local-work serve).; Show, wake or recreate the Dot cloud computer (dot cloud-computer). | Near-duplicate names; 'environment' collides with env and cloudenv. | RN-1004 | IA H40 |

#### recorder

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| H41 | RDA | R cli.py:1393, 1455 (exec, exec agents) | Plane 3 codex exec-server recorder, policy proxy, wrapper, and process control.; Summarize Plane 3 recorded agent threads. | Exec recorder: record, proxy, wrap and control Codex CLI exec-server threads.; Summarize the recorded threads. | Plane jargon; 'agent threads'. | G01 | IA H41 |

#### model provider

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| H42 | RDA | R cli.py:1033 (use) | Choose dots or codex for Codex. Restart the app to apply. ... | Choose where a client's model calls go: bridge (this profile's gateway; Dot credits by default) or builtin (the client's own model provider: OpenAI for Codex CLI and ChatGPT Desktop, Anthropic for Claude Code). status shows the choice. --client names the client (codex by default, or claude-code). Restart the client to apply. | Choices name a credit pool and a client; Claude Code's own provider is not OpenAI (RT-13, decision Q4). | G01 | IA H42 |

#### mcp

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| H44 | RDA | R cli.py:1127-1131 (mcp --max-wait-seconds) | Accept 1 to 120 seconds. Effective cap is at most 30 seconds. | Longest worker_wait in seconds. Accepts 1 to 120; values above 30 are capped. Bridge limit: 30 seconds per wait (fixed). | Accepts values it then ignores; --tool-set and --max-result-chars have no help. | RN-0201 | IA H44 |
| H45 | RDA | R cli.py:1133 (mcp --allow-workspace-write) | Permit agents to request workspace edits. | Let workers write inside the file root (file_access=write). | 'workspace' is the file root; 'agents' are workers. | G01 | IA H45 |

#### analytics

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| H46 | RDA | R cli.py:555 (analytics --group-by) | (no help) | Group rows by one key (a different choice set from --by): see the choices. The member group holds member digests; profile pool rows hold profile pool ids. | Duplicates --by with different choices; its account group mixes two things. | G01 | IA H46 |

#### MCP

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| P01 | RDA | R agent_spec.py:344-346 (agent_spawn) | Start name+prompt or assignments (<first assignment>-batch). Dot credits. 4 assignments per spawn, 8 running, 2 forking (fork_capacity). Lost reply? Reuse request_key. | Start Dot workers (or Codex workers when allowed): one name with one prompt, or a batch. Spends Dot credits by default. Bridge limits: 4 assignments per spawn; 8 running workers per MCP session; 2 fork creations at once per profile. Lost reply? Reuse request_key. | Says Dot credits only; scopes of the limits are missing. | G01 | IA H62 |
| P02 | RDA | R agent_spec.py:55 (timeout_s) | admission seconds | Seconds of model time allowed after the worker starts. Waiting in the profile queue is bounded by queue_timeout_s. | It limits model time after admission. | G01 | IA H63 |
| P03 | RDA | R mcp_stdio.py:384, 390 (workspace) | Server workspace disabled.; Codex --allowed-file-root. | File access for this worker inside the server's file root: off, read or write. | Not the container's /workspace or the ChatGPT workspace. | G01 | IA H64 |
| P04 | RDA | R mcp_stdio.py:2558 (env_start) | Start managed compute without a model turn. Use worker on direct calls and env_stop. | Start a lease (a no-turn fork, or a draft with draft=true) with no model turn, so no model tokens; container time against a quota is not measured. Pass the returned lease to the other env_* tools and to env_stop. | The result field worker holds a lease handle. | G01 | IA H65 |
| P05 | RDA | R mcp_stdio.py:2311, 2576 (worker field) | An env_start handle, managed agent name, worker key or key-hash prefix. | lease: a lease handle from env_start. worker: a container Dot worker's name, worker key or key-hash prefix. | One field for leases and workers. | G01 | IA H66 |
| P06 | RDA | R mcp_stdio.py:2298 (dot_delegate_list) | List recent one-shot background jobs in this profile. | List this profile's recent delegations. | Calls delegations jobs; the CLI calls them workers. | G01 | IA H67 |
| P07 | RDA | R mcp_stdio.py:2234 (dot_quota) | Inspect unified Plane 2 rate limits, credits, and observed Plane 1 hidden Dot quota signals. | Show the quota the service reports for this profile's sign-in: Codex credit limits from the ASB API and Dot credit signals from backend-api. Its scope (member or workspace) is not measured. | Scope is not measured (RT-19). | G01 | IA H68 |
| P08 | RDA | R mcp_stdio.py:1954 (dot_computer_action) | Connect, replace, or disconnect a computer environment on a Dot. | Connect, replace or disconnect one of a Dot's computers. | 'computer environment' mixes two nouns. | G01 | IA H69 |
| P09 | RDA | R mcp_stdio.py:1674 (dot_supervise) | ... 1-4 explicit worker project IDs ... Workers write only to isolated scratch workspaces. ... | Supervise 1 to 4 project sessions by project id. Each writes only to its own scratch folder. | 'worker' means a project session; 'workspace' a scratch folder. | G01 | IA H70 |
| P10 | RDA | R agent_spec.py:586-597 (server instructions) | For Dot delegation only. ... agent_list: 8 running workers max. 2 forks/profile across processes. | For Dot workers, and Codex workers when this server allows Codex credits. Dot credits are the default. Bridge limits: 4 assignments per worker_spawn; 8 running workers per MCP session; 2 fork creations at once per profile across processes. | 8 is per MCP session at spawn time, not an agent_list limit; scopes missing. | RN-0201 | IA H71 |
| P11 | RDA | R agent_spec.py:214 (cloud_env_expired) | The lease is unavailable or has ended. Check env status in the original session. Start a new environment for fresh compute. | The lease has ended or is not yours (code lease_ended). Check env status from the owner process. Start a new lease with env start or compute up. | Also returned by agent tools; 'environment'. | RN-0305 | IA H72 |
| P12 | RDA | R agent_spec.py:172 (forbidden) | Access denied. Check permissions and workspace sharing. | Access denied by the service. Check that this member may use the Dot, project or file named in the call. | 'workspace' ambiguous. | G01 | IA H73 |
| P13 | RDA | R env_access.py:1324 (worker_unavailable from env start) | No Orbit source. Try --draft. | No usable source thread for a no-turn fork (code source_thread_missing). Try env start --draft. | Codename; raised with no worker involved. | RN-0310 | IA H74 |

#### README

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| W01 | RDA | R README:10 | `dot_bridge` connects Codex, Claude Code and OpenAI-compatible clients to Dot workers through a local gateway or MCP server. | dot_bridge connects Codex CLI, ChatGPT Desktop, Claude Code and OpenAI-compatible clients to Dots: Dot workers and room turns through a gateway or an MCP server, plus env access and compute leases that run no model turn. | Omits room turns, compute and env access. | G01 | IA H75 |
| W02 | RDA | R README:56 | Plane 1 is the Dot room API. Plane 2 is the ASB gRPC protocol (`worker` and `subagent`). Plane 3 is the exec recorder. | backend-api serves Dots, rooms and threads. The ASB API creates forks, drafts and containers. The exec recorder records Codex CLI exec-server threads. | Plane numbers cut across turn route names. | G01 | IA H76 |
| W03 | RDA | R README:1086; R cloud_env.py:12; R recipes.py:302 | The bridge reserves one managed fork slot per account. All its profiles share it. | Bridge limit: one container fork at a time per workspace, among the profiles of one Windows user on this PC. Measured 2026-12-19: the service ran 2 forks per member and 4 at once. | A bridge lock stated as a service fact. | G01 | IA H77 |
| W04 | RDA | R README:1193-1236; R reference.py:297-340 | Check `docker info` inside the guest.; Export workspace results before releasing the guest. | Check `docker info` inside the container.; Export results from /workspace before you stop the lease. | On the released line 'guest' meant the container; on the compute line it is the UML guest. | G01 | IA H78 |
| W05 | RDA | R README:5290, 5292 | Export results before you stop the worker.; Run `dot_bridge env start --json` and use the returned worker handle. | Export results before you stop the lease.; Run `dot_bridge env start --json` and use the returned lease handle. | env start creates no worker. | G01 | IA H79 |
| W06 | RDA | R README:5294 | The default verifies a managed Orbit fork without submitting a model turn. | The default starts a no-turn fork with a container and runs no model turn. | Codename; 'managed'. | G01 | IA H80 |
| W07 | RDA | R README:5317 | Use --draft for a temporary VM without approval or a snapshot. | Use --draft for a draft: a container with no thread, on your worker configuration. | A draft is a container. | G01 | IA H81 |
| W08 | RDA | R README:1090, 5341, 5343 | Stop its machines before removal.; Draft configurations are named dot-bridge vm-pool N. | Stop its leases before removal.; Numbered worker configurations are named 'dot-bridge vm-pool N'; each adds one draft slot. | Containers are not machines; numbered configurations are not draft configurations. | G01 | IA H82 |
| W09 | D | D README:5403 | Start a UML draft with `dot_bridge compute up --ttl 2h --json`. Use `--plain` for the container SSH daemon. | Start a compute lease with a guest with `dot_bridge compute up --ttl 2h --json`. Use `--plain` for plain mode (SSH into the container, no guest). | Introduces a third draft kind. | G01 | IA H83 |
| W10 | A | A README:5400, 5405, 5414 | select the resumable Worker; mint a Worker lease; Retirement revokes the Worker lease | select the rendezvous relay deployment; mint a rendezvous grant; retiring the lease revokes its rendezvous grant | Capital-W Worker and Worker lease collide with Dot worker and lease. | G01 | IA H84 |

#### cg_profile

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| C01 | C | CGP:3 (synopsis); CGR:10 | Run the ChatGPT/Codex desktop app as several isolated profiles, one per account. | Run ChatGPT Desktop as several isolated profiles, one per sign-in. Several profiles can sign in as different members of one workspace. | A profile is one sign-in; a workspace can have several. | G01 | IB 6 #1 |
| C02 | C | CGP:152 (show) | Show folders and account status | Show the profile's folders, signed-in email, plan and plan expiry | Vague 'account status'. | G01 | IB 6 #2 |
| C03 | C | CGP:161 (status) | List matching processes | List running instances with their profile gateway and model provider | It also calls gateway status per instance. | G01 | IB 6 #3 |
| C04 | C | CGP:160 (stop) | Close a running instance | Close a running instance and stop its profile gateway (other clients using that gateway lose it) | It also stops the profile gateway. | G01 | IB 6 #4 |
| C05 | C | CGP:159 (launch) | Start the selected desktop instance | Start the profile's instance: run setup if due, start its profile gateway, then the app | It also runs setup and starts the gateway. | G01 | IB 6 #5 |
| C06 | C | CGP:162 (doctor) | Inspect isolation, wiring and installed instructions | Check isolation, bridge wiring, skills and the instruction block, profile gateway health, model provider, sign-in and plan expiry | It checks more; 'instructions' means skills and the instruction block. | G01 | IB 6 #6 |
| C07 | C | CGP:165 (backup) | Save a registry snapshot | Save a profiles file backup | 'registry' reads as the Windows Registry. | G01 | IB 6 #7 |
| C08 | C | CGP:166 (restore) | List backups or restore a snapshot | List profiles file backups, or restore one | A file backup, not a snapshot. | G01 | IB 6 #8 |
| C09 | C | CGP:142 (discover alias adopt) | 'adopt' = 'discover' | discover: Find existing profile folders (adopt is the same command) | adopt means taking over workers or leases in dot_bridge. | G01 | IB 6 #9 |
| C10 | C | CGP:170 (install) | Install launchers and refresh selected homes | Install launchers and point each selected profile home's MCP entry and model provider at this installation | 'homes' undefined; it rewires every selected profile home. | G01 | IB 6 #10 |
| C11 | C | CGP:172 (backend) | Inspect or switch the provider | Show or switch ChatGPT Desktop's model provider: bridge (profile gateway; Dot credits by default) or builtin (its own OpenAI model provider; your plan's Codex quota). A switch can restart the app | It switches who pays; 'backend' and 'provider' are both overloaded. | G01 | IB 6 #11 |
| C12 | C | CGP:172, 3764-3777 (-OwnToken) | [-SignedIn \| -OwnToken] | [-OwnToken (default) \| -SignedIn] | -OwnToken is the default; help does not say so. | G01 | IB 6 #12 |
| C13 | C | CGP:4229 | dots: own-token authentication, passthrough off, Max entries on. | bridge: the profile gateway with its own token (ChatGPT Desktop auth mode own_token), usage passthrough off, max model entries on. | Jargon. | G01 | IB 6 #13 |
| C14 | C | CGP:4230 | -SignedIn uses ChatGPT auth. Also set gateway.usagePassthrough to true for the optional signed-in usage relay. | -SignedIn uses the app's own ChatGPT sign-in (ChatGPT Desktop auth mode signed_in). Keep usage passthrough off unless you are testing: it can block Send. | Contradicts CGR:378. | G01 | IB 6 #14 |
| C15 | C | CGP:4231 | backend codex selects Codex credits. A switch can restart the running app. | builtin sends the app's own chat turns to its own OpenAI model provider (Codex credits). MCP tools that setup installed still spend Dot credits by default. A switch can restart the running app. | Only the app's chat turns change. | G01 | IB 6 #15 |
| C16 | C | CGP:173 (setup) | Refresh the bridge without launching the app | Update this profile's bridge wiring and profile gateway settings without starting the app or its gateway | It does not update dot_bridge. | G01 | IB 6 #16 |
| C17 | C | CGP:2594 | Dot workers cannot use this delegateEffort. | Dot workers cannot use this spawnEffort. | The key is the Dot worker effort (RN-1203). | RN-1203 | IB 6 #17 |
| C18 | C | CGP:2650, 2638 | MCP only, backend unchanged (...); the unused managed gateway for this MCP-only profile | MCP entry only, model provider unchanged (...); the unused profile gateway of this profile without a gateway | 'MCP-only profile' undefined. | G01 | IB 6 #18 |
| C19 | C | CGP:2488 (comment) | the plane, its fallback, the port and its health | the default turn route, its fallback turn route, the port and its health | The value printed is the gateway mode. | G01 | IB 6 #19 |
| C20 | C | CGP:222 (comment) | The worker-plane choices of dot_bridge serve | The worker strategies of dot_bridge serve | These are worker strategies. | G01 | IB 6 #20 |
| C21 | C | CGP:3703-3704 (doctor warning) | profiles ... decode to the same chatgpt_account_id (shared workspace, different users). | profiles ... sign in as different members of one workspace (supported; they share the bridge's container fork slot until fix #5). | Frames a supported setup as a problem; warn only when two profiles are the same member. | G01 | IB 6 #21 |
| C22 | C | CGP:2586, 3769, 4109 | The alternate registry must include default to manage the stock home. | The other profiles file must include the default profile to manage the default profile home. | 'alternate registry' and 'stock home' are not in help. | G01 | IB 6 #22 |
| C23 | C | CGR:123; CGP:1879 | launch NAME -Restart -Force: stop a running instance and its `codex.exe` workers | launch NAME -Restart -Force: stop a running instance and its ChatGPT Desktop app-server processes | These are app-server processes, not Dot workers. | G01 | IB 6 #23 |
| C24 | C | CGP:913 (validation) | `.fallback`: must be none or room | gateway.fallbackTurnRoute: none or room. codex_worker is refused: Codex credits are never a fallback. | Disagrees with gateway --fallback, which lists a refused value. | RN-0402, RN-0411 | IB 6 #24 |
| C25 | C | CGP:225; CGR:333 (workerEnvironment) | none, managed | gateway.workerTools: none or container; pc_readonly (offered on serve today; to be added here, RN-1901). | pc_readonly exists in serve; keep it and document it on every surface. | RN-0504 | IB 6 #25 |
| C26 | C | CGP:214-215, 901; CGR:311 | dots-only (deprecated name of room) | room (the old duplicate value is migrated to room once; decision D08) | 'dots' elsewhere means Dot credits, Dot worker or room. | RN-1606 | IB 6 #26 |

#### skills

| Id | Lines | Where | Current text (exact) | Proposed text | Why | Requires (G01 = 0.1.x patch) | Ref |
| --- | --- | --- | --- | --- | --- | --- | --- |
| K01 | R | SK-DB:3, SK-CL:3 (skill descriptions); capabilities INDEX (R capabilities.py:13-21) | named MCP workers; Manage cloud workers and snapshots. ... check slot lifetime.; Choose dot-bridge-cloud for containers. ... Workers use their own shell. | Dot workers; Manage leases, configurations, snapshots and container Dot workers. ... check lease lifetime.; Choose dot-bridge-compute for leases, configurations and the tailnet. ... Dot workers use their own shell. | Two more names for Dot workers; a slot has no lifetime. | RN-1701 | IB 7 |
| K02 | R | SK-DB:344, SK-DB:391, SK-CL:46-47, SK-RM:429 | Profiles on the account share these slots | Bridge limit: the profiles of one Windows user share these slots, per workspace (per member after fix #5). Measured 2026-12-19: the service ran 2 forks per member and 4 at once. | A local lock stated as a platform fact (disproved 2026-12-16 and 2026-12-19). | G01 | IB 4 |
| K03 | R | SK-CL:49 | Each profile allows 8 live managed jobs and 64 MiB of input. | Bridge limits: 8 running workers per MCP session and 64 MiB of input per request (gateway --max-body-mib). | Bridge admission limits phrased like a service quota. | G01 | IB 4 |
| K04 | R | SK-CL:148 | CLI stop cannot stop a running MCP lease. Use a new managed worker after release. | env stop from the CLI cannot stop a lease another MCP session still owns; stop it from that MCP session, or adopt it with env_start adopt_lease after its owner process exits. | Hidden constraint; 'managed worker'. | G01 | IB 9 |
<!-- /generated:help_findings -->

## 4. CLI surface design problems and fixes

| Id | Problem | Where | Fix (rename or add; nothing removed) | Registry |
| --- | --- | --- | --- | --- |
| S01 | One flag, three meanings: `--worker` holds a lease handle, a worker name, a key or a prefix. | R cli.py:736; R env_access.py:2954 | `--lease HANDLE` for leases; `--worker` only for a container Dot worker; `--dot-cloud-computer` and `--pc` replace `--target`; the four are one mutually exclusive group. | RN-0801, RN-0802 |
| S02 | `--target` means an env target, an install client, a skill client and an SSH destination. | R cli.py:742, 925, 1081, 359 | `--dot-cloud-computer`/`--pc` (env); `--client` (install-skill, install-mcp); positional `ssh_target` (forwarded-gateway plan). | RN-0802, RN-1107, RN-1104 |
| S03 | `--host` means a bind address (serve) and an SSH target switch (compute ssh, compute proxy). | R cli.py:1198; D cli.py:553, 562 | `serve --bind`; `compute ssh|proxy --ssh-target guest|container`. | RN-1108, RN-0904 |
| S04 | `compute up --config` hides the global `--config` path option (`conflict_handler="resolve"`). | D cli.py:519-526 | Global `--profiles-file`; `compute up --compute-configuration`. The two old spellings are one argument (D cli.py:526) and merge (D08 decided). | RN-0701, RN-0603 |
| S05 | `--force` means "probe despite a recorded Dot worker limit" on five commands and "overwrite" on five others. | doctor, workers, mcp-probe, fleet run/send; env pull/read, install-skill, post-install, update | `--ignore-recorded-limit` for the probe meaning; `--force` stays for overwrite. | RN-0707 |
| S06 | `--live` means short Dot worker turns (doctor), a port check (status), a node ping (tailnet status) and real turns (acceptance). | help dump | Keep the flag; each help names what goes live and, where turns run, "spends Dot credits". | H34, [commands] |
| S07 | `--refresh` (list: cache bypass; workers list: rescan) and `--offline` (usage: no network; compute ls: local records only) differ per command. | help dump | Keep; each help says what is skipped or refreshed (texts already do; keep them). | none |
| S08 | `compute ls` lists Dot workers, slots, configurations and gateways too, under a compute name. | D cli.py:576; R owned_compute.py:121-361 | `compute list` with an honest first sentence; every section kept (D09). | RN-0901, H58 |
| S09 | `compute guest-up ACTION` is a verb-noun with six actions. | D cli.py:542 | `compute guest up|stop|restart|kill|status|ident LEASE`. | RN-0902 |
| S10 | `remote-mcp` shows a placeholder default `tailnet-host`, says MCP although it also wires a model provider, and pins turn route worker and one model. | R cli.py:359; R remote_mcp.py:507-509 | `forwarded-gateway plan TARGET` (required); add `--turn-route` and `--model` options to the plan (additive). | RN-1104, F39 |
| S11 | `gateway --fallback` offers `subagent`, which is always refused, with no word about it. | R gateway.py:2081 | Keep the value (renamed `codex_worker`), help says "always refused: Codex credits are never a fallback". | RN-0404, D10 |
| S12 | `--worker-strategy worker_tool_create` is offered and always fails ("Not implemented"). | R cli.py:713, 808, 1292; R worker_plane.py:3986-3988 | Keep; help says "reserved: refused until built". | rule refused_choice_explained |
| S13 | `pc_readonly` worker tools exist on serve only; gateway configure and cg_profile accept none and managed. | R cli.py:1322-1330; CGP:225 | Add `pc_readonly` to gateway configure and cg_profile `gateway.workerTools`. | RN-1901 |
| S14 | MCP has `env_start`, `env_exec`, `env_read`, `env_write`, `env_status`, `env_stop`, but no `env_ls`, `env_push`, `env_pull`, `env_info`, `env_history`. | R mcp_stdio.py:2555-2630 | Add them (agents without a shell need parity). | RN-1902 |
| S15 | No MCP tool for compute; the `agents` tool set carries no env tools; `full` drags in 39 Dot tools. | R mcp_stdio.py:1256-1257 | Tool set `compute` with `compute_*` beside `env_*`. | RN-1903, D11 |
| S16 | `use dots|codex|status|claude`: `claude` is a client, not a model provider choice; `codex` collides with Codex workers. | R cli.py:1033-1040 | `use bridge|builtin|status [--client codex|claude-code]`; builtin is each client's own provider (Q4); every Claude option stays (`--model`, `--haiku-model`, `--isolated-config`, `--scope`, `--status`, `--rollback`). | RN-1106 |
| S17 | `delegate` does start, status and list behind one name; MCP has cancel and wait_any, the CLI does not. | R cli.py:640-650, 3309 | `delegation start|status|list` plus additive `wait` and `cancel`. | RN-1201, RN-1907 |
| S18 | `analytics --by` and `--group-by` overlap with different choice sets; the `account` group mixes member digests and pool ids. | R cli.py:555; R http_server.py:3049 | Keep both; document both choice sets; `--by member`; fields `member_digest` and `profile_pool_id`. | RN-1512, H46 |
| S19 | `mcp --max-wait-seconds` accepts 1-120 but caps at 30. | R cli.py:1127-1131 | Keep the range; help states the fixed bridge cap. | H44 |
| S20 | `fleet run|send --account` takes a profile. | R fleet.py:66 | `--session-profile` (not `--profile`, which may already be global there). | RN-1204 |
| S21 | `--context-window` states three different minimums. | R cli.py:271-275, 590, 1169 | One template with a per-parser `{minimum}`; ranges proven first. | shared_arg --context-window |
| S22 | `env preflight --worker --target`, `env ls path`, `env push local remote` and others have no help. | section 5 | Add help (rule no_empty_help). | section 5 |
| S23 | cg_profile `backend` names a model provider switch; `adopt` is an alias that collides with `worker_adopt`. | CGP:142, 172 | `cg_profile model-provider`; alias `adopt` is a verified duplicate and merges into `discover` (D08 decided). | RN-1601, RN-1605 |
| S24 | cg_profile `-OwnToken` is the default but help offers it as an equal alternative. | CGP:172, 3764-3777 | Help says "(default)". | C12 |
| S25 | `compute up --route` offers `tailnet` on compute-dogfood and `portal` only on c10a, while ssh, attach, proxy, ssh-config on c10a offer `rendezvous`; the help never says why. | D cli.py:518-519; A cli.py:519-555 | `--ssh-route` with per-parser `{choices}` and one sentence per value. | RN-0903, shared_arg --ssh-route |
| S26 | `computers`, `computer`, `environment`, `runtime` are four near-duplicate top-level names for different Dot things; `environment` also collides with `env` and `cloudenv`. | R cli.py:416-457 | `dot computers`, `local-work`, `dot cloud-computer`, `dot runtime`. | RN-1001-RN-1004 |
| S27 | `exec` (the exec recorder) collides with `env exec`. | R cli.py:1393 | `recorder` (alias `exec-recorder` kept). | RN-1005 |
| S28 | CLI `workers list` (profile-wide) and MCP `agent_list` (one MCP session) share a concept with different scopes. | R cli.py:793 | CLI `dot-worker list` says "every Dot worker this profile tracks, across processes (Dot workers only)"; MCP `worker_list` says "in this MCP session". | H13, RN-0201, RN-1006 |
| S29 | `compute extend` is in the DESIGN contract (DESIGN.md:29) but not built. | DESIGN.md:29 | Add `compute extend LEASE --ttl D`. | RN-1904 |
| S30 | Accepted handle forms differ per compute command (some take HANDLE.dbr and guest names, some only the handle). | D cli.py:544-589 | Every compute command takes a positional `lease` (metavar LEASE) that accepts the lease handle, the guest name or NAME.dbr (D06). | RN-0916, RN-1906 |
| S31 | Compute refusals print only `environment_unverified` and drop the cause (finding #6). | D compute_admission.py:1090-1107, 1167-1175 | Keep the `detail` field from compute-dogfood a4c2219e on every compute verb; split the code per raise site. | RN-0308 |
| S32 | `cloudenv verify` offers `next_argv` with a bare `dot_bridge` that resolves to another install. | FRIC:23 | `next_argv` names the running launcher (finding #13). | DESIGN.md:335 |
| S33 | `env stop` from the CLI cannot stop a lease an MCP session owns; only a skill says so. | SK-CL:148 | Help and refusal say it and name `adopt_lease`. | K04 |
| S34 | `cloudenv offline selection` and `pool add selection` reuse dest `selection` for a show/create choice and a count. | R cli.py:879 | `configuration offline show|create`; `configuration add --count N`. | RN-0601 |
| S35 | `--client` is the bridge wiring client on install commands and a usage filter on `analytics` with other values. | R cli.py:550-552, 925, 1081 | `analytics --usage-client` (enum usage_client); `--client` keeps one meaning. | RN-1112, RN-1107 |
| S36 | Header `x-dot-bridge-environment` and flags `--allow-environment-header`, `--environment-allow-writes` keep `environment` and `managed` after `--worker-tools` is renamed. | R cli.py:1339-1348; R provider_bridge.py:941-943, 2146-2162 | `x-dot-bridge-worker-tools`, `--allow-worker-tools-header`, `--allow-container-writes`. | RN-0506, RN-0507 |
| S37 | `gateway configure --expose-cloud-models` help points at serve only; the `-cloud` models are container Dot workers on Dot credits, not Codex Cloud. | R cli.py:1358-1362; R catalog.py:150-186 | H22 text; terms container model alias and room model prefix. | H22, F47, F48 |
| S38 | `remote-mcp` with no target prints a template plan for `tailnet-host`. | R cli.py:359 | Keep it as `forwarded-gateway plan --example`; the real plan needs TARGET. | RN-1104 |

## 5. Options with no help

129 distinct (command, option) pairs have no help text; 125 of them in all three lines, which makes 379 parser
entries in total (rule `no_empty_help`, baseline). Each needs one sentence; proposals for the primary commands are in
section 3 (H23, H46, H47, H60).

| Command | Options with no help (all three lines unless marked) |
| --- | --- |
| acp | `--dot`, `--effort`, `--model` |
| activity | `--dot`, `--topic-id` |
| analytics | `--group-by` |
| automations | `--action`, `--dot`, `--payload-json` |
| cloudenv offline | `selection` |
| compute guest-up | `guest_action` (D) |
| compute proxy | `--route` (A) |
| compute ssh-config | `--route` (A) |
| computers | `--action`, `--dot`, `--environment-id`, `--include-cloud` |
| delegate | `--allow-danger-sandbox`, `--approval-policy`, `--dot`, `--model`, `--sandbox-mode`, `--timeout`, `delegation_id` |
| download | `--dot`, `dest`, `file_id` |
| elicitation | `--dot`, `message_id` |
| env history | `--limit` |
| env ls | `path` |
| env preflight | `--target`, `--worker` |
| env pull | `local`, `remote` |
| env push | `local`, `remote` |
| env read | `path` |
| env write | `path` |
| environment | `--action`, `--dot` |
| exec activity | `--days`, `--limit`, `thread_id` |
| exec agents | `--days` |
| exec kill | `thread_id` |
| exec output | `--days`, `--max-chars`, `tool_call_id` |
| fleet run | `name` |
| fleet send | `name` |
| fleet stop | `name` |
| fleet watch | `names` |
| gateway | `--default-context-window`, `--default-effort`, `--default-model`, `--max-body-mib`, `--rate-limit-per-minute`, `--usage-passthrough/--no-usage-passthrough`, `action`, `registration` (R) |
| install | `--dry-run` |
| install-mcp | `--all-profiles`, `--dry-run`, `--target`, `--uninstall` |
| install-provider | `--all-profiles`, `--dry-run`, `--uninstall` |
| install-skill | `--claude-config-dir`, `--dry-run`, `--target`, `--uninstall` |
| logs | `action` |
| mark-read | `--dot`, `--last-read-at` |
| mcp | `--max-result-chars`, `--tool-set` |
| mcp-probe | `--token-file`, `--url` |
| pool create | `name` |
| pool remove | `name` |
| project archive | `project_id` |
| project fanout | `--allow-danger-sandbox`, `--effort`, `--fallback-plane`, `--max-workers`, `--model`, `--timeout`, `--workspace`, `--workspace-root` |
| project gc | `--max-age-hours`, `--no-archive-remote` |
| project reset | `--no-archive-remote`, `project_id` |
| project run | `--allow-danger-sandbox`, `--approval-policy`, `--fallback-plane`, `--sandbox-mode`, `--timeout`, `--workspace`, `--workspace-root` |
| project status | `project_id` |
| react | `--dot`, `--remove`, `message_id`, `reaction` |
| read | `--limit` |
| runtime | `--dot`, `action` |
| serve | `--host`, `--port` |
| setup-profile | `--default-effort`, `--dry-run`, `--no-max-models` |
| threads | `--dot`, `--limit`, `--root-only`, `--start` |
| upload | `--dot`, `path` |
| use | `--dry-run`, `--no-max-models`, `backend` |
| watch | `--dot`, `--heartbeat`, `--max-events` |
| watch-codex | `log_file` |
| workers | `workers_action` |

## Appendix A. Mechanical scan (snapshot, 2026-12-19)

Output of `checks/scan_help.py` (strict, baseline and after entries; review-level words such as bare route, session and home are left out here). Lines R, D, A as above. "Flagged by" names the banned entry (B-...) or retired word. "Say instead" lists the candidate terms; the judged findings in section 3 choose among them. Rerun: `python -I checks/scan_help.py terms.toml R=released.json,tools-released.txt D=dogfood.json,tools-dogfood.txt A=c10a.json` with dumps from `checks/dump_cli.py`.

| # | Lines | Command | Option | Current text | Flagged by | Say instead |
| --- | --- | --- | --- | --- | --- | --- |
| M001 | RDA | (root) | --asb-url | Override Plane 2 Codex Cloud ASB gRPC URL. | B-asb_api-1; 'plane' | asb_api, turn_route, backend_api, exec_recorder, ssh_target |
| M002 | RDA | (root) | --base-url | Override Plane 1 ChatGPT backend-api URL. | B-backend_api-1; 'plane' | backend_api, turn_route, asb_api, exec_recorder, ssh_target |
| M003 | RDA | acp | --allow-codex-credits | Allow Codex credits for this command (plane or mode subagent). Without it only Dot credits are used: Dot credits are the default and Codex credits are never a fallback. | 'plane' | turn_route, backend_api, asb_api, exec_recorder, ssh_target |
| M004 | RD | agent_spawn | (tool description) | Start name+prompt or assignments (<first assignment>-batch). Dot credits. 4 assignments per spawn, 8 running, 2 forking (fork_capacity). Lost reply? Reuse request_key. | rule limit_kind | name the limit kind |
| M005 | RDA | cloudenv | (command help) | The private Codex Cloud environment config managed workers fork onto (toolchains, a logged-out tailnet node, rootbox, skills; no secrets). Sources: scripts/dot_bridge/cloud_worker/. | B-configuration-1; B-dot_worker-1; 'managed' | configuration, container_dot_worker, profile_gateway, bridge_wiring, lease, launch_variables |
| M006 | RDA | cloudenv build | (command help) | Run the install in an onboarding environment and snapshot it. | B-build_draft-1; 'environment (bare)' | build_draft, container, configuration, dot_cloud_computer, env_access |
| M007 | RDA | cloudenv pool | (command help) | Persistent configurations cannot be deleted by this CLI. Use cloudenv select default to clear a selection. Use env stop for standalone compute. | B-lease-1; B-compute-1; 'standalone' | lease, compute_lease, independent_process |
| M008 | RDA | cloudenv pool | (description) | Persistent configurations cannot be deleted by this CLI. Use cloudenv select default to clear a selection. Use env stop for standalone compute. | B-lease-1; B-compute-1; 'standalone' | lease, compute_lease, independent_process |
| M009 | RDA | cloudenv pool add | (command help) | Persistent configurations cannot be deleted by this CLI. Use cloudenv select default to clear a selection. Use env stop for standalone compute. | B-lease-1; B-compute-1; 'standalone' | lease, compute_lease, independent_process |
| M010 | RDA | cloudenv pool add | (description) | Persistent configurations cannot be deleted by this CLI. Use cloudenv select default to clear a selection. Use env stop for standalone compute. | B-lease-1; B-compute-1; 'standalone' | lease, compute_lease, independent_process |
| M011 | RDA | cloudenv update | (command help) | Draft the current sources and approve them. | B-bake-1 | configuration_revision |
| M012 | D | cloudenv update | --guest-inbox | Directory of pinned private UML inputs for the dedicated compute bake. | B-guest_bake-1 | guest_bake |
| M013 | RDA | compute | (command help) | Inspect compute owned by this profile. | B-compute-2 | compute |
| M014 | DA | compute checkpoint | (command help) | Copy verified workspace outputs to the profile. | B-checkpoint-3 | checkpoint |
| M015 | DA | compute down | (command help) | Checkpoint and retire one owned compute draft. | B-draft-1 | draft, compute_lease |
| M016 | D | compute guest-up | (command help) | Manage the UML guest of an owned draft. | B-draft-1 | draft, compute_lease |
| M017 | RDA | compute ls | (command help) | List profile resources, reservations and their management commands. | 'reservation' | slot, slot_hold |
| M018 | DA | compute reap | (command help) | Reconcile pending cleanup for one compute draft. | B-draft-1 | draft, compute_lease |
| M019 | D | compute ssh | --host | Connect to the certified container control plane. | B-container-1; 'plane' | container, ssh_target, turn_route, backend_api, asb_api, exec_recorder |
| M020 | DA | compute status | (command help) | Inspect the creation receipt and service deadline for an owned compute draft. | B-draft-1 | draft, compute_lease |
| M021 | DA | compute up | (command help) | Allocate an owned draft and verify its SSH routes. | B-draft-1 | draft, compute_lease |
| M022 | D | compute up | --persistent-tailnet | Enroll a persistent, single-use tagged UML node. | B-tailnet_node-1 | guest_node, tailnet_node |
| M023 | D | compute up | --plain | Use the existing container SSH mode. | B-compute_mode-1 | compute_mode |
| M024 | RDA | contract | (command help) | Live canary: check the shapes of the undocumented backends (keys only, read-only). | 'backend (bare)' | turn_route, model_provider, backend_api, lease_class |
| M025 | RDA | delegate | --allow-codex-credits | Allow Codex credits for this command (plane or mode subagent). Without it only Dot credits are used: Dot credits are the default and Codex credits are never a fallback. | 'plane' | turn_route, backend_api, asb_api, exec_recorder, ssh_target |
| M026 | RDA | delegate | --context-window | Room delegation uses the room-managed window. ASB overrides range from 32000 to 872000. Dot workers: 56000 to the model-specific maximum (models --workers). Use default for the standard window. | 'managed' | container_dot_worker, profile_gateway, bridge_wiring, lease, launch_variables |
| M027 | RDA | delegate | --name | Optional one-shot worker label. | B-worker-2 | delegation_label, delegation_queue |
| M028 | RDA | delegate | --no-wait | Requires --mode subagent --allow-codex-credits. For Dot workers use agent_spawn. | 'mode (for the turn route)' | turn_route |
| M029 | RDA | delegate | --queue-timeout | Maximum seconds to wait for a worker slot. | B-worker-2 | delegation_label, delegation_queue |
| M030 | RDA | doctor | --contract | Also run the live backend contract canary (same report as `dot_bridge contract`). | 'backend (bare)' | turn_route, model_provider, backend_api, lease_class |
| M031 | RDA | doctor | --live | Ping the backend and test MCP and gateway instructions with short Dot-credit turns. | 'backend (bare)' | turn_route, model_provider, backend_api, lease_class |
| M032 | RDA | doctor | --local-only | Report pending environments without running remote cleanup. | 'environment (bare)' | container, configuration, dot_cloud_computer, env_access |
| M033 | RD | dot_computer_action | (tool description) | Connect, replace, or disconnect a computer environment on a Dot. | B-linked_pc-2; 'environment (bare)' | dot_computer, container, configuration, dot_cloud_computer, env_access |
| M034 | RD | dot_delegate_cancel | (tool description) | Cancel an active delegation and interrupt its backend turn. | 'backend (bare)' | turn_route, model_provider, backend_api, lease_class |
| M035 | RD | dot_delegate_list | (tool description) | List recent one-shot background jobs in this profile. | B-delegation-1 | delegation |
| M036 | RD | dot_delegate_wait_any | (tool description) | Poll in input order by default. Wait up to 120 seconds. Repeat with remaining IDs for more answers. | rule limit_kind | name the limit kind |
| M037 | RD | dot_environment_action | (tool description) | Wake or recreate a Dot environment. | B-dot_cloud_computer-2; 'environment (bare)' | dot_cloud_computer, container, configuration, env_access |
| M038 | RD | dot_environment_status | (tool description) | Read the cloud/local runtime environment status for a Dot. | 'environment (bare)' | container, configuration, dot_cloud_computer, env_access |
| M039 | RD | dot_exec_activity | (tool description) | Inspect recent Plane 3 exec-server commands, file operations, and exits for one thread_id. | B-exec_recorder-1; 'plane' | exec_recorder, turn_route, backend_api, asb_api, ssh_target |
| M040 | RD | dot_exec_agents | (tool description) | Summarize Plane 3 local exec-server agent threads, running commands, and file/HTTP activity. | B-exec_recorder-1; B-exec_recorder-2; 'plane' | exec_recorder, recorded_threads, turn_route, backend_api, asb_api, ssh_target |
| M041 | RD | dot_exec_command_output | (tool description) | Read bounded redacted stdout/stderr and exit code for one Plane 3 exec-server tool_call_id. | B-exec_recorder-1; 'plane' | exec_recorder, turn_route, backend_api, asb_api, ssh_target |
| M042 | RD | dot_list | (tool description) | List ChatGPT Dots on the active account. | 'account' | workspace, member, profile |
| M043 | RD | dot_plugins | (tool description) | List plugins installed for the account. | 'account' | workspace, member, profile |
| M044 | RD | dot_quota | (tool description) | Inspect unified Plane 2 rate limits, credits, and observed Plane 1 hidden Dot quota signals. | B-backend_api-1; B-asb_api-1; 'plane' | backend_api, asb_api, turn_route, exec_recorder, ssh_target |
| M045 | RD | dot_supervise | (tool description) | Run a supervised job with an objective and 1-4 explicit worker project IDs, resume an unfinished job, or inspect status without execution. Workers write only to isolated scratch workspaces. No automatic merges. Tests available. | B-project_session-1 | project_session |
| M046 | RD | dot_supervise | (tool description) | Run a supervised job with an objective and 1-4 explicit worker project IDs, resume an unfinished job, or inspect status without execution. Workers write only to isolated scratch workspaces. No automatic merges. Tests unavailable. | B-project_session-1 | project_session |
| M047 | RD | dot_usage | (tool description) | Read ChatGPT/Codex usage quota from /wham/usage with optional history and breakdowns. | 'Codex (bare)' | codex_cli, codex_desktop, codex_cloud, codex_credits, codex_worker |
| M048 | RDA | env | (command help) | Direct, agent-free access to a cloud environment: a managed worker's container (--worker) or the Dot's own workspace (--target dot-workspace). Every call is audited locally (env history). | B-dot_cloud_computer-1; B-dot_cloud_computer-2; B-turn-1; B-dot_worker-1; B-env_access-1; 'managed'; 'environment (bare)' | dot_cloud_computer, turn, container_dot_worker, env_access, profile_gateway, bridge_wiring, lease, launch_variables, container, configuration |
| M049 | RDA | env exec | --target | dot-workspace: the Dot's own cloud workspace (explicit opt-in; every verb). pc: this account's connected PC, status and info only: exec, read and write there would run through the cloud relay, outside the desktop app's guard and the Plane 3 recorder, so they are refused. | B-exec_recorder-1; B-dot_cloud_computer-1; B-linked_pc-1; B-desktop_exec_relay-1; 'account'; 'plane' | exec_recorder, dot_cloud_computer, dot_computer, linked_pc, desktop_exec_relay, workspace, member, profile, turn_route, backend_api, asb_api, ssh_target |
| M050 | RDA | env history | (command help) | Recent direct calls from the local audit log. | B-env_access-1; 'direct' | env_access, model_only_dot_worker, api_call |
| M051 | RDA | env info | --target | dot-workspace: the Dot's own cloud workspace (explicit opt-in; every verb). pc: this account's connected PC, status and info only: exec, read and write there would run through the cloud relay, outside the desktop app's guard and the Plane 3 recorder, so they are refused. | B-exec_recorder-1; B-dot_cloud_computer-1; B-linked_pc-1; B-desktop_exec_relay-1; 'account'; 'plane' | exec_recorder, dot_cloud_computer, dot_computer, linked_pc, desktop_exec_relay, workspace, member, profile, turn_route, backend_api, asb_api, ssh_target |
| M052 | RDA | env ls | --target | dot-workspace: the Dot's own cloud workspace (explicit opt-in; every verb). pc: this account's connected PC, status and info only: exec, read and write there would run through the cloud relay, outside the desktop app's guard and the Plane 3 recorder, so they are refused. | B-exec_recorder-1; B-dot_cloud_computer-1; B-linked_pc-1; B-desktop_exec_relay-1; 'account'; 'plane' | exec_recorder, dot_cloud_computer, dot_computer, linked_pc, desktop_exec_relay, workspace, member, profile, turn_route, backend_api, asb_api, ssh_target |
| M053 | RDA | env pull | --target | dot-workspace: the Dot's own cloud workspace (explicit opt-in; every verb). pc: this account's connected PC, status and info only: exec, read and write there would run through the cloud relay, outside the desktop app's guard and the Plane 3 recorder, so they are refused. | B-exec_recorder-1; B-dot_cloud_computer-1; B-linked_pc-1; B-desktop_exec_relay-1; 'account'; 'plane' | exec_recorder, dot_cloud_computer, dot_computer, linked_pc, desktop_exec_relay, workspace, member, profile, turn_route, backend_api, asb_api, ssh_target |
| M054 | RDA | env push | --target | dot-workspace: the Dot's own cloud workspace (explicit opt-in; every verb). pc: this account's connected PC, status and info only: exec, read and write there would run through the cloud relay, outside the desktop app's guard and the Plane 3 recorder, so they are refused. | B-exec_recorder-1; B-dot_cloud_computer-1; B-linked_pc-1; B-desktop_exec_relay-1; 'account'; 'plane' | exec_recorder, dot_cloud_computer, dot_computer, linked_pc, desktop_exec_relay, workspace, member, profile, turn_route, backend_api, asb_api, ssh_target |
| M055 | RDA | env read | --target | dot-workspace: the Dot's own cloud workspace (explicit opt-in; every verb). pc: this account's connected PC, status and info only: exec, read and write there would run through the cloud relay, outside the desktop app's guard and the Plane 3 recorder, so they are refused. | B-exec_recorder-1; B-dot_cloud_computer-1; B-linked_pc-1; B-desktop_exec_relay-1; 'account'; 'plane' | exec_recorder, dot_cloud_computer, dot_computer, linked_pc, desktop_exec_relay, workspace, member, profile, turn_route, backend_api, asb_api, ssh_target |
| M056 | RDA | env start | (command help) | Start managed compute without a model turn. | B-lease-2; 'managed' | lease, draft_lease, fork_lease, container_dot_worker, profile_gateway, bridge_wiring, launch_variables |
| M057 | RDA | env start | --draft | Start a VM in the separate draft slot of a configuration you own. Stop it with env stop. | 'VM' | container, guest, platform_sandbox |
| M058 | RDA | env start | --proxy | Install guest shell proxy and trusted CA settings. | B-container-3 | container_shell_proxy |
| M059 | RDA | env status | --target | dot-workspace: the Dot's own cloud workspace (explicit opt-in; every verb). pc: this account's connected PC, status and info only: exec, read and write there would run through the cloud relay, outside the desktop app's guard and the Plane 3 recorder, so they are refused. | B-exec_recorder-1; B-dot_cloud_computer-1; B-linked_pc-1; B-desktop_exec_relay-1; 'account'; 'plane' | exec_recorder, dot_cloud_computer, dot_computer, linked_pc, desktop_exec_relay, workspace, member, profile, turn_route, backend_api, asb_api, ssh_target |
| M060 | RDA | env stop | (command help) | Close and verify a standalone environment. | B-lease-1; 'standalone'; 'environment (bare)' | lease, independent_process, container, configuration, dot_cloud_computer, env_access |
| M061 | RDA | env write | --target | dot-workspace: the Dot's own cloud workspace (explicit opt-in; every verb). pc: this account's connected PC, status and info only: exec, read and write there would run through the cloud relay, outside the desktop app's guard and the Plane 3 recorder, so they are refused. | B-exec_recorder-1; B-dot_cloud_computer-1; B-linked_pc-1; B-desktop_exec_relay-1; 'account'; 'plane' | exec_recorder, dot_cloud_computer, dot_computer, linked_pc, desktop_exec_relay, workspace, member, profile, turn_route, backend_api, asb_api, ssh_target |
| M062 | RD | env_exec | (tool description) | Run one command (argv) directly in a cloud environment, with no agent. Returns exit_code, stdout and stderr (capped). Targets a managed worker's container or, with target=dot-workspace, the Dot's workspace. | B-dot_cloud_computer-1; B-dot_worker-1; 'managed'; 'environment (bare)' | dot_cloud_computer, container_dot_worker, profile_gateway, bridge_wiring, lease, launch_variables, container, configuration, env_access |
| M063 | RD | env_read | (tool description) | Read one file from a cloud environment: UTF-8 text, or base64 for binary data (capped). | 'environment (bare)' | container, configuration, dot_cloud_computer, env_access |
| M064 | RD | env_start | (tool description) | Start managed compute without a model turn. Use worker on direct calls and env_stop. | B-lease-2; B-env_access-1; 'managed'; 'direct' | lease, draft_lease, fork_lease, env_access, container_dot_worker, profile_gateway, bridge_wiring, launch_variables, model_only_dot_worker, api_call |
| M065 | RD | env_status | (tool description) | Status, phase, shell and working directory of a cloud environment (also target=pc). | 'environment (bare)' | container, configuration, dot_cloud_computer, env_access |
| M066 | RD | env_stop | (tool description) | Archive or discard a standalone environment and verify termination. | B-lease-1; 'standalone'; 'environment (bare)' | lease, independent_process, container, configuration, dot_cloud_computer, env_access |
| M067 | RD | env_write | (tool description) | Write one file in a cloud environment (text or data_base64). Written through a partial file, verified by sha256, then renamed into place. | 'environment (bare)' | container, configuration, dot_cloud_computer, env_access |
| M068 | RDA | environment | (command help) | Inspect or act on a Dot environment. | B-dot_cloud_computer-2; 'environment (bare)' | dot_cloud_computer, container, configuration, env_access |
| M069 | RDA | exec | (command help) | Plane 3 codex exec-server recorder, policy proxy, wrapper, and process control. | B-exec_recorder-1; 'plane' | exec_recorder, turn_route, backend_api, asb_api, ssh_target |
| M070 | RDA | exec agents | (command help) | Summarize Plane 3 recorded agent threads. | B-exec_recorder-1; B-exec_recorder-2; 'plane' | exec_recorder, recorded_threads, turn_route, backend_api, asb_api, ssh_target |
| M071 | RDA | exec proxy | (command help) | Run standalone loopback WebSocket recording & guardrail proxy. | 'standalone' | lease, independent_process |
| M072 | RDA | exec watch | (command help) | Live tail Plane 3 exec-server daily JSONL events. | B-exec_recorder-1; 'plane' | exec_recorder, turn_route, backend_api, asb_api, ssh_target |
| M073 | RDA | fleet | (command help) | Run and monitor local Codex sessions on Dot credits. | 'Codex (bare)' | codex_cli, codex_desktop, codex_cloud, codex_credits, codex_worker |
| M074 | RDA | fleet run | (command help) | Start a named local Codex session on Dot credits. | 'Codex (bare)' | codex_cli, codex_desktop, codex_cloud, codex_credits, codex_worker |
| M075 | RDA | fleet run | --account | Provider profile or absolute Codex home. Keep the session home. | B-profile-1; B-profile_home-2; 'Codex (bare)' | profile, profile_home, codex_cli, codex_desktop, codex_cloud, codex_credits, codex_worker |
| M076 | RDA | fleet run | --effort | Use a worker effort offered by the model. Default xhigh, inherited on send. | B-fleet_session-1 | fleet_session |
| M077 | RDA | fleet run | --force | Try the first request despite this account's recorded Dot limit. | B-fleet_session-2; 'account' | dot_worker, workspace, member, profile |
| M078 | RDA | fleet run | --out | Checkpoint and report directory. Defaults to the working directory. | B-checkpoint-1 | report_directory |
| M079 | RDA | fleet send | --account | Provider profile or absolute Codex home. Keep the session home. | B-profile-1; B-profile_home-2; 'Codex (bare)' | profile, profile_home, codex_cli, codex_desktop, codex_cloud, codex_credits, codex_worker |
| M080 | RDA | fleet send | --effort | Use a worker effort offered by the model. Default xhigh, inherited on send. | B-fleet_session-1 | fleet_session |
| M081 | RDA | fleet send | --force | Try the first request despite this account's recorded Dot limit. | B-fleet_session-2; 'account' | dot_worker, workspace, member, profile |
| M082 | RDA | gateway | (command help) | Manage a pinned loopback provider for cg_profile. | B-profile_gateway-1 | profile_gateway |
| M083 | RDA | gateway | --allow-codex-credits | Allow --mode subagent (Codex credits; cg_profile gateway key allowCodexCredits). Never a fallback. | 'mode (for the turn route)' | turn_route |
| M084 | RDA | gateway | --dot-pool | Configure a consented worker pool for the next gateway start. | B-profile_pool-1; 'pool (bare)' | profile_pool, numbered_configuration, spare_worker, dot_worker_set |
| M085 | RDA | gateway | --if-unused | Stop only an unused, unchanged managed gateway. | B-profile_gateway-1; 'managed' | profile_gateway, container_dot_worker, bridge_wiring, lease, launch_variables |
| M086 | RDA | gateway | --mode | Plane before client overrides (saved mode, otherwise worker, Dot credits). subagent spends Codex credits and needs --allow-codex-credits. | 'plane' | turn_route, backend_api, asb_api, exec_recorder, ssh_target |
| M087 | RDA | gateway | --owner-only | For status, check only the managed child lease. | B-lease-4; 'managed' | owner_lock, container_dot_worker, profile_gateway, bridge_wiring, lease, launch_variables |
| M088 | RDA | gateway | --port | Configure requires a port unless changing the pool on a configured gateway. | 'pool (bare)' | profile_pool, numbered_configuration, spare_worker, dot_worker_set |
| M089 | RDA | gateway | --rotate-token | start: mint a new managed token (the gateway must be stopped). | 'managed' | container_dot_worker, profile_gateway, bridge_wiring, lease, launch_variables |
| M090 | RDA | gateway | --worker-environment | serve --worker-environment. | B-worker_tools-1; 'environment (bare)' | worker_tools, container, configuration, dot_cloud_computer, env_access |
| M091 | RDA | gateway | --worker-subagents | Sub-agent policy (DOT_BRIDGE_WORKER_SUBAGENTS). | B-subagent-1 | subagent |
| M092 | RDA | install-mcp | (command help) | Wire [mcp_servers.dot_bridge] into Codex config.toml. | 'Codex (bare)' | codex_cli, codex_desktop, codex_cloud, codex_credits, codex_worker |
| M093 | RDA | install-mcp | --default-effort | Default reasoning effort for delegated workers. | B-worker-1 | dot_worker, container_dot_worker |
| M094 | RDA | install-provider | (command help) | Wire [model_providers.dot_bridge] into Codex config.toml. | 'Codex (bare)' | codex_cli, codex_desktop, codex_cloud, codex_credits, codex_worker |
| M095 | RDA | install-provider | --local-catalog | Insist on the managed model_catalog_json (the default whenever the provider is the default). | 'managed' | container_dot_worker, profile_gateway, bridge_wiring, lease, launch_variables |
| M096 | RDA | install-provider | --provider-name | Display name in Codex. New providers default to Dot Bridge. | 'Codex (bare)' | codex_cli, codex_desktop, codex_cloud, codex_credits, codex_worker |
| M097 | RDA | install-skill | (command help) | Install client skills and managed instructions for one host. | B-bridge_wiring-1; 'managed' | bridge_wiring, wired_profile, container_dot_worker, profile_gateway, lease, launch_variables |
| M098 | RDA | list | (command help) | List Dots on the active account. | 'account' | workspace, member, profile |
| M099 | RDA | logs | (command help) | Summarize gateway, Desktop and Codex logs. | 'Codex (bare)' | codex_cli, codex_desktop, codex_cloud, codex_credits, codex_worker |
| M100 | RDA | mcp | --allow-codex-credits | Allow tools to spend Codex credits (agent_spawn backend=codex, dot_delegate mode=subagent, project plane=subagent). Without it every tool uses Dot credits only. | 'plane'; 'backend (bare)' | turn_route, backend_api, asb_api, exec_recorder, ssh_target, model_provider, lease_class |
| M101 | RDA | mcp | --allow-workspace-write | Permit agents to request workspace edits. | B-file_root-2 | file_root |
| M102 | RDA | mcp | --max-wait-seconds | Accept 1 to 120 seconds. Effective cap is at most 30 seconds. | rule limit_kind | name the limit kind |
| M103 | RDA | models | --workers | Compare catalog limits, worker policy, account observations and pre-job costs. | 'account' | workspace, member, profile |
| M104 | RDA | models defaults | (command help) | Show, set or reset this profile's Codex client model and effort. | 'Codex (bare)' | codex_cli, codex_desktop, codex_cloud, codex_credits, codex_worker |
| M105 | RDA | plugins | (command help) | List plugins installed for the account. | 'account' | workspace, member, profile |
| M106 | RDA | plugins | --dot | Validate this Dot before listing account plugins. The list covers every Dot. | 'account' | workspace, member, profile |
| M107 | RDA | pool | (command help) | Manage consented Dot gateway pools. | B-profile_pool-1; 'pool (bare)' | profile_pool, numbered_configuration, spare_worker, dot_worker_set |
| M108 | RDA | pool create | (description) | History sharing is inside dot_bridge only. On failover, dot_bridge sends this conversation's history to the other member's account as that user's own private thread. Nothing is shared in the ChatGPT workspace. | 'account' | workspace, member, profile |
| M109 | RDA | pool create | --same-workspace | Require distinct users of one workspace. | 'user (for a workspace member)' | member |
| M110 | RDA | pool create | --share-history | History sharing is inside dot_bridge only. On failover, dot_bridge sends this conversation's history to the other member's account as that user's own private thread. Nothing is shared in the ChatGPT workspace. | 'account' | workspace, member, profile |
| M111 | RDA | pool list | (command help) | List saved gateway pools and the selected pool. | 'pool (bare)' | profile_pool, numbered_configuration, spare_worker, dot_worker_set |
| M112 | RDA | pool remove | (command help) | Remove a saved gateway pool. | 'pool (bare)' | profile_pool, numbered_configuration, spare_worker, dot_worker_set |
| M113 | RDA | post-install | --force | Back up and replace edited managed documents during setup. | B-bridge_wiring-1; 'managed' | bridge_wiring, wired_profile, container_dot_worker, profile_gateway, lease, launch_variables |
| M114 | RDA | post-install | --no-agents-md | Remove or omit the managed AGENTS.md block and remember this preference. | B-agent-1; B-bridge_wiring-1; 'managed' | container_dot_worker, bridge_wiring, wired_profile, profile_gateway, lease, launch_variables |
| M115 | RDA | post-install | --yes | Accept private Codex CLI installation or cleanup and an offered cloud worker update (80 to 140 seconds). | B-worker_configuration-1; B-worker-1 | worker_configuration, dot_worker, container_dot_worker |
| M116 | RDA | project fanout | --allow-codex-credits | Allow Codex credits for this command (plane or mode subagent). Without it only Dot credits are used: Dot credits are the default and Codex credits are never a fallback. | 'plane' | turn_route, backend_api, asb_api, exec_recorder, ssh_target |
| M117 | RDA | project fanout | --plane | Default plane of each task: room (Dot credits, default) or subagent (needs --allow-codex-credits). | 'plane' | turn_route, backend_api, asb_api, exec_recorder, ssh_target |
| M118 | RDA | project run | --allow-codex-credits | Allow Codex credits for this command (plane or mode subagent). Without it only Dot credits are used: Dot credits are the default and Codex credits are never a fallback. | 'plane' | turn_route, backend_api, asb_api, exec_recorder, ssh_target |
| M119 | RDA | project run | --dot | Dot display name or id (when plane=room or fallback-plane=room). | 'plane' | turn_route, backend_api, asb_api, exec_recorder, ssh_target |
| M120 | RDA | quota | (command help) | Show unified Plane 2 + Plane 1 quota and hidden Dot signals. | B-backend_api-1; B-asb_api-1; 'plane' | backend_api, asb_api, turn_route, exec_recorder, ssh_target |
| M121 | RDA | quota | --flags | Include non-PII account plan flags. | 'account' | workspace, member, profile |
| M122 | RDA | recovery reconcile | ref | Generation reference from recovery status. | B-worker_generation-1 | blocker_reference |
| M123 | RDA | remote-mcp | (command help) | Print a loopback gateway, reverse SSH tunnel and remote Codex setup. | B-reverse_forward-1; 'Codex (bare)' | reverse_forward, codex_cli, codex_desktop, codex_cloud, codex_credits, codex_worker |
| M124 | RDA | serve | (command help) | Run the opt-in Streamable-HTTP /mcp and OpenAI-compat gateway. | B-gateway-1 | gateway |
| M125 | RDA | serve | --allow-codex-credits | Allow the subagent plane (Codex credits): as --default-plane/--force-plane, in the x-dot-bridge-plane header and in /mcp tools. Never used as a fallback. Off by default. | B-turn_route-1; B-turn_route-2; 'plane' | turn_route, backend_api, asb_api, exec_recorder, ssh_target |
| M126 | RDA | serve | --allow-environment-header | Honour x-dot-bridge-environment per request (none or managed, or the --worker-environment default). | B-worker_tools-1; 'managed'; 'environment (bare)' | worker_tools, container_dot_worker, profile_gateway, bridge_wiring, lease, launch_variables, container, configuration, dot_cloud_computer, env_access |
| M127 | RDA | serve | --default-plane | Plane for requests without a dot: slug or x-dot-bridge-plane header (default worker, Dot credits; subagent spends Codex credits and needs --allow-codex-credits). | B-turn_route-1; 'plane' | turn_route, backend_api, asb_api, exec_recorder, ssh_target |
| M128 | RDA | serve | --dot | Default Dot when using room plane. | B-turn_route-2; 'plane' | turn_route, backend_api, asb_api, exec_recorder, ssh_target |
| M129 | RDA | serve | --dot-pool | Use this consented Dot account pool for worker generation. | B-member-1; B-profile_pool-1; 'account'; 'pool (bare)' | member, profile, profile_pool, workspace, numbered_configuration, spare_worker, dot_worker_set |
| M130 | RDA | serve | --dots-only | Same as --force-plane room. A cloud alias or request header takes priority. | B-turn_route-1; 'plane' | turn_route, backend_api, asb_api, exec_recorder, ssh_target |
| M131 | RDA | serve | --echo-fixture | Fixed offline response for --force-plane echo. | B-turn_route-1; 'plane' | turn_route, backend_api, asb_api, exec_recorder, ssh_target |
| M132 | RDA | serve | --environment-allow-writes | Managed containers: make /workspace writable on every turn (default read-only). | 'managed' | container_dot_worker, profile_gateway, bridge_wiring, lease, launch_variables |
| M133 | RDA | serve | --environment-network | Set network access for the turn sandbox. The proxy can work with this flag off. For isolation use MCP agent_spawn with environment=managed and network=false. | B-worker_tools-1; 'managed'; 'environment (bare)' | worker_tools, container_dot_worker, profile_gateway, bridge_wiring, lease, launch_variables, container, configuration, dot_cloud_computer, env_access |
| M134 | RDA | serve | --expose-cloud-models | Add `<slug>-cloud` entries to /v1/codex/models: the same model in a managed container. | 'managed' | container_dot_worker, profile_gateway, bridge_wiring, lease, launch_variables |
| M135 | RDA | serve | --fallback-plane | Plane tried when the chosen one refuses admission (quota, no worker): none (default, fail closed) or room (Dot credits). subagent is refused: a fallback never spends Codex credits. Always reported in the x-dot-bridge-route and x-dot-bridge-fallback-from headers. | 'plane' | turn_route, backend_api, asb_api, exec_recorder, ssh_target |
| M136 | RDA | serve | --force-plane | Order: cloud alias, x-dot-bridge-plane, forced plane, dot: slug, default. Clients can select the persistent room. Subagent needs --allow-codex-credits. | B-turn_route-1; 'plane' | turn_route, backend_api, asb_api, exec_recorder, ssh_target |
| M137 | RDA | serve | --mcp-tool-set | Tools on /mcp: agents (agent_* only, default: safe for remote clients), full (agent_* plus the dot_* tools that act on this PC and the Dot account) or legacy. | B-member-1; 'account' | member, profile, workspace |
| M138 | RDA | serve | --standard-context-window | Advertise each model's standard catalog window instead of its max (room plane only). | B-turn_route-2; 'plane' | turn_route, backend_api, asb_api, exec_recorder, ssh_target |
| M139 | RDA | serve | --worker-environment | Default environment of worker turns. none: the client's tools only. managed: the worker's own tools in a private Linux container. Profiles share one managed fork per account. Client tools stay off. pc_readonly: the worker's own shell runs ON THIS PC through the desktop exec-server relay, read-only, outside the Plane 3 recorder: it can read anything your desktop user can read. Enable it only for deliberate read-only inspection. The Dot's own workspace cannot host workers. | B-exec_recorder-1; B-dot_cloud_computer-2; B-fork-2; B-container_fork_slot-1; 'account'; 'managed'; 'plane'; 'environment (bare)'; rule limit_kind | exec_recorder, dot_cloud_computer, container_dot_worker, no_turn_fork, container_fork_slot, workspace, member, profile, profile_gateway, bridge_wiring, lease, launch_variables, turn_route, backend_api, asb_api, ssh_target, container, configuration, env_access, name the limit kind |
| M140 | RDA | serve | --worker-max | Worker turns running at once per profile; turns paused on client tools and warm spares are not counted, and live workers stay under twice this (default 16). | rule limit_kind | name the limit kind |
| M141 | RDA | setup-profile | (command help) | Reconcile one cg_profile home and prepare its account in the background. | 'account' | workspace, member, profile |
| M142 | RDA | setup-profile | --no-agents-md | Remove or omit the managed AGENTS.md block and remember this preference. | B-agent-1; B-bridge_wiring-1; 'managed' | container_dot_worker, bridge_wiring, wired_profile, profile_gateway, lease, launch_variables |
| M143 | RDA | setup-profile | --port | Managed gateway port for a dots profile. | B-profile_gateway-1; 'managed' | profile_gateway, container_dot_worker, bridge_wiring, lease, launch_variables |
| M144 | RDA | tailnet | (command help) | Manage tagged Tailscale nodes for managed workers. Keep the API access token or OAuth client on the operator PC. | B-dot_worker-1; 'managed' | container_dot_worker, profile_gateway, bridge_wiring, lease, launch_variables |
| M145 | RDA | tailnet join | (command help) | Join a managed worker's container. | B-dot_worker-1; 'managed' | container_dot_worker, profile_gateway, bridge_wiring, lease, launch_variables |
| M146 | RDA | tailnet ssh | (command help) | OpenSSH as agent to the worker's node (-- ARGS). | B-agent-2 | agent |
| M147 | RDA | use | (command help) | Choose dots or codex for Codex. Restart the app to apply. Use status to check the provider. Use claude for Claude Code on Dot credits. Claude displays Claude list prices. Run dot_bridge usage --source bridge --wire messages --by session for bridge estimates. | 'Codex (bare)' | codex_cli, codex_desktop, codex_cloud, codex_credits, codex_worker |
| M148 | RDA | use | --status | Check managed Claude settings. | 'managed' | container_dot_worker, profile_gateway, bridge_wiring, lease, launch_variables |
| M149 | RDA | workers | (command help) | Inspect and manage forked Dot workers (backend=dots, worker plane). | B-turn_route-2; 'plane'; 'backend (bare)' | turn_route, backend_api, asb_api, exec_recorder, ssh_target, model_provider, lease_class |
| M150 | RDA | workers | --context-window | Room delegation uses the room-managed window. ASB overrides range from 32000 to 872000. Dot workers: 56000 to the model-specific maximum (models --workers). Use default for the standard window. | 'managed' | container_dot_worker, profile_gateway, bridge_wiring, lease, launch_variables |
