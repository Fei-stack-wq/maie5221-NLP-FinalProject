"""JSONL adapter for the isolated approved-role-memory contract.

This keeps the existing ``Roles`` approval workflow and ``knowledge.jsonl``
format intact.  It is only a thin read/write view of the approved records,
which makes it the reference implementation used when comparing or switching
to another backend.
"""
from __future__ import annotations

import re
import uuid
from typing import Any, Mapping

from .roles import Roles


_ROLE_SCOPE = re.compile(r"group:[A-Za-z0-9_-]{1,90}")


def _validate_entry(role: str, entry: Mapping[str, Any]) -> tuple[str, str, str, str]:
    if not isinstance(entry, Mapping):
        raise ValueError("Knowledge entry must be a mapping")
    identity = entry.get("id")
    if identity is None:
        identity = uuid.uuid4().hex
    if not isinstance(identity, str) or not identity.strip():
        raise ValueError("Knowledge entry id must be a non-empty string")
    text = entry.get("text")
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 12000:
        raise ValueError("Knowledge text must contain 1–12000 characters")
    scope = entry.get("scope", "general")
    if scope != "general" and not (isinstance(scope, str) and _ROLE_SCOPE.fullmatch(scope)):
        raise ValueError("Invalid knowledge scope")
    kind = entry.get("kind", "memory")
    if kind not in ("memory", "skill"):
        raise ValueError("Unknown knowledge type")
    if entry.get("status", "approved") != "approved":
        raise ValueError("Only approved knowledge can be stored")
    return identity, text, scope, kind


class JsonlRoleMemoryStore:
    """Reference backend backed by the existing role knowledge journal."""

    def __init__(self, root: str):
        self.roles = Roles(root)

    def entries(self, role: str, *, group: str | None = None) -> list[dict[str, Any]]:
        rows = (self.roles.entries(role, group=group)
                if group is not None else self.roles.entries(role))
        return [row for row in rows if row.get("status") == "approved"]

    def recall(
        self,
        role: str,
        query: str = "",
        *,
        group: str | None = None,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        try:
            limit = int(limit)
        except (TypeError, ValueError) as exc:
            raise ValueError("limit must be an integer") from exc
        if limit <= 0:
            return []
        rows = self.entries(role, group=group)
        needle = "" if query is None else str(query).casefold()
        if needle:
            rows = [row for row in rows if needle in row.get("text", "").casefold()]
        return rows[-limit:]

    def remember(self, role: str, entry: Mapping[str, Any]) -> dict[str, Any]:
        self.roles.path(role)
        identity, text, scope, kind = _validate_entry(role, entry)
        versions = [row for row in self.roles.history(role) if row.get("id") == identity]
        if versions:
            latest = versions[-1]
            if "scope" not in entry:
                scope = latest.get("scope", scope)
            if "kind" not in entry:
                kind = latest.get("kind", kind)
            if latest.get("scope") != scope or latest.get("kind") != kind:
                raise ValueError("Changing scope or kind requires a new knowledge entry ID")
            if latest.get("status") == "approved" and latest.get("text") == text:
                return latest
            return self.roles.revise(role, identity, "approved", text=text)
        self.roles.propose(role, text, scope, kind, identity=identity)
        return self.roles.revise(role, identity, "approved")

    def forget(self, role: str, identity: str) -> bool:
        self.roles.path(role)
        versions = [row for row in self.roles.history(role) if row.get("id") == identity]
        if not versions or versions[-1].get("status") == "archived":
            return False
        self.roles.revise(role, identity, "archived")
        return True

    def health(self) -> bool:
        return True
