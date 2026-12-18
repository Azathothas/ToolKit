# SPDX-License-Identifier: 0BSD
"""Run with the *selected release's* interpreter so repair uses its packaged documents."""

import hashlib
import json
import sys
from contextlib import nullcontext
from pathlib import Path


def repair(homes, launcher, apply, force, unattended, documents=None):
    from dot_bridge import install_mcp
    from dot_bridge.documentation import refresh
    from dot_bridge.install_mcp import config_lock, update_codex_config

    # Older pinned releases also build provider auth entries from their public command.
    install_mcp.installed_command = lambda: Path(launcher)
    out = {}
    for name in homes:
        home = Path(name)
        with config_lock(home) if apply else nullcontext():
            if documents is None:
                rows = refresh(home, preview=True, force=force)
            else:
                from dot_bridge.documentation import LEGACY, LEGACY_HINT, reconcile

                rows = reconcile(home, documents, LEGACY, LEGACY_HINT, preview=True, force=force)
            if unattended and any(r["status"] == "modified" and k.startswith("skills/") for k, r in rows.items()):
                raise ValueError(f"Review modified skills in {home} before updating.")
            mcp = update_codex_config(home, command=launcher, bootstrap=True, dry_run=not apply)
            if apply:
                rows = refresh(home, force=force)
                checked = refresh(home, inspect_only=True)
                for key, row in rows.items():
                    if row["action"] not in ("none", "uninstall"):
                        check = checked[key]
                        if check["actual"] != check["expected"] or check["status"] != "current":
                            raise ValueError(f"Hash verification failed for {row['path']}")
                        row["verified_sha256"] = check["actual"]
                if update_codex_config(home, command=launcher, bootstrap=True, dry_run=True)["changed"]:
                    raise ValueError(f"MCP verification failed for {home}")
            config = Path(mcp["config_path"])
            out[name] = {
                "documents": rows,
                "mcp": mcp["status"],
                "config_path": str(config),
                "config_sha256": hashlib.sha256(config.read_bytes()).hexdigest() if apply else None,
            }
    return out


if __name__ == "__main__":
    print(json.dumps(repair(**json.load(sys.stdin))))
