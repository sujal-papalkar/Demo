"""Concept catalog: business meaning that spans several tables, derived from metadata.

Built offline by `build-catalog` into a draft (config/concepts.generated.yaml); people edit
config/concepts.yaml, which overrides the draft by concept name (set `disabled: true` to drop one).
Nothing here names a table or a question: everything comes from names, columns, foreign keys and
lookup labels, with the words to look for in settings (`concepts:`).

  family        the same record kept in several tables, one per module (schema) and/or stage
                (baseline, visit): dwc_baseline_comorbidities, rac_visit_comorbidities, ...
  relative      tables and lists that record a relative's data (family history), so they are not
                mixed with the patient's own records
  attribute     how to read an entity's attribute (patient name, age, city, gender) as one SQL
                snippet; `{a}` stands for the entity's alias, `<value>` for the user's text
"""
from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

import yaml

from ..config import ConceptsCfg
from .models import Catalog, EdgeRole, Sensitivity, Table, TableRole

log = logging.getLogger("nl2sql.concepts")
_WORD = re.compile(r"[a-z0-9]+")
_GENERIC_COLUMNS = {"id", "hospital_id", "clinic_id", "patient_id", "visit_id", "is_active", "created_by",
                    "created_on", "updated_by", "updated_on", "remark", "remarks", "row_number"}


@dataclass
class Concept:
    name: str
    kind: str = ""                              # family | relative | attribute (curated: may be omitted)
    description: str = ""
    synonyms: list[str] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    entity: str = ""                            # attribute: the entity table
    words: list[str] = field(default_factory=list)   # attribute: question words that ask for it
    snippet: str = ""                           # attribute: SQL expression / condition
    notes: str = ""
    disabled: bool = False

    def to_yaml(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v not in ("", [], False)}


def _stem(w: str) -> str:
    return w.rstrip("s")[:6]


class _Names:
    def __init__(self, catalog: Catalog, cfg: ConceptsCfg):
        self.schemas = {t.schema.lower() for t in catalog}
        self.stage = {_stem(w) for w in cfg.stage_words}
        self.generic = {_stem(w) for w in cfg.generic_words}

    def words(self, t: Table) -> set[str]:
        """Name words without module, stage and generic words, roughly stemmed."""
        return {_stem(w) for w in t.name.lower().split("_") if w} - self.schemas - self.stage - self.generic

    def stage_of(self, t: Table) -> str:
        return next((w for w in t.name.lower().split("_") if _stem(w) in self.stage), "")


def _jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def _lookups(t: Table, catalog: Catalog) -> set[str]:
    return {fk.ref_fqn for fk in t.foreign_keys if fk.role == EdgeRole.LOOKUP
            and catalog.tables.get(fk.ref_fqn) is not None}


def _business_columns(t: Table) -> set[str]:
    return {c.name for c in t.columns} - _GENERIC_COLUMNS


# ---------------------------------------------------------------------------- build
def build_families(catalog: Catalog, cfg: ConceptsCfg) -> list[Concept]:
    names = _Names(catalog, cfg)
    tables = [t for t in catalog if t.role in (TableRole.FACT, TableRole.BRIDGE)]
    parent = {t.fqn: t.fqn for t in tables}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    info = {t.fqn: (names.words(t), _business_columns(t), _lookups(t, catalog)) for t in tables}
    for i, a in enumerate(tables):
        wa, ca, la = info[a.fqn]
        for b in tables[i + 1:]:
            wb, cb, lb = info[b.fqn]
            if not (wa & wb):
                continue
            if a.schema == b.schema and names.stage_of(a) == names.stage_of(b):
                continue          # a family is one record per module or stage, not two records
            same_name = _jaccard(wa, wb) >= cfg.family_min_name_overlap
            same_cols = _jaccard(ca, cb) >= cfg.family_min_column_overlap
            same_lists = len(la & lb) >= 2 and _jaccard(la, lb) >= cfg.family_min_lookup_overlap
            if (same_name and same_cols) or same_lists:
                parent[find(a.fqn)] = find(b.fqn)
    groups: dict[str, list[str]] = {}
    for t in tables:
        groups.setdefault(find(t.fqn), []).append(t.fqn)
    out = []
    for members in groups.values():
        if not 2 <= len(members) <= cfg.family_max_size:
            continue
        members.sort()
        common = set.intersection(*(info[m][0] for m in members))
        # the family's name: the full name word of the first member whose stem is shared by all
        first = catalog.tables[members[0]]
        label_words = [w for w in first.name.lower().split("_") if _stem(w) in common] or \
                      [w for w in first.name.lower().split("_") if _stem(w) in info[members[0]][0]]
        name = " ".join(label_words) or first.name
        schemas = sorted({m.split(".")[0] for m in members})
        stages = sorted({names.stage_of(catalog.tables[m]) for m in members} - {""})
        scope = ([f"modules: {', '.join(schemas)}"] if len(schemas) > 1 else []) + \
                ([f"stages: {', '.join(stages)}"] if stages else [])
        out.append(Concept(
            name=name, kind="family",
            description=f"the same {name} record is kept in {len(members)} tables"
                        + (f" ({'; '.join(scope)})" if scope else ""),
            synonyms=sorted({name} | {w for w in label_words}),
            sources=members))
    return sorted(out, key=lambda c: c.name)


def _norm_label(v: str) -> str:
    v = re.sub(r"\([^)]*\)", " ", v.lower())
    return " ".join(_WORD.findall(v))


def build_relative_lists(catalog: Catalog, cfg: ConceptsCfg) -> list[Concept]:
    """Tables and lookup lists that record a relative's data (family history), named like
    family_disease_type_master. They often hold the same terms as the patient's own lists, so the
    model is told which is which. (Label overlap between lists was tried and is too noisy here; the
    per-question value matches and the other_sources check cover shared terms.)"""
    rel = set(cfg.relative_words)
    by_name = {t.name.lower(): t for t in catalog if t.role == TableRole.LOOKUP}
    mirrors: dict[str, Table] = {}             # relative list -> the patient's own list it mirrors
    for name, t in by_name.items():
        words = name.split("_")
        if set(words) & rel:
            own = by_name.get("_".join(w for w in words if w not in rel))
            if own is not None:
                mirrors[t.fqn] = own
    out = []
    for fqn, own in sorted(mirrors.items()):
        out.append(Concept(name=f"relative: {fqn.split('.')[-1]}", kind="relative", sources=[fqn],
                           description="a relative's version of a patient list",
                           notes=(f"{fqn} is the relatives' (family history) version of {own.fqn}: use it "
                                  f"only when the question asks about family or relatives.")))
    for t in catalog:
        if t.role in (TableRole.LOOKUP, TableRole.SYSTEM) or not (set(t.name.lower().split("_")) & rel):
            continue
        if any(fk.ref_fqn in mirrors for fk in t.foreign_keys):
            out.append(Concept(name=f"relative: {t.name}", kind="relative", sources=[t.fqn],
                               description="records relatives' history",
                               notes=(f"{t.fqn} records relatives' conditions (family history), not the "
                                      f"patient's own: use it only when the question asks about family or "
                                      f"relatives.")))
    return out


def _entities(catalog: Catalog, cfg: ConceptsCfg) -> list[Table]:
    refs: dict[str, int] = {}
    for t, fk in catalog.all_foreign_keys():
        if fk.role == EdgeRole.ENTITY and fk.ref_fqn != t.fqn:
            refs[fk.ref_fqn] = refs.get(fk.ref_fqn, 0) + 1
    return [catalog.tables[f] for f, n in sorted(refs.items(), key=lambda x: -x[1])
            if n >= cfg.entity_min_references and f in catalog.tables
            and catalog.tables[f].role in (TableRole.FACT, TableRole.HUB)]


def build_attributes(catalog: Catalog, cfg: ConceptsCfg) -> list[Concept]:
    out = []
    for e in _entities(catalog, cfg):
        ent = e.name.lower().replace("_master", "")
        cols = set(e.column_names)
        pk = (e.primary_key or ["id"])[0]
        for attr, candidates in cfg.attribute_columns.items():
            words = cfg.attribute_words.get(attr, [attr])
            have = [c for c in candidates if c in cols]
            snippet, sources, notes = "", [e.fqn], ""
            if attr == "name" and have:
                snippet = (f"CONCAT_WS(' ', {', '.join('{a}.' + c for c in have)})" if len(have) > 1
                           else "{a}." + have[0])
                notes = "match a typed name with ILIKE '%<value>%' against this and against each part"
            elif attr == "age" and have:
                num = [c for c in have if not ("birth" in c or c == "dob")]
                dob = [c for c in have if "birth" in c or c == "dob"]
                parts = (["{a}." + num[0]] if num else []) + \
                        ([f"CAST(DATE_PART('year', AGE({{a}}.{dob[0]})) AS INT)"] if dob else [])
                snippet = f"COALESCE({', '.join(parts)})" if len(parts) > 1 else parts[0]
            elif attr == "gender" and have:
                c = have[0]
                fk = next((fk for fk in e.foreign_keys if fk.columns == [c]), None)
                lk = catalog.tables.get(fk.ref_fqn) if fk else None
                if lk is not None and lk.label_column:
                    snippet = f"(SELECT g.{lk.label_column} FROM {lk.fqn} g WHERE g.{fk.ref_columns[0]} = {{a}}.{c})"
                    sources.append(lk.fqn)
                else:
                    snippet = "{a}." + c
            elif attr == "place":
                if have:
                    snippet = f"TRIM({{a}}.{have[0]}) ILIKE '%<value>%'"
                else:      # a child table of the entity that holds the place (e.g. an address table)
                    child = _place_child(catalog, e, candidates)
                    if child:
                        t, fkcol, col = child
                        active = " AND c.is_active = true" if "is_active" in t.column_names else ""
                        snippet = (f"EXISTS (SELECT 1 FROM {t.fqn} c WHERE c.{fkcol} = {{a}}.{pk}{active} "
                                   f"AND TRIM(c.{col}) ILIKE '%<value>%')")
                        sources.append(t.fqn)
                        notes = f"{e.fqn} has no {col} column; it is kept in {t.fqn}"
            if snippet:
                out.append(Concept(name=f"{ent}.{attr}", kind="attribute", entity=e.fqn, words=list(words),
                                   snippet=snippet, sources=sources, notes=notes,
                                   description=f"{attr} of a {ent.replace('_', ' ')}"))
    return out


def _place_child(catalog: Catalog, e: Table, candidates: list[str]):
    best = None
    for t, fk in catalog.all_foreign_keys():
        if fk.ref_fqn != e.fqn or len(fk.columns) != 1 or t.role == TableRole.SYSTEM:
            continue
        for col in candidates:
            if col in t.column_names:
                # prefer the table whose name says it is about places (fewest other columns)
                score = (candidates.index(col), len(t.columns))
                if best is None or score < best[0]:
                    best = (score, (t, fk.columns[0], col))
                break
    return best[1] if best else None


def build_concepts(catalog: Catalog, cfg: ConceptsCfg) -> list[Concept]:
    return build_families(catalog, cfg) + build_relative_lists(catalog, cfg) + build_attributes(catalog, cfg)


def save_generated(concepts: list[Concept], path: str | Path) -> None:
    header = ("# DRAFT concept catalog, written by `python -m nl2sql build-catalog` from metadata.\n"
              "# Do not edit: copy a concept into config/concepts.yaml (same name) to change it, or add\n"
              "# `disabled: true` there to drop it. concepts.yaml also takes new concepts.\n")
    Path(path).write_text(header + yaml.safe_dump([c.to_yaml() for c in concepts], sort_keys=False,
                                                  allow_unicode=True, width=110), encoding="utf-8")


def load_concepts(generated: str | Path, curated: str | Path) -> list[Concept]:
    def read(p):
        p = Path(p)
        if not p.exists():
            return []
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or []
        fields = set(Concept.__dataclass_fields__)
        return [Concept(**{k: v for k, v in r.items() if k in fields}) for r in raw if r.get("name")]
    merged = {c.name: c for c in read(generated)}
    for c in read(curated):
        if c.name in merged and not c.kind:
            c.kind = merged[c.name].kind
        merged[c.name] = c
    return [c for c in merged.values() if not c.disabled]


# ---------------------------------------------------------------------------- runtime
class ConceptStore:
    """Concepts at question time: which apply, which tables they add, and the CONCEPTS text."""

    def __init__(self, concepts: list[Concept], catalog: Catalog, cfg: ConceptsCfg, tokenize=None):
        from ..retrieval.text import tokenize as _tok
        self.tok = tokenize or _tok
        self.cfg = cfg
        self.catalog = catalog
        self.concepts = [c for c in concepts if all(s in catalog.tables for s in c.sources)]
        self.family_of: dict[str, Concept] = {}
        for c in self.concepts:
            if c.kind == "family":
                for s in c.sources:
                    self.family_of.setdefault(s, c)
        self.relative_of: dict[str, Concept] = {c.sources[0]: c for c in self.concepts
                                                if c.kind == "relative" and c.sources}
        self.schemas = {t.schema.lower() for t in catalog}
        self.stages = [w.lower() for w in cfg.stage_words]

    def __len__(self):
        return len(self.concepts)

    # ------------------------------------------------------------ scope named by the question
    def _scope(self, question: str) -> tuple[set[str], set[str]]:
        words = set(_WORD.findall(question.lower()))
        stems = {w.rstrip("s") for w in words}
        return ({s for s in self.schemas if s in words},
                {st for st in self.stages if st in words or st in stems})

    def _in_scope(self, fqn: str, schemas: set[str], stages: set[str]) -> bool:
        if schemas and fqn.split(".")[0] not in schemas:
            return False
        if stages:
            name_words = fqn.split(".")[-1].lower().split("_")
            own = {w for w in name_words if w in self.stages}
            if own and not own & stages:
                return False
        return True

    def matched(self, question: str) -> list[Concept]:
        """Families named by the question (all words of a synonym present)."""
        q = set(self.tok(question))
        out = []
        for c in self.concepts:
            if c.kind != "family":
                continue
            for syn in [c.name] + c.synonyms:
                w = set(self.tok(syn))
                if w and w <= q:
                    out.append(c)
                    break
        return out

    def typed_text_columns(self) -> set[tuple[str, str]]:
        """(table, column) pairs that hold text people type (names, places): every attribute whose
        snippet or notes say to match the user's text with ILIKE. Derived from the concepts, not listed."""
        if getattr(self, "_typed", None) is None:
            out: set[tuple[str, str]] = set()
            for c in self.concepts:
                if c.kind != "attribute" or "ILIKE" not in (c.snippet + " " + c.notes):
                    continue
                cols = [(c.entity, m) for m in re.findall(r"\{a\}\.(\w+)", c.snippet)]
                for fqn, alias in re.findall(r"FROM\s+([\w.]+)\s+(\w+)\s+WHERE", c.snippet, flags=re.I):
                    cols += [(fqn, m) for m in re.findall(rf"(?:TRIM|LOWER|UPPER)\(\s*{alias}\.(\w+)", c.snippet)]
                for fqn, col in cols:
                    t = self.catalog.tables.get(fqn)
                    column = t.column(col) if t else None
                    if column is not None and column.is_textual and not column.pk:
                        out.add((fqn, col))
            self._typed = out
        return self._typed

    def attributes(self, question: str, tables: list[str] | None) -> list[Concept]:
        """Attributes the question asks about; tables=None looks at every entity."""
        q = set(_WORD.findall(question.lower())) | set(self.tok(question))
        return [c for c in self.concepts if c.kind == "attribute" and (tables is None or c.entity in tables)
                and ((set(self.tok(" ".join(c.words))) | set(c.words)) & q)]

    def _personal(self, c: Concept, text: str) -> bool:
        """Does this snippet text read a personal-data column of the concept's tables?"""
        for fqn in c.sources:
            t = self.catalog.tables.get(fqn)
            for col in (t.columns if t else []):
                if col.sensitivity != Sensitivity.NONE and re.search(rf"\.{re.escape(col.name)}\b", text):
                    return True
        return False

    def without_pii(self, c: Concept) -> str | None:
        """The snippet for users who may not see personal data: unchanged when it reads none;
        for COALESCE(a, b, ...) the parts that read none; None when nothing is left."""
        if not self._personal(c, c.snippet):
            return c.snippet
        m = re.fullmatch(r"COALESCE\((.*)\)", c.snippet.strip(), flags=re.S)
        if not m:
            return None
        parts, depth, cur = [], 0, ""
        for ch in m.group(1):
            if ch == "," and depth == 0:
                parts.append(cur.strip()); cur = ""
                continue
            depth += (ch == "(") - (ch == ")")
            cur += ch
        parts.append(cur.strip())
        keep = [x for x in parts if x and not self._personal(c, x)]
        return None if not keep else keep[0] if len(keep) == 1 else f"COALESCE({', '.join(keep)})"

    def expand(self, selected: list[str], question: str) -> list[str]:
        """Add the siblings of every selected table that belongs to a family, limited to the modules
        and stages the question names; and the tables that hold an asked-for attribute."""
        schemas, stages = self._scope(question)
        out = list(dict.fromkeys(selected))
        added = 0
        for fqn in list(out):
            fam = self.family_of.get(fqn)
            if not fam:
                continue
            for s in fam.sources:
                if s not in out and self._in_scope(s, schemas, stages) and added < self.cfg.max_family_tables:
                    out.append(s)
                    added += 1
        # nothing found for the question's words (e.g. "how old is <name>"): the entity whose
        # attribute is asked for is the only lead
        for c in self.attributes(question, out if out else None):
            for s in c.sources:
                if s not in out:
                    out.append(s)
        return out

    def render(self, tables: list[str], question: str, value_lookups: list[str] = ()) -> str:
        shown = set(tables)
        schemas, stages = self._scope(question)
        lines = []
        done = set()
        for fqn in tables:
            fam = self.family_of.get(fqn)
            if fam and fam.name not in done:
                done.add(fam.name)
                here = [s for s in fam.sources if s in shown]
                if len(here) > 1:
                    scope = (" The question names " + ", ".join(sorted(schemas | stages)) + ": stay within it."
                             if schemas or stages else
                             " Search all of them (UNION) unless the question names a module or stage.")
                    lines.append(f"- {fam.name}: {fam.description}; in the schema: {', '.join(here)}.{scope}")
        for fqn in dict.fromkeys(list(value_lookups) + list(tables)):
            rc = self.relative_of.get(fqn)
            if rc and rc.name not in done:
                done.add(rc.name)
                lines.append(f"- {rc.notes}")
        for c in self.attributes(question, tables):
            alias = "p"
            text = c.snippet.replace("{a}", alias)
            line = f"- {c.name} ({alias} = {c.entity}): {text}" + (f"  -- {c.notes}" if c.notes else "")
            safe = self.without_pii(c)
            if safe is None:
                line += "  [personal data: a user who may NOT see PII may filter with it but not return it]"
            elif safe != c.snippet:
                line += f"  [to RETURN it for a user who may NOT see PII use: {safe.replace('{a}', alias)}]"
            lines.append(line)
        if not lines:
            return ""
        return "CONCEPTS (defined from the data model; use them when they apply):\n" + "\n".join(lines)

    def validate(self, validator, user) -> list[str]:
        """Check attribute snippets against the schema with the SQL validator; drop broken ones."""
        bad = []
        for c in list(self.concepts):
            if c.kind != "attribute":
                continue
            expr = c.snippet.replace("{a}", "p").replace("<value>", "x")
            sql = (f"SELECT 1 FROM {c.entity} p WHERE {expr}" if "ILIKE" in expr or expr.startswith("EXISTS")
                   else f"SELECT {expr} AS v FROM {c.entity} p")
            try:
                validator.validate(sql, user, max_rows=1)
            except Exception as e:
                bad.append(f"{c.name}: {getattr(e, 'message', e)}")
                self.concepts.remove(c)
        return bad
