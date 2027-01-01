# SPDX-License-Identifier: 0BSD
"""Emulation of env_access's remote commands (mktemp staging, finalize, stat, split, read probe) over an
in-memory filesystem `{path: bytes}`. Directories exist implicitly as path prefixes. Used by the
EnvAsb fake in test_cloud_env and by test_env_access_hardening."""

from __future__ import annotations

import hashlib
from typing import Any

from dot_bridge import env_access as ea

OK = {"exit_code": 0, "stdout": "", "stderr": ""}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_dir(fs: dict[str, bytes], path: str, dirs: set[str]) -> bool:
    return path in dirs or any(p.startswith(path.rstrip("/") + "/") for p in fs)


def env_access_exec(asb: Any, fs: dict[str, bytes], argv: list[str]) -> dict[str, Any] | None:
    """The result for an env_access command, or None when `argv` is something else."""
    dirs: set[str] = asb.__dict__.setdefault("fake_dirs", set())
    modes: dict[str, str] = asb.__dict__.setdefault("fake_modes", {})
    if argv[:3] == ["bash", "-c", ea.PUT_STAGE_SCRIPT] and argv[-1].endswith("XXXXXXXXXX"):
        asb.tmp_seq += 1
        path = argv[-1][:-10] + f"{asb.tmp_seq:010d}"
        dirs.add(path)
        return {**OK, "stdout": path + "\n"}
    if argv[:2] != ["bash", "-c"]:
        return None
    script, args = argv[2], argv[4:]
    if script == ea.PUT_FINALIZE_SCRIPT:
        stage, target, want, n, mode = args
        f = stage + "/data"
        if int(n) > 1:
            parts = sorted(p for p in fs if p.startswith(stage + "/p."))
            fs[f] = b"".join(fs[p] for p in parts) + (b"!" if getattr(asb, "corrupt_cat", False) else b"")
        if _sha(fs[f]) != want:
            return {**OK, "exit_code": ea.EXIT_SHA_MISMATCH, "stdout": "DOT_BRIDGE_SHA_MISMATCH\n"}
        if _is_dir(fs, target, dirs):
            return {**OK, "exit_code": ea.EXIT_TARGET_IS_DIR, "stdout": "DOT_BRIDGE_TARGET_IS_DIR\n"}
        if target not in fs and mode:
            modes[target] = mode
        fs[target] = fs.pop(f)
        for part in [p for p in fs if p.startswith(stage + "/")]:
            del fs[part]
        dirs.discard(stage)
        return OK
    if script in (ea.UPLOAD_PROBE_SCRIPT, ea.STAT_SCRIPT):
        (path,) = args
        if script == ea.UPLOAD_PROBE_SCRIPT and path not in fs and not _is_dir(fs, path, dirs):
            return {**OK, "exit_code": 44, "stdout": "DOT_BRIDGE_MISSING\n"}
        if path not in fs:
            return {**OK, "exit_code": 2, "stderr": "DOT_BRIDGE_NOT_A_FILE"}
        return {**OK, "stdout": f"{len(fs[path])}\n{_sha(fs[path])}  -\n"}
    if script == ea.SPLIT_SCRIPT:
        size, path = int(args[0]), args[1]
        asb.tmp_seq += 1
        d = f"/tmp/dot_bridge-pull.{asb.tmp_seq:010d}"
        data = fs[path]
        for n in range(max(1, (len(data) + size - 1) // size)):
            fs[f"{d}/p.{n:06d}"] = data[n * size : (n + 1) * size]
        return {**OK, "stdout": d + "\n"}
    if script == ea.READ_PROBE_SCRIPT:
        path, cap = args[0], int(args[1])
        if path not in fs:
            return {**OK, "exit_code": 1, "stderr": "stat: cannot stat"}
        out = f"{len(fs[path])}\n"
        if len(fs[path]) > cap:
            asb.tmp_seq += 1
            d = f"/tmp/dot_bridge-read.{asb.tmp_seq:010d}"
            fs[d + "/head"] = fs[path][:cap]
            out += d + "\n"
        return {**OK, "stdout": out}
    return None
