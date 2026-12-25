# SPDX-License-Identifier: 0BSD
"""Collect the existing sources once, including when uv builds through an sdist."""

import json
import runpy
from pathlib import Path
from tempfile import TemporaryDirectory

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class ResourceHook(BuildHookInterface):
    def initialize(self, version, build_data):
        root = Path(self.root)
        if (root / "src/dot_bridge/data").is_dir():
            return  # Building the self-contained sdist.
        sources = {
            "cg_profile.ps1": root.parent / "cg_profile/cg_profile.ps1",
            "SKILL.md": root.parent.parent / "skills/dot-bridge/SKILL.md",
            "cloud_worker": root / "cloud_worker",
        }
        for name in ("dot-bridge-operator", "dot-bridge-cloud", "dot-bridge-remote", "cg-profile"):
            key = f"skills/{name}/SKILL.md"
            sources[key] = root.parent.parent / key
        for name in ("AGENTS.md", "CAPABILITIES.md"):
            sources[name] = root.parent.parent / "skills" / name
        if version == "editable":
            # Keep edits live. Only editable installs get absolute source paths.
            self.stage = TemporaryDirectory()
            manifest = Path(self.stage.name) / "checkout.json"
            manifest.write_text(json.dumps(dict(sources, root=root), default=str), encoding="utf-8")
            build_data["extra_metadata"][str(manifest)] = manifest.name
            return

        prefix = "src/" if self.target_name == "sdist" else ""
        # Do not include local scratch files from the worker directory.
        worker = sources.pop("cloud_worker")
        for path in (
            "AGENTS.md",
            "env.sh",
            "install.sh",
            "pins.tsv",
            "rootbox",
            "session-start.sh",
            "skills/cloud-worker-ops/SKILL.md",
            "start-skill.md",
            "userland.sh",
        ):
            sources[f"cloud_worker/{path}"] = worker / path
        for name, source in sources.items():
            if source.is_symlink() or not source.is_file():
                raise ValueError(f"Expected a regular package resource: {name}")
            build_data["force_include"][str(source)] = f"{prefix}dot_bridge/data/{name}"
        # Two builds of one version can hold different code. Name the commit when it is not the release.
        source_commit = runpy.run_path(str(root / "src/dot_bridge/build_info.py"))["source_commit"]
        if commit := source_commit(root, self.metadata.version):
            self.stage = TemporaryDirectory()
            record = Path(self.stage.name) / "build.json"
            record.write_text(json.dumps({"commit": commit}), encoding="utf-8")
            build_data["force_include"][str(record)] = f"{prefix}dot_bridge/data/build.json"

    def finalize(self, version, build_data, artifact_path):
        if hasattr(self, "stage"):
            self.stage.cleanup()
