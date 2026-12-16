"""F1 (forge embedding, v0.1.4): no module under app/ imports ``app`` absolutely.

``from app.modules.x import y`` works in a checkout and raises ``ModuleNotFoundError: app`` once the tree is
installed as ``f2w``. ``scripts/ci/check_relative_imports.py`` is the lint (run by the python-quality gate); these
tests run it over app/ and prove it fails on a reintroduced import.
"""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys

REPO = Path(__file__).resolve().parents[2]
CHECKER = REPO / "scripts" / "ci" / "check_relative_imports.py"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(CHECKER), *args], cwd=REPO, capture_output=True, text=True,
                          check=False)


def test_no_module_under_app_imports_app_absolutely():
    out = _run()
    assert out.returncode == 0, out.stdout


def test_the_lint_fails_on_a_reintroduced_import(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text('"""Docstring example: from app.modules import metrics."""\n'
                   "def f():\n    from app.modules.contracts import ToolResult\n    import app.public\n"
                   "from .relative import fine\n")
    out = _run(str(bad))
    assert out.returncode == 1
    lines = [line.split(": ", 1)[1].split("  (", 1)[0] for line in out.stdout.splitlines()]
    assert lines == ["from app.modules.contracts import ...", "import app.public"]


def test_the_quality_gate_runs_the_lint():
    workflow = (REPO / ".github" / "workflows" / "forge-merge-ci.yml").read_text()
    assert "python scripts/ci/check_relative_imports.py" in workflow
