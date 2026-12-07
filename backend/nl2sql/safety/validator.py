"""SQL validation and rewriting (defence layer 2 of 3; layer 1 is the prompt, layer 3 is
the read-only DB role + read-only transaction in the executor).

Checks, all on the parsed AST (never regex on SQL text):
  * exactly one statement; SELECT / set operation / CTE only; no SELECT INTO, no FOR UPDATE
  * no dangerous functions (pg_sleep, file access, dblink, config changes, ...)
  * every table exists in the catalog, is in an allowed schema, is not a system table,
    and is not denied for the caller's role
  * every column exists (sqlglot `qualify` with the catalog as schema) - catches
    hallucinated columns before the DB sees the query
  * secret columns never referenced; PII columns not projected unless the caller may see PII
Rewrites:
  * tenant row filter injected on every scoped table reference (FROM -> WHERE, JOIN -> ON)
  * LIMIT enforced on the outermost query
"""
from __future__ import annotations

import difflib
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError, ParseError
from sqlglot.optimizer.qualify import qualify

from ..catalog.models import Catalog, EdgeRole, Sensitivity, TableRole
from ..config import SecurityCfg
from .policy import UserContext

DIALECT = "postgres"

FORBIDDEN_FUNCTIONS = {
    "pg_sleep", "pg_sleep_for", "pg_sleep_until", "pg_read_file", "pg_read_binary_file", "pg_ls_dir",
    "pg_stat_file", "lo_import", "lo_export", "lo_get", "lo_put", "lo_create", "lo_unlink",
    "dblink", "dblink_exec", "dblink_connect", "pg_terminate_backend", "pg_cancel_backend",
    "set_config", "pg_reload_conf", "pg_rotate_logfile", "query_to_xml", "query_to_json",
    "table_to_xml", "database_to_xml", "pg_advisory_lock", "pg_advisory_xact_lock",
    "pg_try_advisory_lock", "txid_current", "nextval", "setval", "currval", "pg_logical_emit_message",
    "pg_create_restore_point", "pg_switch_wal", "current_setting", "inet_server_addr", "version",
}
FORBIDDEN_NODES = tuple(getattr(exp, n) for n in (
    "Insert", "Update", "Delete", "Create", "Drop", "Alter", "AlterTable", "Command", "Merge",
    "Copy", "TruncateTable", "Grant", "Set", "Transaction", "Commit", "Rollback", "Into", "Lock",
    "Use", "Pragma", "LoadData", "Analyze", "Refresh") if hasattr(exp, n))
SYSTEM_SCHEMAS = {"pg_catalog", "information_schema", "pg_toast"}
AGG_SAFE = (exp.Count,)


class ValidationError(Exception):
    def __init__(self, kind: str, message: str, hints: list[str] | None = None):
        super().__init__(message)
        self.kind, self.message, self.hints = kind, message, hints or []

    def for_llm(self) -> str:
        h = ("\nHints: " + "; ".join(self.hints)) if self.hints else ""
        return f"[{self.kind}] {self.message}{h}"


@dataclass
class ValidatedQuery:
    original_sql: str
    sql: str                         # rewritten SQL that will actually run
    tables: list[str]
    columns: list[str]
    tenant_filtered: list[str] = field(default_factory=list)
    limit_applied: int | None = None
    warnings: list[str] = field(default_factory=list)


class SQLValidator:
    def __init__(self, catalog: Catalog, cfg: SecurityCfg, allowed_schemas: list[str],
                 search_path: list[str] | None = None, value_lookup=None):
        self.catalog = catalog
        self.cfg = cfg
        self.allowed_schemas = set(allowed_schemas)
        self.search_path = search_path or ["public"]
        self.value_lookup = value_lookup     # callable(fqn, column) -> list[str] | None
        self._names = sorted(catalog.tables)

    # ------------------------------------------------------------------ public
    def validate(self, sql: str, user: UserContext, max_rows: int | None = None) -> ValidatedQuery:
        sql = sql.strip().rstrip(";").strip()
        if not sql:
            raise ValidationError("empty", "No SQL produced")
        try:
            statements = [s for s in sqlglot.parse(sql, read=DIALECT) if s is not None]
        except ParseError as e:
            raise ValidationError("syntax", f"SQL does not parse: {str(e).splitlines()[0]}")
        if len(statements) != 1:
            raise ValidationError("multiple_statements", "Exactly one statement is allowed")
        tree = statements[0]
        self._check_statement_kind(tree)
        self._check_functions(tree)
        tables = self._check_tables(tree, user)
        tree = self._qualify(tree, tables)
        columns = self._check_columns(tree, user)
        warnings = self._check_literals(tree)
        filtered = self._inject_tenant_filter(tree, user)
        limit = self._enforce_limit(tree, max_rows or self.cfg.max_rows)
        return ValidatedQuery(sql, tree.sql(dialect=DIALECT, pretty=True), sorted(tables), columns,
                              filtered, limit, warnings)

    # ------------------------------------------------------------------ checks
    def _check_statement_kind(self, tree: exp.Expression) -> None:
        root = tree
        if not isinstance(root, (exp.Select, exp.Union, exp.Intersect, exp.Except, exp.Subquery)):
            raise ValidationError("not_read_only", f"Only SELECT queries are allowed (got {root.key.upper()})")
        for node in tree.walk():
            if isinstance(node, FORBIDDEN_NODES):
                raise ValidationError("not_read_only", f"{node.key.upper()} is not allowed")
            if isinstance(node, exp.With) and any(
                    not isinstance(cte.this, (exp.Select, exp.Union, exp.Intersect, exp.Except))
                    for cte in node.expressions):
                raise ValidationError("not_read_only", "Data-modifying CTEs are not allowed")

    def _check_functions(self, tree: exp.Expression) -> None:
        for fn in tree.find_all(exp.Func):
            name = (fn.name if isinstance(fn, exp.Anonymous) else fn.sql_name()).lower()
            if name in FORBIDDEN_FUNCTIONS or (
                    name.startswith(("pg_", "lo_", "dblink")) and name != "pg_typeof"):
                raise ValidationError("forbidden_function", f"Function {name}() is not allowed")

    def _cte_names(self, tree: exp.Expression) -> set[str]:
        return {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}

    def _check_tables(self, tree: exp.Expression, user: UserContext) -> set[str]:
        ctes = self._cte_names(tree)
        found: set[str] = set()
        for t in tree.find_all(exp.Table):
            if not t.name:          # table functions such as unnest()/generate_series()
                continue
            schema = (t.db or "").lower()
            name = t.name.lower()
            if not schema and name in ctes:
                continue
            if schema in SYSTEM_SCHEMAS or name.startswith("pg_"):
                raise ValidationError("forbidden_table", f"System catalog access is not allowed: {t.sql()}")
            tbl = self.catalog.get(f"{schema}.{name}") if schema else self.catalog.resolve(name, self.search_path)
            if tbl is None:
                close = difflib.get_close_matches(f"{schema}.{name}" if schema else name,
                                                  self._names + [n.split(".")[1] for n in self._names], n=3, cutoff=0.6)
                raise ValidationError("unknown_table", f"Table {t.sql()} does not exist",
                                      [f"did you mean {', '.join(close)}?"] if close else [])
            if tbl.schema not in self.allowed_schemas or tbl.role == TableRole.SYSTEM:
                raise ValidationError("forbidden_table", f"Table {tbl.fqn} is not available for querying")
            if tbl.fqn in user.denied_tables:
                raise ValidationError("access_denied", f"You do not have access to {tbl.fqn}")
            if not schema:      # pin unqualified names to the resolved schema
                t.set("db", exp.to_identifier(tbl.schema))
            found.add(tbl.fqn)
        return found

    def _schema_mapping(self, tables: set[str]) -> dict:
        mapping: dict = {}
        for fqn in tables:
            t = self.catalog.tables[fqn]
            mapping.setdefault(t.schema, {})[t.name] = {c.name: _sqlglot_type(c.type) for c in t.columns}
        return mapping

    def _qualify(self, tree: exp.Expression, tables: set[str]) -> exp.Expression:
        try:
            q = qualify(tree, schema=self._schema_mapping(tables), dialect=DIALECT,
                        validate_qualify_columns=True, quote_identifiers=False,
                        expand_stars=True, identify=False)
        except OptimizeError as e:
            msg = str(e)
            hints = self._column_hints(msg, tables)
            raise ValidationError("unknown_column", msg, hints)
        # qualify names unaliased outputs _col_N; restore Postgres' natural names on the
        # outermost projection so result headers stay readable (count, avg, ...)
        outer = q if isinstance(q, exp.Select) else None
        if outer is not None:
            generated = {e.alias: e.this for e in outer.expressions
                         if isinstance(e, exp.Alias) and e.alias.startswith("_col_")}
            if generated:
                outer.set("expressions", [
                    e.this if isinstance(e, exp.Alias) and e.alias in generated else e
                    for e in outer.expressions])
                # ORDER BY 2 / ORDER BY COUNT(*) were rewritten to the generated alias: point them
                # back at the expression, since the alias no longer exists
                order = outer.args.get("order")
                if order is not None:
                    order.transform(
                        lambda n: generated[n.name].copy()
                        if isinstance(n, exp.Column) and not n.table and n.name in generated else n,
                        copy=False)
        return q

    def _column_hints(self, msg: str, tables: set[str]) -> list[str]:
        words = [w.strip('"., ') for w in msg.replace("(", " ").replace(")", " ").split()]
        all_cols = {f"{fqn}.{c.name}": c.name for fqn in tables for c in self.catalog.tables[fqn].columns
                    if c.sensitivity != Sensitivity.SECRET}
        hints = []
        names = sorted(set(all_cols.values()))
        for w in words:
            wl = w.lower()
            if len(wl) < 2 or wl in ("unknown", "column", "could", "not", "be", "resolved", "line", "col"):
                continue
            close = difflib.get_close_matches(wl, names, n=3, cutoff=0.6)
            close += [n for n in names if wl in n and n not in close][:3]
            if close:
                full = [k for k, v in all_cols.items() if v in close][:4]
                hints.append(f"'{w}' -> maybe {', '.join(full)}")
        if not hints:
            hints.append("available columns: " + "; ".join(
                f"{fqn}({', '.join(c.name for c in self.catalog.tables[fqn].columns[:40])})" for fqn in sorted(tables)))
        return hints[:4]

    def _alias_map(self, tree: exp.Expression) -> dict[str, str]:
        out = {}
        for t in tree.find_all(exp.Table):
            if t.name and t.db:
                out[t.alias_or_name.lower()] = f"{t.db.lower()}.{t.name.lower()}"
        return out

    def _check_columns(self, tree: exp.Expression, user: UserContext) -> list[str]:
        aliases = self._alias_map(tree)
        pii_ok = user.can_see_pii(self.cfg.allow_pii_roles)
        used = set()
        for col in tree.find_all(exp.Column):
            fqn = aliases.get((col.table or "").lower())
            if not fqn:
                continue           # CTE / derived-table column, validated at its source
            c = self.catalog.tables[fqn].column(col.name)
            if c is None:
                continue
            used.add(f"{fqn}.{c.name}")
            if c.sensitivity == Sensitivity.SECRET:
                raise ValidationError("sensitive_column", f"Column {fqn}.{c.name} can never be queried")
            if c.sensitivity == Sensitivity.PII and not pii_ok and self._is_projected(col):
                raise ValidationError(
                    "pii_column",
                    f"Column {fqn}.{c.name} is personal data and cannot be returned for your role",
                    ["use counts/aggregates or non-identifying columns (e.g. patient id) instead"])
        return sorted(used)

    @staticmethod
    def _is_projected(col: exp.Column) -> bool:
        """True when the column's value can reach the output (SELECT list / ORDER / GROUP),
        except inside COUNT(). Filters (WHERE / ON / HAVING) are allowed."""
        node, child = col.parent, col
        while node is not None:
            if isinstance(node, AGG_SAFE):
                return False
            if isinstance(node, (exp.Where, exp.Join, exp.Having)):
                return False
            if isinstance(node, exp.Select):
                return child in node.expressions
            if isinstance(node, (exp.Order, exp.Group)):
                return True
            child, node = node, node.parent
        return False

    def _check_literals(self, tree: exp.Expression) -> list[str]:
        """Warn when a filter compares a lookup label to a value that does not exist."""
        if not self.value_lookup:
            return []
        aliases = self._alias_map(tree)
        warnings = []
        for cmp in tree.find_all(exp.EQ, exp.In):
            col = cmp.this if isinstance(cmp.this, exp.Column) else None
            if col is None:
                continue
            fqn = aliases.get((col.table or "").lower())
            if not fqn:
                continue
            known = self.value_lookup(fqn, col.name)
            if not known:
                continue
            lits = [cmp.expression] if isinstance(cmp, exp.EQ) else cmp.expressions
            known_low = {k.lower() for k in known}
            for lit in lits:
                if isinstance(lit, exp.Literal) and lit.is_string and lit.this.lower() not in known_low:
                    close = _closest_values(lit.this, known)
                    warnings.append(f"value {lit.this!r} not found in {fqn}.{col.name}"
                                    + (f"; closest: {close}" if close else ""))
        return warnings

    # ---------------------------------------------------------------- rewrites
    def _tenant_columns(self, fqn: str) -> dict[str, str]:
        """{tenant column -> referenced hub fqn} for a table, derived from edge roles."""
        t = self.catalog.tables[fqn]
        return {fk.columns[0]: fk.ref_fqn for fk in t.foreign_keys if fk.role == EdgeRole.TENANT}

    def _inject_tenant_filter(self, tree: exp.Expression, user: UserContext) -> list[str]:
        scope = self.cfg.tenant_filter_scope
        if scope == "off" or (user.clinic_ids is None and user.hospital_ids is None):
            return []
        filtered = []
        for t in list(tree.find_all(exp.Table)):
            if not (t.name and t.db):
                continue
            fqn = f"{t.db.lower()}.{t.name.lower()}"
            tbl = self.catalog.get(fqn)
            if tbl is None:
                continue
            if scope == "non_lookup" and tbl.role == TableRole.LOOKUP:
                continue
            tcols = self._tenant_columns(fqn)
            alias = t.alias_or_name
            pred = None
            # the hub tables themselves are scoped by their primary key
            hub_targets = {v for v in self._all_tenant_targets()}
            if fqn in hub_targets:
                ids = self._ids_for_hub(fqn, user)
                if ids is not None:
                    pred = _in(alias, tbl.primary_key[0], ids)
            if pred is None:
                for col, hub in sorted(tcols.items(), key=lambda kv: self._hub_rank(kv[1])):
                    ids = self._ids_for_hub(hub, user)
                    if ids is not None:
                        pred = _in(alias, col, ids)
                        break
            if pred is None:
                continue
            parent = t.parent
            if isinstance(parent, exp.Join):
                on = parent.args.get("on")
                parent.set("on", exp.and_(on, pred) if on else pred)
            else:
                select = t.find_ancestor(exp.Select)
                if select is None:
                    continue
                select.where(pred, append=True, copy=False)
            filtered.append(fqn)
        return filtered

    def _all_tenant_targets(self) -> set[str]:
        if not hasattr(self, "_tenant_targets"):
            self._tenant_targets = {fk.ref_fqn for _, fk in self.catalog.all_foreign_keys()
                                    if fk.role == EdgeRole.TENANT}
        return self._tenant_targets

    def _hub_rank(self, hub_fqn: str) -> int:
        # prefer the most specific scope (clinic before hospital): the hub that itself
        # references another tenant hub is the finer one
        t = self.catalog.tables[hub_fqn]
        return 0 if any(fk.role == EdgeRole.TENANT for fk in t.foreign_keys) else 1

    def _ids_for_hub(self, hub_fqn: str, user: UserContext) -> tuple[int, ...] | None:
        # Which user scope applies to which hub is decided by name of the hub's role in
        # the hierarchy: the finer hub (has a tenant FK itself) <- clinic_ids, coarser <- hospital_ids.
        fine = self._hub_rank(hub_fqn) == 0
        return user.clinic_ids if fine else user.hospital_ids

    def _enforce_limit(self, tree: exp.Expression, max_rows: int) -> int | None:
        limit = tree.args.get("limit")
        current = None
        if limit is not None:
            try:
                current = int(limit.expression.this) if limit.expression else None
            except (TypeError, ValueError, AttributeError):
                current = None
        if current is None or current > max_rows:
            tree.set("limit", exp.Limit(expression=exp.Literal.number(max_rows)))
            return max_rows
        return None


def _closest_values(needle: str, known: list[str], n: int = 3) -> list[str]:
    """Case-insensitive fuzzy match on whole values and on their individual words."""
    low = needle.lower().strip("% ")
    scored = []
    for k in known:
        kl = k.lower()
        whole = difflib.SequenceMatcher(None, low, kl).ratio()
        word = max((difflib.SequenceMatcher(None, low, w).ratio() for w in kl.split()), default=0)
        score = max(whole, word, 1.0 if low and low in kl else 0)
        if score >= 0.6:
            scored.append((score, k))
    return [k for _, k in sorted(scored, key=lambda x: -x[0])[:n]]


def _in(alias: str, column: str, ids: tuple[int, ...]) -> exp.Expression:
    col = exp.column(column, table=alias)
    if not ids:
        return exp.false()
    return exp.In(this=col, expressions=[exp.Literal.number(int(i)) for i in ids])


def _sqlglot_type(pg_type: str) -> str:
    t = pg_type.lower()
    if t.endswith("[]"):
        return "ARRAY<INT>" if "int" in t else "ARRAY<TEXT>"
    for prefix, out in (("serial", "INT"), ("bigserial", "BIGINT"), ("smallint", "SMALLINT"),
                        ("integer", "INT"), ("bigint", "BIGINT"), ("numeric", "DECIMAL"),
                        ("double", "DOUBLE"), ("real", "FLOAT"), ("boolean", "BOOLEAN"),
                        ("timestamp", "TIMESTAMP"), ("date", "DATE"), ("time", "TIME"),
                        ("jsonb", "JSONB"), ("json", "JSON"), ("uuid", "UUID")):
        if t.startswith(prefix):
            return out
    return "TEXT"
