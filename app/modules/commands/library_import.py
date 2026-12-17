#!/usr/bin/env python3
r"""Import an existing folder of PDFs into one library category (``f2w-library-import``).

  f2w-library-import --category NAME --source DIR [--library-dir DIR] [--workers N] [--limit N]           (dry run)
  f2w-library-import --apply --category NAME --source DIR [--library-dir DIR] [--workers N] [--limit N]
  f2w-library-import --probe-pending [--workers N]                     (read titles/DOIs of raw-copied papers)

Each PDF under ``--source`` gets what an upload gets: sha256 dedupe across the whole library, a copy in
``<category>/<year>/``, a catalog row with the locally read title, DOI and page count, and a row in
``<category>/manifest.json`` (``source: "import"``). The source folder is only read. Safe to re-run: imported files
are duplicates the second time, and a paper whose manifest row is missing gets it back. ``--limit`` imports at most
N new papers (rerun for the rest). The default is a dry run: files are hashed for the dedupe count, nothing is written.

``--library-dir`` defaults to ``F2W_LIBRARY_DIR`` and the catalog lives under ``F2W_WORKDIR`` (both from the image
profile when the process, as under ``kubectl exec``, was not given them), so the running app sees the import at its
next listing. No network. Prints a JSON report of counts and source-relative paths; titles are never printed.
Follow with ``f2w-library-backfill --apply --repair --category NAME`` for authors, abstracts and venues.
Exit status: 0 done, 1 refused (bad arguments or an unusable library).
"""
from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import json
import os
from pathlib import Path
import sys

from ..cli_output import output
from ..library.service import LIBRARY_DIR_ENV
from .profile_env import apply_profile_environment

EXIT_OK, EXIT_REFUSED = 0, 1


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse the command line."""
    parser = argparse.ArgumentParser(prog="f2w-library-import",
                                     description="Import a folder of PDFs into one library category")
    parser.add_argument("--category", default=None, help="the category folder to import into (created when new)")
    parser.add_argument("--source", type=Path, default=None, help="the folder of PDFs to import (read only)")
    parser.add_argument("--library-dir", type=Path, default=None,
                        help=f"the library directory (default: ${LIBRARY_DIR_ENV})")
    parser.add_argument("--workdir", type=Path, default=None,
                        help="the app's working directory holding library/catalog.sqlite (default: $F2W_WORKDIR)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="count what --apply would import; writes nothing (default)")
    mode.add_argument("--apply", action="store_true", help="copy, catalogue and record the papers")
    mode.add_argument("--probe-pending", action="store_true",
                      help="read the local title/DOI of every catalogued paper still pending (e.g. raw copies)")
    parser.add_argument("--workers", type=int, default=4, help="files hashed and probed in parallel (default 4)")
    parser.add_argument("--limit", type=int, default=None, help="at most N new papers (resumable: rerun)")
    parser.add_argument("--quiet", action="store_true", help="no progress lines on stderr")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")
    if args.workers < 1:
        parser.error("--workers must be at least 1")
    if not args.probe_pending and (not args.category or args.source is None):
        parser.error("--category and --source are required (except with --probe-pending)")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point: run the import and print the report; exit status 0 or 1."""
    apply_profile_environment()
    args = parse_args(argv)
    from ..library.bulk_import import import_folder, probe_pending
    from ..library.service import LibraryService
    from ..workdir import resolve_workdir

    env = dict(os.environ)
    if args.library_dir is not None:
        env[LIBRARY_DIR_ENV] = str(args.library_dir)
    raw = env.get(LIBRARY_DIR_ENV, "").strip()
    if not raw or not Path(raw).is_absolute() or not Path(raw).is_dir():
        output.info(f"ERROR: the library directory must be an existing absolute path (--library-dir or {LIBRARY_DIR_ENV})")
        return EXIT_REFUSED
    workdir = args.workdir or resolve_workdir(env)
    service = LibraryService.from_startup(env, workdir, None)  # no jobs run here

    def progress(state: dict[str, object]) -> None:
        if not args.quiet:
            sys.stderr.write(json.dumps(state, sort_keys=True) + "\n")

    try:
        if args.probe_pending:
            service.refresh(max_probe=0)
            result: Mapping[str, object] = probe_pending(service, workers=args.workers, limit=args.limit,
                                                      progress=progress)
        else:
            try:
                report = import_folder(service, args.source, args.category, apply=args.apply, workers=args.workers,
                                       limit=args.limit, progress=progress)
            except ValueError as exc:
                output.info(f"ERROR: {exc}")
                return EXIT_REFUSED
            result = report.to_dict()
    finally:
        service.catalog.close()
    output.info(json.dumps(result, indent=2, sort_keys=True))
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
