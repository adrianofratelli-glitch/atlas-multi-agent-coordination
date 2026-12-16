"""Every relative import in the app.main package resolves, including the ones inside functions.

The routes import some modules lazily (inside the handler). Those lines only run when the route is
called, so a wrong relative level there passes import time and the offline suite, then fails as a 500
on the first request (this happened when app/main.py became a package).
"""

import ast
import importlib.util
from pathlib import Path

PKG = Path(__file__).resolve().parents[1] / "app" / "main"


def _relative_imports():
    for path in sorted(PKG.glob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level:
                yield path, node


def test_package_has_lazy_imports_to_check():
    lazy = [n for p, n in _relative_imports() if n.col_offset > 0]
    assert lazy, "expected lazy imports inside route handlers"


def test_every_relative_import_resolves():
    broken = []
    for path, node in _relative_imports():
        base = "app.main" if path.name == "__init__.py" else "app.main." + path.stem
        package = base if path.name == "__init__.py" else "app.main"
        target = "." * node.level + (node.module or "")
        name = importlib.util.resolve_name(target, package)
        candidates = [name] if node.module else [f"{name}.{a.name}" for a in node.names]
        for mod in candidates:
            if importlib.util.find_spec(mod) is None:
                broken.append(f"{path.name}:{node.lineno} {target} -> {mod}")
    assert not broken, broken
