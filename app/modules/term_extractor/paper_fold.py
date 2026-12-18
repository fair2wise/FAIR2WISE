"""Fold one paper's extracted terms without a model call (embedded ingest, forge follow-ups C1-C4).

The page agent registers terms page by page, so one paper often holds the same thing under several names
(``tar balls`` and ``tar balls (TBs)``, ``Las Conchas fire`` and ``Las Conchas wildfire``), parenthesised
abbreviations the paper defines for something else, and relations to names it never registered as terms (which
the graph would show as ``Unknown`` nodes). :func:`fold_paper_terms` cleans that up on the paper's ``terms.json``
records, deterministically:

1. **Abbreviations (C2).** A name ``Long form (ABBR)`` keeps ``ABBR`` only when the paper's first definition of
   ``(ABBR)`` follows the same long form; otherwise ``ABBR`` is removed from the name and the term is flagged
   ``abbreviation_mismatch``.
2. **Variant names (C1).** Names fold together when they are equal after normalising (case, hyphens, plurals, a
   trailing parenthesised abbreviation), when one is the other's verified abbreviation or a listed alias, or when they
   differ only in a last word that ends with the other's (``fire`` / ``wildfire``) after at least one shared word.
   The kept name is the one with the verified abbreviation, else the most used one; the others become aliases.
3. **Categories (C3).** A folded term keeps one category, the most specific one used (:data:`CATEGORY_RANK`).
   A relation target that is not a term of the paper becomes a term whose category is the slot's range class; when
   the range is not a schema class the relation is dropped. No term is left without a schema category (never
   ``Unknown``).
4. **Relations (C4).** Relations are de-duplicated after the fold, self-relations dropped, and the share of
   ``related_to`` is reported.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import re
from typing import Any

#: The vague predicate; reported as a share and kept only as a last resort.
VAGUE_PREDICATE = "related_to"

#: Category preference when one term was registered under several (most specific first). A category not listed ranks
#: after these, and ``Thing`` last. This is the one table the fold uses; the schema's own aliases
#: (``schema.GENERAL_CATEGORY_ALIASES``) already mapped every category outside the schema at registration.
CATEGORY_RANK: tuple[str, ...] = (
    "ElectronicProperty", "MaterialProperty", "ConjugatedPolymer", "Compound", "Element", "ChemicalEntity",
    "Material", "PhotovoltaicCell", "OFET", "Device", "Component", "ExperimentalTechnique", "ProcessingMethod",
    "Method", "Measurement", "Process", "Phenomenon", "Structure", "Interface", "Property", "Parameter",
    "Condition", "DomainFeature",
)

_ABBR_TAIL = re.compile(r"^(?P<long>.+?)\s*\((?P<abbr>[A-Za-z][A-Za-z0-9\-+/]{0,15})\)\s*$")
_WORD = re.compile(r"[a-z0-9]+")


def _singular(word: str) -> str:
    if len(word) > 4 and word.endswith(("sses", "shes", "ches", "xes")):
        return word[:-2]
    if len(word) > 3 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def _words(name: str) -> list[str]:
    return [_singular(w) for w in _WORD.findall(name.lower().replace("_", " "))]


def name_key(name: str) -> str:
    """Case-, hyphen- and plural-insensitive key of a name, without a trailing ``(ABBR)``."""
    match = _ABBR_TAIL.match(name.strip())
    base = match.group("long") if match else name
    return " ".join(_words(base))


def split_abbreviation(name: str) -> tuple[str, str]:
    """``("tar balls", "TBs")`` for ``"tar balls (TBs)"``; ``(name, "")`` when it has none."""
    match = _ABBR_TAIL.match(name.strip())
    if not match:
        return name.strip(), ""
    return match.group("long").strip(), match.group("abbr")


def first_definition(text: str, abbr: str) -> str:
    """The words in front of the first ``(ABBR)`` in ``text`` (up to eight), ``""`` when it never appears."""
    match = re.search(r"([A-Za-z0-9][^()\n]{0,120}?)\s*\(\s*" + re.escape(abbr) + r"\s*\)", text)
    if not match:
        return ""
    return " ".join(match.group(1).split()[-8:])


def abbreviation_matches(long_form: str, abbr: str, text: str) -> bool:
    """Whether the paper's first ``(ABBR)`` follows ``long_form`` (its last word, plural-insensitive)."""
    defined = _words(first_definition(text, abbr))
    wanted = _words(long_form)
    return bool(defined and wanted) and wanted[-1] in defined[-3:]


@dataclass
class FoldReport:
    """What the fold changed (verdicts and the job's graph summary show it)."""

    terms_before: int = 0
    terms_after: int = 0
    relations_before: int = 0
    relations_after: int = 0
    folded: list[list[str]] = field(default_factory=list)
    abbreviation_mismatches: list[str] = field(default_factory=list)
    stub_terms: int = 0
    dropped_relations: int = 0
    related_to: int = 0

    @property
    def related_to_share(self) -> float:
        """Share of relations whose predicate is ``related_to`` after the fold."""
        return round(self.related_to / self.relations_after, 3) if self.relations_after else 0.0

    def view(self) -> dict[str, Any]:
        """JSON-safe form."""
        return {"terms_before": self.terms_before, "terms": self.terms_after,
                "relations_before": self.relations_before, "relations": self.relations_after,
                "folded": self.folded[:50], "folded_groups": len(self.folded),
                "abbreviation_mismatches": self.abbreviation_mismatches[:50], "stub_terms": self.stub_terms,
                "dropped_relations": self.dropped_relations, "related_to": self.related_to,
                "related_to_share": self.related_to_share}


class _Groups:
    """Union-find over term indexes."""

    def __init__(self, n: int) -> None:
        self.parent = list(range(n))

    def find(self, i: int) -> int:
        while self.parent[i] != i:
            self.parent[i] = self.parent[self.parent[i]]
            i = self.parent[i]
        return i

    def join(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)


def _category_rank(category: str) -> int:
    if category in CATEGORY_RANK:
        return CATEGORY_RANK.index(category)
    return len(CATEGORY_RANK) + (1 if category in ("Thing", "", "Unknown") else 0)


def _head_variant(a: list[str], b: list[str]) -> bool:
    """``las concha fire`` ~ ``las concha wildfire``: same leading words, one last word ends with the other."""
    if len(a) != len(b) or len(a) < 2 or a[:-1] != b[:-1]:
        return False
    x, y = a[-1], b[-1]
    short, long_ = (x, y) if len(x) <= len(y) else (y, x)
    return short != long_ and len(short) >= 4 and long_.endswith(short)


def _relations(term: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [dict(r) for r in term.get("relations") or [] if isinstance(r, Mapping)]


def _merge_into(keep: dict[str, Any], other: Mapping[str, Any]) -> None:
    """Fold ``other`` into ``keep``: lists are united, empty values filled, ``other``'s name becomes an alias."""
    for key, value in other.items():
        if key in ("term", "category", "raw_category", "relations"):
            continue
        current = keep.get(key)
        if isinstance(value, list):
            merged = list(current) if isinstance(current, list) else []
            for item in value:
                if item not in merged:
                    merged.append(item)
            keep[key] = merged
        elif current in (None, "", [], {}) and value not in (None, "", [], {}):
            keep[key] = value
        elif key == "definition" and isinstance(value, str) and len(value) > len(str(current or "")):
            keep[key] = value
    keep["relations"] = _relations(keep) + _relations(other)
    aliases = [a for a in keep.get("aliases") or [] if isinstance(a, str)]
    for name in (str(other.get("term") or ""), *[a for a in other.get("aliases") or [] if isinstance(a, str)]):
        if name and name != keep.get("term") and name not in aliases:
            aliases.append(name)
    keep["aliases"] = aliases


def fold_paper_terms(terms: Sequence[Mapping[str, Any]], text: str, *,
                     classes: Sequence[str] = (), slot_range: Callable[[str], str | None] | None = None,
                     ) -> tuple[list[dict[str, Any]], FoldReport]:
    """Fold one paper's terms (``terms.json`` ``terms``); returns the new list and what changed.

    Args:
        terms: The paper's term records (dicts as ``terms.json`` stores them).
        text: The paper's text (every page), for the abbreviation check.
        classes: The schema's class names; a stub term's category must be one of them.
        slot_range: ``slot -> range class`` (``None`` when the slot is unknown or its range is a literal).
    """
    items = [dict(t) for t in terms if isinstance(t, Mapping) and str(t.get("term") or "").strip()]
    report = FoldReport(terms_before=len(items),
                        relations_before=sum(len(_relations(t)) for t in items))
    # 1. abbreviations
    verified_abbr: dict[int, str] = {}
    for i, term in enumerate(items):
        long_form, abbr = split_abbreviation(str(term["term"]))
        if not abbr:
            continue
        if abbreviation_matches(long_form, abbr, text):
            verified_abbr[i] = abbr
        else:
            report.abbreviation_mismatches.append(str(term["term"]))
            term["raw_term"] = term["term"]
            term["term"] = long_form
            term["flags"] = sorted({*(term.get("flags") or []), "abbreviation_mismatch"})
    # 2. variant names
    keys = [name_key(str(t["term"])) for t in items]
    groups = _Groups(len(items))
    by_key: dict[str, int] = {}
    for i, key in enumerate(keys):
        if key in by_key:
            groups.join(by_key[key], i)
        else:
            by_key[key] = i
    for i, abbr in verified_abbr.items():
        j = by_key.get(name_key(abbr))
        if j is not None:
            groups.join(i, j)
    for i, term in enumerate(items):
        for alias in term.get("aliases") or []:
            j = by_key.get(name_key(str(alias))) if isinstance(alias, str) else None
            if j is not None:
                groups.join(i, j)
    words = [k.split() for k in keys]
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            if _head_variant(words[i], words[j]):
                groups.join(i, j)
    members: dict[int, list[int]] = {}
    for i in range(len(items)):
        members.setdefault(groups.find(i), []).append(i)
    folded: list[dict[str, Any]] = []
    canonical: dict[str, str] = {}
    for group in members.values():
        def weight(i: int) -> tuple[int, int, int]:
            return (1 if i in verified_abbr else 0, len(items[i].get("pages") or []) +
                    len(items[i].get("context_snippets") or []), -i)

        keep_i = max(group, key=weight)
        keep = dict(items[keep_i])
        categories = [str(items[i].get("category") or "") for i in group]
        for i in group:
            if i != keep_i:
                _merge_into(keep, items[i])
        best = min(categories, key=_category_rank)
        if best != keep.get("category"):
            keep.setdefault("raw_category", keep.get("category"))
            keep["category"] = best
        if len(group) > 1:
            report.folded.append([str(items[i]["term"]) for i in group])
        for i in group:
            canonical[keys[i]] = str(keep["term"])
            for alias in items[i].get("aliases") or []:
                if isinstance(alias, str):
                    canonical.setdefault(name_key(alias), str(keep["term"]))
        if keep_i in verified_abbr:
            canonical.setdefault(name_key(verified_abbr[keep_i]), str(keep["term"]))
        folded.append(keep)
    # 3. relation targets and stubs; 4. de-duplicated relations
    class_set = set(classes)
    names = {name_key(str(t["term"])) for t in folded}
    stubs: dict[str, dict[str, Any]] = {}
    for term in folded:
        if class_set and str(term.get("category") or "") not in class_set:
            term.setdefault("raw_category", term.get("category"))
            term["category"] = "Thing" if "Thing" in class_set else term.get("category")
        seen: set[tuple[str, str]] = set()
        kept: list[dict[str, Any]] = []
        own = name_key(str(term["term"]))
        for rel in _relations(term):
            target = str(rel.get("related_term") or "").strip()
            predicate = str(rel.get("relation") or "").strip()
            if not target or not predicate:
                continue
            target = canonical.get(name_key(target), target)
            tkey = name_key(target)
            if tkey == own or (predicate, tkey) in seen:
                continue
            if tkey not in names and tkey not in stubs:
                category = slot_range(predicate) if slot_range is not None else None
                if not category or (class_set and category not in class_set):
                    report.dropped_relations += 1
                    continue
                stubs[tkey] = {"term": target, "definition": "", "category": category, "relations": [],
                               "pages": [], "source_papers": list(term.get("source_papers") or [])[:1],
                               "context_snippets": [], "flags": ["relation_target"]}
            seen.add((predicate, tkey))
            kept.append({**rel, "related_term": target})
        term["relations"] = kept
    folded.extend(stubs.values())
    report.stub_terms = len(stubs)
    report.terms_after = len(folded)
    report.relations_after = sum(len(t.get("relations") or []) for t in folded)
    report.related_to = sum(1 for t in folded for r in t.get("relations") or []
                            if str(r.get("relation") or "") in (VAGUE_PREDICATE, f"rel:{VAGUE_PREDICATE}"))
    return folded, report


def schema_ranges(schema: Any) -> tuple[list[str], Callable[[str], str | None]]:  # noqa: ANN401  # Any: SchemaHelper
    """The schema's class names and a ``slot -> range class`` lookup (``None`` for a literal or unknown range)."""
    classes = list(getattr(schema, "classes", {}) or {})
    slots: Mapping[str, Mapping[str, Any]] = getattr(schema, "slots", {}) or {}

    def slot_range(slot: str) -> str | None:
        info = slots.get(slot.split(":", 1)[-1])
        rng = str(info.get("range") or "") if info else ""
        return rng if rng in classes else None

    return classes, slot_range


__all__ = ("CATEGORY_RANK", "FoldReport", "VAGUE_PREDICATE", "abbreviation_matches", "first_definition",
           "fold_paper_terms", "name_key", "schema_ranges", "split_abbreviation")
