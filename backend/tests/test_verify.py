"""Result checks (pipeline/verify.py) and the regeneration they trigger. Metadata-driven fixtures."""
import pytest

from nl2sql.execution.executor import QueryResult
from nl2sql.llm.base import FakeLLM
from nl2sql.pipeline.orchestrator import NL2SQLPipeline
from nl2sql.pipeline.verify import ResultVerifier
from nl2sql.retrieval.index import ValueIndex
from nl2sql.safety.policy import UserContext

ADMIN = UserContext("a", roles=frozenset({"admin"}))
TERM = "Zylo Quarn Vexitis"


@pytest.fixture
def two_lists(retriever, catalog):
    """Two lookup lists, each recorded by different tables, both holding the same term."""
    lks = [(catalog.tables[k], u) for k, u in retriever.used_by.items() if u and catalog.tables[k].label_column]
    (a, ua), (b, ub) = next((x, y) for x in lks for y in lks if x[0] is not y[0] and not set(x[1]) & set(y[1]))
    ca, cb = a.column(a.label_column), b.column(b.label_column)
    saved = ca.sample_values, cb.sample_values, retriever.values
    ca.sample_values, cb.sample_values = [f"{TERM} (ZQV)"], [TERM]
    cfg = retriever.cfg
    retriever.values = ValueIndex(catalog, cfg.value_index_exclude_columns, cfg.value_common_token_min_tables)
    yield a, ua, b, ub
    ca.sample_values, cb.sample_values, retriever.values = saved


def _verifier(settings, catalog, retriever):
    return ResultVerifier(catalog, retriever, settings.verify)


def test_other_sources_flags_lists_the_query_skipped(settings, catalog, retriever, two_lists):
    a, ua, b, ub = two_lists
    hits = retriever.values.search(f"patients with {TERM.lower()}")
    sql = f"SELECT x.patient_id FROM {ua[0]} x JOIN {a.fqn} l ON l.id = x.y WHERE l.{a.label_column} = '{TERM} (ZQV)'"
    issue = _verifier(settings, catalog, retriever).other_sources(sql, hits)
    assert issue and issue.kind == "other_sources"
    assert b.fqn in issue.message and ub[0] in issue.message
    assert b.fqn in issue.add_tables and ub[0] in issue.add_tables
    # once every list is searched there is nothing to report
    both = sql + f" UNION SELECT z.patient_id FROM {ub[0]} z JOIN {b.fqn} m ON m.id = z.y WHERE m.{b.label_column} = '{TERM}'"
    again = _verifier(settings, catalog, retriever).other_sources(both, hits)
    assert again is None or not {b.fqn, ub[0]} & set(again.add_tables)   # only sibling tables may remain


def test_other_sources_needs_the_term_in_the_sql(settings, catalog, retriever, two_lists):
    hits = retriever.values.search(f"patients with {TERM.lower()}")
    assert _verifier(settings, catalog, retriever).other_sources("SELECT 1", hits) is None


def test_unanswerable_with_matches_lists_stored_values(settings, catalog, retriever, two_lists):
    a, ua, b, ub = two_lists
    hits = retriever.values.search(f"how many patients have zqv")
    issue = _verifier(settings, catalog, retriever).unanswerable_with_matches(hits)
    assert issue and a.fqn in issue.message and ua[0] in issue.add_tables
    assert _verifier(settings, catalog, retriever).unanswerable_with_matches([]) is None


def test_missing_names(settings, catalog, retriever):
    v = _verifier(settings, catalog, retriever)
    assert v.missing_names("name those patients", ["patient_id"], 3, pii_ok=True).kind == "missing_names"
    assert v.missing_names("name those patients", ["patient_id", "patient_name"], 3, pii_ok=True) is None
    assert v.missing_names("name those patients", ["patient_id"], 3, pii_ok=False) is None   # names hidden
    assert v.missing_names("how many patients", ["count"], 1, pii_ok=True) is None
    assert v.missing_names("name those patients", ["patient_id"], 0, pii_ok=True) is None


def _gen(sql="", status="ok"):
    return {"status": status, "sql": sql, "explanation": "none", "assumptions": [],
            "clarifying_question": "", "options": []}


class _Exec:
    def __init__(self, results):
        self.results, self.sql = list(results), []

    def run(self, sql, max_rows):
        self.sql.append(sql)
        return self.results.pop(0) if self.results else QueryResult(["n"], [[1]], False, 1.0)

    def explain_cost(self, sql):
        return 1.0


def test_pipeline_regenerates_once_with_added_tables(settings, catalog, retriever, two_lists):
    a, ua, b, ub = two_lists
    s = settings.model_copy(deep=True)
    s.retrieval.llm_table_selection = False
    first = f"SELECT l.{a.label_column} FROM {a.fqn} l WHERE l.{a.label_column} = '{TERM} (ZQV)'"
    llm = FakeLLM({"generate": lambda p: _gen(first), "repair": lambda p: _gen(first),
                   "answer": lambda p: {"answer": "ok"}})
    ex = _Exec([QueryResult(["v"], [["x"]], False, 1.0), QueryResult(["v"], [["x"]], False, 1.0)])
    r = NL2SQLPipeline(s, catalog, retriever, llm, ex).ask(f"patients with {TERM.lower()}", ADMIN, "v1")
    assert r.status == "ok" and r.checks[0] == "other_sources" and r.attempts == 2
    # the regenerated SQL is still flagged: no third attempt, a caveat for the user instead
    assert r.checks[1:] == ["other_sources:caveat"] and any("also recorded" in w for w in r.warnings)
    repair = [p for st, p in llm.calls if st == "repair"]
    assert len(repair) == 1                                     # one regeneration, never a loop
    assert "RESULT CHECK" in repair[0] and f"TABLE {b.fqn}" in repair[0] or f"{b.fqn}(" in repair[0]
    assert f"TABLE {ub[0]}" in repair[0]                       # the other list's table is now in the schema


def test_checks_respect_the_call_budget(settings, catalog, retriever, two_lists):
    a, *_ = two_lists
    s = settings.model_copy(deep=True)
    s.retrieval.llm_table_selection = False
    s.llm.max_llm_calls = 2                                    # generate + answer only
    first = f"SELECT l.{a.label_column} FROM {a.fqn} l WHERE l.{a.label_column} = '{TERM} (ZQV)'"
    llm = FakeLLM({"generate": lambda p: _gen(first), "answer": lambda p: {"answer": "ok"}})
    r = NL2SQLPipeline(s, catalog, retriever, llm, _Exec([QueryResult(["v"], [["x"]], False, 1.0)])) \
        .ask(f"patients with {TERM.lower()}", ADMIN, "v2")
    assert r.status == "ok" and r.checks == ["other_sources:caveat"] and r.attempts == 1   # no budget: caveat


def test_checks_can_be_turned_off(settings, catalog, retriever, two_lists):
    a, *_ = two_lists
    s = settings.model_copy(deep=True)
    s.retrieval.llm_table_selection = False
    s.verify.enabled = False
    first = f"SELECT l.{a.label_column} FROM {a.fqn} l WHERE l.{a.label_column} = '{TERM} (ZQV)'"
    llm = FakeLLM({"generate": lambda p: _gen(first), "answer": lambda p: {"answer": "ok"}})
    r = NL2SQLPipeline(s, catalog, retriever, llm, _Exec([QueryResult(["v"], [["x"]], False, 1.0)])) \
        .ask(f"patients with {TERM.lower()}", ADMIN, "v3")
    assert r.checks == [] and r.attempts == 1


def test_recheck_context_has_room_for_added_tables(settings, catalog, retriever, two_lists):
    a, ua, b, ub = two_lists
    base = retriever.build_context("x", [t.fqn for t in catalog if t.role.value == "fact"][:14], [], [])
    assert len(base.tables) <= settings.retrieval.max_context_tables
    s = settings.model_copy(deep=True)
    pipe = NL2SQLPipeline(s, catalog, retriever, FakeLLM({}), None)
    from nl2sql.pipeline.verify import Issue
    from nl2sql.pipeline.orchestrator import ChatResponse
    state = {"ctx": base, "verified": False}
    fb = ["msg"]
    pipe._recheck(state, ChatResponse("error", "q", "q"), fb, "q", Issue("other_sources", "msg", [b.fqn] + ub[:2]))
    assert set(ub[:2]) <= set(state["ctx"].tables)          # added even though the context was full
    assert len(state["ctx"].tables) <= s.retrieval.max_context_tables + s.verify.max_added_tables


@pytest.fixture
def sibling_list(retriever, catalog, settings):
    """A lookup list stored by several sibling tables (same record kept per module) plus the term."""
    v = ResultVerifier(catalog, retriever, settings.verify)
    for k, users in retriever.used_by.items():
        t = catalog.tables[k]
        if not t.label_column or len(users) < 2:
            continue
        sibs = [u for u in users[1:] if v._siblings(u, [users[0]])]
        if sibs and {u.split(".")[0] for u in [users[0]] + sibs} != {users[0].split(".")[0]}:
            c = t.column(t.label_column)
            saved = c.sample_values, retriever.values
            c.sample_values = [TERM]
            cfg = retriever.cfg
            retriever.values = ValueIndex(catalog, cfg.value_index_exclude_columns, cfg.value_common_token_min_tables)
            yield t, users[0], sibs, [u for u in users[1:] if u not in sibs]
            c.sample_values, retriever.values = saved
            return
    pytest.skip("no sibling tables in this catalog")


def test_other_sources_flags_sibling_tables_of_the_same_list(settings, catalog, retriever, sibling_list):
    t, first, sibs, unrelated = sibling_list
    hits = retriever.values.search(f"patients with {TERM.lower()}")
    sql = f"SELECT x.patient_id FROM {first} x JOIN {t.fqn} l ON l.id = x.y WHERE l.{t.label_column} = '{TERM}'"
    v = _verifier(settings, catalog, retriever)
    issue = v.other_sources(sql, hits)
    assert issue and set(sibs) <= set(issue.add_tables)
    assert not set(unrelated) & set(issue.add_tables)           # other users of the list are not siblings
    # a module named in the question keeps the suggestions inside that module
    mod = first.split(".")[0]
    scoped = v.other_sources(sql, hits, f"{mod} patients with {TERM.lower()}")
    assert scoped is None or all(a.split(".")[0] == mod or a == t.fqn for a in scoped.add_tables)
