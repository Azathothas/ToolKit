"""Control a lease's UML kit using the authenticated environment service."""

import base64
import hashlib
import json
import re
import secrets
import shlex
import sys
import time
import zlib
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from .compute_exchange import host_command
from . import compute_keys, compute_record
from .cloud_env import check_command
from .cloud_worker_env import COMPUTE_CONFIG_NAME, require_compute_config
from .compute_draft import local, operation, require, side_lock
from .compute_errors import stderr_detail
from .compute_machine import OLD_BUILDS, OLD_KERNELS, old_kernel, old_kernel_lines, old_router  # noqa: F401
from .compute_session import after_mark, handle_of
from .errors import BridgeError

KIT = Path(__file__).with_name("guest_kit")
FILES = (
    "release_cache.py",
    "endpoint.py",
    "portal.py",
    "guest-up",
    "guest_up.py",
    "sizing.py",
    "verify.py",
    "ssh_client.py",
    "trust.py",
    "podnet.py",
    "pins.env",
    "tls_drill.sh",
)


# One kit is all of its files together (kit_digest). A guest runs with the whole kit that started it, never with a mix.
# After a change of a kit file run `python tools/kit_pins.py settle`. It writes these values.
KIT_DIGEST = "6d7d274eeb4b1ee227deba914b1fb8e64dd90d18abf5cf8c9d214e4c8b16eeff"  # PinnedSha256
STAGE_DIGEST = "7f484187ca42eb156b988a63a54c2b76aaf879d7c25a014fc3dc166aa3e1d5b3"  # PinnedSha256
# The first release whose programs know this kit. After a change of the kit it is the next one.
KIT_SINCE = (0, 2, 7)
# Kits of machines that can still run, each with the commit that had it. A guest keeps its kit until its next start.
PREVIOUS_KITS = (
    "3bce217c29c7297335ec2acd9f9666de4d72f804740841bf73d1bbf3c4b45ee0",  # PinnedSha256, release 0.2.5 and 0.2.6
    "e7e809b42c2ed4e9238e701c53076323b67e49f83e482ea3e52bafaceaa8f194",  # PinnedSha256, e3b40b21
    "cf6820c8e42a7604966406d74b76449d4708e1c7025e73bdff425cce0da30314",  # PinnedSha256, release 0.2.3 and 0.2.4
    "4b9af05e97e9911565961117e510f26c14e855bc369eae6c15de346f8db588d1",  # PinnedSha256, 1c8386aa
    "5a89bedce941823ac33ad2e52a8802247733c2587464bc0f32eedf6d6471a9fd",  # PinnedSha256, 02daa794
    "6a9393e65056b659fbfc84b55db41c16ae71dd0ad0731519a61232d907b1939b",  # PinnedSha256, 1ca6a4a2
    "a6a107744c696e1905aa9e9b401b9fdcf21d2ff1ad1bc1fbebed2481db799d6e",  # PinnedSha256, 25a5a712
    "e0e55406060d05e4a6411d4bc44004cb2ea703909ad1a716358a76aac8ee4984",  # PinnedSha256, 02ce976f
    "7097f70005a453fb4c019a80549b72e9a79dd5bd204246259e529aa79cc861f2",  # PinnedSha256, a candidate of 0.2.1
    "8a5d910c586343dedb6b6cdf93e6a6bcbcf08bfd7916b07dbc0b48d8af4f0e79",  # PinnedSha256, 5e11eadb
    "86c5d521775f494e585efdd520eb9d4297308face470f555783f438b2911a168",  # PinnedSha256, c9ff446a
    "0d08e074ccb7daf3dd06e336207829a3e4d0c021eefc804b3d280745b09924dd",  # PinnedSha256, f455e0c9
    "139a00beeac4f0a99bf4712d59beb48d8210e3ba5d021b92079e95abf0efc184",  # PinnedSha256, release 0.2.0
    "16be8ffb629ca93e2853292d37a661e5acc9ae3597dc166b900078d61a2bb1f5",  # PinnedSha256, 3c91acde
    "454c4d203ab8d1cd97381fea8a84141ee73e0334f9d69cf16eae9f065de674d0",  # PinnedSha256, 8cd58b7f
    "a6daa793777e6d1c5def73ca9fd46c4b11355908cbd43841ad4b023de49ee564",  # PinnedSha256, e65aeef2
    "3057a15127a353f310ec6ec61f7a19d9bb272c0d202f73ee5f46a3af922aaed7",  # PinnedSha256, 49bf550c
    "dbdfe108ed4bc90c39e21446ddf313c6e76898f2ceb5f79fc605122f7b426309",  # PinnedSha256, 78087452
    "7d8ea24dbbc3ca424259b7bd3179c49d7da41e87cbb88f6d1acdb2ec45f4f95e",  # PinnedSha256, 53fb3c36
    "e0b7900e6d370a150a24fc9536f14c7fd3a7b35f963b79b8508b60efeb7fadc5",  # PinnedSha256, 85112e00
    "71be01ca0933a66ca0aadc4434f7622f6a5af8fe9888383e31c3839cd4ac118c",  # PinnedSha256, 81fa07a4
    "7aa610bd5f0eb12de3fd6c59ce52ec592b94cadc0f01a10b179b269370cd0652",  # PinnedSha256, 44fab400
    "74c2b10417b7c08671459377eeb9d6fd182f723ca66311a393e8bfd4060c1fc7",  # PinnedSha256, 5b773586
    "6c4937998e7e964f3469c3057037d34717e2032161832283def9390f87257621",  # PinnedSha256, a0a64210
    "b3da3b3f49987b261c2258c0fd627153f61ffbc47780981987e93283f4fb86e7",  # PinnedSha256, ac16c41d
    # The same with only the router pin moved by hand to v0.4.0-beta.29.
    "d30d89e531d55028c86c158e58639ad01078d722e77d371681b691d4eb8ae63a",  # PinnedSha256, 53fb3c36
    "0b4ff54ca4ca43475bacb3ac61591e48a1354d3eb69b506acb14518c3cd5739e",  # PinnedSha256, 85112e00
    "3ddf773a3a1466dc7d7ab3bd0f2875359ad475b7a4e405ac7d25f1c07be818ad",  # PinnedSha256, 81fa07a4
    "238fc49f0514c4aa0f6398834bda85b6e28bd55a0a36a8e6b827012b35327f0f",  # PinnedSha256, 44fab400
    "72849fc99d7640dde9075f421b436a728c44e3eb406b7316669918b88e0bd8f9",  # PinnedSha256, 5b773586
    "8a8053cba4cd9ad847b2df1fbdeca472a4c6d7a2c354f19343e94411b76bdd47",  # PinnedSha256, a0a64210
    "79e5d694c7d5dc40b5898e94d18e413ed2943d738e5e90e7221daf2adf1fba28",  # PinnedSha256, ac16c41d
)
# Only for a lease of an earlier recipe (compute_draft.prior_recipe).
PRIOR_RECIPE_KITS = (
    "ea2f1c8b09fe80d8867f60e52c114d9c1be38a20d9bb0378e7ea61975572b2a9",  # PinnedSha256, 2fd57546
)

# The kit's exit status when a guest step timed out while the guest was saturated (EX_TEMPFAIL, CMP-40).
GUEST_BUSY_EXIT = 75
# This version does not know the kit on the machine. A guest that runs keeps it, and one that is shut down gets ours.
KIT_CHANGED_EXIT = 76
# No guest runs, or it is about to be restarted, and the lease has the files of an earlier kit.
KIT_OLDER_EXIT = 77
# This version does not know the kit on the machine, but it is the one that a program of this PC wrote down.
KIT_ANOTHER_EXIT = 78
# This version does not know the kit, and the program that began to put it there has not written down what it is.
KIT_UNCONFIRMED_EXIT = 79
UNCONFIRMED = "unconfirmed"
ANOTHER_VERSION = (
    "Looked after by a newer version of dot_bridge on this PC. This older program leaves the machine alone. Update it, "
    "or start the app again that runs it."
)


def route_settings(home, args):
    via = getattr(args, "via", None)
    if not via and getattr(args, "net", None) == "passt":
        via = "out"  # The command line wins over a saved way, and passt has only this one.
    via = via or environment_route()
    fallback = False if getattr(args, "no_fallback", False) else getattr(args, "guest_fallback", None)
    if not via or fallback is None:
        profile = saved_route(home)
        via = via or profile.get("guest_via", "out")
        fallback = profile.get("guest_fallback", True) if fallback is None else fallback
    require(type(fallback) is bool, "Invalid guest_fallback in config.toml. Use true or false.")
    require(via in ("warp", "out"), "Invalid guest_via in config.toml. Choose warp or out.")
    require(getattr(args, "net", None) != "passt" or via != "warp", "WARP needs podnet. Omit --net passt.")
    return {"via": via, "fallback": fallback}


def saved_route(home):
    """[dot_bridge.compute] of the profile. A file that nobody can read may ask for WARP without fallback, so a guest
    never starts on the readable way because of it."""
    from .podssh_login import read_settings

    try:
        return read_settings(home)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise BridgeError(
            f"Cannot read {home / 'config.toml'} ({type(exc).__name__}), which can hold guest_via and guest_fallback. "
            "Repair the file, or give both --via and --no-fallback.",
            code="invalid_input",
        ) from exc


def route_option(cfg=None):
    """A legacy lease with no recorded wish must defer to the disk."""
    via = environment_route() if cfg is None else cfg.get("via")
    options = ["--via", via] if via else []
    if cfg and not cfg.get("fallback", True):
        options.append("--no-fallback")
    return options


def environment_route():
    from .registry import process as bridge_env

    via = (bridge_env.get("DOT_BRIDGE_GUEST_PODNET_VIA") or "").strip().lower()
    require(via in {"", "warp", "out"}, "DOT_BRIDGE_GUEST_PODNET_VIA must be warp or out.")
    return via


def payload():
    return {name: (KIT / name).read_bytes().replace(b"\r\n", b"\n") for name in FILES}


# Linux takes at most 131,071 bytes in one argument. A longer kit goes through a file.
KIT_ARGUMENT_BYTES = 100_000


def packed_kit(manager, row, kit):
    """The argument that stage.py unpacks."""
    files = json.dumps({name: body.decode("latin-1") for name, body in kit.items()})
    packed = base64.b64encode(zlib.compress(files.encode(), 9))
    if len(packed) <= KIT_ARGUMENT_BYTES:
        return packed.decode("ascii")
    path = "/tmp/.dot-bridge-kit-" + secrets.token_hex(16)
    from .upload_slots import upload

    upload(lambda: manager.service.write_file(row["environment_id"], path, packed))
    return f"file:{path}:{hashlib.sha256(packed).hexdigest()}"


def kit_digest(digests):
    """One value for a whole kit, from the digest of each file. stage.py and VERIFY do the same on the machine."""
    return hashlib.sha256(json.dumps(digests, sort_keys=True).encode()).hexdigest()


def read_kit():
    """(the files, stage.py) as this program was built with them. An installation can replace its files in place while
    a process runs. Then its old code would send new files, or half of each."""
    from .distribution import CHECKOUT

    files, stage = payload(), (KIT / "stage.py").read_bytes().replace(b"\r\n", b"\n")
    whole = kit_digest({name: hashlib.sha256(body).hexdigest() for name, body in files.items()})
    require(
        CHECKOUT or (whole, hashlib.sha256(stage).hexdigest()) == (KIT_DIGEST, STAGE_DIGEST),
        "The files of dot_bridge changed while this program ran, for example by an update. Nothing was sent to the "
        "machine. Run the command again, or start the app again that runs dot_bridge.",
        "program_replaced",
    )
    return files, stage.decode("utf8")


def known_kits(member):
    """The whole kits that the bridge accepts on this lease, the present one first."""
    from .compute_draft import prior_recipe

    return [KIT_DIGEST, *PREVIOUS_KITS, *(PRIOR_RECIPE_KITS if prior_recipe(member) else ())]


def of_another_version(member):
    """A program of this PC put a kit on this lease that this one does not know. Versions since 0.2.3 write its digest
    into the record, and each version knows the kits before it, so that program is newer. It looks after the guest."""
    kit, refusal = member.get("guest_kit"), member.get("refusal") or {}
    changed = refusal.get("reason") == "guest_kit_changed"  # The guest was asked, and it has another one.
    return (
        "guest_options" in member
        and not (changed and refusal.get("revision") == member.get("admission_revision", 0))
        and isinstance(kit, str)
        and re.fullmatch("[0-9a-f]{64}", kit) is not None
        and kit not in known_kits(member)
    )


def kit_on_record(member):
    """What this PC wrote down about the kit, for VERIFY. Without a list of its files it has those of this version."""
    names = member.get("guest_kit_files")
    return {"kit": member.get("guest_kit"), "files": names if isinstance(names, list) else list(FILES)}


def execute(manager, row, argv, timeout, **kwargs):
    reply = host_command(
        manager, row, argv, cwd="/workspace", output_bytes_cap=8192, timeout_ms=timeout * 1000, **kwargs
    )
    status = reply.get("exit_code")
    if status == GUEST_BUSY_EXIT or status is None:
        # A guest busy with heavy disk or CPU work answers late; that is no evidence about the lease. Report it
        # as transient so the last proof is kept and the next timer tick checks again (CMP-40). A missing exit
        # status means the service ended the command at its timeout: the outcome is unknown, not a refusal.
        detail = stderr_detail(reply.get("stderr"), child=True, limit=400)
        raise BridgeError(
            "The UML guest is busy and did not answer in time. The lease keeps its admission and is checked "
            "again shortly. " + (detail or "The guest kit command did not finish within its time limit."),
            code="cloud_env_busy",
            details={"reason": "guest_busy", "retry_after_s": 30},
        )
    if status != 0:
        # The kit reports its stage, program, exit status and a scrubbed stderr tail (CMP-17). The timer starts a guest
        # that does not run or answer, and asks again after any other failure.
        detail = stderr_detail(reply.get("stderr"), child=True, limit=800)
        if OTHER_IMAGE.search(detail):
            detail = other_image_text(row["compute"])
        require(
            False,
            "Guest kit operation failed. " + (detail or "Check the private installer log."),
            "guest_kit_changed"
            if status == KIT_CHANGED_EXIT
            else "guest_kit_older"
            if status == KIT_OLDER_EXIT
            else "guest_kit_of_another_version"
            if status == KIT_ANOTHER_EXIT
            else "guest_kit_unconfirmed"
            if status == KIT_UNCONFIRMED_EXIT
            else "guest_unavailable",
        )
    return reply["stdout"].strip()


def kit_pins(files):
    lines = (line.split()[0] for line in files["pins.env"].decode().splitlines() if line.startswith("PIN_"))
    return dict(line.split("=", 1) for line in lines)


# stage.py found a file in the image that no pin of this program names. podnet is not in the list: a start fetches it.
OTHER_IMAGE = re.compile(r"\bincorrect guest artifact: (?:setup\.sh|kit\.pin|resize2fs|debugfs|e2fsck)\b")


def image_command(member):
    """The command that makes the image of this lease's configuration again."""
    name = (member.get("publication") or {}).get("name") or COMPUTE_CONFIG_NAME
    return f'dot_bridge configuration update --compute-configuration "{name}"'


def other_image_text(member):
    return (
        "The image of this configuration was made by a newer version of dot_bridge. Use that "
        f"version, or make the image again with {image_command(member)}."
    )


def input_digests(files):
    """{name: digest} of the installer and the manifest that the pins of this kit name as current."""
    pins = kit_pins(files)
    return {"setup.sh": pins["PIN_SETUP_SH"], "kit.pin": pins["PIN_KIT_PIN"]}


def own_inputs(files):
    """{name: bytes} of the same two, from this program."""
    from .compute_guest_bake import packaged_inputs

    own = packaged_inputs()
    require(
        {name: hashlib.sha256(data).hexdigest() for name, data in own.items()} == input_digests(files),
        "The files of dot_bridge changed while this program ran, for example by an update. Nothing was sent to the "
        "machine. Run the command again, or start the app again that runs dot_bridge.",
        "program_replaced",
    )
    return own


# What the image was baked with, by its approved manifest. Only for an older one it also says what the lease has.
MANIFEST_CHECK = """
import hashlib,json,sys
from pathlib import Path
raw=(Path.home()/".local/share/dot-bridge-cloud-worker/compute-manifest.json").read_bytes()
if hashlib.sha256(raw).hexdigest()!=sys.argv[1]: raise ValueError("publication changed")
files=json.loads(raw)["files"]
required=("setup.sh","kit.pin","debugfs","resize2fs","e2fsck","proxy-ca.pem","proxy-ca.sha256","bwrap","releases")
if not all("uml/"+n in files for n in required):
    raise ValueError("guest inbox is not part of the approved publication")
pin=Path("/workspace/compute-guest-in/proxy-ca.sha256").read_bytes()
if hashlib.sha256(pin).hexdigest()!=files["uml/proxy-ca.sha256"][1]:
    raise ValueError("published guest proxy CA pin changed")
pin=pin.decode("ascii").strip()
older=[name for name,digest in json.loads(sys.argv[3]).items() if files["uml/"+name][1]!=digest]
router=sys.argv[5]
if older or router and files.get("uml/podnet",[0,0])[1]!=router:
    import os,socket
    root=Path("/workspace")/sys.argv[2]
    with socket.socket(socket.AF_UNIX) as s:
        s.setblocking(False)
        try:
            # The descriptor keeps the path short.
            s.connect("/proc/self/fd/%d/guest.sock" % os.open(root,os.O_DIRECTORY)); runs=True
        except BlockingIOError: runs=True
        except (FileNotFoundError,ConnectionRefusedError): runs=False
    have=[]
    if not runs or sys.argv[4]=="restart":
        baked=Path("/workspace/compute-guest-in/releases")
        if baked.is_dir(): have.extend(p.name for p in baked.iterdir())
        for p in (root/"vm/bin/linux",root/"vm/bin/passt",root/"in/podnet",Path("/workspace/compute-guest-in/podnet")):
            if p.is_file():
                with p.open("rb") as stream: have.append(hashlib.file_digest(stream,"sha256").hexdigest())
        if (root/"vm/root.ext4").is_file(): have.append("root.ext4.zst")
        for p in (root/"fetched").glob("?"*64):
            if p.name in have or not p.is_file(): continue
            try:
                with p.open("rb") as stream:
                    if hashlib.file_digest(stream,"sha256").hexdigest()==p.name: have.append(p.name)
            except FileNotFoundError: pass
    pin+=" "+json.dumps(dict(older=older,have=have,runs=runs))
print(pin)
"""


def look_at_image(manager, worker, row, files, net, *, restarting=False):
    """(the CA pin of the publication, what an image with older files has or None)."""
    spec = row["compute"]["publication"]["manifest"]
    argv = [
        "python3",
        "-IB",
        "-c",
        MANIFEST_CHECK,
        spec,
        worker,
        json.dumps(input_digests(files)),
        "restart" if restarting else "stage",
        kit_pins(files)["PIN_PODNET"] if net == "podnet" else "",
    ]
    pin, _, older = execute(manager, row, argv, 60).partition(" ")
    return pin, json.loads(older) if older else None


def fetch_files(manager, worker, row, seen, own, net, *, runs=False):
    """Bring what the current manifest names and neither the image nor the lease has, checked by its digest."""
    from .compute_guest_bake import megabytes
    from .compute_repeat import tell
    from .guest_kit import release_cache

    manifest = own["kit.pin"].decode("ascii")
    files = release_cache.wanted(manifest)
    if net != "podnet":
        files.pop("podnet", None)
    missing = {name: source for name, source in files.items() if not {name, source[0]} & set(seen["have"])}
    if not missing:
        return
    size, names = megabytes(missing), ", ".join(missing)
    name = (row["compute"].get("publication") or {}).get("name") or "this configuration"
    tell(
        f"The image of {name!r} is older than this program. This start fetches about {size} MB more ({names}). "
        "configuration verify names the command that makes the image current."
    )
    program = (KIT / "release_cache.py").read_text(encoding="utf8")
    asked = {
        "missing": {digest: url for digest, url in missing.values()},
        "keep": [digest for digest, _ in files.values()],
        "other": dict(release_cache.current_router(manifest)[1:]),
    }
    try:
        argv = ["python3", "-IB", "-c", program, "--fetch", worker, json.dumps(asked)]
        told = json.loads(execute(manager, row, argv, 1500))
    except BridgeError as exc:
        if exc.details.get("reason") != "guest_unavailable":
            raise
        again = f"guest restart {worker}" if runs else f"up --resume {worker}"
        raise BridgeError(
            f"The guest was not {'restarted and goes on as it is' if runs else 'started'}: this program needs a newer "
            f"{names} than the image has, and the fetch failed. {str(exc).removeprefix('Guest kit operation failed. ')} "
            f"Repeat with dot_bridge compute {again}.",
            code="upstream_unavailable",
            details={"reason": "guest_files_unavailable"},
        ) from exc
    local(manager, worker, row)
    row["compute"]["guest_fetch"] = {
        "at": time.time(),
        "files": list(missing),
        "megabytes": round(told["bytes"] / 1e6, 1),
        "seconds": told["seconds"],
    }
    row["compute"].pop("guest_fetch_failed", None)
    manager._store(worker, row)


def stage_inputs(manager, worker, row, net):
    local(manager, worker, row)
    files, stage = read_kit()
    published_pin, older = look_at_image(manager, worker, row, files, net)
    if older and not older["runs"]:  # A guest that runs keeps what it has.
        own = own_inputs(files)
        fetch_files(manager, worker, row, older, own, net)
        files.update({"in/" + name: own[name] for name in older["older"]})
    public = compute_keys.identity(manager.home, worker)
    # A lost reply can follow a successful write. Leave that outcome visible to an offline downgrade.
    member = row["compute"]
    before, newer = member.get("guest_kit"), of_another_version(member)
    if before != UNCONFIRMED:
        member["guest_kit"] = UNCONFIRMED
        manager._store(worker, row)
    argv = ["python3", "-IB", "-c", stage, worker, public, packed_kit(manager, row, files), net]
    try:
        staged = execute(manager, row, [*argv, json.dumps(known_kits(member)), "--report-kit"], 180)
    except BridgeError as exc:
        if not newer or exc.details.get("reason") != "guest_kit_changed":
            raise
        member["guest_kit"] = before  # Nothing was written under the guest that runs.
        manager._store(worker, row)
        require(False, ANOTHER_VERSION, "guest_kit_of_another_version")
    fingerprint, _, digest = staged.partition(" ")
    require(re.fullmatch("[a-f0-9]{64}", fingerprint), "Guest CA fingerprint unavailable.")
    require(fingerprint == published_pin, "Staged guest proxy CA pin differs from the approved publication.")
    require(re.fullmatch("[a-f0-9]{64}", digest), "Staged guest kit digest unavailable.")
    member.update(guest_kit=digest, guest_kit_files=list(FILES))
    manager._store(worker, row)
    return fingerprint


# One process may stage the approved kit during the fleet probe. No admission or login proof is cached.
_STAGED = ContextVar("compute_guest_staged", default=None)


def input_binding(manager, worker, row, net, platform_key):
    member = row["compute"]
    return (
        worker,
        row["environment_id"],
        member["generation"],
        member["publication"]["manifest"],
        member.get("admission_revision", 0),
        net,
        platform_key,
        compute_keys.identity(manager.home, worker),
    )


def stage_candidate(manager, worker, fleet):
    from .compute_admission import was_admitted
    from .compute_draft import access

    with operation(manager, worker, action="preparing guest inputs"):
        row = manager.record(worker)
        if not row or row["state"] != "running" or was_admitted(row):
            return None
        member = row["compute"]
        if (
            member.get("fleet") != fleet
            or member.get("uml_identity")
            or member.get("fleet_ending")
            or member.get("replaced")
            or member.get("guest_stopped")
        ):
            return None
        platform_key = access(manager, worker, row, admitting=True)
        net = member["guest_options"]["net"]
        pin = stage_inputs(manager, worker, row, net)
        return input_binding(manager, worker, row, net, platform_key), pin


@contextmanager
def staged_inputs(prepared):
    token = _STAGED.set(prepared)
    try:
        yield
    finally:
        _STAGED.reset(token)


def prepare(manager, worker, row, net):
    return lease_proxy_ca(manager, worker, row, stage_inputs(manager, worker, row, net))


CA_PROBE_URL = "https://pypi.org/simple/pip/"
LAST_CA = ContextVar("compute_guest_lease_ca", default=None)
# Runs in the lease container, whose HTTPS proxy is the one the guest's egress uses (CMP-20). The published
# CA is kept when it verifies a real fetch there; otherwise the first installed CA certificate that does.
LEASE_CA = """
import hashlib,json,os,ssl,subprocess,sys,tempfile
from pathlib import Path
inbox=Path("/workspace")/sys.argv[1]/"in"
url=sys.argv[2]
if inbox.resolve(strict=True)!=inbox: raise ValueError("unexpected lease inbox")
def works(cafile):
    # An empty --capath keeps curl from also trusting the system store, which already holds the proxy CA.
    with tempfile.TemporaryDirectory() as empty:
        argv=["curl","-fsS","--max-time","20","--cacert",str(cafile),"--capath",empty,"-o","/dev/null",url]
        return subprocess.run(argv,capture_output=True).returncode==0
if works(inbox/"proxy-ca.pem"):
    print(json.dumps({"source":"publication"})); sys.exit(0)
for path in sorted((Path("/usr/local")/"share"/"ca-certificates").glob("*.crt")):
    try:
        der=ssl.PEM_cert_to_DER_cert(path.read_text(encoding="ascii"))
    except (ValueError,UnicodeDecodeError,OSError):
        continue
    pem=ssl.DER_cert_to_PEM_cert(der)
    text=subprocess.run(["openssl","x509","-noout","-ext","basicConstraints"],input=pem,capture_output=True,text=True).stdout
    if "CA:TRUE" not in text:
        continue
    tmp=inbox/(".ca-"+os.urandom(8).hex())
    with os.fdopen(os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600),"w") as f:
        f.write(pem); f.flush(); os.fsync(f.fileno())
    if works(tmp):
        os.replace(tmp,inbox/"proxy-ca.pem")
        digest=hashlib.sha256(der).hexdigest()
        print(json.dumps({"source":"environment","file":path.name,"sha256":digest})); sys.exit(0)
    os.unlink(tmp)
print(json.dumps({"source":"publication","verified":False}))
"""


def lease_proxy_ca(manager, worker, row, published):
    """Return the CA SHA-256 the guest must trust: the published one, or the lease container's proxy CA.

    The choice is recorded in the lease receipt (`guest_ca`). An operator CA from --guest-inbox is the
    published one, so it is kept whenever it verifies; nothing is removed when none verifies."""
    choice = json.loads(execute(manager, row, ["python3", "-IB", "-c", LEASE_CA, worker, CA_PROBE_URL], 180))
    # The receipt is written by the caller under its own store (setup); the row is not mutated here, so a
    # later check_row still matches the stored lease.
    if choice.get("source") == "environment":
        require(
            re.fullmatch("[a-f0-9]{64}", str(choice.get("sha256")))
            and re.fullmatch(r"[\w.-]{1,96}", str(choice.get("file"))),
            "Invalid lease proxy CA selection.",
        )
        LAST_CA.set({"source": "environment", "sha256": choice["sha256"], "file": choice["file"]})
        return choice["sha256"]
    LAST_CA.set({"source": "publication", "sha256": published, "verified": choice.get("verified", True)})
    return published


READ_ROUTER = """
import json,os,stat,sys
from pathlib import Path

def read_object(path):
    try:
        if path != path.resolve(strict=True):
            return {}
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        with os.fdopen(fd,"rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return {}
            body=stream.read(65537)
        if len(body)<=65536:
            value=json.loads(body)
            if isinstance(value,dict):
                return value
    except (OSError,ValueError,RuntimeError):
        pass
    return {}

def router_status(root,digest,birth):
    ready=read_object(root/"vm/run/podnet-ready.json")
    if not digest or ready.get("exe_sha256")!=digest or str(ready.get("start_ticks"))!=birth:
        return {}
    networks=ready.get("networks")
    if not isinstance(networks,list):
        return {}
    seen={"networks":[
        {k:n[k] for k in ("name","fallback","fallback_in_use") if k in n}
        for n in networks if isinstance(n,dict) and n.get("name") in ("warp","out")
    ]}
    # Since beta.34 the router says the way of the guest itself. An older one leaves the networks to tell it.
    guests=ready.get("guests")
    for guest in guests if isinstance(guests,list) else ():
        way=guest.get("way") if isinstance(guest,dict) and guest.get("name")=="vm" else None
        if isinstance(way,dict):
            seen["way"]={k:way[k] for k in ("asked","now","fallback_in_use","refused","since","reason") if k in way}
    return seen
"""
ROUTER_ONLY = (
    READ_ROUTER
    + """
print(json.dumps(router_status(Path("/workspace")/sys.argv[1],sys.argv[2],sys.argv[3])))
"""
)
VERIFY = (
    READ_ROUTER
    + """
import hashlib
root = Path("/workspace") / sys.argv[1] / "kit"
def refuse(why):
    print(why,file=sys.stderr); sys.exit(76)
try:
    if root != root.resolve(strict=True): refuse("unexpected kit directory")
    asked=json.loads(sys.argv[2]); noted=asked.get("noted") or {}
    def digest_of(names):
        found={}
        for name in names:
            path=root/name
            info=path.lstat()
            if path.parent!=root or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022 or info.st_uid != os.getuid():
                refuse("invalid guest kit file")
            found[name]=hashlib.sha256(path.read_bytes()).hexdigest()
        return hashlib.sha256(json.dumps(found,sort_keys=True).encode()).hexdigest()
    if noted.get("kit") not in (None,"unconfirmed",*asked["kits"]) and digest_of(noted["files"])==noted["kit"]:
        print("A newer version of dot_bridge on this PC started this guest.",file=sys.stderr); sys.exit(78)
    whole=digest_of(asked["files"])
    if whole not in asked["kits"] and noted.get("kit")=="unconfirmed":
        print("Another version of dot_bridge began to change the kit of this guest and has not finished. Run its "
            "compute up --resume",file=sys.stderr); sys.exit(79)
    if whole not in asked["kits"]:
        refuse("This version of dot_bridge does not know the kit of the guest: another version started it, or a file "
            "changed. Use that version. After a shutdown of the guest compute up --resume gives it this version's kit")
except FileNotFoundError: refuse("FileNotFoundError: guest kit file missing")
def older():
    for name,digest in asked["inputs"].items():
        path=root.parent/"in"/name
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest()!=digest: return True
    return whole!=asked["kits"][0]
def runs():
    import socket
    with socket.socket(socket.AF_UNIX) as s:
        s.setblocking(False)
        try: s.connect("/proc/self/fd/%d/guest.sock" % os.open(root.parent,os.O_DIRECTORY))
        except BlockingIOError: return True
        except (FileNotFoundError,ConnectionRefusedError): return False
    return True
if asked.get("inputs") and older() and (sys.argv[3]=="restart" or not runs()):
    print("The lease has the files of an earlier kit.",file=sys.stderr); sys.exit(77)
import runpy
sys.argv=[str(root/"guest_up.py"),*sys.argv[3:],"--lease",sys.argv[1]]
main=runpy.run_path(str(root/"guest_up.py"))["main"]
if asked.get("route_report"):
    import contextlib,io
    output=io.StringIO()
    with contextlib.redirect_stdout(output):
        main(receipt=True)
    data=json.loads(output.getvalue())
    if asked.get("read_wish") and "host_key" in data and "wish" not in data:
        settings=read_object(root.parent/"settings.json")
        if settings:
            data["wish"]=settings.get("via","out")
    if data.get("podnet_sha256"):
        status=router_status(root.parent,data["podnet_sha256"],data.get("birth"))
        if status:
            data["route_status"]=status
    print(json.dumps(data))
else:
    main(receipt=True)
# A running guest keeps its inputs, so they name its kernel. The kit of an earlier version cannot tell it.
try:
    engine=(root.parent/"vm/engine").read_text().strip()
    rows=[l.split() for l in (root.parent/"in/kit.pin").read_text().splitlines()]
    print(json.dumps({"kernel":next(r[1] for r in rows if r[:1]==["file=linux"]) if engine=="inproc" else engine}))
except (OSError,StopIteration,IndexError): pass
"""
)


def old_kernels(home):
    """The lines for guests with an old kernel or network program, for one profile, as one text, or None."""
    from .compute_session import alias_of
    from .env_access import Environments

    rows = Environments(home, None, None).records(errors={})
    found = [(handle, row, old_kernel(row), old_router(row)) for handle, row in rows.items()]
    found = [
        (alias_of(row["compute"]) or handle, seen, router)
        for handle, row, seen, router in found
        if seen != (False, False) or router
    ]
    return " ".join(old_kernel_lines(found)) or None


def older_programs(worker, row):
    """The same line for one guest, for its status."""
    from .compute_session import alias_of

    name = alias_of(row["compute"]) or worker
    lines = old_kernel_lines([(name, old_kernel(row), old_router(row))])
    return {"older_programs": lines[0]} if lines else {}


def fetch_before_stop(manager, worker, row):
    """What a restart needs beside the image, while the guest still runs. A failure changes nothing."""
    files, _ = read_kit()
    net = row["compute"]["guest_options"]["net"]
    _, seen = look_at_image(manager, worker, row, files, net, restarting=True)
    if seen:
        fetch_files(manager, worker, row, seen, own_inputs(files), net, runs=True)


def start_current(manager, worker, row, action, *options, **environment):
    """The next start of a guest takes the files of this program, whoever asks for it: a command or the lease timer. A
    restart fetches first, so that a fetch that fails leaves the guest as it is.

    Only the timer comes here with `up`: a command has staged the files before. An outage of the download must not keep
    a guest down that ran before, so it then starts with the earlier kit that the lease still has. The next start tries
    again."""
    if action == "restart":
        fetch_before_stop(manager, worker, row)
        control(manager, worker, row, "stop")
    member = row["compute"]
    try:
        prepare(manager, worker, row, member["guest_options"]["net"])
    except BridgeError as exc:
        # The fetch comes before the first write, so the earlier kit is whole. VERIFY and the kit itself check it.
        if action != "up" or exc.details.get("reason") != "guest_files_unavailable" or not member.get("uml_identity"):
            raise
        member["guest_fetch_failed"] = {"at": time.time(), "detail": str(exc.__cause__)[:300]}
        manager._store(worker, row)
    return control(manager, worker, row, "up", *options, staged=True, **environment)


def note_programs(member, data, kernel):
    """Note the kernel and the network program of the guest that answered. True: something is new."""
    if "host_key" not in data:
        return False
    noted = {"guest_kernel": json.loads(kernel)["kernel"]} if kernel else {}
    if router := "passt" if data.get("network") == "passt" else data.get("podnet_sha256"):
        noted["guest_router"] = router
    if all(member.get(name) == value for name, value in noted.items()):
        return False
    member.update(noted)
    return True


def control(manager, worker, row, action, *options, staged=False, **environment):
    require(
        handle_of(worker) == worker and action in {"up", "stop", "restart", "kill", "ident", "status", "router"},
        "Invalid guest operation.",
    )
    local(manager, worker, row)
    if action in {"up", "restart"} and row["compute"].get("direct_tailnet"):
        from .direct_tailnet import heal

        heal(manager, worker, row)  # Every start of a guest comes through here, also the user's own command.
    kits = {"files": FILES, "kits": known_kits(row["compute"]), "route_report": True}
    kits["noted"] = kit_on_record(row["compute"])
    if action in {"up", "restart"} and not staged:
        kits["inputs"] = input_digests(payload())
    if "via" not in row["compute"].get("guest_options", {}):
        kits["read_wish"] = True
    argv = ["python3", "-IB", "-c", VERIFY, worker, json.dumps(kits), action, *options]
    # A kit of an earlier build ignores a variable that it does not know. An unknown option would refuse the guest.
    extra = {"environment": environment} if environment else {}
    try:
        answer = execute(manager, row, argv, 2100 if action in {"up", "restart", "router"} else 180, **extra)
        text, _, kernel = answer.partition("\n")
        data = json.loads(text)
    except BridgeError as exc:
        if exc.details.get("reason") == "guest_kit_older":
            return start_current(manager, worker, row, action, *options, **environment)
        if exc.details.get("reason") == "guest_kit_changed":
            from .compute_session import ask_disk

            ask_disk(manager, worker, row)  # A kit that is missing can mean a new disk.
        raise
    require(isinstance(data, dict), "Invalid guest kit response.", "unreadable_answer")
    local(manager, worker, row)
    if note_programs(row["compute"], data, kernel):
        manager._store(worker, row)
    if data.get("error") == "guest_network_offline":
        from . import compute_tls

        member = row["compute"]
        running = data.get("running") is True
        compute_tls.record(member, "offline", running=running)
        again = running or compute_tls.returns(member)
        if again and not running:
            compute_tls.pause(member, time.time())
        else:
            member.pop("guest_retry", None)
        manager._store(worker, row)
        if again:  # It says nothing about the lease: the last proof stays, and the timer asks again.
            raise BridgeError(
                compute_tls.warning(member, worker),
                code="upstream_unavailable",
                details={"reason": "guest_network_offline"},
            )
        require(False, compute_tls.warning(member, worker), "guest_network_offline")
    if data.get("error") == "guest_capacity_changed":
        raise BridgeError(
            "Recorded guest CPU, memory or task affinity changed. Check capacity before restarting.",
            code="environment_unverified",
            details={"reason": "guest_capacity_changed"},
        )
    if action == "status" and (digest := data.get("podnet_sha256")):
        from .guest_kit.release_cache import router_sources

        try:
            sources = router_sources((KIT / "vm/kit.pin").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data["podnet_version_error"] = (
                "Guest status was verified. The router version is unknown. Check the installed vm/kit.pin manifest."
            )
        else:
            for pinned, url in sources:
                if digest == pinned and "/download/" in url:
                    data["podnet_version"] = url.split("/")[-2]
                    break
    return data


def record_network(member, data):
    from . import compute_tls

    if data.get("life") and data["life"] != (member.get("ssh") or {}).get("life"):
        member.pop("tls", None)
    if way := compute_tls.way_in_use(data):
        # A router with an optional default can switch while guest_up is idle.
        # An optional network used only for tailnet traffic does not change the guest default.
        selected = compute_tls.way_in_use({k: data[k] for k in ("route", "network") if k in data})
        status = data.get("route_status")
        if status is not None or data.get("network") == "passt":
            member.pop("guest_optional_route", None)
            if any(
                n.get("name") == selected and n.get("fallback") in ("out", "passt")
                for n in (status or {}).get("networks", [])
            ):
                member["guest_optional_route"] = dict(route=selected, birth=data["birth"], digest=data["podnet_sha256"])
        cfg = member.get("guest_options", {})
        if data.get("wish") in ("warp", "out") and "via" not in cfg:
            member["guest_options"] = {**cfg, "via": data["wish"]}
        if way != "offline":  # The network is passt or podnet. The way it takes is `guest_route`.
            member["guest_net"] = "passt" if way == "passt" else "podnet"
        member["guest_engine"] = data.get("engine", member.get("guest_engine", "inproc"))
        if "proxy_trusted" in data:  # Only a check of a strict guest looks.
            member["guest_trusts_proxy"] = data["proxy_trusted"] is True
        offline = data.get("offline")
        if way != "offline":
            member.pop("guest_retry", None)
        told = {} if offline else compute_tls.told_by_router(data.get("route_status"), way)
        compute_tls.record(member, way, data.get("fallback", []), **{"cause": offline, **told}, running=bool(offline))


def refresh_route(manager, worker, row):
    """Read the router's own update between guest checks, if its selected route can fall back in place."""
    from . import compute_tls

    member = row["compute"]
    watched = member.get("guest_optional_route")
    offline = member.get("guest_route", {}).get("way") == "offline"  # Only a check of the guest ends that.
    if not watched or offline or member.get("guest_stopped"):
        return
    try:
        argv = ["python3", "-IB", "-c", ROUTER_ONLY, worker, watched["digest"], watched["birth"]]
        reply = host_command(manager, row, argv, timeout_ms=1000, output_bytes_cap=2048)
        if reply.get("exit_code") != 0:
            return
        status = json.loads(reply["stdout"])
        selected = watched["route"]
        if not any(n.get("name") == selected for n in status["networks"]):
            return
        way = compute_tls.way_in_use({"route": selected, "route_status": status})
    except Exception:  # A missed status leaves the verified receipt in force until the next visit.
        return
    if way and way != member.get("guest_route", {}).get("way"):
        compute_tls.record(member, way, **compute_tls.told_by_router(status, way))
        manager._store(worker, row)


def command(manager, args):
    from .compute_draft import compute_receipt
    from .compute_lifecycle import quiet_notice, warn_during_command
    from .compute_session import require_same_disk, resolve_handle

    began = time.monotonic()
    worker = resolve_handle(manager, args.handle)
    action = "guest " + args.guest_action
    work = operation(manager, worker, action=action)
    if args.guest_action not in ("status", "ident"):
        work = compute_record.before_the_timer(
            work,
            side_lock(manager, worker, "first", 0),
            lambda text: print(f"dot_bridge compute {action}: {text}", file=sys.stderr, flush=True),
            # The outputs stay on the disk of the guest, and the timer copies them after the next login. After a stop
            # nobody may be able to read them.
            side_lock(manager, worker, "cut", 0) if args.guest_action in ("restart", "kill") else None,
        )
    usable = False
    with warn_during_command(manager, worker), work:
        row = manager.record(worker)
        require(row and row.get("state") == "running", "Compute lease is unavailable.")
        member = compute_receipt(row)
        require_compute_config((member.get("publication") or {}).get("name"))
        require(
            "guest_options" in member,
            f"This lease runs in plain container mode. Connect with dot_bridge compute ssh {worker}.",
        )
        require_same_disk(member)  # `up` would put a new guest there, as if nothing had happened.
        from .compute_admission import authority_check, record_failure, session_available
        from .compute_draft import access_of_admitted
        from .compute_errors import ConfirmedRefusal

        with authority_check(manager, worker, row):
            access_of_admitted(manager, worker, row)
            opts = []

            def mark_stopped():
                if not member.get("guest_stopped"):
                    # A previous early login also counts until the timer decides, even across repeated restarts.
                    member["usable_before_stop"] = (
                        session_available(member) and (member.get("routes") or {}).get("portal", {}).get("ok") is True
                    )
                record_failure(manager, worker, row, ConfirmedRefusal("Guest listener is being stopped."))
                member["guest_stopped"] = True
                member["admission"] = "incomplete"
                for key in ("routes", "checks", "relay_due", "guest_retry", "guest_repair_pending"):
                    member.pop(key, None)
                manager._store(worker, row)

            stopped_before = member.get("guest_stopped")
            if args.guest_action == "restart" and member.get("guest_kit") != KIT_DIGEST:
                fetch_before_stop(manager, worker, row)  # Until here the guest and its record stay as they are.
            if args.guest_action in ("stop", "kill", "restart"):
                if args.guest_action != "stop" and (member.get("copy_progress") or {}).pop("interrupted", False):
                    when = (
                        f"after you run compute guest up {worker}"
                        if args.guest_action == "kill"
                        else "after the restart"
                    )
                    print(
                        f"The output copy was cut, the last complete copy is kept, and the timer starts the next copy {when}.",
                        file=sys.stderr,
                        flush=True,
                    )
                mark_stopped()
            if args.guest_action == "up":
                requested_net = args.net or member["guest_options"]["net"]
                if requested_net == "passt" and (member.get("direct_tailnet") or {}).get("vpn"):
                    from .direct_tailnet import PASST

                    raise BridgeError(PASST, code="invalid_input")
                fingerprint = prepare(manager, worker, row, requested_net)
                reserve_allocation(manager, worker, row, requested_net, args.ram_percent or 80, args.size)
                opts += ["--ca-sha256", fingerprint, *route_option(member["guest_options"])]
            for key, flag in (("net", "--net"), ("ram_percent", "--ram-percent"), ("size", "--size")):
                if (value := getattr(args, key)) is not None:
                    opts += [flag, str(value)]
            try:
                data = control(manager, worker, row, args.guest_action, *opts)
            except Exception as exc:
                # The user asked for a guest that runs. A start that failed must not leave it to him alone.
                offline = isinstance(exc, BridgeError) and exc.details.get("reason") == "guest_network_offline"
                if args.guest_action == "restart" and not stopped_before or args.guest_action == "up" and offline:
                    from . import compute_tls

                    member["guest_stopped"] = False
                    if compute_tls.returns(member):
                        member["guest_repair_pending"] = True
                    manager._store(worker, row)
                raise
            if args.guest_action == "status" and data.get("state") == "stopped" and not member.get("guest_stopped"):
                mark_stopped()
            if "host_key" in data:
                observed = {k: data[k] for k in ("name", "machine_id", "host_key")}
                compute_keys.fingerprint(observed["host_key"])
                require(re.fullmatch("[a-f0-9]{32}", observed["machine_id"]), "Invalid guest machine identity.")
                require(re.fullmatch("[a-z0-9][a-z0-9-]{0,62}", observed["name"]), "Invalid guest name.")
                previous = member.get("uml_identity")
                if previous is not None and previous != observed:
                    from .compute_session import Replaced

                    raise Replaced(
                        "The recorded UML identity changed.",
                        code="environment_replaced",
                        details={
                            "reason": "replaced",
                            "changed": [k for k in observed if observed[k] != previous.get(k)],
                        },
                    )
                member["uml_identity"] = observed
                if args.guest_action in ("up", "restart"):
                    if args.guest_action == "restart" or member.get("guest_stopped"):
                        member.pop("tls", None)
                    member["guest_stopped"] = False
                started = args.guest_action == "restart" or args.guest_action == "up" and stopped_before
                if started and member.get("admitted_at"):
                    member["restart"] = {"at": time.time(), "reason": "restarted", "requested": True}
                record_network(member, data)
                manager._store(worker, row)
                if started and member.get("admitted_at"):
                    from .compute_admission import usable_again

                    usable = usable_again(manager, worker, row, data)
                data = {k: v for k, v in data.items() if k not in {"machine_id", "host_key"}}
                data["host_fingerprint"] = compute_keys.fingerprint(observed["host_key"])
        out = {"handle": worker, **data}
        if args.guest_action == "status":
            out |= older_programs(worker, row)
        if args.guest_action in ("up", "restart") and (member.get("restart") or {}).get("requested"):
            from .compute_maintenance import ensure_for_leases

            ensure_for_leases(manager)  # The answer below counts on it.
        if usable:
            took = round(time.monotonic() - began)
            out["detail"] = (
                f"The guest {'restarted' if args.guest_action == 'restart' else 'started'}, and a login works after "
                f"{took} s."
            )
            if quiet := quiet_notice(row):
                out["detail"] += f" {quiet} The lease timer resumes checks then, including the login with a wrong key."
            else:
                out["detail"] += " The lease timer goes on with the other checks."
        elif args.guest_action in ("up", "restart") and (member.get("restart") or {}).get("requested"):
            from .compute_admission import GUEST_RESTARTS

            out["detail"] = GUEST_RESTARTS
        elif args.guest_action in ("up", "restart"):
            from .compute_admission import prefix

            out["next_argv"] = prefix(manager) + ["up", "--resume", worker]
        return out, 0


DIRECT = """
import os,shlex,sys
from pathlib import Path
root=Path("/workspace")/sys.argv[1]
known=root/"known_hosts"
key=root/"vm/key"
if any(p!=p.resolve(strict=True) for p in (known,key)): raise ValueError("unexpected guest key path")
if known.read_text()!="[127.0.0.1]:2022 "+sys.argv[2]+"\\n": raise ValueError("guest host key changed")
os.execv("/usr/bin/ssh",["ssh","-F","/dev/null","-T","-o","StrictHostKeyChecking=yes",
    "-o","UserKnownHostsFile="+str(known),"-o","GlobalKnownHostsFile=/dev/null","-o","UpdateHostKeys=no",
    "-o","IdentitiesOnly=yes","-o","IdentityAgent=none","-o","BatchMode=yes","-o","ConnectTimeout=20",
    "-o","ClearAllForwardings=yes","-i",str(key),"-p","2022","agent@127.0.0.1",
    "echo "+sys.argv[3]+"; "+shlex.join(sys.argv[4:])])
"""


# The disk of the guest is a file with holes on the disk of its container. Asked in the same call, before the login.
ROOM = """
import json
disk,room=(root/"vm/root.ext4").stat(),os.statvfs(root)
try: chip=next((l.partition(":")[2].strip() for l in open("/proc/cpuinfo") if l.startswith("model name")),"")
except OSError: chip=""
print(json.dumps(dict(cpu_model=chip,host_free_bytes=room.f_bavail*room.f_frsize,image_bytes=disk.st_size,
    image_used_bytes=disk.st_blocks*512)),flush=True)
"""


def room_of(output, mark):
    """What ROOM printed, before the mark of the guest's own output."""
    line = (output or "").partition(mark + "\n")[0].partition("\n")[0]
    try:
        return json.loads(line)
    except ValueError:
        return None


def direct(manager, row, argv, *, room=False, given="", **kwargs):
    worker = row["compute"]["generation"]
    local(manager, worker, row)
    host = row["compute"]["uml_identity"]["host_key"]
    compute_keys.fingerprint(host)
    mark = secrets.token_hex(16)
    program = DIRECT.replace("os.execv(", ROOM + "os.execv(", 1) if room else DIRECT
    program = given + program
    check_command([f"echo {mark}; {shlex.join(argv)}"])  # The shell of the guest gets all of it as one argument.
    reply = manager.service.execute(
        row["environment_id"], ["python3", "-IB", "-c", program, worker, host, mark, *argv], **kwargs
    )
    if isinstance(reply.get("stdout"), str):
        if room:
            reply["room"] = room_of(reply["stdout"], mark)
        reply["stdout"] = after_mark(reply["stdout"], mark)
    return reply


# In the container the platform runs an SSH server on port 22 of every address, and it asks for no key (measured
# 2026-12-25). The router closes these addresses for the guest (guest_kit/podnet.py, `--fence` of passt). This asks a
# running guest whether that holds.
ADDRESSES = """
import re
from pathlib import Path
text=Path("/proc/net/fib_trie").read_text()
print(*sorted(ip for ip in set(re.findall(r"\\|-- (\\S+)\\n\\s+/32 host LOCAL",text)) if not ip.startswith("127.")))
"""
# An address that the guest has too, such as that of a Docker bridge, is the guest itself.
REACH = """
command -v bash >/dev/null && command -v timeout >/dev/null || exit 3
for ip in "$@"; do
  ! grep -qE "\\|-- $ip\\$" /proc/net/fib_trie || continue
  ! timeout 5 bash -c 'exec 3<>"/dev/tcp/$1/22" && read -r -n 4 -t 4 -u 3 b && [ "$b" = SSH- ]' _ "$ip" 2>/dev/null ||
    echo "$ip"
done
echo asked
"""


def wall(manager, row, in_guest):
    """The guest must not reach the SSH server of its container. `in_guest` runs a command there."""
    own = execute(manager, row, ["python3", "-IB", "-c", ADDRESSES], 30).split()
    require(own, "The addresses of the container are unknown, so its wall to the guest was not checked.")
    *reached, last = in_guest(["sh", "-c", REACH, "_", *own]).split() or [""]
    require(last == "asked", "The wall between the guest and its container was not checked.")
    require(
        not reached,
        "A program in the guest reaches the SSH server of the container, which asks for no key. Run nothing in this "
        "guest that you do not trust, and do not share it.",
    )


# Can the user make a file in the folder that every text names for a copy? Its owner can have changed the rights, and
# OWN_WORKSPACE cannot put them right where sudo asks for a password. It goes to the guest with CONTAINER_DRILL.
FOLDER_DRILL = b"""if file=$(mktemp /workspace/.dot-bridge-XXXXXXXX 2>/dev/null) && rm -f "$file"
then echo compute-workspace open; else echo compute-workspace closed; fi
"""


def workspace(output):
    """The check that FOLDER_DRILL is, or nothing if it did not run."""
    if "compute-workspace open" in output:
        return {"ok": True, "at": time.time(), "reason": "verified"}
    if "compute-workspace closed" not in output:
        return {}
    detail = (
        "The user agent cannot make a file in /workspace, so a copy to it fails. Run in the guest: "
        "sudo install -d -o agent -g agent /workspace"
    )
    return {"ok": False, "at": time.time(), "reason": "workspace_closed", "detail": detail}


# The network around a guest can end HTTPS and make certificates of its own. The guest has got the one behind them, and
# an image has not: its list is the public one, which the guest has as single files too. So this asks as a program in a
# container would, without an image and without Docker. It goes to the guest in front of tls_drill.sh, in one login.
CONTAINER_DRILL = b"""/usr/bin/python3 -IB -c '
import glob, ssl, urllib.request
public = glob.glob("/usr/share/ca-certificates/mozilla/*.crt")
context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
for path in public:
    context.load_verify_locations(path)
try:
    urllib.request.urlopen("https://pypi.org/simple/pip/", timeout=20, context=context).close()
    print("compute-containers trusted")
except OSError as exc:
    if public and isinstance(getattr(exc, "reason", exc), ssl.SSLCertVerificationError):
        print("compute-containers stranger")
' </dev/null
"""


def containers(output):
    """The check that CONTAINER_DRILL is, or nothing if it got no answer. Docker has no setting that gives a
    certificate to every container and build, and an image can have its own list or none. So the user gets the lines."""
    if "compute-containers trusted" in output:
        return {"ok": True, "at": time.time(), "reason": "verified"}
    if "compute-containers stranger" not in output:
        return {}
    detail = (
        "HTTPS inside Docker ends with a certificate error here: the network makes certificates that only the guest "
        "itself trusts. The lines for docker run and build are in the README, HTTPS in containers."
    )
    return {"ok": False, "at": time.time(), "reason": "container_certificate", "detail": detail}


def router_only(listener, observed):
    """Only the router started again, under the same life of the guest. `seen` compared its name, machine and host key,
    and the kit proved the program, the mount and the listener of the new router."""
    return bool(listener.get("life")) and all(listener.get(k) == observed.get(k) for k in ("life", "port"))


def follow(member, observed):
    """The listener of the same guest behind its new router. Nothing else about the lease changed."""
    member["ssh"] = {**member["ssh"], **{k: observed[k] for k in ("pid", "birth")}}


def seen(manager, worker, row, action="ident", *options, **environment):
    from .compute_session import Replaced

    data = control(manager, worker, row, action, *options, **environment)
    observed = {k: data[k] for k in ("host_key", "machine_id", "name")}
    fingerprint = compute_keys.fingerprint(observed["host_key"])
    require(
        re.fullmatch("[0-9a-f]{32}", observed["machine_id"])
        and re.fullmatch("[a-z0-9][a-z0-9-]{0,62}", observed["name"]),
        "Invalid guest identity.",
        "unreadable_answer",
    )
    previous = row["compute"].get("uml_identity")
    if previous is not None and observed != previous:
        raise Replaced(
            "The UML guest identity changed.",
            code="environment_replaced",
            details={"reason": "replaced", "changed": [k for k in observed if previous.get(k) != observed[k]]},
        )
    require(
        data["port"] == 2022 and type(data["pid"]) is int and data["pid"] > 0 and re.fullmatch("[0-9]+", data["birth"]),
        "Guest listener unverified.",
        "unreadable_answer",
    )
    node = row["compute"].get("guest_node") or {}
    if node.get("node_sha"):
        from .tailnet_worker import _self_facts, sha

        response = direct(manager, row, ["sh", "-c", '"$HOME/.dtn/bin/tailscale" status --json --peers=false'])
        # The guest identity and listener above certify the portal independently.
        # Compare affirmative tailnet identity data even when the daemon has stopped.
        status = json.loads(response["stdout"]) if response.get("exit_code") == 0 else {}
        facts = _self_facts(status)
        tags = (status.get("Self") or {}).get("Tags")
        if (facts["node_id"] and sha(facts["node_id"]) != node["node_sha"]) or (
            tags is not None and tags != [node["tag"]]
        ):
            raise Replaced(
                "The UML guest tailnet identity changed.",
                code="environment_replaced",
                details={"reason": "replaced", "changed": ["tailnet_node"]},
            )
    return {**data, "host_fingerprint": fingerprint, "boot_id": observed["machine_id"]}


# The kit writes a file for an end that it sees. Nobody inside sees the end of the container around the guest.
NO_EVIDENCE = "none: the guest was ended from outside, or it ended by itself in order"
BY_CONTAINER = "the service restarted the container around the guest, and that ended the guest"


def guest_end(end):
    """The kit's record of how the guest's last life ended, bounded again on this side."""
    if not isinstance(end, dict) or not isinstance(end.get("cause"), str):
        return None
    lived = end.get("lived_s")
    told = {
        k: stderr_detail(end[k], child=True)[:300]
        for k in ("cause", "console", "evidence")
        if isinstance(end.get(k), str)
    }
    if isinstance(end.get("at"), str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", end["at"]):
        told["at"] = end["at"]  # A kit of before 0.2.1 cuts the time to "2026-12-27T05[redact". That says nothing.
    if not told.get("evidence"):
        told["evidence"] = NO_EVIDENCE
    return {**told, "lived_s": lived if type(lived) is int else None}


def setup(manager, worker, row, platform_key):
    from .compute_admission import early_route

    member = row["compute"]
    cfg = member["guest_options"]
    prepared = _STAGED.get()
    if prepared and prepared[0] == input_binding(manager, worker, row, cfg["net"], platform_key):
        _STAGED.set(None)
        # Access just proved the current allocation, publication and platform key. Select its live proxy CA now.
        cert = lease_proxy_ca(manager, worker, row, prepared[1])
    elif early_route(member) and member.get("guest_kit") == KIT_DIGEST and member.get("guest_ca_sha256"):
        # The guest started with these files a moment ago. VERIFY compares each of them again in the call below.
        cert = member["guest_ca_sha256"]
    else:
        cert = prepare(manager, worker, row, cfg["net"])
    reserve_allocation(manager, worker, row, cfg["net"], cfg["ram_percent"], cfg.get("size"))
    opts = ["--net", cfg["net"], "--ram-percent", str(cfg["ram_percent"]), "--ca-sha256", cert, *route_option(cfg)]
    if cfg.get("size"):
        opts += ["--size", cfg["size"]]
    from .compute_guest_tailnet import asked

    wish = "yes" if asked(manager, member) else "no"
    from .direct_tailnet import names

    road = {"DOT_BRIDGE_GUEST_ROAD": suffix} if (suffix := names(row)) else {}
    compute_record.boundary()
    data = seen(manager, worker, row, "up", *opts, DOT_BRIDGE_GUEST_TAILNET=wish, **road)
    require(data["host_fingerprint"] != platform_key, "Guest host key matches the container.")
    check = seen(manager, worker, row)
    require(
        all(data[k] == check[k] for k in ("name", "host_key", "machine_id", "pid", "birth", "port")),
        "Guest identity changed during admission.",
    )
    compute_keys.pin(manager.home, worker, worker, data["host_key"])
    listener = {k: data[k] for k in ("port", "pid", "birth", "boot_id", "host_key", "life") if k in data}
    listener["client_pin"] = compute_keys.fingerprint(compute_keys.identity(manager.home, worker))
    previous = member.get("ssh") or {}
    if all(previous.get(k) == v for k, v in listener.items()) and "origin" in previous:
        listener["origin"] = previous["origin"]
    elif previous:
        from .compute_admission import record_failure
        from .compute_errors import ConfirmedRefusal

        changed = ConfirmedRefusal(
            "Guest listener changed.", code="environment_unverified", details={"reason": "guest_listener_changed"}
        )
        record_failure(manager, worker, row, changed)
        member["admission"] = "certifying"
        member.pop("checks", None)
        member.pop("routes", None)
    member["uml_identity"] = {k: data[k] for k in ("name", "machine_id", "host_key")}
    record_network(member, data)
    member["ssh"] = listener
    member["tailnet_wish"] = wish
    if end := guest_end(data.get("guest_end")):
        member["guest_end"] = end
    member["guest_ca_sha256"] = cert
    if (choice := LAST_CA.get()) and choice.get("sha256") == cert:
        member["guest_ca"] = choice
    member["portal_host_key"] = platform_key
    manager._store(worker, row)


def reserve_allocation(manager, worker, row, net, ram_percent, size):
    """Fix the allocation and name once, under the profile's lease lock."""
    from datetime import UTC, datetime, timedelta

    from .compute_guest_tailnet import workers
    from .tailnet_worker import TailnetUnavailable

    member = row["compute"]
    plan = member.get("guest_allocation")
    if plan is None:
        argv = [
            "python3",
            "-IB",
            "-c",
            (KIT / "sizing.py").read_text(encoding="utf8"),
            "--ram-percent",
            str(ram_percent),
        ]
        if size:
            argv += ["--size", size]
        plan = json.loads(execute(manager, row, argv, 30))
        require(
            type(plan["cpus"]) is int
            and type(plan["mem_mib"]) is int
            and type(plan["disk_bytes"]) is int
            and min(plan["cpus"], plan["mem_mib"], plan["disk_bytes"]) > 0,
            "Invalid measured allocation.",
        )
        prefix = f"{plan['cpus']}v{plan['mem_mib'] // 1024}g{plan['disk_bytes'] // 10**9}d-draft-"
        require(re.fullmatch(re.escape(prefix) + "[0-9]{17}", plan["name"]), "Invalid measured guest name.")
        service = workers(manager, member)
        try:
            taken = {d.get("hostname") for d in service.require_api().tagged_devices(service.config.tag)}
        except TailnetUnavailable:
            options = member.get("guest_options", {})
            if not options.get("enrollment_optional", not options.get("persistent")):
                raise
            taken = set()
        with manager.lock:
            local(manager, worker, row)
            taken.update(
                (r.get("compute", {}).get("guest_allocation") or {}).get("name") for r in manager.records().values()
            )
            stamp = datetime.now(UTC)
            while True:
                plan["name"] = prefix + stamp.strftime("%Y%m%d%H%M%S%f")[:-3]
                if plan["name"] not in taken:
                    break
                stamp += timedelta(milliseconds=1)
            require(len(plan["name"]) <= 63, "Guest name exceeds the DNS label limit.")
            member["guest_allocation"] = plan
            manager._store(worker, row)
    # The control-plane copy is authoritative across container replacement. Never change the
    # identity on an existing disk when its workspace allocation record has disappeared.
    script = """
import json,os,sys,tempfile
from pathlib import Path
root=Path("/workspace")/sys.argv[1]
if root.resolve()!=root or root.stat().st_uid!=os.getuid(): raise ValueError("invalid allocation path")
path=root/"allocation.json"
if path.is_symlink(): raise ValueError("invalid allocation file")
if path.exists():
    if json.loads(path.read_bytes())!=json.loads(sys.argv[2]): raise ValueError("allocation changed")
elif (root/"vm/root.ext4").exists(): raise ValueError("existing disk lost its allocation record")
else:
    with tempfile.NamedTemporaryFile(dir=root,delete=False) as f:
        tmp=Path(f.name)
        f.write(sys.argv[2].encode()); f.flush(); os.fsync(f.fileno())
    try: os.link(tmp,path)
    finally: tmp.unlink()
    os.sync()
"""
    execute(manager, row, ["python3", "-IB", "-c", script, worker, json.dumps(plan)], 30)
    return plan


def tool_inventory(manager, worker, row, route, names, tls_source=""):
    """Which tools the guest has, and which of them are still those of its image. The guest's programs are its
    user's: this only tells what works, it never refuses a guest."""
    from .compute_admission import remote

    read = """
import hashlib,json,sys
from pathlib import Path
raw=(Path.home()/".local/share/dot-bridge-cloud-worker/compute-manifest.json").read_bytes()
if hashlib.sha256(raw).hexdigest()!=sys.argv[1]: raise ValueError("publication changed")
manifest=json.loads(raw)
if "uml/guest-tools.json" in manifest["files"]:
    raw=Path("/workspace/compute-guest-in/guest-tools.json").read_bytes()
    if hashlib.sha256(raw).hexdigest()!=manifest["files"]["uml/guest-tools.json"][1]:
        raise ValueError("inventory changed")
    print(raw.decode())
else:
    print(json.dumps({n:dict(sha256=manifest["files"][n][1],version=manifest["versions"][n]) for n in sys.argv[2:]}))
"""
    probe = """
import hashlib,json,shutil,subprocess,sys
flags={"tmux":"-V","nc":"-h"}
tools={}
for name in sys.argv[1:]:
    path=shutil.which(name)
    if not path:
        tools[name]={}; continue
    try:
        with open(path,"rb") as f: digest=hashlib.file_digest(f,"sha256").hexdigest()
        cmd=subprocess.run([path,flags.get(name,"--version")],capture_output=True,text=True,timeout=30)
        ran=cmd.returncode==0
        if name=="nc": ran=subprocess.run([path,"-z","-w","5","127.0.0.1","22"]).returncode==0
        tools[name]=dict(sha256=digest,ran=ran,version=((cmd.stdout+cmd.stderr).strip().splitlines() or [""])[0][:160])
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        tools[name]={"ran":False}
print(json.dumps(tools))
"""
    if tls_source:
        probe = probe.replace(
            "print(json.dumps(tools))", tls_source + "tools['tls']=tls_result\nprint(json.dumps(tools))"
        )
    argv = ["/usr/bin/python3", "-IB", "-c", probe, *names]
    try:
        actual = json.loads(remote(manager, worker, row, route, argv, timeout=30 * len(names) + 30))
    except ValueError:
        require(False, "The guest's tool list could not be read.")
    try:
        manifest_sha = row["compute"]["publication"]["manifest"]
        image = json.loads(execute(manager, row, ["python3", "-IB", "-c", read, manifest_sha, *names], 30))
    except (BridgeError, OSError, ValueError, LookupError):
        image = {}
    return {
        "manifest": True,
        **({"tls": actual.get("tls")} if tls_source else {}),
        "tools": {
            n: dict(
                attested=n in image and image[n]["sha256"] == actual.get(n, {}).get("sha256"),
                ran=actual.get(n, {}).get("ran") is True,
                version=n in image and image[n]["version"] == actual.get(n, {}).get("version"),
            )
            for n in names
        },
    }
