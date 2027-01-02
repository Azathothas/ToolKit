# SPDX-License-Identifier: 0BSD
"""What every entry point asks of one MCP message, before its content is read. It loads nothing else.

Three things go further than the letter of the specification, because real clients do them:

- A request before `initialize` is answered, and a second `initialize` is, too. Up to revision 2025-11-25 only the
  client is told that it SHOULD NOT send one early, and no revision speaks of a second. Revision 2026-07-28 has no
  handshake at all: each request stands alone. Tools that need a session over HTTP refuse for themselves
  (mcp_compute.http_owner).
- A request without `jsonrpc` is answered. It is the form of JSON-RPC 1.0, and JSON-RPC 2.0 (section 3) says that
  implementations should try to handle it. Any other version than "2.0" is refused.
- `arguments` and `cursor` can be null, and fields of `initialize` can be missing or null. Serializers write null for a
  value that is not set, and the reference server in Python takes these.
"""

import os

LISTS = ("tools/list", "resources/list", "resources/templates/list")


def valid_id(value):
    """A string or an integer, never null (base protocol, "Requests"). JSON has one kind of number, so 7.0 is 7."""
    return type(value) in (str, int) or type(value) is float and value.is_integer()


def refusal(message):
    """The JSON-RPC error (id, code, text) for a request that nobody can answer, or None. Not for notifications."""
    if not valid_id(message.get("id")):
        # The client cannot match an answer to such an id. JSON-RPC wants null here.
        return None, -32600, "Invalid Request: id must be a string or an integer."
    method, params = message.get("method"), message.get("params")
    if not isinstance(params, dict):
        return None
    if method == "initialize":
        # The reference server takes a number as the version. PHP writes an empty object as [].
        kinds = {"protocolVersion": (str, int), "capabilities": (dict,), "clientInfo": (dict,)}
        for field, allowed in kinds.items():
            value = params.get(field)
            if not (value is None or type(value) in allowed or value == [] and dict in allowed):
                wanted = "an object" if dict in allowed else "a string"
                return message["id"], -32602, f"Invalid params: {field} of initialize must be {wanted}."
    if method in LISTS and params.get("cursor") not in (None, ""):
        text = f"Invalid cursor. This server gives the whole list in one answer. Repeat {method} without a cursor."
        return message["id"], -32602, text
    return None


def drop_output(stream):
    """The client is gone. Else Python writes the rest of the buffer again at its end: a traceback, exit code 120."""
    try:
        nowhere = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(nowhere, stream.fileno())
        finally:
            os.close(nowhere)
    except (OSError, ValueError, TypeError, AttributeError):
        pass  # No stream of the operating system.
