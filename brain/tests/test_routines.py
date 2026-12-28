"""Scheduled routines: schedule math, SQLite store, scheduler and HTTP API tests."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone, tzinfo
from types import SimpleNamespace

import pytest

from helpers import wait_task
from zoro_brain.config import Settings
from zoro_brain.orchestrator import ApiError
from zoro_brain.routines import (
    RoutineCreateRequest,
    RoutineError,
    RoutineScheduler,
    RoutineStore,
    RoutineUpdateRequest,
    compute_next_run,
    describe_schedule,
    normalize_schedule,
)

UTC = timezone.utc
LOCAL = datetime.now().astimezone().tzinfo or UTC


def _dt(y, mo, d, h=0, mi=0, s=0):
    return datetime(y, mo, d, h, mi, s, tzinfo=UTC)


def _local(y, mo, d, h=0, mi=0, s=0):
    """A local wall-clock time expressed as the equivalent UTC instant."""
    return datetime(y, mo, d, h, mi, s, tzinfo=LOCAL).astimezone(UTC)


def _iso(value):
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------------------
# Schedule validation + next-run computation
# ---------------------------------------------------------------------------------------


def test_normalize_schedule_shapes():
    assert normalize_schedule({"kind": "daily", "time": "9:05"}) == {
        "kind": "daily",
        "time": "09:05",
    }
    assert normalize_schedule(
        {"kind": "weekly", "time": "18:30", "days": [4, 1, 4]}
    ) == {
        "kind": "weekly",
        "time": "18:30",
        "days": [1, 4],
    }
    assert normalize_schedule({"kind": "interval", "minutes": 15}) == {
        "kind": "interval",
        "minutes": 15,
    }
    assert normalize_schedule({"kind": "once", "at": "2027-01-02T03:04:05+02:00"}) == {
        "kind": "once",
        "at": "2027-01-02T01:04:05Z",
    }


@pytest.mark.parametrize(
    ("raw", "needle"),
    [
        ({}, "kind"),
        ({"kind": "monthly"}, "kind"),
        ({"kind": "daily"}, "HH:MM"),
        ({"kind": "daily", "time": "24:00"}, "between"),
        ({"kind": "daily", "time": "12:60"}, "between"),
        ({"kind": "daily", "time": "noon"}, "HH:MM"),
        ({"kind": "weekly", "time": "09:00"}, "days"),
        ({"kind": "weekly", "time": "09:00", "days": []}, "days"),
        ({"kind": "weekly", "time": "09:00", "days": [7]}, "0 (Monday)"),
        ({"kind": "weekly", "time": "09:00", "days": [True]}, "0 (Monday)"),
        ({"kind": "interval"}, "minutes"),
        ({"kind": "interval", "minutes": 0}, "between 1 and 10080"),
        ({"kind": "interval", "minutes": 10081}, "between 1 and 10080"),
        ({"kind": "interval", "minutes": "5"}, "between 1 and 10080"),
        ({"kind": "once"}, "at"),
        ({"kind": "once", "at": "not-a-date"}, "at"),
        ("daily", "object"),
    ],
)
def test_normalize_schedule_rejects(raw, needle):
    with pytest.raises(RoutineError) as info:
        normalize_schedule(raw)
    assert info.value.status == 400
    assert info.value.error == "invalid_schedule"
    assert needle in info.value.message


class _FixedOffset(tzinfo):
    def __init__(self, hours: int) -> None:
        self._offset = timedelta(hours=hours)

    def utcoffset(self, dt):
        return self._offset

    def dst(self, dt):
        return timedelta(0)

    def tzname(self, dt):
        return f"UTC{self._offset}"


def test_compute_next_daily_in_local_time():
    tz = _FixedOffset(2)  # local time is UTC+2
    schedule = {"kind": "daily", "time": "09:00"}
    # 07:30 local -> today 09:00 local = 07:00 UTC
    assert compute_next_run(schedule, _dt(2026, 3, 1, 5, 30), tz=tz) == _dt(
        2026, 3, 1, 7, 0
    )
    # Exactly 09:00 local -> tomorrow 09:00 local (strictly after)
    assert compute_next_run(schedule, _dt(2026, 3, 1, 7, 0), tz=tz) == _dt(
        2026, 3, 2, 7, 0
    )
    # 10:00 local -> tomorrow 09:00 local
    assert compute_next_run(schedule, _dt(2026, 3, 1, 8, 0), tz=tz) == _dt(
        2026, 3, 2, 7, 0
    )


def test_compute_next_weekly_respects_days_and_rolls_week():
    # 2026-03-02 is a Monday. Weekdays: 0=Mon .. 6=Sun.
    schedule = {"kind": "weekly", "time": "08:15", "days": [2, 4]}  # Wed, Fri
    assert compute_next_run(schedule, _dt(2026, 3, 2, 9, 0), tz=UTC) == _dt(
        2026, 3, 4, 8, 15
    )
    # On Wednesday after the time -> Friday
    assert compute_next_run(schedule, _dt(2026, 3, 4, 8, 16), tz=UTC) == _dt(
        2026, 3, 6, 8, 15
    )
    # On Friday after the time -> next Wednesday (next week)
    assert compute_next_run(schedule, _dt(2026, 3, 6, 23, 0), tz=UTC) == _dt(
        2026, 3, 11, 8, 15
    )
    # Earlier the same day still counts
    assert compute_next_run(schedule, _dt(2026, 3, 4, 7, 0), tz=UTC) == _dt(
        2026, 3, 4, 8, 15
    )


def test_compute_next_interval_and_once():
    after = _dt(2026, 5, 1, 12, 0, 30)
    assert compute_next_run(
        {"kind": "interval", "minutes": 45}, after
    ) == after + timedelta(minutes=45)
    assert compute_next_run(
        {"kind": "once", "at": "2026-05-02T00:00:00Z"}, after
    ) == _dt(2026, 5, 2)
    assert (
        compute_next_run({"kind": "once", "at": "2026-05-01T00:00:00Z"}, after) is None
    )
    assert describe_schedule({"kind": "weekly", "time": "08:15", "days": [0, 6]}) == (
        "weekly on Mon, Sun at 08:15 local"
    )


# ---------------------------------------------------------------------------------------
# Store CRUD + scheduler
# ---------------------------------------------------------------------------------------


def _payload(**overrides):
    payload = {
        "name": "Morning notes",
        "goal": "Write my daily notes",
        "schedule": {"kind": "daily", "time": "09:00"},
    }
    payload.update(overrides)
    return payload


def test_store_create_update_due_and_mark_run(tmp_path):
    store = RoutineStore(tmp_path / "r.db")
    t0 = _local(2026, 3, 1, 8, 0)
    created = store.create(_payload(), now=t0)
    assert created["id"].startswith("rtn_")
    assert created["enabled"] is True
    assert created["planner"] == "auto" and created["desktop"] == "auto"
    assert created["auto_criteria"] is True
    assert created["max_steps"] == 20 and created["max_seconds"] == 240.0
    assert created["success_criteria"] == []
    assert created["next_run_at"] == _iso(_local(2026, 3, 1, 9, 0))
    assert created["last_run_at"] is None

    # Not due before its time.
    assert store.due(t0) == []
    assert store.due(_local(2026, 3, 1, 9, 0)) == [created]

    # Firing advances next_run_at and records the task id.
    t1 = _local(2026, 3, 1, 9, 0, 5)
    updated = store.mark_run(created["id"], now=t1, task_id="task_abc")
    assert updated["last_run_at"] == _iso(t1)
    assert updated["last_task_id"] == "task_abc"
    assert updated["last_error"] is None
    assert updated["next_run_at"] == _iso(_local(2026, 3, 2, 9, 0))
    assert store.due(t1) == []
    assert store.due(_local(2026, 3, 2, 9, 0))[0]["id"] == created["id"]

    # A failing firing still advances and records the error.
    failed = store.mark_run(
        created["id"],
        now=_local(2026, 3, 2, 9, 0, 1),
        task_id=None,
        error="rate_limited: slow",
    )
    assert failed["last_error"] == "rate_limited: slow"
    assert failed["last_task_id"] is None
    assert failed["next_run_at"] == _iso(_local(2026, 3, 3, 9, 0))

    # Update schedule recomputes next run from `now`.
    changed = store.update(
        created["id"],
        {"schedule": {"kind": "interval", "minutes": 30}},
        now=_dt(2026, 3, 2, 10, 0),
    )
    assert changed["schedule"] == {"kind": "interval", "minutes": 30}
    assert changed["next_run_at"] == "2026-03-02T10:30:00Z"

    # Disabling clears next_run_at; enabling recomputes it.
    off = store.update(created["id"], {"enabled": False}, now=_dt(2026, 3, 2, 10, 1))
    assert off["enabled"] is False and off["next_run_at"] is None
    assert store.due(_dt(2026, 12, 31)) == []
    on = store.update(created["id"], {"enabled": True}, now=_dt(2026, 3, 2, 10, 5))
    assert on["enabled"] is True and on["next_run_at"] == "2026-03-02T10:35:00Z"

    # Once routines disable themselves after firing; retire the interval routine so
    # only the one-shot is due on 2026-03-05.
    store.update(created["id"], {"enabled": False}, now=_dt(2026, 3, 5, 11, 0))
    once = store.create(
        _payload(
            name="One-shot", schedule={"kind": "once", "at": "2026-03-05T12:00:00Z"}
        ),
        now=t0,
    )
    assert store.due(_dt(2026, 3, 5, 12, 0))[0]["id"] == once["id"]
    done = store.mark_run(once["id"], now=_dt(2026, 3, 5, 12, 0), task_id="task_once")
    assert done["enabled"] is False and done["next_run_at"] is None
    assert store.due(_dt(2027, 1, 1)) == []

    # Delete
    store.delete(once["id"])
    with pytest.raises(RoutineError) as info:
        store.get(once["id"])
    assert info.value.status == 404 and info.value.error == "routine_not_found"
    assert store.mark_run("rtn_missing", now=t0, task_id="t") is None
    store.close()


def test_store_validation_and_limits(tmp_path):
    store = RoutineStore(tmp_path / "r.db")
    t0 = _dt(2026, 3, 1, 8, 0)
    bad = [
        (_payload(name="   "), "invalid_routine"),
        (_payload(name="x" * 81), "invalid_routine"),
        (_payload(goal=""), "invalid_routine"),
        (_payload(goal="g" * 2001), "invalid_routine"),
        (_payload(schedule={"kind": "daily", "time": "bad"}), "invalid_schedule"),
        (
            _payload(schedule={"kind": "once", "at": "2020-01-01T00:00:00Z"}),
            "invalid_schedule",
        ),
        (_payload(planner="sim"), "invalid_routine"),
        (_payload(desktop="cloud"), "invalid_routine"),
        (_payload(max_steps=0), "invalid_routine"),
        (_payload(max_steps=101), "invalid_routine"),
        (_payload(max_seconds=0), "invalid_routine"),
        (_payload(max_seconds=4000), "invalid_routine"),
        (_payload(success_criteria=[{"type": "nope", "path": "x"}]), "invalid_routine"),
    ]
    for payload, error in bad:
        with pytest.raises(RoutineError) as info:
            store.create(payload, now=t0)
        assert info.value.error == error, payload
    assert store.list_routines() == []

    # A disabled routine never needs a future `once` timestamp.
    past = store.create(
        _payload(
            schedule={"kind": "once", "at": "2020-01-01T00:00:00Z"}, enabled=False
        ),
        now=t0,
    )
    assert past["next_run_at"] is None
    with pytest.raises(RoutineError) as info:
        store.set_enabled(past["id"], True, now=t0)
    assert info.value.error == "invalid_schedule"

    # Valid explicit criteria + fields round-trip.
    explicit = store.create(
        _payload(
            success_criteria=[{"type": "file_exists", "path": "note.txt"}],
            auto_criteria=False,
            max_steps=7,
            max_seconds=90,
            planner="openai",
            desktop="live",
        ),
        now=t0,
    )
    assert explicit["success_criteria"] == [{"type": "file_exists", "path": "note.txt"}]
    assert explicit["auto_criteria"] is False
    assert explicit["max_steps"] == 7 and explicit["max_seconds"] == 90.0
    assert explicit["planner"] == "openai" and explicit["desktop"] == "live"

    # Updating with no-op / missing fields leaves the schedule alone.
    renamed = store.update(
        explicit["id"], {"name": "Renamed"}, now=t0 + timedelta(minutes=1)
    )
    assert renamed["name"] == "Renamed"
    assert renamed["next_run_at"] == explicit["next_run_at"]
    store.close()


def test_store_cap_on_routine_count(tmp_path):
    store = RoutineStore(tmp_path / "r.db")
    t0 = _dt(2026, 3, 1, 8, 0)
    for i in range(100):
        store.create(_payload(name=f"Routine {i}"), now=t0)
    with pytest.raises(RoutineError) as info:
        store.create(_payload(name="One too many"), now=t0)
    assert info.value.error == "too_many_routines"
    store.close()


class _FakeEnqueue:
    def __init__(self, *, fail: Exception | None = None):
        self.calls: list[dict] = []
        self.fail = fail

    async def __call__(self, routine: dict) -> str:
        self.calls.append(routine)
        if self.fail is not None:
            raise self.fail
        return f"task_{len(self.calls)}"


def test_scheduler_tick_fires_due_once_and_survives_failures(tmp_path):
    store = RoutineStore(tmp_path / "r.db")
    t0 = _local(2026, 3, 1, 8, 0)
    daily = store.create(_payload(name="Daily"), now=t0)
    once = store.create(
        _payload(name="Once", schedule={"kind": "once", "at": _iso(_local(2026, 3, 1, 10, 0))}),
        now=t0,
    )
    enqueue = _FakeEnqueue()
    scheduler = RoutineScheduler(store, enqueue, poll_seconds=5)

    # Nothing due yet.
    assert asyncio.run(scheduler.tick(now=t0)) == []
    assert enqueue.calls == []

    # Both the daily (09:00) and the once (10:00) are due at 10:30, in next_run order.
    fired = asyncio.run(scheduler.tick(now=_local(2026, 3, 1, 10, 30)))
    assert [r["id"] for r in fired] == [daily["id"], once["id"]]
    assert [c["name"] for c in enqueue.calls] == ["Daily", "Once"]
    by_id = {r["id"]: r for r in fired}
    assert by_id[daily["id"]]["last_task_id"] == "task_1"
    assert by_id[daily["id"]]["next_run_at"] == _iso(_local(2026, 3, 2, 9, 0))
    assert by_id[once["id"]]["enabled"] is False
    assert by_id[once["id"]]["last_task_id"] == "task_2"

    # Second tick at the same time does nothing (no double-fire).
    assert asyncio.run(scheduler.tick(now=_local(2026, 3, 1, 10, 31))) == []
    assert len(enqueue.calls) == 2

    # A failing enqueue records the error and still advances the schedule.
    failing = _FakeEnqueue(fail=ApiError(429, "daily_limit_reached", "limit hit"))
    scheduler2 = RoutineScheduler(store, failing, poll_seconds=5)
    fired = asyncio.run(scheduler2.tick(now=_local(2026, 3, 2, 9, 0)))
    assert len(fired) == 1
    assert fired[0]["last_error"] == "daily_limit_reached: limit hit"
    assert fired[0]["last_task_id"] is None
    assert fired[0]["next_run_at"] == _iso(_local(2026, 3, 3, 9, 0))
    store.close()


# ---------------------------------------------------------------------------------------
# HTTP API
# ---------------------------------------------------------------------------------------


@pytest.fixture
def routine_client(make_client, tmp_path):
    store = RoutineStore(tmp_path / "r.db")
    client, orch = make_client(
        app_settings=Settings(companion_url=None, openai_api_key=None), routines=store
    )
    return client, orch, store


def test_api_routine_crud_and_validation(routine_client):
    client, _orch, _store = routine_client
    r = client.get("/v1/routines")
    assert r.status_code == 200
    body = r.json()
    assert body["routines"] == []
    assert body["scheduler_running"] is True
    assert "server_time" in body and 0 <= body["weekday"] <= 6

    r = client.post(
        "/v1/routines",
        json={
            "name": "  Morning notes  ",
            "goal": "  Write my daily notes  ",
            "schedule": {"kind": "daily", "time": "9:05"},
            "success_criteria": [{"type": "file_exists", "path": "notes.txt"}],
        },
    )
    assert r.status_code == 201, r.text
    routine = r.json()["routine"]
    assert routine["name"] == "Morning notes"
    assert routine["goal"] == "Write my daily notes"
    assert routine["schedule"] == {"kind": "daily", "time": "09:05"}
    assert routine["next_run_at"] and routine["next_run_at"].endswith("Z")
    assert routine["success_criteria"] == [
        {"type": "file_exists", "path": "notes.txt", "text": None}
    ]
    rid = routine["id"]

    assert [x["id"] for x in client.get("/v1/routines").json()["routines"]] == [rid]
    assert client.get(f"/v1/routines/{rid}").json()["routine"]["id"] == rid

    r = client.patch(f"/v1/routines/{rid}", json={"enabled": False})
    assert r.status_code == 200
    assert r.json()["routine"]["enabled"] is False
    assert r.json()["routine"]["next_run_at"] is None
    r = client.patch(
        f"/v1/routines/{rid}",
        json={
            "enabled": True,
            "schedule": {"kind": "weekly", "time": "18:00", "days": [0, 2]},
        },
    )
    assert r.status_code == 200
    assert r.json()["routine"]["enabled"] is True
    assert r.json()["routine"]["schedule"] == {
        "kind": "weekly",
        "time": "18:00",
        "days": [0, 2],
    }
    assert r.json()["routine"]["next_run_at"] is not None

    # Validation failures come back as structured errors.
    bad_payloads = [
        ({"name": "R"}, "validation_failed"),
        (
            {"name": "R", "goal": "G", "schedule": {"kind": "hourly"}},
            "validation_failed",
        ),
        (
            {"name": "R", "goal": "G", "schedule": {"kind": "daily", "time": "99:99"}},
            "invalid_schedule",
        ),
        (
            {
                "name": "R",
                "goal": "G",
                "schedule": {"kind": "weekly", "time": "09:00", "days": []},
            },
            "invalid_schedule",
        ),
        (
            {
                "name": "R",
                "goal": "G",
                "schedule": {"kind": "once", "at": "2000-01-01T00:00:00Z"},
            },
            "invalid_schedule",
        ),
        (
            {"name": "R", "goal": "G", "schedule": {"kind": "interval", "minutes": 0}},
            "validation_failed",
        ),
        (
            {
                "name": "R",
                "goal": "G",
                "schedule": {"kind": "daily", "time": "09:00"},
                "planner": "sim",
            },
            "validation_failed",
        ),
        (
            {
                "name": "R",
                "goal": "G",
                "schedule": {"kind": "daily", "time": "09:00"},
                "extra": 1,
            },
            "validation_failed",
        ),
    ]
    for payload, error in bad_payloads:
        r = client.post("/v1/routines", json=payload)
        assert r.status_code == 400, payload
        assert r.json()["error"] == error, payload

    assert client.get("/v1/routines/rtn_missing").status_code == 404
    assert (
        client.patch("/v1/routines/rtn_missing", json={"name": "X"}).status_code == 404
    )
    assert client.delete("/v1/routines/rtn_missing").status_code == 404

    r = client.delete(f"/v1/routines/{rid}")
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert client.get(f"/v1/routines/{rid}").status_code == 404


def test_api_routine_run_now_creates_task(routine_client, monkeypatch):
    client, orch, _store = routine_client
    routine = client.post(
        "/v1/routines",
        json={
            "name": "Note",
            "goal": "Write a note",
            "schedule": {"kind": "daily", "time": "09:00"},
            "planner": "auto",
            "desktop": "sim",
            "auto_criteria": False,
            "success_criteria": [{"type": "file_exists", "path": "note.txt"}],
        },
    ).json()["routine"]
    captured = []

    async def fake_create_task(req):
        captured.append(req)
        return SimpleNamespace(id="task_fake_1")

    monkeypatch.setattr(orch, "create_task", fake_create_task)
    before = client.get(f"/v1/routines/{routine['id']}").json()["routine"][
        "next_run_at"
    ]
    r = client.post(f"/v1/routines/{routine['id']}/run-now")
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["ok"] is True and body["task_id"] == "task_fake_1"
    assert body["routine"]["last_task_id"] == "task_fake_1"
    assert body["routine"]["last_error"] is None
    assert body["routine"]["last_run_at"] is not None
    # Manual run-now does not disable the routine or clear its next run.
    assert body["routine"]["next_run_at"] is not None
    assert body["routine"]["enabled"] is True
    assert before is not None
    assert len(captured) == 1
    req = captured[0]
    assert req.goal == "Write a note"
    assert req.desktop == "sim"
    assert req.auto_criteria is False
    assert [c.path for c in req.success_criteria] == ["note.txt"]
    assert req.metadata["source"] == "routine"
    assert req.metadata["routine_id"] == routine["id"]
    assert req.metadata["routine_name"] == "Note"
    assert client.post("/v1/routines/rtn_missing/run-now").status_code == 404


def test_api_routine_run_now_reports_planner_failure_and_executes_for_real(
    routine_client,
):
    client, _orch, _store = routine_client
    routine = client.post(
        "/v1/routines",
        json={
            "name": "Needs brain",
            "goal": "Write a note",
            "schedule": {"kind": "daily", "time": "09:00"},
            "planner": "auto",
            "desktop": "sim",
            "success_criteria": [{"type": "file_exists", "path": "note.txt"}],
        },
    ).json()["routine"]

    # Without an OpenAI connection or planner factory, auto cannot plan this routine.
    r = client.post(f"/v1/routines/{routine['id']}/run-now")
    assert r.status_code == 503
    body = r.json()
    assert body["error"] == "routine_failed"
    assert "planner" in body["message"].lower()
    stored = client.get(f"/v1/routines/{routine['id']}").json()["routine"]
    assert "planner" in stored["last_error"].lower()
    assert stored["last_task_id"] is None
    # The failed manual run did not consume the schedule.
    assert stored["next_run_at"] == routine["next_run_at"]


def test_api_routines_disabled_without_data_dir(make_client):
    client, _ = make_client()
    r = client.get("/v1/routines")
    assert r.status_code == 503
    assert r.json()["error"] == "routines_unavailable"
    r = client.post(
        "/v1/routines",
        json={"name": "X", "goal": "Y", "schedule": {"kind": "daily", "time": "09:00"}},
    )
    assert r.status_code == 503


def test_routine_request_models_reject_extra_fields():
    with pytest.raises(Exception):
        RoutineCreateRequest(
            name="X", goal="Y", schedule={"kind": "daily", "time": "09:00"}, bogus=True
        )
    model = RoutineUpdateRequest(name="Only name")
    assert model.model_dump(exclude_unset=True) == {"name": "Only name"}


def test_api_routine_scheduler_is_real(make_client, tmp_path, monkeypatch):
    """End-to-end scheduler tick through the app-owned orchestrator submits a task."""
    store = RoutineStore(tmp_path / "r.db")
    client, orch = make_client(
        app_settings=Settings(companion_url=None, openai_api_key=None), routines=store
    )
    routine = client.post(
        "/v1/routines",
        json={
            "name": "Sim routine",
            "goal": "Write note",
            "schedule": {"kind": "interval", "minutes": 5},
            "desktop": "sim",
            "auto_criteria": False,
            "success_criteria": [{"type": "file_exists", "path": "note.txt"}],
        },
    ).json()["routine"]
    created = []
    original_create_task = orch.create_task

    class RecordingOrch:
        async def create_task(self, request):
            created.append(request)
            from zoro_brain.models import TaskRequest

            return await original_create_task(
                TaskRequest(
                    goal="Write note",
                    planner="sim",
                    desktop="sim",
                    sim_plan=[
                        {
                            "say": "Writing",
                            "actions": [
                                {"type": "type", "text": "write note.txt ok"},
                                {"type": "keypress", "keys": ["enter"]},
                            ],
                        },
                        {"done": "ok"},
                    ],
                    success_criteria=request.success_criteria,
                    metadata=request.metadata,
                )
            )

    orch.create_task = RecordingOrch().create_task
    scheduler = client.app.state.routine_scheduler
    # Force the routine due now, then tick through the TestClient event loop.
    raw = store._get_raw(routine["id"])
    raw["next_run_at"] = "2000-01-01T00:00:00Z"
    store._save(raw)
    fired = client.portal.call(scheduler.tick)
    assert len(fired) == 1
    task_id = fired[0]["last_task_id"]
    assert task_id and task_id.startswith("task_")
    assert len(created) == 1
    final = wait_task(client, task_id)
    assert final["status"] == "completed"
    assert final["metadata"]["source"] == "routine"
    assert final["metadata"]["routine_id"] == routine["id"]
    # Tick advances the routine to a future run.
    after = client.get(f"/v1/routines/{routine['id']}").json()["routine"]
    assert after["next_run_at"] != "2000-01-01T00:00:00Z"
    assert after["last_error"] is None
