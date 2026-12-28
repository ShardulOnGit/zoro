"""Workspace snapshots so file changes made by a task can be undone.

Before a task runs its first action the desktop driver snapshots its workspace
(relative path -> bytes). The snapshot is stored under
``<data_dir>/.zoro/backups/<backup_id>/`` (manifest + file copies); in dev mode without a
data directory snapshots live in memory for the life of the process.

Undo restores the workspace to exactly that snapshot: files created by the task are
removed and files that existed before are put back. Snapshots are all-or-nothing: a
workspace larger than the limits is skipped rather than partially recorded, and undo then
reports that nothing can be undone instead of restoring an incomplete state.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_BACKUP_FILES = 2000
MAX_BACKUP_FILE_BYTES = 10 * 1024 * 1024
MAX_BACKUP_TOTAL_BYTES = 50 * 1024 * 1024
RESERVED_TOP_LEVEL = frozenset({".zoro", ".git"})


class BackupTooLarge(Exception):
    """The workspace exceeds the snapshot limits, so no backup was taken."""


class BackupError(Exception):
    """A backup could not be stored or read."""


def _utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def normalize_rel(path: str) -> str:
    """Normalize a workspace-relative path to forward slashes; reject escapes."""
    raw = str(path).replace("\\", "/").strip()
    while raw.startswith("./"):
        raw = raw[2:]
    if not raw:
        raise ValueError("empty path")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise ValueError(f"absolute path not allowed: {path!r}")
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise ValueError(f"path escapes the workspace: {path!r}")
    if "\x00" in raw:
        raise ValueError("path contains a NUL byte")
    if parts[0] in RESERVED_TOP_LEVEL:
        raise ValueError(f"reserved directory cannot be backed up: {parts[0]!r}")
    return "/".join(parts)


@dataclass(frozen=True)
class BackupInfo:
    id: str
    task_id: str
    step: int
    created_at: str
    file_count: int
    total_bytes: int
    workspace: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "task_id": self.task_id,
            "step": self.step,
            "created_at": self.created_at,
            "file_count": self.file_count,
            "total_bytes": self.total_bytes,
            "workspace": self.workspace,
            "files": [],
        }


def snapshot_tree(workspace: Path) -> dict[str, bytes]:
    """Read every regular file in ``workspace`` (skipping .zoro/.git/symlinks).

    Raises ``BackupTooLarge`` instead of returning a partial snapshot.
    """
    root = Path(workspace).resolve()
    files: dict[str, bytes] = {}
    total = 0
    if not root.exists():
        return files
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        rel_dir = current.relative_to(root)
        dirnames[:] = sorted(
            name
            for name in dirnames
            if not (rel_dir == Path(".") and name in RESERVED_TOP_LEVEL)
            and not (current / name).is_symlink()
        )
        for name in sorted(filenames):
            full = current / name
            if full.is_symlink():
                continue
            rel = (full.relative_to(root)).as_posix()
            if rel == ".zoro" or rel.startswith(".zoro/"):
                continue
            try:
                size = full.stat().st_size
            except OSError:
                continue
            if size > MAX_BACKUP_FILE_BYTES:
                raise BackupTooLarge(
                    f"file {rel!r} is {size} bytes (limit {MAX_BACKUP_FILE_BYTES})"
                )
            if len(files) + 1 > MAX_BACKUP_FILES:
                raise BackupTooLarge(
                    f"workspace has more than {MAX_BACKUP_FILES} files"
                )
            total += size
            if total > MAX_BACKUP_TOTAL_BYTES:
                raise BackupTooLarge(
                    f"workspace is larger than {MAX_BACKUP_TOTAL_BYTES} bytes"
                )
            try:
                files[rel] = full.read_bytes()
            except OSError as exc:
                raise BackupTooLarge(f"could not read {rel!r}: {exc}") from exc
    return files


def apply_snapshot(
    workspace: Path, files: dict[str, bytes]
) -> tuple[list[str], list[str]]:
    """Restore ``workspace`` to ``files``; returns (restored, removed) relative paths."""
    root = Path(workspace).resolve()
    root.mkdir(parents=True, exist_ok=True)
    clean: dict[str, bytes] = {}
    for rel, data in files.items():
        safe = normalize_rel(rel)
        target = (root / safe).resolve()
        if root != target and root not in target.parents:
            raise BackupError(f"backup path escapes workspace: {rel!r}")
        clean[safe] = data

    removed: list[str] = []
    if root.exists():
        for dirpath, dirnames, filenames in os.walk(
            root, topdown=False, followlinks=False
        ):
            current = Path(dirpath)
            rel_dir = current.relative_to(root)
            for name in filenames:
                full = current / name
                if full.is_symlink():
                    continue
                rel = full.relative_to(root).as_posix()
                if rel.split("/")[0] in RESERVED_TOP_LEVEL:
                    continue
                if rel not in clean:
                    try:
                        full.unlink()
                    except OSError:
                        continue
                    removed.append(rel)
            for name in dirnames:
                full = current / name
                if full.is_symlink():
                    continue
                rel = full.relative_to(root).as_posix()
                if rel.split("/")[0] in RESERVED_TOP_LEVEL:
                    continue
                try:
                    if not any(full.iterdir()):
                        full.rmdir()
                except OSError:
                    pass

    restored: list[str] = []
    for rel in sorted(clean):
        target = root / rel
        try:
            if target.is_symlink():
                target.unlink()
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(clean[rel])
        except OSError as exc:
            raise BackupError(f"could not restore {rel!r}: {exc}") from exc
        restored.append(rel)
    return restored, sorted(removed)


class BackupStore:
    """Snapshot index + storage. ``root=None`` keeps snapshots in memory only."""

    def __init__(self, root: str | Path | None = None) -> None:
        self.root = Path(root) if root is not None else None
        self._lock = threading.RLock()
        self._memory: dict[str, tuple[BackupInfo, dict[str, bytes]]] = {}
        if self.root is not None:
            self.root.mkdir(parents=True, exist_ok=True)

    # ---- write -------------------------------------------------------------------
    def create(
        self,
        task_id: str,
        step: int,
        files: dict[str, bytes],
        *,
        workspace: str | None = None,
    ) -> BackupInfo:
        clean: dict[str, bytes] = {}
        total = 0
        for rel, data in files.items():
            safe = normalize_rel(rel)
            if not isinstance(data, (bytes, bytearray)):
                data = bytes(data)
            clean[safe] = bytes(data)
            total += len(data)
        if len(clean) > MAX_BACKUP_FILES:
            raise BackupTooLarge(f"backup has more than {MAX_BACKUP_FILES} files")
        if total > MAX_BACKUP_TOTAL_BYTES:
            raise BackupTooLarge(
                f"backup is larger than {MAX_BACKUP_TOTAL_BYTES} bytes"
            )
        backup_id = "bkp_" + secrets.token_hex(6)
        created_at = _utc_now()
        info = BackupInfo(
            id=backup_id,
            task_id=task_id,
            step=int(step),
            created_at=created_at,
            file_count=len(clean),
            total_bytes=total,
            workspace=workspace,
        )
        if self.root is None:
            with self._lock:
                self._memory[backup_id] = (info, clean)
            return info

        staging = self.root / f".tmp-{backup_id}"
        final = self.root / backup_id
        try:
            files_dir = staging / "files"
            files_dir.mkdir(parents=True, exist_ok=True)
            entries: list[dict[str, Any]] = []
            for rel in sorted(clean):
                data = clean[rel]
                target = files_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                entries.append(
                    {
                        "path": rel,
                        "size": len(data),
                        "sha256": hashlib.sha256(data).hexdigest(),
                    }
                )
            manifest = info.to_dict()
            manifest["files"] = entries
            (staging / "manifest.json").write_text(
                json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
            )
            os.replace(staging, final)
        except OSError as exc:
            shutil.rmtree(staging, ignore_errors=True)
            raise BackupError(
                f"could not store backup: {type(exc).__name__}: {exc}"
            ) from exc
        return info

    # ---- read --------------------------------------------------------------------
    def _info_from_dir(self, folder: Path) -> BackupInfo | None:
        manifest_path = folder / "manifest.json"
        if not manifest_path.is_file():
            return None
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            return BackupInfo(
                id=str(data["id"]),
                task_id=str(data["task_id"]),
                step=int(data.get("step", 0)),
                created_at=str(data["created_at"]),
                file_count=int(data.get("file_count", 0)),
                total_bytes=int(data.get("total_bytes", 0)),
                workspace=data.get("workspace"),
            )
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def get(self, backup_id: str) -> BackupInfo | None:
        if not backup_id or "/" in backup_id or "\\" in backup_id or ".." in backup_id:
            return None
        with self._lock:
            entry = self._memory.get(backup_id)
            if entry is not None:
                return entry[0]
        if self.root is None:
            return None
        return self._info_from_dir(self.root / backup_id)

    def list_for_task(self, task_id: str) -> list[BackupInfo]:
        found: list[BackupInfo] = []
        with self._lock:
            found.extend(
                info
                for info, _files in self._memory.values()
                if info.task_id == task_id
            )
        if self.root is not None and self.root.is_dir():
            for folder in self.root.iterdir():
                if not folder.is_dir() or folder.name.startswith("."):
                    continue
                info = self._info_from_dir(folder)
                if info is not None and info.task_id == task_id:
                    found.append(info)
        found.sort(key=lambda item: (item.step, item.created_at, item.id))
        return found

    def read_files(self, backup_id: str) -> dict[str, bytes]:
        with self._lock:
            entry = self._memory.get(backup_id)
            if entry is not None:
                return dict(entry[1])
        if self.root is None:
            raise BackupError(f"unknown backup {backup_id!r}")
        folder = self.root / backup_id
        manifest_path = folder / "manifest.json"
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise BackupError(f"backup {backup_id!r} is unreadable") from exc
        out: dict[str, bytes] = {}
        for entry in data.get("files", []):
            try:
                rel = normalize_rel(entry["path"])
                raw = (folder / "files" / rel).read_bytes()
            except (OSError, ValueError, KeyError) as exc:
                raise BackupError(f"backup {backup_id!r} is incomplete") from exc
            expected = entry.get("sha256")
            if expected and hashlib.sha256(raw).hexdigest() != expected:
                raise BackupError(f"backup {backup_id!r} failed its integrity check")
            out[rel] = raw
        return out

    def delete(self, backup_id: str) -> bool:
        if not backup_id or "/" in backup_id or "\\" in backup_id or ".." in backup_id:
            return False
        with self._lock:
            removed_mem = self._memory.pop(backup_id, None) is not None
        removed_disk = False
        if self.root is not None:
            folder = self.root / backup_id
            if folder.is_dir():
                shutil.rmtree(folder, ignore_errors=True)
                removed_disk = True
        return removed_mem or removed_disk


__all__ = [
    "BackupError",
    "BackupInfo",
    "BackupStore",
    "BackupTooLarge",
    "MAX_BACKUP_FILES",
    "MAX_BACKUP_FILE_BYTES",
    "MAX_BACKUP_TOTAL_BYTES",
    "apply_snapshot",
    "normalize_rel",
    "snapshot_tree",
]
