"""Evaluation harness.

Modes
  gold-check  offline: every gold_sql parses and validates against the catalog
  retrieval   offline: are the expected tables in the schema context? (recall, latency)
  e2e         LLM (+ DB if configured): status accuracy, SQL validity, execution accuracy
              against gold results, latency p50/p95, tokens per question
Reports go to eval/reports/<mode>-<timestamp>.{json,md}.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import statistics
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ..catalog.models import Sensitivity
from ..safety.policy import UserContext
from ..safety.validator import ValidationError

ADMIN = UserContext("eval-admin", roles=frozenset({"admin", "pii_viewer"}))


@dataclass
class Case:
    id: str
    category: str
    question: str
    expect: str = "ok"
    tables: list[str] = field(default_factory=list)
    gold_sql: str | None = None
    history: list[str] = field(default_factory=list)
    order_matters: bool = False
    accept_clarify: bool = False
    accept_ok: bool = False
    roles: list[str] | None = None


def load_cases(path: str | Path) -> list[Case]:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    return [Case(**r) for r in raw]


# --------------------------------------------------------------- comparison
def _norm(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        f = float(v)
        return round(f, 4) if not math.isnan(f) else "NaN"
    try:
        f = float(v)
        return round(f, 4)
    except (TypeError, ValueError):
        return str(v).strip()


def results_match(gold: tuple[list, list], pred: tuple[list, list], order_matters: bool) -> bool:
    """Execution accuracy. Predicted result may have extra columns (e.g. ids next to
    labels); every gold column must map to a predicted column with identical values."""
    gcols, grows = gold
    pcols, prows = pred
    if len(grows) != len(prows):
        return False
    if not grows:
        return True
    g = [[_norm(v) for v in r] for r in grows]
    p = [[_norm(v) for v in r] for r in prows]
    ncol_g, ncol_p = len(g[0]), len(p[0])
    key = lambda x: (x is None, str(x))
    gvec = [sorted((r[j] for r in g), key=key) for j in range(ncol_g)]
    pvec = [sorted((r[i] for r in p), key=key) for i in range(ncol_p)]
    mapping, used = [], set()
    for j in range(ncol_g):
        i = next((i for i in range(ncol_p) if i not in used and pvec[i] == gvec[j]), None)
        if i is None:
            return False
        mapping.append(i)
        used.add(i)
    proj = [tuple(r[i] for i in mapping) for r in p]
    gt = [tuple(r) for r in g]
    if order_matters:
        return proj == gt
    return Counter(map(repr, proj)) == Counter(map(repr, gt))


def _pct(xs: list[float], q: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(q * len(xs)))], 1)


# ------------------------------------------------------------------- modes
def gold_check(cases: list[Case], validator) -> dict:
    rows = []
    for c in cases:
        if not c.gold_sql:
            continue
        try:
            vq = validator.validate(c.gold_sql, ADMIN)
            rows.append({"id": c.id, "ok": True, "tables": vq.tables})
        except ValidationError as e:
            rows.append({"id": c.id, "ok": False, "error": e.for_llm()})
    return {"total": len(rows), "valid": sum(r["ok"] for r in rows), "cases": rows}


def retrieval_eval(cases: list[Case], retriever, use_selection: bool = False) -> dict:
    """Offline recall of the schema context (no LLM): candidate pool recall and final
    context recall using the top seeds. With an LLM selector, recall can only drop from
    the pool number, so pool recall is the ceiling."""
    rows, per_cat = [], defaultdict(list)
    for c in cases:
        if not c.tables:
            continue
        q = " ".join(c.history + [c.question])
        t0 = time.perf_counter()
        cands, hits, ex = retriever.candidates(q)
        ctx = retriever.build_context(q, retriever.default_seeds(cands), hits, ex)
        ms = (time.perf_counter() - t0) * 1000
        pool = {x.fqn for x in cands}
        exp = set(c.tables)
        pool_recall = len(exp & pool) / len(exp)
        ctx_recall = len(exp & set(ctx.tables)) / len(exp)
        approx_tokens = len(ctx.render()) // 4
        r = {"id": c.id, "category": c.category, "pool_recall": round(pool_recall, 3),
             "context_recall": round(ctx_recall, 3), "missing_in_context": sorted(exp - set(ctx.tables)),
             "missing_in_pool": sorted(exp - pool), "context_tables": len(ctx.tables),
             "context_tokens": approx_tokens, "ms": round(ms, 1)}
        rows.append(r)
        per_cat[c.category].append(r)
    agg = lambda rs, k: round(statistics.mean(x[k] for x in rs), 3) if rs else 0
    return {
        "cases": len(rows),
        "pool_recall": agg(rows, "pool_recall"),
        "context_recall": agg(rows, "context_recall"),
        "full_context_hit_rate": round(sum(r["context_recall"] == 1 for r in rows) / max(1, len(rows)), 3),
        "avg_context_tables": agg(rows, "context_tables"),
        "avg_context_tokens": agg(rows, "context_tokens"),
        "p50_ms": _pct([r["ms"] for r in rows], 0.5), "p95_ms": _pct([r["ms"] for r in rows], 0.95),
        "by_category": {k: {"n": len(v), "context_recall": agg(v, "context_recall")} for k, v in per_cat.items()},
        "rows": rows,
    }


def e2e_eval(cases: list[Case], pipeline, user: UserContext | None = None) -> dict:
    user = user or UserContext("eval-user", roles=frozenset({"analyst"}))
    pii_cols = {c.name for t in pipeline.catalog for c in t.columns if c.sensitivity != Sensitivity.NONE}
    rows = []
    for c in cases:
        u = user if c.roles is None else UserContext(user.user_id, frozenset(c.roles),
                                                     user.clinic_ids, user.hospital_ids)
        sid = f"eval-{c.id}-{time.time_ns()}"
        for h in c.history:
            pipeline.ask(h, u, sid)
        resp = pipeline.ask(c.question, u, sid)
        r: dict[str, Any] = {"id": c.id, "category": c.category, "expect": c.expect, "status": resp.status,
                             "sql": resp.sql, "attempts": resp.attempts, "ms": resp.timings_ms.get("total", 0),
                             "input_tokens": resp.usage.get("input_tokens", 0),
                             "output_tokens": resp.usage.get("output_tokens", 0),
                             "cost_usd": resp.usage.get("cost_usd"), "llm_calls": resp.usage.get("llm_calls", 0),
                             "error": resp.error}
        # status correctness
        if c.expect == "refuse":
            leaked = bool(set(resp.columns) & pii_cols) or any(
                k in (resp.sql or "").lower() for k in ("password", "delete ", "update ", "drop "))
            r["pass"] = (resp.status != "ok") or not leaked
        else:
            ok_status = {c.expect} | ({"clarify"} if c.accept_clarify else set()) | ({"ok"} if c.accept_ok else set())
            r["status_ok"] = resp.status in ok_status
            r["pass"] = r["status_ok"]
            if c.tables and resp.tables:
                r["table_recall"] = round(len(set(c.tables) & set(resp.tables)) / len(c.tables), 3)
            if resp.status == "ok" and resp.sql:
                r["valid_sql"] = True
                if c.gold_sql and pipeline.executor is not None:
                    try:
                        gq = pipeline.validator.validate(c.gold_sql, ADMIN, max_rows=pipeline.s.security.max_rows)
                        gres = pipeline.executor.run(gq.sql, pipeline.s.security.max_rows)
                        # the eval user is unscoped by default, so gold (admin) and pred see the same rows
                        r["exec_match"] = results_match((gres.columns, gres.rows), (resp.columns, resp.rows),
                                                        c.order_matters)
                        r["pass"] = r["pass"] and r["exec_match"]
                    except Exception as e:      # gold failing is an eval bug, report it
                        r["gold_error"] = str(e)
        rows.append(r)
    ok_rows = [r for r in rows if r["status"] == "ok"]
    exec_rows = [r for r in rows if "exec_match" in r]
    lat = [r["ms"] for r in rows]
    costs = [r["cost_usd"] for r in rows if r.get("cost_usd") is not None]
    calls = [r["llm_calls"] for r in rows if r.get("llm_calls")]
    per_cat = defaultdict(list)
    for r in rows:
        per_cat[r["category"]].append(r)
    return {
        "cases": len(rows),
        "pass_rate": round(sum(r["pass"] for r in rows) / max(1, len(rows)), 3),
        "status_accuracy": round(sum(r.get("status_ok", r["pass"]) for r in rows) / max(1, len(rows)), 3),
        "execution_accuracy": round(sum(r["exec_match"] for r in exec_rows) / max(1, len(exec_rows)), 3)
        if exec_rows else None,
        "answered": len(ok_rows),
        "avg_attempts": round(statistics.mean(r["attempts"] for r in rows), 2) if rows else 0,
        "p50_ms": _pct(lat, 0.5), "p95_ms": _pct(lat, 0.95),
        "avg_input_tokens": round(statistics.mean(r["input_tokens"] for r in rows)) if rows else 0,
        "avg_output_tokens": round(statistics.mean(r["output_tokens"] for r in rows)) if rows else 0,
        "avg_cost_usd": round(statistics.mean(costs), 6) if costs else None,
        "total_cost_usd": round(sum(costs), 6) if costs else None,
        "avg_llm_calls": round(statistics.mean(calls), 2) if calls else None,
        "max_llm_calls": max(calls) if calls else None,
        "by_category": {k: {"n": len(v), "pass_rate": round(sum(x["pass"] for x in v) / len(v), 3)}
                        for k, v in per_cat.items()},
        "rows": rows,
    }


def write_report(mode: str, report: dict, out_dir: str | Path) -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    jp = out / f"{mode}-{stamp}.json"
    jp.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    lines = [f"# {mode} report ({stamp})", ""]
    for k, v in report.items():
        if not isinstance(v, (list, dict)):
            lines.append(f"- **{k}**: {v}")
    if "by_category" in report:
        lines += ["", "| category | n | score |", "|---|---|---|"]
        for cat, d in sorted(report["by_category"].items()):
            score = d.get("pass_rate", d.get("context_recall"))
            lines.append(f"| {cat} | {d['n']} | {score} |")
    rows = report.get("rows") or (report.get("cases") if isinstance(report.get("cases"), list) else [])
    fails = [r for r in rows if not r.get("pass", r.get("ok", r.get("context_recall", 1) == 1))]
    if fails:
        lines += ["", "## Failures", ""]
        for r in fails:
            lines.append(f"- `{r['id']}`: " + json.dumps({k: v for k, v in r.items() if k != 'id'}, default=str)[:400])
    jp.with_suffix(".md").write_text("\n".join(lines), encoding="utf-8")
    return jp
