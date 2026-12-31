# SPDX-License-Identifier: 0BSD
"""Open a conversation through the saved gateway pool on each side of the upgrade."""

import sys
from pathlib import Path

from dot_bridge import __version__
from dot_bridge.affinity import Affinity, Route
from dot_bridge.profiles import MANAGED_PRINCIPAL, load_dot_pool, resolve_profile

mode, home = sys.argv[1], Path(sys.argv[2])
pool = load_dot_pool(resolve_profile(codex_home=home), "team")
member = pool.members[1]
store = Affinity(pool.root)
with store.lock(
    scope=MANAGED_PRINCIPAL,
    deadline=None,
    revision=pool.revision,
    explicit="ongoing",
    fallback="ongoing",
    previous="",
    prefixes=[],
    outputs=[],
) as conversation:
    route = Route(pool.revision, account=member.account, binding="continued", replayable=True)
    if mode == "start":
        assert __version__ == "0.2.2" and not conversation.generation
        conversation.save(route, response="first")
    else:
        assert mode == "resume" and __version__ == "0.2.3"
        assert conversation.route == route and conversation.response == "first"
        conversation.save(conversation.route, response="next")
