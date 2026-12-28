"""Durable activity journal: HistoryStore unit tests + /v1/history API tests."""

from __future__ import annotations

import time

from helpers import done_turn, sim_body, wait_task, write_file_turn
from zoro_brain.config import Settings
from zoro_brain.history import HistoryStore


def _snapshot(
    task_id: str,
    *,
    status="completed",
    goal="Write note",
    created="2026-01-01T00:00:00.000Z",
    **extra,
):
    snap = {
        "id": task_id,
        "session_id": task_id,
        "goal": goal,
        "status": status,
        "planner": "sim",
        "desktop": "sim",
        "created_at": created,
        "finished_at": "2026-01-01T00:00:05.000Z",
        "summary": "Done.",
        "steps": [],
        "success_criteria": [],
        "verification": None,
    }
    snap.update(extra)
    return snap


def test_history_store_records_only_terminal_and_upserts(tmp_path):
    store = HistoryStore(tmp_path / "h.db")
    store.record(_snapshot("task_1", status="running"))
    assert store.list()["total"] == 0
    assert store.get("task_1") is None

    store.record(_snapshot("task_1"))
    store.record(_snapshot("task_1", summary="Updated summary"))
    page = store.list()
    assert page["total"] == 1
    assert page["items"][0]["summary"] == "Updated summary"
    store.record(_snapshot(""))  # empty id is ignored
    assert store.list()["total"] == 1
    assert store.get("task_missing") is None
    assert store.stats() == {"total": 1, "by_status": {"completed": 1}}
    store.close()


def test_history_store_filters_orders_and_escapes_like(tmp_path):
    store = HistoryStore(tmp_path / "h.db")
    rows = [
        _snapshot(
            "task_a",
            goal="Write 100% done",
            created="2026-01-01T00:00:01.000Z",
            planner="sim",
        ),
        _snapshot(
            "task_b",
            goal="Open_notepad",
            status="failed",
            created="2026-01-01T00:00:02.000Z",
            planner="openai",
        ),
        _snapshot(
            "task_c",
            goal="Write notes",
            status="unverified",
            created="2026-01-01T00:00:03.000Z",
            planner="openai",
        ),
        _snapshot(
            "task_d",
            goal="Cancel me",
            status="cancelled",
            created="2026-01-01T00:00:04.000Z",
            planner="sim",
        ),
    ]
    for row in rows:
        store.record(row)

    everything = store.list()
    assert [i["id"] for i in everything["items"]] == [
        "task_d",
        "task_c",
        "task_b",
        "task_a",
    ]
    assert everything["total"] == 4

    failed = store.list(status="failed")
    assert [i["id"] for i in failed["items"]] == ["task_b"]
    openai = store.list(planner="openai")
    assert [i["id"] for i in openai["items"]] == ["task_c", "task_b"]

    # `%` and `_` are matched literally, not as SQL wildcards.
    assert [i["id"] for i in store.list(query="100%")["items"]] == ["task_a"]
    assert [i["id"] for i in store.list(query="Open_")["items"]] == ["task_b"]
    assert store.list(query="%")["total"] == 1
    assert store.list(query="not-there")["total"] == 0

    page = store.list(limit=2, offset=1)
    assert [i["id"] for i in page["items"]] == ["task_c", "task_b"]
    assert page["total"] == 4 and page["limit"] == 2 and page["offset"] == 1
    # Limits are clamped to a sane range.
    assert store.list(limit=9999)["limit"] == 200
    assert store.list(limit=0)["limit"] == 1
    assert store.list(offset=-5)["offset"] == 0

    assert store.stats() == {
        "total": 4,
        "by_status": {"completed": 1, "failed": 1, "unverified": 1, "cancelled": 1},
    }
    store.close()


def test_history_survives_reopen(tmp_path):
    path = tmp_path / "h.db"
    first = HistoryStore(path)
    first.record(_snapshot("task_keep"))
    first.close()
    second = HistoryStore(path)
    assert second.get("task_keep")["goal"] == "Write note"
    assert second.list()["total"] == 1
    second.close()


def _history_client(make_client, tmp_path):
    store = HistoryStore(tmp_path / "zoro.db")
    client, orch = make_client(
        app_settings=Settings(companion_url=None, openai_api_key=None), history=store
    )
    return client, orch, store


def test_api_history_journal(make_client, tmp_path):
    client, _orch, _store = _history_client(make_client, tmp_path)

    # Before any task ran, the journal is empty but available.
    r = client.get("/v1/history")
    assert r.status_code == 200
    body = r.json()
    assert body["items"] == [] and body["total"] == 0
    assert body["stats"] == {"total": 0, "by_status": {}}

    # A completed task (with proof) and a failed validation task.
    created = client.post(
        "/v1/tasks",
        json=sim_body(
            "Write note",
            [
                write_file_turn("Writing", "write note.txt hello"),
                done_turn("Wrote note."),
            ],
            success_criteria=[{"type": "file_exists", "path": "note.txt"}],
        ),
    ).json()["task"]
    task = wait_task(client, created["id"])
    assert task["status"] == "completed"

    bad = client.post(
        "/v1/tasks", json={"goal": "x", "planner": "sim", "desktop": "sim"}
    )
    assert bad.status_code == 400

    r = client.get("/v1/history")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["id"] == created["id"]
    assert item["status"] == "completed"
    assert item["verification"]["status"] == "verified"
    assert item["success_criteria"] == [
        {"type": "file_exists", "path": "note.txt", "text": None}
    ]
    assert body["stats"]["by_status"] == {"completed": 1}

    r = client.get(f"/v1/history/{created['id']}")
    assert r.status_code == 200
    assert r.json()["goal"] == "Write note"
    assert r.json()["summary"]

    r = client.get("/v1/history/task_missing")
    assert r.status_code == 404
    assert r.json()["error"] == "task_not_found"

    # Filters + pagination through the API.
    assert client.get("/v1/history?status=failed").json()["total"] == 0
    assert client.get("/v1/history?status=completed").json()["total"] == 1
    assert client.get("/v1/history?planner=sim&q=note").json()["total"] == 1
    assert client.get("/v1/history?q=zzz").json()["total"] == 0
    assert client.get("/v1/history?status=bogus").status_code == 400
    assert client.get("/v1/history?limit=0").status_code == 400


def test_api_history_includes_live_task_fallback(make_client, tmp_path):
    client, _orch, _store = _history_client(make_client, tmp_path)
    # A live task id can be fetched before terminal persistence happens.
    from helpers import type_enter

    body = sim_body(
        "Do risky typing",
        [{"say": "Typing", "actions": type_enter("echo hi")}],
        success_criteria=[{"type": "file_exists", "path": "never.txt"}],
    )
    created = client.post("/v1/tasks", json=body).json()["task"]
    r = client.get(f"/v1/history/{created['id']}")
    assert r.status_code == 200
    assert r.json()["id"] == created["id"]
    # Clean up the live task so the test does not leave a runner waiting for approval.
    client.post(f"/v1/tasks/{created['id']}/cancel")


def test_api_history_persists_across_app_restart(make_client, tmp_path):
    client, _orch, store = _history_client(make_client, tmp_path)
    created = client.post(
        "/v1/tasks",
        json=sim_body(
            "Write note",
            [write_file_turn("Writing", "write note.txt hello"), done_turn("Wrote it.")],
            success_criteria=[{"type": "file_exists", "path": "note.txt"}],
        ),
    ).json()["task"]
    assert wait_task(client, created["id"])["status"] == "completed"

    # A brand-new app process reading the same database still lists the task.
    store2 = HistoryStore(tmp_path / "zoro.db")
    client2, _ = make_client(
        app_settings=Settings(companion_url=None, openai_api_key=None), history=store2
    )
    r = client2.get("/v1/history")
    assert r.status_code == 200
    assert r.json()["total"] == 1
    assert r.json()["items"][0]["id"] == created["id"]
    # The restarted app's live task list is empty (in-memory only)...
    assert client2.get("/v1/tasks").json()["tasks"] == []
    # ...but the journal still serves the durable snapshot.
    assert client2.get(f"/v1/history/{created['id']}").json()["status"] == "completed"


def test_api_history_disabled_without_data_dir(make_client):
    client, _orch = make_client()
    r = client.get("/v1/history")
    assert r.status_code == 503
    assert r.json()["error"] == "history_unavailable"
    r = client.get("/v1/history/task_x")
    assert r.status_code == 503


def test_api_data_dir_enables_history_and_routines(make_client, tmp_path):
    app_settings = Settings(
        companion_url=None, openai_api_key=None, data_dir=str(tmp_path / "data")
    )
    client, _orch = make_client(app_settings=app_settings)
    assert client.get("/v1/history").status_code == 200
    assert client.get("/v1/routines").status_code == 200
    assert client.get("/v1/connections").status_code == 200
    assert (tmp_path / "data" / "zoro.db").exists()


def test_history_records_failed_and_cancelled_tasks(make_client, tmp_path):
    client, orch, _store = _history_client(make_client, tmp_path)

    # Failed: planner unavailable on a live task combination errors during create; instead
    # let a scripted task time out waiting for approval within a tiny budget.
    body = {
        "goal": "Risky typing that waits",
        "planner": "sim",
        "desktop": "sim",
        "max_seconds": 0.3,
        "approval_timeout_seconds": 30,
        "sim_plan": [{"say": "Typing", "actions": [{"type": "type", "text": "del x"}]}],
        "success_criteria": [{"type": "file_exists", "path": "x"}],
    }
    created = client.post("/v1/tasks", json=body).json()["task"]
    task = wait_task(client, created["id"])
    assert task["status"] == "failed"
    item = client.get(f"/v1/history/{created['id']}").json()
    assert item["status"] == "failed"
    assert item["error"] == "timeout"

    # Cancelled: a pending approval can be cancelled.
    from helpers import type_enter

    created = client.post(
        "/v1/tasks",
        json=sim_body(
            "Risky typing", [{"say": "Typing", "actions": type_enter("del important.txt")}]
        ),
    ).json()["task"]
    deadline = time.time() + 5
    while time.time() < deadline:
        current = client.get(f"/v1/tasks/{created['id']}").json()
        if current["status"] == "awaiting_approval":
            break
        time.sleep(0.01)
    assert current["status"] == "awaiting_approval"
    client.post(f"/v1/tasks/{created['id']}/cancel")
    item = client.get(f"/v1/history/{created['id']}").json()
    assert item["status"] == "cancelled"
    statuses = client.get("/v1/history").json()["stats"]["by_status"]
    assert statuses == {"failed": 1, "cancelled": 1}
