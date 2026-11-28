"""Architecture boundary: only the evaluation harness may read evaluation-only data."""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "roboguard"


def _imports(path: Path) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_runtime_code_never_imports_evaluation():
    offenders = [
        str(p.relative_to(SRC))
        for p in SRC.rglob("*.py")
        if "evaluation" not in p.relative_to(SRC).parts
        and any(m.startswith("roboguard.evaluation") for m in _imports(p))
    ]
    assert not offenders, offenders
