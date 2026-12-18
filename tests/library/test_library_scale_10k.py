"""The library at 10,500 PDFs (the pilot collection's size): catalog and listing, bulk import, metadata backfill.

Tiny generated PDFs and an in-process fake probe stand in for the 25.8 GiB collection: what is measured here is the
library's own bookkeeping (walk, hash, catalog, manifests), which grows with the number of files, not their size.
Each test bounds its wall time loosely (a regression from paging back to per-file work shows up as minutes).
"""

from __future__ import annotations

import json
from pathlib import Path
import time

import pytest

from app.modules.library import catalog as catalog_module
from app.modules.library import service as service_module
from app.modules.library.backfill import backfill
from app.modules.library.bulk_import import import_folder
from app.modules.library.probe import ProbeResult
from app.modules.library.service import LibraryService
from tests.library.test_library_backfill import GOT, Source

N = 10_500
OLD_CAP = 5_000


def pdf(n: int) -> bytes:
    body = f"%PDF-1.4\n% paper {n}\n".encode()
    return body + b"0" * (1100 - len(body))


def probe(path: Path) -> ProbeResult:
    n = int(path.read_bytes().split(b"paper ", 1)[1].split(b"\n", 1)[0])
    doi = f"doi: 10.5555/p.{n}\n" if n % 2 == 0 else ""
    return ProbeResult(status="ok", title=f"Paper {n}", pages=4, page_text=f"{doi}Published {2000 + n % 25}.")


def fill(folder: Path, numbers: range, *, per_dir: int = 500) -> None:
    for n in numbers:
        target = folder / f"d{n // per_dir:03d}" / f"p{n:05d}.pdf"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(pdf(n))


@pytest.fixture(scope="module")
def big_library(tmp_path_factory) -> tuple[LibraryService, Path]:
    """A library folder of N raw PDFs in two categories, walked once."""
    base = tmp_path_factory.mktemp("big")
    lib = base / "papers"
    fill(lib / "rsoxs", range(0, 4000))
    fill(lib / "polymers", range(4000, N))
    service = LibraryService(lib, base / "state" / "catalog.sqlite", probe=probe, max_probe=0, hash_budget=600.0)
    started = time.monotonic()
    info = service.refresh(max_probe=0)
    assert time.monotonic() - started < 120
    assert info["count"] == N and not info["truncated"] and info["unhashed"] == 0
    return service, lib


def test_the_catalog_takes_every_pdf_past_the_old_5000_cap(big_library):
    service, _ = big_library
    listing = service.list_papers(limit=100)
    assert listing["total"] == N > OLD_CAP and listing["truncated"] is False
    assert service.list_categories()["categories"] == [{"name": "polymers", "count": N - 4000},
                                                        {"name": "rsoxs", "count": 4000}]


def test_paging_walks_the_whole_catalog_once(big_library):
    service, _ = big_library
    seen, offset, pages = set(), 0, 0
    started = time.monotonic()
    while offset is not None:
        page = service.list_papers(offset=offset, limit=1000)
        seen.update(p["relpath"] for p in page["papers"])
        offset, pages = page["next_offset"], pages + 1
    assert len(seen) == N and pages == 11
    assert time.monotonic() - started < 60


def test_category_and_query_filters_page_too(big_library):
    service, _ = big_library
    page = service.list_papers(limit=50, category="rsoxs")
    assert page["total"] == 4000 and len(page["papers"]) == 50 and page["next_offset"] == 50
    hit = service.list_papers(limit=10, query="p10499")
    assert hit["total"] == 1 and hit["papers"][0]["relpath"].endswith("p10499.pdf")


def test_an_unchanged_refresh_hashes_nothing(big_library, monkeypatch):
    service, _ = big_library
    hashed: list[Path] = []
    real = service_module.sha256_file
    monkeypatch.setattr(service_module, "sha256_file", lambda p: hashed.append(p) or real(p))
    started = time.monotonic()
    info = service.refresh(max_probe=0)
    assert hashed == [] and info["count"] == N
    assert time.monotonic() - started < 30


def test_a_listing_within_the_refresh_interval_does_not_walk(big_library, monkeypatch):
    service, _ = big_library
    service.refresh_interval = 300.0
    service.refresh(max_probe=0)
    walks: list[int] = []
    real_walk = service.walk
    monkeypatch.setattr(service, "walk", lambda: walks.append(1) or real_walk())
    for offset in range(0, 5000, 500):
        service.list_papers(offset=offset, limit=500)
    assert walks == []
    service.refresh_interval = 0.0


def test_new_files_beyond_the_hash_budget_are_hashed_in_the_background(tmp_path):
    lib = tmp_path / "papers"
    fill(lib / "rsoxs", range(0, 2000))
    service = LibraryService(lib, tmp_path / "state" / "catalog.sqlite", probe=probe, max_probe=0, hash_budget=0.0)
    first = service.list_papers(limit=10)  # the budget is spent at once: the rest goes to the background
    assert first["refreshing"] is True and first["unhashed"] > 0
    service._background.join(timeout=120)  # noqa: SLF001 - wait for the background walk in the test only
    assert service.catalog.count() == 2000


def test_the_cap_is_a_setting(tmp_path):
    lib = tmp_path / "papers"
    fill(lib / "rsoxs", range(0, 300))
    service = LibraryService(lib, tmp_path / "state" / "catalog.sqlite", probe=probe, max_probe=0, max_papers=120)
    info = service.refresh(max_probe=0)
    assert info["truncated"] is True and service.catalog.count() == 120


def test_bulk_import_of_10k_pdfs_and_a_rerun(tmp_path):
    lib = tmp_path / "papers"
    lib.mkdir()
    src = tmp_path / "incoming"
    fill(src, range(N))
    for n in range(0, 300):  # 300 exact copies inside the source
        (src / "copies").mkdir(exist_ok=True)
        (src / "copies" / f"c{n}.pdf").write_bytes(pdf(n))
    service = LibraryService(lib, tmp_path / "state" / "catalog.sqlite", probe=probe, max_probe=0)
    started = time.monotonic()
    report = import_folder(service, src, "rsoxs", apply=True, workers=4)
    assert time.monotonic() - started < 300
    assert report.counts["imported"] == N and report.counts["duplicate_in_source"] == 300
    rows = json.loads((lib / "rsoxs" / "manifest.json").read_text())["papers"]
    assert len(rows) == N == service.catalog.count() == len({r["pdf_sha256"] for r in rows})
    assert sum(1 for r in rows if r.get("doi")) == N // 2
    assert sorted(p.name for p in (lib / "rsoxs").iterdir() if p.is_dir()) == [str(2000 + y) for y in range(25)]
    again = import_folder(service, src, "rsoxs", apply=True, workers=4)
    assert again.counts["imported"] == 0 and again.counts["duplicate_in_library"] == N
    assert service.list_papers(limit=1)["total"] == N


def test_backfill_over_10k_rows_resumes_and_respects_the_delay(tmp_path, monkeypatch):
    category = tmp_path / "rsoxs"
    category.mkdir()
    papers = [{"doi": f"10.5555/p.{n}", "title": f"Paper {n}", "abstract": None,
               "pdf_path": f"papers/rsoxs/2020/p{n}.pdf", "pdf_sha256": f"{n:064x}"} for n in range(N)]
    (category / "manifest.json").write_text(json.dumps({"corpus": "rsoxs", "papers": papers}), encoding="utf-8")
    known = {f"10.5555/p.{n}": GOT for n in range(N) if n % 10}  # one in ten is not in the registry
    writes: list[int] = []
    from app.modules.library import backfill as module

    real = module.fill_rows_metadata
    monkeypatch.setattr(module, "fill_rows_metadata", lambda m, items: writes.append(len(items)) or real(m, items))

    class StopAt(Source):
        def __call__(self, key):
            if len(self.calls) == 4321:
                raise KeyboardInterrupt
            return super().__call__(key)

    slept: list[float] = []
    started = time.monotonic()
    first = backfill(tmp_path, apply=True, openalex=StopAt(known), arxiv=Source({}), sleep=slept.append, delay=0.2,
                     flush_every=200)
    assert first.stopped == "interrupted"
    assert first.counts()["updated"] + first.counts()["not_found"] == 4321
    assert slept == [0.2] * 4321  # one pause between every two rows asked
    oa = Source(known)
    second = backfill(tmp_path, apply=True, openalex=oa, arxiv=Source({}), sleep=lambda s: None, flush_every=200)
    assert len(oa.calls) == N - 4321  # nothing asked twice
    oa.calls.clear()
    third = backfill(tmp_path, apply=True, openalex=oa, arxiv=Source({}), sleep=lambda s: None, flush_every=200)
    assert oa.calls == [] and third.counts()["already_checked"] == N // 10
    rows = json.loads((category / "manifest.json").read_text())["papers"]
    assert sum(1 for r in rows if r.get("authors")) == N - N // 10
    assert second.counts()["updated"] + first.counts()["updated"] == N - N // 10
    assert max(writes) <= 200 and len(writes) <= N // 200 + 4  # batched: about 55 writes, not 10,500
    assert time.monotonic() - started < 300


def test_the_catalog_module_keeps_no_5000_constant():
    assert not hasattr(catalog_module, "MAX_INDEX_DOCUMENTS")
