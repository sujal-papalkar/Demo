"""Few-shot examples from user feedback (phase 2).

  review    thumbs-up answers (logs/feedback-*.jsonl joined to logs/usage-*.jsonl by request_id, and
            only when the thumb came from the user who asked) -> eval/example_candidates.yaml
  approve   entries a person marked `review.approved: true` -> config/examples.yaml, after their SQL
            passes the validator. Nothing is added automatically: this is medical data.
"""
from __future__ import annotations

import datetime as dt
from pathlib import Path

import yaml

from ..observability import read_feedback, read_usage
from .harvest import _dump, _load_list, _norm

HEADER = """\
# Candidate few-shot examples from thumbs-up answers (python -m nl2sql examples review).
# For each one: check the SQL is correct for the question (run it in a read-only client), fix it if
# needed, then set review.approved: true (or review.drop: true) and run:
#   python -m nl2sql examples approve
"""


def review(log_dir: Path, examples_path: Path, out_path: Path, days: int | None = None,
           exclude_user_prefixes: tuple[str, ...] = ("eval", "e2e")) -> dict[str, int]:
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days) if days else None
    fb = read_feedback(log_dir)
    have = {_norm(e.get("question", "")) for e in _load_list(examples_path)}
    existing = _load_list(out_path)
    have |= {_norm(e.get("question", "")) for e in existing}
    new = []
    for r in sorted(read_usage(log_dir, since), key=lambda r: r["ts"]):
        f = fb.get(f"{r.get('request_id')}|{r.get('user_id')}")
        if not f or f.get("rating") != "up" or r.get("status") != "ok" or not r.get("sql"):
            continue
        if str(r.get("user_id") or "").startswith(exclude_user_prefixes):
            continue
        q = r.get("standalone_question") or r.get("question")
        if not q or _norm(q) in have:
            continue
        have.add(_norm(q))
        new.append({"question": q, "tables": list(r.get("tables") or []), "sql": r["sql"],
                    "review": {"approved": False, "drop": False, "request_id": r.get("request_id"),
                               "asked_at": r.get("ts"), "comment": f.get("comment")}})
    if new:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(HEADER + "\n" + _dump(existing + new), encoding="utf-8")
    return {"new_candidates": len(new), "pending": len(existing) + len(new)}


def approve(out_path: Path, examples_path: Path, validator, user) -> dict:
    items = _load_list(out_path)
    examples = _load_list(examples_path)
    keep, added, errors = [], 0, []
    for it in items:
        rv = it.get("review") or {}
        if rv.get("drop"):
            continue
        if not rv.get("approved"):
            keep.append(it)
            continue
        try:
            validator.validate(it["sql"], user)
        except Exception as e:                       # a broken example never reaches the prompts
            errors.append(f"{it.get('question')!r}: {getattr(e, 'message', e)}")
            keep.append(it)
            continue
        examples.append({"question": it["question"], "tables": it.get("tables") or [],
                         "sql": it["sql"].strip() + "\n",
                         "notes": f"approved from feedback {rv.get('request_id') or ''}".strip()})
        added += 1
    if added:
        text = examples_path.read_text(encoding="utf-8") if examples_path.exists() else ""
        header = "".join(l + "\n" for l in text.splitlines() if l.startswith("#"))
        examples_path.write_text(header + _dump(examples), encoding="utf-8")
    out_path.write_text(HEADER + "\n" + (_dump(keep) if keep else "[]\n"), encoding="utf-8")
    return {"added": added, "pending": len(keep), "errors": errors}
