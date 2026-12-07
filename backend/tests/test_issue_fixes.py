"""Regression tests for issues seen in real usage logs (all metadata-driven, no question-specific code)."""
from nl2sql.catalog.models import EdgeRole, TableRole
from nl2sql.execution.executor import QueryResult
from nl2sql.llm.base import FakeLLM, LLMError
from nl2sql.observability import UsageTracker, read_usage
from nl2sql.pipeline.orchestrator import NL2SQLPipeline
from nl2sql.retrieval.index import ValueIndex, _acronyms
from nl2sql.safety.policy import UserContext

ADMIN = UserContext("a", roles=frozenset({"admin"}))


def _fact_with_lookup(catalog):
    """Any fact table with a lookup foreign key (found from metadata, not by name)."""
    for t in catalog:
        if t.role == TableRole.FACT:
            for fk in t.foreign_keys:
                tgt = catalog.tables.get(fk.ref_fqn)
                if fk.role == EdgeRole.LOOKUP and tgt and tgt.role == TableRole.LOOKUP and tgt.label_column \
                        and len(fk.columns) == 1 and not fk.is_array:
                    return t, fk, tgt
    raise AssertionError("catalog has no fact->lookup FK")


def test_id_columns_point_to_their_lookup_and_label(retriever, catalog):
    t, fk, tgt = _fact_with_lookup(catalog)
    ctx = retriever.build_context("show details", [t.fqn], [], [])
    if fk.columns[0] not in ctx.columns[t.fqn]:
        ctx.columns[t.fqn].append(fk.columns[0])
    text = ctx.render()
    if tgt.fqn not in ctx.tables:            # shown in full already -> plain join annotation
        assert f"{fk.columns[0]} " in text and f"-> {tgt.fqn}.{fk.ref_columns[0]} (lookup; show" in text
        assert "LOOKUP LISTS" in text and f"{tgt.fqn}({fk.ref_columns[0]} -> {tgt.label_column})" in text


def test_lookup_values_ranked_by_question(retriever, catalog):
    t, fk, tgt = _fact_with_lookup(catalog)
    col = tgt.column(tgt.label_column)
    saved = col.sample_values
    col.sample_values = [f"Filler value {i}" for i in range(20)] + ["Zylocarpine Syndrome (ZYS)"]
    try:
        ctx = retriever.build_context("patients with zylocarpine syndrome", [t.fqn], [], [])
        ctx.tables = [x for x in ctx.tables if x != tgt.fqn]
        if fk.columns[0] not in ctx.columns[t.fqn]:
            ctx.columns[t.fqn].append(fk.columns[0])
        line = next(l for l in ctx.render().splitlines() if l.strip().startswith(f"{tgt.fqn}("))
        assert line.index("Zylocarpine") < line.index("Filler")          # relevant value first
        assert line.count("Filler") <= ctx.MAX_LOOKUP_VALUES             # capped
    finally:
        col.sample_values = saved


def test_unknown_row_counts_are_not_shown(retriever, catalog):
    t, _, _ = _fact_with_lookup(catalog)
    saved, t.row_estimate = t.row_estimate, 0
    try:
        head = next(l for l in retriever.build_context("x", [t.fqn], [], []).render().splitlines()
                    if l.startswith(f"TABLE {t.fqn}"))
        assert "rows)" not in head
    finally:
        t.row_estimate = saved


def test_acronyms_come_from_the_values_themselves():
    assert _acronyms("Chronic Kidney Disease (CKD)") == {"ckd"}
    assert _acronyms("Fatty Liver Disease (NAFLD/NASH)") == {"nafld", "nash"}
    assert _acronyms("Renal (family history)") == set() and _acronyms("Type 2 (insulin)") == set()


def test_value_matched_by_its_own_abbreviation(retriever, catalog):
    _, _, tgt = _fact_with_lookup(catalog)
    col = tgt.column(tgt.label_column)
    saved, col.sample_values = col.sample_values, ["Zylocarpine Renal Syndrome (ZRSX)"]
    try:
        cfg = retriever.cfg
        vi = ValueIndex(catalog, cfg.value_index_exclude_columns, cfg.value_common_token_min_tables)
        hits = vi.search("how many female patients have zrsx?")
        assert hits and hits[0].value == "Zylocarpine Renal Syndrome (ZRSX)"
    finally:
        col.sample_values = saved


class Exec:
    def __init__(self, res):
        self.res = res

    def run(self, sql, max_rows):
        return self.res

    def explain_cost(self, sql):
        return 1.0


def _gen(sql):
    return lambda p: {"status": "ok", "sql": sql, "explanation": "", "assumptions": ["active only"],
                      "clarifying_question": "", "options": []}


def test_wide_results_and_slow_summaries_get_a_plain_answer(settings, catalog, retriever):
    cols = [f"c{i}" for i in range(settings.llm.answer_max_columns + 1)]
    wide = QueryResult(cols, [[1] * len(cols), [2] * len(cols)], False, 1.0)
    llm = FakeLLM({"select": lambda p: {"tables": ["public.patient_master"], "ambiguity": ""},
                   "generate": _gen("SELECT p.id FROM public.patient_master p")})
    r = NL2SQLPipeline(settings, catalog, retriever, llm, Exec(wide)).ask("q", ADMIN, "w1")
    assert r.answer.startswith("Found 2 rows") and not [s for s, _ in llm.calls if s == "answer"]

    def slow(p):
        raise LLMError("answer: cannot reach the model API")
    narrow = QueryResult(["a", "b"], [[1, 2], [3, 4]], False, 1.0)
    llm = FakeLLM({"select": lambda p: {"tables": ["public.patient_master"], "ambiguity": ""},
                   "generate": _gen("SELECT p.id FROM public.patient_master p"), "answer": slow})
    r = NL2SQLPipeline(settings, catalog, retriever, llm, Exec(narrow)).ask("q", ADMIN, "w2")
    assert r.status == "ok" and r.answer.startswith("Found 2 rows") and "active only" in r.answer


def test_usage_record_keeps_explanation_and_local_time(settings, catalog, retriever, tmp_path):
    s = settings.model_copy(deep=True)
    s.observability.log_dir = str(tmp_path)
    llm = FakeLLM({"select": lambda p: {"tables": [], "ambiguity": ""},
                   "generate": lambda p: {"status": "unanswerable", "sql": "", "explanation": "No billing data.",
                                          "assumptions": [], "clarifying_question": "", "options": []}})
    NL2SQLPipeline(s, catalog, retriever, llm, None, tracker=UsageTracker(s)).ask("revenue?", ADMIN, "e1")
    rec = read_usage(tmp_path)[0]
    assert rec["explanation"] == "No billing data."
    assert rec["ts"][-6] in "+-" and rec["ts"][-3] == ":"          # ISO time with UTC offset
