"""Tailscale on a runtime: the fallback transport when Colab's own SSH is not available.

The runtime has no TUN device, so tailscaled runs with userspace networking
and in-memory state; Tailscale SSH answers on the tailnet without an sshd.
The binary is a pinned, SHA-256-verified release tarball.

Keys: prefer minting a fresh key per runtime through the Tailscale API
(`--api-key-file`, needs the `auth_keys` scope): single-use, ephemeral,
pre-authorized and tagged, so the node vanishes when the runtime does and a
reusable key never leaves this machine. `--authkey-file` sends an existing
key instead. The key travels as a file through the Jupyter contents API, is
moved to /run with mode 600 and deleted right after `tailscale up`: it never
appears in kernel code, the kernel's history, a log, or this tool's output.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from pathlib import Path

from .config import Config
from .errors import GcError, UsageError
from .output import Output, kv

VERSION = "1.106.4"
SHA256 = {
    "amd64": "b2ed0c7b6109669d690ceef57e9112a0fc24f45c5cafacdc2ae999a91d1050f1",
    "arm64": "60f9338104b1fef6cb1a9bfc2343ada46af245f31ec725851df267b8fa4d987d",
}
TAILNET_API = "https://api.tailscale.com/api/v2/tailnet/-/keys"
BASE = "/opt/gc_profile/tailscale"
# tailscale(1)'s own default on Linux, so a plain `tailscale status` on the runtime finds the daemon.
SOCKET = "/var/run/tailscale/tailscaled.sock"
# Where runtimes joined by earlier versions run it; still a link to SOCKET for scripts that name it.
LEGACY_SOCKET = "/run/gc_tailscaled.sock"


# `tailscale up --proxy` without a port; versions before the option always ran the proxy here.
PROXY_PORT = 1055
# Guest code defining proxy_port(): the running tailscaled's SOCKS5 port, or None (no daemon, no proxy).
GUEST_PROXY_PORT = f"""
def proxy_port():
    for pid in os.listdir('/proc'):
        try:
            argv = open('/proc/' + pid + '/cmdline', 'rb').read().split(b'\\0') if pid.isdigit() else []
        except OSError:
            continue
        if argv and argv[0] == {BASE + '/tailscaled'!r}.encode():
            ports = [a.rsplit(b':', 1)[1] for a in argv if a.startswith(b'--socks5-server=')]
            return int(ports[0]) if ports and ports[0].isdigit() else None
    return None
"""


def guest_socket(default: str = SOCKET, legacy: str = LEGACY_SOCKET) -> str:
    """Guest code setting `sock`: the daemon's socket, a legacy one if only that runs (an earlier join)."""
    return (f"sock = {default!r} if os.path.exists({default!r}) or not os.path.exists({legacy!r}) "
            f"else {legacy!r}")


def add_commands(add) -> None:
    p = add("tailscale", "join (up) or leave (down) a tailnet from a runtime - fallback for SSH")
    p.add_argument("action", choices=("up", "down", "status"))
    p.add_argument("target", nargs="?", help="session name (default: the only one)")
    p.add_argument("--authkey-file", help="file holding a tskey-auth-... key (or env TS_AUTH_KEY_FILE)")
    p.add_argument("--api-key-file", help="file holding a tskey-api-... key to mint an ephemeral key (or env TS_API_KEY_FILE)")
    p.add_argument("--tag", action="append", default=[], help="ACL tag for a minted key, e.g. tag:colab")
    p.add_argument("--hostname", help="tailnet hostname (default gc-PROFILE-NAME)")
    p.add_argument("--no-ssh", action="store_true", help="do not enable Tailscale SSH")
    p.add_argument("--proxy", type=int, nargs="?", const=PROXY_PORT, metavar="PORT",
                   help=f"also run tailscaled's SOCKS5 and HTTP proxy on localhost:PORT (default {PROXY_PORT}); off "
                        "by default: any process on the runtime, and a nested guest that reaches its loopback, "
                        "could use the tailnet as this node through it")


def _read_key(path: str | None, env: str, prefix: str) -> str | None:
    path = path or os.environ.get(env)
    if not path:
        return None
    try:
        value = Path(path).expanduser().read_text(encoding="utf-8").strip()
    except OSError as error:
        raise GcError("tailscale_key_unreadable", f"Cannot read {path}: {error}") from None
    if not value.startswith(prefix):
        raise GcError("tailscale_key_invalid", f"{path} does not hold a {prefix}... key.")
    return value


def mint_key(api_key: str, tags: list[str], description: str) -> str:
    import requests

    body = {"capabilities": {"devices": {"create": {"reusable": False, "ephemeral": True, "preauthorized": True,
                                                     "tags": tags}}},
            "expirySeconds": 900, "description": description[:50]}
    try:
        response = requests.post(TAILNET_API, json=body, auth=(api_key, ""), timeout=(10, 30))
    except requests.RequestException as error:
        raise GcError("network", f"Tailscale API unreachable: {error}") from None
    if response.status_code != 200:
        raise GcError("tailscale_mint_failed", f"Tailscale API returned HTTP {response.status_code}.",
                      details={"body": response.text[:300]},
                      hint="The API key needs the auth_keys scope, and every --tag must be owned by it.")
    return response.json()["key"]


def pin() -> dict:
    """The tailscale release to install: pinned here, overridable without a code change.

    GC_PROFILE_TAILSCALE_VERSION with GC_PROFILE_TAILSCALE_SHA256_AMD64 / _ARM64
    move the pin; GC_PROFILE_TAILSCALE_BASE_URL points at a mirror laid out like
    pkgs.tailscale.com/stable.
    """
    version = os.environ.get("GC_PROFILE_TAILSCALE_VERSION", VERSION)
    sha = dict(SHA256)
    for arch in ("amd64", "arm64"):
        override = os.environ.get(f"GC_PROFILE_TAILSCALE_SHA256_{arch.upper()}")
        if override:
            sha[arch] = override.lower()
        elif version != VERSION:
            sha.pop(arch, None)  # a moved version without its checksum is refused
    base = os.environ.get("GC_PROFILE_TAILSCALE_BASE_URL", "https://pkgs.tailscale.com/stable").rstrip("/")
    return {"version": version, "sha256": sha, "base": base}


def tarball_url(release: dict, arch: str) -> str:
    return f"{release['base']}/tailscale_{release['version']}_{arch}.tgz"


def guest_install_code(release: dict, local_tarball: str | None = None) -> str:
    """Kernel code that installs tailscale from the pin (or a tarball already pushed to the guest)."""
    return f"""
import hashlib, json, os, platform, tarfile, urllib.request
release = {json.dumps(release)}
local = {local_tarball!r}
base = {BASE!r}
def result(**fields):
    print('GCP_RESULT ' + json.dumps(fields))
arch = {{'x86_64': 'amd64', 'aarch64': 'arm64'}}.get(platform.machine())
binary = os.path.join(base, 'tailscale')
marker = os.path.join(base, 'version')
current = open(marker).read().strip() if os.path.exists(marker) and os.path.exists(binary) else None
if arch is None:
    result(ok=False, reason='unsupported_arch', machine=platform.machine())
elif current == release['version']:
    result(ok=True, installed='already', version=release['version'], arch=arch)
elif arch not in release['sha256']:
    result(ok=False, reason='pin_missing', arch=arch)
else:
    os.makedirs(base, exist_ok=True)
    try:
        if local:
            data = open(local, 'rb').read()
            os.unlink(local)
        else:
            url = release['base'] + '/tailscale_' + release['version'] + '_' + arch + '.tgz'
            data = urllib.request.urlopen(url, timeout=120).read()
    except Exception as error:
        result(ok=False, reason='pin_unavailable', arch=arch, error=type(error).__name__ + ': ' + str(error)[:200])
    else:
        if hashlib.sha256(data).hexdigest() != release['sha256'][arch]:
            result(ok=False, reason='pin_mismatch', arch=arch)
        else:
            path = os.path.join(base, 'ts.tgz')
            open(path, 'wb').write(data)
            # The 'data' filter (3.12+, and security releases before) refuses links and special
            # files; 3.14 defaults to it. Asking for it also silences 3.13's DeprecationWarning.
            safe = {{'filter': 'data'}} if hasattr(tarfile, 'data_filter') else {{}}
            with tarfile.open(path) as tar:
                for member in tar.getmembers():
                    if member.name.endswith(('/tailscale', '/tailscaled')):
                        member.name = os.path.basename(member.name)
                        tar.extract(member, base, **safe)
            os.unlink(path)
            open(marker, 'w').write(release['version'])
            result(ok=True, installed='now', version=release['version'], arch=arch, source='host' if local else 'guest')
"""


def guest_up_code(staged_key: str, hostname: str, ssh: bool, proxy: int | None = None) -> str:
    """Kernel code that starts tailscaled (userspace) and joins with the staged key file.

    The daemon listens on tailscale(1)'s default socket, the binary is linked
    into /usr/local/bin (unless something is there already) and the legacy
    socket path links to the default one: a plain `tailscale ...` on the
    runtime works, and so does a script written for the old path. Its SOCKS5
    and HTTP proxy run only with `proxy` (a port on localhost). A daemon that
    already runs is kept as it is; the result reports its actual proxy port.
    """
    flags = ["--hostname", hostname, "--accept-dns=false", "--accept-routes=false", "--timeout=120s"]
    if ssh:
        flags.append("--ssh")
    daemon = ["--tun=userspace-networking", "--state=mem:"]
    if proxy:
        daemon += [f"--socks5-server=localhost:{proxy}", f"--outbound-http-proxy-listen=localhost:{proxy}"]
    return f"""
import json, os, subprocess, time
base = {BASE!r}
binary = os.path.join(base, 'tailscale')
{guest_socket()}
{GUEST_PROXY_PORT}
if not os.path.exists(sock):
    os.makedirs(os.path.dirname(sock), exist_ok=True)
    subprocess.Popen(['setsid', os.path.join(base, 'tailscaled'), '--socket', sock] + {daemon!r},
                     stdout=open('/var/log/gc_tailscaled.log', 'ab'), stderr=subprocess.STDOUT, start_new_session=True)
    for _ in range(50):
        if os.path.exists(sock):
            break
        time.sleep(0.2)
for target, link in ((sock, {LEGACY_SOCKET!r}), (binary, '/usr/local/bin/tailscale')):
    if target != link and not os.path.lexists(link):
        try:
            os.symlink(target, link)
        except OSError:
            pass
staged = {staged_key!r}
keyfile = '/run/gc_ts.key'
try:
    data = open(staged, 'rb').read().strip()
finally:
    os.unlink(staged)
fd = os.open(keyfile, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
os.write(fd, data)
os.close(fd)
del data
try:
    r = subprocess.run([binary, '--socket', sock, 'up', '--auth-key=file:' + keyfile] + {flags!r},
                       capture_output=True, text=True)
finally:
    os.unlink(keyfile)
print(r.stdout[-500:], r.stderr[-500:])
s = subprocess.run([binary, '--socket', sock, 'status', '--json'], capture_output=True, text=True)
info = json.loads(s.stdout) if s.returncode == 0 else {{}}
me = info.get('Self') or {{}}
print('GCP_RESULT ' + json.dumps({{'ok': r.returncode == 0, 'ips': me.get('TailscaleIPs'), 'dns': me.get('DNSName'),
                                   'hostname': me.get('HostName'), 'socket': sock, 'proxy': proxy_port()}}))
raise SystemExit(r.returncode)
"""


def host_tarball(release: dict, arch: str) -> bytes:
    """Fetch (and cache, by checksum) the pinned tarball on this machine, for a guest without egress."""
    import hashlib

    import requests

    from .config import data_dir

    expected = release["sha256"].get(arch)
    if not expected:
        raise GcError("pin_missing", f"No checksum pinned for tailscale {release['version']} on {arch}.")
    cache = data_dir() / "cache" / f"tailscale-{expected}.tgz"
    if cache.exists() and hashlib.sha256(cache.read_bytes()).hexdigest() == expected:
        return cache.read_bytes()
    try:
        data = requests.get(tarball_url(release, arch), timeout=(10, 300)).content
    except requests.RequestException as error:
        raise GcError("pin_unavailable", f"tailscale {release['version']} cannot be downloaded here either: {error}",
                      hint="Set GC_PROFILE_TAILSCALE_BASE_URL to a mirror, or move the pin.") from None
    if hashlib.sha256(data).hexdigest() != expected:
        raise GcError("pin_mismatch", f"The tailscale {release['version']} tarball does not match its pinned checksum.")
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(data)
    return data


GUEST_DOWN = f"""
import json, os, subprocess
{guest_socket()}
r = subprocess.run([{BASE + '/tailscale'!r}, '--socket', sock, 'logout'], capture_output=True, text=True)
subprocess.run(['pkill', '-f', {BASE + '/tailscaled'!r}])
print('GCP_RESULT ' + json.dumps({{'ok': r.returncode == 0, 'stderr': r.stderr[-300:]}}))
"""

GUEST_STATUS = f"""
import json, os, subprocess
{guest_socket()}
{GUEST_PROXY_PORT}
r = subprocess.run([{BASE + '/tailscale'!r}, '--socket', sock, 'status', '--json'], capture_output=True, text=True)
info = json.loads(r.stdout) if r.returncode == 0 else {{}}
me = info.get('Self') or {{}}
print('GCP_RESULT ' + json.dumps({{'ok': r.returncode == 0, 'backend': info.get('BackendState'),
                                  'ips': me.get('TailscaleIPs'), 'dns': me.get('DNSName'), 'socket': sock,
                                  'proxy': proxy_port()}}))
"""


def _join_record(endpoint: str) -> dict | None:
    """The runtime's tailscale.join, if the ledger has it as still joined."""
    from . import ledger

    for item in ledger.open_items():
        if item.get("event") == "tailscale.join" and item.get("endpoint") == endpoint:
            return item
    return None


def joined_hostname(endpoint: str) -> str | None:
    """The hostname a runtime joined with, if the ledger has it as still joined."""
    joined = _join_record(endpoint)
    return joined.get("hostname") if joined else None


def leave_before_release(profile, name: str, endpoint: str, out: Output) -> bool | None:
    """Log a runtime out of the tailnet before it is released, so its node goes
    away now instead of lingering offline. Best effort; None if it never joined.

    The ledger closes the join only when the node really left, or when its
    key was a minted ephemeral one (the tailnet drops the node once the
    runtime is gone). A node joined with an --authkey-file key may not be
    ephemeral: it stays open in the ledger, and the warning says so.
    """
    from . import ledger
    from .measure import parse_result
    from .runtimes import _exec_capture

    joined = _join_record(endpoint)
    if joined is None:
        return None
    hostname = joined.get("hostname")
    out.info(f"Leaving the tailnet as {hostname}...")
    try:
        result = _exec_capture(profile, name, GUEST_DOWN, 120, history=False)
        ok = bool((parse_result(result.stdout or "") or {}).get("ok"))
    except GcError:
        ok = False
    if ok or joined.get("keySource") == "minted":
        ledger.record("tailscale.leave", profile=profile.name, name=name, endpoint=endpoint, key=f"ts/{endpoint}",
                      hostname=hostname, ok=ok, note="left before release" if ok else "ephemeral node; not logged out")
    else:
        out.warn(f"{hostname} could not log out of the tailnet; if its key was not ephemeral, remove the node "
                 "in the Tailscale admin console (it stays open in gc_profile ledger --open).")
    return ok


def cmd_tailscale(args, out: Output):
    from . import ledger
    from .measure import parse_result
    from .runtimes import _contents, _exec_capture, _named

    profile = Config.load().resolve(getattr(args, "profile", None))
    name, _state, endpoint = _named(profile, args.target)
    hostname = args.hostname or (joined_hostname(endpoint) if args.action != "up" else None) \
        or re.sub(r"[^a-z0-9-]", "-", f"gc-{profile.name}-{name}".lower())[:63]
    if args.proxy is not None and (args.action != "up" or not 0 < args.proxy < 65536):
        raise UsageError("--proxy goes with tailscale up, and takes a port 1-65535.")
    if args.action == "up":
        api_key = _read_key(args.api_key_file, "TS_API_KEY_FILE", "tskey-api-")
        if api_key:
            if not args.tag:
                raise UsageError("Minting a key needs at least one --tag (ephemeral nodes should be tagged).")
            key = mint_key(api_key, args.tag, f"gc_profile {hostname}")
            source = "minted"
        else:
            key = _read_key(args.authkey_file, "TS_AUTH_KEY_FILE", "tskey-auth-")
            source = "file"
        if not key:
            raise UsageError("Give --api-key-file (preferred) or --authkey-file.")
        out.info(f"Joining {hostname} to the tailnet (userspace networking, key: {source})...")
        import base64
        import secrets

        release = pin()
        installed = parse_result(_exec_capture(profile, name, guest_install_code(release), 600,
                                               history=False).stdout or "") or {"ok": False}
        if not installed.get("ok") and installed.get("reason") == "pin_unavailable":
            # The runtime cannot reach the release host: fetch it here and push it over.
            out.info("The runtime cannot download tailscale; sending it from this machine...")
            from .runtimes import upload_bytes

            staged_tarball = f"tmp/gc_ts_{secrets.token_hex(8)}.tgz"
            upload_bytes(profile, name, staged_tarball, host_tarball(release, installed.get("arch") or "amd64"))
            installed = parse_result(_exec_capture(profile, name, guest_install_code(release, "/" + staged_tarball),
                                                   600, history=False).stdout or "") or {"ok": False}
        if not installed.get("ok"):
            del key
            raise GcError(installed.get("reason") or "tailscale_install_failed",
                          f"tailscale could not be installed on '{name}'.", details=installed)
        staged = f"tmp/gc_ts_{secrets.token_hex(8)}.key"
        client = _contents(profile, name)
        try:
            client._request("PUT", staged, json_data={
                "name": staged.rsplit("/", 1)[-1], "path": staged, "type": "file", "format": "base64",
                "content": base64.b64encode(key.encode()).decode("ascii")})
        except Exception as error:  # requests errors quote the proxy URL; GcError redacts it
            raise GcError("upload_failed", f"Could not stage the key on '{name}': {error}") from None
        finally:
            del key
        try:
            result = _exec_capture(profile, name, guest_up_code("/" + staged, hostname, not args.no_ssh, args.proxy),
                                   600, history=False)
        finally:
            # The guest deletes the key as soon as it reads it; if the exec never
            # got that far, the key must not stay on the runtime's disk.
            with contextlib.suppress(Exception):
                client._request("DELETE", staged)
        data = parse_result(result.stdout or "") or {"ok": False}
        data["version"] = installed.get("version")
        if data.get("ok") and data.get("proxy") != args.proxy:
            # tailscaled was already running (an earlier join): it keeps the proxy it was started with.
            out.warn(f"tailscaled on '{name}' was already running "
                     + (f"with its proxy on localhost:{data['proxy']}" if data.get("proxy") else "without a proxy")
                     + f"; to change that: gc_profile -p {profile.name} tailscale down {name}, then up again.")
        if data.get("ok"):
            ledger.record("tailscale.join", profile=profile.name, name=name, endpoint=endpoint,
                          key=f"ts/{endpoint}", hostname=hostname, ips=data.get("ips"), keySource=source,
                          version=installed.get("version"))
        else:
            data["tail"] = (result.stdout or "")[-600:]
        failure = "tailscale_join_failed"
    elif args.action == "down":
        result = _exec_capture(profile, name, GUEST_DOWN, 120, history=False)
        data = parse_result(result.stdout or "") or {"ok": False}
        if data.get("ok"):
            ledger.record("tailscale.leave", profile=profile.name, name=name, endpoint=endpoint, key=f"ts/{endpoint}",
                          hostname=hostname, ok=True)
        failure = "tailscale_leave_failed"
    else:
        result = _exec_capture(profile, name, GUEST_STATUS, 120, history=False)
        data = parse_result(result.stdout or "") or {"ok": False}
        failure = "tailscale_not_running"
    # The guest's own "ok" is this step's outcome; the envelope's "ok" is the command's.
    done = bool(data.pop("ok", False))
    step = {"up": "joined", "down": "left", "status": "running"}[args.action]
    error = None
    if not done:
        reason = data.get("reason") or failure
        error = {"reason": reason, "message": f"tailscale {args.action} on '{name}' failed ({reason}).",
                 "details": {k: v for k, v in data.items() if k in ("tail", "stderr")}}
    out.result({"profile": profile.name, "name": name, "hostname": hostname, step: done, **data},
               lambda d: print(kv([(k, json.dumps(v) if isinstance(v, (list, dict)) else v) for k, v in d.items()])),
               error=error)


def register():
    from .cli import HANDLERS

    HANDLERS["tailscale"] = cmd_tailscale


register()
