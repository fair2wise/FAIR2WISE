# FAIR2WISE public API for host agents (v0.1.4)

This is the contract a host agent (forge) codes against when it imports F2W as a Python package. It covers
`f2w.public.make_client` and the objects it returns. Everything named in `f2w.public.__all__` is public; anything
else in the package may change without notice. The older, context-taking `F2WClient` surface is described in
`docs/migration/public_api_spec.md` and is unchanged apart from `query_knowledge` and `trace_provenance` (section 6).

## 1. Install

```bash
pip install "fair2wise[agents] @ git+https://github.com/fair2wise/FAIR2WISE@v0.1.4"
```

* Python 3.12. The import name is `f2w`.
* `[agents]` adds `langchain-core`, `langchain-openai` and `langgraph`. No other extra is needed for `make_client`.
  `[parser]` (Docling, pypdfium2) is needed only to read PDFs (`read_paper`, `read_section`). `[semantic]` is
  needed only for `retrieval_backend="semantic"`. `[tiled]` installs the Tiled client in the range `tiled[client]>=0.2.21,<0.3` (the ALS Computing Hub runs 0.2.21; CI and the managed server run 0.2.23).
* `fair2wise[agents,tiled]` resolves alongside forge's stack: tiled 0.2.23, pydantic 2.14, pydantic-settings 2.11,
  langchain-core 1.8, langchain-openai 1.8, langgraph 1.2, openai 3.62, fastapi 0.165, numpy 2.5.

## 2. Minimum resource setup

| Use | What you need |
|---|---|
| Literature search, resolve, delegate (`graph_source="none"`) | Nothing beyond the wheel, plus OpenAlex settings (below). |
| Answers from the bundled knowledge graphs (`graph_source="json"`) | The graph files: `f2w-fetch-kg --dest DIR` (default `matkg_rsoxs_v4.json`, 44 MB; `--all` for every graph, about 270 MB; `--list` to see them). Pass the printed paths as `graph_paths`. |
| Reading PDFs (`read_paper`, `read_section`) | `state_dir=` (where PDFs and parses are kept) and the `[parser]` extra. |

The wheel ships `config.yml` and the schemas (`storage/schema/**`) as package data (`f2w/_resources`), read with
`importlib.resources`. `F2W_RESOURCE_ROOT` is not needed. Set it only to point at a tree of your own. The knowledge
graphs (`storage/kg`) and extraction corpora (`storage/terminology`) are never in the wheel.

OpenAlex has required an API key since 2026-02-13. Pass it explicitly: `make_client(..., openalex={"OPENALEX_API_KEY": ..., "OPENALEX_EMAIL": ...})`.
`make_client` reads nothing from the environment; to use the environment, pass `openalex=os.environ`.

## 3. Factory

```python
from f2w.public import make_client, create_literature_agent, envelope, contract_status

client = make_client(
    chat_model,                    # langchain_core BaseChatModel supplied by the host (e.g. vLLM via ChatOpenAI)
    graph_source="none",           # "none" | "json" | "tiled" ("tiled" raises ValueError until phase 3)
    graph_paths=None,              # JSON KG files when graph_source="json"
    state_dir=None,                # where F2W may write; None = in memory only (paper reading unavailable)
    openalex=None,                 # mapping: OPENALEX_API_KEY, OPENALEX_EMAIL, SEMANTIC_SCHOLAR_API_KEY, OPENALEX_CACHE_TTL
    http_client=None,              # optional httpx.Client for OpenAlex/PDF lookups (tests: MockTransport)
    evidence=None,                 # optional candidate evidence source (evidence/quantities mappings)
    retrieval_backend="lexical",   # "lexical" (no embedding model) | "semantic" (needs [semantic])
    materials_project=False,       # opt in to Materials Project lookups in graph answers (network)
    materials_project_api_key=None,  # required when materials_project=True; MP_API_KEY is never read
)  # -> EmbeddedClient
agent = create_literature_agent(client=client, chat_model=chat_model)  # -> EmbeddedLiteratureAgent
```

Errors at construction: `TypeError` (the model has no `invoke`), `ValueError` (unknown or unavailable
`graph_source`, `graph_paths` without `"json"`, `"json"` without `graph_paths`, `materials_project=True` without
a key or without `"json"`), `FileNotFoundError` (a missing
graph file). `create_literature_agent(client=..., chat_model=other)` raises `ValueError` when `other` is not the
model the client was built with.

## 4. Methods

None of these methods takes a request context (each acts as the local operator) or raises for a refusal. Each
returns a `ToolResult` (section 5).

| Method | Tool name in the result | Notes |
|---|---|---|
| `client.search_literature(query, *, limit=10, technique="", material="", year_from=None, year_to=None)` | `lit_search_papers` | External OpenAlex candidates in `data["papers"]`; `limit` 1 to 25. |
| `client.resolve_work(identifier)` | `lit_get_papers_by_doi` / `lit_get_work` / `lit_search_papers` | DOI (bare, `doi:`, URL), arXiv id, OpenAlex id (`W…` or URL), or a title: top five candidates, with a warning that they are not a confirmed identity. |
| `client.read_paper(work_id)` | `lit_read_paper` | Section names and counts by DOI; acquires an open-access PDF into `state_dir`. |
| `client.read_section(work_id, section)` | `lit_read_paper_section` | One bounded section with page and source version; on a miss, `data["available_sections"]`. |
| `client.get_evidence(evidence_ids)` | `evidence_lookup` | Candidate evidence records; `partial` when some ids are unknown. |
| `client.evidence_bundle(work_id, *, include_quotes=False)` | `evidence_bundle` | The bundle's JSON form in `data`; `ok` with no data when the client holds no evidence for the Work. |
| `client.answer_from_knowledge_sync(question, *, history=None)` (async: `answer_from_knowledge`) | `answer_from_knowledge` | The F2W QA answer from the graphs (`data["answer"]`, `data["citations"]`, evidence ids `kg:<graph>:<node>`). `unavailable` with `graph_source="none"`. |
| `client.query_knowledge(question, *, graphs=(), limit=10)` | `kg_query_knowledge` | Lexical node lookup without any model call (`data["hits"]`). |
| `client.trace_provenance(record_id)` | `kg_trace_provenance` | An evidence id gives `data["kind"]="evidence"`; a graph node id gives `"graph_node"` with source papers, publications and statements. |
| `agent.delegate(task, *, thread_id=None, tools=None)` (async: `adelegate`) | `f2w_delegate` | F2W's LangGraph agent plans with the host's model. `data`: `thread_id` (pass it back to continue), `answer`, `tool_calls` (tool and status, in order), `open_approvals`, `stopped`. `tools` narrows the tools offered. With `graph_source="none"` the agent is not offered `answer_from_knowledge`. |
| `client.info()` | — | `version`, `graph_source`, `graph_ids`, `graph_paths`, `model`, `state_dir`, `paper_reading`, `materials_project`, `tools`. Reads no file and calls no model (for a status endpoint). |
| `client.disclose(result)` | — | The person-facing projection (private keys dropped, paths made opaque). Results are agent-private until disclosed. |
| `client.close()` / `with make_client(...) as client:` | — | Closes the in-memory checkpointer and the HTTP client the factory built. |

`client.client` is the underlying `F2WClient`, for the context-taking methods.

## 5. ToolResult and statuses

`ToolResult` (pydantic, frozen) has the fields `tool`, `status`, `data`, `evidence` (`EvidenceRef` objects;
`result.evidence_ids` lists their ids), `warnings`, `error_code`, `retryable`, `provenance_id`, `artifact_refs`.

F2W keeps eight statuses. `contract_status(result)` maps them onto the five host statuses, and `envelope(result)`
returns a JSON-ready dict with nothing hidden:

| F2W `status` | `contract_status` | Meaning |
|---|---|---|
| `ok` | `ok` | Success. |
| `empty` | `ok` | Success with nothing found (`data` is `None`). |
| `partial` | `partial` | Part of the request answered (warnings say what is missing). |
| `awaiting_review` | `partial` | Waiting on a human approval. |
| `denied` | `denied` | Not allowed (`error_code` `denied`/`unauthenticated`). |
| `unavailable` | `unavailable` | A dependency could not answer (`retryable` says whether to try again). |
| `invalid` | `error` | Bad input (`error_code` `invalid_input`). |
| `error` | `error` | Any other failure (specific `error_code`). |

`envelope(result)` keys: `status`, `f2w_status`, `ok` (true for `ok`/`partial`), `tool`, `data`, `message` (the
warnings joined), `warnings`, `error_code`, `retryable`, `citations` (evidence ids), `publications`
(`data["publications"]` or `data["papers"]`, else `[]`), `provenance_id`.

## 6. Guarantees

* **The host's model for every model call.** The supervisor's planning and the retrieval judge and leeway calls go
  through `chat_model`. No CBORG or Ollama client is built on this path; tests/packaging/test_embedded_client.py and
  the smoke script fail if one is. F2W calls the model's synchronous `invoke`, from a worker thread when it is
  running async code. A LangChain OpenAI model shares one cached async HTTP client, and that client fails on any event
  loop other than the one it was first used on, so the host's loop and F2W's never share it.
* **Importing does nothing.** `import f2w.public` reads no `.env` file or environment variable, opens no socket,
  writes no file and imports no LangChain, LangGraph, OpenAI, FastAPI, Tiled or torch code.
* **Construction does nothing either.** `make_client` reads no `.env` file and no F2W setting from the environment,
  opens no socket and writes nothing outside `state_dir`. With `state_dir=None` it writes nothing at all (the
  OpenAlex cache and the LangGraph checkpointer are in memory). Libraries imported during construction read their
  own variables (httpx: `SSL_CERT_FILE`/`SSL_CERT_DIR`; LangGraph: `LANGGRAPH_*`).
* **Threads.** Methods may be called concurrently from worker threads, and the sync methods may be called from
  inside a running event loop. Retrieval queries run one at a time per client.
* **`query_knowledge` and `trace_provenance`** on `F2WClient` (and the client above) return results; they no longer
  raise `NotImplementedError`. Without a graph lookup they return `unavailable`.

### Environment variables that still apply

`make_client` reads none of these. The retrieval modules read them when they are first imported (on the first
`answer_from_knowledge` with `graph_source="json"`), and the host's environment decides their values:

| Variable | Effect |
|---|---|
| `KG_RAG_LLM_TIMEOUT` (default 120) | Timeout in seconds for one judge/leeway call. |
| `KG_RAG_TOPK`, `KG_RAG_MAX_HOPS`, `KG_RAG_CTX_CHARS` and the other `KG_RAG_*` retrieval tunables | Retrieval breadth and context size. |
| `F2W_TRACE_ENABLED`, `F2W_TRACE_DIR` | Opt-in run traces, written to `F2W_TRACE_DIR` (default `runs/traces` under the working directory). Off unless set. |
| `F2W_RESOURCE_ROOT`, `FAIR2WISE_CONFIG` | Override the packaged resources and `config.yml`. |

`MP_API_KEY` is not read on this path. The Materials Project lookup runs only when the host passes
`materials_project=True` with `materials_project_api_key`; it is off by default.

## 7. Where this differs from the forge plan's section 2

* The factory is `make_client`, as proposed. It returns an `EmbeddedClient`, not an `F2WClient`, because the
  section 2 methods take no request context. `client.client` is the `F2WClient`.
  `create_literature_agent(client=EmbeddedClient)` returns an `EmbeddedLiteratureAgent`, whose `delegate` is
  synchronous and returns a `ToolResult`.
* `evidence_bundle` takes a Work id (`doi:10.x/...`), not a question: F2W bundles candidate evidence per Work. For
  a question, use `answer_from_knowledge_sync` (evidence ids in `result.evidence_ids`) or `query_knowledge`.
* `graph_source="tiled"` raises `ValueError` until phase 3 (tasks L2/L3).
* The five host statuses are a mapping (`contract_status`) over F2W's eight; `envelope` carries both.

## 8. Versioning

Removing or renaming anything in `f2w.public.__all__`, or changing a signature incompatibly, bumps the minor version
(0.2.0). Additions bump the patch version. The package version equals the release tag (`v0.1.4`), and CI
(`package-smoke.yml`) checks this on every tag.
