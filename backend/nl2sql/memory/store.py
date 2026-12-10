"""Conversation memory and query cache.

In-memory implementations are thread-safe and bounded; swap for Redis/Postgres
by implementing the same methods (keep this store OUTSIDE the business schemas).
"""
from __future__ import annotations

import hashlib
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Turn:
    question: str
    standalone_question: str
    sql: str | None
    tables: list[str]
    result_columns: list[str] = field(default_factory=list)
    result_preview: str = ""
    row_count: int | None = None
    status: str = "ok"
    clarifying_question: str = ""                     # what the bot asked back (status clarify)
    options: list[str] = field(default_factory=list)  # the choices it offered
    ts: float = field(default_factory=time.time)


class SessionStore:
    def __init__(self, max_turns: int = 10, ttl_s: int = 3600, max_sessions: int = 10000):
        self.max_turns, self.ttl_s, self.max_sessions = max_turns, ttl_s, max_sessions
        self._data: OrderedDict[str, list[Turn]] = OrderedDict()
        self._lock = threading.Lock()

    def history(self, session_id: str) -> list[Turn]:
        with self._lock:
            turns = self._data.get(session_id, [])
            fresh = [t for t in turns if time.time() - t.ts < self.ttl_s]
            return list(fresh[-self.max_turns:])

    def append(self, session_id: str, turn: Turn) -> None:
        with self._lock:
            turns = self._data.setdefault(session_id, [])
            turns.append(turn)
            del turns[:-self.max_turns]
            self._data.move_to_end(session_id)
            while len(self._data) > self.max_sessions:
                self._data.popitem(last=False)

    def clear(self, session_id: str) -> None:
        with self._lock:
            self._data.pop(session_id, None)


def normalize_question(q: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s%<>=.-]", " ", q.lower())).strip()


class QueryCache:
    """Caches validated SQL (not rows) for standalone questions.

    Key = normalized question + caller scope + catalog version, so a schema change
    or a different tenant scope never reuses an entry. Rows are always re-fetched.
    """

    def __init__(self, max_items: int = 5000, ttl_s: int = 24 * 3600):
        self.max_items, self.ttl_s = max_items, ttl_s
        self._d: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()

    @staticmethod
    def key(question: str, scope: str, version: str) -> str:
        return hashlib.sha256(f"{normalize_question(question)}|{scope}|{version}".encode()).hexdigest()

    def get(self, key: str) -> Any | None:
        with self._lock:
            hit = self._d.get(key)
            if not hit or time.time() - hit[0] > self.ttl_s:
                return None
            self._d.move_to_end(key)
            return hit[1]

    def put(self, key: str, value: Any) -> None:
        with self._lock:
            self._d[key] = (time.time(), value)
            self._d.move_to_end(key)
            while len(self._d) > self.max_items:
                self._d.popitem(last=False)
