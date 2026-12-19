"""Tests for the isolated approved-role-memory backend contract.

These tests do not exercise Studio or change its prompts, tools or settings.
They verify that the factory can switch the approved-view implementation and
that HL-Mem is used only through the new adapter.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from miniagent.hl_mem_memory import HlMemRoleMemoryStore
from miniagent.jsonl_memory import JsonlRoleMemoryStore
from miniagent.memory_backend import (
    MemoryBackendError,
    RoleMemoryStore,
    create_role_memory,
)
from miniagent.roles import Roles


class _FakeHlMemHandler(BaseHTTPRequestHandler):
    server_version = "FakeHlMem/1"

    def log_message(self, *_args):
        return

    def _body(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        if not length:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def _send(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/healthz":
            self._send(200 if self.server.healthy else 503, {"status": "ok" if self.server.healthy else "down"})
            return
        self._send(404, {"detail": "not found"})

    def do_POST(self):
        body = self._body()
        self.server.requests.append(("POST", self.path, dict(self.headers), body))
        if self.path == "/v1/memories":
            if self.server.fail_write:
                self._send(500, {"detail": "write unavailable"})
                return
            key = self.headers.get("Idempotency-Key") or body.get("idempotency_key")
            if key and key in self.server.idempotency:
                self._send(200, {"id": self.server.idempotency[key], "created": False})
                return
            self.server.counter += 1
            memory_id = "claim-" + str(self.server.counter)
            self.server.memories.append({
                "id": memory_id,
                "namespace": body.get("namespace", "default"),
                "text": body.get("text", ""),
                "status": "active",
            })
            if key:
                self.server.idempotency[key] = memory_id
            self._send(200, {"id": memory_id, "created": True})
            return
        if self.path == "/v1/recall":
            if self.server.fail_recall:
                self._send(500, {"detail": "recall unavailable"})
                return
            namespace = body.get("namespace", "default")
            query = str(body.get("query", "")).casefold()
            semantic = bool(
                self.server.semantic_query
                and query == self.server.semantic_query.casefold()
            )
            results = []
            for memory in self.server.memories:
                if memory["namespace"] != namespace or memory["status"] != "active":
                    continue
                if semantic or query in memory["text"].casefold():
                    results.append({
                        "id": memory["id"],
                        "text": memory["text"],
                        "score": 1.0,
                        "type": "claim",
                    })
            self._send(200, {"results": results, "observations": [], "policies": [], "total": len(results)})
            return
        self._send(404, {"detail": "not found"})

    def do_DELETE(self):
        prefix = "/v1/memories/"
        body = {}
        self.server.requests.append(("DELETE", self.path, dict(self.headers), body))
        if not self.path.startswith(prefix):
            self._send(404, {"detail": "not found"})
            return
        memory_id = urllib.parse.unquote(self.path[len(prefix):])
        self.server.memories = [m for m in self.server.memories if m["id"] != memory_id]
        self._send(200, {"deleted": memory_id})


class _FakeHlMemServer:
    def __init__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _FakeHlMemHandler)
        self.httpd.daemon_threads = True
        self.httpd.requests = []
        self.httpd.memories = []
        self.httpd.idempotency = {}
        self.httpd.counter = 0
        self.httpd.healthy = True
        self.httpd.fail_write = False
        self.httpd.fail_recall = False
        self.httpd.semantic_query = None
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)


class RoleMemoryBackendTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.roles = Roles(self.root)
        self.fake = _FakeHlMemServer()
        self.addCleanup(self.fake.close)

    def _approved(self, role, identity, text, scope="general", kind="memory"):
        self.roles.propose(role, text, scope, kind, identity=identity)
        return self.roles.revise(role, identity, "approved")

    def test_factory_constructs_both_backends_and_jsonl_is_the_reference(self):
        jsonl = create_role_memory("jsonl", root=str(self.root))
        hl = create_role_memory(
            "hl_mem",
            root=str(self.root),
            base_url=self.fake.url,
            timeout=2,
        )
        self.assertIsInstance(jsonl, JsonlRoleMemoryStore)
        self.assertIsInstance(hl, HlMemRoleMemoryStore)
        self.assertIsInstance(jsonl, RoleMemoryStore)
        self.assertIsInstance(hl, RoleMemoryStore)
        self.assertTrue(jsonl.health())
        self.assertTrue(hl.health())

    def test_jsonl_backend_keeps_approved_only_and_scope_rules(self):
        store = create_role_memory("jsonl", root=str(self.root))
        entry = store.remember("dev", {
            "id": "general-note",
            "text": "Use SQLite for job state",
            "scope": "general",
            "kind": "memory",
        })
        self.assertEqual(entry["status"], "approved")
        self.assertEqual(entry["revision"], 2)

        store.remember("dev", {
            "id": "g1-note",
            "text": "Group one risk note",
            "scope": "group:g1",
            "kind": "skill",
        })
        self.roles.propose("dev", "pending proposal", "general", identity="pending")
        ids_g1 = {row["id"] for row in store.entries("dev", group="g1")}
        ids_g2 = {row["id"] for row in store.entries("dev", group="g2")}
        self.assertEqual(ids_g1, {"general-note", "g1-note"})
        self.assertEqual(ids_g2, {"general-note"})
        self.assertNotIn("pending", {row["id"] for row in store.entries("dev")})

        self.assertEqual(store.recall("dev", "SQLite", group="g1")[0]["id"], "general-note")
        self.assertEqual(store.recall("dev", "risk", group="g2"), [])
        self.assertEqual(store.recall("dev", "risk", group="g1")[0]["id"], "g1-note")

        self.roles.revise("dev", "general-note", "archived")
        self.assertNotIn("general-note", {row["id"] for row in store.entries("dev")})
        self.assertEqual(store.recall("dev", "SQLite"), [])

    def test_jsonl_remember_is_idempotent_and_rejects_scope_changes(self):
        store = create_role_memory("jsonl", root=str(self.root))
        first = store.remember("dev", {"id": "one", "text": "First version"})
        same = store.remember("dev", {"id": "one", "text": "First version"})
        self.assertEqual(first["revision"], same["revision"])
        updated = store.remember("dev", {"id": "one", "text": "Second version"})
        self.assertEqual(updated["revision"], first["revision"] + 1)
        with self.assertRaises(ValueError):
            store.remember("dev", {
                "id": "one",
                "text": "Second version",
                "scope": "general",
                "kind": "skill",
            })
        with self.assertRaises(ValueError):
            store.remember("dev", {"id": "two", "text": "x", "status": "proposed"})

    def test_hl_mem_write_and_semantic_recall_are_mapped_to_approved_records(self):
        store = create_role_memory(
            "hl_mem",
            root=str(self.root),
            base_url=self.fake.url,
            timeout=2,
        )
        record = store.remember("dev", {
            "id": "db",
            "text": "Synchronise the knowledge cache",
            "scope": "general",
            "kind": "skill",
        })
        self.assertEqual(record["id"], "db")
        self.assertEqual(store.entries("dev")[0]["text"], "Synchronise the knowledge cache")
        posts = [r for r in self.fake.httpd.requests if r[0] == "POST" and r[1] == "/v1/memories"]
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][3]["namespace"], "miniagent:dev:general")
        self.assertTrue(posts[0][2].get("Idempotency-Key"))

        # The fake server returns this record for "remote" without a local
        # substring match, proving that recall went through HL-Mem.
        self.fake.httpd.semantic_query = "remote"
        hits = store.recall("dev", "remote")
        self.assertEqual([hit["id"] for hit in hits], ["db"])
        self.assertIn("score", hits[0])
        links = json.loads((self.roles.path("dev") / "hl_mem_links.json").read_text(encoding="utf-8"))
        self.assertIn("db", links)
        self.assertTrue(links["db"])

        # Repeating the write is idempotent, while a text edit becomes a new
        # memory with a new idempotency key.
        store.remember("dev", {"id": "db", "text": "Synchronise the knowledge cache v2"})
        posts = [r for r in self.fake.httpd.requests if r[0] == "POST" and r[1] == "/v1/memories"]
        self.assertEqual(len(posts), 2)
        self.assertNotEqual(posts[0][2].get("Idempotency-Key"), posts[1][2].get("Idempotency-Key"))

    def test_hl_mem_scope_filter_and_delete_mapping(self):
        store = create_role_memory(
            "hl_mem",
            root=str(self.root),
            base_url=self.fake.url,
            timeout=2,
        )
        store.remember("dev", {"id": "general", "text": "General record", "scope": "general"})
        store.remember("dev", {"id": "group", "text": "Group risk record", "scope": "group:g1"})
        self.assertNotIn("group", {row["id"] for row in store.entries("dev", group="g2")})
        hits = store.recall("dev", "risk", group="g1")
        self.assertEqual([hit["id"] for hit in hits], ["group"])
        claim_id = self.roles.path("dev")
        links = json.loads((claim_id / "hl_mem_links.json").read_text(encoding="utf-8"))
        self.assertIn("group", links)
        deleted_before = len(self.fake.httpd.memories)
        self.assertTrue(store.forget("dev", "group"))
        self.assertEqual(len(self.fake.httpd.memories), deleted_before - 1)
        self.assertNotIn("group", {row["id"] for row in store.entries("dev", group="g1")})
        self.assertTrue([r for r in self.fake.httpd.requests if r[0] == "DELETE"])
        self.assertFalse(store.forget("dev", "group"))

    def test_hl_mem_failure_keeps_the_local_approved_view_and_falls_back(self):
        store = create_role_memory(
            "hl_mem",
            root=str(self.root),
            base_url=self.fake.url,
            timeout=2,
        )
        self._approved("dev", "local", "Local fallback knowledge")
        self.fake.httpd.fail_recall = True
        hits = store.recall("dev", "fallback")
        self.assertEqual([hit["id"] for hit in hits], ["local"])
        self.assertNotIn("score", hits[0])
        self.fake.httpd.fail_write = True
        with self.assertRaises(MemoryBackendError):
            store.remember("dev", {"id": "pending-write", "text": "Written locally before push"})
        self.assertIn("pending-write", {row["id"] for row in store.entries("dev")})

    def test_hl_mem_can_fail_closed_instead_of_falling_back(self):
        store = HlMemRoleMemoryStore(
            str(self.root),
            base_url=self.fake.url,
            timeout=2,
            fallback=False,
        )
        self._approved("dev", "local", "Local fallback knowledge")
        self.fake.httpd.fail_recall = True
        with self.assertRaises(MemoryBackendError):
            store.recall("dev", "fallback")

    def test_current_studio_import_does_not_load_the_new_backends(self):
        repo = Path(__file__).resolve().parents[1]
        code = (
            "import sys; import miniagent.studio; "
            "print('miniagent.memory_backend' in sys.modules, "
            "'miniagent.hl_mem_memory' in sys.modules, "
            "'miniagent.jsonl_memory' in sys.modules)"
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
