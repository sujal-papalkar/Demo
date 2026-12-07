from pathlib import Path

from nl2sql.evaluation.runner import gold_check, load_cases, results_match, retrieval_eval

GOLDEN = Path(__file__).resolve().parent.parent / "eval" / "golden.yaml"


def test_every_gold_sql_is_valid(validator):
    rep = gold_check(load_cases(GOLDEN), validator)
    bad = [c for c in rep["cases"] if not c["ok"]]
    assert not bad, bad


def test_retrieval_recall_regression_guard(retriever):
    rep = retrieval_eval(load_cases(GOLDEN), retriever)
    assert rep["pool_recall"] == 1.0
    assert rep["context_recall"] >= 0.95, [r for r in rep["rows"] if r["context_recall"] < 1]
    assert rep["avg_context_tokens"] < 4000


def test_value_grounding(retriever):
    # a made-up value, so the test does not depend on what a live database snapshot contains
    from nl2sql.catalog.models import TableRole
    from nl2sql.retrieval.index import ValueIndex
    t = next(t for t in retriever.catalog if t.role == TableRole.LOOKUP and t.label_column)
    col = t.column(t.label_column)
    saved, col.sample_values = col.sample_values, ["Zylocarpine Syndrome Type 7"]
    try:
        cfg = retriever.cfg
        vi = ValueIndex(retriever.catalog, cfg.value_index_exclude_columns, cfg.value_common_token_min_tables)
        hits = vi.search("how many patients have zylocarpine syndrome")
        assert hits and hits[0].value == "Zylocarpine Syndrome Type 7"
        assert not vi.search("how many rac patients")       # schema words alone never match a value
    finally:
        col.sample_values = saved


def test_free_text_columns_not_value_indexed(retriever):
    from nl2sql.retrieval.index import ValueIndex
    t = next(t for t in retriever.catalog if any(c.name == "description" for c in t.columns))
    col = t.column("description")
    saved, col.sample_values = col.sample_values, ["Quixotic Permission Text"]
    try:
        vi = ValueIndex(retriever.catalog, retriever.cfg.value_index_exclude_columns, 5)
        assert not [h for h in vi.search("quixotic permission text") if h.column == "description"]
    finally:
        col.sample_values = saved


def test_results_match():
    gold = (["name", "n"], [["a", 1], ["b", 2]])
    assert results_match(gold, (["n", "name"], [[2, "b"], [1, "a"]]), order_matters=False)
    assert results_match(gold, (["id", "name", "n"], [[9, "a", 1], [8, "b", 2]]), order_matters=True)
    assert not results_match(gold, (["name", "n"], [["b", 2], ["a", 1]]), order_matters=True)
    assert not results_match(gold, (["name", "n"], [["a", 1], ["b", 3]]), order_matters=False)
    assert results_match((["avg"], [[1.23456789]]), (["x"], [["1.2346"]]), order_matters=False)
