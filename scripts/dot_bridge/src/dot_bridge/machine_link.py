# SPDX-License-Identifier: 0BSD
"""The SSH command line to a machine, and the one border for everything that comes back from it.

A worker has all rights of the machine's user, so whatever a machine says can be written by a worker. No machine may
harm this PC or another machine: nothing passes this module unless its type, its size and its range are known. Every
answer is built anew from checked fields. The HTTP requests of a machine have their own strict parser in
machine_supervisor.

Keep the imports small: every session loads this module.
"""

import contextlib
import functools
import hashlib
import json
import math
import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from .windows_console import BACKGROUND
from . import ssh_family
from .fileio import read_shared

# exec() on the machine: python3 reads the program and its request from standard input. No quoting, nothing in `ps`.
BOOT = "python3 -I -c 'import sys;b=sys.stdin.buffer;SOURCE=b.read(int(b.readline()));exec(SOURCE)'"
MARK = b"DOT-BRIDGE-MACHINE "
CONNECT_S = 150
# One reply holds at most 1.25 MiB of a worker's text, and control characters grow sixfold as JSON.
LINE_LIMIT = 12 << 20
ANSWER_CAP = 1 << 20


_HEX = re.compile("[0-9a-f]{32}")
_STATES = ("queued", "running", "finished", "stopped", "timed_out", "interrupted", "dropped")
_CODES = (
    "machine_busy",
    "name_in_use",
    "unknown_id",
    "machine_not_ready",
    "machine_client_missing",
    "machine_tunnel_down",
    "not_submitted",
    "validation_error",
    "worker_closing",
    "worker_lost",
)
_USAGE = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
)


def program():
    return Path(__file__).with_name("machine_agent.py").read_bytes().replace(b"\r\n", b"\n")


def tools():
    """What `machine check` and every start keep on a machine, so that a worker there can lead workers elsewhere."""
    found = {
        name: Path(__file__).with_name(name).read_bytes()
        for name in ("machine_crew.py", "machine_rules.py", "ssh_family.py", "ssh_guard.py", "ssh_keeper.py")
    }
    return {name: text.replace(b"\r\n", b"\n").decode("utf8") for name, text in found.items()}


def program_id():
    """The standing connection serves only callers that would send the same program."""
    return hashlib.sha256(program()).hexdigest()[:16]


def message(request):
    """The bytes for BOOT: the program and one request line."""
    text = program()
    return b"%d\n" % len(text) + text + json.dumps(request).encode() + b"\n"


@functools.cache
def _computer():
    """A name of this computer that a copy of files does not take along. The host name is the last resort."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        if os.name == "nt":
            import winreg

            path, rights = r"SOFTWARE\Microsoft\Cryptography", winreg.KEY_READ | winreg.KEY_WOW64_64KEY
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0, rights) as key:
                found = str(winreg.QueryValueEx(key, "MachineGuid")[0])
        elif sys.platform == "darwin":
            argv = ["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"]
            said = subprocess.run(argv, capture_output=True, text=True, timeout=10).stdout
            found = "".join(re.findall('"IOPlatformUUID" = "([^"]+)"', said))
        else:
            # A fresh image can hold the word "uninitialized", which is the same everywhere.
            found = "".join(re.findall("^[0-9a-f]{32}$", Path("/etc/machine-id").read_text(errors="replace"), re.M))
        if found:
            return found
    return socket.gethostname()


def owner_mark(home):
    """This profile folder on this computer. Every registration carries it.

    Somebody can copy a profile, and then two PCs hold the same folder and token of a machine. Without this mark both
    would open a tunnel into that folder, and the requests of one would reach the gateway of the other.
    """
    place = os.path.normcase(os.path.realpath(home))
    return hashlib.sha256(f"{_computer()}\n{place}".encode()).hexdigest()[:16]


def ours(rows, home):
    """The registrations that this PC made for this profile."""
    mark = owner_mark(home) if rows else None  # Most profiles have no machine and need no look at the computer.
    return {name: row for name, row in rows.items() if row.get("owner") == mark}


def _base(row):
    return [row["ssh"], *(["-F", row["ssh_config"]] if row.get("ssh_config") else [])]


def ssh_diagnostic(stderr):
    """Only a recognized reason from the SSH program belongs in a log or receipt."""
    text = stderr.lower()
    for reason in (
        "permission denied",
        "host key verification failed",
        "could not resolve hostname",
        "connection refused",
        "connection timed out",
        "no route to host",
        "remote port forwarding failed",
    ):
        if reason.encode() in text:
            return reason
    return ""


def ssh_argv(row, remote, *options):
    """A connection of our own: no shared master, no prompt, our command, and nothing of this PC lent to the machine."""
    argv = [*_base(row), "-T"]
    fixed = (
        "BatchMode=yes",
        "ControlMaster=no",
        "ControlPath=none",
        "ServerAliveInterval=5",
        "ServerAliveCountMax=6",
        "RemoteCommand=none",
        "PermitLocalCommand=no",
        "ForwardAgent=no",
        "ForwardX11=no",
        "Tunnel=no",
        f"ConnectTimeout={CONNECT_S - 30}",
    )
    for option in fixed:
        argv += ["-o", option]
    return [*argv, *options, row["host"], remote]


def config_argv(row):
    return [*_base(row), "-G", "-o", "ClearAllForwardings=no", row["host"]]


def config_conflicts(row):
    """Lines of the user's SSH config that the command line cannot switch off for this host.

    A forward in that file would open with the standing connection too. It can stop it, and a remote one would give
    every worker on the machine a way to a port of this PC.
    """
    from .compute_keys import own_pipes

    try:
        argv = config_argv(row)
        pipes = dict(capture_output=True, stdin=subprocess.DEVNULL, env=own_pipes())
        done = ssh_family.run(argv, timeout=20, **pipes, **BACKGROUND)
    except (OSError, subprocess.SubprocessError):
        return []
    return conflicts(done.stdout)


def conflicts(output):
    found = []
    for line in output.decode("utf8", "replace").splitlines():
        key, _, value = line.strip().lower().partition(" ")
        if key in ("localforward", "remoteforward", "dynamicforward") or (key, value) in (
            ("sessiontype", "none"),
            ("sessiontype", "subsystem"),
            ("stdinnull", "yes"),
            ("forkafterauthentication", "yes"),
        ):
            found.append(line.strip()[:200])
    return found


def read_json(path):
    try:
        data = json.loads(read_shared(path))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def foreground_token(row):
    """Only a raw file bearer matching the serving principal can leave this PC's relay."""
    try:
        with Path(row["token_file"]).open(encoding="utf-8-sig") as stream:
            text = stream.read(65537)
        tokens = [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
        if len(text) <= 65536 and len(tokens) == 1 and re.fullmatch(r"[!-~]+", tokens[0]):
            if hashlib.sha256(tokens[0].encode()).hexdigest() == row["token_sha256"]:
                return tokens[0]
    except (KeyError, ValueError, OSError):
        pass
    return None


def pool_home(home):
    """A home that only holds a pool. It has no sign-in, so a gateway of its own would refuse every worker."""
    return (home / ".dot_bridge" / "dot-pools.json").is_file() and not (home / "auth.json").is_file()


# The last answers of _listens: record path -> (what was asked, answer, earliest recheck, expires). The full look reads the
# tables of the whole PC, and every connection of every worker asks.
_answers = {}
_asking = threading.Lock()
# The supervisor looks again after a second. This is shorter, so a gateway that just starts is found as fast.
RECHECK_S = 0.5


def foreground_gateway(root):
    for path in sorted(root.glob("serve-*.json")):
        try:
            # Before the reading: a file that changes in between then differs at the next look.
            files = [_stamp(path)]
            row = read_json(path)
            if (
                not isinstance(row.get("token_file"), str)
                or row.get("mode") not in ("worker", "room")
                or not isinstance(row.get("settings"), dict)
                or "instance" not in row
                or type(row.get("port")) is not int
                or not 1 <= row["port"] <= 65535
            ):
                continue
            files.append(_stamp(row["token_file"]))
        except (OSError, TypeError, ValueError):
            continue
        if foreground_token(row) and _still_listens(path, row, files):
            return row
    return None


def forget_gateway(root):
    """Coalesce simultaneous refusals but always recheck once the initial interval ends."""
    with _asking:
        for path, (asked, answer, recheck, expires) in list(_answers.items()):
            if path.parent == root and not expires:
                _answers[path] = asked, answer, recheck, True


def _stamp(path):
    info = os.stat(path)
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


def _born(pid):
    """When this process started, or None if it has ended. Cheap: it reads no table."""
    import psutil

    if type(pid) is not int:
        return None
    try:
        proc = psutil.Process(pid)
        # An open handle keeps the data of an ended process on Windows, and a missing wait does it elsewhere.
        if not psutil.pid_exists(pid) or (os.name != "nt" and proc.status() == psutil.STATUS_ZOMBIE):
            return None
        return proc.create_time()
    except (ValueError, OverflowError, OSError, psutil.Error):
        return None


def _still_listens(path, row, files):
    """The answer of _listens, asked once for the same record, token file and living process."""
    if (born := _born(row.get("pid"))) is None:
        _answers.pop(path, None)
        return False
    question = (row, files, born)

    def known():
        asked, answer, recheck, expires = _answers.get(path, (None, False, 0, True))
        return answer if asked == question and (not expires or time.monotonic() < recheck) else None

    if (answer := known()) is None:
        with _asking:  # Many workers ask at the same time. One looks, and the others take its answer.
            if (answer := known()) is None:
                answer = _listens(row)
                _answers[path] = question, answer, time.monotonic() + RECHECK_S, not answer
    return answer


def _above(pid, parents):
    """The two processes above this one. A parent is older than its child, else its number has a new owner."""
    import psutil

    child, found, born = pid, set(), psutil.Process(pid).create_time()
    while len(found) < 2 and (pid := parents.get(pid)):
        if pid == child or pid in found:
            break
        try:
            older = psutil.Process(pid).create_time()
        except psutil.NoSuchProcess:
            break
        if older > born:
            break
        found.add(pid)
        born = older
    return found


def _listens(row):
    """A crashed foreground server can leave its record behind. Check the actual listener."""
    import psutil

    def on_port(connections):
        return [
            c
            for c in connections
            if c.status == psutil.CONN_LISTEN and c.laddr.port == row["port"] and c.laddr.ip == "127.0.0.1"
        ]

    try:
        server = psutil.Process(row["pid"])
        if on_port(server.net_connections(kind="tcp4")):
            return True
        if os.name != "nt":
            return False
        # After a graceful restart Windows still names the process that opened the socket. That one has ended, or it
        # finishes its last requests beside this server. Every use of the row also proves the token of the gateway.
        openers = {c.pid for c in on_port(psutil.net_connections(kind="tcp4"))}
        if not all(psutil.pid_exists(pid) for pid in openers):
            return True
        if openers:
            from .runtime_env import _windows_children

            # Both have the supervisor of the gateway above them, behind the start program of their Python environment.
            # One reading of the process table answers for all: psutil reads it again for each parent.
            parents = {pid: parent for parent, pids in _windows_children().items() for pid in pids}
            family = _above(server.pid, parents)
            return any(family & _above(pid, parents) for pid in openers)
    except (KeyError, ValueError, OSError, psutil.Error):
        pass
    return False


def outcome_path(root, name, turn):
    """The last typed refusal of a turn. The machine's name is part of it, so no machine can write for another."""
    return root / "outcomes" / f"{hashlib.sha256(name.encode()).hexdigest()[:16]}-{turn}.json"


def refused_turn_marker(note):
    """A short-lived supervisor note can be evicted before its machine client stops repeating."""
    from .refusal_markers import RefusalMarkers

    root = note.parent.parent / "refused-turns" / note.name.split("-", 1)[0]
    return RefusalMarkers(root, {}), root / hashlib.sha256(note.name.encode()).hexdigest()


# --- what a machine says -----------------------------------------------------------------------------------------


class Malformed(Exception):
    pass


def parse_line(line):
    """One line of our program as an object, or None. Depth, size and type of the JSON are the machine's choice."""
    if not line.startswith(MARK):
        return None
    try:
        data = json.loads(line[len(MARK) :])
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def words(value, cap, lines=False):
    """Short text without control characters. It can reach a terminal, a log or another path."""
    if not isinstance(value, str):
        return ""
    keep = "\n\t" if lines else ""
    text = value[:cap].encode("utf8", "replace").decode("utf8")
    return "".join(c if c.isprintable() or c in keep else " " for c in text)


def answer_text(value):
    """The answer of a worker as it is, but always valid text of a known size."""
    return value[:ANSWER_CAP].encode("utf8", "replace").decode("utf8") if isinstance(value, str) else ""


def number(value, low, high):
    return value if type(value) in (int, float) and math.isfinite(value) and low <= value <= high else None


def whole(value, low=0, high=2**53):
    return value if type(value) is int and low <= value <= high else None


def _dict(value):
    if not isinstance(value, dict):
        raise Malformed
    return value


def _list_of(value, cap):
    if not isinstance(value, list) or len(value) > cap:
        raise Malformed
    return value


def _turn(value):
    value = _dict(value)
    name, state = value.get("id"), value.get("state")
    if not isinstance(name, str) or not _HEX.fullmatch(name) or not isinstance(state, str) or state not in _STATES:
        raise Malformed
    out = dict(id=name, state=state, later=value.get("later") is True, seq=whole(value.get("seq"), 1))
    for key in ("started_at", "ended_at"):
        out[key] = number(value.get(key), 1, 4e9)
    if deadline := number(value.get("lead_deadline"), 1, 4e9):
        out["lead_deadline"] = deadline
    if value.get("lead_expired") is True:
        out["lead_expired"] = True
    out["exit_code"] = whole(value.get("exit_code"), -255, 255)
    out["terminal"] = value["terminal"] if value.get("terminal") in ("completed", "failed") else None
    out["error"] = words(value.get("error"), 2000)
    out["log_tail"] = words(value.get("log_tail"), 1500, lines=True)
    out["answer"] = answer_text(value.get("answer"))
    out["answer_bytes"] = max(len(out["answer"].encode()), whole(value.get("answer_bytes")) or 0)
    out["restarted"] = value.get("restarted") is True
    if folder := words(value.get("workdir"), 1000):
        out["workdir"] = folder
    if isinstance(value.get("usage"), dict):
        usage = {key: whole(value["usage"].get(key)) for key in _USAGE}
        out["usage"] = {key: count for key, count in usage.items() if count is not None}
    return out


def _worker(value, worker):
    value = _dict(value)
    if value.get("id") != worker:
        raise Malformed
    out = dict(
        exists=value.get("exists") is True,
        turns=[_turn(turn) for turn in _list_of(value.get("turns"), 5000)],
        last_event=words(value.get("last_event"), 8192),
        last_log=words(value.get("last_log"), 500),
    )
    if folder := words(value.get("files"), 1000):
        out["files"] = folder
    if isinstance(disk := value.get("disk"), str) and _HEX.fullmatch(disk):
        out["disk"] = disk
    if (tokens := whole(value.get("request_tokens"))) is not None:
        out["request_tokens"] = tokens
    if value.get("events") is not None:
        news = _dict(value["events"])
        offset = whole(news.get("offset"))
        if not isinstance(news.get("turn"), str) or not _HEX.fullmatch(news["turn"]) or offset is None:
            raise Malformed
        out["events"] = dict(turn=news["turn"], offset=offset, data=answer_text(news.get("data")))
    return out


def _poll(value, request):
    asked = [item["id"] for item in request["workers"]]
    rows = _list_of(value.get("workers"), len(asked))
    if len(rows) != len(asked):
        raise Malformed
    workers = [_worker(row, name) for row, name in zip(rows, asked, strict=True)]
    return dict(workers=workers, tunnel=value.get("tunnel") is True)


def _sender(value):
    """Which lead sent it. None: the PC itself."""
    if not isinstance(value, dict):
        return None
    return dict(machine=words(value.get("machine"), 64), worker=words(value.get("worker"), 64) or None)


def _list(value, request):
    """Every worker on the machine. The PC takes in those that a lead started, so each field is checked here."""
    rows = []
    for row in _list_of(value.get("workers"), 2000):
        row = _dict(row)
        if not isinstance(name := row.get("id"), str) or not _HEX.fullmatch(name):
            raise Malformed
        out = _worker(row, name)
        for turn, raw in zip(out["turns"], row["turns"], strict=True):
            turn["by"] = _sender(raw.get("by"))
        out.update(id=name, name=words(row.get("name"), 64), named=row.get("named") is True, by=_sender(row.get("by")))
        out.update({key: words(row.get(key), 100) for key in ("model", "effort")}, lead=row.get("lead") is True)
        out.update(workdir=words(row.get("workdir"), 1000), prompt=words(row.get("prompt"), 160))
        rows.append(dict(out, at=number(row.get("at"), 1, 4e9)))
    return dict(workers=rows, units=whole(value.get("units"), 0, 10**6) or 0)


def _start(value, request):
    out = dict(worker=_worker(value.get("worker"), request["worker"]), replayed=value.get("replayed") is True)
    if not any(turn["id"] == request["turn"] for turn in out["worker"]["turns"]):
        raise Malformed
    beside = [words(name, 64) for name in _list_of(value.get("beside") or [], 100)]
    return dict(out, workdir=words(value.get("workdir"), 1000) or None, beside=beside)


def _lookup(value, request):
    if type(value.get("found")) is not bool:
        raise Malformed
    worker = _worker(value.get("worker"), request["worker"])
    if value["found"] != any(turn["id"] == request["turn"] for turn in worker["turns"]):
        raise Malformed
    return dict(found=value["found"], worker=worker)


def _stop(value, request):
    if type(value.get("stopped")) is not bool:
        raise Malformed
    left = whole(value.get("processes_left"), 0, 10**6) or 0
    return dict(stopped=value["stopped"], processes_left=left)


def _prepare(value, request):
    if value.get("token_needed") is True:
        return dict(token_needed=True)
    if value.get("ready") is not True:
        raise Malformed
    return dict(ready=True, client=words(value.get("client"), 1000))


def _check(value, request):
    interval = words(value.get("client_alive_interval"), 20)
    return dict(
        dir=words(value.get("dir"), 1000),
        python=words(value.get("python"), 40),
        architecture=words(value.get("architecture"), 40),
        client=words(value.get("client"), 1000) or None,
        client_version=words(value.get("client_version"), 60) or None,
        companion=value.get("companion") is True,
        free_mb=whole(value.get("free_mb")) or 0,
        load_1m=number(value.get("load_1m"), 0, 1e6),
        memory_used_percent=number(value.get("memory_used_percent"), 0, 100),
        cpus=whole(value.get("cpus"), 1, 10**5) or 1,
        gateway=value.get("gateway") is True,
        gateway_reason=words(value.get("gateway_reason"), 60),
        client_alive_interval=interval or None,
        ends_user_processes=value.get("ends_user_processes") is True,
        clock=number(value.get("clock"), 1, 4e9),
    )


def _install(value, request):
    return dict(installed=words(value.get("installed"), 1000), version=words(value.get("version"), 60))


_ANSWERS = dict(
    poll=_poll,
    list=_list,
    start=_start,
    lookup=_lookup,
    stop=_stop,
    prepare=_prepare,
    check=_check,
    install=_install,
)


def accept(request, answer):
    """The checked form of an answer: {"result": ...} or {"error": ...}, with fields of ours only.

    `invalid_response` says that nothing is known. It must never read as "nothing ran".
    """
    try:
        if "error" not in answer:
            return dict(result=_ANSWERS[request["op"]](_dict(answer.get("result")), request))
        error = _dict(answer["error"])
        code = error.get("code")
        if not isinstance(code, str) or code not in _CODES:
            raise Malformed
        out = dict(code=code, message=words(error.get("message"), 500))
        if code == "machine_client_missing" and (path := words(error.get("unverified_client"), 1000)):
            out["unverified_client"] = path
        if isinstance(error.get("missing"), list):
            out["missing"] = [name for name in ("codex", "codex-code-mode-host") if name in error["missing"][:4]]
        if reason := words(error.get("reason"), 60):
            out["reason"] = reason
        return dict(error=out)
    except (Malformed, RecursionError):
        return dict(error=dict(code="invalid_response", message="The machine sent an answer that does not fit."))
