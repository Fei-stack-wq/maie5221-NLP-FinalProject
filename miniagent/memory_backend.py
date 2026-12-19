"""Isolated role-memory backend contract for an approved-knowledge store.

The current Multi-Agent runtime does not import or call this module.  The
existing ``Roles`` class still owns proposals, review status and revisions;
a backend only stores and retrieves the approved projection.  A later switch
therefore replaces one backend object while leaving the workflow and prompts
unchanged.

Only approved records are visible.  ``group`` views contain ``general`` plus
``group:<group-id>``; a role's namespaces are derived from those scopes.

HL-Mem API reference (pinned upstream commit):
https://github.com/lohr13/hl_mem/blob/aa5d0688b886c03c17d88c80fb748ef31a339deb/docs/api.md
"""
from __future__ import annotations

from typing import Any, Mapping, Protocol, runtime_checkable


class MemoryBackendError(RuntimeError):
    """The memory backend rejected a request or returned invalid data."""


class MemoryBackendUnavailable(MemoryBackendError):
    """The remote memory service could not be reached."""


@runtime_checkable
class RoleMemoryStore(Protocol):
    """Approved role knowledge exposed through a replaceable backend."""

    def entries(self, role: str, *, group: str | None = None) -> list[dict[str, Any]]:
        """Return the latest approved records visible to ``role``.

        With ``group`` only ``general`` and ``group:<group>`` records are
        visible.  Without it every approved scope of the role is returned.
        Proposed, rejected and archived revisions are never returned.
        """
        ...

    def recall(
        self,
        role: str,
        query: str = "",
        *,
        group: str | None = None,
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        """Return up to ``limit`` approved records relevant to ``query``.

        An empty query means the newest visible records, matching the current
        Studio recall tool.  Results keep the record shape used by ``entries``
        and may add a numeric ``score`` when the backend ranked them.
        """
        ...

    def remember(self, role: str, entry: Mapping[str, Any]) -> dict[str, Any]:
        """Idempotently store one already-approved knowledge record.

        ``entry`` must contain ``text`` and may contain ``id``, ``scope`` and
        ``kind``.  A missing or new ID creates a record; an existing ID updates
        its text and returns the new revision.  Changing an existing record's
        scope or kind is rejected because those are identity-defining fields.
        """
        ...

    def forget(self, role: str, identity: str) -> bool:
        """Remove one record from the approved view; return whether it changed."""
        ...

    def health(self) -> bool:
        """Return whether the backend is currently usable."""
        ...


def create_role_memory(
    kind: str = "jsonl",
    *,
    root: str,
    **options: Any,
) -> RoleMemoryStore:
    """Construct a backend without changing the runtime's memory settings.

    ``jsonl`` keeps the existing ``Roles`` journal as the source of truth.
    ``hl_mem`` without ``base_url``/``client`` uses the isolated local HL-Mem
    core; with a service URL it uses the REST adapter.  ``hl_mem_core`` and
    ``hl_mem_remote`` make that choice explicit.  Imports are lazy so the
    current Studio never imports an optional backend merely by starting.
    """
    normalised = str(kind).strip().lower().replace("-", "_")
    if normalised in {"jsonl", "legacy"}:
        from .jsonl_memory import JsonlRoleMemoryStore

        return JsonlRoleMemoryStore(root)
    if normalised in {"hl_mem_core", "hlmem_core", "hl_mem_local", "hlmem_local"}:
        from .hl_mem_core_memory import HlMemCoreRoleMemoryStore

        return HlMemCoreRoleMemoryStore(root, **options)
    if normalised in {"hl_mem_remote", "hlmem_remote"}:
        from .hl_mem_memory import HlMemRoleMemoryStore

        return HlMemRoleMemoryStore(root, **options)
    if normalised in {"hl_mem", "hlmem"}:
        if "base_url" in options or "client" in options:
            from .hl_mem_memory import HlMemRoleMemoryStore

            return HlMemRoleMemoryStore(root, **options)
        from .hl_mem_core_memory import HlMemCoreRoleMemoryStore

        return HlMemCoreRoleMemoryStore(root, **options)
    raise ValueError("Unknown memory backend: " + str(kind))
