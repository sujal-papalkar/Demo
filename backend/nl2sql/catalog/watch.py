"""Keep the catalog in step with the database after the main application's migrations.

The catalog (data/catalog.json) is a snapshot of the schema. `SchemaWatcher.check_once` compares its
signature with the live one (a few tens of milliseconds); when they differ it rebuilds the snapshot
and hands the new catalog to `reload`, which switches the running API to it. While a rebuild runs,
questions keep being answered with the old catalog. A failed rebuild is retried at the next check.
"""
from __future__ import annotations

import logging
from typing import Callable

log = logging.getLogger("nl2sql")


class SchemaWatcher:
    def __init__(self, known: str, signature: Callable[[], str], rebuild: Callable[[], str],
                 reload: Callable[[], None], auto_rebuild: bool = True):
        self.known = known                  # signature the running catalog was built from
        self.signature, self.rebuild, self.reload = signature, rebuild, reload
        self.auto_rebuild = auto_rebuild
        self._warned = ""

    def check_once(self) -> bool:
        """True when the catalog was rebuilt and reloaded."""
        try:
            live = self.signature()
        except Exception as e:                          # database unreachable: try again later
            log.warning("schema check skipped: %s", type(e).__name__)
            return False
        if not live or live == self.known:
            return False
        if not self.auto_rebuild:
            if live != self._warned:
                log.warning("database schema changed since the catalog was built: run "
                            "`python -m nl2sql build-catalog` and restart the API")
                self._warned = live
            return False
        log.warning("database schema changed since the catalog was built: rebuilding it")
        try:
            built = self.rebuild()
            self.reload()
        except Exception:
            log.exception("catalog rebuild failed; still using the previous catalog, retrying at the next check")
            return False
        self.known = built or live
        log.warning("catalog rebuilt and loaded")
        return True
