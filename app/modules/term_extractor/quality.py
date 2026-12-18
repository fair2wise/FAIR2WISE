"""Score one paper's extracted terms and relations against a hand-labelled set (0.1.7, C5).

A label file (JSON) lists, for one open-access paper, the terms a person expects (each with accepted alternative
names) and the relations between them::

    {"doi": "10.1038/ncomms3122", "labelled_by": "...", "labelled_at": "2026-12-18",
     "terms": [{"term": "tar balls", "also": ["TBs", "tar ball particles"]}, ...],
     "relations": [{"subject": "tar balls", "relation": "has_property", "object": "brown carbon"}, ...],
     "wrong": ["type-B particles (TBs)"]}

:func:`score` reports ``terms_correct`` (share of extracted terms that match a labelled term), ``terms_found`` (share of
labelled terms that were extracted), the same two for relations (``relation`` may be ``"*"`` to accept any predicate),
and ``wrong_terms``: extracted names the labeller marked as errors. Names compare by :func:`paper_fold.name_key`.
Comparing these numbers across prompt changes, on the same recorded replies, is what the set is for.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .paper_fold import name_key


def _label_keys(label: Mapping[str, Any]) -> set[str]:
    names = [str(label.get("term") or ""), *[str(a) for a in label.get("also") or []]]
    return {name_key(n) for n in names if n.strip()}


def score(terms: Sequence[Mapping[str, Any]], labels: Mapping[str, Any]) -> dict[str, Any]:
    """Precision- and recall-style shares of ``terms`` (``terms.json`` records) against ``labels``."""
    labelled = [_label_keys(t) for t in labels.get("terms") or []]
    canonical: dict[str, int] = {k: i for i, keys in enumerate(labelled) for k in keys}

    def which(name: str, aliases: Sequence[str] = ()) -> int | None:
        for candidate in (name, *aliases):
            index = canonical.get(name_key(str(candidate)))
            if index is not None:
                return index
        return None

    extracted = [t for t in terms if str(t.get("term") or "").strip() and "relation_target" not in (t.get("flags") or [])]
    matched = [which(str(t["term"]), [str(a) for a in t.get("aliases") or []]) for t in extracted]
    found = {m for m in matched if m is not None}
    wrong = {name_key(str(w)) for w in labels.get("wrong") or []}
    expected_rel = [(which(str(r.get("subject") or "")), str(r.get("relation") or "*"),
                     which(str(r.get("object") or ""))) for r in labels.get("relations") or []]
    got_rel: list[tuple[int | None, str, int | None]] = []
    for t in extracted:
        subject = which(str(t["term"]), [str(a) for a in t.get("aliases") or []])
        for r in t.get("relations") or []:
            got_rel.append((subject, str(r.get("relation") or "").split(":")[-1], which(str(r.get("related_term") or ""))))

    def rel_match(got: tuple[int | None, str, int | None], want: tuple[int | None, str, int | None]) -> bool:
        return got[0] is not None and got[0] == want[0] and got[2] == want[2] and want[1] in ("*", got[1])

    rel_correct = sum(1 for g in got_rel if any(rel_match(g, w) for w in expected_rel))
    rel_found = sum(1 for w in expected_rel if any(rel_match(g, w) for g in got_rel))
    return {
        "doi": labels.get("doi"),
        "terms_extracted": len(extracted), "terms_labelled": len(labelled),
        "terms_correct": round(sum(1 for m in matched if m is not None) / len(extracted), 3) if extracted else 0.0,
        "terms_found": round(len(found) / len(labelled), 3) if labelled else 0.0,
        "relations_extracted": len(got_rel), "relations_labelled": len(expected_rel),
        "relations_correct": round(rel_correct / len(got_rel), 3) if got_rel else 0.0,
        "relations_found": round(rel_found / len(expected_rel), 3) if expected_rel else 0.0,
        "wrong_terms": sorted(str(t["term"]) for t in extracted if name_key(str(t["term"])) in wrong),
    }


__all__ = ("score",)
