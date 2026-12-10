"""Catalog kept in step with the database after migrations: signature, watcher, and the API reload."""
from __future__ import annotations

import logging

from nl2sql.catalog.models import Catalog, Column, Table
from nl2sql.catalog.store import schema_signature
from nl2sql.catalog.watch import SchemaWatcher


def _db(cols="c1", fks="f1", alembic=("0121",)):
    def run(sql):
        if "alembic_version" in sql and "to_regclass" not in sql:
            return [[",".join(alembic)]]
        return [[cols, fks, alembic is not None]]
    return run


def test_signature_changes_with_columns_links_and_migration_version():
    base = schema_signature(_db(), ["public"])
    assert base == schema_signature(_db(), ["public"])                    # stable
    assert base != schema_signature(_db(cols="c2"), ["public"])           # a column added / retyped
    assert base != schema_signature(_db(fks="f2"), ["public"])            # a link added
    assert base != schema_signature(_db(alembic=("0122",)), ["public"])   # a data-only migration
    assert schema_signature(_db(alembic=None), ["public"])                # no alembic table: still works


def test_signature_is_saved_with_the_catalog():
    cat = Catalog({"public.t": Table("public", "t", [Column("id", "integer")])}, schema_signature="abc")
    assert Catalog.from_json(cat.to_json()).schema_signature == "abc"
    old = '{"source": "x", "version": "v", "tables": []}'                 # catalogs built before
    assert Catalog.from_json(old).schema_signature == ""


class Calls:
    def __init__(self, live="new", fail_rebuild=False, fail_check=False):
        self.live, self.fail_rebuild, self.fail_check = live, fail_rebuild, fail_check
        self.rebuilt = self.reloaded = 0

    def signature(self):
        if self.fail_check:
            raise ConnectionError("db down")
        return self.live

    def rebuild(self):
        if self.fail_rebuild:
            raise RuntimeError("boom")
        self.rebuilt += 1
        return self.live

    def reload(self):
        self.reloaded += 1


def _watcher(c, known="old", auto=True):
    return SchemaWatcher(known, c.signature, c.rebuild, c.reload, auto_rebuild=auto)


def test_unchanged_schema_does_nothing():
    c = Calls(live="old")
    assert _watcher(c).check_once() is False and (c.rebuilt, c.reloaded) == (0, 0)


def test_changed_schema_is_rebuilt_and_loaded_once():
    c = Calls()
    w = _watcher(c)
    assert w.check_once() is True and (c.rebuilt, c.reloaded) == (1, 1) and w.known == "new"
    assert w.check_once() is False and c.rebuilt == 1                    # now in step


def test_failures_keep_the_old_catalog_and_retry_later(caplog):
    c = Calls(fail_rebuild=True)
    w = _watcher(c)
    with caplog.at_level(logging.ERROR, "nl2sql"):
        assert w.check_once() is False
    assert c.reloaded == 0 and w.known == "old" and "rebuild failed" in caplog.text
    c.fail_rebuild = False
    assert w.check_once() is True                                        # next check succeeds
    down = Calls(fail_check=True)
    assert _watcher(down).check_once() is False and down.rebuilt == 0   # database unreachable


def test_without_auto_rebuild_it_only_warns_once(caplog):
    c = Calls()
    w = _watcher(c, auto=False)
    with caplog.at_level(logging.WARNING, "nl2sql"):
        assert w.check_once() is False and w.check_once() is False
    assert c.rebuilt == 0 and caplog.text.count("schema changed") == 1


def test_reload_keeps_chat_history_llm_and_database_pool(monkeypatch):
    import nl2sql.api.app as api
    old = type("P", (), {"llm": "llm", "executor": "pool", "sessions": "history", "cache": "cache"})()
    built = {}

    def fake_build(settings, llm=None, executor=None, **kw):
        built.update(llm=llm, executor=executor)
        return type("P", (), {"sessions": None, "cache": None})()
    monkeypatch.setattr(api, "build_pipeline", fake_build)
    monkeypatch.setitem(api.state, "pipeline", old)
    api._reload_pipeline(api.get_settings())
    new = api.state["pipeline"]
    assert new is not old and built == {"llm": "llm", "executor": "pool"}
    assert (new.sessions, new.cache) == ("history", "cache")
