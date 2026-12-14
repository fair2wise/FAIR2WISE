#!/usr/bin/env python
"""KG-RAG API: Knowledge-Graph-augmented Retrieval-Augmented Generation for materials science.

Provides semantic/lexical retrieval over a JSON knowledge graph, LLM chat clients
(Ollama, CBORG), a FastAPI proxy for OpenWebUI, and an interactive CLI.
"""
from __future__ import annotations

from collections.abc import Iterator

if __name__ == "__main__" and not __package__:
    # Checkout script launch (`python3 app/modules/kg_rag_api.py ...`, documented in
    # README.md): re-run as the package module `app.modules.kg_rag_api` so its
    # relative imports resolve under one name. sys.path[0] is the script's own
    # directory (app/modules); replace it with the repo root instead of adding
    # app/ or app/modules to sys.path.
    from pathlib import Path as _Path
    import runpy as _runpy
    import sys as _sys

    _sys.path[0] = str(_Path(__file__).resolve().parents[2])
    _runpy.run_module("app.modules.kg_rag_api", run_name="__main__", alter_sys=True)
    raise SystemExit(0)

import argparse
import asyncio
from collections import defaultdict, deque
from collections.abc import Callable, Mapping, Sequence
import contextlib
import contextvars
from dataclasses import dataclass
import datetime
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import TYPE_CHECKING, Any, Protocol, cast
from urllib.parse import urlparse

import aiohttp
from colorama import Fore, Style
from colorama import init as colorama_init
import numpy as np
import openai
from rapidfuzz import fuzz
import requests

# The FastAPI proxy (``create_fastapi_app`` / ``run_fastapi``) needs the ``[api]`` extra; the retrieval code used by
# ``f2w.public.make_client`` (``fair2wise[agents]``) does not. FastAPI resolves the route annotations from this
# module's globals, so the names stay module-level and are ``None`` when the extra is absent.
try:
    from fastapi import Depends, FastAPI, Request
    from fastapi.responses import JSONResponse
except ImportError:  # optional [api] extra
    Depends = FastAPI = Request = JSONResponse = None  # type: ignore[assignment,misc]
try:
    import uvicorn
except ImportError:  # optional [api] extra
    uvicorn = None  # type: ignore[assignment]

# Skip heavy semantic-retrieval imports (faiss + sentence-transformers + torch,
# ~300 MB combined) when the operator has explicitly selected lexical retrieval.
# This keeps the process footprint small enough to survive macOS jetsam on
# memory-constrained hosts (e.g. when a VM or browser fleet is also running).
# The env var is read *before* this module's own CLI .env load below; the
# launchers load .env before importing this module, so the value is available
# by the time this module is imported.
_SEMANTIC_REQUESTED = os.environ.get("KG_RAG_RETRIEVAL_BACKEND", "").lower() not in ("lexical",)

if _SEMANTIC_REQUESTED:
    try:
        import faiss
    except ImportError:  # Optional semantic-retrieval dependency.
        faiss = None  # type: ignore[assignment]

    try:
        from sentence_transformers import SentenceTransformer
    except ImportError:  # Optional semantic-retrieval dependency.
        SentenceTransformer = None  # type: ignore[assignment,misc]

    try:
        import torch
    except ImportError:  # Optional semantic-retrieval dependency.
        torch = None  # type: ignore[assignment]
else:
    faiss = None  # type: ignore[assignment]
    SentenceTransformer = None  # type: ignore[assignment,misc]
    torch = None  # type: ignore[assignment]

from .cborg_errors import (  # noqa: E402 - module-level import placed after the optional-dependency / path setup above
    as_ip_not_authorized,
)
from .cborg_http import (  # noqa: E402 - module-level import placed after the optional-dependency / path setup above
    openai_http_kwargs,
    require_cborg_api_key,
)
from .cborg_limiter import (  # noqa: E402 - module-level import placed after the optional-dependency / path setup above
    async_slot,
)
from .cli_output import (  # noqa: E402 - module-level import placed after the optional-dependency / path setup above
    output,
)
from .contracts.json_types import JsonValue
from .literature.pdf_reader import (  # noqa: E402 - module-level import placed after the optional-dependency / path setup above
    open_pdf,
)
from .project_config import config_value  # noqa: E402 - after the optional semantic imports

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionMessageParam

    from .security.authorization import DeploymentSettings

if __name__ == "__main__":
    # CLI entry only (`python3 app/modules/kg_rag_api.py`, `python -m app.modules.kg_rag_api`):
    # load .env before the configuration below is read. Library imports never load .env.
    from .dotenv_entry import load_entrypoint_dotenv

    load_entrypoint_dotenv(__file__)


def _load_kg_deps() -> None:
    """Require the semantic-retrieval packages from the pixi default environment."""
    missing = []
    if faiss is None:
        missing.append("faiss-cpu")
    if SentenceTransformer is None:
        missing.append("sentence-transformers")
    if torch is None:
        missing.append("torch")
    if missing:
        raise RuntimeError(
            "Semantic retrieval requires the packages provided by the pixi default environment; missing: "
            + ", ".join(missing)
        )

# ───────────────────── optional noun-phrase extraction ─────────────────────
_NLTK_OK = False
word_tokenize: Any = None  # Any: optional NLTK callables, never bound in this module
pos_tag: Any = None
RegexpParser: Any = None


# ───────────────────── configuration ─────────────────────
LLM_BACKEND = os.environ.get("KG_RAG_BACKEND", "ollama").lower()
OLLAMA_MODEL = os.environ.get("KG_RAG_OLLAMA_MODEL", os.environ.get("KG_RAG_MODEL", "deepseek-r1:70b"))
OLLAMA_API_URL = os.environ.get("KG_RAG_OLLAMA_URL", "http://localhost:11434/api/chat")
CBORG_MODEL = os.environ.get("KG_RAG_CBORG_MODEL", os.environ.get("KG_RAG_MODEL", "lbl/cborg-chat"))
CBORG_BASE_URL = os.environ.get(
    "KG_RAG_CBORG_BASE_URL",
    os.environ.get("CBORG_BASE_URL", "https://api.cborg.lbl.gov"),
)
LLM_TEMPERATURE = float(os.environ.get("KG_RAG_TEMPERATURE", "0.4"))
LLM_TIMEOUT = int(os.environ.get("KG_RAG_LLM_TIMEOUT", "120"))
SHOW_BASELINE = bool(int(os.environ.get("KG_RAG_SHOW_BASELINE", "0")))
GRAPH_FILE = str(
    config_value(
        "kg_rag.retrieval.graph_file",
        "storage/kg/matkg_qwen3_235b_580papers.json",
    )
)
GRAPH_SOURCE = str(config_value("kg_rag.retrieval.graph_source", "json")).lower()
SPLASH_LINKS_URI = str(
    config_value("kg_rag.retrieval.splash_uri", "splash://localhost:8081")
)
SPLASH_LINKS_PAGE_SIZE = int(config_value("kg_rag.retrieval.splash_page_size", 1000))
PDF_DIR = os.environ.get("KG_RAG_PDF_DIR", "papers")

DEFAULT_K = int(os.environ.get("KG_RAG_TOPK", "12"))
EMBED_MODEL = os.environ.get("KG_RAG_EMBED_MODEL", "all-MiniLM-L6-v2")
DEFAULT_RETRIEVAL_BACKEND = (
    "semantic"
    if faiss is not None and SentenceTransformer is not None and torch is not None
    else "lexical"
)
RETRIEVAL_BACKEND = os.environ.get("KG_RAG_RETRIEVAL_BACKEND", DEFAULT_RETRIEVAL_BACKEND).lower()
USER_BATCH_OVERRIDE: str | None = os.environ.get("KG_RAG_BATCH")

PDF_SNIPPET_LEN = int(os.environ.get("KG_RAG_SNIP", "1_000"))
CONTEXT_CHAR_BUDGET = int(os.environ.get("KG_RAG_CTX_CHARS", "16_000"))
CTX_SOFT_LIMIT = int(CONTEXT_CHAR_BUDGET * 0.75)

FORCE_CPU = bool(os.environ.get("KG_RAG_FORCE_CPU"))
MAX_TEXT_CHARS = int(os.environ.get("KG_RAG_MAX_TEXT_CHARS", "1024"))

#  Retrieval & ranking
ENABLE_BFS = bool(int(os.environ.get("KG_RAG_ENABLE_BFS", "1")))
BFS_SEED_TOPK = int(os.environ.get("KG_RAG_BFS_TOPK", str(DEFAULT_K * 2)))
MAX_BFS_HOPS = int(os.environ.get("KG_RAG_MAX_HOPS", "1"))

STEPWISE = bool(int(os.environ.get("KG_RAG_STEPWISE", "1")))
STEPWISE_MAX_STEPS = int(os.environ.get("KG_RAG_STEPWISE_MAX_STEPS", "6"))

PRP_W_SEM, PRP_W_DEPTH, PRP_W_LEX, PRP_W_EVID = (
    0.8,
    0.6,
    0.6,
    0.3,
)

GENERIC_PENALTY = float(os.environ.get("KG_RAG_GENERIC_PENALTY", "0.8"))
CTX_VOLUME_TRIPLES = int(os.environ.get("KG_RAG_CONTEXT_VOLUME", "150"))
STRUCT_CTX = bool(int(os.environ.get("KG_RAG_STRUCT_CTX", "1")))
# Tokens / lexical scoring: shortest token that counts as a query term; name-match boost per token.
MIN_TOKEN_CHARS = 3
LEXICAL_NAME_HIT_BOOST = 0.5
# PRP score: evidence count is squashed with tanh(ct / SCALE); recency adds up to MAX_BONUS at
# age 0, decaying linearly to zero at DECAY_YEARS.
PRP_EVIDENCE_TANH_SCALE = 5.0
PRP_RECENCY_MAX_BONUS = 0.1
PRP_RECENCY_DECAY_YEARS = 10.0
# Weighted BFS edge weights: specific predicates vs *RELATED_TO (plus a fuzzy-similarity term).
RELATED_TO_PREDICATE_SUFFIX = "RELATED_TO"
BFS_EDGE_W_SPECIFIC = 1.5
BFS_EDGE_W_RELATED = 1.2
# Cap on CodeSnippet nodes kept by retrieve_nodes (each renders its full code body).
MAX_CODE_SNIPPETS = 6
# Category rendered when a node has none.
UNKNOWN_CATEGORY = "?"
# Semantic index build: encode batch sizes per device; FAISS IVF nlist floor and nprobe ceiling.
ENCODE_BATCH_CUDA = 16
ENCODE_BATCH_CPU = 32
FAISS_MIN_NLIST = 64
FAISS_MAX_NPROBE = 32
# splash-links GraphQL request timeout (seconds).
SPLASH_GRAPHQL_TIMEOUT_S = 30
# Extra seconds call_llm waits beyond LLM_TIMEOUT before giving up on the client.
LLM_TIMEOUT_GRACE_S = 5
# Hex characters of the sha256 digest that version a PDF snippet in ModelTurnSources.
SNIPPET_DIGEST_HEX_CHARS = 16

#  Misc
DEBUG = bool(int(os.environ.get("KG_RAG_DEBUG", "0")))
MAX_PDF_CACHE = int(os.environ.get("KG_RAG_PDF_CACHE", "256"))

# ───────────────────── logging ─────────────────────


class _Fmt(logging.Formatter):
    """Coloured log formatter using colorama."""

    # @annotate('_Fmt::format')
    def format(self, record: logging.LogRecord) -> str:
        """Format log record with cyan timestamp and magenta level."""
        t = Fore.CYAN + self.formatTime(record) + Style.RESET_ALL
        return f"{t} {Fore.MAGENTA}{record.levelname}{Style.RESET_ALL}: {record.getMessage()}"


_hdl = logging.StreamHandler(sys.stdout)
_hdl.setFormatter(_Fmt())
logger = logging.getLogger("kg_rag_ollama")
logger.addHandler(_hdl)
logger.setLevel(logging.DEBUG if DEBUG else logging.INFO)

#  Terminal colours
colorama_init(autoreset=True)


# ───────────────────── FastAPI proxy for OpenWebUI ─────────────────────

#: Default bind address of ``run_fastapi`` (AUD-03): loopback. ``KG_RAG_API_HOST`` or
#: ``--api-host`` widen it explicitly (for example ``0.0.0.0``), never by default.
DEFAULT_API_HOST = "127.0.0.1"
DEFAULT_API_PORT = 11435

#: PDF snippets ``KnowledgeGraph.build_context`` put into the prompt of the running model-API
#: turn, as ``(pdf name, snippet)``; ``None`` outside :func:`capture_pdf_snippets`.
_PDF_SNIPPETS: contextvars.ContextVar[list[tuple[str, str]] | None] = contextvars.ContextVar(
    "kg_rag_pdf_snippets", default=None)


@contextlib.contextmanager
def capture_pdf_snippets() -> Iterator[list[tuple[str, str]]]:
    """Collect the PDF snippets rendered into the prompt while the block runs (D19 sources)."""
    captured: list[tuple[str, str]] = []
    token = _PDF_SNIPPETS.set(captured)
    try:
        yield captured
    finally:
        _PDF_SNIPPETS.reset(token)


class ModelTurnSources:
    """PDF windows one model-API turn showed the model, as disclosure source regions (D19, O-D2).

    Each ``[PDF name]`` snippet that :meth:`KnowledgeGraph.build_context` rendered becomes one
    :class:`~app.modules.security.disclosure.SourceRef` (work = PDF file name, version = the
    snippet's digest). :meth:`read` is the ``(source_version, locator) -> text`` hook a
    ``QuoteVerifier`` calls inside a ``SourceAccessScope``; the projector then clips verbatim
    echoes beyond the 40% rule and verifies quotes against the retained window, exactly as the
    legacy UI chat routes do (``app/api/source_text.py``).
    """

    VERSION_PREFIX = "kg-rag-snippet"

    def __init__(self, snippets: Sequence[tuple[str, str]] = ()) -> None:
        self._text: dict[tuple[str, str], str] = {}
        for pdf, snippet in snippets:
            self.add(pdf, snippet)

    def add(self, pdf: str, snippet: str) -> None:
        """Keep one rendered snippet of ``pdf``."""
        text = str(snippet or "").strip()
        if not text:
            return
        name = Path(str(pdf)).name
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:SNIPPET_DIGEST_HEX_CHARS]
        self._text[(name, f"{self.VERSION_PREFIX}:sha256:{digest}")] = text

    def __bool__(self) -> bool:
        return bool(self._text)

    def refs(self) -> list[Any]:
        """One ``SourceRef`` per retained snippet."""
        from .contracts.evidence import SourceLocator
        from .security.disclosure import SourceRef

        return [SourceRef(name, version, SourceLocator(), f"[PDF: {name}]") for name, version in sorted(self._text)]

    def work_ids(self) -> list[str]:
        """PDF names the regions belong to (the grant's ``work_ids``)."""
        return sorted({name for name, _version in self._text})

    def read(self, source_version: str, locator: object) -> str | None:
        """Retained text of one region; only ever called by a ``QuoteVerifier`` under a grant."""
        for (_name, version), text in self._text.items():
            if version == source_version:
                return text
        return None


def create_fastapi_app(
    graph_file: str,
    backend: str = LLM_BACKEND,
    model: str | None = None,
    *,
    deployment: DeploymentSettings | None = None,
    startup_config: dict[str, str] | None = None,
    identity_port: object = None,
    credential_store: object = None,
    clock: Callable[[], Any] | None = None,
    gaps_dir: str | Path | None = None,
) -> FastAPI:
    """Create a FastAPI app that proxies chat requests through the KG-RAG pipeline.

    Access and disclosure (AUD-03, T28A): the six routes carry the ``ROUTE_POLICIES`` R20-R25
    through the server-built request context (``app.api.auth.request_context``, surface
    ``MODEL_API_SURFACE``): the local operator on ``:local``; a signed-in ALS user elsewhere
    (owner decision B7: browser-session sign-in through the UI API process, which mounts this app at
    ``/model-api``, ``app/api/main.py``; token sign-in for non-browser clients is D-T8). Both chat answers pass
    through ``DisclosureProjector.project_model_chat`` with the turn's PDF windows as source
    regions, so a model that echoes its prompt cannot return more than 40% of a window (O-D2).

    The chat client is created on the first chat turn, not here: the UI API process that mounts
    this app starts without a provider key, exactly as it does for its own routes.

    Args:
        graph_file: Path to the KG graph JSON file.
        backend: LLM backend to use ('ollama', 'cborg', or 'cborg-openai').
        model: Model name override; defaults to backend-specific env var.
        deployment: ``DeploymentSettings``; default built from ``startup_config``
            (``os.environ`` when ``None``, profile ``local`` when unset), as ``create_app``.
        startup_config: Startup configuration mapping, as for ``create_app``; used to build
            ``deployment`` when that is ``None``.
        identity_port: Identity port, as for ``create_app``; required with ``credential_store``
            on ALS profiles, otherwise startup is refused.
        credential_store: Credential store, as for ``create_app``; see ``identity_port``.
        clock: Current time for the access runtime (tests; shared with the UI API when mounted).
        gaps_dir: Directory for the missing-node gap reports; tracking is disabled when it is
            read-only.

    Returns:
        Configured FastAPI application with the ``/api/chat`` and ``/v1/chat/completions`` chat
        routes and the ``/api/tags``, ``/api/version``, ``/v1/models`` and ``/api/ps`` stubs.

    Raises:
        StartupConfigError: Refused startup configuration, or an undeclared route.
    """
    if FastAPI is None:
        raise RuntimeError("the KG-RAG FastAPI proxy needs the [api] extra (pip install 'fair2wise[api]')")
    from ..api.auth import AccessRuntime, install_access_control, request_context, undeclared_routes
    from ..api.legacy_ui import deployment_settings_from
    from .contracts.context import RequestContext
    from .security.authorization import MODEL_API_SURFACE, StartupConfigError
    from .security.content_access import ReadPurpose, SourceAccessAuthority, SourceAccessDenied, SourceKind
    from .security.disclosure import DisclosureProjector, QuoteVerifier, Viewer

    settings = deployment if deployment is not None else deployment_settings_from(startup_config)
    if not settings.is_local and (identity_port is None or credential_store is None):
        raise StartupConfigError("config_rejected: ALS profiles need identity_port and credential_store")
    app = FastAPI(title="KG-RAG Chat Proxy")
    runtime_kw: dict[str, Any] = {"identity_port": identity_port, "credential_store": credential_store,
                                  "surface": MODEL_API_SURFACE}
    if clock is not None:
        runtime_kw["clock"] = clock
    runtime = AccessRuntime(settings, **runtime_kw)
    install_access_control(app, runtime)
    projector = DisclosureProjector()
    source_authority = SourceAccessAuthority()

    kg = KnowledgeGraph(graph_file)
    clients: list[ChatClient] = []

    def _client() -> ChatClient:
        """The chat client, built on the first chat turn (startup never needs the provider key)."""
        if not clients:
            clients.append(make_chat_client(backend=backend, model=model))
        return clients[0]

    rag_c = Conversation(RAG_SYSTEM)
    gap_tracker = MissingNodeTracker(graph_file, out_dir=gaps_dir)  # disabled when the directory is read-only

    def _project(ctx: RequestContext, payload: dict[str, Any], sources: ModelTurnSources) -> JsonValue:
        """Project a chat body for ``ctx`` with the turn's PDF windows as verifiable source regions."""
        viewer = Viewer.from_context(ctx)
        refs = sources.refs()
        turn_projector, grant = projector, None
        if refs:
            try:
                grant = source_authority.issue(ctx, purpose=ReadPurpose.QUOTE_VERIFICATION,
                                               kinds=(SourceKind.PARSED_TEXT,), work_ids=sources.work_ids())
                verifier = QuoteVerifier(sources.read, source_authority.scope(ctx, grant))
                turn_projector = DisclosureProjector(budget=projector.budget, verifier=verifier,
                                                     ledger=projector.ledger, roots=projector.roots)
            except SourceAccessDenied as exc:
                logger.warning("model API quote verification grant refused: %s", exc.reason)
                refs = []
        try:
            return turn_projector.project_model_chat(payload, viewer, sources=refs)
        finally:
            if grant is not None:
                source_authority.revoke(grant)

    async def _answer_messages(messages: Sequence[dict[str, str]]) -> str:
        """Answer the last user message from *messages* using KG-RAG context."""
        q = messages[-1]["content"]

        infos = retrieve_nodes(q, kg)
        ctx = kg.build_context(
            infos,
            include_structured=STRUCT_CTX,
            char_budget=CTX_SOFT_LIMIT,
            hint_terms=_tokenize(q),
        )

        rag_prompt = build_rag_prompt(q, ctx)
        rag_resp = await _client().chat(rag_c.build(rag_prompt))

        missing: list[MissingNode] = []
        if all(ni.evidence_ct == 0 for ni in infos):
            missing.append(MissingNode(q, "unknown", "no evidence in KG", time.time()))
        for m in re.findall(r"\[Domain Knowledge\](.*?)\n", rag_resp):
            ent = m.strip() or "unspecified"
            missing.append(MissingNode(q, ent, "llm_fallback", time.time()))
        for mn in missing:
            gap_tracker.log(mn)

        return rag_resp

    @app.post("/api/chat", response_model=None)
    async def api_chat(req: Request, ctx: RequestContext = Depends(request_context)) -> JsonValue:
        """Handle incoming chat request: retrieve KG context, call LLM, return response."""
        body = await req.json()
        messages = body.get("messages", [])
        if not messages:
            return JSONResponse({"error": "No messages"}, status_code=400)

        with capture_pdf_snippets() as snippets:
            rag_resp = await _answer_messages(messages)

        return _project(ctx, {
            "model": _client().model,
            "message": {"role": "assistant", "content": rag_resp},
            "done": True,
        }, ModelTurnSources(snippets))

    @app.post("/v1/chat/completions", response_model=None)
    async def openai_chat_completions(req: Request, ctx: RequestContext = Depends(request_context)) -> JsonValue:
        """Handle OpenAI-compatible chat completions for Open WebUI."""
        body = await req.json()
        messages = body.get("messages", [])
        if not messages:
            return JSONResponse({"error": {"message": "No messages"}}, status_code=400)

        with capture_pdf_snippets() as snippets:
            rag_resp = await _answer_messages(messages)
        return _project(ctx, {
            "id": f"chatcmpl-{int(time.time() * 1000)}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": "kg-rag:latest",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": rag_resp},
                    "finish_reason": "stop",
                }
            ],
        }, ModelTurnSources(snippets))

    @app.get("/api/tags", response_model=None)
    async def list_models(ctx: RequestContext = Depends(request_context)) -> dict[str, Any]:
        """Return available model tags for OpenWebUI compatibility."""
        return {
            "models": [
                {"name": "kg-rag:latest", "model": "kg-rag:latest", "modified_at": "2025-09-17T00:00:00Z"}
            ]
        }

    @app.get("/api/version", response_model=None)
    async def ollama_version(ctx: RequestContext = Depends(request_context)) -> dict[str, str]:
        """Return a minimal Ollama-compatible version response."""
        return {"version": "0.1.0"}

    @app.get("/v1/models", response_model=None)
    async def openai_models(ctx: RequestContext = Depends(request_context)) -> dict[str, Any]:
        """Return OpenAI-compatible model list for Open WebUI."""
        return {
            "object": "list",
            "data": [
                {
                    "id": "kg-rag:latest",
                    "object": "model",
                    "created": 0,
                    "owned_by": "kg-rag",
                }
            ],
        }

    @app.get("/api/ps", response_model=None)
    async def list_processes(ctx: RequestContext = Depends(request_context)) -> dict[str, Any]:
        """Return running processes (stub for OpenWebUI compatibility)."""
        return {"processes": []}

    missing = undeclared_routes(app)
    if missing:
        raise StartupConfigError(f"config_rejected: routes without a declared access policy: {', '.join(missing)}")
    return app


def run_fastapi(graph_file: str, backend: str = LLM_BACKEND, model: str | None = None, *,
                host: str | None = None, port: int = DEFAULT_API_PORT) -> None:
    """Launch the FastAPI KG-RAG server (default ``127.0.0.1:11435``).

    Args:
        graph_file: Path to the KG graph JSON file.
        backend: LLM backend to use ('ollama', 'cborg', or 'cborg-openai').
        model: Model name override; defaults to backend-specific env var.
        host: Bind address. ``None`` reads ``KG_RAG_API_HOST`` and falls back to loopback
            (:data:`DEFAULT_API_HOST`); widening to the network is an explicit choice (AUD-03).
        port: TCP port.
    """
    bind = (host or os.environ.get("KG_RAG_API_HOST") or DEFAULT_API_HOST).strip() or DEFAULT_API_HOST
    if bind not in (DEFAULT_API_HOST, "localhost", "::1"):
        logger.warning("KG-RAG model API bound to %s: reachable from the network; on :local every caller is the "
                       "local operator", bind)
    app = create_fastapi_app(graph_file, backend=backend, model=model)
    uvicorn.run(app, host=bind, port=port)

# ───────────────────── Knowledge Gap Tracking ─────────────────────
# We can use this to log missing nodes for later curation


@dataclass
class MissingNode:
    """Record of an entity queried but not found in the KG."""

    query: str
    entity: str
    reason: str   # e.g., "no evidence in KG", "llm_fallback"
    timestamp: float


#: Default directory of the missing-node JSONL files (relative to the working directory).
DEFAULT_GAPS_DIR = Path("storage/knowledge_gaps")


class MissingNodeTracker:
    """Tracks entities queried but not found in the KG, persisted as JSONL.

    Args:
        kg_file: The KG file; its stem names the JSONL file.
        out_dir: Directory for the JSONL file (default :data:`DEFAULT_GAPS_DIR` under the working
            directory). When the directory cannot be created or written (for example the read-only
            application root of the images, found by the T24E container checks), the tracker is
            disabled: ``path`` is ``None``, ``log`` keeps nothing, and a warning is logged once.
    """

    def __init__(self, kg_file: str, out_dir: str | Path | None = None) -> None:
        """Initialize tracker with output path derived from KG filename."""
        kg_name = Path(kg_file).stem
        directory = Path(out_dir) if out_dir is not None else DEFAULT_GAPS_DIR
        self.path: Path | None = directory / f"missing_nodes_{kg_name}.jsonl"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            if not self.path.exists():
                self.path.touch()
        except OSError as exc:
            logger.warning("missing-node tracking disabled: %s is not writable (%s)", directory, type(exc).__name__)
            self.path = None

    @property
    def enabled(self) -> bool:
        """Whether records are written."""
        return self.path is not None

    def log(self, node: MissingNode) -> None:
        """Append a missing node record as JSONL (no-op when the tracker is disabled)."""
        if self.path is None:
            return
        rec = {
            "query": node.query,
            "entity": node.entity,
            "reason": node.reason,
            "timestamp": node.timestamp,
        }
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        logger.info(
            Fore.RED + f"[GapTracker] Logged missing node: {node.entity} ({node.reason})" + Style.RESET_ALL
        )


# ───────────────────── helpers ─────────────────────
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[mK]")
GENERIC_PAT = re.compile(r"(generic|material|property|parameter|technique|process|device)s?$", re.I)


# @annotate('_strip_ansi')
def _strip_ansi(text: str) -> str:
    """Remove ANSI escape codes from text."""
    return ANSI_RE.sub("", text)


# @annotate('_tokenize')
def _tokenize(text: str) -> list[str]:
    """Split text into lowercase alphanumeric tokens."""
    return re.findall(r"[A-Za-z0-9]+", text.lower())


# @annotate('_noun_phrases')
def _noun_phrases(text: str) -> list[str]:
    """Extract noun phrases via NLTK chunking, or return text as-is if NLTK unavailable."""
    if not _NLTK_OK:
        return [text] if text.strip() else []
    toks = word_tokenize(text)
    tags = pos_tag(toks)
    grammar = "NP: {<DT>?<JJ.*>*<NN.*>+}"
    tree = RegexpParser(grammar).parse(tags)
    out: list[str] = []
    for subtree in tree.subtrees(lambda t: t.label() == "NP"):
        phrase = " ".join(w for w, _ in subtree.leaves()).strip()
        if phrase:
            out.append(phrase)
    return out or [text]


# @annotate('extract_query_entities')
def extract_query_entities(q: str) -> list[str]:
    """Return deduplicated noun phrases + tokens of at least ``MIN_TOKEN_CHARS`` characters."""
    ents: list[str] = []
    ents.extend([np for np in _noun_phrases(q) if len(np) >= MIN_TOKEN_CHARS])
    ents.extend([tok for tok in _tokenize(q) if len(tok) >= MIN_TOKEN_CHARS])
    seen: set[str] = set()
    uniq: list[str] = []
    for e in ents:
        k = e.lower()
        if k in seen:
            continue
        seen.add(k)
        uniq.append(e)
    return uniq


# @annotate('auto_device')
def auto_device() -> str:
    """Return 'cuda' if available and not forced to CPU, otherwise 'cpu'.

    Device selection only needs torch. The full semantic stack from
    the pixi default environment (faiss, sentence-transformers) is required
    later, when a semantic index is actually built.
    """
    if FORCE_CPU or torch is None:
        return "cpu"
    if torch.cuda.is_available():
        return "cuda"
    return "cpu"


# @annotate('cuda_warmup')
def cuda_warmup(device: str) -> None:
    """Warm up CUDA with a dummy matmul to avoid cold-start latency on first query."""
    if torch is None or not device.startswith("cuda"):
        return
    if torch.cuda.is_available():
        try:
            torch.cuda.set_device(0)
            torch.cuda.init()  # type: ignore[no-untyped-call]  # torch.cuda.init is untyped upstream
            a = torch.empty((4096, 4096), device=device).normal_()
            _ = a @ a.t()
        except Exception as exc:  # pragma: no cover
            logger.warning("CUDA warm-up failed: %s", exc)


# @annotate('snippet_text')
def snippet_text(txt: str, length: int, hints: Sequence[str] | None) -> str:
    """Extract a snippet of ``length`` chars starting a quarter-length before the first hint hit.

    Without hints (or when none occurs) the snippet is the start of the text.
    """
    if not txt or length <= 0:
        return ""
    if len(txt) <= length:
        return txt
    if hints:
        low = txt.lower()
        hits = [low.find(h.lower()) for h in hints if low.find(h.lower()) != -1]
        if hits:
            i = min(hits)
            start = max(i - length // 4, 0)
            return txt[start: start + length]
    return txt[:length]


def format_domain_features(features: object, *, multiline: bool = False) -> str:
    """Format schema-driven CodeSnippet domain features for search and context."""
    if not isinstance(features, list):
        return ""
    parts: list[str] = []
    for feature in features:
        if not isinstance(feature, dict):
            continue
        name = str(feature.get("feature_name") or "").strip()
        value = str(feature.get("feature_value") or "").strip()
        if not name or not value:
            continue
        units = str(feature.get("feature_units") or "").strip()
        source = str(feature.get("feature_source_text") or "").strip()
        rendered = f"{name}: {value}"
        if units:
            rendered = f"{rendered} {units}"
        if source and multiline:
            rendered = f"{rendered} ({source})"
        parts.append(rendered)
    if multiline:
        return "\n".join(f"- {part}" for part in parts)
    return " ".join(parts)


def _as_source_metadata(raw: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Return source_paper -> metadata map from supported graph shapes."""
    meta = raw.get("source_metadata") or {}
    if not isinstance(meta, dict):
        meta = {}
    out: dict[str, dict[str, Any]] = {}
    for source, values in meta.items():
        if isinstance(values, dict):
            out[str(source)] = values
    if out:
        return out
    for pub in raw.get("publications") or []:
        if not isinstance(pub, dict):
            continue
        source = str(pub.get("source_paper") or "").strip()
        if source:
            out[source] = {k: v for k, v in pub.items() if k != "source_paper"}
    return out


def _as_publications(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Return embedded publication records from new or legacy graph shapes."""
    publications: list[dict[str, Any]] = []
    for pub in raw.get("publications") or []:
        if isinstance(pub, dict):
            source = str(pub.get("source_paper") or "").strip()
            clean = {k: v for k, v in pub.items() if v not in (None, "", [])}
            if source and clean:
                publications.append({"source_paper": source, **{k: v for k, v in clean.items() if k != "source_paper"}})
    if publications:
        return publications

    source_meta = _as_source_metadata(raw)
    if source_meta:
        return [{"source_paper": source, **meta} for source, meta in source_meta.items()]

    source_papers = _unique_sources(raw.get("source_papers") or [], limit=2)
    if len(source_papers) <= 1:
        fields = (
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
        clean = {field: raw.get(field) for field in fields if raw.get(field) not in (None, "", [])}
        if clean or source_papers:
            source = source_papers[0] if source_papers else str(raw.get("source_paper") or "")
            return [{"source_paper": source, **clean} if source else clean]
    return []


def _unique_sources(sources: Sequence[Any], limit: int = 3) -> list[str]:
    """Return first unique non-empty source strings."""
    out: list[str] = []
    seen: set[str] = set()
    for source in sources:
        text = str(source).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
        if len(out) >= limit:
            break
    return out


def _format_source_metadata(source: str, meta: dict[str, Any]) -> str:
    """Render one source-scoped provenance line."""
    parts = [source]
    field_labels = (
        ("paper_title", "title"),
        ("publication_year", "year"),
        ("doi", "doi"),
        ("authors", "authors"),
        ("journal", "journal"),
    )
    for field, label in field_labels:
        value = meta.get(field)
        if not value:
            continue
        if isinstance(value, list):
            value = ", ".join(str(v) for v in value if v)
        parts.append(f"{label}={value}")
    return "; ".join(parts)


def _splash_base_url(uri: str) -> str:
    """Normalize splash://, http://, or https:// URI to HTTP base URL; ``ValueError`` otherwise."""
    parsed = urlparse(uri)
    if parsed.scheme == "splash":
        return f"http://{parsed.netloc}".rstrip("/")
    if parsed.scheme in ("http", "https"):
        return f"{parsed.scheme}://{parsed.netloc}".rstrip("/")
    raise ValueError(f"Unsupported splash-links URI scheme {parsed.scheme!r}")


def _splash_graphql(uri: str, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
    """Execute one splash-links GraphQL request and return its ``data`` payload.

    Raises ``requests.HTTPError`` on a non-2xx reply and ``RuntimeError`` when the body
    carries GraphQL ``errors``.
    """
    url = f"{_splash_base_url(uri)}/splash_links/graphql"
    resp = requests.post(
        url,
        json={"query": query, "variables": variables or {}},
        timeout=SPLASH_GRAPHQL_TIMEOUT_S,
    )
    resp.raise_for_status()
    body = resp.json()
    if body.get("errors"):
        raise RuntimeError(f"splash-links GraphQL error: {body['errors']}")
    return cast(dict[str, Any], body["data"])


_SPLASH_ENTITIES_QUERY = """
query Entities($limit: Int, $offset: Int) {
  entities(limit: $limit, offset: $offset) {
    id
    entityType
    name
    uri
    properties
  }
}
"""

_SPLASH_LINKS_QUERY = """
query Links($limit: Int, $offset: Int) {
  links(limit: $limit, offset: $offset) {
    id
    subjectId
    predicate
    objectId
    properties
  }
}
"""


def _splash_node_id(entity: dict[str, Any]) -> str:
    """Stable node id from Splash URI, matkg_id property, or GraphQL entity id."""
    props = entity.get("properties") or {}
    return cast(str, entity.get("uri") or props.get("matkg_id") or entity["id"])


def _splash_entity_to_node(entity: dict[str, Any]) -> dict[str, Any]:
    """Convert splash-links Entity GraphQL record to MatKG node dict."""
    props = dict(entity.get("properties") or {})
    node_id = _splash_node_id(entity)
    node = {
        **props,
        "id": node_id,
        "name": entity.get("name") or node_id,
        "category": entity.get("entityType") or props.get("category", "Thing"),
    }
    if "description" not in node:
        node["description"] = ""
    return node


def _load_splash_links_graph(
    uri: str,
    page_size: int = SPLASH_LINKS_PAGE_SIZE,
) -> dict[str, list[dict[str, Any]]]:
    """Load all splash-links entities and links into MatKG-shaped data."""
    entities: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []

    offset = 0
    while True:
        data = _splash_graphql(uri, _SPLASH_ENTITIES_QUERY, {"limit": page_size, "offset": offset})
        batch = data.get("entities", [])
        entities.extend(batch)
        if len(batch) < page_size:
            break
        offset += page_size

    offset = 0
    while True:
        data = _splash_graphql(uri, _SPLASH_LINKS_QUERY, {"limit": page_size, "offset": offset})
        batch = data.get("links", [])
        links.extend(batch)
        if len(batch) < page_size:
            break
        offset += page_size

    uuid_to_node_id = {entity["id"]: _splash_node_id(entity) for entity in entities}
    nodes = [_splash_entity_to_node(entity) for entity in entities]
    associations: list[dict[str, Any]] = []
    for link in links:
        subject = uuid_to_node_id.get(link.get("subjectId"))
        obj = uuid_to_node_id.get(link.get("objectId"))
        if not subject or not obj:
            continue
        props = link.get("properties") or {}
        associations.append({
            "subject": subject,
            "predicate": link.get("predicate", "rel:related_to"),
            "object": obj,
            "has_evidence": props.get("has_evidence"),
        })
    return {"things": nodes, "associations": associations}


# ───────────────────── dataclasses ─────────────────────
@dataclass(slots=True)
class NodeScore:
    """A KG node with a retrieval score and BFS depth."""

    id: str
    score: float
    depth: int = 0


@dataclass(slots=True)
class NodeInfo:
    """Enriched node info with semantic, graph, and lexical scores for PRP ranking."""

    id: str
    name: str
    category: str
    description: str
    score_sem: float
    score_graph: float
    depth: int
    lexical_overlap: float
    evidence_ct: int
    publication_year: int | None = None

    @property
    # @annotate('NodeInfo::score_prp')
    def score_prp(self) -> float:
        """Compute composite PRP score blending semantic, graph, lexical, evidence, and recency."""
        depth_fac = 1.0 / (1.0 + self.depth)
        evid = math.tanh(self.evidence_ct / PRP_EVIDENCE_TANH_SCALE)
        # Recency boost: up to PRP_RECENCY_MAX_BONUS for a paper from the current year, decaying
        # linearly to 0 over PRP_RECENCY_DECAY_YEARS (no plateau). No penalty for missing year.
        recency = 0.0
        if self.publication_year:
            current_year = datetime.datetime.now(datetime.UTC).year
            age = max(0, current_year - self.publication_year)
            recency = max(0.0, PRP_RECENCY_MAX_BONUS * (1.0 - age / PRP_RECENCY_DECAY_YEARS))
        return (
            PRP_W_SEM * self.score_sem
            + PRP_W_DEPTH * depth_fac * self.score_graph
            + PRP_W_LEX * self.lexical_overlap
            + PRP_W_EVID * evid
            + recency
        )


# ───────────────────── PDF cache ─────────────────────
from functools import (  # noqa: E402 - module-level import placed after the optional-dependency / path setup above
    lru_cache,
)


@lru_cache(maxsize=MAX_PDF_CACHE)
# @annotate('load_pdf_text')
def load_pdf_text(path: str) -> str:
    """Load and cache full text from a PDF file. Returns empty string if file missing or unreadable."""
    if not Path(path).exists():
        logger.debug("PDF missing, skipping evidence lookup: %s", path)
        return ""
    try:
        doc = open_pdf(path)
    except Exception as exc:  # pragma: no cover
        logger.debug("PDF open failed %s - %s", path, exc)
        return ""
    try:
        txt = "".join(pg.get_text() for pg in doc)
    finally:
        doc.close()
    return txt


# ───────────────────── KnowledgeGraph ─────────────────────
def _node_aliases(node: Mapping[str, Any]) -> list[str]:
    """The ``aliases`` of a node record as strings (empty for a node without any)."""
    raw = node.get("aliases")
    return [str(a) for a in raw if str(a).strip()] if isinstance(raw, list) else []


class KnowledgeGraph:
    """In-memory knowledge graph with lexical and semantic search over nodes."""

    # @annotate('KnowledgeGraph::__init__')
    def __init__(
        self,
        graph_file: str,
        embed_model: str = EMBED_MODEL,
        graph_source: str | None = None,
        retrieval_backend: str | None = None,
    ) -> None:
        """Load KG from configured source, build adjacency index, and initialize retrieval backend.

        ``retrieval_backend`` (``"lexical"`` or ``"semantic"``) overrides the process default
        (:data:`RETRIEVAL_BACKEND`) for this graph only.
        """
        logger.info(Fore.YELLOW + "Loading KG..." + Style.RESET_ALL)
        source = (graph_source or GRAPH_SOURCE).lower()
        self.graph_source_requested = source
        self.graph_source_used = source
        if source == "json":
            with Path(graph_file).open("r") as fh:
                data = json.load(fh)
        elif source in {"splash", "splash_links", "splash-links"}:
            logger.info("Loading KG from splash-links at %s...", SPLASH_LINKS_URI)
            try:
                data = _load_splash_links_graph(SPLASH_LINKS_URI)
            except Exception as exc:
                self.graph_source_used = "json_fallback"
                logger.warning(
                    Fore.RED
                    + "splash-links unreachable (%s) — falling back to JSON: %s"
                    + Style.RESET_ALL,
                    exc,
                    graph_file,
                )
                with Path(graph_file).open("r") as fh:
                    data = json.load(fh)
        else:
            raise ValueError(f"Unknown KG_RAG_GRAPH_SOURCE: {source}")
        # Support both old format (things/associations) and new format (nodes/edges).
        _raw_nodes = data.get("things") or data.get("nodes") or []
        _raw_edges = data.get("associations") or data.get("edges") or []
        self.nodes: dict[str, dict[str, Any]] = {
            n["id"]: n for n in _raw_nodes if isinstance(n, dict) and n.get("id")
        }
        self.out_edges: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for e in _raw_edges:
            self.out_edges[e["subject"]].append(e)

        self._canon_to_id: dict[str, str] = {}
        for nid, n in self.nodes.items():
            canon = re.sub(r"[^a-z0-9]", "", n.get("name", "").lower())
            self._canon_to_id.setdefault(canon, nid)
        for nid, n in self.nodes.items():   # an alias (common name, abbreviation, synonym) resolves like the name; a name wins
            for alias in _node_aliases(n):
                self._canon_to_id.setdefault(re.sub(r"[^a-z0-9]", "", alias.lower()), nid)

        texts, self.ids = [], []
        for nid, n in self.nodes.items():
            src = " ".join(n.get("source_papers") or [])
            title = n.get("paper_title") or ""
            publication_text = " ".join(
                " ".join(
                    str(pub.get(field) or "")
                    for field in ("source_paper", "paper_title", "doi", "journal")
                )
                for pub in _as_publications(n)
            )
            domain_features = format_domain_features(n.get("domain_features"))
            code_bits = " ".join(
                str(n.get(field) or "")
                for field in ("function_name", "code_domain", "code_description", "code_language")
            )
            txt = (
                f"{n.get('name','')} {' '.join(_node_aliases(n))} {n.get('description','')} {src} {title} {publication_text} "
                f"{code_bits} {domain_features}"
            ).strip()[:MAX_TEXT_CHARS]
            texts.append(txt)
            self.ids.append(nid)

        self.retrieval_backend = (retrieval_backend or RETRIEVAL_BACKEND).lower()
        self._lexical_docs = [set(_tokenize(txt)) for txt in texts]
        if self.retrieval_backend == "semantic":
            if texts:
                self._build_semantic_index(texts, embed_model)
            else:
                logger.warning("KG has no nodes; semantic retrieval will return no hits.")
                self.embed_model: SentenceTransformer | None = None
                self.index: Any = None  # Any: faiss CPU/GPU index variants are untyped
                self.id_map = np.asarray([], dtype=object)
        elif self.retrieval_backend != "lexical":
            raise ValueError(f"Unknown KG_RAG_RETRIEVAL_BACKEND: {self.retrieval_backend}")

        self._cache: dict[tuple[str, int], list[NodeScore]] = {}
        logger.info(
            Fore.GREEN
            + f"KG ready ({len(self.ids)} nodes, retrieval={self.retrieval_backend})."
            + Style.RESET_ALL
        )

    def _build_semantic_index(self, texts: Sequence[str], embed_model: str) -> None:
        """Encode node texts with SentenceTransformer and build a FAISS IVF-Flat index."""
        _load_kg_deps()
        device = auto_device()
        cuda_warmup(device)
        logger.info("Loading embedding model %s on %s...", embed_model, device)
        self.embed_model = SentenceTransformer(embed_model, device=device)

        try:
            _ = self.embed_model.encode(
                ["_smoke_"],
                normalize_embeddings=True,
                show_progress_bar=False,
            )
        except Exception as exc:
            logger.error("Initial encode failed on %s (%s) - switching to CPU", device, exc)
            self.embed_model = SentenceTransformer(embed_model, device="cpu")
            device = "cpu"

        self.batch_size = int(USER_BATCH_OVERRIDE or (ENCODE_BATCH_CUDA if device == "cuda" else ENCODE_BATCH_CPU))
        logger.info("Encode batch size = %d", self.batch_size)
        logger.info("Encoding %d nodes (≤%d chars)...", len(texts), MAX_TEXT_CHARS)
        embs: list[np.ndarray] = []
        for i in range(0, len(texts), self.batch_size):
            chunk = texts[i: i + self.batch_size]
            try:
                vecs = self.embed_model.encode(
                    chunk,
                    convert_to_numpy=True,
                    normalize_embeddings=True,
                    show_progress_bar=False,
                )
            except Exception as exc:
                if device == "cuda":
                    logger.error("GPU encode failed (%s) → retry CPU...", exc)
                    self.embed_model = SentenceTransformer(embed_model, device="cpu")
                    vecs = self.embed_model.encode(
                        chunk,
                        convert_to_numpy=True,
                        normalize_embeddings=True,
                        show_progress_bar=False,
                    )
                else:
                    raise
            embs.append(vecs)
        self._emb = np.vstack(embs).astype("float32")
        self._build_faiss_index(self._emb)
        self.id_map = np.asarray(self.ids)

    #  FAISS index ----------------------------------------------------------
    # @annotate('KnowledgeGraph::_build_faiss_index')
    def _build_faiss_index(self, emb: np.ndarray) -> None:
        """Build a FAISS IVF-Flat (or FlatIP) index from embedding matrix, with GPU fallback."""
        dim, N = emb.shape[1], emb.shape[0]
        nlist = max(FAISS_MIN_NLIST, int(np.sqrt(N) * 2))
        logger.info("Building IVF-Flat: dim=%d nlist=%d vectors=%d", dim, nlist, N)
        cpu_index = faiss.index_factory(dim, f"IVF{nlist},Flat", faiss.METRIC_INNER_PRODUCT)
        use_gpu = (not FORCE_CPU) and faiss.get_num_gpus() > 0
        if use_gpu:
            res = faiss.StandardGpuResources()
            try:
                self.index = faiss.index_cpu_to_gpu(res, 0, cpu_index)
                try:
                    self.index.train(emb)
                except faiss.FaissException:  # type: ignore[attr-defined]  # missing from faiss stubs
                    self.index = faiss.GpuIndexFlatIP(res, dim)
                self.index.add(emb)
                self.index.nprobe = min(FAISS_MAX_NPROBE, nlist // 4)
                return
            except Exception as exc:
                logger.error("GPU FAISS build failed (%s) → CPU.", exc)
        try:
            cpu_index.train(emb)
        except faiss.FaissException:  # type: ignore[attr-defined]  # missing from faiss stubs
            cpu_index = faiss.IndexFlatIP(dim)
        cpu_index.add(emb)
        self.index = cpu_index
        if hasattr(self.index, "nprobe"):
            self.index.nprobe = min(FAISS_MAX_NPROBE, nlist // 4)

    #  Semantic search ------------------------------------------------------
    # @annotate('KnowledgeGraph::_norm')
    def _norm(self, d: np.ndarray) -> np.ndarray:
        """Normalize inner-product distances from [-1,1] to [0,1]."""
        return np.clip((d + 1.0) * 0.5, 0.0, 1.0)

    def _semantic_search(self, q: str, topk: int) -> list[NodeScore]:
        """Search nodes by embedding similarity using FAISS."""
        key = (q, topk)
        if key in self._cache:
            return self._cache[key]
        if not self.ids or self.index is None or self.embed_model is None:
            self._cache[key] = []
            return []
        q_vec = self.embed_model.encode([q], convert_to_numpy=True, normalize_embeddings=True)
        dists, idx = self.index.search(q_vec.astype("float32"), topk)
        hits = [
            NodeScore(self.id_map[i], float(s), depth=0)
            for i, s in zip(idx[0], self._norm(dists[0]))
        ]
        #  canonical de-dup
        seen: set[str] = set()
        uniq: list[NodeScore] = []
        for h in hits:
            canon = re.sub(r"[^a-z0-9]", "", self.nodes[h.id].get("name", "").lower())
            if canon in seen:
                continue
            seen.add(canon)
            uniq.append(h)
        self._cache[key] = uniq
        return uniq

    def _lexical_search(self, q: str, topk: int) -> list[NodeScore]:
        """Search nodes by query-token overlap (fraction of query terms present, name hits boosted, capped at 1).

        Empty query-term sets return ``[]`` without caching.
        """
        key = (q, topk)
        if key in self._cache:
            return self._cache[key]
        qt = set(t for t in _tokenize(q) if len(t) >= MIN_TOKEN_CHARS)
        if not qt:
            return []
        hits: list[NodeScore] = []
        for nid, toks in zip(self.ids, self._lexical_docs):
            overlap = len(qt & toks)
            if overlap == 0:
                continue
            name_tokens = set(_tokenize(self.nodes[nid].get("name", "")))
            name_hit = len(qt & name_tokens)
            score = (overlap / max(1, len(qt))) + (LEXICAL_NAME_HIT_BOOST * name_hit)
            hits.append(NodeScore(nid, min(score, 1.0), depth=0))
        hits.sort(key=lambda h: h.score, reverse=True)
        self._cache[key] = hits[:topk]
        return self._cache[key]

    # @annotate('KnowledgeGraph::semantic_search')
    def semantic_search(self, q: str, topk: int = DEFAULT_K * 2) -> list[NodeScore]:
        """Dispatch to semantic or lexical search based on configured retrieval backend."""
        if self.retrieval_backend == "semantic":
            return self._semantic_search(q, topk)
        return self._lexical_search(q, topk)

    #  Weighted BFS ---------------------------------------------------------
    # @annotate('KnowledgeGraph::weighted_bfs')
    def neighborhood(self, seeds: Sequence[NodeScore], hops: int) -> list[NodeScore]:
        """BFS neighborhood around seed nodes (graph.neighborhood contract)."""
        return self.weighted_bfs(seeds, hops=hops)

    def weighted_bfs(self, seeds: Sequence[NodeScore], hops: int) -> list[NodeScore]:
        """Expand seed nodes via weighted breadth-first search over KG edges."""
        if not seeds:
            return []
        visited: dict[str, float] = {}
        depths: dict[str, int] = {}
        dq: deque[tuple[str, float, int]] = deque((s.id, s.score, 0) for s in seeds)
        while dq:
            nid, score, depth = dq.popleft()
            if depth > hops:
                continue
            if score <= visited.get(nid, 0.0):
                continue
            visited[nid] = score
            depths[nid] = depth
            for e in self.out_edges.get(nid, []):
                nbr = e["object"]
                pred = e["predicate"]
                edge_w = (BFS_EDGE_W_SPECIFIC if not pred.endswith(RELATED_TO_PREDICATE_SUFFIX)
                          else BFS_EDGE_W_RELATED)
                edge_w += fuzz.partial_ratio(pred, RELATED_TO_PREDICATE_SUFFIX) / 100.0
                if GENERIC_PAT.search(self.nodes.get(nbr, {}).get("name", "")):
                    edge_w *= GENERIC_PENALTY
                nxt_score = score * edge_w / (depth + 1.0)
                if nxt_score > visited.get(nbr, 0.0):
                    dq.append((nbr, nxt_score, depth + 1))
        return sorted(
            (NodeScore(nid, sc, depth=depths[nid]) for nid, sc in visited.items()),
            key=lambda x: x.score,
            reverse=True,
        )

    #  NodeInfo build -------------------------------------------------------
    # @annotate('KnowledgeGraph::build_nodeinfo')
    def build_nodeinfo(
        self, sem: Sequence[NodeScore], graph: Sequence[NodeScore], q_tokens: Sequence[str]
    ) -> list[NodeInfo]:
        """Merge semantic and graph scores into ranked NodeInfo objects with lexical overlap."""
        qt = [t.lower() for t in q_tokens if t]
        gmap, smap = {n.id: n for n in graph}, {n.id: n for n in sem}
        ids = set(gmap) | set(smap)
        out: list[NodeInfo] = []
        for nid in ids:
            raw = self.nodes[nid]
            name = raw.get("name", nid)
            desc = raw.get("description", "")
            txt_low = f"{name} {' '.join(_node_aliases(raw))} {desc}".lower()
            hit = sum(1 for t in qt if t in txt_low)
            lex = math.sqrt(hit) / max(1, len(qt))
            evid = (
                len(raw.get("source_papers", []))
                + len(raw.get("publications", []) or [])
                + len(self.out_edges.get(nid, []))
            )
            sem_sc = smap.get(nid, NodeScore(nid, 0.0)).score
            g_sc = gmap.get(nid, NodeScore(nid, 0.0)).score
            depth = gmap.get(nid, NodeScore(nid, 0, 0)).depth
            if GENERIC_PAT.search(name):
                sem_sc *= GENERIC_PENALTY
                g_sc *= GENERIC_PENALTY
            out.append(
                NodeInfo(
                    id=nid,
                    name=name,
                    category=raw.get("category", UNKNOWN_CATEGORY),
                    description=desc,
                    score_sem=sem_sc,
                    score_graph=g_sc,
                    depth=depth,
                    lexical_overlap=lex,
                    evidence_ct=evid,
                    publication_year=raw.get("publication_year"),
                )
            )
        return out

    #  Context assembly -----------------------------------------------------
    # @annotate('KnowledgeGraph::build_context')
    def build_context(
        self,
        nodes: Sequence[NodeInfo],
        include_structured: bool,
        char_budget: int,
        hint_terms: Sequence[str] | None,
        include_pdf_snippets: bool = True,
    ) -> str:
        """Assemble retrieved context string from ranked nodes for LLM prompt injection.

        Args:
            nodes: Ranked NodeInfo objects to render. CodeSnippet nodes without code are skipped.
            include_structured: Whether to prepend structured KG triples (at most
                ``CTX_VOLUME_TRIPLES``).
            char_budget: Soft character budget: sections are appended until the running total
                (triples included) reaches it, so the result may exceed it by one section.
            hint_terms: Query tokens used to position PDF snippet extraction.
            include_pdf_snippets: Whether to include PDF snippets for the nodes' source papers.
                Rendered snippets are also appended to the active :func:`capture_pdf_snippets`
                list, if any.

        Returns:
            Formatted context string (ANSI codes stripped) with structured facts, node metadata,
            publication provenance, code blocks, PDF snippets and relations.
        """
        parts: list[str] = []
        chars = 0
        rendered_ids = {ni.id for ni in nodes}

        if include_structured:
            triples: list[str] = []
            for ni in nodes:
                for e in self.out_edges.get(ni.id, []):
                    tgt_id = e["object"]
                    if tgt_id not in rendered_ids:
                        continue
                    tgt = self.nodes.get(tgt_id, {})
                    triples.append(
                        f"({ni.name}) -[{e['predicate'].split(':')[-1]}]-> ({tgt.get('name', tgt_id)})"
                    )
                    if len(triples) >= CTX_VOLUME_TRIPLES:
                        break
                if len(triples) >= CTX_VOLUME_TRIPLES:
                    break
            blk = "Structured_KG_Facts:\n" + "\n".join(triples)
            parts.append(blk)
            chars += len(blk)

        for ni in nodes:
            nid = getattr(ni, "id", None)
            if not nid or nid not in self.nodes:
                continue
            raw = self.nodes[nid]
            name = getattr(ni, "name", None) or raw.get("name", nid)
            category = getattr(ni, "category", None) or raw.get("category", UNKNOWN_CATEGORY)
            score = float(getattr(ni, "score_prp", 0.0) or 0.0)
            desc = getattr(ni, "description", None)
            if desc is None:
                desc = raw.get("description", "") or ""
            lines = [
                f"## {name} ({category})",
                f"Combined_Score: {score:.3f}",
            ]
            if desc:
                lines.append(f"Description: {desc}")
            if raw.get("formula"):
                lines.append(f"Formula: {raw['formula']}")
            source_papers = _unique_sources(raw.get("source_papers") or [])
            if source_papers:
                lines.append(f"Source_Papers: {', '.join(source_papers)}")
            source_meta = _as_source_metadata(raw)
            publications = _as_publications(raw)
            if publications:
                pub_by_source = {
                    str(pub.get("source_paper") or ""): pub
                    for pub in publications
                    if isinstance(pub, dict)
                }
                ordered_sources = source_papers or _unique_sources(list(pub_by_source))
                meta_lines = []
                for source in ordered_sources:
                    pub = pub_by_source.get(source)
                    if pub:
                        meta_lines.append(f"- {_format_source_metadata(source, pub)}")
                if not meta_lines:
                    for pub in publications:
                        source = str(pub.get("source_paper") or "").strip()
                        if source:
                            meta_lines.append(f"- {_format_source_metadata(source, pub)}")
                if meta_lines:
                    lines.append("Publications:")
                    lines.extend(meta_lines)
                if not raw.get("publications") and not raw.get("source_metadata") and len(source_papers) <= 1:
                    if raw.get("paper_title"):
                        lines.append(f"Paper_Title: {raw['paper_title']}")
                    if raw.get("publication_year"):
                        lines.append(f"Publication_Year: {raw['publication_year']}")
                    if raw.get("doi"):
                        lines.append(f"DOI: {raw['doi']}")
                    if raw.get("authors"):
                        lines.append(f"Authors: {', '.join(raw['authors'])}")
                    if raw.get("journal"):
                        lines.append(f"Journal: {raw['journal']}")
            elif len(source_papers) <= 1:
                # Legacy graph shape with no per-source metadata: scalar
                # publication provenance is unambiguous ONLY when the node has
                # at most one source paper. With multiple sources we cannot tell
                # which paper the scalar fields describe, so attaching them would
                # smear one paper's metadata onto every source (e.g. stamping
                # XRAY1's authors/DOI onto a PYFAI_DOCS.pdf entry). Blank beats
                # misattributed provenance, so we suppress the scalar fields.
                if raw.get("paper_title"):
                    lines.append(f"Paper_Title: {raw['paper_title']}")
                if raw.get("publication_year"):
                    lines.append(f"Publication_Year: {raw['publication_year']}")
                if raw.get("doi"):
                    lines.append(f"DOI: {raw['doi']}")
                if raw.get("authors"):
                    lines.append(f"Authors: {', '.join(raw['authors'])}")
                if raw.get("journal"):
                    lines.append(f"Journal: {raw['journal']}")
            if raw.get("category") == "CodeSnippet":
                if not (raw.get("code_snippet") or "").strip():
                    continue
                if raw.get("function_name"):
                    lines.append(f"Function: {raw['function_name']}")
                if raw.get("source_type"):
                    lines.append(f"Source_Type: {raw['source_type']}")
                if raw.get("repo_url"):
                    lines.append(f"Repository: {raw['repo_url']}")
                if raw.get("source_file_path"):
                    loc = raw["source_file_path"]
                    if raw.get("source_start_line") and raw.get("source_end_line"):
                        loc = f"{loc}:{raw['source_start_line']}-{raw['source_end_line']}"
                    lines.append(f"Source_File: {loc}")
                if raw.get("source_file_url"):
                    lines.append(f"Source_File_URL: {raw['source_file_url']}")
                if raw.get("repo_commit_sha"):
                    lines.append(f"Repository_Commit: {raw['repo_commit_sha']}")
                if raw.get("repository_license"):
                    lines.append(f"Repository_License: {raw['repository_license']}")
                if raw.get("license_warning"):
                    lines.append(f"License_Warning: {raw['license_warning']}")
                if raw.get("code_domain"):
                    lines.append(f"Domain: {raw['code_domain']}")
                # paper_authors is a node-level scalar; only safe to render when
                # the snippet has a single source and no per-source metadata that
                # already scopes authorship, otherwise it can misattribute one
                # paper's authors to another source.
                if raw.get("paper_authors") and not source_meta and len(source_papers) <= 1:
                    lines.append(f"Paper_Authors: {', '.join(raw['paper_authors'])}")
                domain_features = format_domain_features(raw.get("domain_features"), multiline=True)
                if domain_features:
                    lines.append(f"Domain_Features:\n{domain_features}")
                lang = raw.get("code_language") or ""
                lines.append(f"Code ({lang}):\n```{lang}\n{raw['code_snippet']}\n```")
            if include_pdf_snippets:
                for pdf in source_papers:
                    path = str(Path(PDF_DIR) / pdf)
                    txt = load_pdf_text(path)
                    snip = snippet_text(txt, PDF_SNIPPET_LEN, hint_terms)
                    if snip:
                        lines.append(f"[PDF {pdf}]\n{snip}")
                        captured = _PDF_SNIPPETS.get()
                        if captured is not None:
                            captured.append((pdf, snip))
            if self.out_edges.get(ni.id):
                rel_lines: list[str] = []
                for e in sorted(self.out_edges[ni.id], key=lambda x: x["predicate"]):
                    tgt_id = e["object"]
                    if tgt_id not in rendered_ids:
                        continue
                    tgt = self.nodes.get(tgt_id, {})
                    pred = e["predicate"].split(":")[-1]
                    rel_lines.append(f"- {pred}: {tgt.get('name', tgt_id)}")
                if rel_lines:
                    lines.append("Relations:")
                    lines.extend(rel_lines)
            sec = "\n".join(lines)
            parts.append(sec)
            chars += len(sec)
            if chars >= char_budget:
                break
        return _strip_ansi("\n\n".join(parts))


# ───────────────────── retrieval orchestrator ─────────────────────
# @annotate('decompose')
def decompose(q: str) -> list[str]:
    """Split a compound query into sub-questions for stepwise retrieval."""
    segs = re.split(r"[?;,]|\band\b|\bthen\b", q, flags=re.I)
    out = [s.strip() for s in segs if len(s.strip()) >= 3]
    return out or [q]


# @annotate('retrieve_nodes')
def retrieve_nodes(
    q: str,
    kg: KnowledgeGraph,
    *,
    hops: int | None = None,
    max_nodes: int | None = None,
) -> list[NodeInfo]:
    """Retrieve and rank KG nodes relevant to query, including BFS expansion.

    Args:
        q: The query.
        kg: Graph to search.
        hops: BFS depth; ``None`` means ``MAX_BFS_HOPS``, ``0`` disables expansion.
        max_nodes: Nodes returned; ``None`` means ``DEFAULT_K``, values below 1 are clamped to 1.

    Returns:
        Up to ``max_nodes`` NodeInfo objects ranked by ``(score_prp, evidence_ct)``, with at
        most ``MAX_CODE_SNIPPETS`` CodeSnippet nodes.
    """
    hop_count = MAX_BFS_HOPS if hops is None else max(0, int(hops))
    limit = DEFAULT_K if max_nodes is None else max(1, int(max_nodes))
    seed_k = max(limit, DEFAULT_K)
    ents = extract_query_entities(q)
    seeds = list(kg.semantic_search(q, topk=seed_k * 2))

    if STEPWISE:
        for sub in decompose(q)[:STEPWISE_MAX_STEPS]:
            seeds.extend(kg.semantic_search(sub, topk=seed_k)[:seed_k])

    #  keep highest score per node
    s_map: dict[str, NodeScore] = {}
    for ns in seeds:
        cur = s_map.get(ns.id)
        if cur is None or ns.score > cur.score:
            s_map[ns.id] = ns
    sem = list(s_map.values())

    graph: list[NodeScore] = []
    if ENABLE_BFS and hop_count > 0:
        expand = getattr(kg, "neighborhood", kg.weighted_bfs)
        graph = expand(
            sorted(sem, key=lambda x: x.score, reverse=True)[: max(BFS_SEED_TOPK, seed_k)],
            hops=hop_count,
        )

    infos = kg.build_nodeinfo(sem, graph, ents)
    ranked = sorted(
        infos,
        key=lambda x: (x.score_prp, x.evidence_ct),
        reverse=True,
    )

    # Cap CodeSnippet nodes to the top MAX_CODE_SNIPPETS to prevent code from saturating
    # context on code-heavy queries (each snippet renders full code body).
    code_ct = 0
    capped: list[NodeInfo] = []
    for ni in ranked:
        if ni.category == "CodeSnippet":
            code_ct += 1
            if code_ct > MAX_CODE_SNIPPETS:
                continue
        capped.append(ni)
        if len(capped) >= limit:
            break

    return capped

# ───────────────────── Ask QCs ─────────────────────


async def run_competency_questions(
    kg: KnowledgeGraph, cli: ChatClient, rag_c: Conversation, base_c: Conversation,
    infile: Path, out_json: Path, gap_tracker: MissingNodeTracker
) -> None:
    """Run a batch of competency questions, saving baseline and KG-RAG responses to JSON."""
    # load questions
    with infile.open("r") as f:
        questions = [line.strip() for line in f if line.strip()]

    results = []
    for i, q in enumerate(questions, 1):
        output.info(Fore.YELLOW + f"\n[Q{i}] {q}" + Style.RESET_ALL)

        infos = retrieve_nodes(q, kg)
        ctx = kg.build_context(
            infos,
            include_structured=STRUCT_CTX,
            char_budget=CTX_SOFT_LIMIT,
            hint_terms=_tokenize(q),
        )

        base_prompt = build_baseline_prompt(q)
        rag_prompt = build_rag_prompt(q, ctx)

        base_resp = await cli.chat(base_c.build(base_prompt))
        rag_resp = await cli.chat(rag_c.build(rag_prompt))

        base_c.add(base_prompt, base_resp)
        rag_c.add(rag_prompt, rag_resp)

        results.append({
            "question_num": i,
            "question": q,
            "baseline": base_resp,
            "kg_rag": rag_resp,
        })

        output.info(Fore.GREEN + "[Baseline]\n" + base_resp[:500] + "..." + Style.RESET_ALL)
        output.info(Fore.GREEN + "[KG-RAG]\n" + rag_resp[:500] + "..." + Style.RESET_ALL)

        missing: list[MissingNode] = []
        if all(ni.evidence_ct == 0 for ni in infos):
            missing.append(MissingNode(q, "unknown", "no evidence in KG", time.time()))
        for m in re.findall(r"\[Domain Knowledge\](.*?)\n", rag_resp):
            ent = m.strip() or "unspecified"
            missing.append(MissingNode(q, ent, "llm_fallback", time.time()))
        for mn in missing:
            gap_tracker.log(mn)

        # 🔥 Save incrementally after each question
        with out_json.open("w") as jf:
            json.dump(results, jf, indent=2)

        logger.info(f"Progress saved after Q{i} → {out_json}")


# ───────────────────── LLM clients ─────────────────────
class ChatClient(Protocol):
    """Protocol for async LLM chat clients used by the KG-RAG pipeline."""

    model: str

    async def chat(self, messages: Sequence[dict[str, str]]) -> str:
        """Send messages and return the assistant response."""
        ...


class OllamaClient:
    """Async Ollama chat client for local LLM inference."""

    # @annotate('OllamaClient::__init__')
    def __init__(self, url: str = OLLAMA_API_URL, model: str = OLLAMA_MODEL) -> None:
        """Initialize with Ollama API URL and model name."""
        self.url, self.model = url, model
        self.timeout = aiohttp.ClientTimeout(total=LLM_TIMEOUT)

    async def chat(self, messages: Sequence[dict[str, str]]) -> str:
        """Send messages to Ollama and return the assistant response."""
        async with aiohttp.ClientSession(timeout=self.timeout) as sess:
            r = await sess.post(
                self.url,
                json={
                    "model": self.model,
                    "stream": False,
                    "messages": list(messages),
                    "options": {"temperature": LLM_TEMPERATURE},
                },
            )
            r.raise_for_status()
            js = await r.json()
        return cast(str, js.get("message", {}).get("content", ""))


class CBorgClient:
    """OpenAI-compatible CBORG client for KG-RAG chat.

    Env: CBORG_API_KEY, CBORG_BASE_URL or KG_RAG_CBORG_BASE_URL.
    """

    def __init__(
        self,
        model: str = CBORG_MODEL,
        api_key: str | None = None,
        base_url: str | None = None,
    ) -> None:
        """Initialize with CBORG model, API key, and base URL.

        Raises:
            ModelPolicyError: ``model`` is not a free LBL-hosted model (owner decision 2026-11-09); raised
                before the key is read and before any client exists.
        """
        from .model_policy import require_free_cborg_model

        self.model = require_free_cborg_model(model, context="KG-RAG chat client")
        self.client = openai.AsyncOpenAI(
            api_key=require_cborg_api_key(api_key),
            base_url=(base_url or CBORG_BASE_URL).rstrip("/"),
            **openai_http_kwargs(asynchronous=True),
        )

    async def chat(self, messages: Sequence[dict[str, str]]) -> str:
        """Send messages to CBORG (streamed) and return the assistant response.

        Raises ``RuntimeError`` on connection, timeout or authentication failures.
        """
        from .cborg_http import collect_stream_text_async

        try:
            async with async_slot():
                # stream=True avoids the CBORG gateway's 300s cutoff on non-streaming calls.
                resp = await self.client.chat.completions.create(
                    model=self.model,
                    messages=cast("list[ChatCompletionMessageParam]", list(messages)),
                    temperature=LLM_TEMPERATURE,
                    timeout=LLM_TIMEOUT,
                    stream=True,
                )
            return await collect_stream_text_async(resp)
        except openai.APIConnectionError as exc:
            raise RuntimeError(
                f"CBORG connection failed for {self.model}. Check CBORG_BASE_URL/network. {exc}"
            ) from exc
        except openai.APITimeoutError as exc:
            raise RuntimeError(
                f"CBORG request timed out after {LLM_TIMEOUT}s for {self.model}."
            ) from exc
        except openai.AuthenticationError as exc:
            raise RuntimeError("CBORG authentication failed. Check CBORG_API_KEY.") from exc
        except openai.PermissionDeniedError as exc:
            refusal = as_ip_not_authorized(exc)
            if refusal is None:
                raise
            raise refusal from None  # the cause may carry this host's public address


def make_chat_client(backend: str = LLM_BACKEND, model: str | None = None) -> ChatClient:
    """Instantiate the appropriate async chat client for the given backend."""
    b = (backend or "ollama").lower()
    if b == "ollama":
        return OllamaClient(model=model or OLLAMA_MODEL)
    if b in {"cborg", "cborg-openai"}:
        return CBorgClient(model=model or CBORG_MODEL)
    raise ValueError(f"Unknown KG-RAG LLM backend: {backend}")


# ───────────────────── conversation helpers ─────────────────────
class Conversation:
    """Multi-turn conversation buffer with system prompt, user/assistant history."""

    # @annotate('Conversation::__init__')
    def __init__(self, system_prompt: str) -> None:
        """Initialize with a system prompt message."""
        self.messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]

    # @annotate('Conversation::add')
    def add(self, user: str, assistant: str) -> None:
        """Append a user/assistant turn pair to history."""
        self.messages.append({"role": "user", "content": user})
        self.messages.append({"role": "assistant", "content": assistant})

    # @annotate('Conversation::build')
    def build(self, user: str, prepend: str | None = None) -> list[dict[str, str]]:
        """Build the message list for an LLM call: history, optional extra system message, then ``user``."""
        msgs = list(self.messages)
        if prepend:
            msgs.append({"role": "system", "content": prepend})
        msgs.append({"role": "user", "content": user})
        return msgs


BASELINE_SYSTEM = (
    "You are an expert materials-science assistant. Answer clearly and concisely. "
    "If unsure, say so."
)

CODE_SNIPPET_DISCLAIMER = (
    "Disclaimer: This code snippet is reproduced verbatim from the retrieved "
    "knowledge graph context. Review and validate it against the cited source "
    "before use in analysis or production workflows."
)

RAG_SYSTEM = (
    "You are an expert materials-science assistant with access to a retrieved KG/PDF context. "
    "Your task is to provide the most natural, well-written scientific answer possible. "
    "Guidelines:\n"
    "1) Start by answering the question directly, in clear scientific language. "
    "2) Use information from the Retrieved Context when relevant, citing it inline as [KG: NodeName] or [PDF: file.pdf]. "
    "When citing a KG node, use the entity's name as it appears, "
    "not a placeholder like [KG: NodeName]. "
    "3) If the context adds important details, weave them naturally into your explanation. "
    "4) Use ONLY the Retrieved Context for scientific claims. Never add outside or domain knowledge. "
    "If evidence is missing, state the gap instead of answering from memory. "
    "5) Avoid rigid templates—write as you would in a scientific review article, with a mix of paragraphs and short lists. "
    "6) If sources disagree, mention the discrepancy briefly. "
    "7) Publication metadata is STRICTLY FORBIDDEN unless it literally appears in the "
    "Retrieved Context. This includes author names, publication years, DOIs, journals, "
    "volumes, and formal bibliographic paper descriptions. Do not infer, recall, or invent "
    "these fields from training knowledge. Only reproduce values that appear verbatim in "
    "context fields such as Source_Metadata, Paper_Title, Authors, Publication_Year, DOI, "
    "or Journal. If the context provides only a filename, synthetic title, or code snippet "
    "without authorship or DOI, describe only what is shown and omit missing bibliographic "
    "details—do not fabricate them. When listing sources, rank by relevance using only "
    "context-provided titles and filenames. "
    "8) When the Retrieved Context contains CodeSnippet nodes with source code (marked with "
    "```python code blocks), ALWAYS include the complete source code in your response. "
    "Reproduce the code exactly as it appears in the context—do not summarize, paraphrase, "
    "or omit it. Each CodeSnippet's code is the actual implementation; never claim the code "
    "is missing or implemented elsewhere when it is present in the context. "
    f"Immediately after each reproduced code block, append this exact disclaimer on its "
    f"own line: {CODE_SNIPPET_DISCLAIMER}"
)


# @annotate('build_baseline_prompt')
def build_baseline_prompt(q: str) -> str:
    """Build a simple non-RAG baseline prompt."""
    return f"Question: {q}\n\nAnswer:"


def build_rag_prompt(q: str, ctx: str) -> str:
    """Build a grounded RAG prompt for question `q` over retrieved context `ctx`.

    The prompt enforces strict grounding, paired citations, clear sections, and
    conflict/uncertainty handling.

    Citations:
      - Cite KG nodes by their section heading exactly as it appears in context, e.g., '## Poly(3-hexylthiophene) (Material)' → cite as [KG: Poly(3-hexylthiophene)].
      - Cite PDF snippets by their literal tag as shown, e.g., '[PDF somefile.pdf]' → cite as [PDF: somefile.pdf].
      - Only cite strings that literally appear in the Retrieved Context block.
    """
    return (
        f"Question:\n{q.strip()}\n\n"
        f"Retrieved Context:\n{ctx.strip()}\n\n"
        "Write a natural, coherent scientific answer that integrates the Retrieved Context. "
        "Use inline citations [KG: ...] or [PDF: ...] when grounding claims. "
        "Publication metadata rule: do not state any author name, publication year, DOI, "
        "journal, volume, or formal paper description unless that exact value appears "
        "verbatim in the Retrieved Context (e.g. Source_Metadata, Paper_Title, Authors, "
        "Publication_Year, DOI, or Journal lines). If absent, omit it—do not guess or "
        "fill from outside knowledge. "
        "When you include a code block from a CodeSnippet node, append this exact "
        f"disclaimer immediately after the closing fence on its own line: "
        f"{CODE_SNIPPET_DISCLAIMER} "
        "Use only the Retrieved Context for scientific claims; do not add outside or "
        "domain knowledge. Skip irrelevant context unless it highlights a limitation. "
        "If the context is insufficient, state the evidence gap instead of answering from memory."
    )

# ───────────────────── main Q&A loop ─────────────────────


async def call_llm(cli: ChatClient, messages: Sequence[dict[str, str]], label: str) -> str:
    """Call the LLM with timeout handling, printing status to stdout and recording the trace.

    Every outcome is recorded with ``record_llm_call``. A timeout (``LLM_TIMEOUT`` plus
    ``LLM_TIMEOUT_GRACE_S``) is re-raised as ``RuntimeError``; other client errors propagate.
    """
    from .f2w_agent.trace import record_llm_call
    from .metrics import provider_of

    output.info(
        Fore.YELLOW
        + f"Calling {cli.model} for {label} (timeout={LLM_TIMEOUT}s)..."
        + Style.RESET_ALL,
    )
    started = time.perf_counter()
    provider = provider_of(cli)
    try:
        result = await asyncio.wait_for(cli.chat(messages), timeout=LLM_TIMEOUT + LLM_TIMEOUT_GRACE_S)
    except TimeoutError as exc:
        wrapped = RuntimeError(
            f"{label} call exceeded {LLM_TIMEOUT}s. Try --timeout 30, another model, or check CBORG."
        )
        wrapped.__cause__ = exc  # so the metrics classify the timeout; ``raise ... from exc`` below sets the same
        record_llm_call(
            label=label,
            model=getattr(cli, "model", None),
            messages=messages,
            response=None,
            latency_ms=(time.perf_counter() - started) * 1000,
            timeout=LLM_TIMEOUT,
            error=wrapped,
            provider=provider,
        )
        raise wrapped from exc
    except Exception as exc:
        record_llm_call(
            label=label,
            model=getattr(cli, "model", None),
            messages=messages,
            response=None,
            latency_ms=(time.perf_counter() - started) * 1000,
            timeout=LLM_TIMEOUT,
            error=exc,
            provider=provider,
        )
        raise
    record_llm_call(
        label=label,
        model=getattr(cli, "model", None),
        messages=messages,
        response=result,
        latency_ms=(time.perf_counter() - started) * 1000,
        timeout=LLM_TIMEOUT,
        error=None,
        provider=provider,
    )
    return result


async def answer(
    q: str,
    kg: KnowledgeGraph,
    cli: ChatClient,
    rag_c: Conversation,
    base_c: Conversation,
    gap_tracker: MissingNodeTracker
) -> None:
    """Answer a single question: retrieve KG context, call LLM, print result, log gaps."""
    output.info(Fore.MAGENTA + f"\nQ: {q}" + Style.RESET_ALL)
    infos = retrieve_nodes(q, kg)
    output.info(
        Fore.CYAN
        + "Selected: "
        + str([f"{n.id}:{n.score_prp:.2f}" for n in infos])
        + Style.RESET_ALL
    )
    output.info(Fore.YELLOW + "Building retrieved context..." + Style.RESET_ALL)
    ctx = kg.build_context(
        infos,
        include_structured=STRUCT_CTX,
        char_budget=CTX_SOFT_LIMIT,
        hint_terms=_tokenize(q),
    )

    base_prompt = build_baseline_prompt(q)
    rag_prompt = build_rag_prompt(q, ctx)

    base_resp = await call_llm(cli, base_c.build(base_prompt), "baseline") if SHOW_BASELINE else ""
    rag_resp = await call_llm(cli, rag_c.build(rag_prompt), "KG-RAG")

    if SHOW_BASELINE:
        base_c.add(base_prompt, base_resp)
    rag_c.add(rag_prompt, rag_resp)

    if SHOW_BASELINE:
        output.info(Fore.GREEN + "\n[Baseline]\n" + base_resp + Style.RESET_ALL)
    output.info(Fore.GREEN + "\n[KG-RAG]\n" + rag_resp + Style.RESET_ALL)

    missing: list[MissingNode] = []
    if all(ni.evidence_ct == 0 for ni in infos):
        missing.append(MissingNode(q, "unknown", "no evidence in KG", time.time()))

    # after rag_resp is generated
    for m in re.findall(r"\[Domain Knowledge\](.*?)\n", rag_resp):
        ent = m.strip() or "unspecified"
        missing.append(MissingNode(q, ent, "llm_fallback", time.time()))

    # persist
    for mn in missing:
        gap_tracker.log(mn)


async def main_async(args: argparse.Namespace) -> None:
    """Async entry point: interactive loop, one-shot question, or competency batch."""
    kg = KnowledgeGraph(str(args.graph))
    gap_tracker = MissingNodeTracker(str(args.graph))
    cli = make_chat_client(backend=args.backend, model=args.model)
    rag_c = Conversation(RAG_SYSTEM)
    base_c = Conversation(BASELINE_SYSTEM)

    if args.question:
        await answer(args.question, kg, cli, rag_c, base_c, gap_tracker)
        return

    if args.competency:
        infile = Path("storage/competency_questions/thomas_f.txt")
        out_json = Path("storage/competency_questions/competency_results_qwen3_235b_580papers.json")
        await run_competency_questions(kg, cli, rag_c, base_c, infile, out_json, gap_tracker)
        return

    while True:
        try:
            q = input(Fore.YELLOW + "Ask (exit to quit): " + Style.RESET_ALL).strip()
        except EOFError:
            break
        if q.lower() in {"exit", "quit", ""}:
            break
        await answer(q, kg, cli, rag_c, base_c, gap_tracker)


# @annotate('main')
def main(args: argparse.Namespace) -> None:  # pragma: no cover
    """CLI entry point — wraps main_async with KeyboardInterrupt handling."""
    try:
        asyncio.run(main_async(args))
    except KeyboardInterrupt:
        output.info("\nInterrupted.")
    except RuntimeError as exc:
        # Printed to stdout before the conversion, so it stays on the stdout stream.
        output.info(Fore.RED + f"\nError: {exc}" + Style.RESET_ALL)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--graph", type=Path, default=GRAPH_FILE)
    ap.add_argument(
        "--graph-source",
        choices=["splash", "splash_links", "splash-links", "json"],
        default=GRAPH_SOURCE,
        help="KG source: local JSON by default, or the legacy splash-links database.",
    )
    ap.add_argument(
        "--splash-uri",
        type=str,
        default=SPLASH_LINKS_URI,
        help="splash_links service URI used when --graph-source=splash.",
    )
    ap.add_argument(
        "--splash-page-size",
        type=int,
        default=SPLASH_LINKS_PAGE_SIZE,
        help="GraphQL page size for loading entities and links from splash_links.",
    )
    ap.add_argument("--question", type=str, help="One-shot question, then exit")
    ap.add_argument("--competency", action="store_true", help="Run full competency Q set")
    ap.add_argument("--api", action="store_true", help="Run as FastAPI server")
    ap.add_argument(
        "--api-host",
        default=None,
        help="Bind address for --api (default: KG_RAG_API_HOST or 127.0.0.1; 0.0.0.0 serves the network)",
    )
    ap.add_argument(
        "--backend",
        choices=["ollama", "cborg", "cborg-openai"],
        default=LLM_BACKEND,
        help="LLM backend for baseline and KG-RAG chat",
    )
    ap.add_argument(
        "--model",
        type=str,
        default=None,
        help="Backend model name. Defaults to KG_RAG_OLLAMA_MODEL or KG_RAG_CBORG_MODEL.",
    )
    ap.add_argument(
        "--timeout",
        type=int,
        default=LLM_TIMEOUT,
        help="LLM request timeout in seconds.",
    )
    ap.add_argument(
        "--show-baseline",
        action="store_true",
        default=SHOW_BASELINE,
        help="Also generate and print a non-RAG baseline answer.",
    )

    args = ap.parse_args()
    GRAPH_SOURCE = args.graph_source.lower()
    SPLASH_LINKS_URI = args.splash_uri
    SPLASH_LINKS_PAGE_SIZE = args.splash_page_size
    LLM_TIMEOUT = args.timeout
    SHOW_BASELINE = args.show_baseline

    if args.api:
        run_fastapi(str(args.graph), backend=args.backend, model=args.model, host=args.api_host)
    else:
        main(args)
