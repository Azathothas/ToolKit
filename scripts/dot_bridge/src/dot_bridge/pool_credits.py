# SPDX-License-Identifier: 0BSD
"""Per-member billing for a model explicitly assigned both types of credits."""

from . import codex_limits, dot_limits
from .errors import ValidationError


class MemberCredits:
    def __init__(self, homes):
        self.dot_homes = frozenset(homes)

    def limits(self, home):
        return dot_limits if home in self.dot_homes else codex_limits

    def health(self, home):
        limits = self.limits(home)
        state = limits.health(home)
        return dict(state, credits="dot" if limits is dot_limits else "codex") if state else {}

    def member_evidence(self, home):
        return self.limits(home).member_evidence(home)

    blocked = staticmethod(dot_limits.blocked)

    @staticmethod
    def refusal(state):
        limits = dot_limits if state["credits"] == "dot" else codex_limits
        return limits.refusal(state)


def assignments(entries, models, members):
    names = {member.profile.name: member.profile.codex_home for member in members}
    result = {}
    for entry in entries:
        model, sep, name = entry.partition("=")
        if not sep or model not in models or name not in names:
            raise ValidationError("Use --dot-model-member MODEL=PROFILE with a named Codex model and a pool member.")
        result.setdefault(model, set()).add(names[name])
    return result
