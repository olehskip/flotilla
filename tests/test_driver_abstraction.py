"""Keep driver selection behind the registry and Driver interface."""

import ast
from itertools import pairwise

from conftest import REPO

from flotilla.drivers import DRIVERS
from flotilla.drivers.base import Driver


def test_registered_drivers_inherit_driver():
    """D2. Require every registered implementation to inherit Driver."""
    for name, cls in DRIVERS.items():
        assert issubclass(cls, Driver), name


def _driver_literal(node: ast.expr) -> bool:
    """Identify a literal registered driver name."""
    return isinstance(node, ast.Constant) and node.value in DRIVERS


def _compares_driver_name(node: ast.Compare) -> bool:
    """Check each comparison, including reversed operands and chained comparisons."""
    for op, (left, right) in zip(node.ops, pairwise([node.left, *node.comparators]), strict=True):
        if _driver_literal(left) or _driver_literal(right):
            return True
        if isinstance(op, (ast.In, ast.NotIn)) and isinstance(right, (ast.Tuple, ast.List, ast.Set)):
            if any(map(_driver_literal, right.elts)):
                return True
    return False


def test_no_driver_name_comparisons_above_drivers():
    """D2. Forbid driver-name comparisons in the package and API outside native session import."""
    package = REPO / "flotilla"
    violations = []
    for path in sorted(package.rglob("*.py")):
        if package / "drivers" in path.parents or path == package / "lifecycle" / "import_sessions.py":
            continue
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare) and _compares_driver_name(node):
                violations.append(f"{path.relative_to(REPO)}:{node.lineno}: {ast.unparse(node)}")
    assert not violations, "\n".join(violations)
