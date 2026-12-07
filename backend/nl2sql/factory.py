"""Wire components from settings (single place that knows concrete implementations)."""
from __future__ import annotations

from .catalog.store import load_catalog
from .config import Settings
from .execution.executor import PostgresExecutor
from .pipeline.orchestrator import NL2SQLPipeline
from .retrieval.index import ExampleStore
from .retrieval.retriever import SchemaRetriever
from .retrieval.text import Glossary


def build_concepts(settings: Settings, catalog):
    """Concept store: the generated draft (built in memory when missing) overridden by concepts.yaml."""
    from .catalog.concepts import ConceptStore, build_concepts as _build, load_concepts
    cfg = settings.concepts
    if not cfg.enabled:
        return None
    gen = settings.path(cfg.generated_path)
    concepts = load_concepts(gen, settings.path(cfg.path))
    if not gen.exists():
        curated = {c.name: c for c in concepts}
        concepts = [curated.pop(c.name, c) for c in _build(catalog, cfg)] + list(curated.values())
        concepts = [c for c in concepts if not c.disabled]
    return ConceptStore(concepts, catalog, cfg)


def build_embedder(settings: Settings, catalog):
    """Optional dense retrieval over schema text (phase 6); None unless retrieval.embeddings is on."""
    if not settings.retrieval.embeddings:
        return None
    from .retrieval.embeddings import CachedEmbedder, OpenAIEmbedder
    cache = settings.path(settings.retrieval.embedding_cache_dir) / f"embeddings-{catalog.version or 'dev'}.json"
    return CachedEmbedder(OpenAIEmbedder(settings.retrieval.embedding_model), cache)


def build_retriever(settings: Settings, catalog) -> SchemaRetriever:
    glossary = Glossary.load(settings.path(settings.metadata.glossary_path))
    examples = ExampleStore.load(settings.path(settings.metadata.examples_path))
    return SchemaRetriever(catalog, settings.retrieval, glossary, examples,
                           embedder=build_embedder(settings, catalog),
                           concepts=build_concepts(settings, catalog))


def build_llm(settings: Settings):
    """Provider chosen by llm.provider; SDKs are imported only when used."""
    provider = settings.llm.provider.lower()
    if provider == "openai":
        from .llm.openai_client import OpenAILLM
        return OpenAILLM(settings.llm)
    if provider == "anthropic":
        from .llm.anthropic_client import AnthropicLLM
        return AnthropicLLM(settings.llm)
    raise ValueError(f"unknown llm.provider {settings.llm.provider!r} (use 'openai' or 'anthropic')")


def build_pipeline(settings: Settings, execute: bool = True, llm=None, executor=None) -> NL2SQLPipeline:
    catalog = load_catalog(settings)
    retriever = build_retriever(settings, catalog)
    llm = llm or build_llm(settings)
    if executor is None and execute:
        if not settings.database.dsn:
            raise RuntimeError("NL2SQL_DATABASE__DSN is not set (or run with execute=False)")
        executor = PostgresExecutor(settings.database.dsn, settings.security,
                                    settings.database.pool_min, settings.database.pool_max)
    from .observability import UsageTracker
    return NL2SQLPipeline(settings, catalog, retriever, llm, executor, tracker=UsageTracker(settings))
