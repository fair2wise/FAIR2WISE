"""Replay recorded model runs offline (0.1.7, D2) and score extractions against labels (C5).

A run is recorded with :class:`RecordingModel` and answered again by :class:`ReplayModel`: same calls, no network, no
cost. Real recordings under ``tests/fixtures/ingest_recordings/<name>/`` (``scripts/ingest_real_run.py``) are replayed
too; without any, those cases skip and the recorded fake run below still checks the mechanics.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import smoke_installed_client as smoke  # noqa: E402
from test_embedded_ingest import _client, guarded  # noqa: E402,F401  # guarded: a fixture
from test_ingest_cost_and_resume import DOI, ToolModel, _pages, _plan_and_run  # noqa: E402

from app import public  # noqa: E402
from app.modules.embedded_recording import RecordingModel, ReplayModel, read_recording  # noqa: E402
from app.modules.term_extractor.quality import score  # noqa: E402

pytest.importorskip("pypdfium2")

RECORDINGS = Path(__file__).resolve().parents[1] / "fixtures" / "ingest_recordings"
REAL = sorted(p for p in RECORDINGS.glob("*/") if (p / "recording.jsonl").is_file()) if RECORDINGS.is_dir() else []


def _record(tmp_path) -> tuple[Path, int]:
    rec = tmp_path / "recording.jsonl"
    terms = [{"term": "polystyrene", "category": "Material",
              "relations": [{"relation": "processed_by", "related_term": "thermal annealing"}]},
             {"term": "thermal annealing", "category": "ProcessingMethod", "relations": []}]
    model = ToolModel(terms)
    with _client(tmp_path / "rec", RecordingModel(model, rec)) as client:
        client.store_paper_pdf(DOI, _pages(5))
        _, _, status = _plan_and_run(client)
        assert status.data["state"] == "completed"
    return rec, len(model.calls)


def test_a_recorded_run_replays_offline_with_the_same_calls(tmp_path, guarded):
    rec, calls = _record(tmp_path)
    assert len(list(read_recording(rec))) == calls
    replay = ReplayModel(rec)
    with _client(tmp_path / "replay", replay) as client:
        client.store_paper_pdf(DOI, _pages(5))
        plan, _, status = _plan_and_run(client)
        assert status.data["state"] == "completed", status.data
        assert replay.missing == [] and replay.calls == calls
        assert abs(calls / plan.data["estimate"]["model_calls"] - 1) <= 0.5  # A1 on the recorded run
        [verdict] = status.data["verdicts"]
        assert verdict["terms"] == 2 and verdict["relations"] == 1


def test_a_replayed_run_stops_at_the_limit_and_resumes_without_redoing_pages(tmp_path, guarded):
    rec, calls = _record(tmp_path)
    replay = ReplayModel(rec)
    with _client(tmp_path / "replay", replay) as client:
        client.store_paper_pdf(DOI, _pages(5))
        _, job, paused = _plan_and_run(client, max_model_calls=3)
        assert paused.data["state"] == "paused"
        assert replay.calls == 2  # A4: never past the limit (3), and no page is started that 1 call cannot finish
        [verdict] = paused.data["verdicts"]
        assert verdict["pages_done"] == 1 and "the next page needs about 2 calls" in paused.data["pause_reason"]
        while client.ingest_status(job).data["state"] == "paused":
            client.resume_ingest(job)
            client.wait_for_ingest(job, timeout=120)
        assert client.ingest_status(job).data["state"] == "completed"
        assert replay.calls == calls and replay.missing == []  # no page redone, no call wasted on a cut page


@pytest.mark.parametrize("folder", REAL, ids=[p.name for p in REAL])
def test_real_recordings_replay(tmp_path, guarded, folder):  # pragma: no cover - runs once a recording is committed
    meta = json.loads((folder / "meta.json").read_text())
    replay = ReplayModel(folder / "recording.jsonl", budget_error=public.BudgetExhausted)
    with _client(tmp_path, replay) as client:
        client.store_paper_pdf(meta["doi"], (folder / "paper.pdf").read_bytes())
        plan, job, status = _plan_and_run(client, merge_during_extraction=bool(meta.get("merge_during_extraction")))
        assert status.data["state"] == "completed", status.data
        assert replay.missing == []
        assert abs(meta["calls"] / plan.data["estimate"]["model_calls"] - 1) <= 0.5  # A1: within +-50%
        if (folder / "labels.json").is_file():
            terms = json.loads(next((tmp_path / "state" / "ingest" / "papers").glob("*/terms.json")).read_text())
            result = score(terms["terms"], json.loads((folder / "labels.json").read_text()))
            assert result["terms_correct"] >= meta.get("min_terms_correct", 0.0)


def test_quality_score():
    labels = {"doi": DOI, "terms": [{"term": "tar balls", "also": ["TBs"]}, {"term": "brown carbon"},
                                    {"term": "soot"}],
              "relations": [{"subject": "tar balls", "relation": "*", "object": "brown carbon"}],
              "wrong": ["type-B particles"]}
    terms = [{"term": "tar balls (TBs)", "relations": [{"relation": "related_to", "related_term": "brown carbon"}]},
             {"term": "brown carbon", "relations": []},
             {"term": "type-B particles", "relations": []},
             {"term": "air", "flags": ["relation_target"], "relations": []}]
    result = score(terms, labels)
    assert result["terms_extracted"] == 3  # relation-target stubs are not counted
    assert result["terms_correct"] == round(2 / 3, 3) and result["terms_found"] == round(2 / 3, 3)
    assert result["relations_correct"] == 1.0 and result["relations_found"] == 1.0
    assert result["wrong_terms"] == ["type-B particles"]


def test_the_real_run_script_builds_its_table():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
    import ingest_real_run as script

    out = script.table({"papers": [{"doi": "10.1038/ncomms3122", "result": "completed", "runs": 1, "calls": 20,
                                    "estimate_calls": 14, "tokens": 90_000, "time_s": 40, "terms": 80,
                                    "relations": 150, "related_to_share": 0.12}], "pages_redone": 0})
    assert "| 10.1038/ncomms3122 | before | completed | 96 |" in out
    assert "| | after | completed | 20 (est. 14) |" in out and "12%" in out
    assert smoke is not None
