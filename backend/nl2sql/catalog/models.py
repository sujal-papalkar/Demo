"""Schema catalog data model.

The catalog is the single source of truth the rest of the system reads. It is
built from a live database (preferred) or from a pgAdmin ERD export, then
enriched with derived metadata (table roles, edge roles, implicit references,
sensitivity tags, value samples). Nothing downstream hardcodes table names.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Iterable


class TableRole(str, Enum):
    FACT = "fact"          # transactional / clinical records
    LOOKUP = "lookup"      # *_master style reference data with a label column
    BRIDGE = "bridge"      # mapping tables (mostly FKs)
    HUB = "hub"            # entity referenced by a large share of tables (tenant, user)
    SYSTEM = "system"      # audit, migrations, queues - never exposed


class EdgeRole(str, Enum):
    ENTITY = "entity"      # meaningful business relationship (visit -> patient)
    LOOKUP = "lookup"      # fact -> reference label
    TENANT = "tenant"      # hospital_id / clinic_id style scoping columns
    AUDIT = "audit"        # created_by / updated_by
    SELF = "self"


class Sensitivity(str, Enum):
    NONE = "none"
    PII = "pii"            # masked unless the caller may see PII
    SECRET = "secret"      # never selectable (passwords, tokens)


@dataclass
class Column:
    name: str
    type: str
    nullable: bool = True
    pk: bool = False
    default: str | None = None
    comment: str | None = None
    # derived
    is_array: bool = False
    sensitivity: Sensitivity = Sensitivity.NONE
    sample_values: list[str] = field(default_factory=list)
    n_distinct: float | None = None
    null_frac: float | None = None

    @property
    def is_temporal(self) -> bool:
        t = self.type.lower()
        return t.startswith(("date", "timestamp", "time"))

    @property
    def is_numeric(self) -> bool:
        t = self.type.lower().rstrip("[]")
        return t.startswith(("int", "smallint", "bigint", "numeric", "decimal", "real", "double", "serial", "bigserial"))

    @property
    def is_textual(self) -> bool:
        t = self.type.lower()
        return t.startswith(("character", "varchar", "text", "char")) and not self.is_array


@dataclass
class ForeignKey:
    columns: list[str]
    ref_schema: str
    ref_table: str
    ref_columns: list[str]
    name: str | None = None
    # derived
    inferred: bool = False          # not a declared constraint (name / array convention)
    is_array: bool = False          # local column is an array of ids -> use = ANY()
    role: EdgeRole = EdgeRole.ENTITY
    confidence: float = 1.0

    @property
    def ref_fqn(self) -> str:
        return f"{self.ref_schema}.{self.ref_table}"


@dataclass
class Table:
    schema: str
    name: str
    columns: list[Column]
    primary_key: list[str] = field(default_factory=list)
    foreign_keys: list[ForeignKey] = field(default_factory=list)
    unique: list[list[str]] = field(default_factory=list)
    comment: str | None = None
    kind: str = "table"             # table | view | matview
    row_estimate: int | None = None
    rows_counted: bool = False       # row_estimate is an exact count (build-catalog counted it)
    # derived
    role: TableRole = TableRole.FACT
    label_column: str | None = None  # human readable column for lookups
    description: str | None = None   # generated or curated
    synonyms: list[str] = field(default_factory=list)

    @property
    def fqn(self) -> str:
        return f"{self.schema}.{self.name}"

    @property
    def is_empty(self) -> bool:
        """Known to hold no rows (counted at build-catalog time), not merely without statistics."""
        return self.rows_counted and self.row_estimate == 0

    def column(self, name: str) -> Column | None:
        for c in self.columns:
            if c.name == name:
                return c
        return None

    @property
    def column_names(self) -> list[str]:
        return [c.name for c in self.columns]


@dataclass
class Catalog:
    tables: dict[str, Table]                 # keyed by fqn
    source: str = "unknown"
    version: str = ""
    schema_signature: str = ""               # live schema when built (store.schema_signature)

    # ------------------------------------------------------------------ access
    def get(self, fqn: str) -> Table | None:
        return self.tables.get(fqn)

    def resolve(self, name: str, default_schemas: Iterable[str] = ("public",)) -> Table | None:
        """Resolve `schema.table` or a bare table name (unique match or search path)."""
        name = name.strip('"').lower()
        if "." in name:
            return self.tables.get(name)
        for s in default_schemas:
            t = self.tables.get(f"{s}.{name}")
            if t:
                return t
        matches = [t for t in self.tables.values() if t.name == name]
        return matches[0] if len(matches) == 1 else None

    def __iter__(self):
        return iter(self.tables.values())

    def __len__(self) -> int:
        return len(self.tables)

    def all_foreign_keys(self) -> Iterable[tuple[Table, ForeignKey]]:
        for t in self.tables.values():
            for fk in t.foreign_keys:
                yield t, fk

    # ------------------------------------------------------------ persistence
    def fingerprint(self) -> str:
        h = hashlib.sha256()
        for fqn in sorted(self.tables):
            t = self.tables[fqn]
            h.update(fqn.encode())
            for c in t.columns:
                h.update(f"{c.name}:{c.type}".encode())
            for fk in t.foreign_keys:
                h.update(f"{fk.columns}->{fk.ref_fqn}{fk.ref_columns}".encode())
        return h.hexdigest()[:16]

    def to_json(self) -> str:
        return json.dumps(
            {"source": self.source, "version": self.version or self.fingerprint(),
             "schema_signature": self.schema_signature,
             "tables": [asdict(t) for t in self.tables.values()]},
            default=lambda o: o.value if isinstance(o, Enum) else str(o), indent=1)

    @classmethod
    def from_json(cls, text: str) -> "Catalog":
        raw = json.loads(text)
        tables = {}
        for t in raw["tables"]:
            cols = [Column(**{**c, "sensitivity": Sensitivity(c.get("sensitivity", "none"))}) for c in t["columns"]]
            fks = [ForeignKey(**{**f, "role": EdgeRole(f.get("role", "entity"))}) for f in t["foreign_keys"]]
            tbl = Table(**{**t, "columns": cols, "foreign_keys": fks, "role": TableRole(t.get("role", "fact"))})
            tables[tbl.fqn] = tbl
        return cls(tables=tables, source=raw.get("source", "json"), version=raw.get("version", ""),
                   schema_signature=raw.get("schema_signature", ""))
