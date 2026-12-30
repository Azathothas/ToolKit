# SPDX-License-Identifier: 0BSD
"""Send a private staging operation to a prepared lease over pinned SSH."""

import base64
import json
import os
from pathlib import Path
import re
import subprocess
import zlib

from . import compute_clone_files as files
from . import compute_clone_guest as guest
from . import compute_clone_packages as packages
from . import compute_clone_prepared as prepared
from . import compute_clone_routes as routes

MODULES = (
    "compute_clone_wire",
    "compute_clone_files",
    "compute_clone_guest",
    "compute_clone_identity",
    "compute_clone_sparse",
    "compute_clone_packages",
    "compute_clone_prepared",
    "compute_clone_routes",
    "compute_clone_proof",
    "replace_files",
    "replace_repos",
)
BOOT = """import base64,json,sys,tempfile,zlib
from pathlib import Path
mods,request,root,private=json.loads(zlib.decompress(base64.b64decode(DATA)))
with tempfile.TemporaryDirectory() as d:
    package=Path(d)/"dot_bridge"
    package.mkdir()
    (package/"__init__.py").touch()
    for name,source in mods.items():
        (package/(name+".py")).write_text(source,encoding="utf-8")
    sys.path.insert(0,d)
    from dot_bridge.compute_clone_wire import serve
    result=serve(request,Path(root),Path(private) if private else Path.home()/".cache"/"dot-bridge-clone")
    print(json.dumps(result))
"""


def program(request, *, root=Path("/"), private=None):
    modules = {name: Path(__file__).with_name(name + ".py").read_text(encoding="utf-8") for name in MODULES}
    raw = json.dumps([modules, request, str(root), str(private) if private else None]).encode("ascii")
    payload = base64.b64encode(zlib.compress(raw)).decode("ascii")
    return BOOT.replace("b64decode(DATA)", f"b64decode('{payload}')").encode("ascii")


class RemoteError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def call(argv, request, env=None, timeout=900):
    try:
        reply = subprocess.run(
            argv, input=program(request), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout, env=env
        )
        if reply.returncode == 0:
            out = json.loads(reply.stdout)
            if "value" in out:
                return out["value"]
            if out.get("error") in {
                "clone_disk_changed",
                "clone_staging_conflict",
                "clone_source_changed",
                "clone_transport_failed",
            }:
                raise RemoteError(out["error"])
    except RemoteError:
        raise
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass
    raise RemoteError("clone_response_unconfirmed")


def serve(request, root, private):
    try:
        if not re.fullmatch("[0-9a-f]{24}", request["id"]):
            raise files.Conflict("Invalid reservation.")
        if not routes.same_disk(root, request["kind"], request["disk_hash"]):
            return {"error": "clone_disk_changed"}
        private.mkdir(mode=0o700, parents=True, exist_ok=True)
        routes.valid_place(private)
        folder = private / request["id"]
        folder.mkdir(mode=0o700, exist_ok=True)
        routes.valid_place(folder)
        verb, body = request["verb"], request["body"]
        if verb == "stage":
            with files.stage_lock(folder / "source"):
                result = stage(root, folder, request)
        elif verb == "packages":

            def installed():
                return guest.inventory(root)["packages"]

            with files.stage_lock(folder / "stage.receipt"):
                result = packages.restore(body["packages"], installed)
        else:
            result = prepared.destination(
                verb,
                body,
                folder / "stage",
                private,
                lambda: guest.inventory(root, privileged=getattr(os, "geteuid", lambda: 1)() == 0),
            )
        return {"value": result}
    except RemoteError as exc:
        return {"error": exc.code}
    except files.Changed:
        return {"error": "clone_source_changed"}
    except (ConnectionError, TimeoutError):
        return {"error": "clone_transport_failed"}
    except (OSError, ValueError, TypeError, KeyError):
        return {"error": "clone_staging_conflict"}


def stage(root, folder, request):
    body = request["body"]
    target = body["target"]
    if target["disk_hash"] == request["disk_hash"]:
        raise files.Conflict("The disks must be distinct.")
    roads = routes.ssh_roads(body["config"], body["aliases"], jump=body.get("jump"), disk=target)

    interpreter = "python3 -IB -"
    if body.get("privileged"):
        roads = {key: [*argv[:-1], "sudo -n -H -- " + argv[-1]] for key, argv in roads.items()}
        interpreter = "sudo -n -H -- " + interpreter

    def remote(verb, data):
        # The data goes by the measured route. Each control word needs one confirmed receiver.
        for road in roads.values():
            try:
                return call(
                    [*road[:-1], interpreter], dict(target, id=request["id"], verb=verb, body=data), timeout=None
                )
            except RemoteError as exc:
                if exc.code != "clone_response_unconfirmed":
                    raise
                # A lost reply to an installation cannot authorize another installation.
                if verb == "packages":
                    raise
        raise RemoteError("clone_response_unconfirmed")

    def inspect():
        return guest.inventory(
            root,
            host_pins=body.get("host_pins", ()),
            with_secrets=body.get("with_secrets") is True,
            privileged=getattr(os, "geteuid", lambda: 1)() == 0,
        )

    package_result = remote("packages", {"packages": inspect()["packages"]})
    report = prepared.stage(root, folder, inspect, lambda archive: routes.transfer(archive, roads), remote)
    report["packages"] = package_result
    return report
