"""Shared team project and private agent workspaces.

Isolation model (course requirement 2.2): every agent works in its own
directory and can only touch files there (``Sandbox``). Collaboration happens
through one explicit channel — the team *project*:

* ``checkout(workspace)`` mirrors the current project into an agent's private
  workspace before it starts an assignment;
* ``publish(workspace, baseline)`` copies what that agent created, changed or
  deleted back into the project when the assignment ends.

Assignments may run in parallel when declared independent; publishes are
serialized by the project lock. If the project changed under an agent (for
example, a parallel teammate edited the same shared file), the replaced version
is saved outside the project under ``conflicts_dir`` and recorded in the change
log so one teammate can merge both versions explicitly instead of losing work.

Unlike the previous implementation there are no review gates, credential
heuristics or file-type allow-lists on publishing: whatever the agent produced
is what the team sees. Only caches, VCS metadata and oversized files are
skipped, and every skip is reported.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .project_data import PROJECT_CACHE_DIRS

SKIP_DIRS = PROJECT_CACHE_DIRS | {".git", ".hg", ".svn", ".idea", ".vscode"}
SKIP_FILES = {".DS_Store", "Thumbs.db"}
MAX_FILE_BYTES = 25 * 1024 * 1024


@dataclass(frozen=True)
class Change:
    path: str
    change: str  # added | modified | deleted
    sha256: str = ""
    size: int = 0
    conflict: bool = False
    conflict_copy: str = ""
    replaced_author: str = ""

    def as_dict(self) -> dict:
        data = {"path": self.path, "change": self.change}
        if self.sha256:
            data.update(sha256=self.sha256, size=self.size)
        if self.conflict:
            data["conflict"] = True
        if self.conflict_copy:
            data["conflict_copy"] = self.conflict_copy
        if self.replaced_author:
            data["replaced_author"] = self.replaced_author
        return data


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def scan(root: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Return file digests and the reasons for paths excluded from the manifest."""
    files: dict[str, str] = {}
    skipped: dict[str, str] = {}
    if not root.exists():
        return files, skipped

    def scan_error(error: OSError) -> None:
        raise error

    for folder, dirs, names in os.walk(root, onerror=scan_error, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in dirs[:]:
            path = Path(folder, name)
            info = path.lstat()
            junction = os.name == "nt" and info.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
            if stat.S_ISLNK(info.st_mode) or junction:
                dirs.remove(name)
                skipped[path.relative_to(root).as_posix()] = "link or special file"
        for name in sorted(names):
            if name in SKIP_FILES:
                continue
            path = Path(folder, name)
            rel = path.relative_to(root).as_posix()
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                skipped[rel] = "link or special file"
                continue
            if info.st_size > MAX_FILE_BYTES:
                skipped[rel] = f"larger than {MAX_FILE_BYTES // (1024 * 1024)} MiB"
                continue
            files[rel] = _digest(path)
    return files, skipped


def paths_affected_by_skips(paths, skipped) -> set[str]:
    """Protect skipped paths and overlapping file/directory replacements."""
    if not skipped:
        return set()
    excluded = {Path(name) for name in skipped}
    ancestors = {parent for name in excluded for parent in name.parents}
    affected = set()
    for name in paths:
        path = Path(name)
        if path in excluded or path in ancestors or excluded.intersection(path.parents):
            affected.add(name)
    return affected


def skip_warnings(skipped: dict[str, str]) -> list[str]:
    return [f"{path} ({reason})" for path, reason in sorted(skipped.items())]


def _copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    temporary = dst.with_name(f".{dst.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    shutil.copy2(src, temporary)
    os.replace(temporary, dst)


def _remove(path: Path, stop: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        return
    parent = path.parent
    while parent != stop and parent.is_dir() and not any(parent.iterdir()):
        parent.rmdir()
        parent = parent.parent


def _save_conflict_copy(src: Path, conflicts_dir: Path | None, rel: str) -> str:
    if conflicts_dir is None or not src.is_file():
        return ""
    n = 1
    while (conflicts_dir / str(n) / rel).exists():
        n += 1
    dst = conflicts_dir / str(n) / rel
    _copy(src, dst)
    return str(dst)


class Project:
    """The team's published file tree plus an append-only change log."""

    def __init__(self, root: Path, log_path: Path) -> None:
        self.root = root
        self.log_path = log_path
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    def _last_author(self, rel: str, *, exclude: str = "") -> str:
        if not self.log_path.exists():
            return ""
        fallback = ""
        for line in reversed(self.log_path.read_text(encoding="utf-8").splitlines()):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if any(c.get("path") == rel for c in entry.get("changes") or ()):
                who = entry.get("author", "")
                if who and who != exclude:
                    return who
                if who and not fallback:
                    fallback = who
        return fallback

    def manifest(self) -> dict[str, str]:
        return self.scan()[0]

    def scan(self) -> tuple[dict[str, str], dict[str, str]]:
        with self._lock:
            return scan(self.root)

    def files(self) -> list[dict]:
        with self._lock:
            files, _ = scan(self.root)
            return [{"path": rel, "size": (self.root / rel).stat().st_size, "sha256": sha}
                    for rel, sha in sorted(files.items())]

    def checkout(self, workspace: Path) -> dict[str, str]:
        """Make ``workspace`` equal to the project; return the baseline manifest."""
        with self._lock:
            workspace.mkdir(parents=True, exist_ok=True)
            project, project_skipped = scan(self.root)
            local, local_skipped = scan(workspace)
            blocked = paths_affected_by_skips(local.keys() | project.keys(), project_skipped | local_skipped)
            # Remove stale workspace files first so folder/file name swaps clear cleanly.
            for rel in sorted(local.keys() - project.keys() - blocked):
                _remove(workspace / rel, workspace)
            for rel, sha in sorted(project.items()):
                if rel in blocked:
                    continue
                dst = workspace / rel
                if local.get(rel) != sha or dst.is_dir():
                    if dst.is_dir() and not dst.is_symlink():
                        # Cache folders (SKIP_DIRS) inside a directory replaced by a file are also removed.
                        shutil.rmtree(dst)
                    for parent in dst.parents:
                        if parent == workspace:
                            break
                        if parent.is_file() or parent.is_symlink():
                            parent.unlink()
                    _copy(self.root / rel, dst)
            return dict(project)

    def publish(self, workspace: Path, baseline: dict[str, str], *, author: str, task_id: str,
                note: str = "", conflicts_dir: Path | None = None) -> tuple[list[Change], list[str]]:
        """Apply the workspace's changes since ``baseline``; return (changes, skipped)."""
        with self._lock:
            if not workspace.is_dir() or workspace.is_symlink():
                raise ValueError("Publish workspace is unavailable")
            local, local_skipped = scan(workspace)
            project, project_skipped = scan(self.root)
            skipped = skip_warnings(local_skipped)
            paths = local.keys() | baseline.keys()
            blocked_deletions = paths_affected_by_skips(baseline, local_skipped)
            blocked_project_paths = paths_affected_by_skips(paths, project_skipped)
            changes: list[Change] = []
            deletions: list[tuple[str, str]] = []
            writes: list[tuple[str, str | None, str]] = []
            for rel in sorted(paths):
                before, after = baseline.get(rel), local.get(rel)
                if before == after:
                    continue
                if rel in blocked_project_paths:
                    skipped.append(f"{rel} (excluded path in the team project preserved)")
                    continue
                if after is None:
                    if rel not in blocked_deletions:
                        deletions.append((rel, before))
                else:
                    writes.append((rel, before, after))

            # Apply deletions before copies so a folder->file or file->folder swap clears its old paths first.
            for rel, before in deletions:
                conflict = project.get(rel) != before
                replaced_author = self._last_author(rel, exclude=author) if conflict else ""
                conflict_copy = _save_conflict_copy(self.root / rel, conflicts_dir, rel) if conflict else ""
                if rel in project:
                    _remove(self.root / rel, self.root)
                changes.append(Change(rel, "deleted", conflict=conflict,
                                      conflict_copy=conflict_copy, replaced_author=replaced_author))

            for rel, before, after in writes:
                dst = self.root / rel
                if dst.is_dir() and not dst.is_symlink():
                    has_files = any(p.is_file() or p.is_symlink() for p in dst.rglob("*"))
                    if has_files:
                        copy_path = _save_conflict_copy(workspace / rel, conflicts_dir, rel)
                        suffix = f"; saved copy at {copy_path}" if copy_path else ""
                        skipped.append(f"{rel} (conflict: directory exists in project{suffix})")
                        continue
                    shutil.rmtree(dst)
                blocking_parent = next(
                    (p for p in dst.parents if p != self.root and self.root in p.parents and p.is_file()),
                    None,
                )
                if blocking_parent is not None:
                    copy_path = _save_conflict_copy(workspace / rel, conflicts_dir, rel)
                    suffix = f"; saved copy at {copy_path}" if copy_path else ""
                    skipped.append(f"{rel} (conflict: parent path is a file in project{suffix})")
                    continue
                conflict = project.get(rel) != before
                replaced_author = self._last_author(rel, exclude=author) if conflict else ""
                conflict_copy = _save_conflict_copy(dst, conflicts_dir, rel) if conflict else ""
                _copy(workspace / rel, dst)
                kind = "added" if before is None else "modified"
                changes.append(Change(rel, kind, after, (workspace / rel).stat().st_size,
                                      conflict, conflict_copy, replaced_author))

            if changes:
                entry = {"time": time.time(), "author": author, "task_id": task_id, "note": note[:500],
                         "project_scope": os.path.relpath(self.root, self.log_path.parent),
                         "changes": [c.as_dict() for c in changes]}
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with self.log_path.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
            return changes, skipped

    def history(self, limit: int = 200) -> list[dict]:
        with self._lock:
            if not self.log_path.exists():
                return []
            lines = self.log_path.read_text(encoding="utf-8").splitlines()[-limit:]
        return [json.loads(line) for line in lines if line.strip()]

    def resolve(self, rel: str) -> Path:
        """Resolve a project-relative path for reading; refuse escapes."""
        candidate = (self.root / rel).resolve()
        root = self.root.resolve()
        if candidate != root and root not in candidate.parents:
            raise ValueError("path outside the project")
        return candidate


def listing(files: list[dict], limit: int = 120) -> str:
    """Compact project listing for prompts."""
    if not files:
        return "(the team project is empty)"
    rows = [f"- {f['path']} ({f['size']} bytes)" for f in files[:limit]]
    if len(files) > limit:
        rows.append(f"- … and {len(files) - limit} more files")
    return "\n".join(rows)
