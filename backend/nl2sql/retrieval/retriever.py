"""Schema retrieval: question -> minimal, connected, sufficient schema context.

Stages
  1. recall      hybrid ranking (table BM25 + column BM25 + value hits + example tables
                 [+ embeddings]) fused with reciprocal-rank fusion; the searches run at the same
                 time (retrieval.parallel_search); optional rerank by meaning -> ~30 candidates
  2. select      (optional, in the pipeline) an LLM picks the tables actually needed
  3. connect     Steiner tree over the weighted join graph adds bridge tables
  4. decorate    lookup tables for coded columns the question mentions
  5. prune       per-table column selection under a budget; secrets never shown
"""
from __future__ import annotations

import logging
import re
from collections import defaultdict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field

from ..catalog.models import Catalog, EdgeRole, Sensitivity, Table, TableRole
from ..config import RetrievalCfg
from .graph import JoinEdge, JoinGraph
from .index import CatalogIndex, Embedder, Example, ExampleStore, ValueHit, ValueIndex, _near
from .text import Glossary, tokenize

RRF_K = 60
log = logging.getLogger("nl2sql.retrieval")


def _done(value) -> Future:
    f: Future = Future()
    f.set_result(value)
    return f


@dataclass
class Candidate:
    fqn: str
    score: float
    evidence: list[str] = field(default_factory=list)


@dataclass
class SchemaContext:
    tables: list[str]
    columns: dict[str, list[str]]
    joins: list[JoinEdge]
    value_hits: list[ValueHit]
    examples: list[Example]
    unreachable: list[str]
    omitted_columns: dict[str, list[str]]       # columns not shown in detail (names only)
    catalog: Catalog
    question_tokens: frozenset[str] = frozenset()     # orders lookup values by relevance
    concepts: str = ""                                 # CONCEPTS block (catalog/concepts.py)

    # How much of each referenced lookup list to show (compact one-liners, not full tables)
    MAX_LOOKUP_LISTS = 30
    MAX_LOOKUP_VALUES = 8
    MAX_VALUE_CHARS = 60

    def _lookup_refs(self) -> dict[str, tuple[str, str]]:
        """Lookup/hub tables referenced by a context table but not shown in full:
        fqn -> (id column, label column)."""
        cat, shown, refs = self.catalog, set(self.tables), {}
        for fqn in self.tables:
            for fk in cat.tables[fqn].foreign_keys:
                tgt = cat.tables.get(fk.ref_fqn)
                if (tgt is None or fk.ref_fqn in shown or len(fk.columns) != 1 or fk.role == EdgeRole.AUDIT
                        or tgt.role not in (TableRole.LOOKUP, TableRole.HUB) or not tgt.label_column):
                    continue
                if fk.columns[0] in self.columns.get(fqn, []):
                    refs.setdefault(fk.ref_fqn, (fk.ref_columns[0], tgt.label_column))
        return dict(list(refs.items())[:self.MAX_LOOKUP_LISTS])

    def _ranked_values(self, values: list[str]) -> list[str]:
        q = self.question_tokens
        def overlap(v: str) -> int:           # question words in the value, word forms and typos included
            return sum(1 for t in set(tokenize(v)) if t in q or any(_near(t, x) for x in q))
        ranked = sorted(values, key=lambda v: -overlap(v)) if q else list(values)
        out = []
        for v in ranked[:self.MAX_LOOKUP_VALUES]:
            out.append(v if len(v) <= self.MAX_VALUE_CHARS else v[:self.MAX_VALUE_CHARS - 1] + "…")
        return out

    def render(self) -> str:
        cat = self.catalog
        lines: list[str] = []
        lookups = self._lookup_refs()
        fk_map: dict[tuple[str, str], str] = {}
        for t in self.tables:
            for fk in cat.tables[t].foreign_keys:
                if len(fk.columns) != 1:
                    continue
                arrow = "contains ids of" if fk.is_array else "->"
                if fk.ref_fqn in self.tables:
                    fk_map[(t, fk.columns[0])] = f"{arrow} {fk.ref_fqn}.{fk.ref_columns[0]}"
                elif fk.ref_fqn in lookups:
                    label = lookups[fk.ref_fqn][1]
                    fk_map[(t, fk.columns[0])] = (f"{arrow} {fk.ref_fqn}.{fk.ref_columns[0]} "
                                                  f"(lookup; show {fk.ref_fqn.split('.')[1]}.{label})")
                elif fk.role != EdgeRole.AUDIT and fk.ref_fqn in cat.tables:
                    fk_map[(t, fk.columns[0])] = f"{arrow} {fk.ref_fqn}.{fk.ref_columns[0]}"
        for fqn in self.tables:
            t = cat.tables[fqn]
            head = f"TABLE {fqn}  -- [{t.role.value}] {(t.description or '').replace('[auto] ', '')}"
            if t.is_empty:
                head += " (no rows: holds no data now)"
            elif t.row_estimate:                     # 0 without a count = statistics never collected
                head += f" (~{t.row_estimate} rows)"
            lines.append(head)
            for cname in self.columns[fqn]:
                c = t.column(cname)
                bits = [f"  {c.name} {c.type}"]
                if c.pk:
                    bits.append("PK")
                if (fqn, c.name) in fk_map:
                    bits.append(fk_map[(fqn, c.name)])
                notes = []
                if c.sensitivity == Sensitivity.PII:
                    notes.append("PII")
                if c.comment:
                    notes.append(c.comment)
                if c.sample_values and t.role != TableRole.LOOKUP:
                    notes.append("e.g. " + ", ".join(repr(v) for v in c.sample_values[:6]))
                if t.label_column == c.name and t.role in (TableRole.LOOKUP, TableRole.HUB):
                    notes.append("display label")
                if notes:
                    bits.append("-- " + "; ".join(notes))
                lines.append(" ".join(bits))
            if self.omitted_columns.get(fqn):
                # hidden columns keep their links, so a join through them stays visible
                lines.append("  other columns (usable; types not shown): " + ", ".join(
                    f"{c} ({fk_map[(fqn, c)]})" if (fqn, c) in fk_map else c
                    for c in self.omitted_columns[fqn]))
            lines.append("")
        if self.joins:
            lines.append("JOIN PATHS (use these exact conditions):")
            for e in self.joins:
                tag = " [array membership]" if e.is_array else ""
                tag += " [inferred from naming]" if e.inferred else ""
                lines.append(f"  {e.condition()}{tag}")
            lines.append("")
        if lookups:
            lines.append("LOOKUP LISTS (id -> label; join to show the label instead of the id, and filter on "
                         "the label; values shown are examples, most relevant first):")
            for lfqn, (idc, label) in lookups.items():
                lt = cat.tables[lfqn]
                lc = lt.column(label)
                vals = self._ranked_values(lc.sample_values if lc and lt.role == TableRole.LOOKUP else [])
                tail = (": " + ", ".join(repr(v) for v in vals)) if vals else ""
                lines.append(f"  {lfqn}({idc} -> {label}){tail}")
            lines.append("")
        alt = self._alternative_joins()
        if alt:
            lines.append("OTHER RELATIONSHIPS AMONG THESE TABLES (pick by meaning):")
            lines += [f"  {a}" for a in alt]
            lines.append("")
        if self.concepts:
            lines.append(self.concepts)
            lines.append("")
        if self.value_hits:
            lex = [h for h in self.value_hits if h.source != "semantic"]
            sem = [h for h in self.value_hits if h.source == "semantic"]
            if lex:
                lines.append("STORED VALUES MATCHING THE QUESTION (use exact spelling):")
                lines += [f"  {h.table}.{h.column} = {h.value!r}" for h in lex]
            if sem:
                lines.append("STORED VALUES CLOSE IN MEANING (found by similarity, not by shared words; use one "
                             "only if it is what the user means, with this exact spelling):")
                lines += [f"  {h.table}.{h.column} = {h.value!r}" for h in sem]
            lines.append("")
        return "\n".join(lines).strip()

    MAX_OTHER_RELATIONSHIPS = 40

    def _alternative_joins(self) -> list[str]:
        """Every other FK among the shown tables (entity links such as patient_id first), so the
        model can reach each table by its own key instead of declaring it unreachable."""
        used = {(e.src, e.src_cols, e.dst) for e in self.joins}
        rank = {EdgeRole.ENTITY: 0, EdgeRole.SELF: 1, EdgeRole.LOOKUP: 2}
        out = []
        tset = set(self.tables)
        for fqn in self.tables:
            for fk in self.catalog.tables[fqn].foreign_keys:
                if fk.ref_fqn in tset and (fqn, tuple(fk.columns), fk.ref_fqn) not in used \
                        and fk.role in rank and len(fk.columns) == 1:
                    out.append((rank[fk.role], f"{fqn}.{fk.columns[0]} -> {fk.ref_fqn}.{fk.ref_columns[0]}"))
        out.sort(key=lambda x: x[0])
        return [a for _, a in out[:self.MAX_OTHER_RELATIONSHIPS]]


class SchemaRetriever:
    def __init__(self, catalog: Catalog, cfg: RetrievalCfg, glossary: Glossary,
                 examples: ExampleStore | None = None, embedder: Embedder | None = None, concepts=None,
                 semantic_values=None, reranker=None):
        self.catalog = catalog
        self.reranker = reranker                    # embeddings.TableReranker or None
        # network-bound searches (embedding calls) run beside the local ones
        self._pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="retrieve")             if cfg.parallel_search else None
        self.concepts = concepts                    # catalog.concepts.ConceptStore or None
        self.cfg = cfg
        self.glossary = glossary
        self.index = CatalogIndex(catalog, glossary)
        self.values = ValueIndex(catalog, cfg.value_index_exclude_columns, cfg.value_common_token_min_tables)
        self.graph = JoinGraph(catalog)
        # lookup table -> tables that store its ids (FK or id-array column)
        self.used_by: dict[str, list[str]] = defaultdict(list)
        for t in catalog:
            if t.role in (TableRole.SYSTEM, TableRole.LOOKUP):
                continue
            for fk in t.foreign_keys:
                ref = catalog.tables.get(fk.ref_fqn)
                if ref is not None and ref.role == TableRole.LOOKUP and t.fqn not in self.used_by[fk.ref_fqn]:
                    self.used_by[fk.ref_fqn].append(t.fqn)
        self.examples = examples or ExampleStore([])
        self.names = None                  # NameIndex, set by the factory when a database is connected
        self.semantic_values = semantic_values     # SemanticValueIndex or None
        self.embedder = embedder
        self._emb_matrix = None
        if embedder is not None:
            docs = [f"{fqn}: {catalog.tables[fqn].description}" for fqn in self.index.table_ids]
            self._emb_matrix = embedder.embed(docs)

    # --------------------------------------------------------------- recall
    def candidates(self, question: str, k: int | None = None,
                   terms: list[str] | None = None) -> tuple[list[Candidate], list[ValueHit], list[Example]]:
        """`terms`: database or clinical words for the user's own words (from the understand step).
        Each is also searched on its own, so a translated word ("hypertension" for "BP") is not drowned
        by the everyday words around it."""
        k = k or self.cfg.candidate_tables
        # start the searches that wait on the network first; they finish while the local ones run
        sem_job = self._submit(self._semantic_raw, question) if self.semantic_values is not None else None
        dense_job = self._submit(self._dense, question, k * 2)             if self.embedder is not None and self._emb_matrix is not None else None
        rerank_job = self._submit(self.reranker.question_vector, question) if self.reranker is not None else None

        toks = self.glossary.expand_query(question)
        rankings: list[tuple[str, list[str], float]] = []   # (source, ranked fqns, source weight)

        rankings.append(("table", [f for f, _ in self.index.search_tables(toks, k * 2)], 1.0))

        col_scores: dict[str, float] = defaultdict(float)
        for fqn, _col, s in self.index.search_columns(toks, k * 6):
            col_scores[fqn] = max(col_scores[fqn], s)
        rankings.append(("column", sorted(col_scores, key=lambda f: -col_scores[f]), 0.8))

        name_hits = self._names(question)     # a person the question names: their table
        if name_hits:
            rankings.append(("name", list(dict.fromkeys(h.table for h in name_hits)), 1.5))
        value_hits = self.values.search(question)
        rankings.append(("value", list(dict.fromkeys(h.table for h in value_hits)), 1.2))
        rankings.append(("value-use", self._value_users(value_hits), 1.0))
        seen = {(h.table, h.column, h.value) for h in value_hits}
        for term in (terms or []):
            th = self.values.search(term)
            users = self._value_users(th)
            if users:
                rankings.append(("term-value-use", users, 1.0))
            value_hits += [h for h in th[:3] if (h.table, h.column, h.value) not in seen
                           and not seen.add((h.table, h.column, h.value))]
        if sem_job is not None:                    # labels close in meaning, none sharing a word
            sem = self._semantic_filter(self._result(sem_job, "semantic values", []),
                                        {(h.table, h.column, h.value) for h in value_hits})
            rankings.append(("semantic-value", list(dict.fromkeys(h.table for h in sem)), 0.9))
            rankings.append(("semantic-value-use", self._value_users(sem), 0.9))
            value_hits = value_hits + sem          # lexical matches first

        if self.concepts is not None:              # families the question names: all their tables
            rankings.append(("concept", [t for c in self.concepts.matched(question) for t in c.sources], 1.0))

        value_hits = name_hits + value_hits        # names first: they decide whose records are read
        examples = self.examples.search(question, self.cfg.examples_k)
        ex_tables = [t for ex in examples for t in ex.tables if t in self.catalog.tables]
        rankings.append(("example", list(dict.fromkeys(ex_tables)), 0.7))

        if dense_job is not None:
            rankings.append(("dense", self._result(dense_job, "dense search", []), 1.0))

        fused: dict[str, Candidate] = {}
        for source, ranked, w in rankings:
            for rank, fqn in enumerate(ranked):
                t = self.catalog.tables.get(fqn)
                if not t or t.role == TableRole.SYSTEM:
                    continue
                c = fused.setdefault(fqn, Candidate(fqn, 0.0))
                c.score += w / (RRF_K + rank + 1)
                if rank < 5:
                    c.evidence.append(f"{source}#{rank + 1}")
        out = sorted(fused.values(), key=lambda c: -c.score)
        if rerank_job is not None:                 # second stage: re-order the best few by meaning
            qvec = self._result(rerank_job, "rerank", None)
            pool = max(self.cfg.rerank_pool, k)
            out = self.reranker.rerank(out[:pool], qvec) + out[pool:]
        out = out[:k]
        # a value the question names in full (or by its abbreviation) is strong evidence: the tables
        # that record it always stay in the pool, replacing the weakest candidates
        strong = self._value_users([h for h in value_hits if h.score >= 1.0])
        missing = [fused[t] for t in strong if t in fused and fused[t] not in out]
        if missing:
            keep = len(out) - len(missing)
            out = out[:max(keep, 0)] + missing
        return out, value_hits, examples

    def _names(self, question: str) -> list[ValueHit]:
        if self.names is None:
            return []
        try:
            return self.names.search(question)
        except Exception as e:             # optional evidence: never fail the question
            log.warning("person name search skipped: %s", type(e).__name__)
            return []

    def _submit(self, fn, *args) -> Future:
        if self._pool is None:
            try:
                return _done(fn(*args))
            except Exception as e:             # same handling as a failed parallel job
                f: Future = Future()
                f.set_exception(e)
                return f
        return self._pool.submit(fn, *args)

    @staticmethod
    def _result(job: Future, what: str, default):
        """A failed optional search (embedding API down, timeout) is skipped, not fatal: keyword,
        value and concept search still answer."""
        try:
            return job.result()
        except Exception as e:
            log.warning("%s skipped: %s", what, e)
            return default

    def semantic_value_hits(self, question: str, known: set | None = None) -> list[ValueHit]:
        """Lookup labels close in meaning to the question. Words that name tables or columns
        ("RAC", "visit", "patient") are left out of the embedded text: they say where to look, and
        would otherwise match labels that merely repeat them. Only lists that some table records
        are kept."""
        if self.semantic_values is None:
            return []
        return self._semantic_filter(self._semantic_raw(question), known or set())

    def _semantic_raw(self, question: str) -> list[ValueHit]:
        words = re.findall(r"[A-Za-z0-9]+", question)
        text = " ".join(w for w in words if not self.values.is_schema_word(w.lower()) and len(w) > 1)
        return self.semantic_values.search(text, self.cfg.semantic_value_k * 2)

    def _semantic_filter(self, hits: list[ValueHit], known: set) -> list[ValueHit]:
        return [h for h in hits if (h.table, h.column, h.value) not in known and self.used_by.get(h.table)
                ][: self.cfg.semantic_value_k]

    MAX_VALUE_USERS = 16

    def _value_users(self, hits: list[ValueHit]) -> list[str]:
        """Tables that record a matched lookup value. The same fact (a condition, a status) is often
        kept in several tables that use different lists; all of them become candidates.
        Hits that matched only schema words are ignored. A hit whose matched words are a strict subset of another hit's ("Kidney" inside
        "Chronic Kidney Disease") is ignored here, as are hits far below the best one."""
        lk = [h for h in hits if self.catalog.tables[h.table].role == TableRole.LOOKUP]
        if not lk:
            return []
        top = max(h.score for h in lk)
        out: list[str] = []
        for h in lk:
            m = set(h.matched)
            if h.score < 0.4 * top or (m and any(m < set(o.matched) for o in lk)):
                continue
            if m and all(self.values.is_schema_word(q) for q in m):
                continue                  # matched only words that name tables/columns, not a value
            for t in self.used_by.get(h.table, ()):
                if t not in out:
                    out.append(t)
        return out[: self.MAX_VALUE_USERS]

    def _dense(self, question: str, k: int) -> list[str]:
        q = self.embedder.embed([question])[0]
        def cos(a, b):
            num = sum(x * y for x, y in zip(a, b))
            den = (sum(x * x for x in a) ** 0.5) * (sum(y * y for y in b) ** 0.5) or 1.0
            return num / den
        sims = [(cos(q, v), self.index.table_ids[i]) for i, v in enumerate(self._emb_matrix)]
        return [f for _, f in sorted(sims, reverse=True)[:k]]

    # ------------------------------------------------------------- context
    def default_seeds(self, cands: list[Candidate]) -> list[str]:
        """Seeds when no LLM selector is used: top-N with a relative score cutoff."""
        if not cands:
            return []
        top = cands[0].score
        return [c.fqn for c in cands[: self.cfg.seed_tables] if c.score >= 0.35 * top]

    def build_context(self, question: str, selected: list[str], value_hits: list[ValueHit],
                      examples: list[Example], max_tables: int | None = None) -> SchemaContext:
        cat = self.catalog
        qtoks = set(self.glossary.expand_query(question))
        seeds = [s for s in dict.fromkeys(selected) if s in cat.tables
                 and cat.tables[s].role != TableRole.SYSTEM]
        # Strong evidence that is not a ranked seed:
        #  - lookups whose stored values appear in the question
        #  - tables referenced by a seed whose distinguishing name tokens the question uses
        #    (dwc_visit_medicine.brand_id -> medicine_brand_master for "brands";
        #     clinic_id -> clinic_master for "per clinic")
        # name evidence uses the question's own words: a glossary definition's words ("type",
        # "medicine") would match the lookups of every seed and crowd out selected tables
        own_toks = set(self.glossary.expand_query(question, definitions=False))
        evidence: list[str] = []
        name_evidence: list[str] = []
        for h in value_hits[:4]:
            # lookups whose labels the question uses, and any table whose stored value it names exactly
            if cat.tables[h.table].role == TableRole.LOOKUP or h.score >= 1.0:
                evidence.append(h.table)
        for fqn in seeds:
            src_toks = set(tokenize(self.glossary.humanize(cat.tables[fqn].name)))
            for e in self.graph.neighbors(fqn, {EdgeRole.LOOKUP, EdgeRole.TENANT, EdgeRole.ENTITY}):
                if e.src != fqn or e.dst in seeds:
                    continue
                lt = set(tokenize(self.glossary.humanize(cat.tables[e.dst].name)))
                ct = set(tokenize(self.glossary.humanize(e.src_cols[0])))
                distinct = (lt | ct) - src_toks - {"id", "master"}
                if distinct & own_toks:
                    name_evidence.append(e.dst)
        # priority: top-3 seeds, value evidence, remaining seeds, then lookups named in the question
        terminals = list(dict.fromkeys(seeds[:3] + evidence + seeds[3:] + name_evidence))
        cap = max_tables or self.cfg.max_context_tables
        nodes, edges, skipped = self.graph.connect(terminals, max_nodes=cap)
        # a seed that cannot be joined is still shown (it may be queried on its own)
        unreachable = [t for t in skipped if t in seeds[:3]]
        nodes = set(nodes) | set(unreachable)
        ordered = [t for t in terminals if t in nodes] + sorted(nodes - set(terminals))
        ordered = ordered[:cap]
        keep = set(ordered)
        edges = [e for e in edges if e.src in keep and e.dst in keep]
        # a hub the question needs (clinic_master for "DWC clinic") is joined once in the tree, but
        # every shown table that keeps its own column to it can filter on it directly: list those too
        hubs = {h for h in terminals if h in keep and cat.tables[h].role == TableRole.HUB}
        have = {(e.src, e.src_cols, e.dst) for e in edges}
        for fqn in ordered:
            for e in self.graph.scope_adj.get(fqn, []):
                if (e.src == fqn and e.dst in hubs and e.role == EdgeRole.TENANT
                        and (e.src, e.src_cols, e.dst) not in have):
                    edges.append(e)
                    have.add((e.src, e.src_cols, e.dst))
        columns, omitted = {}, {}
        join_cols = defaultdict(set)
        for e in edges:
            join_cols[e.src].update(e.src_cols)
            join_cols[e.dst].update(e.dst_cols)
        for h in value_hits:                  # a column whose stored value the question uses is always shown
            join_cols[h.table].add(h.column)
        for fqn in ordered:
            columns[fqn], omitted[fqn] = self._prune_columns(cat.tables[fqn], qtoks, join_cols[fqn])
        concepts = ""
        if self.concepts is not None:
            concepts = self.concepts.render(ordered, question, [h.table for h in value_hits[:4]])
        return SchemaContext(ordered, columns, edges, value_hits, examples, unreachable, omitted, cat,
                             frozenset(qtoks), concepts)

    def _prune_columns(self, t: Table, qtoks: set[str], join_cols: set[str]) -> tuple[list[str], list[str]]:
        # audit columns (created_by/updated_by/updated_on) are hidden unless the question is
        # about them - they appear on ~470 tables and only cost tokens
        audit = {c for fk in t.foreign_keys if fk.role == EdgeRole.AUDIT for c in fk.columns}
        audit |= {"created_by", "updated_by", "updated_on"} & set(t.column_names)
        def wanted(c):
            if c.sensitivity == Sensitivity.SECRET:
                return False
            if c.name in audit and c.name not in join_cols:
                return bool(set(tokenize(self.glossary.humanize(c.name))) & qtoks - {"by", "on"})
            return True
        visible = [c for c in t.columns if wanted(c)]
        return self._budget_columns(t, visible, qtoks, join_cols)

    def _budget_columns(self, t: Table, visible, qtoks: set[str], join_cols: set[str]) -> tuple[list[str], list[str]]:
        budget = self.cfg.max_columns_per_table
        if len(visible) <= budget:
            return [c.name for c in visible], []
        must, nice = [], []
        for c in visible:
            ctoks = set(tokenize(self.glossary.humanize(c.name)))
            if c.pk or c.name in join_cols or c.name == t.label_column or (ctoks - {"id"}) & qtoks:
                must.append(c.name)
            else:
                nice.append(c)
        # prefer temporal, then business columns, then bookkeeping
        bookkeeping = {"created_by", "updated_by", "updated_on", "is_active", "row_number"}
        nice.sort(key=lambda c: (c.name in bookkeeping, not c.is_temporal))
        chosen = set(must) | {c.name for c in nice[: max(0, budget - len(must))]}
        ordered = [c.name for c in visible if c.name in chosen]
        return ordered, [c.name for c in visible if c.name not in chosen]
