"""T28D (AUD-14): the task status overlay covers the companion task graph and names real merges.

``docs/migration/companion/task_graph.json`` stays byte-for-byte as supplied, so task progress
lives in ``docs/migration/task_status.json``. Every task id of the graph must appear there, and
every entry marked ``merged`` must point at a first-parent commit of the integration branch (``forge_merge``,
which ``main`` merged as a branch: see :func:`_first_parent_log`).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
TASK_GRAPH = REPO / "docs" / "migration" / "companion" / "task_graph.json"
STATUS = REPO / "docs" / "migration" / "task_status.json"
BASELINE = "222b1e7b130567dbf4a3242697ac2b465794a38d"
STATUSES = {"merged", "open", "blocked_on_owner", "superseded"}


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _git_log(revisions: str) -> list[str] | None:
    """``git log --first-parent`` lines ``hash<TAB>parents<TAB>subject``; ``None`` when git cannot answer."""
    try:
        done = subprocess.run(
            ["git", "log", "--first-parent", "--format=%H%x09%P%x09%s", revisions],
            cwd=REPO, capture_output=True, text=True, check=False,
        )
    except OSError:
        return None
    if done.returncode != 0:
        return None
    return done.stdout.splitlines()


def _first_parent_log() -> dict[str, str] | None:
    """Full hash -> subject of the integration history since ``BASELINE``; ``None`` outside a full checkout.

    The integration history is the first-parent chain of HEAD plus the first-parent chain of every branch merged into
    it (one level). The task merges were made on ``forge_merge``, which reached ``main`` as the second parent of a pull
    request merge, so on ``main`` they are first-parent commits of that merged branch, not of ``main`` itself.
    """
    lines = _git_log(f"{BASELINE}..HEAD")
    if not lines:
        return None
    out: dict[str, str] = {}
    for line in lines:
        sha, parents, subject = line.split("\t", 2)
        out[sha] = subject
        for merged in parents.split()[1:]:
            for inner in _git_log(f"{BASELINE}..{merged}") or ():
                inner_sha, _, inner_subject = inner.split("\t", 2)
                out.setdefault(inner_sha, inner_subject)
    return out


def test_every_task_graph_id_has_a_status_entry():
    graph_ids = {task["id"] for task in _load(TASK_GRAPH)["tasks"]}
    status = _load(STATUS)
    entries = {entry["id"]: entry for entry in status["tasks"]}
    assert graph_ids <= set(entries), sorted(graph_ids - set(entries))
    assert len(entries) == len(status["tasks"]), "duplicate task ids in task_status.json"
    for entry in status["tasks"]:
        assert entry["status"] in STATUSES, entry["id"]
        assert entry["gate"] in {"H0", "H1", "H2", "H3", "H4", "H5", "H6", "H7", "H8"}, entry["id"]
        if entry["status"] == "merged":
            assert isinstance(entry["merge_commit"], str) and len(entry["merge_commit"]) == 40, entry["id"]
        else:
            assert entry["merge_commit"] is None, entry["id"]
            assert entry.get("note"), entry["id"]


def test_the_companion_task_graph_is_untouched():
    """The overlay exists because the companion bundle is frozen; it must still say not_started."""
    assert {task["status"] for task in _load(TASK_GRAPH)["tasks"]} == {"not_started"}


def test_every_merged_task_names_a_first_parent_commit():
    log = _first_parent_log()
    if log is None:
        pytest.skip("not a git checkout with the forge_merge history")
    status = _load(STATUS)
    assert status["baseline_commit"] == BASELINE
    missing = [entry["id"] for entry in status["tasks"]
               if entry["status"] == "merged" and entry["merge_commit"] not in log]
    assert missing == [], missing
    for entry in status["tasks"]:
        if entry["status"] == "merged":
            assert entry["merge_commit_subject"] == log[entry["merge_commit"]], entry["id"]
