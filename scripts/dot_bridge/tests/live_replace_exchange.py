# SPDX-License-Identifier: 0BSD
"""Exercise both ends of the transfer as winners, including the next SSH command."""

import sys

from dot_bridge.compute_exchange import probe_argv
from replace_drill import ExchangeFailure, run


def drill(left, right):
    for guest in (left, right):
        if guest.ssh(*probe_argv()) != "ready":
            raise ExchangeFailure(
                "Both guests need login-time exchange recovery, so use two guests started with the current kit."
            )
    for source, winner in ((left, right), (right, left)):
        source.run("seed-save")
        digest = source.send(winner, "input")
        for victim in ("installer", "keeper", "both", "both-job", "both-command"):
            winner.run("interrupt", digest, victim)
            # A new SSH session must see the saved bytes before it does anything.
            if winner.ssh("cat", winner.root + "-work") != "saved":
                raise ExchangeFailure(
                    "The next guest login did not restore the saved file, so inspect the pending exchange on the winner."
                )
            winner.run("verify", digest)


if __name__ == "__main__":
    sys.exit(run(drill, sys.argv[1:]))
