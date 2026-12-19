# Rename plan

Stage: naming round 6 (spec v3). Date: 2026-12-19. A plan only: nothing here has been applied.

## 1. The rules (operator rulings 2026-12-19)

- **No backward compatibility for names.** No aliases, no legacy readers, no deprecation shims, no "reader kept
  forever". Users and agents switch to the new docs. Old names are dropped in the release that renames them.
- **Never remove a capability.** A rename changes a spelling. Every behaviour, value, default, fallback, route,
  option, redundant path and output field stays, and each one is documented (NO-REMOVAL.md).
- **State migrates once.** A renamed state file, stored JSON field or saved cg_profile key gets a one-time migration
  that runs on `update` and on first start: idempotent, with a backup beside the file, never dropping a value.
  Afterwards the old name is gone. Without it `gateway stop` cannot find a running profile gateway, held slots
  vanish, leases that point at live containers become invisible to `env gc` and `compute reap` (cloud cost), and a
  saved `gateway.fallback = room` silently becomes `none` (decision D04).
- **One exception for cleanup.** Guest names lose their payer segment (decision D05). `compute down`, `compute reap`
  and `env gc` still recognize names made before 0.2.0, so no guest is orphaned. Nothing else accepts old names.
- **True duplicates merge; others split.** Decision D08 merged three verified duplicates (`gateway --mode
  dots-only`, `compute up --config`/`--config-name`, `cg_profile adopt`). `cloud_env_offline` is not a duplicate and
  is split per raise site (RN-0304). `serve --dots-only` stays as `serve --room-only`.
- **Refused choices stay offered** with help that says why (decision D10).
- **Error codes split per raise site** before they are named (decision D12, Q3).
- **Additive gap fills are listed too** (group G19), including the required compute-only work (COMPUTE-ONLY.md R1-R3).

## 2. Order of work (decision D14)

Help-truth fixes for today's commands ship first as a 0.1.x patch. **Every rename ships in 0.2.0**, together with the
compute-only work, on one branch made by merging the compute line first.

| Order | Step | Branch | Waits for | Check level |
| --- | --- | --- | --- | --- |
| 1 | G01 truthful help, MCP text, docs and skills with today's names, true per release line (released `compute` has only `ls`, RT-06) | main as 0.1.17; the compute-line texts on compute-dogfood | nothing | focused checks (0.1.x rule) |
| 2 | merge-020: compute-dogfood (with bcbe3558, b2f07cdb, a4c2219e) and c10a into `release/0.2.0` | release/0.2.0 | G01 | full suite on the merged branch |
| 3 | G15 one-time migration framework and the state renames | release/0.2.0 | merge-020 | full suite plus migration tests |
| 4 | G03 error codes (split per raise site); G14 identifiers | release/0.2.0 | error-site-audit | full suite |
| 5 | G04 turn route; G05 worker tools and strategies | release/0.2.0 | golden-fixtures; G15 steps for stored keys | full suite |
| 6 | G06 configuration family; G07 global flags and env vars; G13 file root | release/0.2.0 | merge-020 | full suite |
| 7 | G08 env access targets, lease fields, slot holds, `compute ls` to `compute list` | release/0.2.0 | G15 step for lease rows | full suite |
| 8 | G02 MCP tools and fields (D01 approved) | release/0.2.0 | golden-fixtures | full suite |
| 9 | G10 Dot family and dot-worker (D02 approved) | release/0.2.0 | merge-020 | full suite |
| 10 | G11 serving; G12 delegation, project session, fleet | release/0.2.0 | merge-020 | full suite |
| 11 | G09 compute line names (lease class, guest name, LEASE) | release/0.2.0 | merge-020 | full suite |
| 12 | G16 cg_profile | release/0.2.0 | G04, G05 (same values) | cg_profile tests |
| 13 | G17 skills, shared texts, operator CLAUDE.md lines (section 9) | release/0.2.0 | G02, D07 | installed copy compare |
| 14 | G18 after fix #5 | release/0.2.0 | fix-5 | full suite plus a two-member live drill |
| 15 | G19 additive gap fills and compute-only R1-R3 | release/0.2.0 | per row (fix-3, podssh-road) | full suite plus the live pass tests of COMPUTE-ONLY.md section 5 |

0.2.0 is released only when every row above is done. The registry `order` field of `[rename_groups]` follows this
table.

## 3. What every rename commit must show

1. The registry row's `status` moves to `applied` in the same commit as the code (rows of decided decisions are
   already `confirmed`).
2. The parser dump, MCP listing, error-code table, environment table and state-file table differ from the previous
   commit **only** by the renamed names (CHECKER-SPEC.md section 4: inventory diff).
3. The old spellings are absent from every surface except evidence files, the one-time migration code, the guest-name
   recognizer of the cleanup paths, and upstream literals.
4. Generated docs are regenerated: README from `reference.py`, `recipes.py`, `agent_spec.py`; the naming docs with
   `checks/gen_docs.py --write`.
5. A state or key rename has its migration step and a test that reads the old name, writes the new one, keeps a
   backup, runs twice with the same result, and never drops a value.
6. No capability count goes down: commands, options, choice values, MCP tools, fallbacks, aliases (except the
   approved merges) are at least as many as before.
7. Help texts of `checks/help_audit.toml` ship with the latest rename in their `requires` list; a finding with no
   `requires` is a G01 (0.1.x) text (RT-16).

## 4. Files each group touches

Paths are relative to `scripts/dot_bridge/src/dot_bridge` unless shown otherwise. Every group also regenerates
`scripts/dot_bridge/README.md` and updates tests and fixtures under `scripts/dot_bridge/tests`.

| Group | Main files |
| --- | --- |
| G01 | `cli.py`, `gateway.py`, `fleet.py`, `env_access.py`, `agent_spec.py`, `mcp_stdio.py`, `reference.py`, `recipes.py`, `cloud_env.py`, `capabilities.py`, `acceptance.py`, `cloud_worker_env.py` (Codex app texts), compute-line `cli.py` and `compute_*.py`, `skills/*/SKILL.md`, `scripts/cg_profile/cg_profile.ps1`, `scripts/cg_profile/README.md` |
| G02 | `agent_spec.py`, `agents.py`, `mcp_stdio.py`, `doc_spec.py`, `http_server.py`, `capabilities.py`, `reference.py` |
| G03 | See the generated G03 file list below. |
| G04 | `gateway.py`, `http_server.py`, `provider_bridge.py`, `acceptance.py`, `cli.py`, `delegate.py`, `sessions.py`, `usage_sources.py`, `analytics.py`, `network_health.py`, `scripts/cg_profile/cg_profile.ps1` |
| G05 | `worker_plane.py`, `gateway.py`, `cli.py`, `registry.py`, `provider_bridge.py`, `cloud_env.py`, `scripts/cg_profile/cg_profile.ps1` |
| G06 | `cloud_worker_env.py`, `cli.py`, `registry.py` |
| G07 | `cli.py`, `registry.py`, `supervise.py`, `agents.py`, `install_mcp.py`, `worker_plane.py`, `gateway.py`, `fleet.py`, `doctor.py`, `mcp_probe.py`, `compute_rendezvous.py` |
| G08 | `env_access.py`, `container_lock.py`, `cli.py`, `mcp_stdio.py`, `agents.py`, `worker_plane.py`, `owned_compute.py` |
| G09 | `cli.py`, `compute_admission.py`, `compute_lifecycle.py`, `compute_session.py`, `compute_guest.py`, `compute_transport.py`, `owned_compute.py`, `guest_kit/` (sizing.py), `cloud_worker/relay/main.go` (rebake), `compute_rendezvous.py` |
| G10 | `cli.py` (Dot commands, workers, environment, runtime, computer, exec), `headless.py`, `exec_*.py` |
| G11 | `profiles.py`, `pool.py`, `gateway.py`, `cli.py`, `claude.py`, `remote_mcp.py`, `provider_bridge.py`, `install_mcp.py`, `analytics.py` |
| G12 | `delegate.py`, `cli.py`, `fleet.py`, `scripts/cg_profile/cg_profile.ps1` |
| G13 | `workspace.py`, `workspace_exec.py`, `workspace_path.py`, `workspace_turn.py`, `agents.py`, `cli.py`, `registry.py` |
| G14 | module and class renames listed in the table; imports across the package |
| G15 | a new one-time migration module (called by `update` and on first start), `registry.py` (FILES), `container_lock.py`, `dot_limits.py`, `gateway.py`, `worker_plane.py`, `profiles.py`, `env_access.py`, `analytics.py`, `cloud_worker_env.py`, `affinity.py`, `hedge.py`, `install_mcp.py`, `fleet.py` |
| G16 | `scripts/cg_profile/cg_profile.ps1`, `scripts/cg_profile/README.md`, `skills/cg-profile/SKILL.md` |
| G17 | `skills/*`, installed copies under the user skills folder (by `install-skill`), `capabilities.py`, `scripts/cg_profile/README.md`, client CLAUDE.md and AGENTS.md blocks written by install-skill. The operator's global CLAUDE.md: section 9 (operator approves; the bridge never edits this file) |
| G18 | `container_lock.py`, `env_access.py`, `agents.py`, `registry.py`, help and skill texts |
| G19 | `cli.py`, `mcp_stdio.py`, `doc_spec.py`, `compute_admission.py`, `compute_session.py`, `compute_transport.py`, `guest_kit/`, `scripts/cg_profile/cg_profile.ps1`; PodUtils/podssh (road and host-key patch) |

## 5. Every replacement, by group

Generated from `[renames]` in `terms.toml`. "Requires" names a dependency from `[dependencies]` (fix-3, fix-5,
merge-020, relay-rebake, increments, golden-fixtures, podssh-road, error-site-audit). "One-time migration" names the
step that rewrites the stored name once.

<!-- generated:rename_tables -->
### G01. Truthful help, MCP text, docs and skills, with today's names, true per release line (no identifier changes)

Branch: main as a 0.1.x patch; the compute-line texts on compute-dogfood, shipping with 0.2.0.

| Id | Surface | From | To | Requires | One-time migration | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| RN-0101 | cli_help | Inspect compute owned by this profile. | List this profile's leases and the other cloud resources and bridge records it can see.; Create, reach, inspect and remove compute leases: drafts with a guest by default. They run no model turn, so no model tokens; container time against a quota is not measured. |  |  | split per raise site; True per release line (RT-06): the released line's compute has only ls (R cli.py:513-517), so it gets the first text; the compute line (D cli.py:514-592) gets the second. Turns on rule credits_statement for the compute line. |
| RN-0102 | cli_help | Profiles share one managed fork per account. | Bridge limit: one container fork at a time per workspace on this Windows user; the profile gate also applies. |  |  | R cli.py:1326-1327. Truthful before fix #5. |
| RN-0103 | prose | The bridge reserves one managed fork slot per account. All its profiles share it. | Bridge limit: one container fork at a time per workspace, among the profiles of one Windows user on this PC. Measured 2026-12-19: the service ran 2 forks per member and 4 at once. |  |  | R README:1086; R cloud_env.py:12; R recipes.py:302. |
| RN-0104 | mcp_text | For Dot delegation only. | For Dot workers, and Codex workers when this server allows Codex credits. |  |  | R agent_spec.py:586. Full text: [shared_texts] server_instructions_workers. |
| RN-0105 | mcp_text | 2 forks/profile across processes. | Bridge limit: 2 fork creations at once per profile across processes (DOT_BRIDGE_FORK_CONCURRENCY). |  |  | R agent_spec.py:593. |
| RN-0106 | mcp_text | agent_list: 8 running workers max. | Bridge limit: 8 running workers per MCP session (fixed). |  |  | R agent_spec.py:592; IA H71. |
| RN-0107 | cli_help | Codex app; Dot Desktop; Codex Desktop | ChatGPT Desktop; ChatGPT Desktop; ChatGPT Desktop |  |  | Text only (decision D03). R and D carry 6, 3 and 24 hits in src and README, for example R cli.py:1356 ('Dot Desktop API'), 1420; R cloud_worker_env.py:777-808 ('in the Codex app'); R acceptance.py:7, 508. |

### G15. One-time migration framework, state paths and stored fields (update and first start, idempotent, with a backup)

Branch: release/0.2.0 (after merge-020). Waits for: merge-020.

One-time migration steps shared with other groups: migrate_slot_hold_fields.

| Id | Surface | From | To | Requires | One-time migration | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| RN-1501 | state_path | ~/.dot_bridge/compute/{account}/ | ~/.dot_bridge/slots/workspace-{workspace_digest}/ |  | migrate_slot_root | Decision D04. Durable slots are never released by a timer, so held slots move; nothing is dropped. Folders carry their kind (RT-20). |
| RN-1502 | state_path | ~/.dot_bridge/accounts/dot_worker_limit.json | ~/.dot_bridge/members/dot-worker-limit.json |  | migrate_dot_worker_limit_records | Resolve parent and refusal code before moving the per-member file. Block unequal occupied destinations. |
| RN-1503 | state_path | D/managed-container.json; D/managed-container.json.mutex | D/profile-gate.json; D/profile-gate.json.mutex |  | migrate_profile_gate |  |
| RN-1504 | state_path | ~/.dot_bridge/compute/{account}/{slot}/managed-container.json | ~/.dot_bridge/slots/workspace-{workspace_digest}/{slot}/container-fork-slot.json or draft-slot.json |  | migrate_slot_root |  |
| RN-1505 | state_path | ~/.dot_bridge/compute/{account}/{slot}/cloud-cooldown.json; D/cloud-cooldown.json | ~/.dot_bridge/slots/workspace-{workspace_digest}/{slot}/cooldown.json; D/cooldown.json |  | migrate_slot_root |  |
| RN-1506 | state_path | D/managed.json; D/managed-token.txt | D/profile-gateway.json; D/profile-gateway-token.txt |  | migrate_profile_gateway_record | Records of a running profile gateway: gateway stop must still find it. |
| RN-1507 | state_path | D/workers/fork-slot-{index}.lock | D/workers/fork-creation-slot-{index}.lock |  | migrate_fork_creation_slots |  |
| RN-1508 | state_path | D/orbit_daily_limit.json | D/room-daily-limit.json |  | migrate_room_daily_limit | Resolve the profile-root daily-limit file independently of the member-scoped worker refusal. Block unequal occupied destinations. |
| RN-1509 | state_path | D/dot-pools.json | D/profile-pools.json |  | migrate_profile_pools |  |
| RN-1510 | state_path | D/workers/managed-owner.json | D/workers/container-owner.json |  | migrate_container_owner |  |
| RN-1511 | json_field | account (lease row); compute_account (fork receipt); account_slot (compute inventory) | workspace_digest; workspace_digest; slot_scope_digest |  | migrate_lease_rows | Keep workspace_digest; member_digest is added beside it by fix #5 (RN-1804). Nothing is replaced. |
| RN-1512 | json_field | account (analytics); --by account | member_digest or profile_pool_id; --by member |  | migrate_analytics_records | Today the field holds member digests or pool ids (R http_server.py:3049); the new fields say which. Use writer provenance to distinguish member digest from pool ID. Block ambiguous historical rows and preserve both inputs. |
| RN-1513 | json_field | account (D/cloud-snapshot.pending); worker (D/cloud-snapshot.pending) | workspace_digest; lease |  | migrate_bake_receipt | RT-08. R cloud_worker_env.py:1621-1630; R registry.py:902. The worker key holds a lease handle. A pending bake's build draft must still be confirmed or cleaned up. Rename worker only in pending bake records. Keep both lease and worker in rendezvous JSONL. |
| RN-1514 | json_field | account (D/cloud-readiness.json); managed (D/cloud-readiness.json) | workspace_digest; container |  | migrate_configuration_readiness | RT-08. R cloud_worker_env.py:1207-1222. The key offline stays (offline configuration). |
| RN-1515 | json_field | health(account TEXT PRIMARY KEY) (affinity database) | health(profile_pool_health_key TEXT PRIMARY KEY) |  | migrate_affinity_health | N1, N3, N5. The pool member_key selects a workspace digest or a member digest. G15 backs up the database and renames the column once in a transaction. Preserve key bytes, quarantine and retry data. Verify health lookup and reauthentication in both modes, including two members of one workspace. |
| RN-1516 | json_field | account (hedge records) | member_digest |  | migrate_hedge_records | RT-08. R hedge.py:40-42, 84: the value is a member digest. Ledger rows' plane is RN-0408. |
| RN-1517 | json_field | account (D/setup-cloud.json) | workspace_digest |  | migrate_setup_stamp | RT-08. R install_mcp.py:1085-1129: sha256 of the auth account_id, which is the workspace id. |
| RN-1518 | state_path | D/workers/managed.lock | D/workers/container-worker.lock |  | migrate_lock_names (lock files hold no data; update stops gateways first) | RT-08. R registry.py:866-867; worker_plane.py:1963, 2104, 2214: serializes container Dot worker allocation and cleanup. |

### G03. Error codes and error classes, split per raise site

Branch: release/0.2.0 (after merge-020). Waits for: merge-020, error-site-audit.

Files covered by this group:

- `installed:skills/dot-bridge-cloud/SKILL.md`
- `installed:skills/dot-bridge-operator/SKILL.md`
- `installed:skills/dot-bridge/SKILL.md`
- `scripts/dot_bridge/README.md`
- `scripts/dot_bridge/src/dot_bridge/agent_spec.py`
- `scripts/dot_bridge/src/dot_bridge/agents.py`
- `scripts/dot_bridge/src/dot_bridge/analytics.py`
- `scripts/dot_bridge/src/dot_bridge/asb.py`
- `scripts/dot_bridge/src/dot_bridge/cli.py`
- `scripts/dot_bridge/src/dot_bridge/cloud_env.py`
- `scripts/dot_bridge/src/dot_bridge/cloud_worker_env.py`
- `scripts/dot_bridge/src/dot_bridge/compute_admission.py`
- `scripts/dot_bridge/src/dot_bridge/compute_checkpoint.py`
- `scripts/dot_bridge/src/dot_bridge/compute_draft.py`
- `scripts/dot_bridge/src/dot_bridge/compute_errors.py`
- `scripts/dot_bridge/src/dot_bridge/compute_guest.py`
- `scripts/dot_bridge/src/dot_bridge/compute_guest_bake.py`
- `scripts/dot_bridge/src/dot_bridge/compute_guest_tailnet.py`
- `scripts/dot_bridge/src/dot_bridge/compute_keys.py`
- `scripts/dot_bridge/src/dot_bridge/compute_lifecycle.py`
- `scripts/dot_bridge/src/dot_bridge/compute_rendezvous.py`
- `scripts/dot_bridge/src/dot_bridge/compute_session.py`
- `scripts/dot_bridge/src/dot_bridge/compute_transport.py`
- `scripts/dot_bridge/src/dot_bridge/container_lock.py`
- `scripts/dot_bridge/src/dot_bridge/doc_contract.json`
- `scripts/dot_bridge/src/dot_bridge/docs.py`
- `scripts/dot_bridge/src/dot_bridge/dots_workers.py`
- `scripts/dot_bridge/src/dot_bridge/env_access.py`
- `scripts/dot_bridge/src/dot_bridge/errors.py`
- `scripts/dot_bridge/src/dot_bridge/http_server.py`
- `scripts/dot_bridge/src/dot_bridge/input_archive.py`
- `scripts/dot_bridge/src/dot_bridge/input_staging.py`
- `scripts/dot_bridge/src/dot_bridge/mcp_stdio.py`
- `scripts/dot_bridge/src/dot_bridge/owned_compute.py`
- `scripts/dot_bridge/src/dot_bridge/pool.py`
- `scripts/dot_bridge/src/dot_bridge/provider_bridge.py`
- `scripts/dot_bridge/src/dot_bridge/redaction.py`
- `scripts/dot_bridge/src/dot_bridge/reference.py`
- `scripts/dot_bridge/src/dot_bridge/registry.py`
- `scripts/dot_bridge/src/dot_bridge/rescue.py`
- `scripts/dot_bridge/src/dot_bridge/result_files.py`
- `scripts/dot_bridge/src/dot_bridge/tailnet_worker.py`
- `scripts/dot_bridge/src/dot_bridge/upstream.py`
- `scripts/dot_bridge/src/dot_bridge/usage_report.py`
- `scripts/dot_bridge/src/dot_bridge/worker_plane.py`
- `scripts/dot_bridge/tests/test_acquisition_diagnostics.py`
- `scripts/dot_bridge/tests/test_cloud_env.py`
- `scripts/dot_bridge/tests/test_cloud_review.py`
- `scripts/dot_bridge/tests/test_cloud_worker_env.py`
- `scripts/dot_bridge/tests/test_compute_config.py`
- `scripts/dot_bridge/tests/test_compute_draft.py`
- `scripts/dot_bridge/tests/test_compute_evidence.py`
- `scripts/dot_bridge/tests/test_compute_publication.py`
- `scripts/dot_bridge/tests/test_compute_rendezvous.py`
- `scripts/dot_bridge/tests/test_compute_routes.py`
- `scripts/dot_bridge/tests/test_concurrency_lifecycle.py`
- `scripts/dot_bridge/tests/test_dots_workers.py`
- `scripts/dot_bridge/tests/test_env_access_hardening.py`
- `scripts/dot_bridge/tests/test_export_labels.py`
- `scripts/dot_bridge/tests/test_fix19_fa.py`
- `scripts/dot_bridge/tests/test_fix19_fb.py`
- `scripts/dot_bridge/tests/test_fix19_fc.py`
- `scripts/dot_bridge/tests/test_fix20_g3.py`
- `scripts/dot_bridge/tests/test_fix22_g3.py`
- `scripts/dot_bridge/tests/test_fix22_g4.py`
- `scripts/dot_bridge/tests/test_fix22_g7.py`
- `scripts/dot_bridge/tests/test_fix23_h2.py`
- `scripts/dot_bridge/tests/test_fix24_capture.py`
- `scripts/dot_bridge/tests/test_fix26_l1.py`
- `scripts/dot_bridge/tests/test_fix26_l2.py`
- `scripts/dot_bridge/tests/test_fix26_l3.py`
- `scripts/dot_bridge/tests/test_fix26_l4.py`
- `scripts/dot_bridge/tests/test_fix27_m2.py`
- `scripts/dot_bridge/tests/test_fix32_f4.py`
- `scripts/dot_bridge/tests/test_fix33_h2c.py`
- `scripts/dot_bridge/tests/test_fix_f.py`
- `scripts/dot_bridge/tests/test_fix_f_round3.py`
- `scripts/dot_bridge/tests/test_fork_batch_isolation.py`
- `scripts/dot_bridge/tests/test_hotfix_pid.py`
- `scripts/dot_bridge/tests/test_mcp_privacy_defaults.py`
- `scripts/dot_bridge/tests/test_orchestrator_leftovers.py`
- `scripts/dot_bridge/tests/test_qa2_fix.py`
- `scripts/dot_bridge/tests/test_qa_blind_fixes.py`
- `scripts/dot_bridge/tests/test_r17_p1.py`
- `scripts/dot_bridge/tests/test_r17_p4.py`
- `scripts/dot_bridge/tests/test_r2_edge_helpers.py`
- `scripts/dot_bridge/tests/test_r2_edge_http.py`
- `scripts/dot_bridge/tests/test_r6_edge.py`
- `scripts/dot_bridge/tests/test_round10.py`
- `scripts/dot_bridge/tests/test_round2_core.py`
- `scripts/dot_bridge/tests/test_round3_core.py`
- `scripts/dot_bridge/tests/test_round4_core.py`
- `scripts/dot_bridge/tests/test_round6_core.py`
- `scripts/dot_bridge/tests/test_round9_cloud.py`
- `scripts/dot_bridge/tests/test_upstream_errors.py`
- `scripts/dot_bridge/tests/test_w1_auth.py`
- `scripts/dot_bridge/tests/test_w1_route.py`
- `scripts/dot_bridge/tests/test_w3_c.py`
- `scripts/dot_bridge/tests/test_w3_g.py`
- `scripts/dot_bridge/tests/test_worker_plane.py`
- `scripts/dot_bridge/tests/test_worker_plane_hardening.py`
- `scripts/dot_bridge/tests/test_worker_review.py`
- `scripts/dot_bridge/tests/test_zero_setup.py`
- `skills/dot-bridge-cloud/SKILL.md`
- `skills/dot-bridge-operator/SKILL.md`
- `skills/dot-bridge/SKILL.md`

| Id | Surface | From | To | Requires | One-time migration | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| RN-0301 | error_code | cloud_env_busy | slot_busy (cause slot_held\|lock_contention\|lease_check\|configuration_has_draft\|stop_unverified); cooldown_active; service_capacity_refused; worker_capacity_busy; container_admission_retry_exhausted | error-site-audit |  | split per raise site; Q3 yes (RT-01). slot_busy: bridge slot refusals (R container_lock.py:164-206, stop unverified at 200-203; cloud_worker_env.py:681-682; env_access.py:1473). cooldown_active: the bridge's backoff after a service capacity refusal. service_capacity_refused: the service's caas_session_limit_reached (R errors.py:572-573; env_access.py:1381-1382; cloud_worker_env.py:2417). worker_capacity_busy: bridge limit of 8 running workers per MCP session (R agents.py:3261-3263). container_admission_retry_exhausted: the admission retry budget ran out (R agents.py:3380, 3521). A bridge lock refusal never takes the service words container capacity. |
| RN-0302 | error_code | cloud_env_config_error | configuration_error |  |  |  |
| RN-0303 | error_code | cloud_env_connecting | container_connecting; dot_computer_connecting | error-site-audit |  | split per raise site; dot_computer_connecting: env preflight --pc on a linked PC that is connecting (R env_access.py:2907-2918). |
| RN-0304 | error_code | cloud_env_offline | container_offline; dot_computer_offline | error-site-audit |  | split per raise site; Not a duplicate of cloud_env_connecting (D08 corrected): the code emits connecting or offline by status (R env_access.py:2916-2918) and offline for 'No PC is online' (R cloud_env.py:478-481); ERROR_ALIASES only shares the message text (R agent_spec.py:316-325). Worker paths that report a container's offline state as connecting keep doing so (R agents.py:4679-4680; mcp_stdio.py:1132-1134; dots_workers.py:1634-1635). |
| RN-0305 | error_code | cloud_env_expired | lease_ended; worker_container_ended; container_ended | error-site-audit |  | split per raise site; lease_ended: bridge lease rows only (missing row, wrong owner process, lease not running; R env_access.py:1258-1264). worker_container_ended: a container Dot worker's container is gone or released (R env_access.py:388-392; mcp_stdio.py:2360-2364; agents.py:2141; result_files.py:1232); recovery is to spawn the worker again, not to start a lease. container_ended: the service stopped the container (R env_access.py:1384-1386) or said 'lease has expired' (needle, R errors.py:574-575). |
| RN-0306 | error_code | environment_not_found; environment_not_ready | dot_computer_not_found; container_not_ready | error-site-audit |  | environment_not_found is raised only when no Dot cloud computer or linked PC is listed (R cloud_env.py:488-492), so it names the Dot computer, not a container (RT-01). container_not_ready: R env_access.py:406, 1583; mcp_stdio.py:2381. Keep details.reason under tailnet_unavailable and introduce the top-level code only at its mapped sites. |
| RN-0307 | error_code | environment_unsupported | worker_tools_unsupported; env_target_unsupported; configuration_error | error-site-audit |  | split per raise site; Use configuration_error for a supported pc_readonly choice with a missing or invalid root. worker_tools_unsupported: the environment= worker choice (R agent_spec.py:221; cloud_env.py:83; pool.py:387). env_target_unsupported: env exec, read and write on --pc (R env_access.py:544-545) and a worker thread that holds only the PC relay or the Dot cloud computer (R env_access.py:467-471). |
| RN-0308 | error_code | environment_unverified | slot_scope_unverified; slot_scope_changed; lease_owner_unverified; container_unverified; dot_computer_list_incomplete; worker_container_unverified; configuration_error; validation_error | error-site-audit |  | split per raise site; The per-site decisions below distinguish operator input validation and configuration repair from proof failures. Retain separate recovery metadata when reusing validation_error and configuration_error. 57 raise sites in R (count 2026-12-19). Cannot verify compute account (R container_lock.py:70); compute account changed (R env_access.py:1206-1209); lease owner unverified (R env_access.py:1274-1275); receipt and live checks (D compute_*); computer inventory incomplete or ambiguous (R cloud_env.py:472-494; R env_access.py:986-1012, 1027, 1032) -> dot_computer_list_incomplete; container Dot worker attachment checks (R env_access.py:345-467) -> worker_container_unverified. Keep the detail field of compute-dogfood a4c2219e on every compute verb. |
| RN-0309 | error_code | environment_replaced | container_replaced | merge-020 |  |  |
| RN-0310 | error_code | worker_unavailable (env start: No Orbit source. Try --draft.) | source_thread_missing (No usable source thread. Try env start --draft.) |  |  | Only the env start raise site (R env_access.py:1324). worker_unavailable stays for real workers. |
| RN-0311 | error_code | orbit_daily_limit | room_daily_limit |  |  | Our code only; the upstream server_notice value orbit_daily_limit stays. |
| RN-0312 | error_code | dots_declined; dots_incomplete; dots_unconfirmed; dots_room_changed | room_fallback_declined; room_fallback_incomplete; room_fallback_unconfirmed; room_fallback_changed |  |  |  |
| RN-0313 | error_code | workspace_offline | dot_cloud_computer_offline |  |  |  |
| RN-0314 | error_code | account_restricted | eligibility_restricted |  |  | Covers plan, subscription, billing, a disabled or suspended sign-in, and an unsupported country or region (R upstream.py:121-128). |
| RN-0315 | error_code | pool_replay_required; pool_unavailable; pool_uncertain | profile_pool_replay_required; profile_pool_unavailable; profile_pool_uncertain |  |  |  |
| RN-0316 | error_code | invalid_input | validation_error | merge-020 |  | D compute modules beside R errors.py:461-462. Merge invalid_input into the existing validation_error for input validation. Preserve failure detail, HTTP status, MCP recovery and retry semantics. |
| RN-0317 | error_code | route_not_enabled | ssh_route_not_enabled | merge-020 |  |  |
| RN-0318 | py_identifier | CloudEnvBusyError; CloudEnvConfigError; CloudEnvExpiredError; CloudEnvOfflineError; WorkspaceOfflineError | SlotBusyError (plus one class per other new code of RN-0301); ConfigurationError; LeaseEndedError (plus WorkerContainerEndedError, ContainerEndedError); ContainerOfflineError (plus DotComputerOfflineError); DotCloudComputerOfflineError |  |  |  |

### G14. Code identifiers (no user-visible change)

Branch: release/0.2.0 (after merge-020). Waits for: merge-020.

| Id | Surface | From | To | Requires | One-time migration | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| RN-1401 | py_identifier | DotsBackendClient | BackendApiClient |  |  |  |
| RN-1402 | py_identifier | DotsWsClient | RoomWsClient |  |  |  |
| RN-1403 | py_identifier | worker_plane.py; WorkerPool | dot_worker_set.py; DotWorkerSet |  |  |  |
| RN-1404 | py_identifier | agents.py; agent_spec.py; AgentTeam | workers.py; worker_spec.py; WorkerBatch |  |  |  |
| RN-1405 | py_identifier | container_lock.py; ContainerLock; _ForkReservation | slots.py; Slot; _ForkSlotHold |  |  |  |
| RN-1406 | py_identifier | Environment (registry.py env var spec) | EnvVarSpec |  |  |  |
| RN-1407 | py_identifier | DRAFT_RECOVERY | PARTIAL_ANSWER_RECOVERY |  |  |  |
| RN-1408 | py_identifier | WorkerUnavailable (A compute_rendezvous.py) | RendezvousUnavailable | merge-020 |  |  |
| RN-1409 | py_identifier | AccountPin; _AccountChanged | WorkspacePin; _WorkspaceChanged |  |  |  |

### G04. Turn route: flags, values, fields, headers, keys

Branch: release/0.2.0 (after merge-020). Waits for: merge-020, golden-fixtures.

| Id | Surface | From | To | Requires | One-time migration | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| RN-0401 | cli_name | serve --default-plane; serve --force-plane; serve --fallback-plane | serve --default-turn-route; serve --force-turn-route; serve --fallback-turn-route |  |  |  |
| RN-0402 | cli_name | worker (turn route value); subagent (turn route value); dots (agent_spawn backend value); codex (agent_spawn backend value) | dot_worker; codex_worker; dot_worker; codex_worker |  |  | Values on serve, gateway, cg_profile gateway.mode and agent_spawn backend. |
| RN-0403 | cli_name | gateway --mode | gateway --default-turn-route |  |  |  |
| RN-0404 | cli_name | gateway --fallback none\|room\|subagent | gateway --fallback-turn-route none\|room\|codex_worker |  |  | codex_worker stays offered and always refused, with help 'always refused: Codex credits are never a fallback' (rule refused_choice_explained). |
| RN-0405 | cli_name | serve --dots-only | serve --room-only |  |  | The shortcut stays (redundancy kept) under a clean name; it means --force-turn-route room. |
| RN-0406 | cli_name | gateway --mode dots-only | gateway --default-turn-route room |  |  | merge, approved; Decision D08: verified true duplicate (R gateway.py:56, DEPRECATED_MODES maps dots-only to room). |
| RN-0407 | cli_name | delegate --mode; acp --mode; project run --plane; project fanout --plane; project run --fallback-plane; project fanout --fallback-plane | delegation start --turn-route; acp --turn-route; project run --turn-route; project fanout --turn-route; project run --fallback-turn-route; project fanout --fallback-turn-route |  |  |  |
| RN-0408 | json_field | plane; planes; plane_override; default_plane; fallback_plane; default_fallback_plane; force_plane; backend; backends; gateway_mode | turn_route; turn_routes; turn_route_override; default_turn_route; fallback_turn_route; default_fallback_turn_route; force_turn_route; turn_route; turn_routes; default_turn_route |  | migrate_gateway_records | Gateway records store some of these; the one-time migration rewrites them. Merge same-record inputs only after canonicalizing and comparing their routes. Block conflicts and preserve original records. |
| RN-0409 | json_field | route=dot_coordinator; route=codex_subagent; route=codex_prewarm | turn_route=room; turn_route=codex_worker; turn_route=codex_worker_prewarm |  | migrate_usage_records | Access logs and usage records store these; the one-time migration rewrites them, then analytics reads only the new values. |
| RN-0410 | http_header | x-dot-bridge-plane; x-dot-bridge-route | x-dot-bridge-turn-route; x-dot-bridge-turn-route-taken |  |  |  |
| RN-0411 | config_key | gateway.mode; gateway.fallback | gateway.defaultTurnRoute; gateway.fallbackTurnRoute |  | migrate_cg_profile_gateway_keys | A saved gateway.fallback = room must never become none (critique H2). |
| RN-0412 | py_identifier | GATEWAY_PLANES; FALLBACK_PLANES; DEPRECATED_MODES; DEFAULT_MODE | TURN_ROUTES; FALLBACK_TURN_ROUTES; TURN_ROUTE_ALIASES; DEFAULT_TURN_ROUTE |  |  |  |
| RN-0413 | json_field | route=claude-code; route=claude-subagent | usage_origin=claude_code; usage_origin=claude_subagent |  | migrate_usage_records | R usage_sources.py:983. Rename the usage_origin enum value only. Keep the claude_code status object. |
| RN-0414 | json_field | route=proxy (network health row) | network_path=proxy |  |  | R network_health.py:87; the spec round lists the other value. |
| RN-0415 | http_header | x-dot-bridge-route: project; x-dot-bridge-route: subagent | x-dot-bridge-turn-route-taken: project_session; x-dot-bridge-turn-route-taken: codex_worker_prewarm |  |  | RT-10. R http_server.py:4224, 4228; R provider_bridge.py:90, 1424, 1645. Acceptance expects these header values today (R acceptance.py:1110); it moves with this row. |
| RN-0416 | json_field | route=project (access log, usage records); route=subagent (access log, usage records) | turn_route=project_session; turn_route=codex_worker_prewarm |  | migrate_usage_records | RT-10: the stored values move with the header values. |

### G05. Worker tools, worker strategies, source seed

Branch: release/0.2.0 (after merge-020). Waits for: merge-020.

| Id | Surface | From | To | Requires | One-time migration | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| RN-0501 | cli_name | serve --worker-environment none\|managed\|pc_readonly; gateway configure --worker-environment none\|managed | serve --worker-tools none\|container\|pc_readonly; gateway configure --worker-tools none\|container |  |  | Adding pc_readonly to gateway configure is additive: RN-1901. |
| RN-0502 | cli_name | prewarm_orbit; direct_source | prewarm_dot; source_in_place |  | migrate_worker_strategy_values | Values on --worker-strategy, DOT_BRIDGE_WORKER_STRATEGIES and cg_profile gateway.workerStrategy. |
| RN-0503 | cli_name | --fork-seed; DOT_BRIDGE_FORK_SEED; fork_seed | --source-seed; DOT_BRIDGE_SOURCE_SEED; source_seed |  |  |  |
| RN-0504 | config_key | gateway.workerEnvironment | gateway.workerTools |  | migrate_cg_profile_gateway_keys | Value managed becomes container. |
| RN-0505 | py_identifier | _strategy_prewarm_orbit; _strategy_direct_source; allow_direct_source; ORBIT_SERVICE_NAME; ORBIT_CLIENT_METADATA; ORBIT_ORIGINATORS | _strategy_prewarm_dot; _strategy_source_in_place; allow_source_in_place; PREWARM_DOT_SERVICE_NAME; PREWARM_DOT_CLIENT_METADATA; SOURCE_THREAD_ORIGINATORS |  |  | The upstream string values stay (orbit_cca_desktop, aeon_kind orbit). |
| RN-0506 | http_header | x-dot-bridge-environment: none\|managed\|pc_readonly\|dot_workspace | x-dot-bridge-worker-tools: none\|container\|pc_readonly\|dot_cloud_computer |  |  | RT-09. R provider_bridge.py:941-943, 1653, 2146-2162; cloud_env.py:39. The per-request override stays limited to none and container; dot_cloud_computer stays parsed and refused (R provider_bridge.py:2147). No reader for the old header name (no legacy names). |
| RN-0507 | cli_name | serve --allow-environment-header; serve --environment-allow-writes | serve --allow-worker-tools-header; serve --allow-container-writes |  |  | RT-09. R cli.py:1339-1348. --allow-foo because both widen access. |

### G06. Configuration family

Branch: release/0.2.0 (after merge-020). Waits for: merge-020.

| Id | Surface | From | To | Requires | One-time migration | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| RN-0601 | cli_name | cloudenv; cloudenv list; cloudenv show; cloudenv create; cloudenv update; cloudenv build; cloudenv verify; cloudenv offline; cloudenv select; cloudenv pool add N | configuration; configuration list; configuration show; configuration create; configuration update; configuration bake; configuration verify; configuration offline; configuration select; configuration add --count N |  |  | Every option kept. select keeps base and default. The count argument's dest becomes count (today selection, R cli.py:879). |
| RN-0602 | cli_name | cloudenv create --config-name; cloudenv update --config-name; cloudenv verify --config-name | configuration create --compute-configuration; configuration update --compute-configuration; configuration verify --compute-configuration | merge-020 |  | RT-29: on the compute line these accept only compute configuration names, 'dot-bridge compute' or 'dot-bridge compute N' (D cloud_worker_env.py:76-95; D cli.py:974-994). |
| RN-0603 | cli_name | compute up --config; compute up --config-name | compute up --compute-configuration; compute up --compute-configuration | merge-020 |  | merge, approved; Decision D08: verified true duplicates, one argument with one dest config_name (D cli.py:526). Also frees the global --config hidden by conflict_handler=resolve (D cli.py:519-524). |
| RN-0604 | json_field | config; config_id; config_name; cloud_configs; environment_config; environment_config_id (in our output) | configuration; configuration_id; configuration_name; configurations; worker_configuration; worker_configuration_id |  |  | Request bodies to the ASB API keep environment_config_id (upstream literal). Block same-depth configuration collisions pending a typed schema. Preserve lease provenance, inventory rows, request wire keys and archived captures. |
| RN-0605 | env_var | DOT_BRIDGE_CLOUD_ENV_CONFIG; DOT_BRIDGE_CLOUD_ENV_CONFIG_OFFLINE | DOT_BRIDGE_WORKER_CONFIGURATION; DOT_BRIDGE_WORKER_CONFIGURATION_OFFLINE |  |  |  |
| RN-0606 | py_identifier | cloud_worker_env.py; POOL_PREFIX | worker_configuration.py; NUMBERED_WORKER_CONFIGURATION_PREFIX |  |  | Numbered worker configurations keep the display name 'dot-bridge vm-pool N' (persistent upstream objects; new ones use it too), so no old-name support is needed. |
| RN-0607 | state_path | D/cloud_worker_env.json | D/worker-configuration.json |  | migrate_worker_configuration_selection |  |

### G07. Global flags and environment variables

Branch: release/0.2.0 (after merge-020). Waits for: merge-020.

| Id | Surface | From | To | Requires | One-time migration | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| RN-0701 | cli_name | --config CG_CONFIG (global) | --profiles-file |  |  |  |
| RN-0702 | env_var | --base-url; DOT_BRIDGE_BASE_URL | --backend-api-url; DOT_BRIDGE_BACKEND_API_URL |  |  |  |
| RN-0703 | env_var | DOT_BRIDGE_FORK_CONCURRENCY; fork_concurrency | DOT_BRIDGE_FORK_CREATION_SLOTS; fork_creation_slots |  |  |  |
| RN-0704 | env_var | DOT_BRIDGE_MANAGED_INSTANCE | DOT_BRIDGE_PROFILE_GATEWAY_CHILD |  |  |  |
| RN-0705 | env_var | DBR_RDV_URL; DBR_RDV_TOKEN | DOT_BRIDGE_RENDEZVOUS_URL; DOT_BRIDGE_RENDEZVOUS_TOKEN | merge-020 |  | Set by the bridge for its own child proxy from a DPAPI-protected record; same values (not a _FILE path). RDV_* of the rdv.py operator tool stay. |
| RN-0706 | env_var | DOT_BRIDGE_LEAD_EFFORT; DOT_BRIDGE_WORKER_EFFORT | DOT_BRIDGE_SUPERVISE_LEAD_EFFORT; DOT_BRIDGE_SUPERVISE_SESSION_EFFORT |  |  | RT-07. Three variables exist (R registry.py:170, 185, 201): the lead override (read at R supervise.py:148), the session override (R supervise.py:75) and DOT_BRIDGE_SUPERVISE_EFFORT, the fallback of both (R supervise.py:22), which keeps its name. The session override stays an option. |
| RN-0707 | cli_name | doctor --force; workers --force; mcp-probe --force; fleet run --force; fleet send --force | doctor --ignore-recorded-limit; dot-worker probe --ignore-recorded-limit; mcp-probe --ignore-recorded-limit; fleet run --ignore-recorded-limit; fleet send --ignore-recorded-limit |  |  | These try a probe or request despite a recorded Dot worker limit. --force stays where it means overwrite a file (env pull, env read, install-skill, post-install, update). workers becomes dot-worker (RN-1006). |
| RN-0708 | cli_name | mcp --default-effort; install-mcp --default-effort; DOT_BRIDGE_DEFAULT_EFFORT | mcp --spawn-effort; install-mcp --spawn-effort; DOT_BRIDGE_SPAWN_EFFORT |  |  | RT-07: one stem for setting spawn_effort (flag, variable, cg_profile key spawnEffort of RN-1203, JSON field spawn_effort of RN-0709). R registry.py:149-153; agents.py:1247-1249; cli.py:1118. |
| RN-0709 | json_field | default_effort | spawn_effort |  |  | Same setting, JSON spelling. |
| RN-0710 | env_var | DOT_BRIDGE_CODEX_DESKTOP_VERSION | DOT_BRIDGE_CHATGPT_DESKTOP_VERSION |  |  | Decision D03 on an identifier (R registry.py ENVIRONMENT). Same value and meaning. |

### G13. File root

Branch: release/0.2.0 (after merge-020). Waits for: merge-020.

| Id | Surface | From | To | Requires | One-time migration | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| RN-1301 | cli_name | mcp --allow-workspace-write; mcp --workspace-root; project run --workspace; project run --workspace-root; project fanout --workspace; project fanout --workspace-root | mcp --allow-file-write; mcp --file-root; project run --file-access; project run --file-root; project fanout --file-access; project fanout --file-root |  |  |  |
| RN-1302 | env_var | DOT_BRIDGE_WORKSPACE_ROOT | DOT_BRIDGE_FILE_ROOT |  |  |  |
| RN-1303 | json_field | workspace; workspace_root; workspace_roots | file_access; file_root; file_roots |  |  | Keep dispatcher file_root separate from per-worker output roots. |
| RN-1304 | py_identifier | workspace.py; workspace_exec.py; workspace_path.py; workspace_turn.py; _WorkspaceClient | file_root.py; file_root_exec.py; file_root_path.py; file_root_turn.py; _FileRootClient |  |  |  |

### G08. Env access targets, leases, slot fields and compute list

Branch: release/0.2.0 (after merge-020). Waits for: merge-020, golden-fixtures.

| Id | Surface | From | To | Requires | One-time migration | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| RN-0801 | cli_name | env --worker HANDLE (a lease handle); env stop --worker | env --lease HANDLE; env stop --lease |  |  | env keeps --worker for a container Dot worker (name, key, prefix); --lease, --worker, --dot-cloud-computer and --pc are one mutually exclusive group. |
| RN-0802 | cli_name | env --target dot-workspace; env --target pc | env --dot-cloud-computer; env --pc |  |  |  |
| RN-0803 | json_field | mode=fork (lease row); mode=draft (lease row, no snapshot); mode=draft (lease row with snapshot set) | lease_class=fork; lease_class=draft; lease_class=build_draft |  | migrate_lease_rows | RT-14: build-draft rows are mode=draft with snapshot set and a thread (R env_access.py:1285-1316), so they get their own class. |
| RN-0804 | py_identifier | _EnvironmentLease; Environments (env_access.py) | _Lease; Leases |  |  |  |
| RN-0805 | json_field | reservation; reservation_released | slot_hold; slot_released |  | migrate_lease_rows |  |
| RN-0806 | json_field | managed_slot; managed_slot_free; scope=account_fork; reason=profile_slot; reason=managed_fifo | container_admission; container_admission_free; scope=workspace; reason=profile_gate; reason=profile_queue |  |  | container_admission gets one sub-object per lock: profile_gate, cooldown, profile_queue, container_fork_slot; scope names the lock that blocked. Today's truthful scope is workspace. |
| RN-0807 | cli_name | compute ls | compute list |  |  | Moved from G09 (RT-06): compute ls exists on the released line today (R cli.py:513-517). Ships in 0.2.0 with every rename (decision 4). Every section kept (D09). |
| RN-0808 | json_field | holder (slot display text); worker (slot identity) | holder_label; holder (slot identity) |  | migrate_slot_hold_fields | G15: back up, snapshot both fields, then atomically copy old holder to holder_label and old worker to holder at the receipt root and in each retiring row. Use producer provenance for holder_kind (lease, worker_name or worker_key). Keep absent values absent. Never derive label from identity or identity from label. Version the migration so reruns skip migrated rows. Block ambiguous or conflicting partial rows without modifying them. Update status and error projections together. |

### G02. MCP tools and fields (decision D01 approved)

Branch: release/0.2.0 (after merge-020). Waits for: merge-020, golden-fixtures.

| Id | Surface | From | To | Requires | One-time migration | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| RN-0201 | mcp_tool | agent_adopt; agent_close; agent_list; agent_result; agent_send; agent_spawn; agent_wait | worker_adopt; worker_close; worker_list; worker_result; worker_send; worker_spawn; worker_wait |  |  | Decision D01, approved 2026-12-19. Old names dropped, no aliases. Use the spelling in the MCP dispatch table only. The test helper remains independent. |
| RN-0202 | mcp_tool | agent_capabilities | bridge_capabilities |  |  | Decision D01. It reports the server's roots, credits, slots and limits. |
| RN-0203 | cli_name | --tool-set agents; --mcp-tool-set agents | --tool-set workers; --mcp-tool-set workers |  |  | Decision D01. |
| RN-0204 | mcp_field | agent_spawn backend=dots; agent_spawn backend=codex | worker_spawn turn_route=dot_worker; worker_spawn turn_route=codex_worker |  |  |  |
| RN-0205 | mcp_field | agent_spawn environment=none; agent_spawn environment=managed | worker_spawn worker_tools=none; worker_spawn worker_tools=container |  |  |  |
| RN-0206 | mcp_field | agent_result snapshot=true | worker_result live_read=true |  |  |  |
| RN-0207 | mcp_field | workspace=off\|read\|write (agent_spawn, dot_project_run, dot_project_fanout) | file_access=off\|read\|write |  |  |  |
| RN-0208 | json_field | failed_members; pending_members; uncertain_members; omitted_members; member_turn; member_turns; member_usage; member_actions; helpers; helper; helper_phase; turn_helpers | failed_assignments; pending_assignments; uncertain_assignments; omitted_assignments; assignment_turn; assignment_turns; assignment_usage; assignment_actions; assignment_results; assignment; assignment_phase; turn_assignments |  |  | helpers becomes assignment_results because assignments already exists. Block helper to assignment where the same record already contains a member selector until producer provenance and equality are verified. Preserve both on disagreement. |
| RN-0209 | mcp_field | env_* worker (a lease handle); env_stop worker; env_start result worker; env_start adopt_worker | env_* lease; env_stop lease; env_start result lease; env_start adopt_lease |  |  | env_* keeps a separate worker field for a container Dot worker (name, key, prefix). |
| RN-0210 | mcp_field | env_* target=dot-workspace | env_* target=dot_cloud_computer |  |  |  |
| RN-0211 | mcp_tool | dot_environment_status; dot_environment_action | dot_cloud_computer_status; dot_cloud_computer_action |  |  | dot_runtime_action keeps its name (Dot runtime is a separate resource). |
| RN-0212 | mcp_tool | dot_exec_activity; dot_exec_agents; dot_exec_command_output; dot_exec_kill | recorder_activity; recorder_threads; recorder_command_output; recorder_kill |  |  |  |
| RN-0213 | mcp_tool | dot_usage; dot_quota; dot_models; dot_analytics | usage_report; quota_status; model_list; analytics_report |  |  | Not bridge_*: these report service quotas and usage, not bridge limits (critique G1). Reuse the names in the MCP namespace. Existing functions and documentation are independent. |
| RN-0214 | mcp_tool | dot_delegate; dot_delegate_cancel; dot_delegate_list; dot_delegate_status; dot_delegate_wait_any | delegation_start; delegation_cancel; delegation_list; delegation_status; delegation_wait_any |  |  |  |
| RN-0215 | mcp_tool | dot_project_archive; dot_project_fanout; dot_project_list; dot_project_reset; dot_project_run; dot_project_status; dot_supervise | project_archive; project_fanout; project_list; project_reset; project_run; project_status; project_supervise |  |  |  |
| RN-0216 | mcp_field | dot_delegate mode; dot_project_run plane; dot_project_fanout plane | delegation_start turn_route; project_run turn_route; project_fanout turn_route |  |  |  |
| RN-0217 | mcp_field | dot_delegate task | delegation_start prompt |  |  | One field per concept: prompt everywhere (IA 11). The spec round checks every caller. |

### G10. Dot command family, dot-worker, local-work, recorder (decision D02 approved)

Branch: release/0.2.0 (after merge-020). Waits for: merge-020.

| Id | Surface | From | To | Requires | One-time migration | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| RN-1001 | cli_name | list; send; read; react; mark-read; upload; download; elicitation; threads; computers; automations; activity; plugins; watch | dot list; dot send; dot read; dot react; dot mark-read; dot upload; dot download; dot elicitation; dot threads; dot computers; dot automations; dot activity; dot plugins; dot watch |  |  | Decision D02, approved 2026-12-19. All verbs and options kept; old names dropped. |
| RN-1002 | cli_name | environment (status, wake, recreate) | dot cloud-computer status\|wake\|recreate |  |  |  |
| RN-1003 | cli_name | runtime pause\|resume | dot runtime pause\|resume |  |  |  |
| RN-1004 | cli_name | computer | local-work |  |  | computer serve becomes local-work serve; every option kept. |
| RN-1005 | cli_name | exec; exec agents | recorder; recorder threads |  |  | The alias exec-recorder stays (it spells the term exec recorder); it becomes an alias of recorder proxy. |
| RN-1006 | cli_name | workers; workers list; workers probe; workers gc; workers close | dot-worker; dot-worker list; dot-worker probe; dot-worker gc; dot-worker close |  |  | RT-11. R cli.py:793-796. The CLI family covers Dot workers only, so its name says so; MCP worker_* covers Dot and Codex workers of one MCP session. |

### G11. Profile pool, gateways, model provider, client wiring

Branch: release/0.2.0 (after merge-020). Waits for: merge-020.

| Id | Surface | From | To | Requires | One-time migration | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| RN-1101 | cli_name | pool; gateway --dot-pool; gateway --no-dot-pool; serve --dot-pool | profile-pool; gateway --profile-pool; gateway --no-profile-pool; serve --profile-pool |  |  | RT-23 adds gateway --no-dot-pool (R gateway.py:2078-2079). |
| RN-1102 | config_key | member_key=workspace_user; member_key=account | member_key=member; member_key=workspace |  | migrate_profile_pool_files | Both pool kinds stay (critique B5). Reuse the pool config key and migrate its values in that config alone. |
| RN-1103 | json_field | dot_pool | profile_pool |  |  |  |
| RN-1104 | cli_name | remote-mcp [TARGET] (default tailnet-host) | forwarded-gateway plan TARGET (required); forwarded-gateway plan --example (the zero-argument template plan, placeholder target tailnet-host) |  |  | split per raise site; RT-24. The placeholder default lives at R cli.py:359. Every option kept; the template plan stays reachable. |
| RN-1105 | cli_name | install-provider | install-model-provider |  |  |  |
| RN-1106 | cli_name | use dots; use codex; use status; use claude | use bridge; use builtin; use status; use bridge --client claude-code |  |  | Decision Q4 (RT-13): builtin is each client's own model provider (OpenAI for Codex CLI and ChatGPT Desktop, Anthropic for Claude Code). Every Claude option stays (R claude.py:36-49; cli.py:1039-1046): --model, --haiku-model, --isolated-config and --scope go with --client claude-code; --status (same as use status --client claude-code) and --rollback (restore the previous Claude Code settings) stay, and help names the choice each belongs to. Positional named model_provider (today backend). |
| RN-1107 | cli_name | install-skill --target; install-mcp --target | install-skill --client; install-mcp --client |  |  | Value agents (the ~/.agents/skills folder) stays and is documented. |
| RN-1108 | cli_name | serve --host | serve --bind |  |  |  |
| RN-1109 | py_identifier | MANAGED_PRINCIPAL = 'managed-gateway' | PROFILE_GATEWAY_PRINCIPAL = 'profile_gateway' |  | migrate_profile_pool_files | Pool files store the value (R profiles.py:500). New value in snake case (RT-25). |
| RN-1110 | py_identifier | DotPool; PoolConfig; Member (profiles.py) | ProfilePool; ProfilePoolConfig; PoolProfile |  |  |  |
| RN-1111 | py_identifier | remote_mcp.py | forwarded_gateway.py |  |  |  |
| RN-1112 | cli_name | analytics --client | analytics --usage-client |  |  | RT-12. R cli.py:550-552. Values codex, claude, dot_bridge, unknown stay (enum usage_client). Frees --client for bridge wiring. |

### G12. Delegation, project session, fleet

Branch: release/0.2.0 (after merge-020). Waits for: merge-020.

| Id | Surface | From | To | Requires | One-time migration | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| RN-1201 | cli_name | delegate TASK; delegate ID; delegate list; delegate --name | delegation start TASK; delegation status ID; delegation list; delegation start --label |  |  | Every option kept. delegation wait and delegation cancel are additive (MCP has them today): RN-1907. |
| RN-1202 | json_field | workers (delegate list output) | delegations |  |  |  |
| RN-1203 | config_key | delegateEffort | spawnEffort |  | migrate_cg_profile_keys | Setting spawn_effort (RT-07): the default effort of workers started with worker_spawn (CGP:2594). |
| RN-1204 | cli_name | fleet run --account; fleet send --account | fleet run --session-profile; fleet send --session-profile |  |  | Not --profile: the global --profile may already apply to fleet (verify in the spec round). |
| RN-1205 | json_field | account (fleet state) | profile_home |  | migrate_fleet_state | RT-08. The field holds a profile home path (R fleet.py:143, 809, 832). |

### G09. Compute line names (lease class, SSH route, guest name, LEASE positional)

Branch: release/0.2.0 (after merge-020). Waits for: merge-020, golden-fixtures.

| Id | Surface | From | To | Requires | One-time migration | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| RN-0902 | cli_name | compute guest-up HANDLE up\|stop\|restart\|kill\|status\|ident | compute guest up\|stop\|restart\|kill\|status\|ident LEASE | merge-020 |  | The container-side program keeps its own name in the guest kit. |
| RN-0903 | cli_name | compute up --route; compute ssh --route; compute attach --route; compute proxy --route; compute ssh-config --route | compute up --ssh-route; compute ssh --ssh-route; compute attach --ssh-route; compute proxy --ssh-route; compute ssh-config --ssh-route | merge-020 |  |  |
| RN-0904 | cli_name | compute ssh --host; compute proxy --host | compute ssh --ssh-target container; compute proxy --ssh-target container | merge-020 |  |  |
| RN-0905 | json_field | class (compute/1) | lease_class | merge-020 |  | Merge with RN-0908. Derive lease_class from the old class and validate backend before removing it. Block contradictions. |
| RN-0906 | json_field | route_requested; route_chosen; route_reason; routes | ssh_route_requested; ssh_route_chosen; ssh_route_reason; ssh_routes | merge-020 | migrate_compute_records |  |
| RN-0907 | json_field | execution_target=uml; execution_target=container | ssh_target=guest; ssh_target=container | merge-020 | migrate_compute_records |  |
| RN-0908 | json_field | backend=cloud (compute/1) | lease_class (draft or fork; both imply the old cloud value) | merge-020 |  | merge, approved; Decision D05 (one launch-path axis): backend=cloud carries nothing lease_class does not (draft and fork imply cloud; local_wsl implies local). Merge confirmed by the session 2026-12-19: the information stays, only the field name goes. Keep the class chosen by RN-0905. Never write the literal cloud over the launch class. |
| RN-0909 | json_field | host_plane | container_ssh | merge-020 | migrate_compute_records |  |
| RN-0910 | json_field | node | tailnet_node | merge-020 | migrate_compute_records | Preserve tailnet_node inside changed as a reason value independently of the new object key. |
| RN-0911 | config_key | [dot_bridge.compute] bulk_route | [dot_bridge.compute] bulk_ssh_route | merge-020 | migrate_compute_config_bulk_route |  |
| RN-0912 | relay_protocol | X-Dot-Plane: host | X-Dot-SSH-Target: container | relay-rebake | rebake_portal_relay_once | No old-name support, and no manual step: update rebakes every compute configuration whose snapshot carries the old relay; compute up rebakes a configuration that is still stale before use, and refuses only when that rebake fails, naming the cause (session decision 2026-12-19, self-reconcile rule). |
| RN-0913 | cli_name | compute up --backend cloud\|auto\|local (planned); compute up --kind codex (planned) | compute up --lease-class draft\|auto\|local_wsl; compute up --lease-class codex_cloud_task | increment-5, increment-6 |  | Planned flags in DESIGN.md:24, named before they are built. codex_cloud_task needs --allow-codex-credits. |
| RN-0914 | py_identifier | owned_compute.py; member = row['compute'] | compute_inventory.py; record = row['compute'] |  |  | Use record only in the compute row scope. Keep the unrelated journal local separate. |
| RN-0915 | json_field | <cpus>v<ram>g<disk>d-<payer>-<kind>-<UTC ms> (payer dots\|codex; kind draft\|fork\|cloud\|wsl) | <cpus>v<ram>g<disk>d-<kind>-<UTC ms> (kind draft\|fork\|codex-cloud-task\|local-wsl) | merge-020 | cleanup_paths_recognize_old_guest_names | Decision D05: payer segment dropped (D guest_kit/sizing.py:47-48, 62). Only compute down, compute reap and env gc keep recognizing old names, so nothing is orphaned (names resolve to leases at D compute_lifecycle.py:375-380; nodes are deleted by recorded id, D compute_guest_tailnet.py:221-245, tailnet_worker.py:1355-1377, 1523-1600). Also fix the recognizer, which accepts only dots-draft (D compute_session.py:360; compute_guest.py:290-291). |
| RN-0916 | cli_name | compute ssh\|attach\|proxy\|known-host\|status\|checkpoint\|down\|reap handle (positional) | compute ssh\|attach\|proxy\|known-host\|status\|checkpoint\|down\|reap LEASE (positional lease) | merge-020 |  | Decision D06, RT-22: LEASE accepts the lease handle env-<32 hex>, the guest name and NAME.dbr (D cli.py:544-589; compute_session.py:385-391). |

### G16. cg_profile

Branch: release/0.2.0 (after merge-020). Waits for: merge-020.

| Id | Surface | From | To | Requires | One-time migration | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| RN-1601 | cli_name | cg_profile backend PROFILE status\|dots\|codex | cg_profile model-provider PROFILE status\|bridge\|builtin |  |  | -SignedIn, -OwnToken, -NoRestart, -DryRun, -Json kept. builtin per decision Q4. |
| RN-1602 | cli_name | cg_profile -ConfigPath | cg_profile -ProfilesFile |  |  |  |
| RN-1603 | ps_identifier | $script:ManagedEnv; UnmanagedDefault | $script:LaunchEnv; DefaultProfileHome |  |  | Rename the existing test script variable to FixtureLaunchEnv before dot-sourcing the module. |
| RN-1604 | ps_identifier | $script:GatewayModes; $script:GatewayDefaultMode; $script:GatewayFallbacks; $script:GatewayEnvironments; $script:GatewayStrategies; $script:DelegateEfforts | $script:GatewayTurnRoutes; $script:GatewayDefaultTurnRoute; $script:GatewayFallbackTurnRoutes; $script:GatewayWorkerTools; $script:GatewayWorkerStrategies; $script:WorkerEfforts |  |  |  |
| RN-1605 | cli_name | cg_profile adopt (alias of discover) | cg_profile discover |  |  | merge, approved; Decision D08: verified true duplicate, $script:CommandMap maps adopt to discover (CGP:142). Merge into the existing discover dispatch entry and exercise it through that command. |
| RN-1606 | config_key | gateway.mode worker\|room\|subagent\|dots-only; gateway.workerEnvironment managed; gateway.workerStrategy prewarm_orbit\|direct_source | gateway.defaultTurnRoute dot_worker\|room\|codex_worker\|room; gateway.workerTools container; gateway.workerStrategy prewarm_dot\|source_in_place |  | migrate_cg_profile_gateway_keys | dots-only becomes room once (D08 merge approved). |

### G17. Skills, shared texts and the operator's CLAUDE.md lines

Branch: release/0.2.0 (after merge-020). Waits for: merge-020.

| Id | Surface | From | To | Requires | One-time migration | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| RN-1701 | skill | dot-bridge-cloud | dot-bridge-compute |  |  | Decision D07. Copies: repo skills, installed skills, capabilities INDEX, cg_profile README, client CLAUDE.md and AGENTS.md blocks. The operator's global CLAUDE.md gets the lines of RN-1705 (operator approves; the bridge never edits that file). |
| RN-1702 | prose | capabilities INDEX (R capabilities.py:13-21) | [shared_texts] capabilities_index |  |  |  |
| RN-1703 | skill | named MCP workers; cloud workers; check slot lifetime; Workers use their own shell. | Dot workers; container Dot workers; check lease lifetime; Dot workers use their own shell. |  |  |  |
| RN-1704 | prose | Managed slots, env start, transfers, cloudenv. | Leases, slots, env access, transfers, configurations. |  |  | R capabilities.py:7-9 (CAPABILITIES text of the cloud skill). |
| RN-1705 | prose | Use dot-bridge for agent_spawn. Choose dot-bridge-operator for gateways. Choose dot-bridge-cloud for containers. Use dot-bridge-remote for remote setup. Choose cg-profile for Windows profiles.; Before delegation, check tools/list and agent_capabilities if available. Verify profile, credits and file roots. Check the confirmed route, fallback, model and effort. Run operator commands on the gateway host. Workers use their own shell. | Use dot-bridge for worker_spawn and Dot workers. Choose dot-bridge-operator for gateways. Choose dot-bridge-compute for compute-only use: leases, configurations and the tailnet. Use dot-bridge-remote for remote setup. Choose cg-profile for Windows profiles.; Before worker_spawn, check tools/list and bridge_capabilities if available. Verify the profile, credits and file roots. Check the confirmed turn route, fallback, model and effort. Run operator commands on the gateway host. Dot workers use their own shell. |  |  | RT-18. The operator's global CLAUDE.md, lines 2 and 3 of the bridge block (line 1 stays). Operator approves; the bridge never edits this file. The same text heads every installed skill ([shared_texts] capabilities_index). |

### G18. Texts and values that change only after fix #5 (slot per member)

Branch: release/0.2.0 (after merge-020). Waits for: merge-020, fix-5.

| Id | Surface | From | To | Requires | One-time migration | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| RN-1801 | json_field | container_admission.container_fork_slot.scope=workspace | container_admission.container_fork_slot.scope=member | fix-5 |  |  |
| RN-1802 | cli_help | one container fork at a time per workspace on this Windows user | one container fork at a time per member on this Windows user | fix-5 |  | In the worker_tools enum help, server instructions, skills and README. |
| RN-1803 | state_path | ~/.dot_bridge/slots/workspace-{workspace_digest}/fork/ | ~/.dot_bridge/slots/member-{member_digest}/fork/ | fix-5 | migrate_slot_root | RT-20: every sibling lookup changes with it. The draft-slot cooldown scan globs draft-* beside the fork slot (R env_access.py:2355-2361, fork.dir.parent.glob at 2359) and must look in the workspace-{digest} folder instead. |
| RN-1804 | json_field | (new) | member_digest (lease row, beside workspace_digest) | fix-5 |  | additive |

### G19. Additive gap fills and the required compute-only work (not renames; listed so nothing is lost)

Branch: release/0.2.0 (after merge-020). Waits for: merge-020.

| Id | Surface | From | To | Requires | One-time migration | Notes |
| --- | --- | --- | --- | --- | --- | --- |
| RN-1901 | cli_name | (new) | gateway configure --worker-tools pc_readonly; cg_profile gateway.workerTools pc_readonly |  |  | additive; Today pc_readonly is reachable only through serve (CGR:333). |
| RN-1902 | mcp_tool | (new) | env_ls; env_push; env_pull; env_info; env_history |  |  | additive; Parity with the env CLI for agents without a shell. |
| RN-1903 | mcp_tool | (new) | compute_up; compute_list; compute_status; compute_exec; compute_push; compute_pull; compute_checkpoint; compute_down; compute_reap | merge-020 |  | additive; REQUIRED for 0.2.0 (COMPUTE-ONLY.md R2). Tool set compute; env_* stays beside it. |
| RN-1904 | cli_name | (new) | compute extend LEASE --ttl D | merge-020 |  | additive; In the DESIGN contract (DESIGN.md:29), not built. |
| RN-1905 | cli_name | (new) | compute exec LEASE -- CMD (warm connection per lease) | merge-020, podssh-road |  | additive; REQUIRED for 0.2.0 (COMPUTE-ONLY.md R3): through a podssh mux per lease when podssh is present; OpenSSH ControlMaster stays the documented fallback (F25). |
| RN-1906 | cli_name | (new) | every compute command takes a positional LEASE: lease handle, guest name or NAME.dbr | merge-020 |  | additive; Decision D06. |
| RN-1907 | cli_name | (new) | delegation wait ID; delegation cancel ID |  |  | additive; CLI parity with MCP delegation_wait_any and delegation_cancel. |
| RN-1908 | json_field | (new) | admission.core_checks and admission.tool_checks (compute/1) | merge-020, fix-3 |  | additive; REQUIRED for 0.2.0 (COMPUTE-ONLY.md R1): a stock guest passes core checks and compute ssh admits it; tool checks only gate a guest agent or an attached worker. No check removed. |

### G03 per-site decisions

R is 06a48fa7 and D is 2fd57546. A question blocks the rename at that site.

| File | R | D | Old code | Predicate | Decision or blocking question |
| --- | --- | --- | --- | --- | --- |
| agents.py | 3568 | 3553 | cloud_env_busy | return {"free": False, "error_code": "cloud_env_busy", "retry_after_s": int(retry), **detail} | Forward the originating admission, upload or worker code, cause and retry_after. Block untyped status rows until the producer records its verdict. |
| asb.py | 710 | 747 | cloud_env_offline | env_cls(full_msg, method=method, rpc_code=rpc_code, status_code=status_code, codex_error_info=codex_error_info, retry_af | Dispatch by resolved target: dot_computer_offline or container_offline. Carry the target through the classifier. |
| cloud_env.py | 195 | 195 | environment_unsupported | 'pc_readonly needs an explicit project folder (serve --worker-pc-root or DOT_BRIDGE_PC_ROOT).' | configuration_error |
| cloud_env.py | 201 | 201 | environment_unsupported | 'The pc_readonly root must be an absolute path.' | configuration_error |
| cloud_env.py | 205 | 205 | environment_unsupported | 'The pc_readonly root does not exist.' | configuration_error |
| cloud_env.py | 207 | 207 | environment_unsupported | 'The pc_readonly root must be a folder.' | configuration_error |
| cloud_env.py | 211 | 211 | environment_unsupported | 'The pc_readonly root may not be a drive root, the home folder or a folder above it.' | configuration_error |
| cloud_env.py | 217 | 217 | environment_unsupported | 'The pc_readonly root may not hold or sit inside CODEX_HOME or ~/.ssh.' | configuration_error |
| cloud_worker_env.py | — | 2262 | cloud_env_busy | 'The compute draft is occupied. Retry the guest bake after retirement.' | slot_busy with cause configuration_has_draft when the configuration identifies its occupying draft. Preserve that observation and the retirement action. |
| cloud_worker_env.py | 2335 | 2967 | cloud_env_busy | 'The server refused this draft. Run dot_bridge cloudenv show.' | Which typed refusal distinguishes configuration occupancy, local contention and service capacity for this conflict? |
| compute_admission.py | — | 44 | environment_unverified | 'Use a positive TTL in seconds, minutes, hours or days.' | validation_error |
| compute_admission.py | — | 94 | environment_unverified | f'SSH command failed (exit {result.returncode}). ' + stderr_detail(result.stderr) | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_admission.py | — | 129 | environment_unverified | 'Unexpected SSH login user.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_admission.py | — | 140 | environment_unverified | 'SSH login failed.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_admission.py | — | 152 | environment_unverified | 'SSH login failed.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_admission.py | — | 156 | environment_unverified | 'The route accepted the wrong SSH client key.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_admission.py | — | 161 | environment_unverified | 'The route did not refuse the independent wrong key.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_admission.py | — | 167 | environment_unverified | 'SSH positive control failed after rejection.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_admission.py | — | 230 | environment_unverified | 'tmux workload pane did not start.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_admission.py | — | 251 | environment_unverified | f'tmux attach and detach failed (rc {attached.returncode}: {tail!r}).' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_admission.py | — | 255 | environment_unverified | 'tmux workload identity changed.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_admission.py | — | 272 | environment_unverified | 'Snapshot manifest unverified in the SSH session.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_admission.py | — | 277 | environment_unverified | 'Required tools are missing, replaced or unusable: ' + ','.join(bad) | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_admission.py | — | 280 | environment_unverified | 'Snapshot manifest unverified in the SSH session.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_admission.py | — | 283 | environment_unverified | 'Agent CLI versions differ from the release manifest: ' + ','.join(bad) | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_admission.py | — | 292 | environment_unverified | 'Proxy traversal unverified.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_admission.py | — | 328 | environment_unverified | 'Guest clock session did not start.' | Which guest clock or sampling error should carry the measured offset, sample timing and retry advice for this check? |
| compute_admission.py | — | 353 | environment_unverified | f'Guest clock differs from this PC by {offset:+.1f} s (limit {CLOCK_SKEW_S} s).' | Which guest clock or sampling error should carry the measured offset, sample timing and retry advice for this check? |
| compute_admission.py | — | 357 | environment_unverified | f'Guest clock unverified: every one of {tries} samples took too long to bound the skew below {CLOCK_SKEW_S} s. Retry admission on a faster link.' | Which guest clock or sampling error should carry the measured offset, sample timing and retry advice for this check? |
| compute_admission.py | — | 584 | environment_unverified | 'Lease admission incomplete.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_admission.py | — | 586 | environment_unverified | 'Lease is nearing expiry.' | Which deadline-specific code should carry the remaining lifetime and immediate recovery while this lease is still running? |
| compute_admission.py | — | 598 | environment_unverified | 'Expected a definitive certification refusal.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_admission.py | — | 614 | environment_unverified | 'Compute admission changed.' | Which recorded identity or generation distinguishes lease owner, slot scope and stale generation at this check? |
| compute_admission.py | — | 757 | environment_unverified | 'Compute lease changed.' | Which recorded identity or generation distinguishes lease owner, slot scope and stale generation at this check? |
| compute_admission.py | — | 760 | environment_unverified | 'Compute generation changed.' | Which recorded identity or generation distinguishes lease owner, slot scope and stale generation at this check? |
| compute_admission.py | — | 772 | environment_unverified | 'Compute lease changed.' | Which recorded identity or generation distinguishes lease owner, slot scope and stale generation at this check? |
| compute_admission.py | — | 786 | environment_unverified | 'Compute lease is unavailable.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_admission.py | — | 793 | environment_unverified | 'No verified export portal.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_admission.py | — | 795 | environment_unverified | 'Compute lease is unavailable.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_admission.py | — | 798 | environment_unverified | 'Host listener changed.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_admission.py | — | 800 | environment_unverified | 'Host session ticket expired or was revoked.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_admission.py | — | 805 | environment_unverified | 'Host lease changed.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_admission.py | — | 818 | environment_unverified | 'Lease admission incomplete.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_admission.py | — | 826 | environment_unverified | 'Lease is nearing expiry.' | Which deadline-specific code should carry the remaining lifetime and immediate recovery while this lease is still running? |
| compute_admission.py | — | 920 | environment_unverified | 'Portal SSH host key changed.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_admission.py | — | 922 | environment_unverified | 'Portal changed.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_admission.py | — | 974 | environment_unverified | 'UML guest output directory unverified.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_admission.py | — | 1045 | environment_unverified | 'Incomplete guest TLS drill.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_admission.py | — | 1118 | environment_unverified | 'Compute admission changed.' | Which recorded identity or generation distinguishes lease owner, slot scope and stale generation at this check? |
| compute_admission.py | — | 1226 | environment_unverified | 'Invalid guest size. Use a value such as 4v24g53d.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_admission.py | — | 1239 | environment_unverified | 'Invalid compute alias. Use a lowercase DNS label.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_admission.py | — | 1252 | environment_unverified | 'Compute lease is unavailable.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_admission.py | — | 1254 | environment_unverified | 'Lease has no compute launch request.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_admission.py | — | 1260 | environment_unverified | "--config differs from the lease's configuration." | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_admission.py | — | 1261 | environment_unverified | '--name differs from the original lease alias.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_admission.py | — | 1265 | environment_unverified | 'The lease machine was replaced.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_admission.py | — | 1311 | environment_unverified | 'No container route.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_admission.py | — | 1315 | environment_unverified | 'Initial admission incomplete.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_admission.py | — | 1317 | environment_unverified | 'Container listener is unverified.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_admission.py | — | 1325 | environment_unverified | 'Container portal changed.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_admission.py | — | 1348 | environment_unverified | 'Container portal login failed.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_admission.py | — | 1357 | environment_unverified | 'Container portal login failed.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_admission.py | — | 1372 | environment_unverified | 'Container lease changed.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_admission.py | — | 1374 | environment_unverified | 'Insufficient container lease lifetime.' | Was the invalid deadline supplied as input or read from a saved or observed lease, and which recovery applies? |
| compute_admission.py | — | 1397 | environment_unverified | 'Compute lease is unavailable.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_admission.py | — | 1402 | environment_unverified | 'Lease admission incomplete.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_admission.py | — | 1412 | environment_unverified | 'Insufficient lifetime or no verified SSH route.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_admission.py | — | 1451 | environment_unverified | 'Portal preflight refused.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_admission.py | — | 1489 | environment_unverified | 'Compute session fenced.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_admission.py | — | 1500 | environment_unverified | 'Lease is nearing expiry.' | Which deadline-specific code should carry the remaining lifetime and immediate recovery while this lease is still running? |
| compute_checkpoint.py | — | 24 | environment_unverified | 'Declare at least one output path.' | validation_error |
| compute_checkpoint.py | — | 29 | environment_unverified | 'Use workspace-relative POSIX output paths.' | validation_error |
| compute_checkpoint.py | — | 33 | environment_unverified | 'Aliased output names.' | validation_error |
| compute_checkpoint.py | — | 54 | environment_unverified | 'Damaged checkpoint archive.' | Which checkpoint failure should carry this local or transfer error, and can the caller retry with the same archive and receipt? |
| compute_checkpoint.py | — | 66 | environment_unverified | 'Cannot protect checkpoint directory.' | Which checkpoint failure should carry this local or transfer error, and can the caller retry with the same archive and receipt? |
| compute_checkpoint.py | — | 208 | environment_unverified | 'Checkpoint range read failed.' | Which checkpoint failure should carry this local or transfer error, and can the caller retry with the same archive and receipt? |
| compute_checkpoint.py | — | 210 | environment_unverified | 'Incomplete checkpoint range.' | Which checkpoint failure should carry this local or transfer error, and can the caller retry with the same archive and receipt? |
| compute_checkpoint.py | — | 255 | environment_unverified | 'Incomplete checkpoint transfer.' | Which checkpoint failure should carry this local or transfer error, and can the caller retry with the same archive and receipt? |
| compute_checkpoint.py | — | 287 | environment_unverified | 'Guest home directory unverified.' | Which checkpoint failure should carry this local or transfer error, and can the caller retry with the same archive and receipt? |
| compute_checkpoint.py | — | 301 | environment_unverified | 'Cannot protect checkpoint directory.' | Which checkpoint failure should carry this local or transfer error, and can the caller retry with the same archive and receipt? |
| compute_checkpoint.py | — | 307 | environment_unverified | 'Guest checkpoint collection failed.' | Which checkpoint failure should carry this local or transfer error, and can the caller retry with the same archive and receipt? |
| compute_checkpoint.py | — | 311 | environment_unverified | 'Invalid checkpoint receipt.' | Which checkpoint failure should carry this local or transfer error, and can the caller retry with the same archive and receipt? |
| compute_checkpoint.py | — | 347 | environment_unverified | 'Incomplete checkpoint transfer.' | Which checkpoint failure should carry this local or transfer error, and can the caller retry with the same archive and receipt? |
| compute_checkpoint.py | — | 350 | environment_unverified | 'Checkpoint SHA-256 mismatch.' | Which checkpoint failure should carry this local or transfer error, and can the caller retry with the same archive and receipt? |
| compute_checkpoint.py | — | 370 | environment_unverified | 'Invalid checkpoint payload.' | Which checkpoint failure should carry this local or transfer error, and can the caller retry with the same archive and receipt? |
| compute_draft.py | — | 30 | environment_unverified | reason | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_draft.py | — | 47 | environment_unverified | 'Compute profile changed.' | Which recorded identity or generation distinguishes lease owner, slot scope and stale generation at this check? |
| compute_draft.py | — | 50 | environment_unverified | 'Unverified compute principal.' | lease_owner_unverified |
| compute_draft.py | — | 51 | environment_unverified | 'Conflicting compute account.' | slot_scope_changed |
| compute_draft.py | — | 61 | environment_unverified | 'Stale or foreign compute publication. Verify the exact configuration.' | configuration_error. Keep the failed publication or configuration check in detail and preserve its recovery action. |
| compute_draft.py | — | 78 | environment_unverified | 'Compute publication is unfinished.' | configuration_error. Keep the failed publication or configuration check in detail and preserve its recovery action. |
| compute_draft.py | — | 139 | environment_unverified | 'Invalid compute lease.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_draft.py | — | 140 | environment_unverified | 'Compute lease principal, generation or reservation changed.' | Which recorded identity or generation distinguishes lease owner, slot scope and stale generation at this check? |
| compute_draft.py | — | 150 | environment_unverified | 'Compute lease changed during observation.' | Which recorded identity or generation distinguishes lease owner, slot scope and stale generation at this check? |
| compute_draft.py | — | 170 | environment_unverified | 'Compute reservation changed.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_draft.py | — | 182 | environment_unverified | str(exc) | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_draft.py | — | 199 | environment_unverified | 'Invalid compute create request.' | validation_error |
| compute_draft.py | — | 240 | environment_unverified | 'Invalid compute publication.' | configuration_error. Keep the failed publication or configuration check in detail and preserve its recovery action. |
| compute_draft.py | — | 244 | environment_unverified | 'Missing bound install script.' | configuration_error. Keep the failed publication or configuration check in detail and preserve its recovery action. |
| compute_draft.py | — | 246 | environment_unverified | 'Stale or foreign compute publication.' | configuration_error. Keep the failed publication or configuration check in detail and preserve its recovery action. |
| compute_draft.py | — | 252 | environment_unverified | 'Draft owner, config or version changed.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_draft.py | — | 298 | environment_unverified | 'The configuration still references the original guest draft.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_draft.py | — | 337 | environment_unverified | 'Portal SSH host key changed.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_draft.py | — | 369 | environment_unverified | 'Compute config changed.' | configuration_error. Keep the failed publication or configuration check in detail and preserve its recovery action. |
| compute_draft.py | — | 373 | environment_unverified | 'Pre-create reservation release unconfirmed.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_draft.py | — | 383 | environment_unverified | 'The original reservation is still held.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_draft.py | — | 456 | environment_unverified | 'Waiting for by-ID absence of the original guest draft.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_draft.py | — | 472 | environment_unverified | 'Compute reservation release unconfirmed.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_guest.py | — | 42 | environment_unverified | 'Guest kit operation failed. ' + (detail or 'Check the private installer log.') | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_guest.py | — | 72 | environment_unverified | 'Guest CA fingerprint unavailable.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_guest.py | — | 73 | environment_unverified | 'Staged guest proxy CA pin differs from the approved publication.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_guest.py | — | 96 | environment_unverified | 'Invalid guest operation.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_guest.py | — | 112 | environment_unverified | 'Invalid guest kit response.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_guest.py | — | 117 | environment_unverified | 'Recorded guest CPU, memory or task affinity changed. Check capacity before restarting.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_guest.py | — | 131 | environment_unverified | 'Compute lease is unavailable.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_guest.py | — | 134 | environment_unverified | 'This lease runs in plain container mode.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_guest.py | — | 161 | environment_unverified | 'Invalid guest machine identity.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_guest.py | — | 162 | environment_unverified | 'Invalid guest name.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_guest.py | — | 223 | environment_unverified | 'Invalid guest identity.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_guest.py | — | 235 | environment_unverified | 'Guest listener unverified.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_guest.py | — | 244 | environment_unverified | 'Guest tailnet identity is unavailable.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_guest.py | — | 246 | environment_unverified | 'Guest tailnet is not ready.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_guest.py | — | 265 | environment_unverified | 'Guest host key matches the container.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_guest.py | — | 267 | environment_unverified | 'Guest identity changed during admission.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_guest.py | — | 315 | environment_unverified | 'Invalid measured allocation.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_guest.py | — | 323 | environment_unverified | 'Invalid measured guest name.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_guest.py | — | 343 | environment_unverified | 'Guest name exceeds the DNS label limit.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_guest.py | — | 406 | environment_unverified | 'Invalid published UML tool set.' | configuration_error. Keep the failed publication or configuration check in detail and preserve its recovery action. |
| compute_guest_bake.py | — | 31 | environment_unverified | 'Missing release_cache.py. Reinstall the guest package.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_guest_bake.py | — | 35 | environment_unverified | 'Missing pins.env. Reinstall the guest package.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_guest_bake.py | — | 44 | environment_unverified | 'Guest inbox missing. Supply an existing --guest-inbox directory or omit it.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_guest_bake.py | — | 56 | environment_unverified | f'Missing {name}. Restore the guest package or supply the pinned file in --guest-inbox.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_guest_bake.py | — | 61 | environment_unverified | 'Guest bake digest mismatch: ' + name | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_guest_bake.py | — | 79 | environment_unverified | f'Missing {name}. Supply the public CA and its DER SHA-256 together.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_guest_bake.py | — | 82 | environment_unverified | 'Expected exactly the operator-pinned public proxy CA.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_guest_bake.py | — | 127 | environment_unverified | 'A guest inbox requires a waited update of a dedicated dot-bridge compute configuration.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_guest_bake.py | — | 201 | environment_unverified | 'Guest bake lost its dedicated snapshot binding.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_guest_bake.py | — | 214 | environment_unverified | 'Guest snapshot input staging failed. ' + detail | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_guest_tailnet.py | — | 35 | environment_unverified | 'Guest tailnet operation failed.' | Which enrollment identity and observation authorize retry or cleanup after this specific tailnet check fails? |
| compute_guest_tailnet.py | — | 45 | environment_unverified | 'Unverified persistent tailnet files.' | Which enrollment identity and observation authorize retry or cleanup after this specific tailnet check fails? |
| compute_guest_tailnet.py | — | 57 | environment_unverified | 'UML tailnet node changed.' | Which enrollment identity and observation authorize retry or cleanup after this specific tailnet check fails? |
| compute_guest_tailnet.py | — | 80 | environment_unverified | 'Installed tailbridge pin changed.' | Which enrollment identity and observation authorize retry or cleanup after this specific tailnet check fails? |
| compute_guest_tailnet.py | — | 92 | environment_unverified | 'Unsettled guest enrollment. Reap the recorded lease before another enrollment.' | Which enrollment identity and observation authorize retry or cleanup after this specific tailnet check fails? |
| compute_guest_tailnet.py | — | 94 | environment_unverified | 'Guest tailnet hostname already exists.' | Which enrollment identity and observation authorize retry or cleanup after this specific tailnet check fails? |
| compute_guest_tailnet.py | — | 120 | environment_unverified | 'Unverified tailbridge capabilities.' | Which enrollment identity and observation authorize retry or cleanup after this specific tailnet check fails? |
| compute_guest_tailnet.py | — | 184 | environment_unverified | 'Unverified guest tailnet device.' | Which enrollment identity and observation authorize retry or cleanup after this specific tailnet check fails? |
| compute_guest_tailnet.py | — | 206 | environment_unverified | 'Enrolled guest identity changed.' | Which enrollment identity and observation authorize retry or cleanup after this specific tailnet check fails? |
| compute_guest_tailnet.py | — | 216 | environment_unverified | 'Enrolled peer identity changed.' | Which enrollment identity and observation authorize retry or cleanup after this specific tailnet check fails? |
| compute_guest_tailnet.py | — | 222 | environment_unverified | 'Enrolled peer status unverified.' | Which enrollment identity and observation authorize retry or cleanup after this specific tailnet check fails? |
| compute_guest_tailnet.py | — | 224 | environment_unverified | 'Invalid enrolled guest address.' | Which enrollment identity and observation authorize retry or cleanup after this specific tailnet check fails? |
| compute_guest_tailnet.py | — | 265 | environment_unverified | 'Guest enrollment attribute unconfirmed.' | Which enrollment identity and observation authorize retry or cleanup after this specific tailnet check fails? |
| compute_guest_tailnet.py | — | 272 | environment_unverified | 'Unsettled guest enrollment. Verify the original node id.' | Which enrollment identity and observation authorize retry or cleanup after this specific tailnet check fails? |
| compute_guest_tailnet.py | — | 275 | environment_unverified | 'Guest node identity unconfirmed.' | Which enrollment identity and observation authorize retry or cleanup after this specific tailnet check fails? |
| compute_guest_tailnet.py | — | 282 | environment_unverified | 'Unattributed guest enrollment requires a device receipt.' | Which enrollment identity and observation authorize retry or cleanup after this specific tailnet check fails? |
| compute_guest_tailnet.py | — | 285 | environment_unverified | 'Guest device reference changed.' | Which enrollment identity and observation authorize retry or cleanup after this specific tailnet check fails? |
| compute_guest_tailnet.py | — | 289 | environment_unverified | 'Guest device removal unverified.' | Which enrollment identity and observation authorize retry or cleanup after this specific tailnet check fails? |
| compute_keys.py | — | 22 | environment_unverified | 'Invalid lease host key.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_keys.py | — | 27 | environment_unverified | 'Invalid lease Ed25519 key.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_keys.py | — | 39 | environment_unverified | 'Invalid compute handle.' | validation_error |
| compute_keys.py | — | 40 | environment_unverified | 'Only the current layout is created.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_keys.py | — | 45 | environment_unverified | 'Cannot secure the lease identity directory.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_keys.py | — | 55 | environment_unverified | 'OpenSSH is required for compute access.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_keys.py | — | 72 | environment_unverified | 'Invalid local client identity.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_keys.py | — | 73 | environment_unverified | 'Cannot secure the SSH key.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_keys.py | — | 88 | environment_unverified | 'Invalid lease host alias.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_keys.py | — | 95 | environment_unverified | 'Lease SSH host key changed.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_keys.py | — | 106 | environment_unverified | 'Invalid known_hosts size.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_keys.py | — | 110 | environment_unverified | 'Invalid host alias.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_keys.py | — | 139 | environment_unverified | 'Invalid SSH state.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_lifecycle.py | — | 94 | environment_unverified | 'Invalid service lease deadline.' | Was the invalid deadline supplied as input or read from a saved or observed lease, and which recovery applies? |
| compute_lifecycle.py | — | 102 | environment_unverified | 'Invalid allocation time.' | Was the invalid deadline supplied as input or read from a saved or observed lease, and which recovery applies? |
| compute_lifecycle.py | — | 103 | environment_unverified | 'Invalid compute lifetime.' | Was the invalid deadline supplied as input or read from a saved or observed lease, and which recovery applies? |
| compute_lifecycle.py | — | 116 | environment_unverified | 'Invalid lease deadline.' | Was the invalid deadline supplied as input or read from a saved or observed lease, and which recovery applies? |
| compute_lifecycle.py | — | 128 | environment_unverified | 'Lease configuration changed.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_lifecycle.py | — | 517 | environment_unverified | 'Checkpoint requires a running draft.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_lifecycle.py | — | 563 | environment_unverified | 'Compute lease changed.' | Which recorded identity or generation distinguishes lease owner, slot scope and stale generation at this check? |
| compute_rendezvous.py | — | 84 | environment_unverified | 'Invalid dot_bridge configuration.' | configuration_error. Keep the failed publication or configuration check in detail and preserve its recovery action. |
| compute_rendezvous.py | — | 86 | environment_unverified | 'Invalid dot_bridge.compute configuration.' | configuration_error. Keep the failed publication or configuration check in detail and preserve its recovery action. |
| compute_rendezvous.py | — | 88 | environment_unverified | 'Invalid dot_bridge.compute.bulk_route.' | configuration_error. Keep the failed publication or configuration check in detail and preserve its recovery action. |
| compute_rendezvous.py | — | 114 | environment_unverified | 'Rendezvous origin changed.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_rendezvous.py | — | 124 | environment_unverified | 'Rendezvous revocation is pending.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_rendezvous.py | — | 193 | environment_unverified | 'Bulk transport requires a session admission.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_rendezvous.py | — | 199 | environment_unverified | 'Compute lease is unavailable.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_rendezvous.py | — | 203 | environment_unverified | 'Compute admission changed.' | Which recorded identity or generation distinguishes lease owner, slot scope and stale generation at this check? |
| compute_rendezvous.py | — | 212 | environment_unverified | 'Lease is nearing expiry.' | Which deadline-specific code should carry the remaining lifetime and immediate recovery while this lease is still running? |
| compute_rendezvous.py | — | 247 | environment_unverified | 'Insufficient time to mint a rendezvous lease.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_rendezvous.py | — | 261 | environment_unverified | 'Invalid rendezvous handle.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_rendezvous.py | — | 277 | environment_unverified | 'Rendezvous expiry exceeds the compute lease.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_rendezvous.py | — | 278 | environment_unverified | 'Invalid rendezvous credentials.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_session.py | — | 129 | environment_unverified | "compute never touches the container's platform state (~/.codex, ~/.config, ~/.docker, /tmp/codex-*)." | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_session.py | — | 139 | environment_unverified | 'Lease guest operation refused.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_session.py | — | 147 | environment_unverified | 'Invalid guest home.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_session.py | — | 172 | environment_unverified | 'Guest router restarted. Resume admission to certify its new listener.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_session.py | — | 181 | environment_unverified | 'Lease SSH listener isolation is unverified.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_session.py | — | 239 | environment_unverified | 'Expected a private owner portal.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_session.py | — | 293 | environment_unverified | 'Container and guest SSH identities coincide.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_session.py | — | 294 | environment_unverified | 'Lease daemon identity conflicts with platform SSH.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_session.py | — | 299 | environment_unverified | 'Independent lease host-key check failed.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_session.py | — | 301 | environment_unverified | 'Invalid lease daemon port.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_session.py | — | 304 | environment_unverified | 'Lease host key changed during setup.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_session.py | — | 306 | environment_unverified | 'Guest boot identity unverified.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_session.py | — | 310 | environment_unverified | 'Lease daemon process unverified.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_session.py | — | 323 | environment_unverified | 'Container SSH key changed.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_session.py | — | 325 | environment_unverified | 'Lease SSH identity changed.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_session.py | — | 342 | environment_unverified | 'Invalid lease token.' | Which failed proof and recovery action does the caller supply for this predicate? |
| compute_session.py | — | 374 | environment_unverified | 'Guest portal did not start.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_session.py | — | 390 | environment_unverified | 'Invalid compute host.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_session.py | — | 410 | environment_unverified | 'Invalid or ambiguous compute alias.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_session.py | — | 414 | environment_unverified | 'Ambiguous guest name.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_session.py | — | 423 | environment_unverified | 'Unknown guest name.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_session.py | — | 437 | environment_unverified | 'Invalid command path.' | validation_error |
| compute_session.py | — | 454 | environment_unverified | 'Invalid portal token.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_session.py | — | 489 | environment_unverified | 'No container route.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_session.py | — | 502 | environment_unverified | 'Unknown proxy transport.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_session.py | — | 504 | environment_unverified | 'Lease portal is not started.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_session.py | — | 509 | environment_unverified | 'Container plane has no certified listener.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_session.py | — | 538 | environment_unverified | 'Local SSH pin differs from lease.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_session.py | — | 596 | environment_unverified | 'Unverified compute SSH route.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_session.py | — | 608 | environment_unverified | 'Local SSH pin differs from lease.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_session.py | — | 638 | environment_unverified | 'Container sessions require the owner portal.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_session.py | — | 646 | environment_unverified | 'Cannot quote the local SSH pin file.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_session.py | — | 692 | environment_unverified | 'SSH upload verification failed.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_session.py | — | 699 | environment_unverified | 'SSH download verification failed.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| compute_session.py | — | 712 | environment_unverified | 'Guest probe cleanup failed.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_transport.py | — | 46 | environment_unverified | 'Invalid lease daemon port.' | Which recovery code should identify this failed guest, transport or local proof independently of container identity? |
| compute_transport.py | — | 87 | environment_unverified | 'Invalid portal frame.' | Which SSH route or identity check failed here, and which verification must succeed before reconnecting or retrying? |
| container_lock.py | 159 | 181 | cloud_env_busy | 'Draft reservation changed. Run dot_bridge env gc.' | Which handoff observation distinguishes slot contention from a changed owner or generation? |
| dots_workers.py | 1306 | 1305 | cloud_env_busy | uploads[name] = {"delivery": "managed_upload", "error_code": "cloud_env_busy"} | Forward the originating admission, upload or worker code, cause and retry_after. Block untyped status rows until the producer records its verdict. |
| dots_workers.py | 1457 | 1455 | cloud_env_busy | outcomes[name] = {"status": "failed", "error_code": "cloud_env_busy", "text": ""} | Forward the originating admission, upload or worker code, cause and retry_after. Block untyped status rows until the producer records its verdict. |
| dots_workers.py | 1789 | 1781 | cloud_env_busy | 'Managed admission uncertain or already accepted.' | Keep the actual submission verdict through recovery. For uncertain or accepted submissions, prohibit a second admission and return the recorded lookup action. |
| dots_workers.py | 1792 | 1784 | cloud_env_busy | "The platform refused to start the cloud container (session limit): a container closed moments ago still holds the account's fork slot." | Replay the original typed refusal and submission verdict. Block historical entries with no recoverable cause. |
| env_access.py | 305 | 306 | environment_unverified | 'Lease changed during attachment. Run dot_bridge env status --worker HANDLE.' | Which recorded identity or generation distinguishes lease owner, slot scope and stale generation at this check? |
| env_access.py | — | 1294 | environment_unverified | 'Compute admission changed.' | Which recorded identity or generation distinguishes lease owner, slot scope and stale generation at this check? |
| env_access.py | 1275 | 1332 | environment_unverified | 'Lease changed during attachment. Run dot_bridge env status --worker HANDLE.' | Which recorded identity or generation distinguishes lease owner, slot scope and stale generation at this check? |
| env_access.py | 1496 | 1612 | cloud_env_busy | 'No free compute slot.' | Which typed refusal distinguishes configuration occupancy, local contention and service capacity for this conflict? |
| env_access.py | 1883 | 2078 | environment_unverified | 'Lease ownership changed. Run dot_bridge env gc.' | lease_owner_unverified |
| env_access.py | 1917 | 2112 | environment_unverified | 'Cleanup generation changed.' | Which recorded identity or generation distinguishes lease owner, slot scope and stale generation at this check? |
| env_access.py | 2227 | 2426 | environment_unverified | 'Lease ownership changed. Check dot_bridge env gc.' | lease_owner_unverified |
| env_access.py | 2932 | 3246 | environment_unverified | unrecognized failure in target or status lookup | Which proof type and original failure will callers attach to this fallback? |
| errors.py | 576 | 580 | cloud_env_offline | ("environment_offline", CloudEnvOfflineError), | Which caller supplies the resolved target when only upstream text is available? |
| errors.py | 577 | 581 | cloud_env_offline | ("environment is not connected", CloudEnvOfflineError), | Which caller supplies the resolved target when only upstream text is available? |
| input_staging.py | 45 | 45 | environment_unverified | 'Input staging target changed.' | What evidence identifies the staging target as a worker container? |
| input_staging.py | 57 | 57 | environment_unverified | 'Input staging target changed.' | What evidence identifies the staging target as a worker container? |
| owned_compute.py | — | 78 | environment_unverified | 'Configuration owner changed.' | Which failed proof and recovery action does the caller supply for this predicate? |
| owned_compute.py | — | 87 | environment_unverified | 'Configuration ownership or publication changed.' | Which failed proof and recovery action does the caller supply for this predicate? |
| owned_compute.py | — | 89 | environment_unverified | 'Configuration revision changed.' | configuration_error. Keep the failed publication or configuration check in detail and preserve its recovery action. |
| owned_compute.py | — | 94 | environment_unverified | 'Configuration draft changed.' | Which failed proof and recovery action does the caller supply for this predicate? |
| provider_bridge.py | 1742 | 1742 | cloud_env_busy | message | Preserve the producer code across serialization. Block existing ambiguous rows until a typed observation is available. |
### Rename targets with existing spellings or template matches

| Row | Target | Observation | Resolution |
| --- | --- | --- | --- |
| RN-0203 | --tool-set workers | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-0203 | --mcp-tool-set workers | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-0204 | worker_spawn turn_route=dot_worker | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-0205 | worker_spawn worker_tools=none | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-0205 | worker_spawn worker_tools=container | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-0206 | worker_result live_read=true | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-0207 | file_access=off\|read\|write | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-0208 | assignment | existing spelling; inspect scope | Use the schema-specific resolution in RN-0208. |
| RN-0209 | env_* lease | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-0209 | env_stop lease | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-0209 | env_start result lease | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-0209 | env_start adopt_lease | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-0210 | env_* target=dot_cloud_computer | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-0217 | delegation_start prompt | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-0306 | container_not_ready | existing spelling; inspect scope | Use the schema-specific resolution in RN-0306. |
| RN-0307 | env_target_unsupported | template match only | Block if the resolved destination exists with different contents. Check the parent, writer and stored identity before migrating. |
| RN-0316 | validation_error | existing spelling; inspect scope | Use the schema-specific resolution in RN-0316. |
| RN-0402 | dot_worker | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-0409 | turn_route=room | existing spelling; inspect scope | Reuse in the named schema only. Block migration if both fields at this depth contain distinct values. |
| RN-0413 | usage_origin=claude_code | existing spelling; inspect scope | Use the schema-specific resolution in RN-0413. |
| RN-0413 | usage_origin=claude_subagent | template match only | Use the schema-specific resolution in RN-0413. |
| RN-0414 | network_path=proxy | existing spelling; inspect scope | Reuse in the named schema only. Block migration if both fields at this depth contain distinct values. |
| RN-0601 | configuration | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-0601 | configuration list | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-0601 | configuration create | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-0601 | configuration update | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-0601 | configuration bake | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-0601 | configuration select | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-0601 | configuration add --count N | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-0604 | configuration | existing spelling; inspect scope | Use the schema-specific resolution in RN-0604. |
| RN-0604 | configurations | existing spelling; inspect scope | Use the schema-specific resolution in RN-0604. |
| RN-0606 | worker_configuration.py | template match only | Block if the resolved destination exists with different contents. Check the parent, writer and stored identity before migrating. |
| RN-0607 | D/worker-configuration.json | template match only | Block if the resolved destination exists with different contents. Check the parent, writer and stored identity before migrating. |
| RN-0801 | env --lease HANDLE | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-0801 | env stop --lease | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-0803 | lease_class=fork | existing spelling; inspect scope | Reuse in the named schema only. Block migration if both fields at this depth contain distinct values. |
| RN-0803 | lease_class=draft | existing spelling; inspect scope | Reuse in the named schema only. Block migration if both fields at this depth contain distinct values. |
| RN-0806 | scope=workspace | existing spelling; inspect scope | Reuse in the named schema only. Block migration if both fields at this depth contain distinct values. |
| RN-0806 | reason=profile_gate | existing spelling; inspect scope | Reuse in the named schema only. Block migration if both fields at this depth contain distinct values. |
| RN-0806 | reason=profile_queue | existing spelling; inspect scope | Reuse in the named schema only. Block migration if both fields at this depth contain distinct values. |
| RN-0808 | holder (slot hold), beside a new holder_kind = lease\|worker_name\|worker_key | existing spelling; inspect scope | Use the schema-specific resolution in RN-0808. |
| RN-0907 | ssh_target=guest | existing spelling; inspect scope | Reuse in the named schema only. Block migration if both fields at this depth contain distinct values. |
| RN-0907 | ssh_target=container | existing spelling; inspect scope | Reuse in the named schema only. Block migration if both fields at this depth contain distinct values. |
| RN-0910 | tailnet_node | existing spelling; inspect scope | Use the schema-specific resolution in RN-0910. |
| RN-0911 | [dot_bridge.compute] bulk_ssh_route | existing spelling; inspect scope | Reuse in the named schema only. Block migration if both fields at this depth contain distinct values. |
| RN-0914 | compute_inventory.py | existing spelling; inspect scope | Use the schema-specific resolution in RN-0914. |
| RN-0914 | record = row['compute'] | existing spelling; inspect scope | Use the schema-specific resolution in RN-0914. |
| RN-0915 | <cpus>v<ram>g<disk>d-<kind>-<UTC ms> (kind draft\|fork\|codex-cloud-task\|local-wsl) | existing spelling; inspect scope | Reuse in the named schema only. Block migration if both fields at this depth contain distinct values. |
| RN-1005 | recorder | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-1006 | dot-worker | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-1102 | member_key=member | existing spelling; inspect scope | Use the schema-specific resolution in RN-1102. |
| RN-1102 | member_key=workspace | existing spelling; inspect scope | Use the schema-specific resolution in RN-1102. |
| RN-1106 | use status | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-1106 | use bridge --client claude-code | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-1107 | install-skill --client | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-1107 | install-mcp --client | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-1108 | serve --bind | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-1111 | forwarded_gateway.py | template match only | Block if the resolved destination exists with different contents. Check the parent, writer and stored identity before migrating. |
| RN-1201 | delegation start --label | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
| RN-1202 | delegations | existing spelling; inspect scope | Reuse in the named schema only. Block migration if both fields at this depth contain distinct values. |
| RN-1205 | profile_home | existing spelling; inspect scope | Reuse in the named schema only. Block migration if both fields at this depth contain distinct values. |
| RN-1303 | file_access | template match only | Use the schema-specific resolution in RN-1303. |
| RN-1303 | file_root | existing spelling; inspect scope | Use the schema-specific resolution in RN-1303. |
| RN-1303 | file_roots | template match only | Use the schema-specific resolution in RN-1303. |
| RN-1304 | file_root.py | template match only | Block if the resolved destination exists with different contents. Check the parent, writer and stored identity before migrating. |
| RN-1304 | file_root_exec.py | template match only | Block if the resolved destination exists with different contents. Check the parent, writer and stored identity before migrating. |
| RN-1304 | file_root_path.py | template match only | Block if the resolved destination exists with different contents. Check the parent, writer and stored identity before migrating. |
| RN-1304 | file_root_turn.py | template match only | Block if the resolved destination exists with different contents. Check the parent, writer and stored identity before migrating. |
| RN-1403 | dot_worker_set.py | template match only | Block if the resolved destination exists with different contents. Check the parent, writer and stored identity before migrating. |
| RN-1404 | workers.py | template match only | Block if the resolved destination exists with different contents. Check the parent, writer and stored identity before migrating. |
| RN-1404 | worker_spec.py | template match only | Block if the resolved destination exists with different contents. Check the parent, writer and stored identity before migrating. |
| RN-1405 | slots.py | template match only | Block if the resolved destination exists with different contents. Check the parent, writer and stored identity before migrating. |
| RN-1405 | Slot | existing spelling; inspect scope | Reuse in the named schema only. Block migration if both fields at this depth contain distinct values. |
| RN-1502 | ~/.dot_bridge/members/dot-worker-limit.json | template match only | Use the schema-specific resolution in RN-1502. |
| RN-1503 | D/profile-gate.json | template match only | Block if the resolved destination exists with different contents. Check the parent, writer and stored identity before migrating. |
| RN-1505 | ~/.dot_bridge/slots/workspace-{workspace_digest}/{slot}/cooldown.json | existing spelling; inspect scope | Block if the resolved destination exists with different contents. Check the parent, writer and stored identity before migrating. |
| RN-1505 | D/cooldown.json | existing spelling; inspect scope | Block if the resolved destination exists with different contents. Check the parent, writer and stored identity before migrating. |
| RN-1506 | D/profile-gateway.json | template match only | Block if the resolved destination exists with different contents. Check the parent, writer and stored identity before migrating. |
| RN-1506 | D/profile-gateway-token.txt | template match only | Block if the resolved destination exists with different contents. Check the parent, writer and stored identity before migrating. |
| RN-1507 | D/workers/fork-creation-slot-{index}.lock | template match only | Block if the resolved destination exists with different contents. Check the parent, writer and stored identity before migrating. |
| RN-1508 | D/room-daily-limit.json | template match only | Use the schema-specific resolution in RN-1508. |
| RN-1509 | D/profile-pools.json | template match only | Block if the resolved destination exists with different contents. Check the parent, writer and stored identity before migrating. |
| RN-1510 | D/workers/container-owner.json | template match only | Block if the resolved destination exists with different contents. Check the parent, writer and stored identity before migrating. |
| RN-1512 | member_digest or profile_pool_id | existing spelling; inspect scope | Use the schema-specific resolution in RN-1512. |
| RN-1512 | --by member | existing spelling; inspect scope | Use the schema-specific resolution in RN-1512. |
| RN-1513 | lease | existing spelling; inspect scope | Use the schema-specific resolution in RN-1513. |
| RN-1514 | container | existing spelling; inspect scope | Reuse in the named schema only. Block migration if both fields at this depth contain distinct values. |
| RN-1515 | health(member_digest TEXT PRIMARY KEY), or workspace_digest if the caller audit finds workspace keys | existing spelling; inspect scope | Use the schema-specific resolution in RN-1515. |
| RN-1518 | D/workers/container-worker.lock | template match only | Block if the resolved destination exists with different contents. Check the parent, writer and stored identity before migrating. |
| RN-1603 | $script:LaunchEnv | existing spelling; inspect scope | Use the schema-specific resolution in RN-1603. |
| RN-1605 | cg_profile discover | existing spelling; inspect scope | Use the schema-specific resolution in RN-1605. |
| RN-1606 | gateway.defaultTurnRoute dot_worker\|room\|codex_worker\|room | existing spelling; inspect scope | Reuse in the named schema only. Block migration if both fields at this depth contain distinct values. |
| RN-1606 | gateway.workerTools container | existing spelling; inspect scope | Reuse in the named schema only. Block migration if both fields at this depth contain distinct values. |
| RN-1703 | Dot workers | existing wording or label | Reuse in the named schema only. Block migration if both fields at this depth contain distinct values. |
| RN-1703 | container Dot workers | existing wording or label | Reuse in the named schema only. Block migration if both fields at this depth contain distinct values. |
| RN-1801 | container_admission.container_fork_slot.scope=member | existing spelling; inspect scope | Reuse in the named schema only. Block migration if both fields at this depth contain distinct values. |
| RN-1904 | compute extend LEASE --ttl D | existing spelling; inspect scope | Reuse only in the named command or tool. Block if its dispatcher already binds this name to a different argument or action. |
<!-- /generated:rename_tables -->

## 6. One-time migrations

<!-- generated:rename_migrations -->
| One-time migration (on update and first start, idempotent, with a backup) | Renames |
| --- | --- |
| cleanup_paths_recognize_old_guest_names | RN-0915 |
| migrate_affinity_health | RN-1515 |
| migrate_analytics_records | RN-1512 |
| migrate_bake_receipt | RN-1513 |
| migrate_cg_profile_gateway_keys | RN-0411, RN-0504, RN-1606 |
| migrate_cg_profile_keys | RN-1203 |
| migrate_compute_config_bulk_route | RN-0911 |
| migrate_compute_records | RN-0906, RN-0907, RN-0909, RN-0910 |
| migrate_configuration_readiness | RN-1514 |
| migrate_container_owner | RN-1510 |
| migrate_dot_worker_limit_records | RN-1502 |
| migrate_fleet_state | RN-1205 |
| migrate_fork_creation_slots | RN-1507 |
| migrate_gateway_records | RN-0408 |
| migrate_hedge_records | RN-1516 |
| migrate_lease_rows | RN-0803, RN-0805, RN-1511 |
| migrate_lock_names (lock files hold no data; update stops gateways first) | RN-1518 |
| migrate_profile_gate | RN-1503 |
| migrate_profile_gateway_record | RN-1506 |
| migrate_profile_pool_files | RN-1102, RN-1109 |
| migrate_profile_pools | RN-1509 |
| migrate_room_daily_limit | RN-1508 |
| migrate_setup_stamp | RN-1517 |
| migrate_slot_hold_fields | RN-0808 |
| migrate_slot_root | RN-1501, RN-1504, RN-1505, RN-1803 |
| migrate_usage_records | RN-0409, RN-0413, RN-0416 |
| migrate_worker_configuration_selection | RN-0607 |
| migrate_worker_strategy_values | RN-0502 |
| rebake_portal_relay_once | RN-0912 |
<!-- /generated:rename_migrations -->

Each step runs on `update` and on first start: read the old name; if the new name is absent, write it, keep a backup
beside the file, and log one line naming what moved; if both exist, leave the new one and record the conflict; never
delete a held slot, a running gateway record or a lease row. `update` stops the profile gateways first so no process
holds an old lock name. Running a step twice changes nothing. After the migration the code reads only the new names.

## 7. Help text that is not a rename

`CLI-HELP-AUDIT.md` section 3 holds 115 help-string replacements (H01-H62 dot_bridge, P01-P13 MCP, W01-W10 README,
C01-C26 cg_profile, K01-K04 skills). A finding with no `requires` uses today's names and belongs to G01 (the 0.1.x
patch). A finding with `requires` names a name that exists only after those renames and ships with them in 0.2.0;
23 findings carry `requires` today. `validate.py` fails when a proposed text names a rename target without
requiring it (RT-16). Rule: a help text that states a scope after fix #5 waits for G18; until then it says "per
workspace on this Windows user".

## 8. Decisions

All decisions are decided (2026-12-19): by the operator, or as session defaults the operator set.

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

## 9. The operator's global CLAUDE.md (group G17, rename RN-1705)

**Operator approves; the bridge never edits this file.** Current lines (loaded by every session):

```
Skip these skills for ordinary local work.
Use dot-bridge for agent_spawn. Choose dot-bridge-operator for gateways. Choose dot-bridge-cloud for containers. Use dot-bridge-remote for remote setup. Choose cg-profile for Windows profiles.
Before delegation, check tools/list and agent_capabilities if available. Verify profile, credits and file roots. Check the confirmed route, fallback, model and effort. Run operator commands on the gateway host. Workers use their own shell.
```

Proposed replacement, to apply when 0.2.0 is installed (the names it uses exist only from 0.2.0: `worker_spawn`,
`bridge_capabilities`, `dot-bridge-compute`):

```
Skip these skills for ordinary local work.
Use dot-bridge for worker_spawn and Dot workers. Choose dot-bridge-operator for gateways. Choose dot-bridge-compute for compute-only use: leases, configurations and the tailnet. Use dot-bridge-remote for remote setup. Choose cg-profile for Windows profiles.
Before worker_spawn, check tools/list and bridge_capabilities if available. Verify the profile, credits and file roots. Check the confirmed turn route, fallback, model and effort. Run operator commands on the gateway host. Dot workers use their own shell.
```

Generated skill header: every installed skill, the capabilities INDEX (R capabilities.py:13-21), the cg_profile
README and the install-skill CLAUDE.md and AGENTS.md blocks carry the same text as one paragraph
(`[shared_texts] capabilities_index`):

```
Skip these skills for ordinary local work. Use dot-bridge for worker_spawn and Dot workers. Choose dot-bridge-operator for gateways. Choose dot-bridge-compute for compute-only use: leases, configurations and the tailnet. Use dot-bridge-remote for remote setup. Choose cg-profile for Windows profiles. Before worker_spawn, check tools/list and bridge_capabilities if available. Verify the profile, credits and file roots. Check the confirmed turn route, fallback, model and effort. Run operator commands on the gateway host. Dot workers use their own shell.
```

The naming checker reads the operator's CLAUDE.md read-only and reports stale names at info level
(CHECKER-SPEC.md section 3).
