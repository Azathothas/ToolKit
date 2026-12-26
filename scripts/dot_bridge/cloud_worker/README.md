# cloud_worker: the "dot-bridge cloud worker" environment

Managed workers can use this private cloud configuration. The base image has no bridge setup.
`src/dot_bridge/cloud_worker_env.py` renders the sources. Run `dot_bridge configuration show` to inspect the selection.
Check the published snapshot with `dot_bridge configuration verify`.

⛔ Do not correct a word in `install.sh`, `start-skill.md` or an embedded file for its own sake.
These files are the setup. A changed word makes a new setup that no earlier release can use.
`tests/test_setup_recipe.py` refuses the change until `SETUP_CHANGE` names the version and the reason.
Each release can use the setups of all releases before it.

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

⛔ Keep the Tailscale API access token or OAuth client on the operator PC.
The configuration contains no credentials. Setup leaves the node logged out.
For an optional join, the bridge mints a single-use key for the worker.
See [tailnet setup](../README.md#tailnet-opt-in).

## Files

| File | Role |
| --- | --- |
| `install.sh` | The install script. Root half: apt packages over https, passwordless sudo for `agent` (checked with `visudo`), `/etc/profile.d`, the bridge's own programs in `/opt/dot-bridge-cloud-worker` with links from the home, tool links in `/usr/local/bin`. Then it runs `userland.sh` as `agent`. As `agent`, the userland half only. It exits 0 unless the payload is damaged. |
| `userland.sh` | Per-user setup under `$HOME`: static tools, Go, Rust, the tailbridge node, the skills, the shell environment, git defaults, `/workspace/AGENTS.md`, and the facts file `/workspace/.dot-bridge-setup.json`. |
| `pins.tsv` | Each download has a version and a `PINNED_SHA256=` digest in field four. The installer verifies each download before use. |
| `session-start.sh` | `cw-session-start`: starts the tailnet daemon in a new session when it is down and prints a status summary. Never logs in. |
| `rootbox` | A throwaway Debian container (pinned digest) from the rootless Docker daemon, uid 0 inside, `/workspace` mounted. Not host root. |
| `env.sh` | The shell environment: PATH for `~/.local/bin`, Go and Cargo, `GOPATH`, an npm prefix in `~/.local`, interactive aliases. |
| `AGENTS.md` | Setup tries both workspace guide names before using the worker share. Check `setup.instructions_path` for the actual file. |
| [cloud-worker-ops](skills/cloud-worker-ops/SKILL.md) | The skill for operating this machine and its tailnet node. |
| `start-skill.md` | The configuration's start skill. |
| `compute-manifest.py` | Attests a compute lease: the bridge's own programs, `sshd` with its key tools, the CA files and the two `/etc` entries of a bake with root. Nothing else in the home is compared: it belongs to the user, who may also move a directory and leave a link. |
| `compute-repair.py` | Runs on the host for `dot_bridge compute repair HANDLE --apply`. Not part of the installer. |
| `lease-sshd.py`, `lease-sshd.conf` | The lease's SSH daemon on loopback. Its parent process `dbr-reaper` reaps what sessions and detached jobs leave behind. TCP forwards work and listen on loopback. Agent and X11 forwarding are off. |

The rendering embeds each payload file as one `cw_file NAME MODE SHA256 BASE64` line. The script
decodes it and checks the SHA-256 before it continues. The rootless SSH groups helper comes from
`tailnet_worker.ID_HELPER`, so the bridge and the install share one copy.

## Docker and packages in a managed container

The measured base had no GPU. The bridge offers no GPU selector. Device availability on an unprobed guest remains unknown.
For CPU PyTorch in a virtual environment, run `uv pip install torch --index-url https://download.pytorch.org/whl/cpu`.

Check `docker info` inside the container. If the daemon is unavailable, use a user installation or ask the operator for a prepared image.
One base image ran rootless Docker 29.9.2 with Compose v2.40.3.
Its socket linked `/var/run/docker.sock` to `/run/codex-docker/docker.sock`.
Pulls, builds, Compose and guest-local port publishing worked there. Test published ports inside the guest.

The operator PC needs separate access. The test also covered `--memory`, `--cpus`, `--network none`, `--read-only` and `memory.peak`.
CPU quota can differ from visible cores. Do not assume CPU pinning, privileged access or physical host networking.

Check `docker info --format '{{.Driver}}'` for the daemon storage driver.
The guest used an overlay filesystem, but Docker used `vfs`. It copies whole layers.
A 119 MB image consumed 419 MB on a guest with about 30 GB free.

Check image and build cache usage with `docker system df`. Check guest space with `df -h /workspace`.
The provider controls the daemon. The bridge cannot switch its driver or guarantee cache persistence.

Check `command -v rootbox` first. Each call starts a fresh inner container with a shared `/workspace`.
Run the update, install and tool together. Read the output in the guest shell.

```sh
rootbox sh -ec 'apt-get update && apt-get install -y jq && jq --version > /workspace/jq-version.txt'
cat /workspace/jq-version.txt
```

If the base lacks the helper, use rootless Docker with network access and a writable workspace.

```sh
docker run --rm -e http_proxy -e https_proxy -v /workspace:/workspace -w /workspace debian:trixie-slim \
  sh -ec 'apt-get update && apt-get install -y jq && jq --version > /workspace/jq-version.txt'
```

For Playwright, match the image tag to the project's locked Playwright version.
For example, run this in a trusted npm project under `/workspace` with Playwright 1.55.0.

```sh
rootbox --image mcr.microsoft.com/playwright:v1.55.0-noble sh -ec 'npm ci && npx playwright test'
```

`--image` changes only the inner container. `--keep` retains a stopped container. Later calls still start fresh.
Installed packages stay inside the box. Export results from /workspace before stopping the lease.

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
The relay carries only the joining device's own traffic: Tailscale control (registration), DERP and SSH.
The bridge passes it to the worker or guest install.

If registration from a container repeatedly returns
403, the container cannot reach Tailscale control directly and needs the relay. Auth-key minting and revocation,
device listing and deletion run from this PC against the Tailscale API and do not use the relay.
A plan without custom device attributes refuses a key request that sets one with 403; compute then mints
the key without it and finds the guest's device by its fresh hostname.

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

1. `configuration build` starts an onboarding environment without a thread via `CreateOnboardingDraft`.
   The build shares the configuration's draft slot with standalone drafts.
   See the [worker instructions](AGENTS.md#the-machine) for the fork limit.
2. `bootstrap` writes the installer with `WriteFile`, starts it under `setsid` and polls for completion.
   The container runs it as `agent` (uid 1000). Use `rootbox` for packages that need root.
3. The bridge checks the setup report even if the installer exits successfully.
   A failed step, including Go or skills, blocks publication.
   Correct the failure and repeat the original `configuration create` or `configuration update` command.
   Run `configuration verify` and check that `publication_pending` is false.
4. `BeginOnboardingDraftApproval` saves a snapshot as the current version.
   The snapshot includes tools, skills, `/workspace/AGENTS.md` and the setup report.
   Use `cw-session-start` or the bridge's join to start the daemon.

`bootstrap` checks the required steps before it trusts a saved digest and returns `current`.
A fork inherits its source thread's skill list. The bridge supplies `start_skill_text()` in the worker instructions.

A published snapshot can still have a running onboarding environment.
`published_cleanup_pending` means publication succeeded and cleanup still needs confirmation.
Check `cleanup.phase` and `cleanup.observation`. A stale observation cannot prove deletion.

Follow `cleanup.recovery`. Use `dot_bridge env gc` to recheck pending cleanup.
Never discard an approved draft or remove reservation files by hand.
Check `dot_bridge doctor` for blocked profile and account reservations. Age alone cannot release them.

Select by full name or complete scoped ID. Output uses hashes unless you request IDs.
Run `dot_bridge configuration update` to resume interrupted approval with its original request key and operation.
Keep the journal and lease. Run `dot_bridge env status --worker HANDLE` to inspect pending work.

Pending leases cannot execute commands. Only verified deletion retires a provisioned lease.
If an approved draft keeps running, ask cloud support to verify deletion. No expiry time is known.

After deletion, run `dot_bridge env gc`. Updates retain prior receipts. The server controls admission.


Doctor checks approved drafts at 30-second intervals. Explicit garbage collection can check sooner.
Run `dot_bridge env gc` to reconcile a stopping profile reservation. Local inspection alone cannot release it.


## Commands

```sh

dot_bridge configuration show                              # local spec, live configuration and selection
dot_bridge configuration show --script                     # render locally
dot_bridge configuration show --start-skill                # print the start skill locally

dot_bridge configuration create                            # once; waits for a ready version, then builds
dot_bridge configuration update                            # draft the sources, approve, build the snapshot
dot_bridge configuration build                             # rebuild the snapshot of the current version
dot_bridge configuration verify                            # exit 1 if the live configuration is not usable
dot_bridge configuration pool update --dry-run             # the numbered configurations with an older setup
dot_bridge configuration delete NAME                       # for good; asks first
dot_bridge configuration select NAME                       # also accepts an ID, base or default
dot_bridge configuration offline show                      # use create to prepare it for network=false
```

`resolve_worker_env_config(asb, home)` returns `(config_id, cwd, source)`. The order is
`DOT_BRIDGE_CLOUD_ENV_CONFIG`, then `configuration select`, then an overridden wire.json
`cloud.managed_environment_config_id`, then the configuration named `dot-bridge cloud worker`.
Only the implicit default can fall back to `asenvcfg_base`.
An unavailable explicit selection blocks admission. Stale setup or a failed lookup can also block admission.
Check `Resolution.detail` and verify the selected snapshot before launch.

## The offline configuration (network=false)

`worker_spawn environment=managed network=false` uses a separate, private configuration with `network_policy: disabled`.
The bridge creates the default offline configuration on first use. Run `dot_bridge configuration offline create` to prepare it in advance.
The default needs no snapshot build. It has no installer or start skill. Verify available tools on the worker.

`DOT_BRIDGE_CLOUD_ENV_CONFIG_OFFLINE` can select another configuration with its own installer and skills.
The bridge checks identity, ownership, readiness and disabled networking.
A failed isolation check returns `network_isolation_unsupported`. The bridge never falls back to a networked configuration.

The platform can still supply proxy variables. `TOOL-57` records the proxy and DNS refusals.
File transfers use the platform service. Request `allow_writes=true` for workspace writes.
