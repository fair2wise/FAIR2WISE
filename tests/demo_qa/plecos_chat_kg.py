"""A small plecos KG for the chat guard tests and the real-backend browser suite.

The names of the nodes deliberately share no word with the questions asked of them ("tell me about pleco catfish", "what do
plecos eat"): the words are only in the descriptions and in the ``aliases`` the extraction records from the papers, which is
what a real KG looks like (a scientific name on the node, the common names around it).
"""
from __future__ import annotations

import json
from typing import Any

GRAPH_ID = "plecos_chat"
FILENAME = "matkg_plecos_chat.json"

PLECOS_GRAPH: dict[str, Any] = {
    "things": [
        {
            "id": "matkg:Loricariidae",
            "name": "Loricariidae",
            "category": "Taxon",
            "description": "Family of armoured suckermouth catfish from South and Central America that graze on algae and detritus.",
            "aliases": ["pleco", "plecos"],
            "publications": [{"source_paper": "plecos_review.pdf", "paper_title": "Neotropical armoured catfish: a review",
                              "doi": "10.0000/plecos.review", "publication_year": 2021, "authors": ["A. Author"]}],
            "source_papers": ["plecos_review.pdf"],
        },
        {
            "id": "matkg:Ancistrus",
            "name": "Ancistrus",
            "category": "Genus",
            "description": "Genus of small armoured catfish whose males carry branched snout tentacles; the aquarium trade sells them as bristlenose.",
            "aliases": ["bristlenose pleco", "bristlenose plecos"],
            "publications": [],
            "source_papers": ["plecos_review.pdf"],
        },
        {
            "id": "matkg:Hypostomus",
            "name": "Hypostomus",
            "category": "Genus",
            "description": "Large grazing armoured catfish; several species reach half a metre in the wild.",
            "aliases": ["common pleco"],
            "publications": [],
            "source_papers": ["plecos_review.pdf"],
        },
        {
            "id": "matkg:LongestRecord",
            "name": "Longest recorded body",
            "category": "Measurement",
            "description": "The largest measured standard length in the review is 530 mm; the measured lengths range from 48 mm to 530 mm.",
            "properties": [{"property": "standard_length", "value": "530", "unit": "mm"}],
            "publications": [],
            "source_papers": ["plecos_review.pdf"],
        },
    ],
    "associations": [
        {"subject": "matkg:Loricariidae", "predicate": "rel:has_member", "object": "matkg:Ancistrus"},
        {"subject": "matkg:Loricariidae", "predicate": "rel:has_member", "object": "matkg:Hypostomus"},
        {"subject": "matkg:LongestRecord", "predicate": "rel:measured_in", "object": "matkg:Loricariidae"},
    ],
}


class ScriptedChat:
    """The synchronous chat client of the chat service's helpers: the classifier says "scientific", a follow-up rewrite returns the turn
    unchanged (a fake that answered every prompt with one sentence would turn "tell me more about ..." into that sentence)."""

    model = "scripted"

    def chat(self, prompt: Any, *args: Any, **kwargs: Any) -> str:  # noqa: ANN401 - the client's own signature
        text = str(prompt)
        if "You classify fresh turns" in text:
            return json.dumps({"classification": "scientific_or_uncertain", "reason": "scripted"})
        if "Rewrite the current user turn" in text:
            return text.rsplit("CURRENT_USER_TURN:", 1)[-1].strip()
        return "Synthetic deterministic model text."
