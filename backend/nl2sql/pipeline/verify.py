"""Result verification: cheap rule checks after a query runs, and before "unanswerable" is accepted.

When a check fires, the pipeline regenerates the SQL once, with the problem as feedback and, where
useful, extra tables added to the schema context. The model is not called for the checks themselves.

  other_sources     the question's term is stored in more than one lookup list (e.g. a condition kept
                    as a comorbidity and as a diagnosis) and the SQL used only some of them
  empty_result      0 rows: report filter literals that match no stored value (live, read-only probe);
                    regenerates only with a lead (a filter value that is not stored, or another table
                    that keeps the term). With every filter value stored the empty result is genuine:
                    no regeneration, and explain_empty says which step or condition left no rows
  missing_names     the question asks for names but the result has no name/label column
  unused_values     the question names a stored value (a city, a condition) the SQL never uses
  fan_out           COUNT without DISTINCT of a table while a child table (many rows each) is joined
  impossible_count  a single count larger than the rows of the table it counts (live, read-only)
  unanswerable_with_matches
                    the model gave up although the question's terms match stored values
Before the query runs (no data needed):
  unknown_join      a join condition no relationship supports
  text_equality     text people type (names, places: attributes the concepts match with ILIKE)
                    compared with = or IN instead of TRIM(col) ILIKE '%value%'
  hidden_filter     a list filtered on several values of one field (two cities, two conditions)
                    that does not show that field, so rows cannot be told apart
  intent_mismatch   a count question answered with rows, or a list question with one number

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
    also: list[str] = field(default_factory=list)  # other checks merged into this one

    def caveat(self) -> str:
        return self.note or _NOTES.get(self.kind, "")


_NOTES = {
    "other_sources": "The question's term is also recorded in tables this answer may not include.",
    "empty_result": "No rows matched; the filter values may not match how the data is stored.",
    "missing_names": "Names were asked for but are not in the result.",
    "unused_values": "The answer may not apply every filter named in the question.",
    "fan_out": "The count may be inflated by repeated rows from a join.",
    "impossible_count": "The count is larger than the number of records it counts; it may be wrong.",
    "unknown_join": "The query joins tables on columns with no known relationship; check the result.",
    "intent_mismatch": "The result's shape may not match the question (a count versus a list).",
    "text_equality": "Names or places were matched exactly; similar spellings may be missing.",
    "hidden_filter": "The result does not show which of the requested values each row matched.",
    "grouped_count": "The result gives one number per group without saying which group it is.",
    "id_without_label": "Some columns show ids instead of names.",
    "module_values": "A clinic or module named in the question may not be applied as a filter.",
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
        # a table that holds no rows cannot add a record to the answer: never a reason to regenerate
        has_rows = lambda f: not (f in self.catalog.tables and self.catalog.tables[f].is_empty)
        lines, add = [], []
        for h in {h.table: h for h in used}.values():                   # same list, sibling tables
            read = [t for t in self._users(h.table) if t.lower() in sql_l]
            sib = [t for t in self._users(h.table, question)
                   if t.lower() not in sql_l and self._siblings(t, read) and has_rows(t)]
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
            users = [t for t in self._users(h.table, question) if t.lower() not in sql_l and has_rows(t)]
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

    # ------------------------------------------------------------ before execution
    def before_execution(self, sql: str, intent: str = "") -> Issue | None:
        """Checks of the SQL's meaning that need no data: run after validation, before execution.
        Every problem found is reported in one message, so one regeneration can fix them all."""
        found = [i for i in (self.unknown_joins(sql), self.text_equality(sql), self.hidden_filters(sql, intent),
                             self.intent_mismatch(sql, intent), self.grouped_count(sql),
                             self.id_without_label(sql)) if i]
        if not found:
            return None
        first = found[0]
        if len(found) > 1:
            first.message = "\n\n".join(i.message for i in found)
            first.also = [i.kind for i in found[1:]]
        return first

    def grouped_count(self, sql: str) -> Issue | None:
        """GROUP BY while every output column is an aggregate: one unlabeled number per group. Usually a
        "how many" total written as a per-group count, or a breakdown that hides what it is broken by."""
        try:
            tree = sqlglot.parse_one(sql, read="postgres")
        except Exception:
            return None
        group = tree.args.get("group") if isinstance(tree, exp.Select) else None
        if not group or not tree.expressions or not all(p.find(*self._AGG) for p in tree.expressions):
            return None
        keys = ", ".join(e.sql(dialect="postgres") for e in group.expressions)
        return Issue("grouped_count", (
            f"OUTPUT CHECK: the query groups by {keys} but returns only aggregate values, so it gives one "
            "unlabeled number per group. If the question asks for one total (\"how many ...\"), count the "
            "groups in an outer query: SELECT COUNT(*) FROM (... GROUP BY ... HAVING ...) g. If it asks for a "
            "breakdown or the top group, also return what each row is (the group's label)."))

    def id_without_label(self, sql: str) -> Issue | None:
        """An output column that is the id of a reference record (clinic, role, type, status) whose
        display label is not in the output: the user sees 1 and 2 instead of the names."""
        try:
            tree = sqlglot.parse_one(sql, read="postgres")
        except Exception:
            return None
        if not isinstance(tree, exp.Select):
            return None
        aliases = self._aliases(tree, self.catalog)
        shown = {aliases.get(c.table, "") for p in tree.expressions for c in p.find_all(exp.Column)}
        bad = []
        for p in tree.expressions:
            col = self._bare_column(p.this if isinstance(p, exp.Alias) else p)
            if col is None or col.table not in aliases:
                continue
            t = self.catalog.tables[aliases[col.table]]
            for fk in t.foreign_keys:
                r = self.catalog.tables.get(fk.ref_fqn)
                if (fk.columns != [col.name] or r is None or r.fqn == t.fqn or not r.label_column
                        or r.role not in (TableRole.LOOKUP, TableRole.HUB) or r.fqn in shown):
                    continue
                lc = r.column(r.label_column)
                if lc is not None and lc.sensitivity == Sensitivity.NONE:
                    # a short *_name column reads better than a long description label
                    short = next((c.name for c in r.columns if c.name.endswith("_name") and c.is_textual
                                  and c.sensitivity == Sensitivity.NONE), r.label_column)
                    bad.append(f"{col.sql(dialect='postgres')} (show {r.fqn}.{short})")
        if not bad:
            return None
        return Issue("id_without_label", (
            "OUTPUT CHECK: these output columns are ids of named records, so the user would see numbers: "
            + "; ".join(bad) + ". Join the referenced table and return its label next to (or instead of) the id."))

    @staticmethod
    def _aliases(tree, catalog) -> dict[str, str]:
        out = {}
        for t in tree.find_all(exp.Table):
            fqn = f"{t.db}.{t.name}" if t.db else t.name
            if fqn in catalog.tables:
                out[t.alias_or_name] = fqn
        return out

    @staticmethod
    def _bare_column(node):
        """The column inside TRIM/LOWER/UPPER/CAST wrappers, else None."""
        while isinstance(node, (exp.Trim, exp.Lower, exp.Upper, exp.Cast, exp.Paren)):
            node = node.this
        return node if isinstance(node, exp.Column) else None

    def _typed_text(self) -> set:
        concepts = getattr(self.retriever, "concepts", None)
        return concepts.typed_text_columns() if concepts is not None else set()

    def text_equality(self, sql: str) -> Issue | None:
        """Typed text (a name, a place) compared with = or IN: exact matches miss other spellings and
        longer stored names that contain the typed one."""
        typed = self._typed_text()
        if not typed:
            return None
        try:
            tree = sqlglot.parse_one(sql, read="postgres")
        except Exception:
            return None
        aliases = self._aliases(tree, self.catalog)
        bad = []
        for node in list(tree.find_all(exp.EQ)) + list(tree.find_all(exp.In)):
            if isinstance(node, exp.EQ):
                sides = [(node.this, node.expression), (node.expression, node.this)]
                pairs = [(self._bare_column(c), [v]) for c, v in sides]
            else:
                pairs = [(self._bare_column(node.this), node.expressions)]
            for col, values in pairs:
                if col is None or not values or not all(isinstance(v, exp.Literal) and v.is_string for v in values):
                    continue
                if col.table:
                    fqn = aliases.get(col.table)
                else:                                  # unqualified: only when one table has it
                    owners = {f for f in aliases.values() if (f, col.name) in typed}
                    fqn = owners.pop() if len(owners) == 1 else None
                if (fqn, col.name) in typed:
                    bad.append((f"{fqn}.{col.name}", node.sql(dialect="postgres")))
        if not bad:
            return None
        return Issue("text_equality",
                     "SQL CHECK: text people type (names, places) is compared exactly:\n"
                     + "\n".join(f"- {cond}   ({c})" for c, cond in bad[:4])
                     + "\nCompare it with TRIM(column) ILIKE '%value%' (one ILIKE per value, joined with OR), "
                       "so other spellings and longer stored names that contain the value also match.")

    def hidden_filters(self, sql: str, intent: str = "") -> Issue | None:
        """A list filtered on two or more values of the same field whose output does not show that
        field: the user cannot tell which value each row matched (patients in two cities)."""
        if intent == "count":
            return None
        try:
            tree = sqlglot.parse_one(sql, read="postgres")
        except Exception:
            return None
        if not isinstance(tree, exp.Select) or any(p.find(*self._AGG) for p in tree.expressions):
            return None                                    # set operations, counts: leave alone
        if any(isinstance(p, exp.Star) or p.find(exp.Star) for p in tree.expressions):
            return None
        aliases = self._aliases(tree, self.catalog)
        values: dict[tuple[str, str], set[str]] = {}
        for node in tree.find_all(exp.EQ, exp.Like, exp.ILike, exp.In):
            col = self._bare_column(node.this)
            if col is None:
                continue
            lits = node.expressions if isinstance(node, exp.In) else [node.expression]
            if not lits or not all(isinstance(v, exp.Literal) for v in lits):
                continue
            key = (aliases.get(col.table, col.table), col.name)
            values.setdefault(key, set()).update(v.this.strip("%").lower() for v in lits)
        shown = {c.name for p in tree.expressions for c in p.find_all(exp.Column)} | \
                {p.alias_or_name for p in tree.expressions}
        hidden = [(k, sorted(v)) for k, v in values.items() if len(v) >= 2 and k[1] not in shown]
        if not hidden:
            return None
        return Issue("hidden_filter",
                     "SQL CHECK: the list is filtered on several values of a field it does not show:\n"
                     + "\n".join(f"- {t}.{c}: {', '.join(v[:6])}" for (t, c), v in hidden[:4])
                     + "\nAdd that field to the output (join its table if needed, one row per record), so "
                       "each row shows which value it matched.")

    def _relations(self) -> tuple[set, dict]:
        """Known links: (table, col, table, col) pairs from FKs, and column -> referenced (table, col)."""
        if getattr(self, "_rel_cache", None) is None:
            pairs, refs = set(), {}
            for t, fk in self.catalog.all_foreign_keys():
                if len(fk.columns) != 1:
                    continue
                a, b = (t.fqn, fk.columns[0]), (fk.ref_fqn, (fk.ref_columns or ["id"])[0])
                pairs |= {a + b, b + a}           # id-array columns too (joined with = ANY / unnest)
                if not fk.is_array:
                    refs[a] = b
            self._rel_cache = (pairs, refs)
        return self._rel_cache

    def unknown_joins(self, sql: str) -> Issue | None:
        """JOIN conditions col = col between two catalog tables that no relationship supports.
        Supported: an FK either way, both columns referencing the same table (x.patient_id =
        y.patient_id), or the same column of the same table. Derived tables and CTEs are skipped."""
        try:
            tree = sqlglot.parse_one(sql, read="postgres")
        except Exception:
            return None
        aliases = {}
        for t in tree.find_all(exp.Table):
            fqn = f"{t.db}.{t.name}" if t.db else t.name
            if fqn in self.catalog.tables:
                aliases[t.alias_or_name] = fqn
        pairs, refs = self._relations()
        bad = []
        for j in tree.find_all(exp.Join):
            on = j.args.get("on")
            for eq in (on.find_all(exp.EQ) if on is not None else []):
                l, r = eq.this, eq.expression
                if not (isinstance(l, exp.Column) and isinstance(r, exp.Column)):
                    continue
                ta, tb = aliases.get(l.table), aliases.get(r.table)
                if not ta or not tb:
                    continue
                ca = self.catalog.tables[ta].column(l.name)
                cb = self.catalog.tables[tb].column(r.name)
                if ca is None or cb is None:
                    continue
                a, b = (ta, ca.name), (tb, cb.name)
                if a + b in pairs or a == b or (refs.get(a) and refs.get(a) == refs.get(b)) \
                        or refs.get(a) == b or refs.get(b) == a:
                    continue
                bad.append(f"{eq.sql(dialect='postgres')} ({ta}.{ca.name} = {tb}.{cb.name})")
        if not bad:
            return None
        return Issue("unknown_join",
                     "SQL CHECK: these join conditions match no relationship in the schema:\n"
                     + "\n".join(f"- {b}" for b in bad[:4])
                     + "\nJoin only on JOIN PATHS, OTHER RELATIONSHIPS or columns marked '-> table.column'. "
                       "If the join is right after all, return the same SQL and say why in assumptions.")

    _AGG = (exp.Count, exp.Sum, exp.Avg, exp.Min, exp.Max)

    def intent_mismatch(self, sql: str, intent: str) -> Issue | None:
        """A count question answered without counting, or a list question answered with one number."""
        if intent not in ("count", "list"):
            return None
        try:
            tree = sqlglot.parse_one(sql, read="postgres")
        except Exception:
            return None
        outer = tree if isinstance(tree, exp.Select) else tree.find(exp.Select)
        if outer is None or not isinstance(tree, exp.Select):
            return None                                   # set operations etc.: leave to the model
        projections = outer.expressions
        has_agg = any(p.find(*self._AGG) for p in projections)
        grouped = outer.args.get("group") is not None
        if intent == "count" and not has_agg and not any(n.find(exp.Count) for n in tree.find_all(exp.Select)):
            return Issue("intent_mismatch",
                         "SQL CHECK: the question asks how many, but the query returns rows without counting. "
                         "Return the count (COUNT(DISTINCT <key>)), or return the same SQL if a list is right.")
        if intent == "list" and has_agg and not grouped and all(p.find(*self._AGG) for p in projections):
            return Issue("intent_mismatch",
                         "SQL CHECK: the question asks for a list, but the query returns only a single aggregate. "
                         "Return the matching rows, or return the same SQL if one number is right.")
        return None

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

    def empty_result(self, sql: str, hits: list[ValueHit], user, question: str = "",
                     zero: bool = False) -> Issue | None:
        """0 rows. A regeneration only helps when there is a lead: a filter value that is not stored
        (a misspelling, a word the data does not use) or a table that keeps the term but was not
        searched. When every filter value is stored and no source was skipped, the data simply has no
        such records: None (no regeneration; the answer explains it)."""
        probes = self._probe_literals(sql, user)
        other = self.other_sources(sql, hits, question)
        leads, lead_tables = self.text_leads(sql, user)
        empty_leads, empty_tables = self.empty_table_leads(sql)
        sparse = self.sparse_filters(sql)
        leads = empty_leads + sparse + leads
        lead_tables = empty_tables + lead_tables
        can_probe = bool(self.cfg.probe_values and self.validator and self.executor)
        if can_probe and not probes and other is None and not leads:
            return None
        if zero and not (probes or other or leads):
            return None
        parts = [("RESULT CHECK: the query's count is 0." if zero else "RESULT CHECK: the query returned 0 rows.")] + leads
        for col_ref, literal, similar in probes:
            if similar:
                parts.append(f"- {col_ref} has no value like {literal!r}; stored values include: "
                             + ", ".join(repr(s) for s in similar))
            else:
                parts.append(f"- {col_ref} has no value like {literal!r}.")
        if other:
            parts.append(other.message.replace("RESULT CHECK: ", ""))
        related, rel_tables = self.related_values(sql, hits, question)
        if related:
            parts.append("Stored names related to the question's terms that the query did not use (same word "
                         "root, or close in meaning). If one of them is what the user means, filter on it with "
                         "its exact spelling and search every table that records it; ignore those that mean "
                         "something else:\n" + "\n".join(related))
        parts.append("Fix the filters if they do not match stored data. If an empty result is genuinely "
                     "correct, return the same SQL.")
        add = lead_tables + (other.add_tables if other else []) + rel_tables
        return Issue("empty_result", "\n".join(parts), list(dict.fromkeys(add))[: self.cfg.max_added_tables * 2])

    MAX_RELATED = 8
    MAX_EMPTY_PROBES = 12

    def text_leads(self, sql: str, user) -> tuple[list[str], list[str]]:
        """When an empty answer read tables that hold no rows, look for the query's search words in the
        free-text columns (remarks, notes, reasons...) of tables that do hold data. A hit is a real lead
        (the user's term is written in notes, not coded in a list): ([message], [tables])."""
        import fnmatch
        if not (self.validator and self.executor):
            return [], []
        try:
            tree = sqlglot.parse_one(sql, read="postgres")
        except Exception:
            return [], []
        read = {f"{t.db}.{t.name}" for t in tree.find_all(exp.Table) if t.db}
        empty = sorted(f for f in read if f in self.catalog.tables and self.catalog.tables[f].is_empty)
        if not empty:
            return [], []
        terms: list[str] = []
        for lit in tree.find_all(exp.Literal):
            if lit.is_string:
                for w in re.findall(r"[A-Za-z]{4,}", lit.this):
                    if w.lower() not in terms:
                        terms.append(w.lower())
                    break                              # the leading word names the thing
        terms = terms[:3]
        if not terms:
            return [], []
        found = self._probe_text(terms, set(empty), read, user)
        if not found:
            return [], []
        msg = (f"- The query reads tables that hold no rows ({', '.join(empty)}). The search word appears in "
               "the free text of tables that hold data: " + "; ".join(f"{t}: {', '.join(v)}" for t, v in found.items())
               + ". If that text records what the question asks about, answer from those tables, matching the "
               "word with TRIM(col) ILIKE '%word%'; if it is about something else, keep the query (none found).")
        return [msg], list(found)

    def _probe_text(self, terms: list[str], subject_tables: set[str], skip: set[str], user) -> dict[str, list[str]]:
        """Count rows whose free-text columns (remarks, notes...) contain each term, in tables that hold
        data and share a subject word with `subject_tables`: {table: ["'term' in cols (n rows)"]}."""
        import fnmatch
        pats = [p.lower() for p in self.cfg.text_lead_columns]
        # a lead must be about the same subject as the tables it replaces (panchakarma history ->
        # panchakarma referral), never just any note that happens to contain the word
        generic = {w.lower() for w in self.cfg.text_lead_generic_words} | {s.lower() for s in
                   {f.split(".")[0] for f in self.catalog.tables}}
        subj = lambda fqn: set(fqn.split(".", 1)[1].lower().split("_")) - generic
        empty_subjects = set().union(*(subj(f) for f in subject_tables)) if subject_tables else set()
        read = skip
        found: dict[str, list[str]] = {}
        budget = self.cfg.text_lead_max_tables
        for t in self.catalog:
            if budget <= 0:
                break
            if (t.fqn in read or t.kind != "table" or t.role in (TableRole.LOOKUP, TableRole.SYSTEM)
                    or t.is_empty or not t.row_estimate or not (subj(t.fqn) & empty_subjects)):
                continue
            cols = [c.name for c in t.columns if c.is_textual and c.sensitivity == Sensitivity.NONE
                    and any(fnmatch.fnmatch(c.name.lower(), p) for p in pats)]
            if not cols:
                continue
            budget -= 1
            for term in terms:
                cond = " OR ".join(f"TRIM(x.\"{c}\") ILIKE '%{term}%'" for c in cols)
                n = self._count(f'SELECT COUNT(*) FROM {t.fqn} x WHERE x.is_active = true AND ({cond})'
                                if t.column("is_active") else f'SELECT COUNT(*) FROM {t.fqn} x WHERE {cond}', user)
                if n:
                    found.setdefault(t.fqn, []).append(f"{term!r} in {', '.join(cols)} ({n} rows)")
        return found

    @staticmethod
    def _read(sql: str) -> set[str]:
        try:
            tree = sqlglot.parse_one(sql, read="postgres")
        except Exception:
            return set()
        return {f"{t.db}.{t.name}" for t in tree.find_all(exp.Table) if t.db}

    def empty_table_leads(self, sql: str) -> tuple[list[str], list[str]]:
        """The query reads a record table that holds no rows. Tables that hold data and keep the same
        kind of record (they use the same lists the empty table uses, or belong to the same concept
        family, e.g. the same exam kept per module) are the likely real source: ([message], [tables])."""
        read = self._read(sql)
        tables = self.catalog.tables
        has_data = lambda t: not t.is_empty and bool(t.row_estimate) and t.kind == "table"
        empty = [f for f in sorted(read) if f in tables and tables[f].is_empty
                 and tables[f].role not in (TableRole.LOOKUP, TableRole.SYSTEM)]
        if not empty:
            return [], []
        business = lambda fk: fk.role.value in ("entity", "lookup")
        concepts = getattr(self.retriever, "concepts", None)
        family = concepts.family_of if concepts is not None and getattr(concepts, "family_of", None) else {}
        lines, add = [], []
        for e in empty:
            # the lists this record is described by: its own lists, and the lists of the read tables it
            # points to (questionnaire_response -> questionnaire_master -> questionnaire_code_master)
            lists, frontier = set(), {e}
            for _ in range(2):
                nxt = set()
                for f in frontier:
                    for fk in tables[f].foreign_keys:
                        ref = tables.get(fk.ref_fqn)
                        if not ref or not business(fk) or ref.role == TableRole.HUB:
                            continue
                        if ref.role == TableRole.LOOKUP:
                            lists.add(ref.fqn)
                        elif ref.fqn in read:
                            nxt.add(ref.fqn)
                frontier = nxt
            if not lists and not family.get(e):
                continue
            anchors = self._anchors(e)                 # the records it is about (patient, visit...)
            need = max(1, (len(lists) + 1) // 2)      # same kind of record: at least half of its lists
            scored: dict[str, int] = {}
            for t in self.catalog:
                if t.fqn in read or t.role in (TableRole.LOOKUP, TableRole.SYSTEM) or not has_data(t):
                    continue
                shared = {fk.ref_fqn for fk in t.foreign_keys if business(fk)} & lists
                sib = bool(family.get(e)) and family.get(t.fqn) is family.get(e)
                if anchors and not (self._anchors(t.fqn) & anchors):
                    continue                           # set-up/mapping data, not records of the same things
                if len(shared) >= need or sib:
                    scored[t.fqn] = len(shared) + (2 if sib else 0)
            best = sorted(scored, key=lambda f: (-scored[f], f))[: self.cfg.max_added_tables]
            if best:
                lines.append(f"- {e} holds no rows. Tables with data that keep the same kind of record "
                             f"(same lists or same record in another module): "
                             + ", ".join(f"{f} (~{tables[f].row_estimate} rows)" for f in best)
                             + ". Read the one that records what the question asks about.")
                add += best
        return lines, list(dict.fromkeys(add))

    def _anchors(self, fqn: str, hops: int = 2) -> set[str]:
        """Record tables (not lists or hubs) reachable through business links within `hops`."""
        tables, seen, frontier = self.catalog.tables, set(), {fqn}
        for _ in range(hops):
            nxt = set()
            for f in frontier:
                for fk in tables[f].foreign_keys:
                    ref = tables.get(fk.ref_fqn)
                    if (ref and fk.role.value == "entity" and ref.role not in (TableRole.LOOKUP, TableRole.HUB,
                                                                               TableRole.SYSTEM)):
                        nxt.add(ref.fqn)
            frontier = nxt - seen
            seen |= nxt
        return seen

    SPARSE_NULL_FRAC = 0.95

    def sparse_filters(self, sql: str) -> list[str]:
        """Conditions on a column that is empty for nearly every row: such a filter removes almost every
        record, and is usually a second, redundant way of saying another condition."""
        try:
            tree = sqlglot.parse_one(sql, read="postgres")
        except Exception:
            return []
        aliases = self._aliases(tree, self.catalog)
        out = []
        for node in tree.find_all(exp.EQ, exp.In, exp.ILike, exp.Like, exp.NEQ, exp.GT, exp.LT, exp.GTE, exp.LTE):
            col = self._bare_column(node.this)
            if col is None or not col.table or aliases.get(col.table) is None:
                continue
            other = node.expressions if isinstance(node, exp.In) else [node.expression]
            if not other or not all(isinstance(o, exp.Literal) for o in other):
                continue                               # joins and sub-queries are not value filters
            t = self.catalog.tables[aliases[col.table]]
            c = t.column(col.name)
            if c is None or c.null_frac is None or c.null_frac < self.SPARSE_NULL_FRAC or t.is_empty:
                continue
            out.append(f"- {node.sql(dialect='postgres')}: {t.fqn}.{c.name} is empty for "
                       f"{c.null_frac:.0%} of rows, so this condition removes almost every record. Keep it "
                       "only if the question asks about exactly this field and nothing else in the query "
                       "already says the same thing; otherwise drop it.")
        return list(dict.fromkeys(out))[:3]

    def module_values(self, sql: str, question: str, user) -> Issue | None:
        """The question names a stored value that is also a module name ('RAC visits', 'DWC patients').
        The module word says where to look, but when a table the query reads refers to the list holding
        that value and also holds rows of other values, the word is a filter the query must apply."""
        vi = self.retriever.values
        schemas = self._schemas()
        q_toks = {w for w in re.findall(r"[a-z0-9]+", question.lower()) if w in schemas}
        if not q_toks or not (self.validator and self.executor):
            return None
        sql_l = sql.lower()
        read = self._read(sql)
        tables = self.catalog.tables
        lines, add = [], []
        for tok in sorted(q_toks):
            for idx in vi.by_token.get(tok, []):
                lst, col, value, toks = vi.entries[idx]
                if toks != (tok,) or lst in read or lst not in tables:
                    continue
                L = tables[lst]
                if L.role not in (TableRole.LOOKUP, TableRole.HUB) or len(L.primary_key) != 1:
                    continue
                for f in sorted(read):
                    T = tables.get(f)
                    if T is None or T.role in (TableRole.LOOKUP, TableRole.SYSTEM) or T.is_empty:
                        continue                   # only record tables: a list kept per clinic is not a filter
                    for fk in T.foreign_keys:
                        if fk.ref_fqn != lst or len(fk.columns) != 1 or fk.columns[0].lower() in sql_l:
                            continue
                        act = " AND x.is_active = true" if T.column("is_active") else ""
                        n = self._count(f"SELECT COUNT(*) FROM {f} x JOIN {lst} y ON y.{L.primary_key[0]} = "
                                        f"x.{fk.columns[0]} WHERE TRIM(y.\"{col}\") <> '{value}'{act}", user)
                        if n:
                            lines.append(f"- {value!r} is stored in {lst}.{col}; {f}.{fk.columns[0]} refers to "
                                         f"it, and {f} also holds {n} rows of other values. The query does not "
                                         f"filter on it.")
                            add.append(lst)
                        break
        if not lines:
            return None
        return Issue("module_values",
                     "RESULT CHECK: the question names a value that is also a module name:\n"
                     + "\n".join(dict.fromkeys(lines)) +
                     "\nIf the question means only records of that value, filter on it by joining the list "
                     "(compare its name column with the value). If the word only says which module's tables "
                     "to read, return the same SQL and say why in assumptions.", list(dict.fromkeys(add)))

    def unanswerable_text_leads(self, question: str, hits: list[ValueHit], context_tables: list[str],
                                user) -> Issue | None:
        """Before accepting 'unanswerable': the question's specific words (those that match stored
        values, even partly) may be written in the free-text notes of tables that hold data and are
        about the same subject as the tables found for the question (referral remarks...)."""
        vi = self.retriever.values
        terms: list[str] = []
        for h in hits:
            for w in h.matched:
                if len(w) >= 5 and not vi.is_schema_word(w) and w not in terms:
                    terms.append(w)
        terms = terms[:3]
        if not terms or not context_tables or not (self.validator and self.executor):
            return None
        found = self._probe_text(terms, set(context_tables), set(), user)
        if not found:
            return None
        return Issue("unanswerable_text_leads",
                     "RESULT CHECK: you answered unanswerable, but the question's words are written in the "
                     "free text of tables that hold data: "
                     + "; ".join(f"{t}: {', '.join(v)}" for t, v in found.items())
                     + ". If that text records what the question asks about, answer from those tables, "
                       "matching the word with TRIM(col) ILIKE '%word%'. Answer unanswerable only if it is "
                       "about something else.", list(found))

    def _count(self, sql: str, user) -> int | None:
        """Row count of a read-only probe (through the validator and executor); None if it fails."""
        try:
            vq = self.validator.validate(sql, user, max_rows=1)
            res = self.executor.run(vq.sql, 1)
            return int(res.rows[0][0]) if res.rows and res.rows[0] and res.rows[0][0] is not None else None
        except Exception as e:                         # a failed probe never blocks the answer
            log.info("empty-result probe skipped: %s", e)
            return None

    def explain_empty(self, sql: str, user) -> list[str]:
        """Why a query returned 0 rows, in plain words, from a few read-only counts:
        the first step (CTE) that has no rows and the stored tables behind it that are empty, or the
        first condition of the final query after which nothing is left. Nothing is per-question."""
        if not (self.validator and self.executor):
            return []
        try:
            tree = sqlglot.parse_one(sql, read="postgres")
        except Exception:
            return []
        if not isinstance(tree, exp.Select):
            return []                                  # set operations: no breakdown
        budget = [self.MAX_EMPTY_PROBES]
        W = "with_" if "with_" in exp.Select.arg_types else "with"     # renamed in newer sqlglot
        with_ = tree.args.get(W)
        ctes = list(with_.expressions) if with_ else []
        prefix = ("WITH " + ", ".join(c.sql(dialect="postgres") for c in ctes) + " ") if ctes else ""

        def count(body: str) -> int | None:
            if budget[0] <= 0:
                return None
            budget[0] -= 1
            return self._count(f"{prefix}SELECT COUNT(*) AS n FROM ({body}) AS probe", user)

        def table_names(node) -> list[str]:
            out = []
            for tb in node.find_all(exp.Table):
                fqn = f"{tb.db}.{tb.name}" if tb.db else tb.name
                if fqn in self.catalog.tables and fqn not in out:
                    out.append(fqn)
            return out

        def empty_tables(node) -> list[str]:
            return [f for f in table_names(node) if count(f"SELECT 1 FROM {f} LIMIT 1") == 0]

        def funnel(select: exp.Select) -> str | None:
            where = select.args.get("where")
            if where is None:
                return None
            conds = list(where.this.flatten()) if isinstance(where.this, exp.And) else [where.this]
            base = select.copy()
            for k in (W, "order", "limit", "offset"):
                base.set(k, None)
            before = None
            for i in range(len(conds) + 1):
                q = base.copy()
                q.set("where", exp.Where(this=exp.and_(*conds[:i])) if i else None)
                n = count(q.sql(dialect="postgres"))
                if n is None:
                    return None
                if n == 0:
                    if i == 0:
                        return None
                    cond = conds[i - 1].sql(dialect="postgres")
                    cond = cond if len(cond) <= 120 else cond[:117] + "..."
                    return (f"{before} row{'s' if before != 1 else ''} matched the other parts of the query "
                            f"before the condition {cond}; none match with it.")
                before = n
            return None

        lines: list[str] = []
        for cte in ctes:                               # the first step with no rows is the cause
            n = count(f"SELECT 1 FROM {cte.alias_or_name}")
            if n is None:
                return lines
            if n == 0:
                empty = empty_tables(cte.this)
                if empty:
                    lines.append(f"No records are stored in {', '.join(empty)} (read by the query's step "
                                 f"'{cte.alias_or_name}').")
                elif isinstance(cte.this, exp.Select):
                    f = funnel(cte.this)
                    lines.append(f or f"The query's step '{cte.alias_or_name}' finds no rows.")
                else:
                    lines.append(f"The query's step '{cte.alias_or_name}' finds no rows.")
                return lines
        base = tree.copy()
        for k in (W, "where", "order", "limit", "offset", "having"):
            base.set(k, None)
        n = count(base.sql(dialect="postgres"))
        if n == 0:
            outer_tables = [f for f in table_names(base) if f not in {c.alias_or_name for c in ctes}]
            empty = [f for f in outer_tables if count(f"SELECT 1 FROM {f} LIMIT 1") == 0]
            lines.append(f"No records are stored in {', '.join(empty)}." if empty else
                         "Each part of the query has data, but no records link them together.")
            return lines
        f = funnel(tree)
        if f:
            lines.append(f)
        elif tree.args.get("having") is not None and n:
            lines.append("Records were found, but none meet the condition on the totals (HAVING).")
        return lines

    def related_values(self, sql: str, hits: list[ValueHit], question: str) -> tuple[list[str], list[str]]:
        """Lookup labels the query did not use but the question may mean: labels close in meaning
        (vector similarity hits) and labels sharing a word root with the question's or the query's
        words ("cardiac" -> "Cardiology"). Only lists that some table records are offered, with
        those tables. Returns (lines for the model, tables to add to the schema)."""
        vi = self.retriever.values
        exact, patterns = self._literals(sql)
        sql_l = sql.lower()
        words = ({w.lower() for w in _WORD.findall(question)}
                 | {w for p in patterns for w in re.findall(r"[a-z]+", p)})
        lookups = {t.fqn for t in self.catalog if t.role == TableRole.LOOKUP}
        cands = ([h for h in hits if h.source == "semantic"]
                 + vi.by_root(words, lookups, limit=self.MAX_RELATED * 3))
        lines, tables, seen = [], [], set()
        for h in cands:
            v = h.value.lower()
            if (h.table, v) in seen or v in exact or v in sql_l or any(p in v for p in patterns):
                continue
            users = self._users(h.table, question)
            if not users:
                continue                       # nobody records this list
            seen.add((h.table, v))
            how = "close in meaning" if h.source == "semantic" else "same word root"
            lines.append(f"- {h.value!r} in {h.table}.{h.column} ({how}); recorded in: {', '.join(users[:4])}")
            tables += [h.table] + users[:4]
            if len(lines) >= self.MAX_RELATED:
                break
        return lines, list(dict.fromkeys(tables))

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

