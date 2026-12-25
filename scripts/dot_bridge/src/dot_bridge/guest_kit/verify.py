"""Verify every executable input at use time. The package contains only public pins."""

import hashlib
import re
import stat
from pathlib import Path


def read_pins():
    entries = {}
    for line in Path(__file__).with_name("pins.env").read_text().splitlines():
        if not line or line.startswith("#"):
            continue
        key, value = line.removesuffix(" PinnedSha256").split("=", 1)
        if not re.fullmatch("PIN_[A-Z0-9_]+", key) or not re.fullmatch("[0-9a-f]{64}", value) or key in entries:
            raise ValueError("invalid pin file")
        entries[key] = value
    return entries


def accepted(pins, key):
    """The current pin, and those before it: a snapshot that was baked earlier holds them."""
    older = ("PIN_" + key + "_PREVIOUS", "PIN_" + key + "_PACKAGED_V")
    return {pins["PIN_" + key], *(value for name, value in pins.items() if name.startswith(older))}


def verify(path, expected):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or path.resolve(strict=True) != path or info.st_mode & 0o022:
        raise ValueError(f"unsafe guest input {path.name}")
    with path.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() not in ({expected} if isinstance(expected, str) else expected):
            raise ValueError(f"guest input digest mismatch for {path.name}")


def verify_kit(inbox, *, podnet=False):
    pins = read_pins()
    inputs = {
        "setup.sh": "SETUP_SH",
        "kit.pin": "KIT_PIN",
        "e2fsck": "E2FSCK",
        "resize2fs": "RESIZE2FS",
        "debugfs": "DEBUGFS",
    }
    if podnet:
        inputs["podnet"] = "PODNET"
    for name, label in inputs.items():
        verify(inbox / name, accepted(pins, label))
