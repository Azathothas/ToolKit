"""Enroll the actual UML guest through its verified SSH session, and retire its recorded device."""

import json
import time

from . import compute_session
from . import tailnet_worker as tw
from .compute_draft import local, require


def workers(manager):
    return tw.TailnetWorkers(manager.home, manager.asb, tw.TailnetConfig.from_env(), backend=manager.backend)


def enroll(manager, worker, row, route):
    member = row["compute"]
    persistent = member["guest_options"].get("persistent", False)
    service = workers(manager)
    try:
        api = service.require_api()
    except tw.TailnetUnavailable as exc:
        if persistent or member.get("guest_node") or exc.reason != "oauth_file_not_configured":
            raise
        return "unconfigured"
    cfg = service.config
    host = member["uml_identity"]["name"]

    def ssh(argv, *, data=None, timeout=180):
        result = compute_session.ssh(
            manager, worker, row, route, argv, input=data, capture_output=True, timeout=timeout
        )
        require(result.returncode == 0, "Guest tailnet operation failed.")
        return result.stdout

    status = '"$HOME/.dtn/bin/tailscale" status --json'
    record = member.get("guest_node")
    if record and record.get("node_sha"):
        current = tw._self_facts(json.loads(ssh(["sh", "-c", status])))
        require(
            current["node_id"]
            and tw.sha(current["node_id"]) == record["node_sha"]
            and current["tags"] == [cfg.tag]
            and current["backend"] == "Running"
            and service._confirm_owned(current["node_id"], host, cfg.tag),
            "UML tailnet node changed.",
        )
        return "joined"
    require(not record, "Unsettled guest enrollment. Reap the recorded lease before another enrollment.")
    devices = api.tagged_devices(cfg.tag)
    require(not any(d.get("hostname") == host for d in devices), "Guest tailnet hostname already exists.")
    if persistent:
        ssh(["sudo", "loginctl", "enable-linger", "agent"])
    fallback = cfg.fallback
    install = tw.INSTALL_SCRIPT
    if persistent:
        install = install.replace("--ephemeral --persistence none", "--persistence required")
    ssh(
        ["sh", "-c", 'umask 077; mkdir -p "$HOME/.dtn-k" && cat > "$HOME/.dtn-k/id-helper" && sync'],
        data=tw.ID_HELPER.encode(),
    )
    ssh(
        [
            "sh",
            "-c",
            install,
            "_",
            cfg.tailbridge_url,
            cfg.tailbridge_sha256,
            host,
            cfg.tag,
            cfg.control_relay or "",
            "1" if cfg.derp_ws_stock else "0",
            *((fallback[1], fallback[2]) if fallback else ()),
        ],
        timeout=360,
    )
    local(manager, worker, row)
    record = {
        "host_sha": tw.sha(host),
        "tag": cfg.tag,
        "persistent": persistent,
        "key_expires": time.time() + cfg.key_expiry_s,
    }
    member["guest_node"] = record
    manager._store(worker, row)
    kid, key = api.mint_key(cfg.tag, expiry_s=cfg.key_expiry_s, description="compute guest", persistent=persistent)
    # Only the addressed guest's client receives the one-use credential on its encrypted session's stdin.
    # Never put it in a remote/local file, environment, argv, exception detail or lease receipt.
    try:
        ssh(
            [
                "sh",
                "-c",
                'exec "$HOME/.dtn/bin/tailscale" up --auth-key=file:/dev/stdin --hostname="$1" '
                '--advertise-tags="$2" --ssh --accept-dns=false --accept-routes=false --timeout=120s',
                "_",
                host,
                cfg.tag,
            ],
            data=key.encode("ascii"),
        )
    finally:
        del key
        if kid:
            api.revoke_key(kid)
    current = tw._self_facts(json.loads(ssh(["sh", "-c", status])))
    require(
        current["backend"] == "Running"
        and current["tags"] == [cfg.tag]
        and current["node_id"]
        and service._confirm_owned(current["node_id"], host, cfg.tag),
        "Unverified guest tailnet device.",
    )
    ssh(["sync"])
    local(manager, worker, row)
    record.update(node_sha=tw.sha(current["node_id"]), device_ref=current["node_id"])
    manager._store(worker, row)
    return "joined"


def retire(manager, worker, row):
    record = row["compute"].get("guest_node")
    if not record or record.get("verified_gone"):
        return
    local(manager, worker, row, retiring=True)
    service = workers(manager)
    service.require_api()
    # An ambiguous join retains its lease and requires an exact node receipt before any destructive operation.
    if not record.get("node_sha"):
        matches = [
            d
            for d in service.api.tagged_devices(record["tag"])
            if tw.sha(d.get("hostname") or "") == record["host_sha"]
        ]
        if matches:
            from .compute_guest import direct

            reply = direct(manager, row, ["sh", "-c", '"$HOME/.dtn/bin/tailscale" status --json'])
            require(reply.get("exit_code") == 0, "Unsettled guest enrollment. Verify the original node id.")
            node = tw._self_facts(json.loads(reply["stdout"]))["node_id"]
            require(
                node and len(matches) == 1 and tw._device_id(matches[0]) == node, "Guest node identity unconfirmed."
            )
            record.update(node_sha=tw.sha(node), device_ref=node)
            manager._store(worker, row)
        else:
            require(time.time() > record["key_expires"], "Await expiry of the pending single-use guest key.")
    if record.get("node_sha"):
        device = record.get("device_ref")
        require(isinstance(device, str) and tw.sha(device) == record["node_sha"], "Guest device reference changed.")
        receipt = service._delete_node(record)
        require(
            receipt.get("verified_gone") is True and service.api.device_status(device) == 404,
            "Guest device removal unverified.",
        )
    local(manager, worker, row, retiring=True)
    record["verified_gone"] = True
    manager._store(worker, row)
