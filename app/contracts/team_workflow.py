"""Restricted, content-addressed team scheduling decisions; never executable code."""
from __future__ import annotations

from hashlib import sha256
import json
from typing import Iterable, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.contracts.team import Role


_ROLES = ("finance", "documents", "risk")


class TeamWorkflow(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    schema_version: int = Field(default=1, ge=1, le=1)
    research_dependencies: dict[Role, list[Role]] = Field(default_factory=dict)
    peer_review: Literal["always", "on_gaps"] = "always"
    peer_rounds: int = Field(default=1, ge=0, le=2)
    final_repair_rounds: int = Field(default=0, ge=0, le=2)

    @model_validator(mode="after")
    def validate_graph(self):
        for role, dependencies in self.research_dependencies.items():
            if role in dependencies:
                raise ValueError("Research dependencies cannot include their own role")
            if len(dependencies) != len(set(dependencies)):
                raise ValueError("Research dependencies must be distinct")
        self.layers(_ROLES)
        # Dependency order and empty entries do not change execution or identity.
        graph = {role: sorted(dependencies) for role, dependencies in
                 sorted(self.research_dependencies.items()) if dependencies}
        object.__setattr__(self, "research_dependencies", graph)
        return self

    def layers(self, roles: Iterable[str]) -> list[list[str]]:
        """Topological groups, retaining caller order and only scheduled roles."""
        remaining = list(roles)
        if any(role not in _ROLES for role in remaining) or len(set(remaining)) != len(remaining):
            raise ValueError("Scheduled roles must be distinct known specialists")
        groups = []
        while remaining:
            pending = set(remaining)
            ready = [role for role in remaining
                     if not pending.intersection(self.research_dependencies.get(role, ()))]
            if not ready:
                raise ValueError("Research dependencies must be acyclic")
            groups.append(ready)
            remaining = [role for role in remaining if role not in ready]
        return groups

    def canonical_json(self) -> str:
        """Stable complete manifest used by the registry and content identity."""
        return json.dumps(self.model_dump(mode="json"), sort_keys=True,
                          separators=(",", ":"), ensure_ascii=False)

    @property
    def version(self) -> str:
        return sha256(self.canonical_json().encode("utf-8")).hexdigest()
