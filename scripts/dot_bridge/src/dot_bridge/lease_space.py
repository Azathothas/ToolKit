"""Warn at command entry even when the timer cannot write its renewal journal."""

import errno
import os
import shutil
import sys
from contextlib import suppress
from pathlib import Path


CAPACITY_ERRORS = (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC))

MESSAGE = "WARNING: The PC has insufficient space to record lease renewals. Free space on the lease journal volume."


WRITE_ERRORS = (*CAPACITY_ERRORS, errno.EIO)
IO_MESSAGE = "WARNING: The PC could not write the lease journal. Check the lease journal volume for I/O errors."


MARK = ".renewal-warning"


def marker(home, worker):
    return home / ".dot_bridge" / "env" / (worker + MARK)


def failed(home, worker, number=errno.ENOSPC):
    from .events import publish

    message = MESSAGE if number in CAPACITY_ERRORS else IO_MESSAGE
    publish(home, "lease.journal_failed", worker, number)
    # Creating an empty file often succeeds even when no data blocks remain.
    with suppress(OSError):
        marker(home, worker).touch(mode=0o600)
    with suppress(OSError):
        print(message, file=sys.stderr, flush=True)


def warn(home):
    folder = home / ".dot_bridge" / "env"
    if not folder.is_dir():
        return
    with suppress(OSError):
        if any(folder.glob("*" + MARK)):
            print(
                "WARNING: The PC could not record a lease renewal. Free space or repair the lease journal volume.",
                file=sys.stderr,
            )
            return
        size = (folder / "leases.json").stat().st_size
        stats = os.statvfs(folder) if hasattr(os, "statvfs") else None
        if shutil.disk_usage(folder).free <= size or (stats and stats.f_favail == 0 and stats.f_files > 0):
            print(MESSAGE, file=sys.stderr)


def warn_command(argv):
    # Fast login and overview commands bypass the full parser. Consult only profile
    # options before the remote command delimiter.
    options = iter(argv[: argv.index("--")] if "--" in argv else argv)
    flags = {}
    names = {"--codex-home": "codex_home", "--profile": "profile", "--config": "config_path"}
    for word in options:
        key, sep, value = word.partition("=")
        if key in names:
            flags[names[key]] = value if sep else next(options, "")
    if "profile" in flags:
        from .profiles import resolve_profile
        from .errors import BridgeError

        with suppress(BridgeError, OSError, ValueError):
            warn(resolve_profile(**flags, require_existing_codex_home=False).codex_home)
    else:
        home = flags.get("codex_home")
        if not home:
            from .registry import process as bridge_env

            home = bridge_env.get("CODEX_HOME") or str(Path.home() / ".codex")
        warn(Path(os.path.expandvars(home)).expanduser())
