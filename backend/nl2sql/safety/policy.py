"""Caller identity and data-access scope. Supplied by the API layer from the
authenticated session (never from the user's question)."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class UserContext:
    user_id: str
    roles: frozenset[str] = field(default_factory=frozenset)
    # Tenant scope. None = unrestricted (e.g. platform admin); empty tuple = no access.
    clinic_ids: tuple[int, ...] | None = None
    hospital_ids: tuple[int, ...] | None = None
    denied_tables: frozenset[str] = field(default_factory=frozenset)   # fqn, per role

    def can_see_pii(self, allowed_roles: list[str]) -> bool:
        return bool(self.roles & set(allowed_roles))

    @property
    def scope_key(self) -> str:
        return f"c={self.clinic_ids}|h={self.hospital_ids}|r={sorted(self.roles)}"
