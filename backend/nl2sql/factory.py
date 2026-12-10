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


def build_semantic_values(settings: Settings, catalog):
    """Vector index over lookup-list labels; None unless retrieval.semantic_values is on.
    Label vectors are cached on disk by content hash (no text stored), so only new labels are sent."""
    cfg = settings.retrieval
    if not cfg.semantic_values:
        return None
    from .catalog.models import Sensitivity, TableRole
    from .retrieval.embeddings import CachedEmbedder, OpenAIEmbedder, SemanticValueIndex
    labels = [(t.fqn, t.label_column, v) for t in catalog
              if t.role == TableRole.LOOKUP and t.label_column and t.column(t.label_column) is not None
              and t.column(t.label_column).sensitivity == Sensitivity.NONE
              for v in t.column(t.label_column).sample_values if 0 < len(v) <= 120]
    cache = settings.path(cfg.embedding_cache_dir) / f"value-embeddings-{cfg.semantic_value_dimensions}.json"
    emb = CachedEmbedder(OpenAIEmbedder(cfg.embedding_model, cfg.semantic_value_dimensions), cache)
    return SemanticValueIndex(emb, labels, cfg.semantic_value_min_similarity, cfg.semantic_value_relative)


_CARD_SKIP = {"id", "created_by", "updated_by", "created_on", "updated_on", "is_active",
              "hospital_id", "clinic_id", "row_number"}


def table_card(t) -> str:
    """Schema text the reranker compares with the question: name, role, description, column names."""
    cols = [c.name for c in t.columns if c.name not in _CARD_SKIP][:30]
    desc = (t.description or "").replace("[auto] ", "")
    return f"{t.fqn.replace('_', ' ')} [{t.role.value}] {desc} | columns: {', '.join(cols)}"


def build_reranker(settings: Settings, catalog):
    """Rerank stage over the fused candidates; None unless retrieval.rerank is on.
    Card vectors are cached on disk by content hash (no text stored), so only changed tables are sent."""
    cfg = settings.retrieval
    if not cfg.rerank:
        return None
    from .catalog.models import TableRole
    from .retrieval.embeddings import CachedEmbedder, OpenAIEmbedder, TableReranker
    cards = {t.fqn: table_card(t) for t in catalog if t.role != TableRole.SYSTEM}
    cache = settings.path(cfg.embedding_cache_dir) / f"table-embeddings-{cfg.rerank_dimensions}.json"
    emb = CachedEmbedder(OpenAIEmbedder(cfg.embedding_model, cfg.rerank_dimensions), cache)
    return TableReranker(emb, cards, cfg.rerank_weight)


def build_retriever(settings: Settings, catalog) -> SchemaRetriever:
    glossary = Glossary.load(settings.path(settings.metadata.glossary_path))
    examples = ExampleStore.load(settings.path(settings.metadata.examples_path),
                                 settings.retrieval.examples_min_overlap)
    return SchemaRetriever(catalog, settings.retrieval, glossary, examples,
                           embedder=build_embedder(settings, catalog),
                           concepts=build_concepts(settings, catalog),
                           semantic_values=build_semantic_values(settings, catalog),
                           reranker=build_reranker(settings, catalog))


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
    if executor is not None and settings.retrieval.person_names:
        from .retrieval.index import NameIndex      # names stay in memory only (see NameIndex)
        retriever.names = NameIndex.from_catalog(
            catalog, lambda sql: executor.run(sql, 100000).rows, settings.retrieval.person_name_columns,
            settings.retrieval.person_names_ttl_s)
    from .observability import UsageTracker
    return NL2SQLPipeline(settings, catalog, retriever, llm, executor, tracker=UsageTracker(settings))
