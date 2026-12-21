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
   ``Unknown``). A term left at the schema root (``Thing``) takes the range class of the slots that point at it,
   else the one class whose name holds its registered category's words; otherwise it stays ``Thing``, flagged
   ``uncategorised`` and counted.
4. **Relations (C4).** Relations are de-duplicated after the fold, self-relations dropped, and the share of
   ``related_to`` is reported.

:func:`cross_paper_aliases` applies the safe part of rule 2 across papers when the writable graph is built: names
equal after normalising (hyphens and spaces too), a name ``Long form (ABBR)`` with the plain ``ABBR`` of another
paper when the names that declare ``ABBR`` agree on the long form and ``ABBR`` has at least three characters, and a
name holding such an ``ABBR`` with the same name spelled out.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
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
    # A name without ASCII letters or digits (a Greek symbol) keeps itself as its key: such names never fold together.
    return " ".join(_words(base)) or " ".join(base.lower().split())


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
    categorised: int = 0
    uncategorised: int = 0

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
                "related_to_share": self.related_to_share, "categorised": self.categorised,
                "uncategorised": self.uncategorised}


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
    if class_set:
        _categorise_roots(folded, classes, slot_range, report)
    report.terms_after = len(folded)
    report.relations_after = sum(len(t.get("relations") or []) for t in folded)
    report.related_to = sum(1 for t in folded for r in t.get("relations") or []
                            if str(r.get("relation") or "") in (VAGUE_PREDICATE, f"rel:{VAGUE_PREDICATE}"))
    return folded, report


_ROOTS = ("Thing", "", "Unknown")
_CAMEL = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")


def _class_words(name: str) -> set[str]:
    return {_singular(w.lower()) for w in _CAMEL.findall(name)}


def _class_by_name(category: str, classes: Sequence[str]) -> str | None:
    """The one schema class whose name holds every word of ``category`` (``Polymer`` -> ``ConjugatedPolymer``)."""
    wanted = _class_words(category)
    if not wanted:
        return None
    found = [c for c in classes if c not in _ROOTS and wanted <= _class_words(c)]
    return found[0] if len(found) == 1 else None


def _categorise_roots(terms: list[dict[str, Any]], classes: Sequence[str],
                      slot_range: Callable[[str], str | None] | None, report: FoldReport) -> None:
    """Give terms left at the schema root a class: the range of the slots pointing at them, else by name."""
    incoming: dict[str, Counter[str]] = {}
    for term in terms:
        for rel in term.get("relations") or []:
            rng = slot_range(str(rel.get("relation") or "")) if slot_range is not None else None
            if rng and rng not in _ROOTS:
                incoming.setdefault(name_key(str(rel.get("related_term") or "")), Counter())[rng] += 1
    for term in terms:
        if str(term.get("category") or "") not in _ROOTS:
            continue
        votes = incoming.get(name_key(str(term["term"])))
        guess = votes.most_common(1)[0][0] if votes else _class_by_name(str(term.get("raw_category") or ""), classes)
        if guess:
            term.setdefault("raw_category", term.get("category"))
            term["category"] = guess
            report.categorised += 1
        else:
            term["category"] = "Thing" if "Thing" in classes else term.get("category")
            term["flags"] = sorted({*(term.get("flags") or []), "uncategorised"})
            report.uncategorised += 1


def _compact(key: str) -> str:
    """A :func:`name_key` without its spaces: ``p rsoxs`` (``P-RSoXS``) and ``prsoxs`` (``PRSoXS``) are one."""
    return key.replace(" ", "")


def _base_long_form(longs: set[str]) -> str | None:
    """The long form an abbreviation stands for when several names spell it out.

    The shortest one, when every other only puts qualifier words in front of it (``resonant soft x ray scattering``
    against ``polarized resonant soft x ray scattering``); ``None`` when two long forms really differ.
    """
    base = min(longs, key=lambda k: (len(k.split()), k)).split()
    if all(k.split()[-len(base):] == base for k in longs):
        return " ".join(base)
    return None


def cross_paper_aliases(names: Iterable[str]) -> dict[str, str]:
    """``{lower-cased name: canonical name}`` for names of several papers that are one term (no model call).

    Names fold when:

    * :func:`name_key` makes them equal, or equal but for hyphens and spaces (``P-RSoXS`` / ``PRSoXS``);
    * one is a plain ``ABBR`` and the other spells it out as ``Long form (ABBR)``. ``ABBR`` needs at least three
      characters, and the names declaring it must agree on the long form; a long form that only puts qualifier
      words in front of another (``Polarized resonant ... (RSoXS)``) does not disagree, and the plain ``ABBR``
      goes with the unqualified one;
    * one holds such an ``ABBR`` as a word and equals another name once it is spelled out (``polarized RSoXS`` /
      ``Polarized resonant soft X-ray scattering (P-RSoXS)``).

    The kept name is one with its own abbreviation, else the most used, else the shortest. Names that need no change
    are left out.
    """
    counts = Counter(str(n).strip() for n in names if str(n or "").strip())
    by_key: dict[str, list[str]] = {}
    for name in sorted(counts):
        by_key.setdefault(_compact(name_key(name)), []).append(name)
    keys = list(by_key)
    index = {k: i for i, k in enumerate(keys)}
    groups = _Groups(len(keys))
    declared: dict[str, set[str]] = {}
    for name in counts:
        long_form, abbr = split_abbreviation(name)
        if abbr and len(abbr) >= 3:
            declared.setdefault(_compact(name_key(abbr)), set()).add(name_key(long_form))
    long_of: dict[str, str] = {}  # abbreviation (compact key) -> its long form (name key)
    for abbr_key, longs in declared.items():
        base = _base_long_form(longs)
        if base and _compact(base) != abbr_key:
            long_of[abbr_key] = base
    for abbr_key, long_key in long_of.items():
        if abbr_key in index and _compact(long_key) in index:
            groups.join(index[abbr_key], index[_compact(long_key)])
    for name in counts:  # an abbreviation inside a longer name, spelled out
        words = name_key(name).split()
        if len(words) < 2 or not any(w in long_of for w in words):
            continue
        spelled = _compact(" ".join(long_of.get(w, w) for w in words))
        own = _compact(name_key(name))
        if spelled in index and spelled != own:
            groups.join(index[own], index[spelled])
    members: dict[int, list[str]] = {}
    for key in keys:
        members.setdefault(groups.find(index[key]), []).extend(by_key[key])

    def weight(name: str) -> tuple[bool, int, int, str]:
        long_form, abbr = split_abbreviation(name)
        own_abbr = bool(abbr) and long_of.get(_compact(name_key(abbr)), name_key(long_form)) == name_key(long_form)
        return (own_abbr, counts[name], -len(name), name)

    out: dict[str, str] = {}
    for group in members.values():
        if len(group) < 2:
            continue
        keep = max(group, key=weight)
        for name in group:
            if name != keep:
                out[name.lower()] = keep
    return out


def schema_ranges(schema: Any) -> tuple[list[str], Callable[[str], str | None]]:  # noqa: ANN401  # Any: SchemaHelper
    """The schema's class names and a ``slot -> range class`` lookup (``None`` for a literal or unknown range)."""
    classes = list(getattr(schema, "classes", {}) or {})
    slots: Mapping[str, Mapping[str, Any]] = getattr(schema, "slots", {}) or {}

    def slot_range(slot: str) -> str | None:
        info = slots.get(slot.split(":", 1)[-1])
        rng = str(info.get("range") or "") if info else ""
        return rng if rng in classes else None

    return classes, slot_range


__all__ = ("CATEGORY_RANK", "FoldReport", "VAGUE_PREDICATE", "abbreviation_matches", "cross_paper_aliases",
           "first_definition", "fold_paper_terms", "name_key", "schema_ranges", "split_abbreviation")
