"""Readiness of one receipt-bound draft. No user command is replayed during route selection."""

import re
import secrets
import subprocess
import tempfile
import time
from pathlib import Path

import httpx
from websockets.exceptions import WebSocketException

from . import compute_checkpoint, compute_keys, compute_lifecycle, compute_session, compute_transport
from .cloud_worker_env import CONFIG_NAME, ConfigService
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


def seconds(value):
    match = re.fullmatch(r"([1-9][0-9]{0,8})([smhd]?)", value)
    require(match, "Use a positive TTL in seconds, minutes, hours or days.")
    return int(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]


def selection(manager, name):
    if name is not None:
        return name
    configs = ConfigService(manager.asb)
    candidates = configs.draft_candidates(manager.home)
    for ident in candidates:
        cfg = configs.read(ident)
        if cfg.get("id") == ident and isinstance(cfg.get("name"), str):
            from .compute_draft import publication

            try:
                publication(manager, ident, cfg)
            except BridgeError:
                continue
            return cfg["name"]
    return CONFIG_NAME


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


def remote(manager, worker, row, route, argv):
    result = compute_session.ssh(manager, worker, row, route, argv, capture_output=True, timeout=100)
    require(result.returncode == 0, "SSH command failed.")
    return result.stdout.decode().strip()


def certify(manager, worker, row, route, wrong, prepare):
    prepare()
    compute_session.isolation(manager, row)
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
    until = time.monotonic() + 30
    while True:
        probe = compute_session.ssh(
            manager, worker, row, route, ["printf", "%s", nonce], capture_output=True, timeout=30
        )
        if probe.returncode == 0 and probe.stdout == nonce.encode():
            break
        require(
            probe.returncode == 255 and b"connection closed" in probe.stderr.lower() and time.monotonic() < until,
            "SSH positive control failed after rejection.",
        )
        time.sleep(2)
    compute_session.transfer_probe(manager, worker, row, route)


def guest_checks(manager, worker, row, available):
    nonce = secrets.token_hex(16)
    route = available[0]

    def command(argv, via=route):
        return remote(manager, worker, row, via, argv)

    def tmux():
        command(["sh", "-lc", "tmux has-session -t =main 2>/dev/null || tmux new-session -d -s main"])
        command(["tmux", "set-environment", "-t", "=main", "C4_NONCE", nonce])
        for via in available:
            require(
                command(["tmux", "show-environment", "-t", "=main", "C4_NONCE"], via) == "C4_NONCE=" + nonce,
                "tmux identity changed.",
            )

    def network():
        for _ in range(2):
            start = time.time()
            stamp = float(command(["date", "+%s.%N"]))
            end = time.time()
            if max(abs(end - stamp), abs(stamp - start)) < 5:
                break
        else:
            raise BridgeError("Guest clock bracket inconclusive.", code="environment_unverified")
        command(
            [
                "sh",
                "-lc",
                'getent hosts example.com >/dev/null && test -n "${HTTPS_PROXY:-${https_proxy:-}}" && '
                "curl --fail --silent --show-error --max-time 20 -o /dev/null https://example.com/",
            ]
        )

    def versions():
        for program in ("node", "codex", "claude", "uv", "gh"):
            require(command(["sh", "-lc", 'exec "$1" --version', "_", program]), "Missing tool version.")

    return {
        "R3": observe(tmux),
        "R4": observe(
            lambda: command(
                ["sh", "-lc", 'set -e; for tool in git jq curl python3 rg tmux rsync nc; do command -v "$tool"; done']
            )
        ),
        "R5": observe(versions),
        "R6": observe(network),
        "R7": observe(lambda: command(["sh", "-lc", 'test "$(id -un)" = agent && test "$(rootbox id -u)" = 0'])),
    }


def derive(manager, worker, row):
    member = row["compute"]
    out = compute_lifecycle.projection(manager.home, worker, row)
    checks = member.get("checks", {})
    routes = member.get("routes", {})
    requested = member["route_requested"]
    available = [r for r in ORDER if r in ENABLED and routes.get(r, {}).get("ok")]
    chosen = next((r for r in available if requested in ("auto", r)), None)
    prefix = ["dot_bridge", "--codex-home", str(manager.home.resolve()), "compute"]
    out.update(
        route_requested=requested,
        route_chosen=chosen,
        checks=checks,
        routes=routes,
        route_reason="verified_order" if chosen else "no_verified_route",
    )
    if checks and member.get("timer"):
        checks = dict(checks)
        tick = member["timer"].get("last_tick", 0)
        checks["R8"] = dict(ok=0 <= time.time() - tick <= 60, at=tick, reason="profile_timer")
        out["checks"] = checks
    if "grant" not in member:
        out.update(state="pending", reason="admission_incomplete", next_argv=prefix + ["up", "--resume", worker])
        return out
    out.update(compute_lifecycle.lifetime(row["create_at"], member["ttl_seconds"], member["grant"], time.time()))
    if out["short_grant"] or out["remaining_seconds"] <= compute_lifecycle.checkpoint_margin(row):
        out.update(state="degraded", reason="insufficient_lifetime", next_argv=prefix + ["checkpoint", worker])
    elif chosen:
        ok = all(checks.get(f"R{i}", {}).get("ok") for i in range(1, 9)) and all(r in available for r in ENABLED)
        out.update(
            state="ready" if ok else "degraded",
            reason="ready" if ok else "admission_incomplete",
            ssh_argv=prefix + ["ssh", worker, "--route", chosen],
            attach_argv=prefix + ["attach", worker, "--route", chosen],
        )
        out["next_argv"] = out["ssh_argv"]
    else:
        out.update(state="degraded", reason="no_verified_route", next_argv=prefix + ["up", "--resume", worker])
    return out


def admit(manager, worker, row):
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
        return derive(manager, worker, row)
    compute_session.setup(manager, worker, row)
    # compute proxy (started by each certification SSH process) admits "certifying" and "observed" leases.
    if member.get("admission") != "observed":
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
    if available:
        checks.update(guest_checks(manager, worker, row, available))
    else:
        checks.update({f"R{i}": dict(ok=False, at=time.time(), reason="no_verified_route") for i in range(3, 8)})
    # A tick by the recovery service is independent of the provisioning process.
    timer = member.get("timer") or {}
    checks["R8"] = dict(
        ok=0 <= time.time() - timer.get("last_tick", 0) <= 60, at=time.time(), reason="timer_observation"
    )
    local(manager, worker, row)
    member.update(
        routes=routes, checks=checks, verified_wall=time.time(), verified_mono=time.monotonic(), admission="observed"
    )
    manager._store(worker, row)
    return derive(manager, worker, row)


def launch(manager, args):
    worker = args.resume
    out = compute_lifecycle.result(manager.home, state="refused", reason="allocation_refused")
    try:
        if worker is None:
            request = {
                "ttl_seconds": seconds(args.ttl),
                "route": args.route,
                "outputs": compute_checkpoint.paths(args.output or ["outputs"]),
            }
            name = selection(manager, args.config_name)
            out["next_argv"] = [
                "dot_bridge",
                "--codex-home",
                str(manager.home.resolve()),
                "cloudenv",
                "verify",
                "--config-name",
                name,
                "--json",
            ]
            allocation = manager.start(draft=True, compute_config=name, compute_request=request)
            worker = allocation["worker"]
        from .compute_maintenance import spawn

        with operation(manager, worker):
            row = manager.record(worker)
            require(row and row.get("state") == "running", "Compute lease is unavailable.")
            check_row(manager, worker, row)
            require("admission" in row["compute"], "Lease has no compute launch request.")
            timer = spawn(manager.home)
            out = admit(manager, worker, row)
        until = time.monotonic() + 65
        if row["compute"].get("admission") == "observed":
            while time.monotonic() < until:
                current = manager.record(worker)
                if not current or current.get("state") != "running":
                    break
                out = derive(manager, worker, current)
                if out.get("checks", {}).get("R8", {}).get("ok") or timer.poll() not in (None, 0):
                    break
                time.sleep(1)
        return out, int(out["state"] != "ready")
    except FAILURES as exc:
        cleanup = getattr(exc, "details", {}).get("cleanup", {})
        worker = worker or cleanup.get("worker")
        out.update(reason=getattr(exc, "code", type(exc).__name__))
        if worker:
            out.update(
                handle=worker,
                next_argv=["dot_bridge", "--codex-home", str(manager.home.resolve()), "compute", "down", worker],
            )
        return out, 1


def recent(member, now, monotonic):
    wall = now - member.get("verified_wall", 0)
    elapsed = monotonic - member.get("verified_mono", 0)
    return 0 <= wall <= 300 and 0 <= elapsed <= 300 and abs(wall - elapsed) <= 3


def unavailable(exc):
    return isinstance(exc, (httpx.TransportError, ConnectionError, TimeoutError)) or getattr(
        exc, "status_code", None
    ) in (502, 503, 504)


def connect(manager, args):
    worker = args.handle
    out = compute_lifecycle.result(manager.home, state="refused", reason="unverified_lease")
    try:
        with operation(manager, worker):
            row = manager.record(worker)
            require(row and row.get("state") == "running", "Compute lease is unavailable.")
            local(manager, worker, row)
            member = row["compute"]
            require(member.get("admission") == "observed", "Lease admission incomplete.")
            if recent(member, time.time(), time.monotonic()) and member.get("grant", 0) > time.time():
                # The profile timer re-proved ownership, listener isolation and the pinned host key within
                # the last 300 s (compute_lifecycle.maintain), so a session does not repeat those RPCs.
                grant = member["grant"]
            else:
                try:
                    compute_session.access(manager, worker, row)
                    compute_session.isolation(manager, row)
                    grant = compute_lifecycle.grant_deadline(manager, row)
                except FAILURES as exc:
                    if not unavailable(exc) or not recent(member, time.time(), time.monotonic()):
                        raise
                    grant = member["grant"]
            local(manager, worker, row)
            snapshot = {
                **row,
                "compute": {**member, "grant": min(member["grant"], grant), "route_requested": args.route},
            }
            out = derive(manager, worker, snapshot)
            require(out["ssh_argv"], "Insufficient lifetime or no verified SSH route.")
            require(recent(member, time.time(), time.monotonic()), "SSH isolation proof expired. Resume admission.")
        routes = [
            r for r in ORDER if r in ENABLED and args.route in ("auto", r) and member["routes"].get(r, {}).get("ok")
        ]
        if args.as_json:
            return out, 0
        for route in routes:
            if len(routes) == 1:
                # No other route to fall back to: a preflight would only add one more SSH connection.
                return attach_or_run(manager, worker, member, grant, route, args)
            # Only retry a preflight which cannot execute the user's command.
            try:
                nonce = secrets.token_hex(16)
                probe = compute_session.ssh(
                    manager, worker, row, route, ["printf", "%s", nonce], capture_output=True, timeout=50
                )
            except FAILURES as exc:
                if args.route == "auto" and unavailable(exc):
                    continue
                raise
            if (
                probe.returncode
                and args.route == "auto"
                and any(
                    reason in probe.stderr.lower()
                    for reason in (b"connection reset", b"connection refused", b"connection closed", b"timed out")
                )
            ):
                continue
            require(probe.returncode == 0 and probe.stdout == nonce.encode(), "SSH preflight failed.")
            return attach_or_run(manager, worker, member, grant, route, args)
        raise BridgeError("No verified route answered.", code="environment_offline")
    except FAILURES as exc:
        out.update(state="refused", reason=getattr(exc, "code", type(exc).__name__))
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
        and current["compute"].get("routes") == member["routes"],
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
