"""Log files and per-question usage tracking.

    backend/logs/app.log              everything at log_level and above (rotated by size)
    backend/logs/errors.log           warnings and errors only (rotated by size)
    backend/logs/usage-YYYY-MM.jsonl  one JSON object per question: who, what, status, tokens,
                                      cost, latency per stage. Never contains result rows.

`python -m nl2sql usage` summarises the usage files (and can export them to CSV).
"""
from __future__ import annotations

import csv
import datetime as dt
import json
import logging
import statistics
import threading
from collections import defaultdict
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Iterable

from .config import ModelPrice, ObservabilityCfg, Settings

log = logging.getLogger("nl2sql.usage")

_FMT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"


# =================================================================== logging
def setup_logging(settings: Settings) -> Path:
    """Console + rotating files on the root logger. Safe to call more than once."""
    cfg = settings.observability
    log_dir = settings.path(cfg.log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(cfg.log_level.upper())
    if any(getattr(h, "_nl2sql", False) for h in root.handlers):
        return log_dir
    fmt = logging.Formatter(_FMT)
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    for name, level in (("app.log", logging.NOTSET), ("errors.log", logging.WARNING)):
        fh = RotatingFileHandler(log_dir / name, maxBytes=cfg.log_max_mb * 1024 * 1024,
                                 backupCount=cfg.log_backups, encoding="utf-8")
        fh.setLevel(level)
        handlers.append(fh)
    for h in handlers:
        h.setFormatter(fmt)
        h._nl2sql = True  # type: ignore[attr-defined]
        root.addHandler(h)
    for noisy in ("httpx", "httpcore", "openai", "anthropic", "psycopg.pool"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return log_dir


# =================================================================== cost
def cost_usd(price: ModelPrice | None, inp: int, cached: int, written: int, out: int) -> float | None:
    if price is None:
        return None
    c = (inp * price.input
         + cached * (price.cached_input if price.cached_input is not None else price.input)
         + written * (price.cache_write if price.cache_write is not None else price.input)
         + out * price.output) / 1_000_000
    return round(c, 8)


def price_for(cfg: ObservabilityCfg, model: str) -> ModelPrice | None:
    if model in cfg.pricing:
        return cfg.pricing[model]
    # dated snapshots ("gpt-6-luna-2026-11-01") fall back to the base name
    base = next((m for m in sorted(cfg.pricing, key=len, reverse=True) if model.startswith(m + "-")), None)
    return cfg.pricing[base] if base else None


# =================================================================== tracker
class UsageTracker:
    """Appends one JSON line per question to logs/usage-YYYY-MM.jsonl (thread-safe)."""

    def __init__(self, settings: Settings):
        self.cfg = settings.observability
        self.dir = settings.path(self.cfg.log_dir)
        self.provider, self.model = settings.llm.provider, settings.llm.model
        self.price = price_for(self.cfg, self.model)
        self._lock = threading.Lock()
        for m in dict.fromkeys([self.model, *settings.llm.model_by_stage.values()]):
            if price_for(self.cfg, m) is None:
                log.warning("no price configured for model %r: cost_usd will be null "
                            "(add it under observability.pricing in settings.yaml)", m)

    def cost(self, usage) -> float | None:
        by_model = getattr(usage, "by_model", None)
        if not by_model:                          # fake clients and single-model runs
            return cost_usd(self.price, usage.input_tokens, usage.cache_read_tokens,
                            usage.cache_write_tokens, usage.output_tokens)
        total = 0.0
        for m, (inp, cread, cwrite, out) in by_model.items():
            c = cost_usd(price_for(self.cfg, m), inp, cread, cwrite, out)
            if c is None:
                return None
            total += c
        return round(total, 8)

    def record(self, *, request_id: str, session_id: str, user, resp, usage) -> dict[str, Any]:
        now = dt.datetime.now().astimezone()      # local time with offset, same clock as app.log
        err = resp.error or ""
        rec = {
            "ts": now.isoformat(timespec="milliseconds"),
            "request_id": request_id,
            "session_id": session_id,
            "user_id": user.user_id,
            "roles": sorted(user.roles),
            "clinic_ids": list(user.clinic_ids) if user.clinic_ids is not None else None,
            "hospital_ids": list(user.hospital_ids) if user.hospital_ids is not None else None,
            "question": resp.question if self.cfg.log_questions else None,
            "standalone_question": resp.standalone_question if self.cfg.log_questions else None,
            "is_followup": getattr(resp, "is_followup", False),
            "status": resp.status,
            "error_kind": _error_kind(err) if err else None,
            "error": err[:500] or None,
            # why the model did not answer (clarifying question / what is missing); answers to "ok"
            # questions are not stored because they quote result data
            "explanation": ((resp.answer[:1000] or None) if resp.status != "ok" else None)
            if self.cfg.log_questions else None,
            "options": (resp.options or None) if self.cfg.log_questions else None,
            "assumptions": (resp.assumptions or None) if self.cfg.log_questions else None,
            "cached": resp.cached,
            "attempts": resp.attempts,
            "checks": getattr(resp, "checks", None) or None,
            "row_count": resp.row_count,
            "truncated": resp.truncated,
            "tables": resp.tables,
            "sql": resp.sql if self.cfg.log_sql else None,
            "provider": self.provider,
            "model": self.model,
            "models": sorted(getattr(usage, "by_model", {}) or {}) or None,
            "llm_calls": usage.calls,
            "input_tokens": usage.input_tokens,
            "cached_input_tokens": usage.cache_read_tokens,
            "cache_write_tokens": usage.cache_write_tokens,
            "output_tokens": usage.output_tokens,
            "reasoning_tokens": usage.reasoning_tokens,
            "total_tokens": usage.total_input + usage.output_tokens,
            "cost_usd": self.cost(usage),
            "latency_ms": resp.timings_ms.get("total"),
            "timings_ms": resp.timings_ms,
            "tokens_by_stage": usage.by_stage,
        }
        if self.cfg.usage_tracking:
            line = json.dumps(rec, ensure_ascii=False, default=str)
            path = self.dir / f"usage-{now:%Y-%m}.jsonl"
            try:
                with self._lock:
                    self.dir.mkdir(parents=True, exist_ok=True)
                    with path.open("a", encoding="utf-8") as f:
                        f.write(line + "\n")
            except OSError:
                log.exception("could not write usage record")     # never fail the user's request
        return rec


    def record_feedback(self, *, request_id: str, user_id: str, rating: str, comment: str = "") -> dict:
        """Appends one line to logs/feedback-YYYY-MM.jsonl, joined to the usage record by request_id."""
        now = dt.datetime.now().astimezone()
        rec = {"ts": now.isoformat(timespec="milliseconds"), "request_id": request_id, "user_id": user_id,
               "rating": rating, "comment": (comment or "").strip() or None}
        path = self.dir / f"feedback-{now:%Y-%m}.jsonl"
        try:
            with self._lock:
                self.dir.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            log.exception("could not write feedback record")
            raise
        return rec


def read_feedback(log_dir: Path) -> dict[str, dict]:
    """Latest feedback per (request_id, user_id) -> record."""
    out: dict[str, dict] = {}
    for p in sorted(Path(log_dir).glob("feedback-*.jsonl")):
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("request_id"):
                out[f"{r['request_id']}|{r.get('user_id')}"] = r
    return out


def _error_kind(err: str) -> str:
    if err.startswith("[") and "]" in err:
        return err[1:err.index("]")]                  # validator / executor kinds, e.g. unknown_column
    head = err.split(":", 1)
    if len(head) == 2 and head[0] in ("rewrite", "select", "generate", "repair", "answer"):
        return "llm"
    return err.split()[0][:40] if err else "error"


# =================================================================== reporting
def read_usage(log_dir: Path, since: dt.datetime | None = None) -> list[dict]:
    rows: list[dict] = []
    for p in sorted(log_dir.glob("usage-*.jsonl")):
        with p.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if since and dt.datetime.fromisoformat(r["ts"]) < since:
                    continue
                rows.append(r)
    return rows


def _pct(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    vals = sorted(vals)
    return vals[min(len(vals) - 1, int(round(q * (len(vals) - 1))))]


def summarize(rows: Iterable[dict], group_by: str | None = None) -> dict[str, Any]:
    rows = list(rows)

    def block(rs: list[dict]) -> dict[str, Any]:
        lat = [r["latency_ms"] for r in rs if r.get("latency_ms") is not None]
        costs = [r["cost_usd"] for r in rs if r.get("cost_usd") is not None]
        n = len(rs)
        by_status: dict[str, int] = defaultdict(int)
        for r in rs:
            by_status[r["status"]] += 1
        return {
            "questions": n,
            "status": dict(by_status),
            "success_rate": round(by_status.get("ok", 0) / n, 3) if n else None,
            "cache_hit_rate": round(sum(1 for r in rs if r.get("cached")) / n, 3) if n else None,
            "self_corrected": sum(1 for r in rs if (r.get("attempts") or 0) > 1),
            "input_tokens": sum(r.get("input_tokens", 0) for r in rs),
            "cached_input_tokens": sum(r.get("cached_input_tokens", 0) for r in rs),
            "output_tokens": sum(r.get("output_tokens", 0) for r in rs),
            "total_tokens": sum(r.get("total_tokens", 0) for r in rs),
            "avg_tokens_per_question": round(sum(r.get("total_tokens", 0) for r in rs) / n) if n else None,
            "cost_usd": round(sum(costs), 6) if costs else None,
            "avg_cost_per_question_usd": round(sum(costs) / len(costs), 6) if costs else None,
            "latency_ms_avg": round(statistics.fmean(lat), 1) if lat else None,
            "latency_ms_p50": _pct(lat, .5),
            "latency_ms_p95": _pct(lat, .95),
            "latency_ms_max": max(lat) if lat else None,
        }

    out = {"overall": block(rows)}
    if group_by:
        keyf = (lambda r: r["ts"][:10]) if group_by == "day" else (lambda r: str(r.get(group_by)))
        groups: dict[str, list[dict]] = defaultdict(list)
        for r in rows:
            groups[keyf(r)].append(r)
        out["groups"] = {k: block(v) for k, v in sorted(groups.items())}
    return out


CSV_FIELDS = ["ts", "request_id", "user_id", "status", "error_kind", "explanation", "cached", "attempts", "row_count",
              "model", "llm_calls", "input_tokens", "cached_input_tokens", "cache_write_tokens",
              "output_tokens", "reasoning_tokens", "total_tokens", "cost_usd", "latency_ms",
              "question", "tables", "sql", "error"]


def export_csv(rows: Iterable[dict], path: Path) -> int:
    n = 0
    with path.open("w", newline="", encoding="utf-8-sig") as f:     # utf-8-sig opens cleanly in Excel
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            r = {**r, "tables": ";".join(r.get("tables") or [])}
            # neutralise spreadsheet formulas in free-text fields
            r = {k: ("'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r") else v) for k, v in r.items()}
            w.writerow(r)
            n += 1
    return n
