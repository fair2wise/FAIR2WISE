"""Forge embedding (v0.1.4, tasks F2-F5): ``make_client`` and the context-free :class:`EmbeddedClient`.

Offline throughout: OpenAlex is an ``httpx.MockTransport``, the model is a fake LangChain chat model, and the graph
is a three-node JSON file. Covered:

* F2: the installed-wheel smoke script, run on this checkout;
* F4: every model call on the client's path (retrieval judge and supervisor) goes to the injected model; no
  CBORG/Ollama client is constructed;
* F5: import and construction in an empty HOME write no file, read no ``.env`` and open no socket; concurrent calls
  from a ``ThreadPoolExecutor``; ``query_knowledge``/``trace_provenance`` return results instead of raising;
* the section 2 status mapping (``contract_status``/``envelope``), ``resolve_work`` by DOI/OpenAlex id/title,
  ``make_client`` argument checks, ``f2w-fetch-kg`` (fake transport) and the packaged resource root.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

import httpx
import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))

import smoke_installed_client as smoke  # noqa: E402

from app import public  # noqa: E402
from app.modules import embedded, resources  # noqa: E402
from app.modules.commands import fetch_kg  # noqa: E402
from app.modules.contracts.errors import ErrorCode  # noqa: E402
from app.modules.contracts.tools import ToolResult, ToolStatus  # noqa: E402


class RuleModel:
    """A thread-safe fake LangChain model that answers by call shape, not by call order.

    An unbound call is the retrieval judge (JSON verdict). A call through ``bind_tools`` is the supervisor: it calls
    ``lit_search_papers`` and, once it sees the tool result, answers. Every call is recorded with the tools bound.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.bound: list[list[str]] = []
        self._lock = threading.Lock()
        self.model_name = "rule-model"

    def bind_tools(self, tools, **kwargs):
        names = [t["function"]["name"] if "function" in t else t.get("name") for t in tools]
        with self._lock:
            self.bound.append(names)
        return _Bound(self, names)

    def invoke(self, messages, *args, tools=None, **kwargs):
        from langchain_core.messages import AIMessage

        kinds = [getattr(m, "type", "") for m in messages]
        with self._lock:
            self.calls.append({"kinds": kinds, "thread": threading.get_ident(), "tools": tools})
        if tools is None:
            return AIMessage(content=json.dumps({"sufficient": True, "missing_topics": [],
                                                 "answer": "RSoXS probes chemical contrast [KG: RSoXS]."}))
        if kinds and kinds[-1] == "tool":
            return AIMessage(content="Found one candidate paper on RSoXS.")
        return AIMessage(content="", tool_calls=[{"name": "lit_search_papers", "args": {"query": "RSoXS"},
                                                  "id": f"call-{len(self.calls)}", "type": "tool_call"}])


class _Bound:
    def __init__(self, model: RuleModel, tools: list[str]) -> None:
        self.model, self.tools = model, tools

    def invoke(self, messages, *args, **kwargs):
        return self.model.invoke(messages, tools=self.tools)


def _http(status_for_search: int = 200) -> httpx.Client:
    transport = smoke.openalex_transport()
    if status_for_search == 200:
        return httpx.Client(transport=transport)

    def handler(request):
        if request.url.path == "/works":
            return httpx.Response(status_for_search)
        return transport.handle_request(request)

    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture
def graph(tmp_path):
    return smoke.tiny_graph(tmp_path / "matkg_demo.json")


@pytest.fixture
def no_provider_clients(monkeypatch):
    """Any CBORG/Ollama client construction fails the test (F4)."""
    from app.modules import kg_rag_api as krag
    from app.modules.term_extractor import clients

    def refuse(*args, **kwargs):
        raise AssertionError("a provider client was built; the injected model must be used")

    for target, name in ((krag, "make_chat_client"), (krag, "CBorgClient"), (krag, "OllamaClient"),
                         (clients, "make_chat_client"), (clients, "CBorgChatClient"), (clients, "OllamaChatClient")):
        monkeypatch.setattr(target, name, refuse)


# ------------------------------------------------------------------------------------------- F2


def test_smoke_script_passes_on_the_checkout(tmp_path):
    out = subprocess.run([sys.executable, str(Path(smoke.__file__)), "--package", "app", "--workdir",
                          str(tmp_path / "w")], cwd=REPO, capture_output=True, text=True, check=False,
                         env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONPATH": str(REPO)})
    assert out.returncode == 0, out.stderr[-3000:] + out.stdout[-2000:]
    summary = json.loads(out.stdout.strip().splitlines()[-1])
    assert summary["model_calls"] == 3 and summary["sockets_attempted"] == []
    assert summary["delegate"]["data"]["tool_calls"] == [{"tool": "lit_search_papers", "status": "ok"}]


def test_smoke_ingest_check_passes_on_the_checkout(tmp_path):
    pytest.importorskip("pypdfium2")
    out = subprocess.run([sys.executable, str(Path(smoke.__file__)), "--package", "app", "--ingest", "--workdir",
                          str(tmp_path / "w")], cwd=REPO, capture_output=True, text=True, check=False,
                         env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONPATH": str(REPO)})
    assert out.returncode == 0, out.stderr[-3000:] + out.stdout[-2000:]
    summary = json.loads(out.stdout.strip().splitlines()[-1])
    assert summary["ingest"]["hits"] >= 1 and summary["ingest"]["used"]["model_calls"] > 0


# ------------------------------------------------------------------------------------------- F4


def test_every_model_call_goes_through_the_injected_model(graph, no_provider_clients):
    model = RuleModel()
    with public.make_client(model, graph_source="json", graph_paths=[graph], http_client=_http()) as client:
        answered = client.answer_from_knowledge_sync("What does RSoXS probe?")
        assert answered.status is ToolStatus.OK, answered.warnings
        assert answered.data["answer"].startswith("RSoXS probes")
        judge_calls = len(model.calls)
        assert judge_calls >= 1  # the retrieval judge used the host's model
        delegated = public.create_literature_agent(client=client).delegate("Find RSoXS papers")
        assert delegated.status is ToolStatus.OK, delegated.warnings
        assert len(model.calls) == judge_calls + 2  # supervisor: tool call, then answer
        assert delegated.data["answer"] == "Found one candidate paper on RSoXS."


def test_supervisor_without_a_graph_is_not_offered_the_answer_tool(no_provider_clients):
    model = RuleModel()
    with public.make_client(model, http_client=_http()) as client:
        result = public.create_literature_agent(client=client, chat_model=model).delegate("Find RSoXS papers")
    assert result.status is ToolStatus.OK
    assert model.bound and all("answer_from_knowledge" not in tools for tools in model.bound)
    assert "lit_search_papers" in model.bound[0]


# ------------------------------------------------------------------------------------------- F5


_SIDE_EFFECT_PROBE = r"""
import json, os, socket, sys
from pathlib import Path
attempts = []
def refuse(*a, **k):
    attempts.append(repr(a[:2])); raise OSError("blocked")
socket.socket.connect = refuse; socket.getaddrinfo = refuse; socket.create_connection = refuse
home = Path(os.environ["HOME"])
before = sorted(str(p) for p in home.rglob("*"))
import app.public as public
from langchain_core.language_models.fake_chat_models import FakeListChatModel
model = FakeListChatModel(responses=["unused"])
graph = Path(sys.argv[1])
clients = [public.make_client(model), public.make_client(model, graph_source="json", graph_paths=[graph])]
after = sorted(str(p) for p in home.rglob("*"))
print(json.dumps({"new_files": sorted(set(after) - set(before)), "sockets": attempts,
                  "dotenv": os.environ.get("F2W_DOTENV_SENTINEL")}))
"""


def test_import_and_construction_have_no_side_effects(tmp_path, graph):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".env").write_text("F2W_DOTENV_SENTINEL=loaded\nKG_RAG_BACKEND=cborg\n")
    out = subprocess.run([sys.executable, "-c", _SIDE_EFFECT_PROBE, str(graph)], cwd=home, capture_output=True,
                         text=True, check=False,
                         env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home),
                              "PYTHONPATH": str(REPO)})
    assert out.returncode == 0, out.stderr[-3000:]
    report = json.loads(out.stdout.strip().splitlines()[-1])
    assert report == {"new_files": [], "sockets": [], "dotenv": None}


def test_state_dir_is_the_only_place_written(tmp_path, graph, no_provider_clients):
    state = tmp_path / "state"
    with public.make_client(RuleModel(), graph_source="json", graph_paths=[graph], state_dir=state,
                            http_client=_http()) as client:
        assert client.info()["paper_reading"] is True
        assert client.search_literature("RSoXS").status is ToolStatus.OK
    written = {p.relative_to(tmp_path).parts[0] for p in tmp_path.rglob("*")}
    assert written == {"state", "matkg_demo.json"}


def test_concurrent_calls_from_worker_threads(graph, no_provider_clients):
    model = RuleModel()
    with public.make_client(model, graph_source="json", graph_paths=[graph], http_client=_http()) as client:
        agent = public.create_literature_agent(client=client)
        jobs = [lambda: client.search_literature("RSoXS PM6:Y6"),
                lambda: client.answer_from_knowledge_sync("What does RSoXS probe?"),
                lambda: client.query_knowledge("RSoXS"),
                lambda: agent.delegate("Find RSoXS papers"),
                lambda: client.resolve_work("10.1/rsoxs")] * 4
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda job: job(), jobs))
    assert [r.status for r in results] == [ToolStatus.OK] * len(jobs), [(r.tool, r.warnings) for r in results]
    assert len({c["thread"] for c in model.calls}) > 1


def test_sync_methods_work_inside_a_running_event_loop(graph, no_provider_clients):
    with public.make_client(RuleModel(), graph_source="json", graph_paths=[graph], http_client=_http()) as client:
        async def from_async_code():
            return client.answer_from_knowledge_sync("What does RSoXS probe?")

        assert asyncio.run(from_async_code()).status is ToolStatus.OK


def test_query_knowledge_and_trace_provenance(graph, no_provider_clients):
    with public.make_client(RuleModel(), graph_source="json", graph_paths=[graph], http_client=_http()) as client:
        found = client.query_knowledge("RSoXS scattering")
        assert found.status is ToolStatus.OK and found.data["hits"][0]["id"] == "matkg:RSoXS"
        assert found.data["graph_ids"] == ["demo"]
        assert public.contract_status(client.query_knowledge("RSoXS", graphs=["nope"])) == "error"
        assert client.query_knowledge("zzzz-no-match").status is ToolStatus.EMPTY
        traced = client.trace_provenance("matkg:RSoXS")
        assert traced.status is ToolStatus.OK and traced.data["kind"] == "graph_node"
        assert traced.data["source_papers"] == ["10.1/rsoxs.pdf"] and traced.data["statement_count"] == 1
        assert client.trace_provenance("matkg:unknown").status is ToolStatus.EMPTY
    with public.make_client(RuleModel(), http_client=_http()) as bare:
        assert public.contract_status(bare.query_knowledge("RSoXS")) == "unavailable"
        assert bare.trace_provenance("matkg:RSoXS").status is ToolStatus.EMPTY  # evidence sink only, no graph


@pytest.fixture
def mp_calls(monkeypatch):
    """Record Materials Project lookups (``MP_API_KEY`` set in the environment) instead of calling the network."""
    from app.modules.f2w_agent import retrieval_agent

    calls: list[str | None] = []

    def fake_lookup(question, *, limit=3, api_key=None):
        calls.append(api_key)
        return {"triggered": True, "queries": ["TiO2"], "records": [], "context": "", "skipped": None}

    monkeypatch.setenv("MP_API_KEY", "from-the-environment")
    monkeypatch.setattr(retrieval_agent, "lookup_materials_project", fake_lookup)
    return calls


def test_materials_project_is_off_by_default_even_with_mp_api_key_set(graph, no_provider_clients, mp_calls):
    with public.make_client(RuleModel(), graph_source="json", graph_paths=[graph], http_client=_http()) as client:
        assert client.info()["materials_project"] is False
        assert client.answer_from_knowledge_sync("What does RSoXS probe in TiO2?").status is ToolStatus.OK
    assert mp_calls == []


def test_materials_project_runs_only_when_enabled_with_an_explicit_key(graph, no_provider_clients, mp_calls):
    with public.make_client(RuleModel(), graph_source="json", graph_paths=[graph], http_client=_http(),
                            materials_project=True, materials_project_api_key="host-key") as client:
        assert client.info()["materials_project"] is True
        assert client.answer_from_knowledge_sync("What does RSoXS probe in TiO2?").status is ToolStatus.OK
    assert mp_calls == ["host-key"]
    with pytest.raises(ValueError, match="materials_project_api_key"):
        public.make_client(RuleModel(), graph_source="json", graph_paths=[graph], materials_project=True)
    with pytest.raises(ValueError, match="graph_source='json'"):
        public.make_client(RuleModel(), materials_project=True, materials_project_api_key="host-key")


# ------------------------------------------------------------------------------------------- statuses


@pytest.mark.parametrize("status,code,expected", [
    (ToolStatus.OK, None, "ok"), (ToolStatus.EMPTY, None, "ok"), (ToolStatus.PARTIAL, None, "partial"),
    (ToolStatus.AWAITING_REVIEW, None, "partial"), (ToolStatus.DENIED, ErrorCode.DENIED, "denied"),
    (ToolStatus.UNAVAILABLE, ErrorCode.UNAVAILABLE, "unavailable"), (ToolStatus.INVALID, ErrorCode.INVALID_INPUT, "error"),
    (ToolStatus.ERROR, ErrorCode.INTERNAL, "error"),
])
def test_every_status_maps_onto_the_five_contract_statuses(status, code, expected):
    result = ToolResult(tool="t", status=status, error_code=code, warnings=("w",))
    assert public.contract_status(result) == expected
    env = public.envelope(result)
    assert env["status"] == expected and env["f2w_status"] == status.value and env["message"] == "w"
    assert env["ok"] is (expected in ("ok", "partial"))
    assert set(env) == {"status", "f2w_status", "ok", "tool", "data", "message", "warnings", "error_code", "retryable",
                        "citations", "publications", "provenance_id"}


def test_failures_come_back_as_results(no_provider_clients):
    with public.make_client(RuleModel(), http_client=_http(503)) as client:
        down = client.search_literature("RSoXS")
        assert public.contract_status(down) == "unavailable" and down.retryable
        assert public.contract_status(client.search_literature("RSoXS", limit=30)) == "error"
        assert public.contract_status(client.answer_from_knowledge_sync("q")) == "unavailable"
        assert public.contract_status(client.read_paper("10.1/rsoxs")) == "unavailable"  # no state_dir
        assert client.evidence_bundle("doi:10.1/rsoxs").status is ToolStatus.EMPTY


def test_resolve_work_by_doi_openalex_id_and_title(no_provider_clients):
    with public.make_client(RuleModel(), http_client=_http()) as client:
        by_doi = client.resolve_work("https://doi.org/10.1/rsoxs")
        assert by_doi.status is ToolStatus.OK and by_doi.data["papers"][0]["doi"] == "10.1/rsoxs"
        by_id = client.resolve_work("https://openalex.org/W2741809807")
        assert by_id.status is ToolStatus.OK and by_id.tool == "lit_get_work"
        assert client.resolve_work("W9999999999").status is ToolStatus.EMPTY
        by_title = client.resolve_work("RSoXS of PM6:Y6 films")
        assert by_title.status is ToolStatus.OK and "title search" in by_title.warnings[-1]
        assert client.resolve_work("10.1/unknown").status is ToolStatus.EMPTY


def test_make_client_argument_checks(tmp_path, graph):
    model = RuleModel()
    with pytest.raises(TypeError):
        public.make_client(object())
    with pytest.raises(ValueError, match="phase 3"):
        public.make_client(model, graph_source="tiled")
    with pytest.raises(ValueError, match="graph_paths"):
        public.make_client(model, graph_source="json")
    with pytest.raises(FileNotFoundError):
        public.make_client(model, graph_source="json", graph_paths=[tmp_path / "missing.json"])
    with pytest.raises(ValueError, match="only used"):
        public.make_client(model, graph_paths=[graph])
    with pytest.raises(ValueError, match="graph_source"):
        public.make_client(model, graph_source="neo4j")  # type: ignore[arg-type]
    client = public.make_client(model)
    with pytest.raises(ValueError, match="built with"):
        public.create_literature_agent(client=client, chat_model=RuleModel())
    assert client.info()["graph_source"] == "none" and client.info()["model"] == "rule-model"
    client.close()


def test_embedded_names_are_public():
    for name in ("make_client", "EmbeddedClient", "EmbeddedLiteratureAgent", "envelope", "contract_status",
                 "F2WClient", "LiteratureAgent", "create_literature_agent", "ToolResult"):
        assert name in public.__all__ and hasattr(public, name)
    assert embedded.CONTRACT_STATUSES == ("ok", "partial", "denied", "unavailable", "error")


# ------------------------------------------------------------------------------------------- F3


def _blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def _opener(files: dict[str, bytes], *, corrupt: str = ""):
    tree = {"tree": [{"path": f"storage/kg/{n}", "type": "blob", "size": len(d), "sha": _blob_sha(d)}
                     for n, d in files.items()] + [{"path": "storage/kg/sub/graph.json", "type": "blob",
                                                     "size": 1, "sha": "x"}]}
    seen: list[str] = []

    def open_(url):
        seen.append(url)
        if "/git/trees/" in url:
            return io.BytesIO(json.dumps(tree).encode())
        name = url.rsplit("/", 1)[-1]
        return io.BytesIO(files[name] + (b"!" if name == corrupt else b""))

    return open_, seen


def test_fetch_kg_lists_downloads_and_verifies(tmp_path):
    files = {"matkg_rsoxs_v4.json": b'{"things": []}', "matkg_other.json": b"{}"}
    opener, seen = _opener(files)
    assert [g.name for g in fetch_kg.list_graphs("v0.1.4", opener=opener)] == ["matkg_other.json",
                                                                              "matkg_rsoxs_v4.json"]
    paths = fetch_kg.fetch_graphs(tmp_path / "kg", ["matkg_rsoxs_v4.json"], ref="v0.1.4", opener=opener)
    assert paths == [tmp_path / "kg" / "matkg_rsoxs_v4.json"] and paths[0].read_bytes() == files["matkg_rsoxs_v4.json"]
    assert any(u.endswith("/v0.1.4/storage/kg/matkg_rsoxs_v4.json") for u in seen)
    seen.clear()
    fetch_kg.fetch_graphs(tmp_path / "kg", ["matkg_rsoxs_v4.json"], ref="v0.1.4", opener=opener)
    assert len(seen) == 1  # already present and verified: only the listing was read
    with pytest.raises(fetch_kg.FetchError, match="not a graph"):
        fetch_kg.fetch_graphs(tmp_path / "kg", ["nope.json"], ref="v0.1.4", opener=opener)


def test_fetch_kg_deletes_a_file_that_does_not_verify(tmp_path):
    opener, _ = _opener({"matkg_rsoxs_v4.json": b"{}"}, corrupt="matkg_rsoxs_v4.json")
    with pytest.raises(fetch_kg.FetchError, match="blob id"):
        fetch_kg.fetch_graphs(tmp_path, ["matkg_rsoxs_v4.json"], ref="main", opener=opener)
    assert list(tmp_path.iterdir()) == []


def test_installed_wheel_reads_its_packaged_resources(tmp_path, monkeypatch):
    packaged = tmp_path / "f2w" / "_resources"
    (packaged / "storage" / "schema").mkdir(parents=True)
    (packaged / "config.yml").write_text("kg_rag: {}\n")
    monkeypatch.delenv(resources.RESOURCE_ROOT_VAR, raising=False)
    monkeypatch.setattr(resources, "is_checkout", lambda: False)
    monkeypatch.setattr(resources._importlib_resources, "files", lambda package: tmp_path / "f2w")
    assert resources.resource_root() == packaged
    assert resources.resolve_resource("storage/schema/x.yaml") == packaged / "storage/schema/x.yaml"


def test_setup_packages_the_small_resources_only():
    import ast

    tree = ast.parse((REPO / "setup.py").read_text())
    value = next(n.value for n in ast.walk(tree) if isinstance(n, ast.Assign)
                 and getattr(n.targets[0], "id", "") == "PACKAGED_RESOURCES")
    assert ast.literal_eval(value) == ("config.yml", "storage/schema")
    manifest = (REPO / "MANIFEST.in").read_text()
    assert "prune storage/kg" in manifest and "include config.yml" in manifest


def test_ci_runs_the_smoke_against_a_clean_venv_install():
    import yaml

    job = yaml.safe_load((REPO / ".github" / "workflows" / "package-smoke.yml").read_text())["jobs"]["package-smoke"]
    script = "\n".join(step.get("run", "") for step in job["steps"])
    assert "python -m build" in script and "[agents]" in script and "pip check" in script
    assert "python -I smoke_installed_client.py" in script and "cd /tmp" in script
    assert "[agents,ingest]" in script and "--ingest" in script


def test_versions_agree():
    import tomllib

    from app.modules.tracing.runtime import FALLBACK_VERSION

    version = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["version"]
    assert version == FALLBACK_VERSION == "0.1.5"


# ------------------------------------------------------------------------------------------- follow-ups from forge


def _oa_http(*, related=("W2741809807",)) -> httpx.Client:
    """``_http`` plus the DOI-URL work lookup, ``related_works`` and a refusing Semantic Scholar/Europe PMC."""
    base = smoke.openalex_transport()
    work = json.loads(base.handle_request(httpx.Request("GET", "https://api.openalex.org/works/W2741809807")).read())
    work["id"] = "https://openalex.org/W2741809807"  # the smoke work's W1 is shorter than the citing tool's id pattern

    def handler(request):
        path = request.url.path
        if request.url.host != "api.openalex.org":
            return httpx.Response(404)
        if path.startswith("/works/https://doi.org/"):
            return httpx.Response(200, json={**work, "related_works": [f"https://openalex.org/{w}" for w in related]})
        if path == "/works/W2741809807" and request.url.params.get("select") == "id,related_works":
            return httpx.Response(200, json={"id": work["id"],
                                             "related_works": [f"https://openalex.org/{w}" for w in related]})
        return base.handle_request(request)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_direct_calls_are_whole_unless_capped_and_delegation_keeps_its_bound(graph, no_provider_clients):
    with public.make_client(RuleModel(), http_client=_http()) as client:
        app = client.client.application
        assert app.limits.max_output_chars == 8000 and app.direct_limits.max_output_chars >= 10**9
        whole = client.search_literature("RSoXS")
    size = len(json.dumps(whole.data, sort_keys=True, default=str))
    assert whole.status is ToolStatus.OK and "truncated" not in whole.data
    if size > 1000:
        with public.make_client(RuleModel(), http_client=_http(), max_result_chars=1000) as capped:
            cut = capped.search_literature("RSoXS")
        assert cut.status is ToolStatus.PARTIAL and cut.data["truncated"] is True
    with pytest.raises(ValueError, match="max_result_chars"):
        public.make_client(RuleModel(), max_result_chars=10)


def test_an_expected_unavailable_answer_logs_one_line_and_no_traceback(caplog, no_provider_clients):
    import logging

    caplog.set_level(logging.DEBUG)
    with public.make_client(RuleModel(), http_client=_http()) as client:
        assert public.contract_status(client.answer_from_knowledge_sync("What is RSoXS?")) == "unavailable"
    records = [r for r in caplog.records if "answer_from_knowledge" in r.getMessage() or r.exc_info]
    assert records and all(r.exc_info is None and r.levelname == "INFO" for r in records)


def test_read_paper_says_why_there_is_no_pdf_and_where_to_open_it(tmp_path, no_provider_clients):
    prefix = "https://login.library.example/login?url="
    with public.make_client(RuleModel(), state_dir=tmp_path / "s", http_client=_http(),
                            library_proxy_prefix=prefix) as client:
        result = client.read_paper("10.1/rsoxs")
    env = public.envelope(result)
    assert env["status"] == "unavailable" and env["error_code"] == "unavailable"
    assert result.data["reason"] == "lookups_incomplete"
    assert result.data["lookups"]["unpaywall"] == "skipped:no_contact_email"
    assert result.data["open_url"] == prefix + "https://doi.org/10.1/rsoxs"
    assert "lookups were skipped or failed" in result.warnings[0]
    with pytest.raises(ValueError, match="library_proxy_prefix"):
        public.make_client(RuleModel(), library_proxy_prefix="http://insecure.example/?url=")


def test_a_pdf_the_person_supplied_is_stored_as_the_paper(tmp_path):
    with public.make_client(RuleModel(), state_dir=tmp_path / "s", http_client=_http()) as client:
        pdf = b"%PDF-1.4\n% supplied\n%%EOF\n"
        stored = client.store_paper_pdf("10.1/rsoxs", pdf)
        assert stored.status is ToolStatus.OK and stored.data["doi"] == "10.1/rsoxs"
        acquirer = client._papers.acquirer
        assert acquirer.cached(client.context(), "10.1/rsoxs") == stored.data["source_version"]
        assert client.store_paper_pdf("10.1/rsoxs", b"<html>").status is ToolStatus.INVALID
        assert client.store_paper_pdf("not a doi", pdf).status is ToolStatus.INVALID
    with public.make_client(RuleModel(), http_client=_http()) as bare:
        assert public.contract_status(bare.store_paper_pdf("10.1/rsoxs", pdf)) == "unavailable"


def test_citing_and_related_works(no_provider_clients):
    with public.make_client(RuleModel(), http_client=_oa_http()) as client:
        by_id = client.citing_works("W2741809807", limit=5)
        by_doi = client.citing_works("10.1/rsoxs")
        assert by_id.status is ToolStatus.OK and by_doi.status is ToolStatus.OK
        assert by_doi.data["papers"][0]["doi"] == "10.1/rsoxs"
        related = client.related_works("10.1/rsoxs")  # Semantic Scholar refuses (404 here): OpenAlex related works
        # F2W's rule for a paper list with a warning: partial (here: the answer came from the fallback source).
        assert related.status is ToolStatus.PARTIAL and related.data["papers"][0]["source"] == "openalex_related"
        assert any("OpenAlex related works instead" in w for w in related.warnings)


def test_graph_analysis_and_corpus_audit_availability(tmp_path, graph, no_provider_clients):
    other = smoke.tiny_graph(tmp_path / "matkg_other.json")
    with public.make_client(RuleModel(), graph_source="json", graph_paths=[graph, other],
                            http_client=_http()) as client:
        info = client.info()
        assert info["graph_analysis"] is True and info["corpus_audit"] is False
        stats = client.graph_statistics("demo")
        assert stats.status in (ToolStatus.OK, ToolStatus.PARTIAL), stats.warnings
        assert public.contract_status(client.graph_statistics()) == "error"  # two graphs: graph_id is needed
        compared = client.compare_graphs(["demo", "other"])
        assert compared.status in (ToolStatus.OK, ToolStatus.PARTIAL), compared.warnings
        assert client.paper_subgraph("10.1/rsoxs.pdf", graph_id="demo").status in (
            ToolStatus.OK, ToolStatus.PARTIAL, ToolStatus.EMPTY)
        assert public.contract_status(client.audit_corpus("anything")) == "unavailable"
    with public.make_client(RuleModel(), http_client=_http()) as bare:
        assert bare.info()["graph_analysis"] is False
        assert public.contract_status(bare.graph_statistics("demo")) == "unavailable"
    with pytest.raises(ValueError, match="corpus_dir"):
        public.make_client(RuleModel(), corpus_dir=tmp_path / "missing")


def test_figure_reading_is_registered_with_a_state_dir_and_offered_to_the_agent(tmp_path, no_provider_clients):
    with public.make_client(RuleModel(), http_client=_http()) as bare:
        assert bare.info()["figure_reading"] is False
        assert public.contract_status(bare.read_figures("10.1/rsoxs")) == "unavailable"
    model = RuleModel()
    with public.make_client(model, state_dir=tmp_path / "s", http_client=_http()) as client:
        assert client.info()["figure_reading"] is True
        for name in ("vision_extract_figures", "vision_read_scale", "vision_read_qrange", "vision_extract_tables",
                     "science_q_to_spacing"):
            assert name in client.info()["tools"]
        missing = client.read_figures("10.1/rsoxs")  # no open-access PDF in this offline world: a typed refusal
        assert public.contract_status(missing) in ("unavailable", "error")
        public.create_literature_agent(client=client).delegate("Find RSoXS papers")
    assert "vision_extract_figures" in model.bound[0]
