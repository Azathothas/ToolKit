# SPDX-License-Identifier: 0BSD
"""Collect the existing sources once, including when uv builds through an sdist."""

import json
import re
import runpy
from pathlib import Path
from tempfile import TemporaryDirectory

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


def refuse_open_pins(kit):
    """A program without a release has a dash for its digest (tools/kit_pins.py). No package may hold one."""
    for name in ("pins.env", "vm/kit.pin", "vm/alt.pin"):
        if found := re.search(r"(?m)^[^#\n]*=-.*", (kit / name).read_text(encoding="utf-8")):
            raise ValueError(f"Open pin in guest_kit/{name}: {found[0]}. Close it with tools/kit_pins.py.")


class ResourceHook(BuildHookInterface):
    def initialize(self, version, build_data):
        root = Path(self.root)
        vm = root / "src/dot_bridge/guest_kit/vm"
        # Both targets include the package tree. Check before the early return
        # so a wheel built from an incomplete sdist fails at build time.
        for resource in ("setup.bash", "kit.pin", "IMAGE-CONTRACT.md", "image/build.sh", "net/build.sh"):
            if not (vm / resource).is_file():
                raise ValueError(f"Missing guest VM resource: {resource}")
        if not (vm.parent / "stock-tools.json").is_file():
            raise ValueError("Missing stock-tools.json. Restore the packaged guest inventory before building.")
        if (root / "src/dot_bridge/data").is_dir():
            return  # Building the self-contained sdist.
        sources = {
            "cg_profile.ps1": root.parent / "cg_profile/cg_profile.ps1",
            "SKILL.md": root.parent.parent / "skills/dot-bridge/SKILL.md",
            "cloud_worker": root / "cloud_worker",
            "guest_kit/checkpoint.py": root / "src/dot_bridge/compute_checkpoint_guest.py",
        }
        for name in ("dot-bridge-operator", "dot-bridge-compute", "dot-bridge-remote", "cg-profile"):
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
        refuse_open_pins(vm.parent)

        # Hatch relocates a force-included file. Stage the guest payload separately
        # so the original remains importable as a normal Python module.
        self.stage = TemporaryDirectory()
        payload = Path(self.stage.name) / "checkpoint.py"
        payload.write_bytes(sources["guest_kit/checkpoint.py"].read_bytes())
        sources["guest_kit/checkpoint.py"] = payload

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
            "lease-sshd.py",
            "lease-sshd.conf",
            "keeper/keeper.sha256",  # The compiled files (10 MB) stay out: nothing installed uses them.
            "relay/main.go",
            "relay/session.go",
            "relay/session.go.gz.b64",
            "relay/ws_dial.go",
            "relay/build.sh",
            "relay/dbrelay.sha256",
            "relay/go.mod",
            "compute-packages.tsv",
            "compute-manifest.py",
            "compute-repair.py",
            "isolate.sh",
            "userland.sh",
        ):
            sources[f"cloud_worker/{path}"] = worker / path
        for path in (
            "src/index.js",
            "src/index-0.10.0.js",
            "wrangler.jsonc",
            "wrangler-next.jsonc",
            "wrangler-v0100.jsonc",
            "wrangler.template.jsonc",
        ):
            sources[f"rendezvous/worker/{path}"] = root / "rendezvous" / "worker" / path
        for name, source in sources.items():
            if source.is_symlink() or not source.is_file():
                raise ValueError(f"Expected a regular package resource: {name}")
            build_data["force_include"][str(source)] = f"{prefix}dot_bridge/data/{name}"
        # Two builds of one version can hold different code. Name the commit when it is not the release.
        source_commit = runpy.run_path(str(root / "src/dot_bridge/build_info.py"))["source_commit"]
        if commit := source_commit(root, self.metadata.version):
            # In the folder of the guest payload. A second folder here would delete the first one before the build.
            record = Path(self.stage.name) / "build.json"
            record.write_text(json.dumps({"commit": commit}), encoding="utf-8")
            build_data["force_include"][str(record)] = f"{prefix}dot_bridge/data/build.json"

    def finalize(self, version, build_data, artifact_path):
        if hasattr(self, "stage"):
            self.stage.cleanup()
