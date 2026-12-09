# Measurements: Colab Pro CPU runtimes (2026-12-08)

Live runs made with `gc_profile` 1.0.0 (official `google-colab-cli` 0.8.1)
on one Colab **Pro** account. Every runtime was created and released through
the ledger (`~/.gc_profiles.d/ledger.jsonl`). Raw data sits next to this file:

| directory | what |
| --- | --- |
| [`runs/`](runs/) | `measure run --shape all --count 2 --only probe,bench,podutils`: 4 full runs |
| [`lottery/`](lottery/) | `measure run --shape all --count 8 --only probe`: which hardware an allocation gets |
| [`experiments/`](experiments/) | `measure concurrency`, `measure lifetime`, `up --cpu` |
| [`fleet/`](fleet/) | `measure run --only probe` for the vps-setup fleet workers: the probe's `fleet` section (init, devices, mounts, cgroups, kernel hardening, an unauthenticated Jupyter API) |
| [`summary.md`](summary.md) | `measure summarize --markdown` over `runs/` |

Each run directory has `manifest.json` (timings, meter samples, release
proof), `probe.json`, `bench.json`, `podutils.json` and the raw guest logs.
Medians of 3 repeats unless noted.

---

## What you get

| | standard | high-RAM |
| --- | --- | --- |
| price (account meter delta) | **0.08 CU/h** | **0.26 CU/h** |
| vCPUs (cgroup v2 `cpu.max`: none) | 2 (1 core x 2 threads) | 8 (4 cores x 2 threads) |
| RAM | 12.7 GiB | 51 GiB |
| disk (`/` overlay, also `/content`) | 226 GiB, ~1% used | same |
| OS / kernel | Ubuntu 24.04.5, 6.6.159+ | same |
| CPU model (lottery) | Intel Xeon @ 2.20GHz or AMD EPYC 7B12 | same two |
| time to assign | ~4 s | ~4 s |
| kernel up + 4 guest files uploaded | ~5 s | ~5 s |

At 0.08 CU/h, the 200 CU in this account would keep a standard runtime up for
about 2,500 hours. The meter itself is account-wide: the price above is the
step in `consumptionRateHourly` when a runtime is added, and three standard
runtimes show 0.24 CU/h (linear).

⚠ **Hardware lottery.** The same shape lands on two very different machines.
Of 6 lottery allocations, 2 were AMD EPYC 7B12 (Zen 2, SHA-NI) and 4 Intel
Xeon @ 2.20GHz (no SHA-NI, no AVX-512), across Iowa, South Carolina, Oregon,
Washington DC, Nevada, Singapore and Groningen egress. Colab picks the region.
`gc_profile up --cpu EPYC` re-rolls until it gets the one you want.

## Host environment (probe)

- **A Docker container on a GCE VM.** `systemd-detect-virt` = `docker`, DMI =
  Google Compute Engine, hypervisor flag set, KVM hypervisor (lscpu). Not gVisor.
- **No nested virtualization.** No `/dev/kvm`, no `vmx`/`svm` flag, no kvm
  modules. VMs only run under emulation (QEMU TCG); see podvm below.
- **Root with `CAP_SYS_ADMIN`.** Capabilities include `SYS_ADMIN`, `SYS_PTRACE`,
  `NET_RAW` and `MKNOD`. `unshare -Ur`, `-m`, `-n` and `-p -f` all work, so user,
  mount, net and pid namespaces are available. Rootless containers and
  podvm's namespace rung work. Docker and podman are not installed.
- **perf.** `perf_event_open` works for software events (task-clock) but
  returns `ENOENT` for hardware cycles and instructions: no virtual PMU.
  `perf_event_paranoid` = 2. No `perf` binary.
- **GCE metadata server answers 404** for zone, machine-type and instance id:
  the container cannot see which VM it is on.
- **Limits.** `nofile` 1,048,576; cgroup v2 with no CPU quota and no memory limit
  inside the container (the VM size is the limit).
- **Toolchain present.** gcc/g++ 13.3, make, cmake, git, Python 3 (the kernel
  runs 3.13), node/npm, java, curl, wget, openssl 3.0.13, ssh/sshd, rsync, tmux.

## Benchmarks (`bench.py`, medians)

| | std #1 Xeon | std #2 Xeon | hm #1 Xeon | hm #2 EPYC |
| --- | --- | --- | --- | --- |
| openssl sha256, 1 process (MB/s) | 226 | 324 | 331 | **1,560** |
| openssl sha256, all vCPUs (MB/s) | 264 | 274 | 1,303 | **11,671** |
| openssl aes-256-gcm, 1 process (MB/s) | 1,837 | 2,842 | 2,797 | 3,891 |
| Python scaling, all vCPUs vs 1 (x) | 0.75 | 1.55 | 3.95 (4.03 at 4) | 4.75 |
| C compile throughput (functions/s) | 110 | 125 | 134 | 224 |
| memcpy (GB/s) | 10.0 | 4.9 | 5.1 | **17.7** |
| memory latency, pointer chase (ns) | 150 | 144 | 147 | 139 |
| disk seq write, O_DIRECT+fsync (MB/s) | 246 | 246 | 289 | 316 |
| disk seq read, O_DIRECT (MB/s) | 2,582 | 2,871 | 2,609 | 6,740 |
| 4 KiB write+fsync p50 / p99 (ms) | 6.9 / 10.8 | 5.0 / 7.0 | 6.2 / 9.5 | 3.6 / 4.8 |
| download, speed.cloudflare.com 50 MB (Mbps) | 951 | 2,144 | 1,000 | 1,604 |
| `getppid` (ns) | 167 | 127 | 118 | 78 |
| fork+exec (us) | 816 | 876 | 927 | 547 |
| page fault, 4 KiB touch (ns) | 1,929 | 2,299 | 1,879 | 895 |
| CPU steal over the run (%) | 0.13 | 0.15 | 0.66 | 0.05 |

Readings:
- The 2 vCPUs of a standard runtime are one core's two hyperthreads: all-core
  openssl gains only 1.17x. Python multi-process scaling is 0.75-1.55x.
- High-RAM's 8 vCPUs scale like 4 cores: about 4x at 4 workers, little more at 8.
- Syscalls and page faults cost 2-4x native: VM, container and mitigations
  together (compare `vps-setup/experiments` bare-metal numbers). EPYC hosts
  roughly halve every one of these.
- Disk is network-backed persistent disk (about 250-300 MB/s write, ms-scale
  fsync), and reads mostly come from cache.

## PodUtils (podvm v0.2.0-beta.43, podos-20261203)

| tier | result |
| --- | --- |
| default ladder | `namespace` rung (pid+mount namespaces), `alpine` echo in **2 s** |
| `--podvm-tier=machine` | QEMU 11.1.3 TCG booting podos `pvm-guest-bzimage`: works, **14-15 s** cold (no KVM) |
| `--podvm-tier=runsc` | ⛔ fails on both shapes: `starting sandbox: creating process: out of memory` (not RAM size: 12 and 51 GiB alike) |
| `doctor` | exit 1: machine profile "refused" until QEMU is fetched; `store_exec` ok |

The runsc failure is worth reporting to PodUtils/podvm with `podutils.json`.

## Colab behaviour (experiments)

| question | observed |
| --- | --- |
| concurrent CPU runtimes per account | **3**. The 4th assign gets HTTP 412 (`too_many_assignments`) |
| billing of concurrent runtimes | linear: 0.08, 0.16, 0.24 CU/h |
| allocation rate limit | **per account**. After a burst of 6-10 assigns in about 20 min, POST assign returns HTTP 503 (Google's generic HTML error page) for 9 and then 27 minutes on both shapes, while the second account assigned normally at the same time. The pattern fits a slowly refilling quota. gc_profile reconciles and ledgers each failure; see `experiments/throttle-recovery-acct1.jsonl` |
| unassign | HTTP 204; a second unassign is 404. A 404 alone proves nothing (the runtime may be gone, or the route may have moved): gc_profile closes the ledger entry only when the listing and a second signal agree it is gone |
| keep-alive route | `GET /tun/m/<endpoint>/keep-alive/` answers 200, but does not count as activity (below) |
| native SSH on Windows | works with Git's OpenSSH and Windows' OpenSSH, about 7-10 s to a shell; no Tailscale needed |
| file transfer (contents API) | 20 MB up in 15 s, down in 7 s, checksums equal |
| idle lifetime, no keep-alive (`acct2`, clean) | reclaimed between minute **181.2 and 186.3** after assignment (the account's rate had already dropped at minute ~183.8); one warm-up exec at assignment, nothing after |
| idle lifetime, no keep-alive (`acct1`) | reclaimed between minute **176.3 and 181.4**; one `doctor` keep-alive ping hit it at about minute 70 (`NOTE.json`), which evidently did not reset anything |
| idle lifetime, ping keep-alive only (every 20 min) | reclaimed between minute **181.4 and 186.4**, every ping answered 200: the route does not keep a runtime alive. One stray exec reached it at about minute 182 (`NOTE.json`), probably too late |
| lifetime, exec keep-alive (a no-op cell every 20 min) | **never reclaimed**: present at all 96 polls up to its 8 h cap (minute 483.4), then released and verified gone; 0.08 CU/h throughout (`experiments/20261208T095212Z-acct2-lifetime-standard-exec/`) |
| lifetime, Colab SSH only (`gc_profile ssh NAME -- CMD` every 20 min, no kernel execution after the warm-up) | **never reclaimed**: present at all 72 polls up to its 6 h cap (minute 362.4), then released and verified gone; each SSH call was proven to reach the runtime (`NOTE.json`) (`experiments/20261208T144605Z-acct1-lifetime-standard-none-d2b1/`) |
| lifetime, tailnet SSH only (warm-up, `tailscale up` with a minted tagged key, then plain `ssh root@<tailnet ip>` every 20 min; never through Colab's proxy) | reclaimed between minute **176.3 and 181.3** (gone 22:42:24Z), like the idle twins; every SSH call had succeeded, the last at minute ~162 (`experiments/20261208T194054Z-acct2-lifetime-standard-none-2dd5/`) |
| lifetime, tailnet joined, no SSH (control for the row above) | reclaimed between minute **181.2 and 186.3**: tailscaled's own DERP traffic does not count either (`experiments/20261208T194151Z-acct2-lifetime-standard-none-2972/`) |
| after a reclaim | the reclaimed VM still answered tailnet SSH ~25 s after Colab stopped listing and billing it (22:42:49Z), and timed out from 22:43:39Z on (`after-reclaim.jsonl` in the tailnet run) |
| after a release (`down`) | the runtime's proxy still answered `/api/kernels` with real kernels 81 s after the unassign, and 404 from about 2.3 min (`after-release.jsonl` in the Colab-SSH run): 'still answering' is not 'still assigned' |

So Colab reclaims a CPU runtime about **3 h after its kernel last ran
something** (the earliest at minute 176.3: gc_profile's `expectedReclaimAt`
uses 175); keep-alive pings do not count, kernel executions do, and so does
**Colab's own SSH** (`gc_profile ssh`, which goes through Colab's proxy): a
runtime that got only SSH commands every 20 min outlived its 6 h cap.
SSH over a runtime's tailnet node does **not** count (it never passes Colab's
proxy), and neither does tailscaled's own traffic: a worker reached only over
the tailnet needs an exec keep-alive to live past about 3 h. How long an
exec-kept runtime lasts at most is not measured beyond 8 h (the cap of the
one run, which Colab never reclaimed); Colab may still end sessions at its
own maximum (not reached here).

## Fleet probe (`fleet/`)

The probe's `fleet` section records what a VPS-style worker setup can use on
a runtime. From the recorded run: no `/dev/net/tun` (the vps-setup session makes one with
`mknod`), `/dev/fuse` usable, no `/dev/kvm`, no loop devices (`losetup`
finds none). `fleet.overlayMount`, an overlay whose upper and work dirs sit on
the runtime's root filesystem, fails: the root is itself an overlay, which
overlayfs refuses as an upper dir. Probes from this version on also record
`fleet.overlayMountTmpfs`, the same mount with upper and work on a fresh
tmpfs, the variant Apptainer's `--writable-tmpfs` and nested guests use.
Measured on 2026-12-08 (the vps-setup session's `measure run --only probe` on
the acct1-pro account; its results are noted in
`fleet/20261208-acct1-pro-probe-and-tun.md`): `fleet.overlayMount`
`{ok: false, rc: 32}`, `fleet.overlayMountTmpfs` `{ok: true}`.
Both run in a private mount namespace, so nothing stays mounted. Probes from
round 10 on record `unshare -m`'s own result apart (`fleet.overlayUnshare`,
and `unshare` in `fleet.fsMounts`): when it is refused, the overlay mounts are
made without it and unmounted again (`fleet.overlayPrivateNamespace: false`),
so a refused unshare no longer reads as an overlay failure. The same run
records `capNetAdmin: false` (with `CAP_SYS_ADMIN` and `CAP_MKNOD`). **Measured
on 2026-12-08** (same note file): `tailscale up --tun` on a runtime fails with
`CreateTUN("tailscale0"): operation not permitted` and falls back cleanly
(`networking: "userspace"`, `tunFallback` holding that error, and the warning
line). `mknod c 10 200` works and the device opens, but `TUNSETIFF` needs
`NET_ADMIN`, and `ip link add` in the runtime's namespace gives `EPERM`. A TUN
does work inside a user and network namespace the caller creates
(`unshare --map-auto --map-root-user -n`, then `ip tuntap add` as that
namespace's root, with `slirp4netns` or `pasta` for egress) and inside a guest
kernel (UML, podvm): that is how vps-setup's temporary machines run tailscaled
with a real TUN (see [docs/internals.md](../docs/internals.md#tailscale-on-a-runtime-fleet-workers)).
`up --tun` reports `tun` only once the `tailscale0` interface exists and the
daemon's backend is past `NoState`, so a daemon that is still up a moment
after failing to set up the device is not taken for a working one.

## Reproduce

```bash
gc_profile measure run --shape all --count 2 --repeats 3 --only probe,bench,podutils --out measurements/runs
gc_profile -p ACCOUNT measure run --shape standard --count 5 --only probe --out measurements/lottery  # one account's whole assign budget (5 per 20 min): repeat per account or later
gc_profile measure concurrency --max 8 --out measurements/experiments
gc_profile measure lifetime --keepalive none --warmup --max-hours 6 --out measurements/experiments
gc_profile measure lifetime --keepalive exec --warmup --max-hours 8 --out measurements/experiments
gc_profile measure summarize measurements/runs --markdown measurements/summary.md
```
