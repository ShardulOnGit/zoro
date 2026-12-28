"""User safety policies: app blocklist, Do Not Disturb, Watch mode and takeover guard.

Policies are stored in ``<data_dir>/policies.json`` and written atomically. The file is
user-editable configuration; a corrupt file fails closed (tasks refuse to act and DND
suppresses chatter) until the user fixes or removes it.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, time as dtime, timezone
from pathlib import Path
from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    field_validator,
    model_validator,
)

DEFAULT_DND_START = "22:00"
DEFAULT_DND_END = "07:00"
MAX_BLOCKED_APPS = 64
MAX_APP_NAME = 80


class PolicyError(Exception):
    """A policy operation failed; ``status``/``error`` map straight to the API."""

    def __init__(self, status: int, error: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.error = error
        self.message = message


def _parse_hhmm(value: str, field: str) -> dtime:
    parts = value.strip().split(":")
    if len(parts) != 2 or not all(len(p) == 2 and p.isdigit() for p in parts):
        raise ValueError(f"`{field}` must be 24h HH:MM (for example 22:00).")
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"`{field}` must be between 00:00 and 23:59.")
    return dtime(hour=hour, minute=minute)


class DndPolicy(BaseModel):
    """Quiet hours. Disabled = never; enabled with no window = always on."""

    model_config = ConfigDict(extra="forbid", strict=True)

    enabled: bool = False
    start: str = DEFAULT_DND_START
    end: str = DEFAULT_DND_END
    # Days (0 = Monday .. 6 = Sunday) on which the quiet window starts; None = every day.
    days: list[int] | None = None

    @field_validator("start", "end")
    @classmethod
    def _check_time(cls, value: str) -> str:
        parsed = _parse_hhmm(value, "time")
        return f"{parsed.hour:02d}:{parsed.minute:02d}"

    @field_validator("days", mode="before")
    @classmethod
    def _check_days(cls, value: Any) -> list[int] | None:
        if value is None:
            return None
        if not isinstance(value, (list, tuple)):
            raise ValueError("`days` must be a list of 0 (Mon) .. 6 (Sun), or null.")
        if not value:
            raise ValueError(
                "`days` must be a non-empty list of 0 (Mon) .. 6 (Sun), or null."
            )
        clean: set[int] = set()
        for day in value:
            if isinstance(day, bool) or not isinstance(day, int) or not (0 <= day <= 6):
                raise ValueError(
                    "`days` must contain integers 0 (Monday) through 6 (Sunday)."
                )
            clean.add(day)
        return sorted(clean)

    @model_validator(mode="after")
    def _window(self) -> "DndPolicy":
        start = _parse_hhmm(self.start, "start")
        end = _parse_hhmm(self.end, "end")
        if self.days is not None and start == end:
            raise ValueError("An all-day quiet window needs `days` to be null.")
        return self

    def active(self, now: datetime | None = None) -> bool:
        """True when Do Not Disturb is active at ``now`` (local time by default)."""
        if not self.enabled:
            return False
        now = (now or datetime.now().astimezone()).astimezone()
        start = _parse_hhmm(self.start, "start")
        if start == _parse_hhmm(self.end, "end"):
            return True  # equal times = all day
        days = set(self.days) if self.days is not None else set(range(7))
        weekday = now.weekday()
        minute = now.hour * 60 + now.minute
        start_m = start.hour * 60 + start.minute
        end_m = (
            _parse_hhmm(self.end, "end").hour * 60 + _parse_hhmm(self.end, "end").minute
        )
        if start_m < end_m:
            return weekday in days and start_m <= minute < end_m
        # Overnight window: starts on a listed day and ends the following morning.
        if weekday in days and minute >= start_m:
            return True
        return ((weekday - 1) % 7) in days and minute < end_m


class PoliciesView(BaseModel):
    model_config = ConfigDict(extra="forbid")

    blocked_apps: list[str] = Field(default_factory=list)
    dnd: DndPolicy = Field(default_factory=DndPolicy)
    watch_mode: StrictBool = False
    takeover_on_input: StrictBool = True
    backups_enabled: StrictBool = True

    @field_validator("blocked_apps")
    @classmethod
    def _check_blocked_apps(cls, value: list[str]) -> list[str]:
        return normalize_blocked_apps(value)


class PoliciesResponse(PoliciesView):
    dnd_active: bool = False
    server_time: str
    weekday: int


class PolicyUpdateRequest(BaseModel):
    """PATCH body: omitted fields stay unchanged; ``dnd`` replaces the whole DND policy."""

    model_config = ConfigDict(extra="forbid")

    blocked_apps: list[str] | None = None
    dnd: DndPolicy | None = None
    watch_mode: StrictBool | None = None
    takeover_on_input: StrictBool | None = None
    backups_enabled: StrictBool | None = None


def normalize_blocked_apps(apps: list[str]) -> list[str]:
    """Validate and de-duplicate app names (plain exe/app names, no paths or wildcards)."""
    if not isinstance(apps, list):
        raise ValueError("`blocked_apps` must be a list of app names.")
    if len(apps) > MAX_BLOCKED_APPS:
        raise ValueError(f"`blocked_apps` is limited to {MAX_BLOCKED_APPS} entries.")
    out: list[str] = []
    seen: set[str] = set()
    for raw in apps:
        if not isinstance(raw, str):
            raise ValueError("Each blocked app must be text.")
        name = raw.strip()
        if not name:
            raise ValueError("A blocked app name cannot be empty.")
        if len(name) > MAX_APP_NAME:
            raise ValueError(
                f"A blocked app name is limited to {MAX_APP_NAME} characters."
            )
        if any(ch in name for ch in '/\\:*?"<>|') or ".." in name:
            raise ValueError(
                f"Use a plain app or process name (for example 'banking' or 'banking.exe'), not a path: {name!r}."
            )
        if any(ord(ch) < 32 for ch in name):
            raise ValueError("A blocked app name cannot contain control characters.")
        key = app_key(name)
        if key in seen:
            continue
        seen.add(key)
        out.append(name)
    return out


def app_key(name: str) -> str:
    """Comparison key: case-insensitive, trailing '.exe' ignored, surrounding spaces trimmed."""
    key = name.strip().casefold()
    if key.endswith(".exe"):
        key = key[:-4]
    return key


def _defaults() -> dict[str, Any]:
    return PoliciesView().model_dump(mode="json")


class PolicyStore:
    """Thread-safe JSON policy store. ``path=None`` keeps policies in memory (dev mode)."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else None
        self._lock = threading.RLock()
        self._memory: dict[str, Any] = _defaults()
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    # ---- persistence -------------------------------------------------------------
    def _read(self) -> dict[str, Any]:
        if self.path is None:
            return dict(self._memory)
        if not self.path.exists():
            return _defaults()
        try:
            raw = self.path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError) as exc:
            raise PolicyError(
                500,
                "policies_corrupt",
                f"The policy file {self.path.name} could not be read ({type(exc).__name__}). "
                "Fix or remove it before Zoro can act.",
            ) from exc
        if not isinstance(data, dict):
            raise PolicyError(
                500,
                "policies_corrupt",
                f"The policy file {self.path.name} is not a JSON object. Fix or remove it.",
            )
        try:
            return PoliciesView.model_validate(data).model_dump(mode="json")
        except Exception as exc:  # noqa: BLE001
            raise PolicyError(
                500,
                "policies_corrupt",
                f"The policy file {self.path.name} is invalid: {exc}",
            ) from exc

    def _write(self, data: dict[str, Any]) -> None:
        if self.path is None:
            self._memory = dict(data)
            return
        payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(payload, encoding="utf-8", newline="\n")
            os.replace(tmp, self.path)
        except OSError as exc:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise PolicyError(
                500,
                "policies_unavailable",
                f"Could not save policies: {type(exc).__name__}: {exc}",
            ) from exc

    # ---- public API --------------------------------------------------------------
    def get(self) -> PoliciesView:
        with self._lock:
            return PoliciesView.model_validate(self._read())

    def update(self, patch: dict[str, Any]) -> PoliciesView:
        with self._lock:
            current = self._read()
            if "blocked_apps" in patch and patch["blocked_apps"] is not None:
                try:
                    current["blocked_apps"] = normalize_blocked_apps(
                        patch["blocked_apps"]
                    )
                except ValueError as exc:
                    raise PolicyError(400, "invalid_policy", str(exc)) from exc
            if "dnd" in patch and patch["dnd"] is not None:
                try:
                    dnd = DndPolicy.model_validate(patch["dnd"])
                except Exception as exc:  # noqa: BLE001
                    raise PolicyError(
                        400, "invalid_policy", f"Invalid DND policy: {exc}"
                    ) from exc
                current["dnd"] = dnd.model_dump(mode="json")
            for flag in ("watch_mode", "takeover_on_input", "backups_enabled"):
                if flag in patch and patch[flag] is not None:
                    current[flag] = bool(patch[flag])
            self._write(current)
            return PoliciesView.model_validate(current)

    def is_dnd_active(self, now: datetime | None = None) -> bool:
        return self.get().dnd.active(now)

    def response(self) -> PoliciesResponse:
        view = self.get()
        now = datetime.now(timezone.utc)
        local = now.astimezone()
        return PoliciesResponse(
            **view.model_dump(mode="json"),
            dnd_active=view.dnd.active(local),
            server_time=now.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            weekday=local.weekday(),
        )


__all__ = [
    "DEFAULT_DND_END",
    "DEFAULT_DND_START",
    "DndPolicy",
    "MAX_BLOCKED_APPS",
    "PoliciesResponse",
    "PoliciesView",
    "PolicyError",
    "PolicyStore",
    "PolicyUpdateRequest",
    "app_key",
    "normalize_blocked_apps",
]
