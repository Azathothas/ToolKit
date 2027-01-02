"""`python -m dot_bridge` and the `dot_bridge` / `dot-bridge` console scripts.

Every entry point goes through `run`, so every one gets UTF-8 streams: a Windows console
or pipe otherwise defaults to cp1252 with errors=strict, and the first non-ASCII character
in model output ends the process with UnicodeEncodeError.

SPDX-License-Identifier: 0BSD
"""

import os
import sys


def _ensure_streams() -> None:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                # Some redirected or non-text streams refuse reconfigure.
                pass


def cg_profile() -> int:
    """Run the packaged Windows profile manager against this installation."""
    import json
    import subprocess

    from dot_bridge.windows_console import takeover_options

    from .registry import process as bridge_env
    from .release_layout import forward

    forward("cg_profile")
    _ensure_streams()
    if os.name != "nt":
        print("cg_profile requires Windows and PowerShell 7.5+.", file=sys.stderr)
        return 2
    from .distribution import resource
    from .install_mcp import launcher_command

    args, extra = sys.argv[1:], {"CG_PROFILE_BRIDGE": launcher_command()}
    if "--" in args:
        # pwsh -File refuses "--" and reads the dashes behind it as its own parameters.
        at = args.index("--")
        args, extra["CG_PROFILE_RUN"] = args[:at], json.dumps(args[at + 1 :])
    command = ["pwsh", "-NoProfile", "-File", str(resource("cg_profile.ps1")), *args]
    try:
        return subprocess.call(command, env=dict(bridge_env.copy(), **extra), **takeover_options())
    except FileNotFoundError:
        print("Install PowerShell 7.5+ and put pwsh on PATH.", file=sys.stderr)
        return 2


def run() -> None:
    """Console-script and `-m` entry: UTF-8 streams, Git Bash path conversion, then the CLI."""
    from .login_entry import hand_over

    if (result := hand_over(sys.argv[1:])) is not None:
        raise SystemExit(result)
    from .lease_space import warn_command

    warn_command(sys.argv[1:])
    from pathlib import Path

    from .release_layout import forward

    forward("dot_bridge")
    if sys.argv[1:2] == ["_move-profile-data"] and len(sys.argv) == 5:
        from .errors import BridgeError
        from .podssh_pool import move_profile

        try:
            move_profile(*map(Path, sys.argv[2:]))
        except BridgeError as exc:
            print(str(exc))  # Read by the profile manager.
            raise SystemExit(1) from None
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(f"Could not move the profile data: {exc}. Check the source and recovery folders before retrying.")
            raise SystemExit(1) from None
        raise SystemExit(0)
    if sys.argv[1:2] == ["_lease-timer"]:  # From the timer of the program before an update (compute_maintenance).
        from .compute_maintenance import look_again

        look_again(Path(sys.argv[2]))
        raise SystemExit(0)
    _ensure_streams()
    try:
        # The local overview does not need the HTTP server or MCP runtime.
        args = sys.argv[1:]
        if "serve" in args and Path(sys.argv[0]).stem.lower() not in ("dot_executor", "dot-executor"):
            from .gateway_restart import quick

            if (result := quick(args)) is not None:
                raise SystemExit(result)
        if "mcp" in args and Path(sys.argv[0]).stem.lower() not in ("dot_executor", "dot-executor"):
            from .mcp_front import quick

            if (result := quick(args)) is not None:
                raise SystemExit(result)
        if "events" in args and Path(sys.argv[0]).stem.lower() not in ("dot_executor", "dot-executor"):
            from .events import quick

            if (result := quick(args)) is not None:
                raise SystemExit(result)
        if "status" in args and Path(sys.argv[0]).stem.lower() not in ("dot_executor", "dot-executor"):
            from .status import quick_status

            if (result := quick_status(args)) is not None:
                raise SystemExit(result)
        if "compute" in args and Path(sys.argv[0]).stem.lower() not in ("dot_executor", "dot-executor"):
            from .compute_dial import quick

            if (result := quick(args)) is not None:
                raise SystemExit(result)
        from .cli import _build_parser, main, supervised_serve
        from .errors import ValidationError
        from .msys_paths import maybe_convert
        from .status import cli_failure, step_after, wants_json
    except Exception:
        import traceback
        from datetime import UTC, datetime

        sys.stderr.write(
            f"{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ} dot_bridge could not start "
            f"(run `uv sync --frozen` in scripts/dot_bridge, or use a launcher):\n{traceback.format_exc()}"
        )
        sys.stderr.flush()
        raise SystemExit(2) from None
    try:
        sys.argv[1:] = maybe_convert(sys.argv[1:], lambda: _build_parser(json_errors=True))
    except ValidationError as exc:
        if wants_json(sys.argv[1:]):
            import json

            print(json.dumps(cli_failure(exc, next=step_after(exc, "dot_bridge"))), flush=True)
        else:
            sys.stderr.write(f"dot_bridge: {exc}\n")
        raise SystemExit(2) from None
    args = sys.argv[1:]
    if (
        "--test-faults" in args
        or ("gateway" in args and "status" in args)
        or ("serve" in args and {"-h", "--help"}.intersection(args))
    ) and Path(sys.argv[0]).stem.lower() not in ("dot_executor", "dot-executor"):
        from .faults import entry

        raise SystemExit(entry(args, _build_parser(json_errors=wants_json(args)), main))
    with supervised_serve():
        raise SystemExit(main())


if __name__ == "__main__":
    run()
