# SPDX-License-Identifier: 0BSD
"""Public state, process inputs and failure vocabulary. Never sample ambient values for documentation."""

import os
from contextvars import ContextVar
from typing import NamedTuple


class Environment(NamedTuple):
    reader: str
    purpose: str
    sensitive: bool = False


class FileFamily(NamedTuple):
    location: str
    scope: str
    source: str
    purpose: str


class Failure(NamedTuple):
    family: str
    source: str
    recovery: str


ENVIRONMENT = {
    "DOT_BRIDGE_ADDRESS_FAMILY": Environment(
        "network",
        "TCP address family: auto races IPv6 and IPv4, pin 4 or 6, or use system for native sequential connections",
    ),
    "DOT_BRIDGE_LOG_LEVEL": Environment("rpc_log", "Diagnostic level: error, warning (default), info, debug, trace"),
    "DOT_BRIDGE_LOG_FILE": Environment(
        "rpc_log", "Rotating log path, - for stderr or inherit for the existing Python logging configuration"
    ),
    "DOT_BRIDGE_NO_NOTICES": Environment("events", "Any value: show no desktop notice about an ending lease"),
    "MALLOC_ARENA_MAX": Environment("gateway_restart", "Linux gateway allocator arena limit (default 2)"),
    "XDG_CONFIG_HOME": Environment("user_scheduler", "systemd user unit directory"),
    "UV_TOOL_DIR": Environment("updater", "Version-specific uv tool environment"),
    "UV_TOOL_BIN_DIR": Environment("updater", "Version-specific uv launchers"),
    "PROCESSOR_ARCHITECTURE": Environment("install.ps1", "Windows architecture"),
    "PROCESSOR_ARCHITEW6432": Environment("install.ps1", "Native Windows architecture under emulation"),
    "ALLUSERSPROFILE": Environment("PS", "Clean mode session copy as ALLUSERSPROFILE", False),
    "APPDATA": Environment("PS", "Path protection / Clean mode session copy as APPDATA", False),
    "BRIDGE_PROFILE_DIR": Environment("acceptance", "Internal acceptance probe", False),
    "BRIDGE_PROFILE_SCRIPT": Environment("acceptance", "Internal acceptance probe", False),
    "CG_PROFILES_CONFIG": Environment("profiles, PS", "Registry override", False),
    "CG_PROFILE_BRIDGE": Environment("distribution", "Pin the bridge launcher for the profile shim", False),
    "DOT_BRIDGE_RENEWAL_COMMAND": Environment(
        "renewal", "Set by the bridge for one call that starts a renewal outside a Windows job", False
    ),
    "CG_PROFILE_RUN": Environment("distribution", "Carry the command of cg_profile run to the profile manager", False),
    "CG_PROFILE_PROBE_PIDS": Environment("PS", "Internal console probe", False),
    "CG_PROFILE_PROBE_SOURCE": Environment("PS", "Internal console probe", False),
    "ANTHROPIC_BASE_URL": Environment("claude", "Child loopback gateway", False),
    "ANTHROPIC_MODEL": Environment("claude", "Child model", False),
    "ANTHROPIC_DEFAULT_OPUS_MODEL": Environment("claude", "Opus target", False),
    "ANTHROPIC_DEFAULT_SONNET_MODEL": Environment("claude", "Sonnet target", False),
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": Environment("claude", "Haiku target", False),
    "ANTHROPIC_API_KEY": Environment("claude", "Remove competing child credentials", True),
    "ANTHROPIC_AUTH_TOKEN": Environment("claude", "Remove competing child credentials", True),
    "CLAUDE_CODE_OAUTH_TOKEN": Environment("claude", "Remove competing child credentials", True),
    "CLAUDE_CODE_SUBAGENT_MODEL": Environment("claude", "Detect competing subagent models", False),
    "CLAUDE_CODE_USE_VERTEX": Environment("claude", "Detect competing Vertex routing", False),
    "CLAUDE_CODE_USE_BEDROCK": Environment("claude", "Detect competing Bedrock routing", False),
    "CLAUDE_CODE_USE_FOUNDRY": Environment("claude", "Detect competing Foundry routing", False),
    "CLAUDE_CONFIG_DIR": Environment("hosts, usage_sources, claude", "Claude config, skills, repair and usage", False),
    "CLIENTNAME": Environment("PS", "Clean mode session copy as CLIENTNAME", False),
    "CODEX_ELECTRON_RESOURCES_PATH": Environment("runtime_env", "Codex resources discovery", False),
    "CODEX_EXEC_SERVER_EXIT_ON_STDIN_CLOSE": Environment(
        "exec_wrapper, headless", "Wrapper lifetime. Local Work removes this setting before launch.", False
    ),
    "CODEX_HOME": Environment(
        "profiles, wire, cloud_env, post_install, install_mcp, headless",
        "Profile selection, login and checks of older MCP entries. The sandbox uses /tmp/codex.",
        False,
    ),
    "CODEX_THREAD_ID": Environment("exec_store", "Process discovery by tag", False),
    "CODEX_TOOL_CALL_ID": Environment("exec_store", "Process discovery by tag", False),
    "CODEX_TPP_LOCAL_EXECUTOR_CLI_PATH": Environment("runtime_env", "Avoid selecting the wrapper as Codex", False),
    "COMMONPROGRAMFILES": Environment("PS", "Clean mode session copy as CommonProgramFiles", False),
    "COMMONPROGRAMFILES(X86)": Environment("PS", "Clean mode session copy as CommonProgramFiles(x86)", False),
    "COMMONPROGRAMW6432": Environment("PS", "Clean mode session copy as CommonProgramW6432", False),
    "COMPUTERNAME": Environment("PS", "Clean mode session copy as COMPUTERNAME", False),
    "COMSPEC": Environment("gateway", "Windows child fallback", False),
    "CURL_CA_BUNDLE": Environment("install.sh", "Worker CA fallback", False),
    "CW_APT": Environment(
        "userland.sh", "Worker setup input or internal facts / Worker setup input or internal facts", False
    ),
    "CW_AS_ROOT": Environment(
        "userland.sh", "Worker setup input or internal facts / Worker setup input or internal facts", False
    ),
    "CW_DIR": Environment("userland.sh", "Worker setup input or internal facts", False),
    "CW_DONE": Environment("userland.sh", "Worker setup input or internal facts", False),
    "CW_FAILED": Environment("userland.sh", "Worker setup input or internal facts", False),
    "CW_FINISHED": Environment("userland.sh", "Worker setup input or internal facts", False),
    "CW_SETUP_UID": Environment(
        "userland.sh", "Worker setup input or internal facts / Worker setup input or internal facts", False
    ),
    "CW_SKILL_DIRS": Environment(
        "userland.sh", "Worker setup input or internal facts / Worker setup input or internal facts", False
    ),
    "CW_STARTED": Environment(
        "userland.sh", "Worker setup input or internal facts / Worker setup input or internal facts", False
    ),
    "CW_SUDO": Environment(
        "userland.sh", "Worker setup input or internal facts / Worker setup input or internal facts", False
    ),
    "CW_SYSTEM_FAILED": Environment(
        "userland.sh", "Worker setup input or internal facts / Worker setup input or internal facts", False
    ),
    "CW_TB_PIN": Environment("userland.sh", "Worker setup input or internal facts", False),
    "CW_TB_STATE": Environment("userland.sh", "Worker setup input or internal facts", False),
    "CW_UID": Environment("userland.sh", "Worker setup input or internal facts", False),
    "CW_USER": Environment("userland.sh", "Worker setup input or internal facts", False),
    "CW_V_CARGO": Environment("userland.sh", "Export for setup facts", False),
    "CW_V_CMAKE": Environment("userland.sh", "Export for setup facts", False),
    "CW_V_DOCKER": Environment("userland.sh", "Export for setup facts", False),
    "CW_V_FD": Environment("userland.sh", "Export for setup facts", False),
    "CW_V_GCC": Environment("userland.sh", "Export for setup facts", False),
    "CW_V_GO": Environment("userland.sh", "Export for setup facts", False),
    "CW_V_JQ": Environment("userland.sh", "Export for setup facts", False),
    "CW_V_NINJA": Environment("userland.sh", "Export for setup facts", False),
    "CW_V_NODE": Environment("userland.sh", "Export for setup facts", False),
    "CW_V_PYTHON": Environment("userland.sh", "Export for setup facts", False),
    "CW_V_RG": Environment("userland.sh", "Export for setup facts", False),
    "CW_V_RUST": Environment("userland.sh", "Export for setup facts", False),
    "CW_V_SHELLCHECK": Environment("userland.sh", "Export for setup facts", False),
    "CW_V_SOAR": Environment("userland.sh", "Export for setup facts", False),
    "CW_V_TMUX": Environment("userland.sh", "Export for setup facts", False),
    "CW_V_UV": Environment("userland.sh", "Export for setup facts", False),
    "CW_V_YQ": Environment("userland.sh", "Export for setup facts", False),
    "DOT_BRIDGE_ASB_URL": Environment("asb, gateway", "ASB base override", False),
    "DOT_BRIDGE_BASE_URL": Environment("backend, gateway", "Room backend base", False),
    "DOT_BRIDGE_COMPUTE_TICKET": Environment(
        "compute proxy, compute known-host",
        "Scoped one-caller ticket that compute up and compute ssh pass to their own OpenSSH process",
        True,
    ),
    "DOT_BRIDGE_CLOUD_ENV_CONFIG": Environment(
        "cloud_worker_env", "Online selection before saved choice, wire and named config", False
    ),
    "DOT_BRIDGE_CLOUD_ENV_CONFIG_OFFLINE": Environment(
        "cloud_worker_env", "Owned offline selection by name or ID", False
    ),
    "DOT_BRIDGE_CODEX_BIN": Environment(
        "runtime_env, gateway, headless", "Codex executable override. Use a native Linux binary for Local Work.", False
    ),
    "DOT_BRIDGE_CODEX_CLI_VERSION": Environment("runtime_env, contract, gateway", "CLI version override", False),
    "DOT_BRIDGE_CODEX_DESKTOP_VERSION": Environment("runtime_env, gateway", "ASB client version override", False),
    "DOT_BRIDGE_CONTEXT_WINDOW": Environment(
        "asb, analytics, gateway", "Context size or default, otherwise model maximum where supported", False
    ),
    "DOT_BRIDGE_CYGPATH": Environment("msys_paths, dot_bridge", "MSYS helper path passed by launcher", False),
    "DOT_BRIDGE_DEFAULT_EFFORT": Environment(
        "agents, acceptance",
        "Worker default after --default-effort and before the catalog. Use a supported Dot worker effort.",
        False,
    ),
    "DOT_BRIDGE_DEFAULT_MODEL": Environment(
        "agents",
        "Dot worker model after --default-model and before the built-in default. A named model is never replaced.",
        False,
    ),
    "DOT_BRIDGE_ENV_SYNC_FAILED": Environment(
        "dot_bridge.ps1, dot_bridge, dot_bridge.cmd",
        "Internal saved and restored sentinel. Launchers set it on sync failure",
        False,
    ),
    "DOT_BRIDGE_EXEC_LOG_DIR": Environment(
        "exec_recorder", "Unpinned recorder only. A resolved home takes precedence", False
    ),
    "DOT_BRIDGE_FANOUT_JITTER_MS": Environment("sessions", "Fanout delay, 200 ms, constrained to 0..5000", False),
    "DOT_BRIDGE_FORK_CONCURRENCY": Environment("worker_plane", "Cross-process creation limit, 2, valid 1..8", False),
    "DOT_BRIDGE_FORK_SEED": Environment(
        "worker_plane", "Missing source policy, auto then explicit alternatives", False
    ),
    "DOT_BRIDGE_HTTP_TOKEN": Environment(
        "cli, acceptance", "Gateway or probe credential input. Remote helper reads its private file instead", True
    ),
    "DOT_BRIDGE_LEAD_EFFORT": Environment("supervise", "Lead override before general effort", False),
    "DOT_BRIDGE_MANAGED_INSTANCE": Environment("gateway, http_server", "Internal child identity", False),
    "DOT_BRIDGE_MAX_CONCURRENT": Environment("delegate", "Active delegation cap, 8, clamp 1..32", False),
    "DOT_BRIDGE_MEDIA_DECODERS": Environment(
        "documents",
        "Concurrent attachment decoders. The default is one per processor, bounded to 2 to 8. Positive integers above 32 use 32. A zero or invalid value uses the default.",
        False,
    ),
    "DOT_BRIDGE_MODEL": Environment("analytics, asb, supervise, gateway", "Model override for these routes", False),
    "MSYSTEM": Environment("msys_paths, events", "Git Bash environment for native launcher path conversion", False),
    "DOT_BRIDGE_MSYS_ARGS": Environment(
        "msys_paths, dot_bridge, events", "Launcher marker for Windows path conversion", False
    ),
    "DOT_BRIDGE_OAI_CLIENT_VERSION": Environment("backend, gateway", "Catalog client version override", False),
    "DOT_BRIDGE_GUEST_TAILNET": Environment(
        "guest_up", "Set by the bridge at each guest start: yes or no, asked to join a tailnet", False
    ),
    "DOT_BRIDGE_GUEST_ROAD": Environment(
        "guest_up", "Set by the bridge at a start with --direct-tailnet: the end of the tailnet's names", False
    ),
    "DOT_BRIDGE_GUEST_PODNET_VIA": Environment("compute_guest", "New UML guest route: out (default) or warp", False),
    "DOT_BRIDGE_PC_ROOT": Environment("cli", "Read-only PC root", False),
    "DOT_BRIDGE_PODMAN": Environment("workspace, mcp_stdio, supervise_protocol", "Enable sandbox tests with 1", False),
    "DOT_BRIDGE_PODMAN_DISTRO": Environment("workspace_exec", "Windows distribution, podman-machine-default", False),
    "DOT_BRIDGE_PODMAN_IMAGE": Environment("workspace_exec", "Image, localhost/dot-python:1", False),
    "DOT_BRIDGE_PODMAN_PYTHONPATH": Environment("workspace_exec", "Sandbox Python path, /work/src", False),
    "DOT_BRIDGE_ROOM_BACKGROUND_LOCK_TIMEOUT": Environment("delegate", "Room lock, 2 s, clamp 0..30", False),
    "DOT_BRIDGE_ROOM_PREPARE": Environment("backend", "Opt-in prepare request", False),
    "DOT_BRIDGE_ROOM_QUIET_SECONDS": Environment("delegate, ws", "Quiet period, 6 s, clamp 0..120", False),
    "DOT_BRIDGE_SSH": Environment("tailnet_worker", "SSH executable. SCP is a sibling", False),
    "DOT_BRIDGE_SUPERVISE_EFFORT": Environment("supervise", "Lead and worker fallback before medium", False),
    "DOT_BRIDGE_TAILBRIDGE_COMMIT": Environment("tailnet_worker", "Paired full revision override", False),
    "DOT_BRIDGE_TAILBRIDGE_SHA256": Environment("tailnet_worker", "Paired digest override", False),
    "DOT_BRIDGE_TAILSCALE_CLI": Environment("tailnet_worker", "PC client path", False),
    "DOT_BRIDGE_TASKS_ROOT": Environment("workspace_exec", "Podman store, ~/.local/share/dot-tasks", False),
    "DOT_BRIDGE_TS_CONTROL_RELAY": Environment("tailnet_worker, userland.sh", "Relay override or off", False),
    "DOT_BRIDGE_TS_CREDENTIAL_FILE": Environment("tailnet_worker", "Local API token or OAuth file. CLI wins.", True),
    "DOT_BRIDGE_TS_DERP_WS_STOCK": Environment("tailnet_worker", "Stock relay mode, on", False),
    "DOT_BRIDGE_TS_OAUTH_FILE": Environment("tailnet_worker", "Fallback for DOT_BRIDGE_TS_CREDENTIAL_FILE", True),
    "DOT_BRIDGE_TS_TAG": Environment("tailnet_worker", "Tag selection, tag:dot-cloud-workers", False),
    "DOT_BRIDGE_PRICING_BASIS": Environment(
        "usage_sources",
        "Bridge pricing: per-call (default), cumulative (legacy report), or base (legacy app rate basis only)",
    ),
    "DOT_BRIDGE_UPLOADS_AT_ONCE": Environment(
        "upload_slots",
        "Shared upload slots on this PC. Default 8, range 1 to 64. Uploads proceed when the slot wait expires.",
        False,
    ),
    "DOT_BRIDGE_UV_ARGS": Environment("dot_bridge.ps1", "Internal argument channel for the launcher", False),
    "DOT_BRIDGE_WIRE_FILE": Environment("wire", "Wire override path", False),
    "DOT_BRIDGE_WORKER_EFFORT": Environment("supervise", "Worker override before general effort", False),
    "DOT_BRIDGE_WORKER_SPARES": Environment("worker_plane, gateway", "Spare target, 1, range 0..4", False),
    "DOT_BRIDGE_WORKER_STRATEGIES": Environment("worker_plane", "Comma-separated creation strategies", False),
    "DOT_BRIDGE_WORKER_SUBAGENTS": Environment(
        "worker_plane, gateway", "Native worker collaboration opt-in, default client", False
    ),
    "DOT_BRIDGE_WORKER_TURN_REDUNDANCY": Environment("worker_plane", "Redundant turn fields on 1", False),
    "DOT_BRIDGE_WORKSPACE_ROOT": Environment(
        "cli, agents, mcp_stdio", "Project callbacks and conditional supervision", False
    ),
    "DOT_RECORDER_CODEX": Environment("runtime_env", "Codex CLI pin after DOT_BRIDGE_CODEX_BIN", False),
    "DOT_RECORDER_DIR": Environment("exec_recorder", "Legacy log directory", False),
    "DRIVERDATA": Environment("PS", "Clean mode session copy as DriverData", False),
    "DTN_ID_HELPER": Environment("tailnet_worker", "Helper recursion sentinel", False),
    "EDITOR": Environment("PS, env.sh", "Fallback editor", False),
    "GOPATH": Environment("env.sh", "Go workspace selection", False),
    "HOME": Environment(
        "dot_bridge, workspace_exec, cloud_worker_env, tailnet_worker, env.sh, rootbox, headless",
        "Worker and launcher homes. The Local Work sandbox uses /tmp.",
        False,
    ),
    "HOMEDRIVE": Environment("PS", "Clean mode session copy as HOMEDRIVE", False),
    "HOMEPATH": Environment("PS", "Clean mode session copy as HOMEPATH", False),
    "HTTPS_PROXY": Environment("rootbox", "Proxy pass-through, literal case", False),
    "HTTP_PROXY": Environment("rootbox", "Proxy pass-through, literal case", False),
    "LESS": Environment("env.sh", "Pager settings", False),
    "LOCALAPPDATA": Environment(
        "acceptance, hosts, log_review, runtime_env, PS",
        "Packages, logs, executable lookup and protected paths / Clean mode session copy as LOCALAPPDATA",
        False,
    ),
    "LOGONSERVER": Environment("PS", "Clean mode session copy as LOGONSERVER", False),
    "NO_COLOR": Environment("usage_table, PS", "Output color", False),
    "NO_PROXY": Environment("rootbox", "Proxy pass-through, literal case", False),
    "NPM_CONFIG_PREFIX": Environment("env.sh", "Node prefix", False),
    "OS": Environment(
        "dot_bridge.ps1, save_restore", "Windows_NT launcher branch and offline restore filename check", False
    ),
    "PAGER": Environment("env.sh", "Pager", False),
    "PATH": Environment(
        "runtime_env, gateway, workspace_exec, dot_bridge.cmd, PS, env.sh, tailnet_worker, headless",
        "Discovery and child forwarding. The Local Work sandbox uses /usr/bin:/bin.",
        False,
    ),
    "PATHEXT": Environment("gateway", "Windows child fallback", False),
    "PROGRAMDATA": Environment("PS", "Clean mode session copy as ProgramData", False),
    "PROGRAMFILES": Environment(
        "runtime_env, PS", "Installed application roots / Clean mode session copy as ProgramFiles", False
    ),
    "PROGRAMFILES(X86)": Environment("PS", "Clean mode session copy as ProgramFiles(x86)", False),
    "PROGRAMW6432": Environment("PS", "Clean mode session copy as ProgramW6432", False),
    "PUBLIC": Environment("PS", "Clean mode session copy as PUBLIC", False),
    "PWD": Environment("rootbox, workspace_exec", "Shell working directory", False),
    "REQUESTS_CA_BUNDLE": Environment("install.sh", "Worker CA fallback", False),
    "RUST_LOG": Environment("acceptance", "Inherit or warn", False),
    "SESSIONNAME": Environment("PS", "Clean mode session copy as SESSIONNAME", False),
    "SSL_CERT_FILE": Environment("install.sh, rootbox, remote_mcp", "Worker or remote client CA file", False),
    "CODEX_CA_CERTIFICATE": Environment("remote_mcp", "Remote client public relay CA file", False),
    "SYSTEMDRIVE": Environment("PS", "Clean mode session copy as SystemDrive", False),
    "SYSTEMROOT": Environment(
        "workspace_exec, gateway, PS", "Windows tools and child fallback / Clean mode session copy as SystemRoot", False
    ),
    "TEMP": Environment("PS, gateway", "Temporary path protection and fallback", False),
    "TMP": Environment("PS, gateway", "Temporary path protection and fallback", False),
    "TMPDIR": Environment("workspace_exec", "Child temporary files", False),
    "TZ": Environment("runtime_env", "Time zone override", False),
    "USERDNSDOMAIN": Environment("PS", "Clean mode session copy as USERDNSDOMAIN", False),
    "USERDOMAIN": Environment("PS", "Clean mode session copy as USERDOMAIN", False),
    "USERDOMAIN_ROAMINGPROFILE": Environment("PS", "Clean mode session copy as USERDOMAIN_ROAMINGPROFILE", False),
    "USERNAME": Environment("PS", "Clean mode session copy as USERNAME", False),
    "USERPROFILE": Environment(
        "dot_bridge.ps1, dot_bridge.cmd, PS", "Home resolution / Clean mode session copy as USERPROFILE", False
    ),
    "UV_OFFLINE": Environment("install_mcp", "Forward to Codex MCP when nonempty", False),
    "UV_PROJECT_ENVIRONMENT": Environment("dot_bridge", "Shared checkout UV environment", False),
    "UV_PYTHON_INSTALL_DIR": Environment("install_mcp", "Forward to Codex MCP when nonempty", False),
    "VISUAL": Environment("PS", "Preferred editor", False),
    "WINDIR": Environment("gateway, PS", "Windows child fallback / Clean mode session copy as windir", False),
    "XDG_BIN_HOME": Environment("dot_bridge, dot_bridge.ps1, dot_bridge.cmd", "uv lookup", False),
    "XDG_DATA_HOME": Environment("runtime_env", "Private Codex installation on Unix", False),
    "XDG_RUNTIME_DIR": Environment("workspace_exec", "Podman pass-through", False),
    "http_proxy": Environment("rootbox", "Proxy pass-through, literal case", False),
    "https_proxy": Environment("rootbox", "Proxy pass-through, literal case", False),
    "no_proxy": Environment("rootbox", "Proxy pass-through, literal case", False),
}
FILES = {
    "D/reservation-looks.json": FileFamily(
        "D/reservation-looks.json",
        "Workers and cloud",
        "reservations",
        "When compute list or doctor last asked the service about a reservation whose owner is gone.",
    ),
    "D/specs/{name}.toml": FileFamily(
        "D/specs/{name}.toml", "Workers and cloud", "compute_spec", "Named machine file for compute up and apply."
    ),
    "D/hedge-refusals/{hash}": FileFamily(
        "D/hedge-refusals/{hash}",
        "Gateway",
        "hedge",
        "An exact marker replays the refusal for seven days. Conversation markers suppress another race. "
        "Overflow records can return conversation_conflict when the original decision cannot be verified.",
    ),
    "D/job-cursors.json": FileFamily(
        "D/job-cursors.json",
        "Workers and cloud",
        "compute_job",
        "Byte offsets for the last 200 job logs read on this PC. Concurrent readers update them under D/job-cursors.lock.",
    ),
    "~/.local/state/dot-bridge/jobs/{name}/ on the lease": FileFamily(
        "~/.local/state/dot-bridge/jobs/{name}/ on the lease",
        "Workers and cloud",
        "job_remote",
        "A job of compute job: job.json has the command and its processes, end.json the exit code, log-* the output.",
    ),
    "D/quota-{quota,gateway}.json[.lock]": FileFamily(
        "D/quota-{quota,gateway}.json[.lock]",
        "Sessions and reporting",
        "dot_limits",
        "Estimated usage warnings already delivered this window, per output.",
    ),
    "/tmp/dot-bridge-save-{nonce}/ on the lease": FileFamily(
        "/tmp/dot-bridge-save-{nonce}/ on the lease",
        "Workers and cloud",
        "compute_save",
        "Temporary inventory and transfer data, removed after the save when reachable.",
    ),
    "DIR/{.save.lock,.lease-HANDLE,.includes-credentials}": FileFamily(
        "DIR/{.save.lock,.lease-HANDLE,.includes-credentials}",
        "Workers and cloud",
        "compute_save",
        "Save lock, lease identity (formerly .lease) and persistent credential opt-in marker.",
    ),
    "D/saves/{handle}/ or DIR": FileFamily(
        "D/saves/{handle}/ or DIR",
        "Workers and cloud",
        "compute_save",
        "Keep the whole directory. manifest.json selects the latest snapshot. restore.sh uses objects/ and recipes/{snapshot}/{manifest.json,steps,files.tar}.",
    ),
    "uv/dot-bridge/.bridge-first/": FileFamily(
        "uv/dot-bridge/.bridge-first/",
        "Install",
        "posix_install",
        "First installation on Linux and macOS: its generations, the selected commands, readers and installer-pending.json",
    ),
    "uv/dot-bridge/.bridge-first-publication.lock": FileFamily(
        "uv/dot-bridge/.bridge-first-publication.lock",
        "Install",
        "updater",
        "Serialize the replacement of the first installation after an update",
    ),
    "uv/dot-bridge/.bridge-versions/": FileFamily(
        "uv/dot-bridge/.bridge-versions/",
        "Install",
        "updater",
        "Verified release directories, selection and interrupted-update recovery",
    ),
    "~/.local/state/dot_bridge/autostart/": FileFamily(
        "~/.local/state/dot_bridge/autostart/",
        "Profile",
        "user_scheduler",
        "Each task keeps its registration in receipt.json and records persistent launcher failures in failures.json. "
        "On Windows, last-log.json records the last failure digest and log time.",
    ),
    "%LOCALAPPDATA%/DotBridge/installs/*/": FileFamily(
        "%LOCALAPPDATA%/DotBridge/installs/*/",
        "Install",
        "upgrade_install",
        "Verified builds, owner.json, plan.json and blocked launcher details in pending.json",
    ),
    "uv/.dot-bridge-store": FileFamily(
        "uv/.dot-bridge-store", "Install", "upgrade_install", "Path of the Windows bootstrap generations"
    ),
    "uv/.dot-bridge-install-*/": FileFamily(
        "uv/.dot-bridge-install-*/",
        "Install",
        "upgrade_install",
        "Generation of an earlier installer. Moved when no program uses it.",
    ),
    "uv/.dot-bridge-active": FileFamily(
        "uv/.dot-bridge-active", "Install", "upgrade_install", "Current Windows bootstrap generation"
    ),
    "uv/.dot-bridge-rollback/": FileFamily(
        "uv/.dot-bridge-rollback/",
        "Install",
        "upgrade_install",
        "Transaction of an earlier installer. The next install finishes it.",
    ),
    "~/.cg_profiles.json": FileFamily(
        "~/.cg_profiles.json",
        "Profile",
        "PS profiles",
        "Registry. ConfigPath / --config or CG_PROFILES_CONFIG override",
    ),
    "P/state.json": FileFamily("P/state.json", "Profile", "PS", "Last launch data"),
    "P/launch.log": FileFamily("P/launch.log", "Profile", "PS", "Over 1 MiB retains last 2000 lines"),
    "P/backups/cg_profiles.{stamp}.{reason}.json": FileFamily(
        "P/backups/cg_profiles.{stamp}.{reason}.json", "Profile", "PS", "Most recent 30"
    ),
    "P/backups/seed/{stamp-name}*/": FileFamily(
        "P/backups/seed/{stamp-name}*/", "Profile", "PS", "Displaced seed items"
    ),
    "P/backups/powershell-profile.{stamp}-{id}.ps1": FileFamily(
        "P/backups/powershell-profile.{stamp}-{id}.ps1", "Profile", "PS", "Shell profile backup"
    ),
    "P/icons/chatgpt.ico": FileFamily("P/icons/chatgpt.ico", "Profile", "PS", "Stable shortcut icon"),
    "P/edit-{stamp}-{id}.json": FileFamily("P/edit-{stamp}-{id}.json", "Profile", "PS", "Validated editor scratch"),
    "U/ and U/.codex/": FileFamily(
        "U/ and U/.codex/", "Profile", "PS profiles", "Separate app data and home unless custom or shared"
    ),
    "U/{Local State,lockfile,browser-sidebar-page-states.json,statsig-state.json}": FileFamily(
        "U/{Local State,lockfile,browser-sidebar-page-states.json,statsig-state.json}",
        "Profile",
        "PS",
        "Discovery markers",
    ),
    "U/{Default,Crashpad,sentry,logs,web/Codex}/": FileFamily(
        "U/{Default,Crashpad,sentry,logs,web/Codex}/",
        "Profile",
        "PS",
        "App activity input. Stock app owns its default data root",
    ),
    "H/{sqlite,.sandbox,logs,plugins,vendor_imports}/": FileFamily(
        "H/{sqlite,.sandbox,logs,plugins,vendor_imports}/", "Profile", "PS", "Home activity input"
    ),
    "U or H sibling .cg-trash/{label}-{leaf?}-{stamp}*": FileFamily(
        "U or H sibling .cg-trash/{label}-{leaf?}-{stamp}*", "Profile", "PS", "Recoverable purge"
    ),
    "H/{AGENTS.md,skills,rules,prompts} or selected seed": FileFamily(
        "H/{AGENTS.md,skills,rules,prompts} or selected seed",
        "Profile",
        "PS",
        "Seed input and destination, blocked patterns in PS",
    ),
    "Desktop or Programs/ChatGPT Profiles/ChatGPT (NAME).lnk": FileFamily(
        "Desktop or Programs/ChatGPT Profiles/ChatGPT (NAME).lnk", "Profile", "PS", "Per-profile shortcuts"
    ),
    "$PROFILE.CurrentUserAllHosts": FileFamily(
        "$PROFILE.CurrentUserAllHosts", "Profile", "PS", "Managed alias and argument completion"
    ),
    "L/cg_profile.ps1 and L/cg_profile.cmd": FileFamily(
        "L/cg_profile.ps1 and L/cg_profile.cmd", "Profile", "PS", "Installed launcher and companion"
    ),
    "L/cg_profile.ps1.previous": FileFamily("L/cg_profile.ps1.previous", "Profile", "PS", "Previous launcher"),
    "{install}/AppxManifest.xml and app/resources/*.ico": FileFamily(
        "{install}/AppxManifest.xml and app/resources/*.ico", "Profile", "PS", "MSIX discovery and icon input"
    ),
    "%LOCALAPPDATA%/Packages/OpenAI.Codex_*/LocalCache/Local/Codex/Logs/????/??/??/*.log": FileFamily(
        "%LOCALAPPDATA%/Packages/OpenAI.Codex_*/LocalCache/Local/Codex/Logs/????/??/??/*.log",
        "Profile",
        "acceptance log_review",
        "ChatGPT Desktop logs",
    ),
    "{dir}/.{leaf}.{id}.tmp or {icon}.{id}.tmp": FileFamily(
        "{dir}/.{leaf}.{id}.tmp or {icon}.{id}.tmp", "Profile", "PS", "Same-directory staged writes"
    ),
    "scripts/dot_bridge/pyproject.toml": FileFamily(
        "scripts/dot_bridge/pyproject.toml", "Package", "distribution", "Checkout source"
    ),
    "scripts/dot_bridge/uv.lock": FileFamily(
        "scripts/dot_bridge/uv.lock", "Package", "distribution", "Checkout source"
    ),
    "uv tool dir/dot-bridge/uv-receipt.toml": FileFamily(
        "uv tool dir/dot-bridge/uv-receipt.toml",
        "Tool installation",
        "distribution",
        "Verify public launchers against the selected installation before setup or removal",
    ),
    "scripts/dot_bridge/.venv or .venv-{os} or UV_PROJECT_ENVIRONMENT": FileFamily(
        "scripts/dot_bridge/.venv or .venv-{os} or UV_PROJECT_ENVIRONMENT",
        "Setup and client",
        "dot_bridge",
        "Local sync state, isolated preview on Windows",
    ),
    "L/dot_bridge{,.cmd,.ps1}": FileFamily(
        "L/dot_bridge{,.cmd,.ps1}", "Setup and client", "install_mcp", "Bridge shims"
    ),
    "L/dot_executor{,.cmd,.ps1}": FileFamily(
        "L/dot_executor{,.cmd,.ps1}", "Setup and client", "install_mcp", "Recorder shims"
    ),
    "D/backup-index.good.json": FileFamily(
        "D/backup-index.good.json", "Setup and client", "install_mcp", "Checksummed backup index for verified repair"
    ),
    "D/backup-index.json": FileFamily(
        "D/backup-index.json", "Setup and client", "install_mcp", "Ownership of config and catalog backups"
    ),
    "H/config.toml": FileFamily(
        "H/config.toml", "Setup and client", "install_mcp desktop", "Provider, MCP and user catalog settings"
    ),
    "H/auth.json": FileFamily("H/auth.json", "Setup and client", "auth PS", "Sign-in state"),
    "H/auth.lock": FileFamily("H/auth.lock", "Setup and client", "auth", "Direct refresh lock"),
    "H/dot_bridge_refresh.lock": FileFamily(
        "H/dot_bridge_refresh.lock", "Setup and client", "auth", "Refresh coordination"
    ),
    "D/refresh-last.json": FileFamily("D/refresh-last.json", "Setup and client", "auth", "Refresh report"),
    "D/refresh-open.json": FileFamily("D/refresh-open.json", "Setup and client", "auth", "Last started renewal"),
    "D/circuit-*.json": FileFamily("D/circuit-*.json", "Setup and client", "upstream", "Open circuit expiry"),
    "D/computer.json": FileFamily(
        "D/computer.json",
        "Local Work",
        "headless",
        "Private installation, owner digest, executor and active service settings",
    ),
    "D/computer.lock": FileFamily("D/computer.lock", "Local Work", "headless", "Protect the registration record"),
    "D/computer.serve.lock": FileFamily(
        "D/computer.serve.lock", "Local Work", "headless", "Allow one service or registration at a time per profile"
    ),
    "D/replay/*": FileFamily(
        "D/replay/*",
        "Setup and client",
        "replay",
        "Private turn receipts and locks. detached/ indexes disconnected turns. *.index.lock protects index changes.",
    ),
    "D/worker-model-health.json": FileFamily(
        "D/worker-model-health.json",
        "Setup and client",
        "model_health",
        "Recent per-account Dot model outcomes and catalog",
    ),
    "D/worker-model-health.json.lock": FileFamily(
        "D/worker-model-health.json.lock", "Setup and client", "model_health", "Serializes model observation updates"
    ),
    "~/.dot_bridge/accounts/dot_worker_limit.json": FileFamily(
        "~/.dot_bridge/accounts/dot_worker_limit.json",
        "Setup and client",
        "dot_limits",
        "Worker evidence and probe reservations shared by profile homes, keyed by account and user digest",
    ),
    "~/.dot_bridge/accounts/dot_worker_limit.json.lock": FileFamily(
        "~/.dot_bridge/accounts/dot_worker_limit.json.lock",
        "Setup and client",
        "dot_limits",
        "Serializes per-user worker evidence and probe reservations",
    ),
    "~/.dot_bridge/registries/*.root": FileFamily(
        "~/.dot_bridge/registries/*.root",
        "Workers",
        "worker_plane",
        "Locates local worker registries for physical thread ownership checks",
    ),
    "~/.dot_bridge/registries/publication.lock": FileFamily(
        "~/.dot_bridge/registries/publication.lock",
        "Workers",
        "worker_plane",
        "Serializes fork publication and archive claims across profile homes",
    ),
    "~/.dot_bridge/uploads/*.lock": FileFamily(
        "~/.dot_bridge/uploads/*.lock",
        "Workers and cloud",
        "upload_slots",
        "One place each among the uploads that all programs of this user run at once",
    ),
    "~/.dot_bridge/settings/*.lock": FileFamily(
        "~/.dot_bridge/settings/*.lock",
        "Setup and client",
        "fileio",
        "One writer for each client settings file, also when links lead to it",
    ),
    "D/dot_worker_limit.json": FileFamily(
        "D/dot_worker_limit.json",
        "Setup and client",
        "dot_limits",
        "Legacy scoped worker outcomes and profile-local unscoped evidence",
    ),
    "D/dot_worker_limit.json.lock": FileFamily(
        "D/dot_worker_limit.json.lock", "Setup and client", "dot_limits", "Serializes worker outcome updates"
    ),
    "D/orbit_daily_limit.json": FileFamily(
        "D/orbit_daily_limit.json", "Setup and client", "dot_limits", "Per-account room outcomes and daily notices"
    ),
    "D/orbit_daily_limit.json.lock": FileFamily(
        "D/orbit_daily_limit.json.lock", "Setup and client", "dot_limits", "Serializes room outcome updates"
    ),
    "D/upstream-last.json": FileFamily("D/upstream-last.json", "Setup and client", "upstream", "Failure summary"),
    "H/models_cache.json": FileFamily(
        "H/models_cache.json", "Setup and client", "catalog contract", "Codex model cache"
    ),
    "D/catalog.json or config model_catalog_json path": FileFamily(
        "D/catalog.json or config model_catalog_json path", "Setup and client", "catalog install_mcp", "Picker catalog"
    ),
    "D/model-aliases.json": FileFamily(
        "D/model-aliases.json", "Setup and client", "model_aliases", "Optional alias definitions"
    ),
    "D/wire.json or DOT_BRIDGE_WIRE_FILE": FileFamily(
        "D/wire.json or DOT_BRIDGE_WIRE_FILE", "Setup and client", "wire", "Wire overrides"
    ),
    "D/contract.json": FileFamily("D/contract.json", "Setup and client", "contract", "Last contract state"),
    "D/setup.lock": FileFamily("D/setup.lock", "Setup and client", "install_mcp", "Configuration updates"),
    "D/setup-cloud.json": FileFamily("D/setup-cloud.json", "Setup and client", "install_mcp", "Cloud setup stamp"),
    "D/setup-cloud.lock": FileFamily(
        "D/setup-cloud.lock", "Setup and client", "install_mcp", "Background setup serialization"
    ),
    "H/AGENTS.md": FileFamily("H/AGENTS.md", "Setup and client", "install_mcp", "Delegation hint block"),
    "skills/dot-bridge/SKILL.md in checkout": FileFamily(
        "skills/dot-bridge/SKILL.md in checkout", "Setup and client", "agent_spec hosts", "Source skill"
    ),
    "H/skills/dot-bridge/SKILL.md": FileFamily(
        "H/skills/dot-bridge/SKILL.md", "Setup and client", "install_mcp cli", "Codex install"
    ),
    "A/skills/dot-bridge/SKILL.md": FileFamily(
        "A/skills/dot-bridge/SKILL.md", "Setup and client", "hosts", "Claude Code install"
    ),
    "~/.claude.json or {explicit config dir}/.claude.json": FileFamily(
        "~/.claude.json or {explicit config dir}/.claude.json",
        "Setup and client",
        "hosts",
        "Claude Code config. Also probe ~/claude-profiles/*/.claude (hosts:294)",
    ),
    "{cwd}/.mcp.json": FileFamily("{cwd}/.mcp.json", "Setup and client", "hosts", "Claude project config"),
    "{desktop-dir}/claude_desktop_config.json": FileFamily(
        "{desktop-dir}/claude_desktop_config.json", "Setup and client", "hosts", "Claude Desktop Chat"
    ),
    "{Claude config}.dot_bridge-install.json": FileFamily(
        "{Claude config}.dot_bridge-install.json", "Setup and client", "hosts", "Installer record"
    ),
    "{Claude config}.bridge.lock": FileFamily(
        "{Claude config}.bridge.lock", "Setup and client", "hosts", "Installer lock"
    ),
    "{H,A}/.dot_bridge/backups/skill-link-*": FileFamily(
        "{H,A}/.dot_bridge/backups/skill-link-*",
        "Setup and client",
        "hosts",
        "Detached directory link under the chosen host root",
    ),
    "{changed file}.dot_bridge-backup-{UTC}[-N]": FileFamily(
        "{changed file}.dot_bridge-backup-{UTC}[-N]",
        "Setup and client",
        "install_mcp hosts",
        "Configuration, catalog, hint or skill backup",
    ),
    "{dir}/.{leaf}.{unique}.tmp": FileFamily(
        "{dir}/.{leaf}.{unique}.tmp", "Setup and client", "fileio backend", "Atomic updates and staged downloads"
    ),
    "D/gateway-settings.good.json": FileFamily(
        "D/gateway-settings.good.json",
        "Managed gateway, remote plan and logs",
        "gateway",
        "Checksummed settings for verified repair",
    ),
    "D/gateway-release.json": FileFamily(
        "D/gateway-release.json",
        "Managed gateway, remote plan and logs",
        "gateway",
        "Release and start time of the last gateway on this home",
    ),
    "D/pool-waits/{pid}-{port}.json": FileFamily(
        "D/pool-waits/{pid}-{port}.json",
        "Managed gateway, remote plan and logs",
        "limit_wait",
        "Live process identity, number of waiting requests and earliest pool retry",
    ),
    "D/gateway-shares.sqlite3": FileFamily(
        "D/gateway-shares.sqlite3",
        "Managed gateway, remote plan and logs",
        "gateway_share",
        "Operator limits, recent visits, running turns and waiting order",
    ),
    "D/gateway-run-{process}.activity": FileFamily(
        "D/gateway-run-{process}.activity",
        "Managed gateway, remote plan and logs",
        "gateway_share",
        "Active account claims and last observed finishes before a pause or recovery",
    ),
    "D/gateway-run-{process}.lock": FileFamily(
        "D/gateway-run-{process}.lock",
        "Managed gateway, remote plan and logs",
        "gateway_share",
        "Shows that a gateway tracking account activity or Codex turns still runs",
    ),
    "D/restart-{port}.json": FileFamily(
        "D/restart-{port}.json",
        "Managed gateway, remote plan and logs",
        "gateway_restart",
        "Port, supervisor identity and current serving generation",
    ),
    "D/restart-{generation}": FileFamily(
        "D/restart-{generation}",
        "Managed gateway, remote plan and logs",
        "gateway_restart",
        "Request to replace this serving generation",
    ),
    "D/gateway-exit.json": FileFamily(
        "D/gateway-exit.json", "Managed gateway, remote plan and logs", "gateway", "Supervisor exit and retry record"
    ),
    "D/recovery-live.json": FileFamily(
        "D/recovery-live.json",
        "Managed gateway, remote plan and logs",
        "recovery",
        "Local activity sample for recovery status",
    ),
    "D/recovery-live.lock": FileFamily(
        "D/recovery-live.lock", "Managed gateway, remote plan and logs", "recovery", "Serializes activity samples"
    ),
    "D/gateway-settings.json": FileFamily(
        "D/gateway-settings.json", "Managed gateway, remote plan and logs", "gateway", "Saved settings"
    ),
    "D/managed.json": FileFamily("D/managed.json", "Managed gateway, remote plan and logs", "gateway", "Active record"),
    "D/serve-{port}.json": FileFamily(
        "D/serve-{port}.json",
        "Managed gateway, remote plan and logs",
        "gateway",
        "Process ID of a running serve command",
    ),
    "D/managed-token.txt": FileFamily(
        "D/managed-token.txt", "Managed gateway, remote plan and logs", "gateway", "Private provider credential"
    ),
    "D/gateway.owner": FileFamily("D/gateway.owner", "Managed gateway, remote plan and logs", "gateway", "Child lease"),
    "D/gateway-restart.lock": FileFamily(
        "D/gateway-restart.lock",
        "Managed gateway, remote plan and logs",
        "gateway_restart",
        "Serialize graceful restart requests",
    ),
    "D/gateway.lock": FileFamily(
        "D/gateway.lock", "Managed gateway, remote plan and logs", "gateway", "Lifecycle serialization"
    ),
    "D/stop-{instance}": FileFamily(
        "D/stop-{instance}", "Managed gateway, remote plan and logs", "gateway", "Stop signal"
    ),
    "D/gateway-update-{instance}[.draining]": FileFamily(
        "D/gateway-update-{instance}[.draining]",
        "Managed gateway, remote plan and logs",
        "gateway",
        "Queued replacement",
    ),
    "D/gateway-update-{instance}.idle or .checking": FileFamily(
        "D/gateway-update-{instance}.idle or .checking",
        "Managed gateway, remote plan and logs",
        "gateway",
        "One-shot idle stop request and listener claim",
    ),
    "D/gateway-child.log[.1 through .3]": FileFamily(
        "D/gateway-child.log[.1 through .3]",
        "Managed gateway, remote plan and logs",
        "gateway",
        "Rotating child output",
    ),
    "D/events.jsonl, events.1, events.jsonl.lock, signin.*.stamp": FileFamily(
        "D/events.jsonl, events.1, events.jsonl.lock, signin.*.stamp",
        "Local changes",
        "events",
        "Two journal generations and their lock. events-fitness.jsonl and events-fitness.1 carry fitness notices. events-contract.jsonl and events-contract.1 record renewal contract changes and recoveries, with service.contract_*.stamp for duplicate suppression. events-route.jsonl and events-route.1 record route changes, revived leases and lease journal failures. machine.{unfit,fit}.stamp keep each of them from being written twice. signin.*.stamp and quota.estimate{80,95}.stamp suppress duplicate warnings.",
    ),
    "D/fitness-outbox/{prepare.json,*.ready,sender.lock}": FileFamily(
        "D/fitness-outbox/{prepare.json,*.ready,sender.lock}",
        "Local changes",
        "fitness_delivery",
        "Fitness notices between the lease list and their journal. A damaged one is dropped.",
    ),
    "D/gateway-listening.port": FileFamily(
        "D/gateway-listening.port", "Local changes", "gateway", "Port of the supervised listener"
    ),
    "D/gateway-access.jsonl or --log-file": FileFamily(
        "D/gateway-access.jsonl or --log-file", "Managed gateway, remote plan and logs", "cli gateway", "Request ledger"
    ),
    "--token-file or probe file": FileFamily(
        "--token-file or probe file", "Managed gateway, remote plan and logs", "cli", "Server or probe credential input"
    ),
    "D/remote-mcp-{port}-{target-hash}.tls/{ca.pem,server.pem,server.key,relay.py}": FileFamily(
        "D/remote-mcp-{port}-{target-hash}.tls/{ca.pem,server.pem,server.key,relay.py}",
        "Managed gateway, remote plan and logs",
        "remote_mcp",
        "Per-target TLS relay and private server key",
    ),
    "D/remote-mcp-{port}-{target-hash}.tls/prepare.lock": FileFamily(
        "D/remote-mcp-{port}-{target-hash}.tls/prepare.lock",
        "Managed gateway, remote plan and logs",
        "remote_mcp",
        "Serialize relay preparation",
    ),
    "R/ca.pem": FileFamily(
        "R/ca.pem", "Managed gateway, remote plan and logs", "remote_mcp", "Public trust anchor for the client shell"
    ),
    "D/remote-mcp-{port}-{target-hash}.token[.lock]": FileFamily(
        "D/remote-mcp-{port}-{target-hash}.token[.lock]",
        "Managed gateway, remote plan and logs",
        "remote_mcp",
        "Prepared private local file and lock",
    ),
    "R/.incoming-{nonce}[.installed]/{token,SKILL.md,ca.pem}": FileFamily(
        "R/.incoming-{nonce}[.installed]/{token,SKILL.md,ca.pem}",
        "Managed gateway, remote plan and logs",
        "remote_mcp",
        "Remote staging and cleanup",
    ),
    "R/token": FileFamily(
        "R/token", "Managed gateway, remote plan and logs", "remote_mcp", "Private remote provider credential"
    ),
    "R/mcp-headers.sh": FileFamily(
        "R/mcp-headers.sh", "Managed gateway, remote plan and logs", "remote_mcp", "Header helper"
    ),
    "R/config.toml": FileFamily(
        "R/config.toml", "Managed gateway, remote plan and logs", "remote_mcp", "Remote provider and required MCP"
    ),
    "R/catalog.json": FileFamily(
        "R/catalog.json", "Managed gateway, remote plan and logs", "remote_mcp", "Remote picker"
    ),
    "R/skills/dot-bridge/SKILL.md": FileFamily(
        "R/skills/dot-bridge/SKILL.md", "Managed gateway, remote plan and logs", "remote_mcp", "Remote skill"
    ),
    "R/.install-* and temporary sibling of SKILL.md": FileFamily(
        "R/.install-* and temporary sibling of SKILL.md",
        "Managed gateway, remote plan and logs",
        "remote_mcp",
        "Atomic staging",
    ),
    "~/.cache/dot_bridge-acceptance/run-*": FileFamily(
        "~/.cache/dot_bridge-acceptance/run-*",
        "Managed gateway, remote plan and logs",
        "acceptance",
        "Disposable probe directory",
    ),
    "H/logs_2.sqlite": FileFamily(
        "H/logs_2.sqlite", "Managed gateway, remote plan and logs", "log_review", "Codex log review"
    ),
    "D/sessions.json": FileFamily("D/sessions.json", "Sessions and reporting", "sessions", "Project sessions"),
    "D/sessions.lock": FileFamily("D/sessions.lock", "Sessions and reporting", "sessions", "Registry lock"),
    "D/locks/{key}.lock": FileFamily(
        "D/locks/{key}.lock", "Sessions and reporting", "sessions", "Project serialization"
    ),
    "D/room-replies/{digest}.json": FileFamily(
        "D/room-replies/{digest}.json",
        "Sessions and reporting",
        "delegate",
        "Per-key dispatch intent, post and reply digests, refusal",
    ),
    "D/room-abandoned.lock": FileFamily(
        "D/room-abandoned.lock", "Sessions and reporting", "delegate", "Serializes abandoned turn updates"
    ),
    "D/room-turn-{digest}.lock": FileFamily(
        "D/room-turn-{digest}.lock", "Sessions and reporting", "delegate", "Per-room admission lock"
    ),
    "D/analytics.pending-*.jsonl": FileFamily(
        "D/analytics.pending-*.jsonl", "Sessions and reporting", "analytics", "Pending analytics records"
    ),
    "D/room-turn.lock": FileFamily("D/room-turn.lock", "Sessions and reporting", "delegate", "Room turn lock"),
    "D/room-abandoned.json": FileFamily(
        "D/room-abandoned.json", "Sessions and reporting", "delegate", "Abandoned turn state"
    ),
    "D/delegations/{id}.json": FileFamily(
        "D/delegations/{id}.json", "Sessions and reporting", "cli delegate", "Background result"
    ),
    "D/delegations/{id}.cancel": FileFamily(
        "D/delegations/{id}.cancel", "Sessions and reporting", "delegate", "Stop request"
    ),
    "D/delegations/results.lock": FileFamily(
        "D/delegations/results.lock", "Sessions and reporting", "delegate", "Result update"
    ),
    "H/supervise/{job}.json and {job}.lock": FileFamily(
        "H/supervise/{job}.json and {job}.lock",
        "Sessions and reporting",
        "mcp_stdio supervise_store",
        "Supervisor job and lock",
    ),
    "D/analytics.jsonl": FileFamily("D/analytics.jsonl", "Sessions and reporting", "analytics", "Per-turn telemetry"),
    "D/analytics.jsonl.fsync and analytics.jsonl.fsync-{cause}": FileFamily(
        "D/analytics.jsonl.fsync and analytics.jsonl.fsync-{cause}",
        "Sessions and reporting",
        "analytics, status, doctor",
        "Storage error from the last ledger sync. A successful sync clears the warning.",
    ),
    "D/analytics.{serial}.window": FileFamily(
        "D/analytics.{serial}.window",
        "Sessions and reporting",
        "analytics",
        "Newest record time and damaged line count of a closed segment",
    ),
    "D/analytics.{serial}.jsonl": FileFamily(
        "D/analytics.{serial}.jsonl", "Sessions and reporting", "analytics", "Rotated telemetry with a 12-digit serial"
    ),
    "D/analytics.lock": FileFamily("D/analytics.lock", "Sessions and reporting", "analytics", "Ledger lock"),
    "D/quota-preflight.json": FileFamily(
        "D/quota-preflight.json", "Sessions and reporting", "quota_cache", "Quota cache"
    ),
    "D/pricing.json": FileFamily("D/pricing.json", "Sessions and reporting", "pricing", "Pricing override"),
    "D/pricing-cache.json": FileFamily("D/pricing-cache.json", "Sessions and reporting", "pricing", "Fetched pricing"),
    "D/usage-index.json": FileFamily(
        "D/usage-index.json", "Sessions and reporting", "usage_sources usage_report", "Codex rollout index"
    ),
    "D/usage-index-claude.json": FileFamily(
        "D/usage-index-claude.json", "Sessions and reporting", "usage_sources usage_report", "Claude index"
    ),
    "D/mcp-front/*.json": FileFamily(
        "D/mcp-front/*.json", "Setup and client", "mcp_front", "Tool listing for the next MCP session"
    ),
    "H/{sessions,archived_sessions}/**/rollout-*.jsonl[.zst]": FileFamily(
        "H/{sessions,archived_sessions}/**/rollout-*.jsonl[.zst]",
        "Sessions and reporting",
        "usage_sources",
        "Codex usage input",
    ),
    "A/projects/**/*.jsonl and profile or --claude-dir variants": FileFamily(
        "A/projects/**/*.jsonl and profile or --claude-dir variants",
        "Sessions and reporting",
        "usage_sources",
        "Claude usage input",
    ),
    "D/exec-events-{UTC day}.jsonl or --log-dir": FileFamily(
        "D/exec-events-{UTC day}.jsonl or --log-dir",
        "Sessions and reporting",
        "exec_recorder",
        "Daily events. Unpinned fallback directories only",
    ),
    "{exec log dir}/exec-control.json": FileFamily(
        "{exec log dir}/exec-control.json",
        "Sessions and reporting",
        "exec_proxy",
        "WebSocket control discovery, private",
    ),
    "{task root}/{root,run}/": FileFamily(
        "{task root}/{root,run}/",
        "Sessions and reporting",
        "workspace_exec",
        "Podman storage under ~/.local/share/dot-tasks by default",
    ),
    "D/bindings/links/{sha256}.json": FileFamily(
        "D/bindings/links/{sha256}.json",
        "Workers and cloud",
        "provider_bridge",
        "Private response and paused tool lookup",
    ),
    "D/bindings/{hash40}.json": FileFamily(
        "D/bindings/{hash40}.json", "Workers and cloud", "provider_bridge", "Conversation mapping"
    ),
    "D/bindings/{hash3}.lock": FileFamily(
        "D/bindings/{hash3}.lock", "Workers and cloud", "provider_bridge", "Conversation mapping writes and cleaning"
    ),
    "D/bindings/{hash3}.publish.lock": FileFamily(
        "D/bindings/{hash3}.publish.lock",
        "Workers and cloud",
        "provider_bridge",
        "Conversation mapping publication and final removal",
    ),
    "D/agents/{name-sha256}.json": FileFamily(
        "D/agents/{name-sha256}.json", "Workers and cloud", "agents", "Worker, delivery receipts and claims until close"
    ),
    "D/agents/{generation-hash}-{artifact-hash}.blob": FileFamily(
        "D/agents/{generation-hash}-{artifact-hash}.blob",
        "Workers and cloud",
        "agents",
        "Private verified turn bytes until worker close",
    ),
    "D/agents/{generation-hash}-input-{attachment-hash}.blob": FileFamily(
        "D/agents/{generation-hash}-input-{attachment-hash}.blob",
        "Workers and cloud",
        "retained_inputs",
        "Private attachment bytes until close, oldest-turn eviction or one-hour expiry",
    ),
    "D/agents/{name-sha256}.closed": FileFamily(
        "D/agents/{name-sha256}.closed",
        "Workers and cloud",
        "agents",
        "Legacy close receipt. Check ownership before using it when the current receipt is missing.",
    ),
    "D/agents/{custody-name-sha256}.closed": FileFamily(
        "D/agents/{custody-name-sha256}.closed",
        "Workers and cloud",
        "agents",
        "Hash of custody and name. Close receipts and retired key hashes last seven days.",
    ),
    "D/workers/fork-ledger.json": FileFamily(
        "D/workers/fork-ledger.json",
        "Workers and cloud",
        "fork_ledger",
        "Record slot recovery checks. Prune created thread IDs after six hours "
        "and settled attempts after seven days on the next update",
    ),
    "D/workers/fork-ledger.json.lock": FileFamily(
        "D/workers/fork-ledger.json.lock", "Workers and cloud", "fork_ledger", "Persistent lock for fork ledger updates"
    ),
    "D/agents/team.lock": FileFamily("D/agents/team.lock", "Workers and cloud", "agents", "Team serialization"),
    "D/agents/{session}.owner": FileFamily("D/agents/{session}.owner", "Workers and cloud", "agents", "Session lease"),
    "D/agents/export-{hash}.lock": FileFamily(
        "D/agents/export-{hash}.lock", "Workers and cloud", "agents", "Export serialization"
    ),
    "D/machines/{machines.json,*.lock,wake-*}": FileFamily(
        "D/machines/{machines.json,*.lock,wake-*}",
        "Machines",
        "machines",
        "Registered Linux machines with the digest of each token, locks and wake requests",
    ),
    "D/machines/lease-ssh-config": FileFamily(
        "D/machines/lease-ssh-config",
        "Machines",
        "machines",
        "Owner-only SSH config of machines that are compute leases",
    ),
    "D/machines/tls/": FileFamily(
        "D/machines/tls/",
        "Machines",
        "remote_mcp",
        "Private issuer and server key of the tunnel end",
    ),
    "D/machines/supervisor{.json,.log,-start.log,.stop-*}": FileFamily(
        "D/machines/supervisor{.json,.log,-start.log,.stop-*}",
        "Machines",
        "machine_supervisor",
        "State with the secret of the local control channel, log and stop request",
    ),
    "D/machines/outcomes/{name-hash}-{turn}.json": FileFamily(
        "D/machines/outcomes/{name-hash}-{turn}.json",
        "Machines",
        "machine_supervisor",
        "Last typed refusal of a machine worker's turn",
    ),
    "D/machines/workers/{name-hash}.json, {turn}.md": FileFamily(
        "D/machines/workers/{name-hash}.json, {turn}.md",
        "Machines",
        "machine_workers",
        "Records and collected answers of machine workers",
    ),
    "~/.dot_bridge/machine/{pc}-{name}/ on the machine": FileFamily(
        "~/.dot_bridge/machine/{pc}-{name}/ on the machine",
        "Machines",
        "machine_agent",
        "Client and tunnel files. bin/install.lock protects .installing and the switch from .next to current. Workers have submission.lock and per-turn stop.json receipts. tools/ holds the commands of a lead, disk the id of this disk. A worker has worker.json (name, starter), a turn refusal.json (typed refusal of the gateway), and a lead crew.json (what it started).",
    ),
    "D/fleet/{name}/state.json": FileFamily(
        "D/fleet/{name}/state.json", "Fleet", "fleet", "Private session, activity and watchdog state"
    ),
    "D/fleet/{name}/*.lock": FileFamily("D/fleet/{name}/*.lock", "Fleet", "fleet", "Submission and supervisor leases"),
    "OUT/progress-NAME.md": FileFamily("OUT/progress-NAME.md", "Fleet", "fleet", "Worker checkpoints under --out"),
    "OUT/.last-NAME.md.*.tmp": FileFamily(
        "OUT/.last-NAME.md.*.tmp", "Fleet", "fleet", "Staged report for one Codex attempt"
    ),
    "OUT/last-NAME.md": FileFamily("OUT/last-NAME.md", "Fleet", "fleet", "Latest Codex report under --out"),
    "D/fleet/{name}/stop": FileFamily("D/fleet/{name}/stop", "Fleet", "fleet", "Supervisor stop request"),
    "D/hedge-cleanup/*.json": FileFamily(
        "D/hedge-cleanup/*.json", "Workers and cloud", "hedge", "Private archive receipts"
    ),
    "D/dot-pools.json": FileFamily("D/dot-pools.json", "Gateway", "profiles", "Optional pool membership and consent"),
    "D/pools/*/affinity.sqlite3*": FileFamily(
        "D/pools/*/affinity.sqlite3*",
        "Gateway",
        "affinity",
        "Private routing state and journals. Codex routes use the codex subdirectory.",
    ),
    "D/pools/*/*.wait": FileFamily(
        "D/pools/*/*.wait", "Gateway", "replay", "Since when an equal request waits for the one that owns its key"
    ),
    "D/pools/*/*.lock": FileFamily("D/pools/*/*.lock", "Gateway", "pool", "Conversation, retry and probe locks"),
    "D/claude-profiles/{root-hash}.json": FileFamily(
        "D/claude-profiles/{root-hash}.json", "Setup and client", "hosts", "Claude Code user config directory"
    ),
    "D/workers/registry.json": FileFamily(
        "D/workers/registry.json", "Workers and cloud", "worker_plane", "Worker registry"
    ),
    "D/workers/registry.json.bak": FileFamily(
        "D/workers/registry.json.bak",
        "Workers and cloud",
        "worker_plane",
        "Last good copy. Check this if the primary is missing or damaged.",
    ),
    "D/workers/registry.corrupt-{stamp}.json": FileFamily(
        "D/workers/registry.corrupt-{stamp}.json", "Workers and cloud", "worker_plane", "Quarantine"
    ),
    "D/workers/registry.lock": FileFamily(
        "D/workers/registry.lock", "Workers and cloud", "worker_plane", "Serialization"
    ),
    "D/workers/{owner}.owner": FileFamily("D/workers/{owner}.owner", "Workers and cloud", "worker_plane", "Pool lease"),
    "D/workers/sources.json": FileFamily(
        "D/workers/sources.json", "Workers and cloud", "worker_plane", "Source discovery"
    ),
    "D/workers/strategies.json": FileFamily(
        "D/workers/strategies.json", "Workers and cloud", "worker_plane", "Strategy results"
    ),
    "D/network-health.json": FileFamily(
        "D/network-health.json", "Gateway", "network_health", "Latest credential-free TCP/TLS sample"
    ),
    "D/logs/bridge.log.lock": FileFamily("D/logs/bridge.log.lock", "Diagnostics", "rpc_log", "Log rotation lock"),
    "D/logs/bridge.log": FileFamily("D/logs/bridge.log", "Diagnostics", "rpc_log", "Rotating diagnostic log"),
    "D/workers/drift.json": FileFamily(
        "D/workers/drift.json", "Workers and cloud", "worker_plane", "Protocol drift counts"
    ),
    "D/workers/seed.lock": FileFamily("D/workers/seed.lock", "Workers and cloud", "worker_plane", "Fork seed"),
    "D/workers/fork-slot-{index}.lock": FileFamily(
        "D/workers/fork-slot-{index}.lock", "Workers and cloud", "worker_plane", "Fork capacity"
    ),
    "~/.dot_bridge/compute/{account}/fork-{hash}.lock": FileFamily(
        "~/.dot_bridge/compute/{account}/fork-{hash}.lock",
        "Workers and cloud",
        "worker_plane",
        "Per-source lock shared by the bridge host's OS user across profiles for this workspace",
    ),
    "D/workers/{hash}.acquire.lock": FileFamily(
        "D/workers/{hash}.acquire.lock", "Workers and cloud", "worker_plane", "Binding acquisition"
    ),
    "D/workers/managed-owner.json": FileFamily(
        "D/workers/managed-owner.json",
        "Workers and cloud",
        "worker_plane",
        "Account, host, worker, owner and process identity for fork recovery",
    ),
    "D/workers/managed.lock": FileFamily(
        "D/workers/managed.lock", "Workers and cloud", "worker_plane", "Serialize managed allocation and cleanup"
    ),
    "~/.dot_bridge/compute/{account}/{slot}/managed-container.json[.mutex]": FileFamily(
        "~/.dot_bridge/compute/{account}/{slot}/managed-container.json[.mutex]",
        "Workers and cloud",
        "container_lock",
        "Per-account fork and per-configuration draft slots and mutexes",
    ),
    "~/.dot_bridge/compute/{account}/{slot}/cloud-cooldown.json": FileFamily(
        "~/.dot_bridge/compute/{account}/{slot}/cloud-cooldown.json",
        "Workers and cloud",
        "container_lock",
        "Per-account fork and per-configuration draft slots, mutexes and cooldowns",
    ),
    "~/.dot_bridge/compute/{account}/start-{hash}.lock": FileFamily(
        "~/.dot_bridge/compute/{account}/start-{hash}.lock",
        "Workers and cloud",
        "compute_configurations",
        "Reserve a configuration by name from publication through the first start",
    ),
    "~/.dot_bridge/compute/{account}/service-contract.json[.lock]": FileFamily(
        "~/.dot_bridge/compute/{account}/service-contract.json[.lock]",
        "Workers and cloud",
        "service_drift",
        "Read-only probe budget, pending observations and confirmed renewal contract changes",
    ),
    "~/.dot_bridge/compute/{account}/draft.lock": FileFamily(
        "~/.dot_bridge/compute/{account}/draft.lock",
        "Workers and cloud",
        "container_lock",
        "Owned draft selection lock",
    ),
    "~/.dot_bridge/compute/{account}/made-configurations/{hash}": FileFamily(
        "~/.dot_bridge/compute/{account}/made-configurations/{hash}",
        "Workers and cloud",
        "cloud_worker_env",
        "Record that this computer made a configuration. Only such a one is updated or deleted",
    ),
    "~/.dot-bridge-proxy.sh": FileFamily(
        "~/.dot-bridge-proxy.sh", "Workers and cloud", "env_access", "Guest shell proxy setup"
    ),
    "D/managed-container.json[.mutex]": FileFamily(
        "D/managed-container.json[.mutex]", "Workers and cloud", "container_lock", "Slot and mutex"
    ),
    "D/cloud-cooldown.json": FileFamily(
        "D/cloud-cooldown.json", "Workers and cloud", "container_lock", "Wait estimate"
    ),
    "D/cloud_worker_env.json": FileFamily(
        "D/cloud_worker_env.json", "Workers and cloud", "cloud_worker_env", "Saved selection"
    ),
    "D/cloud-readiness.json": FileFamily(
        "D/cloud-readiness.json",
        "Workers and cloud",
        "capability_cache",
        "Configuration readiness and publications. D/cloud-readiness.json.lock protects updates.",
    ),
    "D/cloud-snapshot.{sha16}.pending": FileFamily(
        "D/cloud-snapshot.{sha16}.pending",
        "Workers and cloud",
        "cloud_worker_env",
        "Build marker of a compute or numbered configuration (one per name; recovered by the timer and env gc)",
    ),
    "D/cloud-snapshot.pending": FileFamily(
        "D/cloud-snapshot.pending", "Workers and cloud", "cloud_worker_env", "Build marker"
    ),
    "D/cloud-snapshot.{sha16}.lock": FileFamily(
        "D/cloud-snapshot.{sha16}.lock",
        "Workers and cloud",
        "cloud_worker_env",
        "Publication lock of a named compute configuration. A .work note identifies its holder.",
    ),
    "D/cloud-config.lock": FileFamily(
        "D/cloud-config.lock", "Workers and cloud", "cloud_worker_env", "Publication lock"
    ),
    "D/{lock}.queue/{register.lock|number.ticket}": FileFamily(
        "D/{lock}.queue/{register.lock|number.ticket}",
        "Workers and cloud",
        "compute_repeat",
        "The line of those who wait for a publication lock. Each waiter keeps its ticket locked",
    ),
    "D/cloud-config.work": FileFamily(
        "D/cloud-config.work", "Workers and cloud", "compute_record", "Which process builds an image now"
    ),
    "D/env/audit.jsonl": FileFamily("D/env/audit.jsonl", "Workers and cloud", "env_access", "Direct access ledger"),
    "D/env/env-{handle}.owner": FileFamily(
        "D/env/env-{handle}.owner", "Workers and cloud", "env_access", "Local stdio lease ownership lock"
    ),
    "D/env/env-{handle}.lock": FileFamily(
        "D/env/env-{handle}.lock", "Workers and cloud", "env_access", "Standalone startup and cleanup mutex"
    ),
    "D/env/env-{handle}.stop": FileFamily(
        "D/env/env-{handle}.stop", "Workers and cloud", "env_access", "A stop that met another operation of the lease"
    ),
    "D/env/env-{handle}.look": FileFamily(
        "D/env/env-{handle}.look",
        "Workers and cloud",
        "compute_maintenance",
        "A connection that broke: the timer looks now",
    ),
    "D/env/env-{handle}.work": FileFamily(
        "D/env/env-{handle}.work", "Workers and cloud", "compute_record", "What the holder of a lease mutex does now"
    ),
    "D/env/env-{handle}.{state|rendezvous|tunnel0-7}.lock": FileFamily(
        "D/env/env-{handle}.{state|rendezvous|tunnel0-7}.lock",
        "Workers and cloud",
        "env_access",
        "Short lease mutexes for logins",
    ),
    "D/env/env-{handle}.{first|cut}.lock": FileFamily(
        "D/env/env-{handle}.{first|cut}.lock",
        "Workers and cloud",
        "compute_record",
        "Held by a command of the user while it waits for the lease timer. cut also ends a copy of the outputs",
    ),
    "D/env/attachment.json": FileFamily(
        "D/env/attachment.json", "Workers and cloud", "env_access", "Short-lived inventory verification digests"
    ),
    "D/env/leases.json": FileFamily(
        "D/env/leases.json",
        "Workers and cloud",
        "env_access",
        "Private handles, lifecycle, assignments and cleanup confirmations. D/env/released/{handle} holds a release receipt.",
    ),
    "D/env/compute-timer.restart": FileFamily(
        "D/env/compute-timer.restart",
        "Workers and cloud",
        "compute_maintenance",
        "Restart request addressed to one timer incarnation and its affected generations.",
    ),
    "D/env/fault-{transitions|delivery}.lock": FileFamily(
        "D/env/fault-{transitions|delivery}.lock",
        "Workers and cloud",
        "compute_notify",
        "Serialize fault observations and delivery across timer restarts.",
    ),
    "D/env/fault-transitions.json": FileFamily(
        "D/env/fault-transitions.json",
        "Workers and cloud",
        "compute_notify",
        "Faults announced by this profile's timer.",
    ),
    "D/env/fault-scan-error.json": FileFamily(
        "D/env/fault-scan-error.json", "Workers and cloud", "compute_notify", "Failure of the latest notification scan."
    ),
    "D/env/fault-program-error.json": FileFamily(
        "D/env/fault-program-error.json",
        "Workers and cloud",
        "compute_notify",
        "Last notification program failure or timeout.",
    ),
    "D/env/history/{digest}.json": FileFamily(
        "D/env/history/{digest}.json",
        "Sessions and reporting",
        "compute_history",
        "Private lease names, notes, assignments, resource observations and end reasons. Up to 5,000 rows.",
    ),
    "D/env/managed-usage/{digest}.json": FileFamily(
        "D/env/managed-usage/{digest}.json",
        "Sessions and reporting",
        "managed_usage",
        "Completed standalone managed lease intervals, keyed by a digest.",
    ),
    "D/env/leases.json.lock": FileFamily(
        "D/env/leases.json.lock", "Workers and cloud", "env_access", "Lease lock before container lock"
    ),
    "D/env/audit.lock": FileFamily("D/env/audit.lock", "Workers and cloud", "env_access", "Audit lock"),
    "D/env/{handle}.renewal-warning": FileFamily(
        "D/env/{handle}.renewal-warning",
        "Workers and cloud",
        "lease_space",
        "Empty. The PC had no space to record a renewal, and commands warn until the next one is stored.",
    ),
    "D/env/{handle}.{renewal|ended}.lock": FileFamily(
        "D/env/{handle}.{renewal|ended}.lock",
        "Workers and cloud",
        "compute_revive",
        "A renewal that is being sent, and one look at an ended machine at a time.",
    ),
    "D/env/ended/{handle}": FileFamily(
        "D/env/ended/{handle}",
        "Workers and cloud",
        "compute_revive",
        "The open looks of the lease timer at a machine that was ended. Removed after the last look.",
    ),
    "D/env/{handle}.replacement-grant.lock": FileFamily(
        "D/env/{handle}.replacement-grant.lock",
        "Workers and cloud",
        "compute_replace_old",
        "Serialize recovery grant decisions between the timer and handover.",
    ),
    "D/env/compute-clone-{digest}.json[.lock]": FileFamily(
        "D/env/compute-clone-{digest}.json[.lock]",
        "Workers and cloud",
        "compute_clone_operation",
        "Candidate handles, release receipts, the selected copy and the next clone step.",
    ),
    "{remote-home}/.cache/dot-bridge-clone/": FileFamily(
        "{remote-home}/.cache/dot-bridge-clone/",
        "Workers and cloud",
        "compute_clone_wire",
        "Private transfer receipts, archive blocks and staging trees. Temporary login keys stay inside their private session folders.",
    ),
    "D/env/compute-replace.json[.lock]": FileFamily(
        "D/env/compute-replace.json[.lock]",
        "Workers and cloud",
        "compute_replace_plan",
        "One explicit replacement batch, its immutable lease handles, current step and verified copy receipts.",
    ),
    "D/env/compute-replace-{digest}.json[.lock]": FileFamily(
        "D/env/compute-replace-{digest}.json[.lock]",
        "Workers and cloud",
        "compute_replace_plan",
        "The named replacement and its operation lock.",
    ),
    "D/env/compute-replace-batch.json[.lock]": FileFamily(
        "D/env/compute-replace-batch.json[.lock]",
        "Workers and cloud",
        "compute_replace_plan",
        "The pinned selection for an unfit batch.",
    ),
    "D/env/compute-replace-members/{id}.json": FileFamily(
        "D/env/compute-replace-members/{id}.json",
        "Workers and cloud",
        "compute_replace_plan",
        "The journal for one source in an unfit batch.",
    ),
    "D/env/compute-replace-claims.lock": FileFamily(
        "D/env/compute-replace-claims.lock",
        "Workers and cloud",
        "compute_replace_plan",
        "Serialize selection of overlapping lease handles before purchase.",
    ),
    "D/env/autostart.{off|lock}": FileFamily(
        "D/env/autostart.{off|lock}",
        "Workers and cloud",
        "compute_autostart",
        "The user turned the start of the lease timer off; one registration at a time",
    ),
    "D/env/last-look.json": FileFamily(
        "D/env/last-look.json",
        "Workers and cloud",
        "compute_maintenance",
        "Last timer pass and pre-gap grants for compute back",
    ),
    "D/env/away-test.json": FileFamily(
        "D/env/away-test.json",
        "Workers and cloud",
        "compute_away",
        "Temporary renewal pause with an automatic end for compute away --test",
    ),
    "D/env/compute-timer.{lock|work}": FileFamily(
        "D/env/compute-timer.{lock|work}",
        "Workers and cloud",
        "compute_maintenance",
        "The one lease timer of a profile; which process it is and which records it reads",
    ),
    "D/env/compute-configuration.lock": FileFamily(
        "D/env/compute-configuration.lock",
        "Workers and cloud",
        "compute_configurations",
        "One added configuration at a time",
    ),
    "D/tunnel/auth.json": FileFamily(
        "D/tunnel/auth.json", "Workers and cloud", "compute_platform", "Access key for tunnels of the platform route"
    ),
    "D/tunnel/program.json": FileFamily(
        "D/tunnel/program.json", "Workers and cloud", "compute_platform", "The client program that was new enough"
    ),
    "D/compute-fleets/{list}.json[.lock]": FileFamily(
        "D/compute-fleets/{list}.json[.lock]",
        "Workers and cloud",
        "compute_fleet",
        "One call of compute up --count: names, options and whom it gave out. The last 20 stay.",
    ),
    "D/podssh/{version-digest}/": FileFamily(
        "D/podssh/{version-digest}/", "Workers and cloud", "podssh_package", "Verified client and installation marker"
    ),
    "D/podssh/missing.warned": FileFamily(
        "D/podssh/missing.warned", "Workers and cloud", "podssh_login", "Suppress repeated missing-client notices"
    ),
    "D/podssh/install.lock": FileFamily(
        "D/podssh/install.lock",
        "Workers and cloud",
        "podssh_package",
        "Serialize installation and mux registry changes",
    ),
    "D/podssh/active.json": FileFamily(
        "D/podssh/active.json", "Workers and cloud", "podssh_pool", "Process identities and lease bindings for cleanup"
    ),
    "D/podssh/purging.json": FileFamily(
        "D/podssh/purging.json", "Workers and cloud", "podssh_pool", "Process moving the profile to its recovery folder"
    ),
    "D/podssh/{generation}/": FileFamily(
        "D/podssh/{generation}/", "Workers and cloud", "podssh_pool", "Private mux state and temporary command results"
    ),
    "D/compute-ssh/connections-off": FileFamily(
        "D/compute-ssh/connections-off", "Workers and cloud", "compute_switch", "Present while connections are off"
    ),
    "D/compute-ssh/names.conf.lock": FileFamily(
        "D/compute-ssh/names.conf.lock", "Workers and cloud", "compute_session", "One writer of names.conf at a time"
    ),
    "D/compute-ssh/names.conf": FileFamily(
        "D/compute-ssh/names.conf", "Workers and cloud", "compute_session", "Lease names for compute ssh-config"
    ),
    "~/dot-bridge-shares/{receiver}/": FileFamily(
        "~/dot-bridge-shares/{receiver}/",
        "Workers and cloud",
        "share_folder",
        "ssh_config, known_hosts, key and README.md for a receiver of compute share",
    ),
    "{remote-home}/.local/state/dot-bridge-shares/": FileFamily(
        "{remote-home}/.local/state/dot-bridge-shares/",
        "Workers and cloud",
        "share_door",
        "On a shared lease: keys, ends and connections of its receivers",
    ),
    "{remote-home}/.local/state/dot-bridge-group/": FileFamily(
        "{remote-home}/.local/state/dot-bridge-group/",
        "Workers and cloud",
        "group_door",
        "Group keys, members, podnet and relay pairing. ssh-files records the original SSH paths and managed include line.",
    ),
    "{remote-home}/.ssh/dot-bridge-group.conf": FileFamily(
        "{remote-home}/.ssh/dot-bridge-group.conf",
        "Workers and cloud",
        "group_door",
        "On a lease in a group: the names of the others for ssh, scp and rsync",
    ),
    "D/compute-ssh/{handle}.dbr/group-pair": FileFamily(
        "D/compute-ssh/{handle}.dbr/group-pair",
        "Workers and cloud",
        "compute_group",
        "What the relay asks of those who connect to this lease of a group",
    ),
    "{remote-home}/.cache/dot-bridge/replace-{id}/*.tar": FileFamily(
        "{remote-home}/.cache/dot-bridge/replace-{id}/*.tar",
        "Workers and cloud",
        "compute_replace_work and replace_left",
        "Workspace transfers use {digest}.tar and {digest}.receipt. A temporary .incoming receipt identifies unfinished extraction by directory and inode. Optional left.tar holds selected files outside the workspace.",
    ),
    "{remote-home}/.cache/dot-bridge/podnet-{sha256}": FileFamily(
        "{remote-home}/.cache/dot-bridge/podnet-{sha256}",
        "Workers and cloud",
        "relay_copy",
        "The relay program for compute copy between two machines. You can delete it, and the next copy downloads it again",
    ),
    "/dev/shm/dot-bridge-copy-{uid}-{unique}/": FileFamily(
        "/dev/shm/dot-bridge-copy-{uid}-{unique}/",
        "Workers and cloud",
        "relay_copy",
        "Pairs and socket of one running copy over the relay. The copy deletes it, also after a kill",
    ),
    "{dest-parent}/.dot-bridge-copy-{hash}/{lock,data}": FileFamily(
        "{dest-parent}/.dot-bridge-copy-{hash}/{lock,data}",
        "Workers and cloud",
        "copy_files",
        "Destination lock and resumable file data for compute copy",
    ),
    "{remote-parent}/.dot_bridge-partial.*": FileFamily(
        "{remote-parent}/.dot_bridge-partial.*", "Workers and cloud", "env_access", "Push/write staging"
    ),
    "/tmp/dot_bridge-pull.*/p.* and /tmp/dot_bridge-read.*/head": FileFamily(
        "/tmp/dot_bridge-pull.*/p.* and /tmp/dot_bridge-read.*/head",
        "Workers and cloud",
        "env_access",
        "Split and bounded read scratch",
    ),
    "{local-parent}/.{dest}.{unique}.dot_bridge-partial": FileFamily(
        "{local-parent}/.{dest}.{unique}.dot_bridge-partial", "Workers and cloud", "env_access", "Pull scratch"
    ),
    "{target-parent}/.workspace-* or .dot-bridge-*": FileFamily(
        "{target-parent}/.workspace-* or .dot-bridge-*",
        "Workers and cloud",
        "workspace result_files",
        "Workspace or result staging",
    ),
    "/workspace/.dot-bridge-inputs": FileFamily(
        "/workspace/.dot-bridge-inputs", "Workers and cloud", "input_files", "Input readiness"
    ),
    "/workspace/NOTES.md": FileFamily(
        "/workspace/NOTES.md", "Workers and cloud", "agents", "Optional continuity notes"
    ),
    "~/.config/dot_bridge/control-relay": FileFamily(
        "~/.config/dot_bridge/control-relay", "Tailnet", "tailnet_worker", "Relay fallback"
    ),
    "--tailscale-credential-file or DOT_BRIDGE_TS_CREDENTIAL_FILE": FileFamily(
        "--tailscale-credential-file or DOT_BRIDGE_TS_CREDENTIAL_FILE",
        "Tailnet",
        "tailnet_worker",
        "Local API token or OAuth file. Also accepts --tailscale-oauth-file or DOT_BRIDGE_TS_OAUTH_FILE.",
    ),
    "D/tailnet/locks/{hash}.lock": FileFamily(
        "D/tailnet/locks/{hash}.lock", "Tailnet", "tailnet_worker", "Membership lock"
    ),
    "D/tailnet/left/{handle}.json": FileFamily(
        "D/tailnet/left/{handle}.json", "Tailnet", "direct_tailnet", "A node that tailnet reap still has to delete"
    ),
    "D/tailnet/known_hosts_{node-sha}": FileFamily(
        "D/tailnet/known_hosts_{node-sha}",
        "Tailnet",
        "tailnet_worker",
        "Host key pin. Node status lives in the worker registry",
    ),
    "W/.dtn/{bridge.sh,environment.sh,ssh-user-bin/id}": FileFamily(
        "W/.dtn/{bridge.sh,environment.sh,ssh-user-bin/id}",
        "Tailnet",
        "session-start.sh tailnet_worker",
        "Rootless node and compatibility helpers",
    ),
    "W/.config/systemd/user/cloud-agent-{id}.service": FileFamily(
        "W/.config/systemd/user/cloud-agent-{id}.service",
        "Tailnet",
        "session-start.sh tailnet_worker",
        "Unit that starts ~/.dtn/bridge.sh, with its link in default.target.wants",
    ),
    "W/.local/share/tailscale/tailscaled.log.conf": FileFamily(
        "W/.local/share/tailscale/tailscaled.log.conf",
        "Tailnet",
        "session-start.sh tailnet_worker",
        "Log identity of the tailscaled in ~/.dtn",
    ),
    "W/.dtn-tailbridge[.part.*]": FileFamily(
        "W/.dtn-tailbridge[.part.*]", "Tailnet", "tailnet_worker, userland.sh", "Verified helper"
    ),
    "W/.dtn-k/{key,install.log,up.log,id-helper}": FileFamily(
        "W/.dtn-k/{key,install.log,up.log,id-helper}", "Tailnet", "tailnet_worker", "Private ephemeral join state"
    ),
    "/tmp/.dtn-id-helper": FileFamily("/tmp/.dtn-id-helper", "Tailnet", "tailnet_worker", "Compatibility staging"),
    "scripts/dot_bridge/cloud_worker/install.sh": FileFamily(
        "scripts/dot_bridge/cloud_worker/install.sh", "Package", "distribution", "Checkout source"
    ),
    "scripts/dot_bridge/cloud_worker/start-skill.md": FileFamily(
        "scripts/dot_bridge/cloud_worker/start-skill.md", "Package", "distribution", "Checkout source"
    ),
    "scripts/dot_bridge/cloud_worker/userland.sh": FileFamily(
        "scripts/dot_bridge/cloud_worker/userland.sh", "Package", "distribution", "Checkout source"
    ),
    "scripts/dot_bridge/cloud_worker/session-start.sh": FileFamily(
        "scripts/dot_bridge/cloud_worker/session-start.sh", "Package", "distribution", "Checkout source"
    ),
    "scripts/dot_bridge/cloud_worker/env.sh": FileFamily(
        "scripts/dot_bridge/cloud_worker/env.sh", "Package", "distribution", "Checkout source"
    ),
    "scripts/dot_bridge/cloud_worker/rootbox": FileFamily(
        "scripts/dot_bridge/cloud_worker/rootbox", "Package", "distribution", "Checkout source"
    ),
    "scripts/dot_bridge/cloud_worker/pins.tsv": FileFamily(
        "scripts/dot_bridge/cloud_worker/pins.tsv", "Package", "distribution", "Checkout source"
    ),
    "scripts/dot_bridge/cloud_worker/AGENTS.md": FileFamily(
        "scripts/dot_bridge/cloud_worker/AGENTS.md", "Package", "distribution", "Checkout source"
    ),
    "scripts/dot_bridge/cloud_worker/skills/cloud-worker-ops/SKILL.md": FileFamily(
        "scripts/dot_bridge/cloud_worker/skills/cloud-worker-ops/SKILL.md", "Package", "distribution", "Checkout source"
    ),
    "/tmp/dot-bridge-cw-{run}.sh": FileFamily(
        "/tmp/dot-bridge-cw-{run}.sh", "Worker installation", "cloud_worker_env", "Bootstrap script"
    ),
    "F/bootstrap.{lock,out,tmp,rc,pid}": FileFamily(
        "F/bootstrap.{lock,out,tmp,rc,pid}",
        "Worker installation",
        "cloud_worker_env",
        "Installer lock, output, temporary and final receipts, legacy process ID",
    ),
    "F/script.sha256": FileFamily("F/script.sha256", "Worker installation", "cloud_worker_env", "Bootstrap stamp"),
    "F/setup.json and /workspace/.dot-bridge-setup.json": FileFamily(
        "F/setup.json and /workspace/.dot-bridge-setup.json",
        "Worker installation",
        "userland.sh",
        "Installed facts and workspace copy",
    ),
    "F/setup.log": FileFamily("F/setup.log", "Worker installation", "userland.sh", "Per-user log"),
    "F/install.log or /var/log/dot-bridge-cloud-worker.log": FileFamily(
        "F/install.log or /var/log/dot-bridge-cloud-worker.log", "Worker installation", "install.sh", "Install log"
    ),
    "J/pins.tsv": FileFamily("J/pins.tsv", "Worker installation", "userland.sh", "Local pin data"),
    "J/installed/{tool}": FileFamily(
        "J/installed/{tool}", "Worker installation", "userland.sh", "Installed version marks"
    ),
    "J/tailbridge.pin": FileFamily("J/tailbridge.pin", "Worker installation", "userland.sh", "Actual pin"),
    "W/.cache/dot-bridge-cloud-worker/{digest}": FileFamily(
        "W/.cache/dot-bridge-cloud-worker/{digest}", "Worker installation", "userland.sh", "Download cache"
    ),
    "W/.local/share/dot-bridge-cloud-worker/env.sh": FileFamily(
        "W/.local/share/dot-bridge-cloud-worker/env.sh", "Worker installation", "userland.sh", "Shell settings"
    ),
    "W/.config/dot-bridge-cloud-worker/env.sh": FileFamily(
        "W/.config/dot-bridge-cloud-worker/env.sh",
        "Worker installation",
        "pre-C8 userland.sh (legacy)",
        "Shell settings in snapshots baked before C8; still sourced by their startup hooks, "
        "never written or deleted by this version",
    ),
    "W/.local/share/dot-bridge-cloud-worker/isolate.sh": FileFamily(
        "W/.local/share/dot-bridge-cloud-worker/isolate.sh",
        "Worker installation",
        "userland.sh",
        "Runs tools with their config, caches and data outside the platform's dot directories",
    ),
    "W/.local/{share,state}/dot-bridge-cloud-worker/compute-manifest.json": FileFamily(
        "W/.local/{share,state}/dot-bridge-cloud-worker/compute-manifest.json",
        "Worker installation",
        "compute-manifest.py",
        "Attested record of the bake and its copy for compute repair",
    ),
    "W/.local/state/dot-bridge-cloud-worker/replaced/{file}": FileFamily(
        "W/.local/state/dot-bridge-cloud-worker/replaced/{file}",
        "Worker installation",
        "compute repair",
        "Changed programs that a repair replaced",
    ),
    "W/.local/state/dot-bridge-cloud-worker/{xdg,leases/HANDLE/xdg}": FileFamily(
        "W/.local/state/dot-bridge-cloud-worker/{xdg,leases/HANDLE/xdg}",
        "Worker installation",
        "userland.sh, compute-manifest.py, compute admission",
        "Isolated tool state for the bake and for each lease's version checks",
    ),
    "W/.profile and W/.bashrc": FileFamily(
        "W/.profile and W/.bashrc", "Worker installation", "userland.sh", "Startup hooks"
    ),
    "W/.local/{bin,opt}/ and W/.cargo/bin": FileFamily(
        "W/.local/{bin,opt}/ and W/.cargo/bin", "Worker installation", "userland.sh", "Installed tools and links"
    ),
    "W/.agents/skills/{cloud-worker-ops,tailbridge}/SKILL.md": FileFamily(
        "W/.agents/skills/{cloud-worker-ops,tailbridge}/SKILL.md",
        "Worker installation",
        "cloud_worker_env userland.sh",
        "Worker skills",
    ),
    "/workspace/AGENTS.md or /workspace/AGENTS.dot-bridge.md": FileFamily(
        "/workspace/AGENTS.md or /workspace/AGENTS.dot-bridge.md",
        "Worker installation",
        "userland.sh",
        "Worker guide without replacing existing instructions",
    ),
    "J/AGENTS.md or J/AGENTS-*.md": FileFamily(
        "J/AGENTS.md or J/AGENTS-*.md",
        "Worker installation",
        "userland.sh",
        "Fallback guide when workspace paths conflict. Check setup.instructions_path",
    ),
    "/etc/apt/{sources.list,sources.list.d/debian.sources,apt.conf.d/90dot-bridge-ca}": FileFamily(
        "/etc/apt/{sources.list,sources.list.d/debian.sources,apt.conf.d/90dot-bridge-ca}",
        "Worker installation",
        "install.sh",
        "Root branch",
    ),
    "/etc/sudoers.d/90-dot-bridge-agent": FileFamily(
        "/etc/sudoers.d/90-dot-bridge-agent", "Worker installation", "install.sh", "Root branch"
    ),
    "/opt/dot-bridge-cloud-worker/{program}": FileFamily(
        "/opt/dot-bridge-cloud-worker/{program}",
        "Worker installation",
        "install.sh",
        "Root branch: the bridge's own programs, linked from the home",
    ),
    "/etc/profile.d/dot-bridge-cloud-worker.sh": FileFamily(
        "/etc/profile.d/dot-bridge-cloud-worker.sh", "Worker installation", "install.sh", "Root branch"
    ),
    "H/.dot_bridge/docs.json": FileFamily(
        "H/.dot_bridge/docs.json", "Install", "documentation", "Installed hashes for skills and instructions"
    ),
    "H/.dot_bridge/docs.pending": FileFamily(
        "H/.dot_bridge/docs.pending", "Install", "documentation", "Interrupted update journal"
    ),
    "H/.dot_bridge/docs.lock": FileFamily(
        "H/.dot_bridge/docs.lock", "Install", "documentation", "Serialize local skill updates"
    ),
    "A/settings.json": FileFamily("A/settings.json", "Setup and client", "claude", "Claude user settings"),
    "{cwd}/.claude/settings.json": FileFamily(
        "{cwd}/.claude/settings.json", "Setup and client", "claude", "Claude project settings"
    ),
    "{cwd}/.claude/settings.local.json": FileFamily(
        "{cwd}/.claude/settings.local.json", "Setup and client", "claude", "Claude local settings"
    ),
    "{settings}.dot-bridge.lock": FileFamily(
        "{settings}.dot-bridge.lock", "Setup and client", "claude", "Serialize writes to one Claude settings file"
    ),
    "D/claude-settings-{digest}.json": FileFamily(
        "D/claude-settings-{digest}.json", "Setup and client", "claude", "Original Claude settings and managed fields"
    ),
    "A/CLAUDE.md": FileFamily("A/CLAUDE.md", "Install", "documentation", "Claude Code instructions"),
    "H/skills/{name}/SKILL.md": FileFamily(
        "H/skills/{name}/SKILL.md", "Install", "documentation", "Client skills in a selected home"
    ),
    "A/skills/{name}/SKILL.md": FileFamily(
        "A/skills/{name}/SKILL.md", "Install", "documentation", "Claude Code skills"
    ),
    "~/.agents/skills/{name}/SKILL.md": FileFamily(
        "~/.agents/skills/{name}/SKILL.md", "Install", "documentation", "Shared user skills"
    ),
    "{data}/skills/{name}/SKILL.md": FileFamily(
        "{data}/skills/{name}/SKILL.md", "Install", "distribution", "Package skill sources"
    ),
    "{data}/cg_profile.ps1": FileFamily("{data}/cg_profile.ps1", "Install", "distribution", "Packaged profile script"),
    "{data}/cloud_worker/": FileFamily("{data}/cloud_worker/", "Install", "distribution", "Worker payload"),
    "{data}/SKILL.md": FileFamily("{data}/SKILL.md", "Install", "distribution", "Packaged delegation skill"),
    "~/.local/share/dot-bridge/tools/codex": FileFamily(
        "~/.local/share/dot-bridge/tools/codex", "Install", "runtime_env", "Private Unix CLI"
    ),
    "%LOCALAPPDATA%/DotBridge/tools/codex.exe": FileFamily(
        "%LOCALAPPDATA%/DotBridge/tools/codex.exe", "Install", "runtime_env", "Private Windows CLI"
    ),
    "%LOCALAPPDATA%/DotBridge/tools/codex.exe.lock": FileFamily(
        "%LOCALAPPDATA%/DotBridge/tools/codex.exe.lock",
        "Install",
        "post_install",
        "Serialize private Windows CLI replacement and removal",
    ),
    "%LOCALAPPDATA%/DotBridge/renewal-start-open": FileFamily(
        "%LOCALAPPDATA%/DotBridge/renewal-start-open",
        "Setup and client",
        "renewal",
        "Last start of a renewal by Windows that brought no process",
    ),
    "{data-home}/dot-bridge/tools/codex.lock": FileFamily(
        "{data-home}/dot-bridge/tools/codex.lock",
        "Install",
        "post_install",
        "Lock the private Unix CLI for replacement or removal. Use XDG_DATA_HOME or ~/.local/share.",
    ),
    "%LOCALAPPDATA%/Claude*/*/claude-code/*/*/claude.exe": FileFamily(
        "%LOCALAPPDATA%/Claude*/*/claude-code/*/*/claude.exe",
        "Setup and client",
        "hosts",
        "Claude desktop app's bundled CLI, read-only; install-mcp runs the newest when `claude` is not on PATH",
    ),
}
FAILURES = {
    "artifacts_not_negotiated": Failure("other", "responses", "Set x-dot-bridge-artifacts to references for Chat."),
    "image_generation_failed": Failure(
        "other", "result_recovery", "Verify inline bytes and file scope. Try a client tool or managed render."
    ),
    "invalid_media": Failure("other", "media", "Check encoding and format or convert the attachment locally."),
    "unsupported_media": Failure("other", "media", "Check encoding and format or convert the attachment locally."),
    "media_busy": Failure("other", "media", "Wait for a free decoder and retry."),
    "media_url_refused": Failure("other", "media", "Use inline data or a file reference."),
    "media_too_large": Failure("other", "media", "Submit smaller attachments."),
    "media_timeout": Failure("other", "media", "Check encoding and format or convert the attachment locally."),
    "media_unavailable": Failure("other", "media", "Check encoding and format or convert the attachment locally."),
    "file_auth_required": Failure("other", "artifacts", "Authenticate before using files."),
    "file_not_found": Failure("other", "artifacts", "Upload the file again in the same scope."),
    "file_purpose": Failure("other", "artifacts", "Use user_data or vision for images."),
    "file_store_full": Failure("other", "artifacts", "Delete unused files or wait for expiry."),
    "invalid_file_upload": Failure("other", "artifacts", "Check multipart fields and file size."),
    "lease_busy": Failure("other", "compute", "Check the reported holder or timer and retry when idle."),
    "clone_disk_changed": Failure("other", "compute", "Check the candidate handles with compute list."),
    "clone_source_changed": Failure("other", "compute", "Stop the writer and repeat the same clone."),
    "clone_inventory_failed": Failure(
        "other", "compute", "Inspect the source inventory with compute clone OLD --dry-run."
    ),
    "clone_staging_conflict": Failure(
        "other", "compute", "Check the reported files and permissions before resuming the clone."
    ),
    "clone_transport_failed": Failure("other", "compute", "Resume the clone to measure the available paths again."),
    "clone_response_unconfirmed": Failure("other", "compute", "Resume the clone to check its disk receipts."),
    "clone_activation_unverified": Failure("other", "compute", "Check the copy report before resuming the clone."),
    "clone_closed": Failure("other", "compute", "Use compute list to inspect the completed operation's leases."),
    "not_in_this_version": Failure("other", "compute", "Follow the numbered steps in the message."),
    "exchange_recovery_unverified": Failure("other", "compute", "Use a guest started with the current kit."),
    "replacement_access_in_use": Failure("other", "compute", "Inspect the existing access with compute status LEASE."),
    "replacement_group_pending": Failure("other", "compute", "Wait for the group timers, then repeat compute replace."),
    "replacement_name_propagating": Failure(
        "other", "compute", "Wait for the tailnet name, then repeat compute replace."
    ),
    "confirmation_required": Failure(
        "other", "compute", "Review replacement exclusions before authorizing the handover with --yes."
    ),
    "replacement_pending": Failure("other", "compute", "Resume the replacement named in the receipt."),
    "replacement_busy": Failure("other", "compute", "Wait for the current replacement to finish."),
    "lease_inspection_active": Failure("other", "compute", "Wait for the open retirement inspection to finish."),
    "replacement_unverified": Failure(
        "other", "compute", "Look on the machine that you replace. The message names the entry and the command."
    ),
    "replacement_disk_changed": Failure("other", "compute", "See both leases in dot_bridge compute list."),
    "replacement_copy_incomplete": Failure("other", "compute", "Repeat the replacement to resume its verified copy."),
    "replacement_conflict": Failure(
        "other", "compute", "Rename the named entry on the machine that you replace, then repeat the command."
    ),
    "setup_unverified": Failure("other", "compute", "Inspect the original setup receipt before resuming."),
    "setup_failed": Failure("other", "compute", "Inspect the candidate with compute job log LEASE setup."),
    "trial_unverified": Failure("other", "compute", "Inspect the recorded trial with compute job list LEASE."),
    "trial_failed": Failure("other", "compute", "Inspect the candidate trial and its required outputs."),
    "lease_writer_active": Failure("other", "compute", "Retry retirement after the local operation finishes."),
    "ssh_command_active": Failure(
        "other", "compute", "Repeat retirement with --yes if the reported SSH command may end."
    ),
    "saved_job_changed": Failure("other", "compute", "Repeat compute down LEASE --save to inventory the newer job."),
    "setup_history_changed": Failure(
        "other", "compute", "Inspect the lease jobs before explicitly running setup again."
    ),
    "setup_history_unknown": Failure(
        "other", "compute", "Inspect the lease jobs before explicitly running setup again."
    ),
    "start_unconfirmed": Failure("other", "compute", "Inspect the recorded jobs with compute job list LEASE."),
    "lease_closing": Failure("other", "compute", "Check the lease with dot_bridge compute status HANDLE."),
    "job_runs": Failure("other", "compute", "Stop the job that runs, or start the new one under another name."),
    "no_such_job": Failure("other", "compute", "Look at the names with compute job list LEASE."),
    "another_run": Failure(
        "other",
        "compute",
        "The original run was removed or replaced. Find the retained names with dot_bridge compute job list LEASE.",
    ),
    "not_started": Failure(
        "other", "compute", "Check the executable, its working directory and free space for the job record."
    ),
    "still_runs": Failure("other", "compute", "Inspect the job with compute job list LEASE after an unconfirmed stop."),
    "no_such_folder": Failure("other", "compute", "Make the folder on the lease, or choose another --dir."),
    "unsafe_folder": Failure(
        "other", "compute", "Use a real job directory owned by the login user. Remove group and other write permission."
    ),
    "invalid_name": Failure(
        "other",
        "compute",
        "Start with an ASCII letter or digit. Use up to 48 ASCII letters, digits, hyphens or underscores. For retained runs, use the name from compute job list.",
    ),
    "invalid_command": Failure("other", "compute", "Put the program and its arguments after --."),
    "job_refused": Failure(
        "other",
        "compute",
        "The machine refused the request without a specific code. Check the recorded jobs with dot_bridge compute job list LEASE.",
    ),
    "job_failed": Failure(
        "other", "compute", "The machine returned an invalid job reply. Run dot_bridge compute status LEASE."
    ),
    "compute_slot_held": Failure(
        "other", "compute_configurations", "Use another configuration or wait for the current holder to finish."
    ),
    "pool_limited": Failure("other", "pool", "Retry after the indicated delay."),
    "pool_unavailable": Failure("other", "pool", "Check member capacity and retry after the indicated delay."),
    "pool_replay_required": Failure(
        "other", "pool", "Send the full history and portable media without previous_response_id."
    ),
    "pool_uncertain": Failure("other", "pool", "Retry the same request. The gateway ends this state by itself."),
    "echo_error": Failure("other", "echo", "Check the selected offline fixture."),
    "admission_denied": Failure("other", "asb", "Verify the selected profile and its permissions."),
    "admission_rejected": Failure("other", "asb", "Inspect the redacted cause and operation status before retrying."),
    "admission_unknown": Failure("other", "asb", "Inspect the redacted cause and operation status before retrying."),
    "batch_aborted": Failure(
        "diagnostic / outcome", "dots_workers", "Inspect the redacted cause and operation status before retrying."
    ),
    "bridge_error": Failure("other", "errors", "Inspect the redacted cause and operation status before retrying."),
    "catalog_busy": Failure(
        "other", "catalog", "Respect any retry delay. Repeat the same request when the model catalog is available."
    ),
    "client_disconnected": Failure("other", "provider_bridge", "Inspect worker status before starting another turn."),
    "cloud_env_offline": Failure(
        "alias of cloud_env_connecting",
        "agent_spec errors",
        "Inspect the redacted cause and operation status before retrying.",
    ),
    "connection_gone": Failure(
        "diagnostic / outcome", "exec_proxy", "Check the session and recover pending results before reconnecting."
    ),
    "conflict": Failure(
        "other", "errors", "The request conflicts with the current state. Check the resource's status."
    ),
    "conversation_conflict": Failure(
        "other",
        "provider_bridge replay",
        "Conversation or delivery evidence conflicts. Check the prior result and replay status before resending.",
    ),
    "delegation_error": Failure("other", "errors", "Inspect the redacted cause and operation status before retrying."),
    "disabled": Failure(
        "diagnostic / outcome", "worker_plane", "Inspect the redacted cause and operation status before retrying."
    ),
    "discovery_failed": Failure(
        "other", "worker_plane", "Inspect the redacted cause and operation status before retrying."
    ),
    "duplicate_job": Failure("other", "mcp_stdio", "Inspect the redacted cause and operation status before retrying."),
    "empty_bearer_token": Failure(
        "other", "http_server", "Inspect the redacted cause and operation status before retrying."
    ),
    "command_outcome_unknown": Failure(
        "other", "compute", "The command may have run. Check lease status and verify the result before repeating it."
    ),
    "command_too_long": Failure(
        "other", "cloud_env compute_admission", "Send long data as a file, for example with dot_bridge env push."
    ),
    "env_bad_response": Failure(
        "other", "cloud_env env_access", "Correct the input or enable the required server feature."
    ),
    "env_command_failed": Failure(
        "other", "env_access", "Inspect the redacted cause and operation status before retrying."
    ),
    "env_integrity": Failure(
        "other", "env_access", "Compare both file hashes. Keep the original until verification passes."
    ),
    "env_target_is_directory": Failure("other", "env_access", "Choose a file destination in the remote folder."),
    "environment": Failure(
        "diagnostic / outcome", "worker_plane", "Inspect the redacted cause and operation status before retrying."
    ),
    "environment_not_found": Failure(
        "other", "cloud_env", "Inspect the redacted cause and operation status before retrying."
    ),
    "environment_not_ready": Failure(
        "other", "env_access mcp_stdio", "The lease cannot run commands yet. Check env status in the owning session."
    ),
    "environment_unverified": Failure(
        "other", "env_access", "Inspect the redacted cause and operation status before retrying."
    ),
    "error": Failure(
        "diagnostic / outcome", "delegate", "Inspect the redacted cause and operation status before retrying."
    ),
    "exec_control_error": Failure(
        "other", "exec_proxy", "Inspect the redacted cause and operation status before retrying."
    ),
    "exec_control_missing_target": Failure(
        "other", "exec_proxy", "Correct the input or enable the required server feature."
    ),
    "exec_control_unknown_method": Failure(
        "other", "exec_proxy", "Inspect the redacted cause and operation status before retrying."
    ),
    "exit_code_missing": Failure(
        "other", "env_access tailnet_worker", "Correct the input or enable the required server feature."
    ),
    "expired": Failure(
        "diagnostic / outcome", "delegate", "Inspect the redacted cause and operation status before retrying."
    ),
    "failed": Failure(
        "diagnostic / outcome", "sessions", "Inspect the redacted cause and operation status before retrying."
    ),
    "forbidden_host": Failure("other", "http_server", "Check the configured host allowlist and request authority."),
    "forbidden_origin": Failure("other", "http_server", "Use an authorized native client for the loopback endpoint."),
    "gateway_share_limit": Failure(
        "other", "gateway_share", "Continue an existing conversation or retry a new one after Retry-After."
    ),
    "gateway_busy": Failure(
        "other",
        "gateway",
        "Run dot_bridge gateway status. If a pool home has no sign-in or listener, repeat its original serve command.",
    ),
    "older_release": Failure(
        "other", "gateway", "Start the newer release, or add --allow-older-release once to go back on purpose."
    ),
    "gateway_record_invalid": Failure("other", "gateway", "Check ownership and the managed record before repair."),
    "gateway_running": Failure(
        "other", "gateway", "Check the lease and active requests before changing gateway settings."
    ),
    "gateway_settings_changed": Failure(
        "other", "gateway", "Compare saved and effective settings before a conditional stop."
    ),
    "gateway_start_failed": Failure(
        "other", "gateway", "Read the managed child log. Verify the configured port is free."
    ),
    "gateway_stop_timeout": Failure(
        "other", "gateway", "Check the managed PID and active requests before another stop."
    ),
    "gateway_unhealthy": Failure(
        "other", "gateway", "The gateway failed verification. Check the selected port, ownership and recent child log."
    ),
    "incomplete": Failure(
        "diagnostic / outcome", "http_server", "Inspect the redacted cause and operation status before retrying."
    ),
    "incomplete_body": Failure(
        "other", "http_server", "Inspect the redacted cause and operation status before retrying."
    ),
    "inherited_history": Failure(
        "diagnostic / outcome", "worker_plane", "Discard the fork. Check the seed source and its inherited turns."
    ),
    "upstream_unavailable": Failure("other", "upstream", "Retry after the circuit cools down. Check doctor."),
    "insufficient_quota": Failure(
        "other", "http_server", "Check pending work and retry only after the indicated delay."
    ),
    "internal_error": Failure("other", "delegate", "Inspect the redacted cause and operation status before retrying."),
    "interrupted": Failure(
        "other",
        "asb env_access agents",
        "Work stopped or the owner exited. Check worker_result for worker progress. "
        "Do not resend while admission remains unknown.",
    ),
    "invalid_argument": Failure("other", "asb", "Correct the input or enable the required server feature."),
    "invalid_bearer_token": Failure(
        "other",
        "http_server",
        "Check the authentication headers. If the gateway rejected the token, ask its operator for your current client token.",
    ),
    "invalid_binding": Failure(
        "other",
        "provider_bridge replay",
        "The binding or turn receipt is invalid. Verify the original result before retrying.",
    ),
    "invalid_compressed_body": Failure(
        "other", "http_server", "Correct the input or enable the required server feature."
    ),
    "invalid_json": Failure("other", "http_server", "Correct the input or enable the required server feature."),
    "invalid_read_only_mode": Failure(
        "other", "exec_recorder", "Correct the input or enable the required server feature."
    ),
    "invalid_request_error": Failure(
        "other", "http_server", "Correct the input or enable the required server feature."
    ),
    "invalid_tool_call": Failure("other", "room_protocol", "Check nonce, names, arguments, schema and batch size."),
    "length_required": Failure("other", "http_server", "Send a Content-Length for the complete JSON request."),
    "local_io": Failure("other", "env_access", "Inspect the redacted cause and operation status before retrying."),
    "lookup_failed": Failure(
        "diagnostic / outcome", "capability_cache", "Inspect the redacted cause and operation status before retrying."
    ),
    "method_not_allowed": Failure("other", "http_server", "Read the Allow header and select a supported HTTP method."),
    "missing_bearer_token": Failure("other", "http_server", "Configure your client to send its gateway token."),
    "missing_host": Failure("other", "http_server", "Correct the input or enable the required server feature."),
    "model_not_found": Failure(
        "other",
        "catalog http_server",
        "The selected route cannot resolve this model. Check the profile catalog and aliases.",
    ),
    "no_aeon_id": Failure(
        "diagnostic / outcome", "worker_plane", "Inspect the redacted cause and operation status before retrying."
    ),
    "no_source": Failure(
        "diagnostic / outcome", "worker_plane", "Check available fork sources and the selected seed policy."
    ),
    "not_found": Failure(
        "diagnostic / outcome",
        "worker_plane errors",
        "The backend has no such resource or route. Run `dot_bridge doctor`.",
    ),
    "not_implemented": Failure(
        "diagnostic / outcome", "worker_plane", "Inspect the redacted cause and operation status before retrying."
    ),
    "payload_too_large": Failure("other", "http_server", "Reduce the encoded and decoded body sizes before retrying."),
    "pc_ambiguous": Failure("other", "cloud_env", "Inspect the redacted cause and operation status before retrying."),
    "pc_root_refused": Failure(
        "other", "cloud_env", "Inspect the redacted cause and operation status before retrying."
    ),
    "pc_root_required": Failure("other", "cloud_env", "Correct the input or enable the required server feature."),
    "gateway_port_in_use": Failure("other", "gateway", "Run dot_bridge gateway status and stop the other instance."),
    "port_in_use": Failure("other", "gateway", "Select an unused loopback port and verify the current owner."),
    "pricing_fetch": Failure("other", "pricing", "Inspect the redacted cause and operation status before retrying."),
    "pricing_invalid": Failure("other", "pricing", "Correct the input or enable the required server feature."),
    "profile_isolation_error": Failure(
        "other", "errors", "Use the selected home or explicitly allow the intended profile."
    ),
    "purged": Failure(
        "diagnostic / outcome", "worker_plane", "Inspect the redacted cause and operation status before retrying."
    ),
    "rate_limit_exceeded": Failure(
        "other", "http_server", "Check pending work and retry only after the indicated delay."
    ),
    "refresh_app_server_exited": Failure(
        "other", "auth", "Inspect the redacted cause and operation status before retrying."
    ),
    "refresh_busy": Failure("other", "auth", "Check pending work and retry only after the indicated delay."),
    "refresh_failed": Failure("other", "auth", "Inspect the redacted cause and operation status before retrying."),
    "refresh_spawn_failed": Failure(
        "other", "auth", "Inspect the redacted cause and operation status before retrying."
    ),
    "refresh_timeout": Failure("other", "auth", "Check pending work and retry only after the indicated delay."),
    "refresh_unavailable": Failure(
        "other", "auth runtime_env", "Inspect the redacted cause and operation status before retrying."
    ),
    "request_timeout": Failure(
        "alias of timeout_error",
        "agent_spec http_server",
        "Check pending work and retry only after the indicated delay.",
    ),
    "room_conflict": Failure("other", "backend", "Wait for the active room turn. Check its outcome before retrying."),
    "room_delivery_rejected": Failure(
        "other", "backend", "Inspect the redacted cause and operation status before retrying."
    ),
    "room_empty_reply": Failure("other", "ws", "Read the final turn state and check whether the message arrived."),
    "room_error": Failure("other", "backend", "Inspect the redacted cause and operation status before retrying."),
    "room_failed": Failure("other", "http_server", "Inspect the redacted cause and operation status before retrying."),
    "room_forbidden": Failure("other", "backend", "Check the selected account and room sharing permissions."),
    "room_not_found": Failure("other", "backend", "Check the Dot identity and room access for this profile."),
    "room_send_uncertain": Failure("other", "backend", "Read recent room messages before sending again."),
    "room_temporarily_unavailable": Failure(
        "other", "backend", "Inspect the redacted cause and operation status before retrying."
    ),
    "room_turn_ended": Failure("other", "ws", "Inspect the redacted cause and operation status before retrying."),
    "room_turn_failed": Failure(
        "other", "delegate, ws", "Inspect the redacted cause and operation status before retrying."
    ),
    "room_turn_interrupted": Failure("other", "ws", "Inspect the redacted cause and operation status before retrying."),
    "room_unavailable": Failure("other", "backend", "Inspect the redacted cause and operation status before retrying."),
    "route_not_found": Failure(
        "other", "http_server", "Check the HTTP method and decoded path against the route table."
    ),
    "seed_turn_failed": Failure(
        "diagnostic / outcome", "worker_plane", "Inspect the redacted cause and operation status before retrying."
    ),
    "server_busy": Failure("other", "http_server", "Check pending work and retry only after the indicated delay."),
    "session_limit": Failure("other", "http_server", "Check pending work and retry only after the indicated delay."),
    "session_not_found": Failure("other", "http_server", "Initialize a fresh MCP session under the same principal."),
    "strategy_failed": Failure(
        "diagnostic / outcome", "worker_plane", "Check pending work and retry only after the indicated delay."
    ),
    "stream_lost": Failure("other", "asb", "Inspect the existing turn before starting another request."),
    "submission_error": Failure(
        "other", "async_cli", "Inspect the redacted cause and operation status before retrying."
    ),
    "tailnet_credential_auth_key": Failure(
        "other",
        "tailnet_worker",
        "A join key cannot list or delete devices. Use an API token or OAuth client. Run dot_bridge tailnet setup.",
    ),
    "thread_prefix_ambiguous": Failure("other", "exec_store", "Select the complete thread ID from the current roster."),
    "timeout": Failure(
        "alias of timeout_error",
        "agent_spec delegate sessions ws",
        "Check pending work and retry only after the indicated delay.",
    ),
    "tool_refusal_failed": Failure("other", "asb", "Inspect the redacted cause and operation status before retrying."),
    "tool_timeout": Failure("other", "asb", "Check pending work and retry only after the indicated delay."),
    "turn_failed": Failure("other", "asb", "Inspect the redacted cause and operation status before retrying."),
    "turn_finished": Failure(
        "other", "asb provider_bridge", "Inspect the redacted cause and operation status before retrying."
    ),
    "turn_stalled": Failure(
        "other",
        "asb",
        "Three checks could not confirm the turn. Check the original result before retrying the same request.",
    ),
    "unconfirmed": Failure(
        "diagnostic / outcome", "worker_plane", "Inspect the redacted cause and operation status before retrying."
    ),
    "unexpected": Failure(
        "diagnostic / outcome", "contract", "Inspect the redacted cause and operation status before retrying."
    ),
    "unexpected_error": Failure("other", "cli", "Inspect the redacted cause and operation status before retrying."),
    "unknown": Failure(
        "diagnostic / outcome", "log_review", "Inspect the redacted cause and operation status before retrying."
    ),
    "unknown_tool_call": Failure("other", "asb", "Inspect the redacted cause and operation status before retrying."),
    "unknown_turn_status": Failure("other", "asb", "Inspect the redacted cause and operation status before retrying."),
    "unsupported": Failure(
        "diagnostic / outcome", "worker_plane", "Correct the input or enable the required server feature."
    ),
    "unsupported_content_encoding": Failure(
        "other", "http_server", "Correct the input or enable the required server feature."
    ),
    "unsupported_server_request": Failure("other", "asb", "Correct the input or enable the required server feature."),
    "unsupported_transfer_encoding": Failure(
        "other", "http_server", "Correct the input or enable the required server feature."
    ),
    "wait_deadline": Failure("other", "async_cli", "Inspect the redacted cause and operation status before retrying."),
    "workspace_missing": Failure("other", "mcp_stdio", "Correct the input or enable the required server feature."),
    "workspace_offline": Failure(
        "other",
        "mcp_stdio",
        "Call dot_cloud_computer_action(action='wake'). Wait until dot_cloud_computer_status reports connected. "
        "Retry the original call.",
    ),
}
RPC_ERRORS = {
    -32000: "Server busy, application failure or policy refusal",
    -32700: "Parse error",
    -32600: "Invalid request",
    -32601: "Method missing",
    -32602: "Invalid parameters",
    -32603: "Internal error",
    -32800: "Request cancelled",
}

# Renderers can supply a clean view without mutating the parent or child environment.
inputs: ContextVar[dict[str, str] | None] = ContextVar("bridge_inputs", default=None)


def _checked(name):
    if name not in ENVIRONMENT and name.upper() not in ENVIRONMENT:
        raise KeyError(f"Unregistered environment input {name}")
    return name


class ProcessInputs:
    def set(self, name, value):
        env = inputs.get()
        (os.environ if env is None else env)[_checked(name)] = value

    def get(self, name, default=None):
        env = inputs.get()
        return (os.environ if env is None else env).get(_checked(name), default)

    def __getitem__(self, name):
        env = inputs.get()
        return (os.environ if env is None else env)[_checked(name)]

    def __contains__(self, name):
        env = inputs.get()
        return _checked(name) in (os.environ if env is None else env)

    def pop(self, name, default=None):
        env = inputs.get()
        return (os.environ if env is None else env).pop(_checked(name), default)

    def copy(self):
        """Opaque inheritance. Child launchers filter this map before forwarding it."""
        env = inputs.get()
        return (os.environ if env is None else env).copy()

    def items(self):
        return self.copy().items()


process = ProcessInputs()


def registered_path(home, key: str, **parts):
    scope, relative = FILES[key].location.split("/", 1)
    if scope == "D":
        home = home / ".dot_bridge"
    return home / relative.format(**parts)


def failure_for(code: str) -> Failure:
    return FAILURES.get(code, Failure("external", "upstream", "Check the redacted provider message."))
