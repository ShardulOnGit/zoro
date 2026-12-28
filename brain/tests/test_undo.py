"""Workspace backups, Undo, result cards and the local journal UI."""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from helpers import (
    approve,
    collect_stream,
    create_task,
    done_turn,
    sim_body,
    type_enter,
    wait_approval,
    wait_task,
    write_file_turn,
)
from zoro_brain import backups as backups_mod
from zoro_brain.backups import (
    BackupError,
    BackupStore,
    BackupTooLarge,
    apply_snapshot,
    normalize_rel,
    snapshot_tree,
)
from zoro_brain.config import Settings
from zoro_brain.desktop import ActionResult, PathOutsideWorkspace, SimDesktop
from zoro_brain.history import HistoryStore
from zoro_brain.models import TaskRequest
from zoro_brain.orchestrator import Orchestrator
from zoro_brain.planner import PlannerTurn, StepFeedback
from zoro_brain.policies import PolicyStore


# ---------------------------------------------------------------------------------------
# Backup primitives
# ---------------------------------------------------------------------------------------


def test_normalize_rel_rejects_escapes_and_normalizes():
    assert normalize_rel("a/b.txt") == "a/b.txt"
    assert normalize_rel("./a.txt") == "a.txt"
    assert normalize_rel("a\\b\\c.txt") == "a/b/c.txt"
    for bad in (
        "",
        ".",
        "/etc/passwd",
        "C:\\Windows\\win.ini",
        "..\\x",
        "a/../../b",
        ".zoro/x",
        ".git/HEAD",
        "a\x00b",
    ):
        with pytest.raises(ValueError):
            normalize_rel(bad)


def test_backup_store_memory_create_read_list_delete():
    store = BackupStore(None)
    files = {"a.txt": b"hello", "sub/b.bin": b"\x00\x01"}
    info = store.create("task_1", 0, files, workspace=None)
    assert info.id.startswith("bkp_") and len(info.id) == 16
    assert info.file_count == 2 and info.total_bytes == 7
    assert info.workspace is None
    assert store.get(info.id) == info
    assert store.read_files(info.id) == files
    other = store.create("task_2", 0, {}, workspace=None)
    assert [i.id for i in store.list_for_task("task_1")] == [info.id]
    assert store.get(other.id).file_count == 0
    assert store.read_files(other.id) == {}

    # Returned files are a copy: mutating it does not corrupt the snapshot.
    got = store.read_files(info.id)
    got["a.txt"] = b"changed"
    assert store.read_files(info.id)["a.txt"] == b"hello"

    assert store.delete(info.id) is True
    assert store.get(info.id) is None
    assert store.delete(info.id) is False
    assert store.get("../etc") is None


def test_backup_store_disk_roundtrip_integrity_and_task_lookup(tmp_path):
    root = tmp_path / "backups"
    store = BackupStore(root)
    info = store.create(
        "task_a",
        2,
        {"notes/a.txt": b"alpha", "b.txt": b"beta"},
        workspace=str(tmp_path),
    )
    assert info.workspace == str(tmp_path)
    folder = root / info.id
    assert (folder / "manifest.json").is_file()
    assert (folder / "files" / "notes" / "a.txt").read_bytes() == b"alpha"
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["task_id"] == "task_a" and manifest["step"] == 2
    assert {f["path"] for f in manifest["files"]} == {"notes/a.txt", "b.txt"}

    # A fresh store (new process) reads everything back from disk.
    reopened = BackupStore(root)
    assert reopened.get(info.id) == info
    assert reopened.read_files(info.id) == {"notes/a.txt": b"alpha", "b.txt": b"beta"}
    assert [i.id for i in reopened.list_for_task("task_a")] == [info.id]
    assert reopened.list_for_task("someone_else") == []

    # Tampering with a stored file is detected.
    (folder / "files" / "b.txt").write_bytes(b"tampered")
    with pytest.raises(BackupError):
        reopened.read_files(info.id)

    assert reopened.delete(info.id) is True
    assert not folder.exists()
    assert reopened.get(info.id) is None


def test_backup_store_limits(tmp_path, monkeypatch):
    monkeypatch.setattr(backups_mod, "MAX_BACKUP_FILES", 2)
    monkeypatch.setattr(backups_mod, "MAX_BACKUP_TOTAL_BYTES", 5)
    store = BackupStore(tmp_path / "b")
    with pytest.raises(BackupTooLarge):
        store.create("t", 0, {"a": b"1", "b": b"2", "c": b"3"})
    with pytest.raises(BackupTooLarge):
        store.create("t", 0, {"a": b"123", "b": b"456"})
    assert store.list_for_task("t") == []


def test_snapshot_tree_and_apply_snapshot_restore_workspace(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    (ws / "sub").mkdir(parents=True)
    (ws / "a.txt").write_text("original", encoding="utf-8")
    (ws / "sub" / "b.txt").write_text("keep me", encoding="utf-8")
    (ws / ".zoro").mkdir()
    (ws / ".zoro" / "internal.txt").write_text("ignored", encoding="utf-8")
    (ws / ".git").mkdir()
    (ws / ".git" / "HEAD").write_text("ignored", encoding="utf-8")

    snapshot = snapshot_tree(ws)
    assert snapshot == {"a.txt": b"original", "sub/b.txt": b"keep me"}

    # Simulate what a task does: edit, delete, create (including nested dirs).
    (ws / "a.txt").write_text("changed", encoding="utf-8")
    (ws / "sub" / "b.txt").unlink()
    (ws / "new" / "deep").mkdir(parents=True)
    (ws / "new" / "deep" / "created.txt").write_text("new", encoding="utf-8")
    (ws / ".zoro" / "still.txt").write_text("kept", encoding="utf-8")

    restored, removed = apply_snapshot(ws, snapshot)
    assert restored == ["a.txt", "sub/b.txt"]
    assert removed == ["new/deep/created.txt"]
    assert (ws / "a.txt").read_text(encoding="utf-8") == "original"
    assert (ws / "sub" / "b.txt").read_text(encoding="utf-8") == "keep me"
    assert not (ws / "new" / "deep" / "created.txt").exists()
    assert not (ws / "new").exists()  # empty dirs cleaned up
    assert (ws / ".zoro" / "internal.txt").exists()
    assert (ws / ".zoro" / "still.txt").exists()
    assert (ws / ".git" / "HEAD").exists()

    # Escaping paths are refused by apply_snapshot too.
    with pytest.raises(ValueError):
        apply_snapshot(ws, {"../outside.txt": b"x"})


def test_snapshot_tree_skips_symlinks_and_enforces_limits(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "big.bin").write_bytes(b"x" * 32)
    (ws / "ok.txt").write_text("ok", encoding="utf-8")
    monkeypatch.setattr(backups_mod, "MAX_BACKUP_FILE_BYTES", 16)
    with pytest.raises(BackupTooLarge):
        snapshot_tree(ws)
    monkeypatch.setattr(backups_mod, "MAX_BACKUP_FILE_BYTES", 1024)
    monkeypatch.setattr(backups_mod, "MAX_BACKUP_TOTAL_BYTES", 16)
    with pytest.raises(BackupTooLarge):
        snapshot_tree(ws)
    monkeypatch.setattr(backups_mod, "MAX_BACKUP_TOTAL_BYTES", 1024)
    assert set(snapshot_tree(ws)) == {"big.bin", "ok.txt"}
    # A missing workspace snapshots as empty.
    assert snapshot_tree(tmp_path / "missing") == {}


def test_sim_desktop_snapshot_and_restore():
    driver = SimDesktop(initial_files={"a.txt": "old", "keep.txt": "k"})
    snap = driver.snapshot_workspace()
    driver.files["a.txt"] = "new"
    driver.files["added.txt"] = "added"
    restored, removed = driver.restore_workspace(snap)
    assert driver.files == {"a.txt": "old", "keep.txt": "k"}
    assert restored == ["a.txt", "keep.txt"]
    assert removed == ["added.txt"]


# ---------------------------------------------------------------------------------------
# Undo through the API (sim desktop, in-memory backups in dev mode)
# ---------------------------------------------------------------------------------------


def test_sim_task_takes_backup_and_undo_restores_files(make_client):
    client, orch = make_client()
    body = sim_body(
        "Update notes",
        [
            write_file_turn("Updating", "write keep.txt new"),
            write_file_turn("Adding", "write added.txt hello"),
            done_turn("Updated the notes."),
        ],
        success_criteria=[
            {"type": "file_contains", "path": "keep.txt", "text": "new"},
            {"type": "file_exists", "path": "added.txt"},
        ],
        initial_files={"keep.txt": "old", "remove.txt": "gone"},
    )
    created = create_task(client, body)
    assert created["result_card"] is None
    task = wait_task(client, created["id"])
    assert task["status"] == "completed", task
    assert task["backup_id"] and task["backup_id"].startswith("bkp_")
    assert task["undo_available"] is True
    assert task["undone_at"] is None
    assert task["stats"]["backups_created"] == 1
    assert task["steps"][0]["backup_id"] == task["backup_id"]
    assert all(step["backup_id"] in (None, task["backup_id"]) for step in task["steps"])

    driver = orch.records[task["id"]].driver
    assert driver.files["keep.txt"] == "new"
    assert "added.txt" in driver.files

    events = collect_stream(client, task["id"])
    backup_events = [e for e in events if e["type"] == "backup.created"]
    assert len(backup_events) == 1
    assert backup_events[0]["data"]["backup_id"] == task["backup_id"]
    assert backup_events[0]["data"]["file_count"] == 2

    response = client.post(f"/v1/tasks/{task['id']}/undo")
    assert response.status_code == 200, response.text
    undone = response.json()
    assert undone["ok"] is True
    assert undone["backup_id"] == task["backup_id"]
    assert undone["removed_files"] == ["added.txt"]
    assert sorted(undone["restored_files"]) == ["keep.txt", "remove.txt"]
    assert undone["undone_at"]
    assert undone["task"]["undo_available"] is False
    assert undone["task"]["undone_at"] == undone["undone_at"]
    assert undone["task"]["result_card"]["undo_available"] is False
    assert undone["task"]["result_card"]["headline"].startswith("Undone. ")

    # The simulated desktop is back to its exact pre-task state.
    assert driver.files == {"keep.txt": "old", "remove.txt": "gone"}

    # The task view and events reflect the undo, and undo cannot run twice.
    current = wait_task(client, task["id"])
    assert current["undo_available"] is False and current["undone_at"]
    assert (
        client.post(f"/v1/tasks/{task['id']}/undo").json()["error"]
        == "undo_already_done"
    )
    assert client.post(f"/v1/tasks/{task['id']}/undo").status_code == 409
    bus_events = orch.bus.history(task["id"])
    undone_events = [e for e in bus_events if e.type == "task.undone"]
    assert len(undone_events) == 1
    assert undone_events[0].data["backup_id"] == task["backup_id"]
    assert undone_events[0].data["removed_files"] == ["added.txt"]
    assert undone_events[0].data["task"]["undo_available"] is False


def test_undo_unavailable_when_nothing_executed(make_client):
    client, _orch = make_client()
    body = sim_body(
        "Just claim",
        [done_turn("Pretended to work.")],
        success_criteria=[{"type": "file_exists", "path": "nope.txt"}],
        max_steps=1,
    )
    created = create_task(client, body)
    task = wait_task(client, created["id"])
    assert task["status"] != "completed"
    assert task["backup_id"] is None
    assert task["undo_available"] is False
    response = client.post(f"/v1/tasks/{task['id']}/undo")
    assert response.status_code == 409
    assert response.json()["error"] == "undo_unavailable"


def test_backups_disabled_by_policy(make_client, tmp_path):
    policies = PolicyStore(tmp_path / "policies.json")
    policies.update({"backups_enabled": False})
    client, _orch = make_client(
        app_settings=Settings(companion_url=None, openai_api_key=None),
        policies=policies,
    )
    body = sim_body(
        "Write note",
        [write_file_turn("Writing", "write note.txt hi"), done_turn("Wrote it.")],
        success_criteria=[{"type": "file_exists", "path": "note.txt"}],
    )
    created = create_task(client, body)
    task = wait_task(client, created["id"])
    assert task["status"] == "completed"
    assert task["backup_id"] is None
    assert task["undo_available"] is False
    assert task["stats"].get("backups_created", 0) == 0
    assert (
        client.post(f"/v1/tasks/{task['id']}/undo").json()["error"]
        == "undo_unavailable"
    )


def test_denied_watch_step_takes_no_backup(make_client, tmp_path):
    policies = PolicyStore(tmp_path / "policies.json")
    policies.update({"watch_mode": True})
    client, _orch = make_client(
        app_settings=Settings(companion_url=None, openai_api_key=None),
        policies=policies,
    )
    body = sim_body(
        "Write note",
        [write_file_turn("Writing", "write note.txt no"), done_turn("Done.")],
        success_criteria=[{"type": "file_exists", "path": "note.txt"}],
        max_steps=1,
    )
    created = create_task(client, body)
    waiting = wait_approval(client, created["id"])
    assert (
        approve(
            client, created["id"], waiting["pending_approval"]["id"], "deny"
        ).status_code
        == 200
    )
    task = wait_task(client, created["id"])
    assert task["status"] != "completed"
    assert task["backup_id"] is None
    assert task["stats"].get("backups_created", 0) == 0


def test_undo_unknown_task_is_404(make_client):
    client, _orch = make_client()
    response = client.post("/v1/tasks/does-not-exist/undo")
    assert response.status_code == 404
    assert response.json()["error"] == "task_not_found"


def test_undo_before_task_finishes_is_rejected(make_client, tmp_path):
    policies = PolicyStore(tmp_path / "policies.json")
    policies.update({"watch_mode": True})
    client, _orch = make_client(
        app_settings=Settings(companion_url=None, openai_api_key=None),
        policies=policies,
    )
    body = sim_body(
        "Write note",
        [write_file_turn("Writing", "write note.txt hi"), done_turn("Done.")],
        success_criteria=[{"type": "file_exists", "path": "note.txt"}],
    )
    created = create_task(client, body)
    wait_approval(client, created["id"])
    response = client.post(f"/v1/tasks/{created['id']}/undo")
    assert response.status_code == 409
    assert response.json()["error"] == "task_running"
    approve(
        client,
        created["id"],
        client.get(f"/v1/tasks/{created['id']}").json()["pending_approval"]["id"],
        "approve",
    )
    assert wait_task(client, created["id"])["status"] == "completed"


# ---------------------------------------------------------------------------------------
# Persistent data dir: history snapshot updated, and undo after a restart
# ---------------------------------------------------------------------------------------


def test_undo_updates_history_and_persists_backup(make_client, tmp_path):
    data_dir = tmp_path / "data"
    settings = Settings(
        companion_url=None,
        openai_api_key=None,
        data_dir=str(data_dir),
        workspace=str(tmp_path / "ws"),
    )
    client, _orch = make_client(app_settings=settings)
    body = sim_body(
        "Write note",
        [write_file_turn("Writing", "write note.txt hi"), done_turn("Wrote it.")],
        success_criteria=[{"type": "file_exists", "path": "note.txt"}],
    )
    created = create_task(client, body)
    task = wait_task(client, created["id"])
    assert task["status"] == "completed"
    assert (
        data_dir / ".zoro" / "backups" / task["backup_id"] / "manifest.json"
    ).is_file()

    recorded = client.get(f"/v1/history/{task['id']}").json()
    assert recorded["undo_available"] is True
    assert recorded["result_card"]["verified"] is True

    undone = client.post(f"/v1/tasks/{task['id']}/undo").json()
    assert undone["task"]["undone_at"]

    after = client.get(f"/v1/history/{task['id']}").json()
    assert after["undone_at"] == undone["task"]["undone_at"]
    assert after["undo_available"] is False
    assert after["result_card"]["undone_at"] == undone["task"]["undone_at"]
    assert after["result_card"]["headline"].startswith("Undone. ")
    assert after["result_card"]["undo_available"] is False


class _WorkspaceDriver:
    """Desktop test double that edits real files in a temporary workspace."""

    name = "workspace-test"
    takeover_detected_flag = False

    def __init__(self, workspace) -> None:
        self.workspace = workspace
        self.executed = 0

    def takeover_detected(self) -> bool:
        return self.takeover_detected_flag

    def snapshot_workspace(self):
        return snapshot_tree(self.workspace)

    def restore_workspace(self, files):
        return apply_snapshot(self.workspace, files)

    async def execute(self, action):
        self.executed += 1
        ws = self.workspace
        (ws / "existing.txt").write_text("changed by task", encoding="utf-8")
        (ws / "created.txt").write_text("brand new", encoding="utf-8")
        (ws / "obsolete.txt").unlink(missing_ok=True)
        return ActionResult(True, "edited workspace")

    async def file_exists(self, path):
        target = self.workspace / path
        if self.workspace.resolve() not in target.resolve().parents:
            raise PathOutsideWorkspace(path)
        return target.is_file()

    async def read_text(self, path):
        target = self.workspace / path
        if self.workspace.resolve() not in target.resolve().parents:
            raise PathOutsideWorkspace(path)
        return target.read_text(encoding="utf-8") if target.is_file() else None

    async def file_contains(self, path, text):
        content = await self.read_text(path)
        return None if content is None else text in content

    async def file_equals(self, path, text):
        content = await self.read_text(path)
        return None if content is None else content.rstrip("\n") == text.rstrip("\n")

    async def file_sha256(self, path):
        import hashlib

        content = await self.read_text(path)
        return (
            None
            if content is None
            else hashlib.sha256(content.encode("utf-8")).hexdigest()
        )

    async def terminal_text(self):
        return None


class _EditOncePlanner:
    name = "edit-once"

    def async_begin(self, request, driver):  # pragma: no cover - not used
        pass

    async def begin(self, request, driver):
        return None

    def __init__(self) -> None:
        self.turns = 0

    async def next_turn(self):
        self.turns += 1
        if self.turns == 1:
            return PlannerTurn(
                say="Updating files",
                actions=[{"type": "type", "text": "update the project files"}],
            )
        return PlannerTurn(claim="Updated the files.")

    async def submit(self, feedback: StepFeedback):
        return None


def _run_workspace_task(data_dir, workspace, history):
    driver = _WorkspaceDriver(workspace)
    planner = _EditOncePlanner()
    orch = Orchestrator(
        Settings(
            companion_url=None,
            openai_api_key=None,
            data_dir=str(data_dir),
            workspace=str(workspace),
        ),
        planner_factory=lambda request, drv, settings: planner,
        desktop_factory=lambda request, settings: driver,
        history=history,
    )

    async def scenario():
        view = await orch.create_task(
            TaskRequest(
                goal="Edit the workspace files",
                planner="sim",
                desktop="sim",
                sim_plan=[{"say": "unused"}],
                success_criteria=[
                    {
                        "type": "file_contains",
                        "path": "existing.txt",
                        "text": "changed by task",
                    },
                    {"type": "file_exists", "path": "created.txt"},
                    {"type": "file_absent", "path": "obsolete.txt"},
                ],
            )
        )
        for _ in range(500):
            current = orch.try_get(view.id)
            if current is not None and current.status in (
                "completed",
                "failed",
                "cancelled",
                "unverified",
            ):
                break
            await asyncio.sleep(0.01)
        await orch.shutdown()
        return current

    return asyncio.run(scenario()), driver


def test_undo_after_restart_restores_real_files_from_history(tmp_path):
    data_dir = tmp_path / "data"
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "existing.txt").write_text("before", encoding="utf-8")
    (workspace / "obsolete.txt").write_text("keep me", encoding="utf-8")

    history = HistoryStore(data_dir / "zoro.db")
    final, driver = _run_workspace_task(data_dir, workspace, history)
    assert driver.executed == 1
    assert final.status == "completed", final
    assert final.undo_available is True
    assert final.backup_id
    # Files really changed during the task.
    assert (workspace / "existing.txt").read_text(encoding="utf-8") == "changed by task"
    assert (workspace / "created.txt").read_text(encoding="utf-8") == "brand new"
    assert not (workspace / "obsolete.txt").exists()
    history.close()

    # New process: no in-memory task record, only the durable history + backup on disk.
    fresh_history = HistoryStore(data_dir / "zoro.db")
    fresh = Orchestrator(
        Settings(
            companion_url=None,
            openai_api_key=None,
            data_dir=str(data_dir),
            workspace=str(workspace),
        ),
        history=fresh_history,
    )

    async def undo():
        response = await fresh.undo_task(final.id)
        await fresh.shutdown()
        return response

    response = asyncio.run(undo())
    assert response.ok is True
    assert response.task_id == final.id
    assert response.backup_id == final.backup_id
    assert response.removed_files == ["created.txt"]
    assert sorted(response.restored_files) == ["existing.txt", "obsolete.txt"]
    assert (workspace / "existing.txt").read_text(encoding="utf-8") == "before"
    assert (workspace / "obsolete.txt").read_text(encoding="utf-8") == "keep me"
    assert not (workspace / "created.txt").exists()
    assert response.task.undone_at and response.task.undo_available is False

    stored = fresh_history.get(final.id)
    assert stored is not None
    assert stored["undone_at"] == response.undone_at
    assert stored["undo_available"] is False
    assert stored["result_card"]["headline"].startswith("Undone. ")

    # Undoing again from history is refused.
    fresh2 = Orchestrator(
        Settings(companion_url=None, openai_api_key=None, data_dir=str(data_dir)),
        history=fresh_history,
    )

    async def undo_again():
        try:
            await fresh2.undo_task(final.id)
        finally:
            await fresh2.shutdown()

    with pytest.raises(Exception) as info:
        asyncio.run(undo_again())
    assert getattr(info.value, "error", None) == "undo_already_done"
    fresh_history.close()


def test_live_desktop_restore_workspace_roundtrip(tmp_path):
    from zoro_brain.desktop import LiveDesktop

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("one", encoding="utf-8")
    driver = LiveDesktop(workspace=ws)
    snap = driver.snapshot_workspace()
    (ws / "a.txt").write_text("two", encoding="utf-8")
    (ws / "b.txt").write_text("new", encoding="utf-8")
    (ws / "sub").mkdir()
    (ws / "sub" / "c.txt").write_text("new", encoding="utf-8")
    restored, removed = driver.restore_workspace(snap)
    assert restored == ["a.txt"]
    assert sorted(removed) == ["b.txt", "sub/c.txt"]
    assert (ws / "a.txt").read_text(encoding="utf-8") == "one"
    assert not (ws / "b.txt").exists()
    assert not (ws / "sub").exists()


# ---------------------------------------------------------------------------------------
# Result card
# ---------------------------------------------------------------------------------------


def test_result_card_for_completed_task_proves_it(make_client):
    client, _orch = make_client()
    body = sim_body(
        "Write note",
        [
            write_file_turn("Writing", "write note.txt hello"),
            done_turn("Wrote note.txt."),
        ],
        success_criteria=[
            {"type": "file_contains", "path": "note.txt", "text": "hello"}
        ],
    )
    created = create_task(client, body)
    task = wait_task(client, created["id"])
    assert task["status"] == "completed"
    card = task["result_card"]
    assert card["status"] == "completed"
    assert card["verified"] is True
    assert card["headline"] == "Wrote note.txt."
    assert card["goal"] == "Write note"
    assert card["claim"] == "Wrote note.txt."
    assert card["verification_summary"] == "All 1 criteria verified."
    assert card["proof"] == [
        {
            "description": "note.txt contains 'hello'",
            "passed": True,
            "detail": "contains 'hello'",
        }
    ]
    assert card["steps_executed"] == 1
    assert card["undo_available"] is True and card["backup_id"] == task["backup_id"]
    assert "Undo is available" in card["next_action"]
    assert card["finished_at"] == task["finished_at"]
    assert card["error"] is None


def test_result_card_for_unverified_claim_never_says_done(make_client):
    client, _orch = make_client()
    body = sim_body(
        "Write wrong content",
        [done_turn(f"Claim {i}: I definitely wrote the file.") for i in range(6)],
        success_criteria=[{"type": "file_exists", "path": "missing.txt"}],
        max_steps=10,
    )
    created = create_task(client, body)
    task = wait_task(client, created["id"])
    assert task["status"] == "unverified"
    card = task["result_card"]
    assert card["status"] == "unverified"
    assert card["verified"] is False
    assert "missing.txt" in card["headline"]
    assert card["proof"][0]["passed"] is False
    assert card["proof"][0]["description"] == "missing.txt exists"
    assert "criteria" in card["next_action"]
    assert card["undo_available"] is False


def test_result_card_present_in_history_snapshot(make_client, tmp_path):
    settings = Settings(
        companion_url=None, openai_api_key=None, data_dir=str(tmp_path / "d")
    )
    client, _orch = make_client(app_settings=settings)
    body = sim_body(
        "Write note",
        [write_file_turn("Writing", "write note.txt ok"), done_turn("Wrote it.")],
        success_criteria=[{"type": "file_exists", "path": "note.txt"}],
    )
    created = create_task(client, body)
    task = wait_task(client, created["id"])
    recorded = client.get(f"/v1/history/{task['id']}").json()
    assert recorded["result_card"] == task["result_card"]
    completed_events = [
        e for e in collect_stream(client, task["id"]) if e["type"] == "task.completed"
    ]
    assert completed_events
    assert completed_events[0]["data"]["task"]["result_card"]["verified"] is True


# ---------------------------------------------------------------------------------------
# Local journal UI
# ---------------------------------------------------------------------------------------


def test_journal_ui_served_in_dev_mode(make_client):
    client, _orch = make_client()
    for path in ("/ui", "/ui/journal"):
        response = client.get(path)
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("text/html")
        assert "Zoro Activity Journal" in response.text
        assert "/v1/history" in response.text and "/undo" in response.text
        assert "Content-Security-Policy" in response.headers
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["Referrer-Policy"] == "no-referrer"


def test_journal_ui_requires_token_query_when_auth_enabled(make_client):
    settings = Settings(
        auth_token="secret-token-value", companion_url=None, openai_api_key=None
    )
    client, _orch = make_client(app_settings=settings)

    assert client.get("/ui").status_code == 401
    assert client.get("/ui?token=wrong").status_code == 401
    ok = client.get("/ui?token=secret-token-value")
    assert ok.status_code == 200 and "Zoro Activity Journal" in ok.text
    assert client.get("/ui/journal?token=secret-token-value").status_code == 200
    assert client.head("/ui?token=secret-token-value").status_code == 200

    # The query-token exception applies only to the UI page, never to API routes.
    assert client.get("/v1/history?token=secret-token-value").status_code == 401
    assert client.post("/v1/tasks/x/undo?token=secret-token-value").status_code == 401
    authed = client.get(
        "/v1/policies", headers={"Authorization": "Bearer secret-token-value"}
    )
    assert authed.status_code == 200
