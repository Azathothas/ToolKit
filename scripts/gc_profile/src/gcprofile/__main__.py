"""`python -m gcprofile`.

Run windowless (pythonw.exe, as the Task Scheduler recipe for `keepalive
resume` does) there is no stdout or stderr, so nothing it says, a failure at
import included (a dependency a pull added, with no `uv sync` since), would be
seen anywhere: `keepalive resume` then writes both to resume.log in the data
directory, and any other command's output is discarded instead of failing on
a missing stream.
"""

import os
import sys


def _data_dir() -> str:
    """config.data_dir() without importing gc_profile (whose import may be what fails): --config, else
    GC_PROFILES_CONFIG, else ~/.gc_profiles.json, and the directory beside it named after it with `.d`."""
    config = os.environ.get("GC_PROFILES_CONFIG") or "~/.gc_profiles.json"
    words = sys.argv[1:]
    for index, word in enumerate(words):
        if word == "--":
            break
        if word == "--config" and index + 1 < len(words):
            config = words[index + 1]
        elif word.startswith("--config="):
            config = word.split("=", 1)[1]
    path = os.path.abspath(os.path.expanduser(config))
    stem = os.path.splitext(os.path.basename(path))[0]
    return os.path.join(os.path.dirname(path), stem + ".d")


def _windowless_streams() -> None:
    if sys.stdout is not None and sys.stderr is not None:
        return
    words = sys.argv[1:sys.argv.index("--")] if "--" in sys.argv else sys.argv[1:]
    stream = None
    if "keepalive" in words and "resume" in words:
        try:
            os.makedirs(_data_dir(), exist_ok=True)
            stream = open(os.path.join(_data_dir(), "resume.log"), "a", encoding="utf-8", buffering=1)
        except OSError:
            stream = None
    stream = stream or open(os.devnull, "w", encoding="utf-8")
    sys.stdout = sys.stdout or stream
    sys.stderr = sys.stderr or stream


_windowless_streams()
try:
    from .cli import main
except Exception:
    import traceback
    from datetime import datetime, timezone

    sys.stderr.write(f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ} gc_profile could not start (run `uv sync "
                     f"--frozen` in the checkout, or any launcher, which syncs):\n{traceback.format_exc()}")
    sys.stderr.flush()
    raise SystemExit(2) from None

raise SystemExit(main())
