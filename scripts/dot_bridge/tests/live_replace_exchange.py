# SPDX-License-Identifier: 0BSD
"""Exercise both ends of the transfer as winners, including the next SSH command."""

import sys

from replace_drill import run


def drill(left, right):
    for source, winner in ((left, right), (right, left)):
        source.run("seed-save")
        digest = source.send(winner, "input")
        for victim in ("installer", "keeper", "both", "both-job", "both-command"):
            winner.run("interrupt", digest, victim)
            # A new SSH session must see the saved bytes before it does anything.
            if winner.ssh("cat", winner.root + "-work") != "saved":
                raise ValueError("save displaced")
            winner.run("verify", digest)


if __name__ == "__main__":
    sys.exit(run(drill, sys.argv[1:]))
