"""Result verification: cheap rule checks after a query runs, and before "unanswerable" is accepted.

When a check fires, the pipeline regenerates the SQL once, with the problem as feedback and, where
useful, extra tables added to the schema context. The model is not called for the checks themselves.

  other_sources     the question's term is stored in more than one lookup list (e.g. a condition kept
                    as a comorbidity and as a diagnosis) and the SQL used only some of them
  empty_result      0 rows: report filter literals that match no stored value (live, read-only probe)
  missing_names     the question asks for names but the result has no name/label column
  unused_values     the question names a stored value (a city, a condition) the SQL never uses
  fan_out           COUNT without DISTINCT of a table while a child table (many rows each) is joined
  impossible_count  a single count larger than the rows of the table it counts (live, read-only)
  unanswerable_with_matches
                    the model gave up although the question's terms match stored values

Everything is derived from the catalog and the question's value matches; nothing is per-question.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

from ..catalog.models import Catalog, Sensitivity, TableRole
from ..config import VerifyCfg
from ..retrieval.index import ValueHit

log = logging.getLogger("nl2sql.verify")
_LITERAL = re.compile(r"'((?:[^']|'')*)'")
_WORD = re.compile(r"[A-Za-z0-9]{3,}")


@dataclass
class Issue:
    kind: str
    message: str                                  # feedback for the model
    add_tables: list[str] = field(default_factory=list)
    note: str = ""                                # short caveat for the user if it is still flagged

    def caveat(self) -> str:
        return self.note or _NOTES.get(self.kind, "")


_NOTES = {
    "other_sources": "The question's term is also recorded in tables this answer may not include.",
    "empty_result": "No rows matched; the filter values may not match how the data is stored.",
    "missing_names": "Names were asked for but are not in the result.",
    "unused_values": "The answer may not apply every filter named in the question.",
    "fan_out": "The count may be inflated by repeated rows from a join.",
    "impossible_count": "The count is larger than the number of records it counts; it may be wrong.",
}


class ResultVerifier:
    def __init__(self, catalog: Catalog, retriever, cfg: VerifyCfg, validator=None, executor=None):
        self.catalog = catalog
        self.retriever = retriever
        self.cfg = cfg
        self.validator = validator
        self.executor = executor

    # ------------------------------------------------------------ helpers
    def _strong(self, hits: list[ValueHit]) -> list[ValueHit]:
        vi = self.retriever.values
        return [h for h in hits if h.score >= self.cfg.strong_score
                and not all(vi.is_schema_word(t) for t in h.matched)]

    @staticmethod
    def _literals(sql: str) -> tuple[set[str], list[str]]:
        """String literals of the SQL: exact ones, and the inner text of LIKE patterns ('%kidney%')."""
        exact, patterns = set(), []
        for lit in _LITERAL.findall(sql):
            lit = lit.replace("''", "'").lower()
            if "%" in lit or "_" in lit.strip():
                patterns += [p for p in re.split(r"[%_]+", lit) if len(p.strip()) >= 3]
            exact.add(lit.strip())
        return exact, [p.strip() for p in patterns]

    @staticmethod
    def _used(hit: ValueHit, sql_lower: str, exact: set[str], patterns: list[str]) -> bool:
        """The SQL reads this hit's table and filters on its value (exactly or by a LIKE pattern)."""
        if hit.table.lower() not in sql_lower:
            return False
        v = hit.value.lower()
        return v in exact or any(p in v for p in patterns)

    def _users(self, lookup: str, question: str = "") -> list[str]:
        """Tables that store this list's ids; limited to the modules (schemas) the question names."""
        users = list(self.retriever.used_by.get(lookup, []))
        words = set(re.findall(r"[a-z0-9]+", question.lower()))
        named = {s for s in self._schemas() if s in words}
        return [t for t in users if t.split(".")[0] in named] if named else users

    def _schemas(self) -> set[str]:
        return {t.split(".")[0].lower() for t in self.catalog.tables}

    def _name_words(self, fqn: str) -> set[str]:
        """Words of a table name without module (schema) words, roughly stemmed: rac_visit_comorbidities
        -> {visit, comorb}. Used to tell sibling tables (same record kept per module/stage) apart from
        unrelated users of a shared list."""
        skip = self._schemas() | {"master", "mapping", "map", "details", "detail", "data", "info"}
        return {w.rstrip("s")[:6] for w in fqn.split(".")[-1].lower().split("_") if w and w not in skip}

    def _siblings(self, table: str, read: list[str]) -> bool:
        """`table` keeps the same record as one of `read` in another module or stage: same concept
        family when the concept catalog is loaded, else a shared table-name word."""
        concepts = getattr(self.retriever, "concepts", None)
        if concepts is not None and concepts.family_of:
            fam = concepts.family_of.get(table)
            return bool(fam) and any(concepts.family_of.get(r) is fam for r in read)
        words = set().union(*(self._name_words(t) for t in read)) if read else set()
        return bool(self._name_words(table) & words)

    # ------------------------------------------------------------ checks
    def other_sources(self, sql: str, hits: list[ValueHit], question: str = "") -> Issue | None:
        """The SQL filters on a term that is also recorded elsewhere: in another list holding the same
        term, or in sibling tables of the same list (e.g. the same diagnosis table in another module)."""
        sql_l = sql.lower()
        exact, patterns = self._literals(sql)
        is_lookup = lambda h: self.catalog.tables[h.table].role == TableRole.LOOKUP
        lk = [h for h in self._strong(hits) if is_lookup(h)]            # candidate other sources
        used = [h for h in hits if is_lookup(h) and self._used(h, sql_l, exact, patterns)]
        if not used:
            return None
        used_tables = {h.table for h in used}
        used_tokens = set().union(*(set(h.matched) for h in used))
        lines, add = [], []
        for h in {h.table: h for h in used}.values():                   # same list, sibling tables
            read = [t for t in self._users(h.table) if t.lower() in sql_l]
            sib = [t for t in self._users(h.table, question)
                   if t.lower() not in sql_l and self._siblings(t, read)]
            if sib:
                shown = sib[: self.cfg.max_added_tables]
                lines.append(f"- {h.value!r} ({h.table}) is also recorded in: {', '.join(shown)} "
                             f"(your query reads only {', '.join(read)})")
                add += shown
        for h in lk:
            m = set(h.matched)
            if h.table in used_tables or not (m & used_tokens):
                continue
            if m < used_tokens:                     # matches less of the question than the term used
                continue                            # ('Kidney' next to 'Chronic Kidney Disease')
            users = [t for t in self._users(h.table, question) if t.lower() not in sql_l]
            if not users:
                continue
            shown = users[: self.cfg.max_added_tables]
            lines.append(f"- {h.value!r} in {h.table}.{h.column}, recorded in: {', '.join(shown)}")
            add += [h.table] + shown
        if not lines:
            return None
        kept = list(dict.fromkeys(t for h in used for t in self._users(h.table) if t.lower() in sql_l))
        return Issue("other_sources",
                     "RESULT CHECK: the question's term is also stored in places your query did not search:\n"
                     + "\n".join(lines) +
                     (f"\nYour query already searches: {', '.join(kept)}. The new query must still search "
                      "ALL of them." if kept else "") +
                     "\nKeep every source your query already searches and ADD these when they record the same "
                     "fact for the same person (e.g. another module, or a second list that keeps the same "
                     "terms): UNION the matching keys from all of them. If they mean something else (e.g. a "
                     "relative's history), keep your query unchanged and say why in assumptions.",
                     list(dict.fromkeys(add))[: self.cfg.max_added_tables * 2])

    def unanswerable_with_matches(self, hits: list[ValueHit]) -> Issue | None:
        strong = self._strong(hits)
        if not strong:
            return None
        lines, add = [], []
        for h in strong[:6]:
            users = self._users(h.table)[: self.cfg.max_added_tables] if \
                self.catalog.tables[h.table].role == TableRole.LOOKUP else []
            lines.append(f"- {h.value!r} in {h.table}.{h.column}"
                         + (f", recorded in: {', '.join(users)}" if users else ""))
            add += [h.table] + users
        return Issue("unanswerable_with_matches",
                     "RESULT CHECK: you answered unanswerable, but the question's terms match stored values:\n"
                     + "\n".join(lines) +
                     "\nThese tables are now in the schema. Columns marked '-> table.column' can be joined "
                     "directly. Answer with SQL unless the data truly cannot answer the question.",
                     list(dict.fromkeys(add))[: self.cfg.max_added_tables * 2])

    def missing_names(self, question: str, columns: list[str], row_count: int, pii_ok: bool,
                      requested: str = "") -> Issue | None:
        if not pii_ok or row_count == 0:
            return None
        words = set(re.findall(r"[a-z]+", (question + " " + requested).lower()))
        if not words & set(self.cfg.name_request_words):
            return None
        if any(k in c.lower() for c in columns for k in ("name", "label", "title")):
            return None
        return Issue("missing_names",
                     "RESULT CHECK: the question asks for names, but the result has no name column "
                     f"(columns: {', '.join(columns)}). Return the person's name (or the item's label) next "
                     "to the id.")

    def unused_values(self, sql: str, hits: list[ValueHit]) -> Issue | None:
        """A value the question names in full (e.g. a city) that the SQL does not use at all."""
        from ..retrieval.index import _near
        from ..retrieval.text import tokenize
        strong = self._strong(hits)
        strong = [h for h in strong if not any(set(h.matched) < set(o.matched) for o in strong)]
        if not strong:
            return None
        exact, patterns = self._literals(sql)
        lit_toks = set(tokenize(" ".join(list(exact) + patterns)))
        vi = self.retriever.values
        groups: dict[frozenset, list[ValueHit]] = {}
        for h in strong:
            words = frozenset(t for t in h.matched if not vi.is_schema_word(t))
            if words:
                groups.setdefault(words, []).append(h)
        lines = []
        for words, hs in groups.items():
            if any(w in lit_toks or any(_near(w, x) for x in lit_toks) for w in words):
                continue
            h = hs[0]
            lines.append(f"- {h.value!r} (stored in {h.table}.{h.column})")
        if not lines:
            return None
        return Issue("unused_values",
                     "RESULT CHECK: the question names these stored values, but the query does not filter "
                     "on them:\n" + "\n".join(lines) +
                     "\nIf the question asks to filter on them, add the filter (join the table if needed). "
                     "If they are not a filter in this question, return the same SQL and say why in "
                     "assumptions.", list(dict.fromkeys(h.table for hs in groups.values() for h in hs))[:4])

    def _counts(self, sql: str):
        """(count expression, counted table fqn, distinct?, child tables joined to it) for each COUNT."""
        try:
            tree = sqlglot.parse_one(sql, read="postgres")
        except Exception:
            return []
        out = []
        for sel in tree.find_all(exp.Select):
            aliases: dict[str, str] = {}
            for t in sel.find_all(exp.Table):
                if t.find_ancestor(exp.Select) is not sel:
                    continue
                fqn = f"{t.db}.{t.name}" if t.db else t.name
                if fqn in self.catalog.tables:
                    aliases[t.alias_or_name] = fqn
            if not aliases:
                continue
            first = sel.args.get("from")
            first_t = first.find(exp.Table) if first else None
            first_fqn = aliases.get(first_t.alias_or_name) if first_t is not None else None
            for cnt in sel.find_all(exp.Count):
                if cnt.find_ancestor(exp.Select) is not sel:
                    continue
                arg = cnt.this
                distinct = isinstance(arg, exp.Distinct)
                if isinstance(arg, exp.Column):
                    counted = aliases.get(arg.table)
                    if counted:
                        tbl = self.catalog.tables[counted]
                        pk = (tbl.primary_key or ["id"])[0]
                        if arg.name != pk:
                            fk = next((f for f in tbl.foreign_keys if f.columns == [arg.name]), None)
                            counted = fk.ref_fqn if fk and fk.ref_fqn in self.catalog.tables else None
                elif isinstance(arg, exp.Star):
                    counted = first_fqn
                else:
                    counted = None
                if not counted:
                    continue
                children = [f for f in aliases.values() if f != counted and any(
                    fk.ref_fqn == counted for fk in self.catalog.tables[f].foreign_keys)]
                out.append((cnt.sql(dialect="postgres"), counted, distinct, children))
        return out

    def fan_out(self, sql: str, intent: str = "") -> Issue | None:
        """COUNT without DISTINCT of a table while a table with several rows per row of it is joined."""
        for expr, counted, distinct, children in self._counts(sql):
            if distinct or not children:
                continue
            if expr.upper().startswith("COUNT(*)") and intent and intent != "count":
                continue
            pk = (self.catalog.tables[counted].primary_key or ["id"])[0]
            return Issue("fan_out",
                         f"RESULT CHECK: {expr} counts rows of {counted} after joining "
                         f"{', '.join(children)}, which can hold several rows for each {counted} row, so the "
                         f"count can be inflated. If the question counts {counted} records, use "
                         f"COUNT(DISTINCT <alias>.{pk}) (or EXISTS instead of the join). If it really counts "
                         f"the joined rows, return the same SQL and say so in assumptions.")
        return None

    def impossible_count(self, sql: str, columns: list[str], rows: list, user) -> Issue | None:
        """A single counted number larger than the number of rows of the table it counts."""
        if len(rows) != 1 or not (self.validator and self.executor):
            return None
        nums = [v for v in rows[0] if isinstance(v, int) and not isinstance(v, bool)]
        counts = self._counts(sql)
        if not nums or not counts:
            return None
        counted = counts[0][1]
        total = self._run(f"SELECT COUNT(*) AS n FROM {counted} AS t", user)
        if not total:
            return None
        try:
            n = int(float(total[0]))
        except ValueError:
            return None
        if max(nums) > n:
            return Issue("impossible_count",
                         f"RESULT CHECK: the result {max(nums)} is larger than the number of rows of "
                         f"{counted} ({n}) that you can see. Count distinct keys, or fix the joins.")
        return None

    def empty_result(self, sql: str, hits: list[ValueHit], user, question: str = "") -> Issue | None:
        parts = ["RESULT CHECK: the query returned 0 rows."]
        for col_ref, literal, similar in self._probe_literals(sql, user):
            if similar:
                parts.append(f"- {col_ref} has no value like {literal!r}; stored values include: "
                             + ", ".join(repr(s) for s in similar))
            else:
                parts.append(f"- {col_ref} has no value like {literal!r}.")
        other = self.other_sources(sql, hits, question)
        if other:
            parts.append(other.message.replace("RESULT CHECK: ", ""))
        parts.append("Fix the filters if they do not match stored data. If an empty result is genuinely "
                     "correct, return the same SQL.")
        return Issue("empty_result", "\n".join(parts), other.add_tables if other else [])

    # ------------------------------------------------------------ live probe
    def _probe_literals(self, sql: str, user) -> list[tuple[str, str, list[str]]]:
        """For string filters (col = 'x', col ILIKE '%x%', col IN (...)), look up stored values of
        that column that resemble the literal. Read-only, bounded, through the validator (tenant
        scope, PII rules) and executor (timeouts). PII and secret columns are never probed."""
        if not (self.cfg.probe_values and self.validator and self.executor):
            return []
        try:
            tree = sqlglot.parse_one(sql, read="postgres")
        except Exception:
            return []
        aliases: dict[str, str] = {}
        for t in tree.find_all(exp.Table):
            fqn = f"{t.db}.{t.name}" if t.db else t.name
            if fqn in self.catalog.tables:
                aliases[t.alias_or_name] = fqn
        out, seen = [], set()
        for node in tree.find_all(exp.EQ, exp.ILike, exp.Like, exp.In):
            col = node.this if isinstance(node.this, exp.Column) else None
            lits = ([node.expression] if not isinstance(node, exp.In) else node.expressions)
            lits = [l for l in lits if isinstance(l, exp.Literal) and l.is_string]
            if col is None or not lits:
                continue
            fqn = aliases.get(col.table)
            table = self.catalog.tables.get(fqn) if fqn else None
            c = table.column(col.name) if table else None
            if c is None or c.sensitivity != Sensitivity.NONE or not c.is_textual:
                continue
            for lit in lits:
                literal = lit.this.strip("%").strip()
                key = (fqn, c.name, literal.lower())
                if not literal or key in seen or len(out) >= self.cfg.probe_max_filters:
                    continue
                seen.add(key)
                if self._exists(fqn, c.name, literal, user):
                    continue
                out.append((f"{fqn}.{c.name}", literal, self._similar(fqn, c.name, literal, user)))
        return out

    def _run(self, sql: str, user) -> list[str]:
        try:
            vq = self.validator.validate(sql, user, max_rows=self.cfg.probe_limit)
            res = self.executor.run(vq.sql, self.cfg.probe_limit)
            return [str(r[0]) for r in res.rows if r and r[0] is not None]
        except Exception as e:                         # a failed probe never blocks the answer
            log.info("value probe skipped: %s", e)
            return []

    def _exists(self, fqn: str, col: str, literal: str, user) -> bool:
        words = _WORD.findall(literal)
        if not words:
            return True
        cond = " AND ".join(f"CAST(t.\"{col}\" AS TEXT) ILIKE '%{w}%'" for w in words[:4])
        return bool(self._run(f'SELECT DISTINCT CAST(t."{col}" AS TEXT) AS v FROM {fqn} AS t WHERE {cond}', user))

    def _similar(self, fqn: str, col: str, literal: str, user) -> list[str]:
        words = [w for w in _WORD.findall(literal) if len(w) >= 3]
        if not words:
            return []
        cond = " OR ".join(f"CAST(t.\"{col}\" AS TEXT) ILIKE '%{w[:5]}%'" for w in words[:4])
        return self._run(f'SELECT DISTINCT CAST(t."{col}" AS TEXT) AS v FROM {fqn} AS t WHERE {cond}', user)

