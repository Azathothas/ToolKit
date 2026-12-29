# SPDX-License-Identifier: 0BSD
"""Locate edits in already parsed settings. Callers verify the entire result before writing."""

import json
import re
import tomllib
from difflib import SequenceMatcher

import tomli_w

REWRITE_NOTICE = "Rewriting the format of this TOML"


def check_nesting(operation, *args, **kwargs):
    # Verification can exhaust the stack even if the decoder succeeded.
    try:
        return operation(*args, **kwargs)
    except RecursionError as exc:
        from .errors import ValidationError

        raise ValidationError("Settings exceed the supported nesting depth. Reduce nesting before retrying.") from exc


def parse_toml(text):
    return check_nesting(tomllib.loads, text)


def same(a, b):
    return check_nesting(_same, a, b)


def _same(a, b):
    """Equality with distinct booleans, integers and floats, including TOML NaNs."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    if isinstance(a, float):
        return a.hex() == b.hex()
    return a == b


def splice(text, edits):
    for start, end, value in sorted(edits, reverse=True):
        text = text[:start] + value + text[end:]
    return text


def array_edits(old, new, spans, commas, encode, *, trailing):
    """Keep matched strings and their trivia. Remove just the discarded strings and delimiters."""
    edits = []
    for op, i, j, a, b in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        if op == "insert":
            values = ", ".join(encode(x) for x in new[a:b])
            if i < len(old):
                pos = spans[i][0]
                values += ", "
            else:
                pos = spans[-1][1]
                values = ", " + values
            edits.append((pos, pos, values))
            continue
        for k in range(i, j):
            value = ""
            if k == i and a < b:
                value = ", ".join(encode(x) for x in new[a:b])
            edits.append((*spans[k], value))
            if not value and k < len(commas):
                edits.append((*commas[k], ""))
        if not trailing and j == len(old) and i and a == b:
            edits.append((*commas[i - 1], ""))
    return edits


# Tokens only, never a replacement for tomllib. Keep strings opaque even when
# their contents look like table headers or array delimiters.
_TOKEN = re.compile(
    r"\"\"\"(?:\\[\s\S]|(?!\"\"\")[^\\])*\"\"\"\"{0,2}|'''[\s\S]*?''''{0,2}"
    r'|"(?:\\.|[^"\\])*"|\'[^\']*\'|[\w-]+|#[^\n]*|[^ \t\r]'
)


class Toml:
    def __init__(self, text):
        self.text = text
        self.tokens = [m for m in _TOKEN.finditer(text) if not m[0].startswith("#")]
        self.fields = {}
        self.headers = {}
        self.statements = []
        self.i = 0
        table = ()
        while self.peek():
            if self.peek() == "\n":
                self.i += 1
            elif self.peek() == "[":
                start = self.i
                self.i += 1
                array = self.peek() == "["
                self.i += int(array)
                table = self.key()
                self.i += 1 + int(array)
                self.headers[table] = (start, self.i)
                self.statements.append((table, start, self.i, False))
            else:
                self.field(table, False)

    def peek(self):
        return self.tokens[self.i][0] if self.i < len(self.tokens) else ""

    def key(self):
        parts = []
        while True:
            word = self.tokens[self.i][0]
            parts.append(tomllib.loads("k=" + word)["k"] if word.startswith(("'", '"')) else word)
            self.i += 1
            if self.peek() != ".":
                return tuple(parts)
            self.i += 1

    def field(self, parent, inline):
        start = self.i
        key = parent + self.key()
        if self.peek() != "=":
            raise ValueError
        self.i += 1
        first = self.i
        if self.peek() == "{":
            self.i += 1
            while self.peek() != "}":
                if self.peek() in (",", "\n"):
                    self.i += 1
                else:
                    self.field(key, True)
            self.i += 1
        elif self.peek() == "[":
            depth = 1
            self.i += 1
            while depth:
                token = self.tokens[self.i][0]
                depth += (token == "[") - (token == "]")
                self.i += 1
        else:
            while self.peek() and self.peek() not in ("\n", ",", "}"):
                self.i += 1
        self.fields[key] = start, first, self.i, inline
        self.statements.append((key, start, self.i, inline))

    def insert_server(self, name, entry, block, nl):
        # Inline tables are closed to further definitions outside the braces.
        parent = ("mcp_servers",)
        if parent in self.fields:
            _, first, end, _ = self.fields[parent]
            pos = self.tokens[first].end()
            member = name + " = { " + ", ".join(f"{k} = {literal(v)}" for k, v in entry.items()) + " }"
            return self.text[:pos] + member + ("," if end > first + 2 else "") + self.text[pos:]
        if not self.text or self.text.endswith("\n"):
            return self.text + block
        # Don't introduce a separator newline we can't distinguish from the
        # user's last newline at removal. Insert before the first table instead.
        if self.headers:
            first = min(start for start, _ in self.headers.values())
            pos = self.text.rfind("\n", 0, self.tokens[first].start()) + 1
            return self.text[:pos] + block + self.text[pos:]
        return "".join(f"mcp_servers.{name}.{k} = {literal(v)}{nl}" for k, v in entry.items()) + self.text

    def remove(self, key):
        edits = []
        covered = 0
        removed_commas = {}
        for path, first, end, inline in sorted(self.statements, key=lambda row: row[1]):
            if path[: len(key)] != key or first < covered:
                continue
            covered = end
            start, stop = self.tokens[first].start(), self.tokens[end - 1].end()
            if inline:
                # In a run of dotted members the final member can share
                # its preceding comma with one we already removed.
                previous = first - 1
                if self.tokens[end][0] == ",":
                    removed_commas[end] = previous
                else:
                    while previous in removed_commas:
                        previous = removed_commas[previous]
                    if self.tokens[previous][0] == ",":
                        removed_commas[previous] = None
            else:
                # A trailing comment belongs to the user, as do standalone
                # comments and blank lines between this and the next section.
                after = self.text.find("\n", stop)
                after = len(self.text) if after == -1 else after + 1
                if not self.text[stop:after].strip():
                    start = self.text.rfind("\n", 0, start) + 1
                    stop = after
            tokens = self.tokens[first:end]
            if any("#" in self.text[a.end() : b.start()] for a, b in zip(tokens, tokens[1:])):
                edits.extend((*token.span(), "") for token in tokens if token[0] != "\n")
            else:
                edits.append((start, stop, ""))
        edits.extend((*self.tokens[i].span(), "") for i in removed_commas)
        return splice(self.text, edits)

    def update(self, key, old, new, nl):
        edits = []
        for removed in old.keys() - new.keys():
            text = self.remove((*key, removed))
            remaining = {k: v for k, v in old.items() if k != removed}
            return Toml(text).update(key, remaining, new, nl)
        for name, value in new.items():
            if name not in old or same(old[name], value):
                continue
            _, first, end, _ = self.fields[(*key, name)]
            tokens = self.tokens[first:end]
            if isinstance(value, list) and old[name] == []:
                pos = tokens[-1].start()
                edits.append((pos, pos, literal(value)[1:-1]))
            elif isinstance(value, list):
                items = [m.span() for m in tokens[1:-1] if m[0] not in (",", "\n")]
                commas = [m.span() for m in tokens if m[0] == ","]
                edits.extend(array_edits(old[name], value, items, commas, literal, trailing=True))
            else:
                replacement = literal(value)
                if isinstance(value, str) and tokens[0][0].startswith("'") and "'" not in value:
                    replacement = "'" + value + "'"
                edits.append((tokens[0].start(), tokens[-1].end(), replacement))
        extra = {k: v for k, v in new.items() if k not in old}
        if extra:
            if key in self.fields:
                _, first, end, _ = self.fields[key]
                pos = self.tokens[end - 1].start()
                addition = (", " if old else "") + ", ".join(f"{k} = {literal(v)}" for k, v in extra.items())
            elif key in self.headers:
                _, end = self.headers[key]
                pos = self.text.find("\n", self.tokens[end - 1].end())
                addition = tomli_w.dumps(extra).replace("\n", nl)
                if pos == -1:
                    pos, addition = len(self.text), nl + addition.rstrip()
                else:
                    pos += 1
            else:
                # Policy-only dotted entries need not have a command yet.
                # Use the first assignment, before any nested inline members.
                anchors = []
                for path, (start, first, _, inline) in self.fields.items():
                    if path[: len(key)] == key:
                        field = first - 2 * (len(path) - len(key))
                        if field >= start:
                            anchors.append((start, field, inline))
                if not anchors:
                    # Only child headers exist. Define the implicit parent separately.
                    block = tomli_w.dumps({key[0]: {key[1]: extra}}).replace("\n", nl)
                    return self.insert_server(key[1], extra, block, nl)
                start, field, inline = min(anchors)
                pos = self.tokens[start].start()
                prefix = self.text[pos : self.tokens[field].start()]
                sep = ", " if inline else nl
                addition = "".join(f"{prefix}{k} = {literal(v)}{sep}" for k, v in extra.items())
            edits.append((pos, pos, addition))
        return splice(self.text, edits)


def literal(value):
    if isinstance(value, list):
        return "[" + ", ".join(map(literal, value)) + "]"
    return tomli_w.dumps({"x": value}).split("=", 1)[1].strip()


def json_text(raw, expected):
    """Reuse original member text, including escapes, wherever its value stays the same."""
    from .errors import ValidationError

    text = raw.decode("utf-8-sig") if raw else "{}\n"
    decoder = json.JSONDecoder()
    nl = "\r\n" if "\r\n" in text else "\n"
    match = re.search(r'\n([ \t]+)"', text)
    unit = match[1] if match else "  " if "\n" in text else None

    def skip(pos):
        return json.decoder.WHITESPACE.match(text, pos).end()

    def encode(value, indent):
        if unit is None:
            return json.dumps(value, separators=(",", ":"))
        return json.dumps(value, indent=unit).replace("\n", nl + indent)

    def edit(start, end, old, new, indent):
        if same(old, new):
            return text[start:end]
        if isinstance(old, list) and old and isinstance(new, list) and all(isinstance(x, str) for x in old + new):
            spans, commas = [], []
            pos = skip(start + 1)
            for _ in old:
                _, stop = decoder.raw_decode(text, pos)
                spans.append((pos - start, stop - start))
                pos = skip(stop)
                if text[pos] == ",":
                    commas.append((pos - start, pos - start + 1))
                    pos = skip(pos + 1)
            return splice(text[start:end], array_edits(old, new, spans, commas, json.dumps, trailing=False))
        if not isinstance(old, dict) or not isinstance(new, dict):
            return encode(new, indent)

        parts = []
        pos = start + 1
        child = indent + (unit or "")
        gap = nl + child if unit else ""
        colon = ": " if unit else ":"
        for key, value in old.items():
            first = skip(pos)
            _, after = decoder.raw_decode(text, first)
            begin = skip(skip(after) + 1)
            _, stop = decoder.raw_decode(text, begin)
            gap = text[pos:first]
            if "\n" in gap:
                child = gap.rsplit("\n", 1)[1]
            colon = text[after:begin]
            comma = skip(stop)
            if key in new:
                member = text[pos:begin] + edit(begin, stop, value, new[key], child)
                if text[comma] == ",":
                    member += text[stop:comma]
                parts.append(member)
            pos = comma + 1 if text[comma] == "," else stop
        for key in new:
            if key not in old:
                parts.append(gap + json.dumps(key) + colon + encode(new[key], child))
        return "{" + ",".join(parts) + text[pos:end]

    start = skip(0)
    old, end = decoder.raw_decode(text, start)
    result = (
        text[:start] + edit(start, end, old, expected, "") + text[end:]
        if raw
        else json.dumps(expected, indent=2) + "\n"
    )
    if not same(json.loads(result), expected):
        raise ValidationError("Cannot preserve the settings values. Check the JSON before retrying.")
    return ("\ufeff" if raw.startswith(b"\xef\xbb\xbf") else "") + result
