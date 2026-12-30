"""List literal timing dependencies in test sources without importing or running them."""

import ast
import re
from collections import Counter, namedtuple
from pathlib import Path

ROOT = Path(__file__).resolve().parent
Row = namedtuple("Row", "path line scope subject seconds")
TIMING = re.compile(r"(?:_s$|seconds?|timeout|deadline|interval|delay|patience|heartbeat|^wait$|_wait$|_ms$)", re.I)
CLOCK = re.compile(r"monotonic|perf_counter|time\.time\(|elapsed|duration|\.took\b")
WAITS = {"wait", "join", "settimeout", "acquire", "until", "sleep"}


def name(node):
    if isinstance(node, ast.Attribute):
        return ".".join(filter(None, (name(node.value), node.attr)))
    if isinstance(node, ast.Name):
        return node.id
    return ""


class Visitor(ast.NodeVisitor):
    def __init__(self, path):
        self.path = path
        self.scope = []
        self.values = {}
        self.rows = []

    def number(self, expr):
        if isinstance(expr, ast.Name):
            return self.values.get(expr.id)
        if isinstance(expr, ast.Constant) and type(expr.value) in (int, float, str):
            try:
                return float(expr.value)
            except ValueError:
                pass
        return None

    def record(self, expr, subject, bound=3, milliseconds=False):
        if isinstance(expr, (ast.Tuple, ast.List, ast.Dict, ast.IfExp)):
            if isinstance(expr, ast.Dict):
                parts = expr.values
            elif isinstance(expr, ast.IfExp):
                parts = [expr.body, expr.orelse]
            else:
                parts = expr.elts
            for part in parts:
                self.record(part, subject, bound, milliseconds)
            return
        value = self.number(expr)
        if value is None:
            return
        seconds = value / 1000 if milliseconds else value
        if 0 <= seconds < bound:
            self.rows.append(Row(self.path, expr.lineno, ".".join(self.scope) or "<module>", subject, seconds))

    def visit_FunctionDef(self, node):
        previous = self.values
        self.values = self.values.copy()
        self.scope.append(node.name)
        if hasattr(node, "args"):
            for arg, default in zip(reversed(node.args.posonlyargs + node.args.args), reversed(node.args.defaults)):
                self.assignment(arg.arg, default)
            for arg, default in zip(node.args.kwonlyargs, node.args.kw_defaults):
                self.assignment(arg.arg, default)
        self.generic_visit(node)
        self.scope.pop()
        self.values = previous

    visit_AsyncFunctionDef = visit_ClassDef = visit_FunctionDef

    def assignment(self, key, value):
        self.values[key] = self.number(value)
        if TIMING.search(key):
            self.record(value, key, milliseconds=key.lower().endswith("_ms"))

    def visit_Assign(self, node):
        for target in node.targets:
            if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
                for lhs, rhs in zip(target.elts, node.value.elts):
                    self.assignment(name(lhs), rhs)
            else:
                self.assignment(name(target), node.value)
        self.generic_visit(node)

    def visit_Call(self, node):
        target = name(node.func)
        verb = target.split(".")[-1]
        if verb in {"setenv", "setattr", "setitem"} and len(node.args) >= 2:
            key, value = node.args[-2:]
            if isinstance(key, ast.Constant) and isinstance(key.value, str) and TIMING.search(key.value):
                self.record(value, key.value, milliseconds=key.value.lower().endswith("_ms"))
        elif verb in WAITS and node.args:
            self.record(node.args[-1], target, float("inf") if verb == "sleep" else 3)
        for kw in node.keywords:
            if kw.arg and TIMING.search(kw.arg):
                self.record(kw.value, f"{target}({kw.arg})", milliseconds=kw.arg.lower().endswith("_ms"))
        self.generic_visit(node)

    def visit_Compare(self, node):
        left = node.left
        for right in node.comparators:
            for expr, limit in ((left, right), (right, left)):
                subject = ast.unparse(expr)
                if CLOCK.search(subject):
                    self.record(limit, subject, 5)
            left = right
        self.generic_visit(node)


def findings(path, source):
    visitor = Visitor(path)
    visitor.visit(ast.parse(source))
    return visitor.rows


def inventory():
    for path in sorted(ROOT.rglob("*.py")):
        if path.name != Path(__file__).name:
            yield from findings(path.relative_to(ROOT).as_posix(), path.read_text(encoding="utf-8"))


def changes(rows, baseline):
    """Allow each recorded occurrence once, even if unrelated edits moved its line."""
    remaining = Counter((r.path, r.scope, r.subject, r.seconds) for r in baseline)
    added = []
    for row in rows:
        key = (row.path, row.scope, row.subject, row.seconds)
        if remaining[key]:
            remaining[key] -= 1
        else:
            added.append(row)
    return added


if __name__ == "__main__":
    for row in inventory():
        print(*row, sep="\t")
