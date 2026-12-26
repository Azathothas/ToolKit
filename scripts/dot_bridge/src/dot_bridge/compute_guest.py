"""Control a lease's UML kit using the authenticated environment service."""

import base64
import hashlib
import json
import re
import secrets
import shlex
import time
import zlib
from contextvars import ContextVar
from pathlib import Path

from . import compute_keys
from .cloud_env import check_command
from .cloud_worker_env import require_compute_config
from .compute_draft import local, operation, require
from .compute_errors import stderr_detail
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


# Supervisors staged by earlier builds of this release line; they differ only in diagnostics and waits.
PREVIOUS_SUPERVISORS = (
    "485cb69a5fbeb726ea71a9c117af64171c073d1098053390170e1ef1239ce249",  # PinnedSha256
    "7d5994d42ce2182d786eb1b0e9016c561dec8ed49576c7eba3c48e810c3fb523",  # PinnedSha256
    "e6a625709502cab9dc939b34354d74d363e936cee92a59dfe06b3601a3fe5369",  # PinnedSha256
    "698f2021a17a7cda5dc7715055e9fca8c4d04603db756233e2a2ec69a9b94cfd",  # PinnedSha256
    "e15f9d73be92ea69a70feef56e3a4b44a6e1e17ad7da9f10e13be551d6207bfc",  # PinnedSha256
)

# The kit of the machines that run the previous router pin. Such a guest keeps it until its next start (stage.py).
PREVIOUS_KIT = {
    "endpoint.py": (
        "0273c235c37af4fbd69b2bb304dbcbb45b2bede33e8ac506f2d2f53594d25c5d",  # PinnedSha256
        "9cb754fc00db3a1b73a51d8605aeb8ad3c2f617acbb614affe01d69ee9167943",  # PinnedSha256
    ),
    "guest_up.py": (
        "a5025b53410e2c6a2fa17d08d0b993ee62863292646af8d34b975a03894cfc3e",  # PinnedSha256
        "6a109f131b6b1c904562a1ebe642a21e36158874de7bf27f378f355f911f3554",  # PinnedSha256
        "f0d1442572acdce2ead937f402633ff52307414281ff4e9198c3ebd50924762b",  # PinnedSha256
        *PREVIOUS_SUPERVISORS,
    ),
    "portal.py": (
        "21eb3fb4ff51f7efab7e74e542bc4754abe7269e79b8a4820be355d55b4d1827",  # PinnedSha256
        "6bc882142790959bb3ecceec0ee1bd6cfcd376e623bcc9910d721a0019771880",  # PinnedSha256
    ),
    "ssh_client.py": ("859bee2c6182528b3c97c661dd62e9dd5347aa5ebebcb260652781b7ab006940",),  # PinnedSha256
    "trust.py": (
        "e0e95fdb1862870d14c3540779627266c3116a6e467e0186206cbb45c6ce80aa",  # PinnedSha256
        "c446cc5f1238e591c72e006ca0e88ce4a7cf86fef94097ca6fc933d4d941150e",  # PinnedSha256
    ),
    "verify.py": (
        "30cbc6e38d16e3e98c9759304edab0009cc9c9b160abe45932a48b836549cb75",  # PinnedSha256
        "29bd8b6e284d961551777f4fc191803647f0af1cc322981b3524591a5c809403",  # PinnedSha256
    ),
    "podnet.py": (
        "5f836d429fead32e3b2079fa989058e949b6ecb571688a72075182e584a6c1d2",  # PinnedSha256
        "871e73cbcbd1a8a9f468f8ff8ded1ab1b75b36b56d287e49fc4992c18e05d380",  # PinnedSha256
        "5c44db60e58cfc3789460c015c7e43c9e70b204076b01fd3251a4ec3f375f43a",  # PinnedSha256
    ),
    "pins.env": (
        "0044953d871621e11a44fe6ae33da5879582b97008988ba34dfa698d58f4564b",  # PinnedSha256
        "96ed0c6f9e5355d4c74ede4e26dbd521fe7355e0588853e6d8fab1877f7b2fd0",  # PinnedSha256
        # The same file with only the router pin set to v0.4.0-beta.29, on machines that were moved by hand.
        "730407ef2d3453a59fdd226c2592369b5207db895298128270943d555f401781",  # PinnedSha256
    ),
    "release_cache.py": (
        "7fee275c510e7a3942b70e5cc9f31fbb140408a568ac4a1f361089cf705de8e9",  # PinnedSha256
        "2567f4e5b4d89ea6adccc16dee431435c921bc05279fcf818d12a8b2a2be4cad",  # PinnedSha256
    ),
    "tls_drill.sh": (
        "2c26853628127b82353ab9312592e1f079f3e1a065b5f31d3e3606486e730212",  # PinnedSha256
        "5009d941b4941c3b108e50539a916702a59c6d22b4c3b6887667fa5183f9eb1f",  # PinnedSha256
        "d43dbef10cd5fe1cb5987842572a58f5bb55b3dfb597c693cf1ff9fde8dd0ee5",  # PinnedSha256
    ),
}

# The kit's exit status when a guest step timed out while the guest was saturated (EX_TEMPFAIL, CMP-40).
GUEST_BUSY_EXIT = 75
# VERIFY: the staged kit is not one of ours. Only an admission puts it back.
KIT_CHANGED_EXIT = 76


def route_option():
    """`--via` for a first boot when DOT_BRIDGE_GUEST_PODNET_VIA selects the podnet route (warp or out)."""
    from .registry import process as bridge_env

    via = (bridge_env.get("DOT_BRIDGE_GUEST_PODNET_VIA") or "").strip().lower()
    if not via:
        return []
    require(via in {"warp", "out"}, "DOT_BRIDGE_GUEST_PODNET_VIA must be warp or out.")
    return ["--via", via]


def payload():
    return {name: (KIT / name).read_bytes().replace(b"\r\n", b"\n") for name in FILES}


# Linux takes at most 131,071 bytes in one argument. A longer kit goes through a file.
KIT_ARGUMENT_BYTES = 100_000


def packed_kit(manager, row):
    """The argument that stage.py unpacks."""
    files = json.dumps({name: body.decode("latin-1") for name, body in payload().items()})
    kit = base64.b64encode(zlib.compress(files.encode(), 9))
    if len(kit) <= KIT_ARGUMENT_BYTES:
        return kit.decode("ascii")
    path = "/tmp/.dot-bridge-kit-" + secrets.token_hex(16)
    manager.service.write_file(row["environment_id"], path, kit)
    return f"file:{path}:{hashlib.sha256(kit).hexdigest()}"


def known_digests(member):
    """The digests that the bridge accepts for each staged kit file of this lease."""
    from .compute_draft import DUAL_PLANE_RECIPE, prior_recipe

    known = {name: [hashlib.sha256(data).hexdigest(), *PREVIOUS_KIT.get(name, ())] for name, data in payload().items()}
    older = {}
    if prior_recipe(member):
        # Existing published leases can still carry the preceding staged kit.
        # Fresh bakes and the TLS admission command use the current release pins.
        older = {
            "guest_up.py": "30732bed0808fe632a2fe6bbe4c822b6894dba6810a4420d78243659af6f5c93",  # PinnedSha256
            "pins.env": "bbea52de7e3002a88ae86f444ffad4f1c249022b56e9d56d770389116ede1506",  # PinnedSha256
            "release_cache.py": "9a5b7217b763d035da1fedf5582b766f75b61ccc1676bf2e11d7373ea16e43d8",  # PinnedSha256
            "tls_drill.sh": "0aa05fb70064723b2546003bcaa9e6665f052b59afaf36054754c8be73ed2244",  # PinnedSha256
            "verify.py": "383045d7f4b53790dc0d65852d618b1ad88d2d455826ea85e02b2ec97522be9d",  # PinnedSha256
        }
    for name, digest in older.items():
        known[name].append(digest)
    if (member.get("publication") or {}).get("recipe") == DUAL_PLANE_RECIPE:
        known["portal.py"].append("4eb1bc2e99eb4eb8a604db95db36a4c47432b8cee1d595ea57e1063db2b354c9")  # PinnedSha256
        known["guest_up.py"].append("d51aa911eb96c9df262400016f23ac30b380e4c00dbd7b11d0db9591f29c067e")  # PinnedSha256
    return known


def execute(manager, row, argv, timeout, **kwargs):
    reply = manager.service.execute(
        row["environment_id"], argv, cwd="/workspace", output_bytes_cap=8192, timeout_ms=timeout * 1000, **kwargs
    )
    status = reply.get("exit_code")
    if status == GUEST_BUSY_EXIT or status is None:
        # A guest busy with heavy disk or CPU work answers late; that is no evidence about the lease. Report it
        # as transient so the last proof is kept and the next timer tick checks again (CMP-40). A missing exit
        # status means the service ended the command at its timeout: the outcome is unknown, not a refusal.
        detail = stderr_detail(reply.get("stderr"), limit=400)
        raise BridgeError(
            "The UML guest is busy and did not answer in time. The lease keeps its admission and is checked "
            "again shortly. " + (detail or "The guest kit command did not finish within its time limit."),
            code="cloud_env_busy",
            details={"reason": "guest_busy", "retry_after_s": 30},
        )
    if status != 0:
        # The kit reports its stage, program, exit status and a scrubbed stderr tail (CMP-17). The timer starts a guest
        # that does not run or answer, and asks again after any other failure.
        detail = stderr_detail(reply.get("stderr"), limit=800)
        require(
            False,
            "Guest kit operation failed. " + (detail or "Check the private installer log."),
            "guest_kit_changed" if status == KIT_CHANGED_EXIT else "guest_unavailable",
        )
    return reply["stdout"].strip()


def prepare(manager, worker, row, net):
    local(manager, worker, row)
    spec = row["compute"]["publication"]["manifest"]
    manifest_check = """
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
print(pin.decode("ascii").strip())
"""
    published_pin = execute(manager, row, ["python3", "-IB", "-c", manifest_check, spec], 30)
    public = compute_keys.identity(manager.home, worker)
    fingerprint = execute(
        manager,
        row,
        [
            "python3",
            "-IB",
            "-c",
            (KIT / "stage.py").read_text(encoding="utf8"),
            worker,
            public,
            packed_kit(manager, row),
            net,
            json.dumps(known_digests(row["compute"])),
        ],
        180,
    )
    require(re.fullmatch("[a-f0-9]{64}", fingerprint), "Guest CA fingerprint unavailable.")
    require(fingerprint == published_pin, "Staged guest proxy CA pin differs from the approved publication.")
    return lease_proxy_ca(manager, worker, row, fingerprint)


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


VERIFY = """
import hashlib,json,os,stat,sys
from pathlib import Path
root = Path("/workspace") / sys.argv[1] / "kit"
def refuse(why):
    print(why,file=sys.stderr); sys.exit(76)
try:
    if root != root.resolve(strict=True): refuse("unexpected kit directory")
    for name,digest in json.loads(sys.argv[2]).items():
        path=root/name
        info=path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022 or info.st_uid != os.getuid():
            refuse("invalid guest kit file")
        if hashlib.sha256(path.read_bytes()).hexdigest() not in digest: refuse("guest kit changed")
except FileNotFoundError: refuse("FileNotFoundError: guest kit file missing")
import runpy
sys.argv=[str(root/"guest_up.py"),*sys.argv[3:],"--lease",sys.argv[1]]
runpy.run_path(str(root/"guest_up.py"))["main"](receipt=True)
"""


def control(manager, worker, row, action, *options, **environment):
    require(
        handle_of(worker) == worker and action in {"up", "stop", "restart", "kill", "ident", "status"},
        "Invalid guest operation.",
    )
    local(manager, worker, row)
    if action in {"up", "restart"} and row["compute"].get("direct_tailnet"):
        from .direct_tailnet import heal

        heal(manager, worker, row)  # Every start of a guest comes through here, also the user's own command.
    argv = ["python3", "-IB", "-c", VERIFY, worker, json.dumps(known_digests(row["compute"])), action, *options]
    # A kit of an earlier build ignores a variable that it does not know. An unknown option would refuse the guest.
    extra = {"environment": environment} if environment else {}
    data = json.loads(execute(manager, row, argv, 2100 if action in {"up", "restart"} else 180, **extra))
    require(isinstance(data, dict), "Invalid guest kit response.", "unreadable_answer")
    local(manager, worker, row)
    if data.get("error") == "guest_capacity_changed":
        from .errors import BridgeError

        raise BridgeError(
            "Recorded guest CPU, memory or task affinity changed. Check capacity before restarting.",
            code="environment_unverified",
            details={"reason": "guest_capacity_changed"},
        )
    return data


def command(manager, args):
    from .compute_lifecycle import warn_during_command
    from .compute_session import resolve_handle

    worker = resolve_handle(manager, args.handle)
    work = operation(manager, worker, action="guest " + args.guest_action)
    with warn_during_command(manager, worker), work:
        row = manager.record(worker)
        require(row and row.get("state") == "running", "Compute lease is unavailable.")
        member = row["compute"]
        require_compute_config((member.get("publication") or {}).get("name"))
        require("guest_options" in member, "This lease runs in plain container mode.")
        from .compute_admission import authority_check, record_failure
        from .compute_draft import access
        from .compute_errors import ConfirmedRefusal

        with authority_check(manager, worker, row):
            access(manager, worker, row)
            opts = []

            def mark_stopped():
                record_failure(manager, worker, row, ConfirmedRefusal("Guest listener is being stopped."))
                member["guest_stopped"] = True
                member["admission"] = "incomplete"
                for key in ("routes", "checks", "relay_due"):
                    member.pop(key, None)
                manager._store(worker, row)

            if args.guest_action in ("stop", "kill", "restart"):
                mark_stopped()
            if args.guest_action == "up":
                requested_net = args.net or member["guest_options"]["net"]
                if requested_net == "passt" and (member.get("direct_tailnet") or {}).get("vpn"):
                    from .direct_tailnet import PASST

                    raise BridgeError(PASST, code="invalid_input")
                fingerprint = prepare(manager, worker, row, requested_net)
                reserve_allocation(manager, worker, row, requested_net, args.ram_percent or 80, args.size)
                opts += ["--ca-sha256", fingerprint, *route_option()]
            for key, flag in (("net", "--net"), ("ram_percent", "--ram-percent"), ("size", "--size")):
                if (value := getattr(args, key)) is not None:
                    opts += [flag, str(value)]
            data = control(manager, worker, row, args.guest_action, *opts)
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
                    member["guest_stopped"] = False
                if data.get("network") in {"passt", "podnet"}:
                    member["guest_engine"] = data.get("engine", "inproc")
                    member["guest_net"] = data["network"]
                manager._store(worker, row)
                data = {k: v for k, v in data.items() if k not in {"machine_id", "host_key"}}
                data["host_fingerprint"] = compute_keys.fingerprint(observed["host_key"])
        out = {"handle": worker, **data}
        if args.guest_action in ("up", "restart"):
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
print(json.dumps(dict(host_free_bytes=room.f_bavail*room.f_frsize,image_bytes=disk.st_size,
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


def guest_end(end):
    """The kit's record of how the guest's last life ended, bounded again on this side."""
    if not isinstance(end, dict) or not isinstance(end.get("cause"), str):
        return None
    lived = end.get("lived_s")
    return {
        **{
            k: stderr_detail(end[k])[:300]
            for k in ("at", "cause", "console", "evidence")
            if isinstance(end.get(k), str)
        },
        "lived_s": lived if type(lived) is int else None,
    }


def setup(manager, worker, row, platform_key):
    member = row["compute"]
    cfg = member["guest_options"]
    cert = prepare(manager, worker, row, cfg["net"])
    reserve_allocation(manager, worker, row, cfg["net"], cfg["ram_percent"], cfg.get("size"))
    opts = ["--net", cfg["net"], "--ram-percent", str(cfg["ram_percent"]), "--ca-sha256", cert, *route_option()]
    if cfg.get("size"):
        opts += ["--size", cfg["size"]]
    from .compute_guest_tailnet import asked

    wish = "yes" if asked(manager, member) else "no"
    from .direct_tailnet import names

    road = {"DOT_BRIDGE_GUEST_ROAD": suffix} if (suffix := names(row)) else {}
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

        record_failure(manager, worker, row, ConfirmedRefusal("Guest listener changed."))
        member["admission"] = "certifying"
        member.pop("checks", None)
        member.pop("routes", None)
    member["uml_identity"] = {k: data[k] for k in ("name", "machine_id", "host_key")}
    member["ssh"] = listener
    member["tailnet_wish"] = wish
    member["guest_engine"] = data.get("engine", "inproc")
    member["guest_net"] = data["network"]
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
        prefix = f"{plan['cpus']}v{plan['mem_mib'] // 1024}g{plan['disk_bytes'] // 10**9}d-dots-draft-"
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


def tool_inventory(manager, worker, row, route, names):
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
        "tools": {
            n: dict(
                attested=n in image and image[n]["sha256"] == actual.get(n, {}).get("sha256"),
                ran=actual.get(n, {}).get("ran") is True,
                version=n in image and image[n]["version"] == actual.get(n, {}).get("version"),
            )
            for n in names
        },
    }
