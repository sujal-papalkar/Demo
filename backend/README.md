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
   (clarify: the question and its options are kept in the conversation, so a reply such as
    "the first one" is read as the answer to it)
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
| `api/` | FastAPI: `POST /v1/chat`, `POST /v1/chat/stream` (same answer, sent as it is made), `POST /v1/feedback`, `DELETE /v1/sessions/{id}`, `GET /v1/me`, `GET /health` (CORS and SQL visibility in `settings.yaml` → `api:`) |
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

### Which database (2026-12-10)

The chatbot reads the main Rasayu application's database, `rasayu` (schema version 0121: 22,020
patients, 110,001 visits), on the same PostgreSQL server. Until 2026-12-10 it used `rasayu_DB`, a
small, older copy (20 patients, schema 0116). Switching was a settings change only:

1. `NL2SQL_DATABASE__DSN` in `backend/.env` names the database (old value kept in
   `backend/.env.backup-rasayu_DB`, ignored by git; old catalog in `data/backup-rasayu_DB-20261210/`).
2. `python -m nl2sql build-catalog` (read-only) refreshed tables, list values, row counts and the
   "(no rows)" marks: 13 new tables (chikitsa plan, CRF prescriptions...), 215 tables with no rows.
3. Restart the backend.

To be done before production: log in with a read-only database role instead of `postgres`.
The test sets were written for `rasayu_DB`: all their SQL still runs on `rasayu` (none slower than
3 s), but 43 of 172 expected answers are empty there (test patients' names, DWC diagnoses...), so
accuracy on `rasayu` needs a test set made from its own data.

`eval/golden_rasayu_100.yaml` is that set (2026-12-10): golden_new_100 with 34 questions rewritten to
data `rasayu` holds (RAC visits and examinations; person questions use patient ids because the
generated patients share names) and 12 kept as "no records" tests. First run: 91/100 (88 + 3 test
defects fixed: rounding and ties), $0.145, median 9.2 s, slowest 10% 20 s
(`eval/reports/e2e-rasayu100-20261210.json`).

General fixes after that run (2026-12-10; none is tied to a question):
- Join paths: a lookup list is an end point, never a bridge between two record tables; tables with
  no rows are avoided as bridges. When the question needs a hub (clinic_master), every shown table's
  own column to it is listed as a join too.
- List-of-ids links (`symptom_ids int[]`): an exact name match now wins a tie
  (symptom_master over symptom_type_master); looser matches stay unlinked.
- Empty answer or a count of 0: tables with data that keep the same kind of record (at least half of
  the empty table's lists, about the same records) are suggested; filters on a column that is empty
  for >95% of rows are flagged.
- "Unanswerable": the free-text notes of related tables are searched for the question's words first.
- A module name that is also a stored value ("RAC visits") must be a filter when the table read also
  holds rows of other values (checked with a read-only count).
Re-run of the 19 affected questions plus 4 clinic questions: 23 of 23 pass, after two test choices
were accepted: g031 answers from the occupation recorded on DWC patients (the lifestyle work table is
empty) and g067 leaves out patients with no language recorded.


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
Table sizes come from Postgres statistics; tables it has no size for are counted (read-only,
`count(*)` over at most `metadata.count_rows_cap` rows, with a time limit; `metadata.count_rows: false`
turns it off), so the catalog has real row counts without ANALYZE. Counted tables with no rows are
shown to the model as "(no rows)": it prefers a table with data that records the same thing, and
an answer read only from empty tables is "none", not "unanswerable".

The understand step's database words (clinical names for the user's words: "BP" -> hypertension,
"sugar" -> diabetes mellitus, only when no number is given) are also searched one by one, so the
tables that record them are not pushed out by everyday words, and the table picker sees them as
DATABASE WORDS.

People named in a question ("Kavita More's diagnosis", "patients of Dr. Arvind Sharma") are found
in the stored first/middle/last names (`retrieval.person_names`), so their table is in the schema
even without the word "patient". Names are read through the executor, kept in memory only, never
logged, reloaded every `retrieval.person_names_ttl_s`; a match needs two neighbouring words of one
person or one capitalised first name. Users who may not see personal data get no name matches.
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

Login (`auth.mode` in `settings.yaml`); with no scope and no `admin` role, requests **fail closed**:

- `gateway` (default): your app or gateway logs the user in and passes `X-Gateway-Token`,
  `X-User-Id`, `X-User-Roles`, `X-Clinic-Ids`, `X-Hospital-Ids`.
- `session`: the chatbot checks the user's own login with the main application. It forwards the
  request's cookie / `Authorization` header to `auth.session_url` (the main app's "who am I"
  endpoint, e.g. `/auth/me`) and uses the returned user's `id`, `roles`, `hospital` and `clinics`.
  Main-app roles become chatbot roles through `auth.role_map` (e.g. `SUPER_ADMIN: [admin, pii_viewer]`);
  a confirmed login is reused for `auth.cache_seconds`. `X-User-*` headers are ignored. If the
  frontend is served from another origin than the API, set `VITE_API_CREDENTIALS=include` in the
  frontend and the frontend's URL in `api.cors_origins`.

Switching to `session` for production (prepared 2026-12-10):
1. Access (decided 2026-12-10): the chatbot has one role, the main app's `SUPER_ADMIN`
   (`auth.role_map: {SUPER_ADMIN: [admin, pii_viewer]}`, `auth.allowed_roles: [admin]`). It may ask any
   question (every clinic, personal data) but never create, update or delete: only SELECT queries
   run, in read-only transactions. Every other role (ADMIN, physicians, data entry, auditors...) gets
   403. In gateway mode the gateway must send the role `admin` only for super admins.
2. Serve the chatbot API on the same host as the main app API (Rasayu_BE), for example behind the
   same proxy, so the browser sends the main app's login cookie with chatbot requests.
3. Set `NL2SQL_AUTH__MODE=session` and `NL2SQL_AUTH__SESSION_URL=https://<main app api>/api/v1/auth/me`
   (locally the main app API is `http://localhost:5000/api/v1`), and remove the gateway token from
   the frontend's `.env.local`.
4. Restart the API, sign in to the main app, and open `GET /v1/me` on the chatbot: it should show
   your user id, roles and clinics.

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
  the validator and executor, never on PII columns), and stored names from any lookup list that are
  related to the question's words: same word root ("cardiac" -> "Cardiology") or close in meaning
  (vector similarity), with the tables that record them (added to the schema for the retry). It
  regenerates only with a lead: a filter value that is not stored, or another table that keeps the
  term. When every filter value is stored the empty result is genuine: no retry, and the answer says
  why (`explain_empty`, a few read-only counts): the first step of the query with no rows and the
  tables behind it that hold no records, or the condition after which nothing is left. One more
  lead: when the query read tables with no rows and a table about the same subject (a shared name
  word: panchakarma history -> panchakarma referral) has the search word in its notes or remarks
  (`verify.text_lead_columns`), it retries once on that table;
- `missing_names`: names were asked for but not returned (only for users allowed to see PII);
- `unanswerable_with_matches`: the model gave up although the question's terms match stored values;
- `unused_values`: the question names a stored value (a city, a condition) the SQL never filters on;
- `fan_out`: COUNT without DISTINCT of a table while a child table (several rows each) is joined;
- `impossible_count`: a single count larger than the rows of the table it counts (read-only probe).

Four checks run before the query executes (they need no data and share the same single retry;
all problems found go back to the model in one message):

- `unknown_join`: a JOIN condition `a.x = b.y` between catalog tables that no relationship supports
  (no FK either way, not two columns referencing the same table). Checked on every answer key of the
  test set: no false alarms; it caught a real wrong join (a medicine id joined to a disease list).
- `intent_mismatch`: a "how many" question answered without counting, or a list question answered
  with one aggregate number.
- `text_equality`: text people type (names, places) compared with `=` or `IN` instead of
  `TRIM(col) ILIKE '%value%'`. Which columns hold typed text is read from the concept catalog
  (attributes whose snippet matches with ILIKE), not listed by hand.
- `hidden_filter`: a list filtered on two or more values of one field (two cities, two conditions)
  that does not return that field, so rows cannot be told apart. Counts are not checked.
- `grouped_count`: GROUP BY while every output column is an aggregate, so the answer is one
  unlabeled number per group (usually a "how many" total written per group).
- `id_without_label`: an output column holds the id of a named record (clinic, role, type, status)
  and its name is not shown.

Both were run over the SQL of 190 earlier test answers: they flagged only the two answers that
were wrong (2026-12-09).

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
The running server re-reads the file when it changes (no restart). An example is used only when at
least `retrieval.examples_min_overlap` (half) of its words occur in the new question.
Nothing is added automatically. Thumbs-down answers are flagged (`review.feedback: down`, with the
comment) and listed first by `eval harvest`.

### Semantic search

Two separate switches, both using `retrieval.embedding_model`:

- `retrieval.semantic_values: true` (on): vector similarity over the **labels of lookup lists**
  (diagnoses, conditions, medicines...; reference vocabulary only, never patient records). The
  question, without its table/column words ("RAC", "visit", "patient"), is embedded once per
  question and compared with every label; labels at or above `semantic_value_min_similarity`
  (0.47, measured: unrelated questions stay at or below 0.465) and within `semantic_value_relative`
  of the best are added as "STORED VALUES CLOSE IN MEANING", and the tables that record them become
  candidates. They never count as the question naming a value, so they cannot trigger
  `unused_values` or `other_sources`. Label vectors (256 dimensions) are cached in
  `data/value-embeddings-256.json` by content hash; only new labels are sent. Cost: about 0.4 s and
  a fraction of a cent per thousand questions.
- `retrieval.embeddings: false`: embeds table descriptions (schema text). Measured on the golden
  set it did not help (see `docs/BUILD_PLAN.md`), so it is off.
- `retrieval.rerank: false`: a second stage after rank fusion. The best `rerank_pool` (45) fused
  candidates are re-scored as `(1 - rerank_weight) * fusion + rerank_weight * meaning`, where meaning
  is the similarity between the question and each table's card (name, role, description, column
  names; schema text only). Card vectors are cached in `data/table-embeddings-256.json`. Measured
  on the 89 golden_100 cases with expected tables (2026-12-09), context recall: off 92.1%,
  weight 0.2 91.9%, 0.3 91.0%, 0.5 89.9%. It does not help, so it stays off.
- `retrieval.parallel_search: true`: the embedding calls run beside the keyword/value/concept
  searches. Results are identical; a failed embedding call is skipped (logged) instead of failing
  the question.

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

### After a migration of the main app's database (2026-12-10)

The chatbot works from a snapshot of the schema (`data/catalog.json`). The snapshot stores a short
signature of the live schema: every column and type, every foreign key, and the main app's
migration version (`public.alembic_version`). The running API compares it with the database every
`metadata.schema_check_s` seconds (default 300; one query of about 50 ms). After a migration it
rebuilds the snapshot (read-only, a few seconds on `rasayu`) and switches to it **without a
restart**: database connections and chat history carry over; questions asked during the rebuild are
answered with the old snapshot. A failed rebuild is logged and retried at the next check. Set
`metadata.schema_auto_rebuild: false` to only log a warning instead.

In the main app's deployment, right after `alembic upgrade head`, also run (immediate update instead
of waiting up to 5 minutes; the command exits 1 when the snapshot is out of date):

```powershell
python -m nl2sql check-schema
```

```powershell
python -m nl2sql build-catalog
```

Run several API copies? Each one checks and rebuilds by itself; they write the same file, which is
replaced in one step, so this is safe.

### Speed (measured 2026-12-10)

Average 13.3 s per question (median 11.4 s): writing the SQL takes 62% (`effort_generate: high`,
kept on purpose for accuracy); the database takes under 0.1 s. What was done to cut the wait:

- `POST /v1/chat/stream` sends one JSON object per line: `step` events as each stage starts, a
  `result` event with the table before the written summary, then `done` with exactly what
  `/v1/chat` returns. The web app shows the real stage and the table about 1.3 s before the summary,
  and falls back to `/v1/chat` when the backend has no stream endpoint. `/v1/chat` is unchanged.
- The summary step runs with `effort_answer: none`: about 1.0 s every time instead of 1.0-3.7 s, same
  wording quality (another model, gpt-5.4-mini, was not faster). `llm.model_by_stage` can still give a
  stage its own model; give it a price under `observability.pricing` so cost stays correct.
- `other_sources` no longer asks for a second SQL attempt because of tables that hold no rows. It
  caused 13 of 18 second attempts in the logs; replayed on 342 logged queries, all 13 pointed only
  at empty tables. A second attempt costs about 10 s.


* **Schema changes**: re-run `build-catalog` (CI or nightly). The fingerprint changes and the SQL
  cache invalidates itself.
* **Improving accuracy without code**: add glossary synonyms for user words that miss, glossary
  `definitions` for phrases whose meaning the business decides (which records "X details" covers), overlay
  descriptions for confusing tables, and verified examples for recurring question shapes. Then re-run
  the evals.
* **Scaling to 1,000+ tables**: indexes are sparse and built in memory in under a second. Turn on
  `retrieval.embeddings` with any `Embedder` to add semantic recall. Raise `candidate_tables` before
  raising `max_context_tables`.
* **Time limit**: `llm.question_timeout_s` (60 s) covers all model calls of one question. Each call
  gets at most the time left (SDK retries only while they fit); the regeneration after a failed
  check is skipped when the first try took longer than the time left (the answer then carries the
  caveat) and runs at `effort_repair` (medium); the summary falls back to plain text. When time runs
  out the user gets a clear message and the usage record has `error_kind: timeout`.
* **Latency/cost levers**: per-stage effort in `settings.yaml`; disable `llm_table_selection` to save
  one call (recall stays high, context gets noisier). The static system prompts are prompt-cached.

* **Database statistics**: the chatbot no longer needs them (`build-catalog` counts tables itself).
  ANALYZE still helps Postgres plan queries faster: the DBA can run `sql/analyze_for_dba.sql`
  (dwc/rac/public; no data changes).

## 8. Open items to confirm with the application team

1. Is `is_active = false` a soft delete everywhere? It is a configurable rule in `settings.yaml`.
2. What do the `dwc` and `rac` modules stand for? Add the meanings to `glossary.yaml` / the overlay.
3. Targets of ambiguous id columns: `rac_visit_recommended_imaging_tests.imaging_test_id`,
   `dwc_baseline_past_medical_history.complications_id`, jsonb id lists (`*_ids`). Add them under
   `relationships:` in the overlay.
4. Which roles may see patient-identifying data (`allow_pii_roles`)?
