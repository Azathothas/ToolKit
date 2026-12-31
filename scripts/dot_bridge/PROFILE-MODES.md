# Local profile creation modes at 53bcfa139ccb

D stands for the profile's .dot_bridge directory. The README file inventory names persistent records and their writers.
This audit describes new Linux inodes, without inherited access ACLs. Reopening an existing inode generally preserves its mode.
Each triple below follows umask 022, 002, 000, in that order.

| Creation path in src/dot_bridge | Directory modes | Regular file modes |
|---|---|---|
| profile_paths.py:13, including missing intermediate directories inside D | 700/700/700 | — |
| fileio.py:473, including agents, workers, env, machines, sessions, bindings, replay and locks | 700/700/700 | — |
| profile_locks.py:38, including implicit parents of pool, lease, and fleet locks | 700/700/700 | 600/600/600 |
| fileio.py:386, documentation.py:98, sessions JSON writers, backup and journal replacement via mkstemp | 700/700/700 | 600/600/600 unless an explicit mode is applied |
| result_files.py:454, pinned checkpoint and identity directories | 700/700/700 | 600/600/600 for private staging |
| analytics.py:1299, events.py:262, fileio.py:241, exec_recorder.py:362, documentation.py:313 | inherited | 600/600/600 |
| gateway_share.py:202, compute_record lease locks, stream_log.py:44, refusal_markers.py:77, podssh_login.py:335 | inherited or 700/700/700 | 600/600/600 |
| codex_limits.py:172,173, deferred quota markers | 700/700/700 | 600/600/600 |
| compute_fleet.py:72, compute_autostart.py:47, env_access.py:3263, affinity.py:312 | 700/700/700 | variable by writer below |
| mcp_front.py:192–193 | D 700/700/700, mcp-front 755/775/777 | listing 600/600/600 |
| user_scheduler.py:332–333, standalone lease timer diagnostic | new D and logs 755/775/777 | 644/664/666 |
| rpc_log.py:95, machine_supervisor.py:933, machines.py:521, gateway.py:2226 | 700/700/700 via setup | 644/664/666, including rotated logs |
| affinity.py:374, pool routing database and persistent rollback journal | 700/700/700 | normally 644/644/644 with SQLite's Unix VFS default 0644 |
| compute_autostart.py:182, compute_maintenance.py:292, lease_space.py:23, cloud_worker_env.py:1886 | inherited | 644/664/666 |
| delegate.py:201,1271, fleet.py:722, gateway.py:1710,2262, machines.py:310,320,514,653 | inherited | 644/664/666 |
| save_restore.py:188–219, recipe archive and steps | 700/700/700 | 644/664/666 |
| compute_save.py:163, save_restore.py:247, podssh_package.py:141 | 700/700/700 | 600/600/600 data, 700/700/700 executable launcher or client |
| gateway_share.py:320, remote_mcp.py:127, activity pages and published TLS material | inherited or 700/700/700 | 600/600/600 |

For arbitrary export destinations, env_access.py:982 and compute_calls.py:513 create data with 644/664/666.
ResultWriter stages privately and applies the selected output mode at publication.
User-selected exports, shared destinations, installed programs and guest-side code have distinct permission contracts.
Windows uses ACLs. Unix mode triples do not describe its access checks.

## What another local user can reach

Directory read permission lists names. Search permission on every ancestor permits lookup by name.
A private home or D blocks both contents and lookup from outside that ancestor, absent ACLs or elevated privileges.
A writer that starts under a pre-existing searchable D cannot rely on the new-profile boundary.

| Data | What accessible names or bytes disclose | Normal barrier on a fresh profile |
|---|---|---|
| agents, delegations, workers, bindings and replay | Worker and turn identifiers, prompts, replies, attachments and delivery records | D, private data directories and private payloads |
| env, compute-fleets, machines and saves | Lease handles, aliases, group membership, assignments, snapshots and recovery archives | D and private directories. Recipe archives and steps have ordinary file modes. |
| compute-ssh, machines/tls, remote MCP and tunnel | Login identities, TLS keys, tokens, configuration and lease names | D and private key files. Open directory listings can disclose handles without exposing private key bytes. |
| pools and affinity.sqlite3, including its journal | Account and workspace associations, request fingerprints, conversation routes and recent state | D, pools and pool member directory |
| diagnostic, gateway-child and supervisor logs | Operational activity, errors, process information and route or machine identifiers | D and the log parent, except when the standalone scheduler creates the tree first |
| mcp-front | Cached tool names, schemas and server capabilities | D and private listing file. The cache directory itself permits listing. |
| autostart, look, stop, cancel, wake, warning and configuration markers | Timer state, lease and operation names, control actions or identifiers. Most marker files are empty. | D and, where applicable, a private subsystem directory |
| session locks, telemetry and receipts | Presence, timing and identifiers, request counts and usage | D and private files |

If the scheduler creates D first, the three tested umasks all permit other users to traverse it when the profile home permits traversal.
Under 002 or 000 an open directory can also permit entry replacement by the group or everyone, respectively.
The profile owner can intentionally grant exactly the same mode as a legacy mkdir. A mode, owner and reserved pathname do not record that intent.

## Writer call sites

These lines refer to the audited commit. A lock creates its file at acquisition.
Paths and explicit mode arguments determine whether a generic call writes profile state or a user-selected export.
The table indexes calls to the common mechanisms. The creation table above identifies direct writers and exceptions.

| Module | Directory (700) | Lock (600) | Atomic data or append (600 unless explicitly overridden) |
|---|---|---|---|
| affinity.py | 312 | — | — |
| agents.py | 10335, 10399 | 1017, 1412, 1413, 1758, 1782, 7392, 10750 | 1724, 6498, 6670, 7489, 8492, 8537, 8567, 9714, 10754, 11921 |
| analytics.py | 1243 | 1265 | 992, 1251 |
| auth.py | — | 984, 1228, 1315, 1426 | 470, 898, 991, 1681, 1777, 1824 |
| backend.py | 1450 | — | — |
| catalog.py | — | — | 605 |
| claude.py | — | 404 | 282, 328 |
| cli.py | — | — | 4850 |
| client_entries.py | — | 151 | — |
| cloud_slots.py | 250 | 453 | — |
| cloud_worker_env.py | 1351, 1800, 1885, 1907, 2818, 3191 | 1801, 2283, 2394, 2850 | 1364, 1756 |
| codex_limits.py | — | 226, 348, 491 | 102, 213, 214, 246, 352, 501 |
| compute_autostart.py | 47 | 48 | — |
| compute_configurations.py | 238, 274 | 227, 249 | — |
| compute_fleet.py | 72 | 215, 1270 | 176 |
| compute_job.py | 368 | 369 | 376, 965 |
| compute_maintenance.py | — | 58 | — |
| compute_platform.py | 139 | — | 115, 157 |
| compute_record.py | — | 430, 516 | 476, 492 |
| compute_repeat.py | 160 | 125, 141, 155, 161 | — |
| compute_replace_end.py | 217 | 222 | 237 |
| compute_replace_plan.py | — | 86, 153 | 260, 264 |
| compute_save.py | 720, 741, 761 | 726 | — |
| compute_session.py | 1444, 1445 | 1446 | 1454 |
| compute_spare.py | — | 67 | 63 |
| compute_ssh_profiles.py | — | — | 79 |
| compute_switch.py | 34 | — | 36 |
| container_lock.py | 93, 203 | 94, 119, 151 | 138 |
| contract.py | 622 | — | 643 |
| delegate.py | 194, 1102 | 289, 337, 1103, 1201, 1268, 1624, 1732 | 372, 486, 1112, 1234, 1249, 1736 |
| direct_tailnet.py | — | — | 262 |
| documentation.py | 98, 312 | — | — |
| dot_limits.py | 359 | 364 | 380, 816, 1268 |
| dots_workers.py | 64 | 65 | — |
| drift.py | 29 | — | 47 |
| env_access.py | 357, 542, 977, 2487, 3263 | 275, 545, 1563, 1751, 2388, 3500 | 359, 1700, 1702, 1717, 3267 |
| events.py | 215 | 216, 402 | 235, 242, 271, 273 |
| exec_proxy.py | 533 | — | 542 |
| exec_recorder.py | 357 | — | — |
| faults.py | 112 | — | 53 |
| fileio.py | 386, 473, 667 | 309, 668 | 312, 422, 709 |
| fitness_delivery.py | — | 87 | 37 |
| fleet.py | 862, 932, 948 | 530, 611, 723, 810 | 437, 456, 481, 575, 596, 730, 758, 793 |
| fork_ledger.py | — | 115 | 147 |
| gateway.py | 1006, 1853 | 581, 1431, 1733, 1854 | 604, 659, 1007, 1154, 1407, 1409, 1475, 1639, 1670, 2022, 2205, 2219, 2231 |
| gateway_restart.py | — | 359 | 312, 335, 396 |
| gateway_share.py | 200, 358 | 360, 375 | — |
| headless.py | — | 338, 348, 361 | 95 |
| hedge.py | 177 | — | 178 |
| hosts.py | 548 | 549 | 528, 560 |
| http_server.py | 1238 | — | 1240 |
| install_mcp.py | 798, 1407, 1474 | 808, 1410 | 365, 369, 477, 478, 502, 1370, 1373, 1891 |
| limit_wait.py | — | — | 404 |
| machine_supervisor.py | — | 940 | 823 |
| machine_workers.py | 255, 340, 648 | 257 | 267, 832 |
| machines.py | 151, 152 | 157, 470, 503 | 191, 688 |
| managed_usage.py | — | — | 50 |
| mcp_front.py | — | — | 194 |
| mcp_profiles.py | 422, 461 | 40, 282 | 444, 449 |
| network_health.py | — | — | 185 |
| podssh_login.py | 334 | — | — |
| podssh_package.py | 125, 126, 128 | 90, 133 | 141, 145, 166 |
| podssh_pool.py | 241, 348 | 122, 210, 277 | 57 |
| pool.py | — | 507 | — |
| post_install.py | 75, 453 | 207 | — |
| pricing.py | — | — | 376, 479 |
| profile_locks.py | 39 | — | — |
| profile_paths.py | 27, 28 | — | — |
| profiles.py | 630, 654 | 631, 656, 705 | 638, 671, 712 |
| provider_bridge.py | 1772 | 1774 | 1818, 1820 |
| quota_cache.py | 48 | — | 49 |
| recovery.py | — | 63, 320, 383 | 69, 337, 352 |
| refusal_markers.py | 74 | 75, 87 | 119 |
| release_layout.py | — | — | 98 |
| remote_mcp.py | 134, 240, 757 | 135, 241 | 130, 142, 232, 332, 635, 760, 766, 768, 771 |
| renewal.py | 136 | — | — |
| replay.py | 1653 | 1603, 1604, 1726, 1808, 1810 | 969, 1155, 1263 |
| result_files.py | — | — | 1179 |
| retained_inputs.py | — | 467 | 497 |
| rpc_log.py | 95 | 86 | — |
| sessions.py | 190, 275, 281, 290, 310, 361 | 276, 282, 291, 311, 363 | 194, 199, 240 |
| share_folder.py | 62 | 63 | 228 |
| stream_log.py | 42 | 67 | 117 |
| supervise_store.py | 154 | 164 | — |
| tailnet_worker.py | 1118, 1749 | 1119 | — |
| update_clients.py | — | 395 | 413 |
| updater.py | — | 976, 1231 | 431, 483, 599, 941, 1005, 1610, 1639, 1641 |
| upload_slots.py | 64 | 44 | — |
| upstream.py | — | — | 155, 526 |
| usage_sources.py | — | — | 339 |
| work_placement.py | — | 41 | — |
| worker_plane.py | 697, 2590, 3969 | 698, 756, 2078, 2079, 2081, 2103, 2222, 2223, 2236, 2334, 2335, 2569, 2586, 3530, 3647, 3671, 3970, 4229, 4802 | 705, 837, 840, 3103, 3387, 5040 |

## Additional creation paths

| Local writer | Item | Base modes under 022 / 002 / 000 | Parent barrier |
|---|---|---|---|
| compute_keys.py:87 | SSH public half made by the key generator | 644/644/644 on the tested OpenSSH build | Private lease identity directory |
| result_files.py:395, called by compute_keys.py:122, compute_group.py:279, compute_session.py:754 and compute_rendezvous.py:104 | Host pins, group pairing and access tokens | 644/664/666 for new output when imported under the respective umask. Replacing a file preserves its previous mode. | Private lease identity directory |
| result_files.py:395, called by compute_checkpoint.py:76,326,427 | Retirement receipts, partial blocks and finished checkpoint archives | Same publication mode as host pins | Private checkpoint directory |
| faults.py:113,400 | Diagnostic fault-test directory and hashed operation log | 700/700/700 directory, 644/664/666 log | Private random directory |
| remote_mcp.py:272–331 | Temporary TLS configuration, certificate requests, serial and certificates | Ordinary text 644/664/666. OpenSSL selects key modes. Final material 600/600/600. | Private temporary directory |

The complete named file-family inventory and descriptions are in registry.py and the README file inventory.
Examples also include bindings, gateway shares, deferred quota events, upload reservations and per-account configuration receipts.


## Profile home outside D

The enclosing home can also contain client-managed or deliberately shared data. D cannot protect sibling paths.

| Base writer | Item | Modes under 022 / 002 / 000 |
|---|---|---|
| auth.py:1307,470 | Missing profile home and refreshed sign-in JSON | Home 755/775/777. Replacement sign-in document 600/600/600. |
| auth.py:984,1228,1315,1426 | Refresh and authentication locks in the home | Ordinary lock creation 644/664/666. Names reveal coordination activity. |
| documentation.py:98, hosts.py:548 | Hints and installed skills | New ordinary parent directories 755/775/777. Staged documents 600/600/600. |
| fileio.py:677,707 | User-selected settings | Missing parents 755/775/777. New file 600/600/600. Replacement preserves the prior mode. |
| install_mcp.py:413,423 | Configuration or catalog backups beside the source | Exclusive creation 600/600/600, followed by copystat. Final access matches the source. |
| supervise_store.py:154,164 | Supervision directory, job records and locks | Directory 700/700/700. Data and locks 600/600/600. |
| install_mcp.py:1474,1492,1505 | Launchers when explicitly installed under a profile home | Bin directory uses ordinary creation outside D. POSIX shell launchers require execute permission. |

Session histories and the client log database appear in the README inventory as inputs to reporting.
Output directed to an arbitrary workspace follows the destination's export contract.
