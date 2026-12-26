# SPDX-License-Identifier: 0BSD
"""One ordered decision over immutable observations. No registry, clock or transport access."""

import json

from .delivery_files import repair_message
from .dots_workers import read_call

RETRY_ARGUMENT_BYTES = 2048

DELIVERED = "Delivery complete."
UNCERTAIN_START = "The bridge failed with no tokens recorded, and the turn may or may not have started."


def ordered_retries(items):
    """A replacement keeps its original queue position across another owner exit."""
    return sorted((i for i in items if i.get("unsent")), key=lambda i: i.get("accepted_turn", i["turn"]))


def decide(facts):
    """Return (tool call or None, reason). Each pass checks *all* members before the next rule."""
    name = facts["name"]
    pin = {"expected_generation_id": facts["id"]} if facts.get("id") else {}
    target = dict(name=name, **pin)
    items = facts.get("items", ())
    if facts.get("ended"):  # 1
        return None, "The requested generation ended."
    if facts.get("peer"):  # 2
        return (
            None,
            "Only the owning session can continue or close this worker. Adopt only if orphaned.",
        )
    if transfer := facts.get("transfer"):
        return transfer["next_call"], transfer["suggested_action"]
    if facts.get("lost"):  # 3
        return dict(tool="worker_adopt", arguments=target), "The owner exited. Adopt this generation."
    if facts.get("discard"):  # 4
        return dict(
            tool="worker_close", arguments=dict(target, discard_unread=True)
        ), "Discard is draining. Poll close."
    if facts.get("pending"):
        args = dict(names=[name if facts.get("batch_retry_pending") else facts.get("member") or name], **pin)
        if facts.get("batch_retry_pending"):
            return dict(
                tool="worker_wait", arguments=args
            ), "Wait for the current batch operation before retrying rejected assignments."
        reason = (
            "This turn was cancelled. Wait for the remaining work."
            if facts.get("cancelled_turn")
            else "Work or file collection is pending. Wait for completion."
        )
        return dict(tool="worker_wait", arguments=args), reason
    if outstanding := facts.get("outstanding"):
        names = ", ".join(i["name"] for i in outstanding)
        first = outstanding[0]
        return first.get("next_call") or first["next_call_template"], f"Retry unsent assignments individually: {names}."
    for item in items:  # 5
        if item.get("question"):
            if item.get("send_blocked"):
                return None, item["send_blocked"]
            args = dict(name=item["name"], **pin)
            if item.get("missing"):
                args["outputs"] = list(item["missing"])
            call = dict(tool="worker_send", arguments=args, template=True, required=["message"])
            return call, f"Answer {item['name']!r} with worker_send."
    for item in items:  # 6
        if "offset" in item:
            args = dict(ack=True)
            if item.get("draft"):
                args["allow_partial"] = True
            if item["offset"]:
                args["offset"] = item["offset"]
            if item.get("gap_fill"):
                args["limit"] = item["ack_gap"]["end"] - item["ack_gap"]["offset"]
                call = read_call(facts, item["name"], item["turn"], **args)
                call["gap_fill"] = True
                return call, f"Fill the acknowledgement gap on turn {item['turn']} at offset {item['offset']}."
            return read_call(
                facts, item["name"], item["turn"], **args
            ), f"Read {item['name']!r} turn {item['turn']} with worker_result."
    warnings = [item for item in items if item.get("freshness_warning") and item.get("require_fresh") is not False]
    for item in items:  # 7
        if item in warnings:
            continue
        if item.get("unpublished"):
            if not facts.get("writable", True):
                return None, "Export requires a writable result root."
            args = dict(
                allow_partial=True,
                unpublished_only=True,
                dest=item["dest"],
            )
            if item.get("text_files"):
                args.update(extract_files=True, expected_files=item["text_files"], **item["selection"])
            else:
                args["export_artifacts"] = True
            if "require_fresh" in item:
                args["require_fresh"] = item["require_fresh"]
            return read_call(facts, item["name"], item["turn"], **args), f"Export {item['name']!r} turn {item['turn']}."
    if warnings:
        item = warnings[0]
        return None, f"Review {item['name']!r} turn {item['turn']}. Output freshness is unverified."
    for item in items:  # 8
        if cause := item.get("unverified"):
            if item.get("stop") or not facts.get("writable", True):
                return None, f"Cannot verify declared files ({cause}). Restore access before retrying."
            call = read_call(facts, item["name"], item["turn"], export_artifacts=True)
            if "require_fresh" in item:
                call["arguments"]["require_fresh"] = item["require_fresh"]
            if cause == "missing manifest":
                call.update(template=True, required=["expected_files"])
            else:
                call["arguments"]["dest"] = item["dest"]
            return call, "Recheck the outstanding workspace files once."
    for item in items:  # 9
        if "damaged_blocks" in item or item.get("text_missing"):
            blocked = item.get("send_blocked") or (
                "The repair still lacks declared files. Review the answer before requesting more work."
                if item.get("repaired")
                else None
            )
            if blocked:
                if item.get("inspected"):
                    if facts.get("member") or any(i.get("uncertain") for i in items):
                        return None, blocked
                    return dict(
                        tool="worker_close", arguments=target
                    ), blocked + " Close it when you accept the answer."
                # Name the step that accepts the answer as it is. The inspection receipt ends the loop.
                call = read_call(facts, item["name"], item["turn"], allow_partial=True, verbose=True, ack=True)
                return call, blocked + " Read the partial answer once to accept it."
            if "damaged_blocks" in item:
                args = dict(name=item["name"], message=repair_message(item["damaged_blocks"]), **pin)
                args["request_key"] = item["repair_key"]
                return dict(tool="worker_send", arguments=args), "Request complete FILE blocks."
            args = dict(
                name=item["name"],
                message="Return the complete set of declared FILE blocks.",
                outputs=list(item["outputs"]),
                request_key=item["repair_key"],
                **pin,
            )
            cause = item.get("extraction_error") or "Declared FILE blocks missing."
            if cause != "Declared FILE blocks missing.":
                args["message"] += " " + cause
            return dict(tool="worker_send", arguments=args), cause
    if facts.get("cleanup_pending") and not facts.get("member"):
        return dict(tool="worker_close", arguments=target), "Repeat close to reconcile this generation."
    for item in ordered_retries(items):  # 10
        retry = item["unsent"]
        if item.get("send_blocked"):
            return None, item["send_blocked"]
        if retry.get("repeated"):
            if (
                retry.get("tool") == "worker_spawn"
                and not facts.get("member")
                and not any(i.get("uncertain") for i in items)
                and facts.get("retire")
            ):
                return dict(
                    tool="worker_close", arguments=target
                ), "Startup failed again. Close this generation before a new spawn."
            return None, "The retry was not submitted. Review the original arguments before trying again."
        args = dict(retry.get("arguments", {}))
        args.update(pin)
        call = dict(tool=retry["tool"], arguments=args, template=True, required=list(retry["required"]))
        key = "the same request_key" if retry.get("reusable") else "the supplied fresh request_key"
        return call, f"Call {retry['tool']} with the original arguments and {key}. Only unsent work will run."
    uncertain = [i for i in items if i.get("uncertain")]
    # Count each outstanding declaration. If two members owe the same path and one
    # arrives during close, the next close must cover only the remaining occurrence.
    absent = [p for i in items for p in i.get("absent", ())]
    if absent and not uncertain:  # 11
        if facts.get("member"):
            return None, "The batch owner must finish the remaining assignments before closing."
        return dict(
            tool="worker_close", arguments=dict(target, abandon=absent)
        ), "Recheck and abandon only the named paths."
    if uncertain:  # 12
        for item in uncertain:
            if not item.get("inspected"):
                call = read_call(facts, item["name"], item["turn"], verbose=True, ack=True)
                cause = UNCERTAIN_START if item.get("uncertain_start") else "Submission uncertain."
                return call, cause + " Inspect this turn once. Do not resend."
        if any(item.get("uncertain_start") for item in uncertain):
            return None, UNCERTAIN_START + " History did not confirm admission. Do not resend."
        return None, "Submission remains uncertain. Do not resend."
    if failure := facts.get("failed_batch_member"):
        member, turn = failure
        return read_call(facts, member, turn, verbose=True), f"Inspect the failure for {member!r} on turn {turn}."
    if facts.get("retire") and not facts.get("member"):  # 13
        return dict(tool="worker_close", arguments=target), "Delivery complete. Close this generation."
    return None, DELIVERED


def policy_guidance():
    from .errors import PolicyRefusal

    return dict(
        outcome="refused", retryable=False, retry_safe=False, next_call=None, suggested_action=PolicyRefusal.message
    )


def guidance(facts):
    """Project the decision without choosing a different operation for smaller replies."""
    if any(i.get("policy_refused") for i in facts.get("items", ())):
        return policy_guidance()
    if transfer := facts.get("transfer"):
        return transfer.copy()
    call, reason = decide(facts)
    if facts.get("close_unresolved"):
        reason += " Closing discards unresolved work. Use discard_unread=true only to accept that loss."
    if call is None and reason == DELIVERED and not facts.get("batch_counts"):
        return dict(next_call=None, suggested_action=reason)
    out = dict(next_call=call, suggested_action=reason, retryable=False, retry_safe=False)
    if call is None:
        blocked = next((i for i in facts.get("items", ()) if i.get("uncertain") or i.get("unsent")), None)
        if blocked:
            out["detail_call"] = read_call(facts, blocked["name"], blocked["turn"], verbose=True)
    if facts.get("pending_operations"):
        out["pending_operations"] = facts["pending_operations"]
    if facts.get("recovering"):
        out.update(
            generation_state="recovering",
            recovery_wait=dict(
                tool="worker_wait", arguments=dict(names=[facts["name"]], expected_generation_id=facts["id"])
            ),
        )
    if counts := facts.get("batch_counts"):
        out["batch_counts"] = counts
    if outstanding := facts.get("outstanding"):
        out["unsent_members"] = outstanding
    if call and call["tool"] == "worker_result" and "turn" in call["arguments"]:
        for item in facts.get("items", ()):
            if (
                item.get("ack_gap")
                and item["turn"] == call["arguments"]["turn"]
                and item["name"] == call["arguments"]["name"]
            ):
                out.update(
                    ack_gap=item["ack_gap"], read_cursor=item["cursor"], outstanding_ranges=item["outstanding_ranges"]
                )
                break
    if facts.get("lost") and call:
        out["terminal_state"] = "owner_lost"
    if call and (call.get("template") or outstanding) and call["tool"] in ("worker_send", "worker_spawn"):
        question = next((i["question"] for i in facts["items"] if i.get("question")), None)
        if question:
            out["question"] = question
        else:
            retry = next((i["unsent"] for i in ordered_retries(facts["items"])), {})
            out.update(retryable=True, retry_safe=True, request_key_reusable=bool(retry.get("reusable")))
    if call and call.get("template"):
        out.update(call_fields(call))
    return out


def bounded_arguments(arguments):
    """Keep the routing fields and as much of the original request as fits."""
    if len(json.dumps(arguments)) <= RETRY_ARGUMENT_BYTES:
        return arguments
    kept = arguments.copy()
    routing = {"name", "request_key", "expected_generation_id"}
    for key in sorted(kept, key=lambda k: (k in routing, -len(json.dumps(kept[k])))):
        del kept[key]
        if len(json.dumps(kept)) <= RETRY_ARGUMENT_BYTES:
            break
    return kept


def call_fields(call):
    """Only publish a literal next_call when all caller-supplied fields are available."""
    args = bounded_arguments(call["arguments"])
    missing = list(dict.fromkeys(k for k in [*call["required"], *call["arguments"]] if k not in args))
    call = dict(call, arguments=args)
    if missing:
        return dict(next_call=None, next_call_template=dict(call, required=missing))
    return dict(next_call={k: v for k, v in call.items() if k not in ("template", "required")})
