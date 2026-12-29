# No removal: features, fallbacks, redundancies and alternate routes that stay

Stage: naming round 6 (spec v3). Operator rule: never remove a
feature, fallback, redundancy, route or option, even if it bloats the code. Everything must exist **and** be
documented. Renaming is fine; removing capability is not. A changed default names the kept alternative and how to
select it (DESIGN.md:266-273). Operator rule in round 6: no backward compatibility for old names (no aliases, no
legacy readers), but never remove a capability, fallback, route or redundant path, and document each one.

The tables are generated from `[fallbacks]` and `[aliases]` in `terms.toml`. "Documented today" counts mentions in the
three READMEs (R, D, A), the five installed skills (SK) and the cg_profile README (CGR), from a read-only grep in
round 6, or cites the line. "Gap" says what is missing; every gap is a documentation or help task, never a reason
to drop the feature.

## 1. Inventory

<!-- generated:fallback_table -->
| Id | Feature, fallback or route | Primary | Kept alternative | Trigger | Default | Setting today | Status | Lines | Documented today | Gap |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| F01 | Room fallback of a gateway turn | turn route dot_worker | turn route room | the Dot worker cannot answer | off (fallback turn route none) | serve --fallback-plane room; gateway --fallback room; cg_profile gateway.fallback | built | released, dogfood, c10a | README --fallback-plane (8 mentions); skills (4) | Name it room fallback everywhere; say it spends Dot credits. |
| F02 | Room fallback of a spawn | Dot worker | room turn (result fallback true) | worker creation refused | policy | dots_declined, dots_incomplete, dots_unconfirmed, dots_room_changed refusals | built | released, dogfood, c10a | README room fallback (5); dot-bridge skill (3) | Codes renamed room_fallback_* (RN-0312); one page that lists the four refusals. |
| F03 | Codex credits are never a fallback (stated non-fallback) | Dot credits | none (codex_worker refused as a fallback) | any | policy | gateway --fallback subagent stays offered and is refused (R gateway.py:62) | built | released, dogfood, c10a | CGP:912; CGR:322; README:61 | Help offers subagent with no word that it is refused (IA H20): add 'always refused'. |
| F04 | passt behind podnet | podnet via out (default); via warp, then via out, when selected | passt | podnet router fails to start or the guest gets no egress on each route | on (automatic) and selectable | compute up --net passt\|podnet | built | dogfood | D README podnet (7), passt (9); DESIGN.md:264, 316 | Code default is still passt (D cli.py:528); a failed podnet falls back silently (DOGF:77): report it. |
| F05 | SSH route portal (default) | portal | tailnet (auto) | portal fails and a guest node exists | on (auto) | compute up\|ssh\|attach --route auto\|portal\|tailnet | built | dogfood | D README tailnet route; DESIGN.md:216 | Code comments say tailnet is refused (D cli.py:518, compute_transport.py:3-5); fix the comments. Code versus ruling (RT-28): auto tries portal first, then tailnet (D compute_admission.py:396-399, 1144-1155), while DESIGN.md:27 says prefer tailnet in auto. Both orders stay selectable once decided. |
| F06 | SSH route rendezvous (opt-in bulk) | portal | rendezvous for bulk transfer | opt-in | opt-in | --route rendezvous; [dot_bridge.compute] bulk_route | built | c10a | A README rendezvous (9); bulk_route (1) | Not on compute-dogfood; no guest-mode support until the merge. |
| F07 | SSH route tunnel (reserved) | portal | exec-channel tunnel, last resort | reserved | off (refused until built) | none yet | ruled | dogfood, c10a | DESIGN.md:216; D compute_transport.py:21-23 | Offer it as reserved with a clear refusal when it appears in help. |
| F08 | Tailscale SSH access to a guest node | bridge SSH routes | Tailscale SSH straight to the guest node | admission refuses the lease, or by choice | available whenever a guest node exists | ssh agent@<guest name> on the tailnet | built | dogfood | D README Tailscale SSH (3); BENCH:16; FRIC:42 | No term until now; no skill says it bypasses admission. |
| F09 | Guest node through the container node plus a jump hop | guest node | container's own tailnet node and a jump hop | the tailnet identity must stay out of the guest | off | none yet | ruled | none yet | DESIGN.md:225 | Not built; keep in the design. |
| F10 | Ephemeral and persistent guest nodes | persistent (ruled default) | ephemeral (code default today) | choice | ephemeral in code; persistent by ruling | compute up --persistent-tailnet | built | dogfood | D README persistent-tailnet (2); DESIGN.md:238, 316 | Flip the default (dependency persistent-node-default) and keep ephemeral selectable. |
| F11 | Plain mode beside guest mode | guest mode | plain mode (SSH into the container) | light jobs, or the engine probe fails | selectable | compute up --plain | built | dogfood, c10a | D README plain (13); DESIGN.md:222 | Help says 'existing container SSH mode' (IA H49). |
| F12 | Guest kernel alternative smp when inproc fails | inproc UML engine | smp kernel | the pinned inproc kernel fails | on (automatic) | guest kit | built | dogfood | FRIC:31 only | Undocumented in README and skills; report which kernel ran. |
| F13 | Sizing: computed from limits, or an explicit size; RAM 80% default, 90% selectable | computed size, 80% RAM | --size, --ram-percent 90 | choice | computed | compute up --size, --ram-percent 80\|90 | built | dogfood | D README ram-percent (5); DESIGN.md:277-282, 295 |  |
| F14 | podnet builds b59eb445 and 952bd393 | b59eb445 | 952bd393 (podnet-previous) | both places of the current build fail at the bake, or an older snapshot | b59eb445 | guest inbox pins | built | dogfood | DESIGN.md:286, 312 |  |
| F15 | Portal relay modes stream, ws-serve and ws-dial | per route | the other modes | per route | per route | baked relay | built | c10a | DESIGN.md:291 | Not in README. |
| F16 | Rendezvous relay deployments prod, next, v0100; rollback 0.10.0 | dbr-rendezvous (0.10.1 build 4) | dbr-rendezvous-v0100 (frozen 0.10.0); dbr-rendezvous-next (staging) | rollback or test | prod | rdv.py targets prod\|next\|v0100 | built | c10a | A README v0100 (1); DESIGN.md:291 | One sentence in the compute skill. |
| F17 | Base configuration fallback | worker configuration | asenvcfg_base (result fallback true, reason in detail) | the worker configuration does not resolve | on (automatic) | cloudenv select base chooses it on purpose (configuration select base after RN-0601) | built | released, dogfood, c10a | README:1138; skills asenvcfg_base (1) | No term until now; help never names it. |
| F18 | Offline configuration | worker configuration | offline configuration (network disabled) | worker_spawn network=false | on demand | cloudenv offline show\|create; DOT_BRIDGE_CLOUD_ENV_CONFIG_OFFLINE | built | released, dogfood, c10a | README (11); skills (8) | offline selection has no help (IA 10.4). |
| F19 | Numbered configurations (extra draft slots) | one draft slot per configuration | 'dot-bridge vm-pool N' worker configurations; 'dot-bridge compute N' compute configurations | more drafts at once | opt-in | cloudenv pool add N; cloudenv create --config-name 'dot-bridge compute N' | built | released, dogfood, c10a | README vm-pool (1); 'dot-bridge compute N' in no README | pool add help is a warning, not a description (IA H16); compute N undocumented. |
| F20 | Draft beside no-turn fork for env access | no-turn fork (env start) | draft (env start --draft); hint on a busy fork slot | container fork slot busy or no source thread | hint | env start --draft; ENV_DRAFT_HINT | built | released, dogfood, c10a | README separate draft slot (3); skills (1) |  |
| F21 | Draft-busy fallback to a no-turn fork for compute up | draft | no-turn fork | definitive exhaustion of eligible draft slots | planned | compute up --fork (planned) | planned | none yet | DESIGN.md:24, 179 (increment 3) | Not built. |
| F22 | Local WSL capacity and the auto policy | lease class draft | lease class local_wsl | confirmed capacity refusal (service_capacity_refused; cooldown_active) | opt-in | compute up --lease-class local_wsl\|auto (planned; DESIGN --backend local\|auto) | planned | none yet | DESIGN.md:14, 136 (increment 5) | Not built. |
| F23 | Codex Cloud task capacity (explicitly consented) | lease class draft | none (explicit only) | explicit --lease-class codex_cloud_task --allow-codex-credits | off | planned (DESIGN --kind codex) | planned | none yet | DESIGN.md:13, 56 (increment 6) | Not built. Spends Codex credits at launch. |
| F24 | Released env commands beside the compute family | compute (SSH) | env access (exec channel): env start --draft, exec, read, write, ls, push, pull, status, info, history, stop, gc | no SSH, stock guest refused, or an agent without a shell | always available | env *; MCP env_* (tool set full) | built | released, dogfood, c10a | README env start --draft (2); dot-bridge-cloud skill | MCP lacks env_ls, env_push, env_pull, env_info, env_history (RN-1902). |
| F25 | OpenSSH path beside a podssh mux | podssh mux per lease (required for 0.2.0, COMPUTE-ONLY.md R3) | OpenSSH per command, or OpenSSH ControlMaster | podssh absent, unpinned or failing | OpenSSH today | none yet | proposed | none yet | naming/PODSSH-FIT.md; COMPUTE-ONLY.md R3 | Not built; needs the podssh road patch (dependency podssh-road). |
| F26 | Worker strategy chain | fork | fork_full; prewarm_dot (opt-in); source_in_place (disabled by default); worker_tool_create (reserved) | a strategy fails | fork, fork_full | --worker-strategy; DOT_BRIDGE_WORKER_STRATEGIES; gateway.workerStrategy | built | released, dogfood, c10a | README prewarm_orbit (7), direct_source (6), worker_tool_create (6) | worker_tool_create is offered with no word that it is refused. |
| F27 | Source seed policy | a usable source thread | seed by room or prewarm | no usable source thread | auto | --fork-seed auto\|room\|prewarm\|off; DOT_BRIDGE_FORK_SEED | built | released, dogfood, c10a | README fork-seed (3); skills (2) |  |
| F28 | Spare workers and hedged first output | one Dot worker per conversation | spare workers; race the first output | latency | off | --worker-spares; --hedge-first-output | built | released, dogfood, c10a | README spare (7), hedge-first-output (3) |  |
| F29 | Worker turn redundancy | one turn | redundant turns | setting | off | DOT_BRIDGE_WORKER_TURN_REDUNDANCY | built | released, dogfood, c10a | README (2); skills (1) |  |
| F30 | Model fallback to an accepted alternative | configured default model | accepted alternative | the default model is refused | on | agent_capabilities model_status, accepted_alternative | built | released, dogfood, c10a | README model fallback (3) | Did not engage on a container spawn that passed only effort (FRIC:10; DESIGN finding #7). |
| F31 | Context window fallback maximum | model maximum | 872000 | model maximum unknown | on | --context-window | built | released, dogfood, c10a | README 872000 (5) | Help says 'at most 872000' as if it were the cap (critique C5). |
| F32 | --codex-home never falls back (stated non-fallback) | the named profile home | none | missing home | policy | --codex-home | built | released, dogfood, c10a | README never falls back (2); skills (4) |  |
| F33 | Profile queue and queue timeout | immediate container admission | wait in the profile queue | profile gate held | on | queue_timeout_s (default 300 s) | built | released, dogfood, c10a | dot-bridge skill | Refusal does not name the holder (FRIC:13). |
| F34 | Cooldown after a service capacity refusal | retry now | back off 5 to 600 s | service capacity refusal | on | none | built | released, dogfood, c10a | dot-bridge skill (SK-DB:391) | State it as bridge backoff after a service refusal. |
| F35 | Profile pools of two kinds | one profile | other consented profiles (member or workspace pools) | a profile cannot create a worker | off | pool create; gateway and serve --dot-pool | built | released, dogfood, c10a | dot-bridge-operator skill | Only the member kind is documented (critique B5). |
| F36 | ChatGPT Desktop auth modes own-token and signed-in | own_token | signed_in | choice | own_token | cg_profile backend NAME dots -OwnToken\|-SignedIn; use dots --signed-in | built | released, dogfood, c10a | README (26); CGR (11); skills (10) | Help does not say own-token is the default (IB 6 #12). |
| F37 | pc_readonly worker tools | none or container | read-only shell on this PC | choice | off | serve --worker-environment pc_readonly --worker-pc-root | built | released, dogfood, c10a | README (9); CGR (1) | Missing on gateway configure and cg_profile (RN-1901). |
| F38 | Forwarded gateway over the tailnet SSH name | ssh TARGET | the SSH host on your tailnet | choice | printed in the plan | remote-mcp plan text | built | released, dogfood, c10a | R remote_mcp.py:516-520, 556 |  |
| F39 | Forwarded gateway turn route room | turn route dot_worker (plan default) | turn route room, or the remote agent's own model provider | to use no Dot worker | dot_worker | edit the printed serve line | built | released, dogfood, c10a | nowhere | The plan pins --default-plane worker and gpt-6.3-astra (FRIC:47); add options. |
| F40 | Address family race | auto (race IPv6 and IPv4) | 4, 6, system | choice | auto | --address-family | built | released | README (2); skills (5) |  |
| F41 | Side-by-side update and non-destructive Windows upgrade | new release | the previous release stays installed | a failed update | on | update | built | released | README rollback and previous release (10) |  |
| F42 | Gateway autostart | manual gateway start | autostart at sign-in | setting | off | gateway autostart | built | released | README autostart (3); skills (5) | Not on the compute line yet (merge-020). |
| F43 | Proxy CA variables beside the system bundle | system CA bundle | SSL_CERT_FILE, REQUESTS_CA_BUNDLE, CURL_CA_BUNDLE, NODE_EXTRA_CA_CERTS, PIP_CERT, uv and engine settings | tools with their own trust stores | on | guest kit | ruled | dogfood | DESIGN.md:296 | guest_tls still fails on stock guests (DOGF:91). |
| F44 | rootbox in the worker configuration | agent login (no root) | rootless root inner container | root needed in a container | available | rootbox | built | released, dogfood, c10a | README rootbox (15); skills (17) |  |
| F45 | compute up --resume | a fresh compute up | verify an existing allocation again | admission was degraded or interrupted | opt-in | compute up --resume HANDLE | built | dogfood, c10a | D README resume | A stale proxy forward breaks resume on passt (FRIC:34). |
| F46 | Exec recorder alias | recorder proxy | exec-recorder alias | choice | both | exec-recorder | built | released, dogfood, c10a | help root |  |
| F47 | Container model alias beside worker_spawn worker_tools=container | worker_tools=container on the call or the gateway | a <slug>-cloud model name (and the older <slug>@cloud suffix) | choice | off (serve --expose-cloud-models adds the aliases) | serve --expose-cloud-models; gateway configure --expose-cloud-models | built | released, dogfood, c10a | R cli.py:1358-1362; README expose-cloud-models | No term until now; H22 said Codex Cloud (RT-05). Say it is a container Dot worker on Dot credits. |
| F48 | Room model prefix beside the turn route option | --default-turn-route room or x-dot-bridge-turn-route | a dot:<Dot> model name | choice | available on every gateway | model dot:<Dot> or dot:primary | built | released, dogfood, c10a | R cli.py:1239-1243 (precedence in serve help); R http_server.py:2481 | No term until now (RT-05). |
| F49 | Worker tools per request through a header | the gateway's --worker-tools default | x-dot-bridge-environment none\|managed per request (x-dot-bridge-worker-tools after RN-0506) | opt-in | off | serve --allow-environment-header | built | released, dogfood, c10a | R cli.py:1339-1343 | No rename row until now (RT-09). |
| F50 | Old guest names found by cleanup paths | guest names without the payer segment | compute down, compute reap and env gc also resolve names with -dots- | a guest made before 0.2.0 | on | none (cleanup paths only) | proposed | none yet | RENAME-PLAN.md RN-0915 | Decision D05: so no guest is orphaned. No other path accepts old names. |
| F51 | Separate supervise overrides beside one fallback | DOT_BRIDGE_SUPERVISE_EFFORT (fallback of both) | lead override and session override | choice | medium | DOT_BRIDGE_LEAD_EFFORT, DOT_BRIDGE_WORKER_EFFORT (renamed by RN-0706) | built | released, dogfood, c10a | R registry.py:170, 185, 201 | v2 renamed one override onto the fallback (RT-07); fixed. |
<!-- /generated:fallback_table -->

## 2. Aliases (redundant spellings)

<!-- generated:alias_table -->
| Alias | Target | Surface | Disposition | Approved | Note |
| --- | --- | --- | --- | --- | --- |
| stats | analytics | cli_name | keep | yes |  |
| exec-recorder | exec proxy (recorder proxy after RN-1005) | cli_name | keep | yes | Spells the term exec recorder. |
| -V, --version | version | cli_name | keep | yes |  |
| serve --dots-only | --force-plane room | cli_name | rename | yes | Becomes serve --room-only (RN-0405). |
| --tool-set agents, --mcp-tool-set agents | --tool-set workers, --mcp-tool-set workers | cli_name | keep | yes | 0.2.1: accepted, never shown. Saved client entries and services of 0.1.x have it (RN-0203). new_names.TOOL_SETS. |
| the commands of 0.1.x: list, send, watch, environment, runtime, computer, cloudenv, workers, compute ls | their names after RN-1001 to RN-1006, RN-0601 and RN-0807 | cli_name | keep | yes | 0.2.1: accepted, never shown, because scripts of users have them. new_names.COMMANDS. |
| gateway --mode dots-only | room | cli_name | merge | yes | Decision D08: verified true duplicate (R gateway.py:56 maps dots-only to room). RN-0406. |
| cg_profile gateway.mode dots-only | room | config_key | merge | yes | Decision D08. The one-time migration writes room (RN-1606). |
| serve --rate-limit | --rate-limit-per-minute | cli_name | keep | yes |  |
| serve --max-body-mb | --max-body-mib | cli_name | keep | yes | Deprecated spelling of a unit; harmless; help must say MiB. |
| serve --access-log-file | --log-file | cli_name | keep | yes | Released only; add to the compute line at the merge. |
| tailnet --tailscale-oauth-file | --tailscale-credential-file | cli_name | keep | yes |  |
| DOT_BRIDGE_TS_OAUTH_FILE | DOT_BRIDGE_TS_CREDENTIAL_FILE | env_var | keep | yes |  |
| compute up --config | --config-name | cli_name | merge | yes | Decision D08: one argument, one dest (D cli.py:526). Both become --compute-configuration (RN-0603). |
| install-provider --local-catalog / --no-local-catalog | one dest | cli_name | keep | yes |  |
| cloud_env_offline | cloud_env_connecting (message text only) | error_code | rename | yes | Not a duplicate (RT-01): split per raise site into container_offline and dot_computer_offline (RN-0304). ERROR_ALIASES shares only the message text (R agent_spec.py:316-325). |
| timeout | timeout_error | error_code | keep | yes |  |
| request_timeout | timeout_error | error_code | keep | yes |  |
| cg_profile adopt | discover | cli_name | merge | yes | Decision D08: verified true duplicate ($script:CommandMap, CGP:142). RN-1605. |
| cg_profile ? | help | cli_name | keep | yes |  |
| analytics --group-by | analytics --by (different choices) | cli_name | keep | yes | Not a true alias: document both choice sets (IA H46). |
| <slug>@cloud | <slug>-cloud (container model alias) | cli_name | keep | yes | Older model suffix (R provider_bridge.py:98). An existing redundant path, documented (F47). |
<!-- /generated:alias_table -->

## 3. Other things that must stay

| Kept thing | Why it looks removable | Why it stays | Where |
| --- | --- | --- | --- |
| Refused choices: `gateway --fallback subagent` (to be `codex_worker`), `--worker-strategy worker_tool_create`, reserved `tunnel` SSH route, header worker tools value `dot_workspace` (to be `dot_cloud_computer`, R provider_bridge.py:2147) | Always refused | The refusal encodes a policy or a reserved slot; help explains it (rule `refused_choice_explained`, decision D10) | R gateway.py:62, 2081; R worker_plane.py:3986-3988; D compute_transport.py:21-23 |
| Display name `dot-bridge vm-pool N` of numbered worker configurations | Name uses a retired word | Persistent upstream objects: not renamed, so existing and new ones share the name and no old-name support is needed; their draft slots stay | R cloud_worker_env.py:68, 73 |
| Cleanup-path recognizer of guest names with `-dots-` | The payer segment is dropped (decision D05) | `compute down`, `compute reap` and `env gc` must still find guests made before 0.2.0, so nothing is orphaned. No other path accepts old names (F50) | D guest_kit/sizing.py:47-48, 62; D compute_lifecycle.py:375-380 |
| One-time migration of every renamed state file, stored field and saved key (update and first start, idempotent, with a backup) | Old names are retired | Running gateways, held slots and live leases must stay visible; afterwards only the new names exist | RENAME-PLAN.md section 6 |
| Both profile pool kinds (`member`, `workspace`) | Only one is documented | Hand-written pools of distinct workspaces exist | R profiles.py:379-387, 460-468 |
| The released `env` family beside `compute` | Overlaps with compute | Exec channel needs no SSH and no admission; the only no-shell path for agents today (MCP `env_*`) | R env_access.py; R mcp_stdio.py:2555-2630 |
| `env start` no-turn fork beside `env start --draft` | Draft is cheaper on slots | Different configuration and slot; the fork is the draft-busy alternative | R env_access.py:1316-1324 |
| Plain mode beside guest mode | Guest mode is the ruled default | Light jobs and engine-probe failures need plain mode | DESIGN.md:222, 316 |
| `pc_readonly` worker tools | Only on serve | A read-only shell on this PC with no container | R cli.py:1322-1330 |
| The room fallback | Room is serialized | The only allowed fallback for Dot worker refusals | R gateway.py:55-62 |
| Ephemeral guest nodes beside persistent ones | Persistent is the ruled default | Ephemeral is the code default today and the safer choice for throwaway guests | D compute_guest_tailnet.py:18-24 |
| Ruled-out or frozen deployments (`dbr-rendezvous-v0100`, podnet `a12dee32`) | Superseded | Rollback targets | DESIGN.md:286, 291 |
| `--tailscale-oauth-file`, `DOT_BRIDGE_TS_OAUTH_FILE` | Duplicates of the credential-file names | Existing setups use them | IA 10.2 |
| `stats`, `exec-recorder`, `-V` | Duplicates | Clean redundant spellings | IA 10.2 |
| Container model alias `<slug>-cloud` (and `<slug>@cloud`) beside `worker_tools=container`; room model prefix `dot:<Dot>` beside `--default-turn-route room` | Second ways to choose | Clients that cannot send options choose by model name (F47, F48; RT-05) | R catalog.py:130-186; R http_server.py:2751-2762; R provider_bridge.py:98 |
| `use --status` and `use --rollback` for Claude Code beside `use status` | Overlap | Every Claude option stays when `use claude` becomes `use bridge --client claude-code` (RN-1106) | R claude.py:36-49 |
| Lead and session effort overrides beside the supervise fallback | Look redundant | Setting the lead apart from the sessions needs both (F51; RT-07) | R registry.py:170, 185, 201 |
| Persistent configurations (no delete in the CLI) | Clutter | Deleting a configuration would drop its revisions and snapshot | R cli.py:872 |

## 4. Documentation gaps to close (all documentation or help tasks)

1. **Never documented anywhere:** worker turn route on forwarded gateways and how to switch it (F39), the `smp`
   kernel fallback (F12), `dot-bridge compute N` numbered compute configurations (F19), Tailscale SSH access as an
   admission bypass (F08, only D README and evidence), `ws-dial` (F15).
2. **Documented, but help is wrong or silent:** refused fallback value (F03), `worker_tool_create` (F26), base
   configuration fallback (F17), own-token default (F36), `--context-window` fallback maximum (F31), `pool add`
   (F19), `--plain` (F11).
3. **Documented on one line only:** podnet and persistent nodes (D), rendezvous and `bulk_route` (A). After
   merge-020 they must be documented together, with both defaults and their fallbacks.
4. **Code default differs from the ruling:** passt versus podnet (F04, dependency `podnet-default`), ephemeral versus
   persistent guest node (F10, `persistent-node-default`), and SSH route `auto` order: code tries portal first, then
   tailnet (D compute_admission.py:396-399, 1144-1155), while DESIGN.md:27 says prefer tailnet in auto (F05, RT-28).
   Both values or orders stay selectable after the flip.
5. **Never documented until v3:** container model alias (F47), room model prefix (F48), the worker tools header
   (F49).
6. **Missing on some surfaces:** `pc_readonly` on gateway configure and cg_profile (F37, RN-1901); MCP parity for
   env access (F24, RN-1902); `delegation wait` and `cancel` on the CLI (RN-1907).

## 5. How the checker keeps this true

- Every `[fallbacks]` row with status `built` names a setting. The checker looks the setting up in the runtime parser
  dump (or environment table, or cg_profile key list) and fails if it is gone (CHECKER-SPEC.md section 4.6).
- Every alias in the parser dump, `ERROR_ALIASES` and the environment table must have an `[aliases]` row; a `merge`
  row needs `approved = true` before the alias may disappear.
- Capability counts per tree (commands, options, choice values, MCP tools, fallbacks, aliases) are part of the
  baseline and may only go up, except by an approved merge.
- A new fallback, redundancy or alternate route gets an `[fallbacks]` row in the same commit; the docs check fails
  until the row exists and its "documented" field points at real text.
