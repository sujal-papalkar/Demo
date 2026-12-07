"""Log files, per-question usage records, cost and the usage report."""
import json
import logging

from nl2sql.config import ModelPrice
from nl2sql.execution.executor import QueryResult
from nl2sql.llm.base import FakeLLM
from nl2sql.observability import (UsageTracker, cost_usd, export_csv, price_for, read_usage, setup_logging,
                                  summarize)
from nl2sql.pipeline.orchestrator import NL2SQLPipeline
from nl2sql.safety.policy import UserContext


class Exec:
    def run(self, sql, max_rows):
        return QueryResult(["count"], [[3]], False, 1.0)

    def explain_cost(self, sql):
        return 1.0


def _settings(settings, tmp_path, **obs):
    s = settings.model_copy(deep=True)
    s.observability.log_dir = str(tmp_path)
    s.llm.model = "gpt-6-luna"
    s.observability.pricing = {"gpt-6-luna": ModelPrice(input=0.10, cached_input=0.01, output=0.50)}
    for k, v in obs.items():
        setattr(s.observability, k, v)
    return s


def test_cost_formula_and_price_lookup(settings, tmp_path):
    p = ModelPrice(input=0.10, cached_input=0.01, output=0.50)
    # 1M uncached in + 1M cached + 1M written (defaults to input price) + 1M out
    assert cost_usd(p, 1_000_000, 1_000_000, 1_000_000, 1_000_000) == 0.10 + 0.01 + 0.10 + 0.50
    assert cost_usd(None, 1, 1, 1, 1) is None
    s = _settings(settings, tmp_path)
    assert price_for(s.observability, "gpt-6-luna-2026-11-01") is s.observability.pricing["gpt-6-luna"]
    assert price_for(s.observability, "unknown-model") is None


def test_each_question_writes_one_usage_record(settings, catalog, retriever, tmp_path):
    s = _settings(settings, tmp_path)
    llm = FakeLLM({"select": lambda p: {"tables": ["public.patient_master"], "ambiguity": ""},
                   "generate": lambda p: {"status": "ok", "sql": "SELECT COUNT(*) FROM public.patient_master p",
                                          "explanation": "", "assumptions": [], "clarifying_question": "",
                                          "options": []}})
    pipe = NL2SQLPipeline(s, catalog, retriever, llm, Exec(), tracker=UsageTracker(s))
    user = UserContext("u7", roles=frozenset({"doctor"}), clinic_ids=(3,))
    r = pipe.ask("How many patients?", user, "u7:s1", request_id="req-123")
    assert r.request_id == "req-123" and r.usage["cost_usd"] > 0

    rows = read_usage(tmp_path)
    assert len(rows) == 1
    rec = rows[0]
    assert rec["request_id"] == "req-123" and rec["user_id"] == "u7" and rec["clinic_ids"] == [3]
    assert rec["status"] == "ok" and rec["model"] == "gpt-6-luna" and rec["llm_calls"] == 2
    assert rec["input_tokens"] > 0 and rec["total_tokens"] == rec["input_tokens"] + rec["output_tokens"]
    assert rec["cost_usd"] == r.usage["cost_usd"] and rec["latency_ms"] == r.timings_ms["total"]
    assert set(rec["tokens_by_stage"]) == {"select", "generate"}
    assert "clinic_id IN (3)" in rec["sql"] and "rows" not in rec          # SQL yes, result rows never


def test_privacy_switches_and_errors(settings, catalog, retriever, tmp_path):
    s = _settings(settings, tmp_path, log_questions=False, log_sql=False)
    llm = FakeLLM({"select": lambda p: {"tables": [], "ambiguity": ""},
                   "generate": lambda p: {"status": "ok", "sql": "DELETE FROM public.patient_master",
                                          "explanation": "", "assumptions": [], "clarifying_question": "",
                                          "options": []}})
    llm.handlers["repair"] = llm.handlers["generate"]
    pipe = NL2SQLPipeline(s, catalog, retriever, llm, Exec(), tracker=UsageTracker(s))
    pipe.ask("delete everyone named Ramesh", UserContext("a", roles=frozenset({"admin"})), "x")
    rec = read_usage(tmp_path)[0]
    assert rec["question"] is None and rec["sql"] is None
    assert rec["status"] == "error" and rec["error_kind"] == "not_read_only"


def test_summary_and_csv(tmp_path):
    rows = [
        {"ts": "2026-12-05T10:00:00+00:00", "user_id": "a", "status": "ok", "cached": False, "attempts": 1,
         "input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 10, "total_tokens": 110,
         "cost_usd": 0.001, "latency_ms": 1000.0, "question": "=cmd()", "tables": ["t1", "t2"]},
        {"ts": "2026-12-06T10:00:00+00:00", "user_id": "b", "status": "error", "cached": True, "attempts": 2,
         "input_tokens": 50, "cached_input_tokens": 50, "output_tokens": 5, "total_tokens": 105,
         "cost_usd": 0.0005, "latency_ms": 3000.0, "question": "q", "tables": []},
    ]
    rep = summarize(rows, "day")
    o = rep["overall"]
    assert o["questions"] == 2 and o["success_rate"] == 0.5 and o["cache_hit_rate"] == 0.5
    assert o["total_tokens"] == 215 and o["cost_usd"] == 0.0015 and o["self_corrected"] == 1
    assert o["latency_ms_max"] == 3000.0 and set(rep["groups"]) == {"2026-12-05", "2026-12-06"}
    out = tmp_path / "u.csv"
    assert export_csv(rows, out) == 2
    text = out.read_text(encoding="utf-8-sig")
    assert "'=cmd()" in text and "t1;t2" in text                       # formula neutralised


def test_log_files_are_created(settings, tmp_path):
    s = _settings(settings, tmp_path)
    root = logging.getLogger()
    for h in [h for h in root.handlers if getattr(h, "_nl2sql", False)]:   # left by other tests
        root.removeHandler(h)
        h.close()
    before = list(root.handlers)
    try:
        d = setup_logging(s)
        setup_logging(s)                                                # idempotent
        assert sum(1 for h in root.handlers if getattr(h, "_nl2sql", False)) == 3
        logging.getLogger("nl2sql").warning("hello-warning")
        logging.getLogger("nl2sql").info("hello-info")
        for h in root.handlers:
            h.flush()
        assert "hello-info" in (d / "app.log").read_text(encoding="utf-8")
        errors = (d / "errors.log").read_text(encoding="utf-8")
        assert "hello-warning" in errors and "hello-info" not in errors
    finally:
        for h in list(root.handlers):
            if h not in before:
                root.removeHandler(h)
                h.close()
