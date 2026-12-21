"""Ingest cost and resume fixes from forge's live test (0.1.7: A1-A6, B1-B5, C1-C4, D1).

Offline: in-memory PDFs, fake LangChain models, a mock OpenAlex transport, no provider client and no socket.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
import re
import sys
import threading
import uuid

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import smoke_installed_client as smoke  # noqa: E402
from test_embedded_ingest import SENTENCE, _client, guarded  # noqa: E402,F401  # guarded: a fixture

from app import public  # noqa: E402
from app.modules import embedded_ingest  # noqa: E402
from app.modules.contracts.tools import ToolStatus  # noqa: E402
from app.modules.literature.acquire import AcquireResult  # noqa: E402
from app.modules.term_extractor.paper_fold import fold_paper_terms, name_key, split_abbreviation  # noqa: E402

pytest.importorskip("pypdfium2")

DOI = "10.5555/f2w.cost.1"
_PAGE = re.compile(r"PAGE(\d+)")


def _pages(n: int) -> bytes:
    return smoke.text_pdf(*(f"PAGE{i} {SENTENCE}" for i in range(1, n + 1)))


def _messages(value):
    return value if isinstance(value, list) else [value]


def _text(messages) -> str:
    return "\n".join(str(getattr(m, "content", m)) for m in messages)


class PageModel:
    """One call per page: the page agent gets a JSON term list back (no tool call); records the page of each call."""

    def __init__(self, *, block=None) -> None:
        self.pages: list[int] = []
        self.lock = threading.Lock()
        self.block = block
        self.model_name = "page-model"

    def bind_tools(self, tools, **kwargs):
        return self

    def invoke(self, value, *args, **kwargs):
        from langchain_core.messages import AIMessage

        match = _PAGE.search(_text(_messages(value)))
        with self.lock:
            self.pages.append(int(match.group(1)) if match else 0)
        if self.block is not None:
            self.block()
        page = match.group(1) if match else "0"
        body = {"terms": [{"term": f"material {page}", "definition": "A polymer.", "category": "Material",
                           "context": SENTENCE, "relations": []}]}
        reply = AIMessage(content=json.dumps(body))
        reply.usage_metadata = {"input_tokens": 1000, "output_tokens": 50, "total_tokens": 1050}
        return reply


class ToolModel:
    """A tool-calling page agent: registers the page's terms in its first reply, then answers ``DONE``.

    ``always_tools`` keeps asking for tools (a runaway agent) to exercise the per-page turn cap.
    """

    def __init__(self, terms=None, *, always_tools: bool = False) -> None:
        self.terms = terms or [{"term": "polystyrene", "category": "Material",
                                "relations": [{"relation": "processed_by", "related_term": "annealing"}]}]
        self.always_tools = always_tools
        self.bound: list[list[str]] = []
        self.calls: list[int] = []
        self.lock = threading.Lock()
        self.model_name = "tool-model"

    def bind_tools(self, tools, **kwargs):
        self.bound.append(sorted(t.name for t in tools))
        return self

    def invoke(self, value, *args, **kwargs):
        from langchain_core.messages import AIMessage, HumanMessage

        messages = _messages(value)
        match = _PAGE.search(_text(messages))
        with self.lock:
            self.calls.append(int(match.group(1)) if match else 0)
        first_turn = isinstance(messages[-1], HumanMessage)
        if first_turn or self.always_tools:
            calls = [{"name": "register_term", "id": f"call-{uuid.uuid4().hex[:8]}",
                      "args": {"definition": "From the page.", "context": SENTENCE, **term}} for term in self.terms]
            reply = AIMessage(content="", tool_calls=calls)
        else:
            reply = AIMessage(content="DONE")
        reply.usage_metadata = {"input_tokens": 2000, "output_tokens": 300, "total_tokens": 2300}
        return reply


def _plan_and_run(client, **kw):
    plan = client.ingest_paper(DOI, **kw)
    assert plan.status is ToolStatus.AWAITING_REVIEW, plan
    job = client.approve(plan.data["approval_id"]).data["job_id"]
    return plan, job, client.wait_for_ingest(job, timeout=120)


# -- A3 / A4 / A6: a paper bigger than one run's limit finishes over several runs, no page redone --------------------


@pytest.mark.parametrize("workers", [1, 4])
def test_a_paper_over_the_limit_pauses_at_a_page_and_resumes_at_the_next(tmp_path, guarded, caplog, workers):
    model = PageModel()
    caplog.set_level(logging.INFO)
    with _client(tmp_path, model, pages_in_parallel=workers) as client:
        assert client.store_paper_pdf(DOI, _pages(7)).status is ToolStatus.OK
        plan, job, first = _plan_and_run(client, max_model_calls=3)
        assert plan.data["estimate"]["exceeds_limit"] is True  # A5: said before the approval
        assert plan.data["estimate"]["runs_needed"] == 5  # 14 expected calls (2 a page) / 3 a run
        assert any("runs" in w for w in plan.warnings)
        assert first.data["state"] == "paused", first.data
        assert len(model.pages) == 3  # A4: no call after the limit, whatever was queued
        [verdict] = first.data["verdicts"]
        assert verdict["status"] == "paused" and verdict["pages"] == 7  # A6
        assert verdict["pages_done"] == 3 and verdict["model_calls"] == 3
        assert "paused at page 3/7" in verdict["detail"]
        noisy = [r for r in caplog.records if r.levelno >= logging.WARNING and r.name.startswith("app.")]
        assert noisy == [], [r.getMessage() for r in noisy]  # A4: no "failed" line for an expected stop

        runs = 1
        status = first
        while status.data["state"] == "paused":
            client.resume_ingest(job)  # per run: 3 more calls
            status = client.wait_for_ingest(job, timeout=120)
            runs += 1
        assert status.data["state"] == "completed", status.data
        assert runs == 3  # 7 pages at 3 calls a run
        assert sorted(model.pages) == [1, 2, 3, 4, 5, 6, 7]  # every page read once: none redone (A3)
        [done] = status.data["verdicts"]
        assert done["status"] == "ingested" and done["resumed_at_page"] == 6
        assert done["model_calls_total"] == 7
        assert {f"material {i}" for i in range(1, 8)} <= {
            h["name"].lower() for h in client.query_knowledge("material", limit=20).data["hits"]}


def test_a_spent_budget_mid_paper_keeps_the_finished_pages(tmp_path, guarded, caplog):
    refused = threading.Event()

    def block():
        if refused.is_set():
            raise public.BudgetExhausted("daily cap reached")

    model = PageModel(block=block)
    original = model.invoke

    def invoke(value, *args, **kwargs):
        reply = original(value, *args, **kwargs)
        if len(model.pages) == 2:
            refused.set()  # the provider's daily cap hits after two pages
        return reply

    model.invoke = invoke  # type: ignore[method-assign]
    caplog.set_level(logging.INFO)
    with _client(tmp_path, model, pages_in_parallel=1) as client:
        client.store_paper_pdf(DOI, _pages(4))
        _, job, paused = _plan_and_run(client)
        assert paused.data["state"] == "paused" and "budget" in paused.data["pause_reason"]
        [verdict] = paused.data["verdicts"]
        assert verdict["status"] == "paused" and verdict["pages_done"] == 2
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING and r.name.startswith("app.")]
        refused.clear()
        client.resume_ingest(job)
        done = client.wait_for_ingest(job, timeout=120).data
        assert done["state"] == "completed", done
        assert model.pages.count(1) == 1 and model.pages.count(2) == 1  # finished pages not redone


# -- A1 / A2: lexical mode by default, about two calls a page; the turn cap --------------------------------------


def test_lexical_mode_offers_only_register_term_and_takes_two_calls_a_page(tmp_path, guarded):
    model = ToolModel()
    with _client(tmp_path, model) as client:
        client.store_paper_pdf(DOI, _pages(3))
        plan, _, status = _plan_and_run(client)
        assert plan.data["estimate"]["merge_during_extraction"] is False
        assert status.data["state"] == "completed", status.data
        assert model.bound and all(tools == ["register_term"] for tools in model.bound)
        assert len(model.calls) == 6 == plan.data["estimate"]["model_calls"]  # A1: the estimate is the count here
        low, high = plan.data["estimate"]["model_calls_range"]
        assert low <= len(model.calls) <= high


def test_the_turn_cap_bounds_a_runaway_page_agent(tmp_path, guarded):
    model = ToolModel(always_tools=True)
    with _client(tmp_path, model) as client:
        client.store_paper_pdf(DOI, _pages(2))
        plan, _, status = _plan_and_run(client)
        assert status.data["state"] == "completed", status.data
        assert len(model.calls) == 2 * embedded_ingest.LEXICAL_TURNS_CAP
        assert len(model.calls) <= plan.data["estimate"]["model_calls_range"][1]


def test_merge_mode_keeps_the_merge_tools_and_estimates_its_cost(tmp_path, guarded):
    model = ToolModel()
    with _client(tmp_path, model) as client:
        client.store_paper_pdf(DOI, _pages(7))
        lexical = client.ingest_paper(DOI).data["estimate"]
        merge = client.ingest_paper(DOI, merge_during_extraction=True).data["estimate"]
        assert merge["merge_during_extraction"] is True
        assert merge["model_calls"] == embedded_ingest.MERGE_MODE_CALLS_PER_PAGE * 7  # forge measured 96 on 7 pages
        assert 96 * 0.5 <= merge["model_calls"] <= 96 * 1.5  # A1: within +-50% of forge's measured run
        assert lexical["model_calls"] == 14
        _, _, status = _plan_and_run(client, merge_during_extraction=True, max_pages=1)
        assert status.data["state"] == "completed", status.data
        assert "fuzzy_merge_term" in model.bound[-1] and "register_term" in model.bound[-1]


#: Forge's real-model run of 0.1.7 (lbl/qwen-3.8-flash-next-medium, lexical mode, 4 pages in parallel): the planned
#: paper's page and character counts, then the calls and tokens it took. Numbers only; no paper text.
MEASURED = [
    # doi, pages, chars, calls, tokens
    ("10.1038/ncomms3122", 7, 39352, 15, 150480),
    ("10.1088/0034-4885/76/5/056502", 110, 292736, 241, 2243309),
    ("10.1002/adma.202203379", 31, 53988, 60, 481319),
]


@pytest.mark.parametrize("doi,pages,chars,calls,tokens", MEASURED)
def test_the_lexical_estimate_matches_forges_measured_run(doi, pages, chars, calls, tokens):
    from app.modules.term_extractor.schema import SchemaHelper

    paper = embedded_ingest.PlannedPaper.load({"key": doi, "filename": "p.pdf", "path": "p.pdf", "sha256": "0",
                                               "doi": doi, "status": "ready", "pages": pages, "text_pages": pages,
                                               "code_pages": 0, "chars": chars})
    schema_chars = len(SchemaHelper(schema_path=embedded_ingest.SCHEMA_PATH).get_schema_context_for_llm())
    estimate = embedded_ingest.estimate([paper], schema_chars)
    assert abs(estimate["model_calls"] / calls - 1) <= 0.15  # measured: within 10%
    assert abs(estimate["tokens"] / tokens - 1) <= 0.3  # A1 asks for +-50%; calibrated to 77-99%
    low, high = estimate["model_calls_range"]
    assert low <= calls <= high


def test_max_pages_reads_only_the_first_pages(tmp_path, guarded):
    model = PageModel()
    with _client(tmp_path, model) as client:
        client.store_paper_pdf(DOI, _pages(5))
        plan, _, status = _plan_and_run(client, max_pages=2)
        assert plan.data["estimate"]["pages"] == 2 and plan.data["estimate"]["model_calls"] == 4
        assert sorted(model.pages) == [1, 2]
        [verdict] = status.data["verdicts"]
        assert verdict["pages_read"] == 2 and verdict["pages_done"] == 2 and verdict["pages"] == 5
        assert client.ingest_paper(DOI, max_pages=0).status is ToolStatus.INVALID


# -- C1-C4 / D1: the within-paper fold ------------------------------------------------------------------------------


def test_the_verdict_reports_terms_and_relations_after_the_fold(tmp_path, guarded):
    terms = [{"term": "tar balls", "category": "Material",
              "relations": [{"relation": "related_to", "related_term": "brown carbon"}]},
             {"term": "tar balls (TBs)", "category": "Compound",
              "relations": [{"relation": "related_to", "related_term": "brown carbon"}]},
             {"term": "brown carbon", "category": "Material",
              "relations": [{"relation": "contains", "related_term": "TBs"}]}]
    model = ToolModel(terms)
    text = "Smoke particles include tar balls (TBs) and brown carbon. " + SENTENCE
    with _client(tmp_path, model) as client:
        client.store_paper_pdf(DOI, smoke.text_pdf(text))
        _, _, status = _plan_and_run(client)
        [verdict] = status.data["verdicts"]
        assert verdict["terms"] == 2, verdict["fold"]  # D1: after the fold, not the raw 3
        assert verdict["fold"]["folded"] == [["tar balls", "tar balls (TBs)"]]
        assert verdict["relations"] == 2 and verdict["related_to"] == 1 and verdict["related_to_share"] == 0.5
        assert status.data["graph"]["related_to_share"] == 0.5  # C4: in the job's graph summary
        graph = json.loads((tmp_path / "state" / "ingest" / "graph" / "f2w_ingested.json").read_text())
        assert all(node.get("category") != "Unknown" for node in graph["things"])  # C3


def test_fold_rules():
    text = "Smoke from the Las Conchas fire held tar balls (TBs). Later, type-B particles were seen."
    terms = [{"term": "tar balls", "category": "Material", "pages": [1]},
             {"term": "tar balls (TBs)", "category": "Compound", "pages": [2]},
             {"term": "TBs", "category": "Thing"},
             {"term": "type-B particles (TBs)", "category": "Material"},
             {"term": "Las Conchas fire", "category": "Phenomenon",
              "relations": [{"relation": "affects", "related_term": "air quality"},
                            {"relation": "causes", "related_term": "Las Conchas wildfire"}]},
             {"term": "Las Conchas wildfire", "category": "Process"}]

    def slot_range(slot):
        return {"affects": "Property"}.get(slot)

    out, report = fold_paper_terms(terms, text, classes=["Thing", "Material", "Compound", "Phenomenon", "Process",
                                                         "Property"], slot_range=slot_range)
    by_name = {t["term"]: t for t in out}
    assert set(by_name) == {"tar balls (TBs)", "type-B particles", "Las Conchas fire", "air quality"}
    assert by_name["tar balls (TBs)"]["category"] == "Compound"  # C3: the most specific category of the group
    assert set(by_name["tar balls (TBs)"]["aliases"]) == {"tar balls", "TBs"}  # C1
    assert by_name["type-B particles"]["flags"] == ["abbreviation_mismatch"]  # C2: TBs means tar balls here
    assert by_name["Las Conchas fire"]["aliases"] == ["Las Conchas wildfire"]  # C1: the paper's own variant
    assert by_name["Las Conchas fire"]["relations"] == [{"relation": "affects", "related_term": "air quality"}]
    assert by_name["air quality"]["category"] == "Property"  # C3: a relation target gets the slot's range class
    assert len(report.folded) == 2 and report.view()["folded_groups"] == 2


def test_name_helpers():
    assert split_abbreviation("tar balls (TBs)") == ("tar balls", "TBs")
    assert name_key("Tar-Balls") == name_key("tar ball") == "tar ball"
    assert name_key("glasses") == "glass"


# -- B1-B5 ----------------------------------------------------------------------------------------------------------


def test_closed_access_is_not_a_download_failure():
    tried = [{"url": "https://example.org/a.pdf", "status": "http_403"}]
    assert AcquireResult("10.1/x", "no_oa_pdf", attempts=tried, open_access={"openalex": False}).reason == \
        "not_open_access"  # B3: the URLs were guesses at a paywalled paper
    assert AcquireResult("10.1/x", "no_oa_pdf", attempts=tried, open_access={"openalex": False,
                                                                             "unpaywall": True}).reason == \
        "download_failed"
    assert AcquireResult("10.1/x", "no_oa_pdf", attempts=tried).reason == "download_failed"


@pytest.mark.parametrize(("reason", "status", "retryable"), [
    ("download_failed", ToolStatus.UNAVAILABLE, True), ("not_open_access", ToolStatus.ERROR, False)])
def test_ingest_paper_returns_the_no_pdf_details(tmp_path, guarded, reason, status, retryable):
    with _client(tmp_path, PageModel()) as client:
        service = client._ingest
        tried = [{"url": "https://example.org/a.pdf", "status": "http_403"}]
        result = AcquireResult("10.5555/x", "no_oa_pdf", attempts=tried if reason == "download_failed" else [],
                               lookups={"openalex": "ok", "unpaywall": "ok"},
                               open_access={"openalex": reason != "not_open_access"})

        def acquire(ctx, doi):
            return result

        service.papers.acquirer.acquire = acquire
        out = client.ingest_paper("10.5555/x")
        assert out.status is status and out.retryable is retryable  # B2: download_failed is retryable
        assert out.data["reason"] == reason  # B1: what read_paper returns
        assert out.data["lookups"] == {"openalex": "ok", "unpaywall": "ok"}
        assert out.data["open_url"] == "https://doi.org/10.5555/x"


def test_ingest_without_a_bundled_graph(tmp_path, guarded):
    model = PageModel()
    client = public.make_client(model, graph_source="json", state_dir=tmp_path / "state", ingest=True,
                                http_client=__import__("httpx").Client(transport=smoke.openalex_transport()))
    with client:
        client.store_paper_pdf(DOI, _pages(1))
        _, _, status = _plan_and_run(client)
        assert status.data["state"] == "completed"
        assert any(h["name"].lower() == "material 1" for h in client.query_knowledge("material").data["hits"])  # B4
    with pytest.raises(ValueError, match="graph_paths"):
        public.make_client(model, graph_source="json")


def test_pages_in_parallel_is_a_setting(tmp_path, guarded):
    with _client(tmp_path, PageModel(), pages_in_parallel=1) as client:
        assert client.info()["ingest_graph"]["pages_in_parallel"] == 1
    with pytest.raises(ValueError, match="pages_in_parallel"):
        _client(tmp_path, PageModel(), pages_in_parallel=0)


# -- forge's 20-paper run: a model outage pauses the job; a small model's cost is measured; cross-paper folds ------


class _Down(ConnectionRefusedError):
    """What a stopped Ollama or a closed tunnel raises."""


def _flaky(model, *, fail_when):
    """Wrap ``model.invoke``: raise ``fail_when()``'s exception (when it returns one) instead of answering."""
    original = model.invoke

    def invoke(value, *args, **kwargs):
        exc = fail_when(value)
        if exc is not None:
            raise exc
        return original(value, *args, **kwargs)

    model.invoke = invoke  # type: ignore[method-assign]
    return model


def test_a_model_outage_pauses_the_job_and_resume_reads_the_unread_pages(tmp_path, guarded, caplog):
    down = threading.Event()
    model = PageModel()
    answered: list[int] = []

    def fail_when(value):
        if down.is_set():
            return _Down("[Errno 61] Connection refused")
        match = _PAGE.search(_text(_messages(value)))
        answered.append(int(match.group(1)) if match else 0)
        if len(answered) == 2:
            down.set()  # the server goes away after two pages
        return None

    _flaky(model, fail_when=fail_when)
    caplog.set_level(logging.INFO)
    with _client(tmp_path, model, pages_in_parallel=1) as client:
        client.store_paper_pdf(DOI, _pages(6))
        _, job, paused = _plan_and_run(client)
        assert paused.data["state"] == "paused", paused.data
        assert "unavailable" in paused.data["pause_reason"] and "Connection refused" in paused.data["pause_reason"]
        [verdict] = paused.data["verdicts"]
        assert verdict["status"] == "paused" and verdict["pages_done"] == 2  # failed pages are not counted read
        assert paused.data["used"]["model_errors"] == embedded_ingest.UNAVAILABLE_PAUSE_AFTER  # then no more calls
        down.clear()
        client.resume_ingest(job)
        done = client.wait_for_ingest(job, timeout=120).data
        assert done["state"] == "completed", done
        assert sorted(answered) == [1, 2, 3, 4, 5, 6]  # every page answered once, none skipped
        names = {n["name"] for n in json.loads((tmp_path / "state" / "ingest" / "graph" /
                                                "f2w_ingested.json").read_text())["things"]}
        assert {f"material {i}" for i in range(1, 7)} <= names


def test_a_page_whose_calls_failed_is_left_unread_and_retried(tmp_path, guarded):
    broken = {"page": 2}
    model = _flaky(PageModel(), fail_when=lambda value: ValueError("bad reply") if f"PAGE{broken['page']} " in
                   _text(_messages(value)) else None)
    with _client(tmp_path, model, pages_in_parallel=1) as client:
        client.store_paper_pdf(DOI, _pages(3))
        _, job, status = _plan_and_run(client)
        [verdict] = status.data["verdicts"]
        assert verdict["status"] == "failed:extract" and verdict["retryable"] is True, verdict
        assert verdict["pages_failed"] == 1 and verdict["pages_done"] == 2 and "bad reply" in verdict["error"]
        assert status.data["resumable"] is True
        broken["page"] = 0
        client.resume_ingest(job)
        done = client.wait_for_ingest(job, timeout=120).data
        assert done["state"] == "completed" and done["verdicts"][-1]["status"] == "ingested", done
        assert done["resumable"] is False
        assert model.pages.count(1) == 1 and model.pages.count(3) == 1  # only the failed page is read again


def test_a_single_server_error_does_not_pause(tmp_path, guarded):
    failures = iter([_Down("blip")])
    model = _flaky(PageModel(), fail_when=lambda value: next(failures, None))
    with _client(tmp_path, model, pages_in_parallel=1) as client:
        client.store_paper_pdf(DOI, _pages(3))
        _, _, status = _plan_and_run(client)
        assert status.data["state"] == "completed", status.data  # the JSON fallback read the page


@pytest.mark.parametrize("exc,unavailable", [
    (_Down("refused"), True), (TimeoutError("timed out"), True), (ValueError("bad json"), False),
])
def test_unavailable_errors(exc, unavailable):
    assert embedded_ingest.is_unavailable_error(exc) is unavailable


def test_http_status_unavailable_errors():
    class Err(Exception):
        def __init__(self, status, text=""):
            super().__init__(text)
            self.status_code = status

    assert embedded_ingest.is_unavailable_error(Err(503))
    assert embedded_ingest.is_unavailable_error(Err(404, 'model "gemma4" not found, try pulling it first'))
    assert not embedded_ingest.is_unavailable_error(Err(400, "context length exceeded"))
    assert not embedded_ingest.is_unavailable_error(Err(404, "no such route"))


def test_plans_use_the_models_measured_cost_once_it_has_finished_enough_pages(tmp_path, guarded):
    model = ToolModel(always_tools=True)  # a small model: every page runs to the 4-call turn cap
    with _client(tmp_path, model) as client:
        client.store_paper_pdf(DOI, _pages(embedded_ingest.MEASURED_MIN_PAGES))
        first, _, status = _plan_and_run(client)
        assert status.data["state"] == "completed", status.data
        assert first.data["estimate"]["model_calls"] == 2 * embedded_ingest.MEASURED_MIN_PAGES  # built-in figure
        used = status.data["used"]["model_calls"]
        assert used == embedded_ingest.LEXICAL_TURNS_CAP * embedded_ingest.MEASURED_MIN_PAGES
        other = "10.5555/f2w.cost.2"
        client.store_paper_pdf(other, _pages(5))
        estimate = client.ingest_paper(other).data["estimate"]
        assert estimate["model_calls"] == embedded_ingest.LEXICAL_TURNS_CAP * 5  # measured on this model
        assert estimate["method"].startswith("measured on this model")
        assert client.ingest_paper(other, merge_during_extraction=True).data["estimate"]["model_calls"] == (
            embedded_ingest.MERGE_MODE_CALLS_PER_PAGE * 5)  # another mode keeps the built-in figure


def test_cross_paper_aliases():
    from app.modules.term_extractor.paper_fold import cross_paper_aliases

    names = ["RSoXS", "rsoxs", "Resonant soft X-ray scattering (RSoXS)", "resonant soft X-ray scattering",
             "RSoXS", "polycarbonate (PC)", "PC", "domain size", "domain sizes", "NEXAFS"]
    folds = cross_paper_aliases(names)
    keep = "Resonant soft X-ray scattering (RSoXS)"
    assert folds["rsoxs"] == keep and folds["resonant soft x-ray scattering"] == keep
    assert "pc" not in folds and "polycarbonate (pc)" not in folds  # a two-letter abbreviation is not trusted
    assert folds["domain sizes"] == "domain size" and "nexafs" not in folds
    assert cross_paper_aliases(["Total yield (TEY)", "total electron yield (TEY)", "TEY"]) == {}  # two long forms


def test_cross_paper_aliases_on_forges_real_names():
    """Names from forge's 20-paper RSoXS graph that 949b6f82 left as separate nodes."""
    from app.modules.term_extractor.paper_fold import cross_paper_aliases

    rsoxs = "resonant soft X-ray scattering (RSoXS)"
    polarized = "polarized resonant soft X-ray scattering (P-RSoXS)"
    folds = cross_paper_aliases([
        "RSoXS", "RSoXS", rsoxs, "Polarized resonant soft x-ray scattering (RSoXS)",  # one paper's own spelling
        polarized, "Polarized resonant soft X-ray scattering (P-RSoXS)", "P-RSoXS", "PRSoXS", "polarized RSoXS",
        "NEXAFS", "domain spacing"])
    assert folds["rsoxs"] == rsoxs  # a long form that only adds a qualifier is not a conflict
    assert {folds[n] for n in ("p-rsoxs", "prsoxs", "polarized rsoxs",
                               "polarized resonant soft x-ray scattering (rsoxs)")} == {polarized}
    assert rsoxs.lower() not in folds and "nexafs" not in folds and "domain spacing" not in folds
    assert len({rsoxs, *folds.values()}) == 2  # two terms: RSoXS and P-RSoXS
    assert cross_paper_aliases(["β", "ξ", "χ"]) == {}  # symbols have no ASCII key: never folded together
    assert name_key("β") != name_key("ξ")
    assert cross_paper_aliases(["PC 71 BM", "PC71BM", "PC71BM"]) == {"pc 71 bm": "PC71BM"}


def test_the_writable_graph_folds_names_across_papers(tmp_path, guarded):
    model = ToolModel([{"term": "RSoXS", "category": "ExperimentalTechnique", "relations": []}])
    with _client(tmp_path, model) as client:
        client.store_paper_pdf(DOI, _pages(1))
        _plan_and_run(client)
        model.terms = [{"term": "Resonant soft X-ray scattering (RSoXS)", "category": "ExperimentalTechnique",
                        "relations": []}, {"term": "rsoxs", "category": "ExperimentalTechnique", "relations": []}]
        other = "10.5555/f2w.cost.3"
        client.store_paper_pdf(other, smoke.text_pdf(f"PAGE1 Resonant soft X-ray scattering (RSoXS). {SENTENCE}"))
        plan = client.ingest_paper(other)
        job = client.approve(plan.data["approval_id"]).data["job_id"]
        assert client.wait_for_ingest(job, timeout=120).data["state"] == "completed"
        graph = json.loads((tmp_path / "state" / "ingest" / "graph" / "f2w_ingested.json").read_text())
        rsoxs = [n for n in graph["things"] if "rsoxs" in n["name"].lower()]
        assert [n["name"] for n in rsoxs] == ["Resonant soft X-ray scattering (RSoXS)"], rsoxs
        assert graph["f2w_ingest"]["cross_paper_folds"] == 1  # "RSoXS"; "rsoxs" folded within its own paper


def test_terms_left_at_the_schema_root_get_a_class():
    classes = ["Thing", "Material", "ConjugatedPolymer", "ExperimentalTechnique", "Property"]
    ranges = {"measured_by": "ExperimentalTechnique"}
    terms = [{"term": "P3HT film", "category": "Material",
              "relations": [{"relation": "measured_by", "related_term": "NEXAFS"}]},
             {"term": "NEXAFS", "category": "Thing"},
             {"term": "PM6", "category": "Polymer"},
             {"term": "a thing", "category": "Thing"}]
    folded, report = fold_paper_terms(terms, "", classes=classes, slot_range=ranges.get)
    by = {t["term"]: t for t in folded}
    assert by["NEXAFS"]["category"] == "ExperimentalTechnique"  # the range of the slot pointing at it
    assert by["PM6"]["category"] == "ConjugatedPolymer" and by["PM6"]["raw_category"] == "Polymer"  # by name
    assert by["a thing"]["category"] == "Thing" and "uncategorised" in by["a thing"]["flags"]
    assert report.view()["categorised"] == 2 and report.view()["uncategorised"] == 1


def test_a_json_reply_keeps_its_terms_while_another_page_registers(tmp_path, guarded):
    """Pages run in parallel share the term store: page 1's JSON reply arrives after page 2 registered its term.

    The page used to judge "my terms are registered" from the store having grown, so page 1's terms were dropped.
    """
    import time

    partial = tmp_path / "state" / "ingest" / "papers"

    def page_2_is_saved() -> bool:
        return any("material 2" in f.read_text() for f in partial.glob(".*.partial/terms.json"))

    model = PageModel()
    original = model.invoke

    def invoke(value, *args, **kwargs):
        reply = original(value, *args, **kwargs)
        if "PAGE1 " in _text(_messages(value)):
            deadline = time.monotonic() + 20
            while not page_2_is_saved() and time.monotonic() < deadline:
                time.sleep(0.02)
        return reply

    model.invoke = invoke  # type: ignore[method-assign]
    with _client(tmp_path, model, pages_in_parallel=2) as client:
        client.store_paper_pdf(DOI, _pages(2))
        _, _, status = _plan_and_run(client)
        assert status.data["state"] == "completed", status.data
        names = {n["name"] for n in json.loads((tmp_path / "state" / "ingest" / "graph" /
                                                "f2w_ingested.json").read_text())["things"]}
        assert {"material 1", "material 2"} <= names
