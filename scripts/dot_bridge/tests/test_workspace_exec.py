# SPDX-License-Identifier: 0BSD
import os
import subprocess
from io import BytesIO
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from dot_bridge import workspace_exec


class WorkspaceExecTests(TestCase):
    @patch.object(workspace_exec.sys, "platform", "win32")
    @patch.dict(os.environ, {"SYSTEMROOT": r"C:\Windows"})
    @patch.object(workspace_exec.subprocess, "Popen")
    def test_command_is_one_argv_argument(self, popen):
        root = Path("workspace with spaces")
        command = 'echo "a b" && echo "$HOME"'
        process = popen.return_value.__enter__.return_value
        process.stdout = BytesIO(b"ok")
        process.wait.return_value = 0

        result = workspace_exec.execute(root, command)

        popen.assert_called_once_with(
            [
                r"C:\Windows\System32\wsl.exe",
                "-d",
                "podman-machine-default",
                "--exec",
                "sh",
                "-c",
                workspace_exec._SCRIPT,
                "sh",
                command,
            ],
            cwd=root,
            shell=False,
            env={"SystemRoot": r"C:\Windows"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            **workspace_exec.BACKGROUND,
        )
        self.assertEqual(result, {"exit_code": 0, "output": "ok"})

    @patch.object(workspace_exec.sys, "platform", "win32")
    def test_windows_root_on_case_sensitive_host(self):
        with patch.object(workspace_exec, "bridge_env", {"sYsTemRoot": r"D:\Windows"}):
            with patch.object(workspace_exec.subprocess, "Popen", side_effect=OSError) as popen:
                with self.assertRaises(OSError):
                    workspace_exec.execute(Path("."), "echo ok")
                self.assertEqual(popen.call_args.args[0][0], r"D:\Windows\System32\wsl.exe")
        with patch.object(workspace_exec, "bridge_env", {}):
            with self.assertRaisesRegex(ValueError, "absolute"):
                workspace_exec.execute(Path("."), "echo ok")

    def test_output_is_limited_to_12_kib_and_stream_is_drained(self):
        prefix = b"a" * (12 * 1024 - 4)
        data = prefix + b"\xffxyz" + b"b" * (70 * 1024)
        stream = BytesIO(data)

        output = workspace_exec._read_output(stream)

        self.assertEqual(output, prefix.decode() + "\ufffdx")
        self.assertEqual(stream.tell(), len(data))
