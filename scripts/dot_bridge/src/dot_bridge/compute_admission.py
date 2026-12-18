"""Readiness of one receipt-bound draft. No user command is replayed during route selection.

Admission states of a compute lease (row["compute"]["admission"]):
- allocating: the draft exists; nothing is served.
- certifying: the lease daemon runs; only compute proxy and known-host serve, for certification traffic.
- admitted: one admission pass had every check R1-R8 pass. Only now are SSH and attach offered.
- incomplete: an admission pass ended with a failed check. Nothing is offered; resume admission.
A generation that was admitted once stays admitted; each session then needs a live proof (or, when the
authority is unavailable, a recent proof bound to the same generation, portal, host key and boot).
"""

import json
import re
import secrets
import subprocess
import tempfile
import time
from pathlib import Path

import httpx
from websockets.exceptions import WebSocketException

from . import compute_checkpoint, compute_keys, compute_lifecycle, compute_session, compute_transport
from .cloud_worker_env import COMPUTE_CONFIG_NAME, CloudEnvConfigError, require_compute_config
from .compute_draft import check_row, local, operation, proof, require
from .errors import BridgeError

ORDER = compute_transport.ROUTES
# Routes certified by this release. The others stay in ORDER as reserved names and report route_not_enabled.
ENABLED = compute_transport.ENABLED
FAILURES = (
    BridgeError,
    OSError,
    ValueError,
    KeyError,
    TimeoutError,
    subprocess.SubprocessError,
    httpx.HTTPError,
    WebSocketException,
)
PROOF_WINDOW_S = 300
TIMER_FRESH_S = 60
R8_WAIT_S = 75


def seconds(value):
    match = re.fullmatch(r"([1-9][0-9]{0,8})([smhd]?)", value)
    require(match, "Use a positive TTL in seconds, minutes, hours or days.")
    return int(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]


def selection(manager, name):
    """compute's own configuration: the default name, or an explicit compute name. Never a shared worker name."""
    return require_compute_config(COMPUTE_CONFIG_NAME if name is None else name)


def observe(fn):
    try:
        fn()
        return {"ok": True, "at": time.time(), "reason": "verified"}
    except FAILURES as exc:
        return {
            "ok": False,
            "at": time.time(),
            "reason": getattr(exc, "details", {}).get("reason") or getattr(exc, "code", type(exc).__name__),
            # Bridge messages are fixed text; other exceptions report only their type.
            "detail": str(exc)[:200] if isinstance(exc, BridgeError) else type(exc).__name__,
        }


def prefix(manager):
    return ["dot_bridge", "--codex-home", str(manager.home.resolve()), "compute"]


def remote(manager, worker, row, route, argv, **kwargs):
    result = compute_session.ssh(manager, worker, row, route, argv, capture_output=True, timeout=100, **kwargs)
    require(result.returncode == 0, "SSH command failed.")
    return result.stdout.decode().strip()


def certify(manager, worker, row, route, wrong, prepare):
    prepare()
    compute_session.identity(manager, row)
    nonce = secrets.token_hex(16)
    # A new portal can answer 502 for a few seconds after the relay starts. The first probe is a harmless
    # login check, so it alone is retried, for at most 30 s.
    until = time.monotonic() + 30
    while True:
        first = compute_session.ssh(manager, worker, row, route, ["id", "-un"], capture_output=True, timeout=60)
        if first.returncode == 0 or time.monotonic() >= until:
            break
        time.sleep(3)
    require(first.returncode == 0 and first.stdout.decode().strip() == "agent", "Unexpected SSH login user.")
    require(remote(manager, worker, row, route, ["printf", "%s", nonce]) == nonce, "SSH login failed.")
    rejected = compute_session.ssh(
        manager, worker, row, route, ["printf", "%s", nonce], identity=wrong, capture_output=True, timeout=50
    )
    # A dead listener, DNS failure or broken pin is not an authentication rejection.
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
    # The daemon exempts loopback from per-source penalties, so the positive control succeeds at once.
    probe = compute_session.ssh(manager, worker, row, route, ["printf", "%s", nonce], capture_output=True, timeout=30)
    require(probe.returncode == 0 and probe.stdout == nonce.encode(), "SSH positive control failed after rejection.")
    compute_session.transfer_probe(manager, worker, row, route)


# R4/R5 in one guest program, run over the certified SSH route: each tool must resolve (in the session's
# PATH) to the attested binary recorded in the snapshot manifest, run, and (R5) print the manifest version.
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
for name in sys.argv[2].split(","):
    path=shutil.which(name)
    attested=manifest["files"].get(name,[None])[0]
    real=os.path.realpath(path) if path else None
    run=None
    if path:
        run=subprocess.run([path,flags[name]],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,timeout=30)
    first=(run.stdout.strip().splitlines() or [""])[0][:160] if run else ""
    out["tools"][name]=dict(attested=real is not None and real==attested,
        ran=bool(run) and (run.returncode==0 or name=="nc") and bool(first),
        version=first==manifest.get("versions",{}).get(name))
print(json.dumps(out))
"""
R4_TOOLS = ("git", "jq", "curl", "python3", "rg", "tmux", "rsync", "nc")
R5_TOOLS = ("node", "codex", "claude", "uv", "gh")


def guest_checks(manager, worker, row, route):
    nonce = secrets.token_hex(16)

    def command(argv, **kwargs):
        return remote(manager, worker, row, route, argv, **kwargs)

    def tmux():
        command(["sh", "-lc", "tmux has-session -t =main 2>/dev/null || tmux new-session -d -s main"])
        command(["tmux", "set-environment", "-t", "=main", "C4_NONCE", nonce])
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
            require(
                command(["tmux", "show-environment", "-t", "=main", "C4_NONCE"]) == "C4_NONCE=" + nonce,
                "tmux identity changed.",
            )

    tools = {}

    def inventory():
        expected = row["compute"]["publication"]["manifest"]
        names = ",".join(R4_TOOLS + R5_TOOLS)
        tools.update(json.loads(command(["/usr/bin/python3", "-IB", "-c", TOOLS, expected, names])))

    def usable():
        require(tools.get("manifest") is True, "Snapshot manifest unverified in the SSH session.")
        bad = [n for n in R4_TOOLS if not (tools["tools"][n]["attested"] and tools["tools"][n]["ran"])]
        require(not bad, "Required tools are missing, replaced or unusable: " + ",".join(bad))

    def versions():
        require(tools.get("manifest") is True, "Snapshot manifest unverified in the SSH session.")
        bad = [n for n in R5_TOOLS if not all(tools["tools"][n].values())]
        require(not bad, "Agent CLI versions differ from the release manifest: " + ",".join(bad))

    def network():
        for _ in range(2):
            start = time.time()
            stamp_ = float(command(["date", "+%s.%N"]))
            end = time.time()
            if max(abs(end - stamp_), abs(stamp_ - start)) < 5:
                break
        else:
            raise BridgeError("Guest clock bracket inconclusive.", code="environment_unverified")
        # Traversal of the platform proxy, measured: the CONNECT reply through the session's proxy setting.
        reply = command(
            [
                "sh",
                "-c",
                'getent hosts example.com >/dev/null && test -n "$HTTPS_PROXY" && '
                'curl --silent --show-error --max-time 20 -o /dev/null --proxy "$HTTPS_PROXY" '
                "-w '%{http_connect} %{http_code}' https://example.com/",
            ]
        ).split()
        require(reply[:1] == ["200"] and reply[1:2] == ["200"], "Proxy traversal unverified.")

    checks = {"R3": observe(tmux)}
    inventoried = observe(inventory)
    checks["R4"] = observe(usable) if inventoried["ok"] else inventoried
    checks["R5"] = observe(versions) if inventoried["ok"] else inventoried
    checks["R6"] = observe(network)
    checks["R7"] = observe(lambda: command(["sh", "-lc", 'test "$(id -un)" = agent && test "$(rootbox id -u)" = 0']))
    return checks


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


def derive(manager, worker, row):
    member = row["compute"]
    out = compute_lifecycle.projection(manager.home, worker, row)
    checks = {k: v for k, v in member.get("checks", {}).items() if k != "R8"}
    checks["R8"] = timer_check(member, row)
    routes = member.get("routes", {})
    requested = member["route_requested"]
    available = [r for r in ORDER if r in ENABLED and routes.get(r, {}).get("ok")]
    chosen = next((r for r in available if requested in ("auto", r)), None)
    pre = prefix(manager)
    out.update(
        route_requested=requested,
        route_chosen=chosen,
        checks=checks,
        routes=routes,
        route_reason="verified_order" if chosen else "no_verified_route",
        ssh_argv=None,
        attach_argv=None,
        admission=member.get("admission"),
    )
    if member.get("replaced"):
        out.update(state="replaced", reason="environment_replaced", next_argv=pre + ["down", worker])
        return out
    if "grant" not in member:
        out.update(state="pending", reason="admission_incomplete", next_argv=pre + ["up", "--resume", worker])
        return out
    out.update(compute_lifecycle.lifetime(row["create_at"], member["ttl_seconds"], member["grant"], time.time()))
    if out["short_grant"] or out["remaining_seconds"] <= compute_lifecycle.checkpoint_margin(row):
        out.update(state="degraded", reason="insufficient_lifetime", next_argv=pre + ["checkpoint", worker])
    elif member.get("admission") != "admitted":
        # No session before one admission pass had every check pass.
        out.update(state="degraded", reason="admission_incomplete", next_argv=pre + ["up", "--resume", worker])
    elif chosen:
        ok = all(checks.get(f"R{i}", {}).get("ok") for i in range(1, 9)) and all(r in available for r in ENABLED)
        out.update(
            state="ready" if ok else "degraded",
            reason="ready" if ok else "readiness_stale",
            ssh_argv=pre + ["ssh", worker, "--route", chosen],
            attach_argv=pre + ["attach", worker, "--route", chosen],
        )
        out["next_argv"] = out["ssh_argv"] if ok else pre + ["up", "--resume", worker]
    else:
        out.update(state="degraded", reason="no_verified_route", next_argv=pre + ["up", "--resume", worker])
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
    )


def recent(member, worker, now, monotonic):
    """The last live proof is younger than PROOF_WINDOW_S and bound to this generation's identities."""
    proof_ = member.get("proof") or {}
    info = member.get("ssh") or {}
    wall = now - proof_.get("wall", 0)
    elapsed = monotonic - proof_.get("mono", 0)
    return (
        member.get("admission") == "admitted"
        and proof_.get("generation") == worker
        and proof_.get("origin") == info.get("origin")
        and proof_.get("host_key") == info.get("host_key")
        and proof_.get("boot_id") == info.get("boot_id")
        and 0 <= wall <= PROOF_WINDOW_S
        and 0 <= elapsed <= PROOF_WINDOW_S
        and abs(wall - elapsed) <= 3
    )


def unavailable(exc):
    """Only a transport failure, a 502/503/504, or an UNAVAILABLE/DEADLINE_EXCEEDED RPC status from the
    authority counts as unavailable. Every other refusal is definitive."""
    rpc = str(getattr(exc, "rpc_code", "") or "").upper()
    return (
        isinstance(exc, (httpx.TransportError, ConnectionError, TimeoutError))
        or getattr(exc, "status_code", None) in (502, 503, 504)
        or rpc in ("14", "UNAVAILABLE", "4", "DEADLINE_EXCEEDED")
    )


def live_proof(manager, worker, row):
    """Ownership, attested snapshot, platform pin, lease listener, boot and host identity, portal and grant.

    The independent reads run concurrently; every one must pass. A replaced machine outranks a definitive
    rejection, which outranks an unavailable authority, so a cached proof is never used over a refusal."""
    from concurrent.futures import ThreadPoolExecutor

    from .compute_draft import guest_manifest
    from .compute_portal import host_key_pin

    member = row["compute"]
    env = row["environment_id"]
    tasks = {
        "proof": lambda: proof(manager, worker, row, running=True),
        "manifest": lambda: guest_manifest(manager.service, env, expected=member["publication"]["manifest"]),
        "pin": lambda: host_key_pin(manager.service, env),
        "identity": lambda: compute_session.identity(manager, row),
        "grant": lambda: compute_lifecycle.grant_deadline(manager, row),
    }
    if member.get("routes", {}).get("portal", {}).get("ok"):
        tasks["origin"] = lambda: compute_session.origin(manager, row)
    with ThreadPoolExecutor(len(tasks)) as pool:
        futures = {name: pool.submit(task) for name, task in tasks.items()}
    results, errors = {}, []
    for name, future in futures.items():
        try:
            results[name] = future.result()
        except FAILURES as exc:
            errors.append(exc)
    if "identity" in results:
        compute_session.same_machine(member, results["identity"])
    if errors:
        raise next((e for e in errors if not unavailable(e)), errors[0])
    # Callers fence the row (local) before storing anything derived from this proof.
    require(member.get("portal_host_key") == results["pin"], "Portal SSH host key changed.")
    if "origin" in results:
        require(results["origin"] == (member.get("ssh") or {}).get("origin"), "Portal changed.")
    return results["identity"], results["grant"]


def admit(manager, worker, row):
    """One admission pass up to R7. Never grants a session; launch() commits admission after R8."""
    member = row["compute"]
    grant = compute_lifecycle.grant_deadline(manager, row)
    local(manager, worker, row)
    member["grant"] = grant
    manager._store(worker, row)
    compute_session.shell(manager, row, ["mkdir", "-p", "/workspace/outputs"])
    member["checkpoint_required"] = True
    manager._store(worker, row)
    if grant < row["create_at"] + member["ttl_seconds"] or min(
        grant, row["create_at"] + member["ttl_seconds"]
    ) <= time.time() + compute_lifecycle.checkpoint_margin(row):
        member["checkpoint"] = compute_checkpoint.copy_outputs(manager, worker, row)
        manager._store(worker, row)
        return False
    compute_session.setup(manager, worker, row)
    if member.get("admission") != "admitted":
        # compute proxy and known-host serve certification traffic, and nothing else yet.
        member["admission"] = "certifying"
        manager._store(worker, row)
    checks = {"R1": observe(lambda: proof(manager, worker, row, running=True))}
    require(checks["R1"]["ok"], "Draft identity changed during setup.")

    def portal():
        if not member["ssh"].get("origin"):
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
        # Hooks: the tailnet and exec-tunnel routes are certified here once they are implemented.
        prepare = {"portal": portal}
        for route in ORDER:
            if route in ENABLED:
                routes[route] = observe(lambda r=route: certify(manager, worker, row, r, wrong, prepare[r]))
            else:
                routes[route] = {"ok": False, "at": time.time(), "reason": "route_not_enabled"}
    available = [route for route in ORDER if routes[route]["ok"]]
    complete = all(route in available for route in ENABLED)
    checks["R2"] = dict(ok=complete, at=time.time(), reason="verified" if complete else "route_unverified")
    if complete:
        checks.update(guest_checks(manager, worker, row, available[0]))
    else:
        checks.update({f"R{i}": dict(ok=False, at=time.time(), reason="no_verified_route") for i in range(3, 8)})
    local(manager, worker, row)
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
    """Admit the generation only if R1-R7 passed in this pass and R8 is affirmatively current now."""
    row = manager.record(worker)
    require(row and row.get("state") == "running", "Compute lease is unavailable.")
    local(manager, worker, row)
    member = row["compute"]
    require(member.get("ssh") == before["compute"].get("ssh"), "Compute lease identity changed.")
    checks = {k: v for k, v in member.get("checks", {}).items() if k != "R8"}
    r8 = timer_check(member, row)
    passed = all(checks.get(f"R{i}", {}).get("ok") for i in range(1, 8)) and r8["ok"]
    if passed:
        seen, grant = live_proof(manager, worker, row)
        member["grant"] = grant
        stamp(member, worker, seen)
        member["admission"] = "admitted"
        member.setdefault("admitted_at", time.time())
    elif member.get("admission") != "admitted":
        member["admission"] = "incomplete"
    member["checks"] = {**checks, "R8": r8}
    manager._store(worker, row)
    return row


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
    from .cloud_worker_env import cloudenv_command

    base = ["dot_bridge", "--codex-home", str(manager.home.resolve()), "cloudenv"]
    try:
        report, _ = cloudenv_command(manager.asb, manager.home, "verify", config_name=name)
    except (CloudEnvConfigError, BridgeError):
        return base + ["create", "--config-name", name, "--json"]
    argv = report.get("next_argv") or base + ["verify", "--config-name", name]
    return argv if "--json" in argv else [*argv, "--json"]


def fenced(manager, worker):
    out = compute_lifecycle.result(manager.home, worker, state="refused", reason="lease_fenced")
    out.update(ssh_argv=None, attach_argv=None, next_argv=recovery(manager, worker, "lease_fenced"))
    return out


def launch(manager, args):
    worker = args.resume
    out = compute_lifecycle.result(manager.home, state="refused", reason="allocation_refused")
    name = None
    try:
        if worker is None:
            name = selection(manager, args.config_name)
            request = {
                "ttl_seconds": seconds(args.ttl),
                "route": args.route,
                "outputs": compute_checkpoint.paths(args.output or ["outputs"]),
            }
            allocation = manager.start(draft=True, compute_config=name, compute_request=request)
            worker = allocation["worker"]
        from .compute_maintenance import spawn

        with operation(manager, worker):
            row = manager.record(worker)
            require(row and row.get("state") == "running", "Compute lease is unavailable.")
            check_row(manager, worker, row)
            require("admission" in row["compute"], "Lease has no compute launch request.")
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
        out.update(reason=reason, ssh_argv=None, attach_argv=None)
        if worker:
            out.update(handle=worker, next_argv=recovery(manager, worker, reason))
        elif name is not None:
            out.update(next_argv=allocation_recovery(manager, name))
        else:
            out.update(next_argv=prefix(manager) + ["ls"])
        return out, 1


def connect(manager, args):
    worker = args.handle
    out = compute_lifecycle.result(manager.home, worker, state="refused", reason="unverified_lease")
    try:
        with operation(manager, worker):
            row = manager.record(worker)
            require(row and row.get("state") == "running", "Compute lease is unavailable.")
            local(manager, worker, row)
            member = row["compute"]
            require(not member.get("replaced"), "The lease machine was replaced.")
            require(member.get("admission") == "admitted", "Lease admission incomplete.")
            try:
                seen, grant = live_proof(manager, worker, row)
            except compute_session.Replaced as exc:
                local(manager, worker, row)
                member["replaced"] = {"at": time.time(), **exc.details}
                member.pop("proof", None)
                manager._store(worker, row)
                raise
            except FAILURES as exc:
                # A cached proof stands in only when the authority is classified unavailable (DESIGN 76).
                if unavailable(exc) and recent(member, worker, time.time(), time.monotonic()):
                    grant = member["grant"]
                else:
                    if not unavailable(exc) and "proof" in member:
                        local(manager, worker, row)
                        del member["proof"]  # a definitive rejection invalidates the last proof
                        manager._store(worker, row)
                    raise
            else:
                member["grant"] = grant
                stamp(member, worker, seen)
                manager._store(worker, row)
            local(manager, worker, row)
            snapshot = {**row, "compute": {**member, "route_requested": args.route}}
            out = derive(manager, worker, snapshot)
            require(out["ssh_argv"], "Insufficient lifetime or no verified SSH route.")
        routes = [
            r for r in ORDER if r in ENABLED and args.route in ("auto", r) and member["routes"].get(r, {}).get("ok")
        ]
        if args.as_json:
            return out, 0
        # One enabled route: no fallback exists, so no preflight. Failover arrives with a second route.
        require(len(routes) == 1, "No verified route.")
        return attach_or_run(manager, worker, member, grant, routes[0], args)
    except FAILURES as exc:
        reason = getattr(exc, "code", type(exc).__name__)
        out.update(state="refused", reason=reason, ssh_argv=None, attach_argv=None)
        if out.get("reason") != "insufficient_lifetime" and not out.get("short_grant"):
            out["next_argv"] = recovery(manager, worker, reason)
        else:
            out["next_argv"] = prefix(manager) + ["checkpoint", worker]
        return out, 1


def ready_line(out):
    """The one human line for a READY lease: handle, class, route, the SSH command and the expiry."""
    from .owned_compute import _display_command

    command = _display_command(out["ssh_argv"])["action"]
    kind = out.get("class") or "dot_draft"
    return f"READY {out['handle']} {kind} {out['route_chosen']} | {command} | expires {out['expires_at']}"


def attach_or_run(manager, worker, member, grant, route, args):
    """Fence the lease once more, then run the user's command or attach to tmux main in one SSH process."""
    current = manager.record(worker)
    require(
        current
        and current.get("state") == "running"
        and current["compute"].get("ssh") == member["ssh"]
        and current["compute"].get("routes") == member["routes"]
        and current["compute"].get("admission") == "admitted"
        and not current["compute"].get("replaced"),
        "Compute session fenced.",
    )
    local(manager, worker, current)
    require(
        min(grant, current["create_at"] + member["ttl_seconds"])
        > time.time() + compute_lifecycle.checkpoint_margin(current),
        "Lease is nearing expiry.",
    )
    attach = args.compute_action == "attach"
    command = ["tmux", "attach-session", "-t", "=main"] if attach else args.remote_command
    proc = compute_session.ssh(manager, worker, current, route, command, tty=attach or not command)
    return None, proc.returncode
