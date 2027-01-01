# SPDX-License-Identifier: 0BSD
"""Send a private staging operation to a prepared lease over pinned SSH."""

import base64
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import zlib

from . import compute_clone_activate as activate
from . import compute_clone_files as files
from . import compute_clone_guest as guest
from . import compute_clone_packages as packages
from . import compute_clone_prepared as prepared
from .compute_clone_proof import scoped_blockers
from . import compute_clone_routes as routes

MODULES = (
    "compute_clone_wire",
    "compute_clone_activate",
    "compute_clone_files",
    "compute_clone_guest",
    "compute_clone_identity",
    "compute_clone_sparse",
    "compute_clone_packages",
    "compute_clone_prepared",
    "compute_clone_routes",
    "compute_clone_proof",
    "ssh_family",
    "ssh_guard",
    "ssh_keeper",
    "registry",
    "copy_policy",
    "replace_files",
    "replace_repos",
)
BOOT = """import base64,json,sys,tempfile,zlib
from pathlib import Path, PurePosixPath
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


def program(request, *, root=PurePosixPath("/"), private=None):
    modules = {name: Path(__file__).with_name(name + ".py").read_text(encoding="utf-8") for name in MODULES}
    raw = json.dumps([modules, request, root.as_posix(), private.as_posix() if private else None]).encode("ascii")
    payload = base64.b64encode(zlib.compress(raw)).decode("ascii")
    return BOOT.replace("b64decode(DATA)", f"b64decode('{payload}')").encode("ascii")


class RemoteError(ValueError):
    def __init__(self, code, detail=""):
        self.detail = detail
        self.code = code
        super().__init__(detail or code)


def fenced_call(argv, payload, env, final):
    import tempfile
    from . import ssh_family

    with (
        tempfile.TemporaryFile() as errors,
        ssh_family.open_ssh(argv, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors) as child,
    ):
        child.stdin.write(str(len(payload)).encode() + b"\n" + payload)
        child.stdin.flush()
        first = child.stdout.readline()
        locked = first == b"last-pass\n"
        if locked:
            final()
            child.stdin.write(b"locked\n")
            child.stdin.flush()
            first = b""
        child.stdin.close()
        out = first + child.stdout.read()
        code = child.wait()
        errors.seek(0)
        if not locked and not code and "error" not in json.loads(out):
            raise RemoteError("clone_response_unconfirmed")
        return subprocess.CompletedProcess(argv, code, out, errors.read())


def call(argv, request, env=None, timeout=900, final=None):
    from . import ssh_family

    try:
        reply = (
            fenced_call(argv, program(request), env, final)
            if final
            else ssh_family.run(
                argv, input=program(request), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, env=env
            )
        )
        if reply.returncode == 0:
            out = json.loads(reply.stdout)
            if not isinstance(out, dict):
                raise RemoteError("clone_response_unconfirmed")
            if set(out) == {"value"}:
                return out["value"]
            if out.get("error") in {
                "clone_disk_changed",
                "clone_staging_conflict",
                "clone_source_changed",
                "clone_transport_failed",
                "clone_response_unconfirmed",
            }:
                raise RemoteError(out["error"], out.get("detail", ""))
        else:
            raise RemoteError("clone_response_unconfirmed", routes.diagnostic(reply.stderr))
    except RemoteError:
        raise
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass
    raise RemoteError("clone_response_unconfirmed")


def installed_packages():
    return guest.packages(lambda *args: guest.query(*args) or "", set())


def serve(request, root, private):
    try:
        if not re.fullmatch("[0-9a-f]{24}", request["id"]):
            raise files.Conflict("Invalid reservation.")
        if not routes.same_disk(root, request["kind"], request["disk_hash"]):
            return {"error": "clone_disk_changed"}
        cleaning = request["verb"] == "clean-source"
        if cleaning and not os.path.lexists(private):
            return {"value": True}
        private.mkdir(mode=0o700, parents=True, exist_ok=True)
        routes.valid_place(private)
        folder = private / request["id"]
        if cleaning and not os.path.lexists(folder):
            return {"value": True}
        folder.mkdir(mode=0o700, exist_ok=True)
        routes.valid_place(folder)
        verb, body = request["verb"], request["body"]
        if verb == "ping":
            result = True
        elif verb == "stage" or cleaning:
            with files.stage_lock(folder / "source"):
                prepared.prepare_source(folder, request["disk_hash"], cancel=cleaning)
                result = True if cleaning else stage(root, folder, request)
        elif verb == "activate":
            with files.stage_lock(folder / "stage.receipt"):
                receipt = json.loads((folder / "stage.receipt").read_bytes())
                current = receipt["previous"]
                before = guest.inventory(
                    root, host_pins=body.get("host_pins", []), privileged=getattr(os, "geteuid", lambda: 1)() == 0
                )
                expected = body["digest"]
                if activate.digest(current) != expected:
                    raise files.Conflict("Another manifest owns the staging tree.")
                installed = folder / "activated.json"
                try:
                    prior = json.loads(installed.read_bytes())
                except FileNotFoundError:
                    prior = {}
                activate.remove_previous(root, prior, current, before)
                # Record the paths before the first live write. A retry verifies each stale leaf before removing it.
                prepared.save(installed, current)
                live = activate.install(root, folder / "stage", current, before, body["units"])
                prepared.save(folder / "settings.json", dict(units=body["units"], packages=body["packages"]))
                result = dict(equal=live == current, entries=len(live))
        elif verb == "confirm-live":
            current = json.loads((folder / "activated.json").read_bytes())
            settings = json.loads((folder / "settings.json").read_bytes())
            wanted = {(r["manager"], r["name"], r["version"]) for r in settings["packages"]}
            result = (
                activate.live_proof(root, current, body["digest"])
                and set(map(tuple, settings["units"])).issubset(map(tuple, activate.units()))
                and wanted <= guest.observed(installed_packages())
            )
        elif verb == "confirm-source":
            source = guest.inventory(
                root,
                unit_states=True,
                host_pins=body["host_pins"],
                with_secrets=body["with_secrets"],
                privileged=getattr(os, "geteuid", lambda: 1)() == 0,
            )
            wanted = {(r["manager"], r["name"], r["version"]) for r in body["packages"]}
            result = (
                not scoped_blockers(source, privileged=getattr(os, "geteuid", lambda: 1)() == 0)
                and prepared.settings_digest(source) == body["source_settings"]
                and source["enabled_units"] == body["units"]
                and guest.observed(source["packages"]) == wanted
                and activate.digest(files.snapshot(root, source)) == body["digest"]
            )
        elif verb == "packages":
            with files.stage_lock(folder / "stage.receipt"):
                result = packages.restore(body["packages"], installed_packages)
        else:
            result = prepared.destination(
                verb,
                body,
                folder / "stage",
                private,
                lambda: guest.inventory(root, privileged=getattr(os, "geteuid", lambda: 1)() == 0),
            )
        if verb in ("confirm-source", "confirm-live") and result is True and body.get("package_paths"):
            result = {"package_digest": activate.package_digest(root, body["package_paths"])}
        return {"value": result}
    except RemoteError as exc:
        return {"error": exc.code, "detail": exc.detail}
    except files.Changed:
        return {"error": "clone_source_changed"}
    except routes.TransportError as exc:
        return {"error": "clone_transport_failed", "detail": str(exc)}
    except (ConnectionError, TimeoutError):
        return {"error": "clone_transport_failed"}
    except (OSError, ValueError, TypeError, KeyError):
        return {"error": "clone_staging_conflict"}


def control(paths, interpreter, identity, verb, data):
    # Lost install receipts require explicit reconciliation. Staging apply is receipt-idempotent.
    last = "No available route"
    for name in list(paths) * 2:
        road = paths[name]
        try:
            value = call([*road[:-1], interpreter], dict(identity, verb=verb, body=data), timeout=None)
        except RemoteError as exc:
            if exc.code != "clone_response_unconfirmed":
                raise
            last = f"{name} {verb}: {exc}"
            if verb in ("packages", "activate"):
                break
        else:
            ordered = {name: road, **paths}
            paths.clear()
            paths.update(ordered)
            return value
    raise RemoteError("clone_response_unconfirmed", last)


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

    identity = dict(target, id=request["id"])
    paths = roads.copy()

    def remote(verb, data):
        return control(paths, interpreter, identity, verb, data)

    def inspect():
        return guest.inventory(
            root,
            host_pins=body.get("host_pins", ()),
            unit_states=True,
            with_secrets=body.get("with_secrets") is True,
            privileged=getattr(os, "geteuid", lambda: 1)() == 0,
        )

    if remote("ping", {}) is not True:
        raise files.Conflict("The destination disk did not confirm the control path.")
    package_result = remote("packages", {"packages": installed_packages()})
    assessment = (
        {"assess": lambda survey: scoped_blockers(survey, privileged=body.get("privileged", False))}
        if body.get("activate")
        else {}
    )
    if body.get("wait_for_lock"):

        def final():
            import sys

            print("last-pass", flush=True)
            if sys.stdin.buffer.readline() != b"locked\n":
                raise RemoteError("clone_response_unconfirmed")

        assessment["final"] = final
    report = prepared.stage(
        root, folder, inspect, lambda archive: routes.transfer(archive, roads), remote, **assessment
    )
    if body.get("activate"):
        proof = report["proof"]
        # The full coverage report includes the limits of optional package tools, mounts and base-image metadata.
        # None of those is a receipt for an installed file. Compare the selected live entries independently.
        blockers = [
            r
            for r in proof["missing"]
            if (body.get("privileged") or r["reason"] not in ("requires another owner", "requires another group"))
            and r["reason"]
            not in {
                "restore through the package manager",
                "recreate accounts on the destination",
                "external mount excluded",
            }
        ]
        settings = set(proof["settings_to_verify"]) - {"units", "crontabs"}
        if not (
            blockers
            or settings
            or proof["differ"]
            or package_result["missing"]
            or proof["missing_packages"]
            or report["blockers"]
            or report["package_paths_missing"]
        ):
            live = remote(
                "activate",
                dict(
                    units=report["enabled_units"],
                    packages=package_result["equal"],
                    digest=report["digest"],
                    host_pins=body.get("target_pins", []),
                ),
            )
            if live.get("equal") is True and live["entries"] == len(proof["equal"]):
                report["activation"] = dict(state="verified", name_moved=False, entries=live["entries"])
        if "activation" not in report:
            report["activation"] = dict(state="unverified", name_moved=False)
    report["packages"] = package_result
    return report
