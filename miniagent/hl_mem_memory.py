"""HL-Mem adapter for the isolated approved-role-memory contract.

The adapter keeps the existing approval journal in ``miniagent.roles`` as the
authoritative approved view.  It mirrors approved records into HL-Mem explicit
memories and uses HL-Mem recall when the service is reachable.  A local exact
scan is the fallback, so an unavailable service does not silently hide an
approved record.

HL-Mem reference implementation (pinned upstream commit):
https://github.com/lohr13/hl_mem/blob/aa5d0688b886c03c17d88c80fb748ef31a339deb/src/hl_mem/api/server.py
HL-Mem API documentation:
https://github.com/lohr13/hl_mem/blob/aa5d0688b886c03c17d88c80fb748ef31a339deb/docs/api.md
"""
from __future__ import annotations

import hashlib
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Mapping

from .jsonl_memory import JsonlRoleMemoryStore
from .memory_backend import MemoryBackendError, MemoryBackendUnavailable
from .roles import write_json


def _normalise_text(text: Any) -> str:
    return " ".join(str(text).split()).casefold()


class HlMemClient:
    """Minimal stdlib client for the HL-Mem REST endpoints we use."""

    def __init__(self, base_url: str = "http://127.0.0.1:8200", timeout: float = 10.0):
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("HL-Mem base_url must be a non-empty string")
        parsed = urllib.parse.urlparse(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("HL-Mem base_url must be an http(s) URL")
        try:
            timeout = float(timeout)
        except (TypeError, ValueError) as exc:
            raise ValueError("HL-Mem timeout must be a positive number") from exc
        if timeout <= 0:
            raise ValueError("HL-Mem timeout must be a positive number")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(
        self,
        method: str,
        path: str,
        payload: Mapping[str, Any] | None = None,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        url = self.base_url + path
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Accept", "application/json")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", "replace")[:500]
            raise MemoryBackendError(
                f"HL-Mem {method} {path} returned HTTP {error.code}: {detail}"
            ) from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise MemoryBackendUnavailable(
                f"HL-Mem {method} {path} is unavailable: {error}"
            ) from error
        if not raw:
            return {}
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise MemoryBackendError(
                f"HL-Mem {method} {path} returned invalid JSON"
            ) from error
        if not isinstance(decoded, dict):
            raise MemoryBackendError(
                f"HL-Mem {method} {path} returned a non-object response"
            )
        return decoded

    def save_memory(
        self,
        namespace: str,
        text: str,
        *,
        subject: str,
        predicate: str = "role_knowledge",
        qualifiers: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "namespace": namespace,
            "text": text,
            "subject": subject,
            "predicate": predicate,
            "qualifiers": dict(qualifiers or {}),
        }
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        response = self._request("POST", "/v1/memories", payload, headers=headers)
        memory_id = response.get("id")
        if not isinstance(memory_id, str) or not memory_id.strip():
            raise MemoryBackendError("HL-Mem memory save did not return an ID")
        return response

    def recall(
        self,
        namespace: str,
        query: str,
        *,
        limit: int,
        token_budget: int,
    ) -> list[dict[str, Any]]:
        payload = {
            "namespace": namespace,
            "query": query,
            "limit": limit,
            "context_mode": "packed",
            "token_budget": token_budget,
        }
        response = self._request("POST", "/v1/recall", payload)
        results = response.get("results")
        if not isinstance(results, list):
            raise MemoryBackendError("HL-Mem recall did not return a result list")
        return [item for item in results if isinstance(item, dict)]

    def delete_memory(self, memory_id: str) -> None:
        encoded = urllib.parse.quote(memory_id, safe="")
        self._request("DELETE", "/v1/memories/" + encoded)

    def health(self) -> bool:
        try:
            self._request("GET", "/healthz")
            return True
        except MemoryBackendError:
            return False


class HlMemRoleMemoryStore:
    """Approved role view backed by the existing journal and HL-Mem recall."""

    def __init__(
        self,
        root: str,
        *,
        base_url: str = "http://127.0.0.1:8200",
        namespace_prefix: str = "miniagent",
        timeout: float = 10.0,
        token_budget: int = 1200,
        fallback: bool = True,
        client: HlMemClient | None = None,
    ):
        if not isinstance(namespace_prefix, str) or not 1 <= len(namespace_prefix) <= 60:
            raise ValueError("namespace_prefix must contain 1–60 characters")
        try:
            token_budget = int(token_budget)
        except (TypeError, ValueError) as exc:
            raise ValueError("token_budget must be a positive integer") from exc
        if token_budget <= 0:
            raise ValueError("token_budget must be a positive integer")
        self.local = JsonlRoleMemoryStore(str(root))
        self.client = client or HlMemClient(base_url, timeout=timeout)
        self.namespace_prefix = namespace_prefix
        self.token_budget = token_budget
        self.fallback = bool(fallback)
        self._lock = threading.RLock()

    def entries(self, role: str, *, group: str | None = None) -> list[dict[str, Any]]:
        return self.local.entries(role, group=group)

    def _namespace(self, role: str, scope: str) -> str:
        candidate = f"{self.namespace_prefix}:{role}:{scope}"
        if len(candidate) <= 100:
            return candidate
        digest = hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:24]
        return f"{self.namespace_prefix}:{digest}"

    def _link_path(self, role: str) -> Path:
        return self.local.roles.path(role) / "hl_mem_links.json"

    def _load_links(self, role: str) -> dict[str, list[str]]:
        path = self._link_path(role)
        if not path.exists():
            return {}
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise MemoryBackendError(
                f"HL-Mem link map for role {role!r} is unreadable"
            ) from error
        if not isinstance(raw, dict):
            raise MemoryBackendError(
                f"HL-Mem link map for role {role!r} is not an object"
            )
        links: dict[str, list[str]] = {}
        for key, value in raw.items():
            if isinstance(key, str) and isinstance(value, list):
                links[key] = [item for item in value if isinstance(item, str) and item]
        return links

    def _save_links(self, role: str, links: dict[str, list[str]]) -> None:
        write_json(self._link_path(role), links)

    def _remember_links(self, role: str, additions: Mapping[str, list[str]]) -> None:
        if not additions:
            return
        with self._lock:
            links = self._load_links(role)
            changed = False
            for entry_id, claim_ids in additions.items():
                current = links.setdefault(entry_id, [])
                for claim_id in claim_ids:
                    if claim_id not in current:
                        current.append(claim_id)
                        changed = True
            if changed:
                self._save_links(role, links)

    def _idempotency_key(self, role: str, entry: Mapping[str, Any]) -> str:
        raw = "\0".join((
            role,
            str(entry.get("id", "")),
            str(entry.get("revision", "")),
            str(entry.get("text", "")),
            str(entry.get("scope", "")),
            str(entry.get("kind", "")),
        ))
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        return "miniagent:role-memory:" + digest

    def _push(self, role: str, entry: Mapping[str, Any]) -> None:
        if entry.get("status") != "approved":
            return
        scope = str(entry["scope"])
        self.client.save_memory(
            self._namespace(role, scope),
            str(entry["text"]),
            subject=f"miniagent.role.{role}",
            predicate="role_knowledge",
            qualifiers={
                "role": role,
                "entry_id": str(entry["id"]),
                "scope": scope,
                "kind": str(entry["kind"]),
                "revision": int(entry["revision"]),
            },
            idempotency_key=self._idempotency_key(role, entry),
        )

    def remember(self, role: str, entry: Mapping[str, Any]) -> dict[str, Any]:
        self.local.roles.path(role)
        with self._lock:
            record = self.local.remember(role, entry)
            self._push(role, record)
            return record

    def forget(self, role: str, identity: str) -> bool:
        self.local.roles.path(role)
        with self._lock:
            links = self._load_links(role)
            claim_ids = links.get(identity, [])
            changed = self.local.forget(role, identity)
            if not changed:
                return False
            if identity in links:
                links.pop(identity, None)
                self._save_links(role, links)
            for claim_id in claim_ids:
                try:
                    self.client.delete_memory(claim_id)
                except MemoryBackendError:
                    # The local archive is authoritative.  A failed physical
                    # delete must not make the record visible again.
                    pass
            return True

    @staticmethod
    def _local_recall(rows: list[dict[str, Any]], query: str, limit: int) -> list[dict[str, Any]]:
        needle = query.casefold()
        if needle:
            rows = [row for row in rows if needle in str(row.get("text", "")).casefold()]
        return rows[-limit:]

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
        visible = self.entries(role, group=group)
        if not visible:
            return []
        query = "" if query is None else str(query)
        if not query.strip():
            return visible[-limit:]
        api_limit = min(limit, 100)
        api_query = query[:2000]
        namespaces = sorted({self._namespace(role, str(row["scope"])) for row in visible})
        by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for row in visible:
            key = (self._namespace(role, str(row["scope"])), _normalise_text(row.get("text", "")))
            by_key.setdefault(key, []).append(row)
        try:
            hits: list[tuple[str, dict[str, Any]]] = []
            for namespace in namespaces:
                for item in self.client.recall(
                    namespace,
                    api_query,
                    limit=api_limit,
                    token_budget=self.token_budget,
                ):
                    hits.append((namespace, item))
        except MemoryBackendError:
            if not self.fallback:
                raise
            return self._local_recall(visible, query, limit)
        found: list[dict[str, Any]] = []
        seen: set[str] = set()
        additions: dict[str, list[str]] = {}
        for namespace, item in hits:
            text = item.get("text")
            if not isinstance(text, str):
                continue
            key = (namespace, _normalise_text(text))
            for record in by_key.get(key, []):
                identity = str(record["id"])
                if identity in seen:
                    continue
                seen.add(identity)
                result = dict(record)
                score = item.get("score")
                if isinstance(score, (int, float)):
                    result["score"] = float(score)
                found.append(result)
                claim_id = item.get("id")
                if isinstance(claim_id, str) and claim_id:
                    additions.setdefault(identity, []).append(claim_id)
        self._remember_links(role, additions)
        if found:
            found.sort(key=lambda item: item.get("score", float("-inf")), reverse=True)
            return found[:limit]
        if self.fallback:
            return self._local_recall(visible, query, limit)
        return []

    def health(self) -> bool:
        return self.client.health()
