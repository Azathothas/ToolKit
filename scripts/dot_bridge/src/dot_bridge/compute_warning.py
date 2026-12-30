# SPDX-License-Identifier: 0BSD
"""Render the last timer observation without loading the guest scanner."""


def plural(count, word):
    return f"{count} {word}{'' if count == 1 else 's'}"


def measurement(member, now):
    if seen := member.get("unsaved"):
        return dict(
            age_seconds=max(0, int(now - seen["at"])), **{k: seen[k] for k in ("files", "bytes", "complete", "other")}
        )


def amount(seen):
    scope = "complete" if seen["complete"] else "partial"
    more = " Additional Git work or jobs." if seen["other"] else ""
    return f"Unsaved: {seen['bytes']} bytes in {plural(seen['files'], 'file')} ({seen['age_seconds']} s ago, {scope}) in the folders checked.{more}"
