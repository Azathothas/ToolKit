# SPDX-License-Identifier: 0BSD
"""Exercise released public executables, native sharing violations and the detached retry on Windows."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import time
from contextlib import ExitStack

import pytest
from test_open_clients_022 import Client, connected
from test_update_from_022 import pc as pc, pytestmark as wheel_requirements

pytestmark = [wheel_requirements, pytest.mark.skipif(os.name != "nt", reason="requires Windows launcher images")]


def test_open_clients_across_install_preview_and_pin(pc, windows_installer):
    previous = pc.env["UPGRADE_TEST_PREVIOUS"]
    candidate = pc.env["UPGRADE_TEST_CANDIDATE"]
    starter = pc.tmp / "editor.exe"
    shutil.copy2(pc.env["COMSPEC"], starter)
    old = "dot-bridge-v0.2.2"
    # Keep both named bootstrap releases isolated from the user's tools, homes and registry.
    generation = (
        "from pathlib import Path; import sys; from dot_bridge.upgrade_install import main, PublicationDeferred; "
        "root, bins, wheel, data = sys.argv[1:]; "
        "\ntry: main('uv', root, bins, wheel, data, expected=Path(root)/'dot-bridge')"
        "\nexcept PublicationDeferred: pass"
    )
    with ExitStack() as clients:
        clients.enter_context(pc.launcher.open("rb"))
        peers = []
        for _ in range(16):
            proc = clients.enter_context(
                subprocess.Popen(
                    [starter, "/d", "/c", pc.launcher, "mcp", "--tool-set", "workers"],
                    cwd=pc.tmp,
                    env=pc.env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    text=True,
                )
            )
            clients.callback(proc.stdin.close)
            peer = Client(proc)
            hello = peer.request("initialize", protocolVersion="2025-06-18")
            assert hello["serverInfo"]["version"] == "0.2.2"
            peers.append(peer)

        def ping():
            for peer in peers:
                peer.request("ping")

        ping()
        pc.run(
            pc.root / "Scripts/python.exe",
            "-IB",
            "-c",
            generation,
            pc.root.parent,
            pc.launcher.parent,
            previous,
            pc.env["LOCALAPPDATA"],
        )
        assert (
            json.loads(pc.run(pc.launcher, "update", "--dry-run", "--json", expected=1).stdout)["status"]
            == "publication_deferred"
        )
        # Exercise the installation and public verification without starting optional client downloads.
        script = windows_installer[0]
        script.write_text(
            script.read_text(encoding="utf-8-sig").replace(
                "& $bridge post-install --yes }", "& $bridge version --json }"
            ),
            encoding="utf-8-sig",
        )
        pc.run(
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            windows_installer[0],
            "-Source",
            candidate,
            "-Yes",
        )
        stage = Path((pc.root.parent / ".dot-bridge-store").read_text()) / ".dot-bridge-rollback"
        prefix = stage.parent / json.loads((stage / "plan.json").read_bytes())["new"] / "tools/dot-bridge"
        site = prefix / "Lib/site-packages"
        # Substitute only release lookup and download with the two local wheels.
        pc.run(
            prefix / "Scripts/python.exe",
            "-c",
            "from installed_guard import protect; from pathlib import Path; import sys; protect(Path(sys.prefix))",
        )
        (site / "_pending_test_mirror.pth").write_text(
            "import sys; 'update' in sys.argv and __import__('_pending_test_mirror')\n", encoding="utf-8"
        )
        (site / "_pending_test_mirror.py").write_text(
            "from dot_bridge import updater, __version__\n"
            "tag = 'dot-bridge-v' + __version__\n"
            "updater.release = lambda pin: pin or tag\n"
            f"updater.pinned_archive = lambda pin: ({{tag: {candidate!r}, {old!r}: {previous!r}}}[pin], None)\n",
            encoding="utf-8",
        )
        for args in (["--to", old], []):
            preview = json.loads(pc.run(pc.launcher, "update", *args, "--dry-run", "--json").stdout)
            assert preview["publication"]["launchers"]["dot_bridge.exe"]["editor.exe"] == 16
            result = json.loads(pc.run(pc.launcher, "update", *args, "--json", expected=13).stdout)
            version = json.loads(pc.run(pc.launcher, "version", "--json").stdout)
            assert not result["finished"] and "editor.exe" in result["publication"]["message"]
            assert version["version"] == result["path_version"]
            assert result["tag"] == (old if args else preview["tag"])
            assert version["publication_state"] == "publication_deferred"
            with connected(pc, "preview-test", result["path_version"], options=("--tool-set", "workers")) as fresh:
                fresh.request("ping")
            ping()
    deadline = time.monotonic() + 90
    while stage.exists() and time.monotonic() < deadline:
        time.sleep(0.25)
    assert not stage.exists()
    for name in ("dot_bridge.exe", "dot-bridge.exe", "cg_profile.exe"):
        assert (pc.launcher.parent / name).read_bytes() == (prefix / "Scripts" / name).read_bytes()
