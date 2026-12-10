"""Configuration: one YAML file (config/settings.yaml) + environment overrides.

Everything database-specific lives in config or derived metadata, not in code.
Environment variables use the NL2SQL_ prefix and ``__`` for nesting, e.g.
``NL2SQL_DATABASE__DSN=postgresql://...``.

Secrets (OPENAI_API_KEY, NL2SQL_GATEWAY_TOKEN, the DSN) can also be kept in ``backend/.env``
(see ``.env.example``). Real environment variables always win over the file.
"""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent


class DatabaseCfg(BaseModel):
    dsn: str = ""                         # use a dedicated read-only role (sql/readonly_role.sql)
    schemas: list[str] = ["dwc", "rac", "public"]
    default_search_path: list[str] = ["public"]
    pool_min: int = 1
    pool_max: int = 10


class LLMCfg(BaseModel):
    provider: str = "openai"              # openai | anthropic
    model: str = "gpt-6-luna"             # any model your account can use with the Responses API
    # effort per stage: cheap stages run low, SQL generation runs higher
    effort_rewrite: str = "low"
    effort_select: str = "low"
    effort_generate: str = "high"
    effort_answer: str = "low"
    effort_repair: str = "medium"         # a regeneration after a failed check: faster than the first try
    # a different (faster) model for some stages, e.g. {"answer": "gpt-5.4-mini"}; empty = `model` for all.
    # Give each model a price under observability.pricing so cost_usd stays correct.
    model_by_stage: dict[str, str] = {}
    max_tokens: int = 16000
    reasoning_effort: bool = True         # send effort_* as reasoning effort (turn off for non-reasoning models)
    server_side_fallback: bool = True     # anthropic only: re-run declined requests on a fallback model
    timeout_s: float = 120.0
    # per-stage limits; a slow optional stage must not hold the user up (answer falls back to text)
    stage_timeout_s: dict[str, float] = {"rewrite": 30.0, "select": 30.0, "answer": 20.0}
    stage_max_retries: dict[str, int] = {"answer": 0}
    answer_max_columns: int = 10          # wider results get a plain summary instead of an LLM one
    # hard cap on model calls for one question (rewrite + select + generate + repairs + answer).
    # Repairs stop when only the answer call is left; the answer falls back to plain text at the cap.
    max_llm_calls: int = 6
    # wall-clock limit for one question (all model calls together); 0 = none. Model calls get at most
    # the time left, a regeneration is skipped when the first try took longer than the time left, and
    # the answer summary falls back to plain text.
    question_timeout_s: float = 60.0
    min_call_s: float = 3.0               # do not start a model call with less time than this left


class MetadataCfg(BaseModel):
    catalog_path: str = "data/catalog.json"
    overlay_path: str = "config/catalog_overlay.yaml"   # curated descriptions/synonyms
    glossary_path: str = "config/glossary.yaml"
    examples_path: str = "config/examples.yaml"         # verified question -> SQL pairs
    excluded_schemas: list[str] = []
    # Views/materialized views have no foreign keys, so the join planner cannot connect them and
    # they duplicate base tables in retrieval. Enable only if users should query views directly.
    include_views: bool = False
    # Example values for ordinary text columns (gender, city, status codes...) come from pg_stats.
    # Where the database has no statistics (ANALYZE never ran), sample them once at build-catalog
    # time instead: read-only, bounded rows per column, a per-query timeout, PII/secret columns skipped.
    sample_text_values: bool = True
    sample_rows: int = 10000
    # The API compares the catalog with the live schema every schema_check_s seconds (0 = never) and,
    # after a migration, rebuilds it and switches to it without a restart (schema_auto_rebuild).
    schema_check_s: int = 300
    schema_auto_rebuild: bool = True
    count_rows: bool = True          # count tables Postgres has no statistics for (no ANALYZE needed)
    count_rows_cap: int = 100000
    sample_max_values: int = 20
    sample_timeout_ms: int = 3000
    system_table_patterns: list[str] = ["alembic_version", "*_audit", "audit_*", "redis_*", "*_failed_event"]
    secret_column_patterns: list[str] = ["password*", "*passwd*", "*secret*", "*token*", "*api_key*",
                                         "*account_number*", "ifsc_code", "pan_card*", "otp", "otp_*", "*_otp"]
    pii_column_patterns: list[str] = [
        "first_name", "middle_name", "last_name", "full_name", "*phone*", "*mobile*",
        "*email*", "*address*", "id_number", "birth_date", "date_of_birth", "photo", "*aadhaar*", "*pan_no*",
        "*contact_number*", "contact_person", "*_proof", "digital_signature", "*registration_number*"]
    audit_column_patterns: list[str] = ["created_by", "updated_by", "modified_by", "deleted_by"]
    label_column_candidates: list[str] = ["name", "title", "label", "display_name", "description", "code"]
    lookup_name_suffixes: list[str] = ["_master", "_lookup", "_type", "_ref"]
    tenant_min_share: float = 0.5         # FK column present in >= 50% of tables -> tenant scope edge
    lookup_max_content_columns: int = 6
    implicit_fk_max_extra_tokens: int = 2
    # Domain rules appended to the SQL generation prompt (data, not code)
    business_rules: list[str] = []


class RetrievalCfg(BaseModel):
    person_names: bool = True        # find people the question names (patients, staff) -> their table
    person_name_columns: list[str] = ["first_name", "middle_name", "last_name"]
    person_names_ttl_s: float = 600.0
    candidate_tables: int = 30            # broad lexical/semantic recall pool
    seed_tables: int = 8                  # after (optional) LLM selection
    max_context_tables: int = 14
    max_columns_per_table: int = 25
    llm_table_selection: bool = True      # LLM prunes the candidate pool to what is needed
    examples_k: int = 3
    examples_min_overlap: float = 0.5   # share of an example's words the question must contain
    embeddings: bool = False              # optional dense retrieval over schema text (phase 6)
    embedding_model: str = "text-embedding-3-small"
    embedding_cache_dir: str = "data"     # embeddings-<catalog version>.json, rebuilt when the schema changes
    # Vector similarity over lookup-list labels (reference vocabulary only, never patient data):
    # finds stored names that mean what the question says without sharing a word with it
    semantic_values: bool = False
    semantic_value_k: int = 6                  # labels added per question at most
    semantic_value_min_similarity: float = 0.47   # cosine; below this nothing is added (measured: noise <= 0.465)
    semantic_value_relative: float = 0.8       # keep labels within this share of the best similarity
    semantic_value_dimensions: int = 256       # shorter vectors: fast search without numpy
    # Run the independent searches at the same time (the embedding calls are network-bound)
    parallel_search: bool = True
    # Re-order the fused candidates by meaning before the LLM picks tables: cosine between the
    # question and each table's card (name, role, description, column names - schema text only)
    rerank: bool = False
    rerank_pool: int = 45                 # fused candidates re-scored; the best candidate_tables are kept
    rerank_weight: float = 0.3            # share of the final score that comes from meaning (rest: fusion)
    rerank_dimensions: int = 256
    # Stored-value grounding: free-text columns are noisy, so they are not indexed
    value_index_exclude_columns: list[str] = ["description", "*_description", "desc", "remarks", "*_remarks",
                                              "notes", "*_notes", "comment", "comments", "*_comment*",
                                              "message", "*_message", "*_text", "summary", "*_summary"]
    # a value match made only of words that appear in this many table names (rac, dwc, patient,
    # visit, ...) is schema vocabulary, not a stored value: ignored
    value_common_token_min_tables: int = 5


class SecurityCfg(BaseModel):
    max_rows: int = 1000
    statement_timeout_ms: int = 15000
    max_explain_cost: float = 5e7         # refuse plans above this estimated cost
    explain_before_execute: bool = True
    tenant_filter_scope: str = "non_lookup"   # non_lookup | all | off
    allow_pii_roles: list[str] = ["pii_viewer", "admin"]
    max_repair_attempts: int = 2


class VerifyCfg(BaseModel):
    """Rule checks after a query runs (pipeline/verify.py); one regeneration when a check fires."""
    enabled: bool = True
    strong_score: float = 1.0             # value matches at or above this count as the question's terms
    max_added_tables: int = 6             # tables added to the schema per alternative source
    name_request_words: list[str] = ["name", "names"]    # the question asks to see names
    probe_values: bool = True             # live, read-only lookup of stored values for empty results
    probe_max_filters: int = 4
    probe_limit: int = 8
    # empty result from tables that hold no rows: look for the question's term in free-text columns
    # of tables that do have data (read-only, one bounded probe per table)
    text_lead_columns: list[str] = ["remark", "remarks", "*_remark", "*_remarks", "comment", "comments",
                                    "*_comment", "note", "notes", "*_notes", "reason", "*_reason",
                                    "details", "*_details"]
    text_lead_max_tables: int = 15
    text_lead_generic_words: list[str] = ["baseline", "visit", "exam", "onexam", "master", "mapping", "map",
                                          "patient", "history", "details", "detail", "record", "records"]


class ConceptsCfg(BaseModel):
    """Concept catalog (catalog/concepts.py). Drafted by build-catalog from metadata only; people
    edit config/concepts.yaml, which overrides the draft by concept name."""
    enabled: bool = True
    generated_path: str = "config/concepts.generated.yaml"
    path: str = "config/concepts.yaml"
    stage_words: list[str] = ["baseline", "visit", "exam", "onexam"]     # record stages in table names
    generic_words: list[str] = ["master", "mapping", "map"]              # ignored when comparing names
    family_min_name_overlap: float = 0.5       # Jaccard of name words (module/stage words removed)
    family_min_column_overlap: float = 0.3     # Jaccard of business columns
    family_min_lookup_overlap: float = 0.6     # or: share most lookup lists (at least 2)
    family_max_size: int = 12
    max_family_tables: int = 8                 # siblings added to a question's tables at most
    relative_words: list[str] = ["family", "relative", "parent", "sibling", "spouse"]
    entity_min_references: int = 10            # tables referenced by this many tables are entities
    attribute_words: dict[str, list[str]] = {
        "name": ["name", "names", "called", "who"],
        "age": ["age", "aged", "old", "year", "years"],
        "place": ["city", "live", "lives", "living", "located", "place", "town", "district", "state"],
        "gender": ["gender", "sex", "male", "female", "men", "women", "man", "woman"],
    }
    attribute_columns: dict[str, list[str]] = {
        "name": ["first_name", "middle_name", "last_name", "full_name"],
        "age": ["age_in_years", "age", "birth_date", "date_of_birth", "dob"],
        "place": ["city", "town", "district", "state", "pincode"],
        "gender": ["gender_id", "gender", "sex"],
    }


class UnderstandCfg(BaseModel):
    """Question understanding (phase 5): the rewrite stage runs for every question and returns
    intent, requested output and database search terms for the user's words."""
    enabled: bool = True
    max_search_terms: int = 8


class FeedbackCfg(BaseModel):
    enabled: bool = True
    max_comment_chars: int = 1000


class ApiCfg(BaseModel):
    # Browser origins allowed to call the API directly (e.g. the frontend's URL when it is not
    # served behind the same gateway). Empty = no CORS headers, same-origin/proxy only.
    cors_origins: list[str] = []
    # Echo the generated SQL to callers (set false to hide SQL from end users).
    expose_sql: bool = True


class AuthCfg(BaseModel):
    """Who the caller is.

    gateway  the main application's gateway authenticates the user and forwards X-User-* headers
             together with the shared X-Gateway-Token (NL2SQL_GATEWAY_TOKEN).
    session  the browser's own login is checked with the main application: the request's cookie /
             Authorization header is sent to session_url (its "who am I" endpoint) and the returned
             user's id, roles, hospital and clinics are used."""
    mode: Literal["gateway", "session"] = "gateway"
    session_url: str = ""                 # e.g. https://<main app api>/auth/me
    forward_headers: list[str] = ["cookie", "authorization"]
    timeout_s: float = 5.0
    cache_seconds: int = 60               # a confirmed login is reused this long (0 = ask every time)
    # main-application role -> chatbot roles (admin, pii_viewer, ...). A role that is not mapped gives
    # no chatbot role (a main-app role named like a chatbot role, e.g. ADMIN, never passes through).
    # Only roles mapped to "admin" may see every clinic.
    role_map: dict[str, list[str]] = {}
    # chatbot roles allowed to ask questions (after role_map); anyone else gets 403. Empty = everyone
    # who is signed in.
    allowed_roles: list[str] = []


class ModelPrice(BaseModel):
    """USD per 1M tokens."""
    input: float
    cached_input: float | None = None     # defaults to input
    cache_write: float | None = None      # defaults to input
    output: float


class ObservabilityCfg(BaseModel):
    log_dir: str = "logs"                 # relative to backend/
    log_level: str = "INFO"
    log_max_mb: int = 10                  # rotate app.log / errors.log at this size
    log_backups: int = 10
    usage_tracking: bool = True           # logs/usage-YYYY-MM.jsonl, one line per question
    log_questions: bool = True            # store question text in usage records
    log_sql: bool = True                  # store generated SQL in usage records (never result rows)
    pricing: dict[str, ModelPrice] = {}   # model name -> price; unknown model -> cost null


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="NL2SQL_", env_nested_delimiter="__", extra="ignore")
    database: DatabaseCfg = Field(default_factory=DatabaseCfg)
    llm: LLMCfg = Field(default_factory=LLMCfg)
    metadata: MetadataCfg = Field(default_factory=MetadataCfg)
    retrieval: RetrievalCfg = Field(default_factory=RetrievalCfg)
    security: SecurityCfg = Field(default_factory=SecurityCfg)
    verify: VerifyCfg = Field(default_factory=VerifyCfg)
    concepts: ConceptsCfg = Field(default_factory=ConceptsCfg)
    understand: UnderstandCfg = Field(default_factory=UnderstandCfg)
    feedback: FeedbackCfg = Field(default_factory=FeedbackCfg)
    api: ApiCfg = Field(default_factory=ApiCfg)
    auth: AuthCfg = Field(default_factory=AuthCfg)
    observability: ObservabilityCfg = Field(default_factory=ObservabilityCfg)

    def path(self, rel: str) -> Path:
        p = Path(rel)
        return p if p.is_absolute() else ROOT / p


def load_env_file() -> None:
    """Load backend/.env (or $NL2SQL_ENV_FILE) into os.environ without overriding real env vars.
    Set NL2SQL_SKIP_DOTENV=1 to disable (the test suite does, to stay hermetic)."""
    if os.environ.get("NL2SQL_SKIP_DOTENV"):
        return
    load_dotenv(os.environ.get("NL2SQL_ENV_FILE", ROOT / ".env"), override=False)


def load_settings(path: str | Path | None = None) -> Settings:
    load_env_file()
    path = Path(path or os.environ.get("NL2SQL_CONFIG", ROOT / "config" / "settings.yaml"))
    data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    # init kwargs < env vars: pydantic-settings gives init kwargs priority, so merge env explicitly
    env = Settings()
    merged = Settings(**(data or {}))
    for section in ("database", "llm", "metadata", "retrieval", "security", "verify", "concepts", "understand", "feedback", "api",
                    "observability"):
        env_section = getattr(env, section)
        default_section = type(env_section)()
        for k, v in env_section.model_dump().items():
            if v != getattr(default_section, k):
                setattr(getattr(merged, section), k, v)
    return merged


@lru_cache
def get_settings() -> Settings:
    return load_settings()
