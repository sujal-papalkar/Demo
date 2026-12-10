"""Pre-execution checks for typed text and hidden filters, and the question time limit."""
import time

from nl2sql.execution.executor import QueryResult
from nl2sql.llm.base import FakeLLM
from nl2sql.pipeline.orchestrator import NL2SQLPipeline
from nl2sql.pipeline.verify import ResultVerifier
from nl2sql.safety.policy import UserContext


def _place(retriever):
    """A (table, column) the concepts match with ILIKE, and the entity it belongs to."""
    typed = sorted(retriever.concepts.typed_text_columns())
    assert typed, "the concept catalog marks no typed-text column"
    return typed[0]


def _verifier(settings, catalog, retriever):
    return ResultVerifier(catalog, retriever, settings.verify)


def test_typed_text_columns_come_from_ilike_attributes(retriever, catalog):
    for fqn, col in retriever.concepts.typed_text_columns():
        assert catalog.tables[fqn].column(col).is_textual


def test_text_equality_flags_exact_match_on_typed_text(settings, catalog, retriever):
    v = _verifier(settings, catalog, retriever)
    fqn, col = _place(retriever)
    for cond in (f"TRIM(t.{col}) = 'Abc'", f"t.{col} = 'Abc'", f"t.{col} IN ('Abc', 'Xyz')", f"'Abc' = t.{col}"):
        issue = v.text_equality(f"SELECT t.{col} FROM {fqn} t WHERE {cond}")
        assert issue and issue.kind == "text_equality", cond
    assert v.text_equality(f"SELECT t.{col} FROM {fqn} t WHERE TRIM(t.{col}) ILIKE '%Abc%'") is None
    # a lookup label compared with its stored spelling is fine
    lk = next(t for t in catalog if t.role.value == "lookup" and t.label_column)
    assert v.text_equality(f"SELECT 1 FROM {lk.fqn} l WHERE l.{lk.label_column} = 'Abc'") is None


def test_hidden_filter_needs_the_filtered_field_in_a_list(settings, catalog, retriever):
    v = _verifier(settings, catalog, retriever)
    fqn, col = _place(retriever)
    two = f"(TRIM(t.{col}) ILIKE '%Abc%' OR TRIM(t.{col}) ILIKE '%Xyz%')"
    hidden = f"SELECT t.id FROM {fqn} t WHERE {two} ORDER BY t.id LIMIT 100"
    issue = v.hidden_filters(hidden, "list")
    assert issue and issue.kind == "hidden_filter" and "abc" in issue.message.lower()
    assert v.hidden_filters(f"SELECT t.id, t.{col} FROM {fqn} t WHERE {two}", "list") is None     # shown
    assert v.hidden_filters(f"SELECT t.id FROM {fqn} t WHERE TRIM(t.{col}) ILIKE '%Abc%'", "list") is None  # one value
    assert v.hidden_filters(f"SELECT COUNT(*) FROM {fqn} t WHERE {two}", "") is None                 # a count
    assert v.hidden_filters(hidden, "count") is None
    # inside EXISTS, and IN lists, count as well
    sub = f"SELECT 1 AS x WHERE EXISTS (SELECT 1 FROM {fqn} t WHERE t.{col} IN ('Abc', 'Xyz'))"
    assert v.hidden_filters(sub, "list") is not None


def test_before_execution_reports_every_problem_at_once(settings, catalog, retriever):
    v = _verifier(settings, catalog, retriever)
    fqn, col = _place(retriever)
    issue = v.before_execution(f"SELECT t.id FROM {fqn} t WHERE t.{col} IN ('Abc', 'Xyz') LIMIT 10", "list")
    assert issue.kind == "text_equality" and issue.also == ["hidden_filter"]
    assert "ILIKE" in issue.message and "several values" in issue.message


# ------------------------------------------------------------------ time limit
class _Exec:
    def __init__(self):
        self.sql = []

    def run(self, sql, max_rows):
        self.sql.append(sql)
        return QueryResult(["n"], [[3]], False, 1.0)

    def explain_cost(self, sql):
        return 1.0


def _pipeline(settings, catalog, retriever, handlers, limit, min_call=0.05):
    s = settings.model_copy(deep=True)
    s.llm.question_timeout_s, s.llm.min_call_s = limit, min_call
    llm = FakeLLM(handlers)
    return NL2SQLPipeline(s, catalog, retriever, llm, _Exec()), llm


def _gen(sql, delay=0.0):
    def h(prompt):
        time.sleep(delay)
        return {"status": "ok", "sql": sql, "explanation": "", "assumptions": [], "clarifying_question": "",
                "options": []}
    return h


ADMIN = UserContext("t", roles=frozenset({"admin"}))


def test_question_stops_with_a_clear_message_when_time_runs_out(settings, catalog, retriever):
    def slow_select(prompt):
        time.sleep(0.4)
        return {"tables": ["public.patient_master"], "ambiguity": ""}
    pipe, llm = _pipeline(settings, catalog, retriever,
                          {"select": slow_select, "generate": _gen("SELECT COUNT(*) AS n FROM public.patient_master p")},
                          limit=0.3)
    r = pipe.ask("how many patients are there", ADMIN)
    assert r.status == "error" and r.error.startswith("[timeout]")
    assert "longer than" in r.answer and [s for s, _ in llm.calls] == ["select"]


def test_regeneration_skipped_when_it_would_not_fit(settings, catalog, retriever):
    fqn, col = _place(retriever)
    flagged = f"SELECT t.id FROM {fqn} t WHERE t.{col} = 'Abc' LIMIT 10"     # text_equality would fire
    sel = {"select": lambda p: {"tables": [fqn], "ambiguity": ""}}
    pipe, llm = _pipeline(settings, catalog, retriever, {**sel, "generate": _gen(flagged, 0.4)}, limit=0.6)
    r = pipe.ask("list records for abc", ADMIN)
    assert r.status == "ok" and [s for s, _ in llm.calls].count("generate") == 1 and "repair" not in r.checks
    # with time to spare the same SQL is sent back once, at the lower repair effort
    pipe, llm = _pipeline(settings, catalog, retriever,
                          {**sel, "generate": _gen(flagged), "repair": _gen(flagged)}, limit=30)
    r = pipe.ask("list records for abc", ADMIN)
    assert "text_equality" in r.checks and [s for s, _ in llm.calls][-1] == "repair"
