"""Optional dense retrieval: embeddings of schema text and of lookup-list labels, never of patient data.

Schema text: `retrieval.embeddings: true` (tables ranked by meaning).
Lookup labels: `retrieval.semantic_values: true` - the names kept in reference lists (diagnoses,
conditions, medicines...) are embedded once, so "cardiac problem" finds a stored label such as a
cardiology group even when no word is shared. Table descriptions are embedded once per catalog
version and cached in data/embeddings-<version>.json (keys are hashes, so no text is stored); the
question is embedded at run time (it is already sent to the language model provider).
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import operator
from pathlib import Path

log = logging.getLogger("nl2sql.embeddings")


class OpenAIEmbedder:
    BATCH = 256

    def __init__(self, model: str, dimensions: int | None = None):
        from openai import OpenAI          # imported only when embeddings are enabled
        self.client = OpenAI()
        self.model = model
        self.dimensions = dimensions       # shorter vectors (text-embedding-3-*): faster search

    def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        extra = {"dimensions": self.dimensions} if self.dimensions else {}
        for i in range(0, len(texts), self.BATCH):
            resp = self.client.embeddings.create(model=self.model, input=texts[i:i + self.BATCH], **extra)
            out += [d.embedding for d in resp.data]
        return out


class CachedEmbedder:
    """Caches the schema-text embeddings (batches of more than one text) on disk by content hash."""

    def __init__(self, inner, path: str | Path):
        self.inner = inner
        self.path = Path(path)
        self.cache: dict[str, list[float]] = {}
        if self.path.exists():
            try:
                self.cache = json.loads(self.path.read_text(encoding="utf-8"))
            except ValueError:
                log.warning("embedding cache %s unreadable; rebuilding", self.path)

    @staticmethod
    def _key(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]

    def embed(self, texts: list[str]) -> list[list[float]]:
        if len(texts) == 1:                       # a question: not cached
            return self.inner.embed(texts)
        keys = [self._key(t) for t in texts]
        missing = [t for t, k in zip(texts, keys) if k not in self.cache]
        if missing:
            for t, v in zip(missing, self.inner.embed(missing)):
                self.cache[self._key(t)] = v
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.cache), encoding="utf-8")
        return [self.cache[k] for k in keys]


def _unit(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


class SemanticValueIndex:
    """Vector index over the labels of lookup (reference) lists.

    Only lookup labels are embedded: they are reference vocabulary, not patient records. A question
    (with its understood search terms) is embedded once and compared with every label; the closest
    labels become value hits marked source="semantic". They guide retrieval and the schema context,
    but never count as the question naming a value (they are not "strong" matches)."""

    def __init__(self, embedder, labels: list[tuple[str, str, str]], min_similarity: float = 0.47,
                 relative: float = 0.8):
        self.embedder = embedder
        self.min_similarity, self.relative = min_similarity, relative
        seen, self.labels = set(), []
        for fqn, col, val in labels:
            if (fqn, col, val) not in seen and val.strip():
                seen.add((fqn, col, val))
                self.labels.append((fqn, col, val))
        vecs = embedder.embed([v for _, _, v in self.labels]) if self.labels else []
        self.vectors = [_unit(v) for v in vecs]

    def __len__(self) -> int:
        return len(self.labels)

    def search(self, text: str, k: int = 6) -> list:
        from .index import ValueHit
        if not self.vectors or not text.strip():
            return []
        q = _unit(self.embedder.embed([text])[0])
        sims = sorted(((sum(map(operator.mul, q, v)), i) for i, v in enumerate(self.vectors)), reverse=True)
        if not sims or sims[0][0] < self.min_similarity:
            return []
        floor = max(self.min_similarity, sims[0][0] * self.relative)
        out = []
        for sim, i in sims[: k * 3]:
            if sim < floor or len(out) >= k:
                break
            fqn, col, val = self.labels[i]
            out.append(ValueHit(fqn, col, val, round(sim, 3), (), "semantic"))
        return out


class TableReranker:
    """Second-stage ordering of the fused table candidates by meaning.

    Each table's card (name, role, description and column names: schema text only, never data) is
    embedded once and cached. Per question one vector is computed; every candidate in the pool gets
    final = (1 - weight) * fused + weight * meaning, both scaled to 0..1 within the pool, so keyword,
    value and concept evidence still counts most and meaning breaks ties and lifts near misses."""

    def __init__(self, embedder, cards: dict[str, str], weight: float = 0.3):
        self.embedder = embedder
        self.weight = weight
        fqns = list(cards)
        vecs = embedder.embed([cards[f] for f in fqns]) if fqns else []
        self.vectors = {f: _unit(v) for f, v in zip(fqns, vecs)}

    def __len__(self) -> int:
        return len(self.vectors)

    def question_vector(self, text: str) -> list[float] | None:
        return _unit(self.embedder.embed([text])[0]) if text.strip() else None

    def rerank(self, cands: list, qvec: list[float] | None) -> list:
        """Re-score candidates (objects with .fqn, .score, .evidence) in place; returns them sorted."""
        if not cands or qvec is None:
            return cands
        top = max(c.score for c in cands) or 1.0
        sims = {c.fqn: sum(map(operator.mul, qvec, self.vectors[c.fqn])) if c.fqn in self.vectors else None
                for c in cands}
        known = [s for s in sims.values() if s is not None]
        if not known:
            return cands
        lo, hi = min(known), max(known)
        span = (hi - lo) or 1.0
        for c in cands:
            s = sims[c.fqn]
            meaning = (s - lo) / span if s is not None else 0.0
            c.score = top * ((1 - self.weight) * (c.score / top) + self.weight * meaning)
        ranked = sorted(cands, key=lambda c: -c.score)
        for i, c in enumerate(ranked[:5]):
            c.evidence.append(f"rerank#{i + 1}")
        return ranked
