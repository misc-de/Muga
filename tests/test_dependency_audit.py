"""What the exceptions of the dependency audit in CI rest on."""

from __future__ import annotations

import ast
from pathlib import Path

MUGA = Path(__file__).resolve().parent.parent / "muga"


def test_pillows_imagemath_is_not_used() -> None:
    """CI ignores CVE-2026-137940, a crash in ImageMath, because of this."""
    sources = sorted(MUGA.rglob("*.py"))
    assert sources
    users = []
    for source in sources:
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [alias.name for alias in node.names] + [getattr(node, "module", "") or ""]
            elif isinstance(node, ast.Attribute):
                names = [node.attr]
            else:
                continue
            if any("ImageMath" in name for name in names):
                users.append(f"{source.name}:{node.lineno}")
    assert users == []
