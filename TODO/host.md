# TODO: host

Entries for [`scripts/common/host.sh`](../scripts/common/host.sh), which converges
a Debian or Ubuntu server into a host that coding agents and a person share.

[`INDEX.md`](INDEX.md) is the list; [`PROGRESS.md`](PROGRESS.md) is the order.

---

## HOST-01. A server is set up by hand

**Source** [issue 46](https://github.com/Azathothas/ToolKit/issues/46) and [issue 47](https://github.com/Azathothas/ToolKit/issues/47)
**Category** host, **Priority** P2, **Effort** L, **Status** done

---

## Problem

A fresh VPS became an agent host through a runbook typed by hand. Issue 46
lists ten defects that runbook met on one host, and issue 47 the memory and
network settings measured there. A second host built from the runbook repeats
every defect that nobody remembers.

## Premise

⚠ Written after the code, and measured against it. The operator asked for five
VPSes from four providers to be provisioned, and `host.sh` was written to do it.

Measured on those five KVM guests: 1 to 4 vCPU, 1 to 16 GB of RAM, 20 to 200 GB
of disk. Three ran Debian 13 and two ran Debian 12. One carried a Debian cloud
kernel. One was the hand-built host of issues 46 and 47, wiped first. Ubuntu was
read, not driven.

## Approach

`scripts/common/host.sh`: POSIX sh, root, apt and systemd. Twenty-seven units
run in a fixed order, each in its own subshell, so a unit that fails is recorded
and the next one still runs. Each checks, applies and reports. `--check` changes
nothing and exits 1 on drift. A full apply that fails nowhere keeps its arguments
in `/var/lib/host/args`, and `--saved` repeats them.

- Access: an account with a locked password and passwordless sudo; sshd key-only
  on a chosen port, with the old port kept open until a second run closes it.
- A second route that does not depend on Tailscale SSH: `--user-keypair`,
  `--peer-keys` and `--ssh-peers` let the fleet's accounts reach each other on
  OpenSSH over the tailnet, and `--tailscale-ssh no` turns Tailscale SSH off.
- Firewall: ufw, with a timer that turns it off again unless confirmed.
- Memory, from issue 47: zswap with zstd before disk swap, `/tmp` on disk,
  swappiness 100, THP `madvise`, earlyoom, `MemoryLow` for login sessions.
- Network, from issue 47: BBR and fq, 16 MB TCP ceilings, forwarding for an exit
  node, IPv6 off where the host has no IPv6 route.
- The rest: DNS over TLS, chrony with NTS and the KVM clock, a persistent journal,
  auditd, vnstat, Docker CE and rootless Podman, Tailscale, unattended upgrades.

⛔ It does not format a disk, install toolchains, or write agent instructions.
`HOST-04` and `HOST-05` carry those.

## Consumers

None. No repository fetches `host.sh`. The operator copies it from a checkout.

## Prove

```bash
sh scripts/common/host.sh --check --saved
```

Run as root on a host that a full apply has provisioned. Passing is exit 0 and
the line `failed: 0  drift: 0`.

---

## Closing

**Closed 2026-12-01T10:10:56Z.** Five hosts were each applied, rebooted, applied
again and checked. Two of them moved from Debian 12 to 13 inside the first
apply. One booted from a cloud kernel into the generic one, since the cloud
kernel has no zswap. The last apply on each host passed every unit, and the
saved check exited 0 on all five.

```text
1v1g-racknerd      run rc=0 failed: 0  drift: 0 | saved-check exit=0
1v1g-colocrossing  run rc=0 failed: 0  drift: 0 | saved-check exit=0
3v4g-colocrossing  run rc=0 failed: 0  drift: 0 | saved-check exit=0
4v16g-readydedis   run rc=0 failed: 0  drift: 0 | saved-check exit=0
2v4g-upcloud       run rc=0 failed: 0  drift: 0 | saved-check exit=0
```

Guards planted on one host, each read from the process:

```text
sysctl drift planted: `--check --only sysctl` exit 1, then 0 after one apply
root's authorized_keys moved away: ssh unit "failed", exit 1, nothing written
--ssh-port 99999: exit 2;  --only nosuch: exit 2
--check --json and --facts: both parse with jq
```

Defects the drive found beyond issue 46's ten. Each is fixed in the script:

1. A Debian cloud kernel has no zswap at all. `--kernel generic` replaces it.
2. A provider drop-in, `resolved.conf.d/ctrl-dns.conf`, added plain servers
   after this script's. The resolver file is now read last and resets each list.
3. A provider wrote netplan and ifupdown for one NIC, so `networking.service`
   failed at every boot. The cleanup unit disables it when networkd owns the NIC.
4. Purging `tasksel` removed `task-ssh-server`, which left `openssh-server`
   marked automatic. Every package the script relies on is now marked manual.
5. The hand-built host's `chrony.conf` lacked `confdir` and `sourcedir`, so no
   drop-in was read. The time unit restores both lines.
6. Two settings were derived from values that move: Docker's cache budget from
   free space, and the dirty limits from MemTotal. Both now use stable inputs.
7. ⚠ One provider's own firewall drops inbound 8022 and outbound 853, 4460 and
   123. No setting on the host can change that, so the host keeps port 22 and
   opportunistic DNS over TLS, and its clock runs from the KVM clock.
8. Tailscale marked three exit nodes as unable to relay. An exit node advertises
   `::/0`, and Tailscale wants IPv6 forwarding on even where IPv6 is off. The
   sysctl unit now always sets it, and keeps router advertisements accepted on
   an interface whose IPv6 route comes from them.
9. Three files were written through `printf | put_file`. The pipe ran
   `put_file` in a subshell, so those changes were never reported. They are
   here-documents now.
10. ufw's `limit` refuses a sixth SSH connection inside 30 s from one address.
    A remote driver that opens many connections has to retry exit 255.

11. ufw's SSH `limit` rule came before the tailnet's allow rule, so agents on the
    tailnet were throttled too. The limit now names the public interface: a burst of
    ten connections over the tailnet all succeeded.
12. A review of six VPS tuning scripts added four more settings:
    - Docker's `default-network-opts`, since `ip` binds only the default bridge's
      published ports and Compose networks still published on 0.0.0.0;
    - `ip-forward-no-drop`, checked by `dockerd --validate` before it is written;
    - `PerSourcePenaltyExemptList` for the tailnet, where sshd supports it;
    - ufw's `IPT_SYSCTL` pinned, plus a read-back of live sysctl values.

Proved after round two: Tailscale SSH turned off on one host, then OpenSSH on
8022 reached it from the operator's PC and from another host as the account;
root was refused, and Tailscale SSH came back when turned on again. Tailscale's
health list was empty on all five hosts.

⚠ Not driven: Ubuntu, a host without the KVM clock, and a run without Tailscale.

## HOST-02. host.sh has no rootless mode

**Source** [issue 46](https://github.com/Azathothas/ToolKit/issues/46), "With and without root"
**Category** host, **Priority** P3, **Effort** M, **Status** open

---

## Problem

`host.sh` exits 2 without root. Issue 46 asks for a rootless run that does the
units an account can do alone and names the rest as skipped.

## Premise

Read, not measured: issue 46's table names the rootless units as layout,
toolchains, the toolchain timer, git, shell and the instructions file. `HOST-05`
owns most of those units.

## Approach

Build the rootless path after `HOST-05`. Then each unit reports root-only as a
skip with that reason instead of the whole run exiting 2.

## Consumers

None.

## Prove

```bash
sh scripts/common/host.sh --check
```

Run as an account without sudo: exit 0 or 1, and every root-only unit reported
as skipped with a reason.

## HOST-03. host.sh converges only apt and systemd hosts

**Source** [issue 46](https://github.com/Azathothas/ToolKit/issues/46), "Across distributions"
**Category** host, **Priority** P3, **Effort** L, **Status** open

---

## Problem

On dnf, zypper, apk, pacman or xbps, or without systemd, `host.sh` exits 2.

## Premise

Read, not measured: issue 46 names `dnf-automatic`, `transactional-update`,
`grubby`, `doas` and OpenRC or runit as the parts that differ.

## Approach

Move the package and service calls behind the two seams that already exist,
`apt_install` and `svc_enable_now`, and add the other managers there. Reuse
`bootstrap.sh`'s detection, as `HOST-08` decides.

⛔ Rolling and minimal distributions get a report of pending updates, not
unattended upgrades.

## Consumers

None.

## Prove

```bash
sh scripts/common/host.sh --check
```

On Fedora and on Alpine as root: exit 0 or 1, never 2.

## HOST-04. A blank second disk stays unformatted

**Source** [issue 46](https://github.com/Azathothas/ToolKit/issues/46), steps 1, 4 and 5
**Category** host, **Priority** P2, **Effort** M, **Status** open

---

## Problem

A host with a second, blank disk keeps everything on its system disk.
`host.sh` uses `/data` when it is already mounted and never creates it.

## Premise

Read in issue 46: the disk was proved blank by `wipefs -n` and zero bytes in its
first 16 MiB, then partitioned, formatted and mounted by UUID with `nofail`.

## Approach

A `disk` unit that takes `--data-disk DEVICE` and refuses any device with a
signature, a partition or a non-zero byte in its first 16 MiB. A `layout` unit
then creates the work, tools, cache and tmp directories on it.

⛔ No flag overrides the blank-disk refusal.

## Consumers

None.

## Prove

```bash
sh scripts/common/host.sh --only disk --data-disk /dev/vdb
```

On a blank disk: exit 0 and `/data` mounted. On a disk with a filesystem: exit 1
and nothing written.

## HOST-05. The agent's own environment is still set up by hand

**Source** [issue 46](https://github.com/Azathothas/ToolKit/issues/46), steps 5, 6, 10, 13 and 14. The operator left it for a later session.
**Category** host, **Priority** P2, **Effort** L, **Status** open

---

## Problem

`host.sh` builds the machine and stops at the account. The environment each
agent runs in is still made by hand: toolchains, their update timer, one env
file for every shell, git settings, the interactive layer and the instructions
file.

## Premise

Read in issue 46. One fact was seen on the five hosts: `/usr/sbin` is not on a
non-root `PATH` on Debian, so `ethtool` was not found as `agent`.

## Approach

Units `toolchains`, `toolchain-timer`, `env`, `git`, `shell`, `agents-md` and
`motd`, run as the account. The env file is sourced before the interactive
guard, so a non-interactive SSH command reads it. `--git-name` and `--git-email`
come from the caller, never from the script.

## Consumers

None.

## Prove

```bash
ssh agent@HOST 'command -v cargo uv node ethtool'
```

Exit 0, with all four found in a non-interactive SSH session.

## HOST-06. A build can starve the agents beside it

**Source** [issue 47](https://github.com/Azathothas/ToolKit/issues/47), "Builds in their own cgroup"
**Category** host, **Priority** P2, **Effort** M, **Status** open

---

## Problem

A build and the agents share one memory pool. Issue 47 measured a 54% lower p95
agent latency when the build ran in its own throttled cgroup.

## Premise

Measured in issue 47, on one 3.8 GB host. `HOST-01` built the other half of
that result: every login session gets `MemoryLow`.

## Approach

Issue 47's `heavy-run` with shims for `cargo`, `make` and `ninja`, in a
directory nothing else manages. It is first on the account's `PATH`, so it waits
on `HOST-05`'s env file.

⛔ A shim is written by renaming a new file over the target, never with `>`
(issue 47, defect 1).

## Consumers

None.

## Prove

```bash
ssh agent@HOST 'cargo --version && systemctl --user list-units --type=scope'
```

Exit 0, and the cargo call ran in a transient scope with `MemoryHigh` set.

## HOST-07. A host cannot measure its own memory settings

**Source** [issue 47](https://github.com/Azathothas/ToolKit/issues/47), "For the script in #46"
**Category** host, **Priority** P3, **Effort** M, **Status** open

---

## Problem

The memory settings rest on numbers measured on one host. Another host has to
trust them, because nothing re-measures them.

## Premise

Read in issue 47: the harness is one build, N simulated agents, and PSI and
vmstat deltas.

## Approach

`--bench` runs the harness, prints the same table as issue 47, and changes
nothing.

## Consumers

None.

## Prove

```bash
sh scripts/common/host.sh --bench
```

Exit 0, and a table with wall time, PSI stall and agent latency.

## HOST-08. host.sh installs through its own helpers, not bootstrap.sh's table

**Source** [issue 46](https://github.com/Azathothas/ToolKit/issues/46), "Reuse, do not copy"
**Category** host, **Priority** P3, **Effort** S, **Status** open

---

## Problem

Issue 46 asked `host.sh` to install through `bootstrap.sh`. It calls apt itself
through a small `apt_install`, so two scripts name packages in two ways.

## Premise

Read in both files. The two do different jobs: `bootstrap.sh` puts tools on
`PATH` for an account, on any of twelve package managers. `host.sh` converges
system state on apt alone, and it marks each package it relies on as manual.

## Approach

Decide before `HOST-03` makes `host.sh` cover more package managers.

## Decision

Recommendation: call `bootstrap.sh --toolset` for the tool names once `HOST-03`
needs more than apt, and keep system packages in `host.sh`. Unruled.

## Consumers

None.

## Prove

```bash
sh scripts/common/host.sh --check --saved
```

Exit 0 on a provisioned host after the change.

## HOST-09. An agent host has no disposable instances

**Source** the operator: every VPS, even a 1 GB one, should serve throwaway test machines, since most providers offer no API and no reset
**Category** host, **Priority** P2, **Effort** M, **Status** done

---

## Problem

A cheap VPS with no provider API cannot be reset. Docker and Podman give a
process tree, not a machine: no systemd, no Docker inside, no kernel of its own.
A test that needs a whole machine has nowhere to run.

## Premise

Measured on the fleet. Debian 13's `incus` 6.0.4 cannot run Docker inside an
instance; the fix is in 6.0.6 and 6.19. Zabbly's Incus 7.7 was installed on two
hosts and driven: a container on a host without `/dev/kvm`, and a VM on a host
with it.

## Approach

An opt-in `incus` unit: `--incus`, `--incus-subnet`, `--incus-pool`,
`--incus-channel`.

- Zabbly's packages, key pinned by fingerprint. `incus` with QEMU where
  `/dev/kvm` exists, `incus-base` elsewhere.
- A btrfs loop pool, so instances can never fill the host's disk. On a host with
  a data disk, `/var/lib/incus` is bound onto it first.
- A NAT bridge whose ACL rejects the tailnet, link-local and metadata, private
  ranges and the host's public address. The firewall unit owns the three ufw
  rules for DHCP, DNS and the route to the internet.
- Profiles `docker` (nesting and syscall interception) and `eph` (isolated id
  map, `/dev/net/tun`, hard memory limit).

⛔ Never `ufw allow in on incusbr0`: it opens every listener on the host.

⚠ Without the ACL an instance reaches the tailnet as the host: Tailscale
accepts any packet leaving on `tailscale0`, and Incus masquerades the bridge.

## Consumers

None.

## Prove

```bash
incus launch images:debian/13 t -p default -p docker && incus exec t -- docker run --rm hello-world
```

Run on a host with `--incus`: exit 0 and "Hello from Docker".

---

## Closing

**Closed 2026-12-01.** Driven on two hosts before the unit was written, then
converged by it on all five.

```text
4v16g-readydedis, incus-base 7.7, no /dev/kvm: container up with network 4.9 s
  Docker CE 29.10.1, runc 1.5.3 inside: hello-world PASS, docker build PASS
  incusd 83 MB RSS idle, lxcfs 3 MB, dnsmasq 5 MB
  from the container: internet open; tailnet peer, 100.100.100.100, host 8022 on
  the bridge and on the public address, 169.254.169.254 all closed; the same with
  the host's dockerd running and FORWARD at DROP
3v4g-colocrossing, incus 7.7 with QEMU, nested KVM: VM up with network 59 s
  (image pull included); Docker inside: hello-world PASS, docker build PASS
```

Then the unit converged all five hosts, and `--check --saved` reported no drift on
any of them. One container from the `eph` and `docker` profiles on each host, from
a cold image:

```text
host               up with network   docker hello-world   incusd RSS
1v1g-racknerd      28.0 s            PASS 46.6 s          69 MiB
1v1g-colocrossing  28.3 s            PASS 58.7 s          70 MiB
3v4g-colocrossing  10.0 s            PASS 26.5 s          113 MiB
4v16g-readydedis    1.6 s            PASS 12.1 s          117 MiB
2v4g-upcloud       40.5 s            PASS 56.8 s          105 MiB
ACL on all five: internet open; tailnet peer, 100.100.100.100, host 8022 on the
bridge and on the public address, 169.254.169.254 closed
```

Found on the way:

1. `incus network acl create` and `incus profile create` read YAML from stdin
   when stdin is not a terminal, so over SSH they wait forever. Every call in
   the unit gets `</dev/null`.
2. Inside a nested-KVM VM, a pipe round trip took 83 us on 2 vCPUs and 10.7 us
   on 1, since every cross-vCPU wakeup is an interrupt the outer hypervisor
   handles. A small throwaway VM should have one vCPU. `HOST-12` holds the
   page-fault cost.

Then tried blind, the same day. A provisioner outside this tree builds a base
image on each host. It mints one single-use, ephemeral, tagged Tailscale key per
machine, and a timer on each host deletes a machine once its time is up. Four
simulated agents had only the requester's guide. Each filed a request, got a
machine and did real work on it:

```text
agent         machine             ready   work                                        rating
tiny-agent    s container         56 s    shellcheck and self-tests; both SSH routes  9/10
python-agent  s container, Docker 41 s    spec checks 5 of 5; a Docker build inside   9/10
rust-agent    m container         37 s    build 4m57s; 1130 tests passed, 0 failed    9/10
kernel-agent  m VM, nested KVM    97 s    podnet: TUN, netns, WireGuard, modules      7/10
reaper        expired canary      on time; its tailnet node went offline
```

The 7 was the VM, 2.5 GiB without swap, which a Rust build drove out of memory
for about ten minutes. VM images now get swap at first boot, zswap and earlyoom,
as a container gets the host's. The images also gained what the four asked for:
Rust, pip, shellcheck, Docker's buildx and compose, nftables and WireGuard tools.

## HOST-10. CPU mitigations a guest cannot rule out cost up to six times on a system call

**Source** measured on `2v4g-upcloud` while comparing kernels for PVM
**Category** host, **Priority** P2, **Effort** S, **Status** done

---

## Problem

Debian's 6.12 kernel on an AMD Zen 5 guest turns on SRSO "Safe RET" ("no
microcode") and TSA ("forcing mitigation on in a VM"). Both run on every system
call and every return to user space.

## Premise

Measured with one boot of the same kernel with `spec_rstack_overflow=off
tsa=off`, the auditd rules loaded in both:

```text
                 mitigated   without   ratio
getppid          768 ns      ~125 ns   6x
fork+wait        120 us      ~55 us    2.2x
fork+exec        713 us      ~345 us   2x
page fault       2163 ns     756 ns    2.9x
pipe round trip  13.8 us     ~6.3 us   2x
```

Read, not measured: AMD's bulletins list Zen 5 as not affected by SRSO or TSA.
The guest applies them because the hypervisor hides the CPU bits that say so.
The Zen 3 host (`4v16g-readydedis`) is affected, so it keeps them.

## Approach

Make it a per-host choice, never a default: a flag that adds the two parameters
to the kernel command line only on a CPU family the vendor lists as not
affected.

## Decision

⚠ This turns off a security mitigation. Recommendation: apply it on Zen 5
hosts only, after checking AMD's bulletins for each parameter. Unruled.

## Consumers

None.

## Prove

```bash
grep -H . /sys/devices/system/cpu/vulnerabilities/spec_rstack_overflow /sys/devices/system/cpu/vulnerabilities/tsa
```

On a Zen 5 host after the change, both read "Vulnerable", and the bench numbers
above hold.

---

## Closing

**Closed 2026-12-01.** The operator ruled: SRSO and TSA are not a risk on these
hosts, which are locked down and used only by the operator's own agents. The
kernel unit gained `--mitigations-off srso,tsa`, which writes the parameters to
`/etc/default/grub.d/61-mitigations.cfg` and asks for a reboot. Both AMD hosts
carry it.

```text
2v4g-upcloud after the reboot, lean audit (HOST-11) and srso,tsa off, two runs:
getppid 62-68 ns (768 at the start)   fork+wait 46-76 us (120-185)
fork+exec ~310 us (713-773)           page fault ~0.71 us (2.2-2.4)
pipe round trip ~4.7 us (13.8)

4v16g-readydedis (Zen 3) after the reboot, the same settings, three runs:
getppid 78-90 ns (496 at the start)   fork+wait 67-84 us (129)
fork+exec 402-431 us (627)            page fault 0.93-1.16 us (1.73)
pipe round trip 8.8-13.9 us (18.1)
```

TSA there read `Vulnerable: Clear CPU buffers attempted, no microcode` before
the change: the provider's microcode never enabled its mitigation.

⚠ **A correction to the Premise.** It says AMD lists Zen 5 as not affected by
either. That is wrong for TSA: AMD-SB-7073 lists EPYC 9005 (Zen 5) as affected.
For SRSO it holds, except across VM exits. The ruling rests on the operator's
lockdown, not on AMD's list. `4v16g-readydedis` (Zen 3) is affected by both and
carries the flag on the same ruling.

## HOST-11. auditd's syscall rules slow every system call

**Source** measured on the fleet while looking for a slow `getppid`
**Category** host, **Priority** P3, **Effort** S, **Status** done

---

## Problem

Any syscall audit rule, and every `-w` watch, sends each system call through
audit's slow path. The audit unit loads 17 rules.

## Premise

Measured, rules loaded and then removed:

```text
4v16g-readydedis  getppid 499 -> 227 ns   fork 196 -> 129 us
3v4g-colocrossing getppid 700 -> 494 ns
4v16g-readydedis  cc -O2 x25 1.41 -> 1.36 s (3%)   find /usr 0.16 -> 0.12 s (33%)
```

## Approach

`--audit full | logins | off`: `logins` keeps auditd for the PAM and login
records, which cost nothing per syscall, and drops the syscall rules.

## Decision

The operator asked for forensic evidence. Recommendation: keep `full` on hosts
that face untrusted code, `logins` on build hosts. Unruled.

## Consumers

None.

## Prove

```bash
auditctl -l
```

With `--audit logins`: "No rules", and `getppid` within 10% of the unaudited
figure.

---

## Closing

**Closed 2026-12-01.** The operator asked for the rules to be minimised. Built
as `--audit full | lean | off`, default `lean`, after measuring each candidate
on two hosts:

```text
                 getppid Intel  getppid AMD   fork, fork+exec
full, 17 rules   842 ns         734 ns        baseline
zero rules       559 ns         440 ns        same
audit disabled   592 ns         489 ns        same
zero rules+acct  511 ns         452 ns        same
```

Zero rules cost no more than audit switched off, and process accounting cost
nothing measurable. `lean` therefore keeps auditd for the login, sudo and SSH
records userspace sends it, and replaces the rules with two things:

- process accounting: one record per process at exit, read with `lastcomm`;
- `host-watch.path`: an inotify watch on identity, sudo, SSH, key, cron, hosts
  and firewall files that logs each change with its old and new hash.

All five hosts run it, with 0 rules loaded. An edit to `/etc/hosts` on one host
was logged as "was" and "changed" lines, and so was its revert. The first build
hashed the login account's `authorized_keys` but did not watch it, since a path
unit takes no globs; the unit now names it. A line added to that file on one host
and then removed was logged both times.

⚠ What `lean` gives up: who changed a watched file (the watch logs what and when,
not the process), and the arguments of commands not run through sudo.

## HOST-12. Incus VMs under nested KVM fault pages four times slower than a microVM

**Source** measured on `3v4g-colocrossing` during `HOST-09`
**Category** host, **Priority** P3, **Effort** M, **Status** open

---

## Problem

In an Incus VM on a nested-KVM host, a first touch of a page costs 40 to 60
us. The same guest work in a Cloud Hypervisor microVM on the same host costs
10 us.

## Premise

Measured. Incus backs VM memory with `memory-backend-memfd` and `share=on`.
`transparent_hugepage/shmem_enabled=advise` did not change it: ShmemHugePages
stayed 0.

## Approach

Measure each suspect alone: the guest kernel (the image's Debian kernel against
the microVM's), private memory instead of shared, and pre-faulted memory.

## Consumers

None.

## Prove

```bash
incus exec VM -- /root/bench /bin/true 128
```

`page_fault` within 2x of the microVM's figure on the same host.

## HOST-13. Hosts without nested virtualisation cannot run a VM

**Source** the operator, and [PodUtils/podos issue 1](https://github.com/PodUtils/podos/issues/1)
**Category** host, **Priority** P2, **Effort** L, **Status** open

---

## Problem

Three of the five hosts have no `/dev/kvm`, and their providers do not offer
nested virtualisation. Incus VMs, Firecracker and Kata cannot run there.

## Premise

Measured with PVM (cocoonstack's 6.12.33 host kernel, its guest kernel, stock
Cloud Hypervisor v55), booted once through `grub-reboot` and then reverted. A
guest against native on the same kernel:

```text
                   Intel Xeon Gold 6152   AMD EPYC 9575F (Zen 5)
boot to userspace  0.14 s                 0.06 s
fork+wait          4.6x                   6.5x
fork+exec          3.0x                   2.5x
page fault         4.3x                   6x
pipe round trip    1.4x                   0.8x
cpu                1.0-1.1x               1.0x
nested KVM (Intel Xeon E5-2697 v2): page fault 2.6x, fork+exec 2.7x, cpu 1.0x
```

The Intel host needs `pti=off`, since PVM refuses to load where KPTI is on. The
AMD host needs neither that nor anything else but `no5lvl`. The packaged host
kernel is 6.12.33, far behind Debian's stable fixes.

## Approach

A host-kernel unit, two phases like the test: `grub-reboot` once, prove SSH,
then commit. Prefer a PVM kernel that tracks stable.

## Decision

Recommendation: wait for a PVM kernel on current stable before any host runs
untrusted code on it. Unruled.

## Consumers

None.

## Prove

```bash
ls -l /dev/kvm && cloud-hypervisor --version
```

On a host without nested virtualisation: `/dev/kvm` exists and a guest boots.

## Findings since filing

The operator asked what building our own kernel would cost.

- Research (`own-kernel-cost`, kept outside this tree): about 10 to 15
  person-days once, and 6 to 10 hours a month on an LTS base. CI machine time is
  free for a public repository. A kernel only pays for itself with PVM: the #47
  settings are applied at runtime already.
- The PVM series on 6.12.33 is 143 commits over 137 files. Merging it onto each
  6.12 stable release hit a new conflict in 7 of 87 releases.
- ⚠ From reading the code only: PVM may not clear CPU buffers (VERW) or flush
  caches before entering a guest, as hardware KVM does. Confirm with the PVM
  authors before a PVM host runs untrusted work.
- Measured on `4v16g-readydedis`: `kholia/linux` `pvm-730` (7.3.6 with PVM) does
  not build with KVM as modules. 7.x exports KVM's internal symbols only to
  `kvm-amd` and `kvm-intel`, so `modpost` refuses `kvm-pvm.ko`. A one-branch
  patch to `arch/x86/include/asm/kvm_types.h` adds `kvm-pvm` to the list.
- With that patch and a fleet config (Debian's, trimmed to the 177 modules the
  fleet loads, plus #47's settings as Kconfig defaults), the build took about 13
  minutes on 4 vCPUs. The image package is 18 MB. Debian's full config, 3937
  modules, took 54 minutes (3260 s) from a clean tree on the same host, and its
  image package is 90 MB. Test machines shared the CPU with the trimmed build's
  last two minutes and with the full build's first five. Booted once on `1v1g-racknerd`
  with no tuning on its command line, it reported:

  ```text
  zswap enabled=Y compressor=zstd shrinker=Y; tcp_congestion_control bbr; default_qdisc fq
  thp madvise; lru_gen 0x0007; /dev/ptp_kvm present; 0 failed units
  tailscale Running; docker 29.10.1; incus fine; modprobe kvm_pvm -> /dev/kvm
  a PVM guest booted and ran the bench; native figures within that host's noise
  ```

  This is podos's acceptance criterion 3 met on one host: zstd at first boot with
  no initramfs change. The host went back to Debian's kernel afterwards.

## HOST-14. --check misses what another tuning script left behind

**Source** a review of six VPS tuning scripts, kept outside this tree
**Category** host, **Priority** P3, **Effort** S, **Status** open

---

## Problem

Tuning scripts leave sysctl files, `limits.d` files and services that change
what this script set. `--check` now reads live sysctl values back, but it does
not name the file or service responsible.

## Premise

Read in the scripts' source. One of them points ufw's `IPT_SYSCTL` at
`/etc/sysctl.conf`, which ufw applies after sysctl.d. The firewall unit now
pins that setting.

## Approach

List the known files and services in one table, and report each one found.

## Consumers

None.

## Prove

```bash
sh scripts/common/host.sh --check --saved --only sysctl,limits
```

With a foreign file planted: exit 1, and the file named in the report.

---

## HOST-15. A provider's cloud-init rewrites what host.sh converged

**Source** a Servarica VPS added to the fleet, a Proxmox guest seeded by NoCloud
**Category** host, **Priority** P2, **Effort** S, **Status** done

---

## Problem

cloud-init reads its seed again whenever the seed's instance-id changes, and a
Proxmox panel regenerates the seed on any edit. Its user-data outranks
`cloud.cfg.d`, so `preserve_hostname` there does not hold: it resets the
hostname and `/etc/hosts`, regenerates the SSH host keys, sets the root
password, writes `PasswordAuthentication yes` and re-renders the network.

## Premise

Read on the hosts of the fleet. The new host's seed (`/dev/sr1`, label
`cidata`) carried `chpasswd`, `password`, `ssh_pwauth`, `disable_root` and
`manage_etc_hosts`. Two hosts had already lost cloud-init, but only as a side
effect: purging `eject` (unit cleanup) purges cloud-init on Debian. Drop-ins
that turn passwords back on were left behind on three hosts:
`50-cloud-init.conf`, a panel's `99-resetpw.conf` (`PermitRootLogin yes`) and
`99-ctrl.conf`. `00-host.conf` outranks them only while it is read first.

## Approach

A unit `cloudinit` before `hostname`, and `--cloud-init off | keep`, default
`off`: purge cloud-init, write `/etc/cloud/cloud-init.disabled` and a
`99-host.cfg` that keeps the hostname, `/etc/hosts` and the network out of its
hands should it come back. The network file it rendered last stays. `keep`
leaves it installed with only the hostname lines, and cleanup then leaves
`eject` alone. The ssh unit removes any other drop-in that turns password, kbd-
interactive or root password login on.

The same change writes `63-host.conf` once in the sysctl unit: on a host whose
IPv6 default route comes from router advertisements and not through
systemd-networkd, it was written twice, and `--check` compared the first
version and reported drift on every run.

## Consumers

The operator's fleet (`vps-setup`), which pins host.sh by commit.

## Prove

```bash
sh scripts/common/host.sh --check --saved --only cloudinit,ssh,sysctl
```

On a host with cloud-init installed: drift naming the purge, the marker and
the drop-in. After an apply: no drift, `cloud-init` not installed,
`/etc/cloud/cloud-init.disabled` present, and `sshd -T` showing
`passwordauthentication no`.

---

## Closing

**Closed 2026-12-04.** Built as above and driven on the fleet's hosts.

---

## HOST-16. A host has no telemetry beyond traffic counters

**Source** the operator's fleet, `PodUtils/podstat#3`
**Category** host, **Priority** P3, **Effort** S, **Status** done

---

## Problem

vnstat counts traffic and nothing else. Steal time, scheduling delay, PSI,
disk latency and kernel soft lockups on a rented VPS are read by hand, after
the fact.

## Premise

`PodUtils/podstat` v0.1.0-beta.1 covers them in one static binary. Tested on a
Debian 13 KVM host and in an Incus container: about 5 MiB RSS and 0.1% CPU,
rollups after five minutes, and a vnstat import whose totals matched vnstat to
the byte. Its own unit hides `/dev/kmsg` from the daemon (`PrivateDevices=yes`,
no `CAP_SYSLOG` under `dmesg_restrict`), so an injected soft lockup went
unseen: `PodUtils/podstat#5`. The other findings are `#6` to `#11` there.

## Approach

`--podstat`, off by default: install the release binary for this architecture
at the version and SHA-256 pinned in host.sh, write the unit the binary itself
renders, and a drop-in that gives the daemon `/dev/kmsg` read-only with
`CAP_SYSLOG` and nothing else. vnstat stays until podstat replaces it.

## Consumers

The operator's fleet (`vps-setup`).

## Prove

```bash
sh scripts/common/host.sh --check --saved --only podstat
podstat --health
```

No drift; and after a line `watchdog: BUG: soft lockup - CPU#1 stuck for 22s!`
is written to `/dev/kmsg` at priority 2, `--health` counts one soft lockup seen
by the daemon.

---

## Closing

**Closed 2026-12-04.** Built as above. On the fleet's new host the injected
lockup was detected under the installed unit with the drop-in, and
`systemd-analyze security` rated the unit 2.1.

Amended 2026-12-04: `--podstat-canary MIN` turns on podstat's noisy-neighbor
canary at the operator's request, from `/etc/podstat/daemon.toml` (every field
of `[canary]`: podstat 0.1 fails on a partial table) and a drop-in that appends
`--config` to the rendered `ExecStart`. Its first run on the new host recorded
a baseline, regime healthy.

---

## HOST-17. Host keys and account keys are not post-quantum

**Source** the operator, after CISA's joint statement of 2026-12-02 and Tailscale v1.106
**Category** host, **Priority** P2, **Effort** S, **Status** done

---

## Problem

The key exchange of sshd is hybrid post-quantum already (`mlkem768x25519-sha256`
first, unit ssh). Its host keys and the account's key are Ed25519: a signature
a quantum computer could forge.

## Premise

Measured on Debian 13: its OpenSSH is 10.0, with no post-quantum key type.
`trixie-backports` has 10.6p2, whose `ssh-keygen -t mldsa44-ed25519` makes the
hybrid ML-DSA-44 + Ed25519 key `ssh-mldsa44-ed25519`, and whose package makes a
host key of that type. A 10.6 client logged in with such a key, verifying such a
host key, over `mlkem768x25519-sha256`. Win32-OpenSSH 10.4 (preview) still names
the type with the vendor suffix of a draft algorithm, which 10.6 does not take.

OpenSSH 10.6 prints `sshd -T` keywords in their own case
(`KbdInteractiveAuthentication`) and `prohibit-password`: the ssh unit's check
of the effective config failed on it, with the config right.

## Approach

`--openssh keep | backports`, a unit `openssh` before `account`: the backports
source, OpenSSH from it, a check that the host key of the new type exists. With
`--user-keypair`, the account gets an `ssh-mldsa44-ed25519` key beside its
Ed25519 one, and the peers' `ssh_config` lists it and the new host key type
first. Unattended upgrades follow backports. The ssh unit's check compares in
lower case and takes either name of the root setting.

## Consumers

The operator's fleet (`vps-setup`).

## Prove

```bash
sh scripts/common/host.sh --check --saved --only openssh,account,ssh
ssh -v -o HostKeyAlgorithms=ssh-mldsa44-ed25519 -i id_mldsa44_ed25519 HOST true
```

No drift; the second shows `kex: host key algorithm: ssh-mldsa44-ed25519` and
the server's log `Accepted publickey ... MLDSA44-ED25519`.

---

## Closing

**Closed 2026-12-06.** Built as above and driven on the fleet's new host first.

---

## HOST-18. A host for someone else cannot be converged before its owner has a key

**Source** the operator, provisioning a server for a friend
**Category** host, **Priority** P3, **Effort** S, **Status** done

---

## Problem

Unit ssh turns password login off and refuses to run while root has no key: a
host whose owner sends a key later could not be converged at all, or only with
the operator's key in it. Its owner, who uses Incus too, would need sudo for it.
And OpenSSH's composite ML-DSA-87 + ECDSA P-384 signature (`ssh-mldsa87-p384`,
the CNSA 2.0 pair) landed upstream on 2026-12-05, off by default.

## Premise

Measured: OpenSSH portable at master (`0b7ebf7`, 2026-12-06), built on a temp
machine. `ssh-keygen -t mldsa87-p384` makes `ssh-mldsa87-p384` keys; neither
side has the algorithm by default; with the host key named (`HostKey`) and
`+ssh-mldsa87-p384` in `HostKeyAlgorithms` and `PubkeyAcceptedAlgorithms`, a
login used that host key and that user key, over `mlkem768x25519-sha256`.

On a KVM guest's first run, unit time loaded `ptp_kvm` and read `/dev` before
udev made `/dev/ptp_kvm`: it wrote `/dev/ptp0`, and the next run found drift.

## Approach

- `--ssh-password-login no | yes`: yes keeps password login open, root's too,
  until the owner's key is in; everything else of unit ssh stays, and its check
  of the effective config expects exactly that.
- `--incus-admin-user`: the account joins `incus-admin`.
- Where `ssh -Q key` lists `ssh-mldsa87-p384` (no Debian package yet): unit
  openssh makes the host key, unit ssh names every host key and adds the
  algorithm, unit account makes the account's key, and the peers list it first.
- Unit time waits for udev (`udevadm settle`) after loading `ptp_kvm`.

## Consumers

The operator's fleet (`vps-setup`): its `standalone` hosts and, once Debian
ships an OpenSSH with it, every host's ML-DSA-87 keys.

## Prove

```bash
sh scripts/common/host.sh --check --saved --only ssh,incus,time
```

On a host run with `--ssh-password-login yes --incus-admin-user`: no drift,
`sshd -T` showing `passwordauthentication yes`, the account in `incus-admin`.

---

## Closing

**Closed 2026-12-06.** Built as above; a friend's server converged with it, and
the ML-DSA-87 path checked against OpenSSH master as described in the premise.

---

## HOST-19. Dropping --incus fails unit firewall on its own route rule

**Source** the operator's fleet, a Debian 13 host whose arguments dropped `--incus`, 2026-12-08
**Category** host, **Priority** P2, **Effort** S, **Status** done

---

## Problem

Unit firewall failed with exit 1 and `ERROR: Invalid syntax` from ufw. The
loop that drops rules this script owns and no longer wants ran
`ufw delete route allow in on incusbr0 out on eth0` for the egress rule of
`--incus`, and ufw has no such form.

## Premise

Measured, in a privileged Debian 13 container (ufw 0.36.2) with systemd as
PID 1: `ufw show added` lists the rule as
`ufw route allow in on incusbr0 out on eth0 comment 'host-incus-egress'`, and
the loop built `ufw delete` + that line. ufw's form is `ufw route delete
allow ...`. The add side is consistent: it runs `ufw route allow ...`, and the
line it compares against `ufw show added` matched byte for byte, so a second
run with `--incus` found no drift.

## Approach

In the delete loop of `unit_firewall`, a spec that starts with `route ` runs
`ufw route delete ${fw_spec#route }`; every other spec runs `ufw delete` as
before. The rollback arming and the `changed` line are unchanged.

## Consumers

The operator's fleet (`vps-setup`), which pins host.sh by commit. Not a break:
a run that failed now succeeds, and nothing else changes.

## Prove

```bash
sh host.sh --only firewall --incus
sh host.sh --only firewall
sh host.sh --check --only firewall
```

In the container: the second exits 0 with `delete: route allow in on incusbr0
out on eth0`, `ufw show added` lists no `incusbr0` rule, and the third finds no
drift. The previous commit's host.sh exits 1 on the second, as live.

---

## Closing

**Closed 2026-12-08.** Built as above and driven in a privileged `debian:trixie`
container with systemd and ufw 0.36.2, on a Linux box; the container and its
image removed afterwards. The output, trimmed to the lines that
decide it (ufw's usage text after the error is left out):

```text
===== OLD code (bdec288), --incus dropped
host:   + ufw delete route allow in on incusbr0 out on eth0
ERROR: Invalid syntax
host: [!] exit 1 from: ufw delete route allow in on incusbr0 out on eth0
firewall    failed   stopped with exit 1 (see the log above)
failed: 1  drift: 0
old exit=1
===== NEW code, --incus dropped
host:   + ufw route delete allow in on incusbr0 out on eth0
Rule deleted
Rule deleted (v6)
firewall    changed  delete: route allow in on incusbr0 out on eth0
failed: 0  drift: 0
new exit=0
firewall    ok
check-without-incus exit=0
```

## HOST-20. A host cannot run the patched Tailscale, nor roll back from it in one run

**Source** the operator's remote-access programme (vps-setup spec v1.0 section 10.1), 2026-12-11
**Category** host, **Priority** P2, **Effort** M, **Status** done

---

## Problem

The fleet is to run `tailscale-ws` (PodUtils/static-pkgs: Tailscale 1.106.4
with a patch queue for DERP over WebSocket and the UDP receive path) on every
host, and to come back to the stock package in one step if it misbehaves. Unit
tailscale knew only the stock apt package, and turned its auto-update on, which
would replace any binary put beside it.

## Premise

The stock package's unit (`/lib/systemd/system/tailscaled.service`) runs
`/usr/sbin/tailscaled --state=/var/lib/tailscale/tailscaled.state
--socket=/run/tailscale/tailscaled.sock --port=${PORT} $FLAGS`; a drop-in that
clears and sets `ExecStart=` (and `ExecStopPost=`) runs another binary with the
same state, node key and address. The release's tarball holds `./bin/tailscaled`,
`./bin/tailscale` and `./bin/derper`; `tailscaled --version` prints the upstream
version on its first line and the patch queue as `other commit`.

## Approach

`--tailscale-build stock|ws` (default stock: what the unit did before).

- ws: the tarball of `--tailscale-ws VER=SHA256` (default: the pin in the file,
  `TSWS_VERSION` and a SHA-256 per architecture) from the release, or from
  `--artifact-file tailscale-ws=FILE` (`-` for stdin) for a local rebuild that
  has no release, checked against the SHA-256 before it is unpacked into
  `/usr/local/lib/tailscale-ws/VER/`. Drop-ins `50-tailscale-ws.conf` (the
  binary, and each `--tailscale-ws-knob KEY=VALUE` as `Environment=`) and
  `51-cpuweight.conf` (`CPUWeight=200`), `/usr/local/bin/tailscale` linked to
  the patched CLI, the apt package held, auto-update off, and tailscaled
  restarted when what it runs changed; the restart waits for the state it had.
- A version gate: an apt package newer than the build's base (`VER`'s first
  three fields) is never run under the older daemon: `run` fails the unit,
  `--check` reports it.
- `--check` also compares the base with Tailscale's stable version
  (`pkgs.tailscale.com/stable/?mode=json`) and reports drift when it is behind.
- stock removes the drop-ins, the link, the hold and the directory, and
  restarts tailscaled on the package's binary: one run rolls a host back.
- `--artifact-file` is not kept for `--saved`; the other two are.

## Consumers

vps-setup, which pins host.sh by commit and passes `--tailscale-ws` from its own
`tailscale-ws.pin`. Not a break: with no new option a host runs exactly as
before.

## Prove

```bash
sh host.sh --only tailscale --tailscale-build ws
sh host.sh --check --only tailscale --tailscale-build ws
sh host.sh --only tailscale
sh host.sh --check --only tailscale
sh host.sh --only tailscale --tailscale-build ws --artifact-file tailscale-ws=- < tarball
```

---

## Closing

**Closed 2026-12-11.** Built as above and driven in a privileged `debian:trixie`
container with systemd and the stock `tailscale` 1.106.4 from pkgs.tailscale.com
(not logged in, so every run ends on the unit's existing "not logged in" line,
after the build step). Each line below is the unit's report, trimmed:

```text
check, ws, from stock : install tailscale-ws 1.106.4.4; write .../50-tailscale-ws.conf;
                        write .../51-cpuweight.conf; link /usr/local/bin/tailscale; hold the
                        apt package tailscale; tailscaled runs /usr/sbin/tailscaled, not
                        tailscale-ws 1.106.4.4; restart tailscaled
gate, pin 1.104.0.1   : apt tailscale 1.106.4 is newer than tailscale-ws 1.104.0.1 (base
                        1.104.0): not run
apply ws              : the same lines; then exe /usr/local/lib/tailscale-ws/1.106.4.4/bin/tailscaled,
                        other commit 174833832bbf..., CPUWeight=200, hold tailscale
check, ws, after      : no drift line from the build
apply stock           : remove both drop-ins; remove /usr/local/bin/tailscale; release the hold;
                        tailscaled runs .../tailscale-ws/..., not the package's; restart
                        tailscaled on the package's binary; remove /usr/local/lib/tailscale-ws
                        -> exe /usr/sbin/tailscaled, other commit 0d21e28d... (stock)
check, stock, after   : no drift line from the build
--artifact-file -, SHA-256 0... : does not match its pinned SHA-256; not installed
--artifact-file -, github.com blackholed : installed from stdin, tailscaled on tailscale-ws
```

The logged-in path (the restart waiting for `Running`, `tailscale set
--auto-update=false`) runs on the remote-access test bed through vps-setup.

**Amended 2026-12-11 (review 1 of the remote-access programme).** A swap that does not come back is now rolled
back by the unit itself: the drop-ins, the CLI link and the build directory are snapshotted before the restart;
when tailscaled fails to start or is not back in its previous state within 60 s, the daemon is stopped, systemd's
start limit cleared, the previous files restored, tailscaled restarted, and the unit fails, so no `tailscale up`
follows. The previous build directory is removed only after a confirmed swap. `--tailscale-build stock` refuses
to restart onto an apt package older than the ws build it leaves (it upgrades the package first) and a pin moved
to an older build needs `--tailscale-ws-downgrade`. `--tailscale-ws-queue ID` compares the running daemon's long
version with the pinned patch queue; all three members are hashed (`.members.sha256`); the archive is unpacked
with `--no-same-owner --no-same-permissions` and owned by root; the version gate no longer stops the rest of the
unit (it fails the unit at its end); a restart notes how many Tailscale SSH sessions it ended. Proved in a
debian:trixie systemd container (12 cases, among them a build whose tailscaled exits 1: rolled back, the previous
build running again) and on a logged-in Ubuntu 22.04 node: ws, `--check` exit 0, an idempotent re-apply with the
same pid, stock in one run with the node, addresses and tags unchanged, `--check` exit 0, ws again. The
evidence is in vps-setup `experiments/results/ts-ws-host-sh-container.txt` and `ts-ws-host-sh-bed.txt`.
