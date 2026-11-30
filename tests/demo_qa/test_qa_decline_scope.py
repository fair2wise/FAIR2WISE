"""A declined paper offer is scoped to the offer's own topic and ends with a new question (pilot 2026-11-30, bee874a6).

The owner asked "tell me about plecos" (offer), then "tell me about catfish" and was told "you've already indicated you don't want to
download a paper on this topic": the memory of a decline compared the 4-letter words of the questions, so "tell", "about" and "plecos"
overlapped "tell", "about" and "catfish" by two thirds. Replayed here in JSON mode (the UI default) through the chat route: the
retrieval agent is a stub that cannot answer, the download agent is the harness fake, so every turn ends in an offer unless the
decline memory stops it.
"""
from __future__ import annotations

from pathlib import Path
import sys

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[0] / "contracts" / "legacy_ui"))
import _legacy_ui_harness as H  # noqa: E402

from app.modules.f2w_agent import api as api_mod  # noqa: E402

ALREADY = "you've already indicated you don't want to download"


class CannotAnswer:
    """A retrieval agent whose KG has nothing on any question."""

    asked: list[str] = []

    def __init__(self, *args, **kwargs):
        pass

    async def reload_kg(self, graph_file, graph_source=None, **kwargs):
        return {"status": "reloaded", "graph_source_requested": graph_source, "graph_source_used": graph_source}

    def set_live_tiled(self, enabled, uri=None):
        return None

    async def query(self, question, *args, **kwargs):
        type(self).asked.append(str(question))
        return {"status": "success", "sufficient": False, "missing_topics": [str(question)], "selected": [], "no_evidence": True,
                "direct_evidence_count": 0, "graph_source_requested": "json", "graph_source_used": "json"}


@pytest.fixture
def chat(monkeypatch, tmp_path):
    ctx = H.install(monkeypatch, tmp_path / "ws", HERE.parents[1])
    CannotAnswer.asked = []
    monkeypatch.setattr(api_mod, "RetrievalAgent", CannotAnswer)
    client = H.client_for(H.make_ui_app(ctx, kg_mode="json"))

    def ask(message, session="s1"):
        return client.post("/chat", json={"message": message, "session_id": session}).json()
    return ask


def test_a_decline_of_one_topic_does_not_block_a_different_question_that_shares_only_filler_words(chat):
    first = chat("tell me about plecos")
    assert first["status"] == "awaiting_download_decision"
    declined = chat("no thanks")
    assert declined["pending"] is None
    second = chat("tell me about catfish")
    assert ALREADY not in second["answer"]
    assert second["status"] == "awaiting_download_decision" and second["pending"]["kind"] == "download"   # its own offer


def test_the_decline_ends_with_a_new_question_so_the_old_topic_is_offered_again_later(chat):
    assert chat("tell me about plecos")["status"] == "awaiting_download_decision"
    chat("no thanks")
    assert chat("tell me about catfish")["status"] == "awaiting_download_decision"       # a new question: the plecos decline is forgotten
    back = chat("tell me about plecos")
    assert ALREADY not in back["answer"] and back["status"] == "awaiting_download_decision"


def test_a_rephrase_of_the_declined_topic_is_still_not_offered_again_at_once(chat):
    assert chat("tell me about plecos")["status"] == "awaiting_download_decision"
    chat("no thanks")
    again = chat("please tell me about the plecos")
    assert again["status"] == "stop_insufficient" and ALREADY in again["answer"]       # the rule's purpose: no re-prompt for the same topic


def test_a_new_question_while_an_offer_is_pending_records_no_decline(chat):
    assert chat("tell me about plecos")["status"] == "awaiting_download_decision"
    assert chat("tell me about catfish")["status"] == "awaiting_download_decision"       # the offer was dropped, not declined
    assert chat("tell me about plecos")["status"] == "awaiting_download_decision"
