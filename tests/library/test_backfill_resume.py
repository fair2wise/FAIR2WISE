"""``f2w-library-backfill`` over thousands of rows: batched writes, resume after a stop, the request delay."""

from __future__ import annotations

import json

from app.modules.library.backfill import backfill
from tests.library.test_library_backfill import GOT, Source, read, row, write


def _counting_writes(monkeypatch):
    from app.modules.library import backfill as module

    real, writes = module.fill_rows_metadata, []

    def spy(manifest, items):
        writes.append(len(items))
        return real(manifest, items)

    monkeypatch.setattr(module, "fill_rows_metadata", spy)
    return writes


def test_manifest_is_written_in_batches_not_per_row(tmp_path, monkeypatch):
    write(tmp_path, [row(str(n)) for n in range(60)])
    writes = _counting_writes(monkeypatch)
    report = backfill(tmp_path, apply=True, openalex=Source({f"10.1/{n}": GOT for n in range(60)}),
                      arxiv=Source({}), sleep=lambda s: None, flush_every=25)
    assert report.counts()["updated"] == 60
    assert writes == [25, 25, 10]
    assert all(r["authors"] == GOT["authors"] for r in read(tmp_path))


def test_not_found_rows_are_stamped_and_skipped_on_rerun(tmp_path):
    write(tmp_path, [row("a"), row("b")])
    oa = Source({"10.1/a": GOT})
    first = backfill(tmp_path, apply=True, openalex=oa, arxiv=Source({}), sleep=lambda s: None)
    assert first.counts()["updated"] == 1 and first.counts()["not_found"] == 1
    stamp = read(tmp_path)[1]["metadata_backfill"]
    assert stamp["outcome"] == "not_found" and stamp["repair"] is False
    oa.calls.clear()
    second = backfill(tmp_path, apply=True, openalex=oa, arxiv=Source({}), sleep=lambda s: None)
    assert oa.calls == [] and second.counts()["already_checked"] == 1 and second.counts()["already_filled"] == 1
    third = backfill(tmp_path, apply=True, openalex=oa, arxiv=Source({}), sleep=lambda s: None, recheck=True)
    assert oa.calls == ["10.1/b"] and third.counts()["not_found"] == 1


def test_a_plain_stamp_does_not_skip_a_repair_run(tmp_path):
    write(tmp_path, [row("a", authors=["X"], abstract="y", metadata_backfill={"outcome": "not_found",
                                                                              "checked": "2026-01-01",
                                                                              "repair": False})])
    oa = Source({"10.1/a": {**GOT, "title": "T", "venue": "V", "year": 2020}})
    report = backfill(tmp_path, apply=True, openalex=oa, arxiv=Source({}), sleep=lambda s: None, repair=True)
    assert oa.calls == ["10.1/a"] and report.counts()["updated"] == 1


def test_failed_rows_are_not_stamped_and_are_asked_again(tmp_path):
    from app.modules.literature.legacy_download import JSONFetchError

    write(tmp_path, [row("a")])
    oa = Source({"10.1/a": JSONFetchError("timeout", status=None)})
    assert backfill(tmp_path, apply=True, openalex=oa, arxiv=Source({}), sleep=lambda s: None).counts()["failed"] == 1
    assert "metadata_backfill" not in read(tmp_path)[0]
    oa.table["10.1/a"] = GOT
    assert backfill(tmp_path, apply=True, openalex=oa, arxiv=Source({}), sleep=lambda s: None).counts()["updated"] == 1


def test_an_interrupt_writes_the_batch_in_hand_and_a_rerun_continues(tmp_path):
    write(tmp_path, [row(str(n)) for n in range(40)])
    table = {f"10.1/{n}": GOT for n in range(40)}

    class StopAt(Source):
        def __call__(self, key):
            if len(self.calls) == 17:
                raise KeyboardInterrupt
            return super().__call__(key)

    first = backfill(tmp_path, apply=True, openalex=StopAt(table), arxiv=Source({}), sleep=lambda s: None,
                     flush_every=25)
    assert first.stopped == "interrupted" and first.counts()["updated"] == 17
    assert sum(1 for r in read(tmp_path) if r.get("authors")) == 17  # written although the batch was not full
    oa = Source(table)
    second = backfill(tmp_path, apply=True, openalex=oa, arxiv=Source({}), sleep=lambda s: None)
    assert len(oa.calls) == 23 and second.counts()["already_filled"] == 17 and second.counts()["updated"] == 23


def test_the_delay_is_slept_between_rows_asked(tmp_path):
    write(tmp_path, [row(str(n)) for n in range(5)] + [row("x", doi=None)])
    slept: list[float] = []
    backfill(tmp_path, apply=True, openalex=Source({}), arxiv=Source({}), sleep=slept.append, delay=0.25)
    assert slept == [0.25] * 4  # between the five rows asked; none for the unfillable row


def test_progress_reports_running_counts(tmp_path):
    write(tmp_path, [row(str(n)) for n in range(120)])
    seen: list[dict] = []
    backfill(tmp_path, apply=True, openalex=Source({f"10.1/{n}": GOT for n in range(120)}), arxiv=Source({}),
             sleep=lambda s: None, progress=seen.append)
    assert [s["asked"] for s in seen] == [50, 100, 120] and seen[-1]["done"] is True
    assert "Paper" not in json.dumps(seen)
