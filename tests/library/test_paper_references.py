"""Reference lists and citation links of KG bundles (``references.json``, Publication nodes, ``rel:cites``)."""

from __future__ import annotations

import json
from pathlib import Path

from app.modules.graph import kg_update
from app.modules.library import bundles as B
from app.modules.library import paper_references as R
from app.modules.contracts.jobs import JobState
from tests.library.test_library_extract import World

BRACKET = """Results and discussion
The dichroism grows with [2].

References
[1] A. B. Smith, C. Jones, Resonant soft X-ray scattering of polymer blends. Macromolecules 45, 123 (2012).
doi:10.1021/ma300123x
[2] D. Lee, "Orientation in conjugated polymer films probed by RSoXS," Phys. Rev. Lett. 110, 4 (2013),
https://doi.org/10.1103/PhysRevLett.110.000004.
[3] E. Kim, Some unpublished notes on scattering contrast, 2019.
[4] F. Zhou, Machine learning for X-ray scattering analysis, arXiv:2101.01234v2 (2021).
Supporting Information
Figure S1 shows more data.
"""

NUMBERED = """REFERENCES
1. Collins, B. A. et al. Polarized X-ray scattering reveals non-crystalline orienta-
tional ordering in organic films. Nat. Mater. 11, 536 (2012). doi: 10.1038/nmat3310
2. Ade, H. & Hitchcock, A. P. NEXAFS microscopy and resonant scattering. Polymer 49, 643 (2008).
"""

AUTHOR_YEAR = """Bibliography
Smith, J. (2010). A study of block copolymer morphology with soft x-rays. J. Polym. Sci. 12, 1-9.
https://doi.org/10.1002/polb.12345.
Jones, K., & Wu, L. (2015). Domain purity in bulk heterojunctions measured at the carbon edge.
Adv. Mater. 27, 100.
"""


def test_bracketed_references_with_dois_arxiv_and_titles():
    refs = R.parse_reference_section(BRACKET)
    assert [r.index for r in refs] == [1, 2, 3, 4]
    one, two, three, four = refs
    assert one.doi == "10.1021/ma300123x" and one.year == 2012
    assert one.title == "Resonant soft X-ray scattering of polymer blends"
    assert two.doi == "10.1103/physrevlett.110.000004"
    assert two.title == "Orientation in conjugated polymer films probed by RSoXS"
    assert three.doi == "" and three.arxiv == "" and three.year == 2019
    assert four.arxiv == "2101.01234" and "Supporting" not in four.raw  # the section stops at the next heading


def test_numbered_references_rejoin_hyphenated_words():
    refs = R.parse_reference_section(NUMBERED)
    assert len(refs) == 2 and refs[0].doi == "10.1038/nmat3310"
    assert "orientational ordering" in refs[0].raw and refs[0].year == 2012
    assert refs[1].doi == "" and refs[1].year == 2008


def test_author_year_references():
    refs = R.parse_reference_section(AUTHOR_YEAR)
    assert len(refs) == 2 and refs[0].doi == "10.1002/polb.12345" and refs[0].year == 2010
    assert refs[1].year == 2015


def test_no_heading_is_none_and_an_empty_section_is_empty():
    assert R.parse_reference_section("Introduction\nNothing cited here.") is None
    assert R.parse_reference_section("References\n") == []


def _doc() -> dict:
    def rec(doi, refs):
        return {"sha256": doi, "doi": doi, "title": f"Paper {doi}", "parser": R.PARSER_REVISION, "status": "ok",
                "references": refs}

    return {"parser": R.PARSER_REVISION, "papers": {
        "a.pdf": rec("10.1/a", [{"index": 1, "raw": "B paper", "doi": "10.1/b", "title": "B", "year": 2020},
                                 {"index": 2, "raw": "Lib paper", "doi": "10.9/lib", "title": "L", "year": 2019},
                                 {"index": 3, "raw": "Outside", "doi": "10.5/out", "title": "Outside work", "year": 2001},
                                 {"index": 4, "raw": "Preprint", "arxiv": "2101.01234", "title": "P"},
                                 {"index": 5, "raw": "Only a title here", "title": "Only a title here"}]),
        "b.pdf": rec("10.1/b", [{"index": 1, "raw": "Outside again", "doi": "10.5/out", "title": "Outside work"}]),
        "c.pdf": {"sha256": "c", "doi": None, "title": None, "parser": R.PARSER_REVISION, "status": "no_section",
                  "references": []},
    }}


def test_resolve_and_coverage():
    doc = R.resolve(_doc(), {"10.9/lib": "rsoxs/2019/lib.pdf", "10.1/b": "rsoxs/2020/b.pdf"})
    refs = doc["papers"]["a.pdf"]["references"]
    assert refs[0]["in_bundle"] == "b.pdf" and refs[1]["in_library"] == "rsoxs/2019/lib.pdf"
    assert "in_bundle" not in refs[2] and "in_library" not in refs[2]
    block = R.coverage(doc, ["a.pdf", "b.pdf", "c.pdf", "d.pdf"])
    assert block["papers"] == 4 and block["papers_with_references"] == 2 and block["no_section"] == 1
    assert block["not_read"] == 1 and block["references"] == 6
    assert (block["with_doi"], block["with_arxiv"], block["title_only"]) == (4, 1, 1)
    assert (block["in_bundle"], block["in_library"], block["reference_only"]) == (1, 1, 3)
    assert block["completeness"] == 0.5 and block["identified"] == round(5 / 6, 3) and block["resolved"] == 0.4


def test_the_graph_layer_adds_publications_and_cites_edges_and_is_idempotent():
    doc = R.resolve(_doc(), {"10.9/lib": "rsoxs/2019/lib.pdf"})
    term = {"id": "matkg:P3HT", "name": "P3HT", "category": "Polymer"}
    graph = {"things": [dict(term)], "associations": []}
    counts = R.apply_to_graph(graph, doc)
    nodes = {n["id"]: n for n in graph["things"]}
    assert counts == {"publications": 5, "reference_only": 2, "cites": 5}
    assert nodes["publication:doi:10.1/a"]["in_bundle"] is True
    assert nodes["publication:doi:10.1/b"]["in_bundle"] is True and nodes["publication:doi:10.1/b"]["reference_only"] is False
    lib = nodes["publication:doi:10.9/lib"]
    assert lib["in_library"] is True and lib["library_relpath"] == "rsoxs/2019/lib.pdf" and lib["reference_only"] is False
    out = nodes["publication:doi:10.5/out"]
    assert out["reference_only"] is True and out["doi"] == "10.5/out" and out["name"] == "Outside work"
    assert nodes["publication:arxiv:2101.01234"]["reference_only"] is True
    assert "publication:file:c.pdf" not in nodes   # a paper citing nothing identified adds no node
    cites = {(e["subject"], e["object"]) for e in graph["associations"]}
    assert ("publication:doi:10.1/b", "publication:doi:10.5/out") in cites and len(cites) == 5
    edge = graph["associations"][0]
    assert edge["predicate"] == "rel:cites" and edge["via"] == "reference_text"
    assert edge["has_evidence"] == edge["evidence"][0]["text"] and edge["evidence"][0]["kind"] == "reference_list"
    assert nodes["matkg:P3HT"] == term   # term nodes are never touched
    before = json.dumps(graph, sort_keys=True)
    R.apply_to_graph(graph, doc)
    assert json.dumps(graph, sort_keys=True) == before


def test_rebuild_kg_applies_the_layer_only_next_to_a_references_file(tmp_path):
    terms = {"metadata": {}, "code_snippets": [], "terms": [
        {"term": "P3HT", "category": "Polymer", "definition": "d", "source_papers": ["a.pdf"], "relations": []}]}
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "terms.json").write_text(json.dumps(terms))
    result = kg_update.rebuild_kg(str(plain / "terms.json"), str(plain / "kg.json"))
    assert "citations" not in result and result["nodes"] == 1
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "terms.json").write_text(json.dumps(terms))
    R.save(bundle, R.resolve(_doc(), {}))
    result = kg_update.rebuild_kg(str(bundle / "terms.json"), str(bundle / "kg.json"))
    assert result["citations"]["cites"] == 5 and result["nodes"] == 1 + result["citations"]["publications"]
    kg = json.loads((bundle / "kg.json").read_text())
    assert sum(1 for e in kg["associations"] if e["predicate"] == "rel:cites") == 5


def test_the_extraction_reads_references_links_the_library_and_records_coverage(tmp_path, monkeypatch):
    world = World(tmp_path)
    world.put("a.pdf", "P3HT|Polymer\n")
    world.put("b.pdf", "PCBM|Molecule\n")
    world.put("c.pdf", "RSoXS|ExperimentalTechnique\n")
    texts = {"a.pdf": "References\n[1] B. Two, A paper on soft x-ray scattering contrast. J. X 1, 2 (2020). "
                      "doi:10.1000/b\n[2] C. Out, An outside study of polymer blend morphology. J. Y 3, 4 (2001). "
                      "doi:10.5555/out\n",
             "b.pdf": "References\n[1] C. Out, An outside study of polymer blend morphology. J. Y 3, 4 (2001). "
                      "doi:10.5555/out\n",
             "c.pdf": "no reference list here"}
    monkeypatch.setattr(R, "read_tail_text", lambda path, **kw: texts[Path(path).name])
    ids = world.ids("a.pdf", "b.pdf", "c.pdf")
    for rel, doi in (("a.pdf", "10.1000/a"), ("b.pdf", "10.1000/b")):
        world.service.catalog.fill_identity(rel, title=None, doi=doi, source="test")
    params = world.params(["a.pdf", "b.pdf", "c.pdf"])
    assert params["papers"] == ids
    handle, state = world.run(params)
    assert state is JobState.SUCCEEDED, world.job_error(handle)
    bundle = world.bundle()
    refs = json.loads((bundle.directory / R.REFERENCES_FILE).read_text())
    assert refs["papers"]["a.pdf"]["references"][0]["in_bundle"] == "b.pdf"
    assert refs["papers"]["c.pdf"]["status"] == "no_section"
    block = bundle.manifest["references"]
    assert block["papers"] == 3 and block["papers_with_references"] == 2 and block["completeness"] == round(2 / 3, 3)
    assert block["in_bundle"] == 1 and block["reference_only"] == 2
    kg = json.loads(bundle.file(B.KG_FILE).read_text())
    cites = {(e["subject"], e["object"]) for e in kg["associations"] if e["predicate"] == "rel:cites"}
    assert cites == {("publication:doi:10.1000/a", "publication:doi:10.1000/b"),
                     ("publication:doi:10.1000/a", "publication:doi:10.5555/out"),
                     ("publication:doi:10.1000/b", "publication:doi:10.5555/out")}
    out = next(n for n in kg["things"] if n["id"] == "publication:doi:10.5555/out")
    assert out["reference_only"] is True and out["paper_title"] == "An outside study of polymer blend morphology"


def test_a_fork_keeps_the_reference_lists(tmp_path):
    store = B.BundleStore(tmp_path / "kgs")
    store.create("parent", schema={"id": "matkg_schema@0.3.1", "version": "0.3.1", "sha256": "x"})
    R.save(store.get("parent").directory, _doc())
    child = store.fork("parent", "child")
    assert R.load(child.directory)["papers"].keys() == _doc()["papers"].keys()


def test_an_unreadable_pdf_is_a_status(tmp_path):
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"not a pdf")
    record = R.paper_record(bad, sha256="s")
    assert record["status"] == "unreadable" and record["references"] == []


def test_titles_of_common_citation_styles():
    cases = {
        "B. A. Collins, J. E. Cochran, H. Yan, Nat. Mater. 11, 536 (2012).": "",   # physics style prints no title
        "Collins, B. A.; Ade, H. Quantitative compositional analysis of organic thin films using transmission NEXAFS "
        "spectroscopy. J. Electron Spectrosc. Relat. Phenom. 2012, 185, 119-128.":
            "Quantitative compositional analysis of organic thin films using transmission NEXAFS spectroscopy",
        "Jimmy Lei Ba, Jamie Ryan Kiros, and Geoffrey E Hinton. Layer normalization. arXiv preprint arXiv:1607.06450, "
        "2016.": "Layer normalization",
        "M. Lin, Q. Chen, and S. Yan. Network in network. arXiv:1312.4400, 2013.": "Network in network",
        "Gann E, et al. Soft x-ray scattering facility at the Advanced Light Source. Rev Sci Instrum. 2012;83(4):045110.":
            "Soft x-ray scattering facility at the Advanced Light Source",
    }
    for raw, title in cases.items():
        assert R._reference(1, raw).title == title, raw  # noqa: SLF001 - the parser's own unit
    assert R._reference(1, "M. Lin, Q. Chen, and S. Yan. Network in network. arXiv:1312.4400, 2013.").arxiv == "1312.4400"  # noqa: SLF001


def test_an_entry_running_into_an_appendix_ends_the_list():
    text = "References\n[1] A. Author, A real title of a paper. J. 1, 2 (2001).\n" + ("appendix body text " * 120)
    (only,) = R.parse_reference_section(text)
    assert len(only.raw) <= R.MAX_RAW_CHARS and only.title == "A real title of a paper"
