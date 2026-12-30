"""List literal timing dependencies in test sources without importing or running them."""

import ast
import operator
import re
from collections import Counter, namedtuple
from functools import cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent
Row = namedtuple("Row", "path line scope subject seconds")
TIMING = re.compile(
    r"(?:_s$|seconds?|timeout|deadline|interval|delay|patience|heartbeat|backoff|grace|(?:^|_)(?:wait|ttl|poll)$|_ms$)",
    re.I,
)
CLOCK = re.compile(r"monotonic|perf_counter|time\.time\(|elapsed|duration|\.took\b")
ARITHMETIC = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}
EMBEDDED_SLEEP = re.compile(r"\btime\.sleep\(\s*(\d+(?:\.\d*)?|\.\d+)\s*\)")
SHELL_SLEEP = re.compile(r"\bsleep\s+(\d+(?:\.\d*)?|\.\d+)([smhd]?)(?![\w.])", re.I)
SCALE = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
WAITS = {"wait", "join", "settimeout", "acquire", "until", "sleep"}


def name(node):
    if isinstance(node, ast.Attribute):
        return ".".join(filter(None, (name(node.value), node.attr)))
    if isinstance(node, ast.Name):
        return node.id
    return ""


def scale_of(label):
    suffix = label.lower().replace("-", "_").rsplit("_", 1)[-1]
    return {"ms": 1e-3, "us": 1e-6, "ns": 1e-9}.get(suffix, 1)


def positional(fn):
    params = [arg.arg for arg in fn.args.posonlyargs + fn.args.args]
    if params and params[0] in {"self", "cls"}:
        params.pop(0)
    return tuple(params)


@cache
def module_signatures(path):
    signatures = {}
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            signatures[node.name] = positional(node)
        elif isinstance(node, ast.ClassDef):
            for method in node.body:
                if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    key = node.name if method.name == "__init__" else f"{node.name}.{method.name}"
                    signatures[key] = positional(method)
    return signatures


@cache
def imported_params(root, qualified):
    parts = qualified.split(".")
    base = root.parent / "src" if parts[0] == "dot_bridge" else root
    for end in range(len(parts) - 1, 0, -1):
        path = base.joinpath(*parts[:end]).with_suffix(".py")
        if path.is_file():
            return module_signatures(path).get(".".join(parts[end:]))
    return None


class Visitor(ast.NodeVisitor):
    def __init__(self, path, tree, root=ROOT):
        self.root = root
        self.imports = {}
        self.path = path
        self.scope = []
        self.values = {}
        self.units = {}
        self.rows = []
        self.aliases = {}
        self.arguments = {}
        for fn in ast.walk(tree):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.arguments.setdefault(fn.name, set()).add(positional(fn))

    def number(self, expr):
        if isinstance(expr, (ast.Name, ast.Attribute)):
            return self.values.get(name(expr))
        if isinstance(expr, ast.BinOp) and type(expr.op) in ARITHMETIC:
            left, right = self.number(expr.left), self.number(expr.right)
            if left is not None and right is not None:
                try:
                    return ARITHMETIC[type(expr.op)](left, right)
                except ArithmeticError:
                    return None
        if isinstance(expr, ast.Constant) and type(expr.value) in (int, float, str):
            try:
                return float(expr.value)
            except ValueError:
                pass
        return None

    def clock_unit(self, expr):
        if isinstance(expr, ast.Call):
            fn = name(expr.func)
            last = self.aliases.get(fn, fn).split(".")[-1]
            if last.removesuffix("_ns") in {"time", "monotonic", "perf_counter", "process_time", "thread_time"}:
                return scale_of(last)
        if isinstance(expr, (ast.Name, ast.Attribute)):
            return self.units.get(name(expr))
        if isinstance(expr, ast.BinOp):
            unit = self.clock_unit(expr.left)
            if isinstance(expr.op, ast.Sub):
                return unit or self.clock_unit(expr.right)
            factor = self.number(expr.right)
            if unit and factor and isinstance(expr.op, ast.Div):
                return unit * factor
            if isinstance(expr.op, ast.Mult):
                if unit and factor:
                    return unit / factor
                other, factor = self.clock_unit(expr.right), self.number(expr.left)
                if other and factor:
                    return other / factor
        return None

    def record(self, expr, subject, bound=3, scale=1):
        if isinstance(expr, (ast.Tuple, ast.List, ast.Dict, ast.IfExp)):
            if isinstance(expr, ast.Dict):
                parts = expr.values
            elif isinstance(expr, ast.IfExp):
                parts = [expr.body, expr.orelse]
            else:
                parts = expr.elts
            for part in parts:
                self.record(part, subject, bound, scale)
            return
        value = self.number(expr)
        if value is None:
            if bound == float("inf"):
                self.add(expr.lineno, subject, ast.unparse(expr))
            return
        seconds = value * scale
        if 0 <= seconds < bound:
            self.add(expr.lineno, subject, seconds)

    def add(self, line, subject, seconds):
        self.rows.append(Row(self.path, line, ".".join(self.scope) or "<module>", subject, seconds))

    def visit_Import(self, node):
        for item in node.names:
            self.imports[item.asname or item.name.split(".")[0]] = item.name if item.asname else item.name.split(".")[0]

    def visit_ImportFrom(self, node):
        for item in node.names:
            self.imports[item.asname or item.name] = f"{node.module}.{item.name}"
            if node.module in {"time", "asyncio"}:
                self.aliases[item.asname or item.name] = f"{node.module}.{item.name}"

    def visit_BinOp(self, node):
        if isinstance(node.op, ast.Add) and (unit := self.clock_unit(node.left)):
            self.record(node.right, f"{ast.unparse(node.left)} + offset", scale=unit)
        self.generic_visit(node)

    def visit_Constant(self, node):
        if not isinstance(node.value, str) or "sleep" not in node.value.lower():
            return
        for match in re.finditer(r"\btime\.sleep\(", node.value):
            literal = EMBEDDED_SLEEP.match(node.value, match.start())
            self.add(node.lineno, "embedded time.sleep", float(literal[1]) if literal else "computed")
        for match in SHELL_SLEEP.finditer(node.value):
            self.add(node.lineno, "shell sleep", float(match[1]) * SCALE[match[2].lower()])

    def visit_List(self, node):
        for key, value in zip(node.elts, node.elts[1:]):
            if isinstance(key, ast.Constant) and key.value == "sleep" and self.number(value) is not None:
                self.record(value, "shell sleep", float("inf"))
            if isinstance(key, ast.Constant) and isinstance(key.value, str) and key.value.startswith("--"):
                if TIMING.search(key.value.replace("-", "_")):
                    self.record(value, key.value, scale=scale_of(key.value))
        self.generic_visit(node)

    visit_Tuple = visit_List

    def parametrized(self, node):
        if len(node.args) < 2:
            return
        names, cases = node.args[:2]
        if not isinstance(names, ast.Constant) or not isinstance(names.value, str):
            return
        if not isinstance(cases, (ast.Tuple, ast.List)):
            return
        keys = [key.strip() for key in names.value.split(",")]
        for case in cases.elts:
            if isinstance(case, ast.Call) and name(case.func) == "pytest.param":
                parts = case.args
            elif len(keys) > 1 and isinstance(case, (ast.Tuple, ast.List)):
                parts = case.elts
            else:
                parts = [case]
            for key, value in zip(keys, parts):
                if TIMING.search(key):
                    self.record(value, f"parametrize({key})", scale=scale_of(key))

    def visit_Dict(self, node):
        for key, value in zip(node.keys, node.values):
            if isinstance(key, ast.Constant) and isinstance(key.value, str) and TIMING.search(key.value):
                self.record(value, key.value, scale=scale_of(key.value))
        self.generic_visit(node)

    def visit_AnnAssign(self, node):
        self.assignment(name(node.target), node.value)
        self.generic_visit(node)

    def visit_FunctionDef(self, node):
        previous = self.values, self.units, self.imports, self.aliases
        self.values, self.units, self.imports, self.aliases = (scope.copy() for scope in previous)
        self.scope.append(node.name)
        if hasattr(node, "args"):
            for arg, default in zip(reversed(node.args.posonlyargs + node.args.args), reversed(node.args.defaults)):
                self.assignment(arg.arg, default)
            for arg, default in zip(node.args.kwonlyargs, node.args.kw_defaults):
                self.assignment(arg.arg, default)
        self.generic_visit(node)
        self.scope.pop()
        self.values, self.units, self.imports, self.aliases = previous

    visit_AsyncFunctionDef = visit_ClassDef = visit_FunctionDef

    def assignment(self, key, value):
        target = name(value)
        source = self.aliases.get(target, target)
        if source in {"asyncio.sleep", "time.sleep"}:
            self.aliases[key] = source
        else:
            self.aliases.pop(key, None)
        self.units[key] = self.clock_unit(value)
        self.values[key] = self.number(value)
        if TIMING.search(key):
            self.record(value, key, scale=scale_of(key))

    def visit_Assign(self, node):
        for target in node.targets:
            if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
                for lhs, rhs in zip(target.elts, node.value.elts):
                    self.assignment(name(lhs), rhs)
            else:
                key = name(target)
                if isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant):
                    key = str(target.slice.value)
                self.assignment(key, node.value)
        self.generic_visit(node)

    def visit_Call(self, node):
        target = name(node.func)
        target = self.aliases.get(target, target)
        verb = target.split(".")[-1]
        if verb == "parametrize":
            self.parametrized(node)
        elif verb in {"setenv", "setattr", "setitem"} and len(node.args) >= 2:
            key, value = node.args[-2:]
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                if verb == "setattr" and key.value.split(".")[-1] == "sleep":
                    subject = key.value if len(node.args) == 2 else f"{name(node.args[0])}.sleep"
                    noop = (
                        isinstance(value, ast.Lambda)
                        and isinstance(value.body, ast.Constant)
                        and value.body.value is None
                    )
                    self.add(value.lineno, subject, 0.0 if noop else "replacement")
                elif TIMING.search(key.value):
                    self.record(value, key.value, scale=scale_of(key.value))
        elif verb in WAITS and node.args:
            self.record(node.args[-1], target, float("inf") if verb == "sleep" else 3)
        else:
            signatures = self.arguments.get(verb, set())
            params = next(iter(signatures)) if len(signatures) == 1 else None
            head, dot, tail = target.partition(".")
            if head in self.imports and node.args:
                params = imported_params(self.root, self.imports[head] + dot + tail) or params
            if params:
                for key, value in zip(params, node.args):
                    if TIMING.search(key):
                        self.record(value, f"{target}({key})", scale=scale_of(key))
        for kw in node.keywords:
            if kw.arg and TIMING.search(kw.arg):
                self.record(kw.value, f"{target}({kw.arg})", scale=scale_of(kw.arg))
        self.generic_visit(node)

    def visit_Compare(self, node):
        left = node.left
        for right in node.comparators:
            for expr, limit in ((left, right), (right, left)):
                if self.number(limit) is None:
                    continue
                unit = self.clock_unit(expr)
                subject = ast.unparse(expr)
                if unit or CLOCK.search(subject):
                    self.record(limit, subject, 5, unit or scale_of(subject))
            left = right
        self.generic_visit(node)


def findings(path, source, root=ROOT):
    tree = ast.parse(source)
    visitor = Visitor(path, tree, root)
    visitor.visit(tree)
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
