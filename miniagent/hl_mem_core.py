"""Isolated local HL-Mem core.

This module is an experimental, local-first implementation of the HL-Mem ideas
published in the 大淘宝技术 article "让 Agent 像人一样记忆" and in the upstream
project ``lohr13/hl_mem``.  It is intentionally not imported by the current
Multi-Agent runtime.  The existing ``Roles`` / Studio / Team / Agent memory
paths are untouched; this module is only an opt-in memory store.

Implemented building blocks:

* immutable, idempotent Events and evidence-linked Claims;
* valid time and recorded time (dual time), supersede chains and history;
* deterministic admission (secrets, notability, source authority);
* exact and protected-atom near-copy deduplication;
* open conflict cases and explicit resolution;
* Observation / Mental Model derivatives with stale propagation;
* hybrid lexical (pre-tokenized SQLite FTS5) + dense (hashed) recall via RRF;
* Episode / Trace / reward / Policy experience channel;
* TTL, activation decay, archive, physical forget and tombstone replay.

It is deliberately a compact core rather than the complete upstream service:
there are no LLM extraction calls, provider plugins, rerankers, graph discovery,
MCP server, or HTTP API here.  Embeddings are deterministic hashes so the
whole core works offline; callers may still use the Claim/Event APIs directly.

Upstream reference (Apache-2.0):
https://github.com/lohr13/hl_mem/tree/aa5d0688b886c03c17d88c80fb748ef31a339deb
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import threading
import uuid
from array import array
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence


# ---------------------------------------------------------------------------
# Errors and small helpers
# ---------------------------------------------------------------------------


class MemoryCoreError(RuntimeError):
    """Base error for the isolated HL-Mem core."""


class MemoryAdmissionError(MemoryCoreError):
    """A deterministic admission rule rejected the input."""


class MemoryNotFoundError(MemoryCoreError):
    """A requested memory object does not exist."""


class MemoryDeletedError(MemoryCoreError):
    """A tombstoned object may not be resurrected."""


class MemoryConflictError(MemoryCoreError):
    """A memory operation conflicts with the current state."""


_ORIGIN_CLASSES = {
    "user",
    "assistant",
    "tool",
    "external",
    "cron",
    "heartbeat",
    "subagent",
    "unknown",
}
_SESSION_KINDS = {
    "interactive",
    "autonomous",
    "cron",
    "heartbeat",
    "subagent",
    "eval",
    "role_knowledge",
    "unknown",
}
_AUTO_BLOCKED_ORIGINS = {"external", "cron", "heartbeat", "subagent"}
_AUTO_BLOCKED_SESSION_KINDS = {"cron", "heartbeat", "subagent"}

_ASCII_WORD = re.compile(r"[A-Za-z0-9_]+")
_CJK_RUN = re.compile(r"[\u3400-\u9fff]+")
_NUMBER = re.compile(r"\d+(?:[.:]\d+)*")
_QUOTED = re.compile(r'"([^"]+)"|\'([^\']+)\'|“([^”]+)”|「([^」]+)」')
_PATH = re.compile(r"(?:[A-Za-z]:\\|/)[^\s]+")
_POLARITY_WORDS = {
    "not",
    "no",
    "never",
    "without",
    "allow",
    "allowed",
    "deny",
    "denied",
    "must",
    "cannot",
    "can",
}
_POLARITY_CJK = ("不", "没", "未", "无", "禁止", "允许", "必须", "不得")
_SECRET_PATTERNS = (
    re.compile(
        r"(?i)\b(?:api[_ -]?key|password|passwd|secret|access[_ -]?token|bearer)\s*[:=]\s*\S+"
    ),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
)


def _text(value: Any) -> str:
    return " ".join(str(value).split())


def _normalise(value: Any) -> str:
    return _text(value).casefold()


def _now(value: Any = None) -> str:
    """Return a canonical UTC timestamp string."""

    if value is None:
        moment = datetime.now(timezone.utc)
    elif isinstance(value, datetime):
        moment = value
    else:
        raw = str(value).strip()
        if not raw:
            raise ValueError("Timestamp must be a non-empty ISO date/time")
        if raw.endswith("Z") or raw.endswith("z"):
            raw = raw[:-1] + "+00:00"
        try:
            moment = datetime.fromisoformat(raw)
        except ValueError as error:
            raise ValueError("Invalid ISO date/time: " + str(value)) from error
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _tokens(value: Any) -> set[str]:
    raw = _text(value).casefold()
    tokens = set(_ASCII_WORD.findall(raw))
    for run in _CJK_RUN.findall(raw):
        tokens.update(run)
        tokens.update(run[index : index + 2] for index in range(len(run) - 1))
    return tokens


def _protected_atoms(value: Any) -> frozenset[str]:
    raw = _text(value).casefold()
    atoms: set[str] = set(_NUMBER.findall(raw))
    for groups in _QUOTED.findall(raw):
        for group in groups:
            if group:
                atoms.add(_text(group).casefold())
    atoms.update(match.group(0).casefold() for match in _PATH.finditer(raw))
    for word in _ASCII_WORD.findall(raw):
        if word in _POLARITY_WORDS:
            atoms.add(word)
    for term in _POLARITY_CJK:
        if term in raw:
            atoms.add(term)
    return frozenset(atoms)


def _near_copy(first: Any, second: Any) -> bool:
    left = _tokens(first)
    right = _tokens(second)
    if not left or not right:
        return False
    if _protected_atoms(first) != _protected_atoms(second):
        return False
    union = left | right
    return len(left & right) / len(union) >= 0.82


def _estimate_tokens(value: Any) -> int:
    raw = _text(value)
    if not raw:
        return 0
    cjk = len(_CJK_RUN.findall(raw)) and sum(len(run) for run in _CJK_RUN.findall(raw))
    words = len(_ASCII_WORD.findall(raw))
    return max(1, int(cjk or 0) + words)


def _has_secret(value: Any) -> bool:
    raw = _text(value)
    return any(pattern.search(raw) for pattern in _SECRET_PATTERNS)


def _embed(value: Any, dimensions: int = 256) -> list[float]:
    """A small deterministic hashed bag-of-tokens embedding.

    It is not a semantic model.  It gives the core a real dense channel that is
    deterministic and works offline; deployments can replace it later with a
    provider-backed embedder without changing the Claim/Evidence model.
    """

    vector = [0.0] * dimensions
    for token in sorted(_tokens(value)):
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        index = int.from_bytes(digest[:2], "big") % dimensions
        vector[index] += 1.0 if digest[2] & 1 else -1.0
    norm = math.sqrt(sum(component * component for component in vector))
    if norm:
        vector = [component / norm for component in vector]
    return vector


def _cosine(first: Sequence[float], second: Sequence[float]) -> float:
    return float(sum(a * b for a, b in zip(first, second)))


def _vector_bytes(vector: Sequence[float]) -> bytes:
    return array("f", vector).tobytes()


def _vector_from_bytes(raw: bytes | memoryview | None) -> list[float]:
    if not raw:
        return []
    values = array("f")
    values.frombytes(bytes(raw))
    return list(values)


def _return_one(row: Any) -> dict[str, Any]:
    return dict(row)


@dataclass(frozen=True)
class AdmissionDecision:
    accepted: bool
    reason: str


class AdmissionPolicy:
    """Deterministic gate applied before a Claim can be written."""

    def evaluate(
        self,
        text: Any,
        *,
        evidence_ids: Sequence[str] = (),
        evidence_origins: Sequence[str] = (),
        evidence_sessions: Sequence[str] = (),
        auto_extracted: bool = False,
    ) -> AdmissionDecision:
        value = _text(text)
        if not value:
            return AdmissionDecision(False, "empty")
        if not re.search(r"\w", value):
            return AdmissionDecision(False, "notability")
        if _has_secret(value):
            return AdmissionDecision(False, "secret")
        if not evidence_ids:
            return AdmissionDecision(False, "no_evidence")
        if auto_extracted:
            if any(origin in _AUTO_BLOCKED_ORIGINS for origin in evidence_origins):
                return AdmissionDecision(False, "untrusted_origin")
            if any(kind in _AUTO_BLOCKED_SESSION_KINDS for kind in evidence_sessions):
                return AdmissionDecision(False, "untrusted_session")
        return AdmissionDecision(True, "ok")


# ---------------------------------------------------------------------------
# SQLite schema
# ---------------------------------------------------------------------------


_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    namespace TEXT NOT NULL,
    session_id TEXT,
    actor TEXT,
    content TEXT NOT NULL,
    origin_class TEXT NOT NULL DEFAULT 'unknown',
    session_kind TEXT NOT NULL DEFAULT 'unknown',
    occurred_at TEXT,
    recorded_at TEXT NOT NULL,
    idempotency_key TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(namespace, idempotency_key)
);

CREATE TABLE IF NOT EXISTS claims (
    id TEXT PRIMARY KEY,
    namespace TEXT NOT NULL,
    subject TEXT NOT NULL,
    predicate TEXT NOT NULL,
    value TEXT NOT NULL,
    text TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT 'general',
    importance REAL NOT NULL DEFAULT 0.5,
    valid_from TEXT NOT NULL,
    valid_to TEXT,
    recorded_from TEXT NOT NULL,
    recorded_to TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    supersedes_id TEXT,
    superseded_by_id TEXT,
    conflict_key TEXT NOT NULL,
    fact_hash TEXT NOT NULL,
    importance_activation REAL NOT NULL DEFAULT 0.5,
    access_count INTEGER NOT NULL DEFAULT 0,
    last_accessed_at TEXT,
    usefulness REAL NOT NULL DEFAULT 0,
    expires_at TEXT,
    archived_at TEXT,
    embedding BLOB,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_claims_visibility
    ON claims(namespace, status, valid_to, recorded_to);
CREATE INDEX IF NOT EXISTS idx_claims_conflict
    ON claims(namespace, conflict_key, status);

CREATE TABLE IF NOT EXISTS evidence (
    claim_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    PRIMARY KEY (claim_id, event_id)
);

CREATE TABLE IF NOT EXISTS conflict_cases (
    id TEXT PRIMARY KEY,
    namespace TEXT NOT NULL,
    left_claim_id TEXT NOT NULL,
    right_claim_id TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS derivations (
    id TEXT PRIMARY KEY,
    namespace TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS derivation_sources (
    derivation_id TEXT NOT NULL,
    source_type TEXT NOT NULL,
    source_id TEXT NOT NULL,
    PRIMARY KEY (derivation_id, source_type, source_id)
);

CREATE TABLE IF NOT EXISTS episodes (
    id TEXT PRIMARY KEY,
    namespace TEXT NOT NULL,
    goal TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    outcome TEXT,
    reward REAL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    recorded_at TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS traces (
    id TEXT PRIMARY KEY,
    episode_id TEXT NOT NULL,
    action TEXT NOT NULL,
    observation TEXT NOT NULL,
    reward REAL,
    recorded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS policies (
    id TEXT PRIMARY KEY,
    namespace TEXT NOT NULL,
    text TEXT NOT NULL,
    conditions_json TEXT NOT NULL DEFAULT '{}',
    action TEXT,
    confidence REAL NOT NULL DEFAULT 0.5,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL,
    retired_at TEXT
);

CREATE TABLE IF NOT EXISTS policy_sources (
    policy_id TEXT NOT NULL,
    episode_id TEXT NOT NULL,
    PRIMARY KEY (policy_id, episode_id)
);

CREATE TABLE IF NOT EXISTS tombstones (
    object_type TEXT NOT NULL,
    object_id TEXT NOT NULL,
    namespace TEXT,
    deleted_at TEXT NOT NULL,
    reason TEXT NOT NULL,
    alias_key TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (object_type, object_id)
);

CREATE INDEX IF NOT EXISTS idx_tombstone_alias
    ON tombstones(object_type, alias_key);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    namespace TEXT,
    action TEXT NOT NULL,
    object_type TEXT,
    object_id TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
"""


class HlMemCore:
    """A local SQLite implementation of the HL-Mem governed-memory core."""

    def __init__(
        self,
        path: str | Path,
        *,
        namespace: str = "default",
        embedding_dimensions: int = 256,
        provenance_mode: str = "enforce",
    ):
        if not isinstance(namespace, str) or not namespace.strip():
            raise ValueError("namespace must be a non-empty string")
        if provenance_mode not in ("enforce", "observe", "off"):
            raise ValueError("provenance_mode must be enforce, observe or off")
        self.namespace = namespace
        self.embedding_dimensions = int(embedding_dimensions)
        if self.embedding_dimensions <= 0:
            raise ValueError("embedding_dimensions must be positive")
        self.provenance_mode = provenance_mode
        self.admission = AdmissionPolicy()
        self._lock = threading.RLock()
        if str(path) == ":memory:":
            self.path = Path(":memory:")
            self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        else:
            self.path = Path(path)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(
                str(self.path), timeout=30, check_same_thread=False
            )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout = 5000")
        self._conn.execute("PRAGMA foreign_keys = ON")
        if str(path) != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(_SCHEMA)
        self._fts = self._init_fts()

    # -- lifecycle ---------------------------------------------------------

    def _init_fts(self) -> bool:
        try:
            self._conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS claim_fts "
                "USING fts5(claim_id UNINDEXED, tokens)"
            )
            return True
        except sqlite3.OperationalError:
            return False

    def health(self) -> bool:
        try:
            with self._lock:
                self._conn.execute("SELECT 1").fetchone()
            return True
        except sqlite3.Error:
            return False

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- ids, time and hashes ---------------------------------------------

    @staticmethod
    def _new_id(prefix: str) -> str:
        return prefix + "-" + uuid.uuid4().hex

    @staticmethod
    def _fact_hash(
        namespace: str, subject: str, predicate: str, value: str, scope: str
    ) -> str:
        raw = "\0".join(
            (
                namespace,
                _normalise(subject),
                _normalise(predicate),
                _normalise(value),
                _normalise(scope),
            )
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _conflict_key(namespace: str, subject: str, predicate: str, scope: str) -> str:
        raw = "\0".join(
            (namespace, _normalise(subject), _normalise(predicate), _normalise(scope))
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _check_namespace(self, namespace: str | None) -> str:
        value = self.namespace if namespace is None else str(namespace)
        if not value.strip():
            raise ValueError("namespace must be non-empty")
        return value

    # -- audit and FTS ----------------------------------------------------

    def _audit(
        self,
        action: str,
        namespace: str | None,
        object_type: str | None = None,
        object_id: str | None = None,
        detail: Mapping[str, Any] | None = None,
        *,
        now: str | None = None,
    ) -> None:
        self._conn.execute(
            "INSERT INTO audit_log(namespace, action, object_type, object_id, detail_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                namespace,
                action,
                object_type,
                object_id,
                json.dumps(dict(detail or {}), ensure_ascii=False),
                now or _now(),
            ),
        )

    def _fts_add(self, claim_id: str, text: str) -> None:
        if not self._fts:
            return
        tokens = " ".join(sorted(_tokens(text)))
        try:
            self._conn.execute("DELETE FROM claim_fts WHERE claim_id = ?", (claim_id,))
            self._conn.execute(
                "INSERT INTO claim_fts(claim_id, tokens) VALUES (?, ?)",
                (claim_id, tokens),
            )
        except sqlite3.OperationalError:
            self._fts = False

    def _fts_delete(self, claim_id: str) -> None:
        if not self._fts:
            return
        try:
            self._conn.execute("DELETE FROM claim_fts WHERE claim_id = ?", (claim_id,))
        except sqlite3.OperationalError:
            self._fts = False

    def _fts_rank(self, query: str) -> list[str]:
        if not self._fts:
            return []
        tokens = sorted(_tokens(query))
        if not tokens:
            return []
        expression = " OR ".join(
            '"' + token.replace('"', '""') + '"' for token in tokens
        )
        try:
            rows = self._conn.execute(
                "SELECT claim_id, bm25(claim_fts) AS rank FROM claim_fts "
                "WHERE tokens MATCH ? ORDER BY rank",
                (expression,),
            ).fetchall()
            return [str(row["claim_id"]) for row in rows]
        except sqlite3.OperationalError:
            self._fts = False
            return []

    # -- immutable Events -------------------------------------------------

    def ingest_event(
        self,
        content: str,
        *,
        namespace: str | None = None,
        session_id: str | None = None,
        actor: str = "user",
        origin_class: str = "unknown",
        session_kind: str = "unknown",
        occurred_at: str | None = None,
        recorded_at: str | None = None,
        idempotency_key: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        event_id: str | None = None,
    ) -> str:
        namespace = self._check_namespace(namespace)
        value = str(content) if content is not None else ""
        if not value.strip():
            raise ValueError("Event content must be non-empty")
        origin_class = origin_class if origin_class in _ORIGIN_CLASSES else "unknown"
        session_kind = session_kind if session_kind in _SESSION_KINDS else "unknown"
        key = None if not idempotency_key else str(idempotency_key)
        now = _now(recorded_at)
        occurred = _now(occurred_at) if occurred_at else None
        identifier = event_id or self._new_id("event")
        with self._lock, self._conn:
            if key:
                tomb = self._conn.execute(
                    "SELECT 1 FROM tombstones WHERE object_type = 'event' "
                    "AND alias_key = ? LIMIT 1",
                    (key,),
                ).fetchone()
                if tomb:
                    raise MemoryDeletedError("This event was explicitly forgotten")
            if self._conn.execute(
                "SELECT 1 FROM tombstones WHERE object_type = 'event' AND object_id = ?",
                (identifier,),
            ).fetchone():
                raise MemoryDeletedError("This event ID was explicitly forgotten")
            if key:
                existing = self._conn.execute(
                    "SELECT id FROM events WHERE namespace = ? AND idempotency_key = ?",
                    (namespace, key),
                ).fetchone()
                if existing:
                    return str(existing["id"])
            self._conn.execute(
                "INSERT INTO events(id, namespace, session_id, actor, content, origin_class, "
                "session_kind, occurred_at, recorded_at, idempotency_key, metadata_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    identifier,
                    namespace,
                    session_id,
                    actor,
                    value,
                    origin_class,
                    session_kind,
                    occurred,
                    now,
                    key,
                    json.dumps(dict(metadata or {}), ensure_ascii=False),
                ),
            )
            self._audit("event.ingest", namespace, "event", identifier, now=now)
        return identifier

    def event(self, event_id: str) -> dict[str, Any]:
        row = self._conn.execute(
            "SELECT * FROM events WHERE id = ?", (event_id,)
        ).fetchone()
        if not row:
            raise MemoryNotFoundError("Event not found")
        result = _return_one(row)
        result["metadata"] = json.loads(result.pop("metadata_json") or "{}")
        return result

    def events(self, *, namespace: str | None = None) -> list[dict[str, Any]]:
        namespace = self._check_namespace(namespace)
        rows = self._conn.execute(
            "SELECT * FROM events WHERE namespace = ? ORDER BY recorded_at", (namespace,)
        ).fetchall()
        result = []
        for row in rows:
            item = _return_one(row)
            item["metadata"] = json.loads(item.pop("metadata_json") or "{}")
            result.append(item)
        return result

    # -- Claims and evidence ---------------------------------------------

    def _claim_row(self, row: sqlite3.Row) -> dict[str, Any]:
        item = _return_one(row)
        item["metadata"] = json.loads(item.pop("metadata_json") or "{}")
        item["embedding"] = None
        return item

    def _claim_evidence(self, claim_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT e.id, e.content, e.origin_class, e.session_kind, e.occurred_at, "
            "e.recorded_at, e.session_id, e.actor FROM evidence ev "
            "JOIN events e ON e.id = ev.event_id WHERE ev.claim_id = ? "
            "ORDER BY e.recorded_at, e.id",
            (claim_id,),
        ).fetchall()
        return [_return_one(row) for row in rows]

    def _event_is_visible(self, event_id: str, namespace: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM events WHERE id = ? AND namespace = ?", (event_id, namespace)
        ).fetchone()

    def _insert_evidence(self, claim_id: str, event_ids: Iterable[str]) -> None:
        for event_id in event_ids:
            self._conn.execute(
                "INSERT OR IGNORE INTO evidence(claim_id, event_id) VALUES (?, ?)",
                (claim_id, event_id),
            )

    def _claim_by_id(self, claim_id: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM claims WHERE id = ?", (claim_id,)
        ).fetchone()

    def _active_rows_for_conflict(
        self, namespace: str, conflict_key: str, now: str
    ) -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM claims WHERE namespace = ? AND conflict_key = ? "
            "AND status = 'active' AND valid_from <= ? "
            "AND (valid_to IS NULL OR valid_to > ?) "
            "AND recorded_from <= ? AND (recorded_to IS NULL OR recorded_to > ?) "
            "AND (expires_at IS NULL OR expires_at > ?) ORDER BY valid_from, recorded_from",
            (namespace, conflict_key, now, now, now, now, now),
        ).fetchall()

    def add_claim(
        self,
        subject: str,
        predicate: str,
        value: Any,
        *,
        text: str | None = None,
        evidence_event_ids: Sequence[str] | None = None,
        namespace: str | None = None,
        scope: str = "general",
        importance: float = 0.5,
        valid_from: str | None = None,
        valid_to: str | None = None,
        recorded_at: str | None = None,
        conflict_policy: str = "coexist",
        deduplicate: bool = True,
        ttl_seconds: int | float | None = None,
        auto_extracted: bool = False,
        metadata: Mapping[str, Any] | None = None,
        claim_id: str | None = None,
    ) -> dict[str, Any]:
        namespace = self._check_namespace(namespace)
        subject_text = _text(subject)
        predicate_text = _text(predicate)
        value_text = _text(value)
        if not subject_text or not predicate_text:
            raise ValueError("Claim subject and predicate must be non-empty")
        claim_text = _text(text) if text is not None else f"{subject_text} {predicate_text}: {value_text}"
        if conflict_policy not in ("coexist", "supersede", "auto"):
            raise ValueError("conflict_policy must be coexist, supersede or auto")
        evidence_ids = [str(item) for item in (evidence_event_ids or []) if item]
        if not evidence_ids:
            raise MemoryAdmissionError("no_evidence")
        now = _now(recorded_at)
        valid_start = _now(valid_from) if valid_from else now
        valid_end = _now(valid_to) if valid_to else None
        if valid_end is not None and valid_end <= valid_start:
            raise ValueError("valid_to must be later than valid_from")
        if importance is None:
            importance = 0.5
        importance = max(0.0, min(1.0, float(importance)))
        ttl = None
        if ttl_seconds is not None:
            ttl = float(ttl_seconds)
            if ttl <= 0:
                raise ValueError("ttl_seconds must be positive")
        expires_at = (
            _now(datetime.fromisoformat(now) + timedelta(seconds=ttl))
            if ttl is not None
            else None
        )
        identifier = claim_id or self._new_id("claim")
        scope_text = _text(scope) or "general"
        with self._lock:
            evidence_rows = []
            for event_id in dict.fromkeys(evidence_ids):
                row = self._event_is_visible(event_id, namespace)
                if row is None:
                    raise MemoryNotFoundError("Evidence Event not found: " + event_id)
                evidence_rows.append(row)
            decision = self.admission.evaluate(
                claim_text,
                evidence_ids=evidence_ids,
                evidence_origins=[str(row["origin_class"]) for row in evidence_rows],
                evidence_sessions=[str(row["session_kind"]) for row in evidence_rows],
                auto_extracted=auto_extracted,
            )
            if not decision.accepted:
                raise MemoryAdmissionError(decision.reason)
            with self._conn:
                if self._conn.execute(
                    "SELECT 1 FROM tombstones WHERE object_type = 'claim' AND object_id = ?",
                    (identifier,),
                ).fetchone():
                    raise MemoryDeletedError("This claim ID was explicitly forgotten")
                fact_hash = self._fact_hash(
                    namespace, subject_text, predicate_text, value_text, scope_text
                )
                conflict_key = self._conflict_key(
                    namespace, subject_text, predicate_text, scope_text
                )
                if deduplicate:
                    active = self._active_rows_for_conflict(namespace, conflict_key, now)
                    for row in active:
                        if row["fact_hash"] == fact_hash and row["status"] == "active":
                            self._insert_evidence(str(row["id"]), evidence_ids)
                            self._audit(
                                "claim.deduplicated",
                                namespace,
                                "claim",
                                str(row["id"]),
                                {"kind": "exact"},
                                now=now,
                            )
                            result = self._claim_row(row)
                            result["deduplicated"] = "exact"
                            result["evidence"] = self._claim_evidence(str(row["id"]))
                            return result
                    for row in active:
                        if _near_copy(row["value"], value_text) and _protected_atoms(
                            row["value"]
                        ) == _protected_atoms(value_text):
                            self._insert_evidence(str(row["id"]), evidence_ids)
                            self._audit(
                                "claim.deduplicated",
                                namespace,
                                "claim",
                                str(row["id"]),
                                {"kind": "near_copy"},
                                now=now,
                            )
                            result = self._claim_row(row)
                            result["deduplicated"] = "near_copy"
                            result["evidence"] = self._claim_evidence(str(row["id"]))
                            return result
                conflicts = self._active_rows_for_conflict(
                    namespace, conflict_key, now
                )
                supersede_targets: list[sqlite3.Row] = []
                open_conflicts: list[sqlite3.Row] = []
                effective_policy = conflict_policy
                if effective_policy == "auto":
                    effective_policy = "supersede"
                if conflicts and effective_policy == "supersede" and valid_start <= now:
                    for row in conflicts:
                        if row["status"] == "active" and row["valid_from"] <= valid_start:
                            supersede_targets.append(row)
                        else:
                            open_conflicts.append(row)
                else:
                    open_conflicts.extend(conflicts)
                supersedes_id = None
                for row in supersede_targets:
                    old_id = str(row["id"])
                    old_valid_to = (
                        valid_start
                        if row["valid_from"] <= valid_start
                        else now
                    )
                    self._conn.execute(
                        "UPDATE claims SET status = 'superseded', valid_to = ?, "
                        "recorded_to = ?, superseded_by_id = ?, updated_at = ? "
                        "WHERE id = ?",
                        (old_valid_to, now, identifier, now, old_id),
                    )
                    supersedes_id = old_id
                    self._mark_derived_stale(old_id, now)
                embedding = _vector_bytes(_embed(claim_text, self.embedding_dimensions))
                self._conn.execute(
                    "INSERT INTO claims(id, namespace, subject, predicate, value, text, scope, "
                    "importance, valid_from, valid_to, recorded_from, recorded_to, status, "
                    "supersedes_id, superseded_by_id, conflict_key, fact_hash, "
                    "importance_activation, access_count, last_accessed_at, usefulness, "
                    "expires_at, archived_at, embedding, metadata_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'active', ?, NULL, ?, ?, ?, "
                    "0, NULL, 0, ?, NULL, ?, ?, ?, ?)",
                    (
                        identifier,
                        namespace,
                        subject_text,
                        predicate_text,
                        value_text,
                        claim_text,
                        scope_text,
                        importance,
                        valid_start,
                        valid_end,
                        now,
                        supersedes_id,
                        conflict_key,
                        fact_hash,
                        importance,
                        expires_at,
                        embedding,
                        json.dumps(dict(metadata or {}), ensure_ascii=False),
                        now,
                        now,
                    ),
                )
                self._insert_evidence(identifier, evidence_ids)
                for row in open_conflicts:
                    self._conn.execute(
                        "INSERT INTO conflict_cases(id, namespace, left_claim_id, right_claim_id, "
                        "status, reason, created_at) VALUES (?, ?, ?, ?, 'open', ?, ?)",
                        (
                            self._new_id("conflict"),
                            namespace,
                            str(row["id"]),
                            identifier,
                            "same_slot",
                            now,
                        ),
                    )
                self._fts_add(identifier, claim_text)
                self._audit(
                    "claim.add",
                    namespace,
                    "claim",
                    identifier,
                    {
                        "supersedes": supersedes_id,
                        "conflicts": len(open_conflicts),
                        "auto_extracted": bool(auto_extracted),
                    },
                    now=now,
                )
            result = self.claim(identifier)
            return result

    def claim(self, claim_id: str, *, include_evidence: bool = True) -> dict[str, Any]:
        row = self._claim_by_id(claim_id)
        if not row:
            raise MemoryNotFoundError("Claim not found")
        result = self._claim_row(row)
        if include_evidence:
            result["evidence"] = self._claim_evidence(claim_id)
        return result

    def _visibility_sql(
        self,
        *,
        current: bool,
        valid_at: str,
        recorded_at: str,
    ) -> tuple[str, list[Any]]:
        if current:
            return (
                "status = 'active' AND valid_from <= ? "
                "AND (valid_to IS NULL OR valid_to > ?) "
                "AND recorded_from <= ? AND (recorded_to IS NULL OR recorded_to > ?) "
                "AND (expires_at IS NULL OR expires_at > ?)",
                [valid_at, valid_at, recorded_at, recorded_at, recorded_at],
            )
        return (
            "valid_from <= ? AND (valid_to IS NULL OR valid_to > ?) "
            "AND recorded_from <= ? AND (recorded_to IS NULL OR recorded_to > ?)",
            [valid_at, valid_at, recorded_at, recorded_at],
        )

    def claims(
        self,
        *,
        namespace: str | None = None,
        subject: str | None = None,
        predicate: str | None = None,
        scope: str | None = None,
        scopes: Sequence[str] | None = None,
        status: str | None = None,
        include_history: bool = False,
        valid_at: str | None = None,
        recorded_at: str | None = None,
        now: str | None = None,
    ) -> list[dict[str, Any]]:
        namespace = self._check_namespace(namespace)
        reference = _now(now)
        as_of = valid_at is not None or recorded_at is not None
        clauses = ["namespace = ?"]
        params: list[Any] = [namespace]
        if subject is not None:
            clauses.append("subject = ?")
            params.append(_text(subject))
        if predicate is not None:
            clauses.append("predicate = ?")
            params.append(_text(predicate))
        if scope is not None:
            clauses.append("scope = ?")
            params.append(_text(scope))
        if scopes is not None:
            values = [_text(item) for item in scopes]
            if not values:
                return []
            clauses.append("scope IN (" + ",".join("?" for _ in values) + ")")
            params.extend(values)
        if as_of:
            valid_ref = _now(valid_at) if valid_at is not None else reference
            recorded_ref = _now(recorded_at) if recorded_at is not None else reference
            sql, extra = self._visibility_sql(
                current=False, valid_at=valid_ref, recorded_at=recorded_ref
            )
            clauses.append("(" + sql + ")")
            params.extend(extra)
            if status is not None:
                clauses.append("status = ?")
                params.append(str(status))
        elif not include_history:
            if status is not None:
                clauses.append("status = ?")
                params.append(str(status))
            else:
                clauses.append("status = 'active'")
            clauses.append("valid_from <= ? AND (valid_to IS NULL OR valid_to > ?)")
            params.extend([reference, reference])
            clauses.append(
                "recorded_from <= ? AND (recorded_to IS NULL OR recorded_to > ?)"
            )
            params.extend([reference, reference])
            clauses.append("(expires_at IS NULL OR expires_at > ?)")
            params.append(reference)
        elif status is not None:
            clauses.append("status = ?")
            params.append(str(status))
        rows = self._conn.execute(
            "SELECT * FROM claims WHERE "
            + " AND ".join(clauses)
            + " ORDER BY recorded_from, id",
            params,
        ).fetchall()
        return [self._claim_row(row) for row in rows]

    def _lineage_ids(self, claim_id: str) -> list[str]:
        seen: set[str] = set()
        pending = [claim_id]
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            row = self._claim_by_id(current)
            if not row:
                continue
            seen.add(current)
            if row["supersedes_id"]:
                pending.append(str(row["supersedes_id"]))
            children = self._conn.execute(
                "SELECT id FROM claims WHERE superseded_by_id = ?", (current,)
            ).fetchall()
            pending.extend(str(child["id"]) for child in children)
        return sorted(seen)

    def lineage(self, claim_id: str) -> list[dict[str, Any]]:
        rows = []
        for identifier in self._lineage_ids(claim_id):
            row = self._claim_by_id(identifier)
            if row:
                rows.append(self._claim_row(row))
        rows.sort(key=lambda item: (item.get("recorded_from") or "", item["id"]))
        return rows

    def conflict_cases(
        self, *, namespace: str | None = None, status: str | None = None
    ) -> list[dict[str, Any]]:
        namespace = self._check_namespace(namespace)
        clauses = ["namespace = ?"]
        params: list[Any] = [namespace]
        if status:
            clauses.append("status = ?")
            params.append(status)
        rows = self._conn.execute(
            "SELECT * FROM conflict_cases WHERE "
            + " AND ".join(clauses)
            + " ORDER BY created_at, id",
            params,
        ).fetchall()
        return [_return_one(row) for row in rows]

    def resolve_conflict(self, case_id: str, action: str) -> dict[str, Any]:
        if action not in ("keep_left", "keep_right", "coexist"):
            raise ValueError("action must be keep_left, keep_right or coexist")
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM conflict_cases WHERE id = ?", (case_id,)
            ).fetchone()
            if not row:
                raise MemoryNotFoundError("Conflict case not found")
            if row["status"] != "open":
                raise MemoryConflictError("Conflict case is already resolved")
            now = _now()
            loser = None
            if action == "keep_left":
                loser = str(row["right_claim_id"])
            elif action == "keep_right":
                loser = str(row["left_claim_id"])
            with self._conn:
                if loser:
                    self._conn.execute(
                        "UPDATE claims SET status = 'retracted', valid_to = ?, recorded_to = ?, "
                        "updated_at = ? WHERE id = ?",
                        (now, now, now, loser),
                    )
                    self._mark_derived_stale(loser, now)
                self._conn.execute(
                    "UPDATE conflict_cases SET status = 'resolved', resolved_at = ? WHERE id = ?",
                    (now, case_id),
                )
                self._audit(
                    "conflict.resolve",
                    str(row["namespace"]),
                    "conflict",
                    case_id,
                    {"action": action},
                    now=now,
                )
            result = _return_one(
                self._conn.execute(
                    "SELECT * FROM conflict_cases WHERE id = ?", (case_id,)
                ).fetchone()
            )
            return result

    # -- Recall -----------------------------------------------------------

    def _visible_claim_rows(
        self,
        *,
        namespace: str,
        subject: str | None,
        scope: str | None,
        scopes: Sequence[str] | None,
        valid_at: str | None,
        recorded_at: str | None,
        include_history: bool,
        now: str,
    ) -> tuple[list[sqlite3.Row], bool]:
        as_of = valid_at is not None or recorded_at is not None
        current = not as_of and not include_history
        clauses = ["namespace = ?"]
        params: list[Any] = [namespace]
        if subject is not None:
            clauses.append("subject = ?")
            params.append(_text(subject))
        if scope is not None:
            clauses.append("scope = ?")
            params.append(_text(scope))
        if scopes is not None:
            values = [_text(item) for item in scopes]
            if not values:
                return [], current
            clauses.append("scope IN (" + ",".join("?" for _ in values) + ")")
            params.extend(values)
        if current:
            clauses.append("status = 'active'")
            sql, extra = self._visibility_sql(
                current=True, valid_at=now, recorded_at=now
            )
            clauses.append("(" + sql + ")")
            params.extend(extra)
        elif as_of:
            valid_ref = _now(valid_at) if valid_at is not None else now
            recorded_ref = _now(recorded_at) if recorded_at is not None else now
            sql, extra = self._visibility_sql(
                current=False, valid_at=valid_ref, recorded_at=recorded_ref
            )
            clauses.append("(" + sql + ")")
            params.extend(extra)
        elif not include_history:
            clauses.append("status = 'active'")
            sql, extra = self._visibility_sql(
                current=True, valid_at=now, recorded_at=now
            )
            clauses.append("(" + sql + ")")
            params.extend(extra)
        rows = self._conn.execute(
            "SELECT * FROM claims WHERE " + " AND ".join(clauses), params
        ).fetchall()
        return rows, current

    @staticmethod
    def _recency(recorded_from: str, now: str) -> float:
        try:
            recorded = datetime.fromisoformat(recorded_from)
            current = datetime.fromisoformat(now)
            days = max(0.0, (current - recorded).total_seconds() / 86400.0)
        except ValueError:
            days = 0.0
        return 1.0 / (1.0 + days / 30.0)

    @staticmethod
    def _rrf(rankings: Sequence[Sequence[str]], k: int = 60) -> dict[str, float]:
        scores: dict[str, float] = {}
        for ranking in rankings:
            for rank, identifier in enumerate(ranking, start=1):
                scores[identifier] = scores.get(identifier, 0.0) + 1.0 / (k + rank)
        return scores

    def recall(
        self,
        query: str = "",
        *,
        namespace: str | None = None,
        subject: str | None = None,
        scope: str | None = None,
        scopes: Sequence[str] | None = None,
        valid_at: str | None = None,
        recorded_at: str | None = None,
        include_history: bool = False,
        limit: int = 10,
        token_budget: int | None = None,
        now: str | None = None,
        touch: bool = True,
    ) -> list[dict[str, Any]]:
        namespace = self._check_namespace(namespace)
        try:
            limit = int(limit)
        except (TypeError, ValueError) as error:
            raise ValueError("limit must be an integer") from error
        if limit <= 0:
            return []
        reference = _now(now)
        with self._lock:
            rows, current = self._visible_claim_rows(
                namespace=namespace,
                subject=subject,
                scope=scope,
                scopes=scopes,
                valid_at=valid_at,
                recorded_at=recorded_at,
                include_history=include_history,
                now=reference,
            )
            if not rows:
                return []
            by_id = {str(row["id"]): row for row in rows}
            question = "" if query is None else str(query)
            query_tokens = _tokens(question)
            if not query_tokens:
                ordered = sorted(
                    rows,
                    key=lambda row: (
                        str(row["recorded_from"]),
                        float(row["importance"]),
                        str(row["id"]),
                    ),
                    reverse=True,
                )
                ranked = [str(row["id"]) for row in ordered]
                scores = {identifier: 1.0 for identifier in ranked}
            else:
                lexical_rank = [
                    identifier
                    for identifier in self._fts_rank(question)
                    if identifier in by_id
                ]
                if not lexical_rank:
                    overlap = []
                    for identifier, row in by_id.items():
                        content_tokens = _tokens(
                            str(row["subject"]) + " " + str(row["predicate"]) + " " + str(row["value"]) + " " + str(row["text"])
                        )
                        if not content_tokens:
                            continue
                        score = len(query_tokens & content_tokens) / max(1, len(query_tokens))
                        if score > 0:
                            overlap.append((score, identifier))
                    overlap.sort(reverse=True)
                    lexical_rank = [identifier for _, identifier in overlap]
                query_vector = _embed(question, self.embedding_dimensions)
                dense_scores: list[tuple[float, str]] = []
                for identifier, row in by_id.items():
                    content_text = str(row["text"])
                    # The offline hashed embedding is lexical, not semantic.  A
                    # shared token keeps unrelated hash collisions out of the
                    # dense channel; a provider-backed embedder can replace this
                    # gate together with _embed().
                    if not (query_tokens & _tokens(content_text)):
                        continue
                    vector = _vector_from_bytes(row["embedding"])
                    if not vector:
                        vector = _embed(content_text, self.embedding_dimensions)
                    similarity = _cosine(query_vector, vector)
                    if similarity >= 0.25:
                        dense_scores.append((similarity, identifier))
                dense_scores.sort(reverse=True)
                dense_rank = [identifier for _, identifier in dense_scores]
                scores = self._rrf([lexical_rank, dense_rank])
                ranked = [
                    identifier
                    for identifier in sorted(
                        scores, key=lambda item: (scores[item], item), reverse=True
                    )
                ]
                boosted: dict[str, float] = {}
                ranked_rows = [by_id[identifier] for identifier in ranked]
                for row in ranked_rows:
                    identifier = str(row["id"])
                    activation = float(row["importance_activation"] or 0.0)
                    usefulness = max(0.0, float(row["usefulness"] or 0.0))
                    boost = (
                        0.20 * float(row["importance"] or 0.0)
                        + 0.10 * self._recency(str(row["recorded_from"]), reference)
                        + 0.10 * min(1.0, usefulness / 5.0)
                        + 0.10 * activation
                    )
                    boosted[identifier] = scores[identifier] * (1.0 + boost)
                scores = boosted
                ranked = sorted(scores, key=lambda item: (scores[item], item), reverse=True)
            selected: list[dict[str, Any]] = []
            used_tokens = 0
            for identifier in ranked:
                if len(selected) >= limit:
                    break
                result = self._claim_row(by_id[identifier])
                result["score"] = scores.get(identifier, 0.0)
                result["evidence"] = self._claim_evidence(identifier)
                if token_budget is not None:
                    cost = _estimate_tokens(result["text"])
                    if used_tokens + cost > int(token_budget):
                        continue
                    used_tokens += cost
                selected.append(result)
            if touch and current and selected:
                with self._conn:
                    for item in selected:
                        self._conn.execute(
                            "UPDATE claims SET access_count = access_count + 1, "
                            "last_accessed_at = ?, importance_activation = MIN(1.0, "
                            "importance_activation + 0.02), updated_at = ? WHERE id = ?",
                            (reference, reference, item["id"]),
                        )
            return selected

    def recall_packet(
        self,
        query: str = "",
        *,
        namespace: str | None = None,
        subject: str | None = None,
        scope: str | None = None,
        scopes: Sequence[str] | None = None,
        valid_at: str | None = None,
        recorded_at: str | None = None,
        include_history: bool = False,
        limit: int = 10,
        token_budget: int = 1200,
        now: str | None = None,
    ) -> dict[str, Any]:
        items = self.recall(
            query,
            namespace=namespace,
            subject=subject,
            scope=scope,
            scopes=scopes,
            valid_at=valid_at,
            recorded_at=recorded_at,
            include_history=include_history,
            limit=limit,
            token_budget=token_budget,
            now=now,
        )
        lines: list[str] = []
        used = 0
        selected: list[dict[str, Any]] = []
        for item in items:
            evidence = item.get("evidence") or []
            evidence_text = ""
            if evidence:
                evidence_text = " [evidence: " + "; ".join(
                    str(entry.get("content", ""))[:200] for entry in evidence[:2]
                ) + "]"
            line = "- " + str(item.get("text", "")) + evidence_text
            cost = _estimate_tokens(line)
            if used + cost > token_budget:
                break
            lines.append(line)
            used += cost
            selected.append(item)
        return {
            "items": selected,
            "text": "\n".join(lines),
            "token_count": used,
            "abstained": not selected,
        }

    # -- Feedback and lifecycle ------------------------------------------

    def feedback(self, claim_id: str, *, helpful: bool = True, weight: float = 1.0) -> dict[str, Any]:
        weight = abs(float(weight))
        delta = weight if helpful else -weight
        with self._lock:
            row = self._claim_by_id(claim_id)
            if not row:
                raise MemoryNotFoundError("Claim not found")
            now = _now()
            with self._conn:
                self._conn.execute(
                    "UPDATE claims SET usefulness = MAX(-5.0, MIN(5.0, usefulness + ?)), "
                    "updated_at = ? WHERE id = ?",
                    (delta, now, claim_id),
                )
                self._audit(
                    "claim.feedback",
                    str(row["namespace"]),
                    "claim",
                    claim_id,
                    {"helpful": bool(helpful), "weight": weight},
                    now=now,
                )
            return self.claim(claim_id)

    def _tombstone(
        self,
        object_type: str,
        object_id: str,
        namespace: str | None,
        *,
        reason: str,
        alias_key: str | None = None,
        detail: Mapping[str, Any] | None = None,
        now: str | None = None,
    ) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO tombstones(object_type, object_id, namespace, deleted_at, "
            "reason, alias_key, detail_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                object_type,
                object_id,
                namespace,
                now or _now(),
                reason,
                alias_key,
                json.dumps(dict(detail or {}), ensure_ascii=False),
            ),
        )

    def _mark_derived_stale(self, claim_id: str, now: str) -> None:
        pending = [("claim", claim_id)]
        seen: set[tuple[str, str]] = set()
        while pending:
            source_type, source_id = pending.pop()
            if (source_type, source_id) in seen:
                continue
            seen.add((source_type, source_id))
            rows = self._conn.execute(
                "SELECT d.id, d.kind FROM derivation_sources ds "
                "JOIN derivations d ON d.id = ds.derivation_id "
                "WHERE ds.source_type = ? AND ds.source_id = ?",
                (source_type, source_id),
            ).fetchall()
            for row in rows:
                derivation_id = str(row["id"])
                self._conn.execute(
                    "UPDATE derivations SET status = 'stale', updated_at = ? "
                    "WHERE id = ? AND status = 'active'",
                    (now, derivation_id),
                )
                pending.append(("derivation", derivation_id))

    def forget(self, claim_id: str, *, include_history: bool = False) -> bool:
        with self._lock:
            row = self._claim_by_id(claim_id)
            if not row:
                return False
            target_ids = self._lineage_ids(claim_id) if include_history else [claim_id]
            now = _now()
            deleted = 0
            with self._conn:
                for target in target_ids:
                    current = self._claim_by_id(target)
                    if not current:
                        continue
                    namespace = str(current["namespace"])
                    event_ids = [
                        str(item["event_id"])
                        for item in self._conn.execute(
                            "SELECT event_id FROM evidence WHERE claim_id = ?", (target,)
                        ).fetchall()
                    ]
                    self._tombstone(
                        "claim",
                        target,
                        namespace,
                        reason="explicit_forget",
                        alias_key=str(current["fact_hash"]),
                        detail={"subject": current["subject"], "predicate": current["predicate"]},
                        now=now,
                    )
                    self._mark_derived_stale(target, now)
                    self._conn.execute("DELETE FROM evidence WHERE claim_id = ?", (target,))
                    self._conn.execute(
                        "DELETE FROM conflict_cases WHERE left_claim_id = ? OR right_claim_id = ?",
                        (target, target),
                    )
                    self._conn.execute("DELETE FROM claims WHERE id = ?", (target,))
                    self._fts_delete(target)
                    deleted += 1
                    for event_id in event_ids:
                        still_used = self._conn.execute(
                            "SELECT 1 FROM evidence WHERE event_id = ? LIMIT 1", (event_id,)
                        ).fetchone()
                        if still_used:
                            continue
                        event = self._conn.execute(
                            "SELECT * FROM events WHERE id = ?", (event_id,)
                        ).fetchone()
                        if event:
                            self._tombstone(
                                "event",
                                event_id,
                                namespace,
                                reason="orphaned_by_forget",
                                alias_key=event["idempotency_key"],
                                detail={"claim_id": target},
                                now=now,
                            )
                            self._conn.execute("DELETE FROM events WHERE id = ?", (event_id,))
                    self._audit(
                        "claim.forget",
                        namespace,
                        "claim",
                        target,
                        {"lineage": include_history},
                        now=now,
                    )
            return deleted > 0

    def _archive_row(self, row: sqlite3.Row, now: str, reason: str) -> None:
        claim_id = str(row["id"])
        self._conn.execute(
            "UPDATE claims SET status = 'archived', recorded_to = ?, archived_at = ?, "
            "updated_at = ?, embedding = NULL WHERE id = ?",
            (now, now, now, claim_id),
        )
        self._mark_derived_stale(claim_id, now)
        self._audit(
            "claim.archive",
            str(row["namespace"]),
            "claim",
            claim_id,
            {"reason": reason},
            now=now,
        )

    def archive(self, claim_id: str) -> bool:
        with self._lock:
            row = self._claim_by_id(claim_id)
            if not row or row["status"] in ("archived", "retracted"):
                return False
            with self._conn:
                self._archive_row(row, _now(), "manual_archive")
            return True

    def maintain(
        self,
        *,
        now: str | None = None,
        half_life_days: float = 30.0,
        archive_after_days: float = 90.0,
        min_activation: float = 0.05,
    ) -> dict[str, int]:
        reference = _now(now)
        current = datetime.fromisoformat(reference)
        expired = 0
        archived = 0
        scanned = 0
        with self._lock, self._conn:
            rows = self._conn.execute(
                "SELECT * FROM claims WHERE status = 'active'"
            ).fetchall()
            for row in rows:
                scanned += 1
                expires_at = row["expires_at"]
                if expires_at and expires_at <= reference:
                    self._conn.execute(
                        "UPDATE claims SET status = 'expired', valid_to = ?, recorded_to = ?, "
                        "updated_at = ? WHERE id = ?",
                        (expires_at, reference, reference, row["id"]),
                    )
                    self._mark_derived_stale(str(row["id"]), reference)
                    expired += 1
                    continue
                last_seen = row["last_accessed_at"] or row["created_at"]
                try:
                    idle_days = max(
                        0.0,
                        (current - datetime.fromisoformat(str(last_seen))).total_seconds()
                        / 86400.0,
                    )
                except ValueError:
                    idle_days = 0.0
                activation = (
                    float(row["importance"] or 0.0)
                    * (0.5 ** (idle_days / max(0.01, half_life_days)))
                    + min(0.2, int(row["access_count"] or 0) * 0.02)
                    + max(0.0, float(row["usefulness"] or 0.0)) * 0.02
                )
                activation = max(0.0, min(1.0, activation))
                self._conn.execute(
                    "UPDATE claims SET importance_activation = ?, updated_at = ? WHERE id = ?",
                    (activation, reference, row["id"]),
                )
                if idle_days > archive_after_days and activation < min_activation:
                    self._archive_row(row, reference, "decay")
                    archived += 1
        return {"scanned": scanned, "expired": expired, "archived": archived}

    # -- Observations and Mental Models ----------------------------------

    def _validate_source_claims(
        self, namespace: str, ids: Sequence[str], now: str
    ) -> list[str]:
        result = []
        for identifier in dict.fromkeys(str(item) for item in ids):
            row = self._claim_by_id(identifier)
            if not row or row["namespace"] != namespace:
                raise MemoryNotFoundError("Source Claim not found: " + identifier)
            if row["status"] != "active":
                raise MemoryConflictError("Source Claim is not active: " + identifier)
            if row["valid_to"] and row["valid_to"] <= now:
                raise MemoryConflictError("Source Claim is no longer valid: " + identifier)
            result.append(identifier)
        return result

    def _validate_source_derivations(
        self, namespace: str, ids: Sequence[str]
    ) -> list[str]:
        result = []
        for identifier in dict.fromkeys(str(item) for item in ids):
            row = self._conn.execute(
                "SELECT * FROM derivations WHERE id = ? AND namespace = ?",
                (identifier, namespace),
            ).fetchone()
            if not row:
                raise MemoryNotFoundError("Source derivation not found: " + identifier)
            if row["status"] != "active":
                raise MemoryConflictError("Source derivation is not active: " + identifier)
            result.append(identifier)
        return result

    def _add_derivation(
        self,
        kind: str,
        text: str,
        source_ids: Sequence[str],
        source_type: str,
        namespace: str | None,
    ) -> dict[str, Any]:
        namespace = self._check_namespace(namespace)
        content = _text(text)
        if kind not in ("observation", "mental_model"):
            raise ValueError("kind must be observation or mental_model")
        if not content:
            raise ValueError("Derivation text must be non-empty")
        now = _now()
        identifier = self._new_id("derivation")
        with self._lock:
            if source_type == "claim":
                sources = self._validate_source_claims(namespace, source_ids, now)
            else:
                sources = self._validate_source_derivations(namespace, source_ids)
            if len(sources) < 1:
                raise ValueError("At least one source is required")
            with self._conn:
                self._conn.execute(
                    "INSERT INTO derivations(id, namespace, kind, text, status, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 'active', ?, ?)",
                    (identifier, namespace, kind, content, now, now),
                )
                for source in sources:
                    self._conn.execute(
                        "INSERT INTO derivation_sources(derivation_id, source_type, source_id) "
                        "VALUES (?, ?, ?)",
                        (identifier, source_type, source),
                    )
                self._audit(
                    "derivation.add",
                    namespace,
                    "derivation",
                    identifier,
                    {"kind": kind, "sources": len(sources)},
                    now=now,
                )
            return self.derivation(identifier)

    def derive_observation(
        self, text: str, claim_ids: Sequence[str], *, namespace: str | None = None
    ) -> dict[str, Any]:
        return self._add_derivation(
            "observation", text, claim_ids, "claim", namespace
        )

    def derive_mental_model(
        self, text: str, observation_ids: Sequence[str], *, namespace: str | None = None
    ) -> dict[str, Any]:
        return self._add_derivation(
            "mental_model", text, observation_ids, "derivation", namespace
        )

    def derivation(self, derivation_id: str) -> dict[str, Any]:
        row = self._conn.execute(
            "SELECT * FROM derivations WHERE id = ?", (derivation_id,)
        ).fetchone()
        if not row:
            raise MemoryNotFoundError("Derivation not found")
        result = _return_one(row)
        result["sources"] = [
            _return_one(item)
            for item in self._conn.execute(
                "SELECT source_type, source_id FROM derivation_sources WHERE derivation_id = ?",
                (derivation_id,),
            ).fetchall()
        ]
        return result

    def derivations(
        self,
        *,
        namespace: str | None = None,
        kind: str | None = None,
        include_stale: bool = False,
    ) -> list[dict[str, Any]]:
        namespace = self._check_namespace(namespace)
        clauses = ["namespace = ?"]
        params: list[Any] = [namespace]
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if not include_stale:
            clauses.append("status = 'active'")
        rows = self._conn.execute(
            "SELECT * FROM derivations WHERE "
            + " AND ".join(clauses)
            + " ORDER BY created_at, id",
            params,
        ).fetchall()
        return [_return_one(row) for row in rows]

    # -- Experience: Episode / Trace / Policy ----------------------------

    def create_episode(
        self,
        goal: str,
        *,
        namespace: str | None = None,
        started_at: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> str:
        namespace = self._check_namespace(namespace)
        goal_text = _text(goal)
        if not goal_text:
            raise ValueError("Episode goal must be non-empty")
        now = _now(started_at)
        identifier = self._new_id("episode")
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO episodes(id, namespace, goal, status, started_at, recorded_at, metadata_json) "
                "VALUES (?, ?, ?, 'running', ?, ?, ?)",
                (identifier, namespace, goal_text, now, now, json.dumps(dict(metadata or {}), ensure_ascii=False)),
            )
            self._audit("episode.start", namespace, "episode", identifier, now=now)
        return identifier

    def append_trace(
        self,
        episode_id: str,
        action: str,
        observation: str,
        *,
        reward: float | None = None,
        recorded_at: str | None = None,
    ) -> str:
        action_text = _text(action)
        observation_text = _text(observation)
        if not action_text or not observation_text:
            raise ValueError("Trace action and observation must be non-empty")
        with self._lock:
            episode = self._conn.execute(
                "SELECT * FROM episodes WHERE id = ?", (episode_id,)
            ).fetchone()
            if not episode:
                raise MemoryNotFoundError("Episode not found")
            if episode["status"] != "running":
                raise MemoryConflictError("Episode is not running")
            now = _now(recorded_at)
            identifier = self._new_id("trace")
            with self._conn:
                self._conn.execute(
                    "INSERT INTO traces(id, episode_id, action, observation, reward, recorded_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        identifier,
                        episode_id,
                        action_text,
                        observation_text,
                        None if reward is None else float(reward),
                        now,
                    ),
                )
                self._audit(
                    "episode.trace", str(episode["namespace"]), "trace", identifier,
                    {"episode_id": episode_id}, now=now,
                )
        return identifier

    def finish_episode(
        self,
        episode_id: str,
        outcome: str,
        *,
        reward: float = 0.0,
        status: str = "completed",
        ended_at: str | None = None,
    ) -> dict[str, Any]:
        if status not in ("completed", "failed", "cancelled"):
            raise ValueError("Episode status must be completed, failed or cancelled")
        with self._lock:
            episode = self._conn.execute(
                "SELECT * FROM episodes WHERE id = ?", (episode_id,)
            ).fetchone()
            if not episode:
                raise MemoryNotFoundError("Episode not found")
            if episode["status"] != "running":
                raise MemoryConflictError("Episode is not running")
            now = _now(ended_at)
            with self._conn:
                self._conn.execute(
                    "UPDATE episodes SET status = ?, outcome = ?, reward = ?, ended_at = ? "
                    "WHERE id = ?",
                    (status, _text(outcome), float(reward), now, episode_id),
                )
                self._audit(
                    "episode.finish", str(episode["namespace"]), "episode", episode_id,
                    {"status": status, "reward": float(reward)}, now=now,
                )
            return self.episode(episode_id)

    def episode(self, episode_id: str, *, include_traces: bool = True) -> dict[str, Any]:
        row = self._conn.execute(
            "SELECT * FROM episodes WHERE id = ?", (episode_id,)
        ).fetchone()
        if not row:
            raise MemoryNotFoundError("Episode not found")
        result = _return_one(row)
        result["metadata"] = json.loads(result.pop("metadata_json") or "{}")
        if include_traces:
            result["traces"] = [
                _return_one(item)
                for item in self._conn.execute(
                    "SELECT * FROM traces WHERE episode_id = ? ORDER BY recorded_at, id",
                    (episode_id,),
                ).fetchall()
            ]
        return result

    def episodes(
        self, *, namespace: str | None = None, status: str | None = None
    ) -> list[dict[str, Any]]:
        namespace = self._check_namespace(namespace)
        clauses = ["namespace = ?"]
        params: list[Any] = [namespace]
        if status:
            clauses.append("status = ?")
            params.append(status)
        return [
            _return_one(item)
            for item in self._conn.execute(
                "SELECT * FROM episodes WHERE "
                + " AND ".join(clauses)
                + " ORDER BY started_at, id",
                params,
            ).fetchall()
        ]

    def induce_policy(
        self,
        text: str,
        episode_ids: Sequence[str],
        *,
        namespace: str | None = None,
        conditions: Mapping[str, Any] | None = None,
        action: str | None = None,
        confidence: float | None = None,
    ) -> dict[str, Any]:
        namespace = self._check_namespace(namespace)
        policy_text = _text(text)
        if not policy_text:
            raise ValueError("Policy text must be non-empty")
        episodes = []
        for identifier in dict.fromkeys(str(item) for item in episode_ids):
            row = self._conn.execute(
                "SELECT * FROM episodes WHERE id = ? AND namespace = ?",
                (identifier, namespace),
            ).fetchone()
            if not row:
                raise MemoryNotFoundError("Episode not found: " + identifier)
            if row["status"] != "completed":
                raise MemoryConflictError("Only completed episodes can support a policy")
            episodes.append(row)
        if len(episodes) < 2:
            raise ValueError("At least two completed episodes are required")
        rewards = [float(row["reward"] or 0.0) for row in episodes]
        if min(rewards) < 0:
            raise MemoryConflictError("Negative episode reward does not support a policy")
        score = sum(rewards) / len(rewards) if rewards else 0.0
        confidence = (
            max(0.0, min(1.0, score))
            if confidence is None
            else max(0.0, min(1.0, float(confidence)))
        )
        identifier = self._new_id("policy")
        now = _now()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO policies(id, namespace, text, conditions_json, action, confidence, "
                "status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'active', ?)",
                (
                    identifier,
                    namespace,
                    policy_text,
                    json.dumps(dict(conditions or {}), ensure_ascii=False),
                    _text(action) if action else None,
                    confidence,
                    now,
                ),
            )
            for row in episodes:
                self._conn.execute(
                    "INSERT INTO policy_sources(policy_id, episode_id) VALUES (?, ?)",
                    (identifier, str(row["id"])),
                )
            self._audit(
                "policy.induce", namespace, "policy", identifier,
                {"episodes": len(episodes), "confidence": confidence}, now=now,
            )
        return self.policy(identifier)

    def policy(self, policy_id: str) -> dict[str, Any]:
        row = self._conn.execute(
            "SELECT * FROM policies WHERE id = ?", (policy_id,)
        ).fetchone()
        if not row:
            raise MemoryNotFoundError("Policy not found")
        result = _return_one(row)
        result["conditions"] = json.loads(result.pop("conditions_json") or "{}")
        result["episode_ids"] = [
            str(item["episode_id"])
            for item in self._conn.execute(
                "SELECT episode_id FROM policy_sources WHERE policy_id = ?", (policy_id,)
            ).fetchall()
        ]
        return result

    def policies(
        self, *, namespace: str | None = None, include_retired: bool = False
    ) -> list[dict[str, Any]]:
        namespace = self._check_namespace(namespace)
        clauses = ["namespace = ?"]
        params: list[Any] = [namespace]
        if not include_retired:
            clauses.append("status = 'active'")
        rows = self._conn.execute(
            "SELECT * FROM policies WHERE "
            + " AND ".join(clauses)
            + " ORDER BY created_at, id",
            params,
        ).fetchall()
        result = []
        for row in rows:
            item = _return_one(row)
            item["conditions"] = json.loads(item.pop("conditions_json") or "{}")
            result.append(item)
        return result

    def retire_policy(self, policy_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM policies WHERE id = ?", (policy_id,)
            ).fetchone()
            if not row or row["status"] != "active":
                return False
            now = _now()
            with self._conn:
                self._conn.execute(
                    "UPDATE policies SET status = 'retired', retired_at = ? WHERE id = ?",
                    (now, policy_id),
                )
                self._audit(
                    "policy.retire", str(row["namespace"]), "policy", policy_id, now=now
                )
            return True

    # -- Explanation and operational stats -------------------------------

    def explain(self, claim_id: str) -> dict[str, Any]:
        claim = self.claim(claim_id)
        conflicts = [
            _return_one(row)
            for row in self._conn.execute(
                "SELECT * FROM conflict_cases WHERE left_claim_id = ? OR right_claim_id = ? "
                "ORDER BY created_at",
                (claim_id, claim_id),
            ).fetchall()
        ]
        derivations = [
            _return_one(row)
            for row in self._conn.execute(
                "SELECT DISTINCT d.* FROM derivations d JOIN derivation_sources ds "
                "ON ds.derivation_id = d.id WHERE ds.source_type = 'claim' AND ds.source_id = ? "
                "ORDER BY d.created_at",
                (claim_id,),
            ).fetchall()
        ]
        return {
            "claim": claim,
            "evidence": claim.get("evidence", []),
            "lineage": self.lineage(claim_id),
            "conflicts": conflicts,
            "derivations": derivations,
        }

    def stats(self, *, namespace: str | None = None) -> dict[str, Any]:
        namespace = self._check_namespace(namespace)
        result = {"namespace": namespace}
        for table, key in (
            ("events", "events"),
            ("claims", "claims"),
            ("evidence", "evidence"),
            ("derivations", "derivations"),
            ("episodes", "episodes"),
            ("traces", "traces"),
            ("policies", "policies"),
            ("tombstones", "tombstones"),
        ):
            if table in ("claims", "events", "episodes", "policies", "derivations"):
                if table == "claims":
                    sql = "SELECT status, COUNT(*) AS count FROM claims WHERE namespace = ? GROUP BY status"
                elif table == "events":
                    sql = "SELECT COUNT(*) AS count FROM events WHERE namespace = ?"
                elif table == "episodes":
                    sql = "SELECT COUNT(*) AS count FROM episodes WHERE namespace = ?"
                elif table == "policies":
                    sql = "SELECT COUNT(*) AS count FROM policies WHERE namespace = ?"
                else:
                    sql = "SELECT COUNT(*) AS count FROM derivations WHERE namespace = ?"
                rows = self._conn.execute(sql, (namespace,)).fetchall()
                if table == "claims":
                    result[key] = {str(row["status"]): int(row["count"]) for row in rows}
                else:
                    result[key] = int(rows[0]["count"])
            elif table == "evidence":
                result[key] = int(
                    self._conn.execute(
                        "SELECT COUNT(*) AS count FROM evidence e JOIN claims c ON c.id = e.claim_id "
                        "WHERE c.namespace = ?",
                        (namespace,),
                    ).fetchone()["count"]
                )
            elif table == "traces":
                result[key] = int(
                    self._conn.execute(
                        "SELECT COUNT(*) AS count FROM traces t JOIN episodes e ON e.id = t.episode_id "
                        "WHERE e.namespace = ?",
                        (namespace,),
                    ).fetchone()["count"]
                )
            elif table == "tombstones":
                result[key] = int(
                    self._conn.execute(
                        "SELECT COUNT(*) AS count FROM tombstones WHERE namespace = ?",
                        (namespace,),
                    ).fetchone()["count"]
                )
        result["fts"] = bool(self._fts)
        return result

    def audit(
        self, *, namespace: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        namespace = self._check_namespace(namespace)
        rows = self._conn.execute(
            "SELECT * FROM audit_log WHERE namespace = ? ORDER BY id DESC LIMIT ?",
            (namespace, int(limit)),
        ).fetchall()
        result = []
        for row in rows:
            item = _return_one(row)
            item["detail"] = json.loads(item.pop("detail_json") or "{}")
            result.append(item)
        return result
