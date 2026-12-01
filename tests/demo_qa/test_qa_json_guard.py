"""The chat decides "is this question about what retrieval found" in one place, from names, ids, categories, descriptions, paper
titles and aliases; a sufficient answer is not thrown away because the question's words are missing from node *names*.

Owner's report, 2026-11-30: an ordinary question got a paper-download offer instead of the answer. The real retrieval agent (lexical
backend) runs over a small plecos KG, the judge is scripted, the chat model is scripted; no network, no key, no real model. The turns
are the ones of the owner's 2026-11-25 session on ``plecos_test``, plus the two cases of the diagnosis (words only in descriptions,
a common name only in ``aliases``).
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import sys
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[0] / "contracts" / "legacy_ui"))
import _legacy_ui_harness as H  # noqa: E402

from app.modules.f2w_agent import api as api_mod  # noqa: E402
from app.modules.f2w_agent import retrieval_agent as ra  # noqa: E402
from app.modules.f2w_agent.multi_kg import ScoredHit  # noqa: E402
from tests.demo_qa.plecos_chat_kg import PLECOS_GRAPH, ScriptedChat  # noqa: E402

REAL_RETRIEVAL = ra.RetrievalAgent


class ScriptedJudge:
    """``krag.call_llm``: the verdict for the question found in the judge prompt (default: a sufficient answer), leeway text."""

    def __init__(self) -> None:
        self.verdicts: dict[str, dict] = {}
        self.labels: list[str] = []
        self.questions: list[str] = []

    async def __call__(self, cli, messages, label):  # noqa: ANN001
        self.labels.append(label)
        prompt = messages[-1]["content"]
        found = re.search(r"Question:\n(.*?)\n\nRetrieved Context:", prompt, re.S)
        question = found.group(1).strip() if found else ""
        self.questions.append(question)
        if label == "KG-RAG-leeway":
            return "Leeway text from the graph."
        verdict = self.verdicts.get(question) or {"sufficient": True, "answer": f"Grounded answer to: {question}", "missing_topics": []}
        return json.dumps(verdict)


@pytest.fixture
def env(monkeypatch, tmp_path):
    ctx = H.install(monkeypatch, tmp_path / "ws", HERE.parents[1])
    monkeypatch.setattr(api_mod, "RetrievalAgent", REAL_RETRIEVAL)
    monkeypatch.setenv("F2W_QA_OFFLINE_FALLBACK", "0")
    judge = ScriptedJudge()
    monkeypatch.setattr(ra.krag, "call_llm", judge)
    monkeypatch.setattr(ra.krag, "make_chat_client", lambda *a, **k: SimpleNamespace(model="scripted"))
    from app.modules.term_extractor import clients

    monkeypatch.setattr(clients, "make_chat_client", lambda *a, **k: ScriptedChat())
    (ctx.workspace / "storage" / "kg" / H.GRAPH_FILENAME).write_text(json.dumps(PLECOS_GRAPH), encoding="utf-8")
    return ctx, judge


def _client(ctx, kg_mode):
    return H.client_for(H.make_ui_app(ctx, kg_mode=kg_mode))


def _ask(client, question, *, session="s1", history=None):
    payload = {"message": question, "session_id": session}
    if history:
        payload["messages"] = history
    return client.post("/chat", json=payload).json()


# -- the turns of the owner's session (real retrieval, scripted judge) ---------------------------------------------------------

TURNS = [
    # (question, a node the answer must be built from)
    ("tell me about pleco catfish", "matkg:Loricariidae"),                                   # 'pleco' is only an alias, 'catfish' only in descriptions
    ("plecos make me think Loricariidae, tell me about them", "matkg:Loricariidae"),
    ("what is the largest measured catfish recorded in the KG", "matkg:LongestRecord"),
    ("can you find any measured lengths in the KG", "matkg:LongestRecord"),                  # no word of the question is in a node name
    ("what do plecos eat", "matkg:Loricariidae"),                                            # a common name found only through the alias
]


@pytest.mark.parametrize(("question", "node"), TURNS)
def test_a_sufficient_answer_stands_when_the_words_are_in_descriptions_or_aliases_not_in_names(env, question, node):
    ctx, judge = env
    body = _ask(_client(ctx, "json"), question)
    assert body["status"] == "answered" and body["sufficient"] is True, body["answer"]
    assert body["answer"] == f"Grounded answer to: {question}"
    assert node in body["node_ids"]
    assert body["pending"] is None and ctx.calls.get("download.search_candidates", 0) == 0   # no paper offer
    assert judge.labels == ["KG-RAG-judge"]                                                 # one judge call, nothing else


def test_a_follow_up_about_the_same_plecos_is_answered_not_offered_papers(env):
    ctx, judge = env
    client = _client(ctx, "json")
    first = _ask(client, "tell me about pleco catfish")
    assert first["status"] == "answered"
    history = [{"role": "user", "content": "tell me about pleco catfish"}, {"role": "assistant", "content": first["answer"]}]
    body = _ask(client, "tell me more about bristelnose plecos", history=history)           # the owner's spelling, an alias-only common name
    assert body["status"] == "answered" and body["pending"] is None, body["answer"]
    assert "matkg:Ancistrus" in body["node_ids"]
    assert ctx.calls.get("download.search_candidates", 0) == 0


# -- what the guard still catches ------------------------------------------------------------------------------------------------


def test_a_sufficient_answer_that_admits_the_asked_concept_is_missing_still_goes_to_the_paper_offer(env):
    ctx, judge = env
    question = "what is the most efficient pleco breeding configuration"
    judge.verdicts[question] = {"sufficient": True, "missing_topics": ["breeding configuration"],
                                "answer": "The knowledge graph lacks any breeding configuration; the retrieved nodes describe plecos only."}
    body = _ask(_client(ctx, "json"), question)
    assert body["status"] == "awaiting_download_decision" and body["pending"]["kind"] == "download"


def test_a_numeric_content_gap_the_judge_reports_still_goes_to_the_paper_offer(env):
    ctx, judge = env
    question = "how many pleco species have a measured value for oxygen consumption"
    judge.verdicts[question] = {"sufficient": False, "missing_topics": ["oxygen consumption of pleco species"], "answer": None}
    body = _ask(_client(ctx, "json"), question)
    assert body["status"] == "awaiting_download_decision" and body["pending"]["kind"] == "download"
    assert judge.labels == ["KG-RAG-judge"]                  # a numeric ask gets no leeway answer


def test_an_on_topic_conceptual_question_the_judge_cannot_fully_answer_gets_the_disclosed_leeway_answer(env):
    ctx, judge = env
    question = "which pleco species has the highest oxygen consumption"        # the judge says insufficient; the nodes are about plecos
    judge.verdicts[question] = {"sufficient": False, "missing_topics": ["oxygen consumption of pleco species"], "answer": None}
    body = _ask(_client(ctx, "json"), question)
    assert body["status"] == "answered" and body["answer"] == "Leeway text from the graph." and body["pending"] is None
    assert judge.labels == ["KG-RAG-judge", "KG-RAG-leeway"] and ctx.calls.get("download.search_candidates", 0) == 0


def test_an_explicit_request_for_papers_is_still_a_paper_search(env):
    ctx, judge = env
    body = _ask(_client(ctx, "json"), "find a paper about pleco catfish")
    assert body["status"] == "awaiting_download_decision"


def test_a_question_nothing_in_the_kg_is_about_is_still_answered_as_not_from_the_kg(env):
    ctx, judge = env
    body = _ask(_client(ctx, "json"), "What is the capital of France?")
    assert body["status"] == "answered" and body["answer"].startswith(api_mod.KG_NO_INFORMATION_SENTENCE)
    assert judge.labels == [] and ctx.calls.get("download.search_candidates", 0) == 0


# -- the shared token source, on the exact cases of the diagnosis -----------------------------------------------------------------


def _graph(nodes):
    return {"g": SimpleNamespace(nodes=nodes)}


def _hit(node_id, name, category="Thing"):
    return ScoredHit(id=node_id, graph_id="g", score=1.0, category=category, name=name)


ALIAS_ONLY = ("What do plecos eat?", [_hit("matkg:Loricariidae", "Loricariidae", "Taxon")],
              {"matkg:Loricariidae": {"name": "Loricariidae", "description": "Armoured catfish of South America.",
                                      "aliases": ["pleco", "plecos"]}})
DESCRIPTION_ONLY = ("What does the contrast depend on?",
                    [_hit("matkg:domain_purity", "domain purity", "Property"), _hit("matkg:photon_energy", "photon energy", "Parameter")],
                    {"matkg:domain_purity": {"name": "domain purity", "description": "The contrast between phases depends on it."},
                     "matkg:photon_energy": {"name": "photon energy", "description": "Tuned to an edge to raise the contrast."}})


@pytest.mark.parametrize(("question", "hits", "nodes"), [ALIAS_ONLY, DESCRIPTION_ONLY])
def test_off_domain_and_the_guard_read_the_same_words(question, hits, nodes):
    from app.modules.f2w_agent import topic_match

    assert ra._off_domain(question, hits, _graph(nodes)) is False        # aliases and descriptions count
    match = topic_match.match_topic(question, hits, _graph(nodes))
    assert match.decided and match.matched and not (set(match.missing) & set(match.matched))
    verdict = {"status": "success", "sufficient": True, "answer": "A grounded answer.", "selected": [h.id for h in hits],
               "selected_hits": [h.as_dict() for h in hits], "no_evidence": False, "missing_topics": [],
               "topic_words": {"matched": list(match.matched), "missing": list(match.missing)}}
    assert api_mod._json_graph_nodes_address_question(question, verdict) is True
    assert api_mod._json_graph_should_search_candidates(question, verdict) is False


def test_the_guard_trusts_the_retrieval_verdict_not_a_word_match_against_names():
    verdict = {"status": "success", "sufficient": True, "answer": "Plecos graze algae.", "selected": ["matkg:Loricariidae"],
               "no_evidence": False, "missing_topics": []}
    assert api_mod._json_graph_should_search_candidates("What do plecos eat?", verdict) is False
    assert api_mod._json_graph_should_search_candidates("What do plecos eat?", {**verdict, "off_domain": True, "no_evidence": True}) is True
    assert api_mod._json_graph_should_search_candidates("What do plecos eat?", {**verdict, "selected": []}) is True


def test_a_question_without_any_topic_word_is_not_decided_here():
    from app.modules.f2w_agent import topic_match

    hits = [_hit("matkg:Loricariidae", "Loricariidae", "Taxon")]
    assert topic_match.match_topic("tell me more", hits, _graph({})).decided is False
