"""Durable task history (SQLite) for the activity journal.

The orchestrator keeps live task state in memory for fast WebSocket streaming and
cancellation. When a task reaches a terminal state it is also written here so the
journal survives restarts: every task's goal, outcome, verification proof, steps,
claim and error stay queryable.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger("zoro_brain.history")

_HISTORY_STATUSES = frozenset({"completed", "failed", "cancelled", "unverified"})


class HistoryStore:
    """Thread-safe SQLite store of finished tasks."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS task_history (
                    task_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    finished_at TEXT,
                    status TEXT NOT NULL,
                    goal TEXT NOT NULL,
                    planner TEXT,
                    desktop TEXT,
                    summary TEXT,
                    snapshot TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_history_created ON task_history(created_at DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_history_status ON task_history(status)"
            )

    # ---- writes -------------------------------------------------------------------
    def record(self, snapshot: dict[str, Any]) -> None:
        """Insert or update one terminal task snapshot (idempotent by task id)."""
        task_id = str(snapshot.get("id") or snapshot.get("task_id") or "")
        if not task_id:
            return
        status = str(snapshot.get("status") or "")
        if status not in _HISTORY_STATUSES:
            return
        payload = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO task_history
                    (task_id, created_at, finished_at, status, goal, planner, desktop, summary, snapshot)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    finished_at = excluded.finished_at,
                    status = excluded.status,
                    summary = excluded.summary,
                    snapshot = excluded.snapshot
                """,
                (
                    task_id,
                    str(snapshot.get("created_at") or ""),
                    snapshot.get("finished_at"),
                    status,
                    str(snapshot.get("goal") or ""),
                    snapshot.get("planner"),
                    snapshot.get("desktop"),
                    snapshot.get("summary"),
                    payload,
                ),
            )

    # ---- reads --------------------------------------------------------------------
    def get(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT snapshot FROM task_history WHERE task_id = ?", (task_id,)
            ).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row["snapshot"])
        except ValueError:
            return None

    def list(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        status: str | None = None,
        planner: str | None = None,
        query: str | None = None,
    ) -> dict[str, Any]:
        """Newest-first page of task snapshots plus the filtered total."""
        limit = max(1, min(int(limit), 200))
        offset = max(0, int(offset))
        where: list[str] = []
        params: list[Any] = []
        if status:
            where.append("status = ?")
            params.append(status)
        if planner:
            where.append("planner = ?")
            params.append(planner)
        if query:
            where.append("goal LIKE ? ESCAPE '\\'")
            escaped = (
                query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            )
            params.append(f"%{escaped}%")
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        with self._lock:
            total = int(
                self._conn.execute(
                    f"SELECT COUNT(*) FROM task_history{clause}", params
                ).fetchone()[0]
            )
            rows = self._conn.execute(
                f"SELECT snapshot FROM task_history{clause} "
                "ORDER BY created_at DESC, task_id DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            try:
                items.append(json.loads(row["snapshot"]))
            except ValueError:
                continue
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def stats(self) -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS n FROM task_history GROUP BY status"
            ).fetchall()
        counts = {str(row["status"]): int(row["n"]) for row in rows}
        return {
            "total": sum(counts.values()),
            "by_status": counts,
        }

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                logger.debug("history connection close failed", exc_info=True)


__all__ = ["HistoryStore"]
