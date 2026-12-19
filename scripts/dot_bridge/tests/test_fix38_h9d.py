# SPDX-License-Identifier: 0BSD
"""rev-h9 re-review R1: library warnings and errors keep their text and traceback, redacted."""

import logging

from dot_bridge import rpc_log

TOKEN = "Bearer " + "abcdefghijklmnopqrstuvwxyz0123456789ABCDEF"


def test_library_error_keeps_message_and_traceback(tmp_path, capsys):
    path = tmp_path / "logs" / "bridge.log"
    restore = rpc_log.configure(None, path)
    try:
        try:
            raise ConnectionError("fixture socket closed")
        except ConnectionError:
            logging.getLogger("websockets.client").error("keepalive ping failed for %s", TOKEN, exc_info=True)
    finally:
        restore()
    for text in (capsys.readouterr().err, path.read_text()):
        assert "ERROR websockets.client keepalive ping failed" in text
        assert "Traceback (most recent call last)" in text and "fixture socket closed" in text
        assert TOKEN not in text
        assert "diagnostic event" not in text


def test_library_debug_stays_hidden_at_trace(tmp_path, capsys):
    path = tmp_path / "logs" / "bridge.log"
    restore = rpc_log.configure("trace", path)
    try:
        logging.getLogger("httpx").debug("raw header bytes %s", TOKEN)
    finally:
        restore()
    text = path.read_text()
    assert "DEBUG httpx diagnostic event" in text
    assert "raw header bytes" not in text and TOKEN not in text
    assert "raw header bytes" not in capsys.readouterr().err
