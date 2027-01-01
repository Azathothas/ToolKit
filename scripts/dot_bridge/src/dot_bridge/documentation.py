# SPDX-License-Identifier: 0BSD
"""Reconcile client documentation. The remote plan carries the same standalone transaction."""

import hashlib
from pathlib import Path

from .profile_paths import creation_mode, make_directory
from .capabilities import CAPABILITIES, INDEX
from .distribution import resource
from .errors import ValidationError

LEGACY = (
    "f488c447fce646dcfab523cfe111761c9915ae79f15392dea49e435dec28ed78",  # PinnedSha256 of a known legacy skill
    "4579a8761c786530b1a41d699e091364ba709bdb1093441c5e715fb79bfb98b1",  # PinnedSha256 of a known legacy skill
    "0c51f213ee5c13cef7dcdeda4f2143bb7fe44770a6575156fbabc583bde7e9f3",  # PinnedSha256 of a known legacy skill
)
LEGACY_HINT = """<!-- dot_bridge:begin -->
For delegated coding work, use the dot-bridge skill and its agent_spawn tool.
Check the reported route, model and effort before relying on the result.
<!-- dot_bridge:end -->
"""


def stamped(body: str) -> str:
    digest = hashlib.sha256(body.encode()).hexdigest()
    mark = f"<!-- bridge-sha256: PinnedSha256={digest} -->\n"
    if body.startswith("---\n"):
        head, tail = body.split("\n---\n", 1)
        return head + "\n---\n" + mark + tail
    return body.replace("<!-- dot_bridge:begin -->\n", "<!-- dot_bridge:begin -->\n" + mark)


HINT = stamped("<!-- dot_bridge:begin -->\n" + INDEX + "\n<!-- dot_bridge:end -->\n")


def bundle(target="codex"):
    result = {}
    for name in CAPABILITIES:
        path = f"skills/{name}/SKILL.md"
        result[path] = resource("SKILL.md" if name == "dot-bridge" else path).read_text(encoding="utf-8")
    if target != "agents":
        result["AGENTS.md" if target == "codex" else "CLAUDE.md"] = HINT
    return result


def reconcile(
    home,
    documents,
    legacy,
    old_hint,
    *,
    preview=False,
    inspect_only=False,
    force=False,
    remove=False,
    detach=False,
    strict=False,
    no_agents_md=False,
    preserve_other_receipts=False,
    keep_removed_claude_hint=False,
):
    """Use only the standard library here. remote-mcp sends this function to the operator."""
    import hashlib
    import json
    import os
    import re
    import secrets
    import tempfile
    import time
    from contextlib import ExitStack
    from pathlib import Path

    state = home / ".dot_bridge"
    manifest = state / "docs.json"
    pending = state / "docs.pending"
    lock = state / "docs.lock"

    def linked(path):
        return path.is_symlink() or (path.exists() and getattr(path.lstat(), "st_reparse_tag", 0) == 0xA0000003)

    def digest(data):
        return hashlib.sha256(data).hexdigest()

    def content(text):
        mark = re.compile(r"^<!-- bridge-sha256: PinnedSha256=([a-f0-9]{64}) -->\n", re.M)
        stamps = mark.findall(text)
        actual = digest(mark.sub("", text).encode())
        return actual, stamps == [actual]

    def snapshot(path):
        if not path.exists():
            return None
        if not path.is_file():
            raise ValueError(f"Expected a regular file at {path}")
        return path.read_bytes()

    def atomic(path, data, *, previous=...):
        make_directory(path.parent, parents=True, exist_ok=True)
        staged = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
                staged = Path(tmp.name)
                tmp.write(data)
            if snapshot(staged) != data:
                raise ValueError(f"Staging failed for {path}")
            # Windows refuses the rename while a scanner or reader holds either file.
            for delay in (0.05, 0.1, 0.2, 0.4, 0.8, 1.6, 3.2, None):
                if previous is not ... and (linked(path) or linked(path.parent) or snapshot(path) != previous):
                    raise ValueError(f"{path.name} changed while staging")
                try:
                    staged.replace(path)
                    break
                except OSError as exc:
                    if delay is None or getattr(exc, "winerror", None) not in (5, 32, 33):
                        raise
                    time.sleep(delay)
        finally:
            if staged is not None:
                staged.unlink(missing_ok=True)

    def imported_block(path, text, pattern):
        """Read standalone Claude imports only within this profile or the default config."""
        roots = (home.resolve(), (Path.home() / ".claude").resolve())
        seen = {path.resolve()}
        queue = [(path.parent, text, 0)]
        while queue:
            parent, source, depth = queue.pop(0)
            if depth >= 5:
                continue
            fence = None
            for line in source.splitlines():
                line = line.strip()
                if line.startswith(("```", "~~~")):
                    if not fence:
                        fence = line[:3]
                    elif line.startswith(fence):
                        fence = None
                    continue
                if fence or not line.startswith("@") or len(line) < 2:
                    continue
                name = line[1:].strip()
                if name.startswith(("//", "\\\\")) or (name.startswith("~") and not name.startswith(("~/", "~\\"))):
                    continue
                try:
                    target = (parent / Path(name).expanduser()).resolve()
                    if target in seen or not any(target.is_relative_to(root) for root in roots):
                        continue
                    if len(seen) >= 65:
                        return None
                    seen.add(target)
                    if not target.is_file() or target.stat().st_size > 1024 * 1024:
                        continue
                    child = target.read_text(encoding="utf-8-sig")
                except (OSError, RuntimeError, ValueError):
                    continue
                if re.search(pattern, child):
                    return str(target)
                queue.append((target.parent, child, depth + 1))
        return None

    def plan(key, desired, remove):
        path = home / key
        hint = "/" not in key
        links = [p for p in (path, path.parent, path.parent.parent) if p != home and p != home.parent and linked(p)]
        shared = bool(links)
        expected, valid = content(desired)
        if not valid:
            raise ValueError(f"Invalid package stamp for {key}")
        before = snapshot(path)
        raw = before or b""
        try:
            text, foreign = raw.decode("utf-8-sig"), False
        except UnicodeDecodeError:
            # An editor saved it in another encoding. It is an edited file, and the other documents still update.
            text, foreign = raw.decode("utf-8-sig", errors="replace"), True
        left = right = ""
        current = text
        conflict = None
        if hint:
            pattern = r"(?m)^<!-- dot_bridge:begin -->\r?\n[\s\S]*?^<!-- dot_bridge:end -->(?:\r?\n|\Z)"
            match = re.search(pattern, text)
            if text.count("<!-- dot_bridge:"):
                if not match or text.count("<!-- dot_bridge:") != 2:
                    conflict = "malformed or repeated managed markers"
                else:
                    left, current, right = text[: match.start()], match[0], text[match.end() :]
            else:
                if any(n in text for n in ("worker_spawn", "agent_spawn")) and re.search("dot[-_]bridge", text, re.I):
                    conflict = "unmanaged guidance"
                left, current = text, ""
                if key == "CLAUDE.md" and (source := imported_block(path, text, pattern)):
                    # Never take ownership of imported content, including on force or uninstall.
                    row = dict(
                        status="imported",
                        action="none",
                        imported_from=source,
                        path=os.path.abspath(path),
                        creates_folder=False,
                        shared=shared,
                        problem=None,
                        backup_path=None,
                        actual=None,
                        expected=expected,
                    )
                    return row, path, before, raw
                if keep_removed_claude_hint and key == "CLAUDE.md" and key in receipts[0]:
                    conflict = "Previously installed guidance was removed. Run install-mcp to restore it."
        if hint and foreign:
            # The user's own text shares this file, so not even force may write a decoded copy of it.
            conflict = "not UTF-8 text. Save it as UTF-8 and repeat the command"
        normalized = current.replace("\r\n", "\n")
        actual, intact = content(normalized)
        raw_hash = digest(current.encode()) if hint else digest(raw)
        known = normalized == old_hint if hint else digest(normalized.encode()) in legacy
        owned = any(
            record.get(key, {}).get("content") == actual and record[key].get("raw") == raw_hash and intact
            for record in receipts
        )
        status = "modified"
        if not conflict:
            if before is None or (hint and not current):
                status = "missing"
            elif normalized == desired:
                status = "current"
            elif known or owned:
                status = "stale"
            elif not force:
                conflict = "contents differ. Review the edits or use --force to back up and replace"
        action = "none"
        if remove:
            if status != "missing":
                action = "uninstall"
        elif status != "current":
            action = "install" if status == "missing" else "replace"
        if conflict == "unmanaged guidance":
            action = "none"
        if shared and action != "none":
            if detach and links == [path.parent] and not hint:
                action = "detach-link"
                conflict = None
            elif force and not remove and not hint and not detach and path.is_file():
                action = "refresh-link-target"
                path = path.resolve(strict=True)
            else:
                import shlex

                target = (
                    "claude-code" if "CLAUDE.md" in documents else "codex" if "AGENTS.md" in documents else "agents"
                )
                argv = ["dot_bridge"]
                if target == "codex":
                    argv += ["--codex-home", str(home.absolute())]
                argv += ["install-skill", "--target", target, "--force"]
                if target == "claude-code":
                    argv += ["--claude-config-dir", str(home.absolute())]
                command = (
                    "& " + " ".join("'" + a.replace("'", "''") + "'" for a in argv)
                    if os.name == "nt"
                    else shlex.join(argv)
                )
                conflict = (
                    f"shared link to {path.resolve().parent}. Use --detach-link for a skill folder "
                    f"or refresh its source with {command}"
                )
        if conflict:
            # User instructions without managed markers never belong to the installer.
            if strict and not inspect_only and conflict != "unmanaged guidance":
                raise ValueError(f"{key}: {conflict}")
            action = "none"
        newline = "\r\n" if "\r\n" in (current or text) else "\n"
        if hint and left and not current and not remove:
            left += newline if left.endswith("\n") else newline * 2
        span = "" if remove else desired.replace("\n", newline)
        payload = (left + span + right).encode()
        if raw.startswith(b"\xef\xbb\xbf"):
            payload = b"\xef\xbb\xbf" + payload
        if action == "none":
            payload = raw
        writes = action not in ("none", "uninstall", "detach-link")
        row = dict(
            status=status,
            action=action,
            # The absolute file this row reads and writes, and whether a write must create its folder.
            path=os.path.abspath(path),
            creates_folder=writes and not path.parent.is_dir(),
            shared=shared,
            problem=conflict,
            backup_path=None,
            # No hash for a missing file or block (the empty-input hash reads like an empty file).
            actual=None if status == "missing" else actual,
            expected=expected,
        )
        if status == "modified" and not inspect_only and not hint:
            from difflib import SequenceMatcher

            packaged, local = desired.splitlines(), normalized.splitlines()
            same = sum(block.size for block in SequenceMatcher(None, packaged, local).get_matching_blocks())
            row["diff_summary"] = {"added": len(local) - same, "removed": len(packaged) - same}
        if not remove and not conflict:
            after = span.encode() if hint and action != "none" else current.encode() if hint else payload
            next_manifest[key] = {"content": expected, "raw": digest(after)}
        elif conflict and key in receipts[0]:
            next_manifest[key] = receipts[0][key]
        return row, path, before, payload

    if any(linked(p) for p in (state, manifest, pending, lock)):
        raise ValueError("Shared documentation state")
    with ExitStack() as stack:
        if not preview and not inspect_only:
            if remove and not state.exists() and not any((home / key).exists() for key in documents):
                return reconcile(home, documents, legacy, old_hint, preview=True, remove=True)
            make_directory(state, parents=True, exist_ok=True)
            fd = os.open(
                lock, os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), creation_mode(lock, 0o666)
            )
            handle = stack.enter_context(os.fdopen(fd, "a+b"))
            if os.name == "posix":
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX)
            else:
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        receipts = [json.loads(snapshot(p) or b"{}") for p in (manifest, pending)]
        if any(not isinstance(r, dict) or any(not isinstance(v, dict) for v in r.values()) for r in receipts):
            raise ValueError("Invalid documentation manifest")
        # A profile can own the physical skills used by another host. A skills-only
        # update must keep the owner's receipts for unrelated managed documents.
        next_manifest = {k: v for k, v in receipts[0].items() if k not in documents} if preserve_other_receipts else {}
        omit = no_agents_md or any(r.get("AGENTS.md", {}).get("disabled") for r in receipts)
        plans = {key: plan(key, value, remove or (omit and key == "AGENTS.md")) for key, value in documents.items()}
        # This skill has a new name since 0.2.0. Remove the installed copy with its receipt; keep one that was edited.
        # An edited block keeps its text, so it can still name the old skill. Then both stay until the block is
        # resolved.
        retired = "skills/dot-bridge-cloud/SKILL.md"
        if retired in receipts[0] and any(key.startswith("skills/") for key in documents):
            problems = [plans[key][0]["problem"] for key in documents if "/" not in key]
            if any(p and p != "unmanaged guidance" for p in problems):
                next_manifest[retired] = receipts[0][retired]
            else:
                plans[retired] = plan(retired, next(v for k, v in documents.items() if k.startswith("skills/")), True)
        if omit and not remove:
            next_manifest.setdefault("AGENTS.md", {})["disabled"] = True
            if inspect_only and "AGENTS.md" in plans and plans["AGENTS.md"][0]["status"] == "missing":
                del plans["AGENTS.md"]
        rows = {key: entry[0] for key, entry in plans.items()}
        if preview or inspect_only:
            return rows
        encoded = json.dumps(next_manifest, sort_keys=True).encode()
        if snapshot(manifest) == encoded and not pending.exists() and all(r["action"] == "none" for r in rows.values()):
            return rows
        atomic(pending, encoded)
        for key, (row, path, before, payload) in plans.items():
            action = row["action"]
            if action == "none":
                continue
            if snapshot(path) != before:
                raise ValueError(f"{key} changed during update")
            if action == "detach-link":
                backup = state / ("skill-link-" + secrets.token_hex(6))
                path.parent.rename(backup)
                row["backup_path"] = str(backup)
            elif action == "uninstall" and not payload:
                # Keep the actual directory entry, including an editor's last save or open descriptor.
                with tempfile.NamedTemporaryFile(
                    dir=path.parent, prefix=path.name + ".dot_bridge-backup-", delete=False
                ) as tmp:
                    backup = Path(tmp.name)
                try:
                    path.replace(backup)
                except OSError:
                    backup.unlink(missing_ok=True)
                    raise
                row["backup_path"] = str(backup)
                if linked(backup) or snapshot(backup) != before:
                    raise ValueError(f"{key} changed during uninstall. Recover the saved file from {backup}")
                continue
            elif before is not None:
                backup = path.with_name(path.name + ".dot_bridge-backup-" + secrets.token_hex(6))
                atomic(backup, before)
                row["backup_path"] = str(backup)
            if action != "detach-link" or payload:
                atomic(path, payload, previous=None if action == "detach-link" else before)
        for key, (row, path, _, payload) in plans.items():
            if not row["problem"] and (snapshot(path) or b"") != payload:
                raise ValueError(f"Installed verification failed for {key}")
        atomic(manifest, encoded)
        pending.unlink()
        return rows


def refresh(root: Path, target="codex", **options):
    try:
        return reconcile(root, bundle(target), LEGACY, LEGACY_HINT, **options)
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValidationError(f"Documentation update failed: {exc}") from exc


def inspect_docs(root: Path, target="codex"):
    try:
        rows = refresh(root, target, inspect_only=True)
        return {key: {k: v for k, v in row.items() if k != "action"} for key, row in rows.items()}
    except ValidationError:
        return {key: {"status": "unverified"} for key in bundle(target)}
