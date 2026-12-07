# Rasayu NL2SQL: build plan

Goal: move the current chatbot to the target architecture (concept catalog, hybrid retrieval,
result verification with bounded retry, learning loop) step by step, measuring each step.

Realistic target: **90-95% correct on real user questions**, an honest "cannot answer" for the rest.

## Rules for every phase

- Never modify the business database. New data (feedback, examples, concepts, embeddings) lives in
  files under `backend/config`, `backend/data` or `backend/logs`, never in the business schemas.
- No question-specific code. Everything is derived from metadata, or kept in reviewed YAML.
- Each phase ships with tests, and must not lower the eval scores (`pytest`, `eval retrieval`,
  `eval gold-check`, and from phase 1 on `eval e2e`).
- Budgets per question:
  - normal path: at most 4 model calls, p50 ≤ 10 s, p95 ≤ 25 s, ≤ $0.005;
  - retry path: at most 6 calls.
- Patient data is never sent to embedding APIs and never written to logs (unchanged policy).

## Progress

| Phase | Status |
|---|---|
| 0 Baseline | Done, except `ANALYZE`, which waits for DBA approval. Call cap `llm.max_llm_calls: 6` added. |
| 4 Result verification | Done (2026-12-06). `pipeline/verify.py` runs rule checks after the query (no extra model call for the checks themselves); when one fires, the SQL is regenerated **once** with the problem as feedback and the needed tables added to the schema. Checks: other sources, empty result, missing names, unanswerable with matches, unused filter value, count fan-out, impossible count; mostly-empty columns and duplicate rows as warnings. Still flagged after the retry (or no budget left) → caveat in the answer's warnings. Turn off with `verify.enabled: false`. |
| 3 Concept catalog | Done (2026-12-06). `catalog/concepts.py`: 28 table families, 2 relatives' lists, 5 entity attributes, all from metadata; draft in `config/concepts.generated.yaml`, edits in `config/concepts.yaml`. Families expand the model's picked tables (within a named module or stage); CONCEPTS section in the prompt. Label-overlap "value families" were tried and dropped as too noisy. Glossary `definitions:` ("allopathy details") are part of this phase. |
| 5 Question understanding | Done (2026-12-06). The rewrite stage runs for every question and returns intent, requested output and search terms; terms go into retrieval, the rest is a hint to the SQL model and the checks. `understand.enabled`. |
| 2 Feedback loop | Done (2026-12-06). 👍/👎 in the UI, `POST /v1/feedback` → `logs/feedback-*.jsonl`; `examples review` / `examples approve` turn checked thumbs-up answers into few-shot examples; `eval harvest` flags thumbs-down drafts and lists them first. |
| 6 Semantic search | Built, **off**. `retrieval/embeddings.py` (OpenAI embedder, cache per catalog version). Measured on the golden retrieval eval: candidate-pool recall fell from 100% to 94.3%, +0.4 s per question, context recall unchanged at 100%. Phase 5 left no synonym misses to fix, so it stays off. |
| 7 Later | Not done, by design: cardinality-aware join weights need `ANALYZE` (waiting for the DBA); a reranker model or a model-based intent check are not justified (table recall is 100%, checks catch the errors seen); Redis only when more than one backend instance runs. |
| 1 Test set | Tooling done (`eval harvest`, `eval promote`, `eval compare`, cost and calls in e2e reports). 25 drafts from real usage in `eval/candidates.yaml`, **pre-checked**: correct SQL written and run read-only, expected results noted in `review.precheck_*`. Waiting for a person to confirm (`review.reviewed: true`), then `eval promote`. |

**All phases, 2026-12-06:**

| Set | Before phases 2-6 | After | Notes |
|---|---|---|---|
| 23 real questions | 91.3% | **95.7%** | only 011 fails (answers where the key expects a clarifying question); 010, 012, 013, 025 now pass |
| 34 golden questions | 82.4-88.2% | **82.4-91.2%** (two runs) | status accuracy 100%; the cases that flip between runs (f02, j04, x01, x03) passed 3/3, 3/3, 3/3 and 2/3 (f02) when re-run, so the golden score mostly shows run-to-run variation; no case fails every time |
| Cost per question | $0.0011-0.0015 | $0.0017 (real), $0.0015 (golden) | about 3.5 model calls; the every-question understanding call is most of the rise |
| Latency | p50 7-9 s | p50 9-12 s | p95 44 s (real), 25 s (golden) |
| Retry path | 26% | **13%** | target ≤ 20% met; families answer most multi-table cases before any check |

Phase 4's cost target (< +25%) is missed: cost is about +55-60% over the original baseline,
mostly the understanding call of phase 5. Turn `understand.enabled` off to save it (one cheap call
per first question) if cost matters more than the gain; measure both with `eval compare`.

Behaviour to know: a question that names a module ("RAC") keeps families inside that module but
searches both baseline and visit; one that names a stage word ("visit", "baseline") stays inside
that stage. The open decision on a03 / f02 (module named: baseline + visit, or visit only) is
unchanged; f02 passing on this run is not explained by a rule and may vary.

**Baseline, 2026-12-05** (`eval/reports/e2e-20261205-223627.json`, 34 golden cases):

| Metric | Value |
|---|---|
| Pass rate | 88.2% |
| Status accuracy (ok / clarify / unanswerable / refuse) | 100% |
| Execution accuracy | 85.7% (24/28) |
| Latency | p50 8.3 s, p95 13.5 s |
| Cost per question | $0.00096 (average 2.4 model calls, max 4) |

Of the 4 failures, 3 are disagreements with the answer key, not wrong answers:

| Case | Disagreement |
|---|---|
| `j04` | also lists statuses with 0 patients |
| `a03` | searches baseline + visit comorbidities, while the key uses visit only |
| `n02` | lists the patients, while the key counts them |

1 is a real mistake: `t01` added a filter nobody asked for (`visit_type ILIKE '%visit%'`). A reviewer
should settle the 3 disagreements, by fixing the key or setting `accept_ok`.

A re-run on 2026-12-06 (after the join fix below) gave the same 88.2%:

- `j04` now passes;
- `f02` fails as an answer-key disagreement of the same kind as `a03`: the chatbot searched baseline +
  visit current medicines, while the key uses visit only. Decide both together.

**Real questions, 2026-12-06** (23 pre-checked drafts, the 2 suggested drops excluded;
`eval/reports/e2e-real-*.json`):

| Run | Pass rate | Notes |
|---|---|---|
| Before the join fix | 56.5% | condition questions 0/6: the model refused joins to lookup lists |
| After the join fix | 78.3% | p50 9.1 s, $0.0011 per question |
| With phase 4 checks | 91.3% | p50 6.6 s, p95 63 s (retry path), $0.0015 per question; a check fired on 6 of 23 |
| + "allopathy details" decision | **91.3%** | 012 and 025 now pass (new answer keys); 011 and 013 vary between runs; $0.0020 per question |

"Allopathy details" (decided 2026-12-06) = allopathic diagnoses + allopathic medicines (medicine rows
with pathy / medicine type 'Allopathy'). It is written as a glossary `definitions:` entry, a small
start on phase 3: when a question uses the term, its meaning is shown to the model at table selection
and SQL generation and helps search. The answer keys of 012 and 025 were rewritten to match, without
the 'source' label column the old keys required.

Golden set after this change: 82.4% on one run (x01 and x03 used LEFT JOIN and listed empty
groups); re-run 3 times each, both passed 3/3, so this is model variation, not a regression.

Context fix found on the way: tables the model selected were cut from the schema (14-table cap) by
lookup lists matched only on name words. Order is now: top 3 selected tables, lookups whose stored
values the question uses, the other selected tables, then name-matched lookups.

Golden set with phase 4: 88.2%, unchanged, nothing broken (`eval compare`); $0.00137 per question
(was $0.00095), 2.9 model calls on average (was 2.4), max still 4.

The phase 4 checks:

| Check | Fires when | Feedback to the model |
|---|---|---|
| `other_sources` | the SQL filters on a term that is also recorded elsewhere: in another list holding the same term (comorbidity vs diagnosis), or in sibling tables of the same list (the same diagnosis table in the other module or stage) | where else the term is stored, and the tables the query already searches, which it must keep |
| `empty_result` | 0 rows | which filter values match nothing stored (live read-only probe) and similar stored values |
| `missing_names` | the question asks for names, the user may see them, and no name column came back | return the name next to the id |
| `unanswerable_with_matches` | the model says unanswerable although the question's terms match stored values | the matching values and the tables that record them |

Sibling tables are found from metadata only: tables that store the same list's ids and share a name
word once module words (`rac`, `dwc`) are removed. A module named in the question keeps suggestions
inside it. Matches weaker than the term already used (`Kidney` next to `Chronic Kidney Disease`) are
ignored.

The join fix:

- the prompt allows joins through a column's `-> table.column` link;
- hidden columns keep their link;
- OTHER RELATIONSHIPS is no longer cut off at 12 lines.

Also fixed: `ORDER BY 2` on an unnamed column failed after the validator rewrite.

Still failing, by the phase that addresses it:

| Case | Problem | Phase |
|---|---|---|
| 013 | varies: when the first query returns 0 rows, the single retry sometimes searches only the comorbidity tables | 3 (concepts) |
| 010 | varies: "anil joshi" is both a patient and a doctor, and the question never says which | 5 (understanding) |
| 011 | varies: sometimes asks a clarifying question, sometimes answers | 5 (understanding) |

013, 018 and 019 (the "ckd" questions) are fixed by the phase 4 checks; 013 still fails on some runs.

Patterns to fix: invented filters (`visit_type = 'Visit'`, `is_primary = true`), handled by phases 3
and 5.

## What exists today (starting point)

| Target box | Status | Where |
|---|---|---|
| Schema + FK discovery, enrichment, table/column catalog | Done | `catalog/loaders.py`, `catalog/enrich.py`, `catalog/store.py` |
| Relationship graph + Steiner join planner | Done (no cardinality) | `retrieval/graph.py` |
| BM25, column search, value index, few-shot, rank fusion | Done | `retrieval/index.py`, `retrieval/retriever.py` |
| LLM table selection (acts as reranker) | Done | `pipeline/orchestrator.py` stage `select` |
| Auth, roles, clinic scope, PII masking | Done | `api/app.py`, `safety/` |
| SQLGlot validation, EXPLAIN, read-only execution | Done | `safety/validator.py`, `execution/executor.py` |
| Repair on SQL error, empty-result retry, clarify | Partial | `_generate_loop`, `_execute_and_answer` |
| Question understanding | Partial (follow-ups only) | stage `rewrite` |
| Verified examples | Mechanism done, **0 examples** | `config/examples.yaml` |
| e2e eval with result comparison | Mechanism done, 34 cases | `evaluation/runner.py`, `eval/golden.yaml` |
| Concept catalog | Missing | - |
| Result verification + expand retrieval | Missing | - |
| Feedback loop | Missing | - |
| Semantic (vector) search | Plug-in only, off | `retrieval/index.py` `Embedder` |

---

## Phase 0: Baseline (0.5 day)

1. Ask the DBA to run `ANALYZE` on the rac, dwc and public schemas. It only refreshes statistics
   and doesn't change data. Then re-run `build-catalog`.
2. Run `eval e2e` on the current 34 cases and save the report as the baseline.
3. Add the budgets above to `settings.yaml` (`llm.max_calls_normal`, `llm.max_calls_retry`);
   the pipeline stops retrying when a budget is used up.

**Done when:** a baseline accuracy, cost and latency number is recorded.

## Phase 1: Real test set (1-2 days), the foundation for everything else

1. New command `python -m nl2sql eval harvest [--days N]`:
   - reads distinct questions from `logs/usage-*.jsonl`;
   - writes `eval/candidates.yaml` with the generated SQL, status and tables as a *draft*.
2. A person reviews the drafts: they fix the SQL, set `expect` (ok / clarify / unanswerable /
   refuse), and move accepted cases into `eval/golden.yaml`.
3. Aim for 100-200 cases covering these categories:

   | Category | Example |
   |---|---|
   | count | "how many female patients…" |
   | list / names | "name those patients" |
   | condition filters | CKD, diabetes |
   | location, demographics, age ranges | "in Pune", "aged 30-60" |
   | dates | "last month" |
   | follow-ups | "and by gender?" |
   | cross-module | dwc + rac |
   | synonyms / typos | "sugar patients", "femaile" |
   | unanswerable | data that doesn't exist |
   | PII refusal | non-PII role asking for names |

4. Extend the `eval e2e` report:
   - accuracy per category;
   - cost per question, p50/p95 latency;
   - new command `eval compare <old> <new>`, which lists cases that got better or worse.
5. Keep `golden.yaml` (for scoring) and `examples.yaml` (few-shot) separate, so scores are not
   inflated.

**Done when:** at least 100 reviewed cases exist and a baseline e2e accuracy is known.

## Phase 2: Feedback and learning loop (1 day)

1. API: `POST /v1/feedback {request_id, rating: up|down, comment}` → `logs/feedback-YYYY-MM.jsonl`
   (joined to the usage record through `request_id`).
2. Frontend: thumbs up/down and an optional comment on each answer (`AssistantMessage`).
3. New command `python -m nl2sql examples review`:
   - shows thumbs-up answers with their SQL;
   - a person approves each one into `config/examples.yaml`. Examples are validated at load; there
     is no automatic adding, because this is medical data.
4. Thumbs-down answers go into `eval/candidates.yaml` automatically for review.

**Done when:** feedback is stored, and approved examples show up as few-shot examples in prompts.

## Phase 3: Concept catalog (2-3 days), the biggest gain for this database

Offline, in a new `catalog/concepts.py`, called by `build-catalog`. It writes a draft
`config/concepts.generated.yaml`; people edit `config/concepts.yaml`, which overrides the draft.

1. **Parallel table families (automatic).**
   - Group tables whose names match after the module prefix (`dwc_`, `rac_`) and stage words
     (`baseline`, `visit`) are removed, with high column overlap.
   - Example family: comorbidities = `dwc_baseline_comorbidities`, `rac_baseline_comorbidities`,
     `dwc_visit_comorbidity`, `rac_visit_comorbidities`.
2. **Value families (automatic).**
   - Lookup lists with overlapping labels (e.g. `comorbidity_master`, `disease_type_master`,
     `family_disease_type_master`) are linked.
   - Name hints mark "own condition" vs "family history".
3. **Entity attributes (draft, reviewed).**
   - patient → `name` (first/middle/last), `city` (active address), `age` (`age_in_years`, else
     `birth_date`), `gender`, `active`.
   - Each attribute is one SQL snippet, validated by the SQLGlot validator at load.
4. Each concept has: `name`, `description`, `synonyms`, `sources` (tables, join, SQL snippet),
   `notes`.

Runtime changes:

- **Retrieval:** a new "concept" source. When a question matches a concept or its synonyms, all of
  its source tables go into the pool (same mechanism as `_value_users`).
- **Context:** a `CONCEPTS` section with the definitions and snippets.
- **Prompt rule:** "use concept definitions when they apply; search every source of a family
  unless the question names one."

**Done when:**
- cross-module and condition cases in the eval reach 100% table recall;
- assumptions are the same across repeated runs.

## Phase 4: Result verification and bounded retry (1-2 days)

New `pipeline/verify.py`: cheap rule checks, run after execution. The model is only called again
when a rule fires.

| Check | Trigger |
|---|---|
| Empty result | 0 rows (generalizes today's EMPTY RESULT retry) |
| Missing requested output | question asks for names / details, result has only ids |
| Impossible count | count > total rows of that entity |
| Join fan-out | duplicate rows, or count without DISTINCT across a 1-to-many join |
| Unused grounding | a strong value match (e.g. 'Pune') is not used in the SQL |
| Premature "unanswerable" | status unanswerable while strong value matches exist |
| Empty columns | requested column mostly NULL |

When a check fires:

1. **Live value probe** (read-only, bounded, timeout): search the question's terms in lookup
   label columns only, never PII columns.
2. Add the lookups found, the tables that use them, and the matching concept sources.
3. Regenerate **once**, with the issue as feedback.
4. If it is still flagged: answer with a clear caveat, or ask a clarifying question.

**Done when:**
- wrong-empty answers in the eval are about 0;
- the retry path runs on ≤ 20% of questions;
- average cost rises by less than 25%.

## Phase 5: Question understanding (1 day)

1. The `rewrite` stage runs for every question (low effort) and returns:
   - `standalone_question`;
   - `intent` (count / list / aggregate / compare / detail);
   - `entities`, `filters`, `requested_output`;
   - `search_terms`: database or medical words for the user's words, e.g. "sugar" → diabetes
     mellitus, "ladies" → female, "renal" → kidney.
2. Retrieval also searches `search_terms`. The verifier (phase 4) uses `intent` and
   `requested_output`.
3. Seed `config/glossary.yaml` with common clinic terms; the usage logs show which ones are missing.
4. If the eval shows no gain for first questions, add a setting so the stage only runs for
   follow-ups and low-confidence retrieval.

**Done when:** the synonym / typo category in the eval reaches at least 90%, at no more than +2 s
p50.

## Phase 6: Semantic search (1 day, only if phase 5 leaves synonym misses)

1. An OpenAI embedding implementation of the existing `Embedder` interface.
2. Embed **schema text only** (table, column and concept descriptions); never patient data.
3. Cache embeddings in `data/embeddings-<catalog version>.npy`; rebuild in `build-catalog`.
4. Tune the fusion weight on the eval set.

**Done when:** e2e accuracy goes up, with no regression in other categories.

## Phase 7: Later, only if the numbers justify it

- Cardinality-aware join weights (needs ANALYZE; uses row estimates and `n_distinct`).
- A separate reranker model, if LLM table selection becomes the bottleneck.
- A model-based "intent check", only if the phase 4 rules miss real errors.
- Redis or Postgres (a separate database, not the business one) for the cache, sessions and
  feedback, when running more than one backend instance.

---

## Timeline and order

| Phase | Effort | Depends on |
|---|---|---|
| 0 Baseline | 0.5 day | - |
| 1 Test set | 1-2 days | 0 (plus a person to review the cases) |
| 2 Feedback loop | 1 day | - |
| 3 Concept catalog | 2-3 days | 1 (to measure) |
| 4 Verification + retry | 1-2 days | 1, uses 3 when present |
| 5 Question understanding | 1 day | 1 |
| 6 Semantic search | 1 day | 5, only if needed |
| **Total** | **about 8-11 working days** | |

Phase 2 can run alongside phase 1. Phases 3, 4 and 5 are mostly independent once phase 1 exists.

## What is needed from your side

1. Someone who knows the clinic data to review the test cases (phase 1) and concepts (phase 3),
   about 2-3 hours each.
2. DBA approval to run `ANALYZE` (phase 0).
3. Confirmation of what the dwc and rac modules mean, so their descriptions can be written in
   `glossary.yaml`.
