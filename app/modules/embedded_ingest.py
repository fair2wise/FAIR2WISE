"""Paper ingest for an embedding host: extraction into a graph the host owns (forge ingest skill, B1-B12).

What this adds to :func:`f2w.public.make_client` (``ingest=True``):

- **A writable graph under ``state_dir``** (B3). Each ingested paper keeps its own extracted-terms file
  (``state_dir/ingest/papers/<key>/terms.json``); the graph ``state_dir/ingest/graph/f2w_ingested.json`` (graph id
  ``f2w_ingested``) is built from all of them in one pass and replaced atomically, so a reader sees the old graph or
  the new one, never half of it (B10). A bundled graph passed in ``graph_paths`` is read alongside and never written.
- **One record per DOI** (B8). A paper's key is its DOI reduced by :func:`~.literature.legacy.doi_key` (the
  normalisation F2W shares with forge), or ``sha256:<hex>`` for a PDF without one. Re-ingesting a paper replaces
  its terms file, so the graph holds one, updated, record; :meth:`IngestService.plan_remove` takes it out again.
  Every ingestion gets a ``provenance_id``, stamped on the paper's publication entries in the graph and kept in
  ``state_dir/ingest/ledger.json``.
- **Approval before any write** (B7). Every ``plan_*`` call only *plans*: it returns ``awaiting_review`` with an
  ``approval_id`` and the estimate. Nothing is extracted, merged, removed or written until the host calls
  :meth:`IngestService.approve`; :meth:`IngestService.reject` drops the plan. The delegate tools
  (``ingest_propose_*``) are planning tools too, so a delegated turn can propose an ingest but never run one.
- **Jobs that survive a restart** (B5). Plans and jobs live in ``state_dir/ingest/state.json``. An approved plan
  runs as a background job; progress is checkpointed per paper in an :class:`~.literature.journal.IngestJournal`.
  A job that was running when its process ended is listed as ``interrupted``; ``resume`` continues it under its
  approval and skips the papers that finished. One job runs at a time per ``state_dir``; others queue.
- **A budget** (B6). A plan carries an estimate of model calls and tokens computed from the PDFs, and an optional
  ``max_model_calls`` the job never exceeds. When the limit is reached, or the host's model reports that its
  spending cap is spent (:class:`BudgetExhausted`, HTTP 402, or a 429 about a quota), the job *pauses*: the paper
  in progress is discarded, not failed, and ``resume`` continues it.
- **The host's model only** (B2). Extraction is F2W's term extractor
  (:class:`~.term_extractor.orchestrator.Orchestrator`) built with the host's chat model: no CBORG or Ollama
  client, no environment read or change (no ``OMP_NUM_THREADS``, no ``F2W_MERGE_*``), no SentenceTransformers
  download (a hashing encoder ranks merge candidates), no FAISS, no Materials Project lookup and no GitHub fetch.
  Nothing here calls the legacy graph-link server functions of ``graph.kg_update`` (B11).
- **Trusted folders** (B9). ``plan_folder`` reads only below the folders the host passed
  (``make_client(ingest_folders=[...])``), with F2W's local intake rules (no symlinks out, no other roots).

Importing this module has no side effects.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import shutil
import threading
import time
from typing import Any
import uuid

from .agent_runtime.skills import Skill
from .contracts.context import RequestContext
from .contracts.errors import BudgetExhausted, ContractError, ErrorCode
from .contracts.tools import CostClass, Effect, ToolResult, ToolSpec, ToolStatus

logger = logging.getLogger(__name__)

#: Bumped when the ingest procedure changes in a way that should re-extract finished papers.
EXTRACTOR_REVISION = "embedded-ingest-2"
GRAPH_ID = "f2w_ingested"
GRAPH_FILE = f"{GRAPH_ID}.json"
SCHEMA_PATH = "storage/schema/matkg_schema.yaml"

#: Estimate, lexical mode (``merge_during_extraction=False``, the default): the page agent has only ``register_term``
#: and registers every term in its first reply, then answers once more (2 calls); it is stopped after
#: :data:`LEXICAL_TURNS_CAP` calls. A failed agent run adds one JSON-fallback call; a page with a named code block
#: adds one code-snippet call.
CALLS_PER_PAGE = 2
CALLS_PER_PAGE_MIN = 1
LEXICAL_TURNS_CAP = 4
CALLS_PER_PAGE_MAX = LEXICAL_TURNS_CAP + 1
#: Lexical mode, calibrated on recorded real runs (lbl/qwen-3.8-flash-next-medium, 3 papers, 378 calls): the first
#: reply carries every ``register_term`` call of the page and is billed at about 3,400-3,800 completion tokens
#: (reasoning included); the second call's prompt carries the page prompt again plus about 2,900-3,500 tokens (the
#: first reply as sent back and the tool results); the last reply is about 150-170 tokens.
LEXICAL_FIRST_REPLY_TOKENS = 3600
LEXICAL_LAST_REPLY_TOKENS = 160
LEXICAL_CARRIED_TOKENS = 3200
#: Estimate, merge mode (``merge_during_extraction=True``): the page agent checks, merges (one extra model call per
#: term) and registers each term in its own turns. Calibrated on forge's run of PR #20 with
#: lbl/qwen-3.8-flash-next-medium: 96 calls and 767k tokens on a 7-page paper (13.7 calls a page, 8.0k tokens a
#: call), about 20 calls a page on a 31-page paper.
MERGE_MODE_CALLS_PER_PAGE = 15
MERGE_MODE_CALLS_RANGE = (8, 25)
#: Merge mode: each call carries the page prompt plus the conversation so far (about 1.5 times the page prompt).
MERGE_MODE_PROMPT_FACTOR = 1.5
MERGE_MODE_REPLY_TOKENS = 200
CHARS_PER_TOKEN = 4
#: Pages a model must have finished (in one mode, in this ``state_dir``) before plans use its measured cost per page
#: instead of the built-in figures (a small local model can take twice the calls).
MEASURED_MIN_PAGES = 10
#: Prompt text around a page besides the schema (instructions, tool descriptions, the code-snippet prompt).
PROMPT_OVERHEAD_CHARS = 3000
#: Expected reply size per call, in tokens.
REPLY_TOKENS = 600
#: Pages with fewer words are skipped by the extractor (no model call).
MIN_PAGE_WORDS = 20
#: Merge: a model check costs about this many prompt characters besides the names (the merge prompt's rules).
MERGE_PROMPT_CHARS = 2600
MERGE_REPLY_TOKENS = 20

APPROVAL_PENDING, APPROVAL_APPROVED, APPROVAL_REJECTED = "pending", "approved", "rejected"
JOB_QUEUED, JOB_RUNNING, JOB_COMPLETED = "queued", "running", "completed"
JOB_CANCELLED, JOB_FAILED, JOB_PAUSED, JOB_INTERRUPTED = "cancelled", "failed", "paused", "interrupted"
#: States a job can be resumed from.
RESUMABLE = frozenset({JOB_CANCELLED, JOB_FAILED, JOB_PAUSED, JOB_INTERRUPTED})
DONE = ("ingested", "updated", "removed", "rebuilt", "merged")

#: Folder intake: the DOI check. ``openalex`` resolves each candidate and checks its title against the PDF;
#: ``filename`` (offline) needs the DOI in the text and folded into the file name; ``none`` (offline) takes the
#: first DOI the PDF prints, unchecked.
DOI_CHECKS = {"openalex": "openalex", "filename": "filename", "none": "pdf_text"}
RETRYABLE_INTAKE = frozenset({"skipped:openalex_unreachable", "skipped:openalex_quota_paused"})


_BUDGET_WORDS = ("quota", "budget", "daily", "credit", "insufficient", "spend", "cap reached", "billing")


def is_budget_error(exc: BaseException, extra: Callable[[BaseException], bool] | None = None) -> bool:
    """Whether a model-call failure means "out of budget" (pause the job) rather than a failed call.

    :class:`BudgetExhausted`; whatever ``extra`` (the host's check) accepts; HTTP 402; HTTP 429 whose message is
    about a quota, budget, credit or daily cap (a plain rate limit is not).
    """
    if isinstance(exc, BudgetExhausted):
        return True
    if extra is not None:
        with suppress(Exception):
            if extra(exc):
                return True
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    if status == 402:
        return True
    text = str(exc).lower()
    return status == 429 and any(word in text for word in _BUDGET_WORDS)


#: Consecutive failed calls that look like the model being down before the job pauses (B-follow-up: a model outage
#: pauses the job, it does not fail paper after paper).
UNAVAILABLE_PAUSE_AFTER = 5
_UNAVAILABLE_TYPES = frozenset({
    "APIConnectionError", "APITimeoutError", "ConnectError", "ConnectTimeout", "ReadTimeout", "WriteTimeout",
    "PoolTimeout", "RemoteProtocolError", "ServiceUnavailableError", "InternalServerError", "ConnectionError",
    "ConnectionRefusedError", "ConnectionResetError", "TimeoutError",
})


def is_unavailable_error(exc: BaseException) -> bool:
    """Whether a model-call failure looks like the model (or its server) being down, not a bad request.

    Connection failures and timeouts (by exception type, so no client library is imported), HTTP 500-504, and a
    "model not found" answer (Ollama's 404 when the model is not pulled).
    """
    names = {cls.__name__ for cls in type(exc).__mro__}
    if names & _UNAVAILABLE_TYPES:
        return True
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int) and 500 <= status <= 504:
        return True
    text = str(exc).lower()
    return status == 404 and "model" in text and "not found" in text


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


def _write_json_atomic(path: Path, data: object, *, indent: int | None = 2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(data, indent=indent, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _read_json(path: Path, default: Any) -> Any:  # noqa: ANN401  # Any: parsed JSON
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, ValueError):
        logger.warning("%s unreadable; treated as empty", path.name)
        return default


def _sha256_file(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _norm(term: str) -> str:
    """The term store's key of a term (``TermStore.normalize``)."""
    return str(term or "").strip().lower()


# ---------------------------------------------------------------------------------------------
# Process-wide coordination: one state file, one running job and one live view per state_dir
# ---------------------------------------------------------------------------------------------

_REGISTRY = threading.Lock()
_STATE_LOCKS: dict[str, threading.RLock] = {}
_RUN_LOCKS: dict[str, threading.Lock] = {}
_PAPER_LOCKS: dict[str, threading.Lock] = {}
_GRAPH_LOCKS: dict[str, threading.Lock] = {}
_LIVE: dict[str, _Runtime] = {}


def _shared(table: dict[str, Any], key: str, make: Callable[[], Any]) -> Any:  # noqa: ANN401  # Any: a lock
    with _REGISTRY:
        if key not in table:
            table[key] = make()
        return table[key]


class _StateFile:
    """``state.json``: plans and jobs, read and changed under a process lock and a file lock (other processes)."""

    def __init__(self, root: Path) -> None:
        self.path = root / "state.json"
        self._lock_path = root / ".state.lock"
        self._lock: threading.RLock = _shared(_STATE_LOCKS, str(root.resolve()), threading.RLock)
        self._depth = threading.local()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        with self._lock:
            depth = getattr(self._depth, "n", 0)
            self._depth.n = depth + 1
            handle = None
            try:
                if depth == 0:
                    self._lock_path.parent.mkdir(parents=True, exist_ok=True)
                    handle = self._lock_path.open("a")
                    with suppress(ImportError):
                        import fcntl

                        fcntl.flock(handle, fcntl.LOCK_EX)
                yield
            finally:
                self._depth.n = depth
                if handle is not None:
                    handle.close()  # closing releases the file lock

    def read(self) -> dict[str, Any]:
        """A snapshot of the state."""
        with self._locked():
            data = _read_json(self.path, {})
        data = data if isinstance(data, dict) else {}
        data.setdefault("plans", {})
        data.setdefault("jobs", {})
        return data

    @contextmanager
    def edit(self) -> Iterator[dict[str, Any]]:
        """Read, change in place, write back atomically."""
        with self._locked():
            data = self.read()
            yield data
            _write_json_atomic(self.path, data, indent=None)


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
    retryable: bool = False

    def view(self) -> dict[str, Any]:
        """JSON-safe form for the host (the file name, never the local path)."""
        data = asdict(self)
        data.pop("path")
        return data

    @classmethod
    def load(cls, data: Mapping[str, Any]) -> PlannedPaper:
        """From the stored form (unknown fields ignored)."""
        names = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in names})


def _share(paper: PlannedPaper, max_pages: int | None) -> float:
    """The part of ``paper`` read when only its first ``max_pages`` pages are."""
    if not max_pages or not paper.pages or max_pages >= paper.pages:
        return 1.0
    return max_pages / paper.pages


def _paper_estimate(paper: PlannedPaper, schema_chars: int, *, merge: bool,
                    max_pages: int | None, measured: Mapping[str, Any] | None = None) -> dict[str, int]:
    share = _share(paper, max_pages)
    text_pages = round(paper.text_pages * share)
    code_pages = round(paper.code_pages * share)
    chars = round(paper.chars * share)
    page_prompt = text_pages * (schema_chars + PROMPT_OVERHEAD_CHARS) + chars  # one call per page, in characters
    code_prompt = code_pages * PROMPT_OVERHEAD_CHARS + chars // max(text_pages, 1) * code_pages
    if merge:
        calls = MERGE_MODE_CALLS_PER_PAGE * text_pages + code_pages
        prompt = round(MERGE_MODE_CALLS_PER_PAGE * MERGE_MODE_PROMPT_FACTOR * page_prompt) + code_prompt
        completion = calls * MERGE_MODE_REPLY_TOKENS
        low, high = MERGE_MODE_CALLS_RANGE[0] * text_pages, MERGE_MODE_CALLS_RANGE[1] * text_pages + code_pages
    else:
        calls = CALLS_PER_PAGE * text_pages + code_pages
        # The second call repeats the page prompt with the first reply and the tool results.
        prompt = 2 * page_prompt + code_prompt + text_pages * LEXICAL_CARRIED_TOKENS * CHARS_PER_TOKEN
        completion = text_pages * (LEXICAL_FIRST_REPLY_TOKENS + LEXICAL_LAST_REPLY_TOKENS) + code_pages * REPLY_TOKENS
        low, high = CALLS_PER_PAGE_MIN * text_pages + code_pages, CALLS_PER_PAGE_MAX * text_pages + code_pages
    prompt_tokens = prompt // CHARS_PER_TOKEN
    if measured:
        pages = max(int(measured["pages"]), 1)
        calls = round(measured["model_calls"] / pages * text_pages) + code_pages
        prompt_tokens = round(measured["prompt_tokens"] / pages * text_pages)
        completion = round(measured["completion_tokens"] / pages * text_pages)
        low, high = min(low, calls), max(high, math.ceil(calls * 1.5))
    return {"pages": round(paper.pages * share), "text_pages": text_pages, "code_pages": code_pages,
            "model_calls": calls, "low": low, "high": high, "prompt_tokens": prompt_tokens,
            "completion_tokens": completion}


def estimate(papers: Sequence[PlannedPaper], schema_chars: int, *, merge_during_extraction: bool = False,
             max_model_calls: int | None = None, max_pages: int | None = None,
             measured: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Model calls and tokens the plan should take (B6, A1); an estimate, not a bound.

    ``model_calls`` is the expected count, ``model_calls_range`` the plausible low and high ends. With a
    ``max_model_calls`` limit (per run) the estimate says whether one run can finish (``exceeds_limit``) and how many
    runs it takes (``runs_needed``: start plus ``resume_ingest`` calls, each allowing ``max_model_calls`` more calls).
    ``measured`` (``model``, ``pages``, ``model_calls``, ``prompt_tokens``, ``completion_tokens``: what this model
    used on finished papers in this mode) replaces the built-in figures once it covers :data:`MEASURED_MIN_PAGES`.
    """
    if measured and int(measured.get("pages") or 0) < MEASURED_MIN_PAGES:
        measured = None
    ready = [p for p in papers if p.status == "ready"]
    parts = [_paper_estimate(p, schema_chars, merge=merge_during_extraction, max_pages=max_pages, measured=measured)
             for p in ready]
    calls = sum(x["model_calls"] for x in parts)
    prompt_tokens = sum(x["prompt_tokens"] for x in parts)
    completion = sum(x["completion_tokens"] for x in parts)
    if merge_during_extraction:
        method = (f"merge mode: about {MERGE_MODE_CALLS_PER_PAGE} calls per page with text "
                  f"({MERGE_MODE_CALLS_RANGE[0]} to {MERGE_MODE_CALLS_RANGE[1]}; measured on forge's run), each "
                  f"carrying about {MERGE_MODE_PROMPT_FACTOR}x the page prompt")
    else:
        method = (f"lexical mode: {CALLS_PER_PAGE} page-agent calls per page with text ({CALLS_PER_PAGE_MIN} to "
                  f"{CALLS_PER_PAGE_MAX}: at most {LEXICAL_TURNS_CAP} agent calls and a JSON fallback) plus one call "
                  f"per page with a code block; tokens ~ characters / {CHARS_PER_TOKEN}")
    if measured:
        pages = max(int(measured["pages"]), 1)
        method = (f"measured on this model ({measured.get('model') or 'the host model'}): "
                  f"{measured['model_calls'] / pages:.1f} calls and "
                  f"{(measured['prompt_tokens'] + measured['completion_tokens']) / pages:,.0f} tokens a page over "
                  f"{pages} finished pages in this mode; " + method)
    view: dict[str, Any] = {
        "papers": len(ready),
        "pages": sum(x["pages"] for x in parts),
        "pages_with_text": sum(x["text_pages"] for x in parts),
        "pages_with_code": sum(x["code_pages"] for x in parts),
        "merge_during_extraction": bool(merge_during_extraction),
        "max_pages": max_pages,
        "model_calls": calls,
        "model_calls_range": [sum(x["low"] for x in parts), sum(x["high"] for x in parts)],
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion,
        "tokens": prompt_tokens + completion,
        "max_model_calls": max_model_calls,
        "exceeds_limit": bool(max_model_calls and calls > max_model_calls),
        "runs_needed": max(1, math.ceil(calls / max_model_calls)) if max_model_calls else 1,
        "method": method,
    }
    if len(parts) > 1:
        view["per_paper"] = [{"key": p.key, "filename": p.filename, "model_calls": x["model_calls"]}
                             for p, x in zip(ready, parts, strict=True)]
    return view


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
    decided_at: str = ""
    reason: str = ""
    job_id: str | None = None
    max_model_calls: int | None = None
    options: dict[str, Any] = field(default_factory=dict)

    def view(self) -> dict[str, Any]:
        """JSON-safe form."""
        return {"approval_id": self.approval_id, "kind": self.kind, "state": self.state,
                "created_at": self.created_at, "decided_at": self.decided_at, "estimate": self.estimate,
                "max_model_calls": self.max_model_calls, "job_id": self.job_id, "reason": self.reason,
                "options": dict(self.options), "papers": [p.view() for p in self.papers]}

    def dump(self) -> dict[str, Any]:
        """The stored form (with local paths, which never leave ``state_dir``)."""
        data = asdict(self)
        data["papers"] = [asdict(p) for p in self.papers]
        return data

    @classmethod
    def load(cls, data: Mapping[str, Any]) -> Plan:
        """From the stored form."""
        names = {f.name for f in fields(cls)}
        values = {k: v for k, v in data.items() if k in names}
        values["papers"] = [PlannedPaper.load(p) for p in data.get("papers") or []]
        return cls(**values)


class CallCounter:
    """Model calls, failures and token usage of one job (thread-safe); a call is counted when it is attempted."""

    def __init__(self, used: Mapping[str, Any] | None = None) -> None:
        used = used or {}
        self._lock = threading.Lock()
        self.calls = int(used.get("model_calls") or 0)
        self.errors = int(used.get("model_errors") or 0)
        self.prompt_tokens = int(used.get("prompt_tokens") or 0)
        self.completion_tokens = int(used.get("completion_tokens") or 0)
        self.last_error = ""
        #: Failed calls in a row that looked like the model being down (reset by a call that answers).
        self.unavailable_in_a_row = 0

    def reserve(self, limit: int | None) -> bool:
        """Count one call about to be made; ``False`` (nothing counted) when ``limit`` calls were made already."""
        with self._lock:
            if limit is not None and self.calls >= limit:
                return False
            self.calls += 1
            return True

    def usage(self, reply: object) -> None:
        """Add the reply's ``usage_metadata`` when the model reports it."""
        usage = getattr(reply, "usage_metadata", None) or {}
        with self._lock:
            self.unavailable_in_a_row = 0
            self.prompt_tokens += int(usage.get("input_tokens") or 0)
            self.completion_tokens += int(usage.get("output_tokens") or 0)

    def error(self, exc: BaseException) -> int:
        """Count one failed call; returns the failures in a row that looked like the model being down."""
        with self._lock:
            self.errors += 1
            self.last_error = f"{type(exc).__name__}: {str(exc)[:200]}"
            self.unavailable_in_a_row = self.unavailable_in_a_row + 1 if is_unavailable_error(exc) else 0
            return self.unavailable_in_a_row

    def view(self) -> dict[str, int]:
        """The counts so far."""
        with self._lock:
            return {"model_calls": self.calls, "model_errors": self.errors, "prompt_tokens": self.prompt_tokens,
                    "completion_tokens": self.completion_tokens}


@dataclass
class _Runtime:
    """What only the process running a job holds: its thread, stop signals and live counters."""

    job_id: str
    counter: CallCounter
    max_calls: int | None = None
    budget_check: Callable[[BaseException], bool] | None = None
    cancel: threading.Event = field(default_factory=threading.Event)
    closing: threading.Event = field(default_factory=threading.Event)
    pause_reason: str = ""
    thread: threading.Thread | None = None
    page: dict[str, Any] = field(default_factory=dict)
    journal_key: str = ""
    #: The job's per-run limit (``max_calls`` is it plus the calls made before this run).
    limit: int | None = None
    #: Pages finished in this run, and the calls the papers of this run made (the observed cost of a page).
    pages_this_run: int = 0
    calls_this_run: int = 0

    def limit_reason(self) -> str:
        """The pause reason at the call limit."""
        return f"max_model_calls reached ({self.limit} this run)"
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def pause(self, reason: str) -> None:
        with self._lock:
            if not self.pause_reason:
                self.pause_reason = reason
                logger.info("ingest job %s pausing: %s", self.job_id[-8:], reason)

    def stopping(self) -> bool:
        """Whether no further model call should be made."""
        return self.cancel.is_set() or self.closing.is_set() or bool(self.pause_reason)


class CountingModel:
    """The host's chat model with every call counted and the job's budget enforced; ``bind_tools`` keeps both."""

    def __init__(self, inner: object, runtime: _Runtime) -> None:
        self._inner = inner
        self._runtime = runtime

    def bind_tools(self, tools: object, **kwargs: Any) -> CountingModel:  # noqa: ANN401  # Any: LangChain kwargs
        """Bind tools on the wrapped model and keep counting."""
        return CountingModel(self._inner.bind_tools(tools, **kwargs), self._runtime)  # type: ignore[attr-defined]

    def invoke(self, value: object, config: object = None, **kwargs: Any) -> Any:  # noqa: ANN401  # Any: LangChain message
        """Call the wrapped model, unless the job is out of budget (then :class:`BudgetExhausted`)."""
        rt = self._runtime
        if rt.pause_reason:
            raise BudgetExhausted(rt.pause_reason)
        if not rt.counter.reserve(rt.max_calls):
            rt.pause(rt.limit_reason())
            raise BudgetExhausted(rt.pause_reason)
        try:
            reply = self._inner.invoke(value, config, **kwargs)  # type: ignore[attr-defined]
        except Exception as exc:
            if is_budget_error(exc, rt.budget_check):
                rt.pause(f"the model's budget is spent ({type(exc).__name__}: {str(exc)[:160]})")
            elif rt.counter.error(exc) >= UNAVAILABLE_PAUSE_AFTER:
                rt.pause(f"the model looks unavailable: {UNAVAILABLE_PAUSE_AFTER} calls in a row failed (last: "
                         f"{rt.counter.last_error[:160]}); resume_ingest continues when it is back")
            raise
        rt.counter.usage(reply)
        return reply

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401  # Any: whatever the wrapped model holds
        return getattr(self._inner, name)


def _resumable(job: Mapping[str, Any]) -> bool:
    """A paused, interrupted, cancelled or failed job, or a finished one with a paper that failed retryably."""
    if job.get("state") in RESUMABLE:
        return True
    return job.get("state") == JOB_COMPLETED and any(
        str(v.get("status", "")).startswith("failed") and v.get("retryable") for v in job.get("verdicts") or [])


def _new_job(job_id: str, plan: Plan) -> dict[str, Any]:
    return {"job_id": job_id, "approval_id": plan.approval_id, "kind": plan.kind, "state": JOB_QUEUED,
            "max_model_calls": plan.max_model_calls, "used": CallCounter().view(), "verdicts": [], "current": "",
            "error": "", "pause_reason": "", "started_at": "", "finished_at": "", "runs": 0, "pid": os.getpid(),
            "journal_key": "", "graph": {}}


# ---------------------------------------------------------------------------------------------
# The service
# ---------------------------------------------------------------------------------------------


class IngestService:
    """Plans, approvals, jobs and the writable graph of one ``state_dir``.

    Several services (clients) over the same ``state_dir`` in one process share its jobs; across processes the
    journal's lease lets one job run at a time.

    Args:
        state_dir: The client's ``state_dir``; everything is written under ``state_dir/ingest``.
        chat_model: The host's LangChain chat model (``bind_tools`` needed by the page agent).
        papers: The client's paper services (store, index, acquirer), for ``plan_paper`` by DOI.
        trusted_folders: Folders ``plan_folder`` may read (B9); empty refuses every folder.
        fetch: OpenAlex lookup (``OpenAlexClient.fetch``) used to verify a folder PDF's DOI; ``None`` makes
            ``doi_check="filename"`` the default (offline).
        on_change: Called after the writable graph was replaced (readers reload).
        model_label: The model name recorded in the ledger.
        budget_error: The host's own test for "this model-call failure means the budget is spent" (added to
            :func:`is_budget_error`).
        graph_write_interval: Least seconds between graph rewrites while a multi-paper job runs (``0``: after every
            paper); the graph is always written when a job ends. A rewrite takes about 1 s at 1,000 papers and 4-5 s
            at 3,800 (it rebuilds the whole graph), so a long folder job rewrites at most once a minute by default.
        extract_workers: Pages extracted in parallel per paper (``make_client(pages_in_parallel=...)``).
        library_proxy_prefix: Put in front of the ``open_url`` of a paper with no open-access PDF.
    """

    def __init__(self, state_dir: Path, chat_model: object, *, papers: object = None,
                 trusted_folders: Sequence[str | Path] = (), fetch: Callable[..., Any] | None = None,
                 on_change: Callable[[], None] | None = None, model_label: str = "host",
                 budget_error: Callable[[BaseException], bool] | None = None,
                 graph_write_interval: float = 60.0, extract_workers: int = 4,
                 library_proxy_prefix: str | None = None) -> None:
        from .literature.safe_fetch import LocalIntakePolicy

        self.root = Path(state_dir) / "ingest"
        self.root.mkdir(parents=True, exist_ok=True)
        self.graph_path = self.root / "graph" / GRAPH_FILE
        self.graph_meta_path = self.root / "graph" / "meta.json"
        self.chat_model = chat_model
        self.papers = papers
        self.fetch = fetch
        self.on_change = on_change
        self.model_label = model_label
        self.budget_error = budget_error
        self.graph_write_interval = float(graph_write_interval)
        self.extract_workers = max(1, int(extract_workers))
        self.library_proxy_prefix = library_proxy_prefix
        roots = [Path(p).expanduser() for p in trusted_folders]
        missing = [str(p) for p in roots if not p.is_dir()]
        if missing:
            raise ValueError(f"ingest_folders must be existing directories: {', '.join(missing)}")
        self.trusted_folders = [str(p.resolve()) for p in roots]
        self.policy = LocalIntakePolicy.from_paths(roots) if roots else None
        key = str(self.root.resolve())
        self._key = key
        self.state = _StateFile(self.root)
        self._run_lock: threading.Lock = _shared(_RUN_LOCKS, key, threading.Lock)
        self._graph_lock: threading.Lock = _shared(_GRAPH_LOCKS, key, threading.Lock)
        self._lock = threading.RLock()
        self._journal: Any = None
        self._schema_chars: int | None = None
        self._threads: list[threading.Thread] = []
        self._closed = False
        self.recover()

    # -- reads -----------------------------------------------------------------------------------

    def graph_files(self) -> list[Path]:
        """The writable graph, once something was ingested (else nothing)."""
        return [self.graph_path] if self.graph_path.is_file() else []

    def ledger(self) -> dict[str, Any]:
        """``{paper key: record}``: one record per DOI (or per PDF without one)."""
        data = _read_json(self.root / "ledger.json", {})
        return data if isinstance(data, dict) else {}

    def _calibration_key(self, merge: bool) -> str:
        return f"{self.model_label or 'host'}|{'merge' if merge else 'lexical'}"

    def measured(self, merge: bool) -> dict[str, Any] | None:
        """What the host's model used per finished page in this mode, in this ``state_dir`` (``None`` if nothing)."""
        data = _read_json(self.root / "calibration.json", {})
        row = data.get(self._calibration_key(merge)) if isinstance(data, dict) else None
        return {"model": self.model_label, **row} if isinstance(row, dict) and row.get("pages") else None

    def _measure(self, merge: bool, pages: int, used: Mapping[str, int]) -> None:
        """Add one finished paper's pages, calls and tokens to the model's calibration."""
        if pages <= 0 or not used.get("model_calls"):
            return
        with self._graph_lock:
            path = self.root / "calibration.json"
            data = _read_json(path, {})
            data = data if isinstance(data, dict) else {}
            row = data.setdefault(self._calibration_key(merge), {})
            row["pages"] = int(row.get("pages") or 0) + pages
            for k in ("model_calls", "prompt_tokens", "completion_tokens"):
                row[k] = int(row.get(k) or 0) + int(used.get(k) or 0)
            row["updated_at"] = _now()
            _write_json_atomic(path, data)

    def aliases(self) -> dict[str, str]:
        """``{term key: canonical term}`` decided by approved merges."""
        data = _read_json(self.root / "aliases.json", {})
        return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}

    def info(self) -> dict[str, Any]:
        """The writable graph and the trusted folders, for the client's ``info()``."""
        head = _read_json(self.graph_meta_path, {}) if self.graph_path.is_file() else {}
        meta = {k: head.get(k) for k in ("written_at", "nodes", "edges")} if isinstance(head, dict) else {}
        return {"graph_id": GRAPH_ID, "graph_path": str(self.graph_path), "exists": self.graph_path.is_file(),
                "papers": len(self.ledger()), **meta, "trusted_folders": list(self.trusted_folders),
                "aliases": len(self.aliases()), "pages_in_parallel": self.extract_workers}

    def _paper_lock(self, key: str) -> threading.Lock:
        lock: threading.Lock = _shared(_PAPER_LOCKS, f"{self._key}|{key}", threading.Lock)
        return lock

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

    # -- restart ---------------------------------------------------------------------------------

    def _alive(self, job: Mapping[str, Any]) -> bool:
        """Whether a queued or running job still has a process working on it."""
        pid = int(job.get("pid") or 0)
        if pid == os.getpid():
            runtime = _LIVE.get(str(job.get("job_id")))
            thread = runtime.thread if runtime is not None else None
            return thread is not None and (thread.ident is None or thread.is_alive())  # not started yet counts
        return _pid_alive(pid)

    def recover(self) -> list[str]:
        """Mark jobs whose process is gone as ``interrupted`` (resumable); returns their ids."""
        stale: list[str] = []
        with self.state.edit() as state:
            for job in state["jobs"].values():
                if job.get("state") in (JOB_QUEUED, JOB_RUNNING) and not self._alive(job):
                    job["state"], job["current"] = JOB_INTERRUPTED, ""
                    job["error"] = "the process running this job ended; resume_ingest continues it"
                    job["finished_at"] = job.get("finished_at") or _now()
                    stale.append(str(job["job_id"]))
        if stale:
            journal = self._journal_db()
            for job_id in stale:
                key = str(self.state.read()["jobs"][job_id].get("journal_key") or "")
                if key:
                    journal.release(key)
            logger.info("ingest: %d interrupted job(s) can be resumed", len(stale))
        return stale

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

    @staticmethod
    def _limit(max_model_calls: int | None) -> int | None:
        if max_model_calls is None:
            return None
        if int(max_model_calls) < 1:
            raise ContractError(ErrorCode.INVALID_INPUT, "max_model_calls must be at least 1", retryable=False)
        return int(max_model_calls)

    @staticmethod
    def _extract_options(merge_during_extraction: bool, max_pages: int | None) -> dict[str, Any]:
        if max_pages is not None and int(max_pages) < 1:
            raise ContractError(ErrorCode.INVALID_INPUT, "max_pages must be at least 1", retryable=False)
        return {"merge_during_extraction": bool(merge_during_extraction),
                "max_pages": int(max_pages) if max_pages is not None else None}

    def _plan(self, kind: str, papers: list[PlannedPaper], *, max_model_calls: int | None = None,
              estimate_: dict[str, Any] | None = None, options: Mapping[str, Any] | None = None) -> Plan:
        limit = self._limit(max_model_calls)
        opts = dict(options or {})
        if estimate_ is None:
            merge = bool(opts.get("merge_during_extraction"))
            estimate_ = estimate(papers, self.schema_chars() if papers else 0, merge_during_extraction=merge,
                                 max_model_calls=limit, max_pages=opts.get("max_pages"),
                                 measured=self.measured(merge))
        plan = Plan(approval_id=f"f2w-approval:{uuid.uuid4().hex}", kind=kind, papers=papers,
                    estimate=estimate_, created_at=_now(), max_model_calls=limit, options=opts)
        with self.state.edit() as state:
            state["plans"][plan.approval_id] = plan.dump()
        return plan

    def _awaiting(self, tool: str, plan: Plan, note: str) -> ToolResult:
        notes = [f"{note}; nothing is written until approve('{plan.approval_id}')"]
        est = plan.estimate
        if est.get("exceeds_limit"):  # A5: say it before the approval, not after 300 wasted calls
            notes.append(f"about {est['model_calls']} model calls are expected but max_model_calls is "
                         f"{plan.max_model_calls}: the job pauses at the limit and needs about {est['runs_needed']} "
                         "runs (resume_ingest continues from the next unread page); raise the limit or set max_pages")
        return ToolResult(tool=tool, status=ToolStatus.AWAITING_REVIEW, data=plan.view(), warnings=tuple(notes))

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
                    raise self._no_source(doi_only(work_id), result)
            else:
                raise ContractError(ErrorCode.NOT_FOUND, f"{doi_only(work_id)} is not in the paper store")
        path = Path(papers.store.local_path(ctx, ref))
        sha = _sha256_file(path)
        return self.measure(PlannedPaper(key=paper_key(doi, sha), filename=f"{_dir_name(doi)}.pdf", path=str(path),
                                         sha256=sha, doi=doi_only(work_id)))

    def _no_source(self, doi: str, result: Any) -> ContractError:  # noqa: ANN401  # Any: AcquireResult
        """What ``read_paper`` reports for a paper with no PDF (B1): ``reason``, ``lookups``, ``open_url`` ..."""
        from .library.open_link import open_url
        from .literature.reading import NoSourceAvailable

        exc = NoSourceAvailable(doi, result.status, reason=result.reason, lookups=result.lookups,
                                attempts=len(result.attempts))
        exc.data = {"reason": exc.reason, "lookups": dict(result.lookups), "download_attempts": len(result.attempts),
                    "open_access": dict(getattr(result, "open_access", {}) or {}),
                    "oa_status": str(getattr(result, "oa_status", "") or ""),
                    "open_url": open_url(self.library_proxy_prefix, doi, None),
                    "next_step": "store a PDF the person obtained with store_paper_pdf(work_id, pdf) and ingest again"}
        return exc

    def plan_paper(self, ctx: RequestContext, work_id: str, *, max_model_calls: int | None = None,
                   merge_during_extraction: bool = False, max_pages: int | None = None,
                   tool: str = "f2w_ingest_paper") -> ToolResult:
        """Plan ingesting one paper (a DOI): its stored PDF, else an open-access copy. Re-ingesting updates it.

        ``merge_during_extraction=False`` (default) merges terms by name only while extracting (about 2 calls a page);
        ``True`` also asks the model about each term's near-duplicates (about 15 calls a page; :meth:`plan_merge`
        does that check over the whole graph instead). ``max_pages`` reads only the first pages.
        """
        options = self._extract_options(merge_during_extraction, max_pages)
        paper = self._stored_paper(ctx, work_id, acquire=True)
        if paper.status != "ready":
            raise ContractError(ErrorCode.INVALID_INPUT, f"{paper.doi}: {paper.detail}", retryable=False)
        paper.already_ingested = paper.key in self.ledger()
        plan = self._plan("ingest_paper", [paper], max_model_calls=max_model_calls, options=options)
        return self._awaiting(tool, plan, "re-ingest: the paper's record is replaced" if paper.already_ingested
                              else "planned")

    def plan_update(self, ctx: RequestContext, work_ids: Sequence[str], *, max_model_calls: int | None = None,
                    merge_during_extraction: bool = False, max_pages: int | None = None,
                    tool: str = "f2w_update_graph") -> ToolResult:
        """Plan re-extracting papers that are already in the writable graph (their records are replaced)."""
        options = self._extract_options(merge_during_extraction, max_pages)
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
        return self._awaiting(tool, self._plan("update_graph", papers, max_model_calls=max_model_calls,
                                               options=options), "planned update")

    def plan_rebuild(self, tool: str = "f2w_rebuild_graph") -> ToolResult:
        """Plan rebuilding the writable graph from every ingested paper's terms (no model call)."""
        plan = self._plan("rebuild_graph", [], estimate_={**estimate([], 0), "papers_in_graph": len(self.ledger())})
        return self._awaiting(tool, plan, "planned rebuild")

    def _ledger_paper(self, work_id: str) -> PlannedPaper:
        from .literature.legacy import doi_key

        text = str(work_id or "").strip()
        key = text.lower() if text.lower().startswith("sha256:") else doi_key(text)
        record = self.ledger().get(key) if key else None
        if record is None:
            raise ContractError(ErrorCode.NOT_FOUND, f"{work_id!r} is not in the ingested graph", retryable=False)
        return PlannedPaper(key=key, filename=str(record.get("source_paper") or ""), path="",
                            sha256=str(record.get("sha256") or ""), doi=str(record.get("doi") or ""),
                            title=str(record.get("title") or ""), pages=int(record.get("pages") or 0),
                            already_ingested=True)

    def plan_remove(self, work_ids: Sequence[str], *, tool: str = "f2w_remove_paper") -> ToolResult:
        """Plan taking papers out of the writable graph (their terms, ledger records and graph entries)."""
        if not work_ids:
            raise ContractError(ErrorCode.INVALID_INPUT, "work_ids is empty", retryable=False)
        papers = [self._ledger_paper(w) for w in work_ids]
        plan = self._plan("remove_paper", papers, estimate_={**estimate([], 0), "papers": len(papers),
                                                               "papers_in_graph": len(self.ledger())})
        return self._awaiting(tool, plan, f"planned removal of {len(papers)} paper(s)")

    def plan_folder(self, ctx: RequestContext, folder: str | Path, *, dry_run: bool = True, resume: bool = True,
                    limit: int = 0, doi_check: str | None = None, max_model_calls: int | None = None,
                    merge_during_extraction: bool = False, max_pages: int | None = None,
                    tool: str = "f2w_ingest_folder") -> ToolResult:
        """A verdict for every PDF in a trusted folder; with ``dry_run=False`` also a plan to approve.

        ``resume`` skips files whose paper was already ingested from the same bytes (a re-run continues where the
        last stopped); ``resume=False`` re-ingests them. ``doi_check`` is one of :data:`DOI_CHECKS` (default
        ``openalex`` when a registry lookup is configured, else ``filename``). A registry that is slow, down or
        refuses the request gives the file a retryable verdict (``retryable: true``), not a failure.
        """
        from .literature.folder_ingest import ingest_folder, list_pdfs
        from .literature.intake import prepare_local_pdf

        options = self._extract_options(merge_during_extraction, max_pages)
        if self.policy is None:
            raise ContractError(ErrorCode.DENIED, "no folder is trusted for ingest (make_client(ingest_folders=[...]))",
                                retryable=False)
        check = doi_check or ("openalex" if self.fetch is not None else "filename")
        if check not in DOI_CHECKS:
            raise ContractError(ErrorCode.INVALID_INPUT, f"doi_check must be one of {sorted(DOI_CHECKS)}",
                                retryable=False)
        if check == "openalex" and self.fetch is None:
            raise ContractError(ErrorCode.UNAVAILABLE, "doi_check='openalex' needs the OpenAlex client; use "
                                "'filename' or 'none'", retryable=False)
        try:
            root = self.policy.require_allowed_folder(folder)
        except ValueError as exc:
            raise ContractError(ErrorCode.DENIED, f"folder refused: {exc}", retryable=False) from None
        papers: Any = self.papers
        if papers is None:
            raise ContractError(ErrorCode.UNAVAILABLE, "folder ingest needs make_client(state_dir=...)")
        ledger = self.ledger()
        fetch = self.fetch

        def safe_fetch(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401  # Any: OpenAlex payload
            try:
                return fetch(*args, **kwargs) if fetch is not None else None
            except Exception as exc:  # noqa: BLE001 - a registry failure is "unreachable" (retryable), not a crash
                logger.info("folder intake: OpenAlex lookup failed (%s); the file is retryable", type(exc).__name__)
                return None

        def intake(path: Path) -> Any:  # noqa: ANN401  # Any: IntakeReport
            return prepare_local_pdf(ctx, path, store=papers.store, index=papers.index,
                                     fetch=safe_fetch if check == "openalex" else None, verify=DOI_CHECKS[check],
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
                                 detail=verdict.detail, retryable=verdict.status in RETRYABLE_INTAKE)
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
        retryable = sum(1 for p in planned if p.retryable)
        notes: list[str] = []
        if retryable:
            notes.append(f"{retryable} file(s) could not be checked against OpenAlex now (retryable): run the folder "
                         "again later, or use doi_check='filename' or 'none'")
        if check == "none":
            notes.append("doi_check='none': each DOI is the first one the PDF prints, unchecked")
        if dry_run or not any(p.status == "ready" for p in planned):
            data = {"folder": root.name, "dry_run": dry_run, "doi_check": check, "counts": counts,
                    "retryable": retryable, "stopped_reason": stopped,
                    "estimate": estimate(planned, self.schema_chars() if keys else 0,
                                         merge_during_extraction=options["merge_during_extraction"],
                                         max_model_calls=self._limit(max_model_calls),
                                         max_pages=options["max_pages"]),
                    "verdicts": [p.view() for p in planned]}
            status = ToolStatus.OK if planned else ToolStatus.EMPTY
            notes.insert(0, "dry run: nothing planned or written" if dry_run else "no file is ready to ingest")
            return ToolResult(tool=tool, status=status, data=data, warnings=tuple(notes))
        plan = self._plan("ingest_folder", planned, max_model_calls=max_model_calls,
                          options={"doi_check": check, **options})
        result = self._awaiting(tool, plan, f"planned folder ingest of {plan.estimate['papers']} paper(s)")
        return result.model_copy(update={
            "data": {**(result.data or {}), "folder": root.name, "doi_check": check, "counts": counts,
                     "retryable": retryable, "stopped_reason": stopped},
            "warnings": (*result.warnings, *notes)})

    def plan_merge(self, *, min_score: float = 0.6, top_k: int = 8, max_model_calls: int | None = None,
                   tool: str = "f2w_merge_terms") -> ToolResult:
        """Plan F2W's model-checked merge over the writable graph: near-duplicate terms across papers.

        Candidate pairs are found without a model (character-trigram similarity >= ``min_score`` within a category,
        up to ``top_k`` per term); each term with candidates costs one model check (the extractor's merge prompt),
        and an accepted match becomes an alias the graph applies. The estimate counts every such term (an upper
        bound: a term merged early is not checked again).
        """
        if not 0.0 < float(min_score) <= 1.0:
            raise ContractError(ErrorCode.INVALID_INPUT, "min_score must be in (0, 1]", retryable=False)
        names = self._merge_names()
        pairs = self._merge_candidates(names, float(min_score), int(top_k))
        checks = sum(1 for c in pairs if c)
        prompt = sum(MERGE_PROMPT_CHARS + len(n["term"]) + sum(len(names[j]["term"]) + 4 for j in c)
                     for n, c in zip(names, pairs, strict=True) if c) // CHARS_PER_TOKEN
        est = {**estimate([], 0), "papers_in_graph": len(self.ledger()), "terms": len(names),
               "terms_with_candidates": checks, "model_calls": checks, "model_calls_range": [0, checks],
               "prompt_tokens": prompt, "completion_tokens": checks * MERGE_REPLY_TOKENS,
               "tokens": prompt + checks * MERGE_REPLY_TOKENS,
               "method": ("one merge check per term that has a near-duplicate candidate in its category "
                          f"(trigram similarity >= {min_score}); an upper bound")}
        plan = self._plan("merge_terms", [], max_model_calls=max_model_calls, estimate_=est,
                          options={"min_score": float(min_score), "top_k": int(top_k)})
        return self._awaiting(tool, plan, f"planned merge check of {checks} term(s)")

    # -- decisions -------------------------------------------------------------------------------

    def _load_plan(self, state: Mapping[str, Any], approval_id: str) -> Plan:
        data = state["plans"].get(approval_id)
        if data is None:
            raise ContractError(ErrorCode.NOT_FOUND, f"unknown approval {approval_id!r}", retryable=False)
        return Plan.load(data)

    def approve(self, approval_id: str, *, approved_by: str = "host", tool: str = "f2w_approve") -> ToolResult:
        """Run the plan: start its job (queued behind a running one) and return the ``job_id``."""
        with self.state.edit() as state:
            plan = self._load_plan(state, approval_id)
            if plan.state != APPROVAL_PENDING:
                raise ContractError(ErrorCode.CONFLICT, f"approval {approval_id!r} was already {plan.state}",
                                    retryable=False)
            job = _new_job(f"f2w-ingest-job:{uuid.uuid4().hex}", plan)
            plan.state, plan.decided_by, plan.decided_at, plan.job_id = (
                APPROVAL_APPROVED, approved_by[:200], _now(), job["job_id"])
            state["plans"][approval_id] = plan.dump()
            state["jobs"][job["job_id"]] = job
        self._start(job["job_id"])
        return ToolResult(tool=tool, status=ToolStatus.OK, data={"approval_id": approval_id,
                                                                 **self._job_view(job["job_id"])})

    def reject(self, approval_id: str, *, reason: str = "", rejected_by: str = "host",
               tool: str = "f2w_reject") -> ToolResult:
        """Drop the plan; nothing is written."""
        with self.state.edit() as state:
            plan = self._load_plan(state, approval_id)
            if plan.state != APPROVAL_PENDING:
                raise ContractError(ErrorCode.CONFLICT, f"approval {approval_id!r} was already {plan.state}",
                                    retryable=False)
            plan.state, plan.decided_by, plan.decided_at, plan.reason = (
                APPROVAL_REJECTED, rejected_by[:200], _now(), reason[:500])
            state["plans"][approval_id] = plan.dump()
        return ToolResult(tool=tool, status=ToolStatus.OK, data=plan.view())

    def approvals(self, *, pending_only: bool = True) -> list[dict[str, Any]]:
        """Plans (pending ones by default), oldest first."""
        plans = [Plan.load(p) for p in self.state.read()["plans"].values()]
        return [p.view() for p in sorted(plans, key=lambda p: p.created_at)
                if not pending_only or p.state == APPROVAL_PENDING]

    # -- jobs ------------------------------------------------------------------------------------

    def _job_data(self, job_id: str) -> dict[str, Any]:
        job = self.state.read()["jobs"].get(job_id)
        if job is None:
            raise ContractError(ErrorCode.NOT_FOUND, f"unknown ingest job {job_id!r}", retryable=False)
        return dict(job)

    def _job_view(self, job_id: str) -> dict[str, Any]:
        job = self._job_data(job_id)
        if job.get("state") in (JOB_QUEUED, JOB_RUNNING) and not self._alive(job):
            self.recover()
            job = self._job_data(job_id)
        runtime = _LIVE.get(job_id)
        live = runtime is not None and runtime.thread is not None and runtime.thread.is_alive()
        plan = Plan.load(self.state.read()["plans"].get(job["approval_id"]) or {
            "approval_id": job["approval_id"], "kind": job.get("kind", ""), "papers": [], "estimate": {},
            "created_at": ""})
        verdicts = list(job.get("verdicts") or [])
        done = [v for v in verdicts if v.get("status") in DONE]
        failed = [v for v in verdicts if str(v.get("status", "")).startswith("failed")]
        view = {
            "job_id": job_id, "approval_id": job["approval_id"], "kind": job.get("kind"), "state": job["state"],
            "papers_total": sum(1 for p in plan.papers if p.status == "ready"), "papers_done": len(done),
            "papers_failed": len(failed), "current": job.get("current", ""),
            "used": runtime.counter.view() if live and runtime is not None else job.get("used", {}),
            "max_model_calls": job.get("max_model_calls"), "estimate": plan.estimate,
            "verdicts": verdicts, "error": job.get("error", ""), "pause_reason": job.get("pause_reason", ""),
            "graph": job.get("graph", {}), "started_at": job.get("started_at", ""),
            "finished_at": job.get("finished_at", ""), "runs": job.get("runs", 0),
            "resumable": _resumable(job),
        }
        if live and runtime is not None and runtime.page:
            view["page"] = dict(runtime.page)
        return view

    def job_status(self, job_id: str, *, tool: str = "f2w_ingest_status") -> ToolResult:
        """Progress of a job: state, papers done and failed, calls and tokens used, the estimate and verdicts."""
        view = self._job_view(job_id)
        state = view["state"]
        if state == JOB_FAILED:
            return ToolResult(tool=tool, status=ToolStatus.ERROR, error_code=ErrorCode.INTERNAL, data=view,
                              warnings=(f"the job failed: {view['error']}; resume_ingest retries it",))
        notes: tuple[str, ...] = ()
        if state == JOB_PAUSED:
            notes = (f"paused: {view['pause_reason']}; resume_ingest continues it",)
        elif state == JOB_INTERRUPTED:
            notes = ("interrupted (its process ended); resume_ingest continues it without a new approval",)
        elif view["papers_failed"]:
            notes = (f"{view['papers_failed']} paper(s) failed; resume_ingest retries them",)
        partial = state != JOB_COMPLETED or view["papers_failed"]
        return ToolResult(tool=tool, status=ToolStatus.PARTIAL if partial else ToolStatus.OK, data=view,
                          warnings=notes)

    def jobs(self) -> list[dict[str, Any]]:
        """Every job of this ``state_dir``, oldest first; jobs whose process ended show as ``interrupted``."""
        self.recover()
        jobs = self.state.read()["jobs"]
        ordered = sorted(jobs.values(), key=lambda j: (j.get("started_at") or "~", j["job_id"]))
        return [self._job_view(j["job_id"]) for j in ordered]

    def cancel(self, job_id: str, *, tool: str = "f2w_cancel_ingest") -> ToolResult:
        """Stop a job after the page calls in flight; finished papers stay, the current one is redone on resume."""
        job = self._job_data(job_id)
        runtime = _LIVE.get(job_id)
        if runtime is not None:
            runtime.cancel.set()
        elif job["state"] in (JOB_QUEUED, JOB_RUNNING, JOB_PAUSED, JOB_INTERRUPTED):
            self._update_job(job_id, state=JOB_CANCELLED, finished_at=_now())
        return ToolResult(tool=tool, status=ToolStatus.OK, data=self._job_view(job_id))

    def resume(self, job_id: str, *, max_model_calls: int | None = None,
               tool: str = "f2w_resume_ingest") -> ToolResult:
        """Run a paused, interrupted, cancelled or failed job again under its approval (no new approval).

        A finished job resumes too when one of its papers failed retryably (``failed:extract``, ``failed:model``):
        only those papers run again. Finished papers and pages are not redone (B5, A3). ``max_model_calls`` replaces
        the job's limit for this run.
        """
        self.recover()
        job = self._job_data(job_id)
        if not _resumable(job):
            raise ContractError(ErrorCode.CONFLICT, f"job {job_id!r} is {job['state']}; only a paused, interrupted, "
                                "cancelled or failed job, or one with a retryable failed paper, resumes",
                                retryable=False)
        limit = self._limit(max_model_calls) if max_model_calls is not None else job.get("max_model_calls")
        self._update_job(job_id, state=JOB_QUEUED, error="", pause_reason="", pid=os.getpid(), max_model_calls=limit,
                         finished_at="")
        self._start(job_id)
        return ToolResult(tool=tool, status=ToolStatus.OK, data=self._job_view(job_id))

    def wait(self, job_id: str, timeout: float | None = None) -> dict[str, Any]:
        """Block until the job's current run ends (tests and scripts); returns its view."""
        runtime = _LIVE.get(job_id)
        if runtime is not None and runtime.thread is not None:
            runtime.thread.join(timeout)
        return self._job_view(job_id)

    def _update_job(self, job_id: str, **changes: Any) -> None:  # noqa: ANN401  # Any: JSON fields
        with self.state.edit() as state:
            state["jobs"][job_id].update(changes)

    def _start(self, job_id: str) -> None:
        job = self._job_data(job_id)
        counter = CallCounter(job.get("used"))
        limit = job.get("max_model_calls")
        # The limit is per run (start or resume_ingest): a paper bigger than one run finishes over several (A3).
        runtime = _Runtime(job_id=job_id, counter=counter,
                           max_calls=counter.calls + int(limit) if limit is not None else None,
                           budget_check=self.budget_error, limit=int(limit) if limit is not None else None)
        thread = threading.Thread(target=self._run, args=(runtime,), name=f"f2w-ingest-{job_id[-8:]}", daemon=True)
        runtime.thread = thread
        with _REGISTRY:
            _LIVE[job_id] = runtime
        with self._lock:
            self._threads.append(thread)
        thread.start()

    def _run(self, rt: _Runtime) -> None:
        journal = self._journal_db()
        owner = f"{rt.job_id}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        with self._run_lock:  # one job at a time in this process; the next waits here, queued
            key = None
            while not rt.stopping():  # and one per state_dir across processes: wait for the journal's lease
                job = self._job_data(rt.job_id)
                plan = Plan.load(self.state.read()["plans"][job["approval_id"]])
                config = {"approval_id": plan.approval_id, "revision": EXTRACTOR_REVISION,
                          "papers": [[p.key, p.sha256] for p in plan.papers]}
                key = journal.acquire(config, owner)
                if key is not None:
                    break
                rt.closing.wait(2.0)
            if key is None:
                self._finish(rt, None, None, owner)
                return
            rt.journal_key = key
            self._update_job(rt.job_id, state=JOB_RUNNING, error="", started_at=job.get("started_at") or _now(),
                             runs=int(job.get("runs") or 0) + 1, journal_key=key, pid=os.getpid())
            before = self._graph_counts()
            try:
                if plan.kind == "rebuild_graph":
                    self.write_graph()
                    self._update_job(rt.job_id, verdicts=[{"status": "rebuilt", "papers_in_graph": len(self.ledger())}])
                elif plan.kind == "remove_paper":
                    self._run_removal(rt, plan)
                elif plan.kind == "merge_terms":
                    self._run_merge(rt, plan)
                else:
                    self._run_papers(rt, plan, journal, key, owner)
                self._update_job(rt.job_id, graph={**self._graph_delta(before), **self._relation_share(rt.job_id)})
                self._finish(rt, journal, key, owner)
            except Exception as exc:  # noqa: BLE001 - a job failure is a state the host reads, not a crash
                logger.warning("ingest job failed: %s", type(exc).__name__, exc_info=True)
                self._update_job(rt.job_id, state=JOB_FAILED, error=f"{type(exc).__name__}: {str(exc)[:300]}",
                                 used=rt.counter.view(), current="", finished_at=_now(),
                                 graph=self._graph_delta(before))
                journal.finish(key, owner, "failed")
            finally:
                with _REGISTRY:
                    if _LIVE.get(rt.job_id) is rt:
                        _LIVE.pop(rt.job_id, None)

    def _finish(self, rt: _Runtime, journal: Any, key: str | None, owner: str) -> None:  # noqa: ANN401  # Any: IngestJournal
        if rt.cancel.is_set():
            state, error = JOB_CANCELLED, ""
        elif rt.closing.is_set():
            state, error = JOB_INTERRUPTED, "the client was closed; resume_ingest continues it"
        elif rt.pause_reason:
            state, error = JOB_PAUSED, ""
        else:
            state, error = JOB_COMPLETED, ""
        self._update_job(rt.job_id, state=state, error=error, pause_reason=rt.pause_reason, used=rt.counter.view(),
                         current="", finished_at=_now())
        if journal is not None and key is not None:
            journal.finish(key, owner, "completed" if state == JOB_COMPLETED else "stopped")
        if state == JOB_COMPLETED:
            with _REGISTRY:
                _LIVE.pop(rt.job_id, None)

    def _run_papers(self, rt: _Runtime, plan: Plan, journal: Any, key: str, owner: str) -> None:  # noqa: ANN401  # Any: IngestJournal
        verdicts: list[dict[str, Any]] = []  # rebuilt from the journal: a resumed run reports finished papers as ``resumed``
        last_write = time.monotonic()
        dirty = False
        for paper in plan.papers:
            if paper.status != "ready":
                continue
            previous = journal.checkpoint(key, paper.sha256, "complete")
            if previous:  # finished in an earlier run of this job (B5)
                verdicts.append({**previous, "resumed": True})
                continue
            if rt.stopping():
                break
            self._update_job(rt.job_id, current=paper.filename, verdicts=verdicts, used=rt.counter.view())
            verdict = self.ingest_one(rt, plan, paper)
            if verdict["status"] in ("ingested", "updated"):
                journal.save(key, paper.sha256, "complete", verdict, "")
                journal.heartbeat(key, owner)
                dirty = True
                if time.monotonic() - last_write >= self.graph_write_interval:
                    self.write_graph()
                    last_write, dirty = time.monotonic(), False
            verdicts.append(verdict)  # a paused or stopped paper too: "paused at page 15/31" (A6)
            self._update_job(rt.job_id, verdicts=verdicts, used=rt.counter.view())
        if dirty:
            self.write_graph()
        self._update_job(rt.job_id, verdicts=verdicts, used=rt.counter.view(), current="")

    def _relation_share(self, job_id: str) -> dict[str, Any]:
        """``related_to`` share over the relations of the papers this job finished (C4)."""
        verdicts = [v for v in self._job_data(job_id).get("verdicts") or [] if v.get("status") in ("ingested", "updated")]
        relations = sum(int(v.get("relations") or 0) for v in verdicts)
        vague = sum(int(v.get("related_to") or 0) for v in verdicts)
        return {"relations": relations, "related_to": vague,
                "related_to_share": round(vague / relations, 3) if relations else 0.0}

    def _partial_dir(self, key: str) -> Path:
        """Where an unfinished paper keeps its pages' terms between runs (A3)."""
        return self.root / "papers" / f".{_dir_name(key)}.partial"

    def _run_removal(self, rt: _Runtime, plan: Plan) -> None:
        verdicts = []
        for paper in plan.papers:
            with self._paper_lock(paper.key):
                folder = self.root / "papers" / _dir_name(paper.key)
                found = paper.key in self.ledger()
                shutil.rmtree(self._partial_dir(paper.key), ignore_errors=True)
                if folder.exists():
                    shutil.rmtree(folder, ignore_errors=True)
                with self._graph_lock:
                    ledger = self.ledger()
                    ledger.pop(paper.key, None)
                    _write_json_atomic(self.root / "ledger.json", ledger)
            verdicts.append({"key": paper.key, "doi": paper.doi, "filename": paper.filename,
                             "status": "removed" if found else "skipped:not_in_graph",
                             "detail": "taken out of the graph" if found else "already gone"})
        self.write_graph()
        self._update_job(rt.job_id, verdicts=verdicts)

    # -- extraction ------------------------------------------------------------------------------

    def orchestrator(self, model: object, terms_path: Path, *, cancel: Callable[[], bool],
                     known: Callable[[str], dict[str, Any] | None],
                     events: Callable[..., None] | None = None,
                     merge_during_extraction: bool = False) -> Any:  # noqa: ANN401  # Any: Orchestrator
        """F2W's term extractor over the host's model, offline services, no FAISS and no GitHub fetch (B2).

        Lexical mode (``merge_during_extraction=False``) offers the page agent only ``register_term`` and stops it
        after :data:`LEXICAL_TURNS_CAP` calls a page.
        """
        from .agents.chem_checker import ChemicalFormulaValidator
        from .embedded import model_name
        from .term_extractor.orchestrator import Orchestrator
        from .term_extractor.services import Services

        services = Services(formula_checker=ChemicalFormulaValidator(read_environment=False), chebi_lookup=None)
        orch = Orchestrator(model=model_name(self.chat_model), output_file=str(terms_path), backend="host",
                            schema_path=SCHEMA_PATH, chebi_obo_path=None, max_workers=self.extract_workers,
                            merge_top_k=12, merge_embed_model="hashing-trigram", chat_model=model,
                            merge_encoder=hashing_encoder, services=services, github_sources=False,
                            merge_use_faiss=False, merge_during_extraction=merge_during_extraction,
                            max_turns_per_page=None if merge_during_extraction else LEXICAL_TURNS_CAP)
        orch.cancel_check = cancel
        orch.known_publications = known
        orch.events = events
        orch.unread_failed_pages = True  # a page whose model calls all failed is read again on resume
        return orch

    def ingest_one(self, rt: _Runtime, plan: Plan, paper: PlannedPaper) -> dict[str, Any]:
        """Extract one paper, page by page, and replace its record when every page is done (under its lock).

        Finished pages and their terms are kept in the paper's partial folder after each page (A3): a paused,
        cancelled or interrupted paper continues from its next unread page on resume. When the job stops (limit,
        spent budget, cancel) no further page is started and the paper's verdict is ``paused`` (or ``cancelled``)
        with ``pages_done`` / ``pages`` (A6).
        """
        started = time.monotonic()
        before = rt.counter.view()
        base = {"key": paper.key, "doi": paper.doi, "filename": paper.filename, "sha256": paper.sha256}
        merge = bool(plan.options.get("merge_during_extraction"))
        max_pages = plan.options.get("max_pages")

        def used() -> dict[str, Any]:
            now = rt.counter.view()
            return {"model_calls": now["model_calls"] - before["model_calls"],
                    "model_errors": now["model_errors"] - before["model_errors"],
                    "prompt_tokens": now["prompt_tokens"] - before["prompt_tokens"],
                    "completion_tokens": now["completion_tokens"] - before["completion_tokens"],
                    "duration_s": round(time.monotonic() - started, 3)}

        source = Path(paper.path)
        if not source.is_file() or _sha256_file(source) != paper.sha256:
            return {**base, "status": "failed:changed", "error": "the file changed or vanished after planning",
                    "detail": "the file changed or vanished after planning", "retryable": False}
        stem = _dir_name(paper.key)
        final = self.root / "papers" / stem
        work = self._partial_dir(paper.key)
        progress_path = work / "progress.json"
        identity = {"sha256": paper.sha256, "revision": EXTRACTOR_REVISION, "merge_during_extraction": merge}

        with self._paper_lock(paper.key):
            progress = _read_json(progress_path, {}) if work.is_dir() else {}
            if not isinstance(progress, dict) or any(progress.get(k) != v for k, v in identity.items()):
                shutil.rmtree(work, ignore_errors=True)  # another file, revision or mode: start the paper over
                progress = {**identity, "pages_done": [], "model_calls": 0, "prompt_tokens": 0,
                            "completion_tokens": 0, "runs": 0}
            work.mkdir(parents=True, exist_ok=True)
            pdf = work / f"{stem}.pdf"
            if not pdf.is_file():
                shutil.copyfile(source, pdf)
            done: set[int] = {int(i) for i in progress.get("pages_done") or []}
            resumed_at = len(done)
            progress["runs"] = int(progress.get("runs") or 0) + 1
            selected = min(paper.pages, int(max_pages)) if max_pages else paper.pages

            def totals() -> dict[str, int]:
                now = used()
                return {k: int(progress_base.get(k) or 0) + int(now[k])
                        for k in ("model_calls", "prompt_tokens", "completion_tokens")}

            progress_base = {k: progress.get(k) or 0 for k in ("model_calls", "prompt_tokens", "completion_tokens")}
            pub = {"doi": paper.doi or None, "paper_title": paper.title or None}
            orch = self.orchestrator(CountingModel(self.chat_model, rt), work / "terms.json",
                                     cancel=rt.stopping, known=lambda name: pub if name == pdf.name else None,
                                     merge_during_extraction=merge)
            journal = self._journal_db() if rt.journal_key else None
            expected = MERGE_MODE_CALLS_PER_PAGE if merge else CALLS_PER_PAGE
            calibrated = self.measured(merge)
            if calibrated and int(calibrated["pages"]) >= MEASURED_MIN_PAGES:
                expected = max(1, math.ceil(calibrated["model_calls"] / int(calibrated["pages"])))

            def page_gate(in_flight: int) -> bool:
                """Start a page only when the run's remaining calls can finish it (no page cut for want of calls)."""
                if rt.max_calls is None:
                    return True
                remaining = rt.max_calls - rt.counter.calls
                cost = math.ceil((rt.calls_this_run + used()["model_calls"]) / rt.pages_this_run) \
                    if rt.pages_this_run else expected
                if remaining > 0 and remaining >= (in_flight + 1) * cost:
                    return True
                if in_flight:
                    return False  # wait for the pages in flight, then decide again
                if remaining > 0 and rt.pages_this_run == 0:
                    return True  # one page at a time: a run always tries to make progress
                rt.pause(f"{rt.limit_reason()}: the next page needs about {cost} calls, {max(remaining, 0)} are left")
                return False

            orch.page_gate = page_gate

            def on_page(page_i: int) -> None:
                rt.pages_this_run += 1
                done.add(page_i)
                orch.store.save()  # the page's terms first, then the page is marked done
                state = {**progress, **totals(), "pages_done": sorted(done), "pages": selected, "updated_at": _now()}
                _write_json_atomic(progress_path, state)
                rt.page = {"filename": paper.filename, "pages_done": len(done), "pages": selected}
                if journal is not None:
                    journal.save(rt.journal_key, paper.sha256, "pages",
                                 {"pages_done": len(done), "pages": selected}, "")

            rt.page = {"filename": paper.filename, "pages_done": len(done), "pages": selected}
            pages_with_terms = orch.process_pdf(str(pdf), skip_pages=sorted(done), max_pages=max_pages,
                                                on_page=on_page)
            rt.page = {}
            rt.calls_this_run += used()["model_calls"]
            orch.store.save()
            _write_json_atomic(progress_path, {**progress, **totals(), "pages_done": sorted(done), "pages": selected,
                                               "updated_at": _now()})
            spent = used()
            position = {"pages_done": len(done), "pages": selected, "resumed_at_page": resumed_at,
                        "model_calls_total": totals()["model_calls"]}
            if rt.cancel.is_set() or rt.closing.is_set():
                return {**base, "status": "cancelled", **spent, **position,
                        "detail": f"stopped at page {len(done)}/{selected}; resume_ingest continues from the next page"}
            if rt.pause_reason:
                return {**base, "status": "paused", **spent, **position,
                        "detail": f"paused at page {len(done)}/{selected}: {rt.pause_reason}; resume_ingest "
                                  "continues from the next page"}
            if spent["model_errors"] and spent["model_errors"] >= spent["model_calls"]:
                return {**base, "status": "failed:model", "retryable": True, **spent, **position,
                        "error": rt.counter.last_error, "detail": "every model call for this paper failed"}
            if not orch.last_complete:
                failed_pages = len(getattr(orch, "last_pages_failed", None) or [])
                return {**base, "status": "failed:extract", "retryable": True, **spent, **position,
                        "pages_failed": failed_pages,
                        "error": getattr(orch, "refusal", None) or (
                            f"{failed_pages} page(s) failed: {rt.counter.last_error}" if failed_pages
                            else "pages were left unread"),
                        "detail": f"{selected - len(done)} page(s) could not be read; resume_ingest retries them"}
            fold = self._fold(work / "terms.json", pdf)
            pdf.unlink()
            progress_path.unlink(missing_ok=True)
            terms, relations = fold["terms"], fold["relations"]
            updated = final.exists()
            ingested_at = _now()
            provenance_id = "f2w-prov:" + hashlib.sha256(
                f"{paper.key}|{paper.sha256}|{EXTRACTOR_REVISION}|{rt.job_id}|{ingested_at}".encode()
            ).hexdigest()[:32]
            record = {"key": paper.key, "doi": paper.doi, "title": paper.title, "source_paper": pdf.name,
                      "sha256": paper.sha256, "provenance_id": provenance_id, "ingested_at": ingested_at,
                      "job_id": rt.job_id, "approval_id": plan.approval_id, "model": self.model_label,
                      "extractor_revision": EXTRACTOR_REVISION, "terms": terms, "relations": relations,
                      "related_to": fold["related_to"], "pages": paper.pages, "pages_read": selected,
                      "merge_during_extraction": merge}
            (work / "record.json").write_text(json.dumps(record, indent=2), encoding="utf-8")
            self._swap(work, final)
            self._record(paper.key, record)
            if paper.pages:
                self._measure(merge, round(paper.text_pages * selected / paper.pages), totals())
        verdict = {**base, "status": "updated" if updated else "ingested", "terms": terms, "relations": relations,
                   "related_to": fold["related_to"], "related_to_share": fold["related_to_share"],
                   "pages": paper.pages, "pages_read": selected, "pages_done": selected,
                   "pages_with_terms": pages_with_terms,
                   "resumed_at_page": resumed_at, "provenance_id": provenance_id, **spent,
                   "model_calls_total": totals()["model_calls"], "fold": fold,
                   "detail": f"{terms} terms, {relations} relations"}
        if spent["model_errors"]:
            verdict["error"] = f"{spent['model_errors']} model call(s) failed; last: {rt.counter.last_error}"
        return verdict

    def _fold(self, terms_path: Path, pdf: Path) -> dict[str, Any]:
        """Fold the paper's terms without a model call (C1-C4) and write them back; returns the fold report."""
        from .literature.pdf_reader import open_pdf
        from .term_extractor.paper_fold import fold_paper_terms, schema_ranges
        from .term_extractor.passages import page_texts_from_doc
        from .term_extractor.schema import SchemaHelper

        data = _read_json(terms_path, {})
        data = data if isinstance(data, dict) else {}
        try:
            with open_pdf(str(pdf)) as doc:
                text = "\n".join(page_texts_from_doc(doc))
        except Exception:  # noqa: BLE001 - no text: the abbreviation check cannot confirm, the fold still runs
            text = ""
        classes, slot_range = schema_ranges(SchemaHelper(schema_path=SCHEMA_PATH))
        folded, report = fold_paper_terms(data.get("terms") or [], text, classes=classes, slot_range=slot_range)
        data["terms"] = folded
        data["fold"] = report.view()
        _write_json_atomic(terms_path, data)
        return report.view()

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

    # -- the graph -------------------------------------------------------------------------------

    def _paper_terms(self, key: str) -> dict[str, Any]:
        """One paper's ``terms.json`` (``{}`` when missing)."""
        data = _read_json(self.root / "papers" / _dir_name(key) / "terms.json", {})
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _folds(terms: Sequence[Mapping[str, Any]], aliases: Mapping[str, str]) -> tuple[dict[str, str], dict[str, str]]:
        """The cross-paper lexical folds of ``terms``, and those with the approved merges (``aliases``) on top."""
        from .term_extractor.paper_fold import cross_paper_aliases

        lexical = cross_paper_aliases(str(t.get("term") or "") for t in terms)
        folds = {k: aliases.get(_norm(v), v) for k, v in lexical.items()}
        folds.update(aliases)
        return lexical, folds

    @staticmethod
    def _aliased(term: Mapping[str, Any], aliases: Mapping[str, str]) -> dict[str, Any]:
        out = dict(term)
        canonical = aliases.get(_norm(str(out.get("term") or "")))
        if canonical and canonical != out.get("term"):
            out["aliases"] = sorted({*(out.get("aliases") or []), str(out["term"])})
            out["term"] = canonical
        relations = []
        for rel in out.get("relations") or []:
            if isinstance(rel, dict):
                target = aliases.get(_norm(str(rel.get("related_term") or "")))
                relations.append({**rel, "related_term": target} if target else rel)
            else:
                relations.append(rel)
        out["relations"] = relations
        return out

    def write_graph(self) -> dict[str, Any]:
        """Build ``f2w_ingested.json`` from every paper's terms in one pass and replace it atomically."""
        from .json2kg import build_graph

        with self._graph_lock:
            ledger = self.ledger()
            aliases = self.aliases()
            if not ledger:
                for stale in (self.graph_path, self.graph_meta_path):
                    stale.unlink(missing_ok=True)
                graph: dict[str, Any] = {"things": [], "associations": []}
            else:
                raw: list[dict[str, Any]] = []
                snippets: list[dict[str, Any]] = []
                for record in sorted(ledger.values(), key=lambda r: str(r.get("key"))):
                    data = self._paper_terms(str(record.get("key")))
                    raw.extend(t for t in data.get("terms") or [] if isinstance(t, dict))
                    snippets.extend(s for s in data.get("code_snippets") or [] if isinstance(s, dict))
                lexical, folds = self._folds(raw, aliases)
                terms = [self._aliased(t, folds) for t in raw]
                graph = build_graph(terms, code_snippets=snippets, merge_existing=True)
                by_source = {str(r.get("source_paper")): r for r in ledger.values()}
                for node in graph.get("things", []):
                    for pub in node.get("publications") or []:
                        rec = by_source.get(str(pub.get("source_paper", "")))
                        if rec is not None:
                            pub["provenance_id"] = rec.get("provenance_id")
                            pub.setdefault("doi", rec.get("doi") or None)
                graph["f2w_ingest"] = {
                    "graph_id": GRAPH_ID, "written_at": _now(), "extractor_revision": EXTRACTOR_REVISION,
                    "nodes": len(graph.get("things", [])), "edges": len(graph.get("associations", [])),
                    "aliases": len(aliases), "cross_paper_folds": len(lexical),
                    "papers": [{k: r.get(k) for k in ("key", "doi", "title", "source_paper", "provenance_id",
                                                      "ingested_at", "terms")} for r in ledger.values()],
                }
                _write_json_atomic(self.graph_path, graph, indent=None)
                _write_json_atomic(self.graph_meta_path, {k: v for k, v in graph["f2w_ingest"].items()
                                                          if k != "papers"})
        if self.on_change is not None:
            self.on_change()
        return {"graph_id": GRAPH_ID, "nodes": len(graph.get("things", [])),
                "edges": len(graph.get("associations", []))}

    def _graph_counts(self) -> dict[str, int]:
        meta = _read_json(self.graph_meta_path, {}) if self.graph_path.is_file() else {}
        meta = meta if isinstance(meta, dict) else {}
        return {"entities": int(meta.get("nodes") or 0), "links": int(meta.get("edges") or 0)}

    def _graph_delta(self, before: Mapping[str, int]) -> dict[str, int]:
        after = self._graph_counts()
        return {"entities_before": before["entities"], "links_before": before["links"],
                "entities_after": after["entities"], "links_after": after["links"],
                "entities_added": after["entities"] - before["entities"],
                "links_added": after["links"] - before["links"]}

    # -- merge -----------------------------------------------------------------------------------

    def _merge_names(self) -> list[dict[str, Any]]:
        """Distinct terms of the writable graph (after current aliases), most-cited first."""
        raws = [raw for key in sorted(self.ledger()) for raw in self._paper_terms(key).get("terms") or []
                if isinstance(raw, dict) and raw.get("term")]
        _, folds = self._folds(raws, self.aliases())
        seen: dict[str, dict[str, Any]] = {}
        for raw in raws:
            term = self._aliased(raw, folds)
            name = str(term["term"])
            row = seen.setdefault(_norm(name), {"term": name, "category": str(term.get("category") or ""),
                                                "papers": 0})
            row["papers"] += 1
        return sorted(seen.values(), key=lambda r: (-r["papers"], r["term"].lower()))

    @staticmethod
    def _merge_candidates(names: Sequence[Mapping[str, Any]], min_score: float, top_k: int) -> list[list[int]]:
        """For each name, the earlier names of its category at least ``min_score`` similar (best first)."""
        import numpy as np

        if not names:
            return []
        vecs = hashing_encoder([n["term"] for n in names])
        vecs /= np.maximum(np.linalg.norm(vecs, axis=1, keepdims=True), 1e-12)
        out: list[list[int]] = [[] for _ in names]
        by_category: dict[str, list[int]] = {}
        for i, row in enumerate(names):
            by_category.setdefault(str(row.get("category") or "").lower(), []).append(i)
        for members in by_category.values():
            idx = np.asarray(members)
            sub = vecs[idx]
            for start in range(0, len(members), 512):
                block = sub[start:start + 512] @ sub.T
                for r in range(block.shape[0]):
                    i = start + r
                    scores = block[r, :i]  # earlier names only: the more-cited name is the canonical one
                    if not scores.size:
                        continue
                    good = np.nonzero(scores >= min_score)[0]
                    if good.size:
                        best = good[np.argsort(-scores[good])][:top_k]
                        out[int(idx[i])] = [int(idx[j]) for j in best]
        return out

    def _run_merge(self, rt: _Runtime, plan: Plan) -> None:
        from langchain_core.messages import HumanMessage

        from .term_extractor.merge_index import build_merge_prompt

        options = plan.options
        progress_path = self.root / "merge" / f"{plan.approval_id.split(':')[-1]}.json"
        decided: dict[str, str | None] = _read_json(progress_path, {})  # name -> canonical (None: distinct)
        names = self._merge_names()
        pairs = self._merge_candidates(names, float(options.get("min_score", 0.6)), int(options.get("top_k", 8)))
        canonical: dict[int, int] = {}
        model = CountingModel(self.chat_model, rt)
        merged = checked = 0
        for i, row in enumerate(names):
            choices: list[str] = []
            for j in pairs[i]:
                target = names[canonical.get(j, j)]["term"]
                if target not in choices and _norm(target) != _norm(row["term"]):
                    choices.append(target)
            if not choices:
                continue
            name = row["term"]
            if name not in decided:
                if rt.stopping():
                    break
                rt.page = {"merge_terms_done": checked, "merge_terms": sum(1 for c in pairs if c)}
                try:
                    reply = model.invoke([HumanMessage(content=build_merge_prompt(name, choices))])
                except BudgetExhausted:
                    break
                except Exception:  # noqa: BLE001 - a failed check keeps the terms apart (counted as an error)
                    continue
                answer = str(getattr(reply, "content", "") or "").strip().strip('"').strip()
                decided[name] = answer if answer in choices else None
                _write_json_atomic(progress_path, decided)
            checked += 1
            target = decided.get(name)
            if target:
                canonical[i] = next(k for k, r in enumerate(names) if r["term"] == target)
                merged += 1
        accepted = {_norm(n): t for n, t in decided.items() if t}
        if accepted:
            with self._graph_lock:
                aliases = self.aliases()
                aliases.update(accepted)
                for key, value in list(aliases.items()):  # a -> b -> c becomes a -> c
                    seen = {key}
                    while _norm(value) in aliases and _norm(value) not in seen:
                        seen.add(_norm(value))
                        value = aliases[_norm(value)]
                    aliases[key] = value
                _write_json_atomic(self.root / "aliases.json", aliases)
            self.write_graph()
        self._update_job(rt.job_id, verdicts=[{"status": "merged" if not rt.stopping() else "stopped",
                                               "terms_checked": checked, "terms_merged": merged,
                                               "aliases": len(self.aliases()),
                                               "detail": f"{merged} of {checked} checked term(s) merged"}])

    # -- lifecycle -------------------------------------------------------------------------------

    def close(self, timeout: float = 30.0) -> None:
        """Stop this process's running jobs after their in-flight calls; they become ``interrupted`` (resumable)."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            threads = list(self._threads)
        with _REGISTRY:
            runtimes = [rt for rt in _LIVE.values() if rt.thread in threads]
        for rt in runtimes:
            rt.closing.set()
        deadline = time.monotonic() + timeout
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))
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
INGEST_PROPOSE_REMOVAL = _spec(
    "ingest_propose_removal",
    "Propose taking a paper (a DOI) out of the person's own knowledge graph, e.g. after a bad ingest. Returns an "
    "approval request; nothing is removed by this tool.",
    "The person asks to remove, undo or drop a paper they ingested. Relay the approval_id.",
    {"type": "object", "properties": {"work_id": {"type": "string", "minLength": 3, "maxLength": 300}},
     "required": ["work_id"], "additionalProperties": False},
    effects=frozenset({Effect.READ_PRIVATE_SOURCE}),
)
INGEST_JOB_STATUS = _spec(
    "ingest_job_status",
    "Progress of an approved ingest job: state, papers done and failed, model calls and tokens used, each paper's "
    "verdict and, at the end, the entities and links added.",
    "The person asks how an ingest is going.",
    {"type": "object", "properties": {"job_id": {"type": "string", "minLength": 3, "maxLength": 200}},
     "required": ["job_id"], "additionalProperties": False},
    effects=frozenset(),
)
INGEST_SPECS = (INGEST_PROPOSE_PAPER, INGEST_PROPOSE_FOLDER, INGEST_PROPOSE_REMOVAL, INGEST_JOB_STATUS)


INGEST_SKILL = Skill(
    name="ingest_papers",
    description="Add papers to (or remove them from) the person's own knowledge graph: propose, estimate, then wait "
                "for their approval.",
    when_to_use=("The person asks to add, ingest, extract or remove papers (a DOI or a trusted folder). These tools "
                 "only propose; the change runs after the person approves it in the host."),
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
            (INGEST_PROPOSE_REMOVAL, guarded(INGEST_PROPOSE_REMOVAL.name, lambda inv: svc.plan_remove(
                [str(inv.args["work_id"])], tool=INGEST_PROPOSE_REMOVAL.name))),
            (INGEST_JOB_STATUS, guarded(INGEST_JOB_STATUS.name, lambda inv: svc.job_status(
                str(inv.args["job_id"]), tool=INGEST_JOB_STATUS.name))),
        ]


__all__ = (
    "DOI_CHECKS", "EXTRACTOR_REVISION", "GRAPH_FILE", "GRAPH_ID", "INGEST_SKILL", "INGEST_SPECS", "BudgetExhausted",
    "CallCounter", "CountingModel", "IngestService", "IngestTools", "Plan", "PlannedPaper", "estimate",
    "hashing_encoder", "is_budget_error", "is_unavailable_error", "paper_key",
)
