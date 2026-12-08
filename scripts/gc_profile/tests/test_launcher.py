import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
PWSH = shutil.which('pwsh')


@unittest.skipUnless(os.name == 'nt' and PWSH, 'requires native Windows and PowerShell 7')
class WindowsLauncher(unittest.TestCase):
    def invoke(self, *args, launcher=ROOT / 'gc_profile.ps1', python=sys.executable):
        env = dict(os.environ, GC_PROFILE_TEST_AMBIENT='must-not-reach-python')
        return subprocess.run([PWSH, '-NoLogo', '-NoProfile', '-NonInteractive', '-File',
                               str(launcher), '-PythonExe', python, *args],
                              env=env, cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, timeout=15)

    def test_doctor_through_shipped_launcher(self):
        p = self.invoke('doctor', '--format=json')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, b'')
        self.assertEqual(p.stdout.count(b'\n'), 1)
        self.assertNotIn(b'\r', p.stdout)
        self.assertEqual(json.loads(p.stdout)['result']['mode'], 'offline')

    def invoke_from_powershell(self, code):
        env = dict(os.environ, GC_PROFILE_TEST_PYTHON=sys.executable,
                   GC_PROFILE_TEST_LAUNCHER=str(ROOT / 'gc_profile.ps1'))
        return subprocess.run([PWSH, '-NoLogo', '-NoProfile', '-NonInteractive', '-Command', code],
                              env=env, cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, timeout=15)

    def test_quoted_delimiter_survives_direct_powershell_invocation(self):
        p = self.invoke_from_powershell(
            "& $env:GC_PROFILE_TEST_LAUNCHER -PythonExe $env:GC_PROFILE_TEST_PYTHON "
            "doctor '--' --format=json; exit $LASTEXITCODE")
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertEqual(p.stdout, b'')
        self.assertIn(b'invalid_arguments', p.stderr)

    def test_file_invocation_returns_json_to_powershell_pipeline(self):
        p = self.invoke_from_powershell(
            "$r = @(pwsh -NoProfile -NonInteractive -File $env:GC_PROFILE_TEST_LAUNCHER "
            "-PythonExe $env:GC_PROFILE_TEST_PYTHON doctor --format=json | ConvertFrom-Json); "
            "if ($LASTEXITCODE -ne 0 -or $r.Count -ne 1 -or $r[0].result.mode -ne 'offline') { exit 1 }; "
            "[Console]::Write($r[0].result.mode)")
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, b'offline', b''))

    def test_child_exit_code_propagates(self):
        p = self.invoke('doctor', '--online', '--format', 'json')
        self.assertEqual(p.returncode, 4, p.stderr)
        self.assertEqual(json.loads(p.stdout)['error']['code'], 'consumer_auth_unverified')

    def test_launcher_does_not_search_for_interpreter(self):
        p = self.invoke('doctor', python='python.exe')
        self.assertEqual(p.returncode, 2)
        self.assertIn(b'explicit absolute Python executable', p.stderr)
        self.assertEqual(p.stdout, b'')

    def test_argv_and_environment_through_actual_launcher(self):
        sample = ['x y', '雪', 'first""second', 'last \\', '"quoted"', '', 'a&b|c',
                  '--', '--format=json', '%TEMP%', '$env:USERPROFILE']
        with tempfile.TemporaryDirectory(prefix='gc space 雪 ', dir=ROOT) as temp:
            staging = Path(temp)
            launcher = staging / 'gc_profile.ps1'
            shutil.copyfile(ROOT / 'gc_profile.ps1', launcher)
            (staging / 'gc_profile.py').write_text(
                'import json, os, sys\n'
                'print(json.dumps({"argv":sys.argv[1:], "marker":os.getenv("GC_PROFILE_TEST_AMBIENT"), '
                '"cwd":os.getcwd(), "systemroot_present":bool(os.getenv("SystemRoot"))}))\n',
                encoding='utf-8')
            p = self.invoke(*sample, launcher=launcher)
            self.assertEqual(p.returncode, 0, p.stderr)
            payload = json.loads(p.stdout)
            self.assertEqual(payload['argv'], sample)
            self.assertIsNone(payload['marker'])
            self.assertEqual(Path(payload['cwd']), staging)
            self.assertIs(payload['systemroot_present'], True)


if __name__ == '__main__':
    unittest.main(verbosity=2)
