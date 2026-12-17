# SPDX-License-Identifier: 0BSD
"""One ordered decision over immutable observations. No registry, clock or transport access."""

from .dots_workers import read_call

DELIVERED = "Delivery complete."
UNCERTAIN_START = "The bridge failed with no tokens recorded, and the turn may or may not have started."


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
    if facts.get("lost"):  # 3
        return dict(tool="agent_adopt", arguments=target), "The owner exited. Adopt this generation."
    if facts.get("discard"):  # 4
        return dict(tool="agent_close", arguments=dict(target, discard_unread=True)), "Discard is draining. Poll close."
    if facts.get("pending"):
        args = dict(names=[facts.get("member") or name], **pin)
        return dict(tool="agent_wait", arguments=args), "Work or file collection is pending. Wait for completion."
    for item in items:  # 5
        if item.get("question"):
            if item.get("send_blocked"):
                return None, item["send_blocked"]
            args = dict(name=item["name"], **pin)
            if item.get("missing"):
                args["outputs"] = list(item["missing"])
            call = dict(tool="agent_send", arguments=args, template=True, required=["message"])
            return call, f"Answer {item['name']!r} with agent_send."
    for item in items:  # 6
        if "offset" in item:
            args = dict(ack=True)
            if item.get("draft"):
                args["allow_partial"] = True
            if item["offset"]:
                args["offset"] = item["offset"]
            return read_call(
                facts, item["name"], item["turn"], **args
            ), f"Read {item['name']!r} turn {item['turn']} with agent_result."
    for item in items:  # 7
        if item.get("unpublished"):
            if not facts.get("writable", True):
                return None, "Export requires a writable result root."
            args = dict(
                allow_partial=True,
                inline_artifacts=False,
                unpublished_only=True,
                dest=item["dest"],
            )
            if item.get("text_files"):
                args.update(extract_files=True, expected_files=item["text_files"], **item["selection"])
            else:
                args["export_artifacts"] = True
            return read_call(facts, item["name"], item["turn"], **args), f"Export {item['name']!r} turn {item['turn']}."
    for item in items:  # 8
        if cause := item.get("unverified"):
            if item.get("stop") or not facts.get("writable", True):
                return None, f"Cannot verify declared files ({cause}). Restore access before retrying."
            call = read_call(facts, item["name"], item["turn"], export_artifacts=True, inline_artifacts=False)
            if cause == "missing manifest":
                call.update(template=True, required=["expected_files"])
            else:
                call["arguments"]["dest"] = item["dest"]
            return call, "Recheck the outstanding workspace files once."
    for item in items:  # 9
        if item.get("text_missing"):
            if item.get("send_blocked"):
                return None, item["send_blocked"]
            if item.get("repaired"):
                return None, "The repair still lacks declared files. Review the answer before requesting more work."
            args = dict(
                name=item["name"],
                message="Retry.",
                outputs=list(item["outputs"]),
                request_key=item["repair_key"],
                **pin,
            )
            return dict(tool="agent_send", arguments=args), "Request the complete set of FILE blocks once."
    for item in items:  # 10
        if retry := item.get("unsent"):
            if item.get("send_blocked"):
                return None, item["send_blocked"]
            if retry.get("repeated"):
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
            tool="agent_close", arguments=dict(target, abandon=absent)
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
    if facts.get("retire") and not facts.get("member"):  # 13
        return dict(tool="agent_close", arguments=target), "Delivery complete. Close this generation."
    return None, DELIVERED


def guidance(facts):
    """Project the decision without choosing a different operation for smaller replies."""
    call, reason = decide(facts)
    if call is None and reason == DELIVERED:
        return dict(next_call=None, suggested_action=reason)
    out = dict(next_call=call, suggested_action=reason, retryable=False, retry_safe=False)
    if facts.get("lost") and call:
        out["terminal_state"] = "owner_lost"
    if call and call.get("template") and call["tool"] in ("agent_send", "agent_spawn"):
        question = next((i["question"] for i in facts["items"] if i.get("question")), None)
        if question:
            out["question"] = question
        else:
            retry = next(i["unsent"] for i in facts["items"] if i.get("unsent"))
            out.update(retryable=True, retry_safe=True, request_key_reusable=bool(retry.get("reusable")))
    return out
