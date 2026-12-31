# SPDX-License-Identifier: 0BSD
"""Print a loopback-only SSH reverse-forward plan for a separate remote Codex home."""

import base64
import hashlib
import inspect
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import tomli_w

from .windows_console import BACKGROUND
from .profile_locks import FileLock
from .agent_spec import DEFAULT_MODEL, SKILL_PATH, skill_stamp
from .analytics import _ensure_private_dir
from .documentation import LEGACY, LEGACY_HINT, bundle, reconcile
from .errors import ValidationError
from .fileio import atomic_write_bytes
from .profile_paths import private_opener
from .gateway import _port_free, _probe, _reusable_token
from .machine_link import owner_mark
from .install_mcp import (
    DEFAULT_STARTUP_TIMEOUT_SEC,
    DEFAULT_TOOL_TIMEOUT_SEC,
    build_model_provider_entry,
    launcher_command,
)


def _ps_quote(value: str) -> str:
    # PowerShell also accepts typographic single quotes as delimiters.
    return "'" + re.sub(r"['\u2018-\u201b]", r"\g<0>\g<0>", value) + "'"


def _quote(value: str) -> str:
    return _ps_quote(value) if os.name == "nt" else shlex.quote(value)


def _windows_stage(remote, stage):
    # Restrict the home before scp creates any credential. Refuse redirected directories.
    script = f"""$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $HOME
$d = [IO.Directory]::CreateDirectory((Join-Path $HOME '{remote}'))
if ($d.Attributes -band [IO.FileAttributes]::ReparsePoint) {{ throw 'Linked remote home' }}
$acl = [Security.AccessControl.DirectorySecurity]::new()
$acl.SetAccessRuleProtection($true, $false)
foreach ($sid in @([Security.Principal.WindowsIdentity]::GetCurrent().User, [Security.Principal.SecurityIdentifier]::new('S-1-5-18'))) {{
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($sid,'FullControl','ContainerInherit,ObjectInherit','None','Allow'))
}}
Set-Acl -LiteralPath $d.FullName -AclObject $acl
$incoming = [IO.Directory]::CreateDirectory((Join-Path $d.FullName '{stage}'))
if ($incoming.Attributes -band [IO.FileAttributes]::ReparsePoint) {{ throw 'Linked transfer directory' }}
foreach ($item in $incoming.EnumerateFileSystemInfos()) {{
    if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
        ($item.Attributes -band [IO.FileAttributes]::Directory) -or
        ($item.Name -notin @('token','ca.pem','SKILL.md'))) {{ throw 'Unexpected entry in transfer directory' }}
}}
"""
    return (
        "powershell.exe -NoProfile -NonInteractive -EncodedCommand "
        + base64.b64encode(script.encode("utf-16le")).decode()
    )


_HOST = r"[a-zA-Z0-9][a-zA-Z0-9.-]*"
_USER = r"[\w][\w.-]*"
_PORT = r"\d{1,5}"
# Options that cannot start a program or load a library on this PC. ProxyCommand, LocalCommand, Include, Match and
# the provider options work only from the file that the user names with --ssh-config.
_SSH_OPTIONS = """
AddressFamily BatchMode BindAddress BindInterface CASignatureAlgorithms CertificateFile CheckHostIP Ciphers
Compression ConnectionAttempts ConnectTimeout GlobalKnownHostsFile GSSAPIAuthentication
HostbasedAuthentication HostKeyAlgorithms HostKeyAlias HostName IdentitiesOnly IdentityAgent IdentityFile
IPQoS KbdInteractiveAuthentication KexAlgorithms LogLevel MACs NumberOfPasswordPrompts PasswordAuthentication
Port PreferredAuthentications ProxyJump PubkeyAcceptedAlgorithms PubkeyAuthentication RekeyLimit
ServerAliveCountMax ServerAliveInterval StrictHostKeyChecking TCPKeepAlive UpdateHostKeys User
UserKnownHostsFile VerifyHostKeyDNS
"""
_SSH_OPTIONS = {key.lower(): key for key in _SSH_OPTIONS.split()}
# Options with exactly one path. The known-hosts options accept several, so a space separates files there.
_SSH_PATHS = {"CertificateFile", "IdentityAgent", "IdentityFile"}
# ssh puts these values into the command line of a ProxyJump, or of a ProxyCommand from the user's file.
_SSH_VALUES = {
    "HostName": _HOST,
    "HostKeyAlias": _HOST,
    "User": _USER,
    "ProxyJump": rf"none|(?:{_USER}@)?{_HOST}(?::{_PORT})?(?:,(?:{_USER}@)?{_HOST}(?::{_PORT})?)*",
}


def _ssh_arguments(config: str | None, port: int | None, options) -> list[str]:
    """Checked OpenSSH arguments that select the machine. ssh and scp accept the same spelling."""
    out = []
    if config is not None:
        path = Path(config).expanduser()
        if not path.is_file():
            raise ValidationError("--ssh-config needs an existing OpenSSH client configuration file.")
        out += ["-F", str(path.resolve())]
    if port is not None:
        if not 1 <= port <= 65535:
            raise ValidationError("The SSH port must be between 1 and 65535.")
        out += ["-o", f"Port={port}"]
    for option in options:
        key, separator, value = option.partition("=")
        name = _SSH_OPTIONS.get(key.strip().lower())
        value = value.strip()
        if not separator or not value or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValidationError("Use --ssh-option KEY=VALUE.")
        if name is None:
            raise ValidationError(
                f"--ssh-option does not accept {key.strip()[:40]!r}. Set it in a file and use --ssh-config FILE."
            )
        if name in _SSH_VALUES and not re.fullmatch(_SSH_VALUES[name], value):
            raise ValidationError(f"Invalid value for --ssh-option {name}.")
        if name in _SSH_PATHS and " " in value and '"' not in value:
            value = f'"{value}"'  # ssh splits an option value at spaces.
        out += ["-o", f"{name}={value}"]
    return out


def _atomic_write_text(path: Path, text: str) -> None:
    # A virus scan of a new token or key can take longer than the 3 seconds that state files wait. Only this
    # target's own lock is held here, so a wait of about 10 seconds delays no other session.
    atomic_write_bytes(path, text.encode("utf-8"), mode=0o600, attempts=20)


def _prepare(path: Path) -> bool:
    _ensure_private_dir(path.parent)
    with FileLock(str(path) + ".lock", timeout=10):
        if path.is_symlink():
            raise ValidationError("Refusing a linked remote token.")
        if path.exists():
            if not _reusable_token(path):
                raise ValidationError("Existing remote token is invalid. Choose a different port.")
            return False
        _atomic_write_text(path, secrets.token_hex(32))
        return True


def _relay():
    """Local TLS endpoint for the SSH reverse forward. The remote port never carries plaintext."""
    import asyncio
    import ssl
    import sys
    import time
    from pathlib import Path

    from dot_bridge import ssh_family

    directory = Path(__file__).parent
    target, port, *options = sys.argv[1:]
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(directory / "server.pem", directory / "server.key")

    async def copy(source, destination):
        while data := await source.read(65536):
            destination.write(data)
            await destination.drain()

    async def handle(reader, writer):
        upstream = None
        tasks = []
        try:
            reply, upstream = await asyncio.open_connection("127.0.0.1", int(port))
            tasks = [asyncio.create_task(copy(reader, upstream)), asyncio.create_task(copy(reply, writer))]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except OSError:
            pass
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            writer.close()
            if upstream:
                upstream.close()

    async def run():
        server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=tls, ssl_handshake_timeout=10)
        local = server.sockets[0].getsockname()[1]
        delay = 1
        async with server:
            while True:
                start = time.monotonic()
                argv = [
                    "ssh",
                    "-N",
                    "-R",
                    f"127.0.0.1:{port}:127.0.0.1:{local}",
                    # ssh keeps the first value of an option. The user's file can clear all forwards.
                    "-o",
                    "ClearAllForwardings=no",
                    "-o",
                    "ExitOnForwardFailure=yes",
                    *options,
                    "-o",
                    "ServerAliveInterval=15",
                    "-o",
                    "ServerAliveCountMax=3",
                    "-o",
                    "ConnectTimeout=60",
                    target,
                ]
                async with ssh_family.connect(argv) as proc:
                    await proc.wait()
                if time.monotonic() - start > 60:
                    delay = 1
                print("Bridge unreachable, retrying in", delay, "seconds", file=sys.stderr)
                await asyncio.sleep(delay)
                delay = min(30, 2 * delay)

    asyncio.run(run())


def _openssl():
    """Git for Windows brings openssl, but only its own shell has it in PATH."""
    places = [shutil.which("openssl")]
    if os.name == "nt" and (git := shutil.which("git")):
        root = Path(git).resolve().parent.parent
        places += [root / "usr/bin/openssl.exe", root / "mingw64/bin/openssl.exe"]
    return str(next((place for place in places if place and Path(place).is_file()), "openssl"))


def _prepare_tls(directory: Path):
    """The relay of one target. Transfer only the public trust anchor."""
    prepare_tls(directory)
    _atomic_write_text(directory / "relay.py", inspect.getsource(_relay) + "\n_relay()\n")


def prepare_tls(directory: Path, *, days: int = 1):
    """One private issuer per folder. Its key is not kept, so renewal makes a new trust anchor.

    Files that end within `days` are replaced."""
    openssl = _openssl()
    _ensure_private_dir(directory)
    with FileLock(directory / "prepare.lock", timeout=10):
        names = ("server.key", "server.pem", "ca.pem")
        if any((directory / name).is_symlink() for name in names):
            raise ValidationError("Refusing linked TLS files.")
        try:
            if (
                not all((directory / name).is_file() for name in names)
                or subprocess.run(
                    [openssl, "x509", "-checkend", str(days * 86400), "-noout", "-in", str(directory / "server.pem")],
                    capture_output=True,
                    timeout=10,
                    **BACKGROUND,
                ).returncode
                # Python 3.13 verifies strictly and refuses a leaf without an authority key identifier.
                # Certificates made before that was added are replaced, not only expiring ones.
                or b"Authority Key Identifier"
                not in subprocess.run(
                    [
                        openssl,
                        "x509",
                        "-noout",
                        "-ext",
                        "authorityKeyIdentifier",
                        "-in",
                        str(directory / "server.pem"),
                    ],
                    capture_output=True,
                    timeout=10,
                    **BACKGROUND,
                ).stdout
            ):
                with tempfile.TemporaryDirectory(dir=directory) as tmp:

                    def generate(*args):
                        subprocess.run(
                            [openssl, *args],
                            cwd=tmp,
                            check=True,
                            capture_output=True,
                            timeout=30,
                            **({"umask": 0o077} if os.name == "posix" else {}),
                            **BACKGROUND,
                        )

                    with open(Path(tmp) / "req.cnf", "x", encoding="ascii", opener=private_opener) as config:
                        config.write("[req]\ndistinguished_name=dn\n[dn]\n")
                    key = [
                        "-config",
                        "req.cnf",
                        "-new",
                        "-newkey",
                        "ec",
                        "-pkeyopt",
                        "ec_paramgen_curve:prime256v1",
                        "-nodes",
                    ]
                    generate(
                        "req",
                        *key,
                        "-x509",
                        "-days",
                        "366",
                        "-subj",
                        "/CN=Dot Bridge Private CA",
                        "-addext",
                        "basicConstraints=critical,CA:TRUE",
                        "-addext",
                        "keyUsage=critical,keyCertSign,cRLSign",
                        "-addext",
                        "subjectKeyIdentifier=hash",
                        "-keyout",
                        "ca.key",
                        "-out",
                        "ca.pem",
                    )
                    generate("req", *key, "-subj", "/CN=127.0.0.1", "-keyout", "server.key", "-out", "server.csr")
                    with open(Path(tmp) / "extensions", "x", encoding="ascii", opener=private_opener) as extensions:
                        extensions.write(
                            "basicConstraints=critical,CA:FALSE\nsubjectAltName=IP:127.0.0.1\nextendedKeyUsage=serverAuth\n"
                            "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid:always\n"
                        )
                    generate(
                        "x509",
                        "-req",
                        "-in",
                        "server.csr",
                        "-CA",
                        "ca.pem",
                        "-CAkey",
                        "ca.key",
                        "-CAcreateserial",
                        "-days",
                        "365",
                        "-extfile",
                        "extensions",
                        "-out",
                        "server.pem",
                    )
                    for name in names:
                        _atomic_write_text(directory / name, (Path(tmp) / name).read_text())
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValidationError("TLS setup needs local OpenSSL with -addext support.") from exc


def _install_remote(
    home_name, stage_name, port, config, skill_hash, stamp, payload, bundle_hash, legacy, old_hint, *, model, effort
):
    """Self-contained Python 3 program sent to the POSIX shell, with no bridge dependency."""
    import base64
    import errno
    import hashlib
    import hmac
    import http.client
    import json
    import os
    import re
    import secrets
    import shlex
    import ssl
    import stat
    import time
    import zlib
    from contextlib import suppress
    from pathlib import Path

    os.umask(0o077)
    home = Path.home().absolute() / home_name
    stage = home / stage_name
    committed = home / (stage_name + ".installed")
    skill = home / "skills" / "dot-bridge" / "SKILL.md"
    token_path = home / "token"
    helper = home / "mcp-headers.sh"
    for path in (
        home,
        stage,
        committed,
        stage / "SKILL.md",
        stage / "token",
        stage / "ca.pem",
        home / "ca.pem",
        skill.parent.parent,
        skill.parent,
        skill,
        token_path,
        helper,
        home / "config.toml",
        home / "catalog.json",
    ):
        if path.is_symlink():
            raise SystemExit("Remote setup refused a symbolic link.")
    home_info = home.lstat()
    staged = stage.is_dir()
    if staged and not (stage / "token").is_file():
        raise SystemExit("Missing staged token. Repeat the transfer.")
    source = stage / "SKILL.md" if staged else skill
    if staged and (not source.is_file() or hashlib.sha256(source.read_bytes()).hexdigest() != skill_hash):
        raise SystemExit("Remote skill verification failed. Repeat the transfer.")
    body = zlib.decompress(base64.b64decode(payload, validate=True))
    if hashlib.sha256(body).hexdigest() != bundle_hash:
        raise SystemExit("Remote documentation digest mismatch.")
    documents = json.loads(body)
    if staged and source.read_text(encoding="utf-8") != documents["skills/dot-bridge/SKILL.md"]:
        raise SystemExit("Staged skill differs from bundle.")
    token = (stage / "token" if staged else token_path).read_bytes().strip()
    if not re.fullmatch(b"[0-9a-f]{64}", token):
        raise SystemExit("Invalid staged token. Repeat the transfer.")

    # Prove possession on this tunnel before sending the bearer or changing the active home.
    import socket

    # The tunnel can need more than a minute to connect.
    for delay in (1, 2, 4, 8, 15, 30, 30, 0):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=2):
                break
        except OSError:
            if not delay:
                raise SystemExit("Bridge unreachable. Check the SSH reconnect loop and repeat setup.") from None
            print("Bridge unreachable, retrying in", delay, "seconds", flush=True)
            time.sleep(delay)
    try:
        ca = ((stage if staged else home) / "ca.pem").read_bytes()
        tls = ssl.create_default_context(cadata=ca.decode("ascii"))
    except (OSError, ValueError):
        raise SystemExit("Missing or invalid tunnel certificate. Repeat the transfer.") from None
    conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=30, context=tls)
    try:
        for attempt in range(2):
            nonce = secrets.token_hex(32)
            conn.request("GET", "/healthz", headers={"X-Bridge-Challenge": nonce})
            response = conn.getresponse()
            if response.status not in (429, 503):
                break
            conn.close()
            if attempt:
                raise SystemExit("Gateway busy. Repeat setup shortly.")
            time.sleep(0.15)
        health = json.loads(response.read())
        proof = hmac.digest(hashlib.sha256(token).digest(), ("health::" + nonce).encode(), "sha256").hex()
        if (
            response.status != 200
            or health.get("status") != "ok"
            or not hmac.compare_digest(health.get("proof", ""), proof)
        ):
            raise SystemExit("Tunnel identity mismatch. Check the SSH forward and gateway version.")
        if conn.sock is None:
            raise SystemExit("Gateway closed the verified connection.")
        conn.auto_open = 0
        conn.request("GET", "/v1/codex/models", headers={"Authorization": b"Bearer " + token})
        response = conn.getresponse()
        catalog = response.read()
        rows = json.loads(catalog).get("models")
        if response.status != 200 or not isinstance(rows, list) or not rows:
            raise SystemExit("Gateway catalog empty or unavailable. Retry setup.")
        if not all(isinstance(row, dict) and isinstance(row.get("slug"), str) and row["slug"].strip() for row in rows):
            raise SystemExit("Invalid model in gateway catalog. Retry setup.")
        matches = [row for row in rows if row["slug"] == model]
        if len(matches) != 1:
            raise SystemExit("Expected one entry for " + model + " in the gateway catalog.")
        levels = matches[0].get("supported_reasoning_levels")
        if not isinstance(levels, list) or effort not in [
            level.get("effort") if isinstance(level, dict) else level for level in levels
        ]:
            raise SystemExit("Gateway catalog does not support " + effort + " effort for " + model + ".")
    except (OSError, ValueError, TypeError, AttributeError, http.client.HTTPException):
        raise SystemExit("Could not verify the tunnel and catalog. Check both local terminals.") from None
    finally:
        conn.close()

    def matches(name, content, mode):
        flags = os.O_RDONLY | (os.O_NOFOLLOW | os.O_NONBLOCK if os.name == "posix" else os.O_BINARY)
        try:
            fd = os.open(name, flags, dir_fd=directory)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ELOOP, errno.EACCES):
                return False
            raise
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return False
            if os.name == "posix" and (stat.S_IMODE(info.st_mode) != mode or info.st_uid != os.geteuid()):
                return False
            with os.fdopen(fd, "rb", closefd=False) as existing:
                if existing.read(len(content) + 1) != content:
                    return False
            return os.path.samestat(info, os.stat(name, dir_fd=directory, follow_symlinks=False))
        finally:
            os.close(fd)

    def install(path, content, mode=0o600):
        # All remote entries are direct children of the verified home. Replace
        # unsafe entries and incorrect modes without changing the old inode.
        name = path.name if directory is not None else path
        if matches(name, content, mode):
            return
        tmp = path.with_name(".install-" + secrets.token_hex(12))
        temp_name = tmp.name if directory is not None else tmp
        fd = os.open(temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as target:
                target.write(content)
                written = os.fstat(target.fileno())
            os.replace(temp_name, name, src_dir_fd=directory, dst_dir_fd=directory)
            if not os.path.samestat(written, os.stat(name, dir_fd=directory, follow_symlinks=False)):
                raise SystemExit("Remote installation file changed during setup.")
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temp_name, dir_fd=directory)

    try:
        reconcile(home, documents, legacy, old_hint, strict=True)
    except (ValueError, OSError) as exc:
        raise SystemExit(f"Remote documentation differs: {exc}") from exc
    # Read on every invocation so rotating the token needs no config change.
    script = (
        "#!/bin/sh\n"
        f"token=$(cat {shlex.quote(str(token_path))}) || exit 1\n"
        "case $token in ''|*[!0-9a-f]*) exit 1 ;; esac\n"
        '[ "${#token}" -eq 64 ] || exit 1\n'
        'printf \'{"Authorization":"Bearer %s"}\\n\' "$token"\n'
    )
    # Windows runs the generated program in installer tests. The remote POSIX
    # shell always pins the directory and refuses to follow a substituted link.
    directory = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW) if os.name == "posix" else None
    try:
        if directory is not None and not os.path.samestat(home_info, os.fstat(directory)):
            raise SystemExit("Remote home changed during setup.")
        parent = json.dumps(str(home.parent), ensure_ascii=False)[1:-1]
        existing = home / "config.toml"
        if existing.is_file():
            try:
                import tomllib

                old = tomllib.loads(existing.read_text(encoding="utf-8"))
                provider = old.get("model_providers", {}).get("dot_bridge", {})
                for key in ("request_max_retries", "stream_max_retries", "stream_idle_timeout_ms"):
                    if type(provider.get(key)) is int:
                        config = re.sub(rf"(?m)^{key} = [0-9]+$", f"{key} = {provider[key]}", config)
            except ImportError:
                # Python 3.8-3.10 can migrate the dedicated template generated by this installer.
                old = existing.read_text(encoding="utf-8")
                section = re.search(r"(?ms)^\[model_providers\.dot_bridge\]\s*$(.*?)(?=^\[|\Z)", old)
                if not section:
                    raise SystemExit("Use Python 3.11 or newer for a custom remote config.") from None
                for key, value in re.findall(
                    r"(?m)^(request_max_retries|stream_max_retries|stream_idle_timeout_ms)\s*=\s*([0-9]+)",
                    section[1],
                ):
                    config = re.sub(rf"(?m)^{key} = [0-9]+$", f"{key} = {value}", config)
        install(home / "catalog.json", catalog)
        install(home / "ca.pem", ca)
        install(token_path, token)
        if "http_headers_helper" in config:
            install(helper, script.encode(), mode=0o700)
        install(home / "config.toml", config.replace("$HOME", parent).encode())
    finally:
        if directory is not None:
            os.close(directory)

    def finish_cleanup():
        for item in ("SKILL.md", "token", "ca.pem"):
            try:
                (committed / item).unlink()
            except FileNotFoundError:
                pass
        committed.rmdir()

    if committed.is_dir():
        finish_cleanup()
    if staged:
        stage.rename(committed)
        finish_cleanup()
    print("Verified remote dot-bridge skill spec " + stamp + " bundle sha256 " + bundle_hash)


def documentation_payload():
    import base64
    import json
    import zlib

    body = json.dumps(bundle(), sort_keys=True).encode()
    payload = base64.b64encode(zlib.compress(body)).decode()
    bundle_hash = hashlib.sha256(body).hexdigest()
    return payload, bundle_hash, LEGACY, LEGACY_HINT


def plan(
    home: Path,
    target: str,
    port: int | None,
    *,
    prepare: bool,
    ssh_config: str | None = None,
    ssh_port: int | None = None,
    ssh_options=(),
    connect_timeout: int | None = None,
    script_files: bool = False,
    windows_host: bool = False,
) -> dict:
    powershell = windows_host or os.name == "nt"
    quote = _ps_quote if powershell else shlex.quote
    match = re.fullmatch(rf"((?:{_USER}@)?{_HOST})(?::({_PORT}))?", target)
    if not match:
        raise ValidationError("Use an SSH host alias or [user@]hostname[:port].")
    target = match[1]
    if match[2] is not None:
        if ssh_port not in (None, int(match[2])):
            raise ValidationError("The target and --ssh-port name different SSH ports.")
        ssh_port = int(match[2])
    if connect_timeout is not None and not 1 <= connect_timeout <= 3600:
        raise ValidationError("--connect-timeout accepts 1 to 3600 seconds.")
    machine = _ssh_arguments(ssh_config, ssh_port, ssh_options)
    timeout = [] if connect_timeout is None else ["-o", f"ConnectTimeout={connect_timeout}"]
    # Other SSH arguments can reach another machine under the same name. It gets its own token and remote home.
    identity = "\0".join([target, *machine] + (["windows"] if windows_host else []))
    if port is None:
        port = next((p for p in range(18441, 18541) if _port_free(p)), None)
    if port is None or not 1024 <= port <= 65535:
        raise ValidationError("Choose a free loopback --port between 1024 and 65535.")
    root = home / ".dot_bridge"
    target_id = hashlib.sha256(identity.encode()).hexdigest()[:24]
    token = root / f"remote-mcp-{port}-{target_id}.token"
    running = not _port_free(port)
    if running and not _probe(port, _reusable_token(token), None):
        raise ValidationError(
            "The loopback port is occupied. Choose a free --port or the port of this target's gateway."
        )
    profile_id = hashlib.sha256(f"{owner_mark(home)}\0{identity}".encode()).hexdigest()[:24]
    remote = f".dot-bridge-remote-{port}-{profile_id}"
    stage = ".incoming-" + secrets.token_hex(12)
    stamp = skill_stamp([SKILL_PATH])
    if not stamp:
        raise ValidationError("The checkout dot-bridge skill or its spec stamp is missing.")
    skill_bytes = SKILL_PATH.read_bytes()
    skill_hash = hashlib.sha256(skill_bytes).hexdigest()
    transfer_skill = SKILL_PATH
    created = prepare and _prepare(token)
    tls = token.with_suffix(".tls")
    if prepare:
        _prepare_tls(tls)
        transfer_skill = tls / f"skill-{skill_hash}.md"
        atomic_write_bytes(transfer_skill, skill_bytes, mode=0o600)
    base = f"https://127.0.0.1:{port}"
    provider = build_model_provider_entry(base_url=base + "/v1")
    # Replace the local provider's env_key with command authentication, retaining usage_url.
    del provider["env_key"]
    provider["auth"] = {"command": "cat", "args": [f"$HOME/{remote}/token"], "timeout_ms": 5000}
    if windows_host:
        del provider["auth"]
        provider["env_key"] = "DOT_BRIDGE_HTTP_TOKEN"
    from .model_health import selected_default

    model = selected_default(home, DEFAULT_MODEL)
    provider.setdefault("http_headers", {})["x-dot-bridge-preferred-model"] = model
    effort = "high"
    config = tomli_w.dumps(
        {
            "model": model,
            "model_provider": "dot_bridge",
            "model_reasoning_effort": effort,
            "model_catalog_json": f"$HOME/{remote}/catalog.json",
            "model_providers": {"dot_bridge": provider},
            "mcp_servers": {
                "dot_bridge": {
                    "url": base + "/mcp",
                    **(
                        {"bearer_token_env_var": "DOT_BRIDGE_HTTP_TOKEN"}
                        if windows_host
                        else {"http_headers_helper": f"$HOME/{remote}/mcp-headers.sh"}
                    ),
                    "required": True,
                    "startup_timeout_sec": DEFAULT_STARTUP_TIMEOUT_SEC,
                    "tool_timeout_sec": DEFAULT_TOOL_TIMEOUT_SEC,
                }
            },
        }
    )
    invoke = "& " if powershell else ""
    bridge = f"{invoke}{quote(launcher_command())} --codex-home {quote(str(home))}"
    clear = (
        "Remove-Item Env:DOT_BRIDGE_HTTP_TOKEN -ErrorAction SilentlyContinue"
        if powershell
        else "unset DOT_BRIDGE_HTTP_TOKEN"
    )
    model_arg = model if re.fullmatch("[A-Za-z0-9][A-Za-z0-9._-]*", model) else quote(model)
    model_option = quote("--default-model=" + model) if model.startswith("-") else "--default-model " + model_arg
    serve = (
        f"{bridge} serve --host 127.0.0.1 --port {port} --token-file {quote(str(token))} "
        f"--default-plane worker --fallback-plane none --mcp-tool-set workers {model_option} "
        f"--default-effort xhigh --log-file {quote(str(root / 'gateway-access.jsonl'))}"
    )
    options = "".join(
        " " + (word if re.fullmatch(r"[\w=.:/-]+", word, re.ASCII) else quote(word)) for word in [*timeout, *machine]
    )
    transfer = (
        # The first connection to a machine that just started can fail. ssh accepts options after the host.
        f"ssh {target}{options} true || sleep 5 &&\n"
        f"ssh {target}{options} 'umask 077 && test ! -L {remote} && mkdir -p {remote} "
        f"&& chmod 700 {remote} && test ! -L {remote}/{stage} && mkdir -p {remote}/{stage} "
        f"&& test ! -L {remote}/{stage}/ca.pem && test ! -L {remote}/{stage}/token "
        f"&& test ! -L {remote}/{stage}/SKILL.md' &&\n"
        f"scp{options} {quote(str(tls / 'ca.pem'))} {target}:{remote}/{stage}/ca.pem &&\n"
        f"scp{options} {quote(str(token))} {target}:{remote}/{stage}/token &&\n"
        f"scp{options} {quote(str(transfer_skill))} {target}:{remote}/{stage}/SKILL.md"
    )
    tunnel = f"{invoke}{quote(sys.executable)} -I -B {quote(str(tls / 'relay.py'))} {target} {port}{options}"
    again = f"{target}{'' if ssh_port is None else f':{ssh_port}'} --port {port}"
    if ssh_config is not None:
        again += f" --ssh-config {quote(machine[1])}"
    again += "".join(f" --ssh-option {quote(option)}" for option in ssh_options)
    if connect_timeout is not None:
        again += f" --connect-timeout {connect_timeout}"
    if windows_host:
        again += " --windows-host"
        transfer = " &&\n".join(
            [
                f"ssh{options} {target} {_windows_stage(remote, stage)}",
                *(
                    f"scp{options} {quote(str(path))} {target}:{remote}/{stage}/{name}"
                    for path, name in [(tls / "ca.pem", "ca.pem"), (transfer_skill, "SKILL.md"), (token, "token")]
                ),
            ]
        )
    payload, bundle_hash, legacy, old_hint = documentation_payload()
    args = (remote, stage, port, config, skill_hash, stamp, payload, bundle_hash, legacy, old_hint)
    from .profile_paths import creation_mode, make_directory, restrict_profile_directory

    from .user_scheduler import _windows_private_directory

    program = f"""{inspect.getsource(creation_mode)}
{inspect.getsource(_windows_private_directory)}
{inspect.getsource(restrict_profile_directory)}
{inspect.getsource(make_directory)}
{inspect.getsource(reconcile)}
{inspect.getsource(_install_remote)}
_install_remote({", ".join(map(repr, args))}, model={model!r}, effort={effort!r})
"""
    if windows_host:
        # Send ASCII through PowerShell's native pipeline even on a non-UTF-8 Windows console.
        encoded = base64.b64encode(program.encode()).decode()
        remote_setup = f"""$ErrorActionPreference = 'Stop'
"import base64; exec(base64.b64decode('{encoded}'))" | python -I -
if ($LASTEXITCODE -ne 0) {{ throw 'Remote setup failed' }}
$env:CODEX_HOME = Join-Path $HOME '{remote}'
$env:CODEX_CA_CERTIFICATE = Join-Path $env:CODEX_HOME 'ca.pem'
$env:SSL_CERT_FILE = $env:CODEX_CA_CERTIFICATE
$env:DOT_BRIDGE_HTTP_TOKEN = [IO.File]::ReadAllText((Join-Path $env:CODEX_HOME 'token')).Trim()
"""
    else:
        remote_setup = f"""set +x
python3 - <<'BRIDGE_SETUP' &&
{program.rstrip()}
BRIDGE_SETUP
export CODEX_HOME="$HOME/{remote}" &&
export CODEX_CA_CERTIFICATE="$CODEX_HOME/ca.pem" SSL_CERT_FILE="$CODEX_HOME/ca.pem"
"""
    data = {
        "port": port,
        "documentation_sha256": bundle_hash,
        "prepare": f"{bridge} remote-mcp {again} --prepare",
        "token_status": "created" if created else "no change" if prepare else "preview",
        "serve": clear + "\n" + serve,
        "transfer": transfer,
        "tunnel": tunnel,
        "remote_setup": remote_setup,
    }
    if script_files:
        _ensure_private_dir(root)
        directory = Path(tempfile.mkdtemp(prefix="remote-plan-", dir=root))
        setup = directory / ("setup.ps1" if windows_host else "setup.sh")
        _atomic_write_text(setup, remote_setup)
        remote_script = f"{remote}/setup-{stage.removeprefix('.incoming-')}{setup.suffix}"
        local_shell = "pwsh -NoProfile -File" if powershell else "sh"
        suffix = ".ps1" if powershell else ".sh"
        serve_script = directory / ("serve" + suffix)
        connect_script = directory / ("connect" + suffix)
        _atomic_write_text(serve_script, data["serve"] + "\n")
        stage_files = transfer + " &&\n" + f"scp{options} {quote(str(setup))} {target}:{remote_script}"
        _atomic_write_text(connect_script, stage_files + " &&\n" + tunnel + "\n")
        if running:
            stage_script = directory / ("stage" + suffix)
            _atomic_write_text(stage_script, stage_files + "\n")
            data["stage_command"] = f"{local_shell} {quote(str(stage_script))}"
        data.update(
            gateway_running=running,
            setup_file=str(setup),
            serve_command=f"{local_shell} {quote(str(serve_script))}",
            connect_command=f"{local_shell} {quote(str(connect_script))}",
            activate=f". ./{remote_script}",
        )
    return data


def instructions(data: dict) -> str:
    lines = ["Remote setup script: " + data["setup_file"]]
    if data["token_status"] == "preview":
        lines += [
            "Prepare a local token and certificate. The next plan starts a loopback gateway, stages the files and opens the SSH tunnel.\n"
            + data["prepare"]
        ]
    else:
        lines += [
            "The loopback gateway is already running."
            if data["gateway_running"]
            else "Start the loopback gateway in one local terminal.\n" + data["serve_command"],
            "In another local terminal, transfer the setup files and keep the SSH tunnel open.\n"
            + data["connect_command"]
            + (
                "\nIf the tunnel is already open, just stage the files:\n" + data["stage_command"]
                if data["gateway_running"]
                else ""
            ),
            "In the remote login shell, load the dedicated Codex home and start Codex.\n"
            + data["activate"]
            + ("; if ($?) { codex }" if data["setup_file"].endswith(".ps1") else " && codex"),
        ]
    return "\n\n".join(lines)
