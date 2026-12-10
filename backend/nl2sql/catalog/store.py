"""Build / load the enriched catalog snapshot.

The snapshot (data/catalog.json) is rebuilt by `nl2sql build-catalog`. It stores the live schema's
signature (columns, foreign keys, the main app's migration version); the API compares it with the
database every few minutes and rebuilds the snapshot itself after a migration (catalog/watch.py).
Its fingerprint keys the query cache, so a schema change automatically invalidates cached SQL.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Callable

from ..config import Settings
from ..retrieval.text import Glossary
from .enrich import apply_overlay, enrich
from .loaders import load_lookup_values, load_pgerd, load_postgres, load_row_counts, load_text_samples
from .models import Catalog


def _scope(cat: Catalog, settings: Settings) -> None:
    """Drop views unless metadata.include_views (and any reference to a dropped object)."""
    if settings.metadata.include_views:
        return
    dropped = {fqn for fqn, t in cat.tables.items() if t.kind in ("view", "matview")}
    for fqn in dropped:
        del cat.tables[fqn]
    if dropped:
        for t in cat.tables.values():
            t.foreign_keys = [fk for fk in t.foreign_keys if fk.ref_fqn not in dropped]


def schema_signature(run: Callable[[str], list], schemas: list[str]) -> str:
    """A short hash of the live schema: every column and its type, every foreign key, and the main
    app's migration version (public.alembic_version, when it exists). Any migration or manual DDL
    changes it. Three catalog queries, a few tens of milliseconds. `run(sql)` returns rows."""
    names = ",".join("'" + s.replace("'", "''") + "'" for s in schemas)
    cols, fks, has_alembic = run(f"""SELECT
        (SELECT md5(string_agg(c.table_schema || '.' || c.table_name || '.' || c.column_name || ':' || c.data_type,
                               ',' ORDER BY c.table_schema, c.table_name, c.ordinal_position))
           FROM information_schema.columns c WHERE c.table_schema IN ({names})),
        (SELECT md5(string_agg(n.nspname || '.' || k.conname, ',' ORDER BY n.nspname, k.conname))
           FROM pg_constraint k JOIN pg_namespace n ON n.oid = k.connamespace
          WHERE k.contype = 'f' AND n.nspname IN ({names})),
        to_regclass('public.alembic_version') IS NOT NULL""")[0]
    revision = ""
    if has_alembic:
        revision = run("SELECT string_agg(version_num, ',' ORDER BY version_num) FROM public.alembic_version")[0][0] or ""
    return hashlib.sha256(f"{cols}|{fks}|{revision}".encode()).hexdigest()[:16]


def build_catalog(settings: Settings, pgerd: str | None = None, conn=None) -> Catalog:
    glossary = Glossary.load(settings.path(settings.metadata.glossary_path))
    if pgerd:
        cat = load_pgerd(pgerd, settings.database.schemas)
    else:
        if conn is None:
            import psycopg
            conn = psycopg.connect(settings.database.dsn, autocommit=False)
            conn.read_only = True
        # taken first: a migration that lands while the build runs changes it again -> rebuilt again
        signature = schema_signature(lambda q: conn.execute(q).fetchall(), settings.database.schemas)
        cat = load_postgres(conn, settings.database.schemas)
        cat.schema_signature = signature
    _scope(cat, settings)
    enrich(cat, settings.metadata, glossary, settings.path(settings.metadata.overlay_path))
    if conn is not None:
        load_lookup_values(conn, cat)
        md = settings.metadata
        if md.count_rows:                              # real sizes where statistics are missing
            load_row_counts(conn, cat, md.count_rows_cap, md.sample_timeout_ms)
        if md.sample_text_values:
            load_text_samples(conn, cat, settings.retrieval.value_index_exclude_columns, md.sample_rows,
                              md.sample_max_values, md.sample_timeout_ms)
        cat.version = cat.fingerprint()
    return cat


def save_catalog(cat: Catalog, path: str | Path) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(cat.to_json(), encoding="utf-8")
    os.replace(tmp, p)                                # never a half-written catalog


def refresh_catalog(settings: Settings) -> Catalog:
    """Rebuild data/catalog.json and the generated concepts from the live database (as
    `nl2sql build-catalog` does). Read-only."""
    from .concepts import build_concepts, save_generated
    cat = build_catalog(settings)
    save_catalog(cat, settings.path(settings.metadata.catalog_path))
    save_generated(build_concepts(load_catalog(settings), settings.concepts),
                   settings.path(settings.concepts.generated_path))
    return cat


def load_catalog(settings: Settings) -> Catalog:
    p = settings.path(settings.metadata.catalog_path)
    if not p.exists():
        raise FileNotFoundError(f"{p} not found - run `python -m nl2sql build-catalog` first")
    cat = Catalog.from_json(p.read_text(encoding="utf-8"))
    _scope(cat, settings)
    # the overlay is re-applied at load so curated edits take effect without a rebuild
    apply_overlay(cat, settings.path(settings.metadata.overlay_path))
    return cat
