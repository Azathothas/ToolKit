"""gc_profile: Google Colab as isolated per-account profiles, from one CLI.

WHAT GOES WRONG WITHOUT IT. The official `colab` CLI keeps one OAuth token in
one global keyring slot and one ~/.config/colab-cli, so signing in a second
Google account overwrites the first and their sessions mix. It prints text
only, has no compute-unit history, no keep-alive, and is unsupported on
Windows.

WHAT IT DOES. Each profile gets its own sealed grant (DPAPI on Windows) and
its own home for the official CLI; gc_profile adds JSON output for agents,
compute-unit tracking with a history, CPU runtime lifecycle with a ledger of
everything it created, keep-alive, SSH config, and a measurement harness.

Exit codes: 0 done, 1 refused or failed, 2 could not run (usage/host).
"""

from __future__ import annotations

import argparse
import contextlib
import os
import shutil
import sys
from typing import Callable

from . import CONFIG_SCHEMA, __version__
from .config import Config, config_path, data_dir, ensure_profile_layout, profile_dir, profile_home
from .errors import EXIT_CANNOT_RUN, EXIT_OK, GcError, UsageError
from .output import Output, kv, rows_error, table

HANDLERS: dict[str, Callable] = {}


def command(name: str):
    def register(function: Callable) -> Callable:
        HANDLERS[name] = function
        return function
    return register


# ---- argument parsing -------------------------------------------------------------------------

class Parser(argparse.ArgumentParser):
    def error(self, message: str):  # route argparse failures through GcError/exit 2
        raise UsageError(message, hint=f"See: {self.prog} --help")


def _globals(parser: argparse.ArgumentParser, *, root: bool) -> None:
    default = None if root else argparse.SUPPRESS
    group = parser.add_argument_group("global options")
    group.add_argument("-p", "--profile", default=default, metavar="NAME",
                       help="profile name, alias or email (default: GC_PROFILE, then the default profile)")
    group.add_argument("--json", action="store_true", default=False if root else argparse.SUPPRESS,
                       help="print exactly one JSON object on stdout")
    group.add_argument("-q", "--quiet", action="store_true", default=False if root else argparse.SUPPRESS,
                       help="no progress messages on stderr")
    group.add_argument("--config", default=default, metavar="PATH",
                       help="profiles file (default: GC_PROFILES_CONFIG or ~/.gc_profiles.json)")


def build_parser() -> Parser:
    parser = Parser(prog="gc_profile", description=__doc__.split("\n\n")[0],
                    formatter_class=argparse.RawDescriptionHelpFormatter,
                    epilog=HELP_EPILOG)
    _globals(parser, root=True)
    parser.add_argument("--version", action="version", version=f"gc_profile {__version__} (config schema {CONFIG_SCHEMA})")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND", parser_class=Parser)

    def add(name: str, help_text: str, aliases: tuple[str, ...] = ()) -> argparse.ArgumentParser:
        child = sub.add_parser(name, help=help_text, description=help_text, aliases=list(aliases))
        child.set_defaults(command=name)
        _globals(child, root=False)
        return child

    # profiles
    add("list", "list profiles, their accounts and sign-in state", ("ls",))
    p = add("show", "show one profile in full", ("info",))
    p.add_argument("name", nargs="?")
    p = add("add", "add a profile")
    p.add_argument("name")
    p.add_argument("--email", help="Google account the profile must sign in as")
    p.add_argument("--alias", action="append", default=[], help="extra name (repeatable or comma-separated)")
    p.add_argument("--notes")
    p = add("set", "change a profile's email, aliases, notes or quota project")
    p.add_argument("name")
    p.add_argument("--email")
    p.add_argument("--alias", action="append", default=[], help="add alias (repeatable or comma-separated)")
    p.add_argument("--remove-alias", action="append", default=[])
    p.add_argument("--notes")
    p.add_argument("--quota-project", help="GCP project for the public Colab API ('' clears)")
    p.add_argument("--backend", choices=("tunnel", "public", "auto", ""),
                   help="Colab API backend for this profile ('' clears; default tunnel)")
    p.add_argument("--max-runtimes", metavar="N",
                   help="runtimes `up` lets this account hold before it refuses locally (default 3, observed on "
                        "Pro; 0: no local check; '' clears); Colab's own HTTP 412 decides either way")
    p = add("remove", "remove a profile (--purge also deletes its grant and home)", ("rm",))
    p.add_argument("name")
    p.add_argument("--purge", action="store_true", help="delete the profile's directory (grant, home, logs)")
    p.add_argument("--revoke", action="store_true",
                   help="also revoke the grant at Google (see `logout --help`: this can sign gcloud out too)")
    p = add("rename", "rename a profile and move its directory")
    p.add_argument("old")
    p.add_argument("new")
    p = add("use", "make a profile the default")
    p.add_argument("name")
    p = add("import-ag", "import account names/emails/aliases from ag_profile (or --from cc)")
    p.add_argument("names", nargs="*", help="source profile names, aliases or emails (default: all)")
    p.add_argument("--from", dest="source_kind", choices=("ag", "cc"), default="ag")
    p.add_argument("--source", help="source file (default: AG_PROFILES_CONFIG or ~/.ag_profiles.json)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--default", dest="make_default", action="store_true", help="make the (first) import the default")
    p = add("path", "print a profile's directories")
    p.add_argument("name", nargs="?")

    # auth
    p = add("login", "sign the profile in to Google (browser loopback by default)")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--paste", action="store_true", help="show a URL and read the code Google displays")
    mode.add_argument("--print-url", action="store_true", help="step 1 of 2: print the URL and exit")
    mode.add_argument("--code", help="step 2 of 2: finish with the code (or the pasted URL)")
    p.add_argument("--no-browser", action="store_true", help="print the loopback URL instead of opening it")
    p.add_argument("--timeout", type=float, default=600, help="seconds to wait for the browser (default 600)")
    p.add_argument("--port", type=int, default=0, help="loopback port (default: any free port)")
    p.add_argument("--adopt-email", action="store_true", help="accept a different account and rebind the profile")
    p = add("logout", "forget the profile's Google grant")
    p.add_argument("--revoke", action="store_true",
                   help="also revoke it at Google. The OAuth client is shared with gcloud and the official CLI, "
                        "so revoking may sign this account out of those too")
    p = add("whoami", "verify the stored grant online and show the account", ("auth",))
    p.add_argument("--all", action="store_true",
                   help="every signed-in profile (the others are listed as skippedProfiles)")

    # compute units
    p = add("usage", "compute-unit balance, burn rate and runtime count")
    p.add_argument("--all", action="store_true", help="every signed-in profile")
    p.add_argument("--history", action="store_true", help="show recorded samples instead of reading live")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--no-record", action="store_true", help="do not append the reading to usage.jsonl")
    p.add_argument("--raw", action="store_true", help="include the raw server reply")

    # runtimes (implemented in runtimes.py)
    from . import runtimes

    runtimes.add_commands(add)

    # utilities
    p = add("ledger", "show the record of everything gc_profile created")
    p.add_argument("--open", action="store_true", help="only items not yet released")
    p.add_argument("--tail", type=int, default=30)
    p = add("doctor", "check the host, dependencies, profiles, grants and leftovers")
    p.add_argument("--offline", action="store_true", help="skip the live Colab check per profile")
    p.add_argument("--probe-keepalive", action="store_true",
                   help="also ping one live runtime's keep-alive route to see it answer (measured: the ping does not "
                        "count as activity)")
    add("colab", "run the official colab CLI inside the profile (everything after `colab`)")
    add("version", "print the version")
    return parser


HELP_EPILOG = """\
examples:
  gc_profile import-ag acct1-pro --default     import an ag_profile account
  gc_profile login                           sign the default profile in
  gc_profile usage --all                     compute units for every account
  gc_profile up --name dev --keepalive 20    CPU runtime, pinged every 20 min
  gc_profile ssh dev                         shell on it (official SSH)
  gc_profile exec dev -- "import os; print(os.cpu_count())"
  gc_profile down dev                        release it
  gc_profile measure run --shape highmem     probe + benchmark a runtime
  gc_profile -p acct1-pro colab -- sessions    any official CLI command, isolated

files: ~/.gc_profiles.json (profiles), ~/.gc_profiles.d/ (grants, homes, ledger)
exit codes: 0 done, 1 refused or failed, 2 could not run
"""


# ---- entry point ------------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # gc_profile.ps1's command line for uv under Legacy argument passing: already used, and it may hold
    # code or paths that a child (a keep-alive supervisor, the official CLI) has no business inheriting.
    os.environ.pop("GC_PROFILE_UV_ARGS", None)
    for stream in (sys.stdout, sys.stderr):
        try:
            # newline="\n": no \n -> \r\n on Windows, so remote output streamed by
            # exec/sh (`sh dev -- cat x.sh > x.sh`) keeps its bytes, as with ssh.
            stream.reconfigure(encoding="utf-8", errors="replace", newline="\n")
        except (AttributeError, ValueError):
            pass
    head, tail = split_argv(argv)
    env_json = os.environ.get("GC_PROFILE_JSON") == "1"
    # Only gc_profile's own words decide the output mode, never the remote code.
    out = Output(json_mode="--json" in head or env_json, quiet="-q" in head or "--quiet" in head)
    try:
        args = build_parser().parse_args(head)
        if tail is not None:
            args.tail = tail
        native_paths(args)
        if getattr(args, "config", None):
            os.environ["GC_PROFILES_CONFIG"] = os.path.abspath(os.path.expanduser(args.config))
        # A ProxyCommand's stdout is the SSH byte stream: its errors are always text on
        # stderr, where ssh shows them, even with GC_PROFILE_JSON=1 exported.
        out = Output(json_mode=(args.json or env_json) and args.command != "proxy", quiet=args.quiet)
        if not getattr(args, "command", None):
            args.command = "list"
        _interrupt_on_termination()
        code = HANDLERS[args.command](args, out)
        if out.pending is not None:
            # The answer decides the exit code; a handler that also returns
            # one would let `ok` and the exit code disagree.
            if code not in (None, EXIT_OK):
                raise RuntimeError(f"'{args.command}' returned exit code {code} after its result")
            return out.finish()
        return EXIT_OK if code is None else int(code)
    except GcError as error:
        out.discard()
        out.error(error.as_dict(), error.exit_code)
        return error.exit_code
    except KeyboardInterrupt:
        out.discard()
        out.error({"reason": "interrupted", "message": "Interrupted."}, 130)
        return 130
    except SystemExit as exit_:
        return int(exit_.code or 0) if isinstance(exit_.code, int) or exit_.code is None else EXIT_CANNOT_RUN
    except Exception as error:  # a bug: still one JSON object, still a clean exit code
        out.discard()
        if os.environ.get("GC_PROFILE_DEBUG") == "1":
            import traceback

            traceback.print_exc()
        out.error({"reason": "internal", "message": f"{type(error).__name__}: {error}",
                   "hint": "Set GC_PROFILE_DEBUG=1 for the traceback, and report it."}, 1)
        return 1


# Arguments that name a file or directory on this machine (never one on a runtime).
LOCAL_PATHS = ("config", "source", "file", "local", "out", "markdown", "dirs", "authkey_file", "api_key_file")


def native_paths(args) -> None:
    """Git Bash: the sh launcher turns MSYS's argument conversion off, since runtime paths (/content/x) must
    reach gc_profile untouched; it sets GC_PROFILE_MSYS_ARGS=1. Local paths then arrive in MSYS form
    (/c/Users/me/x, /tmp/x, a ~ the shell expanded): those, and only those, get their Windows form here."""
    if os.environ.pop("GC_PROFILE_MSYS_ARGS", None) != "1" or os.name != "nt":
        return
    for dest in LOCAL_PATHS:
        value = getattr(args, dest, None)
        if isinstance(value, str):
            setattr(args, dest, msys_path(value))
        elif isinstance(value, list):
            setattr(args, dest, [msys_path(v) for v in value])


def msys_path(value: str) -> str:
    """/c/x -> C:\\x; another MSYS path (/tmp/x) through cygpath; anything else (C:/x, x, -) unchanged."""
    import re
    import subprocess

    from .fsutil import no_window

    if not value.startswith("/") or value.startswith("//"):
        return value
    drive = re.match(r"/([A-Za-z])(?:/|$)", value)
    if drive:
        return f"{drive[1].upper()}:\\" + value[3:].replace("/", "\\")
    try:
        converted = subprocess.run(["cygpath", "-w", value], capture_output=True, text=True, timeout=10,
                                   creationflags=no_window()).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return value
    return converted or value


def _interrupt_on_termination() -> None:
    """SIGTERM/SIGHUP/SIGBREAK raise KeyboardInterrupt, so `finally` blocks run.

    Python's default SIGTERM handler exits without unwinding: an `up` killed
    by an agent's timeout would skip the code that ledgers or releases what
    it assigned. (A hard kill - SIGKILL, TerminateProcess - still runs
    nothing; the `runtime.assigning` record covers that.)
    """
    import signal

    def interrupt(*_args):
        raise KeyboardInterrupt

    for name in ("SIGTERM", "SIGHUP", "SIGBREAK"):
        if hasattr(signal, name):
            try:
                signal.signal(getattr(signal, name), interrupt)
            except (ValueError, OSError):  # not the main thread, or not allowed here
                pass


# ---- helpers ----------------------------------------------------------------------------------

_VALUE_OPTIONS = {"-p", "--profile", "--config"}
# Commands whose trailing words after `--` are remote code or another CLI's argv.
TAIL_COMMANDS = {"exec", "sh", "shell", "ssh", "colab"}


def split_argv(argv: list[str]) -> tuple[list[str], list[str] | None]:
    """Split off what belongs to the runtime or the official CLI.

    `colab`: everything after the word. `exec`/`sh`/`ssh`: everything after the
    first `--`. The head is parsed by argparse; the tail is never inspected,
    so `sh dev -- echo --json -p x` runs exactly that on the runtime.
    """
    index = _command_index(argv)
    if index is None or argv[index] not in TAIL_COMMANDS:
        return argv, None
    if argv[index] == "colab":
        tail = argv[index + 1:]
        return argv[:index + 1], tail[1:] if tail[:1] == ["--"] else tail
    try:
        separator = argv.index("--", index + 1)
    except ValueError:
        return argv, None
    return argv[:separator], argv[separator + 1:]


def _command_index(argv: list[str]) -> int | None:
    """Index of the first positional word (the command), skipping global options."""
    skip = False
    for index, word in enumerate(argv):
        if skip:
            skip = False
            continue
        if word in _VALUE_OPTIONS:
            skip = True
            continue
        if word.startswith("-"):
            continue
        return index
    return None


def _split(values: list[str]) -> list[str]:
    result: list[str] = []
    for value in values or []:
        result.extend(v.strip() for v in value.split(",") if v.strip())
    return list(dict.fromkeys(result))


def _signed_in(name: str) -> bool:
    from .secrets import SecretStore

    return SecretStore(profile_dir(name)).exists("token")


def signed_in_profiles(config: Config) -> tuple[list, list[dict]]:
    """The targets of an --all / --all-profiles sweep, and the profiles it skips.

    A sweep that reaches no profile fails: with the wrong GC_PROFILES_CONFIG
    or HOME, or after the grants were removed, "ok, nothing" would hide
    runtimes that still bill. Skipped profiles are part of the answer.
    """
    from . import ledger

    targets, skipped = [], []
    items = None
    for profile in config.all_profiles():
        if _signed_in(profile.name):
            targets.append(profile)
            continue
        # What the ledger still has open there: the sweep cannot see whether it bills.
        items = ledger.open_items() if items is None else items
        counts = {"openRuntimes": "runtime.create", "openAssigns": "runtime.assigning"}
        found = {key: n for key, event in counts.items()
                 if (n := sum(1 for i in items if i.get("event") == event and i.get("profile") == profile.name))}
        skipped.append({"profile": profile.name, "reason": "not_signed_in", **found})
    if not targets:
        raise GcError("no_signed_in_profiles",
                      f"No profile in {config_path()} is signed in"
                      + (f" ({', '.join(s['profile'] for s in skipped)} are not)." if skipped else "."),
                      hint="Sign one in (gc_profile login -p NAME), or check GC_PROFILES_CONFIG / HOME.",
                      details={"skippedProfiles": skipped})
    return targets, skipped


def print_skipped(skipped: list[dict]) -> None:
    if skipped:
        print("skipped (not signed in): " + ", ".join(s["profile"] for s in skipped), file=sys.stderr)


def unchecked_problems(skipped: list[dict]) -> list[dict]:
    """A runtime sweep's failures for skipped profiles whose ledger still has runtimes or assigns open.

    Those may bill, and the sweep could not look: `ps --all` and
    `down --all-profiles` must not report success over them.
    """
    problems = []
    for s in skipped:
        held = s.get("openRuntimes", 0) + s.get("openAssigns", 0)
        if held:
            name = s["profile"]
            problems.append({"profile": name, "error": {
                "reason": s["reason"],
                "message": f"'{name}' is not signed in, and the ledger has {held} runtime(s) or assign(s) open there "
                           "that may still bill.",
                "hint": f"gc_profile login -p {name}, then gc_profile -p {name} down --all (or ps, if Colab has "
                        "already reclaimed them)."}})
    return problems


def _account(name: str) -> dict | None:
    from .fsutil import read_json

    value = read_json(profile_dir(name) / "account.json", default=None)
    return value if isinstance(value, dict) else None


def profile_from(args) -> "Config":
    return Config.load().resolve(getattr(args, "profile", None))


# ---- profile commands -------------------------------------------------------------------------

@command("list")
def cmd_list(args, out: Output):
    config = Config.load()
    rows = []
    for profile in config.all_profiles():
        account = _account(profile.name) or {}
        rows.append({
            "name": profile.name,
            "aliases": profile.aliases,
            "email": profile.email,
            "default": profile.name == config.default,
            "signedIn": _signed_in(profile.name),
            "signedInAs": account.get("email"),
            "signedInAt": account.get("signedInAt"),
        })

    def human(data):
        if not data["profiles"]:
            print("No profiles. Add one: gc_profile add NAME --email YOU@gmail.com  or  gc_profile import-ag")
            return
        print(table([[("* " if r["default"] else "  ") + r["name"], ",".join(r["aliases"]), r["email"] or "-",
                      "yes" if r["signedIn"] else "no"] for r in data["profiles"]],
                    ["  NAME", "ALIASES", "EMAIL", "SIGNED IN"]))

    out.result({"config": str(config.path), "default": config.default, "profiles": rows}, human)


@command("show")
def cmd_show(args, out: Output):
    config = Config.load()
    profile = config.resolve(args.name or getattr(args, "profile", None))
    account = _account(profile.name)
    data = {
        "name": profile.name, "aliases": profile.aliases, "email": profile.email, "notes": profile.notes,
        "quotaProject": profile.quota_project, "backend": profile.raw.get("backend", "tunnel"),
        "maxRuntimes": profile.raw.get("maxRuntimes"),
        "keepalive": profile.keepalive,
        "default": profile.name == config.default,
        "signedIn": _signed_in(profile.name), "account": account,
        "dir": str(profile_dir(profile.name)), "home": str(profile_home(profile.name)),
    }

    def human(d):
        pairs = [("name", d["name"]), ("aliases", ", ".join(d["aliases"]) or "-"), ("email", d["email"] or "-"),
                 ("default", "yes" if d["default"] else "no"), ("signed in", "yes" if d["signedIn"] else "no")]
        if account:
            pairs += [("account", account.get("email")), ("signed in at", account.get("signedInAt"))]
        pairs += [("quota project", d["quotaProject"] or "-"), ("notes", d["notes"] or "-"),
                  ("dir", d["dir"]), ("home", d["home"])]
        print(kv(pairs))

    out.result(data, human)


@command("add")
def cmd_add(args, out: Output):
    from .config import device_name

    if device_name(args.name):
        # Checked before anything touches the disk: on Windows a path named like a device always "exists".
        raise UsageError(f"'{args.name}' is a Windows device name; its profile directory could not be made there.")
    config = Config.load()
    config.add(args.name, email=args.email, aliases=_split(args.alias), notes=args.notes)
    moved = _set_aside(args.name)
    config.save(f"add-{args.name}")
    ensure_profile_layout(args.name)
    _ledger_profile("add", args.name)
    if moved:
        out.warn(f"Data left by an earlier '{args.name}' (its grant included) was moved to {moved}.")
    out.info(f"Added profile '{args.name}'. Sign it in: gc_profile -p {args.name} login")
    out.result({"added": args.name, "default": config.default, "setAside": moved})


@command("set")
def cmd_set(args, out: Output):
    config = Config.load()
    profile = config.resolve(args.name)
    entry = config.profiles[profile.name]
    if args.email is not None:
        entry["email"] = args.email or None
        if not args.email:
            del entry["email"]
    if args.alias or args.remove_alias:
        drop = {a.casefold() for a in _split(args.remove_alias)}
        merged = [a for a in (entry.get("aliases") or []) + _split(args.alias) if a.casefold() not in drop]
        entry["aliases"] = list(dict.fromkeys(merged))
    if args.notes is not None:
        entry["notes"] = args.notes
    if args.quota_project is not None:
        if args.quota_project:
            entry["quotaProject"] = args.quota_project
        else:
            entry.pop("quotaProject", None)
    if args.backend is not None:
        if args.backend:
            entry["backend"] = args.backend
        else:
            entry.pop("backend", None)
    if getattr(args, "max_runtimes", None) is not None:
        if args.max_runtimes.strip():
            try:
                entry["maxRuntimes"] = int(args.max_runtimes)
            except ValueError:
                raise UsageError("--max-runtimes takes a whole number, 0 or more ('' clears).") from None
        else:
            entry.pop("maxRuntimes", None)
    changed = config.save(f"set-{profile.name}")
    if changed:
        _ledger_profile("set", profile.name)
    out.result({"profile": profile.name, "changed": changed, "entry": entry},
               lambda d: print(f"{d['profile']}: {'updated' if d['changed'] else 'unchanged'}"))


@command("remove")
def cmd_remove(args, out: Output):
    from . import oauth

    config = Config.load()
    profile = config.resolve(args.name)
    _refuse_if_busy(profile, "remove")
    revoked = None
    if args.revoke and _signed_in(profile.name):
        revoked = oauth.logout(profile, revoke=True)["revoked"]
    config.remove(profile.name)
    purged = False
    if args.purge and profile_dir(profile.name).exists():
        # Delete first, then save: a failed delete (a file held open on
        # Windows) leaves the profile listed rather than half-removed.
        try:
            shutil.rmtree(profile_dir(profile.name))
        except OSError as error:
            raise GcError("purge_failed", f"Could not delete {profile_dir(profile.name)}: {error}",
                          hint="Close whatever holds a file there, then retry. The profile is still listed.") from None
        purged = True
    config.save(f"remove-{profile.name}")
    _ledger_profile("remove", profile.name)
    data = {"removed": profile.name, "purged": purged, "revoked": revoked, "default": config.default}

    def human(d):
        print(f"Removed '{d['removed']}'" + (" and deleted its data." if purged else
                                             f". Its data stays in {profile_dir(profile.name)}."))
        if d["default"]:
            print(f"Default profile: {d['default']}")

    out.result(data, human)


@command("rename")
def cmd_rename(args, out: Output):
    from .config import NAME_RE, device_name
    from .secrets import SecretStore

    config = Config.load()
    profile = config.resolve(args.old)
    if not NAME_RE.match(args.new) or device_name(args.new):
        raise UsageError(f"'{args.new}' is not a valid profile name" + (" (a Windows device name)." if
                                                                         device_name(args.new) else "."))
    old_dir, new_dir = profile_dir(profile.name), profile_dir(args.new)
    if new_dir.exists():
        raise GcError("profile_dir_exists", f"{new_dir} already exists.",
                      hint="Move or delete it first; gc_profile never merges two profile directories.")
    _refuse_if_busy(profile, "rename")
    config.rename(profile.name, args.new)
    payloads: dict = {}
    if old_dir.exists():
        # Sealed secrets are bound to their directory: move, then re-seal in
        # place. The profiles file is written last, so a failed move leaves
        # everything as it was.
        old_store = SecretStore(old_dir)
        payloads = {name: old_store.get(name) for name in old_store.names()}
        try:
            old_dir.rename(new_dir)
        except OSError as error:
            raise GcError("rename_failed", f"Could not move {old_dir}: {error}",
                          hint="Close whatever holds a file there (an official CLI process?), then retry.") from None
        _reseal(new_dir, payloads)
    try:
        config.save(f"rename-{profile.name}")
    except GcError:
        if new_dir.exists() and not old_dir.exists():
            new_dir.rename(old_dir)
            _reseal(old_dir, payloads)
        raise
    _ledger_profile("rename", args.new, previous=profile.name)
    out.result({"renamed": profile.name, "to": args.new}, lambda d: print(f"Renamed '{d['renamed']}' to '{d['to']}'."))


@command("use")
def cmd_use(args, out: Output):
    config = Config.load()
    profile = config.resolve(args.name)
    config.data["default"] = profile.name
    changed = config.save(f"use-{profile.name}")
    out.result({"default": profile.name, "changed": changed},
               lambda d: print(f"Default profile: {d['default']}"))


@command("import-ag")
def cmd_import(args, out: Output):
    from . import importers

    config = Config.load()
    path = importers.source_path(args.source_kind, args.source)
    actions = importers.plan(config, importers.read_source(path), args.names or None)
    changed = False
    if not args.dry_run:
        importers.apply(config, actions, args.source_kind)
        targets = [a["target"] for a in actions if a.get("target")]
        if args.make_default and targets:
            config.data["default"] = targets[0]
        changed = config.save(f"import-{args.source_kind}")
        for target in targets:
            ensure_profile_layout(target)
        if changed:
            _ledger_profile("import", ",".join(targets))

    def human(d):
        for a in d["actions"]:
            print(f"{a['action']:>9}  {a['source']} -> {a.get('target', '-')}"
                  + (f"  {a.get('email')}" if a.get("email") else ""))
        if d["dryRun"]:
            print("(dry run: nothing written)")

    out.result({"source": str(path), "dryRun": args.dry_run, "changed": changed, "actions": actions,
                "default": config.default}, human)


@command("path")
def cmd_path(args, out: Output):
    config = Config.load()
    profile = config.resolve(args.name or getattr(args, "profile", None))
    data = {"config": str(config_path()), "data": str(data_dir()), "dir": str(profile_dir(profile.name)),
            "home": str(profile_home(profile.name))}
    out.result(data, lambda d: print(kv(list(d.items()))))


def _reseal(folder, payloads: dict) -> None:
    from .secrets import SecretStore

    store = SecretStore(folder)
    for name, value in payloads.items():
        if value is not None:
            store.put(name, value)


def _refuse_if_busy(profile, action: str) -> None:
    """A profile with live runtimes or keep-alives cannot be renamed or removed."""
    from . import keepalive
    from .runtimes import _local_sessions

    running = [s["name"] for s in keepalive.all_status(profile) if s.get("state") == "running"]
    sessions = list(_local_sessions(profile))
    if running or sessions:
        raise GcError("profile_busy",
                      f"Cannot {action} '{profile.name}' while it has runtimes {sessions} and keep-alives {running}.",
                      hint=f"Release them first: gc_profile -p {profile.name} down NAME  (see: gc_profile -p {profile.name} ps)")


def _set_aside(name: str) -> str | None:
    """Move a removed profile's leftover directory out of the way of a new one."""
    from .fsutil import stamp

    folder = profile_dir(name)
    if not folder.exists():
        return None
    target = folder.parent / ".removed" / f"{name}-{stamp()}"
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        folder.rename(target)
    except OSError as error:
        raise GcError("profile_dir_busy", f"{folder} holds an earlier profile's data and cannot be moved: {error}") from None
    return str(target)


def _ledger_profile(action: str, name: str, **extra) -> None:
    from . import ledger

    ledger.record("profile.change", action=action, profile=name, **extra)


# ---- auth -------------------------------------------------------------------------------------

@command("login")
def cmd_login(args, out: Output):
    from . import ledger, oauth

    config = Config.load()
    profile = config.resolve(getattr(args, "profile", None))
    ensure_profile_layout(profile.name)
    if args.print_url:
        url = oauth.begin_remote(profile)
        out.info(f"Open this URL, sign in as {profile.email or 'the account for ' + profile.name}, "
                 f"then run:\n  gc_profile -p {profile.name} login --code CODE")
        out.result({"profile": profile.name, "url": url, "expiresInSeconds": oauth.PENDING_TTL,
                    "next": f"gc_profile -p {profile.name} login --code CODE"}, lambda d: print(d["url"]))
        return
    if args.code:
        credentials = oauth.complete_remote(profile, args.code)
    elif args.paste:
        url = oauth.begin_remote(profile)
        out.info(f"Open this URL in any browser, sign in as {profile.email or 'the right account'}:\n\n  {url}\n")
        if not sys.stdin.isatty():
            raise GcError("not_interactive", "--paste needs a terminal to read the code from.",
                          hint="Use --print-url, then --code CODE.")
        print("Paste the authorization code: ", end="", file=sys.stderr, flush=True)
        code = sys.stdin.readline()
        credentials = oauth.complete_remote(profile, code)
    else:
        def announce(url: str) -> None:
            if out.json:
                # One JSON line on stderr so an agent can relay the URL while this waits.
                import json

                print(json.dumps({"event": "login_url", "profile": profile.name, "url": url}), file=sys.stderr, flush=True)
            else:
                out.info(f"Sign in as {profile.email or 'the account for ' + profile.name} in the browser "
                         f"(opening it now, or open this URL):\n\n  {url}\n\nWaiting for Google...")

        credentials = oauth.login_loopback(profile, announce=announce, open_browser=not args.no_browser,
                                           timeout=args.timeout, port=args.port)
    def check_unique(email: str) -> None:
        for other in config.all_profiles():
            if other.name != profile.name and other.email and other.email.casefold() == email.casefold():
                raise GcError("email_in_use", f"{email} already belongs to profile '{other.name}'. Nothing was saved.",
                              hint=f"Use that profile (gc_profile -p {other.name} ...) or change its email first.")

    account, identity = oauth.finish(profile, credentials, allow_other_email=args.adopt_email,
                                     before_save=check_unique)
    if args.adopt_email or not profile.email:
        config = Config.load()
        config.profiles[profile.name]["email"] = identity.email
        config.save(f"login-{profile.name}")
    ledger.record("auth.login", profile=profile.name, email=identity.email)
    out.result({"profile": profile.name, "account": account},
               lambda d: print(f"Signed in '{profile.name}' as {identity.email}."))


@command("logout")
def cmd_logout(args, out: Output):
    from . import ledger, oauth

    profile = profile_from(args)
    result = oauth.logout(profile, revoke=args.revoke)
    ledger.record("auth.logout", profile=profile.name, revoked=result["revoked"])
    out.result({"profile": profile.name, **result},
               lambda d: print(f"Signed out '{profile.name}'." + (" Grant revoked." if d["revoked"] else "")))


@command("whoami")
def cmd_whoami(args, out: Output):
    from . import oauth

    config = Config.load()
    targets, skipped = (signed_in_profiles(config) if args.all
                        else ([config.resolve(getattr(args, "profile", None))], []))
    rows = []
    for profile in targets:
        row = {"profile": profile.name, "expected": profile.email}
        try:
            credentials = oauth.load_credentials(profile)
            identity = oauth.userinfo(credentials)
            row.update(ok=True, email=identity.email, verified=identity.verified,
                       matches=(profile.email or identity.email).casefold() == identity.email.casefold(),
                       expiry=credentials.expiry.isoformat() + "Z" if credentials.expiry else None,
                       scopes=sorted(credentials.granted_scopes or credentials.scopes or []))
            if profile.quota_project:
                # The public API (needs a quota project) is the only place the tier is published.
                from .colab import api_for

                with api_for(profile, credentials) as api:
                    try:
                        row["subscription"] = api.public("subscription")
                    except GcError as error:
                        row["subscription"] = {"error": error.as_dict()}
        except GcError as error:
            row.update(ok=False, error=error.as_dict())
        rows.append(row)

    def human(d):
        print(table([[r["profile"], r.get("email") or "-", "yes" if r.get("ok") else "no",
                      "" if r.get("ok") else r["error"]["reason"]] for r in d["profiles"]],
                    ["PROFILE", "ACCOUNT", "OK", "PROBLEM"]))
        print_skipped(d["skippedProfiles"])

    out.result({"profiles": rows, "skippedProfiles": skipped}, human,
               error=rows_error([r for r in rows if not r.get("ok")], total=len(rows), what="profiles"))


# ---- usage ------------------------------------------------------------------------------------

def _usage_row(profile, *, record: bool, raw: bool) -> dict:
    from . import ledger, oauth
    from . import throttle
    from .colab import ColabApi

    row = {"profile": profile.name, "email": profile.email}
    try:
        credentials = oauth.load_credentials(profile)
        # The meter only exists on the tunnel API, whatever the profile's backend.
        with ColabApi(credentials, quota_project=profile.quota_project) as api:
            info = api.ccu_info()
        balance = info.get("currentBalance")
        rate = info.get("consumptionRateHourly")
        row.update(ok=True, balance=balance, ratePerHour=rate, assignments=info.get("assignmentsCount"),
                   hoursLeft=(round(balance / rate, 1) if isinstance(balance, (int, float)) and rate else None))
        extra = {k: v for k, v in info.items()
                 if k not in ("currentBalance", "consumptionRateHourly", "assignmentsCount")}
        if extra:
            row["extra"] = extra
        if raw:
            row["raw"] = info
        row["assign"] = throttle.state(profile)
        if record:
            ledger.usage_sample(profile.name, info, source="usage")
    except GcError as error:
        row.update(ok=False, error=error.as_dict())
    return row


@command("usage")
def cmd_usage(args, out: Output):
    from . import ledger

    config = Config.load()
    if args.history:
        profile = None if args.all else config.resolve(getattr(args, "profile", None)).name
        rows = ledger.usage_history(profile)
        rows = rows[-args.limit:] if args.limit > 0 else rows
        for row in rows:
            row.pop("raw", None)

        def human_history(d):
            print(table([[r["at"], r["profile"], r.get("balance"), r.get("ratePerHour"), r.get("assignments"),
                          r.get("source")] for r in d["samples"]],
                        ["AT", "PROFILE", "BALANCE", "RATE/H", "RUNTIMES", "SOURCE"]))
        out.result({"samples": rows}, human_history)
        return
    targets, skipped = (signed_in_profiles(config) if args.all
                        else ([config.resolve(getattr(args, "profile", None))], []))
    if args.all and len(targets) > 1:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=min(6, len(targets))) as pool:
            rows = list(pool.map(lambda p: _usage_row(p, record=not args.no_record, raw=args.raw), targets))
    else:
        rows = [_usage_row(p, record=not args.no_record, raw=args.raw) for p in targets]

    def human(d):
        def number(value):
            return f"{value:.2f}" if isinstance(value, (int, float)) else "-"

        print(table([[r["profile"], number(r.get("balance")), number(r.get("ratePerHour")), r.get("assignments", "-"),
                      r.get("hoursLeft") if r.get("hoursLeft") is not None else "-",
                      "" if r.get("ok") else r["error"]["reason"]] for r in d["profiles"]],
                    ["PROFILE", "BALANCE (CU)", "RATE (CU/h)", "RUNTIMES", "HOURS LEFT", "PROBLEM"]))
        print_skipped(d["skippedProfiles"])

    out.result({"profiles": rows, "skippedProfiles": skipped}, human,
               error=rows_error([r for r in rows if not r.get("ok")], total=len(rows), what="profiles"))


# ---- ledger, doctor, passthrough, version ------------------------------------------------------

@command("ledger")
def cmd_ledger(args, out: Output):
    from . import ledger

    rows = ledger.open_items() if args.open else ledger.entries()
    if not args.open and args.tail > 0:
        rows = rows[-args.tail:]

    def human(d):
        if not d["entries"]:
            print("Nothing open." if args.open else "The ledger is empty.")
            return
        for e in d["entries"]:
            rest = {k: v for k, v in e.items() if k not in ("event", "at", "host", "pid", "tool")}
            print(f"{e['at']}  {e['event']:<22} " + " ".join(f"{k}={v}" for k, v in rest.items()))

    out.result({"path": str(__import__("gcprofile.config", fromlist=["ledger_path"]).ledger_path()),
                "open": args.open, "entries": rows}, human)


@command("colab")
def cmd_colab(args, out: Output):
    """The official CLI, with what it creates put in the ledger.

    `colab new`, `colab run`, and `colab ssh` (which creates a session it
    does not find) assign outside gc_profile's own path: any session that
    appears afterwards is recorded as created, so ps, down --all and ledger
    --open see it. `new` also goes through the assign safety net, as far as it
    can without knowing the official CLI's nbh: see _colab_new. Those, and
    `exec`, are refused while the profile's sessions (and their backup) cannot
    be read: the official CLI would read them as none and write a new session
    over the file.
    """
    from . import oauth, upstream
    from .runtimes import _local_sessions, require_sessions

    profile = profile_from(args)
    tail = getattr(args, "tail", None) or []
    if not tail:
        raise UsageError("Give the official CLI's arguments after 'colab', e.g. gc_profile colab -- sessions")
    if any(word in ("-h", "--help", "version", "readme", "skill") for word in tail[:2]):
        return upstream.exec_passthrough(profile, tail)
    # Fail fast here: the official CLI would otherwise run its own sign-in,
    # which checks no email and could bind the profile to another account.
    oauth.load_credentials(profile)
    command = _colab_command_word(tail)
    if command in _MAY_ASSIGN:
        require_sessions(profile)
    with _sessions_guarded(profile):
        if command == "new":
            return _colab_new(profile, tail)
        before = {state.endpoint for state in _local_sessions(profile).values()}
        try:
            return upstream.exec_passthrough(profile, tail)
        finally:
            _ledger_new_sessions(profile, before, command or tail[0])


# The official CLI's commands that may assign a runtime (and so write a session): `new`, `run`, and `ssh`, which
# creates the session it does not find. `exec` refuses without a session in 0.8.1; it is held to the same check.
_MAY_ASSIGN = frozenset({"new", "run", "ssh", "exec"})
# The official CLI's global options that take a value (before the command word).
_COLAB_VALUE_OPTIONS = frozenset({"--auth", "--config"})


def _colab_command_word(tail: list[str]) -> str | None:
    """The official CLI's command in a pass-through's words: the first that is no global option or its value."""
    words = iter(tail)
    for word in words:
        if word == "--":
            return None
        if word.startswith("-"):
            if word in _COLAB_VALUE_OPTIONS:
                next(words, None)
            continue
        return word
    return None


@contextlib.contextmanager
def _sessions_guarded(profile):
    """The official CLI's plain store around a pass-through: it reads a damaged sessions.json as {} and writes
    that back, and it never refreshes sessions.json.bak.

    Before: a main file that is torn, blank, `{}` while the backup has sessions, or older than a differing
    backup gets the backup's sessions back. After: the backup is refreshed from a main file that parses
    (compat's backup rule: a torn or blank one never reaches it). When the sessions were readable before the
    run, what the official CLI left is its own write and is copied as it is, `{}` included: its `stop` of
    the last session must not be undone by the backup at the next read.
    """
    from .runtimes import _store

    store = _store(profile)
    readable = False
    try:
        if store.heal():
            print(f"warn: {store.path} was damaged; restored it from its backup before running colab",
                  file=sys.stderr)
        readable = store.readable()
    except (OSError, GcError):
        pass  # best effort: the official CLI runs either way
    try:
        yield
    finally:
        with contextlib.suppress(OSError, GcError):
            store.refresh_backup(after_writer=readable)


# What the official CLI prints when Colab throttles an allocation (503; a 429 surfaces as "Too Many Requests").
_THROTTLED_RE = r"Backend returned HTTP 503|Too Many Requests|\b429\b"


def _colab_new(profile, tail: list[str]) -> int:
    """`colab new`, held to the same rules as `up`.

    Under the profile's assign lock (so it cannot burst with a parallel up):
    budget, cooldown and the runtime cap first; the official CLI's own POST retries are
    turned off (a throttled POST is never repeated); afterwards a new session
    is recorded as created, and a failure as `runtime.create_failed` - which
    counts against the budget and, when the CLI reports a throttle, starts
    the cooldown. A `new` killed mid-assign is found only through the session
    the official CLI writes, if it gets that far: it uses its own nbh.
    """
    import re

    from . import ledger, throttle, upstream
    from .colab import api_for
    from .runtimes import _check_cap, _local_sessions

    with throttle.assign_lock(profile):
        throttle.check(profile)
        with api_for(profile) as api:
            _check_cap(api, profile)  # as `up` does: a POST refused at the cap still feeds the throttle
        before = {state.endpoint for state in _local_sessions(profile).values()}
        code = 1
        try:
            code, stderr = upstream.run_teeing_stderr(profile, tail, env={"COLAB_CLI_ASSIGN_RETRIES": "0"})
        finally:
            created = _ledger_new_sessions(profile, before, "new")
        if created:
            throttle.note_success(profile)
        elif code != 0:
            throttled = re.search(_THROTTLED_RE, stderr) is not None
            if throttled:
                throttle.note_throttled(profile)
            ledger.record("runtime.create_failed", profile=profile.name, purpose="colab", backend="tunnel",
                          reason="throttled" if throttled else "colab_new_failed", exitCode=code)
    return code


def _ledger_new_sessions(profile, before: set, command: str) -> list[str]:
    """Record the sessions the official CLI created; returns their endpoints."""
    from . import ledger
    from .runtimes import _local_sessions

    known = {i.get("endpoint") for i in ledger.open_items()}
    created = []
    for name, state in _local_sessions(profile).items():
        if state.endpoint in before or state.endpoint in known:
            continue
        ledger.record("runtime.create", profile=profile.name, email=profile.email, name=name,
                      endpoint=state.endpoint, key=state.endpoint, backend="tunnel", purpose="colab",
                      shape="highmem" if state.machine_shape == "HIGH_RAM" else "standard",
                      accelerator=state.accelerator, note=f"created by the official CLI (colab {command})")
        created.append(state.endpoint)
    return created


@command("version")
def cmd_version(args, out: Output):
    from importlib.metadata import version

    data = {"gc_profile": __version__, "configSchema": CONFIG_SCHEMA,
            "googleColabCli": version("google-colab-cli"), "python": sys.version.split()[0],
            "executable": sys.executable}
    out.result(data, lambda d: print(f"gc_profile {d['gc_profile']} (config schema {d['configSchema']}), "
                                     f"google-colab-cli {d['googleColabCli']}, Python {d['python']}"))


@command("doctor")
def cmd_doctor(args, out: Output):
    from . import doctor

    return doctor.run(args, out)


if __name__ == "__main__":
    raise SystemExit(main())
