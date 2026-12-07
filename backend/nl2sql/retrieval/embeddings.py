"""Optional dense retrieval (phase 6): embeddings of schema text, never of patient data.

Turned on with `retrieval.embeddings: true`. Table descriptions are embedded once per catalog
version and cached in data/embeddings-<version>.json (keys are hashes, so no text is stored); the
question is embedded at run time (it is already sent to the language model provider).
"""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path

log = logging.getLogger("nl2sql.embeddings")


class OpenAIEmbedder:
    BATCH = 256

    def __init__(self, model: str):
        from openai import OpenAI          # imported only when embeddings are enabled
        self.client = OpenAI()
        self.model = model

    def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), self.BATCH):
            resp = self.client.embeddings.create(model=self.model, input=texts[i:i + self.BATCH])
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
