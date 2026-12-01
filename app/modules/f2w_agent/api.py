"""FastAPI bridge for the FAIR2WISE 3-agent chat loop."""
from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
import contextlib
import contextvars
import copy
from dataclasses import dataclass, field
from dataclasses import replace as dataclass_replace
from datetime import UTC
import json
import logging
import os
from pathlib import Path
import re
import shutil
from typing import TYPE_CHECKING, Any, Protocol, cast
import uuid

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from .. import kg_rag_api as krag
from .. import tracing
from ...api.auth import undeclared_routes, warn_if_exposed
from ...api.legacy_ui import build_guard, ui_context, ui_optional_context
from ...api.origin_gate import OriginGateMiddleware
from ...api.sessions import TiledSessionStore, install_session_routes
from ...api.source_text import capture_turn, note_paper_evidence, note_retrieval
from ...api.upload_limits import LEGACY_MAX_BODY_BYTES, MaxBodySizeMiddleware
from ..agent_runtime.llm_gate import BudgetPort
from ..contracts.context import DeploymentProfile, RequestContext
from ..contracts.errors import ContractError, ErrorCode
from ..contracts.json_types import Untyped
from ..graph import kg_update
from ..graph.backends.tiled_lookup import (
    CITE_FOCUS_HOPS,
    TILED_GRAPH_ID,
    coerce_local_tiled_uri,
    load_tiled_config,
    lookup_experiment_identity,
    probe_tiled_status,
    resolve_tiled_node_id,
    tiled_neighborhood_ids,
)
from ..graph.legacy_save import SaveTarget, StaleSave, TiledSaveBackend
from ..hybrid_rag.pipeline import hybrid_rag_enabled
from ..literature.legacy_download import hardened_get_json, openalex_api_key, openalex_search
from ..project_config import config_value, get_config
from ..runtime_bridge.selection import attach_read_path, attach_summary_path
from ..security.authorization import SETTINGS_DEPLOYMENT_FIELDS, StartupConfigError
from ..tracing.asgi import install as install_tracing_middleware
from .candidate_relevance import (
    filter_relevant,
    has_vocabulary,
    is_about_download,
    kg_vocabulary,
    split_decline,
)
from .coordinator import Coordinator, CoordinatorConfig
from .corpus_union import ChatCorpusUnion, ChatGraphSet
from .debate_agent import EvidenceDebateAgent
from .download_agent import (
    DEFAULT_SOURCE_ORDER,
    DownloadAgent,
    _reconstruct_abstract,
    _safe_name,
    _sanitize_openalex_search,
)
from .extractor_agent import ExtractorAgent
from .graph_sources import (
    CORPUS_NAME_RE,
    MAX_HOPS,
    NEIGHBORHOOD_MAX_NODES,
    GraphSources,
    JsonFile,
    SourceError,
    SourceGraph,
    read_only_error,
)
from .multi_kg import (
    DEFAULT_KG_QUERY_HOPS,
    DEFAULT_KG_QUERY_MAX_NODES,
    MAX_KG_QUERY_HOPS,
    clamp_kg_query_hops,
    clamp_kg_query_max_nodes,
    collect_graph_paths,
    default_json_graph_paths,
    graph_id_for_path,
    graph_label_for_id,
    normalize_graph_path,
    primary_json_graph_path,
    unique_graph_paths,
)
from .orchestrator_agent import (
    WorkflowOrchestratorAgent,
    _direct_download_request,
    _extracted_terms_followup,
    _paper_reference_followup,
)
from .paper_evidence_agent import PaperEvidenceAgent
from .paper_evidence_agent import summarize_extracted_terms
from .paper_evidence_agent import summarize_extracted_terms as _LEGACY_SUMMARIZE_EXTRACTED_TERMS
from .retrieval_agent import (
    RetrievalAgent,
    _is_conceptual_question,
    _is_numeric_claim,
    _is_ops_layout_question,
)
from .session_memory import SessionMemory
from .topic_match import question_topic_words
from .trace import (
    append_annotation,
    append_ui_events,
)
from .trace import attach_response as attach_trace_response
from .trace import (
    bind_context,
    current_turn_id,
    finish_turn,
    git_sha,
    graph_fingerprints,
    load_detail,
    note_decision,
    note_error,
    note_precheck,
    note_progress,
    note_request,
    open_turn,
    settings_snapshot,
    tracing_enabled,
)
from .workflow_state import WorkflowStateStore

if TYPE_CHECKING:
    from ...api.auth import CredentialStore
    from ..contracts.json_types import JsonValue
    from ..security.authorization import DeploymentSettings
    from ..security.tiled_identity import TiledIdentityPort

logger = logging.getLogger(__name__)

# F3.8 (T27): named limits and sentinels of this module; every value is the literal it replaced.
LLM_HELPER_TIMEOUT_SECONDS = 60  # timeout of each helper chat completion (routing, rewrite, fallback, memory)
HISTORY_CONTENT_MAX_CHARS = 4000  # longest history message content forwarded to the agents
EXTRA_FIELD_TEXT_MAX_CHARS = 800  # a longer string extra on a node is cut here and gets an ellipsis
EXTRA_FIELD_LIST_MAX_ITEMS = 24  # a longer list extra on a node is dropped
EXTRA_FIELD_DICT_MAX_ITEMS = 16  # a larger dict extra on a node is dropped
CANDIDATE_ABSTRACT_MAX_CHARS = 600  # abstract length on a pending-paper card
PUBLICATION_ABSTRACT_MAX_CHARS = 1600  # abstract length on the approved paper's publication record
MAX_CANDIDATE_PREVIEW = 5  # candidate papers listed to the user and in a candidate_search_result event
#: Most alternative terms the model may propose for a question the KG could not answer (one retry per turn).
MAX_ALTERNATIVE_TERMS = 5
MAX_DECLINED_DOWNLOAD_TOPICS = 5  # declined download topics remembered per session (oldest evicted)
DECLINED_TOPIC_OVERLAP_MIN = 0.5  # word-overlap share at which a question matches a declined topic
CANDIDATE_TITLE_MATCH_MIN = 0.5  # word-overlap share at which a reply names a candidate by its title
DEFAULT_TARGETED_MAX_PAGES = 6  # targeted-extraction page budget when the config gives none
DEFAULT_CBORG_MODEL = "lbl/cborg-chat"  # CBORG model when neither env nor config names one
DEFAULT_OLLAMA_MODEL = "deepseek-r1:70b"  # Ollama model when neither env nor config names one
DEFAULT_PREDICATE = "rel:related_to"  # predicate of a graph edge that names none
HAS_CODE_SNIPPET_PREDICATE = "rel:has_code_snippet"  # edge from a node to a linked CodeSnippet thing
CODE_SNIPPET_CATEGORY = "CodeSnippet"  # MatKG category of a code-snippet thing
UNKNOWN_NODE_TYPE = "unknown"  # lower-cased type of an unresolved stub node, hidden from search results
EMPTY_PUBLICATION_KEY = "source-title::"  # _publication_key of a record with no DOI, source or title
TILED_SOURCE_PATH = "tiled://graphql"  # source_path of a graph payload built from the Tiled lookup graph
TILED_GRAPH_LABEL = "Tiled Graph"  # graph_label fallback of a Tiled node
LEGACY_SESSION_KEY = "__legacy__"  # key of the single chat context used before session ids existed
CHAT_SESSIONS_DIRNAME = "chat_sessions"  # per-session contexts live under <workdir>/chat_sessions/<key>
SESSION_MEMORY_FILENAME = "session_memory.json"  # session memory file (legacy and per-session)
WORKFLOW_STATE_FILENAME = "workflow_state.json"  # workflow state file (legacy and per-session)

_CHAT_LABEL: contextvars.ContextVar[str] = contextvars.ContextVar(
    "f2w_chat_trace_label", default="chat"
)


@contextlib.contextmanager
def _chat_label(label: str) -> Iterator[None]:
    """Name the next ``_chat_completion`` for the trace without changing its signature."""
    token = _CHAT_LABEL.set(label)
    try:
        yield
    finally:
        _CHAT_LABEL.reset(token)


class ChatMessageInput(BaseModel):
    """One chat history turn with a user or assistant role."""
    role: str = Field(..., pattern="^(user|assistant)$")
    # Pending candidate cards intentionally have no answer text. Accept blank
    # legacy history entries here; _history_payload discards them.
    content: str = ""


class ChatRequest(BaseModel):
    """Inbound chat request including message, history, session, and graph options."""
    message: str = Field(..., min_length=1)
    messages: list[ChatMessageInput] = Field(default_factory=list)
    session_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$",
    )
    client_turn_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$",
    )
    ui_settings: dict[str, Any] | None = None
    batch_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=80,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$",
    )
    graph_source: str | None = Field(default=None, pattern="^(splash|json)$")
    json_graph_path: str | None = None
    json_graph_paths: list[str] | None = None
    source_rag: bool | None = None
    use_live_tiled: bool | None = None


class LinkedCodeSnippet(BaseModel):
    """A code snippet linked to a knowledge-graph node."""
    id: str
    label: str = ""
    function_name: str | None = None
    code_language: str | None = None
    code_snippet: str
    publications: list[dict[str, Any]] = Field(default_factory=list)
    source_type: str | None = None
    repo_url: str | None = None
    repo_owner: str | None = None
    repo_name: str | None = None
    repo_commit_sha: str | None = None
    source_file_path: str | None = None
    source_file_url: str | None = None
    source_start_line: int | None = None
    source_end_line: int | None = None


class GraphNode(BaseModel):
    """A knowledge-graph node returned to the client."""
    id: str
    label: str
    type: str
    description: str = ""
    publications: list[dict[str, Any]] = Field(default_factory=list)
    code_snippet: str | None = None
    code_language: str | None = None
    function_name: str | None = None
    linked_code_snippets: list[LinkedCodeSnippet] = Field(default_factory=list)
    graph_id: str | None = None
    graph_label: str | None = None
    formula: str | None = None
    source_papers: list[str] = Field(default_factory=list)
    properties: list[dict[str, Any]] = Field(default_factory=list)
    extra_fields: dict[str, Any] = Field(default_factory=dict)
    source_type: str | None = None
    repo_url: str | None = None
    repo_owner: str | None = None
    repo_name: str | None = None
    repo_commit_sha: str | None = None
    source_file_path: str | None = None
    source_file_url: str | None = None
    source_start_line: int | None = None
    source_end_line: int | None = None
    repository_license: str | None = None


class GraphEdge(BaseModel):
    """A directed edge between two graph nodes."""
    source: str
    target: str
    predicate: str = "rel:related_to"


class GraphPayload(BaseModel):
    """Nodes, edges, and source path for a graph view."""
    nodes: list[GraphNode]
    edges: list[GraphEdge]
    source_path: str


class ChatResponse(BaseModel):
    """Agent pipeline reply including answer, graph, and pending state."""
    status: str
    answer: str
    sufficient: bool
    node_ids: list[str]
    publications: list[dict[str, Any]] = Field(default_factory=list)
    confidence: float
    rounds: list[dict[str, Any]]
    graph: GraphPayload
    graph_source_requested: str | None = None
    graph_source_used: str | None = None
    workdir: str
    pending: dict[str, Any] | None = None
    orchestration: dict[str, Any] | None = None
    turn_id: str | None = None


class ChatActionRequest(BaseModel):
    """Yes/no decision for a pending download or extraction."""
    decision: str = Field(..., pattern="^(yes|no)$")
    kind: str | None = Field(default=None, pattern="^(download|extraction)$")
    candidate_index: int | None = Field(default=None, ge=0)
    messages: list[ChatMessageInput] = Field(default_factory=list)
    session_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$",
    )
    client_turn_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$",
    )
    parent_turn_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$",
    )
    ui_settings: dict[str, Any] | None = None
    graph_source: str | None = Field(default=None, pattern="^(splash|json)$")
    json_graph_path: str | None = None


class UiTelemetryEvent(BaseModel):
    """One browser interaction, never including draft keystrokes."""
    type: str = Field(..., min_length=1, max_length=80)
    turn_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$",
    )
    ts: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)


class UiTelemetryBatch(BaseModel):
    """Batch of UI events flushed by the browser."""
    events: list[UiTelemetryEvent] = Field(default_factory=list)


class AnnotationRequest(BaseModel):
    """Human pass/fail label for one traced turn."""
    turn_id: str = Field(..., min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
    verdict: str = Field(..., pattern="^(pass|fail)$")
    failure_tags: list[str] = Field(default_factory=list)
    note: str = ""
    annotator: str = ""
    ts: str | None = None


class GraphUploadRequest(BaseModel):
    """Uploaded MatKG JSON graph and suggested filename."""
    filename: str = "uploaded_graph.json"
    graph: dict[str, Any]


class GraphUploadResponse(BaseModel):
    """Saved uploaded graph payload and filesystem path."""
    graph: GraphPayload
    graph_path: str
    filename: str


class GraphNodeSearchRequest(BaseModel):
    """Text query and result limit for graph node search."""
    query: str = Field(..., min_length=1, max_length=500)
    limit: int = Field(default=10, ge=1, le=25)


class GraphNodeSearchResult(BaseModel):
    """One ranked graph-node search hit."""
    node: GraphNode
    score: float


class GraphNodeSearchResponse(BaseModel):
    """Node-search results with the retrieval backend used."""
    query: str
    retrieval_backend: str
    results: list[GraphNodeSearchResult] = Field(default_factory=list)


class LinkedCodeSnippetUpdate(BaseModel):
    """Upsert or unlink a linked code snippet on a node."""
    model_config = ConfigDict(populate_by_name=True)

    id: str | None = None
    label: str | None = None
    function_name: str | None = None
    code_language: str | None = None
    code_snippet: str | None = None
    action: str = Field(default="upsert", alias="_action", pattern="^(upsert|unlink)$")


class GraphRelationshipUpdate(BaseModel):
    """Add or remove a relationship incident to a node."""
    action: str = Field(..., pattern="^(add|remove)$")
    source: str = Field(..., min_length=1)
    predicate: str = Field(..., min_length=1)
    target: str = Field(..., min_length=1)


class GraphNodeUpdateRequest(BaseModel):
    """Partial patch for a splash-mode graph node."""
    label: str | None = None
    type: str | None = None
    description: str | None = None
    code_snippet: str | None = None
    publications: list[dict[str, Any]] | None = None
    linked_code_snippets: list[LinkedCodeSnippetUpdate] | None = None
    relationship_updates: list[GraphRelationshipUpdate] | None = None


class PublicationSearchRequest(BaseModel):
    """Publication search query with optional OpenAlex lookup."""
    query: str = Field(..., min_length=1)
    max_results: int = Field(default=20, ge=1, le=50)
    include_external: bool = False


class PublicationSearchResponse(BaseModel):
    """Ranked publications matching a search query."""
    status: str
    query: str
    publications: list[dict[str, Any]] = Field(default_factory=list)
    matched_node_ids: list[str] = Field(default_factory=list)
    source: str


class SessionResetResponse(BaseModel):
    """Result of clearing a chat session's memory and workflow."""
    status: str
    session_memory: str
    session_memory_has_context: bool
    workflow_state: str | None = None
    workflow_phase: str = "idle"


class SessionResetRequest(BaseModel):
    """Optional session id for a session reset."""
    session_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$",
    )


class AgentSettingsResponse(BaseModel):
    """Current agent backend, model, graph, and workflow settings."""
    backend: str
    model: str
    graph_source: str
    workflow_mode: str = "agentic"
    extraction_mode: str = "targeted"
    targeted_max_pages: int = 6
    json_graph_path: str | None = None
    json_graph_paths: list[str] = Field(default_factory=list)
    kg_query_max_nodes: int = DEFAULT_KG_QUERY_MAX_NODES
    kg_query_hops: int = DEFAULT_KG_QUERY_HOPS
    source_rag: bool = False
    use_live_tiled: bool = False
    tiled_uri: str | None = None
    tiled_api_key_set: bool = False
    tiled_status: str = "disabled"
    tiled_error: str | None = None
    available_json_graphs: list[str] = Field(default_factory=list)
    # Richer per-graph metadata (path, graph_id, label) for all KGs in storage/kg.
    available_graphs: list[dict[str, str]] = Field(default_factory=list)
    # IDs of currently selected graphs (subset of available_graphs).
    selected_graph_ids: list[str] = Field(default_factory=list)
    available_cborg_models: list[str] = Field(default_factory=list)
    default_ollama_model: str = "deepseek-r1:70b"


class AgentSettingsUpdate(BaseModel):
    """Partial update for runtime agent settings."""
    backend: str | None = Field(default=None, pattern="^(cborg|ollama)$")
    model: str | None = Field(default=None, min_length=1, max_length=200)
    graph_source: str | None = Field(default=None, pattern="^(splash|json)$")
    workflow_mode: str | None = Field(default=None, pattern="^(deterministic|agentic)$")
    extraction_mode: str | None = Field(default=None, pattern="^(full|targeted)$")
    targeted_max_pages: int | None = Field(default=None, ge=1, le=100)
    json_graph_path: str | None = None
    json_graph_paths: list[str] | None = None
    # Alternative to json_graph_paths: select graphs by graph_id.
    # When present and json_graph_paths is absent, each id is resolved to
    # the best matching path from storage/kg (highest version wins).
    selected_graph_ids: list[str] | None = None
    kg_query_max_nodes: int | None = Field(default=None, ge=10, le=1000)
    kg_query_hops: int | None = Field(default=None, ge=1, le=MAX_KG_QUERY_HOPS)
    source_rag: bool | None = None
    use_live_tiled: bool | None = None
    tiled_uri: str | None = None


ProgressEmitter = Callable[[str, str, dict[str, Any]], Awaitable[None]]

# Legacy CBORG ids that still appear in old env/localStorage values.
_CBORG_MODEL_ALIASES = {
    "google/gemini-flash": "gemini-flash",
    "google/gemini-flash-lite": "gemini-2.5-flash-lite",
    "google/gemini-pro": "gemini-pro",
    "google/gemini-flash-high": "gemini-flash-high",
    "google/gemini-pro-high": "gemini-pro-high",
    # CBORG alias gemini-flash-lite currently resolves to an unavailable Vertex preview.
    "gemini-flash-lite": "gemini-2.5-flash-lite",
}


def normalize_cborg_model(model: str | None) -> str | None:
    """Map a CBORG model name through aliases, or return it unchanged."""
    if model is None:
        return None
    cleaned = str(model).strip()
    if not cleaned:
        return cleaned
    return _CBORG_MODEL_ALIASES.get(cleaned, cleaned)


def project_root() -> Path:
    """Return the current working directory as the project root."""
    return Path.cwd()


def storage_kg_dir(root: Path | None = None) -> Path:
    """Return the storage/kg directory under the project root."""
    return (root or project_root()) / "storage" / "kg"


def list_storage_kg_json_files(root: Path | None = None) -> list[str]:
    """List relative paths of JSON graphs in storage/kg, plus the registered KG bundle paths.

    The bundle paths (``_bundle_graph_paths``) are appended only when ``root`` is ``None``; when
    storage/kg does not exist they are the whole result.
    """
    kg_dir = storage_kg_dir(root)
    if not kg_dir.is_dir():
        return _bundle_graph_paths(root)
    paths = sorted(kg_dir.glob("*.json"), key=lambda path: path.name.lower())
    base = root or project_root()
    return [
        str(path.resolve().relative_to(base.resolve())).replace("\\", "/")
        for path in paths
    ] + _bundle_graph_paths(root)


def _bundle_graph_paths(root: Path | None) -> list[str]:
    """T38 additive hook: registered KG bundles (``kgs/<name>/matkg_<name>.json``); empty when none or ``root`` is given."""
    if root is not None:
        return []
    from ..library.bundles import registered_graph_paths

    return registered_graph_paths()


def default_json_graph_path(
    *,
    configured_graph: str | None,
    available: list[str] | None = None,
    configured_graphs: Sequence[str] | None = None,
) -> str | None:
    """Pick the primary default JSON graph path from configured and available files."""
    paths = default_json_graph_paths(
        configured_graphs=configured_graphs,
        configured_graph=configured_graph,
        available=available if available is not None else list_storage_kg_json_files(),
    )
    return primary_json_graph_path(paths) or configured_graph


@dataclass
class RuntimeSettings:
    """Mutable in-process agent runtime configuration."""
    backend: str = "cborg"
    model: str = DEFAULT_CBORG_MODEL
    graph_source: str = "json"
    workflow_mode: str = "agentic"
    extraction_mode: str = "targeted"
    targeted_max_pages: int = DEFAULT_TARGETED_MAX_PAGES
    json_graph_path: str | None = None
    json_graph_paths: list[str] = field(default_factory=list)
    kg_query_max_nodes: int = DEFAULT_KG_QUERY_MAX_NODES
    kg_query_hops: int = DEFAULT_KG_QUERY_HOPS
    source_rag: bool = False
    use_live_tiled: bool = False
    tiled_uri: str | None = None


#: T25D: runtime fields kept per ALS principal (deployment-wide ones stay on the server runtime).
PERSONAL_RUNTIME_FIELDS = (
    "backend", "model", "graph_source", "json_graph_path", "json_graph_paths",
    "kg_query_max_nodes", "kg_query_hops", "source_rag", "use_live_tiled",
)
#: T25D: which personal runtime fields a PUT /settings field may change.
_UPDATE_TOUCHES = {
    "backend": ("backend", "model"),
    "model": ("model",),
    "graph_source": ("graph_source", "json_graph_path", "json_graph_paths"),
    "json_graph_path": ("json_graph_path", "json_graph_paths"),
    "json_graph_paths": ("json_graph_path", "json_graph_paths"),
    "selected_graph_ids": ("json_graph_path", "json_graph_paths"),
    "kg_query_max_nodes": ("kg_query_max_nodes",),
    "kg_query_hops": ("kg_query_hops",),
    "source_rag": ("source_rag",),
    "use_live_tiled": ("use_live_tiled",),
}
#: T25D: personal-settings key of the caller for the current request (``None``: server settings).
_SETTINGS_KEY: contextvars.ContextVar[str | None] = contextvars.ContextVar("f2w_settings_key", default=None)
#: The server-resolved context of the caller of the running chat action (T18E: the post-extraction publication
#: submits its job as that caller; a worker or a stream's own task sets it before ``service.act`` runs).
_ACTION_CTX: contextvars.ContextVar[RequestContext | None] = contextvars.ContextVar("f2w_action_ctx", default=None)
#: SSE text of the ``splash_reimport_result`` phase by publication status; ``success`` is the frozen UI's wording.
_PUBLICATION_PHASE_MESSAGES = {"success": "Splash graph store refreshed"}


@contextlib.contextmanager
def settings_scope(key: str | None) -> Iterator[None]:
    """Run the enclosed service calls with ``key``'s effective settings (T25D)."""
    token = _SETTINGS_KEY.set(key)
    try:
        yield
    finally:
        _SETTINGS_KEY.reset(token)


@dataclass
class ChatSessionContext:
    """Per-session memory, workflow, and pending-action state."""
    memory: SessionMemory
    workflow: WorkflowStateStore
    pending: dict[str, Any] | None = None
    last_orchestration: dict[str, Any] | None = None


def default_runtime_model(backend: str, configured: str | None = None) -> str:
    """Resolve the default LLM model name for the given backend.

    For CBORG the result is always a free LBL-hosted model (owner decision 2026-11-09): a configured, saved
    or environment id the policy refuses falls back to the policy's default free model (logged once per
    distinct id; the UI shows the notice).
    """
    if backend != "ollama":  # cborg (and the cborg-openai spelling)
        return _free_cborg_model(_configured_cborg_model(configured))
    if configured and str(configured).strip():
        return str(configured).strip()
    for env_name in ("KG_RAG_OLLAMA_MODEL", "KG_RAG_MODEL"):
        env_value = os.environ.get(env_name)
        if env_value and env_value.strip():
            return env_value.strip()
    return str(config_value("kg_rag.ollama.model", DEFAULT_OLLAMA_MODEL) or DEFAULT_OLLAMA_MODEL)


def _configured_cborg_model(configured: str | None) -> str:
    """The CBORG id named by the argument, the environment or config.yml, aliases applied (not yet checked)."""
    if configured and str(configured).strip():
        model = str(configured).strip()
        return normalize_cborg_model(model) or model
    for env_name in ("KG_RAG_CBORG_MODEL", "KG_RAG_MODEL", "F2W_MODEL"):
        env_value = os.environ.get(env_name)
        if env_value and env_value.strip():
            model = env_value.strip()
            return normalize_cborg_model(model) or model
    default = str(config_value("kg_rag.cborg.model", DEFAULT_CBORG_MODEL) or DEFAULT_CBORG_MODEL)
    return normalize_cborg_model(default) or default


_REFUSED_MODELS_LOGGED: set[str] = set()


def _free_cborg_model(model: str) -> str:
    """``model`` when the free-model policy allows it, else the policy's default free model (noted in the log)."""
    from ..model_policy import fallback_free_model

    chosen, replaced = fallback_free_model(model)
    if replaced and model not in _REFUSED_MODELS_LOGGED:
        _REFUSED_MODELS_LOGGED.add(model)
        logger.warning("CBORG model %r is not a free LBL-hosted model (owner decision 2026-11-09); using %r",
                       model, chosen)
    return chosen


def list_cborg_models(*, current_model: str | None = None) -> list[str]:
    """The CBORG models the Settings picker offers: configured ids the free-model policy allows, the current one first.

    ``f2w_agent.cborg_models`` (config.yml) is filtered by :mod:`app.modules.model_policy`; without a
    configured list the policy's own free list is offered. A current model the policy refuses is not listed
    (the server falls back to the default free model and the UI shows the notice).
    """
    from ..model_policy import free_cborg_models, load_policy

    policy = load_policy()
    configured = get_config("f2w_agent.cborg_models", [])
    models: list[str] = []
    seen: set[str] = set()
    if isinstance(configured, list):
        for item in configured:
            normalized = normalize_cborg_model(str(item).strip())
            if normalized and normalized not in seen and policy.is_allowed(normalized):
                seen.add(normalized)
                models.append(normalized)
    if not models:
        models = free_cborg_models()
        seen.update(models)
    if not models:
        models = [default_runtime_model("cborg")]
        seen.update(models)
    normalized_current = normalize_cborg_model(current_model)
    if normalized_current and normalized_current not in seen and policy.is_allowed(normalized_current):
        models = [normalized_current, *models]
    return models


def default_ollama_model_name() -> str:
    """Return the default Ollama model name."""
    return default_runtime_model("ollama")


def _string_value(value: object, default: str = "") -> str:
    """Coerce a value to a stripped string, or a default if empty."""
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def _optional_int(value: JsonValue) -> int | None:
    """Parse a value as int, or return None if missing or invalid."""
    if value in (None, ""):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number


_CORE_NODE_KEYS = {
    "id",
    "name",
    "label",
    "category",
    "type",
    "description",
    "definition",
    "code_description",
    "publications",
    "source_papers",
    "source_metadata",
    "context_snippets",
    "code_snippet",
    "code_language",
    "function_name",
    "authors",
    "paper_authors",
    "institutions",
    "doi",
    "journal",
    "volume",
    "issue",
    "pages_range",
    "abstract_text",
    "keywords",
    "publication_year",
    "paper_title",
    "pages",
    "formula",
    "formula_validation",
    "properties",
    "relations",
    "graph_id",
    "graph_label",
    "repo_url",
    "repo_owner",
    "repo_name",
    "repo_default_branch",
    "repo_commit_sha",
    "source_file_path",
    "source_file_url",
    "source_start_line",
    "source_end_line",
    "source_type",
    "repository_license",
    "license_warning",
    "source_score",
    "haystack",
    "outgoingLinks",
}


def _source_paper_list(raw: dict[str, Any]) -> list[str]:
    """Collect unique source-paper identifiers from a raw KG node."""
    # New-format KGs store DOIs in "papers"; old format uses "source_papers".
    papers = raw.get("source_papers") or raw.get("papers") or []
    if not isinstance(papers, list):
        papers = [papers]
    values: list[str] = []
    seen: set[str] = set()
    for paper in papers:
        text = _string_value(paper)
        if not text or text in seen:
            continue
        seen.add(text)
        values.append(text)
    return values


def _property_entries(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize MatKG property lists and Tiled GraphQL property dicts."""
    entries: list[dict[str, Any]] = []
    props = raw.get("properties")
    if isinstance(props, dict):
        for key, value in props.items():
            name = _string_value(key)
            if not name or name in {"haystack", "outgoingLinks", "relations"}:
                continue
            if value in (None, "", [], {}):
                continue
            if isinstance(value, dict) and {"property", "value"} <= set(value):
                entries.append(value)
                continue
            entries.append({"property": name, "value": value})
        return entries
    for item in props or []:
        if isinstance(item, dict) and item:
            entries.append(item)
    return entries


_IDENTITY_EXTRA_KEYS = (
    "entityType",
    "entity_type",
    "esaf",
    "esaf_number",
    "esaf_id",
    "scientist",
    "co_scientist",
    "proposal",
    "proposal_code",
    "proposal_id",
    "sample",
    "sample_code",
    "sample_id",
    "sample_name",
    "scan",
    "scan_id",
    "plan_name",
    "uid",
    "uri",
    "graphql_id",
    "nodeId",
    "node_id",
)


def _node_extra_fields(raw: dict[str, Any]) -> dict[str, Any]:
    """Copy non-core, identity, and property fields from a raw KG node."""
    extra: dict[str, Any] = {}
    for key, value in raw.items():
        if key in _CORE_NODE_KEYS or value in (None, "", [], {}):
            continue
        if isinstance(value, str):
            extra[key] = (value[:EXTRA_FIELD_TEXT_MAX_CHARS] + "…"
                          if len(value) > EXTRA_FIELD_TEXT_MAX_CHARS else value)
            continue
        if isinstance(value, (int, float, bool)):
            extra[key] = value
            continue
        if isinstance(value, list) and len(value) <= EXTRA_FIELD_LIST_MAX_ITEMS:
            extra[key] = value
            continue
        if isinstance(value, dict) and len(value) <= EXTRA_FIELD_DICT_MAX_ITEMS:
            extra[key] = value
    props = raw.get("properties")
    identity_source: dict[str, Any] = {}
    if isinstance(props, dict):
        identity_source.update(props)
    elif isinstance(props, list):
        for item in props:
            if not isinstance(item, dict):
                continue
            name = _string_value(item.get("property") or item.get("name"))
            if name:
                identity_source[name] = item.get("value")
    for key in _IDENTITY_EXTRA_KEYS:
        if extra.get(key) not in (None, "", [], {}):
            continue
        value = raw.get(key)
        if value in (None, "", [], {}):
            value = identity_source.get(key)
        if value in (None, "", [], {}):
            continue
        extra[key] = value
    if extra.get("entityType") in (None, "", [], {}):
        category = _string_value(raw.get("category") or raw.get("type"))
        if category in {"ESAF", "Proposal", "Sample", "BlueskyRun"}:
            extra["entityType"] = category
    return extra


def _provenance_kwargs(raw: dict[str, Any]) -> dict[str, Any]:
    """Extract code-provenance fields from a raw node dict."""
    return {
        "source_type": _string_value(raw.get("source_type")) or None,
        "repo_url": _string_value(raw.get("repo_url")) or None,
        "repo_owner": _string_value(raw.get("repo_owner")) or None,
        "repo_name": _string_value(raw.get("repo_name")) or None,
        "repo_commit_sha": _string_value(raw.get("repo_commit_sha")) or None,
        "source_file_path": _string_value(raw.get("source_file_path")) or None,
        "source_file_url": _string_value(raw.get("source_file_url")) or None,
        "source_start_line": _optional_int(raw.get("source_start_line")),
        "source_end_line": _optional_int(raw.get("source_end_line")),
    }


def _split_display_node_id(node_id: str, graph_ids: Sequence[str]) -> tuple[str | None, str]:
    """Split a graph_id:local_id display id if a known graph prefix is present."""
    cleaned = str(node_id or "").strip()
    for gid in sorted((str(item) for item in graph_ids if str(item)), key=len, reverse=True):
        prefix = f"{gid}:"
        remainder = cleaned[len(prefix):].strip() if cleaned.startswith(prefix) else ""
        if remainder:
            return gid, remainder
    return None, cleaned


_CITED_GRAPH_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,119}:\s+(\S.*)$", re.S)


def strip_cited_graph_tag(node_id: str) -> str | None:
    """The node name of a ``<graph_id>: <name>`` citation text, or ``None`` when ``node_id`` is not one.

    The answer cites ``[KG: <graph_id>: <name>]`` (``kg: RSoXS Measurement of CDW`` for a session graph file
    ``kg.json``). A real node id never has whitespace after its first colon, so the tag is a read-back of the citation
    and the part after it is the node. Only used after the exact id failed to resolve.
    """
    match = _CITED_GRAPH_TAG_RE.match(str(node_id or "").strip())
    return match.group(1).strip() if match else None


def _tag_graph_node(node: GraphNode, graph_path: Path, graph_id: str | None = None) -> GraphNode:
    """Fill graph_id and graph_label on a node from its source path."""
    gid = _string_value(graph_id) or graph_id_for_path(str(graph_path))
    node.graph_id = node.graph_id or gid
    node.graph_label = node.graph_label or graph_label_for_id(str(node.graph_id))
    return node


def resolve_graph_node(
    node_id: str,
    *,
    fallback_path: Path,
    graph_paths_by_id: dict[str, Path] | None = None,
) -> GraphNode | None:
    """Look up a graph node by display id across mapped graph files."""
    mapping = dict(graph_paths_by_id or {})
    fallback_id = graph_id_for_path(str(fallback_path))
    if fallback_id not in mapping:
        mapping[fallback_id] = fallback_path
    gid, raw_id = _split_display_node_id(node_id, list(mapping.keys()))
    search_order: list[tuple[str, Path, str]] = []
    if gid and gid in mapping:
        search_order.append((gid, mapping[gid], raw_id))
    search_order.append((fallback_id, fallback_path, node_id))
    if raw_id != node_id:
        search_order.append((fallback_id, fallback_path, raw_id))
    for other_id, path in mapping.items():
        search_order.append((other_id, path, raw_id))
        if raw_id != node_id:
            search_order.append((other_id, path, node_id))
    seen: set[tuple[str, str]] = set()
    stripped = strip_cited_graph_tag(node_id)
    if stripped and stripped not in (node_id, raw_id):
        for other_id, path in mapping.items():
            search_order.append((other_id, path, stripped))
    for graph_key, path, lookup_id in search_order:
        key = (str(path), lookup_id)
        if key in seen or not lookup_id:
            continue
        seen.add(key)
        node = graph_node_from_file(path, lookup_id)
        if node is None:
            continue
        return _tag_graph_node(node, path, graph_key)
    return None


def _safe_candidate_filename(candidate: dict[str, Any]) -> str:
    """Expected downloaded PDF filename for an OpenAlex candidate summary."""
    return f"{_safe_name(candidate)}.pdf"


_PUBLICATION_FIELDS = (
    "source_paper",
    "publication_year",
    "paper_title",
    "authors",
    "institutions",
    "doi",
    "journal",
    "volume",
    "issue",
    "pages_range",
    "abstract_text",
    "keywords",
)

_DOI_PDF_FILENAME_RE = re.compile(r"^(10\.\d{4,})[_/](.+)\.pdf$", re.I)
# Wiley-style PDF names omit the DOI slash: 10.1002/aenm.201702831 → 10.1002aenm.201702831.pdf
_DOI_PDF_FILENAME_STRIPPED_RE = re.compile(r"^(10\.\d{4,})([a-z][a-z0-9]*\.\d+)\.pdf$", re.I)
_ARXIV_PDF_FILENAME_RE = re.compile(r"^(?:arxiv[_-]?)?(\d{4}\.\d{4,5}(?:v\d+)?)\.pdf$", re.I)


def _doi_from_pdf_filename(source: str) -> str | None:
    """Parse a DOI from a PDF filename if the name matches a known pattern."""
    doi_match = _DOI_PDF_FILENAME_RE.match(source)
    if doi_match:
        return f"{doi_match.group(1)}/{doi_match.group(2)}"
    stripped_match = _DOI_PDF_FILENAME_STRIPPED_RE.match(source)
    if stripped_match:
        return f"{stripped_match.group(1)}/{stripped_match.group(2)}"
    return None


def _publication_from_source_identifier(source: str) -> dict[str, Any]:
    """Derive stable identifiers from source filenames without inventing metadata."""
    clean_source = str(source or "").strip()
    publication: dict[str, Any] = {"source_paper": clean_source} if clean_source else {}
    doi = _doi_from_pdf_filename(clean_source)
    if doi:
        publication["doi"] = doi
        return publication
    arxiv_match = _ARXIV_PDF_FILENAME_RE.match(clean_source)
    if arxiv_match:
        publication["doi"] = f"arXiv:{arxiv_match.group(1)}"
    return publication


def _publication_key(publication: dict[str, Any]) -> str:
    """Build a stable merge key for a publication dict from DOI or source/title."""
    doi = str(publication.get("doi") or "").strip().lower()
    if doi:
        return f"doi:{doi}"
    source = str(publication.get("source_paper") or "").strip().lower()
    title = str(publication.get("paper_title") or "").strip().lower()
    return f"source-title:{source}:{title}"


def _node_publications(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize publication dicts stored on a raw KG node."""
    publications: list[dict[str, Any]] = []
    has_explicit_publications = "publications" in raw and isinstance(raw.get("publications"), list)
    for pub in raw.get("publications") or []:
        if not isinstance(pub, dict):
            continue
        clean = {field: pub.get(field) for field in _PUBLICATION_FIELDS if pub.get(field) not in (None, "", [])}
        source = clean.get("source_paper")
        if source and not clean.get("doi"):
            clean = {**_publication_from_source_identifier(str(source)), **clean}
        pages = pub.get("pages")
        if isinstance(pages, list) and pages:
            clean["pages"] = pages
        if clean:
            publications.append(clean)
    if has_explicit_publications:
        return publications
    if publications:
        return publications

    source_metadata = raw.get("source_metadata") or {}
    if isinstance(source_metadata, dict):
        for source, meta in source_metadata.items():
            if not isinstance(meta, dict):
                continue
            clean = {field: meta.get(field) for field in _PUBLICATION_FIELDS if meta.get(field) not in (None, "", [])}
            source_text = str(source).strip()
            if source_text:
                clean = {**_publication_from_source_identifier(source_text), **clean}
            if clean:
                publications.append(clean)
    if publications:
        return publications

    # New-format KGs store DOIs in "papers"; old format uses "source_papers".
    source_papers = raw.get("source_papers") or raw.get("papers") or []
    if not isinstance(source_papers, list):
        source_papers = [source_papers]
    source_papers = [str(source).strip() for source in source_papers if str(source).strip()]
    if len(set(source_papers)) <= 1:
        clean = {field: raw.get(field) for field in _PUBLICATION_FIELDS if raw.get(field) not in (None, "", [])}
        if source_papers and "source_paper" not in clean:
            clean = {**_publication_from_source_identifier(source_papers[0]), **clean}
        if clean:
            publications.append(clean)
    elif source_papers:
        for source in sorted(set(source_papers)):
            publications.append(_publication_from_source_identifier(source))
    return publications


def _merge_publication_pages(existing: dict[str, Any], incoming: dict[str, Any]) -> None:
    """Append incoming page numbers onto an existing publication dict."""
    incoming_pages = incoming.get("pages")
    if not isinstance(incoming_pages, list):
        return
    current = existing.get("pages")
    if not isinstance(current, list):
        current = []
    merged_pages = list(current)
    for page in incoming_pages:
        if page not in merged_pages:
            merged_pages.append(page)
    if merged_pages:
        existing["pages"] = merged_pages


def _publications_for_graph_node(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect publication records tied to a KG node, including snippet sources."""
    merged: dict[str, dict[str, Any]] = {}

    def add_publication(publication: dict[str, Any]) -> None:
        """Merge one publication into the node's publication map by key."""
        key = _publication_key(publication)
        if not key or key == EMPTY_PUBLICATION_KEY:
            return
        existing = merged.get(key)
        if existing is None:
            merged[key] = dict(publication)
            return
        for pub_field in _PUBLICATION_FIELDS:
            if not existing.get(pub_field) and publication.get(pub_field):
                existing[pub_field] = publication[pub_field]
        _merge_publication_pages(existing, publication)

    for publication in _node_publications(raw):
        add_publication(publication)

    for snippet in raw.get("context_snippets") or []:
        if not isinstance(snippet, dict):
            continue
        source = str(snippet.get("source_paper") or "").strip()
        if not source:
            continue
        entry: dict[str, Any] = _publication_from_source_identifier(source)
        page = snippet.get("page")
        if page is not None:
            entry["pages"] = [page]
        add_publication(entry)

    source_papers = raw.get("source_papers") or []
    if not isinstance(source_papers, list):
        source_papers = [source_papers]
    for source in source_papers:
        source_text = str(source).strip()
        if source_text:
            add_publication(_publication_from_source_identifier(source_text))

    return sorted(
        merged.values(),
        key=lambda pub: (
            str(pub.get("paper_title") or pub.get("source_paper") or "").lower(),
            str(pub.get("doi") or "").lower(),
        ),
    )


#: Supporting text passages (``context_snippets``) delivered per paper on the single-node record: at most this many
#: per paper, each cut to ``EVIDENCE_SNIPPET_MAX_CHARS`` characters, and ``EVIDENCE_NODE_MAX_SNIPPETS`` per node, so the
#: additive ``publications[].snippets`` field stays bounded (``snippet_count`` carries the uncapped number).
EVIDENCE_SNIPPETS_PER_PAPER = 20
EVIDENCE_SNIPPET_MAX_CHARS = 1200
EVIDENCE_NODE_MAX_SNIPPETS = 100


def _attach_evidence_snippets(publications: list[dict[str, Any]], raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Add ``snippets`` (``[{text, page?}]``) and ``snippet_count`` to the publication each snippet comes from.

    Reads only what the node stores (``context_snippets`` entries with ``text`` and ``source_paper``); a snippet whose
    paper has no publication on the node, an empty one, or a repeated one is skipped, and a paper without snippets
    gets neither field. Nothing is invented.
    """
    snippets = raw.get("context_snippets")
    if not isinstance(snippets, list) or not snippets:
        return publications
    by_source: dict[str, dict[str, Any]] = {}
    by_key: dict[str, dict[str, Any]] = {}
    for publication in publications:
        source = str(publication.get("source_paper") or "").strip().lower()
        if source:
            by_source.setdefault(source, publication)
        by_key.setdefault(_publication_key(publication), publication)
    seen: set[tuple[int, str]] = set()
    kept = 0
    for snippet in snippets:
        if not isinstance(snippet, dict):
            continue
        text = str(snippet.get("text") or "").strip()
        source = str(snippet.get("source_paper") or "").strip()
        if not text or not source:
            continue
        target = by_source.get(source.lower()) or by_key.get(_publication_key(_publication_from_source_identifier(source)))
        if target is None:
            continue
        marker = (id(target), text)
        if marker in seen:
            continue
        seen.add(marker)
        target["snippet_count"] = int(target.get("snippet_count") or 0) + 1
        current = target.setdefault("snippets", [])
        if len(current) >= EVIDENCE_SNIPPETS_PER_PAPER or kept >= EVIDENCE_NODE_MAX_SNIPPETS:
            continue
        entry: dict[str, Any] = {"text": text if len(text) <= EVIDENCE_SNIPPET_MAX_CHARS
                                 else text[:EVIDENCE_SNIPPET_MAX_CHARS - 1].rstrip() + "\u2026"}
        page = snippet.get("page")
        if isinstance(page, int) and not isinstance(page, bool) and page >= 0:
            entry["page"] = page
        entry["kind"] = "located" if snippet.get("kind") == "located" else "quoted"
        current.append(entry)
        kept += 1
    return publications


def _evidence_items(edge: dict[str, Any]) -> list[dict[str, Any]]:
    """The evidence of one stored edge as ``[{text, page?, kind}]``: its structured ``evidence`` list, else ``has_evidence``.

    A string from an older file (``has_evidence`` split on ``"; "``) has no page and the kind ``unknown``. Empty and repeated
    sentences are skipped. Nothing is invented.
    """
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    structured = edge.get("evidence")
    sources: list[Any] = list(structured) if isinstance(structured, list) and structured else \
        [part for part in str(edge.get("has_evidence") or "").split("; ")]
    for item in sources:
        text = str((item.get("text") if isinstance(item, dict) else item) or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        entry: dict[str, Any] = {"text": text, "kind": "unknown"}
        if isinstance(item, dict):
            page = item.get("page")
            if isinstance(page, int) and not isinstance(page, bool) and page >= 0:
                entry["page"] = page
            if item.get("kind") in ("located", "quoted"):
                entry["kind"] = item["kind"]
            if isinstance(item.get("source_paper"), str) and item["source_paper"]:
                entry["source_paper"] = item["source_paper"]
        items.append(entry)
    return items


def _with_relationship_evidence(extra: dict[str, Any], graph_data: dict[str, Any] | None, node_id: str,
                                include_evidence: bool) -> dict[str, Any]:
    """Add ``relationship_evidence`` to a single-node record's ``extra_fields`` (an untyped key; the wire model is unchanged)."""
    if include_evidence and graph_data is not None:
        found = _relationship_evidence(graph_data, node_id)
        if found:
            extra["relationship_evidence"] = found
    return extra


def _relationship_evidence(graph_data: dict[str, Any], node_id: str) -> list[dict[str, Any]]:
    """Per relationship of a node: ``{source, predicate, target, evidence_count, evidence}`` for the edges with evidence.

    ``evidence_count`` is the number stored; ``evidence`` is bounded like the node's passages (at most
    ``EVIDENCE_SNIPPETS_PER_PAPER`` per relationship, ``EVIDENCE_SNIPPET_MAX_CHARS`` characters each and
    ``EVIDENCE_NODE_MAX_SNIPPETS`` per node). The disclosure layer drops the text unless the deployment opts in.
    """
    _, edges = _kg_raw_parts(graph_data)
    out: list[dict[str, Any]] = []
    kept = 0
    for edge in edges if isinstance(edges, list) else []:
        if not isinstance(edge, dict) or node_id not in (edge.get("subject"), edge.get("object")):
            continue
        items = _evidence_items(edge)
        if not items:
            continue
        shown: list[dict[str, Any]] = []
        for item in items:
            if len(shown) >= EVIDENCE_SNIPPETS_PER_PAPER or kept >= EVIDENCE_NODE_MAX_SNIPPETS:
                break
            text = item["text"]
            shown.append({**item, "text": text if len(text) <= EVIDENCE_SNIPPET_MAX_CHARS
                          else text[:EVIDENCE_SNIPPET_MAX_CHARS - 1].rstrip() + "\u2026"})
            kept += 1
        out.append({"source": _string_value(edge.get("subject")), "predicate": _string_value(edge.get("predicate")),
                    "target": _string_value(edge.get("object")), "evidence_count": len(items), "evidence": shown})
    return out


def _is_code_snippet_raw(raw: dict[str, Any]) -> bool:
    """Return True if a raw node looks like a code-snippet entity."""
    category = _string_value(raw.get("category") or raw.get("type")).lower()
    return category == "codesnippet" or bool(str(raw.get("code_snippet") or "").strip())


def _linked_code_snippets_from_data(data: dict[str, Any], node_id: str) -> list[LinkedCodeSnippet]:
    """Collect CodeSnippet things associated with a node."""
    linked_ids: set[str] = set()
    raw_nodes_all, associations = _kg_raw_parts(data)
    if isinstance(associations, list):
        for raw in associations:
            if not isinstance(raw, dict):
                continue
            source = _string_value(raw.get("subject") or raw.get("source"))
            target = _string_value(raw.get("object") or raw.get("target"))
            if source == node_id and target:
                linked_ids.add(target)
            elif target == node_id and source:
                linked_ids.add(source)

    raw_nodes = raw_nodes_all
    by_id: dict[str, dict[str, Any]] = {}
    if isinstance(raw_nodes, list):
        for raw in raw_nodes:
            if isinstance(raw, dict):
                raw_id = _string_value(raw.get("id"))
                if raw_id:
                    by_id[raw_id] = raw

    snippets: list[LinkedCodeSnippet] = []
    for linked_id in sorted(linked_ids):
        raw = by_id.get(linked_id)
        if raw is None or not _is_code_snippet_raw(raw):
            continue
        code = str(raw.get("code_snippet") or "").strip()
        if not code:
            continue
        snippets.append(
            LinkedCodeSnippet(
                id=linked_id,
                label=_string_value(raw.get("name") or raw.get("label"), linked_id),
                function_name=_string_value(raw.get("function_name")) or None,
                code_language=_string_value(raw.get("code_language")) or None,
                code_snippet=code,
                publications=_publications_for_graph_node(raw),
                **_provenance_kwargs(raw),
            )
        )
    return snippets


def _graph_node_from_raw(
    raw: dict[str, Any],
    *,
    include_code: bool = False,
    include_linked_code: bool = False,
    graph_data: dict[str, Any] | None = None,
    include_evidence: bool = False,
) -> GraphNode:
    """Build a GraphNode from a raw KG thing dict.

    ``include_evidence`` (single-node record only, never the whole-graph payload) adds the per-paper supporting text
    passages, bounded (:func:`_attach_evidence_snippets`).
    """
    node_id = _string_value(raw.get("id"))
    label = _string_value(raw.get("name") or raw.get("label"), node_id)
    node_type = _string_value(
        raw.get("category")
        or raw.get("type")
        or raw.get("entity_type")
        or raw.get("entityType"),
        "Entity",
    )
    description = _string_value(
        raw.get("description")
        or raw.get("definition")
        or raw.get("code_description")
    )
    code_snippet: str | None = None
    code_language = _string_value(raw.get("code_language")) or None
    function_name = _string_value(raw.get("function_name")) or None
    if include_code:
        code_text = str(raw.get("code_snippet") or "").strip()
        if code_text:
            code_snippet = code_text

    linked_code_snippets: list[LinkedCodeSnippet] = []
    if include_linked_code and graph_data is not None:
        linked_code_snippets = _linked_code_snippets_from_data(graph_data, node_id)

    formula = _string_value(raw.get("formula")) or None
    provenance = _provenance_kwargs(raw)
    return GraphNode(
        id=node_id,
        label=label,
        type=node_type,
        description=description,
        graph_id=_string_value(raw.get("graph_id")) or None,
        graph_label=_string_value(raw.get("graph_label")) or None,
        publications=(_attach_evidence_snippets(_publications_for_graph_node(raw), raw)
                      if include_evidence else _publications_for_graph_node(raw)),
        code_snippet=code_snippet,
        code_language=code_language,
        function_name=function_name,
        linked_code_snippets=linked_code_snippets,
        formula=formula,
        source_papers=_source_paper_list(raw),
        properties=_property_entries(raw),
        extra_fields=_with_relationship_evidence(_node_extra_fields(raw), graph_data, node_id, include_evidence),
        repository_license=_string_value(raw.get("repository_license")) or None,
        **provenance,
    )


_GRAPH_JSON_CACHE: dict[str, tuple[float, int, dict[str, Any]]] = {}


def _read_graph_json(graph_path: Path) -> dict[str, Any] | None:
    """Load and cache parsed JSON for a graph file, keyed by mtime and size."""
    try:
        stat = graph_path.stat()
    except OSError:  # graph file absent
        return None
    key = str(graph_path)
    cached = _GRAPH_JSON_CACHE.get(key)
    if cached and cached[0] == stat.st_mtime and cached[1] == stat.st_size:
        return cached[2]
    try:
        data = json.loads(graph_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("graph file unreadable or not JSON: %s", type(exc).__name__)
        return None
    if not isinstance(data, dict):
        return None
    _GRAPH_JSON_CACHE[key] = (stat.st_mtime, stat.st_size, data)
    return data


def graph_node_from_file(
    graph_path: Path,
    node_id: str,
    *,
    include_linked_code: bool = True,
) -> GraphNode | None:
    """Load one node from a graph JSON file by id."""
    if not graph_path.exists() or not node_id:
        return None
    data = _read_graph_json(graph_path)
    if data is None:
        return None

    raw_nodes, _ = _kg_raw_parts(data)
    if not isinstance(raw_nodes, list):
        return None
    for raw in raw_nodes:
        if not isinstance(raw, dict):
            continue
        if _string_value(raw.get("id")) == node_id:
            return _tag_graph_node(
                _graph_node_from_raw(
                    raw,
                    include_code=True,
                    include_linked_code=include_linked_code,
                    graph_data=data,
                    include_evidence=True,
                ),
                graph_path,
            )
    return None


def _clean_publication_entry(publication: dict[str, Any]) -> dict[str, Any]:
    """Keep known publication fields and fill DOI from a source identifier."""
    clean = {
        field: publication.get(field)
        for field in _PUBLICATION_FIELDS
        if publication.get(field) not in (None, "", [])
    }
    pages = publication.get("pages")
    if isinstance(pages, list) and pages:
        clean["pages"] = pages
    source = clean.get("source_paper")
    if source and not clean.get("doi"):
        clean = {**_publication_from_source_identifier(str(source)), **clean}
    return clean


def _is_temp_snippet_id(snippet_id: str | None) -> bool:
    """Return True if a snippet id is missing or a temp:/new: placeholder."""
    if not snippet_id:
        return True
    lowered = snippet_id.lower()
    return lowered.startswith("temp:") or lowered.startswith("new:")


def _new_snippet_matkg_id(*, label: str = "", function_name: str = "", code: str = "") -> str:
    """Mint a stable matkg:snippet id from label, function name, and code."""
    seed = function_name or label or "snippet"
    slug = re.sub(r"[^a-zA-Z0-9]+", "", seed)[:40] or "snippet"
    code_hash = uuid.uuid5(uuid.NAMESPACE_URL, code or slug).hex[:8]
    return f"matkg:snippet{slug}{code_hash}"


def _load_session_graph(graph_path: Path) -> dict[str, Any]:
    """Load a session graph JSON, or an empty things/associations dict."""
    if not graph_path.exists():
        return {"things": [], "associations": []}
    data = _read_graph_json(graph_path)
    if not isinstance(data, dict):
        return {"things": [], "associations": []}
    data.setdefault("things", [])
    data.setdefault("associations", [])
    return data


def _save_session_graph(graph_path: Path, data: dict[str, Any]) -> None:
    """Write a session graph JSON and drop its parse cache entry."""
    graph_path.parent.mkdir(parents=True, exist_ok=True)
    graph_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    _GRAPH_JSON_CACHE.pop(str(graph_path), None)


def _find_thing(data: dict[str, Any], node_id: str) -> dict[str, Any] | None:
    """Find a thing dict by id in graph JSON."""
    things = data.get("things") or []
    if not isinstance(things, list):
        return None
    for raw in things:
        if isinstance(raw, dict) and _string_value(raw.get("id")) == node_id:
            return raw
    return None


def _normalize_node_type(value: str) -> str:
    """Strip matkg: and rel: prefixes from a node type string.

    Raises:
        ValueError: the stripped type is empty.
    """
    cleaned = _string_value(value).replace("matkg:", "").replace("rel:", "").strip()
    if not cleaned:
        raise ValueError("Node type cannot be empty")
    # Preserve common PascalCase schema names; otherwise keep user casing/spacing trimmed.
    return cleaned


_RELATIONSHIP_CURIE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]*:[A-Za-z0-9][A-Za-z0-9_.-]*$")


def _normalize_relationship_predicate(value: str) -> str:
    """Validate a predicate and coerce a local name to a rel: CURIE.

    Raises:
        ValueError: the predicate is empty, a malformed CURIE, or a local name with no leading
            letter or digit.
    """
    cleaned = _string_value(value)
    if not cleaned:
        raise ValueError("Relationship predicate cannot be empty")
    if ":" in cleaned:
        if not _RELATIONSHIP_CURIE_RE.fullmatch(cleaned):
            raise ValueError(f"Invalid relationship predicate: {value}")
        return cleaned
    local_name = re.sub(r"[^A-Za-z0-9]+", "_", cleaned).strip("_").lower()
    if not local_name or not re.match(r"^[a-z0-9]", local_name):
        raise ValueError(f"Invalid relationship predicate: {value}")
    return f"rel:{local_name}"


def _apply_node_field_updates(
    thing: dict[str, Any],
    *,
    label: str | None,
    node_type: str | None,
    description: str | None,
    code_snippet: str | None,
    publications: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Apply editable fields onto a MatKG thing dict; return splash property patch."""
    splash_props: dict[str, Any] = {}
    if label is not None:
        thing["name"] = label
    if node_type is not None:
        previous = _string_value(thing.get("category") or thing.get("type"))
        if previous and previous != node_type and "raw_category" not in thing:
            thing["raw_category"] = previous
            splash_props["raw_category"] = previous
        thing["category"] = node_type
        thing["type"] = f"matkg:{node_type}"
        splash_props["category"] = node_type
        splash_props["type"] = f"matkg:{node_type}"
    if description is not None:
        thing["description"] = description
        splash_props["description"] = description
        if _is_code_snippet_raw(thing):
            thing["code_description"] = description
            splash_props["code_description"] = description
    if code_snippet is not None:
        thing["code_snippet"] = code_snippet
        splash_props["code_snippet"] = code_snippet
    if publications is not None:
        cleaned = [_clean_publication_entry(pub) for pub in publications if isinstance(pub, dict)]
        cleaned = [pub for pub in cleaned if pub]
        thing["publications"] = cleaned
        splash_props["publications"] = cleaned
        for pub_field in _PUBLICATION_FIELDS:
            if pub_field == "source_paper":
                continue
            if pub_field in thing and pub_field not in {"authors", "institutions", "keywords"}:
                # Clear conflicting single-source fallback scalars when replacing the list.
                if pub_field in (
                    "publication_year",
                    "paper_title",
                    "doi",
                    "journal",
                    "volume",
                    "issue",
                    "pages_range",
                    "abstract_text",
                ):
                    thing[pub_field] = None
        sources = sorted(
            {
                str(pub.get("source_paper") or "").strip()
                for pub in cleaned
                if str(pub.get("source_paper") or "").strip()
            }
        )
        thing["source_papers"] = sources
        splash_props["source_papers"] = sources
    return splash_props


def _snippet_thing_payload(
    *,
    snippet_id: str,
    label: str,
    function_name: str | None,
    code_language: str | None,
    code_snippet: str,
) -> dict[str, Any]:
    """Build a CodeSnippet thing dict for insertion into the graph."""
    return {
        "id": snippet_id,
        "name": label or function_name or snippet_id,
        "category": CODE_SNIPPET_CATEGORY,
        "type": "matkg:CodeSnippet",
        "description": "",
        "function_name": function_name,
        "code_language": code_language,
        "code_snippet": code_snippet,
        "publications": [],
        "source_papers": [],
        "context_snippets": [],
        "properties": [],
    }


def _kg_raw_parts(data: dict[str, Any]) -> tuple[list[Any], list[Any]]:
    """Return (raw_nodes, raw_edges) for old and new MatKG JSON formats.

    Reads ``things``/``associations`` (old) or ``nodes``/``edges`` (new).
    """
    raw_nodes = data.get("things") or data.get("nodes") or []
    raw_edges = data.get("associations") or data.get("edges") or []
    return raw_nodes, raw_edges


def graph_payload_from_file(graph_path: Path) -> GraphPayload:
    """Load a MatKG JSON file into the compact UI graph contract.

    Raises:
        OSError: the file cannot be read.
        json.JSONDecodeError: the file is not JSON.
    """
    with graph_path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)

    raw_nodes, raw_edges = _kg_raw_parts(data)
    nodes: list[GraphNode] = []
    edges: list[GraphEdge] = []

    if isinstance(raw_nodes, list):
        for raw in raw_nodes:
            if not isinstance(raw, dict):
                continue
            node_id = _string_value(raw.get("id"))
            if not node_id:
                continue
            node = _graph_node_from_raw(raw)
            nodes.append(_tag_graph_node(node, graph_path))

    if isinstance(raw_edges, list):
        for raw in raw_edges:
            if not isinstance(raw, dict):
                continue
            source = _string_value(raw.get("subject") or raw.get("source"))
            target = _string_value(raw.get("object") or raw.get("target"))
            if not source or not target:
                continue
            edges.append(
                GraphEdge(
                    source=source,
                    target=target,
                    predicate=_string_value(raw.get("predicate"), DEFAULT_PREDICATE),
                )
            )

    return GraphPayload(nodes=nodes, edges=edges, source_path=str(graph_path))


def graph_subset_from_file(graph_path: Path, node_ids: list[str]) -> dict[str, Any]:
    """Return the induced subgraph (nodes + internal edges) for the given ids.

    Used to stream retrieved nodes to the UI as soon as retrieval finishes,
    before the slower download/extraction steps run.
    """
    wanted = [str(n) for n in node_ids if str(n)]
    empty: dict[str, Any] = {"nodes": [], "edges": []}
    if not wanted or not graph_path.exists():
        return empty

    # Use the shared JSON cache to avoid re-parsing the same (potentially large)
    # KG file on every chat message.  _read_graph_json validates mtime+size so
    # edits are picked up automatically.
    data = _read_graph_json(graph_path)
    if data is None:
        return empty

    wanted_set = set(wanted)
    raw_nodes, raw_edges_all = _kg_raw_parts(data)
    by_id: dict[str, dict[str, Any]] = {}
    if isinstance(raw_nodes, list):
        for raw in raw_nodes:
            if isinstance(raw, dict):
                node_id = _string_value(raw.get("id"))
                if node_id in wanted_set:
                    by_id[node_id] = raw

    # Preserve the retrieval order of the selected ids.
    nodes: list[dict[str, Any]] = []
    for node_id in wanted:
        raw = by_id.get(node_id)
        if raw is None:
            continue
        node = _graph_node_from_raw(
            raw,
            include_code=True,
            include_linked_code=True,
            graph_data=data,
        )
        nodes.append(_model_to_jsonable(node))

    present = {node["id"] for node in nodes}
    edges: list[dict[str, Any]] = []
    raw_edges = raw_edges_all
    if isinstance(raw_edges, list):
        for raw in raw_edges:
            if not isinstance(raw, dict):
                continue
            source = _string_value(raw.get("subject") or raw.get("source"))
            target = _string_value(raw.get("object") or raw.get("target"))
            if source in present and target in present:
                edges.append(
                    {
                        "source": source,
                        "target": target,
                        "predicate": _string_value(raw.get("predicate"), DEFAULT_PREDICATE),
                    }
                )

    return {"nodes": nodes, "edges": edges}


def graph_subset_from_lookup(
    kg: object, wanted: Sequence[str], *, hops: int = CITE_FOCUS_HOPS, max_nodes: int | None = None,
) -> dict[str, Any]:
    """:func:`graph_subset_and_cut` without the truncation flag."""
    return graph_subset_and_cut(kg, wanted, hops=hops, max_nodes=max_nodes)[0]


def graph_subset_and_cut(
    kg: object, wanted: Sequence[str], *, hops: int = CITE_FOCUS_HOPS, max_nodes: int | None = None,
) -> tuple[dict[str, Any], bool]:
    """Serialize an in-memory lookup graph (Tiled) into the UI node contract.

    The wanted ids are first widened to their ``hops`` neighborhood (default ``CITE_FOCUS_HOPS``;
    ``tiled_neighborhood_ids``), keeping at most ``max_nodes`` nodes when given; when that yields nothing, each wanted id is resolved
    on its own. Returns ``{"nodes": [], "edges": []}`` when nothing resolves. The flag is true when ``max_nodes`` dropped nodes.
    """
    wanted_ids = [str(node_id) for node_id in wanted if str(node_id).strip()]
    empty: dict[str, Any] = {"nodes": [], "edges": []}
    nodes_map = getattr(kg, "nodes", {}) or {}
    if not wanted_ids or not isinstance(nodes_map, dict):
        return empty, False

    expanded = tiled_neighborhood_ids(kg, wanted_ids, hops=hops)
    cut = max_nodes is not None and len(expanded) > max_nodes
    if max_nodes is not None:
        expanded = expanded[:max_nodes]
    if not expanded:
        expanded = []
        seen: set[str] = set()
        for node_id in wanted_ids:
            resolved = resolve_tiled_node_id(kg, node_id) or (node_id if node_id in nodes_map else None)
            if not resolved or resolved in seen:
                continue
            seen.add(resolved)
            expanded.append(resolved)
    if not expanded:
        return empty, False

    nodes: list[dict[str, Any]] = []
    for node_id in expanded:
        raw = nodes_map.get(node_id)
        if not isinstance(raw, dict):
            continue
        payload = dict(raw)
        payload.setdefault("id", node_id)
        payload.setdefault("graph_id", getattr(kg, "graph_id", TILED_GRAPH_ID))
        payload.setdefault("graph_label", getattr(kg, "graph_label", TILED_GRAPH_LABEL))
        node = _graph_node_from_raw(payload)
        dumped = _model_to_jsonable(node)
        dumped["graph_id"] = dumped.get("graph_id") or payload.get("graph_id")
        dumped["graph_label"] = dumped.get("graph_label") or payload.get("graph_label")
        nodes.append(dumped)

    present = {node["id"] for node in nodes}
    edges: list[dict[str, Any]] = []
    for source, outgoing in (getattr(kg, "out_edges", {}) or {}).items():
        if source not in present:
            continue
        if not isinstance(outgoing, list):
            continue
        for edge in outgoing:
            if not isinstance(edge, dict):
                continue
            target = _string_value(edge.get("object") or edge.get("target"))
            if target not in present:
                continue
            edges.append(
                {
                    "source": source,
                    "target": target,
                    "predicate": _string_value(edge.get("predicate"), DEFAULT_PREDICATE),
                }
            )
    return {"nodes": nodes, "edges": edges}, cut


def graph_neighborhood_from_lookup(kg: object, node_id: str, hops: int = CITE_FOCUS_HOPS) -> GraphPayload:
    """Tiled identity subgraph for cite-click / node select (default 3 hops).

    ``hops`` is clamped to 1..``MAX_HOPS`` and the node count capped at ``NEIGHBORHOOD_MAX_NODES``,
    as for the JSON graph sources.
    """
    return graph_neighborhood_and_cut(kg, node_id, hops)[0]


def graph_neighborhood_and_cut(kg: object, node_id: str, hops: int = CITE_FOCUS_HOPS) -> tuple[GraphPayload, bool]:
    """:func:`graph_neighborhood_from_lookup` plus whether the node cap cut the neighborhood."""
    subset, cut = graph_subset_and_cut(
        kg, [node_id], hops=max(1, min(int(hops), MAX_HOPS)), max_nodes=NEIGHBORHOOD_MAX_NODES)
    payload = GraphPayload(
        nodes=subset.get("nodes") or [],
        edges=subset.get("edges") or [],
        source_path=TILED_SOURCE_PATH,
    )
    return payload, cut


def query_graph_payload(
    *,
    selected_ids: Sequence[str],
    selected_hits: Sequence[Any] | None = None,
    graph_path: Path,
    graph_paths_by_id: dict[str, Path] | None = None,
    graphs_by_id: dict[str, Any] | None = None,
) -> GraphPayload:
    """Induced query subgraph across selected KGs — never a concatenated full dump.

    Identity is ``(graph_id, node id)``. Duplicate ids from two graphs are
    qualified as ``{graph_id}:{id}`` so the viewer can show both.
    """
    path_map = dict(graph_paths_by_id or {})
    fallback_id = graph_id_for_path(str(graph_path))
    fallback_label = graph_label_for_id(fallback_id)
    if fallback_id not in path_map:
        path_map[fallback_id] = graph_path

    hits: list[dict[str, str]] = []
    if isinstance(selected_hits, list) and selected_hits:
        for raw in selected_hits:
            if not isinstance(raw, dict):
                continue
            node_id = _string_value(raw.get("id"))
            if not node_id:
                continue
            gid = _string_value(raw.get("graph_id")) or fallback_id
            hits.append(
                {
                    "id": node_id,
                    "graph_id": gid,
                    "graph_label": _string_value(raw.get("graph_label"))
                    or graph_label_for_id(gid),
                }
            )
    else:
        for node_id in selected_ids:
            cleaned = str(node_id).strip()
            if not cleaned:
                continue
            hits.append(
                {
                    "id": cleaned,
                    "graph_id": fallback_id,
                    "graph_label": fallback_label,
                }
            )

    if not hits:
        return GraphPayload(nodes=[], edges=[], source_path=f"query:{graph_path}")

    id_counts: dict[str, int] = {}
    for hit in hits:
        id_counts[hit["id"]] = id_counts.get(hit["id"], 0) + 1
    colliding = {node_id for node_id, count in id_counts.items() if count > 1}

    grouped: dict[str, list[dict[str, str]]] = {}
    for hit in hits:
        grouped.setdefault(hit["graph_id"], []).append(hit)

    remap: dict[tuple[str, str], str] = {}
    nodes_by_display: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []
    seen_edges: set[tuple[str, str, str]] = set()
    source_names: list[str] = []

    live_graphs = dict(graphs_by_id or {})

    for gid, group in grouped.items():
        kg = live_graphs.get(gid)
        wanted = [hit["id"] for hit in group]
        label = group[0]["graph_label"]
        tiled_lookup = gid == TILED_GRAPH_ID or (
            kg is not None and str(getattr(kg, "graph_path", "")).startswith("tiled:")
        )
        if tiled_lookup:
            subset = graph_subset_from_lookup(kg, wanted) if kg is not None else {"nodes": [], "edges": []}
            source_names.append(TILED_SOURCE_PATH)
        else:
            path = path_map.get(gid) or graph_path
            source_names.append(str(path))
            subset = graph_subset_from_file(path, wanted)
        for node in subset.get("nodes") or []:
            if not isinstance(node, dict):
                continue
            orig = _string_value(node.get("id"))
            if not orig:
                continue
            display = f"{gid}:{orig}" if orig in colliding else orig
            remap[(gid, orig)] = display
            tagged = dict(node)
            tagged["id"] = display
            tagged["graph_id"] = gid
            tagged["graph_label"] = label
            nodes_by_display.setdefault(display, tagged)
        if tiled_lookup and kg is not None:
            for hit in group:
                resolved = resolve_tiled_node_id(kg, hit["id"])
                if not resolved:
                    continue
                shown = remap.get((gid, resolved))
                if shown:
                    remap[(gid, hit["id"])] = shown
        for edge in subset.get("edges") or []:
            if not isinstance(edge, dict):
                continue
            source = remap.get((gid, _string_value(edge.get("source"))))
            target = remap.get((gid, _string_value(edge.get("target"))))
            predicate = _string_value(edge.get("predicate"), DEFAULT_PREDICATE)
            if not source or not target:
                continue
            key = (source, predicate, target)
            if key in seen_edges:
                continue
            seen_edges.add(key)
            edges.append({"source": source, "target": target, "predicate": predicate})

    ordered_ids: list[str] = []
    seen_display: set[str] = set()
    for hit in hits:
        shown = remap.get((hit["graph_id"], hit["id"]))
        if not shown or shown in seen_display:
            continue
        seen_display.add(shown)
        ordered_ids.append(shown)
    for shown in nodes_by_display:
        if shown in seen_display:
            continue
        seen_display.add(shown)
        ordered_ids.append(shown)

    nodes = [nodes_by_display[node_id] for node_id in ordered_ids if node_id in nodes_by_display]
    unique_sources = unique_graph_paths(source_names) or [str(graph_path)]
    source_path = unique_sources[0] if len(unique_sources) == 1 else f"query:{','.join(unique_sources)}"
    return GraphPayload(
        nodes=cast(list[GraphNode], nodes),  # plain dicts: pydantic validates them into GraphNode
        edges=cast(list[GraphEdge], edges),  # plain dicts: pydantic validates them into GraphEdge
        source_path=source_path,
    )


def _model_to_jsonable(model: BaseModel) -> dict[str, Any]:
    """Dump a Pydantic model to a JSON-serializable dict."""
    if hasattr(model, "model_dump"):
        return model.model_dump(mode="json")
    return cast(dict[str, Any], json.loads(model.json()))


def _sse(event: str, data: dict[str, Any]) -> str:
    """Format one Server-Sent Event with a JSON data payload."""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


MAX_HISTORY_MESSAGES = 8
_SOURCE_NAMES = {"openalex": "OpenAlex open-access works", "arxiv": "arXiv"}


def _search_note(found: int, dropped: int, kept: list[dict[str, Any]], order: Sequence[str] = ("openalex", "arxiv")) -> str:
    """One sentence on where the suggestions came from and what was held back (plain words, shown with the offer)."""
    repositories = sorted({str(c.get("repository") or "") for c in kept if c.get("repository")})
    names = [_SOURCE_NAMES.get(str(s), str(s)) for s in order] or ["OpenAlex open-access works", "arXiv"]
    where = (
        f"The search asks {names[0]} first" + (f" and {', then '.join(names[1:])} only if that does not fill the list" if len(names) > 1 else "")
        + (f"; these come from {', '.join(repositories)}" if repositories else "")
        + "."
    )
    held = f" {dropped} of {found} results were left out because they do not share enough of this knowledge graph's subject." if dropped else ""
    return where + held


CANDIDATE_PAPERS_INTRO = (
    "I could not answer this query reliably from the retrieved context. "
    "Below is a list of papers that might be relevant to the subject."
)
CANDIDATE_PAPERS_UNRANKED_INTRO = (
    "I could not answer this query reliably from the retrieved context. "
    "The literature search found the candidate papers below, but the evidence review "
    "did not identify a strong recommendation. Review the papers and name one if you "
    "want it downloaded."
)
DIRECT_DOWNLOAD_PAPERS_INTRO = (
    "I found these open-access paper matches. Tell me which paper to download "
    "by title, number, DOI, or repository."
)
DOMAIN_KNOWLEDGE_FALLBACK_DISCLAIMER = (
    "⚠️ DOMAIN KNOWLEDGE FALLBACK — NOT SUPPORTED BY RETRIEVED KG/PAPER EVIDENCE\n\n"
    "The knowledge graph and newly extracted paper did not contain sufficient evidence. "
    "The following answer comes from general model knowledge, may be incomplete or "
    "inaccurate, and should be independently verified."
)


def _direct_download_query(message: str, fallback_topic: str = "") -> str:
    """Extract a paper title/topic from an explicit download command."""
    text = re.sub(r"\s+", " ", str(message or "").strip())
    arxiv_match = re.search(
        r"(?:arxiv\.org/(?:abs|pdf)/|arxiv\s*:\s*)(\d{4}\.\d{4,5}(?:v\d+)?)",
        text,
        flags=re.IGNORECASE,
    )
    if arxiv_match:
        return arxiv_match.group(1)
    doi_match = re.search(r"\b10\.\d{4,9}/[-._;()/:A-Z0-9]+", text, flags=re.IGNORECASE)
    if doi_match:
        return doi_match.group(0).rstrip(".,;)")

    query = re.sub(
        r"^(?:please\s+)?(?:"
        r"(?:(?:can|could|would|will)\s+you\s+)(?:please\s+)?|"
        r"i\s+(?:want|need)\s+(?:you\s+)?to\s+|"
        r"i(?:'d|\s+would)\s+like\s+(?:you\s+)?to\s+"
        r")?"
        r"(?:download|fetch|grab)\s+",
        "",
        text,
        flags=re.IGNORECASE,
    )
    query = re.sub(r"\b(?:from|on)\s+arxiv\b", " ", query, flags=re.IGNORECASE)
    query = re.sub(r"\b(?:via|using|through)\s+openalex\b", " ", query, flags=re.IGNORECASE)
    query = re.sub(
        r"^(?:another|a\s+different)\s+(?:paper|article)\s+(?:about|on|titled)\s+",
        "",
        query,
        flags=re.IGNORECASE,
    )
    query = re.sub(r"^(?:a|an|the)\s+(?:paper|article)\s+(?:about|on|titled)\s+", "", query, flags=re.IGNORECASE)
    query = re.sub(r"^(?:a|an|the)\s+(?:paper|article)\s*", "", query, flags=re.IGNORECASE)
    query = re.sub(r"\s+", " ", query).strip(" \t\r\n.,;:?!'\"")
    generic = {
        "", "another", "another one", "another paper", "another article",
        "a different one", "different one", "a different paper", "a different article", "one",
        "it", "that", "the recommended", "recommended", "the recommended one",
        "the recommended paper", "recommended paper",
    }
    return str(fallback_topic or "").strip() if query.casefold() in generic else query


def _is_arxiv_candidate(candidate: dict[str, Any]) -> bool:
    """Return True if a paper candidate looks like an arXiv record."""
    repository = str(candidate.get("repository") or "").casefold()
    urls = " ".join(str(url) for url in (candidate.get("pdf_urls") or [])).casefold()
    doi = str(candidate.get("doi") or "").casefold()
    identifier = str(candidate.get("id") or "").casefold()
    return bool(
        "arxiv" in repository
        or "arxiv.org" in urls
        or "arxiv.org" in identifier
        or "10.48550/arxiv" in doi
        or doi.startswith("arxiv:")
    )


def _extraction_outcome_text(result: dict[str, Any]) -> str:
    """Summarize extractor output without treating cumulative terms as newly added."""
    processed_files = int(result.get("processed_files") or 0)
    processed_pages = int(result.get("processed_pages_total") or 0)
    pages_with_terms = int(result.get("processed_pages_with_terms") or 0)
    unique_terms = int(result.get("unique_terms") or 0)
    parts = [
        f"processed {processed_files} paper{'s' if processed_files != 1 else ''}",
    ]
    if processed_pages:
        parts.append(
            f"inspected {processed_pages} page{'s' if processed_pages != 1 else ''}"
        )
        parts.append(
            f"{pages_with_terms} page{'s' if pages_with_terms != 1 else ''} yielded extractable terms"
        )
    parts.append(
        f"term store now contains {unique_terms} unique term{'s' if unique_terms != 1 else ''}"
    )
    return "Extraction completed: " + "; ".join(parts) + "."


KG_NO_INFORMATION_SENTENCE = "*The knowledge graph has no information on this question.*"
KG_NO_MODEL_NOTE = (
    "I also could not reach a language model to answer from general knowledge ({reason}). "
    "Ask again when the model service is reachable."
)


JSON_GRAPH_NO_EVIDENCE_REFUSAL = (
    "The selected JSON graph did not contain enough direct evidence to answer this question."
)


def _json_graph_insufficient_answer(verdict: dict[str, Any]) -> str:
    """Canned refusal for empty retrieval or invented-number gaps.

    On-topic hits that lack a numeric slot/snippet get a missing-topics message
    instead of pretending the graph had nothing to teach. Conceptual / how-to
    questions must not use this path when nodes exist.
    """
    selected = [str(node).strip() for node in (verdict.get("selected") or []) if str(node).strip()]
    if verdict.get("no_evidence") or not selected:
        return JSON_GRAPH_NO_EVIDENCE_REFUSAL
    missing = [
        str(topic).strip()
        for topic in (verdict.get("missing_topics") or [])
        if str(topic).strip()
    ]
    missing_text = (
        "\n".join(f"- {topic}" for topic in missing)
        if missing
        else "- a specific grounded measurement fact"
    )
    return (
        "Retrieved knowledge-graph nodes are related to the question, but they do not "
        "contain the specific measurement facts needed (numeric slots, photon energy, or "
        "a cited snippet). Missing:\n"
        f"{missing_text}"
    )


def _json_graph_should_use_canned_refusal(question: str, verdict: dict[str, Any]) -> bool:
    """Canned insufficient_json_graph only for empty retrieval or numeric-slot gaps."""
    selected = [str(node).strip() for node in (verdict.get("selected") or []) if str(node).strip()]
    if verdict.get("no_evidence") or not selected:
        return True
    if _is_conceptual_question(question):
        return False
    return _is_numeric_claim(question)


_FIND_PAPER_RE = re.compile(
    r"\b(?:find|search(?:\s+for)?|look\s+up|locate)\s+"
    r"(?:(?:a|an|the|some|more|relevant|related)\s+)*"
    r"(?:open[- ]access\s+)?"
    r"(?:paper|papers|article|articles|pdf|publication|publications)\b",
    re.IGNORECASE,
)


def _json_graph_wants_paper_ingest(question: str) -> bool:
    """True when the user explicitly asks to download or find a paper."""
    text = re.sub(r"\s+", " ", str(question or "").strip())
    if not text:
        return False
    direct_download = _direct_download_request(text)
    note_precheck("_direct_download_request", direct_download)
    if direct_download:
        return True
    folded = text.casefold()
    if re.search(r"\bhow\s+(?:do|can|could|would)\s+.*\b(?:find|search|look\s+up|locate)\b", folded):
        return False
    return bool(_FIND_PAPER_RE.search(text))


_JSON_GRAPH_QUERY_STOPWORDS = {
    "tell", "me", "about", "the", "a", "an", "of", "and", "or", "to", "in", "on",
    "for", "is", "are", "was", "were", "what", "does", "do", "how", "with",
    "from", "this", "that", "these", "those", "please", "give", "kind",
    "typically", "studied", "your", "you", "can", "could", "would", "should",
    "materials", "material", "science", "scientific", "question", "questions",
    "most", "more", "some", "any", "into", "using",
}
_JSON_GRAPH_SLOT_WORDS = {
    "beamline", "ops", "numeric", "energy", "slot", "slots", "code", "photon",
    "snippet", "measurement", "executable", "analysis",
}
_JSON_GRAPH_SLOT_GAP_RE = re.compile(
    r"(photon[_\s-]?energy|\beV\b|q-?range|temperature|kelvin|"
    r"numeric|energy slot|code(?:s)?(?:\s+objects?)?|beamline-?ops|"
    r"analysis.?code|cited snippet|measurement fact|executable)",
    re.IGNORECASE,
)
_COMPARATIVE_OPTIMIZATION_RE = re.compile(
    r"\b("
    r"most efficient|more efficient|highest (?:pce|efficiency)|"
    r"\bbest\b|optimal|optimize|optimi[sz]ation|"
    r"compare|comparison|versus|\bvs\.?\b|configuration"
    r")\b",
    re.IGNORECASE,
)
_LACKS_CONCEPT_RE = re.compile(
    r"(lacks?|does not (?:currently )?contain|do not contain|"
    r"no (?:nodes?|information|evidence|concept)|"
    r"not (?:present|found|available) in|cannot answer|"
    r"not relevant to)",
    re.IGNORECASE,
)


def _json_graph_stem_token(token: str) -> str:
    """Strip a trailing s from a token longer than three characters."""
    text = str(token or "").casefold()
    if text.endswith("s") and len(text) > 3:
        return text[:-1]
    return text


def _json_graph_node_tokens(value: str) -> set[str]:
    """Tokenize a node id or label into lowercase stems of length 3+."""
    text = str(value or "")
    tokens: set[str] = set()
    compact = re.sub(r"[^a-z0-9]+", " ", text.casefold())
    for raw in compact.split():
        if len(raw) < 3:
            continue
        tokens.add(raw)
        tokens.add(_json_graph_stem_token(raw))
    split = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
    split = split.replace(":", " ").replace("_", " ").replace("-", " ")
    for raw in re.findall(r"[a-z0-9]{3,}", split.casefold()):
        tokens.add(raw)
        tokens.add(_json_graph_stem_token(raw))
    return tokens


def _significant_question_tokens(question: str) -> set[str]:
    """Tokenize a question, dropping JSON-graph query stopwords."""
    tokens = set()
    for raw in re.findall(r"[a-z0-9]{3,}", str(question or "").casefold()):
        if raw in _JSON_GRAPH_QUERY_STOPWORDS:
            continue
        tokens.add(raw)
        tokens.add(_json_graph_stem_token(raw))
    return tokens


def _is_comparative_or_optimization_question(question: str) -> bool:
    """Return True if the question matches comparative or optimization phrasing."""
    return bool(_COMPARATIVE_OPTIMIZATION_RE.search(question or ""))


def _json_graph_selected_ids(verdict: dict[str, Any]) -> list[str]:
    """Return stripped selected node ids from a retrieval verdict."""
    return [str(node).strip() for node in (verdict.get("selected") or []) if str(node).strip()]


def _json_graph_selected_tokens(verdict: dict[str, Any]) -> set[str]:
    """Collect tokens from selected node ids and hit payloads."""
    tokens: set[str] = set()
    for node in _json_graph_selected_ids(verdict):
        tokens |= _json_graph_node_tokens(node)
    for hit in verdict.get("selected_hits") or []:
        if not isinstance(hit, dict):
            continue
        for key in ("id", "name", "label"):
            tokens |= _json_graph_node_tokens(str(hit.get(key) or ""))
        payload = hit.get("payload")
        if isinstance(payload, dict):
            for key in ("name", "label", "id"):
                tokens |= _json_graph_node_tokens(str(payload.get(key) or ""))
    return tokens


def _json_graph_nodes_on_topic(verdict: dict[str, Any]) -> bool:
    """True when the evidence retrieval selected is about the question: nodes were selected and retrieval did not call the turn off-domain.

    The decision is retrieval's, not a word match against node names here: a verdict that reached the judge was not off-domain
    (the retrieval step compares the question with every retrieved node's id, name, category, description, paper titles and aliases,
    :mod:`~app.modules.f2w_agent.topic_match`), and an off-domain verdict carries no evidence. A verdict with no such signal (an
    error path, a test double) is judged by what it selected.
    """
    return bool(_json_graph_selected_ids(verdict)) and not verdict.get("off_domain")


def _json_graph_missing_is_slot_gap(missing: list[str]) -> bool:
    """Return True if missing topics are empty, slot-like, or numeric claims."""
    if not missing:
        return True
    return all(_JSON_GRAPH_SLOT_GAP_RE.search(topic) or _is_numeric_claim(topic) for topic in missing)


def _json_graph_answer_admits_missing_asked_concept(question: str, verdict: dict[str, Any]) -> bool:
    """Return True if the answer admits an asked concept absent from selected nodes."""
    answer = str(verdict.get("answer") or "")
    if not answer or not _LACKS_CONCEPT_RE.search(answer):
        return False
    topic = verdict.get("topic_words")
    if isinstance(topic, dict) and isinstance(topic.get("missing"), list):
        # retrieval's own comparison (shared token source: names, descriptions, aliases ...): the topic words found in no node
        missing_from_nodes = {str(word).casefold() for word in topic["missing"]} - _JSON_GRAPH_SLOT_WORDS
    else:
        missing_from_nodes = (_significant_question_tokens(question) - _JSON_GRAPH_SLOT_WORDS) - _json_graph_selected_tokens(verdict)
    if not missing_from_nodes:
        return False
    folded = answer.casefold()
    return any(re.search(rf"\b{re.escape(token)}\b", folded) for token in missing_from_nodes)


def _json_graph_nodes_address_question(question: str, verdict: dict[str, Any]) -> bool:
    """True when the selected JSON-KG nodes teach or answer the ask; False sends the turn to the candidate-paper search.

    A genuine sufficient verdict stands: the model judged the retrieved context and retrieval already established that the nodes
    are about the question, so the words of the question need not appear in node *names* (they may be in descriptions or aliases).
    What still sends a turn to the paper search: no evidence or nothing selected, an off-domain verdict, a sufficient answer that
    itself says an asked concept is missing from the nodes, and, for a verdict that is not a genuine sufficient one, a comparative
    or optimisation question, a missing topic that is a real content gap (not a numeric or slot gap), or a question that is not
    conceptual or about hardware layout.
    """
    selected = _json_graph_selected_ids(verdict)
    if verdict.get("no_evidence") or not selected:
        return False
    if not _json_graph_nodes_on_topic(verdict):
        return False
    missing = [
        str(topic).strip()
        for topic in (verdict.get("missing_topics") or [])
        if str(topic).strip()
    ]
    comparative = _is_comparative_or_optimization_question(question)
    genuine = bool(verdict.get("sufficient")) and not verdict.get("leeway")
    if genuine:
        if _json_graph_answer_admits_missing_asked_concept(question, verdict):
            return False
        return True
    if comparative:
        return False
    if missing and not _json_graph_missing_is_slot_gap(missing):
        return False
    if _json_graph_answer_admits_missing_asked_concept(question, verdict):
        return False
    return _is_conceptual_question(question) or _is_ops_layout_question(question)


def _json_graph_search_missing_topics(question: str, verdict: dict[str, Any]) -> list[str]:
    """Keep candidate search aligned with the asked question, not off-query slots."""
    if not _json_graph_nodes_address_question(question, verdict):
        return [question]
    missing = [
        str(topic).strip()
        for topic in (verdict.get("missing_topics") or [])
        if str(topic).strip()
    ]
    return missing or [question]


def _json_graph_should_search_candidates(question: str, verdict: dict[str, Any]) -> bool:
    """JSON mode offers paper ingest unless on-topic nodes actually answer the ask."""
    if verdict.get("offline_fallback"):
        return False  # a retrieval-only answer stands; no paper search while the model is unreachable
    if verdict.get("operation"):
        return False  # D3.16: a knowledge-operation figure answered the turn; no retrieval to supplement
    if _json_graph_wants_paper_ingest(question):
        return True
    return not _json_graph_nodes_address_question(question, verdict)


def _post_extraction_answer(
    extraction: dict[str, Any],
    term_report: dict[str, Any],
    question: str,
    verdict: dict[str, Any],
) -> str:
    """Combine extraction facts with an explicit original-query verdict."""
    extraction_summary = _extraction_outcome_text(extraction)
    term_summary = str(
        term_report.get("answer")
        or "No page-grounded extracted terms were available for the initial query."
    ).strip()
    sections = [
        f"## Extraction Summary\n{extraction_summary}",
        f"## Relevant Extracted Terms\n{term_summary}",
    ]

    if str(verdict.get("status") or "").endswith("_error"):
        sections.append(
            "## Evidence Assessment\n"
            "**Could Not Determine**\n\n"
            "Support for original query: not evaluated.\n"
            "Why: the updated knowledge graph could not be checked against the original query "
            f'“{question}”: {verdict.get("error") or verdict.get("status")}.'
        )
        return "\n\n".join(section for section in sections if section)

    if verdict.get("sufficient"):
        direct_count = int(verdict.get("direct_evidence_count") or 0)
        reason = "updated retrieval found enough direct, grounded evidence"
        if direct_count:
            reason += f" across {direct_count} evidence-bearing KG node{'s' if direct_count != 1 else ''}"
        sections.append(
            "## Evidence Assessment\n"
            "**Sufficient**\n\n"
            "Support for original query: yes.\n"
            f"Why: {reason}. The updated knowledge graph now contains enough direct evidence "
            "to answer the original query.\n\n"
            + str(verdict.get("answer") or "")
        )
        return "\n\n".join(section for section in sections if section)

    missing = [str(topic).strip() for topic in (verdict.get("missing_topics") or []) if str(topic).strip()]
    reason = (
        "the extracted concepts still do not provide enough direct evidence to answer "
        f'“{question}” reliably.'
    )
    if verdict.get("no_evidence"):
        reason = "updated retrieval found no direct evidence that answers the original query."
    missing_text = "\n".join(f"- {topic}" for topic in missing) if missing else "- Complete grounded answer"
    sections.append(
        "## Evidence Assessment\n"
        "**More Evidence Needed**\n\n"
        "Support for original query: no.\n"
        f"Why: {reason}\n"
        "Missing topics:\n"
        f"{missing_text}\n\n"
        "The updated knowledge graph still does not contain enough direct evidence to answer "
        "the original query reliably. Refer to **Relevant Publications and Sources — More "
        "Evidence Needed** below for the closest available evidence. No additional paper "
        "search was started."
    )
    return "\n\n".join(section for section in sections if section)


def _parse_json_object(raw: str) -> dict[str, Any]:
    """Extract the first JSON object from a model string, or return an empty dict."""
    if not raw:
        return {}
    match = re.search(r"\{[\s\S]*\}", raw)
    if not match:
        return {}
    try:
        obj = json.loads(match.group(0))
    except json.JSONDecodeError:  # reply is not JSON: no object
        return {}
    return obj if isinstance(obj, dict) else {}


def _coerce_bool(value: object) -> bool:
    """Coerce a value to bool, treating true/yes/1 strings as True."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "yes", "1"}
    return bool(value)


def _normalize_chat_text(text: str) -> str:
    """Lowercase chat text and collapse it to alphanumeric words."""
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s']", " ", text.lower())).strip()


def _history_payload(messages: list[ChatMessageInput] | None) -> list[dict[str, str]]:
    """Convert recent user/assistant messages into trimmed role/content dicts.

    Keeps the last ``MAX_HISTORY_MESSAGES`` entries, drops blank or other-role entries and cuts
    each content to ``HISTORY_CONTENT_MAX_CHARS`` characters.
    """
    history: list[dict[str, str]] = []
    for message in (messages or [])[-MAX_HISTORY_MESSAGES:]:
        if isinstance(message, dict):
            role = str(message.get("role") or "").strip()
            content = str(message.get("content") or "").strip()
        else:
            role = str(message.role or "").strip()
            content = str(message.content or "").strip()
        if role in {"user", "assistant"} and content:
            history.append({"role": role, "content": content[:HISTORY_CONTENT_MAX_CHARS]})
    return history


_META_GROUNDING_RE = re.compile(
    r"\b("
    r"more general|less strict|less rigid|try again|"
    r"be (?:more )?general|loosen|not so strict|"
    r"you can be more|answer more (?:broadly|generally)|"
    r"don't be so (?:strict|literal)|without (?:being )?so strict|"
    r"be looser|less literal"
    r")\b",
    re.IGNORECASE,
)


def _looks_meta_grounding_instruction(question: str) -> bool:
    """True when the turn asks to re-answer with looser grounding, not a new topic."""
    return bool(_META_GROUNDING_RE.search(_normalize_chat_text(question)))


def _is_pure_greeting(question: str) -> bool:
    """Return True if the text is only a greeting, thanks, or simple help probe."""
    normalized = _normalize_chat_text(question)
    return bool(
        re.fullmatch(
            r"(hi|hello|hey|thanks|thank you|good (morning|afternoon|evening)|"
            r"how are you|testing|test|help|what can you do|how do i change settings)"
            r"[\s!?.]*",
            normalized,
        )
    )


def _pending_scientific_question(history: list[dict[str, str]]) -> str:
    """Last user scientific/code ask that is not a meta-instruction or greeting."""
    for message in reversed(history or []):
        if str(message.get("role") or "").strip() != "user":
            continue
        content = str(message.get("content") or "").strip()
        if not content:
            continue
        if _looks_meta_grounding_instruction(content) or _is_pure_greeting(content):
            continue
        return content
    return ""


def _compose_history_aware_question(question: str, history: list[dict[str, str]]) -> str:
    """Deterministic rewrite so follow-ups keep the pending scientific question."""
    pending = _pending_scientific_question(history)
    current = (question or "").strip()
    if not pending:
        return current
    if _looks_meta_grounding_instruction(current):
        return (
            f"{pending} "
            f"(Follow-up instruction: {current}. Re-answer that previous request with "
            "looser grounding. Do not treat this as a new topic. Keep any pending "
            "code, analysis, or how-to ask.)"
        )
    if _looks_contextual_followup(current):
        return f"{current} (Continuing from previous question: {pending})"
    return current


def _needs_history_rewrite(question: str, history: list[dict[str, str]]) -> bool:
    """Return True if the turn should be rewritten against chat history."""
    if not history:
        return False
    if _is_pure_greeting(question):
        return False
    if _looks_meta_grounding_instruction(question):
        return True
    return _looks_contextual_followup(question)


def _looks_contextual_followup(question: str) -> bool:
    """Return True if the question looks like a pronoun or follow-up reference."""
    normalized = _normalize_chat_text(question)
    if not normalized:
        return False
    followup_patterns = (
        r"\b(it|that|this|those|these|them|they|there)\b",
        r"\b(first|second|third|last|previous|latter|former)\b",
        r"\b(one|ones|same|other|another)\b",
        r"^what about\b",
        r"^what kind\b",
        r"^what type\b",
        r"^what does\b",
        r"^which samples\b",
        r"^how about\b",
        r"^compare\b",
        r"^and\b",
        r"^why\b",
        r"^how so\b",
        r"^tell me more\b",
        r"^more\b",
        r"^continue\b",
        r"^expand\b",
        r"^find more\b",
        r"^give me more\b",
        r"^show more\b",
        r"^show (me )?(an )?example\b",
        r"^give (me )?(an )?example\b",
        r"\bsame topic\b",
        r"\bthis topic\b",
        r"\bkind of samples\b",
        r"\bexample code\b",
        r"\btry again\b",
        r"\bmore general\b",
        r"\bless strict\b",
    )
    return any(re.search(pattern, normalized) for pattern in followup_patterns)


def _select_candidates_by_indices(
    candidates: list[dict[str, Any]],
    indices: object,
) -> list[dict[str, Any]]:
    """Pick candidate dicts whose indices appear in the given list."""
    if isinstance(indices, int):
        indices = [indices]
    if not isinstance(indices, list):
        return []
    selected: list[dict[str, Any]] = []
    for item in indices:
        try:
            idx = int(item)
        except (TypeError, ValueError):  # non-integer model output is ignored
            continue
        if 0 <= idx < len(candidates):
            selected.append(candidates[idx])
    return selected


def _confidence(verdict: dict[str, Any]) -> float:
    """Heuristic confidence score from a retrieval verdict."""
    if verdict.get("sufficient"):
        selected = len(verdict.get("selected") or [])
        direct = int(verdict.get("direct_evidence_count") or 0)
        return min(0.98, 0.72 + selected * 0.015 + direct * 0.04)
    if verdict.get("no_evidence"):
        return 0.05
    return 0.35


def _token_set(text: str) -> set[str]:
    """Split text into a set of lowercase alphanumeric tokens."""
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def _publication_relevance(query: str, publication: dict[str, Any]) -> float:
    """Score how well a publication's text overlaps a query."""
    query_tokens = _token_set(query)
    if not query_tokens:
        return 0.0
    text_parts: list[str] = []
    for pub_field in ("paper_title", "abstract_text", "journal", "source_paper"):
        value = publication.get(pub_field)
        if value:
            text_parts.append(str(value))
    for pub_field in ("keywords", "authors"):
        values = publication.get(pub_field)
        if isinstance(values, list):
            text_parts.extend(str(value) for value in values)
    for node in publication.get("supporting_nodes") or []:
        if isinstance(node, dict):
            text_parts.extend(str(node.get(field) or "") for field in ("name", "category"))
    text_tokens = _token_set(" ".join(text_parts))
    if not text_tokens:
        return 0.0
    title_tokens = _token_set(str(publication.get("paper_title") or ""))
    keyword_tokens = _token_set(" ".join(str(value) for value in publication.get("keywords") or []))
    supporting_tokens = _token_set(
        " ".join(
            str(node.get("name") or "")
            for node in publication.get("supporting_nodes") or []
            if isinstance(node, dict)
        )
    )
    score = len(query_tokens & text_tokens) / len(query_tokens)
    score += 0.35 * len(query_tokens & title_tokens) / len(query_tokens)
    score += 0.2 * len(query_tokens & keyword_tokens) / len(query_tokens)
    score += 0.25 * len(query_tokens & supporting_tokens) / len(query_tokens)
    if publication.get("doi"):
        score += 0.03
    return score


def _rank_publications(query: str, publications: list[dict[str, Any]], max_results: int) -> list[dict[str, Any]]:
    """Sort publications by relevance, supporting nodes, and year."""
    indexed = list(enumerate(publications))
    ranked = sorted(
        indexed,
        key=lambda item: (
            _publication_relevance(query, item[1]),
            bool(item[1].get("supporting_nodes")),
            str(item[1].get("publication_year") or ""),
        ),
        reverse=True,
    )
    return [publication for _, publication in ranked[:max_results]]


def _normalize_doi(value: object) -> str:
    """Strip a doi.org URL prefix from a DOI string."""
    doi = str(value or "").strip()
    return re.sub(r"^https?://(?:dx\.)?doi\.org/", "", doi, flags=re.I).strip()


def _merge_publications_prefer_existing(
    base: list[dict[str, Any]],
    incoming: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Merge publication lists by key, filling empty fields from incoming records."""
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def add(publication: dict[str, Any]) -> None:
        """Insert or fill one publication into the merge map."""
        pub = dict(publication)
        if pub.get("doi"):
            pub["doi"] = _normalize_doi(pub.get("doi"))
        key = _publication_key(pub)
        if not key or key == EMPTY_PUBLICATION_KEY:
            return
        existing = merged.get(key)
        if existing is None:
            merged[key] = pub
            order.append(key)
            return
        for pub_field in _PUBLICATION_FIELDS:
            if not existing.get(pub_field) and pub.get(pub_field):
                existing[pub_field] = pub[pub_field]
        if existing.get("supporting_nodes") or pub.get("supporting_nodes"):
            current = existing.setdefault("supporting_nodes", [])
            seen = {node.get("id") for node in current if isinstance(node, dict)}
            for node in pub.get("supporting_nodes") or []:
                if isinstance(node, dict) and node.get("id") not in seen:
                    current.append(node)
                    seen.add(node.get("id"))

    for publication in base:
        add(publication)
    for publication in incoming:
        add(publication)
    return [merged[key] for key in order]


def _openalex_work_to_publication(work: dict[str, Any]) -> dict[str, Any]:
    """Map an OpenAlex work dict to the internal publication schema."""
    authors: list[str] = []
    institutions: list[str] = []
    for authorship in work.get("authorships") or []:
        if not isinstance(authorship, dict):
            continue
        author = authorship.get("author") or {}
        name = author.get("display_name")
        if name:
            authors.append(str(name))
        for institution in authorship.get("institutions") or []:
            if not isinstance(institution, dict):
                continue
            inst_name = institution.get("display_name")
            if inst_name and str(inst_name) not in institutions:
                institutions.append(str(inst_name))
    primary_location = work.get("primary_location") or {}
    source = primary_location.get("source") or {}
    biblio = work.get("biblio") or {}
    first_page = biblio.get("first_page")
    last_page = biblio.get("last_page")
    pages_range = ""
    if first_page and last_page:
        pages_range = f"{first_page}-{last_page}"
    elif first_page:
        pages_range = str(first_page)
    elif last_page:
        pages_range = str(last_page)
    keywords = [
        str(keyword.get("display_name") or keyword.get("keyword") or "").strip()
        for keyword in work.get("keywords") or work.get("concepts") or []
        if isinstance(keyword, dict) and str(keyword.get("display_name") or keyword.get("keyword") or "").strip()
    ]
    publication: dict[str, Any] = {
        "source_paper": str(work.get("id") or "").rstrip("/").split("/")[-1] or "OpenAlex",
        "paper_title": work.get("title") or work.get("display_name"),
        "publication_year": work.get("publication_year"),
        "authors": authors,
        "institutions": institutions,
        "doi": _normalize_doi(work.get("doi")),
        "journal": source.get("display_name"),
        "volume": biblio.get("volume"),
        "issue": biblio.get("issue"),
        "pages_range": pages_range,
        "abstract_text": _reconstruct_abstract(work.get("abstract_inverted_index")),
        "keywords": keywords[:10],
    }
    return {key: value for key, value in publication.items() if value not in (None, "", [])}


def _search_openalex_publications(query: str, max_results: int) -> list[dict[str, Any]]:
    """Search OpenAlex for works matching the query."""
    mailto = os.environ.get("OPENALEX_EMAIL")
    try:
        works = openalex_search(
            _sanitize_openalex_search(query),
            min(max_results * 2, 50),
            oa_only=False,
            mailto=mailto,
            api_key=openalex_api_key(),
            get_json=hardened_get_json,
        )
    except Exception as exc:
        logger.warning("OpenAlex publication search failed: %s", type(exc).__name__)
        return []
    publications = [_openalex_work_to_publication(work) for work in works or [] if isinstance(work, dict)]
    return [publication for publication in publications if publication.get("paper_title") or publication.get("doi")]


def publications_for_selected_nodes(graph_path: Path, node_ids: list[str]) -> list[dict[str, Any]]:
    """Collect deduped publication records for selected KG nodes."""
    if not graph_path.exists() or not node_ids:
        return []
    try:
        data = json.loads(graph_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("graph file unreadable or not JSON: %s", type(exc).__name__)
        return []
    raw_nodes, _ = _kg_raw_parts(data)
    if not isinstance(raw_nodes, list):
        return []
    by_id = {raw.get("id"): raw for raw in raw_nodes if isinstance(raw, dict)}
    merged: dict[str, dict[str, Any]] = {}

    for node_id in node_ids:
        raw = by_id.get(node_id)
        if not raw:
            continue
        node_ref = {
            "id": node_id,
            "name": _string_value(raw.get("name") or raw.get("label"), node_id),
            "category": _string_value(raw.get("category") or raw.get("type"), "Thing"),
        }
        for publication in _node_publications(raw):
            key = _publication_key(publication)
            if not key or key == EMPTY_PUBLICATION_KEY:
                continue
            existing = merged.setdefault(key, {**publication, "supporting_nodes": []})
            existing_nodes = {node["id"] for node in existing["supporting_nodes"]}
            if node_ref["id"] not in existing_nodes:
                existing["supporting_nodes"].append(node_ref)

    return sorted(
        merged.values(),
        key=lambda pub: (
            str(pub.get("paper_title") or pub.get("source_paper") or "").lower(),
            str(pub.get("doi") or "").lower(),
        ),
    )


def union_publications(
    chosen: ChatGraphSet, selected_hits: object, selected_ids: list[str]
) -> list[dict[str, Any]]:
    """Publications behind the selected nodes of a multi-corpus turn, each naming its corpus (additive keys).

    The hits are grouped by graph (``graph_id`` is the corpus); a publication found in more than one corpus is listed
    once with ``corpus`` (the first) and ``corpora`` (all), and each ``supporting_nodes`` entry carries its
    ``graph_id``, so a node id shared by two corpora is told apart.
    """
    by_graph: dict[str, list[str]] = {}
    hits = selected_hits if isinstance(selected_hits, list) else []
    for raw in hits:
        if isinstance(raw, dict) and raw.get("id"):
            by_graph.setdefault(_string_value(raw.get("graph_id")) or chosen.corpora[0].graph_id, []).append(
                str(raw["id"]))
    if not by_graph:
        by_graph = {chosen.corpora[0].graph_id: list(selected_ids)}
    merged: dict[str, dict[str, Any]] = {}
    for gid, ids in by_graph.items():
        entry = chosen.entry_for_graph(gid)
        if entry is None:
            continue
        for pub in publications_for_selected_nodes(entry.path, ids):
            nodes = [{**node, "graph_id": entry.graph_id, "corpus": entry.corpus} for node in pub["supporting_nodes"]]
            key = _publication_key(pub)
            held = merged.get(key)
            if held is None:
                merged[key] = {**pub, "corpus": entry.corpus, "corpora": [entry.corpus], "supporting_nodes": nodes}
                continue
            if entry.corpus not in held["corpora"]:
                held["corpora"].append(entry.corpus)
            held["supporting_nodes"].extend(nodes)
    return sorted(
        merged.values(),
        key=lambda pub: (str(pub.get("paper_title") or pub.get("source_paper") or "").lower(),
                         str(pub.get("doi") or "").lower()),
    )


class _NoSplash:
    """Stand-in for the Splash client when Saves go to Tiled (T18D).

    The editing methods keep their JSON logic and every Splash call becomes a no-op, so nothing here can reach a
    Splash host.
    """

    @staticmethod
    def splash_find_entity_by_matkg_id(matkg_id: str) -> dict[str, Any]:
        """Every node is 'present'; the Tiled save validates existence itself."""
        return {"id": matkg_id}

    @staticmethod
    def splash_update_entity(*_args: object, **_kwargs: object) -> None:
        """No-op."""

    @staticmethod
    def splash_create_entity(*_args: object, **kwargs: object) -> dict[str, Any]:
        """No-op; returns a placeholder id."""
        return {"id": str(kwargs.get("uri") or "new")}

    @staticmethod
    def splash_create_link(*_args: object, **_kwargs: object) -> None:
        """No-op."""

    @staticmethod
    def splash_find_links(*_args: object, **_kwargs: object) -> list[dict[str, Any]]:
        """No Splash links exist."""
        return []

    @staticmethod
    def splash_delete_link(*_args: object, **_kwargs: object) -> bool:
        """No-op."""
        return False


_TILED_SAVE_NO_SPLASH = _NoSplash()


class SaveBackendProvider(Protocol):
    """Resolves the Tiled Save backend at request time (T18D on ``:local``; owner decision 2026-11-04, tenth set).

    ``backend()`` raises ``ContractError(UNSUPPORTED_CAPABILITY)`` while no publication is active; the route
    answers the typed 501 and ``available()`` makes ``can_save`` false, so the frozen UI hides the Save controls.
    """

    def backend(self, corpus: str | None = None) -> TiledSaveBackend:
        """The backend of the active publication (or of ``corpus``'s live version), or raise ``UNSUPPORTED_CAPABILITY``."""
        ...

    def available(self, corpus: str | None = None) -> bool:
        """Whether :meth:`backend` would succeed now (with ``corpus``: the editable-source rule of that corpus)."""
        ...


class AgentPipelineService:
    """Reusable in-process orchestrated pipeline for HTTP chat requests."""

    #: What a reply to a pending offer leaves for the normal turn: the question to answer once the offer is gone.
    _pending_rewrite: str | None = None
    #: The question re-asked after a refused offer: its own turn makes no new offer, in any graph source.
    _declined_rewrite: str | None = None
    #: Class-level default so a service built without ``__init__`` (unit tests) still routes Saves to Splash.
    tiled_save: TiledSaveBackend | None = None
    #: Lazily resolved Save backend (``:local`` after the first publication); ``None`` keeps the paths above.
    tiled_save_provider: SaveBackendProvider | None = None
    #: The provider backend whose effective record the session graph last showed (``_refresh_session_graph``).
    _shown_backend: TiledSaveBackend | None = None
    #: The chat's multi-corpus graph set (``:local`` with two or more corpora live; ``corpus_union.py``), built lazily.
    _corpus_union: ChatCorpusUnion | None = None
    #: The retrieval agent over that set (separate from ``self.retrieval``, which keeps the viewer's single graph).
    _union_agent: Any = None
    #: The set of the running chat turn; ``None`` when the turn used the single-corpus path.
    _union_set: ChatGraphSet | None = None

    def __init__(self, cfg: CoordinatorConfig) -> None:
        """Initialize coordinator, session state, runtime settings, and agents."""
        self.cfg = cfg
        #: T18D: a ``SaveTarget`` in ``cfg.tiled_save`` (set by ``create_api_app(tiled_save=...)``) routes the UI
        #: Save and the session graph to Tiled from the first line of startup, so no Splash call is ever made.
        target = getattr(cfg, "tiled_save", None)
        self.tiled_save = TiledSaveBackend(target) if target is not None else None
        #: Owner decision 2026-11-04 (tenth set): on ``:local`` the target is resolved per request from the active
        #: publication (``cfg.tiled_save_provider``); Splash is never called once a provider is attached either.
        self.tiled_save_provider = getattr(cfg, "tiled_save_provider", None)
        self.coord = Coordinator(cfg)
        self.memory = SessionMemory(self.coord.workdir / SESSION_MEMORY_FILENAME)
        self.workflow = WorkflowStateStore(self.coord.workdir / WORKFLOW_STATE_FILENAME)
        self.lock = asyncio.Lock()
        # Pending approvals survive backend and one-shot CLI restarts.
        self.pending: dict[str, Any] | None = self.workflow.pending
        self._last_orchestration: dict[str, Any] | None = None
        self._active_session_key = LEGACY_SESSION_KEY
        self._session_contexts: dict[str, ChatSessionContext] = {
            self._active_session_key: ChatSessionContext(
                memory=self.memory,
                workflow=self.workflow,
                pending=self.pending,
            )
        }
        available_json_graphs = list_storage_kg_json_files()
        initial_graph_source = "json" if cfg.kg_mode == "json" else "splash"
        initial_backend = cfg.backend if cfg.backend in {"cborg", "ollama"} else "cborg"
        initial_model = default_runtime_model(initial_backend, cfg.model)
        configured_graphs = collect_graph_paths(getattr(cfg, "graphs", None), cfg.graph)
        tiled_cfg = load_tiled_config()
        if initial_graph_source == "json":
            initial_paths = default_json_graph_paths(
                configured_graphs=configured_graphs or None,
                configured_graph=cfg.graph if not configured_graphs else None,
                available=available_json_graphs,
            )
        else:
            initial_paths = default_json_graph_paths(available=available_json_graphs)
        self.runtime = RuntimeSettings(
            backend=initial_backend,
            model=initial_model,
            graph_source=initial_graph_source,
            workflow_mode=cfg.workflow_mode if cfg.workflow_mode in {"deterministic", "agentic"} else "agentic",
            extraction_mode=cfg.extraction_mode if cfg.extraction_mode in {"full", "targeted"} else "targeted",
            targeted_max_pages=(
                cfg.targeted_max_pages if cfg.targeted_max_pages > 0 else DEFAULT_TARGETED_MAX_PAGES
            ),
            json_graph_path=primary_json_graph_path(initial_paths),
            json_graph_paths=list(initial_paths),
            kg_query_max_nodes=clamp_kg_query_max_nodes(
                getattr(cfg, "kg_query_max_nodes", DEFAULT_KG_QUERY_MAX_NODES)
            ),
            kg_query_hops=clamp_kg_query_hops(getattr(cfg, "kg_query_hops", DEFAULT_KG_QUERY_HOPS)),
            source_rag=hybrid_rag_enabled(),
            use_live_tiled=tiled_cfg.enabled,
            tiled_uri=tiled_cfg.uri,
        )
        self.cfg.model = initial_model
        # T25D: the server runtime holds the deployment defaults; ``self.runtime`` is the one the
        # agents were built for (the same object on :local, a principal's copy during their ALS turn).
        self.deployment_runtime = self.runtime
        self._runtime_key: str | None = None
        #: Personal settings per ALS principal (``PersonalSettingsStore``); ``None`` on :local.
        self.personal_settings: Any | None = None
        #: Curation budget for the orchestrator's model calls (T17B P2); attached by ``create_api_app``.
        self.llm_budget: BudgetPort | None = None
        self._rebuild_agents()
        if self.runtime.graph_source == "splash" and not getattr(cfg, "defer_session_sync", False):
            self._sync_session_graph_from_splash()
        # F2W_RUNTIME, read once at startup: None (default "legacy") keeps the path below unchanged.
        self._read_path = attach_read_path(self)
        # H2: langgraph mode only, the extracted-term summary runs through lit_summarize_extracted_terms.
        self._summary_path = attach_summary_path(self)

    @staticmethod
    def _session_key(session_id: str | None) -> str:
        """Validate a session id or return the legacy session key.

        Raises:
            ValueError: ``session_id`` is not ``[A-Za-z0-9][A-Za-z0-9_-]{0,63}``
                (the routes answer 400 "Invalid session ID").
        """
        if session_id is None:
            return LEGACY_SESSION_KEY
        value = session_id.strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value):
            raise ValueError("Invalid session ID")
        return value

    def _store_active_session(self) -> None:
        """Snapshot the current session context into the session map."""
        self._session_contexts[self._active_session_key] = ChatSessionContext(
            memory=self.memory,
            workflow=self.workflow,
            pending=self.pending,
            last_orchestration=self._last_orchestration,
        )

    def _activate_session(self, session_id: str | None) -> None:
        """Switch in-memory state to the given session, creating it if needed."""
        key = self._session_key(session_id)
        if key == self._active_session_key:
            return
        self._store_active_session()
        context = self._session_contexts.get(key)
        if context is None:
            context_dir = self.coord.workdir / CHAT_SESSIONS_DIRNAME / key
            memory = SessionMemory(context_dir / SESSION_MEMORY_FILENAME)
            workflow = WorkflowStateStore(context_dir / WORKFLOW_STATE_FILENAME)
            context = ChatSessionContext(
                memory=memory,
                workflow=workflow,
                pending=workflow.pending,
            )
            self._session_contexts[key] = context
        self._active_session_key = key
        self.memory = context.memory
        self.workflow = context.workflow
        self.pending = context.pending
        self._last_orchestration = context.last_orchestration

    def _sync_session_graph_from_splash(self) -> bool:
        """Refresh session MatKG JSON from splash so UI reads survive restarts.

        With a Tiled save target the session graph is the effective record instead (no Splash call).

        Returns:
            ``True`` when the session graph file was (re)written, ``False`` when it was left
            alone (empty Splash graph, no active publication, or any failure, which is logged).
        """
        if self.tiled_save is not None or self.tiled_save_provider is not None:
            try:
                backend = self._save_backend()
            except ContractError as exc:    # :local before the first publication: nothing to show yet, no Splash call
                logger.info("Session graph not rebuilt from Tiled: %s", exc)
                return False
            if backend is None:
                return False
            try:
                self._materialize_effective_graph(self._session_graph_path(), backend)
                return True
            except Exception as exc:
                logger.warning("Failed to build the effective graph from the snapshot and journal: %s", exc)
                return False
        try:
            data = kg_update.load_splash_graph(timeout=5)
            if not (data.get("things") or []):
                logger.info("Skipping splash→session sync: splash graph is empty")
                return False
            dest = self._session_graph_path()
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            return True
        except Exception as exc:
            logger.warning("Failed to sync session KG from splash: %s", exc)
            return False

    def finish_startup_sync(self) -> None:
        """Run the startup session-graph sync that ``cfg.defer_session_sync`` postponed (no provider was attached).

        ``create_api_app(local_publication=True)`` defers the sync past the wiring so that on ``:local`` the first
        sync is the Tiled effective record (or nothing, before a publication) and never a Splash call. Every other
        profile (ALS, no managed Tiled) runs here exactly what ``__init__`` would have run.
        """
        if self.runtime.graph_source == "splash" and self.tiled_save is None and self.tiled_save_provider is None:
            self._sync_session_graph_from_splash()

    def _loader_source(self, source: str) -> str:
        """The graph source the retrieval loaders (``krag.KnowledgeGraph``) are given for the UI source ``source``.

        The editable mode keeps its wire token ``splash`` everywhere the UI sees it, but with a Tiled save target
        attached (the ``:local`` provider, or a ``SaveTarget`` given at startup, the ALS wiring) its session graph is a
        JSON file (the effective record), so the loaders read it as ``json``: the ``splash`` loader would query
        ``splash-links`` (a Splash HTTP call, and the wrong data; Splash is deprecated). Without a save target (legacy
        ``agent`` profile, library callers) the source is passed through unchanged.
        """
        has_target = self.tiled_save_provider is not None or self.tiled_save is not None
        return "json" if has_target and source == "splash" else source

    def _refresh_session_graph(self) -> None:
        """``:local`` editable mode: show the active publication's effective record, not the startup seed.

        A cheap check per call (the provider resolves the pointer and the release record, and hands back one backend
        per ``(corpus, snapshot, sha256)``); the session graph is rewritten only when that backend is not the one
        last shown.
        """
        provider = self.tiled_save_provider
        if provider is None or self.tiled_save is not None or self.runtime.graph_source == "json":
            return
        try:
            backend = provider.backend()
        except ContractError:
            return                         # no publication yet: the JSON graph stays on screen
        if backend is not self._shown_backend and self._sync_session_graph_from_splash():
            self._shown_backend = backend

    @property
    def turn_retrieval(self) -> Any:  # noqa: ANN401  # Any: the retrieval agent (fakes in tests)
        """The retrieval agent of the running chat turn: the multi-corpus one during a union turn, else ``self.retrieval``."""
        return self._union_agent if self._union_set is not None and self._union_agent is not None else self.retrieval

    async def _load_union(self) -> ChatGraphSet | None:
        """``:local``, editable mode, two or more corpora live: load the chat's multi-corpus graph set, else ``None``.

        The set is refreshed from the publication state on every turn (cheap when unchanged) and handed to a
        dedicated retrieval agent whose KGs are cached per corpus file, so the viewer's agent and session graph are
        untouched and a new publication or a rollback shows up on the next question.
        """
        provider = self.tiled_save_provider
        if provider is None or self.tiled_save is not None or not callable(getattr(provider, "live_corpora", None)):
            return None
        if self._corpus_union is None:
            self._corpus_union = ChatCorpusUnion(self.coord.workdir / "chat_corpora")
        union = self._corpus_union
        loop = asyncio.get_event_loop()
        try:
            chosen = await loop.run_in_executor(None, union.refresh, cast(Any, provider))
        except Exception as exc:                     # never let the union break a turn: the single-corpus path answers
            logger.warning("Multi-corpus chat graph set not built, using the active corpus only: %s", exc)
            return None
        if chosen is None:
            return None
        if not chosen.corpora:
            return chosen
        agent = self._union_agent
        if agent is None:
            agent = self._union_agent = self._make_retrieval(chosen.files[0], chosen.files, "splash")
            enable = getattr(agent, "enable_kg_cache", None)
            if callable(enable):
                enable()
        return chosen

    def _active_model(self) -> str:
        """Return the resolved model name for the current backend."""
        return default_runtime_model(self.runtime.backend, self.runtime.model)

    def _make_retrieval(self, graph_file: str, graph_files: list[str], graph_source: str) -> RetrievalAgent:
        """A retrieval agent with the current runtime settings over ``graph_files``."""
        return RetrievalAgent(
            graph_file=graph_file,
            graph_files=graph_files,
            graph_source=self._loader_source(graph_source),
            backend=self.runtime.backend,
            model=self._active_model(),
            kg_query_hops=self.runtime.kg_query_hops,
            kg_query_max_nodes=self.runtime.kg_query_max_nodes,
            source_rag=self.runtime.source_rag,
            live_tiled=self.runtime.use_live_tiled,
            tiled_uri=self.runtime.tiled_uri,
        )

    def _rebuild_agents(self) -> None:
        """Recreate retrieval, download, debate, orchestrator, and extractor agents."""
        model = self._active_model()
        graph_file = str(self.graph_path())
        self._union_agent = None            # rebuilt lazily with the new settings
        self.retrieval = self._make_retrieval(
            graph_file,
            self._runtime_json_paths() if self.runtime.graph_source == "json" else [graph_file],
            self.runtime.graph_source,
        )
        self.download = DownloadAgent(
            backend=self.runtime.backend,
            model=model,
            download_delay_seconds=self.cfg.download_delay_seconds,
            validate_downloads=self.cfg.validate_downloads,
        )
        self.debate = EvidenceDebateAgent(
            backend=self.runtime.backend,
            model=model,
            budget=self.llm_budget,
        )
        self.orchestrator = WorkflowOrchestratorAgent(
            backend=self.runtime.backend,
            model=model,
            max_steps=getattr(self.cfg, "max_orchestration_steps", 12),
            budget=self.llm_budget,
        )
        self.paper_evidence = PaperEvidenceAgent(
            backend=self.runtime.backend,
            model=model,
        )
        self.extractor = ExtractorAgent(
            backend=self.runtime.backend,
            model=model,
            schema_path=self.cfg.schema_path,
            chebi_obo_path=self.cfg.chebi_obo_path,
            max_workers=self.cfg.workers,
        )

    def _session_graph_path(self) -> Path:
        """Return the session KG path if it exists, else the initial graph."""
        if self.coord.session_kg.exists():
            return self.coord.session_kg
        return Path(self.coord.initial_graph)

    def _runtime_json_paths(self) -> list[str]:
        """Return unique JSON graph paths from runtime settings."""
        paths = unique_graph_paths(self.runtime.json_graph_paths or [])
        if self.runtime.json_graph_path and self.runtime.json_graph_path not in paths:
            paths = unique_graph_paths([self.runtime.json_graph_path, *paths])
        return paths

    def graph_path(self) -> Path:
        """Resolve the graph file currently used for viewing and retrieval."""
        if self.runtime.graph_source == "json":
            # Check the explicitly-selected primary/viewer path first so that
            # clicking "View" on graph2 while graph1 is first in json_graph_paths
            # doesn't silently return graph1 from the list.
            if self.runtime.json_graph_path:
                resolved = self._try_resolve_runtime_json_graph_path(self.runtime.json_graph_path)
                if resolved is not None:
                    return resolved
            for path in self._runtime_json_paths():
                resolved = self._try_resolve_runtime_json_graph_path(path)
                if resolved is not None:
                    return resolved
        return self._session_graph_path()

    def json_source_files(self) -> list[JsonFile]:
        """The JSON KG files the UI may pick as a graph source: server listings only, each resolved under the roots.

        The names come from :func:`list_storage_kg_json_files` and pass the same root check as every other
        JSON graph read; a path a request supplies never reaches this method.
        """
        files: list[JsonFile] = []
        for rel in list_storage_kg_json_files():
            try:
                path = self._resolve_json_graph_path(rel)
            except (ValueError, FileNotFoundError):
                continue
            gid = graph_id_for_path(rel)
            stem = Path(rel).stem
            from ..library.bundles import graph_source_label, resolve_registered_graph

            # An extracted KG (a registered bundle) is shown by its own name everywhere: not by the virtual file name
            # ``matkg_<name>.json`` that no file of the release folder carries. A KG built on a user schema says so.
            label = graph_source_label(rel) or (gid if resolve_registered_graph(rel) is not None else Path(rel).name)
            files.append(JsonFile(stem[len("matkg_"):] if stem.startswith("matkg_") else stem, gid, label, path))
        return files

    def settings_response(self) -> AgentSettingsResponse:
        """Build the public settings payload from runtime state.

        In JSON mode with no selected graph this also writes the default selection back onto
        ``self.runtime`` (``json_graph_paths`` and ``json_graph_path``).
        """
        available = list_storage_kg_json_files()
        paths = self._runtime_json_paths()
        if self.runtime.graph_source == "json" and not paths:
            paths = default_json_graph_paths(
                configured_graphs=getattr(self.cfg, "graphs", None),
                configured_graph=self.cfg.graph,
                available=available,
            )
            self.runtime.json_graph_paths = list(paths)
            self.runtime.json_graph_path = primary_json_graph_path(paths)
        tiled = self._tiled_status_snapshot()
        return AgentSettingsResponse(
            backend=self.runtime.backend,
            model=self._active_model(),
            graph_source=self.runtime.graph_source,
            workflow_mode=self.runtime.workflow_mode,
            extraction_mode=self.runtime.extraction_mode,
            targeted_max_pages=self.runtime.targeted_max_pages,
            json_graph_path=self.runtime.json_graph_path or primary_json_graph_path(paths),
            json_graph_paths=paths,
            kg_query_max_nodes=self.runtime.kg_query_max_nodes,
            kg_query_hops=self.runtime.kg_query_hops,
            source_rag=self.runtime.source_rag,
            use_live_tiled=self.runtime.use_live_tiled,
            tiled_uri=self.runtime.tiled_uri,
            tiled_api_key_set=tiled["tiled_api_key_set"],
            tiled_status=tiled["tiled_status"],
            tiled_error=tiled["tiled_error"],
            available_json_graphs=available,
            available_graphs=[
                {
                    "path": p,
                    "graph_id": graph_id_for_path(p),
                    "label": graph_label_for_id(graph_id_for_path(p)),
                }
                for p in available
            ],
            selected_graph_ids=[graph_id_for_path(p) for p in paths if p],
            available_cborg_models=list_cborg_models(current_model=self.runtime.model),
            default_ollama_model=default_ollama_model_name(),
        )

    def _tiled_status_snapshot(self) -> dict[str, Any]:
        """Probe Tiled connectivity and overlay the last retrieval status."""
        snap = probe_tiled_status(
            uri=self.runtime.tiled_uri,
            enabled=self.runtime.use_live_tiled,
        )
        last = getattr(getattr(self, "retrieval", None), "_last_tiled_meta", None) or {}
        if last.get("status") and last.get("status") not in {"disabled", "skipped"}:
            snap["tiled_status"] = str(last.get("status") or snap["tiled_status"])
            if last.get("error"):
                snap["tiled_error"] = last.get("error")
        return snap

    def _effective_runtime(self, key: str | None) -> RuntimeSettings:
        """T25D: deployment defaults with ``key``'s saved personal fields on top."""
        if key is None or self.personal_settings is None:
            return self.deployment_runtime
        saved = self.personal_settings.get(key)
        personal = {name: saved[name] for name in PERSONAL_RUNTIME_FIELDS if name in saved}
        base = dataclass_replace(self.deployment_runtime,
                                 json_graph_paths=list(self.deployment_runtime.json_graph_paths))
        return dataclass_replace(base, **personal)

    async def _use_runtime(self, key: str | None) -> None:
        """T25D: make ``key``'s effective settings the active runtime (call under ``self.lock``).

        A no-op on :local. Agents and the retrieval graphs are rebuilt only when the
        effective settings differ from the ones they were built for.
        """
        target = self._effective_runtime(key)
        if target is self.runtime:
            self._runtime_key = key
            return
        if key is not None:
            target = dataclass_replace(target, json_graph_paths=list(target.json_graph_paths))
        changed = target != self.runtime
        self.runtime = target
        self._runtime_key = key
        if not changed:
            return
        self.cfg.model = self.runtime.model
        self._rebuild_agents()
        await self._reload_active_graphs()

    async def _reload_active_graphs(self) -> None:
        """Reload retrieval graphs for the active runtime's graph selection."""
        if self.runtime.graph_source == "json":
            files = [str(resolved) for path in self._runtime_json_paths()
                     if (resolved := self._try_resolve_runtime_json_graph_path(path)) is not None]
            await self._reload_retrieval(str(self.graph_path()), graph_source="json", graph_files=files)
        else:
            path = str(self._session_graph_path())
            await self._reload_retrieval(path, graph_source="splash", graph_files=[path])

    @contextlib.contextmanager
    def runtime_view(self, key: str | None) -> Iterator[None]:
        """T25D: read ``key``'s effective settings synchronously, without rebuilding agents.

        For reads outside a turn (settings, graph view); the body must not ``await``.
        """
        if key is None or self.personal_settings is None or key == self._runtime_key:
            yield
            return
        saved = self.runtime
        view = self._effective_runtime(key)
        self.runtime = dataclass_replace(view, json_graph_paths=list(view.json_graph_paths))
        try:
            yield
        finally:
            self.runtime = saved

    def settings_response_for(self, key: str | None) -> AgentSettingsResponse:
        """T25D: the settings payload with ``key``'s effective settings (GET /settings)."""
        with self.runtime_view(key):
            return self.settings_response()

    async def apply_settings_for(self, key: str | None, update: AgentSettingsUpdate) -> AgentSettingsResponse:
        """T25D: apply an (already checked) update for ``key``; ``None`` updates the server settings.

        On ALS deployment-wide fields go to the server runtime and personal fields to
        ``key``'s own copy, which is persisted; other principals are unaffected.
        """
        if key is None or self.personal_settings is None:
            return await self.apply_settings(update)
        values = update.model_dump(exclude_none=True)
        deployment = {k: v for k, v in values.items() if k in SETTINGS_DEPLOYMENT_FIELDS}
        personal = {k: v for k, v in values.items() if k not in SETTINGS_DEPLOYMENT_FIELDS}
        async with self.lock:
            if deployment:
                await self._use_runtime(None)
                await self.apply_settings(AgentSettingsUpdate(**deployment), locked=True)
            await self._use_runtime(key)
            if personal:
                await self.apply_settings(AgentSettingsUpdate(**personal), locked=True)
                touched = {name for field_name in personal for name in _UPDATE_TOUCHES.get(field_name, ())}
                self.personal_settings.update(key, {
                    name: getattr(self.runtime, name) for name in PERSONAL_RUNTIME_FIELDS if name in touched})
            return self.settings_response()

    async def apply_settings(self, update: AgentSettingsUpdate, *, locked: bool = False) -> AgentSettingsResponse:
        """Apply a settings update and rebuild agents when backend or graph changes.

        Args:
            update: the fields to change; ``None`` fields are left as they are.
            locked: the caller already holds ``self.lock`` and chose the active runtime (T25D).

        Raises:
            ValueError: the model name is empty, or JSON mode is selected while no JSON graph
                is selected and storage/kg lists none (the route answers 400).
        """
        async with (contextlib.nullcontext() if locked else self.lock):
            if not locked:
                await self._use_runtime(None)
            backend_changed = False
            model_changed = False
            graph_changed = False

            if update.backend is not None and update.backend != self.runtime.backend:
                self.runtime.backend = update.backend
                backend_changed = True
                if update.model is None:
                    self.runtime.model = default_runtime_model(self.runtime.backend)
                    self.cfg.model = self.runtime.model
                    model_changed = True

            if update.model is not None:
                normalized = normalize_cborg_model(update.model.strip()) or ""
                if not normalized:
                    raise ValueError("Model name cannot be empty")
                if self.runtime.backend == "cborg":
                    # Free-model policy (owner decision 2026-11-09): the frozen route keeps its shape; a paid
                    # id is replaced by the default free model (the UI shows the notice).
                    normalized = _free_cborg_model(normalized)
                if normalized != self.runtime.model:
                    self.runtime.model = normalized
                    self.cfg.model = normalized
                    model_changed = True

            if update.graph_source is not None and update.graph_source != self.runtime.graph_source:
                self.runtime.graph_source = update.graph_source
                graph_changed = True

            if update.workflow_mode is not None:
                self.runtime.workflow_mode = update.workflow_mode
                self.cfg.workflow_mode = update.workflow_mode

            if update.extraction_mode is not None:
                self.runtime.extraction_mode = update.extraction_mode
                self.cfg.extraction_mode = update.extraction_mode

            if update.targeted_max_pages is not None:
                self.runtime.targeted_max_pages = int(update.targeted_max_pages)
                self.cfg.targeted_max_pages = int(update.targeted_max_pages)

            if update.kg_query_max_nodes is not None:
                self.runtime.kg_query_max_nodes = clamp_kg_query_max_nodes(update.kg_query_max_nodes)
            if update.kg_query_hops is not None:
                self.runtime.kg_query_hops = clamp_kg_query_hops(update.kg_query_hops)
            if update.source_rag is not None:
                self.runtime.source_rag = bool(update.source_rag)
            if update.use_live_tiled is not None:
                self.runtime.use_live_tiled = bool(update.use_live_tiled)
            if update.tiled_uri is not None:
                cleaned = str(update.tiled_uri).strip()
                fallback = self.runtime.tiled_uri or "http://127.0.0.1:8000"
                self.runtime.tiled_uri = (
                    coerce_local_tiled_uri(cleaned, default=fallback) if cleaned else None
                )
            setter = getattr(self.retrieval, "set_query_limits", None)
            if callable(setter):
                setter(
                    hops=self.runtime.kg_query_hops,
                    max_nodes=self.runtime.kg_query_max_nodes,
                )
            rag_setter = getattr(self.retrieval, "set_source_rag", None)
            if callable(rag_setter):
                rag_setter(self.runtime.source_rag)
            tiled_setter = getattr(self.retrieval, "set_live_tiled", None)
            if callable(tiled_setter):
                tiled_setter(self.runtime.use_live_tiled, uri=self.runtime.tiled_uri)

            # selected_graph_ids → resolve to paths from storage/kg when no
            # explicit json_graph_paths was provided.
            if update.selected_graph_ids is not None and update.json_graph_paths is None:
                avail_for_ids = list_storage_kg_json_files()
                # Build graph_id → sorted candidate paths; take last (highest version).
                id_to_candidates: dict[str, list[str]] = {}
                for _p in avail_for_ids:
                    _gid = graph_id_for_path(_p)
                    id_to_candidates.setdefault(_gid, []).append(_p)
                resolved_by_id = [
                    sorted(id_to_candidates[gid])[-1]
                    for gid in update.selected_graph_ids
                    if gid in id_to_candidates
                ]
                if resolved_by_id:
                    resolved_by_id = unique_graph_paths(resolved_by_id)
                    if resolved_by_id != self._runtime_json_paths():
                        self.runtime.json_graph_paths = resolved_by_id
                        self.runtime.json_graph_path = primary_json_graph_path(resolved_by_id)
                        graph_changed = True

            if update.json_graph_paths is not None:
                normalized_paths = unique_graph_paths(update.json_graph_paths)
                if normalized_paths != self._runtime_json_paths():
                    self.runtime.json_graph_paths = normalized_paths
                    if update.json_graph_path is None:
                        self.runtime.json_graph_path = primary_json_graph_path(normalized_paths)
                    graph_changed = True

            if update.json_graph_path is not None:
                normalized = normalize_graph_path(update.json_graph_path)
                # Always treat an explicit json_graph_path as a viewer-selected
                # override so clicking VIEW on the same graph a second time still
                # refreshes the payload (graph_changed must be True unconditionally).
                self.runtime.json_graph_path = normalized
                graph_changed = True
                if update.json_graph_paths is None:
                    self.runtime.json_graph_paths = [normalized] if normalized else []

            available = list_storage_kg_json_files()
            if self.runtime.graph_source == "json":
                if not self._runtime_json_paths():
                    self.runtime.json_graph_paths = default_json_graph_paths(
                        configured_graphs=getattr(self.cfg, "graphs", None),
                        configured_graph=self.cfg.graph,
                        available=available,
                    )
                    self.runtime.json_graph_path = primary_json_graph_path(self.runtime.json_graph_paths)
                if not self._runtime_json_paths() and not available:
                    raise ValueError("No JSON knowledge graph files found in storage/kg")
                active_graph_path = self.graph_path()
                active_graph_source = "json"
                active_graph_files = [
                    str(resolved)
                    for path in self._runtime_json_paths()
                    if (resolved := self._try_resolve_runtime_json_graph_path(path)) is not None
                ]
            else:
                active_graph_path = self._session_graph_path()
                active_graph_source = "splash"
                active_graph_files = [str(active_graph_path)]
                if graph_changed:
                    self._sync_session_graph_from_splash()
                    active_graph_path = self._session_graph_path()
                    active_graph_files = [str(active_graph_path)]

            if backend_changed or model_changed:
                self._rebuild_agents()

            if backend_changed or graph_changed:
                await self._reload_retrieval(
                    str(active_graph_path),
                    graph_source=active_graph_source,
                    graph_files=active_graph_files,
                )

            return self.settings_response()

    def graph_payload(self) -> GraphPayload:
        """Load the current graph as a GraphPayload, or an empty payload if missing."""
        self._refresh_session_graph()
        path = self.graph_path()
        if not path.exists():
            return GraphPayload(nodes=[], edges=[], source_path=str(path))
        return graph_payload_from_file(path)

    def _retrieval_graph_paths(self, fallback: Path) -> dict[str, Path]:
        """Map retrieval graph ids to existing filesystem paths, skipping Tiled."""
        mapping: dict[str, Path] = {}
        graphs = getattr(self.turn_retrieval, "_graphs", None) or {}
        if isinstance(graphs, dict):
            for gid, kg in graphs.items():
                if str(gid) == TILED_GRAPH_ID:
                    continue
                raw = getattr(kg, "graph_path", None)
                if not raw or str(raw).startswith("tiled:"):
                    continue
                path = Path(str(raw))
                if path.exists():
                    mapping[str(gid)] = path
        if not mapping:
            mapping[graph_id_for_path(str(fallback))] = fallback
        return mapping

    def _query_graph_payload(self, verdict: dict[str, Any], graph_path: Path) -> GraphPayload:
        """Build a subgraph payload for nodes selected in a verdict."""
        selected_ids = [str(node) for node in (verdict.get("selected") or []) if str(node).strip()]
        selected_hits = verdict.get("selected_hits") or []
        return query_graph_payload(
            selected_ids=selected_ids,
            selected_hits=selected_hits if isinstance(selected_hits, list) else [],
            graph_path=graph_path,
            graph_paths_by_id=self._retrieval_graph_paths(graph_path),
            graphs_by_id=getattr(self.turn_retrieval, "_graphs", None),
        )

    def _query_graph_event(self, payload: GraphPayload) -> dict[str, Any]:
        """Return nodes and edges from a GraphPayload for a progress event."""
        dumped = _model_to_jsonable(payload)
        return {
            "nodes": dumped.get("nodes") or [],
            "edges": dumped.get("edges") or [],
        }

    async def search_graph_nodes(self, query: str, limit: int = 10) -> GraphNodeSearchResponse:
        """Rank graph nodes matching a text query.

        Asks the retrieval agent for up to three times ``limit`` (at most 25) matches, drops
        ``unknown``-typed stubs and returns at most ``limit`` results.

        Raises:
            ValueError: the query is blank.
        """
        query = query.strip()
        if not query:
            raise ValueError("Search query is required")
        # Ask for extra candidates because unresolved Unknown stubs are not useful in the UI.
        ranked = await self.retrieval.search_node_scores(query, min(25, max(limit * 3, limit)))
        graph_path = self.graph_path()
        results: list[GraphNodeSearchResult] = []
        graphs = getattr(self.retrieval, "_graphs", {}) or {}
        for match in ranked.get("matches") or []:
            gid = _string_value(match.get("graph_id")) or None
            kg = graphs.get(gid) if gid else None
            match_path = Path(getattr(kg, "graph_path", "") or graph_path)
            node = graph_node_from_file(match_path, _string_value(match.get("id")))
            if node is None and kg is not None:
                raw = getattr(kg, "nodes", {}).get(_string_value(match.get("id")))
                if isinstance(raw, dict):
                    node = _graph_node_from_raw(raw)
            if node is None or node.type.strip().lower() == UNKNOWN_NODE_TYPE:
                continue
            if gid:
                node.graph_id = gid
                node.graph_label = graph_label_for_id(gid)
            results.append(
                GraphNodeSearchResult(node=node, score=float(match.get("score") or 0.0))
            )
            if len(results) >= limit:
                break
        return GraphNodeSearchResponse(
            query=query,
            retrieval_backend=_string_value(ranked.get("retrieval_backend"), "lexical"),
            results=results,
        )

    def ensure_tiled_lookup(self, node_id: str) -> Any:  # noqa: ANN401  # Any: a TiledLookupGraph or a donor KnowledgeGraph (untyped legacy class)
        """Reuse the in-memory Tiled graph; only page GraphQL when it is empty.

        Returns:
            The Tiled lookup graph with nodes, or whatever the retrieval agent held (possibly
            ``None`` or an empty graph) when the GraphQL lookup found nothing.
        """
        graphs = getattr(self.retrieval, "_graphs", None)
        if not isinstance(graphs, dict):
            self.retrieval._graphs = {}
            graphs = self.retrieval._graphs
        kg = graphs.get(TILED_GRAPH_ID)
        if kg is not None and getattr(kg, "nodes", None):
            return kg
        pack = lookup_experiment_identity(
            node_id,
            uri=getattr(self.retrieval, "_tiled_uri", None),
            enabled=True,
            include_catalog=False,
        )
        if pack.graph is not None and pack.graph.nodes:
            graphs[TILED_GRAPH_ID] = pack.graph
            return pack.graph
        return kg

    def tiled_neighborhood_payload(self, node_id: str, hops: int = CITE_FOCUS_HOPS) -> GraphPayload:
        """Return the Tiled neighborhood subgraph for a node id, ``hops`` deep (clamped, node-capped)."""
        kg = self.ensure_tiled_lookup(node_id)
        if kg is None:
            return GraphPayload(nodes=[], edges=[], source_path=TILED_SOURCE_PATH)
        return graph_neighborhood_from_lookup(kg, node_id, hops)

    def tiled_neighborhood_result(self, node_id: str, hops: int = CITE_FOCUS_HOPS) -> tuple[GraphPayload, bool]:
        """:meth:`tiled_neighborhood_payload` plus whether the node cap cut it."""
        kg = self.ensure_tiled_lookup(node_id)
        if kg is None:
            return GraphPayload(nodes=[], edges=[], source_path=TILED_SOURCE_PATH), False
        return graph_neighborhood_and_cut(kg, node_id, hops)

    def attach_llm_budget(self, budget: BudgetPort) -> None:
        """Count the orchestrator's and debate's model calls against the curation budget (``BudgetPort``; T17B P2)."""
        self.llm_budget = budget
        self._rebuild_agents()

    def attach_tiled_save(self, target: SaveTarget) -> None:
        """Route the UI Save to a journaled multi-write on Tiled and the session graph to the effective record.

        The session graph file is rebuilt from the active snapshot plus the in-flight journal entries and the agents
        are rebuilt over it, so a restart after a crash shows the journaled edit before any recovery has run.
        """
        self.tiled_save = TiledSaveBackend(target)
        self._sync_session_graph_from_splash()
        self._rebuild_agents()

    def attach_tiled_save_provider(self, provider: SaveBackendProvider) -> None:
        """Route the UI Save to a backend resolved per request (``:local``; owner decision 2026-11-04, tenth set).

        Like :meth:`attach_tiled_save`, but the target is the deployment's active publication at the time of each
        Save. Before the first publication the session graph is left as it is and Save is the typed 501; no
        Splash call is made in either case.
        """
        self.tiled_save_provider = provider
        self._sync_session_graph_from_splash()
        self._rebuild_agents()

    def _save_backend(self, corpus: str | None = None) -> TiledSaveBackend | None:
        """The Tiled Save backend: the fixed one, the lazily resolved one, or ``None`` (the legacy Splash path).

        ``corpus`` names the corpus shown in the graph view (owner decision 2026-11-09, eighteenth set): the lazily
        resolved provider then hands back that corpus's live version; the fixed backend accepts only its own scope.

        Raises:
            ContractError: ``UNSUPPORTED_CAPABILITY`` when a provider is attached but no publication is active, or
                the named corpus is not live (the route answers 501 and ``can_save`` is false; never a 500).
        """
        if self.tiled_save is not None:
            if corpus is not None and corpus != self.tiled_save.t.scope:
                raise ContractError(ErrorCode.UNSUPPORTED_CAPABILITY,
                                    f"corpus {corpus!r} is not the Save target of this deployment", retryable=False)
            return self.tiled_save
        if self.tiled_save_provider is not None:
            return self.tiled_save_provider.backend(corpus)
        return None

    def corpus_editable(self, corpus: str) -> bool:
        """The editable-source rule of the graph view.

        The Tiled graph source ``tiled:<corpus>`` may be edited iff ``corpus`` is live on this deployment's Save
        target (``LocalSaveProvider.available(corpus)``), or is the fixed target's scope.
        """
        if self.tiled_save is not None:
            return corpus == self.tiled_save.t.scope
        if self.tiled_save_provider is None:
            return False
        return self.tiled_save_provider.available(corpus)

    def _corpus_edit_path(self, corpus: str) -> Path:
        """Scratch file of the effective record of a corpus edited through a graph source while another is shown."""
        return self.coord.session_kg.with_name(f"kg.edit.{corpus}.json")

    def save_available(self) -> bool:
        """Whether a Save could reach its target now (``can_save`` of ``GET /v1/capabilities``)."""
        if self.tiled_save is not None or self.tiled_save_provider is None:
            return True
        return self.tiled_save_provider.available()

    @property
    def _splash(self) -> Untyped:
        """The Splash client module, or the no-op stand-in when Saves go to Tiled (T18D: no Splash call)."""
        if self.tiled_save is None and self.tiled_save_provider is None:
            return kg_update
        return _TILED_SAVE_NO_SPLASH

    def _materialize_effective_graph(self, graph_path: Path, backend: TiledSaveBackend) -> None:
        """Write the effective record (active snapshot plus in-flight journal entries) to the session graph file.

        Every reader (``/graph``, node search and detail, retrieval) reads that file, so a journaled edit is
        visible to all of them at once. A pure function of the snapshot and the journal: a reverted edit
        disappears on the next call.
        """
        effective = backend.effective_graph()
        text = json.dumps(effective, indent=2, ensure_ascii=False)
        try:
            same = graph_path.read_text(encoding="utf-8") == text
        except OSError:
            same = False
        if not same:
            graph_path.parent.mkdir(parents=True, exist_ok=True)
            graph_path.write_text(text, encoding="utf-8")
            _GRAPH_JSON_CACHE.pop(str(graph_path), None)

    async def update_graph_node(
        self, node_id: str, update: GraphNodeUpdateRequest, ctx: RequestContext | None = None, *,
        corpus: str | None = None,
    ) -> GraphNode:
        """Patch a splash-mode node, its snippets, and incident relationships.

        With a Tiled save target (T18D) this is a journaled multi-write on Tiled with no Splash call:
        authorization, the switch refusal and the recovery of earlier half-done Saves come first, the diff is
        journaled and written to Tiled, and the request returns only after the Tiled effect (Q12).

        ``corpus`` is the corpus shown in the graph view (owner decision 2026-11-09): ``None`` edits the active
        publication the editable default shows; a corpus other than the shown one is edited through its own live
        backend and per-corpus journal, over a scratch copy of its effective record, so the session graph on screen
        (and retrieval over it) is left untouched.

        Raises:
            ValueError: JSON graph mode, or ``code_snippet`` set on a non-CodeSnippet node, or an
                invalid relationship or snippet update.
            FileNotFoundError: the node, a relationship endpoint or its Splash entity is missing.
            ContractError: ``DENIED`` without a request context on the Tiled path;
                ``UNSUPPORTED_CAPABILITY`` from the save provider before the first publication.
            StaleSave: the Tiled save was made from an out-of-date copy (Q10).
        """
        if self.runtime.graph_source == "json":
            raise ValueError("Editing node properties requires splash graph mode")

        tiled = self._save_backend(corpus)   # :local before the first publication: UNSUPPORTED_CAPABILITY (501)
        graph_path = self.graph_path()
        shown = True            # whether the edited corpus is the one the session graph shows
        if tiled is not None:
            if ctx is None:
                raise ContractError(ErrorCode.DENIED, "no server-resolved request context")
            if corpus is not None:
                try:
                    default = self._save_backend()
                except ContractError:
                    default = None
                shown = default is not None and default.t.scope == tiled.t.scope
                if not shown:
                    graph_path = self._corpus_edit_path(corpus)
            await asyncio.to_thread(tiled.prepare, ctx)
            self._materialize_effective_graph(graph_path, tiled)
        data = _load_session_graph(graph_path)
        before: dict[str, Any] | None = None
        if tiled is not None:    # never mutate the parse cache: a failed Save must leave readers untouched
            data = copy.deepcopy(data)
            before = copy.deepcopy(data)
        thing = _find_thing(data, node_id)
        if thing is None:
            raise FileNotFoundError(f"Node not found: {node_id}")

        splash_entity = self._splash.splash_find_entity_by_matkg_id(node_id)
        if splash_entity is None:
            raise FileNotFoundError(f"Splash entity not found for node: {node_id}")

        if update.relationship_updates is not None:
            self._validate_relationship_updates(
                data,
                edited_node_id=node_id,
                updates=update.relationship_updates,
            )

        normalized_type = _normalize_node_type(update.type) if update.type is not None else None
        will_be_snippet = (
            normalized_type.lower() == "codesnippet"
            if normalized_type is not None
            else _is_code_snippet_raw(thing)
        )
        if update.code_snippet is not None and not will_be_snippet:
            raise ValueError("code_snippet can only be set on CodeSnippet nodes")

        splash_props = _apply_node_field_updates(
            thing,
            label=update.label,
            node_type=normalized_type,
            description=update.description,
            code_snippet=update.code_snippet,
            publications=update.publications,
        )

        self._splash.splash_update_entity(
            splash_entity["id"],
            name=update.label if update.label is not None else None,
            entity_type=normalized_type,
            properties=splash_props or None,
        )

        if update.linked_code_snippets is not None:
            await self._apply_linked_snippet_updates(
                data,
                subject_node_id=node_id,
                subject_splash_id=str(splash_entity["id"]),
                updates=update.linked_code_snippets,
            )

        if update.relationship_updates is not None:
            self._apply_relationship_updates(
                data,
                edited_node_id=node_id,
                updates=update.relationship_updates,
            )

        if tiled is not None and ctx is not None and before is not None:
            await asyncio.to_thread(tiled.save, ctx, before, data)
            self._materialize_effective_graph(graph_path, tiled)
        else:
            _save_session_graph(graph_path, data)
        if shown:
            await self.retrieval.reload_kg(str(graph_path), graph_source=self._loader_source("splash"))

        node = graph_node_from_file(graph_path, node_id)
        if node is None:
            raise FileNotFoundError(f"Node not found after update: {node_id}")
        return node

    @staticmethod
    def _validate_relationship_updates(
        data: dict[str, Any],
        *,
        edited_node_id: str,
        updates: list[GraphRelationshipUpdate],
    ) -> None:
        """Reject relationship edits that do not involve the edited node or known endpoints."""
        for update in updates:
            source = update.source.strip()
            target = update.target.strip()
            _normalize_relationship_predicate(update.predicate)
            if edited_node_id not in {source, target}:
                raise ValueError("Relationship update must involve the edited node")
            if source == target:
                raise ValueError("Self relationships are not supported")
            if _find_thing(data, source) is None:
                raise FileNotFoundError(f"Relationship source node not found: {source}")
            if _find_thing(data, target) is None:
                raise FileNotFoundError(f"Relationship target node not found: {target}")

    def _apply_relationship_updates(
        self,
        data: dict[str, Any],
        *,
        edited_node_id: str,
        updates: list[GraphRelationshipUpdate],
    ) -> None:
        """Add or remove associations for the edited node in JSON and Splash."""
        associations = data.setdefault("associations", [])
        if not isinstance(associations, list):
            associations = []
            data["associations"] = associations

        self._validate_relationship_updates(
            data,
            edited_node_id=edited_node_id,
            updates=updates,
        )

        for update in updates:
            source = update.source.strip()
            target = update.target.strip()
            predicate = _normalize_relationship_predicate(update.predicate)
            source_entity = self._splash.splash_find_entity_by_matkg_id(source)
            target_entity = self._splash.splash_find_entity_by_matkg_id(target)
            if source_entity is None:
                raise FileNotFoundError(f"Splash entity not found for node: {source}")
            if target_entity is None:
                raise FileNotFoundError(f"Splash entity not found for node: {target}")

            def is_exact(raw: object) -> bool:
                """Return True if an association matches the source, predicate, and target."""
                if not isinstance(raw, dict):
                    return False
                return (
                    _string_value(raw.get("subject") or raw.get("source")) == source
                    and _string_value(raw.get("predicate"), DEFAULT_PREDICATE) == predicate
                    and _string_value(raw.get("object") or raw.get("target")) == target
                )

            splash_links = self._splash.splash_find_links(
                subject_id=str(source_entity["id"]),
                predicate=predicate,
                object_id=str(target_entity["id"]),
            )
            if update.action == "add":
                if not any(is_exact(raw) for raw in associations):
                    associations.append(
                        {"subject": source, "predicate": predicate, "object": target}
                    )
                if not splash_links:
                    self._splash.splash_create_link(
                        subject_id=str(source_entity["id"]),
                        predicate=predicate,
                        object_id=str(target_entity["id"]),
                    )
                continue

            associations[:] = [raw for raw in associations if not is_exact(raw)]
            for link in splash_links:
                self._splash.splash_delete_link(str(link["id"]))

    async def _apply_linked_snippet_updates(
        self,
        data: dict[str, Any],
        *,
        subject_node_id: str,
        subject_splash_id: str,
        updates: list[LinkedCodeSnippetUpdate],
    ) -> None:
        """Upsert or unlink code snippets associated with a node.

        ``updates`` is the complete desired set: every snippet currently linked to the node that
        is not upserted here is unlinked at the end. A temp/new id (or none) mints a new
        ``matkg:snippet...`` thing; a known id updates or recreates that thing. Mutates ``data``
        in place and mirrors every change to Splash through ``self._splash``.

        Raises:
            ValueError: an upsert has no code body (neither in the update nor on the linked snippet).
        """
        current = {
            snippet.id: snippet
            for snippet in _linked_code_snippets_from_data(data, subject_node_id)
        }
        desired_ids: set[str] = set()
        associations = data.setdefault("associations", [])
        if not isinstance(associations, list):
            associations = []
            data["associations"] = associations
        things = data.setdefault("things", [])
        if not isinstance(things, list):
            things = []
            data["things"] = things

        def unlink_snippet(snippet_id: str) -> None:
            """Remove has_code_snippet associations for the given snippet id."""
            kept = [
                assoc
                for assoc in associations
                if not (
                    isinstance(assoc, dict)
                    and _string_value(assoc.get("predicate"), DEFAULT_PREDICATE) == HAS_CODE_SNIPPET_PREDICATE
                    and (
                        (
                            _string_value(assoc.get("subject") or assoc.get("source")) == subject_node_id
                            and _string_value(assoc.get("object") or assoc.get("target")) == snippet_id
                        )
                        or (
                            _string_value(assoc.get("object") or assoc.get("target")) == subject_node_id
                            and _string_value(assoc.get("subject") or assoc.get("source")) == snippet_id
                        )
                    )
                )
            ]
            associations[:] = kept
            snippet_entity = self._splash.splash_find_entity_by_matkg_id(snippet_id)
            if snippet_entity is None:
                return
            for link in self._splash.splash_find_links(
                subject_id=subject_splash_id,
                predicate=HAS_CODE_SNIPPET_PREDICATE,
                object_id=str(snippet_entity["id"]),
            ):
                self._splash.splash_delete_link(str(link["id"]))
            for link in self._splash.splash_find_links(
                subject_id=str(snippet_entity["id"]),
                predicate=HAS_CODE_SNIPPET_PREDICATE,
                object_id=subject_splash_id,
            ):
                self._splash.splash_delete_link(str(link["id"]))

        for item in updates:
            if item.action == "unlink":
                if item.id:
                    unlink_snippet(item.id)
                continue

            code_text = item.code_snippet
            if code_text is None and item.id and item.id in current:
                code_text = current[item.id].code_snippet
            code_text = str(code_text or "").strip()
            if not code_text:
                raise ValueError("linked code snippets require a code_snippet body")

            label = (item.label or "").strip()
            function_name = (item.function_name or "").strip() or None
            code_language = (item.code_language or "").strip() or None
            if not label:
                label = function_name or "code snippet"

            if item.id and not _is_temp_snippet_id(item.id):
                snippet_id = item.id
                existing = _find_thing(data, snippet_id)
                if existing is None:
                    existing = _snippet_thing_payload(
                        snippet_id=snippet_id,
                        label=label,
                        function_name=function_name,
                        code_language=code_language,
                        code_snippet=code_text,
                    )
                    things.append(existing)
                else:
                    existing["name"] = label
                    existing["function_name"] = function_name
                    existing["code_language"] = code_language
                    existing["code_snippet"] = code_text
                    existing["category"] = CODE_SNIPPET_CATEGORY

                splash_snippet = self._splash.splash_find_entity_by_matkg_id(snippet_id)
                snippet_props = {
                    "matkg_id": snippet_id,
                    "code_snippet": code_text,
                    "function_name": function_name,
                    "code_language": code_language,
                }
                if splash_snippet is None:
                    splash_snippet = self._splash.splash_create_entity(
                        entity_type=CODE_SNIPPET_CATEGORY,
                        name=label,
                        uri=snippet_id,
                        properties=snippet_props,
                    )
                    self._splash.splash_create_link(
                        subject_id=subject_splash_id,
                        predicate=HAS_CODE_SNIPPET_PREDICATE,
                        object_id=str(splash_snippet["id"]),
                    )
                    associations.append(
                        {
                            "subject": subject_node_id,
                            "predicate": HAS_CODE_SNIPPET_PREDICATE,
                            "object": snippet_id,
                        }
                    )
                else:
                    self._splash.splash_update_entity(
                        str(splash_snippet["id"]),
                        name=label,
                        properties=snippet_props,
                    )
                    linked = any(
                        isinstance(assoc, dict)
                        and _string_value(assoc.get("predicate"), DEFAULT_PREDICATE) == HAS_CODE_SNIPPET_PREDICATE
                        and (
                            (
                                _string_value(assoc.get("subject") or assoc.get("source")) == subject_node_id
                                and _string_value(assoc.get("object") or assoc.get("target")) == snippet_id
                            )
                            or (
                                _string_value(assoc.get("object") or assoc.get("target")) == subject_node_id
                                and _string_value(assoc.get("subject") or assoc.get("source")) == snippet_id
                            )
                        )
                        for assoc in associations
                    )
                    if not linked:
                        self._splash.splash_create_link(
                            subject_id=subject_splash_id,
                            predicate=HAS_CODE_SNIPPET_PREDICATE,
                            object_id=str(splash_snippet["id"]),
                        )
                        associations.append(
                            {
                                "subject": subject_node_id,
                                "predicate": HAS_CODE_SNIPPET_PREDICATE,
                                "object": snippet_id,
                            }
                        )
                desired_ids.add(snippet_id)
                continue

            snippet_id = _new_snippet_matkg_id(
                label=label,
                function_name=function_name or "",
                code=code_text,
            )
            things.append(
                _snippet_thing_payload(
                    snippet_id=snippet_id,
                    label=label,
                    function_name=function_name,
                    code_language=code_language,
                    code_snippet=code_text,
                )
            )
            associations.append(
                {
                    "subject": subject_node_id,
                    "predicate": HAS_CODE_SNIPPET_PREDICATE,
                    "object": snippet_id,
                }
            )
            splash_snippet = self._splash.splash_create_entity(
                entity_type=CODE_SNIPPET_CATEGORY,
                name=label,
                uri=snippet_id,
                properties={
                    "matkg_id": snippet_id,
                    "code_snippet": code_text,
                    "function_name": function_name,
                    "code_language": code_language,
                },
            )
            self._splash.splash_create_link(
                subject_id=subject_splash_id,
                predicate=HAS_CODE_SNIPPET_PREDICATE,
                object_id=str(splash_snippet["id"]),
            )
            desired_ids.add(snippet_id)

        for stale_id in set(current) - desired_ids:
            unlink_snippet(stale_id)

    async def search_publications(
        self,
        query: str,
        *,
        max_results: int = 20,
        include_external: bool = False,
    ) -> PublicationSearchResponse:
        """Search graph-linked publications, optionally including OpenAlex.

        Raises:
            ValueError: the query is blank.
        """
        query = query.strip()
        if not query:
            raise ValueError("Search query is required")
        graph_path = self.graph_path()
        loop = asyncio.get_event_loop()

        def retrieve_node_ids() -> list[str]:
            """Retrieve KG node ids matching the publication search query."""
            graph_source = "json" if self.runtime.graph_source == "json" else self._loader_source(self.cfg.kg_mode)
            kg = krag.KnowledgeGraph(str(graph_path), graph_source=graph_source)
            infos = krag.retrieve_nodes(query, kg)
            return [str(getattr(info, "id", info)) for info in infos]

        matched_node_ids = await loop.run_in_executor(None, retrieve_node_ids)
        publications = publications_for_selected_nodes(graph_path, matched_node_ids)
        publications = _rank_publications(query, publications, max_results)
        if include_external:
            external = await loop.run_in_executor(
                None,
                lambda: _search_openalex_publications(query, max_results),
            )
            publications = _merge_publications_prefer_existing(publications, external)
            publications = _rank_publications(query, publications, max_results)

        return PublicationSearchResponse(
            status="ok",
            query=query,
            publications=publications,
            matched_node_ids=matched_node_ids,
            source="kg+openalex" if include_external else "kg",
        )

    def _upload_dir(self) -> Path:
        """Return the workdir uploads directory, creating it if needed."""
        path = Path(self.cfg.workdir) / "uploads"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _uploaded_graph_path(self, filename: str) -> Path:
        """Build a .json path under uploads for the given filename."""
        clean = Path(filename or "uploaded_graph.json").name
        if not clean.lower().endswith(".json"):
            clean = f"{clean}.json"
        return self._upload_dir() / clean

    def save_uploaded_graph(self, filename: str, graph: dict[str, Any]) -> GraphUploadResponse:
        """Validate and write an uploaded MatKG JSON graph.

        Raises:
            ValueError: ``things`` or ``associations`` is not a list.
        """
        if not isinstance(graph.get("things"), list) or not isinstance(graph.get("associations"), list):
            raise ValueError("Uploaded graph must be a MatKG JSON with list fields: things and associations")
        graph_path = self._uploaded_graph_path(filename)
        graph_path.write_text(json.dumps(graph, indent=2, ensure_ascii=False), encoding="utf-8")
        payload = graph_payload_from_file(graph_path)
        return GraphUploadResponse(graph=payload, graph_path=str(graph_path), filename=graph_path.name)

    def _resolve_json_graph_path(self, path: str) -> Path:
        """Resolve a JSON graph path, requiring it under storage/kg or uploads."""
        from ..library.bundles import resolve_registered_graph  # T38 additive hook: a registered KG bundle

        bundle_graph = resolve_registered_graph(path)
        if bundle_graph is not None:
            return bundle_graph
        graph_path = Path(path)
        if not graph_path.is_absolute():
            graph_path = (project_root() / graph_path).resolve()
        else:
            graph_path = graph_path.resolve()

        allowed_roots = [
            self._upload_dir().resolve(),
            storage_kg_dir().resolve(),
        ]
        if not any(graph_path.is_relative_to(root) for root in allowed_roots):
            raise ValueError("JSON graph path must be under storage/kg or uploaded graphs")
        if not graph_path.exists():
            raise FileNotFoundError(f"JSON graph not found: {path}")
        return graph_path

    def _configured_graph_paths(self) -> list[Path]:
        """Resolve configured graph paths against the project root."""
        roots: list[Path] = []
        for raw in collect_graph_paths(getattr(self.cfg, "graphs", None), self.cfg.graph):
            candidate = Path(raw)
            if not candidate.is_absolute():
                candidate = (project_root() / candidate).resolve()
            else:
                candidate = candidate.resolve()
            roots.append(candidate)
        return roots

    def _try_resolve_runtime_json_graph_path(self, path: str) -> Path | None:
        """Resolve a runtime JSON graph path; ``None`` (logged) for a missing or empty file.

        A ``ValueError`` (path outside storage/kg and uploads) propagates.
        """
        try:
            return self._resolve_runtime_json_graph_path(path)
        except FileNotFoundError:
            logger.warning("Skipping missing JSON graph %s", path)
            return None
        except ValueError:
            raise

    def _resolve_runtime_json_graph_path(self, path: str) -> Path:
        """Resolve and validate a runtime JSON graph path.

        Raises:
            FileNotFoundError: the file is missing or empty.
            ValueError: a non-configured path outside storage/kg and uploads.
        """
        graph_path = Path(path)
        if not graph_path.is_absolute():
            graph_path = (project_root() / graph_path).resolve()
        else:
            graph_path = graph_path.resolve()
        if any(graph_path == configured for configured in self._configured_graph_paths()):
            if not graph_path.exists():
                raise FileNotFoundError(f"JSON graph not found: {path}")
            if graph_path.stat().st_size == 0:
                raise FileNotFoundError(f"JSON graph empty: {path}")
            return graph_path
        resolved = self._resolve_json_graph_path(path)
        if resolved.stat().st_size == 0:
            raise FileNotFoundError(f"JSON graph empty: {path}")
        return resolved

    async def _reload_retrieval(
        self,
        graph_file: str,
        *,
        graph_source: str,
        graph_files: list[str] | None = None,
        agent: Any = None,  # noqa: ANN401  # Any: a retrieval agent (the multi-corpus one for a union turn)
    ) -> dict[str, Any]:
        """Reload the retrieval agent KG, falling back if graph_files is unsupported."""
        reload = (agent if agent is not None else self.retrieval).reload_kg
        graph_source = self._loader_source(graph_source)
        try:
            return await reload(graph_file, graph_source=graph_source, graph_files=graph_files)
        except TypeError:
            return await reload(graph_file, graph_source=graph_source)

    async def _query_retrieval(
        self,
        question: str,
        *,
        history: list[dict[str, str]] | None = None,
        source_rag: bool | None = None,
        use_live_tiled: bool | None = None,
    ) -> dict[str, Any]:
        """Query the retrieval agent with history, source RAG, and Tiled flags."""
        enabled = self.runtime.source_rag if source_rag is None else bool(source_rag)
        tiled_enabled = (
            self.runtime.use_live_tiled if use_live_tiled is None else bool(use_live_tiled)
        )
        agent = self.turn_retrieval
        read_path = getattr(self, "_read_path", None)
        if read_path is not None:
            return cast(dict[str, Any], note_retrieval(agent, await read_path.query(
                question, history=history, source_rag=enabled, use_live_tiled=tiled_enabled
            )))
        tiled_setter = getattr(agent, "set_live_tiled", None)
        if callable(tiled_setter):
            tiled_setter(tiled_enabled, uri=self.runtime.tiled_uri)
        query = agent.query
        try:
            return note_retrieval(agent, await query(question, history=history, source_rag=enabled))
        except TypeError:
            try:
                return note_retrieval(agent, await query(question, history=history))
            except TypeError:
                return note_retrieval(agent, await query(question))

    def _trace_env(self) -> dict[str, Any]:
        """Git sha, models, settings, and graph fingerprints for the open turn."""
        key = _SETTINGS_KEY.get()
        runtime = self.runtime if key == self._runtime_key else self._effective_runtime(key)
        model = default_runtime_model(runtime.backend, runtime.model)
        built = runtime is self.runtime  # T25D: agents not yet rebuilt for this caller otherwise
        retrieval_model = (getattr(self.retrieval, "_model", None) if built else None) or model
        orchestrator_model = (getattr(self.orchestrator, "_model", None) if built else None) or model
        paths = list(runtime.json_graph_paths or [])
        enabled = tracing_enabled()
        return {
            "git_sha": git_sha() if enabled else None,
            "backend": runtime.backend,
            "models": {
                "chat": model,
                "orchestrator": orchestrator_model,
                "judge": retrieval_model,
                "leeway": retrieval_model,
            },
            "settings": settings_snapshot() if enabled else {},
            "graphs": graph_fingerprints(paths) if enabled else [
                {"path": path, "sha256": None} for path in paths
            ],
        }

    def _trace_prechecks(self, question: str) -> None:
        """Record which deterministic routers match this question. Read-only."""
        state = self.workflow.snapshot()
        note_precheck("_direct_download_request", _direct_download_request(question))
        note_precheck("_paper_reference_followup", _paper_reference_followup(question, state))
        note_precheck("_extracted_terms_followup", _extracted_terms_followup(question, state))

    def _trace_request(
        self,
        question: str,
        messages: list[ChatMessageInput] | None,
        graph_source: str | None,
        json_graph_path: str | None,
        json_graph_paths: list[str] | None,
        source_rag: bool | None,
        use_live_tiled: bool | None,
        ui_settings: dict[str, Any] | None,
        batch_id: str | None = None,
    ) -> dict[str, Any]:
        """Request fields stored on the turn, with server defaults filled in."""
        paths = [path for path in (json_graph_paths or []) if str(path or "").strip()]
        if not paths and json_graph_path:
            paths = [json_graph_path]
        if not paths:
            paths = list(self.runtime.json_graph_paths or [])
        return {
            "message": question,
            "history": _history_payload(messages),
            "graph_source": graph_source or self.runtime.graph_source,
            "json_graph_paths": paths,
            "source_rag": self.runtime.source_rag if source_rag is None else bool(source_rag),
            "use_live_tiled": (
                self.runtime.use_live_tiled if use_live_tiled is None else bool(use_live_tiled)
            ),
            "ui_settings": ui_settings or {},
            "batch_id": batch_id,
        }

    def _open_chat_trace(
        self,
        question: str,
        *,
        messages: list[ChatMessageInput] | None,
        session_id: str | None,
        graph_source: str | None,
        json_graph_path: str | None,
        json_graph_paths: list[str] | None,
        source_rag: bool | None,
        use_live_tiled: bool | None,
        client_turn_id: str | None,
        parent_turn_id: str | None,
        ui_settings: dict[str, Any] | None,
        batch_id: str | None = None,
    ) -> None:
        """Bind a turn collector. Reuses one already opened for this request."""
        open_turn(
            client_turn_id=client_turn_id,
            session_id=session_id,
            parent_turn_id=parent_turn_id,
            request=self._trace_request(
                question,
                messages,
                graph_source,
                json_graph_path,
                json_graph_paths,
                source_rag,
                use_live_tiled,
                ui_settings,
                batch_id,
            ),
            env=self._trace_env(),
        )

    async def _finish_traced(self, response: ChatResponse) -> ChatResponse:
        """Stamp the turn id and copy the reply onto the collector."""
        if response.turn_id is None:
            response.turn_id = current_turn_id()
        attach_trace_response(response)
        return response

    async def ask(
        self,
        question: str,
        *,
        messages: list[ChatMessageInput] | None = None,
        session_id: str | None = None,
        graph_source: str | None = None,
        json_graph_path: str | None = None,
        json_graph_paths: list[str] | None = None,
        source_rag: bool | None = None,
        use_live_tiled: bool | None = None,
        auto_approve: bool = False,
        client_turn_id: str | None = None,
        ui_settings: dict[str, Any] | None = None,
        batch_id: str | None = None,
        ) -> ChatResponse:
        """Run a chat turn without streaming progress events.

        Opens and finishes the trace turn around ``_ask_body``. With ``auto_approve`` every
        pending offer is accepted in a loop (downloads take candidate 0) until the response has
        no pending state.
        """
        self._open_chat_trace(
            question,
            messages=messages,
            session_id=session_id,
            graph_source=graph_source,
            json_graph_path=json_graph_path,
            json_graph_paths=json_graph_paths,
            source_rag=source_rag,
            use_live_tiled=use_live_tiled,
            client_turn_id=client_turn_id,
            parent_turn_id=None,
            ui_settings=ui_settings,
            batch_id=batch_id,
        )
        try:
            response = await self._ask_body(
                question,
                messages=messages,
                session_id=session_id,
                graph_source=graph_source,
                json_graph_path=json_graph_path,
                json_graph_paths=json_graph_paths,
                source_rag=source_rag,
                use_live_tiled=use_live_tiled,
                auto_approve=auto_approve,
            )
            return await self._finish_traced(response)
        except Exception as exc:
            note_error("AgentPipelineService.ask", exc)
            raise
        finally:
            finish_turn()

    async def _ask_body(
        self,
        question: str,
        *,
        messages: list[ChatMessageInput] | None = None,
        session_id: str | None = None,
        graph_source: str | None = None,
        json_graph_path: str | None = None,
        json_graph_paths: list[str] | None = None,
        source_rag: bool | None = None,
        use_live_tiled: bool | None = None,
        auto_approve: bool = False,
        ) -> ChatResponse:
        """Run a chat turn without streaming progress events."""
        original_question = question.strip()
        async with self.lock:
            self._activate_session(session_id)
            await self._use_runtime(_SETTINGS_KEY.get())
            self._trace_prechecks(original_question)
            if self.pending:
                pending_response = await self._handle_pending_message(original_question, emit=None)
                if pending_response is not None:
                    return pending_response
                original_question = self._take_pending_rewrite() or original_question
            self.workflow.update(orchestration_steps=0)
            extraction_response = await self._maybe_report_active_extraction(original_question, emit=None)
            if extraction_response is not None:
                await self._finalize_memory(original_question, extraction_response, effective_question=original_question)
                return extraction_response
            paper_response = await self._maybe_query_active_paper(original_question, emit=None)
            if paper_response is not None:
                await self._finalize_memory(original_question, paper_response, effective_question=original_question)
                return paper_response
            self.workflow.update(
                current_query=original_question,
                current_topic=original_question,
                phase="idle",
                last_route=None,
                approved_action=None,
                post_extraction_sufficient=None,
                orchestration_steps=0,
            )
            prepared = await self._prepare_orchestrated_question(original_question, messages, emit=None)
            if prepared.get("status") == "direct_response":
                response = self._direct_response(
                    answer=str(prepared.get("answer") or ""),
                    reason=str(prepared.get("reason") or ""),
                )
                await self._finalize_memory(original_question, response, effective_question=original_question)
                return response
            if prepared.get("status") == "query_extracted_paper":
                maybe = await self._maybe_query_active_paper(
                    original_question, emit=None, force=True, decide=False
                )
                if maybe is not None:
                    await self._finalize_memory(original_question, maybe, effective_question=original_question)
                    return maybe
            if prepared.get("status") == "report_extraction":
                maybe = await self._maybe_report_active_extraction(
                    original_question, emit=None, force=True, decide=False
                )
                if maybe is not None:
                    await self._finalize_memory(original_question, maybe, effective_question=original_question)
                    return maybe
            effective_question = str(prepared.get("question") or original_question)
            history = _history_payload(messages)
            if prepared.get("status") == "direct_download_search":
                response = await self._start_direct_download_search(original_question, emit=None)
                effective_question = str(
                    (self.pending or {}).get("effective_question") or effective_question
                )
            else:
                response = await self._ask_locked(
                    effective_question,
                    emit=None,
                    graph_source=graph_source,
                    json_graph_path=json_graph_path,
                    json_graph_paths=json_graph_paths,
                    history=history,
                    source_rag=source_rag,
                    use_live_tiled=use_live_tiled,
                )
            note_request(effective_question=effective_question)
            self._trace_prechecks(effective_question)
            self._remember_pending_meta(original_question, effective_question, graph_source, json_graph_path)
            auto_finalized = False
            while auto_approve and response.pending:
                kind = str(response.pending.get("kind") or "")
                candidate_index = 0 if kind == "download" else None
                response = await self._act_locked(
                    "yes", kind, emit=None, candidate_index=candidate_index
                )
                auto_finalized = kind == "extraction"
                self._remember_pending_meta(original_question, effective_question, graph_source, json_graph_path)
            if response.pending is None and not auto_finalized:
                await self._finalize_memory(original_question, response, effective_question=effective_question)
            return response

    async def ask_with_progress(
        self,
        question: str,
        emit: ProgressEmitter,
        *,
        messages: list[ChatMessageInput] | None = None,
        session_id: str | None = None,
        graph_source: str | None = None,
        json_graph_path: str | None = None,
        json_graph_paths: list[str] | None = None,
        source_rag: bool | None = None,
        use_live_tiled: bool | None = None,
        auto_approve: bool = False,
        client_turn_id: str | None = None,
        ui_settings: dict[str, Any] | None = None,
        batch_id: str | None = None,
        ) -> ChatResponse:
        """Run a chat turn, emitting progress events along the way.

        Opens and finishes the trace turn around ``_ask_with_progress_body``; ``auto_approve``
        behaves as in :meth:`ask`.
        """
        self._open_chat_trace(
            question,
            messages=messages,
            session_id=session_id,
            graph_source=graph_source,
            json_graph_path=json_graph_path,
            json_graph_paths=json_graph_paths,
            source_rag=source_rag,
            use_live_tiled=use_live_tiled,
            client_turn_id=client_turn_id,
            parent_turn_id=None,
            ui_settings=ui_settings,
            batch_id=batch_id,
        )
        try:
            response = await self._ask_with_progress_body(
                question,
                emit,
                messages=messages,
                session_id=session_id,
                graph_source=graph_source,
                json_graph_path=json_graph_path,
                json_graph_paths=json_graph_paths,
                source_rag=source_rag,
                use_live_tiled=use_live_tiled,
                auto_approve=auto_approve,
            )
            return await self._finish_traced(response)
        except Exception as exc:
            note_error("AgentPipelineService.ask_with_progress", exc)
            raise
        finally:
            finish_turn()

    async def _ask_with_progress_body(
        self,
        question: str,
        emit: ProgressEmitter,
        *,
        messages: list[ChatMessageInput] | None = None,
        session_id: str | None = None,
        graph_source: str | None = None,
        json_graph_path: str | None = None,
        json_graph_paths: list[str] | None = None,
        source_rag: bool | None = None,
        use_live_tiled: bool | None = None,
        auto_approve: bool = False,
        ) -> ChatResponse:
        """Run a chat turn, emitting progress events along the way."""
        original_question = question.strip()
        async with self.lock:
            self._activate_session(session_id)
            await self._use_runtime(_SETTINGS_KEY.get())
            self._trace_prechecks(original_question)
            if self.pending:
                pending_response = await self._handle_pending_message(original_question, emit=emit)
                if pending_response is not None:
                    return pending_response
                original_question = self._take_pending_rewrite() or original_question
            self.workflow.update(orchestration_steps=0)
            extraction_response = await self._maybe_report_active_extraction(original_question, emit=emit)
            if extraction_response is not None:
                await self._finalize_memory(original_question, extraction_response, effective_question=original_question)
                return extraction_response
            paper_response = await self._maybe_query_active_paper(original_question, emit=emit)
            if paper_response is not None:
                await self._finalize_memory(original_question, paper_response, effective_question=original_question)
                return paper_response
            self.workflow.update(
                current_query=original_question,
                current_topic=original_question,
                phase="idle",
                last_route=None,
                approved_action=None,
                post_extraction_sufficient=None,
                orchestration_steps=0,
            )
            prepared = await self._prepare_orchestrated_question(original_question, messages, emit=emit)
            if prepared.get("status") == "direct_response":
                response = self._direct_response(
                    answer=str(prepared.get("answer") or ""),
                    reason=str(prepared.get("reason") or ""),
                )
                await self._finalize_memory(original_question, response, effective_question=original_question)
                return response
            if prepared.get("status") == "query_extracted_paper":
                maybe = await self._maybe_query_active_paper(
                    original_question, emit=emit, force=True, decide=False
                )
                if maybe is not None:
                    await self._finalize_memory(original_question, maybe, effective_question=original_question)
                    return maybe
            if prepared.get("status") == "report_extraction":
                maybe = await self._maybe_report_active_extraction(
                    original_question, emit=emit, force=True, decide=False
                )
                if maybe is not None:
                    await self._finalize_memory(original_question, maybe, effective_question=original_question)
                    return maybe
            effective_question = str(prepared.get("question") or original_question)
            history = _history_payload(messages)
            if prepared.get("status") == "direct_download_search":
                response = await self._start_direct_download_search(original_question, emit=emit)
                effective_question = str(
                    (self.pending or {}).get("effective_question") or effective_question
                )
            else:
                response = await self._ask_locked(
                    effective_question,
                    emit=emit,
                    graph_source=graph_source,
                    json_graph_path=json_graph_path,
                    json_graph_paths=json_graph_paths,
                    history=history,
                    source_rag=source_rag,
                    use_live_tiled=use_live_tiled,
                )
            note_request(effective_question=effective_question)
            self._trace_prechecks(effective_question)
            self._remember_pending_meta(original_question, effective_question, graph_source, json_graph_path)
            auto_finalized = False
            while auto_approve and response.pending:
                kind = str(response.pending.get("kind") or "")
                candidate_index = 0 if kind == "download" else None
                response = await self._act_locked(
                    "yes", kind, emit=emit, candidate_index=candidate_index
                )
                auto_finalized = kind == "extraction"
                self._remember_pending_meta(original_question, effective_question, graph_source, json_graph_path)
            if response.pending is None and not auto_finalized:
                await self._finalize_memory(original_question, response, effective_question=effective_question)
            return response

    async def _emit(
        self,
        emit: ProgressEmitter | None,
        event: str,
        message: str,
        **data: object,
    ) -> None:
        """Send a named progress event if an emitter is provided."""
        payload = dict(data)
        turn_id = current_turn_id()
        if turn_id:
            payload.setdefault("turn_id", turn_id)
        note_progress(event, message, payload)
        if emit is None:
            return
        await emit(event, message, payload)

    def _set_pending(self, pending: dict[str, Any] | None, *, phase: str | None = None) -> None:
        """Store pending approval state and optionally update the workflow phase."""
        self.pending = pending
        values: dict[str, Any] = {"pending": pending}
        if phase is not None:
            values["phase"] = phase
        self.workflow.update(**values)

    # ------------------------------------------------------------------
    # Download-decline guard (Bug 2 fix)
    # ------------------------------------------------------------------
    def _record_download_decline(self, question: str) -> None:
        """Persist the declined question so the same download prompt is not re-shown.

        Keeps the newest ``MAX_DECLINED_DOWNLOAD_TOPICS`` distinct (case-insensitive) topics.
        """
        q = question.strip()
        if not q:
            return
        declined: list[str] = list(self.workflow.data.get("declined_download_topics") or [])
        q_lower = q.lower()
        if q_lower not in [d.lower() for d in declined]:
            declined.append(q)
        # Keep the newest MAX_DECLINED_DOWNLOAD_TOPICS declines; oldest are evicted first.
        self.workflow.update(declined_download_topics=declined[-MAX_DECLINED_DOWNLOAD_TOPICS:])

    @staticmethod
    def _same_topic(question: str, other: str) -> bool:
        """Whether two questions are about the same thing: at least half of the shorter one's topic words are in the other.

        Only topic words count (:func:`~app.modules.f2w_agent.topic_match.question_topic_words`: no stopwords, so "tell me about" is
        not a topic), and a question with no topic word is about nothing in particular.
        """
        a, b = question_topic_words(question), question_topic_words(other)
        if not a or not b:
            return False
        return len(a & b) / min(len(a), len(b)) >= DECLINED_TOPIC_OVERLAP_MIN

    def _was_download_recently_declined(self, question: str) -> bool:
        """Return True when the user already said 'no' to a download for the same topic as ``question``.

        The memory is scoped to the declined offer's own topic (:meth:`_same_topic`): a different question never matches.
        """
        declined: list[str] = list(self.workflow.data.get("declined_download_topics") or [])
        return any(self._same_topic(question, topic) for topic in declined)

    def _forget_unrelated_declines(self, question: str) -> None:
        """A new question ends the declines that are not about its topic (a question with no topic word changes nothing)."""
        declined: list[str] = list(self.workflow.data.get("declined_download_topics") or [])
        if not declined or not question_topic_words(question):
            return
        kept = [topic for topic in declined if self._same_topic(question, topic)]
        if len(kept) != len(declined):
            self.workflow.update(declined_download_topics=kept)

    def _normalize_pending_state(self) -> dict[str, Any] | None:
        """Migrate legacy/in-memory pending payloads into durable token state."""
        if not isinstance(self.pending, dict):
            return None
        pending = dict(self.pending)
        pending.setdefault("approval_token", uuid.uuid4().hex)
        kind = pending.get("kind")
        values: dict[str, Any] = {
            "pending": pending,
            "phase": f"awaiting_{kind}_approval",
        }
        if kind == "download":
            values["candidates"] = [
                candidate
                for candidate in (pending.get("candidate_list") or [])
                if isinstance(candidate, dict)
            ]
        elif kind == "extraction":
            downloaded = pending.get("downloaded") or []
            candidate = pending.get("selected_candidate") or {}
            active = dict(self.workflow.data.get("active_paper") or {})
            if downloaded and not active:
                path = Path(str(downloaded[0]))
                active = {
                    "paper_id": str(candidate.get("id") or candidate.get("doi") or path.name),
                    "filename": path.name,
                    "path": str(path),
                    "title": str(candidate.get("title") or path.name),
                    "topic": pending.get("effective_question") or pending.get("original_question") or "",
                    "status": "downloaded",
                }
            values["active_paper"] = active
        self.pending = pending
        self.workflow.update(**values)
        return pending

    async def _orchestrator_decision(
        self,
        user_turn: str,
        emit: ProgressEmitter | None,
        *,
        route_hint: str | None = None,
    ) -> dict[str, Any]:
        """Ask the workflow orchestrator which agent action to take next."""
        state = self.workflow.snapshot()
        decision = await self.orchestrator.decide(
            user_turn,
            state,
            route_hint,
            [
                "WorkflowOrchestratorAgent",
                "RetrievalAgent",
                "PaperEvidenceAgent",
                "DownloadAgent",
                "EvidenceDebateAgent",
                "ExtractorAgent",
            ],
        )
        steps = int(state.get("orchestration_steps") or 0) + 1
        phase = str(self.workflow.data.get("phase") or "idle")
        self._last_orchestration = {
            "action": decision["action"],
            "agent": decision["agent"],
            "reason": decision["reason"],
            "state": phase,
        }
        if decision.get("classification"):
            self._last_orchestration["classification"] = decision["classification"]
        self.workflow.update(
            last_route=decision,
            orchestration_steps=steps,
        )
        note_decision(decision)
        await self._emit(
            emit,
            "orchestrator_decision",
            f"Orchestrator selected {decision['action']} via {decision['agent']}",
            action=decision["action"],
            agent=decision["agent"],
            reason=decision["reason"],
            state=phase,
            classification=decision.get("classification"),
        )
        return decision

    async def _maybe_query_active_paper(
        self,
        question: str,
        emit: ProgressEmitter | None,
        force: bool = False,
        decide: bool = True,
    ) -> ChatResponse | None:
        """Answer a follow-up against the currently extracted paper, if routed."""
        state = self.workflow.snapshot()
        if not force and not _paper_reference_followup(question, state):
            return None
        decision = (
            await self._orchestrator_decision(
                question, emit, route_hint="query_extracted_paper"
            )
            if decide
            else dict(self.workflow.data.get("last_route") or {})
        )
        if decision.get("action") != "query_extracted_paper":
            return None
        paper = state.get("active_paper") or {}
        result = note_paper_evidence(paper.get("path"), await self.paper_evidence.query(
            question,
            str(paper.get("path") or ""),
            str(self.coord.extraction_manifest),
        ))
        phase = "paper_answered" if result.get("sufficient") else "paper_insufficient"
        self.workflow.update(phase=phase, last_route=decision)
        if self._last_orchestration:
            self._last_orchestration["state"] = phase
        return self._response(
            "paper_answered" if result.get("sufficient") else "paper_insufficient",
            str(result.get("answer") or "The eligible PDF pages were insufficient."),
            bool(result.get("sufficient")),
            {},
            [{"paper_evidence": result}],
            self.graph_path(),
            publications_override=[],
        )

    async def _maybe_report_active_extraction(
        self,
        question: str,
        emit: ProgressEmitter | None,
        force: bool = False,
        decide: bool = True,
    ) -> ChatResponse | None:
        """Report extracted terms for the active paper, if routed."""
        state = self.workflow.snapshot()
        if not force and not _extracted_terms_followup(question, state):
            return None
        decision = (
            await self._orchestrator_decision(question, emit, route_hint="report_extraction")
            if decide
            else dict(self.workflow.data.get("last_route") or {})
        )
        if decision.get("action") != "report_extraction":
            return None
        paper = state.get("active_paper") or {}
        result = self._summarize_extracted_terms(
            str(self.coord.session_terms),
            str(self.coord.extraction_manifest),
            str(paper.get("filename") or ""),
        )
        phase = "paper_answered" if result.get("sufficient") else "paper_insufficient"
        self.workflow.update(phase=phase, last_route=decision)
        if self._last_orchestration:
            self._last_orchestration["state"] = phase
        return self._response(
            "extraction_reported" if result.get("sufficient") else "paper_insufficient",
            str(result.get("answer") or "No page-grounded extracted terms were found."),
            bool(result.get("sufficient")),
            {},
            [{"extraction_report": result}],
            self.graph_path(),
            publications_override=[],
        )

    def _summarize_extracted_terms(self, *args: Any, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401  # Any: forwarded keyword arguments, passed through unchanged
        """``summarize_extracted_terms``, through the T19B Tool adapter in langgraph mode.

        Default mode, or a replaced module-level ``summarize_extracted_terms``: that name, as before.
        """
        path = getattr(self, "_summary_path", None)
        if path is not None and summarize_extracted_terms is _LEGACY_SUMMARIZE_EXTRACTED_TERMS:
            return cast(dict[str, Any], path.summarize_extracted_terms(*args, **kwargs))
        return summarize_extracted_terms(*args, **kwargs)

    async def _handle_pending_message(
        self,
        message: str,
        emit: ProgressEmitter | None,
    ) -> ChatResponse | None:
        """Interpret a user message against a pending download or extraction."""
        if not self.pending:
            return None
        if self.pending.get("kind") == "download":
            return await self._handle_pending_download_message(message, emit=emit)
        normalized = _normalize_chat_text(message)
        if re.search(r"\b(yes|approve|extract|run extraction|go ahead|continue)\b", normalized):
            return await self._act_locked("yes", "extraction", emit)
        if re.search(r"\b(no|decline|skip|cancel|do not|don't)\b", normalized):
            return await self._act_locked("no", "extraction", emit)
        await self._orchestrator_decision(message, emit)
        verdict = self.pending.get("verdict") or {}
        return self._response(
            "awaiting_extraction_decision",
            "The downloaded paper is waiting for explicit extraction approval. Say ‘run extraction’ or ‘skip’.",
            False,
            verdict,
            [],
            self.graph_path(),
            pending=self._pending_payload(),
            publications_override=[],
        )

    def _direct_response(self, *, answer: str, reason: str = "") -> ChatResponse:
        """Build a ChatResponse for a non-agent conversational reply."""
        self.workflow.update(phase="direct_responded")
        if self._last_orchestration:
            self._last_orchestration["state"] = "direct_responded"
        graph_path = self.graph_path()
        return ChatResponse(
            status="direct_response",
            answer=answer,
            sufficient=False,
            node_ids=[],
            publications=[],
            confidence=1.0,
            rounds=[
                {
                    "routing": {
                        "requires_agents": False,
                        "reason": reason,
                    }
                }
            ],
            graph=graph_payload_from_file(graph_path),
            graph_source_requested=self.runtime.graph_source,
            graph_source_used=self.runtime.graph_source,
            workdir=str(Path(self.cfg.workdir)),
            orchestration=self._last_orchestration,
            turn_id=current_turn_id(),
        )

    def _record_memory(
        self,
        original_question: str,
        response: ChatResponse,
        *,
        effective_question: str,
    ) -> None:
        """Record the chat turn in session memory."""
        self.memory.record_turn(
            user_message=original_question,
            effective_question=effective_question,
            answer=response.answer,
            status=response.status,
            sufficient=response.sufficient,
            node_ids=response.node_ids,
            publications=response.publications,
            rounds=[dict(item) for item in response.rounds],
        )

    async def _finalize_memory(
        self,
        original_question: str,
        response: ChatResponse,
        *,
        effective_question: str,
    ) -> None:
        """Record the turn and compress session memory if needed."""
        self._record_memory(original_question, response, effective_question=effective_question)
        await self._maybe_compress_memory()

    async def _maybe_compress_memory(self) -> None:
        """Compress session memory in a thread if it has grown too large."""
        if not self.memory.needs_compression():
            return
        loop = asyncio.get_event_loop()
        try:
            await loop.run_in_executor(
                None,
                bind_context(lambda: self.memory.compress(
                    lambda prompt: self._labeled_completion(
                        prompt, timeout=LLM_HELPER_TIMEOUT_SECONDS, label="session-memory-compress"
                    )
                )),
            )
        except Exception as exc:
            note_error("AgentPipelineService._maybe_compress_memory", exc)
            # Compression is best-effort; never let it break the chat turn.
            pass

    def _remember_pending_meta(
        self,
        original_question: str,
        effective_question: str,
        graph_source: str | None,
        json_graph_path: str | None,
    ) -> None:
        """Copy question and graph context onto the current pending dict."""
        if not self.pending:
            return
        self.pending.setdefault("original_question", original_question)
        self.pending.setdefault("effective_question", effective_question)
        self.pending.setdefault("graph_source", graph_source)
        self.pending.setdefault("json_graph_path", json_graph_path)
        self._set_pending(self.pending)

    async def reset_session_context(self, session_id: str | None = None) -> SessionResetResponse:
        """Clear memory, workflow, and pending state for a session."""
        async with self.lock:
            self._activate_session(session_id)
            self.memory.clear()
            self.workflow.clear()
            self.pending = None
            self._last_orchestration = None
            return SessionResetResponse(
                status="reset",
                session_memory=str(self.memory.path),
                session_memory_has_context=self.memory.has_context(),
                workflow_state=str(self.workflow.path),
                workflow_phase=str(self.workflow.data.get("phase") or "idle"),
            )

    async def delete_session_context(self, session_id: str) -> dict[str, str]:
        """Delete a named chat session's on-disk context.

        Returns:
            ``{"status": "deleted", "session_id": key}``; the legacy context is activated first
            when the deleted session was the active one.

        Raises:
            ValueError: an invalid session id, or the legacy session.
        """
        key = self._session_key(session_id)
        if key == LEGACY_SESSION_KEY:
            raise ValueError("Legacy session cannot be deleted")
        async with self.lock:
            if key == self._active_session_key:
                self._activate_session(None)
            self._session_contexts.pop(key, None)
            context_dir = self.coord.workdir / CHAT_SESSIONS_DIRNAME / key
            if context_dir.exists():
                shutil.rmtree(context_dir)
            return {"status": "deleted", "session_id": key}

    async def _prepare_chat_question(
        self,
        question: str,
        messages: list[ChatMessageInput] | None,
    ) -> dict[str, str]:
        """Rewrite follow-ups and decide whether agents are required."""
        history = _history_payload(messages)
        pending = _pending_scientific_question(history)
        effective = question
        if _needs_history_rewrite(question, history) or (
            self.memory.has_context() and _looks_contextual_followup(question)
        ) or (_looks_meta_grounding_instruction(question) and pending):
            rewritten = await self._rewrite_standalone_question(question, history)
            effective = rewritten or _compose_history_aware_question(question, history) or question
        route = await self._judge_agent_requirement(effective, history)
        if not route.get("requires_agents", True):
            if pending and (
                _looks_meta_grounding_instruction(question)
                or _looks_contextual_followup(question)
            ):
                return {"status": "kg_question", "question": effective}
            answer = await self._generate_direct_response(question, history)
            return {
                "status": "direct_response",
                "question": question,
                "answer": answer,
                "reason": str(route.get("reason") or "LLM router determined agents are not needed."),
            }
        return {"status": "kg_question", "question": effective}

    async def _prepare_orchestrated_question(
        self,
        question: str,
        messages: list[ChatMessageInput] | None,
        emit: ProgressEmitter | None,
    ) -> dict[str, str]:
        """Let the orchestrator classify a fresh turn, then resolve references.

        ``_judge_agent_requirement`` is no longer part of production routing. A
        monkeypatched instance method is honored as a compatibility hint for
        older integrations while they migrate.

        Conversation history is applied *before* classification so follow-ups
        and meta-instructions ("be more general", "try again") are not treated
        as a new mundane chat.
        """
        history = _history_payload(messages)
        pending = _pending_scientific_question(history)
        effective = question
        if _needs_history_rewrite(question, history) or (
            self.memory.has_context() and _looks_contextual_followup(question)
        ) or (_looks_meta_grounding_instruction(question) and pending):
            rewritten = await self._rewrite_standalone_question(question, history)
            effective = rewritten or _compose_history_aware_question(question, history) or question

        if _looks_meta_grounding_instruction(question) and pending:
            return {"status": "kg_question", "question": effective}

        route_hint: str | None = None
        if "_judge_agent_requirement" in self.__dict__:
            legacy = await self._judge_agent_requirement(effective, history)
            route_hint = "retrieve_kg" if legacy.get("requires_agents", True) else "direct_response"
        decision = await self._orchestrator_decision(effective, emit, route_hint=route_hint)
        action_name = str(decision.get("action") or "stop_insufficient")
        if action_name == "direct_response":
            classification = str(
                decision.get("classification") or "mundane_conversation"
            )
            if classification == "irrelevant_non_scientific":
                return {"status": "kg_question", "question": effective}
            if pending and (
                _looks_meta_grounding_instruction(question)
                or _looks_contextual_followup(question)
            ):
                return {"status": "kg_question", "question": effective}
            answer = await self._generate_direct_response(question, history)
            return {
                "status": "direct_response",
                "question": question,
                "answer": answer,
                "reason": str(decision.get("reason") or "Direct response selected."),
                "classification": classification,
            }
        if action_name == "query_extracted_paper":
            return {"status": "query_extracted_paper", "question": question}
        if action_name == "report_extraction":
            return {"status": "report_extraction", "question": question}
        if action_name != "retrieve_kg":
            return {
                "status": "kg_question",
                "question": effective,
                "reason": str(decision.get("reason") or "Invalid initial transition."),
            }
        return {"status": "kg_question", "question": effective}

    async def _start_direct_download_search(
        self,
        message: str,
        emit: ProgressEmitter | None,
    ) -> ChatResponse:
        """Search for papers when the user asks to download one directly."""
        active_paper = self.workflow.data.get("active_paper") or {}
        fallback_topic = str(active_paper.get("topic") or "") if isinstance(active_paper, dict) else ""
        query = _direct_download_query(message, fallback_topic)
        if not query:
            self.workflow.update(phase="idle")
            return self._response(
                "download_query_needed",
                "Tell me the paper title, arXiv ID, DOI, or topic you want me to search for.",
                False,
                {},
                [],
                self.graph_path(),
                publications_override=[],
            )

        search_action = getattr(self.download, "search_candidates", None)
        if not callable(search_action):
            self.workflow.update(phase="stop_insufficient")
            return self._response(
                "agent_unavailable",
                "DownloadAgent does not provide paper search; stopped safely.",
                False,
                {},
                [],
                self.graph_path(),
                publications_override=[],
            )

        await self._emit(
            emit,
            "candidate_search_started",
            "Literature scout searching arXiv and OpenAlex",
            round=1,
            preflight=1,
            query=query,
            missing_topics=[],
        )
        try:
            search = await search_action(
                query,
                missing_topics=[],
                candidate_pool=self.cfg.candidate_pool,
            )
        except Exception as exc:
            self.workflow.update(phase="stop_insufficient")
            return self._response(
                "candidate_search_error",
                f"Paper search failed safely: {exc}",
                False,
                {},
                [],
                self.graph_path(),
                publications_override=[],
            )

        raw_candidates = [
            candidate for candidate in (search.get("candidates") or [])
            if isinstance(candidate, dict)
        ]
        # DownloadAgent already ranks by relevance. Stable partition keeps that
        # ordering inside each repository group while preferring arXiv copies.
        candidates = (
            [candidate for candidate in raw_candidates if _is_arxiv_candidate(candidate)]
            + [candidate for candidate in raw_candidates if not _is_arxiv_candidate(candidate)]
        )[:MAX_CANDIDATE_PREVIEW]
        titles = [
            str(candidate.get("title") or candidate.get("doi") or candidate.get("id") or "Untitled")
            for candidate in candidates
        ]
        await self._emit(
            emit,
            "candidate_search_result",
            f"Literature scout found {len(candidates)} candidate(s)",
            round=1,
            preflight=1,
            count=len(candidates),
            candidate_titles=titles,
            scores=[float(c.get("score") or c.get("_score") or 0.0) for c in candidates],
        )
        if not candidates:
            self.workflow.update(phase="idle", candidates=[], unavailable_candidate_indices=[])
            return self._response(
                "no_download_candidates",
                f"I could not find a reliable open-access paper matching **{query}**.",
                False,
                {},
                [{"candidate_search": search}],
                self.graph_path(),
                publications_override=[],
            )

        pending = {
            "kind": "download",
            "approval_token": uuid.uuid4().hex,
            "verdict": {},
            "missing_topics": [],
            "candidates": candidates,
            "candidate_list": candidates,
            "selected_candidate": candidates[0],
            "alternatives": candidates[1:],
            "reason": "Direct paper download request",
            "round_no": 1,
            "original_question": message,
            "effective_question": query,
            "direct_download": True,
        }
        self.workflow.update(
            phase="candidate_selected",
            current_query=query,
            current_topic=query,
            candidates=candidates,
            unavailable_candidate_indices=[],
        )
        self._set_pending(pending, phase="awaiting_download_approval")
        await self._orchestrator_decision(query, emit)
        await self._emit(
            emit,
            "awaiting_download_decision",
            "Waiting for you to name a candidate paper in chat",
            round=1,
            candidate_titles=titles,
        )
        return self._response(
            "awaiting_download_decision",
            DIRECT_DOWNLOAD_PAPERS_INTRO,
            False,
            {},
            [{"candidate_search": search}],
            self.graph_path(),
            pending=self._pending_payload(),
            publications_override=[],
        )

    async def _judge_agent_requirement(
        self,
        question: str,
        history: list[dict[str, str]],
    ) -> dict[str, Any]:
        """Ask the LLM whether this turn needs the agent workflow."""
        prompt = (
            "You route messages for a FAIR2WISE materials-science assistant.\n"
            "Decide whether the user message needs the retrieval/download/extraction "
            "agent workflow over a materials knowledge graph and scientific papers.\n\n"
            "Return ONLY JSON with this schema:\n"
            '{"requires_agents": true|false, "reason": string}\n\n'
            "Set requires_agents=false only for greetings, tests, thanks, meta-chat, or UI/help "
            "questions that can be answered without KG/paper evidence.\n"
            "Set requires_agents=true for every topical question — materials-science or off-topic — "
            "plus citations, papers, evidence, code snippets from the KG, or follow-ups that need "
            "prior KG-grounded context. Never refuse a question as out of scope.\n\n"
            f"{self.memory.memory_section()}\n"
            f"HISTORY:\n{json.dumps(history[-MAX_HISTORY_MESSAGES:], ensure_ascii=False)}\n\n"
            f"USER_MESSAGE:\n{question}"
        )

        def run() -> dict[str, Any]:
            """Call the router prompt and parse requires_agents JSON."""
            raw = self._labeled_completion(prompt, timeout=LLM_HELPER_TIMEOUT_SECONDS, label="legacy-route")
            obj = _parse_json_object(raw)
            if "requires_agents" not in obj:
                return {"requires_agents": True, "reason": "Router returned no usable JSON."}
            return {
                "requires_agents": _coerce_bool(obj.get("requires_agents")),
                "reason": str(obj.get("reason") or ""),
            }

        try:
            loop = asyncio.get_event_loop()
            return await loop.run_in_executor(None, bind_context(run))
        except Exception as exc:
            note_error("AgentPipelineService._judge_agent_requirement", exc)
            return {"requires_agents": True, "reason": f"Router failed: {exc}"}

    async def _generate_direct_response(
        self,
        question: str,
        history: list[dict[str, str]],
        classification: str | None = None,
    ) -> str:
        """Generate a brief conversational reply without retrieval."""
        classification = classification or str(
            (self._last_orchestration or {}).get("classification")
            or "mundane_conversation"
        )
        if classification == "irrelevant_non_scientific":
            classification = "mundane_conversation"
        behavior = (
            "The message is mundane conversation, UI/help/meta-chat, a greeting, thanks, "
            "or a test. Respond conversationally and briefly."
        )
        prompt = (
            "You are FAIR2WISE, a concise materials-science assistant. Retrieval agents were "
            "not needed for this message. "
            f"{behavior} Do not claim to have searched the KG or papers. Never refuse a "
            "topical question as out of scope; those must go through KG search and paper ingest.\n\n"
            f"{self.memory.memory_section()}\n"
            f"HISTORY:\n{json.dumps(history[-MAX_HISTORY_MESSAGES:], ensure_ascii=False)}\n\n"
            f"USER_MESSAGE:\n{question}"
        )

        def run() -> str:
            """Run the direct-response chat completion."""
            return str(
                self._labeled_completion(prompt, timeout=LLM_HELPER_TIMEOUT_SECONDS, label="direct-response") or ""
            ).strip()

        try:
            loop = asyncio.get_event_loop()
            answer = await loop.run_in_executor(None, bind_context(run))
        except Exception as exc:
            note_error("AgentPipelineService._generate_direct_response", exc)
            answer = ""
        return answer or (
            "I'm here. Ask a question when you want me to search the knowledge graph and papers."
        )

    async def _generate_domain_knowledge_fallback(
        self,
        question: str,
        missing_topics: list[str],
    ) -> str:
        """Generate an uncited domain-knowledge answer after KG evidence fails."""
        prompt = (
            "You are FAIR2WISE's last-resort scientific domain-knowledge responder. "
            "The knowledge graph was searched, a relevant paper was downloaded with user "
            "approval, that paper was extracted into the graph, and the updated graph still "
            "did not contain sufficient evidence for the original question. Answer the "
            "original question concisely from general model knowledge only. Do not claim the "
            "answer came from the KG or paper. Do not include KG/PDF citations, publication "
            "metadata, or invented references. Do not write a disclaimer; the application "
            "adds one programmatically.\n\n"
            f"ORIGINAL_QUESTION:\n{question}\n\n"
            f"MISSING_EVIDENCE_TOPICS:\n{json.dumps(missing_topics, ensure_ascii=False)}"
        )

        def run() -> str:
            """Run the domain-knowledge fallback chat completion."""
            return str(
                self._labeled_completion(
                    prompt, timeout=LLM_HELPER_TIMEOUT_SECONDS, label="domain-knowledge-fallback"
                ) or ""
            ).strip()

        try:
            loop = asyncio.get_event_loop()
            answer = await loop.run_in_executor(None, bind_context(run))
        except Exception as exc:
            logger.warning("Domain-knowledge fallback failed: %s", exc)
            note_error("AgentPipelineService._generate_domain_knowledge_fallback", exc)
            answer = ""
        return answer or (
            "A domain-knowledge answer could not be generated. The evidence remains "
            "insufficient to answer the question."
        )

    def _labeled_completion(self, prompt: str, *, timeout: int, label: str) -> str:
        """Call ``_chat_completion`` under a trace label. Overrides still see the original method."""
        with _chat_label(label):
            return self._chat_completion(prompt, timeout=timeout)

    def _chat_completion(self, prompt: str, *, timeout: int) -> str:
        """Call the configured chat backend with temperature 0."""
        from ..term_extractor.clients import make_chat_client

        cli = make_chat_client(
            backend=self.runtime.backend,
            model=self._active_model(),
            cborg_base=os.environ.get("CBORG_BASE_URL"),
            cborg_api_key=os.environ.get("CBORG_API_KEY"),
        )
        return str(cli.chat(
            prompt,
            temperature=0.0,
            timeout=timeout,
            trace_label=_CHAT_LABEL.get(),
        ) or "")

    async def _rewrite_standalone_question(
        self,
        question: str,
        history: list[dict[str, str]],
    ) -> str:
        """Rewrite the current turn into a standalone question using history."""
        prompt = (
            "Rewrite the current user turn into a standalone materials-science question "
            "using the conversation history. Do not answer. Preserve technical terms. "
            "If the current turn is a meta-instruction (more general, try again, less "
            "strict, looser grounding), rewrite it as a re-ask of the previous scientific, "
            "code, or analysis question with looser grounding. Never drop a pending code "
            "or analysis request. Never treat those meta-instructions as a new greeting "
            "or empty topic. Return only the rewritten question.\n\n"
            f"{self.memory.memory_section()}\n"
            f"HISTORY:\n{json.dumps(history[-MAX_HISTORY_MESSAGES:], ensure_ascii=False)}\n\n"
            f"CURRENT_USER_TURN:\n{question}"
        )

        def run() -> str:
            """Run the standalone-question rewrite completion."""
            return str(
                self._labeled_completion(
                    prompt, timeout=LLM_HELPER_TIMEOUT_SECONDS, label="rewrite-question"
                ) or ""
            ).strip()

        try:
            loop = asyncio.get_event_loop()
            rewritten = await loop.run_in_executor(None, bind_context(run))
        except Exception as exc:
            note_error("AgentPipelineService._rewrite_standalone_question", exc)
            return _compose_history_aware_question(question, history) or question
        rewritten = re.sub(r"^['\"]|['\"]$", "", rewritten.strip())
        composed = _compose_history_aware_question(question, history)
        if not rewritten:
            return composed or question
        if _looks_meta_grounding_instruction(question) and _looks_meta_grounding_instruction(rewritten):
            return composed or rewritten
        return rewritten

    async def _generate_general_answer(self, question: str, history: list[dict[str, str]] | None) -> str:
        """Answer a question the knowledge graph cannot, from the model's general knowledge (one bounded call).

        Never raises: without a reachable model the text says so (with the reason) instead of failing the turn.
        """
        from .retrieval_agent import describe_llm_failure

        prompt = (
            "You are FAIR2WISE, a concise assistant for materials science and ALS beamline users. The knowledge "
            "graph has no information on the question below, and the user was told so. Answer it helpfully and "
            "briefly from general knowledge. Do not cite the knowledge graph, papers or DOIs, and do not invent "
            "measurement values.\n\n"
            f"HISTORY:\n{json.dumps((history or [])[-MAX_HISTORY_MESSAGES:], ensure_ascii=False)}\n\n"
            f"QUESTION:\n{question}"
        )

        def run() -> str:
            """Run the general-knowledge completion."""
            return str(
                self._labeled_completion(prompt, timeout=LLM_HELPER_TIMEOUT_SECONDS, label="general-answer") or ""
            ).strip()

        try:
            loop = asyncio.get_event_loop()
            body = await loop.run_in_executor(None, bind_context(run))
        except Exception as exc:
            note_error("AgentPipelineService._generate_general_answer", exc)
            return KG_NO_MODEL_NOTE.format(reason=describe_llm_failure(exc))
        return body or KG_NO_MODEL_NOTE.format(reason="the model returned no text")

    async def _generate_json_graph_leeway_answer(
        self,
        question: str,
        verdict: dict[str, Any],
        history: list[dict[str, str]] | None = None,
    ) -> str:
        """Elaborate when JSON-KG nodes exist but numeric slots / code objects do not."""
        missing = [
            str(topic).strip()
            for topic in (verdict.get("missing_topics") or [])
            if str(topic).strip()
        ]
        selected = [
            str(node).strip()
            for node in (verdict.get("selected") or [])
            if str(node).strip()
        ]
        layout = _is_ops_layout_question(question)
        if layout:
            preamble = (
                "If directed beam-path topology is thin, say so first, then answer from "
                "11.0.1.2 ops nodes (motors, detectors, AXIS-SXR-40, BeamlineStage) as an "
                "ordered list. Do not use CyRSoXS, NRSS, YBCO, or cuprate papers.\n"
            )
            prompt = (
                "You are FAIR2WISE answering a hardware-layout / beam-path question for ALS "
                "Beamline 11.0.1.2. Use only ops KG nodes. Return an ordered path along "
                "directed edges (beam_path_next, upstream_of, feeds, connected_to). Cite the "
                "Gabe blueprint and GitHub sources. Never elaborate with science-KG techniques.\n\n"
                f"QUESTION:\n{question}\n\n"
                f"HISTORY:\n{json.dumps((history or [])[-MAX_HISTORY_MESSAGES:], ensure_ascii=False)}\n\n"
                f"RETRIEVED_NODE_IDS:\n{json.dumps(selected, ensure_ascii=False)}\n\n"
                f"MISSING_TOPICS:\n{json.dumps(missing, ensure_ascii=False)}\n\n"
                "Write the ordered hardware path now."
            )
        else:
            preamble = (
                "The knowledge graph does not currently contain a beamline-ops graph, "
                "executable analysis-code objects, or filled numeric energy slots for this "
                "kind of question"
                + (f". Missing from retrieved nodes: {', '.join(missing)}" if missing else ".")
                + "\n\nThe following is elaborated from retrieved nodes, publication titles, "
                "related concepts in the graph, the conversation so far, "
                "and high-level domain knowledge; it goes beyond what the graph records.\n"
            )
            prompt = (
                "You are FAIR2WISE answering a conceptual / how-to / specialty / sample-class "
                "/ analysis-workflow / example-code question against a vocabulary/relation "
                "JSON knowledge graph. The graph may lack numeric slots and code objects. "
                "Do not invent eV, q, temperature, or other measurement numbers. "
                "Do not invent papers, authors, or DOIs. "
                "Begin sentences of high-level domain knowledge with a plain phrase such as 'In general,' "
                "(never write 'KG measurement fact' or quote these rules). "
                "If the question is hardware layout / beam path / connected in order, do not "
                "use NRSS/CyRSoXS/science elaboration; answer from ops nodes as an ordered path.\n\n"
                f"QUESTION:\n{question}\n\n"
                f"HISTORY:\n{json.dumps((history or [])[-MAX_HISTORY_MESSAGES:], ensure_ascii=False)}\n\n"
                f"RETRIEVED_NODE_IDS:\n{json.dumps(selected, ensure_ascii=False)}\n\n"
                f"MISSING_TOPICS:\n{json.dumps(missing, ensure_ascii=False)}\n\n"
                "Write the elaboration now."
            )

        def run() -> str:
            """Run the JSON-graph leeway-answer completion."""
            return str(
                self._labeled_completion(
                    prompt, timeout=LLM_HELPER_TIMEOUT_SECONDS, label="json-graph-leeway"
                ) or ""
            ).strip()

        try:
            loop = asyncio.get_event_loop()
            body = await loop.run_in_executor(None, bind_context(run))
        except Exception as exc:
            logger.warning("JSON-graph leeway answer failed: %s", exc)
            note_error("AgentPipelineService._generate_json_graph_leeway_answer", exc)
            body = ""
        return preamble + (body or "Related retrieved nodes and technique vocabulary are on-topic, but the graph does not encode a full how-to or measurement record.")

    async def _ask_locked(
        self,
        question: str,
        emit: ProgressEmitter | None,
        *,
        graph_source: str | None,
        json_graph_path: str | None,
        json_graph_paths: list[str] | None = None,
        history: list[dict[str, str]] | None = None,
        source_rag: bool | None = None,
        use_live_tiled: bool | None = None,
    ) -> ChatResponse:
        """Run one chat turn's retrieval rounds (:meth:`_ask_locked_body`); the multi-corpus set lives for this turn only."""
        self._union_set = None
        try:
            return await self._ask_locked_body(
                question, emit, graph_source=graph_source, json_graph_path=json_graph_path,
                json_graph_paths=json_graph_paths, history=history, source_rag=source_rag,
                use_live_tiled=use_live_tiled,
            )
        finally:
            self._union_set = None

    async def _ask_locked_body(
        self,
        question: str,
        emit: ProgressEmitter | None,
        *,
        graph_source: str | None,
        json_graph_path: str | None,
        json_graph_paths: list[str] | None = None,
        history: list[dict[str, str]] | None = None,
        source_rag: bool | None = None,
        use_live_tiled: bool | None = None,
    ) -> ChatResponse:
        """Run the retrieval rounds of a chat turn up to the download offer.

        Each round queries the KG and either answers, refuses (JSON mode), stops, or runs the
        candidate search and evidence debate and returns ``awaiting_download_decision`` with a
        pending download. The download and extraction themselves run later in
        :meth:`_act_locked` (``_resume_download`` / ``_resume_extraction``).

        Raises:
            ValueError: JSON graph mode with no selected graph file.
        """
        rounds: list[dict[str, Any]] = []
        last_verdict: dict[str, Any] = {}
        effective_graph_source = (graph_source or self.runtime.graph_source).lower()

        if effective_graph_source == "json":
            if json_graph_paths:
                selected_paths = unique_graph_paths([*json_graph_paths, json_graph_path or ""])
            elif json_graph_path:
                selected_paths = unique_graph_paths([json_graph_path])
            else:
                selected_paths = self._runtime_json_paths()
            if not selected_paths:
                raise ValueError("JSON graph mode requires a graph file")
            resolved_files: list[str] = []
            for path in selected_paths:
                resolved = self._try_resolve_runtime_json_graph_path(path)
                if resolved is None:
                    logger.warning("Skipping missing/empty selected JSON graph %s", path)
                    continue
                resolved_files.append(str(resolved))
            active_graph_path = Path(resolved_files[0]) if resolved_files else self.graph_path()
            active_graph_source = "json"
        else:
            self._refresh_session_graph()
            active_graph_path = self._session_graph_path()
            active_graph_source = "splash"
            resolved_files = [str(active_graph_path)]
            union = await self._load_union()
            if union is not None and not union.corpora:
                self.workflow.update(phase="retrieval_error")
                return self._response(
                    "retrieval_error",
                    f"No knowledge graphs loaded; none of the live corpora can be searched by the chat. {union.notice()}",
                    False, {}, [], active_graph_path,
                )
            if union is not None:
                # Owner decision 2026-11-10: with two or more corpora live the chat searches all of them.
                self._union_set = union
                active_graph_path = union.primary
                resolved_files = union.files

        try:
            await self._reload_retrieval(
                str(active_graph_path),
                graph_source=active_graph_source,
                graph_files=resolved_files,
                agent=self.turn_retrieval,
            )
        except Exception as exc:
            self.workflow.update(phase="retrieval_error")
            return self._response(
                "retrieval_error",
                f"Retrieval agent could not load the active graph: {exc}",
                False,
                {},
                [],
                active_graph_path,
            )

        if self._union_set is not None:
            union_set = self._union_set
            names = ", ".join(f"{e.corpus} ({e.nodes} things)" for e in union_set.corpora)
            await self._emit(
                emit,
                "corpora_selected",
                f"Searching {len(union_set.corpora)} corpora: {names}",
                corpora=union_set.describe(),
                skipped=[item.as_dict() for item in union_set.skipped],
            )

        # The selected KG's own words: the bar a suggested paper has to meet (candidate_relevance.py), and what the model
        # is shown when it proposes alternative terms for a question the KG could not answer.
        kg_words = self._kg_vocabulary(active_graph_source, list(resolved_files))
        retried_with: list[str] | None = None

        self._forget_unrelated_declines(question)   # a new question ends a decline that is not about its topic
        for round_no in range(1, self.cfg.max_rounds + 1):
            await self._emit(
                emit,
                "retrieval_started",
                "Retrieval agent searching the KG",
                round=round_no,
            )
            try:
                verdict = await self._query_retrieval(
                    question, history=history, source_rag=source_rag, use_live_tiled=use_live_tiled
                )
            except Exception as exc:
                self.workflow.update(phase="retrieval_error")
                return self._response(
                    "retrieval_error",
                    f"Retrieval failed safely: {exc}",
                    False,
                    {},
                    rounds,
                    active_graph_path,
                )
            # No evidence on the first try against a selected KG with a vocabulary: the model proposes other names the
            # subject may appear under (a scientific name for a common one, a synonym, an abbreviation), and the KG is
            # asked once more before any paper is offered. One model call per turn, only when needed; no word list.
            if retried_with is None and round_no == 1 and isinstance(verdict, dict) and not verdict.get("sufficient") \
                    and not str(verdict.get("status", "")).endswith("_error") and has_vocabulary(kg_words):
                retried_with = await self._propose_alternatives(question, kg_words)
                if retried_with:
                    await self._emit(emit, "retrieval_retry", "Asking the KG again with alternative terms: " + ", ".join(retried_with),
                                     round=round_no, alternatives=retried_with)
                    try:
                        second = await self._query_retrieval(f"{question} ({', '.join(retried_with)})", history=history,
                                                             source_rag=source_rag, use_live_tiled=use_live_tiled)
                    except Exception as exc:
                        self.workflow.update(phase="retrieval_error")
                        return self._response("retrieval_error", f"Retrieval failed safely: {exc}", False, {}, rounds, active_graph_path)
                    if isinstance(second, dict):
                        second["alternatives_tried"] = list(retried_with)
                        if second.get("sufficient") or not str(second.get("status", "")).endswith("_error"):
                            verdict = second
            last_verdict = verdict
            if self._union_set is not None:     # additive: the corpora this verdict was drawn from (rounds[].retrieval)
                verdict["corpora"] = self._union_set.describe()
                if self._union_set.skipped:
                    verdict["corpora_skipped"] = [item.as_dict() for item in self._union_set.skipped]
            round_info: dict[str, Any] = {
                "round": round_no,
                "retrieval": verdict,
            }
            rounds.append(round_info)

            selected_count = len(verdict.get("selected") or [])
            await self._emit(
                emit,
                "retrieval_result",
                (
                    f"Retrieved {selected_count} KG node(s); "
                    + ("evidence sufficient" if verdict.get("sufficient") else "evidence insufficient")
                ),
                round=round_no,
                selected_count=selected_count,
                direct_evidence_count=int(verdict.get("direct_evidence_count") or 0),
                sufficient=bool(verdict.get("sufficient")),
                missing_topics=verdict.get("missing_topics") or [],
            )

            selected_ids = [str(n) for n in (verdict.get("selected") or [])]
            if selected_ids:
                subset_payload = self._query_graph_payload(verdict, active_graph_path)
                subset = self._query_graph_event(subset_payload)
                selected_ids = [node.id for node in subset_payload.nodes] or selected_ids
                await self._emit(
                    emit,
                    "graph_update",
                    f"Mapping {len(subset['nodes'])} node(s) onto the graph",
                    round=round_no,
                    node_ids=selected_ids,
                    graph=subset,
                )

            if str(verdict.get("status", "")).endswith("_error"):
                self.workflow.update(phase="retrieval_error")
                if self._last_orchestration:
                    self._last_orchestration["state"] = "retrieval_error"
                return self._response(
                    "retrieval_error",
                    f"Retrieval failed: {verdict.get('error') or verdict.get('status')}",
                    False,
                    verdict,
                    rounds,
                    active_graph_path,
                )

            if verdict.get("off_domain") and not _direct_download_request(question):
                # No retrieved node mentions any topic word of the question (owner decision 2026-11-10): the chat
                # still answers like a normal model chat, after one honest sentence; never a refusal or an error.
                self.workflow.update(phase="answered")
                body = await self._generate_general_answer(question, history)
                return self._response(
                    "answered",
                    f"{KG_NO_INFORMATION_SENTENCE}\n\n{body}",
                    False,  # sufficient=false (confidence 0.05) stays the machine-readable "not from the KG" signal
                    verdict,
                    rounds,
                    active_graph_path,
                    publications_override=[],
                )

            json_needs_ingest = (
                active_graph_source == "json"
                and _json_graph_should_search_candidates(question, verdict)
            )
            if verdict.get("sufficient") and not json_needs_ingest:
                self.workflow.update(
                    phase="answered",
                    post_extraction_sufficient=True
                    if self.workflow.data.get("phase") == "paper_extracted"
                    else self.workflow.data.get("post_extraction_sufficient"),
                )
                if self._last_orchestration:
                    self._last_orchestration["state"] = "answered"
                return self._response(
                    "answered",
                    str(verdict.get("answer") or ""),
                    True,
                    verdict,
                    rounds,
                    active_graph_path,
                )

            if active_graph_source == "json" and not json_needs_ingest:
                if _json_graph_should_use_canned_refusal(question, verdict):
                    self.workflow.update(phase="stop_insufficient")
                    await self._orchestrator_decision(question, emit)
                    return self._response(
                        "insufficient_json_graph",
                        _json_graph_insufficient_answer(verdict),
                        False,
                        verdict,
                        rounds,
                        active_graph_path,
                    )
                leeway = str(verdict.get("answer") or "").strip()
                if not leeway:
                    leeway = await self._generate_json_graph_leeway_answer(
                        question, verdict, history
                    )
                self.workflow.update(
                    phase="answered",
                    post_extraction_sufficient=self.workflow.data.get("post_extraction_sufficient"),
                )
                if self._last_orchestration:
                    self._last_orchestration["state"] = "answered"
                return self._response(
                    "answered",
                    leeway,
                    True,
                    {**verdict, "sufficient": True, "answer": leeway, "leeway": True},
                    rounds,
                    active_graph_path,
                )

            missing = (
                _json_graph_search_missing_topics(question, verdict)
                if active_graph_source == "json"
                else (verdict.get("missing_topics") or [question])
            )
            self.workflow.update(
                phase="retrieval_insufficient",
                current_query=question,
                round_no=round_no,
            )

            # Bug 2 fix: if the user already declined a paper download for this topic
            # (within the last 5 declines), stop immediately instead of re-prompting.
            declined_just_now = self._declined_rewrite is not None and question == self._declined_rewrite
            self._declined_rewrite = None
            if declined_just_now or (
                active_graph_source == "json"
                and not _direct_download_request(question)
                and self._was_download_recently_declined(question)
            ):
                self.workflow.update(phase="stop_insufficient")
                return self._response(
                    "stop_insufficient",
                    "The knowledge graph doesn't have enough evidence to fully answer this "
                    "question, and you've already indicated you don't want to download a "
                    "paper on this topic. Ask a different question or reset the session to "
                    "try again.",
                    False,
                    verdict,
                    rounds,
                    active_graph_path,
                )

            candidates: list[dict[str, Any]] = []
            debate_summary: dict[str, Any] = {}
            # For generic "download another paper" requests, resolve to the actual
            # topic (stored on the active paper) so the candidate search returns
            # papers relevant to what the user originally asked about, not the raw
            # "download another …" phrase.
            if _direct_download_request(question):
                _active_paper_data = self.workflow.data.get("active_paper") or {}
                _topic = (
                    str(_active_paper_data.get("topic") or "").strip()
                    if isinstance(_active_paper_data, dict)
                    else ""
                )
                if _topic:
                    _resolved = _direct_download_query(question, _topic)
                    search_query = _resolved if (_resolved and _resolved == _topic) else question
                else:
                    search_query = question
            else:
                search_query = question
            for preflight_no in range(1, 3):
                search_decision = await self._orchestrator_decision(question, emit)
                if search_decision.get("action") != "search_candidates":
                    return self._response(
                        "stop_insufficient",
                        str(search_decision.get("reason") or "Candidate search was not allowed."),
                        False,
                        verdict,
                        rounds,
                        active_graph_path,
                    )
                source_order = self._source_order_for_kg(active_graph_source, list(resolved_files))
                self.download.source_order = tuple(source_order)   # the agent asks the KG's own registries first
                if tuple(source_order) != DEFAULT_SOURCE_ORDER:   # the frozen event stays as it was for the default order
                    await self._emit(emit, "candidate_sources", "Asking " + " then ".join(_SOURCE_NAMES.get(s, s) for s in source_order)
                                     + " (the registries this KG's papers came from)", round=round_no, sources=list(source_order))
                await self._emit(
                    emit,
                    "candidate_search_started",
                    "Literature scout searching OpenAlex abstracts",
                    round=round_no,
                    preflight=preflight_no,
                    query=search_query,
                    missing_topics=missing,
                )
                search_action = getattr(self.download, "search_candidates", None)
                if not callable(search_action):
                    self.workflow.update(phase="stop_insufficient")
                    return self._response(
                        "agent_unavailable",
                        "DownloadAgent does not provide candidate metadata search; stopped safely.",
                        False,
                        verdict,
                        rounds,
                        active_graph_path,
                    )
                try:
                    search = await search_action(
                        search_query,
                        missing_topics=missing,
                        candidate_pool=self.cfg.candidate_pool,
                    )
                except Exception as exc:
                    self.workflow.update(phase="stop_insufficient")
                    return self._response(
                        "candidate_search_error",
                        f"Candidate metadata search failed safely: {exc}",
                        False,
                        verdict,
                        rounds,
                        active_graph_path,
                    )
                candidates = search.get("candidates") or []
                found_count = len(candidates)
                # A person who asked for papers on a topic gets them; the bar is for the chat's own fallback offer.
                candidates, off_topic = (
                    (candidates, []) if _direct_download_request(question) else filter_relevant(candidates, kg_words)
                )
                search_note = _search_note(found_count, len(off_topic), candidates, source_order)
                self.workflow.update(
                    phase="candidates_found" if candidates else "stop_insufficient",
                    candidates=candidates,
                    unavailable_candidate_indices=[],
                )
                round_info["candidate_search"] = search
                candidate_titles = [
                    str(c.get("title") or c.get("doi") or c.get("id") or "Untitled")
                    for c in candidates[:MAX_CANDIDATE_PREVIEW]
                ]
                if not candidates:
                    await self._orchestrator_decision(question, emit)
                    return self._response(
                        "stop_insufficient",
                        (
                            f"The knowledge graph has no direct evidence for this question, and none of the {found_count} "
                            "papers the search returned is about this knowledge graph's subject, so I am not suggesting any. "
                            f"{search_note}"
                            if found_count
                            else "No usable open-access paper candidates were found."
                        ),
                        False,
                        verdict,
                        rounds,
                        active_graph_path,
                    )

                debate_decision = await self._orchestrator_decision(question, emit)
                if debate_decision.get("action") != "consult_debate":
                    return self._response(
                        "stop_insufficient",
                        str(debate_decision.get("reason") or "Candidate ranking was not allowed."),
                        False,
                        verdict,
                        rounds,
                        active_graph_path,
                    )
                await self._emit(
                    emit,
                    "candidate_search_result",
                    f"Literature scout found {len(candidates)} candidate(s)",
                    round=round_no,
                    preflight=preflight_no,
                    count=len(candidates),
                    candidate_titles=candidate_titles,
                    scores=[float(c.get("score") or c.get("_score") or 0.0)
                            for c in candidates[:MAX_CANDIDATE_PREVIEW]],
                )

                await self._emit(
                    emit,
                    "debate_started",
                    "Evidence debate judging candidate value",
                    round=round_no,
                    preflight=preflight_no,
                )
                debate_action = getattr(self.debate, "decide", None)
                if not callable(debate_action):
                    self.workflow.update(phase="stop_insufficient")
                    return self._response(
                        "agent_unavailable",
                        "EvidenceDebateAgent is unavailable; candidate selection stopped safely.",
                        False,
                        verdict,
                        rounds,
                        active_graph_path,
                    )
                try:
                    debate_summary = await debate_action(question, verdict, candidates, round_no)
                except Exception as exc:
                    self.workflow.update(phase="stop_insufficient")
                    return self._response(
                        "debate_error",
                        f"Candidate ranking failed safely: {exc}",
                        False,
                        verdict,
                        rounds,
                        active_graph_path,
                    )
                round_info["debate"] = debate_summary
                await self._emit(
                    emit,
                    "debate_result",
                    str(debate_summary.get("reason") or "Evidence debate finished"),
                    round=round_no,
                    preflight=preflight_no,
                    **debate_summary,
                )

                action_name = str(debate_summary.get("selected_action") or "")
                if action_name == "refine_search" and debate_summary.get("refined_query") and preflight_no == 1:
                    await self._emit(
                        emit,
                        "action_selected",
                        "Evidence debate requested a narrower abstract search",
                        round=round_no,
                        selected_action=action_name,
                        reason=debate_summary.get("reason"),
                        candidate_titles=debate_summary.get("candidate_titles") or [],
                    )
                    search_query = str(debate_summary["refined_query"])
                    self.workflow.update(phase="retrieval_insufficient")
                    continue
                break

            action_name = str(debate_summary.get("selected_action") or "")
            await self._emit(
                emit,
                "action_selected",
                f"Evidence debate selected {action_name or 'stop_insufficient'}",
                round=round_no,
                selected_action=action_name or "stop_insufficient",
                reason=debate_summary.get("reason"),
                candidate_titles=debate_summary.get("candidate_titles") or [],
            )

            if (
                action_name == "answer_from_kg"
                and verdict.get("sufficient")
                and not json_needs_ingest
            ):
                return self._response(
                    "answered",
                    str(verdict.get("answer") or ""),
                    True,
                    verdict,
                    rounds,
                    active_graph_path,
                )

            has_recommendation = action_name == "download_selected"
            best, alternatives = (
                self._pick_candidate(candidates, debate_summary)
                if has_recommendation
                else (None, candidates[:4])
            )
            if has_recommendation and best is None:
                has_recommendation = False
                alternatives = candidates[:4]

            # Interactive gating: pause and ask the user before downloading.
            paper_candidates = [c for c in [best, *alternatives] if isinstance(c, dict)]
            approval_token = uuid.uuid4().hex
            pending = {
                "kind": "download",
                "approval_token": approval_token,
                "verdict": verdict,
                "missing_topics": list(missing),
                "candidates": candidates,
                "candidate_list": paper_candidates,
                "selected_candidate": best,
                "alternatives": alternatives,
                "recommended_candidate_index": 0 if has_recommendation else None,
                "reason": debate_summary.get("reason") or "",
                "round_no": round_no,
                "active_graph_source": active_graph_source,
            }
            self.workflow.update(
                phase="candidate_selected",
                candidates=paper_candidates,
            )
            self._set_pending(pending, phase="awaiting_download_approval")
            await self._orchestrator_decision(question, emit)
            pending_payload = self._pending_payload()
            await self._emit(
                emit,
                "awaiting_download_decision",
                "Waiting for you to name a candidate paper in chat",
                round=round_no,
                candidate_titles=[c.get("title") for c in paper_candidates if isinstance(c, dict)],
            )
            return self._response(
                "awaiting_download_decision",
                (
                    CANDIDATE_PAPERS_INTRO
                    if has_recommendation
                    else CANDIDATE_PAPERS_UNRANKED_INTRO
                ) + (f" {search_note}" if off_topic else ""),
                False,
                verdict,
                rounds,
                active_graph_path,
                pending=pending_payload,
                publications_override=[],
            )

        return self._response(
            "max_rounds",
            f"Reached max rounds ({self.cfg.max_rounds}) without sufficient evidence.",
            False,
            last_verdict,
            rounds,
            active_graph_path,
        )

    def _pick_candidate(
        self,
        candidates: list[dict[str, Any]],
        debate_summary: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """Best candidate (debate pick, else top-ranked) plus up to three alternatives."""
        if not candidates:
            return None, []
        selected = _select_candidates_by_indices(candidates, debate_summary.get("candidate_indices"))
        best = selected[0] if selected else candidates[0]
        alternatives = [c for c in candidates if c is not best][:3]
        return best, alternatives

    async def _extract_rebuild_reload(
        self,
        *,
        emit: ProgressEmitter | None,
        question: str,
        missing: list[str],
        round_no: int,
        round_info: dict[str, Any],
        verdict: dict[str, Any],
        rounds: list[dict[str, Any]],
        approved_pdfs: list[Path],
    ) -> ChatResponse | None:
        """Stage -> extract -> rebuild -> reload. Returns ChatResponse only on failure/no-op.

        Fills ``round_info`` (``pending_pdfs``, ``extraction``, ``kg``, ``splash``, ``reload``) and
        records the extraction on the coordinator as it goes; ``None`` means every step succeeded.
        """
        round_pdf_dir, pending_pdfs = self.coord._stage_unprocessed_pdfs(
            round_no,
            source_pdfs=approved_pdfs,
        )
        round_info["pending_pdfs"] = [p.name for p in pending_pdfs]
        if not pending_pdfs:
            return self._response(
                "no_unprocessed_pdfs",
                "Downloaded papers were already processed; no new evidence was available.",
                False,
                verdict,
                rounds,
                self.graph_path(),
            )

        targeted = self.runtime.extraction_mode == "targeted"
        await self._emit(
            emit,
            "extraction_started",
            "Extractor agent reading targeted pages from approved PDFs"
            if targeted
            else "Extractor agent reading approved PDFs",
            round=round_no,
            pdfs=[p.name for p in pending_pdfs],
            mode=self.runtime.extraction_mode,
            max_pages=self.runtime.targeted_max_pages if targeted else None,
        )
        try:
            if targeted:
                extraction_action = getattr(self.extractor, "extract_targeted", None)
                if not callable(extraction_action):
                    raise RuntimeError("ExtractorAgent does not provide targeted extraction")
                ext = await extraction_action(
                    str(round_pdf_dir),
                    str(self.coord.session_terms),
                    question,
                    list(missing),
                    self.runtime.targeted_max_pages,
                )
            else:
                extraction_action = getattr(self.extractor, "extract", None)
                if not callable(extraction_action):
                    raise RuntimeError("ExtractorAgent does not provide full extraction")
                ext = await extraction_action(str(round_pdf_dir), str(self.coord.session_terms))
        except Exception as exc:
            return self._response(
                "extraction_error",
                f"Extraction failed safely: {exc}",
                False,
                verdict,
                rounds,
                self.graph_path(),
            )
        round_info["extraction"] = ext
        if not isinstance(ext, dict) or ext.get("status") == "error":
            return self._response(
                "extraction_error",
                f"Extraction failed: {ext.get('message') or ext}",
                False,
                verdict,
                rounds,
                self.graph_path(),
            )
        await self._emit(
            emit,
            "extraction_result",
            (
                f"Extracted {ext.get('unique_terms', 0)} term(s) "
                f"from {ext.get('processed_files', 0)} PDF(s)"
            ),
            round=round_no,
            mode=self.runtime.extraction_mode,
            term_count=int(ext.get("unique_terms") or 0),
            processed_files=int(ext.get("processed_files") or 0),
            processed_pages_total=int(ext.get("processed_pages_total") or 0),
            processed_pages_with_terms=int(ext.get("processed_pages_with_terms") or 0),
        )
        if targeted:
            self.coord._record_partial_extraction(
                query=question,
                missing_topics=list(missing),
                pdfs=pending_pdfs,
                result=ext,
            )
        else:
            self.coord._record_full_extraction(pending_pdfs, ext)
            self.coord._mark_processed_pdfs(pending_pdfs)

        await self._emit(
            emit,
            "kg_rebuild_started",
            "KG builder updating session graph",
            round=round_no,
        )
        try:
            kg = kg_update.rebuild_kg(str(self.coord.session_terms), str(self.coord.session_kg))
        except Exception as exc:
            return self._response(
                "kg_rebuild_error",
                f"KG rebuild failed safely: {exc}",
                False,
                verdict,
                rounds,
                self.graph_path(),
            )
        round_info["kg"] = kg
        await self._emit(
            emit,
            "kg_rebuild_result",
            f"Rebuilt KG: {kg.get('nodes', 0)} node(s), {kg.get('edges', 0)} edge(s)",
            round=round_no,
            node_count=int(kg.get("nodes") or 0),
            edge_count=int(kg.get("edges") or 0),
        )

        if self.cfg.kg_mode == "splash":
            await self._emit(
                emit,
                "splash_reimport_started",
                "Splash importer refreshing graph store",
                round=round_no,
            )
            # T18E: the phase names are the frozen UI's; the work is now the post-extraction publication of the
            # rebuilt corpus to Tiled (freeze v<N+1>, plan, apply under the profile's approval policy). There is
            # no Splash wipe any more.
            try:
                splash = await asyncio.to_thread(
                    kg_update.publish_extraction,
                    str(self.coord.session_terms),
                    publisher=getattr(self.cfg, "extraction_publisher", None),
                    ctx=_ACTION_CTX.get(),
                )
            except Exception as exc:
                return self._response(
                    "splash_error",
                    f"Publication failed safely: {exc}",
                    False,
                    verdict,
                    rounds,
                    self.graph_path(),
                )
            round_info["splash"] = splash
            if splash.get("status") == "error":
                return self._response(
                    "splash_error",
                    f"Publication failed: {splash.get('message') or splash}",
                    False,
                    verdict,
                    rounds,
                    self.graph_path(),
                )
            await self._emit(
                emit,
                "splash_reimport_result",
                _PUBLICATION_PHASE_MESSAGES.get(str(splash.get("status")), str(splash.get("message") or "")),
                round=round_no,
                status=str(splash.get("status") or ""),
                **({"publish_state": str(splash["publish_state"])} if splash.get("publish_state") else {}),
            )

        await self._emit(
            emit,
            "reload_started",
            "Retrieval agent reloading updated KG",
            round=round_no,
        )
        try:
            reload_res = await self.retrieval.reload_kg(str(self.coord.session_kg))
        except Exception as exc:
            return self._response(
                "retrieval_error",
                f"Updated KG reload failed safely: {exc}",
                False,
                verdict,
                rounds,
                self.graph_path(),
            )
        round_info["reload"] = reload_res
        await self._emit(
            emit,
            "reload_result",
            f"Reloaded KG with {reload_res.get('nodes', 0)} node(s)",
            round=round_no,
            node_count=int(reload_res.get("nodes") or 0),
            status=str(reload_res.get("status") or ""),
        )
        return None

    # ------------------------------------------------------------------
    # Interactive resume (agentic gating)
    # ------------------------------------------------------------------
    def _pending_candidate_list(self) -> list[dict[str, Any]]:
        """Return pending download candidates, falling back to selected plus alternatives."""
        pending = self.pending or {}
        candidates = [c for c in (pending.get("candidate_list") or []) if isinstance(c, dict)]
        if candidates:
            return candidates
        best = pending.get("selected_candidate")
        alternatives = pending.get("alternatives") or []
        return [c for c in [best, *alternatives] if isinstance(c, dict)]

    def _pending_recommended_candidate_index(
        self,
        candidates: list[dict[str, Any]],
        failed: set[int],
    ) -> int | None:
        """Return the recommended candidate index that has not failed."""
        pending = self.pending or {}
        if "recommended_candidate_index" in pending:
            value: Any = pending.get("recommended_candidate_index")
            try:
                index = int(value)
            except (TypeError, ValueError):  # non-integer model output is ignored
                return None
            return index if 0 <= index < len(candidates) and index not in failed else None
        return next(
            (index for index in range(len(candidates)) if index not in failed),
            None,
        )

    def _heuristic_pending_download_intent(
        self,
        message: str,
        candidates: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Parse download, decline, or clarify intent from a pending-download message."""
        normalized = _normalize_chat_text(message)
        wants_download = bool(re.search(r"\b(download|fetch|get|take|choose|select|use|grab)\b", normalized))
        declines = bool(
            re.search(
                r"\b(don't|do not|no download|none|neither|decline|cancel|skip all|skip download)\b",
                normalized,
            )
        )
        if declines and not re.search(r"\bbut\b.*\bdownload\b", normalized):
            return {"action": "decline", "candidate_index": None}

        failed = {int(i) for i in ((self.pending or {}).get("failed_candidate_indices") or [])}
        recommended_index = self._pending_recommended_candidate_index(candidates, failed)
        if normalized in {"yes", "approve", "approved", "go ahead", "continue"}:
            if recommended_index is None:
                return {"action": "clarify", "candidate_index": None}
            return {"action": "download", "candidate_index": recommended_index}
        if wants_download and re.search(r"\b(another|next|different)\b", normalized):
            for index in range(len(candidates)):
                if index not in failed:
                    return {"action": "download", "candidate_index": index}

        number_match = re.search(r"\b(?:candidate|paper|option)\s*#?\s*([1-9]\d*)\b", normalized)
        if wants_download and number_match:
            index = int(number_match.group(1)) - 1
            if 0 <= index < len(candidates):
                return {"action": "download", "candidate_index": index}

        ordinals = [
            ("first", 0),
            ("second", 1),
            ("third", 2),
            ("fourth", 3),
        ]
        if recommended_index is not None:
            ordinals.append(("recommended", recommended_index))
        if wants_download:
            for word, index in ordinals:
                if re.search(rf"\b{word}\b", normalized) and index < len(candidates):
                    return {"action": "download", "candidate_index": index}

        if wants_download and "arxiv" in normalized:
            for index, candidate in enumerate(candidates):
                repository = str(candidate.get("repository") or "").lower()
                urls = " ".join(str(url) for url in (candidate.get("pdf_urls") or [])).lower()
                doi = str(candidate.get("doi") or "").lower()
                if "arxiv" in repository or "arxiv.org" in urls or "10.48550/arxiv" in doi:
                    return {"action": "download", "candidate_index": index}

        if wants_download:
            message_tokens = set(normalized.split()) - {
                "download", "fetch", "get", "take", "choose", "select", "use", "grab",
                "paper", "candidate", "option", "the", "a", "an", "please",
            }
            best_index: int | None = None
            best_score = 0.0
            for index, candidate in enumerate(candidates):
                title_tokens = set(_normalize_chat_text(str(candidate.get("title") or "")).split())
                if not title_tokens:
                    continue
                score = len(message_tokens & title_tokens) / max(1, len(message_tokens))
                if score > best_score:
                    best_index, best_score = index, score
            if best_index is not None and best_score >= CANDIDATE_TITLE_MATCH_MIN:
                return {"action": "download", "candidate_index": best_index}
            if len(candidates) == 1:
                return {"action": "download", "candidate_index": 0}
        return None

    async def _interpret_pending_download_message(self, message: str) -> dict[str, Any]:
        """Resolve pending-download intent via heuristics or an LLM."""
        candidates = self._pending_candidate_list()
        heuristic = self._heuristic_pending_download_intent(message, candidates)
        if heuristic is not None:
            return heuristic

        listing = [
            {
                "index": index,
                "title": candidate.get("title"),
                "doi": candidate.get("doi"),
                "repository": candidate.get("repository"),
                "unavailable": index in {
                    int(i) for i in ((self.pending or {}).get("failed_candidate_indices") or [])
                },
            }
            for index, candidate in enumerate(candidates)
        ]
        prompt = (
            "Interpret a user's reply to a candidate-paper list. Match meaning, title fragments, "
            "ordinals, DOI, and repository names. Return ONLY JSON:\n"
            '{"action":"download|decline|clarify|new_question","candidate_index":integer|null,"reason":string}\n\n'
            "Use download when the user asks to fetch one listed paper. Use decline when they refuse "
            "all downloads. Use clarify when download intent is clear but paper identity is ambiguous. "
            "Use new_question only when the message is unrelated to this candidate decision. Never "
            "select a candidate marked unavailable if another candidate matches.\n\n"
            f"{self.memory.memory_section()}\n"
            f"CANDIDATES:\n{json.dumps(listing, ensure_ascii=False)}\n\n"
            f"USER_MESSAGE:\n{message}"
        )

        def run() -> dict[str, Any]:
            """Parse JSON intent from the pending-download interpreter prompt."""
            return _parse_json_object(self._labeled_completion(
                prompt, timeout=LLM_HELPER_TIMEOUT_SECONDS, label="pending-download-intent"
            ))

        try:
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(None, bind_context(run))
        except Exception as exc:
            note_error("AgentPipelineService._interpret_pending_download", exc)
            return {"action": "clarify", "candidate_index": None}
        action = str(result.get("action") or "clarify").strip().lower()
        if action not in {"download", "decline", "clarify", "new_question"}:
            action = "clarify"
        index = result.get("candidate_index")
        try:
            index = int(index) if index is not None else None
        except (TypeError, ValueError):
            index = None
        if action == "download" and (index is None or not 0 <= index < len(candidates)):
            action = "clarify"
            index = None
        return {"action": action, "candidate_index": index}

    async def _propose_alternatives(self, question: str, kg_words: Counter[str]) -> list[str]:
        """Up to :data:`MAX_ALTERNATIVE_TERMS` other names the question's subject may appear under in the selected KG.

        One call to the chat model, made only when the KG could not answer. The model is shown the question and a sample of
        the KG's own vocabulary (its most frequent node words) and asked for scientific names, synonyms, abbreviations or
        broader terms; nothing is hard-coded. Names already in the question, over 60 characters or not strings are dropped.
        A failed or empty answer gives ``[]`` and the turn goes on as before.
        """
        sample = [word for word, _ in kg_words.most_common(60)]
        prompt = (
            "A knowledge graph built from scientific papers could not answer the question below. Propose up to "
            f"{MAX_ALTERNATIVE_TERMS} other names its subject might appear under in such a graph: the scientific name of a "
            "common name, a synonym, an abbreviation or its expansion, a broader or narrower term. Return ONLY a JSON list of "
            "strings, most likely first; return [] when there is none.\n\n"
            f"WORDS THE GRAPH USES (a sample):\n{json.dumps(sample, ensure_ascii=False)}\n\n"
            f"QUESTION:\n{question}"
        )

        def run() -> list[Any]:
            raw = str(self._labeled_completion(prompt, timeout=LLM_HELPER_TIMEOUT_SECONDS, label="kg-alternatives") or "")
            body = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())   # the whole answer must be the JSON list
            parsed = json.loads(body) if body.startswith("[") else []
            return parsed if isinstance(parsed, list) else []

        try:
            loop = asyncio.get_event_loop()
            proposed = await loop.run_in_executor(None, bind_context(run))
        except Exception as exc:  # noqa: BLE001 - a failed helper call never breaks the turn
            note_error("AgentPipelineService._propose_alternatives", exc)
            return []
        lowered = question.lower()
        out: list[str] = []
        for item in proposed:
            name = " ".join(str(item).split()) if isinstance(item, str) else ""
            if 1 < len(name) <= 60 and name.lower() not in lowered and name.lower() not in {o.lower() for o in out}:
                out.append(name)
            if len(out) >= MAX_ALTERNATIVE_TERMS:
                break
        return out

    def _source_order_for_kg(self, graph_source: str, files: list[str]) -> list[str]:
        """The registries to ask for papers, most used by the selected KG's own papers first; OpenAlex first when unknown.

        For a JSON KG that is a bundle, the bundle manifest names its papers and the library manifests say which registry
        each came from (``source``); the counts order the sources. A live corpus, a plain KG file or a library with no
        record gives the default order.
        """
        from ..library.publication_records import PublicationRecords
        from ..library.service import library_dir_from
        from .download_agent import DEFAULT_SOURCE_ORDER, normalize_source_order

        if graph_source != "json":
            return list(DEFAULT_SOURCE_ORDER)
        root = library_dir_from(os.environ)
        if root is None or not root.is_dir():
            return list(DEFAULT_SOURCE_ORDER)
        counts: Counter[str] = Counter()
        records = PublicationRecords(root)
        for name in files:
            manifest = Path(name).parent / "manifest.json"
            try:
                papers = json.loads(manifest.read_text(encoding="utf-8")).get("papers") or []
            except (OSError, ValueError, AttributeError):
                continue
            for paper in papers:
                if isinstance(paper, dict) and paper.get("name"):
                    source = records.source_for(str(paper["name"]), paper.get("sha256"))
                    if source:
                        counts[source] += 1
        if not counts:
            return list(DEFAULT_SOURCE_ORDER)
        return list(normalize_source_order([s for s, _ in counts.most_common()]))

    def _kg_vocabulary(self, graph_source: str, files: list[str]) -> Counter[str]:
        """The selected KG's words; only a JSON KG has a file to read them from (a live corpus gives none)."""
        return kg_vocabulary(files) if graph_source == "json" else Counter()

    def _take_pending_rewrite(self) -> str | None:
        """The question a reply to a pending offer left for the normal turn (once), or ``None``."""
        rewrite, self._pending_rewrite = self._pending_rewrite, None
        return rewrite

    async def _handle_pending_download_message(
        self,
        message: str,
        emit: ProgressEmitter | None,
    ) -> ChatResponse | None:
        """Act on a reply to a pending download offer; a message that is about something else is a new question.

        The offer consumes a message only when the message is about the offer (naming a paper, "yes", a refusal).
        A refusal that also asks something does both: the offer ends, the topic is remembered as declined and the
        rest is answered from the KG as a normal turn. A message about something else ends the offer and is
        answered as a normal turn. In both cases ``None`` is returned and :meth:`_take_pending_rewrite` holds the
        question to answer.
        """
        pending = self.pending or {}
        declines, rest = split_decline(message)
        if declines:
            topic = str(pending.get("effective_question") or pending.get("original_question") or "")
            self._record_download_decline(topic)
            self._set_pending(None, phase="stopped_by_user")
            self.workflow.update(approved_action=None)
            # A bare refusal re-asks the original question from the KG (the declined topic is remembered, so no
            # new offer follows); a refusal with a question answers that question.
            self._pending_rewrite = rest if len(rest.split()) >= 2 else str(pending.get("original_question") or topic) or None
            self._declined_rewrite = self._pending_rewrite
            return None
        candidates = self._pending_candidate_list()
        if self._heuristic_pending_download_intent(message, candidates) is None and not is_about_download(message, candidates):
            self._set_pending(None, phase="superseded_by_new_question")
            self._pending_rewrite = message
            return None
        intent = await self._interpret_pending_download_message(message)
        action_name = intent.get("action")
        if action_name == "decline":
            return await self._act_locked("no", "download", emit)
        if action_name == "download":
            return await self._act_locked(
                "yes",
                "download",
                emit,
                candidate_index=int(intent["candidate_index"]),
            )
        if action_name == "new_question":
            self._set_pending(None, phase="superseded_by_new_question")
            self._pending_rewrite = message
            return None

        verdict = (self.pending or {}).get("verdict") or {}
        return self._response(
            "awaiting_download_decision",
            "Tell me which candidate to download by title, number, DOI, or repository; "
            "or say that you do not want any paper downloaded.",
            False,
            verdict,
            [],
            self.graph_path(),
            pending=self._pending_payload(),
            publications_override=[],
        )

    def _no_pending_response(self) -> ChatResponse:
        """Build a ChatResponse when there is no pending action."""
        return self._response(
            "no_pending_action",
            "There is no pending decision to act on. Ask a new question.",
            False,
            {},
            [],
            self.graph_path(),
        )

    async def act(
        self,
        decision: str,
        kind: str | None = None,
        *,
        candidate_index: int | None = None,
        session_id: str | None = None,
        client_turn_id: str | None = None,
        parent_turn_id: str | None = None,
        ui_settings: dict[str, Any] | None = None,
    ) -> ChatResponse:
        """Apply a yes/no pending decision without streaming progress."""
        self._open_chat_trace(
            decision,
            messages=None,
            session_id=session_id,
            graph_source=None,
            json_graph_path=None,
            json_graph_paths=None,
            source_rag=None,
            use_live_tiled=None,
            client_turn_id=client_turn_id,
            parent_turn_id=parent_turn_id,
            ui_settings=ui_settings,
        )
        note_request(message=decision, effective_question=decision)
        try:
            response = await self._act_body(
                decision,
                kind,
                candidate_index=candidate_index,
                session_id=session_id,
            )
            return await self._finish_traced(response)
        except Exception as exc:
            note_error("AgentPipelineService.act", exc)
            raise
        finally:
            finish_turn()

    async def _act_body(
        self,
        decision: str,
        kind: str | None = None,
        *,
        candidate_index: int | None = None,
        session_id: str | None = None,
    ) -> ChatResponse:
        """Apply a yes/no pending decision without streaming progress."""
        async with self.lock:
            self._activate_session(session_id)
            await self._use_runtime(_SETTINGS_KEY.get())
            return await self._act_locked(decision, kind, emit=None, candidate_index=candidate_index)

    async def act_with_progress(
        self,
        decision: str,
        emit: ProgressEmitter,
        kind: str | None = None,
        *,
        candidate_index: int | None = None,
        session_id: str | None = None,
        client_turn_id: str | None = None,
        parent_turn_id: str | None = None,
        ui_settings: dict[str, Any] | None = None,
    ) -> ChatResponse:
        """Apply a yes/no pending decision, emitting progress events."""
        self._open_chat_trace(
            decision,
            messages=None,
            session_id=session_id,
            graph_source=None,
            json_graph_path=None,
            json_graph_paths=None,
            source_rag=None,
            use_live_tiled=None,
            client_turn_id=client_turn_id,
            parent_turn_id=parent_turn_id,
            ui_settings=ui_settings,
        )
        note_request(message=decision, effective_question=decision)
        try:
            response = await self._act_with_progress_body(
                decision,
                emit,
                kind,
                candidate_index=candidate_index,
                session_id=session_id,
            )
            return await self._finish_traced(response)
        except Exception as exc:
            note_error("AgentPipelineService.act_with_progress", exc)
            raise
        finally:
            finish_turn()

    async def _act_with_progress_body(
        self,
        decision: str,
        emit: ProgressEmitter,
        kind: str | None = None,
        *,
        candidate_index: int | None = None,
        session_id: str | None = None,
    ) -> ChatResponse:
        """Apply a yes/no pending decision, emitting progress events."""
        async with self.lock:
            self._activate_session(session_id)
            await self._use_runtime(_SETTINGS_KEY.get())
            return await self._act_locked(decision, kind, emit=emit, candidate_index=candidate_index)

    async def _act_locked(
        self,
        decision: str,
        kind: str | None,
        emit: ProgressEmitter | None,
        *,
        candidate_index: int | None = None,
    ) -> ChatResponse:
        """Execute an approved or declined download or extraction while holding the lock.

        Raises:
            ValueError: ``kind`` does not match the pending kind; a download approval without a
                valid, available ``candidate_index``; or the orchestrator did not confirm the
                approved action (the routes answer 400).
        """
        pending = self._normalize_pending_state()
        if not pending:
            return self._no_pending_response()
        pending_kind = pending.get("kind")
        if kind is not None and kind != pending_kind:
            raise ValueError(f"Pending action is {pending_kind}, not {kind}")
        verdict = pending.get("verdict") or {}
        original_question = pending.get("original_question") or ""
        effective_question = pending.get("effective_question") or original_question

        if decision == "no":
            self._set_pending(None, phase="stopped_by_user")
            self.workflow.update(approved_action=None)
            if pending_kind == "download":
                # Bug 2 fix: record the declined topic so follow-up questions on the
                # same subject don't immediately re-prompt for a paper download.
                self._record_download_decline(effective_question or original_question)
                message = (
                    "Okay - I will not download a paper. The current knowledge graph does not "
                    "have enough direct evidence to answer this question."
                )
                publications_override: list[dict[str, Any]] | None = None
            else:
                message = (
                    "Okay - I downloaded the paper but will not run extraction. Ask again if "
                    "you would like me to extract from it."
                )
                publications_override = []
            response = self._response(
                "stopped_by_user",
                message,
                False,
                verdict,
                [],
                self.graph_path(),
                publications_override=publications_override,
            )
            await self._finalize_memory(original_question, response, effective_question=effective_question)
            return response

        if pending_kind == "download":
            if decision != "yes":
                raise ValueError("Download actions require decision=yes with a candidate_index")
            candidate_list = [c for c in (pending.get("candidate_list") or []) if isinstance(c, dict)]
            if not candidate_list:
                best = pending.get("selected_candidate")
                alternatives = pending.get("alternatives") or []
                candidate_list = [c for c in [best, *alternatives] if isinstance(c, dict)]
            if candidate_index is None:
                raise ValueError("candidate_index is required to download a paper")
            if candidate_index < 0 or candidate_index >= len(candidate_list):
                raise ValueError("candidate_index is out of range")
            unavailable = {
                int(index) for index in self.workflow.data.get("unavailable_candidate_indices") or []
            }
            if candidate_index in unavailable:
                raise ValueError("candidate_index is unavailable")
            self.workflow.update(
                approved_action={
                    "kind": "download",
                    "approval_token": pending.get("approval_token"),
                    "candidate_index": candidate_index,
                }
            )
            approved = await self._orchestrator_decision(effective_question, emit)
            if approved.get("action") != "download_selected":
                raise ValueError("Download approval did not match the pending action")
            pending = {**pending, "selected_candidate": candidate_list[candidate_index]}
            self.workflow.update(approved_action=None, phase="downloading")
            return await self._resume_download(pending, emit)
        self.workflow.update(
            approved_action={
                "kind": "extraction",
                "approval_token": pending.get("approval_token"),
            }
        )
        approved = await self._orchestrator_decision(effective_question, emit)
        if approved.get("action") != "extract_selected":
            raise ValueError("Extraction approval did not match the pending action")
        self.workflow.update(approved_action=None, phase="extracting")
        return await self._resume_extraction(pending, emit)

    async def _resume_download(
        self,
        pending: dict[str, Any],
        emit: ProgressEmitter | None,
    ) -> ChatResponse:
        """Download the approved paper candidate and offer its extraction.

        On success the pending state becomes an extraction approval (``awaiting_extraction_decision``);
        when nothing was downloaded (including a PDF rejected by the configured semantic validation,
        reported as "did not pass validation") the candidate is marked unavailable and the download
        decision is re-offered. Validation follows ``cfg.validate_downloads`` (the DownloadAgent setting).
        """
        verdict = pending.get("verdict") or {}
        best = pending.get("selected_candidate")
        missing = pending.get("missing_topics") or []
        question = pending.get("effective_question") or pending.get("original_question") or ""
        original_question = pending.get("original_question") or question
        round_no = int(pending.get("round_no") or 1)
        rounds: list[dict[str, Any]] = [{"round": round_no, "retrieval": verdict}]

        await self._emit(
            emit,
            "download_started",
            "Download agent fetching the approved paper",
            round=round_no,
            candidate_titles=[best.get("title")] if isinstance(best, dict) else [],
        )
        download_action = getattr(self.download, "download_selected", None)
        if not callable(download_action):
            self._set_pending(None, phase="stop_insufficient")
            return self._response(
                "agent_unavailable",
                "DownloadAgent cannot execute the approved download; stopped safely.",
                False,
                verdict,
                rounds,
                self.graph_path(),
                publications_override=[],
            )
        try:
            dl = await download_action(
                question,
                missing_topics=missing,
                target_dir=str(self.coord.pdf_dir),
                candidates=[best] if best else [],
                max_papers=1,
                refresh_urls=True,
            )
        except Exception as exc:
            self._set_pending(None, phase="stop_insufficient")
            return self._response(
                "download_error",
                f"The approved download failed safely: {exc}",
                False,
                verdict,
                rounds,
                self.graph_path(),
                publications_override=[],
            )
        downloaded = dl.get("downloaded") or []
        downloaded_names = [Path(p).name for p in downloaded]
        await self._emit(
            emit,
            "download_result",
            f"Downloaded {dl.get('count', 0)} PDF(s)"
            + (f": {', '.join(downloaded_names)}" if downloaded_names else ""),
            round=round_no,
            count=int(dl.get("count") or 0),
            titles=downloaded_names,
            skipped=int(dl.get("skipped") or 0),
            failed=int(dl.get("failed") or 0),
        )
        if dl.get("count", 0) == 0:
            candidate_list = [c for c in (pending.get("candidate_list") or []) if isinstance(c, dict)]
            selected_index = next(
                (
                    index
                    for index, candidate in enumerate(candidate_list)
                    if candidate is best
                    or (
                        str(candidate.get("id") or candidate.get("doi") or candidate.get("title") or "")
                        == str((best or {}).get("id") or (best or {}).get("doi") or (best or {}).get("title") or "")
                    )
                ),
                None,
            )
            failed_indices = {
                int(index) for index in (pending.get("failed_candidate_indices") or [])
            }
            if selected_index is not None:
                failed_indices.add(selected_index)
            next_pending = {
                **pending,
                "failed_candidate_indices": sorted(failed_indices),
            }
            self.workflow.update(
                unavailable_candidate_indices=sorted(failed_indices),
                phase="awaiting_download_approval",
            )
            self._set_pending(next_pending)
            response = self._response(
                "awaiting_download_decision",
                self._download_failure_message(dl, best)
                + " Ask me to download another candidate by title, number, DOI, or repository.",
                False,
                verdict,
                rounds,
                self.graph_path(),
                pending=self._pending_payload(),
                publications_override=[],
            )
            return response

        filename = downloaded_names[0] if downloaded_names else _safe_candidate_filename(best or {})
        paper_id = str((best or {}).get("id") or (best or {}).get("doi") or filename)
        active_paper = {
            "paper_id": paper_id,
            "filename": filename,
            "path": str(downloaded[0]) if downloaded else str(self.coord.pdf_dir / filename),
            "title": str((best or {}).get("title") or filename),
            "topic": question,
            "status": "downloaded",
        }
        next_pending = {
            "kind": "extraction",
            "approval_token": uuid.uuid4().hex,
            "verdict": verdict,
            "missing_topics": missing,
            "selected_candidate": best,
            "downloaded": downloaded,
            "reason": "",
            "round_no": round_no,
            "original_question": original_question,
            "effective_question": question,
            "active_graph_source": pending.get("active_graph_source"),
        }
        self.workflow.update(active_paper=active_paper, phase="paper_downloaded")
        self._set_pending(next_pending, phase="awaiting_extraction_approval")
        await self._orchestrator_decision(question, emit)
        pending_payload = self._pending_payload()
        await self._emit(
            emit,
            "awaiting_extraction_decision",
            "Paper downloaded - waiting for your approval to run targeted extraction",
            round=round_no,
        )
        return self._response(
            "awaiting_extraction_decision",
            "",
            False,
            verdict,
            rounds,
            self.graph_path(),
            pending=pending_payload,
            publications_override=[],
        )

    async def _resume_extraction(
        self,
        pending: dict[str, Any],
        emit: ProgressEmitter | None,
    ) -> ChatResponse:
        """Extract the approved PDFs into the graph and re-check the original question.

        After :meth:`_extract_rebuild_reload` the KG is queried again and the extraction report,
        the new verdict and (when still insufficient) the domain-knowledge fallback are combined
        into the answer. Finalizes session memory on every path.
        """
        verdict = pending.get("verdict") or {}
        missing = pending.get("missing_topics") or []
        question = pending.get("effective_question") or pending.get("original_question") or ""
        original_question = pending.get("original_question") or question
        round_no = int(pending.get("round_no") or 1)
        round_info: dict[str, Any] = {"round": round_no, "retrieval": verdict}
        rounds: list[dict[str, Any]] = [round_info]
        approved_pdfs = [Path(str(path)) for path in (pending.get("downloaded") or [])]

        failure = await self._extract_rebuild_reload(
            emit=emit,
            question=question,
            missing=list(missing),
            round_no=round_no,
            round_info=round_info,
            verdict=verdict,
            rounds=rounds,
            approved_pdfs=approved_pdfs,
        )
        if failure is not None:
            self._set_pending(None, phase=str(failure.status))
            await self._finalize_memory(original_question, failure, effective_question=question)
            return failure

        extraction = round_info.get("extraction") or {}
        pdf_results = [
            item for item in (extraction.get("pdf_results") or []) if isinstance(item, dict)
        ]
        active_paper = dict(self.workflow.data.get("active_paper") or {})
        active_paper["status"] = "extracted"
        active_paper["extraction_mode"] = self.runtime.extraction_mode
        self._set_pending(None, phase="paper_extracted")
        self.workflow.update(
            active_paper=active_paper,
            extraction={
                "mode": self.runtime.extraction_mode,
                "processed_pages_total": extraction.get("processed_pages_total"),
                "processed_pages_with_terms": extraction.get("processed_pages_with_terms"),
                "selected_pages": pdf_results[0].get("selected_pages") if pdf_results else [],
            },
        )
        decision = await self._orchestrator_decision(
            question,
            emit,
            route_hint="retrieve_kg",
        )
        if decision.get("action") != "retrieve_kg":
            response = self._response(
                "orchestration_stopped",
                str(decision.get("reason") or "Extraction completed, but re-check was stopped."),
                False,
                verdict,
                rounds,
                self.graph_path(),
            )
            await self._finalize_memory(original_question, response, effective_question=question)
            return response

        active_graph_path = self.graph_path()
        await self._emit(
            emit,
            "retrieval_started",
            "Retrieval agent re-checking the updated KG",
            round=round_no,
        )
        new_verdict = await self._query_retrieval(question)
        round_info["retrieval_after"] = new_verdict
        selected_ids = [str(n) for n in (new_verdict.get("selected") or [])]
        subset_payload = self._query_graph_payload(new_verdict, active_graph_path)
        subset = self._query_graph_event(subset_payload)
        display_ids = [node.id for node in subset_payload.nodes] or selected_ids
        relevant_node_names = [
            str(node.get("label") or node.get("name") or "").strip()
            for node in (subset.get("nodes") or [])
            if isinstance(node, dict)
            and str(node.get("label") or node.get("name") or "").strip()
        ]
        term_report = self._summarize_extracted_terms(
            str(self.coord.session_terms),
            str(self.coord.extraction_manifest),
            str(active_paper.get("filename") or ""),
            max_terms=6,
            query=question,
            missing_topics=[
                str(topic)
                for topic in (new_verdict.get("missing_topics") or [])
                if str(topic).strip()
            ],
            relevant_node_names=relevant_node_names,
        )
        round_info["extraction_report"] = term_report
        extraction_answer = _post_extraction_answer(
            round_info.get("extraction") or {},
            term_report,
            question,
            new_verdict,
        )
        selected_count = len(new_verdict.get("selected") or [])
        await self._emit(
            emit,
            "retrieval_result",
            f"Retrieved {selected_count} KG node(s); "
            + ("evidence sufficient" if new_verdict.get("sufficient") else "evidence still insufficient"),
            round=round_no,
            selected_count=selected_count,
            sufficient=bool(new_verdict.get("sufficient")),
            missing_topics=new_verdict.get("missing_topics") or [],
        )

        if display_ids:
            await self._emit(
                emit,
                "graph_update",
                f"Mapping {len(subset['nodes'])} node(s) onto the graph",
                round=round_no,
                node_ids=display_ids,
                graph=subset,
            )

        post_extraction_publications = publications_for_selected_nodes(
            active_graph_path,
            selected_ids,
        )
        selected_candidate = pending.get("selected_candidate")
        if isinstance(selected_candidate, dict):
            approved_publication = self._candidate_publication(
                selected_candidate,
                str(active_paper.get("filename") or "") or None,
            )
            post_extraction_publications = _merge_publications_prefer_existing(
                post_extraction_publications,
                [approved_publication],
            )

        if str(new_verdict.get("status", "")).endswith("_error"):
            self._set_pending(None, phase="retrieval_error")
            response = self._response(
                "retrieval_error",
                extraction_answer,
                False,
                new_verdict,
                rounds,
                active_graph_path,
                publications_override=post_extraction_publications,
            )
            await self._finalize_memory(original_question, response, effective_question=question)
            return response

        if new_verdict.get("sufficient"):
            self._set_pending(None, phase="answered")
            self.workflow.update(post_extraction_sufficient=True)
            if self._last_orchestration:
                self._last_orchestration["state"] = "answered"
            response = self._response(
                "answered",
                extraction_answer,
                True,
                new_verdict,
                rounds,
                active_graph_path,
                publications_override=post_extraction_publications,
            )
            await self._finalize_memory(original_question, response, effective_question=question)
            return response

        self._set_pending(None, phase="post_extraction_insufficient")
        self.workflow.update(post_extraction_sufficient=False)
        if self._last_orchestration:
            self._last_orchestration["state"] = "post_extraction_insufficient"
        domain_answer = await self._generate_domain_knowledge_fallback(
            question,
            [
                str(topic).strip()
                for topic in (new_verdict.get("missing_topics") or [])
                if str(topic).strip()
            ],
        )
        extraction_answer = (
            f"{extraction_answer}\n\n"
            f"{DOMAIN_KNOWLEDGE_FALLBACK_DISCLAIMER}\n\n"
            f"{domain_answer}"
        )
        response = self._response(
            "insufficient_evidence",
            extraction_answer,
            False,
            new_verdict,
            rounds,
            active_graph_path,
            publications_override=post_extraction_publications,
        )
        await self._finalize_memory(original_question, response, effective_question=question)
        return response

    def _response(
        self,
        status: str,
        answer: str,
        sufficient: bool,
        verdict: dict[str, Any],
        rounds: list[dict[str, Any]],
        graph_path: Path,
        *,
        pending: dict[str, Any] | None = None,
        publications_override: list[dict[str, Any]] | None = None,
    ) -> ChatResponse:
        """Build a ChatResponse from status, verdict, rounds, and the current graph."""
        selected_ids = [str(n) for n in (verdict.get("selected") or [])]
        query_graph = self._query_graph_payload(verdict, graph_path)
        display_ids = [node.id for node in query_graph.nodes] or selected_ids
        union_set = self._union_set
        if union_set is not None and graph_path != union_set.primary:
            union_set = None
        if publications_override is not None:
            publications = publications_override
        elif union_set is not None:
            publications = union_publications(union_set, verdict.get("selected_hits"), selected_ids)
        else:
            publications = publications_for_selected_nodes(graph_path, selected_ids)
        if union_set is not None and union_set.skipped and status in {"answered", "retrieval_error"}:
            answer = f"{answer}\n\n{union_set.notice()}"
        return ChatResponse(
            status=status,
            answer=answer,
            sufficient=sufficient,
            node_ids=display_ids,
            publications=publications,
            confidence=_confidence(verdict),
            rounds=rounds,
            graph=query_graph,
            graph_source_requested=verdict.get("graph_source_requested"),
            graph_source_used=verdict.get("graph_source_used"),
            workdir=str(Path(self.cfg.workdir)),
            pending=pending,
            orchestration=self._last_orchestration,
            turn_id=current_turn_id(),
        )

    @staticmethod
    def _candidate_public(
        candidate: dict[str, Any] | None,
        *,
        index: int | None = None,
        recommended: bool = False,
    ) -> dict[str, Any] | None:
        """Project a download candidate into the public pending-paper payload."""
        if not isinstance(candidate, dict):
            return None
        payload = {
            "title": str(candidate.get("title") or candidate.get("doi") or candidate.get("id") or "Untitled"),
            "doi": candidate.get("doi"),
            "publication_year": candidate.get("publication_year"),
            "abstract": str(candidate.get("abstract") or "")[:CANDIDATE_ABSTRACT_MAX_CHARS],
            "score": float(candidate.get("score") or candidate.get("_score") or 0.0),
            "repository": candidate.get("repository"),
            "recommended": bool(recommended),
        }
        if index is not None:
            payload["index"] = index
        return payload

    def _download_papers_public(self) -> list[dict[str, Any]]:
        """List pending download candidates with recommended and failed flags."""
        candidates = self._pending_candidate_list()
        failed = {int(index) for index in ((self.pending or {}).get("failed_candidate_indices") or [])}
        recommended_index = self._pending_recommended_candidate_index(candidates, failed)
        papers: list[dict[str, Any]] = []
        for index, candidate in enumerate(candidates):
            public = self._candidate_public(
                candidate,
                index=index,
                recommended=index == recommended_index,
            )
            if public:
                if index in failed:
                    public["unavailable"] = True
                papers.append(public)
        return papers

    def _candidate_publication(self, candidate: dict[str, Any], filename: str | None = None) -> dict[str, Any]:
        """Map a download candidate to a publication dict."""
        return {
            "paper_title": str(candidate.get("title") or "Untitled"),
            "doi": candidate.get("doi"),
            "publication_year": candidate.get("publication_year"),
            "source_paper": filename or _safe_candidate_filename(candidate),
            "abstract_text": str(candidate.get("abstract") or "")[:PUBLICATION_ABSTRACT_MAX_CHARS],
        }

    @staticmethod
    def _download_failure_message(
        dl: dict[str, Any],
        candidate: dict[str, Any] | None,
    ) -> str:
        """User-facing message for a failed or rejected paper download."""
        title = str((candidate or {}).get("title") or "the selected paper")
        if int(dl.get("semantic_rejected") or 0) > 0:
            return (
                f"Downloaded **{title}**, but it did not pass validation. "
                "Try another candidate."
            )
        if int(dl.get("failed") or 0) > 0:
            return (
                f"The open-access PDF for **{title}** could not be retrieved. "
                "The repository copy may be temporarily unavailable. "
                "Try another candidate."
            )
        return f"The open-access paper **{title}** could not be downloaded."

    def _pending_payload(self) -> dict[str, Any] | None:
        """Public pending download or extraction payload for the client."""
        if not self.pending:
            return None
        kind = self.pending.get("kind")
        if kind == "download":
            return {
                "kind": kind,
                "papers": self._download_papers_public(),
            }

        candidate = self._candidate_public(self.pending.get("selected_candidate"))
        if isinstance(candidate, dict):
            downloaded = self.pending.get("downloaded") or []
            if downloaded:
                candidate["source_paper"] = Path(str(downloaded[0])).name
        return {
            "kind": kind,
            "candidate": candidate,
        }


DEFAULT_CORS_ORIGINS = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:5175",
    "http://127.0.0.1:5175",
]


def effective_cors_origins(cors_origins: list[str] | None, *, is_local: bool) -> list[str]:
    """CORS allowlist for a deployment (AUD-04, C7).

    ``:local`` keeps the Vite development origins as its fallback. On ``als-dev``/``als-prod``
    the fallback is gone: an empty ``cors_origins`` means *no* cross-origin browser access
    (the gateway serves the UI same-origin), never the localhost defaults with credentials.
    """
    if cors_origins:
        return list(cors_origins)
    return list(DEFAULT_CORS_ORIGINS) if is_local else []


def create_app(
    cfg: CoordinatorConfig,
    *,
    cors_origins: list[str] | None = None,
    deployment: DeploymentSettings | None = None,
    startup_config: dict[str, str] | None = None,
    identity_port: TiledIdentityPort | None = None,
    credential_store: CredentialStore | None = None,
    clock: Callable[[], Any] | None = None,
) -> FastAPI:
    """Build the FastAPI app with CORS and agent pipeline routes.

    The signature is pinned (``tests/api_v1/test_v1_local.py``). A Tiled save target (T18D) travels on the
    launcher's config as ``cfg.tiled_save`` (``create_api_app(tiled_save=...)`` sets it); on ``:local`` the
    target is instead resolved per request by a ``SaveBackendProvider`` attached after wiring
    (``AgentPipelineService.attach_tiled_save_provider``; owner decision 2026-11-04, tenth set).

    Access (T18B): ``deployment`` (``DeploymentSettings``) or ``startup_config``
    (``os.environ`` when ``None``, profile ``local`` when unset) selects the profile
    once, here. ALS profiles need ``identity_port`` and ``credential_store`` or
    startup is refused. A ``TiledSessionStore`` credential store also mounts the ALS
    sign-in/sign-out handlers (T25C, ``app/api/sessions.py``). Every route is guarded
    per ``ROUTE_POLICIES`` and every response and SSE event is projected
    (``app/api/legacy_ui.py``).
    """
    app = FastAPI(title="FAIR2WISE Agent Pipeline API")
    guard = build_guard(
        cfg.workdir, session_key=AgentPipelineService._session_key, deployment=deployment,
        startup_config=startup_config, identity_port=identity_port, credential_store=credential_store,
        clock=clock,
    )
    service = AgentPipelineService(cfg)
    app.state.f2w_agent_service = service
    app.state.f2w_graph_sources = GraphSources(
        flat_json=service.json_source_files,
        release_root=Path(cfg.workdir) / "storage_kg" if guard.is_local else None)  # releases: :local only
    service.personal_settings = guard.personal_settings  # T25D: None on :local
    guard.check_service(service)
    guard.install(app)
    if not guard.is_local and isinstance(credential_store, TiledSessionStore):
        install_session_routes(app, credential_store, guard.settings)  # T25C: ALS sign-in/sign-out

    allowed_origins = effective_cors_origins(cors_origins, is_local=guard.is_local)
    if not allowed_origins:
        logger.info("CORS: no origins configured on %s; browser callers must be same-origin (C7)",
                    cast(DeploymentProfile, guard.settings.profile).value)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # AUD-04: the 19 legacy routes get the browser-origin gate and the gateway-sized body cap
    # (``app/api/main.py`` adds the same for ``/v1/`` and ``/auth/``). GET/HEAD/OPTIONS, same-origin
    # and non-browser callers see no change; a cross-site state-changing request is refused
    # before any route runs, and a body over 128 MiB is refused while it is still arriving.
    app.add_middleware(MaxBodySizeMiddleware, max_bytes=LEGACY_MAX_BODY_BYTES, path_prefixes=("/",))
    app.add_middleware(OriginGateMiddleware, allowed_origins=allowed_origins, path_prefixes=("/",))

    @app.get("/health")
    async def health(ctx: RequestContext | None = Depends(ui_optional_context)) -> dict[str, Any]:
        """Return process health, runtime settings, and session paths."""
        return guard.project_health(ctx, {
            "status": "ok",
            "workdir": str(cfg.workdir),
            "kg_mode": service.runtime.graph_source,
            "backend": service.runtime.backend,
            "model": service._active_model(),
            "workflow_mode": service.runtime.workflow_mode,
            "extraction_mode": service.runtime.extraction_mode,
            "targeted_max_pages": service.runtime.targeted_max_pages,
            "session_memory": str(service.memory.path),
            "session_memory_has_context": service.memory.has_context(),
            "workflow_state": str(service.workflow.path),
            "workflow_phase": service.workflow.data.get("phase"),
            "pending_approval": (service.pending or {}).get("kind"),
            "max_rounds": cfg.max_rounds,
        })

    @app.get("/settings", response_model=AgentSettingsResponse)
    async def get_settings(ctx: RequestContext = Depends(ui_context)) -> AgentSettingsResponse:
        """Return the current agent settings."""
        payload = service.settings_response_for(guard.settings_key(ctx))
        return cast(AgentSettingsResponse, guard.project_settings(ctx, _model_to_jsonable(payload)))

    @app.put("/settings", response_model=AgentSettingsResponse)
    async def update_settings(
        req: AgentSettingsUpdate, request: Request, response: Response, ctx: RequestContext = Depends(ui_context),
    ) -> AgentSettingsResponse:
        """Apply a settings update and return the new settings."""
        sent = req.model_dump(exclude_none=True)
        try:
            req, ignored = guard.settings_update(request, ctx, req)
            key = guard.settings_key(ctx)
            if key is not None:  # T25D: warn only about ignored values that differ from the server's
                ignored = frozenset(name for name in ignored
                                    if sent.get(name) != getattr(service.deployment_runtime, name, None))
            response.headers.update(guard.setting_warning_headers(ignored))
            return cast(AgentSettingsResponse, guard.project_settings(ctx, _model_to_jsonable(await service.apply_settings_for(key, req))))
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/session/reset", response_model=SessionResetResponse)
    async def reset_session(
        request: Request, req: SessionResetRequest | None = None, ctx: RequestContext = Depends(ui_context),
    ) -> SessionResetResponse:
        """Clear the requested chat session."""
        guard.session_access(request, ctx, req.session_id if req else None, claim=True)
        return cast(SessionResetResponse, guard.project_paths(_model_to_jsonable(
            await service.reset_session_context(req.session_id if req else None))))

    @app.delete("/session/{session_id}")
    async def delete_session(
        session_id: str, request: Request, ctx: RequestContext = Depends(ui_context),
    ) -> dict[str, str]:
        """Delete a named chat session."""
        try:
            guard.session_access(request, ctx, session_id, claim=False)
            result = await service.delete_session_context(session_id)
            guard.session_deleted(session_id)
            return cast(dict[str, str], guard.project_paths(result))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _sources() -> GraphSources:
        """The app's graph-source catalog (built in ``create_app``; Tiled is attached by the launcher)."""
        return cast(GraphSources, app.state.f2w_graph_sources)

    def _source_graph_node(raw: dict[str, Any], graph: SourceGraph, *, detail: bool = False) -> GraphNode:
        """Wire node of a source graph: the JSON converter over the raw node, tagged with the source's graph."""
        node = _graph_node_from_raw(raw, include_code=detail, include_linked_code=detail,
                                    graph_data=graph.data if detail else None, include_evidence=detail)
        node.graph_id = node.graph_id or graph.graph_id
        node.graph_label = node.graph_label or graph.graph_label
        if detail and graph.evidence_edges:
            found = _relationship_evidence({"edges": list(graph.evidence_edges)}, node.id)
            if found:
                node.extra_fields["relationship_evidence"] = found
        if detail and graph.passage_papers is not None:
            # A paper of an extracted KG with no passages and no coverage entry in the bundle manifest was extracted
            # before supporting text was recorded: say so on that paper (the card reads it). A key of the untyped
            # publication dicts, so the typed wire model is unchanged.
            for publication in node.publications:
                if ("snippets" not in publication and "snippet_count" not in publication
                        and str(publication.get("source_paper") or "") not in graph.passage_papers):
                    publication["passages_recorded"] = False
        return node

    def _source_payload(graph: SourceGraph) -> GraphPayload:
        """Full wire payload of a source graph (``source_path`` is ``source:<id>``)."""
        return GraphPayload(
            nodes=[_source_graph_node(raw, graph) for raw in graph.nodes],
            edges=[GraphEdge(source=e["subject"], target=e["object"], predicate=e["predicate"])
                   for e in graph.edges],
            source_path=f"source:{graph.source_id}")

    def _source_failure(exc: SourceError) -> HTTPException:
        """The HTTP error of a source failure, with its status and typed detail."""
        return HTTPException(status_code=exc.status, detail=exc.detail())

    @app.get("/graph", response_model=GraphPayload)
    async def graph(
        response: Response, source: str | None = None, ctx: RequestContext = Depends(ui_context),
    ) -> GraphPayload:
        """Return the current graph payload, or that of the graph source named by ``source``."""
        if source:
            try:
                picked = await asyncio.to_thread(_sources().graph, source)
                source_payload = await asyncio.to_thread(_source_payload, picked)
            except SourceError as exc:
                raise _source_failure(exc) from None
            if picked.truncated:
                response.headers["X-F2W-Graph-Truncated"] = "true"
            return cast(GraphPayload, guard.project_route(ctx, "GET", "/graph", _model_to_jsonable(source_payload)))
        with service.runtime_view(guard.settings_key(ctx)):
            payload = service.graph_payload()
        return cast(GraphPayload, guard.project_route(ctx, "GET", "/graph", _model_to_jsonable(payload)))

    @app.post("/graph/nodes/search", response_model=GraphNodeSearchResponse)
    async def search_graph_nodes(
        req: GraphNodeSearchRequest, source: str | None = None, ctx: RequestContext = Depends(ui_context),
    ) -> GraphNodeSearchResponse:
        """Search graph nodes by text query, in the graph source named by ``source`` when given."""
        if source:
            try:
                picked = await asyncio.to_thread(_sources().graph, source)
                hits = GraphSources.search(picked, req.query, req.limit)
            except SourceError as exc:
                raise _source_failure(exc) from None
            results = [GraphNodeSearchResult(node=node, score=score)
                       for node, score in ((_source_graph_node(raw, picked), score) for raw, score in hits)
                       if node.type.strip().lower() != UNKNOWN_NODE_TYPE]
            found_in_source = GraphNodeSearchResponse(query=req.query.strip(), retrieval_backend="lexical:source",
                                                      results=results)
            return cast(GraphNodeSearchResponse, guard.project_route(
                ctx, "POST", "/graph/nodes/search", _model_to_jsonable(found_in_source)))
        try:
            found = await service.search_graph_nodes(req.query, req.limit)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502,
                                detail=f"Node search failed: {guard.error_detail(ctx, exc)}") from exc
        return cast(GraphNodeSearchResponse, guard.project_route(ctx, "POST", "/graph/nodes/search", _model_to_jsonable(found)))

    @app.get("/graph/neighborhood/{node_id:path}", response_model=GraphPayload)
    async def graph_neighborhood(
        response: Response, node_id: str, hops: int = CITE_FOCUS_HOPS, source: str | None = None,
        ctx: RequestContext = Depends(ui_context),
    ) -> GraphPayload:
        """Return a node's neighborhood subgraph: from the graph source named by ``source``, else from Tiled."""
        # Header ``X-F2W-Graph-Truncated: true`` is set when the node cap cut it (additive; the docstring is the OpenAPI text).
        cleaned = str(node_id or "").strip()
        if not cleaned:
            raise HTTPException(status_code=400, detail="Node id is required")
        if source:
            try:
                picked = await asyncio.to_thread(_sources().graph, source)
                found = GraphSources.neighborhood_capped(picked, cleaned, hops)
            except SourceError as exc:
                raise _source_failure(exc) from None
            if found is None:
                raise HTTPException(status_code=404, detail=f"Neighborhood not found: {cleaned}")
            around, cut = found
            if cut:
                response.headers["X-F2W-Graph-Truncated"] = "true"
            return cast(GraphPayload, guard.project_route(
                ctx, "GET", "/graph/neighborhood/" + cleaned, _model_to_jsonable(_source_payload(around))))
        payload, tiled_cut = await asyncio.to_thread(service.tiled_neighborhood_result, cleaned, hops)
        if payload.nodes:
            if tiled_cut:
                response.headers["X-F2W-Graph-Truncated"] = "true"
            return cast(GraphPayload, guard.project_route(ctx, "GET", "/graph/neighborhood/" + cleaned, _model_to_jsonable(payload)))
        raise HTTPException(status_code=404, detail=f"Neighborhood not found: {cleaned}")

    def _tiled_graph_node(node_id: str) -> GraphNode | None:
        """Resolve a Tiled graph node into a GraphNode, if present."""
        tiled_kg = (getattr(service.retrieval, "_graphs", {}) or {}).get(TILED_GRAPH_ID)
        if tiled_kg is None:
            return None
        resolved = resolve_tiled_node_id(tiled_kg, node_id)
        nodes_map = getattr(tiled_kg, "nodes", {}) or {}
        raw = nodes_map.get(resolved) if resolved and isinstance(nodes_map, dict) else None
        if not isinstance(raw, dict):
            return None
        payload = dict(raw)
        payload.setdefault("id", raw.get("id") or resolved or node_id)
        payload.setdefault("graph_id", TILED_GRAPH_ID)
        payload.setdefault("graph_label", TILED_GRAPH_LABEL)
        node = _graph_node_from_raw(payload, include_evidence=True)
        node.graph_id = node.graph_id or TILED_GRAPH_ID
        node.graph_label = node.graph_label or TILED_GRAPH_LABEL
        return node

    @app.get("/graph/node/{node_id}", response_model=GraphNode)
    async def graph_node(
        node_id: str,
        json_graph_path: str | None = None,
        source: str | None = None,
        ctx: RequestContext = Depends(ui_context),
    ) -> GraphNode:
        """Return one graph node by id: from the graph source named by ``source``, else Tiled or a JSON graph file."""
        if source:   # a source wins over json_graph_path (which is never read when a source is named)
            try:
                picked = await asyncio.to_thread(_sources().graph, source)
            except SourceError as exc:
                raise _source_failure(exc) from None
            raw = picked.by_id.get(node_id)
            if raw is None and (tagged := strip_cited_graph_tag(node_id)) is not None:
                raw = picked.by_id.get(tagged)      # a `<graph_id>: <name>` citation read back as an id
            if raw is None:
                raise HTTPException(status_code=404, detail=f"Node not found: {node_id}")
            return cast(GraphNode, guard.project_route(
                ctx, "GET", "/graph/node/" + node_id, _model_to_jsonable(_source_graph_node(raw, picked, detail=True))))
        node = await _graph_node(node_id, json_graph_path, guard.settings_key(ctx))
        return cast(GraphNode, guard.project_route(ctx, "GET", "/graph/node/" + node_id, _model_to_jsonable(node)))

    async def _graph_node(node_id: str, json_graph_path: str | None, key: str | None) -> GraphNode:
        """Resolve one node; ``json_graph_path`` may be an opaque ``f2w://`` id (T18B)."""
        try:
            json_graph_path = guard.paths.decode(json_graph_path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        tiled_first = bool(
            str(node_id or "").lower().startswith("tiled:")
            or str(node_id or "").lower().startswith("beamline:")
        )
        if tiled_first:
            node = _tiled_graph_node(node_id)
            if node is not None:
                return node
        with service.runtime_view(key):
            graph_path = service.graph_path()
        uploaded = bool(json_graph_path)
        if json_graph_path:
            graph_path = service._resolve_json_graph_path(json_graph_path)
        if uploaded:
            node = await asyncio.to_thread(graph_node_from_file, graph_path, node_id)
            if node is not None:
                node = _tag_graph_node(node, graph_path)
        else:
            node = await asyncio.to_thread(
                resolve_graph_node,
                node_id,
                fallback_path=graph_path,
                graph_paths_by_id=service._retrieval_graph_paths(graph_path),
            )
        if node is None:
            node = _tiled_graph_node(node_id)
        if node is None and (tagged := strip_cited_graph_tag(node_id)) is not None:
            node = _tiled_graph_node(tagged)
        if node is None:
            raise HTTPException(status_code=404, detail=f"Node not found: {node_id}")
        return node

    async def _editable_corpus(source: str | None, corpus: str | None) -> str | None:
        """The corpus a PATCH edits (owner decision 2026-11-09: the corpus shown in the graph view).

        ``source=tiled:<corpus>`` is editable iff that corpus is live on the Save target (``read_only_source`` 400
        otherwise, as for every ``json:`` source); an explicit ``corpus`` must then agree with it. Without a source,
        ``corpus`` names a live corpus directly and ``None`` is the active publication the editable default shows.
        """
        if source:
            if not await asyncio.to_thread(_sources().editable, source):
                raise HTTPException(status_code=400, detail=read_only_error(source).detail())
            name = source.partition(":")[2]
            if corpus is not None and corpus != name:
                raise HTTPException(status_code=400, detail="corpus does not name the graph source's corpus")
            return name
        if corpus is not None and not CORPUS_NAME_RE.match(corpus):
            raise HTTPException(status_code=400, detail="Invalid corpus name")
        return corpus

    @app.patch("/graph/node/{node_id}", response_model=GraphNode)
    async def patch_graph_node(
        node_id: str, req: GraphNodeUpdateRequest, source: str | None = None, corpus: str | None = None,
        ctx: RequestContext = Depends(ui_context),
    ) -> GraphNode:
        """Patch a node of the corpus shown in the graph view: the editable default, or an editable Tiled source."""
        corpus = await _editable_corpus(source, corpus)
        try:
            node = await service.update_graph_node(node_id, req, ctx, corpus=corpus)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except StaleSave as exc:      # Q10: a Save from an out-of-date copy
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ContractError as exc:
            if exc.code is ErrorCode.DENIED:     # the guard already answered 403 first; never a 502
                raise
            if exc.code is ErrorCode.UNSUPPORTED_CAPABILITY:     # :local before the first publication (typed 501)
                raise HTTPException(status_code=501, detail=guard.error_detail(ctx, exc)) from exc
            raise HTTPException(status_code=502,
                                detail=f"Splash update failed: {guard.error_detail(ctx, exc)}") from exc
        except Exception as exc:
            raise HTTPException(status_code=502,
                                detail=f"Splash update failed: {guard.error_detail(ctx, exc)}") from exc
        if source:
            _sources().invalidate_tiled()      # the next read of the Tiled source shows the edit
        return cast(GraphNode, guard.project_route(ctx, "PATCH", "/graph/node/" + node_id, _model_to_jsonable(node)))

    @app.post("/graph/upload", response_model=GraphUploadResponse)
    async def upload_graph(
        req: GraphUploadRequest, ctx: RequestContext = Depends(ui_context),
    ) -> GraphUploadResponse:
        """Save an uploaded MatKG JSON graph."""
        try:
            saved = service.save_uploaded_graph(req.filename, req.graph)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=guard.error_detail(ctx, exc)) from exc
        return cast(GraphUploadResponse, guard.project_route(ctx, "POST", "/graph/upload", _model_to_jsonable(saved)))

    async def _withhold_pending(ctx: RequestContext, session_id: str | None, payload: dict[str, Any]) -> None:
        """Drop a download/extraction offer the caller may not act on (AUTH-03)."""
        if payload.get("pending") and not guard.offers_ingestion(ctx):
            async with service.lock:
                service._activate_session(session_id)
                service._set_pending(None)

    @app.post("/chat", response_model=ChatResponse)
    async def chat(req: ChatRequest, request: Request, ctx: RequestContext = Depends(ui_context)) -> ChatResponse:
        """Handle a non-streaming chat request."""
        try:
            ctx = guard.chat_entry(request, ctx, req.session_id, req.client_turn_id)
            guard.claim_turn(ctx, req.client_turn_id)
            with capture_turn() as sources, settings_scope(guard.settings_key(ctx)):
                response = await service.ask(
                    req.message,
                    messages=req.messages,
                    session_id=req.session_id,
                    graph_source=req.graph_source,
                    json_graph_path=guard.paths.decode(req.json_graph_path),
                    json_graph_paths=guard.paths.decode_all(req.json_graph_paths),
                    source_rag=req.source_rag,
                    use_live_tiled=req.use_live_tiled,
                    client_turn_id=req.client_turn_id,
                    ui_settings=req.ui_settings,
                    batch_id=req.batch_id,
                )
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        guard.claim_turn(ctx, response.turn_id)
        payload = _model_to_jsonable(response)
        await _withhold_pending(ctx, req.session_id, payload)
        return cast(ChatResponse, guard.project_chat(ctx, payload, session_id=req.session_id, turn_id=response.turn_id,
                                  sources=sources))

    @app.post("/chat/action", response_model=ChatResponse)
    async def chat_action(
        req: ChatActionRequest, request: Request, ctx: RequestContext = Depends(ui_context),
    ) -> ChatResponse:
        """Handle a non-streaming pending yes/no action."""
        try:
            ctx = guard.chat_action_entry(request, ctx, req.decision, req.kind, req.session_id, req.client_turn_id)
            guard.claim_turn(ctx, req.client_turn_id)
            _ACTION_CTX.set(ctx)
            with capture_turn() as sources, settings_scope(guard.settings_key(ctx)):
                response = await service.act(
                    req.decision,
                    req.kind,
                    candidate_index=req.candidate_index,
                    session_id=req.session_id,
                    client_turn_id=req.client_turn_id,
                    parent_turn_id=req.parent_turn_id,
                    ui_settings=req.ui_settings,
                )
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        guard.claim_turn(ctx, response.turn_id)
        payload = _model_to_jsonable(response)
        await _withhold_pending(ctx, req.session_id, payload)
        return cast(ChatResponse, guard.project_chat(ctx, payload, session_id=req.session_id, turn_id=response.turn_id,
                                  sources=sources))

    @app.post("/publications/search", response_model=PublicationSearchResponse)
    async def publication_search(
        req: PublicationSearchRequest, ctx: RequestContext = Depends(ui_context),
    ) -> PublicationSearchResponse:
        """Search publications in the graph and optionally OpenAlex."""
        try:
            found = await service.search_publications(
                req.query,
                max_results=req.max_results,
                include_external=req.include_external,
            )
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return cast(PublicationSearchResponse, guard.project_route(ctx, "POST", "/publications/search", _model_to_jsonable(found)))

    @app.post("/chat/stream")
    async def chat_stream(
        req: ChatRequest, request: Request, ctx: RequestContext = Depends(ui_context),
    ) -> StreamingResponse:
        """Stream chat progress and the final response as SSE."""
        try:
            ctx = guard.chat_entry(request, ctx, req.session_id, req.client_turn_id)
            req = req.model_copy(update={"json_graph_path": guard.paths.decode(req.json_graph_path),
                                         "json_graph_paths": guard.paths.decode_all(req.json_graph_paths)})
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        settings_key = guard.settings_key(ctx)

        async def events() -> AsyncIterator[str]:
            """Yield SSE progress events then the final chat result."""
            _SETTINGS_KEY.set(settings_key)  # T25D: this generator's own context
            _ACTION_CTX.set(ctx)
            collector = open_turn(
                client_turn_id=req.client_turn_id,
                session_id=req.session_id,
                request=service._trace_request(
                    req.message,
                    req.messages,
                    req.graph_source,
                    req.json_graph_path,
                    req.json_graph_paths,
                    req.source_rag,
                    req.use_live_tiled,
                    req.ui_settings,
                    req.batch_id,
                ),
                env=service._trace_env(),
            )
            note_progress("turn_started", "Turn started", {"turn_id": collector.turn_id})
            guard.claim_turn(ctx, collector.turn_id)
            queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()
            await queue.put((
                "progress",
                {
                    "phase": "turn_started",
                    "message": "Turn started",
                    "turn_id": collector.turn_id,
                },
            ))

            async def emit(event: str, message: str, data: dict[str, Any]) -> None:
                """Enqueue a progress event for the chat SSE stream."""
                await queue.put((
                    "progress",
                    {
                        "phase": event,
                        "message": message,
                        "turn_id": collector.turn_id,
                        **data,
                    },
                ))

            async def run() -> None:
                """Run ask_with_progress and push the result onto the SSE queue."""
                try:
                    response = await service.ask_with_progress(
                        req.message,
                        emit,
                        messages=req.messages,
                        session_id=req.session_id,
                        graph_source=req.graph_source,
                        json_graph_path=req.json_graph_path,
                        json_graph_paths=req.json_graph_paths,
                        source_rag=req.source_rag,
                        use_live_tiled=req.use_live_tiled,
                        client_turn_id=collector.turn_id,
                        ui_settings=req.ui_settings,
                    )
                    payload = _model_to_jsonable(response)
                    payload.setdefault("turn_id", collector.turn_id)
                    await _withhold_pending(ctx, req.session_id, payload)
                    if response.status.endswith("_error"):
                        await queue.put(("error", payload))
                    else:
                        await queue.put(("complete", payload))
                except Exception as exc:  # pragma: no cover - defensive stream boundary
                    await queue.put((
                        "error",
                        {
                            "status": "stream_error",
                            "message": guard.stream_error(ctx, exc, turn_id=collector.turn_id),
                            "turn_id": collector.turn_id,
                        },
                    ))
                finally:
                    await queue.put(None)

            with capture_turn() as sources:  # the run() task inherits this turn's capture
                task = asyncio.create_task(run())
            try:
                while True:
                    item = await queue.get()
                    if item is None:
                        break
                    event, data = item
                    projected = guard.project_sse(ctx, event, data, session_id=req.session_id,
                                                  turn_id=collector.turn_id, sources=sources)
                    if projected is not None:
                        yield _sse(event, projected)
            finally:
                if not task.done():
                    task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        return StreamingResponse(events(), media_type="text/event-stream")

    @app.post("/chat/action/stream")
    async def chat_action_stream(
        req: ChatActionRequest, request: Request, ctx: RequestContext = Depends(ui_context),
    ) -> StreamingResponse:
        """Stream pending-action progress and the final response as SSE."""
        try:
            ctx = guard.chat_action_entry(request, ctx, req.decision, req.kind, req.session_id, req.client_turn_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        settings_key = guard.settings_key(ctx)

        async def events() -> AsyncIterator[str]:
            """Yield SSE progress events then the final action result."""
            _SETTINGS_KEY.set(settings_key)  # T25D: this generator's own context
            _ACTION_CTX.set(ctx)
            collector = open_turn(
                client_turn_id=req.client_turn_id,
                session_id=req.session_id,
                parent_turn_id=req.parent_turn_id,
                request=service._trace_request(
                    req.decision,
                    req.messages,
                    req.graph_source,
                    req.json_graph_path,
                    None,
                    None,
                    None,
                    req.ui_settings,
                ),
                env=service._trace_env(),
            )
            note_progress("turn_started", "Turn started", {"turn_id": collector.turn_id})
            guard.claim_turn(ctx, collector.turn_id)
            queue: asyncio.Queue[tuple[str, dict[str, Any]] | None] = asyncio.Queue()
            await queue.put((
                "progress",
                {
                    "phase": "turn_started",
                    "message": "Turn started",
                    "turn_id": collector.turn_id,
                },
            ))

            async def emit(event: str, message: str, data: dict[str, Any]) -> None:
                """Enqueue a progress event for the action SSE stream."""
                await queue.put((
                    "progress",
                    {
                        "phase": event,
                        "message": message,
                        "turn_id": collector.turn_id,
                        **data,
                    },
                ))

            async def run() -> None:
                """Run act_with_progress and push the result onto the SSE queue."""
                try:
                    response = await service.act_with_progress(
                        req.decision,
                        emit,
                        req.kind,
                        candidate_index=req.candidate_index,
                        session_id=req.session_id,
                        client_turn_id=collector.turn_id,
                        parent_turn_id=req.parent_turn_id,
                        ui_settings=req.ui_settings,
                    )
                    payload = _model_to_jsonable(response)
                    payload.setdefault("turn_id", collector.turn_id)
                    await _withhold_pending(ctx, req.session_id, payload)
                    if response.status.endswith("_error"):
                        await queue.put(("error", payload))
                    else:
                        await queue.put(("complete", payload))
                except Exception as exc:  # pragma: no cover - defensive stream boundary
                    await queue.put((
                        "error",
                        {
                            "status": "stream_error",
                            "message": guard.stream_error(ctx, exc, turn_id=collector.turn_id),
                            "turn_id": collector.turn_id,
                        },
                    ))
                finally:
                    await queue.put(None)

            with capture_turn() as sources:  # the run() task inherits this turn's capture
                task = asyncio.create_task(run())
            try:
                while True:
                    item = await queue.get()
                    if item is None:
                        break
                    event, data = item
                    projected = guard.project_sse(ctx, event, data, session_id=req.session_id,
                                                  turn_id=collector.turn_id, sources=sources)
                    if projected is not None:
                        yield _sse(event, projected)
            finally:
                if not task.done():
                    task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        return StreamingResponse(events(), media_type="text/event-stream")

    @app.get("/traces/{turn_id}")
    async def get_trace(
        turn_id: str, request: Request, ctx: RequestContext = Depends(ui_context),
    ) -> dict[str, Any]:
        """Return the unclipped detail record for one turn."""
        # T18B: raw for trace.read_any (every :local user, ALS admins), projected otherwise.
        ctx = guard.trace_access(request, ctx, turn_id)
        record = load_detail(turn_id)
        if record is None:
            raise HTTPException(status_code=404, detail=f"Trace not found: {turn_id}")
        return cast(dict[str, Any], guard.project_trace(ctx, record))

    @app.post("/telemetry/ui")
    async def telemetry_ui(req: UiTelemetryBatch, ctx: RequestContext = Depends(ui_context)) -> dict[str, Any]:
        """Append a batch of UI events. No-op when tracing is disabled."""
        if not tracing_enabled():
            return {"status": "disabled", "written": 0}
        events = guard.telemetry_events(ctx, [event.model_dump() for event in req.events])
        append_ui_events(events)
        return {"status": "ok", "written": len(events)}

    @app.post("/annotations")
    async def create_annotation(
        req: AnnotationRequest, request: Request, ctx: RequestContext = Depends(ui_context),
    ) -> dict[str, Any]:
        """Append a human pass/fail label. Multiple labels per turn are allowed."""
        record = guard.annotation(request, ctx, req.model_dump())
        if not tracing_enabled():
            return {"status": "disabled"}
        from datetime import datetime

        if not record.get("ts"):
            record["ts"] = datetime.now(UTC).isoformat()
        append_annotation(record)
        return {"status": "ok", "turn_id": req.turn_id, "verdict": req.verdict}

    missing = undeclared_routes(app)
    if missing:  # DEP-19 at startup: a route without a declared policy never serves (fail closed)
        raise StartupConfigError(f"config_rejected: routes without a declared access policy: {', '.join(missing)}")
    return app


def run_api(cfg: CoordinatorConfig, *, host: str, port: int, cors_origins: list[str] | None = None) -> None:
    """Start the uvicorn server for the agent pipeline API.

    Behind the ``/fair2wise`` gateway (T24C) the trusted startup setting
    ``F2W_PUBLIC_PREFIX=/fair2wise`` gives the app ``root_path=/fair2wise/api``; routes stay
    rooted and the gateway is the only component that strips the prefix. Unset: no
    ``root_path``, as before.
    """
    import uvicorn

    from ..deployment.gateway import layout_from_env, uvicorn_options

    options = uvicorn_options(layout_from_env(os.environ))
    app = create_app(cfg, cors_origins=cors_origins)
    tracing.init(process="api")  # no-op unless F2W_OTEL_ENABLED
    install_tracing_middleware(app)  # request spans, only when tracing is on
    warn_if_exposed(app, host)  # AUD-16: :local beyond loopback serves raw traces to every caller
    uvicorn.run(app, host=host, port=port, **options)
