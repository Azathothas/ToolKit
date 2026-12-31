# SPDX-License-Identifier: 0BSD
"""Prepare the public releases and the locked runtime wheels before the offline profile tests."""

import hashlib
import json
import shutil
import subprocess
import sys
import tomllib
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from packaging.markers import Marker
from packaging.tags import sys_tags
from packaging.utils import parse_wheel_filename

from dot_bridge.release_archive import REPOSITORY, unpack_project, wheel_in

BASE = "e0b10ed40e2b9d5287c781266e03be3bd0db9e3d"  # PinnedCommit: public release revision.

RELEASES = {
    "0.2.2": (
        "3dd89c019fc8198f92d60db4f83e7f2c3c8dedc0",  # PinnedCommit
        "870edd390c0d2e8f0e76dc49c0248ca50544fe86",  # PinnedCommit
    ),
    "0.1.15": (
        "404e60a44edbe0fffdc86eb150283dda173823d5",  # PinnedCommit
        "8f876eea1e1d685d1bd79fa7bbcf0f607fb3b31a",  # PinnedCommit
    ),
}


def download(url, path):
    with urllib.request.urlopen(url, timeout=90) as source, path.open("xb") as out:
        shutil.copyfileobj(source, out)


def locked_wheels(project, folder):
    lock = tomllib.loads((project / "uv.lock").read_text(encoding="utf-8"))
    packages = {
        p["name"]: p
        for p in lock["package"]
        if any(Marker(m).evaluate() for m in p.get("resolution-markers", [])) or "resolution-markers" not in p
    }
    tags = {tag: n for n, tag in enumerate(sys_tags())}
    pending, seen = ["dot-bridge"], set()
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        p = packages[name]
        pending.extend(
            d["name"] for d in p.get("dependencies", []) if "marker" not in d or Marker(d["marker"]).evaluate()
        )
        if name == "dot-bridge":
            continue
        choices = []
        for whl in p["wheels"]:
            filename = Path(urlsplit(whl["url"]).path).name
            match = parse_wheel_filename(filename)[3].intersection(tags)
            if match:
                choices.append((min(tags[t] for t in match), filename, whl))
        if not choices:
            raise ValueError(f"The lock has no compatible wheel for {name}")
        _, filename, whl = min(choices, key=lambda row: row[:2])
        target = folder / filename
        download(whl["url"], target)
        with target.open("rb") as stream:
            if "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest() != whl["hash"]:
                raise ValueError(f"Checksum mismatch for {filename}")


def prepare(project, work, *, timer_handover=False):
    # Build the candidate from the supplied base, independent of uncommitted edits to the checkout.
    repo = project.parents[1]
    base = "HEAD" if timer_handover else BASE
    archive = work / "candidate.zip"
    subprocess.run(["git", "-C", repo, "archive", "--format=zip", "--prefix=source/", "-o", archive, base], check=True)
    tree = subprocess.check_output(["git", "-C", repo, "rev-parse", base + "^{tree}"], text=True).strip()
    projects = {"0.2.5": unpack_project(archive, work / "candidate", expected_tree=tree)}
    for version, (commit, tree) in RELEASES.items():
        if timer_handover and version != "0.2.2":
            continue
        archive = work / f"{version}.zip"
        download(f"https://codeload.github.com{urlsplit(REPOSITORY).path}/zip/{commit}", archive)
        projects[version] = unpack_project(archive, work / version, expected_tree=tree)
    for version, source in projects.items():
        out = work / "wheels" / version
        subprocess.run(["uv", "build", "--wheel", "--python", sys.executable, "--out-dir", out, source], check=True)
        wheel_in(out, "dot-bridge-v" + version)
    packages = work / "packages"
    packages.mkdir()
    locked_wheels(projects["0.2.5"], packages)
    # uv can install every runtime dependency from the lock after the release mirror disconnects.
    (work / "uv-test.toml").write_text(
        "no-index = true\nfind-links = [" + json.dumps(str(packages)) + "]\n", encoding="utf-8"
    )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    parser.add_argument("work", type=Path)
    parser.add_argument("--timer-handover", action="store_true")
    args = parser.parse_args()
    prepare(args.project.resolve(strict=True), args.work.resolve(strict=True), timer_handover=args.timer_handover)
