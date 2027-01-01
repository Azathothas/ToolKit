# SPDX-License-Identifier: 0BSD
"""Explicit ownership and offline argument fixtures. New surfaces require a recipe."""

from . import compute_clone, compute_replace_gate
from .agent_spec import DOTS_CONTEXT_WINDOW_MIN
from .reference import (
    CLAUDE_GUIDE,
    CLOUD_CLEANUP,
    COMPUTE_ONLY,
    GATEWAY_GUIDE,
    GATEWAY_POINTER,
    MANAGED_PACKAGES,
    MUTATION_POLICY,
    USAGE_GUIDE,
)

OWNERS = {
    "dot-bridge": {
        "description": (
            "Run, follow up, recover or close Dot workers or opt-in Codex workers over "
            "stdio or HTTP. Check credits, assignments, file results and route evidence."
        ),
        "tools": [
            "worker_spawn",
            "worker_send",
            "worker_list",
            "worker_wait",
            "worker_result",
            "worker_adopt",
            "worker_close",
            "bridge_capabilities",
            "dot_delegate",
            "dot_delegate_status",
            "dot_delegate_wait_any",
            "dot_delegate_cancel",
            "dot_delegate_list",
        ],
        "examples": {"mcp": "mcp"},
    },
    "dot-bridge-operator": {
        "description": (
            "Inspect profiles, operate the gateway, route room or "
            "project work, review usage and logs, diagnose failures and test clients."
        ),
        "tools": [
            "dot_list",
            "dot_send",
            "dot_read",
            "dot_react",
            "dot_mark_read",
            "dot_upload_file",
            "dot_download_file",
            "dot_elicitation_get",
            "dot_elicitation_respond",
            "dot_threads",
            "dot_start_thread",
            "dot_computers",
            "dot_computer_action",
            "dot_cloud_computer_status",
            "dot_cloud_computer_action",
            "dot_runtime_action",
            "dot_automations",
            "dot_automation_action",
            "dot_activity",
            "dot_plugins",
            "dot_usage",
            "dot_models",
            "dot_supervise",
            "dot_project_run",
            "dot_project_fanout",
            "dot_project_list",
            "dot_project_status",
            "dot_project_reset",
            "dot_project_archive",
            "dot_analytics",
            "dot_quota",
            "dot_exec_agents",
            "dot_exec_activity",
            "dot_exec_command_output",
            "dot_exec_kill",
        ],
        "examples": {
            "version": "version",
            "status": "status --json",
            "backups": "backups list",
            "backups list": "backups list",
            "backups prune": "backups prune --dry-run",
            "renew-sign-in": "renew-sign-in --profile demo",
            "delegate": "delegate review",
            "profiles": "profiles",
            "events": "events --all-profiles --follow",
            "watch-codex": "watch-codex events.jsonl --once",
            "logs": "logs review",
            "dot": "dot --help",
            "dot list": "dot list",
            "dot send": "dot send hello",
            "dot read": "dot read",
            "dot react": "dot react MSG_ID thumbs_up",
            "dot mark-read": "dot mark-read",
            "dot upload": "dot upload input.txt",
            "dot download": "dot download FILE_ID report.txt",
            "dot elicitation": "dot elicitation MSG_ID",
            "dot threads": "dot threads",
            "dot computers": "dot computers",
            "local-work": "local-work --help",
            "local-work register": "local-work register --display-name build-host",
            "local-work serve": "local-work serve",
            "local-work attach": "local-work attach",
            "local-work detach": "local-work detach",
            "local-work status": "local-work status",
            "dot cloud-computer": "dot cloud-computer",
            "dot runtime": "dot runtime pause",
            "dot automations": "dot automations",
            "dot activity": "dot activity",
            "dot plugins": "dot plugins",
            "usage": "usage",
            "models": "models --workers",
            "models defaults": "models defaults --model gpt-6.2-sol --effort low --dry-run",
            "quota": "quota --all-profiles",
            "analytics": "analytics",
            "stats": "stats",
            "project": "project --help",
            "project run": "project run alpha review",
            "project fanout": "project fanout --tasks-file tasks.json",
            "project list": "project list",
            "project status": "project status alpha",
            "project reset": "project reset alpha",
            "project archive": "project archive alpha",
            "project gc": "project gc",
            "dot watch": "dot watch",
            "fleet": "fleet list",
            "fleet run": "fleet run docs --brief brief.md",
            "fleet send": "fleet send docs --message next.md",
            "fleet list": "fleet list",
            "fleet watch": "fleet watch docs",
            "fleet stop": "fleet stop docs",
            "machine": "machine list",
            "machine add": "machine add HOST --install-client",
            "machine run": "machine run HOST NAME prompt.md",
            "machine status": "machine status HOST",
            "machine wait": "machine wait worker/HOST/NAME job/LEASE/JOB --timeout 30m",
            "machine answer": "machine answer HOST NAME",
            "machine send": "machine send HOST NAME next.md",
            "machine kill": "machine kill HOST NAME",
            "machine list": "machine list --json",
            "machine check": "machine check build1",
            "machine remove": "machine remove build1",
            "doctor": "doctor",
            "contract": "contract",
            "acceptance": "acceptance",
            "gateway": "gateway status --owner-only",
            "pool": "pool --help",
            "pool list": "pool list --json",
            "pool remove": "pool remove team",
            "pool create": "pool create team --members primary,secondary --same-workspace --share-history",
            "recovery": "recovery status",
            "recovery status": "recovery status --json",
            "recovery reconcile": "recovery reconcile REF",
            "recovery clear": "recovery clear REF",
            "replay": "replay status",
            "replay status": "replay status --json",
            "replay resolve": "replay resolve REF",
            "replay stop": "replay stop REF",
            "acp": "acp",
            "exec": "exec --help",
            "exec wrap": "exec wrap --print-wiring",
            "exec proxy": "exec proxy",
            "exec watch": "exec watch",
            "exec agents": "exec agents",
            "exec activity": "exec activity THREAD_ID",
            "exec output": "exec output CALL_ID",
            "exec kill": "exec kill THREAD_ID --dry-run",
            "exec-recorder": "exec-recorder",
        },
    },
    "dot-bridge-compute": {
        "description": (
            "Run compute without a Dot worker. Manage leases, configurations, snapshots and container Dot workers. "
            "Join, inspect or leave a tailnet. Use tailnet ssh or scp, move files and check lease lifetime."
        ),
        "tools": [
            "env_exec",
            "env_read",
            "env_write",
            "env_status",
            "env_start",
            "env_stop",
            # R2: env_* parity and tool set compute.
            "env_ls",
            "env_push",
            "env_pull",
            "env_info",
            "env_history",
            "compute_up",
            "compute_list",
            "compute_status",
            "compute_exec",
            "compute_job",
            "compute_push",
            "compute_pull",
            "compute_back",
            "compute_away",
            "compute_extend",
            *(("compute_clone",) if compute_clone.OFFERED else ()),
            *(("compute_replace",) if compute_replace_gate.OFFERED else ()),
            "compute_down",
            "compute_checkpoint",
            "compute_reap",
        ],
        "examples": {
            "env": "env --help",
            "env preflight": "env preflight --target pc",
            "env start": "env start",
            "env stop": "env stop --worker HANDLE",
            "env gc": "env gc",
            "env status": "env status --worker NAME",
            "env info": "env info --worker NAME",
            "env docker": "env docker --help",
            "env docker start": "env docker start --help",
            "env docker configure": "env docker configure REGISTRY --username USER --worker HANDLE",
            "env exec": "env exec --worker NAME -- hostname",
            "env read": "env read --worker NAME /workspace/in",
            "env write": "env write --worker NAME /workspace/in --text data",
            "env ls": "env ls --worker NAME /workspace",
            "env push": "env push --worker NAME input.txt /workspace/in",
            "env pull": "env pull --worker NAME /workspace/in output.txt",
            "env history": "env history",
            "compute": "compute list --offline",
            **({"compute clone": "compute clone dev --dry-run --json"} if compute_clone.OFFERED else {}),
            **({"compute replace": "compute replace dev --json"} if compute_replace_gate.OFFERED else {}),
            "compute up": "compute up dev --ttl 2h --json",
            "compute apply": "compute apply dev --dry-run",
            "compute spec": "compute spec list",
            "compute spec list": "compute spec list",
            "compute spec show": "compute spec show dev",
            "compute spec check": "compute spec check build.toml",
            "compute spec from": "compute spec from dev",
            "compute autostart": "compute autostart status --json",
            "compute connections": "compute connections status --json",
            "compute guest": "compute guest ident LEASE",
            "compute ssh": "compute ssh LEASE -- id -un",
            "compute attach": "compute attach LEASE",
            "compute proxy": "compute proxy LEASE.dbr",
            "compute known-host": "compute known-host LEASE.dbr",
            "compute copy": "compute copy dev.dbr:/workspace/file ./file",
            "compute ssh-config": "compute ssh-config",
            "compute save": "compute save dev",
            "compute checkpoint": "compute checkpoint LEASE --json",
            "compute status": "compute status LEASE --json",
            "compute reap": "compute reap LEASE --json",
            "compute repair": "compute repair LEASE --json",
            "compute down": "compute down dev --save",
            "compute back": "compute back --json",
            "compute away": "compute away --json",
            "compute extend": "compute extend LEASE --ttl 90m --json",  # Or several names with --to-most.
            "compute quiet": "compute quiet LEASE --until 2027-01-01T12:00Z",
            "compute keep": "compute keep LEASE --for 48h --json",
            "compute list": "compute list --json",
            "compute reservations": "compute reservations --json",
            "compute health": "compute health --json",
            "compute history": "compute history --since 30d --markdown",
            "compute find": "compute find builds --json",
            "compute note": 'compute note LEASE --purpose "nightly builds"',
            "compute top": "compute top --json",
            "compute assign": 'compute assign LEASE "build team"',
            "compute each": "compute each -- uptime",
            "compute measure": "compute measure dev",
            "compute check": "compute check dev --json",
            "compute unsaved": "compute unsaved dev",
            "compute job": "compute job list",
            "compute job start": "compute job start dev --name check -- uname -s",
            "compute job list": "compute job list",
            "compute job log": "compute job log dev check",
            "compute job wait": "compute job wait dev check",
            "compute job stop": "compute job stop dev check",
            "compute grow": "compute grow HANDLE 80 --json",
            "compute share": "compute share HANDLE --to bob --for 8h --json",
            "compute group": "compute group HANDLE --join team --json",
            "dot-worker": "dot-worker list",
            "tailnet": "tailnet --help",
            "tailnet setup": "tailnet setup --tailscale-credential-file FILE --dry-run --json",
            "tailnet status": "tailnet status --worker NAME --live",
            "tailnet join": "tailnet join --worker NAME --tailscale-credential-file FILE",
            "tailnet leave": "tailnet leave --worker NAME --tailscale-credential-file FILE",
            "tailnet reap": "tailnet reap --tailscale-credential-file FILE --dry-run",
            "tailnet ssh": "tailnet ssh --worker NAME -- hostname",
            "tailnet scp": "tailnet scp --worker NAME -- input.txt :/workspace/input.txt",
            "configuration": "configuration --help",
            "configuration list": "configuration list --json",
            "configuration show": "configuration show",
            "configuration pool": "configuration pool --help",
            "configuration pool add": "configuration pool add 1",
            "configuration pool update": "configuration pool update --dry-run",
            "configuration delete": "configuration delete 'dot-bridge vm-pool 2' --dry-run",
            "configuration create": "configuration create",
            "configuration update": "configuration update",
            "configuration build": "configuration build",
            "configuration verify": "configuration verify",
            "configuration offline": "configuration offline",
            "configuration select": "configuration select base",
        },
    },
    "dot-bridge-remote": {
        "description": (
            "Install, update or distribute the bridge. Connect Codex "
            "or Claude Code, wire a provider or remote HTTP MCP tunnel and verify client copies."
        ),
        "tools": [],
        "examples": {
            "update": "update --dry-run",
            "post-install": "post-install --dry-run",
            "mcp-probe": "mcp-probe --url http://127.0.0.1:18426/mcp --token-file FILE",
            "remote-mcp": "remote-mcp HOST",
            "install-mcp": "install-mcp --dry-run",
            "setup-profile": "--codex-home HOME setup-profile --dry-run",
            "install-provider": "install-provider --port 18426 --dry-run",
            "use": "use status",
            "claude": "claude --dry-run",
            "install-skill": "install-skill --target codex --dry-run",
            "install": "install --dry-run",
            "serve": "serve --token-file FILE",
        },
    },
    "cg-profile": {
        "description": (
            "Create and isolate Windows ChatGPT profiles, select a "
            "backend, set up MCP, install launchers, recover settings and verify shortcuts."
        ),
        "tools": [],
        "examples": {},
    },
}

# These calls are parsed, never dispatched. Supply real IDs only at the client.
ARGUMENTS = {
    "worker_spawn": dict(name="review", prompt="Review the parser", context_window=DOTS_CONTEXT_WINDOW_MIN),
    "worker_send": dict(name="review", message="Check the empty case"),
    "worker_wait": dict(names=["review"], timeout=25),
    "worker_result": dict(name="review", offset=0),
    "worker_close": dict(name="review"),
    "worker_adopt": dict(name="review"),
    "dot_send": dict(text="Review the parser"),
    "dot_react": dict(message_id="MSG_ID", reaction="thumbs_up"),
    "dot_upload_file": dict(path="input.txt"),
    "dot_download_file": dict(file_id="FILE_ID", dest_path="report.txt"),
    "dot_elicitation_get": dict(message_id="MSG_ID"),
    "dot_elicitation_respond": dict(message_id="MSG_ID", response={"action": "decline"}),
    "dot_computer_action": dict(action="connect", environment_id="ENV_ID"),
    "dot_cloud_computer_action": dict(action="wake"),
    "dot_runtime_action": dict(action="resume"),
    "dot_automation_action": dict(action="set_status", payload={"id": "JOB_ID", "status": "paused"}),
    "dot_delegate": dict(task="Review the parser", wait=False),
    "dot_delegate_status": dict(id="JOB_ID"),
    "dot_delegate_wait_any": dict(ids=["JOB_ID"]),
    "dot_delegate_cancel": dict(id="JOB_ID"),
    "dot_supervise": dict(action="status", job_id="review"),
    "dot_project_run": dict(project_id="alpha", prompt="Review the parser"),
    "dot_project_fanout": dict(tasks=[dict(project_id="alpha", prompt="Review the parser")]),
    "dot_project_status": dict(project_id="alpha"),
    "dot_project_reset": dict(project_id="alpha"),
    "dot_project_archive": dict(project_id="alpha"),
    "dot_exec_activity": dict(thread_id="THREAD_ID"),
    "dot_exec_command_output": dict(tool_call_id="CALL_ID"),
    "dot_exec_kill": dict(thread_id="THREAD_ID"),
    "env_exec": dict(worker="review", argv=["hostname"]),
    "env_read": dict(worker="review", path="/workspace/in"),
    "env_write": dict(worker="review", path="/workspace/in", text="data"),
    "env_start": dict(draft=False),
    "env_stop": dict(worker="HANDLE"),
    "env_status": dict(worker="review"),
    "env_ls": dict(worker="review", path="/workspace"),
    "env_push": dict(worker="review", local="input.txt", remote="/workspace/in"),
    "env_pull": dict(worker="review", remote="/workspace/in", local="output.txt"),
    "env_info": dict(worker="review"),
    "env_history": dict(limit=20),
    "compute_up": dict(ttl="2h"),
    "compute_list": dict(offline=True),
    "compute_status": dict(lease="LEASE"),
    "compute_exec": dict(lease="LEASE", argv=["uname", "-a"]),
    "compute_job": dict(lease="LEASE", action="start", argv=["make", "test"]),
    "compute_push": dict(lease="LEASE", local="input.txt", remote="work/in.txt"),
    "compute_pull": dict(lease="LEASE", remote="work/out.txt", local="output.txt"),
    "compute_back": {},
    "compute_away": {},
    "compute_extend": dict(lease="LEASE", ttl="90m"),
    "compute_replace": dict(lease="LEASE"),
    "compute_clone": dict(lease="LEASE", dry_run=True),
    "compute_down": dict(lease="LEASE"),
    "compute_checkpoint": dict(lease="LEASE"),
    "compute_reap": dict(lease="LEASE", dry_run=True),
}

GUIDES = {
    "dot-bridge-operator": """## Gateway host

Run `dot_bridge doctor --json` and inspect the selected profile. Check the gateway lease before changes.
Use `dot_bridge gateway status --owner-only` for ownership.
Use `dot_bridge gateway configure --port 18426` to save settings.

Start with `dot_bridge gateway start`. Stop an unused instance with `dot_bridge gateway stop --if-unused`.
Compare health, settings and backend. A matching port alone cannot prove ownership.
`dot_bridge gateway status --json` reports `in_flight` and `idle_seconds`. Null means unverified.
`dot_bridge gateway stop --if-idle 60` requires a full minute of inactivity. A refusal exits 1.

Use `dot_bridge recovery status --json` to inspect local blockers and managed reservations for this profile.
For a recorded Codex limit, preview removal with `dot_bridge recovery clear REF`. Add `--apply` to remove that refusal.
Send `x-dot-bridge-force: 1` for one try without clearing it first.
Use a refusal's `clear_ref` to clear that observation.

Run `dot_bridge recovery reconcile REF` with the exact reference from that list.
For managed references this runs the same verified recheck as `dot_bridge env gc --recheck REF`.
A stale reference or inconclusive check leaves the reservation in place. Never resend an uncertain post.

Room projects share the selected room and label their prompts. Check visibility before sending data.
A persistent subagent can reuse a separate thread.
Workspace callbacks require Codex credits, a real project subdirectory and ephemeral work.

Disable fallback and cross-profile access. Give every fanout item `ephemeral=true`.
Check each item for failure or timeout. Read the result before resetting a project.

Start with offline usage and logs. The recorder uses an explicit log directory before the profile home.

Check recording permissions and inspect activity before any kill. Preview with `--dry-run`.
Use live acceptance only with permission to spend credits. Compare route, fallback and confirmed settings.
""",
    "dot-bridge-compute": """## Managed worker on the gateway host

Ask for `worker_spawn(name="review", prompt="Print the hostname", environment="managed")` on the client.
Use Dot credits. Check the route. Wait for the first turn.

The first container Dot worker creates the private configuration `dot-bridge cloud worker` at the service.
It stays there until you delete it with `dot_bridge configuration delete NAME`.
The receipt says so in `creates_configuration`.

{fact:agents.readiness_rule}

Local reservations on the bridge host: one container fork per workspace member for the OS user and one draft slot per owned configuration. On one account seven drafts and a fork ran together.
MEASURED (forkprobe, DOGF:93): four no-turn forks ran together across two members of one workspace.
A capacity refusal delays only the affected slot.

Bridge limit: {fact:agents.running_workers} running workers per MCP session.
The gateway request body limit defaults to 64 MiB (--max-body-mib).
The profile queue separately allows {fact:agents.managed_jobs} managed jobs and {fact:agents.managed_queue_mib} MiB,
including queued follow-ups.

Queued follow-ups count towards both limits. Check `queue_reason` and `queued_s` in `worker_list`.
Set `queue_timeout_s` for queueing. The default is {fact:agents.queue_default_s} seconds.

{fact:agents.turn_clock} {fact:agents.startup_rule}

Allow up to {fact:agents.staging_total_s} seconds for first-turn staging. Follow-up uploads precede admission.
Check `input_route` for the transfer and `route` for the worker. The bridge can group three or more files up to
4 MiB each in a verified archive. It uploads larger files individually.

Give a managed worker one bounded job per turn. Ask it to keep state in `/workspace/NOTES.md`.
Use follow-up turns for more work. Check `staging_ms`, the UTC `turn_deadline` and `time_left_s` while running.

Check `managed_slot` for forks in `bridge_capabilities(refresh=true)`.
Poll `bridge_capabilities(slot_only=true)` for the fork alone.
Run `dot_bridge doctor` for a held reservation.
Use `dot_bridge env gc` to check orphaned reservations. Keep the files if `blocked_check` reports missing evidence.

For `cleanup_pending`, follow `next_call`. Use `dot_bridge env gc --recheck HANDLE` after you find new evidence.
Check Docker storage with `dot_bridge env info --worker HANDLE --docker`.

For direct commands, try `dot_bridge env start --draft`. A draft slot may be free.
Use `dot_bridge configuration pool add 1` only if you want another configuration. It stays until you delete it.

`dot_bridge configuration pool update --dry-run` shows which numbered configurations have an older setup.
Without `--dry-run` it names them, asks and updates one after the other. Each one usually takes 2 to 4 minutes.
Press Ctrl+C to stop. Run it again to go on.
Releases before this one cannot use an updated configuration.

The service does not say which configuration a running machine uses. A machine of another computer stays unseen.
Update and delete therefore change only configurations that this computer made, and the question names the risk.
All others stay as they are and usable. You may know that no other computer runs a machine on one of them.
Then name it with `--not-in-use` for `configuration pool update` or `configuration delete`.

`dot_bridge configuration delete NAME` deletes a configuration for good and asks first.
One with a draft, a lease or a selection stays. Then the command deletes none.

Another computer can update the configuration of your lease. Your machine keeps its setup and stays usable.
If somebody deletes the configuration, the machine ends with its grant. The bridge settles the lease then.

A worker can keep its container for follow-ups.
A batch assignment can release its container once the bridge verifies its outputs.
For `outputs_incomplete`, follow `next_call`. Answer questions and read replies before file recovery.

Save verified files with `allow_partial=true`. Keep `unpublished_only=true` when present.
Verify each export before you accept the proposed `abandon` list. Close checks for late files.
An idle worker can yield to queued work.

Keep-alive traffic cannot reserve a slot. Session expiry, stream heartbeats and container cleanup are separate.
Poll status without spending a model turn. After close, verify both the archive and the stopped container.

Request writes explicitly. The built-in offline setup has a blank installer and start skill.

Check overrides for added skills and setup. Disabled networking can still leave platform proxy variables.
Inspect the selected configuration before building a snapshot. A failed fresh lookup can block admission.

## Tailnet on the operator PC

Select a connected managed worker. Keep one UTF-8 credential file on the operator PC.
Use a Tailscale API access token alone or on an `api_key=` line.
For an OAuth client, put `client_id=` and `client_secret=` on separate lines.
Scope OAuth writes to `auth_keys` and `devices:core` for the worker tag.

The CLI accepts `--tailscale-credential-file` or its alias `--tailscale-oauth-file`.
Either flag overrides `DOT_BRIDGE_TS_CREDENTIAL_FILE` and its fallback `DOT_BRIDGE_TS_OAUTH_FILE`.
Set DOT_BRIDGE_TS_CREDENTIAL_FILE in the MCP server process for automatic joins and cleanup.
A managed gateway removes this variable. Start the MCP server directly for automatic joins.

The bridge uses the credential locally. Only a single-use, ephemeral, preauthorized key reaches the worker.

Reserve the worker tag for this bridge.
Reap checks the recorded node and hostname, closed worker, shared reservation and offline age.
Review unknown devices in the Tailscale console.
Bad credentials can block spawn. A later join error can leave the turn intact.

Preview the tagOwners change with `dot_bridge tailnet setup --tailscale-credential-file FILE --dry-run --json`.
OAuth setup needs `policy_file` access.
Review the proposed line. Repeat with `--yes` instead of `--dry-run` to apply it.
An empty owner list lets Tailscale administrators apply the tag.

After setup, you may replace the API token with scoped OAuth credentials and revoke the token.
An auth key alone cannot list or delete devices for verified teardown.

Only the operator manages membership. Verify the joined peer before SSH or SCP.

Tailnet setup only checks tag policy. If registration repeatedly returns 403, ask for a trusted HTTPS control relay.
Set `DOT_BRIDGE_TS_CONTROL_RELAY` or save its URL in `~/.config/dot_bridge/control-relay`. Retry the join below.

The relay carries the joining device's control, DERP and SSH traffic. Key minting and device API calls do not use it.
The leading colon selects the worker side. Compare the file digest after each transfer.

```sh
dot_bridge tailnet status --worker NAME
dot_bridge tailnet join --worker NAME --tailscale-credential-file FILE
dot_bridge tailnet status --worker NAME --live
dot_bridge tailnet ssh --worker NAME -- hostname
dot_bridge tailnet scp --worker NAME -- input.txt :/workspace/input.txt
dot_bridge tailnet scp --worker NAME -- :/workspace/report.txt report.txt
dot_bridge tailnet leave --worker NAME --tailscale-credential-file FILE
dot_bridge tailnet reap --tailscale-credential-file FILE --dry-run
```

Verify removal.
If leave is unverified, check the node separately before retrying. Review the reap count before deleting anything.
""",
    "dot-bridge-remote": """## Distribution and host wiring

If setup exits with code 10, sign in on that host. Repeat `dot_bridge post-install`.
After sign-in, setup can offer an update for a recognized cloud release. Review custom edits manually.

Use `post-install --no-agents-md` to omit the managed guidance and keep the skills.
Setup keeps edited skills, reports local line counts and continues with the other targets.
Retained edits alone give exit 1. Review `dot_bridge post-install --force --dry-run` before using
`dot_bridge post-install --force` to back up and replace edited managed documents.

Preview removal with `dot_bridge post-install --uninstall --dry-run`.
Run `dot_bridge post-install --uninstall` for each home.

Exit 6 means document removal is incomplete. Resolve the reported conflict and repeat the preview.
Detach the homes, then remove the tool with `install.ps1 -Uninstall` on Windows or `install.sh --uninstall` elsewhere.
On Windows uv does not know the tool any more 24 hours after an update.

For Claude Code select the profile and user configuration folder. Project scope writes the project MCP file.
The installer maps `--claude-config-dir ~/.claude` to `~/.claude.json` and preserves the existing tool set
unless you specify `--tool-set`. Imported guidance stays in its source file.
Local scope uses a project entry in the user configuration. Claude Desktop Chat has no file skills.

Use `dot_bridge install-skill --target agents --dry-run` to inspect shared user skills.
Check for local edits before replacement. Reconnect and compare tools/list.

Run `dot_bridge remote-mcp operator@host` to print a plan. Review the host and port.
Follow its preparation, loopback server, transfer and reverse SSH tunnel steps on the operator PC.
For a Windows PC and Windows SSH host, add `--windows-host`.

Use PowerShell 7 locally and Python 3 on the host.
Use `HOST:PORT` or `--ssh-port` for another SSH port, `--ssh-config FILE` for a separate client configuration and
`--ssh-option KEY=VALUE` for one option. Raise `--connect-timeout` for a host that answers slowly.

Updates keep Claude tool sets and refresh shared skills once.
Unattended updates stop for edited skills.
Use `dot_bridge update --unattended --json` for scheduled updates. To register the pinned gateway for a profile,
run `dot_bridge gateway autostart enable`. Inspect it with `dot_bridge gateway autostart status` and remove it
with `dot_bridge gateway autostart disable`.

Use a trusted host with Python and OpenSSL 1.1.1 or later. Rebuild older forwards for HTTPS.
Set CODEX_CA_CERTIFICATE and SSL_CERT_FILE in the remote client shell to the staged public CA.
Keep private keys on the operator PC. Renew before the one-year certificate expires.

Source the staged setup file in the remote login shell. The plan prints its path. Compare the printed bundle digest and probe the authenticated endpoint.
The server stamp covers the protocol. Repeat the transfer to check current remote bytes.

Keep credentials out of chat. Stop on a digest mismatch.
""",
    "cg-profile": """## Windows and PowerShell 7.5 or later

An update can leave clients running. Before removal, finish open work, run `dot_bridge gateway stop` and quit Codex and Claude Code.
If `install.ps1` exits with code 12, close the listed processes and retry.

Run `cg_profile list -Json`. Use the name, email or alias as launch shorthand.
Create an isolated profile with `cg_profile add demo`. Preview `cg_profile launch demo -DryRun`.

The preview masks argument and environment values. Launch, sign in and run `cg_profile setup demo`.
Verify paths and running instances. Shared homes share account state.

Without the desktop app, sign in with `cg_profile login demo`.
Start programs with `cg_profile run demo -- codex --version`.
Run `cg_profile check` on a schedule. After exit code 3, run the command in the message.

Check `cg_profile backend demo status` before a switch. Dot mode uses the managed gateway.
The codex selection uses Codex credits. A switch can restart the desktop app.
Use `cg_profile validate` before changes and `cg_profile doctor` after setup.

Save a backup before editing. Use `cg_profile restore` to list recovery points.
""",
}


GUIDES["dot-bridge-operator"] += """
## Workers on a Linux machine

A machine is an SSH host or a compute lease with sshd, Python 3.10 and the coding client.
Run `dot_bridge machine add build1` for a host of your own SSH configuration.
Add `--ssh-config FILE` for another configuration file, or `--lease LEASE` for a lease of this profile.

`dot_bridge machine check build1` says what is missing and what to do.
Register and check in one step with `dot_bridge machine add HOST --install-client`.
Use `--ssh-program PROGRAM` for another OpenSSH client or `--ssh-config FILE` for a separate host list.
The machine reuses a verified loopback worker gateway of this profile. A foreground `serve` with a single local
principal and a raw `--token-file` also qualifies.

Otherwise the profile can start a managed worker gateway.
The local client keeps its provider.
Start work with `dot_bridge machine run HOST NAME prompt.md --dir '~/project'` (quote the remote path).
Use `machine status HOST`, `machine answer HOST NAME`, `machine send HOST NAME next.md` and `machine kill HOST NAME`.
With `--install-client` it installs the client and its companion from the official release, checked by digest.

`machine wait` and `machine answer` tell a program how it went. Exit code 0: it finished well. 1: it ended badly, and
the state says how. 75: no end yet. With `--json` the field `verdict` says finished, ended_badly or no_end_yet.
Take a name out of the next wait after its end: a wait returns at once for a worker that has ended already.
If a machine is away, the wait says since when and goes on. Without `--timeout` it ends after 24 hours with 75.

`machine status` gives the reason of each stop: credit limit with the time when it opens again, restarted machine,
new disk, refusal by policy, result too large. `machine send` goes on after a limit and after a restart.

Then ask for
`worker_spawn(name="review", prompt="Print the hostname", environment="machine", machine="build1", workdir="/work/x")`.
Such a worker spends Dot credits and does not use the managed slot.
It has all rights of the machine's user. Say in the prompt what it must not touch, and give each worker its own folder.

The worker goes on when SSH, the tunnel or this PC goes away. Its model requests wait for the PC for up to 24 hours.
A turn has no time limit unless you set `timeout_s`.

After a restart of the machine it reports `interrupted`. Files written in the last minute may be lost or empty. Run sync or fsync important files before an outage. Use `worker_send` to continue.
`worker_close` stops a running job and keeps its files.

One supervisor process keeps the tunnels of all machines. Run `dot_bridge gateway autostart enable` once,
so that the tunnels come back after sign-in. The gateway runs 16 model turns at once unless you raise `--worker-max`.
The PC also lets 10 model requests of one machine run at once and 200 start in a minute. More of them wait.

Use `dot_bridge machine remove build1` to revoke the machine's token.
A copy of this profile cannot use the machines of the first one. Register them anew there with `machine add`.

Machines are for the owner of this profile. Other people reach them only through a shared HTTP server with
`--enable-destructive-tools`. Their workers run as the same Linux user and can read each other's files.
Nothing counts the use of each person. Revoking a person's key does not stop a job that already runs.
So give that access only to people who may have a shell on your machines.

### A lead worker

A worker on one machine can start and follow workers on other machines, without this PC in between.
Put the leases into one group with `dot_bridge compute group NAME --join TEAM`, and register each one with
`dot_bridge machine add NAME --lease NAME`. Then run `dot_bridge machine run NAME boss order.md --lead`.
Inside its turn the lead has the same machine commands (run, status, wait, answer, send, kill and list) for the
machines of the group. Its first order shows them. This PC shows the same workers in `machine status`.

Say in the order of a lead: wait in a loop, and do not end the turn while a worker runs.
After a start without an answer the state is unknown, because the worker can be running. `dot_bridge machine status`
settles it, and the same command again starts nothing twice. The workers of one handover never run in one folder together.
Each machine keeps its own token and its own tunnel to the gateway on this PC.
The machines of a group trust each other: a lead has a shell on every one.
"""
GUIDES["dot-bridge-operator"] += """
## Fleet sessions

Run `dot_bridge fleet run docs --brief brief.md` with an approved profile.
Use `dot_bridge fleet watch docs` for progress. Read the checkpoint before resuming.
Send a file with `dot_bridge fleet send docs --message next.md`.
Fleet passes the contents on stdin. Use `dot_bridge fleet stop docs` for cleanup.

Fleet defaults to `xhigh`. Choose a supported effort. A follow-up inherits settings unless overridden.
Fleet inherits the profile sandbox. Use `--sandbox workspace-write` for working directory writes.

`--out` selects report paths. Check `dot_bridge replay status` before resending an uncertain submission.
If the CLI rejects the directory, try a trusted repository. Use `--skip-git-repo-check` only in trusted folders.

## Gateway clients and routing

For Claude Code on Dot credits, preview `dot_bridge claude --dry-run`. Start with `dot_bridge claude`.
For a manual SDK client, set ANTHROPIC_BASE_URL to the origin. Supply ANTHROPIC_API_KEY privately.

Messages accepts family aliases by default. Use `--claude-aliases recommended` on `serve` to select the preset for Messages, Responses and Chat Completions. Check `alias_patterns` in `/v1/models`.
Send `Idempotency-Key` from the first call. Without a retry identity, identical requests can run twice.

During a quiet continuation after a tool call, the gateway keeps the started turn attached.
Retry recovery can wait up to 45 seconds within the request deadline. For HTTP 409, check
`dot_bridge replay status` and the original result before retrying with the same identity.

Use POST /v1/messages with an offered model or explicit alias. Count with /v1/messages/count_tokens.

Upload a vision image at /v1/files. Pass its file_id to Responses input_image.
Request Chat references with x-dot-bridge-artifacts set to references. Delete files after use.

A direct room_attachments upload persists in the selected room. Verify the room and project.
Downloads may use signed oaiusercontent.com subdomains. Dot may change the image encoding.
One punctuation repair can cost a second room message. Only execute approved client tools.

For a managed gateway, get consent from distinct users of the same workspace to share conversation history.
Run `dot_bridge pool create team --members primary,secondary --same-workspace --share-history`.
When idle, run `dot_bridge gateway stop`, `dot_bridge gateway configure --dot-pool team` and `dot_bridge gateway start`.
Check `dot_bridge gateway status`. To disable pooling, repeat with `dot_bridge gateway configure --no-dot-pool`.

A move sends history to the other user's private thread. The gateway skips blocked members for portable work.
It keeps started turns on their owner.

For a standalone listener, use --dot-pool with explicit sharing consent in .dot_bridge/dot-pools.json.
Pin exact unbound principals. Check x-dot-bridge-profile-failover and Retry-After.
Keep the dot_bridge provider. Resend complete history only when requested for migration.

--hedge-first-output reserves a spare during degradation. A confirmed overload can cost a second attempt.
Check x-dot-bridge-hedged and analytics grouped by account, pool, surface or client.

Set --idle-refresh-days only on authorized homes. Use --no-idle-refresh to disable it.

The bridge renews a sign-in on the last day of its access token, beside the command that uses the profile.
To renew one profile earlier, run `dot_bridge renew-sign-in --profile demo`. Running work goes on.
It shows the end of the old access token and of the new one. After exit code 3, sign in again.

Use `dot_bridge doctor --wire-test --json` to test installed clients offline.
Run `dot_bridge serve --force-plane echo --port 0 --token-file FILE` with dedicated local credentials.
Expect route echo and billing none. Never register an executable fixture action.
"""

GUIDES["dot-bridge-compute"] += (
    "\n\nCheck a machine file with `dot_bridge compute spec check build.toml`, then use `dot_bridge compute up dev --spec build.toml` and `dot_bridge compute apply dev`."
)
GUIDES["dot-bridge-compute"] += "\n\n" + COMPUTE_ONLY

GUIDES["dot-bridge-compute"] += (
    """
## Compute without model calls

Use `dot_bridge env preflight --target pc` to check readiness without executing anything.
Run `dot_bridge env start --json`. This starts compute without a model turn.

Substitute the returned worker for HANDLE. Verify running state before exec.
For transfer to local full stdio, start with `dot_bridge env start --allow-adoption`.
Call `env_start(adopt_worker="HANDLE")` in that session. HTTP clients cannot adopt a handle.

Prefer the originating session. Normal shutdown tries to stop the lease. A crash can leave compute running.

Stop a live MCP lease from its owning session. If a local stdio owner exits and its lease is still
running, another local stdio session can adopt it with `env_start(adopt_worker="HANDLE")`. For a
verified orphan from an HTTP session, use `dot_bridge env stop --recover --worker HANDLE`.
Attachment and inventory times overlap. For writes, `rpc_ms` measures transfer.
`staging_ms` covers preparation, verification, rename and cleanup.

For guest background work use `setsid sh job.sh </dev/null >job.log 2>&1 &`.
Finish with `dot_bridge env stop --worker HANDLE`. Check for deletion.

"""
    + MUTATION_POLICY
    + """

Doctor and env gc retry pending cleanup and preserve running forks and drafts.
Export named outputs before release. Check the SHA-256 digest. Restore via files.
"""
)

# R2: the MCP compute tools, for agents without a shell.
GUIDES["dot-bridge-compute"] += """
## MCP compute tools

An agent without a shell starts `dot_bridge mcp --tool-set compute`. It serves only the `env_*` and `compute_*`
tools, with no Dot worker and no model turn. The `full` set serves them too.
Each `compute_*` tool runs the code of its CLI command, with the same admission checks, evidence and refusals.

Call `compute_up(ttl="2h")` for a lease: a draft on the compute configuration with a guest by default.
It returns the compute/1 report without null fields. Check `state`, `reason` and `next`, the next MCP call.
When `next` lists `missing`, supply those arguments.

Pass the returned `handle` as `lease`. A guest name or NAME.dbr works too.
`compute_exec` runs argv over SSH like `compute ssh LEASE -- CMD` and returns the exit code, stdout and stderr.
For a command that takes longer than one call, use `compute_job` with `action=start`. It goes on without this server.
`action=wait` waits for the end and returns its `exit_code`, `action=log` reads the output. Follow `next`.
`compute_push` and `compute_pull` move one file under the server's file root.

The guest and the bridge each compute the sha256. A mismatch keeps nothing and returns `env_integrity`.
`compute_status` and `compute_list` read the lease and the profile's resources.
Always finish with `compute_down`; `retirement.lease_absent` confirms the record is gone.

`compute_extend` runs `compute extend`. A short grant is an MCP error with `short_grant`,
the effective `expires_at` and `next`, a `compute_checkpoint` call. Copy outputs before that deadline.
`compute_checkpoint` and `compute_reap` run `compute checkpoint` and `compute reap`.

A requested operation ({fact:tools.compute_operations}) that ends with a nonzero CLI exit code
is an MCP error. For a short grant the error names the deadline that now applies and the next step.
A read stays an observation: a degraded `compute_status` or a partial `compute_list` reports `exit_code`.
OpenSSH runs with no inherited stdin; uploads send only the file. Output and transfers are streamed and capped.
An OpenSSH transport failure (`transport_failure`) returns one redacted diagnostic line.

Over HTTP the tools need an initialized MCP session: send its Mcp-Session-Id header.
Since 0.2.0 this holds for every `env_*` tool too; sessionless HTTP requests get `session_not_found`.

A session reaches only the leases it created, and replies list only its own leases and audit rows.
A session that owns a compute lease is not evicted for capacity. When it ends, the lease keeps running
under its own lifetime; the compute CLI on the gateway host still reaches it.
HTTP needs `--enable-destructive-tools` for the set's mutating tools: {fact:tools.compute_mutating}.
The other tools of the set only read.
"""

GUIDES["dot-bridge-compute"] += "\n\n" + CLOUD_CLEANUP + "\n\n" + MANAGED_PACKAGES + "\n"

GUIDES["dot-bridge-operator"] += "\n\n" + GATEWAY_GUIDE + "\n\n" + GATEWAY_POINTER + "\n\n" + USAGE_GUIDE + "\n"
GUIDES["dot-bridge-remote"] += "\n\n" + CLAUDE_GUIDE + "\n"
GUIDES["dot-bridge-remote"] += """
## Manual Messages clients

Give a clean child ANTHROPIC_BASE_URL without /v1 and ANTHROPIC_API_KEY from private storage.
Pin ANTHROPIC_MODEL to a gateway model or configured alias. Keep credentials out of MCP settings.
Use /v1/messages for images and tool replies. Test the wire offline before sending private content.
"""
