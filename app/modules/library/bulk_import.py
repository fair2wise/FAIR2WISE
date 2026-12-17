"""Bulk import of an existing folder of PDFs into one library category (``f2w-library-import``).

What the upload API does for one file, for every PDF under a source folder:

* **sha256 dedupe across the library**: bytes the library already holds (anywhere, any category) are not copied again;
  two copies inside the source are imported once.
* **A year folder**: the paper lands in ``<category>/<year>/<name>`` (``unknown`` when no year can be read locally),
  the year guessed as for an upload (file name, first pages, PDF Info).
* **A manifest row** in ``<category>/manifest.json``, the shape an upload writes (``source: "import"``).
* **The catalog row** with the probe's local title, DOI and page count (``metadata_status`` settled, not ``pending``).

Safe to re-run: a file already imported is a duplicate and writes nothing, except that a paper of this category
whose manifest row is missing (an earlier run stopped between the copy and the manifest write) gets its row back
(``manifest_restored``). Manifest rows are written in batches (one locked rewrite per batch, never one per file), and
the batch in hand is written also when the run is interrupted.

Files are never moved or changed in the source folder; copies are written atomically and never replace an existing
file. Nothing here touches the network. The report holds counts and source-relative paths, never titles.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
import hashlib
import logging
import os
from pathlib import Path
import time
from typing import TYPE_CHECKING, Any

from .arrange import category_problem, guess_year, year_folder
from .catalog import sha256_file
from .manifest import manifest_shas, record_uploads

if TYPE_CHECKING:
    from .probe import ProbeResult
    from .service import LibraryService

logger = logging.getLogger(__name__)

#: Files whose sha256 and probe run in parallel before the copies of that chunk are written.
CHUNK = 64
#: Manifest rows written per locked manifest rewrite.
DEFAULT_FLUSH_EVERY = 200
#: Outcomes of one source file.
OUTCOMES = ("imported", "would_import", "duplicate_in_library", "duplicate_in_source", "manifest_restored",
            "not_pdf", "too_small", "too_large", "unreadable", "bad_name")
MIN_PDF_BYTES = 1000


@dataclass
class ImportReport:
    """What one run did (counts, per-year counts and the files that were not imported, by source-relative path)."""

    category: str
    applied: bool
    counts: Counter[str] = field(default_factory=Counter)
    years: Counter[str] = field(default_factory=Counter)
    skipped: list[dict[str, str]] = field(default_factory=list)
    manifest: dict[str, int] = field(default_factory=lambda: {"added": 0, "already_listed": 0})
    seconds: float = 0.0
    stopped: str = ""

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe form."""
        return {"category": self.category, "mode": "apply" if self.applied else "dry-run",
                "counts": {k: self.counts.get(k, 0) for k in OUTCOMES}, "years": dict(sorted(self.years.items())),
                "manifest": dict(self.manifest), "seconds": round(self.seconds, 1), "stopped": self.stopped or None,
                "skipped": self.skipped}


def source_pdfs(source: Path) -> Iterator[Path]:
    """Every ``*.pdf`` under ``source`` (any case), sorted, hidden entries and links skipped, links never followed."""
    for current, dirnames, filenames in os.walk(source, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and not Path(current, d).is_symlink())
        for name in sorted(filenames):
            path = Path(current, name)
            if not name.startswith(".") and name.lower().endswith(".pdf") and not path.is_symlink():
                yield path


def _check(path: Path, max_bytes: int) -> str:
    """``""`` for a plausible PDF, else the outcome that rules it out."""
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            head = handle.read(1024)
    except OSError:
        return "unreadable"
    if size > max_bytes:
        return "too_large"
    if size <= MIN_PDF_BYTES:
        return "too_small"
    return "" if b"%PDF-" in head else "not_pdf"


def import_folder(service: LibraryService, source: Path, category: str, *, apply: bool = False, workers: int = 4,
                  limit: int | None = None, flush_every: int = DEFAULT_FLUSH_EVERY,
                  progress: Callable[[dict[str, Any]], None] | None = None) -> ImportReport:
    """Import every PDF under ``source`` into ``category`` of the service's library (see the module docstring).

    Args:
        service: The library (its catalog is the one the app uses).
        source: The folder to import from (absolute; outside the library folder).
        category: The category (created when new).
        apply: Copy and record. ``False`` is a dry run: files are hashed (for the dedupe count), nothing is written.
        workers: Files hashed and probed in parallel.
        limit: Import at most this many new papers (a rerun continues with the rest).
        flush_every: Manifest rows per manifest write.
        progress: Called after every chunk with the running counts.

    Raises:
        ValueError: A bad category, a source that is not a directory, or a source inside the library folder.
    """
    problem = category_problem(category)
    if problem is not None:
        raise ValueError(problem)
    category = category.strip()
    root = service._require_root()  # noqa: SLF001 - one trusted package
    source = Path(source).expanduser()
    if not source.is_absolute() or not source.is_dir():
        raise ValueError("the source must be an existing absolute directory")
    real_source, real_root = source.resolve(), root.resolve()
    if real_source == real_root or real_root in real_source.parents:
        raise ValueError("the source is inside the library folder; move it out first (files already in the library "
                         "are catalogued by a refresh)")
    report = ImportReport(category=category, applied=apply)
    started = time.monotonic()
    service.refresh(max_probe=0)  # every file already in the library is hashed once, here
    known = {row["sha256"]: row["relpath"] for row in service.catalog.rows()}
    existing = next((c.name for c in root.iterdir()
                     if c.name.lower() == category.lower() and c.is_dir() and not c.is_symlink()), None)
    category = existing or category  # an existing category's stored spelling
    if apply and existing is None:
        (root / category).mkdir()
    listed = manifest_shas(root, category) if apply else set()
    if listed is None:
        raise ValueError(f"{category}/manifest.json is not readable JSON with a papers list; fix it first")
    seen_here: set[str] = set()
    pending_rows: list[dict[str, Any]] = []
    now = datetime.now(UTC).isoformat()
    new_count = 0

    def flush() -> None:
        if pending_rows:
            done = record_uploads(root, category, list(pending_rows), now=now)
            report.manifest["added"] += done["added"]
            report.manifest["already_listed"] += done["already_listed"]
            listed.update(r["sha256"] for r in pending_rows)
            pending_rows.clear()

    def skip(path: Path, outcome: str) -> None:
        report.counts[outcome] += 1
        report.skipped.append({"file": path.relative_to(source).as_posix(), "outcome": outcome})

    def hashed(path: Path) -> tuple[Path, str, str]:
        problem = _check(path, service.max_upload_bytes)
        if problem:
            return path, problem, ""
        try:
            return path, "", sha256_file(path)
        except OSError:
            return path, "unreadable", ""

    def probed(path: Path) -> ProbeResult:
        return service._probe(path)  # noqa: SLF001 - the isolated child-process probe

    files = list(source_pdfs(source))
    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
        try:
            for start in range(0, len(files), CHUNK):
                if limit is not None and new_count >= limit:
                    report.stopped = "limit"
                    break
                fresh: list[tuple[Path, str]] = []
                for path, problem, sha in pool.map(hashed, files[start:start + CHUNK]):
                    if problem:
                        skip(path, problem)
                    elif sha in seen_here:
                        skip(path, "duplicate_in_source")
                    elif sha in known:
                        seen_here.add(sha)
                        rel = known[sha]
                        if apply and rel.split("/", 1)[0] == category and sha not in listed:
                            row = service.catalog.paper(rel) or {}
                            pending_rows.append(_manifest_row(rel, sha, row.get("doi"), row.get("title"), None))
                            report.counts["manifest_restored"] += 1
                        else:
                            report.counts["duplicate_in_library"] += 1
                    elif limit is not None and new_count + len(fresh) >= limit:
                        report.stopped = "limit"
                    else:
                        seen_here.add(sha)
                        fresh.append((path, sha))
                if not apply:
                    report.counts["would_import"] += len(fresh)
                    new_count += len(fresh)
                else:
                    results = list(pool.map(probed, [p for p, _ in fresh]))
                    for (path, sha), result in zip(fresh, results, strict=True):
                        outcome = _copy_one(service, root, category, path, sha, result, known, pending_rows,
                                            report)
                        if outcome != "imported":
                            skip(path, outcome)
                        else:
                            report.counts["imported"] += 1
                            new_count += 1
                    if len(pending_rows) >= flush_every:
                        flush()
                if progress is not None:
                    progress({"files": min(start + CHUNK, len(files)), "of": len(files), **dict(report.counts)})
        finally:
            if apply:
                flush()  # also when interrupted: the rows of the files copied so far
    if apply:
        service.refresh(max_probe=0)
    report.seconds = time.monotonic() - started
    return report


def _manifest_row(relpath: str, sha: str, doi: str | None, title: str | None, year: int | None) -> dict[str, Any]:
    return {"relpath": relpath, "sha256": sha, "doi": doi, "title": title, "year": year, "source": "import"}


def _copy_one(service: LibraryService, root: Path, category: str, path: Path, sha: str, result: ProbeResult,
              known: dict[str, str], pending_rows: list[dict[str, Any]], report: ImportReport) -> str:
    """Copy one new paper into its year folder, catalogue it and queue its manifest row; returns the outcome."""
    from fastapi import HTTPException

    from .service import clean_upload_name

    try:
        name = clean_upload_name(path.name)
        data = path.read_bytes()
    except HTTPException:
        return "bad_name"
    except OSError:
        return "unreadable"
    if hashlib.sha256(data).hexdigest() != sha:  # the file changed after it was hashed: next run
        return "unreadable"
    year = guess_year(name, result.page_text, result.meta_text)
    with service._upload_lock:  # noqa: SLF001 - the same lock an upload holds
        directory = service._ensure_folder(root, category, year_folder(year))  # noqa: SLF001
        stem, suffix = name[:-4], name[-4:]
        target = None
        for attempt in range(100):
            candidate = f"{stem}{'' if attempt == 0 else f' ({attempt})'}{suffix}"
            if os.path.lexists(directory / candidate):
                continue
            if service._write_new(directory, directory / candidate, data):  # noqa: SLF001
                target = directory / candidate
                break
        if target is None:
            return "bad_name"
        stat = target.stat()
        relpath = target.relative_to(root).as_posix()
        service._record(target, relpath, sha, stat.st_size, round(stat.st_mtime, 3), probe=True,  # noqa: SLF001
                        result=result)
    row = service.catalog.paper(relpath) or {}
    known[sha] = relpath
    report.years[year_folder(year)] += 1
    pending_rows.append(_manifest_row(relpath, sha, row.get("doi"), row.get("title"), year))
    return "imported"


def probe_pending(service: LibraryService, *, workers: int = 4, limit: int | None = None,
                  progress: Callable[[dict[str, Any]], None] | None = None) -> dict[str, int]:
    """Read the local title, DOI and page count of every catalogued paper still ``pending`` (raw copies), in parallel.

    A listing probes only 20 papers per refresh; this settles them all at once. Returns ``{"probed", "pending_left"}``.
    """
    root = service._require_root()  # noqa: SLF001
    policy = service.roots.policy("library")
    todo = [r for r in service.catalog.rows() if r["meta_status"] == "pending"][: limit or None]

    def one(row: dict[str, Any]) -> tuple[dict[str, Any], Path | None, ProbeResult | None]:
        try:
            path = policy.require_allowed(root / row["relpath"])
        except ValueError:
            return row, None, None
        return row, path, service._probe(path)  # noqa: SLF001

    done = 0
    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
        for row, path, result in pool.map(one, todo):
            if path is not None and result is not None:
                service._record(path, row["relpath"], row["sha256"], row["size"], row["mtime"], probe=True,  # noqa: SLF001
                                result=result)
                done += 1
                if progress is not None and done % 100 == 0:
                    progress({"probed": done, "of": len(todo)})
    return {"probed": done, "pending_left": service.catalog.pending_count()}


__all__ = ("DEFAULT_FLUSH_EVERY", "ImportReport", "OUTCOMES", "import_folder", "probe_pending", "source_pdfs")
