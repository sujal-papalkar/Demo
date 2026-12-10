"""Build / load the enriched catalog snapshot.

The snapshot (data/catalog.json) is rebuilt by `nl2sql build-catalog` whenever the
schema changes (CI job or nightly). Its fingerprint keys the query cache, so a
schema change automatically invalidates cached SQL.
"""
from __future__ import annotations

from pathlib import Path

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


def build_catalog(settings: Settings, pgerd: str | None = None, conn=None) -> Catalog:
    glossary = Glossary.load(settings.path(settings.metadata.glossary_path))
    if pgerd:
        cat = load_pgerd(pgerd, settings.database.schemas)
    else:
        if conn is None:
            import psycopg
            conn = psycopg.connect(settings.database.dsn, autocommit=False)
            conn.read_only = True
        cat = load_postgres(conn, settings.database.schemas)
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
    p.write_text(cat.to_json(), encoding="utf-8")


def load_catalog(settings: Settings) -> Catalog:
    p = settings.path(settings.metadata.catalog_path)
    if not p.exists():
        raise FileNotFoundError(f"{p} not found - run `python -m nl2sql build-catalog` first")
    cat = Catalog.from_json(p.read_text(encoding="utf-8"))
    _scope(cat, settings)
    # the overlay is re-applied at load so curated edits take effect without a rebuild
    apply_overlay(cat, settings.path(settings.metadata.overlay_path))
    return cat
