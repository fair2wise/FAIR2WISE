"""Public F2W SDK: ``f2w.public`` (``app.public`` in a checkout). See docs/migration/public_api_spec.md.

Thin facades over :class:`~app.modules.application.F2WApplication` (T03). Only
the methods that exist today are implemented:

- :meth:`F2WClient.answer_from_knowledge` (and ``_sync``): the existing QA path,
  bypassing planning;
- :meth:`F2WClient.summarize_paper_terms`: the T19B deterministic paper summary
  (``lit_summarize_extracted_terms``), run through an authorizing executor;
- :meth:`LiteratureAgent.delegate`: a delegated literature task through the
  LangGraph supervisor;
- :meth:`F2WClient.submit_ingest`, :meth:`~F2WClient.get_job`, :meth:`~F2WClient.cancel_job`,
  :meth:`~F2WClient.plan_publication` and :meth:`~F2WClient.approve_plan`: forwarded unchanged
  to the shared :class:`~app.api.operations.F2WOperations` service the ``/v1`` routes call, so
  the same authorization applies as over HTTP (C2). They need ``operations=`` at construction;
- :meth:`F2WClient.graph_statistics`, :meth:`~F2WClient.compare_graphs`,
  :meth:`~F2WClient.paper_subgraph`, :meth:`~F2WClient.recent_entities`,
  :meth:`~F2WClient.audit_corpus`, :meth:`~F2WClient.run_knowledge_operation`,
  :meth:`~F2WClient.submit_knowledge_operation`, :meth:`~F2WClient.knowledge_job_result` and
  :meth:`~F2WClient.knowledge_catalog`
  (T19E): the five T19C Knowledge Operations, forwarded unchanged to the same
  ``F2WOperations`` (``/v1/operations/...``); the typed result is the agent Tool's;
- :meth:`F2WClient.cost_control`, :meth:`~F2WClient.set_cost_control`, :meth:`~F2WClient.bulk_review`,
  :meth:`~F2WClient.vocabulary_quality`, :meth:`~F2WClient.figure_scales`,
  :meth:`~F2WClient.figure_scale`, :meth:`~F2WClient.record_figure_scale` (T31) and
  :meth:`~F2WClient.folder_roots`, :meth:`~F2WClient.list_folder`, :meth:`~F2WClient.folder_index`
  (T32, ``:local`` only): forwarded unchanged to the same ``F2WOperations`` as the matching
  ``/v1`` routes;
- :meth:`F2WClient.search_literature`, :meth:`~F2WClient.resolve_work`,
  :meth:`~F2WClient.read_paper` and :meth:`~F2WClient.read_section` (T15 over T05): the
  ``lit_*`` tools of the application's ``LiteratureToolset`` run through the same
  authorizing executor the supervisor uses (capability, schema and deadline checks first;
  refusals come back as failed ``ToolResult``). They need ``literature=`` at construction;
- :meth:`F2WClient.get_evidence` and :meth:`~F2WClient.evidence_bundle` (T15 over T06): candidate
  evidence records of the application's evidence source, read with the T19C read capability
  (``chat.ask``); the bundle is the read-only :class:`~app.modules.evidence.bundle.LiteratureEvidenceBundle`.
  They need ``evidence=`` at construction;
- :meth:`F2WClient.publish_plan` (T15 over T10): hands an existing approval to the publication job
  (``F2WOperations.apply_approval``); the import runs in the job and its receipt is read from
  ``job_view``;
- :meth:`F2WClient.query_knowledge` and :meth:`~F2WClient.trace_provenance` (v0.1.4): a model-free lexical lookup
  over the client's JSON knowledge graphs, and the evidence or graph provenance of one record. They need a graph
  lookup (``make_client(graph_source="json", ...)`` or ``F2WClient(..., graph_lookup=...)``); without one they
  return an ``unavailable`` result.

Results of the literature and evidence methods are agent-private typed results (D19): a
consumer showing them to a person first passes them through :meth:`F2WClient.disclose`, the
same ``project_api_response`` projection the ``/v1`` routes apply.

:func:`make_client` (forge embedding, v0.1.4; docs/public-api.md) builds everything above from a host's
LangChain chat model and returns an :class:`EmbeddedClient` whose methods need no request context and
return ``ToolResult`` (never raise for a refusal). Every model call on that path goes through the injected model.

Importing this module reads no environment or ``.env`` file, builds no
registry, model or client, and imports no torch, FAISS, Docling, pypdfium2, OpenAI or
LangGraph code. Construction opens no network connection.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast, overload
import uuid

from .modules.application import DelegatedOutcome, F2WApplication
from .modules.contracts import RequestContext, ToolResult
from .modules.contracts.errors import BudgetExhausted
from .modules.contracts.json_types import JsonValue
from .modules.embedded import contract_status, envelope
from .modules.security.authorization import DeploymentSettings

if TYPE_CHECKING:  # the operations service is imported only by callers that pass one
    from datetime import datetime

    from .api.operations import F2WOperations
    from .modules.agent_runtime.chat_model import ChatModel
    from .modules.agent_runtime.executor import ToolExecutor
    from .modules.contracts.changes import ApprovalRecord, ChangePlan
    from .modules.contracts.evidence import EvidenceRef
    from .modules.contracts.jobs import JobHandle
    from .modules.embedded import GraphLookup, GraphSource
    from .modules.evidence.bundle import EvidenceSource, LiteratureEvidenceBundle
    from .modules.jobs.keys import OperationInputs
    from .modules.literature.reading import PaperReader
    from .modules.operations.papers import PaperSummaryTool
    from .modules.runtime_bridge.qa_tool import ReadOutcome
    from .modules.security.tiled_identity import TiledCredential

__all__ = (
    "BudgetExhausted",
    "EmbeddedClient",
    "EmbeddedLiteratureAgent",
    "F2WClient",
    "LiteratureAgent",
    "ToolResult",
    "contract_status",
    "create_literature_agent",
    "envelope",
    "make_client",
)


#: The graph lookup :meth:`F2WClient.query_knowledge` and :meth:`F2WClient.trace_provenance` need.
_NO_GRAPH = ("no knowledge graph is configured for this client; build it with make_client(graph_source='json', "
             "graph_paths=[...]) or F2WClient(..., graph_lookup=GraphLookup([...]))")


class F2WClient:
    """In-process F2W client over one :class:`F2WApplication`.

    Build it with :meth:`from_settings` (it then owns the application and closes
    it) or wrap an existing application. Two clients share no registry, executor,
    ledger or checkpointer.

    ``operations`` is the deployment's shared :class:`~app.api.operations.F2WOperations`
    (the object the ``/v1`` routes call). The job and publication methods forward to it;
    without it they raise ``ContractError(UNSUPPORTED_CAPABILITY)``. Likewise the literature
    methods need the application's ``literature`` toolset and the evidence methods its
    ``evidence`` source (``F2WClient.from_settings(..., literature=..., evidence=...)``).
    """

    def __init__(self, application: F2WApplication, *, owns_application: bool = False,
                 operations: F2WOperations | None = None, graph_lookup: GraphLookup | None = None) -> None:
        """Wrap ``application``; ``owns_application`` makes :meth:`close` close it.

        ``graph_lookup`` (a :class:`~app.modules.embedded.GraphLookup`) backs :meth:`query_knowledge` and the graph
        side of :meth:`trace_provenance`.

        Raises:
            TypeError: If ``application`` is not an ``F2WApplication``.
            ValueError: If ``operations`` is bound to different ``DeploymentSettings``.
        """
        if not isinstance(application, F2WApplication):
            raise TypeError("application must be an F2WApplication")
        if operations is not None and operations.settings != application.settings:
            raise ValueError("operations and application must share the same DeploymentSettings")
        self._app = application
        self._owns = owns_application
        self._ops = operations
        self._graphs = graph_lookup
        self._summary: Any | None = None  # (executor, tool), built on first use
        self._projector: Any | None = None  # DisclosureProjector, built on first use

    @classmethod
    def from_settings(
        cls,
        settings: DeploymentSettings,
        *,
        retrieval: object,
        chat_model: ChatModel | None = None,
        checkpointer: object = None,
        operations: F2WOperations | None = None,
        **options: Any,  # noqa: ANN401  # Any: forwarded verbatim to F2WApplication
    ) -> F2WClient:
        """Build a client from explicit settings (no ``.env`` or environment read).

        Args:
            settings: Validated startup ``DeploymentSettings``.
            retrieval: The retrieval service (``runtime_bridge.retrieval.LegacyRetrievalService``).
            chat_model: Optional LangChain chat model for delegated tasks.
            checkpointer: Optional LangGraph checkpointer for delegated threads.
            operations: Optional shared ``F2WOperations`` for the job and publication methods.
            **options: Further ``F2WApplication`` keyword arguments (``literature``, ``evidence``,
                ``knowledge``, limits, admission, ...).
        """
        app = F2WApplication(settings=settings, retrieval=retrieval, chat_model=chat_model,
                             checkpointer=checkpointer, **options)
        return cls(app, owns_application=True, operations=operations)

    @property
    def application(self) -> F2WApplication:
        """The wrapped application service."""
        return self._app

    @property
    def operations(self) -> F2WOperations | None:
        """The shared operations service, or ``None`` when none was given."""
        return self._ops

    def _operations(self, method: str) -> F2WOperations:
        if self._ops is None:
            from .modules.contracts.errors import ContractError, ErrorCode

            raise ContractError(ErrorCode.UNSUPPORTED_CAPABILITY,
                                f"F2WClient.{method} needs the deployment's F2WOperations "
                                "(F2WClient(..., operations=...))")
        return self._ops

    # -- lifecycle -------------------------------------------------------------------

    def close(self) -> None:
        """Close the application if this client built it."""
        if self._owns:
            self._app.close()

    def __enter__(self) -> F2WClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- request context ---------------------------------------------------------------

    def context_for(self, credential: TiledCredential | str | None = None, **kw: Any,  # noqa: ANN401  # Any: forwarded verbatim to F2WApplication.context
                    ) -> RequestContext:
        """Resolve a request context with the profile rules (local-operator on ``:local``)."""
        return self._app.context(credential, **kw)

    # -- implemented methods ---------------------------------------------------------------

    async def answer_from_knowledge(self, ctx: RequestContext, question: str,
                                    **kw: Any) -> ReadOutcome:  # noqa: ANN401  # Any: forwarded verbatim to F2WApplication.answer_from_knowledge
        """Existing F2W QA answer (``ReadOutcome``; ``.to_legacy()`` gives the legacy verdict)."""
        return await self._app.answer_from_knowledge(ctx, question, **kw)

    def answer_from_knowledge_sync(self, ctx: RequestContext, question: str,
                                   **kw: Any) -> ReadOutcome:  # noqa: ANN401  # Any: forwarded verbatim to F2WApplication.answer_from_knowledge_sync
        """Synchronous :meth:`answer_from_knowledge`; raises inside a running event loop."""
        return self._app.answer_from_knowledge_sync(ctx, question, **kw)

    def _summary_executor(self) -> tuple[ToolExecutor, PaperSummaryTool]:
        if self._summary is None:
            from .modules.agent_runtime.executor import ToolExecutor
            from .modules.operations.papers import PaperSummaryTool
            from .modules.tools.bootstrap import build_registry

            tool = PaperSummaryTool()
            registry = build_registry(None, include=(), extra=[tool.registration()],
                                      name=f"{self._app.registry.name}-summary")
            app = self._app
            executor = ToolExecutor(registry, event_sink=app.event_sink, admission=app.admission,
                                    limits=getattr(app, "direct_limits", app.limits), clock=app.clock)
            self._summary = (executor, tool)
        return self._summary

    async def summarize_paper_terms(
        self,
        ctx: RequestContext,
        scope: object,
        *,
        max_terms: int | None = None,
        query: str = "",
        missing_topics: Sequence[str] | None = None,
        relevant_node_names: Sequence[str] | None = None,
    ) -> ToolResult:
        """Deterministic summary of one extracted paper (T19B ``lit_summarize_extracted_terms``).

        ``scope`` is an ``operations.papers.PaperScope`` chosen by trusted caller code; it is
        pinned for this call and never exposed as a model argument. Capability, schema and
        bound checks run first; refusals come back as a failed ``ToolResult``.
        """
        from .modules.operations.papers import TOOL_NAME, PaperScope, pinned_paper_scope

        if not isinstance(scope, PaperScope):
            raise TypeError("scope must be an operations.papers.PaperScope")
        args: dict[str, Any] = {}
        if max_terms is not None:
            args["max_terms"] = max_terms
        if query:
            args["query"] = query
        if missing_topics is not None:
            args["missing_topics"] = list(missing_topics)
        if relevant_node_names is not None:
            args["relevant_node_names"] = list(relevant_node_names)
        executor, tool = self._summary_executor()
        with pinned_paper_scope(scope):
            result = await executor.aexecute(ctx, TOOL_NAME, args)
        tool.ledger.pop(result.provenance_id)  # the client returns the typed result only
        return result

    # -- jobs and publication: forwarded to the shared F2WOperations (same policy as /v1) -----

    def submit_ingest(self, ctx: RequestContext, request: OperationInputs | Mapping[str, Any]) -> JobHandle:
        """Submit an ``ingest`` job (``F2WOperations.submit_job``; ``POST /v1/jobs`` with kind ``ingest``).

        ``request`` is an ``OperationInputs`` or its dict form. Returns the ``JobHandle``.
        """
        return self._operations("submit_ingest").submit_job(ctx, "ingest", request)

    def get_job(self, ctx: RequestContext, job_id: str) -> JobHandle:
        """The job's ``JobHandle`` (``F2WOperations.get_job``; ``GET /v1/jobs/{id}``)."""
        return self._operations("get_job").get_job(ctx, job_id)

    def cancel_job(self, ctx: RequestContext, job_id: str) -> JobHandle:
        """Cancel the job (``F2WOperations.cancel_job``; ``POST /v1/jobs/{id}/cancel``)."""
        return self._operations("cancel_job").cancel_job(ctx, job_id)

    def plan_publication(self, ctx: RequestContext, snapshot_id: str, target: str) -> JobHandle:
        """Submit a publication job that plans ``snapshot_id`` for ``target`` (H5 gate applies).

        Forwards to ``F2WOperations.submit_publication`` (``POST /v1/publications``) and returns
        its ``JobHandle``. The job computes the ``ChangePlan``; read it with
        ``client.operations.current_plan(ctx, job_id)`` once the job awaits review.
        """
        return self._operations("plan_publication").submit_publication(ctx, snapshot_id, target)

    def approve_plan(self, ctx: RequestContext, plan: ChangePlan | str, *, job_id: str,
                     approver_credential: TiledCredential | None = None,
                     expires_at: datetime | None = None) -> dict[str, Any]:
        """Approve the publication job's current plan (``F2WOperations.approve_publication``).

        ``plan`` is the ``ChangePlan`` the reviewer was shown, or its ``plan_sha256``; another
        current plan is ``STALE_APPROVAL``. On ALS ``approver_credential`` is the approver's own
        Tiled credential (fresh role check). Returns ``{"approval": ..., "job": ...}`` exactly
        like ``POST /v1/publications/{job_id}/approval``.
        """
        plan_sha256 = plan if isinstance(plan, str) else plan.plan_sha256
        return self._operations("approve_plan").approve_publication(
            ctx, job_id, plan_sha256, approver_credential=approver_credential, expires_at=expires_at)

    # -- knowledge operations (T19E): forwarded to the shared F2WOperations (same policy as /v1) -----

    def knowledge_catalog(self, ctx: RequestContext) -> dict[str, Any]:
        """The operations, graph ids and corpus names the caller may run (``F2WOperations.knowledge_catalog``).

        ``{"operations": [{name, version, description}], "graphs": [...], "corpora": [...]}``; graphs and
        corpora outside a non-empty scope are left out. Same as the CLI ``ops list``; no ``/v1`` route yet.
        """
        return self._operations("knowledge_catalog").knowledge_catalog(ctx)

    def run_knowledge_operation(self, ctx: RequestContext, operation: str, args: Mapping[str, Any]) -> ToolResult:
        """Run one T19C operation by Tool name (``F2WOperations.run_knowledge_operation``).

        Returns the bounded ``ToolResult`` the agent Tool returns: ``status`` ``ok`` for a complete
        scan, ``partial`` for a stopped one; refusals raise ``ContractError``.
        """
        return self._operations("run_knowledge_operation").run_knowledge_operation(ctx, operation, args)

    def graph_statistics(self, ctx: RequestContext, graph_id: str) -> ToolResult:
        """``kg_compute_statistics`` (``GET /v1/operations/statistics``)."""
        return self._operations("graph_statistics").graph_statistics(ctx, graph_id)

    def compare_graphs(self, ctx: RequestContext, graph_ids: Sequence[str]) -> ToolResult:
        """``kg_compare_snapshots`` (``GET /v1/operations/compare``)."""
        return self._operations("compare_graphs").compare_graphs(ctx, graph_ids)

    def paper_subgraph(self, ctx: RequestContext, graph_id: str, paper: str, *, max_nodes: int | None = None,
                       max_edges: int | None = None) -> ToolResult:
        """``kg_paper_subgraph`` (``GET /v1/operations/paper-subgraph``)."""
        return self._operations("paper_subgraph").paper_subgraph(ctx, graph_id, paper, max_nodes=max_nodes,
                                                                 max_edges=max_edges)

    def recent_entities(self, ctx: RequestContext, graph_id: str, *, since: str | None = None,
                        limit: int | None = None) -> ToolResult:
        """``kg_recent_entities`` (``GET /v1/operations/recent``; Tiled graphs only)."""
        return self._operations("recent_entities").recent_entities(ctx, graph_id, since=since, limit=limit)

    def audit_corpus(self, ctx: RequestContext, corpus: str, *, sections: Sequence[str] | None = None
                     ) -> ToolResult:
        """``curate_audit_corpus`` (``GET /v1/operations/corpus-audit``)."""
        return self._operations("audit_corpus").audit_corpus(ctx, corpus, sections=sections)

    def submit_knowledge_operation(self, ctx: RequestContext, operation: str, args: Mapping[str, Any], *,
                                   corpus_scope: Sequence[str] | None = None) -> JobHandle:
        """Submit a ``knowledge_operation`` job (``POST /v1/operations/jobs``; ``ops.run``). Returns the handle."""
        return self._operations("submit_knowledge_operation").submit_knowledge_operation(
            ctx, operation, args, corpus_scope=corpus_scope)

    def knowledge_job_result(self, ctx: RequestContext, job_id: str) -> dict[str, Any]:
        """Handle and bounded report of a ``knowledge_operation`` job (``GET /v1/operations/jobs/{id}``)."""
        return self._operations("knowledge_job_result").knowledge_job_result(ctx, job_id)

    # -- T31/T32: cost control, bulk review, vocabulary quality, figure scales, folders (same policy as /v1) --

    def cost_control(self, ctx: RequestContext) -> dict[str, Any]:
        """The remote-cost switch and cap with the ledger spend (``GET /v1/curation/cost-control``)."""
        return self._operations("cost_control").cost_control(ctx)

    def set_cost_control(self, ctx: RequestContext, *, enabled: bool, budget_cap_usd: float | None) -> dict[str, Any]:
        """Set the remote-cost switch and cap (``PUT /v1/curation/cost-control``; human, audited)."""
        return self._operations("set_cost_control").set_cost_control(ctx, enabled=enabled,
                                                                     budget_cap_usd=budget_cap_usd)

    def bulk_review(self, ctx: RequestContext, decisions: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        """Review several cases at once (``POST /v1/curation/cases/bulk-review``); one result per case."""
        return self._operations("bulk_review").bulk_review(ctx, decisions)

    def vocabulary_quality(self, ctx: RequestContext, *, limit: int = 30) -> dict[str, Any]:
        """Newest-first vocabulary-quality snapshots (``GET /v1/vocabulary/quality``)."""
        return self._operations("vocabulary_quality").vocabulary_quality(ctx, limit=limit)

    def figure_scales(self, ctx: RequestContext, *, corpus: str | None = None, work_id: str | None = None,
                      figure_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        """Human-read figure-scale records in the caller's scope (``GET /v1/figures/scales``)."""
        return self._operations("figure_scales").list_figure_scales(ctx, corpus=corpus, work_id=work_id,
                                                                    figure_id=figure_id, limit=limit)

    def figure_scale(self, ctx: RequestContext, record_id: str) -> dict[str, Any]:
        """One figure-scale record (``GET /v1/figures/scales/{id}``)."""
        return self._operations("figure_scale").get_figure_scale(ctx, record_id)

    def record_figure_scale(self, ctx: RequestContext, **fields: Any,  # noqa: ANN401  # Any: forwarded verbatim to F2WOperations.record_figure_scale
                            ) -> dict[str, Any]:
        """Record a human-read scale (``POST /v1/figures/scales``; human, ``curation.approve``, audited).

        ``fields`` are those of ``F2WOperations.record_figure_scale``: ``corpus``, ``work_id``,
        ``figure_id``, ``panel_index``, ``nm_per_px`` and the optional bar lengths, source and note.
        """
        return self._operations("record_figure_scale").record_figure_scale(ctx, **fields)

    def folder_roots(self, ctx: RequestContext) -> dict[str, Any]:
        """The configured folder root labels (``GET /v1/folders/roots``; ``:local`` only)."""
        return self._operations("folder_roots").folder_roots(ctx)

    def list_folder(self, ctx: RequestContext, root: str, path: str | None = None, *, limit: int = 1000) -> dict[str, Any]:
        """Entries of one folder under a configured root (``GET /v1/folders/list``; ``:local`` only)."""
        return self._operations("list_folder").list_folder(ctx, root, path, limit=limit)

    def folder_index(self, ctx: RequestContext, root: str, path: str | None = None, *, limit: int = 500) -> dict[str, Any]:
        """Bounded document inventory under one folder (``GET /v1/folders/index``; ``:local`` only)."""
        return self._operations("folder_index").folder_index(ctx, root, path, limit=limit)

    # -- literature (T15 over the T05 lit_* tools, through the application's executor) ----------------

    def _literature_tool(self, method: str, name: str) -> str:
        if self._app.literature is None or name not in self._app.registry:
            from .modules.contracts.errors import ContractError, ErrorCode

            raise ContractError(ErrorCode.UNSUPPORTED_CAPABILITY,
                                f"F2WClient.{method} needs the deployment's LiteratureToolset "
                                "(F2WClient.from_settings(..., literature=...))")
        return name

    def _run_tool(self, ctx: RequestContext, name: str, args: Mapping[str, Any]) -> ToolResult:
        """Run one registered tool through this application's authorizing executor (blocking)."""
        return self._app.executor.execute(ctx, name, dict(args))

    def search_literature(self, ctx: RequestContext, query: str, limit: int = 20, *, technique: str = "",
                          material: str = "", year_from: int | None = None, year_to: int | None = None,
                          ) -> ToolResult:
        """``lit_search_papers``: external candidates (DOIs), never ingested Works, never evidence.

        ``limit`` above the tool's bound (25) is refused as ``INVALID``; ``EMPTY`` means the provider
        answered with nothing, ``UNAVAILABLE`` that it could not answer (``retryable``).
        """
        name = self._literature_tool("search_literature", "lit_search_papers")
        args: dict[str, Any] = {"query": query, "max_results": limit}
        if technique:
            args["technique"] = technique
        if material:
            args["material"] = material
        if year_from is not None:
            args["year_from"] = year_from
        if year_to is not None:
            args["year_to"] = year_to
        return self._run_tool(ctx, name, args)

    def resolve_work(self, ctx: RequestContext, identifier: str) -> ToolResult:
        """Resolve a DOI or arXiv identifier to its OpenAlex work record (``lit_get_papers_by_doi``).

        ``identifier`` may be a bare DOI, a ``doi:``/``https://doi.org/`` form, ``arXiv:<id>`` or an
        arXiv URL (resolved through its DataCite DOI ``10.48550/arXiv.<id>``). ``EMPTY`` means the
        provider knows no such work; ``INVALID`` an unrecognised identifier. OpenAlex ``W`` ids and
        titles are not resolvable through the ``lit_*`` tools (use :meth:`search_literature`).
        """
        from .modules.literature.identifiers import UnrecognisedIdentifier, classify_identifier
        from .modules.literature.legacy import doi_key, doi_only

        name = self._literature_tool("resolve_work", "lit_get_papers_by_doi")
        if doi_key(identifier):  # the reader's DOI rule (``10.<prefix>/<suffix>``, URL or ``doi:`` forms)
            parsed = {"kind": "doi", "value": doi_only(identifier)}
        else:
            try:
                parsed = classify_identifier(identifier)
            except UnrecognisedIdentifier:
                parsed = {"kind": "unknown", "value": identifier}
        if parsed["kind"] == "doi":
            doi = parsed["value"]
        elif parsed["kind"] == "arxiv":
            doi = f"10.48550/arXiv.{parsed['value']}"
        else:
            from .modules.contracts.errors import ErrorCode
            from .modules.contracts.tools import ToolStatus

            reason = ("OpenAlex work ids are not resolvable through the lit_* tools"
                      if parsed["kind"] == "openalex" else "not a DOI or arXiv identifier")
            return ToolResult(tool=name, status=ToolStatus.INVALID, error_code=ErrorCode.INVALID_INPUT,
                              warnings=(f"{reason}; pass a DOI or use search_literature",))
        return self._run_tool(ctx, name, {"dois": doi})

    def read_paper(self, ctx: RequestContext, work_id: str) -> ToolResult:
        """``lit_read_paper``: section names and counts of a paper by DOI, never text.

        The read needs the toolset's trusted source-access scope (``DENIED`` without one) and
        acquisition needs ``ingest.acquire``. The result is agent-private (D19): pass it through
        :meth:`disclose` before showing it to a person.
        """
        return self._run_tool(ctx, self._literature_tool("read_paper", "lit_read_paper"), {"doi": work_id})

    def read_section(self, ctx: RequestContext, work_id: str, section: str) -> ToolResult:
        """``lit_read_paper_section``: one bounded section with its page and ``source_version`` locator.

        ``NOT_FOUND`` carries ``available_sections``. Agent-private (D19), as :meth:`read_paper`.
        """
        return self._run_tool(ctx, self._literature_tool("read_section", "lit_read_paper_section"),
                              {"doi": work_id, "section": section})

    # -- evidence (T15 over the T06 candidate records) ------------------------------------------------

    def _evidence_source(self, method: str) -> EvidenceSource:
        source = self._app.evidence
        if source is None or not hasattr(source, "evidence") or not hasattr(source, "quantities"):
            from .modules.contracts.errors import ContractError, ErrorCode

            raise ContractError(ErrorCode.UNSUPPORTED_CAPABILITY,
                                f"F2WClient.{method} needs the deployment's candidate evidence source "
                                "(F2WClient.from_settings(..., evidence=InMemoryEvidenceSink-like))")
        return source

    def get_evidence(self, ctx: RequestContext, evidence_ids: Sequence[str]) -> ToolResult:
        """The ``EvidenceRef`` of each candidate evidence id (T19C read capability ``chat.ask``).

        ``OK`` when every id is known, ``PARTIAL`` when some are missing (named in ``warnings`` and
        ``data["missing"]``), ``EMPTY`` when none is. ``evidence`` holds the refs in request order;
        ``data["records"]`` the full candidate records. Quotes inside are agent-private (D19).
        """
        from .modules.contracts.tools import ToolStatus
        from .modules.security.authorization import require

        source = self._evidence_source("get_evidence")
        require(ctx, "chat.ask")
        wanted = [str(e) for e in evidence_ids]
        found = [source.evidence[e] for e in wanted if e in source.evidence]
        missing = [e for e in wanted if e not in source.evidence]
        tool = "evidence_lookup"
        if not found:
            return ToolResult(tool=tool, status=ToolStatus.EMPTY,
                              warnings=tuple(f"unknown evidence id {e}" for e in missing))
        return ToolResult(
            tool=tool, status=ToolStatus.PARTIAL if missing else ToolStatus.OK,
            data={"requested": len(wanted), "found": len(found), "missing": missing,
                  "records": [r.to_dict() for r in found], "status": "candidate"},
            evidence=tuple(r.ref for r in found),
            warnings=tuple(f"unknown evidence id {e}" for e in missing),
        )

    def evidence_bundle(self, ctx: RequestContext, work_id: str, *, include_quotes: bool = False) -> LiteratureEvidenceBundle:
        """The read-only literature-evidence bundle of one Work (T15).

        Returns a :class:`~app.modules.evidence.bundle.LiteratureEvidenceBundle` (JSON through
        ``to_json``/``from_json``): source version and checksum, reported quantities with raw and
        normalized units, evidence ids with locators, and caveats. Quotes are included only with
        ``include_quotes=True`` and stay agent-private (D19). An unknown Work gives an empty bundle
        (``bundle.empty``), never an error: absence of candidates is a fact about the records.
        """
        from .modules.evidence.bundle import build_bundle
        from .modules.security.authorization import require

        source = self._evidence_source("evidence_bundle")
        require(ctx, "chat.ask")
        return build_bundle(work_id, source.evidence, source.quantities, include_quotes=include_quotes)

    # -- disclosure (D19) ------------------------------------------------------------------------------

    def disclose(self, payload: object) -> JsonValue:
        """Project a result for a person the way the ``/v1`` routes do (``project_api_response``).

        ``payload`` may be a ``ToolResult``, a bundle or any JSON-ready value; Pydantic models are
        dumped first. Private keys (source text, snippets, paths, secrets) are dropped, absolute
        paths become opaque ids and strings are clipped to the B10 bound. No quote is confirmed
        verbatim here (that needs the turn's retrieved regions, which the SDK does not hold).
        """
        if self._projector is None:
            from .modules.security.disclosure import DisclosureProjector

            self._projector = DisclosureProjector()
        body = payload.model_dump(mode="json") if hasattr(payload, "model_dump") else payload
        return self._projector.project_api_response(body)

    # -- publication: apply an existing approval -------------------------------------------------------

    def publish_plan(self, ctx: RequestContext, plan: ChangePlan, approval: ApprovalRecord) -> JobHandle:
        """Hand ``approval`` (a ``create_approval`` record naming the job) to the publication job.

        Forwards to ``F2WOperations.apply_approval``: ``approval.authorizes(plan)`` is checked, then the
        job re-checks the human caller, ``curation.approve``, scope and staleness and is re-queued. The
        graph write happens in the job; read its ``ImportReceipt`` id from
        ``client.operations.job_view(ctx, handle.job_id)`` once the job has succeeded.
        """
        return self._operations("publish_plan").apply_approval(ctx, plan, approval)

    # -- graph lookup without a model (v0.1.4) ------------------------------------------------

    @property
    def graph_lookup(self) -> GraphLookup | None:
        """The graph lookup behind :meth:`query_knowledge`, or ``None``."""
        return self._graphs

    def query_knowledge(self, ctx: RequestContext, question: str, graphs: Sequence[str] = (), *,
                        limit: int = 10) -> ToolResult:
        """Direct graph retrieval without a planning or judge model (lexical match over the JSON graphs).

        Returns ``kg_query_knowledge`` results: ``OK`` with ``data["hits"]`` (graph id, node id, name, category,
        description, score, degree), ``EMPTY`` when nothing matches, ``INVALID`` for an unknown graph id or a bad
        ``limit`` (1 to 50), ``UNAVAILABLE`` without a graph lookup. Needs ``chat.ask``.
        ``answer_from_knowledge`` is the read that also writes an answer (it runs the QA judge model).
        """
        from .modules.contracts.errors import ContractError, ErrorCode
        from .modules.contracts.tools import ToolStatus
        from .modules.embedded import failure
        from .modules.security.authorization import require

        tool = "kg_query_knowledge"
        try:
            require(ctx, "chat.ask")
        except ContractError as exc:
            return failure(tool, exc.code, str(exc))
        if self._graphs is None:
            return failure(tool, ErrorCode.UNAVAILABLE, _NO_GRAPH)
        if not question.strip() or not 1 <= int(limit) <= 50:
            return failure(tool, ErrorCode.INVALID_INPUT, "question must be non-empty and limit between 1 and 50")
        try:
            hits = self._graphs.find(question, limit=int(limit), graphs=tuple(graphs))
        except ContractError as exc:
            return failure(tool, exc.code, str(exc))
        if not hits:
            return ToolResult(tool=tool, status=ToolStatus.EMPTY)
        return ToolResult(tool=tool, status=ToolStatus.OK,
                          data={"question": question, "count": len(hits), "hits": hits,
                                "graph_ids": list(graphs or self._graphs.graph_ids), "retrieval": "lexical"})

    def trace_provenance(self, ctx: RequestContext, record_id: str) -> ToolResult:
        """Where one record comes from: a candidate evidence id, or a node id of the client's graphs.

        An evidence id gives its ``EvidenceRef`` and full record (``data["kind"] == "evidence"``); a graph node gives
        its source papers, publications and outgoing statements (``data["kind"] == "graph_node"``). ``EMPTY`` when
        neither knows the id; ``UNAVAILABLE`` when the client has neither an evidence source nor a graph lookup.
        Execution provenance (``ToolResult.provenance_id``) is not looked up here. Needs ``chat.ask``.
        """
        from .modules.contracts.errors import ContractError, ErrorCode
        from .modules.contracts.tools import ToolStatus
        from .modules.embedded import failure
        from .modules.security.authorization import require

        tool = "kg_trace_provenance"
        try:
            require(ctx, "chat.ask")
        except ContractError as exc:
            return failure(tool, exc.code, str(exc))
        source = self._app.evidence
        records = getattr(source, "evidence", None) if source is not None else None
        if records is None and self._graphs is None:
            return failure(tool, ErrorCode.UNAVAILABLE, "no evidence source and " + _NO_GRAPH)
        if isinstance(records, Mapping) and record_id in records:
            record = records[record_id]
            return ToolResult(tool=tool, status=ToolStatus.OK, data={"kind": "evidence", "record": record.to_dict()},
                              evidence=(record.ref,))
        node = self._graphs.provenance(record_id) if self._graphs is not None else None
        if node is None:
            return ToolResult(tool=tool, status=ToolStatus.EMPTY, warnings=(f"unknown record id {record_id}",))
        return ToolResult(tool=tool, status=ToolStatus.OK, data={"kind": "graph_node", **node})


class LiteratureAgent:
    """Delegated literature tasks through the client's LangGraph supervisor."""

    def __init__(self, client: F2WClient, *, owns_client: bool = False) -> None:
        """Wrap ``client``; ``owns_client`` makes :meth:`close` close it.

        Raises:
            ValueError: If the client's application has no supervisor.
        """
        if client.application.supervisor is None:
            raise ValueError("the client's application has no supervisor; build it with a chat_model")
        self.client = client
        self._owns = owns_client

    def close(self) -> None:
        """Close the client if this agent's factory built it."""
        if self._owns:
            self.client.close()

    def __enter__(self) -> LiteratureAgent:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    async def delegate(
        self, ctx: RequestContext, task: str, *, thread_id: str, scope: frozenset[str] | None = None,
    ) -> DelegatedOutcome:
        """Run one delegated task on ``thread_id`` (``F2WApplication.delegate``)."""
        return await self.client.application.delegate(ctx, task, thread_id=thread_id, scope=scope)


@overload
def create_literature_agent(*, client: EmbeddedClient, chat_model: object = None) -> EmbeddedLiteratureAgent: ...


@overload
def create_literature_agent(
    *,
    client: F2WClient | None = None,
    settings: DeploymentSettings | None = None,
    retrieval: object = None,
    chat_model: ChatModel | None = None,
    checkpointer: object = None,
    sync_model: object = None,
    async_model: object = None,
    **options: Any,  # noqa: ANN401  # Any: forwarded F2WApplication keyword arguments
) -> LiteratureAgent: ...


def create_literature_agent(
    *,
    client: F2WClient | EmbeddedClient | None = None,
    settings: DeploymentSettings | None = None,
    retrieval: object = None,
    chat_model: ChatModel | object | None = None,
    checkpointer: object = None,
    sync_model: object = None,
    async_model: object = None,
    **options: Any,  # noqa: ANN401  # Any: forwarded F2WApplication keyword arguments
) -> LiteratureAgent | EmbeddedLiteratureAgent:
    """Return a :class:`LiteratureAgent` over ``client`` or over a new client.

    Today the supervisor takes an injected LangChain ``chat_model``; the factory never
    chooses a provider or model. Pass either ``client`` (built with a chat model) or
    ``settings`` + ``retrieval`` + ``chat_model`` (+ optional ``checkpointer``).

    With an :class:`EmbeddedClient` (from :func:`make_client`) the result is an
    :class:`EmbeddedLiteratureAgent` over that client's supervisor. ``chat_model`` may be repeated
    for readability; it must then be the model the client was built with.

    Raises:
        NotImplementedError: ``sync_model``/``async_model`` (F2W ``ChatClient`` instances, spec
            section 2) need a ChatClient-to-LangChain bridge that arrives with T14/T15.
        ValueError: Neither a usable client nor settings, retrieval and chat_model were given.
    """
    if isinstance(client, EmbeddedClient):
        if chat_model is not None and chat_model is not client.chat_model:
            raise ValueError("chat_model must be the model the EmbeddedClient was built with")
        if settings is not None or retrieval is not None or checkpointer is not None or options:
            raise ValueError("an EmbeddedClient carries its own settings, retrieval and checkpointer")
        return EmbeddedLiteratureAgent(client)
    if sync_model is not None or async_model is not None:
        raise NotImplementedError("create_literature_agent(sync_model=..., async_model=...) is not implemented "
                                  "yet; it arrives with T14/T15. Pass a LangChain chat_model instead.")
    if client is not None:
        if settings is not None or retrieval is not None or chat_model is not None or checkpointer is not None:
            raise ValueError("pass either client or settings/retrieval/chat_model/checkpointer, not both")
        return LiteratureAgent(client)
    if settings is None or retrieval is None or chat_model is None:
        raise ValueError("create_literature_agent needs client, or settings, retrieval and chat_model")
    client = F2WClient.from_settings(settings, retrieval=retrieval, chat_model=cast("ChatModel", chat_model),
                                     checkpointer=checkpointer, **options)
    return LiteratureAgent(client, owns_client=True)


# -- forge embedding (v0.1.4): one factory, context-free methods, the host's model for every call -------------------


class EmbeddedClient:
    """F2W inside a host agent: built by :func:`make_client`, called without a request context.

    Every method acts as this deployment's local operator (``:local`` profile, no login), returns a
    ``ToolResult`` and turns a refusal (``ContractError``) into a failed result instead of raising.
    Map a result to a host envelope with :func:`envelope` (or :func:`contract_status` for the status only).
    Methods are safe to call from several threads at once; retrieval queries run one at a time.

    Results are agent-private (D19): pass them through :meth:`disclose` before showing them to a person.
    """

    def __init__(self, client: F2WClient, *, chat_model: object, graph_source: GraphSource,
                 graph_paths: Sequence[Path], state_dir: Path | None, session_id: str = "embedded",
                 http_to_close: object = None, materials_project: bool = False, papers: object = None,
                 corpus_audit: bool = False, ingest: object = None) -> None:
        """Wrap ``client`` (use :func:`make_client` rather than calling this directly).

        ``http_to_close`` is an HTTP client the factory built; :meth:`close` closes it.
        """
        self._client = client
        self._http_to_close = http_to_close
        self._chat_model = chat_model
        self._graph_source = graph_source
        self._graph_paths = tuple(graph_paths)
        self._state_dir = state_dir
        self._session_id = session_id
        self._materials_project = materials_project
        self._papers = papers
        self._corpus_audit = corpus_audit
        self._ingest = ingest

    # -- introspection ------------------------------------------------------------------------

    @property
    def client(self) -> F2WClient:
        """The underlying :class:`F2WClient` (context-taking methods, application, registry)."""
        return self._client

    @property
    def chat_model(self) -> object:
        """The host's LangChain model this client was built with."""
        return self._chat_model

    @property
    def graph_source(self) -> GraphSource:
        """``"none"`` or ``"json"`` (``"tiled"`` is refused until phase 3)."""
        return self._graph_source

    def info(self) -> dict[str, Any]:
        """A JSON-ready status summary (for a host's status endpoint); calls no model.

        Keys: ``version``, ``graph_source``, ``graph_ids``, ``graph_paths``, ``model``, ``state_dir``,
        ``paper_reading`` (whether PDFs can be acquired and read), ``figure_reading`` (the ``read_figures`` family),
        ``graph_analysis`` (``graph_statistics``/``compare_graphs``/``paper_subgraph``), ``corpus_audit``,
        ``materials_project`` (whether graph answers may call the Materials Project), ``ingest`` (whether papers can
        be ingested into the client's own graph), ``ingest_folders`` (how many folders are trusted), ``ingest_graph``
        (with ingest: ``graph_id`` ``f2w_ingested``, ``graph_path``, ``exists``, ``papers``, ``nodes``, ``edges``,
        ``written_at``, ``trusted_folders`` and the merge ``aliases`` count; ``None`` without ingest), ``tools``
        (registered tool names). With ingest it reads two small files under ``state_dir/ingest``.
        """
        from importlib.metadata import PackageNotFoundError, version

        from .modules.embedded import model_name

        try:
            installed = version("fair2wise")
        except PackageNotFoundError:
            installed = None
        lookup = self._client.graph_lookup
        literature = self._client.application.literature
        return {
            "version": installed,
            "graph_source": self._graph_source,
            "graph_ids": list(lookup.graph_ids) if lookup is not None else [],
            "graph_paths": [str(p) for p in self._graph_paths],
            "model": model_name(self._chat_model),
            "state_dir": str(self._state_dir) if self._state_dir is not None else None,
            "paper_reading": getattr(literature, "reader", None) is not None,
            "figure_reading": "vision_extract_figures" in self._client.application.registry,
            "graph_analysis": "kg_compute_statistics" in self._client.application.registry and lookup is not None,
            "corpus_audit": self._corpus_audit,
            "materials_project": self._materials_project,
            "ingest": self._ingest is not None,
            "ingest_folders": len(getattr(getattr(self._ingest, "policy", None), "allowed_roots", ()) or ()),
            "ingest_graph": self._ingest.info() if self._ingest is not None else None,  # type: ignore[attr-defined]
            "tools": sorted(spec.name for spec in self._client.application.registry.list()),
        }

    # -- plumbing -------------------------------------------------------------------------------

    def context(self) -> RequestContext:
        """A fresh local-operator request context for this client's session."""
        return self._client.context_for(session_id=self._session_id)

    def _call(self, tool: str, fn: Callable[[RequestContext], ToolResult]) -> ToolResult:
        from .modules.contracts.errors import ContractError
        from .modules.embedded import failure

        try:
            return fn(self.context())
        except ContractError as exc:
            result = failure(tool, exc.code, str(exc), retryable=exc.retryable)
            data = getattr(exc, "data", None)
            return result.model_copy(update={"data": dict(data)}) if isinstance(data, dict) and data else result

    # -- literature -------------------------------------------------------------------------------

    def search_literature(self, query: str, *, limit: int = 10, technique: str = "", material: str = "",
                          year_from: int | None = None, year_to: int | None = None) -> ToolResult:
        """``lit_search_papers``: external OpenAlex candidates (``data["papers"]``), never ingested Works.

        ``limit`` is 1 to 25 (``invalid`` otherwise). ``ok`` with no data (F2W ``empty``) means OpenAlex answered with
        nothing; ``unavailable`` that it could not answer.
        """
        return self._call("lit_search_papers", lambda ctx: self._client.search_literature(
            ctx, query, limit, technique=technique, material=material, year_from=year_from, year_to=year_to))

    def resolve_work(self, identifier: str) -> ToolResult:
        """Resolve a DOI, arXiv id, OpenAlex work id (``W123``) or title to OpenAlex work records.

        DOIs and arXiv ids go through ``lit_get_papers_by_doi``; an OpenAlex id is fetched directly; anything else is
        treated as a title and searched (top five candidates, with a warning that they are not a confirmed identity).
        """
        from .modules.literature.identifiers import UnrecognisedIdentifier, classify_identifier
        from .modules.literature.legacy import doi_key

        text = identifier.strip()
        if not doi_key(text):
            try:
                kind = classify_identifier(text)["kind"]
            except UnrecognisedIdentifier:
                kind = "title"
            if kind == "openalex":
                return self._call("lit_get_work", lambda ctx: self._openalex_work(ctx, text))
            if kind not in ("doi", "arxiv"):
                found = self.search_literature(text, limit=5)
                warning = "resolved by title search: candidates, not a confirmed identity"
                return found.model_copy(update={"warnings": (*found.warnings, warning)})
        return self._call("lit_get_papers_by_doi", lambda ctx: self._client.resolve_work(ctx, text))

    def _openalex_work(self, ctx: RequestContext, work_id: str) -> ToolResult:
        from .modules.contracts.errors import ErrorCode
        from .modules.contracts.tools import ToolStatus
        from .modules.embedded import failure
        from .modules.literature.openalex import is_not_found, is_quota_paused, paper_record
        from .modules.security.authorization import require

        tool = "lit_get_work"
        require(ctx, "chat.ask")
        literature = self._client.application.literature
        oa = getattr(literature, "client", None)
        if oa is None:
            return failure(tool, ErrorCode.UNSUPPORTED_CAPABILITY, "no OpenAlex client is configured")
        wid = work_id.rstrip("/").rsplit("/", 1)[-1]
        work = oa.fetch(f"works/{wid}", {}, timeout=15.0)
        if is_quota_paused(work):
            return failure(tool, ErrorCode.UNAVAILABLE, "OpenAlex quota is paused", retryable=True)
        if is_not_found(work):
            return ToolResult(tool=tool, status=ToolStatus.EMPTY, warnings=(f"OpenAlex knows no work {wid}",))
        if not work:
            return failure(tool, ErrorCode.UNAVAILABLE, "OpenAlex did not answer", retryable=True)
        from .modules.literature.openalex import EXTERNAL_RESULT

        return ToolResult(tool=tool, status=ToolStatus.OK,
                          data={"count": 1, "papers": [paper_record(work, abstract_chars=800)],
                                "record_kind": EXTERNAL_RESULT})

    def read_paper(self, work_id: str) -> ToolResult:
        """``lit_read_paper``: section names and counts of a paper by DOI (acquires an open-access PDF if needed).

        ``unavailable`` when the client was built without ``state_dir`` (nowhere to keep PDFs) or without the
        ``[parser]`` extra (Docling).
        """
        return self._call("lit_read_paper", lambda ctx: self._client.read_paper(ctx, work_id))

    def read_section(self, work_id: str, section: str) -> ToolResult:
        """``lit_read_paper_section``: one bounded section with page and source version (``available_sections`` on a miss)."""
        return self._call("lit_read_paper_section", lambda ctx: self._client.read_section(ctx, work_id, section))

    def store_paper_pdf(self, work_id: str, pdf: bytes) -> ToolResult:
        """Store a PDF the person obtained themselves (for example through ``open_url``) as the paper ``work_id`` (DOI).

        Afterwards :meth:`read_paper`, :meth:`read_section` and the figure methods read it like an open-access copy.
        ``invalid`` when ``work_id`` is not a DOI or ``pdf`` is not a PDF; ``unavailable`` without ``state_dir``.
        """
        from .modules.contracts.errors import ErrorCode
        from .modules.contracts.tools import ToolStatus
        from .modules.embedded import failure
        from .modules.literature.legacy import doi_key, doi_only
        from .modules.literature.safe_fetch import PDF_MAGIC
        from .modules.literature.store import AssetKind

        tool = "store_paper_pdf"
        papers: Any = self._papers
        if papers is None:
            return failure(tool, ErrorCode.UNAVAILABLE, "paper storage needs make_client(state_dir=...)")
        if not doi_key(work_id):
            return failure(tool, ErrorCode.INVALID_INPUT, "work_id must be a DOI")
        if not isinstance(pdf, (bytes, bytearray)) or not bytes(pdf).startswith(PDF_MAGIC):
            return failure(tool, ErrorCode.INVALID_INPUT, "pdf is not a PDF file")

        def run(ctx: RequestContext) -> ToolResult:
            ref = papers.store.put(ctx, bytes(pdf), media_type="application/pdf",
                                   metadata={"kind": AssetKind.SOURCE_PDF.value, "doi": doi_only(work_id),
                                             "provenance": "user_supplied"})
            papers.index.add_doi_alias(work_id, ref)
            return ToolResult(tool=tool, status=ToolStatus.OK,
                              data={"doi": doi_only(work_id), "source_version": ref, "bytes": len(pdf)})

        return self._call(tool, run)

    # -- citations ----------------------------------------------------------------------------------

    def _openalex_id(self, work_id: str) -> str | None:
        """The OpenAlex ``W`` id of ``work_id`` (a ``W`` id or a DOI), or ``None`` when OpenAlex does not know it."""
        from .modules.literature.legacy import doi_key
        from .modules.literature.openalex import bare_doi

        text = work_id.strip().rstrip("/").rsplit("/", 1)[-1] if not doi_key(work_id) else ""
        if text[:1].upper() == "W" and text[1:].isdigit():
            return "W" + text[1:]
        oa = getattr(self._client.application.literature, "client", None)
        if oa is None or not doi_key(work_id):
            return None
        work = oa.fetch(f"works/https://doi.org/{bare_doi(work_id)}", {"select": "id"})
        wid = str(work.get("id") or "") if isinstance(work, Mapping) else ""
        return wid.rsplit("/", 1)[-1] or None

    def citing_works(self, work_id: str, *, limit: int = 10) -> ToolResult:
        """``lit_find_citing_papers``: later works citing ``work_id`` (a DOI or OpenAlex ``W`` id), most-cited first.

        ``limit`` is 1 to 25. ``ok`` with no data when nothing cites it; ``error``/``not_found`` when OpenAlex does
        not know the work.
        """
        from .modules.contracts.errors import ErrorCode
        from .modules.embedded import failure

        tool = "lit_find_citing_papers"
        try:
            wid = self._openalex_id(work_id)
        except Exception as exc:  # noqa: BLE001 - a failed lookup is a typed result, never raised to the host
            return failure(tool, ErrorCode.UNAVAILABLE, f"OpenAlex did not answer ({type(exc).__name__})",
                           retryable=True)
        if wid is None:
            return failure(tool, ErrorCode.NOT_FOUND, f"OpenAlex knows no work {work_id}")
        return self._call(tool, lambda ctx: self._client._run_tool(ctx, tool, {"openalex_id": wid,
                                                                                "max_results": limit}))

    def related_works(self, work_id: str, *, limit: int = 10) -> ToolResult:
        """``lit_find_related_papers``: papers on the same problem as ``work_id`` (a DOI or OpenAlex ``W`` id).

        Semantic Scholar recommendations, else OpenAlex's related works: then ``partial`` with a warning naming the
        fallback (Semantic Scholar throttles clients without ``SEMANTIC_SCHOLAR_API_KEY``). ``limit`` is 1 to 20.
        """
        tool = "lit_find_related_papers"
        return self._call(tool, lambda ctx: self._client._run_tool(ctx, tool, {"paper_id": work_id.strip(),
                                                                                "max_results": limit}))

    # -- figures and tables -------------------------------------------------------------------------

    def _vision(self, tool: str, work_id: str, **args: Any) -> ToolResult:  # noqa: ANN401  # Any: tool arguments
        from .modules.contracts.errors import ErrorCode
        from .modules.embedded import failure

        if tool not in self._client.application.registry:
            return failure(tool, ErrorCode.UNAVAILABLE, "figure reading needs make_client(state_dir=...) and the "
                                                        "[parser] extra")
        payload = {"doi": work_id, **{k: v for k, v in args.items() if v not in (None, "", False)}}
        return self._call(tool, lambda ctx: self._client._run_tool(ctx, tool, payload))

    def read_figures(self, work_id: str, *, figure_id: str | None = None, page: int | None = None,
                     use_ocr: bool = False) -> ToolResult:
        """``vision_extract_figures``: a paper's figures and panels with geometry, readings and uncertainties.

        Read from the PDF text layer (acquired like :meth:`read_paper`); each reading carries a page/figure/panel
        locator. Withheld readings are findings, not gaps to fill.
        """
        return self._vision("vision_extract_figures", work_id, figure_id=figure_id, page=page, use_ocr=use_ocr)

    def classify_figure(self, work_id: str, *, figure_id: str | None = None, panel: str | None = None) -> ToolResult:
        """``vision_classify_figure``: what kind of figure or panel it is, from its caption (text only)."""
        return self._vision("vision_classify_figure", work_id, figure_id=figure_id, panel=panel)

    def read_scale_bars(self, work_id: str, *, figure_id: str | None = None, panel: str | None = None) -> ToolResult:
        """``vision_read_scale``: per-panel scale bars (measured length with the stated length; ambiguous withheld)."""
        return self._vision("vision_read_scale", work_id, figure_id=figure_id, panel=panel)

    def read_q_range(self, work_id: str, *, figure_id: str | None = None, panel: str | None = None) -> ToolResult:
        """``vision_read_qrange``: per-panel q-axis ranges in nm^-1 with the unit source."""
        return self._vision("vision_read_qrange", work_id, figure_id=figure_id, panel=panel)

    def read_orientation(self, work_id: str, *, figure_id: str | None = None) -> ToolResult:
        """``vision_read_orientation``: orientation statements the paper makes about a figure."""
        return self._vision("vision_read_orientation", work_id, figure_id=figure_id)

    def read_tables(self, work_id: str, *, table_id: str | None = None, page: int | None = None) -> ToolResult:
        """``vision_extract_tables``: a paper's tables with cell text and geometry."""
        return self._vision("vision_extract_tables", work_id, table_id=table_id, page=page)

    # -- knowledge-graph analysis and corpus audit ----------------------------------------------------

    def _knowledge(self, tool: str, args: Mapping[str, Any]) -> ToolResult:
        from .modules.contracts.errors import ErrorCode
        from .modules.embedded import failure

        if tool not in self._client.application.registry:
            need = "make_client(corpus_dir=...)" if tool == "curate_audit_corpus" else "graph_source='json'"
            return failure(tool, ErrorCode.UNAVAILABLE, f"{tool} needs {need}")
        return self._call(tool, lambda ctx: self._client._run_tool(ctx, tool, dict(args)))

    def _graph_id(self, graph_id: str | None) -> str:
        lookup = self._client.graph_lookup
        ids = list(lookup.graph_ids) if lookup is not None else []
        if graph_id:
            return graph_id
        return ids[0] if len(ids) == 1 else ""

    def graph_statistics(self, graph_id: str | None = None) -> ToolResult:
        """``kg_compute_statistics``: counts by type, degree and growth of one graph (the only one when omitted)."""
        return self._knowledge("kg_compute_statistics", {"graph_id": self._graph_id(graph_id)})

    def compare_graphs(self, graph_ids: Sequence[str]) -> ToolResult:
        """``kg_compare_snapshots``: what changed across 2 to 12 graphs, in the given order."""
        return self._knowledge("kg_compare_snapshots", {"graph_ids": list(graph_ids)})

    def paper_subgraph(self, paper: str, *, graph_id: str | None = None, max_nodes: int | None = None,
                       max_edges: int | None = None) -> ToolResult:
        """``kg_paper_subgraph``: what one graph holds about one paper (DOI or title)."""
        args: dict[str, Any] = {"graph_id": self._graph_id(graph_id), "paper": paper}
        if max_nodes is not None:
            args["max_nodes"] = max_nodes
        if max_edges is not None:
            args["max_edges"] = max_edges
        return self._knowledge("kg_paper_subgraph", args)

    def audit_corpus(self, corpus: str, *, sections: Sequence[str] | None = None) -> ToolResult:
        """``curate_audit_corpus``: a read-only audit of one extracted-terms corpus in ``corpus_dir``."""
        args: dict[str, Any] = {"corpus": corpus}
        if sections is not None:
            args["sections"] = list(sections)
        return self._knowledge("curate_audit_corpus", args)

    def summarize_paper_terms(self, terms_path: str | Path, manifest_path: str | Path, filename: str, *,
                              paper_id: str | None = None, max_terms: int | None = None,
                              query: str = "") -> ToolResult:
        """``lit_summarize_extracted_terms``: a deterministic summary of one paper's F2W-extracted terms.

        ``terms_path`` (extracted-terms JSON), ``manifest_path`` (extraction manifest JSON) and ``filename`` (the
        paper's PDF filename in both) are files of an F2W extraction run, chosen by the host; they are never model
        arguments. Not reachable through :meth:`EmbeddedLiteratureAgent.delegate`.
        """
        from .modules.contracts.errors import ContractError
        from .modules.embedded import failure, run_sync
        from .modules.operations.papers import PaperScope

        scope = PaperScope(terms_path=str(terms_path), manifest_path=str(manifest_path), filename=filename,
                           paper_id=paper_id)
        try:
            return run_sync(lambda: self._client.summarize_paper_terms(self.context(), scope, max_terms=max_terms,
                                                                       query=query))
        except ContractError as exc:
            return failure("lit_summarize_extracted_terms", exc.code, str(exc), retryable=exc.retryable)

    # -- evidence and knowledge ---------------------------------------------------------------------

    def get_evidence(self, evidence_ids: Sequence[str]) -> ToolResult:
        """The candidate evidence records for ``evidence_ids`` (``partial`` when some are unknown)."""
        return self._call("evidence_lookup", lambda ctx: self._client.get_evidence(ctx, evidence_ids))

    def evidence_bundle(self, work_id: str, *, include_quotes: bool = False) -> ToolResult:
        """The literature-evidence bundle of one Work as a ``ToolResult`` (``data`` is the bundle's JSON form).

        ``ok`` with no data when the client holds no candidate evidence for the Work (the default sink starts empty;
        pass ``make_client(evidence=...)`` to supply records).
        """
        from .modules.contracts.tools import ToolStatus

        def run(ctx: RequestContext) -> ToolResult:
            bundle = self._client.evidence_bundle(ctx, work_id, include_quotes=include_quotes)
            if bundle.empty:
                return ToolResult(tool="evidence_bundle", status=ToolStatus.EMPTY,
                                  warnings=(f"no candidate evidence for {work_id}",))
            return ToolResult(tool="evidence_bundle", status=ToolStatus.OK, data=bundle.to_dict())

        return self._call("evidence_bundle", run)

    async def answer_from_knowledge(self, question: str, *,
                                    history: Sequence[Mapping[str, str]] | None = None) -> ToolResult:
        """The F2W QA answer from the client's graphs (``answer_from_knowledge``; the judge model is the host's).

        ``unavailable`` for a client built with ``graph_source="none"``.
        """
        from .modules.contracts.errors import ContractError
        from .modules.embedded import failure

        try:
            outcome = await self._client.answer_from_knowledge(self.context(), question, history=history,
                                                               source_rag=False, use_live_tiled=False)
        except ContractError as exc:
            return failure("answer_from_knowledge", exc.code, str(exc), retryable=exc.retryable)
        result: ToolResult = outcome.result
        return result

    def answer_from_knowledge_sync(self, question: str, *,
                                   history: Sequence[Mapping[str, str]] | None = None) -> ToolResult:
        """Synchronous :meth:`answer_from_knowledge`; works from worker threads and from inside a running loop."""
        from .modules.embedded import run_sync

        return run_sync(lambda: self.answer_from_knowledge(question, history=history))

    def query_knowledge(self, question: str, *, graphs: Sequence[str] = (), limit: int = 10) -> ToolResult:
        """Model-free lexical lookup over the client's graphs (:meth:`F2WClient.query_knowledge`)."""
        return self._call("kg_query_knowledge",
                          lambda ctx: self._client.query_knowledge(ctx, question, graphs, limit=limit))

    def trace_provenance(self, record_id: str) -> ToolResult:
        """Evidence or graph provenance of one record (:meth:`F2WClient.trace_provenance`)."""
        return self._call("kg_trace_provenance", lambda ctx: self._client.trace_provenance(ctx, record_id))

    def disclose(self, payload: object) -> JsonValue:
        """The person-facing projection of a result (:meth:`F2WClient.disclose`)."""
        return self._client.disclose(payload)

    # -- ingest into the client's own graph (make_client(ingest=True)) -----------------------------

    def _ingest_call(self, tool: str, fn: Callable[[Any, RequestContext], ToolResult]) -> ToolResult:
        from .modules.contracts.errors import ErrorCode
        from .modules.embedded import failure

        service: Any = self._ingest
        if service is None:
            return failure(tool, ErrorCode.UNAVAILABLE, "ingest needs make_client(ingest=True, state_dir=...)")
        return self._call(tool, lambda ctx: fn(service, ctx))

    def ingest_paper(self, work_id: str, *, max_model_calls: int | None = None,
                     merge_during_extraction: bool = False, max_pages: int | None = None) -> ToolResult:
        """Plan adding one paper (a DOI) to the client's own graph: ``awaiting_review`` with ``approval_id``.

        The PDF is the stored one (:meth:`store_paper_pdf`), else an open-access copy acquired now. ``data`` holds the
        plan: ``approval_id``, ``estimate`` (``model_calls``, ``model_calls_range``, ``tokens``, ``exceeds_limit``,
        ``runs_needed`` ...) and ``papers``. Nothing is extracted or written until :meth:`approve`. Ingesting a paper
        again replaces its record (one record per DOI).

        ``max_model_calls`` caps each run of the job (the start and every :meth:`resume_ingest`): at the limit the job
        pauses after the calls in flight, keeping every finished page, and a resume continues from the next page.
        ``merge_during_extraction=False`` (default) merges terms by name only while extracting, about 2 calls a page;
        ``True`` also asks the model about each term's near-duplicates, about 15 calls a page (:meth:`merge_terms`
        does that check across the whole graph instead). ``max_pages`` reads only the first pages. With no PDF to be
        had, the result carries ``reason``, ``lookups`` and ``open_url`` as :meth:`read_paper` does.
        """
        return self._ingest_call("f2w_ingest_paper", lambda svc, ctx: svc.plan_paper(
            ctx, work_id, max_model_calls=max_model_calls, merge_during_extraction=merge_during_extraction,
            max_pages=max_pages))

    def ingest_folder(self, path: str | Path, *, dry_run: bool = True, resume: bool = True, limit: int = 0,
                      doi_check: str | None = None, max_model_calls: int | None = None,
                      merge_during_extraction: bool = False, max_pages: int | None = None) -> ToolResult:
        """A verdict for every PDF in a trusted folder (``make_client(ingest_folders=[...])``).

        ``dry_run=True`` (default) plans and writes nothing: ``ok`` with ``verdicts``, ``counts`` and the
        ``estimate``. ``dry_run=False`` also returns a plan to approve (``awaiting_review``, ``approval_id``).
        ``resume=True`` skips files already ingested from the same bytes. A folder outside the trusted ones is
        ``denied``. ``doi_check``: ``"openalex"`` (default; resolve each DOI and match its title), ``"filename"``
        (offline: the DOI is printed in the PDF and folded into the file name) or ``"none"`` (offline: the first DOI
        the PDF prints, unchecked). When OpenAlex is slow, down or refuses, the file's verdict is
        ``skipped:openalex_unreachable`` with ``retryable: true``, not a failure. ``max_model_calls``,
        ``merge_during_extraction`` and ``max_pages`` as in :meth:`ingest_paper` (``max_pages`` per paper).
        """
        return self._ingest_call("f2w_ingest_folder", lambda svc, ctx: svc.plan_folder(
            ctx, path, dry_run=dry_run, resume=resume, limit=int(limit), doi_check=doi_check,
            max_model_calls=max_model_calls, merge_during_extraction=merge_during_extraction, max_pages=max_pages))

    def update_graph(self, work_ids: Sequence[str], *, max_model_calls: int | None = None,
                     merge_during_extraction: bool = False, max_pages: int | None = None) -> ToolResult:
        """Plan re-extracting papers already in the client's graph (their records are replaced); needs approval."""
        return self._ingest_call("f2w_update_graph", lambda svc, ctx: svc.plan_update(
            ctx, list(work_ids), max_model_calls=max_model_calls, merge_during_extraction=merge_during_extraction,
            max_pages=max_pages))

    def remove_paper(self, work_id: str | Sequence[str]) -> ToolResult:
        """Plan taking papers (DOIs, or ``sha256:`` keys) out of the client's graph; needs approval.

        Undoes a bad ingest: the paper's terms, its ledger record and its graph entries go; ``not_found`` when it
        was never ingested.
        """
        ids = [work_id] if isinstance(work_id, str) else list(work_id)
        return self._ingest_call("f2w_remove_paper", lambda svc, ctx: svc.plan_remove(ids))

    def merge_terms(self, *, min_score: float = 0.6, top_k: int = 8,
                    max_model_calls: int | None = None) -> ToolResult:
        """Plan F2W's model-checked merge of near-duplicate terms across ingested papers; needs approval.

        Candidates come from character-trigram similarity (``>= min_score``, same category, ``top_k`` per term);
        the model confirms each with the extractor's merge prompt. An accepted pair becomes an alias the graph
        applies (the variant is kept as an alias of the canonical term). The estimate counts one call per term
        with a candidate.
        """
        return self._ingest_call("f2w_merge_terms", lambda svc, ctx: svc.plan_merge(
            min_score=min_score, top_k=top_k, max_model_calls=max_model_calls))

    def rebuild_graph(self) -> ToolResult:
        """Plan rebuilding the client's graph from every ingested paper (no model call); needs approval."""
        return self._ingest_call("f2w_rebuild_graph", lambda svc, ctx: svc.plan_rebuild())

    def approve(self, approval_id: str, *, approved_by: str = "host") -> ToolResult:
        """Pass on the person's approval of a plan: its job starts; ``data["job_id"]`` follows it."""
        return self._ingest_call("f2w_approve", lambda svc, ctx: svc.approve(approval_id, approved_by=approved_by))

    def reject(self, approval_id: str, *, reason: str = "") -> ToolResult:
        """Pass on the person's rejection of a plan; nothing is written."""
        return self._ingest_call("f2w_reject", lambda svc, ctx: svc.reject(approval_id, reason=reason))

    def pending_approvals(self) -> ToolResult:
        """The plans waiting for a decision (``data["approvals"]``), including those a delegated turn proposed."""
        from .modules.contracts.tools import ToolStatus

        return self._ingest_call("f2w_pending_approvals", lambda svc, ctx: ToolResult(
            tool="f2w_pending_approvals", status=ToolStatus.OK, data={"approvals": svc.approvals()}))

    def ingest_status(self, job_id: str) -> ToolResult:
        """Progress of an ingest job (``partial`` while it is unfinished).

        ``data``: ``state`` (queued, running, paused, interrupted, completed, cancelled, failed), ``papers_done``,
        ``papers_failed``, model calls, failed calls and tokens used (``used``), ``max_model_calls``,
        ``pause_reason``, the ``estimate``, each paper's verdict (``status``, ``error``, ``model_calls``,
        ``terms``, ``relations``) and ``graph`` (``entities_added``, ``links_added`` and the counts before and
        after).
        """
        return self._ingest_call("f2w_ingest_status", lambda svc, ctx: svc.job_status(job_id))

    def ingest_jobs(self) -> ToolResult:
        """Every ingest job of this ``state_dir`` (``data["jobs"]``), including ones from before a restart."""
        from .modules.contracts.tools import ToolStatus

        return self._ingest_call("f2w_ingest_jobs", lambda svc, ctx: ToolResult(
            tool="f2w_ingest_jobs", status=ToolStatus.OK, data={"jobs": svc.jobs()}))

    def cancel_ingest(self, job_id: str) -> ToolResult:
        """Stop a job after its in-flight calls; finished papers stay, the paper in progress is redone on resume."""
        return self._ingest_call("f2w_cancel_ingest", lambda svc, ctx: svc.cancel(job_id))

    def resume_ingest(self, job_id: str, *, max_model_calls: int | None = None) -> ToolResult:
        """Continue a paused, interrupted, cancelled or failed job under its approval (no new approval).

        Papers that finished are not redone. Jobs survive a restart: after one, :meth:`ingest_jobs` lists a job
        that was running as ``interrupted``. ``max_model_calls`` replaces the job's limit (counted across runs).
        """
        return self._ingest_call("f2w_resume_ingest", lambda svc, ctx: svc.resume(
            job_id, max_model_calls=max_model_calls))

    def wait_for_ingest(self, job_id: str, timeout: float | None = None) -> ToolResult:
        """Block until the job's current run ends (scripts and tests), then return :meth:`ingest_status`."""
        def run(svc: Any, ctx: RequestContext) -> ToolResult:  # noqa: ANN401  # Any: IngestService
            svc.wait(job_id, timeout)
            return cast(ToolResult, svc.job_status(job_id))
        return self._ingest_call("f2w_ingest_status", run)

    # -- lifecycle ---------------------------------------------------------------------------------

    def close(self) -> None:
        """Close the application (its in-memory checkpointer), stop ingest jobs, close the factory's HTTP client."""
        ingest: Any = self._ingest
        if ingest is not None:
            ingest.close()
        self._client.close()
        close_http = getattr(self._http_to_close, "close", None)
        if callable(close_http):
            close_http()
        self._http_to_close = None

    def __enter__(self) -> EmbeddedClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class EmbeddedLiteratureAgent:
    """F2W's own LangGraph literature agent over an :class:`EmbeddedClient` (the host's model plans every step)."""

    def __init__(self, client: EmbeddedClient) -> None:
        """Wrap ``client``.

        Raises:
            ValueError: If the client's application has no supervisor.
        """
        if client.client.application.supervisor is None:
            raise ValueError("the client's application has no supervisor")
        self.client = client

    def _offered(self, tools: Sequence[str] | None) -> frozenset[str] | None:
        from .modules.runtime_bridge.qa_tool import TOOL_NAME

        names = {spec.name for spec in self.client.client.application.registry.list()}
        lookup = self.client.client.graph_lookup
        if lookup is None or not lookup.paths:
            names.discard(TOOL_NAME)  # no graph (yet): the answer tool would only report ``unavailable``
        if tools is not None:
            names &= set(tools)
        return frozenset(names)

    async def adelegate(self, task: str, *, thread_id: str | None = None,
                        tools: Sequence[str] | None = None) -> ToolResult:
        """Run one delegated task and return it as a ``f2w_delegate`` ``ToolResult``.

        ``data``: ``thread_id`` (pass it again to continue the conversation), ``answer`` (the agent's reply),
        ``tool_calls`` (tool name and status per call, in order), ``open_approvals`` and ``stopped``. ``evidence`` holds
        the evidence references of the tool results. Status: ``ok``; ``partial`` when the run was stopped (budget or
        deadline) or produced no reply; ``awaiting_review`` when it waits on an approval; a model or runtime failure
        is ``error``. ``tools`` narrows the tools offered (never widens them).
        """
        from .modules.contracts.errors import ContractError, ErrorCode
        from .modules.contracts.tools import ToolStatus
        from .modules.embedded import failure

        tool = "f2w_delegate"
        app = self.client.client.application
        tid = thread_id or f"f2w-{uuid.uuid4().hex}"
        try:
            outcome = await app.delegate(self.client.context(), task, thread_id=tid, tools=self._offered(tools))
        except ContractError as exc:
            return failure(tool, exc.code, str(exc), retryable=exc.retryable)
        except Exception as exc:  # noqa: BLE001 - a model/runtime failure is a typed result for the host
            return failure(tool, ErrorCode.INTERNAL, f"delegated task failed ({type(exc).__name__}: {str(exc)[:200]})")
        warnings: list[str] = []
        open_approvals = list(outcome.open_approvals)
        for result in outcome.tool_results:  # an ingest proposal: the host approves it (EmbeddedClient.approve)
            approval_id = (result.data or {}).get("approval_id") if result.status == ToolStatus.AWAITING_REVIEW else None
            if approval_id and approval_id not in open_approvals:
                open_approvals.append(str(approval_id))
        if outcome.blocked or len(open_approvals) > len(outcome.open_approvals):
            status = ToolStatus.AWAITING_REVIEW
            warnings.append("the task waits on an approval")
        elif outcome.stopped is not None:
            status = ToolStatus.PARTIAL
            warnings.append(f"the run was stopped ({outcome.stopped})")
        elif not outcome.final_text.strip():
            status = ToolStatus.PARTIAL
            warnings.append("the agent produced no reply")
        else:
            status = ToolStatus.OK
        evidence: dict[str, EvidenceRef] = {}
        for result in outcome.tool_results:
            for ref in result.evidence:
                evidence.setdefault(ref.evidence_id, ref)
        return ToolResult(
            tool=tool, status=status, warnings=tuple(warnings), evidence=tuple(evidence.values()),
            data={"thread_id": thread_id or tid, "answer": outcome.final_text,
                  "tool_calls": [{"tool": r.tool, "status": r.status.value} for r in outcome.tool_results],
                  "open_approvals": open_approvals, "stopped": outcome.stopped},
        )

    def delegate(self, task: str, *, thread_id: str | None = None, tools: Sequence[str] | None = None) -> ToolResult:
        """Synchronous :meth:`adelegate`; works from worker threads and from inside a running loop."""
        from .modules.embedded import run_sync

        return run_sync(lambda: self.adelegate(task, thread_id=thread_id, tools=tools))

    def close(self) -> None:
        """Nothing to close: the agent owns no resource beyond its client's."""

    def __enter__(self) -> EmbeddedLiteratureAgent:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def make_client(
    chat_model: object,
    *,
    graph_source: GraphSource = "none",
    graph_paths: Sequence[str | Path] | None = None,
    state_dir: str | Path | None = None,
    openalex: Mapping[str, Any] | None = None,
    http_client: object = None,
    evidence: EvidenceSource | None = None,
    retrieval_backend: str = "lexical",
    materials_project: bool = False,
    materials_project_api_key: str | None = None,
    max_result_chars: int | None = None,
    library_proxy_prefix: str | None = None,
    corpus_dir: str | Path | None = None,
    ingest: bool = False,
    ingest_folders: Sequence[str | Path] = (),
    ingest_budget_error: Callable[[BaseException], bool] | None = None,
    pages_in_parallel: int = 4,
) -> EmbeddedClient:
    """Build an :class:`EmbeddedClient` for a host agent (forge plan section 2).

    Args:
        chat_model: The host's LangChain chat model (``BaseChatModel``; ``bind_tools`` is needed for delegation).
            Every model call on this client's path goes through it: the supervisor's planning and the retrieval
            judge/leeway calls. No CBORG or Ollama client is built.
        graph_source: ``"none"`` (literature search and reading only; no data download), ``"json"`` (answer from
            the JSON knowledge graphs in ``graph_paths``; see ``f2w-fetch-kg``) or ``"tiled"`` (not available before
            phase 3; refused).
        graph_paths: JSON KG files for ``graph_source="json"``.
        state_dir: Where F2W may write: downloaded PDFs, parses and the OpenAlex response cache. ``None`` keeps
            everything in memory; paper reading is then unavailable.
        openalex: OpenAlex settings as a mapping with the environment names (``OPENALEX_API_KEY``,
            ``OPENALEX_EMAIL``, ``SEMANTIC_SCHOLAR_API_KEY``, ``OPENALEX_CACHE_TTL``). Nothing is read from the
            environment; pass ``os.environ`` explicitly to use it.
        http_client: An ``httpx.Client`` for OpenAlex and PDF lookups (tests pass one on a mock transport); default
            a fresh client with the F2W user agent, closed by :meth:`EmbeddedClient.close`.
        evidence: Optional candidate evidence source (``evidence``/``quantities`` mappings) for
            :meth:`EmbeddedClient.get_evidence` and :meth:`EmbeddedClient.evidence_bundle`.
        retrieval_backend: ``"lexical"`` (default; no embedding model) or ``"semantic"`` (needs ``[semantic]`` and
            downloads an embedding model on first use).
        materials_project: Let knowledge-graph answers look up formulas and ``mp-`` ids in the Materials Project
            (a network call per such question). Off by default; ``MP_API_KEY`` in the environment is never read
            and never turns it on. Needs ``graph_source="json"`` and ``materials_project_api_key``.
        materials_project_api_key: The Materials Project API key used when ``materials_project`` is true.
        max_result_chars: Largest serialized ``data`` a direct client call returns whole; a larger result comes back
            ``partial`` with a preview. ``None`` (default) never truncates the host's own calls. Delegated turns
            (:meth:`EmbeddedLiteratureAgent.delegate`) keep their own bound, which protects the model's context.
        library_proxy_prefix: An institutional library proxy prefix (``https://...login?url=``, ending in ``=`` or
            ``/``) put in front of the ``open_url`` returned when no open-access PDF can be stored; validated here.
            The link is for the person's browser and is never requested by F2W.
        corpus_dir: A directory of F2W extracted-terms corpora (``<name>.json``, as in F2W's ``storage/terminology``)
            for :meth:`EmbeddedClient.audit_corpus`; ``None`` leaves corpus audit unavailable.
        ingest: Let the host add papers to a graph it owns (:meth:`EmbeddedClient.ingest_paper` and the rest of the
            ingest family). Needs ``state_dir``: the graph ``f2w_ingested`` is written under
            ``state_dir/ingest`` and read alongside any ``graph_paths`` (which are never written). Every write waits
            for :meth:`EmbeddedClient.approve`. Extraction calls ``chat_model`` only (it needs ``bind_tools``) and
            the ``[ingest]`` extra.
        ingest_folders: The folders :meth:`EmbeddedClient.ingest_folder` may read (with ``ingest=True``); a path
            outside them is refused.
        ingest_budget_error: The host's test for "this model-call failure means the spending cap is spent": an
            ingest job then pauses instead of failing the paper. Besides it, :class:`BudgetExhausted` (raise it from
            the model), HTTP 402 and a 429 about a quota/budget/credit/daily cap pause the job.
        pages_in_parallel: Pages of one paper an ingest job reads at once (1 to 32, default 4), so the host's model is
            called from up to this many threads at a time. Set 1 for a provider with a tight rate limit.

    Construction reads no ``.env`` file or environment variable, opens no socket and writes no file outside
    ``state_dir``.

    Raises:
        TypeError: ``chat_model`` has no ``invoke`` method.
        ValueError: An unknown or unavailable ``graph_source``, ``graph_paths`` inconsistent with it,
            ``materials_project`` without an API key or without a graph, ``max_result_chars`` below 1000, an invalid
            ``library_proxy_prefix``, a ``corpus_dir`` that is not a directory, ``ingest`` without ``state_dir``,
            ``ingest_folders`` without ``ingest`` or an ``ingest_folders`` entry that is not a directory.
        FileNotFoundError: A ``graph_paths`` entry does not exist.
    """
    from .modules.embedded import (
        GRAPH_SOURCES,
        GraphLookup,
        LangChainChatClient,
        NoGraphRetrieval,
        SerializedRetrieval,
        ThreadedChatModel,
    )
    from .modules.evidence import InMemoryEvidenceSink
    from .modules.literature import openalex as oa
    from .modules.literature.tools import LiteratureToolset, authority_scope_provider
    from .modules.runtime_bridge.retrieval import LegacyRetrievalService, RetrievalSettings
    from .modules.security.content_access import SourceAccessAuthority

    if not callable(getattr(chat_model, "invoke", None)):
        raise TypeError("chat_model must be a LangChain chat model (it has no invoke method)")
    if graph_source not in GRAPH_SOURCES:
        raise ValueError(f"graph_source must be one of {', '.join(GRAPH_SOURCES)} (got {graph_source!r})")
    if graph_source == "tiled":
        raise ValueError("graph_source='tiled' is not available in this release (forge plan phase 3, tasks L2/L3); "
                         "use 'json' with f2w-fetch-kg graphs or 'none'")
    if retrieval_backend not in ("lexical", "semantic"):
        raise ValueError(f"retrieval_backend must be 'lexical' or 'semantic' (got {retrieval_backend!r})")
    paths = tuple(Path(p).expanduser() for p in (graph_paths or ()))
    if graph_source == "json":
        if not paths and not ingest:
            raise ValueError("graph_source='json' needs graph_paths (fetch the bundled graphs with f2w-fetch-kg), "
                             "or ingest=True to answer from the ingested graph alone")
        missing = [str(p) for p in paths if not p.is_file()]
        if missing:
            raise FileNotFoundError(f"graph_paths not found: {', '.join(missing)}")
    elif paths:
        raise ValueError("graph_paths is only used with graph_source='json'")
    if max_result_chars is not None and int(max_result_chars) < 1000:
        raise ValueError("max_result_chars must be at least 1000 (or None for no limit)")
    if library_proxy_prefix is not None:
        from .modules.library.open_link import ProxyPrefixError, validate_proxy_prefix

        try:
            validate_proxy_prefix(library_proxy_prefix)
        except ProxyPrefixError as exc:
            raise ValueError(str(exc).replace("F2W_LIBRARY_PROXY_PREFIX", "library_proxy_prefix")) from None
    corpus_root = Path(corpus_dir).expanduser() if corpus_dir is not None else None
    if corpus_root is not None and not corpus_root.is_dir():
        raise ValueError(f"corpus_dir is not a directory: {corpus_root}")
    if ingest and state_dir is None:
        raise ValueError("ingest=True needs state_dir (the ingested graph is written there)")
    if ingest_folders and not ingest:
        raise ValueError("ingest_folders is only used with ingest=True")
    if not 1 <= int(pages_in_parallel) <= 32:
        raise ValueError("pages_in_parallel must be 1 to 32")
    if ingest_budget_error is not None and not ingest:
        raise ValueError("ingest_budget_error is only used with ingest=True")
    if materials_project:
        if graph_source != "json":
            raise ValueError("materials_project only applies to knowledge-graph answers (graph_source='json')")
        if not (materials_project_api_key or "").strip():
            raise ValueError("materials_project=True needs materials_project_api_key (the environment is not read)")

    state = Path(state_dir).expanduser() if state_dir is not None else None
    settings = DeploymentSettings(profile="local", writer_identity="f2w-embedded")
    oa_settings = oa.OpenAlexSettings.from_mapping(openalex or {})
    owns_http = http_client is None
    http = http_client if http_client is not None else oa.default_http_client(oa_settings)
    cache = oa.ResponseCache(str(state / "openalex_cache.sqlite") if state is not None else ":memory:")
    if state is not None:
        state.mkdir(parents=True, exist_ok=True)
    discovery = oa.OpenAlexClient(http, cache=cache, breaker=oa.QuotaBreaker(),  # type: ignore[arg-type]
                                  settings=oa_settings)
    papers = _paper_services(state, http, oa_settings, discovery) if state is not None else None
    authority = SourceAccessAuthority()
    literature = LiteratureToolset(discovery, papers.reader if papers is not None else None,
                                   scope_provider=authority_scope_provider(authority),
                                   library_proxy_prefix=library_proxy_prefix)
    vision = None
    if papers is not None:
        from .modules.embedded import AcquiringPaperSource, LangChainTextModel
        from .modules.vision.classification import ChatAdapter
        from .modules.vision.tools import StoredPaperSource, VisionToolset, figure_scope_provider

        vision = VisionToolset(AcquiringPaperSource(papers.acquirer,
                                                    StoredPaperSource(papers.store, papers.index, papers.parse)),
                               scope_provider=figure_scope_provider(authority),
                               model=ChatAdapter(LangChainTextModel(chat_model)))
    bundled = paths if graph_source == "json" else ()
    ingest_service = None
    if ingest:
        from .modules.embedded import model_name
        from .modules.embedded_ingest import IngestService

        ingest_service = IngestService(state, chat_model, papers=papers, trusted_folders=ingest_folders,  # type: ignore[arg-type]
                                       fetch=discovery.fetch, model_label=model_name(chat_model),
                                       budget_error=ingest_budget_error, extract_workers=int(pages_in_parallel),
                                       library_proxy_prefix=library_proxy_prefix)

    def graph_files() -> list[Path]:
        return [*bundled, *(ingest_service.graph_files() if ingest_service is not None else ())]

    def retrieval_service(files: tuple[str, ...]) -> LegacyRetrievalService:
        return LegacyRetrievalService(settings=RetrievalSettings(
            graph_files=files, graph_source="json", source_rag=False, live_tiled=False,
            chat_client=LangChainChatClient(chat_model), retrieval_backend=retrieval_backend,
            materials_project=materials_project,
            materials_project_api_key=materials_project_api_key if materials_project else None))

    retrieval: object
    if ingest_service is not None:  # the graph list grows as papers are ingested: reads follow it (B4)
        from .modules.embedded import LiveRetrieval

        retrieval = LiveRetrieval(graph_files, retrieval_service)
        knowledge = _knowledge_operations(graph_files, corpus_root, always=True)
    elif graph_source == "json":
        retrieval = SerializedRetrieval(retrieval_service(tuple(str(p) for p in paths)))
        knowledge = _knowledge_operations(lambda: list(paths), corpus_root)
    else:
        retrieval = NoGraphRetrieval()
        knowledge = _knowledge_operations(lambda: [], corpus_root)
    from .modules.agent_runtime.executor import RuntimeLimits

    limits = RuntimeLimits(max_retries=0)
    direct = RuntimeLimits(max_retries=0, max_output_chars=int(max_result_chars) if max_result_chars else 10**12)
    application = F2WApplication(settings=settings, retrieval=retrieval, chat_model=ThreadedChatModel(chat_model),
                                 literature=literature, evidence=evidence if evidence is not None else InMemoryEvidenceSink(),
                                 knowledge=knowledge, vision=vision, limits=limits, direct_limits=direct,
                                 ingest=_ingest_tools(ingest_service), provider="host", name="f2w-embedded")
    lookup = GraphLookup(graph_files) if ingest_service is not None else (
        GraphLookup(paths) if graph_source == "json" else None)
    client = F2WClient(application, owns_application=True, graph_lookup=lookup)
    return EmbeddedClient(client, chat_model=chat_model, graph_source=graph_source, graph_paths=paths,
                          state_dir=state, http_to_close=http if owns_http else None,
                          materials_project=materials_project, papers=papers,
                          corpus_audit=corpus_root is not None, ingest=ingest_service)


def _ingest_tools(service: object) -> Any:  # noqa: ANN401  # Any: IngestTools, imported lazily
    """The delegate's ingest tools (planning and status only) over ``service``, or ``None``."""
    if service is None:
        return None
    from .modules.embedded_ingest import IngestTools

    return IngestTools(service)  # type: ignore[arg-type]


@dataclass(frozen=True)
class _PaperServices:
    """The paper store under ``state_dir/papers`` and the services over it (one set per embedded client)."""

    store: Any
    index: Any
    parse: Any
    acquirer: Any
    reader: PaperReader


def _paper_services(state: Path, http: object, settings: object, openalex: object) -> _PaperServices:
    """Paper services over ``state/papers``: open-access acquisition, Docling parsing (``[parser]`` extra)."""
    from .modules.literature.acquire import PaperAcquirer
    from .modules.literature.legacy import LegacyIndex
    from .modules.literature.parse_service import ParseService
    from .modules.literature.reading import PaperReader
    from .modules.literature.safe_fetch import SafeFetcher
    from .modules.literature.store import FileDocumentStore

    store = FileDocumentStore(state / "papers")
    index = LegacyIndex(store)
    parse = ParseService(store)
    acquirer = PaperAcquirer(store, index, SafeFetcher(http), http, settings,  # type: ignore[arg-type]
                             openalex=openalex)
    return _PaperServices(store, index, parse, acquirer, PaperReader(store, index, parse, acquirer))


def _knowledge_operations(graph_paths: Callable[[], Sequence[Path]], corpus_dir: Path | None, *,
                          always: bool = False) -> Any:  # noqa: ANN401  # Any: KnowledgeOperations, imported lazily
    """The knowledge-graph analysis tools over ``graph_paths()`` and the corpus audit over ``corpus_dir``.

    ``graph_paths`` is called on each use (an ingesting client's list grows). ``None`` when there is neither a graph
    nor a corpus directory (nothing to analyse), unless ``always`` (graphs may appear later).
    """
    if not graph_paths() and corpus_dir is None and not always:
        return None
    from .modules.operations.corpus import CorpusAuditTool
    from .modules.operations.knowledge import (
        KnowledgeOperations,
        directory_corpus_names,
        directory_corpus_resolver,
    )

    corpus = CorpusAuditTool(directory_corpus_resolver(corpus_dir)) if corpus_dir is not None else None
    return KnowledgeOperations.from_graph_files(lambda: [str(p) for p in graph_paths()], corpus=corpus,
                                                corpora=directory_corpus_names(corpus_dir) if corpus_dir else None)
