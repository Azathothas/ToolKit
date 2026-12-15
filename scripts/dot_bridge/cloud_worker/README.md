# cloud_worker: the "dot-bridge cloud worker" environment

The sources of a private Codex Cloud environment configuration. Managed-container dot_bridge workers fork
onto it instead of the Orbit base configuration `asenvcfg_base`, which has no setup.
`src/dot_bridge/cloud_worker_env.py` renders these files into the configuration and keeps the configuration in
step with them. `dot_bridge cloudenv show` is the command.

## What the configuration holds

| Field | Value |
| --- | --- |
| name | `dot-bridge cloud worker` |
| provider, share | `ENVIRONMENT_PROVIDER_CAAS`, `ENVIRONMENT_SHARE_SETTINGS_PRIVATE` |
| cwd | `/workspace` |
| network | unrestricted (the platform's egress proxy still applies) |
| install_script | `install.sh`, rendered with every payload file embedded (below) |
| start_skill | `start-skill.md` |
| secrets, runtime requirements, repositories, portals | none |

⛔ The configuration holds no secret: no environment secret, no key, no OAuth value. The tailnet node is
installed logged out. The bridge on the operator's PC mints a single-use key and joins the node after
the worker exists (`tailnet_worker.py`). The install fetches nothing from a private source.

## Files

| File | Role |
| --- | --- |
| `install.sh` | The install script. Root half: apt packages over https, passwordless sudo for `agent` (checked with `visudo`), `/etc/profile.d`, tool links in `/usr/local/bin`. Then it runs `userland.sh` as `agent`. As `agent`, the userland half only. It exits 0 unless the payload is damaged. |
| `userland.sh` | Per-user setup under `$HOME`: static tools, Go, Rust, the tailbridge node, the skills, the shell environment, git defaults, `/workspace/AGENTS.md`, and the facts file `/workspace/.dot-bridge-setup.json`. |
| `pins.tsv` | Each download has a version and a `PINNED_SHA256=` digest in field four. The installer verifies each download before use. |
| `session-start.sh` | `cw-session-start`: starts the tailnet daemon in a new session when it is down and prints a status summary. Never logs in. |
| `rootbox` | A throwaway Debian container (pinned digest) from the rootless Docker daemon, uid 0 inside, `/workspace` mounted. Not host root. |
| `env.sh` | The shell environment: PATH for `~/.local/bin`, Go and Cargo, `GOPATH`, an npm prefix in `~/.local`, interactive aliases. |
| `AGENTS.md` | Written to `/workspace/AGENTS.md`: use `AGENTS.dot-bridge.md` if the workspace already has user instructions. |
| [cloud-worker-ops](skills/cloud-worker-ops/SKILL.md) | The skill for operating this machine and its tailnet node. |
| `start-skill.md` | The configuration's start skill. |

The rendering embeds each payload file as one `cw_file NAME MODE SHA256 BASE64` line. The script
decodes it and checks the SHA-256 before it continues. The rootless SSH groups helper comes from
`tailnet_worker.ID_HELPER`, so the bridge and the install share one copy.

## The tailnet node

`userland.sh` installs tailbridge exactly where the bridge's join expects it: the controller at
`~/.dtn-tailbridge`, the node at `~/.dtn`:

```sh
cloud install --ephemeral --persistence none --no-login --prefix ~/.dtn --hostname dot-cw \
  --tags tag:dot-cloud-workers \
  --socks5-listen 127.0.0.1:1055 --http-proxy-listen 127.0.0.1:1056 --derp-ws-stock
```

The default uses stock Tailscale control and DERP. Set `DOT_BRIDGE_TS_CONTROL_RELAY` to an HTTPS URL
for a custom control relay during setup. The bridge also accepts a per-user relay at join time.

The pin is `PodUtils/pods` `b91b501`, the head of PRs #14 and #15 (sealed-runner supervision under
`setsid`, the rootless SSH groups helper, `--derp-ws-stock`, `cloud --auth-key-file`). ⚠ Those PRs
are not merged. When that copy cannot be fetched, the install uses main `c8deb01` and adds the
bridge's own workarounds: `TS_DEBUG_DERP_WS_CLIENT=true` in `environment.sh` and the `id` helper in
`ssh-user-bin`.

`tailnet_worker.py` pins the same `b91b501` row, so its join keeps the preinstalled copy. When that
copy cannot be fetched or verified it falls back to `c8deb01` (the `tailbridge-fallback` row), adds
its workarounds and reports `tailbridge_pin: fallback`.

The bridge selects the configuration with `resolve` and records it in `environment_config`.
The preamble gives the worker the start skill and the skill paths.
After the first turn, the bridge runs `bootstrap` and `cw-session-start`.

A snapshot does not keep a process. The start skill and the bridge's join start the daemon in a new
session. An ephemeral node forgets its identity on a restart, so it needs a new join.

## Skills

The cloud agent's harness reads skills from `~/.agents/skills` and `~/.codex/skills`
(`EnvironmentService/ListSkills`, see `TOOL-57`). It does not read `/workspace/.agents/skills` when
`/workspace` is not a repository. The install writes `tailbridge` (emitted by the pinned
tailbridge: `sh ~/.dtn-tailbridge skill`) and `cloud-worker-ops` to `~/.agents/skills`.
The ToolKit `dot-bridge` skill is not installed: it is for the client side.

## How the install reaches a container

The platform supplies `installScript` and `startSkill` to a fork. The bridge must run the installer.
See `TOOL-57` for the onboarding tests and build times.

1. `cloudenv build` starts an onboarding environment without a thread via `CreateOnboardingDraft`.
   The build uses the account's only container slot.
2. `bootstrap` writes the installer with `WriteFile`, starts it under `setsid` and polls for completion.
   The container runs it as `agent` (uid 1000). Use `rootbox` for packages that need root.
3. The bridge checks the setup report even if the installer exits successfully.
   A failed step, including Go or skills, blocks publication.
   Correct the failure and repeat the original `cloudenv create` or `cloudenv update` command.
   Run `cloudenv verify` and check that `publication_pending` is false.
4. `BeginOnboardingDraftApproval` saves a snapshot as the current version.
   The snapshot includes tools, skills, `/workspace/AGENTS.md` and the setup report.
   Use `cw-session-start` or the bridge's join to start the daemon.

`bootstrap` checks the required steps before it trusts a saved digest and returns `current`.
A fork inherits its source thread's skill list. The bridge supplies `start_skill_text()` in the worker instructions.

## Commands

```sh
dot_bridge cloudenv show                              # local spec, live configuration and selection
dot_bridge cloudenv show --script                     # render locally
dot_bridge cloudenv show --start-skill                # print the start skill locally
dot_bridge cloudenv create                            # once; waits for a ready version, then builds
dot_bridge cloudenv update                            # draft the sources, approve, build the snapshot
dot_bridge cloudenv build                             # rebuild the snapshot of the current version
dot_bridge cloudenv verify                            # live vs sources; exit 1 on drift
dot_bridge cloudenv select NAME                       # also accepts an ID, base or default
dot_bridge cloudenv offline show                      # use create to prepare it for network=false
```

`resolve_worker_env_config(asb, home)` returns `(config_id, cwd, source)`. The order is
`DOT_BRIDGE_CLOUD_ENV_CONFIG`, then `cloudenv select`, then an overridden wire.json
`cloud.managed_environment_config_id`, then the configuration named `dot-bridge cloud worker`.
Selection can fall back to `asenvcfg_base`. Fresh lookup failures or stale setup can block admission.
Check `Resolution.detail` and verify the selected snapshot before launch.

## The offline configuration (network=false)

`agent_spawn environment=managed network=false` forks onto a second private configuration, "dot-bridge cloud
worker (offline)": `network_policy: disabled`, by default no install script, no start skill (with no network there is
nothing to download; the base image has Python, uv, Node, git and gcc). `cloudenv offline create` makes it
once; it is ready at once, no snapshot build needed. `cloud_worker_env.resolve_offline` picks it
(`DOT_BRIDGE_CLOUD_ENV_CONFIG_OFFLINE` overrides the name or id) and accepts it only when it is owned,
ready and has its network disabled; anything else refuses the spawn with `network_isolation_unsupported`.
An override can include its own installer and skills. The bridge never falls back to a networked configuration.

The proxy variables can still appear in the environment. The proxy blocks data, and direct DNS fails.
The worker can still write to `/workspace` with write permission. See `TOOL-57` for the network checks.
