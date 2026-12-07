# NL2SQL backend (Rasayu database)

All commands below run from this `backend/` folder. The web UI lives in `../frontend/`.

A natural-language-to-SQL service for large PostgreSQL schemas (built and measured on the
475-table `dwc` / `rac` / `public` ERD; designed for 500–1,000+ tables). It needs no change to
any business table: it reads the schema, keeps its own metadata outside the business schemas,
and queries through a read-only role.

## 1. What the ERD analysis found (and what it changed in the design)

| Finding (from `RasayuERD.pgerd`) | Design consequence |
|---|---|
| 496 tables: `public` 324, `dwc` 88, `rac` 63, plus `chatbot` 21 (an earlier bot's tables) | `chatbot` schema and system tables (`alembic_version`, `*_audit`, `redis_failed_event`, `chatbot_*`) are excluded by config. **475 tables** are queryable. |
| 6,051 columns, **2,037 FKs**, no table/column comments | Descriptions are generated from structure, then improved by a curated overlay (`config/catalog_overlay.yaml`) and glossary. |
| ~1,340 FKs are scoping/audit: `hospital_id`/`clinic_id` on ~450 tables, `created_by`/`updated_by` → `user_master` on ~225 | FK roles are **derived statistically**: a column FK present on ≥50% of tables is a *tenant* edge, `*_by` audit columns are *audit* edges. The join graph penalises them, so joins never route through `hospital_master` / `user_master`. Retrieval ignores them, so "clinic" still means something. |
| `rac.rac_visit_master` is the visit spine: 101 tables (both `dwc` and `rac`) reference it via `visit_id` | Cross-schema questions join through the visit; `dwc` → `rac` has 67 FKs, `dwc`/`rac` → `public` 971. |
| 295 `*_master` lookup tables with varied label columns (`name`, `severity_name`, `site_name`, `value`, …) | Lookups and their display column are detected structurally, so answers show labels, not ids. |
| 65 `integer[]` id-list columns with **no FK** (e.g. `avastha_id int[]`, `side_effect_id int[]`) and other `*_id` columns without constraints (`patient_status_id`, `marital_status_id`, …) | **56 implicit references inferred** from naming (accepted only when unambiguous) and marked `is_array`, so SQL uses `lookup.id = ANY(fact.col)`. Ambiguous ones (`complications_id`, `imaging_test_id`) are left for the overlay's `relationships:` list. |
| Tenancy: facts carry `hospital_id` + `clinic_id`; `clinic_master.hospital_id` → `hospital_master` | Row-level scope is **injected into the SQL AST** for every scoped table (clinic before hospital, derived from the hub hierarchy). |
| Sensitive data: `user_master.password`, `physician_profile.account_number/ifsc_code/pan_card`, patient names/phones/ID numbers/addresses | 5 secret columns can never be queried; 46 PII columns cannot be returned unless the caller has a PII role. |

## 2. Architecture

```
            ┌───────────── offline (CI / nightly) ─────────────┐
 Postgres ─►│ introspect ─► enrich (roles, edges, implicit FKs, │─► data/catalog.json
 (.pgerd)   │ PII tags, labels, pg_stats values) ─► overlay     │   (versioned fingerprint)
            │ ─► concepts (families, attributes, relatives)     │─► config/concepts.generated.yaml
            └──────────────────────────────────────────────────┘   (+ config/concepts.yaml edits)
 question
   │
   ▼
 rewrite + understand (LLM, low effort, every question): standalone question, intent,
          requested output, database words for the user's words ("sugar" -> diabetes mellitus)
   ▼
 cache? (normalized question + caller scope + catalog version → validated SQL)
   ▼
 recall ~30 candidates: table BM25 + column BM25 + value index + tables recording matched values
                        + concept families named + similar verified examples (+ optional
                        embeddings), fused with reciprocal-rank fusion  (~15 ms)
   ▼
 select tables (LLM, low effort, picks only from candidates; glossary TERMS shown)
   ▼
 expand: sibling tables of each picked family member (within a module/stage the question names),
         tables that hold an asked-for attribute (e.g. the address table for "lives in")
   ▼
 connect: priority-ordered Steiner tree on the weighted join graph (+ lookups the question names)
 prune:   per-table column budget, audit columns hidden, secrets never shown   (~1.8k tokens)
   ▼
 generate SQL (LLM, high effort, JSON: ok | clarify | unanswerable + assumptions)
   ▼
 validate + rewrite (sqlglot AST)  ──error──► repair loop (≤2, error + hints fed back)
   ▼
 EXPLAIN cost guard ─► execute in READ ONLY txn with timeouts ──db error──► repair loop
   ▼
 result checks (rules): other sources, empty result, unused filter value, count fan-out,
   impossible count, missing names ─► one regeneration; still flagged ─► caveat in warnings
   ▼
 answer (deterministic for scalars/empty; LLM summary otherwise) + data-quality notes ─► memory
```

### Modules (`nl2sql/`)

| Package | Responsibility |
|---|---|
| `catalog/` | `models.py` (Catalog/Table/Column/ForeignKey), `loaders.py` (live pg_catalog introspection, pg_stats samples, lookup values; or .pgerd), `enrich.py` (all derived metadata), `store.py` (build/save/load snapshot), `concepts.py` (concept catalog: build, load, runtime store) |
| `retrieval/` | `text.py` (tokenizer, stemmer, glossary), `index.py` (BM25, value index, example store, embedder protocol), `embeddings.py` (optional OpenAI embedder + cache), `graph.py` (weighted join graph, Steiner), `retriever.py` (candidates → schema context) |
| `pipeline/` | `prompts.py` (static, cache-friendly system prompts + JSON schemas), `orchestrator.py` (the flow above), `verify.py` (result checks) |
| `safety/` | `validator.py` (read-only, functions, tables, columns, secrets/PII, tenant filter, LIMIT), `policy.py` (UserContext) |
| `execution/` | `executor.py` (psycopg pool, READ ONLY, statement/lock/idle timeouts, EXPLAIN guard) |
| `llm/` | `base.py` (protocol, usage, FakeLLM for tests), `openai_client.py` (default: OpenAI Responses API, strict JSON-schema output, per-stage reasoning effort, automatic prompt caching, `store=false`), `anthropic_client.py` (optional Claude provider). Pick with `llm.provider` / `llm.model` in `settings.yaml` |
| `memory/` | session history (bounded, TTL) and SQL cache — swap for Redis/Postgres via the same interface |
| `api/` | FastAPI: `POST /v1/chat`, `POST /v1/feedback`, `DELETE /v1/sessions/{id}`, `GET /v1/me`, `GET /health` (CORS and SQL visibility in `settings.yaml` → `api:`) |
| `evaluation/` | golden-set runner (gold-check, retrieval, end-to-end), `harvest.py` (test drafts from usage), `examples_review.py` (few-shot examples from thumbs-up) |

### Defence in depth for "read-only"
1. Prompt rules. 2. AST validation: one statement, SELECT/CTE/set-ops only, no `INTO`, `FOR UPDATE`,
data-modifying CTEs, `pg_*`/`lo_*`/`dblink`/`set_config`/…, no system catalogs, every table and column
checked against the catalog. 3. Database: `sql/readonly_role.sql` (SELECT-only role,
`default_transaction_read_only`, timeouts, column grants that hide secrets) plus a READ ONLY
transaction per query. Any one layer alone stops a write.

### Minimal hardcoding
No table or column names in code. Roles, labels, edges, implicit references and tenant columns are
derived from structure. Everything domain-specific is data: `config/settings.yaml` (schemas, patterns,
business rules), `glossary.yaml` (abbreviations such as `bp`, `anc`, `lmp`, and Ayurveda vocabulary
such as sleep→*nidra*, exercise→*vyayam*; `definitions:` give the business meaning of a phrase, e.g.
"allopathy details" = allopathic diagnoses + allopathic medicines, shown to the model whenever a
question uses it), `catalog_overlay.yaml` (descriptions, synonyms, extra
relationships), `examples.yaml` (verified few-shots).

## 3. Measured results (offline, on the real ERD)

| Metric | Value |
|---|---|
| Catalog build from ERD | ~1 s; retriever index build ~0.3 s |
| Candidate-pool recall (needed tables within top 30) | **100%** (29 golden cases) |
| Final schema-context recall, without the LLM selector | **100%** |
| Schema context size | ~11 tables, **~1.8k tokens** (the full schema renders to ~71k tokens) |
| Retrieval + context latency | **p50 17 ms, p95 33 ms** |
| Gold SQL valid against catalog | 28/28 (the validator caught one wrong column in my first draft) |
| Unit/integration tests | 70 passing (`pytest`) |

**Not measured yet:** end-to-end SQL accuracy with the LLM and execution accuracy against data.
They need `OPENAI_API_KEY` and a database DSN (see §5). The golden set was written alongside the
retriever, so treat the 100% recall as a regression baseline, not a generalisation estimate. Add
questions from real users before trusting it.

## 4. Setup

Create the virtual environment once (`backend/.venv`), then activate it in each new terminal:

```powershell
python -m venv .venv
```

```powershell
.\.venv\Scripts\Activate.ps1
```

```powershell
pip install -r requirements.txt
```

Put secrets in `backend/.env` (copy `.env.example`): `OPENAI_API_KEY`, `NL2SQL_DATABASE__DSN`,
`NL2SQL_GATEWAY_TOKEN`. Real environment variables override the file, so production can inject them instead.

```powershell
python -m nl2sql build-catalog
```

(`python -m nl2sql build-catalog --pgerd C:\path\to\RasayuERD.pgerd` works offline, without data statistics or
lookup values.) Example values of ordinary text columns (gender, city, status) come from `pg_stats`; where the
database has never been ANALYZEd, `build-catalog` samples them itself (read-only, at most `metadata.sample_rows`
rows per column, PII and free-text columns skipped; turn off with `metadata.sample_text_values: false`).
Re-run `build-catalog` after large data changes so these values stay current. The model API key comes from `OPENAI_API_KEY` (in `.env` or the environment). The model is `llm.model` in `config/settings.yaml` (default `gpt-6-luna`); set `llm.reasoning_effort: false` for non-reasoning models. To use Claude instead, set `llm.provider: anthropic`, a Claude model and `ANTHROPIC_API_KEY`.

```powershell
python -m nl2sql inspect "average BMI of DWC patients by gender"
```

```powershell
python -m nl2sql ask "How many patients registered per clinic last month?" --dry-run
```

```powershell
python -m nl2sql chat
```

```powershell
python -m nl2sql serve --port 8000
```

API identity is passed by your app or gateway (`X-Gateway-Token`, `X-User-Id`, `X-User-Roles`,
`X-Clinic-Ids`, `X-Hospital-Ids`). With no scope and no `admin` role, requests **fail closed**.

## 5. Evaluation

```powershell
python -m pytest -q
```

```powershell
python -m nl2sql eval gold-check
```

```powershell
python -m nl2sql eval retrieval
```

```powershell
python -m nl2sql eval e2e
```

`e2e` reports:

- status accuracy;
- execution accuracy (result-set equality, order-insensitive unless `order_matters`, extra predicted
  columns allowed);
- average repair attempts and model calls;
- cost per question;
- p50/p95 latency and tokens per question.

Each is broken down by category. Reports land in `eval/reports/`. The golden set
(`eval/golden.yaml`) covers simple, join, aggregate, temporal, nested, array, cross-schema,
ambiguous, follow-up, unseen, unanswerable and security cases. `e2e` calls the model for every case
(roughly $0.002-0.005 each).

### Growing the test set from real usage

```powershell
python -m nl2sql eval harvest
```

`harvest` reads the questions people asked (`logs/usage-*.jsonl`) and adds new ones to
`eval/candidates.yaml` as **drafts**:

- each draft holds the question, its earlier turns when it was a follow-up, and what the chatbot
  answered;
- questions from eval runs (users `eval-*`, `e2e-*`) and questions already in the golden set are
  skipped.

To review a draft, open `eval/candidates.yaml` and:

1. set `expect`;
2. correct `gold_sql`. The draft is the chatbot's own SQL and may be wrong, so check it in a
   read-only SQL client;
3. fix `tables` and `category`;
4. set `review.reviewed: true`, or `review.drop: true` to discard the draft.

Then run:

```powershell
python -m nl2sql eval promote
```

`promote` moves reviewed drafts whose `gold_sql` passes the validator into `eval/golden.yaml` and
leaves the rest with a `promote_error`. Keep `config/examples.yaml` (few-shot examples) separate
from the golden set so scores stay honest.

### Comparing runs

```powershell
python -m nl2sql eval compare
```

This compares the two latest `e2e` reports. Pass `OLD.json NEW.json`, or `--kind retrieval`, to
compare others. It lists score changes and the cases that were fixed or broken, so every change can
be checked for regressions.

`llm.max_llm_calls` (default 6) caps model calls per question: repairs stop when only the answer
call is left, and at the cap the answer falls back to plain text.

### Result checks

After a query runs, `nl2sql/pipeline/verify.py` checks the result with rules (no model call). If a
check fires, the SQL is regenerated once, with the problem as feedback:

- `other_sources`: the term is also stored in another list or in sibling tables (other module or
  stage) that the query did not search;
- `empty_result`: 0 rows; reports filter values that match nothing stored (read-only probe through
  the validator and executor, never on PII columns);
- `missing_names`: names were asked for but not returned (only for users allowed to see PII);
- `unanswerable_with_matches`: the model gave up although the question's terms match stored values;
- `unused_values`: the question names a stored value (a city, a condition) the SQL never filters on;
- `fan_out`: COUNT without DISTINCT of a table while a child table (several rows each) is joined;
- `impossible_count`: a single count larger than the rows of the table it counts (read-only probe).

If a check still fires after the regeneration, or the call budget is used up, the answer gets a
short caveat under "Check the data" instead of another model call (`checks` shows `<kind>:caveat`).
Mostly-empty columns and duplicate rows are always reported there too.

Settings (`verify:` in `config/settings.yaml`): `enabled`, `strong_score`, `max_added_tables`,
`name_request_words`, `probe_values`, `probe_max_filters`, `probe_limit`. Checks respect
`llm.max_llm_calls`. Fired checks are logged in the usage record (`checks`).

### Concept catalog

`build-catalog` (or `python -m nl2sql build-concepts`, no database needed) writes
`config/concepts.generated.yaml` from metadata only:

- **families**: the same record kept per module and stage (e.g. the four comorbidity tables), found
  from table names (module and stage words removed), column overlap and shared lookup lists. When
  the model picks one member, the others are added (limited to a module or stage the question
  names), and the prompt tells it to search all of them.
- **attributes**: how to read an entity's name, age, place and gender as one SQL expression, e.g.
  the patient's city through the address table. Snippets are validated at startup; broken ones are
  dropped with a warning.
- **relatives**: lists that are the family-history version of a patient list, so they are not
  mixed up.

Edit `config/concepts.yaml` to change or disable a concept, or add one; it wins over the draft by name.
The words used to find stages and attributes are in `concepts:` in `settings.yaml`.

### Question understanding

The rewrite stage runs for every question (`understand.enabled`). Besides the standalone question it
returns `intent`, `requested_output` and `search_terms` (database or medical words for the user's
words). Search terms are added to retrieval; intent and requested output are shown to the SQL
model as a hint and used by the checks. Turn it off to save one cheap call per first question.

### Feedback and few-shot examples

Each answer in the UI has 👍 / 👎 (👎 asks for an optional comment). `POST /v1/feedback` writes
`logs/feedback-YYYY-MM.jsonl` with the caller's id.

```powershell
python -m nl2sql examples review
```

lists thumbs-up answers in `eval/example_candidates.yaml` (only when the thumb came from the user who
asked). A person checks each SQL, sets `review.approved: true`, then:

```powershell
python -m nl2sql examples approve
```

validates and appends them to `config/examples.yaml`, where they are used as few-shot examples.
Nothing is added automatically. Thumbs-down answers are flagged (`review.feedback: down`, with the
comment) and listed first by `eval harvest`.

### Optional: semantic search

`retrieval.embeddings: true` embeds table descriptions (schema text only, never data) with
`retrieval.embedding_model` and caches them in `data/embeddings-<catalog version>.json`. Measured on
the golden set it did not help (see `docs/BUILD_PLAN.md`), so it is off.

## 6. Logs and usage tracking

Everything is written under `backend/logs/` (settings: `observability:` in `config/settings.yaml`):

| File | Contents |
|---|---|
| `app.log` | all log lines: startup, every HTTP request, one summary line per question (`rid=… user=… status=… ms=… tokens_in=… cost_usd=…`) |
| `errors.log` | warnings and errors only (failed questions with their reason, stack traces) |
| `usage-YYYY-MM.jsonl` | one JSON record per question: time, request id, user, roles, clinic scope, question, status, error type, cached, repair attempts, rows, tables, SQL, model, LLM calls, input / cached / output / reasoning tokens, **cost in USD**, total latency and latency per stage, tokens per stage |

`app.log` and `errors.log` rotate at 10 MB (10 backups). Result rows are never logged. Set
`log_questions: false` / `log_sql: false` if questions may contain patient names that must not be
stored. The request id is also returned in the `X-Request-Id` header and shown in the UI under **Details**,
so a user's report can be matched to its log lines.

Cost uses `observability.pricing` (USD per 1M tokens). The gpt-6-luna prices there come from
third-party price trackers: **check them against OpenAI's pricing page**. A model with no price
records `cost_usd: null`.

```powershell
python -m nl2sql usage
```

```powershell
python -m nl2sql usage --days 7 --by user_id --csv usage.csv
```

The report gives questions, success and cache-hit rates, self-corrections, tokens, total and average cost,
and average / p50 / p95 / max latency, grouped by `day`, `user_id`, `model`, `status` or `error_kind`.
`--csv` exports the records for Excel.

## 7. Operating it

* **Schema changes**: re-run `build-catalog` (CI or nightly). The fingerprint changes and the SQL
  cache invalidates itself.
* **Improving accuracy without code**: add glossary synonyms for user words that miss, glossary
  `definitions` for phrases whose meaning the business decides (which records "X details" covers), overlay
  descriptions for confusing tables, and verified examples for recurring question shapes. Then re-run
  the evals.
* **Scaling to 1,000+ tables**: indexes are sparse and built in memory in under a second. Turn on
  `retrieval.embeddings` with any `Embedder` to add semantic recall. Raise `candidate_tables` before
  raising `max_context_tables`.
* **Latency/cost levers**: per-stage effort in `settings.yaml`; disable `llm_table_selection` to save
  one call (recall stays high, context gets noisier). The static system prompts are prompt-cached.

## 8. Open items to confirm with the application team

1. Is `is_active = false` a soft delete everywhere? It is a configurable rule in `settings.yaml`.
2. What do the `dwc` and `rac` modules stand for? Add the meanings to `glossary.yaml` / the overlay.
3. Targets of ambiguous id columns: `rac_visit_recommended_imaging_tests.imaging_test_id`,
   `dwc_baseline_past_medical_history.complications_id`, jsonb id lists (`*_ids`). Add them under
   `relationships:` in the overlay.
4. Which roles may see patient-identifying data (`allow_pii_roles`)?
