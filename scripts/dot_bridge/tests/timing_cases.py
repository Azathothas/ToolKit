"""Print candidate timing sites by test, including local helpers and explicitly requested fixtures."""

import ast
from collections import defaultdict

from timing_inventory import ROOT, Visitor, name

DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def wait_for(row, nodes):
    if "sleep" not in row.subject:
        return row.subject
    for node in nodes:
        if isinstance(node, ast.While) and node.lineno <= row.line <= node.end_lineno:
            return "while " + display(node.test)
    for node in nodes:
        if isinstance(node, (ast.Assert, ast.If)) and row.line < node.lineno <= row.line + 5:
            return "before " + display(node.test)
    return row.subject


def display(expr):
    # Arguments can contain synthetic credentials. Print identifiers and comparisons only.
    fresh = ast.parse(ast.unparse(expr), mode="eval")
    for part in ast.walk(fresh):
        if isinstance(part, ast.Constant) and isinstance(part.value, (str, bytes)):
            part.value = "..."
    return ast.unparse(fresh).replace("\n", " ")


def cases(root=ROOT):
    paths = sorted(root.rglob("*.py"))
    modules = {p: p.relative_to(root).with_suffix("").as_posix().replace("/", ".") for p in paths}
    files = {p.name: mod for p, mod in modules.items()}
    imports = defaultdict(dict)
    refs = defaultdict(set)
    sites = defaultdict(list)
    tests = {}
    members = defaultdict(set)
    autouse = defaultdict(set)
    for path, module in modules.items():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        relative = path.relative_to(root).as_posix()
        scan = Visitor(relative, tree, root)
        scan.visit(tree)
        by_scope = defaultdict(list)
        for row in scan.rows:
            by_scope[row.scope].append(row)
        for statement in ast.walk(tree):
            if isinstance(statement, ast.ImportFrom):
                for item in statement.names:
                    imports[module][item.asname or item.name] = (statement.module, item.name)
            if isinstance(statement, ast.Import):
                for item in statement.names:
                    imports[module][item.asname or item.name] = (item.name, "<module>")

        def index(node, scope):
            key = (module, scope)
            # Nested functions belong to their owner unless referenced from outside, which Python disallows.
            nodes = sorted(ast.walk(node), key=lambda child: getattr(child, "lineno", 0))
            for row_scope, rows in by_scope.items():
                if row_scope == scope or row_scope.startswith(scope + "."):
                    for row in rows:
                        sites[key].append((relative, row.line, row.scope, row.seconds, wait_for(row, nodes)))
            if scope.split(".")[-1].startswith("test_") and path.name.startswith("test_"):
                tests[key] = relative + "::" + scope.replace(".", "::")
            if isinstance(node, ast.ClassDef):
                for child in node.body:
                    if isinstance(child, DEFS):
                        member = scope + "." + child.name
                        members[key].add((module, member))
                        index(child, member)
                return
            for child in nodes:
                if isinstance(child, ast.Call):
                    text = name(child.func)
                    if text:
                        refs[key].add(text)
                    if text.endswith("getfixturevalue") and child.args and isinstance(child.args[0], ast.Constant):
                        refs[key].add(str(child.args[0].value))
                elif isinstance(child, ast.arg):
                    refs[key].add(child.arg)
                elif isinstance(child, ast.Constant) and isinstance(child.value, str) and child.value in files:
                    refs[key].add(files[child.value] + ".<script>")
            for decorator in node.decorator_list:
                if isinstance(decorator, ast.Call):
                    if name(decorator.func).endswith("usefixtures"):
                        refs[key].update(arg.value for arg in decorator.args if isinstance(arg, ast.Constant))
                    if name(decorator.func).endswith("fixture") and any(
                        kw.arg == "autouse" and isinstance(kw.value, ast.Constant) and kw.value.value is True
                        for kw in decorator.keywords
                    ):
                        autouse[module].add(key)

        for statement in tree.body:
            if isinstance(statement, DEFS):
                index(statement, statement.name)
        for row in by_scope["<module>"]:
            sites[module, "<module>"].append((relative, row.line, row.scope, row.seconds, row.subject))

    defined = set(refs) | set(sites) | set(members)
    graph = defaultdict(set)
    for (module, scope), names in refs.items():
        edges = graph[module, scope]
        for ref in names:
            head, dot, tail = ref.partition(".")
            if ref.endswith(".<script>"):
                edges.update(k for k in defined if k[0] == ref.removesuffix(".<script>"))
            elif head in imports[module]:
                other, target = imports[module][head]
                edges.add((other, tail if target == "<module>" else target))
            else:
                edges.add((module, head))
                if "." in scope and head == "self" and dot:
                    edges.add((module, scope.rsplit(".", 1)[0] + "." + tail))
                if (module, head) not in defined:
                    edges.add(("conftest", head))
        edges.intersection_update(defined)
    for test, node_id in tests.items():
        reached, work = set(), [test, *autouse[test[0]], (test[0], "<module>")]
        result = set()
        while work:
            key = work.pop()
            if key not in reached:
                reached.add(key)
                result.update(sites[key])
                work.extend(graph[key] | members[key])
        for site in sorted(result, key=lambda item: (item[0], item[1], item[2], str(item[3]), item[4])):
            yield node_id, *site


if __name__ == "__main__":
    print("test", "source", "line", "scope", "seconds", "wait or observation", sep="\t")
    for case in cases():
        print(*case, sep="\t")
