"""Tests for the isolated local HL-Mem core and approved-role adapter.

The current Studio / Team / Agent runtime must not import any of these modules.
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from miniagent.hl_mem_core import (
    HlMemCore,
    MemoryAdmissionError,
    MemoryConflictError,
    MemoryDeletedError,
    MemoryNotFoundError,
)
from miniagent.memory_backend import RoleMemoryStore, create_role_memory
from miniagent.hl_mem_core_memory import HlMemCoreRoleMemoryStore


class LocalHlMemCoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.core = HlMemCore(Path(self.tmp.name) / "core.sqlite3")
        self.addCleanup(self.core.close)

    def event(self, text, *, origin="user", session="interactive", key=None, at=None):
        return self.core.ingest_event(
            text,
            origin_class=origin,
            session_kind=session,
            actor="user",
            idempotency_key=key,
            recorded_at=at,
        )

    def claim(self, value, event_id, *, subject="alice", predicate="role", **kwargs):
        return self.core.add_claim(
            subject,
            predicate,
            value,
            text=kwargs.pop("text", None),
            evidence_event_ids=[event_id],
            **kwargs,
        )

    def test_events_are_immutable_and_idempotent(self):
        first = self.event("hello", key="same")
        second = self.event("hello", key="same")
        self.assertEqual(first, second)
        self.assertEqual(len(self.core.events()), 1)
        self.assertEqual(self.core.event(first)["content"], "hello")
        self.assertEqual(
            self.core.event(first)["origin_class"],
            "user",
        )

    def test_claim_requires_evidence_and_rejects_secrets(self):
        with self.assertRaises(MemoryAdmissionError):
            self.core.add_claim("alice", "role", "x")
        secret_event = self.event("password: hunter2")
        with self.assertRaises(MemoryAdmissionError):
            self.claim("password: hunter2", secret_event)

    def test_exact_and_near_copy_deduplication_keeps_evidence(self):
        first_event = self.event("Use SQLite for job state.")
        second_event = self.event("Use SQLite for the job state.")
        first = self.claim("Use SQLite for job state.", first_event)
        exact = self.claim("Use SQLite for job state.", second_event)
        near = self.claim("Use SQLite for the job state.", self.event("again"))
        self.assertEqual(exact["deduplicated"], "exact")
        self.assertEqual(near["deduplicated"], "near_copy")
        self.assertEqual(first["id"], near["id"])
        self.assertEqual(len(self.core.claim(first["id"])["evidence"]), 3)

    def test_supersede_preserves_dual_time_history(self):
        old_event = self.event("old", at="2026-01-01T00:00:00")
        new_event = self.event("new", at="2026-02-01T00:00:00")
        old = self.claim(
            "engineer",
            old_event,
            recorded_at="2026-01-01T00:00:00",
            valid_from="2026-01-01T00:00:00",
            conflict_policy="coexist",
        )
        new = self.claim(
            "designer",
            new_event,
            recorded_at="2026-02-01T00:00:00",
            valid_from="2026-02-01T00:00:00",
            conflict_policy="supersede",
        )
        self.assertEqual(self.core.claim(old["id"])["status"], "superseded")
        self.assertEqual(self.core.claim(new["id"])["status"], "active")
        current = self.core.claims(subject="alice", now="2026-02-02T00:00:00")
        self.assertEqual([item["id"] for item in current], [new["id"]])
        historical = self.core.claims(
            subject="alice",
            valid_at="2026-01-15T00:00:00",
            recorded_at="2026-01-15T00:00:00",
        )
        self.assertEqual([item["id"] for item in historical], [old["id"]])
        lineage = self.core.lineage(new["id"])
        self.assertEqual({item["id"] for item in lineage}, {old["id"], new["id"]})
        explained = self.core.explain(new["id"])
        self.assertEqual(len(explained["evidence"]), 1)

    def test_open_conflict_can_be_resolved_explicitly(self):
        left = self.claim("left", self.event("left"), recorded_at="2026-01-01T00:00:00")
        right = self.claim("right", self.event("right"), recorded_at="2026-01-02T00:00:00")
        cases = self.core.conflict_cases(status="open")
        self.assertEqual(len(cases), 1)
        resolved = self.core.resolve_conflict(cases[0]["id"], "keep_left")
        self.assertEqual(resolved["status"], "resolved")
        current = self.core.claims(subject="alice", now="2026-02-01T00:00:00")
        self.assertEqual([item["id"] for item in current], [left["id"]])
        self.assertEqual(self.core.claim(right["id"])["status"], "retracted")

    def test_observation_and_mental_model_become_stale_with_source(self):
        first = self.claim("a", self.event("a"))
        second = self.claim("b", self.event("b"))
        observation = self.core.derive_observation(
            "Both facts matter", [first["id"], second["id"]]
        )
        model = self.core.derive_mental_model(
            "Working model", [observation["id"]]
        )
        self.core.archive(first["id"])
        self.assertEqual(
            self.core.derivation(observation["id"])["status"], "stale"
        )
        self.assertEqual(self.core.derivation(model["id"])["status"], "stale")
        self.assertEqual(self.core.derivations(), [])
        self.assertEqual(
            len(self.core.derivations(include_stale=True)), 2
        )

    def test_hybrid_recall_and_evidence_packet(self):
        self.claim("SQLite stores job state", self.event("SQLite stores job state"))
        self.claim("Chromium checks pages", self.event("Chromium checks pages"))
        hits = self.core.recall("SQLite")
        self.assertEqual(len(hits), 1)
        self.assertIn("SQLite", hits[0]["text"])
        self.assertIn("score", hits[0])
        self.assertIn("evidence", hits[0])
        packet = self.core.recall_packet("SQLite", token_budget=1)
        self.assertTrue(packet["abstained"])

    def test_forget_is_physical_and_blocks_tombstoned_replay(self):
        event_id = self.event("forget me", key="remembered_once")
        claim = self.claim("forget me", event_id)
        self.assertTrue(self.core.forget(claim["id"]))
        with self.assertRaises(MemoryNotFoundError):
            self.core.claim(claim["id"])
        self.assertEqual(self.core.recall("forget"), [])
        self.assertEqual(self.core.events(), [])
        with self.assertRaises(MemoryDeletedError):
            self.event("again", key="remembered_once")
        self.assertFalse(self.core.forget(claim["id"]))
        self.assertGreaterEqual(self.core.stats()["tombstones"], 2)

    def test_ttl_and_decay_archive_are_maintained(self):
        expiring = self.claim(
            "ephemeral",
            self.event("ephemeral", at="2026-01-01T00:00:00"),
            recorded_at="2026-01-01T00:00:00",
            ttl_seconds=1,
        )
        old = self.claim(
            "stale low value",
            self.event("stale low", at="2026-01-01T00:00:00"),
            recorded_at="2026-01-01T00:00:00",
            importance=0.01,
            conflict_policy="coexist",
        )
        result = self.core.maintain(
            now="2026-06-01T00:00:00",
            archive_after_days=30,
            min_activation=0.05,
        )
        self.assertEqual(result["expired"], 1)
        self.assertEqual(result["archived"], 1)
        self.assertEqual(self.core.claim(expiring["id"])["status"], "expired")
        self.assertEqual(self.core.claim(old["id"])["status"], "archived")
        self.assertEqual(self.core.recall("stale"), [])

    def test_episode_trace_policy_experience_channel(self):
        first = self.core.create_episode("repair the ledger")
        self.core.append_trace(first, "inspect", "found split record")
        self.core.finish_episode(first, "fixed", reward=0.8)
        second = self.core.create_episode("repair the ledger again")
        self.core.append_trace(second, "verify", "checks pass")
        self.core.finish_episode(second, "fixed", reward=0.6)
        policy = self.core.induce_policy(
            "Inspect the ledger before editing",
            [first, second],
            action="inspect",
        )
        self.assertGreater(policy["confidence"], 0)
        self.assertEqual(len(policy["episode_ids"]), 2)
        self.assertIn(policy["id"], {item["id"] for item in self.core.policies()})
        self.assertTrue(self.core.retire_policy(policy["id"]))
        self.assertNotIn(policy["id"], {item["id"] for item in self.core.policies()})
        self.assertIn(
            policy["id"],
            {item["id"] for item in self.core.policies(include_retired=True)},
        )
        with self.assertRaises(ValueError):
            self.core.induce_policy("too few", [first])


class HlMemCoreRoleMemoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_factory_switches_to_local_core_and_keeps_contract(self):
        store = create_role_memory("hl_mem_core", root=str(self.root))
        self.addCleanup(store.close)
        self.assertIsInstance(store, HlMemCoreRoleMemoryStore)
        self.assertIsInstance(store, RoleMemoryStore)
        self.assertTrue(store.health())
        first = store.remember(
            "dev",
            {
                "id": "db",
                "text": "Use SQLite for job state",
                "scope": "general",
                "kind": "memory",
            },
        )
        self.assertEqual(first["revision"], 1)
        same = store.remember(
            "dev",
            {"id": "db", "text": "Use SQLite for job state"},
        )
        self.assertEqual(same["revision"], 1)
        updated = store.remember(
            "dev", {"id": "db", "text": "Use SQLite for durable job state"}
        )
        self.assertEqual(updated["revision"], 2)
        self.assertEqual(store.entries("dev")[0]["text"], "Use SQLite for durable job state")
        self.assertEqual(store.recall("dev", "durable")[0]["id"], "db")
        self.assertEqual(store.recall("dev", "unrelated"), [])
        with self.assertRaises(ValueError):
            store.remember(
                "dev",
                {"id": "db", "text": "different", "kind": "skill"},
            )
        self.assertTrue(store.forget("dev", "db"))
        self.assertEqual(store.entries("dev"), [])
        self.assertFalse(store.forget("dev", "db"))

    def test_group_scopes_are_visible_like_the_other_backends(self):
        store = create_role_memory("hl_mem", root=str(self.root))
        self.addCleanup(store.close)
        store.remember("dev", {"id": "general", "text": "General rule"})
        store.remember(
            "dev",
            {"id": "g1", "text": "Group one rule", "scope": "group:g1"},
        )
        self.assertEqual(
            {item["id"] for item in store.entries("dev", group="g1")},
            {"general", "g1"},
        )
        self.assertEqual(
            {item["id"] for item in store.entries("dev", group="g2")},
            {"general"},
        )

    def test_current_studio_does_not_import_the_core(self):
        repo = Path(__file__).resolve().parents[1]
        code = (
            "import sys; import miniagent.studio; "
            "print('miniagent.hl_mem_core' in sys.modules, "
            "'miniagent.hl_mem_core_memory' in sys.modules, "
            "'miniagent.memory_backend' in sys.modules)"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(repo),
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        self.assertEqual(result.stdout.strip(), "False False False")


if __name__ == "__main__":
    unittest.main()
