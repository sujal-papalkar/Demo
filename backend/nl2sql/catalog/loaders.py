"""Catalog loaders.

* ``load_pgerd``     - pgAdmin ERD export (.pgerd); offline, no data statistics.
* ``load_postgres``  - live introspection through pg_catalog (read-only queries),
                       including comments, row estimates and pg_stats samples.

Both produce the same ``Catalog``; enrichment happens afterwards in ``enrich.py``.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable

from .models import Catalog, Column, ForeignKey, Table


def _norm_type(t: str | None) -> str:
    return (t or "unknown").strip()


# --------------------------------------------------------------------- pgerd
def load_pgerd(path: str | Path, schemas: Iterable[str] | None = None) -> Catalog:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    layers = raw["data"]["layers"]
    nodes = next(l for l in layers if l["type"] == "diagram-nodes")["models"]
    wanted = set(schemas) if schemas else None
    tables: dict[str, Table] = {}
    for node in nodes.values():
        d = node["otherInfo"]["data"]
        if wanted and d["schema"] not in wanted:
            continue
        cols = []
        for c in d["columns"]:
            typ = _norm_type(c.get("displaytypname") or c.get("cltype"))
            cols.append(Column(
                name=c["name"], type=typ, nullable=not c.get("attnotnull", False),
                pk=bool(c.get("is_primary_key")), default=c.get("defval"),
                comment=c.get("description"), is_array=typ.endswith("[]")))
        fks = [ForeignKey(
            name=fk.get("name"),
            columns=[x["local_column"] for x in fk["columns"]],
            ref_schema=fk.get("remote_schema") or fk.get("refnsp"),
            ref_table=fk.get("remote_table") or fk.get("reftab"),
            ref_columns=[x["referenced"] for x in fk["columns"]],
        ) for fk in (d.get("foreign_key") or [])]
        t = Table(
            schema=d["schema"], name=d["name"], columns=cols,
            primary_key=[c["column"] for pk in (d.get("primary_key") or []) for c in pk["columns"]],
            foreign_keys=fks,
            unique=[[c["column"] for c in u.get("columns", [])] for u in (d.get("unique_constraint") or [])],
            comment=d.get("description"))
        tables[t.fqn] = t
    # Drop FKs that point outside the loaded schema set.
    for t in tables.values():
        t.foreign_keys = [fk for fk in t.foreign_keys if fk.ref_fqn in tables]
    cat = Catalog(tables=tables, source=f"pgerd:{Path(path).name}")
    cat.version = cat.fingerprint()
    return cat


# ------------------------------------------------------------------ postgres
_TABLES_SQL = """
SELECT n.nspname, c.relname, c.relkind, obj_description(c.oid, 'pg_class'),
       c.reltuples::bigint
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r','p','v','m') AND n.nspname = ANY(%(schemas)s)
  AND NOT c.relispartition
"""

_COLUMNS_SQL = """
SELECT n.nspname, c.relname, a.attname, format_type(a.atttypid, a.atttypmod),
       NOT a.attnotnull, pg_get_expr(d.adbin, d.adrelid), col_description(c.oid, a.attnum)
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE a.attnum > 0 AND NOT a.attisdropped AND c.relkind IN ('r','p','v','m')
  AND n.nspname = ANY(%(schemas)s)
ORDER BY n.nspname, c.relname, a.attnum
"""

_CONSTRAINTS_SQL = """
SELECT n.nspname, c.relname, con.conname, con.contype,
       ARRAY(SELECT a.attname FROM unnest(con.conkey) WITH ORDINALITY k(n, i)
             JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.n ORDER BY k.i),
       rn.nspname, rc.relname,
       ARRAY(SELECT a.attname FROM unnest(con.confkey) WITH ORDINALITY k(n, i)
             JOIN pg_attribute a ON a.attrelid = con.confrelid AND a.attnum = k.n ORDER BY k.i)
FROM pg_constraint con
JOIN pg_class c ON c.oid = con.conrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_class rc ON rc.oid = con.confrelid
LEFT JOIN pg_namespace rn ON rn.oid = rc.relnamespace
WHERE con.contype IN ('p','f','u') AND n.nspname = ANY(%(schemas)s)
"""

# pg_stats is maintained by ANALYZE; reading it costs nothing and scans no data.
_STATS_SQL = """
SELECT schemaname, tablename, attname, n_distinct, null_frac,
       most_common_vals::text
FROM pg_stats WHERE schemaname = ANY(%(schemas)s)
"""


def load_postgres(conn, schemas: Iterable[str]) -> Catalog:
    """Introspect a live database. ``conn`` is a psycopg connection (read-only is fine)."""
    schemas = list(schemas)
    p = {"schemas": schemas}
    tables: dict[str, Table] = {}
    with conn.cursor() as cur:
        cur.execute(_TABLES_SQL, p)
        kinds = {"r": "table", "p": "table", "v": "view", "m": "matview"}
        for s, name, kind, comment, est in cur.fetchall():
            tables[f"{s}.{name}"] = Table(schema=s, name=name, columns=[], comment=comment,
                                          kind=kinds[kind],
                                          row_estimate=int(est) if est is not None and est >= 0 else None)
        cur.execute(_COLUMNS_SQL, p)
        for s, tname, col, typ, nullable, default, comment in cur.fetchall():
            t = tables.get(f"{s}.{tname}")
            if t:
                t.columns.append(Column(name=col, type=typ, nullable=nullable, default=default,
                                        comment=comment, is_array=typ.endswith("[]")))
        cur.execute(_CONSTRAINTS_SQL, p)
        for s, tname, conname, ctype, cols, rs, rt, rcols in cur.fetchall():
            t = tables.get(f"{s}.{tname}")
            if not t:
                continue
            if ctype == "p":
                t.primary_key = list(cols)
                for c in t.columns:
                    c.pk = c.name in cols
            elif ctype == "u":
                t.unique.append(list(cols))
            elif ctype == "f" and f"{rs}.{rt}" in tables:
                t.foreign_keys.append(ForeignKey(name=conname, columns=list(cols), ref_schema=rs,
                                                 ref_table=rt, ref_columns=list(rcols)))
        try:
            cur.execute(_STATS_SQL, p)
            for s, tname, col, nd, nf, mcv in cur.fetchall():
                t = tables.get(f"{s}.{tname}")
                c = t.column(col) if t else None
                if c is None:
                    continue
                c.n_distinct, c.null_frac = nd, nf
                if mcv and c.is_textual:
                    c.sample_values = _parse_pg_array(mcv)[:20]
        except Exception:  # pg_stats may be restricted for the role; stats are optional
            conn.rollback()
    cat = Catalog(tables=tables, source="postgres")
    cat.version = cat.fingerprint()
    return cat


def load_lookup_values(conn, catalog: Catalog, max_values: int = 2000) -> None:
    """Fill sample_values for lookup label columns (bounded DISTINCT, read-only).

    Lookup tables are small reference tables, so this is cheap; values power the
    value index used to ground literals like a disease or medicine name.
    """
    from .models import TableRole
    with conn.cursor() as cur:
        for t in catalog:
            if t.role != TableRole.LOOKUP or not t.label_column:
                continue
            col = t.column(t.label_column)
            q = (f'SELECT DISTINCT "{t.label_column}" FROM "{t.schema}"."{t.name}" '
                 f'WHERE "{t.label_column}" IS NOT NULL LIMIT {int(max_values)}')
            try:
                cur.execute(q)
                col.sample_values = [str(r[0]) for r in cur.fetchall()]
            except Exception:
                conn.rollback()


def load_row_counts(conn, catalog: Catalog, cap: int = 100000, timeout_ms: int = 3000,
                    only_unknown: bool = True) -> int:
    """Count rows of tables whose size Postgres does not know (never ANALYZEd: reltuples = -1, or 0).

    Read-only and bounded: ``SELECT count(*) FROM (SELECT 1 FROM t LIMIT cap)``, with a statement
    timeout, so a big table costs at most ``cap`` rows and reports ``cap`` (meaning "at least").
    This gives the catalog real sizes without needing ANALYZE. Returns the number of tables counted.
    """
    counted = 0
    with conn.cursor() as cur:
        try:
            cur.execute(f"SET statement_timeout = {int(timeout_ms)}")
        except Exception:
            conn.rollback()
        for t in catalog:
            if t.kind != "table" or (only_unknown and t.row_estimate):
                continue
            try:
                cur.execute(f'SELECT count(*) FROM (SELECT 1 FROM "{t.schema}"."{t.name}" LIMIT {int(cap)}) s')
                t.row_estimate = int(cur.fetchone()[0])
                t.rows_counted = True
                counted += 1
            except Exception:
                conn.rollback()                       # also undoes SET: apply it again
                try:
                    cur.execute(f"SET statement_timeout = {int(timeout_ms)}")
                except Exception:
                    conn.rollback()
        try:
            cur.execute("RESET statement_timeout")
        except Exception:
            conn.rollback()
    return counted


def load_text_samples(conn, catalog: Catalog, exclude_columns: Iterable[str] = (), sample_rows: int = 10000,
                      max_values: int = 20, timeout_ms: int = 3000) -> int:
    """Sample frequent values of short text columns that have no pg_stats values.

    Read-only and bounded: at most ``sample_rows`` rows per column, a statement timeout per query.
    Skips lookups (handled by load_lookup_values), system tables, PII/secret columns and free-text
    columns (``exclude_columns`` patterns). Keeps a column's values when it is low-cardinality, or its
    values that repeat (a city, a status), never one-off strings. Returns the number of columns filled.
    """
    import fnmatch
    from .models import Sensitivity, TableRole
    excl = [p.lower() for p in exclude_columns]
    filled = 0
    with conn.cursor() as cur:
        try:
            cur.execute(f"SET statement_timeout = {int(timeout_ms)}")
        except Exception:
            conn.rollback()
        for t in catalog:
            if t.role in (TableRole.LOOKUP, TableRole.SYSTEM):
                continue
            for c in t.columns:
                if (not c.is_textual or c.pk or c.sample_values or c.sensitivity != Sensitivity.NONE
                        or any(fnmatch.fnmatch(c.name.lower(), p) for p in excl)):
                    continue
                q = (f'SELECT v, COUNT(*) AS n FROM (SELECT "{c.name}"::text AS v FROM "{t.schema}"."{t.name}" '
                     f'WHERE "{c.name}" IS NOT NULL AND "{c.name}"::text <> \'\' LIMIT {int(sample_rows)}) s '
                     f'GROUP BY v ORDER BY n DESC, v LIMIT 51')
                try:
                    cur.execute(q)
                    rows = cur.fetchall()
                except Exception:
                    conn.rollback()                       # also undoes SET: apply it again
                    try:
                        cur.execute(f"SET statement_timeout = {int(timeout_ms)}")
                    except Exception:
                        conn.rollback()
                    continue
                if not rows or sum(len(v) for v, _ in rows) / len(rows) > 40:
                    continue                              # empty or free text
                keep = rows if len(rows) <= 50 else [r for r in rows if r[1] >= 2]
                if keep:
                    c.sample_values = [v for v, _ in keep[:max_values]]
                    filled += 1
        try:
            cur.execute("RESET statement_timeout")
        except Exception:
            conn.rollback()
    return filled


def _parse_pg_array(text: str) -> list[str]:
    """Parse the text form of a Postgres array (as produced by anyarray::text)."""
    text = text.strip()
    if not (text.startswith("{") and text.endswith("}")):
        return []
    out, buf, quoted, esc = [], [], False, False
    for ch in text[1:-1]:
        if esc:
            buf.append(ch); esc = False
        elif ch == "\\":
            esc = True
        elif ch == '"':
            quoted = not quoted
        elif ch == "," and not quoted:
            out.append("".join(buf)); buf = []
        else:
            buf.append(ch)
    if buf:
        out.append("".join(buf))
    return [v for v in out if v and v != "NULL"]
