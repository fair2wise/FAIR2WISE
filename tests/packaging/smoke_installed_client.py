"""F2 smoke test: the installed ``fair2wise[agents]`` wheel run the way forge runs it, offline.

Run it against an installed wheel from outside any checkout (CI job ``package-smoke``)::

    python -I tests/packaging/smoke_installed_client.py --workdir /tmp/f2w-smoke

What it checks, with every socket blocked (``socket.connect``/``getaddrinfo`` raise) and OpenAlex answered by an
``httpx.MockTransport``:

1. ``import f2w.public`` comes from site-packages (no ``app`` package, no checkout on the path) and imports no
   LangChain, LangGraph, OpenAI, FastAPI, Tiled or torch code;
2. constructing ``make_client(...)`` in an empty ``HOME``/working directory writes no file and opens no socket;
3. a client over the real retrieval path (``graph_source="json"``, a small JSON graph, lexical retrieval) with a fake
   LangChain chat model (``langchain_core``'s ``FakeMessagesListChatModel``, given ``bind_tools``) answers
   ``search_literature``, ``answer_from_knowledge_sync`` (the judge call goes to the fake model) and one ``delegate``
   (the supervisor plans with the fake model and calls ``lit_search_papers``);
4. no CBORG or Ollama client class is ever instantiated;
5. with ``--ingest`` (the ``[ingest]`` extra installed): a client built with ``ingest=True`` plans an ingest of a
   stored PDF (``awaiting_review`` with an estimate, nothing written), runs it after ``approve`` with a fake model
   (no provider client, no socket), and ``query_knowledge`` finds the new term in the same process.

Prints one JSON summary line and exits non-zero on the first failed check. ``--package app`` runs the same checks on
a checkout loaded under its installed name (the suite does this; tests/packaging/test_embedded_client.py).
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
from typing import Any

DOI = "10.1/rsoxs"
_BLOCKED: list[str] = []


def block_network() -> None:
    """Make every socket connection and name lookup fail (and record the attempt)."""
    def refuse(*args: Any, **kwargs: Any) -> Any:
        _BLOCKED.append(repr(args[:2]))
        raise OSError("network is blocked in the F2W smoke test")

    socket.socket.connect = refuse  # type: ignore[method-assign]
    socket.socket.connect_ex = refuse  # type: ignore[method-assign]
    socket.getaddrinfo = refuse  # type: ignore[assignment]
    socket.create_connection = refuse  # type: ignore[assignment]


def openalex_transport() -> Any:
    """An ``httpx.MockTransport`` answering the OpenAlex calls the smoke test makes."""
    import httpx

    work = {"id": "https://openalex.org/W1", "doi": f"https://doi.org/{DOI}", "title": "RSoXS of PM6:Y6 films",
            "display_name": "RSoXS of PM6:Y6 films", "publication_year": 2021,
            "authorships": [{"author": {"display_name": "Ada Lovelace"}, "institutions": []}],
            "primary_location": {"source": {"display_name": "J. Synchrotron"}, "pdf_url": None},
            "best_oa_location": {"pdf_url": None, "is_oa": False}, "open_access": {"is_oa": False, "oa_url": None},
            "cited_by_count": 3, "concepts": [], "abstract_inverted_index": {"RSoXS": [0]},
            "referenced_works": [], "ids": {}}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/works/W"):
            return httpx.Response(200, json=work) if request.url.path == "/works/W2741809807" else httpx.Response(404)
        if request.url.path.startswith("/works/doi:"):
            return httpx.Response(200, json=work) if request.url.path.endswith(DOI) else httpx.Response(404)
        if request.url.path.startswith("/works"):
            return httpx.Response(200, json={"results": [work]})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def tiny_graph(path: Path) -> Path:
    """A three-node JSON knowledge graph (the ``things``/``associations`` format of ``storage/kg``)."""
    path.write_text(json.dumps({
        "things": [
            {"id": "matkg:RSoXS", "name": "RSoXS", "category": "Technique",
             "description": "Resonant soft X-ray scattering probes chemical contrast in polymer blends.",
             "source_papers": [f"{DOI}.pdf"]},
            {"id": "matkg:PM6", "name": "PM6", "category": "ChemicalEntity",
             "description": "A donor polymer used in organic solar cells.", "source_papers": [f"{DOI}.pdf"]},
            {"id": "matkg:Y6", "name": "Y6", "category": "ChemicalEntity",
             "description": "A non-fullerene acceptor.", "source_papers": [f"{DOI}.pdf"]},
        ],
        "associations": [
            {"subject": "matkg:RSoXS", "predicate": "biolink:related_to", "object": "matkg:PM6",
             "source_paper": f"{DOI}.pdf"},
        ],
    }))
    return path


def fake_model() -> Any:
    """``langchain_core``'s list-replaying fake chat model, with ``bind_tools`` and a call record.

    Replies, in order: the retrieval judge (JSON verdict), the supervisor's tool call, the supervisor's answer.
    """
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import AIMessage

    class Recording(FakeMessagesListChatModel):
        calls: list[list[Any]] = []

        def bind_tools(self, tools: Any, **kwargs: Any) -> Recording:
            return self

        def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any) -> Any:
            self.calls.append(list(messages))
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    judge = json.dumps({"sufficient": True, "answer": "RSoXS probes chemical contrast [KG: RSoXS].",
                        "missing_topics": []})
    return Recording(responses=[
        AIMessage(content=judge),
        AIMessage(content="", tool_calls=[{"name": "lit_search_papers", "args": {"query": "RSoXS PM6:Y6"},
                                           "id": "call-1", "type": "tool_call"}]),
        AIMessage(content="One candidate paper: RSoXS of PM6:Y6 films (doi 10.1/rsoxs)."),
    ])


def text_pdf(*pages: str) -> bytes:
    """A small multi-page PDF with one text line per page (no PDF library needed)."""
    objects: list[bytes] = [b"<< /Type /Catalog /Pages 2 0 R >>", b""]
    kids = []
    for text in pages:
        stream = f"BT /F1 9 Tf 20 720 Td ({text}) Tj ET".encode()
        page_no, content_no = len(objects) + 1, len(objects) + 2
        kids.append(f"{page_no} 0 R")
        objects.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 2400 792] /Contents %d 0 R "
                       b"/Resources << /Font << /F1 %d 0 R >> >> >>" % (content_no, 3 + 2 * len(pages)))
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(pages)} >>".encode()
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    out += b"%" + b"x" * 4000 + b"\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


INGEST_DOI = "10.5555/f2w.smoke"
INGEST_TEXT = ("Polystyrene films were annealed and studied with resonant soft X-ray scattering at the carbon edge "
               "to resolve the domain spacing of the block copolymer morphology in each sample.")


class ExtractModel:
    """A fake chat model for the term extractor: every reply is one JSON term (thread-safe enough: append only)."""

    model_name = "smoke-extract-model"

    def __init__(self) -> None:
        self.calls = 0

    def bind_tools(self, tools: Any, **kwargs: Any) -> ExtractModel:
        return self

    def invoke(self, messages: Any, *args: Any, **kwargs: Any) -> Any:
        from langchain_core.messages import AIMessage

        self.calls += 1
        return AIMessage(content=json.dumps({"terms": [{"term": "polystyrene", "definition": "A polymer.",
                                                        "category": "Material", "context": INGEST_TEXT,
                                                        "relations": []}], "snippets": []}))


def run_ingest(workdir: Path, *, pkg: str = "f2w") -> dict[str, Any]:
    """Check 5: plan, approve and run one ingest offline; the new term is found without a restart."""
    import httpx

    public = importlib.import_module(f"{pkg}.public")
    forbid_provider_clients(pkg)
    model = ExtractModel()
    state = workdir / "ingest-state"
    http = httpx.Client(transport=openalex_transport())
    with public.make_client(model, state_dir=state, ingest=True, http_client=http) as client:
        stored = client.store_paper_pdf(INGEST_DOI, text_pdf(INGEST_TEXT, INGEST_TEXT))
        check(stored.status.value == "ok", f"store_paper_pdf -> {stored.status} {stored.warnings}")
        plan = client.ingest_paper(INGEST_DOI)
        check(plan.status.value == "awaiting_review", f"ingest_paper -> {plan.status} {plan.warnings}")
        check(model.calls == 0 and not (state / "ingest" / "graph").exists(), "planning called a model or wrote")
        job = client.approve(plan.data["approval_id"]).data["job_id"]
        final = client.wait_for_ingest(job, timeout=300)
        check(final.data["state"] == "completed", f"ingest job -> {final.data['state']} {final.data['error']}")
        hits = client.query_knowledge("polystyrene").data or {}
        found = [h for h in hits.get("hits", []) if h["graph_id"] == "f2w_ingested"]
        check(bool(found), "query_knowledge did not find the ingested term")
        summary = {"estimate": plan.data["estimate"], "used": final.data["used"], "hits": len(found)}
    check(model.calls == summary["used"]["model_calls"] > 0, "the job's call count does not match the model's")
    check(_BLOCKED == [], f"sockets were opened during ingest: {_BLOCKED}")
    return summary


def forbid_provider_clients(pkg: str) -> None:
    """Make every CBORG/Ollama client constructor fail loudly (F4: none may be built on this path)."""
    def refuse(name: str) -> Any:
        def init(self: Any, *args: Any, **kwargs: Any) -> None:
            raise AssertionError(f"{name} was constructed; every model call must use the injected chat model")
        return init

    krag = importlib.import_module(f"{pkg}.modules.kg_rag_api")
    krag.CBorgClient.__init__ = refuse("kg_rag_api.CBorgClient")  # type: ignore[method-assign]
    krag.OllamaClient.__init__ = refuse("kg_rag_api.OllamaClient")  # type: ignore[method-assign]
    clients = importlib.import_module(f"{pkg}.modules.term_extractor.clients")
    clients.CBorgChatClient.__init__ = refuse("term_extractor.CBorgChatClient")  # type: ignore[method-assign]
    clients.OllamaChatClient.__init__ = refuse("term_extractor.OllamaChatClient")  # type: ignore[method-assign]


def _files(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def check(condition: bool, message: str) -> None:
    """Fail the smoke test with ``message`` unless ``condition``."""
    if not condition:
        raise SystemExit(f"smoke check failed: {message}")


def run(workdir: Path, *, pkg: str = "f2w") -> dict[str, Any]:
    """Run every check; return the JSON-ready summary."""
    import httpx

    summary: dict[str, Any] = {"package": pkg}
    public = importlib.import_module(f"{pkg}.public")
    heavy = {"torch", "faiss", "langgraph", "langchain_core", "openai", "fastapi", "tiled", "dotenv"}
    summary["heavy_after_import"] = sorted(heavy & {m.split(".")[0] for m in sys.modules})
    check(summary["heavy_after_import"] == [], f"import f2w.public loaded {summary['heavy_after_import']}")
    if pkg == "f2w":
        location = Path(public.__file__).resolve()
        summary["installed_at"] = str(location.parent)
        check("site-packages" in location.parts, f"f2w.public came from {location}, not an installed wheel")
        check(importlib.util.find_spec("app") is None or "app" not in sys.modules, "an `app` package is loaded")

    model = fake_model()
    forbid_provider_clients(pkg)
    home = workdir / "home"
    home.mkdir(parents=True)
    graph = tiny_graph(workdir / "graph.json")
    os.environ["HOME"] = str(home)
    os.chdir(home)
    before = _files(home)
    http = httpx.Client(transport=openalex_transport())
    client = public.make_client(model, graph_source="json", graph_paths=[graph], http_client=http)
    check(_files(home) == before, f"constructing the client wrote {sorted(set(_files(home)) - set(before))}")
    check(_BLOCKED == [], f"constructing the client opened sockets: {_BLOCKED}")

    found = client.search_literature("RSoXS PM6:Y6", limit=5)
    summary["search"] = public.envelope(found)
    check(found.status.value == "ok" and found.data["count"] == 1, f"search_literature -> {found.status}")

    answered = client.answer_from_knowledge_sync("What does RSoXS probe?")
    summary["answer"] = public.envelope(answered)
    check(answered.status.value == "ok", f"answer_from_knowledge_sync -> {answered.status} {answered.warnings}")

    agent = public.create_literature_agent(client=client, chat_model=model)
    delegated = agent.delegate("Find papers on RSoXS of PM6:Y6.")
    summary["delegate"] = public.envelope(delegated)
    check(delegated.status.value == "ok", f"delegate -> {delegated.status} {delegated.warnings}")
    check([c["tool"] for c in delegated.data["tool_calls"]] == ["lit_search_papers"], "delegate made no search")

    summary["model_calls"] = len(model.calls)
    check(len(model.calls) == 3, f"expected 3 calls to the injected model, saw {len(model.calls)}")
    summary["sockets_attempted"] = list(_BLOCKED)
    check(_BLOCKED == [], f"sockets were opened: {_BLOCKED}")
    summary["info"] = client.info()
    client.close()
    check(_files(home) == before, f"the client wrote {sorted(set(_files(home)) - set(before))} under HOME")
    return summary


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--workdir", type=Path, default=None, help="scratch directory (default: a temp dir)")
    parser.add_argument("--package", default="f2w", help="import name (f2w installed; app for a checkout)")
    parser.add_argument("--ingest", action="store_true", help="also run the ingest check (needs the [ingest] extra)")
    args = parser.parse_args(argv)
    block_network()
    workdir = args.workdir or Path(tempfile.mkdtemp(prefix="f2w-smoke-"))
    summary = run(workdir.resolve(), pkg=args.package)
    if args.ingest:
        summary["ingest"] = run_ingest(workdir.resolve(), pkg=args.package)
    sys.stdout.write(json.dumps(summary, default=str) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
