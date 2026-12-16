"""Fail when a module under app/ imports ``app`` absolutely (forge embedding task F1, v0.1.4).

``from app.modules.x import y`` works in a checkout and raises ``ModuleNotFoundError: app`` once the tree is installed
as ``f2w``; code under app/ imports its own modules relatively. ruff's ``banned-api`` cannot express the rule (ruff
resolves relative imports to ``app.*`` as well), so this AST scan is the lint. It covers imports inside functions and
``TYPE_CHECKING`` blocks; docstring examples are not imports and are not reported.

Usage::

    python scripts/ci/check_relative_imports.py            # app/ of this repository
    python scripts/ci/check_relative_imports.py PATH ...   # files or directories

Exit status 1 and one ``path:line: statement`` line per offence when any is found.
"""
from __future__ import annotations

import ast
from collections.abc import Iterable, Sequence
from pathlib import Path
import sys

REPO = Path(__file__).resolve().parents[2]


def _is_app(name: str) -> bool:
    return name == "app" or name.startswith("app.")


def offences(path: Path) -> list[tuple[int, str]]:
    """``(line, statement)`` for every absolute ``app`` import in ``path``."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module and _is_app(node.module):
            found.append((node.lineno, f"from {node.module} import ..."))
        elif isinstance(node, ast.Import):
            found.extend((node.lineno, f"import {a.name}") for a in node.names if _is_app(a.name))
    return sorted(found)


def python_files(targets: Iterable[Path]) -> list[Path]:
    """Every ``.py`` file under ``targets`` (files are taken as given), sorted."""
    files: set[Path] = set()
    for target in targets:
        files.update(target.rglob("*.py") if target.is_dir() else [target])
    return sorted(files)


def main(argv: Sequence[str] | None = None) -> int:
    """Report every offence under the given paths (default ``app/``); return 1 when there is any."""
    args = list(sys.argv[1:] if argv is None else argv)
    targets = [Path(a) for a in args] or [REPO / "app"]
    bad = [(path, line, text) for path in python_files(targets) for line, text in offences(path)]
    for path, line, text in bad:
        sys.stdout.write(f"{path}:{line}: {text}  (import relatively; `app` is not importable when installed)\n")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
