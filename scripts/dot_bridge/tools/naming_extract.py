# SPDX-License-Identifier: 0BSD
"""Turn one tree into checkable units: help strings, MCP text, identifiers, comments, Markdown paragraphs.

Read-only. Sources come from the registry's [[surface]].sources patterns, so the registry decides what is scanned.
CLI and MCP surfaces come from a runtime dump made by naming_dump.py in the tree's own venv (the parser and tool
listings as the program builds them); without a venv the checker falls back to a static AST read of help= strings,
option strings and the error and environment tables, and says so in its notes.
"""

from __future__ import annotations

import ast
import fnmatch
import io
import json
import os
import re
import subprocess
import tempfile
import tokenize
from dataclasses import dataclass, field
from pathlib import Path

import naming_registry as R

TOOLS = Path(__file__).resolve().parent
DUMP_SCRIPT = TOOLS / "naming_dump.py"
IDENT_SURFACES = {
    "cli_name",
    "mcp_tool",
    "mcp_field",
    "error_code",
    "json_field",
    "py_identifier",
    "ps_identifier",
    "env_var",
    "state_path",
    "config_key",
    "http_header",
    "relay_protocol",
}
SNAKE = re.compile(r"^[a-z][a-z0-9_]*$")
HEADER = re.compile(r"(?i)^x-dot-bridge-[a-z0-9-]+$")
MARKER_PY = re.compile(r"#\s*naming:\s*allow\s+(\S+)(?:\s+--\s*(\S.*))?")
MARKER_MD = re.compile(r"<!--\s*naming:\s*(allow\s+(\S+)|off|on)(?:\s+--\s*(.*?))?\s*-->")
QUOTED_NAME = re.compile(r"(?<![\w'])'([A-Za-z_][\w.:/-]*)'(?![\w'])")


class ExtractError(Exception):
    """The tree cannot be read (exit 2)."""


@dataclass
class Unit:
    surface: str
    text: str
    file: str
    line: int
    symbol: str
    kind: str = "prose"  # prose | identifier | mention
    lines: tuple = ()  # ((offset, line), ...) for a paragraph joined from several lines
    allow: frozenset = frozenset()  # allow words of a Markdown marker before this paragraph
    raw: str | None = None  # Markdown paragraph with its code spans, for upstream_in_code_font

    def line_at(self, offset: int) -> int:
        line = self.line
        for off, ln in self.lines:
            if off <= offset:
                line = ln
            else:
                break
        return line


@dataclass
class Marker:
    file: str
    line: int
    word: str
    reason: str
    applies: tuple  # line numbers (or ("block", start, end) for Markdown) the marker honours


@dataclass
class Tree:
    name: str
    root: Path
    dump: dict | None = None
    dump_source: str = ""
    user_skills: Path | None = None
    t57: Path | None = None
    notes: list = field(default_factory=list)
    files: dict = field(default_factory=dict)  # surface -> number of files read
    markers: list = field(default_factory=list)
    line_allow: dict = field(default_factory=dict)  # file -> {line: set(words)}
    _py: dict | None = None
    _locator: object = None

    def rel(self, path: Path) -> str:
        for base, prefix in ((self.root, ""), (self.user_skills, "user_skills/"), (self.t57, "t57/")):
            if base is None:
                continue
            try:
                return prefix + path.resolve().relative_to(base.resolve()).as_posix()
            except ValueError:
                continue
        return path.as_posix()


# ------------------------------------------------------------------------------------------------------------------
# Sources
# ------------------------------------------------------------------------------------------------------------------


def brace_expand(pattern: str) -> list[str]:
    m = re.search(r"\{([^{}]*)\}", pattern)
    if not m:
        return [pattern]
    out = []
    for alt in m.group(1).split(","):
        out += brace_expand(pattern[: m.start()] + alt + pattern[m.end() :])
    return out


def _base_for(tree: Tree, prefix: str) -> Path | None:
    if prefix in ("released", "dogfood", "c10a"):
        return tree.root if prefix == tree.name else None
    if prefix == "user_skills":
        return tree.user_skills
    if prefix == "t57":
        return tree.t57
    return None


def source_files(reg: dict, surface_id: str, tree: Tree) -> list[Path]:
    """Files a surface reads in this tree, from the registry's [[surface]].sources and exclude patterns."""
    surface = next((s for s in reg.get("surface", []) if s["id"] == surface_id), None)
    if surface is None:
        return []
    found: dict = {}
    excludes = []
    for pat in surface.get("exclude", []):
        for p in brace_expand(pat):
            prefix, _, rest = p.partition("/")
            base = _base_for(tree, prefix)
            if base is not None:
                excludes.append((base, rest))
    for pat in surface.get("sources", []):
        for p in brace_expand(pat):
            prefix, _, rest = p.partition("/")
            base = _base_for(tree, prefix)
            if base is None or not base.exists():
                continue
            for f in sorted(base.glob(rest)):
                if not f.is_file() or any(part in (".venv", "__pycache__", ".git") for part in f.parts):
                    continue
                if any(
                    f.resolve().is_relative_to(b.resolve())
                    and fnmatch.fnmatch(f.resolve().relative_to(b.resolve()).as_posix(), x)
                    for b, x in excludes
                ):
                    continue
                found[f.resolve()] = f
    return [found[k] for k in sorted(found)]


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


# ------------------------------------------------------------------------------------------------------------------
# Runtime dump
# ------------------------------------------------------------------------------------------------------------------


def find_python(root: Path) -> Path | None:
    for rel in ("scripts/dot_bridge/.venv/Scripts/python.exe", "scripts/dot_bridge/.venv/bin/python"):
        p = root / rel
        if p.exists():
            return p
    return None


def child_env() -> dict:
    """Environment for the dump child: no CLAUDE*, RDV_* or DOT_BRIDGE_* inputs, and an empty profile home."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("CLAUDE", "RDV_", "DOT_BRIDGE_", "PYTHON"))}
    return env


def run_dump(root: Path, python: Path | None = None) -> tuple[dict, str]:
    python = python or find_python(root)
    if python is None:
        raise ExtractError(f"no venv python under {root}/scripts/dot_bridge/.venv")
    with tempfile.TemporaryDirectory(prefix="naming-dump-") as tmp:
        out = Path(tmp) / "dump.json"
        home = Path(tmp) / "profile-home"
        home.mkdir()
        env = child_env()
        env["CODEX_HOME"] = str(home)
        proc = subprocess.run(
            [str(python), "-I", "-B", str(DUMP_SCRIPT), "--out", str(out)],
            cwd=tmp,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
        )
        if proc.returncode != 0 or not out.exists():
            raise ExtractError(
                f"runtime dump failed with {python} (exit {proc.returncode}): {proc.stderr.strip()[-400:]}"
            )
        dump = json.loads(out.read_text(encoding="utf-8"))
    pkg = Path(dump.get("package_file", ""))
    src = (root / "scripts/dot_bridge/src").resolve()
    if not pkg.resolve().is_relative_to(src):
        raise ExtractError(f"the venv at {python} imports dot_bridge from {pkg}, not from {src}")
    return dump, f"runtime ({python})"


def load_dump(path: Path) -> dict:
    try:
        dump = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ExtractError(f"cannot read dump {path}: {exc}") from exc
    if dump.get("schema") != "dot-bridge-naming-dump/1":
        raise ExtractError(f"{path} is not a dot-bridge-naming-dump/1 file")
    return dump


# ------------------------------------------------------------------------------------------------------------------
# Python sources: one parse per file, reused by every Python surface and by the locator
# ------------------------------------------------------------------------------------------------------------------


@dataclass
class PyFile:
    rel: str
    identifiers: list  # (ident, line, symbol)
    comments: list  # (text, line, symbol, comment_only)
    docstrings: list  # (text, line, symbol)
    error_codes: list  # (code, line, symbol)
    headers: list  # (header, line, symbol)
    constants: list  # (text, line)
    arg_sites: list  # (text, line): constants inside argparse calls
    static_help: list  # (text, line, symbol): help=/description=/epilog= constants
    static_opts: list  # (opt, line, symbol): option strings of add_argument
    dict_keys: dict  # NAME -> [(key, line)] for module-level dict literals


ARG_CALLS = {
    "add_argument",
    "add_parser",
    "add_subparsers",
    "add_argument_group",
    "add_mutually_exclusive_group",
    "_add",
    "ArgumentParser",
}


def _const_text(node) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        a, b = _const_text(node.left), _const_text(node.right)
        if a is not None and b is not None:
            return a + b
    return None


def parse_python(path: Path, rel: str) -> PyFile:
    src = read_text(path)
    pf = PyFile(rel, [], [], [], [], [], [], [], [], [], {})
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return pf
    pf.identifiers.append((path.stem, 1, "<module>"))
    scopes: list = []  # (start, end, qualname)

    def visit(node, stack):
        name = None
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            pf.identifiers.append((node.name, node.lineno, ".".join(stack) or "<module>"))
            name = node.name
            scopes.append((node.lineno, getattr(node, "end_lineno", node.lineno), ".".join(stack + [name])))
            doc = ast.get_docstring(node, clean=False)
            if doc and node.body:
                pf.docstrings.append((doc, node.body[0].lineno, ".".join(stack + [name])))
        sym = ".".join(stack + ([name] if name else [])) or "<module>"
        if isinstance(node, ast.arg):
            pf.identifiers.append((node.arg, node.lineno, sym))
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            pf.identifiers.append((node.id, node.lineno, sym))
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
            pf.identifiers.append((node.attr, node.lineno, sym))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            pf.constants.append((node.value, node.lineno))
            if HEADER.match(node.value):
                pf.headers.append((node.value, node.lineno, sym))
        elif isinstance(node, ast.Call):
            fname = (
                node.func.attr
                if isinstance(node.func, ast.Attribute)
                else (node.func.id if isinstance(node.func, ast.Name) else "")
            )
            for kw in node.keywords:
                text = _const_text(kw.value)
                if kw.arg in ("code", "error_code", "reason") and text is not None and SNAKE.match(text):
                    pf.error_codes.append((text, kw.value.lineno, sym))
                if fname in ARG_CALLS and kw.arg in ("help", "description", "epilog") and text:
                    pf.static_help.append((text, kw.value.lineno, sym))
            if fname in ARG_CALLS:
                for a in list(node.args) + [k.value for k in node.keywords]:
                    text = _const_text(a)
                    if text is not None:
                        pf.arg_sites.append((text, a.lineno))
                if fname == "add_argument":
                    for a in node.args:
                        text = _const_text(a)
                        if text and text.startswith("-"):
                            pf.static_opts.append((text, a.lineno, sym))
                if fname in ("add_parser", "_add") and node.args:
                    text = _const_text(node.args[0])
                    if text:
                        pf.static_opts.append((text, node.args[0].lineno, sym))
        elif isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values, strict=True):
                if isinstance(k, ast.Constant) and k.value in ("error_code", "code"):
                    text = _const_text(v)
                    if text is not None and SNAKE.match(text):
                        pf.error_codes.append((text, v.lineno, sym))
        for child in ast.iter_child_nodes(node):
            visit(child, stack + ([name] if name else []))

    module_doc = ast.get_docstring(tree, clean=False)
    if module_doc and tree.body:
        pf.docstrings.append((module_doc, tree.body[0].lineno, "<module>"))
    for stmt in tree.body:
        target = None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            target = stmt.targets[0].id
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            target = stmt.target.id
        if target and isinstance(getattr(stmt, "value", None), ast.Dict):
            pf.dict_keys[target] = [
                (k.value, k.lineno) for k in stmt.value.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)
            ]
    visit(tree, [])
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            for part in node.values:
                if isinstance(part, ast.Constant) and isinstance(part.value, str):
                    pf.constants.append((part.value, node.lineno))

    def symbol_at(line: int) -> str:
        best = "<module>"
        best_size = None
        for start, end, qual in scopes:
            if start <= line <= end and (best_size is None or end - start < best_size):
                best, best_size = qual, end - start
        return best

    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type == tokenize.COMMENT:
                alone = tok.line.strip().startswith("#")
                pf.comments.append((tok.string, tok.start[0], symbol_at(tok.start[0]), alone))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass  # a file ast.parse accepted always tokenizes; this only guards odd encodings
    return pf


def python_files(reg: dict, tree: Tree) -> dict:
    """Parsed Python files of the tree's package, keyed by relative path."""
    if tree._py is None:
        files = source_files(reg, "py_identifier", tree)
        tree._py = {}
        for f in files:
            rel = tree.rel(f)
            tree._py[rel] = parse_python(f, rel)
        tree.files["python"] = len(files)
        for rel, pf in tree._py.items():
            for text, line, _sym, alone in pf.comments:
                _note_py_marker(tree, rel, line, text, comment_only=alone)
    return tree._py


def _note_py_marker(tree: Tree, rel: str, line: int, comment: str, comment_only: bool) -> None:
    m = MARKER_PY.search(comment)
    if not m:
        return
    word, reason = m.group(1).lower(), (m.group(2) or "").strip()
    applies = (line, line + 1) if comment_only else (line,)
    tree.markers.append(Marker(rel, line, word, reason, applies))
    if reason:
        slot = tree.line_allow.setdefault(rel, {})
        for ln in applies:
            slot.setdefault(ln, set()).add(word)


class Locator:
    """Find the file and line of a runtime string among the tree's Python string constants."""

    def __init__(self, pyfiles: dict):
        self.exact: dict = {}
        self.window: dict = {}
        self.sites: dict = {}
        for rel, pf in pyfiles.items():
            for text, line in pf.constants:
                self.exact.setdefault(text, []).append((rel, line))
                words = text.split()
                if len(words) >= 3 and len(text) >= 12:
                    self.window.setdefault(tuple(words[:3]), []).append((text, rel, line))
            for text, line in pf.arg_sites:
                self.sites.setdefault(text, []).append((rel, line))

    def name(self, text: str) -> tuple[str, int]:
        """An identifier such as an option string: prefer an argparse call site."""
        hits = self.sites.get(text) or self.exact.get(text)
        return hits[0] if hits else ("(runtime)", 0)

    def text(self, full: str, start: int = 0, end: int = 0) -> tuple[str, int]:
        """A help or description string; `start:end` is the span of the finding inside it."""
        hits = self.exact.get(full)
        if hits:
            return hits[0]
        words = full.split()
        best = None
        for i in range(len(words) - 2):
            for const, rel, line in self.window.get(tuple(words[i : i + 3]), []):
                pos = full.find(const)
                if pos < 0:
                    continue
                covers = pos <= start and end <= pos + len(const)
                score = (covers, len(const))
                if best is None or score > best[0]:
                    best = (score, rel, line)
        if best:
            return best[1], best[2]
        return self.slow(full)

    def slow(self, full: str) -> tuple[str, int]:
        """Last resort for text assembled at runtime (f-strings, joined fragments): the longest constant of at least
        eight characters that holds the text or is held by it."""
        best = None
        for const, hits in self.exact.items():
            if len(const) < 8:
                continue
            if full in const or const in full:
                score = (full in const, len(const))
                if best is None or score > best[0]:
                    best = (score, hits[0])
        return best[1] if best else ("(runtime)", 0)


def locator(reg: dict, tree: Tree) -> Locator:
    if tree._locator is None:
        tree._locator = Locator(python_files(reg, tree))
    return tree._locator


# ------------------------------------------------------------------------------------------------------------------
# Markdown
# ------------------------------------------------------------------------------------------------------------------

LIST_ITEM = re.compile(r"^\s*([-*+]|\d+[.)])\s+")
HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.*)$")
FENCE = re.compile(r"^\s*(```|~~~)")


def markdown_units(tree: Tree, path: Path, surface: str) -> list[Unit]:
    rel = tree.rel(path)
    units: list[Unit] = []
    heading = "(top)"
    buf: list = []  # (line_no, text)
    pending_allow: set = set()
    block_allow: frozenset = frozenset()
    off = False
    in_fence = False

    def flush():
        nonlocal buf, block_allow
        if not buf:
            return
        text, lines, pos = "", [], 0
        for ln, t in buf:
            t = t.strip()
            if text:
                text += " "
                pos += 1
            lines.append((pos, ln))
            text += t
            pos += len(t)
        if text.strip():
            units.append(Unit(surface, text, rel, buf[0][0], heading, "prose", tuple(lines), block_allow, text))
        buf = []
        block_allow = frozenset()

    for i, raw_line in enumerate(read_text(path).splitlines(), 1):
        if FENCE.match(raw_line):
            flush()
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for m in MARKER_MD.finditer(raw_line):
            kind, word, reason = m.group(1), (m.group(2) or "").lower(), (m.group(3) or "").strip()
            if kind == "on":
                off = False
                continue
            tree.markers.append(Marker(rel, i, word or "off", reason, ("block", i)))
            if not reason:
                continue  # a marker without a reason is reported and not honoured
            if kind == "off":
                flush()
                off = True
            else:
                pending_allow.add(word)
        if MARKER_MD.fullmatch(raw_line.strip() or "x"):
            continue
        if off:
            continue
        stripped = raw_line.strip()
        h = HEADING.match(raw_line)
        if not stripped:
            flush()
            continue
        if h:
            flush()
            heading = h.group(2).strip()
            block_allow = frozenset(pending_allow)
            pending_allow = set()
            buf = [(i, heading)]
            flush()
            continue
        starts_unit = stripped.startswith("|") or LIST_ITEM.match(raw_line) or stripped.startswith(">")
        if starts_unit:
            flush()
        if not buf:
            block_allow = frozenset(pending_allow)
            pending_allow = set()
        buf.append((i, raw_line))
        if stripped.startswith("|"):
            flush()
    flush()
    return units


def mention_units(units: list[Unit]) -> list[Unit]:
    """Code spans of Markdown paragraphs, checked as identifiers (spec section 4.3, mentions)."""
    out = []
    for u in units:
        for m in R.CODE_SPAN.finditer(u.raw or ""):
            name = m.group(0).strip("`").strip()
            if name and " " not in name and len(name) <= 80:
                out.append(Unit(u.surface, name, u.file, u.line_at(m.start()), u.symbol, "mention", (), u.allow))
    return out


def quoted_mentions(u: Unit) -> list[Unit]:
    """Quoted names inside help strings ('name'), checked as identifiers."""
    return [Unit(u.surface, m.group(1), u.file, u.line, u.symbol, "mention") for m in QUOTED_NAME.finditer(u.text)]


# ------------------------------------------------------------------------------------------------------------------
# PowerShell (cg_profile.ps1): a static read; stdlib has no PowerShell parser
# ------------------------------------------------------------------------------------------------------------------

PS_STRING = re.compile(r"'(?:[^']|'')*'|\"(?:[^\"`]|`.)*\"")
PS_MESSAGE = re.compile(r"\b(Write-Host|Write-Warn|Write-Warning|Write-Error|Write-Display|Stop-CannotRun|throw)\b")
PS_FUNCTION = re.compile(r"^\s*function\s+([A-Za-z][\w-]*)")
PS_VARIABLE = re.compile(r"\$(?:(script|global|local|private|env):)?([A-Za-z_][A-Za-z0-9_]*)")
PS_KEYS = re.compile(r"^\s*\$script:(\w*Keys)\s*=\s*@\(")


def _ps_strings(line: str) -> list[str]:
    out = []
    for m in PS_STRING.finditer(line):
        s = m.group(0)
        body = s[1:-1].replace("''", "'") if s[0] == "'" else s[1:-1]
        if body.strip():
            out.append(body)
    return out


def powershell_units(tree: Tree, path: Path) -> list[Unit]:
    rel = tree.rel(path)
    lines = read_text(path).splitlines()
    units: list[Unit] = []
    symbol = "<script>"
    block = None  # name of a multi-line table being read
    in_comment_block = False
    in_param = False
    seen_idents: set = set()
    for i, line in enumerate(lines, 1):
        stripped = line.strip()
        if in_comment_block:
            if "#>" in line:
                in_comment_block = False
                text = line.split("#>", 1)[0].strip()
            else:
                text = stripped
            if text and not text.startswith("."):
                units.append(Unit("code_comment", text, rel, i, symbol))
            continue
        if stripped.startswith("<#"):
            in_comment_block = "#>" not in stripped
            continue
        fm = PS_FUNCTION.match(line)
        if fm:
            symbol = fm.group(1)
            units.append(Unit("ps_identifier", fm.group(1), rel, i, "<script>", "identifier"))
        if stripped.startswith("#"):
            m = MARKER_PY.search(stripped)
            if m:
                _note_py_marker(tree, rel, i, stripped, comment_only=True)
            else:
                units.append(Unit("code_comment", stripped.lstrip("#").strip(), rel, i, symbol))
            continue
        if " #" in line:
            m = MARKER_PY.search(line)
            if m:
                _note_py_marker(tree, rel, i, line[line.index("#") :], comment_only=False)
        if stripped.startswith("param(") and symbol == "<script>":
            in_param = True
        if in_param:
            for m in re.finditer(r"\]\s*\$([A-Za-z_]\w*)", line):
                units.append(Unit("cli_name", "-" + m.group(1), rel, i, "cg_profile parameters", "identifier"))
            for m in re.finditer(r"ValidateSet\(([^)]*)\)", line):
                for v in _ps_strings(m.group(1)):
                    units.append(Unit("cli_name", v, rel, i, "cg_profile parameters", "identifier"))
            if stripped == ")":
                in_param = False
        if stripped.startswith("$script:CommandMap"):
            block = "map"
        elif stripped.startswith("$script:CommandSpec"):
            block = "spec"
        elif PS_KEYS.match(line):
            block = "keys"
        if block == "map":
            for m in re.finditer(r"'([^']+)'\s*=\s*'[^']*'", line):
                units.append(Unit("cli_name", m.group(1), rel, i, "cg_profile commands", "identifier"))
        elif block == "spec":
            m = re.match(r"\s*'([^']+)'\s*=\s*@\((.*)\)\s*$", line)
            if m:
                parts = _ps_strings(m.group(2))
                units.append(Unit("cli_name", m.group(1), rel, i, "cg_profile commands", "identifier"))
                for part in parts[:2]:
                    units.append(Unit("cli_help", part, rel, i, f"cg_profile {m.group(1)}"))
        elif block == "keys":
            for v in _ps_strings(line):
                units.append(Unit("config_key", v, rel, i, "cg_profile keys", "identifier"))
        if block and (stripped.endswith("}") or (block == "keys" and stripped.endswith(")"))):
            block = None
        if symbol == "Show-Help" and not stripped.startswith("function"):
            for s in _ps_strings(line):
                if s.strip() and not s.startswith("$"):
                    units.append(Unit("cli_help", s.strip(), rel, i, "cg_profile help"))
        elif PS_MESSAGE.search(line):
            tail = line[PS_MESSAGE.search(line).end() :]
            for s in _ps_strings(tail):
                units.append(Unit("cg_profile_text", s, rel, i, symbol))
        for m in PS_VARIABLE.finditer(line):
            if (m.group(1) or "").lower() == "env":
                continue  # $env:NAME is an environment variable, not a PowerShell identifier
            key = (symbol, m.group(2))
            if key not in seen_idents:
                seen_idents.add(key)
                units.append(Unit("ps_identifier", m.group(2), rel, i, symbol, "identifier"))
    return units


# ------------------------------------------------------------------------------------------------------------------
# Units of every surface
# ------------------------------------------------------------------------------------------------------------------


def sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+(?=[A-Z])|\n+", text) if s.strip()]


def runtime_units(reg: dict, tree: Tree) -> list[Unit]:
    d = tree.dump or {}
    loc = locator(reg, tree)
    units: list[Unit] = []
    seen_help: set = set()

    def help_unit(surface, text, symbol):
        if not text or (symbol, text) in seen_help:
            return  # a parser's description often repeats its help line in the parent: check it once
        seen_help.add((symbol, text))
        rel, line = loc.text(text)
        units.append(Unit(surface, text, rel, line, symbol))

    def name_unit(surface, text, symbol):
        rel, line = loc.name(text)
        units.append(Unit(surface, text, rel, line, symbol, "identifier"))

    for node in d.get("cli", []):
        path = ("dot_bridge " + node["path"]).strip()
        help_unit("cli_help", node.get("description"), path)
        help_unit("cli_help", node.get("epilog"), path + " (epilog)")
        for sub in node.get("subs", []):
            sp = f"{path} {sub['name']}"
            name_unit("cli_name", sub["name"], sp)
            for alias in sub.get("aliases", []):
                name_unit("cli_name", alias, sp + " (alias)")
            help_unit("cli_help", sub.get("help"), sp)
        for a in node.get("args", []):
            opt = "/".join(a["opts"]) or a["dest"]
            sym = f"{path} {opt}"
            for o in a["opts"]:
                name_unit("cli_name", o, sym)
            if not a["opts"]:
                name_unit("cli_name", a["dest"], sym)
            for c in a.get("choices") or []:
                if isinstance(c, str):
                    name_unit("cli_name", c, sym + " (choice)")
            if a.get("metavar"):
                name_unit("cli_name", a["metavar"], sym + " (metavar)")
            help_unit("cli_help", a.get("help"), sym)
    for tool, rec in sorted(d.get("mcp", {}).items()):
        name_unit("mcp_tool", tool, f"mcp {tool}")
        for desc in rec.get("descriptions", []):
            help_unit("mcp_text", desc, f"mcp {tool}")
        for prop, row in sorted(rec.get("properties", {}).items()):
            leaf = re.split(r"\.|\[\]\.", prop)[-1]
            name_unit("mcp_field", leaf, f"mcp {tool}.{prop}")
            for v in row.get("enum", []):
                name_unit("mcp_field", v, f"mcp {tool}.{prop} (enum)")
            for desc in row.get("descriptions", []):
                help_unit("mcp_text", desc, f"mcp {tool}.{prop}")
    seen: set = set()
    for text in d.get("instructions", {}).values():
        for s in sentences(text):
            if s not in seen:
                seen.add(s)
                help_unit("mcp_text", s, "mcp server instructions")
    errors = d.get("errors", {})
    for table in ("ERROR_CODES", "ERROR_ALIASES", "FAILURES"):
        for code, text in sorted(errors.get(table, {}).items()):
            name_unit("error_code", code, f"{table} {code}")
            if table == "ERROR_ALIASES":
                name_unit("error_code", text, f"{table} {code} (target)")
            else:
                help_unit("mcp_text", text, f"{table} {code} (recovery text)")
    tables = d.get("tables", {})
    for name in sorted(tables.get("ENVIRONMENT", {})):
        name_unit("env_var", name, "registry.ENVIRONMENT")
    for name in sorted(tables.get("FILES", {})):
        name_unit("state_path", name, "registry.FILES")
    return units


def static_units(reg: dict, tree: Tree) -> list[Unit]:
    """Fallback when the tree has no runtime dump: help= strings, option strings and the module tables."""
    units: list[Unit] = []
    for rel, pf in python_files(reg, tree).items():
        for text, line, sym in pf.static_help:
            units.append(Unit("cli_help", text, rel, line, f"(static) {sym}"))
        for opt, line, sym in pf.static_opts:
            units.append(Unit("cli_name", opt, rel, line, f"(static) {sym}", "identifier"))
        for table, surface in (
            ("ERROR_CODES", "error_code"),
            ("ERROR_ALIASES", "error_code"),
            ("FAILURES", "error_code"),
            ("ENVIRONMENT", "env_var"),
            ("FILES", "state_path"),
        ):
            for key, line in pf.dict_keys.get(table, []):
                units.append(Unit(surface, key, rel, line, f"{table} {key}", "identifier"))
    tree.notes.append(
        "static fallback: no runtime dump, so MCP surfaces, parser choices and server instructions were not read"
    )
    return units


def python_units(reg: dict, tree: Tree) -> list[Unit]:
    units: list[Unit] = []
    for rel, pf in python_files(reg, tree).items():
        seen: set = set()
        for ident, line, sym in pf.identifiers:
            if (sym, ident) in seen:
                continue
            seen.add((sym, ident))
            units.append(Unit("py_identifier", ident, rel, line, sym, "identifier"))
        for text, line, sym, _alone in pf.comments:
            body = text.lstrip("#").strip()
            if body and not MARKER_PY.search(text):
                units.append(Unit("code_comment", body, rel, line, sym))
        for text, line, sym in pf.docstrings:
            lines, pos, joined = [], 0, ""
            for k, part in enumerate(text.splitlines()):
                part = part.strip()
                if not part:
                    continue
                if joined:
                    joined += " "
                    pos += 1
                lines.append((pos, line + k))
                joined += part
                pos += len(part)
            if joined:
                units.append(Unit("code_comment", joined, rel, line, sym, "prose", tuple(lines)))
        seen_codes: set = set()
        for code, line, sym in pf.error_codes:
            if (sym, code) not in seen_codes:
                seen_codes.add((sym, code))
                units.append(Unit("error_code", code, rel, line, sym, "identifier"))
        for header, line, sym in pf.headers:
            units.append(Unit("http_header", header, rel, line, sym, "identifier"))
    return units


def relay_units(reg: dict, tree: Tree) -> list[Unit]:
    units = []
    files = source_files(reg, "relay_protocol", tree)
    tree.files["relay_protocol"] = len(files)
    for f in files:
        rel = tree.rel(f)
        for i, line in enumerate(read_text(f).splitlines(), 1):
            for m in re.finditer(r"X-Dot-[A-Za-z0-9-]+", line):
                units.append(Unit("relay_protocol", m.group(0), rel, i, "relay headers", "identifier"))
    return units


def json_field_units(reg: dict, tree: Tree) -> list[Unit]:
    """Keys of golden JSON fixtures of read-only commands (tests/fixtures/naming/*.json)."""
    units = []
    files = [f for f in source_files(reg, "json_field", tree) if f.suffix == ".json"]
    tree.files["json_field"] = len(files)

    def walk(obj, rel, path):
        if isinstance(obj, dict):
            for k, v in obj.items():
                units.append(Unit("json_field", str(k), rel, 0, path or "(top)", "identifier"))
                walk(v, rel, f"{path}.{k}" if path else str(k))
        elif isinstance(obj, list):
            for v in obj:
                walk(v, rel, path + "[]")

    for f in files:
        try:
            walk(json.loads(read_text(f)), tree.rel(f), "")
        except ValueError:
            tree.notes.append(f"json_field: {tree.rel(f)} is not valid JSON")
    if not files:
        tree.notes.append("json_field: no golden fixtures under scripts/dot_bridge/tests/fixtures/naming yet")
    return units


def extract(reg: dict, tree: Tree) -> list[Unit]:
    """Every unit of every surface the registry names for this tree."""
    units: list[Unit] = []
    units += runtime_units(reg, tree) if tree.dump is not None else static_units(reg, tree)
    units += python_units(reg, tree)
    for surface in ("prose", "skill", "design", "registry_doc", "evidence"):
        files = [f for f in source_files(reg, surface, tree) if f.suffix in (".md", ".html")]
        tree.files[surface] = len(files)
        for f in files:
            md = markdown_units(tree, f, surface)
            units += md
            units += mention_units(md)
    ps_files = sorted(
        {f.resolve(): f for s in ("cg_profile_text", "ps_identifier") for f in source_files(reg, s, tree)}.values()
    )
    tree.files["powershell"] = len(ps_files)
    for f in ps_files:
        units += powershell_units(tree, f)
    units += relay_units(reg, tree)
    units += json_field_units(reg, tree)
    for u in [u for u in units if u.surface in ("cli_help", "mcp_text", "cg_profile_text") and u.kind == "prose"]:
        units += quoted_mentions(u)
    return units
