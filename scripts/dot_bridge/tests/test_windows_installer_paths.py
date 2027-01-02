# SPDX-License-Identifier: 0BSD
"""The Windows installer with a user name outside ASCII, and after a direct uv installation over its generations."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import test_h6_update
from test_install_layout import ROOT, ask, folders, install, update, windows

from dot_bridge import updater, upgrade_install
from dot_bridge.release_layout import newest_build

layout = test_h6_update.layout
# The first name is in the code page of Western Europe, but not at the same place in the one of the console.
NAMES = ["J\u00fcrgen M\u00fcller", "\u0141ukasz \u5c71\u7530"]


def uv_installs(root, bins, content):
    """What `uv tool install --force` writes: its own folder again, and the public commands."""
    (root / "Scripts").mkdir(exist_ok=True)
    (root / "Scripts/dot_bridge.exe").write_bytes(content)
    for name in upgrade_install.NAMES:
        (bins / name).unlink()
        (bins / name).write_bytes(content)


def test_a_direct_uv_installation_wins_over_the_generations(layout, tmp_path, monkeypatch):
    root, bins = layout
    (tmp_path / "local").mkdir()
    monkeypatch.setattr(upgrade_install, "folder_busy", lambda *_: [])
    uv_installs(root, bins, b"first")
    update(root, bins, install, lambda *_: None)
    name, folder = upgrade_install.current(root)
    assert name
    uv_installs(root, bins, b"by uv")
    assert upgrade_install.current(root) == ("", root)
    assert newest_build(folder) == root  # The gateway and the lease timer look here for the version after them.

    upgrade_install.adopt(root, bins)
    upgrade_install.adopt(root, bins)
    assert not (root.parent / ".dot-bridge-active").exists()
    # The generations retire after their grace period, and never the folder that uv has filled again.
    assert upgrade_install.retire(root, bins) and folder.exists()
    for marker in upgrade_install.store(root).glob(".dot-bridge-retire-*/inactive-since"):
        marker.write_text("1")
    assert upgrade_install.retire(root, bins) == []
    assert (root / "Lib/held").read_bytes() == b"working" and not folder.exists()
    assert folders(upgrade_install.store(root)) == []
    update(root, bins, install, lambda *_: None)
    assert upgrade_install.current(root)[0] not in ("", name)


@pytest.fixture
def user(tmp_path, request, windows_installer):
    """A Windows user with this name, whose folders are all in the test."""
    home, places = tmp_path / request.param, {}
    for name, folder in dict(
        USERPROFILE="", HOME="", LOCALAPPDATA="local", APPDATA="roaming", CODEX_HOME="codex", TEMP="temp", TMP="temp"
    ).items():
        (home / folder).mkdir(parents=True, exist_ok=True)
        places[name] = str(home / folder)
    places.update(UV_OFFLINE="1", UV_CACHE_DIR=ask("uv", "cache", "dir"))
    places.update(UV_PYTHON_INSTALL_DIR=ask("uv", "python", "dir"), CLAUDE_CONFIG_DIR=str(home / "claude"))
    places.update(UV_TOOL_DIR=str(home / "tools"), UV_TOOL_BIN_DIR=str(home / "bin"))
    places["CG_PROFILES_CONFIG"] = str(home / "profiles.json")
    places["PATH"] = str(home / "bin") + os.pathsep + os.environ["PATH"]
    dropped = ("PYTHONPATH", "PYTHONHOME", "PYTHONUTF8", "PYTHONIOENCODING", "VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT")
    env = {k: v for k, v in os.environ.items() if k not in dropped} | places

    def run(*argv, expected=(0,)):
        argv = [windows_installer[0] if arg == ROOT / "install.ps1" else arg for arg in argv]
        done = subprocess.run(argv, env=env, cwd=home, capture_output=True, encoding="utf-8", errors="replace")
        assert done.returncode in expected, (argv, done.returncode, done.stdout[-1500:], done.stderr[-1500:])
        return done.stdout

    return home, run


def installer(*flags):
    shell = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File"]
    return [*shell, ROOT / "install.ps1", *flags, "-Yes"]


@windows
@pytest.mark.parametrize("user", NAMES, indirect=True, ids=["western", "other"])
def test_the_installer_reads_a_folder_outside_ascii(user):
    home, run = user
    bridge = home / "bin/dot_bridge.exe"
    run("uv", "tool", "install", "--python", sys.executable, ROOT)
    base = (home / "tools/dot-bridge/uv-receipt.toml").read_bytes()
    run(*installer("-Source", ROOT), expected=(0, 10))
    # Before, it saw no installation there, and uv replaced the folder below the programs that run.
    assert (home / "tools/.dot-bridge-active").is_file()
    assert (home / "tools/dot-bridge/uv-receipt.toml").read_bytes() == base
    assert json.loads(run(bridge, "version", "--json"))["launcher"] == str(bridge)


@windows
@pytest.mark.parametrize("user", ["user"], indirect=True)
def test_the_installer_goes_on_after_a_direct_uv_installation(user):
    home, run = user
    direct = ["uv", "tool", "install", "--force", "--python", sys.executable, ROOT]
    run(*direct)
    run(*installer("-Source", ROOT), expected=(0, 10))
    pointer = home / "tools/.dot-bridge-active"
    first = pointer.read_text(encoding="utf-8")
    run(*direct)
    run(*installer("-Source", ROOT), expected=(0, 10))
    assert pointer.read_text(encoding="utf-8") != first
    assert json.loads(run(home / "bin/dot_bridge.exe", "version", "--json"))["version"]


@windows
@pytest.mark.parametrize("beside", [False, True], ids=["alone", "beside-another-tool"])
@pytest.mark.parametrize("user", ["user"], indirect=True)
def test_the_installer_goes_on_after_a_direct_uv_removal(user, beside):
    """uv knows only the first installation. It removed the public commands of the generation after it.

    Some versions of uv also delete their whole tools folder with the last tool. Every version keeps it, and the
    pointer to the generation in it, while the folder of another tool is there."""
    home, run = user
    run("uv", "tool", "install", "--python", sys.executable, ROOT)
    run(*installer("-Source", ROOT), expected=(0, 10))
    if beside:
        (home / "tools/another-tool").mkdir()
    run("uv", "tool", "uninstall", "dot-bridge")
    bridge = home / "bin/dot_bridge.exe"
    assert not bridge.exists()
    assert not beside or (home / "tools/.dot-bridge-active").is_file()
    assert "Initial install planned" in run(*installer("-Source", ROOT, "-DryRun"))
    for _ in range(2):  # The second run retires the generation that uv left behind.
        run(*installer("-Source", ROOT), expected=(0, 10))
        assert json.loads(run(bridge, "version", "--json"))["launcher"] == str(bridge)


@windows
@pytest.mark.parametrize("user", ["user"], indirect=True)
def test_an_issue_of_doctor_does_not_look_like_a_failed_installation(user):
    """A caller got exit 5 for an old issue of doctor, the code of an installation that cannot be verified."""
    from dot_bridge.install_mcp import update_codex_provider_config

    home, run = user
    update_codex_provider_config(home / "codex", base_url="http://127.0.0.1:9/v1", set_default=True)
    for _ in range(2):  # The first installation, then its replacement.
        said = run(*installer("-Source", ROOT), expected=(13,))
        assert "Doctor found setup issues" in said or "Sign-in expired" in said
        assert "The installation is complete: " in said and "(exit 5)" in said


@windows
def test_update_installs_into_a_folder_outside_the_code_page(tmp_path):
    folder = tmp_path / NAMES[1] / "dot-bridge-v9.9.9"
    folder.parent.mkdir()
    uv = updater.find_uv() or "uv"
    updater.install_version(folder, [uv, "tool", "install", "--python", sys.executable, str(ROOT)])
    code = "import sys; print(ascii(sys._dot_bridge_lease.name))"
    assert ask(updater.python_for(folder / "tools/dot-bridge"), "-c", code) == ascii(str(folder / "lease"))


@windows
def test_the_second_of_two_installers_says_why_it_ends(layout, tmp_path):
    root, bins = layout
    program = [sys.executable, upgrade_install.__file__, "uv", root.parent, bins, "--recover", tmp_path]
    with upgrade_install.install_lock(root):
        done = subprocess.run(program, capture_output=True, text=True)
    assert done.returncode == 1 and done.stderr.startswith("Another installer of dot_bridge runs.")
    assert "Traceback" not in done.stderr and not (root.parent / ".dot-bridge-store").exists()


@windows
@pytest.mark.filterwarnings(
    "error"
)  # The path was written in a thread, whose error was only a traceback on the screen.
@pytest.mark.parametrize("name", NAMES, ids=["western", "other"])
def test_the_program_that_blocks_is_found_in_a_folder_outside_ascii(tmp_path, name):
    program = tmp_path / name / "hold.exe"
    program.parent.mkdir()
    shutil.copy2(shutil.which("ping.exe"), program)
    running = subprocess.Popen([program, "-n", "60", "127.0.0.1"], stdout=subprocess.DEVNULL)
    try:
        assert running.pid in upgrade_install.holders(program)
    finally:
        running.kill()
        running.wait()


def test_long_profile_fits_the_next_update_after_bootstrap(layout, tmp_path, monkeypatch):
    from pathlib import Path, PureWindowsPath

    root, bins = layout
    account = "u" * 45
    profile = tmp_path / account
    data = profile / "AppData/Local"
    data.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: profile))
    upgrade_install.open_store(root, bins, data)
    store = upgrade_install.store(root).relative_to(profile)
    selected = PureWindowsPath("C:/Users") / account / store / ("0" * 32) / "tools/dot-bridge"
    upgrade_install.check_windows_target(selected / ".bridge-versions/dot-bridge-v0.2.7/tools/dot-bridge")


def test_new_store_uses_short_folders_with_legacy_generation_ids(layout, tmp_path):
    root, bins = layout
    data = tmp_path / "data"
    data.mkdir()
    upgrade_install.open_store(root, bins, data)
    assert len(str(upgrade_install.store(root).relative_to(data))) <= 12


def test_windows_checks_native_library_path_in_utf16_before_install(tmp_path):
    from pathlib import PureWindowsPath

    prefix = PureWindowsPath("C:/Users/user")
    library = upgrade_install.WINDOWS_LIBRARY
    extra = 251 - len(str(prefix / "x" / library))
    prefix /= "x" * extra + "x"
    upgrade_install.check_windows_target(prefix)
    with pytest.raises(ValueError, match="252.*shorter"):
        upgrade_install.check_windows_target(prefix.with_name(prefix.name[:-1] + "\U0001f600"))


@pytest.mark.parametrize("with_plan", [False, True])
def test_reinstall_retires_only_owned_orphans_after_uv_removes_tools(layout, tmp_path, monkeypatch, with_plan):
    root, bins = layout
    data = tmp_path / "local"
    old_store = data / "DotBridge/installs/1234abcd"
    old_store.mkdir(parents=True)
    (root.parent / upgrade_install.STORE_POINTER).write_text(str(old_store), encoding="utf-8")
    upgrade_install.replace(root, bins, install, lambda *_: None)
    name, active = upgrade_install.current(root)
    site = active / "Lib/site-packages"
    site.mkdir(parents=True)
    upgrade_install.install_guard(active, root, bins)
    if not with_plan:
        shutil.rmtree(old_store / (".dot-bridge-retire-" + name))
    foreign = old_store.with_name("abcdef12") / name
    foreign.mkdir(parents=True)
    # Losing only the store pointer does not deselect a working public launcher.
    (root.parent / upgrade_install.STORE_POINTER).unlink()
    upgrade_install.open_store(root, bins, data)
    monkeypatch.setattr(upgrade_install, "folder_busy", lambda *_: [])
    upgrade_install.retire_orphans(root, bins, data)
    assert active.is_dir()
    shutil.rmtree(root.parent)
    root.mkdir(parents=True)
    uv_installs(root, bins, b"fresh")
    busy = [42]
    monkeypatch.setattr(upgrade_install, "folder_busy", lambda *_: busy)
    upgrade_install.retire_orphans(root, bins, data)
    assert active.is_dir()
    busy.clear()
    upgrade_install.retire_orphans(root, bins, data)
    upgrade_install.retire_orphans(root, bins, data)
    assert not active.exists() and foreign.is_dir()
    assert (root / "Scripts/dot_bridge.exe").read_bytes() == b"fresh"


def test_bootstrap_resolves_inbox_modules_with_an_inherited_module_path(tmp_path):
    """Start with a module path inherited through an intermediate native program."""
    shell = shutil.which("powershell.exe" if os.name == "nt" else "pwsh")
    if not shell:
        pytest.skip("needs PowerShell")
    source = (ROOT / "install.ps1").read_text(encoding="utf-8").split("function Confirm-BridgeAction")[0]
    if os.name != "nt":
        # Use the installed shell's own modules to exercise the Desktop branch on Linux.
        source = source.replace("$PSVersionTable.PSEdition -eq 'Desktop'", "$true")
    script = tmp_path / "probe.ps1"
    script.write_text(
        source.replace(
            "$ErrorActionPreference = 'Stop'", "$env:PSModulePath = $PSScriptRoot\n$ErrorActionPreference = 'Stop'"
        )
        + "\nif (($env:PSModulePath -split [IO.Path]::PathSeparator)[0] -ne [IO.Path]::Combine($PSHOME, 'Modules')) { exit 2 }"
        + "\n(Get-FileHash -LiteralPath $PSCommandPath -Algorithm SHA256).Hash\n"
        + "if (($env:PSModulePath -split [IO.Path]::PathSeparator) -notcontains $PSScriptRoot) { exit 1 }"
    )
    result = subprocess.run([shell, "-NoProfile", "-File", script], capture_output=True, text=True)
    assert result.returncode == 0 and len(result.stdout.strip()) == 64, result.stderr


def test_publication_names_windows_without_exposing_holder_numbers(monkeypatch):
    monkeypatch.setattr(upgrade_install, "owner_names", lambda _: ["editor.exe"], raising=False)
    payload = json.loads(str(upgrade_install.PublicationDeferred({"dot_bridge.exe": [314159]}, automatic=True)))
    assert "editor.exe" in payload["message"] and "dot_bridge.exe" in payload["message"]
    assert "314159" not in json.dumps(payload)


def test_standalone_installer_names_the_application_that_started_a_launcher(monkeypatch):
    monkeypatch.setitem(sys.modules, "psutil", None)
    processes = '"ProcessId","ParentProcessId","Name"\n"21","22","dot_bridge.exe"\n"22","23","editor.exe"'
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 0, processes))
    assert upgrade_install.owner_names({21}) == ["editor.exe"]


def test_version_report_identifies_the_window_while_publication_is_pending(layout, monkeypatch, capsys):
    from contextlib import nullcontext
    from dot_bridge import __main__ as entry

    root, bins = layout
    stage = root.parent / ".dot-bridge-rollback"
    stage.mkdir()
    (stage / "plan.json").write_text(json.dumps({"old": "", "new": "1" * 32, "finish": True}))
    (stage / "publishing").touch()
    (stage / "pending.json").write_text(json.dumps({"blocked": {"dot_bridge.exe": [4182]}}))
    monkeypatch.setattr(entry, "run", entry.run)
    monkeypatch.setattr(entry, "cg_profile", entry.cg_profile)
    monkeypatch.setattr(sys, "argv", [str(bins / "dot_bridge.exe"), "version", "--json"])
    monkeypatch.setattr(upgrade_install, "install_lock", lambda _: nullcontext())
    monkeypatch.setattr(upgrade_install, "recover", lambda *_, **__: None)
    monkeypatch.setattr(upgrade_install, "owner_names", lambda _: ["editor.exe"])
    monkeypatch.setattr(subprocess, "run", lambda *_, **__: subprocess.CompletedProcess([], 0, '{"version":"0.2.7"}'))
    upgrade_install.publication_guard(root, bins)
    assert entry.run() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["publication_state"] == "publication_deferred"
    assert "editor.exe" in report["publication_message"] and "dot_bridge.exe" in report["publication_message"]


@pytest.mark.parametrize(
    "finish,args",
    [
        (True, ["--help"]),
        (True, ["--dry-run"]),
        (True, []),
        (True, ["--to", "dot-bridge-v0.2.2"]),
        (False, ["--help"]),
        (False, ["--dry-run"]),
    ],
)
def test_pending_update_runs_verified_generation(layout, monkeypatch, capsys, args, finish):
    from contextlib import nullcontext
    from dot_bridge import __main__ as entry

    root, bins = layout
    stage = root.parent / ".dot-bridge-rollback"
    stage.mkdir()
    name = "1" * 32
    (stage / "plan.json").write_text(json.dumps({"old": "", "new": name, "finish": finish}))
    (stage / "publishing").touch()
    (stage / "pending.json").write_text(json.dumps({"blocked": {"dot_bridge.exe": []}}))
    monkeypatch.setattr(entry, "run", entry.run)
    monkeypatch.setattr(entry, "cg_profile", entry.cg_profile)
    monkeypatch.setattr(sys, "argv", [str(bins / "dot_bridge.exe"), "update", *args])
    monkeypatch.setattr(upgrade_install, "install_lock", lambda _: nullcontext())
    monkeypatch.setattr(upgrade_install, "recover", lambda *_, **__: None)

    def current_holders(_):
        assert "--help" not in args and (not finish or "--dry-run" not in args)
        return [22]

    monkeypatch.setattr(upgrade_install, "holders", current_holders)
    monkeypatch.setattr(upgrade_install, "owner_names", lambda ids: ["editor.exe"] if 22 in ids else [])
    calls = []
    monkeypatch.setattr(subprocess, "call", lambda command: calls.append(command) or 0)
    upgrade_install.publication_guard(root, bins)
    assert entry.run() == 0
    selected = root.parent / name / "tools/dot-bridge" if finish else root
    assert calls == [[selected / "Scripts/dot_bridge.exe", "update", *args]]
    if finish and "--help" not in args:
        # Preview reports the fresh count in the updater's result. The guard must not print a second, stale identity.
        assert ("editor.exe" in capsys.readouterr().err) == ("--dry-run" not in args)


def test_pending_launcher_requires_old_link_and_new_image(layout):
    root, bins = layout
    name = "1" * 32
    prefix = root.parent / name / "tools/dot-bridge"
    local = prefix / "Scripts/dot_bridge.exe"
    local.parent.mkdir(parents=True)
    local.write_bytes(b"verified")
    target = bins / local.name
    aside = upgrade_install.aside_dir(bins, name)
    aside.mkdir()
    os.link(target, aside / local.name)
    staged = aside / ("new-" + local.name)
    shutil.copy2(local, staged)
    stage = root.parent / ".dot-bridge-rollback"
    stage.mkdir()
    (stage / "plan.json").write_text(json.dumps({"new": name, "finish": True}))
    (stage / "owner.json").write_text(json.dumps([str(root), str(bins)]))
    (stage / "publishing").touch()
    assert upgrade_install.pending_launcher(prefix, target, local)
    staged.write_bytes(b"wrong")
    assert not upgrade_install.pending_launcher(prefix, target, local)
    shutil.copy2(local, staged)
    target.unlink()
    target.write_bytes(b"other")
    assert not upgrade_install.pending_launcher(prefix, target, local)


def test_installer_registers_the_verified_public_bin_and_keeps_private_bins_temporary():
    installer = (ROOT / "install.ps1").read_text(encoding="utf-8")
    assert installer.index('$env:PATH += ";$bin"') < installer.index("& $uv tool install")
    assert "tool update-shell" not in installer
    assert installer.index("Assert-BridgeTool\nif (!$replaced)") < installer.index("Set-BridgeUserPath\n")
    assert installer.index("& $uv tool uninstall dot-bridge") < installer.index("Set-BridgeUserPath -Remove")
    assert 'destinations["PATH"]' in installer and "os.pathsep + str(private_bin)" in installer


def test_windows_ref_resolves_to_immutable_archive_before_install():
    script = (ROOT / "install.ps1").read_text(encoding="utf-8")
    assert "git+" not in script
    assert "source, digest = resolve_archive(ref[0])" in script and "[0-9a-f]{40}" in script
    assert "archive/{commit}.zip#subdirectory=scripts/dot_bridge" in script
    assert (
        script.index("if ($DryRun)")
        < script.index("source, digest = resolve_archive(ref[0])")
        < script.index("Invoke-BridgeReplacement $Source")
    )


def test_redirected_decline_is_read_without_interactive_host(tmp_path):
    shell = shutil.which("powershell.exe" if os.name == "nt" else "pwsh")
    if not shell:
        pytest.skip("needs PowerShell")
    script = tmp_path / "confirm.ps1"
    script.write_text(
        (ROOT / "install.ps1").read_text(encoding="utf-8").split("if ($env:OS")[0]
        + "\nConfirm-BridgeAction 'Replace?'\n"
    )
    result = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", script],
        input="n\n",
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 3 and "Declined." in result.stdout


def test_user_path_edit_preserves_expansions_and_later_changes(tmp_path):
    shell = shutil.which("powershell.exe" if os.name == "nt" else "pwsh")
    if not shell:
        pytest.skip("needs PowerShell")
    source = (ROOT / "install.ps1").read_text(encoding="utf-8")
    edit = source[source.index("function Get-BridgePathEdit") : source.index("function Set-BridgeUserPath")]
    script = tmp_path / "path.ps1"
    script.write_text(
        edit
        + r"""
$ErrorActionPreference = 'Stop'
$bin = 'C:\public bin'
$env:PublicBin = $bin
if ((Get-BridgePathEdit '%PublicBin%\;other' $bin) -cne '%PublicBin%\;other') { throw 'Duplicate' }
if ((Get-BridgePathEdit '"C:/PUBLIC BIN";other' $bin) -cne '"C:/PUBLIC BIN";other') { throw 'Quoted duplicate' }
$original = '%CUSTOM%;other;;'
$installed = Get-BridgePathEdit $original $bin
if ($installed -cne "$bin;$original") { throw 'Install' }
$quoted = '"C:\unrelated;C:\public bin;more";C:\other'
if ((Get-BridgePathEdit $quoted $bin) -cne "$bin;$quoted") { throw 'False match inside quotes' }
if ((Get-BridgePathEdit "$quoted;$bin" $bin -Remove) -cne $quoted) { throw 'Edited a quoted directory' }
if ((Get-BridgePathEdit $installed $bin) -cne $installed) { throw 'Reinstall' }
if ((Get-BridgePathEdit "later;$installed" $bin -Remove) -cne "later;$original") { throw 'Removal' }
if ((Get-BridgePathEdit $bin $bin -Remove) -cne '') { throw 'Remove sole entry' }
"""
    )
    subprocess.run([shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", script], check=True)


def test_path_registration_leaves_a_directory_with_a_separator_usable_by_its_full_name(tmp_path):
    shell = shutil.which("powershell.exe" if os.name == "nt" else "pwsh")
    if not shell:
        pytest.skip("needs PowerShell")
    source = (ROOT / "install.ps1").read_text(encoding="utf-8")
    function = source[source.index("function Set-BridgeUserPath") : source.index("function Get-BridgeStore")]
    script = tmp_path / "path.ps1"
    # A public bin path containing a separator must never publish two unrelated directories.
    # Make any registry access by this branch fail even on a Windows test host.
    function = function.replace(
        "[Microsoft.Win32.Registry]::CurrentUser.CreateSubKey('Environment')", "$(throw 'unexpected registry access')"
    )
    script.write_text(function + "\n$bin = 'C:\\a;b'\n$bridge = $bin + '\\dot_bridge.exe'\nSet-BridgeUserPath\n")
    result = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", script],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "semicolon" in result.stdout and r"C:\a;b\dot_bridge.exe" in result.stdout


def test_update_fits_sixty_character_profile(layout, tmp_path, monkeypatch):
    from pathlib import Path, PureWindowsPath

    account = "\u00fc " + "x" * 58
    # Only the modeled Windows path should include the full account name.
    profile = tmp_path / "\u00fc"
    data = profile / "AppData/Local"
    data.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: profile))
    root, bins = layout
    upgrade_install.open_store(root, bins, data)
    upgrade_install.replace(root, bins, install, lambda *_: None)
    relative = upgrade_install.current(root)[1].relative_to(profile)
    nested = PureWindowsPath("C:/Users") / account / relative / ".bridge-versions/dot-bridge-v0.2.7/tools/dot-bridge"
    upgrade_install.check_windows_target(nested)


@pytest.mark.parametrize("staged", [None, b"partial"])
def test_recover_before_committing_a_lost_or_partial_launcher(layout, monkeypatch, staged):
    root, bins = layout
    original = upgrade_install.publish

    def hold(source, target, timeout=30):
        if target.name == "dot_bridge.exe":
            raise PermissionError("open")
        original(source, target)

    monkeypatch.setattr(upgrade_install, "publish", hold)
    monkeypatch.setattr(upgrade_install, "holders", lambda _: [])
    monkeypatch.setattr(upgrade_install, "start_publication_retry", lambda *_: None)
    with pytest.raises(upgrade_install.PublicationDeferred):
        upgrade_install.replace(root, bins, install, lambda *_: None, finish=True)
    stage = root.parent / ".dot-bridge-rollback"
    name = json.loads((stage / "plan.json").read_bytes())["new"]
    copy = upgrade_install.aside_dir(bins, name) / "new-dot_bridge.exe"
    if staged is None:
        copy.unlink()
    else:
        copy.write_bytes(staged)
    monkeypatch.setattr(upgrade_install, "publish", original)
    upgrade_install.recover(root, bins)
    assert all((bins / entry).read_bytes() == b"new" for entry in upgrade_install.NAMES)
    assert upgrade_install.current(root)[0] == name


@pytest.mark.parametrize("source,revision", [("release-url", "dot-bridge-v0.2.7"), ("release.whl", None)])
def test_bootstrap_can_publish_beside_an_open_package(layout, tmp_path, monkeypatch, source, revision):
    from contextlib import nullcontext

    root, bins = layout
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(upgrade_install, "install_lock", lambda *_: nullcontext())
    monkeypatch.setattr(upgrade_install, "install_candidate", lambda uv, src, dst, private, **kw: install(dst, private))
    monkeypatch.setattr(upgrade_install, "bind_candidate", lambda *_: "0.2.7")
    monkeypatch.setattr(upgrade_install, "install_guard", lambda *_: None)

    def check(folder, **kw):
        if folder == root / "Lib":
            raise PermissionError("open package")

    monkeypatch.setattr(upgrade_install, "check_handles", check)
    with (root / "Lib/held").open("rb") as old:
        upgrade_install.main("uv", root.parent, bins, source, data, revision)
        assert old.read() == b"working"
        assert all((bins / name).read_bytes() == b"new" for name in upgrade_install.NAMES)


@windows
@pytest.mark.parametrize("locked", ["receipt", "public"])
def test_bootstrap_and_cli_use_the_same_writer_range(layout, tmp_path, locked):
    root, bins = layout
    lock = updater.writer(root) if locked == "receipt" else updater.public_writer(bins)
    path = root / "uv-receipt.toml" if locked == "receipt" else bins / ".dot-bridge-public.lock"
    script = (
        (ROOT / "install.ps1")
        .read_text(encoding="utf-8")
        .split("function Open-BridgeWriter", 1)[1]
        .split("\n}\n", 1)[0]
    )
    probe = tmp_path / "lock.ps1"
    probe.write_text(
        "function Open-BridgeWriter"
        + script
        + "\n}\n$ErrorActionPreference='Stop'\n(Open-BridgeWriter $args[0] Open).Dispose()"
    )
    args = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", probe, path]
    with lock:
        done = subprocess.run(args, capture_output=True, text=True, timeout=30)
        assert done.returncode != 0 and "Another installer or update runs" in done.stderr
    subprocess.run(args, check=True, timeout=30)


@pytest.mark.parametrize("old", ["original", ""])
def test_uninstall_restores_the_callers_tool_directory(tmp_path, old):
    shell = shutil.which("powershell.exe" if os.name == "nt" else "pwsh")
    if not shell:
        pytest.skip("requires PowerShell")
    text = (ROOT / "install.ps1").read_text(encoding="utf-8")
    body = (
        "$activeRoot = Get-BridgeRoot"
        + text.split("$activeRoot = Get-BridgeRoot", 1)[1].split("$pointer = Join-Path", 1)[0]
    )
    script = tmp_path / "uninstall.ps1"
    script.write_text(body)
    probe = tmp_path / "caller.ps1"
    probe.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        "function Get-BridgeRoot { Join-Path $PSScriptRoot 'tools/dot-bridge' }\n"
        "function Invoke-TestUv { if ($env:UV_TOOL_DIR -ne (Join-Path $PSScriptRoot tools)) { throw 'wrong tool' }; $global:LASTEXITCODE = 0 }\n"
        "$uv = 'Invoke-TestUv'\n"
        f"$env:UV_TOOL_DIR = '{old}'\n"
        "& (Join-Path $PSScriptRoot 'uninstall.ps1')\n"
        f"if ([string]$env:UV_TOOL_DIR -ne '{old}') {{ throw 'tool directory changed in the caller' }}\n"
    )
    done = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-File", probe], capture_output=True, text=True, timeout=30
    )
    assert done.returncode == 0, done.stderr


def test_bootstrap_needs_no_compiler_for_zip_or_path():
    source = (ROOT / "install.ps1").read_text(encoding="utf-8").lower()
    assert "add-type" not in source and "csc.exe" not in source
    assert "[environment]::setenvironmentvariable(" in source


def test_path_notice_failure_keeps_registration_and_removal(tmp_path):
    shell = shutil.which("powershell.exe" if os.name == "nt" else "pwsh")
    if not shell:
        pytest.skip("needs PowerShell")
    source = (ROOT / "install.ps1").read_text(encoding="utf-8")
    body = source[source.index("function Get-BridgePathEdit") : source.index("function Get-BridgeStore")]
    # Replace both system calls before running the installer functions, even on Windows.
    registry = "[Microsoft.Win32.Registry]::CurrentUser.CreateSubKey('Environment')"
    assert body.count(registry) == 1
    body = body.replace(registry, "$(if ($fail) { throw 'registry unavailable' }; $store)")
    body = "\n".join(
        "throw 'notice_failure'" if "[Environment]::SetEnvironmentVariable(" in line else line
        for line in body.splitlines()
    )
    script = tmp_path / "notice.ps1"
    script.write_text(
        body
        + r"""
$ErrorActionPreference = 'Stop'
$WarningPreference = 'Stop'
$bin = 'C:\public'
class TestKey {
    [hashtable]$values = @{}
    [int]$ValueCount = 1
    [object] OpenSubKey($name, $write) { return $this }
    [string] GetValueKind($name) { return "ExpandString" }
    [object] GetValue($name) { return $this.values[$name] }
    [object] GetValue($name, $default, $options) { return $this.values[$name] }
    [void] SetValue($name, $value) { $this.values[$name] = $value }
    [void] SetValue($name, $value, $kind) { $this.values[$name] = $value }
    [void] DeleteValue($name) { $this.values.Remove($name) }
    [void] Dispose() {}
}
$store = [TestKey]::new()
Set-BridgeUserPath
if ($store.values.Path -ne $bin -or $store.values[$bin] -ne 1) { throw 'Registration lost' }
Set-BridgeUserPath -Remove
if ($store.values.Count) { throw 'Removal incomplete' }
$fail = $true
try { Set-BridgeUserPath } catch {
    if ($_.Exception.Message -notmatch 'registry unavailable') { throw }
    exit 0
}
throw 'Ignored a write failure'
""",
        encoding="utf-8",
    )
    done = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", script],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.count("notice_failure") == 2


def test_installer_resolves_selection_when_retry_just_finished(tmp_path):
    shell = shutil.which("pwsh") or shutil.which("powershell.exe")
    if not shell:
        pytest.skip("requires PowerShell")
    script = (ROOT / "install.ps1").read_text(encoding="utf-8")
    resolver = script[script.index("function Get-BridgeRoot") : script.index("function Assert-BridgeTool")]
    stage = tmp_path / ".dot-bridge-rollback"
    name = "a" * 16
    (tmp_path / name).mkdir()
    (tmp_path / ".dot-bridge-active").write_text(name)
    stage.mkdir()
    (stage / "publishing").touch()
    # The retry renames the whole stage between the marker probe and reading its plan.
    resolver = resolver.replace(
        "$plan = [IO.File]::ReadAllText", '[IO.Directory]::Move($stage, "$stage.done"); $plan = [IO.File]::ReadAllText'
    )
    probe = tmp_path / "probe.ps1"
    probe.write_text(
        "$ErrorActionPreference='Stop'\n$toolDir=$PSScriptRoot\n$script:AllowPending=$true\n"
        "function Get-BridgeStore { $toolDir }\n" + resolver + "\nGet-BridgeRoot\n"
    )
    result = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-File", probe], capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0 and Path(result.stdout.strip()) == tmp_path / name / "tools/dot-bridge"


def test_verified_local_zip_can_supersede_pending_launchers():
    script = (ROOT / "install.ps1").read_text(encoding="utf-8")
    recovery = script.split("if (Test-BridgeRollback) {", 1)[1].split("Invoke-BridgeReplacement '--recover-update'")[0]
    # Resolve-BridgeSource builds a wheel for both -Ref and a local -Source with -Sha256.
    assert "$Sha256" in recovery.split("if (!$Uninstall", 1)[1]
