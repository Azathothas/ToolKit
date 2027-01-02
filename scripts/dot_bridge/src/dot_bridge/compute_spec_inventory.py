# SPDX-License-Identifier: 0BSD
"""Read guest metadata for spec export. Runs under guest Python 3.10."""

import datetime
import gzip
import json
from pathlib import Path
import re
import subprocess
import sys


def read(*argv):
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=10)
        return p.stdout.strip() if p.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def additions(since):
    # Read the package transaction records, never the command line or invoker fields.
    if not since:
        return []
    added = set()
    for log in Path("/var/log/apt").glob("history.log*"):
        opener = gzip.open if log.suffix == ".gz" else open
        try:
            with opener(log, "rt", errors="replace") as stream:
                after = False
                for line in stream:
                    if line.startswith("Start-Date:"):
                        start = " ".join(line.partition(":")[2].split())
                        after = datetime.datetime.fromisoformat(start).timestamp() >= since
                    if after and line.startswith("Install:"):
                        added.update(re.findall(r"(?:^|, )([a-z0-9][a-z0-9.+:-]*) \(", line[9:]))
        except (ValueError, OSError, EOFError):
            continue
    if not added:
        return []
    status = read("dpkg-query", "-W", r"-f=${Package}:${Architecture} ${Status}\n")
    installed = {line.split()[0] for line in (status or "").splitlines() if line.endswith(" install ok installed")}
    return sorted(added & installed)


def inspect(paths, since, clean):
    comments = [
        "Package additions are limited to installed packages recorded in retained apt history since allocation."
    ]
    found = dict(packages=additions(since), comments=comments, repo=[], git={})
    for key in ("name", "email"):
        value = read("git", "config", "--global", "--get", "user." + key)
        if value and "<redacted" not in clean(value).replace("<redacted-email>", ""):
            found["git"][key] = value
        else:
            comments.append("Global git user." + key + " was unavailable.")
    for path in paths:
        url = read("git", "-C", path, "remote", "get-url", "origin")
        ref = read("git", "-C", path, "symbolic-ref", "--short", "HEAD")
        # Suppress embedded logins before the inventory crosses the transport.
        private = (
            url
            and re.search(r"://[^/]*@|[?#]", url)
            and not (url.startswith("ssh://") and re.match(r"ssh://[\w.-]+@[\w.-]+(?::[0-9]+)?/[^?#]*$", url))
        )
        if private or any(
            value and "<redacted" in clean(value).replace("<redacted-email>", "") for value in (url, ref, path)
        ):
            comments.append("A remote with embedded credentials or URL parameters was omitted.")
        elif ref and url:
            found["repo"].append(dict(url=url, ref=ref, path=path))
        else:
            comments.append("A checkout without an identifiable branch and origin was omitted.")
    for name in (".bashrc", ".profile", ".gitconfig", ".config/git/config", ".zshrc"):
        if (Path.home() / name).is_file():
            comments.append("User file: ~/" + name)
    return found


if __name__ == "__main__":
    # The client prepends the standard-library redactor from errors.py to this file.
    print(json.dumps(inspect(json.loads(sys.argv[1]), float(sys.argv[2]), globals()["redact_text"])))
