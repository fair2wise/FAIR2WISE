"""The one place the chat decides whether a question is about the nodes retrieval found.

Retrieval's lexical backend scores every node that shares any query word, so an unrelated question still retrieves hundreds of
nodes. Two checks used to say "these nodes are not about the question": retrieval's off-domain gate (words of the question in the
name, description, category or paper title of any retrieved node) and the JSON-graph guard in ``api.py`` (words of the question in
the id or name of the selected nodes). They disagreed: a question whose words were only in descriptions got the paper-download
offer instead of the answer, and a common name that was only an alias ("plecos" for ``Loricariidae``) was answered as "the
knowledge graph has no information" although retrieval had found the node through the alias (owner's report, 2026-11-30).

This module is the single token source for both. A node's words are those of its id, name, category, description, paper titles
(``paper_title`` and the titles of its ``publications``) and ``aliases``. The retrieval step runs :func:`match_topic` once and
puts the result on its verdict (``topic_words``); the guard reads that result and does no word matching of its own.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import re
from typing import Any

from ..graph.backends.tiled_lookup import TILED_GRAPH_ID, is_experiment_identity_question
from .multi_kg import ScoredHit

#: Words that carry no topic: a question made only of these (plus words no retrieved node mentions) is off-domain.
OFF_DOMAIN_STOPWORDS = frozenset(
    "the and for are was were what which who whom whose when where why how does did doing done have has had "
    "can could would should will shall may might must tell explain describe discuss discussed discusses list "
    "show give find about with from into onto this that these those there their them they you your our "
    "any some most more much many other another please also than then its not but all one two out use used "
    "using knowledge graph graphs kg question questions answer today".split()
)

#: Most retrieved nodes read for the match (the best-scored first).
MAX_HITS = 300
#: Words of at least this length also match on their first letters (``scatterings`` / ``scattering``, ``bristelnose`` / ``bristlenose``).
PREFIX_CHARS = 5
#: Most publications of one node whose titles are read.
MAX_PUBLICATION_TITLES = 5

_WORD = re.compile(r"[a-z0-9]{3,}")


@dataclass(frozen=True)
class TopicMatch:
    """What the question's topic words found among the retrieved nodes.

    Attributes:
        decided: ``False`` when the match cannot say (no topic word in the question, an experiment-identity or live-Tiled turn,
            hits that carry no names); then neither list means anything.
        matched: Topic words of the question found in some retrieved node's words, sorted.
        missing: Topic words found in none, sorted.
    """

    decided: bool
    matched: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()

    @property
    def off_domain(self) -> bool:
        """True when the match is decided and no topic word of the question occurs in any retrieved node."""
        return self.decided and not self.matched

    def as_dict(self) -> dict[str, list[str]]:
        """The ``topic_words`` form carried on a retrieval verdict."""
        return {"matched": list(self.matched), "missing": list(self.missing)}


def question_topic_words(question: str) -> set[str]:
    """The words of ``question`` that name a topic (three letters or more, not a stopword)."""
    return {t for t in _WORD.findall(str(question or "").lower()) if t not in OFF_DOMAIN_STOPWORDS}


def _texts(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if isinstance(item, (str, int, float))]
    return []


def node_words(hit: ScoredHit, raw: Mapping[str, Any]) -> set[str]:
    """The words of one retrieved node: id, name, category, description, paper titles and aliases (the shared token source)."""
    parts: list[str] = [hit.id, hit.name, hit.category]
    for key in ("name", "description", "category", "paper_title"):
        parts.append(str(raw.get(key) or ""))
    parts += _texts(raw.get("aliases"))
    publications = raw.get("publications")
    if isinstance(publications, list):
        for entry in publications[:MAX_PUBLICATION_TITLES]:
            if isinstance(entry, Mapping):
                parts.append(str(entry.get("paper_title") or ""))
    return set(_WORD.findall(" ".join(parts).lower()))


def match_topic(question: str, hits: Sequence[ScoredHit], graphs: Mapping[str, Any], *, limit: int = MAX_HITS) -> TopicMatch:
    """Compare the question's topic words with the words of the retrieved nodes.

    Questions with no topic word (follow-ups such as "tell me more"), hits from the live Tiled graph and experiment-identity
    questions are never decided here (the Tiled path owns them); an empty hit list with a topic word is decided and matches nothing.
    """
    topic = question_topic_words(question)
    if not topic or is_experiment_identity_question(question) or any(hit.graph_id == TILED_GRAPH_ID for hit in hits):
        return TopicMatch(decided=False)
    if not hits:
        return TopicMatch(decided=True, missing=tuple(sorted(topic)))
    words: set[str] = set()
    named = False
    for hit in hits[:limit]:
        raw = (getattr(graphs.get(hit.graph_id), "nodes", None) or {}).get(hit.id) or {}
        raw = raw if isinstance(raw, Mapping) else {}
        named = named or bool(raw.get("name")) or bool(hit.name and hit.name != hit.id)
        words |= node_words(hit, raw)
    if not named:
        return TopicMatch(decided=False)   # the hits carry no names to compare with
    prefixes = {w[:PREFIX_CHARS] for w in words if len(w) >= PREFIX_CHARS}
    matched = sorted(t for t in topic if t in words or (len(t) >= PREFIX_CHARS and t[:PREFIX_CHARS] in prefixes))
    return TopicMatch(decided=True, matched=tuple(matched), missing=tuple(sorted(topic - set(matched))))
