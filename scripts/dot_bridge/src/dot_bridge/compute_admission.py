"""Readiness of one receipt-bound draft. No user command is replayed during route selection.

Admission states of a compute lease (row["compute"]["admission"]):
- allocating: the draft exists; nothing is served.
- certifying: the lease daemon runs; only compute proxy and known-host serve, for certification traffic.
- admitted: one admission pass verified all core checks. Only now are SSH and attach offered.
- incomplete: an admission pass ended with a failed check. Nothing is offered; resume admission.
A generation that was admitted once stays admitted; each session then needs a live proof (or, when the
authority is unavailable, a recent proof bound to the same generation, portal, host key and boot).
"""

import json
import re
import secrets
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path

from filelock import Timeout

from . import compute_checkpoint, compute_keys, compute_lifecycle, compute_session, compute_transport
from .cloud_env import EnvService
from .cloud_worker_env import COMPUTE_CONFIG_NAME, CloudEnvConfigError, compute_config_name, require_compute_config
from .compute_draft import DispatchAuthorityChanged, LeaseRowChanged, check_row, local, operation, proof, require
from .compute_errors import NO_ACTIVE_RECORD, ConfirmedRefusal, Outcome, classify_failure, stderr_detail
from .errors import BridgeError, redact_text
from .install_mcp import launcher_command
from .upstream import current_deadline, request_deadline

ORDER = compute_transport.ROUTES
# Routes certified by this release. The others stay in ORDER as reserved names and report route_not_enabled.
ENABLED = compute_transport.ENABLED
# Authority adapters and local ledgers may raise arbitrary Exception subclasses.
FAILURES = (Exception,)
PROOF_WINDOW_S = 300
TIMER_FRESH_S = 60
R8_WAIT_S = 75
CLOCK_SKEW_S = 5


def seconds(value):
    match = re.fullmatch(r"([1-9][0-9]{0,8})([smhd]?)", value)
    require(match, "Use a positive TTL in seconds, minutes, hours or days.")
    return int(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]


def selection(manager, name):
    """compute's own configuration: the default name, or an explicit compute name. Never a shared worker name."""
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


def advisory(observe_check):
    """An observer for what is inside a guest. A program there that is missing, changed or broken is noted and says
    nothing about the lease. Anything else, for example a refusal of the lease itself, is recorded as usual."""

    def run(fn):
        noted = {}

        def guarded():
            try:
                fn()
            except BridgeError as exc:
                if type(exc) is not BridgeError or exc.code != "environment_unverified":
                    raise
                noted.update(ok=False, at=time.time(), reason="guest_program", detail=stderr_detail(str(exc))[:200])

        verdict = observe_check(guarded)
        return noted or verdict

    return run


def prefix(manager):
    return [launcher_command(), "--codex-home", str(manager.home.resolve()), "compute"]


def remote(manager, worker, row, route, argv, check=True, **kwargs):
    """One of compute's own commands over SSH (never a user command): guarded against platform state."""
    compute_session.require_no_platform_state(*argv)
    try:
        result = compute_session.ssh(
            manager, worker, row, route, argv, capture_output=True, timeout=kwargs.pop("timeout", 100), **kwargs
        )
    except subprocess.TimeoutExpired as exc:
        detail = stderr_detail(exc.stderr)
        raise BridgeError(
            "SSH command timed out." + (" " + detail if detail else ""), code="upstream_unavailable"
        ) from exc
    if check and result.returncode:
        raise BridgeError(
            f"SSH command failed (exit {result.returncode}). " + stderr_detail(result.stderr),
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
    until = time.monotonic() + 30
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

    def echo(observation, timeout, **kwargs):
        result = compute_session.ssh(
            manager, worker, row, route, ["printf", "%s", nonce], capture_output=True, timeout=timeout, **kwargs
        )
        observation["returncode"] = result.returncode
        return result

    with phase(route, "nonce") as observation:
        result = echo(observation, 100)
        require(result.returncode == 0 and result.stdout == nonce.encode(), "SSH login failed.")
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
    with phase(route, "positive_control") as observation:
        probe = echo(observation, 30)
        require(
            probe.returncode == 0 and probe.stdout == nonce.encode(), "SSH positive control failed after rejection."
        )
    compute_session.transfer_probe(manager, worker, row, route)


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
CORE_CHECKS = tuple(f"R{i}" for i in range(1, 9))
# A guest belongs to its user. It is admitted for what it is (R1: the allocation, its host key and machine identity)
# and because its SSH server answers with our keys (R2), under a live timer (R8). What is inside it is reported, and
# never refuses it: the user may remove, upgrade or break any program there.
GUEST_CORE_CHECKS = ("R1", "R2", "R8")
GUEST_ADVICE = {"R3": "attach", "R4": "tools", "R6": "network", "R7": "sudo", "guest_tls": "tls"}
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
    return GUEST_CORE_CHECKS if "guest_options" in member else CORE_CHECKS


def check_groups(member, checks):
    guest = "guest_options" in member
    required = GUEST_CORE_CHECKS + ("guest_tailnet",) if guest else CORE_CHECKS
    core = {key: checks[key] for key in required if key in checks}
    tools = {**checks.get("R4", {}).get("tools", {}), **checks.get("R5", {}).get("tools", {})}
    if guest:
        tools.update(checks.get("tool_tls", {}))
        tools.update({name: checks[key] for key, name in GUEST_ADVICE.items() if key in checks and key != "R4"})
    return core, tools


def guest_advice(checks):
    """One plain line for each part of a guest that does not work as delivered."""
    return [
        f"{name}: {checks[key].get('detail') or checks[key].get('reason')}"
        for key, name in GUEST_ADVICE.items()
        if key in checks and not checks[key].get("ok") and checks[key].get("reason") != "no_verified_route"
    ]


def guest_checks(manager, worker, row, route, *, observe_check=observe):
    nonce = secrets.token_hex(16)

    def command(argv, **kwargs):
        return remote(manager, worker, row, route, argv, **kwargs)

    window = "=main:dbr-r3"
    guest = "guest_options" in row["compute"]
    if guest:
        observe_check = advisory(observe_check)

    def pane_shows_nonce():
        return nonce in command(["tmux", "capture-pane", "-p", "-t", window])

    def tmux():
        if guest:
            require(command(["sh", "-c", "command -v tmux || true"]), ATTACH_NEEDS_TMUX)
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

    def inventory():
        if "guest_options" in row["compute"]:
            from .compute_guest import tool_inventory

            tools.update(tool_inventory(manager, worker, row, route, R4_TOOLS + R5_TOOLS))
            return
        expected = row["compute"]["publication"]["manifest"]
        names = ",".join(R4_TOOLS + R5_TOOLS)
        port = str(compute_transport.port_number(row))
        tools.update(json.loads(command(["/usr/bin/python3", "-IB", "-c", TOOLS, expected, names, port, worker])))

    def tool_result(name):
        if not inventoried["ok"] or tools.get("manifest") is not True:
            return {"ok": False, "reason": "inventory_unverified"}
        item = tools.get("tools", {}).get(name, {})
        # Which version it is belongs to the user, in a guest as on a direct host.
        return {**item, "ok": item.get("ran") is True}

    def require_tools(names):
        require(tools.get("manifest") is True, "Snapshot manifest unverified in the SSH session.")
        bad = [name for name in names if not results[name]["ok"]]
        if guest:
            require(
                not bad, "Missing or not usable in the guest: " + ", ".join(bad) + ". The lease works without them."
            )
        require(not bad, "Tools missing, replaced or unusable: " + ",".join(bad))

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

    checks = {"R3": observe_check(tmux)}
    inventoried = observe_check(inventory)
    results = {name: tool_result(name) for name in R4_TOOLS + R5_TOOLS}
    base = GUEST_BASE_TOOLS if guest else R4_TOOLS
    for key, names, required, observer in (
        ("R4", R4_TOOLS, base, observe_check),
        ("R5", R5_TOOLS, R5_TOOLS, observe if guest else observe_check),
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


ATTACH_NEEDS_TMUX = "Attach needs tmux in the guest: sudo apt-get install tmux. compute ssh works without it."
# `compute attach` on a guest: its session can be gone after a restart, and tmux after an apt remove.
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
    import threading

    compute_session.require_no_platform_state(CLOCK_PROGRAM)
    argv, env = compute_session.ssh_invocation(manager, worker, row, route, ["sh", "-c", CLOCK_PROGRAM])
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
    timer = threading.Timer(timeout, proc.kill)
    timer.start()
    try:
        require(proc.stdout.readline().strip() == b"ready", "Guest clock session did not start.")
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
        if proc.poll() is None:
            proc.kill()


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


def timer_check(member, row, now=None):
    """R8 from current evidence only: a profile-timer tick within the last minute, after the given checks,
    and enough lifetime left for a checkpoint. A saved verdict is never inherited."""
    now = time.time() if now is None else now
    tick = (member.get("timer") or {}).get("last_tick")
    after = member.get("checks_completed_at", 0)
    if not isinstance(tick, (int, float)):
        return dict(ok=False, at=now, reason="timer_unobserved")
    if not (0 <= now - tick <= TIMER_FRESH_S and tick >= after):
        return dict(ok=False, at=now, reason="timer_stale")
    if "grant" in member and "ttl_seconds" in member:
        deadline = min(member["grant"], row["create_at"] + member["ttl_seconds"])
        if deadline <= now + compute_lifecycle.checkpoint_margin(row):
            return dict(ok=False, at=now, reason="insufficient_lifetime")
    return dict(ok=True, at=tick, reason="profile_timer")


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


def session_admitted(member):
    if member.get("admission") != "admitted":
        return False
    checks = member.get("checks", {})
    return guest_checks_pass(member, checks) or tailnet_down(member, checks)


def derive(manager, worker, row):
    member = row["compute"]
    out = compute_lifecycle.projection(manager.home, worker, row)
    checks = {k: v for k, v in member.get("checks", {}).items() if k != "R8"}
    checks["R8"] = timer_check(member, row)
    core, tools = check_groups(member, checks)
    routes = member.get("routes", {})
    requested = member["route_requested"]
    eligible = (*ENABLED, "tailnet") if (member.get("guest_node") or {}).get("node_sha") else ENABLED
    available = [r for r in ORDER if r in eligible and routes.get(r, {}).get("ok")]
    chosen = next((r for r in available if requested in ("auto", r)), None)
    pre = prefix(manager)
    out.update(
        route_requested=requested,
        route_chosen=chosen,
        checks=checks,
        core_checks=core,
        tool_checks=tools,
        routes=routes,
        route_reason="verified_order" if chosen else "no_verified_route",
        ssh_argv=None,
        attach_argv=None,
        admission=member.get("admission"),
    )
    if "guest_options" in member:
        out.update(guest_end=member.get("guest_end"), advice=guest_advice(checks))
    if member.get("replaced"):
        out.update(state="replaced", reason="environment_replaced", next_argv=pre + ["down", worker])
        return out
    if "grant" not in member:
        out.update(state="pending", reason="admission_incomplete", next_argv=pre + ["up", "--resume", worker])
        return out
    out.update(compute_lifecycle.lifetime(row["create_at"], member["ttl_seconds"], member["grant"], time.time()))
    if out["short_grant"] or out["remaining_seconds"] <= compute_lifecycle.checkpoint_margin(row):
        out.update(state="degraded", reason="insufficient_lifetime", next_argv=pre + ["checkpoint", worker])
    elif not session_admitted(member):
        # No session before one admission pass verified all core checks.
        out.update(state="degraded", reason="admission_incomplete", next_argv=pre + ["up", "--resume", worker])
    elif chosen:
        ok = (
            guest_checks_pass(member, checks)
            and all(checks.get(key, {}).get("ok") for key in core_names(member))
            and all(r in available for r in ENABLED)
        )
        out.update(
            state="ready" if ok else "degraded",
            reason="ready" if ok else "readiness_stale",
            ssh_argv=pre + ["ssh", out.get("guest_name") or worker, "--route", chosen],
            attach_argv=pre + ["attach", out.get("guest_name") or worker, "--route", chosen],
        )
        out["next_argv"] = out["ssh_argv"] if ok else pre + ["up", "--resume", worker]
    else:
        out.update(state="degraded", reason="no_verified_route", next_argv=pre + ["up", "--resume", worker])
    if out["reason"] in {"admission_incomplete", "readiness_stale", "no_verified_route"}:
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
            out.update(
                causes=causes,
                error_class=causes[0]["error_class"],
                detail=", ".join(f"{cause['check']} ({cause['detail']})" for cause in causes),
            )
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
    return compute_session.Replaced(
        "The lease machine or its SSH daemon was replaced.",
        code="environment_replaced",
        details={"reason": "replaced", "changed": (member.get("replaced") or {}).get("changed", [])},
    )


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

    @classmethod
    def failed(cls, member, exc):
        return cls.partial(member, failure=exc)

    @classmethod
    def read(cls, manager, worker, row):
        member = row["compute"]
        revision, previous = member.get("admission_revision", 0), member.get("grant")
        try:
            seen, grant = live_proof(manager, worker, row)
        except FAILURES as exc:
            return cls(revision, previous, grant=_partial_grant(exc), failure=exc)
        return cls(revision, previous, seen, grant)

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
        )

    def commit_read(self, manager, worker, sampled, *, session=False):
        """Fence a read made outside the operation lock and publish its evidence before returning."""
        shorter = self.grant is not None and self.previous_grant is not None and self.grant < self.previous_grant
        with operation(manager, worker, wait=-1 if self.invalidates or shorter else 30):
            current = current_observation(manager, worker, sampled, evidence=self)
            if not session and current["compute"].get("replaced"):
                return current, current["compute"].get("grant")
            if session:
                if self.failure is None:
                    require(session_admitted(current["compute"]), "Lease admission incomplete.")
                grant = self.for_session(manager, worker, current)
                require(
                    min(grant, current["create_at"] + current["compute"]["ttl_seconds"])
                    > time.time() + compute_lifecycle.checkpoint_margin(current),
                    "Lease is nearing expiry.",
                )
            else:
                grant = self.apply(manager, worker, current)
            return current, grant

    def commit_certification_refusal(self, manager, worker, sampled):
        """The OpenSSH parent already holds the operation lock. Serialize the refusal with
        ledger writes so even an interrupted parent cannot keep or restore the prior proof."""
        require(self.definitive, "Expected a definitive certification refusal.")
        with manager.lock.acquire(timeout=-1):
            current = current_observation(manager, worker, sampled, evidence=self)
            self.apply(manager, worker, current)

    def apply(self, manager, worker, row, *, grant_cap=None, renew_grant=False):
        """Commit under the generation lock. Replacement sticks. Refusal advances the revision;
        only a complete proof sampled at the current revision can renew it. Partial observations
        can shorten a grant, never restore a proof. A timer tick or proof nonce has no precedence."""
        local(manager, worker, row)
        member = row["compute"]
        exc = self.failure
        if member.get("replaced") and (exc is not None or self.identity is not None):
            raise replaced_error(member)
        replacement = isinstance(exc, compute_session.Replaced)
        revision = member.get("admission_revision", 0)
        require(replacement or revision == self.revision, "Compute admission changed.")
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
            stamp(member, worker, self.identity)
            member["proof"]["live"] = True
            changed = True
        elif self.invalidates:
            if replacement:
                member["replaced"] = {"at": time.time(), **exc.details}
            member["admission_revision"] = revision + 1
            member.pop("proof", None)
            member.pop("tickets", None)
            changed = True
        if changed:
            manager._store(worker, row)
        if exc is not None:
            exc.admission_recorded_for = worker
        return grant

    def for_session(self, manager, worker, row):
        grant = self.apply(manager, worker, row)
        if self.failure is not None and not (
            unavailable(self.failure) and recent(row["compute"], worker, time.time(), time.monotonic())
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
    except DispatchAuthorityChanged:
        raise  # local fencing is not an authority reply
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


def prove(manager, worker, row):
    """Compute SSH already holds the operation lock while it reads and commits its proof."""
    return AdmissionEvidence.read(manager, worker, row).for_session(manager, worker, row)


def invalidate(manager, worker, exc):
    """Record a newly reported refusal, ignoring repeat delivery of an already committed observation."""
    if unavailable(exc) or getattr(exc, "admission_recorded_for", None) == worker:
        return
    try:
        with operation(manager, worker):
            row = manager.record(worker)
            if row and isinstance(row.get("compute"), dict) and "admission" in row["compute"]:
                record_failure(manager, worker, row, exc)
    except FAILURES:
        pass


def authorize(manager, host, *, purpose):
    """The decision behind `compute proxy` and `compute known-host` (and so stock ssh, scp and rsync).

    - Never before the first full admission, except for the admission pass's own certification ticket.
    - Never for a replaced lease or after the proof was invalidated.
    - A wrapper session ticket stands for the live proof `compute ssh` just made, until that proof changes.
    - known-host also accepts the live proof its own connection's ProxyCommand made within FRESH_LIVE_S.
    - Otherwise a live proof now; a cached proof only while the authority is unavailable.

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
        except LeaseRowChanged:
            if time.monotonic() >= retry_until:
                raise
            changed = True
        except Timeout as exc:
            if time.monotonic() + LEASE_BUSY_WAIT_S >= busy_until:
                raise lease_busy() from exc
            time.sleep(LEASE_BUSY_WAIT_S)
            # The timer stores its tick as it lets go of the lock, so the next decision often samples a row that
            # changes under it: give it the usual window for that again (measured live, CMP-39).
            retry_until = min(deadline, time.monotonic() + 60)


# Stock OpenSSH has no ConnectTimeout unless the user sets one; the proxy's own setup deadline still applies.
LEASE_BUSY_BUDGET_S = 150


def lease_busy():
    return BridgeError(
        "The lease maintenance timer is working on this lease. Retry shortly.",
        code="lease_busy",
        details={"reason": "lease_busy", "retry_after_s": 15},
    )


def _authority(row):
    # A change outside the timer/checkpoint and independently issued proof/tickets requires a fresh decision.
    member = {
        k: v
        for k, v in row["compute"].items()
        if k not in ("timer", "checkpoint", "proof", "tickets", "grant", "replaced", "admission_revision")
    }
    return {**row, "compute": member}


def current_observation(manager, worker, sampled, *, replacement=False, observed_grant=None, evidence=None):
    if evidence is not None:
        replacement = isinstance(evidence.failure, compute_session.Replaced)
    current = manager.record(worker)
    states = ("running", "cleanup_pending") if replacement or (evidence and evidence.invalidates) else ("running",)
    if not (current and current.get("state") in states):
        # A concurrent writer (normally the lease timer) moved the row: retryable, not a refusal (CMP-22).
        raise LeaseRowChanged("Compute lease changed.", code="environment_unverified")
    local(manager, worker, current)
    keys = ("generation", "context", "publication", "reservation", "request", "response", "ssh")
    require(
        all(current.get(k) == sampled.get(k) for k in ("environment_id", "environment_config_id", "draft_id"))
        and all(current["compute"].get(k) == sampled["compute"].get(k) for k in keys),
        "Compute generation changed.",
    )
    if observed_grant is not None:
        shorten_grant(manager, worker, current, observed_grant)
    valid = replacement or (evidence is not None and evidence.invalidates) or _authority(current) == _authority(sampled)
    if not valid and evidence is not None and evidence.grant is not None:
        # A changed check fences a successful read. Its independently observed
        # shorter deadline still binds this machine at the sampled revision.
        AdmissionEvidence.partial(sampled["compute"], evidence.grant).apply(manager, worker, current)
    if not valid:
        raise LeaseRowChanged("Compute lease changed.", code="environment_unverified")
    return current


def shorten_grant(manager, worker, row, observed):
    return AdmissionEvidence.partial(row["compute"], observed).apply(manager, worker, row)


def _authorize(manager, host, purpose):
    from .registry import process as bridge_env

    worker = compute_session.resolve_handle(manager, host)
    token = bridge_env.get(compute_session.TICKET_ENV)
    row = manager.record(worker)
    require(row and row.get("state") in ("running", "cleanup_pending"), "Compute lease is unavailable.")
    local(manager, worker, row)
    member = row["compute"]
    if member.get("replaced"):
        raise replaced_error(member)
    entry = valid_ticket(member, token)
    if entry and entry["kind"] == "export" and purpose in ("proxy", "known-host"):
        require(member.get("routes", {}).get("portal", {}).get("ok"), "No verified export portal.")
        return worker, row
    require(row["state"] == "running", "Compute lease is unavailable.")
    if purpose == "host-proxy":
        if entry and entry["kind"] == "host":
            require(member.get("host_ssh") and member.get("host_setup", {}).get("ok", True), "Host listener changed.")
            return worker, row
        require(not token, "Host session ticket expired or was revoked.")
        from types import SimpleNamespace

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
    require(session_admitted(member), "Lease admission incomplete.")
    proof_ = member.get("proof") or {}
    if (entry and entry["kind"] == "session") or (
        purpose == "known-host"
        and proof_.get("live")
        and 0 <= time.time() - proof_.get("wall", 0) <= FRESH_LIVE_S
        and recent(member, worker, time.time(), time.monotonic())
    ):
        require(
            min(member["grant"], row["create_at"] + member["ttl_seconds"])
            > time.time() + compute_lifecycle.checkpoint_margin(row),
            "Lease is nearing expiry.",
        )
        return worker, row
    # The live proof runs outside the handle lock, so parallel stock connections (scp, rsync, several
    # channels) do not queue behind each other; only the stored outcome is fenced.
    evidence = AdmissionEvidence.read(manager, worker, row)
    current, _ = evidence.commit_read(manager, worker, row, session=True)
    return worker, current


def recent(member, worker, now, monotonic):
    """The last live proof is younger than PROOF_WINDOW_S and bound to this generation's identities."""
    proof_ = member.get("proof") or {}
    info = member.get("ssh") or {}
    wall = now - proof_.get("wall", 0)
    elapsed = monotonic - proof_.get("mono", 0)
    return (
        member.get("admission") == "admitted"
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


def live_proof(manager, worker, row):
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
    if member.get("routes", {}).get("portal", {}).get("ok"):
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
        if "identity" in results:
            compute_session.same_machine(member, results["identity"])
        if "pin" in results:
            require(member.get("portal_host_key") == results["pin"], "Portal SSH host key changed.")
        if "origin" in results:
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
    uml = "guest_options" in member
    if not uml:
        with authority_check(manager, worker, row):
            compute_session.shell(manager, row, ["mkdir", "-p", "/workspace/outputs"])
        member["checkpoint_required"] = True
        manager._store(worker, row)
    if grant < row["create_at"] + member["ttl_seconds"] or min(
        grant, row["create_at"] + member["ttl_seconds"]
    ) <= time.time() + compute_lifecycle.checkpoint_margin(row):
        if member.get("checkpoint_required"):
            member["checkpoint"] = compute_checkpoint.copy_outputs(manager, worker, row)
            manager._store(worker, row)
        return False
    with authority_check(manager, worker, row):
        compute_session.setup(manager, worker, row)
        if uml:
            member["guest_stopped"] = False
            manager._store(worker, row)
            from . import compute_guest

            made = compute_guest.direct(
                manager,
                row,
                [
                    "sh",
                    "-c",
                    "{ test -w /workspace/outputs || sudo install -d -o agent -g agent /workspace/outputs; } && "
                    'mkdir -p "$HOME/$1" && { ! command -v tmux >/dev/null || tmux has-session -t =main 2>/dev/null || '
                    "tmux new-session -d -s main || true; } && sync",
                    "_",
                    f"{compute_session.LEASE_DIR}/{worker}",
                ],
            )
            require(made.get("exit_code") == 0, "UML guest output directory unverified.")
            member["checkpoint_required"] = True
            manager._store(worker, row)
    if member.get("admission") != "admitted":
        member["admission"] = "certifying"
    # compute proxy and known-host serve this pass's certification traffic only: its ticket never leaves this
    # process and its OpenSSH children, and it is withdrawn when the pass ends.
    token = issue(member, "certify")
    manager._store(worker, row)
    with compute_session.ticket(token):
        return certification(manager, worker, row)


def certification(manager, worker, row):
    member = row["compute"]

    def observed_check(fn):
        return observe(fn, on_failure=lambda exc: record_failure(manager, worker, row, exc))

    checks = {"R1": observed_check(lambda: proof(manager, worker, row, running=True))}
    require(checks["R1"]["ok"], "Draft identity changed during setup.")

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
        )
        prepare = {"portal": portal}
        if "guest_options" in member and (member.get("guest_node") or {}).get("node_sha"):
            # The existing forward can certify independently while the portal is down.
            prepare["tailnet"] = lambda: None
        for route in ORDER:
            if route in prepare:
                routes[route] = observed_check(lambda r=route: certify(manager, worker, row, r, wrong, prepare[r]))
            else:
                routes[route] = {"ok": False, "at": time.time(), "reason": "route_not_enabled"}
    available = [route for route in ORDER if routes[route]["ok"]]
    complete = bool(available) if "guest_options" in member else all(route in available for route in ENABLED)
    checks["R2"] = dict(ok=complete, at=time.time(), reason="verified" if complete else "route_unverified")
    if complete:
        checks.update(guest_checks(manager, worker, row, available[0], observe_check=observed_check))
        if "guest_options" in member:
            from .compute_guest import KIT
            from .compute_guest_tailnet import enroll

            verified_clients = []

            def tls():
                output = remote(
                    manager,
                    worker,
                    row,
                    available[0],
                    ["sh", "-s", "--", member.get("guest_engine", "inproc"), member.get("guest_ca_sha256", "")],
                    input=(KIT / "tls_drill.sh").read_bytes(),
                    timeout=300,
                )
                verified_clients.extend(
                    line.removeprefix("compute-tls-ok ")
                    for line in output.splitlines()
                    if line.startswith("compute-tls-ok ")
                )
                bad = [name for name in ("certificate", *BASE_TLS_CLIENTS) if name not in verified_clients]
                require(not bad, "HTTPS is not proven in the guest for: " + ", ".join(bad) + ".")

            checks["guest_tls"] = {**advisory(observed_check)(tls), "clients": verified_clients}
            checks["tool_tls"] = {
                name + "_tls": {
                    "ok": name in verified_clients,
                    "reason": "verified" if name in verified_clients else "unverified",
                }
                for name in ("node", "uv")
            }
            checks["guest_tailnet"] = observed_check(lambda: enroll(manager, worker, row, available[0]))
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
    local(manager, worker, row)
    member["core_checks"], member["tool_checks"] = check_groups(member, checks)
    member.update(routes=routes, checks=checks, checks_completed_at=time.time())
    manager._store(worker, row)
    return True


def wait_for_timer(manager, worker, timer):
    """R8 needs a profile-timer tick after the checks completed. Returns the row, or None when fenced."""
    until = time.monotonic() + R8_WAIT_S
    while True:
        current = manager.record(worker)
        if not current or current.get("state") != "running" or current["compute"].get("generation") != worker:
            return None
        if timer_check(current["compute"], current)["ok"] or time.monotonic() >= until:
            return current
        if timer is not None and timer.poll() not in (None, 0):
            return current
        time.sleep(1)


def commit(manager, worker, before):
    """Admit the generation only with a complete core pass and a current profile timer."""
    row = current_observation(manager, worker, before)
    member = row["compute"]
    require(
        member.get("admission_revision", 0) == before["compute"].get("admission_revision", 0),
        "Compute admission changed.",
    )
    checks = {k: v for k, v in member.get("checks", {}).items() if k != "R8"}
    r8 = timer_check(member, row)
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
                record_failure(manager, worker, row, ConfirmedRefusal("Guest admission incomplete."))
            member["admission"] = "incomplete"
    elif member.get("admission") != "admitted":
        member["admission"] = "incomplete"
    withdraw(member, "certify")
    member["checks"] = {**checks, "R8": r8}
    member["core_checks"], member["tool_checks"] = check_groups(member, member["checks"])
    manager._store(worker, row)
    return row


def end_certification(manager, worker):
    """Withdraw a certification ticket left by an interrupted pass (best effort; the token died with it)."""
    try:
        with operation(manager, worker):
            row = manager.record(worker)
            if row and any(v.get("kind") == "certify" for v in (row["compute"].get("tickets") or {}).values()):
                local(manager, worker, row)
                withdraw(row["compute"], "certify")
                manager._store(worker, row)
    except FAILURES:
        pass


def recovery(manager, worker, reason):
    """The next action for a handled failure, chosen from the lease's current local state."""
    pre = prefix(manager)
    row = manager.record(worker) if worker else None
    if worker is None or row is None:
        return pre + ["ls"]
    if reason == "environment_replaced" or (row.get("compute") or {}).get("replaced"):
        return pre + ["down", worker]
    if row.get("state") == "running":
        return pre + ["up", "--resume", worker]
    if row.get("state") == "cleanup_pending":
        return pre + ["reap", worker]
    return pre + ["down", worker]


def allocation_recovery(manager, name):
    """The exact configuration action for a refused allocation (create, or the offered guarded update)."""
    from types import SimpleNamespace

    from .cloud_worker_env import cloudenv_command
    from .compute_guest_bake import requested

    base = [launcher_command(), "--codex-home", str(manager.home.resolve()), "cloudenv"]
    try:
        with requested(SimpleNamespace(cloudenv_verb="verify", config_name=name)):
            report, _ = cloudenv_command(manager.asb, manager.home, "verify", config_name=name)
    except Exception as exc:
        outcome = classify_failure(exc)
        action = "create" if outcome != Outcome.TRANSIENT and isinstance(exc, CloudEnvConfigError) else "verify"
        return base + [action, "--config-name", name, "--json"]
    argv = report.get("next_argv") or base + ["verify", "--config-name", name]
    return argv if "--json" in argv else [*argv, "--json"]


def fenced(manager, worker):
    out = compute_lifecycle.result(manager.home, worker, state="refused", reason="lease_fenced")
    out.update(ssh_argv=None, attach_argv=None, next_argv=recovery(manager, worker, "lease_fenced"))
    return out


LEASE_CHANGED_RETRY_S = 15


def launch(manager, args):
    worker = args.resume
    if worker and not worker.removesuffix(compute_session.SUFFIX).startswith("env-"):
        try:
            worker = compute_session.resolve_handle(manager, worker)
        except BridgeError as exc:
            out = compute_lifecycle.result(manager.home, state="refused", reason=exc.code)
            out.update(error_class=classify_failure(exc).value, detail=redact_text(str(exc))[:400])
            return out, 1
    out = compute_lifecycle.result(manager.home, state="refused", reason="allocation_refused")
    name = None
    foreign = False
    try:
        enrollment = getattr(args, "persistent_tailnet", None)
        if getattr(args, "plain", True):
            flags = [
                "--" + k.replace("_", "-")
                for k in ("size", "net", "ram_percent", "name")
                if getattr(args, k, None) is not None
            ]
            if enrollment is not None:
                flags.append("--persistent-tailnet" if enrollment else "--ephemeral-tailnet")
            if flags:
                raise BridgeError(f"Guest options conflict with --plain: {', '.join(flags)}.", code="invalid_input")
        if worker is None:
            name = selection(manager, args.config_name)
            request = {
                "session_bound": getattr(args, "session_bound", False),
                "ttl_seconds": seconds(args.ttl),
                "route": args.route,
                "outputs": compute_checkpoint.paths(args.output or ["outputs"]),
            }
            if not getattr(args, "plain", True):
                from .tailnet_worker import TailnetConfig

                path = TailnetConfig.credential_path(getattr(manager, "tailscale_credential_file", None))
                if enrollment is not False:
                    # Persistent enrollment is the default for a guest, so check the credential before any
                    # allocation whenever enrollment is required, not only for the explicit flag (CMP-32).
                    try:
                        TailnetConfig.from_env(path).credentials()
                    except BridgeError as exc:
                        raise BridgeError(
                            "Persistent guest enrollment (the default, --persistent-tailnet) requires a usable "
                            "credential. Set --tailscale-credential-file or DOT_BRIDGE_TS_CREDENTIAL_FILE, or pass "
                            "--ephemeral-tailnet to make enrollment optional.",
                            code="invalid_input",
                        ) from exc
                if path:
                    request["tailscale_credential_file"] = str(path.resolve())
                size = getattr(args, "size", None)
                require(
                    size is None or re.fullmatch(r"[1-9][0-9]*v[1-9][0-9]*g[1-9][0-9]*d", size),
                    "Invalid guest size. Use a value such as 4v24g53d.",
                )
                request["guest_options"] = dict(
                    net=getattr(args, "net", None) or "podnet",
                    ram_percent=getattr(args, "ram_percent", None) or 80,
                    size=size,
                    persistent=getattr(args, "persistent_tailnet", None) is not False,
                    enrollment_optional=getattr(args, "persistent_tailnet", None) is False,
                )
                alias = getattr(args, "name", None)
                if alias is not None:
                    require(compute_session.valid_alias(alias), "Invalid compute alias. Use a lowercase DNS label.")
                    request["guest_options"]["alias"] = alias
            allocation = manager.start(draft=True, compute_config=name, compute_request=request)
            worker = allocation["worker"]
        from .compute_maintenance import spawn

        with compute_lifecycle.warn_during_command(manager, worker), operation(manager, worker):
            row = manager.record(worker)
            require(row and row.get("state") == "running", "Compute lease is unavailable.")
            check_row(manager, worker, row)
            require("admission" in row["compute"], "Lease has no compute launch request.")
            if args.resume is not None:
                # Resume continues only a lease on compute's own configuration (legacy rows: down/reap only).
                bound = (row["compute"].get("publication") or {}).get("name")
                foreign = not compute_config_name(bound)
                require_compute_config(bound)
                require(args.config_name in (None, bound), "--config differs from the lease's configuration.")
                require(
                    getattr(args, "name", None) in (None, (row["compute"].get("guest_options") or {}).get("alias")),
                    "--name differs from the original lease alias.",
                )
            require(not row["compute"].get("replaced"), "The lease machine was replaced.")
            timer = spawn(manager.home)
            checked = admit(manager, worker, row)
            before = manager.record(worker)
        if checked:
            if wait_for_timer(manager, worker, timer) is None:
                return fenced(manager, worker), 1
            with operation(manager, worker):
                row = commit(manager, worker, before)
        else:
            row = manager.record(worker)
            if row is None:
                return fenced(manager, worker), 1
        out = derive(manager, worker, row)
        return out, int(out["state"] != "ready")
    except FAILURES as exc:
        cleanup = getattr(exc, "details", {}).get("cleanup", {})
        worker = worker or cleanup.get("worker")
        reason = getattr(exc, "code", type(exc).__name__)
        if worker and reason != "invalid_input":
            end_certification(manager, worker)
        out.update(
            reason=reason,
            error_class=classify_failure(exc).value,
            detail=redact_text(str(exc))[:400] or None,
            ssh_argv=None,
            attach_argv=None,
        )
        if isinstance(exc, LeaseRowChanged):
            out.update(
                error_class=Outcome.TRANSIENT.value,
                retry_after_s=LEASE_CHANGED_RETRY_S,
                detail=(out["detail"] or "Compute lease changed.")
                + " A concurrent update changed the lease record; retry the same command.",
            )
        if reason == "invalid_input":
            out.update(next_argv=None, error_class=Outcome.REFUSED.value)
        elif worker and foreign:
            # A lease on another configuration cannot be resumed; its cleanup stays available.
            out.update(handle=worker, next_argv=prefix(manager) + ["down", worker])
        elif worker:
            out.update(handle=worker, next_argv=recovery(manager, worker, reason))
        elif name is not None:
            out.update(next_argv=allocation_recovery(manager, name))
        else:
            out.update(next_argv=prefix(manager) + ["ls"])
        return out, 1


def connect_host(manager, worker, args):
    """Verify the host listener and actually reach it with its own SSH pin, even for a plan."""
    from .compute_draft import access

    with operation(manager, worker):
        row = manager.record(worker)
        require(row and row.get("state") == "running" and args.route in ("auto", "portal"), "No container route.")
        member = row["compute"]
        if member.get("replaced"):
            raise replaced_error(member)
        require(member.get("admitted_at") or member.get("admission") == "admitted", "Initial admission incomplete.")
        endpoint = member.get("host_ssh")
        require(
            endpoint and member.get("host_setup", {}).get("ok", True),
            "Container listener is unverified.",
        )
        with authority_check(manager, worker, row):
            access(manager, worker, row)
            control = {k: v for k, v in member.items() if k != "guest_options"}
            compute_session.identity(manager, {**row, "compute": {**control, "ssh": endpoint}}, worker)
            require(compute_session.origin(manager, row) == member["ssh"].get("origin"), "Container portal changed.")
            grant = compute_lifecycle.grant_deadline(manager, row)
        grant = AdmissionEvidence.partial(member, grant).apply(manager, worker, row)
        snapshot = {**row, "compute": {**member, "grant": grant, "route_requested": args.route}}
        out = derive(manager, worker, snapshot)
        out.update(execution_target="container", attach_argv=None)
        if out["reason"] == "insufficient_lifetime":
            out.update(state="refused", ssh_argv=None)
            return out, 1
        local(manager, worker, row)
        token = issue(member, "host")
        entry = member["tickets"][_digest(token)]
        entry["expires"] = min(
            entry["expires"],
            grant - compute_lifecycle.checkpoint_margin(row),
            row["create_at"] + member["ttl_seconds"] - compute_lifecycle.checkpoint_margin(row),
        )
        manager._store(worker, row)

        def probe_host():
            login = compute_session.ssh(
                manager, worker, row, "portal", ["id", "-un"], host_plane=True, capture_output=True, timeout=20
            )
            require(login.returncode == 0 and login.stdout.strip() == b"agent", "Container portal login failed.")

        with compute_session.ticket(token):
            observation = observe(probe_host, on_failure=lambda exc: record_failure(manager, worker, row, exc))
        local(manager, worker, row)
        member["host_route"] = observation
        if args.as_json or not observation["ok"]:
            member.get("tickets", {}).pop(_digest(token), None)
        manager._store(worker, row)
        require(observation["ok"], "Container portal login failed.")
        argv = [*prefix(manager), "ssh", worker, "--host", "--route", "portal"]
        if not out["ssh_argv"]:
            out.update(state="ready", reason="ready")
        out.update(
            host_route=observation,
            route_requested=args.route,
            route_chosen="portal",
            ssh_argv=argv,
            next_argv=argv,
        )
    if args.as_json:
        return out, 0
    with compute_session.ticket(token):
        current = manager.record(worker)
        require(current == row, "Container lease changed.")
        local(manager, worker, current)
        require(
            min(grant, current["create_at"] + member["ttl_seconds"])
            > time.time() + compute_lifecycle.checkpoint_margin(current),
            "Insufficient container lease lifetime.",
        )
        with compute_lifecycle.warn_during_command(manager, worker):
            proc = compute_session.ssh(
                manager, worker, current, "portal", args.remote_command, host_plane=True, tty=not args.remote_command
            )
    return None, proc.returncode


LEASE_BUSY_ATTEMPTS = 3
LEASE_BUSY_WAIT_S = 5


def connect(manager, args, *, attempt=0):
    """`compute ssh|attach`. The lease lock is taken before any SSH process starts, so while the lease timer
    holds it the call is retried briefly and then reported as `lease_busy` (transient), never as the raw
    lock-file error (CMP-36)."""
    from .compute_rendezvous import selected

    worker = args.handle
    out = compute_lifecycle.result(manager.home, worker, state="refused", reason="unverified_lease")
    derived = None
    try:
        worker = compute_session.resolve_handle(manager, worker)
        if getattr(args, "host", False):
            return connect_host(manager, worker, args)
        with operation(manager, worker):
            row = manager.record(worker)
            if row is None:
                out.update(reason=NO_ACTIVE_RECORD, detail="No active compute lease.")
                return out, 1
            require(row.get("state") == "running", "Compute lease is unavailable.")
            local(manager, worker, row)
            member = row["compute"]
            if member.get("replaced"):
                raise replaced_error(member)
            require(session_admitted(member), "Lease admission incomplete.")
            grant = prove(manager, worker, row)
            row = manager.record(worker)
            local(manager, worker, row)
            member = row["compute"]
            bulk = selected(manager.home, args.route) == "rendezvous"
            verification_route = "auto" if bulk else args.route
            snapshot = {**row, "compute": {**member, "grant": grant, "route_requested": verification_route}}
            derived = derive(manager, worker, snapshot)
            out = derived
            require(out["ssh_argv"], "Insufficient lifetime or no verified SSH route.")
            token = None if args.as_json else issue(member, "session")
            if token:
                manager._store(worker, row)
        if bulk:
            if args.as_json:
                next_is_ssh = out["next_argv"] == out["ssh_argv"]
                for key in ("ssh_argv", "attach_argv"):
                    out[key] = [*out[key][:-1], "rendezvous"]
                out.update(
                    route_requested=args.route,
                    route_chosen="rendezvous",
                    route_reason="opt_in_bulk",
                    routes={**out["routes"], "rendezvous": {"ok": None, "reason": "prepare_on_connect"}},
                    next_argv=out["ssh_argv"] if next_is_ssh else out["next_argv"],
                )
                return out, 0
            with compute_session.ticket(token):
                return attach_or_run(manager, worker, member, grant, "rendezvous", args)
        if args.as_json:
            return out, 0
        chosen = derived["route_chosen"]
        with compute_session.ticket(token):
            if (
                not getattr(args, "host", False)
                and args.route == "auto"
                and chosen == "portal"
                and (member.get("routes", {}).get("tailnet") or {}).get("ok")
            ):
                try:
                    with authority_check(manager, worker, row, locked=False):
                        probe = compute_session.ssh(
                            manager, worker, row, chosen, ["true"], timeout=20, capture_output=True
                        )
                        if probe.returncode == 255 and any(
                            text in probe.stderr.lower()
                            for text in (b"connection timed out", b"connection refused", b"connection reset")
                        ):
                            raise ConnectionError("Portal preflight unavailable.")
                        require(probe.returncode == 0, "Portal preflight refused.")
                except FAILURES as exc:
                    if not unavailable(exc):
                        raise
                    chosen = "tailnet"
            return attach_or_run(manager, worker, member, grant, chosen, args)
    except FAILURES as exc:
        reason = getattr(exc, "code", type(exc).__name__)
        if isinstance(exc, Timeout):
            if attempt + 1 < LEASE_BUSY_ATTEMPTS:
                time.sleep(LEASE_BUSY_WAIT_S)
                return connect(manager, args, attempt=attempt + 1)
            out = dict(
                out,
                state="pending",
                reason="lease_busy",
                detail="The lease maintenance timer is working on this lease. Retry shortly.",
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
        out = dict(
            out,
            state="refused",
            reason=reason,
            detail=redact_text(str(exc))[:400] or None,
            ssh_argv=None,
            attach_argv=None,
        )
        out["next_argv"] = recovery(manager, worker, reason)
        return out, 1


def ready_line(out):
    """The human line for a READY lease: handle, class, route, the SSH command and the expiry; then what to know."""
    from .owned_compute import _display_command

    command = _display_command(out["ssh_argv"])["action"]
    kind = out.get("class") or "dot_draft"
    fallback = out.get("engine_fallback")
    engine = f" | kernel fallback {fallback['preferred']} to {fallback['selected']}" if fallback else ""
    line = f"READY {out['handle']} {kind} {out['route_chosen']} | {command} | expires {out['expires_at']}{engine}"
    return "\n".join([line, *(f"note: {text}" for text in out.get("advice") or ())])


def attach_or_run(manager, worker, member, grant, route, args):
    """Fence the lease once more, then run the user's command or attach to tmux main in one SSH process."""
    current = manager.record(worker)
    require(
        current
        and current.get("state") == "running"
        and current["compute"].get("ssh") == member["ssh"]
        and current["compute"].get("admission_revision", 0) == member.get("admission_revision", 0)
        and current["compute"].get("routes") == member["routes"]
        and session_admitted(current["compute"])
        and not current["compute"].get("replaced"),
        "Compute session fenced.",
    )
    local(manager, worker, current)
    require(
        min(grant, current["compute"]["grant"], current["create_at"] + member["ttl_seconds"])
        > time.time() + compute_lifecycle.checkpoint_margin(current),
        "Lease is nearing expiry.",
    )
    attach = args.compute_action == "attach"
    guest = "guest_options" in member
    command = args.remote_command
    if attach:
        command = ["tmux", "attach-session", "-t", "=main"]
        if guest:
            command = ["sh", "-c", ATTACH_PROGRAM, "_", ATTACH_NEEDS_TMUX]
    # R2 hook (compute_calls): a caller without a terminal passes a runner in args.capture. It gets this session's
    # OpenSSH argv and environment, runs the one process with bounded memory and no inherited stdin, and the
    # finished process is left in args.completed. The CLI never sets args.capture. Both run inside the authority
    # check and the expiry warning (warnings go to stderr, never to an MCP stdout).
    capture = getattr(args, "capture", None)
    authority = authority_check(manager, worker, current, locked=False) if route == "tailnet" else nullcontext()
    with authority, compute_lifecycle.warn_during_command(manager, worker):
        if capture is not None:
            proc = capture(*compute_session.ssh_invocation(manager, worker, current, route, command))
            args.completed = proc
        else:
            proc = compute_session.ssh(manager, worker, current, route, command, tty=attach or not command)
            if guest and proc.returncode == 127 and command and command[0] in GUEST_TOOL_INSTALL:
                name = command[0]
                print(f"{name} is not in the guest. Install it there: {GUEST_TOOL_INSTALL[name]}", file=sys.stderr)
    return None, proc.returncode
