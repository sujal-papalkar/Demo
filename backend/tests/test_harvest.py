"""Test-set tooling (harvest / promote / compare) and the model-call budget."""
import json

import yaml

from nl2sql.evaluation import harvest as hv
from nl2sql.evaluation.runner import ADMIN, Case, load_cases
from nl2sql.llm.base import FakeLLM
from nl2sql.pipeline.orchestrator import NL2SQLPipeline
from nl2sql.safety.policy import UserContext


def _rec(ts, q, sid="s1", user="u1", status="ok", sql="SELECT 1", **kw):
    return {"ts": ts, "request_id": f"r-{ts[-6:]}", "session_id": sid, "user_id": user, "roles": ["admin"],
            "question": q, "status": status, "sql": sql, "tables": ["public.patient_master"],
            "row_count": 3, **kw}


def _write_usage(dir_, records):
    dir_.mkdir(parents=True, exist_ok=True)
    (dir_ / "usage-2026-12.jsonl").write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")


def test_harvest_builds_reviewable_drafts_with_history(tmp_path):
    logs, golden, cand = tmp_path / "logs", tmp_path / "golden.yaml", tmp_path / "candidates.yaml"
    golden.write_text(yaml.safe_dump([{"id": "g1", "category": "x", "question": "Already  known?"}]),
                      encoding="utf-8")
    _write_usage(logs, [
        _rec("2026-12-05T10:00:00.000+05:30", "list of patient who live in pune"),
        _rec("2026-12-05T10:01:00.000+05:30", "name those patient", sql="SELECT p.first_name\nFROM t p",
             standalone_question="What are the names of the patients who live in Pune?"),
        # same session, rephrased by the rewrite but not a follow-up (adds no earlier words)
        _rec("2026-12-05T10:01:30.000+05:30", "how many female patients",
             standalone_question="Count the female patients."),
        # newer records carry the rewrite's own judgement
        _rec("2026-12-05T10:01:40.000+05:30", "and by gender?", standalone_question="Patients in Pune by gender",
             is_followup=True),
        _rec("2026-12-05T10:02:00.000+05:30", "already known?", sid="s2"),
        _rec("2026-12-05T10:03:00.000+05:30", "how many tables?", sid="s3", user="eval-user"),
        _rec("2026-12-05T10:04:00.000+05:30", "patients with xyz", sid="s4", status="unanswerable", sql=None),
        _rec("2026-12-05T10:05:00.000+05:30", None, sid="s5"),
    ])
    out = hv.harvest(logs, golden, cand)
    assert out["new_drafts"] == 5 and out["skipped_known"] == 1
    assert out["skipped_excluded_user"] == 1 and out["skipped_no_question"] == 1
    text = cand.read_text(encoding="utf-8")
    assert text.startswith("# Draft test cases")
    drafts = yaml.safe_load(text)
    follow = next(d for d in drafts if d["question"] == "name those patient")
    assert follow["history"] == ["list of patient who live in pune"] and follow["category"] == "follow_up"
    unrelated = next(d for d in drafts if d["question"] == "how many female patients")
    assert "history" not in unrelated                       # same session, but not a follow-up
    flagged = next(d for d in drafts if d["question"] == "and by gender?")
    assert flagged["history"][-1] == "how many female patients"
    assert follow["gold_sql"].startswith("SELECT p.first_name") and follow["review"]["reviewed"] is False
    un = next(d for d in drafts if d["question"] == "patients with xyz")
    assert un["expect"] == "unanswerable" and "gold_sql" not in un
    # a second harvest adds nothing new
    assert hv.harvest(logs, golden, cand)["new_drafts"] == 0
    # drafts minus the review block load as eval cases
    for d in drafts:
        Case(**{k: v for k, v in d.items() if k != "review"})


class _Validator:
    def validate(self, sql, user):
        if "DROP" in sql:
            raise ValueError("not read only")


def test_promote_moves_only_reviewed_valid_cases(tmp_path):
    golden, cand = tmp_path / "golden.yaml", tmp_path / "candidates.yaml"
    golden.write_text("# hand written\n- id: g1\n  category: x\n  question: q?\n", encoding="utf-8")
    base = {"category": "count", "expect": "ok", "tables": ["public.patient_master"]}
    cand.write_text(yaml.safe_dump([
        {"id": "h1", "question": "a?", "gold_sql": "SELECT 1", **base, "review": {"reviewed": True}},
        {"id": "h2", "question": "b?", "gold_sql": "DROP TABLE x", **base, "review": {"reviewed": True}},
        {"id": "h3", "question": "c?", "gold_sql": "SELECT 3", **base, "review": {"reviewed": False}},
        {"id": "h4", "question": "d?", **base, "review": {"drop": True}},
        {"id": "h5", "question": "e?", **base, "review": {"reviewed": True}},           # ok without SQL
    ]), encoding="utf-8")
    out = hv.promote(cand, golden, _Validator(), ADMIN)
    assert out["promoted"] == 1 and out["dropped"] == 1 and out["pending"] == 3
    assert {f["id"] for f in out["failed"]} == {"h2", "h5"}
    text = golden.read_text(encoding="utf-8")
    assert text.startswith("# hand written")                     # existing file kept as written
    ids = [c.id for c in load_cases(golden)]
    assert ids == ["g1", "h1"]
    left = yaml.safe_load(cand.read_text(encoding="utf-8"))
    assert [c["id"] for c in left] == ["h2", "h3", "h5"]
    assert "promote_error" in left[0]["review"]


def test_compare_lists_fixed_and_broken_cases(tmp_path):
    old = {"pass_rate": 0.5, "p50_ms": 9000, "rows": [{"id": "a", "pass": True}, {"id": "b", "pass": False},
                                                      {"id": "c", "pass": True}]}
    new = {"pass_rate": 0.67, "p50_ms": 8000, "rows": [{"id": "a", "pass": False}, {"id": "b", "pass": True},
                                                       {"id": "d", "pass": True}]}
    (tmp_path / "e2e-1.json").write_text(json.dumps(old), encoding="utf-8")
    (tmp_path / "e2e-2.json").write_text(json.dumps(new), encoding="utf-8")
    (tmp_path / "e2e-real-3.json").write_text(json.dumps(new), encoding="utf-8")   # other report family
    paths = hv.latest_reports(tmp_path, "e2e")
    assert [p.name for p in paths] == ["e2e-1.json", "e2e-2.json"]
    out = hv.compare(*paths)
    assert out["fixed"] == ["b"] and out["broken"] == ["a"]
    assert out["new_cases"] == ["d"] and out["removed_cases"] == ["c"]
    assert out["summary"]["pass_rate"]["change"] == 0.17


def test_call_budget_stops_repairs(settings, catalog, retriever):
    s = settings.model_copy(deep=True)
    s.llm.max_llm_calls = 3
    s.retrieval.llm_table_selection = False
    bad = {"status": "ok", "sql": "SELECT no_such_column FROM public.patient_master", "explanation": "",
           "assumptions": [], "clarifying_question": "", "options": []}
    llm = FakeLLM({"generate": lambda p: bad, "repair": lambda p: bad})
    r = NL2SQLPipeline(s, catalog, retriever, llm, None).ask("q", UserContext("a", frozenset({"admin"})), "b1")
    assert r.status == "error"
    assert s.security.max_repair_attempts >= 2    # without the budget there would be 3 attempts
    assert len(llm.calls) == 2 == r.usage["llm_calls"]    # one call is always kept for the answer
