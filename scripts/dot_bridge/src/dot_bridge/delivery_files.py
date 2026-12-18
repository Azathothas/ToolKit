# SPDX-License-Identifier: 0BSD
"""Evidence for file delivery, scoped to a generation, assignment and turn."""

import base64
import hashlib

from .result_files import ResultFileError, check_extraction_paths, file_block_spans, file_blocks


def blocks(store, row, member, number, body, *, incomplete=None):
    from .retained_inputs import read

    def attachment(path, binary):
        return read(store, row, member, number, path, binary, source=True)

    return file_blocks(body, attachment=attachment, incomplete=incomplete)


def verify_bytes(files, checks):
    """Verify before publication, including combined answer saves and inline receipts."""
    by_path = dict(files)
    for path, expected in checks.items():
        actual = _digest(by_path[path]) if path in by_path else None
        if actual != expected.lower():
            raise ResultFileError(
                f"SHA-256 mismatch for {path!r}. Expected {expected}, "
                f"got {actual or 'no such output'}. No files written.",
                code="file_digest_mismatch",
                details=dict(written=[], path=path, actual_sha256=actual),
            )


def _digest(content):
    return hashlib.sha256(content if isinstance(content, bytes) else content.encode()).hexdigest()


def _digests(store, row, member, number, body, *, incomplete=None):
    try:
        files = [(b.path, b.content) for b in blocks(store, row, member, number, body or "", incomplete=incomplete)]
        # Check before indexing by path, which would silently keep the last conflicting block.
        check_extraction_paths(files, [{"name": member}] * len(files), {})
        return {path: _digest(content) for path, content in files}, None
    except ResultFileError as exc:
        return {}, str(exc)


def earlier(store, row, member, number, *, managed=False):
    for old in sorted(row["turns"], key=lambda t: t["turn"], reverse=True):
        n = old["turn"]
        if n >= number:
            continue
        if managed:
            plan = row.get("captures", {}).get(str(n), {}).get(member, {})
            files = dict(plan.get("digests", {}))
            files.update({p: x["sha256"] for p, x in plan.get("items", {}).items() if not x.get("generated")})
        else:
            body = old["text"] if member == row["name"] else (old.get("parts") or {}).get(member)
            if not body:
                continue
            files, _ = _digests(store, row, member, n, body)
        if files:
            yield n, files


def repair_key(row, member, number):
    digest = hashlib.sha256(f"{row['id']}:{number}:{member}".encode()).digest()
    return base64.urlsafe_b64encode(digest[:12]).decode("ascii")


def repair_turn(row, member, number):
    key = repair_key(row, member, number)
    receipt = row.get("send_receipts", {}).get(key, {})
    if receipt.get("name") == member and receipt["turn"] > number:
        return receipt["turn"]
    return None


FRESHNESS_FIELDS = ("require_fresh", "unchanged_since_turn", "stale_outputs", "freshness_unknown", "allowed_unchanged")


def policy(row, number):
    """An explicit send policy overrides the generation default for that turn only."""
    calls = row.get("original_calls", {})
    return calls.get(str(number), {}).get("require_fresh", calls.get("1", {}).get("require_fresh"))


def risky(flags):
    return any(flags.get(key) for key in ("unchanged_since_turn", "stale_outputs", "freshness_unknown"))


def freshness(store, row, t, member):
    view = evidence(store, row, t, member)
    return {k: view[k] for k in FRESHNESS_FIELDS if k in view}


def _block_issues(body):
    paths, diagnostics = [], []
    for _ in file_block_spans(body, incomplete=paths, diagnostics=diagnostics):
        pass
    if diagnostics:
        return dict(paths=list(dict.fromkeys(paths)), error=diagnostics[0])


def inspect_completed(turn, name):
    """Keep the delimiter check with the immutable answer, including on recovery."""
    answers = turn.get("parts") or {name: turn.get("text") or ""}
    turn["file_block_issues_v5"] = {
        member: issues for member, body in answers.items() if (issues := _block_issues(body or ""))
    }


def evidence(store, row, t, member):
    number = t.get("member_turns", {}).get(member, t["turn"])
    key = str(number)
    plan = row.get("captures", {}).get(key, {}).get(member, {})
    required = row.get("text_outputs", {}).get(key, {}).get(member)
    invalid = None
    body = (t.get("parts") or {}).get(member, t.get("text")) or ""
    if "file_block_issues_v5" in t:
        issues = t["file_block_issues_v5"].get(member)
    else:
        issues = _block_issues(body) if t.get("status") == "completed" else None
    broken = issues["paths"] if issues else []
    warning = {}
    if broken:
        paths = [path for path in broken if path is not None]
        error = f"{member!r}: {issues['error']}"
        message = "Resend complete FILE blocks with matching END FILE lines."
        if paths:
            message += " Include " + ", ".join(paths) + "."
        repair = dict(name=member, expected_generation_id=row["id"], request_key=repair_key(row, member, number))
        if required:
            repair.update(outputs=list(required), message="Return the complete set of declared FILE blocks. " + error)
        else:
            repair["message"] = message
        warning = dict(
            files_incomplete=paths,
            retryable=False,
            retry_safe=False,
            files_status="incomplete",
            status="outputs_incomplete",
            outputs_incomplete=True,
            missing_outputs=paths,
            available=False,
            error_code="outputs_incomplete",
            error=error,
            repair_call=dict(tool="agent_send", arguments=repair),
        )
    if plan.get("paths"):
        # A malformed text answer does not invalidate bytes independently captured from the workspace.
        warning = {k: warning[k] for k in ("files_incomplete", "repair_call") if k in warning}
        current = {p: x["sha256"] for p, x in plan.get("items", {}).items() if p in plan["paths"]}
    elif required:
        info = ((t.get("settings") or {}).get("confirmed") or {}).get(member) or {}
        status = info.get("status", "completed") if t.get("parts") else t["status"]
        if status != "completed" or info.get("error_code"):
            return {}
        current, invalid = _digests(store, row, member, number, body, incomplete=[] if broken else None)
    else:
        return warning
    result = {"manifest_checked": invalid is None}
    if required and (missing := [p for p in required if p not in current]):
        result.update(
            status="outputs_incomplete",
            outputs_incomplete=True,
            missing_outputs=missing,
            files_status="incomplete",
            available=False,
            error_code="outputs_incomplete",
            error=invalid or "Declared FILE blocks missing.",
        )
    candidates = set(current).intersection(required) if required else set(current)
    stamps = plan.get("mtimes_ns", {})
    unknown = set()
    unchanged = {}
    if candidates:
        for n, previous in earlier(store, row, member, number, managed=bool(plan)):
            for path in candidates.intersection(previous):
                prior = row.get("captures", {}).get(str(n), {}).get(member, {})
                old_stamp = prior.get("mtimes_ns", {}).get(path)
                stamp = stamps.get(path)
                same = previous[path] == current[path]
                if (
                    plan
                    and path not in unchanged
                    and (old_stamp is None or stamp is None or stamp < old_stamp or (stamp == old_stamp and not same))
                ):
                    unknown.add(path)
                if same and (not plan or (stamp is not None and old_stamp == stamp)):
                    unchanged[path] = n
                else:
                    candidates.remove(path)
            if not candidates:
                break
    if unchanged:
        result["unchanged_since_turn"] = unchanged
    if plan:
        # A later observation cannot make a previously future-dated file trustworthy.
        start = plan.get("started_s")
        stale = []
        for path in current:
            stamp = stamps.get(path)
            observed = plan.get("observed_ns", {}).get(path)
            if not start or stamp is None or observed is None or stamp > observed:
                unknown.add(path)
            elif stamp < start * 1e9:
                stale.append(path)
        if stale:
            result["stale_outputs"] = sorted(stale)
        if unknown:
            result["freshness_unknown"] = sorted(unknown)
    strict = policy(row, number)
    if strict is not None:
        result["require_fresh"] = strict
        if not strict and unchanged:
            result["allowed_unchanged"] = sorted(unchanged)
    if warning.get("outputs_incomplete"):
        warning["missing_outputs"] = list(
            dict.fromkeys([*result.get("missing_outputs", []), *warning["files_incomplete"]])
        )
        warning["manifest_checked"] = False
    return result | warning


def incomplete(store, row, t, states=None):
    first = {}
    for member in t.get("parts") or [t.get("assignment") or row["name"]]:
        view = evidence(store, row, t, member)
        if view.get("outputs_incomplete"):
            if states and member in states:
                states[member].update(view)
            first = first or view
    return first


def check_source(row, t, member, path, digest, *, artifact=False):
    """Bind the published bytes to the original member path before strip_prefix or dest."""
    key = str(t.get("member_turns", {}).get(member, t["turn"]))
    plan = row.get("captures", {}).get(key, {}).get(member)
    if plan:
        item = plan.get("items", {}).get(path, {})
        if path in plan["paths"] and not item.get("generated") and item.get("sha256") == digest:
            return
    elif not artifact and path in row.get("text_outputs", {}).get(key, {}).get(member, ()):
        # The member check hashed this same immutable answer, including any admitted image reference.
        return
    raise ResultFileError(
        f"Cannot prove freshness for {member!r} file {path!r}. No files written.",
        details=dict(written=[], freshness_unknown=[path]),
    )


def check_blocks(row, t, member, blocks):
    for block in blocks:
        check_source(row, t, member, block.path, _digest(block.content))


def strict(row, turn, member, args):
    return args.get("require_fresh") or policy(row, turn.get("member_turns", {}).get(member, turn["turn"]))


def check_fresh(page, args, *, row, turn):
    for part in page.get("assignments") or [page]:
        if not strict(row, turn, part.get("name"), args):
            continue
        if not part.get("manifest_checked"):
            raise ResultFileError(
                "Declare outputs on agent_spawn or agent_send before requiring fresh files.", details=dict(written=[])
            )
        reasons = {k: part[k] for k in ("unchanged_since_turn", "stale_outputs", "freshness_unknown") if part.get(k)}
        if reasons:
            raise ResultFileError(
                "Fresh outputs required. Inspect this turn before exporting.",
                details=dict(reasons, written=[]),
            )
