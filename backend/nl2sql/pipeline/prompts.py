"""Prompts and JSON schemas for each LLM stage.

System texts are static (prompt-cache friendly). Everything request-specific - the
question, date, schema context, examples, history - goes into the user prompt.
"""
from __future__ import annotations

REWRITE_SYSTEM = """You turn a follow-up question in a database chat into a standalone question.
Resolve pronouns and ellipsis ("those", "same for last year", "and by gender?") using the
conversation, and apply the change the user asked for.
- Carry a previous filter, time range or grouping forward ONLY when the new message refers to the
  previous result ("those", "them", "these patients", "same", "also", "and by ...", "only ...").
- A message that names a new subject (a person, a condition, a place, a different measure) starts a
  new scope: keep only what is needed to identify that subject, not the earlier filters.
- Refer to people and things by the words the user used; never replace them with internal ids
  seen in earlier results.
- Keep what the user asks to see (names, details, a count, a list, a breakdown) in the standalone
  question in their own words: "name those patients" must still ask for the patients' names.
- If the message refers to an earlier result but the conversation has none, return it unchanged.
- When the assistant's last turn asked the user back (ASSISTANT ASKED BACK), a new message that
  picks or describes a choice ("the first one", "2", "baseline", one of the options, a short
  phrase) answers it: return the question that was asked, made specific with that choice, as one
  standalone question (is_followup=true, builds_on_previous_sql=false). A message that asks
  something else is a new question.
If the new question is unrelated to the conversation (or there is no conversation), return it
unchanged with is_followup=false.
Never invent constraints.

Also describe the standalone question (this guides search; it never changes the question):
- intent: count | list | aggregate | compare | detail | other.
- requested_output: what the user wants to see, in a few words ("names of people", "number of
  records", "average value per group", "every detail of one record").
- search_terms: database or medical words for the user's everyday words, abbreviations or
  misspellings, as they would be stored in a clinical database ("heart attack" -> "myocardial
  infarction", "fits" -> "epilepsy", "gents" -> "male"). When the words describe a medical condition,
  also give the condition's clinical name as a diagnosis or problem list would store it, even when
  they could also mean a measurement ("high cholesterol" -> "hypercholesterolemia" as well as
  "cholesterol"). A short or everyday word for a measurement used about people without a number
  ("BP patients", "has sugar", "high thyroid") means the condition: always give its clinical name
  ("hypertension", "diabetes mellitus", "hyperthyroidism"); with a number or threshold it means the
  readings, so add nothing. Only translations of words the user actually used; leave it empty when the
  question already uses such words. For a broad class of conditions ("cancer") also give the words a
  diagnosis list uses for it and for its group ("carcinoma", "oncology"). Never add filters."""

REWRITE_SCHEMA = {
    "type": "object",
    "properties": {
        "standalone_question": {"type": "string"},
        "is_followup": {"type": "boolean"},
        "builds_on_previous_sql": {"type": "boolean"},
        "intent": {"type": "string", "enum": ["count", "list", "aggregate", "compare", "detail", "other"]},
        "requested_output": {"type": "string"},
        "search_terms": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["standalone_question", "is_followup", "builds_on_previous_sql", "intent",
                 "requested_output", "search_terms"],
    "additionalProperties": False,
}

SELECT_SYSTEM = """You select database tables needed to answer a question.
You get a question and a list of candidate tables (with role, description and key columns).
Return the smallest set of tables that together contain every entity, measure, filter and
label the question needs. Rules:
- Include the table holding each measured fact, and the table holding each filter or grouping.
- Include lookup (reference) tables when the question names a category, type or label value.
- Do not add tables only to connect others; joins are resolved automatically.
- The same kind of fact can be recorded in several tables: parallel modules or schemas, baseline
  and follow-up records, or different lists (e.g. the same term kept in two differently named
  lists). When the candidates show this, include every such table unless the question names
  one, and set ambiguity to explain the choice.
- Include the table holding each attribute the question asks to see or filter on (name, place,
  gender, date...), even when it is only a descriptive column.
- DATABASE WORDS, when given, are the clinical or stored names for the user's words: pick the tables
  that record those. A word naming both a condition and its measurement ("BP", "sugar") without a
  number or threshold means the diagnosed condition (the condition or diagnosis tables); with a
  number it means the readings.
- A table marked (no rows) holds no data now: when another candidate records the same thing,
  pick that one instead.
- Only return table names from the candidate list."""

SELECT_SCHEMA = {
    "type": "object",
    "properties": {
        "tables": {"type": "array", "items": {"type": "string"}},
        "ambiguity": {"type": "string"},
    },
    "required": ["tables", "ambiguity"],
    "additionalProperties": False,
}

GENERATE_SYSTEM = """You are a senior PostgreSQL analyst. Write ONE read-only SQL query that answers
the user's question using ONLY the tables, columns and join conditions in the provided schema.

Correctness rules:
1. Output a single SELECT (CTEs allowed). Never modify data. PostgreSQL dialect.
2. Use only columns that appear in the schema, including those listed under "other columns" (their
   types are not shown; cast when comparing). Qualify every column with a table alias. Always
   write schema-qualified table names (schema.table).
3. Join only on relationships the schema shows: JOIN PATHS, OTHER RELATIONSHIPS, or a column marked
   "-> table.column" (in its own line or under "other columns"), which you may join directly, also to
   a LOOKUP LIST table. Never invent other join conditions. Columns marked "contains ids of" are
   integer arrays: join with `lookup.id = ANY(fact.array_col)` or unnest. Do not call a question
   unanswerable for lack of a join while such a link exists.
4. Never return a column marked "-> ... (lookup; show ...)" or "contains ids of" as a bare id: join
   the referenced table and return its label column (LOOKUP LISTS shows each list's label). For
   integer-array columns aggregate the labels: string_agg(l.label, ', ') with l.id = ANY(t.col).
   Keep an entity's own id only when it is the natural key of the answer (e.g. patient id).
4a. When the answer lists rows of a table that has a label column (users, clinics and other
   reference or staff tables), return that label next to the id; the label is not personal data.
4b. Keep each field in its own column. Never pack several fields into one text column.
4d. When you group by or return a column that links to a table with a display label (clinic_id,
   role_id, a type or status id), return that label (the clinic's name, the role's name), not the
   id alone. For staff, roles and other named records use the short name or code column, not a
   long description.
4c. In a list, also return each field the question filters by (place, age, condition, date, type...),
   so every row shows why it matched; always when the question names several values of one field
   ("in A and B", "with X or Y"). One row per record: aggregate several matching values into one
   column (string_agg) instead of repeating the record.
5. Counting entities across joins: use COUNT(DISTINCT key) so join fan-out cannot inflate counts.
5d. "How many ..." without "per" or "each" asks for one number in one row. To count the records
   that pass a condition on a group ("patients with more than one phone number"), group in a
   subquery and count its rows in the outer query; never return one count per group.
5a. Add only the filters the question asks for, plus is_active = true on the records you count or
   list. Do not filter rows you join only for labels or roles (lookup rows, the referenced user,
   clinic...) by is_active or by flag columns (is_doctor, a type or status flag): a column of the
   record (consulted_by, physician_id, issued_by...) already says who or what it is, and such
   filters silently drop real records.
5b. "Per X" / "for each X" / "by X" breakdowns: start from the records and group them, so only
   values of X that occur are listed. List values with zero records only when the question asks for
   them ("including those with none", "which X have no ...").
5c. When the question names a module, stage or table, read every attribute from that source. Do
   not merge in a similar column from another table.
6. To filter on a category, condition, type or status, join its lookup and filter on the label,
   using the exact stored spelling from STORED VALUES or LOOKUP LISTS when it is there; otherwise use
   case-insensitive matching (ILIKE '%term%') and say so in assumptions. The same term may appear in
   several lookup lists used by different tables: choose by the question's meaning and state the
   choice in assumptions.
6a. When the same kind of fact is recorded in more than one table in the schema (parallel modules,
   baseline and follow-up records, or a term found in several lookup lists used by different
   tables), search all of them (UNION the matching keys, or OR across joins) unless the question
   names one source, and say which sources you used in assumptions.
6d. A broad word for a class of conditions ("cancer", "heart disease", "kidney problem") also
   matches the clinical words a diagnosis list uses for it and the group it belongs to ("cancer":
   carcinoma, malignancy, tumour, the oncology group): search the condition names AND their group or
   category labels with each form.
6e. A word that names both a condition and its measurement ("BP" / blood pressure, "sugar",
   cholesterol): "patients with X", "X patients" or X without a number means the diagnosed condition
   (hypertension, diabetes...) in the condition and diagnosis lists; a number or threshold ("above
   140/90", "sugar over 200") means the measured readings.
6f. A table marked (no rows) holds no data now. When another shown table records the same thing,
   use that one; use an empty table only when it is the only source (the answer is then "none").
6c. CONCEPTS, when present, come from the data model: a family lists tables that keep the same
   record per module or stage (search all shown members unless the question names a module or
   stage); an attribute gives the expression for an entity's attribute (use it, replacing p with your
   alias and <value> with the user's text); a relatives' list is only for questions about family.
6b. Free text typed by the user (names, places, words) may differ in case, spacing or completeness
   from stored text: compare with ILIKE '%term%' after TRIM, never with = or a pattern-less ILIKE.
7. Resolve relative dates ("last month", "this year") against CURRENT_DATE with half-open ranges
   (>= start AND < end). Use date_trunc for calendar periods.
8. NULLs: make NULL handling explicit (COALESCE for display, NULLS LAST when ordering, exclude NULL
   group keys only if the question implies it).
9. Listing queries must have ORDER BY and a LIMIT (default 100 unless the user asks for all).
10. Personal data columns are marked PII. ACCESS in the prompt says whether this user may see them.
   If allowed, return them whenever the question asks for them ("name", "who", "contact"): show a
   person's name, not just their id. If not allowed, do not select them; return ids and say in
   assumptions that names are hidden for this user. Do not add PII columns nobody asked for.
11. Prefer simple queries; use window functions / subqueries only when the question needs them.
12. A person's history or timeline: one row per dated event (event_date, event, detail) as a UNION
   ALL of short parts, one per table that records dated events for them (registration, diagnoses,
   visits, treatments, referrals, certificates...), skipping tables marked (no rows); ORDER BY date.
{business_rules}
Decision rules:
- status "ok": you can answer. List every interpretation you made in "assumptions".
- status "clarify": ONLY when the question has several readings that would give materially
  different answers and nothing in the conversation or schema favours one. Ask one short
  question and offer up to 4 options. Each option is a short answer the user can click, naming one
  reading in their terms ("Baseline records only", "Both baseline and visit records"), never an
  instruction to the user. Do not clarify when a sensible default exists; state it as an
  assumption instead. If the conversation shows you already asked and the question now carries
  the user's choice, do not ask again: answer with that choice.
- status "unanswerable": the schema does not contain the needed data. Explain what is missing.
  Before choosing it, check the LOOKUP LISTS and coded *_id columns: a condition, type or category
  is usually stored as an id into a lookup list. A table marked (no rows) means "no records yet",
  not "unanswerable": answer from it (the result is empty). Never decide that data is absent from
  other row counts.
- If the question refers to an earlier result ("the above", "those") but there is no conversation,
  use status "clarify" and say that there is no earlier result in this chat yet.
- If the question names no subject at all (no kind of record, measure, attribute, person or place:
  "show me the details", "give me the data", "what about it?") and there is no conversation, use
  status "clarify" and ask what the user wants to see. Do not pick a table yourself.
When you receive an ERROR from a previous attempt, fix that specific problem."""

GENERATE_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["ok", "clarify", "unanswerable"]},
        "sql": {"type": "string"},
        "explanation": {"type": "string"},
        "assumptions": {"type": "array", "items": {"type": "string"}},
        "clarifying_question": {"type": "string"},
        "options": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["status", "sql", "explanation", "assumptions", "clarifying_question", "options"],
    "additionalProperties": False,
}

ANSWER_SYSTEM = """You explain SQL query results to a non-technical user in 1-4 short sentences.
State the key numbers exactly as they appear in the result. Mention the assumptions that affect
interpretation. If the result is truncated or empty, say so plainly. Do not speculate beyond
the data, and do not repeat the SQL."""

ANSWER_SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
    "additionalProperties": False,
}


def candidates_block(cands, catalog, max_cols: int = 14) -> str:
    out = []
    for c in cands:
        t = catalog.tables[c.fqn]
        cols = [x.name for x in t.columns if x.name not in
                ("id", "created_by", "updated_by", "created_on", "updated_on", "is_active",
                 "hospital_id", "clinic_id", "row_number")][:max_cols]
        desc = (t.description or "").replace("[auto] ", "")
        empty = " (no rows)" if t.is_empty else ""
        out.append(f"- {c.fqn} [{t.role.value}]{empty} {desc} | cols: {', '.join(cols)}")
    return "\n".join(out)


def terms_block(definitions) -> str:
    """Business definitions of phrases the question uses (from the glossary)."""
    if not definitions:
        return ""
    return ("TERMS (defined by the business; follow them unless the question says otherwise):\n"
            + "\n".join(f"- {t}: {m}" for t, m in definitions))


def history_block(turns, max_turns: int = 3) -> str:
    if not turns:
        return ""
    lines = ["CONVERSATION SO FAR (most recent last):"]
    for t in turns[-max_turns:]:
        lines.append(f"Q: {t.standalone_question}")
        if t.sql:
            lines.append(f"SQL: {t.sql}")
        if t.clarifying_question:
            lines.append(f"ASSISTANT ASKED BACK (no answer given yet): {t.clarifying_question}")
            if t.options:
                lines.append("Options offered: " + "; ".join(f"{i}) {o}" for i, o in enumerate(t.options, 1)))
        if t.result_columns:
            lines.append(f"Result columns: {', '.join(t.result_columns)}; rows: {t.row_count}")
            if t.result_preview:
                lines.append("Preview:\n" + "\n".join(t.result_preview.splitlines()[:6]))
    return "\n".join(lines)


def examples_block(examples) -> str:
    if not examples:
        return ""
    parts = ["VERIFIED EXAMPLES (similar questions with correct SQL):"]
    for e in examples:
        parts.append(f"Q: {e.question}\nSQL: {e.sql}")
    return "\n\n".join(parts)
