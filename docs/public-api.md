# FAIR2WISE public API for host agents (v0.1.8)

This is the contract a host agent (forge) codes against when it imports F2W as a Python package. It covers
`f2w.public.make_client` and the objects it returns. Everything named in `f2w.public.__all__` is public; anything
else in the package may change without notice. The older, context-taking `F2WClient` surface is described in
`docs/migration/public_api_spec.md` and is unchanged apart from `query_knowledge` and `trace_provenance` (section 6).

## 1. Install

```bash
pip install "fair2wise[agents] @ git+https://github.com/fair2wise/FAIR2WISE@v0.1.8"
```

* Python 3.12. The import name is `f2w`.
* `[agents]` adds `langchain-core`, `langchain-openai` and `langgraph`. No other extra is needed for `make_client`.
  `[parser]` (Docling, pypdfium2) is needed only to read PDFs (`read_paper`, `read_section`). `[semantic]` is
  needed only for `retrieval_backend="semantic"`. `[ingest]` (the agents stack plus pypdfium2) is needed only for
  `make_client(ingest=True)`. `[tiled]` installs the Tiled client in the range `tiled[client]>=0.2.21,<0.3` (the ALS Computing Hub runs 0.2.21; CI and the managed server run 0.2.23).
* `fair2wise[agents,tiled]` resolves alongside forge's stack: tiled 0.2.23, pydantic 2.14, pydantic-settings 2.11,
  langchain-core 1.8, langchain-openai 1.8, langgraph 1.2, openai 3.62, fastapi 0.165, numpy 2.5.

## 2. Minimum resource setup

| Use | What you need |
|---|---|
| Literature search, resolve, delegate (`graph_source="none"`) | Nothing beyond the wheel, plus OpenAlex settings (below). |
| Answers from the bundled knowledge graphs (`graph_source="json"`) | The graph files: `f2w-fetch-kg --dest DIR` (default `matkg_rsoxs_v4.json`, 44 MB; `--all` for every graph, about 270 MB; `--list` to see them). Pass the printed paths as `graph_paths`. |
| Reading PDFs (`read_paper`, `read_section`) and figures/tables (`read_figures` and the rest) | `state_dir=` (where PDFs and parses are kept) and the `[parser]` extra. |
| Knowledge-graph analysis (`graph_statistics`, `compare_graphs`, `paper_subgraph`) | `graph_source="json"`. |
| Corpus audit (`audit_corpus`) | `corpus_dir=`: a directory of F2W extracted-terms corpora (`<name>.json`, as in F2W's `storage/terminology`). |
| Summaries of extracted terms (`summarize_paper_terms`) | The terms and manifest files of an F2W extraction run. |
| Ingest into the host's own graph (`ingest_paper`, `ingest_folder` and the rest of section 4.1) | `ingest=True`, `state_dir=` and the `[ingest]` extra; `ingest_folders=[...]` for folder intake. No data download. |

The wheel ships `config.yml` and the schemas (`storage/schema/**`) as package data (`f2w/_resources`), read with
`importlib.resources`. `F2W_RESOURCE_ROOT` is not needed. Set it only to point at a tree of your own. The knowledge
graphs (`storage/kg`) and extraction corpora (`storage/terminology`) are never in the wheel.

### OpenAlex, Unpaywall and Semantic Scholar credentials

All three are optional. `make_client` reads none of them from the environment: pass them as
`openalex={"OPENALEX_API_KEY": ..., "OPENALEX_EMAIL": ..., "SEMANTIC_SCHOLAR_API_KEY": ...}` (or `openalex=os.environ`).
Without them nothing fails silently: a refused or throttled lookup shows up in the result.

| Setting | Without it |
|---|---|
| `OPENALEX_API_KEY` | OpenAlex still answered keyless requests when this release was tested (2026-12-16). Its policy since 2026-02-13 asks for a key, so keyless use may be rate-limited or refused at any time. A refusal is `unavailable` on search and resolve, and `lookups_incomplete` when reading a paper; it is never an empty result. |
| `OPENALEX_EMAIL` | Search and resolve work. Requests leave OpenAlex's polite pool, and **Unpaywall is skipped** when looking for a PDF (`lookups["unpaywall"] = "skipped:no_contact_email"`), so fewer open-access copies are found. |
| `SEMANTIC_SCHOLAR_API_KEY` | Semantic Scholar throttles keyless clients hard (HTTP 429). `related_works` then falls back to OpenAlex's related works (`partial` with a warning), and a PDF lookup reports `semantic_scholar: http_429`. |

When looking for a PDF, F2W asks these sources in order: the OpenAlex work's own open-access locations (including
its PubMed Central and arXiv copies, and the publisher PDF of an open-access Nature or Springer article), Unpaywall,
Semantic Scholar, Europe PMC and arXiv.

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
    max_result_chars=None,         # None: the host's own calls are never truncated; an int (>= 1000) caps them
    library_proxy_prefix=None,     # e.g. "https://login.library.example/login?url=": put in front of open_url
    corpus_dir=None,               # directory of extracted-terms corpora for audit_corpus
    ingest=False,                  # True: papers can be ingested into a graph under state_dir (needs state_dir)
    ingest_folders=(),             # folders ingest_folder may read (with ingest=True)
    ingest_budget_error=None,      # host's test: does this model failure mean "spending cap spent"? (pauses the job)
    pages_in_parallel=4,           # pages of one paper an ingest job reads at once (1-32); 1 for a rate-limited provider
)  # -> EmbeddedClient
agent = create_literature_agent(client=client, chat_model=chat_model)  # -> EmbeddedLiteratureAgent
```

Errors at construction: `TypeError` (the model has no `invoke`), `ValueError` (unknown or unavailable
`graph_source`, `graph_paths` without `"json"`, `"json"` without `graph_paths` (allowed with `ingest=True`: the client
then answers from the ingested graph alone), `pages_in_parallel` outside 1-32, `materials_project=True` without
a key or without `"json"`, `max_result_chars` below 1000, an invalid `library_proxy_prefix`, a `corpus_dir` that is
not a directory, `ingest=True` without `state_dir`, `ingest_folders` without `ingest=True` or naming a missing
directory), `FileNotFoundError` (a missing
graph file). `create_literature_agent(client=..., chat_model=other)` raises `ValueError` when `other` is not the
model the client was built with.

## 4. Methods

None of these methods takes a request context (each acts as the local operator) or raises for a refusal. Each
returns a `ToolResult` (section 5).

| Method | Tool name in the result | Notes |
|---|---|---|
| `client.search_literature(query, *, limit=10, technique="", material="", year_from=None, year_to=None)` | `lit_search_papers` | External OpenAlex candidates in `data["papers"]`; `limit` 1 to 25. |
| `client.resolve_work(identifier)` | `lit_get_papers_by_doi` / `lit_get_work` / `lit_search_papers` | DOI (bare, `doi:`, URL), arXiv id, OpenAlex id (`W…` or URL), or a title: top five candidates, with a warning that they are not a confirmed identity. |
| `client.read_paper(work_id)` | `lit_read_paper` | Section names and counts by DOI; acquires an open-access PDF into `state_dir`. When no PDF can be stored, see "No PDF" below. |
| `client.read_section(work_id, section)` | `lit_read_paper_section` | One bounded section with page and source version; on a miss, `data["available_sections"]`. |
| `client.store_paper_pdf(work_id, pdf)` | `store_paper_pdf` | Stores a PDF the person obtained themselves (bytes; for example through `open_url`) as the paper with DOI `work_id`. Afterwards `read_paper`, `read_section` and the figure methods read it. `invalid` for a non-DOI or non-PDF. |
| `client.citing_works(work_id, *, limit=10)` | `lit_find_citing_papers` | Later works citing a DOI or OpenAlex `W` id, most-cited first; `limit` 1 to 25. |
| `client.related_works(work_id, *, limit=10)` | `lit_find_related_papers` | Semantic Scholar recommendations, else OpenAlex's related works (`partial`, with a warning naming the fallback); `limit` 1 to 20. |
| `client.read_figures(work_id, *, figure_id=None, page=None, use_ocr=False)` | `vision_extract_figures` | Figures and panels from the PDF text layer: geometry, readings and uncertainties, each with a page/figure/panel locator. Withheld readings are findings. |
| `client.classify_figure(work_id, *, figure_id=None, panel=None)` | `vision_classify_figure` | Figure or panel type from its caption (text only; the host's model cross-checks). |
| `client.read_scale_bars(work_id, *, figure_id=None, panel=None)` | `vision_read_scale` | Per-panel scale bars; ambiguous ones are withheld. |
| `client.read_q_range(work_id, *, figure_id=None, panel=None)` | `vision_read_qrange` | Per-panel q-axis ranges in nm^-1 with the unit source. |
| `client.read_orientation(work_id, *, figure_id=None)` | `vision_read_orientation` | Orientation statements the paper makes about a figure. |
| `client.read_tables(work_id, *, table_id=None, page=None)` | `vision_extract_tables` | Tables with cell text and geometry. |
| `client.graph_statistics(graph_id=None)` | `kg_compute_statistics` | Counts by type, degree and growth of one graph (`graph_id` may be omitted when there is exactly one). |
| `client.compare_graphs(graph_ids)` | `kg_compare_snapshots` | What changed across 2 to 12 graphs, in order. |
| `client.paper_subgraph(paper, *, graph_id=None, max_nodes=None, max_edges=None)` | `kg_paper_subgraph` | What one graph holds about one paper. |
| `client.audit_corpus(corpus, *, sections=None)` | `curate_audit_corpus` | Read-only audit of one corpus in `corpus_dir`; `unavailable` without it. |
| `client.summarize_paper_terms(terms_path, manifest_path, filename, *, paper_id=None, max_terms=None, query="")` | `lit_summarize_extracted_terms` | Deterministic summary of one paper's F2W-extracted terms, from the files of an F2W extraction run that the host names. Not offered to `delegate`. |
| `client.get_evidence(evidence_ids)` | `evidence_lookup` | Candidate evidence records; `partial` when some ids are unknown. |
| `client.evidence_bundle(work_id, *, include_quotes=False)` | `evidence_bundle` | The bundle's JSON form in `data`; `ok` with no data when the client holds no evidence for the Work. |
| `client.answer_from_knowledge_sync(question, *, history=None)` (async: `answer_from_knowledge`) | `answer_from_knowledge` | The F2W QA answer from the graphs (`data["answer"]`, `data["citations"]`, evidence ids `kg:<graph>:<node>`). `unavailable` with `graph_source="none"`. |
| `client.query_knowledge(question, *, graphs=(), limit=10)` | `kg_query_knowledge` | Lexical node lookup without any model call (`data["hits"]`). |
| `client.trace_provenance(record_id)` | `kg_trace_provenance` | An evidence id gives `data["kind"]="evidence"`; a graph node id gives `"graph_node"` with source papers, publications and statements. |
| `agent.delegate(task, *, thread_id=None, tools=None)` (async: `adelegate`) | `f2w_delegate` | F2W's LangGraph agent plans with the host's model. `data`: `thread_id` (pass it back to continue), `answer`, `tool_calls` (tool and status, in order), `open_approvals`, `stopped`. `tools` narrows the tools offered. With `graph_source="none"` the agent is not offered `answer_from_knowledge`. |
| `client.info()` | — | `version`, `graph_source`, `graph_ids`, `graph_paths`, `model`, `state_dir`, `paper_reading`, `figure_reading`, `graph_analysis`, `corpus_audit`, `materials_project`, `ingest`, `ingest_folders` (how many are trusted), `ingest_graph` (with ingest: `graph_id` `f2w_ingested`, `graph_path`, `exists`, `papers`, `nodes`, `edges`, `written_at`, `trusted_folders`, `aliases`; else `None`), `tools`. Calls no model; with ingest it reads two small files under `state_dir/ingest` (for a status endpoint). |
| `client.disclose(result)` | — | The person-facing projection (private keys dropped, paths made opaque). Results are agent-private until disclosed. |
| `client.close()` / `with make_client(...) as client:` | — | Stops ingest jobs (after their in-flight calls), closes the in-memory checkpointer and the HTTP client the factory built. |

`client.client` is the underlying `F2WClient`, for the context-taking methods.

### 4.1 Ingest into the host's own graph (`ingest=True`)

Every call returns a `ToolResult`. A write is always two steps: a planning call returns `awaiting_review` with
`data["approval_id"]` and the cost estimate; nothing is extracted, merged, removed or written until the host passes
the person's decision on with `approve` or `reject`.

| Method | Tool name | Notes |
|---|---|---|
| `client.ingest_paper(work_id, *, max_model_calls=None, merge_during_extraction=False, max_pages=None)` | `f2w_ingest_paper` | Plan one paper (a DOI): the PDF stored with `store_paper_pdf`, else an open-access copy acquired now. `awaiting_review`; `data`: `approval_id`, `kind`, `estimate`, `max_model_calls`, `options`, `papers` (one entry: `key`, `doi`, `pages`, `text_pages`, `already_ingested` ...). Ingesting a paper again replaces its record. `merge_during_extraction` and `max_pages`: see "Extraction modes". With no PDF to be had, `data` is the "No PDF" data below. |
| `client.ingest_folder(path, *, dry_run=True, resume=True, limit=0, doi_check=None, max_model_calls=None, merge_during_extraction=False, max_pages=None)` | `f2w_ingest_folder` | A verdict for every PDF in a trusted folder (`ready`, `skipped:already_ingested`, `skipped:duplicate_doi`, `skipped:no_doi`, `skipped:no_text`, `skipped:openalex_unreachable`, `failed:read` ...; each with `retryable`), `counts`, `retryable` (how many) and the `estimate`. `dry_run=True` plans and writes nothing (`ok`); `dry_run=False` also returns a plan (`awaiting_review`). `resume=True` skips files already ingested from the same bytes. A folder outside `ingest_folders` is `denied`. `doi_check`: see below. |
| `client.update_graph(work_ids, *, max_model_calls=None, merge_during_extraction=False, max_pages=None)` | `f2w_update_graph` | Plan re-extracting papers already in the graph (their records are replaced). `invalid` for a paper never ingested. |
| `client.remove_paper(work_id)` | `f2w_remove_paper` | Plan taking a paper (a DOI, a `sha256:` key, or a list of them) out of the graph: its terms, its ledger record and its graph entries. `not_found` when it was never ingested. Undoes a bad ingest. |
| `client.merge_terms(*, min_score=0.6, top_k=8, max_model_calls=None)` | `f2w_merge_terms` | Plan F2W's model-checked merge across ingested papers: see "Merging" below. |
| `client.rebuild_graph()` | `f2w_rebuild_graph` | Plan rebuilding the graph from every ingested paper's terms (no model call). |
| `client.approve(approval_id, *, approved_by="host")` | `f2w_approve` | Start the plan's job; `data["job_id"]`. A plan is decided once: a second `approve`/`reject` is `conflict`, an unknown id `not_found`. |
| `client.reject(approval_id, *, reason="")` | `f2w_reject` | Drop the plan; nothing is written. |
| `client.pending_approvals()` | `f2w_pending_approvals` | `data["approvals"]`: plans waiting for a decision, including those a delegated turn proposed and those made before a restart. |
| `client.ingest_status(job_id)` | `f2w_ingest_status` | The job: see "Job details" below. `partial` while unfinished, paused, interrupted or with failed papers; `error` when the job itself failed. |
| `client.ingest_jobs()` | `f2w_ingest_jobs` | `data["jobs"]`: every job of this `state_dir`, including those from before a restart (a job that was running then is `interrupted`). |
| `client.cancel_ingest(job_id)` | `f2w_cancel_ingest` | Stop after the calls in flight. Finished papers stay, and so do the finished pages of the paper in progress: a resume continues it from its next page. |
| `client.resume_ingest(job_id, *, max_model_calls=None)` | `f2w_resume_ingest` | Continue a `paused`, `interrupted`, `cancelled` or `failed` job under its approval, without a new one. Papers that finished are not redone (verdicts marked `resumed`), nor the finished pages of a paper in progress; failed papers are retried. `max_model_calls` replaces the job's per-run limit. |
| `client.wait_for_ingest(job_id, timeout=None)` | `f2w_ingest_status` | Block until the job's current run ends (scripts, tests). |

**Restarts.** Plans, approvals and jobs are kept in `state_dir/ingest/state.json`, progress per paper in
`state_dir/ingest/journal.sqlite`. After a restart, `pending_approvals()` still lists undecided plans, and
`ingest_jobs()` lists a job that was running as `interrupted`; `resume_ingest(job_id)` continues it.
`client.close()` stops this client's running jobs after their in-flight model calls (waiting up to 30 s); they
become `interrupted` too. Several clients over one `state_dir` share its jobs; one job runs at a time per
`state_dir` (others wait, `queued`), also across processes.

**Budget.** `max_model_calls` (on the planning calls, or on `resume_ingest`) is a hard limit **per run** of the job:
the start and each `resume_ingest` may make that many calls (before 0.1.7 it counted across runs). The call that would
exceed it is not made, and no page is started that the run's remaining calls cannot finish (judged from the calls a
finished page took so far in the run; the first page of a run is always tried). When the limit is reached, or the
host's model fails because its spending cap is spent, no new page is started, the calls in flight end, and the job is
`paused` (`data["pause_reason"]`, for example `max_model_calls reached (300 this run): the next page needs about 2
calls, 1 are left`). Nothing is logged as a failure. The paper in progress keeps its finished pages and is not marked
failed: its verdict is `paused` with `pages_done` / `pages`, and `resume_ingest` continues it from the next page. A
paper bigger than one run's limit therefore finishes over several runs; the plan says how many (`runs_needed`). A spent cap is recognised from `f2w.public.BudgetExhausted`
(raise it from the model), HTTP 402, a 429 whose message is about a quota, budget, credit or daily cap (a plain rate
limit is not), or the host's own test `make_client(ingest_budget_error=...)`.

**The model going down.** When 5 model calls in a row fail in a way that means the model or its server is down
(connection refused or reset, a timeout, HTTP 500-504, or Ollama's "model not found"), the job pauses the same way:
`pause_reason` is `the model looks unavailable: 5 calls in a row failed (last: ...)`, the paper in progress keeps
its finished pages, the papers after it are not started, and `resume_ingest` continues when the model is back. A
call that answers resets the count, so a single server error (the JSON fallback then reads the page) does not
pause. Each failure counted is one that reached F2W, after the host client's own retries.

Any other model failure is counted (`used["model_errors"]`). A page whose agent call and JSON fallback both failed
is left unread, not counted as a page without terms. Its paper ends `failed:extract` (retryable, with
`pages_failed`), or `failed:model` when every call failed, and `resume_ingest` reads only the unread pages again;
this works on a `completed` job too while it has such a paper (`resumable` is then true).

**Job details** (`ingest_status(...).data`): `state` (`queued`, `running`, `paused`, `interrupted`, `completed`,
`cancelled`, `failed`), `papers_total`, `papers_done`, `papers_failed`, `current` (the file in progress), `page`
(while running: `pages_done` of `pages`), `used` (`model_calls`, `model_errors`, `prompt_tokens`,
`completion_tokens` so far), `max_model_calls`, `pause_reason`, `error`, `estimate`, `resumable`, `runs`, and:

- `verdicts`: one per paper, including the paper in progress of a paused or cancelled job: `status` (`ingested`,
  `updated`, `paused`, `cancelled`, `removed`, `failed:model`, `failed:extract`, `failed:changed` ...), `pages_done`
  and `pages` (pages read so far of the pages to read; on a finished paper `pages_done` is `pages_read` and `pages`
  is the paper's page count), `resumed_at_page`, `error` (when a call or the paper failed),
  `retryable`, `terms` and `relations` (after the within-paper fold), `related_to` and `related_to_share`, `fold`
  (what the fold changed), `pages_read`, `pages_with_terms`, `model_calls`, `prompt_tokens`, `completion_tokens` (this
  run), `model_calls_total` (all runs), `model_errors`, `duration_s`, `provenance_id`;
- `graph` (at the end of each run): `entities_before`, `entities_after`, `entities_added`, the same for `links`
  (negative after a removal or a merge), and `relations`, `related_to`, `related_to_share` over the papers the job
  finished.

**The graph.** Each paper's extraction is kept under `state_dir/ingest/papers/<key>/`. The graph
`state_dir/ingest/graph/f2w_ingested.json` (graph id `f2w_ingested`) is built from all of them in one pass and
replaced atomically: a reader sees the old graph or the new one. `graph_paths` files are read alongside it and
never written. `query_knowledge`, `answer_from_knowledge_sync`, `trace_provenance`, `graph_statistics` and
`paper_subgraph` see the new graph without a restart (pass `graph_id="f2w_ingested"` to the analysis methods when
there is more than one graph). It is rewritten when a job ends and, during a long folder job, at most once a minute:
a rewrite takes about 1 s at 1,000 papers and 4-5 s at 3,800 (measured on synthetic 50-term papers; 33 MB and 112 MB
of JSON), and the first read after it reloads the file (about 2.5 s at 3,800 papers).

**One record per DOI.** A paper's key is its DOI, lowercased with any `doi.org`/`doi:` prefix removed (the
normalisation F2W shares with forge), or `sha256:<hex>` for a PDF without one. Every ingestion gets a
`provenance_id` (`f2w-prov:...`): in the job's verdict, on the paper's `publications` entries in the graph, in the
graph's `f2w_ingest.papers` list and in `state_dir/ingest/ledger.json`.

**Folder DOI check** (`doi_check`): `"openalex"` (the default when OpenAlex is configured: each DOI candidate is
resolved and its title must appear in the PDF), `"filename"` (offline: the DOI is printed in the PDF and folds to the
file name) or `"none"` (offline, unchecked: the first DOI the PDF prints; wrong when a cited work's DOI comes first).
When OpenAlex is slow, down or refuses the request, the file's verdict is `skipped:openalex_unreachable` with
`retryable: true`; run the folder again later or choose an offline check.

**Merging.** Extraction keeps each paper separate. When the graph is written, names of different papers fold
without a model call when they are equal after normalising case, hyphens, spaces, plurals and a trailing `(ABBR)`
(`domain size` / `domain sizes`, `RSoXS` / `rsoxs`, `P-RSoXS` / `PRSoXS`). A plain `ABBR` folds into `Long form
(ABBR)` when it has at least three characters and the papers that spell it out agree on the long form (`RSoXS` into
`Resonant soft X-ray scattering (RSoXS)`; `PC` is never folded across papers). A long form that only puts qualifier
words in front of another (`Polarized resonant soft x-ray scattering (RSoXS)`) is not a disagreement: the plain
`ABBR` goes with the unqualified one. A name that holds such an `ABBR` folds with the same name spelled out
(`polarized RSoXS` into `Polarized resonant soft X-ray scattering (P-RSoXS)`). The graph's
`f2w_ingest.cross_paper_folds` counts these. Anything else, such as synonyms and reworded names, needs `merge_terms`. A folder job does not run it on its
own, because it makes its own model calls and needs its own approval; plan it after the folder job. `merge_terms` plans the extractor's model-checked merge across papers: candidates come from
character-trigram similarity (at least `min_score`, same category, up to `top_k` per term; no model and no
download), the more-cited name is the canonical one, and the model confirms each with the extractor's merge prompt
(one call per term with a candidate; the estimate counts all of them, an upper bound). An accepted match becomes an
alias (`state_dir/ingest/aliases.json`): the graph puts the variant's records and relations on the canonical term
and keeps the variant in its `aliases`. A paused merge resumes where it stopped.

**Extraction modes.** `merge_during_extraction=False` (the default) offers the page agent only `register_term` and
asks for every term of the page in one reply; the agent is stopped after 4 calls a page. Terms of one paper merge on
their normalised name, and `merge_terms` does the model-checked merge across the graph as its own job.
`merge_during_extraction=True` is the extractor's full loop: per term it checks for an existing term, asks the model
whether a near-duplicate is the same thing (one extra call per term) and registers it, each step a model turn that
resends the conversation. `max_pages` reads only a paper's first pages.

**Cost per page, measured.** Both modes on `lbl/qwen-3.8-flash-next-medium` (CBORG), 4 pages in parallel.

| Paper | Mode | Calls | Tokens | Time | Terms | Relations | `related_to` |
|---|---|---|---|---|---|---|---|
| 10.1038/ncomms3122 (7 pages) | merge (0.1.5) | 96 | 767,000 | | 117 | 408 | 37% |
| | lexical (0.1.7) | 15 (est. 14) | 150,480 (est. 120,822) | 55 s | 92 | 288 | 41% |
| 10.1088/0034-4885/76/5/056502 (110 pages) | merge (0.1.5) | paused at 300, nothing kept | | | | | |
| | lexical (0.1.7) | 241 (est. 220) | 2,243,309 (est. 1,735,813) | 642 s | 1,157 | 3,446 | 34% |
| 10.1002/adma.202203379 (31 pages) | merge (0.1.5) | paused at 300, restarted at page 1 | | | | | |
| | lexical (0.1.7) | 60 (est. 62) | 481,319 (est. 474,928) | 267 s | 168 | 728 | 22% |

In lexical mode a page takes about 2.0-2.2 calls, 15,000-21,000 tokens and 6-9 s with 4 pages in parallel. The first
call's reply, which registers every term, is about 3,400-3,800 completion tokens; the second call resends the page
prompt with about 3,000 tokens more. With a limit of 20 calls a run, the 31-page paper finished in the 4 runs
`runs_needed` predicted (pages 10, 19, 30, then done; 62 calls; no page read twice). In merge mode, one extra model
call per term makes a page about 14 calls and 110,000 tokens.

The estimates in brackets use the current figures, calibrated on these runs: calls within 10%, tokens 77-99% of
actual.

**The estimate** (`data["estimate"]`): `papers`, `pages`, `pages_with_text`, `pages_with_code`,
`merge_during_extraction`, `max_pages`, `model_calls`, `model_calls_range`, `prompt_tokens`, `completion_tokens`,
`tokens`, `max_model_calls`, `exceeds_limit` (the expected calls exceed one run's limit), `runs_needed` (runs at that
limit: the start plus `resume_ingest` calls), `method`, and `per_paper` for several papers. The planning call warns
when `exceeds_limit` is true, before anything is approved.

| Mode | Calls a page with text | Range | Tokens |
|---|---|---|---|
| lexical (default) | 2 | 1 to 5 (4 agent calls and a JSON fallback) | the page prompt twice, a first reply of about 3,600 tokens, and about 3,200 tokens carried into the second call |
| merge | 15 (calibrated on forge's run) | 8 to 25 | 15 calls each carrying about 1.5 times the page prompt |

A page with a named code block adds one code-snippet call in both modes. The page prompt is the schema (about 12,000
characters), 3,000 characters of instructions and the page text; tokens are characters / 4. It is an estimate:
`ingest_status` reports what was used, with tokens from the model's `usage_metadata` when it reports them.

**Measured per model.** After each finished paper, F2W adds its pages, calls and tokens to
`state_dir/ingest/calibration.json`, per model (its `model_name`) and mode. Once a model has finished 10 pages in
a mode, plans for it use what it measured instead of the figures above (`method` then starts `measured on this
model`), and the per-run page budget starts from its measured calls per page. On forge's 20-paper run, Ollama
`gemma4:12b-mlx` took about 4 calls a page (740 calls on 189 pages) where the built-in figure is 2: the first plan
on a new model can be about half the real count; later plans are not. The range (`model_calls_range`, up to 5 calls
a page) did cover it.

**The within-paper fold.** When a paper's pages are all read, its terms are folded without a model call
(`f2w.term_extractor.paper_fold`): names equal after normalising case, hyphens, plurals and a trailing `(ABBR)`
become one term, as do a term and its verified abbreviation or listed alias, and names that differ only in a last word
ending with the other's (`Las Conchas fire` / `Las Conchas wildfire`). A parenthesised abbreviation is kept only
when the paper's first definition of it follows the same long form (otherwise it is removed and the term flagged
`abbreviation_mismatch`). A folded term takes the most specific category of its names (one table,
`paper_fold.CATEGORY_RANK`); a relation to a name the paper never registered creates that term with the relation
slot's range class, or the relation is dropped when the range is not a schema class, so no node is `Unknown`. A term
left at the schema root `Thing` (registered as `Thing`, or under a category outside the schema) takes the range class
of the relation slots that point at it, else the one schema class whose name holds its category's words (`Polymer` ->
`ConjugatedPolymer`); otherwise it stays `Thing`, flagged `uncategorised`. The verdict's `terms`, `relations` and
`related_to_share` are counted after the fold; `fold` lists what was merged, with `categorised` and `uncategorised`
counts.

**Extraction** is F2W's term extractor with the host's model: the page agent needs `bind_tools`, and
`pages_in_parallel` pages (default 4) are read at a time, so the model is called from up to that many threads at once. No CBORG or Ollama client is built, no
provider setting is read, and no environment variable is read or set (the merge index uses numpy, never FAISS, so
`OMP_NUM_THREADS` is left alone); merge candidates are ranked by a character-trigram hashing encoder (no model
download); formulas are checked without the Materials Project; no code is fetched from GitHub; nothing talks to a
Splash server. Two jobs never extract the same paper at once.

**Delegation.** With `ingest=True`, `delegate` is offered `ingest_propose_paper`, `ingest_propose_folder`,
`ingest_propose_removal` and `ingest_job_status` (skill `ingest_papers`). The propose tools only plan: a delegated
turn that proposes a change ends `awaiting_review` with the plan's id in `data["open_approvals"]`, and it runs only
after the host calls `approve` with it.

`delegate` is offered every registered tool: with `state_dir` the figure tools (skill `read_paper_figures`), with
`graph_source="json"` the graph-analysis tools (skill `analyze_knowledge_graph`), with `corpus_dir` the corpus audit.

### No PDF

When `read_paper`, `read_section`, a figure method or `ingest_paper` cannot store a PDF, `data` says why and where the
person can open the paper (`ingest_paper` adds `open_access`, `oa_status` and `next_step`):

| `data` key | Value |
|---|---|
| `reason` | `not_open_access` (every source answered and none lists an open copy, or the candidate URLs failed and every registry that states a work's open-access status, OpenAlex and Unpaywall, says it is closed; status `error`, `error_code` `not_found`), `lookups_incomplete` (a source was skipped, throttled or refused, so the paper may still be open; `unavailable`), `download_failed` (open copies are listed but none could be fetched; `unavailable`, `retryable`), `not_stored` (no acquisition configured). |
| `lookups` | Each source asked and its outcome (`ok`, `skipped:no_contact_email`, `http_429`, `unavailable:ReadTimeout`, ...). |
| `download_attempts` | How many candidate PDF URLs were tried. |
| `open_url` | `https://doi.org/<doi>`, behind `library_proxy_prefix` when one is set: a link for the person's browser (F2W never requests it). After the person downloads the PDF, `store_paper_pdf` makes it readable. |

### Result size

The host's own calls return whole results by default. `max_result_chars` caps them: a larger result comes back
`partial` with `data = {"truncated": true, "original_chars": n, "preview": ...}`. Delegated turns keep their own
8,000-character bound per tool result, which protects the model's context; the final `answer` is never cut.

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
  a question, use `answer_from_knowledge_sync` (evidence ids in `result.evidence_ids`) or `query_knowledge`. This is
  deliberate and will stay so (a question-shaped `evidence_bundle` would duplicate `answer_from_knowledge`).
* `graph_source="tiled"` raises `ValueError` until phase 3 (tasks L2/L3). Writing ingested papers to Tiled (B13)
  waits for the same decision; ingest writes only the JSON graph under `state_dir`.
* The five host statuses are a mapping (`contract_status`) over F2W's eight; `envelope` carries both.

## 8. Versioning

Removing or renaming anything in `f2w.public.__all__`, or changing a signature incompatibly, bumps the minor version
(0.2.0). Additions bump the patch version (0.1.5 added the methods from `store_paper_pdf` to
`summarize_paper_terms`, the ingest family of section 4.1 and the `max_result_chars`, `library_proxy_prefix`,
`corpus_dir`, `ingest`, `ingest_folders` and `ingest_budget_error` arguments, and `BudgetExhausted`; 0.1.6 changed
nothing here: it is the library release of `docs/library-at-scale.md`; 0.1.7 added `pages_in_parallel`,
`merge_during_extraction` and `max_pages`, and changed two ingest behaviours forge asked for: `max_model_calls` is
per run, and the default extraction is lexical; 0.1.8 added no call or argument: an ingest job pauses when the model
is down, pages whose calls failed are read again on resume, plans use a model's measured cost, names fold across
papers, and a finished job with a retryable failed paper resumes). The package version equals the release tag
(`v0.1.8`), and CI
(`package-smoke.yml`) checks this on every tag.
