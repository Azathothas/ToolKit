# SPDX-License-Identifier: 0BSD
"""Durable evidence needed before suggesting retirement of a rescued generation."""

import hashlib

from . import delivery_files
from .dots_workers import admission_action


def answer(turn, member):
    parts = turn.get("parts")
    return (parts.get(member) if parts else turn.get("text")) or ""


def questions(row):
    """Unanswered questions belong to the latest admitted turn of each member."""
    latest = {}
    for turn in sorted(row["turns"], key=lambda t: t["turn"]):
        if turn.get("follow_up") == "dropped":
            continue
        for member in members(row, turn):
            info = ((turn.get("settings") or {}).get("confirmed") or {}).get(member, {})
            if info.get("error_code", turn.get("error_code")) == "not_submitted":
                continue
            if info.get("status", turn["status"]) == "needs_input":
                latest[member] = turn
            else:
                latest.pop(member, None)
    return latest


def progress(row, turn, member):
    receipt = row.get("answer_reads", {}).get(str(turn["turn"]), {}).get(member)
    if isinstance(receipt, dict) and receipt["digest"] == hashlib.sha256(answer(turn, member).encode()).hexdigest():
        return receipt["end"]
    return 0


def record(row, reads, inspected=()):
    for number, member in inspected:
        seen = row.setdefault("inspected", {}).setdefault(str(number), [])
        if member not in seen:
            seen.append(member)
    for number, member, end, digest in reads:
        offsets = row.setdefault("answer_reads", {}).setdefault(str(number), {})
        old = offsets.get(member)
        if isinstance(old, dict) and old["digest"] == digest:
            end = max(end, old["end"])
        offsets[member] = dict(end=end, digest=digest)


def displayed(row, turn, targets, page, offset=0):
    """Only the contiguous text actually displayed counts. Compact collection is separate."""
    if page.get("text_omitted") or "text" not in page:
        return []
    reads = []
    for member in targets:
        body = answer(turn, member)
        if not body or progress(row, turn, member) >= len(body):
            continue
        digest = hashlib.sha256(body.encode()).hexdigest()
        if not turn.get("assignment") and turn.get("parts"):
            if page.get("eof") and not offset and body in page["text"]:
                reads.append((turn["turn"], member, len(body), digest))
        elif offset <= progress(row, turn, member) and body.startswith(page["text"], offset):
            reads.append((turn["turn"], member, offset + len(page["text"]), digest))
    return reads


def members(row, turn):
    names = turn.get("helpers") or turn.get("parts") or row.get("helpers") or [row["name"]]
    return [h for h in names if h not in row.get("released_names", ())]


def published(turn, plan, member, item):
    if item.get("generated") or not plan:
        field = "published_images" if item.get("generated") else "published_artifacts"
        receipts = turn.get(field, {}).get(member, {})
    else:
        receipts = plan.get("exported", {})
    return receipts.get(item["path"]) == item["sha256"]


def remaining(row, plan, member):
    """A question can pass its missing declaration to a subsequent admitted answer."""
    keys = plan.get("continued_by", {})
    accepted = {}
    for t in row["turns"]:
        if t["turn"] not in keys.values():
            continue
        info = ((t.get("settings") or {}).get("confirmed") or {}).get(member, {})
        if info.get("status", t["status"]) in ("completed", "needs_input"):
            successor = row.get("captures", {}).get(str(t["turn"]), {}).get(member, {})
            accepted[t["turn"]] = successor.get("paths", ())
    return [
        p for p in plan.get("paths", ()) if p not in plan.get("items", {}) and p not in accepted.get(keys.get(p), ())
    ]


def retry_key(row, member, number, tool):
    return hashlib.sha256(f"retry-{tool}:{row['id']}:{member}:{number}".encode()).hexdigest()[:24]


def retry_fields(row, turn, member):
    saved = row.get("original_calls", {}).get(str(turn["turn"]), {})
    spawn = saved.get("tool") == "spawn" or turn.get("retry_spawn") or turn["turn"] == 1
    required = list(saved.get("required", ()))
    if not required:
        required = [
            "assignments" if spawn and row.get("helpers") != [row["name"]] else "prompt" if spawn else "message"
        ]
        required.extend(turn.get("retry_required", ()))
        if turn.get("request_key_reusable") or turn.get("follow_up") == "dropped":
            required.append("request_key")
    if turn.get("error_code") == "input_upload_failed":
        required.append("files")
    args = dict(turn.get("retry_arguments", {}))
    receipt = turn.get("submission_evidence", {}).get(member, {})
    for field in ("timeout_s", "queue_timeout_s"):
        if field in required and field in receipt:
            args.setdefault(field, receipt[field])
    reusable = bool(turn.get("request_key_reusable") and (spawn or turn.get("retry_target") or member == row["name"]))
    args["name"] = row["name"] if spawn else turn.get("retry_target") or member
    if not reusable:
        args["request_key"] = retry_key(row, member, turn["turn"], "spawn" if spawn else "send")
    return dict(
        tool="agent_spawn" if spawn else "agent_send",
        arguments=args,
        required=list(dict.fromkeys(required)),
        reusable=reusable,
        repeated=saved.get("retry", False),
    )


def observations(row, store):
    """Materialize evidence once per turn/member. No calls are selected here."""
    turns = list(row.get("turns", ()))
    if partial := row.get("partial_batch"):
        turns.append(partial)
    turns.sort(key=lambda t: t["turn"])
    asking = questions(dict(row, turns=turns))
    latest = {h: t["turn"] for t in turns for h in members(row, t) if t.get("follow_up") != "dropped"}
    repairs = {(h, n) for t in turns for h in members(row, t) if (n := delivery_files.repair_turn(row, h, t["turn"]))}
    for t in turns:
        number = t["turn"]
        key = str(number)
        for h in members(row, t):
            info = ((t.get("settings") or {}).get("confirmed") or {}).get(h, {})
            status = info.get("status", t["status"])
            if status in ("running", "queued", "stopping"):
                continue
            code = info.get("error_code") or (t.get("error_code") if not t.get("parts") else None)
            diagnostics = info.get("diagnostics") or (t.get("diagnostics") if not t.get("parts") else None) or {}
            if diagnostics.get("helper_diagnostics") and not info.get("diagnostics"):
                # Aggregate legacy failures cannot prove this member was rejected.
                diagnostics = {}
            receipt = (t.get("submission_evidence") or {}).get(h, {})
            plan = row.get("captures", {}).get(key, {}).get(h, {})
            text_outputs = row.get("text_outputs", {}).get(key, {}).get(h, [])
            item = dict(name=h, turn=number)
            body = answer(t, h)
            cancelled = t.get("outcome") == "cancelled_by_request" or info.get("outcome") == "cancelled_by_request"
            unsent = (
                code == "not_submitted"
                or t.get("follow_up") == "dropped"
                or (code and admission_action(diagnostics) == "retry")
            )
            # A missing coordinator answer says nothing about whether that
            # assignment ran. Direct acquisition diagnostics predate the fallback.
            if code == "dots_incomplete":
                unsent = False
                item.update(uncertain=True, inspected=h in row.get("inspected", {}).get(key, ()))
            if unsent and not cancelled:
                if latest.get(h, number) <= number and (h, number) not in repairs:
                    item["unsent"] = retry_fields(row, t, h)
                yield item
                continue
            if asking.get(h) is t and body:
                missing = remaining(row, plan, h)
                if text_outputs:
                    present, _ = delivery_files._digests(store, row, h, number, body)
                    missing = [p for p in text_outputs if p not in present]
                item.update(question=body, missing=missing)
            if body and (offset := progress(row, t, h)) < len(body):
                item["offset"] = offset
                if code in ("turn_timeout", "stream_lost"):
                    item["draft"] = True
            if not cancelled and (
                status == "interrupted"
                or info.get("unresolved")
                or (not t.get("parts") and t.get("unresolved"))
                or diagnostics.get("submission") == "unknown"
                or (
                    status == "failed"
                    and not (
                        receipt.get("state") == "admitted" or diagnostics.get("submission") in ("admitted", "rejected")
                    )
                )
            ):
                item.update(uncertain=True, inspected=h in row.get("inspected", {}).get(key, ()))
                if diagnostics.get("error_stage") == "start" and diagnostics.get("submission") == "unknown":
                    item["uncertain_start"] = True
            if text_outputs and number == latest.get(h) and status == "completed":
                manifest = delivery_files.evidence(store, row, t, h)
                if manifest.get("outputs_incomplete"):
                    item.update(
                        text_missing=manifest["missing_outputs"],
                        outputs=text_outputs,
                        repair_key=delivery_files.repair_key(row, h, number),
                        repaired=(h, number) in repairs,
                    )
            if plan or info.get("artifacts"):
                files = dict(plan.get("items", {}))
                files.update({i["path"]: i for i in info.get("artifacts", ()) if i.get("generated") or not plan})
                verified = [i for i in files.values() if store.available(row["id"], number, i)]
                item["unpublished"] = [i["path"] for i in verified if not published(t, plan, h, i)]
                if len(verified) != len(files):
                    gone = plan.get("retired") or plan.get("capture_error") in ("worker_lost", "cloud_env_expired")
                    item.update(unverified="damaged", stop=bool(plan.get("rechecked") or gone or not plan))
                if plan and not plan.get("paths"):
                    item.update(unverified="missing manifest", stop=not plan.get("manifest_hash"))
                missing = remaining(row, plan, h)
                unknown = store.unpinned_history(row, number, h, plan, missing)
                for path in missing:
                    attempt = plan.get("attempts", {}).get(path, {})
                    cause = attempt.get("cause", "not_tried")
                    if cause == "missing_in_workspace" and not plan.get("capture_error") and path not in unknown:
                        item.setdefault("absent", []).append(path)
                    else:
                        item["unverified"] = "unverified_history" if path in unknown else cause
                        if (
                            path in unknown
                            or cause == "workspace_gone"
                            or attempt.get("tries", 0) >= 2
                            or plan.get("rechecked")
                        ):
                            item["stop"] = True
                digest = hashlib.sha256(str(item["unpublished"]).encode()).hexdigest()[:8]
                item["dest"] = f"rescue-{row['id'][:12]}/{number}/{h}-{digest}"
            yield item


def outstanding(row):
    return {
        (key, member, path): state.get("attempts", {}).get(path, {}).get("tries", 0)
        for key, plans in row.get("captures", {}).items()
        for member, state in plans.items()
        if not state.get("retired") and member not in row.get("released_names", ())
        for path in remaining(row, state, member)
        if state.get("attempts", {}).get(path, {}).get("cause") == "missing_in_workspace"
    }
