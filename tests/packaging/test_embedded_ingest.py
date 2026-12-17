"""Paper ingest through ``f2w.public`` for an embedding host (forge ingest skill, B1-B12).

Every test runs offline: PDFs are built in memory, the model is a fake LangChain model, provider clients and the
Splash path refuse to run, and OpenAlex (when used) is a mock transport.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import sys
import threading

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "literature"))

import smoke_installed_client as smoke  # noqa: E402

from app import public  # noqa: E402
from app.modules import embedded_ingest  # noqa: E402
from app.modules.contracts.errors import ErrorCode  # noqa: E402
from app.modules.contracts.tools import ToolStatus  # noqa: E402

pytest.importorskip("pypdfium2")

DOI = "10.5555/f2w.ingest.1"
SENTENCE = ("Polystyrene films were annealed and studied with resonant soft X-ray scattering at the carbon edge "
            "to resolve the domain spacing of the block copolymer morphology in each sample.")


class ExtractModel:
    """A thread-safe fake chat model for the term extractor: every reply is the same JSON term list.

    The page agent gets no tool call back, so the extractor registers the JSON terms; the code-snippet pass reads
    no snippets. ``on_call(prompt)`` lets a test act while a call is in flight.
    """

    def __init__(self, term: str = "polystyrene", *, on_call=None) -> None:
        self.term = term
        self.on_call = on_call
        self.prompts: list[str] = []
        self.lock = threading.Lock()
        self.model_name = "extract-model"

    def bind_tools(self, tools, **kwargs):
        return self

    def invoke(self, messages, *args, **kwargs):
        from langchain_core.messages import AIMessage

        prompt = "\n".join(str(getattr(m, "content", m)) for m in (messages if isinstance(messages, list) else [messages]))
        with self.lock:
            self.prompts.append(prompt)
        if self.on_call is not None:
            self.on_call(prompt)
        body = {"terms": [{"term": self.term, "definition": "An amorphous polymer.", "category": "Material",
                           "context": SENTENCE, "relations": []}], "snippets": []}
        reply = AIMessage(content=json.dumps(body))
        reply.usage_metadata = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}
        return reply


@pytest.fixture
def guarded(monkeypatch):
    """No provider client, no ChatOpenAI, no Splash call and no socket (B2, B11)."""
    import socket

    from langchain_openai import ChatOpenAI

    from app.modules.graph import kg_update
    from app.modules.term_extractor import clients, orchestrator, source_repos

    def refuse(*args, **kwargs):
        raise AssertionError("refused: the embedded ingest must not build this or open this connection")

    for target, name in ((clients, "make_chat_client"), (orchestrator, "make_chat_client"),
                         (clients, "CBorgChatClient"), (clients, "OllamaChatClient"),
                         (kg_update, "_splash_graphql"), (source_repos, "GitHubSourceClient")):
        monkeypatch.setattr(target, name, refuse)
    monkeypatch.setattr(ChatOpenAI, "__init__", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


@pytest.fixture
def bundled(tmp_path):
    return smoke.tiny_graph(tmp_path / "matkg_demo.json")


def _client(tmp_path, model, *, graph=None, folders=(), **kw):
    return public.make_client(model, graph_source="json" if graph else "none", graph_paths=[graph] if graph else None,
                              state_dir=tmp_path / "state", http_client=httpx.Client(transport=smoke.openalex_transport()),
                              ingest=True, ingest_folders=folders, **kw)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _done(client, approval_id: str) -> dict:
    started = client.approve(approval_id)
    assert started.status is ToolStatus.OK, started
    final = client.wait_for_ingest(started.data["job_id"], timeout=120)
    assert final.data["state"] == "completed", final.data
    return final.data


def test_ingest_writes_only_after_approval_and_reads_see_it_at_once(tmp_path, bundled, guarded):
    model = ExtractModel()
    before = _sha(bundled)
    with _client(tmp_path, model, graph=bundled) as client:
        assert client.store_paper_pdf(DOI, smoke.text_pdf(SENTENCE, SENTENCE)).status is ToolStatus.OK
        assert client.query_knowledge("polystyrene").data is None or all(
            h["graph_id"] != "f2w_ingested" for h in client.query_knowledge("polystyrene").data["hits"])

        plan = client.ingest_paper(DOI)
        assert plan.status is ToolStatus.AWAITING_REVIEW, plan
        assert plan.data["estimate"]["papers"] == 1
        assert plan.data["estimate"]["pages_with_text"] == 2
        assert plan.data["estimate"]["model_calls"] == 4  # 2 agent turns per page with text, known before approval (B6)
        assert plan.data["estimate"]["model_calls_range"] == [2, 10]
        assert plan.data["estimate"]["tokens"] > 0
        assert model.prompts == []  # planning calls no model
        graph_file = tmp_path / "state" / "ingest" / "graph" / "f2w_ingested.json"
        assert not graph_file.exists()  # nothing written without an approval (B7)
        assert client.pending_approvals().data["approvals"][0]["approval_id"] == plan.data["approval_id"]

        status = _done(client, plan.data["approval_id"])
        assert status["used"]["model_calls"] == len(model.prompts) > 0  # progress counts the calls made
        low, high = plan.data["estimate"]["model_calls_range"]
        assert low <= status["used"]["model_calls"] <= high
        assert status["used"]["prompt_tokens"] == 100 * len(model.prompts)
        [verdict] = status["verdicts"]
        assert verdict["status"] == "ingested" and verdict["doi"] == DOI
        assert verdict["provenance_id"].startswith("f2w-prov:")

        hits = client.query_knowledge("polystyrene").data["hits"]  # same process, no restart (B4)
        assert any(h["graph_id"] == "f2w_ingested" and h["name"].lower() == "polystyrene" for h in hits)
        assert client.info()["graph_ids"] == ["demo", "f2w_ingested"]  # both graphs readable (B3)
        stats = client.graph_statistics("f2w_ingested")
        assert stats.status is ToolStatus.OK, stats
        assert client.trace_provenance(next(h["id"] for h in hits if h["graph_id"] == "f2w_ingested")
                                       ).status is ToolStatus.OK
    assert _sha(bundled) == before  # the bundled graph is never written (B3)
    graph = json.loads(graph_file.read_text())
    assert graph["f2w_ingest"]["papers"][0]["provenance_id"] == verdict["provenance_id"]


def test_reingesting_a_paper_updates_its_one_record(tmp_path, guarded):
    with _client(tmp_path, ExtractModel()) as client:
        client.store_paper_pdf(DOI, smoke.text_pdf(SENTENCE))
        first = _done(client, client.ingest_paper(DOI).data["approval_id"])["verdicts"][0]
        again = client.ingest_paper(f"https://doi.org/{DOI.upper()}")  # same DOI, other spelling
        assert again.data["papers"][0]["already_ingested"] is True
        second = _done(client, again.data["approval_id"])["verdicts"][0]
        update = client.update_graph([DOI])
        third = _done(client, update.data["approval_id"])["verdicts"][0]
    assert (first["status"], second["status"], third["status"]) == ("ingested", "updated", "updated")
    assert len({first["provenance_id"], second["provenance_id"], third["provenance_id"]}) == 3
    ledger = json.loads((tmp_path / "state" / "ingest" / "ledger.json").read_text())
    assert list(ledger) == [DOI.lower()]  # one record per DOI (B8)
    assert ledger[DOI.lower()]["provenance_id"] == third["provenance_id"]
    graph = json.loads((tmp_path / "state" / "ingest" / "graph" / "f2w_ingested.json").read_text())
    assert len(graph["f2w_ingest"]["papers"]) == 1
    pubs = [p for node in graph["things"] for p in node.get("publications") or []]
    assert pubs and {p["provenance_id"] for p in pubs} == {third["provenance_id"]}
    assert len(list((tmp_path / "state" / "ingest" / "papers").iterdir())) == 1


def test_reject_writes_nothing_and_a_decision_is_final(tmp_path, guarded):
    model = ExtractModel()
    with _client(tmp_path, model) as client:
        client.store_paper_pdf(DOI, smoke.text_pdf(SENTENCE))
        plan = client.ingest_paper(DOI)
        assert client.reject(plan.data["approval_id"], reason="not now").status is ToolStatus.OK
        assert client.approve(plan.data["approval_id"]).error_code is ErrorCode.CONFLICT
        assert client.approve("f2w-approval:unknown").error_code is ErrorCode.NOT_FOUND
        assert client.pending_approvals().data["approvals"] == []
        rebuild = client.rebuild_graph()
        assert rebuild.status is ToolStatus.AWAITING_REVIEW
        assert rebuild.data["estimate"]["model_calls"] == 0
    assert model.prompts == []
    assert not (tmp_path / "state" / "ingest" / "graph").exists()


def test_a_cancelled_job_resumes_without_redoing_finished_papers(tmp_path, guarded):
    folder = tmp_path / "papers"
    folder.mkdir()
    (folder / "10.5555_first.pdf").write_bytes(smoke.text_pdf("FIRST doi:10.5555/first " + SENTENCE))
    (folder / "10.5555_second.pdf").write_bytes(smoke.text_pdf("SECOND doi:10.5555/second " + SENTENCE))
    state: dict = {}

    def on_call(prompt):
        if "SECOND" in prompt and not state.get("cancelled"):
            state["cancelled"] = True
            state["client"].cancel_ingest(state["job"])

    model = ExtractModel(on_call=on_call)
    service = embedded_ingest.IngestService(tmp_path / "state", model, papers=_papers(tmp_path),
                                            trusted_folders=[folder])
    from lit_fakes import als_user_ctx

    plan = service.plan_folder(als_user_ctx(), folder, dry_run=False)
    assert plan.status is ToolStatus.AWAITING_REVIEW, plan.data
    assert plan.data["estimate"]["papers"] == 2
    started = service.approve(plan.data["approval_id"])
    state["job"] = started.data["job_id"]
    state["client"] = type("C", (), {"cancel_ingest": lambda self, j: service.cancel(j)})()
    first_run = service.wait(state["job"], timeout=120)
    assert first_run["state"] == "cancelled", first_run
    assert [v["filename"] for v in first_run["verdicts"]] == ["10.5555_first.pdf"]
    first_calls = sum("FIRST" in p for p in model.prompts)

    assert service.resume(state["job"]).status is ToolStatus.OK
    second_run = service.wait(state["job"], timeout=120)
    assert second_run["state"] == "completed", second_run
    assert sum("FIRST" in p for p in model.prompts) == first_calls  # finished paper not redone (B5)
    assert [v.get("resumed", False) for v in second_run["verdicts"]] == [True, False]
    assert sorted(service.ledger()) == ["10.5555/first", "10.5555/second"]
    service.close()


def _papers(tmp_path):
    from app.public import _paper_services

    http = httpx.Client(transport=smoke.openalex_transport())
    from app.modules.literature import openalex as oa

    settings = oa.OpenAlexSettings.from_mapping({})
    return _paper_services(tmp_path / "state", http, settings,
                           oa.OpenAlexClient(http, cache=oa.ResponseCache(":memory:"), breaker=oa.QuotaBreaker(),
                                             settings=settings))


def test_folder_intake_is_limited_to_trusted_folders(tmp_path, guarded):
    trusted, other = tmp_path / "trusted", tmp_path / "other"
    trusted.mkdir()
    other.mkdir()
    (trusted / "10.5555_a.pdf").write_bytes(smoke.text_pdf(SENTENCE))
    (trusted / "notes.pdf").write_bytes(b"%PDF-1.4 not really")
    (other / "10.5555_b.pdf").write_bytes(smoke.text_pdf(SENTENCE))
    model = ExtractModel()
    with _client(tmp_path, model, folders=[trusted]) as client:
        assert client.ingest_folder(other).error_code is ErrorCode.DENIED  # outside the trusted folders (B9)
        assert client.ingest_folder(trusted / ".." / "other").error_code is ErrorCode.DENIED
        dry = client.ingest_folder(trusted)
        assert dry.status is ToolStatus.OK and dry.data["dry_run"] is True
        assert {v["filename"] for v in dry.data["verdicts"]} == {"10.5555_a.pdf", "notes.pdf"}
        assert client.pending_approvals().data["approvals"] == []
    assert model.prompts == []
    assert not (tmp_path / "state" / "ingest" / "graph").exists()
    with public.make_client(model, state_dir=tmp_path / "s2", ingest=True) as untrusted:
        assert untrusted.ingest_folder(trusted).error_code is ErrorCode.DENIED  # no folder trusted at all


def test_reads_stay_safe_while_an_ingest_runs(tmp_path, bundled, guarded):
    with _client(tmp_path, ExtractModel(), graph=bundled) as client:
        client.store_paper_pdf(DOI, smoke.text_pdf(*([SENTENCE] * 6)))
        plan = client.ingest_paper(DOI)
        job = client.approve(plan.data["approval_id"]).data["job_id"]
        stop = threading.Event()

        def reader(_):
            seen = []
            while not stop.is_set():
                result = client.query_knowledge("polystyrene")
                assert result.status in (ToolStatus.OK, ToolStatus.EMPTY), result
                seen.append(result.status)
            return seen

        with ThreadPoolExecutor(4) as pool:
            futures = [pool.submit(reader, i) for i in range(4)]
            final = client.wait_for_ingest(job, timeout=120)
            stop.set()
            reads = [f.result() for f in futures]  # re-raises any reader failure (B10)
        assert final.data["state"] == "completed"
        assert all(reads)


def test_delegate_can_propose_an_ingest_but_never_run_one(tmp_path, guarded):
    class DelegateModel(ExtractModel):
        def bind_tools(self, tools, **kwargs):
            outer = self
            names = [getattr(t, "name", None) or (t.get("function") or t).get("name") for t in tools]
            if "ingest_propose_paper" not in names:  # the extractor's page agent (after the approval)
                return self

            class Bound:
                def invoke(self, messages, *a, **k):
                    from langchain_core.messages import AIMessage

                    outer.prompts.append("delegate")
                    if messages and getattr(messages[-1], "type", "") == "tool":
                        return AIMessage(content="I proposed the ingest; approve it to start.")
                    return AIMessage(content="", tool_calls=[{"name": "ingest_propose_paper", "args": {"work_id": DOI},
                                                              "id": "call-1", "type": "tool_call"}])
            return Bound()

    model = DelegateModel()
    with _client(tmp_path, model) as client:
        client.store_paper_pdf(DOI, smoke.text_pdf(SENTENCE))
        agent = public.create_literature_agent(client=client, chat_model=model)
        result = agent.delegate(f"Add {DOI} to my graph")
        assert result.status is ToolStatus.AWAITING_REVIEW, result
        [approval_id] = result.data["open_approvals"]
        assert not (tmp_path / "state" / "ingest" / "ledger.json").exists()  # proposing wrote nothing
        assert client.pending_approvals().data["approvals"][0]["approval_id"] == approval_id
        assert _done(client, approval_id)["verdicts"][0]["status"] == "ingested"


def test_ingest_options_are_checked_and_off_by_default(tmp_path):
    model = ExtractModel()
    with pytest.raises(ValueError, match="state_dir"):
        public.make_client(model, ingest=True)
    with pytest.raises(ValueError, match="ingest=True"):
        public.make_client(model, state_dir=tmp_path / "s", ingest_folders=[tmp_path])
    with pytest.raises(ValueError, match="existing directories"):
        public.make_client(model, state_dir=tmp_path / "s", ingest=True, ingest_folders=[tmp_path / "nope"])
    with public.make_client(model, state_dir=tmp_path / "s") as client:
        assert client.info()["ingest"] is False
        assert client.ingest_paper(DOI).error_code is ErrorCode.UNAVAILABLE
        assert not any(name.startswith("ingest_") for name in client.info()["tools"])
    with public.make_client(model, state_dir=tmp_path / "s", ingest=True) as client:
        info = client.info()
        assert info["ingest"] is True and info["graph_ids"] == []
        assert {"ingest_propose_paper", "ingest_propose_folder", "ingest_job_status"} <= set(info["tools"])
        assert client.query_knowledge("x").error_code is not None or client.query_knowledge("x").status in (
            ToolStatus.EMPTY, ToolStatus.UNAVAILABLE)


def test_hashing_encoder_ranks_near_names_first():
    import numpy as np

    vecs = embedded_ingest.hashing_encoder(["polystyrene", "poly-styrene", "graphene"])
    unit = vecs / np.linalg.norm(vecs, axis=1, keepdims=True)
    assert unit[0] @ unit[1] > unit[0] @ unit[2]


def test_live_retrieval_rebuilds_when_the_graph_list_or_a_file_changes(tmp_path):
    import asyncio
    import os

    from app.modules.contracts.errors import ContractError
    from app.modules.embedded import LiveRetrieval

    files: list[Path] = []
    built: list[tuple[str, ...]] = []

    class Service:
        def __init__(self):
            self.calls = 0

        async def query(self, question, **kwargs):
            self.calls += 1
            return built[-1]

    def build(paths):
        built.append(paths)
        return Service()

    live = LiveRetrieval(lambda: list(files), build)
    with pytest.raises(ContractError):
        asyncio.run(live.query("q"))  # no graph yet: unavailable
    graph = tmp_path / "g.json"
    graph.write_text("{}")
    files.append(graph)
    assert asyncio.run(live.query("q")) == (str(graph),)
    assert asyncio.run(live.query("q")) == (str(graph),) and len(built) == 1  # unchanged: reused
    os.utime(graph, ns=(1, graph.stat().st_mtime_ns + 10_000_000))  # the file was replaced
    asyncio.run(live.query("q"))
    assert len(built) == 2 and live.calls == 3
