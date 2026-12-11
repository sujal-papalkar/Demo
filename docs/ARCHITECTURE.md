# Rasayu NL2SQL Chatbot — Architecture

_Last updated: 2026-12-11. Describes the code on branch `rasayu-db-switch-and-fixes`._

The chatbot answers questions in plain English (or Hinglish) about the data of the Rasayu clinical
application. It turns a question into one read-only PostgreSQL query, runs it, checks the result and
explains it. It never changes data.

```
"How many visits were there in the first quarter of 2025?"
        │
        ▼
SELECT COUNT(*) FROM rac.rac_visit_master v
WHERE v.is_active = true AND v.visit_date >= '2025-01-01' AND v.visit_date < '2025-04-01'
        │
        ▼
"There were 14,010 visits in the first quarter of 2025."  + the table + the SQL + assumptions
```

---

## Contents

1. [System context](#1-system-context)
2. [Components](#2-components)
3. [Life of a question](#3-life-of-a-question)
4. [The catalog (the chatbot's map of the database)](#4-the-catalog)
5. [Finding the right tables (retrieval)](#5-finding-the-right-tables-retrieval)
6. [Writing the SQL (generation)](#6-writing-the-sql-generation)
7. [Safety: read-only, access and personal data](#7-safety-read-only-access-and-personal-data)
8. [Result checks (verification)](#8-result-checks-verification)
9. [Answering and streaming](#9-answering-and-streaming)
10. [Conversation memory and cache](#10-conversation-memory-and-cache)
11. [Logs, usage and cost](#11-logs-usage-and-cost)
12. [Configuration](#12-configuration)
13. [Testing and evaluation](#13-testing-and-evaluation)
14. [Performance](#14-performance)
15. [Operations and deployment](#15-operations-and-deployment)
16. [Design decisions](#16-design-decisions)
17. [Known limitations](#17-known-limitations)
18. [Glossary](#18-glossary)

---

## 1. System context

```mermaid
flowchart LR
    U[Super admin<br/>browser] -->|question| FE[Chatbot frontend<br/>React + Vite :5180]
    FE -->|/api → POST /v1/chat/stream| API[Chatbot API<br/>FastAPI :8000]
    API -->|who am I? session mode| MAIN[Rasayu main app API<br/>Rasayu_BE :5000<br/>GET /api/v1/auth/me]
    API -->|read-only SELECT| DB[(PostgreSQL<br/>database rasayu<br/>schemas dwc, rac, public)]
    API -->|prompts, JSON output| LLM[OpenAI<br/>gpt-6-luna<br/>text-embedding-3-small]
    API --> LOGS[(backend/logs<br/>app, errors, usage)]
    API --> FILES[(backend/data<br/>catalog.json, embeddings)]
```

| System | Role |
|---|---|
| **Chatbot frontend** (`frontend/`) | Chat screen: question box, live progress, result table, SQL, assumptions, PDF export, feedback buttons. |
| **Chatbot API** (`backend/`) | The whole question-to-answer pipeline. Stateless apart from in-memory chat history and SQL cache. |
| **PostgreSQL `rasayu`** | The main application's database (schemas `dwc`, `rac`, `public`). Read only. Since 2026-12-10; before that `rasayu_DB`. |
| **Rasayu main app** (`Rasayu_BE`) | Owns users, roles and logins. In session mode the chatbot asks it who the caller is. It also owns the schema (Alembic migrations). |
| **OpenAI** | Language model for understanding, table choice, SQL and the summary; embeddings for matching words to reference-list names. Anthropic Claude can be used instead (`llm.provider`). |

---

## 2. Components

### 2.1 Backend packages (`backend/nl2sql/`)

| Package | Files | Responsibility |
|---|---|---|
| `api/` | `app.py` | FastAPI app: endpoints, sign-in (gateway / session), role gate, streaming, startup, schema watcher task. |
| `pipeline/` | `orchestrator.py` | The question flow (section 3): stages, retries, time limit, progress events. |
| | `prompts.py` | The four system prompts (rewrite, select, generate, answer) and their JSON output schemas. |
| | `verify.py` | Result checks before and after a query runs (section 8). |
| `catalog/` | `loaders.py` | Reads the live schema from `pg_catalog`, row counts, list values, text samples. |
| | `enrich.py` | Derives table roles, link roles, hidden links, personal/secret columns, labels, descriptions. |
| | `concepts.py` | "Concepts": the same record kept in several tables, relatives' data, how to read attributes. |
| | `store.py` | Build / save / load the catalog; schema signature; `refresh_catalog`. |
| | `watch.py` | Notices migrations and rebuilds the catalog (section 4.5). |
| | `models.py` | `Catalog`, `Table`, `Column`, `ForeignKey` data classes. |
| `retrieval/` | `index.py` | Keyword search (BM25), value index, name index, verified examples. |
| | `embeddings.py` | Optional meaning-based search (reference-list names, table text). |
| | `graph.py` | Weighted join graph and the Steiner-tree search that connects tables. |
| | `retriever.py` | Question → candidate tables → the schema shown to the model. |
| | `text.py` | Tokenizer, stemmer, glossary. |
| `safety/` | `validator.py` | Parses the SQL and enforces every rule (section 7). |
| | `policy.py` | `UserContext`: user id, roles, clinic / hospital scope. |
| `execution/` | `executor.py` | Connection pool, read-only transactions, timeouts, cost guard. |
| `llm/` | `openai_client.py`, `anthropic_client.py`, `base.py` | Model clients with strict JSON output, per-stage effort and model, usage counting; `FakeLLM` for tests. |
| `memory/` | `store.py` | Chat history per session and the SQL cache (in memory). |
| `evaluation/` | `runner.py`, `harvest.py`, `examples_review.py` | Test-set runner, test drafts from real usage, few-shot examples from thumbs-up. |
| | `observability.py` | Log files, usage records, cost. |
| | `config.py`, `factory.py`, `__main__.py` | Settings, wiring, command line. |

### 2.2 Frontend (`frontend/src/`)

| File | Role |
|---|---|
| `App.tsx` | Conversations, sending questions, progress messages (`STEP_LABELS`), early table. |
| `api.ts` | `chatStream()` reads the NDJSON stream; falls back to `POST /v1/chat` if streaming is unavailable. |
| `components/AssistantMessage.tsx` | Answer text, assumptions, warnings, table, SQL, "Writing the summary…". |
| `components/ResultTable.tsx`, `SqlBlock.tsx`, `pdf.ts` | Result table, SQL view, PDF export. |
| `components/DevIdentityDialog.tsx` | Development only: choose the user id / roles sent in gateway mode. |
| `vite.config.ts` | Dev server on port 5180; proxies `/api` to the API and adds the gateway token. |

### 2.3 Command line (`python -m nl2sql …`)

| Command | Use |
|---|---|
| `serve --port 8000` | Run the API. |
| `build-catalog` | Rebuild `data/catalog.json` and `config/concepts.generated.yaml` from the live database. |
| `check-schema` | Exit 1 when the database schema changed since the catalog was built. |
| `ask "…"`, `chat`, `inspect "…"` | Ask from the terminal; `inspect` shows the tables and schema text chosen for a question. |
| `eval gold-check / retrieval / e2e / harvest / promote / compare` | Testing (section 13). |
| `examples review / approve` | Turn thumbs-up answers into verified examples. |
| `usage` | Summarise tokens, cost and latency from the usage logs. |

---

## 3. Life of a question

### 3.1 Overview

```mermaid
sequenceDiagram
    participant FE as Frontend
    participant API as API (app.py)
    participant P as Pipeline (orchestrator)
    participant R as Retriever
    participant L as LLM
    participant V as Validator
    participant DB as PostgreSQL

    FE->>API: POST /v1/chat/stream {question, session_id}
    API->>API: who is the caller? role allowed? (403 if not)
    API->>P: ask(question, user, session)
    P->>L: 1. rewrite + understand (effort low)
    P->>P: SQL cache hit? → skip to execute
    P->>R: 2. candidate tables (keyword, values, names, concepts, examples)
    P->>L: 3. select tables (effort low)
    P->>R: 4. connect + prune → schema context
    P->>L: 5. generate SQL (effort high)
    P->>V: 6. validate + rewrite (clinic filter, LIMIT)
    P->>P: 7. checks before running (joins, shape, labels…)
    P->>DB: 8. EXPLAIN cost check + run in READ ONLY transaction
    P->>DB: 9. result checks (read-only probes)
    Note over P,L: a failed step → one more try with the problem as feedback
    API-->>FE: {"type":"result"} table first
    P->>L: 10. summary (effort none)
    API-->>FE: {"type":"done"} full answer
```

Each question uses **3–4 model calls** normally, **at most 6** (`llm.max_llm_calls`), and must finish
within **60 s** (`llm.question_timeout_s`); a stage that would run past the limit is skipped with a
clear message.

### 3.2 Step by step

| # | Stage (`timings_ms` key) | What happens | Model call |
|---|---|---|---|
| 1 | `rewrite` | A follow-up ("and how many of them…") becomes a standalone question using the chat history. The same call returns the **intent** (count / list / …), the **requested output** and **database words** for the user's words ("BP patients" → hypertension, "sugar" → diabetes mellitus). | yes, low effort |
| 2 | cache | Normalised question + caller scope + catalog version → previously validated SQL. A hit skips to step 8. | no |
| 3 | `retrieve` | About 30 candidate tables (section 5). ~15–500 ms. | no (embeddings only) |
| 4 | `select` | The model picks the tables it needs from the candidates only. | yes, low effort |
| 5 | `retrieve` | Sibling tables added, tables connected through the join graph, columns pruned → about 1.8–3.5 k tokens of schema. | no |
| 6 | `generate` | One SQL query in strict JSON: `ok` + SQL + assumptions, or `clarify` + question + options, or `unanswerable` + reason. | yes, **high** effort |
| 7 | `validate` | Parse and check every rule; add the clinic filter and LIMIT (section 7). Checks that need no data (section 8.1). | no |
| 8 | `execute` | `EXPLAIN` cost guard, then run in a read-only transaction with timeouts. | no |
| 9 | `verify` | Result checks with a few read-only counts (section 8.2). | no |
| 10 | `answer` | Scalars and empty results are answered without a model; otherwise a 1–4 sentence summary. | yes, effort none |

**Retries.** A validation error, a database error or a failed check gives the model the problem
(and, where useful, extra tables) and asks again: at most 2 repairs (`security.max_repair_attempts`)
and one check-driven regeneration per question. If a check still fires after that, the answer is
returned with a caveat in `warnings`.

**Statuses.** `ok`, `clarify` (with up to 4 options; a reply such as "the first one" is read as the
answer), `unanswerable` (the data cannot answer it), `error`.

### 3.3 The response

`ChatResponse` (`orchestrator.py`), returned by `/v1/chat` and as the `done` event:

| Field | Meaning |
|---|---|
| `status`, `answer` | Outcome and the written answer. |
| `question`, `standalone_question`, `is_followup` | What was asked and how it was understood. |
| `sql`, `columns`, `rows`, `row_count`, `truncated` | The query and its result (max 1,000 rows). |
| `assumptions`, `warnings` | Interpretations the model made; caveats from checks and data quality. |
| `clarifying_question`, `options` | For `clarify`. |
| `tables`, `checks`, `attempts`, `cached`, `understood` | Diagnostics. |
| `timings_ms`, `usage`, `request_id` | Time per stage, tokens and cost, id for the logs. |

---

## 4. The catalog

### 4.1 What it is and why

The catalog (`backend/data/catalog.json`) is a saved description of the database: all 487 tables,
their columns and types, how they link, what kind of table each one is, which are empty, the names
stored in reference lists, and which columns hold personal data or secrets. It is built once from the
live database and loaded at startup.

It is used to:

1. find the tables that matter for a question (out of 487);
2. send the model only those tables — faster, cheaper, more accurate;
3. give the model the exact join conditions;
4. match the user's words to stored values ("lying on their back" → `Supine`);
5. check every query: only real tables and columns, no secret columns, personal data only for
   allowed roles, clinic filter added;
6. run the result checks ("this table is empty; the data is in that one").

Building it takes many database queries (seconds), which is why it is saved and not rebuilt per
question.

### 4.2 How it is built (`build-catalog`)

```
live database ──► loaders.load_postgres        tables, columns, types, PKs, FKs, comments, row estimates
              ──► store._scope                 drop views (unless metadata.include_views)
              ──► enrich.enrich                derived metadata (below)
              ──► loaders.load_lookup_values   names stored in reference lists
              ──► loaders.load_row_counts      exact counts where Postgres has no statistics
              ──► loaders.load_text_samples    frequent values of short text columns
              ──► schema signature             (section 4.5)
              ──► data/catalog.json            written in one step (temp file + rename)
              ──► concepts.build_concepts      config/concepts.generated.yaml
```

Enrichment (`enrich.py`), all from structure — no table names in code:

| Step | Result |
|---|---|
| System tables (`alembic_version`, `*_audit`, `chatbot_*`, …) and excluded schemas | role `system`: never shown or queried |
| Column sensitivity from name patterns | `secret` (passwords, tokens: never usable) or `pii` (names, phone, address…: shown only to allowed roles) |
| Reference lists and their label column | role `lookup` (299 tables), `label_column` (e.g. `name`) |
| Link roles from how often a column appears | `tenant` (clinic/hospital), `audit` (created_by…), `lookup`, `entity` (visit → patient), `self` |
| Targets of tenant/audit links | role `hub` (clinic, hospital, user) |
| Hidden links | `marital_status_id` → `marital_status_master`; `symptom_ids int[]` → `symptom_master` (list of ids) |
| Bridges, descriptions, curated overlay | `config/catalog_overlay.yaml` can fix roles, add descriptions, synonyms, links |

Current catalog (`rasayu`, 2026-12-10): 487 tables — 299 lookup, 171 fact, 9 bridge, 3 hub, 5 system;
215 hold no rows. Links: 897 tenant, 454 audit, 486 lookup, 278 entity, 3 self; 69 inferred.

### 4.3 Concepts (`catalog/concepts.py`)

Business meaning that spans tables, generated into `config/concepts.generated.yaml` and editable in
`config/concepts.yaml` (which wins by name):

- **family** — the same record kept in several tables, per module and stage (for example
  comorbidities in `dwc_baseline_*`, `rac_baseline_*`, `rac_visit_*`). A question about the record
  reads all of them, limited to the module or stage it names.
- **relative** — tables and lists about a relative's data (family history), kept apart from the
  patient's own records.
- **attribute** — how to read an attribute as one SQL snippet (patient name, age, city, gender),
  with a variant that avoids personal columns for users who may not see them.

### 4.4 Reference data around the catalog

| File | Content |
|---|---|
| `config/glossary.yaml` | Abbreviations (`bp`, `anc`, `lmp`…), Ayurveda vocabulary (sleep → *nidra*), and definitions of business phrases. |
| `config/examples.yaml` | Verified question → SQL pairs used as few-shot examples (validated at load). |
| `config/catalog_overlay.yaml` | Curated corrections applied on every load (no rebuild needed). |
| `config/settings.yaml` → `metadata.business_rules` | Rules every query follows: soft-deleted rows (`is_active`), what a visit is, age, names, list vs count, places. |

### 4.5 Staying in step with migrations (`catalog/watch.py`)

The main app changes its schema with Alembic migrations. The catalog stores a **schema signature**:
a hash of every column and type, every foreign key, and the migration version in
`public.alembic_version`.

```
every metadata.schema_check_s (300 s), in the API process:
   live signature (one query, ~50 ms) == catalog signature ?  ── yes ──► nothing
                                                              ── no  ──► rebuild catalog (read-only, ~5 s on rasayu)
                                                                         ──► build a new pipeline, keep DB pool,
                                                                             LLM client, chat history, SQL cache
                                                                         ──► switch to it (no restart)
```

- Questions asked during a rebuild use the old catalog.
- A failed rebuild is logged and retried at the next check; the old catalog stays in use.
- `metadata.schema_auto_rebuild: false` only logs a warning.
- Deployment can run `python -m nl2sql build-catalog` right after `alembic upgrade head` for an
  immediate update; `check-schema` tells whether it is needed.
- The signature is taken before the build, so a migration that lands during a build triggers
  another one.

Not covered: new rows in reference lists added through the app's screens without a migration (for
example a new symptom name). They are found at the next rebuild (section 17).

---

## 5. Finding the right tables (retrieval)

`retrieval/retriever.py`. The goal: a **small, connected, sufficient** schema.

### 5.1 Candidates (about 30)

Several searches run in parallel (`retrieval.parallel_search`) and are combined with reciprocal-rank
fusion:

| Search | Finds |
|---|---|
| Table BM25 / column BM25 | Tables and columns whose names and descriptions share words with the question (with glossary expansion and stemming). |
| Value index | Stored values the question names ("Supine", "Pune", "Vata") and the tables that record them. Words that name tables or columns ("visits", "diagnosis") are matched only exactly. |
| Semantic values (`retrieval.semantic_values`) | Reference-list names close in meaning ("cardiac problem" → a cardiology label). Only list names are embedded, never patient data. |
| Name index | Patient and staff names in the question (kept in memory only, never logged), refreshed on a timer. |
| Concepts | Tables of the concept families the question names. |
| Verified examples | Tables used by similar verified questions. |
| Database words | Each word from the understand step ("hypertension") searched on its own. |
| Table embeddings, rerank | Optional (`retrieval.embeddings`, `rerank`), off: measured no gain. |

### 5.2 Selection and expansion

The model picks the needed tables from the candidates (`SELECT_SYSTEM`), seeing a short description
of each, the database words, and which tables hold no rows. Then:

- **siblings** of each picked family member are added (same record in another module/stage);
- **attribute tables** are added (the address table for "lives in");
- **lists the question names** are added (the clinic list for "DWC").

### 5.3 Connecting tables (`retrieval/graph.py`)

All links form a weighted graph. A priority-ordered Steiner-tree search adds the bridge tables needed
to connect the chosen ones:

| Rule | Why |
|---|---|
| Business links (visit → patient, record → list) cost 1; clinic/hospital links 6; created_by-type links 12 | Otherwise everything would join through the clinic or user table: valid SQL, wrong meaning. |
| Passing through a hub costs +8, a list +4, an empty table +3 | Hubs and lists are end points; an empty table returns nothing. |
| A list is never a bridge between two record tables | Two exam tables that share a "site" list are not related. |
| A clinic/hospital link is used directly only when that hub is wanted | "per clinic" joins the record's own clinic column. |
| When the clinic table is needed, every shown table's own clinic column is listed | So the model can filter any of them by clinic. |

### 5.4 Pruning

At most 14 tables (`retrieval.max_context_tables`) and 25 columns per table
(`max_columns_per_table`). Join columns, labels and columns the question names are always kept;
audit columns are hidden unless asked about; secret columns are never shown. The schema text
includes the exact join conditions, other available joins, the lists' labels with example values,
concepts, glossary terms and up to a few verified examples.

---

## 6. Writing the SQL (generation)

`pipeline/prompts.py`. System prompts are static (cache-friendly); the question-specific part goes
in the user message.

| Prompt | Output (strict JSON schema) |
|---|---|
| `REWRITE_SYSTEM` | standalone question, is_followup, intent, requested output, search terms |
| `SELECT_SYSTEM` | table list, ambiguity |
| `GENERATE_SYSTEM` | status (ok / clarify / unanswerable), SQL, assumptions, clarifying question, options, explanation |
| `ANSWER_SYSTEM` | answer text (1–4 sentences) |

The generate prompt carries the general rules: soft-deleted rows, labels instead of ids, "how many"
means one number, lists without "how many", category and blood-pressure words, empty tables, names
matched with `ILIKE`, places, timelines with `UNION ALL`, and the business rules from settings.

Model settings (`settings.yaml` → `llm`): `gpt-6-luna`; effort per stage — rewrite low, select low,
generate **high**, repair medium, answer none. `llm.model_by_stage` can give a stage another model.
The OpenAI client uses the Responses API with `store=false` and automatic prompt caching.

---

## 7. Safety: read-only, access and personal data

### 7.1 Read-only in three layers

Any one layer alone stops a write.

1. **Prompt** — the model is told to write one read-only query.
2. **Validator** (`safety/validator.py`), on the parsed SQL (never text matching):
   - exactly one statement; only `SELECT`, `WITH … SELECT`, `UNION`/`INTERSECT`/`EXCEPT`;
   - no `INTO`, no `FOR UPDATE`, no data-changing `WITH`;
   - no dangerous functions (`pg_sleep`, file access, `dblink`, `set_config`, `pg_terminate_backend`…);
   - only tables of the catalog, in allowed schemas, not system tables;
   - every column must exist (catches invented columns before the database sees them).

   Tested for the super admin: INSERT, UPDATE, DELETE, TRUNCATE, DROP, CREATE, ALTER, GRANT, COPY,
   a delete inside `WITH`, `FOR UPDATE`, `set_config` and a second stacked statement are all refused.
3. **Database** (`execution/executor.py`): every query runs in a `READ ONLY` transaction with
   `statement_timeout` (15 s), `lock_timeout` (2 s) and an idle timeout, after an `EXPLAIN` cost check
   (`security.max_explain_cost`). `sql/readonly_role.sql` creates a SELECT-only database user;
   **it is not in use yet** (section 17).

Plus: `LIMIT` on the outer query (max 1,000 rows) and a cap on the rows fetched.

### 7.2 Who may use the chatbot

The API finds out who the caller is (`api/app.py`), never from the question:

| Mode (`auth.mode`) | How |
|---|---|
| `gateway` (current, development) | A gateway (or the dev proxy) sends `X-Gateway-Token` plus `X-User-Id`, `X-User-Roles`, `X-Clinic-Ids`, `X-Hospital-Ids`. Wrong token → 401. |
| `session` (prepared for production) | The browser's own login cookie / `Authorization` header is forwarded to the main app's `GET /api/v1/auth/me`; the returned user id, roles, hospital and clinics are used (cached 60 s). `X-User-*` headers are ignored. |

Main-app roles become chatbot roles through `auth.role_map`; **a role not in the map gives no
chatbot role**. Current decision (2026-12-10):

```yaml
role_map:
  SUPER_ADMIN: [admin, pii_viewer]   # the only role: any question, every clinic, personal data
allowed_roles: [admin]               # everyone else: 403 "your role cannot use the chatbot"
```

`GET /v1/me` returns the caller's id, roles, clinics, `can_see_pii` and `can_use`.

### 7.3 Clinic scope

`UserContext.clinic_ids` / `hospital_ids`: `None` = all; empty = none (fail closed when no scope is
given and the user is not admin). For scoped users the validator adds a clinic/hospital filter to
every scoped table in the query (`FROM` → `WHERE`, `JOIN` → `ON`; `security.tenant_filter_scope`). In
session mode a user mapped to `admin` sees every clinic.

### 7.4 Personal data

Columns tagged `pii` can be selected only by roles in `security.allow_pii_roles`
(`pii_viewer`, `admin`); others may filter on them but not see them, and concept snippets switch to
non-personal variants. Columns tagged `secret` can never be used. Result rows are never logged.
Note: the question, the schema text and up to 30 result rows (for the summary) are sent to the model
provider (section 17).

---

## 8. Result checks (verification)

`pipeline/verify.py`. Cheap rules, no model call. A failed check triggers **one** regeneration with
the problem described and, where useful, the right tables added; if it still fails, a caveat is
added to `warnings`. Nothing is specific to a question.

### 8.1 Before the query runs (no data needed)

| Check | Catches |
|---|---|
| `unknown_join` | a join condition no relationship supports |
| `text_equality` | typed text (names, places) compared with `=` instead of `ILIKE '%…%'` |
| `hidden_filter` | a list filtered on two values of a field that does not show the field |
| `intent_mismatch` | a count question answered with rows, or a list question with one number |
| `grouped_count` | one number per group without saying which group |
| `id_without_label` | ids shown instead of names (suggests the `*_name` column) |

### 8.2 After the query runs (read-only probes)

| Check | Catches |
|---|---|
| `other_sources` | the question's term is recorded in more tables than the query read (ignores empty tables) |
| `module_values` | "RAC visits": a module name that is also a stored clinic name must be a filter when the table holds other clinics' rows |
| `unused_values` | a stored value the question names but the query ignores |
| `fan_out` | `COUNT` inflated by a joined child table |
| `impossible_count` | a count larger than the table it counts |
| `missing_names` | names asked for but not in the result |
| `empty_result` (0 rows **or a count of 0**) | filter values that are not stored (with similar stored values); a table read that holds no rows → tables with data that keep the same kind of record; a filter on a column empty for >95% of rows; the search word found in notes/remarks of related tables |
| `unanswerable_with_matches`, `unanswerable_text_leads` | the model gave up although the question's words match stored values or appear in notes |

When an empty answer is genuine, `explain_empty` says which step left no rows, in plain words.

---

## 9. Answering and streaming

### 9.1 Endpoints

| Endpoint | Use |
|---|---|
| `POST /v1/chat` | `{question, session_id}` → full `ChatResponse`. |
| `POST /v1/chat/stream` | Same answer, sent as it is made (NDJSON). |
| `POST /v1/feedback` | Thumbs up/down + comment, joined to the request id. |
| `DELETE /v1/sessions/{id}` | Forget a conversation. |
| `GET /v1/me` | Who the API thinks the caller is. |
| `GET /health` | `ok`, catalog version, table count, whether queries run. |

### 9.2 The stream

```
{"type": "step",   "step": "rewrite"}      ← each stage as it starts (progress text in the UI)
{"type": "step",   "step": "generate"}
{"type": "result", "data": {...}}          ← table ready, answer still empty (shown at once)
{"type": "done",   "data": {...}}          ← identical to /v1/chat
{"type": "error",  "message": "..."}       ← instead of done, on failure
```

Built on an asyncio queue fed from the pipeline thread; headers `Cache-Control: no-cache`,
`X-Accel-Buffering: no`. The frontend shows "Understanding the question…", "Writing the query…",
then the table, then "Writing the summary…", then the answer. If the stream endpoint is missing it
falls back to `/v1/chat`.

### 9.3 The written answer

- 0 rows → "No matching records were found." plus the reason from `explain_empty`.
- 1 row × 1 column → `column: value`, no model call.
- Otherwise → the model summarises up to 30 rows in 1–4 sentences; very wide results or no time left
  → a plain-text summary without a model.
- Data-quality notes: truncated results, columns mostly empty, duplicate rows.

---

## 10. Conversation memory and cache

`memory/store.py`, in process memory, thread-safe, bounded:

| Store | Content | Limits |
|---|---|---|
| `SessionStore` | Per session: question, standalone question, SQL, tables, columns, first 6 result rows as text, status, clarifying question/options | 10 turns, 1 h, 10,000 sessions |
| `QueryCache` | Validated SQL (never rows) for standalone questions; key = normalised question + caller scope + catalog version | 5,000 entries, 24 h |

Sessions are keyed `user_id:session_id`, so users never see each other's history. Both are lost on
restart and not shared between API copies (section 17); the interface allows a Redis/Postgres store.

---

## 11. Logs, usage and cost

`observability.py`, in `backend/logs/`:

| File | Content |
|---|---|
| `app.log` | everything at `INFO` and above (rotated, 10 × 10 MB) |
| `errors.log` | warnings and errors |
| `usage-YYYY-MM.jsonl` | one line per question: user, roles, scope, question, standalone question, SQL, status, checks, attempts, tables, row count, tokens per stage, cost, latency per stage, model(s), error kind. **Never result rows.** |
| `feedback-YYYY-MM.jsonl` | feedback, joined by request id |

`observability.log_questions` / `log_sql` can turn off logging of question text and SQL. Cost is
computed per model from `observability.pricing`; a model without a price logs a warning.
`python -m nl2sql usage --days 7 --by day` summarises; `--csv` exports.

Typical cost: about **$0.0015 per question**.

---

## 12. Configuration

`backend/config/settings.yaml`; any key can be overridden by environment variable
`NL2SQL_<SECTION>__<KEY>` (for example `NL2SQL_AUTH__MODE=session`). Secrets live in `backend/.env`
(git-ignored): `OPENAI_API_KEY`, `NL2SQL_DATABASE__DSN`, `NL2SQL_GATEWAY_TOKEN`.

| Section | Main keys |
|---|---|
| `database` | `schemas` [dwc, rac, public], `default_search_path`, pool size |
| `llm` | `provider`, `model`, `model_by_stage`, effort per stage, `question_timeout_s` 60, `max_llm_calls` 6 |
| `metadata` | catalog/glossary/overlay/examples paths, `schema_check_s` 300, `schema_auto_rebuild`, system table patterns, personal/secret column patterns, `business_rules` |
| `retrieval` | `candidate_tables` 30, `max_context_tables` 14, `max_columns_per_table` 25, `semantic_values`, `embeddings`, `parallel_search`, name index |
| `verify` | on/off, thresholds, note-column patterns for the notes probe |
| `concepts`, `understand`, `feedback` | on/off and their words |
| `security` | `max_rows` 1000, `statement_timeout_ms` 15000, `max_explain_cost`, `max_repair_attempts` 2, `tenant_filter_scope`, `allow_pii_roles` |
| `auth` | `mode`, `session_url`, `role_map`, `allowed_roles`, `cache_seconds` |
| `api` | `cors_origins`, `expose_sql` |
| `observability` | log folder, level, rotation, usage tracking, question/SQL logging, prices |

Frontend: `frontend/.env.local` (git-ignored) holds `NL2SQL_GATEWAY_TOKEN` for the dev proxy;
`VITE_API_CREDENTIALS=include` when the API is on another origin in session mode.

---

## 13. Testing and evaluation

| Layer | How | Cost |
|---|---|---|
| Unit and API tests | `python -m pytest -q` — 164 tests: validator, pipeline with a fake model, checks, joins, sign-in, streaming, schema watcher | free |
| Gold check | `eval gold-check --golden FILE`: every expected SQL is valid and runs | free |
| Table finding | `eval retrieval --golden FILE`: are the needed tables in the schema shown to the model | free |
| End to end | `eval e2e --golden FILE`: ask every question, compare results with the expected SQL | ~$0.15 per 100 |
| Compare | `eval compare`: two reports side by side | free |

Grading: same row count; every expected column must match a returned column (numbers rounded to 4
decimals); cases without expected SQL are graded on status (ok / clarify / unanswerable / refuse).

Test sets (`backend/eval/`):

| File | Content |
|---|---|
| `golden_100.yaml` | original set (on `rasayu_DB`) |
| `golden_new_100.yaml`, `golden_meaning.yaml` | new questions and meaning tests (on `rasayu_DB`) |
| `golden_rasayu_100.yaml` | the set for `rasayu`: questions about data that exists there; 12 "no records" tests; person questions by patient id |

Real usage feeds the tests: `eval harvest` drafts test cases from the usage log; `examples review /
approve` turns thumbs-up answers into verified examples.

---

## 14. Performance

Measured 2026-12-10 on `rasayu`:

| Measure | Value |
|---|---|
| Accuracy, `golden_rasayu_100` | 91/100 first run; all failed and affected questions pass after the fixes (full re-run pending) |
| Table finding (all needed tables shown) | 87% (`golden_rasayu_100`), 82% (`golden_100`) |
| Latency | average 11.4 s, median 9.2 s, slowest 10% 20.2 s; table shown before the summary |
| Where the time goes | SQL generation about 60%; select ~2 s; rewrite ~1.4 s; summary ~1 s; database < 0.1 s |
| Model calls | 3 (44%), 4 (48%), 5 (8%) per question |
| Cost | ≈ $0.0015 per question |
| Catalog rebuild | ~5 s; schema check ~50 ms |

---

## 15. Operations and deployment

### 15.1 Running locally

```powershell
cd backend
.\.venv\Scripts\python.exe -m nl2sql serve --port 8000
```

```powershell
cd frontend
npm run dev
```

The frontend runs on http://localhost:5180 and proxies `/api` to the API. Restart the API after
changing `.env` or code (settings and the catalog are read at startup; the catalog also refreshes by
itself after a migration).

### 15.2 Production checklist

1. Database user from `sql/readonly_role.sql` in `NL2SQL_DATABASE__DSN` (not `postgres`).
2. `NL2SQL_AUTH__MODE=session`, `NL2SQL_AUTH__SESSION_URL=https://<main app>/api/v1/auth/me`; serve
   the chatbot API on the same host as the main app API so the login cookie is sent; remove the
   gateway token from the frontend.
3. HTTPS and a process manager; `GET /health` for monitoring.
4. After `alembic upgrade head`: `python -m nl2sql build-catalog` (or rely on the 5-minute check).
5. Watch `logs/errors.log` and `python -m nl2sql usage`.

---

## 16. Design decisions

| Decision | Reason |
|---|---|
| **No table or column names in code** | Everything is derived from the schema; domain knowledge lives in config files. The system keeps working when the schema changes. |
| **Fixes are general, never per question** | Test questions are not reused as rules; each failure is traced to a cause that affects a class of questions. |
| **Saved catalog + automatic refresh** | Fast questions (no schema reading per question) while staying in step with migrations. |
| **Model picks tables from a short list** | 487 tables do not fit in a prompt; keyword/value search narrows to ~30, the model chooses, the graph connects. |
| **Join graph with weights** | Clinic and user tables link to almost everything; without weights joins would be valid but meaningless. |
| **Rule-based result checks** | Cheap, explainable, no extra model call unless a problem is found; one regeneration only. |
| **Three read-only layers** | A bug in one layer must not allow a write. |
| **Fail closed** | Unknown role → no role; no scope and not admin → no data; unmapped main-app role cannot pass as a chatbot role. |
| **Strict JSON from the model** | No parsing of free text; statuses `clarify` and `unanswerable` are first-class answers. |
| **Streaming** | The table appears ~1–2 s before the summary; progress shows during the ~9 s. |

---

## 17. Known limitations

| Area | Limitation | Plan |
|---|---|---|
| Database login | The API still connects as `postgres`. | DBA runs `sql/readonly_role.sql`; switch the DSN. |
| Data sent to the model | Question, schema text, list values and up to 30 result rows (names included for the super admin) go to OpenAI. | Legal approval for health data, or summaries without rows. |
| Logs | Questions and SQL (which can contain patient names) are stored in plain text with no deletion. | Redaction, retention period, access control (`log_questions` / `log_sql` can be turned off). |
| Deployment | No container, CI, HTTPS setup or process manager yet. | DevOps. |
| Memory | Chat history and SQL cache are per process: lost on restart, not shared between copies. | Redis/Postgres store behind the same interface. |
| Limits | No per-user question limit or daily spending cap. | Add both. |
| Reference lists | New list values added without a migration are seen only at the next rebuild. | Add list row counts to the schema signature. |
| Test data | `rasayu` holds generated load-test data (no diagnoses, medicines, certificates). | Validate on a copy of real data. |
| Speed | Median 9 s, slowest 10% about 20 s; SQL generation dominates. | Smaller model for simple questions, more caching. |
| Sign-in | Session mode prepared and unit-tested, not yet tested against the running main app. | Test once the main app API is up. |

---

## 18. Glossary

| Term | Meaning |
|---|---|
| **Catalog** | The saved description of the database (`data/catalog.json`). |
| **Lookup / list table** | A reference list (symptoms, procedures, positions) with ids and names. |
| **Fact / record table** | Rows about patients, visits, exams. |
| **Hub** | A table almost everything links to (clinic, hospital, user). |
| **Tenant scope** | The clinics / hospitals a user may see. |
| **Concept family** | The same record kept in several tables (per module or stage). |
| **Module** | `dwc` or `rac` (database schemas); `public` holds shared tables and lists. |
| **Stage** | `baseline` or `visit` records of a module. |
| **Schema signature** | Hash of columns, links and migration version, used to notice migrations. |
| **PII** | Personal data (names, phone, address…), shown only to allowed roles. |
| **Gateway / session mode** | How the API learns who the caller is (trusted headers / the main app's login). |
