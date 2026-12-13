# SPDX-License-Identifier: 0BSD
"""Wait for one or more delegations within the manager that started the work.

    from dot_bridge.wait_any import iter_completed, wait_any

    # Use the same scoped DelegationManager as delegate(..., wait=False).
    ids = [first["id"], second["id"]]
    result, remaining = wait_any(manager, ids, timeout=5)
    # Or consume multiple completions under one deadline.
    for result, remaining in iter_completed(manager, ids, timeout=5):
        if result is None:
            break  # remaining contains the IDs still outstanding
        print(result["id"], result["status"])

SPDX-License-Identifier: 0BSD
"""

import time
from collections.abc import Iterable, Iterator
from typing import Any

from .delegate import DEFAULT_DELEGATE_TIMEOUT, DelegationManager

_Outcome = tuple[dict[str, Any] | None, tuple[str, ...]]


def wait_any(manager: DelegationManager, ids: Iterable[str], *, timeout: float = DEFAULT_DELEGATE_TIMEOUT) -> _Outcome:
    """Return the first terminal status in input order and the other unique IDs.

    Remaining IDs may also be ready. A timeout returns (None, all_unique_ids),
    empty input returns (None, ()), and a nonpositive timeout polls once.
    Lookup errors propagate as encountered. No delegation is cancelled.
    """
    return next(iter_completed(manager, ids, timeout=timeout), (None, ()))


def iter_completed(
    manager: DelegationManager, ids: Iterable[str], *, timeout: float = DEFAULT_DELEGATE_TIMEOUT
) -> Iterator[_Outcome]:
    """Yield (terminal snapshot, remaining IDs) once per unique delegation.

    Poll in input order. Empty input yields nothing. On timeout yield one
    final (None, remaining IDs). The budget starts on first iteration and
    includes time spent consuming results. Nonpositive timeouts scan once.
    Only the supplied manager's nonblocking status operation is used. An
    in-flight lookup cannot be interrupted and lookup errors propagate.
    """
    deadline = time.monotonic() + max(0.0, timeout)
    # Leave room for follow-up polls even with a sub-100ms budget.
    interval = min(0.1, timeout / 4)
    pending = dict.fromkeys(ids)
    while pending:
        for worker_id in tuple(pending):
            if timeout > 0 and time.monotonic() >= deadline:
                yield None, tuple(pending)
                return
            snapshot = manager.status(worker_id, wait=False)
            # Match DelegationManager.list_active and its history pruning rule.
            if snapshot["status"] not in ("queued", "running"):
                del pending[worker_id]
                yield snapshot, tuple(pending)
        if not pending:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            yield None, tuple(pending)
            return
        time.sleep(min(interval, remaining))
