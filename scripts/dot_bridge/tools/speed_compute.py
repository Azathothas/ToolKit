# SPDX-License-Identifier: 0BSD
"""Compute workloads using local lease records, recorded service replies and a stdio SSH stand-in."""

import contextlib
import hashlib
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

HERE = Path(__file__).resolve()
CLOCK = time.perf_counter


def guest():
    # Load precisely the bundle delivered by this revision over SSH stdin.
    with tempfile.TemporaryDirectory() as folder:
        data = sys.stdin.buffer
        size = int(data.readline())
        bundle = Path(folder, "peer.zip")
        bundle.write_bytes(data.read(size))
        sys.path.insert(0, str(bundle))
        import copy_peer

        copy_peer.main()


def forward():
    port = int(sys.argv[-2].rsplit(":", 1)[1])
    with socket.create_connection(("127.0.0.1", port)) as sock:

        def input_to_socket():
            while block := os.read(sys.stdin.fileno(), 256 << 10):
                sock.sendall(block)
            sock.shutdown(socket.SHUT_WR)

        threading.Thread(target=input_to_socket, daemon=True).start()
        with sock.makefile("rb", buffering=0) as reader:
            with os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0) as output:
                shutil.copyfileobj(reader, output, length=256 << 10)


def transfer(source, target):
    from dot_bridge import compute_copy
    from dot_bridge.cli import _build_parser

    def launch(end):
        if end.kind == "local":
            return [sys.executable, "-P", "-m", "dot_bridge.copy_peer"]
        return [sys.executable, "-P", str(HERE), "guest"]

    routes = (launch, [sys.executable, "-P", str(HERE), "forward"])
    args = _build_parser().parse_args(["compute", "copy", str(source), "sample.dbr:" + str(target), "--json"])
    with patch.object(compute_copy, "routes", return_value=contextlib.nullcontext(routes)):
        start = CLOCK()
        result, code = compute_copy.command(None, args)
        elapsed = CLOCK() - start
    if code != 0:
        raise RuntimeError("Copy failed")
    return elapsed, result["sent"]


def copy():
    root = Path.cwd()
    source = root / "large"
    # Fill every extent. A sparse file would measure hole detection instead of transfer.
    block = random.Random(42).randbytes(1_000_000)
    with source.open("wb") as stream:
        for _ in range(1000):
            stream.write(block)
    large, sent = transfer(source, root / "large-copy")
    with source.open("rb") as original, (root / "large-copy").open("rb") as copied:
        if (
            sent != 10**9
            or hashlib.file_digest(original, "sha256").digest() != hashlib.file_digest(copied, "sha256").digest()
        ):
            raise ValueError("Large copy differs")
    source.unlink()
    (root / "large-copy").unlink()
    tree = root / "small"
    tree.mkdir()
    for i in range(10_000):
        (tree / f"{i:05d}").write_bytes(i.to_bytes(8))
    small, sent = transfer(tree, root / "small-copy")
    copied = root / "small-copy"
    if len(list(copied.iterdir())) != 10_000 or any(
        (copied / f"{i:05d}").read_bytes() != i.to_bytes(8) for i in range(10_000)
    ):
        raise ValueError("Small copy differs")
    return {"compute copy 1 GB s": large, "compute copy 10000 files s": small}


def leases(manager, row, first):
    """Give each lease a distinct generation, reservation, draft and machine."""
    handles = []
    for n in range(20):
        handle = first if n == 0 else "env-" + f"{n:032x}"
        record = deepcopy(dict(row))
        member = record["compute"]
        member.update(generation=handle, alias=f"sample-{n}", reservation={"session": handle, "worker": handle})
        record.update(environment_id=f"machine-{n}", draft_id=f"draft-{n}")
        member["response"].update(environment_id=record["environment_id"], draft_id=record["draft_id"])
        manager._store(handle, record)
        handles.append(handle)
    return handles


def compute():
    import pytest
    from test_compute_draft import HANDLE, lease
    from test_compute_routes import admitted_row, args_for
    from test_compute_save_pc import pc
    from dot_bridge import compute_admission, compute_calls, compute_save, compute_session, owned_compute

    with pytest.MonkeyPatch.context() as mp:
        fixture = lease.__wrapped__(Path(os.environ["CODEX_HOME"]), mp)
        manager = fixture.m
        row = admitted_row(fixture)
        member = row["compute"]
        identity = dict(
            boot_id=member["ssh"]["boot_id"],
            port=member["ssh"]["port"],
            daemon=True,
            complete_tables=True,
            lease_listening=True,
            lease_loopback_only=True,
            lease_socket_owned=True,
            penalty_exempt=["127.0.0.1/32,::1/128"],
        )
        execute_fixture = manager.service.execute.side_effect

        def execute(env_id, argv, **options):
            if compute_session.GUEST_IDENTITY in argv:
                return {"exit_code": 0, "stdout": json.dumps(identity)}
            return execute_fixture(env_id, argv, **options)

        manager.service.execute.side_effect = execute
        portal = dict(
            container_port=8080,
            protocol="PORTAL_PROTOCOL_HTTP",
            access=dict(scope="PORTAL_SCOPE_OWNER"),
            url=member["ssh"]["origin"],
        )
        replies = {
            "EnvironmentService/ListPortals": dict(portals=dict(values=[portal])),
            "EnvironmentService/ReadEnvironmentSpec": dict(
                spec=dict(
                    install_script=fixture.cfg["install_script"], lease_expires_at=dict(seconds=int(member["grant"]))
                )
            ),
        }
        manager.asb.unary.side_effect = lambda name, request, **options: replies[name]

        def ssh(*args, **kwargs):
            return subprocess.run([sys.executable, "-I", "-c", "pass"], check=True)

        mp.setattr(compute_session, "ssh", ssh)
        start = CLOCK()
        receipt, code = compute_admission.connect(manager, args_for())
        login = CLOCK() - start
        if code or receipt is not None:
            raise RuntimeError("Login failed")
        saved = pc.__wrapped__(SimpleNamespace(param="plain"), fixture, Path.cwd(), mp, None)
        start = CLOCK()
        receipt, code = compute_save.save(manager, HANDLE, saved.dest)
        elapsed = CLOCK() - start
        if code or not Path(receipt["snapshot_manifest"]).is_file():
            raise RuntimeError("Save failed")
        handles = leases(manager, row, HANDLE)
        mp.setattr(owned_compute, "Environments", lambda *a: manager)
        fixture.service.list.return_value = [fixture.cfg]
        mp.setattr(owned_compute, "ConfigService", lambda asb: fixture.service)
        start = CLOCK()
        result, code = compute_calls.inventory(manager)
        listed = CLOCK() - start
        observed = {r["name"] for r in result["resources"] if r["kind"] == "draft" and r["source"] == "live"}
        if code or observed != set(handles):
            raise ValueError("Lease inventory incomplete")
    return {"compute login ms": login * 1000, "compute save ms": elapsed * 1000, "compute list 20 ms": listed * 1000}


def timer():
    from speed_timer import measure

    return measure()


if __name__ == "__main__":
    {"guest": guest, "forward": forward}[sys.argv[1]]()
