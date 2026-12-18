"""``f2w-library-import``: a folder of PDFs becomes library papers as uploads would (dedupe, year folder, manifest)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from app.modules.library.bulk_import import import_folder, probe_pending
from app.modules.library.probe import ProbeResult
from app.modules.library.service import LibraryService


def pdf(n: int, *, size: int = 1500) -> bytes:
    body = f"%PDF-1.4\n% paper {n}\n".encode()
    return body + b"0" * (size - len(body))


def probe_from_bytes(path: Path) -> ProbeResult:
    """Every fake paper says its number; papers ``n % 3 == 0`` carry a DOI, years cycle 2015..2019."""
    n = int(path.read_bytes().split(b"paper ", 1)[1].split(b"\n", 1)[0])
    doi = f"doi: 10.5555/paper.{n}\n" if n % 3 == 0 else ""
    return ProbeResult(status="ok", title=f"Paper {n}", pages=3, page_text=f"{doi}Published {2015 + n % 5}.")


def make(tmp_path: Path, **kw) -> tuple[LibraryService, Path]:
    lib = tmp_path / "papers"
    lib.mkdir(exist_ok=True)
    service = LibraryService(lib, tmp_path / "state" / "catalog.sqlite", probe=kw.pop("probe", probe_from_bytes), **kw)
    return service, lib


def source(tmp_path: Path, numbers, *, nested: bool = False) -> Path:
    src = tmp_path / "incoming"
    for n in numbers:
        target = src / (f"sub{n % 4}" if nested else "") / f"paper {n}.pdf"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(pdf(n))
    return src


def manifest(lib: Path, category: str) -> list[dict]:
    return json.loads((lib / category / "manifest.json").read_text(encoding="utf-8"))["papers"]


def test_dry_run_counts_and_writes_nothing(tmp_path):
    service, lib = make(tmp_path)
    src = source(tmp_path, range(6))
    report = import_folder(service, src, "rsoxs")
    assert report.counts["would_import"] == 6 and report.counts["imported"] == 0
    assert not (lib / "rsoxs").exists() and service.catalog.count() == 0


def test_apply_copies_into_year_folders_with_catalog_and_manifest_rows(tmp_path):
    service, lib = make(tmp_path)
    src = source(tmp_path, range(10), nested=True)
    report = import_folder(service, src, "rsoxs", apply=True, workers=3)
    assert report.counts["imported"] == 10 and report.manifest["added"] == 10
    rows = {r["relpath"]: r for r in service.catalog.rows()}
    assert len(rows) == 10
    for rel, row in rows.items():
        category, year, _ = rel.split("/")
        assert category == "rsoxs" and year in {"2015", "2016", "2017", "2018", "2019"}
        assert row["meta_status"] == "ok" and row["title"]
    listed = manifest(lib, "rsoxs")
    assert {r["pdf_sha256"] for r in listed} == {r["sha256"] for r in rows.values()}
    assert all(r["source"] == "import" for r in listed)
    assert sum(1 for r in listed if r.get("doi")) == 4  # papers 0, 3, 6, 9
    assert sorted(p.name for p in src.rglob("*.pdf")) == sorted(f"paper {n}.pdf" for n in range(10))  # source untouched


def test_rerun_is_a_no_op(tmp_path):
    service, lib = make(tmp_path)
    src = source(tmp_path, range(8))
    import_folder(service, src, "rsoxs", apply=True)
    before = (lib / "rsoxs" / "manifest.json").read_bytes()
    again = import_folder(service, src, "rsoxs", apply=True)
    assert again.counts["imported"] == 0 and again.counts["duplicate_in_library"] == 8
    assert (lib / "rsoxs" / "manifest.json").read_bytes() == before
    assert service.catalog.count() == 8


def test_dedupe_across_the_library_and_inside_the_source(tmp_path):
    service, lib = make(tmp_path)
    (lib / "other" / "2020").mkdir(parents=True)
    (lib / "other" / "2020" / "already.pdf").write_bytes(pdf(1))
    src = source(tmp_path, range(4))
    (src / "copy of paper 2.pdf").write_bytes(pdf(2))
    report = import_folder(service, src, "rsoxs", apply=True)
    assert report.counts["imported"] == 3
    assert report.counts["duplicate_in_library"] == 1  # paper 1, already under other/
    assert report.counts["duplicate_in_source"] == 1
    assert service.catalog.count() == 4


def test_a_missing_manifest_row_is_restored_on_rerun(tmp_path):
    service, lib = make(tmp_path)
    src = source(tmp_path, range(5))
    import_folder(service, src, "rsoxs", apply=True)
    data = json.loads((lib / "rsoxs" / "manifest.json").read_text())
    data["papers"] = data["papers"][:2]  # as if a run died between the copies and the manifest write
    (lib / "rsoxs" / "manifest.json").write_text(json.dumps(data))
    again = import_folder(service, src, "rsoxs", apply=True)
    assert again.counts["manifest_restored"] == 3 and again.manifest["added"] == 3
    assert len(manifest(lib, "rsoxs")) == 5


def test_limit_resumes_on_the_next_run(tmp_path):
    service, _ = make(tmp_path)
    src = source(tmp_path, range(150))
    first = import_folder(service, src, "rsoxs", apply=True, limit=70)
    assert first.counts["imported"] == 70 and first.stopped == "limit"
    second = import_folder(service, src, "rsoxs", apply=True)
    assert second.counts["imported"] == 80 and second.counts["duplicate_in_library"] == 70
    assert service.catalog.count() == 150


def test_non_pdfs_small_files_and_links_are_skipped(tmp_path):
    service, _ = make(tmp_path)
    src = source(tmp_path, range(2))
    (src / "fake.pdf").write_bytes(b"not a pdf" * 200)
    (src / "tiny.pdf").write_bytes(b"%PDF-1.4 tiny")
    (src / "link.pdf").symlink_to(src / "paper 0.pdf")
    (src / ".hidden.pdf").write_bytes(pdf(99))
    report = import_folder(service, src, "rsoxs", apply=True)
    assert report.counts["imported"] == 2 and report.counts["not_pdf"] == 1 and report.counts["too_small"] == 1
    assert {s["file"] for s in report.skipped} == {"fake.pdf", "tiny.pdf"}
    assert "Paper" not in json.dumps(report.to_dict())  # no titles in the report


def test_name_clash_in_a_year_folder_gets_a_numbered_name(tmp_path):
    service, lib = make(tmp_path)
    src = tmp_path / "incoming"
    for folder, n in (("a", 0), ("b", 5)):  # same file name, same year (2015), different bytes
        (src / folder).mkdir(parents=True)
        (src / folder / "same.pdf").write_bytes(pdf(n))
    import_folder(service, src, "rsoxs", apply=True)
    assert sorted(p.name for p in (lib / "rsoxs" / "2015").iterdir()) == ["same (1).pdf", "same.pdf"]


def test_existing_category_spelling_is_kept(tmp_path):
    service, lib = make(tmp_path)
    (lib / "RSoXS").mkdir()
    import_folder(service, source(tmp_path, range(2)), "rsoxs", apply=True)
    assert sorted(p.name for p in lib.iterdir()) == ["RSoXS"]


@pytest.mark.parametrize("bad", ["../x", "a/b", ".hidden", ""])
def test_bad_category_is_refused(tmp_path, bad):
    service, _ = make(tmp_path)
    with pytest.raises(ValueError):
        import_folder(service, source(tmp_path, range(1)), bad, apply=True)


def test_a_source_inside_the_library_is_refused(tmp_path):
    service, lib = make(tmp_path)
    (lib / "inbox").mkdir()
    with pytest.raises(ValueError, match="inside the library"):
        import_folder(service, lib / "inbox", "rsoxs", apply=True)


def test_probe_pending_settles_raw_copies(tmp_path):
    service, lib = make(tmp_path, max_probe=0)
    raw = lib / "raw"
    raw.mkdir()
    for n in range(30):
        (raw / f"{n}.pdf").write_bytes(pdf(n))
    service.refresh(max_probe=0)
    assert service.catalog.pending_count() == 30
    done = probe_pending(service, workers=4)
    assert done == {"probed": 30, "pending_left": 0}


def test_the_command_line_runs_a_dry_run_and_an_import(tmp_path, monkeypatch, capsys):
    from app.modules.commands import library_import

    lib = tmp_path / "papers"
    lib.mkdir()
    src = source(tmp_path, range(3))
    monkeypatch.setenv("F2W_LIBRARY_DIR", str(lib))
    monkeypatch.setenv("F2W_WORKDIR", str(tmp_path / "work"))
    monkeypatch.setattr("app.modules.library.service.isolated_probe", lambda path, timeout: probe_from_bytes(path))
    assert library_import.main(["--category", "rsoxs", "--source", str(src), "--quiet"]) == 0
    assert json.loads(capsys.readouterr().out)["counts"]["would_import"] == 3
    assert library_import.main(["--apply", "--category", "rsoxs", "--source", str(src), "--quiet"]) == 0
    assert json.loads(capsys.readouterr().out)["counts"]["imported"] == 3
    assert (tmp_path / "work" / "library" / "catalog.sqlite").is_file()
    assert len(manifest(lib, "rsoxs")) == 3
    assert library_import.main(["--category", "rsoxs", "--source", str(tmp_path / "missing")]) == 1


def test_bytes_hash_is_the_catalog_hash(tmp_path):
    service, _ = make(tmp_path)
    import_folder(service, source(tmp_path, [7]), "rsoxs", apply=True)
    assert service.catalog.rows()[0]["sha256"] == hashlib.sha256(pdf(7)).hexdigest()
