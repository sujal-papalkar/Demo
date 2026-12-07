"""Query execution (defence layer 3): read-only transaction, statement timeout,
EXPLAIN cost guard, bounded fetch. Connect with a role that only has SELECT
(see sql/readonly_role.sql) so that even a validator bug cannot write.
"""
from __future__ import annotations

import datetime as dt
import decimal
import json
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from ..config import SecurityCfg


class ExecutionError(Exception):
    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind, self.message = kind, message

    def for_llm(self) -> str:
        return f"[{self.kind}] {self.message}"


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool
    elapsed_ms: float
    plan_cost: float | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def row_count(self) -> int:
        return len(self.rows)

    def preview(self, n: int = 20) -> str:
        """Compact text table for prompts (answer synthesis, follow-up context)."""
        head = " | ".join(self.columns)
        body = "\n".join(" | ".join(_fmt(v) for v in r) for r in self.rows[:n])
        more = f"\n... ({self.row_count - n} more rows)" if self.row_count > n else ""
        return f"{head}\n{body}{more}"


def _fmt(v: Any) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, float):
        return f"{v:.4g}"
    s = str(v)
    return s if len(s) <= 60 else s[:57] + "..."


def jsonable(v: Any) -> Any:
    if isinstance(v, (dt.date, dt.datetime, dt.time)):
        return v.isoformat()
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, (bytes, memoryview)):
        return "<binary>"
    if isinstance(v, (list, tuple)):
        return [jsonable(x) for x in v]
    if isinstance(v, dict):
        return json.loads(json.dumps(v, default=str))
    return v


class Executor(Protocol):
    def explain_cost(self, sql: str) -> float | None: ...
    def run(self, sql: str, max_rows: int) -> QueryResult: ...


class PostgresExecutor:
    def __init__(self, dsn: str, cfg: SecurityCfg, pool_min: int = 1, pool_max: int = 10):
        from psycopg_pool import ConnectionPool   # optional dependency, imported lazily
        self.cfg = cfg
        self.pool = ConnectionPool(dsn, min_size=pool_min, max_size=pool_max, open=True,
                                   kwargs={"autocommit": False, "application_name": "nl2sql"})

    def _session(self, conn, timeout_ms: int):
        conn.read_only = True              # BEGIN READ ONLY at the protocol level
        with conn.cursor() as cur:
            cur.execute(f"SET LOCAL statement_timeout = {int(timeout_ms)}")
            cur.execute("SET LOCAL idle_in_transaction_session_timeout = 30000")
            cur.execute("SET LOCAL lock_timeout = 2000")

    def explain_cost(self, sql: str) -> float | None:
        import psycopg
        with self.pool.connection() as conn:
            try:
                self._session(conn, 5000)
                with conn.cursor() as cur:
                    cur.execute("EXPLAIN (FORMAT JSON) " + sql)
                    plan = cur.fetchone()[0]
                    if isinstance(plan, str):
                        plan = json.loads(plan)
                    return float(plan[0]["Plan"]["Total Cost"])
            except psycopg.Error as e:
                raise ExecutionError("plan_error", _pg_message(e))
            finally:
                conn.rollback()

    def run(self, sql: str, max_rows: int) -> QueryResult:
        import psycopg
        from psycopg import errors as pgerr
        cost = None
        if self.cfg.explain_before_execute:
            cost = self.explain_cost(sql)
            if cost is not None and cost > self.cfg.max_explain_cost:
                raise ExecutionError(
                    "too_expensive",
                    f"Estimated plan cost {cost:,.0f} exceeds the limit {self.cfg.max_explain_cost:,.0f}; "
                    "add filters (date range, clinic) or aggregate")
        t0 = time.perf_counter()
        with self.pool.connection() as conn:
            try:
                self._session(conn, self.cfg.statement_timeout_ms)
                with conn.cursor() as cur:
                    cur.execute(sql)
                    cols = [d.name for d in cur.description] if cur.description else []
                    rows = cur.fetchmany(max_rows + 1)
            except pgerr.QueryCanceled:
                raise ExecutionError("timeout", f"Query exceeded {self.cfg.statement_timeout_ms} ms")
            except pgerr.InsufficientPrivilege as e:
                raise ExecutionError("permission", _pg_message(e))
            except psycopg.Error as e:
                raise ExecutionError("db_error", _pg_message(e))
            finally:
                conn.rollback()            # read-only anyway; never leave a txn open
        truncated = len(rows) > max_rows
        rows = [[jsonable(v) for v in r] for r in rows[:max_rows]]
        return QueryResult(cols, rows, truncated, (time.perf_counter() - t0) * 1000, cost)


def _pg_message(e) -> str:
    diag = getattr(e, "diag", None)
    msg = (diag.message_primary if diag and diag.message_primary else str(e)).strip()
    hint = diag.message_hint if diag and diag.message_hint else ""
    return msg + (f" (hint: {hint})" if hint else "")
