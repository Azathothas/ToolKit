"""Inject pinned guest inputs only into a named, owned compute snapshot during its guarded update."""

import hashlib
import json
import logging
import re
import secrets
import ssl
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from .cloud_worker_env import compute_config_name
from .compute_draft import require
from .compute_errors import stderr_detail
from .errors import BridgeError
from .guest_kit.verify import accepted, read_pins

_active = ContextVar("compute_guest_bake", default=None)
_folder = ContextVar("compute_guest_folder", default=None)


def inbox_args():
    return ["--guest-inbox", _folder.get()] if _folder.get() else []


VM = Path(__file__).with_name("guest_kit") / "vm"
CACHE_PROGRAM = VM.parent / "release_cache.py"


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
        path = (VM if packaged else folder) / name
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
    stock = json.loads(stock_file.read_bytes())
    images = [
        line.split()[1]
        for line in contents["kit.pin"].decode("ascii").splitlines()
        if line.startswith("file=root.ext4.zst ")
    ]
    if images == [stock["image_sha256"]]:
        contents["guest-tools.json"] = json.dumps(stock["tools"], sort_keys=True).encode()
    public_ca = (VM.parent / "isrg-root-x1.crt").read_text(encoding="ascii")
    public_pin = "96bcec06264976f37460779acf28c5a7cfe8a3c0aae11a8ffcee05c0bddf08c6"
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


def desired_digest():
    contents = _active.get()
    if contents is None:
        return None
    inventory = {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()}
    inventory["release_cache.py"] = hashlib.sha256(CACHE_PROGRAM.read_bytes()).hexdigest()
    inventory["bake_program"] = hashlib.sha256(FINISH.encode()).hexdigest()
    inventory["tool_pins"] = filesystem_tool_pins()
    return hashlib.sha256(json.dumps(inventory, sort_keys=True).encode()).hexdigest()


@contextmanager
def requested(args):
    folder = getattr(args, "guest_inbox", None)
    dedicated = (
        getattr(args, "cloudenv_verb", None) in {"update", "verify"}
        and compute_config_name(getattr(args, "config_name", None))
        and not getattr(args, "no_wait", False)
    )
    if folder is None and not dedicated:
        yield
        return
    require(
        args.cloudenv_verb in {"update", "verify"}
        and compute_config_name(args.config_name)
        and not getattr(args, "no_wait", False),
        "A guest inbox requires a waited update of a dedicated dot-bridge compute configuration.",
    )
    token = _active.set(inputs(Path(folder) if folder is not None else None))
    directory = _folder.set(str(Path(folder).resolve()) if folder is not None else None)
    try:
        yield
    finally:
        _active.reset(token)
        _folder.reset(directory)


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

    exec_checked(["mkdir", "-m", "700", "--", stage])
    try:
        manifest = {}
        for name, data in contents.items():
            count = 0
            for offset in range(0, len(data), 512 * 1024):
                service.write_file(env, f"{stage}/{name}.{count}", data[offset : offset + 512 * 1024])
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
