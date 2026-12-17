"""Paper ingest for an embedding host: extraction into a graph the host owns (forge ingest skill, B1-B12).

What this adds to :func:`f2w.public.make_client` (``ingest=True``):

- **A writable graph under ``state_dir``** (B3). Each ingested paper keeps its own extracted-terms file
  (``state_dir/ingest/papers/<key>/terms.json``); the graph ``state_dir/ingest/graph/f2w_ingested.json`` (graph id
  ``f2w_ingested``) is rebuilt from all of them and replaced atomically, so a reader sees the old graph or the new
  one, never half of it (B10). A bundled graph passed in ``graph_paths`` is read alongside and never written.
- **One record per DOI** (B8). A paper's key is its DOI reduced by :func:`~.literature.legacy.doi_key` (the
  normalisation F2W shares with forge), or ``sha256:<hex>`` for a PDF without one. Re-ingesting a paper replaces
  its terms file, so the graph holds one, updated, record. Every ingestion gets a ``provenance_id``, stamped on the
  paper's publication entries in the graph and kept in ``state_dir/ingest/ledger.json``.
- **Approval before any write** (B7). ``ingest_paper``, ``ingest_folder(dry_run=False)``, ``update_graph`` and
  ``rebuild_graph`` only *plan*: they return ``awaiting_review`` with an ``approval_id`` and the estimate. Nothing
  is extracted or written until the host calls :meth:`IngestService.approve`; :meth:`IngestService.reject` drops
  the plan. The delegate tools (``ingest_propose_*``) are planning tools too, so a delegated turn can propose an
  ingest but never run one.
- **Jobs** (B5). An approved plan runs as a background job: ``job_status``, ``cancel_job`` and ``resume_job``.
  Progress is checkpointed per paper in an :class:`~.literature.journal.IngestJournal`; a resumed job skips the
  papers that finished. One job runs at a time per client; others queue.
- **The cost up front** (B6). A plan carries an estimate of model calls and tokens computed from the PDFs' pages
  and text; a job reports the calls and tokens used so far.
- **Per-paper locks** (B10). Two jobs never extract the same paper at once.
- **The host's model only** (B2). Extraction is F2W's term extractor
  (:class:`~.term_extractor.orchestrator.Orchestrator`) built with the host's chat model: no CBORG or Ollama
  client, no environment read for a provider, no SentenceTransformers download (a hashing encoder ranks merge
  candidates), no Materials Project lookup and no GitHub fetch. Nothing here calls the legacy graph-link server
  functions of ``graph.kg_update`` (B11).
- **Trusted folders** (B9). ``ingest_folder`` reads only below the folders the host passed
  (``make_client(ingest_folders=[...])``), with F2W's local intake rules (no symlinks out, no other roots).

Importing this module has no side effects.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
import hashlib
import json
import logging
from pathlib import Path
import re
import shutil
import threading
import time
from typing import Any
import uuid

from .agent_runtime.skills import Skill
from .contracts.context import RequestContext
from .contracts.errors import ContractError, ErrorCode
from .contracts.tools import CostClass, Effect, ToolResult, ToolSpec, ToolStatus

logger = logging.getLogger(__name__)

#: Bumped when the ingest procedure changes in a way that should re-extract finished papers.
EXTRACTOR_REVISION = "embedded-ingest-1"
GRAPH_ID = "f2w_ingested"
GRAPH_FILE = f"{GRAPH_ID}.json"
SCHEMA_PATH = "storage/schema/matkg_schema.yaml"

#: Estimate: model calls per page with text. The page agent typically takes two turns (tool calls, then its reply),
#: at least one; long tool loops take more and a failed run adds a JSON fallback call. A page with a named code block
#: adds one code-snippet call.
CALLS_PER_PAGE = 2
CALLS_PER_PAGE_MIN = 1
CALLS_PER_PAGE_MAX = 5
CHARS_PER_TOKEN = 4
#: Prompt text around a page besides the schema (instructions, tool descriptions, the code-snippet prompt).
PROMPT_OVERHEAD_CHARS = 3000
#: Expected reply size per call, in tokens.
REPLY_TOKENS = 600
#: Pages with fewer words are skipped by the extractor (no model call).
MIN_PAGE_WORDS = 20

APPROVAL_PENDING, APPROVAL_APPROVED, APPROVAL_REJECTED = "pending", "approved", "rejected"
JOB_QUEUED, JOB_RUNNING, JOB_COMPLETED, JOB_CANCELLED, JOB_FAILED = (
    "queued", "running", "completed", "cancelled", "failed")


def hashing_encoder(texts: Sequence[str], *, dim: int = 512) -> Any:  # noqa: ANN401  # Any: numpy array
    """Character-trigram hashing vectors: the merge index's candidate ranking without an embedding model.

    The merge index only proposes near names for the model to confirm, so lexical similarity is enough; nothing
    is downloaded.
    """
    import numpy as np

    out = np.zeros((len(texts), dim), dtype=np.float32)
    for row, text in enumerate(texts):
        folded = f"  {' '.join(str(text or '').lower().split())}  "
        for i in range(len(folded) - 2):
            digest = hashlib.blake2b(folded[i:i + 3].encode(), digest_size=4).digest()
            out[row, int.from_bytes(digest, "little") % dim] += 1.0
    return out


def paper_key(doi: str, sha256: str) -> str:
    """The record key of a paper: its normalised DOI, else ``sha256:<hex>`` of the PDF."""
    from .literature.legacy import doi_key

    bare = doi_key(doi)
    return bare if bare else f"sha256:{sha256}"


def _dir_name(key: str) -> str:
    """A file-system-safe, collision-free directory/file stem for ``key``."""
    readable = re.sub(r"[^a-z0-9._-]+", "_", key.lower()).strip("._")[:80] or "paper"
    return f"{readable}-{hashlib.sha256(key.encode()).hexdigest()[:10]}"


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _write_json_atomic(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _sha256_file(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


# ---------------------------------------------------------------------------------------------
# Plans, estimates and jobs
# ---------------------------------------------------------------------------------------------


@dataclass
class PlannedPaper:
    """One paper of a plan: where it comes from, what it is and how much reading it takes."""

    key: str
    filename: str
    path: str
    sha256: str
    doi: str = ""
    title: str = ""
    pages: int = 0
    text_pages: int = 0
    code_pages: int = 0
    chars: int = 0
    status: str = "ready"
    detail: str = ""
    already_ingested: bool = False

    def view(self) -> dict[str, Any]:
        """JSON-safe form for the host (the file name, never the local path)."""
        data = asdict(self)
        data.pop("path")
        return data


def estimate(papers: Sequence[PlannedPaper], schema_chars: int) -> dict[str, Any]:
    """Model calls and tokens the plan should take (B6); an estimate, not a bound.

    ``model_calls`` is the expected count, ``model_calls_range`` the plausible low and high ends.
    """
    ready = [p for p in papers if p.status == "ready"]
    text_pages = sum(p.text_pages for p in ready)
    code_pages = sum(p.code_pages for p in ready)
    chars = sum(p.chars for p in ready)
    per_turn = schema_chars + PROMPT_OVERHEAD_CHARS
    prompt_chars = CALLS_PER_PAGE * (text_pages * per_turn + chars) + code_pages * PROMPT_OVERHEAD_CHARS + chars // max(
        text_pages, 1) * code_pages
    prompt_tokens = prompt_chars // CHARS_PER_TOKEN
    calls = CALLS_PER_PAGE * text_pages + code_pages
    return {
        "papers": len(ready),
        "pages": sum(p.pages for p in ready),
        "pages_with_text": text_pages,
        "pages_with_code": code_pages,
        "model_calls": calls,
        "model_calls_range": [CALLS_PER_PAGE_MIN * text_pages + code_pages, CALLS_PER_PAGE_MAX * text_pages + code_pages],
        "prompt_tokens": prompt_tokens,
        "completion_tokens": calls * REPLY_TOKENS,
        "tokens": prompt_tokens + calls * REPLY_TOKENS,
        "method": (f"{CALLS_PER_PAGE} page-agent turns per page with text ({CALLS_PER_PAGE_MIN} to "
                   f"{CALLS_PER_PAGE_MAX}) plus one call per page with a code block; tokens ~ characters / "
                   f"{CHARS_PER_TOKEN}, the schema prompt counted on each agent turn"),
    }


@dataclass
class Plan:
    """A planned write waiting for the host's decision (the approval)."""

    approval_id: str
    kind: str
    papers: list[PlannedPaper]
    estimate: dict[str, Any]
    created_at: str
    state: str = APPROVAL_PENDING
    decided_by: str = ""
    reason: str = ""
    job_id: str | None = None

    def view(self) -> dict[str, Any]:
        """JSON-safe form."""
        return {"approval_id": self.approval_id, "kind": self.kind, "state": self.state,
                "created_at": self.created_at, "estimate": self.estimate, "job_id": self.job_id,
                "reason": self.reason, "papers": [p.view() for p in self.papers]}


class CallCounter:
    """Model calls and token usage of one job (thread-safe)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0

    def add(self, reply: object) -> None:
        """Count one call; read the reply's ``usage_metadata`` when the model reports it."""
        usage = getattr(reply, "usage_metadata", None) or {}
        with self._lock:
            self.calls += 1
            self.prompt_tokens += int(usage.get("input_tokens") or 0)
            self.completion_tokens += int(usage.get("output_tokens") or 0)

    def view(self) -> dict[str, int]:
        """The counts so far."""
        with self._lock:
            return {"model_calls": self.calls, "prompt_tokens": self.prompt_tokens,
                    "completion_tokens": self.completion_tokens}


class CountingModel:
    """The host's chat model with every ``invoke`` counted; ``bind_tools`` keeps counting."""

    def __init__(self, inner: object, counter: CallCounter) -> None:
        self._inner = inner
        self._counter = counter

    def bind_tools(self, tools: object, **kwargs: Any) -> CountingModel:  # noqa: ANN401  # Any: LangChain kwargs
        """Bind tools on the wrapped model and keep counting."""
        return CountingModel(self._inner.bind_tools(tools, **kwargs), self._counter)  # type: ignore[attr-defined]

    def invoke(self, value: object, config: object = None, **kwargs: Any) -> Any:  # noqa: ANN401  # Any: LangChain message
        """Call the wrapped model and count the call."""
        reply = self._inner.invoke(value, config, **kwargs)  # type: ignore[attr-defined]
        self._counter.add(reply)
        return reply

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401  # Any: whatever the wrapped model holds
        return getattr(self._inner, name)


@dataclass
class Job:
    """One run of an approved plan."""

    job_id: str
    plan: Plan
    state: str = JOB_QUEUED
    counter: CallCounter = field(default_factory=CallCounter)
    cancel: threading.Event = field(default_factory=threading.Event)
    verdicts: list[dict[str, Any]] = field(default_factory=list)
    current: str = ""
    error: str = ""
    started_at: str = ""
    finished_at: str = ""
    runs: int = 0
    thread: threading.Thread | None = None

    def view(self) -> dict[str, Any]:
        """Progress for the host (B5/B6)."""
        done = [v for v in self.verdicts if v.get("status") in ("ingested", "updated", "rebuilt")]
        return {"job_id": self.job_id, "approval_id": self.plan.approval_id, "kind": self.plan.kind,
                "state": self.state, "papers_total": len(self.plan.papers), "papers_done": len(done),
                "current": self.current, "used": self.counter.view(), "estimate": self.plan.estimate,
                "verdicts": list(self.verdicts), "error": self.error, "started_at": self.started_at,
                "finished_at": self.finished_at, "runs": self.runs}


# ---------------------------------------------------------------------------------------------
# The service
# ---------------------------------------------------------------------------------------------


class IngestService:
    """Plans, approvals, jobs and the writable graph of one embedded client.

    Args:
        state_dir: The client's ``state_dir``; everything is written under ``state_dir/ingest``.
        chat_model: The host's LangChain chat model (``bind_tools`` needed by the page agent).
        papers: The client's paper services (store, index, acquirer), for ``ingest_paper`` by DOI.
        trusted_folders: Folders ``ingest_folder`` may read (B9); empty refuses every folder.
        fetch: OpenAlex lookup (``OpenAlexClient.fetch``) used to verify a folder PDF's DOI; ``None`` checks the
            file name only (offline).
        on_change: Called after the writable graph was replaced (readers reload).
        model_label: The model name recorded in the ledger.
    """

    def __init__(self, state_dir: Path, chat_model: object, *, papers: object = None,
                 trusted_folders: Sequence[str | Path] = (), fetch: Callable[..., Any] | None = None,
                 on_change: Callable[[], None] | None = None, model_label: str = "host") -> None:
        from .literature.safe_fetch import LocalIntakePolicy

        self.root = Path(state_dir) / "ingest"
        self.graph_path = self.root / "graph" / GRAPH_FILE
        self.chat_model = chat_model
        self.papers = papers
        self.fetch = fetch
        self.on_change = on_change
        self.model_label = model_label
        roots = [Path(p).expanduser() for p in trusted_folders]
        missing = [str(p) for p in roots if not p.is_dir()]
        if missing:
            raise ValueError(f"ingest_folders must be existing directories: {', '.join(missing)}")
        self.policy = LocalIntakePolicy.from_paths(roots) if roots else None
        self._lock = threading.RLock()
        self._graph_lock = threading.Lock()
        self._run_lock = threading.Lock()
        self._paper_locks: dict[str, threading.Lock] = {}
        self._plans: dict[str, Plan] = {}
        self._jobs: dict[str, Job] = {}
        self._journal: Any = None
        self._schema_chars: int | None = None

    # -- reads -----------------------------------------------------------------------------------

    def graph_files(self) -> list[Path]:
        """The writable graph, once something was ingested (else nothing)."""
        return [self.graph_path] if self.graph_path.is_file() else []

    def ledger(self) -> dict[str, Any]:
        """``{paper key: record}``: one record per DOI (or per PDF without one)."""
        path = self.root / "ledger.json"
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            logger.warning("ingest ledger unreadable; treated as empty")
            return {}
        return data if isinstance(data, dict) else {}

    def _paper_lock(self, key: str) -> threading.Lock:
        with self._lock:
            return self._paper_locks.setdefault(key, threading.Lock())

    def _journal_db(self) -> Any:  # noqa: ANN401  # Any: IngestJournal
        with self._lock:
            if self._journal is None:
                from .literature.journal import IngestJournal

                self._journal = IngestJournal(self.root / "journal.sqlite", lease_seconds=3600)
            return self._journal

    def schema_chars(self) -> int:
        """Length of the schema text the page prompt carries (for the estimate; computed once)."""
        if self._schema_chars is None:
            from .term_extractor.schema import SchemaHelper

            self._schema_chars = len(SchemaHelper(schema_path=SCHEMA_PATH).get_schema_context_for_llm())
        return self._schema_chars

    # -- planning --------------------------------------------------------------------------------

    @staticmethod
    def measure(paper: PlannedPaper) -> PlannedPaper:
        """Fill in pages, pages with text and characters (opens the PDF; no model)."""
        from .literature.pdf_reader import open_pdf
        from .term_extractor.passages import page_texts_from_doc
        from .term_extractor.provenance import NAMED_CODE_BLOCK_RE

        try:
            with open_pdf(paper.path) as doc:
                texts = page_texts_from_doc(doc)
        except Exception as exc:  # noqa: BLE001 - an unreadable PDF is a verdict, not a crash
            paper.status, paper.detail = "failed:read", f"cannot read the PDF ({type(exc).__name__})"
            return paper
        paper.pages = len(texts)
        with_text = [t for t in texts if len(t.split()) >= MIN_PAGE_WORDS]
        paper.text_pages = len(with_text)
        paper.code_pages = sum(1 for t in with_text if NAMED_CODE_BLOCK_RE.search(t))
        paper.chars = sum(len(t) for t in with_text)
        if not with_text:
            paper.status, paper.detail = "skipped:no_text", "no page has a text layer (a scan?)"
        return paper

    def _plan(self, kind: str, papers: list[PlannedPaper]) -> Plan:
        plan = Plan(approval_id=f"f2w-approval:{uuid.uuid4().hex}", kind=kind, papers=papers,
                    estimate=estimate(papers, self.schema_chars() if papers else 0), created_at=_now())
        with self._lock:
            self._plans[plan.approval_id] = plan
        return plan

    def _awaiting(self, tool: str, plan: Plan, note: str) -> ToolResult:
        return ToolResult(tool=tool, status=ToolStatus.AWAITING_REVIEW, data=plan.view(),
                          warnings=(f"{note}; nothing is written until approve('{plan.approval_id}')",))

    def _stored_paper(self, ctx: RequestContext, work_id: str, *, acquire: bool) -> PlannedPaper:
        """The PDF of ``work_id`` (a DOI) from the paper store, acquiring an open-access copy when allowed.

        Raises:
            ContractError: ``INVALID_INPUT`` (not a DOI), ``UNAVAILABLE`` (no paper store or no PDF to be had).
        """
        from .literature.legacy import doi_key, doi_only

        doi = doi_key(work_id)
        if not doi:
            raise ContractError(ErrorCode.INVALID_INPUT, "work_id must be a DOI", retryable=False)
        papers: Any = self.papers
        if papers is None:
            raise ContractError(ErrorCode.UNAVAILABLE, "paper ingest needs make_client(state_dir=...)")
        ref = papers.index.find_by_doi(doi)
        if not (ref and papers.store.verify(ctx, ref)):
            ref = None
            if acquire:
                result = papers.acquirer.acquire(ctx, doi)
                if result.ok:
                    ref = result.ref
                else:
                    raise ContractError(
                        ErrorCode.UNAVAILABLE,
                        f"no PDF of {doi_only(work_id)} could be stored ({result.reason or result.status}); "
                        "store one with store_paper_pdf(work_id, pdf) and ingest again", retryable=False)
            else:
                raise ContractError(ErrorCode.NOT_FOUND, f"{doi_only(work_id)} is not in the paper store")
        path = Path(papers.store.local_path(ctx, ref))
        sha = _sha256_file(path)
        return self.measure(PlannedPaper(key=paper_key(doi, sha), filename=f"{_dir_name(doi)}.pdf", path=str(path),
                                         sha256=sha, doi=doi_only(work_id)))

    def plan_paper(self, ctx: RequestContext, work_id: str, *, tool: str = "f2w_ingest_paper") -> ToolResult:
        """Plan ingesting one paper (a DOI): its stored PDF, else an open-access copy. Re-ingesting updates it."""
        paper = self._stored_paper(ctx, work_id, acquire=True)
        if paper.status != "ready":
            raise ContractError(ErrorCode.INVALID_INPUT, f"{paper.doi}: {paper.detail}", retryable=False)
        paper.already_ingested = paper.key in self.ledger()
        return self._awaiting(tool, self._plan("ingest_paper", [paper]),
                              "re-ingest: the paper's record is replaced" if paper.already_ingested else "planned")

    def plan_update(self, ctx: RequestContext, work_ids: Sequence[str], *,
                    tool: str = "f2w_update_graph") -> ToolResult:
        """Plan re-extracting papers that are already in the writable graph (their records are replaced)."""
        if not work_ids:
            raise ContractError(ErrorCode.INVALID_INPUT, "work_ids is empty", retryable=False)
        ledger = self.ledger()
        papers = []
        for work_id in work_ids:
            paper = self._stored_paper(ctx, work_id, acquire=False)
            if paper.key not in ledger:
                raise ContractError(ErrorCode.INVALID_INPUT, f"{paper.doi} was never ingested; use ingest_paper",
                                    retryable=False)
            paper.already_ingested = True
            papers.append(paper)
        return self._awaiting(tool, self._plan("update_graph", papers), "planned update")

    def plan_rebuild(self, tool: str = "f2w_rebuild_graph") -> ToolResult:
        """Plan rebuilding the writable graph from every ingested paper's terms (no model call)."""
        plan = self._plan("rebuild_graph", [])
        plan.estimate = {**estimate([], 0), "papers_in_graph": len(self.ledger())}
        return self._awaiting(tool, plan, "planned rebuild")

    def plan_folder(self, ctx: RequestContext, folder: str | Path, *, dry_run: bool = True, resume: bool = True,
                    limit: int = 0, tool: str = "f2w_ingest_folder") -> ToolResult:
        """A verdict for every PDF in a trusted folder; with ``dry_run=False`` also a plan to approve.

        ``resume`` skips files whose paper was already ingested from the same bytes (a re-run continues where the
        last stopped); ``resume=False`` re-ingests them.
        """
        from .literature.folder_ingest import ingest_folder, list_pdfs
        from .literature.intake import prepare_local_pdf

        if self.policy is None:
            raise ContractError(ErrorCode.DENIED, "no folder is trusted for ingest (make_client(ingest_folders=[...]))",
                                retryable=False)
        try:
            root = self.policy.require_allowed_folder(folder)
        except ValueError as exc:
            raise ContractError(ErrorCode.DENIED, f"folder refused: {exc}", retryable=False) from None
        papers: Any = self.papers
        if papers is None:
            raise ContractError(ErrorCode.UNAVAILABLE, "folder ingest needs make_client(state_dir=...)")
        ledger = self.ledger()

        def intake(path: Path) -> Any:  # noqa: ANN401  # Any: IntakeReport
            return prepare_local_pdf(ctx, path, store=papers.store, index=papers.index, fetch=self.fetch,
                                     verify="openalex" if self.fetch is not None else "filename",
                                     apply=False, force=True, allowed=self.policy.require_allowed)  # type: ignore[union-attr]

        report = None
        for report in ingest_folder(root, policy=self.policy, intake=intake, apply=False, limit=limit):
            pass
        verdicts = list(report.verdicts) if report is not None else []
        files = {p.name: p for p in list_pdfs(root, limit=limit)}
        planned: list[PlannedPaper] = []
        for verdict in verdicts:
            path = files.get(verdict.filename)
            sha = verdict.source_sha256
            paper = PlannedPaper(key=paper_key(verdict.doi, sha), filename=verdict.filename,
                                 path=str(path) if path else "", sha256=sha, doi=verdict.doi, title=verdict.title,
                                 status="ready" if verdict.status == "ready" else verdict.status,
                                 detail=verdict.detail)
            if paper.status == "ready":
                previous = ledger.get(paper.key)
                paper.already_ingested = previous is not None
                if resume and previous and previous.get("sha256") == sha \
                        and previous.get("extractor_revision") == EXTRACTOR_REVISION:
                    paper.status, paper.detail = "skipped:already_ingested", "ingested before from the same file"
                else:
                    self.measure(paper)
            planned.append(paper)
        keys = [p.key for p in planned if p.status == "ready"]
        for duplicate in {k for k in keys if keys.count(k) > 1}:  # two files, one DOI: one record (B8)
            first = True
            for paper in planned:
                if paper.key == duplicate and paper.status == "ready":
                    if not first:
                        paper.status, paper.detail = "skipped:duplicate_doi", "another file in this folder has this DOI"
                    first = False
        counts: dict[str, int] = {}
        for paper in planned:
            counts[paper.status] = counts.get(paper.status, 0) + 1
        stopped = report.stopped_reason if report is not None else ""
        if dry_run or not any(p.status == "ready" for p in planned):
            data = {"folder": root.name, "dry_run": dry_run, "counts": counts, "stopped_reason": stopped,
                    "estimate": estimate(planned, self.schema_chars() if keys else 0),
                    "verdicts": [p.view() for p in planned]}
            status = ToolStatus.OK if planned else ToolStatus.EMPTY
            notes = ("dry run: nothing planned or written",) if dry_run else ("no file is ready to ingest",)
            return ToolResult(tool=tool, status=status, data=data, warnings=notes)
        plan = self._plan("ingest_folder", planned)
        result = self._awaiting(tool, plan, f"planned folder ingest of {plan.estimate['papers']} paper(s)")
        return result.model_copy(update={"data": {**(result.data or {}), "folder": root.name, "counts": counts,
                                                  "stopped_reason": stopped}})

    # -- decisions -------------------------------------------------------------------------------

    def _pending(self, approval_id: str) -> Plan:
        with self._lock:
            plan = self._plans.get(approval_id)
        if plan is None:
            raise ContractError(ErrorCode.NOT_FOUND, f"unknown approval {approval_id!r}", retryable=False)
        if plan.state != APPROVAL_PENDING:
            raise ContractError(ErrorCode.CONFLICT, f"approval {approval_id!r} was already {plan.state}",
                                retryable=False)
        return plan

    def approve(self, approval_id: str, *, approved_by: str = "host", tool: str = "f2w_approve") -> ToolResult:
        """Run the plan: start its job (queued behind a running one) and return the ``job_id``."""
        with self._lock:
            plan = self._pending(approval_id)
            plan.state, plan.decided_by = APPROVAL_APPROVED, approved_by
            job = Job(job_id=f"f2w-ingest-job:{uuid.uuid4().hex}", plan=plan)
            plan.job_id = job.job_id
            self._jobs[job.job_id] = job
        self._start(job)
        return ToolResult(tool=tool, status=ToolStatus.OK, data={"approval_id": approval_id, **job.view()})

    def reject(self, approval_id: str, *, reason: str = "", rejected_by: str = "host",
               tool: str = "f2w_reject") -> ToolResult:
        """Drop the plan; nothing is written."""
        with self._lock:
            plan = self._pending(approval_id)
            plan.state, plan.decided_by, plan.reason = APPROVAL_REJECTED, rejected_by, reason[:500]
        return ToolResult(tool=tool, status=ToolStatus.OK, data=plan.view())

    def approvals(self, *, pending_only: bool = True) -> list[dict[str, Any]]:
        """Plans (pending ones by default)."""
        with self._lock:
            plans = list(self._plans.values())
        return [p.view() for p in plans if not pending_only or p.state == APPROVAL_PENDING]

    # -- jobs ------------------------------------------------------------------------------------

    def _job(self, job_id: str) -> Job:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise ContractError(ErrorCode.NOT_FOUND, f"unknown ingest job {job_id!r}", retryable=False)
        return job

    def job_status(self, job_id: str, *, tool: str = "f2w_ingest_status") -> ToolResult:
        """Progress of a job: state, papers done, model calls and tokens used, the estimate and verdicts."""
        job = self._job(job_id)
        if job.state == JOB_FAILED:
            return ToolResult(tool=tool, status=ToolStatus.ERROR, error_code=ErrorCode.INTERNAL, data=job.view(),
                              warnings=(f"the job failed: {job.error}; resume_ingest retries it",))
        status = ToolStatus.PARTIAL if job.state in (JOB_QUEUED, JOB_RUNNING, JOB_CANCELLED) else ToolStatus.OK
        return ToolResult(tool=tool, status=status, data=job.view())

    def jobs(self) -> list[dict[str, Any]]:
        """Every job of this client, newest last."""
        with self._lock:
            return [j.view() for j in self._jobs.values()]

    def cancel(self, job_id: str, *, tool: str = "f2w_cancel_ingest") -> ToolResult:
        """Stop a job after the page calls in flight; finished papers stay, the current one is discarded."""
        job = self._job(job_id)
        job.cancel.set()
        return ToolResult(tool=tool, status=ToolStatus.OK, data=job.view())

    def resume(self, job_id: str, *, tool: str = "f2w_resume_ingest") -> ToolResult:
        """Run a cancelled or failed job again under its approval; finished papers are not redone (B5)."""
        job = self._job(job_id)
        if job.state not in (JOB_CANCELLED, JOB_FAILED):
            raise ContractError(ErrorCode.CONFLICT, f"job {job_id!r} is {job.state}; only a cancelled or failed "
                                "job resumes", retryable=False)
        job.cancel = threading.Event()
        job.state, job.error = JOB_QUEUED, ""
        self._start(job)
        return ToolResult(tool=tool, status=ToolStatus.OK, data=job.view())

    def wait(self, job_id: str, timeout: float | None = None) -> dict[str, Any]:
        """Block until the job's current run ends (tests and scripts); returns its view."""
        job = self._job(job_id)
        thread = job.thread
        if thread is not None:
            thread.join(timeout)
        return job.view()

    def _start(self, job: Job) -> None:
        thread = threading.Thread(target=self._run, args=(job,), name=f"f2w-ingest-{job.job_id[-8:]}", daemon=True)
        job.thread = thread
        thread.start()

    def _run(self, job: Job) -> None:
        with self._run_lock:  # one job at a time per client; the next waits here, queued
            if job.cancel.is_set():
                job.state, job.finished_at = JOB_CANCELLED, _now()
                return
            job.state, job.started_at, job.runs = JOB_RUNNING, job.started_at or _now(), job.runs + 1
            journal = self._journal_db()
            owner = f"{job.job_id}:{uuid.uuid4().hex[:8]}"
            config = {"approval_id": job.plan.approval_id, "revision": EXTRACTOR_REVISION,
                      "papers": [[p.key, p.sha256] for p in job.plan.papers]}
            key = journal.acquire(config, owner)
            if key is None:
                job.state, job.error, job.finished_at = JOB_FAILED, "another ingest holds the journal", _now()
                return
            try:
                if job.plan.kind == "rebuild_graph":
                    self.write_graph()
                    job.verdicts = [{"status": "rebuilt", "papers_in_graph": len(self.ledger())}]
                else:
                    self._run_papers(job, journal, key)
                job.state = JOB_CANCELLED if job.cancel.is_set() else JOB_COMPLETED
                journal.finish(key, owner, "stopped" if job.cancel.is_set() else "completed")
            except Exception as exc:  # noqa: BLE001 - a job failure is a state the host reads, not a crash
                logger.warning("ingest job failed: %s", type(exc).__name__, exc_info=True)
                job.state, job.error = JOB_FAILED, f"{type(exc).__name__}: {str(exc)[:300]}"
                journal.finish(key, owner, "failed")
            finally:
                job.current, job.finished_at = "", _now()

    def _run_papers(self, job: Job, journal: Any, key: str) -> None:  # noqa: ANN401  # Any: IngestJournal
        job.verdicts = []  # rebuilt from the journal: a resumed run reports the papers it skipped as ``resumed``
        for paper in job.plan.papers:
            if paper.status != "ready":
                continue
            previous = journal.checkpoint(key, paper.sha256, "complete")
            if previous:  # finished in an earlier run of this job (B5)
                job.verdicts.append({**previous, "resumed": True})
                continue
            if job.cancel.is_set():
                return
            job.current = paper.filename
            verdict = self.ingest_one(job, paper)
            ok = verdict["status"] in ("ingested", "updated")
            journal.save(key, paper.sha256, "complete", verdict if ok else None, "" if ok else verdict["detail"])
            if verdict["status"] != "cancelled":
                job.verdicts.append(verdict)

    # -- extraction and the graph ----------------------------------------------------------------

    def orchestrator(self, model: object, terms_path: Path, *, cancel: Callable[[], bool],
                     known: Callable[[str], dict[str, Any] | None]) -> Any:  # noqa: ANN401  # Any: Orchestrator
        """F2W's term extractor over the host's model, offline services and no GitHub fetch (B2)."""
        from .agents.chem_checker import ChemicalFormulaValidator
        from .embedded import model_name
        from .term_extractor.orchestrator import Orchestrator
        from .term_extractor.services import Services

        services = Services(formula_checker=ChemicalFormulaValidator(read_environment=False), chebi_lookup=None)
        orch = Orchestrator(model=model_name(self.chat_model), output_file=str(terms_path), backend="host",
                            schema_path=SCHEMA_PATH, chebi_obo_path=None, max_workers=4, merge_top_k=12,
                            merge_embed_model="hashing-trigram", chat_model=model, merge_encoder=hashing_encoder,
                            services=services, github_sources=False)
        orch.cancel_check = cancel
        orch.known_publications = known
        return orch

    def ingest_one(self, job: Job, paper: PlannedPaper) -> dict[str, Any]:
        """Extract one paper into its own terms file, replace its record, rebuild the graph (under its lock)."""
        started = time.monotonic()
        calls_before = job.counter.view()["model_calls"]
        base = {"key": paper.key, "doi": paper.doi, "filename": paper.filename, "sha256": paper.sha256}
        source = Path(paper.path)
        if not source.is_file() or _sha256_file(source) != paper.sha256:
            return {**base, "status": "failed:changed", "detail": "the file changed or vanished after planning"}
        stem = _dir_name(paper.key)
        final = self.root / "papers" / stem
        with self._paper_lock(paper.key):
            work = self.root / "papers" / f".{stem}.{uuid.uuid4().hex[:8]}.tmp"
            work.mkdir(parents=True)
            try:
                pdf = work / f"{stem}.pdf"
                shutil.copyfile(source, pdf)
                pub = {"doi": paper.doi or None, "paper_title": paper.title or None}
                orch = self.orchestrator(CountingModel(self.chat_model, job.counter), work / "terms.json",
                                         cancel=job.cancel.is_set,
                                         known=lambda name: pub if name == pdf.name else None)
                pages_with_terms = orch.process_pdf(str(pdf))
                if job.cancel.is_set():
                    return {**base, "status": "cancelled", "detail": "cancelled mid-paper; it is redone on resume"}
                if orch.refusal is not None:
                    return {**base, "status": "failed:model", "detail": "the model refused the requests"}
                orch.store.save()
                pdf.unlink()
                terms = len(orch.store)
                updated = final.exists()
                ingested_at = _now()
                provenance_id = "f2w-prov:" + hashlib.sha256(
                    f"{paper.key}|{paper.sha256}|{EXTRACTOR_REVISION}|{job.job_id}|{ingested_at}".encode()
                ).hexdigest()[:32]
                record = {"key": paper.key, "doi": paper.doi, "title": paper.title, "source_paper": pdf.name,
                          "sha256": paper.sha256, "provenance_id": provenance_id, "ingested_at": ingested_at,
                          "job_id": job.job_id, "approval_id": job.plan.approval_id, "model": self.model_label,
                          "extractor_revision": EXTRACTOR_REVISION, "terms": terms, "pages": paper.pages}
                (work / "record.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
                self._swap(work, final)
                self._record(paper.key, record)
            finally:
                if work.exists():
                    shutil.rmtree(work, ignore_errors=True)
            self.write_graph()
        return {**base, "status": "updated" if updated else "ingested", "terms": terms, "pages": paper.pages,
                "pages_with_terms": pages_with_terms, "provenance_id": provenance_id,
                "model_calls": job.counter.view()["model_calls"] - calls_before,
                "duration_s": round(time.monotonic() - started, 3), "detail": f"{terms} terms"}

    @staticmethod
    def _swap(work: Path, final: Path) -> None:
        """Put ``work`` in place of ``final`` (the paper's previous record, if any, is removed)."""
        old = final.with_name(f".{final.name}.{uuid.uuid4().hex[:8]}.old")
        if final.exists():
            final.replace(old)
        work.replace(final)
        if old.exists():
            shutil.rmtree(old, ignore_errors=True)

    def _record(self, key: str, record: Mapping[str, Any]) -> None:
        with self._graph_lock:
            ledger = self.ledger()
            ledger[key] = dict(record)
            _write_json_atomic(self.root / "ledger.json", ledger)

    def write_graph(self) -> dict[str, Any]:
        """Rebuild ``f2w_ingested.json`` from every paper's terms file and replace it atomically."""
        from .json2kg import convert_terms_to_graph

        with self._graph_lock:
            ledger = self.ledger()
            papers_dir = self.root / "papers"
            scratch = self.graph_path.with_name(f".{GRAPH_FILE}.{uuid.uuid4().hex[:8]}.tmp")
            scratch.parent.mkdir(parents=True, exist_ok=True)
            graph: dict[str, Any] = {"things": [], "associations": []}
            try:
                for record in sorted(ledger.values(), key=lambda r: str(r.get("key"))):
                    terms = papers_dir / _dir_name(str(record.get("key"))) / "terms.json"
                    if terms.is_file():
                        graph = convert_terms_to_graph(terms, scratch, merge_existing=True)
                by_source = {str(r.get("source_paper")): r for r in ledger.values()}
                for node in graph.get("things", []):
                    for pub in node.get("publications") or []:
                        rec = by_source.get(str(pub.get("source_paper", "")))
                        if rec is not None:
                            pub["provenance_id"] = rec.get("provenance_id")
                            pub.setdefault("doi", rec.get("doi") or None)
                graph["f2w_ingest"] = {
                    "graph_id": GRAPH_ID, "written_at": _now(), "extractor_revision": EXTRACTOR_REVISION,
                    "papers": [{k: r.get(k) for k in ("key", "doi", "title", "source_paper", "provenance_id",
                                                      "ingested_at", "terms")} for r in ledger.values()],
                }
                _write_json_atomic(scratch, graph)
                scratch.replace(self.graph_path)
            finally:
                if scratch.exists():
                    scratch.unlink()
        if self.on_change is not None:
            self.on_change()
        return {"graph_id": GRAPH_ID, "nodes": len(graph.get("things", [])),
                "edges": len(graph.get("associations", []))}

    def close(self) -> None:
        """Stop running jobs (after their in-flight calls) and close the journal."""
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            job.cancel.set()
        for job in jobs:
            if job.thread is not None:
                job.thread.join(timeout=30)
        with self._lock:
            if self._journal is not None:
                self._journal.close()
                self._journal = None


# ---------------------------------------------------------------------------------------------
# Delegate tools: planning only (the approval stays with the host)
# ---------------------------------------------------------------------------------------------

_WHEN_NOT = ("Never to answer a question (read tools answer); never to approve a plan: only the person, through the "
             "host, approves.")
_PLAN_OUT = {"type": "object", "properties": {"approval_id": {"type": "string"}, "estimate": {"type": "object"},
                                               "papers": {"type": "array"}}}


def _spec(name: str, description: str, when: str, schema: dict[str, Any], *, effects: frozenset[Effect]) -> ToolSpec:
    return ToolSpec(name=name, version="1.0.0", domain="extraction", description=description, when_to_use=when,
                    when_not_to_use=_WHEN_NOT, input_schema=schema, output_schema=_PLAN_OUT, effects=effects,
                    cost_class=CostClass.CHEAP, required_capabilities=frozenset({"chat.ask"}), idempotent=False)


INGEST_PROPOSE_PAPER = _spec(
    "ingest_propose_paper",
    "Propose adding one paper (a DOI) to the person's own knowledge graph: finds its PDF (stored, or an open-access "
    "copy), estimates the model calls and returns an approval request. Nothing is extracted or written by this tool.",
    "The person asks to add, ingest or extract a paper into their graph. Relay the estimate and the approval_id and "
    "say the ingest starts once they approve it.",
    {"type": "object", "properties": {"work_id": {"type": "string", "minLength": 3, "maxLength": 300}},
     "required": ["work_id"], "additionalProperties": False},
    effects=frozenset({Effect.NETWORK, Effect.READ_PRIVATE_SOURCE}),
)
INGEST_PROPOSE_FOLDER = _spec(
    "ingest_propose_folder",
    "Propose ingesting every PDF of a trusted folder: a verdict per file (ready, already ingested, unreadable, no "
    "DOI ...), an estimate of model calls and tokens, and an approval request. Nothing is written by this tool.",
    "The person asks to ingest a folder of papers. Relay the counts, the estimate and the approval_id.",
    {"type": "object", "properties": {"folder": {"type": "string", "minLength": 1, "maxLength": 1000},
                                      "resume": {"type": "boolean"}},
     "required": ["folder"], "additionalProperties": False},
    effects=frozenset({Effect.NETWORK, Effect.READ_PRIVATE_SOURCE}),
)
INGEST_JOB_STATUS = _spec(
    "ingest_job_status",
    "Progress of an approved ingest job: state, papers done, model calls and tokens used, and each paper's verdict.",
    "The person asks how an ingest is going.",
    {"type": "object", "properties": {"job_id": {"type": "string", "minLength": 3, "maxLength": 200}},
     "required": ["job_id"], "additionalProperties": False},
    effects=frozenset(),
)
INGEST_SPECS = (INGEST_PROPOSE_PAPER, INGEST_PROPOSE_FOLDER, INGEST_JOB_STATUS)


INGEST_SKILL = Skill(
    name="ingest_papers",
    description="Add papers to the person's own knowledge graph: propose, estimate, then wait for their approval.",
    when_to_use=("The person asks to add, ingest or extract papers (a DOI or a trusted folder). These tools only "
                 "propose; an ingest runs after the person approves it in the host."),
    tools=tuple(s.name for s in INGEST_SPECS),
    required_capabilities=frozenset({"chat.ask"}),
)


class IngestTools:
    """The delegate's ingest tools over one :class:`IngestService` (planning and status only)."""

    def __init__(self, service: IngestService) -> None:
        self.service = service

    skill = INGEST_SKILL

    def registrations(self) -> list[tuple[ToolSpec, Callable[[Any], ToolResult]]]:
        """``(spec, fn)`` pairs for ``build_registry(extra=...)``."""
        def guarded(name: str, fn: Callable[[Any], ToolResult]) -> Callable[[Any], ToolResult]:
            def run(inv: Any) -> ToolResult:  # noqa: ANN401  # Any: ToolInvocation
                try:
                    return fn(inv)
                except ContractError as exc:
                    from .embedded import failure

                    return failure(name, exc.code, str(exc), retryable=exc.retryable)
            return run

        svc = self.service
        return [
            (INGEST_PROPOSE_PAPER, guarded(INGEST_PROPOSE_PAPER.name, lambda inv: svc.plan_paper(
                inv.ctx, str(inv.args["work_id"]), tool=INGEST_PROPOSE_PAPER.name))),
            (INGEST_PROPOSE_FOLDER, guarded(INGEST_PROPOSE_FOLDER.name, lambda inv: svc.plan_folder(
                inv.ctx, str(inv.args["folder"]), dry_run=False, resume=bool(inv.args.get("resume", True)),
                tool=INGEST_PROPOSE_FOLDER.name))),
            (INGEST_JOB_STATUS, guarded(INGEST_JOB_STATUS.name, lambda inv: svc.job_status(
                str(inv.args["job_id"]), tool=INGEST_JOB_STATUS.name))),
        ]


__all__ = (
    "EXTRACTOR_REVISION", "GRAPH_FILE", "GRAPH_ID", "INGEST_SKILL", "INGEST_SPECS", "CallCounter", "CountingModel", "IngestService",
    "IngestTools", "Job", "Plan", "PlannedPaper", "estimate", "hashing_encoder", "paper_key",
)
