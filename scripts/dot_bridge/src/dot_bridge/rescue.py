# SPDX-License-Identifier: 0BSD
"""Durable evidence needed before suggesting retirement of a rescued generation."""

import hashlib

from . import advice, delivery_files, retained_inputs
from .dots_workers import admission_action, batch_text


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


def record(row, reads, inspected=(), *, acknowledge=True):
    for number, member in inspected:
        seen = row.setdefault("inspected", {}).setdefault(str(number), [])
        if member not in seen:
            seen.append(member)
    for number, member, end, digest, *offset in reads:
        offsets = row.setdefault("answer_reads", {}).setdefault(str(number), {})
        old = offsets.get(member)
        if not isinstance(old, dict) or old.get("digest") != digest:
            old = {"end": 0}
        # Persist flushed intervals, including out-of-order pages. A gap never
        # grants delivery credit. Old receipts contain only the contiguous end.
        prefix = old["end"]
        spans = []
        intervals = list(old.get("spans", []))
        if acknowledge:
            intervals.append([offset[0] if offset else 0, end])
        for start, stop in sorted(intervals):
            if start <= prefix:
                prefix = max(prefix, stop)
            elif spans and start <= spans[-1][1]:
                spans[-1][1] = max(spans[-1][1], stop)
            elif stop > start:
                spans.append([start, stop])
        receipt = offsets[member] = dict(end=prefix, digest=digest)
        cursor = max(old.get("cursor", 0), end, spans[-1][1] if spans else 0)
        if cursor > prefix:
            receipt["cursor"] = cursor
        if spans:
            # Bound sparse reads. Forgetting intermediate spans can only require a reread.
            receipt["spans"] = spans[:127] + spans[127:][-1:]


def _saved_ranges(turn, span):
    """Translate the written slice of a labelled batch into member answer offsets."""
    failed = {item["name"]: item["error_code"] for item in turn.get("failed_members", ())}
    ranges = {}
    pos = 0
    for member, body in turn["parts"].items():
        section = batch_text({member: body}, failed)
        if not turn["text"].startswith(section, pos):
            # Older or recovered drafts can use another layout. Never guess a member offset.
            return {}
        end = pos + len(section)
        start = end - len(body)
        lo, hi = max(start, span["start"]), min(end, span["end"])
        if hi > lo:
            ranges[member] = (lo - start, hi - start)
        pos = end + 2  # batch_text joins sections with two newlines.
    return ranges


def file_reads(turn, deliveries, page, args):
    """Credit the written source range of a save, or the answer covered by extraction."""
    files = page.get("written") or page.get("files")
    if not files or not page.get("text_omitted"):
        return []
    saved = files[-1]["source_span"] if page.get("save_scope") else None
    full_save = saved and page["eof"] and saved["start"] == 0
    ranges = _saved_ranges(turn, saved) if saved and not full_save and turn.get("parts") else {}
    extracted = set()
    if page.get("extract_scope") and not args.get("unpublished_only"):
        # A combined save appends the raw answer after the extracted blocks.
        blocks = files[:-1] if page.get("save_scope") else files
        extracted = {item["source_span"]["name"] for item in blocks}
    reads = []
    for source, targets, _ in deliveries:
        for member in targets:
            body = answer(source, member)
            if not body:
                continue
            if member in extracted or (full_save and body == answer(turn, member)):
                start, end = 0, len(body)
            elif member in ranges and body == answer(turn, member):
                start, end = ranges[member]
            elif saved and not turn.get("parts") and body == turn["text"]:
                start, end = saved["start"], saved["end"]
            else:
                continue
            reads.append((source["turn"], member, end, hashlib.sha256(body.encode()).hexdigest(), start))
    return reads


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
        elif body.startswith(page["text"], offset):
            reads.append((turn["turn"], member, offset + len(page["text"]), digest, offset))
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


def model_never_ran(turn, member):
    info = ((turn.get("settings") or {}).get("confirmed") or {}).get(member, {})
    diagnostics = info.get("diagnostics") or ({} if turn.get("parts") else turn.get("diagnostics")) or {}
    return (
        turn.get("turn") == 1
        and info.get("status", turn.get("status")) == "failed"
        and diagnostics.get("refused_before_execution") is True
        and diagnostics.get("error_code") == "model_unavailable"
    )


def never_remote(row, names):
    """Every turn of these members proves that the service got nothing for them, so a close needs no service."""
    kept = ("thread_id", "slot_owner", "container_started_s", "released", "cancel_archive", "dot_receipt", "tailnet")
    kept += ("inflight", "pending_turns")
    if row.get("backend") != "dots" or any(row.get(k) for k in kept):
        return False
    if any((row.get(k) or {}).get(name) for k in ("threads", "workers") for name in names):
        return False
    proven = set()
    for turn in row.get("turns") or ():
        for name in set(names).intersection(members(row, turn)):
            info = ((turn.get("settings") or {}).get("confirmed") or {}).get(name, {})
            data = info.get("diagnostics") or ({} if turn.get("parts") else turn.get("diagnostics")) or {}
            left = ("uncertain_forks", "fork_cleanup_pending", "thread_reused", "helper_diagnostics", "cleanup")
            left += ("container_lease",)
            if (
                data.get("remote_thread_created") is not False
                or data.get("remote_archive") != "not_needed"
                or any(data.get(k) for k in left)
            ):
                return False
            proven.add(name)
    return bool(names) and proven.issuperset(names)


def rejected(turn, member):
    evidence = turn.get("submission_evidence", {}).get(member, {})
    info = ((turn.get("settings") or {}).get("confirmed") or {}).get(member, {})
    data = info.get("diagnostics") or ({} if turn.get("parts") else turn.get("diagnostics")) or {}
    return (
        info.get("status", turn.get("status")) not in ("completed", "needs_input")
        and not data.get("helper_diagnostics")
        and evidence.get("state") in (None, "prepared", "rejected")
        and not evidence.get("turn_id")
        and data.get("submission") == "rejected"
        and data.get("remote_turn_created") is False
    )


def replacement_turn(row, t, member):
    """Only a verified reservation links two submissions. Later text is never proof."""
    for number, call in row.get("original_calls", {}).items():
        if call.get("retry_of") == t["turn"] and member in call.get("retry_members", [call.get("member")]):
            return int(number)
    evidence = t.get("submission_evidence") or {}
    key = (evidence.get(member) or {}).get("request_key")
    if not key and member == row["name"] and evidence:
        key = next(iter(evidence.values())).get("request_key")
    if not key:
        key = row.get("original_calls", {}).get(str(t["turn"]), {}).get("replay_key")
    if not key:
        return None
    number = (row.get("send_receipts", {}).get(key) or {}).get("turn")
    if number and number > t["turn"]:
        return number
    return next(
        (
            other["turn"]
            for other in reversed(row.get("turns", ()))
            if other["turn"] > t["turn"]
            and any(entry.get("request_key") == key for entry in other.get("submission_evidence", {}).values())
        ),
        None,
    )


def prune_replay_arguments(row):
    """Keep replay payloads only for the current retriable work of each member."""
    calls = row.get("original_calls", {})
    if not any("arguments" in call for call in calls.values()):
        return
    records = {str(t["turn"]): t for t in row.get("turns", ())}
    for key, call in calls.items():
        if "arguments" not in call:
            continue
        record = records.get(key, {})
        finished = (
            record.get("status") in ("completed", "needs_input") or record.get("outcome") == "cancelled_by_request"
        )
        replaced = bool(record) and all(replacement_turn(row, record, h) for h in members(row, record))
        if row.get("closing") or finished or replaced:
            call.pop("arguments")
        else:
            call["arguments"] = advice.bounded_arguments(call["arguments"])


def _ambiguous_legacy_retry(row, turn, member, turns):
    calls = row.get("original_calls", {})
    original = calls.get(str(turn["turn"]), {})
    if original.get("replay_key"):
        return False
    for later in turns:
        if later["turn"] <= turn["turn"] or later.get("follow_up") == "dropped" or member not in members(row, later):
            continue
        call = calls.get(str(later["turn"]), {})
        if call.get("retry_of") or call.get("replay_key"):
            continue
        if call.get("tool") and original.get("tool") and call["tool"] != original["tool"]:
            continue
        return True
    return False


def _accepted_turn(row, number):
    calls = row.get("original_calls", {})
    while (prior := calls.get(str(number), {}).get("retry_of")) and 0 < prior < number:
        number = prior
    return number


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
    args = {**saved.get("arguments", {}), **turn.get("retry_arguments", {})}
    if saved.get("interrupt") and (turn.get("diagnostics") or {}).get("fork_cleanup_pending"):
        args["interrupt"] = True
    receipt = turn.get("submission_evidence", {}).get(member, {})
    for field in ("timeout_s", "queue_timeout_s"):
        if field in required and field in receipt:
            args.setdefault(field, receipt[field])
    reusable = bool(turn.get("request_key_reusable") and (spawn or turn.get("retry_target") or member == row["name"]))
    args["name"] = row["name"] if spawn else turn.get("retry_target") or member
    if reusable and receipt.get("request_key"):
        args["request_key"] = receipt["request_key"]
    elif not reusable:
        target = args["name"]
        original_target = saved.get("arguments", {}).get("name", row["name"])
        # Selective member retries have different arguments from the batch reservation.
        stored_key = saved.get("replay_key") if target == original_target else None
        if spawn and row.get("held_workspace") and len(row["helpers"]) > 1:
            stored_key = None
        retry_target = target if turn.get("follow_up") == "dropped" else member
        args["request_key"] = stored_key or retry_key(row, retry_target, turn["turn"], "spawn" if spawn else "send")
    return dict(
        tool="worker_spawn" if spawn else "worker_send",
        arguments=args,
        required=list(dict.fromkeys(required)),
        reusable=reusable,
        repeated=bool(
            saved.get("retry")
            and not (turn.get("status") == "interrupted" and turn.get("error_code") == "not_submitted")
            and not (turn.get("follow_up") == "dropped" and turn.get("error_code") == "cancelled")
        ),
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
        batch_key = None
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
            if code == "cyber_policy":
                yield dict(item, policy_refused=latest[h] == number)
                continue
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
            if unsent and not cancelled and receipt.get("state") not in ("admitted", "dispatching"):
                replacement = replacement_turn(row, t, h)
                if (
                    not replacement
                    and not receipt.get("request_key")
                    and latest.get(h, number) > number
                    and _ambiguous_legacy_retry(row, t, h, turns)
                ):
                    # Legacy records can prove non-admission of the first attempt
                    # without identifying a subsequent manual retry.
                    item.update(
                        uncertain=True, legacy_submission=True, inspected=h in row.get("inspected", {}).get(key, ())
                    )
                    yield item
                    continue
                if not replacement and (h, number) not in repairs:
                    item["accepted_turn"] = _accepted_turn(row, number)
                    retry = item["unsent"] = retry_fields(row, t, h)
                    if (
                        retry["tool"] == "worker_spawn"
                        and retry["repeated"]
                        and len(row["helpers"]) > 1
                        and rejected(t, h)
                        and not row.get("held_workspace")
                    ):
                        original = row.get("retry_inputs", {})
                        own = [task for task in original.get("assignments", []) if task["name"] == h]
                        budget = max(
                            300, min(1800, 2 * (receipt.get("queue_timeout_s") or row.get("queue_timeout_s") or 300))
                        )
                        args = dict(original) if own else {}
                        required = list(retry["required"]) if not own else []
                        if own:
                            task = dict(own[0])
                            args["assignments"] = [task]
                            shared_hashes = args.pop("_omitted", {})
                            task_hashes = task.pop("_omitted", {})
                            if shared_hashes or task_hashes:
                                retry["omitted_hashes"] = (shared_hashes, task_hashes)
                                required.extend(shared_hashes)
                                if task_hashes:
                                    required.append("assignments")
                            attachments = {}
                            for group, values in (("files", args), ("assignments[].files", task)):
                                if descriptors := values.get("files"):
                                    del values["files"]
                                    attachments[group] = descriptors
                                    if any(
                                        not retained_inputs.retry_reference(store, row, h, number, d)
                                        for d in descriptors
                                    ):
                                        required.append(group)
                            if attachments:
                                retry["attachments"] = attachments
                        args.update(
                            name=row["name"],
                            expected_generation_id=row["id"],
                            queue_timeout_s=budget,
                            request_key=retry_key(row, h, number, "member"),
                        )
                        retry.update(arguments=args, member=h, repeated=False, required=required)
                        item["rejection_proof"] = dict(turn=number, submission="rejected", remote_turn_created=False)
                    elif retry["tool"] == "worker_spawn" and not retry["reusable"] and not row.get("held_workspace"):
                        batch_key = batch_key or retry["arguments"]["request_key"]
                        retry["arguments"]["request_key"] = batch_key
                yield item
                continue
            if model_never_ran(t, h) and not body:
                yield item
                continue
            if rejected(t, h):
                # A verified rejection can still be ineligible for retry (for
                # example, archive pending). No output declaration came due.
                yield item
                continue
            if asking.get(h) is t and body:
                missing = remaining(row, plan, h)
                if text_outputs:
                    present, _ = delivery_files._digests(store, row, h, number, body)
                    missing = [p for p in text_outputs if p not in present]
                item.update(question=body, missing=missing)
            if body and (offset := progress(row, t, h)) < len(body):
                read_receipt = row.get("answer_reads", {}).get(key, {}).get(h, {})
                item["offset"] = offset
                if (
                    isinstance(read_receipt, dict)
                    and read_receipt.get("digest") == hashlib.sha256(body.encode()).hexdigest()
                ):
                    spans = read_receipt.get("spans", [])
                    cursor = read_receipt.get("cursor", spans[-1][1] if spans else offset)
                    if cursor > offset:
                        item["ack_gap"] = dict(offset=offset, end=spans[0][0] if spans else cursor)
                        item["cursor"] = cursor
                        ranges = []
                        if cursor < len(body):
                            ranges.append(dict(action="read", offset=cursor, end=len(body)))
                        gap = offset
                        for start, stop in spans:
                            if gap < start:
                                ranges.append(dict(action="acknowledge", offset=gap, end=start))
                            gap = max(gap, stop)
                        if gap < cursor:
                            ranges.append(dict(action="acknowledge", offset=gap, end=cursor))
                        item["outstanding_ranges"] = ranges
                        if cursor < len(body):
                            item["offset"] = cursor
                        else:
                            item["gap_fill"] = True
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
            if plan or text_outputs:
                flags = delivery_files.freshness(store, row, t, h)
                if "require_fresh" in flags:
                    item["require_fresh"] = flags["require_fresh"]
                if (flags.get("stale_outputs") or (flags.get("require_fresh") and delivery_files.risky(flags))) and (
                    plan or latest.get(h) == number
                ):
                    item["freshness_warning"] = True
            if text_outputs and number == latest.get(h) and status == "completed":
                manifest = delivery_files.evidence(store, row, t, h)
                if manifest.get("outputs_incomplete"):
                    item.update(
                        text_missing=manifest["missing_outputs"],
                        extraction_error=manifest.get("error"),
                        outputs=text_outputs,
                        repair_key=delivery_files.repair_key(row, h, number),
                        repaired=(h, number) in repairs,
                    )
            if number == latest.get(h) and status == "completed" and (issues := delivery_files.damaged(row, t, h)):
                # Nobody declared these files, so they never block a close. They still need a next step.
                item.update(
                    damaged_blocks=[p for p in issues["paths"] if p is not None],
                    extraction_error=issues["error"],
                    repair_key=delivery_files.repair_key(row, h, number),
                    repaired=(h, number) in repairs,
                )
            if "text_missing" in item or "damaged_blocks" in item:
                item["inspected"] = h in row.get("inspected", {}).get(key, ())
            if plan or info.get("artifacts"):
                files = dict(plan.get("items", {}))
                files.update({i["path"]: i for i in info.get("artifacts", ()) if i.get("generated") or not plan})
                verified = [i for i in files.values() if store.available(row["id"], number, i)]
                item["unpublished"] = [i["path"] for i in verified if not published(t, plan, h, i)]
                if not item["unpublished"] and len(verified) == len(plan.get("paths", ())):
                    item.pop("freshness_warning", None)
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
