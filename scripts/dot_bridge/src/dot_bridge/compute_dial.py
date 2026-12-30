# SPDX-License-Identifier: 0BSD
"""The short way into `compute proxy` and `compute known-host`, which OpenSSH starts for every connection.

The complete command line imports the gateway and builds every parser first, which takes longer than the connection.
This recognizes only the plain form of the two commands and leaves everything else to the complete parser. Both run
the same functions of compute_session, so the checks, the exit codes and the messages are the same.
"""

import argparse
import logging
import os
import sys
import types

from . import compute_ask
from .registry import process as bridge_env

VERBS = ("proxy", "known-host")


class Clients:
    """The signed-in service client, made when a check needs the service. A login on a standing proof needs none."""

    def __init__(self, auth, make):
        self.auth, self._make = auth, make

    def __getattr__(self, name):
        made = self.__dict__.get("_made")
        if made is None:
            made = self._made = self._make(self.auth)
        return getattr(made, name)


def environments(home):
    from .auth import AuthManager
    from .env_access import Environments

    def backend(auth):
        from .backend import DotsBackendClient

        return DotsBackendClient(auth)

    def asb(auth):
        from .asb import AsbClient

        return AsbClient(auth)

    auth = AuthManager(home)
    return Environments(home, Clients(auth, backend), Clients(auth, asb))


class FirstRecord(logging.Handler):
    """Sets up the log when there is something to log. The web clients that it traces take 0.2 s to import."""

    restore = None

    def emit(self, record):
        logging.getLogger().removeHandler(self)
        self.restore = set_up_log()
        logging.getLogger(record.name).handle(record)


def set_up_log():
    from . import rpc_log

    return rpc_log.configure(None, bridge_env.get("DOT_BRIDGE_LOG_FILE"))


def prepare_log():
    if bridge_env.get("DOT_BRIDGE_LOG_FILE") or bridge_env.get("DOT_BRIDGE_LOG_LEVEL"):
        return set_up_log()
    first = FirstRecord()
    logging.getLogger().addHandler(first)

    def restore():
        logging.getLogger().removeHandler(first)
        if first.restore:
            first.restore()

    return restore


def recognize(argv):
    from .msys_paths import MARKER_ENV

    # Only the complete command line converts paths of Git Bash and takes the mark away from the programs it starts.
    converts = os.name == "nt" and bridge_env.get("MSYSTEM") and any(word.startswith("/") for word in argv)
    if "--" in argv or bridge_env.get(MARKER_ENV) or converts:
        return None
    if known := compute_ask.plain(argv):  # The argument parser and what it needs take 20 ms.
        home, action, handle = known
        return types.SimpleNamespace(
            codex_home=home, profile=None, cg_config=None, action=action, handle=handle, route=None, share=None
        )
    from .status import add_profile_arguments

    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    parser.add_argument("command", nargs="?")
    parser.add_argument("action", nargs="?")
    parser.add_argument("handle", nargs="?")
    parser.add_argument("--route", choices=("auto", "portal", "platform"))
    parser.add_argument("--share")
    add_profile_arguments(parser)
    try:
        args, extra = parser.parse_known_args(argv)
    except argparse.ArgumentError:
        return None
    if extra or args.command != "compute" or args.action not in VERBS or not args.handle:
        return None
    if (args.route or args.share) and args.action != "proxy" or args.route and args.share:
        return None
    return args


def quick(argv):
    """The exit code, or None for a command that is not one of ours."""
    if not {"compute", *VERBS}.intersection(argv) > {"compute"}:
        return None
    if (args := recognize(argv)) is None:
        return None
    restore = prepare_log()
    try:
        return _run(args)
    finally:
        if restore:
            restore()


def _run(args):
    from .compute_session import UNUSABLE, run_known_host, run_proxy
    from .errors import BridgeError, redact_text
    from .profiles import resolve_profile

    try:
        home = resolve_profile(codex_home=args.codex_home, profile=args.profile, config_path=args.cg_config).codex_home
    except (BridgeError, OSError, ValueError) as exc:
        why = " ".join(redact_text(str(exc)).split())
        print(
            f"dot_bridge compute {args.action}: profile_unavailable: {why} Trying again does not help.", file=sys.stderr
        )
        return UNUSABLE
    from .compute_maintenance import ensure_for_leases

    manager = environments(home)
    if args.action == "known-host":
        return run_known_host(manager, args.handle)
    ensure_for_leases(manager)
    if args.share:
        from .compute_share import run_carry

        return run_carry(manager, args.handle, args.share)
    return run_proxy(manager, args.handle, args.route or "auto")
