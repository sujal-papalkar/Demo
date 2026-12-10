"""Phases 2-6: concept catalog, question understanding, extra result checks, feedback, embeddings.
Fixtures are derived from the catalog's metadata; nothing names a business table."""
import json

import pytest

from nl2sql.catalog.concepts import (Concept, ConceptStore, build_attributes, build_concepts, build_families,
                                     load_concepts, save_generated)
from nl2sql.execution.executor import QueryResult
from nl2sql.llm.base import FakeLLM
from nl2sql.pipeline.orchestrator import NL2SQLPipeline
from nl2sql.pipeline.verify import ResultVerifier
from nl2sql.safety.policy import UserContext

ADMIN = UserContext("a", roles=frozenset({"admin"}))


# ------------------------------------------------------------------ phase 3: concepts
def test_families_group_one_record_per_module_or_stage(settings, catalog):
    fams = build_families(catalog, settings.concepts)
    assert fams, "the catalog has parallel tables"
    for f in fams:
        assert 2 <= len(f.sources) <= settings.concepts.family_max_size
        keys = {(s.split(".")[0], next((w for w in s.split(".")[1].split("_") if w in settings.concepts.stage_words), ""))
                for s in f.sources}
        assert len(keys) > 1                                  # never two tables of the same module and stage


def test_attributes_validate_and_render(settings, catalog, retriever):
    attrs = build_attributes(catalog, settings.concepts)
    assert attrs and all("{a}" in a.snippet for a in attrs)
    store = ConceptStore(attrs, catalog, settings.concepts)
    pipe = NL2SQLPipeline(settings, catalog, retriever, FakeLLM({}), None)
    assert store.validate(pipe.validator, ADMIN) == []        # every generated snippet is valid SQL
    a = attrs[0]
    text = store.render([a.entity], f"show the {a.words[0]} of everyone")
    assert "CONCEPTS" in text and a.snippet.replace("{a}", "p") in text


def test_attribute_snippets_have_a_form_without_personal_data(settings, catalog):
    attrs = build_attributes(catalog, settings.concepts)
    store = ConceptStore(attrs, catalog, settings.concepts)
    for a in attrs:
        safe = store.without_pii(a)
        assert safe is None or not store._personal(a, safe)       # never reads a PII column
    mixed = [a for a in attrs if store.without_pii(a) not in (None, a.snippet)]
    if not mixed:
        pytest.skip("no attribute mixes personal and plain columns")
    text = store.render([mixed[0].entity], " ".join(mixed[0].words))
    assert "may NOT see PII" in text


def test_expand_falls_back_to_the_entity_of_an_asked_attribute(settings, catalog):
    attrs = build_attributes(catalog, settings.concepts)
    store = ConceptStore(attrs, catalog, settings.concepts)
    a = attrs[0]
    assert a.entity in store.expand([], f"what is the {a.words[0]} of zzqx")
    assert store.expand([], "zzqx qqxz") == []


def test_expand_adds_siblings_within_the_named_scope(settings, catalog):
    fams = [f for f in build_families(catalog, settings.concepts) if len({s.split(".")[0] for s in f.sources}) > 1]
    if not fams:
        pytest.skip("no cross-module family")
    f = fams[0]
    store = ConceptStore(fams, catalog, settings.concepts)
    first = f.sources[0]
    assert set(f.sources) <= set(store.expand([first], "how many records"))
    mod = first.split(".")[0]
    scoped = store.expand([first], f"how many records in {mod}")
    assert all(t.split(".")[0] == mod for t in scoped)


def test_curated_concepts_override_the_draft(tmp_path, settings, catalog):
    gen, cur = tmp_path / "gen.yaml", tmp_path / "cur.yaml"
    concepts = build_concepts(catalog, settings.concepts)
    save_generated(concepts, gen)
    name = concepts[0].name
    cur.write_text(f"- name: {json.dumps(name)}\n  disabled: true\n"
                   f"- name: extra\n  kind: family\n  sources: {json.dumps(concepts[0].sources)}\n", encoding="utf-8")
    merged = load_concepts(gen, cur)
    names = {c.name for c in merged}
    assert name not in names and "extra" in names


# ------------------------------------------------------------------ phase 5: understanding
def _gen(sql="", status="ok"):
    return {"status": status, "sql": sql, "explanation": "", "assumptions": [], "clarifying_question": "",
            "options": []}


def test_understanding_terms_reach_retrieval_and_the_prompt(settings, catalog, retriever):
    s = settings.model_copy(deep=True)
    s.understand.enabled = True
    s.retrieval.llm_table_selection = False
    lk = next(t for t in catalog if t.role.value == "lookup" and t.label_column
              and t.column(t.label_column).sample_values)
    value = lk.column(lk.label_column).sample_values[0]
    seen = {}
    llm = FakeLLM({
        "rewrite": lambda p: {"standalone_question": "q", "is_followup": False, "builds_on_previous_sql": False,
                              "intent": "count", "requested_output": "number of records",
                              "search_terms": [value]},
        "generate": lambda p: seen.setdefault("prompt", p) and _gen("SELECT COUNT(1) AS n"),
        "answer": lambda p: {"answer": "ok"}})
    r = NL2SQLPipeline(s, catalog, retriever, llm, None).ask("how many zzqx", ADMIN, "u1")
    assert r.understood["search_terms"] == [value] and r.understood["intent"] == "count"
    assert "FIRST READING" in seen["prompt"] and value in seen["prompt"]
    assert any(h.value == value for h in retriever.candidates(f"how many zzqx {value}")[1])


# ------------------------------------------------------------------ phase 4: more checks
def _parent_child(catalog):
    for t in catalog:
        for fk in t.foreign_keys:
            p = catalog.tables.get(fk.ref_fqn)
            if (fk.role.value == "entity" and p is not None and p.fqn != t.fqn and len(fk.columns) == 1
                    and p.primary_key):
                return p, t, fk
    pytest.skip("no parent/child pair")


def test_fan_out_flags_count_of_parent_after_joining_children(settings, catalog, retriever):
    p, c, fk = _parent_child(catalog)
    pk = p.primary_key[0]
    v = ResultVerifier(catalog, retriever, settings.verify)
    sql = f"SELECT COUNT(a.{pk}) FROM {p.fqn} a JOIN {c.fqn} b ON b.{fk.columns[0]} = a.{pk}"
    assert v.fan_out(sql).kind == "fan_out"
    assert v.fan_out(sql.replace(f"COUNT(a.{pk})", f"COUNT(DISTINCT a.{pk})")) is None
    assert v.fan_out(f"SELECT COUNT(a.{pk}) FROM {p.fqn} a") is None


def test_unused_values_flags_a_named_value_the_sql_ignores(settings, catalog, retriever):
    from nl2sql.retrieval.index import ValueHit
    lk = next(t for t in catalog if t.role.value == "lookup" and t.label_column)
    hit = ValueHit(lk.fqn, lk.label_column, "Zorblax Quentaria", 1.2, ("zorblax", "quentaria"))
    v = ResultVerifier(catalog, retriever, settings.verify)
    assert v.unused_values("SELECT 1", [hit]).kind == "unused_values"
    assert v.unused_values(f"SELECT 1 FROM {lk.fqn} l WHERE l.{lk.label_column} ILIKE '%zorblax%'", [hit]) is None


def test_missing_names_uses_the_requested_output(settings, catalog, retriever):
    v = ResultVerifier(catalog, retriever, settings.verify)
    assert v.missing_names("list them", ["patient_id"], 2, True, requested="patient names").kind == "missing_names"
    assert v.missing_names("list them", ["patient_id"], 2, True, requested="patient ids") is None


# ------------------------------------------------------------------ phase 2: feedback
def test_feedback_api_and_examples_review(monkeypatch, tmp_path, settings, catalog, retriever):
    import nl2sql.api.app as api
    from fastapi.testclient import TestClient
    from nl2sql.evaluation import examples_review as er
    from nl2sql.observability import UsageTracker

    s = settings.model_copy(deep=True)
    s.observability.log_dir = str(tmp_path)
    tracker = UsageTracker(s)
    pipe = NL2SQLPipeline(s, catalog, retriever, FakeLLM({}), None, tracker=tracker)
    monkeypatch.setattr(api, "build_pipeline", lambda st, execute=True: pipe)
    monkeypatch.setenv("NL2SQL_GATEWAY_TOKEN", "t")
    h = {"X-Gateway-Token": "t", "X-User-Id": "7", "X-Clinic-Ids": "1"}
    with TestClient(api.app) as client:
        assert client.post("/v1/feedback", json={"request_id": "r1", "rating": "up"}, headers=h).json()["ok"]
        assert client.post("/v1/feedback", json={"request_id": "r2", "rating": "meh"}, headers=h).status_code == 422
        assert client.post("/v1/feedback", json={"request_id": "bad id!", "rating": "up"}, headers=h).status_code == 422
    # a usage record for r1 by the same user, and one for r3 rated by someone else
    t = next(t for t in catalog if t.role.value == "fact").fqn
    usage = [{"ts": "2026-12-06T10:00:00+05:30", "request_id": "r1", "user_id": "7", "status": "ok",
              "question": "how many rows", "standalone_question": "how many rows", "sql": f"SELECT COUNT(*) FROM {t}",
              "tables": [t]},
             {"ts": "2026-12-06T10:01:00+05:30", "request_id": "r3", "user_id": "8", "status": "ok",
              "question": "other", "sql": "SELECT 1", "tables": []}]
    (tmp_path / "usage-2026-12.jsonl").write_text("\n".join(json.dumps(u) for u in usage), encoding="utf-8")
    tracker.record_feedback(request_id="r3", user_id="7", rating="up")      # not the asker: ignored
    out_path, ex_path = tmp_path / "cands.yaml", tmp_path / "examples.yaml"
    ex_path.write_text("# header\n[]\n", encoding="utf-8")
    assert er.review(tmp_path, ex_path, out_path)["new_candidates"] == 1
    text = out_path.read_text(encoding="utf-8").replace("approved: false", "approved: true")
    out_path.write_text(text, encoding="utf-8")
    res = er.approve(out_path, ex_path, pipe.validator, ADMIN)
    assert res["added"] == 1 and "how many rows" in ex_path.read_text(encoding="utf-8")
    assert ex_path.read_text(encoding="utf-8").startswith("# header")


# ------------------------------------------------------------------ phase 6: embeddings
def test_cached_embedder_caches_schema_text_only(tmp_path):
    from nl2sql.retrieval.embeddings import CachedEmbedder

    class Inner:
        calls = 0

        def embed(self, texts):
            Inner.calls += 1
            return [[float(len(t))] for t in texts]

    e = CachedEmbedder(Inner(), tmp_path / "emb.json")
    assert e.embed(["a", "bb"]) == [[1.0], [2.0]]
    e2 = CachedEmbedder(Inner(), tmp_path / "emb.json")
    assert e2.embed(["a", "bb"]) == [[1.0], [2.0]] and Inner.calls == 1     # from disk
    e2.embed(["question"])                                                   # not cached
    assert "question" not in (tmp_path / "emb.json").read_text() and Inner.calls == 2


# ------------------------------------------------------------------ word roots, vector similarity
def test_by_root_finds_stored_values_sharing_a_word_root(retriever):
    vi = retriever.values
    pick = next((e, w) for e in vi.entries for w in e[3]
                if len(w) >= 7 and w.isalpha() and not vi.is_schema_word(w)
                and len(vi.by_root([w[:5] + "qqx"])) <= 12)
    (fqn, col, val, _), word = pick
    hits = vi.by_root([word[:5] + "qqx"])                 # another word with the same root
    assert any(h.value == val and h.source == "root" for h in hits)
    assert vi.by_root(["zzqxv"]) == []


class _FakeEmbedder:
    """'zzqx' in a text points the same way as the first label; everything else is orthogonal."""
    def __init__(self, first):
        self.first = first

    def embed(self, texts):
        return [[1.0, 0.0] if ("zzqx" in t.lower() or t == self.first) else [0.0, 1.0] for t in texts]


def _semantic_retriever(settings, catalog, retriever):
    from nl2sql.retrieval.embeddings import SemanticValueIndex
    from nl2sql.retrieval.retriever import SchemaRetriever
    lk = next(catalog.tables[f] for f in retriever.used_by
              if catalog.tables[f].label_column and catalog.tables[f].column(catalog.tables[f].label_column).sample_values)
    vals = lk.column(lk.label_column).sample_values[:3]
    idx = SemanticValueIndex(_FakeEmbedder(vals[0]), [(lk.fqn, lk.label_column, v) for v in vals])
    r = SchemaRetriever(catalog, settings.retrieval, retriever.glossary, semantic_values=idx)
    return r, lk, vals[0]


def test_semantic_values_reach_candidates_and_context(settings, catalog, retriever):
    r, lk, value = _semantic_retriever(settings, catalog, retriever)
    cands, hits, _ = r.candidates("how many zzqx")
    sem = [h for h in hits if h.source == "semantic"]
    assert [h.value for h in sem] == [value]              # the orthogonal labels are not added
    assert any(t in {c.fqn for c in cands} for t in r.used_by[lk.fqn])
    ctx = r.build_context("how many zzqx", [r.used_by[lk.fqn][0]], hits, [])
    assert "CLOSE IN MEANING" in ctx.render() and value in ctx.render()
    v = ResultVerifier(catalog, r, settings.verify)
    assert v.unused_values("SELECT 1", hits) is None      # similarity never counts as naming a value


def test_empty_result_offers_related_stored_values(settings, catalog, retriever):
    r, lk, value = _semantic_retriever(settings, catalog, retriever)
    _, hits, _ = r.candidates("how many zzqx")
    v = ResultVerifier(catalog, r, settings.verify)
    lines, tables = v.related_values("SELECT 1 WHERE 'qqq' = 'qqq'", hits, "how many zzqx")
    assert any(value in ln for ln in lines) and lk.fqn in tables
    assert set(r.used_by[lk.fqn][:1]) <= set(tables)


# ------------------------------------------------------------------ checks before execution
def test_unknown_joins_flags_joins_without_a_relationship(settings, catalog, retriever):
    p, c, fk = _parent_child(catalog)
    pk = p.primary_key[0]
    v = ResultVerifier(catalog, retriever, settings.verify)
    good = f"SELECT 1 FROM {c.fqn} b JOIN {p.fqn} a ON b.{fk.columns[0]} = a.{pk}"
    assert v.unknown_joins(good) is None
    other = next((x.name for x in c.columns if x.name not in (fk.columns[0], pk) and not x.is_array
                  and not any(f.columns == [x.name] for f in c.foreign_keys)), None)
    if other is None:
        pytest.skip("no plain column to misuse")
    assert v.unknown_joins(good.replace(f"b.{fk.columns[0]}", f"b.{other}")).kind == "unknown_join"


def test_intent_mismatch_count_versus_list(settings, catalog, retriever):
    t = next(t for t in catalog if t.role.value == "fact")
    col = t.columns[0].name
    v = ResultVerifier(catalog, retriever, settings.verify)
    assert v.intent_mismatch(f"SELECT a.{col} FROM {t.fqn} a", "count").kind == "intent_mismatch"
    assert v.intent_mismatch(f"SELECT COUNT(DISTINCT a.{col}) FROM {t.fqn} a", "count") is None
    assert v.intent_mismatch(f"SELECT COUNT(*) FROM {t.fqn} a", "list").kind == "intent_mismatch"
    assert v.intent_mismatch(f"SELECT a.{col}, COUNT(*) FROM {t.fqn} a GROUP BY a.{col}", "list") is None
