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
    assert [(v["filename"], v["status"]) for v in first_run["verdicts"]] == [
        ("10.5555_first.pdf", "ingested"), ("10.5555_second.pdf", "cancelled")]  # the stopped paper shows (A6)
    # The page in flight when the cancel came finished and was kept (A3): resuming makes no call for it.
    assert first_run["verdicts"][1]["pages_done"] == 1 and first_run["verdicts"][1]["pages"] == 1
    second_calls = sum("SECOND" in p for p in model.prompts)
    first_calls = sum("FIRST" in p for p in model.prompts)

    assert service.resume(state["job"]).status is ToolStatus.OK
    second_run = service.wait(state["job"], timeout=120)
    assert second_run["state"] == "completed", second_run
    assert sum("FIRST" in p for p in model.prompts) == first_calls  # finished paper not redone (B5)
    assert sum("SECOND" in p for p in model.prompts) == second_calls  # nor its finished page (A3)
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


# ---------------------------------------------------------------------------------------------
# Restart, budget, removal, merge, offline DOI checks, job details, close (forge's second list)
# ---------------------------------------------------------------------------------------------

REPO = Path(__file__).resolve().parents[2]
MERGE_ASK = "We have just extracted a new term"


class PaperModel(ExtractModel):
    """Extracts a term chosen by a marker in the page (``FIRST``/``SECOND``/...), answers merge checks.

    ``fail(prompt)`` may raise to simulate a provider error for that call.
    """

    def __init__(self, terms=None, *, merge_answer=True, fail=None, on_call=None):
        super().__init__(on_call=on_call)
        self.terms = terms or {"FIRST": "polystyrene", "SECOND": "poly-styrene"}
        self.merge_answer = merge_answer
        self.fail = fail

    def invoke(self, messages, *args, **kwargs):
        from langchain_core.messages import AIMessage

        prompt = "\n".join(str(getattr(m, "content", m)) for m in (messages if isinstance(messages, list) else [messages]))
        if self.fail is not None:
            self.fail(prompt)
        if MERGE_ASK in prompt:
            with self.lock:
                self.prompts.append(prompt)
            first = prompt.split("\n- ", 1)[1].split("\n", 1)[0].strip() if "\n- " in prompt else "None"
            return AIMessage(content=first if self.merge_answer else "None")
        for marker, term in self.terms.items():
            if marker in prompt:
                self.term = term
                break
        return super().invoke(messages, *args, **kwargs)


def _folder(tmp_path, *markers, name="papers"):
    folder = tmp_path / name
    folder.mkdir()
    for marker in markers:
        slug = marker.lower()
        (folder / f"10.5555_{slug}.pdf").write_bytes(smoke.text_pdf(f"{marker} doi:10.5555/{slug} " + SENTENCE))
    return folder


def _graph(tmp_path, state="state"):
    return json.loads((tmp_path / state / "ingest" / "graph" / "f2w_ingested.json").read_text())


def _names(graph):
    return sorted(n["name"].lower() for n in graph["things"] if n.get("name"))


def test_every_ingested_paper_is_in_the_graph_and_removal_takes_one_out(tmp_path, guarded):
    folder = _folder(tmp_path, "FIRST", "SECOND", "THIRD")
    model = PaperModel({"FIRST": "polystyrene", "SECOND": "graphene", "THIRD": "fullerene"})
    with _client(tmp_path, model, folders=[folder]) as client:
        plan = client.ingest_folder(folder, dry_run=False, doi_check="filename")
        status = _done(client, plan.data["approval_id"])
        assert {"polystyrene", "graphene", "fullerene"} <= set(_names(_graph(tmp_path)))  # not only the last paper
        assert status["graph"]["entities_added"] == len(_graph(tmp_path)["things"]) > 0  # job details (end)
        assert all(v["status"] == "ingested" and v["terms"] >= 1 and "model_calls" in v for v in status["verdicts"])

        removal = client.remove_paper("https://doi.org/10.5555/SECOND")
        assert removal.status is ToolStatus.AWAITING_REVIEW, removal  # behind the same approval (B7)
        assert "graphene" in _names(_graph(tmp_path))
        removed = _done(client, removal.data["approval_id"])
        assert removed["verdicts"][0]["status"] == "removed"
        assert removed["graph"]["entities_added"] < 0
        assert "graphene" not in _names(_graph(tmp_path))
        assert {"polystyrene", "fullerene"} <= set(_names(_graph(tmp_path)))
        assert all(h["name"].lower() != "graphene" for h in (client.query_knowledge("graphene").data or {}).get(
            "hits", []) if h["graph_id"] == "f2w_ingested")
        assert client.remove_paper("10.5555/never").error_code is ErrorCode.NOT_FOUND
        info = client.info()["ingest_graph"]
        assert info["graph_id"] == "f2w_ingested" and info["papers"] == 2 and info["exists"] is True
        assert info["trusted_folders"] == [str(folder.resolve())]
        assert info["nodes"] == len(_graph(tmp_path)["things"])


def test_max_model_calls_pauses_the_job_and_resume_continues_it(tmp_path, guarded):
    folder = _folder(tmp_path, "FIRST", "SECOND")
    model = PaperModel()
    with _client(tmp_path, model, folders=[folder]) as client:
        plan = client.ingest_folder(folder, dry_run=False, doi_check="filename", max_model_calls=1)
        assert plan.data["max_model_calls"] == 1
        job = client.approve(plan.data["approval_id"]).data["job_id"]
        paused = client.wait_for_ingest(job, timeout=120)
        assert paused.data["state"] == "paused", paused.data
        assert paused.data["used"]["model_calls"] == 1 == len(model.prompts)  # never more than the limit
        assert "max_model_calls" in paused.data["pause_reason"]
        assert paused.status is ToolStatus.PARTIAL and "resume_ingest" in paused.warnings[0]
        assert not any(v["status"].startswith("failed") for v in paused.data["verdicts"])  # paused, not failed
        stopped = [v for v in paused.data["verdicts"] if v["status"] == "paused"]
        assert stopped and {"pages_done", "pages", "model_calls"} <= set(stopped[0])  # A6
        again = client.resume_ingest(job)  # the limit is per run: one more call, enough for the second paper
        assert again.status is ToolStatus.OK
        done = client.wait_for_ingest(job, timeout=120).data
        assert len(model.prompts) == 2
        assert done["state"] == "completed", done
        assert [v["status"] for v in done["verdicts"]] == ["ingested", "ingested"]
        assert done["used"]["model_calls"] == len(model.prompts)


@pytest.mark.parametrize("error", ["budget_exhausted", "http_402", "quota_429"])
def test_a_spent_budget_pauses_the_job_without_failing_the_paper(tmp_path, guarded, error):
    folder = _folder(tmp_path, "FIRST", "SECOND")
    spent = threading.Event()

    class Http(Exception):
        def __init__(self, status, text):
            super().__init__(text)
            self.status_code = status

    def fail(prompt):
        if "SECOND" in prompt and not spent.is_set():
            spent.set()
        if spent.is_set() and not refilled.is_set():
            raise {"budget_exhausted": public.BudgetExhausted("daily cap"),
                   "http_402": Http(402, "payment required"),
                   "quota_429": Http(429, "daily token quota exceeded for this key")}[error]

    refilled = threading.Event()
    model = PaperModel(fail=fail)
    with _client(tmp_path, model, folders=[folder]) as client:
        job = client.approve(client.ingest_folder(folder, dry_run=False, doi_check="filename"
                                                  ).data["approval_id"]).data["job_id"]
        paused = client.wait_for_ingest(job, timeout=120).data
        assert paused["state"] == "paused", paused
        assert [(v["filename"], v["status"]) for v in paused["verdicts"]] == [
            ("10.5555_first.pdf", "ingested"), ("10.5555_second.pdf", "paused")]  # the second is paused, not failed
        assert "budget" in paused["pause_reason"]
        refilled.set()  # the next day
        client.resume_ingest(job)
        done = client.wait_for_ingest(job, timeout=120).data
        assert done["state"] == "completed", done
        assert [v["status"] for v in done["verdicts"]] == ["ingested", "ingested"]
        assert done["verdicts"][0]["resumed"] is True


def test_a_plain_rate_limit_or_provider_error_is_not_a_budget_stop(tmp_path, guarded):
    class Http(Exception):
        def __init__(self, status, text):
            super().__init__(text)
            self.status_code = status

    assert not embedded_ingest.is_budget_error(Http(429, "rate limit exceeded, retry in 2s"))
    assert not embedded_ingest.is_budget_error(RuntimeError("connection reset"))
    assert embedded_ingest.is_budget_error(RuntimeError("cap"), lambda exc: "cap" in str(exc))

    def fail(prompt):
        raise RuntimeError("upstream 500")

    with _client(tmp_path, PaperModel(fail=fail)) as client:
        client.store_paper_pdf(DOI, smoke.text_pdf("FIRST " + SENTENCE))
        job = client.approve(client.ingest_paper(DOI).data["approval_id"]).data["job_id"]
        result = client.wait_for_ingest(job, timeout=120)
        [verdict] = result.data["verdicts"]
        assert verdict["status"] == "failed:model" and "upstream 500" in verdict["error"], verdict
        assert verdict["retryable"] is True and result.data["papers_failed"] == 1
        assert result.status is ToolStatus.PARTIAL and "retries" in result.warnings[0]
        assert not (tmp_path / "state" / "ingest" / "ledger.json").exists()


def test_merge_terms_is_planned_approved_and_applied_as_aliases(tmp_path, guarded):
    folder = _folder(tmp_path, "FIRST", "SECOND")
    model = PaperModel({"FIRST": "polystyrene", "SECOND": "polystyrol"})
    with _client(tmp_path, model, folders=[folder]) as client:
        _done(client, client.ingest_folder(folder, dry_run=False, doi_check="filename").data["approval_id"])
        assert {"polystyrene", "polystyrol"} <= set(_names(_graph(tmp_path)))  # the free fold leaves these: two nodes
        calls_before = len(model.prompts)
        plan = client.merge_terms()
        assert plan.status is ToolStatus.AWAITING_REVIEW, plan
        assert plan.data["estimate"]["model_calls"] == 1 and len(model.prompts) == calls_before  # no model to plan
        done = _done(client, plan.data["approval_id"])
        assert done["verdicts"][0]["terms_merged"] == 1 and done["used"]["model_calls"] == 1
        graph = _graph(tmp_path)
        [kept] = [n for n in _names(graph) if n in ("polystyrene", "polystyrol")]  # one node now
        other = ({"polystyrene", "polystyrol"} - {kept}).pop()
        node = next(n for n in graph["things"] if n.get("name", "").lower() == kept)
        assert f'"{other}"' in json.dumps(node).lower()  # the variant is kept as an alias
        assert client.info()["ingest_graph"]["aliases"] == 1
        assert done["graph"]["entities_added"] < 0


def test_offline_doi_checks_and_a_failing_registry_is_retryable(tmp_path, guarded):
    folder = tmp_path / "papers"
    folder.mkdir()
    (folder / "any name.pdf").write_bytes(smoke.text_pdf("doi:10.5555/named " + SENTENCE))

    def down(request):
        raise httpx.ConnectTimeout("slow", request=request)

    with public.make_client(PaperModel(), state_dir=tmp_path / "state", ingest=True, ingest_folders=[folder],
                            http_client=httpx.Client(transport=httpx.MockTransport(down))) as client:
        online = client.ingest_folder(folder)
        [verdict] = online.data["verdicts"]
        assert verdict["status"] == "skipped:openalex_unreachable" and verdict["retryable"] is True, verdict
        assert online.data["retryable"] == 1 and any("retryable" in w for w in online.warnings)
        assert client.ingest_folder(folder, doi_check="filename").data["verdicts"][0]["status"] == \
            "skipped:filename_mismatch"
        offline = client.ingest_folder(folder, doi_check="none")
        [verdict] = offline.data["verdicts"]
        assert verdict["status"] == "ready" and verdict["doi"] == "10.5555/named", verdict
        assert client.ingest_folder(folder, doi_check="maybe").error_code is ErrorCode.INVALID_INPUT


def test_close_stops_a_running_job_which_resumes_in_a_new_client(tmp_path, guarded):
    folder = _folder(tmp_path, "FIRST", "SECOND")
    started = threading.Event()

    def on_call(prompt):
        if "SECOND" in prompt:
            started.set()
            time.sleep(0.5)

    import time

    client = _client(tmp_path, PaperModel(on_call=on_call), folders=[folder])
    job = client.approve(client.ingest_folder(folder, dry_run=False, doi_check="filename"
                                              ).data["approval_id"]).data["job_id"]
    assert started.wait(60)
    client.close()  # waits for the in-flight call, then stops
    model = PaperModel()
    with _client(tmp_path, model, folders=[folder]) as again:
        [listed] = again.ingest_jobs().data["jobs"]
        assert listed["job_id"] == job and listed["state"] == "interrupted" and listed["resumable"] is True
        again.resume_ingest(job)
        done = again.wait_for_ingest(job, timeout=120).data
        assert done["state"] == "completed", done
        assert not any("FIRST" in p for p in model.prompts)  # the finished paper is not redone


CHILD = r'''
import json, sys, threading, time
from pathlib import Path
sys.path[:0] = [sys.argv[1], sys.argv[2]]
import httpx
from app import public
import smoke_installed_client as smoke

state, folder, marker = Path(sys.argv[3]), Path(sys.argv[4]), Path(sys.argv[5])

class Model:
    model_name = "child-model"
    def bind_tools(self, tools, **kw):
        return self
    def invoke(self, messages, *a, **k):
        from langchain_core.messages import AIMessage
        text = "\n".join(str(getattr(m, "content", m)) for m in (messages if isinstance(messages, list) else [messages]))
        if "SECOND" in text:
            marker.write_text("busy")
            time.sleep(3600)  # killed here
        body = {"terms": [{"term": "polystyrene", "definition": "d", "category": "Material",
                           "context": text[:200], "relations": []}], "snippets": []}
        return AIMessage(content=json.dumps(body))

client = public.make_client(Model(), state_dir=state, ingest=True, ingest_folders=[folder],
                            http_client=httpx.Client(transport=smoke.openalex_transport()))
plan = client.ingest_folder(folder, dry_run=False, doi_check="filename")
pending = client.ingest_folder(folder, dry_run=False, doi_check="filename")  # left for the next process
print(json.dumps({"job": client.approve(plan.data["approval_id"]).data["job_id"],
                  "pending": pending.data["approval_id"]}), flush=True)
time.sleep(3600)
'''


def test_approvals_and_jobs_survive_a_killed_process(tmp_path, guarded):
    import subprocess
    import time

    folder = _folder(tmp_path, "FIRST", "SECOND")
    state, marker = tmp_path / "state", tmp_path / "busy"
    proc = subprocess.Popen([sys.executable, "-c", CHILD, str(REPO), str(Path(__file__).parent), str(state),
                             str(folder), str(marker)], stdout=subprocess.PIPE, text=True)
    try:
        ids = json.loads(proc.stdout.readline())
        deadline = time.monotonic() + 120
        while not marker.exists():
            assert time.monotonic() < deadline and proc.poll() is None, "the child never reached the second paper"
            time.sleep(0.1)
    finally:
        proc.kill()
        proc.wait()

    model = PaperModel()
    with _client(tmp_path, model, folders=[folder]) as client:  # "after the restart"
        [job] = client.ingest_jobs().data["jobs"]
        assert job["job_id"] == ids["job"] and job["state"] == "interrupted", job
        assert [v["filename"] for v in job["verdicts"]] == ["10.5555_first.pdf"]
        assert [a["approval_id"] for a in client.pending_approvals().data["approvals"]] == [ids["pending"]]
        assert client.resume_ingest(ids["job"]).status is ToolStatus.OK  # no new approval
        done = client.wait_for_ingest(ids["job"], timeout=120).data
        assert done["state"] == "completed", done
        assert [v.get("resumed", False) for v in done["verdicts"]] == [True, False]
        assert not any("FIRST" in p for p in model.prompts) and any("SECOND" in p for p in model.prompts)
        assert client.reject(ids["pending"]).status is ToolStatus.OK


def test_the_ingest_path_never_changes_the_environment(tmp_path, guarded, monkeypatch):
    import os
    import types

    from app.modules.term_extractor import merge_index

    monkeypatch.delenv("OMP_NUM_THREADS", raising=False)
    fake = types.SimpleNamespace(IndexFlatIP=lambda dim: ("faiss", dim))
    monkeypatch.setitem(sys.modules, "faiss", fake)
    assert merge_index._open_faiss_index(4, use_faiss=True) == ("faiss", 4)
    assert isinstance(merge_index._open_faiss_index(4, use_faiss=False), merge_index._NumpyIPIndex)
    assert "OMP_NUM_THREADS" not in os.environ  # an explicit choice never touches the environment
    before = dict(os.environ)
    with _client(tmp_path, PaperModel()) as client:
        client.store_paper_pdf(DOI, smoke.text_pdf("FIRST " + SENTENCE))
        _done(client, client.ingest_paper(DOI).data["approval_id"])
    assert dict(os.environ) == before
