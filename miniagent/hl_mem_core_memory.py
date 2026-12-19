"""Role-memory backend powered by the isolated local HL-Mem core.

The current Studio, Team, Agent and ``Roles`` paths do not import this module.
It is constructed only when a caller explicitly asks the factory for the
``hl_mem`` local core.  It keeps the same approved-view contract as the other
backends while using the Event/Claim/Evidence model implemented in
``miniagent/hl_mem_core.py``.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from typing import Any, Mapping

from .hl_mem_core import (
    HlMemCore,
    MemoryCoreError,
    MemoryDeletedError,
)
from .memory_backend import MemoryBackendError
from .roles import Roles


class HlMemCoreRoleMemoryStore:
    """Approved role knowledge stored as HL-Mem Claims and Events."""

    def __init__(
        self,
        root: str | Path,
        *,
        namespace_prefix: str = "miniagent",
        embedding_dimensions: int = 256,
        database: str = "hl_mem/memory.sqlite3",
    ):
        self.root = Path(root)
        self.roles = Roles(self.root)
        self.namespace_prefix = str(namespace_prefix).strip(":") or "miniagent"
        self.database = self.root / database
        self.core = HlMemCore(
            self.database,
            namespace=self.namespace_prefix,
            embedding_dimensions=embedding_dimensions,
        )

    # -- helpers ---------------------------------------------------------

    @staticmethod
    def _predicate(kind: str, identity: str) -> str:
        return f"role_knowledge:{kind}:{identity}"

    @staticmethod
    def _scopes(group: str | None) -> list[str] | None:
        if group is None:
            return None
        return ["general", "group:" + str(group)]

    def _namespace(self, role: str) -> str:
        if not isinstance(role, str) or not role.strip():
            raise ValueError("role must be non-empty")
        return self.namespace_prefix + ":" + role.strip()

    def _claims(self, role: str) -> list[dict[str, Any]]:
        return self.core.claims(
            namespace=self._namespace(role),
            subject=role,
            include_history=True,
        )

    @staticmethod
    def _latest_for_identity(
        claims: list[dict[str, Any]], identity: str
    ) -> dict[str, Any] | None:
        matches = [
            claim
            for claim in claims
            if str(claim.get("metadata", {}).get("entry_id", "")) == identity
        ]
        if not matches:
            return None
        matches.sort(key=lambda item: (item.get("recorded_from") or "", item["id"]))
        return matches[-1]

    @staticmethod
    def _record(claim: Mapping[str, Any], *, include_score: bool = False) -> dict[str, Any]:
        metadata = dict(claim.get("metadata") or {})
        record = {
            "id": metadata.get("entry_id", ""),
            "text": claim.get("text", ""),
            "scope": claim.get("scope", "general"),
            "kind": metadata.get("kind", "memory"),
            "status": "approved",
            "revision": metadata.get("revision", 1),
            "origin": metadata.get("origin", "approved"),
            "updated_at": claim.get("recorded_from"),
        }
        if include_score:
            record["score"] = claim.get("score", 0.0)
        return record

    # -- RoleMemoryStore contract ---------------------------------------

    def entries(self, role: str, *, group: str | None = None) -> list[dict[str, Any]]:
        claims = self.core.claims(
            namespace=self._namespace(role),
            subject=role,
            scopes=self._scopes(group),
            include_history=False,
        )
        return [self._record(claim) for claim in claims]

    def recall(
        self,
        role: str,
        query: str = "",
        *,
        group: str | None = None,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        if int(limit) <= 0:
            return []
        try:
            claims = self.core.recall(
                query,
                namespace=self._namespace(role),
                subject=role,
                scopes=self._scopes(group),
                limit=int(limit),
            )
        except MemoryCoreError as error:
            raise MemoryBackendError("HL-Mem recall failed: " + str(error)) from error
        return [self._record(claim, include_score=True) for claim in claims]

    def remember(self, role: str, entry: Mapping[str, Any]) -> dict[str, Any]:
        text = entry.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("entry text must be a non-empty string")
        if "status" in entry and entry.get("status") != "approved":
            raise ValueError("only approved records can be stored")
        identity = str(entry.get("id") or "").strip()
        if not identity:
            identity = uuid.uuid4().hex
        current = self._claims(role)
        latest = self._latest_for_identity(current, identity)
        scope = entry.get("scope")
        kind = entry.get("kind")
        if latest:
            latest_meta = dict(latest.get("metadata") or {})
            latest_scope = str(latest.get("scope") or "general")
            latest_kind = str(latest_meta.get("kind") or "memory")
            if scope is not None and str(scope) != latest_scope:
                raise ValueError("Changing scope requires a new knowledge entry ID")
            if kind is not None and str(kind) != latest_kind:
                raise ValueError("Changing kind requires a new knowledge entry ID")
            scope = latest_scope
            kind = latest_kind
            revision = int(latest_meta.get("revision", 1))
            if not scope or not kind:
                raise ValueError("Knowledge entry scope and kind must be non-empty")
            if latest.get("status") == "active" and latest.get("text") == text:
                return self._record(latest)
            revision += 1
        else:
            scope = "general" if scope is None else str(scope)
            kind = "memory" if kind is None else str(kind)
            if not scope or not kind:
                raise ValueError("Knowledge entry scope and kind must be non-empty")
            revision = 1
        namespace = self._namespace(role)
        event_text = text
        idempotency = hashlib.sha256(
            json.dumps(
                [
                    namespace,
                    role,
                    identity,
                    scope,
                    kind,
                    revision,
                    event_text,
                ],
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        try:
            event_id = self.core.ingest_event(
                event_text,
                namespace=namespace,
                session_id=None,
                actor="memory-backend",
                origin_class="user",
                session_kind="role_knowledge",
                idempotency_key=idempotency,
                metadata={"entry_id": identity, "revision": revision},
            )
            claim = self.core.add_claim(
                role,
                self._predicate(kind, identity),
                event_text,
                text=event_text,
                evidence_event_ids=[event_id],
                namespace=namespace,
                scope=scope,
                importance=0.9,
                conflict_policy="supersede",
                deduplicate=False,
                metadata={
                    "entry_id": identity,
                    "kind": kind,
                    "revision": revision,
                    "origin": "approved",
                },
                claim_id="role-" + uuid.uuid4().hex,
            )
        except MemoryDeletedError as error:
            raise ValueError("Knowledge entry was explicitly forgotten") from error
        except MemoryCoreError as error:
            raise MemoryBackendError("HL-Mem write failed: " + str(error)) from error
        return self._record(claim)

    def forget(self, role: str, identity: str) -> bool:
        claims = self._claims(role)
        matches = [
            claim
            for claim in claims
            if str(claim.get("metadata", {}).get("entry_id", "")) == str(identity)
        ]
        changed = False
        for claim in matches:
            try:
                changed = self.core.forget(str(claim["id"]), include_history=True) or changed
            except MemoryCoreError as error:
                raise MemoryBackendError("HL-Mem forget failed: " + str(error)) from error
        return changed

    def health(self) -> bool:
        return self.core.health()

    def close(self) -> None:
        self.core.close()
