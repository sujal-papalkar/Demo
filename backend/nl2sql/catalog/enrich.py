"""Metadata enrichment: derive everything the retriever, generator and guards need
from structure alone (no hardcoded table names).

Steps (order matters):
 1. system tables / excluded schemas          -> TableRole.SYSTEM
 2. column sensitivity (secret / pii)         -> Sensitivity
 3. lookup + label detection                  -> TableRole.LOOKUP, label_column
 4. edge roles from usage statistics          -> EdgeRole.TENANT / AUDIT / LOOKUP / ENTITY / SELF
 5. hubs (targets of tenant / audit edges)    -> TableRole.HUB
 6. implicit references (`x_id`, `x_id int[]`) -> inferred ForeignKey(is_array=...)
 7. bridge detection, descriptions, curated overlay
"""
from __future__ import annotations

import fnmatch
from collections import Counter, defaultdict
from pathlib import Path

import yaml

from ..config import MetadataCfg
from ..retrieval.text import Glossary, split_identifier, stem
from .models import Catalog, EdgeRole, ForeignKey, Sensitivity, Table, TableRole

_BOOKKEEPING = {"id", "is_active", "is_deleted", "created_on", "updated_on", "created_at", "updated_at",
                "row_number", "remark", "remarks"}


def _match(name: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(name.lower(), p.lower()) for p in patterns)


def enrich(catalog: Catalog, cfg: MetadataCfg, glossary: Glossary | None = None,
           overlay_path: str | Path | None = None) -> Catalog:
    glossary = glossary or Glossary()
    tables = list(catalog)
    n_tables = max(1, len(tables))

    # 1. system tables
    for t in tables:
        if t.schema in cfg.excluded_schemas or _match(t.name, cfg.system_table_patterns):
            t.role = TableRole.SYSTEM

    # 2. sensitivity
    for t in tables:
        for c in t.columns:
            if _match(c.name, cfg.secret_column_patterns):
                c.sensitivity = Sensitivity.SECRET
            elif _match(c.name, cfg.pii_column_patterns):
                c.sensitivity = Sensitivity.PII

    # 4a. edge statistics: how many distinct tables use FK column X -> target T
    usage: Counter[tuple[str, str]] = Counter()
    for t, fk in catalog.all_foreign_keys():
        if len(fk.columns) == 1:
            usage[(fk.columns[0], fk.ref_fqn)] += 1
    tenant_pairs = {k for k, n in usage.items() if n / n_tables >= cfg.tenant_min_share}
    tenant_columns = {col for col, _ in tenant_pairs}
    audit_targets = set()
    for t, fk in catalog.all_foreign_keys():
        if len(fk.columns) == 1 and _match(fk.columns[0], cfg.audit_column_patterns):
            audit_targets.add(fk.ref_fqn)

    # 3. lookup + label detection
    noise = _BOOKKEEPING | set(cfg.audit_column_patterns) | tenant_columns
    indegree: Counter[str] = Counter()
    for t, fk in catalog.all_foreign_keys():
        if not (len(fk.columns) == 1 and (fk.columns[0] in tenant_columns
                                          or _match(fk.columns[0], cfg.audit_column_patterns))):
            indegree[fk.ref_fqn] += 1
    entity_targets = {fqn for fqn, n in indegree.items() if n / n_tables >= 0.1}
    for t in tables:
        if t.role == TableRole.SYSTEM:
            continue
        content = [c for c in t.columns if c.name not in noise and not c.pk]
        fk_cols = {c for fk in t.foreign_keys for c in fk.columns}
        non_fk_content = [c for c in content if c.name not in fk_cols]
        label = _pick_label(t, non_fk_content, cfg)
        has_suffix = any(t.name.endswith(s) for s in cfg.lookup_name_suffixes)
        owns_entity = any(fk.ref_fqn in entity_targets for fk in t.foreign_keys
                          if fk.columns[0] in fk_cols - noise)
        if label and not owns_entity and t.fqn not in entity_targets \
                and (len(non_fk_content) <= cfg.lookup_max_content_columns or has_suffix) \
                and len(content) <= cfg.lookup_max_content_columns + 3:
            t.role = TableRole.LOOKUP
        if label:
            t.label_column = label

    # 5. hubs: tenant targets + audit targets
    for col, target in tenant_pairs:
        if catalog.get(target):
            catalog.tables[target].role = TableRole.HUB
    for target in audit_targets:
        if catalog.get(target) and catalog.tables[target].role != TableRole.SYSTEM:
            catalog.tables[target].role = TableRole.HUB

    # 6. implicit references
    _infer_implicit_fks(catalog, cfg)

    # 4b. edge roles
    for t, fk in catalog.all_foreign_keys():
        col = fk.columns[0] if len(fk.columns) == 1 else ""
        target = catalog.tables[fk.ref_fqn]
        if fk.ref_fqn == t.fqn:
            fk.role = EdgeRole.SELF
        elif _match(col, cfg.audit_column_patterns):
            fk.role = EdgeRole.AUDIT
        elif (col, fk.ref_fqn) in tenant_pairs:
            fk.role = EdgeRole.TENANT
        elif target.role == TableRole.LOOKUP:
            fk.role = EdgeRole.LOOKUP
        else:
            fk.role = EdgeRole.ENTITY

    # 7. bridges: pure many-to-many mapping tables (two+ non-lookup targets, no own content)
    for t in tables:
        if t.role != TableRole.FACT:
            continue
        ent = [fk for fk in t.foreign_keys if fk.role == EdgeRole.ENTITY]
        content = [c for c in t.columns if c.name not in noise and not c.pk
                   and c.name not in {x for fk in t.foreign_keys for x in fk.columns}]
        if len(ent) >= 2 and not content:
            t.role = TableRole.BRIDGE

    _describe(catalog, glossary)
    if overlay_path:
        apply_overlay(catalog, overlay_path)
    catalog.version = catalog.fingerprint()
    return catalog


def _pick_label(t: Table, content, cfg: MetadataCfg) -> str | None:
    """Human-readable column: configured names, then *_name/_label/_title/value, then the
    only text column. Purely structural, works for `severity_name`, `site_name`, `value`."""
    textual = [c for c in content if c.is_textual and c.sensitivity == Sensitivity.NONE]
    for cand in cfg.label_column_candidates:
        for c in textual:
            if c.name == cand:
                return c.name
    for c in textual:
        if c.name.endswith(("_name", "_label", "_title")) or c.name == "value":
            return c.name
    return textual[0].name if len(textual) == 1 else None


def _infer_implicit_fks(catalog: Catalog, cfg: MetadataCfg) -> None:
    """`marital_status_id` -> marital_status_master; `adr_id int[]` -> adr_master (array ref).

    Accepts a match only when it is unique and the target name adds at most
    `implicit_fk_max_extra_tokens` tokens beyond the column stem. Ambiguous stems
    (e.g. `complications_id` with several *complication* tables) are left alone.
    """
    targets = [t for t in catalog if t.role != TableRole.SYSTEM and len(t.primary_key) == 1]
    suffix_tokens = {s.strip("_") for s in cfg.lookup_name_suffixes}
    index = []
    for t in targets:
        toks = [stem(x) for x in split_identifier(t.name)]
        core = [x for x in toks if x not in suffix_tokens]
        index.append((t, set(core), set(toks)))
    for t in catalog:
        if t.role == TableRole.SYSTEM:
            continue
        declared = {c for fk in t.foreign_keys for c in fk.columns}
        for c in t.columns:
            if c.pk or c.name in declared or not (c.is_numeric or c.is_array):
                continue
            base = None
            for suf in ("_ids", "_id"):
                if c.name.endswith(suf):
                    base = c.name[: -len(suf)]
            if not base:
                continue
            stem_toks = {stem(x) for x in split_identifier(base)}
            best, best_extra, tie = None, (99, 0), False
            for target, core, raw in index:
                # every word of the column's name must be in the table's name ("type" counts too:
                # disease_type_ids -> disease_type_master)
                if target.fqn == t.fqn:
                    continue
                extra = len(core - stem_toks)
                if not (stem_toks <= core or (stem_toks <= raw and extra == 0)):
                    continue
                pref = 0 if target.role == TableRole.LOOKUP else 1
                # an exact match breaks a tie by the fewest filler words (symptom_ids -> symptom_master,
                # not symptom_type_master); looser matches stay ambiguous and are left alone
                score = (extra * 2 + pref, len(raw ^ stem_toks) if extra == 0 else 0)
                if score < best_extra:
                    best, best_extra, tie = target, score, False
                elif score == best_extra:
                    tie = True
            if best and not tie and best_extra[0] // 2 <= cfg.implicit_fk_max_extra_tokens:
                t.foreign_keys.append(ForeignKey(
                    columns=[c.name], ref_schema=best.schema, ref_table=best.name,
                    ref_columns=list(best.primary_key), name=f"inferred:{c.name}",
                    inferred=True, is_array=c.is_array,
                    confidence=round(1.0 / (1 + best_extra[0]), 2)))


def _describe(catalog: Catalog, glossary: Glossary) -> None:
    """Deterministic descriptions from structure; curated overlay can replace them."""
    inbound: dict[str, list[str]] = defaultdict(list)
    for t, fk in catalog.all_foreign_keys():
        if fk.role in (EdgeRole.ENTITY, EdgeRole.LOOKUP):
            inbound[fk.ref_fqn].append(t.name)
    for t in catalog:
        if t.description and not t.description.startswith("[auto]"):
            continue
        human = glossary.humanize(t.name)
        parts = [f"[auto] {human}"]
        if t.comment:
            parts.append(t.comment)
        if t.role == TableRole.LOOKUP:
            parts.append(f"reference list; label column '{t.label_column}'")
        links = sorted({glossary.humanize(fk.ref_table) for fk in t.foreign_keys
                        if fk.role in (EdgeRole.ENTITY,)})
        if links:
            parts.append("belongs to " + ", ".join(links[:6]))
        lookups = sorted({glossary.humanize(fk.ref_table) for fk in t.foreign_keys
                          if fk.role == EdgeRole.LOOKUP})
        if lookups:
            parts.append("coded with " + ", ".join(lookups[:8]))
        t.description = "; ".join(parts)


def apply_overlay(catalog: Catalog, path: str | Path) -> None:
    """Merge curated metadata (YAML) - descriptions, synonyms, column comments, role fixes.

    tables:
      rac.rac_visit_master:
        description: "One row per patient visit ..."
        synonyms: [visit, consultation, encounter]
        role: fact
        columns: {visit_type: "Baseline or follow-up"}
    """
    p = Path(path)
    if not p.exists():
        return
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    for fqn, spec in (data.get("tables") or {}).items():
        t = catalog.get(fqn)
        if not t or not spec:
            continue
        if spec.get("description"):
            t.description = spec["description"]
        t.synonyms = list(dict.fromkeys(t.synonyms + list(spec.get("synonyms") or [])))
        if spec.get("role"):
            t.role = TableRole(spec["role"])
        if spec.get("label_column"):
            t.label_column = spec["label_column"]
        for col, comment in (spec.get("columns") or {}).items():
            c = t.column(col)
            if c:
                c.comment = comment
    for spec in data.get("relationships") or []:
        # curated extra joins, e.g. a jsonb id list or a relationship without a constraint
        t = catalog.get(spec["from"])
        exists = t is not None and any(fk.columns == [spec["column"]] and fk.ref_fqn == spec["to"]
                                       for fk in t.foreign_keys)
        if t and catalog.get(spec["to"]) and not exists:
            schema, name = spec["to"].split(".", 1)
            t.foreign_keys.append(ForeignKey(
                columns=[spec["column"]], ref_schema=schema, ref_table=name,
                ref_columns=[spec.get("ref_column", "id")], name="overlay", inferred=True,
                is_array=bool(spec.get("array")), role=EdgeRole(spec.get("role", "entity"))))
