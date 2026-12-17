# SPDX-License-Identifier: 0BSD
"""Buffered client calls and explicit file transfers for persistent Dot rooms."""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

from .errors import BridgeError, ValidationError
from .media import MAX_PARTS, MAX_TOTAL_BYTES, too_large

if TYPE_CHECKING:
    from .artifacts import Artifact, FileScope
    from .responses import Turn

MAX_CALLS = 8
MAX_CALL_BYTES = 256 << 10
MAX_DEPTH = 40
_LABEL = re.compile(r"^(?:json|tool[ _-]?calls?)\s*(?::\s*)?(?=[{`~])", re.I)
_MARKER = re.compile(r'"(?:tool|calls)"\s*:')


def instructions(parallel: bool) -> str:
    if not parallel:
        return "Request only one client tool at a time. "
    return (
        f"For up to {MAX_CALLS} independent calls you may instead return ONE object "
        '{"request":"copy request from envelope","calls":[{"tool":"advertised key","arguments":{}}]}. '
        "Wait for the results before requesting dependent work. "
    )


def _invalid() -> BridgeError:
    return BridgeError("Invalid client tool request.", code="invalid_tool_call")


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise _invalid()
    return obj


def _finite(raw: str) -> float:
    value = float(raw)
    # json.dumps emits the shortest round-tripping spelling. Reject values
    # whose decimal meaning would change on that wire, including underflow.
    try:
        if not math.isfinite(value) or Decimal(raw) != Decimal(str(value)):
            raise _invalid()
    except InvalidOperation:
        raise _invalid() from None
    return value


def _number(value):
    # Even a round-tripping float like 1e23 compares unequal to its exact
    # decimal integer in Python. Use the wire value for mixed comparisons.
    if type(value) is int:
        return value
    if type(value) is float and math.isfinite(value):
        return Decimal(str(value))
    raise _invalid()


def _decode(raw: str) -> Any:
    return json.loads(raw, object_pairs_hook=_unique, parse_constant=_finite, parse_float=_finite)


def _unwrap(text: str) -> str:
    # Remove wrappers only around the entire reply. Never scan for an executable
    # substring in a broken batch, a quoted example or a second response.
    raw = _LABEL.sub("", text.strip(), count=1)
    fence = re.match(r"`+|~{3,}", raw)
    if fence:
        mark = fence[0]
        if not raw.endswith(mark) or len(raw) <= 2 * len(mark):
            raise _invalid()
        raw = raw[len(mark) : -len(mark)].strip()
        raw = _LABEL.sub("", raw, count=1)
    return raw


def _check_depth(value, depth=0):
    if depth > MAX_DEPTH:
        raise _invalid()
    if isinstance(value, dict):
        for key, item in value.items():
            key.encode()
            _check_depth(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _check_depth(item, depth + 1)
    elif isinstance(value, str):
        value.encode()


# Unlike bridge-owned schemas these declarations come from an untrusted
# client. Never load remote schemas, evaluate code or run arbitrary regexes.
_KEYWORDS = frozenset(
    [
        "title",
        "description",
        "default",
        "examples",
        "deprecated",
        "readOnly",
        "writeOnly",
        "$comment",
        "$schema",
        "$defs",
        "definitions",
        "$ref",
        "type",
        "enum",
        "const",
        "anyOf",
        "oneOf",
        "allOf",
        "not",
        "properties",
        "required",
        "additionalProperties",
        "minProperties",
        "maxProperties",
        "items",
        "minItems",
        "maxItems",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
    ]
)
_TYPES = {
    str: "string",
    dict: "object",
    list: "array",
    bool: "boolean",
    int: "integer",
    float: "number",
    type(None): "null",
}


def _equal(a, b):
    if type(a) is not type(b):
        return type(a) in (int, float) and type(b) in (int, float) and _number(a) == _number(b)
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_equal(x, y) for x, y in zip(a, b, strict=True))
    return a == b


def _matches(arguments: dict, root: dict) -> bool:
    """Bound local schema work even with recursive references and alternatives."""
    remaining = 16384

    def check(value, schema, depth=0):
        nonlocal remaining
        remaining -= 1
        if remaining < 0 or depth > MAX_DEPTH:
            raise _invalid()
        if isinstance(schema, bool):
            return schema
        if not isinstance(schema, dict) or schema.keys() - _KEYWORDS:
            raise _invalid()

        def child(item, sub):
            return check(item, sub, depth + 1)

        if "$ref" in schema:
            ref = schema["$ref"]
            if not isinstance(ref, str) or not re.fullmatch(r"#/(?:\$defs|definitions)/[\w.-]+", ref):
                raise _invalid()
            _, group, key = ref.split("/")
            if not child(value, root[group][key]):
                return False
        if "type" in schema:
            kinds = schema["type"]
            if isinstance(kinds, str):
                kinds = [kinds]
            if not isinstance(kinds, list) or not kinds or any(k not in _TYPES.values() for k in kinds):
                raise _invalid()
            kind = _TYPES[type(value)]
            if kind not in kinds and not (kind == "integer" and "number" in kinds):
                return False
        if "const" in schema and not _equal(value, schema["const"]):
            return False
        if "enum" in schema:
            choices = schema["enum"]
            if not isinstance(choices, list) or not choices:
                raise _invalid()
            if not any(_equal(value, x) for x in choices):
                return False
        for keyword in ("anyOf", "oneOf", "allOf"):
            if keyword in schema:
                options = schema[keyword]
                if not isinstance(options, list) or not options:
                    raise _invalid()
                count = sum(child(value, option) for option in options)
                if count == 0 or (keyword == "oneOf" and count != 1) or (keyword == "allOf" and count != len(options)):
                    return False
        if "not" in schema and child(value, schema["not"]):
            return False
        if type(value) in (float, int):
            number = _number(value)
            return (
                ("minimum" not in schema or number >= _number(schema["minimum"]))
                and ("maximum" not in schema or number <= _number(schema["maximum"]))
                and ("exclusiveMinimum" not in schema or number > _number(schema["exclusiveMinimum"]))
                and ("exclusiveMaximum" not in schema or number < _number(schema["exclusiveMaximum"]))
            )
        if isinstance(value, (str, list, dict)):
            unit = {str: "Length", list: "Items", dict: "Properties"}[type(value)]
            if not schema.get("min" + unit, 0) <= len(value) <= schema.get("max" + unit, math.inf):
                return False
        if isinstance(value, list) and "items" in schema:
            return all(child(item, schema["items"]) for item in value)
        if isinstance(value, dict):
            props = schema.get("properties", {})
            required = schema.get("required", [])
            if (
                not isinstance(props, dict)
                or not isinstance(required, list)
                or not all(isinstance(k, str) for k in required)
            ):
                raise _invalid()
            if not value.keys() >= set(required):
                return False
            extra = schema.get("additionalProperties", True)
            return all(child(item, props.get(key, extra)) for key, item in value.items())
        return True

    return check(arguments, root)


def _validate(obj, request, tools, parallel):
    if not isinstance(obj, dict) or obj.get("request") != request:
        raise _invalid()
    if set(obj) == {"request", "calls"}:
        calls = obj["calls"]
        if not isinstance(calls, list) or not 1 <= len(calls) <= (MAX_CALLS if parallel else 1):
            raise _invalid()
    elif set(obj) == {"request", "tool", "arguments"}:
        calls = [{"tool": obj["tool"], "arguments": obj["arguments"]}]
    else:
        raise _invalid()
    _check_depth(obj)
    for call in calls:
        if not isinstance(call, dict) or set(call) != {"tool", "arguments"}:
            raise _invalid()
        name, args = call["tool"], call["arguments"]
        if not isinstance(name, str) or name not in tools:
            raise _invalid()
        tool = tools[name]
        if tool["type"] == "custom":
            if not isinstance(args, str):
                raise _invalid()
        elif tool["type"] != "function" or not isinstance(args, dict) or not _matches(args, tool.get("parameters", {})):
            raise _invalid()
    return calls


def _item(call, tools, batch: bytes, position: int):
    tool = tools[call["tool"]]
    custom = tool["type"] == "custom"
    identity = hashlib.sha256(batch + bytes([position])).hexdigest()
    item = {
        "type": "custom_tool_call" if custom else "function_call",
        "name": tool["name"],
        "status": "completed",
        "id": ("ctc_" if custom else "fc_") + identity[:20],
        "call_id": "call_" + identity[20:44],
    }
    if tool.get("namespace"):
        item["namespace"] = tool["namespace"]
    args = call["arguments"]
    item["input" if custom else "arguments"] = (
        args if custom else json.dumps(args, ensure_ascii=False, separators=(",", ":"))
    )
    return item


def parse_calls(text: str, *, request: str, tools: dict, required: bool, parallel: bool) -> list[dict]:
    """Validate the complete object before minting any client call IDs."""
    if not tools and not required:
        return []
    if (
        not required
        and request not in text
        and (not _MARKER.search(text) or not any(key in text for key in ('"request"', '"arguments"', '"calls"')))
    ):
        return []
    try:
        if len(text) > MAX_CALL_BYTES or len(text.encode()) > MAX_CALL_BYTES:
            raise _invalid()
        obj = _decode(_unwrap(text))
        calls = _validate(obj, request, tools, parallel)
        # The request nonce is scoped by the gateway and fresh for unkeyed turns.
        payload = [request, [(tools[c["tool"]]["type"], c) for c in calls]]
        batch = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).digest()
        return [_item(call, tools, batch, index) for index, call in enumerate(calls)]
    except (ValueError, TypeError, KeyError, RecursionError, OverflowError):
        raise _invalid() from None


def correction_candidate(text: str, protocol: Turn) -> list[dict] | None:
    """A single punctuation defect must leave an otherwise authorized call.

    This temporary parse is only evidence for asking the sender to retransmit.
    Never emit a locally repaired call, echo arguments, or guess missing values.
    """
    if not protocol.tools or protocol.request not in text or len(text) > MAX_CALL_BYTES:
        return None
    try:
        if len(text.encode()) > MAX_CALL_BYTES:
            return None
        raw = _unwrap(text)
        try:
            _decode(raw)
            return None
        except json.JSONDecodeError as exc:
            left, right = raw[: exc.pos].rstrip(), raw[exc.pos :]
            if left.endswith(",") and right.startswith(("}", "]")):
                fixed = left[:-1] + right
            elif exc.msg.startswith("Illegal trailing comma") and right.startswith(","):
                fixed = left + right[1:]
            elif exc.msg == "Expecting ',' delimiter":
                fixed = left + ("," + right if right else "}")
            elif exc.msg == "Expecting ':' delimiter":
                fixed = left + ":" + right
            else:
                return None
        return _validate(_decode(fixed), protocol.request, protocol.tools, protocol.parallel)
    except (BridgeError, ValueError, TypeError, KeyError, RecursionError, OverflowError):
        return None


def verify_correction(text: str, calls: list[dict], protocol: Turn) -> None:
    try:
        if len(text) <= MAX_CALL_BYTES and len(text.encode()) <= MAX_CALL_BYTES:
            corrected = _validate(_decode(_unwrap(text)), protocol.request, protocol.tools, protocol.parallel)
            if _equal(calls, corrected):
                return
    except (ValueError, TypeError, KeyError, RecursionError, OverflowError):
        pass
    raise _invalid()


@dataclass(frozen=True, slots=True)
class RoomUploads:
    room_id: str
    project_id: str | None
    files: FileScope = field(repr=False)
    file_ids: tuple[str, ...] = field(repr=False)

    def resolve(self, room_id: str, project_id: str | None) -> list[Artifact]:
        if self.room_id != room_id or self.project_id != project_id:
            raise ValidationError("Room attachment destination changed.")
        artifacts = [self.files.resolve(key) for key in self.file_ids]
        if (size := sum(a.size for a in artifacts)) > MAX_TOTAL_BYTES:
            raise too_large("Room attachment bytes", size, MAX_TOTAL_BYTES)
        return artifacts

    def bind_key(self, key: str | None) -> str | None:
        if key is None:
            return None
        return hashlib.sha256(json.dumps([key, self.room_id, self.project_id, self.file_ids]).encode()).hexdigest()


def prepare_uploads(
    body: dict, *, files: FileScope | None, project_id: str | None, plane: str, fallback: bool
) -> RoomUploads | None:
    """Resolve only explicitly selected input artifacts. Recheck after queueing."""
    if "room_attachments" not in body:
        return None
    if plane != "room" or fallback or files is None:
        raise ValidationError("Room attachments require an authenticated, explicit room turn.")
    spec = body["room_attachments"]
    if not isinstance(spec, dict) or spec.keys() != {"room_id", "project_id", "file_ids"}:
        raise ValidationError("Specify room_id, project_id and file_ids for room attachments.")
    room_id, ids = spec["room_id"], spec["file_ids"]
    if not isinstance(room_id, str) or not room_id.strip() or spec["project_id"] != project_id:
        raise ValidationError("Room attachment scope mismatch.")
    if not isinstance(ids, list) or not 1 <= len(ids) <= MAX_PARTS or not all(isinstance(i, str) and i for i in ids):
        raise ValidationError("Expected 1 to 32 room attachment file IDs.")
    uploads = RoomUploads(room_id, project_id, files, tuple(ids))
    uploads.resolve(room_id, project_id)
    return uploads
