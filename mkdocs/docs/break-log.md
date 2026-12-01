# Break log (owner away, from 2026-11-26)

Running log of the unattended work on `forge_merge`: date, what was done, the commit, the CI run, decisions taken for the
owner, anything unfinished. The backlog and the rules are the owner's message of 2026-11-25 (pilot re-pinned to 987762a2,
run 45713088709). Model calls used so far: **13 of the 400 allowed** (the generalisation check, cap stated 24).

## 2026-11-26

- **Tier 1 A, item 4: Repair relations** for a bundle on a user schema (`library_relations`, route V100, Extract page button).
  No model. Swaps relations valid only reversed, turns value-slot relations into properties, counts per pattern, keeps one
  previous generation (`previous/terms.json`, `previous/kg.json`), rebuilds the KG, idempotent. Commit a221bb64 (re-pin follows). CI: see the next entry.
  - Decision taken: the job refuses a bundle on a shipped schema (`not_user_schema`) rather than running as a no-op, because
    shipped-schema relations were judged with the old rules on purpose (pinned prompt and behaviour).
  - Decision taken: the previous generation lives inside the bundle directory under `previous/`; nothing outside the bundle
    is written and the bundle listing ignores it.
  - Decision taken: a relation whose object is not a term of the bundle is left as it was and counted `unknown_object`
    (it cannot be judged without the object's class).
- **Tier 1 A, items 1 and 2 (in progress at this entry): aliases and the KG retry; paper-search order.** The hard-coded
  `pleco -> Loricariidae` map is removed. Terms gain `aliases` (from the model's register_term call and from the text by shape:
  `term (X)`, `X (term)`, `also known as`), at extraction and in Find supporting text; the KG node carries them and retrieval
  resolves them like names. A question the KG cannot answer is retried once with up to five alternative terms the model
  proposes (one model call per such turn, shown the KG's own words). The candidate search asks the registries the selected
  KG's own papers came from first, else OpenAlex first (arXiv is no longer first by default).
  - Decision taken: the retry runs for every graph source (JSON and live), once per turn, only after an insufficient first
    verdict; a failed or non-JSON helper answer is ignored and the turn goes on as before.
  - Decision taken: other domain word lists found and **left in place, listed for the owner**: `GENERAL_CATEGORY_ALIASES`
    and `GENERAL_RELATION_ALIASES` in `app/modules/term_extractor/schema.py` (materials-science class and relation aliases
    used to map a model's category onto the shipped MatKG schema; inert for a user schema without those classes, and part of
    the frozen shipped-schema behaviour); the RSoXS/ops wording in the chat judge prompts (`prompts.py`, `retrieval_agent.py`:
    NRSS, CyRSoXS, Nika, P-RSoXS, 11.0.1.2, YBCO) which belongs to the shipped RSoXS corpus and its frozen prompt hashes;
    `_prefer_pdf_urls` host ranking in `download_agent.py` (repositories, not a domain). Removing any of these changes pinned
    behaviour and is the owner's call.
- **Tier 1 A, item 5 (in progress at this entry): passage coverage.** Built in the approved order: short factual clauses,
  OCR-tolerant matching of quoted sentences (the page's own text is stored), the `table_row` evidence kind (row plus column
  header, page header stripped, shown as **table row** on the card), and pages with no text layer per paper in the recovery
  result and the extraction log.
  - Decision taken: a table row counts as `located` in the coverage counts (no new counter, so the frozen counter shapes do
    not move); the snippet itself carries `kind: table_row`.
  - Decision taken: no OCR pass for scanned pages (it would need the Docling OCR models in the image and that was not checked);
    the count is reported instead.
  - Decision taken: relation evidence over table rows is not built; the relation rules are unchanged.
- **Tier 1 B (in progress at this entry): passages plan leftovers.** The deterministic suite test with the 90/50/80 thresholds
  (`tests/extraction/test_passage_suite_thresholds.py`); the recovery job's searched-and-empty record (`recovery_state.json`
  per bundle, keyed by the paper's sha256 and the rules' revision, `searches_skipped` reported; `RECOVERY_REVISION` bumped to 2
  so pairs the old rules found empty are searched again under the new ones); the design page statuses. The per-paper note for
  continued KGs needs no code: the fork copies the parent's `passages` block, so the note appears only for a paper with no
  coverage entry (covered by the existing route test). The live 200 KB Tiled write and the `read_state` timing ran locally (throwaway
  Tiled 0.2.18): the 200 KB write 19 ms; `read_state` over 101 nodes (one of 200 KB, 100 of 3 KB) 29 ms; after 100 more
  nodes of 20 KB each 62 ms; the double read 128 ms. Recorded on the design page.
  - Decision taken (REVERSED by the owner on 2026-11-30, see the entry below): "80" in the owner's 90/50/80 was read as the
    share of stored passages that are the model's quoted sentence verified in the paper.
- **Tier 1 C (in progress at this entry):** the Harvester's "Schema (label only)" is now "Schema to record with the run" with
  help text that says what it does next to "Create or edit a schema".
- **Tier 2 D (in progress at this entry): the UI contract sweep.** `tests/api_v1/test_ui_contracts.py` drives the real `:local`
  app (generated PDFs, a user schema, two bundles, a harvest run under its real job id, finished passages and repair jobs, a
  staged publication) through every `/v1` request the UI makes and records the real answers in
  `ui/src/app/components/__fixtures__/ui_contracts.json` (written with `F2W_WRITE_FIXTURES=1`, compared by shape otherwise);
  `ui/src/app/components/uiContracts.test.ts` feeds each pinned answer to the UI's own parser and fails on a default fallback.
  The non-`/v1` routes (`/chat`, `/graph`, `/settings`, `/sessions`) stay pinned byte for byte by `tests/contracts/legacy_ui`.
  Mismatches found by the sweep: none left between the UI's parsers and the real answers after this week's fixes. Two
  findings of the inventory, not bugs: the UI never requests `GET /v1/publications` or `GET /v1/operations` (only the
  `/v1/operations/*` sub-routes), so those two are not pinned; `POST .../candidates/{id}/undo` on a candidate nobody filed by
  hand is a 409 (the UI only offers Undo after a filing). The Ollama listing and the operations routes keep their own fakes.
- **Tier 2 G: generalisation check** done (13 model calls, cap 24, `lbl/cborg-chat`): battery electrolytes, zebrafish
  development, synchrotron beamline instrumentation; table on the schema-generation design page. No swaps were needed in any
  domain, attributes 9 / 12 / 42, located passage coverage 50 / 71 / 66%.
- **Tier 2 F: security review** written (`security-review-2026-11.md`) with three fixes in code: aliases bounded (80 chars, 20
  per term), attribute values capped (500 chars), table-row passages capped (600 chars), and the cancel set of the schema
  generator bounded (1,000 ids). One open point for the owner (`note_error` text may name a provider base URL).
- **Tier 2 E: real-backend browser smoke suite** (`tests/e2e/live_backend/library/`, CI job `playwright-library-live` on
  `[ci full]`). A launcher serves the real `:local` API over two generated PDFs with a real worker, no key, no Tiled and no
  network: the real `Orchestrator` runs behind a page-aware scripted model, the schema generator's client returns a canned
  valid schema, the provider listing names one free model, the Harvester's searchers and downloader are canned (one
  open-access PDF, one paywalled paper, one broken link); the legacy chat agents stay the T18A fakes. One serial spec walks
  the owner's order in the production UI build: schema panel (generate, save, preview), extraction on the shipped schema with
  the coverage block, Export and Download, the exported file as a graph source and a node card showing its passage, Find
  supporting text, extraction on the user schema and Repair relations (plus the typed refusal on a shipped-schema KG), a
  harvest with the Needs-a-PDF queue and a dropped PDF, and a question asked while a download offer is pending. All six
  steps green locally from a clean export (about one minute of tests after the build; nine screenshots). Kept outside
  `ui/` (no re-pin). Found while building it: the T18A harness's fake `rebuild_kg` also served the library extraction (the
  launcher restores the real builder); the node card titles a paper "Untitled paper (file.pdf)" when the library row has no
  title (the probe never ran), which is correct behaviour but worth a look on the pilot.
  - Decision taken: no disposable Tiled in this suite (Publish to Tiled stays with the T18C/T20B suites), so the job needs
    only the dev environment, Node and Chrome.
  - Decision taken: `F2W_DISCLOSE_SNIPPETS=1` in the launcher, as the pilot opts in, so the node-card passage is checked.
  - Seen in the browser, for the owner: after a question asked while a download offer was pending (answered, offer dropped,
    as `tests/test_chat_pending_offer.py` pins), a later "Do not download any paper" is a fresh turn and, on the legacy
    fakes, starts a new candidate search instead of being a refusal with nothing to refuse. Not changed; the decline right
    after an offer still ends it (phase `stopped_by_user`, then the original question is re-asked with the topic marked
    declined, so on these fakes the turn ends `stop_insufficient` with nothing pending), which is what the suite asserts.
    The manual T18C suite (`tests/e2e/live_backend/full/pending.full.ts`, not in CI) still expects the pre-round-2 terminal
    status `stopped_by_user` for that decline; left for the owner to re-record with that suite's own run.
- **CI on 900751fb (docs and script only; run 45730388623):** every job green except unit-test shard 2 of 3, which ended
  with exit code 1 and no failing-test annotation. Shard 2 of the same commit is green locally from a clean export with
  CI's environment shape (HOME and TMPDIR outside the checkout: 2,861 passed, 0 problems against the known-failure set);
  a first local attempt with the temp directory inside the checkout gave five environment failures (the evals label-dir
  guard and the bl1101 golden), none of which exist in CI's layout. Not reproducible, so not fixed; the next `[ci full]`
  push re-runs the shard and the report will say whether it was a one-off.
- **CI on 6570c9cc (`[ci full]`, run 45737700087):** every job green, unit shard 2 included (so the red on 900751fb was a
  one-off), except the new `playwright-library-live` job, which failed before its setup ran: the Playwright config lives
  outside `ui/` and imports `@playwright/test`, which resolves only with `NODE_PATH=ui/node_modules` (the local recipe sets
  it; the job did not). Reproduced locally in one line (`Cannot find module '@playwright/test'`) and fixed in the job's
  environment; the next `[ci full]` push carries it.
- **CI on bee874a6 (`[ci full]`, run 45872367330): every job green**, the new `playwright-library-live` job included
  (14 success, the nightly slow suite skipped as designed). This is the re-pin candidate: a single commit whose own full
  run executed every job.
- **CI on 452275f1 (docs only, `[ci full]`, run 45883214150):** the Python and frontend jobs were path-skipped (docs-only
  change, as designed); Tiled suites, both Playwright suites and MkDocs green; the Docling/coverage job failed in its
  weights-download step (exit code 22, an HTTP error from the weights host; the same step passed an hour earlier on
  bee874a6). Nothing in the tree changed for it. The re-pin candidate stays `bee874a6`; this note is pushed without
  `[ci full]` so the docs do not keep re-running the full set.
- **Decision 3 follow-up, the relevance bar on small KGs (report, nothing changed):** a candidate is kept when its title and
  abstract share at least four non-generic words (`MIN_SHARED_KG_WORDS`) with the KG's vocabulary (node names, aliases and
  definitions, generic words removed); a KG whose vocabulary has fewer than 30 words (`MIN_VOCABULARY_WORDS`) keeps every
  candidate, as before the change. In practice: the plecos KG (2,579 entities) and the shipped RSoXS KG are far above the
  floor and the bar filters as intended; the 13-node KG of the new browser suite and the 3-node contract graph fall under
  the floor, so every candidate is offered there (the suite's offers come from the legacy fakes, so this was observed, not
  asserted). The gap is a KG of 30 to a few hundred words, where four shared words is strict: a candidate about the right
  subject in other words is dropped. Proposal for the owner, not built: scale the bar with the vocabulary (two shared words
  under 200 vocabulary words, three under 1,000, four above), or use the candidate's title and abstract against the KG's
  top terms by paper count rather than the whole vocabulary; either is a one-line change with the existing tests
  (`tests/test_chat_pending_offer.py::test_is_about_download_and_the_relevance_bar`) to extend.
- **Tier 3 (design only):** `design-tier3-2026-11.md` holds H (numeric and aggregate questions), I (second pass for relations
  without evidence), J (bioRxiv through OpenAlex: source ids looked up), M (the rest of section 7 of the standalone plan),
  each with its questions; K (extraction speed: profiled, 0.39 s of non-model work for six pages; the model loop at about
  7 requests per page is the whole cost; five levers listed) and L (RSoXS rebuild from the tracked terms file: 29,561 nodes
  against the shipped 7,022, the shipped graph came from an earlier, smaller terms file; recommendation: do not swap, a
  trimmed rebuild would be a new release through the release contract). Neither used a model call; the shipped KG is
  unchanged.
- **Tier 4 N:** the hard-coded placeholder `TILED_API_KEY` in `scripts/start_agent_backend.sh` is gone (a random key per
  start when unset, never printed; docs updated). Five clean worktrees whose commits are on `fair2wise/forge_merge` were
  removed (`f2w-wt-mpdf`, `f2w-wt-passages`, `f2w-wt-schema`, `f2w-wt-schema-ui`, `f2w-wt-snip-old`); kept: `f2w-wt-design`
  (`linkml_design`, a design page commit not on forge_merge), `f2w-wt-snip-new` (`snippets_wip` lineage, kept unpushed by
  the owner's instruction) and an agent's locked worktree. `GET /v1/jobs/{id}/stream` (V05) is **not** retired: the UI does
  not call it, but it is part of the frozen `/v1` contract pinned by the route tables, the packaging consumer contract and
  the live security tests; retiring it is the owner's call. There is no Harvester stream route to retire (the Harvester
  polls the job logs).

## 2026-11-30 (owner back; three fixes only, everything else held on `forge_merge`)

- **"80" in 90/50/80 corrected.** The owner's rule: warn when fewer than 90% of the run's terms have a passage, or fewer than
  50% of its relations have evidence, or ANY PAPER has fewer than 80% of its own terms with a passage (a per-paper floor).
  Built as `coverage_warnings` in `orchestrator.py` (run totals judged once at the end of the run, the floor logged as each
  paper ends), mirrored on the Extract page as three lines (`passages-warning` for the run's terms, `relations-warning` for
  the run's relations, `papers-warning` for papers under the floor), pinned by a unit test at the limits and by the suite
  test, which no longer asserts a quoted share. Before this change the app warned **per paper** at 90% (terms) and at 50%
  (relations); there was no 80% anywhere in the app.
  - What the quoted share measured: `quoted / (quoted + located)` over the run's counts, i.e. how often the model's own
    sentence was found verbatim in the paper (kind `quoted`) rather than the locator's fallback sentence (kind `located`). It
    measures the extraction model's citation fidelity. Only the suite test read it (`QUOTED_SHARE_MIN`); no application code,
    UI line, log line, API field, fixture or doc rule depended on it. The `Quoted` and `Located` counters themselves are
    unchanged and still shown on the run view as information.
- **`note_error` scrub** (security review's open point): the trace's error entries and the failed-llm-call entries now go
  through `scrub_urls` (scheme URLs, `host='...'` arguments and `url: /path` removed; type and the rest of the message kept);
  `tests/test_trace.py` pins four provider-error shapes and the unchanged plain message. Commit `5537e4af`.
- **Coverage rules commit** `4752dfa2`, UI re-pinned to `8f24797a` in `d538478b` (`[ci full]`); gate 37 (`--ui --docs`) green
  before the push. CI of `d538478b`: see the report page.
- **T18C manual suite, re-run:** the decline expectation is now `stop_insufficient` with nothing pending and passes. The whole
  suite is 6 of 14 (8 failures, all of which fail identically at the pilot pin `987762a2`, so none comes from the break);
  causes and what fixing them needs are in `docs/migration/ui_reports/T18C_full_parity.md` section 9. Not fixed: held.
- **Domain-neutral judge prompts:** proposal written (`design-neutral-judge-prompts.md`), nothing changed.
- **Evals:** nothing needs approving. The H3 approval of all 108 cases was recorded by the owner on 2026-11-06 and is intact;
  the two regenerations of the break changed only `oracle_source_sha256` in `cases/deployment.json` and `cases/settings.json`
  (the hash of the oracle's source after V100 and V101 added route policies), not a rule or a case revision. The approval
  command was never run by an agent.
- **Correction to the handover:** the pilot does not set `F2W_KG_RELEASE_DIR`; it uses the default
  `<F2W_WORKDIR>/kg_releases`. Only the browser-suite launcher sets it (to the workspace `storage/kg`).
- **T18C: the three "download offer instead of an answer" tests, diagnosed (nothing changed).** The suite was written when the
  UI's default KG source was Splash; since 2026-11-23 it is JSON, which activates the JSON-graph guard on every sufficient
  verdict: the answer is kept only if a significant question word occurs in the ids or names of the selected nodes, else the
  candidate search and the offer run. Two of the tests (`[quote]`, `[tiled]`) fail because the scripted verdict's nodes never
  share a word with the question; the third (sessions) because the suite's fake model rewrites the follow-up "Tell me more
  about Term A" into "Synthetic deterministic model text." before the guard sees it. **The real gap** (reproduced with the real
  functions, probes in the scratchpad of the session): the guard reads ids and names only, retrieval's `_off_domain` reads
  names, descriptions, categories and paper titles, and neither reads aliases, so a genuine sufficient answer whose question
  words are only in descriptions turns into a paper offer, and an alias-only question ("What do plecos eat?" for a node
  `Loricariidae` with alias `pleco`) is answered as "the KG has no information". The aliases built during the break feed
  retrieval scoring but not these two checks. Not covered by the real-backend browser suite (Splash mode, overlapping
  scripted words). Proposed, not built (held for the owner's browser findings): one shared token source (name, id, category,
  description, paper title, aliases) for `_off_domain` and the guard, regression tests on the exact cases above, and a chat
  step in the library suite with the real retrieval agent and a scripted judge.
- **The JSON-graph guard and the off-domain gate on one token source (owner's priority fix, 2026-11-30).**
  `app/modules/f2w_agent/topic_match.py`: a node's words are those of its id, name, category, description, paper titles and
  aliases; retrieval runs `match_topic` once, derives `off_domain` from it and puts `topic_words` (matched, missing) on its verdict.
  Chosen for the guard: trust the judge's verdict and retrieval's evidence (the verdict reached the judge only if the nodes were
  not off-domain) instead of matching the question's words against node names. It still catches: no evidence or nothing selected,
  an off-domain verdict, an explicit "find papers" request, a sufficient answer that itself says an asked concept is missing (now
  checked against `topic_words.missing`), and, for a non-genuine verdict, comparative/optimisation questions, real content gaps and
  questions that are neither conceptual nor about layout. A visible consequence: a conceptual, on-topic question the judge cannot
  fully answer now gets the disclosed leeway answer whatever the node names are (before: only when a word was in a name), and a
  numeric ask the judge cannot answer still goes to the paper offer. Tests: `tests/demo_qa/test_qa_json_guard.py` (15, real retrieval,
  scripted judge and chat client: the five turns of the 2026-11-25 session, the two cases of the diagnosis, what the guard still
  catches, the shared source) failed 14 of 19 before the change; the library browser suite has a seventh step on the real retrieval
  agent in JSON mode (questions that share no word with a node name, a misspelled follow-up). T18C: 8 of 14 (was 6).
- **A declined offer is scoped to its own topic (pilot finding 2, 2026-11-30).** "tell me about plecos" (offer) then "tell me about
  catfish" answered "you've already indicated you don't want to download a paper on this topic". Cause: the decline memory compared
  the 4-letter words of the two questions, so "tell" and "about" made them two-thirds alike. Now `_same_topic` compares topic
  words only (`topic_match.question_topic_words`: no stopwords, a question with no topic word matches nothing), and a new question
  ends every decline that is not about its topic (`_forget_unrelated_declines`), so the plecos decline is gone after the catfish
  question. Kept: a rephrase of the declined topic right after the decline is still not offered again. Tests:
  `tests/demo_qa/test_qa_decline_scope.py` replays both turns through the chat route in JSON mode (failed 2 of 4 before the change).
- **Operator commands from a bare `kubectl exec` (pilot finding 7, 2026-11-30).** `f2w-library-backfill` failed without
  `F2W_LIBRARY_DIR` and logged request URLs. Now `app/modules/commands/profile_env.py` (the doctor's `profile_environ`, moved there,
  plus `apply_profile_environment`) completes the process environment from `/etc/fair2wise/profile.json` (a set, non-blank variable
  wins), the backfill calls it first, and `app/modules/url_scrub.py` (`scrub_urls`, moved out of `trace.py`; `install_url_scrub`)
  silences the HTTP clients' request lines and scrubs URLs from every other record the process logs. Tests
  (`tests/library/test_backfill_bare_exec.py`, 17): in process and in a bare `env -i` subprocess with only the profile present, the
  set-variable-wins rule, an `--apply` run whose fetcher logs request lines and URLs (nothing with `://` or a host reaches the logs,
  stdout or stderr), and a pinned table of the twelve documented scripts. The audit of the twelve is in `scripts.md`: only the
  backfill and the doctor resolve directories (the others take them as arguments or need only a key from the pod's own environment).
- **Find supporting text was quadratic on a paper of more than 512 pages (found while answering "where did the time go", 2026-11-30).**
  Every term and every relation of a paper walks all its pages in order, and the per-page index cache (`page_index`, `lru_cache`)
  held 512 pages: with more pages than that every access missed (the classic cyclic-access failure of an LRU). Timed on generated
  pages (this machine, one core; a term search and a relation search each walk every page): 40 pages 2.3 ms per term and 1.6 ms per
  relation; 300 pages 19 ms and 11 ms; **600 pages 4,550 ms and 4,540 ms** (900 terms and 9,000 relations: about 11 hours). The cache is
  now 4,096 pages and every per-page cache is dropped at the end of a paper (`clear_page_caches`, in the job and in the extraction),
  so memory stays bounded by one paper: 600 pages 38 ms per term and 22 ms per relation (about 4 minutes for the same work).
  Whether the owner's papers were over 512 pages is not known to me (the 1904 monograph may be); for papers under it the cost is
  the linear one above (about 0.04 ms per page per relation, so a 9,000-relation KG over 9 papers is minutes, matching "several
  minutes at one core"). Test: `tests/library/test_page_cache_long_papers.py` counts cache misses on a 700-page book (fails with the
  old size).
- **A flaky gate failure, root-caused (2026-11-30).** Gate 45 failed shard 3 on `test_register_term_without_context_has_no_snippet`
  (`rec.pages == [7]`) although the test passes alone and the shard passes alone. `ToolState` keeps the page being extracted in a
  context variable tagged with its owner, and the owner was `id(state)`; Python reuses an `id` once an object is freed, so a later
  state could inherit the page 7 a dead one left set (which tests ran before it, and which address it got, changed with the
  scheduling, so it appeared when new tests reshuffled a worker). The owner is now a unique counter token; `tests/extraction/
  test_tool_state_page_owner.py` frees thousands of states and checks the tokens are never reused and a fresh state sees no page.
