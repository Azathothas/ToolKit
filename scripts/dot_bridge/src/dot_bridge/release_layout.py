# SPDX-License-Identifier: 0BSD
"""Version selection for the three public uv entry points. Standard library only."""

import os
import re
import subprocess
import sys
import tomllib
from contextlib import contextmanager, redirect_stderr
from io import StringIO
from pathlib import Path

TAG = re.compile(r"dot-bridge-v([0-9]+\.[0-9]+\.[0-9]+)")
VERSIONS = ".bridge-versions"
# <store>/<id>/tools/dot-bridge. An earlier installer put the folder in uv's tools folder with the prefix.
GENERATION = re.compile(r"(?:\.dot-bridge-install-[0-9a-f]{32}|[0-9a-f]{16}(?:[0-9a-f]{16})?)")


def publication_anchor(root):
    """The original receipt serializes installation even after publication moved the public scripts."""
    from .posix_install import anchor_for

    return anchor_for(root)


def install_root(prefix=None):
    prefix = Path(prefix or sys.prefix)
    root = prefix.parents[3] if prefix.parent.name == "tools" and prefix.parents[2].name == VERSIONS else prefix
    if os.name == "posix":
        anchor = publication_anchor(root)
        if root != anchor:
            try:
                if public_launcher(root) != public_launcher(anchor):
                    return root  # Private verification precedes binding the public receipt.
            except FileNotFoundError:
                return root
        store = anchor / ".bridge-first"
        pivot = store / "commands"
        if pivot.is_symlink():
            scripts = pivot.resolve()
            if scripts.parent.is_relative_to(store) and (scripts.parent / "uv-receipt.toml").is_file():
                public = public_launcher(anchor)
                if public.samefile(scripts / public.name):
                    return scripts.parent
    elif os.name == "nt":
        return newest_build(root)
    return root


def public_launcher(prefix):
    filename = "dot_bridge.exe" if os.name == "nt" else "dot_bridge"
    with (prefix / "uv-receipt.toml").open("rb") as stream:
        entries = tomllib.load(stream)["tool"]["entrypoints"]
    for entry in entries:
        target = Path(entry["install-path"])
        if target.is_absolute() and target.name == filename:
            return target
    raise ValueError("The uv receipt has no absolute dot_bridge launcher.")


def selected(versions):
    try:
        tag = (versions / "current").read_text().strip()
    except FileNotFoundError:
        return None
    if not TAG.fullmatch(tag):
        raise ValueError("Invalid dot_bridge version pointer.")
    return tag


def protect_scheduled_checks(root):
    """0.1.14 to 0.1.17 intercept autostart even when the caller is an already registered task.

    Use their ordinary forwarding path for these calls. The released dispatcher reads the pointer under
    its reader lease, binds the public launcher, and runs the selected interpreter. A change of selection
    needs no rewrite of a task or receipt. With no selection the first installation handles its own command.
    """
    from .fileio import atomic_write_text

    pattern = "Lib/site-packages" if os.name == "nt" else "lib/python*/site-packages"
    modules = list(root.glob(f"{pattern}/dot_bridge/release_layout.py"))
    if len(modules) != 1:
        raise ValueError("Cannot identify the first installation's scheduled check dispatcher.")
    site = modules[0].parents[1]
    if site.resolve() != site.absolute():
        raise ValueError("Cannot install the scheduled check in a linked package directory.")
    helper = site / "_dot_bridge_scheduled_selection.py"
    hook = helper.with_suffix(".pth")
    if helper.is_symlink() or hook.is_symlink():
        raise ValueError("Cannot replace a linked scheduled check.")
    source = Path(__file__).with_name("scheduled_selection.py").read_text(encoding="utf-8")
    startup = (
        "import sys; {'gateway', 'autostart', 'check'}.issubset(sys.argv[1:]) and "
        "__import__('_dot_bridge_scheduled_selection').install()\n"
    )
    for path, content in ((helper, source), (hook, startup)):
        if not path.exists() or path.read_text(encoding="utf-8") != content:
            atomic_write_text(path, content)


def has_module(versions, name):
    """The selected release can predate a command."""
    tag = selected(versions)
    pattern = "Lib/site-packages" if os.name == "nt" else "lib/python*/site-packages"
    return bool(tag) and any((versions / tag / "tools/dot-bridge").glob(f"{pattern}/dot_bridge/{name}"))


@contextmanager
def reader(folder):
    # Windows denies directory rename while a descendant is open. POSIX uses flock.
    with (folder / "lease").open("rb") as stream:
        if os.name == "posix":
            import fcntl

            fcntl.flock(stream, fcntl.LOCK_SH)
        yield stream


def reconcile_releases(versions):
    """The next ordinary launch retires unused versions and rolls back an abandoned switch."""
    try:
        if versions.resolve() != versions.parent.resolve() / VERSIONS:
            return
        current = selected(versions)
        if not any(p.name not in {current, "current"} for p in versions.iterdir()):
            return
        from .updater import recover, writer

        with writer(versions.parent):
            pending = recover(versions)
            if pending:
                import json

                print(json.dumps({"restart_pending": pending}), file=sys.stderr)
            if not any(versions.iterdir()):
                versions.rmdir()
    except (OSError, ValueError):
        # Concurrent updater or an open reader. The next launcher retries, and update reports errors.
        return


def newest_build(prefix):
    """The tool folder that the Windows installer selected last, for a program that still runs from `prefix`."""
    import json

    from .upgrade_install import EARLIER, current, publishing_build

    prefix = Path(prefix)
    if pending := publishing_build(prefix):
        return pending
    anchors = [prefix]
    if len(prefix.parents) > 2 and GENERATION.fullmatch(prefix.parts[-3]):
        name = prefix.parts[-3].removeprefix(EARLIER)
        for stage in sorted(prefix.parents[2].glob(".dot-bridge-retire-*")):
            try:
                if (
                    stage.name != ".dot-bridge-retire-" + name
                    and json.loads((stage / "plan.json").read_bytes())["old"] != name
                ):
                    continue  # A new private candidate can share the store with an unrelated retirement.
                anchors.append(Path(json.loads((stage / "owner.json").read_bytes())[0]))
            except (OSError, ValueError, LookupError, TypeError):
                continue
    for anchor in anchors:
        try:
            if anchor != prefix and (pending := publishing_build(anchor)):
                return pending
            name, folder = current(anchor)
        except (OSError, ValueError):
            continue
        # Without a name uv's own folder is selected: there was no installer, or uv installed over its generations.
        if (name or folder != prefix) and (folder / "uv-receipt.toml").is_file():
            return folder
    return prefix


def parsed(args):
    """The options as this installation knows them, or None for a command line that only a newer release knows."""
    from .cli import _build_parser

    try:
        with redirect_stderr(StringIO()):
            return _build_parser().parse_known_args(args)[0]
    except SystemExit as exc:
        if not exc.code:
            raise  # Its help or version is already on the screen.
        return None  # The selected release answers, also with the error.


def forward(name):
    root = Path(sys.prefix)
    if (
        os.name == "nt"
        and "--dry-run" not in sys.argv
        and len(root.parents) > 2
        and GENERATION.fullmatch(root.parts[-3])
    ):
        for stage in root.parents[2].glob(".dot-bridge-retire-*"):
            import json

            from .upgrade_install import install_lock, retire

            try:
                anchor = Path(json.loads((stage / "owner.json").read_bytes())[0])
                with install_lock(anchor):
                    retire(anchor, public_launcher(root).parent)
            except (OSError, ValueError):
                pass  # Another launch or installer will retry.
            break
    args = sys.argv[1:]
    if (
        os.name == "posix"
        and hasattr(sys, "_dot_bridge_first_lease")
        and "--dry-run" not in args
        and "update" not in args
    ):
        # Publication moved the commands, but the original installation still owns its version store.
        # A reader that exited while the publisher held the writer lock could not retire its release.
        reconcile_releases(publication_anchor(root) / VERSIONS)
    versions = root / VERSIONS
    if not versions.is_dir():
        return
    # Keep the updater reachable after pinning a release that predates this command.
    if name == "dot_bridge" and "autostart" in args and "gateway" in args:
        options = parsed(args)
        if options and options.command == "gateway" and options.action == "autostart":
            # This installation keeps the registration, also when another release is selected or selected no more.
            # Only the scheduled check starts a gateway, so the selected release answers it.
            if "--dry-run" not in args:
                reconcile_releases(versions)
            if options.registration != "check" or not has_module(versions, "autostart.py"):
                return
    if name == "dot_bridge" and "update" in args:
        options = parsed(args)
        if options and options.command == "update":
            if (versions / "previous").exists() or not has_module(versions, "updater.py"):
                return
            from . import __version__
            from .distribution import build_commit
            from .updater import number

            active = selected(versions)
            if active and number(active) < (0, 2, 3):
                return  # Earlier updaters require Git even to preview a new release.

            # An older updater treats the base version number as proof it is the published tag.
            # Keep the base updater for that pin, including a repeat after it selected the real release.
            base_tag = f"dot-bridge-v{__version__}"
            if os.name == "nt" and active and number(active) <= number(base_tag):
                from .upgrade_install import publishing_build

                if publishing_build(root) == root:
                    return  # A pinned updater may reject the mixed public receipt or omit its preview.
            if (options.to or active) == base_tag and build_commit():
                return
    if os.name == "posix" and "doctor" in args and not has_module(versions, "posix_install.py"):
        from .posix_install import staging_advice

        notices = staging_advice(root)
        if notices and (options := parsed(args)) and options.command == "doctor":
            for notice in notices:
                print(notice, file=sys.stderr)  # Keep the pinned doctor's own output and exit code.
    if "--dry-run" not in args and "update" not in args:
        reconcile_releases(versions)
    for _ in range(3):
        tag = selected(versions)
        if tag is None:
            return
        folder = versions / tag
        try:
            with reader(folder):
                if selected(versions) != tag:
                    continue
                # The 0.2.1 restart client holds the lock its candidate needs to save a pool.
                # The base can request the handoff; the supervisor still loads the selected worker.
                if name == "dot_bridge" and tag == "dot-bridge-v0.2.1" and "--graceful" in args and "restart" in args:
                    options = parsed(args)
                    if options and options.command == "gateway" and options.action == "restart" and options.graceful:
                        return
                prefix = folder / "tools/dot-bridge"
                python = prefix / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
                code = subprocess.call([python, "-I", __file__, name, public_launcher(versions.parent), *args])
            if "--dry-run" not in args and selected(versions) != tag:
                reconcile_releases(versions)
            raise SystemExit(code)
        except FileNotFoundError:
            if selected(versions) == tag:
                raise
    raise SystemExit("The selected release changed during startup. Retry the command.")


if __name__ == "__main__":
    # This file runs under the selected interpreter. Bind the stable command before
    # its CLI, MCP writers or PowerShell profile launcher import installed_command.
    from dot_bridge import distribution

    entry = sys.argv.pop(1)
    public = Path(sys.argv.pop(1))
    distribution.installed_command = lambda: public
    sys.argv[0] = str(public.with_stem(entry))
    from dot_bridge.__main__ import cg_profile, run

    raise SystemExit(cg_profile() if entry == "cg_profile" else run())
