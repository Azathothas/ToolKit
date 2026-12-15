#!/bin/sh
# host.sh - converge a Debian or Ubuntu server into a host that coding agents and
# a person share over SSH.
#
# THE DEFECT IT EXISTS TO CATCH: a server set up by hand. Azathothas/ToolKit#46
# lists ten defects found while one VPS was built that way, and #47 the memory
# and network settings that were measured on it. Each of them is a unit here, and
# every unit checks, applies and reports, so a second run changes nothing and
# `--check` names drift without changing anything.
#
# WHERE IT RUNS: Debian 12 and 13, Ubuntu 22.04 and later, as root, with systemd
# as PID 1 and apt as the package manager. Anything else exits 2 with the reason.
# The rootless and other-distribution rows of #46 are not implemented here.
#
# ⛔ IT NEVER LOCKS ITS CALLER OUT ON PURPOSE, AND IT CAN BE TOLD HOW TO UNDO.
#   - Password login is only turned off when root already has a key.
#   - A port move keeps the old port open (`--ssh-extra-port`) until the caller
#     has proved the new one, and closing it is a separate run.
#   - `--firewall-rollback MIN` arms a timer that turns the firewall off again
#     unless `--confirm-firewall` runs first.
#   - DNS over TLS falls back to opportunistic when port 853 is unreachable, and
#     to the previous resolver when even that fails.
#
# ⚠ LONG apt RUNS DIE WITH THE SSH SESSION THAT STARTED THEM. Run this under
# `systemd-run` or `nohup` when it is started over SSH.
#
# EXIT CODES: 0 done, 1 a unit failed (or, with --check, drift found), 2 could
# not run at all. Read it from this process, unpiped. Every message goes to
# stderr; only the final report goes to stdout.

set -eu
umask 022

SELF=host
VERSION=1
STATE_DIR=/var/lib/host
BACKUP_DIR=/var/backups/host

say()  { printf '%s: %s\n'     "$SELF" "$*" >&2; }
step() { printf '%s:   %s\n'   "$SELF" "$*" >&2; }
warn() { printf '%s: [!] %s\n' "$SELF" "$*" >&2; }
die()  { printf '%s: [-] %s\n' "$SELF" "$*" >&2; exit 2; }

ALL_UNITS='sources release upgrade kernel packages openssh timezone cloudinit hostname account ssh firewall resolver time tmp swap zswap sysctl thp limits oom journal audit vnstat podstat containers incus tailscale updates ipv6 cleanup'

usage() {
  cat <<'USAGE'
usage: sh host.sh [options]

  --hostname NAME          static hostname; also the tailnet machine name.
  --user NAME              login account to create or converge. Default agent.
  --no-user                create no account.
  --user-keys FILE         authorized_keys for the account. Default: root's.
  --remove-other-users     delete every other login account (UID 1000-59999)
                           and its home directory.
  --ssh-port PORT          the port sshd listens on. Default 22.
  --ssh-extra-port PORT    a second port kept open while moving, e.g. 22.
  --ssh-password-login MODE
                           no | yes. yes keeps password login open, root's
                           too, for a host whose owner has no key in it yet;
                           everything else of unit ssh stays. Default no: key
                           only, and only once root has a key.
  --no-firewall            leave the firewall alone.
  --firewall-rollback MIN  turn the firewall off MIN minutes after this run
                           changes it, unless --confirm-firewall runs first.
  --confirm-firewall       cancel a pending rollback, and exit.
  --dot MODE               DNS over TLS: yes | opportunistic | no. Default yes,
                           falling back to opportunistic when 853 is filtered.
  --data-dir DIR           where swap, /tmp and container data go. Default:
                           /data when it is a mount point, else none.
  --swap SIZE              auto | none | a size such as 4G. Default auto.
  --mitigations-off LIST   CPU mitigations to turn off on the kernel command
                           line: srso, tsa (comma-separated). For hosts where
                           the operator has ruled the risk out; takes a reboot.
  --audit MODE             full | lean | off. Default lean: auditd records
                           logins, sudo and SSH authentication with no syscall
                           rules (every syscall rule slows every system call),
                           process accounting records each process at exit,
                           and an inotify watch logs changes to identity,
                           sudo, SSH and key files. full adds the syscall and
                           watch rules back. off loads no rules and adds
                           neither; it leaves what lean installed in place.
  --kernel MODE            keep | generic. generic replaces a Debian cloud
                           kernel, which is built without zswap. Default keep.
  --release-upgrade        move Debian oldstable to stable first.
  --openssh MODE           keep | backports. backports installs OpenSSH from
                           Debian's stable backports (10.6 on trixie), which
                           has the post-quantum hybrid key type
                           ssh-mldsa44-ed25519: host keys of that type, and
                           with --user-keypair an account key of it, used
                           first between the hosts. Unattended upgrades then
                           follow backports for it. Default keep.
  --cloud-init MODE        off | keep. off purges cloud-init and leaves
                           /etc/cloud/cloud-init.disabled, so a provider's seed
                           (a new instance-id, a panel's reset) cannot rewrite
                           the hostname, SSH, passwords or network again; the
                           network file it wrote last stays. keep leaves it
                           installed but out of the hostname and /etc/hosts.
                           Default off.
  --podstat                install PodUtils podstat (host telemetry: traffic,
                           CPU steal, PSI, disk latency, kernel stalls) at the
                           version and SHA-256 pinned in this file, and run its
                           daemon. vnstat stays.
  --podstat-canary MIN     with --podstat: run podstat's noisy-neighbor canary
                           (a <= 50 ms CPU, memory-latency and fsync probe, only
                           while the host is under 20% CPU) every MIN minutes,
                           from /etc/podstat/daemon.toml. Off by default.
  --containers LIST        docker,podman | docker | podman | none.
                           Default docker,podman.
  --incus                  install Incus (Zabbly packages) for ephemeral
                           instances: a size-capped btrfs pool, a NAT bridge
                           whose ACL keeps instances off the tailnet, the host
                           and private ranges, and `docker` and `eph` profiles.
  --incus-subnet CIDR      the bridge's address. Default 10.77.0.1/24.
  --incus-pool SIZE        auto | a size such as 40GiB. auto is 40% of the
                           filesystem it lives on, from 8 to 200 GiB.
  --incus-channel NAME     Zabbly channel: stable | lts-7.0. Default stable.
  --incus-admin-user       the account joins incus-admin, for a host whose
                           owner uses Incus as well.
  --tailscale-key FILE     join the tailnet with the auth key in FILE.
  --tailscale-tags LIST    tags to advertise when joining, e.g. tag:server.
  --no-exit-node           do not advertise this host as an exit node.
  --tailscale-ssh MODE     yes | no. Serve Tailscale SSH on the tailnet's port
                           22. Default yes. OpenSSH on --ssh-port works either
                           way, so `no` loses no access.
  --tailscale-build MODE   stock | ws. ws runs tailscaled and the CLI of
                           tailscale-ws (PodUtils/static-pkgs: Tailscale with
                           its DERP-over-WebSocket and receive-path patch
                           queue) over the stock package, which stays
                           installed and held: its unit, user and state are
                           kept, a drop-in swaps the binary, another gives
                           tailscaled CPUWeight=200, auto-update is off.
                           Refused while the apt package is newer than the
                           build's base. stock (default) removes all of it:
                           one run rolls a host back, same node and key, and
                           is refused when the package is older than the ws
                           build it would replace (it upgrades it first). A
                           swap that does not come back Running within 60 s
                           is rolled back by itself and fails the unit.
                           ⚠ A change restarts tailscaled, which ends every
                           Tailscale SSH session on the host (OpenSSH stays).
  --tailscale-ws VER=SHA256
                           the tailscale-ws release VER and the SHA-256 of its
                           tarball for this host's architecture. Default: the
                           pin in this file.
  --tailscale-ws-queue ID  the build's patch queue (its `other commit`): --check
                           and run compare the running daemon's version with it.
  --tailscale-ws-downgrade allow --tailscale-ws to name a build older than the
                           one running (refused otherwise).
  --tailscale-ws-knob KEY=VALUE
                           a knob of tailscale-ws in tailscaled's environment
                           (its README lists them), e.g.
                           TS_DERP_WS_REGIONS=901. Repeat for several.
  --artifact-file NAME=PATH
                           take artefact NAME from PATH (- for stdin) instead
                           of its release URL, still checked against its
                           pinned SHA-256: a local build with no release.
                           NAME: tailscale-ws. Not saved for --saved.
  --user-keypair           give the account its own ed25519 key, for reaching
                           the other hosts of a fleet.
  --peer-keys FILE         authorize these public keys for the account, from
                           tailnet addresses only. Lines this script added
                           before and FILE no longer holds are removed.
  --ssh-peers LIST         names of the other hosts (comma-separated). `ssh NAME`
                           then reaches NAME's OpenSSH on --ssh-port as the
                           account, over the tailnet.
  --ipv6 MODE              auto | keep | disable | enable. auto disables IPv6
                           when the host has no global IPv6 address or no IPv6
                           default route. Default auto.
  --reboot-time HH:MM      when unattended upgrades may reboot. Default 05:00.
  --only LIST              run only these units (comma-separated).
  --skip LIST              run every unit but these.
  --check                  report drift and change nothing; exit 1 on drift.
  --json                   write the final report as one JSON object.
  --saved                  add the arguments of the last successful apply on
                           this host, kept in /var/lib/host/args, before the
                           ones given. `--check --saved` asks whether the host
                           has drifted from what it was provisioned as.
  --facts                  print what this host is, as JSON, and exit.
  --list-units             print the unit names in run order, and exit.
  --version                print this file's contract version, and exit.
  -h, --help               this text.
USAGE
}

# ----------------------------------------------------------------- options --

OPT_HOSTNAME=''
OPT_USER=agent
OPT_NO_USER=0
OPT_USER_KEYS=''
OPT_REMOVE_OTHER_USERS=0
OPT_SSH_PORT=22
OPT_SSH_EXTRA_PORT=''
OPT_FIREWALL=1
OPT_FW_ROLLBACK=0
OPT_CONFIRM_FW=0
OPT_DOT=yes
OPT_DATA_DIR=auto
OPT_SWAP=auto
OPT_KERNEL=keep
OPT_CLOUD_INIT=off
OPT_OPENSSH=keep
OPT_MITIGATIONS_OFF=''
OPT_AUDIT=lean
OPT_RELEASE_UPGRADE=0
OPT_CONTAINERS=docker,podman
OPT_PODSTAT=0
OPT_PODSTAT_CANARY=''
OPT_TS_KEY=''
OPT_TS_TAGS=''
OPT_EXIT_NODE=1
OPT_TS_SSH=yes
OPT_TS_BUILD=stock
OPT_TS_WS=''
OPT_TS_WS_KNOBS=''
OPT_TS_WS_QUEUE=''
OPT_TS_WS_DOWNGRADE=0
TS_BUILD_FAIL=''
OPT_ARTIFACTS=''
OPT_INCUS=0
OPT_INCUS_SUBNET=10.77.0.1/24
OPT_INCUS_POOL=auto
OPT_INCUS_CHANNEL=stable
OPT_INCUS_ADMIN_USER=0
OPT_SSH_PASSWORD_LOGIN=no
OPT_USER_KEYPAIR=0
OPT_PEER_KEYS=''
OPT_SSH_PEERS=''
OPT_IPV6=auto
OPT_REBOOT_TIME=05:00
OPT_ONLY=''
OPT_SKIP=''
OPT_FACTS=0
MODE=apply
JSON=0

need_arg() { [ "$2" -ge 2 ] || die "$1 needs a value"; }

# The arguments that describe the host, kept after a successful apply so a later
# `--saved` run can repeat them. Mode, selection and the one-shot key are not
# part of what the host is, so they are not kept.
SAVED_ARGS=/var/lib/host/args
KEEP_ARGS=''
ka_saved=0
for ka in "$@"; do
  if [ "$ka" = --saved ]; then ka_saved=1; fi
done
if [ "$ka_saved" = 1 ]; then
  ka_rest=''
  for ka in "$@"; do [ "$ka" = --saved ] || ka_rest="$ka_rest $ka"; done
  [ -r "$SAVED_ARGS" ] || { printf 'host: [-] --saved: no %s; no apply has finished here
' "$SAVED_ARGS" >&2; exit 2; }
  # shellcheck disable=SC2046,SC2086
  set -- $(cat "$SAVED_ARGS") $ka_rest
fi
ka_skip=0
for ka in "$@"; do
  if [ "$ka_skip" = 1 ]; then ka_skip=0; continue; fi
  case $ka in
    --only|--skip|--tailscale-key|--artifact-file) ka_skip=1 ;;
    --check|--dry-run|--json|--facts|--saved|--confirm-firewall) ;;
    *) KEEP_ARGS="$KEEP_ARGS $ka" ;;
  esac
done

while [ $# -gt 0 ]; do
  case $1 in
    --hostname) need_arg "$1" $#; OPT_HOSTNAME=$2; shift ;;
    --user) need_arg "$1" $#; OPT_USER=$2; shift ;;
    --no-user) OPT_NO_USER=1 ;;
    --user-keys) need_arg "$1" $#; OPT_USER_KEYS=$2; shift ;;
    --remove-other-users) OPT_REMOVE_OTHER_USERS=1 ;;
    --ssh-port) need_arg "$1" $#; OPT_SSH_PORT=$2; shift ;;
    --ssh-extra-port) need_arg "$1" $#; OPT_SSH_EXTRA_PORT=$2; shift ;;
    --ssh-password-login) need_arg "$1" $#; OPT_SSH_PASSWORD_LOGIN=$2; shift ;;
    --no-firewall) OPT_FIREWALL=0 ;;
    --firewall-rollback) need_arg "$1" $#; OPT_FW_ROLLBACK=$2; shift ;;
    --confirm-firewall) OPT_CONFIRM_FW=1 ;;
    --dot) need_arg "$1" $#; OPT_DOT=$2; shift ;;
    --data-dir) need_arg "$1" $#; OPT_DATA_DIR=$2; shift ;;
    --swap) need_arg "$1" $#; OPT_SWAP=$2; shift ;;
    --kernel) need_arg "$1" $#; OPT_KERNEL=$2; shift ;;
    --podstat) OPT_PODSTAT=1 ;;
    --podstat-canary) need_arg "$1" $#; OPT_PODSTAT_CANARY=$2; shift ;;
    --cloud-init) need_arg "$1" $#; OPT_CLOUD_INIT=$2; shift ;;
    --openssh) need_arg "$1" $#; OPT_OPENSSH=$2; shift ;;
    --mitigations-off) need_arg "$1" $#; OPT_MITIGATIONS_OFF=$2; shift ;;
    --audit) need_arg "$1" $#; OPT_AUDIT=$2; shift ;;
    --release-upgrade) OPT_RELEASE_UPGRADE=1 ;;
    --containers) need_arg "$1" $#; OPT_CONTAINERS=$2; shift ;;
    --tailscale-key) need_arg "$1" $#; OPT_TS_KEY=$2; shift ;;
    --tailscale-tags) need_arg "$1" $#; OPT_TS_TAGS=$2; shift ;;
    --no-exit-node) OPT_EXIT_NODE=0 ;;
    --tailscale-ssh) need_arg "$1" $#; OPT_TS_SSH=$2; shift ;;
    --tailscale-build) need_arg "$1" $#; OPT_TS_BUILD=$2; shift ;;
    --tailscale-ws) need_arg "$1" $#; OPT_TS_WS=$2; shift ;;
    --tailscale-ws-knob) need_arg "$1" $#; OPT_TS_WS_KNOBS="$OPT_TS_WS_KNOBS $2"; shift ;;
    --tailscale-ws-queue) need_arg "$1" $#; OPT_TS_WS_QUEUE=$2; shift ;;
    --tailscale-ws-downgrade) OPT_TS_WS_DOWNGRADE=1 ;;
    --artifact-file) need_arg "$1" $#; OPT_ARTIFACTS="$OPT_ARTIFACTS $2"; shift ;;
    --incus) OPT_INCUS=1 ;;
    --incus-subnet) need_arg "$1" $#; OPT_INCUS_SUBNET=$2; shift ;;
    --incus-pool) need_arg "$1" $#; OPT_INCUS_POOL=$2; shift ;;
    --incus-channel) need_arg "$1" $#; OPT_INCUS_CHANNEL=$2; shift ;;
    --incus-admin-user) OPT_INCUS_ADMIN_USER=1 ;;
    --user-keypair) OPT_USER_KEYPAIR=1 ;;
    --peer-keys) need_arg "$1" $#; OPT_PEER_KEYS=$2; shift ;;
    --ssh-peers) need_arg "$1" $#; OPT_SSH_PEERS=$2; shift ;;
    --ipv6) need_arg "$1" $#; OPT_IPV6=$2; shift ;;
    --reboot-time) need_arg "$1" $#; OPT_REBOOT_TIME=$2; shift ;;
    --only) need_arg "$1" $#; OPT_ONLY=$2; shift ;;
    --skip) need_arg "$1" $#; OPT_SKIP=$2; shift ;;
    --check|--dry-run) MODE=check ;;
    --json) JSON=1 ;;
    --facts) OPT_FACTS=1 ;;
    --saved) ;;
    --list-units) for u in $ALL_UNITS; do printf '%s\n' "$u"; done; exit 0 ;;
    --version) printf '%s\n' "$VERSION"; exit 0 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; die "unknown option: $1" ;;
  esac
  shift
done

is_port() { case $1 in ''|*[!0-9]*) return 1 ;; esac; [ "$1" -ge 1 ] && [ "$1" -le 65535 ]; }
is_port "$OPT_SSH_PORT" || die "--ssh-port: not a port: $OPT_SSH_PORT"
if [ -n "$OPT_SSH_EXTRA_PORT" ]; then
  is_port "$OPT_SSH_EXTRA_PORT" || die "--ssh-extra-port: not a port: $OPT_SSH_EXTRA_PORT"
  [ "$OPT_SSH_EXTRA_PORT" != "$OPT_SSH_PORT" ] || OPT_SSH_EXTRA_PORT=''
fi
case $OPT_FW_ROLLBACK in ''|*[!0-9]*) die "--firewall-rollback takes minutes" ;; esac
case $OPT_DOT in yes|opportunistic|no) ;; *) die "--dot: yes | opportunistic | no" ;; esac
case $OPT_KERNEL in keep|generic) ;; *) die "--kernel: keep | generic" ;; esac
case $OPT_CLOUD_INIT in off|keep) ;; *) die "--cloud-init: off | keep" ;; esac
case $OPT_OPENSSH in keep|backports) ;; *) die "--openssh: keep | backports" ;; esac
case $OPT_SSH_PASSWORD_LOGIN in no|yes) ;; *) die "--ssh-password-login: no | yes" ;; esac
case $OPT_PODSTAT_CANARY in ''|[1-9]|[1-9][0-9]|[1-9][0-9][0-9]) ;; *) die "--podstat-canary takes minutes, 1 to 999" ;; esac
case $OPT_AUDIT in full|lean|off) ;; *) die "--audit: full | lean | off" ;; esac
for m in $(printf '%s' "$OPT_MITIGATIONS_OFF" | tr ',' ' '); do
  case $m in srso|tsa) ;; *) die "--mitigations-off: srso and tsa only, not $m" ;; esac
done
case $OPT_IPV6 in auto|keep|disable|enable) ;; *) die "--ipv6: auto | keep | disable | enable" ;; esac
case $OPT_TS_SSH in yes|no) ;; *) die "--tailscale-ssh: yes | no" ;; esac
case $OPT_TS_BUILD in stock|ws) ;; *) die "--tailscale-build: stock | ws" ;; esac
if [ -n "$OPT_TS_WS" ]; then
  case ${OPT_TS_WS%%=*} in ''|*[!0-9.]*|.*|*.) die "--tailscale-ws: VER=SHA256, VER like 1.106.4.4" ;; esac
  case ${OPT_TS_WS#*=} in
    ????????????????????????????????????????????????????????????????) ;;
    *) die "--tailscale-ws: VER=SHA256, SHA256 64 hex digits" ;;
  esac
  case ${OPT_TS_WS#*=} in *[!0-9a-f]*) die "--tailscale-ws: SHA256 in lowercase hex" ;; esac
fi
for kv in $OPT_TS_WS_KNOBS; do
  case ${kv%%=*} in
    TS_DERP_WS_REGIONS|TS_DERP_WRITE_QUEUE_DEPTH|TS_PREFER_DERP_REGION|TS_DEBUG_UDP_RECV_RING_MB|\
    TS_DEBUG_UDP_RX_STATS|TS_DEBUG_NETSTACK_TCP_RX_BUF_MB|TS_DEBUG_NETSTACK_TCP_RX_BUF_MAX_MB|\
    TS_DEBUG_UDP_SPREAD_SOCKETS|TS_DEBUG_UDP_SPREAD_REORDER_US|TS_DEBUG_UDP_SPREAD_REORDER_PKTS|\
    TS_DEBUG_NETSTACK_TCP_STATS|TS_DERP_WS_FALLBACK|TS_DERP_WS_FALLBACK_WINDOW|\
    TS_DERP_WS_FALLBACK_RTT_FACTOR|TS_DERP_WS_FALLBACK_RTT_MS|TS_DERP_WS_FALLBACK_BAD) ;;
    *) die "--tailscale-ws-knob: not a knob of tailscale-ws: ${kv%%=*}" ;;
  esac
  case $kv in *=) die "--tailscale-ws-knob: $kv has no value" ;; esac
  case ${kv#*=} in *[!A-Za-z0-9.,]*) die "--tailscale-ws-knob: $kv: letters, digits, dots and commas only" ;; esac
done
case $OPT_TS_WS_QUEUE in ''|????????????????????????????????????????) ;; *) die "--tailscale-ws-queue: the 40-hex patch queue id" ;; esac
case $OPT_TS_WS_QUEUE in *[!0-9a-f]*) die "--tailscale-ws-queue: lowercase hex" ;; esac
af_stdin=0
for kv in $OPT_ARTIFACTS; do
  case ${kv%%=*} in tailscale-ws) ;; *) die "--artifact-file: unknown artefact ${kv%%=*} (tailscale-ws)" ;; esac
  case $kv in *=) die "--artifact-file: $kv names no file" ;; *=-) af_stdin=$((af_stdin + 1)) ;; esac
done
[ "$af_stdin" -le 1 ] || die "--artifact-file: only one artefact can come from stdin"
case $OPT_INCUS_SUBNET in [0-9]*.[0-9]*.[0-9]*.[0-9]*/[0-9]*) ;; *) die "--incus-subnet: an address with its prefix, e.g. 10.77.1.1/24" ;; esac
case $OPT_INCUS_POOL in auto|[0-9]*GiB) ;; *) die "--incus-pool: auto or a size in GiB, e.g. 40GiB" ;; esac
case $OPT_INCUS_CHANNEL in stable|lts-7.0|lts-6.0) ;; *) die "--incus-channel: stable | lts-7.0 | lts-6.0" ;; esac
case $OPT_SSH_PEERS in *[!a-z0-9.,-]*) die "--ssh-peers: host names separated by commas" ;; esac
case $OPT_REBOOT_TIME in [0-2][0-9]:[0-5][0-9]) ;; *) die "--reboot-time takes HH:MM" ;; esac
case $OPT_USER in ''|*[!a-z0-9_-]*|[!a-z_]*) die "--user: not a portable account name: $OPT_USER" ;; esac
if [ -n "$OPT_HOSTNAME" ]; then
  case $OPT_HOSTNAME in *[!a-z0-9-]*|-*|*-) die "--hostname: lowercase letters, digits and inner hyphens only" ;; esac
  [ "${#OPT_HOSTNAME}" -le 63 ] || die "--hostname: longer than 63 characters"
fi
for u in $(printf '%s' "$OPT_ONLY,$OPT_SKIP" | tr ',' ' '); do
  case " $ALL_UNITS " in *" $u "*) ;; *) die "no such unit: $u (see --list-units)" ;; esac
done

in_list() { case ",$2," in *",$1,"*) return 0 ;; esac; return 1; }

# ------------------------------------------------------------ firewall undo --

if [ "$OPT_CONFIRM_FW" = 1 ]; then
  [ "$(id -u)" = 0 ] || die "run as root"
  if systemctl is-active --quiet host-firewall-rollback.timer 2>/dev/null; then
    systemctl stop host-firewall-rollback.timer
    say "firewall rollback cancelled"
  else
    say "no firewall rollback was pending"
  fi
  exit 0
fi

# ------------------------------------------------------------------- facts --

# Read in a subshell so os-release cannot overwrite this script's own variables
# (it defines VERSION).
# shellcheck disable=SC1091
os_field() { (. /etc/os-release && eval "printf '%s' \"\${$1:-}\""); }

read_facts() {
  [ -r /etc/os-release ] || die "no /etc/os-release"
  OS_ID=$(os_field ID)
  OS_LIKE=$(os_field ID_LIKE)
  OS_VER=$(os_field VERSION_ID)
  OS_CODENAME=$(os_field VERSION_CODENAME)
  OS_PRETTY=$(os_field PRETTY_NAME)
  ARCH=$(dpkg --print-architecture 2>/dev/null || uname -m)
  KERNEL=$(uname -r)
  MEM_MB=$(awk '/^MemTotal:/ {print int($2 / 1024)}' /proc/meminfo)
  # RAM to the nearest 256 MiB, for the settings scaled by it: MemTotal moves by
  # a few MiB between kernels, and a setting derived from the exact figure
  # would be rewritten after every kernel update.
  MEM_R=$(( (MEM_MB + 128) / 256 * 256 ))
  [ "$MEM_R" -gt 0 ] || MEM_R=256
  NCPU=$(nproc)
  VIRT=$(systemd-detect-virt 2>/dev/null || true)
  [ -n "$VIRT" ] || VIRT=none
  if [ -c /dev/kvm ]; then KVM=1; else KVM=0; fi
  DEF_IF=$(ip -4 route show default 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "dev") {print $(i + 1); exit}}')
  if ip -6 addr show scope global 2>/dev/null | grep -q 'inet6' && ip -6 route show default 2>/dev/null | grep -q .; then
    HAS_V6=1
  else
    HAS_V6=0
  fi
  if ip -6 route show default 2>/dev/null | grep -q 'proto ra'; then V6_FROM_RA=1; else V6_FROM_RA=0; fi
  V6_RA_IF=$(ip -6 route show default proto ra 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "dev") {print $(i + 1); exit}}')
  if [ "$(cat /proc/sys/net/ipv6/conf/all/disable_ipv6 2>/dev/null || echo 0)" = 1 ]; then V6_OFF=1; else V6_OFF=0; fi
  case $OPT_DATA_DIR in
    auto) if mountpoint -q /data 2>/dev/null; then DATA_DIR=/data; else DATA_DIR=''; fi ;;
    none) DATA_DIR='' ;;
    *) DATA_DIR=$OPT_DATA_DIR ;;
  esac
  ROOT_SIZE_MB=$(df -Pm / | awk 'NR == 2 {print $2}')
  SWAP_FS=${DATA_DIR:-/}
  SWAP_FS_FREE_MB=$(df -Pm "$SWAP_FS" | awk 'NR == 2 {print $4}')
}

json_str() { printf '"%s"' "$(printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g; s/	/\\t/g')"; }

facts_json() {
  printf '{"hostname":%s,"os_id":%s,"os_version":%s,"os_codename":%s,"os_pretty":%s,' \
    "$(json_str "$(hostname)")" "$(json_str "$OS_ID")" "$(json_str "$OS_VER")" \
    "$(json_str "$OS_CODENAME")" "$(json_str "$OS_PRETTY")"
  printf '"arch":%s,"kernel":%s,"cpus":%s,"mem_mb":%s,"virt":%s,"kvm":%s,' \
    "$(json_str "$ARCH")" "$(json_str "$KERNEL")" "$NCPU" "$MEM_MB" "$(json_str "$VIRT")" \
    "$(if [ "$KVM" = 1 ]; then echo true; else echo false; fi)"
  printf '"root_mb":%s,"data_dir":%s,"default_if":%s,"ipv6_global":%s,"swap_mb":%s,' \
    "$ROOT_SIZE_MB" "$(json_str "$DATA_DIR")" "$(json_str "$DEF_IF")" \
    "$(if [ "$HAS_V6" = 1 ]; then echo true; else echo false; fi)" \
    "$(awk 'NR > 1 {s += $3} END {print int(s / 1024)}' /proc/swaps)"
  printf '"zswap":%s,"zswap_compressor":%s}\n' \
    "$(if [ -d /sys/module/zswap ]; then echo true; else echo false; fi)" \
    "$(json_str "$(cat /sys/module/zswap/parameters/compressor 2>/dev/null || true)")"
}

[ -r /etc/os-release ] || die "no /etc/os-release"
read_facts

if [ "$OPT_FACTS" = 1 ]; then
  facts_json
  exit 0
fi

[ "$(id -u)" = 0 ] || die "run as root; this script changes system state and has no rootless mode"
case $OS_ID in
  debian|ubuntu) ;;
  *) case " $OS_LIKE " in
       *" debian "*) die "$OS_ID is Debian-like but not Debian or Ubuntu; not converged by this script" ;;
       *) die "only Debian and Ubuntu are converged by this script (found ${OS_ID:-unknown})" ;;
     esac ;;
esac
[ -d /run/systemd/system ] || die "PID 1 is not systemd"
command -v apt-get >/dev/null 2>&1 || die "no apt-get"
[ -n "$OS_CODENAME" ] || die "/etc/os-release names no VERSION_CODENAME"

RUN_ID=$(date -u +%Y%m%dT%H%M%SZ)
RUN_DIR=$STATE_DIR/run.$$
mkdir -p "$STATE_DIR" "$RUN_DIR"
RESULTS_FILE=$RUN_DIR/results
REBOOT_FILE=$RUN_DIR/reboot
: > "$RESULTS_FILE"
: > "$REBOOT_FILE"
trap 'rm -rf "$RUN_DIR"' EXIT

# An artefact given as `--artifact-file NAME=-` is read from stdin now, once,
# into the run directory; the unit that uses it checks its SHA-256 there.
for kv in $OPT_ARTIFACTS; do
  case $kv in *=-) umask 077; cat > "$RUN_DIR/artifact.${kv%%=*}"; umask 022 ;; esac
done
# artifact_file NAME: the file given for NAME, or nothing.
artifact_file() {
  for af_kv in $OPT_ARTIFACTS; do
    [ "${af_kv%%=*}" = "$1" ] || continue
    if [ "${af_kv#*=}" = - ]; then printf '%s' "$RUN_DIR/artifact.$1"; else printf '%s' "${af_kv#*=}"; fi
    return 0
  done
}

export DEBIAN_FRONTEND=noninteractive APT_LISTCHANGES_FRONTEND=none
export NEEDRESTART_MODE=a NEEDRESTART_SUSPEND=1 UCF_FORCE_CONFFOLD=1

say "host.sh $VERSION on $OS_PRETTY, kernel $KERNEL, ${NCPU} CPU, ${MEM_MB} MiB, virt $VIRT, mode $MODE"

# ---------------------------------------------------------- unit machinery --

UNIT=''
UNIT_CHANGED=0
UNIT_NOTE=''
PUT_CHANGED=0

note() { UNIT_NOTE="${UNIT_NOTE:+$UNIT_NOTE; }$*"; }
changed() { UNIT_CHANGED=1; if [ $# -gt 0 ]; then note "$*"; fi; }
record() { printf '%s\t%s\t%s\n' "$1" "$2" "$3" >> "$RESULTS_FILE"; }
need_reboot() { printf '%s: %s\n' "$UNIT" "$*" >> "$REBOOT_FILE"; }
finish_unit() {
  if [ "$UNIT_CHANGED" = 1 ]; then
    if [ "$MODE" = apply ]; then record "$UNIT" changed "$UNIT_NOTE"; else record "$UNIT" drift "$UNIT_NOTE"; fi
  else
    record "$UNIT" ok "$UNIT_NOTE"
  fi
}
skip_unit() { record "$UNIT" skipped "$*"; }
fail_unit() { record "$UNIT" failed "${UNIT_NOTE:+$UNIT_NOTE; }$*"; warn "$UNIT: $*"; return 1; }

unit_selected() {
  if [ -n "$OPT_ONLY" ] && ! in_list "$1" "$OPT_ONLY"; then return 1; fi
  if [ -n "$OPT_SKIP" ] && in_list "$1" "$OPT_SKIP"; then return 1; fi
  return 0
}

# Each unit runs in its own subshell with errexit on, so one unit's failure is
# recorded and the next unit still runs. ⚠ errexit is OFF inside any function
# called from an if, a || or a &&, so the subshell is started as a plain command.
run_unit() {
  UNIT=$1
  unit_selected "$UNIT" || return 0
  say "[$UNIT]"
  ru_before=$(wc -l < "$RESULTS_FILE")
  UNIT_CHANGED=0
  UNIT_NOTE=''
  set +e
  (
    set -e
    dispatch "$UNIT"
  )
  ru_rc=$?
  set -e
  ru_after=$(wc -l < "$RESULTS_FILE")
  if [ "$ru_after" -eq "$ru_before" ]; then
    if [ "$ru_rc" -ne 0 ]; then
      record "$UNIT" failed "stopped with exit $ru_rc (see the log above)"
    else
      record "$UNIT" failed "the unit wrote no result"
    fi
  fi
}

run() {
  if [ "$MODE" != apply ]; then
    step "would run: $*"
    return 0
  fi
  step "+ $*"
  # A command's own output is log, not report: stdout carries only the report.
  "$@" >&2 || {
    run_rc=$?
    warn "exit $run_rc from: $*"
    return "$run_rc"
  }
}

backup() {
  [ -e "$1" ] || [ -L "$1" ] || return 0
  bk=$BACKUP_DIR/$(printf '%s' "$1" | sed 's|^/||; s|/|_|g').$RUN_ID
  [ -e "$bk" ] && return 0
  mkdir -p "$BACKUP_DIR"
  chmod 700 "$BACKUP_DIR"
  cp -a "$1" "$bk"
}

# put_file DEST MODE [OWNER] < content
# Writes only when the bytes, the mode or the owner differ, by renaming a new
# file over the target: never `>` into a path, which follows a symlink someone
# else put there (#47, defect 1). Sets PUT_CHANGED to 1 or 0.
put_file() {
  pf_dest=$1
  pf_mode=$2
  pf_owner=${3:-root:root}
  pf_tmp=$(mktemp "$RUN_DIR/put.XXXXXX")
  cat > "$pf_tmp"
  if [ -f "$pf_dest" ] && [ ! -L "$pf_dest" ] && cmp -s "$pf_tmp" "$pf_dest" \
     && [ "$(stat -c '%a %U:%G' "$pf_dest")" = "$pf_mode $pf_owner" ]; then
    rm -f "$pf_tmp"
    PUT_CHANGED=0
    return 0
  fi
  PUT_CHANGED=1
  changed "write $pf_dest"
  if [ "$MODE" != apply ]; then
    rm -f "$pf_tmp"
    return 0
  fi
  backup "$pf_dest"
  mkdir -p "$(dirname "$pf_dest")"
  chmod "$pf_mode" "$pf_tmp"
  chown "$pf_owner" "$pf_tmp"
  mv -f "$pf_tmp" "$pf_dest"
}

remove_file() {
  if [ -e "$1" ] || [ -L "$1" ]; then
    changed "remove $1"
    if [ "$MODE" = apply ]; then
      backup "$1"
      rm -f "$1"
    fi
  fi
}

# conf_set FILE SEP KEY VALUE [KEY VALUE ...] > new content
# Sets each KEY to VALUE in a key/value file: the first line naming the key,
# commented or not, is replaced; later live lines naming it are dropped; a key
# not found is appended.
conf_set() {
  cs_file=$1
  cs_sep=$2
  shift 2
  cs_tmp=$(mktemp "$RUN_DIR/conf.XXXXXX")
  if [ -f "$cs_file" ]; then cat "$cs_file" > "$cs_tmp"; fi
  while [ $# -ge 2 ]; do
    awk -v k="$1" -v v="$2" -v s="$cs_sep" '
      {
        t = $0; live = 1
        if (match(t, /^[ \t]*[;#][ \t]*/)) { live = 0; t = substr(t, RLENGTH + 1) }
        else { sub(/^[ \t]*/, "", t) }
        named = (index(t, k) == 1 && (length(t) == length(k) || substr(t, length(k) + 1, 1) ~ /[ \t=]/))
        if (named && !done) { print k s v; done = 1; next }
        if (named && live) next
        print
      }
      END { if (!done) print k s v }' "$cs_tmp" > "$cs_tmp.new"
    mv -f "$cs_tmp.new" "$cs_tmp"
    shift 2
  done
  cat "$cs_tmp"
  rm -f "$cs_tmp"
}

pkg_installed() {
  [ "$(dpkg-query -W -f='${db:Status-Status}' "$1" 2>/dev/null || true)" = installed ]
}

apt_get() {
  run apt-get -y -q -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold \
    -o Dpkg::Lock::Timeout=600 "$@"
}

apt_update() {
  if [ -f "$RUN_DIR/apt-updated" ] && [ "${1:-}" != force ]; then return 0; fi
  if [ "$MODE" != apply ]; then return 0; fi
  apt_get update
  : > "$RUN_DIR/apt-updated"
}

apt_install() {
  ai_missing=''
  ai_present=''
  for ai_p in "$@"; do
    if pkg_installed "$ai_p"; then ai_present="$ai_present $ai_p"; else ai_missing="$ai_missing $ai_p"; fi
  done
  # ⛔ A package this script relies on is marked manual even when it was already
  # there. One that came in as a dependency (openssh-server under a task-*
  # metapackage) is otherwise removed by the next autoremove, and unattended
  # upgrades autoremove every night.
  if [ -n "$ai_present" ]; then
    # shellcheck disable=SC2086
    ai_auto=$(apt-mark showauto $ai_present 2>/dev/null | tr '\n' ' ')
    if [ -n "${ai_auto% }" ]; then
      changed "mark manual: ${ai_auto% }"
      # shellcheck disable=SC2086
      run apt-mark manual $ai_auto >/dev/null
    fi
  fi
  [ -n "$ai_missing" ] || return 0
  changed "install$ai_missing"
  apt_update
  # shellcheck disable=SC2086
  apt_get install --no-install-recommends $ai_missing
}

apt_purge() {
  ap_present=''
  for ap_p in "$@"; do
    pkg_installed "$ap_p" && ap_present="$ap_present $ap_p"
  done
  [ -n "$ap_present" ] || return 0
  changed "purge$ap_present"
  # shellcheck disable=SC2086
  apt_get purge $ap_present
}

svc_enable_now() {
  for se_u in "$@"; do
    if ! systemctl is-enabled --quiet "$se_u" 2>/dev/null; then
      changed "enable $se_u"
      run systemctl enable "$se_u"
    fi
    if ! systemctl is-active --quiet "$se_u" 2>/dev/null; then
      changed "start $se_u"
      run systemctl start "$se_u"
    fi
  done
}

daemon_reload() { run systemctl daemon-reload; }

mib() { printf '%sM' "$1"; }

# --------------------------------------------------------------- the units --

# sources: apt over https, deb822 for Debian.
debian_sources() {
  cat <<EOF
# Written by host.sh (unit sources).
Types: deb
URIs: https://deb.debian.org/debian
Suites: $1 $1-updates
Components: main non-free-firmware
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg

Types: deb
URIs: https://security.debian.org/debian-security
Suites: $1-security
Components: main non-free-firmware
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg
EOF
}

unit_sources() {
  # apt carries https itself since 1.5; only the CA bundle is needed first.
  if ! pkg_installed ca-certificates; then
    apt_install ca-certificates
  fi
  case $OS_ID in
    debian)
      debian_sources "$OS_CODENAME" > "$RUN_DIR/debian.sources"
      put_file /etc/apt/sources.list.d/debian.sources 644 < "$RUN_DIR/debian.sources"
      if [ -f /etc/apt/sources.list ] && grep -Eq '^[[:space:]]*deb' /etc/apt/sources.list; then
        put_file /etc/apt/sources.list 644 <<'EOF'
# host.sh: the sources live in /etc/apt/sources.list.d/debian.sources
EOF
      fi
      ;;
    ubuntu)
      if [ -f /etc/apt/sources.list.d/ubuntu.sources ] && grep -q 'http://' /etc/apt/sources.list.d/ubuntu.sources; then
        sed 's|http://\([a-z.]*\)archive.ubuntu.com|https://\1archive.ubuntu.com|g; s|http://security.ubuntu.com|https://security.ubuntu.com|g' \
          /etc/apt/sources.list.d/ubuntu.sources > "$RUN_DIR/ubuntu.sources"
        put_file /etc/apt/sources.list.d/ubuntu.sources 644 < "$RUN_DIR/ubuntu.sources"
      else
        note "Ubuntu sources kept as they are"
      fi
      ;;
  esac
  if [ "$UNIT_CHANGED" = 1 ]; then apt_update force; fi
  finish_unit
}

unit_release() {
  if [ "$OPT_RELEASE_UPGRADE" != 1 ]; then skip_unit "not asked for (--release-upgrade)"; return 0; fi
  if [ "$OS_ID" != debian ]; then skip_unit "Debian only; Ubuntu moves with do-release-upgrade"; return 0; fi
  case $OS_CODENAME in
    bullseye) rl_to=bookworm ;;
    bookworm) rl_to=trixie ;;
    trixie) note "already on stable (trixie)"; finish_unit; return 0 ;;
    *) skip_unit "no upgrade path known from $OS_CODENAME"; return 0 ;;
  esac
  changed "$OS_CODENAME -> $rl_to"
  # First the newest packages of the release being left: the trixie notes ask
  # for openssh >= 1:9.2p1-2+deb12u7 before a remote upgrade.
  apt_update
  apt_get full-upgrade
  debian_sources "$rl_to" > "$RUN_DIR/debian.sources"
  put_file /etc/apt/sources.list.d/debian.sources 644 < "$RUN_DIR/debian.sources"
  if [ -f /etc/apt/sources.list ] && grep -Eq '^[[:space:]]*deb' /etc/apt/sources.list; then
    put_file /etc/apt/sources.list 644 <<'EOF'
# host.sh: the sources live in /etc/apt/sources.list.d/debian.sources
EOF
  fi
  apt_update force
  # The order the Debian release notes give: the minimal upgrade, then the full one.
  apt_get upgrade --without-new-pkgs
  apt_get full-upgrade
  need_reboot "release upgrade $OS_CODENAME -> $rl_to"
  finish_unit
}

unit_upgrade() {
  apt_update
  up_n=$(apt-get -s -o Debug::NoLocking=1 full-upgrade 2>/dev/null | grep -c '^Inst ' || true)
  if [ "${up_n:-0}" -gt 0 ]; then
    changed "$up_n packages to upgrade"
    apt_get full-upgrade
  fi
  up_newest=$(find /boot -maxdepth 1 -name 'vmlinuz-*' 2>/dev/null | sed 's|^/boot/vmlinuz-||' | sort -V | tail -n 1)
  if [ -n "$up_newest" ] && [ "$up_newest" != "$KERNEL" ]; then
    need_reboot "kernel $up_newest installed, $KERNEL running"
  elif [ -f /run/reboot-required ]; then
    need_reboot "/run/reboot-required is present"
  fi
  finish_unit
}

# Kernel parameters that turn CPU mitigations off, by the name the flag takes.
# ⚠ Measured on an AMD Zen 5 guest, where the hypervisor hides the CPU bits that
# would tell Debian's kernel it is not affected: a system call 6x faster, fork,
# exec and page faults 2-3x (ToolKit HOST-10). Only on the operator's word.
mitigation_param() {
  case $1 in
    srso) printf 'spec_rstack_overflow=off' ;;
    tsa) printf 'tsa=off' ;;
  esac
}

unit_kernel() {
  km_file=/etc/default/grub.d/61-mitigations.cfg
  km_params=''
  for km_m in $(printf '%s' "$OPT_MITIGATIONS_OFF" | tr ',' ' '); do
    km_params="${km_params:+$km_params }$(mitigation_param "$km_m")"
  done
  if [ -n "$km_params" ]; then
    # The $GRUB_... is for grub-mkconfig to expand, not this shell.
    # shellcheck disable=SC2016
    printf '# Written by host.sh (unit kernel): the operator turned these CPU mitigations off.\nGRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT %s"\n' "$km_params" > "$RUN_DIR/mitigations.cfg"
    put_file "$km_file" 644 < "$RUN_DIR/mitigations.cfg"
    if [ "$PUT_CHANGED" = 1 ] && command -v update-grub >/dev/null 2>&1; then run update-grub; fi
    for km_p in $km_params; do
      grep -qw -- "$km_p" /proc/cmdline || need_reboot "boot with $km_p"
    done
    note "mitigations off: $km_params"
  elif [ -f "$km_file" ]; then
    remove_file "$km_file"
    if command -v update-grub >/dev/null 2>&1; then run update-grub; fi
    need_reboot "boot with the CPU mitigations back on"
  fi
  if [ "$OPT_KERNEL" != generic ]; then finish_unit; return 0; fi
  if [ "$OS_ID" != debian ]; then note "--kernel generic is Debian only"; finish_unit; return 0; fi
  apt_install "linux-image-$ARCH"
  kn_purge=''
  for kn_p in $(dpkg-query -W -f='${Package} ${db:Status-Status}\n' 'linux-image-*cloud*' 'linux-headers-*cloud*' 2>/dev/null | awk '$2 == "installed" {print $1}'); do
    [ "$kn_p" = "linux-image-$KERNEL" ] && continue
    kn_purge="$kn_purge $kn_p"
  done
  if [ -n "$kn_purge" ]; then
    # shellcheck disable=SC2086
    apt_purge $kn_purge
  fi
  case $KERNEL in
    *-cloud-*) need_reboot "boot the generic kernel (running $KERNEL)"; note "running the cloud kernel until the reboot" ;;
  esac
  finish_unit
}

BASE_PACKAGES='ca-certificates curl wget gnupg sudo git jq unzip zip xz-utils zstd bzip2 rsync tmux less vim-tiny nano htop lsof strace psmisc procps iproute2 iputils-ping bind9-dnsutils netcat-openbsd ethtool file tree ncdu bash-completion build-essential pkg-config python3 time acl dbus-user-session logrotate needrestart'

unit_packages() {
  # shellcheck disable=SC2086
  apt_install $BASE_PACKAGES
  finish_unit
}

unit_timezone() {
  tz_cur=$(readlink /etc/localtime 2>/dev/null || true)
  case $tz_cur in
    */zoneinfo/UTC|*/zoneinfo/Etc/UTC) ;;
    *)
      changed "timezone ${tz_cur##*/zoneinfo/} -> UTC"
      apt_install tzdata
      if [ "$MODE" = apply ]; then
        timedatectl set-timezone Etc/UTC 2>/dev/null || ln -sfn /usr/share/zoneinfo/Etc/UTC /etc/localtime
      fi
      ;;
  esac
  if [ -f /etc/timezone ] && [ "$(cat /etc/timezone)" != Etc/UTC ]; then
    put_file /etc/timezone 644 <<'EOF'
Etc/UTC
EOF
  fi
  if timedatectl show -p LocalRTC --value 2>/dev/null | grep -qx yes; then
    changed "hardware clock to UTC"
    run timedatectl set-local-rtc 0
  fi
  finish_unit
}

# openssh: with --openssh backports, OpenSSH from Debian's stable backports. It is
# the first OpenSSH with the post-quantum hybrid signature key ssh-mldsa44-ed25519
# (ML-DSA-44 with Ed25519), so host keys and account keys can be post-quantum,
# not only the key exchange (mlkem768x25519-sha256, which unit ssh puts first).
# Its package makes the host key of the new type; this unit checks that it did.
# It runs before unit account, which makes the account's key with this ssh-keygen.
BACKPORTS_SOURCES=/etc/apt/sources.list.d/debian-backports.sources
openssh_pq() { ssh -Q key 2>/dev/null | grep -qx 'ssh-mldsa44-ed25519'; }
# ssh-mldsa87-p384 (ML-DSA-87 with ECDSA P-384, the CNSA 2.0 pair): in OpenSSH
# since December 2026 (draft-ietf-sshm-composite-sigs), off by default there. Where
# the installed OpenSSH has it, host.sh makes host and account keys of it, has
# sshd load and accept it, and lists it first for the peers.
openssh_pq87() { ssh -Q key 2>/dev/null | grep -qx 'ssh-mldsa87-p384'; }
unit_openssh() {
  if [ "$OPT_OPENSSH" != backports ]; then
    if [ -f "$BACKPORTS_SOURCES" ]; then note "backports source left in place"; fi
    finish_unit; return 0
  fi
  if [ "$OS_ID" != debian ] || [ -z "$OS_CODENAME" ]; then note "--openssh backports is Debian only"; finish_unit; return 0; fi
  put_file "$BACKPORTS_SOURCES" 644 <<EOF
# Written by host.sh (unit openssh, --openssh backports). Backports are pinned
# below the stable release by apt: only what is installed from them on purpose,
# OpenSSH, comes from them.
Types: deb
URIs: https://deb.debian.org/debian
Suites: ${OS_CODENAME}-backports
Components: main
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg
EOF
  [ "$PUT_CHANGED" = 1 ] && apt_update force
  os_v=$(dpkg-query -W -f='${Version}' openssh-server 2>/dev/null || true)
  case $os_v in
    *~bpo*) ;;
    *)
      changed "install OpenSSH from ${OS_CODENAME}-backports (was ${os_v:-none})"
      apt_update
      apt_get install -t "${OS_CODENAME}-backports" openssh-server openssh-client openssh-sftp-server
      ;;
  esac
  if [ "$MODE" = apply ]; then
    openssh_pq || fail_unit "OpenSSH $(ssh -V 2>&1) has no ssh-mldsa44-ed25519 key type"
    if [ ! -s /etc/ssh/ssh_host_mldsa44_ed25519_key ]; then
      changed "make the host key ssh-mldsa44-ed25519"
      run ssh-keygen -A
    fi
    [ -s /etc/ssh/ssh_host_mldsa44_ed25519_key ] || fail_unit "no ssh-mldsa44-ed25519 host key after ssh-keygen -A"
    if openssh_pq87 && [ ! -s /etc/ssh/ssh_host_mldsa87_p384_key ]; then
      changed "make the host key ssh-mldsa87-p384"
      run ssh-keygen -q -t mldsa87-p384 -N '' -C "root@${OPT_HOSTNAME:-$(hostname)}" -f /etc/ssh/ssh_host_mldsa87_p384_key
    fi
    note "$(ssh -V 2>&1 | cut -d, -f1), host key ssh-mldsa44-ed25519"
  fi
  finish_unit
}

# cloudinit: a provider's cloud-init seed is read again whenever its
# instance-id changes (a Proxmox panel regenerates the seed on any edit), and
# its user-data outranks anything in cloud.cfg.d: it resets the hostname and
# /etc/hosts, regenerates the SSH host keys, sets the root password, turns
# password login back on and re-renders the network. Only a cloud-init that
# does not run is safe. Purging eject (unit cleanup) takes cloud-init with it
# on Debian, so under keep, cleanup leaves eject alone.
unit_cloudinit() {
  ci_cfg=/etc/cloud/cloud.cfg.d/99-host.cfg
  if [ "$OPT_CLOUD_INIT" = off ]; then
    ci_had=0
    if pkg_installed cloud-init || [ -d /etc/cloud ]; then ci_had=1; fi
    # The netplan or ifupdown file it rendered is not the package's, and stays.
    apt_purge cloud-init
    if [ "$ci_had" = 0 ]; then
      note "no cloud-init"
      finish_unit
      return 0
    fi
    # Honoured by cloud-init's systemd generator: a cloud-init that comes back
    # with a package stays off until this file is removed.
    put_file /etc/cloud/cloud-init.disabled 644 <<'EOF'
# Written by host.sh (unit cloudinit, --cloud-init off): cloud-init does not run
# on this host. host.sh owns the hostname, SSH, accounts and the resolver.
EOF
    put_file "$ci_cfg" 644 <<'EOF'
# Written by host.sh (unit cloudinit). cloud-init is off (cloud-init.disabled);
# should it run anyway, it leaves the hostname, /etc/hosts and the network alone.
preserve_hostname: true
manage_etc_hosts: false
network:
  config: disabled
EOF
    note "off"
  else
    if [ -d /etc/cloud ]; then
      remove_file /etc/cloud/cloud-init.disabled
      put_file "$ci_cfg" 644 <<'EOF'
# Written by host.sh (unit cloudinit, --cloud-init keep): the hostname and
# /etc/hosts belong to host.sh, so cloud-init leaves both alone on later boots.
preserve_hostname: true
manage_etc_hosts: false
EOF
    fi
    note "kept"
  fi
  finish_unit
}

unit_hostname() {
  if [ -z "$OPT_HOSTNAME" ]; then skip_unit "no --hostname"; return 0; fi
  hn_static=$(cat /etc/hostname 2>/dev/null || true)
  [ -f "$STATE_DIR/original-hostname" ] || printf '%s\n' "$hn_static" > "$STATE_DIR/original-hostname"
  hn_old=$(cat "$STATE_DIR/original-hostname")
  if [ "$hn_static" != "$OPT_HOSTNAME" ] || [ "$(hostname)" != "$OPT_HOSTNAME" ]; then
    changed "hostname $hn_static -> $OPT_HOSTNAME"
    run hostnamectl set-hostname "$OPT_HOSTNAME"
  fi
  # /etc/hosts: drop the old name wherever it appears, keep everything else, and
  # map the new name on 127.0.1.1, the Debian convention for a host without a
  # fixed address in DNS.
  awk -v new="$OPT_HOSTNAME" -v old="$hn_old" '
    /^[ \t]*#/ || NF == 0 { print; next }
    $1 == "127.0.1.1" { next }
    {
      line = $1; kept = 0
      for (i = 2; i <= NF; i++) {
        if ($i ~ /^#/) { for (j = i; j <= NF; j++) line = line " " $j; break }
        if (old != "" && old != new && ($i == old || index($i, old ".") == 1)) continue
        line = line " " $i; kept++
      }
      if (kept > 0) print line
      if ($1 == "127.0.0.1" && !done) { print "127.0.1.1 " new; done = 1 }
    }
    END { if (!done) print "127.0.1.1 " new }' /etc/hosts > "$RUN_DIR/hosts"
  put_file /etc/hosts 644 < "$RUN_DIR/hosts"
  finish_unit
}

unit_account() {
  if [ "$OPT_NO_USER" = 1 ]; then skip_unit "--no-user"; return 0; fi
  ac_u=$OPT_USER
  if [ "$OPT_REMOVE_OTHER_USERS" = 1 ]; then
    awk -F: -v keep="$ac_u" '$3 >= 1000 && $3 < 60000 && $1 != keep {print $1}' /etc/passwd > "$RUN_DIR/others"
    while IFS= read -r ac_o; do
      changed "remove account $ac_o"
      if [ "$MODE" = apply ]; then
        pkill -KILL -u "$ac_o" 2>/dev/null || true
        loginctl terminate-user "$ac_o" 2>/dev/null || true
        userdel -r "$ac_o" 2>/dev/null || userdel "$ac_o"
        rm -f "/etc/sudoers.d/$ac_o" "/var/lib/systemd/linger/$ac_o"
      fi
    done < "$RUN_DIR/others"
  fi
  if ! id "$ac_u" >/dev/null 2>&1; then
    changed "create $ac_u"
    run useradd --create-home --shell /bin/bash --user-group "$ac_u"
  fi
  if [ "$MODE" != apply ] && ! id "$ac_u" >/dev/null 2>&1; then finish_unit; return 0; fi
  ac_home=$(getent passwd "$ac_u" | cut -d: -f6)
  if [ "$(getent passwd "$ac_u" | cut -d: -f7)" != /bin/bash ]; then
    changed "login shell bash"
    run usermod --shell /bin/bash "$ac_u"
  fi
  # A locked password: key login only, and sudo without one.
  case $(passwd -S "$ac_u" 2>/dev/null | awk '{print $2}') in
    L|LK|NP) ;;
    *) changed "lock password"; run passwd -l "$ac_u" ;;
  esac
  for ac_g in adm systemd-journal kvm; do
    getent group "$ac_g" >/dev/null 2>&1 || continue
    if ! id -nG "$ac_u" | tr ' ' '\n' | grep -qx "$ac_g"; then
      changed "join $ac_g"
      run usermod -aG "$ac_g" "$ac_u"
    fi
  done
  printf '%s ALL=(ALL:ALL) NOPASSWD:ALL\n' "$ac_u" > "$RUN_DIR/sudoers"
  visudo -cqf "$RUN_DIR/sudoers" || fail_unit "the sudoers line for $ac_u does not parse"
  put_file "/etc/sudoers.d/$ac_u" 440 < "$RUN_DIR/sudoers"
  ac_src=${OPT_USER_KEYS:-/root/.ssh/authorized_keys}
  [ -s "$ac_src" ] || fail_unit "no keys to give $ac_u: $ac_src is empty or missing"
  ac_keys=$ac_home/.ssh/authorized_keys
  # A peer key is a key of another host of the fleet. It may log in only from a
  # tailnet address, and these options mark the lines this script owns.
  ac_peer='from="100.64.0.0/10,fd7a:115c:a1e0::/48",no-agent-forwarding,no-X11-forwarding'
  : > "$RUN_DIR/keys"
  if [ -f "$ac_keys" ]; then grep -vF "$ac_peer " "$ac_keys" > "$RUN_DIR/keys" || true; fi
  while IFS= read -r ac_line; do
    case $ac_line in ''|'#'*) continue ;; esac
    grep -qxF "$ac_line" "$RUN_DIR/keys" || printf '%s\n' "$ac_line" >> "$RUN_DIR/keys"
  done < "$ac_src"
  if [ "$MODE" = apply ] && [ ! -d "$ac_home/.ssh" ]; then
    install -d -m 700 -o "$ac_u" -g "$ac_u" "$ac_home/.ssh"
  fi
  if [ "$OPT_USER_KEYPAIR" = 1 ] && [ ! -f "$ac_home/.ssh/id_ed25519" ]; then
    changed "an ed25519 key for $ac_u"
    run runuser -u "$ac_u" -- ssh-keygen -q -t ed25519 -N '' -C "$ac_u@${OPT_HOSTNAME:-$(hostname)}" -f "$ac_home/.ssh/id_ed25519"
  fi
  # Where this ssh-keygen has it (--openssh backports), a post-quantum hybrid key
  # too: unit ssh lists it first for the other hosts of the fleet.
  if [ "$OPT_USER_KEYPAIR" = 1 ] && openssh_pq && [ ! -f "$ac_home/.ssh/id_mldsa44_ed25519" ]; then
    changed "an ssh-mldsa44-ed25519 key for $ac_u"
    run runuser -u "$ac_u" -- ssh-keygen -q -t mldsa44-ed25519 -N '' -C "$ac_u@${OPT_HOSTNAME:-$(hostname)}" -f "$ac_home/.ssh/id_mldsa44_ed25519"
  fi
  if [ "$OPT_USER_KEYPAIR" = 1 ] && openssh_pq87 && [ ! -f "$ac_home/.ssh/id_mldsa87_p384" ]; then
    changed "an ssh-mldsa87-p384 key for $ac_u"
    run runuser -u "$ac_u" -- ssh-keygen -q -t mldsa87-p384 -N '' -C "$ac_u@${OPT_HOSTNAME:-$(hostname)}" -f "$ac_home/.ssh/id_mldsa87_p384"
  fi
  if [ -n "$OPT_PEER_KEYS" ]; then
    [ -r "$OPT_PEER_KEYS" ] || fail_unit "cannot read --peer-keys $OPT_PEER_KEYS"
    ac_own=$(cat "$ac_home/.ssh/id_ed25519.pub" "$ac_home/.ssh/id_mldsa44_ed25519.pub" "$ac_home/.ssh/id_mldsa87_p384.pub" 2>/dev/null | cut -d' ' -f1,2 || true)
    ac_n=0
    while IFS= read -r ac_line; do
      case $ac_line in ssh-*|ecdsa-*|sk-*) ;; *) continue ;; esac
      printf '%s\n' "$ac_own" | grep -qxF -- "$(printf '%s' "$ac_line" | cut -d' ' -f1,2)" && continue
      printf '%s %s\n' "$ac_peer" "$ac_line" >> "$RUN_DIR/keys"
      ac_n=$((ac_n + 1))
    done < "$OPT_PEER_KEYS"
    note "$ac_n peer keys, tailnet only"
  fi
  put_file "$ac_keys" 600 "$ac_u:$ac_u" < "$RUN_DIR/keys"
  if [ ! -f "/var/lib/systemd/linger/$ac_u" ]; then
    changed "linger on (user services run without a login)"
    run loginctl enable-linger "$ac_u"
  fi
  finish_unit
}

pick_algos() {
  pa_have=$(ssh -Q "$1" 2>/dev/null || true)
  shift
  pa_out=''
  for pa_a in "$@"; do
    if printf '%s\n' "$pa_have" | grep -qxF "$pa_a"; then pa_out=${pa_out:+$pa_out,}$pa_a; fi
  done
  printf '%s' "$pa_out"
}

unit_ssh() {
  if [ "$OPT_SSH_PASSWORD_LOGIN" = no ]; then
    [ -s /root/.ssh/authorized_keys ] || fail_unit "root has no authorized_keys; refusing to turn password login off"
    if [ "$OPT_NO_USER" != 1 ] && id "$OPT_USER" >/dev/null 2>&1; then
      ss_home=$(getent passwd "$OPT_USER" | cut -d: -f6)
      [ -s "$ss_home/.ssh/authorized_keys" ] || fail_unit "$OPT_USER has no authorized_keys; refusing to turn password login off"
    fi
  fi
  apt_install openssh-server
  # Post-quantum key exchange first, then curve25519; AEAD ciphers; encrypt-then-
  # MAC only. Each list keeps only what this OpenSSH knows, so one list serves
  # 9.2 and 10.x. The vendor suffix sits in a variable so the names do not read
  # as mail addresses to a scanner.
  ss_o=openssh.com
  ss_l=libssh.org
  ss_kex=$(pick_algos kex mlkem768x25519-sha256 sntrup761x25519-sha512 "sntrup761x25519-sha512@$ss_o" curve25519-sha256 "curve25519-sha256@$ss_l")
  ss_ciphers=$(pick_algos cipher "chacha20-poly1305@$ss_o" "aes256-gcm@$ss_o" "aes128-gcm@$ss_o")
  ss_macs=$(pick_algos mac "hmac-sha2-512-etm@$ss_o" "hmac-sha2-256-etm@$ss_o" "umac-128-etm@$ss_o")
  {
    printf '%s\n' '# Written by host.sh (unit ssh). sshd keeps the FIRST value it reads for'
    printf '%s\n' '# most keywords, and Debian and Ubuntu include this directory before the'
    printf '%s\n' '# rest of sshd_config, so this file, read first, decides them.'
    printf 'Port %s\n' "$OPT_SSH_PORT"
    if [ -n "$OPT_SSH_EXTRA_PORT" ]; then printf 'Port %s\n' "$OPT_SSH_EXTRA_PORT"; fi
    if [ "$OPT_SSH_PASSWORD_LOGIN" = yes ]; then
      # Until the owner's key is in: passwords, root's too. sshd's penalties
      # (PerSourcePenalties) and ufw's rate limit stand in front of them.
      printf '%s\n' '# --ssh-password-login yes: passwords allowed, root too, until the owner has a key.' \
        'PermitRootLogin yes' 'PubkeyAuthentication yes' 'AuthenticationMethods any' 'PasswordAuthentication yes'
    else
      printf '%s\n' 'PermitRootLogin prohibit-password' 'PubkeyAuthentication yes' 'AuthenticationMethods publickey' \
        'PasswordAuthentication no'
    fi
    if openssh_pq87; then
      # sshd loads a host key it is told of only, once one is named: name them all.
      for ss_k in rsa ecdsa ed25519 mldsa44_ed25519 mldsa87_p384; do
        if [ -s "/etc/ssh/ssh_host_${ss_k}_key" ]; then printf 'HostKey /etc/ssh/ssh_host_%s_key\n' "$ss_k"; fi
      done
      printf '%s\n' 'HostKeyAlgorithms +ssh-mldsa87-p384' 'PubkeyAcceptedAlgorithms +ssh-mldsa87-p384'
    fi
    cat <<'EOF'
KbdInteractiveAuthentication no
PermitEmptyPasswords no
HostbasedAuthentication no
IgnoreRhosts yes
MaxAuthTries 3
LoginGraceTime 30
MaxStartups 10:30:60
# Agent harnesses and editors multiplex many sessions over one connection.
MaxSessions 32
ClientAliveInterval 30
ClientAliveCountMax 6
TCPKeepAlive yes
UseDNS no
# VERBOSE logs the fingerprint of the key each login used.
LogLevel VERBOSE
AllowAgentForwarding no
AllowTcpForwarding local
AllowStreamLocalForwarding local
GatewayPorts no
PermitTunnel no
X11Forwarding no
PermitUserEnvironment no
EOF
    # Tailnet peers are authenticated by WireGuard already; a burst of agent
    # connections from one of them should not earn it sshd's penalty box.
    if sshd -T 2>/dev/null | grep -qi '^persourcepenaltyexemptlist'; then
      printf '%s\n' 'PerSourcePenaltyExemptList 100.64.0.0/10,fd7a:115c:a1e0::/48'
    fi
    if [ -n "$ss_kex" ]; then printf 'KexAlgorithms %s\n' "$ss_kex"; fi
    if [ -n "$ss_ciphers" ]; then printf 'Ciphers %s\n' "$ss_ciphers"; fi
    if [ -n "$ss_macs" ]; then printf 'MACs %s\n' "$ss_macs"; fi
  } > "$RUN_DIR/sshd.conf"
  grep -Eq '^[[:space:]]*Include[[:space:]]+/etc/ssh/sshd_config\.d/\*\.conf' /etc/ssh/sshd_config \
    || fail_unit "/etc/ssh/sshd_config does not include sshd_config.d; not touching it"
  put_file /etc/ssh/sshd_config.d/00-host.conf 644 < "$RUN_DIR/sshd.conf"
  ss_changed=$PUT_CHANGED
  # Superseded by 00-host.conf: the files the hand-built host of #46 wrote.
  for ss_old in 10-hardening.conf 20-devbox.conf; do
    if [ -f "/etc/ssh/sshd_config.d/$ss_old" ]; then remove_file "/etc/ssh/sshd_config.d/$ss_old"; ss_changed=1; fi
  done
  # Drop-ins a provider left that turn passwords back on: cloud-init's
  # 50-cloud-init.conf, a panel's reset-password 99-resetpw.conf or 99-ctrl.conf.
  # 00-host.conf outranks them while it is read first; without it, they would
  # reopen root to a password the provider's panel knows.
  for ss_f in /etc/ssh/sshd_config.d/*.conf; do
    [ -f "$ss_f" ] || continue
    [ "$ss_f" = /etc/ssh/sshd_config.d/00-host.conf ] && continue
    if grep -Eqi '^[[:space:]]*((PasswordAuthentication|KbdInteractiveAuthentication|ChallengeResponseAuthentication|PermitEmptyPasswords)[[:space:]]+yes|PermitRootLogin[[:space:]]+yes)' "$ss_f"; then
      remove_file "$ss_f"
      ss_changed=1
    fi
  done
  if [ "$MODE" = apply ] && [ "$ss_changed" = 1 ]; then
    if ! sshd -t 2> "$RUN_DIR/sshd-t"; then
      ss_err=$(head -n 3 "$RUN_DIR/sshd-t" | tr '\n' ' ')
      ss_bk=$BACKUP_DIR/etc_ssh_sshd_config.d_00-host.conf.$RUN_ID
      if [ -f "$ss_bk" ]; then cp -a "$ss_bk" /etc/ssh/sshd_config.d/00-host.conf; else rm -f /etc/ssh/sshd_config.d/00-host.conf; fi
      fail_unit "sshd -t rejected the new file, which was rolled back: $ss_err"
    fi
    if systemctl is-active --quiet ssh.socket 2>/dev/null; then
      # Ubuntu 22.10+ starts sshd from a socket whose ports a generator reads
      # from sshd_config, so the socket is what has to restart.
      run systemctl daemon-reload
      run systemctl restart ssh.socket
    else
      run systemctl reload ssh
    fi
    sleep 1
  fi
  if [ "$MODE" = apply ]; then
    for ss_p in $OPT_SSH_PORT $OPT_SSH_EXTRA_PORT; do
      ss -Hltn "sport = :$ss_p" | grep -q LISTEN || fail_unit "sshd is not listening on $ss_p after the reload"
    done
    # OpenSSH 10.6 prints the keywords in their own case (KbdInteractiveAuthentication)
    # and prohibit-password, where 10.0 and older print lower case and the old
    # name without-password: compare in lower case, and take either name.
    ss_eff=$(sshd -T -C user=root,host=check.invalid,addr=192.0.2.1 2>/dev/null | tr '[:upper:]' '[:lower:]' \
      | grep -E '^(passwordauthentication|kbdinteractiveauthentication|permitrootlogin) ' | sort | tr '\n' ' ')
    if [ "$OPT_SSH_PASSWORD_LOGIN" = yes ]; then
      case $ss_eff in
        *'passwordauthentication yes'*'permitrootlogin yes'*) note "password login open (--ssh-password-login yes)" ;;
        *) fail_unit "--ssh-password-login yes, but the effective sshd config is: $ss_eff" ;;
      esac
    else
      case $ss_eff in
        *'kbdinteractiveauthentication no'*'passwordauthentication no'*'permitrootlogin without-password'*) ;;
        *'kbdinteractiveauthentication no'*'passwordauthentication no'*'permitrootlogin prohibit-password'*) ;;
        *) fail_unit "the effective sshd config still allows passwords: $ss_eff" ;;
      esac
    fi
  fi
  # The fleet's other hosts by name, over OpenSSH on their tailnet address. It is
  # the route that stays when Tailscale SSH is off or a plan caps it.
  ss_peers=/etc/ssh/ssh_config.d/60-host-peers.conf
  if [ -n "$OPT_SSH_PEERS" ]; then
    ss_hosts=''
    for ss_h in $(printf '%s' "$OPT_SSH_PEERS" | tr ',' ' '); do ss_hosts="$ss_hosts $ss_h $ss_h.*"; done
    {
      printf '%s\n' '# Written by host.sh (unit ssh): the other hosts of this fleet, reached by'
      printf '%s\n' '# name over the tailnet, on OpenSSH, as the account.'
      printf 'Host%s\n' "$ss_hosts"
      printf '    Port %s\n' "$OPT_SSH_PORT"
      if [ "$OPT_NO_USER" != 1 ]; then printf '    User %s\n' "$OPT_USER"; fi
      printf '%s\n' '    StrictHostKeyChecking accept-new'
      printf '%s\n' '    ServerAliveInterval 30'
      if openssh_pq; then
        # Post-quantum end to end between hosts on --openssh backports: the key
        # exchange (KexAlgorithms of sshd), the host key and the account's key.
        # UpdateHostKeys learns a peer's new host key over the old, known one.
        ss_hka=ssh-mldsa44-ed25519,ssh-ed25519
        ss_ids='id_mldsa44_ed25519 id_ed25519'
        if openssh_pq87; then
          ss_hka=ssh-mldsa87-p384,$ss_hka
          ss_ids="id_mldsa87_p384 $ss_ids"
          printf '%s\n' '    PubkeyAcceptedAlgorithms +ssh-mldsa87-p384'
        fi
        printf '    HostKeyAlgorithms %s\n' "$ss_hka"
        printf '%s\n' '    UpdateHostKeys yes'
        for ss_i in $ss_ids; do printf '    IdentityFile ~/.ssh/%s\n' "$ss_i"; done
      fi
    } > "$RUN_DIR/peers.conf"
    put_file "$ss_peers" 644 < "$RUN_DIR/peers.conf"
  else
    remove_file "$ss_peers"
  fi
  note "ports $OPT_SSH_PORT${OPT_SSH_EXTRA_PORT:+ $OPT_SSH_EXTRA_PORT}"
  finish_unit
}

ufw_rule() { printf 'ufw %s\n' "$*"; }

unit_firewall() {
  if [ "$OPT_FIREWALL" != 1 ]; then skip_unit "--no-firewall"; return 0; fi
  apt_install ufw
  if [ "$MODE" != apply ] && ! command -v ufw >/dev/null 2>&1; then finish_unit; return 0; fi
  # IPT_SYSCTL is pinned because ufw applies that file after sysctl.d on every
  # start: a tuner that points it at its own file overrides this script's values.
  conf_set /etc/default/ufw = DEFAULT_INPUT_POLICY '"DROP"' DEFAULT_OUTPUT_POLICY '"ACCEPT"' DEFAULT_FORWARD_POLICY '"DROP"' IPT_SYSCTL '"/etc/ufw/sysctl.conf"' > "$RUN_DIR/ufw-default"
  put_file /etc/default/ufw 644 < "$RUN_DIR/ufw-default"
  fw_reload=$PUT_CHANGED
  {
    # The rate limit is for the internet: on the tailnet, agents open many SSH
    # connections in a burst and the tailnet policy already decides who may.
    for fw_p in $OPT_SSH_PORT $OPT_SSH_EXTRA_PORT; do
      if [ -n "$DEF_IF" ]; then ufw_rule limit in on "$DEF_IF" to any port "$fw_p" proto tcp comment "'host-ssh'"
      else ufw_rule limit "$fw_p/tcp" comment "'host-ssh'"; fi
    done
    ufw_rule allow in on tailscale0 comment "'host-tailnet'"
    ufw_rule allow 41641/udp comment "'host-tailscale'"
    if [ "$OPT_INCUS" = 1 ]; then
      # Instances get DHCP and DNS from the host and a route to the internet,
      # nothing else: never `allow in on incusbr0`, which opens every listener.
      ufw_rule allow in on incusbr0 to any port 67 proto udp comment "'host-incus-dhcp'"
      ufw_rule allow in on incusbr0 to any port 53 comment "'host-incus-dns'"
      if [ -n "$DEF_IF" ]; then ufw_rule route allow in on incusbr0 out on "$DEF_IF" comment "'host-incus-egress'"; fi
    fi
  } > "$RUN_DIR/ufw-want"
  ufw show added 2>/dev/null | grep '^ufw ' > "$RUN_DIR/ufw-have" || true
  fw_armed=0
  arm_rollback() {
    if [ "$fw_armed" = 1 ] || [ "$OPT_FW_ROLLBACK" -le 0 ] || [ "$MODE" != apply ]; then return 0; fi
    systemctl stop host-firewall-rollback.timer 2>/dev/null || true
    systemctl reset-failed host-firewall-rollback.service 2>/dev/null || true
    run systemd-run --quiet --unit=host-firewall-rollback --on-active="${OPT_FW_ROLLBACK}min" \
      --timer-property=AccuracySec=5s /usr/sbin/ufw --force disable
    note "rollback armed: ufw turns itself off in ${OPT_FW_ROLLBACK} min unless confirmed"
    fw_armed=1
  }
  while IFS= read -r fw_line; do
    grep -qxF "$fw_line" "$RUN_DIR/ufw-have" && continue
    changed "add: ${fw_line#ufw }"
    arm_rollback
    # The rule is built from fixed words above, never from input.
    # shellcheck disable=SC2086
    set -- ${fw_line#ufw }
    fw_args=''
    fw_comment=''
    while [ $# -gt 0 ]; do
      if [ "$1" = comment ]; then fw_comment=$(printf '%s' "$2" | tr -d "'"); break; fi
      fw_args="$fw_args $1"
      shift
    done
    # shellcheck disable=SC2086
    run ufw $fw_args comment "$fw_comment"
  done < "$RUN_DIR/ufw-want"
  # Drop rules this script owns that are no longer wanted, and the stock SSH
  # rules on a port sshd no longer listens on.
  while IFS= read -r fw_line; do
    grep -qxF "$fw_line" "$RUN_DIR/ufw-want" && continue
    fw_spec=${fw_line#ufw }
    fw_spec=${fw_spec%% comment *}
    fw_own=0
    case $fw_line in *"comment 'host-"*) fw_own=1 ;; esac
    case $fw_spec in
      'allow 22/tcp'|'limit 22/tcp'|'allow 22'|'limit 22'|'allow ssh'|'limit ssh'|'allow OpenSSH'|'limit OpenSSH'|"limit in on $DEF_IF to any port 22 proto tcp")
        case " $OPT_SSH_PORT $OPT_SSH_EXTRA_PORT " in *' 22 '*) ;; *) fw_own=1 ;; esac ;;
    esac
    [ "$fw_own" = 1 ] || continue
    changed "delete: $fw_spec"
    arm_rollback
    # A route rule is listed as `ufw route allow ...`, and ufw deletes it as
    # `ufw route delete allow ...`: `ufw delete route ...` is invalid syntax.
    # shellcheck disable=SC2086
    case $fw_spec in
      'route '*) run ufw route delete ${fw_spec#route } ;;
      *) run ufw delete $fw_spec ;;
    esac
  done < "$RUN_DIR/ufw-have"
  if [ "$(sed -n 's/^LOGLEVEL=//p' /etc/ufw/ufw.conf 2>/dev/null)" != low ]; then
    changed "logging low"
    run ufw logging low
  fi
  if ! ufw status 2>/dev/null | grep -q '^Status: active'; then
    changed "enable"
    arm_rollback
    run ufw --force enable
  elif [ "$fw_reload" = 1 ]; then
    arm_rollback
    run ufw reload
  fi
  finish_unit
}

# resolver: systemd-resolved with DNS over TLS to Cloudflare, then Quad9, then
# Google, all unfiltered. `Domains=~.` routes every name to these servers, so a
# resolver a DHCP lease or netplan put on a link is not asked in plaintext.
resolver_conf() {
  rc_tls=$1
  rc_dns='1.1.1.1#one.one.one.one 1.0.0.1#one.one.one.one 9.9.9.10#dns10.quad9.net 149.112.112.10#dns10.quad9.net 8.8.8.8#dns.google 8.8.4.4#dns.google'
  if [ "$HAS_V6" = 1 ]; then
    rc_dns='1.1.1.1#one.one.one.one 2606:4700:4700::1111#one.one.one.one 1.0.0.1#one.one.one.one 2606:4700:4700::1001#one.one.one.one 9.9.9.10#dns10.quad9.net 2620:fe::10#dns10.quad9.net 149.112.112.10#dns10.quad9.net 2620:fe::fe:10#dns10.quad9.net 8.8.8.8#dns.google 2001:4860:4860::8888#dns.google 8.8.4.4#dns.google 2001:4860:4860::8844#dns.google'
  fi
  cat <<EOF
# Written by host.sh (unit resolver). resolved uses one server until it fails,
# then the next, in this order: Cloudflare, then Quad9, then Google, all
# unfiltered. FallbackDNS is only read when no server is configured anywhere.
# DNSSEC is validated by all three upstream; validating again here broke on
# resolved builds without the 2026 root key (KSK-2024).
# The file is named zz- so it is read after any provider drop-in, and each list
# starts with an empty assignment, which drops what earlier files added.
[Resolve]
DNS=
DNS=$rc_dns
FallbackDNS=
FallbackDNS=8.8.8.8#dns.google 8.8.4.4#dns.google
Domains=
Domains=~.
DNSOverTLS=$rc_tls
DNSSEC=no
LLMNR=no
MulticastDNS=no
Cache=yes
EOF
}

resolver_works() {
  for rw_n in deb.debian.org github.com pkgs.tailscale.com; do
    if timeout 15 resolvectl query --cache=no "$rw_n" >/dev/null 2>&1; then return 0; fi
  done
  return 1
}

unit_resolver() {
  if [ "$OPT_DOT" = no ]; then skip_unit "--dot no"; return 0; fi
  if [ ! -x /usr/lib/systemd/systemd-resolved ] && [ ! -x /lib/systemd/systemd-resolved ]; then
    # Fetch first: the package swaps /etc/resolv.conf when it is configured, and
    # nothing should need DNS after that point until it is running.
    if [ "$MODE" = apply ]; then
      apt_update
      apt_get install --download-only --no-install-recommends systemd-resolved
    fi
    apt_install systemd-resolved
  fi
  rs_mode=$OPT_DOT
  # Choose the mode before writing it: where a provider filters outbound 853,
  # writing `yes` and falling back on every run would rewrite the file each time.
  if [ "$rs_mode" = yes ] && command -v nc >/dev/null 2>&1; then
    rs_open=0
    for rs_ip in 1.1.1.1 9.9.9.10 8.8.8.8; do
      if nc -z -w 5 "$rs_ip" 853 >/dev/null 2>&1; then rs_open=1; break; fi
    done
    if [ "$rs_open" = 0 ]; then
      rs_mode=opportunistic
      note "tcp/853 is unreachable from here (a provider filter); opportunistic until it opens"
    fi
  fi
  resolver_conf "$rs_mode" > "$RUN_DIR/resolved.conf"
  put_file /etc/systemd/resolved.conf.d/zz-host.conf 644 < "$RUN_DIR/resolved.conf"
  rs_changed=$PUT_CHANGED
  # Earlier names of this file, and the hand-built host's LLMNR drop-in.
  for rs_old in 60-host.conf 90-no-llmnr.conf; do
    if [ -f "/etc/systemd/resolved.conf.d/$rs_old" ]; then remove_file "/etc/systemd/resolved.conf.d/$rs_old"; rs_changed=1; fi
  done
  svc_enable_now systemd-resolved
  if [ "$MODE" = apply ] && [ "$rs_changed" = 1 ]; then run systemctl restart systemd-resolved; sleep 2; fi
  rs_link=$(readlink /etc/resolv.conf 2>/dev/null || true)
  case $rs_link in
    */run/systemd/resolve/stub-resolv.conf) ;;
    *)
      changed "/etc/resolv.conf -> the resolved stub"
      if [ "$MODE" = apply ]; then
        backup /etc/resolv.conf
        ln -sfn ../run/systemd/resolve/stub-resolv.conf /etc/resolv.conf
      fi
      ;;
  esac
  if [ "$MODE" = apply ]; then
    if ! resolver_works && [ "$rs_mode" = yes ]; then
      warn "DNS over TLS gets no answer; port 853 may be filtered here. Falling back to opportunistic."
      rs_mode=opportunistic
      resolver_conf "$rs_mode" > "$RUN_DIR/resolved.conf"
      put_file /etc/systemd/resolved.conf.d/zz-host.conf 644 < "$RUN_DIR/resolved.conf"
      run systemctl restart systemd-resolved
      sleep 2
    fi
    if ! resolver_works; then
      rs_bk=$BACKUP_DIR/etc_resolv.conf.$RUN_ID
      if [ -e "$rs_bk" ]; then rm -f /etc/resolv.conf; cp -a "$rs_bk" /etc/resolv.conf; fi
      fail_unit "no name resolves through systemd-resolved; /etc/resolv.conf restored"
    fi
  fi
  note "DNSOverTLS=$rs_mode"
  finish_unit
}

unit_time() {
  apt_install chrony
  if [ "$VIRT" = kvm ] && modinfo ptp_kvm >/dev/null 2>&1; then
    put_file /etc/modules-load.d/ptp_kvm.conf 644 <<'EOF'
ptp_kvm
EOF
    if [ "$MODE" = apply ] && [ ! -e /dev/ptp0 ]; then
      modprobe ptp_kvm 2>/dev/null || true
      # udev makes the /dev/ptp_kvm link after the module loads: without the wait,
      # a first run wrote /dev/ptp0 and the next one found drift.
      udevadm settle --timeout=10 2>/dev/null || true
    fi
  fi
  # udev names the KVM clock /dev/ptp_kvm; /dev/ptp0 may be another PTP device.
  tm_ptp=''
  if [ -e /dev/ptp_kvm ]; then tm_ptp=/dev/ptp_kvm
  elif [ -e /dev/ptp0 ] && grep -qi kvm /sys/class/ptp/ptp0/clock_name 2>/dev/null; then tm_ptp=/dev/ptp0
  fi
  {
    printf '%s\n' '# Written by host.sh (unit time).'
    if [ -n "$tm_ptp" ]; then
      printf '%s\n' '# The KVM host clock, read through the PTP device. Works where outbound'
      printf '%s\n' '# NTP is filtered (#46, step 7).'
      printf 'refclock PHC %s poll 3 dpoll -2 offset 0 prefer\n' "$tm_ptp"
    fi
  } > "$RUN_DIR/chrony.conf"
  put_file /etc/chrony/conf.d/60-host.conf 644 < "$RUN_DIR/chrony.conf"
  tm_restart=$PUT_CHANGED
  put_file /etc/chrony/sources.d/60-host.sources 644 <<'EOF'
# Written by host.sh (unit time): authenticated time (NTS) beside the pool.
server time.cloudflare.com iburst nts
server nts.netnod.se iburst nts
EOF
  tm_reload=$PUT_CHANGED
  # The hand-built host of #46 rewrote chrony.conf: its refclock was appended
  # there, and the confdir and sourcedir lines that read the two files above
  # were gone, so nothing written here would have been read.
  if [ -f /etc/chrony/chrony.conf ]; then
    grep -vx 'refclock PHC /dev/ptp0 poll 3 dpoll -2 offset 0 prefer' /etc/chrony/chrony.conf > "$RUN_DIR/chrony.main" || true
    grep -qx 'confdir /etc/chrony/conf.d' "$RUN_DIR/chrony.main" || printf 'confdir /etc/chrony/conf.d\n' >> "$RUN_DIR/chrony.main"
    grep -qx 'sourcedir /etc/chrony/sources.d' "$RUN_DIR/chrony.main" || printf 'sourcedir /etc/chrony/sources.d\n' >> "$RUN_DIR/chrony.main"
    put_file /etc/chrony/chrony.conf 644 < "$RUN_DIR/chrony.main"
    [ "$PUT_CHANGED" = 1 ] && tm_restart=1
  fi
  svc_enable_now chrony
  if [ "$MODE" = apply ]; then
    if [ "$tm_restart" = 1 ]; then run systemctl restart chrony
    elif [ "$tm_reload" = 1 ]; then run chronyc -n reload sources >/dev/null
    fi
  fi
  if [ -n "$tm_ptp" ]; then note "PHC refclock $tm_ptp"; fi
  finish_unit
}

unit_tmp() {
  if [ -n "$DATA_DIR" ]; then
    tp_src=$DATA_DIR/systmp
    if [ ! -d "$tp_src" ]; then changed "create $tp_src"; run mkdir -p "$tp_src"; fi
    if [ "$MODE" = apply ] && [ "$(stat -c %a "$tp_src")" != 1777 ]; then chmod 1777 "$tp_src"; fi
    tp_line="$tp_src /tmp none bind,x-systemd.requires-mounts-for=$DATA_DIR 0 0"
  else
    tp_line=''
  fi
  # fstab: no tmpfs on /tmp, and the bind line when there is a data disk.
  awk -v want="$tp_line" '
    $2 == "/tmp" && $0 !~ /^[ \t]*#/ { if (want != "" && !done) { print want; done = 1 } ; next }
    { print }
    END { if (want != "" && !done) print want }' /etc/fstab > "$RUN_DIR/fstab"
  put_file /etc/fstab 644 < "$RUN_DIR/fstab"
  if [ "$PUT_CHANGED" = 1 ]; then run systemctl daemon-reload; fi
  # Debian 13 mounts a tmpfs on /tmp through tmp.mount; on a small host every
  # large temporary file is then RAM (#46, defect 8).
  if [ -z "$DATA_DIR" ] && [ "$(systemctl is-enabled tmp.mount 2>/dev/null || true)" != masked ] \
     && systemctl cat tmp.mount >/dev/null 2>&1; then
    changed "mask tmp.mount"
    run systemctl mask tmp.mount
  fi
  put_file /etc/tmpfiles.d/tmp.conf 644 <<'EOF'
# Written by host.sh (unit tmp): /tmp is on disk, so it is aged, not emptied
# at boot.
q /tmp 1777 root root 10d
q /var/tmp 1777 root root 30d
EOF
  tp_fs=$(findmnt -n -o FSTYPE /tmp 2>/dev/null || true)
  if [ "$tp_fs" = tmpfs ]; then need_reboot "/tmp is still a tmpfs"; note "/tmp moves to disk at the next boot"; fi
  finish_unit
}

size_mb() {
  case $1 in
    *[Gg]) echo $(( ${1%[Gg]} * 1024 )) ;;
    *[Mm]) echo "${1%[Mm]}" ;;
    *[!0-9]*|'') die "--swap: auto, none or a size such as 4G" ;;
    *) echo "$1" ;;
  esac
}

unit_swap() {
  if [ "$OPT_SWAP" = none ]; then skip_unit "--swap none"; return 0; fi
  sw_have=$(awk 'NR > 1 {s += $3} END {print int(s / 1024)}' /proc/swaps)
  if [ "$OPT_SWAP" = auto ]; then
    # Twice RAM, at least 2 GiB and at most 16 GiB, never more than a quarter of
    # the free space where it goes. zswap sits in front, so most of this is the
    # overflow for a burst, not the working set.
    sw_want=$(( MEM_R * 2 ))
    [ "$sw_want" -ge 2048 ] || sw_want=2048
    [ "$sw_want" -le 16384 ] || sw_want=16384
    sw_cap=$(( (SWAP_FS_FREE_MB + sw_have) / 4 ))
    [ "$sw_want" -le "$sw_cap" ] || sw_want=$sw_cap
  else
    sw_want=$(size_mb "$OPT_SWAP")
  fi
  sw_want=$(( sw_want / 256 * 256 ))
  if [ $(( sw_have + 256 )) -ge "$sw_want" ]; then
    note "$(mib "$sw_have") of swap (target $(mib "$sw_want"))"
    finish_unit
    return 0
  fi
  if [ -n "$DATA_DIR" ]; then sw_file=$DATA_DIR/swapfile
  elif [ ! -e /swapfile ]; then sw_file=/swapfile
  else sw_file=/swapfile.host
  fi
  if grep -q "^$sw_file " /proc/swaps; then
    note "$sw_file is active; $(mib "$sw_have") of swap, target $(mib "$sw_want")"
    finish_unit
    return 0
  fi
  sw_add=$(( sw_want - sw_have ))
  changed "add $(mib "$sw_add") swap at $sw_file"
  if [ "$MODE" = apply ]; then
    rm -f "$sw_file"
    fallocate -l "${sw_add}M" "$sw_file" 2>/dev/null || dd if=/dev/zero of="$sw_file" bs=1M count="$sw_add" status=none
    chmod 600 "$sw_file"
    mkswap -q "$sw_file" >/dev/null
    swapon "$sw_file"
  fi
  if ! awk -v f="$sw_file" '$1 == f && $3 == "swap"' /etc/fstab | grep -q .; then
    { cat /etc/fstab; printf '%s none swap sw,nofail 0 0\n' "$sw_file"; } > "$RUN_DIR/fstab"
    put_file /etc/fstab 644 < "$RUN_DIR/fstab"
  fi
  finish_unit
}

# The value of one option in the running kernel's config: y, m, or empty.
kconfig() { sed -n "s/^$1=//p" "/boot/config-$KERNEL" 2>/dev/null; }

unit_zswap() {
  if [ ! -d /sys/module/zswap ]; then
    skip_unit "kernel $KERNEL is built without zswap (a Debian cloud kernel: --kernel generic)"
    return 0
  fi
  zs_params="zswap.enabled=1 zswap.compressor=zstd"
  [ -e /sys/module/zswap/parameters/zpool ] && zs_params="$zs_params zswap.zpool=zsmalloc"
  zs_params="$zs_params zswap.max_pool_percent=35"
  [ -e /sys/module/zswap/parameters/shrinker_enabled ] && zs_params="$zs_params zswap.shrinker_enabled=1"
  if command -v update-grub >/dev/null 2>&1; then
    # The $GRUB_... is for grub-mkconfig to expand, not this shell.
    # shellcheck disable=SC2016
    printf '# Written by host.sh (unit zswap).\nGRUB_CMDLINE_LINUX_DEFAULT="$GRUB_CMDLINE_LINUX_DEFAULT %s"\n' "$zs_params" > "$RUN_DIR/zswap.cfg"
    put_file /etc/default/grub.d/60-zswap.cfg 644 < "$RUN_DIR/zswap.cfg"
    if [ "$PUT_CHANGED" = 1 ]; then run update-grub; fi
  else
    note "no update-grub; the boot command line is not persisted"
  fi
  # ⚠ zstd is a module on Debian, so at boot zswap silently falls back to lzo
  # (#46, defect 3). Two fixes: the module in the initramfs, and a oneshot that
  # sets the compressor before swap comes up.
  if [ "$(kconfig CONFIG_CRYPTO_ZSTD)" = m ]; then
    if [ -f /etc/initramfs-tools/modules ] && ! grep -qx zstd /etc/initramfs-tools/modules; then
      { cat /etc/initramfs-tools/modules; printf 'zstd\n'; } > "$RUN_DIR/initramfs-modules"
      put_file /etc/initramfs-tools/modules 644 < "$RUN_DIR/initramfs-modules"
      run update-initramfs -u -k all
    fi
  fi
  put_file /etc/systemd/system/zswap-zstd.service 644 <<'EOF'
# Written by host.sh (unit zswap).
[Unit]
Description=Use zstd for zswap
DefaultDependencies=no
After=systemd-modules-load.service
Before=swap.target

[Service]
Type=oneshot
ExecStart=/bin/sh -c 'modprobe zstd 2>/dev/null; echo zstd > /sys/module/zswap/parameters/compressor'

[Install]
WantedBy=swap.target
EOF
  if [ "$PUT_CHANGED" = 1 ]; then daemon_reload; fi
  if ! systemctl is-enabled --quiet zswap-zstd.service 2>/dev/null; then
    changed "enable zswap-zstd.service"
    run systemctl enable zswap-zstd.service
  fi
  # Apply now as well; the command line only matters at the next boot.
  if [ "$MODE" = apply ]; then modprobe zstd 2>/dev/null || true; fi
  for zs_kv in compressor=zstd max_pool_percent=35 enabled=Y; do
    zs_k=${zs_kv%%=*}
    zs_v=${zs_kv#*=}
    zs_f=/sys/module/zswap/parameters/$zs_k
    [ -w "$zs_f" ] || continue
    if [ "$(cat "$zs_f")" != "$zs_v" ]; then
      changed "zswap $zs_k=$zs_v"
      if [ "$MODE" = apply ]; then printf '%s' "$zs_v" > "$zs_f"; fi
    fi
  done
  for zs_kv in zpool=zsmalloc shrinker_enabled=Y; do
    zs_k=${zs_kv%%=*}
    zs_v=${zs_kv#*=}
    zs_f=/sys/module/zswap/parameters/$zs_k
    [ -w "$zs_f" ] || continue
    if [ "$(cat "$zs_f")" != "$zs_v" ]; then
      changed "zswap $zs_k=$zs_v"
      if [ "$MODE" = apply ]; then printf '%s' "$zs_v" > "$zs_f" 2>/dev/null || note "zswap $zs_k is fixed until the next boot"; fi
    fi
  done
  note "$(cat /sys/module/zswap/parameters/compressor 2>/dev/null), pool $(cat /sys/module/zswap/parameters/max_pool_percent 2>/dev/null)%"
  finish_unit
}

unit_sysctl() {
  sy_dirty=$(( MEM_R * 1024 * 1024 / 8 ))
  [ "$sy_dirty" -le 268435456 ] || sy_dirty=268435456
  put_file /etc/sysctl.d/61-memory.conf 644 <<EOF
# Written by host.sh (unit sysctl). Measured on a 3.8 GB host in #47.
# swappiness 100, not 180: 180 suits zram, where swap is nearly free; behind
# zswap it pushes more pages to disk.
vm.swappiness = 100
vm.page-cluster = 0
vm.watermark_scale_factor = 125
vm.watermark_boost_factor = 0
# Absolute, because the default ratios scale with RAM and let build output pile
# up before writeback.
vm.dirty_bytes = $sy_dirty
vm.dirty_background_bytes = $(( sy_dirty / 2 ))
EOF
  sy_c=$PUT_CHANGED
  put_file /etc/sysctl.d/62-network.conf 644 <<'EOF'
# Written by host.sh (unit sysctl). BBR paces what this host sends; the 16 MB
# ceilings let a socket that needs it grow its window (#47, network).
net.core.default_qdisc = fq
net.ipv4.tcp_congestion_control = bbr
net.ipv4.tcp_slow_start_after_idle = 0
net.ipv4.tcp_mtu_probing = 1
net.ipv4.tcp_notsent_lowat = 131072
net.core.rmem_max = 16777216
net.core.wmem_max = 16777216
net.ipv4.tcp_rmem = 4096 131072 16777216
net.ipv4.tcp_wmem = 4096 16384 16777216
EOF
  [ "$PUT_CHANGED" = 1 ] && sy_c=1
  {
    printf '%s\n' '# Written by host.sh (unit sysctl).'
    printf '%s\n' '# Forwarding, for containers and for serving as a tailnet exit node.'
    printf '%s\n' 'net.ipv4.ip_forward = 1'
    printf '%s\n' '# An exit node advertises ::/0 as well, and Tailscale reports it unable to'
    printf '%s\n' '# relay unless this is 1, even on a host where IPv6 itself is off.'
    printf '%s\n' 'net.ipv6.conf.all.forwarding = 1'
    printf '%s\n' 'fs.inotify.max_user_watches = 524288'
    printf '%s\n' 'fs.inotify.max_user_instances = 1024'
    printf '%s\n' '# Reboot 10 s after a kernel panic instead of hanging until someone looks.'
    printf '%s\n' 'kernel.panic = 10'
  } > "$RUN_DIR/63-host.conf"
  # ⚠ Forwarding makes the host a router, and a router ignores router
  # advertisements by default: an IPv6 default route learnt from one then
  # expires within half an hour. Keep accepting them on that interface, through
  # systemd-networkd where it handles them, else through the kernel. The kernel
  # line joins 63-host.conf before the file is written, so it is written once:
  # written twice, --check compared the first version and reported drift.
  sy_net=''
  if [ "$V6_FROM_RA" = 1 ] && [ -n "$V6_RA_IF" ]; then
    sy_net=$(networkctl status "$V6_RA_IF" 2>/dev/null | sed -n 's/^ *Network File: //p')
    [ "$sy_net" != n/a ] || sy_net=''
    if [ -z "$sy_net" ]; then
      printf 'net.ipv6.conf.%s.accept_ra = 2\n' "$V6_RA_IF" >> "$RUN_DIR/63-host.conf"
    fi
  fi
  put_file /etc/sysctl.d/63-host.conf 644 < "$RUN_DIR/63-host.conf"
  [ "$PUT_CHANGED" = 1 ] && sy_c=1
  if [ "$V6_FROM_RA" = 1 ] && [ -n "$V6_RA_IF" ]; then
    if [ -n "$sy_net" ]; then
      put_file "/etc/systemd/network/${sy_net##*/}.d/60-host-accept-ra.conf" 644 <<'EOF'
# Written by host.sh (unit sysctl): IPv6 forwarding is on for the exit node,
# and this keeps the IPv6 default route that router advertisements provide.
[Network]
IPv6AcceptRA=yes
EOF
      if [ "$MODE" = apply ] && [ "$PUT_CHANGED" = 1 ]; then run networkctl reload; fi
    fi
    note "IPv6 router advertisements kept on $V6_RA_IF"
  fi
  if [ -f /etc/sysctl.d/60-devbox.conf ]; then remove_file /etc/sysctl.d/60-devbox.conf; sy_c=1; fi
  put_file /etc/modules-load.d/bbr.conf 644 <<'EOF'
tcp_bbr
sch_fq
EOF
  if [ "$MODE" = apply ]; then
    for sy_m in tcp_bbr sch_fq; do
      [ -d "/sys/module/$sy_m" ] || modprobe "$sy_m" 2>/dev/null || true
    done
    if [ "$sy_c" = 1 ]; then run sysctl -q --system; fi
    # default_qdisc only reaches an interface brought up after it is set.
    for sy_if in /sys/class/net/*; do
      sy_if=${sy_if##*/}
      [ -e "/sys/class/net/$sy_if/device" ] || continue
      [ "$(cat "/sys/class/net/$sy_if/operstate" 2>/dev/null)" = up ] || continue
      sy_q=$(tc qdisc show dev "$sy_if" 2>/dev/null || true)
      case $sy_q in *'qdisc fq '*) continue ;; *'qdisc mq '*) note "$sy_if has an mq root; fq applies from the next boot"; continue ;; esac
      changed "fq on $sy_if"
      run tc qdisc replace dev "$sy_if" root fq
    done
    sy_cc=$(cat /proc/sys/net/ipv4/tcp_congestion_control)
    [ "$sy_cc" = bbr ] || fail_unit "tcp_congestion_control is $sy_cc, not bbr"
  fi
  # The files can be right while the kernel holds other values: a tuner that ran
  # `sysctl -w`, or a later file that sets the same key. Read the live values.
  sy_drift=$(sysctl_drift /etc/sysctl.d/61-memory.conf /etc/sysctl.d/62-network.conf /etc/sysctl.d/63-host.conf /etc/sysctl.d/64-ipv6.conf)
  if [ -n "$sy_drift" ]; then
    changed "live values differ: $sy_drift"
    if [ "$MODE" = apply ]; then
      run sysctl -q --system
      sy_drift=$(sysctl_drift /etc/sysctl.d/61-memory.conf /etc/sysctl.d/62-network.conf /etc/sysctl.d/63-host.conf /etc/sysctl.d/64-ipv6.conf)
      [ -z "$sy_drift" ] || fail_unit "a later sysctl file overrides: $sy_drift"
    fi
  fi
  finish_unit
}

# sysctl_drift FILE... prints the keys whose live value differs from the file.
sysctl_drift() {
  for sd_f in "$@"; do
    [ -f "$sd_f" ] || continue
    while IFS= read -r sd_l; do
      case $sd_l in ''|'#'*|';'*) continue ;; esac
      sd_k=$(printf '%s' "${sd_l%%=*}" | tr -d ' \t')
      sd_v=$(printf '%s' "${sd_l#*=}" | tr -s ' \t' '  ' | sed 's/^ //; s/ $//')
      sd_cur=$(sysctl -n "$sd_k" 2>/dev/null | tr -s ' \t' '  ') || continue
      [ "$sd_cur" = "$sd_v" ] || printf '%s ' "$sd_k"
    done < "$sd_f"
  done
}

unit_thp() {
  put_file /etc/tmpfiles.d/60-thp.conf 644 <<'EOF'
# Written by host.sh (unit thp). `always` inflates RSS for sparse heaps (V8,
# glibc arenas) and khugepaged can pull pages back in from swap (#47).
# ⚠ Not a sysctl: `vm.transparent_hugepages` is rejected by sysctl --system.
w /sys/kernel/mm/transparent_hugepage/enabled - - - - madvise
w /sys/kernel/mm/transparent_hugepage/defrag  - - - - madvise
EOF
  for th_f in enabled defrag; do
    th_p=/sys/kernel/mm/transparent_hugepage/$th_f
    [ -w "$th_p" ] || continue
    case $(cat "$th_p") in
      *'[madvise]'*) ;;
      *) changed "thp $th_f madvise"; if [ "$MODE" = apply ]; then printf madvise > "$th_p"; fi ;;
    esac
  done
  finish_unit
}

unit_limits() {
  put_file /etc/security/limits.d/60-nofile.conf 644 <<'EOF'
# Written by host.sh (unit limits): node, editor servers and builds open many files.
*  soft  nofile  65536
*  hard  nofile  524288
EOF
  for li_d in system user; do
    put_file "/etc/systemd/$li_d.conf.d/60-nofile.conf" 644 <<'EOF'
# Written by host.sh (unit limits).
[Manager]
DefaultLimitNOFILE=65536:524288
EOF
  done
  if [ -f /etc/security/limits.d/60-devbox.conf ]; then remove_file /etc/security/limits.d/60-devbox.conf; fi
  if [ "$UNIT_CHANGED" = 1 ]; then note "services pick the new limit up after a reboot"; fi
  finish_unit
}

unit_oom() {
  apt_install earlyoom
  put_file /etc/default/earlyoom 644 <<'EOF'
# Written by host.sh (unit oom). Kill when free RAM is under 5% AND free swap is
# under 10%; never the SSH or init chain; compilers and linkers first, never
# node, which is the agent itself.
EARLYOOM_ARGS="-m 5 -s 10 -r 0 --avoid ^(sshd|sshd-session|systemd|systemd-.*|chronyd|dbus-daemon|tailscaled)$ --prefer ^(cc1|cc1plus|ld|lld|mold|rustc)$"
EOF
  oo_restart=$PUT_CHANGED
  svc_enable_now earlyoom
  if [ "$MODE" = apply ] && [ "$oo_restart" = 1 ]; then run systemctl restart earlyoom; fi
  # Every login session (so every agent harness that connects over SSH) keeps a
  # floor of memory that reclaim takes last: p95 agent latency halved under a
  # pressured build in #47.
  oo_low=$(( MEM_R / 5 / 64 * 64 ))
  [ "$oo_low" -le 768 ] || oo_low=768
  printf '# Written by host.sh (unit oom).\n[Scope]\nMemoryLow=%sM\n' "$oo_low" > "$RUN_DIR/memorylow.conf"
  put_file /etc/systemd/system/session-.scope.d/60-memorylow.conf 644 < "$RUN_DIR/memorylow.conf"
  if [ "$PUT_CHANGED" = 1 ]; then daemon_reload; fi
  note "sessions MemoryLow=${oo_low}M"
  finish_unit
}

unit_journal() {
  jo_max=$(( ROOT_SIZE_MB / 20 ))
  [ "$jo_max" -ge 256 ] || jo_max=256
  [ "$jo_max" -le 2048 ] || jo_max=2048
  printf '%s\n' '# Written by host.sh (unit journal): kept on disk across reboots, bounded' \
    '# by size rather than age, so the oldest evidence goes only when space runs out.' \
    '[Journal]' 'Storage=persistent' 'Compress=yes' "SystemMaxUse=${jo_max}M" 'SystemKeepFree=1G' \
    'MaxRetentionSec=0' 'MaxFileSec=1month' > "$RUN_DIR/journald.conf"
  put_file /etc/systemd/journald.conf.d/60-host.conf 644 < "$RUN_DIR/journald.conf"
  jo_c=$PUT_CHANGED
  if [ -f /etc/systemd/journald.conf.d/60-size.conf ]; then remove_file /etc/systemd/journald.conf.d/60-size.conf; jo_c=1; fi
  if [ ! -d /var/log/journal ]; then
    changed "create /var/log/journal"
    run mkdir -p /var/log/journal
    run systemd-tmpfiles --create --prefix /var/log/journal
    jo_c=1
  fi
  if [ "$MODE" = apply ] && [ "$jo_c" = 1 ]; then
    run systemctl restart systemd-journald
    journalctl --flush 2>/dev/null || true
  fi
  note "SystemMaxUse=${jo_max}M"
  finish_unit
}

unit_audit() {
  apt_install auditd
  # Debian 13 dropped last, lastb and lastlog; these are their replacements.
  for au_p in wtmpdb libpam-wtmpdb lastlog2 libpam-lastlog2; do
    if apt-cache policy "$au_p" 2>/dev/null | sed -n 's/^ *Candidate: //p' | grep -qv '(none)'; then
      apt_install "$au_p"
    fi
  done
  if [ "$OPT_AUDIT" != full ]; then
    # ⚠ Any syscall rule, and every -w watch, which auditctl turns into one,
    # sends every system call through audit's slow path. Measured: a bare
    # syscall 1.5-2x slower with the full set below, and no slower than with
    # audit off once there are no rules (ToolKit HOST-11). auditd still records
    # logins, sudo and SSH authentication, which userspace sends it.
    put_file /etc/audit/rules.d/60-host.rules 644 <<'EOF'
## Written by host.sh (unit audit, --audit lean or off): no syscall or watch
## rules. Process accounting and the host-watch path unit stand in for them.
EOF
    au_c=$PUT_CHANGED
  else
  put_file /etc/audit/rules.d/60-host.rules 644 <<'EOF'
## Written by host.sh (unit audit): who changed identity, privilege, remote
## access, boot or kernel state, and what logged-in users ran as root. Nothing
## per-process beyond that: on a build host every exec would drown the log.
-w /etc/passwd -p wa -k identity
-w /etc/group -p wa -k identity
-w /etc/shadow -p wa -k identity
-w /etc/gshadow -p wa -k identity
-w /etc/sudoers -p wa -k privilege
-w /etc/sudoers.d/ -p wa -k privilege
-w /etc/ssh/sshd_config -p wa -k sshd
-w /etc/ssh/sshd_config.d/ -p wa -k sshd
-w /root/.ssh/ -p wa -k rootkeys
-w /etc/crontab -p wa -k cron
-w /etc/cron.d/ -p wa -k cron
-w /etc/systemd/system/ -p wa -k systemd
-w /etc/hosts -p wa -k network
-w /etc/ufw/ -p wa -k firewall
-a always,exit -F arch=b64 -S init_module,finit_module,delete_module -k modules
-a always,exit -F arch=b64 -S settimeofday,clock_settime -k time
-a always,exit -F arch=b64 -S execve -F euid=0 -F auid>=1000 -F auid!=unset -k root-exec
EOF
  au_c=$PUT_CHANGED
  fi
  if [ "$OPT_AUDIT" = lean ]; then
    # Process accounting: one record per process when it exits (command, user,
    # times, exit status), read with lastcomm. No per-syscall cost.
    apt_install acct
    svc_enable_now acct
    # Changes to the files an intruder would touch first, logged to the journal
    # with the new hash. inotify, so nothing runs until a file changes.
    put_file /usr/local/lib/host/watch.sh 755 <<'EOF'
#!/bin/sh
# Written by host.sh (unit audit): log which watched file changed, with its new
# hash, owner and mode. Run by host-watch.service when host-watch.path fires.
state=/var/lib/host/watch.sums
new=$(mktemp)
for f in /etc/passwd /etc/shadow /etc/group /etc/gshadow /etc/sudoers /etc/sudoers.d/* \
         /etc/ssh/sshd_config /etc/ssh/sshd_config.d/* /root/.ssh/authorized_keys /home/*/.ssh/authorized_keys \
         /etc/crontab /etc/cron.d/* /etc/hosts /etc/ufw/user.rules; do
  [ -f "$f" ] || continue
  printf '%s %s %s\n' "$(sha256sum "$f" | cut -c1-16)" "$(stat -c '%U:%G:%a' "$f")" "$f" >> "$new"
done
if [ -f "$state" ]; then
  diff "$state" "$new" | sed -n 's/^> /changed: /p; s/^< /was: /p' | logger -t host-watch -p auth.notice
fi
mv -f "$new" "$state"
EOF
    put_file /etc/systemd/system/host-watch.service 644 <<'EOF'
# Written by host.sh (unit audit).
[Unit]
Description=Log changes to identity, sudo, SSH and key files

[Service]
Type=oneshot
ExecStart=/usr/local/lib/host/watch.sh
EOF
    au_w=$PUT_CHANGED
    # The login account's keys are watched too; a path unit takes no globs.
    aw_home=$(getent passwd "$OPT_USER" | cut -d: -f6)
    aw_keys=''
    [ -n "$aw_home" ] && aw_keys="PathChanged=$aw_home/.ssh/authorized_keys"
    put_file /etc/systemd/system/host-watch.path 644 <<EOF
# Written by host.sh (unit audit): a directory entry fires on a file created,
# removed or renamed in it; a file fires when it is written.
[Unit]
Description=Watch identity, sudo, SSH and key files

[Path]
PathChanged=/etc/passwd
PathChanged=/etc/shadow
PathChanged=/etc/group
PathChanged=/etc/gshadow
PathChanged=/etc/sudoers
PathChanged=/etc/sudoers.d
PathChanged=/etc/ssh/sshd_config
PathChanged=/etc/ssh/sshd_config.d
PathChanged=/root/.ssh/authorized_keys
$aw_keys
PathChanged=/etc/crontab
PathChanged=/etc/cron.d
PathChanged=/etc/hosts
PathChanged=/etc/ufw/user.rules
Unit=host-watch.service

[Install]
WantedBy=paths.target
EOF
    [ "$PUT_CHANGED" = 1 ] && au_w=1
    if [ "$au_w" = 1 ]; then daemon_reload; fi
    if [ "$MODE" = apply ] && [ ! -f /var/lib/host/watch.sums ]; then run /usr/local/lib/host/watch.sh; fi
    svc_enable_now host-watch.path
  fi
  conf_set /etc/audit/auditd.conf ' = ' max_log_file 32 num_logs 8 max_log_file_action ROTATE space_left_action SYSLOG admin_space_left_action SUSPEND > "$RUN_DIR/auditd.conf"
  if [ -f /etc/audit/auditd.conf ] || [ "$MODE" = apply ]; then
    put_file /etc/audit/auditd.conf 640 < "$RUN_DIR/auditd.conf"
    [ "$PUT_CHANGED" = 1 ] && au_c=1
  fi
  svc_enable_now auditd
  if [ "$MODE" = apply ] && [ "$au_c" = 1 ]; then
    run augenrules --load >/dev/null
    # auditd refuses `systemctl restart`; it re-reads its config on SIGHUP.
    run service auditd reload
  fi
  note "audit $OPT_AUDIT, $(auditctl -l 2>/dev/null | grep -vc '^No rules') rules loaded"
  finish_unit
}

unit_vnstat() {
  apt_install vnstat
  if [ "$MODE" != apply ] && [ ! -f /etc/vnstat.conf ]; then finish_unit; return 0; fi
  conf_set /etc/vnstat.conf ' ' UseUTC 1 Interface '""' InterfaceMatchMethod 3 \
    5MinuteHours 168 HourlyDays 31 DailyDays 400 MonthlyMonths 60 YearlyYears -1 TopDayEntries 30 \
    MonthRotate 1 TimeSyncWait 5 SaveInterval 5 UseLogging 2 AlwaysAddNewInterfaces 0 RescanDatabaseOnSave 1 \
    > "$RUN_DIR/vnstat.conf"
  put_file /etc/vnstat.conf 644 < "$RUN_DIR/vnstat.conf"
  vn_restart=$PUT_CHANGED
  svc_enable_now vnstat
  if [ "$MODE" = apply ] && [ "$vn_restart" = 1 ]; then run systemctl restart vnstat; fi
  if [ "$MODE" = apply ] && [ -n "$DEF_IF" ] && ! vnstat --iflist 2>/dev/null | grep -qw "$DEF_IF"; then
    vnstat --add -i "$DEF_IF" >/dev/null 2>&1 || true
  fi
  finish_unit
}

# containers: Docker CE beside rootless Podman. ⚠ The two engines cannot share
# an image store: Podman reads containers/storage, Docker overlay2 or
# containerd's content store, and no transport reads one from the other. What is
# done instead: Docker waits on its socket until first use, published ports bind
# to loopback, and both prune on a timer.
docker_daemon_json() {
  # A tenth of the filesystem's size, not of its free space: free space moves,
  # and a budget computed from it would rewrite this file, and restart dockerd,
  # on every run.
  dj_keep=$(( $(df -Pm "${DATA_DIR:-/}" | awk 'NR == 2 {print $2}') / 10 / 1024 ))
  [ "$dj_keep" -ge 1 ] || dj_keep=1
  [ "$dj_keep" -le 10 ] || dj_keep=10
  jq -n --arg root "${DATA_DIR:+$DATA_DIR/docker}" --arg keep "${dj_keep}GB" '{
    "storage-driver": "overlay2",
    "features": {"containerd-snapshotter": false},
    "log-driver": "local",
    "log-opts": {"max-size": "10m", "max-file": "3"},
    "live-restore": true,
    "ip": "127.0.0.1",
    "default-network-opts": {"bridge": {"com.docker.network.bridge.host_binding_ipv4": "127.0.0.1"}},
    "ip-forward-no-drop": true,
    "builder": {"gc": {"enabled": true, "defaultKeepStorage": $keep}}
  } + (if $root == "" then {} else {"data-root": $root} end)'
}

# podstat: one static binary from PodUtils/podstat's release, checked against
# the SHA-256 pinned here, never a script piped from the network.
PODSTAT_VERSION=0.1.0-beta.1
PODSTAT_PINNED_SHA256_AMD64=2bf43ab6d4c3a11574151d7f277cec9f3e55a1ee1125c5819365dad9771a6f24
PODSTAT_PINNED_SHA256_ARM64=d81da61f3201c4c59fcb3c086279d1f447310d43d0a603b4a9bb2fa262d0bf99

unit_podstat() {
  if [ "$OPT_PODSTAT" != 1 ]; then skip_unit "not asked for (--podstat)"; return 0; fi
  case $ARCH in
    amd64|x86_64) ps_target=x86_64-unknown-linux-musl; ps_sum=$PODSTAT_PINNED_SHA256_AMD64 ;;
    arm64|aarch64) ps_target=aarch64-unknown-linux-musl; ps_sum=$PODSTAT_PINNED_SHA256_ARM64 ;;
    *) note "no podstat build for $ARCH"; finish_unit; return 0 ;;
  esac
  ps_bin=/usr/local/bin/podstat
  ps_have=''
  if [ -f "$ps_bin" ]; then ps_have=$(sha256sum < "$ps_bin" | cut -d' ' -f1); fi
  ps_new=0
  if [ "$ps_have" != "$ps_sum" ]; then
    changed "install podstat $PODSTAT_VERSION"
    ps_new=1
    if [ "$MODE" = apply ]; then
      curl -fsSL --proto '=https' --retry 3 \
        "https://github.com/PodUtils/podstat/releases/download/v$PODSTAT_VERSION/podstat-$ps_target" \
        -o "$RUN_DIR/podstat" || fail_unit "download of podstat $PODSTAT_VERSION failed"
      [ "$(sha256sum < "$RUN_DIR/podstat" | cut -d' ' -f1)" = "$ps_sum" ] \
        || fail_unit "podstat $PODSTAT_VERSION does not match its pinned SHA-256; not installed"
      install -m 755 "$RUN_DIR/podstat" "$ps_bin"
    fi
  fi
  if [ ! -x "$ps_bin" ]; then finish_unit; return 0; fi
  # The unit is podstat's own, as this version renders it.
  "$ps_bin" service render --scope system > "$RUN_DIR/podstat.service" \
    || fail_unit "podstat service render failed"
  put_file /etc/systemd/system/podstat.service 644 < "$RUN_DIR/podstat.service"
  ps_restart=$PUT_CHANGED
  # ⚠ Its kernel stall watchdog reads /dev/kmsg, which the rendered unit hides
  # (PrivateDevices=yes) and which kernel.dmesg_restrict keeps from its dynamic
  # account without CAP_SYSLOG: the daemon then never sees a soft lockup while
  # `podstat --health`, run as root, says kmsg is available. PodUtils/podstat#5.
  put_file /etc/systemd/system/podstat.service.d/60-host-kmsg.conf 644 <<'EOF'
# Written by host.sh (unit podstat): /dev/kmsg, read-only, for the kernel stall
# watchdog. Everything else of the rendered sandbox stays.
[Service]
PrivateDevices=no
DevicePolicy=closed
DeviceAllow=/dev/kmsg r
CapabilityBoundingSet=CAP_SYSLOG
AmbientCapabilities=CAP_SYSLOG
EOF
  [ "$PUT_CHANGED" = 1 ] && ps_restart=1
  [ "$ps_new" = 1 ] && ps_restart=1
  # The noisy-neighbor canary, from a config file: the daemon reads one only
  # through --config, so a drop-in appends it to the rendered ExecStart. Every
  # field of [canary] is given, as podstat 0.1 has no defaults inside the table.
  ps_conf=/etc/podstat/daemon.toml
  ps_exec=/etc/systemd/system/podstat.service.d/61-host-config.conf
  if [ -n "$OPT_PODSTAT_CANARY" ]; then
    put_file "$ps_conf" 644 <<EOF
# Written by host.sh (unit podstat, --podstat-canary $OPT_PODSTAT_CANARY).
[canary]
enabled = true
interval_s = $(( OPT_PODSTAT_CANARY * 60 ))
max_host_cpu_pct = 20.0
max_wall_ms = 50
min_canary_ratio = 0.70
max_mem_ratio = 2.0
max_mem_spread = 2.5
max_fsync_ratio = 3.0
EOF
    [ "$PUT_CHANGED" = 1 ] && ps_restart=1
    ps_start=$(sed -n 's/^ExecStart=//p' "$RUN_DIR/podstat.service" | head -n 1)
    [ -n "$ps_start" ] || fail_unit "the rendered podstat unit has no ExecStart"
    printf '%s\n' '# Written by host.sh (unit podstat): the rendered command, with the config file.' \
      '[Service]' 'ExecStart=' "ExecStart=$ps_start --config $ps_conf" > "$RUN_DIR/podstat-exec.conf"
    put_file "$ps_exec" 644 < "$RUN_DIR/podstat-exec.conf"
    [ "$PUT_CHANGED" = 1 ] && ps_restart=1
    note "canary every $OPT_PODSTAT_CANARY min"
  else
    if [ -f "$ps_exec" ] || [ -f "$ps_conf" ]; then ps_restart=1; fi
    remove_file "$ps_exec"
    remove_file "$ps_conf"
  fi
  if [ "$MODE" = apply ] && [ "$ps_restart" = 1 ]; then daemon_reload; fi
  svc_enable_now podstat.service
  if [ "$MODE" = apply ] && [ "$ps_restart" = 1 ]; then run systemctl restart podstat.service; fi
  note "podstat $PODSTAT_VERSION"
  finish_unit
}

unit_containers() {
  if [ "$OPT_CONTAINERS" = none ]; then skip_unit "--containers none"; return 0; fi
  apt_install jq
  if [ "$MODE" != apply ] && ! command -v jq >/dev/null 2>&1; then
    note "jq is not installed yet; Docker and Podman not inspected"
    finish_unit
    return 0
  fi
  if in_list docker "$OPT_CONTAINERS"; then
    # Docker's own packages conflict with the distribution's.
    apt_purge docker.io docker-cli docker-doc docker-compose docker-buildx podman-docker containerd runc
    if [ ! -f /etc/apt/keyrings/docker.asc ]; then
      changed "Docker apt key"
      if [ "$MODE" = apply ]; then
        install -d -m 755 /etc/apt/keyrings
        curl -fsSL --retry 3 "https://download.docker.com/linux/$OS_ID/gpg" -o "$RUN_DIR/docker.asc"
        grep -q 'BEGIN PGP PUBLIC KEY BLOCK' "$RUN_DIR/docker.asc" || fail_unit "download.docker.com returned no key"
        install -m 644 "$RUN_DIR/docker.asc" /etc/apt/keyrings/docker.asc
      fi
    fi
    put_file /etc/apt/sources.list.d/docker.sources 644 <<EOF
# Written by host.sh (unit containers).
Types: deb
URIs: https://download.docker.com/linux/$OS_ID
Suites: $OS_CODENAME
Components: stable
Architectures: $ARCH
Signed-By: /etc/apt/keyrings/docker.asc
EOF
    if [ "$PUT_CHANGED" = 1 ]; then apt_update force; fi
    apt_install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
    if [ -f /etc/docker/daemon.json ]; then
      jq -S -s '.[0] * .[1]' /etc/docker/daemon.json - > "$RUN_DIR/daemon.json" <<EOF || fail_unit "/etc/docker/daemon.json is not valid JSON"
$(docker_daemon_json)
EOF
    else
      docker_daemon_json | jq -S . > "$RUN_DIR/daemon.json"
    fi
    # dockerd refuses to start on a key it does not know, so validate first.
    if [ "$MODE" = apply ] && command -v dockerd >/dev/null 2>&1 \
       && ! dockerd --validate --config-file "$RUN_DIR/daemon.json" >/dev/null 2>&1; then
      fail_unit "dockerd rejects the new daemon.json: $(dockerd --validate --config-file "$RUN_DIR/daemon.json" 2>&1 | head -n 1)"
    fi
    put_file /etc/docker/daemon.json 644 < "$RUN_DIR/daemon.json"
    co_restart=$PUT_CHANGED
    if [ -n "$DATA_DIR" ] && [ "$MODE" = apply ]; then mkdir -p "$DATA_DIR/docker"; fi
    # Socket activation: dockerd and containerd cost nothing until first use.
    if ! systemctl is-enabled --quiet docker.socket 2>/dev/null; then changed "enable docker.socket"; run systemctl enable --now docker.socket; fi
    for co_u in docker.service containerd.service; do
      if systemctl is-enabled --quiet "$co_u" 2>/dev/null; then changed "disable $co_u (socket-activated)"; run systemctl disable "$co_u"; fi
    done
    if [ "$MODE" = apply ] && [ "$co_restart" = 1 ] && systemctl is-active --quiet docker.service; then run systemctl restart docker.service; fi
    put_file /etc/systemd/system/host-docker-prune.service 644 <<'EOF'
# Written by host.sh (unit containers). Runs only when dockerd is already up,
# so the prune never starts a daemon that is waiting on its socket.
[Unit]
Description=Prune Docker images, containers and build cache older than a week

[Service]
Type=oneshot
ExecCondition=/bin/systemctl is-active --quiet docker.service
ExecStart=/usr/bin/docker system prune --all --force --filter until=168h
EOF
    co_t=$PUT_CHANGED
    put_file /etc/systemd/system/host-docker-prune.timer 644 <<'EOF'
# Written by host.sh (unit containers).
[Unit]
Description=Prune Docker daily

[Timer]
OnCalendar=daily
RandomizedDelaySec=1h
Persistent=true

[Install]
WantedBy=timers.target
EOF
    [ "$PUT_CHANGED" = 1 ] && co_t=1
    if [ "$co_t" = 1 ]; then daemon_reload; fi
    svc_enable_now host-docker-prune.timer
    if [ "$OPT_NO_USER" != 1 ] && id "$OPT_USER" >/dev/null 2>&1 && ! id -nG "$OPT_USER" | tr ' ' '\n' | grep -qx docker; then
      changed "$OPT_USER joins docker"
      run usermod -aG docker "$OPT_USER"
    fi
  fi
  if in_list podman "$OPT_CONTAINERS"; then
    case $OS_ID:$OS_CODENAME in
      debian:bookworm|ubuntu:jammy) note "podman skipped: $OS_CODENAME ships a podman too old for netavark and pasta" ;;
      *)
        apt_install podman crun uidmap passt netavark aardvark-dns catatonit dbus-user-session
        if [ "$OPT_NO_USER" != 1 ] && id "$OPT_USER" >/dev/null 2>&1; then
          for co_f in /etc/subuid /etc/subgid; do
            if ! grep -q "^$OPT_USER:" "$co_f" 2>/dev/null; then
              co_next=$(awk -F: 'BEGIN {m = 100000} {e = $2 + $3; if (e > m) m = e} END {print m}' "$co_f" 2>/dev/null || echo 100000)
              changed "$co_f range for $OPT_USER"
              if [ "$co_f" = /etc/subuid ]; then run usermod --add-subuids "$co_next-$(( co_next + 65535 ))" "$OPT_USER"
              else run usermod --add-subgids "$co_next-$(( co_next + 65535 ))" "$OPT_USER"; fi
            fi
          done
        fi
        put_file /etc/systemd/user/host-podman-prune.service 644 <<'EOF'
# Written by host.sh (unit containers): each user's rootless store.
[Unit]
Description=Prune this user's Podman images and containers older than a week
ConditionPathExists=%h/.local/share/containers/storage

[Service]
Type=oneshot
ExecStart=/usr/bin/podman system prune --all --force --filter until=168h
EOF
        co_t=$PUT_CHANGED
        put_file /etc/systemd/user/host-podman-prune.timer 644 <<'EOF'
# Written by host.sh (unit containers).
[Unit]
Description=Prune Podman daily

[Timer]
OnCalendar=daily
RandomizedDelaySec=1h
Persistent=true

[Install]
WantedBy=timers.target
EOF
        [ "$PUT_CHANGED" = 1 ] && co_t=1
        if [ ! -e /etc/systemd/user/timers.target.wants/host-podman-prune.timer ]; then
          changed "enable host-podman-prune.timer for every user"
          run systemctl --global enable host-podman-prune.timer
        fi
        if [ "$co_t" = 1 ]; then note "rootless podman prunes daily"; fi
        ;;
    esac
  fi
  finish_unit
}

# incus: Incus from the maintainer's own packages, for ephemeral instances.
# ⚠ Debian 13's incus 6.0.4 cannot run Docker inside an instance (fixed in 6.0.6
# and 6.19); Zabbly's builds can. Measured on this fleet: Incus 7.7, Docker CE
# 29.10.1 with runc 1.5.3 inside a container and inside a VM.
# ⚠ Without the ACL below, an instance reaches the whole tailnet as this host:
# Tailscale accepts any packet leaving on tailscale0, and Incus masquerades.
# ⚠ Every `incus ... create` reads YAML from stdin when stdin is not a terminal,
# so each call here gets </dev/null or it waits forever over SSH.
ZABBLY_FPR=4EFC590696CB15B87C73A3AD82CC8797C838DCFD

incus_q() { incus "$@" </dev/null 2>/dev/null; }

unit_incus() {
  if [ "$OPT_INCUS" != 1 ]; then skip_unit "not asked for (--incus)"; return 0; fi
  apt_install gnupg btrfs-progs curl
  if [ -n "$DATA_DIR" ]; then
    # Images, the pool's loop file and logs on the data disk, before first use.
    in_line="$DATA_DIR/incus /var/lib/incus none bind,x-systemd.requires-mounts-for=$DATA_DIR 0 0"
    if ! grep -qxF "$in_line" /etc/fstab; then
      if [ "$MODE" = apply ] && [ -d /var/lib/incus ] && ! mountpoint -q /var/lib/incus \
         && [ -n "$(ls -A /var/lib/incus 2>/dev/null)" ]; then
        fail_unit "/var/lib/incus already holds data; move it to $DATA_DIR/incus first"
      fi
      { cat /etc/fstab; printf '%s\n' "$in_line"; } > "$RUN_DIR/fstab"
      put_file /etc/fstab 644 < "$RUN_DIR/fstab"
    fi
    if [ "$MODE" = apply ] && ! mountpoint -q /var/lib/incus; then
      mkdir -p "$DATA_DIR/incus" /var/lib/incus
      run systemctl daemon-reload
      run mount /var/lib/incus
      changed "/var/lib/incus on $DATA_DIR"
    fi
  fi
  if [ ! -f /etc/apt/keyrings/zabbly.asc ]; then
    changed "Zabbly apt key"
    if [ "$MODE" = apply ]; then
      install -d -m 755 /etc/apt/keyrings
      curl -fsSL --retry 3 https://pkgs.zabbly.com/key.asc -o "$RUN_DIR/zabbly.asc"
      in_fpr=$(gpg --show-keys --with-colons "$RUN_DIR/zabbly.asc" 2>/dev/null | awk -F: '$1 == "fpr" {print $10; exit}')
      [ "$in_fpr" = "$ZABBLY_FPR" ] || fail_unit "the Zabbly key has fingerprint ${in_fpr:-none}, not $ZABBLY_FPR"
      install -m 644 "$RUN_DIR/zabbly.asc" /etc/apt/keyrings/zabbly.asc
    fi
  fi
  printf '# Written by host.sh (unit incus).\nTypes: deb\nURIs: https://pkgs.zabbly.com/incus/%s\nSuites: %s\nComponents: main\nArchitectures: %s\nSigned-By: /etc/apt/keyrings/zabbly.asc\n' \
    "$OPT_INCUS_CHANNEL" "$OS_CODENAME" "$ARCH" > "$RUN_DIR/zabbly.sources"
  put_file /etc/apt/sources.list.d/zabbly-incus.sources 644 < "$RUN_DIR/zabbly.sources"
  if [ "$PUT_CHANGED" = 1 ]; then apt_update force; fi
  # VMs need /dev/kvm; without it the container-only package saves QEMU's
  # disk and memory.
  if [ -c /dev/kvm ]; then in_pkg=incus; else in_pkg=incus-base; fi
  apt_install "$in_pkg"
  if [ "$MODE" != apply ] && ! command -v incus >/dev/null 2>&1; then finish_unit; return 0; fi
  in_fs=${DATA_DIR:-/}
  if [ "$OPT_INCUS_POOL" = auto ]; then
    in_gib=$(( $(df -Pm "$in_fs" | awk 'NR == 2 {print $2}') * 4 / 10 / 1024 ))
    [ "$in_gib" -ge 8 ] || in_gib=8
    [ "$in_gib" -le 200 ] || in_gib=200
  else
    in_gib=${OPT_INCUS_POOL%GiB}
  fi
  if ! incus_q storage show default >/dev/null; then
    changed "init: btrfs pool ${in_gib}GiB, incusbr0 $OPT_INCUS_SUBNET"
    cat > "$RUN_DIR/preseed.yaml" <<EOF
config:
  images.auto_update_interval: "0"
storage_pools:
- name: default
  driver: btrfs
  config:
    size: ${in_gib}GiB
networks:
- name: incusbr0
  type: bridge
  config:
    ipv4.address: $OPT_INCUS_SUBNET
    ipv4.nat: "true"
    ipv6.address: none
profiles:
- name: default
  devices:
    root: {type: disk, path: /, pool: default}
    eth0: {type: nic, name: eth0, network: incusbr0}
EOF
    if [ "$MODE" = apply ]; then
      step "+ incus admin init --preseed"
      incus admin init --preseed < "$RUN_DIR/preseed.yaml" >&2 || fail_unit "incus admin init failed"
    fi
  else
    # Grow the pool to the asked size; a btrfs loop pool is never shrunk here.
    in_cur=$(incus_q storage get default size | sed 's/GiB$//')
    case $in_cur in ''|*[!0-9]*) ;; *)
      if [ "$in_cur" -lt "$in_gib" ]; then
        changed "pool ${in_cur}GiB -> ${in_gib}GiB"
        run incus storage set default size="${in_gib}GiB" </dev/null
      elif [ "$in_cur" -gt "$in_gib" ]; then
        note "pool is ${in_cur}GiB, above the ${in_gib}GiB asked; not shrunk"
      fi ;;
    esac
    if [ "$(incus_q network get incusbr0 ipv4.address)" != "$OPT_INCUS_SUBNET" ]; then
      changed "incusbr0 $OPT_INCUS_SUBNET"
      run incus network set incusbr0 ipv4.address="$OPT_INCUS_SUBNET" </dev/null
    fi
  fi
  if [ "$MODE" != apply ] && ! incus_q network show incusbr0 >/dev/null; then finish_unit; return 0; fi
  # The ACL: the internet yes; the tailnet, link-local and cloud metadata,
  # private ranges and this host's public address no. Reject rules win over the
  # final allow whatever their order, and the bridge's own DHCP and DNS to the
  # host are handled before any ACL.
  in_pub=$(ip -4 -o addr show "$DEF_IF" 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -n 1)
  {
    printf '%s\n' 'description: Written by host.sh (unit incus). Instances reach the internet, nothing private.' 'egress:'
    for in_d in 100.64.0.0/10 169.254.0.0/16 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 ${in_pub:+$in_pub/32}; do
      printf '  - action: reject\n    destination: %s\n    state: enabled\n' "$in_d"
    done
    printf '%s\n' '  - action: allow' '    state: enabled' 'ingress: []' 'config: {}'
  } > "$RUN_DIR/acl.yaml"
  if ! incus_q network acl show eph-egress >/dev/null; then
    changed "ACL eph-egress"
    run incus network acl create eph-egress </dev/null
  fi
  incus_q network acl show eph-egress | sed -n '/^egress:/,/^ingress:/p' | grep -vE '^ +description: ""$' > "$RUN_DIR/acl.have" || true
  sed -n '/^egress:/,/^ingress:/p' "$RUN_DIR/acl.yaml" > "$RUN_DIR/acl.want"
  if ! cmp -s "$RUN_DIR/acl.have" "$RUN_DIR/acl.want"; then
    changed "ACL eph-egress rules"
    if [ "$MODE" = apply ]; then
      step "+ incus network acl edit eph-egress"
      incus network acl edit eph-egress < "$RUN_DIR/acl.yaml" >&2 || fail_unit "incus refused the ACL"
    fi
  fi
  for in_kv in security.acls=eph-egress security.acls.default.egress.action=reject security.acls.default.ingress.action=reject; do
    if [ "$(incus_q network get incusbr0 "${in_kv%%=*}")" != "${in_kv#*=}" ]; then
      changed "incusbr0 $in_kv"
      run incus network set incusbr0 "$in_kv" </dev/null
    fi
  done
  # Profiles: `docker` lets an instance run Docker inside; `eph` is the base of
  # an ephemeral instance (its own id range, /dev/net/tun for its tailscaled).
  for in_p in docker eph; do
    if ! incus_q profile show "$in_p" >/dev/null; then
      changed "profile $in_p"
      run incus profile create "$in_p" </dev/null
    fi
  done
  for in_kv in docker:security.nesting=true docker:security.syscalls.intercept.mknod=true \
               docker:security.syscalls.intercept.setxattr=true eph:security.idmap.isolated=true \
               eph:boot.autostart=false eph:limits.memory.enforce=hard eph:limits.processes=4096; do
    in_p=${in_kv%%:*}
    in_k=${in_kv#*:}
    if [ "$(incus_q profile get "$in_p" "${in_k%%=*}")" != "${in_k#*=}" ]; then
      changed "profile $in_p ${in_k}"
      run incus profile set "$in_p" "$in_k" </dev/null
    fi
  done
  if ! incus_q profile device show eph | grep -q '^tun:'; then
    changed "profile eph device tun"
    run incus profile device add eph tun unix-char path=/dev/net/tun </dev/null
  fi
  if [ "$OPT_INCUS_ADMIN_USER" = 1 ] && [ "$OPT_NO_USER" != 1 ] && id "$OPT_USER" >/dev/null 2>&1 \
     && getent group incus-admin >/dev/null 2>&1 && ! id -nG "$OPT_USER" | tr ' ' '\n' | grep -qx incus-admin; then
    changed "$OPT_USER joins incus-admin"
    run usermod -aG incus-admin "$OPT_USER"
  fi
  note "Incus $(incus_q version | sed -n 's/^Server version: //p') ($in_pkg), pool ${in_gib}GiB, $OPT_INCUS_SUBNET"
  finish_unit
}

ts_pref() { tailscale debug prefs 2>/dev/null | jq -r "$1" 2>/dev/null || true; }

# tailscale-ws: Tailscale with PodUtils/static-pkgs' patch queue (DERP over
# WebSocket, the receive path), one static tarball per architecture from the
# release, checked against the SHA-256 pinned here, never a script piped from
# the network. A deployment's own pin (vps-setup's tailscale-ws.pin) passes
# --tailscale-ws VER=SHA256 instead, and a local rebuild with no release comes
# in with --artifact-file tailscale-ws=FILE. The stock apt package stays: its
# unit, the tailscale user and /var/lib/tailscale are what the patched daemon
# runs with, so a rollback is the drop-in removed and one restart.
TAILSCALE_WS_VERSION=1.106.4.4
TSWS_PINNED_SHA256_AMD64=7c2d26a69846bc181b4ad59372988898059561244917ad4060cfd9c307b9b5a5
TSWS_PINNED_SHA256_ARM64=38490333d1eb34af7cb44714930a8d4c8a95e30bc302ad24219b22b238065a7e
TSWS_RELEASES=https://github.com/PodUtils/static-pkgs/releases/download
TSWS_LIB=/usr/local/lib/tailscale-ws
TSWS_DROPIN=/etc/systemd/system/tailscaled.service.d
TSWS_STABLE_URL='https://pkgs.tailscale.com/stable/?mode=json'

# The running tailscaled's executable, or nothing.
ts_daemon_exe() {
  tde_pid=$(systemctl show -p MainPID --value tailscaled.service 2>/dev/null || true)
  case $tde_pid in ''|0) return 0 ;; esac
  readlink "/proc/$tde_pid/exe" 2>/dev/null || true
}

ts_backend() { tailscale status --json 2>/dev/null | jq -r '.BackendState // empty' 2>/dev/null || true; }

# ts_restart [STATE]: restart tailscaled and wait until it is back in the state
# it had (or STATE; Running: on the tailnet again), at most 60 s. 0 when it is, 1 when the
# restart failed or it did not come back. Called from an if, so errexit is off
# in here and every step is checked by hand.
ts_restart() {
  tr_was=${1:-$(ts_backend)}
  case $tr_was in ''|NoState|Starting) tr_was=Running ;; esac
  if [ "$MODE" != apply ]; then
    step "would run: systemctl daemon-reload; systemctl restart tailscaled.service"
    return 0
  fi
  # Tailscale SSH sessions live in tailscaled's cgroup: the restart ends them.
  tr_sess=$(pgrep -c -f 'tailscaled be-child ssh --login' 2>/dev/null) || tr_sess=0
  [ "$tr_sess" = 0 ] || note "the restart ended $tr_sess Tailscale SSH session(s)"
  systemctl daemon-reload >&2 || return 1
  step "+ systemctl restart tailscaled.service"
  systemctl restart tailscaled.service >&2 || return 1
  tr_i=0
  while [ "$tr_i" -lt 60 ]; do
    [ "$(ts_backend)" = "$tr_was" ] && return 0
    tr_i=$((tr_i + 1))
    sleep 1
  done
  return 1
}

# ts_snapshot / ts_restore: what tailscaled runs with (the two drop-ins and the
# CLI link), kept in the run directory before a swap and put back when the
# swap does not come up.
ts_snapshot() {
  mkdir -p "$RUN_DIR/ts-prev"
  for tsn_f in 50-tailscale-ws.conf 51-cpuweight.conf; do
    rm -f "${RUN_DIR:?}/ts-prev/${tsn_f:?}" "${RUN_DIR:?}/ts-prev/${tsn_f:?}.absent"
    if [ -f "$TSWS_DROPIN/$tsn_f" ]; then cp -p "$TSWS_DROPIN/$tsn_f" "$RUN_DIR/ts-prev/$tsn_f"
    else : > "$RUN_DIR/ts-prev/$tsn_f.absent"; fi
  done
  readlink /usr/local/bin/tailscale > "$RUN_DIR/ts-prev/link" 2>/dev/null || : > "$RUN_DIR/ts-prev/link"
  ts_daemon_exe > "$RUN_DIR/ts-prev/exe"
  ts_backend > "$RUN_DIR/ts-prev/state"
}
ts_restore() {
  for tsn_f in 50-tailscale-ws.conf 51-cpuweight.conf; do
    if [ -f "$RUN_DIR/ts-prev/$tsn_f.absent" ]; then rm -f "${TSWS_DROPIN:?}/${tsn_f:?}"
    else mkdir -p "$TSWS_DROPIN"; cp -p "$RUN_DIR/ts-prev/$tsn_f" "$TSWS_DROPIN/$tsn_f"; fi
  done
  tsn_l=$(cat "$RUN_DIR/ts-prev/link")
  if [ -n "$tsn_l" ]; then ln -sfn "$tsn_l" /usr/local/bin/tailscale; else rm -f /usr/local/bin/tailscale; fi
}

# ts_swap WHAT: after a restart that did not come back: put the previous
# drop-ins and link back, restart again, and fail the unit, so nothing after it
# (never `tailscale up`) runs against a daemon that is down.
ts_swap() {
  warn "tailscale: $1 did not come up within 60 s; rolling back to $(cat "$RUN_DIR/ts-prev/exe")"
  # Stop the failing daemon first (it may be in Restart=on-failure's loop), and
  # clear systemd's start limit, or the restart below is refused.
  systemctl stop tailscaled.service >/dev/null 2>&1 || true
  systemctl reset-failed tailscaled.service >/dev/null 2>&1 || true
  ts_restore
  if ts_restart "$(cat "$RUN_DIR/ts-prev/state")"; then
    fail_unit "$1 did not come up: rolled back to $(cat "$RUN_DIR/ts-prev/exe"), tailscaled is $(ts_backend)"
  fi
  fail_unit "$1 did not come up, and the rollback to $(cat "$RUN_DIR/ts-prev/exe") did not either: tailscaled is $(ts_backend) (journalctl -u tailscaled)"
}

# The three members' SHA-256, one line, as kept in .members.sha256.
ts_members() {
  for tm_b in tailscaled tailscale derper; do
    printf '%s ' "$(sha256sum < "$1/bin/$tm_b" 2>/dev/null | cut -d' ' -f1)"
  done
}

# The version of the tailscale-ws build tailscaled runs now, or nothing.
ts_running_ws() {
  trw=$(ts_daemon_exe)
  case $trw in
    "$TSWS_LIB"/*/bin/tailscaled*) trw=${trw#"$TSWS_LIB"/}; printf '%s' "${trw%%/*}" ;;
  esac
}

# ws: the pinned build installed, the drop-ins, the CLI link and the apt hold,
# then tailscaled restarted on it when anything it runs with changed; rolled
# back by itself when it does not come up.
ts_build_ws() {
  tw_ver=$TAILSCALE_WS_VERSION
  case $ARCH in
    amd64|x86_64) tw_arch=amd64; tw_sum=$TSWS_PINNED_SHA256_AMD64 ;;
    arm64|aarch64) tw_arch=arm64; tw_sum=$TSWS_PINNED_SHA256_ARM64 ;;
    *) fail_unit "no tailscale-ws pin for $ARCH; use --tailscale-build stock" ;;
  esac
  if [ -n "$OPT_TS_WS" ]; then tw_ver=${OPT_TS_WS%%=*}; tw_sum=${OPT_TS_WS#*=}; fi
  tw_base=$(printf '%s' "$tw_ver" | cut -d. -f1-3)
  tw_dir=$TSWS_LIB/$tw_ver
  # The version gate: a newer daemon's state is never run by an older one, and
  # the CLI of the package would not match the daemon. The host stays as it is,
  # the rest of the unit still runs, and the unit fails at its end.
  tw_apt=$(dpkg-query -W -f='${Version}' tailscale 2>/dev/null || true)
  if [ -n "$tw_apt" ] && dpkg --compare-versions "$tw_apt" gt "$tw_base"; then
    changed "apt tailscale $tw_apt is newer than tailscale-ws $tw_ver (base $tw_base): not swapped; rebuild tailscale-ws on $tw_apt, or --tailscale-build stock"
    [ "$MODE" != apply ] || TS_BUILD_FAIL="apt tailscale $tw_apt is newer than tailscale-ws $tw_ver: not swapped"
    return 0
  fi
  # No silent downgrade: a pin moved back to an older build than the one that
  # runs needs --tailscale-ws-downgrade.
  tw_run=$(ts_running_ws)
  if [ -n "$tw_run" ] && [ "$tw_run" != "$tw_ver" ] && dpkg --compare-versions "$tw_run" gt "$tw_ver" \
     && [ "$OPT_TS_WS_DOWNGRADE" != 1 ]; then
    changed "tailscale-ws $tw_run runs, and $tw_ver is older: not swapped (--tailscale-ws-downgrade to mean it)"
    [ "$MODE" != apply ] || TS_BUILD_FAIL="tailscale-ws $tw_ver is older than the running $tw_run: not swapped"
    return 0
  fi
  tw_new=0
  if [ ! -x "$tw_dir/bin/tailscaled" ] || [ "$(cat "$tw_dir/.tarball.sha256" 2>/dev/null || true)" != "$tw_sum" ] \
     || [ "$(ts_members "$tw_dir")" != "$(cat "$tw_dir/.members.sha256" 2>/dev/null || true)" ]; then
    tw_new=1
    changed "install tailscale-ws $tw_ver"
    if [ "$MODE" = apply ]; then
      tw_src=$(artifact_file tailscale-ws)
      if [ -n "$tw_src" ]; then
        [ -r "$tw_src" ] || fail_unit "cannot read --artifact-file tailscale-ws=$tw_src"
        cp "$tw_src" "$RUN_DIR/tailscale-ws.tar.gz"
      else
        curl -fsSL --retry 3 -o "$RUN_DIR/tailscale-ws.tar.gz" \
          "$TSWS_RELEASES/tailscale-ws-$tw_ver/tailscale-ws-$tw_ver-linux-$tw_arch.tar.gz" \
          || fail_unit "download of tailscale-ws $tw_ver failed"
      fi
      [ "$(sha256sum < "$RUN_DIR/tailscale-ws.tar.gz" | cut -d' ' -f1)" = "$tw_sum" ] \
        || fail_unit "tailscale-ws $tw_ver does not match its pinned SHA-256; not installed"
      rm -rf "${tw_dir:?}.new"
      mkdir -p "$tw_dir.new"
      # Root's binaries: owned by root, whatever the archive says.
      tar -xzf "$RUN_DIR/tailscale-ws.tar.gz" -C "$tw_dir.new" --no-same-owner --no-same-permissions \
        ./bin/tailscaled ./bin/tailscale ./bin/derper \
        || { rm -rf "${tw_dir:?}.new"; fail_unit "the tailscale-ws tarball lacks bin/tailscaled, bin/tailscale or bin/derper"; }
      chown -R root:root "$tw_dir.new"
      chmod 755 "$tw_dir.new" "$tw_dir.new/bin" "$tw_dir.new/bin/tailscaled" "$tw_dir.new/bin/tailscale" "$tw_dir.new/bin/derper"
      "$tw_dir.new/bin/tailscaled" --version 2>/dev/null | head -n 1 | grep -qx "$tw_base" \
        || { rm -rf "${tw_dir:?}.new"; fail_unit "the tailscale-ws tarball's tailscaled is not version $tw_base"; }
      printf '%s\n' "$tw_sum" > "$tw_dir.new/.tarball.sha256"
      ts_members "$tw_dir.new" > "$tw_dir.new/.members.sha256"
    fi
  fi
  if [ "$MODE" = apply ]; then
    ts_snapshot
    # A reinstall over the directory tailscaled runs from keeps the old one
    # beside it until the swap is confirmed.
    if [ -d "$tw_dir.new" ]; then
      rm -rf "${tw_dir:?}.prev"
      if [ -d "$tw_dir" ]; then mv "$tw_dir" "$tw_dir.prev"; fi
      mv "$tw_dir.new" "$tw_dir"
    fi
  fi
  {
    printf '# Written by host.sh (unit tailscale, --tailscale-build ws): tailscale-ws %s of\n' "$tw_ver"
    printf '# PodUtils/static-pkgs over the stock package, whose unit, user and state stay.\n'
    printf '[Service]\n'
    for tw_kv in $OPT_TS_WS_KNOBS; do printf 'Environment=%s\n' "$tw_kv"; done
    # shellcheck disable=SC2016 # ${PORT} and $FLAGS are systemd's, from /etc/default/tailscaled
    printf 'ExecStart=\nExecStart=%s/bin/tailscaled --state=/var/lib/tailscale/tailscaled.state --socket=/run/tailscale/tailscaled.sock --port=${PORT} $FLAGS\n' "$tw_dir"
    printf 'ExecStopPost=\nExecStopPost=%s/bin/tailscaled --cleanup\n' "$tw_dir"
  } > "$RUN_DIR/50-tailscale-ws.conf"
  put_file "$TSWS_DROPIN/50-tailscale-ws.conf" 644 < "$RUN_DIR/50-tailscale-ws.conf"
  tw_restart=$PUT_CHANGED
  put_file "$TSWS_DROPIN/51-cpuweight.conf" 644 <<'EOF'
# Written by host.sh (unit tailscale, --tailscale-build ws): tailscaled ahead of
# the sessions (CPUWeight 100) on a busy host, so the tailnet does not take their jitter.
[Service]
CPUWeight=200
EOF
  [ "$PUT_CHANGED" = 0 ] || tw_restart=1
  if [ "$(readlink /usr/local/bin/tailscale 2>/dev/null || true)" != "$tw_dir/bin/tailscale" ]; then
    changed "link /usr/local/bin/tailscale"
    run ln -sfn "$tw_dir/bin/tailscale" /usr/local/bin/tailscale
  fi
  if ! apt-mark showhold 2>/dev/null | grep -qx tailscale; then
    changed "hold the apt package tailscale"
    run apt-mark hold tailscale >/dev/null
  fi
  tw_exe=$(ts_daemon_exe)
  if [ "$tw_restart" = 1 ] || [ "$tw_new" = 1 ] || [ "$tw_exe" != "$tw_dir/bin/tailscaled" ]; then
    [ "$tw_exe" = "$tw_dir/bin/tailscaled" ] || changed "tailscaled runs ${tw_exe:-nothing}, not tailscale-ws $tw_ver"
    changed "restart tailscaled"
    if ! ts_restart; then
      # The previous build directory comes back with the previous drop-ins;
      # a build that was new here and never ran goes.
      if [ -d "$tw_dir.prev" ]; then rm -rf "${tw_dir:?}"; mv "$tw_dir.prev" "$tw_dir"
      elif [ "$tw_new" = 1 ]; then
        case $(cat "$RUN_DIR/ts-prev/exe") in "$tw_dir"/*) ;; *) rm -rf "${tw_dir:?}" ;; esac
      fi
      ts_swap "tailscale-ws $tw_ver"
    fi
  fi
  # The running daemon is this build: its long version names the pinned queue.
  if [ -n "$OPT_TS_WS_QUEUE" ] && command -v tailscale >/dev/null 2>&1 && [ "$(ts_daemon_exe)" = "$tw_dir/bin/tailscaled" ]; then
    tw_long=$(tailscale version --daemon --json 2>/dev/null | jq -r '.daemonLong // empty' 2>/dev/null || true)
    case $tw_long in
      *-g"$(printf '%.9s' "$OPT_TS_WS_QUEUE")") ;;
      *) changed "the daemon reports ${tw_long:-nothing}, not the pinned queue $OPT_TS_WS_QUEUE"
         [ "$MODE" != apply ] || TS_BUILD_FAIL="the daemon reports ${tw_long:-nothing}, not the pinned queue $OPT_TS_WS_QUEUE" ;;
    esac
  fi
  if [ "$MODE" = apply ]; then
    # Only after the swap is confirmed: the build it came from stays (one step
    # back by hand), older ones go.
    tw_from=$(cat "$RUN_DIR/ts-prev/exe" 2>/dev/null || true)
    rm -rf "${tw_dir:?}.prev"
    for tw_old in "$TSWS_LIB"/*; do
      [ -d "$tw_old" ] || continue
      [ "$tw_old" = "$tw_dir" ] && continue
      case $tw_from in "$tw_old"/*) continue ;; esac
      rm -rf "${tw_old:?}"
    done
  fi
  # Behind upstream stable is drift: the 3-day rule for security releases.
  tw_stable=$(curl -fsS --max-time 10 "$TSWS_STABLE_URL" 2>/dev/null | jq -r '.TarballsVersion // empty' 2>/dev/null || true)
  if [ -z "$tw_stable" ]; then
    note "upstream stable not read ($TSWS_STABLE_URL)"
  elif dpkg --compare-versions "$tw_base" lt "$tw_stable"; then
    if [ "$MODE" = apply ]; then
      note "tailscale-ws $tw_ver is behind upstream stable $tw_stable"
    else
      changed "tailscale-ws $tw_ver is behind upstream stable $tw_stable"
    fi
  fi
  note "tailscale-ws $tw_ver"
}

# stock: everything ws put in place goes, and tailscaled runs the package's
# binary, never one older than the ws build it leaves (whose state may be
# newer); a restart that does not come up puts ws back.
ts_build_stock() {
  ts_mine=0
  ts_restart_needed=0
  if [ -e "$TSWS_DROPIN/50-tailscale-ws.conf" ] || [ -e "$TSWS_DROPIN/51-cpuweight.conf" ]; then
    ts_mine=1
    ts_restart_needed=1
  fi
  if [ -d "$TSWS_LIB" ]; then ts_mine=1; fi
  ts_left=$(ts_running_ws)
  if [ -n "$ts_left" ]; then
    ts_left_base=$(printf '%s' "$ts_left" | cut -d. -f1-3)
    ts_apt=$(dpkg-query -W -f='${Version}' tailscale 2>/dev/null || true)
    if [ -z "$ts_apt" ] || dpkg --compare-versions "$ts_apt" lt "$ts_left_base"; then
      changed "the apt package tailscale ${ts_apt:-none} is older than the tailscale-ws $ts_left it would replace: upgrade it first"
      if [ "$MODE" = apply ]; then
        run apt-mark unhold tailscale >/dev/null
        apt_update force
        apt_get install --only-upgrade tailscale || true
        ts_apt=$(dpkg-query -W -f='${Version}' tailscale 2>/dev/null || true)
      fi
      if [ -z "$ts_apt" ] || dpkg --compare-versions "$ts_apt" lt "$ts_left_base"; then
        if [ "$MODE" = apply ]; then
          run apt-mark hold tailscale >/dev/null
          fail_unit "stock ${ts_apt:-none} is older than the running tailscale-ws $ts_left (base $ts_left_base): not rolled back onto newer state; wait for apt, or stay on ws"
        fi
        return 0
      fi
    fi
  fi
  if [ "$MODE" = apply ]; then ts_snapshot; fi
  remove_file "$TSWS_DROPIN/50-tailscale-ws.conf"
  remove_file "$TSWS_DROPIN/51-cpuweight.conf"
  case $(readlink /usr/local/bin/tailscale 2>/dev/null || true) in
    "$TSWS_LIB"/*) remove_file /usr/local/bin/tailscale ;;
  esac
  if [ "$ts_mine" = 1 ] && apt-mark showhold 2>/dev/null | grep -qx tailscale; then
    changed "release the hold on the apt package tailscale"
    run apt-mark unhold tailscale >/dev/null
  fi
  ts_exe=$(ts_daemon_exe)
  case $ts_exe in
    "$TSWS_LIB"/*) changed "tailscaled runs $ts_exe, not the package's"; ts_restart_needed=1 ;;
  esac
  if [ "$ts_restart_needed" = 1 ]; then
    changed "restart tailscaled on the package's binary"
    if ! ts_restart; then
      [ -z "$ts_left" ] || run apt-mark hold tailscale >/dev/null
      ts_swap "the stock tailscaled"
    fi
  fi
  if [ -d "$TSWS_LIB" ]; then
    changed "remove $TSWS_LIB"
    [ "$MODE" != apply ] || rm -rf "${TSWS_LIB:?}"
  fi
  if [ "$MODE" = apply ]; then rmdir "$TSWS_DROPIN" 2>/dev/null || true; fi
}

unit_tailscale() {
  if [ -z "$OPT_TS_KEY" ] && ! command -v tailscale >/dev/null 2>&1; then
    skip_unit "no --tailscale-key and tailscale is not installed"
    return 0
  fi
  apt_install jq ethtool
  if [ ! -f /usr/share/keyrings/tailscale-archive-keyring.gpg ]; then
    changed "Tailscale apt key"
    if [ "$MODE" = apply ]; then
      curl -fsSL --retry 3 "https://pkgs.tailscale.com/stable/$OS_ID/$OS_CODENAME.noarmor.gpg" -o "$RUN_DIR/tailscale.gpg"
      [ -s "$RUN_DIR/tailscale.gpg" ] || fail_unit "pkgs.tailscale.com returned no key"
      install -m 644 "$RUN_DIR/tailscale.gpg" /usr/share/keyrings/tailscale-archive-keyring.gpg
    fi
  fi
  printf '# Written by host.sh (unit tailscale).\ndeb [signed-by=/usr/share/keyrings/tailscale-archive-keyring.gpg] https://pkgs.tailscale.com/stable/%s %s main\n' \
    "$OS_ID" "$OS_CODENAME" > "$RUN_DIR/tailscale.list"
  put_file /etc/apt/sources.list.d/tailscale.list 644 < "$RUN_DIR/tailscale.list"
  if [ "$PUT_CHANGED" = 1 ]; then apt_update force; fi
  apt_install tailscale tailscale-archive-keyring
  svc_enable_now tailscaled
  if [ "$MODE" != apply ] && ! command -v tailscale >/dev/null 2>&1; then finish_unit; return 0; fi
  # The build before the settings, so the join and `tailscale set` talk to the
  # daemon that stays. (A case, not an if: errexit holds inside the function.)
  case $OPT_TS_BUILD in
    ws) ts_build_ws ;;
    *) ts_build_stock ;;
  esac
  ts_name=${OPT_HOSTNAME:-$(hostname)}
  ts_state=$(tailscale status --json 2>/dev/null | jq -r '.BackendState // empty' 2>/dev/null || true)
  ts_want_ssh=true
  [ "$OPT_TS_SSH" = yes ] || ts_want_ssh=false
  if [ "$ts_state" != Running ]; then
    [ -n "$OPT_TS_KEY" ] || fail_unit "not logged in (state ${ts_state:-unknown}) and no --tailscale-key"
    [ -r "$OPT_TS_KEY" ] || fail_unit "cannot read the auth key file $OPT_TS_KEY"
    changed "join the tailnet as $ts_name"
    set -- --auth-key="file:$OPT_TS_KEY" --hostname="$ts_name" --ssh="$ts_want_ssh" --accept-dns=true \
      --accept-routes=false --reset --accept-risk=all --timeout=120s
    if [ "$OPT_EXIT_NODE" = 1 ]; then set -- "$@" --advertise-exit-node; fi
    if [ -n "$OPT_TS_TAGS" ]; then set -- "$@" --advertise-tags="$OPT_TS_TAGS"; fi
    run tailscale up "$@"
  else
    ts_want_exit=false
    [ "$OPT_EXIT_NODE" = 1 ] && ts_want_exit=true
    ts_have_exit=$(ts_pref '((.AdvertiseRoutes // []) | index("0.0.0.0/0")) != null')
    if [ "$(ts_pref .Hostname)" != "$ts_name" ] || [ "$(ts_pref .RunSSH)" != "$ts_want_ssh" ] \
       || [ "$(ts_pref .CorpDNS)" != true ] || [ "$(ts_pref .RouteAll)" != false ] \
       || [ "$ts_have_exit" != "$ts_want_exit" ]; then
      changed "tailscale settings"
      run tailscale set --hostname="$ts_name" --ssh="$ts_want_ssh" --accept-dns=true --accept-routes=false \
        --advertise-exit-node="$ts_want_exit" --accept-risk=all
    fi
    ts_tags=$(ts_pref '(.AdvertiseTags // []) | join(",")')
    if [ -n "$OPT_TS_TAGS" ] && [ "$ts_tags" != "$OPT_TS_TAGS" ]; then
      note "advertised tags are '$ts_tags', not '$OPT_TS_TAGS': change them through the tailnet API"
    fi
  fi
  # Tailscale's own updater would replace the package under the patched daemon:
  # off with ws (the package is held too), on with stock.
  ts_want_au=true
  [ "$OPT_TS_BUILD" = stock ] || ts_want_au=false
  if [ "$(ts_pref .AutoUpdate.Apply)" != "$ts_want_au" ]; then
    changed "auto-update $ts_want_au"
    run tailscale set --auto-update="$ts_want_au"
  fi
  if [ "$OPT_EXIT_NODE" = 1 ]; then
    # Tailscale's Linux exit-node advice (kb/1320); tailscaled warns but does not
    # apply it, and Debian has no networkd-dispatcher by default.
    put_file /etc/systemd/system/host-udp-gro.service 644 <<'EOF'
# Written by host.sh (unit tailscale): UDP GRO forwarding on the default-route
# interface, for a tailnet exit node (tailscale.com/kb/1320).
[Unit]
Description=UDP GRO forwarding for the Tailscale exit node
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'dev=$(ip -4 route show default | sed -n "s/.* dev \\([^ ]*\\).*/\\1/p" | head -n 1); if [ -n "$dev" ]; then /usr/sbin/ethtool -K "$dev" rx-udp-gro-forwarding on rx-gro-list off || true; fi'

[Install]
WantedBy=multi-user.target
EOF
    if [ "$PUT_CHANGED" = 1 ]; then daemon_reload; if [ "$MODE" = apply ]; then systemctl restart host-udp-gro.service || true; fi; fi
    svc_enable_now host-udp-gro.service
  fi
  if [ "$MODE" = apply ]; then
    note "$(tailscale ip -4 2>/dev/null | head -n 1) as $(ts_pref .Hostname)"
  fi
  # A build refused above (the version gate, a downgrade, a queue mismatch)
  # left the host as it was; the rest of the unit ran, and the unit fails.
  if [ -n "$TS_BUILD_FAIL" ]; then
    fail_unit "$TS_BUILD_FAIL"
    return 1
  fi
  finish_unit
}

# The Origin and Label of every third-party repository this script added, read
# from apt itself rather than written down here, so a renamed label follows.
third_party_origins() {
  apt-cache policy 2>/dev/null | awk '
    /https:\/\/(download\.docker\.com|pkgs\.tailscale\.com|pkgs\.zabbly\.com)/ { want = 1; next }
    want && /release / {
      o = ""; l = ""
      n = split($0, f, ",")
      for (i = 1; i <= n; i++) {
        sub(/^.*release /, "", f[i])
        if (f[i] ~ /^o=/) o = substr(f[i], 3)
        if (f[i] ~ /^l=/) l = substr(f[i], 3)
      }
      if (o != "") print "        \"origin=" o (l != "" ? ",label=" l : "") "\";"
      want = 0
    }' | sort -u
}

unit_updates() {
  apt_install unattended-upgrades needrestart
  put_file /etc/apt/apt.conf.d/20auto-upgrades 644 <<'EOF'
// Written by host.sh (unit updates).
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Download-Upgradeable-Packages "1";
APT::Periodic::Unattended-Upgrade "1";
APT::Periodic::AutocleanInterval "7";
EOF
  # ${distro_codename} is for unattended-upgrades to expand, not this shell.
  # shellcheck disable=SC2016
  case $OS_ID in
    debian)
      up_origins='        "origin=Debian,codename=${distro_codename},label=Debian";
        "origin=Debian,codename=${distro_codename}-updates";
        "origin=Debian,codename=${distro_codename}-security,label=Debian-Security";
        "origin=Debian,codename=${distro_codename},label=Debian-Security";' ;;
    ubuntu)
      up_origins='        "origin=Ubuntu,archive=${distro_codename}";
        "origin=Ubuntu,archive=${distro_codename}-updates";
        "origin=Ubuntu,archive=${distro_codename}-security";' ;;
  esac
  {
    printf '%s\n' '// Written by host.sh (unit updates). 50unattended-upgrades stays the' \
      '// package default; this file adds the stable updates, the repositories this' \
      '// script added, and a reboot window. WithUsers: an open agent session must not' \
      '// block the reboot forever.' 'Unattended-Upgrade::Origins-Pattern {'
    printf '%s\n' "$up_origins"
    if [ "$OPT_OPENSSH" = backports ] && [ "$OS_ID" = debian ]; then
      # shellcheck disable=SC2016
      printf '%s\n' '        "origin=Debian Backports,codename=${distro_codename}-backports,label=Debian Backports";'
    fi
    third_party_origins
    printf '%s\n' '};' \
      'Unattended-Upgrade::Remove-Unused-Kernel-Packages "true";' \
      'Unattended-Upgrade::Remove-New-Unused-Dependencies "true";' \
      'Unattended-Upgrade::Remove-Unused-Dependencies "true";' \
      'Unattended-Upgrade::Automatic-Reboot "true";' \
      "Unattended-Upgrade::Automatic-Reboot-Time \"$OPT_REBOOT_TIME\";" \
      'Unattended-Upgrade::Automatic-Reboot-WithUsers "true";' \
      'Unattended-Upgrade::SyslogEnable "true";'
  } > "$RUN_DIR/52unattended"
  put_file /etc/apt/apt.conf.d/52unattended-upgrades-local 644 < "$RUN_DIR/52unattended"
  # The upgrade runs well before the reboot window.
  up_h=${OPT_REBOOT_TIME%%:*}
  up_h=${up_h#0}
  up_at=$(( (up_h + 22) % 24 ))
  printf '# Written by host.sh (unit updates): upgrade two hours before the reboot window.\n[Timer]\nOnCalendar=\nOnCalendar=*-*-* %02d:%s\nRandomizedDelaySec=30m\n' \
    "$up_at" "${OPT_REBOOT_TIME#*:}" > "$RUN_DIR/apt-timer.conf"
  put_file /etc/systemd/system/apt-daily-upgrade.timer.d/override.conf 644 < "$RUN_DIR/apt-timer.conf"
  if [ "$PUT_CHANGED" = 1 ]; then daemon_reload; fi
  put_file /etc/needrestart/conf.d/50-autorestart.conf 644 <<'EOF'
# Written by host.sh (unit updates): restart services after a library update
# without asking; there is nobody to ask.
$nrconf{restart} = 'a';
EOF
  svc_enable_now unattended-upgrades apt-daily.timer apt-daily-upgrade.timer
  note "reboot window $OPT_REBOOT_TIME"
  finish_unit
}

unit_ipv6() {
  i6_file=/etc/sysctl.d/64-ipv6.conf
  case $OPT_IPV6 in
    keep) skip_unit "--ipv6 keep"; return 0 ;;
    enable)
      remove_file "$i6_file"
      if [ "$MODE" = apply ] && [ "$V6_OFF" = 1 ]; then
        sysctl -q -w net.ipv6.conf.all.disable_ipv6=0 net.ipv6.conf.default.disable_ipv6=0
        changed "IPv6 on"
      fi
      finish_unit
      return 0 ;;
    auto)
      if [ "$HAS_V6" = 1 ]; then note "kept: global IPv6 address and default route"; finish_unit; return 0; fi ;;
  esac
  put_file "$i6_file" 644 <<'EOF'
# Written by host.sh (unit ipv6): this host has no IPv6 route, so IPv6 is off
# everywhere but loopback, where some services bind ::1.
# Undo: sh host.sh --only ipv6 --ipv6 enable
net.ipv6.conf.all.disable_ipv6 = 1
net.ipv6.conf.default.disable_ipv6 = 1
net.ipv6.conf.lo.disable_ipv6 = 0
EOF
  if [ "$MODE" = apply ] && [ "$PUT_CHANGED" = 1 ]; then run sysctl -q -p "$i6_file"; fi
  finish_unit
}

BLOAT_PACKAGES='popularity-contest reportbug installation-report laptop-detect tasksel tasksel-data os-prober debian-faq doc-debian discover eject'

unit_cleanup() {
  # Removing tasksel removes task-ssh-server with it; sshd must not follow it
  # out with the autoremove below.
  for cl_p in openssh-server sudo; do
    if pkg_installed "$cl_p" && apt-mark showauto "$cl_p" | grep -q .; then
      changed "mark manual: $cl_p"
      run apt-mark manual "$cl_p" >/dev/null
    fi
  done
  cl_bloat=$BLOAT_PACKAGES
  # cloud-init depends on eject on Debian: purging eject purges it too.
  if [ "$OPT_CLOUD_INIT" = keep ] && pkg_installed cloud-init; then
    cl_bloat=$(printf '%s\n' "$cl_bloat" | tr ' ' '\n' | grep -vx eject | tr '\n' ' ')
  fi
  # shellcheck disable=SC2086
  apt_purge $cl_bloat
  # Two network managers for one interface: a provider image that wrote both a
  # netplan file (rendered by systemd-networkd) and /etc/network/interfaces gets
  # a networking.service that fails at every boot with "Address already
  # assigned", because networkd brought the interface up first.
  if systemctl is-failed --quiet networking.service 2>/dev/null && systemctl is-active --quiet systemd-networkd      && [ -n "$DEF_IF" ] && networkctl status "$DEF_IF" 2>/dev/null | grep -qi 'State: routable (configured)'; then
    changed "disable networking.service (systemd-networkd manages $DEF_IF)"
    run systemctl disable networking.service
    run systemctl reset-failed networking.service
  fi
  cl_n=$(apt-get -s autoremove 2>/dev/null | grep -c '^Remv ' || true)
  if [ "${cl_n:-0}" -gt 0 ]; then
    changed "autoremove $cl_n packages"
    apt_get autoremove --purge
  fi
  cl_rc=$(dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n' 2>/dev/null | awk '$1 == "rc" {print $2}')
  if [ -n "$cl_rc" ]; then
    changed "purge leftover config of $(printf '%s\n' "$cl_rc" | wc -l) removed packages"
    # shellcheck disable=SC2086
    apt_get purge $cl_rc
  fi
  if [ "$MODE" = apply ]; then
    apt-get -q clean
    cl_kb=$(du -sk /var/cache/apt 2>/dev/null | cut -f1)
    note "apt cache ${cl_kb:-0} KiB"
  fi
  finish_unit
}

# -------------------------------------------------------------------- main --

# One line per unit, so every unit is called by name where a reader and the
# linter can both see it.
dispatch() {
  case $1 in
    sources) unit_sources ;;
    release) unit_release ;;
    upgrade) unit_upgrade ;;
    kernel) unit_kernel ;;
    packages) unit_packages ;;
    openssh) unit_openssh ;;
    timezone) unit_timezone ;;
    cloudinit) unit_cloudinit ;;
    hostname) unit_hostname ;;
    account) unit_account ;;
    ssh) unit_ssh ;;
    firewall) unit_firewall ;;
    resolver) unit_resolver ;;
    time) unit_time ;;
    tmp) unit_tmp ;;
    swap) unit_swap ;;
    zswap) unit_zswap ;;
    sysctl) unit_sysctl ;;
    thp) unit_thp ;;
    limits) unit_limits ;;
    oom) unit_oom ;;
    journal) unit_journal ;;
    audit) unit_audit ;;
    vnstat) unit_vnstat ;;
    podstat) unit_podstat ;;
    containers) unit_containers ;;
    incus) unit_incus ;;
    tailscale) unit_tailscale ;;
    updates) unit_updates ;;
    ipv6) unit_ipv6 ;;
    cleanup) unit_cleanup ;;
    *) die "no dispatch for unit $1" ;;
  esac
}

for u in $ALL_UNITS; do
  run_unit "$u"
  # A release upgrade changes what every later unit reads.
  if [ "$u" = release ]; then read_facts; fi
done

FAILED=$(awk -F '\t' '$2 == "failed"' "$RESULTS_FILE" | wc -l)
DRIFT=$(awk -F '\t' '$2 == "drift"' "$RESULTS_FILE" | wc -l)
if [ -s "$REBOOT_FILE" ]; then REBOOT=required; else REBOOT=no; fi

report_text() {
  printf 'host.sh %s  %s  %s  mode=%s\n' "$VERSION" "$(hostname)" "$RUN_ID" "$MODE"
  awk -F '\t' '{printf "%-11s %-8s %s\n", $1, $2, $3}' "$RESULTS_FILE"
  printf 'reboot: %s\n' "$REBOOT"
  if [ "$REBOOT" = required ]; then sed 's/^/  /' "$REBOOT_FILE"; fi
  printf 'failed: %s  drift: %s\n' "$FAILED" "$DRIFT"
}

report_json() {
  printf '{"version":%s,"run":%s,"mode":%s,"host":' "$VERSION" "$(json_str "$RUN_ID")" "$(json_str "$MODE")"
  read_facts
  facts_json | tr -d '\n'
  printf ',"units":['
  rj_first=1
  while IFS="$(printf '\t')" read -r rj_u rj_s rj_n; do
    if [ "$rj_first" = 1 ]; then rj_first=0; else printf ','; fi
    printf '{"unit":%s,"status":%s,"detail":%s}' "$(json_str "$rj_u")" "$(json_str "$rj_s")" "$(json_str "$rj_n")"
  done < "$RESULTS_FILE"
  printf '],"reboot":%s,"reboot_reasons":[' "$(if [ "$REBOOT" = required ]; then echo true; else echo false; fi)"
  rj_first=1
  while IFS= read -r rj_r; do
    if [ "$rj_first" = 1 ]; then rj_first=0; else printf ','; fi
    json_str "$rj_r"
  done < "$REBOOT_FILE"
  printf '],"failed":%s,"drift":%s}\n' "$FAILED" "$DRIFT"
}

if [ "$MODE" = apply ]; then
  # Only a full apply that failed nowhere describes the host.
  if [ "$FAILED" -eq 0 ] && [ -z "$OPT_ONLY" ] && [ -z "$OPT_SKIP" ]; then
    printf '%s
' "${KEEP_ARGS# }" > "$SAVED_ARGS"
  fi
  report_text > "$STATE_DIR/last-report.txt"
  report_json > "$STATE_DIR/last-report.json"
fi
if [ "$JSON" = 1 ]; then report_json; else report_text; fi

if [ "$FAILED" -gt 0 ]; then exit 1; fi
if [ "$MODE" = check ] && [ "$DRIFT" -gt 0 ]; then exit 1; fi
exit 0
