# SPDX-License-Identifier: 0BSD
"""Install locked packages with real cache links without relying on cached index responses."""

import os
from pathlib import Path
import subprocess
import sys


UV_HOME = Path.home()


def linked_venv(src):
    env = dict(os.environ, HOME=str(UV_HOME), USERPROFILE=str(UV_HOME))
    cache = subprocess.check_output(["uv", "cache", "dir"], env=env, text=True).strip()
    venv = src / ".venv"
    env = dict(os.environ, UV_CACHE_DIR=cache, UV_PYTHON_DOWNLOADS="never", UV_PROJECT_ENVIRONMENT=str(venv))
    subprocess.run(
        [
            "uv",
            "sync",
            "--frozen",
            "--offline",
            "--no-dev",
            "--no-install-project",
            "--python",
            sys.executable,
            "--link-mode",
            "hardlink",
            "--no-install-package",
            "av",
            "--no-install-package",
            "pillow",
            "--no-install-package",
            "pypdfium2",
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        check=True,
    )
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    site = Path(
        subprocess.check_output(
            [python, "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True
        ).strip()
    )
    assert (site / "idna/core.py").stat().st_nlink > 1
    return site
