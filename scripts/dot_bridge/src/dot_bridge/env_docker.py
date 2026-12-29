# SPDX-License-Identifier: 0BSD
"""Operator commands for Docker inside a retained container."""

import getpass
import re
import sys
import warnings
from pathlib import Path
from urllib.parse import urlsplit

from .errors import BridgeError, ValidationError
from .rpc_log import private_request

START_ERRORS = {
    20: "A separate rootless daemon needs docker, dockerd-rootless.sh and a user runtime directory. The managed container of "
    "today lacks them. For large builds, lease a guest with dot_bridge compute up NAME and use its own Docker.",
    21: "Another daemon start is in progress. Check docker --context dot-bridge info.",
    22: "The storage directory is missing or has different daemon settings. Select an existing exclusive directory for these settings.",
    23: "The Docker context could not be selected. Inspect docker context inspect dot-bridge inside the guest.",
    24: "The requested driver did not become ready. Inspect dot-bridge-docker/daemon.log in the guest runtime directory.",
}


def add_commands(envsub, sub_globals):
    docker = envsub.add_parser("docker", help="Start a separate rootless daemon or sign in to a registry.")
    verbs = docker.add_subparsers(dest="docker_verb", required=True)
    for verb, help_text in (
        ("start", "Start a separate overlay daemon and create the dot-bridge Docker context."),
        ("configure", "Configure private registry access inside the guest with an operator-supplied password."),
    ):
        parser = verbs.add_parser(verb, help=help_text, description=help_text, parents=[sub_globals])
        parser.add_argument("--worker", required=True, help="Lease handle or container Dot worker.")
        parser.set_defaults(target=None)
        if verb == "start":
            parser.add_argument(
                "--driver",
                choices=("overlay2", "fuse-overlayfs"),
                default="overlay2",
                help="Storage driver for the separate rootless daemon.",
            )
            parser.add_argument("--data-dir", help="Existing guest directory on exclusive storage for this daemon.")
            parser.add_argument("--mirror-url", help="HTTPS Docker Hub pull-through cache.")
        else:
            parser.add_argument("registry", help="Registry hostname with optional port.")
            parser.add_argument("--username", required=True, help="Username for the selected registry.")
            parser.add_argument("--password-stdin", action="store_true", help="Read one password from standard input.")


def start(access, args):
    from .env_access import remote_path

    parent = remote_path(args.data_dir) if args.data_dir else ""
    program = Path(__file__).with_name("env_docker_guest.py").read_text(encoding="utf-8")
    if args.mirror_url:
        try:
            url = urlsplit(args.mirror_url)
            valid = url.scheme == "https" and url.hostname and url.username is None and not (url.query or url.fragment)
            _ = url.port
        except ValueError:
            valid = False
        if not valid:
            raise ValidationError("Supply an HTTPS mirror URL without credentials, query or fragment.")
    result = access.exec(["python3", "-c", program, args.driver, parent, args.mirror_url or ""], timeout_ms=45000)
    if result["exit_code"] != 0 or result["stdout"].strip() != args.driver:
        message = START_ERRORS.get(
            result["exit_code"], "Daemon readiness is unknown. Check docker --context dot-bridge info."
        )
        raise BridgeError(message, code="env_command_failed")
    return {"status": "ready", "context": "dot-bridge", "driver": args.driver}


def login(access, args):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*(?::[0-9]+)?|\[[0-9A-Fa-f:]+\](?::[0-9]+)?", args.registry):
        raise ValidationError("Use a registry hostname with an optional port.")
    if not args.username.strip():
        raise ValidationError("Supply the registry username.")
    try:
        if args.password_stdin:
            # Allow a maximum-length token and CRLF, then look one byte further for trailing input.
            password = sys.stdin.buffer.read(65538).decode("utf-8").removesuffix("\n").removesuffix("\r")
        else:
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                password = getpass.getpass("Registry password: ")
    except (getpass.GetPassWarning, EOFError, OSError, UnicodeError):
        raise ValidationError(
            "Could not read the password privately. Pipe a UTF-8 token with --password-stdin."
        ) from None
    if not password or len(password.encode()) > 65535 or any(c in password for c in "\0\r\n"):
        raise ValidationError("Supply one nonempty registry token of at most 65535 bytes.")
    script = r"""set +x
umask 077
# A here-document can become a temporary regular file. Write only to a pipe.
{
    if [ "$(command -v printf)" = printf ]; then
        printf '%s\n' "$REGISTRY_PASSWORD"
    else
        command -p awk 'BEGIN { print ENVIRON["REGISTRY_PASSWORD"] }'
    fi
} | (
    unset REGISTRY_PASSWORD
    exec docker login --username "$1" --password-stdin "$2"
) >/dev/null 2>&1
"""

    def authenticate():
        try:
            with private_request():
                result = access.service.execute(
                    access.target.env_id,
                    ["sh", "-c", script, "_", args.username, args.registry],
                    environment={"REGISTRY_PASSWORD": password},
                    timeout_ms=30000,
                )
        except Exception:
            raise BridgeError(
                "Registry login outcome is unknown. Check registry access from the guest.", code="env_command_failed"
            ) from None
        if result["exit_code"] is None:
            raise BridgeError(
                "Registry login returned no exit code. Its outcome is unknown. Check registry access from the guest.",
                code="exit_code_missing",
            )
        if result["exit_code"] != 0:
            raise BridgeError(
                "Docker did not confirm registry login. Check the registry credentials.", code="env_command_failed"
            )
        return {"status": "authenticated"}

    access._allow("exec")
    return access._audited("docker_login", authenticate)
