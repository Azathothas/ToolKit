"""Runtime lifecycle: up, ps, down, exec, sh, ssh, files, keep-alive.

Runtimes created here are written into the profile's own copy of the
official CLI's sessions.json, so `gc_profile colab -- exec -s NAME` and every
other official command work on them unchanged. Every create and release is
also written to the ledger, with the endpoint, so nothing can be forgotten.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import NAME_RE, Config, Profile, profile_dir, profile_home, sessions_path
from .errors import GcError, UsageError
from .fsutil import iso
from .output import Output, kv, table

SHAPE_ALIASES = {"standard": "standard", "std": "standard", "highmem": "highmem", "high-mem": "highmem",
                 "hm": "highmem", "high-ram": "highmem"}
UPSTREAM_SHAPE = {"standard": "STANDARD", "highmem": "HIGH_RAM"}


def add_commands(add) -> None:
    p = add("up", "assign a CPU runtime (idempotent per --name)", ("start", "new"))
    p.add_argument("name_pos", nargs="?", metavar="NAME", help="session name (same as --name)")
    p.add_argument("--name", help="session name (default: random 6 hex)")
    p.add_argument("--shape", default="standard", help="standard | highmem (default standard)")
    p.add_argument("--high-mem", action="store_true", help="same as --shape highmem")
    p.add_argument("--keepalive", type=float, nargs="?", const=20.0, metavar="MIN",
                   help="start a keep-alive supervisor (default every 20 min)")
    p.add_argument("--wait", action="store_true", help="also start the kernel and wait until it answers")

    p = add("ps", "list runtimes on the server, with local names and age", ("sessions",))
    p.add_argument("--all", action="store_true", help="every signed-in profile")

    p = add("down", "release a runtime (unassign) and stop its keep-alive", ("stop",))
    p.add_argument("target", nargs="?", help="session name or endpoint (default: the only one)")
    p.add_argument("--all", action="store_true", help="every runtime of the profile")

    p = add("exec", "run Python on a runtime's kernel (code args, -f FILE, or stdin)")
    p.add_argument("target", nargs="?", help="session name (default: the only one)")
    p.add_argument("-f", "--file")
    p.add_argument("--timeout", type=float, default=0, help="idle timeout in seconds (0: none)")
    p.add_argument("code", nargs=argparse.REMAINDER, help="code after --")

    p = add("sh", "run a shell command on a runtime through its kernel (no SSH needed)", ("shell",))
    p.add_argument("target", nargs="?")
    p.add_argument("--timeout", type=float, default=0)
    p.add_argument("cmd", nargs=argparse.REMAINDER, help="command after --")

    p = add("ssh", "official Colab SSH into a runtime (interactive, or a command after --)")
    p.add_argument("target", nargs="?")
    p.add_argument("--force", action="store_true", help="kill a stale sshd session first")
    p.add_argument("cmd", nargs=argparse.REMAINDER)

    p = add("proxy", "internal: the ProxyCommand that ssh-config writes (stdio <-> runtime SSH)")
    p.add_argument("target")

    p = add("ssh-config", "print (or --write) an OpenSSH Host block for VS Code / ssh")
    p.add_argument("target", nargs="?")
    p.add_argument("--host", help="Host alias (default gc-PROFILE-NAME)")
    p.add_argument("--write", action="store_true", help="write ~/.gc_profiles.d/ssh_config (Include it from ~/.ssh/config)")

    p = add("put", "upload a local file to a runtime")
    p.add_argument("target")
    p.add_argument("local")
    p.add_argument("remote", nargs="?")

    p = add("get", "download a file from a runtime")
    p.add_argument("target")
    p.add_argument("remote")
    p.add_argument("local", nargs="?")

    p = add("keepalive", "keep a runtime from being reclaimed while idle")
    p.add_argument("action", choices=("start", "stop", "status", "run"))
    p.add_argument("target", nargs="?")
    p.add_argument("--interval", type=float, default=20.0, help="minutes between pings (default 20)")
    p.add_argument("--mode", choices=("ping", "exec", "both"), default="both",
                   help="ping: keep-alive route; exec: tiny kernel execution; both (default)")
    p.add_argument("--max-hours", type=float, default=24.0, help="stop after this long (default 24)")

    from . import measure, tailscale

    measure.add_commands(add)
    tailscale.add_commands(add)


# ---- shared helpers -----------------------------------------------------------------------------

def _resolve_profile(args) -> Profile:
    return Config.load().resolve(getattr(args, "profile", None))


def _api(profile: Profile):
    from . import oauth
    from .colab import ColabApi

    return ColabApi(oauth.load_credentials(profile), quota_project=profile.quota_project)


def _store(profile: Profile):
    from colab_cli.state import StateStore

    path = sessions_path(profile.name)
    path.parent.mkdir(parents=True, exist_ok=True)
    return StateStore(str(path))


def _local_sessions(profile: Profile) -> dict:
    return _store(profile).list()


def _pick(profile: Profile, target: str | None, *, assignments=None):
    """Resolve a name or endpoint to (name, SessionState | None, endpoint)."""
    sessions = _local_sessions(profile)
    if target is None:
        if len(sessions) == 1:
            name, state = next(iter(sessions.items()))
            return name, state, state.endpoint
        if not sessions:
            raise GcError("no_session", f"Profile '{profile.name}' has no local runtime.",
                          hint="Start one with: gc_profile up --name dev   (or name an endpoint from gc_profile ps)")
        raise UsageError(f"Several runtimes exist: {', '.join(sessions)}. Name one.")
    if target in sessions:
        return target, sessions[target], sessions[target].endpoint
    for name, state in sessions.items():
        if state.endpoint == target:
            return name, state, target
    if assignments is not None and any(a.endpoint == target for a in assignments):
        return None, None, target
    if re.match(r"^m-s-", target):
        return None, None, target
    raise GcError("session_not_found", f"No runtime named '{target}' in profile '{profile.name}'.",
                  hint="See: gc_profile ps")


def _ledger_create_at(endpoint: str) -> str | None:
    from . import ledger

    for item in reversed(ledger.entries()):
        if item.get("event") in ("runtime.create", "runtime.adopt") and item.get("endpoint") == endpoint:
            return item.get("at")
    return None


def _age(at: str | None) -> str | None:
    if not at:
        return None
    try:
        start = datetime.strptime(at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    seconds = int((datetime.now(timezone.utc) - start).total_seconds())
    return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"


def _write_session(profile: Profile, name: str, response: dict, shape: str):
    from colab_cli.state import SessionState

    proxy = response.get("runtimeProxyInfo") or {}
    expires = None
    if proxy.get("tokenExpiresInSeconds"):
        expires = datetime.now(timezone.utc) + timedelta(seconds=int(proxy["tokenExpiresInSeconds"]))
    state = SessionState(
        name=name, token=proxy.get("token", ""), url=proxy.get("url", ""), endpoint=response["endpoint"],
        token_expires_at=expires, variant="DEFAULT", accelerator=str(response.get("accelerator") or "NONE"),
        machine_shape=UPSTREAM_SHAPE[shape],
    )
    _store(profile).add(state)
    return state


# ---- up / ps / down ----------------------------------------------------------------------------

def cmd_up(args, out: Output):
    from . import ledger

    profile = _resolve_profile(args)
    shape = "highmem" if args.high_mem else SHAPE_ALIASES.get(args.shape.lower())
    if shape is None:
        raise UsageError(f"Unknown shape '{args.shape}'. Use standard or highmem.")
    name = args.name or args.name_pos or uuid.uuid4().hex[:6]
    if not NAME_RE.match(name):
        raise UsageError(f"'{name}' is not a valid session name.")
    with _api(profile) as api:
        existing = _local_sessions(profile).get(name)
        live = {a.endpoint: a for a in api.assignments()}
        if existing and existing.endpoint in live:
            item = live[existing.endpoint]
            data = {"profile": profile.name, "name": name, "changed": False, **item.public()}
            out.info(f"'{name}' is already up ({item.endpoint}, {item.shape}).")
            out.result(data, lambda d: print(kv([("name", name), ("endpoint", d["endpoint"]), ("shape", d["shape"]),
                                                 ("state", "already running")])))
            return
        if existing:
            _store(profile).remove(name)
            ledger.record("runtime.gone", profile=profile.name, name=name, endpoint=existing.endpoint,
                          key=existing.endpoint, note="found missing on server at up")
        before = _safe_meter(api)
        out.info(f"Assigning a {shape} CPU runtime for '{profile.name}' as '{name}'...")
        started = datetime.now(timezone.utc)
        try:
            response, nbh = api.assign(shape=shape)
        except GcError as error:
            ledger.record("runtime.create_failed", profile=profile.name, name=name, shape=shape,
                          reason=error.reason, status=error.details.get("status"))
            raise
        endpoint = response.get("endpoint")
        if not endpoint:
            raise GcError("assign_unexpected", "Colab's assign reply had no endpoint.",
                          details={"keys": sorted(response)})
        seconds = round((datetime.now(timezone.utc) - started).total_seconds(), 1)
        _write_session(profile, name, response, shape)
        after = _safe_meter(api)
        machine = response.get("machineShape")
        ledger.record("runtime.create", profile=profile.name, email=profile.email, name=name, endpoint=endpoint,
                      key=endpoint, shape=shape, serverShape=machine, nbh=nbh, seconds=seconds,
                      balanceBefore=(before or {}).get("currentBalance"),
                      ratePerHourAfter=(after or {}).get("consumptionRateHourly"))
    data = {"profile": profile.name, "name": name, "changed": True, "endpoint": endpoint, "shape": shape,
            "secondsToAssign": seconds, "url": (response.get("runtimeProxyInfo") or {}).get("url"),
            "ratePerHour": (after or {}).get("consumptionRateHourly"), "balance": (after or {}).get("currentBalance")}
    if args.wait:
        out.info("Starting the kernel...")
        result = _exec_capture(profile, name, "import platform, os; print(platform.node(), os.cpu_count())", 300)
        data["kernel"] = {"ok": result.exit_code == 0, "output": result.stdout.strip()[-400:]}
    if args.keepalive:
        data["keepalive"] = _keepalive_start(profile, name, interval=args.keepalive, mode="both", max_hours=24, out=out)
    out.result(data, lambda d: print(kv([("name", name), ("endpoint", endpoint), ("shape", shape),
                                         ("assigned in", f"{seconds}s"), ("rate", f"{d['ratePerHour']} CU/h"),
                                         ("next", f"gc_profile ssh {name}   |   gc_profile down {name}")])))


def _safe_meter(api) -> dict | None:
    try:
        return api.ccu_info()
    except GcError:
        return None


def _ps_rows(profile: Profile, out: Output) -> list[dict]:
    from . import keepalive, ledger

    with _api(profile) as api:
        live = api.assignments()
    sessions = _local_sessions(profile)
    by_endpoint = {s.endpoint: name for name, s in sessions.items()}
    live_endpoints = {a.endpoint for a in live}
    for name, state in sessions.items():
        if state.endpoint not in live_endpoints:
            _store(profile).remove(name)
            keepalive.stop(profile, name, quiet=True)
            if any(i.get("endpoint") == state.endpoint for i in ledger.open_items()):
                ledger.record("runtime.gone", profile=profile.name, name=name, endpoint=state.endpoint,
                              key=state.endpoint, note="reclaimed or released outside gc_profile")
            out.warn(f"'{name}' ({state.endpoint}) is gone from the server; pruned it locally.")
    rows = []
    for item in live:
        name = by_endpoint.get(item.endpoint)
        created = _ledger_create_at(item.endpoint)
        rows.append({"profile": profile.name, "name": name, **item.public(), "createdAt": created,
                     "age": _age(created), "keepalive": keepalive.status(profile, name) if name else None})
    return rows


def cmd_ps(args, out: Output):
    config = Config.load()
    from .cli import _signed_in

    targets = ([p for p in config.all_profiles() if _signed_in(p.name)] if args.all
               else [config.resolve(getattr(args, "profile", None))])
    rows, problems = [], []
    for profile in targets:
        try:
            rows.extend(_ps_rows(profile, out))
        except GcError as error:
            problems.append({"profile": profile.name, "error": error.as_dict()})

    def human(d):
        if not d["runtimes"]:
            print("No runtimes.")
        else:
            print(table([[r["profile"], r["name"] or "?", r["endpoint"], r["variant"], r["shape"], r["age"] or "-",
                          (r["keepalive"] or {}).get("state", "-")] for r in d["runtimes"]],
                        ["PROFILE", "NAME", "ENDPOINT", "KIND", "SHAPE", "AGE", "KEEPALIVE"]))
        for p in d["problems"]:
            print(f"{p['profile']}: {p['error']['message']}", file=sys.stderr)

    out.result({"runtimes": rows, "problems": problems}, human)
    return 1 if problems else 0


def cmd_down(args, out: Output):
    from . import keepalive, ledger

    profile = _resolve_profile(args)
    with _api(profile) as api:
        live = api.assignments()
        if args.all:
            sessions = _local_sessions(profile)
            by_endpoint = {s.endpoint: n for n, s in sessions.items()}
            targets = [(by_endpoint.get(a.endpoint), a.endpoint) for a in live]
        else:
            name, _state, endpoint = _pick(profile, args.target, assignments=live)
            targets = [(name, endpoint)]
        results = []
        for name, endpoint in targets:
            if name:
                keepalive.stop(profile, name, quiet=True)
            present = any(a.endpoint == endpoint for a in live)
            if present:
                out.info(f"Releasing {name or endpoint}...")
                api.unassign(endpoint)
            if name:
                _store(profile).remove(name)
            gone = not any(a.endpoint == endpoint for a in api.assignments())
            ledger.record("runtime.release" if present else "runtime.gone", profile=profile.name, name=name,
                          endpoint=endpoint, key=endpoint, verifiedGone=gone)
            results.append({"name": name, "endpoint": endpoint, "released": present, "verifiedGone": gone})
        meter = _safe_meter(api)
    data = {"profile": profile.name, "runtimes": results,
            "ratePerHour": (meter or {}).get("consumptionRateHourly"), "balance": (meter or {}).get("currentBalance")}

    def human(d):
        if not d["runtimes"]:
            print("Nothing to release.")
        for r in d["runtimes"]:
            state = "released" if r["released"] else "was already gone"
            print(f"{r['name'] or r['endpoint']}: {state}" + ("" if r["verifiedGone"] else " (still listed!)"))
        print(f"balance {d['balance']} CU, rate now {d['ratePerHour']} CU/h")

    out.result(data, human)
    return 0 if all(r["verifiedGone"] for r in results) else 1


# ---- exec / sh -----------------------------------------------------------------------------------

def _exec_capture(profile: Profile, name: str, code: str, idle_timeout: float = 600):
    """Run code on the kernel without echoing it; returns kernel.ExecResult."""
    from . import kernel

    return kernel.execute(profile, name, code, timeout=idle_timeout)


def _code_from(args) -> str:
    code = list(args.code or [])
    if code[:1] == ["--"]:
        code = code[1:]
    if args.file:
        return Path(args.file).read_text(encoding="utf-8")
    if code:
        return " ".join(code)
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise UsageError("Give code after --, a file with -f, or pipe it on stdin.")


def _shell_wrapper(command: str) -> str:
    # Run through bash so pipes, globs and env work; propagate the exit code
    # as SystemExit, which the official CLI turns into its own exit status.
    return ("import subprocess, sys\n"
            f"_r = subprocess.run(['bash', '-lc', {command!r}])\n"
            "sys.stdout.flush(); sys.stderr.flush()\n"
            "sys.exit(_r.returncode)\n")


def _run_code(args, out: Output, code: str):
    from . import kernel

    profile = _resolve_profile(args)
    name, _state, _endpoint = _pick(profile, args.target)
    if name is None:
        raise GcError("session_unnamed", "That endpoint has no local session in this profile.",
                      hint="Runtimes made by `gc_profile up` have names; see gc_profile ps.")
    if out.json:
        result = kernel.execute(profile, name, code, timeout=args.timeout)
        out.result({"profile": profile.name, "name": name, "exitCode": result.exit_code,
                    "stdout": result.stdout, "stderr": result.stderr})
        return result.exit_code
    result = kernel.execute(profile, name, code, timeout=args.timeout,
                            on_stdout=kernel.stream_to_console, on_stderr=kernel.stream_to_stderr)
    return result.exit_code


def cmd_exec(args, out: Output):
    return _run_code(args, out, _code_from(args))


def cmd_sh(args, out: Output):
    command = list(args.cmd or [])
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        raise UsageError("Give the command after --, e.g. gc_profile sh dev -- uname -a")
    text = command[0] if len(command) == 1 else shlex.join(command)
    return _run_code(args, out, _shell_wrapper(text))


# ---- ssh ------------------------------------------------------------------------------------------

def ssh_key(profile: Profile) -> Path:
    """A per-profile ed25519 key (Colab refuses RSA), made on first use."""
    key = profile_home(profile.name) / ".ssh" / "id_ed25519"
    if not key.exists():
        key.parent.mkdir(parents=True, exist_ok=True)
        keygen = shutil.which("ssh-keygen")
        if not keygen:
            raise GcError("ssh_missing", "ssh-keygen is not on PATH.",
                          hint="Install the OpenSSH client (Windows: Settings > Optional features > OpenSSH Client).",
                          exit_code=2)
        subprocess.run([keygen, "-q", "-t", "ed25519", "-N", "", "-C", f"gc_profile-{profile.name}", "-f", str(key)],
                       check=True, stdin=subprocess.DEVNULL)
    return key


def cmd_ssh(args, out: Output):
    from . import upstream

    profile = _resolve_profile(args)
    name, _state, _endpoint = _pick(profile, args.target)
    command = list(args.cmd or [])
    if command[:1] == ["--"]:
        command = command[1:]
    argv = ["ssh", "-s", name, "-i", str(ssh_key(profile))]
    if args.force:
        argv.append("--force")
    if command:
        argv += ["--", *command]
    return upstream.exec_passthrough(profile, argv)


def cmd_proxy(args, out: Output):
    """ProxyCommand target for ssh-config: bridges stdio to the runtime's SSH WebSocket."""
    from . import upstream

    profile = _resolve_profile(args)
    return upstream.exec_passthrough(profile, ["ssh", "--proxy-mode", "-s", args.target,
                                               "-i", str(ssh_key(profile))])


def _launcher_argv() -> list[str]:
    return [sys.executable.replace("\\", "/"), "-m", "gcprofile"]


def cmd_ssh_config(args, out: Output):
    from .config import data_dir

    profile = _resolve_profile(args)
    name, _state, _endpoint = _pick(profile, args.target)
    key = ssh_key(profile)
    host = args.host or f"gc-{profile.name}-{name}"
    proxy = subprocess.list2cmdline(_launcher_argv() + ["-p", profile.name, "-q", "proxy", name]) \
        if os.name == "nt" else shlex.join(_launcher_argv() + ["-p", profile.name, "-q", "proxy", name])
    known_hosts = (profile_home(profile.name) / ".ssh" / "known_hosts").as_posix()
    # Each runtime gets its own host-key alias: the first connection records
    # its key (accept-new) and later ones verify it, while a new runtime under
    # the same session name never trips "host key changed" (which would also
    # disable the port forwarding VS Code needs).
    block = "\n".join([
        f"Host {host}",
        "    HostName colab-runtime",
        "    User root",
        f"    HostKeyAlias colab-{_endpoint}",
        f"    IdentityFile {key.as_posix()}",
        "    IdentitiesOnly yes",
        f"    ProxyCommand {proxy}",
        "    StrictHostKeyChecking accept-new",
        f"    UserKnownHostsFile {known_hosts}",
        "    ServerAliveInterval 30",
        "    ControlMaster no",
        "",
    ])
    written = None
    if args.write:
        target = data_dir() / "ssh_config"
        existing = target.read_text(encoding="utf-8") if target.exists() else ""
        pattern = re.compile(rf"^Host {re.escape(host)}\n(?:    .*\n)*", re.M)
        updated = pattern.sub(block, existing) if pattern.search(existing) else existing + block
        target.write_text(updated, encoding="utf-8")
        written = str(target)
    data = {"profile": profile.name, "name": name, "host": host, "config": block, "written": written,
            "include": f"Include {str(data_dir() / 'ssh_config').replace(chr(92), '/')}"}

    def human(d):
        print(d["config"])
        if written:
            print(f"# written to {written}; add this line at the TOP of ~/.ssh/config once:\n# {d['include']}",
                  file=sys.stderr)

    out.result(data, human)


# ---- files ------------------------------------------------------------------------------------------

def cmd_put(args, out: Output):
    from . import upstream

    profile = _resolve_profile(args)
    name, _s, _e = _pick(profile, args.target)
    argv = ["upload", "-s", name, args.local] + ([args.remote] if args.remote else [])
    return upstream.exec_passthrough(profile, argv)


def cmd_get(args, out: Output):
    from . import upstream

    profile = _resolve_profile(args)
    name, _s, _e = _pick(profile, args.target)
    argv = ["download", "-s", name, args.remote] + ([args.local] if args.local else [])
    return upstream.exec_passthrough(profile, argv)


# ---- keep-alive ---------------------------------------------------------------------------------------

def _keepalive_start(profile: Profile, name: str, *, interval: float, mode: str, max_hours: float, out: Output):
    from . import keepalive

    status = keepalive.start(profile, name, interval_minutes=interval, mode=mode, max_hours=max_hours)
    out.info(f"Keep-alive for '{name}': {status['state']} (pid {status.get('pid')}, every {interval:g} min, {mode}).")
    return status


def cmd_keepalive(args, out: Output):
    from . import keepalive

    profile = _resolve_profile(args)
    if args.action == "run":  # the detached supervisor itself
        return keepalive.run(profile, args.target, interval_minutes=args.interval, mode=args.mode,
                             max_hours=args.max_hours)
    if args.action == "status" and args.target is None:
        rows = keepalive.all_status(profile)
        out.result({"profile": profile.name, "keepalives": rows},
                   lambda d: print(table([[r["name"], r["state"], r.get("pid"), r.get("lastOkAt"), r.get("pings")]
                                          for r in d["keepalives"]], ["NAME", "STATE", "PID", "LAST OK", "PINGS"])
                                   if d["keepalives"] else "No keep-alives."))
        return
    name, _s, _e = _pick(profile, args.target)
    if args.action == "start":
        status = _keepalive_start(profile, name, interval=args.interval, mode=args.mode,
                                  max_hours=args.max_hours, out=out)
    elif args.action == "stop":
        status = keepalive.stop(profile, name)
    else:
        status = keepalive.status(profile, name)
    out.result({"profile": profile.name, "name": name, **status},
               lambda d: print(kv([(k, v) for k, v in d.items() if k not in ("profile",)])))


def register():
    from .cli import HANDLERS

    HANDLERS.update({
        "up": cmd_up, "ps": cmd_ps, "down": cmd_down, "exec": cmd_exec, "sh": cmd_sh, "ssh": cmd_ssh,
        "proxy": cmd_proxy, "ssh-config": cmd_ssh_config, "put": cmd_put, "get": cmd_get,
        "keepalive": cmd_keepalive,
    })


register()
