"""The ``library_extract`` job (A8, T39): term extraction over chosen library PDFs into a KG bundle.

One run, in the worker process:

1. validate the inputs that ride in ``OperationInputs.params`` (``bundle``, ``papers``, ``model``,
   ``schema``, ``topic``, ``continue_from``, ``confirmation``): the model never goes through
   ``PUT /settings``;
2. fail closed without a configured LLM backend (no client is built, so no network call);
3. check the cost confirmation token (:meth:`KgLibrary.check_confirmation`);
4. take the per-bundle lock (one extraction per bundle, across processes);
5. create the bundle (or fork ``continue_from``), or reuse an existing one whose schema is locked;
6. one checkpointed :class:`~app.modules.jobs.stages.WorkUnit` per PDF through
   ``Orchestrator.process_pdf``; the unit key is the PDF sha256 plus extractor, schema and model revision,
   so a changed model or schema re-runs while a resumed job redoes nothing finished;
7. ``assign_importance``, ``TermStore.save``, each paper's reference list (``references.json``, read from the PDF text
   with no model), ``kg_update.rebuild_kg`` (which adds the Publication nodes and ``rel:cites`` edges) and the bundle
   manifest (``references``: counts and completeness, next to ``passages``).

``processed_pdfs.json`` and ``extraction_manifest.json`` have the shape the coordinator writes. A PDF that
fails is recorded as a failed unit and the others finish; cancel stops between PDFs and keeps what finished.
The standard-library logs of the extractor are forwarded to the job log (T33 ``capture_job_logs``).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
import logging
import os
from pathlib import Path
import threading
import time
from typing import TYPE_CHECKING, Any

from . import bundles as B
from . import paper_references
from ..cborg_errors import CborgIpNotAuthorized
from ..contracts.errors import ContractError, ErrorCode
from ..jobs.log_capture import CaptureBusy, capture_job_logs
from ..jobs.pipeline import (
    JobInterrupted,
    JobStopped,
    QuarantineStage,
    RestartStages,
    StageBusy,
    StageContext,
    StagePause,
    StageResult,
)
from ..jobs.stages import WorkUnit, chunked_stage
from ..jobs.store import LeaseLost
from .catalog import sha256_file
from .kg_service import KgLibrary
from .publication_records import PublicationRecords
from .schema_prompt import BUDGET_CBORG, BUDGET_OLLAMA
from .schemas import manifest_block
from .user_schemas import is_user_schema_id

if TYPE_CHECKING:
    from .service import LibraryService

logger = logging.getLogger(__name__)

#: Bumped when the extraction procedure changes in a way that should re-run finished PDFs.
EXTRACTOR_REVISION = "library-extract-1"
#: Environment selecting the backend (``cborg`` or ``ollama``); ``cborg`` is implied by ``CBORG_API_KEY``.
BACKEND_ENV = "F2W_EXTRACT_BACKEND"
OLLAMA_URL_ENV = "OLLAMA_URL"
#: Loggers whose records become job log lines.
CAPTURED_LOGGERS = ("app.modules.term_extractor", "app.modules.library.extraction", "f2w.output")
MAX_PAPERS = 5000
LOCK_DIRNAME = ".locks"


#: Seconds between two progress writes triggered by page completions (a paper can have hundreds of pages).
PROGRESS_INTERVAL = 1.0


class PaperFailed(Exception):
    """One paper could not be extracted; ``unit_error`` (``"<name>: <reason>"``) is what the job records for it.

    The reason is plain words written by this module, never text taken from a provider or from the paper.
    """

    def __init__(self, name: str, reason: str) -> None:
        super().__init__(f"{name}: {reason}")
        self.unit_error = f"{name}: {reason}"


class BackendUnavailable(Exception):
    """No LLM backend is configured for extraction."""


def resolve_backend(env: Mapping[str, str], requested: str | None = None) -> dict[str, str] | None:
    """The configured extraction backend as ``{"name": ..., ...}``, or ``None`` when there is none.

    ``cborg`` needs ``CBORG_API_KEY``; ``ollama`` needs ``F2W_EXTRACT_BACKEND=ollama`` (the URL defaults to
    the local daemon). ``requested`` (``"cborg"`` or ``"ollama"``, the job's own choice) overrides
    ``F2W_EXTRACT_BACKEND``; a requested ``ollama`` needs ``OLLAMA_URL`` set explicitly (no localhost default: the
    UI offered the models of that server). Nothing is read from a dotenv file and nothing is contacted here.
    """
    chosen = (requested or env.get(BACKEND_ENV) or "").strip().lower()
    if requested == "ollama":
        url = (env.get(OLLAMA_URL_ENV) or "").strip()
        return {"name": "ollama", "ollama_url": url} if url else None
    if chosen == "ollama":
        return {"name": "ollama", "ollama_url": (env.get(OLLAMA_URL_ENV) or "http://localhost:11434").strip()}
    if chosen in ("", "cborg") and (env.get("CBORG_API_KEY") or "").strip():
        out = {"name": "cborg", "cborg_api_key": env["CBORG_API_KEY"].strip()}
        if (env.get("CBORG_BASE_URL") or "").strip():
            out["cborg_base"] = env["CBORG_BASE_URL"].strip()
        return out
    return None


def require_backend(env: Mapping[str, str], requested: str | None = None, *, purpose: str = "extraction") -> dict[str, str]:
    """:func:`resolve_backend`, or a fail-closed ``unsupported_capability`` error naming what is missing (nothing is contacted)."""
    backend = resolve_backend(env, requested)
    if backend is None and requested == "ollama":
        raise ContractError(ErrorCode.UNSUPPORTED_CAPABILITY,
                            f"Ollama is not configured for {purpose} ({OLLAMA_URL_ENV} is not set on the server)")
    if backend is None and requested == "cborg":
        raise ContractError(ErrorCode.UNSUPPORTED_CAPABILITY,
                            f"CBORG is not configured for {purpose} (CBORG_API_KEY is not set on the server)")
    if backend is None:
        raise ContractError(ErrorCode.UNSUPPORTED_CAPABILITY,
                            f"no LLM backend is configured for {purpose} (set CBORG_API_KEY, or "
                            f"{BACKEND_ENV}=ollama)")
    return backend


#: ``factory(model=, output_file=, schema_path=, backend=<resolve_backend dict>) -> Orchestrator``.
OrchestratorFactory = Callable[..., Any]


#: Character budget of the schema text in an extraction prompt of a user schema, per backend (as in generation).
PROMPT_BUDGETS = {"ollama": BUDGET_OLLAMA, "cborg": BUDGET_CBORG}


def default_orchestrator_factory(*, model: str, output_file: str, schema_path: str, backend: Mapping[str, str],
                                 user_schema: bool = False) -> Any:  # noqa: ANN401  # Any: term_extractor Orchestrator (untyped donor class)
    """Build the real :class:`~app.modules.term_extractor.Orchestrator` (the only place a client is made).

    ``user_schema`` is passed (as ``True``) only for a user-written schema: its descriptions are then sanitized
    before they become prompt text. A shipped schema gets only the relation direction fix
    (``fix_relation_direction``): its prompt renders exactly as before.
    """
    from ..f2w_agent.coordinator import default_workers
    from ..term_extractor import Orchestrator

    kwargs: dict[str, Any] = {"backend": backend["name"], "max_workers": default_workers()}
    for key in ("cborg_base", "cborg_api_key", "ollama_url"):
        if backend.get(key):
            kwargs[key] = backend[key]
    if user_schema:
        kwargs["sanitize_schema_descriptions"] = True
        # The same budgets as schema generation; a shipped schema is never bounded (it renders byte for byte as before).
        kwargs["schema_prompt_budget"] = PROMPT_BUDGETS.get(backend["name"], PROMPT_BUDGETS["cborg"])
    else:  # a shipped schema: a relation stored the wrong way round is swapped at registration (prompt unchanged)
        kwargs["fix_relation_direction"] = True
    return Orchestrator(model=model, output_file=output_file, schema_path=schema_path, **kwargs)


def _paper_passage_stats(orch: Any, name: str) -> dict[str, int]:  # noqa: ANN401  # Any: Orchestrator or a test fake
    """The extractor's passage coverage counts of this run for one paper (empty for an extractor without them)."""
    getter = getattr(getattr(orch, "store", None), "run_passage_stats", None)
    try:
        return {k: int(v) for k, v in (getter() if callable(getter) else {}).get(name, {}).items()}
    except Exception:  # noqa: BLE001 - counters are informative only
        return {}


def _passage_delta(before: Mapping[str, int], after: Mapping[str, int], name: str) -> dict[str, dict[str, int]]:
    """What one paper added to the run's passage counts, keyed for the manifest ``passages`` block."""
    delta = {k: v - int(before.get(k, 0)) for k, v in after.items()}
    return {name: delta} if any(delta.values()) else {}


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _write_json(path: Path, data: object) -> None:
    B._write_json(path, data)  # noqa: SLF001 - the bundle package's atomic writer


class BundleBusy(ContractError):
    """``CONFLICT`` (retryable): another run holds the bundle; ``holder`` is its job id when it recorded one."""

    def __init__(self, holder: str | None) -> None:
        super().__init__(ErrorCode.CONFLICT, "another extraction is running for this KG bundle", retryable=True)
        self.holder = holder


@contextmanager
def bundle_lock(store: B.BundleStore, name: str, holder: str | None = None) -> Iterator[None]:
    """One extraction per bundle: an advisory ``flock`` that dies with the process (a killed worker frees it).

    Args:
        store: The bundle store (the lock file lives under it).
        name: Bundle name.
        holder: Job id written into the lock file, so a refused claimant can tell an earlier run of its own
            job (alive after losing its lease) from a different job.

    Raises:
        BundleBusy: ``CONFLICT`` (retryable) while another run holds the bundle.
    """
    import fcntl

    B.validate_name(name)
    lock_dir = store.root / LOCK_DIRNAME
    lock_dir.mkdir(parents=True, exist_ok=True)
    handle = open(lock_dir / f"{name}.lock", "a+")  # noqa: SIM115, PTH123 - held across the yield
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            try:
                owner = Path(handle.name).read_text().strip() or None
            except OSError:
                owner = None
            raise BundleBusy(owner) from None
        try:
            handle.seek(0)
            handle.truncate()
            handle.write(holder or "")
            handle.flush()
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


class _LiveCounters:
    """What a run publishes while it works: phase and current paper (``job_status``) and KG growth (progress counters).

    Everything goes through the job store (the API process reads the same database), none of it stays in this
    object but the throttle clock. Page events arrive from the extractor's page threads, hence the lock.
    """

    def __init__(self, ctx: StageContext, orch: Any, total: int) -> None:  # noqa: ANN401  # Any: Orchestrator or a test fake
        self.ctx, self.orch, self.total = ctx, orch, total
        self._lock = threading.Lock()
        self._last = 0.0
        self._papers = 0
        self._name = ""
        self._pages_total = 0
        self._pages_done = 0

    def growth(self) -> dict[str, int]:
        """The store's KG growth counters (empty for a store without them)."""
        getter = getattr(self.orch.store, "growth", None)
        try:
            return {k: int(v) for k, v in getter().items()} if callable(getter) else {}
        except Exception:  # noqa: BLE001 - counters are informative only
            return {}

    def phase(self, phase: str, item: str) -> None:
        """Record the phase and the item (a display name) the stage works on now; never raises."""
        try:
            self.ctx.store.set_status(self.ctx.lease, self.ctx.job.job_id, self.ctx.stage, phase, item)
        except Exception:  # noqa: BLE001 - lease lost or shutdown: the run is stopping anyway
            return

    def push(self, *, force: bool = False) -> None:
        """Write the counters (KG growth, pages of the current paper), at most once per ``PROGRESS_INTERVAL``."""
        now = time.monotonic()
        with self._lock:
            if not force and now - self._last < PROGRESS_INTERVAL:
                return
            self._last = now
            counters = {**self.growth(), "paper_pages_done": self._pages_done, "paper_pages_total": self._pages_total}
        try:
            self.ctx.store.update_progress(self.ctx.lease, self.ctx.job.job_id, self.ctx.stage, counters)
        except Exception:  # noqa: BLE001 - lease lost or shutdown: the run is stopping anyway
            return

    def begin_paper(self, name: str) -> int:
        """Start the next paper: log its number, record it as the current one; returns its 1-based number."""
        with self._lock:
            self._papers += 1
            index = self._papers
            self._name, self._pages_total, self._pages_done = name, 0, 0
        logger.info("paper %d of %d: extracting %s", index, self.total, name)
        self.phase("parsing", name)
        self.push(force=True)
        return index

    def end_paper(self) -> dict[str, int]:
        """Publish the counters after a finished paper; returns them."""
        self.push(force=True)
        return self.growth()

    def on_event(self, kind: str, **info: Any) -> None:  # noqa: ANN401  # Any: event fields of Orchestrator.events
        """``Orchestrator.events`` sink: phase changes and page completions of the paper being processed."""
        if kind == "paper_opened":
            self._pages_total = int(info.get("pages", 0))
        elif kind == "paper_chunked":
            self.phase("chunking", self._name)
            logger.info("%s: %d pages split for extraction", self._name, self._pages_total)
            self.phase("extracting", self._name)
        elif kind == "page_done":
            self._pages_done = int(info.get("done", 0))
            self.push()
        elif kind == "paper_merging":
            self.phase("merging into the KG", self._name)
            self.push(force=True)


class LibraryExtractor:
    """Runs ``library_extract`` over a :class:`~app.modules.library.service.LibraryService`.

    Args:
        service: The library catalog and folder (T35).
        store: Bundle store under ``<F2W_WORKDIR>/kgs``.
        env: Startup environment (backend selection); never read from ``os.environ`` implicitly.
        factory: Orchestrator builder (tests inject a fake LLM here); default builds the real one.
        kg: Confirmation checker; default a :class:`KgLibrary` over ``store`` and ``service``.
    """

    def __init__(self, service: LibraryService, store: B.BundleStore, *, env: Mapping[str, str] | None = None,
                 factory: OrchestratorFactory | None = None, kg: KgLibrary | None = None) -> None:
        self.service = service
        self.store = store
        self.env: Mapping[str, str] = dict(os.environ if env is None else env)
        self.factory = factory or default_orchestrator_factory
        self.kg = kg or KgLibrary(store, papers=service)

    # -- inputs ----------------------------------------------------------------------------------

    def parse(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """Validate ``params``; ``INVALID_INPUT`` names the problem (no secret in it)."""
        def text(key: str, *, required: bool = True) -> str | None:
            value = params.get(key)
            if value is None or value == "":
                if required:
                    raise ContractError(ErrorCode.INVALID_INPUT, f"{key} is required")
                return None
            if not isinstance(value, str):
                raise ContractError(ErrorCode.INVALID_INPUT, f"{key} must be a string")
            return value.strip()

        name = B.validate_name(text("bundle"))
        model = text("model") or ""
        schema = text("schema") or ""
        topic = text("topic", required=False)
        backend = text("backend", required=False)
        if backend is not None and backend not in ("cborg", "ollama"):
            raise ContractError(ErrorCode.INVALID_INPUT, "backend must be cborg or ollama")
        parent = text("continue_from", required=False)
        confirmation = text("confirmation") or ""
        papers = params.get("papers")
        if not isinstance(papers, (list, tuple)) or not papers or not all(isinstance(p, str) and p for p in papers):
            raise ContractError(ErrorCode.INVALID_INPUT, "papers must be a non-empty list of paper ids")
        if len(papers) > MAX_PAPERS:
            raise ContractError(ErrorCode.INVALID_INPUT, "too many papers")
        if parent is not None:
            B.validate_name(parent)
        return {"bundle": name, "model": model, "schema": schema, "topic": topic, "backend": backend, "continue_from": parent,
                "confirmation": confirmation, "papers": list(dict.fromkeys(papers))}

    def resolve_papers(self, refs: Sequence[str]) -> list[dict[str, Any]]:
        """Catalog rows for paper ids or relative paths, sorted by relpath; unknown or duplicate names refused."""
        catalog = self.service.catalog
        rows: dict[str, dict[str, Any]] = {}
        for ref in refs:
            row = catalog.paper_by_id(ref) or catalog.paper(ref)
            if row is None:
                raise ContractError(ErrorCode.INVALID_INPUT, "unknown paper in the selection")
            rows[row["relpath"]] = row
        ordered = [rows[k] for k in sorted(rows)]
        names = [Path(r["relpath"]).name for r in ordered]
        if len(set(names)) != len(names):
            raise ContractError(ErrorCode.INVALID_INPUT, "two selected papers share a file name")
        return ordered

    def backend(self, requested: str | None = None) -> dict[str, str]:
        """The configured backend or a fail-closed ``unsupported_capability`` error (nothing was contacted).

        ``requested`` is the job's own choice (``params.backend``); without it the startup environment decides.
        """
        return require_backend(self.env, requested)

    # -- the bundle -------------------------------------------------------------------------------

    def ensure_bundle(self, args: Mapping[str, Any], schema_choice: Mapping[str, Any]) -> B.Bundle:
        """The bundle to extract into: existing (schema locked), a fork of ``continue_from``, or a new one."""
        name, schema_id = args["bundle"], args["schema"]
        if self.store.exists(name):
            bundle = self.store.get(name)
            B.ensure_schema_locked(bundle.manifest, schema_id)
            return bundle
        if args["continue_from"]:
            return self.store.fork(args["continue_from"], name, schema_id=schema_id, topic=args["topic"])
        return self.store.create(name, schema=manifest_block(dict(schema_choice)), topic=args["topic"])

    def _schema_file(self, schema_block: Mapping[str, Any], choice: Mapping[str, Any]) -> str:
        """The schema file to extract with: the repository path of a shipped schema, the stored file of a user schema.

        A user schema's file must still hold the bytes the bundle locked (versions are immutable; this proves it).
        """
        if not is_user_schema_id(schema_block.get("id")):
            return str(schema_block.get("path") or choice["path"])
        stored = self.kg.user_schemas.get(str(schema_block["id"]))
        if schema_block.get("sha256") and schema_block["sha256"] != stored.sha256:
            raise ContractError(ErrorCode.CONFLICT, "the stored schema file no longer matches the one this KG locked",
                                retryable=False)
        return str(self.kg.user_schemas.path_for(stored.id))

    # -- bookkeeping (the shape the coordinator writes) ----------------------------------------------

    @staticmethod
    def _load_processed(bundle: B.Bundle) -> set[str]:
        from ..f2w_agent.coordinator import _load_processed_pdfs

        return _load_processed_pdfs(bundle.file(B.PROCESSED_FILE))

    @staticmethod
    def _load_manifest(bundle: B.Bundle) -> dict[str, Any]:
        from ..f2w_agent.coordinator import _load_extraction_manifest

        return _load_extraction_manifest(bundle.file(B.EXTRACTION_MANIFEST_FILE))

    def record_pdf(self, bundle: B.Bundle, name: str, sha256: str, pages_total: int, pages_with_terms: int) -> None:
        """Mark one PDF processed and fully extracted (same entry shape as ``Coordinator._record_full_extraction``)."""
        from ..f2w_agent.coordinator import _save_extraction_manifest, _save_processed_pdfs

        processed = self._load_processed(bundle)
        processed.add(name)
        _save_processed_pdfs(bundle.file(B.PROCESSED_FILE), processed)
        manifest = self._load_manifest(bundle)
        papers = manifest.setdefault("papers", {})
        now = _now()
        terms_json = str(bundle.file(B.TERMS_FILE))
        entry = dict(papers.get(name) or {})
        entry.update({"filename": name, "pdf_sha256": sha256, "extraction_state": "full", "timestamp": now,
                      "terms_json": terms_json, "processed_pages_total": pages_total,
                      "processed_pages_with_terms": pages_with_terms})
        entry["full"] = {"timestamp": now, "terms_json": terms_json, "processed_pages_total": pages_total,
                         "processed_pages_with_terms": pages_with_terms}
        papers[name] = entry
        _save_extraction_manifest(bundle.file(B.EXTRACTION_MANIFEST_FILE), manifest)

    def _is_recorded(self, bundle: B.Bundle, row: Mapping[str, Any]) -> bool:
        name = Path(row["relpath"]).name
        entry = self._load_manifest(bundle)["papers"].get(name) or {}
        return name in self._load_processed(bundle) and entry.get("pdf_sha256") == row["sha256"]

    # -- the job ----------------------------------------------------------------------------------

    @staticmethod
    def unit_key(row: Mapping[str, Any], schema_block: Mapping[str, Any], model: str) -> str:
        """PDF sha256 plus extractor, schema (id and file hash) and model revision."""
        return ":".join([str(row["sha256"]), EXTRACTOR_REVISION, str(schema_block.get("id")),
                         str(schema_block.get("sha256") or schema_block.get("version") or ""), model])

    def run(self, ctx: StageContext) -> StageResult:
        """The ``library_extract`` stage body (see the module docstring)."""
        args = self.parse(ctx.inputs.params)
        backend = self.backend(args["backend"])
        if backend["name"] == "cborg":
            # Free-model policy (owner decision 2026-11-09): refused before the lock, the bundle or any client.
            from ..model_policy import require_free_cborg_model

            require_free_cborg_model(args["model"], context="library_extract model")
        root = self.service._require_root()  # noqa: SLF001 - one trusted package
        self.service.refresh(max_probe=0)  # hash new and changed files; no probe, no network
        rows = self.resolve_papers(args["papers"])
        choice = self.kg.resolve(args["schema"])
        schema_block = manifest_block(choice)
        self.kg.check_confirmation(args["confirmation"], [r["id"] for r in rows], args["model"], args["schema"])
        try:
            with bundle_lock(self.store, args["bundle"], ctx.job.job_id):
                return self._run_locked(ctx, args, backend, root, rows, choice, schema_block)
        except BundleBusy as exc:
            if exc.holder == ctx.job.job_id:  # an earlier run of this job lost its lease but is still winding down
                raise StageBusy("an earlier run of this job still holds the KG bundle") from exc
            raise
        except CaptureBusy as exc:
            if exc.job_id == ctx.job.job_id:
                raise StageBusy("an earlier run of this job is still capturing logs") from exc
            raise ContractError(ErrorCode.CONFLICT, str(exc), retryable=True) from exc

    def _run_locked(self, ctx: StageContext, args: Mapping[str, Any], backend: Mapping[str, str], root: Path,
                    rows: Sequence[dict[str, Any]], choice: Mapping[str, Any],
                    schema_block: Mapping[str, Any]) -> StageResult:
        from ..graph import kg_update

        model = args["model"]
        bundle = self.ensure_bundle(args, choice)
        schema_block = dict(bundle.manifest["schema"])  # the locked block of an existing bundle wins
        schema_path = self._schema_file(schema_block, choice)
        terms_path = bundle.file(B.TERMS_FILE)
        # A paper already extracted into this bundle with the same bytes and model is not redone.
        same_model = bundle.manifest.get("model") == model
        todo = [r for r in rows if not (same_model and self._is_recorded(bundle, r))]
        skipped = len(rows) - len(todo)
        ctx.log(f"extracting {len(todo)} papers into bundle {bundle.name} with {model} ({skipped} already done)")
        extra: dict[str, Any] = {"user_schema": True} if is_user_schema_id(schema_block.get("id")) else {}
        orch = self.factory(model=model, output_file=str(terms_path), schema_path=schema_path, backend=backend, **extra)
        # The library's own record of each paper (real title, authors, year, DOI from the registry) is the source of truth for
        # the publication metadata; the PDF's Info fields only fill what it lacks.
        records = PublicationRecords(self.service._require_root())  # noqa: SLF001 - one trusted package
        shas = {Path(str(r["relpath"])).name: r.get("sha256") for r in rows}
        orch.known_publications = lambda name: records.for_file(name, shas.get(name))
        refs_doc = paper_references.load(bundle.directory)
        refs_lock = threading.Lock()

        def read_references(path: Path, name: str, sha: str) -> None:
            """The paper's reference list into ``references.json`` (local text only; a failure never fails the paper)."""
            found = self.service.catalog.paper_by_sha(sha)
            row = (self.service.catalog.row(str(found["relpath"])) if found else None) or {}  # with its verification
            verified = row.get("verify_status") == "verified"
            try:
                record = paper_references.paper_record(
                    path, sha256=sha, doi=(row.get("verified_doi") if verified else None) or row.get("doi"),
                    title=(row.get("verified_title") if verified else None) or row.get("title"))
            except Exception:  # noqa: BLE001 - references are an addition: the extraction goes on without them
                logger.warning("%s: the reference list could not be read", name, exc_info=True)
                return
            with refs_lock:
                refs_doc.setdefault("papers", {})[name] = record

        def missing_references(stopping: bool) -> None:
            """Read the reference lists of the bundle's earlier papers that have none yet (skipped on a stop)."""
            if stopping:
                return
            policy = self.service.roots.policy("library")
            for paper in self.store.get(bundle.name).manifest.get("papers") or []:
                name, sha = str(paper.get("name") or ""), paper.get("sha256")
                if not name or not sha or not paper_references.needs_parse(refs_doc, name, sha):
                    continue
                row = self.service.catalog.paper_by_sha(str(sha))
                try:
                    path = policy.require_allowed(root / str(row["relpath"])) if row else None
                except ValueError:
                    path = None
                if path is not None and path.is_file():
                    read_references(path, name, str(sha))

        condensed = getattr(orch, "schema_prompt_condensed", None)
        condensed = condensed() if callable(condensed) else None
        if isinstance(condensed, Mapping):  # a user schema longer than the budget: say so before the first page
            ctx.progress(schema_prompt_full_chars=int(condensed["full_chars"]), schema_prompt_used_chars=int(condensed["used_chars"]),
                         schema_prompt_budget=int(condensed["budget"]))
            ctx.log(f"warning: the schema prompt is condensed ({condensed['full_chars']} characters in full, "
                    f"{condensed['used_chars']} sent, budget {condensed['budget']}); the model sees class names, first "
                    "sentences and relation domains only", "warning")
        else:
            condensed = None

        def lost() -> bool:
            """Whether this run no longer owns the job (lease lost, stop requested, shutdown): stop calling the LLM."""
            try:
                ctx.guard()
            except Exception:  # noqa: BLE001 - any refusal means: stop now
                return True
            return False

        # Writes stop at once for a run another owner took over (a lapsed-but-untaken lease keeps writing): the
        # page threads of a stale run may be mid-call, and nothing they produce may reach the shared bundle.
        orch.store.write_fence = lambda: ctx.store.lease_superseded(ctx.lease)
        orch.cancel_check = lost  # a stale or stopped run must not keep spending LLM calls on its pages
        by_id = {r["id"]: r for r in todo}
        counts = {"extracted": 0, "pages": 0, "pages_with_terms": 0}
        live = _LiveCounters(ctx, orch, len(todo))
        orch.events = live.on_event  # per-page progress and phase from the extractor's page threads

        def units(_sc: StageContext) -> list[WorkUnit]:
            return [WorkUnit(unit_id=r["id"], unit_key=self.unit_key(r, schema_block, model), payload=r["id"])
                    for r in todo]

        def process(_sc: StageContext, unit: WorkUnit) -> Mapping[str, Any]:
            """One paper with a numbered log line, live phase and counters, and a plain-words failure."""
            name = Path(str(by_id[unit.payload]["relpath"])).name
            index = live.begin_paper(name)
            try:
                outcome = process_paper(_sc, unit, name)
            except (JobStopped, JobInterrupted, LeaseLost, StagePause, RestartStages, QuarantineStage, PaperFailed):
                raise
            except ContractError as exc:
                if exc.code in (ErrorCode.BUDGET_EXHAUSTED, ErrorCode.DENIED) or isinstance(exc, CborgIpNotAuthorized):
                    raise
                logger.warning("paper %d of %d: %s failed: %s: %s", index, len(todo), name, exc.code.value, exc)
                raise PaperFailed(name, f"{exc.code.value}: {exc}") from exc
            except Exception as exc:  # noqa: BLE001 - one bad paper must not stop the others
                logger.warning("paper %d of %d: %s failed (%s)", index, len(todo), name, type(exc).__name__)
                raise PaperFailed(name, type(exc).__name__) from exc
            growth = live.end_paper()
            logger.info("paper %d of %d done: %s, %d pages, %d new and %d merged entities so far", index, len(todo), name,
                        outcome["pages"], growth.get("entities_new", 0), growth.get("entities_merged", 0))
            return outcome

        def process_paper(_sc: StageContext, unit: WorkUnit, name: str) -> Mapping[str, Any]:
            refused = getattr(orch, "refusal", None)
            if refused is not None:  # CBORG refused this network address: terminal, the next paper would be refused too
                raise refused
            row = by_id[unit.payload]
            rel = str(row["relpath"])
            path = self.service.roots.policy("library").require_allowed(root / rel)
            sha = sha256_file(path)  # the bytes read now, not the catalog's earlier hash
            before = dict(orch.store.metadata)
            passages_before = _paper_passage_stats(orch, name)
            with_terms = int(orch.process_pdf(str(path)) or 0)
            refused = getattr(orch, "refusal", None)
            if refused is not None:  # the pages were not read by the model: say why, do not call the PDF unreadable
                raise refused
            pages = int(orch.store.metadata.get("processed_pages_total", 0)) - int(before.get("processed_pages_total", 0))
            _sc.store.check_lease(_sc.lease)  # a run that lost its lease while the PDF was in flight must not record it as done
            if pages <= 0:
                logger.warning("%s: the PDF could not be read", name)
                raise PaperFailed(name, "the PDF could not be read")
            passage_delta = _passage_delta(passages_before, _paper_passage_stats(orch, name), name)
            self.record_pdf(bundle, Path(rel).name, sha, pages, with_terms)
            read_references(path, Path(rel).name, sha)
            # Per-PDF manifest entry now, not only at the end: a failed, hung or fenced-out run keeps its finished papers.
            self.store.record_extraction(
                bundle.name, schema_id=str(schema_block["id"]), model=model, backend=backend["name"],
                papers=[B.PaperRef(Path(rel).name, str(row["sha256"]), pages)],
                passages=passage_delta)
            counts["extracted"] += 1
            counts["pages"] += pages
            counts["pages_with_terms"] += with_terms
            return {"relpath": rel, "sha256": sha, "pages": pages, "pages_with_terms": with_terms,
                    **({"passages": passage_delta[name]} if name in passage_delta else {})}

        def finalize(stopping: bool = False) -> int:
            """Importance, terms, references, KG and manifest for what is finished (also after a cancel)."""
            live.phase("merging into the KG", bundle.name)
            logger.info("merging the extracted terms into the KG of bundle %s", bundle.name)
            orch.store.assign_importance()
            orch.store.save()
            missing_references(stopping)
            with refs_lock:
                paper_references.resolve(refs_doc, self.service.catalog.dois())
                paper_references.save(bundle.directory, refs_doc)
            kg_update.rebuild_kg(str(terms_path), str(bundle.file(B.KG_FILE)))
            done = [r for r in rows if self._is_recorded(bundle, r)]
            updated = self.store.record_extraction(
                bundle.name, schema_id=str(schema_block["id"]), model=model, backend=backend["name"],
                papers=[B.PaperRef(Path(r["relpath"]).name, r["sha256"], int(r["pages"]) if r.get("pages") else None)
                        for r in done])
            names = [str(p.get("name")) for p in updated.manifest.get("papers") or [] if p.get("name")]
            block = paper_references.coverage(refs_doc, names)
            self.store.record_references(bundle.name, block)
            ctx.progress(papers_with_references=int(block["papers_with_references"]),
                         references_found=int(block["references"]))
            ctx.log(f"references: {block['papers_with_references']} of {block['papers']} papers have a reference list, "
                    f"{block['references']} references ({block['with_doi']} with a DOI, {block['in_bundle'] + block['in_library']}"
                    f" in the library)")
            return len(done)

        with capture_job_logs(ctx, CAPTURED_LOGGERS):  # CaptureBusy: surfaced by run() as a retryable conflict
            try:
                result = chunked_stage(units, process)(ctx)
            except (JobStopped, JobInterrupted, CborgIpNotAuthorized):
                finalize(stopping=True)  # what finished before the stop is kept
                raise
            finalized = finalize()
        ctx.log(f"extraction finished: {len(rows) - len(result.incomplete)} of {len(rows)} papers in bundle "
                f"{bundle.name}, {len(result.incomplete)} failed")
        live.phase("finished", "")
        return StageResult(progress={**dict(result.progress), **counts, **live.growth(), "skipped": skipped,
                                     "papers_in_bundle": finalized,
                                     **({"schema_prompt_full_chars": int(condensed["full_chars"]),
                                         "schema_prompt_used_chars": int(condensed["used_chars"]),
                                         "schema_prompt_budget": int(condensed["budget"])} if condensed else {})},
                           data={"bundle": bundle.name, "model": model, "failed": len(result.incomplete)},
                           incomplete=result.incomplete)


__all__ = ("BACKEND_ENV", "CAPTURED_LOGGERS", "BundleBusy", "EXTRACTOR_REVISION", "LibraryExtractor", "PaperFailed", "bundle_lock",
           "default_orchestrator_factory", "resolve_backend")
