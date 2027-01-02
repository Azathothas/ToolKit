"""Provision and connect to a lease-owned daemon using its independently observed host identity."""

import contextvars
import functools
import hashlib
import json
import os
import re
import secrets
import shlex
import subprocess
import time
import warnings
from contextlib import contextmanager, suppress

from websockets.exceptions import InvalidProxy

from . import ssh_family
from .compute_exchange import host_command
from .profile_locks import FileLock
from . import compute_ask, compute_keys, compute_platform, compute_transport
from .compute_draft import access, field, local, require
from .compute_errors import NO_ACTIVE_RECORD, ConfirmedRefusal
from .compute_portal import KeptSession, lease_token
from .errors import BridgeError, ValidationError

# The platform's own sshd listens on 0.0.0.0:22 and [::]:22 with no authentication in the sampled guests
# (MEASURED 2026-12-18). No session runs on it: the platform route only passes through it (compute_platform).
# The gate is on the lease daemon instead: the recorded listener
# must be the lease's own sshd process (exe, title naming the lease config, start time), every listening
# socket on its port must be a loopback socket held by an open descriptor of that process (socket inode in
# /proc/PID/fd), both the IPv4 and IPv6 tables must be readable, and the daemon must exempt loopback from
# OpenSSH per-source penalties. It also reports the guest boot id and the lease host-key fingerprint, which
# identify the machine and the daemon for replacement detection.
GUEST_IDENTITY = """
import base64,hashlib,ipaddress,json,os,socket,subprocess,sys
from pathlib import Path
lease=Path.home()/".local/state/dot-bridge-cloud-worker/leases"/sys.argv[1]
root=Path(sys.argv[2] if len(sys.argv)>2 else "/proc")
out=dict(daemon=False,complete_tables=False,lease_listening=False,lease_loopback_only=False,
         lease_socket_owned=False,platform_port22_wildcard=None,penalty_exempt=None,port=None,pid=None,birth=None)
# Machine and daemon identity first, so a replaced machine is reported as replaced even when its listener is gone.
boot=root/"sys/kernel/random/boot_id"
out["boot_id"]=boot.read_text().strip() if boot.is_file() else None
mark=Path("/workspace/.dot-bridge-lease")
try:
    out["workspace"]=mark.read_text().strip() if mark.is_file() and not mark.is_symlink() else None
except (OSError,ValueError):
    out["workspace"]=None
try:
    pub=(lease/"host.pub").read_text().split()
    out["host_fingerprint"]="SHA256:"+base64.b64encode(hashlib.sha256(base64.b64decode(pub[1])).digest()).decode().rstrip("=")
except (OSError,IndexError,ValueError):
    out["host_fingerprint"]=None
try:
    record=json.loads((lease/"listener.json").read_text())
    port,pid=int(record["port"]),int(record["pid"])
    out.update(port=port,pid=pid,birth=record["birth"])
    proc=root/str(pid)
    config=str(lease/"sshd_config").encode()
    title=(proc/"cmdline").read_bytes().replace(bytes(1),b" ").strip()
    link=proc/"exe"
    # procfs always has a symlink here; a regular file only exists in the offline fixture tree.
    exe=os.readlink(link) if link.is_symlink() else (link.read_text().strip() if link.is_file() else "")
    birth=(proc/"stat").read_text().rsplit(")",1)[1].split()[19]
    started=any(title==p+b"/usr/sbin/sshd -f "+config or title.startswith(p+b"/usr/sbin/sshd -f "+config+b" ")
                for p in (b"",b"sshd: "))
    comm=(proc/"comm").read_text().strip()
    out["daemon"]=comm=="sshd" and exe=="/usr/sbin/sshd" and started and birth==record["birth"]
    held=set()
    for fd in (proc/"fd").iterdir():
        try:
            target=os.readlink(fd) if fd.is_symlink() else fd.read_text().strip()
        except OSError:
            continue
        if target.startswith("socket:[") and target.endswith("]"):
            held.add(target[8:-1])
    tables=0
    lease_rows=[]
    platform=[]
    for family,table in ((socket.AF_INET,"tcp"),(socket.AF_INET6,"tcp6")):
        path=root/"net"/table
        if not path.is_file(): continue
        tables+=1
        for line in path.read_text().splitlines()[1:]:
            fields=line.split()
            if len(fields)<10 or fields[3]!="0A": continue
            addr,hexport=fields[1].split(":")
            data=bytes.fromhex(addr)
            if sys.byteorder=="little":
                data=b"".join(data[i:i+4][::-1] for i in range(0,len(data),4))
            loopback=ipaddress.ip_address(socket.inet_ntop(family,data)).is_loopback
            if int(hexport,16)==port: lease_rows.append((loopback,fields[9] in held))
            if int(hexport,16)==22: platform.append(loopback)
    out.update(complete_tables=tables==2,lease_listening=bool(lease_rows),
        lease_loopback_only=bool(lease_rows) and all(l for l,_ in lease_rows),
        lease_socket_owned=bool(lease_rows) and all(o for _,o in lease_rows),
        platform_port22_wildcard=bool(platform) and not all(platform))
    if str(root)=="/proc":
        shown=subprocess.run(["/usr/sbin/sshd","-T","-f",str(lease/"sshd_config")],capture_output=True,text=True)
        out["penalty_exempt"]=[l.split(None,1)[1] for l in shown.stdout.splitlines()
                               if l.startswith("persourcepenaltyexemptlist ")]
except (OSError,KeyError,ValueError,IndexError):
    pass
print(json.dumps(out))
"""
LEASE_DIR = ".local/state/dot-bridge-cloud-worker/leases"
START = 'exec /usr/bin/python3 -IB "$HOME/.local/share/dot-bridge-cloud-worker/lease-sshd.py" "$1" "$2"'
# A random name that this lease gives its workspace once. A platform restart keeps it; a new workspace has none.
WORKSPACE_MARK = """
set -eu
umask 077
f=/workspace/.dot-bridge-lease
if [ ! -e "$f" ]; then
  t="$f.$$"
  od -An -N16 -tx1 /dev/urandom | tr -d ' \\n' > "$t"
  ln "$t" "$f" 2>/dev/null || :
  rm -f "$t"
fi
cat "$f"
"""
HOST = 'exec /usr/bin/ssh-keygen -lf "$HOME/.local/state/dot-bridge-cloud-worker/leases/$1/host.pub" -E sha256'
RELAY = """
set -eu
dir="$HOME/.local/state/dot-bridge-cloud-worker/leases/$1"
test -d "$dir"
umask 077
DBRELAY_LEASE_TOKEN=$(cat "$dir/portal-token")
export DBRELAY_LEASE_TOKEN
# The platform sets these for its own programs. The relay gets none of them.
for name in $(env | sed -n 's/^\\(RUST_[A-Z0-9_]*\\|CODEX_[A-Z0-9_]*\\)=.*/\\1/p'); do unset "$name"; done
setsid -f "$HOME/.local/bin/dbrelay" ws-serve -origin "$2" -lease "$1" -port "$3" -pid "$4" -birth "$5" \
  </dev/null >"$dir/portal.log" 2>&1
# Return only once the relay accepts connections on its portal port.
exec /usr/bin/python3 -IB -c '
import socket,time
for _ in range(100):
    try:
        socket.create_connection(("127.0.0.1",8080),0.2).close(); raise SystemExit(0)
    except OSError: time.sleep(0.1)
raise SystemExit(1)'
"""


# The platform's own state. Wiping it took the platform exec server offline for good in a measured drill
# (FACTS.md, 2026-12-18), so compute never writes to, cleans or even names these paths in its own remote
# commands and scripts. Compute state lives in /workspace or the lease's own directory (LEASE_DIR/HANDLE).
PLATFORM_STATE = re.compile(
    r"(?:~|\$HOME|\$\{HOME\}|/home/[A-Za-z0-9_.-]+|/root)?/\.(?:codex|config|docker)(?![A-Za-z0-9_-])"
    # Relative to the SSH session's home or the exec channel's /tmp working directory.
    r"|(?:^|[\s\"'=;:(])(?:\./)?\.(?:codex|config|docker)(?![A-Za-z0-9_-])"
    r"|/tmp/codex-|(?:^|[\s\"'=;:(])(?:\./)?codex-"
)


def require_no_platform_state(*parts):
    require(
        not any(PLATFORM_STATE.search(str(part)) for part in parts),
        "compute never touches the container's platform state (~/.codex, ~/.config, ~/.docker, /tmp/codex-*).",
    )


def shell(manager, row, argv):
    require_no_platform_state(*argv)
    res = host_command(manager, row, argv, cwd="/tmp", output_bytes_cap=8192, timeout_ms=45_000)
    if res.get("exit_code") is None:
        # The service ended the command at its time limit. A machine under load answers late, and that says nothing
        # about the lease (compute_guest.execute has the same rule for a guest).
        raise BridgeError(
            "The lease is busy and did not answer in time. It keeps its admission and is checked again shortly.",
            code="cloud_env_busy",
            details={"reason": "machine_busy", "retry_after_s": 30},
        )
    if res.get("exit_code") != 0:
        # What the program finds out is in its output. Here it could not do its work.
        failure = BridgeError(
            "Lease guest operation refused.", code="environment_unverified", details={"reason": "check_unfinished"}
        )
        failure.returncode = res.get("exit_code")
        raise failure
    return res["stdout"].strip()


def guest_home(manager, row):
    home = shell(manager, row, ["sh", "-c", 'printf %s "$HOME"'])
    require(re.fullmatch(r"/[A-Za-z0-9_/-]+", home) and ".." not in home, "Invalid guest home.")
    return home


def write_guest(manager, row, path, data):
    require_no_platform_state(path)
    from .upload_slots import upload

    upload(lambda: manager.service.write_file(row["environment_id"], path, data))


EXEMPT = {"127.0.0.1/32", "::1/128"}


def exempt_exactly(values):
    """sshd -T shows the effective exemption of the lease config; both loopback ranges must be listed."""
    return isinstance(values, list) and len(values) == 1 and set(values[0].split(",")) == EXEMPT


def read_identity(manager, row, worker):
    return json.loads(shell(manager, row, ["/usr/bin/python3", "-IB", "-c", GUEST_IDENTITY, worker]))


def identity(manager, row, worker=None):
    """One exec: the guest boot id and lease host key (compared first), then the lease listener gate."""
    worker = worker or row["compute"]["generation"]
    if "guest_options" in row["compute"]:
        from . import compute_guest

        observed = compute_guest.seen(manager, worker, row)
        expected = row["compute"].get("ssh") or {}
        if all(expected.get(k, observed[k]) == observed[k] for k in ("pid", "birth", "port")) or (
            compute_guest.router_only(expected, observed)
        ):
            return observed
        # `seen` compared the name, the machine id and the host key: this is the same guest in another life.
        raise Restarted(
            "The guest restarted. Its name, machine id and host key are unchanged; its programs ended. "
            "The lease timer admits it again before the next login.",
            code="lease_restarted",
            details={"reason": "restarted", "changed": ["listener"]},
        )
    seen = read_identity(manager, row, worker)
    same_machine(row["compute"], seen)
    if listener_ended(row["compute"], seen):
        raise ListenerEnded(
            "The lease's SSH server ended. The machine did not restart: its boot, host key and workspace are "
            "unchanged. The bridge starts the server again before the next login.",
            code="lease_restarted",
            details={"reason": LISTENER_ENDED, "changed": ["listener"]},
        )
    info = row["compute"].get("ssh") or {}
    expected = info.get("port", seen.get("port"))
    require(
        seen.get("daemon") is True
        and seen.get("complete_tables") is True
        and seen.get("lease_listening") is True
        and seen.get("lease_loopback_only") is True
        and seen.get("lease_socket_owned") is True
        and type(seen.get("port")) is int
        and seen["port"] != 22
        and seen["port"] == expected
        # The certified daemon process: once recorded, the same PID and start time.
        and all(info.get(k) is None or info[k] == seen.get(k) for k in ("pid", "birth"))
        and exempt_exactly(seen.get("penalty_exempt")),
        "Lease SSH listener isolation is unverified.",
    )
    return seen


def isolation(manager, row):
    return identity(manager, row)


class Replaced(ConfirmedRefusal):
    """The lease host key, or the boot id together with the workspace, differs from the admitted generation."""


NEW_DISK = "new_disk"
NEW_DISK_TEXT = (
    "NEW DISK: everything that was on it is gone. The service started this machine again with an empty disk, so there "
    "is no login. dot_bridge compute down NAME ends the lease, and compute up NAME starts a new one."
)


# For a machine that never got a mark, because it could not write one or an older version started it.
MAYBE_NEW_DISK_TEXT = (
    "NEW DISK? The disk may be new: it has no mark to compare, and what the bridge had put on it is missing. The "
    "service started this machine again, and there is no login. The lease is renewed as before. dot_bridge compute "
    "down NAME copies the outputs if they are there and ends the lease, and compute up NAME starts a new one."
)
NO_MARK = "The disk may be the same one or a new one: it has no mark to compare. The lease is renewed as before."


class NewDisk(Replaced):
    """The machine of this lease runs, and neither our host key nor the name of its workspace is on its disk.
    `marked` is false if no name was ever stored: then only the missing key speaks for a new disk."""

    def __init__(self, changed=(), name="NAME", marked=True):
        text = (NEW_DISK_TEXT if marked else MAYBE_NEW_DISK_TEXT).replace("NAME", name)
        details = {"reason": NEW_DISK, "changed": list(changed), **({} if marked else {"unmarked": True})}
        super().__init__(text, code=NEW_DISK, details=details)

    @classmethod
    def of(cls, member):
        """The one that is recorded."""
        found = member["replaced"]
        return cls(found.get("changed", ()), alias_of(member) or "NAME", is_surely_empty(member))


def has_new_disk(member):
    return (member.get("replaced") or {}).get("reason") == NEW_DISK


def is_surely_empty(member):
    """The stored mark is gone, so nothing of the user is there. Without a mark somebody has to look first."""
    # Older replacement records lack the unmarked flag. The original mark must exist in the record.
    return has_new_disk(member) and bool(member.get("workspace_id")) and not member["replaced"].get("unmarked")


def require_same_disk(member):
    """For everybody who uses files on a machine: go on, or raise NewDisk. The lease timer compares the marks of the
    disk after each return of the machine (`same_machine`, `ask_disk`), and this asks what it found."""
    if has_new_disk(member):
        raise NewDisk.of(member)


def ask_disk(manager, worker, row):
    """The files of the guest are missing on its container. Raise NewDisk if the name of the workspace is, too."""
    from .compute_admission import FAILURES

    member = row["compute"]
    known, name = member.get("workspace_id"), alias_of(member) or "NAME"
    try:
        seen = read_identity(manager, row, worker)
        # Without a mark: is the disk of the guest still there? It is the largest file and the last one to be lost.
        look = ["sh", "-c", '[ ! -e "$1" ] || echo there', "_", f"/workspace/{worker}/vm/root.ext4"]
        gone = not known and not seen.get("workspace") and shell(manager, row, look) != "there"
    except FAILURES:
        return  # Nobody knows. The next visit asks again.
    if known and seen.get("workspace") != known:
        raise NewDisk(["workspace", "guest"], name)
    if gone:
        raise NewDisk(["guest"], name, marked=False)


class Restarted(BridgeError):
    """The admitted machine booted again: same environment, host key and workspace. It must be admitted again."""


class ListenerEnded(Restarted):
    """The admitted machine runs on, but the bridge's own SSH server on it ended. It is started and admitted again."""


LISTENER_ENDED = "listener_ended"


def listener_ended(member, seen):
    """After same_machine: the admitted server is gone and nothing took its place. A guest has its own supervisor,
    and a workspace without a stored name proves nothing."""
    return bool(
        "uml_identity" not in member
        and (member.get("ssh") or {}).get("pid")
        and member.get("workspace_id")
        and seen.get("workspace") == member["workspace_id"]
        and seen.get("daemon") is False
        and seen.get("lease_listening") is False
    )


def server_started_again(member, previous, observed, seen):
    """The bridge's own server runs again on the machine that was admitted: only its process is another one. Boot,
    host key, port and client key are the stored ones, and the workspace has the name that this lease gave it."""
    changed = {key for key, value in observed.items() if previous.get(key) != value}
    return (
        bool(changed)
        and changed <= {"pid", "birth"}
        and bool(member.get("workspace_id"))
        and seen.get("workspace") == member["workspace_id"]
    )


# The relay dials only the process that it was started for, and it holds the portal's port.
END_RELAY = """
import os,signal,sys,time
from pathlib import Path
def relays():
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit(): continue
        try:
            words=(entry/"cmdline").read_bytes().split(b"\\0")
            if entry.stat().st_uid==os.getuid() and b"ws-serve" in words and sys.argv[1].encode() in words:
                yield int(entry.name)
        except OSError: continue
for sign in (signal.SIGTERM,signal.SIGKILL):
    for _ in range(20):
        found=list(relays())
        if not found: raise SystemExit
        for pid in found:
            try: os.kill(pid,sign)
            except ProcessLookupError: pass
        time.sleep(0.1)
raise SystemExit(1)
"""


def replacement(changed, unmarked=False):
    """`unmarked`: only a new boot, and no mark says whether the disk is the same one. In doubt the lease goes on."""
    text = "The lease machine or its SSH daemon was replaced."
    details = {"reason": "replaced", "changed": list(changed), **({"unmarked": True} if unmarked else {})}
    return Replaced(f"{text} {NO_MARK}" if unmarked else text, code="environment_replaced", details=details)


def known_disk(member):
    return {"workspace_id": member.get("workspace_id"), "alias": alias_of(member)}


def same_machine(member, seen):
    """Raise Restarted for a new boot of the admitted machine, and Replaced for another machine."""
    info = member.get("ssh") or {}
    changed = [
        name
        for name, before, now in (
            ("boot_id", info.get("boot_id"), seen.get("boot_id")),
            (
                "host_key",
                compute_keys.fingerprint(info["host_key"]) if info.get("host_key") else None,
                seen.get("host_fingerprint"),
            ),
        )
        if before is not None and before != now
    ]
    if changed == ["boot_id"] and info.get("host_key") and member.get("workspace_id"):
        # The host key was compared above. The workspace name proves that the files are the same ones too.
        if seen.get("workspace") == member["workspace_id"]:
            raise Restarted(
                "The machine restarted with its environment and host key. Its programs ended. Its disk is the same one. "
                "Files written in the last minute may be lost or empty. Run sync or fsync important files before an "
                "outage. It is admitted again before the next login.",
                code="lease_restarted",
                details={"reason": "restarted", "changed": changed},
            )
        changed.append("workspace")
    marked, name = bool(member.get("workspace_id")), alias_of(member) or "NAME"
    if {"boot_id", "host_key"} <= set(changed):
        if not marked:
            raise NewDisk(changed, name, marked=False)
        if seen.get("workspace") != member["workspace_id"]:
            raise NewDisk([*changed, "workspace"], name)
    if changed:
        raise replacement(changed, unmarked=not marked and "boot_id" in changed)


def late_key(member, seen):
    """`Restarted` if this boot was admitted while the platform still showed the key of the boot before: that key may
    change once more. The caller has compared our host key and the boot (`same_machine`)."""
    boot, workspace = member.get("platform_key_of_last_boot"), member.get("workspace_id")
    if not boot or not workspace or (boot, workspace) != (seen.get("boot_id"), seen.get("workspace")):
        return None
    return Restarted(
        "The platform wrote its new SSH key after this lease was admitted. The lease timer admits it again.",
        code="lease_restarted",
        details={"reason": "restarted", "changed": ["platform_key"]},
    )


def new_boot(manager, worker, row):
    """The platform's key is another one. Return `Restarted` if this is our machine in a new boot: its own host key,
    its workspace and our client key are the stored ones. Raise for anything else. It only reads.

    The service proves that this is the container of our draft (compute_draft.proof), but it has no name for one start
    or one disk of it. So an older copy of the same disk looks like a restart: it has the same host key and name."""
    member = row["compute"]
    guest = "guest_options" in member
    known = {**known_disk(member), "ssh": member.get("host_ssh" if guest else "ssh")}
    if not known["ssh"]:
        # A machine that never had a server of ours has nothing to compare, not even its boot.
        whose = "this guest's container" if guest else "this machine"
        raise ConfirmedRefusal(
            f"The platform's SSH key of {whose} changed, and the lease has nothing on record to tell a restart from "
            "another machine. compute down copies the outputs and ends the lease.",
            code="environment_unverified",
            details={"reason": "platform_key_changed"},
        )
    seen = read_identity(manager, row, worker)
    try:
        same_machine(known, seen)
    except Restarted as restarted:
        client = compute_keys.fingerprint(compute_keys.identity(manager.home, worker))
        require(known["ssh"].get("client_pin") in (None, client), "The client key of this lease changed.")
        return restarted
    if late := late_key(member, seen):
        return late
    raise ConfirmedRefusal(
        "The platform's SSH key of this lease changed without a restart. Somebody else can be behind it, so nothing "
        "is sent there.",
        code="environment_unverified",
        details={"reason": "platform_key_changed"},
    )


def same_files(manager, worker, row):
    """Before the final copy of a lease that is being retired: this is still the machine with its files.

    The machine can have restarted. Nothing admits a retired lease again, so its boot is new and its SSH server is
    gone. The copy needs neither of them: it goes over the exec channel."""
    if "guest_options" in row["compute"]:
        return guest_with_files(manager, worker, row)
    try:
        same_machine(row["compute"], read_identity(manager, row, worker))
    except Restarted:
        pass


def guest_with_files(manager, worker, row):
    """The outputs are on the disk of the guest. A restart of its container ended the guest: start it again."""
    from . import compute_guest
    from .compute_admission import FAILURES, unavailable
    from .compute_draft import could_log_in, guest_unreachable
    from .compute_record import step

    member = row["compute"]
    try:
        compute_guest.seen(manager, worker, row)
    except FAILURES as exc:
        ended = guest_unreachable(exc) and not unavailable(exc)
        startable = could_log_in(member) and member.get("uml_identity") and not member.get("guest_stopped")
        if not (ended and startable):
            raise
        step("starting the guest to copy its outputs")
        try:
            observed = compute_guest.seen(manager, worker, row, "up")
        except Replaced:
            raise
        except FAILURES:
            raise exc from None  # The first failure says that the guest is unreachable, which bounds the attempts.
        compute_guest.record_network(member, observed)
        manager._store(worker, row)


def origin(manager, row):
    response = manager.asb.unary(
        "EnvironmentService/ListPortals", {"environment_id": row["environment_id"]}, timeout=20
    )
    portals = field(field(response, "portals"), "values")
    require(isinstance(portals, list), "Incomplete portal inventory.", "portal_unavailable")
    matches = [p for p in portals if field(p, "container_port") in (8080, "8080")]
    require(len(matches) == 1, "Expected one lease HTTP portal.", "portal_unavailable")
    portal = matches[0]
    url = field(portal, "url")
    require(
        field(portal, "protocol") == "PORTAL_PROTOCOL_HTTP"
        and field(field(portal, "access"), "scope") == "PORTAL_SCOPE_OWNER"
        and isinstance(url, str)
        and re.fullmatch(r"https://[a-z0-9-]+\.chatgpt\.site/?", url),
        "Expected a private owner portal.",
    )
    return url.rstrip("/")


def setup(manager, worker, row):
    if "guest_options" in row["compute"]:
        platform_key = access(manager, worker, row, admitting=True)
        from . import compute_guest
        from .compute_draft import legacy_guest_relay

        compute_guest.setup(manager, worker, row, platform_key)
        if legacy_guest_relay(row["compute"]):
            return
        from .compute_admission import FAILURES, authority_check

        try:
            with authority_check(manager, worker, row):
                setup_container(manager, worker, row, platform_key, host_plane=True)
        except FAILURES as exc:
            local(manager, worker, row)
            row["compute"]["host_setup"] = {"ok": False, "reason": type(exc).__name__}
        else:
            row["compute"]["host_setup"] = {"ok": True}
        row["compute"].pop("host_route", None)
        row["compute"].pop("host_proof", None)
        manager._store(worker, row)
        return
    platform_key = access(manager, worker, row, admitting=True)
    if row["compute"].get("ssh"):
        # After a restart the platform can still show its old key (late_key), and then nobody has compared the machine
        # yet. Do it before a program of ours starts there.
        with suppress(Restarted):
            same_machine(row["compute"], read_identity(manager, row, worker))
    return setup_container(manager, worker, row, platform_key)


def mark_workspace(manager, row):
    """Name the workspace once. Without a name a later restart cannot be told from a replacement."""
    if row["compute"].get("workspace_id"):
        return
    try:
        name = shell(manager, row, ["sh", "-c", WORKSPACE_MARK])
    except BridgeError as exc:
        from .compute_errors import Outcome, classify_failure

        if getattr(exc, "returncode", None) is None or classify_failure(exc) == Outcome.TRANSIENT:
            raise
        return  # The guest answered but cannot store the name: only the restart check is lost.
    if isinstance(name, str) and re.fullmatch("[0-9a-f]{32}", name):
        row["compute"]["workspace_id"] = name


SERIES_S = 7200


def count_restart(member, at, reason=None, container=False):
    """A restart of the machine, or of the bridge's SSH server on it (reason LISTENER_ENDED). `container`: that of a
    guest, which ends the guest, too."""
    field = "server_restarted" if reason == LISTENER_ENDED else "restarted"
    before = member.get(field) or {}
    # Restarts that follow each other within SERIES_S are one fault of the service (compute_machine.restarts).
    series = before.get("series") or {"since": before.get("at"), "count": 1}
    series = (
        {"since": series["since"], "count": series["count"] + 1}
        if before and 0 <= at - before.get("at", 0) <= SERIES_S
        else {"since": at, "count": 1}
    )
    member[field] = {"at": at, "count": before.get("count", 0) + 1, "series": series}
    if container:
        member[field]["container"] = True
    if not container and (outer := before["at"] if before.get("container") else before.get("container_at")):
        member[field]["container_at"] = outer  # Only the guest started again. Its container runs since then.


def setup_container(manager, worker, row, platform_key, *, host_plane=False):
    public = compute_keys.identity(manager.home, worker)
    from .compute_draft import prior_recipe

    if prior_recipe(row["compute"]):
        from .cloud_worker_env import SOURCE_DIR

        source = (SOURCE_DIR / "lease-sshd.py").read_text(encoding="utf8")
        original = (
            "from pathlib import Path\n"
            '__file__ = str(Path.home() / ".local/share/dot-bridge-cloud-worker/lease-sshd.py")\n'
        )
        argv = ["/usr/bin/python3", "-IB", "-c", original + source, worker, public]
    else:
        argv = ["sh", "-c", START, "_", worker, public]
    receipt = json.loads(shell(manager, row, argv))
    host = receipt["host_key"]
    host_pin = compute_keys.fingerprint(host)
    if host_plane:
        require(host != row["compute"]["ssh"]["host_key"], "Container and guest SSH identities coincide.")
    require(
        receipt.get("handle") == worker and receipt.get("fingerprint") == host_pin != platform_key,
        "Lease daemon identity conflicts with platform SSH.",
    )
    verified = shell(manager, row, ["sh", "-c", HOST, "_", worker]).split()
    require(len(verified) >= 2 and verified[1] == host_pin, "Independent lease host-key check failed.")
    port = receipt.get("port")
    require(type(port) is int and 1024 <= port <= 65535, "Invalid lease daemon port.")
    control = {k: v for k, v in row["compute"].items() if k != "guest_options"}
    seen = identity(manager, {**row, "compute": {**control, "ssh": {"port": port}}}, worker)
    require(seen.get("host_fingerprint") == host_pin, "Lease host key changed during setup.")
    boot = receipt.get("boot_id")
    require(isinstance(boot, str) and boot and boot == seen.get("boot_id"), "Guest boot identity unverified.")
    field = "host_ssh" if host_plane else "ssh"
    restarted = False
    try:
        same_machine({**known_disk(row["compute"]), "ssh": row["compute"].get(field)}, seen)
    except Restarted:
        restarted = True
    if restarted:
        # Read after the boot was, so that it is never older than the boot that is stored with it.
        from .compute_portal import host_key_pin

        platform_key = host_key_pin(manager.service, row["environment_id"])
        require(host_pin != platform_key, "Lease daemon identity conflicts with platform SSH.")
    local(manager, worker, row)
    compute_keys.pin(manager.home, worker, worker + ("-host" if host_plane else ""), host)
    require(type(seen.get("pid")) is int and isinstance(seen.get("birth"), str), "Lease daemon process unverified.")
    observed = {
        "port": port,
        "host_key": host,
        "client_pin": compute_keys.fingerprint(public),
        "boot_id": boot,
        # The certified daemon process; the relay dials only while this PID and start time hold the port.
        "pid": seen["pid"],
        "birth": seen["birth"],
    }
    previous = row["compute"].get(field)
    if not host_plane and not restarted and previous and server_started_again(row["compute"], previous, observed, seen):
        # The relay goes with the old server, so its portal is opened again for the new one.
        shell(manager, row, ["/usr/bin/python3", "-IB", "-c", END_RELAY, worker])
        local(manager, worker, row)
        row["compute"].setdefault("restart", {"at": time.time(), "reason": LISTENER_ENDED})
        previous = None
    if restarted:
        # The relay ended with the old boot, so its portal is opened again for the new listener.
        require(
            previous["host_key"] == host and previous.get("client_pin") == observed["client_pin"],
            "Lease SSH identity changed.",
        )
        previous = None
    if host_plane and previous:
        require(previous["host_key"] == host, "Container SSH key changed.")
        previous = None
    require(previous is None or all(previous.get(k) == v for k, v in observed.items()), "Lease SSH identity changed.")
    row["compute"]["platform_port22_wildcard"] = seen.get("platform_port22_wildcard")
    row["compute"][field] = {**(previous or {}), **observed}
    if not host_plane or restarted:
        same_key = row["compute"].get("portal_host_key") == platform_key
        row["compute"]["portal_host_key"] = platform_key
        if restarted or not same_key:  # Another setup in the same boot goes on waiting for the late key.
            row["compute"].pop("platform_key_of_last_boot", None)
        if restarted and same_key and not host_plane:
            row["compute"]["platform_key_of_last_boot"] = boot
    mark_workspace(manager, row)
    if restarted and host_plane:
        if note := row["compute"].get("restart"):
            row["compute"]["restart"] = {
                **note,
                "container": True,
            }  # The admission counts it (compute_admission.commit).
        else:
            count_restart(row["compute"], time.time(), container=True)
    elif restarted:
        # Kept until the new boot is admitted (compute_admission.commit).
        note = row["compute"].get("restart") or {}
        if not note or note.get("reason") == LISTENER_ENDED:
            row["compute"]["restart"] = {"at": time.time()}
    manager._store(worker, row)


def relay_pin(row):
    """The program that serves the portal: podportal with this digest, or dbrelay while its pin is open. A machine
    that was baked with another podportal goes on with that one: the manifest of its bake names it."""
    from .cloud_worker_env import portal_pin

    member = row["compute"]
    manifest = (member.get("publication") or {}).get("manifest")
    baked = [f"baked={manifest}"] if manifest else []
    digest = portal_pin()
    return [*baked, "podportal=" + (digest or "")] if digest or baked else []


def plain_podportal(manager, row, endpoint, token):
    """Start podportal on a machine without a guest. False: the machine was baked without it."""
    from .cloud_worker_env import portal_pin

    member = row["compute"]
    if not portal_pin() and not member.get("podportal"):
        return False
    pin = relay_pin(row)
    from .compute_guest import KIT

    program = (KIT / "portal.py").read_text(encoding="utf8")
    verifier = hashlib.sha256(bytes.fromhex(token)).hexdigest()
    served = shell(manager, row, ["python3", "-IB", "-c", program, "plain", *endpoint, verifier, *pin]) == ""
    if served:
        member["podportal"] = True  # Also when a later release has no pin for it.
    return served


def start_portal(manager, worker, row, *, url=None):
    """`url`: the recorded portal of a guest whose kit has just answered. The caller compares both beside this."""
    if url is None:
        url = origin(manager, row)
        identity(manager, row)
    local(manager, worker, row)
    with compute_keys.directory(manager.home, worker) as directory:
        try:
            token = portal_token(directory)
        except FileNotFoundError:
            token = lease_token()
            with directory.stage("portal-token", token.encode(), overwrite=False) as (publish, _):
                publish()
    require(re.fullmatch("[0-9a-f]{64}", token), "Invalid lease token.")
    if "guest_options" not in row["compute"]:
        write_guest(manager, row, f"{guest_home(manager, row)}/{LEASE_DIR}/{worker}/portal-token", token.encode())
    port = compute_transport.port_number(row)
    info = row["compute"]["ssh"]
    if "guest_options" in row["compute"]:
        from .compute_draft import legacy_guest_relay
        from .compute_guest import KIT, execute

        host_options = []
        legacy = legacy_guest_relay(row["compute"])
        endpoint = row["compute"].get("host_ssh")
        if endpoint and not legacy and row["compute"].get("host_setup", {}).get("ok", True):
            host_options = [str(endpoint["port"]), str(endpoint["pid"]), endpoint["birth"]]
        if not legacy and not host_options:
            host_options = ["--guest-only"]
        argv = [
            "python3",
            "-IB",
            "-c",
            (KIT / "portal.py").read_text(encoding="utf8"),
            worker,
            url,
            str(info["pid"]),
            info["birth"],
            hashlib.sha256(bytes.fromhex(token)).hexdigest(),
            *host_options,
            *relay_pin(row),
        ]
        # A relay that hangs is replaced within this call, and that alone takes up to 25 s.
        response = execute(manager, row, argv, 60)
        if legacy and response == "legacy-first-use":
            local(manager, worker, row)
            response = execute(manager, row, argv, 30, environment={"DBRELAY_FIRST_USE": token})
        require(not response, "Guest portal did not start.")
    elif not plain_podportal(manager, row, [worker, url, str(port), str(info["pid"]), info["birth"]], token):
        shell(manager, row, ["sh", "-c", RELAY, "_", worker, url, str(port), str(info["pid"]), info["birth"]])
    local(manager, worker, row)
    row["compute"]["ssh"]["origin"] = url
    row["compute"].pop("relay_due", None)
    manager._store(worker, row)


# --- client side ------------------------------------------------------------------------------------

SUFFIX = ".dbr"


def handle_of(host):
    """A lease handle from `env-...` or `env-....dbr` (the ssh_config host form)."""
    name = host[: -len(SUFFIX)] if isinstance(host, str) and host.endswith(SUFFIX) else host
    require(
        isinstance(name, str) and re.fullmatch(r"env-[a-f0-9]{32}", name),
        "Invalid compute host. Use a handle from dot_bridge compute list.",
        "invalid_input",
    )
    return name


# A guest that 0.1.x or an early 0.2.0 build named has a `dots` segment. It keeps that name while it runs.
GUEST_NAME = re.compile(r"[1-9][0-9]*v[0-9]+g[1-9][0-9]*d-(?:dots-)?draft-[0-9]{17}")


HUMAN_ALIAS = re.compile(r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")


def valid_alias(value):
    return isinstance(value, str) and HUMAN_ALIAS.fullmatch(value) and not value.startswith("env-")


def alias_of(member):
    """The name that the user gave a lease, or None. Earlier builds kept it among the guest options."""
    member = member if isinstance(member, dict) else {}
    options = member.get("guest_options")
    return member.get("alias") or (options.get("alias") if isinstance(options, dict) else None)


def lease_name(*given):
    """The name for a new lease, as the user typed it once or twice: dev or dev.dbr."""
    names = {value.removesuffix(SUFFIX) if isinstance(value, str) else value for value in given}
    wrong = next((name for name in names if not valid_alias(name)), None)
    if wrong is not None or len(names) != 1:
        what = f"Invalid name {wrong!r}." if wrong is not None else f"Two names given: {' and '.join(sorted(names))}."
        rule = "Use 1 to 63 lowercase letters, digits and hyphens, with a letter first, for example dev."
        raise BridgeError(f"{what} {rule}", code="invalid_input")
    return names.pop()


def guest_ssh_name(member):
    identity = member.get("uml_identity")
    name = member.get("replacement_ssh_name") or (identity.get("name") if isinstance(identity, dict) else None)
    return name if isinstance(name, str) and len(name) <= 63 and GUEST_NAME.fullmatch(name) else None


def lease_names(row):
    member = row.get("compute") if isinstance(row, dict) else None
    return alias_of(member), guest_ssh_name(member) if isinstance(member, dict) else None


def guest_aliases(rows):
    result = {}
    for handle, row in rows.items():
        alias, name = lease_names(row)
        if alias is not None:
            require(valid_alias(alias) and alias not in result, "Invalid or ambiguous compute alias.")
            result[alias] = handle_of(handle)
        if name:
            require(name not in result, "Ambiguous guest name.")
            result[name] = handle_of(handle)
    return result


def missing_lease_text(name):
    return f"No lease named {name} in this profile. Check `dot_bridge compute list --offline`."


def missing_lease(name, *, for_login=False):
    text = (
        f"No lease of this profile is named {name}. dot_bridge compute list lists the names."
        if for_login
        else missing_lease_text(name)
    )
    return BridgeError(text, code=NO_ACTIVE_RECORD)


def resolve_handle(manager, host, *, records=None):
    value = host.removesuffix(SUFFIX) if isinstance(host, str) else ""
    if GUEST_NAME.fullmatch(value) or valid_alias(value):
        worker = guest_aliases(manager.records(alias=value) if records is None else records).get(value)
        if not worker:
            raise missing_lease(value, for_login=True)
        return worker
    return handle_of(host)


def ssh_path(path):
    """The two Windows SSH clients both accept forward slashes, including the leading pair of a UNC path."""
    return str(path).replace("\\", "/") if os.name == "nt" else str(path)


def dot_bridge_argv(home):
    """This interpreter and package, the same profile. For a process that this one starts now."""
    import sys

    return [ssh_path(sys.executable), "-I", "-m", "dot_bridge", "--codex-home", ssh_path(home.resolve())]


def installed_argv(home):
    """The installed command, for a file that stays: an update of the bridge can move the Python, never the command."""
    from .install_mcp import CHECKOUT, launcher_command

    if CHECKOUT:
        return dot_bridge_argv(home)
    launcher = launcher_command()
    if not os.path.isfile(launcher):
        raise ValidationError(
            f"A saved file needs the installed command {launcher}, which is missing. Install it again."
        )
    return [ssh_path(launcher), "--codex-home", ssh_path(home.resolve())]


def command_text(argv):
    text = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    require(not any(ord(c) < 32 for c in text), "Invalid command path.")
    return text


def proxy_argv(home, worker):
    return [*dot_bridge_argv(home), "compute", "proxy", worker]


def proxy_command(argv):
    return command_text(argv).replace("%", "%%")


def known_hosts_command(argv):
    # OpenSSH splits this into argv itself. It stats argv[0] literally and expands tokens in the remaining words.
    program, *args = argv
    words = [program, *(arg.replace("%", "%%") for arg in args)]
    if os.name != "nt":
        return command_text(words)
    # The bridge prefix consists solely of Windows paths and fixed options. Double quotes protect
    # spaces and apostrophes from OpenSSH's argument splitter. Dollar signs stay literal here.
    text = " ".join(word if re.fullmatch(r"[\w./:@%+=,-]+", word) else f'"{word}"' for word in words)
    require(not any(ord(c) < 32 for c in text), "Invalid command path.")
    return text


def portal_token(directory):
    info = directory.inspect("portal-token")
    with os.fdopen(directory.open_file("portal-token"), "r", encoding="ascii") as stream:
        directory.verify_file("portal-token", stream.fileno(), info, single_link=True)
        token = stream.read(65)
    require(re.fullmatch("[a-f0-9]{64}", token), "Invalid portal token.")
    return token


# A ticket scopes ProxyCommand and KnownHostsCommand to one caller: the admission pass that is certifying the
# lease, or one `compute ssh`/`attach` invocation that has just proven it live. Stock ssh, scp and rsync carry no
# ticket, so they get the full admission decision instead (see compute_admission.authorize).
TICKET_ENV = compute_ask.TICKET
_TICKET = contextvars.ContextVar("compute_ticket", default=None)


@contextmanager
def ticket(token):
    reset = _TICKET.set(token)
    try:
        yield
    finally:
        _TICKET.reset(reset)


# Bulk SSH banner budget: 210s initial authorization and setup, 120s pairing
# (four 20s opens, 3s backoff and 35s PC wait including the 30s Worker wait),
# 210s fresh portal authorization, and 60s for process startup, portal TLS and SSH.
SETUP_SECONDS = 210
# The portal handshake is repeated this long while the failure is transient. Nothing of the session was sent yet.
PORTAL_RETRY_SECONDS = 60
BULK_CONNECT_SECONDS = 2 * SETUP_SECONDS + 120 + 60
# `auto` tries the portal, proves the machine again and then takes the platform route. The ProxyCommand gives up first,
# and says why.
CONNECT_SECONDS = {
    "rendezvous": BULK_CONNECT_SECONDS,
    **dict.fromkeys(("auto", "platform"), SETUP_SECONDS + 30),
}


HTTP_REASONS = {
    429: ("portal_busy", "all connections that this machine accepts at a time are in use. Close one"),
    502: ("machine_offline", "the machine does not answer behind its portal"),
    503: ("machine_offline", "the machine does not answer behind its portal"),
    504: ("machine_offline", "the machine does not answer behind its portal"),
    401: ("portal_refused", "the portal refused this account"),
    403: ("portal_refused", "the portal refused this account"),
    404: ("portal_missing", "the portal of this machine is gone"),
    410: ("portal_missing", "the portal of this machine is gone"),
}


def http_status(exc):
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    return status if type(status) is int else None


# How `compute proxy` and `compute known-host` end, for a client that keeps its connection (README, "Connections").
RETRY, REFUSED, UNUSABLE = compute_ask.RETRY, 77, 78
INTERRUPTED = 130
# Nothing on this PC or in the command can work until somebody changes it. Every other refusal is about the lease.
LOCAL_REASONS = {
    *("local_io", "invalid_input", "lease_from_other_build", "profile_unavailable"),
    *("missing_package", "proxy_unsupported", "tunnel_program_missing"),
    NO_ACTIVE_RECORD,
}


def failure(exc):
    """(reason code, what happened, the exit code) of a connection that did not come about.

    REFUSED and UNUSABLE need a proof: the service refused, the lease is gone or another one, or this PC cannot do it.
    A fault of the network or of the service, and everything unknown, is RETRY."""
    from .compute_admission import LeaseRowChanged
    from .compute_errors import PASSING, Outcome, classify_failure, reason_of, stderr_detail
    from .compute_socket import Unreachable
    from .errors import AsbRpcError, BackendError

    status, outcome = http_status(exc), classify_failure(exc, scope="portal")
    if status in HTTP_REASONS or (status and not isinstance(exc, BridgeError)):
        code, what = HTTP_REASONS.get(status, ("portal_error", "the portal gave an unexpected answer"))
        what = f"HTTP {status}: {what}."
    elif isinstance(exc, BridgeError) or hasattr(exc, "work"):
        code, what = exc.code, stderr_detail(str(exc))
        if code == "environment_unverified" or reason_of(exc) in PASSING:
            code = reason_of(exc) or code
    elif isinstance(exc, ImportError):  # So the web clients say that they need another package for a SOCKS proxy.
        code, what = "missing_package", stderr_detail(str(exc))
    elif isinstance(exc, InvalidProxy):  # Its text has the address, which can have a password.
        code, what = "proxy_unsupported", "the proxy settings of this PC name no usable proxy."
    elif isinstance(exc, Unreachable):
        code, what = "service_unreachable", f"{exc}."
    elif isinstance(exc, OSError) and outcome != Outcome.TRANSIENT:
        code, what = "local_io", f"{type(exc).__name__} on this PC."
    else:
        code, what = "service_unreachable", f"no answer from the service ({type(exc).__name__}). Check the network."
    if (
        outcome == Outcome.TRANSIENT
        or isinstance(exc, LeaseRowChanged)
        or reason_of(exc) in PASSING
        # refresh_failed: the sign-in brought no new token. Without a network it brings none either.
        or code in ("invalid_registry", "lease_busy", "lease_restarted", "refresh_failed")
    ):
        return code, what, RETRY
    if code in LOCAL_REASONS:
        return code, what, UNUSABLE
    ours = isinstance(exc, BridgeError) and not isinstance(exc, (AsbRpcError, BackendError)) and status is None
    return code, what, REFUSED if outcome == Outcome.REFUSED or ours else RETRY


def failure_line(verb, exc, home=None, host=None):
    """One line for stderr: a reason code, what happened, and whether another try can help."""
    code, what, ending = failure(exc)
    what = what if what.endswith((".", "?", "!")) else what + "."
    if (getattr(exc, "details", None) or {}).get("guest_wait_s"):
        return f"dot_bridge compute {verb}: {code}: {what}"
    if ending == RETRY:
        advice = "Try again."
    else:
        from .install_mcp import launcher_command

        advice = "Trying again does not help."
        if home is not None and host:
            name = host.removesuffix(SUFFIX)
            stable = re.fullmatch(r"env-[a-f0-9]{32}", name)
            action = "down" if stable and code in ("environment_replaced", NEW_DISK) else "status"
            if code == "cloud_env_config_error" and (getattr(exc, "details", None) or {}).get("repairable"):
                action = "repair"
            if (stable or valid_alias(name) or GUEST_NAME.fullmatch(name)) and str(home.resolve()).isprintable():
                next_args = ["list", "--offline"] if code == NO_ACTIVE_RECORD else [action, name]
                advice += " Next: " + command_text(
                    [launcher_command(), "--codex-home", str(home.resolve()), "compute", *next_args]
                )
    return f"dot_bridge compute {verb}: {code}: {' '.join(what.split())} {advice}"


def helper(verb, manager, host, body):
    """Run an OpenSSH helper. Its stdout is not ours, so a failure is the last line of stderr and the exit code."""
    import sys

    try:
        return body()
    except KeyboardInterrupt:
        # Ctrl-C reaches every process of the terminal. OpenSSH says what there is to say. The interrupt can hit a read
        # that was made and not begun, and Python would warn about it.
        warnings.simplefilter("ignore", RuntimeWarning)
        return INTERRUPTED
    except Exception as exc:
        from .compute_admission import restart_words

        with suppress(BridgeError, OSError, ValueError):
            exc = restart_words(manager, resolve_handle(manager, host), exc)
        from .compute_disturbance import login

        with suppress(BridgeError, OSError, ValueError):
            if incident := login(manager, resolve_handle(manager, host), exc):
                sys.stderr.write(f"dot_bridge compute {verb}: service_unreachable: {incident['detail']}\n")
                return RETRY
        sys.stderr.write(failure_line(verb, exc, manager.home, host) + "\n")
        return failure(exc)[2]


def run_proxy(manager, host, route="auto", **options):
    import psutil
    import sys

    # Stock scp starts ssh, which runs this ProxyCommand. Its stdout carries the SSH protocol.
    with suppress(psutil.Error, OSError):
        if any(p.name().lower() in ("scp", "scp.exe") for p in psutil.Process().parents()):
            print("For verified copies, see dot_bridge compute copy --help.", file=sys.stderr)
    return helper("proxy", manager, host, lambda: proxy(manager, host, route, **options))


def run_known_host(manager, host):
    import sys

    def body():
        sys.stdout.write(known_host(manager, host) + "\n")
        return 0

    return helper("known-host", manager, host, body)


def open_portal(connect_once, deadline):
    """Repeat the handshake through a short failure. The client's first byte is read only after it succeeds."""
    import sys

    from .compute_errors import Outcome, classify_failure, reason_of

    started, delay, told = time.monotonic(), 1, False
    deadline = min(deadline, started + PORTAL_RETRY_SECONDS)
    while True:
        try:
            return connect_once()
        except Exception as exc:
            if classify_failure(exc, scope="portal") != Outcome.TRANSIENT or time.monotonic() + delay >= deadline:
                raise
            if not told and time.monotonic() - started >= 10:
                told = True
                status, why = http_status(exc), reason_of(exc)
                reason = f"HTTP {status}" if status else why or type(exc.__cause__ or exc).__name__
                what = "the platform's tunnel" if why == "platform_unreachable" else "the owner portal"
                print(f"dot_bridge compute proxy: waiting for {what} ({reason}).", file=sys.stderr)
        time.sleep(delay)
        delay = min(8, delay * 2)


JUST_PROVEN_S = 15


def dial(manager, worker, row, connect, deadline, caller_ticket, *, host_plane=False):
    """Open the portal. If that fails, a login on a proof of the last minutes asks what became of the machine, and
    the relay of a guest starts again. A failed dial is never a proof that the lease works."""
    from .compute_admission import LeaseRowChanged, proof_age, prove, standing_proof, standing_host_proof, ticket_entry
    from .compute_errors import Outcome, classify_failure
    from .upstream import request_deadline

    member = row["compute"]
    entry = ticket_entry(member, caller_ticket)
    if entry and entry["kind"] != "session":
        return open_portal(connect, deadline)
    if host_plane:
        if not standing_host_proof(member):
            return open_portal(connect, deadline)
        standing, age = True, time.time() - member["host_proof"]["wall"]
    else:
        standing, age = standing_proof(member, worker), proof_age(member)
    try:
        return connect()
    except Exception as exc:
        no_machine = not host_plane and "guest_options" in member and http_status(exc) in (502, 503, 504)
        final = classify_failure(exc, scope="portal") != Outcome.TRANSIENT
        # The machine can have stopped right after the last proof, so a refusal always asks for a new one.
        asks = standing and (final or age > JUST_PROVEN_S)
        if final and not asks:
            raise
    with request_deadline(deadline):
        if asks:
            try:
                if host_plane:
                    from .compute_admission import AdmissionEvidence, authority_check, enough_time, host_observation
                    from .compute_admission import live_proof, replaced_error
                    from .compute_draft import state

                    with authority_check(manager, worker, row, locked=False):
                        _, grant = live_proof(manager, worker, row, container=True)
                    with state(manager, worker):
                        current = host_observation(manager, worker, row)
                        if current["compute"].get("replaced"):
                            raise replaced_error(current["compute"])
                        evidence = AdmissionEvidence.partial(current["compute"], grant)
                        grant = evidence.apply(manager, worker, current)
                    enough_time(current, grant)
                else:
                    prove(manager, worker, row, renews=False)
            except LeaseRowChanged:
                if host_plane:
                    raise
                pass  # Another login repaired it meanwhile, or the next dial says what it is.
            except Exception as exc:
                exc.from_the_proof = True  # So it is about the machine and not about the portal.
                raise
        if no_machine:
            reopen_portal(manager, worker)
    return open_portal(connect, deadline)


REOPEN_WAIT_S = 20


def reopen_portal(manager, worker):
    """The portal has no way to the guest: its router or the relay ended. Start the relay for the router that serves
    now, which is what the timer does at its next visit. If it cannot be done here, the timer has the order."""
    from . import compute_guest
    from .compute_admission import FAILURES
    from .compute_draft import operation, state

    try:
        with state(manager, worker):
            row = manager.record(worker)
            local(manager, worker, row)
            row["compute"]["relay_due"] = True
            manager._store(worker, row)
        with operation(manager, worker, REOPEN_WAIT_S, "opening the portal again"):
            row = manager.record(worker)
            local(manager, worker, row)
            member = row["compute"]
            if not member.get("relay_due") or member.get("admission") != "admitted" or member.get("replaced"):
                return  # Another login has done it, or an admission does it.
            observed, listener = compute_guest.seen(manager, worker, row), member["ssh"]
            if compute_guest.router_only(listener, observed):
                compute_guest.follow(member, observed)
            elif any(observed.get(k) != listener.get(k) for k in ("pid", "birth", "port")):
                return  # The guest itself started again. The timer admits it.
            start_portal(manager, worker, row)
    except FAILURES:
        return


SETUP_NOTICE_SECONDS = 10


@contextmanager
def setup_notice(stage):
    import sys
    import threading

    notice = threading.Timer(
        SETUP_NOTICE_SECONDS,
        lambda: print(f"dot_bridge compute proxy: waiting for {stage}.", file=sys.stderr, flush=True),
    )
    notice.daemon = True
    notice.start()
    try:
        yield
    finally:
        notice.cancel()
        notice.join()


def proxy(manager, host, route="auto", *, host_plane=False, replacement_copy=None):
    """Body of `compute proxy HOST`: bridge this process's stdio to the lease's SSH server.

    `auto` starts with the portal, and the platform route goes on beside it if the portal is slow or fails."""
    from contextlib import nullcontext

    from . import compute_switch
    from .compute_admission import authorize, login_row, requested_wait, serves
    from .compute_writers import activity
    from .registry import process as bridge_env
    from .upstream import request_deadline

    deadline = time.monotonic() + SETUP_SECONDS
    if not bridge_env.get(TICKET_ENV):
        compute_switch.refuse(manager.home)
    purpose = "host-proxy" if host_plane else "proxy"
    with setup_notice("lease authorization"):
        try:
            with request_deadline(deadline):
                worker, row = authorize(manager, host, purpose=purpose)
        except BridgeError as exc:
            remaining = exc.details.get("guest_wait_s") if exc.code == "lease_restarted" else None
            if not remaining:
                raise
            # A confirmed guest restart can take longer than ordinary proxy setup.
            with request_deadline(time.monotonic() + remaining + SETUP_SECONDS):
                worker, row = authorize(manager, host, purpose=purpose)
            deadline = time.monotonic() + SETUP_SECONDS
        member, caller_ticket = row["compute"], bridge_env.get(TICKET_ENV)
        named = not host_plane and not caller_ticket and not serves(member, route)
        if named and (remaining := requested_wait(member)):
            # A command let logins in over the portal again. This one names a route that the checks have not reached.
            with request_deadline(time.monotonic() + remaining + SETUP_SECONDS):
                login_row(manager, worker, route)
                worker, row = authorize(manager, host, purpose=purpose)
            deadline = time.monotonic() + SETUP_SECONDS
    with request_deadline(deadline):
        if replacement_copy and worker == replacement_copy[0]:
            # The replacement's own copy uses stock SSH. Keep all admission and writer checks.
            member = row["compute"]
            if not (
                member.get("fleet") == member.get("replacement_id") == replacement_copy[1]
                and not member.get("fleet_ending")
            ):
                raise BridgeError(
                    "The copy destination is no longer reserved. See both leases in dot_bridge compute list.",
                    code="conflict",
                )
        elif not bridge_env.get(TICKET_ENV) and row["compute"].get("fleet"):  # ssh or scp of the user, by its name.
            from .compute_fleet_mark import take

            take(manager, [worker])
            row = manager.record(worker)

    with activity(manager, worker, "SSH-container" if host_plane else "SSH") if not caller_ticket else nullcontext():
        return _authorized_proxy(manager, worker, row, route, host_plane, deadline, caller_ticket)


def _authorized_proxy(manager, worker, row, route, host_plane, deadline, caller_ticket):
    from contextlib import nullcontext

    from . import compute_switch
    from .compute_admission import early_route, not_admitted, ticket_entry
    from .compute_lifecycle import warn_during_command
    from .upstream import request_deadline

    warnings = nullcontext()
    if not caller_ticket and "ttl_seconds" in row["compute"]:
        warnings = warn_during_command(manager, worker)
    require(not host_plane or route in ("auto", "portal"), "No container route.")
    early = None if host_plane else early_route(row["compute"])
    if route == "rendezvous":
        require(not early, "Checks are still running. Use the certified route.")
        from . import compute_rendezvous

        try:
            with setup_notice("rendezvous setup"), request_deadline(deadline):
                record = compute_rendezvous.prepare(manager, worker, row)
        except compute_rendezvous.WorkerUnavailable:
            import sys

            print("Rendezvous unavailable during setup. Opening the owner portal.", file=sys.stderr)
            return proxy(manager, worker)
        with warnings:
            return compute_rendezvous.serve(record, manager.home, worker)
    require(route in ("auto", "portal", compute_platform.ROUTE), "Unknown proxy transport.")
    # A pass that certifies one route, or copies over it, never gets another one.
    scoped = (ticket_entry(row["compute"], caller_ticket) or {}).get("kind") not in (None, "session")
    if host_plane or scoped and route != compute_platform.ROUTE:
        route = "portal"
    if not scoped:
        compute_switch.refuse(manager.home)
        if early:
            require(route in ("auto", early), "Checks are still running. Use the certified route.")
            route = early
    info = row["compute"].get("ssh") or {}
    if route == "auto" and not info.get("origin") and compute_platform.certified_alone(row["compute"]):
        route = compute_platform.ROUTE  # The service listed no portal for this machine.

    def over_portal(check=lambda: None, stumbled=lambda exc: None):
        if not isinstance(info.get("origin"), str):
            raise not_admitted(manager, worker, row["compute"], "Lease portal is not started.")
        require(not host_plane or row["compute"].get("host_ssh"), "Container plane has no certified listener.")
        with compute_keys.directory(manager.home, worker) as directory:
            token = portal_token(directory)
        options = {"kept": KeptSession(manager.home, worker), **({"host_plane": True} if host_plane else {})}

        def connect():
            check()
            try:
                return compute_transport.portal_socket(manager.asb, info["origin"], token, **options)
            except Exception as exc:
                stumbled(exc)
                raise

        if host_plane:
            return dial(manager, worker, row, connect, deadline, caller_ticket, host_plane=True)
        return dial(manager, worker, row, connect, deadline, caller_ticket)

    around = manager, worker, row, deadline
    try:
        with nullcontext() if early else setup_notice("the SSH connection to open"):
            if route == "auto":
                ws = compute_platform.race(*around, over_portal)
            elif route == compute_platform.ROUTE:
                connect = functools.partial(compute_platform.dialed, *around)
                ws = dial(manager, worker, row, connect, deadline, caller_ticket)
            else:
                told = False

                def capacity(exc):
                    nonlocal told
                    if not early and http_status(exc) == 429 and not told:
                        import sys

                        print(
                            "dot_bridge compute proxy: portal_busy: All 32 connections are in use. Close one or wait.",
                            file=sys.stderr,
                            flush=True,
                        )
                        told = True

                ws = over_portal(stumbled=capacity)
    except Exception as exc:
        from .compute_admission import AdmissionEvidence, LeaseRowChanged
        from .compute_errors import Outcome, classify_failure

        # The proof after a failed dial has recorded its own refusal.
        recorded = getattr(exc, "admission_recorded_for", None) == worker
        if classify_failure(exc, scope="portal") == Outcome.REFUSED and not recorded:
            # A refusal that a certifying pass caused itself ends that pass.
            entry = ticket_entry(row["compute"], caller_ticket)
            evidence = AdmissionEvidence.failed(row["compute"], exc)
            if entry and entry["kind"] in ("certify", "host", "export"):
                evidence.commit_certification_refusal(manager, worker, row)
            else:
                with suppress(LeaseRowChanged):  # Somebody else saw something newer. This refusal still says why.
                    evidence.commit_read(manager, worker, row)
        raise
    with warnings, nullcontext() if scoped else compute_switch.Watch(manager.home, ws) as watch:
        lost = compute_transport.pump(ws, *compute_transport.stdio())
    lost = getattr(watch, "lost", None) or lost
    if not lost:
        return 0
    import sys

    from .compute_maintenance import look_soon

    look_soon(manager.home, worker)

    print(f"dot_bridge compute proxy: connection_lost: {lost}. Try again.", file=sys.stderr)
    return RETRY


def known_host(manager, host):
    """Body of `compute known-host HOST` (KnownHostsCommand): the pinned lease key, or nothing."""
    from .compute_admission import authorize

    return pinned_line(manager, host, *authorize(manager, host, purpose="known-host"))


def pinned_line(manager, host, worker, row):
    with compute_keys.directory(manager.home, worker) as directory:
        pinned = compute_keys.read_pins(directory).get(worker)
    require(pinned and pinned == row["compute"]["ssh"]["host_key"], "Local SSH pin differs from lease.")
    return f"{host} {pinned}"


def names_file(home):
    return home.resolve() / ".dot_bridge" / "compute-ssh" / "names.conf"


def include_line(path):
    """The Include of one absolute file. Git's own ssh on Windows takes C:/x for a relative path, but knows /c/x.

    OpenSSH 10.0 replaces %h there, 9.5 does not. The wildcard ? means a % in both."""
    # Include takes a glob. Match a literal opening bracket even when a neighboring profile fits the class.
    names = [path.as_posix().replace("[", "[[]").replace("%", "?")]
    if drive := re.fullmatch(r"([A-Za-z]):(/.*)", names[0]):
        names.append(f"/{drive[1].lower()}{drive[2]}")
    return "Include " + " ".join(f'"{name}"' for name in names)


def ssh_names(home, rows):
    """The part of the ssh_config that changes with the leases: which key belongs to which name."""
    keys = (home.resolve() / ".dot_bridge" / "compute-ssh").as_posix().replace("%", "%%")
    lines = ["# Written by dot_bridge. Every named lease of this profile."]
    for name, worker in sorted(guest_aliases(rows).items()):
        lines.extend([f"Host {name}{SUFFIX}", f'    IdentityFile "{keys}/{worker}{SUFFIX}/client"'])
    return "\n".join([*lines, ""])


NAMES_WAIT_S = 30


def write_ssh_names(home, read):
    """Bring the names that `compute ssh-config` includes up to date, so that its output never has to be made again.

    `read` gives the records. It runs under the lock: of several starts at once, the last one to write has then read what
    the others stored. With records from before the lock it took their names out again."""
    from .fileio import _ensure_private_dir, atomic_write_bytes

    path = names_file(home)
    if not path.exists():
        rows = read()
        if not guest_aliases(rows):
            return rows  # Nobody has a name, so nothing is made for it.
    _ensure_private_dir(path.parent.parent)
    _ensure_private_dir(path.parent)
    with FileLock(str(path) + ".lock", timeout=NAMES_WAIT_S):
        rows = read()
        data = ssh_names(home, rows).encode()
        try:
            before = path.read_bytes()
        except FileNotFoundError:
            before = None
        if data != before and (before is not None or guest_aliases(rows)):
            atomic_write_bytes(path, data, require_private=True)
    return rows


def check_config_route(home, route, host=None):
    if route == "tailnet":
        raise ValidationError(
            f"SSH configuration uses a proxy. Connect directly with dot_bridge compute ssh {host or 'LEASE'} --route tailnet.",
            details={
                "argument": "--route",
                "next_argv": [*installed_argv(home), "compute", "ssh", host or "LEASE", "--route", "tailnet"],
            },
        )


def ssh_config(home, route="auto", *, host=None, worker=None, replacement_copy=None, bind=False):
    """An Include-able stanza: stock ssh, scp and rsync reach a lease as HANDLE.dbr or NAME.dbr with the pinned key."""
    from .compute_rendezvous import selected

    check_config_route(home, route, host)
    target = handle_of(worker) + SUFFIX if bind else "%n"
    base = installed_argv(home)
    proxy = [*base, "compute", "proxy"]
    if replacement_copy:
        proxy.extend(["--replacement-copy", *replacement_copy])
    if route in ("portal", compute_platform.ROUTE) or selected(home, route) == "rendezvous":
        proxy.extend(["--route", selected(home, route)])
    keys = (home.resolve() / ".dot_bridge" / "compute-ssh").as_posix().replace("%", "%%")
    identities = (
        [f'    IdentityFile "{keys}/{worker}{SUFFIX}/client"']
        if host
        else ["    " + include_line(names_file(home)), f"Host env-*{SUFFIX}", f'    IdentityFile "{keys}/%n/client"']
    )
    return "\n".join(
        [
            f"Host {host or '*'}{SUFFIX}",
            *([f"    HostName {target}"] if bind else []),
            "    User agent",
            # A lease has one key of this kind. Without the choice OpenSSH starts KnownHostsCommand twice.
            "    HostKeyAlgorithms ssh-ed25519",
            "    IdentitiesOnly yes",
            "    IdentityAgent none",
            "    PreferredAuthentications publickey",
            "    PasswordAuthentication no",
            "    KbdInteractiveAuthentication no",
            "    BatchMode yes",
            "    StrictHostKeyChecking yes",
            "    UpdateHostKeys no",
            "    UserKnownHostsFile none",
            "    GlobalKnownHostsFile none",
            "    CheckHostIP no",
            "    KnownHostsCommand " + known_hosts_command([*base, "compute", "known-host"]) + " " + target,
            "    ProxyCommand " + proxy_command(proxy) + " " + target,
            # Forwardings are the user's choice, on the command line or in the user's own Host blocks.
            "    # Forward ports as usual: ssh -L 8080:127.0.0.1:80 NAME" + SUFFIX + ", also -R, -D and -W.",
            "    ControlMaster no",
            # A user ControlPath with a live master would otherwise skip this connection's proof.
            "    ControlPath none",
            # The names of the leases, kept up to date by the bridge. A missing file is no error for ssh.
            *identities,
            "",
        ]
    )


def forwarding(args):
    """The user's -L, -R and -D requests as OpenSSH arguments. OpenSSH itself checks their form."""
    out = []
    for flag, name in (("-L", "local_forward"), ("-R", "remote_forward"), ("-D", "dynamic_forward")):
        for spec in getattr(args, name, None) or ():
            if not re.fullmatch(r"[\w.:/*\[\]-]+", spec) or spec.startswith("-"):
                example = "1080" if flag == "-D" else "8080:localhost:80"
                raise BridgeError(f"Invalid {flag} value. For example, use {flag} {example}.", code="invalid_input")
            out.extend([flag, spec])
    if getattr(args, "no_command", False):
        out.append("-N")
    return out


def after_mark(output, mark):
    """What the command printed, without what a login file of the user (.bashrc) printed before it."""
    line = mark + "\n"
    _, found, rest = output.partition(line.encode() if isinstance(output, bytes) else line) if output else ("", "", "")
    return rest if found else output


def ssh(manager, worker, row, route, command, *, tty=False, identity=None, host_plane=False, forwards=(), **kwargs):
    """Run one fresh OpenSSH process. Caller verifies admission and handles a failed preflight separately."""
    extra = {**({"host_plane": True} if host_plane else {}), **({"forwards": forwards} if forwards else {})}
    argv, env = ssh_invocation(manager, worker, row, route, command, tty=tty, identity=identity, **extra)
    if kwargs.get("capture_output"):
        env = compute_keys.own_pipes(env)
    if env is not None:
        kwargs["env"] = env
    if kwargs.get("capture_output") and "stdin" not in kwargs and kwargs.get("input") is None:
        # A captured call is a noninteractive probe: it must never read the caller's stdin (a stdio MCP server's
        # input, or a terminal). Interactive `compute ssh` and `attach` capture nothing and keep their stdin.
        kwargs.pop("input", None)
        kwargs["stdin"] = subprocess.DEVNULL
    if not kwargs.get("capture_output") or not command or tty:
        return ssh_family.run(argv, **kwargs)
    mark = secrets.token_hex(16)
    argv[-1] = f"echo {mark}; {argv[-1]}"
    result = ssh_family.run(argv, **kwargs)
    result.stdout = after_mark(result.stdout, mark)
    return result


def ssh_invocation(manager, worker, row, route, command, *, tty=False, identity=None, host_plane=False, forwards=()):
    """The OpenSSH argv and environment (None: inherit) for one compute session."""
    unlisted = ("auto", "rendezvous", compute_platform.ROUTE)
    require(route in unlisted or route in compute_transport.ROUTES, "Unverified compute SSH route.")
    enrolled = route == "tailnet" and row["compute"].get("guest_node", {}).get("node_sha")
    if route not in unlisted and route not in compute_transport.ENABLED and not enrolled:
        raise BridgeError(
            "This compute route is not available in this release.",
            code="route_not_enabled",
            details={"reason": "route_not_enabled", "route": route},
        )
    info = row["compute"]["host_ssh" if host_plane else "ssh"]
    alias = worker + ("-host" if host_plane else "")
    with compute_keys.directory(manager.home, worker) as directory:
        known = compute_keys.read_pins(directory)
        require(known.get(alias) == info["host_key"], "Local SSH pin differs from lease.")
        client = directory.path / "client"
    host = worker + SUFFIX
    base = dot_bridge_argv(manager.home)
    proxy = [*base, "compute", "proxy"]
    if route != "auto":  # A named route is that one. `auto` uses the portal and the platform route.
        proxy.extend(["--route", route])
    if host_plane:
        require(route == "portal", "Container sessions require the owner portal.")
        proxy = [*base, "compute", "proxy", "--ssh-target", "container"]
    path = (client.parent / "known_hosts").as_posix()
    require('"' not in path, "Cannot quote the local SSH pin file.")
    options = [
        "ProxyCommand=" + proxy_command([*proxy, host]),
        # The pin of this lease, compared with its record above. No other known_hosts file is read, and none written.
        f'UserKnownHostsFile="{path.replace("%", "%%")}"',
        "HostKeyAlias=" + alias,
        "GlobalKnownHostsFile=none",
        "StrictHostKeyChecking=yes",
        "CheckHostIP=no",
        "IdentityAgent=none",
        "IdentitiesOnly=yes",
        "PreferredAuthentications=publickey",
        "BatchMode=yes",
        "PasswordAuthentication=no",
        "KbdInteractiveAuthentication=no",
        f"ConnectTimeout={CONNECT_SECONDS.get(route, 30)}",
        # A guest can stand still for minutes while its disk is busy, and then goes on. The ProxyCommand finds a dead
        # network much earlier (compute_socket), so this only bounds a machine that answers nothing for 13 minutes.
        "ServerAliveInterval=20",
        "ServerAliveCountMax=40",
        # Only what the user asked for on this command line is forwarded, and a forwarding that fails is an error.
        "ExitOnForwardFailure=yes" if forwards else "ClearAllForwardings=yes",
        "ControlMaster=no",
        "ControlPath=none",
        "UpdateHostKeys=no",
        "LogLevel=ERROR",
    ]
    if enrolled:
        from .compute_guest_tailnet import SSH_PORT, ssh_target

        host = ssh_target(manager, row["compute"])
        options[0] = f"Port={SSH_PORT}"
    argv = [compute_keys.binary("ssh"), "-F", "none", "-tt" if tty else "-T"]
    for option in options:
        argv.extend(["-o", option])
    argv.extend(["-i", str(identity or client), *forwards, "agent@" + host])
    if command:
        # The proxy settings arrive as sshd SetEnv data. Nothing is sourced before the command.
        argv.append(shlex.join(command))
    token = _TICKET.get()
    if token is None:
        return argv, None
    from .registry import process as bridge_env

    # The ticket reaches only this OpenSSH process and its ProxyCommand and KnownHostsCommand children.
    return argv, {**bridge_env.copy(), TICKET_ENV: token}


UPLOAD_PROGRAM = 'umask 077; set -C; cat > "$1" && sha256sum "$1"'
CLEANUP_PROGRAM = 'rm -f -- "$HOME/$1"'


def transfer_probe(manager, worker, row, route):
    """Upload through a fresh SSH process, then download through another."""
    import hashlib

    payload = secrets.token_bytes(256 * 1024)
    # In the lease's own directory (relative to the login's home), never in /tmp or platform state.
    path = f"{LEASE_DIR}/{worker}/probe-{secrets.token_hex(16)}"
    require_no_platform_state(path)
    primary = None
    try:
        with compute_transport.route_phase(route, "upload") as observation:
            put = ssh(
                manager,
                worker,
                row,
                route,
                ["sh", "-c", UPLOAD_PROGRAM, "_", path],
                input=payload,
                capture_output=True,
                timeout=90,
            )
            observation["returncode"] = put.returncode
            require(
                put.returncode == 0 and put.stdout.split()[:1] == [hashlib.sha256(payload).hexdigest().encode()],
                "SSH upload verification failed.",
            )
        with compute_transport.route_phase(route, "download") as observation:
            get = ssh(manager, worker, row, route, ["cat", path], capture_output=True, timeout=90)
            observation["returncode"] = get.returncode
            require(get.returncode == 0 and get.stdout == payload, "SSH download verification failed.")
    except Exception as exc:
        primary = exc
        raise
    finally:
        try:
            from .compute_admission import authority_check

            with compute_transport.route_phase(route, "cleanup"), authority_check(manager, worker, row):
                cleanup_argv = ["sh", "-c", CLEANUP_PROGRAM, "_", path]
                if "guest_options" in row.get("compute", {}):
                    from .compute_guest import direct

                    require(direct(manager, row, cleanup_argv).get("exit_code") == 0, "Guest probe cleanup failed.")
                else:
                    shell(manager, row, cleanup_argv)
        except Exception as cleanup:
            if primary is None:
                raise
            primary.route_failure["cleanup"] = cleanup.route_failure
