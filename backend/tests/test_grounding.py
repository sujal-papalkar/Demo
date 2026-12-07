"""Value grounding, column visibility, text sampling and PII access (all metadata-driven)."""
from nl2sql.catalog.loaders import load_text_samples
from nl2sql.catalog.models import Catalog, Column, Sensitivity, Table, TableRole
from nl2sql.llm.base import FakeLLM
from nl2sql.pipeline import prompts as P
from nl2sql.pipeline.orchestrator import NL2SQLPipeline
from nl2sql.retrieval.index import ValueIndex, _near
from nl2sql.safety.policy import UserContext


def _lookup_used_by_fact(catalog, retriever):
    for lk, users in retriever.used_by.items():
        t = catalog.tables[lk]
        if users and t.label_column:
            return t, users
    raise AssertionError("no lookup referenced by a fact table")


def test_near_matches_word_forms_and_single_typos_only():
    assert _near("diabete", "diabetic")            # same stem, other ending
    assert _near("femaile", "female")              # one typo
    assert not _near("pune", "punk")               # short words: exact only
    assert not _near("avastha", "avastin")         # different words sharing 5 letters
    assert not _near("kidney", "kitchen")


def test_value_containing_a_distinctive_question_word_is_found(retriever, catalog):
    lk, _ = _lookup_used_by_fact(catalog, retriever)
    col = lk.column(lk.label_column)
    saved, col.sample_values = col.sample_values, ["Type 9 Zylocarpine Mellitus"]
    try:
        cfg = retriever.cfg
        vi = ValueIndex(catalog, cfg.value_index_exclude_columns, cfg.value_common_token_min_tables)
        for q in ("how many patients have zylocarpine?", "patients with zylocarpines", "zylocarpne cases"):
            assert any(h.value == "Type 9 Zylocarpine Mellitus" for h in vi.search(q)), q
    finally:
        col.sample_values = saved


def test_schema_words_are_not_matched_loosely(retriever, catalog):
    vi = retriever.values
    word = next(w for w in sorted(vi.schema_words) if len(w) >= 7 and w.isalpha())
    assert vi.is_schema_word(word)
    lk, _ = _lookup_used_by_fact(catalog, retriever)
    col = lk.column(lk.label_column)
    variant = word[:-1] + ("x" if word[-1] != "x" else "y")          # one letter off
    saved, col.sample_values = col.sample_values, [variant.capitalize()]
    try:
        cfg = retriever.cfg
        vi2 = ValueIndex(catalog, cfg.value_index_exclude_columns, cfg.value_common_token_min_tables)
        assert not any(h.value == variant.capitalize() for h in vi2.search(f"show {word} records"))
    finally:
        col.sample_values = saved


def test_tables_that_use_a_matched_lookup_become_candidates(retriever, catalog):
    lk, users = _lookup_used_by_fact(catalog, retriever)
    col = lk.column(lk.label_column)
    saved, col.sample_values = col.sample_values, ["Zylocarpine Renal Syndrome"]
    old_values = retriever.values
    try:
        cfg = retriever.cfg
        retriever.values = ValueIndex(catalog, cfg.value_index_exclude_columns, cfg.value_common_token_min_tables)
        cands, hits, _ = retriever.candidates("patients with zylocarpine renal syndrome")
        pool = {c.fqn for c in cands}
        assert hits and hits[0].table == lk.fqn
        assert set(users[:3]) <= pool                 # every table recording that list is considered
    finally:
        col.sample_values = saved
        retriever.values = old_values


def test_columns_beyond_the_budget_are_listed_by_name(retriever, catalog, settings):
    budget = settings.retrieval.max_columns_per_table
    wide = next(t for t in catalog if t.role != TableRole.SYSTEM and len(t.columns) > budget + 5)
    ctx = retriever.build_context("show records", [wide.fqn], [], [])
    omitted = ctx.omitted_columns.get(wide.fqn)
    assert omitted and all(isinstance(c, str) for c in omitted)
    line = next(l for l in ctx.render().splitlines() if l.strip().startswith("other columns (usable; types not shown): "))
    assert all(f" {c}" in line or f"{c}," in line for c in omitted)
    assert not set(omitted) & set(ctx.columns[wide.fqn])


def test_value_hit_column_is_always_shown(retriever, catalog, settings):
    budget = settings.retrieval.max_columns_per_table
    wide = next(t for t in catalog if t.role != TableRole.SYSTEM and len(t.columns) > budget + 5)
    ctx0 = retriever.build_context("show records", [wide.fqn], [], [])
    hidden = ctx0.omitted_columns[wide.fqn][-1]
    from nl2sql.retrieval.index import ValueHit
    ctx = retriever.build_context("show records", [wide.fqn], [ValueHit(wide.fqn, hidden, "X", 1.0)], [])
    assert hidden in ctx.columns[wide.fqn]


class _Cur:
    def __init__(self, data):
        self.data, self.sql, self.rows = data, [], []

    def execute(self, q):
        self.sql.append(q)
        self.rows = next((rows for col, rows in self.data.items() if f'"{col}"::text AS v' in q), [])

    def fetchall(self):
        return self.rows

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Conn:
    def __init__(self, data):
        self.cur = _Cur(data)

    def cursor(self):
        return self.cur

    def rollback(self):
        pass


def test_text_sampling_is_bounded_and_skips_pii_and_free_text():
    cols = [Column("id", "integer", pk=True), Column("city", "character varying"),
            Column("first_name", "character varying", sensitivity=Sensitivity.PII),
            Column("notes", "text"), Column("ref_code", "character varying")]
    t = Table("s", "person_address", cols, role=TableRole.FACT)
    cat = Catalog({t.fqn: t})
    data = {"city": [("Pune", 40), ("Mumbai", 12)], "first_name": [("Asha", 1)],
            "notes": [("x" * 80, 1)], "ref_code": [(f"R{i:05d}", 1) for i in range(51)]}
    conn = _Conn(data)
    n = load_text_samples(conn, cat, exclude_columns=["notes"], sample_rows=5000)
    assert n == 1
    assert t.column("city").sample_values == ["Pune", "Mumbai"]
    assert not t.column("first_name").sample_values       # PII never sampled
    assert not t.column("notes").sample_values            # free text excluded
    assert not t.column("ref_code").sample_values         # unique codes are not categories
    selects = [q for q in conn.cur.sql if q.startswith("SELECT")]
    assert selects and all("LIMIT 5000" in q for q in selects)
    assert not any('"first_name"' in q or '"notes"' in q for q in selects)
    assert any(q.startswith("SET statement_timeout") for q in conn.cur.sql)


def test_generate_prompt_states_pii_access(settings, catalog, retriever):
    pipe = NL2SQLPipeline(settings, catalog, retriever, FakeLLM({}), None)
    ctx = retriever.build_context("x", [], [], [])
    allowed = pipe._generate_prompt(ctx, "q", [], [], UserContext("a", roles=frozenset({"admin"})))
    denied = pipe._generate_prompt(ctx, "q", [], [], UserContext("d", roles=frozenset({"doctor"})))
    assert "ACCESS: this user MAY see PII" in allowed
    assert "may NOT see PII" in denied


def test_prompts_cover_output_and_multiple_sources():
    assert "Keep what the user asks to see" in P.REWRITE_SYSTEM
    assert "6a." in P.GENERATE_SYSTEM and "more than one table" in P.GENERATE_SYSTEM
    assert "several tables" in P.SELECT_SYSTEM
    assert '"other columns"' in P.GENERATE_SYSTEM


def test_abbreviation_defined_in_one_list_names_the_phrase_in_others(retriever, catalog):
    lks = [t for t in catalog if t.role == TableRole.LOOKUP and t.label_column]
    a, b = lks[0], lks[1]
    ca, cb = a.column(a.label_column), b.column(b.label_column)
    saved = ca.sample_values, cb.sample_values
    ca.sample_values, cb.sample_values = ["Zylo Quarn Vexitis (ZQV)"], ["Zylo Quarn Vexitis", "Zany Quiet Valley"]
    try:
        cfg = retriever.cfg
        vi = ValueIndex(catalog, cfg.value_index_exclude_columns, cfg.value_common_token_min_tables)
        found = {(h.table, h.value) for h in vi.search("patients with zqv")}
        assert (a.fqn, "Zylo Quarn Vexitis (ZQV)") in found and (b.fqn, "Zylo Quarn Vexitis") in found
        assert (b.fqn, "Zany Quiet Valley") not in found      # same initials, not the defined phrase
    finally:
        ca.sample_values, cb.sample_values = saved


def test_hidden_link_columns_keep_their_target(retriever, catalog, settings):
    budget = settings.retrieval.max_columns_per_table
    for t in catalog:
        if t.role == TableRole.SYSTEM or len(t.columns) <= budget + 5:
            continue
        ctx = retriever.build_context("show records", [t.fqn], [], [])
        hidden = set(ctx.omitted_columns.get(t.fqn, []))
        fk = next((f for f in t.foreign_keys if len(f.columns) == 1 and f.columns[0] in hidden
                   and f.role.value != "audit"), None)
        if fk:
            assert f"{fk.columns[0]} (-> {fk.ref_fqn}.{fk.ref_columns[0]}" in ctx.render()
            return
    raise AssertionError("no wide table with a hidden link column")


def test_join_rule_allows_column_links():
    assert '"-> table.column"' in P.GENERATE_SYSTEM and "unanswerable for lack of a join" in P.GENERATE_SYSTEM


def test_glossary_definitions_reach_search_and_prompts(settings, catalog, retriever):
    from nl2sql.retrieval.text import Glossary, tokenize
    from nl2sql.llm.base import FakeLLM
    from nl2sql.pipeline.orchestrator import NL2SQLPipeline
    g = Glossary(definitions={"zorbic details": "the quentar records and the pulvane records"})
    assert g.define("show the zorbic details of patient x") == [("zorbic details", "the quentar records and the pulvane records")]
    assert g.define("zorbic patients") == []                         # every word of the term is needed
    assert set(tokenize("quentar pulvane")) <= set(g.expand_query("zorbic details please"))
    saved = retriever.glossary
    retriever.glossary = g
    try:
        pipe = NL2SQLPipeline(settings, catalog, retriever, FakeLLM({}), None)
        assert "TERMS" in pipe._terms("zorbic details of anyone") and pipe._terms("anything else") == ""
    finally:
        retriever.glossary = saved
