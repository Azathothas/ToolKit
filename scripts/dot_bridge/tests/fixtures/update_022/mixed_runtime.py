# SPDX-License-Identifier: 0BSD
"""A local turn service shared by separately installed processes. No bridge state lives here."""

import hashlib
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path


def install(folder):
    from dot_bridge import __version__, analytics
    from dot_bridge.asb import AsbClient, AsbTurnResult
    from dot_bridge.errors import WorkspaceCreditsExhaustedError
    from dot_bridge.podssh_package import pin
    from dot_bridge import podssh_package

    folder = Path(folder)
    analytics.LEDGER_ROTATE_BYTES = 3072
    analytics.ModelCapabilityResolver._fetch_catalog = lambda self: [
        {"id": "test-model", "supported_efforts": ["low"], "default_effort": "low"}
    ]

    def turn(self, prompt, *, thread_id=None, **options):
        if prompt == "cross-switch":
            (folder / "turn-started").touch()
            deadline = time.monotonic() + 120
            while not (folder / "finish-turn").is_file():
                if time.monotonic() > deadline:
                    raise TimeoutError("The installation never released the pending turn")
                time.sleep(0.02)
        if prompt in {"overlap-old", "overlap-new"}:
            (folder / prompt).touch()
            deadline = time.monotonic() + 15
            while not all((folder / name).exists() for name in ("overlap-old", "overlap-new")):
                if time.monotonic() > deadline:
                    raise TimeoutError("The other installed writer did not enter its turn")
                time.sleep(0.02)
        if (folder / "exhausted").exists():
            raise WorkspaceCreditsExhaustedError("Stand-in workspace credits exhausted", status_code=429)
        with closing(sqlite3.connect(folder / "service.sqlite3", timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS turns(thread TEXT, prompt TEXT, release TEXT)")
            if thread_id:
                last = db.execute(
                    "SELECT prompt FROM turns WHERE thread=? ORDER BY rowid DESC LIMIT 1", (thread_id,)
                ).fetchone()
                if last is None:
                    raise ValueError("The supplied thread does not belong to the stand-in")
            else:
                last = None
                thread_id = "thread-" + hashlib.sha256(prompt.encode()).hexdigest()[:16]
            row = db.execute("INSERT INTO turns VALUES(?,?,?)", (thread_id, prompt, __version__)).lastrowid
        return AsbTurnResult(
            thread_id,
            f"turn-{row}",
            json.dumps([last[0] if last else None, prompt, __version__]),
            "completed",
            model="test-model",
            effort="low",
            usage={"input_tokens": 10, "output_tokens": row, "total_tokens": 10 + row},
        )

    AsbClient.run_turn = turn

    # Supply unmodified release assets from the local mirror. The installer verifies the pin and starts the binary.
    def local_download(url):
        item = pin()
        assert url == item["url"]
        return (folder / item["PinnedSha256"]).read_bytes()

    podssh_package.download = local_download


def prepare_assets(folder, released_project):
    """Download the two Linux binaries named by the package pins before starting the offline tests."""
    import shutil
    import tempfile
    import urllib.request
    from dot_bridge import podssh_package

    folder.mkdir(parents=True, exist_ok=True)
    for path in (
        released_project / "src/dot_bridge/podssh.json",
        Path(podssh_package.__file__).with_name("podssh.json"),
    ):
        item = json.loads(path.read_bytes())["linux-x86_64"]
        target = folder / item["PinnedSha256"]
        with tempfile.TemporaryDirectory(dir=folder) as stage:
            scratch = Path(stage) / "asset"
            with urllib.request.urlopen(item["url"], timeout=90) as src, scratch.open("xb") as out:
                shutil.copyfileobj(src, out)
            with scratch.open("rb") as src:
                if hashlib.file_digest(src, "sha256").hexdigest() != target.name:
                    raise ValueError("Downloaded podssh differs from the packaged pin")
            scratch.replace(target)


if __name__ == "__main__":
    import sys

    prepare_assets(Path(sys.argv[1]), Path(sys.argv[2]))
