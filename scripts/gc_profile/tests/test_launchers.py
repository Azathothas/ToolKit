"""The launchers for real (C3, B7, B11, D2, D5), with a stand-in `uv` first on PATH.

The stand-in fails `sync` (as when a running gc_profile holds files), answers
`sync --check` with FAKE_UV_CHECK's exit code (default 1: the installed packages
differ from uv.lock), records every call in a marker file, and for `run` either
records the stdin it was handed (FAKE_UV_STDIN) or its arguments (FAKE_UV_ARGV),
or runs `python -m gcprofile ...` from this checkout.
Every launch gets an environment built here (PATH, GC_PROFILES_CONFIG, HOME,
USERPROFILE all inside tmp_path), passed with env=, and every test checks the
marker before trusting a result: a real uv must never run against the real
profiles. Each launcher is tested with every shell found on this machine,
including the sh launcher under Git for Windows' sh (how Git Bash users and
scripts run it on Windows), whose MSYS branch only runs there.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NOTE = "café 中文"  # survives neither cp437/cp1252 decoding nor 5.1's ASCII $OutputEncoding
CODE = "print('café 中文')\nx = 1\n".encode()  # LF only, no trailing CRLF: byte-exact or not at all

FAKE_UV = r'''
import json, os, subprocess, sys
args = sys.argv[1:]
check = args[:1] == ["sync"] and "--check" in args
with open(os.environ["FAKE_UV_MARKER"], "a", encoding="utf-8") as f:
    f.write(("check" if check else " ".join(args[:1])) + "\n")
if check:  # only the dependencies, as locked: the project's own editable reinstall does not count
    assert {"--frozen", "--no-install-project", "--inexact"} <= set(args), args
    sys.exit(int(os.environ.get("FAKE_UV_CHECK", "1")))
if args[:1] == ["sync"]:
    sys.exit(1)
rest = args[args.index("-m") + 2:]
if os.environ.get("FAKE_UV_ARGV"):  # record what `uv run` was given
    with open(os.environ["FAKE_UV_ARGV"], "w", encoding="utf-8") as f:
        json.dump(args, f)
    sys.exit(0)
if os.environ.get("FAKE_UV_STDIN"):  # record what the launcher handed on, byte for byte
    with open(os.environ["FAKE_UV_STDIN"], "wb") as f:
        f.write(sys.stdin.buffer.read())
    sys.exit(0)
sys.exit(subprocess.call([sys.executable, "-m", "gcprofile", *rest]))
'''

POWERSHELLS = [shell for shell in ("pwsh", "powershell") if shutil.which(shell)
               and (shell == "pwsh" or sys.platform == "win32")]


class Sandbox:
    def __init__(self, root: Path):
        self.root = root
        self.marker = root / "uv-calls.txt"
        self.env = {}

    def calls(self) -> list[str]:
        return self.marker.read_text(encoding="utf-8").split() if self.marker.exists() else []

    def launch(self, argv: list[str], *, stdin=subprocess.DEVNULL, **env) -> subprocess.CompletedProcess:
        result = subprocess.run(argv, capture_output=True, stdin=stdin, timeout=120, env={**self.env, **env},
                                cwd=self.root)  # with USERPROFILE moved, 5.1 caches modules under the cwd
        assert "run" in self.calls(), f"the stand-in uv never ran: {result.stderr.decode(errors='replace')}"
        return result


@pytest.fixture
def sandbox(tmp_path):
    box = Sandbox(tmp_path)
    bin_dir, home = tmp_path / "bin", tmp_path / "home"
    bin_dir.mkdir()
    home.mkdir()
    (bin_dir / "fake_uv.py").write_text(FAKE_UV, encoding="utf-8")
    if sys.platform == "win32":
        (bin_dir / "uv.cmd").write_bytes(f'@"{sys.executable}" "%~dp0fake_uv.py" %*\r\n'.encode())
    # What a POSIX sh finds, Git for Windows' sh included (MSYS runs a file with a #! line). Absolute
    # paths: under the launcher's MSYS2_ARG_CONV_EXCL a /tmp/... argument would reach Python unconverted.
    script = bin_dir / "uv"
    script.write_bytes(f'#!/bin/sh\nexec "{Path(sys.executable).as_posix()}" "{(bin_dir / "fake_uv.py").as_posix()}" '
                       '"$@"\n'.encode())
    script.chmod(0o755)
    config = tmp_path / "gc_profiles.json"
    config.write_text(json.dumps({"version": 1, "default": "p1", "settings": {},
                                  "profiles": {"p1": {"email": "p1@example.com", "notes": NOTE}}}),
                      encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GC_PROFILE", "UV_", "VIRTUAL_ENV"))}
    # No real uv anywhere on PATH: the launchers prefer uv.exe over a shim (K18), so one later on PATH would win.
    env.update(PATH=str(bin_dir) + os.pathsep + without_uv(os.environ["PATH"]), PYTHONPATH=str(ROOT / "src"),
               GC_PROFILES_CONFIG=str(config), HOME=str(home), USERPROFILE=str(home),
               FAKE_UV_MARKER=str(box.marker), NO_COLOR="1")
    box.env = env
    return box


def without_uv(path: str) -> str:
    """PATH without any directory that holds a uv (uv.exe, a uv.cmd shim, a POSIX uv)."""
    names = ("uv", "uv.exe", "uv.cmd", "uv.bat")
    return os.pathsep.join(d for d in path.split(os.pathsep) if d and not any((Path(d) / n).is_file() for n in names))


def powershell(shell: str) -> list[str]:
    return [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "gc_profile.ps1")]


def git_sh() -> str | None:
    """Git for Windows' sh.exe (beside the git on PATH), never WSL's bash.exe."""
    git = shutil.which("git")
    if sys.platform != "win32" or not git:
        return None
    for parent in list(Path(git).resolve().parents)[:3]:
        if (parent / "bin" / "sh.exe").is_file():
            return str(parent / "bin" / "sh.exe")
    return None


def launchers() -> list[list[str]]:
    found = [powershell(shell) for shell in POWERSHELLS]
    if sys.platform == "win32":
        found.append(["cmd.exe", "/d", "/c", str(ROOT / "gc_profile.cmd")])
        if git_sh():
            found.append([git_sh(), str(ROOT / "gc_profile")])
    else:
        found.append(["sh", str(ROOT / "gc_profile")])
    return found


def ids(argv):
    return Path(argv[0]).stem + "-" + Path(argv[-1]).name


@pytest.mark.parametrize("launcher", launchers(), ids=ids)
def test_a_failed_sync_is_reported_and_the_installed_version_runs(sandbox, launcher):  # B7, B11
    """The sync failed and the installed packages are not what uv.lock asks for: say so, -q or not."""
    result = sandbox.launch([*launcher, "version", "--json"])
    assert result.returncode == 0 and json.loads(result.stdout)["ok"] is True
    assert json.loads(result.stderr.decode().strip().splitlines()[0])["event"] == "env_sync_failed"
    result = sandbox.launch([*launcher, "-q", "version"])
    assert result.returncode == 0 and b"gc_profile: warning: could not install" in result.stderr
    assert sandbox.calls() == ["sync", "check", "run", "sync", "check", "run"]


@pytest.mark.parametrize("launcher", launchers(), ids=ids)
def test_a_failed_sync_that_changes_nothing_that_runs_is_quiet(sandbox, launcher):  # V1
    """The sync failed (files in use), yet every locked package is installed: nothing to report."""
    result = sandbox.launch([*launcher, "-q", "version", "--json"], FAKE_UV_CHECK="0")
    assert result.returncode == 0 and json.loads(result.stdout)["ok"] is True
    assert b"env_sync_failed" not in result.stderr and b"warning" not in result.stderr, result.stderr
    assert sandbox.calls() == ["sync", "check", "run"]


@pytest.mark.parametrize("shell", POWERSHELLS)
def test_powershell_keeps_non_ascii_in_what_it_captures_and_pipes(sandbox, shell):  # C3
    driver = sandbox.root / "drive.ps1"
    driver.write_text(r'''param($launcher, $note, $stdinFile)
$before = [Console]::OutputEncoding.WebName
$j = & $launcher show p1 --json 2>$null | ConvertFrom-Json
$human = (& $launcher show p1 2>$null) -join "`n"
$env:FAKE_UV_STDIN = $stdinFile
$note | & $launcher exec -f - 2>$null
Remove-Item Env:FAKE_UV_STDIN
[Console]::Out.Write("json=$($j.notes -eq $note) human=$($human.Contains($note)) restored=$($before -eq [Console]::OutputEncoding.WebName)")
''', encoding="ascii")
    note = "".join(f"$([char]0x{ord(c):x})" for c in NOTE)
    stdin_file = sandbox.root / "stdin.bin"
    result = sandbox.launch([shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
                             f'& "{driver}" "{ROOT / "gc_profile.ps1"}" "{note}" "{stdin_file}"'])
    assert result.stdout.decode().strip() == "json=True human=True restored=True", result.stderr.decode()
    assert stdin_file.read_bytes().rstrip(b"\r\n") == NOTE.encode("utf-8")


@pytest.mark.parametrize("piped", [False, True], ids=["file", "pipe"])
@pytest.mark.parametrize("launcher", launchers(), ids=ids)
def test_a_redirected_stdin_reaches_gc_profile_byte_for_byte(sandbox, launcher, piped):  # D2, D5
    """`pwsh -File gc_profile.ps1 exec --file=- < x.py`, or a subprocess with a pipe for stdin.

    --file=- because Windows PowerShell 5.1 refuses a lone `-` argument to -File.
    """
    source, received = sandbox.root / "code.py", sandbox.root / "received.bin"
    source.write_bytes(CODE)
    argv = [*launcher, "exec", "--file=-"]
    if piped:
        sandbox.env["FAKE_UV_STDIN"] = str(received)
        result = subprocess.run(argv, input=CODE, capture_output=True, timeout=120, env=sandbox.env,
                                cwd=sandbox.root)
        assert "run" in sandbox.calls(), result.stderr.decode(errors="replace")
    else:
        with source.open("rb") as stdin:
            result = sandbox.launch(argv, stdin=stdin, FAKE_UV_STDIN=str(received))
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert received.read_bytes() == CODE


@pytest.mark.parametrize("shell", POWERSHELLS)
def test_a_stdin_that_never_closes_does_not_hold_up_a_command(sandbox, shell):  # D2
    """An agent's subprocess often has a stdin pipe it never closes; only -f - may read it."""
    proc = subprocess.Popen([*powershell(shell), "version"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=sandbox.env, cwd=sandbox.root)
    try:
        code = proc.wait(timeout=60)
    finally:
        proc.kill()
        proc.communicate()
    assert code == 0 and "run" in sandbox.calls()


@pytest.mark.parametrize("launcher", [argv for argv in launchers() if argv[-1].endswith("gc_profile")], ids=ids)
def test_the_sh_launcher_hands_runtime_paths_on_untouched(sandbox, launcher):  # F4
    """Under Git Bash, MSYS would rewrite /content/x into C:/Program Files/Git/content/x; the project
    path, on the other hand, must reach a Windows uv as a Windows path."""
    recorded = sandbox.root / "argv.json"
    result = sandbox.launch([*launcher, "sh", "dev", "--", "ls", "/content/x"], FAKE_UV_ARGV=str(recorded))
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    args = json.loads(recorded.read_text(encoding="utf-8"))
    assert args[args.index("-m") + 1:] == ["gcprofile", "sh", "dev", "--", "ls", "/content/x"]
    assert Path(args[args.index("--project") + 1]).resolve() == ROOT.resolve()


@pytest.mark.parametrize("launcher", [argv for argv in launchers() if argv[-1].endswith("gc_profile")], ids=ids)
def test_the_sh_launcher_has_local_paths_converted(sandbox, launcher):  # H4
    """Git Bash hands `--config /c/Users/me/x.json` (or a `~` it expanded) on unconverted; gc_profile itself
    gives such a local path its Windows form (elsewhere the path is used as it is)."""
    config = Path(sandbox.env["GC_PROFILES_CONFIG"])
    given = f"/{config.drive[0].lower()}{config.as_posix()[2:]}" if git_sh() else str(config)
    result = sandbox.launch([*launcher, "--config", given, "list", "--json"],
                            GC_PROFILES_CONFIG=str(sandbox.root / "missing.json"))
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert [p["name"] for p in json.loads(result.stdout)["profiles"]] == ["p1"]


# ---- J2: Legacy argument passing keeps embedded quotes ------------------------------------------------------

ARGS_THAT_NEED_QUOTING = ['print("hi")', 'echo "a b"', "", "C:\\a b\\", 'x\\"y', "plain", "a\\\\b", "two  spaces",
                          'tail\\', '"', "-c", "--json"]


def _distlib_launcher() -> Path | None:
    """distlib's console launcher (t64.exe, shipped in pip): a real .exe that runs the script appended to it."""
    for root in {Path(sys.base_prefix), Path(getattr(sys, "_base_executable", sys.executable)).parent}:
        for candidate in root.glob("Lib/site-packages/pip/_vendor/distlib/t64.exe"):
            return candidate
    return None


@pytest.fixture
def exe_uv(sandbox):
    """A real uv.exe stand-in (first on PATH, no uv.cmd beside it) that records the argv it was given.

    It is distlib's launcher with FAKE_UV appended: the launcher hands its command line on verbatim to
    the base interpreter, which parses it as uv.exe would (the MSVC rules). It also writes FAKE_UV_EXE.
    """
    import io
    import zipfile

    if sys.platform != "win32" or _distlib_launcher() is None:
        pytest.skip("needs Windows and distlib's t64.exe (from pip)")
    exe_dir = sandbox.root / "exe"
    exe_dir.mkdir()
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        archive.writestr("__main__.py", 'import os\nopen(os.environ["FAKE_UV_EXE"], "a").write("exe\\n")\n' + FAKE_UV)
    python = getattr(sys, "_base_executable", sys.executable)
    (exe_dir / "uv.exe").write_bytes(_distlib_launcher().read_bytes() + f'#!"{python}"\r\n'.encode()
                                     + payload.getvalue())
    path = [p for p in sandbox.env["PATH"].split(os.pathsep) if Path(p) != sandbox.root / "bin"]
    sandbox.env.update(PATH=os.pathsep.join([str(exe_dir), *path]), FAKE_UV_EXE=str(sandbox.root / "exe-calls.txt"))
    return sandbox


@pytest.mark.parametrize("shell, passing", [(s, m) for s in POWERSHELLS for m in ("default", "Legacy", "Standard")
                                            if s == "pwsh" or m == "default"])
def test_powershell_hands_quotes_and_empty_arguments_to_uv_intact(exe_uv, shell, passing):  # J2
    """Windows PowerShell 5.1 (and pwsh in Legacy mode) would hand 'print("hi")' to uv.exe as print(hi),
    'echo "a b"' as two words, and drop ''."""
    driver, given, recorded = exe_uv.root / "drive.ps1", exe_uv.root / "args.json", exe_uv.root / "argv.json"
    driver.write_text("param($launcher, $argsFile, $mode)\n"
                      "if ($mode -ne 'default') { $PSNativeCommandArgumentPassing = $mode }\n"
                      "$a = Get-Content -Raw -Encoding UTF8 $argsFile | ConvertFrom-Json\n"
                      "& $launcher @a\n"
                      "exit $LASTEXITCODE\n", encoding="ascii")
    words = ["exec", "dev", "--", *ARGS_THAT_NEED_QUOTING]
    given.write_text(json.dumps(words), encoding="ascii")
    result = exe_uv.launch([shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(driver),
                            str(ROOT / "gc_profile.ps1"), str(given), passing], FAKE_UV_ARGV=str(recorded))
    assert (exe_uv.root / "exe-calls.txt").read_text().split() == ["exe", "exe", "exe"]  # sync, check, run: the exe
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    args = json.loads(recorded.read_text(encoding="utf-8"))
    assert args[args.index("-m") + 2:] == words


# ---- K2: an unquoted a,b (a PowerShell array) reaches gc_profile as a,b ---------------------------------------

@pytest.mark.parametrize("shell, passing", [(s, m) for s in POWERSHELLS for m in ("default", "Legacy", "Standard")
                                            if s == "pwsh" or m == "default"])
def test_powershell_keeps_a_comma_list_one_argument(exe_uv, shell, passing):  # K2
    """pwsh 7.3+ would hand `--profiles a,b` to uv as `--profiles a b`; 5.1 and Legacy as `--profiles "a b"`."""
    driver, recorded = exe_uv.root / "drive.ps1", exe_uv.root / "argv.json"
    driver.write_text("param($launcher, $mode)\n"
                      "if ($mode -ne 'default') { $PSNativeCommandArgumentPassing = $mode }\n"
                      "& $launcher up dev --profiles a,b --label k=v,w --tag tag:x,tag:y 'c,d' -q\n"
                      "exit $LASTEXITCODE\n", encoding="ascii")
    result = exe_uv.launch([shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(driver),
                            str(ROOT / "gc_profile.ps1"), passing], FAKE_UV_ARGV=str(recorded))
    assert (exe_uv.root / "exe-calls.txt").read_text().split() == ["exe", "exe", "exe"]
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    args = json.loads(recorded.read_text(encoding="utf-8"))
    assert args[args.index("-m") + 2:] == ["up", "dev", "--profiles", "a,b", "--label", "k=v,w", "--tag",
                                           "tag:x,tag:y", "c,d", "-q"]


# ---- K18: uv.exe, never a batch shim, whenever there is one ---------------------------------------------------

def _drive_with_args(box, shell: str, words: list[str], **env) -> subprocess.CompletedProcess:
    driver, given = box.root / "drive.ps1", box.root / "args.json"
    driver.write_text("param($launcher, $argsFile)\n"
                      "$a = Get-Content -Raw -Encoding UTF8 $argsFile | ConvertFrom-Json\n"
                      "& $launcher @a\n"
                      "exit $LASTEXITCODE\n", encoding="ascii")
    given.write_text(json.dumps(words), encoding="ascii")
    return subprocess.run([shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(driver),
                           str(ROOT / "gc_profile.ps1"), str(given)], capture_output=True, timeout=120,
                          env={**box.env, **env}, cwd=box.root)


SPLITS_IN_CMD = ['a&b', 'x|y', 'echo "a & b"', '100%']


@pytest.mark.parametrize("shell", POWERSHELLS)
def test_powershell_prefers_uv_exe_to_a_shim_earlier_on_path(exe_uv, shell):  # K18
    """A uv.cmd first on PATH (scoop, a wrapper) and uv.exe later: the launcher runs uv.exe, so an argument
    with & or | reaches gc_profile whole instead of splitting cmd.exe's command line."""
    exe_uv.env["PATH"] = os.pathsep.join([str(exe_uv.root / "bin"), exe_uv.env["PATH"]])  # the shim comes first
    recorded = exe_uv.root / "argv.json"
    words = ["exec", "dev", "--", *SPLITS_IN_CMD]
    result = _drive_with_args(exe_uv, shell, words, FAKE_UV_ARGV=str(recorded))
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert (exe_uv.root / "exe-calls.txt").read_text().split() == ["exe", "exe", "exe"]
    args = json.loads(recorded.read_text(encoding="utf-8"))
    assert args[args.index("-m") + 2:] == words


@pytest.mark.parametrize("shell", POWERSHELLS)
def test_powershell_refuses_what_a_shim_alone_would_split(sandbox, shell):  # K18
    """Only a batch shim: an argument cmd.exe would act on is refused before anything runs; others pass."""
    if sys.platform != "win32":
        pytest.skip("batch shims are a Windows matter")
    recorded = sandbox.root / "argv.json"
    for word in SPLITS_IN_CMD:
        result = _drive_with_args(sandbox, shell, ["exec", "dev", "--", word], FAKE_UV_ARGV=str(recorded))
        assert result.returncode == 2, (word, result.stderr.decode(errors="replace"))
        assert b"batch shim" in result.stderr and b"uv.exe" in result.stderr
        assert sandbox.calls() == [] and not recorded.exists()  # refused before the sync, too
    result = _drive_with_args(sandbox, shell, ["exec", "dev", "--", "plain", "a b"], FAKE_UV_ARGV=str(recorded))
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    args = json.loads(recorded.read_text(encoding="utf-8"))
    assert args[args.index("-m") + 2:] == ["exec", "dev", "--", "plain", "a b"]
