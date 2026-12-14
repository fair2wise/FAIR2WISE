"""Support code for running F2W inside a host agent (forge embedding, tasks F4/F5; ``f2w.public.make_client``).

A host such as forge imports ``f2w.public``, builds one client with its own LangChain chat model and wraps the client's
methods as its own tools. This module holds the pieces ``make_client`` wires together. None of them chooses a provider
or a model:

* :class:`LangChainChatClient`: the ``kg_rag_api.ChatClient`` interface over the host's model, used for the retrieval
  judge and leeway calls, so no CBORG or Ollama client is built;
* :class:`ThreadedChatModel`: the host's model for the LangGraph supervisor. Every call goes through the model's
  synchronous ``invoke``, from a worker thread when the caller is async. A LangChain OpenAI model shares one cached
  async HTTP client across instances, and a client bound to the host's event loop fails on any other loop. The sync
  path does not depend on an event loop, so the host's loop and F2W's can both use the model;
* :class:`NoGraphRetrieval` / :class:`SerializedRetrieval`: the retrieval service with no graph (answers
  ``unavailable``), or the real one with one query at a time (``RetrievalAgent`` keeps per-query state on itself);
* :class:`GraphLookup`: a model-free lexical lookup over JSON knowledge graphs (``query_knowledge``,
  ``trace_provenance``);
* :func:`contract_status` / :func:`envelope`: the five host-facing statuses of section 2 of the forge plan.

Importing this module has no side effects and imports no LangChain, LangGraph, OpenAI or retrieval code.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
import threading
from typing import TYPE_CHECKING, Any, Literal

from .contracts.errors import ContractError, ErrorCode
from .contracts.tools import ToolResult, ToolStatus

if TYPE_CHECKING:
    from .runtime_bridge.retrieval import LegacyRetrievalService


#: ``make_client(graph_source=...)`` values: no graph (literature search and reading only), the bundled JSON graphs, or
#: a Tiled graph (phase 3 of the forge plan; refused until then).
GraphSource = Literal["none", "json", "tiled"]
GRAPH_SOURCES: tuple[str, ...] = ("none", "json", "tiled")

#: The host-facing status set (forge plan section 2) and how each F2W status maps onto it.
CONTRACT_STATUSES: tuple[str, ...] = ("ok", "partial", "denied", "unavailable", "error")
_CONTRACT_STATUS: dict[ToolStatus, str] = {
    ToolStatus.OK: "ok",
    ToolStatus.EMPTY: "ok",  # a successful call that found nothing; ``data`` is empty
    ToolStatus.PARTIAL: "partial",
    ToolStatus.AWAITING_REVIEW: "partial",  # answered as far as possible; a human approval is open
    ToolStatus.DENIED: "denied",
    ToolStatus.UNAVAILABLE: "unavailable",
    ToolStatus.INVALID: "error",
    ToolStatus.ERROR: "error",
}


def contract_status(result: ToolResult) -> str:
    """The host-facing status of ``result``: one of :data:`CONTRACT_STATUSES`.

    ``empty`` becomes ``ok`` (no data), ``awaiting_review`` becomes ``partial`` and ``invalid`` becomes ``error``; the
    original status stays available as ``result.status`` and as ``envelope(result)["f2w_status"]``.
    """
    return _CONTRACT_STATUS[result.status]


def envelope(result: ToolResult) -> dict[str, Any]:
    """A JSON-ready dict of ``result`` for a host tool envelope; no state is hidden.

    Keys: ``status`` (:func:`contract_status`), ``f2w_status`` (the F2W status), ``ok`` (status ``ok`` or ``partial``),
    ``tool``, ``data``, ``message`` (the warnings joined, or ``""``), ``warnings``, ``error_code``, ``retryable``,
    ``citations`` (evidence ids), ``publications`` (the ``data["publications"]`` or ``data["papers"]`` list when the
    tool returns one) and ``provenance_id``.
    """
    status = contract_status(result)
    data = result.data or {}
    publications = data.get("publications") if isinstance(data.get("publications"), list) else data.get("papers")
    return {
        "status": status,
        "f2w_status": result.status.value,
        "ok": status in ("ok", "partial"),
        "tool": result.tool,
        "data": result.data,
        "message": "; ".join(result.warnings),
        "warnings": list(result.warnings),
        "error_code": result.error_code.value if result.error_code is not None else None,
        "retryable": result.retryable,
        "citations": result.evidence_ids,
        "publications": publications if isinstance(publications, list) else [],
        "provenance_id": result.provenance_id,
    }


def failure(tool: str, code: ErrorCode, message: str, *, retryable: bool = False) -> ToolResult:
    """A failed ``ToolResult`` for ``code`` (the status follows ``status_for_code``)."""
    from .contracts.tools import status_for_code

    return ToolResult(tool=tool, status=status_for_code(code), error_code=code, warnings=(message,),
                      retryable=retryable)


def run_sync[T](factory: Callable[[], Awaitable[T]]) -> T:
    """Run the coroutine ``factory()`` to completion from synchronous code.

    In a thread without a running event loop this is ``asyncio.run``. Inside a running loop (a host calling from async
    code) the coroutine runs on a fresh thread with its own loop, so the caller's loop is never re-entered.
    """
    async def main() -> T:
        return await factory()

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(main())
    box: dict[str, Any] = {}

    def target() -> None:
        try:
            box["value"] = asyncio.run(main())
        except BaseException as exc:  # noqa: BLE001 - re-raised in the calling thread below
            box["error"] = exc

    worker = threading.Thread(target=target, name="f2w-run-sync", daemon=True)
    worker.start()
    worker.join()
    if "error" in box:
        raise box["error"]
    return box["value"]  # type: ignore[no-any-return]


def model_name(chat_model: object) -> str:
    """A display name for a LangChain model (``model_name``/``model``/class name); never a secret."""
    for attr in ("model_name", "model", "model_id"):
        value = getattr(chat_model, attr, None)
        if isinstance(value, str) and value:
            return value
    return type(chat_model).__name__


def _to_langchain(messages: Sequence[Mapping[str, str]]) -> list[Any]:
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

    kinds: dict[str, Callable[..., Any]] = {"system": SystemMessage, "assistant": AIMessage, "ai": AIMessage}
    return [kinds.get(str(m.get("role", "user")), HumanMessage)(content=str(m.get("content", ""))) for m in messages]


def message_text(content: object) -> str:
    """The text of a LangChain message ``content`` (a string, or a list of text/content blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, Mapping) and block.get("type") in (None, "text"):
                parts.append(str(block.get("text", "")))
        return "".join(parts)
    return "" if content is None else str(content)


class LangChainChatClient:
    """The retrieval ``ChatClient`` (``kg_rag_api.ChatClient``) over an injected LangChain chat model.

    ``chat`` converts ``{"role", "content"}`` dicts to LangChain messages and calls the model's synchronous ``invoke``
    on a worker thread (see the module docstring for why not ``ainvoke``).

    Attributes:
        model: Display name of the injected model (``provider_of`` reports it as ``other``).
        chat_model: The injected LangChain model.
    """

    def __init__(self, chat_model: object) -> None:
        if not callable(getattr(chat_model, "invoke", None)):
            raise TypeError("chat_model must be a LangChain chat model (it has no invoke method)")
        self.chat_model = chat_model
        self.model = model_name(chat_model)

    async def chat(self, messages: Sequence[Mapping[str, str]]) -> str:
        """Send ``messages`` to the injected model and return the reply text."""
        reply = await asyncio.to_thread(self.chat_model.invoke, _to_langchain(messages))  # type: ignore[attr-defined]
        return message_text(getattr(reply, "content", reply))


class ThreadedChatModel:
    """The supervisor's view of an injected LangChain model: ``bind_tools``, ``invoke``, ``ainvoke``.

    ``ainvoke`` runs the model's synchronous ``invoke`` on a worker thread. Any other attribute is read from the
    wrapped model or runnable.
    """

    def __init__(self, inner: object) -> None:
        self._inner = inner

    @property
    def inner(self) -> object:
        """The wrapped model, or the runnable ``bind_tools`` returned."""
        return self._inner

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> ThreadedChatModel:  # noqa: ANN401  # Any: LangChain's own signature
        """``bind_tools`` on the wrapped model, wrapped again."""
        return ThreadedChatModel(self._inner.bind_tools(tools, **kwargs))  # type: ignore[attr-defined]

    def invoke(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401  # Any: LangChain's own signature
        """The wrapped model's synchronous ``invoke``."""
        return self._inner.invoke(*args, **kwargs)  # type: ignore[attr-defined]

    async def ainvoke(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401  # Any: LangChain's own signature
        """The wrapped model's synchronous ``invoke`` on a worker thread."""
        return await asyncio.to_thread(self._inner.invoke, *args, **kwargs)  # type: ignore[attr-defined]

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401  # Any: whatever the wrapped model holds
        return getattr(self._inner, name)


class NoGraphRetrieval:
    """The retrieval service of a client built with ``graph_source="none"``: every query is ``unavailable``."""

    calls = 0

    async def query(self, question: str, *, history: Sequence[dict[str, str]] | None = None,
                    source_rag: bool | None = None, use_live_tiled: bool | None = None) -> Any:  # noqa: ANN401  # Any: the retrieval-service signature
        """Refuse: no knowledge graph is configured.

        Raises:
            ContractError: Always, with code ``UNAVAILABLE``.
        """
        raise ContractError(ErrorCode.UNAVAILABLE,
                            "no knowledge graph is configured (graph_source='none'); build the client with "
                            "graph_source='json' and graph_paths=[...] (see f2w-fetch-kg) to answer from a graph")


class SerializedRetrieval:
    """A ``LegacyRetrievalService`` that runs one query at a time.

    ``RetrievalAgent.query`` stores per-query state on the agent (trace fields, last intent, Tiled and Materials
    Project metadata), so concurrent queries from host worker threads would mix it. The lock is a thread lock, taken
    off the event loop.
    """

    def __init__(self, service: LegacyRetrievalService) -> None:
        self.service = service
        self._lock = threading.Lock()

    @property
    def calls(self) -> int:
        """Number of queries the wrapped service ran."""
        return self.service.calls

    async def query(self, question: str, *, history: Sequence[dict[str, str]] | None = None,
                    source_rag: bool | None = None, use_live_tiled: bool | None = None) -> Any:  # noqa: ANN401  # Any: legacy verdict
        """``LegacyRetrievalService.query`` under the lock."""
        await asyncio.to_thread(self._lock.acquire)
        try:
            return await self.service.query(question, history=history, source_rag=source_rag,
                                            use_live_tiled=use_live_tiled)
        finally:
            self._lock.release()


class GraphLookup:
    """Model-free lexical lookup over JSON knowledge graphs (loaded on first use, one at a time).

    Args:
        paths: JSON KG files; the graph id of each is ``multi_kg.graph_id_for_path`` (``matkg_rsoxs_v4`` style).
    """

    def __init__(self, paths: Sequence[str | Path]) -> None:
        self.paths = tuple(Path(p) for p in paths)
        self._graphs: dict[str, Any] | None = None
        self._lock = threading.Lock()

    @property
    def graph_ids(self) -> tuple[str, ...]:
        """The graph ids, in path order (no graph is loaded to answer this)."""
        from .f2w_agent.multi_kg import graph_id_for_path

        return tuple(graph_id_for_path(str(p)) for p in self.paths)

    def _loaded(self) -> dict[str, Any]:
        with self._lock:
            if self._graphs is None:
                from . import kg_rag_api as krag

                self._graphs = {gid: krag.KnowledgeGraph(str(path), graph_source="json", retrieval_backend="lexical")
                                for gid, path in zip(self.graph_ids, self.paths)}
            return self._graphs

    def find(self, question: str, *, limit: int = 10, graphs: Sequence[str] = ()) -> list[dict[str, Any]]:
        """The best-matching nodes for ``question`` across the chosen graphs (all when ``graphs`` is empty).

        Raises:
            ContractError: ``INVALID_INPUT`` for an unknown graph id.
        """
        loaded = self._loaded()
        unknown = [g for g in graphs if g not in loaded]
        if unknown:
            raise ContractError(ErrorCode.INVALID_INPUT, f"unknown graph id(s): {', '.join(unknown)}; "
                                f"configured: {', '.join(loaded)}")
        hits: list[dict[str, Any]] = []
        for gid in graphs or tuple(loaded):
            kg = loaded[gid]
            for scored in kg.semantic_search(question, topk=limit):
                node = kg.nodes.get(scored.id) or {}
                hits.append({"graph_id": gid, "id": scored.id, "score": round(float(scored.score), 4),
                             "name": node.get("name"), "category": node.get("category"),
                             "description": str(node.get("description") or "")[:500],
                             "degree": len(kg.out_edges.get(scored.id, ()))})
        hits.sort(key=lambda h: -h["score"])
        return hits[:limit]

    def provenance(self, record_id: str) -> dict[str, Any] | None:
        """Where a node's facts come from: its source papers, publications and outgoing statements; ``None`` if unknown."""
        for gid, kg in self._loaded().items():
            node = kg.nodes.get(record_id)
            if node is None:
                continue
            edges = kg.out_edges.get(record_id, [])
            return {
                "graph_id": gid, "id": record_id, "name": node.get("name"), "category": node.get("category"),
                "source_papers": list(node.get("source_papers") or []),
                "publications": [p for p in (node.get("publications") or []) if isinstance(p, Mapping)],
                "statements": [{"predicate": e.get("predicate"), "object": e.get("object"),
                                "source_paper": e.get("source_paper") or e.get("paper")}
                               for e in edges[:50]],
                "statement_count": len(edges),
            }
        return None


__all__ = (
    "CONTRACT_STATUSES",
    "GRAPH_SOURCES",
    "GraphLookup",
    "GraphSource",
    "LangChainChatClient",
    "NoGraphRetrieval",
    "SerializedRetrieval",
    "ThreadedChatModel",
    "contract_status",
    "envelope",
    "failure",
    "message_text",
    "model_name",
    "run_sync",
)
