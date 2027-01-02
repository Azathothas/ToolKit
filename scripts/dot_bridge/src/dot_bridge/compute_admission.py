"""Readiness of one receipt-bound draft. No user command is replayed during route selection.

Admission states of a compute lease (row["compute"]["admission"]):
- allocating: the draft exists; nothing is served.
- certifying: the pass uses its own ticket. First logins may use a route with a current usable receipt.
- admitted: one admission pass verified all core checks.
- incomplete: an admission pass ended with a failed check. Nothing is offered; resume admission.
A generation that was admitted once stays admitted; each session then needs a live proof (or, when the
authority is unavailable, a recent proof bound to the same generation, portal, host key and boot).
"""

import functools
import json
import re
import secrets
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, nullcontext, suppress
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from filelock import Timeout

from .windows_console import BACKGROUND
from . import ssh_family
from . import (
    compute_draft,
    compute_keys,
    compute_lifecycle,
    compute_machine,
    compute_maintenance,
    compute_platform,
    compute_record,
    compute_repeat,
    compute_session,
    compute_transport,
)
from .cloud_env import EnvService
from .compute_draft import (
    DispatchAuthorityChanged,
    LeaseRowChanged,
    check_row,
    create_unconfirmed,
    local,
    operation,
    proof,
    require,
    state,
    unconfirmed_text,
)
from .compute_errors import (
    NO_ACTIVE_RECORD,
    ConfirmedRefusal,
    Outcome,
    classify_failure,
    reason_of,
    stderr_detail,
    told,
)
from .compute_record import describe, other_program, step
from .errors import BridgeError, redact_text
from .upstream import current_deadline, request_deadline

ORDER = compute_transport.ROUTES
# Routes certified by this release. The others stay in ORDER as reserved names and report route_not_enabled.
ENABLED = compute_transport.ENABLED
# Authority adapters and local ledgers may raise arbitrary Exception subclasses.
FAILURES = (Exception,)
PROOF_WINDOW_S = 300
# The timer proves each lease again when its proof is 120 s old, and looks every 30 s. The host key that the bridge
# pinned stays the lock of every connection, however old the proof is.
STANDING_PROOF_S = 180
TIMER_FRESH_S = 60
# Every further lease of the profile shares the timer's process, its connections and the account's request limits.
TIMER_FRESH_PER_LEASE_S = 15
R8_WAIT_S = 75
START_WAITS_S = R8_WAIT_S + 60  # A start whose checks passed waits for the timer and stores its end within this time.
R1_TRIES = 3
R1_WAIT_S = 3
CLOCK_SKEW_S = 5


def seconds(value):
    match = re.fullmatch(r"([1-9][0-9]{0,8})([smhd]?)", value)
    require(match, "Use a positive TTL in seconds, minutes, hours or days.")
    return int(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]


def selection(manager, name):
    """compute's own configuration: the default name, or an explicit compute name. Never a shared worker name."""
    from .cloud_worker_env import COMPUTE_CONFIG_NAME, require_compute_config

    return require_compute_config(COMPUTE_CONFIG_NAME if name is None else name)


def observe(fn, *, on_failure=None):
    try:
        if fn() == "unconfigured":
            return dict(ok=False, at=time.time(), reason="skipped_unconfigured")
        return {"ok": True, "at": time.time(), "reason": "verified"}
    except FAILURES as exc:
        if on_failure is not None:
            on_failure(exc)
        error_class = classify_failure(exc).value
        if fields := getattr(exc, "route_failure", None):
            # The drill log also captures detail. Keep it free of commands, stderr, keys and tokens.
            detail = " ".join(f"{key}={value}" for key, value in fields.items())
            return dict(
                ok=False,
                at=time.time(),
                reason=getattr(exc, "details", {}).get("reason") or getattr(exc, "code", type(exc).__name__),
                error_class=error_class,
                detail=detail,
                **fields,
            )
        return {
            "ok": False,
            "at": time.time(),
            "reason": getattr(exc, "details", {}).get("reason") or getattr(exc, "code", type(exc).__name__),
            "error_class": error_class,
            # Bridge messages are fixed text; other exceptions report only their type.
            "detail": stderr_detail(str(exc))[:200] if isinstance(exc, BridgeError) else type(exc).__name__,
        }


def advisory(observe_check, reason="guest_program"):
    """An observer for what belongs to the user of a machine. A program there that is missing, changed or broken is
    noted and says nothing about the lease. Anything else, for example a refusal of the lease itself, is recorded as
    usual."""

    def run(fn):
        noted = {}

        @functools.wraps(fn)
        def guarded():
            try:
                fn()
            except BridgeError as exc:
                if type(exc) is not BridgeError or exc.code != "environment_unverified":
                    raise
                noted.update(ok=False, at=time.time(), reason=reason, detail=stderr_detail(str(exc))[:200])

        verdict = observe_check(guarded)
        return noted or verdict

    return run


def prefix(manager):
    from .install_mcp import launcher_command

    return [launcher_command(), "--codex-home", str(manager.home.resolve()), "compute"]


def remote(manager, worker, row, route, argv, check=True, **kwargs):
    """One of compute's own commands over SSH (never a user command): guarded against platform state."""
    compute_session.require_no_platform_state(*argv)
    try:
        result = compute_session.ssh(
            manager, worker, row, route, argv, capture_output=True, timeout=kwargs.pop("timeout", 100), **kwargs
        )
    except subprocess.TimeoutExpired as exc:
        detail = stderr_detail(exc.stderr, child=True)
        raise BridgeError(
            "SSH command timed out." + (" " + detail if detail else ""), code="upstream_unavailable"
        ) from exc
    if check and result.returncode:
        raise BridgeError(
            f"SSH command failed (exit {result.returncode}). " + stderr_detail(result.stderr, child=True),
            code="upstream_unavailable" if result.returncode == 255 else "environment_unverified",
        )
    return result.stdout.decode().strip()


def certify(manager, worker, row, route, wrong, prepare):
    phase = compute_transport.route_phase
    with phase(route, "prepare"):
        prepare()
    with phase(route, "identity"):
        compute_session.identity(manager, row)
    nonce = secrets.token_hex(16)
    first_login(manager, worker, row, route, time.monotonic() + 30)

    def echo(observation, timeout, **kwargs):
        result = compute_session.ssh(
            manager, worker, row, route, ["printf", "%s", nonce], capture_output=True, timeout=timeout, **kwargs
        )
        observation["returncode"] = result.returncode
        return result

    compute_record.boundary()
    with phase(route, "nonce") as observation:
        result = echo(observation, 100)
        require(result.returncode == 0 and result.stdout == nonce.encode(), "SSH login failed.")
    compute_record.boundary()
    with phase(route, "wrong_key") as observation:
        rejected = echo(observation, 50, identity=wrong)
        if rejected.returncode == 0:
            raise BridgeError(
                "The route accepted the wrong SSH client key.",
                code="environment_unverified",
                details={"reason": "wrong_client_key_accepted"},
            )
        require(
            rejected.returncode == 255 and b"Permission denied (publickey" in rejected.stderr and not rejected.stdout,
            "The route did not refuse the independent wrong key.",
        )
    compute_record.boundary()
    with phase(route, "positive_control") as observation:
        probe = echo(observation, 30)
        require(
            probe.returncode == 0 and probe.stdout == nonce.encode(), "SSH positive control failed after rejection."
        )
    compute_record.boundary()
    compute_session.transfer_probe(manager, worker, row, route)


def first_login(manager, worker, row, route, until):
    """One login with the lease's own key on its pinned host key, again after a fault of the moment."""
    phase = compute_transport.route_phase
    attempt = 0
    while True:
        attempt += 1
        with phase(route, "login", attempt) as observation:
            try:
                first = compute_session.ssh(
                    manager,
                    worker,
                    row,
                    route,
                    ["id", "-un"],
                    capture_output=True,
                    timeout=max(0.001, min(20, until - time.monotonic())),
                )
            except (subprocess.TimeoutExpired, TimeoutError):
                if time.monotonic() + 3 >= until:
                    raise
            else:
                observation["returncode"] = first.returncode
                if first.returncode == 0:
                    require(first.stdout.strip() == b"agent", "Unexpected SSH login user.")
                    break
                transient = first.returncode == 255 and any(
                    message in first.stderr.lower()
                    for message in (
                        b"connection timed out",
                        b"connection refused",
                        b"502 bad gateway",
                        b"connection reset",
                    )
                )
                require(transient and time.monotonic() + 3 < until, "SSH login failed.")
        time.sleep(3)


# R4/R5 in one guest program, run over the certified SSH route: each tool must resolve in the session's PATH and
# run. The user of a direct host may replace a tool, so `attested` (the baked file) and `version` only inform.
TOOLS = """
import hashlib,json,os,shutil,subprocess,sys
from pathlib import Path
marker=Path.home()/".local/share/dot-bridge-cloud-worker/compute-manifest.json"
data=marker.read_bytes()
if hashlib.sha256(data).hexdigest()!=sys.argv[1]: print(json.dumps({"manifest":False})); raise SystemExit
manifest=json.loads(data)
flags={"tmux":"-V","rsync":"--version","nc":"-h","git":"--version","jq":"--version","curl":"--version",
       "python3":"--version","rg":"--version","node":"--version","codex":"--version","uv":"--version",
       "gh":"--version","claude":"--version"}
out={"manifest":True,"tools":{}}
# Each tool runs isolated in the lease's own directory: its config, caches and data never land in the
# platform's dot directories.
base=Path.home()/".local/state/dot-bridge-cloud-worker/leases"/sys.argv[4]/"xdg"
isolate=["/bin/sh",str(Path.home()/".local/share/dot-bridge-cloud-worker/isolate.sh"),str(base)]
for name in sys.argv[2].split(","):
    path=shutil.which(name)
    attested=manifest["files"].get(name,[None])[0]
    real=os.path.realpath(path) if path else None
    run=None
    if path:
        try:
            run=subprocess.run([*isolate,path,flags[name]],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,
                               errors="replace",timeout=30)
        except (OSError,subprocess.TimeoutExpired): pass
    first=(run.stdout.strip().splitlines() or [""])[0][:160] if run else ""
    ran=bool(run) and run.returncode==0 and bool(first)
    if name=="nc" and path:
        # nc -h exits non-zero by design; the usability check is a real connection to the lease daemon port.
        probe=subprocess.run([*isolate,path,"-z","-w","5","127.0.0.1",sys.argv[3]],capture_output=True,timeout=30)
        ran=probe.returncode==0
    out["tools"][name]=dict(attested=real is not None and real==attested,ran=ran,
        version=first==manifest.get("versions",{}).get(name))
print(json.dumps(out))
"""
R4_TOOLS = ("git", "jq", "curl", "python3", "rg", "tmux", "rsync", "nc")
R5_TOOLS = ("node", "codex", "claude", "uv", "gh")
GUEST_BASE_TOOLS = ("git", "jq", "curl", "python3", "tmux", "rsync", "nc")
# A machine belongs to its user. It is admitted for what it is (R1: the allocation, its host key and machine identity)
# and because its SSH server answers with our keys (R2), under a live timer (R8). What is on it is reported, and never
# refuses it: the user may remove, upgrade or break any program there.
CORE_CHECKS = ("R1", "R2", "R8")
# Nobody has used a new plain machine yet, so a broken network, clock or root access there is a fault of the machine.
# Later the same checks depend on the user's curl and Docker, and a restart of the platform ends Docker.
NEW_MACHINE_CHECKS = ("R6", "R7")
# The checks that only inform, with the names that a user reads. The stock image of a guest has no R5 tools.
GUEST_ADVICE = {
    "R3": "attach",
    "R4": "tools",
    "R6": "network",
    "R7": "sudo",
    "guest_tls": "tls",
    "guest_wall": "container",
    "guest_containers": "container_https",
    "guest_workspace": "workspace",
}
PLAIN_ADVICE = {"R3": "attach", "R4": "tools", "R5": "tools", "R6": "network", "R7": "rootbox"}
GUEST_TOOL_INSTALL = {
    "node": "sudo apt-get install nodejs",
    "rg": "sudo apt-get install ripgrep",
    "gh": "sudo apt-get install gh",
    "uv": "pipx install uv",
    "codex": "npm install -g @openai/codex",
    "claude": "npm install -g @anthropic-ai/claude-code",
}
BASE_TLS_CLIENTS = ("curl", "python", "requests", "pip", "docker")


def core_names(member):
    used = member.get("admission") == "admitted" or member.get("admitted_at")
    return CORE_CHECKS if "guest_options" in member or used else CORE_CHECKS + NEW_MACHINE_CHECKS


def advice_names(member):
    names, core = GUEST_ADVICE if "guest_options" in member else PLAIN_ADVICE, core_names(member)
    return {key: name for key, name in names.items() if key not in core}


def check_groups(member, checks):
    required = core_names(member) + (("guest_tailnet",) if "guest_options" in member else ())
    core = {key: checks[key] for key in required if key in checks}
    tools = {**checks.get("R4", {}).get("tools", {}), **checks.get("R5", {}).get("tools", {})}
    tools.update(checks.get("tool_tls", {}))
    tools.update({name: checks[key] for key, name in advice_names(member).items() if key in checks and name != "tools"})
    return core, tools


def advice(member, checks):
    """One plain line for each part of a machine that does not work as delivered."""
    return [
        f"{name}: {checks[key].get('detail') or checks[key].get('reason')}"
        for key, name in advice_names(member).items()
        if key in checks and not checks[key].get("ok") and checks[key].get("reason") != "no_verified_route"
    ]


def guest_checks(manager, worker, row, route, *, observe_check=observe):
    nonce = secrets.token_hex(16)

    def command(argv, **kwargs):
        compute_record.boundary()
        return remote(manager, worker, row, route, argv, **kwargs)

    window = "=main:dbr-r3"
    guest = "guest_options" in row["compute"]
    noted = advisory(observe_check, "guest_program" if guest else "machine_program")
    if "R6" in advice_names(row["compute"]):
        observe_check = noted

    def pane_shows_nonce():
        return nonce in command(["tmux", "capture-pane", "-p", "-t", window])

    def tmux():
        require(command(["sh", "-c", "command -v tmux || true"]), attach_needs_tmux(guest))
        command(["sh", "-lc", "tmux has-session -t =main 2>/dev/null || tmux new-session -d -s main"])
        # Workload evidence: a pane in session main prints the nonce; it must survive two attach/detach cycles.
        command(["tmux", "kill-window", "-t", window], check=False)
        command(["tmux", "new-window", "-d", "-t", "=main", "-n", "dbr-r3", f"printf '%s\\n' {nonce}; exec sleep 900"])
        until = time.monotonic() + 10
        while not pane_shows_nonce():
            require(time.monotonic() < until, "tmux workload pane did not start.")
            time.sleep(0.5)
        # A real client attaches with a PTY and detaches, twice, against the same workload identity. The
        # terminal type is fixed so the result does not depend on the PC's TERM; a lost probe is retried once.
        argv = ["env", "TERM=xterm-256color", "tmux", "attach-session", "-t", "=main", ";", "detach-client"]
        for _ in range(2):
            for _attempt in range(2):
                attached = compute_session.ssh(
                    manager,
                    worker,
                    row,
                    route,
                    argv,
                    tty=True,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=60,
                )
                if attached.returncode == 0 and b"detached" in attached.stdout:
                    break
            tail = (attached.stdout + attached.stderr)[-120:].decode(errors="replace").strip()
            require(
                attached.returncode == 0 and b"detached" in attached.stdout,
                f"tmux attach and detach failed (rc {attached.returncode}: {tail!r}).",
            )
            require(pane_shows_nonce(), "tmux workload identity changed.")
        command(["tmux", "kill-window", "-t", window], check=False)

    tools = {}

    from . import compute_tls

    member = row["compute"]
    tls_source = compute_tls.source(member) if compute_tls.due(member, time.time()) else ""

    def inventory():
        if "guest_options" in row["compute"]:
            from .compute_guest import tool_inventory

            tools.update(tool_inventory(manager, worker, row, route, R4_TOOLS + R5_TOOLS, tls_source))
            return
        expected = row["compute"]["publication"]["manifest"]
        names = ",".join(R4_TOOLS + R5_TOOLS)
        port = str(compute_transport.port_number(row))
        program = TOOLS
        if tls_source:
            program = program.replace(
                "print(json.dumps(out))", tls_source + "out['tls']=tls_result\nprint(json.dumps(out))"
            )
        tools.update(json.loads(command(["/usr/bin/python3", "-IB", "-c", program, expected, names, port, worker])))

    def tool_result(name):
        if not inventoried["ok"] or tools.get("manifest") is not True:
            return {"ok": False, "reason": "inventory_unverified"}
        item = tools.get("tools", {}).get(name, {})
        # Which version it is belongs to the user, in a guest as on a direct host.
        return {**item, "ok": item.get("ran") is True}

    def require_tools(names):
        require(tools.get("manifest") is True, "Snapshot manifest unverified in the SSH session.")
        bad = [name for name in names if not results[name]["ok"]]
        place = "in the guest" if guest else "on the machine"
        require(not bad, f"Missing or not usable {place}: {', '.join(bad)}. The lease works without them.")

    def network():
        try:
            clock_check(lambda: clock_sample(manager, worker, row, route))
        except ValueError:
            require(False, "The clock of the session could not be read.")
        if guest:
            from .guest_kit.trust import HTTPS_PROBE

            command(["/usr/bin/python3", "-I", "-c", HTTPS_PROBE, "https://example.com/"])
        else:
            # Traversal of the platform proxy, measured: the CONNECT reply through the session's proxy setting.
            reply = command(["sh", "-c", NETWORK_PROGRAM]).split()
            require(reply[:1] == ["200"] and reply[1:2] == ["200"], "Proxy traversal unverified.")

    from concurrent.futures import ThreadPoolExecutor

    # Inventory and the tmux drill only read tools or create a private test window. Record any refusal
    # on this thread, under the same admission operation, after the independent calls have returned.
    with ThreadPoolExecutor(1) as pool:
        from . import rpc_log

        with rpc_log.private_probe(bool(tls_source and member.get("probe_urls"))):
            scan = pool.submit(copy_context().run, inventory)
        checks = {"R3": noted(tmux)}

        @functools.wraps(inventory)
        def read_inventory():
            return scan.result()

        inventoried = noted(read_inventory)
    if tls_source:
        checks["tls"] = compute_tls.observation(tools.pop("tls", None), time.time())
    results = {name: tool_result(name) for name in R4_TOOLS + R5_TOOLS}
    base = GUEST_BASE_TOOLS if guest else R4_TOOLS
    for key, names, required, observer in (
        ("R4", R4_TOOLS, base, noted),
        ("R5", R5_TOOLS, R5_TOOLS, observe if guest else noted),
    ):

        def check_required(names=required):
            require_tools(names)

        verdict = observer(check_required) if inventoried["ok"] else inventoried
        checks[key] = {**verdict, "tools": {name: results[name] for name in names}}
    checks["R6"] = observe_check(network)
    privilege = "sudo -n" if guest else "rootbox"
    checks["R7"] = observe_check(
        lambda: command(["sh", "-lc", f'test "$(id -un)" = agent && test "$({privilege} id -u)" = 0'])
    )
    return checks


def attach_needs_tmux(guest):
    where = "in the guest: sudo apt-get install tmux" if guest else "on the machine"
    return f"Attach needs tmux {where}. compute ssh works without it."


# `compute attach`: the session can be gone after a restart, and tmux because the user removed it.
ATTACH_PROGRAM = """command -v tmux >/dev/null || { echo "$1" >&2; exit 127; }
tmux has-session -t =main 2>/dev/null || tmux new-session -d -s main
exec tmux attach-session -t =main"""
NETWORK_PROGRAM = (
    'getent hosts example.com >/dev/null && test -n "$HTTPS_PROXY" && '
    'curl --silent --show-error --max-time 20 -o /dev/null --proxy "$HTTPS_PROXY" '
    "-w '%{http_connect} %{http_code}' https://example.com/"
)

CLOCK_TRIES = 3
# The guest announces it is ready, then reads one byte and prints its clock. Connection setup is outside the
# bracket, so the bracket is one request and one response over the established session.
CLOCK_PROGRAM = "printf 'ready\\n'; read x; date +%s.%N"


def clock_sample(manager, worker, row, route, timeout=60):
    """One NTP-style sample: (t1 sent, guest time, t2 received), PC wall clock in seconds."""

    compute_session.require_no_platform_state(CLOCK_PROGRAM)
    argv, env = compute_session.ssh_invocation(manager, worker, row, route, ["sh", "-c", CLOCK_PROGRAM])
    pipes = dict(stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    with ssh_family.open_ssh(argv, env=compute_keys.own_pipes(env), **pipes) as proc:
        return _measure(proc, timeout)


def _measure(proc, timeout):
    import threading

    timer = threading.Timer(timeout, ssh_family.stop, (proc,))
    timer.start()
    try:
        # A login file of the user can print lines of its own first.
        ready = any(line.strip() == b"ready" for line in iter(proc.stdout.readline, b""))
        require(ready, "Guest clock session did not start.")
        t1 = time.time()
        proc.stdin.write(b"x\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        t2 = time.time()
        proc.stdin.close()
        proc.wait(timeout=10)
        return t1, float(line), t2
    finally:
        timer.cancel()
        timer.join()


def clock_check(sample, tries=CLOCK_TRIES):
    """Accept only when |offset| + RTT/2 < CLOCK_SKEW_S, the bound on the true skew. A sample whose RTT alone
    could hide the skew is retried up to `tries` times; then the check fails closed."""
    for _ in range(tries):
        t1, stamp, t2 = sample()
        rtt = t2 - t1
        offset = stamp - (t1 + t2) / 2
        if rtt >= 0 and abs(offset) + rtt / 2 < CLOCK_SKEW_S:
            return offset, rtt
        if rtt >= 0 and abs(offset) - rtt / 2 >= CLOCK_SKEW_S:
            raise BridgeError(
                f"Guest clock differs from this PC by {offset:+.1f} s (limit {CLOCK_SKEW_S} s).",
                code="environment_unverified",
            )
    raise BridgeError(
        f"Guest clock unverified: every one of {tries} samples took too long to bound the skew below "
        f"{CLOCK_SKEW_S} s. Retry admission on a faster link.",
        code="environment_unverified",
    )


def timer_leases(manager):
    """How many leases the profile timer visits."""
    rows = manager.records(errors={}).values()
    return max(1, sum("admission" in (r.get("compute") or {}) and r.get("state") == "running" for r in rows))


def timer_check(member, row, now=None, *, leases=1, work=None):
    """R8 from current evidence only: a recent profile-timer tick, after the given checks, or a visit that runs
    now, and enough lifetime left for a checkpoint. A saved verdict is never inherited."""
    now = time.time() if now is None else now
    tick = (member.get("timer") or {}).get("last_tick")
    after = member.get("checks_completed_at", 0)
    if not isinstance(tick, (int, float)):
        return dict(ok=False, at=now, reason="timer_unobserved")
    window = TIMER_FRESH_S + TIMER_FRESH_PER_LEASE_S * (leases - 1)
    visiting = (
        work is not None
        and work["action"] == compute_lifecycle.CHECK_WORK
        and not work.get("repairing")
        and work["since"] - window <= tick
        and now - work["since"] <= compute_maintenance.VISIT_BUDGET_S
    )
    if not ((0 <= now - tick <= window or visiting) and tick >= after):
        verdict = dict(ok=False, at=now, reason="timer_stale")
        if problem := compute_maintenance.problem_text(member.get("timer")):
            verdict["detail"] = f"timer_stale, {problem}"
        return verdict
    if "grant" in member and member["grant"] <= now + compute_lifecycle.checkpoint_margin(row):
        return dict(ok=False, at=now, reason="insufficient_lifetime")
    return dict(ok=True, at=tick, reason="profile_timer")


def lease_timer_check(manager, worker, row):
    """R8 with what this PC knows about the timer: its other leases and the visit that runs now."""
    r8 = timer_check(row["compute"], row)
    if r8["reason"] == "timer_stale":
        work = manager.work_holder(worker)
        r8 = timer_check(row["compute"], row, leases=timer_leases(manager), work=work)
    if r8["reason"] in ("profile_timer", "timer_stale", "timer_unobserved"):
        if message := compute_maintenance.publication_notice(row, r8):
            r8["detail"] = message
            return r8
    if r8["reason"] == "timer_unobserved":
        r8["detail"] = f"timer_unobserved: {compute_maintenance.lock_holder(manager.home)}"
    if r8["reason"] in ("timer_unobserved", "timer_stale") and compute_maintenance.held(manager.home, row, worker):
        r8["detail"] = f"{r8['reason']}: {compute_maintenance.HELD}"  # What helps is the warning of the report.
    return r8


def guest_checks_pass(member, checks):
    """The enrollment that the guest was asked for: confirmed, or optional and skipped."""
    if "guest_options" not in member:
        return True
    enrollment = checks.get("guest_tailnet", {})
    options = member["guest_options"]
    optional = (
        not options.get("persistent") and options.get("enrollment_optional", True) and not member.get("guest_node")
    )
    enrolled = enrollment.get("ok") is True and bool((member.get("guest_node") or {}).get("node_sha"))
    skipped = optional and enrollment.get("reason") == "skipped_unconfigured"
    return enrolled or skipped


def tailnet_down(member, checks):
    """The enrolled node of a guest does not answer now. Its tailnet route is out; the portal is proven on its own."""
    return bool(
        (member.get("guest_node") or {}).get("node_sha")
        and checks.get("guest_tailnet", {}).get("error_class") == Outcome.TRANSIENT.value
    )


def early_route(member):
    route = member.get("usable_route")
    proof = member.get("proof") or {}
    ssh = member.get("ssh") or {}
    bound = (
        proof.get("live") is True
        and proof.get("generation") == member.get("generation")
        and proof.get("host_key") == ssh.get("host_key")
        and proof.get("boot_id") == ssh.get("boot_id")
    )
    if (
        route
        and bound
        and member.get("admission") == "certifying"
        and member.get("usable_revision") == member.get("admission_revision", 0)
        and not any(member.get(k) for k in ("replaced", "guest_stopped"))
        # Only the command that restarted the guest opens it again before the checks (usable_again).
        and (not member.get("restart") or member["restart"].get("requested"))
        and member.get("routes", {}).get(route, {}).get("ok")
    ):
        return route
    return None


def session_available(member):
    return session_admitted(member) or bool(early_route(member))


def serves(member, route):
    """A login that asks for this route gets in now."""
    early = early_route(member)
    return session_admitted(member) or bool(early) and route in ("auto", early)


def session_admitted(member):
    if member.get("admission") != "admitted":
        return False
    checks = member.get("checks", {})
    return guest_checks_pass(member, checks) or tailnet_down(member, checks)


TIMER_DOWN = (
    "the lease timer is not running, so nothing renews this lease or copies its outputs. compute up --resume starts it"
)


UNFINISHED = "All checks pass now, but the start was never finished"


def left_behind(member, alone):
    """Every check of a start has passed, and no command admits it any more: that one ended or was ended. `alone`: the
    caller holds the work lock, so no other pass runs."""
    done = member.get("checks_completed_at", 0)
    if not time.time() - done > START_WAITS_S or (member.get("refusal") or {}).get("at", 0) >= done:
        return False
    tickets = (member.get("tickets") or {}).values()
    return alone or not any(t.get("kind") == "certify" and t.get("expires", 0) > time.time() for t in tickets)


def unfinished(row, name, *, alone=False):
    """A start whose checks passed and that nobody finished, for example because no visit of the lease timer came: what
    to say about it, or None. Nobody can log in to that machine, and the timer renews no start that was never
    admitted."""
    member = row["compute"]
    # Its checks are those of the machine before a restart.
    other = any(member.get(key) for key in ("admitted_at", "replaced", "restart"))
    ended = member.get("admission")
    if other or not (ended == "incomplete" or ended == "certifying" and left_behind(member, alone)):
        return None
    checks = {**member.get("checks", {}), "R8": timer_check(member, row)}
    if not all(checks.get(key, {}).get("ok") for key in core_names(member)) or not guest_checks_pass(member, checks):
        return None
    end = compute_draft.own_end(member.get("grant"))
    return (
        f"{UNFINISHED}. Nobody can log in, and nothing renews the machine: it ends {end}. Run dot_bridge compute up "
        f"--resume {name}."
    )


def derive(manager, worker, row, *, report=True):
    member = row["compute"]
    # A foreground login uses the same admission decision, but only displays the status details on refusal.
    if report:
        out = compute_lifecycle.projection(manager.home, worker, row)
    else:
        out = dict(name=compute_session.alias_of(member))
        if "guest_options" in member:
            out["guest_name"] = (member.get("uml_identity") or {}).get("name")
    checks = {k: v for k, v in member.get("checks", {}).items() if k != "R8"}
    checks["R8"] = lease_timer_check(manager, worker, row)
    core, tools = check_groups(member, checks)
    routes = member.get("routes", {})
    requested = member["route_requested"]
    eligible = (*ENABLED, "tailnet") if (member.get("guest_node") or {}).get("node_sha") else ENABLED
    available = [r for r in ORDER if r in eligible and routes.get(r, {}).get("ok")]
    if not available and routes.get(compute_platform.ROUTE, {}).get("ok"):
        available = [compute_platform.ROUTE]
    chosen = next((r for r in available if requested in ("auto", r)), None)
    pre = prefix(manager)
    out.update(
        route_requested=requested,
        route_chosen=chosen,
        checks=checks,
        core_checks=core,
        tool_checks=tools,
        routes=compute_platform.shown_routes(member),
        route_reason="verified_order" if chosen else "no_verified_route",
        ssh_argv=None,
        attach_argv=None,
        admission=member.get("admission"),
    )
    out["advice"] = advice(member, checks)
    if checks.get("guest_tailnet", {}).get("reason") == "skipped_unconfigured":
        name = out.get("name") or worker
        out["advice"].append(
            f"Running without a tailnet. To join later, run dot_bridge compute up --resume {name} --tailscale-credential-file FILE."
        )
    if "guest_options" in member:
        out["guest_end"] = compute_machine.guest_end(member)
        plan = member.get("guest_allocation") or {}
        out["allocation"] = {key: plan[key] for key in ("cpus", "mem_mib", "disk_bytes") if key in plan} or None
        if "disk_bytes" in plan:  # The plan is that of the first start, and compute grow can have made it longer.
            now = (member.get("machine") or {}).get("image_bytes") or 0
            out["allocation"]["disk_bytes"] = max(plan["disk_bytes"], now)
    if member.get("replaced"):
        out.update(state="replaced", reason="environment_replaced", next_argv=pre + ["down", worker])
        if compute_session.has_new_disk(member):
            out.update(state=compute_session.NEW_DISK, reason=compute_session.NEW_DISK)
            out["detail"] = str(replaced_error(member))
        return out
    if "grant" not in member:
        out.update(state="pending", reason="admission_incomplete", next_argv=pre + ["up", "--resume", worker])
        return out
    out.update(compute_lifecycle.row_lifetime(row, member["grant"], time.time()))
    if compute_lifecycle.is_kept(row, time.time()):
        out["short_grant"] = False  # The timer renews a kept lease again and again; each grant is short.
    if out["remaining_seconds"] <= compute_lifecycle.checkpoint_margin(row):
        out.update(state="degraded", reason="insufficient_lifetime", next_argv=pre + ["checkpoint", worker])
    elif (early := early_route(member)) and requested in ("auto", early):
        called = out["name"] or worker
        out.update(
            state="usable",
            reason="checks_running",
            route_chosen=early,
            detail="The lease is usable. Checks go on.",
            ssh_argv=pre + ["ssh", called, "--route", early],
            attach_argv=pre + ["attach", called, "--route", early],
            next_argv=pre + ["status", worker],
        )
    elif not session_admitted(member) and comes_back(member):
        out.update(state="degraded", reason="lease_restarted", next_argv=pre + ["up", "--resume", worker])
    elif not session_admitted(member):
        # No session before one admission pass verified all core checks.
        out.update(state="degraded", reason="admission_incomplete", next_argv=pre + ["up", "--resume", worker])
    elif chosen:
        restart = member.get("restart")
        ok = (
            not restart
            and guest_checks_pass(member, checks)
            and all(checks.get(key, {}).get("ok") for key in core_names(member))
            and all(r in available for r in ENABLED)
        )
        out.update(
            state="ready" if ok else "degraded",
            reason="ready" if ok else "lease_restarted" if restart else "readiness_stale",
        )
        if not restart or (member.get("ssh") or {}).get("origin"):
            # After a restart logins work as soon as the portal is open: each one proves the machine itself.
            called = out["name"] or out.get("guest_name") or worker
            # Who copies this command keeps the change to another route, unless the lease is bound to one.
            way = "auto" if requested == "auto" and chosen in ("portal", compute_platform.ROUTE) else chosen
            out.update(
                ssh_argv=pre + ["ssh", called, "--route", way],
                attach_argv=pre + ["attach", called, "--route", way],
            )
        out["next_argv"] = out["ssh_argv"] if ok else pre + ["up", "--resume", worker]
    else:
        out.update(state="degraded", reason="no_verified_route", next_argv=pre + ["up", "--resume", worker])
    failing = {k for k, c in core.items() if not c.get("ok") and c.get("reason") != "skipped_unconfigured"}
    if (
        out["reason"] == "readiness_stale"
        and out["ssh_argv"]
        and failing
        and all(core[key].get("error_class") == Outcome.TRANSIENT.value for key in failing)
    ):
        out["next_argv"] = out["ssh_argv"]
    if out["reason"] == "readiness_stale" and failing == {"R8"} and all(r in available for r in ENABLED):
        # The machine and its routes passed. Only the timer is missing, and logins keep working.
        if out.get("timer_publication"):
            out["next_argv"] = None
        elif compute_maintenance.alive(manager.home):
            out["next_argv"] = pre + ["status", worker]
        else:
            out.update(reason="lease_timer_down", next_argv=pre + ["up", "--resume", worker])
            checks["R8"]["detail"] = TIMER_DOWN
    if out["reason"] == "readiness_stale" and not failing and chosen == compute_platform.ROUTE:
        out.update(reason="portal_closed", error_class=Outcome.TRANSIENT.value, detail=compute_platform.PORTAL_CLOSED)
    if out["reason"] == "lease_restarted":
        ended = (member.get("restart") or {}).get("reason") == compute_session.LISTENER_ENDED
        what = "The lease's SSH server on the machine ended" if ended else "The machine restarted"
        detail = f"{what} and is not completely admitted again"
        if compute_maintenance.alive(manager.home):
            detail += ". The lease timer repeats the admission. compute up --resume repeats it now."
        else:
            detail += f", and {TIMER_DOWN}."
        out.update(error_class=Outcome.TRANSIENT.value, detail=detail)
        if requested_wait(member):
            out.update(detail=GUEST_RESTARTS, next_argv=None)
    if out["reason"] in {"admission_incomplete", "readiness_stale", "no_verified_route", "lease_timer_down"}:
        causes = [
            {
                "check": name,
                "reason": check.get("reason"),
                "error_class": check.get("error_class", "unknown"),
                "detail": check.get("detail") or check.get("reason"),
            }
            for name, check in core.items()
            if not check.get("ok") and check.get("reason") != "skipped_unconfigured"
        ]
        if causes:
            if failing == {"R8"} and out.get("timer_publication"):
                out["next_argv"] = None
            out.update(
                causes=causes,
                error_class=causes[0]["error_class"],
                detail=", ".join(f"{cause['check']} ({cause['detail']})" for cause in causes),
            )
        elif unfinished(row, worker):
            out["detail"] = f"{UNFINISHED}."
    return out


def stamp(member, worker, seen):
    """A live proof, bound to this generation, the current portal, the lease host key and the guest boot."""
    info = member.get("ssh") or {}
    member["proof"] = dict(
        wall=time.time(),
        mono=time.monotonic(),
        generation=worker,
        origin=info.get("origin"),
        host_key=info.get("host_key"),
        boot_id=seen.get("boot_id"),
        nonce=secrets.token_hex(8),
        admission_revision=member.get("admission_revision", 0),
    )


# --- tickets: scoped access for the certifying admission pass and for one proven wrapper session ------------

TICKET_TTL_S = {"certify": 1800, "session": 120, "host": 120, "export": 120}
FRESH_LIVE_S = 60


def _digest(token):
    import hashlib

    return hashlib.sha256(token.encode()).hexdigest()


def issue(member, kind):
    """A random ticket, stored only as a hash. A session ticket is bound to the current live proof."""
    now = time.time()
    tickets = {k: v for k, v in (member.get("tickets") or {}).items() if v.get("expires", 0) > now}
    token = secrets.token_hex(32)
    tickets[_digest(token)] = {
        "kind": kind,
        "expires": now + TICKET_TTL_S[kind],
        "proof": (member.get("proof") or {}).get("nonce") if kind == "session" else None,
    }
    if kind == "host":
        tickets[_digest(token)]["binding"] = host_binding(member)
    member["tickets"] = tickets
    return token


def withdraw(member, kind):
    member["tickets"] = {k: v for k, v in (member.get("tickets") or {}).items() if v.get("kind") != kind}


def ticket_entry(member, token):
    return (member.get("tickets") or {}).get(_digest(token)) if token else None


def valid_ticket(member, token):
    entry = ticket_entry(member, token)
    if not entry or entry.get("expires", 0) <= time.time():
        return None
    if entry.get("kind") == "session" and entry.get("proof") != (member.get("proof") or {}).get("nonce"):
        return None  # the proof it was issued against was invalidated or replaced
    return entry


def replaced_error(member):
    if compute_session.has_new_disk(member):
        return compute_session.NewDisk.of(member)
    found = member.get("replaced") or {}
    return compute_session.replacement(found.get("changed", []), found.get("unmarked") is True)


def not_ours(exc):
    """Another version of dot_bridge on this PC looks after this guest, or had begun to. This program can say nothing
    about the guest, neither for nor against it."""
    return reason_of(exc) in ("guest_kit_of_another_version", "guest_kit_unconfirmed")


class AdmissionChanged(LeaseRowChanged):
    """Another observer recorded a refusal while this one read. The caller may ask again; this read is void."""


class StartOvertaken(AdmissionChanged):
    """The checks of a start do not stand any more. Asking again does not help; `up --resume` checks the machine."""


def _partial_grant(exc):
    # Older proof adapters attach a mapping to partial. HTTP IncompleteRead
    # uses the same attribute for response bytes.
    observations = getattr(exc, "compute_observations", getattr(exc, "partial", None))
    return observations.get("grant") if isinstance(observations, dict) else None


@dataclass(frozen=True)
class AdmissionEvidence:
    revision: int
    previous_grant: float | None
    identity: dict | None = None
    grant: float | None = None
    failure: Exception | None = None
    renews: bool = True  # False: the portal has just failed, so this proof makes the last one no younger.

    @classmethod
    def failed(cls, member, exc):
        return cls.partial(member, failure=exc)

    @classmethod
    def read(cls, manager, worker, row, *, renews=True):
        member = row["compute"]
        revision, previous = member.get("admission_revision", 0), member.get("grant")
        try:
            seen, grant = live_proof(manager, worker, row)
        except FAILURES as exc:
            return cls(revision, previous, grant=_partial_grant(exc), failure=exc)
        return cls(revision, previous, seen, grant, renews=renews)

    @classmethod
    def partial(cls, member, grant=None, failure=None):
        if grant is None and failure is not None:
            grant = _partial_grant(failure)
        return cls(member.get("admission_revision", 0), member.get("grant"), grant=grant, failure=failure)

    @property
    def definitive(self):
        return self.failure is not None and classify_failure(self.failure) == Outcome.REFUSED

    @property
    def invalidates(self):
        # An inconclusive proof still fences old tickets. Only an explicit outage
        # permits reuse. A changed local snapshot requires resampling instead.
        return (
            self.failure is not None
            and classify_failure(self.failure) != Outcome.TRANSIENT
            and not isinstance(self.failure, LeaseRowChanged)
            and not not_ours(self.failure)
        )

    def commit_read(self, manager, worker, sampled, *, session=False, any_lifetime=False):
        """Fence a read made outside the locks and publish its evidence before returning."""
        shorter = self.grant is not None and self.previous_grant is not None and self.grant < self.previous_grant
        with state(manager, worker, wait=-1 if self.invalidates or shorter else 30):
            current = current_observation(manager, worker, sampled, evidence=self)
            if not session and current["compute"].get("replaced"):
                return current, current["compute"].get("grant")
            if session:
                if self.failure is None and not session_available(current["compute"]):
                    raise not_admitted(manager, worker, current["compute"])
                grant = self.for_session(manager, worker, current)
                if not any_lifetime:
                    enough_time(current, grant)
            else:
                grant = self.apply(manager, worker, current, beside_pass=True)
            return current, grant

    def commit_certification_refusal(self, manager, worker, sampled):
        """The OpenSSH child of a certifying pass was refused. That ends the pass: serialize the refusal with
        ledger writes so even an interrupted parent cannot keep or restore the prior proof."""
        require(self.definitive, "Expected a definitive certification refusal.")
        with manager.lock.acquire(timeout=-1):
            current = current_observation(manager, worker, sampled, evidence=self)
            self.apply(manager, worker, current)

    def apply(self, manager, worker, row, *, grant_cap=None, renew_grant=False, beside_pass=False):
        """Commit under the generation lock. Replacement sticks. Refusal advances the revision;
        only a complete proof sampled at the current revision can renew it. Partial observations
        can shorten a grant, never restore a proof. A timer tick or proof nonce has no precedence.

        `beside_pass`: the observation of a login or status beside a certifying pass. It ends the proof and the
        session tickets, but never the pass, which checks the same machine again itself."""
        local(manager, worker, row)
        member = row["compute"]
        exc = self.failure
        if member.get("replaced") and self.identity is not None:
            raise replaced_error(member)
        replacement = isinstance(exc, compute_session.Replaced)
        restart = isinstance(exc, compute_session.Restarted)
        if exc is not None and (
            member.get("replaced") or (restart and member.get("restart") and "proof" not in member)
        ):
            # Already recorded, and nothing is proven any more. The caller reports its own failure.
            if member.get("host_ssh") and self.invalidates and not only_the_guest(member, exc):
                end_host_proof(member)  # The recorded restart was the guest's, and this one is the container's.
                manager._store(worker, row)
            exc.admission_recorded_for = worker
            return member.get("grant")
        revision = member.get("admission_revision", 0)
        if not replacement and revision != self.revision:
            raise AdmissionChanged("Compute admission changed.", code="environment_unverified")
        previous = member.get("grant")
        limits = [grant for grant in (self.grant, grant_cap) if grant is not None]
        if previous is not None and (
            exc is not None or previous != self.previous_grant or (self.identity is None and not renew_grant)
        ):
            limits.append(previous)
        grant = min(limits) if limits else previous
        changed = grant is not None and grant != previous
        if changed:
            member["grant"] = grant
        if exc is None and self.identity is not None:
            if self.renews:
                stamp(member, worker, self.identity)
                member["proof"]["live"] = True
            if new_router(member, self.identity):
                member["relay_due"] = True  # The relay knows the old one. The timer does not wait for an old proof.
            changed = True
        elif self.invalidates:
            member.pop("usable_revision", None)
            if replacement:
                member["replaced"] = {"at": time.time(), **exc.details}
            if restart:
                member["restart"] = {"at": time.time(), **exc.details}
            tickets = member.get("tickets") or {}
            certifying = {k: v for k, v in tickets.items() if v.get("kind") == "certify"}
            kept = {}
            if only_the_guest(member, exc):  # The container and its logins go on.
                kept = {k: v for k, v in tickets.items() if v.get("kind") == "host"}
            else:
                end_host_proof(member)
            if beside_pass and not replacement and any(v["expires"] > time.time() for v in certifying.values()):
                kept |= certifying
            else:
                member["admission_revision"] = revision + 1
                member["refusal"] = {"revision": revision + 1, "reason": reason_of(exc), "at": time.time()}
            member.pop("tickets", None)
            if kept:
                member["tickets"] = kept
            member.pop("proof", None)
            changed = True
        if changed:
            manager._store(worker, row)
        if exc is not None:
            exc.admission_recorded_for = worker
        return grant

    def for_session(self, manager, worker, row):
        grant = self.apply(manager, worker, row, beside_pass=True)
        if row["compute"].get("replaced"):
            raise replaced_error(row["compute"])
        if self.failure is not None and not (
            (unavailable(self.failure) or not_ours(self.failure))
            and recent(row["compute"], worker, time.time(), time.monotonic())
        ):
            raise self.failure
        return grant


def record_failure(manager, worker, row, exc):
    """Commit a failed observation under its original operation lock."""
    if getattr(exc, "admission_recorded_for", None) != worker:
        AdmissionEvidence.failed(row["compute"], exc).apply(manager, worker, row)


@contextmanager
def authority_check(manager, worker, row, *, locked=True):
    """Publish a failed lease-authority observation before its caller handles the exception."""
    try:
        yield
    except (DispatchAuthorityChanged, compute_lifecycle.RenewalPaused):
        raise  # A local guard prevented dispatch.
    except FAILURES as exc:
        if "admission" in row.get("compute", {}) and getattr(exc, "admission_recorded_for", None) != worker:
            if locked:
                record_failure(manager, worker, row, exc)
            else:
                AdmissionEvidence.failed(row["compute"], exc).commit_read(manager, worker, row)
        raise


class LeaseEnvironmentService(EnvService):
    """Bind direct environment requests to the compute lease resolved for this target."""

    def __init__(self, manager, worker, row):
        super().__init__(manager.asb)
        self.manager = manager
        self.worker = worker
        self.row = row

    def _refusal(self, exc):
        AdmissionEvidence.failed(self.row["compute"], exc).commit_read(self.manager, self.worker, self.row)

    def _unary(self, method, request, *, timeout):
        try:
            return super()._unary(method, request, timeout=timeout)
        except Exception as exc:
            scope = "file" if "path" in request else "environment"
            if classify_failure(exc, scope=scope) == Outcome.REFUSED:
                self._refusal(exc)
            raise

    def status(self, env_id, *, timeout=30.0):
        status = super().status(env_id, timeout=timeout)
        if status.get("phase") == "deleted":
            self._refusal(ConfirmedRefusal("Original compute draft was deleted."))
        return status


def new_router(member, seen):
    listener = member.get("ssh") or {}
    return "guest_options" in member and any(seen.get(k) not in (None, listener.get(k)) for k in ("pid", "birth"))


def prove(manager, worker, row, *, renews=True):
    """Prove the lease live for one login, beside any other work on it, and store the result."""
    evidence = AdmissionEvidence.read(manager, worker, row, renews=renews)
    # The caller names a short lifetime and its recovery itself.
    return evidence.commit_read(manager, worker, row, session=True, any_lifetime=True)[1]


def invalidate(manager, worker, exc):
    """Record a newly reported refusal, ignoring repeat delivery of an already committed observation."""
    if unavailable(exc) or getattr(exc, "admission_recorded_for", None) == worker:
        return
    try:
        with state(manager, worker):
            row = manager.record(worker)
            if row and isinstance(row.get("compute"), dict) and "admission" in row["compute"]:
                record_failure(manager, worker, row, exc)
    except FAILURES:
        pass


def authorize(manager, host, *, purpose):
    """The decision behind `compute proxy` and `compute known-host` (and so stock ssh, scp and rsync).

    - Before full admission, require a current usable route or the certification ticket for this pass.
    - Never for a replaced lease or after the proof was invalidated.
    - A wrapper session ticket stands for the live proof `compute ssh` just made, until that proof changes.
    - A complete live proof of the last STANDING_PROOF_S stands for a new one, whoever made it (standing_proof). The
      caller then proves the lease itself if the portal does not take it, so a replaced machine is named as before.
    - known-host accepts the proof that its own connection's ProxyCommand used, FRESH_LIVE_S later.
    - Otherwise obtain a live proof, using a cached proof only while the authority is unavailable.

    Nothing is relayed or printed before this returns, so while the lease timer holds the lease lock (a checkpoint
    can hold it about a minute) the decision is retried within the caller's deadline and then reported as
    `lease_busy`, never as the raw lock-file timeout that made stock ssh, scp and rsync fail (CMP-39)."""
    start = time.monotonic()
    deadline = current_deadline() or float("inf")
    retry_until = min(deadline, start + 60)
    busy_until = min(deadline, start + LEASE_BUSY_BUDGET_S)
    changed = False
    while True:
        try:
            with request_deadline(retry_until) if changed else nullcontext():
                return _authorize(manager, host, purpose)
        except LeaseRowChanged as exc:
            if time.monotonic() >= retry_until or isinstance(exc, AdmissionChanged):
                raise
            changed = True
        except Timeout as exc:
            if time.monotonic() + LEASE_BUSY_WAIT_S >= busy_until:
                raise lease_busy(exc) from exc
            time.sleep(LEASE_BUSY_WAIT_S)
            # The timer stores its tick as it lets go of the lock, so the next decision often samples a row that
            # changes under it: give it the usual window for that again (measured live, CMP-39).
            retry_until = min(deadline, time.monotonic() + 60)


# Stock OpenSSH has no ConnectTimeout unless the user sets one; the proxy's own setup deadline still applies.
LEASE_BUSY_BUDGET_S = 150


def lease_busy(cause=None):
    if (work := getattr(cause, "work", None)) is not None:
        text = f"The lease is busy: {describe(work)}. Retry shortly."
    else:
        text = "Another process is storing the state of this lease, or the lease maintenance timer. Retry shortly."
    return BridgeError(text, code="lease_busy", details={"reason": "lease_busy", "retry_after_s": 15})


# What the timer, a checkpoint and other sessions store while a session decides. None of it concerns that decision.
PARALLEL = (
    "pc_hooks",
    "usable_at",
    "ready_at",
    "failed_checks",
    "usable_revision",
    "usable_route",
    "notes",  # What the user wrote about the machine.
    "usable_before_stop",
    "timer",
    "machine",
    "tls",
    "checkpoint",
    "copy_progress",
    "proof",
    "tickets",
    "grant",
    "ttl_seconds",
    "keep",
    "renewal",
    "deadline_warnings",
    "unsaved_attempt",
    "service_failure",
    "unsaved",
    "replaced",
    "restart",
    "stopped_since",
    "host_route",
    "host_proof",
    "host_revision",
    "platform",
    "admission_revision",
    "refusal",
    "direct_tailnet",
    "shares",
    "shares_revision",
    "group",
    "event_state",
    "first_look_missed_at",
    "guest_kernel",
    "guest_router",
    "guest_fetch",
    "guest_fetch_failed",
    "guest_route",
    "guest_optional_route",
    "guest_trusts_proxy",
    "guest_retry",
    "guest_net",
    "guest_engine",
    # What the timer and `compute measure` measure, with the addresses that the user chose for it.
    "network_history",
    "network_cursor",
    "network_hours",
    "network_trials",
    "network_measurements",
    "network_evidence",
    "network_fault",
    "last_network_probe",
    "download_attempt_at",
    "download_history",
    "speed",
    "slow_cpu",
    "probe_urls",
    "download_url",
)

# What a look at this same machine by another process stores, for example by an app from before an update. A pass that
# has just ended reads it and goes on. Not in this list: the machine, its guest, their keys and what the user asked for.
OF_ANOTHER_LOOK = (
    "admission",
    "admitted_at",
    "checks",
    "checks_completed_at",
    "core_checks",
    "tool_checks",
    "routes",
    "relay_due",
    "podportal",
    "platform_key_of_last_boot",
    "platform_port22_wildcard",
    "host_setup",
    "tailnet_wish",
    "warned_deadline",
)


def _authority(row, beside=()):
    # A change outside the timer/checkpoint and independently issued proof/tickets requires a fresh decision.
    member = {k: v for k, v in row["compute"].items() if k not in PARALLEL and k not in beside}
    if isinstance(options := member.get("guest_options"), dict):
        # No command changes the way of a lease. The timer notes it once for a lease of an earlier release.
        member["guest_options"] = {k: v for k, v in options.items() if k != "via"}
    return {**row, "compute": member}


def current_observation(manager, worker, sampled, *, replacement=False, observed_grant=None, evidence=None, beside=()):
    if evidence is not None:
        replacement = isinstance(evidence.failure, compute_session.Replaced)
    current = manager.record(worker)
    states = ("running", "cleanup_pending") if replacement or (evidence and evidence.invalidates) else ("running",)
    if not (current and current.get("state") in states):
        # A concurrent writer (normally the lease timer) moved the row: retryable, not a refusal (CMP-22).
        raise LeaseRowChanged("Compute lease changed.", code="environment_unverified")
    local(manager, worker, current)
    keys = ("generation", "context", "publication", "reservation", "request", "response", "ssh")
    if not (
        all(current.get(k) == sampled.get(k) for k in ("environment_id", "environment_config_id", "draft_id"))
        and all(current["compute"].get(k) == sampled["compute"].get(k) for k in keys)
    ):
        raise LeaseRowChanged("Compute generation changed.", code="environment_unverified")
    if observed_grant is not None:
        shorten_grant(manager, worker, current, observed_grant)
    valid = (
        replacement
        or (evidence is not None and evidence.invalidates)
        or _authority(current, beside) == _authority(sampled, beside)
    )
    if not valid and evidence is not None and evidence.grant is not None:
        # A changed check fences a successful read. Its independently observed
        # shorter deadline still binds this machine at the sampled revision.
        AdmissionEvidence.partial(sampled["compute"], evidence.grant).apply(manager, worker, current)
    if not valid:
        raise LeaseRowChanged("Compute lease changed.", code="environment_unverified")
    return current


def shorten_grant(manager, worker, row, observed):
    return AdmissionEvidence.partial(row["compute"], observed).apply(manager, worker, row)


def comes_back(member):
    """The timer admits this lease again without the user: it was admitted once, and it only started again. A guest
    that a command of the user stopped waits for the user."""
    return bool(
        (member.get("admitted_at") or member.get("admission") == "admitted")
        and not member.get("guest_stopped")
        and not member.get("replaced")
        and any(member.get(key) for key in ("restart", "guest_repair_pending", "recovery_certifying"))
    )


GUEST_BACK_S = 900  # A guest that is not back by then needs the longer words.
GUEST_RESTARTS = "The guest restarts and is back in about 5 minutes. There is nothing to do."


def requested_wait(member):
    note = member.get("restart") or {}
    if note.get("requested") and comes_back(member) and not note.get("incomplete"):
        return max(0, min(GUEST_BACK_S, GUEST_BACK_S - (time.time() - note.get("at", 0))))
    return 0


def restart_words(manager, worker, exc):
    """In the first seconds after a restart of a guest, a login meets whatever is half there: a kit without an answer,
    or a record that the timer has just changed. Return the one sentence for all of it, or `exc` as it is."""
    down = reason_of(exc) == "guest_unavailable"
    restarted = isinstance(exc, compute_session.Restarted)
    if not (down or restarted or isinstance(exc, AdmissionChanged)):
        return exc
    try:
        member = manager.record(worker)["compute"]
    except (*FAILURES, TypeError, KeyError):
        return exc
    if restarted and "guest_options" not in member:
        return exc  # It says what a restart of the platform kept.
    known = member.get("restart") or member.get("guest_stopped") or member.get("replaced")
    if down and not known and "guest_options" in member and was_admitted({"compute": member}):
        return BridgeError(GUEST_RESTARTS, code="lease_restarted", details={"reason": "restarted"})
    if comes_back(member):
        said = not_admitted(manager, worker, member)
        return said if not down or str(said) == GUEST_RESTARTS else exc  # Later the fault of the kit says more.
    return exc


def not_admitted(manager, worker, member, text="Lease admission incomplete."):
    """Why there is no login now: it passes by itself, or somebody has to do something."""
    failed = [name for name, check in (member.get("checks") or {}).items() if not check.get("ok")]
    known = ("skipped_unconfigured", "container_certificate")  # As delivered, so nothing that somebody has to repair.
    failed = [name for name in failed if member["checks"][name].get("reason") not in known]
    missing = " Not passed: " + ", ".join(sorted(failed)) + "." if failed else ""
    work = manager.work_holder(worker)
    if comes_back(member):
        note = member.get("restart") or {}
        again = missing if note.get("incomplete") else ""
        text = "The machine restarted, and the lease timer admits it again. This takes minutes." + again
        if "guest_options" in member and not note.get("incomplete") and time.time() - note.get("at", 0) < GUEST_BACK_S:
            text = GUEST_RESTARTS
        details = {"reason": "restarted"}
        if remaining := requested_wait(member):
            details["guest_wait_s"] = remaining
        return BridgeError(text, code="lease_restarted", details=details)
    if member.get("guest_stopped"):
        text = "A command stopped the guest. Start it with compute guest up"
        text += "." if member.get("admitted_at") else ", then run compute up --resume."
        why = "guest_stopped"
    elif work and (work.get("repairing") or work["action"] == compute_lifecycle.ADMISSION_WORK):
        text, why = f"The lease is not admitted yet: {describe(work)}.", "admission_running"
    else:
        text, why = f"{text}{missing} Repeat it with compute up --resume.", "admission_incomplete"
    return BridgeError(text, code="environment_unverified", details={"reason": why})


def enough_time(row, grant):
    now = time.time()
    if grant > now + compute_lifecycle.checkpoint_margin(row):
        return
    renews = compute_lifecycle.is_kept(row, now) or compute_lifecycle.renewal_target(row) > grant
    require(
        False,
        "Lease is nearing expiry" + (", and the lease timer renews it." if renews else "."),
        "renewal_due" if renews else "lease_ending",
    )


def login_row(manager, worker, route="auto", *, wait=True):
    """Join the timer after a requested guest restart. Certification uses its own ticket and cannot wait on itself.

    The command itself opens the portal (usable_again). A login that names another route waits for the checks of it."""
    end = min(current_deadline() or float("inf"), time.monotonic() + GUEST_BACK_S)
    first = True
    while True:
        row = manager.record(worker)
        member = (row or {}).get("compute") or {}
        if (
            not wait
            or (row or {}).get("state") != "running"
            or serves(member, route)
            or (remaining := min(requested_wait(member), end - time.monotonic())) <= 0
        ):
            return row
        if first:
            local(manager, worker, row)
            compute_maintenance.ensure(manager.home)
            first = False
        time.sleep(min(2, remaining))


def _authorize(manager, host, purpose):
    from .registry import process as bridge_env

    worker = compute_session.resolve_handle(manager, host)
    token = bridge_env.get(compute_session.TICKET_ENV)
    row = login_row(manager, worker, wait=not token and purpose != "host-proxy")
    from .env_access import DRAFT_SETTLE_S

    state_now = (row or {}).get("state")
    # A killed `compute up` leaves the record in this state, and then nobody goes on with it.
    begins = state_now == "starting" and (
        manager.work_holder(worker) or 0 <= time.time() - row.get("created", 0) < DRAFT_SETTLE_S
    )
    require(
        state_now in ("running", "cleanup_pending"),
        "Compute lease is unavailable.",
        "lease_starting" if begins else "admission_incomplete" if state_now == "starting" else "lease_ended",
    )
    local(manager, worker, row)
    member = row["compute"]
    if member.get("replaced"):
        raise replaced_error(member)
    entry = valid_ticket(member, token)
    if entry and entry["kind"] == "export" and purpose in ("proxy", "known-host"):
        require(member.get("routes", {}).get("portal", {}).get("ok"), "No verified export portal.")
        return worker, row
    require(row["state"] == "running", "The lease has ended and is being retired.", "lease_ended")
    if purpose == "host-proxy":
        if token:
            with state(manager, worker):
                row = manager.record(worker)
                require(
                    row and row.get("state") == "running", "The lease has ended and is being retired.", "lease_ended"
                )
                member = local(manager, worker, row)
                entry = valid_ticket(member, token)
                # A program of 0.2.4 that still runs after an update gives one ticket without a binding to its check
                # and to its login, and both start this version. It counts as it did there, until it expires.
                earlier = entry and entry["kind"] == "host" and "binding" not in entry
                require(
                    entry and entry["kind"] == "host" and (earlier or entry["binding"] == host_binding(member)),
                    "Host session ticket expired or was revoked.",
                )
                require(
                    member.get("host_ssh")
                    and member.get("host_setup", {}).get("ok", True)
                    and not container_restarts(member)
                    and not member.get("replaced"),
                    "Host listener changed.",
                )
                enough_time(row, member["grant"])
                if not earlier:
                    del member["tickets"][_digest(token)]
                    manager._store(worker, row)
                return worker, row
        connect_host(manager, worker, SimpleNamespace(route="portal", as_json=True))
        current = manager.record(worker)
        require(
            current
            and current.get("state") == "running"
            and current["compute"].get("host_ssh") == member.get("host_ssh")
            and current["compute"].get("ssh", {}).get("origin") == member["ssh"].get("origin")
            and current["compute"].get("host_route", {}).get("ok")
            and not current["compute"].get("replaced"),
            "Host lease changed.",
        )
        local(manager, worker, current)
        return worker, current
    if entry and entry["kind"] == "certify" and member.get("admission") in ("certifying", "admitted"):
        return worker, row
    if not session_available(member):
        raise not_admitted(manager, worker, member)
    limit = STANDING_PROOF_S + (FRESH_LIVE_S if purpose == "known-host" else 0)
    if (entry and entry["kind"] == "session") or standing_proof(member, worker, limit):
        enough_time(row, member["grant"])
        return worker, row
    # The live proof runs outside the handle lock, so parallel stock connections (scp, rsync, several
    # channels) do not queue behind each other; only the stored outcome is fenced.
    evidence = AdmissionEvidence.read(manager, worker, row)
    current, _ = evidence.commit_read(manager, worker, row, session=True)
    return worker, current


def proof_age(member):
    return time.time() - (member.get("proof") or {}).get("wall", 0)


def standing_proof(member, worker, limit=None):
    """The timer or another login proved this machine in the last minutes, and nothing was refused since.

    Every refusal, replacement and restart that anybody observes removes the proof (AdmissionEvidence.apply)."""
    limit = STANDING_PROOF_S if limit is None else limit
    return (
        (member.get("proof") or {}).get("live") is True
        and (not member.get("restart") or bool(early_route(member)))
        and 0 <= proof_age(member) <= limit
        and recent(member, worker, time.time(), time.monotonic())
    )


def recent(member, worker, now, monotonic):
    """The last live proof is younger than PROOF_WINDOW_S and bound to this generation's identities."""
    proof_ = member.get("proof") or {}
    info = member.get("ssh") or {}
    wall = now - proof_.get("wall", 0)
    elapsed = monotonic - proof_.get("mono", 0)
    return (
        (member.get("admission") == "admitted" or early_route(member))
        and proof_.get("admission_revision", member.get("admission_revision", 0)) == member.get("admission_revision", 0)
        and proof_.get("generation") == worker
        and proof_.get("origin") == info.get("origin")
        and proof_.get("host_key") == info.get("host_key")
        and proof_.get("boot_id") == info.get("boot_id")
        and 0 <= wall <= PROOF_WINDOW_S
        and 0 <= elapsed <= PROOF_WINDOW_S
        and abs(wall - elapsed) <= 3
    )


def unavailable(exc):
    return classify_failure(exc) == Outcome.TRANSIENT


def observation_failure(errors):
    for error in errors:
        if isinstance(error, compute_session.Replaced):
            return error
    for outcome in (Outcome.REFUSED, Outcome.UNKNOWN):
        for error in errors:
            if not isinstance(error, LeaseRowChanged) and classify_failure(error) == outcome:
                return error
    return next((e for e in errors if isinstance(e, LeaseRowChanged)), errors[0] if errors else None)


def live_proof(manager, worker, row, *, container=False):
    """Ownership, attested snapshot, platform pin, lease listener, boot and host identity, portal and grant.

    The independent reads run concurrently; every one must pass. A replaced machine outranks a definitive
    rejection, which outranks an unavailable authority, so a cached proof is never used over a refusal."""
    from concurrent.futures import ThreadPoolExecutor

    from .compute_draft import lease_manifest
    from .compute_portal import host_key_pin

    member = row["compute"]
    env = row["environment_id"]
    tasks = {
        "proof": lambda: proof(manager, worker, row, running=True),
        "manifest": lambda: lease_manifest(manager, row),
        "pin": lambda: host_key_pin(manager.service, env),
        "identity": lambda: compute_session.identity(manager, row),
        "grant": lambda: compute_lifecycle.grant_deadline(manager, row),
    }
    if container:
        control = {k: v for k, v in member.items() if k != "guest_options"}
        host_row = {**row, "compute": {**control, "ssh": member["host_ssh"]}}
        tasks["identity"] = lambda: compute_session.identity(manager, host_row, worker)
    if container or member.get("routes", {}).get("portal", {}).get("ok"):
        tasks["origin"] = lambda: compute_session.origin(manager, row)
    from .asb import retry_rpc

    deadline = current_deadline()

    def read(task):
        with request_deadline(deadline) if deadline is not None else nullcontext():
            return retry_rpc(task, confirm_ambiguous_read=True)

    with ThreadPoolExecutor(len(tasks)) as pool:
        # Each read is retried on a transient service error (with the RPC layer's bounded backoff).
        futures = {name: pool.submit(read, task) for name, task in tasks.items()}
    results, errors = {}, []
    for name, future in futures.items():
        try:
            results[name] = future.result()
        except FAILURES as exc:
            errors.append(exc)
    # Every completed observation is compared before any failure is classified, so an outage elsewhere never
    # masks a replacement, a changed portal pin or origin, or a definitive refusal.
    try:
        replaced = next((e for e in errors if isinstance(e, compute_session.Replaced)), None)
        if replaced is not None:
            raise replaced
        restarted = next((e for e in errors if isinstance(e, compute_session.Restarted)), None)
        if restarted is not None:
            # A new boot can have a new platform key and portal. The admission that follows compares them again.
            refusal = observation_failure(errors)
            raise refusal if classify_failure(refusal) == Outcome.REFUSED else restarted
        down = next((e for e in errors if reason_of(e) == "guest_unavailable"), None)
        if down is not None:
            # A container that restarted has no guest and a new platform key. The timer starts the guest and compares
            # the key then, so neither it nor the portal says more here than another refusal does.
            refusal = observation_failure([e for e in errors if e is not down])
            raise refusal if refusal is not None and classify_failure(refusal) == Outcome.REFUSED else down
        if "identity" in results and not container:
            compute_session.same_machine(member, results["identity"])
        if container and "pin" in results and results["pin"] != member.get("portal_host_key"):
            raise compute_session.new_boot(manager, worker, row)
        # Without the boot beside it, another key says nothing.
        if "identity" in results and results.get("pin", member.get("portal_host_key")) != member.get("portal_host_key"):
            raise compute_session.late_key(member, results["identity"]) or BridgeError(
                "Portal SSH host key changed.", code="environment_unverified"
            )
        if "origin" in results:
            if member.get("restart") and not (member.get("ssh") or {}).get("origin"):
                raise compute_session.Restarted(
                    "The machine restarted and its portal is not open again yet. The lease timer admits it again.",
                    code="lease_restarted",
                    details={"reason": "restarted"},
                )
            require(results["origin"] == (member.get("ssh") or {}).get("origin"), "Portal changed.")
        failure = observation_failure(errors)
        if failure is not None:
            raise failure
    except FAILURES as exc:
        exc.compute_observations = results
        raise
    # Callers fence the row (local) before storing anything derived from this proof.
    return results["identity"], results["grant"]


def admit(manager, worker, row):
    """One admission pass up to R7. Never grants a session; launch() commits admission after R8."""
    member = row["compute"]
    try:
        grant = compute_lifecycle.grant_deadline(manager, row)
    except FAILURES as exc:
        record_failure(manager, worker, row, exc)
        raise
    AdmissionEvidence.partial(member, grant).apply(manager, worker, row, renew_grant=True)
    if member.get("direct_tailnet"):
        from .direct_tailnet import heal

        heal(manager, worker, row)
    uml = "guest_options" in member
    if not uml:
        with authority_check(manager, worker, row):
            compute_session.shell(manager, row, ["mkdir", "-p", "/workspace/outputs"])
        member["checkpoint_required"] = True
        manager._store(worker, row)
    # A grant that is shorter than the request is no reason to stop here: the service gives at most 6 hours at a time,
    # and the timer renews an admitted lease.
    if grant <= time.time() + compute_lifecycle.checkpoint_margin(row):
        if member.get("checkpoint_required"):
            from .compute_checkpoint import copy_outputs

            member["checkpoint"] = copy_outputs(manager, worker, row)
            manager._store(worker, row)
        return False
    notice = early_notice.get()
    step("starting the lease's SSH server" if not uml else "starting the guest")
    with authority_check(manager, worker, row):
        compute_session.setup(manager, worker, row)
        if uml:
            member["guest_stopped"] = False
            manager._store(worker, row)
            from . import compute_guest

            # The upload probe uses the home directory. Check /workspace in this existing guest call.
            drill = compute_guest.FOLDER_DRILL.decode() if notice and not member.get("admitted_at") else ""
            made = compute_guest.direct(
                manager,
                row,
                [
                    "sh",
                    "-c",
                    f"{compute_machine.OWN_WORKSPACE}; "
                    "{ test -w /workspace/outputs || sudo install -d -o agent -g agent /workspace/outputs; } && "
                    'mkdir -p "$HOME/$1" && { ! command -v tmux >/dev/null || tmux has-session -t =main 2>/dev/null || '
                    "tmux new-session -d -s main || true; } && sync" + (" && " + drill if drill else ""),
                    "_",
                    f"{compute_session.LEASE_DIR}/{worker}",
                ],
            )
            require(made.get("exit_code") == 0, "UML guest output directory unverified.")
            if drill and not compute_guest.workspace(made.get("stdout") or "").get("ok"):
                notice = None  # Wait for the full report, including workspace advice.
            member["checkpoint_required"] = True
            manager._store(worker, row)
    if member.get("admission") != "admitted":
        member["admission"] = "certifying"
    # compute proxy and known-host serve this pass's certification traffic only: its ticket never leaves this
    # process and its OpenSSH children, and it is withdrawn when the pass ends.
    token = issue(member, "certify")
    manager._store(worker, row)
    with compute_session.ticket(token), announcing(notice):
        return certification(manager, worker, row)


def owner_check(manager, worker, row):
    """R1. A transient failure is repeated here, and the last failure is raised as it is, with its own reason."""
    for attempt in range(1, R1_TRIES + 1):
        failure = []

        def failed(exc, failure=failure):
            failure.append(exc)
            record_failure(manager, worker, row, exc)

        verdict = observe(lambda: proof(manager, worker, row, running=True), on_failure=failed)
        if verdict["ok"]:
            return verdict
        if attempt == R1_TRIES or not unavailable(failure[0]):
            raise failure[0]
        time.sleep(R1_WAIT_S * attempt)


early_notice = ContextVar("compute_usable_notice", default=None)


@contextmanager
def announcing(call):
    token = early_notice.set(call)
    try:
        yield
    finally:
        early_notice.reset(token)


def usable(manager, worker, row, route, verdict, owner):
    member = row["compute"]
    if early_notice.get() is None or member.get("admitted_at") or member.get("restart") or member.get("replaced"):
        return
    if member.get("route_requested", "auto") not in ("auto", route) or early_route(member):
        return
    local(manager, worker, row)
    member["routes"] = {route: verdict}
    member["checks"] = {"R1": owner, "R2": verdict}
    manager._store(worker, row)
    evidence = AdmissionEvidence.read(manager, worker, row)
    grant = evidence.apply(manager, worker, row)
    if evidence.failure:
        raise evidence.failure
    enough_time(row, grant)
    member.update(usable_revision=member.get("admission_revision", 0), usable_route=route)
    member.setdefault("usable_at", time.time())
    manager._store(worker, row)
    report = derive(manager, worker, row)
    if report.get("state") == "usable":
        early_notice.get()(report)


# The time that a restart command may add when no login works: one login took about 6 s live (1 January 2027) and the
# start of the relay about 2 s, and certify gives one login 20 s, too.
BACK_AT_ONCE_S = 20


def usable_again(manager, worker, row, seen):
    """Let logins in again after a command of the user started the guest. `seen` is the kit's answer to that start.

    It has to be the recorded guest, proven live with its portal, and one login with the lease's key has to work on the
    pinned host key. The timer makes all other checks behind it, also the one with a wrong key, and a check that
    decides closes the lease again. False: nothing changed, and the timer does it all."""
    from concurrent.futures import ThreadPoolExecutor

    member = row["compute"]
    before = member.get("ssh") or {}
    listener = {k: seen.get(k) for k in ("port", "pid", "birth", "life")}
    if (
        not before.get("origin")
        or not member.get("usable_before_stop")  # Checks that failed before the stop have to pass first.
        or member.get("replaced")
        or member.get("route_requested", "auto") not in ("auto", "portal")
        or compute_draft.legacy_guest_relay(member)
        or None in listener.values()
        or (seen.get("machine_id"), seen.get("host_key")) != (before.get("boot_id"), before.get("host_key"))
    ):
        return False
    until = time.monotonic() + BACK_AT_ONCE_S
    admission = member.get("admission")
    try:
        with request_deadline(until):
            member["ssh"] = {**before, **listener}
            member["admission"] = "certifying"
            token = issue(member, "certify")
            manager._store(worker, row)
            # Its own copy of the record: the start of the relay stores this one meanwhile.
            sampled = manager.record(worker)
            step("checking the first login")
            with ThreadPoolExecutor(2) as pool:
                proven = pool.submit(copy_context().run, AdmissionEvidence.read, manager, worker, sampled)
                origin = pool.submit(copy_context().run, compute_session.origin, manager, sampled)
                with compute_session.ticket(token):
                    # The recorded portal. The service is asked beside it whether it is still this one.
                    compute_session.start_portal(manager, worker, row, url=before["origin"])
                    first_login(manager, worker, row, "portal", until)
                evidence = proven.result()
                require(origin.result() == before["origin"], "Portal changed.")
            if evidence.failure is not None:
                raise evidence.failure
            local(manager, worker, row)
            enough_time(row, evidence.apply(manager, worker, row))
        withdraw(member, "certify")
        member["routes"] = {"portal": {"ok": True, "reason": "verified", "at": time.time()}}
        member.update(usable_route="portal", usable_revision=member.get("admission_revision", 0))
        member["guest_repair_pending"] = True  # The timer begins its checks at its next look.
        manager._store(worker, row)
        return bool(early_route(member))
    except FAILURES:
        # The timer finds the same fault and records it, as after every other restart.
        with suppress(*FAILURES):
            local(manager, worker, row)
            withdraw(member, "certify")
            for key in ("routes", "usable_revision", "guest_repair_pending"):
                member.pop(key, None)
            member.update(ssh=before, admission=admission)
            manager._store(worker, row)
        return False


def first_routes(manager, worker, row, wrong, portal, owner):
    """If portal authentication is slow, certify the platform route independently with the same pin."""
    from concurrent.futures import ThreadPoolExecutor, as_completed, wait

    routes = {}
    prepared = observe(portal, on_failure=lambda exc: record_failure(manager, worker, row, exc))

    def check(route):
        return certify(manager, worker, manager.record(worker), route, wrong, lambda: None)

    spare = ssh_family.OptionalProbe()
    with ThreadPoolExecutor(2) as pool:
        tasks = {}
        if prepared["ok"]:
            tasks[pool.submit(copy_context().run, check, "portal")] = "portal"
        else:
            routes["portal"] = prepared

        def alternative():
            if not compute_platform.program_argv(manager.home) or spare.cancelled:
                return False
            return spare.call(check, compute_platform.ROUTE)

        def finish(task):
            route = tasks[task]
            try:
                if task.result() is False:
                    return
            except Exception as exc:
                if isinstance(exc, compute_session.Replaced) or reason_of(exc) == "wrong_client_key_accepted":
                    record_failure(manager, worker, row, exc)
                    raise
                if isinstance(exc, ssh_family.ProbeCancelled):
                    return
                routes[route] = observe(task.result, on_failure=lambda e: record_failure(manager, worker, row, e))
            else:
                if route == "portal":
                    spare.cancel()
                routes[route] = {"ok": True, "reason": "verified", "at": time.time()}
                usable(manager, worker, row, route, routes[route], owner)

        for task in wait(tasks, timeout=compute_platform.BESIDE_S).done:
            finish(task)
            del tasks[task]
        if not routes.get("portal", {}).get("ok"):
            token = compute_session._TICKET.get()
            if not valid_ticket(row["compute"], token):
                token = issue(row["compute"], "certify")
                manager._store(worker, row)
            with compute_session.ticket(token):
                tasks[pool.submit(copy_context().run, alternative)] = compute_platform.ROUTE
        for task in as_completed(tasks):
            finish(task)
    return routes


def certification(manager, worker, row):
    member = row["compute"]

    def observed_check(fn):
        return observe(fn, on_failure=lambda exc: record_failure(manager, worker, row, exc))

    step("checking the owner of the machine")
    checks = {"R1": owner_check(manager, worker, row)}

    def portal():
        if "guest_options" in member or not member["ssh"].get("origin"):
            compute_session.start_portal(manager, worker, row)

    routes = {}
    with tempfile.TemporaryDirectory() as tmp:
        wrong = Path(tmp) / "wrong"
        subprocess.run(
            [compute_keys.binary("ssh-keygen"), "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(wrong)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=20,
            **BACKGROUND,
        )
        prepare = {"portal": portal}
        if "guest_options" in member and (member.get("guest_node") or {}).get("node_sha"):
            # The existing forward can certify independently while the portal is down.
            prepare["tailnet"] = lambda: None
        first = early_notice.get() is not None and not member.get("admitted_at") and "guest_options" in member
        if first:
            step("checking the guest SSH routes")
            routes.update(first_routes(manager, worker, row, wrong, portal, checks["R1"]))
        for route in ORDER:
            if route in routes:
                continue
            if route in prepare:
                step(f"checking the {route} route")
                routes[route] = observed_check(lambda r=route: certify(manager, worker, row, r, wrong, prepare[r]))
            else:
                routes[route] = {"ok": False, "at": time.time(), "reason": "route_not_enabled"}
        available = [route for route in ORDER if routes[route]["ok"]]
        complete = bool(available) if "guest_options" in member else all(route in available for route in ENABLED)
        # The key in `wrong` has to be there for this, too.
        instead = (
            routes.get(compute_platform.ROUTE)
            if first
            else available or compute_platform.certify_instead(manager, worker, row, wrong, routes.values())
        )
        if instead and first and not instead.get("ok"):
            instead = None
        if instead and not available:
            # The portal is closed. Its fault stays in `routes`, and compute up --resume checks it again.
            available, complete, routes[compute_platform.ROUTE] = [compute_platform.ROUTE], True, instead
    checks["R2"] = dict(ok=complete, at=time.time(), reason="verified" if complete else "route_unverified")
    observed_route = member.get("guest_route")
    observed_life = (member.get("ssh") or {}).get("life")
    if complete:
        usable(manager, worker, row, available[0], routes[available[0]], checks["R1"])
        # A failed route may have revoked the ticket with which this pass began.
        token = compute_session._TICKET.get()
        if token and not valid_ticket(member, token) and available[0] == compute_platform.ROUTE:
            token = issue(member, "certify")
            manager._store(worker, row)
        with compute_session.ticket(token):
            step("checking tools, network and clock")
            checks.update(guest_checks(manager, worker, row, available[0], observe_check=observed_check))
            if "guest_options" in member:
                from .compute_guest import CONTAINER_DRILL, FOLDER_DRILL, KIT, containers, wall, workspace
                from .compute_guest_tailnet import enroll, settle

                verified_clients, inside = [], {}

                def tls():
                    # A strict guest that lost its way is still strict.
                    warp = member.get("guest_route", {}).get("way") in ("warp", "offline")
                    strict = warp and member["guest_options"].get("via") == "warp"
                    strict = strict and not member["guest_options"].get("fallback", True)
                    output = remote(
                        manager,
                        worker,
                        row,
                        available[0],
                        [
                            "sh",
                            "-s",
                            "--",
                            member.get("guest_engine", "inproc"),
                            member.get("guest_ca_sha256", ""),
                            "strict" if strict else "normal",
                        ],
                        input=FOLDER_DRILL + CONTAINER_DRILL + (KIT / "tls_drill.sh").read_bytes(),
                        timeout=300,
                    )
                    inside.update(guest_workspace=workspace(output), guest_containers=containers(output))
                    verified_clients.extend(
                        line.removeprefix("compute-tls-ok ")
                        for line in output.splitlines()
                        if line.startswith("compute-tls-ok ")
                    )
                    bad = [name for name in ("certificate", *BASE_TLS_CLIENTS) if name not in verified_clients]
                    require(not bad, "HTTPS is not proven in the guest for: " + ", ".join(bad) + ".")

                step("checking TLS clients and the tailnet")
                checks["guest_tls"] = {**advisory(observed_check)(tls), "clients": verified_clients}
                checks.update({name: seen for name, seen in inside.items() if seen})
                checks["tool_tls"] = {
                    name + "_tls": {
                        "ok": name in verified_clients,
                        "reason": "verified" if name in verified_clients else "unverified",
                    }
                    for name in ("node", "uv")
                }
                compute_record.boundary()
                # It says nothing about the lease, so its failures are not recorded there.
                checks["guest_wall"] = advisory(observe)(
                    lambda: wall(
                        manager, row, lambda argv: remote(manager, worker, row, available[0], argv, timeout=60)
                    )
                )
                compute_record.boundary()
                checks["guest_tailnet"] = observed_check(lambda: enroll(manager, worker, row, available[0]))
                with suppress(*FAILURES):
                    settle(manager, worker, row)
                if (
                    checks["guest_tailnet"]["ok"]
                    and not routes["tailnet"]["ok"]
                    and (member.get("guest_node") or {}).get("node_sha")
                ):
                    from .compute_guest_tailnet import prepare_route

                    with tempfile.TemporaryDirectory() as tmp:
                        wrong = Path(tmp) / "wrong"
                        subprocess.run(
                            [
                                compute_keys.binary("ssh-keygen"),
                                "-q",
                                "-t",
                                "ed25519",
                                "-N",
                                "",
                                "-C",
                                "",
                                "-f",
                                str(wrong),
                            ],
                            capture_output=True,
                            check=True,
                            timeout=20,
                            **BACKGROUND,
                        )
                        routes["tailnet"] = observed_check(
                            lambda: certify(
                                manager,
                                worker,
                                row,
                                "tailnet",
                                wrong,
                                lambda: prepare_route(manager, worker, row, available[0]),
                            )
                        )
    else:
        checks.update({f"R{i}": dict(ok=False, at=time.time(), reason="no_verified_route") for i in range(3, 8)})
    if routes.get("tailnet", {}).get("ok") and member.get("route_requested") == "tailnet":
        usable(manager, worker, row, "tailnet", routes["tailnet"], checks["R1"])
    if member.get("direct_tailnet"):
        from .direct_tailnet import observe as observe_road

        observe_road(manager, worker, row, first=True)
    local(manager, worker, row)
    observed_tls = checks.pop("tls", None)
    if (
        observed_tls
        and member.get("guest_route") == observed_route
        and (member.get("ssh") or {}).get("life") == observed_life
    ):
        member["tls"] = observed_tls
    member["core_checks"], member["tool_checks"] = check_groups(member, checks)
    member.update(routes=routes, checks=checks, checks_completed_at=time.time())
    manager._store(worker, row)
    return True


def tick_wait(manager):
    return R8_WAIT_S + TIMER_FRESH_PER_LEASE_S * (timer_leases(manager) - 1)


REPEAT_LIMIT_S = 1800


def awaiting_commit(manager, member, now):
    """A pass of the restarted machine waits for the timer's tick and its commit. Do not repeat it yet. A pass that
    ended incomplete doubles the wait, up to REPEAT_LIMIT_S: each one takes minutes and holds the work lock."""
    done = member.get("checks_completed_at", 0)
    wait = tick_wait(manager) + 60
    incomplete = member["restart"].get("incomplete", 0)
    if incomplete > 1:
        wait = max(wait, min(REPEAT_LIMIT_S, wait * 2 ** min(incomplete - 1, 10)))
    return done > member["restart"]["at"] and 0 <= now - done <= wait


def wait_for_timer(manager, worker, timer):
    """R8 needs a profile-timer tick after the checks completed. Returns the row, or None when fenced."""
    until = time.monotonic() + tick_wait(manager)
    while True:
        current = manager.record(worker)
        if not current or current.get("state") != "running" or current["compute"].get("generation") != worker:
            return None
        if lease_timer_check(manager, worker, current)["ok"] or time.monotonic() >= until:
            return current
        if timer is not None and timer.poll() not in (None, 0):
            return current
        time.sleep(1)


def still_passed(member, before):
    """If the checks of a start stand although the revision moved on. A program from before an update does not know the
    guest kit of this one. It takes that for a refusal and leaves no note of it. Then nothing is known against the
    machine, and the live proof of the commit decides. A refusal of this version has a note."""
    if (member.get("refusal") or {}).get("revision", 0) > before.get("admission_revision", 0):
        return False

    def passed(record):
        checks = {key: check for key, check in record.get("checks", {}).items() if key != "R8"}
        return checks, *(record.get(key) for key in ("routes", "checks_completed_at", "restart", "replaced"))

    return member.get("admission") in (before.get("admission"), "admitted") and passed(member) == passed(before)


def commit(manager, worker, before):
    """Admit the generation only with a complete core pass and a current profile timer."""
    row = current_observation(manager, worker, before, beside=OF_ANOTHER_LOOK)
    member = row["compute"]
    same = member.get("admission_revision", 0) == before["compute"].get("admission_revision", 0)
    if not same and member.get("replaced"):
        raise replaced_error(member)
    if not same and not still_passed(member, before["compute"]):
        raise StartOvertaken("Compute admission changed.", code="environment_unverified")
    checks = {k: v for k, v in member.get("checks", {}).items() if k != "R8"}
    r8 = lease_timer_check(manager, worker, row)
    passed = all(checks.get(key, {}).get("ok") for key in core_names(member) if key != "R8") and r8["ok"]
    guest_passed = guest_checks_pass(member, checks)
    if member.get("admission") != "admitted":
        # After a restart, a node that is not back yet must not lock the way through the portal (#160).
        guest_passed = guest_passed or tailnet_down(member, checks)
    passed = passed and guest_passed
    if passed:
        # The live proof fences the stored row, so nothing is changed in memory before it returns.
        evidence = AdmissionEvidence.read(manager, worker, row)
        evidence.apply(manager, worker, row)
        if evidence.failure is not None:
            raise evidence.failure
        member["admission"] = "admitted"
        member.setdefault("admitted_at", time.time())
        note = member.pop("restart", None)
        if note and note.get("changed") != ["platform_key"]:  # A key that came late is no restart.
            compute_session.count_restart(member, note["at"], note.get("reason"), bool(note.get("container")))
    elif not guest_passed:
        # The route probes ran in place of the guest checks if no route survived.
        if not checks.get("R2", {}).get("ok") and "guest_tailnet" not in checks:
            observations = [r for r in member.get("routes", {}).values() if r.get("reason") != "route_not_enabled"]
        else:
            observations = [checks.get("guest_tailnet", {})]
        failed = [r for r in observations if not r.get("ok") and r.get("reason") != "skipped_unconfigured"]
        if not failed or any(r.get("error_class") != Outcome.TRANSIENT.value for r in failed):
            # Older receipts and inconsistent enrollment bindings have no classified observation.
            if member.get("admission") == "admitted" and (not failed or any("error_class" not in r for r in failed)):
                exc = ConfirmedRefusal(
                    "Guest admission incomplete.",
                    code="environment_unverified",
                    details={"reason": "guest_admission_incomplete"},
                )
                record_failure(manager, worker, row, exc)
            member["admission"] = "incomplete"
    elif member.get("admission") != "admitted":
        member["admission"] = "incomplete"
    if note := member.get("restart"):
        member["restart"] = {**note, "incomplete": note.get("incomplete", 0) + 1}
    member.pop("recovery_certifying", None)
    withdraw(member, "certify")
    member["checks"] = {**checks, "R8": r8}
    member["core_checks"], member["tool_checks"] = check_groups(member, member["checks"])
    if member.get("usable_at") or member.get("usable_route"):
        failed = [
            key
            for key in (*core_names(member), *advice_names(member), "guest_tailnet")
            if key in member["checks"]
            and member["checks"][key].get("ok") is False
            and member["checks"][key].get("reason") != "skipped_unconfigured"
        ]
        if not member["routes"].get("portal", {}).get("ok"):
            failed.append("portal")
        if failed:
            member["failed_checks"] = failed
        else:
            member.pop("failed_checks", None)
        requested = member.get("route_requested", "auto")
        if (
            member.get("usable_at")
            and passed
            and guest_checks_pass(member, checks)
            and member["routes"].get("portal", {}).get("ok")
            and (requested == "auto" or member["routes"].get(requested, {}).get("ok"))
        ):
            member.setdefault("ready_at", time.time())
        member.pop("usable_revision", None)
    manager._store(worker, row)
    return row


def commit_beside_others(manager, worker, before, timer):
    """`commit`, again if another process stored something in between. The pass before it took minutes. A machine, a
    guest, an end or a replacement that changed is refused each time, and a refusal of this version at once."""
    for attempt in range(1, compute_lifecycle.ROW_CHANGE_TRIES + 1):
        seen = (manager.record(worker) or before)["compute"].get("checks_completed_at")
        if seen != before["compute"].get("checks_completed_at"):
            wait_for_timer(manager, worker, timer)  # Newer checks need a visit after them, too.
        try:
            row = commit(manager, worker, before)
            if row["compute"].get("checks_completed_at") != seen:  # Stored while the last proof ran.
                row = wait_for_timer(manager, worker, timer) or row
            return row
        except LeaseRowChanged as exc:
            if isinstance(exc, StartOvertaken) or attempt == compute_lifecycle.ROW_CHANGE_TRIES:
                raise
        time.sleep(0.2 * attempt)


def end_certification(manager, worker):
    """Withdraw a certification ticket left by an interrupted pass (best effort; the token died with it)."""
    try:
        with state(manager, worker):
            row = manager.record(worker)
            if row and any(v.get("kind") == "certify" for v in (row["compute"].get("tickets") or {}).values()):
                local(manager, worker, row)
                withdraw(row["compute"], "certify")
                manager._store(worker, row)
    except FAILURES:
        pass


def was_admitted(row):
    """Somebody could work on this machine already, so nobody is told to end it."""
    member = row.get("compute") or {}
    return bool(member.get("admitted_at")) or member.get("admission") == "admitted"


def recovery(manager, worker, reason):
    """The next action for a handled failure, chosen from the lease's current local state."""
    pre = prefix(manager)
    row = manager.record(worker) if worker else None
    if worker is None or row is None:
        return pre + ["list"]
    if compute_draft.other_build(row):
        return None  # Its owner supplies the commands for this lease schema.
    if reason in ("environment_replaced", compute_session.NEW_DISK) or (row.get("compute") or {}).get("replaced"):
        return pre + ["down", worker]
    if row.get("state") == "running" and (row.get("compute") or {}).get("guest_stopped"):
        return pre + ["guest", "up", worker]
    if reason == "lease_restarted" and requested_wait(row.get("compute") or {}):
        return None
    if reason == "command_too_long":  # The same start would fail again.
        return pre + ["status" if was_admitted(row) else "down", worker]
    if row.get("state") == "running":
        return pre + ["up", "--resume", worker]
    if row.get("state") == "cleanup_pending":
        return pre + ["reap", worker]
    return pre + ["down", worker]


def start_time(guest):
    """How long a start usually takes, in minutes, from the request to READY (measured 2026-12-26, a guest 2026-12-27:
    310 to 530 s)."""
    return "5 to 9" if guest else "4 to 6"


def build_recovery(manager, name):
    """The command that goes on with an image that was not finished. The container of a build is no lease, so `compute
    reap` refuses it, and this command ends it, too."""
    from .cloud_worker_env import _pending_record, _snapshot_pending
    from .install_mcp import launcher_command

    journal = _snapshot_pending(manager.home, name)
    made = _pending_record(journal).get("config") or not journal.exists()  # Bound as soon as the service has made it.
    base = [launcher_command(), "--codex-home", str(manager.home.resolve()), "configuration"]
    return [*base, "update" if made else "create", "--compute-configuration", name, "--json"]


def allocation_recovery(manager, name):
    """The exact configuration action for a refused allocation (create, or the offered guarded update)."""
    from .cloud_worker_env import CloudEnvConfigError, cloudenv_command
    from .compute_guest_bake import requested
    from .install_mcp import launcher_command

    base = [launcher_command(), "--codex-home", str(manager.home.resolve()), "configuration"]
    try:
        with requested(SimpleNamespace(configuration_action="verify", config_name=name)):
            report, _ = cloudenv_command(manager.asb, manager.home, "verify", config_name=name)
    except Exception as exc:
        outcome = classify_failure(exc)
        action = "create" if outcome != Outcome.TRANSIENT and isinstance(exc, CloudEnvConfigError) else "verify"
        return base + [action, "--compute-configuration", name, "--json"]
    argv = report.get("next_argv") or base + ["verify", "--compute-configuration", name]
    return argv if "--json" in argv else [*argv, "--json"]


ADMIT_WAITS = (5, 20)


def momentary_pass(member):
    """Why the pass that just ended is worth another one: every check that failed met a fault of the moment."""
    checks = member.get("checks", {})
    failed = [checks[k] for k in core_names(member) if k != "R8" and k in checks and not checks[k].get("ok")]
    if checks.get("R2") in failed:
        # The routes say why the login failed. The checks behind it did not run.
        failed = [r for r in member.get("routes", {}).values() if not r.get("ok") and "error_class" in r]
    if failed and all(check.get("error_class") == Outcome.TRANSIENT.value for check in failed):
        return failed[0].get("detail") or failed[0].get("reason")
    return None


def admit_steadily(manager, worker, row):
    """`admit`, again on the same machine after a fault of the moment, at most len(ADMIT_WAITS) times."""
    for attempt, pause in enumerate((*ADMIT_WAITS, None), 2):
        try:
            comes_back = compute_platform.PORTAL_COMES_BACK.set(pause is not None)
            try:
                checked = admit(manager, worker, row)
            finally:
                compute_platform.PORTAL_COMES_BACK.reset(comes_back)
            why = momentary_pass(row["compute"]) if checked and row["compute"].get("admission") != "admitted" else None
            if why is None or pause is None:
                return checked
        except FAILURES as exc:
            if pause is None or not compute_repeat.momentary(exc):
                if attempt > 2:
                    exc.compute_tries = attempt - 1
                raise
            why = compute_repeat.cause_text(exc)
        end_certification(manager, worker)
        total = len(ADMIT_WAITS) + 1
        compute_repeat.tell(f"The checks stopped ({why}). Trying again in {pause} s ({attempt} of {total})")
        time.sleep(pause)
        row = manager.record(worker)
        require(row and row.get("state") == "running", "Compute lease is unavailable.")
        check_row(manager, worker, row)


def fenced(manager, worker):
    out = compute_lifecycle.result(manager.home, worker, state="refused", reason="lease_fenced")
    out.update(ssh_argv=None, attach_argv=None, next_argv=recovery(manager, worker, "lease_fenced"))
    return out


LEASE_CHANGED_RETRY_S = 15
ADMISSION_CHANGED = "admission_changed"
JOIN_S = 2700  # As long as the timer's own repair may take.
OTHER_BUILD_S = compute_maintenance.HAND_OVER_S + compute_maintenance.SUCCESSOR_S
FIRST_TICK_S = 20
# One visit of the timer can come first. It is bounded, and `up` never gives up a machine that it just allocated.
ADMISSION_WAIT_S = compute_maintenance.VISIT_BUDGET_S + 30


def login_refusal(manager, worker):
    """Why a login would be refused now, by the same proof, or None. An outage of the service is no refusal."""
    for attempt in range(compute_lifecycle.ROW_CHANGE_TRIES):
        try:
            prove(manager, worker, manager.record(worker))
            return None
        except FAILURES as exc:
            if not isinstance(exc, LeaseRowChanged):
                return None if unavailable(exc) else exc
            refusal = exc
        time.sleep(0.2 * (attempt + 1))
    return refusal


def resume(manager, worker, args, kept, say):
    """`up --resume` beside other work. A report for an admitted lease or a joined repair; None to certify here."""
    from .cloud_worker_env import compute_config_name
    from .compute_draft import other_build
    from .compute_maintenance import ensure

    until = time.monotonic() + JOIN_S
    old_until = None
    said = None
    joined = False
    while True:
        row = manager.record(worker)
        if (
            row is None
            or other_build(row)
            or row.get("state") != "running"
            or "admission" not in row["compute"]
            or not compute_config_name((row["compute"].get("publication") or {}).get("name"))
        ):
            return None  # The caller refuses these with their own reasons.
        if kept is not None:
            compute_lifecycle.keep(manager, worker, request=kept)
            kept = None
        member = row["compute"]
        if member.get("replaced"):
            raise replaced_error(member)
        work = manager.work_holder(worker)
        unfinished = member.get("restart") or member.get("guest_repair_pending")
        joining = (
            getattr(manager, "tailscale_credential_file", None)
            and "guest_options" in member
            and not member.get("guest_node")
        )
        if session_admitted(member) and not joining and not unfinished and not compute_platform.certified_alone(member):
            started = ensure(manager.home) == "started"
            refusal = login_refusal(manager, worker)
            report, code = compute_lifecycle.command(manager, "status", worker)
            if started and report.get("reason") in ("lease_timer_down", "readiness_stale"):
                first = time.monotonic() + FIRST_TICK_S
                while not lease_timer_check(manager, worker, manager.record(worker) or row)["ok"]:
                    if time.monotonic() >= first:
                        break
                    time.sleep(1)
                report, code = compute_lifecycle.command(manager, "status", worker)
            if refusal is None and (
                report.get("ssh_argv") or (report.get("error_class") == Outcome.TRANSIENT.value and not work)
            ):
                # Admitted and proven now, or the service gives no answer: a new certification helps neither.
                failing = [k for k, c in report["core_checks"].items() if not c.get("ok") and k != "R8"]
                if not failing or not report.get("ssh_argv"):
                    return report, code
        if work is None or not (work.get("repairing") or work["action"] == compute_lifecycle.CHECK_WORK):
            if joined and not work:
                joined = False
                continue  # The repair that was joined has ended. Look at its result first.
            return None
        joined = True
        if time.monotonic() >= until:
            raise lease_busy(SimpleNamespace(work=work))
        if other_program(work):
            old_until = old_until or time.monotonic() + OTHER_BUILD_S
            if time.monotonic() >= old_until:
                way_out = (
                    "A timer from before an update ends by itself within minutes, and this one did not. End process "
                    f"{work['pid']}, then repeat the command."
                    if work.get("timer")
                    else "It is a command or an app, not the lease timer. Let it finish, or end it where it runs."
                )
                raise BridgeError(
                    f"The lease is busy: {describe(work)}. {way_out}",
                    code="lease_busy",
                    details={"reason": "lease_busy", "retry_after_s": 60},
                )
        if (text := describe(work)) != said:
            said = text
            say("joined: " + text)
        time.sleep(1)


def new_name(manager, args):
    """The name of a new lease: `compute up NAME` and `--name NAME` mean the same. A taken one is refused here,
    before anything is allocated, and again under the lock that stores the lease (env_access._claim)."""
    from .env_access import free_ended, taken_name

    given = [value for value in (getattr(args, "lease_name", None), getattr(args, "name", None)) if value is not None]
    if not given:
        return None
    name = compute_session.lease_name(*given)
    if sys.platform == "win32" and len(name) == 1 and (say := getattr(args, "progress", None)):
        say(f"Use {name}.dbr:/path with compute copy to distinguish the lease from a Windows drive.")
    if args.resume is None and (refusal := taken_name(manager.home, name, manager.records(errors={}))):
        # The name of yesterday's lease is free as soon as that lease has ended, not when the timer notices.
        free_ended(manager, only=refusal.details["holder"])
        if refusal := taken_name(manager.home, name, manager.records(errors={})):
            raise refusal
    return name


def publish_names(manager):
    """Tell stock ssh which key belongs to which name. A failure costs only that convenience."""
    try:
        compute_session.write_ssh_names(manager.home, lambda: manager.records(errors={}))
    except FAILURES:
        pass


def unconfirmed_start(manager, worker):
    """A request with a lost reply is never sent again. What happens to it, for the report, or None."""
    try:
        row = manager.record(worker)
    except FAILURES:
        return None
    return unconfirmed_text(row, worker) if row and create_unconfirmed(row) else None


def own_end(manager, row):
    """When the service ends a machine that never passed its checks. The timer does not renew that one."""
    grant = row["compute"].get("grant")
    if grant is None:
        try:
            with request_deadline(time.monotonic() + 10):
                grant = compute_lifecycle.grant_deadline(manager, row)
        except FAILURES:
            return "at most 6 hours after its start"
    return "at " + compute_lifecycle.clock_text(grant)


def what_stays(manager, worker, added):
    """What a failed start leaves behind and how to end it, for the report."""
    try:
        row = manager.record(worker) if worker else None
    except FAILURES:
        row = None
    text = ""
    if row and row.get("state") == "running" and not was_admitted(row):
        member = row.get("compute") or {}
        called, config = compute_session.alias_of(member) or worker, (member.get("publication") or {}).get("name")
        place = f" and occupies the configuration {config!r}" if config else ""
        text = (
            f"The machine {called} exists{place}. It ends by itself {own_end(manager, row)}, unless it passes its "
            f"checks before. To end it now: dot_bridge compute down {called}."
        )
    if added:
        text += f" The new configuration {added!r} stays. To delete it: dot_bridge configuration delete {added!r}."
    return text.strip()


def launch(manager, args):
    """`compute up`. The next step of its report is never the command that has just failed."""
    with compute_repeat.minutes(getattr(args, "progress", None)):
        out, code = launched(manager, args)
    if out.get("handle") and (out.get("state") == "ready" or out.get("ssh_argv")):
        from .compute_hooks import run

        if warning := run(manager, "after_up", out["handle"], say=getattr(args, "progress", None)):
            out.setdefault("advice", []).append(warning)
            if warning not in (out.get("warning") or ""):
                out["warning"] = " ".join(filter(None, (out.get("warning"), warning)))
    out.setdefault("usable_seconds", None)
    out.setdefault("ready_seconds", None)
    following = out.get("next_argv") or []
    again = out.get("cause") == ADMISSION_CHANGED  # The one failure after which the same command helps.
    if code and args.resume is not None and following[-3:-1] == ["up", "--resume"] and not again:
        out["next_argv"] = [*following[:-3], "status", following[-1]]
        refused = out.get("error_class") == Outcome.REFUSED.value and out.get("state") == "refused"
        told = "compute down" in (out.get("detail") or "")
        if refused and not told and was_admitted(manager.record(following[-1]) or {}):  # For the others: what_stays.
            out["detail"] = (
                f"{(out.get('detail') or 'The lease was refused').rstrip('.')}. compute status says what the lease "
                "timer sees."
            )
    return out, code


def enrollment_credential(given, enrollment, route, direct):
    """The key file for the tailnet, or None to start without one. Refuses before anything is bought.

    With --ephemeral-tailnet (`enrollment` False) the tailnet is optional, so its key is not checked here."""
    from .tailnet_worker import TailnetConfig

    path = TailnetConfig.credential_path(given)
    asks = (("--persistent-tailnet", enrollment), ("--route tailnet", route == "tailnet"), ("--direct-tailnet", direct))
    needed = next((flag for flag, asked_for in asks if asked_for), None)
    if path is None:
        if needed:
            raise BridgeError(
                f"{needed} needs a credential. Supply --tailscale-credential-file FILE.", code="invalid_input"
            )
        return None
    if needed or enrollment is not False:
        try:
            TailnetConfig.from_env(path).credentials()
        except BridgeError as exc:
            raise BridgeError(str(exc), code="invalid_input") from exc
    return path.resolve()


def joining_options(options, enrollment, earlier_key):
    """(persistent, optional) for a guest that gets its key with `up --resume`. Without a flag, a lease that had a key
    before keeps the kind of its start, and any other one joins for good."""
    persistent = enrollment is not False
    if enrollment is None and earlier_key:
        persistent = bool(options.get("persistent"))
    return persistent, not persistent


def validate_options(args, worker, *, resumed=False):
    enrollment = getattr(args, "persistent_tailnet", None)
    # A fleet or a replacement that goes on brings the options of its own start with it.
    if resumed and not (getattr(args, "fleet", None) or getattr(args, "replacement_id", None)):
        given = ["--via"] if getattr(args, "via", None) else []
        if getattr(args, "no_fallback", False):
            given.append("--no-fallback")
        if given:
            raise BridgeError(
                f"{' and '.join(given)} cannot go with --resume: a lease keeps the route of its start. Use "
                "dot_bridge compute guest restart NAME to start its guest again, or take a new lease with "
                "dot_bridge compute up NAME and these options.",
                code="invalid_input",
            )
    if getattr(args, "plain", True):
        flags = [
            "--" + k.replace("_", "-")
            for k in ("size", "net", "ram_percent", "via")
            if getattr(args, k, None) is not None
        ]
        if getattr(args, "no_fallback", False):
            flags.append("--no-fallback")
        if enrollment is not None:
            flags.append("--persistent-tailnet" if enrollment else "--ephemeral-tailnet")
        if flags:
            raise BridgeError(f"Guest options conflict with --plain: {', '.join(flags)}.", code="invalid_input")
    adding = bool(getattr(args, "add_configuration", False))
    if adding and (worker is not None or args.config_name is not None):
        other = "--resume" if worker is not None else "--compute-configuration"
        raise BridgeError(f"--add-configuration does not go with {other}.", code="invalid_input")
    if worker is None and not getattr(args, "plain", True):
        size = getattr(args, "size", None)
        require(
            size is None or re.fullmatch(r"[1-9][0-9]*v[1-9][0-9]*g[1-9][0-9]*d", size),
            "Invalid guest size. Use a value such as 4v24g53d.",
        )
    return enrollment, adding


def launched(manager, args):
    worker = args.resume
    resumed = worker is not None  # By the caller. A repeated setup command finds its lease further down.
    if worker and not worker.removesuffix(compute_session.SUFFIX).startswith("env-"):
        try:
            worker = compute_session.resolve_handle(manager, worker)
        except BridgeError as exc:
            out = compute_lifecycle.result(manager.home, state="refused", reason=exc.code)
            out.update(error_class=classify_failure(exc).value, detail=redact_text(str(exc))[:400])
            return out, 1
    out = compute_lifecycle.result(manager.home, state="refused", reason="allocation_refused")
    name = added = None
    foreign = began = False
    say = getattr(args, "progress", None) or (lambda text: None)
    try:
        kept = None
        if (keep := getattr(args, "keep", None)) is not None:
            kept = compute_lifecycle.keep_request(None if keep is True else keep)
        from .compute_group import arrive, free_label
        from .compute_group import asked as asked_group
        from .direct_tailnet import asked

        # A named setup retry refers to the lease that recorded these script contents.
        if worker is None and (digest := getattr(args, "setup_digest", None)):
            given = [v for v in (args.lease_name, args.name) if v is not None]
            if given:
                alias = compute_session.lease_name(*given)
                rows = manager.records(errors={})
                handle = compute_session.guest_aliases(rows).get(alias)
                row = rows.get(handle, {})
                member = row.get("compute", {})
                if (
                    row.get("state") == "running"
                    and not member.get("fleet")
                    and digest in member.get("setup_requests", {})
                ):
                    args.resume = worker = handle
                    args.add_configuration = False
        alias = new_name(manager, args)
        group = getattr(args, "group", None)
        if worker is None or group:
            group = asked_group(manager.home, group)
        if group and alias and worker is None:
            free_label(manager.home, group, alias)
        enrollment, adding = validate_options(args, worker, resumed=resumed)
        if worker and (prior := manager.record(worker)) is not None and "compute" not in prior:
            out.update(
                reason="not_compute_lease",
                detail="This lease has no compute launch record. Run dot_bridge compute list to see its management command.",
                next_argv=[*prefix(manager), "list"],
            )
            return out, 1
        if worker is None:
            from .compute_checkpoint import paths

            name = selection(manager, args.config_name)
            request = {
                "session_bound": getattr(args, "session_bound", False),
                "ttl_seconds": seconds(args.ttl),
                "route": args.route,
                "outputs": paths(args.output or ["outputs"]),
            }
            direct = getattr(args, "direct_tailnet", False)
            if not getattr(args, "replacement_id", None):
                direct = asked(manager.home, direct, getattr(args, "net", None))
            if not getattr(args, "plain", True):
                given = getattr(manager, "tailscale_credential_file", None)
                path = enrollment_credential(given, enrollment, args.route, direct)
                optional = getattr(args, "enrollment_optional", enrollment is False)
                if path:
                    request["tailscale_credential_file"] = str(path)
                size = getattr(args, "size", None)
                from .compute_guest import route_settings

                request["guest_options"] = dict(
                    **route_settings(manager.home, args),
                    net=getattr(args, "net", None) or "podnet",
                    ram_percent=getattr(args, "ram_percent", None) or 80,
                    size=size,
                    persistent=bool(path) and enrollment is not False,
                    enrollment_optional=optional or path is None,
                )
            if saved_spec := getattr(args, "machine_spec", None):
                request["machine_spec"] = saved_spec
            if alias is not None:
                request["alias"] = alias
                if getattr(args, "setup_digest", None):
                    request["setup_digest"] = args.setup_digest
            if kept is not None:
                request["keep"] = kept
            if group is not None:
                request["group"] = {"name": group, "since": time.time(), "by": getattr(args, "group_by", None)}
            if fleet := getattr(args, "fleet", None):
                request["fleet"] = fleet  # Not given out yet (compute_fleet).
            if ident := getattr(args, "replacement_id", None):
                request["replacement_id"] = ident
            if direct:
                if "guest_options" not in request:
                    path = enrollment_credential(
                        getattr(manager, "tailscale_credential_file", None), enrollment, args.route, direct
                    )
                    request["tailscale_credential_file"] = str(path)
                request["direct_tailnet"] = True
            announce = getattr(args, "announce", None) or say
            guest = "guest_options" in request
            if adding:  # Building another configuration can itself take several minutes.
                compute_maintenance.before_purchase(manager.home, announce, guest=guest)
            say("allocating the machine")
            from .compute_configurations import allocate

            def begin(config):
                compute_maintenance.before_purchase(manager.home, announce, guest=guest)
                compute_repeat.phase("starting the machine", start_time("guest_options" in request))
                options = {"on_compute_claim": args.on_compute_claim} if getattr(args, "on_compute_claim", None) else {}
                return manager.start(draft=True, compute_config=config, compute_request=request, **options)

            # Somebody reads what this start waits for, and it is the only one that would take the place.
            patient = getattr(args, "progress", None) is not None and not (
                getattr(args, "more_names", None)
                or getattr(args, "fleet", None)
                or getattr(args, "replacement_id", None)
                or getattr(args, "profile_routing", False)
            )
            with compute_repeat.telling(say):
                name, allocation = allocate(
                    manager,
                    begin,
                    name=name,
                    named=args.config_name is not None,
                    adding=adding,
                    say=say,
                    patient=patient,
                )
            worker = allocation["worker"]
            added = name if allocation.get("configuration_added") else None
            if alias is not None:
                publish_names(manager)
        from .compute_maintenance import spawn

        if args.resume is not None and ((manager.record(worker) or {}).get("compute") or {}).get("replaced"):
            raise replaced_error(manager.record(worker)["compute"])  # Before anything is set up for it on this PC.
        if (hook := getattr(args, "on_lease", None)) is not None and manager.record(worker) is not None:
            try:
                hook()
            except FAILURES as exc:  # The machine is there. What this PC arranges beside it never ends its start.
                say(
                    f"The lease timer was not registered with the system. {told(exc, 'registering the lease timer', worker)}"
                )
        if getattr(args, "screen_host", False):
            candidate = manager.record(worker)
            if (
                candidate
                and candidate["state"] == "running"
                and candidate["compute"].get("fleet") == args.fleet
                and "guest_options" in candidate["compute"]
                and not was_admitted(candidate)
            ):
                spawn(manager.home)
                return {"state": "allocated", "handle": worker}, 0
        if args.resume is not None:
            compute_repeat.phase(
                "starting the machine",
                start_time("guest_options" in ((manager.record(worker) or {}).get("compute") or {})),
            )
            joined = resume(manager, worker, args, kept, say)
            if joined is not None:
                if group and not joined[1]:
                    arrive(manager, worker, group, say, joined[0])
                return joined
            member = (manager.record(worker) or {}).get("compute") or {}
            if "guest_options" in member:
                called = compute_session.alias_of(member) or worker
                compute_maintenance.before_purchase(manager.home, say, resumed=called)
        with (
            compute_lifecycle.warn_during_command(manager, worker),
            operation(manager, worker, ADMISSION_WAIT_S, compute_lifecycle.ADMISSION_WORK),
        ):
            began = True
            step("starting", repairing=True)
            row = manager.record(worker)
            require(row and row.get("state") == "running", "Compute lease is unavailable.")
            check_row(manager, worker, row)
            require("admission" in row["compute"], "Lease has no compute launch request.")
            if getattr(args, "screen_host", None) is False:
                require(
                    row["compute"].get("fleet") == args.fleet and not row["compute"].get("fleet_ending"),
                    "This host no longer belongs to the fleet. Check its lease before continuing.",
                    "lease_fenced",
                )
            if args.resume is not None:
                # Resume continues only a lease on compute's own configuration (legacy rows: down/reap only).
                from .cloud_worker_env import compute_config_name, require_compute_config

                bound = (row["compute"].get("publication") or {}).get("name")
                foreign = not compute_config_name(bound)
                require_compute_config(bound)
                require(
                    args.config_name in (None, bound), "--compute-configuration differs from the lease's configuration."
                )
                require(
                    alias in (None, compute_session.alias_of(row["compute"])),
                    "The name differs from the name of this lease.",
                )
            if row["compute"].get("replaced"):
                raise replaced_error(row["compute"])
            if (
                args.resume
                and (given := getattr(manager, "tailscale_credential_file", None))
                and "guest_options" in row["compute"]
                and not row["compute"].get("guest_node")
            ):
                member = row["compute"]
                persistent, optional = joining_options(
                    member["guest_options"], enrollment, member.get("tailscale_credential_file")
                )
                path = enrollment_credential(given, persistent, args.route, False)
                member["tailscale_credential_file"] = str(path)
                member["guest_options"].update(persistent=persistent, enrollment_optional=optional)
                manager._store(worker, row)
            timer = spawn(manager.home)

            def notice(report):
                elapsed = int(report["usable_seconds"])
                say(
                    f"USABLE {worker} after {elapsed // 60} min {elapsed % 60} s over {report['route_chosen']}. Checks go on."
                )
                if callback := getattr(args, "on_usable", None):
                    if (
                        "guest_options" in row["compute"]
                        and not row["compute"].get("tailscale_credential_file")
                        and not row["compute"].get("guest_node")
                    ):
                        say("Running without a tailnet.")
                    callback(report)

            with compute_repeat.telling(say), announcing(notice):
                checked = admit_steadily(manager, worker, row)
            before = manager.record(worker)
        if checked:
            say("checks passed; waiting for the first visit of the lease timer")
            if "guest_options" in before["compute"] and compute_maintenance.in_the_way(manager.home, worker):
                say("The lease timer that runs is of an older version. Waiting for it to hand over.")
            if wait_for_timer(manager, worker, timer) is None:
                return fenced(manager, worker), 1
            current = manager.record(worker)
            row = (
                current
                if current
                and current["compute"].get("ready_at")
                and session_admitted(current["compute"])
                and current["compute"].get("checks_completed_at") == before["compute"].get("checks_completed_at")
                and current["compute"].get("admission_revision", 0) == before["compute"].get("admission_revision", 0)
                else commit_beside_others(manager, worker, before, timer)
            )
        else:
            row = manager.record(worker)
            if row is None:
                return fenced(manager, worker), 1
        publish_names(manager)
        out = derive(manager, worker, row)
        refuses, member = None, row["compute"]
        needed = [key for key in core_names(member) if key != "R8"]
        done = [member.get("checks", {}).get(key, {}).get("ok") for key in needed]
        if "guest_options" in member and member.get("admission") != "admitted" and all(done):
            # Only the timer is missing. Another check that failed is the news, and its words stay.
            refuses = compute_maintenance.in_the_way(manager.home, out.get("name") or worker)
        if refuses:
            out.update(detail=refuses[0], next_argv=refuses[1], cause="lease_timer_incompatible")
        if out["state"] != "ready" and not out["ssh_argv"] and (stays := what_stays(manager, worker, added)):
            out["detail"] = f"{out.get('detail') or 'The checks did not pass.'} {stays}"
        if checked and (group := group or (row["compute"].get("group") or {}).get("name")):
            arrive(manager, worker, group, say, out)
        return out, int(out["state"] != "ready")
    except FAILURES as exc:
        cleanup = getattr(exc, "details", {}).get("cleanup", {})
        worker = worker or cleanup.get("worker")
        name = getattr(exc, "compute_config", name)
        added = name if getattr(exc, "configuration_added", False) else added
        reason = getattr(exc, "code", type(exc).__name__)
        if reason == "lease_busy" and exc.details.get("reason") == "lease_timer_incompatible":
            out.update(
                reason=reason,
                cause="lease_timer_incompatible",
                error_class="local_precondition",
                detail=str(exc),
                next_argv=exc.details["next_argv"],
            )
            return out, 1
        if getattr(args, "profile_routing", False) and not worker and not cleanup:
            from .compute_configurations import is_gone, is_taken

            if is_gone(exc) or is_taken(exc) or getattr(exc, "before_dispatch", False):
                out["before_dispatch"] = True
        if began:
            end_certification(manager, worker)
            current = manager.record(worker)
            if current and current["compute"].get("usable_at") and not current["compute"].get("admitted_at"):
                with state(manager, worker):
                    current = manager.record(worker)
                    if current and not current["compute"].get("admitted_at"):
                        current["compute"].update(admission="incomplete", failed_checks=[reason])
                        manager._store(worker, current)
        out.update(
            reason=reason,
            error_class=classify_failure(exc).value,
            detail=(redact_text(str(exc))[:400] or None)
            if isinstance(exc, BridgeError)
            else told(exc, (compute_record.waiting.get() or {}).get("step") or "starting the machine", worker),
            ssh_argv=None,
            attach_argv=None,
        )
        cause = (getattr(exc, "details", None) or {}).get("reason")
        if not getattr(args, "session_bound", False) and (configurations := getattr(exc, "configurations", None)):
            out["configurations"] = configurations
        if cause and cause != reason:
            out["cause"] = cause  # A code that tells this fault from others with the same reason.
        overtaken = isinstance(exc, AdmissionChanged) and worker
        if overtaken:
            row = manager.record(worker) or {}
            called = compute_session.alias_of(row.get("compute") or {}) or worker
            out["cause"] = ADMISSION_CHANGED
            out["detail"] = (
                "Compute admission changed: another program refused the machine while this start waited. "
                f"Run dot_bridge compute up --resume {called}"
            )
        if tries := getattr(exc, "compute_tries", None):
            out["detail"] = f"{(out['detail'] or reason).rstrip('.')}. Tried {tries} times."
        if args.resume is None and worker and (lost := unconfirmed_start(manager, worker)):
            out["detail"] = f"{(out['detail'] or reason).rstrip('.')}. {lost}"
            compute_maintenance.ensure_for_leases(manager)
        elif reason != "lease_busy" and (stays := what_stays(manager, worker, added)):
            out["detail"] = f"{(out['detail'] or reason).rstrip('.')}. {stays}"
        if isinstance(exc, LeaseRowChanged):
            out.update(
                error_class=Outcome.TRANSIENT.value,
                retry_after_s=LEASE_CHANGED_RETRY_S,
                detail=(out["detail"] or "Compute lease changed.")
                + ("" if overtaken else " A concurrent update changed the lease record; retry the same command."),
            )
        if reason == "lease_busy":
            out["state"] = "pending"
        if (wait := getattr(exc, "retry_after", None) or getattr(exc, "details", {}).get("retry_after_s")) is not None:
            out["retry_after_s"] = wait
        if reason == "command_too_long":
            out["error_class"] = Outcome.REFUSED.value
        if reason == "invalid_input":
            out.update(next_argv=None, error_class=Outcome.REFUSED.value)
        elif worker and foreign:
            # A lease on another configuration cannot be resumed; its cleanup stays available.
            out.update(handle=worker, next_argv=prefix(manager) + ["status" if was_admitted(row) else "down", worker])
        elif getattr(exc, "build_failed", False):
            out.update(next_argv=build_recovery(manager, name))
        elif worker:
            out.update(handle=worker, next_argv=recovery(manager, worker, reason))
        elif reason in ("compute_slot_held", "compute_name_taken", "cloud_env_busy"):
            # The configuration is fine: another lease or a pause of the bridge stands in the way.
            details = getattr(exc, "details", {})
            holder = details.get("holder")
            out.update(next_argv=prefix(manager) + (["status", holder] if holder else ["list"]))
            if cause == "publication_running":
                out.update(next_argv=[*prefix(manager)[:-1], "configuration", "list"])
            if label := details.get("label"):
                out["holder"] = label
        elif name is not None:
            out.update(next_argv=allocation_recovery(manager, name))
        else:
            out.update(next_argv=prefix(manager) + ["list"])
        if (
            reason in ("compute_slot_held", "cloud_env_capacity")
            or reason == "cloud_env_busy"
            and not worker
            and cause != "publication_running"
        ) and not getattr(args, "session_bound", False):
            from .compute_capacity import explain

            explain(manager, out)
        return out, 1


def container_restarts(member):
    """The recorded restart is that of the container and not only of its guest. The container is the way in when the
    guest is down, so a restart of the guest alone never closes it."""
    note = member.get("restart")
    if not note:
        return False
    if "guest_options" not in member:
        return True
    if note.get("container") or note.get("requested"):
        return False  # The setup has recorded the new boot of the container, or a command restarted the guest.
    return note.get("reason") != "restarted" or not set(note.get("changed", ())) <= {"listener"}


GUEST_REASONS = ("guest_unavailable", "guest_kit_changed", "guest_listener_changed", "guest_admission_incomplete")


def only_the_guest(member, exc):
    """This failure says nothing about the container around the guest."""
    if "guest_options" not in member or isinstance(exc, compute_session.Replaced):
        return False
    pin = member.get("portal_host_key")
    if (getattr(exc, "compute_observations", None) or {}).get("pin", pin) != pin:
        return False  # The container has another key too, so it restarted as well.
    if isinstance(exc, compute_session.Restarted):
        return not container_restarts({**member, "restart": exc.details})
    return reason_of(exc) in GUEST_REASONS


def end_host_proof(member):
    """A new revision, so that no copy of the record that somebody still holds brings the old proof back."""
    member.pop("host_proof", None)
    if member.get("host_ssh"):
        member["host_revision"] = member.get("host_revision", 0) + 1
    if member.get("tickets"):
        withdraw(member, "host")


def host_binding(member):
    """The machine, disk, listener and portal that one container proof covers. Nothing of the guest is in it: a guest
    that restarts gets another listener and moves the admission revision, and its container stays the same."""
    fields = ("context", "generation", "response", "reservation", "workspace_id", "host_ssh", "portal_host_key")
    fields += ("host_revision",)
    origin = (member.get("ssh") or {}).get("origin")
    return _digest(json.dumps([*(member.get(k) for k in fields), origin], sort_keys=True))


def host_observation(manager, worker, sampled):
    """The stored row, if its container is still the one of `sampled`. Other fields may have moved."""
    current = manager.record(worker)
    same = current and current.get("state") == "running"
    same = same and all(
        current.get(k) == sampled.get(k) for k in ("environment_id", "environment_config_id", "draft_id")
    )
    if not same or host_binding(current["compute"]) != host_binding(sampled["compute"]):
        raise LeaseRowChanged("Container lease changed.", code="environment_unverified")
    local(manager, worker, current)
    return current


def standing_host_proof(member):
    proof = member.get("host_proof") or {}
    if not proof or member.get("replaced") or container_restarts(member):
        return False
    if not member.get("host_setup", {}).get("ok", True):
        return False
    wall = time.time() - proof["wall"]
    elapsed = time.monotonic() - proof["mono"]
    return (
        0 <= wall <= STANDING_PROOF_S
        and 0 <= elapsed <= STANDING_PROOF_S
        and abs(wall - elapsed) <= 3
        and proof["binding"] == host_binding(member)
    )


def issue_host_ticket(member, expiry):
    token = issue(member, "host")
    entry = member["tickets"][_digest(token)]
    entry["expires"] = min(entry["expires"], expiry)
    return token


def connect_host(manager, worker, args):
    """Check the container authorities before handing one pinned login to SSH."""
    row = manager.record(worker)
    require(row and row.get("state") == "running" and args.route in ("auto", "portal"), "No container route.")
    local(manager, worker, row)
    member = row["compute"]
    if member.get("replaced"):
        raise replaced_error(member)
    if container_restarts(member):
        raise not_admitted(manager, worker, member)
    require(member.get("admitted_at") or member.get("admission") == "admitted", "Initial admission incomplete.")
    endpoint = member.get("host_ssh")
    require(endpoint and member.get("host_setup", {}).get("ok", True), "Container listener is unverified.")
    guest_key = member["ssh"].get("host_key")
    host_key = endpoint.get("host_key")
    require(not host_key or guest_key != host_key, "Container and guest SSH identities coincide.")
    binding = host_binding(member)
    standing = not args.as_json and standing_host_proof(member)
    stamp = None
    grant = member.get("grant")
    if not standing:
        with authority_check(manager, worker, row, locked=False):
            _, grant = live_proof(manager, worker, row, container=True)
        stamp = dict(binding=binding, wall=time.time(), mono=time.monotonic())
    with state(manager, worker):
        row = host_observation(manager, worker, row)
        member = row["compute"]
        if member.get("replaced"):
            raise replaced_error(member)
        if container_restarts(member) or standing and not standing_host_proof(member):
            # Seen while the proof was read, or the proof just ended. Nothing ran yet, so the login begins again.
            raise LeaseRowChanged("Container lease changed.", code="environment_unverified")
        grant = AdmissionEvidence.partial(member, grant).apply(manager, worker, row)
        snapshot = {**row, "compute": {**member, "grant": grant, "route_requested": args.route}}
        out = derive(manager, worker, snapshot, report=args.as_json)
        out.update(ssh_target="container", attach_argv=None)
        if out["reason"] == "insufficient_lifetime":
            out.update(state="refused", ssh_argv=None)
            return out, 1
        if stamp:
            member["host_proof"] = stamp
        expiry = grant - compute_lifecycle.checkpoint_margin(row)
        token = issue_host_ticket(member, expiry)
        manager._store(worker, row)

    def probe_host():
        login = compute_session.ssh(
            manager, worker, row, "portal", ["id", "-un"], host_plane=True, capture_output=True, timeout=20
        )
        require(login.returncode == 0 and login.stdout.strip() == b"agent", "Container portal login failed.")

    observation = member.get("host_route")
    if args.as_json or not (guest_key and host_key and endpoint.get("boot_id")):
        with compute_session.ticket(token):
            observation = observe(
                probe_host,
                on_failure=lambda exc: AdmissionEvidence.failed(member, exc).commit_read(manager, worker, row),
            )
        with state(manager, worker):
            row = manager.record(worker)
            require(row and row.get("state") == "running", "Container lease ended.")
            member = local(manager, worker, row)
            member.get("tickets", {}).pop(_digest(token), None)
            if observation["ok"]:
                require(standing_host_proof(member) and host_binding(member) == binding, "Container lease changed.")
            member["host_route"] = observation
            if observation["ok"] and not args.as_json:
                token = issue_host_ticket(
                    member, min(expiry, member["grant"] - compute_lifecycle.checkpoint_margin(row))
                )
            manager._store(worker, row)
        require(observation["ok"], "Container portal login failed.")
    if args.as_json:
        argv = [*prefix(manager), "ssh", worker, "--ssh-target", "container", "--route", "portal"]
        if not out["ssh_argv"]:
            out.update(state="ready", reason="ready")
        out.update(
            host_route=observation, route_requested=args.route, route_chosen="portal", ssh_argv=argv, next_argv=argv
        )
        from .podssh_login import plan

        return plan(manager, args, out)
    with compute_session.ticket(token):
        local(manager, worker, row)
        require(row.get("state") == "running" and not member.get("replaced"), "Container lease changed.")
        require(
            grant > time.time() + compute_lifecycle.checkpoint_margin(row),
            "Insufficient container lease lifetime.",
        )
        from .compute_writers import activity

        dispatched = False
        try:
            with activity(manager, worker, "SSH-container"), compute_lifecycle.warn_during_command(manager, worker):
                from .podssh_login import run

                dispatched = True
                proc = run(manager, worker, row, "portal", args, container=True) or compute_session.ssh(
                    manager,
                    worker,
                    row,
                    "portal",
                    args.remote_command,
                    host_plane=True,
                    tty=not args.remote_command and not getattr(args, "no_command", False),
                    **forwarding_options(args),
                )
        except (LeaseRowChanged, Timeout) as exc:
            if not dispatched:
                raise
            raise BridgeError(
                "Container command outcome is unknown. Check the machine before repeating it.",
                code="command_outcome_unknown",
            ) from exc
    # An exit from the remote command proves the pinned route. Never retry the command to store this observation.
    if proc.returncode == 0 or getattr(proc, "remote_exit", False):
        with suppress(BridgeError, OSError, Timeout), state(manager, worker):
            current = manager.record(worker)
            if current and current["state"] == "running":
                verified = local(manager, worker, current)
                if standing_host_proof(verified) and host_binding(verified) == binding:
                    verified["host_route"] = dict(ok=True, at=time.time(), reason="verified")
                    verified.get("tickets", {}).pop(_digest(token), None)
                    manager._store(worker, current)
    return None, proc.returncode


def forwarding_options(args):
    forwards = compute_session.forwarding(args)
    return {"forwards": forwards} if forwards else {}


LEASE_BUSY_ATTEMPTS = 3
LEASE_BUSY_WAIT_S = 5


def connect(manager, args, *, attempt=0):
    """`compute ssh|attach`. Proves the lease live beside any repair, checkpoint or timer visit. Only storing the
    result needs a lock, for a moment. Should even that be taken, the call is retried briefly and then reported
    as `lease_busy` (transient), never as the raw lock-file error (CMP-36)."""
    from .compute_rendezvous import selected

    worker = args.handle
    out = compute_lifecycle.result(manager.home, worker, state="refused", reason="unverified_lease")
    derived = None
    try:
        worker = compute_session.resolve_handle(manager, worker)
        if getattr(args, "ssh_target", "guest") == "container":
            return connect_host(manager, worker, args)
        row = login_row(manager, worker, getattr(args, "route", "auto"))
        if row is None:
            out.update(reason=NO_ACTIVE_RECORD, detail="No active compute lease.")
            return out, 1
        require(row.get("state") == "running", "Compute lease is unavailable.")
        local(manager, worker, row)
        member = row["compute"]
        if member.get("replaced"):
            raise replaced_error(member)
        if not session_available(member):
            raise not_admitted(manager, worker, member)
        # A program gets a refusal before anything runs, with its reason in the report. In a terminal the login itself
        # finds out: its ProxyCommand proves the lease again when the portal does not take it, and says why.
        # `standing`: the caller of a capture has just proven the lease (compute_share.carry).
        captured = getattr(args, "capture", None) is not None and not getattr(args, "standing", False)
        program = getattr(args, "as_json", False) or captured
        # The ProxyCommand asks again when its way does not open. The tailnet alone has none, so nobody would ask.
        ways = member.get("routes") or {}
        asks = args.route != "tailnet" and any(
            (ways.get(n) or {}).get("ok") for n in ("portal", compute_platform.ROUTE)
        )
        standing = not program and asks and standing_proof(member, worker)
        grant = member["grant"] if standing else prove(manager, worker, row)
        proven = member.get("admission_revision", 0)
        with state(manager, worker):
            row = manager.record(worker)
            local(manager, worker, row)
            member = row["compute"]
            if member.get("admission_revision", 0) != proven:
                # Somebody saw a restart or a refusal after this proof. It is no reason to let a login in any more.
                raise LeaseRowChanged("Compute lease changed.", code="environment_unverified")
            way = selected(manager.home, args.route)
            if early := early_route(member):
                require(args.route in ("auto", early), "Checks are still running. Use the certified route.")
                way = early
            bulk = not early and way in (
                "rendezvous",
                compute_platform.ROUTE,
            )  # Not certified, and prepared on connect.
            verification_route = early or ("auto" if bulk else args.route)
            snapshot = {**row, "compute": {**member, "grant": grant, "route_requested": verification_route}}
            derived = derive(manager, worker, snapshot, report=getattr(args, "as_json", False))
            out = derived
            require(out["ssh_argv"], "Insufficient lifetime or no verified SSH route.")
            token = None if args.as_json else issue(member, "session")
            if token:
                manager._store(worker, row)
        if bulk:
            if args.as_json:
                next_is_ssh = out["next_argv"] == out["ssh_argv"]
                for key in ("ssh_argv", "attach_argv"):
                    out[key] = [*out[key][:-1], way]
                if way == "rendezvous":
                    out["routes"] = {**out["routes"], way: {"ok": None, "reason": "prepare_on_connect"}}
                out.update(
                    route_requested=args.route,
                    route_chosen=way,
                    route_reason="opt_in_bulk" if way == "rendezvous" else "named",
                    next_argv=out["ssh_argv"] if next_is_ssh else out["next_argv"],
                )
                from .podssh_login import plan

                return plan(manager, args, out)
            with compute_session.ticket(token):
                return attach_or_run(manager, worker, member, grant, way, args)
        if args.as_json:
            from .podssh_login import plan

            return plan(manager, args, out)
        chosen = derived["route_chosen"]
        if not early and args.route == "auto" and chosen in ("portal", compute_platform.ROUTE):
            chosen = "auto"  # The login itself takes another way if the portal is slow or fails (`race`).
        with compute_session.ticket(token):
            return attach_or_run(manager, worker, member, grant, chosen, args)
    except FAILURES as exc:
        if derived is not None and not args.as_json:
            # The SSH error remains authoritative if reading local display details also fails.
            detail = compute_lifecycle.result(manager.home, worker)
            with suppress(Exception):
                detail = compute_lifecycle.projection(manager.home, worker, snapshot)
            out = derived = {**detail, **derived}
        reason = getattr(exc, "code", type(exc).__name__)
        if reason == "command_outcome_unknown":
            if isinstance(exc, BridgeError) and exc.details.get("reason") == "timeout":
                reason = "timeout"
            out.update(state="unknown", reason=reason, detail=str(exc), next_argv=prefix(manager) + ["status", worker])
            return out, 255
        moved = isinstance(exc, LeaseRowChanged) and not isinstance(exc, AdmissionChanged)
        if moved and derived is None and attempt + 1 < LEASE_BUSY_ATTEMPTS:
            # The timer or a repair moved the record while this proof was read. Nothing ran yet.
            return connect(manager, args, attempt=attempt + 1)
        if isinstance(exc, Timeout):
            until = current_deadline()
            if attempt + 1 < LEASE_BUSY_ATTEMPTS and (until is None or time.monotonic() + LEASE_BUSY_WAIT_S < until):
                time.sleep(LEASE_BUSY_WAIT_S)
                return connect(manager, args, attempt=attempt + 1)
            out = dict(
                out,
                state="pending",
                reason="lease_busy",
                detail=str(lease_busy(exc)),
                error_class=Outcome.TRANSIENT.value,
                retry_after_s=15,
                ssh_argv=None,
                attach_argv=None,
            )
            return out, 1
        if derived is not None and derived.get("reason") == "insufficient_lifetime":
            # derive already chose the checkpoint recovery; keep its reason and action.
            out = {**derived, "state": "refused", "ssh_argv": None, "attach_argv": None}
            return out, 1
        exc = restart_words(manager, worker, exc)
        reason = getattr(exc, "code", reason)
        out = dict(
            out,
            state="refused",
            reason=reason,
            detail=(redact_text(str(exc))[:400] or None)
            if isinstance(exc, BridgeError)
            else told(exc, "opening the session", worker),
            ssh_argv=None,
            attach_argv=None,
        )
        from .compute_disturbance import kind, login

        if key := kind(exc):
            out["service_kind"] = key
        if reason == "timeout" and (until := current_deadline()) is not None and time.monotonic() >= until:
            # A recovery lookup can need the same unreadable lease registry.
            out["next_argv"] = prefix(manager) + ["status", worker]
        elif incident := login(manager, worker, exc):
            out.update(
                state="pending",
                reason="service_unreachable",
                detail=incident["detail"],
                next_argv=None,
                disturbance=incident,
            )
        else:
            out["next_argv"] = recovery(manager, worker, reason)
        return out, 1


def ready_line(out):
    """The human line for a READY lease: handle, class, route, the SSH command and the expiry; then what to know."""
    from .owned_compute import _display_command

    command = _display_command(out["ssh_argv"])["action"]
    kind = out.get("lease_class") or "draft"
    fallback = out.get("engine_fallback")
    engine = f" | kernel fallback {fallback['preferred']} to {fallback['selected']}" if fallback else ""
    _, renewed, until = (out.get("lifetime") or "").partition(compute_lifecycle.RENEWED)
    end = f"expires {out['expires_at']}" + (f", {renewed}{until}" if renewed else "")
    line = f"READY {out['handle']} {kind} {out['route_chosen']} | {command} | {end}{engine}"
    notes = list(out.get("advice") or ())
    if (plan := out.get("allocation")) and not fallback and "disk_bytes" in plan:
        disk, most = plan["disk_bytes"], (out.get("machine") or {}).get("disk_can_grow_to_bytes") or 0
        note = f"The guest has a disk of {disk // 10**9} GB."
        if most >= disk + 5 * 10**9:
            name = out.get("name") or out["handle"]
            note += f" dot_bridge compute grow {name} SIZE makes it larger while it runs, up to {most // 10**9} GB."
        notes.append(note)
    return "\n".join([line, *(f"note: {text}" for text in notes)])


def attach_or_run(manager, worker, member, grant, route, args):
    """Fence the lease once more, then run the user's command or attach to tmux main in one SSH process."""
    current = manager.record(worker)
    require(
        current
        and current.get("state") == "running"
        and current["compute"].get("ssh") == member["ssh"]
        and current["compute"].get("admission_revision", 0) == member.get("admission_revision", 0)
        and current["compute"].get("routes") == member["routes"]
        and session_available(current["compute"])
        and not current["compute"].get("replaced"),
        "Compute session fenced.",
    )
    local(manager, worker, current)
    require(
        min(grant, current["compute"]["grant"]) > time.time() + compute_lifecycle.checkpoint_margin(current),
        "Lease is nearing expiry.",
    )
    attach = args.compute_action == "attach"
    guest = "guest_options" in member
    command = args.remote_command
    if attach:
        command = ["sh", "-c", ATTACH_PROGRAM, "_", attach_needs_tmux(guest)]
    # R2 hook (compute_calls): a caller without a terminal passes a runner in args.capture. It gets this session's
    # OpenSSH argv and environment, runs the one process with bounded memory and no inherited stdin, and the
    # finished process is left in args.completed. The CLI never sets args.capture. Both run inside the authority
    # check and the expiry warning (warnings go to stderr, never to an MCP stdout).
    capture = getattr(args, "capture", None)
    options = forwarding_options(args)
    authority = authority_check(manager, worker, current, locked=False) if route == "tailnet" else nullcontext()
    from .compute_writers import activity

    ssh_family.prepare()  # Before warn_during_command starts its background thread.
    with (
        activity(manager, worker, getattr(capture, "activity", "command") if capture is not None else "SSH"),
        authority,
        compute_lifecycle.warn_during_command(manager, worker),
    ):
        from .podssh_login import backend, run

        receipt = getattr(capture, "job_start", None)
        booked = bool(receipt) and backend(manager.home, getattr(args, "ssh_backend", None)) == "podssh"
        if booked:
            receipt.dispatch(manager, worker)
        try:
            proc = run(manager, worker, current, route, args)
        except BridgeError as exc:
            if booked and exc.code != "command_outcome_unknown":
                receipt.confirmed(manager)  # Surely nothing was sent, so no start can arrive later.
            raise
        if capture is not None:
            if proc is None:
                invocation = compute_session.ssh_invocation(manager, worker, current, route, command, **options)
                if receipt and not booked:
                    receipt.dispatch(manager, worker)
                proc = capture(*invocation)
            args.completed = proc
        else:
            tty = attach or not (command or getattr(args, "no_command", False))
            proc = proc or compute_session.ssh(manager, worker, current, route, command, tty=tty, **options)
            if guest and proc.returncode == 127 and command and command[0] in GUEST_TOOL_INSTALL:
                name = command[0]
                print(f"{name} is not in the guest. Install it there: {GUEST_TOOL_INSTALL[name]}", file=sys.stderr)
            elif proc.returncode == 127 and command and len(command) == 1 and " " in command[0].strip():
                call = f"dot_bridge compute ssh {args.handle} --"
                print(
                    "The machine took all the text after -- as the name of one program. Give separate words "
                    f"({call} ls -l /workspace) or a shell ({call} sh -c 'cd /workspace && ls').",
                    file=sys.stderr,
                )
    return None, proc.returncode
