# Naming rules

Stage: naming round 6 (spec v3). Date: 2026-12-19. These rules say how a concept in `terms.toml` becomes a name on
every surface. `CHECKER-SPEC.md` says how each rule is checked. The examples use proposed names.

## 1. Core rules

- **N1. One concept, one term; one term, one concept.** Every concept has a term id in the registry. Every spelling on
  every surface is derived from that id by section 2. A registered phrase (`[phrases]`) is a fixed compound of one
  term, never a second name for it.
- **N2. Plain English.** No codenames (Orbit), no plane numbers, no module names in user text. Upstream jargon
  (`aeon_child`, ASB, `chatgpt_account_id`) appears only in code font (or quotes in CLI help), after the canonical term.
- **N3. Qualify overloaded nouns.** These never stand alone in our text: account (retired), route, relay, session,
  pool, home, window, owner, provider, node, host, environment, backend, machine, Codex. Use the qualified term:
  turn route, SSH route, portal relay, MCP session, profile pool, profile home, context window, owner process, model
  provider, guest node, gateway host, Codex CLI. Bare "handle" is allowed only in a sentence that already names the
  lease.
- **N4. Name the layer.** A bridge object gets a bridge word: lease, lease handle, slot, profile gate, profile queue,
  cooldown, admission, compute record, owner lock. A service object keeps the service word: thread, fork, onboarding
  draft, draft, configuration, snapshot, container. Never cross them: a refusal of a bridge lock is never named with
  a service word, and the reverse.
- **N5. A name holds one concept.** A variable, field or flag named `worker` never holds a lease handle. No name says
  `account`.
- **N6. Evidence is not rewritten.** Ledgers, friction logs, raw results and research notes keep their words. New
  entries use the registry. The checker reports old words there as info only.
- **N7. Upstream literals stay at the boundary.** Proto fields, API paths, auth claims, headers and upstream display
  names keep their spelling where they cross the boundary (section 10). Local variables that hold them use our words
  (`workspace_id = creds.account_id`).
- **N8. Rename, never remove.** A rename keeps every behaviour, value, default, fallback, route, option and redundant
  path. Old names get no alias and no reader. On-disk names are migrated once (on `update` and first start,
  idempotent, with a backup). The only old-name recognizer is the guest-name match in the cleanup paths (decision
  D05). Only verified true duplicates merge (decision D08; `RENAME-PLAN.md` section 1).
- **N9. No resource is named after a Dot.** A lease class, enum value or guest-name segment never says Dot or dots;
  the capacity axis is named by launch path (`draft`, `build_draft`, `fork`, `codex_cloud_task`, `local_wsl`;
  decision D05). "Dot capacity" is not a term.

## 2. How a term becomes each surface form

Take a term with id `foo_bar` and canonical prose "foo bar". The registry records the real forms in `forms`, from the
closed key list `[checker].forms_keys`; the validator rejects any other key.

| Surface | Form | Example |
| --- | --- | --- |
| Prose (help, MCP text, docs, skills) | "foo bar"; capitals only for proper nouns (Dot, Codex CLI, ChatGPT Desktop, Codex Cloud, Claude Code, Claude Desktop, Tailscale, Local Work, PC, Windows user) | "container fork slot" |
| CLI command family | `foo-bar`, a singular noun from the term id | `compute`, `configuration`, `profile-pool`, `forwarded-gateway` |
| CLI subcommand of a subject | `<family> <subject>` for a part of the family's subject | `dot cloud-computer`, `compute guest` |
| CLI verb | an existing verb, or one from the closed list for new commands (section 3.2) | `compute up`, `configuration bake` |
| Top-level verb | only for acts on the bridge itself or client wiring | `install`, `update`, `doctor`, `serve`, `mcp`, `use` |
| Long option | `--foo-bar` (lower kebab case) | `--ssh-route`, `--worker-tools` |
| Choice and enum value | `foo_bar`, identical on every surface; numbers, upstream slugs and existing values (`claude-code`, `claude-desktop`, `loopback-anon`, baselined) exempt; new values are snake case | `dot_worker`, `pc_readonly`, `profile_gateway`, `4` |
| Guest-name segment | the lease class value with `_` as `-` (a hostname has no underscores) | `draft`, `codex-cloud-task` |
| MCP tool | `<registered prefix>_<registered action>` | `worker_spawn`, `env_exec`, `dot_cloud_computer_status` |
| MCP field and JSON field | `foo_bar`; ids `foo_bar_id`; digests `foo_bar_digest`; counts `foo_bar_count`; times `foo_bar_at`; durations `foo_bar_s` | `workspace_digest`, `ssh_route_chosen` |
| Error code | `<registered prefix>_<condition>`, one code per raise-site family | `lease_ended`, `slot_busy`, `service_capacity_refused` |
| Python module | `foo_bar.py`, or `<family>_<term>.py` | `dot_worker_set.py`, `compute_inventory.py` |
| Python class, function, constant, variable | `FooBar`, `verb_foo_bar`, `FOO_BAR`, `foo_bar` | `DotWorkerSet`, `TURN_ROUTES` |
| Environment variable | `DOT_BRIDGE_FOO_BAR`; suffix `_FILE`, `_URL`, `_DIR` by type | `DOT_BRIDGE_FORK_CREATION_SLOTS` |
| State file or folder | `foo-bar.json` (kebab case) in profile state or shared state | `D/profile-gate.json` |
| cg_profile command | lower case; kebab compounds allowed | `model-provider` |
| cg_profile parameter | `-FooBar` | `-ProfilesFile`, `-OwnToken` |
| cg_profile JSON key | `fooBar`; nested keys under their object | `gateway.defaultTurnRoute`, `workerEffort` |
| HTTP header | `x-dot-bridge-foo-bar` | `x-dot-bridge-turn-route` |
| Relay protocol header | `X-Dot-Foo-Bar` (baked into the portal relay; a rename needs a rebake) | `X-Dot-SSH-Target` |
| Skill | `dot-bridge-<area>` or `cg-profile` | `dot-bridge-compute` |

## 3. CLI surfaces

### 3.1 Nouns

- A command family is named after the term it acts on (`configuration`, `profile-pool`, `delegation`). The family
  name is singular.
- A family that acts on another term's objects says so in its first help sentence (for example `compute list` also
  lists Dot workers and gateways).
- Positional arguments are named for what they hold: `lease` (metavar `LEASE`) accepts the lease handle, the guest
  name or NAME.dbr, and its help says so (decision D06); `ssh_target` holds an SSH destination; never `selection` for
  a count.

### 3.2 Verbs

- Closed list for **new** command paths: list, show, status, create, add, remove, update, bake, verify, select, start,
  stop, up, down, run, send, wait, cancel, close, adopt, probe, exec, read, write, ls (a directory only), push, pull, gc,
  reap, checkpoint, attach, ssh, proxy, plan, join, leave, configure, install, uninstall, serve, wake, recreate, pause,
  resume, restart, kill, extend.
- Existing command paths are not judged by the list; the inventory check (CHECKER-SPEC.md section 4) holds them.
- A verb never reuses a resource noun: "draft" is never a verb (use bake or update).
- `list` lists resources of the family; `ls` lists a directory.

### 3.3 Options

- One option name means one thing across all commands. Where a word had several meanings, each meaning gets its own
  option (`--lease`, `--worker`, `--dot-cloud-computer`, `--pc`; `--client`; `--bind`, `--ssh-target`;
  `--ignore-recorded-limit` beside `--force` for overwrite).
- `--allow-foo` for any opt-in that spends Codex credits or widens access (`--allow-codex-credits`,
  `--allow-file-write`, `--enable-destructive-tools` stays as it is).
- `--no-foo` for a negation of a default-on behaviour.
- `--foo-file`, `--foo-url`, `--foo-dir`, `--foo-seconds`, `--foo-mib` name the unit or type.
- Mutually exclusive targets are one argparse group.
- A shared argument uses the registry template (`[[shared_arg]]`), with `{choices}` rendered from that parser's own
  choices. A template never lists a value the parser does not offer.

### 3.4 Choices

- Choice values come from one `[enums]` row and are spelled the same in CLI choices, MCP enums, JSON and config.
- A value the code refuses stays offered. Its help says "reserved: refused until built" or "always refused: POLICY".
- A default is named in help; a changed default names the kept alternative and how to select it.

## 4. MCP tools and arguments

- Tool name: `<prefix>_<action>`, both registered (`[checker].mcp_prefixes`, `[checker].mcp_actions`). The prefix is
  a term id or a registered short subject (`env` = env access, `bridge` = the bridge's own state).
- A tool with a CLI partner has the CLI path with spaces as underscores (`compute up` / `compute_up`), unless
  `[commands].mcp` names another. When the scopes differ, both first sentences say so: CLI `dot-worker list` covers
  every Dot worker of the profile across processes; MCP `worker_list` covers the named workers of one MCP session.
- Tool sets: `workers`, `full`, `legacy` (HTTP), `compute` (proposed). Each has its own server instructions
  (`[shared_texts]`).
- Fields: snake case, from term forms; one field per concept (`prompt` everywhere, `turn_route`, `worker_tools`,
  `file_access`, `lease`, `live_read`).
- MCP text calls the human "the user", because MCP clients do; docs and CLI help say operator or you.

## 5. Error codes

- `<registered prefix>_<condition>`. Prefixes are listed in `[checker].error_prefixes`; generic codes in
  `[checker].error_generic`. The condition list is advisory for new codes; existing codes are baselined.
- One code, one recovery text (today eight codes have two texts, rule `one_recovery_text`).
- Split a code per raise site before naming it, whenever its sites belong to different terms (decision D12):
  `cloud_env_expired` becomes `lease_ended` (lease rows), `worker_container_ended` (a container Dot worker's
  container) and `container_ended` (the service ended it); `cloud_env_busy` becomes `slot_busy`, `cooldown_active`,
  `service_capacity_refused`, `worker_capacity_busy` and `container_admission_retry_exhausted` (RN-0301-RN-0308).
- A code whose remaining causes are one term's carries a `cause` field from an enum (`slot_busy` with `slot_held`,
  `lock_contention`, `lease_check`, `configuration_has_draft`, `stop_unverified`).
- A bridge refusal never takes a service word, and a service refusal never takes a bridge word (rule N4): a missing
  lease row is `lease_ended`, a held slot is `slot_busy`, and the service's capacity refusal is
  `service_capacity_refused`.

## 6. JSON fields

- Only our output is checked: declared output shapes (doc_spec, compute/1) and golden fixtures of read-only commands.
  Request bodies to backend-api or the ASB API keep upstream names.
- No bare `backend`, `plane`, `route`, `account`, `mode`, `managed`, `node`, `config`: use `turn_route`, `ssh_route_*`,
  `workspace_digest`, `member_digest`, `lease_class`, `ssh_target`, `tailnet_node`,
  `configuration`.
- A stored field rename needs a migration (N8).

## 7. Help text

- **H-R1.** The first sentence says what the command does to what.
- **H-R2. Limits name their kind.** "Bridge limit: at most N THING per SCOPE. Change it with SETTING." (or "fixed"),
  "Service limit (measured DATE): ..." or "Service limit (not measured): ...". Scope words: member, workspace,
  profile, configuration, MCP session, Windows user, gateway. Never "account".
- **H-R3. Credits.** A command that can start a model turn or a container says one of: "Spends Dot credits.",
  "Spends Codex credits; needs --allow-codex-credits.", "Spends the credits of its turn route (Dot credits by
  default).", or, for a lease, "Runs no model turn, so no model tokens; container time against a quota is not
  measured." Never "spends no credits" for a lease: only model tokens were measured (RT-04). "Spends no Dot credits
  and no Codex credits." stays for commands that start no container (listings, echo).
- **H-R4. Resources.** A command that creates a cloud resource names it (fork, draft, container, guest, guest node,
  worker node, configuration), says where it is listed, and names the command that removes it.
- **H-R5. Every option has help.** Choices list each value and the default.
- **H-R6. Refused and reserved values stay offered** and say what happens.
- **H-R7. Defaults and fallbacks.** State the default; name the kept fallback and how to select it.
- **H-R8. Shared arguments use the template** of their `[[shared_arg]]` row, rendered per parser.
- **H-R9. Cross-references add to a description.** "Same as serve --x." alone is not help.
- **H-R10. Truth before rename.** Help that states a scope after fix #5 waits for it; until then it says "per
  workspace on this Windows user".

## 8. Identifiers, environment variables and files

- Python and PowerShell identifiers are checked as word tokens (snake, kebab, camel and Pascal case split), so
  `managed_slot`, `DotsWsClient` and `$script:ManagedEnv` are seen.
- Bridge-owned environment variables start with `DOT_BRIDGE_`; rows of `registry.ENVIRONMENT` marked upstream are
  exempt (CODEX_*, CLAUDE_*, ANTHROPIC_*, OPENAI_*, proxy and CA variables, XDG_*, GIT_*, TMUX, SSH_AUTH_SOCK, HOME);
  RDV_* belong to the separate rdv.py operator tool. Variables the bridge sets for its own child (rendezvous) are
  still bridge-owned.
- One setting has one stem across flag, environment variable, cg_profile key, config key and JSON field
  (`[settings]`); `validate.py` checks it, and an exception needs `stem_exception` with a reason.
- A rename target must not already exist (`[inventory]`, or another row's old name); `validate.py` checks it (RT-07).
- State files are kebab case. Owner locks end in `.owner`; slot locks in `.lock` or a slot-named `.json`.
- Profile state is `$CODEX_HOME/.dot_bridge` (path key D); shared state is `~/.dot_bridge`. Never say "the .dot_bridge
  folder" alone.

## 9. Contexts where a word is allowed

| Context | What is matched | Rules applied |
| --- | --- | --- |
| prose (help, MCP text, skills, docs, cg_profile messages) | paragraph text minus code spans, URLs, paths and upstream literals | phrase bans, retired words, limit, credit and resource rules |
| mention (code font in Markdown; quoted names in help) | the exact identifier | identifier rules only; a retired identifier fails only after its rename is applied |
| identifier (our code names, JSON keys, flags, env vars, state files) | word tokens | retired tokens (with allowed neighbours), banned tokens, inventory |
| string literal that is not registered output | nothing | skipped |
| upstream (`wire.py` tables, request builders, `[upstream]` literals) | nothing | allowed |
| evidence (ledgers, results, friction logs) | anything | info only; never edited |
| registry docs (`t57/naming/**`) | text outside code spans, quotes and allow blocks | info only |

Allow markers (each needs a reason; markers are counted and baselined):

- Python or PowerShell line: `# naming: allow <rule-or-word> -- <reason>`.
- Markdown block: `<!-- naming: allow <word> -- <reason> -->` before the block, or `<!-- naming: off -- <reason> -->`
  ... `<!-- naming: on -->` around a table that lists retired words.

## 10. Upstream-reserved words and literals

These belong to OpenAI, Codex CLI, Claude Code, Tailscale, Cloudflare, or to an operator ruling. Code keeps them;
checks never flag them. Our prose names the upstream object with the "Our term" column.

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

Upstream words that are also English, and how we write them:

| Upstream word | Upstream meaning | How we write it |
| --- | --- | --- |
| environment | ASB `environment_id` (a container); the Dot's `/tbo/{dot}/environment` (the Dot cloud computer); Codex Cloud's own word for a configuration | container, Dot cloud computer, configuration; the upstream word only in code font |
| managed | the fork request field; `ResumeManagedEnvironment`; Claude Code managed settings | never in our prose |
| worker | the Dot's own upstream threads | source thread |
| computer | any computer linked to a Dot | Dot computer (linked PC, Dot cloud computer, Local Work host) |
| onboarding draft | `CreateOnboardingDraft` result | onboarding draft; draft (no thread); build draft (thread) |
| Prewarm | a thread creation origin (Codex workers, prewarm_dot Dot workers, the prewarm source seed) | the worker strategy or seed policy that uses it |
| subagent | native child agents of an agent runtime | subagent (never a Codex worker) |
| Worker (capital W) | Cloudflare Worker | "Cloudflare Worker" in full, or rendezvous relay |
| device, tag, DERP | Tailscale | tailnet node, tag, DERP relay |
| `agent` | the container's Linux login | "the `agent` login" |

## 11. Adding a name

1. Add or extend the `[[term]]` (or a `[phrases]` row for a compound) with definition, owner, needs, relations and
   forms from the closed list. Add `[confusables]` pairs.
2. If it adds surface, add `[enums]`, `[settings]`, `[commands]`, `[fallbacks]` or `[aliases]` rows, and a
   `[renames]` row for anything it replaces.
3. Run `python -I checks/validate.py terms.toml --docs .`. It fails if any banned or retired pattern flags the new
   canonical, definition, forms, enum values, help texts or rename targets (self-ban), if a `say` id does not resolve,
   or if a generated doc section drifts.
4. Run `python -I checks/gen_docs.py terms.toml --write .` and commit the registry and the docs together.
