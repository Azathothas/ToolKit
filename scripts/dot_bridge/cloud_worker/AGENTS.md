# AGENTS.md: dot-bridge cloud worker

This machine is a Codex Cloud container. The "dot-bridge cloud worker" environment configuration set it up.
A dot_bridge client on the operator's PC forked you onto it. That client sends your tasks and reads
your replies. It cannot see this machine: report the commands you ran and their results.

## The machine

- Debian 13, user `agent` (uid 1000), home `$HOME`, working directory `/workspace`.
- The setup facts are in `/workspace/.dot-bridge-setup.json`: whether the setup had root, whether
  sudo works, the tool versions and the failed steps. `cw-session-start --status` prints a summary.
- Root: with `sudo: passwordless` in that summary, use `sudo`. Without it, use `rootbox` (below).
  Never try to get root another way.
- Network: all egress goes through an HTTPS proxy that inspects TLS. UDP is blocked. Only
  WebSocket upgrades pass. Package registries (apt over https, PyPI, npm, crates.io, Go modules,
  GitHub releases) work, slowly.
- The command runner ends each command's session 1-2 minutes after the command returns. A process
  that must outlive a command needs `setsid` (`setsid -f CMD > LOG 2>&1 < /dev/null`).
- Bridge limit: one container fork per workspace for the bridge host's OS user. Each owned configuration has a separate draft slot.
  A batch releases each container after its assignment. An idle worker can yield its container to queued work.
  Save requested outputs before release. Local files disappear with the container.

## Tools

Check the setup report for installed versions and failed steps. The base image can lack tools such as Node.
The worker installer adds Go, Rust, cmake, ninja, jq, yq, ripgrep, fd, shellcheck and soar.
Your own installs go to
`~/.local`: `uv tool install`, `npm install -g` (prefix `~/.local`), `soar install`, or a release
binary in `~/.local/bin` after you check its SHA-256.

Run `. ~/.local/share/dot-bridge-cloud-worker/env.sh`
in a shell that does not find a tool. Snapshots baked before C8 also keep the older copy at
`~/.config/dot-bridge-cloud-worker/env.sh`, which their startup hooks still read. Leave it in place.

## rootbox

`rootbox [COMMAND...]` runs a throwaway Debian container (pinned digest) from the rootless Docker
daemon, uid 0 inside, with `/workspace` mounted. Use it for `apt-get`, for builds that want root, or
for a clean Debian. It is not root on this machine: the box cannot change this machine's system
files. Files it writes in `/workspace` can show another owner here; fix that from inside with
`rootbox chown -R 1000:1000 PATH`.

Each call starts fresh. Run the install and tool together.
Use `rootbox sh -ec 'apt-get update && apt-get install -y jq && jq --version > /workspace/jq-version.txt'`.
Read `/workspace/jq-version.txt` from the guest. Check `docker system df` before large builds.

## Tailnet

Setup leaves the rootless Tailscale node at `~/.dtn` logged out.

The operator's bridge handles join and cleanup. Keep API access tokens and OAuth credentials off the worker.
Never request a key. Never log in. Never change the tailnet policy. Read the `cloud-worker-ops` skill before you touch the node.

## Skills

`cloud-worker-ops` (this machine: facts, limits, tailnet status and health, proxies, rootbox,
installs, cleanup) and `tailbridge` (the tailbridge manual, from the pinned copy).
