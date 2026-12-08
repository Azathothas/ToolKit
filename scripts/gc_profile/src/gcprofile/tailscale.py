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


def add_commands(add) -> None:
    p = add("tailscale", "join (up) or leave (down) a tailnet from a runtime - fallback for SSH")
    p.add_argument("action", choices=("up", "down", "status"))
    p.add_argument("target", nargs="?", help="session name (default: the only one)")
    p.add_argument("--authkey-file", help="file holding a tskey-auth-... key (or env TS_AUTH_KEY_FILE)")
    p.add_argument("--api-key-file", help="file holding a tskey-api-... key to mint an ephemeral key (or env TS_API_KEY_FILE)")
    p.add_argument("--tag", action="append", default=[], help="ACL tag for a minted key, e.g. tag:colab")
    p.add_argument("--hostname", help="tailnet hostname (default gc-PROFILE-NAME)")
    p.add_argument("--no-ssh", action="store_true", help="do not enable Tailscale SSH")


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


def guest_up_code(staged_key: str, hostname: str, ssh: bool) -> str:
    """Kernel code that installs the pinned tailscale and joins with the staged key file."""
    flags = ["--hostname", hostname, "--accept-dns=false", "--accept-routes=false", "--timeout=120s"]
    if ssh:
        flags.append("--ssh")
    return f"""
import hashlib, os, platform, subprocess, tarfile, time, urllib.request, json
VERSION = {VERSION!r}
SHA = {json.dumps(SHA256)}
arch = {{'x86_64': 'amd64', 'aarch64': 'arm64'}}[platform.machine()]
base = '/opt/gc_profile/tailscale'
os.makedirs(base, exist_ok=True)
binary = os.path.join(base, 'tailscale')
if not os.path.exists(binary):
    url = f'https://pkgs.tailscale.com/stable/tailscale_{{VERSION}}_{{arch}}.tgz'
    data = urllib.request.urlopen(url, timeout=120).read()
    if hashlib.sha256(data).hexdigest() != SHA[arch]:
        raise SystemExit('tailscale tarball checksum mismatch')
    path = os.path.join(base, 'ts.tgz')
    open(path, 'wb').write(data)
    with tarfile.open(path) as tar:
        for member in tar.getmembers():
            if member.name.endswith(('/tailscale', '/tailscaled')):
                member.name = os.path.basename(member.name)
                tar.extract(member, base)
    os.unlink(path)
sock = '/run/gc_tailscaled.sock'
if not os.path.exists(sock):
    subprocess.Popen(['setsid', os.path.join(base, 'tailscaled'), '--tun=userspace-networking', '--state=mem:',
                      '--socket', sock, '--socks5-server=localhost:1055', '--outbound-http-proxy-listen=localhost:1055'],
                     stdout=open('/var/log/gc_tailscaled.log', 'ab'), stderr=subprocess.STDOUT, start_new_session=True)
    for _ in range(50):
        if os.path.exists(sock):
            break
        time.sleep(0.2)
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
                                   'hostname': me.get('HostName'), 'version': VERSION}}))
raise SystemExit(r.returncode)
"""


GUEST_DOWN = """
import subprocess, json
b = '/opt/gc_profile/tailscale/tailscale'
r = subprocess.run([b, '--socket', '/run/gc_tailscaled.sock', 'logout'], capture_output=True, text=True)
subprocess.run(['pkill', '-f', '/opt/gc_profile/tailscale/tailscaled'])
print('GCP_RESULT ' + json.dumps({'ok': r.returncode == 0, 'stderr': r.stderr[-300:]}))
"""

GUEST_STATUS = """
import subprocess, json
r = subprocess.run(['/opt/gc_profile/tailscale/tailscale', '--socket', '/run/gc_tailscaled.sock', 'status', '--json'],
                   capture_output=True, text=True)
info = json.loads(r.stdout) if r.returncode == 0 else {}
me = info.get('Self') or {}
print('GCP_RESULT ' + json.dumps({'ok': r.returncode == 0, 'backend': info.get('BackendState'),
                                  'ips': me.get('TailscaleIPs'), 'dns': me.get('DNSName')}))
"""


def joined_hostname(endpoint: str) -> str | None:
    """The hostname a runtime joined with, if the ledger has it as still joined."""
    from . import ledger

    for item in ledger.open_items():
        if item.get("event") == "tailscale.join" and item.get("endpoint") == endpoint:
            return item.get("hostname")
    return None


def leave_before_release(profile, name: str, endpoint: str, out: Output) -> bool | None:
    """Log a runtime out of the tailnet before it is released, so its node goes
    away now instead of lingering offline. Best effort; None if it never joined."""
    from . import ledger
    from .measure import parse_result
    from .runtimes import _exec_capture

    hostname = joined_hostname(endpoint)
    if hostname is None:
        return None
    out.info(f"Leaving the tailnet as {hostname}...")
    try:
        result = _exec_capture(profile, name, GUEST_DOWN, 120, history=False)
        ok = bool((parse_result(result.stdout or "") or {}).get("ok"))
    except GcError:
        ok = False
    ledger.record("tailscale.leave", profile=profile.name, name=name, endpoint=endpoint, key=f"ts/{endpoint}",
                  hostname=hostname, ok=ok, note="left before release")
    return ok


def cmd_tailscale(args, out: Output):
    from . import ledger
    from .measure import parse_result
    from .runtimes import _contents, _exec_capture, _named

    profile = Config.load().resolve(getattr(args, "profile", None))
    name, _state, endpoint = _named(profile, args.target)
    hostname = args.hostname or (joined_hostname(endpoint) if args.action != "up" else None) \
        or re.sub(r"[^a-z0-9-]", "-", f"gc-{profile.name}-{name}".lower())[:63]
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

        staged = f"tmp/gc_ts_{secrets.token_hex(8)}.key"
        _contents(profile, name)._request("PUT", staged, json_data={
            "name": staged.rsplit("/", 1)[-1], "path": staged, "type": "file", "format": "base64",
            "content": base64.b64encode(key.encode()).decode("ascii")})
        del key
        result = _exec_capture(profile, name, guest_up_code("/" + staged, hostname, not args.no_ssh), 600,
                               history=False)
        data = parse_result(result.stdout or "") or {"ok": False}
        if data.get("ok"):
            ledger.record("tailscale.join", profile=profile.name, name=name, endpoint=endpoint,
                          key=f"ts/{endpoint}", hostname=hostname, ips=data.get("ips"), keySource=source)
        else:
            data["tail"] = (result.stdout or "")[-600:]
    elif args.action == "down":
        result = _exec_capture(profile, name, GUEST_DOWN, 120, history=False)
        data = parse_result(result.stdout or "") or {"ok": False}
        ledger.record("tailscale.leave", profile=profile.name, name=name, endpoint=endpoint, key=f"ts/{endpoint}",
                      hostname=hostname, ok=data.get("ok"))
    else:
        result = _exec_capture(profile, name, GUEST_STATUS, 120, history=False)
        data = parse_result(result.stdout or "") or {"ok": False}
    out.result({"profile": profile.name, "name": name, "hostname": hostname, **data},
               lambda d: print(kv([(k, json.dumps(v) if isinstance(v, (list, dict)) else v) for k, v in d.items()])))
    return 0 if data.get("ok") else 1


def register():
    from .cli import HANDLERS

    HANDLERS["tailscale"] = cmd_tailscale


register()
