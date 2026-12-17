"""Each paper's reference list and the citation links of a KG bundle (``references.json``, ``rel:cites`` edges).

The library extraction reads the reference list of every paper it extracts (and of every earlier paper of the bundle
that has none yet) from the PDF's own text: no model call, no network. One record per paper goes to the bundle's
``references.json``; every KG rebuild of the bundle (:func:`apply_to_graph`, called by
:func:`~app.modules.graph.kg_update.rebuild_kg` when the file sits next to ``terms.json``) then adds:

* a ``Publication`` node for each paper of the bundle that cites or is cited (``in_bundle: true``);
* a ``Publication`` node for each cited work: ``in_library: true`` with its library path when the library holds its DOI,
  else ``reference_only: true`` with the DOI (or arXiv id) and the title read from the reference text;
* a ``rel:cites`` edge from the citing paper to each cited work identified by a DOI or an arXiv id, with the reference's
  own text as evidence (``via: "reference_text"``).

A reference with neither a DOI nor an arXiv id stays in ``references.json`` (raw text, title guess, year) and is
counted, but makes no node: a title guessed from free text is not a reliable identity. The manifest's ``references``
block holds the counts and the completeness numbers (:func:`coverage`), next to the ``passages`` supporting-text
coverage.

Parsing is plain text: the last references heading of the paper (``References``, ``Bibliography``, ``Literature
Cited``...), entries split on ``[n]`` / ``n.`` numbering (sequential only) or, for author-year lists, on new author
lines. A paper without a findable heading is ``no_section``; one whose text cannot be read is ``unreadable``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import asdict
import json
import logging
from pathlib import Path
import re
from typing import Any

from ..literature.references import ParsedReference

logger = logging.getLogger(__name__)

#: The bundle file holding every paper's parsed reference list.
REFERENCES_FILE = "references.json"
#: Revision of the text parser (stored per paper: a newer one re-reads the paper).
PARSER_REVISION = "text@1"
#: Pages read from the end of a paper looking for its references.
TAIL_PAGES = 20
#: Most references kept per paper, characters kept of one reference's text, and the length at which an entry is taken to
#: have run into the text after the list (an appendix without a heading): the section ends there.
MAX_REFERENCES = 600
MAX_RAW_CHARS = 600
MAX_ENTRY_CHARS = 1200
#: Node id prefixes and the edge predicate the citation layer adds.
PUBLICATION_CATEGORY = "Publication"
CITES = "rel:cites"
VIA = "reference_text"

_HEADING = re.compile(r"^\s*(?:\d+\.?\s*)?(references(?:\s+and\s+notes)?|notes\s+and\s+references|bibliography|"
                      r"literature\s+cited|works\s+cited|cited\s+literature|references\s+cited)\s*:?\s*$", re.I)
_STOP = re.compile(r"^\s*(supporting\s+information|supplementary\s+(information|material)|appendix|acknowledge?ments?|"
                   r"author\s+(information|contributions?)|competing\s+interests?|conflicts?\s+of\s+interest|"
                   r"figure\s+captions?|biograph(y|ies)|table\s+of\s+contents)\b", re.I)
_BRACKET = re.compile(r"^\s*\[(\d{1,3})\]\s*")
_NUMBERED = re.compile(r"^\s*(\d{1,3})[.)]\s+(?=\S)")
_AUTHOR_START = re.compile(r"^\s*(?:[A-Z][A-Za-z'’\-]+(?:\s[A-Z][A-Za-z'’\-]+)?,\s*(?:[A-Z]\.|[A-Z][a-z]+)|"
                           r"[A-Z]\.(?:\s?[A-Z]\.)*\s[A-Z][A-Za-z'’\-]+)")
_DOI = re.compile(r"\b(10\.\d{4,9}/[^\s\"'<>\]}]+)", re.I)
_ARXIV = re.compile(r"arxiv[:\s]*(\d{4}\.\d{4,5})(?:v\d+)?", re.I)
_YEAR_PAREN = re.compile(r"\((19[0-9]{2}|20[0-9]{2})[a-z]?\)")
_YEAR = re.compile(r"\b(19[0-9]{2}|20[0-9]{2})[a-z]?\b")
_QUOTED = re.compile(r"[“\"]([^”\"]{12,300})[”\"]")
_INITIALS = re.compile(r"\b[A-Z]\.")


def _clean_doi(raw: str) -> str:
    doi = raw.strip().rstrip(".,;:)").lower()
    if doi.count("(") < doi.count(")"):
        doi = doi.rstrip(")")
    return doi


def _is_name(part: str) -> bool:
    """Whether one comma-separated piece of a reference is an author (``A. B. Smith``, ``Jimmy Lei Ba``, ``and Quoc V. Le``)."""
    text = part.strip()
    if text.lower().startswith(("et al", "and ", "& ")):
        text = text.split(" ", 1)[1] if " " in text else ""
        if not text or text.lower().startswith("al"):
            return True
    words = text.replace("&", " ").split()
    if not words or len(words) > 4:
        return False
    return bool(_INITIALS.search(text)) or all(
        w[:1].isupper() and (len(w) == 1 or w[1:].replace("-", "").replace("'", "").isalpha()) for w in words)


def _author_list(segment: str) -> bool:
    """Whether every piece of ``segment`` split on commas and "and" is a name (a whole author list)."""
    pieces = [x for x in re.split(r",|\band\b|&", segment) if x.strip()]
    return len(pieces) >= 2 and all(_is_name(x) for x in pieces)


def _title_guess(text: str) -> str:
    """The most title-like segment of one reference (quoted text first; never an author list or a journal line)."""
    quoted = _QUOTED.search(text)
    if quoted:
        return " ".join(quoted.group(1).split()).rstrip(",.")
    body = _DOI.sub(" ", text)
    after_authors = False  # a short title is taken only right after the author list ("Network in network")
    for segment in re.split(r"(?<=[a-z0-9\)])\.\s+|\s*;\s*", body):
        if _author_list(segment) or _is_name(segment):
            after_authors = True
            continue
        parts = segment.split(",")
        authors = 0
        while len(parts) > 1 and _is_name(parts[0]):  # leading authors ("A. B. Smith, C. Jones, Title")
            parts.pop(0)
            authors += 1
        if authors and len(parts) == 1 and _is_name(parts[0]):
            continue  # the whole segment is an author list ("Jimmy Lei Ba, Jamie Ryan Kiros, and Geoffrey E Hinton")
        candidate = re.sub(r"^(?:[A-Z]\.\s?)+\s*", "", ",".join(parts).strip())  # "H. Title" (ACS: "Ade, H. Title")
        candidate = _YEAR_PAREN.sub("", candidate).strip(" ,.")
        words = candidate.split()
        if len(words) < (2 if after_authors or authors else 4):
            after_authors = False
            continue
        if len(_INITIALS.findall(candidate)) >= max(2, len(words) // 4):
            continue  # still an author list
        if sum(ch.isdigit() for ch in candidate) > len(candidate) // 4:
            continue  # "Journal 12, 345"
        return " ".join(words)[:300].rstrip(",.")
    return ""


def _reference(index: int, raw: str) -> ParsedReference:
    text = " ".join(raw.split())
    doi = _DOI.search(text)
    arxiv = _ARXIV.search(text)
    year = _YEAR_PAREN.search(text) or None
    years = [int(y) for y in _YEAR.findall(text)]
    return ParsedReference(index=index, raw=text[:MAX_RAW_CHARS], title=_title_guess(text),
                           year=int(year.group(1)) if year else (years[-1] if years else None),
                           doi=_clean_doi(doi.group(1)) if doi else "", arxiv=arxiv.group(1) if arxiv else "")


def _section_lines(text: str) -> list[str] | None:
    """The lines after the last references heading, up to a following non-reference heading; ``None`` without one."""
    lines = [line.rstrip() for line in text.replace("\r", "\n").split("\n")]
    starts = [i for i, line in enumerate(lines) if _HEADING.match(line)]
    if not starts:
        return None
    out: list[str] = []
    for line in lines[starts[-1] + 1:]:
        if _STOP.match(line) and len(out) > 3:
            break
        out.append(line)
    return out


def parse_reference_section(text: str) -> list[ParsedReference] | None:
    """The references of a paper's text; ``None`` when no references heading is found (``[]``: heading, no entries)."""
    lines = _section_lines(text)
    if lines is None:
        return None
    entries: list[list[str]] = []
    style = ""
    for line in lines:
        if not line.strip():
            continue
        if style in ("", "bracket"):
            match = _BRACKET.match(line)
            if match and int(match.group(1)) == len(entries) + 1:
                style = "bracket"
                entries.append([line[match.end():]])
                continue
        if style in ("", "numbered"):
            match = _NUMBERED.match(line)
            if match and int(match.group(1)) == len(entries) + 1:
                style = "numbered"
                entries.append([line[match.end():]])
                continue
        if style in ("", "author"):
            previous = " ".join(entries[-1]).rstrip() if entries else ""
            if _AUTHOR_START.match(line) and (not entries or previous.endswith((".", ")")) or _YEAR.search(previous[-12:])):
                style = style or "author"
                entries.append([line])
                continue
        if entries:
            last = entries[-1][-1]
            broken = last.endswith("-") and not last.endswith(" -") and "/" not in last.rsplit(" ", 1)[-1]
            if broken:  # a word hyphenated across the line break (a DOI or URL keeps its hyphen)
                entries[-1][-1] = last[:-1] + line.lstrip()
            else:
                entries[-1].append(line)
        if len(entries) > MAX_REFERENCES:
            break
        if entries and sum(len(x) for x in entries[-1]) > MAX_ENTRY_CHARS:  # ran past the list into other text
            kept: list[str] = []
            for piece in entries[-1]:
                if sum(len(x) for x in kept) + len(piece) > MAX_RAW_CHARS:
                    break
                kept.append(piece)
            entries[-1] = kept or entries[-1][:1]
            break
    return [_reference(i, " ".join(parts)) for i, parts in enumerate(entries[:MAX_REFERENCES], start=1)]


def read_tail_text(path: Path, *, pages: int = TAIL_PAGES) -> str | None:
    """Text of the last ``pages`` pages of a PDF (``None`` when it cannot be read). Local only, no network."""
    from ..literature.pdf_reader import open_pdf

    try:
        with open_pdf(Path(path)) as doc:
            if getattr(doc, "needs_pass", False):
                return None
            count = doc.page_count
            return "\n".join(doc.load_page(i).get_text() for i in range(max(0, count - pages), count))
    except Exception:  # noqa: BLE001 - an unreadable PDF is a status, not a failure of the run
        return None


def paper_record(path: Path, *, sha256: str, doi: str | None = None, title: str | None = None) -> dict[str, Any]:
    """The ``references.json`` record of one PDF: status, the paper's own DOI/title and its parsed references."""
    text = read_tail_text(path)
    refs = parse_reference_section(text) if text is not None else None
    status = "unreadable" if text is None else "no_section" if refs is None else "ok"
    return {"sha256": sha256, "doi": (doi or "").lower() or None, "title": title or None, "parser": PARSER_REVISION,
            "status": status, "references": [asdict(r) for r in refs or []]}


# ------------------------------------------------------------------ the bundle file

def load(bundle_dir: Path) -> dict[str, Any]:
    """The bundle's ``references.json`` (an empty document when absent or unreadable)."""
    try:
        doc = json.loads((Path(bundle_dir) / REFERENCES_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"parser": PARSER_REVISION, "papers": {}}
    if not isinstance(doc, dict) or not isinstance(doc.get("papers"), dict):
        return {"parser": PARSER_REVISION, "papers": {}}
    return doc


def save(bundle_dir: Path, doc: Mapping[str, Any]) -> None:
    """Write ``references.json`` atomically."""
    from .passages_job import write_json_atomic

    write_json_atomic(Path(bundle_dir) / REFERENCES_FILE, dict(doc))


def needs_parse(doc: Mapping[str, Any], name: str, sha256: str | None) -> bool:
    """Whether paper ``name`` has no current record (absent, other bytes, older parser)."""
    row = (doc.get("papers") or {}).get(name)
    return not isinstance(row, Mapping) or row.get("sha256") != sha256 or row.get("parser") != PARSER_REVISION


def resolve(doc: dict[str, Any], library_dois: Mapping[str, str]) -> dict[str, Any]:
    """Stamp each reference with where its DOI lives now: ``in_bundle`` (file name), ``in_library`` (path), or neither.

    ``library_dois`` maps a lowercase DOI to its library-relative path (the catalog's :meth:`dois`). Changes ``doc`` in
    place and returns it.
    """
    papers = doc.get("papers") or {}
    bundle_dois = {str(r["doi"]).lower(): name for name, r in papers.items() if isinstance(r, Mapping) and r.get("doi")}
    for row in papers.values():
        for ref in row.get("references") or []:
            doi = str(ref.get("doi") or "").lower()
            ref.pop("in_bundle", None)
            ref.pop("in_library", None)
            if doi and doi in bundle_dois:
                ref["in_bundle"] = bundle_dois[doi]
            elif doi and doi in library_dois:
                ref["in_library"] = library_dois[doi]
    return doc


def coverage(doc: Mapping[str, Any], paper_names: Iterable[str]) -> dict[str, Any]:
    """The manifest ``references`` block: counts and completeness over the bundle's papers.

    ``completeness`` is the share of the bundle's papers whose reference list was found; ``identified`` the share of the
    found references that carry a DOI or an arXiv id (those become ``rel:cites`` edges); ``resolved`` the share of the
    identified ones the library holds.
    """
    names = list(paper_names)
    papers = doc.get("papers") or {}
    counts = dict.fromkeys(("papers", "papers_with_references", "no_section", "unreadable", "not_read", "references",
                            "with_doi", "with_arxiv", "title_only", "unidentified", "in_bundle", "in_library",
                            "reference_only"), 0)
    counts["papers"] = len(names)
    for name in names:
        row = papers.get(name)
        if not isinstance(row, Mapping):
            counts["not_read"] += 1
            continue
        if row.get("status") != "ok":
            counts[str(row.get("status")) if row.get("status") in ("no_section", "unreadable") else "not_read"] += 1
            continue
        refs = [r for r in row.get("references") or [] if isinstance(r, Mapping)]
        counts["papers_with_references"] += 1 if refs else 0
        counts["references"] += len(refs)
        for ref in refs:
            if ref.get("doi"):
                counts["with_doi"] += 1
            elif ref.get("arxiv"):
                counts["with_arxiv"] += 1
            elif ref.get("title"):
                counts["title_only"] += 1
            else:
                counts["unidentified"] += 1
            if ref.get("doi") or ref.get("arxiv"):
                key = "in_bundle" if ref.get("in_bundle") else "in_library" if ref.get("in_library") else "reference_only"
                counts[key] += 1
    identified = counts["with_doi"] + counts["with_arxiv"]

    def share(part: int, whole: int) -> float | None:
        return round(part / whole, 3) if whole else None

    return {"parser": PARSER_REVISION, **counts,
            "completeness": share(counts["papers_with_references"], counts["papers"]),
            "identified": share(identified, counts["references"]),
            "resolved": share(counts["in_bundle"] + counts["in_library"], identified)}


# ------------------------------------------------------------------ the graph layer

def _pub_id(doi: str | None = None, arxiv: str | None = None, file_name: str | None = None) -> str:
    if doi:
        return f"publication:doi:{doi.lower()}"
    if arxiv:
        return f"publication:arxiv:{arxiv.lower()}"
    return f"publication:file:{file_name}"


def _node(node_id: str, name: str, **extra: Any) -> dict[str, Any]:  # noqa: ANN401 - node fields of any JSON type
    return {"id": node_id, "name": name, "category": PUBLICATION_CATEGORY, "description": "N/A", "pages": [],
            "source_papers": [], "context_snippets": [], "properties": [], "publications": [], **extra}


def apply_to_graph(graph: dict[str, Any], doc: Mapping[str, Any]) -> dict[str, int]:
    """Add the Publication nodes and ``rel:cites`` edges of ``doc`` to a MatKG graph (``things``/``associations``).

    Idempotent: nodes and edges this layer added before (``citation_layer: true``) are replaced, a term node is never
    touched. Returns ``{"publications", "reference_only", "cites"}`` counts.
    """
    things = [n for n in graph.get("things") or [] if not (isinstance(n, dict) and n.get("citation_layer"))]
    edges = [e for e in graph.get("associations") or [] if not (isinstance(e, dict) and e.get("citation_layer"))]
    taken = {str(n.get("id")) for n in things if isinstance(n, dict)}
    nodes: dict[str, dict[str, Any]] = {}
    added_edges: dict[tuple[str, str], dict[str, Any]] = {}
    papers = {str(k): v for k, v in (doc.get("papers") or {}).items() if isinstance(v, Mapping)}
    for name, row in sorted(papers.items()):
        own = _pub_id(row.get("doi"), None, name)
        node = nodes.setdefault(own, _node(own, str(row.get("title") or row.get("doi") or name), citation_layer=True))
        node.update(in_bundle=True, doi=row.get("doi"), paper_title=row.get("title"), reference_only=False)
        node.pop("in_library", None)
        node["source_papers"] = sorted({*node["source_papers"], name})
        for ref in row.get("references") or []:
            doi, arxiv = str(ref.get("doi") or "") or None, str(ref.get("arxiv") or "") or None
            if not (doi or arxiv):
                continue
            target = _pub_id(doi, arxiv)
            if target == own:
                continue
            cited = nodes.get(target)
            if cited is None:
                cited = nodes[target] = _node(target, str(ref.get("title") or doi or f"arXiv:{arxiv}"),
                                              citation_layer=True, doi=doi, arxiv_id=arxiv,
                                              paper_title=ref.get("title") or None, publication_year=ref.get("year"),
                                              reference_only=not ref.get("in_bundle"))
            if ref.get("in_library") and not cited.get("in_bundle"):
                cited.update(in_library=True, library_relpath=ref["in_library"], reference_only=False)
            edge = added_edges.setdefault((own, target), {
                "subject": own, "predicate": CITES, "object": target, "has_evidence": None, "via": VIA,
                "citation_layer": True, "evidence": []})
            text = str(ref.get("raw") or "")[:300] or f"reference {ref.get('index')}"
            edge["evidence"].append({"text": text, "source_paper": name, "page": None, "kind": "reference_list",
                                     "verified": True, "index": ref.get("index")})
            edge["has_evidence"] = edge["has_evidence"] or text  # the edge's text, as json2kg sets it: the first entry
    linked = {end for key in added_edges for end in key}
    kept = {node_id: node for node_id, node in nodes.items()
            if node_id in linked and node_id not in taken}  # a paper that cites nothing identified adds nothing
    for node in kept.values():
        if node.get("in_bundle"):
            node["reference_only"] = False
        things.append(node)
    cites = [e for e in added_edges.values() if e["subject"] in kept and e["object"] in kept]
    edges.extend(cites)
    graph["things"], graph["associations"] = things, edges
    return {"publications": len(kept), "reference_only": sum(1 for n in kept.values() if n.get("reference_only")),
            "cites": len(cites)}


def apply_to_kg_file(kg_path: Path, bundle_dir: Path) -> dict[str, int] | None:
    """Apply ``references.json`` of ``bundle_dir`` to ``kg_path`` in place (``None`` when the bundle has none)."""
    if not (Path(bundle_dir) / REFERENCES_FILE).is_file():
        return None
    graph = json.loads(Path(kg_path).read_text(encoding="utf-8"))
    counts = apply_to_graph(graph, load(bundle_dir))
    Path(kg_path).write_text(json.dumps(graph, indent=2, ensure_ascii=False), encoding="utf-8")
    return counts


__all__ = ("CITES", "MAX_REFERENCES", "PARSER_REVISION", "PUBLICATION_CATEGORY", "REFERENCES_FILE", "apply_to_graph",
           "apply_to_kg_file", "coverage", "load", "needs_parse", "paper_record", "parse_reference_section",
           "read_tail_text", "resolve", "save")
