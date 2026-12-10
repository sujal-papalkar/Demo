"""Weighted join graph + Steiner-tree approximation.

With ~2,000 FKs where ~1,300 are tenant/audit columns (hospital_id, clinic_id,
created_by), naive shortest paths join everything through hospital_master or
user_master - which is syntactically valid but semantically wrong. Edge weights
come from derived edge roles, and hub tables carry a pass-through penalty, so
paths prefer real business relationships (visit -> patient, medicine -> brand).
"""
from __future__ import annotations

import heapq
from dataclasses import dataclass
from itertools import count

from ..catalog.models import Catalog, EdgeRole, ForeignKey, TableRole

EDGE_WEIGHT = {EdgeRole.ENTITY: 1.0, EdgeRole.LOOKUP: 1.0, EdgeRole.TENANT: 6.0, EdgeRole.AUDIT: 12.0}
HUB_PASS_THROUGH_PENALTY = 8.0
LOOKUP_PASS_THROUGH_PENALTY = 4.0   # lookups are leaves; routing two facts through one is usually wrong
EMPTY_PASS_THROUGH_PENALTY = 3.0    # a table that holds no rows makes a poor bridge: the join returns nothing
INFERRED_MULTIPLIER = 1.25
DIRECT_SCOPE_WEIGHT = 0.5         # tenant edge straight into a requested hub (clinic_master)


@dataclass(frozen=True)
class JoinEdge:
    src: str               # table holding the FK
    src_cols: tuple[str, ...]
    dst: str               # referenced table
    dst_cols: tuple[str, ...]
    role: EdgeRole
    inferred: bool
    is_array: bool
    weight: float

    def other(self, node: str) -> str:
        return self.dst if node == self.src else self.src

    def condition(self, alias: dict[str, str] | None = None) -> str:
        a = (alias or {}).get(self.src, self.src)
        b = (alias or {}).get(self.dst, self.dst)
        parts = []
        for sc, dc in zip(self.src_cols, self.dst_cols):
            parts.append(f"{b}.{dc} = ANY({a}.{sc})" if self.is_array else f"{a}.{sc} = {b}.{dc}")
        return " AND ".join(parts)


class JoinGraph:
    def __init__(self, catalog: Catalog):
        self.catalog = catalog
        # core: business relationships; scope: tenant/audit columns. Scope edges are only
        # followed when they lead straight to a required table (e.g. "per clinic"): routing
        # fact -> clinic_master -> other fact would be a meaningless join, and skipping the
        # ~450-edge hub fan-out keeps path search in the low milliseconds.
        self.adj: dict[str, list[JoinEdge]] = {fqn: [] for fqn in catalog.tables}
        self.scope_adj: dict[str, list[JoinEdge]] = {fqn: [] for fqn in catalog.tables}
        for t, fk in catalog.all_foreign_keys():
            if fk.role == EdgeRole.SELF or t.role == TableRole.SYSTEM:
                continue
            target = catalog.tables.get(fk.ref_fqn)
            if not target or target.role == TableRole.SYSTEM:
                continue
            e = self._edge(t.fqn, fk)
            bucket = self.scope_adj if fk.role in (EdgeRole.TENANT, EdgeRole.AUDIT) else self.adj
            bucket[t.fqn].append(e)
            bucket[fk.ref_fqn].append(e)

    @staticmethod
    def _edge(src: str, fk: ForeignKey) -> JoinEdge:
        w = EDGE_WEIGHT.get(fk.role, 1.0) * (INFERRED_MULTIPLIER if fk.inferred else 1.0)
        return JoinEdge(src, tuple(fk.columns), fk.ref_fqn, tuple(fk.ref_columns), fk.role,
                        fk.inferred, fk.is_array, w)

    def _node_penalty(self, fqn: str, terminals: set[str]) -> float:
        if fqn in terminals:
            return 0.0
        t = self.catalog.tables[fqn]
        if t.is_empty and t.role != TableRole.LOOKUP:
            return EMPTY_PASS_THROUGH_PENALTY
        role = t.role
        if role == TableRole.HUB:
            return HUB_PASS_THROUGH_PENALTY
        if role == TableRole.LOOKUP:
            return LOOKUP_PASS_THROUGH_PENALTY
        return 0.0

    def neighbors(self, fqn: str, roles: set[EdgeRole] | None = None) -> list[JoinEdge]:
        edges = self.adj.get(fqn, []) + self.scope_adj.get(fqn, [])
        return [e for e in edges if roles is None or e.role in roles]

    # ------------------------------------------------------------- shortest path
    def _dijkstra(self, sources: set[str], terminals: set[str], max_cost: float,
                  targets: set[str] | None = None):
        """Multi-source Dijkstra; stops early once every node in `targets` is settled."""
        dist = {s: 0.0 for s in sources}
        prev: dict[str, tuple[str, JoinEdge]] = {}
        tie = count()
        heap = [(0.0, next(tie), s) for s in sorted(sources)]     # sorted: same result every run
        pending = set(targets) - set(sources) if targets else None
        settled: set[str] = set()
        # a lookup list is a leaf: never route record -> list -> record (rows that merely share a label,
        # e.g. two exam tables using the same 'site' list). Only a tree made of lists alone may grow
        # from one (a list chosen first, then the records that use it).
        tables = self.catalog.tables
        lists_only = all(tables[s].role == TableRole.LOOKUP for s in sources)
        while heap:
            d, _, u = heapq.heappop(heap)
            if u in settled or d > dist.get(u, float("inf")) or d > max_cost:
                continue
            settled.add(u)
            if pending is not None:
                pending.discard(u)
                if not pending:
                    break
            # a list may still join straight to a wanted table (its label), but never bridge onward
            only_terms = tables[u].role == TableRole.LOOKUP and not (lists_only and u in sources)
            # entering u as an intermediate node costs a penalty; charge it when leaving
            leave = d + (self._node_penalty(u, terminals) if u not in sources else 0.0)
            scope = [e for e in self.scope_adj[u] if e.other(u) in terminals] if self.scope_adj[u] else []
            for e in (*self.adj[u], *scope):
                v = e.other(u)
                if only_terms and v not in terminals:
                    continue
                # a fact's own tenant column is THE join for "per clinic/hospital" questions
                w = DIRECT_SCOPE_WEIGHT if e.role == EdgeRole.TENANT and v in terminals else e.weight
                nd = leave + w
                if nd < dist.get(v, float("inf")):
                    dist[v] = nd
                    prev[v] = (u, e)
                    heapq.heappush(heap, (nd, next(tie), v))
        return dist, prev

    def shortest_path(self, a: str, b: str, max_cost: float = 40.0) -> list[JoinEdge] | None:
        dist, prev = self._dijkstra({a}, {a, b}, max_cost, targets={b})
        if b not in dist:
            return None
        path, node = [], b
        while node != a:
            node, e = prev[node][0], prev[node][1]
            path.append(e)
        return list(reversed(path))

    # --------------------------------------------------------------- steiner
    def connect(self, terminals: list[str], max_cost: float = 40.0,
                max_nodes: int | None = None) -> tuple[set[str], list[JoinEdge], list[str]]:
        """Priority-ordered Steiner approximation.

        Terminals are attached in the given order (most important first), each by its
        cheapest path to the tree built so far. A terminal whose path would push the tree
        past `max_nodes`, or that cannot be reached, is skipped and reported. One early-exit
        Dijkstra per terminal keeps this in the low milliseconds on ~500 tables.
        """
        terms = [t for t in dict.fromkeys(terminals) if t in self.adj]
        if not terms:
            return set(), [], []
        tree_nodes, tree_edges, skipped = {terms[0]}, [], []
        tset = set(terms)
        for target in terms[1:]:
            if target in tree_nodes:
                continue
            dist, prev = self._dijkstra(set(tree_nodes), tset, max_cost, targets={target})
            if target not in dist:
                skipped.append(target)
                continue
            path_nodes, path_edges, node = [], [], target
            while node not in tree_nodes:
                u, e = prev[node]
                path_nodes.append(node)
                path_edges.append(e)
                node = u
            if max_nodes is not None and len(tree_nodes) + len(path_nodes) > max_nodes:
                skipped.append(target)
                continue
            tree_nodes.update(path_nodes)
            tree_edges.extend(path_edges)
        return tree_nodes, tree_edges, skipped
