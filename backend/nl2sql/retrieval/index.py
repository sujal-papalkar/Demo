"""Search indexes over catalog metadata: BM25 (lexical), value index (literal grounding),
optional dense embeddings, and the verified-example store (few-shot retrieval)."""
from __future__ import annotations

import fnmatch

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import yaml

from ..catalog.models import Catalog, EdgeRole, Sensitivity, TableRole
from .text import STOPWORDS, Glossary, tokenize


class BM25:
    def __init__(self, docs: list[list[str]], k1: float = 1.4, b: float = 0.6):
        self.k1, self.b = k1, b
        self.docs = [Counter(d) for d in docs]
        self.lens = [len(d) for d in docs]
        self.avg = sum(self.lens) / max(1, len(docs))
        df: Counter[str] = Counter()
        for d in self.docs:
            df.update(d.keys())
        n = len(docs)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}
        self.postings: dict[str, list[int]] = defaultdict(list)
        for i, d in enumerate(self.docs):
            for t in d:
                self.postings[t].append(i)

    def scores(self, query: list[str]) -> dict[int, float]:
        out: dict[int, float] = defaultdict(float)
        for t, qtf in Counter(query).items():
            idf = self.idf.get(t)
            if idf is None:
                continue
            for i in self.postings[t]:
                tf = self.docs[i][t]
                norm = tf * (self.k1 + 1) / (tf + self.k1 * (1 - self.b + self.b * self.lens[i] / self.avg))
                out[i] += idf * norm * (1 + 0.2 * (qtf - 1))
        return out


@dataclass
class ValueHit:
    table: str
    column: str
    value: str
    score: float
    matched: tuple[str, ...] = ()       # question tokens this value matched
    source: str = "lexical"             # lexical | root (shared word root) | semantic (vector similarity)


def _near(a: str, b: str) -> bool:
    """Same word in another form or with one typo: diabetes/diabetic, femaile/female.

    Only for words of 5+ letters, so short codes never match loosely."""
    if a == b or min(len(a), len(b)) < 5:
        return a == b
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    if n >= 6 and n >= min(len(a), len(b)) - 2:
        return True                                   # shared stem, different ending
    if abs(len(a) - len(b)) > 1:
        return False
    # edit distance <= 1
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) == 1
    short, long_ = (a, b) if len(a) < len(b) else (b, a)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


_PAREN = re.compile(r"\(([^)]{2,40})\)")


def _acronyms(value: str) -> set[str]:
    """Abbreviations a stored value declares for itself: 'Chronic Kidney Disease (CKD)' -> {'ckd'},
    'Fatty Liver Disease (NAFLD/NASH)' -> {'nafld', 'nash'}. Only short all-caps tokens count."""
    out: set[str] = set()
    for inner in _PAREN.findall(value):
        for part in re.split(r"[/,;]| or ", inner):
            part = part.strip()
            if 2 <= len(part) <= 10 and part.isalnum() and part.upper() == part and any(ch.isalpha() for ch in part):
                out.update(tokenize(part))
    return out


class ValueIndex:
    """Grounds literals in the question to stored values (lookup labels, pg_stats MCVs).

    "patients with diabetes" -> disease_type_master.name = 'Diabetes Mellitus Type 2'
    Prevents the classic failure of filtering on a guessed spelling.
    """

    def __init__(self, catalog: Catalog, exclude_columns: list[str] | None = None,
                 common_token_min_tables: int = 0):
        self.entries: list[tuple[str, str, str, tuple[str, ...]]] = []
        self.by_token: dict[str, list[int]] = defaultdict(list)
        self.aliases: dict[int, set[str]] = defaultdict(set)
        excl = [p.lower() for p in (exclude_columns or [])]
        # schema vocabulary: tokens that occur in many table names
        df: Counter[str] = Counter()
        for t in catalog:
            df.update(set(tokenize(t.name)))
        self.common: set[str] = ({tok for tok, n in df.items() if n >= common_token_min_tables}
                                 if common_token_min_tables else set())
        # schema vocabulary: words used in table and column names. In a question they say where to
        # look ("diagnoses", "complaints"), so they are matched to stored values only exactly.
        self.schema_words: set[str] = set()
        for t in catalog:
            self.schema_words.update(tokenize(t.name))
            for c in t.columns:
                self.schema_words.update(tokenize(c.name))
        self._schema_prefix = {w[:6] for w in self.schema_words if len(w) >= 6}
        for t in catalog:
            if t.role == TableRole.SYSTEM:
                continue
            for c in t.columns:
                if c.sensitivity != Sensitivity.NONE:
                    continue
                if any(fnmatch.fnmatch(c.name.lower(), p) for p in excl):
                    continue
                for v in c.sample_values:
                    toks = tuple(tokenize(v))
                    if not toks or len(v) > 120:
                        continue
                    idx = len(self.entries)
                    self.entries.append((t.fqn, c.name, v, toks))
                    for tok in set(toks):
                        if len(tok) >= 3:
                            self.by_token[tok].append(idx)
                    for alias in _acronyms(v):
                        self.aliases[idx].add(alias)
                        self.by_token[alias].append(idx)
        self._share_abbreviations()

    def _share_abbreviations(self) -> None:
        """An abbreviation one list defines ('Chronic Kidney Disease (CKD)') also names the same
        phrase stored in other lists without it ('Chronic Kidney Disease'). Only definitions whose
        initials spell the abbreviation are used, so this never guesses."""
        defs: dict[frozenset[str], set[str]] = defaultdict(set)
        for idx, aliases in list(self.aliases.items()):
            val = self.entries[idx][2]
            words = re.findall(r"[A-Za-z0-9]+", val.split("(", 1)[0])
            initials = "".join(w[0] for w in words).lower()
            for a in aliases:
                if len(words) >= 2 and initials == a:
                    defs[frozenset(tokenize(" ".join(words)))].add(a)
        if not defs:
            return
        for idx, (_, _, val, _) in enumerate(self.entries):
            key = frozenset(tokenize(_PAREN.sub(" ", val)))
            for a in defs.get(key, ()):
                if a not in self.aliases[idx]:
                    self.aliases[idx].add(a)
                    self.by_token[a].append(idx)

    def __len__(self) -> int:
        return len(self.entries)

    def is_schema_word(self, tok: str) -> bool:
        return tok in self.schema_words or (len(tok) >= 6 and tok[:6] in self._schema_prefix)

    # a value word that occurs in more than this share of stored values is too generic to ground on
    PARTIAL_MAX_DF = 0.01

    def search(self, question: str, limit: int = 12) -> list[ValueHit]:
        qset = set(tokenize(question))
        # question token -> value tokens it stands for (itself, other word forms, one-typo variants)
        forms: dict[str, dict[str, float]] = {}
        for tok in qset:
            m: dict[str, float] = {}
            if tok in self.by_token:
                m[tok] = 1.0
            if len(tok) >= 5 and not self.is_schema_word(tok):
                for vt in self.by_token:
                    if vt != tok and vt[:2] == tok[:2] and _near(tok, vt):
                        m.setdefault(vt, 0.8)
            if m:
                forms[tok] = m
        cand: dict[int, dict[str, float]] = defaultdict(dict)     # entry -> {question token: weight}
        for qt, m in forms.items():
            for vt, w in m.items():
                for i in self.by_token[vt]:
                    cand[i][qt] = max(cand[i].get(qt, 0.0), w)
        n_entries = max(len(self.entries), 1)
        hits = []
        for i, qmatch in cand.items():
            fqn, col, val, toks = self.entries[i]
            matched = sum(qmatch.values())
            hit_alias = (qset & self.aliases.get(i, set())) - self.common
            content = {q for q in qmatch if q not in self.common}
            if hit_alias:
                coverage = 1.0                        # the value's own abbreviation, e.g. "(CKD)"
                matched = max(matched, len(set(toks)) - 1)    # stands for the whole value
            else:
                if not content:
                    continue                          # only schema words matched ("RAC", "patient")
                # how much of the value is in the question; its own abbreviation, e.g. "(CKD)", is an
                # alternative name, so it does not count against a value spelled out in full
                core = set(toks) - (self.aliases.get(i, set()) - qset)
                coverage = min(matched / max(len(core), 1), 1.0)
                if coverage < 0.5:
                    # the value contains a distinctive question word ("diabetes" in
                    # "Type 2 Diabetes Mellitus"): keep it, ranked below fuller matches
                    distinctive = any(len(q) >= 5 and not self.is_schema_word(q)
                                      and len(self.by_token.get(q, ())) <= self.PARTIAL_MAX_DF * n_entries
                                      for q in content)
                    if not distinctive:
                        continue
                    coverage = 0.4 + 0.1 * coverage
            hits.append(ValueHit(fqn, col, val, round(coverage * (1 + 0.1 * matched), 3),
                                 tuple(sorted(qmatch))))
        hits.sort(key=lambda h: (-h.score, len(h.value)))
        return hits[:limit]

    ROOT_LEN = 5

    def by_root(self, words, tables: set[str] | None = None, limit: int = 12) -> list[ValueHit]:
        """Stored values with a word that shares the first ROOT_LEN letters of a given word
        ("cardiac" -> "Cardiology", "Cardiovascular"). Words that name tables or columns, and roots
        shared by too many values, are skipped. `tables` limits the search to those tables."""
        n_entries = max(len(self.entries), 1)
        out: dict[int, set[str]] = defaultdict(set)
        for w in {w for w in words if len(w) >= self.ROOT_LEN + 1 and not self.is_schema_word(w)}:
            root = w[: self.ROOT_LEN]
            idx = {i for vt, ids in self.by_token.items() if vt.startswith(root) for i in ids}
            if len(idx) > self.PARTIAL_MAX_DF * 4 * n_entries:
                continue                                  # too generic a root
            for i in idx:
                if tables is None or self.entries[i][0] in tables:
                    out[i].add(w)
        hits = [ValueHit(self.entries[i][0], self.entries[i][1], self.entries[i][2], 0.5, tuple(sorted(ws)), "root")
                for i, ws in out.items()]
        hits.sort(key=lambda h: (-len(h.matched), len(h.value)))
        return hits[:limit]

    def values_for(self, fqn: str, column: str) -> list[str]:
        return [v for f, c, v, _ in self.entries if f == fqn and c == column]


class Embedder(Protocol):
    """Optional dense retrieval. Plug in any embedding model (local or hosted)."""

    def embed(self, texts: list[str]) -> list[list[float]]: ...


@dataclass
class Example:
    question: str
    sql: str
    tables: list[str]
    notes: str = ""


class NameIndex:
    """Person names stored in the database (patients, staff), so a question that names someone
    ("Kavita More's diagnosis", "patients of Dr. Arvind Sharma") brings that person's table into the
    schema context even without the word "patient" or "doctor".

    Names are personal data: they are read through the executor (read-only), kept in memory only,
    never written to logs or files, and reloaded every ``ttl_s`` seconds so new people are found.
    A match needs two neighbouring words of one person (first + last, first + middle), or one
    capitalised word equal to a first name; a single lower-case word ("more") never matches.
    """

    def __init__(self, sources: list[tuple[str, list[str]]], fetch, ttl_s: float = 600.0):
        self.sources, self.fetch, self.ttl_s = sources, fetch, ttl_s   # fetch(sql) -> rows
        self._loaded_at = -1e18
        self._people: list = []        # (table, columns, token set per column, stored values)
        self._lock = __import__("threading").Lock()

    @classmethod
    def from_catalog(cls, catalog: Catalog, fetch, name_columns: list[str], ttl_s: float = 600.0) -> "NameIndex":
        sources = []
        for t in catalog:
            if t.kind != "table" or t.role in (TableRole.LOOKUP, TableRole.SYSTEM):
                continue
            cols = [n for n in name_columns if t.column(n) is not None]
            if len(cols) >= 2 and "first_name" in cols:
                sources.append((t.fqn, cols))
        return cls(sources, fetch, ttl_s)

    def _load(self) -> None:
        import time
        people = []
        for fqn, cols in self.sources:
            schema, name = fqn.split(".", 1)
            sel = ", ".join(f'"{c}"' for c in cols)
            try:
                rows = self.fetch(f'SELECT DISTINCT {sel} FROM "{schema}"."{name}" LIMIT 100000')
            except Exception:
                continue                       # names are optional evidence
            for r in rows:
                raw = [str(v).strip() if v else "" for v in r]
                people.append((fqn, cols, [set(tokenize(v, drop_stop=False)) for v in raw], raw))
        self._people, self._loaded_at = people, time.monotonic()

    def search(self, question: str) -> list[ValueHit]:
        import time
        if not self.sources:
            return []
        with self._lock:
            if time.monotonic() - self._loaded_at > self.ttl_s:
                self._load()
        words = [re.sub(r"['’]s$", "", w).strip(".'’")          # "More's" -> "More"
                 for w in re.findall(r"[A-Za-z][A-Za-z.'’]*", question)]
        low = [w.lower() for w in words]
        pairs = set(zip(low, low[1:]))
        caps = {w.lower() for w in words if w and w[0].isupper()}
        hits: dict[tuple[str, str], ValueHit] = {}
        for fqn, cols, toks, raw in self._people:
            fi = cols.index("first_name")
            first = toks[fi] - {"dr", "mr", "mrs", "ms"}
            for a, b in pairs:
                if a not in first:
                    continue
                j = next((j for j in range(len(cols)) if j != fi and b in toks[j]), None)
                if j is not None:                  # stored spelling, so the SQL can match it exactly
                    hits.setdefault((fqn, cols[fi], raw[fi]), ValueHit(fqn, cols[fi], raw[fi], 1.0, (a, b), "name"))
                    hits.setdefault((fqn, cols[j], raw[j]), ValueHit(fqn, cols[j], raw[j], 1.0, (a, b), "name"))
            one = (first & caps) - STOPWORDS
            if one and not any(k[0] == fqn for k in hits):
                hits.setdefault((fqn, cols[fi], raw[fi]), ValueHit(fqn, cols[fi], raw[fi], 0.9, tuple(sorted(one)), "name"))
        strong = {k[0] for k, h in hits.items() if h.score >= 1.0}
        used = {w for h in hits.values() if h.score >= 1.0 for w in h.matched}
        # a full name found: drop first-name-only guesses for that table or on the same words
        return [h for k, h in hits.items()
                if h.score >= 1.0 or (k[0] not in strong and not set(h.matched) <= used)][:12]


class ExampleStore:
    """Verified question->SQL pairs used as few-shot examples (validated at load time).

    Loaded from a file, the store re-reads it when it changes, so examples approved with
    ``python -m nl2sql examples approve`` are used without restarting the server. An example is
    used only when it is really similar: at least ``min_overlap`` of its words occur in the question
    (one shared word such as "patients" is not enough).
    """

    def __init__(self, examples: list[Example], path: str | Path | None = None, min_overlap: float = 0.5):
        self.path, self.min_overlap = (Path(path) if path else None), min_overlap
        self._mtime = self._stat()
        self._set(examples)

    def _set(self, examples: list[Example]) -> None:
        toks = [tokenize(e.question) for e in examples]
        # one assignment, so a reader never sees examples and their index out of step
        self._state = (examples, BM25(toks) if examples else None, [set(x) for x in toks])

    @property
    def examples(self) -> list[Example]:
        return self._state[0]

    def _stat(self) -> float | None:
        try:
            return self.path.stat().st_mtime if self.path else None
        except OSError:
            return None

    @staticmethod
    def _read(p: Path) -> list[Example]:
        if not p.exists():
            return []
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or []
        return [Example(question=r["question"], sql=r["sql"].strip(), tables=r.get("tables", []),
                        notes=r.get("notes", "")) for r in raw]

    @classmethod
    def load(cls, path: str | Path, min_overlap: float = 0.5) -> "ExampleStore":
        return cls(cls._read(Path(path)), path, min_overlap)

    def _refresh(self) -> None:
        m = self._stat()
        if self.path is None or m == self._mtime:
            return
        self._mtime = m
        try:
            self._set(self._read(self.path))
        except Exception:          # a half-written or broken file: keep the examples we have
            pass

    def search(self, question: str, k: int = 3, exclude_exact: bool = False) -> list[Example]:
        self._refresh()
        examples, bm25, words = self._state
        if not bm25:
            return []
        q = tokenize(question)
        qset = set(q)
        ranked = sorted(bm25.scores(q).items(), key=lambda x: -x[1])
        out = []
        for i, score in ranked:
            if score <= 0:
                break
            ex = examples[i]
            if exclude_exact and ex.question.strip().lower() == question.strip().lower():
                continue
            shared = len(words[i] & qset)
            if not words[i] or shared / len(words[i]) < self.min_overlap or (shared < 2 and len(words[i]) > 1):
                continue
            out.append(ex)
            if len(out) == k:
                break
        return out


class CatalogIndex:
    """Table-level and column-level BM25 over generated documents."""

    def __init__(self, catalog: Catalog, glossary: Glossary):
        self.catalog = catalog
        self.glossary = glossary
        self.table_ids: list[str] = []
        table_docs: list[list[str]] = []
        self.col_ids: list[tuple[str, str]] = []
        col_docs: list[list[str]] = []
        # Scoping/audit FK columns (clinic_id, created_by) exist on most tables; indexing them
        # everywhere would make "clinic" or "user" carry no signal. They stay indexed on the
        # referenced hub table itself.
        noisy = {(t.fqn, fk.columns[0]) for t, fk in catalog.all_foreign_keys()
                 if fk.role in (EdgeRole.TENANT, EdgeRole.AUDIT)}
        noisy_names = {c for _, c in noisy}
        for t in catalog:
            if t.role == TableRole.SYSTEM:
                continue
            name_toks = tokenize(glossary.humanize(t.name))
            doc = name_toks * 3 + tokenize(" ".join(t.synonyms)) * 3
            doc += tokenize(t.description or "") + tokenize(t.comment or "")
            for c in t.columns:
                if (c.sensitivity == Sensitivity.SECRET or (t.fqn, c.name) in noisy
                        or (c.name in noisy_names and not c.pk)
                        or c.name in ("created_on", "updated_on", "is_active", "id")):
                    continue
                doc += tokenize(glossary.humanize(c.name))
                ctoks = tokenize(glossary.humanize(c.name)) * 2 + tokenize(c.comment or "")
                self.col_ids.append((t.fqn, c.name))
                col_docs.append(ctoks + name_toks)
            self.table_ids.append(t.fqn)
            table_docs.append(doc)
        self.tables = BM25(table_docs)
        self.columns = BM25(col_docs)

    def search_tables(self, tokens: list[str], k: int) -> list[tuple[str, float]]:
        s = self.tables.scores(tokens)
        return [(self.table_ids[i], v) for i, v in sorted(s.items(), key=lambda x: -x[1])[:k]]

    def search_columns(self, tokens: list[str], k: int) -> list[tuple[str, str, float]]:
        s = self.columns.scores(tokens)
        return [(*self.col_ids[i], v) for i, v in sorted(s.items(), key=lambda x: -x[1])[:k]]
