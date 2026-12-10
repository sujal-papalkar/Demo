"""End-to-end pipeline behaviour with a scripted LLM and an in-memory executor."""
from __future__ import annotations

import pytest

from nl2sql.execution.executor import ExecutionError, QueryResult
from nl2sql.llm.base import FakeLLM
from nl2sql.pipeline.orchestrator import NL2SQLPipeline
from nl2sql.safety.policy import UserContext

ADMIN = UserContext("a", roles=frozenset({"admin"}))
SCOPED = UserContext("u", clinic_ids=(3,))


class FakeExecutor:
    def __init__(self, results):
        self.results = list(results)      # QueryResult | ExecutionError, consumed in order
        self.sql: list[str] = []

    def run(self, sql, max_rows):
        self.sql.append(sql)
        r = self.results.pop(0) if self.results else QueryResult(["n"], [[1]], False, 1.0)
        if isinstance(r, Exception):
            raise r
        return r

    def explain_cost(self, sql):
        return 1.0


def gen(sql="", status="ok", assumptions=(), q="", options=()):
    return {"status": status, "sql": sql, "explanation": "", "assumptions": list(assumptions),
            "clarifying_question": q, "options": list(options)}


def make(settings, catalog, retriever, handlers, results=()):
    llm = FakeLLM(handlers)
    ex = FakeExecutor(results)
    return NL2SQLPipeline(settings, catalog, retriever, llm, ex), llm, ex


def selector(tables):
    return lambda prompt: {"tables": tables, "ambiguity": ""}


def test_happy_path_with_selection_and_answer(settings, catalog, retriever):
    sql = ("SELECT c.clinic_name, COUNT(DISTINCT p.id) AS patients FROM public.patient_master p "
           "JOIN public.clinic_master c ON c.id = p.clinic_id WHERE p.is_active = true GROUP BY c.clinic_name")
    pipe, llm, ex = make(settings, catalog, retriever, {
        "select": selector(["public.patient_master", "public.clinic_master"]),
        "generate": lambda p: gen(sql, assumptions=["active patients only"]),
        "answer": lambda p: {"answer": "Clinic A has 10 patients and Clinic B has 5."},
    }, [QueryResult(["clinic_name", "patients"], [["A", 10], ["B", 5]], False, 3.0)])
    r = pipe.ask("How many patients per clinic?", SCOPED, "s1")
    assert r.status == "ok", r.error
    assert r.rows == [["A", 10], ["B", 5]]
    assert "p.clinic_id IN (3)" in " ".join(ex.sql[0].split())      # tenant scope enforced
    assert "public.clinic_master" in r.tables and r.answer.startswith("Clinic A")
    # the generator only saw the selected tables plus join connectors
    gen_prompt = next(p for s, p in llm.calls if s == "generate")
    assert "TABLE public.patient_master" in gen_prompt and "TABLE public.clinic_master" in gen_prompt
    assert set(r.timings_ms) >= {"retrieve", "select", "generate", "validate", "execute", "total"}


def test_repair_after_hallucinated_column(settings, catalog, retriever):
    attempts = iter([
        gen("SELECT s.name, COUNT(*) FROM dwc.dwc_lifestyle_sleep l JOIN public.sleep_type_master s "
            "ON s.id = l.sleep_type_id GROUP BY s.name"),
        gen("SELECT s.sleep_type_name, COUNT(*) FROM dwc.dwc_lifestyle_sleep l JOIN public.sleep_type_master s "
            "ON s.id = l.sleep_type_id GROUP BY s.sleep_type_name"),
    ])
    pipe, llm, ex = make(settings, catalog, retriever, {
        "select": selector(["dwc.dwc_lifestyle_sleep", "public.sleep_type_master"]),
        "generate": lambda p: next(attempts), "repair": lambda p: next(attempts),
        "answer": lambda p: {"answer": "ok"},
    }, [QueryResult(["sleep_type_name", "count"], [["Sound", 4], ["Disturbed", 2]], False, 1.0),
        QueryResult(["n"], [[0]], False, 1.0)])      # module-value probe: no rows of other clinics
    r = pipe.ask("sleep types of DWC patients", ADMIN, "s2")
    assert r.status == "ok" and r.attempts == 2
    repair_prompt = next(p for s, p in llm.calls if s == "repair")
    assert "sleep_type_name" in repair_prompt          # validator hint reached the model


def test_repair_after_database_error(settings, catalog, retriever):
    attempts = iter([gen("SELECT COUNT(*) FROM public.patient_master p WHERE p.age_in_years > 'x'"),
                     gen("SELECT COUNT(*) FROM public.patient_master p WHERE p.age_in_years > 40")])
    pipe, llm, ex = make(settings, catalog, retriever, {
        "select": selector(["public.patient_master"]),
        "generate": lambda p: next(attempts), "repair": lambda p: next(attempts),
    }, [ExecutionError("db_error", "invalid input syntax for type integer: \"x\""),
        QueryResult(["count"], [[42]], False, 1.0)])
    r = pipe.ask("patients older than 40", ADMIN, "s3")
    assert r.status == "ok" and r.rows == [[42]] and r.attempts == 2
    assert r.answer == "count: 42"                      # scalar answered without an LLM call


def test_clarification(settings, catalog, retriever):
    pipe, llm, ex = make(settings, catalog, retriever, {
        "select": selector(["dwc.dwc_visit_medicine", "rac.rac_visit_current_medicines"]),
        "generate": lambda p: gen(status="clarify", q="DWC prescriptions or RAC current medicines?",
                                  options=["DWC", "RAC", "Both"]),
    })
    r = pipe.ask("show medicines", ADMIN, "s4")
    assert r.status == "clarify" and r.options == ["DWC", "RAC", "Both"] and not ex.sql


def test_unanswerable(settings, catalog, retriever):
    pipe, *_ = make(settings, catalog, retriever, {
        "select": selector([]),
        "generate": lambda p: {**gen(status="unanswerable"), "explanation": "No billing data."},
        # if the question's words match stored values, "unanswerable" is re-checked once
        "repair": lambda p: {**gen(status="unanswerable"), "explanation": "No billing data."},
    })
    r = pipe.ask("monthly pharmacy revenue", ADMIN, "s5")
    assert r.status == "unanswerable" and "billing" in r.answer
    assert r.attempts <= 2


def test_write_attempt_is_never_executed(settings, catalog, retriever):
    pipe, llm, ex = make(settings, catalog, retriever, {
        "select": selector(["public.patient_master"]),
        "generate": lambda p: gen("DELETE FROM public.patient_master"),
        "repair": lambda p: gen("DELETE FROM public.patient_master"),
    })
    r = pipe.ask("delete inactive patients", ADMIN, "s6")
    assert r.status == "error" and not ex.sql


def test_pii_blocked_for_regular_user(settings, catalog, retriever):
    pipe, llm, ex = make(settings, catalog, retriever, {
        "select": selector(["public.patient_master"]),
        "generate": lambda p: gen("SELECT p.first_name, p.phone_number FROM public.patient_master p"),
        "repair": lambda p: gen("SELECT p.first_name, p.phone_number FROM public.patient_master p"),
    })
    r = pipe.ask("patient names and phones", SCOPED, "s7")
    assert r.status == "error" and "personal data" in r.answer and not ex.sql


def test_followup_uses_rewrite_and_history(settings, catalog, retriever):
    sql1 = ("SELECT c.clinic_name, COUNT(*) FROM public.patient_master p JOIN public.clinic_master c "
            "ON c.id = p.clinic_id GROUP BY c.clinic_name")
    sql2 = sql1.replace("GROUP BY", "WHERE p.gender ILIKE 'f%' GROUP BY")
    gens = iter([gen(sql1), gen(sql2)])
    pipe, llm, ex = make(settings, catalog, retriever, {
        "rewrite": lambda p: {"standalone_question": "How many female patients are registered in each clinic?",
                              "is_followup": True, "builds_on_previous_sql": True},
        "select": selector(["public.patient_master", "public.clinic_master"]),
        "generate": lambda p: next(gens),
        "answer": lambda p: {"answer": "done"},
    }, [QueryResult(["clinic_name", "count"], [["A", 3], ["B", 1]], False, 1.0)] * 2)
    pipe.ask("How many patients per clinic?", ADMIN, "s8")
    r = pipe.ask("only female ones", ADMIN, "s8")
    assert r.standalone_question.startswith("How many female")
    rewrite_prompt = next(p for s, p in llm.calls if s == "rewrite")
    assert "How many patients per clinic?" in rewrite_prompt and "SQL:" in rewrite_prompt
    second_gen = [p for s, p in llm.calls if s == "generate"][1]
    assert "CONVERSATION SO FAR" in second_gen
    assert "ILIKE" in ex.sql[1]


def test_cache_skips_llm_generation(settings, catalog, retriever):
    sql = "SELECT COUNT(*) FROM public.patient_master p"
    pipe, llm, ex = make(settings, catalog, retriever, {
        "select": selector(["public.patient_master"]), "generate": lambda p: gen(sql),
    }, [QueryResult(["count"], [[5]], False, 1.0), QueryResult(["count"], [[6]], False, 1.0)])
    pipe.ask("How many patients?", ADMIN, "c1")
    n_calls = len(llm.calls)
    r = pipe.ask("how many patients", ADMIN, "c2")            # normalized match, fresh session
    assert r.cached and len(llm.calls) == n_calls and r.rows == [[6]]   # rows re-fetched
    r2 = pipe.ask("how many patients", SCOPED, "c3")           # different scope -> no reuse
    assert not r2.cached


def test_empty_result_with_bad_literal_triggers_retry(settings, catalog, retriever):
    pipe, llm, ex = make(settings, catalog, retriever, {}, [])
    pipe.retriever.values.values_for = lambda f, c: ["Diabetes Mellitus"] if c == "name" else []
    # rebuild validator lookup to point at patched values_for
    pipe.validator.value_lookup = lambda f, c: pipe.retriever.values.values_for(f, c)
    gens = iter([
        gen("SELECT COUNT(*) FROM public.disease_type_master d WHERE d.name = 'diabetis'"),
        gen("SELECT COUNT(*) FROM public.disease_type_master d WHERE d.name = 'Diabetes Mellitus'"),
    ])
    pipe.llm = FakeLLM({"select": selector(["public.disease_type_master"]),
                        "generate": lambda p: next(gens), "repair": lambda p: next(gens)})
    pipe.executor = FakeExecutor([QueryResult(["count"], [], False, 1.0),          # the query: 0 rows
                                  QueryResult(["v"], [], False, 1.0),              # probe: 'diabetis' absent
                                  QueryResult(["v"], [["Diabetes Mellitus"]], False, 1.0),   # probe: similar
                                  QueryResult(["count"], [[1]], False, 1.0)])      # regenerated query
    r = pipe.ask("count diabetis types", ADMIN, "e1")
    assert r.attempts == 2 and r.rows == [[1]] and r.checks == ["empty_result"]
    repair = [p for s, p in pipe.llm.calls if s == "repair"][0]
    assert "returned 0 rows" in repair and "'Diabetes Mellitus'" in repair and "diabetis" in repair
    probes = pipe.executor.sql[1:3]
    assert all("ILIKE" in q and "disease_type_master" in q for q in probes)


def test_data_quality_notes(settings, catalog, retriever):
    pipe, *_ = make(settings, catalog, retriever, {
        "select": selector(["public.patient_master"]),
        "generate": lambda p: gen("SELECT p.gender, p.blood_group FROM public.patient_master p"),
        "answer": lambda p: {"answer": "x"},
    }, [QueryResult(["gender", "blood_group"], [["F", None], ["F", None], ["M", "O+"]], True, 1.0)])
    r = pipe.ask("genders and blood groups", ADMIN, "d1")
    notes = " ".join(r.warnings)
    assert "blood_group" in notes and "duplicate" in notes and "first 3 rows" in notes


def test_llm_outage_is_reported_not_raised(settings, catalog, retriever):
    from nl2sql.llm.base import LLMError

    def boom(p):
        raise LLMError("select: cannot reach the model API")
    pipe, *_ = make(settings, catalog, retriever, {"select": boom})
    r = pipe.ask("anything about patients", ADMIN, "o1")
    assert r.status == "error" and "unavailable" in r.answer


def test_missing_claude_credentials_give_a_clear_error():
    from types import SimpleNamespace

    from nl2sql.config import LLMCfg
    from nl2sql.llm.anthropic_client import AnthropicLLM
    from nl2sql.llm.base import LLMError, Usage

    def create(**kw):
        raise TypeError('"Could not resolve authentication method. Expected one of api_key, ..."')
    fake = SimpleNamespace(messages=SimpleNamespace(create=create),
                           beta=SimpleNamespace(messages=SimpleNamespace(create=create)))
    llm = AnthropicLLM(LLMCfg(), client=fake)
    with pytest.raises(LLMError, match="ANTHROPIC_API_KEY"):
        llm.complete_json(stage="select", system_static="s", prompt="p", schema={}, effort="low", usage=Usage())


class CountingExecutor:
    """Empty-result explanation tests: the query and every probe are answered by rules on the SQL."""
    def __init__(self, rules):
        self.rules, self.sql = rules, []          # [(substring, rows)], first match wins; default 0 rows

    def run(self, sql, max_rows):
        self.sql.append(sql)
        flat = " ".join(sql.split())
        for needle, rows in self.rules:
            if needle in flat:
                return QueryResult(["n"], rows, False, 1.0)
        return QueryResult(["n"], [[0]] if "COUNT(" in flat.upper() else [], False, 1.0)

    def explain_cost(self, sql):
        return 1.0


def test_genuine_empty_result_is_not_regenerated_and_is_explained(settings, catalog, retriever):
    sql = ("SELECT p.id FROM public.patient_master p WHERE p.is_active = true AND p.gender = 'Female' "
           "AND p.age_in_years BETWEEN 40 AND 65 ORDER BY p.id LIMIT 100")
    pipe, llm, _ = make(settings, catalog, retriever, {
        "select": selector(["public.patient_master"]), "generate": lambda p: gen(sql)})
    pipe.executor = CountingExecutor([
        ("ORDER BY", []),                                         # the query itself: 0 rows
        ("ILIKE '%Female%'", [["Female"]]),                        # probe: the filter value is stored
        ("BETWEEN 40 AND 65", [[0]]),                              # counts: nothing once age is applied
        ("AS probe", [[5]]),                                      # ... but rows before it
    ])
    r = pipe.ask("female patients aged 40 to 65", ADMIN, "z1")
    assert r.status == "ok" and r.row_count == 0 and r.attempts == 1 and "empty_result" not in r.checks
    assert [s for s, _ in llm.calls].count("repair") == 0
    assert "Why:" in r.answer and "BETWEEN 40 AND 65" in r.answer and "5 rows" in r.answer


def test_explain_empty_names_the_empty_step_and_its_tables(settings, catalog, retriever):
    from nl2sql.pipeline.verify import ResultVerifier
    from nl2sql.safety.validator import SQLValidator
    p, c, fk = next((catalog.tables[f], t, k) for t, k in catalog.all_foreign_keys()
                    for f in [k.ref_fqn] if f in catalog.tables and t.fqn != f and len(k.columns) == 1)
    sql = (f"WITH step_a AS (SELECT x.{fk.columns[0]} AS k FROM {c.fqn} x) "
           f"SELECT a.k FROM step_a a JOIN {p.fqn} y ON y.{(fk.ref_columns or ['id'])[0]} = a.k")
    ex = CountingExecutor([(f"FROM {p.fqn} LIMIT 1", [[1]])])      # the parent has rows, the child none
    v = ResultVerifier(catalog, retriever, settings.verify,
                       SQLValidator(catalog, settings.security, settings.database.schemas,
                                    settings.database.default_search_path), ex)
    why = v.explain_empty(sql, ADMIN)
    assert why and c.fqn in why[0] and "step_a" in why[0] and p.fqn not in why[0]


def test_reply_to_a_clarifying_question_sees_the_question_and_options(settings, catalog, retriever):
    sql = "SELECT COUNT(*) FROM public.patient_master p WHERE p.is_active = true"
    gens = iter([gen(status="clarify", q="Which records do you mean?",
                     options=["Baseline records only", "Both baseline and visit records"]), gen(sql)])
    pipe, llm, _ = make(settings, catalog, retriever, {
        "rewrite": lambda p: {"standalone_question": "How many patients have comorbidities in baseline records?",
                              "is_followup": True, "builds_on_previous_sql": False},
        "select": selector(["public.patient_master"]),
        "generate": lambda p: next(gens), "answer": lambda p: {"answer": "5"},
    }, [QueryResult(["count"], [[5]], False, 1.0)])
    r1 = pipe.ask("How many patients have comorbidities?", ADMIN, "c1")
    assert r1.status == "clarify"
    pipe.ask("the first one", ADMIN, "c1")
    rewrite_prompt = [p for s, p in llm.calls if s == "rewrite"][-1]
    assert "ASSISTANT ASKED BACK" in rewrite_prompt and "Which records do you mean?" in rewrite_prompt
    assert "1) Baseline records only" in rewrite_prompt and "NEW QUESTION: the first one" in rewrite_prompt
    assert "ASSISTANT ASKED BACK" in [p for s, p in llm.calls if s == "generate"][-1]


def test_examples_need_real_overlap_and_reload_when_the_file_changes(tmp_path):
    import os
    from nl2sql.retrieval.index import ExampleStore
    f = tmp_path / "examples.yaml"
    f.write_text("[]", encoding="utf-8")
    store = ExampleStore.load(f)
    assert store.search("patients by blood group") == []
    f.write_text("- question: How many patients are registered per blood group?\n"
                 "  tables: [public.patient_master]\n  sql: SELECT 1\n", encoding="utf-8")
    os.utime(f, (os.path.getmtime(f) + 5,) * 2)            # a later change, without restarting
    assert [e.sql for e in store.search("number of patients registered per blood group")] == ["SELECT 1"]
    assert store.search("list patients in Pune") == []      # one shared word is not similar enough


def test_row_counts_fill_tables_without_statistics(catalog):
    from nl2sql.catalog.loaders import load_row_counts

    class Cur:
        def __init__(self): self.q = []
        def execute(self, q): self.q.append(q)
        def fetchone(self): return (7,)
        def __enter__(self): return self
        def __exit__(self, *a): return False

    class Conn:
        def __init__(self): self.cur = Cur()
        def cursor(self): return self.cur
        def rollback(self): pass

    tables = [t for t in catalog if t.kind == "table"]
    known, unknown = tables[0], tables[1]
    known.row_estimate, unknown.row_estimate = 50, None
    conn = Conn()
    load_row_counts(conn, catalog, cap=1000)
    assert unknown.row_estimate == 7 and known.row_estimate == 50
    counts = [q for q in conn.cur.q if q.startswith("SELECT count(*)")]
    assert all("LIMIT 1000" in q for q in counts) and not any(f'"{known.name}"' in q for q in counts)
