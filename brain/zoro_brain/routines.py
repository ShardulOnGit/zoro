"""Scheduled routines: durable schedules that enqueue Zoro tasks (daily / weekly / interval / once).

Routines are stored in SQLite next to the rest of the app data. A tiny asyncio
scheduler polls for due routines and submits them through the normal task pipeline
(so safety gates, approvals, verification and the live single-flight queue all
apply exactly as for a manual task).
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import uuid
from datetime import date, datetime, time as dtime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field

from .models import Criterion, utc_now

logger = logging.getLogger("zoro_brain.routines")

MAX_ROUTINES = 100
DEFAULT_MAX_STEPS = 20
DEFAULT_MAX_SECONDS = 240.0
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


class RoutineError(Exception):
    """A routine operation failed; ``status``/``error`` map straight to the API."""

    def __init__(self, status: int, error: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.error = error
        self.message = message


# ---------------------------------------------------------------------------------------
# Schedule models + validation
# ---------------------------------------------------------------------------------------


class RoutineSchedule(BaseModel):
    """When a routine runs. ``kind`` decides which of the other fields apply."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["once", "interval", "daily", "weekly"]
    # once: ISO-8601 timestamp with an offset (or Z).
    at: datetime | None = None
    # interval: every N minutes (1 minute .. 7 days).
    minutes: int | None = Field(default=None, ge=1, le=10080)
    # daily / weekly: local wall-clock time "HH:MM" (24h).
    time: str | None = Field(default=None, max_length=5)
    # weekly: days of week, 0 = Monday .. 6 = Sunday.
    days: list[int] | None = Field(default=None, max_length=7)


class RoutineCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    goal: str = Field(min_length=1, max_length=2000)
    schedule: RoutineSchedule
    planner: Literal["auto", "openai"] = "auto"
    desktop: Literal["auto", "sim", "live"] = "auto"
    auto_criteria: bool = True
    success_criteria: list[Criterion] | None = Field(default=None, max_length=20)
    max_steps: int = Field(default=DEFAULT_MAX_STEPS, ge=1, le=100)
    max_seconds: float = Field(default=DEFAULT_MAX_SECONDS, gt=0, le=3600)
    enabled: bool = True


class RoutineUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=80)
    goal: str | None = Field(default=None, min_length=1, max_length=2000)
    schedule: RoutineSchedule | None = None
    planner: Literal["auto", "openai"] | None = None
    desktop: Literal["auto", "sim", "live"] | None = None
    auto_criteria: bool | None = None
    success_criteria: list[Criterion] | None = Field(default=None, max_length=20)
    max_steps: int | None = Field(default=None, ge=1, le=100)
    max_seconds: float | None = Field(default=None, gt=0, le=3600)
    enabled: bool | None = None


class RoutineView(BaseModel):
    id: str
    name: str
    goal: str
    schedule: dict[str, Any]
    enabled: bool
    planner: str
    desktop: str
    auto_criteria: bool
    success_criteria: list[Criterion] = Field(default_factory=list)
    max_steps: int
    max_seconds: float
    next_run_at: str | None = None
    last_run_at: str | None = None
    last_task_id: str | None = None
    last_error: str | None = None
    created_at: str
    updated_at: str


class RoutineListResponse(BaseModel):
    routines: list[RoutineView]
    server_time: str
    scheduler_running: bool
    weekday: int


class RoutineResponse(BaseModel):
    routine: RoutineView


class RoutineRunResponse(BaseModel):
    ok: bool = True
    task_id: str | None = None
    routine: RoutineView


# ---------------------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------------------


def _local_tz(now: datetime) -> tzinfo:
    return now.astimezone().tzinfo or timezone.utc


def _iso_utc(value: datetime) -> str:
    return (
        value.astimezone(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _parse_hhmm(raw: str) -> dtime:
    parts = raw.strip().split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        raise RoutineError(
            400,
            "invalid_schedule",
            "Schedule `time` must be 24h HH:MM (for example 09:30).",
        )
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise RoutineError(
            400, "invalid_schedule", "Schedule `time` must be between 00:00 and 23:59."
        )
    return dtime(hour=hour, minute=minute)


def normalize_schedule(schedule: Any) -> dict[str, Any]:
    """Validate a schedule (model or dict) and return its canonical stored form."""
    if isinstance(schedule, BaseModel):
        schedule = schedule.model_dump()
    if not isinstance(schedule, dict):
        raise RoutineError(400, "invalid_schedule", "`schedule` must be an object.")
    kind = schedule.get("kind")
    if kind == "once":
        at = schedule.get("at")
        if isinstance(at, str):
            at = _parse_iso(at)
        elif isinstance(at, datetime):
            at = (
                at.replace(tzinfo=timezone.utc)
                if at.tzinfo is None
                else at.astimezone(timezone.utc)
            )
        if not isinstance(at, datetime):
            raise RoutineError(
                400,
                "invalid_schedule",
                "A `once` schedule needs `at`: an ISO-8601 timestamp, e.g. 2026-12-31T18:00:00Z.",
            )
        return {"kind": "once", "at": _iso_utc(at)}
    if kind == "interval":
        minutes = schedule.get("minutes")
        if (
            isinstance(minutes, bool)
            or not isinstance(minutes, int)
            or not (1 <= minutes <= 10080)
        ):
            raise RoutineError(
                400,
                "invalid_schedule",
                "An `interval` schedule needs `minutes` between 1 and 10080.",
            )
        return {"kind": "interval", "minutes": minutes}
    if kind in ("daily", "weekly"):
        t = _parse_hhmm(str(schedule.get("time") or ""))
        out: dict[str, Any] = {"kind": kind, "time": f"{t.hour:02d}:{t.minute:02d}"}
        if kind == "weekly":
            days = schedule.get("days")
            if not isinstance(days, list) or not days:
                raise RoutineError(
                    400,
                    "invalid_schedule",
                    "A `weekly` schedule needs `days`: a non-empty list of 0 (Mon) .. 6 (Sun).",
                )
            clean: set[int] = set()
            for day in days:
                if (
                    isinstance(day, bool)
                    or not isinstance(day, int)
                    or not (0 <= day <= 6)
                ):
                    raise RoutineError(
                        400,
                        "invalid_schedule",
                        "`days` must contain integers 0 (Monday) through 6 (Sunday).",
                    )
                clean.add(day)
            out["days"] = sorted(clean)
        return out
    raise RoutineError(
        400,
        "invalid_schedule",
        "`schedule.kind` must be one of: once, interval, daily, weekly.",
    )


def compute_next_run(
    schedule: dict[str, Any], after: datetime, *, tz: tzinfo | None = None
) -> datetime | None:
    """First run strictly after ``after`` (UTC-aware); None if the schedule has no future run."""
    after = after.astimezone(timezone.utc)
    kind = schedule.get("kind")
    if kind == "once":
        at = _parse_iso(schedule.get("at"))
        return at if at is not None and at > after else None
    if kind == "interval":
        return after + timedelta(minutes=int(schedule["minutes"]))
    zone = tz or _local_tz(after)
    wall = _parse_hhmm(str(schedule.get("time") or ""))
    after_local = after.astimezone(zone)
    if kind == "daily":
        candidate = datetime.combine(after_local.date(), wall, tzinfo=zone)
        if candidate <= after_local:
            candidate = datetime.combine(
                after_local.date() + timedelta(days=1), wall, tzinfo=zone
            )
        return candidate.astimezone(timezone.utc)
    if kind == "weekly":
        days = set(int(d) for d in schedule.get("days") or [])
        start: date = after_local.date()
        for offset in range(8):
            current = start + timedelta(days=offset)
            if current.weekday() not in days:
                continue
            candidate = datetime.combine(current, wall, tzinfo=zone)
            if candidate > after_local:
                return candidate.astimezone(timezone.utc)
        return None
    return None


def describe_schedule(schedule: dict[str, Any]) -> str:
    """Short human-readable description used by clients and tests."""
    kind = schedule.get("kind")
    if kind == "once":
        return f"once at {schedule.get('at')}"
    if kind == "interval":
        return f"every {schedule['minutes']} min"
    if kind == "daily":
        return f"daily at {schedule['time']} local"
    if kind == "weekly":
        names = ", ".join(_WEEKDAYS[d] for d in schedule.get("days", []))
        return f"weekly on {names} at {schedule['time']} local"
    return "unknown"


# ---------------------------------------------------------------------------------------
# Persistent store
# ---------------------------------------------------------------------------------------


def _clean_text(raw: Any, field: str, limit: int) -> str:
    if not isinstance(raw, str):
        raise RoutineError(400, "invalid_routine", f"`{field}` must be text.")
    text = raw.strip()
    if not text:
        raise RoutineError(400, "invalid_routine", f"`{field}` is required.")
    if len(text) > limit:
        raise RoutineError(
            400, "invalid_routine", f"`{field}` is limited to {limit} characters."
        )
    return text


class RoutineStore:
    """SQLite-backed routine definitions plus scheduling calculations."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS routines (id TEXT PRIMARY KEY, data TEXT NOT NULL)"
            )

    # ---- internals -----------------------------------------------------------------
    def _all(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT data FROM routines").fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                item = json.loads(row["data"])
            except ValueError:
                continue
            if isinstance(item, dict) and item.get("id"):
                out.append(item)
        out.sort(
            key=lambda r: (r.get("next_run_at") or "9999", r.get("created_at") or "")
        )
        return out

    def _get_raw(self, routine_id: str) -> dict[str, Any]:
        row = self._conn.execute(
            "SELECT data FROM routines WHERE id = ?", (routine_id,)
        ).fetchone()
        if row is None:
            raise RoutineError(
                404, "routine_not_found", f"No routine with id {routine_id!r}."
            )
        return json.loads(row["data"])

    def _save(self, routine: dict[str, Any]) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO routines (id, data) VALUES (?, ?) "
                "ON CONFLICT(id) DO UPDATE SET data = excluded.data",
                (routine["id"], json.dumps(routine, ensure_ascii=False)),
            )

    def _view(self, routine: dict[str, Any]) -> dict[str, Any]:
        return {**routine, "schedule": dict(routine.get("schedule") or {})}

    # ---- CRUD ----------------------------------------------------------------------
    def list_routines(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._view(r) for r in self._all()]

    def get(self, routine_id: str) -> dict[str, Any]:
        with self._lock:
            return self._view(self._get_raw(routine_id))

    def create(
        self, payload: dict[str, Any], *, now: datetime | None = None
    ) -> dict[str, Any]:
        now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        name = _clean_text(payload.get("name"), "name", 80)
        goal = _clean_text(payload.get("goal"), "goal", 2000)
        schedule = normalize_schedule(payload.get("schedule"))
        enabled = bool(payload.get("enabled", True))
        next_run = compute_next_run(schedule, now) if enabled else None
        if enabled and next_run is None:
            raise RoutineError(
                400,
                "invalid_schedule",
                "This schedule has no future run: for `once`, `at` must be in the future.",
            )
        planner = payload.get("planner") or "auto"
        desktop = payload.get("desktop") or "auto"
        if planner not in ("auto", "openai"):
            raise RoutineError(
                400, "invalid_routine", "`planner` must be auto or openai."
            )
        if desktop not in ("auto", "sim", "live"):
            raise RoutineError(
                400, "invalid_routine", "`desktop` must be auto, sim or live."
            )
        raw_criteria = payload.get("success_criteria")
        criteria: list[dict[str, Any]] = []
        if raw_criteria:
            try:
                criteria = [
                    (
                        c.model_dump(mode="json", exclude_none=True)
                        if isinstance(c, BaseModel)
                        else Criterion.model_validate(c).model_dump(mode="json", exclude_none=True)
                    )
                    for c in raw_criteria
                ]
            except Exception as exc:  # noqa: BLE001
                raise RoutineError(
                    400, "invalid_routine", f"Invalid success_criteria: {exc}"
                ) from exc
        max_steps = payload.get("max_steps", DEFAULT_MAX_STEPS)
        max_seconds = payload.get("max_seconds", DEFAULT_MAX_SECONDS)
        if isinstance(max_steps, bool) or not (1 <= int(max_steps) <= 100):
            raise RoutineError(
                400, "invalid_routine", "`max_steps` must be between 1 and 100."
            )
        if not (0 < float(max_seconds) <= 3600):
            raise RoutineError(
                400, "invalid_routine", "`max_seconds` must be between 0 and 3600."
            )
        now_iso = utc_now()
        routine = {
            "id": "rtn_" + uuid.uuid4().hex[:12],
            "name": name,
            "goal": goal,
            "schedule": schedule,
            "enabled": enabled,
            "planner": planner,
            "desktop": desktop,
            "auto_criteria": bool(payload.get("auto_criteria", True)),
            "success_criteria": criteria,
            "max_steps": int(max_steps),
            "max_seconds": float(max_seconds),
            "next_run_at": _iso_utc(next_run) if next_run else None,
            "last_run_at": None,
            "last_task_id": None,
            "last_error": None,
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        with self._lock:
            if len(self._all()) >= MAX_ROUTINES:
                raise RoutineError(
                    400,
                    "too_many_routines",
                    f"At most {MAX_ROUTINES} routines are allowed.",
                )
            self._save(routine)
        return self._view(routine)

    def update(
        self, routine_id: str, patch: dict[str, Any], *, now: datetime | None = None
    ) -> dict[str, Any]:
        now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with self._lock:
            routine = self._get_raw(routine_id)
            if "name" in patch and patch["name"] is not None:
                routine["name"] = _clean_text(patch["name"], "name", 80)
            if "goal" in patch and patch["goal"] is not None:
                routine["goal"] = _clean_text(patch["goal"], "goal", 2000)
            if "schedule" in patch and patch["schedule"] is not None:
                routine["schedule"] = normalize_schedule(patch["schedule"])
            if "planner" in patch and patch["planner"] is not None:
                if patch["planner"] not in ("auto", "openai"):
                    raise RoutineError(
                        400, "invalid_routine", "`planner` must be auto or openai."
                    )
                routine["planner"] = patch["planner"]
            if "desktop" in patch and patch["desktop"] is not None:
                if patch["desktop"] not in ("auto", "sim", "live"):
                    raise RoutineError(
                        400, "invalid_routine", "`desktop` must be auto, sim or live."
                    )
                routine["desktop"] = patch["desktop"]
            if "auto_criteria" in patch and patch["auto_criteria"] is not None:
                routine["auto_criteria"] = bool(patch["auto_criteria"])
            if "success_criteria" in patch and patch["success_criteria"] is not None:
                try:
                    routine["success_criteria"] = [
                        (
                            c.model_dump(mode="json", exclude_none=True)
                            if isinstance(c, BaseModel)
                            else Criterion.model_validate(c).model_dump(mode="json", exclude_none=True)
                        )
                        for c in patch["success_criteria"]
                    ]
                except Exception as exc:  # noqa: BLE001
                    raise RoutineError(
                        400, "invalid_routine", f"Invalid success_criteria: {exc}"
                    ) from exc
            if "max_steps" in patch and patch["max_steps"] is not None:
                if isinstance(patch["max_steps"], bool) or not (
                    1 <= int(patch["max_steps"]) <= 100
                ):
                    raise RoutineError(
                        400, "invalid_routine", "`max_steps` must be between 1 and 100."
                    )
                routine["max_steps"] = int(patch["max_steps"])
            if "max_seconds" in patch and patch["max_seconds"] is not None:
                if not (0 < float(patch["max_seconds"]) <= 3600):
                    raise RoutineError(
                        400,
                        "invalid_routine",
                        "`max_seconds` must be between 0 and 3600.",
                    )
                routine["max_seconds"] = float(patch["max_seconds"])
            scheduling_changed = False
            if "schedule" in patch and patch["schedule"] is not None:
                scheduling_changed = True
            if "enabled" in patch and patch["enabled"] is not None:
                new_enabled = bool(patch["enabled"])
                if new_enabled != routine.get("enabled"):
                    routine["enabled"] = new_enabled
                    scheduling_changed = True
            if scheduling_changed:
                if routine.get("enabled"):
                    nxt = compute_next_run(routine["schedule"], now)
                    if nxt is None:
                        raise RoutineError(
                            400,
                            "invalid_schedule",
                            "This schedule has no future run: for `once`, `at` must be in the future.",
                        )
                    routine["next_run_at"] = _iso_utc(nxt)
                else:
                    routine["next_run_at"] = None
            routine["updated_at"] = utc_now()
            self._save(routine)
            return self._view(routine)

    def delete(self, routine_id: str) -> None:
        with self._lock:
            self._get_raw(routine_id)
            with self._conn:
                self._conn.execute("DELETE FROM routines WHERE id = ?", (routine_id,))

    def set_enabled(
        self, routine_id: str, enabled: bool, *, now: datetime | None = None
    ) -> dict[str, Any]:
        return self.update(routine_id, {"enabled": bool(enabled)}, now=now)

    # ---- scheduler support ----------------------------------------------------------
    def due(self, now: datetime | None = None) -> list[dict[str, Any]]:
        now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with self._lock:
            out: list[dict[str, Any]] = []
            for routine in self._all():
                if not routine.get("enabled"):
                    continue
                nxt = _parse_iso(routine.get("next_run_at"))
                if nxt is not None and nxt <= now:
                    out.append(self._view(routine))
            return out

    def mark_run(
        self,
        routine_id: str,
        *,
        now: datetime | None = None,
        task_id: str | None = None,
        error: str | None = None,
    ) -> dict[str, Any] | None:
        """Record one firing: advance next_run_at; `once` routines disable themselves."""
        now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with self._lock:
            try:
                routine = self._get_raw(routine_id)
            except RoutineError:
                return None  # deleted while the task was being created
            routine["last_run_at"] = _iso_utc(now)
            routine["last_task_id"] = task_id
            routine["last_error"] = error
            if routine.get("schedule", {}).get("kind") == "once":
                routine["enabled"] = False
                routine["next_run_at"] = None
            else:
                nxt = compute_next_run(routine["schedule"], now)
                routine["next_run_at"] = _iso_utc(nxt) if nxt else None
                if nxt is None:
                    routine["enabled"] = False
            routine["updated_at"] = utc_now()
            self._save(routine)
            return self._view(routine)

    def note_error(self, routine_id: str, error: str) -> None:
        """Record a failed manual run without touching the routine's schedule."""
        with self._lock:
            try:
                routine = self._get_raw(routine_id)
            except RoutineError:
                return
            routine["last_error"] = error
            routine["updated_at"] = utc_now()
            self._save(routine)

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                logger.debug("routine store close failed", exc_info=True)


# ---------------------------------------------------------------------------------------
# Asyncio scheduler
# ---------------------------------------------------------------------------------------


class RoutineScheduler:
    """Polls the store and submits due routines through ``enqueue(routine) -> task_id``."""

    def __init__(
        self,
        store: RoutineStore,
        enqueue: Callable[[dict[str, Any]], Awaitable[str]],
        *,
        poll_seconds: float = 15.0,
    ) -> None:
        self.store = store
        self._enqueue = enqueue
        self.poll_seconds = max(1.0, float(poll_seconds))
        self._task: asyncio.Task[None] | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if self.running:
            return
        self._task = asyncio.create_task(self._loop(), name="zoro-routines")

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass

    async def tick(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Fire every due routine once. Returns the updated routine views."""
        now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        fired: list[dict[str, Any]] = []
        for routine in self.store.due(now):
            task_id: str | None = None
            error: str | None = None
            try:
                task_id = await self._enqueue(routine)
            except Exception as exc:  # noqa: BLE001 - a failed routine must not stop others
                error = getattr(exc, "message", None) or f"{type(exc).__name__}: {exc}"
                if hasattr(exc, "error"):
                    error = f"{exc.error}: {exc.message}"
            updated = self.store.mark_run(
                routine["id"], now=now, task_id=task_id, error=error
            )
            if updated is not None:
                fired.append(updated)
        return fired

    async def run_now(
        self, routine_id: str, *, now: datetime | None = None
    ) -> dict[str, Any]:
        """Submit one routine immediately (independent of its schedule)."""
        now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        routine = self.store.get(routine_id)
        task_id: str | None = None
        error: str | None = None
        try:
            task_id = await self._enqueue(routine)
        except Exception as exc:  # noqa: BLE001
            error = getattr(exc, "message", None) or f"{type(exc).__name__}: {exc}"
            if hasattr(exc, "error"):
                error = f"{exc.error}: {exc.message}"
            self.store.note_error(routine_id, error)
            raise RoutineError(503, "routine_failed", error) from exc
        updated = self.store.mark_run(routine_id, now=now, task_id=task_id, error=None)
        if updated is None:
            raise RoutineError(404, "routine_not_found", "The routine was deleted.")
        return updated

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.poll_seconds)
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.exception("routine scheduler tick failed")


__all__ = [
    "MAX_ROUTINES",
    "RoutineCreateRequest",
    "RoutineError",
    "RoutineListResponse",
    "RoutineResponse",
    "RoutineRunResponse",
    "RoutineSchedule",
    "RoutineScheduler",
    "RoutineStore",
    "RoutineUpdateRequest",
    "RoutineView",
    "compute_next_run",
    "describe_schedule",
    "normalize_schedule",
]
