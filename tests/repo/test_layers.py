"""legato's modules import each other in layers, never in a circle, so each can be read and loaded on its own.

The graph counts every import of a legato module: at the top, inside functions and under `if`/`try`, but not the
ones under `if TYPE_CHECKING:` (types only, never run). An import inside a function to dodge a cycle is still a cycle
here. AGENTS.md lists the layers.
"""
from __future__ import annotations

import ast
from pathlib import Path

import legato

PACKAGE = Path(legato.__file__).resolve().parent

# Imports that point up a layer, each with why it is still there. Keep this list short: move the code instead.
ALLOWED_UP: set[tuple[str, str]] = set()

# The layers, lowest first (AGENTS.md). A module imports from its own layer or a lower one, never a higher one. Each
# entry is a module or a package (and everything in it); the longest that matches places a module.
LAYERS = [
    ("base", ["legato._version", "legato.actions", "legato.model", "legato.claude_code", "legato.safety", "legato.config",
              "legato.tools"]),
    ("desktops", ["legato.desktops", "legato.providers", "legato.env", "legato.winread"]),
    ("loop", ["legato.loop", "legato.requirements"]),
    ("agent", ["legato.agent", "legato.app_engine"]),
    ("front ends", ["legato.mcp_server", "legato.cli", "legato.mac_vm", "legato.__main__", "legato.rl", "legato"]),
]


def _layer(module: str) -> int | None:
    found = [(len(p), i) for i, (_, prefixes) in enumerate(LAYERS) for p in prefixes
             if module == p or module.startswith(p + ".")]
    return max(found)[1] if found else None


def _modules() -> dict[str, Path]:
    out = {}
    for path in PACKAGE.rglob("*.py"):
        parts = ("legato",) + path.relative_to(PACKAGE).with_suffix("").parts
        out[".".join(parts[:-1] if parts[-1] == "__init__" else parts)] = path
    return out


def _resolve(name: str, modules: dict) -> str | None:
    """The module that `name` (a module, or a name inside one) comes from."""
    while name and name not in modules:
        name = name.rpartition(".")[0]
    return name or None


def _is_type_checking(test: ast.expr) -> bool:
    return isinstance(test, ast.Name) and test.id == "TYPE_CHECKING" or \
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _imports(module: str, path: Path, modules: dict) -> set[str]:
    """The legato modules `module` imports, wherever in the file."""
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]
    found: set[str] = set()

    def visit(node: ast.AST) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.If) and _is_type_checking(child.test):
                visit(ast.Module(body=child.orelse, type_ignores=[]))
                continue
            if isinstance(child, ast.Import):
                names = [a.name for a in child.names]
            elif isinstance(child, ast.ImportFrom):
                base = child.module or ""
                if child.level:
                    up = package.split(".")[:len(package.split(".")) - (child.level - 1)]
                    base = ".".join(up + ([child.module] if child.module else []))
                # `from legato import config` imports the module legato.config; `from legato import x` the root
                names = [f"{base}.{a.name}" for a in child.names]
            else:
                names = []
            for name in names:
                target = _resolve(name, modules)
                if target and target != module:
                    found.add(target)
            visit(child)
    visit(ast.parse(path.read_text(), str(path)))
    return found


def _graph() -> dict[str, set[str]]:
    modules = _modules()
    return {m: _imports(m, p, modules) for m, p in modules.items()}


def _cycles(graph: dict[str, set[str]]) -> list[list[str]]:
    """The strongly connected components with more than one module (Tarjan's algorithm, without recursion)."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    out = []
    for root in sorted(graph):
        if root in index:
            continue
        work = [(root, iter(sorted(graph[root])))]
        index[root] = low[root] = len(index)
        stack.append(root)
        on_stack.add(root)
        while work:
            node, children = work[-1]
            child = next(children, None)
            if child is not None:
                if child not in index:
                    index[child] = low[child] = len(index)
                    stack.append(child)
                    on_stack.add(child)
                    work.append((child, iter(sorted(graph.get(child, ())))))
                elif child in on_stack:
                    low[node] = min(low[node], index[child])
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[node])
            if low[node] == index[node]:
                part = []
                while True:
                    m = stack.pop()
                    on_stack.discard(m)
                    part.append(m)
                    if m == node:
                        break
                if len(part) > 1:
                    out.append(sorted(part))
    return out


def test_no_import_cycles():
    graph = _graph()
    for a, b in ALLOWED_UP:
        graph[a].discard(b)
    cycles = _cycles(graph)
    detail = ["  " + " <-> ".join(c) + "\n" + "\n".join(f"    {a} imports {b}" for a in c for b in sorted(graph[a])
                                                         if b in c) for c in cycles]
    assert not cycles, "legato modules import each other in a circle:\n" + "\n".join(detail)


def test_allowed_upward_imports_are_still_needed():
    graph = _graph()
    gone = [edge for edge in ALLOWED_UP if edge[1] not in graph.get(edge[0], ())]
    assert not gone, f"no longer imported, take them out of ALLOWED_UP: {gone}"


def test_nothing_inside_imports_the_package_root():
    """legato/__init__.py is the public API on top of everything; code inside the package imports the module it
    needs (legato.config, legato._version), never `legato` itself."""
    graph = _graph()
    assert [m for m, deps in graph.items() if "legato" in deps] == []


def test_the_graph_sees_imports_inside_functions():
    modules = _modules()
    graph = _graph()
    assert set(graph) == set(modules) and "legato.loop.harness" in graph["legato"]
    assert "legato.loop.harness" in graph["legato.loop.check"]
    assert _cycles({"a": {"b"}, "b": {"c"}, "c": {"a"}, "d": {"a"}}) == [["a", "b", "c"]]


def test_every_module_has_a_layer():
    assert [m for m in _modules() if _layer(m) is None] == []


def test_modules_import_only_their_own_layer_or_lower():
    graph = _graph()
    up = [f"{m} ({LAYERS[_layer(m)][0]}) imports {d} ({LAYERS[_layer(d)][0]})"
          for m, deps in sorted(graph.items()) for d in sorted(deps)
          if (m, d) not in ALLOWED_UP and _layer(d) > _layer(m)]
    assert not up, "an import points up a layer; move the code down instead:\n" + "\n".join(up)

