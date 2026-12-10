"""Tailscale on a runtime: the fallback transport when Colab's own SSH is not available.

The runtime has no TUN device, so tailscaled runs with userspace networking
and in-memory state; Tailscale SSH answers on the tailnet without an sshd.
`--tun` tries a TUN device first (mknod /dev/net/tun when missing) and falls
back to userspace, recording why: unverified on Colab, whose runtime has
CAP_SYS_ADMIN and CAP_MKNOD but not CAP_NET_ADMIN (measured), so expect the
fallback there.
The binary is a pinned, SHA-256-verified release tarball.

Keys: prefer minting a fresh key per runtime through the Tailscale API
(`--api-key-file` with an API access token, `tskey-api-...`, or an OAuth
client secret, `tskey-client-...`, which is first exchanged for an access
token; either needs the `auth_keys` scope): single-use, ephemeral,
pre-authorized and tagged (`--tag`, required, also advertised by `tailscale
up`), so the node vanishes when the runtime does and a reusable credential
never leaves this machine. `--authkey-file` sends an existing key instead.
The key travels as a file through the Jupyter contents API, is moved to /run
with mode 600 and deleted right after `tailscale up`: it never appears in
kernel code, the kernel's history, a log, or this tool's output, and neither
do the secret and the access token used to mint it.

Userspace networking: tailnet peers reach the runtime (Tailscale SSH, its
listening ports), but the runtime's own outbound connections to tailnet
addresses need `--proxy` and a client that uses that SOCKS5/HTTP proxy.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from pathlib import Path

from .config import Config
from .errors import EXIT_FAILED, GcError, UsageError
from .output import Output, kv

VERSION = "1.106.4"
SHA256 = {
    "amd64": "b2ed0c7b6109669d690ceef57e9112a0fc24f45c5cafacdc2ae999a91d1050f1",  # PINNED_SHA256
    "arm64": "60f9338104b1fef6cb1a9bfc2343ada46af245f31ec725851df267b8fa4d987d",  # PINNED_SHA256
}
TAILNET_API = "https://api.tailscale.com/api/v2/tailnet/-/keys"
OAUTH_TOKEN_URL = "https://api.tailscale.com/api/v2/oauth/token"
TAG_RE = re.compile(r"tag:[A-Za-z0-9][A-Za-z0-9-]*\Z")
# A failed leave is tried once more after this many seconds (V11).
LEAVE_RETRY_SECONDS = 3.0
# The output a failed interactive `tailscale down` raises with (its leave attempt, which is recorded, keeps 300 chars).
LEAVE_ERROR_TAIL = 4096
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


# Guest code defining networking(): how the running tailscaled reaches the tailnet ("tun" or "userspace"), or None.
GUEST_NETWORKING = f"""
def networking():
    for pid in os.listdir('/proc'):
        try:
            argv = open('/proc/' + pid + '/cmdline', 'rb').read().split(b'\\0') if pid.isdigit() else []
        except OSError:
            continue
        if argv and argv[0] == {BASE + '/tailscaled'!r}.encode():
            modes = [a.split(b'=', 1)[1] for a in argv if a.startswith(b'--tun=')]
            return 'userspace' if not modes or modes[0] == b'userspace-networking' else 'tun'
    return None
"""

# Guest code defining start_tailscaled(sock, extra, tun) -> (networking, why TUN was not used).
# TUN mode needs /dev/net/tun (made with mknod when missing: the runtime has CAP_MKNOD) and CAP_NET_ADMIN to
# create and configure the interface, which the measured runtime does not have (CAP_SYS_ADMIN, no
# CAP_NET_ADMIN): there it is expected to fail, and the daemon is started with userspace networking instead,
# with the reason recorded. A daemon still running with its socket is not enough to report "tun": one that
# could not create the device may linger a moment before it exits. "tun" needs the interface itself
# (/sys/class/net/tailscale0) and a backend past NoState (`tailscale status --json`), within a few seconds.
GUEST_START_DAEMON = f"""
def tun_ready(sock, daemon):
    import json
    if daemon.poll() is not None or not os.path.exists(sock):
        return 'tailscaled exited'
    if not os.path.exists('/sys/class/net/tailscale0'):
        return 'no tailscale0 interface'
    try:
        r = subprocess.run([{BASE + '/tailscale'!r}, '--socket', sock, 'status', '--json'], capture_output=True,
                           text=True, timeout=10)
        state = (json.loads(r.stdout) if r.stdout else dict()).get('BackendState')
    except Exception as error:
        return 'status failed: ' + type(error).__name__
    if not state or state == 'NoState':
        return 'backend state ' + str(state or 'unknown')
    return None


def start_tailscaled(sock, extra, tun):
    binary = {BASE + '/tailscaled'!r}
    logpath = '/var/log/gc_tailscaled.log'
    os.makedirs(os.path.dirname(sock), exist_ok=True)
    why = None
    if tun:
        try:
            if not os.path.exists('/dev/net/tun'):
                os.makedirs('/dev/net', exist_ok=True)
                os.mknod('/dev/net/tun', 0o20666, os.makedev(10, 200))
        except OSError as error:
            why = 'mknod /dev/net/tun failed: ' + (error.strerror or type(error).__name__)
        if why is None:
            start = os.path.getsize(logpath) if os.path.exists(logpath) else 0
            daemon = subprocess.Popen([binary, '--socket', sock, '--tun=tailscale0'] + extra,
                                      stdout=open(logpath, 'ab'), stderr=subprocess.STDOUT, start_new_session=True)
            for _ in range(50):
                if os.path.exists(sock) or daemon.poll() is not None:
                    break
                time.sleep(0.2)
            time.sleep(1)
            problem = 'tailscaled exited'
            for _ in range(10):
                problem = tun_ready(sock, daemon)
                if problem is None:
                    return 'tun', None
                if daemon.poll() is not None:
                    break
                time.sleep(0.5)
            alive = daemon.poll() is None
            if alive:
                daemon.kill()
                daemon.wait()
            try:
                with open(logpath, 'rb') as log:
                    log.seek(start)
                    said = log.read().decode('utf-8', 'replace').strip().splitlines()
            except OSError:
                said = []
            why = ('tailscaled --tun=tailscale0 did not start ('
                   + (problem + ', stopped' if alive else 'exit ' + str(daemon.returncode)) + ')'
                   + (': ' + said[-1][-300:] if said else ''))
            if os.path.exists(sock):
                try:
                    os.unlink(sock)
                except OSError:
                    pass
    subprocess.Popen(['setsid', binary, '--socket', sock, '--tun=userspace-networking'] + extra,
                     stdout=open(logpath, 'ab'), stderr=subprocess.STDOUT, start_new_session=True)
    for _ in range(50):
        if os.path.exists(sock):
            break
        time.sleep(0.2)
    return 'userspace', why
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
    p.add_argument("--api-key-file",
                   help="file holding a tskey-api-... access token or a tskey-client-... OAuth client secret, to mint "
                        "an ephemeral key (or env TS_API_KEY_FILE)")
    p.add_argument("--tag", action="append", default=[],
                   help="ACL tag (repeatable), e.g. tag:colab: given to a minted key (required then) and advertised "
                        "by tailscale up (--advertise-tags)")
    p.add_argument("--hostname", help="tailnet hostname (default gc-PROFILE-NAME)")
    p.add_argument("--no-ssh", action="store_true", help="do not enable Tailscale SSH")
    p.add_argument("--tun", action="store_true",
                   help="try a TUN device first (makes /dev/net/tun with mknod if missing), falling back to "
                        "userspace networking and saying why. Measured on Colab: TUN is refused (no CAP_NET_ADMIN) "
                        "and the fallback works")
    p.add_argument("--release-on-failure", action="store_true",
                   help="up: if the join fails, release the runtime (verified gone) instead of leaving it billing; "
                        "the answer says so either way (details.assigned, details.released)")
    p.add_argument("--proxy", type=int, nargs="?", const=PROXY_PORT, metavar="PORT",
                   help=f"also run tailscaled's SOCKS5 and HTTP proxy on localhost:PORT (default {PROXY_PORT}); off "
                        "by default: any process on the runtime, and a nested guest that reaches its loopback, "
                        "could use the tailnet as this node through it")


def _read_key(path: str | None, env: str, prefixes: tuple[str, ...]) -> str | None:
    path = path or os.environ.get(env)
    if not path:
        return None
    try:
        value = Path(path).expanduser().read_text(encoding="utf-8").strip()
    except OSError as error:
        raise GcError("tailscale_key_unreadable", f"Cannot read {path}: {error}") from None
    if not value.startswith(prefixes):
        wanted = " or ".join(prefix + "..." for prefix in prefixes)
        raise GcError("tailscale_key_invalid", f"{path} does not hold a {wanted} key.")
    return value


def _tags(words: list[str] | None) -> list[str]:
    tags = list(dict.fromkeys(t.strip() for word in words or [] for t in word.split(",") if t.strip()))
    bad = [t for t in tags if not TAG_RE.match(t)]
    if bad:
        raise UsageError(f"--tag {bad[0]!r} is not an ACL tag (tag:NAME: letters, digits, -).")
    return tags


def oauth_access_token(client_secret: str) -> str:
    """Exchange an OAuth client secret (tskey-client-...) for a short-lived API access token.

    client_credentials at OAUTH_TOKEN_URL, with the client id embedded in
    the secret (tskey-client-<id>-...). Neither value is ever logged or
    returned in an error.
    """
    import requests

    client_id = client_secret[len("tskey-client-"):].split("-", 1)[0] or "gc_profile"
    try:
        response = requests.post(OAUTH_TOKEN_URL, data={"client_id": client_id, "client_secret": client_secret,
                                                        "grant_type": "client_credentials"}, timeout=(10, 30))
    except requests.RequestException as error:
        raise GcError("network", f"Tailscale API unreachable: {error}") from None
    token = None
    if response.status_code == 200:
        try:
            token = (response.json() or {}).get("access_token")
        except ValueError:
            token = None
    if not token:
        raise GcError("tailscale_oauth_failed",
                      f"Tailscale refused the OAuth client secret (HTTP {response.status_code}).",
                      details={"body": response.text[:300]},
                      hint="Check the secret, and that its OAuth client has the auth_keys scope.")
    return token


def mint_key(credential: str, tags: list[str], description: str, *, bearer: bool = False) -> str:
    """A single-use, ephemeral, pre-authorized key with `tags`, minted with an API access token
    (`bearer`: an OAuth access token)."""
    import requests

    body = {"capabilities": {"devices": {"create": {"reusable": False, "ephemeral": True, "preauthorized": True,
                                                     "tags": tags}}},
            "expirySeconds": 900, "description": description[:50]}
    auth = {"headers": {"Authorization": f"Bearer {credential}"}} if bearer else {"auth": (credential, "")}
    try:
        response = requests.post(TAILNET_API, json=body, timeout=(10, 30), **auth)
    except requests.RequestException as error:
        raise GcError("network", f"Tailscale API unreachable: {error}") from None
    key = None
    if response.status_code == 200:
        try:
            key = (response.json() or {}).get("key")
        except ValueError:
            key = None
    if not key:
        raise GcError("tailscale_mint_failed", f"Tailscale API returned HTTP {response.status_code}.",
                      details={"body": response.text[:300]},
                      hint="The API key or OAuth client needs the auth_keys scope, and every --tag must be owned "
                           "by it.")
    return key


def mint(secret: str, tags: list[str], description: str) -> tuple[str, str]:
    """(key, minter): an ephemeral key minted with an API access token or an OAuth client secret."""
    if secret.startswith("tskey-client-"):
        token = oauth_access_token(secret)
        try:
            return mint_key(token, tags, description, bearer=True), "oauth"
        finally:
            del token
    return mint_key(secret, tags, description), "api"


def pin() -> dict:
    """The tailscale release to install: pinned here, overridable without a code change.

    GC_PROFILE_TAILSCALE_VERSION with GC_PROFILE_TAILSCALE_SHA256_AMD64 / _ARM64
    move the pin; GC_PROFILE_TAILSCALE_BASE_URL points at a mirror laid out like
    pkgs.tailscale.com/stable. GC_PROFILE_TAILSCALE_URL_AMD64 / _ARM64 name one tarball
    each, laid out any way (a static-pkgs release: `tailscale-ws-VERSION-linux-amd64.tar.gz`);
    a URL without its SHA-256 is refused, as a moved version is. The tarball's members
    ending in /tailscale and /tailscaled are what is installed.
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
    urls = {}
    for arch in ("amd64", "arm64"):
        url = os.environ.get(f"GC_PROFILE_TAILSCALE_URL_{arch.upper()}")
        if url:
            urls[arch] = url
            if not os.environ.get(f"GC_PROFILE_TAILSCALE_SHA256_{arch.upper()}"):
                sha.pop(arch, None)
    return {"version": version, "sha256": sha, "base": base, "urls": urls}


def tarball_url(release: dict, arch: str) -> str:
    return (release.get("urls") or {}).get(arch) or f"{release['base']}/tailscale_{release['version']}_{arch}.tgz"


def guest_install_code(release: dict, local_tarball: str | None = None) -> str:
    """Kernel code that installs tailscale from the pin (or a tarball already pushed to the guest)."""
    return f"""
import hashlib, json, os, platform, tarfile, urllib.request
release = {json.dumps(release)}
local = {local_tarball!r}
base = {BASE!r}
def result(**fields):
    print('GCP_RESULT ' + json.dumps(fields))
arch = dict(x86_64='amd64', aarch64='arm64').get(platform.machine())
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
            url = (release.get('urls') or dict()).get(arch) or (release['base'] + '/tailscale_' + release['version'] + '_' + arch + '.tgz')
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
            safe = dict(filter='data') if hasattr(tarfile, 'data_filter') else dict()
            with tarfile.open(path) as tar:
                for member in tar.getmembers():
                    if member.name.endswith(('/tailscale', '/tailscaled')):
                        member.name = os.path.basename(member.name)
                        tar.extract(member, base, **safe)
            os.unlink(path)
            open(marker, 'w').write(release['version'])
            result(ok=True, installed='now', version=release['version'], arch=arch, source='host' if local else 'guest')
"""


def guest_up_code(staged_key: str, hostname: str, ssh: bool, proxy: int | None = None,
                  tags: list[str] | None = None, tun: bool = False) -> str:
    """Kernel code that starts tailscaled (userspace, or with `tun` a TUN device first) and joins with the
    staged key file.

    The daemon listens on tailscale(1)'s default socket, the binary is linked
    into /usr/local/bin (unless something is there already) and the legacy
    socket path links to the default one: a plain `tailscale ...` on the
    runtime works, and so does a script written for the old path. Its SOCKS5
    and HTTP proxy run only with `proxy` (a port on localhost). A daemon that
    already runs is kept as it is; the result reports its actual proxy port
    and the socket it listens on (the join records it, and the leave uses it).
    `tags` are advertised (`--advertise-tags`). `tun`: try a TUN device first (see GUEST_START_DAEMON);
    the result's `networking` says what the daemon uses, and `tunFallback` why TUN was not used.
    """
    flags = ["--hostname", hostname, "--accept-dns=false", "--accept-routes=false", "--timeout=120s"]
    if ssh:
        flags.append("--ssh")
    if tags:
        flags.append("--advertise-tags=" + ",".join(tags))
    daemon = ["--state=mem:"]
    if proxy:
        daemon += [f"--socks5-server=localhost:{proxy}", f"--outbound-http-proxy-listen=localhost:{proxy}"]
    return f"""
import json, os, subprocess, time
base = {BASE!r}
binary = os.path.join(base, 'tailscale')
{guest_socket()}
{GUEST_PROXY_PORT}
{GUEST_NETWORKING}
{GUEST_START_DAEMON}
fallback = None
if not os.path.exists(sock):
    _mode, fallback = start_tailscaled(sock, {daemon!r}, {bool(tun)!r})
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
info = json.loads(s.stdout) if s.returncode == 0 else dict()
me = info.get('Self') or dict()
print('GCP_RESULT ' + json.dumps({{'ok': r.returncode == 0, 'ips': me.get('TailscaleIPs'), 'dns': me.get('DNSName'),
                                   'hostname': me.get('HostName'), 'socket': sock, 'proxy': proxy_port(),
                                   'networking': networking(), 'tunFallback': fallback}}))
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


def guest_down_code(socket: str | None = None) -> str:
    """Kernel code that logs the node out of the tailnet, then stops tailscaled.

    `socket`: the one the join recorded (None, a join by an older version:
    guessed as before). The result names the socket and whether it exists,
    how many tailscaled processes run, the logout's exit code and output
    tails, and, when it did not log out, a `reason`: tailscaled_gone (no
    daemon at all), socket_missing (a daemon, but not on that socket),
    logout_failed or logout_timeout.
    """
    pick = f"sock = {socket!r}" if socket else guest_socket()
    return f"""
import json, os, subprocess
{pick}
def daemons():
    found = []
    for pid in os.listdir('/proc'):
        try:
            argv = open('/proc/' + pid + '/cmdline', 'rb').read().split(b'\\0') if pid.isdigit() else []
        except OSError:
            continue
        if argv and argv[0] == {BASE + '/tailscaled'!r}.encode():
            found.append(int(pid))
    return found
result = dict(socket=sock, socketExists=os.path.exists(sock), daemons=len(daemons()))
if not result['daemons']:
    result.update(ok=False, reason='tailscaled_gone')
elif not result['socketExists']:
    result.update(ok=False, reason='socket_missing')
else:
    try:
        r = subprocess.run([{BASE + '/tailscale'!r}, '--socket', sock, 'logout'], capture_output=True, text=True,
                           timeout=60)
        result.update(ok=r.returncode == 0, exit=r.returncode, stdout=r.stdout[-300:], stderr=r.stderr[-300:])
        if r.returncode != 0:
            result.update(reason='logout_failed')
    except subprocess.TimeoutExpired:
        result.update(ok=False, reason='logout_timeout')
subprocess.run(['pkill', '-f', {BASE + '/tailscaled'!r}])
print('GCP_RESULT ' + json.dumps(result))
"""


GUEST_DOWN = guest_down_code()

GUEST_STATUS = f"""
import json, os, subprocess
{guest_socket()}
{GUEST_PROXY_PORT}
{GUEST_NETWORKING}
r = subprocess.run([{BASE + '/tailscale'!r}, '--socket', sock, 'status', '--json'], capture_output=True, text=True)
info = json.loads(r.stdout) if r.returncode == 0 else dict()
me = info.get('Self') or dict()
print('GCP_RESULT ' + json.dumps({{'ok': r.returncode == 0, 'backend': info.get('BackendState'),
                                  'ips': me.get('TailscaleIPs'), 'dns': me.get('DNSName'), 'socket': sock,
                                  'proxy': proxy_port(), 'networking': networking()}}))
"""


def _join_record(endpoint: str) -> dict | None:
    """The runtime's tailscale.join, if the ledger has it as still joined."""
    from . import ledger

    for item in ledger.open_items():
        if item.get("event") == "tailscale.join" and item.get("endpoint") == endpoint:
            return item
    return None


def close_gone_join(profile, name: str | None, endpoint: str, *, reason: str = "runtime_gone",
                    defer_unminted: bool = False) -> str | None:
    """A runtime ended without a leave (reclaimed, forgotten, or released with no leave run): close its open
    tailscale.join (tailscale.leave, ok false). A minted ephemeral key's: `reason` (runtime_gone, or
    runtime_released from release_tracked), as the tailnet drops such a node by itself. Any other key's (an
    --authkey-file one, which may not be ephemeral): reason runtime_ended_node_unverified, since nothing can reach
    the node any more; returns what to add to the caller's warning then (the only time it is said), else None.
    `defer_unminted` (a caller whose output nobody reads: the keep-alive, a `colab --` pass-through) leaves the
    latter open, for the next ps (or a down of that same runtime) to close and warn about
    (runtimes.close_ended_joins)."""
    from . import ledger

    joined = _join_record(endpoint)
    if joined is None:
        return None
    hostname = joined.get("hostname")
    minted = joined.get("keySource") == "minted"
    if not minted and defer_unminted:
        return None
    ledger.record("tailscale.leave", profile=profile.name, name=name, endpoint=endpoint, key=f"ts/{endpoint}",
                  hostname=hostname, ok=False, reason=reason if minted else "runtime_ended_node_unverified",
                  note="ephemeral node; the tailnet drops it" if minted
                  else "key not minted by gc_profile: the node may stay in the tailnet")
    if minted:
        return None
    return (f"Its tailnet node {hostname} was joined with a key gc_profile did not mint (--authkey-file): if that "
            "key was not ephemeral, remove the node in the Tailscale admin console (said once: the join is closed "
            "in the ledger).")


def joined_hostname(endpoint: str) -> str | None:
    """The hostname a runtime joined with, if the ledger has it as still joined."""
    joined = _join_record(endpoint)
    return joined.get("hostname") if joined else None


def _leave_message(reason: str | None) -> str:
    return {
        "tailscaled_gone": "tailscaled is not running on the runtime (killed, or the runtime restarted), so the node "
                           "could not log out",
        "socket_missing": "tailscaled runs, but not on the socket the join used",
        "logout_failed": "tailscale logout failed",
        "logout_timeout": "tailscale logout did not finish in 60 s",
    }.get(reason or "", f"the leave failed ({reason})")


def leave(profile, name: str | None, endpoint: str, *, retry: bool = True,
          direct: tuple[str, str] | None = None, errors: list | None = None) -> dict:
    """Run the leave on the runtime, once more after a failure (interrupting a busy kernel first).

    Returns {"left": bool, "attempts": [...]} with each attempt's cause: the
    GcError's reason and message, or the guest's result (socket, daemons,
    exit code, output tails). Everything is redacted on its way out.

    `direct`: (url, token) from Colab's listing, for a runtime with no local
    session (`down --all` found it through the ledger): the leave runs through
    that proxy instead (kernel.execute_direct), and a busy kernel is not
    interrupted (that needs the session's kernel id).

    `errors`: each GcError an attempt caught is appended to it, as raised (the last one is the last attempt's
    cause, _attempt_cause): `tailscale down` raises it with more of its output than an attempt keeps.
    """
    import time

    from . import kernel
    from .errors import redact
    from .measure import parse_result
    from .runtimes import _exec_capture

    joined = _join_record(endpoint) or {}
    code = guest_down_code(joined.get("socket"))
    attempts = []
    for attempt in range(2 if retry else 1):
        entry: dict = {}
        try:
            if direct is not None:
                result = kernel.execute_direct(direct[0], direct[1], code, timeout=120)
            else:
                result = _exec_capture(profile, name, code, 120, history=False)
            guest = parse_result(result.stdout or "")
            entry["exit"] = result.exit_code
            if guest is None:
                entry.update(reason="no_result", tail=redact(((result.stdout or "") + (result.stderr or ""))[-600:]))
            else:
                entry["guest"] = redact(guest)
                if guest.get("ok"):
                    attempts.append(entry)
                    return {"left": True, "attempts": attempts}
                entry["reason"] = guest.get("reason") or "logout_failed"
        except GcError as error:
            _attempt_error(entry, error)
            if errors is not None:
                errors.append(error)
            if error.reason == "kernel_busy" and attempt == 0 and retry and direct is None:
                try:
                    entry["interrupted"] = kernel.interrupt(profile, name)
                except GcError as gone:  # the interrupt found the runtime gone: its join is closed now
                    # The attempt's own cause (kernel_busy) stays its `error`; the interrupt's is beside it.
                    entry.update(interrupted=False, reason=gone.reason, interruptError=_error_dict(gone))
                    if errors is not None:
                        errors.append(gone)
        attempts.append(entry)
        if entry["reason"] in ("tailscaled_gone", "socket_missing", "session_not_found", "runtime_gone",
                               "interrupted"):
            break  # another try would find the same (or the user stopped it: Ctrl-C)
        if attempt == 0 and retry:
            time.sleep(LEAVE_RETRY_SECONDS)
    return {"left": False, "attempts": attempts}


def _attempt_error(entry: dict, error: GcError) -> None:
    """A leave attempt's GcError (see _error_dict), and its reason."""
    entry.update(reason=error.reason, error=_error_dict(error))


def _error_dict(error: GcError, keep: int = 300) -> dict:
    """A GcError as a leave attempt keeps it: reason, message, hint, its exit code when not 1 (`exitCode`: 130
    for a Ctrl-C) and its details (redacted already: `interrupted`, the one-time tailnetWarning a runtime_gone
    carries, as kernel._forget_gone closed the join already and nothing says it again, and of the partial
    output only its `tail`, the last `keep` (300) characters of stdout and of stderr: the ledger and down's JSON
    keep each attempt, and the partial output may be 256 KiB of each)."""
    details = {k: v for k, v in error.details.items() if k not in ("stdout", "stderr")}
    tail = {k: error.details[k][-keep:] for k in ("stdout", "stderr") if isinstance(error.details.get(k), str)
            and error.details[k]}
    if tail:
        details["tail"] = tail
    return {"reason": error.reason, "message": error.message, **({"hint": error.hint} if error.hint else {}),
            **({"exitCode": error.exit_code} if error.exit_code != EXIT_FAILED else {}),
            **({"details": details} if details else {})}


def _attempt_cause(entry: dict) -> dict | None:
    """What ended a leave attempt: the interrupt's error when it found the runtime gone, else the attempt's."""
    return entry.get("interruptError") or entry.get("error")


def attempts_warning(left: dict) -> str | None:
    """The tailnetWarning one of a leave's attempts (from leave()) found, if any."""
    return next((cause["details"]["tailnetWarning"] for cause in map(_attempt_cause, left.get("attempts", []))
                 if (cause or {}).get("details", {}).get("tailnetWarning")), None)


def settle_leave(profile, name: str | None, endpoint: str, joined: dict, left: dict, *, when: str,
                 via: str | None = None) -> dict:
    """What a leave (`left`, from leave()) means for the join, and its one ledger record.

    Returns {"reason", "message", "note"} (reason and message None when it left). The ledger closes the join
    only when the node really left, or when its key was a minted ephemeral one (the tailnet drops such a node
    some time after it goes offline, and the leave stops tailscaled either way). `tailscale down` and `down`
    write the same record (`when` says which: "tailscale down" or "before release"):

      hostname, ok, note, attempts (each attempt's cause: error or guest result), socket and daemons (from the
      last attempt's guest result, the join's socket when there is none), reason (only when it did not log out:
      tailscaled_gone, socket_missing, logout_failed, logout_timeout, no_result, or an error's reason), via
      ("listing": through the listing's proxy, no local session).
    """
    from . import ledger

    ok = left["left"]
    last = left["attempts"][-1] if left["attempts"] else {}
    guest = last.get("guest") or {}
    reason = message = None
    if not ok:
        reason = last.get("reason")
        message = _leave_message(reason)
        if _attempt_cause(last):
            message += f": {_attempt_cause(last)['message']}"
    minted = joined.get("keySource") == "minted"
    if ok:
        note = f"left ({when})"
    elif minted:
        note = (f"not logged out ({reason}); its key was a minted ephemeral one, so the tailnet removes the node "
                "some time after it goes offline (remove it in the admin console to drop it now)")
    elif attempts_warning(left):
        note = f"not logged out ({reason}); the runtime is gone, and its join was closed then (tailnetWarning)"
    else:
        note = (f"not logged out ({reason}); if its key was not ephemeral, remove the node in the Tailscale admin "
                "console (" + ("it stays open in gc_profile ledger --open" if when == "tailscale down"
                               else "its join closes once the runtime is verified gone") + ")")
    if ok or minted:
        ledger.record("tailscale.leave", profile=profile.name, name=name, endpoint=endpoint, key=f"ts/{endpoint}",
                      hostname=joined.get("hostname"), ok=ok, note=note, reason=reason,
                      socket=guest.get("socket") or joined.get("socket"), daemons=guest.get("daemons"),
                      attempts=left["attempts"], via=via)
    return {"reason": reason, "message": message, "note": note}


def leave_before_release(profile, name: str | None, endpoint: str, out: Output, *, supervisor: dict | None = None,
                         direct: tuple[str, str] | None = None) -> dict | None:
    """Log a runtime out of the tailnet before it is released, so its node goes
    away now instead of lingering offline. Best effort; None if it never joined.

    `supervisor`: what stopping NAME's keep-alive answered; `down` stops it,
    and waits for its process to exit, before this runs anything on the kernel.
    The answer (also in `down`'s JSON, as `tailscale`) says whether the node
    left and, if not, why: each attempt's error or guest result.

    The ledger closes the join only when the node really left, or when its
    key was a minted ephemeral one (the tailnet drops such a node some time
    after it goes offline); the record carries the cause. A node joined with
    an --authkey-file key may not be ephemeral: the warning says so, and its
    join stays open until the release verifies the runtime gone
    (release_tracked: close_gone_join). A leave that finds the runtime gone
    (its exec, or the busy kernel's interrupt) closed the join then: the
    answer carries that one-time `tailnetWarning`, which `down` puts on its row.

    `direct`: the listing's (url, token) for a runtime without a local session (see leave()).
    """
    joined = _join_record(endpoint)
    if joined is None:
        return None
    hostname = joined.get("hostname")
    out.info(f"Leaving the tailnet as {hostname}...")
    answer = {"hostname": hostname, "socket": joined.get("socket")}
    if supervisor is not None and supervisor.get("exited") is False:
        answer["keepaliveStillRunning"] = True  # could not be confirmed gone: the leave runs anyway
    if direct is not None:
        answer["via"] = "listing"  # no local session: through the listing's proxy URL and token
    answer.update(leave(profile, name, endpoint, direct=direct))
    if attempts_warning(answer):  # the leave found the runtime gone, which closed the join: said once, here
        answer["tailnetWarning"] = attempts_warning(answer)
    settled = settle_leave(profile, name, endpoint, joined, answer, when="before release",
                           via="listing" if direct is not None else None)
    answer["note"] = settled["note"]
    if not answer["left"]:
        answer.update(reason=settled["reason"], message=settled["message"])
        out.warn(f"{hostname}: {answer['message']}; {answer['note']}.")
    return answer


def _join(args, out: Output, profile, name: str, endpoint: str, hostname: str, tags: list[str]):
    """tailscale up's work; returns (the guest's answer, the failure reason when it is not ok)."""
    from . import ledger
    from .measure import parse_result
    from .runtimes import _contents, _exec_capture

    key = source = minter = None
    secret = _read_key(args.api_key_file, "TS_API_KEY_FILE", ("tskey-api-", "tskey-client-"))
    if secret is None:
        found = _read_key(args.authkey_file, "TS_AUTH_KEY_FILE", ("tskey-auth-", "tskey-client-"))
        if found is not None and found.startswith("tskey-client-"):
            secret = found  # an OAuth client secret: mint with it, never send it to the runtime
        elif found is not None:
            key, source = found, "file"
        del found
    if secret is not None:
        if not tags:
            raise UsageError("Minting a key needs at least one --tag (ephemeral nodes should be tagged; a key "
                             "minted through an OAuth client must be).")
        key, minter = mint(secret, tags, f"gc_profile {hostname}")
        source = "minted"
        del secret
    if not key:
        raise UsageError("Give --api-key-file (preferred: an API access token or an OAuth client secret) or "
                         "--authkey-file, or set TS_API_KEY_FILE / TS_AUTH_KEY_FILE.",
                         hint="Make an API access token or an OAuth client (scope auth_keys) in the Tailscale admin "
                              "console; the tag you pass with --tag needs a tagOwners entry, an access rule and an "
                              "ssh rule in the tailnet policy (README: tailnet policy for fleet workers).")
    mode = "TUN, else userspace" if args.tun else "userspace"
    out.info(f"Joining {hostname} to the tailnet ({mode} networking, key: {source})...")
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
        result = _exec_capture(profile, name, guest_up_code("/" + staged, hostname, not args.no_ssh, args.proxy,
                                                            tags, tun=args.tun), 600, history=False)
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
    if args.tun and data.get("tunFallback"):
        out.warn(f"TUN mode did not work on '{name}' ({data['tunFallback']}); tailscaled runs with userspace "
                 "networking instead (outbound tailnet connections need --proxy).")
    elif args.tun and data.get("ok") and data.get("networking") == "userspace":
        out.warn(f"tailscaled on '{name}' was already running with userspace networking; to try TUN: "
                 f"gc_profile -p {profile.name} tailscale down {name}, then up --tun again.")
    if data.get("ok"):
        ledger.record("tailscale.join", profile=profile.name, name=name, endpoint=endpoint,
                      key=f"ts/{endpoint}", hostname=hostname, ips=data.get("ips"), keySource=source,
                      minter=minter, tags=tags or None, socket=data.get("socket"),
                      version=installed.get("version"), networking=data.get("networking"),
                      tunRequested=True if args.tun else None, tunFallback=data.get("tunFallback"))
    else:
        data["tail"] = (result.stdout or "")[-600:]
    failure = "tailscale_join_failed"
    return data, failure


def _held(profile, name: str, endpoint: str) -> dict:
    return {"profile": profile.name, "name": name, "endpoint": endpoint, "assigned": True,
            "release": f"gc_profile -p {profile.name} down {name}"}


def _release_failed(profile, name: str, out: Output) -> dict:
    """--release-on-failure: `down NAME`, as its own command would, and what came of it."""
    from .runtimes import release_by_name

    out.info(f"Releasing '{name}' after the failed join (--release-on-failure)...")
    return release_by_name(profile, name, out)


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
    tags = _tags(args.tag)
    if tags and args.action != "up":
        raise UsageError("--tag goes with tailscale up.")
    if args.tun and args.action != "up":
        raise UsageError("--tun goes with tailscale up.")
    if getattr(args, "release_on_failure", False) and args.action != "up":
        raise UsageError("--release-on-failure goes with tailscale up.")
    if args.action == "up":
        try:
            data, failure = _join(args, out, profile, name, endpoint, hostname, tags)
        except GcError as error:
            # The runtime was assigned before this and bills until released: every failure names it, so a script
            # that lost its own record (a host file written only after the join) can still release it by name.
            error.details = {**error.details, **_held(profile, name, endpoint)}
            if args.release_on_failure:
                error.details.update(_release_failed(profile, name, out))
            raise
        if not data.get("ok"):
            # A daemon that started and could not log in (a bad key) would stay up, NeedsLogin, until a down.
            with contextlib.suppress(Exception):
                stopped = parse_result(_exec_capture(profile, name, guest_down_code(data.get("socket")), 120,
                                                     history=False).stdout or "") or {}
                data["daemonStopped"] = bool(stopped.get("ok")) or stopped.get("reason") in ("tailscaled_gone",
                                                                                              "socket_missing")
        if not data.get("ok") and args.release_on_failure:
            data["release"] = _release_failed(profile, name, out)
    elif args.action == "down":
        raised: list[GcError] = []
        left = leave(profile, name, endpoint, retry=False, errors=raised)
        last = left["attempts"][-1]
        joined = _join_record(endpoint)
        # The same record (and rule) as `down`'s leave before release, also for a leave that errs (a minted
        # key's join closes): one a runtime_gone closed already is no longer open.
        settled = settle_leave(profile, name, endpoint, joined, left, when="tailscale down") if joined else None
        cause = _attempt_cause(last)
        if cause:  # as raised: its hint, exit code (130 for a Ctrl-C), details (the one-time tailnetWarning) and
            # the last LEAVE_ERROR_TAIL characters of its output (an attempt keeps 300: it is recorded)
            cause = _error_dict(raised[-1], keep=LEAVE_ERROR_TAIL) if raised else cause
            raise GcError(cause["reason"], cause["message"], hint=cause.get("hint"),
                          exit_code=cause.get("exitCode", EXIT_FAILED), details=cause.get("details"))
        data = {"ok": left["left"], **(last.get("guest") or {}), **({"tail": last["tail"]} if "tail" in last else {})}
        if settled is not None:
            data["note"] = settled["note"]
        if not data.get("ok") and joined is None and data.get("reason") in ("tailscaled_gone", "socket_missing"):
            # Nothing was joined (the ledger has no open join) and nothing runs: nothing to leave, which is done.
            data = {"ok": True, "notJoined": True,
                    "note": "not joined: no tailscaled on the runtime and no join on record, so nothing to leave"}
        elif not data.get("ok") and data.get("reason") in ("tailscaled_gone", "socket_missing", "logout_failed",
                                                            "logout_timeout"):
            data["message"] = _leave_message(data["reason"])
        failure = "tailscale_leave_failed"
    else:
        result = _exec_capture(profile, name, GUEST_STATUS, 120, history=False)
        data = parse_result(result.stdout or "") or {"ok": False}
        failure = "tailscale_not_running"
    # The guest's own "ok" is this step's outcome; the envelope's "ok" is the command's.
    done = bool(data.pop("ok", False))
    guest_host = data.pop("hostname", None)
    if guest_host and guest_host != hostname:
        data["nodeHostName"] = guest_host  # what the node calls itself (the container's name before a login)
    if "tail" in data:
        data["tail"] = "\n".join(line for line in str(data["tail"]).splitlines() if not line.startswith("GCP_RESULT "))
    step = {"up": "joined", "down": "left", "status": "running"}[args.action]
    error = None
    if not done:
        reason = data.get("reason") or failure
        error = {"reason": reason, "message": f"tailscale {args.action} on '{name}' failed ({reason})"
                 + (f": {data['message']}." if data.get("message") else "."),
                 "details": {k: v for k, v in data.items() if k in ("tail", "stderr", "stdout", "socket", "daemons")}}
        data.pop("tail", None)  # once, in the error's details
        if args.action == "up":
            error["details"].update(_held(profile, name, endpoint))
            error["details"].update(data.get("release") or {})
            error["hint"] = (f"The runtime is still assigned and bills: retry, or release it with gc_profile -p "
                             f"{profile.name} down {name}." if not (data.get("release") or {}).get("released")
                             else "The runtime was released (--release-on-failure).")
    if data.get("notJoined"):
        done_value = False  # succeeded (nothing to leave), and nothing was left
    else:
        done_value = done
    out.result({"profile": profile.name, "name": name, "hostname": hostname, step: done_value, **data},
               lambda d: print(kv([(k, json.dumps(v) if isinstance(v, (list, dict)) else v) for k, v in d.items()])),
               error=error)


def register():
    from .cli import HANDLERS

    HANDLERS["tailscale"] = cmd_tailscale


register()
