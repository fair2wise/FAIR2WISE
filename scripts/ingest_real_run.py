#!/usr/bin/env python3
"""Run the embedded ingest on real papers with a real model and print the 0.1.7 before/after table.

The definition-of-done run for forge's three papers (or any DOIs): each paper is planned, approved and resumed until
it finishes (``--max-runs``), with a per-run ``--max-model-calls`` limit. Every model reply is recorded (JSONL) so the
run can be replayed in CI (``tests/packaging/test_ingest_replay.py``) and re-scored after a prompt change.

The model is any OpenAI-compatible endpoint (CBORG, forge's vLLM): the API key is read from the environment variable
named by ``--api-key-env`` and never printed. Example::

    python scripts/ingest_real_run.py --base-url https://api.cborg.lbl.gov --model lbl/qwen-3.8-flash-next-medium \\
        --api-key-env CBORG_API_KEY --state-dir /tmp/f2w-real --max-model-calls 300 \\
        10.1038/ncomms3122 10.1088/0034-4885/76/5/056502 10.1002/adma.202203379

PDFs come from the paper store (``--pdf DOI=path`` stores one first) or an open-access download. ``--labels DIR``
scores each paper against ``DIR/<doi with / as _>.json`` (``f2w.term_extractor.quality``).
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
import logging
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

#: Forge's run of PR #20 (lbl/qwen-3.8-flash-next-medium, 4 threads, merge during extraction, limit 300).
BEFORE: dict[str, dict[str, Any]] = {
    "10.1038/ncomms3122": {"result": "completed", "calls": 96, "tokens": 767_000, "terms": 117, "relations": 408,
                           "related_to_share": 0.37, "time": "n/a"},
    "10.1088/0034-4885/76/5/056502": {"result": "paused at 300 calls, no record", "calls": 300, "tokens": None,
                                      "terms": 0, "relations": 0, "related_to_share": None, "time": "n/a"},
    "10.1002/adma.202203379": {"result": "paused at 300, restarted at page 1", "calls": 325, "tokens": None,
                               "terms": 0, "relations": 0, "related_to_share": None, "time": "n/a"},
}


class _FailureLines(logging.Handler):
    """Counts WARNING+ log lines from F2W that mention a failure (A4: none expected after a limit)."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith(("app.", "f2w.")) and re.search(r"fail|error", record.getMessage(), re.I):
            self.lines.append(f"{record.name}: {record.getMessage()[:200]}")


def _model(args: argparse.Namespace) -> Any:  # noqa: ANN401  # Any: a LangChain chat model
    from langchain_openai import ChatOpenAI

    key = os.environ.get(args.api_key_env, "")
    if not key:
        sys.exit(f"set {args.api_key_env} (the API key is read from that variable only)")
    return ChatOpenAI(model=args.model, base_url=args.base_url, api_key=key, temperature=0, timeout=300,
                      max_retries=2)


def _fmt(value: object) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.0%}" if value <= 1 else f"{value:,.0f}"
    if isinstance(value, int):
        return f"{value:,}"
    return str(value)


def run(args: argparse.Namespace) -> dict[str, Any]:
    """Ingest each DOI to completion (or ``--max-runs``) and collect the numbers of the table."""
    from app.modules.embedded_ingest import _dir_name
    from app.modules.embedded_recording import RecordingModel, read_recording
    from app.public import make_client

    state = Path(args.state_dir).expanduser()
    record_path = Path(args.record or state / "recording.jsonl")
    record_path.unlink(missing_ok=True)
    failures = _FailureLines()
    logging.getLogger().addHandler(failures)
    logging.basicConfig(level=logging.WARNING)
    model = RecordingModel(_model(args), record_path)
    results: dict[str, Any] = {"model": args.model, "max_model_calls": args.max_model_calls,
                               "merge_during_extraction": args.merge_during_extraction,
                               "pages_in_parallel": args.pages_in_parallel, "papers": []}
    pdfs = dict(item.split("=", 1) for item in args.pdf)
    with make_client(model, state_dir=state, ingest=True, pages_in_parallel=args.pages_in_parallel,
                     openalex={"OPENALEX_EMAIL": args.openalex_email} if args.openalex_email else None) as client:
        for doi in args.dois:
            if doi in pdfs:
                client.store_paper_pdf(doi, Path(pdfs[doi]).read_bytes())
            plan = client.ingest_paper(doi, max_model_calls=args.max_model_calls,
                                       merge_during_extraction=args.merge_during_extraction)
            row: dict[str, Any] = {"doi": doi, "plan_status": plan.status.value}
            if plan.status.value != "awaiting_review":
                row.update(result=f"not planned: {plan.status.value}", detail=list(plan.warnings), data=plan.data)
                results["papers"].append(row)
                continue
            est = plan.data["estimate"]
            row.update(estimate_calls=est["model_calls"], estimate_range=est["model_calls_range"],
                       estimate_tokens=est["tokens"], runs_needed=est["runs_needed"], pages=est["pages"])
            started = time.monotonic()
            job = client.approve(plan.data["approval_id"]).data["job_id"]
            runs: list[dict[str, Any]] = []
            failures_before = len(failures.lines)
            while True:
                status = client.wait_for_ingest(job).data
                verdict = (status.get("verdicts") or [{}])[-1]
                runs.append({"state": status["state"], "calls": status["used"]["model_calls"],
                             "pages_done": verdict.get("pages_done"), "pause_reason": status.get("pause_reason")})
                if status["state"] != "paused" or len(runs) >= args.max_runs:
                    break
                client.resume_ingest(job)
            used = status["used"]
            row.update(result=status["state"], runs=len(runs), run_log=runs, calls=used["model_calls"],
                       tokens=used["prompt_tokens"] + used["completion_tokens"], time_s=round(time.monotonic() - started),
                       terms=verdict.get("terms"), relations=verdict.get("relations"),
                       related_to_share=verdict.get("related_to_share"),
                       failure_lines=failures.lines[failures_before:])
            row["estimate_error"] = round(row["calls"] / row["estimate_calls"] - 1, 3) if row["estimate_calls"] else None
            if args.labels and verdict.get("status") in ("ingested", "updated"):
                label = Path(args.labels) / f"{doi.replace('/', '_')}.json"
                if label.is_file():
                    from app.modules.term_extractor.quality import score

                    terms_file = state / "ingest" / "papers" / _dir_name(verdict["key"]) / "terms.json"
                    if terms_file.is_file():
                        row["quality"] = score(json.loads(terms_file.read_text())["terms"],
                                               json.loads(label.read_text()))
            results["papers"].append(row)
    # A3: a page prompt (turn 0 of a page) answered twice means a page was redone.
    heads = Counter(r["key"] for r in read_recording(record_path) if r.get("prompt_head", "").startswith("=== EXTRACTION"))
    results["pages_redone"] = sum(1 for n in heads.values() if n > 1)
    results["recording"] = str(record_path)
    return results


def table(results: dict[str, Any]) -> str:
    """The before/after table (markdown)."""
    lines = ["| Paper | | Result | Calls | Tokens | Time | Terms | Relations | related_to |",
             "|---|---|---|---|---|---|---|---|---|"]
    for row in results["papers"]:
        before = BEFORE.get(row["doi"], {})
        lines.append(f"| {row['doi']} | before | {before.get('result', 'n/a')} | {_fmt(before.get('calls'))} | "
                     f"{_fmt(before.get('tokens'))} | {before.get('time', 'n/a')} | {_fmt(before.get('terms'))} | "
                     f"{_fmt(before.get('relations'))} | {_fmt(before.get('related_to_share'))} |")
        result = row.get("result")
        if row.get("runs", 1) > 1:
            result = f"{result} in {row['runs']} runs"
        lines.append(f"| | after | {result} | {_fmt(row.get('calls'))} (est. {_fmt(row.get('estimate_calls'))}) | "
                     f"{_fmt(row.get('tokens'))} | {row.get('time_s', 'n/a')} s | {_fmt(row.get('terms'))} | "
                     f"{_fmt(row.get('relations'))} | {_fmt(row.get('related_to_share'))} |")
    lines.append("")
    lines.append(f"Pages redone across runs: {results['pages_redone']}. Failure log lines after a limit: "
                 f"{sum(len(r.get('failure_lines') or []) for r in results['papers'])}.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("dois", nargs="+")
    parser.add_argument("--model", required=True)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--api-key-env", default="CBORG_API_KEY")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--max-model-calls", type=int, default=300)
    parser.add_argument("--max-runs", type=int, default=10)
    parser.add_argument("--pages-in-parallel", type=int, default=4)
    parser.add_argument("--merge-during-extraction", action="store_true")
    parser.add_argument("--openalex-email", default="")
    parser.add_argument("--pdf", action="append", default=[], metavar="DOI=PATH")
    parser.add_argument("--record", default="")
    parser.add_argument("--labels", default="")
    parser.add_argument("--json", default="", help="also write the full results here")
    args = parser.parse_args(argv)
    results = run(args)
    if args.json:
        Path(args.json).write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(table(results))  # noqa: T201
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
