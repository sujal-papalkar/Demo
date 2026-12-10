"""NL2SQL pipeline orchestration.

question ─► rewrite (follow-ups) ─► cache? ─► recall candidates ─► LLM table selection
        ─► connect + prune schema ─► generate SQL ─► validate/rewrite ─► EXPLAIN + execute
        ─► (repair loop on any error, bounded) ─► result checks (one regeneration) ─► answer ─► memory
"""
from __future__ import annotations

import datetime as dt
import logging
import time
from decimal import Decimal
import uuid
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from ..catalog.models import Catalog
from ..config import Settings
from ..execution.executor import ExecutionError, Executor, QueryResult
from ..llm.base import LLMClient, LLMError, QuestionTimeout, Usage
from ..memory.store import QueryCache, SessionStore, Turn
from ..retrieval.retriever import SchemaContext, SchemaRetriever
from ..safety.policy import UserContext
from ..safety.validator import SQLValidator, ValidatedQuery, ValidationError
from . import prompts as P
from .verify import ResultVerifier

log = logging.getLogger("nl2sql")


@dataclass
class ChatResponse:
    status: str                       # ok | clarify | unanswerable | error
    question: str
    standalone_question: str
    answer: str = ""
    sql: str | None = None
    columns: list[str] = field(default_factory=list)
    rows: list[list[Any]] = field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    assumptions: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    clarifying_question: str | None = None
    options: list[str] = field(default_factory=list)
    tables: list[str] = field(default_factory=list)
    attempts: int = 0
    cached: bool = False
    timings_ms: dict[str, float] = field(default_factory=dict)
    usage: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    request_id: str = ""
    is_followup: bool = False         # the rewrite stage judged this a follow-up to earlier turns
    checks: list[str] = field(default_factory=list)   # result checks that triggered a regeneration
    understood: dict[str, Any] = field(default_factory=dict)   # intent, requested_output, search_terms

    def to_dict(self) -> dict:
        return asdict(self)


# monotonic deadline of the question being answered in this thread (None = no limit)
_DEADLINE: ContextVar[float | None] = ContextVar("nl2sql_question_deadline", default=None)


def _time_left() -> float | None:
    d = _DEADLINE.get()
    return None if d is None else d - time.monotonic()


# progress listener of the question being answered in this thread (streaming API); None = nobody listens
_EVENTS: ContextVar[Callable[[str, Any], None] | None] = ContextVar("nl2sql_question_events", default=None)


def _emit(kind: str, data: Any) -> None:
    cb = _EVENTS.get()
    if cb is not None:
        try:
            cb(kind, data)
        except Exception as e:                 # a broken listener never breaks the answer
            log.debug("event listener failed: %s", e)


class _Timer:
    def __init__(self):
        self.t: dict[str, float] = {}
        self.last = ""

    def __call__(self, name):
        timer = self

        class _C:
            def __enter__(self):
                if name != timer.last:         # progress for the streaming API ("step" events)
                    timer.last = name
                    _emit("step", name)
                self.s = time.perf_counter()

            def __exit__(self, *a):
                timer.t[name] = round(timer.t.get(name, 0) + (time.perf_counter() - self.s) * 1000, 1)
        return _C()


class NL2SQLPipeline:
    def __init__(self, settings: Settings, catalog: Catalog, retriever: SchemaRetriever,
                 llm: LLMClient, executor: Executor | None, sessions: SessionStore | None = None,
                 cache: QueryCache | None = None, tracker=None):
        self.s = settings
        self.tracker = tracker          # observability.UsageTracker or None
        self.catalog = catalog
        self.retriever = retriever
        self.llm = llm
        self.executor = executor
        self.sessions = sessions or SessionStore()
        self.cache = cache or QueryCache()
        self.validator = SQLValidator(
            catalog, settings.security, settings.database.schemas, settings.database.default_search_path,
            value_lookup=lambda fqn, col: retriever.values.values_for(fqn, col))
        rules = settings.metadata.business_rules
        rules_txt = ("\nDomain rules:\n" + "\n".join(f"- {r}" for r in rules)) if rules else ""
        self.generate_system = P.GENERATE_SYSTEM.replace("{business_rules}", rules_txt)
        self.verifier = ResultVerifier(catalog, retriever, settings.verify, self.validator, executor)
        if getattr(retriever, "concepts", None) is not None:   # drop attribute snippets that do not validate
            for bad in retriever.concepts.validate(self.validator, UserContext("concepts", roles=frozenset({"admin"}))):
                log.warning("concept dropped: %s", bad)

    # =================================================================== entry
    def ask(self, question: str, user: UserContext, session_id: str = "default",
            request_id: str | None = None, on_event: Callable[[str, Any], None] | None = None) -> ChatResponse:
        """on_event(kind, data), optional: "step" (stage name) as each stage starts, and "result" (the
        response with rows, before the written summary) so a client can show the table early."""
        rid = request_id or uuid.uuid4().hex[:16]
        timer, usage = _Timer(), Usage()
        history = self.sessions.history(session_id)
        resp = ChatResponse(status="error", question=question, standalone_question=question)
        limit = self.s.llm.question_timeout_s
        token = _DEADLINE.set(time.monotonic() + limit if limit and limit > 0 else None)
        ev_token = _EVENTS.set(on_event)
        try:
            resp = self._ask(question, user, history, timer, usage)
        except QuestionTimeout:
            resp.error = f"[timeout] no answer within {limit:.0f} s"
            resp.answer = (f"This question took longer than {limit:.0f} seconds, so it was stopped. Try asking "
                           "for fewer details or name the fields you need (for example: name, age and city).")
        except LLMError as e:          # logged below with the request summary
            resp.error, resp.answer = str(e), "The language model is unavailable right now. Please try again."
        except Exception as e:      # never leak stack traces to users
            log.exception("rid=%s pipeline failure", rid)
            resp.error, resp.answer = type(e).__name__, "Something went wrong while answering this question."
        finally:
            _DEADLINE.reset(token)
            _EVENTS.reset(ev_token)
        resp.timings_ms = {**timer.t, "total": round(sum(timer.t.values()), 1)}
        resp.request_id = rid
        resp.usage = {"input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
                      "cache_read_tokens": usage.cache_read_tokens,
                      "cache_write_tokens": usage.cache_write_tokens,
                      "reasoning_tokens": usage.reasoning_tokens,
                      "total_tokens": usage.total_input + usage.output_tokens,
                      "llm_calls": usage.calls, "by_stage": usage.by_stage,
                      "cost_usd": self.tracker.cost(usage) if self.tracker else None}
        self.sessions.append(session_id, Turn(
            question=question, standalone_question=resp.standalone_question, sql=resp.sql,
            tables=resp.tables, result_columns=resp.columns,
            result_preview=QueryResult(resp.columns, resp.rows[:6], False, 0).preview(6) if resp.columns else "",
            row_count=resp.row_count, status=resp.status,
            clarifying_question=(resp.clarifying_question or "") if resp.status == "clarify" else "",
            options=list(resp.options) if resp.status == "clarify" else []))
        log.info("rid=%s user=%s status=%s cached=%s attempts=%s ms=%s tokens_in=%s cached_in=%s tokens_out=%s "
                 "cost_usd=%s tables=%s", rid, user.user_id, resp.status, resp.cached, resp.attempts,
                 resp.timings_ms.get("total"), usage.input_tokens, usage.cache_read_tokens,
                 usage.output_tokens, resp.usage["cost_usd"], resp.tables)
        if resp.status == "error":
            log.warning("rid=%s error: %s", rid, resp.error)
        if self.tracker:
            self.tracker.record(request_id=rid, session_id=session_id, user=user, resp=resp, usage=usage)
        return resp

    def _complete(self, **kw) -> dict:
        """A model call within the question's time limit: it gets at most the time left (retries only
        while they still fit); with too little time left it is not started."""
        left = _time_left()
        if left is not None:
            if left < self.s.llm.min_call_s:
                raise QuestionTimeout(f"{kw['stage']}: time limit reached")
            cfg = self.s.llm
            timeout = min(cfg.stage_timeout_s.get(kw["stage"], cfg.timeout_s), left)
            kw["timeout_s"] = timeout
            kw["max_retries"] = min(cfg.stage_max_retries.get(kw["stage"], 2), max(0, int(left // timeout) - 1))
        try:
            return self.llm.complete_json(**kw)
        except LLMError as e:
            left = _time_left()
            if left is not None and left < self.s.llm.min_call_s and not isinstance(e, QuestionTimeout):
                raise QuestionTimeout(f"{kw['stage']}: time limit reached") from e
            raise

    def _ask(self, question, user, history, timer, usage) -> ChatResponse:
        cfg = self.s
        # ---------------------------------------------------------- 1 rewrite + understanding
        standalone, builds_on_prev, r = question, False, {}
        if history or cfg.understand.enabled:
            with timer("rewrite"):
                r = self._complete(
                    stage="rewrite", system_static=P.REWRITE_SYSTEM, schema=P.REWRITE_SCHEMA,
                    effort=cfg.llm.effort_rewrite, usage=usage, max_tokens=2000,
                    prompt=(P.history_block(history) if history else "CONVERSATION: (none)")
                           + f"\n\nNEW QUESTION: {question}")
            if history:
                standalone = (r.get("standalone_question") or "").strip() or question
                builds_on_prev = bool(r.get("is_followup") and r.get("builds_on_previous_sql"))
        terms = [t.strip() for t in (r.get("search_terms") or []) if isinstance(t, str) and t.strip()]
        understood = {"intent": r.get("intent") or "", "requested_output": (r.get("requested_output") or "").strip(),
                      "search_terms": terms[: cfg.understand.max_search_terms]} if cfg.understand.enabled else {}
        resp = ChatResponse(status="error", question=question, standalone_question=standalone,
                            is_followup=bool(history) and standalone != question and bool(r.get("is_followup")),
                            understood=understood)
        search_text = " ".join([standalone] + understood.get("search_terms", []))

        # ---------------------------------------------------------- 2 cache
        cache_key = QueryCache.key(standalone, user.scope_key, self.catalog.version)
        cached: ValidatedQuery | None = self.cache.get(cache_key) if not builds_on_prev else None
        if cached:
            resp.cached = True
            return self._execute_and_answer(resp, cached, [], standalone, user, timer, usage, None)

        # ---------------------------------------------------------- 3 retrieval
        with timer("retrieve"):
            cands, value_hits, examples = self.retriever.candidates(search_text,
                                                                     terms=understood.get("search_terms"))
            if not user.can_see_pii(self.s.security.allow_pii_roles):   # never confirm a name exists
                value_hits = [h for h in value_hits if h.source != "name"]
            prev_tables = [t for turn in history[-1:] for t in turn.tables] if builds_on_prev else []
        selected = self.retriever.default_seeds(cands)
        if cfg.retrieval.llm_table_selection and cands:
            with timer("select"):
                sel = self._complete(
                    stage="select", system_static=P.SELECT_SYSTEM, schema=P.SELECT_SCHEMA,
                    effort=cfg.llm.effort_select, usage=usage, max_tokens=4000,
                    prompt=f"QUESTION: {standalone}\n\n"
                           + (f"DATABASE WORDS: {', '.join(understood['search_terms'])}\n\n"
                              if understood.get("search_terms") else "")
                           + (f"{defs}\n\n" if (defs := self._terms(standalone)) else "")
                           + f"CANDIDATE TABLES:\n{P.candidates_block(cands, self.catalog)}")
            valid = {c.fqn for c in cands}
            picked = [t for t in sel.get("tables", []) if t in valid]
            if picked:
                selected = picked[: cfg.retrieval.seed_tables]
        selected = list(dict.fromkeys(prev_tables + selected))
        if self.retriever.concepts is not None:     # siblings of family tables, attribute tables
            selected = self.retriever.concepts.expand(selected, standalone)
        with timer("retrieve"):
            ctx = self.retriever.build_context(search_text, selected, value_hits, examples)
        resp.tables = ctx.tables

        # ---------------------------------------------------------- 4 generate + validate loop
        return self._generate_loop(resp, ctx, standalone, history, user, timer, usage, cache_key)

    # ============================================================ generation
    def _generate_prompt(self, ctx: SchemaContext, question: str, history, feedback: list[str],
                         user=None, understood: dict | None = None) -> str:
        parts = [f"TODAY: {dt.date.today().isoformat()}"]
        if user is not None:
            pii = user.can_see_pii(self.s.security.allow_pii_roles)
            parts.append("ACCESS: this user " + ("MAY see PII columns (names, contacts)." if pii
                                                 else "may NOT see PII columns; use ids instead."))
        parts.append("SCHEMA:\n" + ctx.render())
        ex = P.examples_block(ctx.examples)
        if ex:
            parts.append(ex)
        hist = P.history_block(history)
        if hist:
            parts.append(hist)
        terms = self._terms(question)
        if terms:
            parts.append(terms)
        if understood and (understood.get("requested_output") or understood.get("search_terms")):
            parts.append("FIRST READING (a hint; the question wins): wants "
                         + (understood.get("requested_output") or "?")
                         + (f"; intent {understood['intent']}" if understood.get("intent") else "")
                         + (f"; database words: {', '.join(understood['search_terms'])}"
                            if understood.get("search_terms") else ""))
        parts.append(f"QUESTION: {question}")
        for i, fb in enumerate(feedback, 1):
            parts.append(f"ERROR FROM ATTEMPT {i}:\n{fb}")
        return "\n\n".join(parts)

    def _terms(self, question: str) -> str:
        glossary = getattr(self.retriever, "glossary", None)
        return P.terms_block(glossary.define(question)) if glossary else ""

    def _can_recheck(self, state: dict, attempt: int, usage: Usage) -> bool:
        """One verification-driven regeneration per question, only while the budgets allow it: the
        call budget, and the time limit (a second try is expected to take as long as the first)."""
        left = _time_left()
        if left is not None and left < state.get("generate_s", 0.0) + self.s.llm.min_call_s:
            return False
        return (self.s.verify.enabled and not state["verified"] and attempt < state["max_attempts"]
                and usage.calls < self.s.llm.max_llm_calls - 1)

    def _recheck(self, state: dict, resp: ChatResponse, feedback: list[str], question: str, issue) -> None:
        """Record a failed check, give the model the problem, and add the tables the check found."""
        state["verified"] = True
        resp.checks.append(issue.kind)
        resp.checks.extend(issue.also)
        feedback.append(issue.message)
        ctx = state["ctx"]
        extra = [t for t in issue.add_tables if t in self.catalog.tables and t not in ctx.tables]
        if extra:            # the new tables first after the strongest current ones; a little more room
            cap = self.s.retrieval.max_context_tables + self.s.verify.max_added_tables
            state["ctx"] = self.retriever.build_context(
                question, list(dict.fromkeys(ctx.tables[:3] + extra + ctx.tables[3:])), ctx.value_hits,
                ctx.examples, max_tables=cap)
            resp.tables = state["ctx"].tables
            left_out = [t for t in extra if t not in state["ctx"].tables]
            if left_out:
                feedback[-1] += ("\nThese could not be added to the schema: " + ", ".join(left_out)
                                 + ". Answer with the sources that are in the schema and name the missing "
                                   "ones in assumptions; do not answer unanswerable for this reason.")
        log.info("result check %s: regenerating", issue.kind)

    def _generate_loop(self, resp, ctx, question, history, user, timer, usage, cache_key):
        feedback: list[str] = []
        max_attempts = 1 + self.s.security.max_repair_attempts
        last_sql = None
        state = {"ctx": ctx, "verified": False, "max_attempts": max_attempts, "attempt": 1}
        for attempt in range(1, max_attempts + 1):
            ctx = state["ctx"]
            state["attempt"] = attempt
            if attempt > 1 and usage.calls >= self.s.llm.max_llm_calls - 1:
                log.info("call budget reached (%d calls): no further repair", usage.calls)
                break                      # keep one call for the answer; give up on repairs
            resp.attempts = attempt
            started = time.monotonic()
            with timer("generate"):
                g = self._complete(
                    stage="generate" if attempt == 1 else "repair", system_static=self.generate_system,
                    prompt=self._generate_prompt(ctx, question, history, feedback, user, resp.understood),
                    schema=P.GENERATE_SCHEMA, usage=usage,
                    effort=self.s.llm.effort_generate if attempt == 1 else self.s.llm.effort_repair)
            state.setdefault("generate_s", time.monotonic() - started)     # how long a try takes
            resp.assumptions = [a for a in g.get("assumptions", []) if a]
            if g["status"] == "clarify":
                resp.status = "clarify"
                resp.clarifying_question = g.get("clarifying_question") or "Could you clarify your question?"
                resp.options = g.get("options", [])[:4]
                resp.answer = resp.clarifying_question
                return resp
            if g["status"] == "unanswerable":
                issue = None
                if self._can_recheck(state, attempt, usage):
                    self.verifier.executor, self.verifier.validator = self.executor, self.validator
                    with timer("verify"):
                        issue = (self.verifier.unanswerable_with_matches(ctx.value_hits)
                                 or self.verifier.unanswerable_text_leads(question, ctx.value_hits,
                                                                          ctx.tables, user))
                if issue:
                    self._recheck(state, resp, feedback, question, issue)
                    continue
                resp.status = "unanswerable"
                resp.answer = g.get("explanation") or "This database does not contain the data needed."
                return resp
            last_sql = g.get("sql", "")
            with timer("validate"):
                try:
                    vq = self.validator.validate(last_sql, user)
                except ValidationError as e:
                    resp.sql = last_sql
                    if e.kind in ("pii_column", "sensitive_column", "access_denied", "not_read_only",
                                  "forbidden_function", "forbidden_table") and attempt == max_attempts:
                        resp.status, resp.answer, resp.error = "error", e.message, f"[{e.kind}] {e.message}"
                        return resp
                    feedback.append(e.for_llm())
                    continue
            # meaning checks that need no data (joins, count vs list): fix before running the query
            if self._can_recheck(state, attempt, usage):
                pre = self.verifier.before_execution(vq.sql, resp.understood.get("intent", ""))
                if pre:
                    pre.message += "\nPrevious SQL:\n" + vq.sql
                    resp.sql = vq.sql
                    self._recheck(state, resp, feedback, question, pre)
                    continue
            result = self._execute_and_answer(resp, vq, feedback, question, user, timer, usage, cache_key,
                                              state=state)
            if result is not None:
                return result
        resp.status = "error"
        resp.sql = last_sql
        resp.error = feedback[-1] if feedback else "generation failed"
        resp.answer = "I could not produce a valid query for this question. Try rephrasing or narrowing it."
        return resp

    # ============================================================ execution
    def _execute_and_answer(self, resp, vq: ValidatedQuery, feedback: list[str], question, user,
                            timer, usage, cache_key, state: dict | None = None) -> ChatResponse | None:
        """Returns the final response, or None to request another generation attempt.
        `state` is None on the cached path, where nothing can be regenerated."""
        resp.sql = vq.sql
        resp.tables = vq.tables or resp.tables
        resp.warnings = list(vq.warnings)
        if self.executor is None:      # dry-run mode: validated SQL only
            resp.status, resp.answer = "ok", "Query validated (execution disabled)."
            return resp
        try:
            with timer("execute"):
                res = self.executor.run(vq.sql, self.s.security.max_rows)
        except ExecutionError as e:
            feedback.append(e.for_llm() + f"\nFailed SQL:\n{vq.sql}")
            if e.kind == "permission" or resp.cached:
                resp.status, resp.answer, resp.error = "error", "The query could not run.", e.message
                return resp
            return None
        # result checks -> at most one regeneration with the problem as feedback; if a check still
        # fires after it (or there is no budget left), the answer carries a caveat instead
        if state is not None and self.s.verify.enabled:
            with timer("verify"):
                issue = self._check_result(question, vq, res, state["ctx"], user, resp.understood)
            if issue and self._can_recheck(state, state["attempt"], usage):
                if vq.warnings:
                    issue.message += "\nFilter warnings: " + "; ".join(vq.warnings)
                issue.message += "\nPrevious SQL:\n" + vq.sql
                self._recheck(state, resp, feedback, question, issue)
                return None
            if issue and issue.caveat():
                resp.checks.append(issue.kind + ":caveat")
                resp.warnings.append(issue.caveat())
        resp.columns, resp.rows = res.columns, res.rows
        resp.row_count, resp.truncated = res.row_count, res.truncated
        resp.warnings += self._data_quality_notes(res)
        if vq.tenant_filtered:
            resp.assumptions.append("Results are limited to the clinics you have access to.")
        if cache_key and not resp.cached:
            self.cache.put(cache_key, vq)
        why: list[str] = []
        left = _time_left()
        if res.row_count == 0 and (left is None or left > self.s.llm.min_call_s):
            with timer("verify"):                  # a few read-only counts: which step left no rows
                self.verifier.executor, self.verifier.validator = self.executor, self.validator
                why = self.verifier.explain_empty(vq.sql, user)
        _emit("result", resp)                      # the table is ready; the summary follows
        with timer("answer"):
            resp.answer = self._answer(question, resp, res, usage, why)
        resp.status = "ok"
        return resp

    def _check_result(self, question: str, vq: ValidatedQuery, res: QueryResult, ctx: SchemaContext, user,
                      understood: dict | None = None):
        v = self.verifier
        v.executor, v.validator = self.executor, self.validator     # follow swaps of either
        understood = understood or {}
        if res.row_count == 0:
            return v.empty_result(vq.sql, ctx.value_hits, user, question)
        if self._all_zero(res):                    # a count of 0: same leads as an empty answer
            return v.empty_result(vq.sql, ctx.value_hits, user, question, zero=True)
        return (v.other_sources(vq.sql, ctx.value_hits, question)
                or v.module_values(vq.sql, question, user)
                or v.unused_values(vq.sql, ctx.value_hits)
                or v.fan_out(vq.sql, understood.get("intent", ""))
                or v.impossible_count(vq.sql, res.columns, res.rows, user)
                or v.missing_names(question, res.columns, res.row_count,
                                   user.can_see_pii(self.s.security.allow_pii_roles),
                                   understood.get("requested_output", "")))

    @staticmethod
    def _all_zero(res: QueryResult) -> bool:
        """One row whose values are all numbers equal to 0 (a count or sum of nothing)."""
        if res.row_count != 1 or not res.rows:
            return False
        vals = list(res.rows[0])
        return bool(vals) and all(isinstance(x, (int, float, Decimal)) and not isinstance(x, bool) and x == 0
                                  for x in vals)

    @staticmethod
    def _data_quality_notes(res: QueryResult) -> list[str]:
        notes = []
        if res.truncated:
            notes.append(f"Only the first {res.row_count} rows are shown.")
        if res.rows:
            n = len(res.rows)
            for i, col in enumerate(res.columns):
                nulls = sum(1 for r in res.rows if r[i] is None)
                if nulls and nulls / n >= 0.2:
                    notes.append(f"Column '{col}' is empty for {nulls} of {n} rows.")
            seen = set()
            dups = 0
            for r in res.rows:
                k = repr(r)
                dups += k in seen
                seen.add(k)
            if dups:
                notes.append(f"{dups} duplicate rows in the result.")
        return notes[:5]

    def _answer(self, question: str, resp: ChatResponse, res: QueryResult, usage: Usage,
                why: list[str] | None = None) -> str:
        if res.row_count == 0:
            return "No matching records were found." + (f" Why: {' '.join(why)}" if why else "") + (
                f" Assumptions: {'; '.join(resp.assumptions)}" if resp.assumptions else "")
        if res.row_count == 1 and len(res.columns) == 1:
            return f"{res.columns[0]}: {res.rows[0][0]}"
        left = _time_left()
        if (len(res.columns) > self.s.llm.answer_max_columns or usage.calls >= self.s.llm.max_llm_calls
                or (left is not None and left < self.s.llm.min_call_s * 2)):
            return self._plain_answer(resp, res)
        try:
            out = self._complete(
                stage="answer", system_static=P.ANSWER_SYSTEM, schema=P.ANSWER_SCHEMA,
                effort=self.s.llm.effort_answer, usage=usage, max_tokens=2000,
                prompt=(f"QUESTION: {question}\nASSUMPTIONS: {resp.assumptions}\n"
                        f"ROWS RETURNED: {res.row_count}{' (truncated)' if res.truncated else ''}\n"
                        f"RESULT:\n{res.preview(30)}"))
            return out["answer"]
        except LLMError as e:
            log.warning("answer summary skipped: %s", e)
            return self._plain_answer(resp, res)

    @staticmethod
    def _plain_answer(resp: ChatResponse, res: QueryResult) -> str:
        n = f"{res.row_count}{'+' if res.truncated else ''}"
        text = f"Found {n} row{'s' if res.row_count != 1 else ''}; see the table below."
        if resp.assumptions:
            text += " Assumptions: " + "; ".join(resp.assumptions)
        return text
