#!/usr/bin/env bash
# Install and supervise an Ubuntu guest on x86-64 Linux.
# Global directory options precede the command.
#
#   setup.sh up --name NAME --keys FILE [--ts-token-file FILE --ts-tag TAG] [--kit DIR] [--kit-url ADDRESS]
#               [--mem 8G] [--disk 200G] [--ssh-port N] [--expires TIME] [--engine NAME] [--sync HOW] [--later]    install, start
#   setup.sh check                                      changes nothing: is all of it as `up` would make it?
#   setup.sh down                                       take away everything that `up` made, the machine's disk too
#   dot-bridge-guest start|stop|restart|status                  (installed) the machine's power button
#   dot-bridge-guest ssh [-u USER] [CMD...] | log               root (or USER) in the machine; its console's log
#
set -euo pipefail
umask 022
me=$(readlink -f "$0"); here=$(dirname "$me")
# --root and --state-dir name parent directories reserved for the guest.
while [[ ${1:-} == --root || ${1:-} == --state-dir ]]; do
  [[ -n ${2:-} ]] || { echo "failed missing directory"; exit 1; }
  case $1 in
    --root) export DOT_BRIDGE_GUEST_ROOT=$2 ;;
    --state-dir) export DOT_BRIDGE_GUEST_STATE_DIR=$2 ;;
  esac
  shift 2
done
if [[ -n ${DOT_BRIDGE_GUEST_ROOT:-} ]]; then
  DOT_BRIDGE_GUEST_HOME=$(realpath -m -- "$DOT_BRIDGE_GUEST_ROOT")/dot-bridge-guest
fi
# Kernel command lines and the mount table use unescaped path fields.
for path in "${DOT_BRIDGE_GUEST_HOME:-}" "${DOT_BRIDGE_GUEST_STATE_DIR:-}"; do
  [[ -z $path || $path =~ ^/[a-zA-Z0-9_./-]+$ && $path != / && $(realpath -m -- "$path") == "$path" ]] ||
    { echo "failed expected a canonical absolute guest directory"; exit 1; }
done
W=/var/lib/dot-bridge-guest R=/run/dot-bridge-guest LOG=/var/log/dot-bridge-guest.log CMD=/usr/local/sbin/dot-bridge-guest U=1000 LOCK=/run/dot-bridge-guest.lock
root() { [ "$(id -u)" = 0 ]; }
writes() { local d=$1; while [ ! -e "$d" ]; do d=$(dirname "$d"); done; [ -w "$d" ]; }      # could it be made there? Nothing is made
[ "$me" != "$here/dot-bridge-guest" ] || [ ! -r "$here/conf" ] || DOT_BRIDGE_GUEST_HOME=$here      # the installed one of such a machine
! root || setpriv --reuid $U --regid $U --clear-groups true 2>/dev/null || U=0
if [ -n "${DOT_BRIDGE_GUEST_HOME:-}" ] || { [ ! -r $W/conf ] && { ! root || ! writes $W || ! writes $R || ! writes "${CMD%/*}"; }; }; then
  if [ -z "${DOT_BRIDGE_GUEST_HOME:-}" ]; then DOT_BRIDGE_GUEST_HOME=$HOME/.dot-bridge-guest;  fi
  W=$DOT_BRIDGE_GUEST_HOME; { [[ ${1:-} == check ]] || mkdir -p "$W/tmp"; } || { echo "failed cannot write to $W"; exit 1; }
  W=$(realpath -m "$W") R=$W/run; LOG=$W/log CMD=$W/dot-bridge-guest LOCK=$W/lock; export TMPDIR=$W/tmp DOT_BRIDGE_GUEST_HOME=$W
  root || U=$(id -u)
fi
if [[ -n ${DOT_BRIDGE_GUEST_STATE_DIR:-} ]]; then
  R=$DOT_BRIDGE_GUEST_STATE_DIR/dot-bridge-guest
fi
# An image that takes version 1 of the seed has its own names: NAME-firstboot, NAME-tailnet, NAME.seed=. That is one made by image/, or a
# disk of before vm-20261225. Nothing is printed for an image of version 2 (podos vm/SEED.md), whose names are podos-vm-*.
image_prefix() {                                                    # [DISK]
  debugfs -R 'ls -p /usr/local/sbin' "${1:-$W/root.ext4}" 2>/dev/null |
    awk -F/ '$6 ~ /^[a-z][a-z0-9-]*-firstboot$/ {sub(/-firstboot$/, "", $6); print $6; exit}' || true
}
give_keys() { local p; p=$(image_prefix); if [ -n "$p" ]; then gssh "$p-firstboot" keys; else gssh /usr/lib/podos/vm-seed keys; fi; }      # < KEYS
tailnet_unit() { local p; p=$(image_prefix); echo "${p:-podos-vm}-tailnet"; }
# Linux 7.4 shares single directories (hostfs.NAME=DIR) and has most of our words as its defaults. The kernels of alt.pin are older.
named_shares() { [ "$(engine)" != qemu ] && "$W"/bin/linux --help 2>/dev/null | grep -F 'hostfs.<name>=' >/dev/null; }
# The kernels up to vm-20261225-dac5838 (mark b10c63f1) can panic while the network program takes no packets for half a second. vec=0 keeps
# them from it, and costs speed (podos T-234).
fragile_link() { ! named_shares || grep -qF '#1.b10c63f1' "$W"/bin/linux; }
loopback=$(getent ahostsv4 localhost | awk 'NR==1 {print $1}')
[[ $loopback == 127.* ]] || { echo "failed missing IPv4 loopback"; exit 1; }
export loopback
host_content=${DOT_BRIDGE_GUEST_CONTENT:-/content}
manifest=$here/kit.pin
if [[ $me == "$CMD" && -f $W/kit.pin ]]; then manifest=$W/kit.pin; fi
guest_prefix=192.168.127
netmask=$(python3 -c 'import ipaddress; print(ipaddress.IPv4Network((0, 24)).netmask)')
own() { [ "$U" = "$(id -u)" ] || chown "$U:$U" "$@"; }
# Guest diagnostics may contain a peer endpoint. Filter at the console writer
# as well as when displaying historical logs from an older installation.
scrub_console() { sed -u -E 's/\b100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])(\.[0-9]{1,3}){2}\b/[redacted]/g; s/\bfd7a:115c:a1e0:[[:xdigit:]:.]+/[redacted]/Ig'; }
say() { printf 'dot-bridge-guest: %3d s  %s\n' "$SECONDS" "$*" >&2; }
result() { printf '%s %s\n' "$1" "$2"; case $1 in ok|changed) exit 0 ;; *) exit 1 ;; esac; }
die() { rm -rf "${W:?}/kit" "$W"/root.got; say "[-] $*"; result failed "$*"; }
lastwords() {
  local l e; l=$(grep -aE 'Kernel panic|not mounted noexec|No such|refused|not permitted|ERROR|Bus error|Segmentation fault|Illegal instruction' "$R"/console 2>/dev/null | tail -n 1) || true
  if [ -n "$l" ]; then l="its console said last: $l"; else
    l=$(grep -av '^[[:space:]]*$' "$R"/console 2>/dev/null | tail -n 1) || true; e=$(grep -ao 'ended after .*, exit [0-9]*' "$LOG" 2>/dev/null | tail -n 1) || true
    l="nothing says why; the last line of its console: ${l:-(empty)}${e:+; it $e}"; fi
  printf '%s\n' "$l" | tr -d '\000-\010\013-\037' | scrub_console | cut -c1-260 || true
}
undo() {
  local w; w=$(refused) || true; [ -n "$w" ] || w=$(lastwords) || true
  scrub_console < "$R"/console >> "$LOG".console 2>/dev/null || true; KEEPLOG=1 takeaway >&2 || true; [ -z "${DOT_BRIDGE_GUEST_HOME:-}" ] || LOG=/tmp/dot-bridge-guest.log; say "[-] $*; $w"; result failed "$*; $w. Nothing of the machine is left here; the logs: $LOG, $LOG.console"
}
conf() { local v; v=$(sed -n "s/^$1=//p" "$W"/conf 2>/dev/null) || true; echo "${v:-${2:-}}"; }
sha() { [ -f "$2" ] && [ "$(sha256sum < "$2" | cut -d' ' -f1)" = "$1" ]; }
engine() { if [ -n "${ENG:-}" ]; then echo "$ENG"; else cat "$W"/engine 2>/dev/null || echo inproc; fi; }      # ENG: what `up` is about to install
slow() {                                                          # in words for the person, for an engine that is not the first
  case $(engine) in
    smp) echo "It runs on a slower kernel than usual: computing is as fast, starting programs and reading small files is several times slower." ;;
    one) echo "It runs on a slower kernel than usual, with one CPU: computing is as fast, starting programs and reading small files is many times slower." ;;
    qemu) echo "It runs in an emulated computer and not on the fast kernel: everything works, and computing takes some ten times as long." ;;
  esac
  ! grep -q '(seccomp)' "$W"/refused 2>/dev/null || echo "This runtime refuses system-call filters, so its network program runs without its own: that the machine reaches no private address rests on that program's code alone."
}
pins() {
  local e; e=$(engine)
  sed -n 's/^file=//p' "$manifest" 2>/dev/null | awk -v e="$e" 'e == "inproc" || $1 !~ /^linux/ { print $2, $1, $3 }'
  [ "$e" = inproc ] || sed -n "s/^alt=$e //p" "$manifest" 2>/dev/null | awk '{ print $2, $1, $3 }'
}
# PID: does it run? The first process of some containers collects no children. There an ended program whose parent is gone stays as a zombie (Z)
# for good, and its folder in /proc too. So this asks for the state, after the last ")" of /proc/PID/stat. It starts no process.
runs() { local s=''; { read -r -d '' s < "/proc/$1/stat"; } 2>/dev/null || [ -n "$s" ] || return 1; [[ ${s##*) } != [ZX]* ]]; }
want() { awk -v f="$2" '$2 == f || $2 == "*" f { print $1 }' "$1"; }      # SUMS FILE
alive() { local p; p=$(cat "$R/$1.pid" 2>/dev/null) && case $(readlink "/proc/$p/exe" 2>/dev/null) in "$W/bin/$1"|"$W/bin/$1 (deleted)") echo "$p" ;; *) false ;; esac; }      # (deleted): `up --later` has put another one there
router_pid() {
  local p; local -a argv
  p=$(cat "$R"/passt.pid 2>/dev/null) && [[ $p =~ ^[1-9][0-9]*$ ]] && [ "$p" != 1 ] || return 1
  if grep -zqxF "DOT_BRIDGE_GUEST_HOME=$W" "/proc/$p/environ" 2>/dev/null; then echo "$p"; return; fi
  { mapfile -d '' -t argv < "/proc/$p/cmdline"; } 2>/dev/null || return 1
  [[ ${argv[0]:-} == "$W/bin/passt" && ${argv[1]:-} == -f && ${argv[2]:-} == -s && ${argv[3]:-} == "$R/net.sock" ]] && echo "$p"
}
super() {
  local p; local -a argv
  p=$(cat "$R"/super.pid 2>/dev/null) && [[ $p =~ ^[1-9][0-9]*$ ]] && [ "$p" != 1 ] &&
    { mapfile -d '' -t argv < "/proc/$p/cmdline"; } 2>/dev/null &&
    [[ ${#argv[@]} == 3 && ${argv[0]##*/} == bash && ${argv[1]} == "$CMD" && ${argv[2]} == _run ]] && echo "$p"
}
user() { [ "$U" != 0 ] || return 1; [ "$U" != "$(id -u)" ] || exec setpriv --inh-caps=-all --ambient-caps=-all --no-new-privs "$@"; exec setpriv --reuid "$U" --regid "$U" --clear-groups --inh-caps=-all --bounding-set=-all --no-new-privs "$@"; }
guest_ssh_args() { ssh_args=(ssh -q -i "$W"/key -p "$(conf ssh_port)" -o BatchMode=yes -o "StrictHostKeyChecking=${2:-accept-new}" -o UserKnownHostsFile="$W/known_hosts" -o ConnectTimeout=3 -o ServerAliveInterval=15 "$1@$loopback"); }
gssh() { local u=root ssh_args=(); [ "${1:-}" != -u ] || { u=$2; shift 2; }; guest_ssh_args "$u"; "${ssh_args[@]}" "$@"; }
enroll_guest() {
  local ssh_args=()
  guest_ssh_args root yes
  python3 -IB - "$1" "$2" "$3" "${ssh_args[@]}" <<'PY_ENROLL'
"""Join over the established guest SSH connection using one API-issued tagged key."""
import http.client
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote


def enroll(token_file, tag, hostname, ssh):
    if not re.fullmatch(r"tag:[a-zA-Z][\w-]*", tag):
        raise ValueError("invalid device tag")
    token = Path(token_file).read_text(encoding="ascii").strip()
    if not token or not token.isprintable():
        raise ValueError("invalid API token file")

    def request(method, path, payload=None):
        connection = http.client.HTTPSConnection("api.tailscale.com", timeout=30)
        try:
            connection.request(method, path, json.dumps(payload) if payload else None,
                               {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
            reply = connection.getresponse()
            body = reply.read(65537)
            if reply.status not in (200, 204) or len(body) > 65536:
                raise ValueError("tailnet API request failed")
            return json.loads(body) if body and method == "POST" else {}
        finally:
            connection.close()

    path = "/api/v2/tailnet/-/keys"
    create = {"reusable": False, "ephemeral": False, "preauthorized": True, "tags": [tag]}
    minted = request("POST", path, {"capabilities": {"devices": {"create": create}}, "expirySeconds": 300})
    key_id = minted.get("id")
    if not isinstance(key_id, str) or not key_id:
        raise ValueError("missing auth key ID")
    try:
        policy = minted["capabilities"]["devices"]["create"]
        if policy.get("reusable") is not False or policy.get("tags") != [tag]:
            raise ValueError("unexpected auth key policy")
        key = minted.pop("key")
        if not isinstance(key,str) or not key.startswith("tskey-auth-") or not key.isascii() or not key.isprintable():
            raise ValueError("invalid auth key")
        command = ["tailscale", "up", "--auth-key=file:/dev/stdin", "--ssh", "--accept-dns=false",
                   "--hostname="+hostname, "--advertise-tags="+tag, "--timeout=120s"]
        subprocess.run([*ssh, shlex.join(command)], input=key.encode("ascii"), stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=150, check=True)
    finally:
        request("DELETE", path + "/" + quote(key_id, safe=""))


try:
    enroll(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4:])
except Exception:
    sys.exit("Guest enrollment failed. Check the API token scope, tag ownership and guest SSH connection.")
PY_ENROLL
}
refused() {
  local o; o=$(export -f user; U=$U timeout 20 bash -c 'user python3 -' 2>/dev/null <<'P'
import ctypes, mmap, os
L = ctypes.CDLL(None, use_errno=True); L.mmap.restype = ctypes.c_void_p; bad = []
def t(what, f):
    try: ok = f()
    except Exception: ok = False
    if not ok: bad.append(what)
def child(f):                                                   # f in a process of its own: a filter cannot be taken off again
    p = os.fork()
    if p == 0:
        try: os._exit(0 if f() else 1)
        except BaseException: os._exit(1)
    return os.waitpid(p, 0)[1] == 0
def mapped(flags, fd): return L.mmap(None, ctypes.c_size_t(4096), 7, flags, fd, ctypes.c_long(0)) not in (None, 2 ** 64 - 1)
def memfd():
    f = os.memfd_create('x'); os.ftruncate(f, 4096); return mapped(mmap.MAP_SHARED, f)
def seccomp():
    class F(ctypes.Structure): _fields_ = [('c', ctypes.c_ushort), ('t', ctypes.c_ubyte), ('f', ctypes.c_ubyte), ('k', ctypes.c_uint)]
    class P(ctypes.Structure): _fields_ = [('n', ctypes.c_ushort), ('p', ctypes.POINTER(F))]
    return L.prctl(38, 1, 0, 0, 0) == 0 and L.prctl(22, 2, ctypes.byref(P(1, (F * 1)(F(6, 0, 0, 0x7fff0000)))), 0, 0) == 0
def crowd():
    for _ in range(300):
        if os.fork() == 0: os.close(w); os.read(r, 1); os._exit(0)
    return True
r, w = os.pipe()
t('memory that is writable and executable', lambda: mapped(mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS, -1))
t('a memory file that programs can run from (memfd)', memfd)
t('a further system-call filter (seccomp)', lambda: child(seccomp))
t('another 300 processes', lambda: child(crowd))
def sud():                                                      # the selector byte 0: let every call through
    b = ctypes.c_ubyte(0); z = ctypes.c_ulong(0); return L.prctl(59, ctypes.c_ulong(1), z, z, ctypes.byref(b)) == 0
t('to catch the system calls of a program (syscall user dispatch)', lambda: child(sud))      # without it the machine ends after two minutes
t('to bind a thread to a CPU (sched_setaffinity)', lambda: child(lambda: os.sched_setaffinity(0, {min(os.sched_getaffinity(0))}) is None))      # it hangs at boot without (until 8g)
print('this runtime refuses: ' + ', '.join(bad) if bad else '')
P
  ) || o='this runtime does not let root run a program as another user'
  echo "$o"
}
has() {
  [ "$1" = inproc ] || grep -q "^alt=$1 " "$manifest" 2>/dev/null || return 1
  [ "$1" = qemu ] && [ -s "$W"/root.ext4 ] || return 0
  local o; o=$(debugfs -c -R 'stat /usr/sbin/mount.hostfs' "$W"/root.ext4 2>&1) || true
  case $o in *Inode:*) ;; *'File not found'*) return 1 ;; *) say "whether the disk works with QEMU could not be read ($(grep -vE '^debugfs [0-9]|not open$' <<< "$o" | tail -n 1 | cut -c1-200)): taken as yes" ;; esac
}
engines() {
  local e k b now; now=$(date +%s); b=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || true)
  { [ -n "$1" ] || echo inproc
    case $1 in
      *'run a program as another'*) ;;
      *'writable and executable'*|*processes*) echo qemu ;;
      *'(seccomp)'*|*'(memfd)'*) echo one; echo qemu ;;
      *) echo smp; echo one; echo qemu ;;
    esac
  } | while read -r e; do has "$e" || continue                  # not one that failed on this runtime within the last hour
    k=$(sed -n "s/^$e $b //p" "$W"/engine.failed 2>/dev/null | tail -n 1) || true; [ -n "$k" ] && [ $((now - k)) -lt 3600 ] || echo "$e"
  done
}
next() {
  [ $# -gt 0 ] || { rm -f "$W"/engine.failed; return 0; }           # none is left: the next `up` begins with the fastest again
  say "the machine did not start with the kernel '$(engine)' ($(lastwords)): trying '$1'"
  echo "$(engine) $(cat /proc/sys/kernel/random/boot_id 2>/dev/null) $(date +%s)" >> "$W"/engine.failed
  stop; rm -f "$W"/bin/linux; args=(); [ -z "$kit" ] || [ ! -d "$kit" ] || args+=(--kit "$kit"); [ -z "$url" ] || args+=(--kit-url "$url")
  [ -z "$expires" ] || args+=(--expires "$expires")
  [ -z "$ts_token" ] || args+=(--ts-token-file "$ts_token" --ts-tag "$ts_tag")
  VM_NEW=$new VM_NEXT="$*" VM_ENGINE="" exec bash "$me" up "${args[@]}"
}
tuned() { local p; p=$(alive linux) || return 0; ! grep -qsa "barrier=$((1 - $(barrier)))" "/proc/$p/cmdline" || return 1; tr '\0' '\n' < "/proc/$p/environ" 2>/dev/null | grep -qx GLIBC_TUNABLES=glibc.pthread.rseq=0 || named_shares; }
image() {
  local h='' l='' p u; read -r h l 2>/dev/null < "$W"/image || l='of before 2026-12-17'
  p=$(want <(pins) root.ext4.zst); u=$(sed -n 's/^url=//p' "$manifest" 2>/dev/null); u=${u%/}
  if [ -z "$p" ] || [ "$p" = "$h" ]; then echo "$l"; else echo "$l (it stays with the disk: $(n=${u##*/}; echo "${n:-another one}") is for new machines)"; fi
}
note() { local s; s=$({ slow; syncnote; } | paste -sd' '); echo "$(conf name): Ubuntu 24.04, kernel $(conf kernel), $(conf cpus) CPUs, $(conf mem) RAM, $(conf disk) disk, image $(image); $(if [ -s "$W"/seed/rw/tailnet-ip ]; then echo "on the tailnet; "; fi)ssh -p $(conf ssh_port) agent@$loopback here${s:+. $s}"; }

seeded() {                                                          # the real folder of the seed lies in the share, $W/seed is a relative link to it: hostfs of Linux 7.4 follows no link that leaves the share
  local d=$W/share/seed; mkdir -p "$W"/share
  if [ -d "$W"/seed ] && [ ! -L "$W"/seed ]; then rm -rf "$d"; mv "$W"/seed "$d"; fi      # a machine of before
  mkdir -p "$d"/rw; [ "$(readlink "$W"/seed)" = share/seed ] || { rm -f "$W"/seed; ln -s share/seed "$W"/seed; }
}
share() {
  local s=$W/share; seeded; mkdir -p "$s"/drive; rm -f "$R"/links; [ ! -L "$s"/content ] || rm "$s"/content; mkdir -p "$s"/content
  [ -d "$host_content" ] || return 0
  if mountpoint -q "$s"/content || mount --bind "$host_content" "$s"/content 2>/dev/null; then mount --make-private "$s"/content      # without what is mounted below it
  else
    rmdir "$s"/content; ln -s "$host_content" "$s"/content
    touch "$R"/links; say "this runtime refuses to mount: the machine works, without shared drive in it"
  fi
}
ephemeral() { [[ ${DOT_BRIDGE_GUEST_EPHEMERAL:-0} == 1 ]]; }
synced() { local v; v=$(conf sync); case $v in fast|safe) echo "$v" ;; *) if ephemeral; then echo fast; else echo safe; fi ;; esac; }
barrier() { if [ "$(synced)" = fast ]; then echo 0; else echo 1; fi; }
syncnote() {
  [ -z "$(conf sync)" ] && ephemeral && return 0
  if [ "$(synced)" = fast ]; then echo "sync=fast: a power cut of this computer can damage the machine's disk (--sync safe)."; else echo "sync=safe: what is synced is on this computer's disk."; fi
}
cores() { if [ "$(conf core)" = on ]; then ulimit -c unlimited 2>/dev/null || true; else ulimit -c 0; fi; }
tasks() {
  ephemeral || return 0
  local n l m; n=$(cat /proc/sys/kernel/threads-max); m=$(numfmt --from=iec "$(conf mem)" 2>/dev/null) || return 0
  for l in "$(ulimit -u)" "$(group=$(sed -n 's/^0:://p' /proc/self/cgroup); [[ $group == /..* ]] || cat "/sys/fs/cgroup$group/pids.max" 2>/dev/null)"; do [[ ! $l =~ ^[0-9]+$ ]] || [ "$l" -ge "$n" ] || n=$l; done
  n=$((n * 4 / 5 / $(if [ "$(engine)" = one ]; then echo 1; else conf cpus; fi))); [ $n -ge 4000 ] || n=4000      # fewer than that disturbs more than it helps
  [ $n -ge $((m / 262144)) ] || echo $n
}
spare0() { if ephemeral; then echo 4096; else echo 64; fi; }
room() {                                                            # looks, and gives up or takes the spare room
  local free spare; spare=$(conf spare "$(spare0)"); free=$(( $(stat -f -c '%a * %S' "$W") / 1048576 )) 2>/dev/null || return 0
  if [ -e "$W"/spare ] && [ $free -lt $((spare / 4)) ]; then
    rm -f "$W"/spare; echo "$(date -u +%FT%TZ) the runtime's disk is nearly full: the spare room is given up"
    gssh "wall 'The disk of the runtime below this machine is nearly full ($free MB left). Delete something, here or in /content: when it is full, everything here that writes has to wait.'" 2>/dev/null || true
  elif [ ! -e "$W"/spare ] && [ $free -gt $((spare * 3)) ]; then fallocate -l "${spare}"M "$W"/spare 2>/dev/null || rm -f "$W"/spare; fi
}
ram() {
  local a t m=max u=0 c=/sys/fs/cgroup; read -r a t < <(awk '/^MemTotal:/ { t = $2 } /^MemAvailable:/ { a = $2 } END { print int(a / 1024), int(t / 1024) }' /proc/meminfo)
  if [ -r $c/memory.max ]; then m=$(cat $c/memory.max); u=$(awk '$1 ~ /^(active_file|inactive_file|slab_reclaimable)$/ { s += $2 } END { printf "%d", s }' $c/memory.stat); u=$(( $(cat $c/memory.current) - u ))
  elif [ -r $c/memory/memory.limit_in_bytes ]; then m=$(cat $c/memory/memory.limit_in_bytes); u=$(awk '$1 == "total_rss" || $1 == "total_shmem" { s += $2 } END { printf "%d", s }' $c/memory/memory.stat); fi 2>/dev/null
  if [[ $m =~ ^[0-9]{1,18}$ ]] && [ $((m >> 20)) -lt "$t" ]; then t=$((m >> 20)); u=$(( (m - u) >> 20 )); [ "$u" -ge "$a" ] || a=$(( u > 0 ? u : 0 )); fi
  echo "$a $t"
}
free_mb() { local a t; read -r a t < <(ram); echo "$a"; }
NOTICE="Optional shared files appear in /content."
short() {
  local n f; n=$(grep -ac 'um-memory: the host has been short' "$R"/console 2>/dev/null) || true; f=$(free_mb)
  if [ "${n:-0}" -gt "$(cat "$R"/short.n 2>/dev/null || echo 0)" ]; then
    echo "$n" > "$R"/short.n; [ ! -e "$R"/short ] || return 0; touch "$R"/short; echo "$(date -u +%FT%TZ) the runtime is short of memory, not through the machine: $f MB are free"
    printf '%s\n' "$NOTICE" "The host has $f MB of free memory. Memory pressure may slow the guest or stop a process." > "$W"/seed/rw/notice
    gssh "wall \"The host has $f MB of free memory. Free host memory before starting a large job.\"" 2>/dev/null || true
  elif [ -e "$R"/short ] && [ "$f" -gt 2000 ]; then rm -f "$R"/short; printf '%s\n' "$NOTICE" > "$W"/seed/rw/notice; echo "$(date -u +%FT%TZ) the runtime has memory again: $f MB are free"; fi
}
NEED=1500
enough() {
  local f; f=$(free_mb)
  [ "$f" -lt $NEED ] || return 0
  echo "$(date -u +%FT%TZ) the runtime has only $f MB of free memory: the machine starts when there are $NEED"
  while [ ! -e "$R"/stop ]; do f=$(free_mb); [ "$f" -lt $NEED ] || break; echo "$f" > "$R"/waiting; sleep 3; done; rm -f "$R"/waiting
}
waits() { [ -e "$R"/waiting ] && echo "it waits for memory: the runtime has only $(cat "$R"/waiting) MB free, the machine starts by itself when there are $NEED"; }
mounts() { [ ! -d "$host_content" ] || echo '/content /content'; ! mountpoint -q "$W"/share/drive || echo '/drive /content/drive'; }
watch() {                                                           # in the background: the disk; and shared storage, when the host mounts or unmounts it
  local on
  while sleep 4 && runs $$; do                                      # $$: the supervisor; without it this has nobody to watch for
    room; short
    [ -e "$W"/tailnet ] || [ ! -s "$W"/seed/rw/tailnet-ip ] || touch "$W"/tailnet
    if [ -e "$W"/tailnet ] && [ ! -s "$W"/seed/rw/tailnet-ip ] && [ -n "$(sign)" ] && [ "$(stat -c %s "$R"/asked 2>/dev/null || echo 0)" -lt 15 ]; then echo -n . >> "$R"/asked; gssh systemctl start "$(tailnet_unit)" >/dev/null 2>&1 || true; fi
    on=$(awk -v drive="$host_content/drive" '$2 == drive && $3 ~ /^fuse/ { print 1; exit }' /proc/mounts)
    if [ -e "$R"/links ]; then :; elif [ -n "$on" ] && ! mountpoint -q "$W"/share/drive; then
      command -v bindfs >/dev/null || { DEBIAN_FRONTEND=noninteractive apt-get install -y -qq bindfs >/dev/null 2>&1 || { echo "bindfs unavailable: shared storage is unavailable in the guest"; sleep 300; continue; }; }
      mkdir -p "$R"/drive; mount --bind "$host_content/drive" "$R"/drive && mount --make-private "$R"/drive && bindfs -u "$U" -g "$U" --create-for-user=root --create-for-group=root -o allow_other,nonempty "$R"/drive "$W"/share/drive && echo "$(date -u +%FT%TZ) shared drive is in the machine"
      mounts > "$W"/seed/mounts; gssh 'mountpoint -q /content/drive || mount -t hostfs -o /drive none /content/drive' || true
    elif [ -z "$on" ] && mountpoint -q "$W"/share/drive; then gssh umount -l /content/drive || true; umount -l "$W"/share/drive; umount -l "$R"/drive; mounts > "$W"/seed/mounts; echo "$(date -u +%FT%TZ) shared drive is gone"; fi
  done
}

answers() { timeout 12 bash -c "exec 3<>/dev/tcp/$loopback/$(conf ssh_port) && read -r -n 4 -t 10 -u 3 b && [ \"\$b\" = SSH- ]" 2>/dev/null; }      # the banner of sshd: the network program takes the connection for a dead machine, too
SILENT=120 FIRST=600 DISK=600 LOOK=5 JOIN=60 AWAY=10                  # seconds: without a sign of life; before the first one; for a machine that waits for the disk; between two looks; for a guest to find its new network program; before a router that could not join is tried again
# What the machine says about itself: rw/state of an image with version 2 of the seed, rw/alive and rw/end of one with version 1. A file that is
# older than $W/life, the start of the kernel, is of the life before: nothing is deleted before a start, so that the image can tell how that one ended.
told() { [ "$W/seed/rw/$1" -nt "$W"/life ]; }
sign() { local f; for f in state alive; do ! told $f || stat -c %Y "$W"/seed/rw/$f 2>/dev/null || true; done | sort -n | tail -n 1; }      # when it said something last
word() { local f; for f in state end; do ! told $f || { sed 's/^state=//;q' "$W"/seed/rw/$f; return 0; }; done; }      # starting, running, ..., reboot, poweroff, halt
said() { word | grep -xE 'reboot|poweroff|halt' || true; }          # how it ended, by its own word
# What the host threads of the machine do, and how its lives end. `disk`: does one of them wait for the disk of the runtime? `record FILE WHY`: what every
# one of them does, and what the console and the network program said last. `end WHY EXIT|lost BEGUN EVIDENCE`: one line in ends.jsonl. All of it is bounded.
lives() {
  python3 -IB - "$W" "$R" "$@" <<'P'
import glob, json, os, re, sys, time
home, run, verb, *args = sys.argv[1:]
program = home + '/bin/linux'
hidden = re.compile(r'\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])(?:\.\d{1,3}){2}\b|\bfd7a:115c:a1e0:[0-9a-f:.]+', re.I)
def text(path, last=None):
    try:
        with open(path, 'rb') as f:
            if last: f.seek(max(0, os.fstat(f.fileno()).st_size - last))
            return f.read(1 << 20).decode('utf-8', 'replace')
    except OSError: return ''
def lines(path, last):
    plain = re.sub(r'\x1b\[[0-9;?]*[A-Za-z]|[\x00-\x08\x0b-\x1f]', '', hidden.sub('[redacted]', text(path, last)))
    return [x[:400] for x in plain.splitlines() if x.strip()]
def threads():
    for proc in sorted(glob.glob('/proc/[0-9]*'), key=lambda p: int(p[6:]))[:4000]:
        try:
            if os.readlink(proc + '/exe').removesuffix(' (deleted)') != program: continue
            tasks = sorted(os.listdir(proc + '/task'), key=int)
        except OSError: continue
        for task in tasks:
            stat = text(f'{proc}/task/{task}/stat')
            if ')' in stat: yield f'{proc}/task/{task}', stat[stat.rindex(')') + 2:].split()
def writeback(): return re.findall(r'^(Dirty|Writeback): +(\d+) kB', text('/proc/meminfo'), re.M)
if verb == 'disk':
    sys.exit(not (any(f[0] == 'D' for _, f in threads()) or int(dict(writeback()).get('Writeback', 0)) > 100000))
if verb == 'record':
    path, why = args
    out = [time.strftime('%Y-%m-%dT%H:%M:%SZ ', time.gmtime()) + why, 'memory: ' + ' '.join(f'{k}={v}kB' for k, v in writeback())
           + ' ' + ' '.join(text('/sys/fs/cgroup/memory.events').split()), '== host threads: PID/task/TID state cpu-ticks wchan syscall']
    for n, (task, f) in enumerate(threads()):
        if n == 2000: out.append('(more threads are left out)'); break
        out.append(f"{task[6:]} {f[0]} {int(f[11]) + int(f[12])} {text(task + '/wchan') or '-'} {text(task + '/syscall').strip() or '-'}")
    for name, file in (('console', run + '/console'), ('network program', run + '/network.log')): out += [f'== {name}', *lines(file, 16000)[-60:]]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f: f.write('\n'.join(out)[:300000] + '\n')
    for old in sorted(glob.glob(os.path.dirname(path) + '/*.txt'))[:-10]: os.unlink(old)
if verb == 'end':
    why, code, begun, evidence = args; begun, now = int(begun), time.time()
    if code == 'lost':                                              # nobody saw it: the last thing that it wrote tells when
        code = None; now = max([os.path.getmtime(x) for x in (run + '/console', home + '/seed/rw/state', home + '/seed/rw/alive') if os.path.exists(x)], default=now)
    else: code = int(code)
    since = os.path.getmtime(home + '/life') if os.path.exists(home + '/life') else begun
    words = [text(f) for f in (home + '/seed/rw/state', home + '/seed/rw/end') if os.path.exists(f) and os.path.getmtime(f) > since]
    said, last = (words or [''])[0].partition('\n')[0].removeprefix('state=').strip(), lines(run + '/console', 16000)
    notes = [x for x in last if re.match(r'(\[ *[\d.]+\] *)?um: ', x) or 'Kernel panic' in x]
    panic = [x for x in notes if 'Kernel panic' in x]                 # what comes after it is only where
    cause = (why or ({'reboot': 'the guest rebooted', 'poweroff': 'the guest powered itself off', 'halt': 'the guest powered itself off'}.get(said))
             or {10: 'the guest rebooted',
                 11: 'the guest kernel panicked, and the guest was started again',
                 12: 'the guest kernel lost one of its processes on the host, and the guest was started again',
                 13: 'a processor of the guest stood still for a minute, and the guest was started again',
                 14: 'this host refuses what the guest kernel needs, so the next start tries another kernel',
                 15: 'the host has too few processes or too little memory left, so the guest is tried again, later each time'}.get(code)
             or ('the guest kernel ended itself: it lost a host thread' if notes and 'the guest ends' in notes[-1] else None)
             or (f'the guest kernel was ended by signal {code - 128}' if code > 128 else f'the guest kernel ended with exit {code}'))
    row = {'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now)), 'lived_s': max(0, int(now) - begun), 'exit': code, 'cause': cause[:300],
           'console': (panic or notes or last or [''])[-1][:300], 'evidence': os.path.basename(evidence)}
    path = home + '/ends.jsonl'; kept = text(path, 40000).splitlines()[-19:]
    with open(path + '.new', 'w') as f: f.write('\n'.join([*kept, json.dumps(row)]) + '\n')
    os.replace(path + '.new', path); print(row['at'], 'ended after', row['lived_s'], 's:', cause)
P
}
proxy_up() {                                                        # One TCP handshake, only while a strict router is down. No proxy credentials on argv or the wire.
  python3 -IS - "$W"/podnet-net.env 2>/dev/null <<'PYTHON'
import json, signal, socket, sys
from urllib.parse import urlsplit
signal.alarm(3)
with open(sys.argv[1]) as settings:
    proxy = urlsplit(json.load(settings)["https_proxy"])
if not proxy.hostname or proxy.scheme not in ("http", "https"):
    sys.exit(1)
port = proxy.port or (443 if proxy.scheme == "https" else 80)
family, kind, proto, _, address = socket.getaddrinfo(proxy.hostname, port, type=socket.SOCK_STREAM)[0]
with socket.socket(family, kind, proto) as sock:
    sock.settimeout(2)
    sock.connect(address)
PYTHON
}

router_due() {                                                      # guard's clock also bounds probes when the proxy accepts TCP but the router cannot join
  [ "$SECONDS" -ge "$probe" ] || return 1
  probe=$((SECONDS + 10 + RANDOM % 2 * 5))
  [ "$SECONDS" -ge "$due" ] || proxy_up
}

guard() {                                                           # PID: stays with one life of the machine and ends it when it hangs, writes why into $R/why
  local p=$1 net begun last limit quiet looks=0 told=0 due=0 probe=0 delay pause=$AWAY; begun=$(date +%s); net=$(cat "$R"/passt.pid)
  finish() { echo "$1" > "$R"/why; echo "$(date -u +%FT%TZ) $1: it is started again"; lives record "$W/ends/$(date -u +%Y%m%dT%H%M%SZ).txt" "$1" || true; kill -"$2" "$p" 2>/dev/null || true; }
  while sleep "$LOOK" && runs "$p"; do                              # it outlives a supervisor that is killed, and then nobody collects these
    if grep -qa "Kernel panic - not syncing" "$R"/console; then sleep "$LOOK"; finish "the guest kernel panicked" KILL; return 0; fi
    if ! runs "$net" && [ ! -e "$R"/stop ] && router_due; then      # without it the kernel powers off in order on a TERM
      if rejoin "$p"; then net=$(cat "$R"/passt.pid); pause=$AWAY; due=0; probe=0; continue; fi; [ ! -e "$R"/stop ] || return 0
      # Without fallback, a router that cannot join says nothing against the guest: it goes on, the router is tried again.
      if [ "$(engine)" != qemu ] && grep -qs '"fallback": false' "$W"/podnet-net.env && ! runs "$(cat "$R"/passt.pid 2>/dev/null || echo 0)"; then
        rm -f "$R"/why "$R"/router; unset rejoined
        delay=$((pause + RANDOM % (pause / 5 * 2 + 1)))
        echo "$(date -u +%FT%TZ) the network program is tried again in $delay s, and the guest goes on"
        due=$((SECONDS + delay)); probe=$((SECONDS + 10 + RANDOM % 2 * 5))
        [ "$probe" -le "$due" ] || probe=$due
        [ $pause -ge 320 ] || pause=$((pause * 2))
      else
        finish "the network program ended" TERM; for _ in $(seq 60); do runs "$p" || return 0; sleep 1; done; kill -KILL "$p" 2>/dev/null || true; return 0
      fi
    fi
    last=$(sign) limit=$SILENT; [ -n "$last" ] || last=$begun limit=$FIRST; [ "$(word)" != starting ] || limit=$FIRST
    runs "$net" || [ "$limit" -ge "$DISK" ] || limit=$DISK             # nobody can ask its SSH server now, so its silence has to last longer
    quiet=$(( $(date +%s) - last ))
    if [ $quiet -le "$limit" ] || answers; then
      [ $quiet -le "$limit" ] || [ $told != 0 ] || { told=1; echo "$(date -u +%FT%TZ) no sign of life in the share for $quiet s, but its SSH server answers: it goes on"; }
      looks=0; continue
    fi
    looks=$((looks + 1)); [ $looks -ge 2 ] || continue                # a busy machine misses one look
    if [ $quiet -le "$DISK" ] && lives disk; then
      [ $told = 2 ] || { told=2; echo "$(date -u +%FT%TZ) no sign of life for $quiet s, but it waits for the disk of the runtime: it gets up to $DISK s"; lives record "$W/ends/$(date -u +%Y%m%dT%H%M%SZ).txt" "waits for the disk" || true; }
      continue
    fi
    finish "no sign of life for $quiet s and no answer of its SSH server" KILL; return 0
  done
}

decoys() {                                                          # dot-bridge-guest _decoys PID-OF-THE-MACHINE: a process of its own, so that `up` can give them to a machine that runs
  local i s b a rc nothing; two=('' ''); exec {nothing}<> <(:)      # a pipe that nobody writes to: who reads it waits, without a program
  trap 'for i in "${two[@]}"; do [ -z "$i" ] || kill "$i" 2>/dev/null || true; done' EXIT; trap 'exit 0' TERM
  while runs "$1"; do
    b=0; for i in $(pgrep -u "$U" -x linux); do s=0; read -r s 2>/dev/null < "/proc/$i/oom_score" || true; [ "${s:-0}" -le "$b" ] || b=$s; done
    a=$((b * 3 / 2 - 1000 + 20)); [ $a -ge 70 ] || a=70; [ $a -le 1000 ] || a=1000      # oom_score is (1000 + thousandths of the RAM + oom_score_adj) * 2/3
    for i in 0 1; do
      if [ -z "${two[i]}" ] || ! runs "${two[i]}"; then
        rc=0; [ -z "${two[i]}" ] || wait "${two[i]}" || rc=$?; [ $rc != 137 ] || echo "$(date -u +%FT%TZ) the runtime ran out of RAM and ended a decoy"
        # bash and not sleep: where all of the coreutils are one program (Ubuntu 25.10 and later), it finds out by its name what to do, and ends under this one
        (exec -a dot-bridge-guest-decoy--ended-first-when-RAM-runs-out bash -c "read -r <&$nothing") & two[i]=$!
      fi
      echo $a 2>/dev/null > "/proc/${two[i]}/oom_score_adj" || true
    done
    sleep 3 & wait $! || true                                     # so that a TERM is heard at once
  done
}
guarded() { [ "$(pgrep -cf '^dot-bridge-guest-decoy')" = 2 ]; }
decoy_start() { pkill -f "^bash $CMD _decoys " 2>/dev/null || true; setsid nohup "$CMD" _decoys "$1" >> "$LOG" 2>&1 < /dev/null 9>&- & }

network() {                                                         # starts the network program and waits until it serves. Only the supervisor calls it: two of them delete each other's socket
  local t child rc=0 how=(--seqpacket); [ "$(engine)" != qemu ] || how=()
  rm -f "$R"/net.sock "$R"/passt.pid "$R"/router "$R"/podnet-ready.json "$R"/podnet-wait
  # shellcheck disable=SC2046
  ( user "$W"/bin/passt -f -s "$R"/net.sock "${how[@]}" --no-namespaces --fence -4 -a "$guest_prefix.2" -n "$netmask" -g "$guest_prefix.1" --no-map-gw --no-dhcp \
      --dns-forward "$guest_prefix.1" -m "$(conf mtu)" -t "$loopback/$(conf ssh_port):22" -u 41641 $(conf forward) -q ) > "$R"/network.log 2>&1 &
  child=$!; echo "$child" > "$R"/passt.pid; t=$SECONDS
  # podnet.py makes podnet-wait when its router tells in podnet-ready.json that every network and port is up. A start without that takes away podnet-trial.
  until [ -S "$R"/net.sock ] && { [ ! -e "$R"/podnet-wait ] || [ -s "$R"/podnet-ready.json ]; }; do
    if [ -e "$R"/stop ]; then kill -KILL "$child" 2>/dev/null || true; wait "$child" 2>/dev/null || true; return 1; fi      # stop() ends only a program of bin/passt, and podnet is another one
    if [ ! -d "/proc/$child" ] || [ $((SECONDS - t)) -ge 75 ]; then
      kill -KILL "$child" 2>/dev/null || true; wait "$child" 2>/dev/null || rc=$?
      echo "the network program did not start (exit $rc): $(grep -av '^[[:space:]]*$' "$R"/network.log | tail -n 1 | scrub_console | cut -c1-300)" | tee "$R"/why > "$R"/router; cat "$R"/router; return 1
    fi; sleep 0.05
  done; rm -f "$R"/podnet-trial
}
rejoin() {                                                          # PID: the network program ended under a guest that runs. It is started alone, and the guest connects its link again: the kernel itself, or an older one with trust.py
  [ "$(engine)" != qemu ] && { [ $((SECONDS - ${rejoined:--600})) -ge 60 ] || [ -e "$R"/router-asked ]; } || return 1      # one that dies again at once, or a guest that cannot follow: as before, both start again
  rm -f "$R"/router-asked                                           # guest_up.py ended it to give it other settings
  rejoined=$SECONDS; echo "$(date -u +%FT%TZ) the network program ended: it is started again, and the guest goes on"
  lives record "$W/ends/$(date -u +%Y%m%dT%H%M%SZ).txt" "the network program ended" || true
  network || return 1
  ( umask 022; echo "$(date +%s) $(cat "$R"/passt.pid)" > "$W"/seed/router.new ); mv "$W"/seed/router.new "$W"/seed/router      # a guest with an older kernel looks at it each second
  until answers; do runs "$1" && [ ! -e "$R"/stop ] && [ $((SECONDS - rejoined)) -lt "$JOIN" ] || return 1; sleep "$LOOK"; done
  echo "$(date -u +%FT%TZ) the guest has its network again after $((SECONDS - rejoined)) s"
}

machine() {                                                         # one life of it; its end in $R/end
  rm -f "$R"/end "$R"/linux.pid "$R"/why; : > "$R"/console; own "$R"/console
  local e rc=0; e=$(engine)
  network || { rc=$?; [ -e "$R"/stop ] && return 0; return $rc; }
  cd "$R"
  local a=50 c d words old tunables=''
  local writeback=(sysctl.vm.dirty_expire_centisecs=500 sysctl.vm.dirty_writeback_centisecs=100)
  # shellcheck disable=SC2046,SC2054,SC2206  # words of the kernel's command line; QEMU's options have commas
  if [ "$e" = qemu ]; then
    c=("$W/bin/linux" -L $W/qemu/share/qemu -M q35,vmport=off,usb=off -accel "tcg,thread=multi,tb-size=512$(! grep -q 'writable and executable' "$W"/refused 2>/dev/null || echo ,split-wx=on)" -cpu max -smp "$(conf cpus)" -m "$(conf mem)" -nographic -nodefaults -no-reboot -serial stdio
      -kernel $W/qemu/kernel -drive "file=$W/root.ext4,if=virtio,format=raw,cache=writeback,discard=unmap" -device virtio-rng-pci
      -netdev "stream,id=n,server=off,addr.type=unix,addr.path=$R/net.sock" -device "virtio-net-pci,netdev=n,mac=5a:94:ef:e4:0c:ee,romfile=,host_mtu=$(conf mtu)")
    for d in seed content drive; do [ ! -d "$W"/share/$d ] || c+=(-fsdev "local,id=$d,path=$(realpath "$W"/share/$d),security_model=none,multidevs=remap" -device "virtio-9p-pci,fsdev=$d,mount_tag=$d"); done
    c+=(-append "console=ttyS0 root=/dev/vda rw rootflags=noinit_itable,barrier=$(barrier) net.ifnames=0 mitigations=off quiet ${writeback[*]} $(image_prefix | sed "s#\$#.seed=/seed#") sysctl.vm.dirty_bytes=209715200 sysctl.vm.dirty_background_bytes=52428800 sysctl.net.ipv4.ip_forward=1 $(tasks | sed s/^/sysctl.kernel.threads-max=/) $(conf extra)")
    ( echo $a > /proc/$BASHPID/oom_score_adj || true; cores; user env -i PATH=/usr/bin:/bin TMPDIR="$R"/mem HOME="$R" GLIBC_TUNABLES=glibc.pthread.rseq=0 "${c[@]}" ) > >(scrub_console >> "$R"/console) 2>&1 < /dev/null &
  else
    words=(root=/dev/ubda "rootflags=noinit_itable,barrier=$(barrier)" fb_tunnels=none dummy.numdummies=0 ifb.numifbs=0 bonding.max_bonds=0
      sysctl.vm.dirty_bytes=209715200 sysctl.vm.dirty_background_bytes=52428800 sysctl.net.ipv4.ip_forward=1)
    old=$(image_prefix); [ -z "$old" ] || words+=("$old.seed=/seed")
    if named_shares; then
      [ -n "$old" ] || words=("rootflags=barrier=$(barrier)")       # the rest is what this kernel and an image of version 2 do by themselves
      for d in seed content drive; do [ ! -d "$W"/share/$d ] || words+=("hostfs.$d=$(realpath "$W"/share/$d)"); done      # a share is a full path without a link in it
    else words+=("hostfs=$W/share"); tunables=GLIBC_TUNABLES=glibc.pthread.rseq=0; fi
    ( echo $a > /proc/$BASHPID/oom_score_adj || true; cores; user env -i PATH=/usr/bin:/bin TMPDIR="$R"/mem HOME="$R" $tunables "$W"/bin/linux "mem=$(conf mem)" "seccomp=$(if [ "$e" = one ]; then echo off; else echo on; fi)" "ncpus=$(if [ "$e" = one ]; then echo 1; else conf cpus; fi)" "ubd0=$W/root.ext4" rw \
      "uml_dir=$R" umid=uml con0=null,fd:1 con=null "vec0:transport=bess,dst=$R/net.sock,mac=5a:94:ef:e4:0c:ee,mtu=$(conf mtu)$(! fragile_link || echo ,vec=0)" hostfs_owner=1000 um.oom_score_adj=100 "${words[@]}" "${writeback[@]}" $(tasks | sed s/^/sysctl.kernel.threads-max=/) $(conf extra) ) > >(scrub_console >> "$R"/console) 2>&1 < /dev/null &
  fi
  local p=$!; echo "$p" > "$R"/linux.pid
  rm -f "$W"/seed/rw/tailnet-ip "$R"/asked "$R"/short.n      # what it says is of this life
  guard "$p" & local w=$!
  decoy_start "$p"
  rc=0; wait "$p" || rc=$?
  if [ -s "$R"/why ]; then wait $w 2>/dev/null || true
  elif [ ! -e "$R"/stop ] && [ $rc != 10 ] && [ -z "$(said)" ]; then lives record "$W/ends/$(date -u +%Y%m%dT%H%M%SZ).txt" "an unexpected end, exit $rc" || true; fi      # before what is left of it is ended
  kill $w 2>/dev/null || true; wait $w 2>/dev/null || true; pkill -KILL -u "$U" -f "^$W/bin/linux " 2>/dev/null || true
  p=$(router_pid) || return "$rc"; kill "$p" 2>/dev/null || true; wait "$p" 2>/dev/null || true      # these only: watch() never ends
  for _ in $(seq 50); do runs "$p" || break; sleep 0.1; done      # one that guard() started is no child of this shell. The next life needs its port
  return $rc
}
ended() { local f; f=$(find "$W"/ends -name '*.txt' -newer "$W"/life 2>/dev/null | sort | tail -n 1) || true; lives end "$1" "$2" "$3" "$f" || true; rm -f "$W"/life; }
run() {
  local rc s why said n=0
  trap 'touch $R/stop' TERM
  if [ -s "$W"/life ] && [ -s "$R"/linux.pid ]; then ended "its supervisor was ended from outside: a restart of the container, or of the guest by the bridge" lost "$(cat "$W"/life)"; fi
  watch & local d=$!
  while [ ! -e "$R"/stop ]; do
    enough; [ ! -e "$R"/stop ] || break
    s=$(date +%s); echo "$s" > "$W"/life; echo "$(date -u +%FT%TZ) starting"; rc=0; machine || rc=$?
    why=$(cat "$R"/why 2>/dev/null) || true; said=$(said)
    [ -n "$why" ] || [ ! -e "$R"/stop ] || why="it was stopped on request"
    ended "$why" $rc "$s"
    { echo "== $(date -u +%FT%TZ) end of a life"; scrub_console < "$R"/console; } >> "$W"/console.log 2>/dev/null || true; tail -c 4000000 "$W"/console.log > "$W"/console.new && mv "$W"/console.new "$W"/console.log
    if [ -s "$R"/why ]; then said=''; fi                              # ended from here: what the machine said on its way down does not count
    case $rc:$said in 10:*|0:reboot) n=0 ;; 0:poweroff|0:halt) touch "$R"/off; break ;;
      14:*) grep -a 'um: ' "$R"/console | tail -n 1 | scrub_console | cut -c1-300 > "$R"/host; break ;;      # this kernel would end the same way again: the next `up` goes on to another one
      *) n=$((n + 1)); [ $(( $(date +%s) - s )) -lt 120 ] || n=1 ;; esac
    echo >> "$R"/lives
    [ $n = 0 ] || sleep $((n > 12 ? 60 : n * n / 3 + 1))             # one that dies again and again is tried less often, but for ever
  done
  kill $d 2>/dev/null || true; rm -f "$R"/super.pid
}
start() {
  local t
  ! gssh true 2>/dev/null || return 0
  mkdir -p "$R"; chmod 755 "$R"; rm -f "$R"/stop "$R"/off "$R"/waiting "$R"/lives "$R"/router "$R"/host
  mkdir -p "$R"/mem; mountpoint -q "$R"/mem || mount -t tmpfs -o size=95%,huge=always,mode=755 dot-bridge-guest-mem "$R"/mem 2>/dev/null || mount -t tmpfs -o size=95%,mode=755 dot-bridge-guest-mem "$R"/mem 2>/dev/null || true      # else its kernel takes a memfd by itself
  own "$R" "$R"/mem; share
  [ -n "$(super)" ] || { setsid nohup "$CMD" _run >> "$LOG" 2>&1 < /dev/null 9>&- & echo $! > "$R"/super.pid; }
  t=$(date +%s)
  for _ in $(seq "$([ "$(engine)" = inproc ] && echo 800 || echo 1200)"); do [ "$(stat -c %s "$R"/lives 2>/dev/null || echo 0)" -lt 3 ] || break; [ ! -s "$R"/router ] || [ -e "$R"/podnet-trial ] || break; [ ! -e "$R"/host ] || break; gssh true 2>/dev/null && { say "up after $(( $(date +%s) - t )) s"; return 0; }; [ -n "$(super)" ] || break; [ ! -e "$R"/waiting ] || { say "$(waits)"; return 1; }; sleep 0.25; done
  say "the machine does not answer; the last lines of its console:"; tail -n 25 "$R"/console | scrub_console >&2; tail -n 5 "$LOG" | scrub_console >&2; return 1
}
stop() {                                                            # as the power button: the machine shuts down
  touch "$R"/stop 2>/dev/null || return 0
  local t=$SECONDS max=75
  while alive linux >/dev/null && [ $((SECONDS - t)) -lt $max ]; do
    if [ $max = 75 ] && timeout 15 bash -c "$(declare -f gssh guest_ssh_args conf); loopback=$(printf %q "$loopback"); W=$(printf %q "$W"); gssh systemctl poweroff" >/dev/null 2>&1; then t=$SECONDS max=90; fi
    sleep 0.5
  done
  local p; for p in linux passt; do ! alive $p >/dev/null || kill -KILL "$(alive $p)" 2>/dev/null || true; done
  # podnet is not a program of bin/, and without its supervisor nothing else ends it. Its environment names this machine.
  ! p=$(router_pid) || kill -KILL "$p" 2>/dev/null || true
  pkill -KILL -u "$U" -f "^$W/bin/linux " 2>/dev/null || true
  for _ in $(seq 40); do [ -n "$(super)" ] || break; sleep 0.25; done
  ! p=$(super) || kill -KILL "$p" 2>/dev/null || true
  pkill -f "^bash $CMD _decoys " 2>/dev/null || true
  pkill -KILL -f "^bash $CMD _run\$" 2>/dev/null || true             # and what it had started in the background
  say stopped
}

mirror() { echo "${DOT_BRIDGE_GUEST_MIRROR:-http://archive.ubuntu.com/ubuntu/}"; }

CHANGED=0
put() { local t; t=$(mktemp); cat > "$t"; if cmp -s "$t" "$1"; then rm -f "$t"; return 1; fi; install -D -m "$2" "$t" "$1"; rm -f "$t"; CHANGED=1; }      # FILE MODE < content
rights() {
  python3 - "$@" <<'P' 2>/dev/null
import os, struct, sys
d, names = sys.argv[1], ('system.posix_acl_access', 'system.posix_acl_default')
if len(sys.argv) > 2:
    N = 0xffffffff                                              # tag, rights, id: owner, UID, group, mask, others
    a = struct.pack('<I', 2) + b''.join(struct.pack('<HHI', *e) for e in ((1, 7, N), (2, 7, int(sys.argv[2])), (4, 5, N), (16, 7, N), (32, 5, N)))
    for n in names: os.setxattr(d, n, a)
else:
    for n in names:
        if n in os.listxattr(d): os.removexattr(d, n)
P
}
unzst() { if command -v zstd >/dev/null; then zstd -dcq --long=27; else python3 -c "$PYZ"; fi; }
PYZ='import sys, zstandard; zstandard.ZstdDecompressor(max_window_size=1 << 27).copy_stream(sys.stdin.buffer, sys.stdout.buffer)'      # guest runtime has the module, not the program
unpack() {
  local n; rm -f "$W"/root.new "$W"/unpack
  n=$(tee >(unzst | dd of="$W"/root.new bs=1M conv=sparse iflag=fullblock status=none; echo "${PIPESTATUS[*]}" > "$W"/unpack) | sha256sum | cut -d' ' -f1)
  for _ in $(seq 600); do [ -s "$W"/unpack ] && break; sleep 0.1; done
  [ "$n" = "$1" ] && [ "$(cat "$W"/unpack)" = "0 0" ] && { rm -f "$W"/unpack; return 0; }
  rm -f "$W"/root.new "$W"/unpack; return 1
}
there() {                                                           # FILE: installed, or in $kit, and the one of $sums? (up's variables)
  local s; s=$(want "$sums" "$1")
  case $1 in
    root.ext4.zst) [ -s "$W"/root.ext4 ] || [ -s "$kit/$1" ] ;;     # it is checked while it is unpacked
    linux.kernel|linux.*.tgz) sha "$s" "$W/qemu/$1" || sha "$s" "$kit/$1" ;;
    linux|passt) sha "$s" "$W/bin/$1" || sha "$s" "$kit/$1" ;;
    *) sha "$s" "$W/seed/modules/${1#linux.}" || sha "$s" "$kit/$1" ;;
  esac
}
up() {
  local kit='' sums url name='' keys='' addkeys='' ts_token='' ts_tag='' mem='' disk='' port='' again=0 newkeys=0 expires='' later=0 fresh=${VM_NEW:-0} new=${VM_NEW:-0} n i f r free ram s t w E=() args=() had given=("$@") ENG=''
  while [ $# -gt 0 ]; do
    case $1 in --later) later=1; shift; continue ;; esac; [ $# -ge 2 ] || die "$1: a value is missing"
    case $1 in --kit) kit=$2 ;; --kit-url) url=$2 ;; --name) name=$2 ;; --keys) keys=$2 ;; --add-keys) addkeys=$2 ;; --ts-key) result failed "Cannot verify a supplied auth key. Use --ts-token-file FILE and --ts-tag TAG." ;; --ts-token-file) ts_token=$2 ;; --ts-tag) ts_tag=$2 ;; --mem) mem=$2 ;; --disk) disk=$2 ;; --sync) VM_SYNC=$2; [[ $2 =~ ^(fast|safe|auto)$ ]] || die "--sync: fast, safe or auto" ;; --engine) VM_ENGINE=$2; [[ $2 =~ ^(inproc|smp|one|qemu)(,(inproc|smp|one|qemu))*$ ]] || die "--engine: inproc, smp, one or qemu, or several of them with commas" ;; --ssh-port) port=$2 ;; --expires) expires=$2 ;; *) die "unknown option $1" ;; esac; shift 2
  done
  if [[ -n $ts_token || -n $ts_tag ]]; then
    [[ -r $ts_token && $ts_tag =~ ^tag:[A-Za-z][A-Za-z0-9-]*$ ]] || result failed "Supply --ts-token-file FILE and --ts-tag TAG together."
  fi
  [ "$(uname -m)" = x86_64 ] || die "x86-64 only"; ! root || [ "$U" != 0 ] || die "the machine cannot run here: root may not become another user on this runtime (setuid is refused), and a machine whose kernel is root could read all of it; start it as an ordinary user"; url=${url:-$(sed -n 's/^url=//p' "$manifest" 2>/dev/null || true)}
  name=${name:-$(conf name "$(hostname)")}; [[ $name =~ ^[a-z0-9][a-z0-9-]{0,62}$ ]] || die "--name: lower-case letters, digits and -"
  f=''; for n in resize2fs:e2fsprogs ssh:openssh-client setpriv:util-linux; do command -v "${n%:*}" >/dev/null || f+=" ${n#*:}"; done
  command -v zstd >/dev/null || python3 -c 'import zstandard' 2>/dev/null || f+=' zstd'
  [ -z "$f" ] || root || die "missing here, and only root can install it:$f"
  local packages=()
  read -ra packages <<< "$f"
  [ -z "$f" ] || { say "apt-get install$f"; { apt-get update -qq; DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends "${packages[@]}"; } >/dev/null 2>&1 || die "apt-get install$f"; }
  [ -r "$W"/conf ] || new=1
  { mkdir -p "$W"/bin "$R" && seeded && touch "$W"/bin/.w "${CMD%/*}/.w"; } 2>/dev/null || die "this runtime does not let root write to $W, $R and ${CMD%/*}"
  touch "$W/.guest-installing"
  rm -f "$W"/bin/.w "${CMD%/*}/.w"
  read -ra E <<< "${VM_NEXT:-}"                                   # a further try of this same `up`: next()
  if [ ${#E[@]} = 0 ] && { [ $later = 0 ] || [ "$new" = 1 ]; }; then      # every `up` chooses anew: what a runtime refused once it may allow now
    if [ -n "${VM_ENGINE:-}" ] && [[ $VM_ENGINE != *,* ]]; then has "$VM_ENGINE" || die "--engine $VM_ENGINE: this release has no files for it, or the machine's disk is from an image that cannot run on it"; E=("$VM_ENGINE"); fi
    if [ ${#E[@]} = 0 ] && [ "$(engine)" = inproc ] && [[ ,${VM_ENGINE:-inproc}, == *,inproc,* ]] && alive linux >/dev/null; then E=(inproc); else w=$(refused); echo "$w" > "$W"/refused; fi
    [ ${#E[@]} -gt 0 ] || mapfile -t E < <(engines "$w")
    if [[ ${VM_ENGINE:-} == *,* ]]; then
      mapfile -t E < <(printf '%s\n' "${E[@]}" | grep -xF "${VM_ENGINE//,/$'\n'}"); [ ${#E[@]} -gt 0 ] || w="none of the kernels $VM_ENGINE runs here${w:+; $w}"
    fi
    if [ ${#E[@]} -gt 0 ]; then
      i=$(engine); [ "$i" = "${E[0]}" ] || [ "$new" = 1 ] || say "it ran on the kernel '$i', and gets '${E[0]}' now"
      [ "${E[0]}" = inproc ] || [ -n "${VM_ENGINE:-}" ] || say "${w:-the kernel 'inproc' did not start here within the last hour}"
    elif [ "$new" = 1 ]; then rm -f "$W"/refused "$W"/seed; rmdir "$W"/share/seed/rw "$W"/share/seed "$W"/share "$W"/bin "$W" "$R" 2>/dev/null || true; die "the machine cannot run here: $w"; fi      # before half a GB is fetched for nothing
  fi
  had=$(engine); [ ${#E[@]} = 0 ] || ENG=${E[0]}
  chmod 755 "$W" "$W"/bin "$W"/seed; own "$W"/seed/rw
  if [ -n "$kit" ] && [ -r "$kit/SHA256SUMS" ]; then
    sums=$kit/SHA256SUMS; [ "$(engine)" = inproc ] || { { grep -v ' \*\?linux' "$sums"; pins | grep ' linux'; } > "$W"/sums; sums=$W/sums; }
  else kit=${kit:-$here} sums=$W/sums; pins > "$sums"; fi
  [ "$kit" = "$W"/kit ] || rm -rf "$W"/kit
  f=''; rm -f "$W"/root.got
  fetch() { curl -fsSL --proto '=https' --connect-timeout 20 --speed-limit 1000000 --speed-time 45 --max-time 360 "$@" "$(case $r in https://*) echo "$r" ;; *) echo "${url%/}/$r" ;; esac)"; }
  local files
  mapfile -t files < <(awk 'NF >= 2 { print $2 }' "$sums")
  for n in "${files[@]}"; do
    ! there "$n" || continue
    r=$(awk -v f="$n" '$2 == f { print $3 ? $3 : $2 }' "$sums")     # its name in the release; -: it is not there, it comes with this script
    case $n:$r:$url in
      *:-:*) ;;
      root.ext4.zst:*:https://?*)                                 # straight into the disk: the runtime's own disk is slow, and 500 MB need not be on it
        i=$SECONDS; for _ in 1 2; do [ $((SECONDS - i)) -lt 60 ] || break; say "fetching and unpacking the disk"; ! fetch | unpack "$(want "$sums" "$n")" || { mv "$W"/root.new "$W"/root.got; break; }; done; [ ! -s "$W"/root.got ] || continue ;;
      *:https://?*) say "fetching $n"; mkdir -p "$W"/kit; fetch --retry 3 -o "$W/kit/$n" && continue; rm -f "$W/kit/$n" ;;
    esac
    f+=" $n"
  done
  if [ "$f" = " root.ext4.zst" ] && [ -r "$here/image/build.sh" ]; then
    say "making the disk here (4 to 6 minutes)"; mkdir -p "$W"/kit; cp -r "$here/image" "$W"/kit/
    LEVEL=1 bash "$W"/kit/image/build.sh "$W"/kit > "$W"/build.log 2>&1 || { tail -n 5 "$W"/build.log >&2; die "the disk could not be made ($W/build.log)"; }
    { grep -v root.ext4.zst "$sums" || true; tail -n 1 "$W"/build.log; } > "$W"/sums.new; mv "$W"/sums.new "$W"/sums; sums=$W/sums f=''
  fi
  if [ -n "$f" ] && [ -x "$W"/bin/linux ] && [ "$had" != "$(engine)" ] && [[ " ${given[*]} " != *" --engine "* ]]; then      # a machine that has a kernel goes on with it
    say "not to be had:$f: it stays on the kernel '$had'"; VM_ENGINE=$had VM_NEXT='' exec bash "$me" up "${given[@]}"
  fi
  [ -z "$f" ] || die "not to be had:$f"
  if [ -d "$W"/kit ]; then                                        # beside what came from elsewhere, what was there before
    for n in "${files[@]}"; do [ -e "$W/kit/$n" ] || [ ! -e "$kit/$n" ] || ln -s "$(realpath "$kit/$n")" "$W/kit/$n"; done; kit=$W/kit
  fi
  if [ "$(engine)" = qemu ]; then                               # its program comes in an archive; the one that is installed is bin/linux
    mkdir -p "$W"/qemu; for n in linux.kernel linux.qemu.tgz linux.data.tgz; do [ ! -e "$kit/$n" ] || { cp "$kit/$n" "$W"/qemu/$n.new; mv "$W"/qemu/$n.new "$W"/qemu/$n; CHANGED=1 again=1; }; done
    for n in linux.qemu.tgz linux.data.tgz linux.kernel; do sha "$(want "$sums" $n)" "$W"/qemu/$n || die "$n is not the one that is wanted (SHA-256)"; done
    tar -C "$W"/qemu -xzf "$W"/qemu/linux.data.tgz ./share/qemu; tar -C "$W"/qemu -xzf "$W"/qemu/linux.qemu.tgz ./bin/qemu-system-x86_64; ln -sfn linux.kernel "$W"/qemu/kernel
    cmp -s "$W"/qemu/bin/qemu-system-x86_64 "$W"/bin/linux || { if alive linux >/dev/null; then stop; fi; install -m 755 "$W"/qemu/bin/qemu-system-x86_64 "$W"/bin/linux; CHANGED=1 again=1; }; rm -rf "$W"/qemu/bin
  fi
  for n in linux passt; do
    if [ $n = linux ] && [ "$(engine)" = qemu ]; then continue; fi
    s=$(want "$sums" $n 2>/dev/null) || true; [ -n "$s" ] || { [ -x "$W/bin/$n" ] || die "no $n in $sums"; [ "$n" = passt ] || [ "$had" = "$(engine)" ] || die "no $n in $sums"; continue; }
    sha "$s" "$W"/bin/$n && continue
    sha "$s" "$kit/$n" || die "$kit/$n is not the one that is wanted (SHA-256)"
    if [ $later = 0 ] && alive linux >/dev/null; then stop; fi
    install -m 755 "$kit/$n" "$W"/bin/$n; CHANGED=1 again=1
  done
  engine > "$W"/engine.new; mv "$W"/engine.new "$W"/engine
  [ "$(engine)" = inproc ] || rm -rf "$W"/seed/modules             # they belong to one kernel file
  for n in modules.builtin modules.builtin.modinfo; do [ ! -s "$kit/linux.$n" ] || put "$W"/seed/modules/$n 644 < "$kit/linux.$n" || true; done
  if [ ! -s "$W"/root.ext4 ]; then
    if [ -s "$W"/root.got ]; then mv "$W"/root.got "$W"/root.new
    else say "unpacking the disk"; unpack "$(want "$sums" root.ext4.zst)" < "$kit/root.ext4.zst" || die "root.ext4.zst is not the one that is wanted (SHA-256), or the disk is full"; fi
    free=$(( $(df -k --output=avail "$W" | tail -n 1) / 1048576 )); n=$(( free - 10 > 200 ? 200 : free - 10 )); ephemeral || { n=$(( free + $(du -m "$W"/root.new | cut -f1) / 1024 - 11 )); [ $n -lt 12 ] || n=12; }
    disk=${disk:-${n}G}; i=$(( ($(stat -c %s "$W"/root.new) + 1073741823) >> 30 )); [ "${disk%G}" -ge $i ] 2>/dev/null || die "the machine's disk needs $i GB at least, not $disk ($free GB are free)"
    truncate -s "$disk" "$W"/root.new      # an image with version 2 of the seed lets / grow by itself
    [ -z "$(image_prefix "$W"/root.new)" ] || { e2fsck -fp "$W"/root.new >/dev/null 2>&1 || true; resize2fs "$W"/root.new >/dev/null 2>&1 || die "resize2fs"; }
    own "$W"/root.new; touch "$W"/fresh; mv "$W"/root.new "$W"/root.ext4; CHANGED=1 fresh=1; say "the disk is there"
    n=${url%/}; [ "$sums" = "$W"/sums ] && [ ! -d "$W"/kit/image ] && [ -n "$n" ] || n="/made from files on $(date -u +%F)"; echo "$(want "$sums" root.ext4.zst) ${n##*/}" > "$W"/image
  fi
  [ -s "$W"/key ] || { ssh-keygen -q -t ed25519 -N '' -C dot-bridge-guest -f "$W"/key; CHANGED=1; }
  mem=${mem:-$(conf mem)}
  if [ -z "$mem" ]; then
    for n in $(seq 30); do read -r free ram < <(ram); [ $((free * 10)) -lt $((ram * 7)) ] || break; [ "$n" != 1 ] || say "only $free of $ram MB are free: waiting up to 2 minutes for more"; sleep 4; done
    n=$(nproc); n=$((n > 2 ? 512 * n : 1324)); [ $n -lt $((ram / 4)) ] || n=$((ram / 4 > 1324 ? ram / 4 : 1324)); mem=$(( (free - 150 - n) * 1000 / 1018 )); [ $mem -ge 2048 ] || die "only $free MB of RAM are free"; mem+=M
  fi
  port=${port:-$(conf ssh_port)}; [ -n "$port" ] || for port in $(seq 2022 2099); do (exec 3<>"/dev/tcp/$loopback/$port") 2>/dev/null || break; done
  [ -s "$W"/seed/mirror ] || { mirror > "$W"/seed/mirror; CHANGED=1; }
  if [ -e "$W"/fresh ]; then put "$W"/seed/hostname 644 <<< "$name" || true; else rm -f "$W"/seed/hostname; fi
  for n in "$keys" "$addkeys"; do [ -z "$n" ] || [ -r "$n" ] || die "no keys in $n"; done
  if [ ! -e "$W"/keys.given ] && [ -s "$W"/seed/authorized_keys ]; then mv "$W"/seed/authorized_keys "$W"/keys.given; fi      # of a setup.sh of before
  { if [ -z "$keys" ]; then :; elif [ -e "$W"/fresh ]; then cat "$keys"; elif [ -s "$W"/keys.given ]; then grep -vxFf "$W"/keys.given "$keys" || true; fi; [ -z "$addkeys" ] || cat "$addkeys"; } > "$W"/keys.new
  [ ! -s "$W"/keys.new ] || newkeys=1 CHANGED=1
  { cat "$W"/key.pub "$W"/seed/authorized_keys 2>/dev/null || true; cat "$W"/keys.new; } | awk '!s[$0]++' > "$W"/keys.seed; put "$W"/seed/authorized_keys 644 < "$W"/keys.seed || true
  if [ -n "$keys" ] || [ -e "$W"/fresh ] || [ -s "$W"/keys.given ]; then
    { if [ -n "$keys" ] || [ ! -s "$W"/keys.given ]; then echo '# the keys that the machine was given'; [ -z "$keys" ] || cat "$keys"; else cat "$W"/keys.given; fi; [ -z "$addkeys" ] || cat "$addkeys"; } | awk '!s[$0]++' > "$W"/keys.seed
    put "$W"/keys.given 644 < "$W"/keys.seed || true
  fi; rm -f "$W"/keys.new "$W"/keys.seed
  if [ -d "$host_content" ] && root; then [ -s "$W"/content ] || stat -c '%u:%g %a' "$host_content" > "$W"/content; chown "$U":"$U" "$host_content"; rights "$host_content" "$U" || say "no default rights on /content: files created on the host are read-only in the machine"; fi
  if root && [[ -d $host_content ]] && command -v git >/dev/null; then
    if ! git config --system --get-all safe.directory | grep -qxF -- "$host_content"; then
      if git config --system --add safe.directory "$host_content"; then
        printf '%s\n' "$host_content" > "$W/gitsafe"
      fi
    fi
  fi
  put "$W"/seed/mounts 644 < <(mounts) || true
  [ -z "$expires" ] || { date -d "$expires" +%s >/dev/null 2>&1 || die "--expires: not a time"; put "$W"/seed/rw/expires 644 <<< "$expires"; } || true      # shown at login; the machine reads it then
  put "$W"/seed/rw/notice 644 < <(echo "$NOTICE"; slow) || true
  [ ! -d "$W"/kit ] || rm -rf "$W"/kit
  put "$W"/conf 644 < <(printf 'name=%s\nmem=%s\ncpus=%s\ndisk=%s\nssh_port=%s\nmtu=%s\nextra=%s\nspare=%s\nforward=%s\nkernel=%s\n' "$name" "$mem" "$(nproc)" "$(du -h --apparent-size "$W"/root.ext4 | cut -f1)" "$port" "${VM_MTU:-$(conf mtu 65520)}" "${VM_CMDLINE:-$(conf extra)}" "${VM_SPARE:-$(conf spare "$(spare0)")}" "${VM_FORWARD:-$(conf forward)}" "$(sha256sum < "$W"/bin/linux | cut -c1-12)"
    n=${VM_SYNC:-$(conf sync)}; case $n in fast|safe) echo "sync=$n" ;; esac; [ "$(conf core)" != on ] || echo core=on) && again=1
  if [[ -f $manifest && $manifest != "$W/kit.pin" ]]; then
    put "$W/kit.pin" 644 < "$manifest" || true
  fi
  [ "$me" = "$CMD" ] || put "$CMD" 755 < "$me" || true
  [ ! -s "$W"/seed/rw/tailnet-ip ] || touch "$W"/tailnet             # it is on the tailnet (a machine from before this mark)
  tuned || again=1
  for n in linux passt; do ! i=$(alive $n) || [[ $(readlink "/proc/$i/exe") != *' (deleted)' ]] || again=1; done      # an `up --later` before this one: now
  if [ $again = 1 ] && alive linux >/dev/null; then if [ $later = 0 ]; then stop; else say "the machine goes on as it is until its next reboot"; fi; fi
  if ! alive linux >/dev/null || ! gssh true 2>/dev/null; then start || { [ ! -s "$R"/router ] || die "$(cat "$R"/router)"; [ -e "$R"/waiting ] || { next "${E[@]:1}"; [ "$new" = 0 ] || undo "the machine did not come up"; }; die "the machine did not come up ($LOG)$(! n=$(waits) || echo ": $n")"; }; CHANGED=1; fi
  guarded || decoy_start "$(alive linux)"                        # one that an older setup.sh started has none
  rm -f "$W/.guest-installing"
  if [ $newkeys = 0 ] || give_keys < "$W"/seed/authorized_keys; then cat "$W"/key.pub > "$W"/seed/authorized_keys; else say "the new keys work after the next start"; fi
  rm -f "$W"/fresh "$W"/seed/hostname
  # Expand variables in the guest shell.
  # shellcheck disable=SC2016
  [ -e "$W"/own-key ] || ! gssh 'read -r own; for f in /root/.ssh/authorized_keys "$(getent passwd agent | cut -d: -f6)/.ssh/authorized_keys"; do grep -qxF "$own" $f || continue
    cp -p $f $f.new && awk -v o="$own" "\$0 == o || !/^ssh-ed25519 [A-Za-z0-9+\/=]+ dot-bridge-guest\$/" $f > $f.new && mv $f.new $f; done' < "$W"/key.pub || touch "$W"/own-key
  [ ! -e "$W"/tailnet ] || [ -n "$ts_token" ] || for _ in $(seq 20); do [ ! -s "$W"/seed/rw/tailnet-ip ] || break; sleep 1; gssh systemctl start "$(tailnet_unit)" >/dev/null 2>&1 || true; done
  # Expand variables in the guest shell.
  # shellcheck disable=SC2016
  [ -e "$W"/docker-score2 ] || [ -z "$(image_prefix)" ] || ! gssh 'm=/var/lib/.docker-score d=/etc/systemd/system/docker.service.d; f=$d/10-builds.conf
    if [ "$(cat $m 2>/dev/null)" = 2 ]; then exit 0; elif [ -e $m ]; then [ "$(grep -v "^#" $f 2>/dev/null | paste -sd,)" = "[Service],OOMScoreAdjust=0" ]; else ! grep -qs OOMScoreAdjust $d/*.conf; fi && {
      mkdir -p $d && printf "[Unit]\nStartLimitIntervalSec=0\n[Service]\n# so that a build that fills the memory is ended, and not the programs beside it\nOOMScoreAdjust=-10\n" > $f && systemctl daemon-reload || exit 1
      p=$(systemctl show -p MainPID --value docker); test "${p:-0}" = 0 || echo -10 > /proc/$p/oom_score_adj; }; echo 2 > $m' || touch "$W"/docker-score2
  t=$(tasks); [ -z "$t" ] || gssh "test -e /run/.threads-max || grep -q sysctl.kernel.threads-max= /proc/cmdline || grep -qsE '^[[:space:]]*-?kernel[./]threads-max' /etc/sysctl.conf /etc/sysctl.d/*.conf || test \$(cat /proc/sys/kernel/threads-max) -le $t || echo $t > /proc/sys/kernel/threads-max; touch /run/.threads-max" || true
  [ "$fresh" = 0 ] || timeout 60 bash -c "$(declare -f gssh guest_ssh_args conf); loopback=$(printf %q "$loopback"); W=$(printf %q "$W"); gssh apt-get update -qq" >/dev/null 2>&1 & f=$!
  if [ -n "$ts_token" ]; then
    enroll_guest "$ts_token" "$ts_tag" "$name" || die "tagged guest enrollment failed"
    touch "$W"/tailnet
    CHANGED=1
  fi
  wait $f 2>/dev/null || true
  [ $CHANGED = 0 ] || result changed "$(note)"
  result ok "$(note)"
}
check() {
  local bad=() n
  [ -r "$W"/conf ] || result drift "not installed"
  [ "$(engine)" != qemu ] || [ ! -r "$manifest" ] || for n in linux.kernel linux.qemu.tgz linux.data.tgz; do sha "$(want <(pins) $n)" "$W"/qemu/$n || bad+=("$n is another one"); done
  for n in linux passt; do [ "$n:$(engine)" != linux:qemu ] || continue; [ ! -r "$manifest" ] || sha "$(want <(pins) $n)" "$W"/bin/$n || bad+=("$n is another one"); done
  [ "$me" = "$CMD" ] || cmp -s "$me" "$CMD" || bad+=("$CMD is another version")
  if [ -e "$R"/off ]; then bad+=("the machine is switched off (dot-bridge-guest start)"); elif ! gssh true 2>/dev/null; then bad+=("the machine does not answer"); fi
  tuned || bad+=("it was started in another way than now (GLIBC_TUNABLES, sync=$(synced)), by an older setup.sh or before a change: restart it")
  [ -n "$(super)" ] || [ -e "$R"/off ] || bad+=("nobody watches over it")
  [ -e "$R"/off ] || guarded || { sleep 4; guarded; } || bad+=("the two decoys that stand in for it when the RAM runs out are not there (dot-bridge-guest restart)")
  if [ ${#bad[@]} -gt 0 ]; then n=$(printf '; %s' "${bad[@]}"); result drift "${n#; }"; fi
  result ok "$(note)"
}
down() {
  [[ -f $W/conf || -f $W/.guest-installing ]] || result ok "nothing to remove"
  takeaway
  result changed "removed"
}
takeaway() {
  stop >/dev/null 2>&1 || true
  local m n; for m in "$W"/share/drive "$W"/share/content "$R"/drive "$R"/mem; do umount "$m" 2>/dev/null || umount -l "$m" 2>/dev/null || true; done
  ! grep -qE " ($R|$W/share)/" /proc/self/mountinfo || die "something is still mounted below $R or $W/share"
  if [ -s "$W"/content ]; then read -r m n < "$W"/content; rights "$host_content" || true; chown "$m" "$host_content" || true; chmod "$n" "$host_content" || true; fi      # as it was
  if [[ -s $W/gitsafe ]]; then
    git config --system --fixed-value --unset-all safe.directory "$(cat "$W/gitsafe")" || true
  elif [[ -f $W/gitsafe ]]; then
    git config --system --fixed-value --unset-all safe.directory '*' || true
  fi
  [ -z "${KEEPLOG:-}" ] || [ -z "${DOT_BRIDGE_GUEST_HOME:-}" ] || { mv "$LOG" /tmp/dot-bridge-guest.log; mv "$LOG".console /tmp/dot-bridge-guest.log.console; } 2>/dev/null || true
  rm -rf --one-file-system "$W" "$R" "$CMD" "$LOCK" 2>/dev/null || [ -z "$(ls -A "$W" 2>/dev/null)" ] || die "not all of $W could be taken away"; [ -n "${KEEPLOG:-}" ] || rm -f "$LOG" "$LOG".console
}
status() {
  if gssh true 2>/dev/null; then echo "on: $(note)"; gssh 'uptime -p; systemctl is-system-running; free -h | sed -n 2p; df -h / | tail -1' || true
  elif [ -e "$R"/off ]; then echo "off (sudo dot-bridge-guest start)"; return 1; elif [ -e "$R"/host ]; then echo "this host refuses its kernel (sudo dot-bridge-guest up tries the others): $(cat "$R"/host)"; return 1; elif waits; then return 1; else echo "starting, or in trouble (sudo dot-bridge-guest log)"; return 1; fi
}
case ${1:-} in
  up|start|restart|_run)
    [ ! -s "$W/seed/rw/ts-key" ] || result failed "Remove the unverified seed auth key before starting the guest."
    ;;
esac
[ $# -gt 0 ] || { sed -n '5,10p' "$me"; exit 2; }
root || [ -n "${DOT_BRIDGE_GUEST_HOME:-}" ] || { say "needs root: sudo ${0##*/} $*"; exit 1; }
case $1 in up|down|start|stop|restart) exec 9> "$LOCK"; flock -w 900 9 || { say "another call has been running for 15 minutes"; echo "failed another call is running"; exit 1; } ;; esac
case $1 in
  up) shift; up "$@" ;; check) check ;; down) down ;; start) start ;; stop) stop; touch "$R"/off ;; restart) stop; start ;; status) status ;;
  ssh) shift; gssh "$@" ;; log) { tail -n 60 "$LOG"; tail -n 20 "$R"/network.log; tail -n 60 "$R"/console; } 2>/dev/null | scrub_console ;; _run) run ;; _decoys) decoys "$2" ;; *) sed -n '5,10p' "$me"; exit 2 ;;
esac
