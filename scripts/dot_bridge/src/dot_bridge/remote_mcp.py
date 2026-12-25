# SPDX-License-Identifier: 0BSD
"""Print a loopback-only SSH reverse-forward plan for a separate remote Codex home."""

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
from filelock import FileLock

from .agent_spec import DEFAULT_MODEL, SKILL_PATH, skill_stamp
from .analytics import _ensure_private_dir
from .documentation import LEGACY, LEGACY_HINT, bundle, reconcile
from .errors import ValidationError
from .gateway import _port_free, _reusable_token
from .install_mcp import (
    DEFAULT_STARTUP_TIMEOUT_SEC,
    DEFAULT_TOOL_TIMEOUT_SEC,
    _atomic_write_text,
    build_model_provider_entry,
    launcher_command,
)


def _quote(value: str) -> str:
    if os.name == "nt":
        # PowerShell treats all five characters as single-quote delimiters.
        return "'" + re.sub(r"['\u2018-\u201b]", r"\g<0>\g<0>", value) + "'"
    return shlex.quote(value)


def _prepare(path: Path) -> bool:
    _ensure_private_dir(path.parent)
    with FileLock(str(path) + ".lock", timeout=10):
        if path.is_symlink():
            raise ValidationError("Refusing a linked remote token.")
        if path.exists():
            if not _reusable_token(path):
                raise ValidationError("Existing remote token is invalid. Choose a different port.")
            return False
        _atomic_write_text(path, secrets.token_hex(32), mode=0o600)
        return True


def _relay():
    """Local TLS endpoint for the SSH reverse forward. The remote port never carries plaintext."""
    import asyncio
    import ssl
    import sys
    import time
    from pathlib import Path

    directory = Path(__file__).parent
    target, port = sys.argv[1:]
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
                proc = await asyncio.create_subprocess_exec(
                    "ssh",
                    "-N",
                    "-R",
                    f"127.0.0.1:{port}:127.0.0.1:{local}",
                    "-o",
                    "ServerAliveInterval=15",
                    "-o",
                    "ServerAliveCountMax=3",
                    "-o",
                    "ConnectTimeout=10",
                    "-o",
                    "ExitOnForwardFailure=yes",
                    target,
                )
                try:
                    await proc.wait()
                finally:
                    if proc.returncode is None:
                        proc.terminate()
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
    _atomic_write_text(directory / "relay.py", inspect.getsource(_relay) + "\n_relay()\n", mode=0o600)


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
                ).stdout
            ):
                with tempfile.TemporaryDirectory(dir=directory) as tmp:

                    def generate(*args):
                        subprocess.run([openssl, *args], cwd=tmp, check=True, capture_output=True, timeout=30)

                    (Path(tmp) / "req.cnf").write_text("[req]\ndistinguished_name=dn\n[dn]\n")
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
                    (Path(tmp) / "extensions").write_text(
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
                        _atomic_write_text(directory / name, (Path(tmp) / name).read_text(), mode=0o600)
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

    for delay in (1, 2, 4, 8, 0):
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
        nonce = secrets.token_hex(32)
        conn.request("GET", "/healthz", headers={"X-Bridge-Challenge": nonce})
        response = conn.getresponse()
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


def plan(home: Path, target: str, port: int | None, *, prepare: bool) -> dict:
    if not re.fullmatch(r"(?:[\w][\w.-]*@)?[a-zA-Z0-9][a-zA-Z0-9.-]*", target):
        raise ValidationError("Use an SSH host alias or [user@]hostname.")
    if port is None:
        port = next((p for p in range(18441, 18541) if _port_free(p)), None)
    if port is None or not 1024 <= port <= 65535 or not _port_free(port):
        raise ValidationError("Choose a free loopback --port between 1024 and 65535.")
    root = home / ".dot_bridge"
    target_id = hashlib.sha256(target.encode()).hexdigest()[:24]
    token = root / f"remote-mcp-{port}-{target_id}.token"
    profile_id = hashlib.sha256(f"{os.path.normcase(str(home.resolve()))}\0{target}".encode()).hexdigest()[:24]
    remote = f".dot-bridge-remote-{port}-{profile_id}"
    stage = ".incoming-" + secrets.token_hex(12)
    stamp = skill_stamp([SKILL_PATH])
    if not stamp:
        raise ValidationError("The checkout dot-bridge skill or its spec stamp is missing.")
    skill_hash = hashlib.sha256(SKILL_PATH.read_bytes()).hexdigest()
    created = prepare and _prepare(token)
    tls = token.with_suffix(".tls")
    if prepare:
        _prepare_tls(tls)
    base = f"https://127.0.0.1:{port}"
    provider = build_model_provider_entry(base_url=base + "/v1")
    # Replace the local provider's env_key with command authentication, retaining usage_url.
    del provider["env_key"]
    provider["auth"] = {"command": "cat", "args": [f"$HOME/{remote}/token"], "timeout_ms": 5000}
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
                    "http_headers_helper": f"$HOME/{remote}/mcp-headers.sh",
                    "required": True,
                    "startup_timeout_sec": DEFAULT_STARTUP_TIMEOUT_SEC,
                    "tool_timeout_sec": DEFAULT_TOOL_TIMEOUT_SEC,
                }
            },
        }
    )
    invoke = "& " if os.name == "nt" else ""
    bridge = f"{invoke}{_quote(launcher_command())} --codex-home {_quote(str(home))}"
    clear = (
        "Remove-Item Env:DOT_BRIDGE_HTTP_TOKEN -ErrorAction SilentlyContinue"
        if os.name == "nt"
        else "unset DOT_BRIDGE_HTTP_TOKEN"
    )
    serve = (
        f"{bridge} serve --host 127.0.0.1 --port {port} --token-file {_quote(str(token))} "
        f"--default-plane worker --fallback-plane none --mcp-tool-set agents --default-model {model} "
        f"--default-effort xhigh --log-file {_quote(str(root / 'gateway-access.jsonl'))}"
    )
    transfer = (
        f"ssh {target} 'umask 077 && test ! -L {remote} && mkdir -p {remote} "
        f"&& chmod 700 {remote} && test ! -L {remote}/{stage} && mkdir -p {remote}/{stage} "
        f"&& test ! -L {remote}/{stage}/ca.pem && test ! -L {remote}/{stage}/token "
        f"&& test ! -L {remote}/{stage}/SKILL.md' &&\n"
        f"scp {_quote(str(tls / 'ca.pem'))} {target}:{remote}/{stage}/ca.pem &&\n"
        f"scp {_quote(str(token))} {target}:{remote}/{stage}/token &&\n"
        f"scp {_quote(str(SKILL_PATH))} {target}:{remote}/{stage}/SKILL.md"
    )
    tunnel = f"{invoke}{_quote(sys.executable)} -I -B {_quote(str(tls / 'relay.py'))} {target} {port}"
    payload, bundle_hash, legacy, old_hint = documentation_payload()
    args = (remote, stage, port, config, skill_hash, stamp, payload, bundle_hash, legacy, old_hint)
    remote_setup = f"""set +x
python3 - <<'BRIDGE_SETUP' &&
{inspect.getsource(reconcile)}
{inspect.getsource(_install_remote)}
_install_remote({", ".join(map(repr, args))}, model={model!r}, effort={effort!r})
BRIDGE_SETUP
export CODEX_HOME="$HOME/{remote}" &&
export CODEX_CA_CERTIFICATE="$CODEX_HOME/ca.pem" SSL_CERT_FILE="$CODEX_HOME/ca.pem"
"""
    return {
        "port": port,
        "documentation_sha256": bundle_hash,
        "prepare": f"{bridge} remote-mcp {target} --port {port} --prepare",
        "token_status": "created" if created else "no change" if prepare else "preview",
        "serve": clear + "\n" + serve,
        "transfer": transfer,
        "tunnel": tunnel,
        "remote_setup": remote_setup,
    }


def instructions(data: dict) -> str:
    first = "Local token: " + data["token_status"]
    if data["token_status"] == "preview":
        first = "Prepare the local token and TLS certificate with OpenSSL\n" + data["prepare"]
    return "\n\n".join(
        [
            first,
            "Local terminal 1\n" + data["serve"],
            "Local terminal 2 (stage the public CA, token and skill, then keep the TLS relay and SSH open)\n"
            + data["transfer"]
            + " &&\n"
            + data["tunnel"],
            "Alternatively use the SSH host on your tailnet and keep the forward loopback-only.",
            "Remote POSIX shell (dedicated Codex home)\n" + data["remote_setup"],
        ]
    )
