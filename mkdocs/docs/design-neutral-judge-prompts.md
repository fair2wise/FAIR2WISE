# Domain-neutral judge prompts: proposal (nothing changed)

Owner's request, 2026-11-30: the RSoXS and ops wording in the chat's judge prompts is a generalisation problem, not just a
frozen hash. This page says what would change, which baselines would be re-recorded, and how to check that answers do not
get worse on the RSoXS corpus. **No prompt, routing rule or baseline has been touched.** Nothing here is built until the
owner answers the three questions at the end.

## 1. What is domain-specific today

Read from `app/modules/f2w_agent/prompts.py`, `retrieval_agent.py` and `api.py` at `bee874a6`:

| Where | Wording | Pinned by |
|---|---|---|
| `JUDGE_SYSTEM` (QA-01) | "a materials-science knowledge graph"; "technique KGs such as RSoXS v1 are vocabulary/relation seeds (ontology aliases plus json2kg-ready RSoXSMeasurement nodes)"; class A "on-topic" is defined as "technique names, RSoXSMeasurement, P-RSoXS, VT-RSoXS, NRSS, CyRSoXS, Nika"; examples `[KG: rsoxs_v1: Active Layer]`, `[KG: bl1101: RSoXS]`; "do NOT use class A science elaboration (NRSS, CyRSoXS, cuprate papers, YBCO)"; rule 4 "on-topic RSoXSMeasurement / technique / publication nodes" | `text_sha256` in `docs/migration/f2w_llm_qa_baseline.json`, checked by `tests/read_path/test_read_path_parity.py`; `tests/test_retrieval_agent.py` asserts "RSoXSMeasurement" is in it |
| `JUDGE_SYSTEM`, class C | "hardware layout / beam path / what comes after X at ALS 11.0.1.2": answer "from the 11.0.1.2 ops KG (graph_id bl1101)" with edge names `beam_path_next, upstream_of, feeds, connected_to`, "the Gabe blueprint", `AXIS-SXR-40`, `BeamlineStage` | same hash |
| `LEEWAY_SYSTEM` (QA-02) | "elaborate using ... related techniques such as NRSS, CyRSoXS, Nika, and P-RSoXS"; "answer only from 11.0.1.2 ops nodes ... never cuprate papers" | `text_sha256` (QA-02) |
| `LAYOUT_LEEWAY_SYSTEM` (QA-03) | "You answer ALS Beamline 11.0.1.2 hardware-layout questions ... source → EPU/optics → M103 → exit slits ..." | `text_sha256` (QA-03) |
| `judge_user_prompt` kind strings (`retrieval_agent.py`, near L253) | "ordered path from 11.0.1.2 ops KG ...; never CyRSoXS/YBCO" | not hashed (QA-07 covers its shape) |
| `_OPS_LAYOUT_RE`, `_OPS_INTENT_RE`, `_LITERATURE_INTENT_RE` (`retrieval_agent.py`, QA-04/05/17) | "what comes (after\|before)", "beam path", "upstream of", "ophyd", "PV", "beamline", "RSoXS", "polymer", "synchrotron" | tests only (no hash in the baseline file) |
| RSoXS popularity supplement (`retrieval_agent.py`, "science/RSoXS KG") | min paper count and score scale for RSoXS science graphs | tests |
| API-level JSON-graph leeway (QA-51), the general-knowledge reply ("materials science and ALS beamline users"), the legacy CLI prompt (QA-27), the fallback (QA-52), the no-retrieval reply (QA-54) | same ops/NRSS/CyRSoXS wording in `api.py` (about L5690-5770) | `text_sha256` by function source (`unparse`) |

Why it matters beyond the hash. On any other KG (the plecos catfish KG, the three generalisation-check domains) the judge is
told what "on-topic" means in RSoXS terms, the second pass is told to elaborate with NRSS/CyRSoXS/Nika, and a question like
"what comes before *Hypostomus* in the key?" matches `_OPS_LAYOUT_RE` ("what comes before") and is routed to the layout
prompt that says "You answer ALS Beamline 11.0.1.2 hardware-layout questions". That last point is read from the code, not
measured; the check below measures it first.

## 2. Proposal

1. **A neutral core plus a corpus note.** Each of the prompts above is split into (a) a core with no domain nouns and (b) a
   *corpus note* inserted at one marked place, chosen from the graphs selected for the turn.
   - Core: "a knowledge graph" for "a materials-science knowledge graph"; the graph-character paragraph says what a
     vocabulary/relation graph is and that empty numeric slots do not mean you cannot teach, with no example product names; the
     class-A on-topic list reads "entity or technique names, measurement nodes, related variants, tools, publication nodes";
     citation examples become `[KG: <graph_id>: <Node Name>]`, which the "copy tokens that appear literally in the Retrieved
     Context" rule already enforces; class C reads "ordering or structure questions (a path, a pipeline, what comes after X)
     for a graph that has directed ordering edges", with the edge names taken from the graph's own relation list.
   - Corpus note for the shipped RSoXS science KG and the bl1101 ops KG: today's sentences, verbatim (NRSS, CyRSoXS, Nika,
     the Gabe blueprint, `AXIS-SXR-40`, the 11.0.1.2 order), registered with those two graphs by `graph_id`.
   - Corpus note for a user KG: generated, never written by the model: "This graph covers: `<topic>`. Its schema: `<schema
     description>`." from the bundle manifest (`topic`, schema `description`), passed through the same sanitiser as schema
     descriptions in prompts and capped (400 characters). It is data in the prompt, like schema text in extraction.
2. **Routing follows graph roles, not words.** The ops-layout routes apply only when a selected graph is tagged `role: ops`
   (the code already special-cases the `bl1101` graph id, which becomes the tag; a sidecar tag for any other graph); otherwise the same words are an ordinary conceptual
   question. The regex literals stay, so for the shipped pair the routing is identical by construction.
3. **The general-knowledge reply** says "users of this knowledge graph (topic: ...)" instead of "materials science and ALS
   beamline users".

### Two ways to land it (staged is the recommendation)

- **Step 1, no re-recording.** Add `judge_system_for(graphs)` and the sibling selectors. For the shipped pair they return today's
  constants *unchanged* (byte for byte); for every other KG they return the neutral variants. New baseline items pin the
  neutral variants' hashes. RSoXS behaviour cannot change; other domains get the fix immediately; QA-01..03 and QA-51/52/54 are
  not re-recorded.
- **Step 2, only if the owner wants the wording gone from the code.** After the A/B below shows the neutral core plus the
  RSoXS corpus note is not worse, retire the shipped constants: the shipped pair then also gets core + note.

## 3. Baselines that would be re-recorded (each listed in the break-log as before)

| Baseline | Step 1 | Step 2 |
|---|---|---|
| QA-01 `text_sha256` and its `unparse` contract (`JUDGE_SYSTEM`), QA-02, QA-03 | unchanged | re-recorded (3) |
| QA-27 (legacy CLI prompt), QA-51 (API-level JSON-graph leeway), QA-52 (fallback), QA-54 (no-retrieval reply): hashed by function source | unchanged unless the function body is edited; the general-knowledge reply is edited, so its item is re-recorded if it is hashed | re-recorded where edited (up to 4) |
| New items for the neutral variants | added (not re-recordings) | kept |
| `tests/test_retrieval_agent.py` assertions on `JUDGE_SYSTEM` content ("RSoXSMeasurement", "photon_energy") | unchanged (they test the shipped constant) | rewritten to test the composed prompt for the shipped KGs |
| `tests/read_path/test_read_path_parity.py` (hash of `JUDGE_SYSTEM`, call order) | unchanged | re-pointed at the composed prompt |
| Evals binary `oracle_source_sha256` of cases whose oracle reads `prompts.py` or `retrieval_agent.py` | regenerated with `import_companion` (a hash of the source, not an approval) | same |
| Legacy-UI contract fixtures | unchanged (the fakes do not read prompt text) | expected unchanged; confirmed by running them |

The routing regexes are not in the baseline file; they are pinned by tests only, and their literals do not change in either step.

## 4. How to check that answers do not get worse on the RSoXS corpus

Write the pass criteria first, run second, and report both answers side by side.

1. **No model.** For the shipped KGs: the composed prompt equals today's constant (step 1) or contains the corpus note verbatim
   (step 2); the routing class of a bank of questions (the 12 of `docs/migration/demo/qa_questions.json` plus the questions
   of `tests/read_path`) is identical before and after. On the plecos KG the same bank plus "what comes before *X*" routes
   differently, as intended. This part is a test in the suite.
2. **Free model, A/B on identical retrieval.** The retriever is deterministic (lexical) so each question reaches the judge
   with the same context under both variants; only the system prompt differs. Model `lbl/cborg-chat`, temperature 0.
   - The 12 demo questions (4 `e2e_demo`, 3 `bl1101`, 2 `rsoxs_v1`, 3 unanswerable) x 2 variants x up to 2 calls (judge, then
     leeway): at most 48 calls.
   - Six cross-domain questions on the plecos KG (3 conceptual, 1 "what comes before X", 1 numeric, 1 unanswerable) x 2
     variants x 2: at most 24 calls.
   - A repeat of any question whose verdict differs between variants, to separate noise from effect: at most 28 more.
   - **Cap 100 calls in all**, stated before the run and counted after, free model only, nothing else called.
3. **Pass criteria (fixed before running).**
   - On the RSoXS/ops questions: the `sufficient` verdict equals today's on at least 11 of 12 and **never** turns an
     unanswerable question into `sufficient`; every `[KG: ...]` token in an answer appears in that turn's retrieved context
     (the existing `qa_probe` PASS); each curated `expected_node_ids` still appears among the cited nodes; no answer contains
     "KG measurement fact"; answer length is not more than 25% longer than today's (the hedging opener of gap G3 must not
     grow).
   - On the plecos questions: no answer mentions RSoXS, NRSS, CyRSoXS, Nika, beamline or 11.0.1.2 (a regex in the *test*, an
     oracle, not a list in the application); the "what comes before X" question is answered as a conceptual question from
     the graph, not as a hardware path; the unanswerable question is not answered from the graph.
4. **Report to the owner:** the question-by-question table (verdict, cited nodes, length) for both variants and the 12 RSoXS
   answers side by side, so the owner reads them rather than trusting a score.

## 5. Risks and limits

- The "related techniques such as NRSS, CyRSoXS, Nika" elaboration is part of why RSoXS answers read well; the corpus note
  keeps it for the shipped graphs, which is why step 1 leaves them alone.
- Graph roles need a place to live: the registry for the shipped pair, a sidecar tag for other flat KG files, the bundle
  manifest for bundles. Until a graph has a role it behaves as a science graph (today's default for unknown graphs).
- The generated corpus note is user-influenced text (topic, schema description). It is sanitised and capped like schema text in
  extraction prompts and was in scope of the 2026-11 security review; the same bounds apply.
- A 12-question set is a small sample; the A/B can show a regression but cannot prove there is none, which is why step 2
  waits for the owner's reading of the answers.

## 6. Effort

Step 1: about two days (selectors and neutral variants, role tag, deterministic tests, the A/B with at most 100 calls and
its report). Step 2: about one more day (corpus-note retirement of the shipped constants, 3 to 7 baseline re-recordings, test
rewrites).

## 7. Questions for the owner

1. Staged (step 1 with no re-recording, step 2 only after reading the A/B) or straight to step 2?
2. Is a `role` tag on graph sources acceptable (ops or science, defaulting to science), or should it be derived from the
   graph id?
3. Is a cap of 100 free-model calls for the A/B right?
