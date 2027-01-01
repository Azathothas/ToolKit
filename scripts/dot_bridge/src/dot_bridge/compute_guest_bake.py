"""Inject pinned guest inputs only into a named, owned compute snapshot during its guarded update."""

import hashlib
import json
import logging
import re
import secrets
import ssl
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cached_property
from pathlib import Path

from .cloud_worker_env import compute_config_name
from .compute_draft import require
from .compute_errors import stderr_detail
from .errors import BridgeError
from .guest_kit.verify import accepted, read_pins

_active = ContextVar("compute_guest_bake", default=None)
_folder = ContextVar("compute_guest_folder", default=None)
_proxy_ca = ContextVar("compute_guest_proxy_ca", default=None)

# The packaged public root is only the fallback "proxy CA": a TLS-intercepting egress proxy needs its own
# CA, which the bake reads from the build environment itself (CMP-20). An operator inbox CA still wins.
PACKAGED_CA_PIN = "96bcec06264976f37460779acf28c5a7cfe8a3c0aae11a8ffcee05c0bddf08c6"  # PinnedSha256
CA_FILES = ("proxy-ca.pem", "proxy-ca.sha256")
CA_PROBE_URL = "https://pypi.org/simple/pip/"


def inbox_args():
    return ["--guest-inbox", _folder.get()] if _folder.get() else []


VM = Path(__file__).with_name("guest_kit") / "vm"
CACHE_PROGRAM = VM.parent / "release_cache.py"
# An input whose name in the package differs: every .sh file of the repository is plain sh.
PACKAGED = {"setup.sh": "setup.bash"}


def packaged_inputs():
    """{"setup.sh": bytes, "kit.pin": bytes} of this program, as its pins name them."""
    return {
        name: (VM / PACKAGED.get(name, name)).read_bytes().replace(b"\r\n", b"\n") for name in ("setup.sh", "kit.pin")
    }


# The size in MB of each file that a guest needs, for a forecast. A published digest says nothing about it.
SIZES = {"linux": 48.3, "passt": 0.4, "root.ext4.zst": 431.5, "podnet": 64.4}
# What the images of 0.2.0 to 0.2.4 hold. Their receipts name no files.
EARLIER_RELEASES = frozenset(
    {
        "e50f96ed036180240d4f1870450d1ba0e632e7737bce00b6585d30c64e2a984b",  # PinnedSha256
        "4d979dfedbcb18f4ff8d4a001f53cd89015a7a0a78b12043478e480c1bbca133",  # PinnedSha256
        "60a135187011aabcb90e744a7c2ad77823326ff2f1231da07a0b9e6322baf37b",  # PinnedSha256
        "6ce01b9f2d8f97bae58c59676e051c64b0824bf2a4bcd7da4f77e2c08e22c417",  # PinnedSha256
        "2f1f12e19ed755bb32a7d3dfc97937be6031036a28bd6b4447bbc60dba890210",  # PinnedSha256
    }
)


def megabytes(names):
    return round(sum(SIZES.get(name, 0) for name in names)) or 1


def image_files():
    """For the receipt of a publication: which installer, manifest and releases its image holds."""
    contents = _active.get()
    if contents is None or not {"setup.sh", "kit.pin"} <= contents.keys():
        return None
    from .guest_kit.release_cache import wanted

    return {
        **{name: hashlib.sha256(contents[name]).hexdigest() for name in ("setup.sh", "kit.pin")},
        "releases": sorted(digest for digest, _ in wanted(contents["kit.pin"].decode("ascii")).values()),
    }


class Program:
    """What this program would put in an image. Read when it is needed, and once for many images."""

    @cached_property
    def pins(self):
        return read_pins()

    @cached_property
    def files(self):
        from .guest_kit.release_cache import wanted

        return wanted(packaged_inputs()["kit.pin"].decode("ascii"))

    @cached_property
    def setup(self):
        from .compute_configurations import current_setup

        return current_setup()


def older_image(record, program=None):
    """What a start on this published image does beside the usual, or None if the image has the files of this program.

    `program`: one `Program` for many images."""
    if not record.get("guest_inbox_core"):
        return None  # Of a build before the guest. Its own check refuses it.
    from .compute_configurations import of_earlier_setup

    program = program or Program()
    if of_earlier_setup(record, program.setup):
        return {"state": "refused", "start_fetches": [], "start_fetches_mb": 0}
    pins, held = program.pins, record.get("guest_files")
    if isinstance(held, dict) and [held.get(n) for n in ("setup.sh", "kit.pin")] == [
        pins["PIN_SETUP_SH"],
        pins["PIN_KIT_PIN"],
    ]:
        return None
    releases = set(held.get("releases") or ()) if isinstance(held, dict) else EARLIER_RELEASES
    missing = [name for name, (digest, _) in program.files.items() if digest not in releases]
    return {"state": "older", "start_fetches": missing, "start_fetches_mb": megabytes(missing) if missing else 0}


def older_text(seen):
    more = (
        f"A start on it fetches about {seen['start_fetches_mb']} MB more."
        if seen["start_fetches"]
        else ("A start on it gets the current files of the guest from this program.")
    )
    return f"The image is older than this program, and it works. {more}"


def older_images(home):
    """count_older() of the compute images that this profile published, or None."""
    from .cloud_worker_env import _pending_record

    receipts = _pending_record(home / ".dot_bridge" / "cloud-readiness.json").get("publications")
    rows = [r for r in receipts.values() if isinstance(r, dict)] if isinstance(receipts, dict) else []
    rows = [r for r in rows if compute_config_name(r.get("name"))]
    program = Program()
    return count_older({r["name"]: seen for r in rows if (seen := older_image(r, program))}, len(rows))


def count_older(older, published):
    """{"count", "published", "names", "refused", "start_fetches_mb"}. The names in `refused` need a new image first."""
    if not older:
        return None
    names = sorted(older, key=lambda name: (len(name), name))
    works = [name for name in names if older[name]["state"] == "older"]
    return {
        "count": len(works),
        "published": published,
        "names": works,
        "refused": [name for name in names if name not in works],
        "start_fetches_mb": max(seen["start_fetches_mb"] for seen in older.values()),
    }


def older_images_text(found, command):
    """One or two sentences for the list and for the end of an update, and the command for one image: command(name)."""
    told, of = [], f"of {found['published']} published images"
    if found["count"]:
        more = f", and a start on one fetches about {found['start_fetches_mb']} MB more"
        more = more if found["start_fetches_mb"] else ""
        told.append(f"{found['count']} {of} are older than this program. They work{more}.")
    if refused := found["refused"]:
        told.append(f"{len(refused)} {of} have the setup of an earlier version. A start on them is refused.")
    return " ".join([*told, f"This makes one current: {command((refused or found['names'])[0])}"])


def inputs(folder=None):
    require(CACHE_PROGRAM.is_file(), "Missing release_cache.py. Reinstall the guest package.")
    try:
        pins = read_pins()
    except FileNotFoundError as exc:
        raise BridgeError("Missing pins.env. Reinstall the guest package.", code="environment_unverified") from exc
    required = {
        "setup.sh": "SETUP_SH",
        "kit.pin": "KIT_PIN",
        "resize2fs": "RESIZE2FS",
        "debugfs": "DEBUGFS",
        "e2fsck": "E2FSCK",
    }
    if folder is not None:
        require(folder.is_dir(), "Guest inbox missing. Supply an existing --guest-inbox directory or omit it.")
    required = {
        name: key
        for name, key in required.items()
        if name in {"setup.sh", "kit.pin"} or folder is not None and (folder / name).is_file()
    }
    if folder is not None and (folder / "podnet").exists():
        required["podnet"] = "PODNET"
    contents = {}
    for name, key in required.items():
        packaged = folder is None or (name in {"setup.sh", "kit.pin"} and not (folder / name).exists())
        path = VM / PACKAGED.get(name, name) if packaged else folder / name
        require(
            path.is_file(), f"Missing {name}. Restore the guest package or supply the pinned file in --guest-inbox."
        )
        data = path.read_bytes()
        allowed = {pins["PIN_" + key]} if packaged else accepted(pins, key)
        require(hashlib.sha256(data).hexdigest() in allowed, "Guest bake digest mismatch: " + name)
        contents[name] = data
    # This inventory was measured from the pristine, digest-verified release disk.
    stock_file = VM.parent / "stock-tools.json"
    require(stock_file.is_file(), "Missing stock-tools.json. Reinstall the guest package.")
    stock = json.loads(stock_file.read_text(encoding="utf-8").replace("PINNED_SHA256=", ""))
    images = [
        line.split()[1]
        for line in contents["kit.pin"].decode("ascii").splitlines()
        if line.startswith("file=root.ext4.zst ")
    ]
    if images == [stock["image_sha256"]]:
        contents["guest-tools.json"] = json.dumps(stock["tools"], sort_keys=True).encode()
    public_ca = (VM.parent / "isrg-root-x1.crt").read_text(encoding="ascii")
    public_pin = "96bcec06264976f37460779acf28c5a7cfe8a3c0aae11a8ffcee05c0bddf08c6"  # PinnedSha256
    require(
        hashlib.sha256(ssl.PEM_cert_to_DER_cert(public_ca)).hexdigest() == public_pin,
        "Damaged packaged ISRG Root X1 certificate.",
    )
    contents["proxy-ca.pem"] = public_ca.encode("ascii")
    contents["proxy-ca.sha256"] = (public_pin + "\n").encode("ascii")
    if folder is None:
        return contents
    ca_files = ("proxy-ca.sha256", "proxy-ca.pem")
    if any((folder / name).exists() for name in ca_files):
        for name in ca_files:
            require((folder / name).is_file(), f"Missing {name}. Supply the public CA and its DER SHA-256 together.")
        expected = (folder / "proxy-ca.sha256").read_text(encoding="ascii").strip()
        pem = (folder / "proxy-ca.pem").read_text(encoding="ascii").strip()
        require(
            re.fullmatch(r"-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+-----END CERTIFICATE-----", pem)
            and hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest() == expected,
            "Expected exactly the operator-pinned public proxy CA.",
        )
        contents["proxy-ca.pem"] = (pem + "\n").encode("ascii")
        contents["proxy-ca.sha256"] = (expected + "\n").encode("ascii")
    if (folder / "guest-tools.json").exists():
        from .compute_admission import GUEST_BASE_TOOLS, R4_TOOLS, R5_TOOLS

        tools = json.loads((folder / "guest-tools.json").read_bytes())
        require(set(GUEST_BASE_TOOLS) <= set(tools) <= set(R4_TOOLS + R5_TOOLS), "Invalid guest tool inventory.")
        for name, item in tools.items():
            require(
                isinstance(item, dict)
                and set(item) == {"sha256", "version"}
                and re.fullmatch("[0-9a-f]{64}", item["sha256"])
                and isinstance(item["version"], str)
                and 0 < len(item["version"]) <= 160
                and item["version"].isprintable(),
                "Invalid guest tool attestation: " + name,
            )
        contents["guest-tools.json"] = json.dumps(tools, sort_keys=True).encode()
    return contents


def filesystem_tool_pins():
    pins = read_pins()
    return {name: pins["PIN_" + name.upper()] for name in ("debugfs", "resize2fs", "e2fsck")}


def operator_ca(contents):
    """True when the operator supplied the proxy CA through --guest-inbox."""
    pin = contents.get("proxy-ca.sha256")
    return pin is not None and pin.decode("ascii").strip() != PACKAGED_CA_PIN


def desired_digest():
    return _digest()


def desired_core_digest():
    """The guest inputs without the proxy CA: the CA is chosen at bake time unless the operator pins one."""
    return _digest(exclude=CA_FILES)


def proxy_ca_receipt():
    return _proxy_ca.get()


def _digest(exclude=()):
    contents = _active.get()
    if contents is None:
        return None
    inventory = {name: hashlib.sha256(data).hexdigest() for name, data in contents.items() if name not in exclude}
    inventory["release_cache.py"] = hashlib.sha256(CACHE_PROGRAM.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    inventory["bake_program"] = hashlib.sha256(FINISH.encode()).hexdigest()
    inventory["tool_pins"] = filesystem_tool_pins()
    return hashlib.sha256(json.dumps(inventory, sort_keys=True).encode()).hexdigest()


# A new compute configuration is published by `create`, so it gets the same guest bake and manifest as a guarded
# update; without it the first lease is refused until `configuration update` (CMP-38).
GUEST_BAKE_VERBS = frozenset({"create", "update", "verify"})


@contextmanager
def requested(args):
    folder = getattr(args, "guest_inbox", None)
    dedicated = (
        getattr(args, "configuration_action", None) in GUEST_BAKE_VERBS
        and compute_config_name(getattr(args, "config_name", None))
        and not getattr(args, "no_wait", False)
    )
    if folder is None and not dedicated:
        yield
        return
    require(
        args.configuration_action in GUEST_BAKE_VERBS
        and compute_config_name(args.config_name)
        and not getattr(args, "no_wait", False),
        "A guest inbox requires a waited create or update of a dedicated dot-bridge compute configuration.",
    )
    token = _active.set(inputs(Path(folder) if folder is not None else None))
    directory = _folder.set(str(Path(folder).resolve()) if folder is not None else None)
    detected = _proxy_ca.set(None)
    try:
        yield
    finally:
        _active.reset(token)
        _folder.reset(directory)
        _proxy_ca.reset(detected)


FINISH = """
import hashlib,json,os,sys
from pathlib import Path
stage=Path(sys.argv[1])
target=stage.parent/"compute-guest-in"
def verified(path,expected):
    if path.resolve(strict=True)!=path or not path.is_file(): raise ValueError("unsafe guest input")
    with path.open("rb") as f:
        if hashlib.file_digest(f,"sha256").hexdigest()!=expected: raise ValueError("damaged guest input")
for name,(digest,count) in json.loads(sys.argv[2]).items():
    with (stage/name).open("xb") as dest:
        os.fchmod(dest.fileno(),0o700)
        for index in range(count):
            part=stage/(name+"."+str(index))
            with part.open("rb") as src: dest.write(src.read())
            part.unlink()
        dest.flush(); os.fsync(dest.fileno())
    verified(stage/name,digest)
import subprocess
result=subprocess.run([sys.executable,"-IB","-c",sys.argv[3],"--bake",str(stage),sys.argv[4]])
if result.returncode: sys.exit(result.returncode)
if target.exists():
    import ctypes
    if target.resolve(strict=True) != target or not target.is_dir():
        raise ValueError("invalid previous guest inbox")
    # Both entries are in the private build draft. Exchange them atomically; the
    # original publication remains available and the caller cleans this unique stage.
    libc=ctypes.CDLL(None,use_errno=True)
    if libc.renameat2(-100,os.fsencode(stage),-100,os.fsencode(target),2):
        raise OSError(ctypes.get_errno(),"cannot exchange staged guest inputs")
else: stage.rename(target)
os.sync()
"""


class BakeFailure(BridgeError):
    code = "environment_unverified"


DETECT_CA = """
import hashlib,json,os,ssl,subprocess,sys,tempfile
from pathlib import Path
probe,url=sys.argv[1],sys.argv[2]
def works(cafile):
    # An empty --capath keeps curl from also trusting the system store, which already holds the proxy CA.
    with tempfile.TemporaryDirectory() as empty:
        argv=["curl","-fsS","--max-time","20","--cacert",cafile,"--capath",empty,"-o","/dev/null",url]
        run=subprocess.run(argv,capture_output=True,text=True)
    return run.returncode==0,(run.stderr.strip().splitlines() or [""])[-1][:160]
try:
    ok,why=works(probe)
    if ok:
        print(json.dumps({"source":"packaged"})); sys.exit(0)
    for path in sorted((Path("/usr/local")/"share"/"ca-certificates").glob("*.crt")):
        try:
            der=ssl.PEM_cert_to_DER_cert(path.read_text(encoding="ascii"))
        except (ValueError,UnicodeDecodeError,OSError):
            continue
        pem=ssl.DER_cert_to_PEM_cert(der)
        with tempfile.NamedTemporaryFile("w",suffix=".pem",delete=False) as f:
            f.write(pem)
        try:
            text=subprocess.run(["openssl","x509","-noout","-ext","basicConstraints"],input=pem,capture_output=True,text=True).stdout
            if "CA:TRUE" in text and works(f.name)[0]:
                print(json.dumps({"source":"environment","file":path.name,"pem":pem,"sha256":hashlib.sha256(der).hexdigest()}))
                sys.exit(0)
        finally:
            os.unlink(f.name)
    print(json.dumps({"source":"none","detail":why}))
finally:
    os.unlink(probe)
"""


def detect_proxy_ca(exec_checked, write, contents, token):
    """Pick the CA the build environment's HTTPS egress actually presents (CMP-20).

    The packaged root wins when it verifies a real HTTPS fetch; otherwise the first CA certificate the
    platform installs as local CA certificates that verifies the same fetch. The choice is
    pinned by DER SHA-256 in the publication receipt. Lease admission repeats the selection in the lease
    container (compute_guest.lease_proxy_ca), whose egress proxy is the one the guest uses."""
    probe = f"/workspace/.compute-guest-ca-probe-{token}.pem"
    write(probe, contents["proxy-ca.pem"])
    data = json.loads(exec_checked(["python3", "-IB", "-c", DETECT_CA, probe, CA_PROBE_URL], timeout=120))
    if data.get("source") == "packaged":
        return {"source": "packaged", "sha256": PACKAGED_CA_PIN}, None
    if data.get("source") == "environment":
        pem = data["pem"].encode("ascii")
        digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(data["pem"])).hexdigest()
        require(digest == data["sha256"] and re.fullmatch(r"[\w.-]{1,96}", data["file"]), "Invalid detected proxy CA.")
        return {"source": "environment", "sha256": digest, "file": data["file"]}, pem
    # The bake container's egress can differ from a lease's: admission selects the lease's proxy CA again.
    logging.getLogger(__name__).warning(
        "No CA verified HTTPS egress in the bake container (%s); keeping the packaged root.",
        stderr_detail(data.get("detail", ""))[:160],
    )
    return {"source": "packaged", "sha256": PACKAGED_CA_PIN, "verified": False}, None


def inject(service, lease, config_id):
    contents = _active.get()
    if contents is None:
        return
    require(
        lease
        and compute_config_name(lease.get("config_name"))
        and lease.get("environment_config_id") == config_id
        and lease.get("snapshot") is True,
        "Guest bake lost its dedicated snapshot binding.",
    )
    env = lease["environment_id"]
    stage = "/workspace/.compute-guest-bake-" + secrets.token_hex(16)

    def exec_checked(argv, timeout=120):
        result = service.execute(env, argv, cwd="/workspace", timeout_ms=timeout * 1000)
        status = result.get("exit_code")
        if status != 0:
            detail = stderr_detail(result.get("stderr"), bake=True)
            code = status if type(status) is int and -255 <= status <= 255 else "unknown"
            message = f"Guest snapshot input staging failed. {argv[0]} exit {code}. {detail}"
            logging.getLogger(__name__).error("%s", message)
            raise BakeFailure(message)
        return result.get("stdout")

    from functools import partial

    from .upload_slots import upload

    exec_checked(["mkdir", "-m", "700", "--", stage])
    try:
        staged = dict(contents)
        proxy_ca = None
        if not all(name in contents for name in CA_FILES):
            pass  # an inventory without CA files has nothing to select
        elif operator_ca(contents):
            proxy_ca = {"source": "operator", "sha256": contents["proxy-ca.sha256"].decode("ascii").strip()}
        else:
            proxy_ca, pem = detect_proxy_ca(
                exec_checked, lambda path, data: service.write_file(env, path, data), contents, stage[-32:]
            )
            if pem is not None:
                staged.update({"proxy-ca.pem": pem, "proxy-ca.sha256": (proxy_ca["sha256"] + "\n").encode("ascii")})
        _proxy_ca.set(proxy_ca)
        manifest = {}
        for name, data in staged.items():
            count = 0
            for offset in range(0, len(data), 512 * 1024):
                part, target = data[offset : offset + 512 * 1024], f"{stage}/{name}.{count}"
                upload(partial(service.write_file, env, target, part))  # A broken part goes again, not the whole file.
                count += 1
            manifest[name] = [hashlib.sha256(data).hexdigest(), count]
        cache_program = CACHE_PROGRAM.read_text(encoding="utf8")
        tool_pins = {name: read_pins()["PIN_" + name.upper()] for name in ("debugfs", "e2fsck", "resize2fs")}
        output = exec_checked(
            ["python3", "-IB", "-c", FINISH, stage, json.dumps(manifest), cache_program, json.dumps(tool_pins)],
            timeout=1800,
        )
        receipt = helper_receipt(output)
    except BaseException:
        # Only the stage whose exclusive creation succeeded is eligible for cleanup.
        # A secondary cleanup error must not replace the original staging refusal.
        from contextlib import suppress

        with suppress(Exception):
            exec_checked(["rm", "-rf", "--", stage])
        raise
    exec_checked(["rm", "-rf", "--", stage])
    return receipt


def helper_receipt(output):
    """Persist only pinned metadata and bounded diagnostics from the draft."""
    from .guest_kit.release_cache import BWRAP_BINARY, BWRAP_STATIC, failure_detail, helper_pins

    try:
        data = json.loads(output)
        choices = ("static", "image", "debian")
        source = data["source"]
        digest = data["sha256"]
        version = helper_pins()[digest]
        if source == "static" and digest != BWRAP_STATIC or source == "debian" and digest != BWRAP_BINARY:
            raise ValueError
        rejected = data["rejected"]
        if version != data["version"] or list(rejected) != list(choices[: choices.index(source)]):
            raise ValueError
        return {
            "source": source,
            "version": version,
            "sha256": data["sha256"],
            "rejected": {key: failure_detail(value) for key, value in rejected.items()},
        }
    except (KeyError, TypeError, ValueError, AttributeError):
        raise BakeFailure("Invalid namespace helper bake receipt.") from None
