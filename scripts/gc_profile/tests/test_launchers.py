"""The launchers for real (C3, B7, B11, D2, D5), with a stand-in `uv` first on PATH.

The stand-in fails `sync` (as when a running gc_profile holds files), answers
`sync --check` with FAKE_UV_CHECK's exit code (default 1: the installed packages
differ from uv.lock), records every call in a marker file, and for `run` either
records the stdin it was handed (FAKE_UV_STDIN) or its arguments (FAKE_UV_ARGV),
or runs `python ...` as the launcher asked (`-P -m gcprofile ...`, from this checkout).
Every launch gets an environment built here (PATH, GC_PROFILES_CONFIG, HOME,
USERPROFILE all inside tmp_path), passed with env=, and every test checks the
marker before trusting a result: a real uv must never run against the real
profiles. Each launcher is tested with every shell found on this machine,
including the sh launcher under Git for Windows' sh (how Git Bash users and
scripts run it on Windows), whose MSYS branch only runs there.

Nothing here outlives its test (T1): the stand-in ends itself after
FAKE_UV_TIMEOUT seconds whatever it waits for (a stdin that never closes, a
child), a launch that times out has every process under the test's directory
ended, and after each test any process whose command line names that
directory fails the test (and is ended).
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import procutil

ROOT = Path(__file__).resolve().parents[1]
OFFLINE = Path(__file__).resolve().parent / "offline"
NOTE = "caf\u00e9 \u4e2d\u6587"  # survives neither cp437/cp1252 decoding nor 5.1's ASCII $OutputEncoding
CODE = "print('caf\u00e9 \u4e2d\u6587')\nx = 1\n".encode()  # LF only, no trailing CRLF: byte-exact or not at all

FAKE_UV = r'''
import json, os, subprocess, sys, threading
# Never outlive the test: whatever this waits for (a stdin nobody closes, a child), it ends by itself.
limit = float(os.environ.get("FAKE_UV_TIMEOUT", "150"))
watchdog = threading.Timer(limit, lambda: os._exit(124))
watchdog.daemon = True
watchdog.start()
args = sys.argv[1:]
check = args[:1] == ["sync"] and "--check" in args
with open(os.environ["FAKE_UV_MARKER"], "a", encoding="utf-8") as f:
    f.write(("check" if check else " ".join(args[:1])) + "\n")
if check:  # only the dependencies, as locked: the project's own editable reinstall does not count
    assert {"--frozen", "--no-install-project", "--inexact"} <= set(args), args
    sys.exit(int(os.environ.get("FAKE_UV_CHECK", "1")))
if args[:1] == ["sync"]:
    os._exit(1)
if os.environ.get("FAKE_UV_ENV"):  # what `uv run` hands gc_profile about the sync (GC_PROFILE_ENV_SYNC_FAILED)
    with open(os.environ["FAKE_UV_ENV"], "w", encoding="utf-8") as f:
        f.write(os.environ.get("GC_PROFILE_ENV_SYNC_FAILED", "<unset>"))
if os.environ.get("FAKE_UV_ARGV"):  # record what `uv run` was given
    with open(os.environ["FAKE_UV_ARGV"], "w", encoding="utf-8") as f:
        json.dump(args, f)
    os._exit(0)
if os.environ.get("FAKE_UV_STDIN"):  # record what the launcher handed on, byte for byte
    with open(os.environ["FAKE_UV_STDIN"], "wb") as f:
        f.write(sys.stdin.buffer.read())
    os._exit(0)
# The test's own interpreter (a uv.exe stand-in runs on the base Python, which lacks gc_profile's packages).
interpreter = os.environ.get("FAKE_UV_PYTHON", sys.executable)
if os.environ.get("FAKE_UV_PROBE"):  # a Python the launcher's uv starts, in its environment: is it offline?
    python = [interpreter, "-c", os.environ["FAKE_UV_PROBE"]]
else:  # `uv run python ARGS...`: the interpreter's own options (-P) as the launcher gave them
    python = [interpreter, *args[args.index("python") + 1:]]
try:
    code = subprocess.call(python, timeout=limit - 10)
except subprocess.TimeoutExpired:
    code = 124
sys.stdout.flush()
os._exit(code)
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

    def launch(self, argv: list[str], *, stdin=subprocess.DEVNULL, cwd=None, **env) -> subprocess.CompletedProcess:
        result = bounded(argv, self.root, capture_output=True, stdin=stdin, env={**self.env, **env},
                         cwd=cwd or self.root)  # with USERPROFILE moved, 5.1 caches modules under the cwd
        assert "run" in self.calls(), f"the stand-in uv never ran: {result.stderr.decode(errors='replace')}"
        return result


def bounded(argv, root: Path, *, timeout: float = 120, **kwargs) -> subprocess.CompletedProcess:
    """subprocess.run, and on a timeout every process under `root` is ended too (run() ends only its child)."""
    try:
        return subprocess.run(argv, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired:
        procutil.terminate_under(root)
        raise


@pytest.fixture(autouse=True)
def nothing_left_running(tmp_path):
    """T1: no process this test started (whose command line names its directory) may outlive it."""
    yield
    left = procutil.leftovers(tmp_path, grace=10)
    assert not left, f"left running (ended now): {left}"


@pytest.fixture
def sandbox(tmp_path):
    box = Sandbox(tmp_path)
    bin_dir, home = tmp_path / "bin", tmp_path / "home"
    bin_dir.mkdir()
    home.mkdir()
    (bin_dir / "fake_uv.py").write_text(FAKE_UV, encoding="utf-8")
    if sys.platform == "win32":
        # A shim for the shim tests (each removes uv.exe first), and uv.exe, which every launcher prefers.
        (bin_dir / "uv.cmd").write_bytes(f'@"{sys.executable}" "%~dp0fake_uv.py" %*\r\n'.encode())
        if _distlib_launcher() is not None:
            exe_stand_in(bin_dir / "uv.exe")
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
    env.update(PATH=str(bin_dir) + os.pathsep + without_uv(os.environ["PATH"]),
               PYTHONPATH=os.pathsep.join([str(OFFLINE), str(ROOT / "src")]),
               GC_PROFILES_CONFIG=str(config), HOME=str(home), USERPROFILE=str(home),
               FAKE_UV_MARKER=str(box.marker), FAKE_UV_PYTHON=sys.executable, NO_COLOR="1")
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


def _distlib_launcher() -> Path | None:
    """distlib's console launcher (t64.exe, shipped in pip): a real .exe that runs the script appended to it."""
    for root in {Path(sys.base_prefix), Path(getattr(sys, "_base_executable", sys.executable)).parent}:
        for candidate in root.glob("Lib/site-packages/pip/_vendor/distlib/t64.exe"):
            return candidate
    return None


def exe_stand_in(path: Path) -> Path:
    """FAKE_UV as a real uv.exe at `path`: distlib's launcher with FAKE_UV appended, run by the base interpreter,
    which parses its command line as uv.exe would (the MSVC rules). It also writes FAKE_UV_EXE when set."""
    import io
    import zipfile

    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        archive.writestr("__main__.py", 'import os\nif os.environ.get("FAKE_UV_EXE"):\n'
                                        '    open(os.environ["FAKE_UV_EXE"], "a").write("exe\\n")\n' + FAKE_UV)
    python = getattr(sys, "_base_executable", sys.executable)
    path.write_bytes(_distlib_launcher().read_bytes() + f'#!"{python}"\r\n'.encode() + payload.getvalue())
    return path


def launchers() -> list[list[str]]:
    found = [powershell(shell) for shell in POWERSHELLS]
    # gc_profile.cmd takes uv.exe alone (R4, round 16): it is tested with a uv.exe stand-in.
    if sys.platform == "win32" and _distlib_launcher() is not None:
        found.append(["cmd.exe", "/d", "/c", str(ROOT / "gc_profile.cmd")])
    if sys.platform == "win32":
        if git_sh():
            found.append([git_sh(), str(ROOT / "gc_profile")])
    else:
        found.append(["sh", str(ROOT / "gc_profile")])
    return found


def ids(argv):
    return Path(argv[0]).stem + "-" + Path(argv[-1]).name


@pytest.mark.parametrize("launcher", launchers(), ids=ids)
def test_a_failed_sync_is_reported_and_the_installed_version_runs(sandbox, launcher):  # B7, B11, T4
    """The sync failed and the installed packages are not what uv.lock asks for: say so, -q or not. Every launcher
    the same way (T4, round 18): a plain warning on stderr, and GC_PROFILE_ENV_SYNC_FAILED=1 for gc_profile, which
    puts it in a --json answer's `warnings` (stdout stays one JSON object, stderr has no JSON line)."""
    for env in ({}, {"GC_PROFILE_JSON": "1"}):
        result = sandbox.launch([*launcher, "version", "--json"], **env)
        data = json.loads(result.stdout)
        assert result.returncode == 0 and data["ok"] is True
        assert [w for w in data["warnings"] if w.startswith("env_sync_failed:")], data
        assert result.stderr.decode().startswith("gc_profile: warning: could not install"), result.stderr
        assert b"{" not in result.stderr
    result = sandbox.launch([*launcher, "-q", "version"])
    assert result.returncode == 0 and b"gc_profile: warning: could not install" in result.stderr
    assert sandbox.calls() == ["sync", "check", "run"] * 3


@pytest.mark.parametrize("launcher", launchers(), ids=ids)
def test_a_stale_sync_failed_variable_is_not_passed_on(sandbox, launcher):  # T4
    """A sync that went through clears a GC_PROFILE_ENV_SYNC_FAILED the caller's environment held."""
    recorded = sandbox.root / "env.txt"
    result = sandbox.launch([*launcher, "version"], FAKE_UV_CHECK="0", FAKE_UV_ENV=str(recorded),
                            FAKE_UV_ARGV=str(sandbox.root / "argv.json"), GC_PROFILE_ENV_SYNC_FAILED="1")
    assert result.returncode == 0 and recorded.read_text(encoding="utf-8") == "<unset>", result.stderr


@pytest.mark.parametrize("launcher", launchers(), ids=ids)
def test_a_failed_sync_that_changes_nothing_that_runs_is_quiet(sandbox, launcher):  # V1
    """The sync failed (files in use), yet every locked package is installed: nothing to report."""
    result = sandbox.launch([*launcher, "-q", "version", "--json"], FAKE_UV_CHECK="0")
    assert result.returncode == 0 and json.loads(result.stdout)["ok"] is True
    assert b"env_sync_failed" not in result.stderr and b"warning" not in result.stderr, result.stderr
    assert sandbox.calls() == ["sync", "check", "run"]


@pytest.mark.parametrize("codepage", [65001, 437] if sys.platform == "win32" else [None])
@pytest.mark.parametrize("shell", POWERSHELLS)
def test_powershell_keeps_non_ascii_in_what_it_captures_and_pipes(sandbox, shell, codepage):  # C3, Y2
    """Whatever the caller's console code page: under 65001, Windows PowerShell 5.1's stdin writer for a native
    command takes [Console]::InputEncoding, UTF-8 with a BOM, and sends EF BB BF first (Y2). On Windows the
    shell runs in a console of its own (no window) under `chcp CODEPAGE`, never in the one running the tests."""
    driver = sandbox.root / "drive.ps1"
    driver.write_text(r'''param($launcher, $note, $stdinFile)
$before = "$([Console]::OutputEncoding.WebName) $([Console]::InputEncoding.CodePage)"
$j = & $launcher show p1 --json 2>$null | ConvertFrom-Json
$human = (& $launcher show p1 2>$null) -join "`n"
$env:FAKE_UV_STDIN = $stdinFile
$note | & $launcher exec -f - 2>$null
Remove-Item Env:FAKE_UV_STDIN
$after = "$([Console]::OutputEncoding.WebName) $([Console]::InputEncoding.CodePage)"
[Console]::Out.Write("json=$($j.notes -eq $note) human=$($human.Contains($note)) restored=$($before -eq $after) cp=$([Console]::InputEncoding.CodePage)")
''', encoding="ascii")
    note = "".join(f"$([char]0x{ord(c):x})" for c in NOTE)
    stdin_file = sandbox.root / "stdin.bin"
    argv = [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
            f'& "{driver}" "{ROOT / "gc_profile.ps1"}" "{note}" "{stdin_file}"']
    if codepage is None:
        result = sandbox.launch(argv)
    else:
        # cmd /s /c "...": the outer quotes go and the rest runs as written (no `&` or `%` outside its quotes).
        line = f'cmd /d /s /c "chcp {codepage} >nul & {subprocess.list2cmdline(argv)}"'
        result = bounded(line, sandbox.root, capture_output=True, stdin=subprocess.DEVNULL, env=sandbox.env,
                         cwd=sandbox.root, creationflags=subprocess.CREATE_NO_WINDOW)
        assert "run" in sandbox.calls(), result.stderr.decode(errors="replace")
    said, _, cp = result.stdout.decode().strip().partition(" cp=")
    assert said == "json=True human=True restored=True", result.stderr.decode()
    assert codepage is None or cp == str(codepage)  # the code page asked for is the one it ran under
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
        result = bounded(argv, sandbox.root, input=CODE, capture_output=True, env=sandbox.env, cwd=sandbox.root)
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
        proc.stdin.close()  # the never-closing stdin closes with the test, so nothing waits on it after
        proc.communicate()
        procutil.terminate_under(sandbox.root)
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
    """Git Bash hands `--config /c/Users/user/x.json` (or a `~` it expanded) on unconverted; gc_profile itself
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


@pytest.fixture
def exe_uv(sandbox):
    """A real uv.exe stand-in (first on PATH, no uv.cmd beside it) that records the argv it was given.

    It is distlib's launcher with FAKE_UV appended: the launcher hands its command line on verbatim to
    the base interpreter, which parses it as uv.exe would (the MSVC rules). It also writes FAKE_UV_EXE.
    """
    if sys.platform != "win32" or _distlib_launcher() is None:
        pytest.skip("needs Windows and distlib's t64.exe (from pip)")
    exe_dir = sandbox.root / "exe"
    exe_dir.mkdir()
    exe_stand_in(exe_dir / "uv.exe")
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
    return bounded([shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(driver),
                    str(ROOT / "gc_profile.ps1"), str(given)], box.root, capture_output=True,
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
    (sandbox.root / "bin" / "uv.exe").unlink(missing_ok=True)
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


# ---- L1: a module planted in the working directory is never imported ------------------------------------------

@pytest.mark.parametrize("launcher", launchers(), ids=ids)
def test_a_module_planted_in_the_working_directory_is_never_imported(sandbox, launcher):  # L1
    """`python -m` puts the current directory first on sys.path: a filelock.py there would run as the user."""
    work = sandbox.root / "work"
    work.mkdir()
    marker = work / "planted-was-imported"
    (work / "filelock.py").write_text(f"open({str(marker)!r}, 'w').write('planted')\n", encoding="utf-8")
    recorded = sandbox.root / "argv.json"
    result = sandbox.launch([*launcher, "version", "--json"], cwd=work)
    assert result.returncode == 0 and json.loads(result.stdout)["ok"] is True, result.stderr.decode(errors="replace")
    assert not marker.exists()
    sandbox.launch([*launcher, "version"], cwd=work, FAKE_UV_ARGV=str(recorded))
    args = json.loads(recorded.read_text(encoding="utf-8"))
    assert args[args.index("python"):args.index("python") + 4] == ["python", "-P", "-m", "gcprofile"]


# ---- L11: what the launcher's uv starts is offline too -------------------------------------------------------

PROBE = r"""
import socket, sys
out = []
for attempt in (lambda: socket.getaddrinfo("example.invalid", 443),
                lambda: socket.create_connection(("192.0.2.1", 9), timeout=1)):
    try:
        attempt()
        out.append("reached")
    except OSError as error:
        out.append("offline" if "tests are offline" in str(error) else "other:" + type(error).__name__)
open(sys.argv[1] if len(sys.argv) > 1 else __import__("os").environ["PROBE_OUT"], "w").write(" ".join(out))
"""


@pytest.mark.parametrize("launcher", launchers(), ids=ids)
def test_a_python_the_launcher_starts_is_offline(sandbox, launcher):  # L11
    seen = sandbox.root / "probe.txt"
    sandbox.launch([*launcher, "version"], FAKE_UV_PROBE=PROBE, PROBE_OUT=str(seen))
    assert seen.read_text() == "offline offline"
    standin = sandbox.root / "standin.txt"  # the stand-in itself (a Python on the same PYTHONPATH)
    subprocess.run([sys.executable, "-c", PROBE, str(standin)], env=sandbox.env, timeout=120, check=True)
    assert standin.read_text() == "offline offline"


# ---- L6: PATH shims that hand arguments on as typed ----------------------------------------------------------

CARETS_AND_SPACES = ["a^b", "x y", "^", "c^^d"]
README_CHECKOUT = "C:\\path\\to\\ToolKit\\scripts\\gc_profile"  # where the README's examples put the checkout


def _cmd_shim(box, body: str) -> Path:
    shim_dir = box.root / "shims"
    shim_dir.mkdir(exist_ok=True)
    shim = shim_dir / "gc_profile.cmd"
    shim.write_bytes(body.replace("ROOT", str(ROOT)).encode() + b"\r\n")
    return shim


@pytest.mark.skipif(sys.platform != "win32", reason="cmd.exe shims are Windows'")
@pytest.mark.parametrize("form, intact", [('@"ROOT\\gc_profile.cmd" %*', True),
                                          ('@call "ROOT\\gc_profile.cmd" %*', False)], ids=["readme", "with-call"])
def test_the_readme_cmd_shim_hands_carets_on_as_typed(exe_uv, form, intact):  # L6
    """Typed at a cmd.exe prompt (here: a batch line, which cmd.exe parses the same way): "a^b" quoted stays
    a^b. `call` in the shim would parse %* a second time and double every caret inside quotes."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    given = "'" + form.replace("ROOT", README_CHECKOUT) + "'"
    assert (given in readme) is intact  # the README gives the shim that works, never the one that does not
    shim = _cmd_shim(exe_uv, form)
    driver = exe_uv.root / "drive.cmd"
    quoted = " ".join(f'"{word}"' for word in CARETS_AND_SPACES)
    driver.write_bytes(f'@"{shim}" exec dev -- {quoted}\r\n'.encode())
    recorded = exe_uv.root / "argv.json"
    result = exe_uv.launch(["cmd.exe", "/d", "/c", str(driver)], FAKE_UV_ARGV=str(recorded))
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    args = json.loads(recorded.read_text(encoding="utf-8"))
    assert (args[args.index("-m") + 2:] == ["exec", "dev", "--", *CARETS_AND_SPACES]) is intact, args


@pytest.mark.parametrize("shell", POWERSHELLS)
@pytest.mark.parametrize("form", ["alias", "function"])
def test_the_readme_powershell_forms_hand_arguments_on_as_typed(exe_uv, shell, form):  # L6
    """In PowerShell a .cmd shim runs through cmd.exe (which splits on " & | and expands %); the README's
    Set-Alias (or a function) runs gc_profile.ps1 itself."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert (f"Set-Alias gc_profile {README_CHECKOUT}\\gc_profile.ps1" in readme if form == "alias" else
            f"function gc_profile {{ & {README_CHECKOUT}\\gc_profile.ps1 @args }}" in readme)
    define = (f"Set-Alias gc_profile '{ROOT / 'gc_profile.ps1'}'" if form == "alias"
              else f"function gc_profile {{ & '{ROOT / 'gc_profile.ps1'}' @args }}")
    driver, given, recorded = exe_uv.root / "drive.ps1", exe_uv.root / "args.json", exe_uv.root / "argv.json"
    driver.write_text("param($argsFile)\n" + define + "\n"
                      "$a = Get-Content -Raw -Encoding UTF8 $argsFile | ConvertFrom-Json\n"
                      "gc_profile @a\n"
                      "exit $LASTEXITCODE\n", encoding="ascii")
    words = ["exec", "dev", "--", *SPLITS_IN_CMD, "a^b", 'say "hi"']
    given.write_text(json.dumps(words), encoding="ascii")
    result = exe_uv.launch([shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(driver), str(given)],
                           FAKE_UV_ARGV=str(recorded))
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    args = json.loads(recorded.read_text(encoding="utf-8"))
    assert args[args.index("-m") + 2:] == words


# ---- L15: a checkout path cmd.exe would split is refused with a shim alone -------------------------------------

@pytest.mark.parametrize("shell", POWERSHELLS)
def test_powershell_refuses_a_shim_for_a_checkout_path_cmd_would_split(sandbox, shell):  # L15
    if sys.platform != "win32":
        pytest.skip("batch shims are a Windows matter")
    (sandbox.root / "bin" / "uv.exe").unlink(missing_ok=True)
    checkout = sandbox.root / "A&B"
    checkout.mkdir()
    (checkout / "gc_profile.ps1").write_bytes((ROOT / "gc_profile.ps1").read_bytes())
    result = bounded([shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(checkout / "gc_profile.ps1"),
                      "version"], sandbox.root, capture_output=True, env=sandbox.env, cwd=sandbox.root)
    assert result.returncode == 2, result.stderr.decode(errors="replace")
    assert b"batch shim" in result.stderr and b"checkout's path" in result.stderr
    assert sandbox.calls() == []


# ---- M5 (round 12): uv where its installer puts it, for a systemd unit or a cron job's minimal PATH ------------

@pytest.mark.parametrize("where", ["xdg", "local", "cargo", "nowhere"])
@pytest.mark.parametrize("launcher", [argv for argv in launchers() if argv[-1].endswith("gc_profile")], ids=ids)
def test_the_sh_launcher_finds_uv_off_path(sandbox, launcher, where):  # M5
    home = Path(sandbox.env["HOME"])
    found_in = {"xdg": sandbox.root / "xdg-bin", "local": home / ".local" / "bin", "cargo": home / ".cargo" / "bin",
                "nowhere": None}[where]
    env = {"PATH": os.pathsep.join(p for p in sandbox.env["PATH"].split(os.pathsep) if Path(p) != sandbox.root / "bin")}
    if found_in is not None:
        found_in.mkdir(parents=True)
        shutil.copy2(sandbox.root / "bin" / "uv", found_in / "uv")
        (found_in / "uv").chmod(0o755)
    if where == "xdg":
        env["XDG_BIN_HOME"] = found_in.as_posix()
    if where == "nowhere":
        result = bounded([*launcher, "version"], sandbox.root, capture_output=True, env={**sandbox.env, **env},
                         cwd=sandbox.root)
        assert result.returncode == 2 and b"uv is required" in result.stderr and sandbox.calls() == []
        return
    result = sandbox.launch([*launcher, "version", "--json"], **env)
    assert result.returncode == 0 and json.loads(result.stdout)["ok"] is True, result.stderr.decode(errors="replace")
    assert sandbox.calls() == ["sync", "check", "run"]  # the stand-in, found off PATH, did all three


# ---- O9 (round 14): the Windows launchers look where the sh launcher does ----------------------------------------

@pytest.mark.parametrize("where", ["xdg", "local", "cargo", "nowhere"])
@pytest.mark.parametrize("launcher", [argv for argv in launchers() if not argv[-1].endswith("gc_profile")], ids=ids)
def test_the_windows_launchers_find_uv_off_path(exe_uv, launcher, where):  # O9
    home = Path(exe_uv.env["USERPROFILE"])
    found_in = {"xdg": exe_uv.root / "xdg-bin", "local": home / ".local" / "bin", "cargo": home / ".cargo" / "bin",
                "nowhere": None}[where]
    exe_uv.env.pop("XDG_BIN_HOME", None)
    off = {exe_uv.root / "bin", exe_uv.root / "exe"}
    env = {"PATH": os.pathsep.join(p for p in exe_uv.env["PATH"].split(os.pathsep) if Path(p) not in off)}
    if found_in is not None:
        found_in.mkdir(parents=True)
        shutil.copy2(exe_uv.root / "exe" / "uv.exe", found_in / "uv.exe")  # only uv.exe counts there
    if where == "xdg":
        env["XDG_BIN_HOME"] = str(found_in)
    if where == "nowhere":
        result = bounded([*launcher, "version"], exe_uv.root, capture_output=True, env={**exe_uv.env, **env},
                         cwd=exe_uv.root)
        assert result.returncode == 2 and b"uv is required" in result.stderr and exe_uv.calls() == []
        return
    recorded = exe_uv.root / "argv.json"
    result = exe_uv.launch([*launcher, "version"], FAKE_UV_ARGV=str(recorded), **env)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert exe_uv.calls() == ["sync", "check", "run"]  # the stand-in, found off PATH, did all three
    assert (exe_uv.root / "exe-calls.txt").read_text().split() == ["exe", "exe", "exe"]
    args = json.loads(recorded.read_text(encoding="utf-8"))
    assert args[args.index("-m") + 1:] == ["gcprofile", "version"]


# ---- Q9 (round 15): never a uv planted in the working directory -------------------------------------------------

@pytest.mark.parametrize("launcher", launchers(), ids=ids)
def test_a_uv_planted_in_the_working_directory_never_runs(exe_uv, launcher):  # Q9
    """cmd.exe looks in the current directory before PATH (`where` too): a uv.exe or uv.cmd planted where
    gc_profile is run would run in place of the real one. Every launcher takes uv from PATH alone."""
    import io
    import zipfile

    # As a user's shell has it: cmd.exe searches the current directory unless this is set (an agent's may be).
    exe_uv.env = {k: v for k, v in exe_uv.env.items() if k.upper() != "NODEFAULTCURRENTDIRECTORYINEXEPATH"}
    work = exe_uv.root / "work"
    work.mkdir()
    planted = exe_uv.root / "planted-uv-ran"
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w") as archive:
        archive.writestr("__main__.py", f"open({str(planted)!r}, 'a').write('exe\n')\nraise SystemExit(3)\n")
    python = getattr(sys, "_base_executable", sys.executable)
    (work / "uv.exe").write_bytes(_distlib_launcher().read_bytes() + f'#!"{python}"\r\n'.encode() + payload.getvalue())
    (work / "uv.cmd").write_bytes(f'@echo cmd>>"{planted}"\r\n@exit /b 3\r\n'.encode())
    (work / "uv").write_bytes(f'#!/bin/sh\necho sh >> "{planted.as_posix()}"\nexit 3\n'.encode())
    recorded = exe_uv.root / "argv.json"
    result = exe_uv.launch([*launcher, "version"], cwd=work, FAKE_UV_ARGV=str(recorded))
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert not planted.exists(), planted.read_text()
    assert exe_uv.calls() == ["sync", "check", "run"]  # the stand-in on PATH did all three


# ---- R4 (round 16): gc_profile.cmd never runs uv through a batch shim -----------------------------------------------

CMD = ["cmd.exe", "/d", "/c", str(ROOT / "gc_profile.cmd")]
ESCAPED = "-c print(1)^^^&zzsplit"  # typed for one cmd.exe parse: gc_profile.cmd gets print(1)^&zzsplit


def _escaped_drive(box) -> tuple[subprocess.CompletedProcess, Path]:
    """gc_profile.cmd from a batch line with an escaped & (as at a cmd.exe prompt), and a zzsplit command on
    PATH that leaves a marker if the & ever splits the command line."""
    split_dir, ran = box.root / "split", box.root / "split-ran.txt"
    split_dir.mkdir(exist_ok=True)
    (split_dir / "zzsplit.cmd").write_bytes(f'@echo split>>"{ran}"\r\n'.encode())
    box.env["PATH"] = os.pathsep.join([box.env["PATH"], str(split_dir)])
    driver = box.root / "drive.cmd"
    driver.write_bytes(f'@"{ROOT / "gc_profile.cmd"}" exec dev -- {ESCAPED}\r\n'.encode())
    return bounded(["cmd.exe", "/d", "/c", str(driver)], box.root, capture_output=True, env=box.env,
                   cwd=box.root), ran


@pytest.mark.skipif(sys.platform != "win32", reason="cmd.exe is Windows'")
def test_the_cmd_launcher_refuses_a_shim_alone(sandbox):  # R4
    (sandbox.root / "bin" / "uv.exe").unlink(missing_ok=True)
    result = bounded([*CMD, "version"], sandbox.root, capture_output=True, env=sandbox.env, cwd=sandbox.root)
    assert result.returncode == 2 and b"batch shim" in result.stderr and b"uv.exe" in result.stderr, result.stderr
    assert sandbox.calls() == []  # neither the sync nor the run
    result, ran = _escaped_drive(sandbox)
    assert result.returncode == 2 and sandbox.calls() == [] and not ran.exists()


def test_the_cmd_launcher_takes_uv_exe_off_path_over_a_shim_on_it(exe_uv):  # R4
    """A uv.cmd on PATH (scoop, a wrapper) and uv.exe where its installer puts it: uv.exe runs, so an escaped &
    reaches gc_profile whole instead of splitting the shim's command line."""
    local = Path(exe_uv.env["USERPROFILE"]) / ".local" / "bin"
    local.mkdir(parents=True)
    shutil.move(exe_uv.root / "exe" / "uv.exe", local / "uv.exe")
    (exe_uv.root / "bin" / "uv.exe").unlink(missing_ok=True)
    exe_uv.env["PATH"] = os.pathsep.join([str(exe_uv.root / "bin"), exe_uv.env["PATH"]])  # only the shim on PATH
    recorded = exe_uv.root / "argv.json"
    exe_uv.env["FAKE_UV_ARGV"] = str(recorded)
    result, ran = _escaped_drive(exe_uv)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert not ran.exists()
    assert "run" in exe_uv.calls() and "exe" in (exe_uv.root / "exe-calls.txt").read_text().split()
    args = json.loads(recorded.read_text(encoding="utf-8"))
    assert args[args.index("-m") + 2:] == ["exec", "dev", "--", "-c", "print(1)&zzsplit"]


# ---- S5 (round 17): gc_profile.cmd reports a failed sync whatever the arguments hold ---------------------------------

@pytest.mark.parametrize("json_flag", [False, True], ids=["text", "json"])
def test_the_cmd_launcher_reports_a_failed_sync_with_an_escaped_operator(exe_uv, json_flag):  # S5
    """An escaped | among gc_profile's own words and an escaped & after --: `call :label` with every argument
    parsed them a second time and aborted silently, so the failed sync went unreported. Every argument still
    reaches uv whole, and neither operator splits the command line."""
    split_dir, ran = exe_uv.root / "split", exe_uv.root / "split-ran.txt"
    split_dir.mkdir()
    (split_dir / "zzsplit.cmd").write_bytes(f'@echo split>>"{ran}"\r\n'.encode())
    exe_uv.env["PATH"] = os.pathsep.join([exe_uv.env["PATH"], str(split_dir)])
    driver, recorded = exe_uv.root / "drive.cmd", exe_uv.root / "argv.json"
    flag = " --json" if json_flag else ""
    driver.write_bytes(f'@"{ROOT / "gc_profile.cmd"}" exec dev{flag} a^^^|zzsplit -- {ESCAPED}\r\n'.encode())
    result = exe_uv.launch(["cmd.exe", "/d", "/c", str(driver)], FAKE_UV_ARGV=str(recorded))
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert exe_uv.calls() == ["sync", "check", "run"] and not ran.exists()
    assert b"gc_profile: warning: could not install" in result.stderr, result.stderr
    args = json.loads(recorded.read_text(encoding="utf-8"))
    assert args[args.index("-m") + 2:] == ["exec", "dev", *(["--json"] if json_flag else []), "a|zzsplit", "--",
                                           "-c", "print(1)&zzsplit"]


# ---- T4 (round 18): gc_profile.cmd scans no argument; a failed sync reaches gc_profile through one variable ----------

@pytest.mark.parametrize("typed, expected", [
    # A quote mid-word and an escaped & after it: the scan's `if "%~1"==""` lost its quoting and exited 255.
    ('exec dev "a b"c^^^&x --json', ["exec", "dev", "a bc&x", "--json"]),
    # An empty argument: the scan stopped there, and never saw the --json after it.
    ('exec dev "" --json', ["exec", "dev", "", "--json"]),
    ('"" --json "a b"c^^^&x -- "q"r^^^&s', ["", "--json", "a bc&x", "--", "qr&s"]),
], ids=["mid-word-quote", "empty", "both"])
def test_the_cmd_launcher_reports_a_failed_sync_whatever_the_arguments(exe_uv, typed, expected):  # T4
    split_dir, ran = exe_uv.root / "split", exe_uv.root / "split-ran.txt"
    split_dir.mkdir()
    (split_dir / "x.cmd").write_bytes(f'@echo split>>"{ran}"\r\n'.encode())
    (split_dir / "s.cmd").write_bytes(f'@echo split>>"{ran}"\r\n'.encode())
    exe_uv.env["PATH"] = os.pathsep.join([exe_uv.env["PATH"], str(split_dir)])
    driver, recorded, env_file = exe_uv.root / "drive.cmd", exe_uv.root / "argv.json", exe_uv.root / "env.txt"
    driver.write_bytes(f'@"{ROOT / "gc_profile.cmd"}" {typed}\r\n'.encode())
    result = exe_uv.launch(["cmd.exe", "/d", "/c", str(driver)], FAKE_UV_ARGV=str(recorded), FAKE_UV_ENV=str(env_file))
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert exe_uv.calls() == ["sync", "check", "run"] and not ran.exists()
    assert b"gc_profile: warning: could not install" in result.stderr, result.stderr
    assert env_file.read_text(encoding="utf-8") == "1"
    args = json.loads(recorded.read_text(encoding="utf-8"))
    assert args[args.index("-m") + 2:] == expected
