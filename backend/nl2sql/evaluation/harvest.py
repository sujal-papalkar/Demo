"""Build the test set from real usage, and compare eval reports.

  harvest   logs/usage-*.jsonl -> eval/candidates.yaml (drafts: the question, its conversation, and
            what the chatbot did). Nothing here is trusted: a person reviews every draft.
  promote   reviewed drafts (review.reviewed: true) -> eval/golden.yaml, after their gold_sql
            validates; drafts marked review.drop: true are removed.
  compare   two eval reports -> score changes and the cases that were fixed or broken.

Usage records never contain result rows, so drafts hold no patient data beyond what users typed.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

import yaml

from ..observability import read_usage

CASE_KEYS = ("id", "category", "question", "expect", "tables", "gold_sql", "history", "order_matters",
             "accept_clarify", "accept_ok", "roles")
MAX_HISTORY = 5
CANDIDATES_HEADER = """\
# Draft test cases harvested from real usage (python -m nl2sql eval harvest).
# Review each one, then run: python -m nl2sql eval promote
#
#   1. Check the question and history are what the user meant.
#   2. Set expect: ok | clarify | unanswerable | refuse.
#   3. For expect ok, make gold_sql the CORRECT query (the draft is what the chatbot produced and
#      may be wrong); run it in a read-only SQL client to confirm the result.
#   4. Fix tables (the tables a correct answer needs) and category.
#   5. Set review.reviewed: true to promote it, or review.drop: true to discard it.
# Promoted cases move to eval/golden.yaml; their gold_sql must pass the SQL validator.
"""


# ------------------------------------------------------------------ yaml helpers
class _Dumper(yaml.SafeDumper):
    pass


def _str(dumper, s: str):
    style = "|" if "\n" in s else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", s.rstrip() + "\n" if style else s, style=style)


_Dumper.add_representer(str, _str)


def _dump(data: Any) -> str:
    return yaml.dump(data, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=110)


def _load_list(path: Path) -> list[dict]:
    if not path.exists():
        return []
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return list(raw or [])


def _norm(q: str) -> str:
    return re.sub(r"\s+", " ", (q or "").strip().lower())


def _key(question: str, history: list[str] | None) -> tuple:
    return (_norm(question), tuple(_norm(h) for h in (history or [])))


def _is_followup(r: dict, question: str, previous: list[str]) -> bool:
    """Newer records carry the rewrite stage's own judgement. For older ones: the rewritten question
    pulled in words from the earlier questions (a mere rephrasing adds none of them)."""
    if "is_followup" in r:
        return bool(r["is_followup"])
    standalone = r.get("standalone_question") or ""
    if _norm(standalone) == _norm(question):
        return False
    from ..retrieval.text import tokenize
    added = set(tokenize(standalone)) - set(tokenize(question))
    earlier = {t for p in previous[-3:] for t in tokenize(p)}
    return any(len(t) >= 3 for t in added & earlier)


def guess_category(question: str, history: list[str]) -> str:
    """Only a starting label for the reviewer; it has no effect on the chatbot."""
    if history:
        return "follow_up"
    q = _norm(question)
    if re.search(r"\b(how many|count|number of|total)\b", q):
        return "count"
    if re.search(r"\b(average|avg|mean|sum|maximum|minimum|max|min)\b", q):
        return "aggregate"
    if re.search(r"\b(list|show|name|names|who|which)\b", q):
        return "list"
    return "other"


# ------------------------------------------------------------------ harvest
def harvest(log_dir: Path, golden_path: Path, candidates_path: Path, days: int | None = None,
            exclude_user_prefixes: tuple[str, ...] = ("eval", "e2e")) -> dict[str, int]:
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days) if days else None
    records = sorted(read_usage(log_dir, since), key=lambda r: r["ts"])
    from ..observability import read_feedback
    feedback = read_feedback(log_dir)          # thumbs from the user who asked (phase 2)
    known = {_key(c.get("question", ""), c.get("history")) for c in _load_list(golden_path)}
    existing = _load_list(candidates_path)
    known |= {_key(c.get("question", ""), c.get("history")) for c in existing}

    sessions: dict[str, list[str]] = {}
    latest: dict[tuple, dict] = {}
    skipped = {"no_question": 0, "excluded_user": 0, "known": 0}
    for r in records:
        q = r.get("question")
        sid = r.get("session_id") or ""
        prev = sessions.setdefault(sid, [])
        if not q:
            skipped["no_question"] += 1
            continue
        if str(r.get("user_id") or "").startswith(exclude_user_prefixes):
            skipped["excluded_user"] += 1
            continue
        # earlier questions of the session are history only when the chatbot treated this one as a
        # follow-up (its rewrite changed the question); unrelated questions stand alone
        is_followup = bool(prev) and _is_followup(r, q, prev)
        hist = prev[-MAX_HISTORY:] if is_followup else []
        k = _key(q, hist)
        prev.append(q)
        if k in known:
            skipped["known"] += 1
            continue
        latest[k] = {"record": r, "history": list(hist)}     # later asks of the same question win

    stamp = dt.datetime.now().strftime("%Y%m%d")
    used_ids = {c.get("id") for c in existing}
    n = 0
    new: list[dict] = []
    for item in latest.values():
        r, hist = item["record"], item["history"]
        n += 1
        cid = f"h{stamp}-{n:03d}"
        while cid in used_ids:
            n += 1
            cid = f"h{stamp}-{n:03d}"
        used_ids.add(cid)
        status = r.get("status") or "error"
        case: dict[str, Any] = {
            "id": cid,
            "category": guess_category(r["question"], hist),
            "question": r["question"],
        }
        if hist:
            case["history"] = hist
        case["expect"] = status if status in ("ok", "clarify", "unanswerable") else "ok"
        case["tables"] = list(r.get("tables") or [])
        if status == "ok" and r.get("sql"):
            case["gold_sql"] = r["sql"]
        if r.get("roles"):
            case["roles"] = list(r["roles"])
        case["review"] = {
            "reviewed": False,
            "drop": False,
            "asked_at": r.get("ts"),
            "request_id": r.get("request_id"),
            "chatbot_status": status,
            "understood_as": r.get("standalone_question") if hist else None,
            "row_count": r.get("row_count"),
            "error_kind": r.get("error_kind"),
            "explanation": r.get("explanation"),
            "assumptions": r.get("assumptions"),
        }
        fb = feedback.get(f"{r.get('request_id')}|{r.get('user_id')}")
        if fb:
            case["review"]["feedback"] = fb.get("rating")
            if fb.get("comment"):
                case["review"]["feedback_comment"] = fb["comment"]
        new.append(case)
    # thumbs-down answers first: they are the ones most likely to show a real mistake
    new.sort(key=lambda c: c["review"].get("feedback") != "down")

    if new:
        candidates_path.parent.mkdir(parents=True, exist_ok=True)
        candidates_path.write_text(CANDIDATES_HEADER + "\n" + _dump(existing + new), encoding="utf-8")
    return {"records": len(records), "new_drafts": len(new), "pending_drafts": len(existing) + len(new),
            **{f"skipped_{k}": v for k, v in skipped.items()}}


# ------------------------------------------------------------------ promote
def promote(candidates_path: Path, golden_path: Path, validator, user) -> dict[str, Any]:
    drafts = _load_list(candidates_path)
    golden_ids = {c.get("id") for c in _load_list(golden_path)}
    keep, promoted, dropped, failed = [], [], 0, []
    for c in drafts:
        review = c.get("review") or {}
        if review.get("drop"):
            dropped += 1
            continue
        if not review.get("reviewed"):
            keep.append(c)
            continue
        problem = None
        if c.get("id") in golden_ids:
            problem = "id already in golden.yaml"
        elif c.get("expect", "ok") == "ok" and not c.get("gold_sql"):
            problem = "expect ok needs gold_sql"
        elif c.get("gold_sql"):
            try:
                validator.validate(c["gold_sql"], user)
            except Exception as e:                       # ValidationError or parse error
                problem = f"gold_sql invalid: {getattr(e, 'message', e)}"
        if problem:
            c["review"]["promote_error"] = problem
            failed.append({"id": c.get("id"), "error": problem})
            keep.append(c)
            continue
        c["review"].pop("promote_error", None)
        promoted.append({k: c[k] for k in CASE_KEYS if k in c and c[k] not in (None, [], "")})

    if promoted:
        text = golden_path.read_text(encoding="utf-8") if golden_path.exists() else ""
        if text and not text.endswith("\n"):
            text += "\n"
        golden_path.write_text(text + "\n# promoted from real usage\n" + _dump(promoted), encoding="utf-8")
    if promoted or dropped or failed:
        candidates_path.write_text(CANDIDATES_HEADER + "\n" + (_dump(keep) if keep else "[]\n"), encoding="utf-8")
    return {"promoted": len(promoted), "dropped": dropped, "failed": failed, "pending": len(keep)}


# ------------------------------------------------------------------ compare
def _passed(row: dict) -> bool:
    if "pass" in row:
        return bool(row["pass"])
    if "ok" in row:
        return bool(row["ok"])
    return row.get("context_recall", 1) == 1


def _rows(report: dict) -> dict[str, dict]:
    rows = report.get("rows") or (report.get("cases") if isinstance(report.get("cases"), list) else [])
    return {r["id"]: r for r in rows}


def compare(old_path: Path, new_path: Path) -> dict[str, Any]:
    old = json.loads(Path(old_path).read_text(encoding="utf-8"))
    new = json.loads(Path(new_path).read_text(encoding="utf-8"))
    summary = {}
    for k, v in new.items():
        ov = old.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and isinstance(ov, (int, float)):
            summary[k] = {"old": ov, "new": v, "change": round(v - ov, 4)}
    o, n = _rows(old), _rows(new)
    return {
        "old": str(old_path), "new": str(new_path),
        "summary": summary,
        "fixed": sorted(i for i in o.keys() & n.keys() if not _passed(o[i]) and _passed(n[i])),
        "broken": sorted(i for i in o.keys() & n.keys() if _passed(o[i]) and not _passed(n[i])),
        "new_cases": sorted(n.keys() - o.keys()),
        "removed_cases": sorted(o.keys() - n.keys()),
    }


def latest_reports(report_dir: Path, mode: str, k: int = 2) -> list[Path]:
    return sorted(Path(report_dir).glob(f"{mode}-[0-9]*.json"))[-k:]     # e2e-2026... not e2e-real-...
