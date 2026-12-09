"""Business modules talk through outbox events and each other's ``public`` module only."""

import ast
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[2] / "app" / "modules"

# module -> (forbidden prefix, allowed exceptions)
RULES = {
    "sales": ("app.modules.marketing", {"app.modules.marketing.public"}),
    "marketing": ("app.modules.sales", set()),
    "messaging": ("app.modules.sales", set()),
}


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module)
        elif isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
    return names


@pytest.mark.parametrize("module", sorted(RULES))
def test_no_reach_into_another_module(module: str) -> None:
    forbidden, allowed = RULES[module]
    offending = sorted(
        f"{path.relative_to(APP)}: {name}"
        for path in (APP / module).rglob("*.py")
        for name in _imports(path)
        if name.startswith(forbidden) and name not in allowed
    )
    assert offending == []


def test_messaging_does_not_import_marketing() -> None:
    offending = [p for p in (APP / "messaging").rglob("*.py") if any(n.startswith("app.modules.marketing") for n in _imports(p))]
    assert offending == []
