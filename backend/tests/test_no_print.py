"""Backend code logs through `logging` (app/core/log_config.py), never print()."""

import ast
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent / "app"


def test_no_print_calls_in_app():
    offenders = []
    for path in sorted(APP_DIR.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
                offenders.append(f"{path.relative_to(APP_DIR.parent)}:{node.lineno}")
    assert not offenders, "use logger.<level>() instead of print():\n" + "\n".join(offenders)
