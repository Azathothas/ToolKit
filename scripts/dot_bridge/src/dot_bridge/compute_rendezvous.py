"""Optional bulk transport for an already admitted compute lease."""

import json
import math
import os
import re
import secrets
import time

from . import compute_keys, compute_session
from .catalog import read_home_config
from .cloud_worker_env import BOUND_RECIPES
from .compute_draft import local, prior_recipe, require, side_lock
from .compute_errors import Outcome, classify_failure
from .compute_lifecycle import checkpoint_margin
from .registry import process as bridge_env
from .rendezvous import rdv_proxy, rdvlib


class WorkerUnavailable(Exception):
    """Worker setup failed before this SSH stream started."""


# C10a can still dial directly or through an unauthenticated HTTP proxy. Its
# installed relay predates proxy TLS. Inspect only the mode, never return a URL.
LEGACY_PROXY = r"""
host_port='([A-Za-z0-9.-]+(:[0-9]+)?|\[[0-9A-Fa-f:.]+(%25[A-Za-z0-9._~-]+)?\]:[0-9]+)'
for proxy in "${HTTPS_PROXY:-}" "${https_proxy:-}" "${HTTP_PROXY:-}" "${http_proxy:-}"; do
  [ -n "$proxy" ] || continue
  # Common unambiguous URLs can be classified without starting the compiler.
  if [ "$(printf '%s' "$proxy" | wc -l)" -eq 0 ] &&
     printf '%s' "$proxy" | LC_ALL=C grep -Eq "^https?://([A-Za-z0-9._~-]+@)?${host_port}/?$"; then
    case "$proxy" in
      *'@'*|https://*) printf blocked ;;
      *) printf supported ;;
    esac
    exit 0
  fi
  # Use the same net/url parser as the installed Go relay for all other inputs.
  # A malformed earlier entry may be skipped by that parser.
  work=$(mktemp -d) || { printf blocked; exit 0; }
  trap 'rm -rf -- "$work"' 0
  cat > "$work/select.go" <<'GO'
package main
import ("fmt"; "net/url"; "os")
func main() {
    for _, key := range []string{"HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"} {
        if raw := os.Getenv(key); raw != "" {
            p, err := url.Parse(raw)
            if err != nil { continue }
            if p.Scheme != "http" || p.Hostname() == "" || p.User != nil {
                fmt.Print("blocked")
                return
            }
            break
        }
    }
    fmt.Print("supported")
}
GO
  mode=$(GOTOOLCHAIN=local GOPROXY=off GO111MODULE=off sh "$HOME/.local/share/dot-bridge-cloud-worker/isolate.sh" \
    "$work/state" go run "$work/select.go" 2>/dev/null) || mode=blocked
  printf '%s' "$mode"; exit 0
done
printf supported
"""
TARGETS = ("prod", "next", "v0100")
RECORDS = tuple(f"rdv-{target}-{proto}.dpapi" for target in TARGETS for proto in (2, 3))
START = """
set -eu
tokenfile=$1
shift
DBR_TOKEN=$(cat "$tokenfile")
rm -f -- "$tokenfile"
export DBR_TOKEN
setsid -f "$HOME/.local/bin/dbrelay" ws-dial "$@" </dev/null >/dev/null 2>&1
"""


def selected(home, route):
    if route != "auto":
        return route
    bridge = read_home_config(home).get("dot_bridge", {})
    require(isinstance(bridge, dict), "Invalid dot_bridge configuration.")
    config = bridge.get("compute", {})
    require(isinstance(config, dict), "Invalid dot_bridge.compute configuration.")
    result = config.get("bulk_route", "portal")
    require(result in ("portal", "rendezvous"), "Invalid dot_bridge.compute.bulk_route.")
    return result


def _read(directory, leaf):
    try:
        fd = directory.open_file(leaf)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        directory.verify_file(leaf, fd, directory.inspect(leaf), single_link=True)
        return json.loads(rdvlib._dpapi(stream.read(16384), protect=False))


def _save(directory, leaf, record):
    data = rdvlib._dpapi(json.dumps(record).encode(), protect=True)
    with directory.stage(leaf, data, overwrite=True) as (publish, _):
        publish()


def _revoke(record, *, connecting=False):
    if record["expires"] <= time.time():
        return
    code, _ = rdvlib.revoke(record["lease"], record["token"], origin=record["origin"])
    if code == 403:
        store = rdvlib.load_store()
        require(record["origin"] in {store.get(k) for k in rdvlib.STORE_KEYS.values()}, "Rendezvous origin changed.")
        # A repeated role-token DELETE also gets 403 for an absent object.
        # Only send the admin credential to an origin still in the operator store.
        status, _ = rdvlib.status(record["lease"], origin=record["origin"])
        if status == 404:
            return
        if classify_failure(status, scope="receipt") == Outcome.TRANSIENT:
            code = status
    if connecting and classify_failure(code, scope="receipt") == Outcome.TRANSIENT:
        raise WorkerUnavailable
    require(code in (200, 404, 410), "Rendezvous revocation is pending.")


def revoke_all(directory):
    """Called under the retirement lock after the guest is confirmed deleted."""
    for leaf in RECORDS:
        record = _read(directory, leaf)
        if record:
            _revoke(record)


def needs_proxy_check(row):
    previous = BOUND_RECIPES.get(row["compute"]["publication"]["recipe"])
    return previous is not None and previous[0] == "a0baf7ad9107bba3"


def _start(manager, worker, row, url, token, protocol, ttl):
    from .compute_admission import authority_check

    info = row["compute"]["ssh"]
    uml = "guest_options" in row["compute"]
    if uml:
        # The guest router owns this lease directory even when host sshd setup failed.
        directory = f"/workspace/{worker}"
    else:
        home = compute_session.guest_home(manager, row)
        directory = f"{home}/{compute_session.LEASE_DIR}/{worker}"
    name = f"{directory}/rdv-{secrets.token_hex(12)}"
    shell = compute_session.shell
    shell(manager, row, ["sh", "-c", 'umask 077; set -C; : > "$1"', "_", name])
    try:
        with authority_check(manager, worker, row):
            compute_session.write_guest(manager, row, name, token.encode("ascii"))
        args = [
            "-url",
            url,
            "-pool",
            "8",
            "-ttl",
            f"{ttl}s",
            "-lease",
            worker,
            "-port",
            str(info["port"]),
            "-pid",
            str(info["pid"]),
            "-birth",
            info["birth"],
        ]
        if uml:
            args.append("-uml")
        if protocol == 2:
            args.append("-v0100")
        start = START
        if needs_proxy_check(row):
            # Recheck in the same environment inherited by the old relay.
            start = 'if [ "$(' + LEGACY_PROXY + ')" != supported ]; then printf blocked; exit 0; fi\n' + START
        with authority_check(manager, worker, row):
            mode = shell(manager, row, ["sh", "-c", start, "_", name, *args])
        if mode == "blocked":
            raise WorkerUnavailable
    finally:
        shell(manager, row, ["rm", "-f", "--", name])


def prepare(manager, worker, authorized):
    from .compute_admission import authority_check, live_proof, session_admitted, shorten_grant, valid_ticket

    entry = valid_ticket(authorized["compute"], bridge_env.get(compute_session.TICKET_ENV))
    require(not entry or entry["kind"] != "certify", "Bulk transport requires a session admission.")
    target = rdvlib.target()
    protocol = rdvlib.protocol()
    leaf = f"rdv-{target}-{protocol}.dpapi"
    # One pairing at a time. It is part of a login, so it never waits for a repair or checkpoint of the lease.
    with side_lock(manager, worker, "rendezvous"), compute_keys.directory(manager.home, worker) as directory:
        row = manager.record(worker)
        require(row and row.get("state") == "running", "Compute lease is unavailable.")
        local(manager, worker, row)
        member = row["compute"]
        before = authorized["compute"]
        require(
            session_admitted(member)
            and not member.get("replaced")
            and row["environment_id"] == authorized["environment_id"]
            and all(member.get(k) == before.get(k) for k in ("generation", "ssh", "admission_revision")),
            "Compute admission changed.",
        )
        deadline = member["grant"]
        remaining = math.floor(deadline - time.time())
        require(remaining > checkpoint_margin(row), "Lease is nearing expiry.")
        previous = BOUND_RECIPES.get(member["publication"]["recipe"])
        if prior_recipe(member) or (previous and previous[0] == "e761c460f83a9dc8"):
            raise WorkerUnavailable  # C9c has no ws-dial mode.
        if needs_proxy_check(row):
            with authority_check(manager, worker, row):
                mode = compute_session.shell(manager, row, ["sh", "-c", LEGACY_PROXY])
            if mode != "supported":
                raise WorkerUnavailable
        record = _read(directory, leaf)
        if record and record["active"] and time.time() < record["expires"] <= deadline:
            try:
                status, _ = rdvlib.status(record["lease"], record["token"], origin=record["origin"])
            except Exception as exc:
                if classify_failure(exc, scope="receipt") == Outcome.TRANSIENT:
                    raise WorkerUnavailable from exc
                raise
            if status == 200:
                return record
            # The client-role status hides an absent lease behind the same refusal as an invalid token.
            if classify_failure(status, scope="receipt") != Outcome.REFUSED or status not in (403, 404, 410):
                raise WorkerUnavailable
        if record:
            try:
                _revoke(record, connecting=True)
            except Exception as exc:
                if classify_failure(exc, scope="receipt") == Outcome.TRANSIENT:
                    raise WorkerUnavailable from exc
                raise
        # Provisioning performs guest writes. Require fresh ownership and executable verification.
        with authority_check(manager, worker, row):
            _, grant = live_proof(manager, worker, row)
        local(manager, worker, row)
        deadline = min(deadline, shorten_grant(manager, worker, row, grant))

        def remaining_ttl(wait=rdvlib.MINT_TIMEOUTS[0]):
            ttl = min(43200, math.floor(deadline - time.time() - wait))
            require(ttl >= max(60, checkpoint_margin(row)), "Insufficient time to mint a rendezvous lease.")
            return ttl

        ttl = remaining_ttl()
        journal_error = None
        try:
            origin = rdvlib.base_url()
            minted = rdvlib.mint(origin=origin, ttl_s=ttl, refresh_ttl=remaining_ttl, max_legs=12, max_clients=16)
        except Exception as exc:
            outcome = classify_failure(exc, scope="mint")
            if outcome == Outcome.TRANSIENT or isinstance(exc, rdvlib.MissingOrigin):
                raise WorkerUnavailable from exc
            if not isinstance(exc, rdvlib.MintLedgerError):
                raise
            minted = exc.minted
            journal_error = exc
        lease = minted["lease"]
        require(re.fullmatch(r"[a-f0-9]{32}\.[a-z0-9]+\.[a-f0-9]{32}", lease), "Invalid rendezvous handle.")
        endpoint = "wss" + origin[5:]
        record = dict(
            lease=lease,
            origin=origin,
            url=f"{endpoint}/v1/p/{lease}",
            token=minted["client_token"],
            expires=minted["expires_at"] / 1000,
            active=False,
            target=target,
            protocol=protocol,
        )
        try:
            _save(directory, leaf, record)
            if journal_error is not None:
                raise journal_error
            require(time.time() < record["expires"] <= deadline, "Rendezvous expiry exceeds the compute lease.")
            require(
                re.fullmatch(r"dbr1p\.[\w-]{43}", record["token"], re.ASCII)
                and re.fullmatch(r"dbr1c\.[\w-]{43}", minted["container_token"], re.ASCII),
                "Invalid rendezvous credentials.",
            )
            with authority_check(manager, worker, row):
                _start(
                    manager,
                    worker,
                    row,
                    f"{endpoint}/v1/c/{lease}",
                    minted["container_token"],
                    protocol,
                    math.ceil(record["expires"] - time.time()),
                )
            record["active"] = True
            _save(directory, leaf, record)
        except Exception as original:
            # Preserve local and ownership refusals from either step. A transient
            # rollback leaves the protected receipt eligible for reconciliation.
            try:
                _revoke(record, connecting=True)
            except Exception as rollback:
                outcome = classify_failure(rollback, scope="receipt")
                if isinstance(original, WorkerUnavailable) and not (
                    outcome == Outcome.TRANSIENT or isinstance(rollback, WorkerUnavailable)
                ):
                    raise
            raise
        return record


def serve(record, home, worker):
    env = dict(
        bridge_env.copy(),
        DBR_RDV_URL=record["url"],
        DBR_RDV_TOKEN=record["token"],
        RDV_WORKER=record["target"],
        RDV_PROTO=str(record["protocol"]),
    )
    return rdv_proxy.serve(env, portal=(str(home.resolve()), worker))
