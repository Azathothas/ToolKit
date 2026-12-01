# PROGRESS.md

The record: the state, the measured baseline, what this session did, what is in
progress, the work order and the open questions. ⛔ **Rewritten every session; it
carries no history**, and the record check refuses a section the model does not
have. [INDEX.md](INDEX.md) lists the entries, [RULES.md](RULES.md) holds the
standing rules and the rulings in force, and history is in git, the entries and
`docs/HISTORY/`.

## State

```text
session started 2026-12-01T08:31:00Z; it ends on HOST-10 and HOST-11, the operator's rulings built
baseline        b743083, gate 24 of 24
head            this commit: host.sh --audit and --mitigations-off, HOST-10 and HOST-11 done, HOST-13 measured
entries         total 281  open 10  blocked 0  done 271
this session    issues 46 and 47, driven on five VPSes for the operator
```

## Baseline

Measured on this host unless a row says read.

| what | value | read from |
| --- | --- | --- |
| the gate | 24 checks, run at once; about 145 s a run on an idle host | `tools/check/main.go`; the last four pushes |
| mutation rows | 2,161 at `2225272` | `tools/repo/mutations.json` |
| CI | 20 jobs, 3 of them required; a `wsl-toolkit` push 752 to 780 s, its 12 shards at most 736 s | `gh run view` on the last five runs |
| the pre-push proof | ShellCheck, the go job and the added rows in containers, one at a time: 183 rows in about 9 minutes, one row in 147 s, none in 104 s. 106 of the 183 rows needed no compile | the last five pushes |
| the acceptance suite | 104 cases quick, 111 full; the full suite 998 s with the installed 9.0.1 on a fresh instance | `acceptance.ps1`; the last run |
| the last release | `wsl-toolkit-v9.0.1`, 22 assets, 19 release jobs green on a second attempt | `gh release view`, `gh run view` |
| this host | Windows 11 Pro 26300, PowerShell 7.6.8, WSL 3.0.3.0, git 2.55.0, Go 1.27.0 | the doctor |

### This host's state

| | what is there, and how to undo it |
| --- | --- |
| the tools | `%USERPROFILE%\bin\wsl-toolkit.exe` 9.0.1, from `selfupdate`, and `text-tool.exe` from the same release, each digest checked against `SHA256SUMS`. No previous copy is kept |
| distributions | `podman-machine-default`, stopped and WSL's default, its engine empty and its disk sparse. `wsl-toolkit-jobs`, the default base, with no grant, no job and no session; its disk sparse, the proof's cache and images removed after the last push. No scratch instance is registered |
| WSL's memory | `.wslconfig` caps the VM at `memory=16GB` and `swap=8GB`, with `autoMemoryReclaim=gradual`. The operator approved the cap after the VM reached 19.5 GB |
| the podman connection | `podman-machine-default`, the rootless one, is the default again |
| the package's copy of the state directory | absent. A Bash shell this desktop app starts recreates it when it runs the tool, `WSL-118` |
| the skills | the three the skills manager installed match `main`, and so does this host's profile copy of `wsl-toolkit` |
| herdr in the default base | one workspace, `work`, in the account's home. The muse-code guide's workspace in the demo grant is closed, and the grant revoked |
| scratch under `.tmp` | `check.exe`, `repo.exe`, `repo-pre-push.exe` and `consumer-wsl-toolkit.exe`, which the gate and the hooks rebuild; the empty `go-tmp`; `bsd67-driver`, kept by `WSL-67` |
| git | `main` alone, and one worktree, this checkout |

## This session

- ⭐ **`scripts/common/host.sh`**: 28 units that turn a Debian or Ubuntu server into an
  agent host. Each checks, applies and reports, and `--check --saved` names drift.
- ⭐ **Driven on five VPSes from four providers**: two moved from Debian 12 to 13 in the
  run, one left a cloud kernel without zswap, one was the hand-built host of issues 46
  and 47, wiped first. Each was applied, rebooted, applied again and checked clean.
- ⭐ **Seven defects found on the way, each fixed in the script**, and listed in
  `HOST-01`'s closing.
- ⚠ **What issues 46 and 47 ask for and this does not build is filed**: `HOST-02` to
  `HOST-08`. Both issues stay open until those close.
- ⭐ **A second SSH route and healthy exit nodes**: OpenSSH on the tailnet between the
  hosts' accounts, Tailscale SSH optional, IPv6 forwarding for the exit node.
- ⭐ **Incus on every host**, `HOST-09`: Docker runs inside a container and inside a VM,
  and an instance reaches the internet but not the tailnet or the host.
- ⭐ **Measured, and filed for a ruling**: mitigations a guest cannot rule out
  (`HOST-10`), auditd's per-syscall cost (`HOST-11`), Incus VM page faults (`HOST-12`),
  and PVM, which booted a VM on two hosts with no nested virtualisation (`HOST-13`).
- ⭐ **The operator's rulings, built**: `--mitigations-off srso,tsa` on both AMD hosts
  (`HOST-10`), and `--audit lean` by default on all five (`HOST-11`). On the Zen 5 host a
  system call went from 768 ns to 62-68 ns.
- ⭐ **A kernel of our own, tried**: 7.3.6 with PVM and #47's settings as Kconfig
  defaults built in about 13 minutes and booted with nothing on its command line
  (`HOST-13`). A cost study and a distribution comparison answered the operator's other
  two questions: only PVM pays for a kernel, and the hosts stay on Debian.
- ⭐ **Throwaway machines tried blind**: four simulated agents each got a machine and did
  real work on it, rated 9, 9, 9 and 7 of 10. Recorded in `HOST-09`'s closing.

## In progress

None. `HOST-01`, `HOST-09`, `HOST-10` and `HOST-11` are closed. The open entries wait on
the order below.

## The work order, set by the operator on 2026-12-01

The operator asked for the machines this session and left the agent environment for a
later one.

1. **The hosts**: `HOST-01`. **Closed:** five hosts provisioned, rebooted and checked.
2. **The agent environment, in a later session**: `HOST-05`, then `HOST-06`, which
   needs its env file, then `HOST-02`.
3. **The data disk**: `HOST-04`.
4. **More package managers**: `HOST-08` decides the seam, then `HOST-03`.
5. **The benchmark**: `HOST-07`.
6. **Throwaway machines**: `HOST-09`. **Closed:** Incus on all five hosts, Docker inside.
7. **The operator's rulings, then the work**: `HOST-10` and `HOST-11`. **Closed:** both
   ruled and built.
8. **A PVM host kernel**: `HOST-13`.
9. **What the measurements left open**: `HOST-12`, then `HOST-14`.

## Open questions for the operator

1. `HOST-08`: should `host.sh` install its tools through `bootstrap.sh`'s table? The
   entry recommends doing it once `HOST-03` needs more than apt.
2. One provider's own firewall drops inbound 8022. Only its control panel can open it;
   until then that host keeps port 22.
3. `HOST-13`: run a PVM host kernel of our own, to get VMs on the three hosts without
   nested virtualisation? It costs about 10 to 15 person-days once and 6 to 10 hours a
   month, and PVM's guest-entry buffer clearing is unconfirmed.
