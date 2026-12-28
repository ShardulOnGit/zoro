"""Safety policies: blocklist, Do Not Disturb, Watch mode previews and takeover-on-input."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from conftest import RecordingPet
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
from zoro_brain.config import Settings
from zoro_brain.desktop import SimDesktop
from zoro_brain.models import TaskRequest
from zoro_brain.orchestrator import Orchestrator
from zoro_brain.planner import PlannerTurn, StepFeedback
from zoro_brain.policies import (
    DndPolicy,
    PoliciesView,
    PolicyError,
    PolicyStore,
    normalize_blocked_apps,
)
from zoro_brain.safety import blocked_actions_hits, blocked_app_hits

LOCAL = datetime.now().astimezone().tzinfo or timezone.utc


def _local(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=LOCAL)


# ---------------------------------------------------------------------------------------
# DND policy math
# ---------------------------------------------------------------------------------------


def test_dnd_disabled_is_never_active():
    assert DndPolicy().active(_local(2026, 3, 2, 23, 0)) is False


def test_dnd_overnight_window_and_weekday_start():
    dnd = DndPolicy(enabled=True, start="22:00", end="07:00")
    # 2026-03-02 is a Monday.
    assert dnd.active(_local(2026, 3, 2, 21, 59)) is False
    assert dnd.active(_local(2026, 3, 2, 22, 0)) is True
    assert dnd.active(_local(2026, 3, 2, 23, 30)) is True
    assert dnd.active(_local(2026, 3, 3, 6, 59)) is True  # Tuesday early morning
    assert dnd.active(_local(2026, 3, 3, 7, 0)) is False
    assert dnd.active(_local(2026, 3, 3, 12, 0)) is False

    # Only Monday starts: Monday night + Tuesday pre-dawn quiet, Sunday night not.
    monday_only = DndPolicy(enabled=True, start="22:00", end="07:00", days=[0])
    assert monday_only.active(_local(2026, 3, 2, 23, 0)) is True
    assert monday_only.active(_local(2026, 3, 3, 6, 0)) is True
    assert monday_only.active(_local(2026, 3, 1, 23, 0)) is False  # Sunday
    assert monday_only.active(_local(2026, 3, 4, 6, 0)) is False  # Wednesday early


def test_dnd_daytime_window_and_all_day():
    dnd = DndPolicy(enabled=True, start="09:00", end="17:00")
    assert dnd.active(_local(2026, 3, 2, 8, 59)) is False
    assert dnd.active(_local(2026, 3, 2, 9, 0)) is True
    assert dnd.active(_local(2026, 3, 2, 16, 59)) is True
    assert dnd.active(_local(2026, 3, 2, 17, 0)) is False
    # A daytime window does not leak into the previous night.
    assert dnd.active(_local(2026, 3, 2, 3, 0)) is False

    all_day = DndPolicy(enabled=True, start="00:00", end="00:00")
    assert all_day.active(_local(2026, 3, 2, 3, 0)) is True
    assert all_day.active(_local(2026, 3, 2, 15, 0)) is True


@pytest.mark.parametrize(
    "kwargs",
    [
        {"start": "24:00"},
        {"end": "7:00"},
        {"start": "noon"},
        {"days": []},
        {"days": [7]},
        {"days": [True]},
        {"start": "09:00", "end": "09:00", "days": [0]},
    ],
)
def test_dnd_validation(kwargs):
    with pytest.raises(Exception):
        DndPolicy(enabled=True, **kwargs)


def test_dnd_normalizes_times_and_dedupes_days():
    dnd = DndPolicy(enabled=True, start="09:05", end="17:30", days=[4, 1, 4])
    assert dnd.start == "09:05" and dnd.end == "17:30" and dnd.days == [1, 4]
    with pytest.raises(Exception):
        DndPolicy(enabled=True, bogus=1)


# ---------------------------------------------------------------------------------------
# Blocklist normalization + text matching
# ---------------------------------------------------------------------------------------


def test_normalize_blocked_apps():
    assert normalize_blocked_apps(["Notepad", " notepad.exe ", "Banking"]) == [
        "Notepad",
        "Banking",
    ]
    assert normalize_blocked_apps([]) == []
    for bad in (
        [""],
        ["   "],
        ["C:\\Windows\\notepad.exe"],
        ["a/b"],
        ["x" * 81],
        [123],
        ["a\nb"],
    ):
        with pytest.raises(Exception):
            normalize_blocked_apps(bad)
    with pytest.raises(Exception):
        normalize_blocked_apps([f"app{i}" for i in range(65)])


def test_blocked_app_hits_word_bounded_and_exe_optional():
    blocked = ["notepad", "Banking.exe", "cmd"]
    assert blocked_app_hits("start notepad", blocked) == ["notepad"]
    assert blocked_app_hits("NOTEPAD.EXE", blocked) == ["notepad"]
    assert blocked_app_hits("open online banking page", blocked) == ["Banking.exe"]
    assert blocked_app_hits("notepads are nice", blocked) == []
    assert blocked_app_hits("run cmd /c dir", blocked) == ["cmd"]
    assert blocked_app_hits("", blocked) == []
    assert blocked_app_hits("anything", []) == []


def test_blocked_actions_hits_combines_split_typing():
    blocked = ["notepad"]
    actions = [
        {"type": "type", "text": "star"},
        {"type": "type", "text": "t notepad"},
    ]
    assert blocked_actions_hits(actions, blocked) == ["notepad"]
    assert (
        blocked_actions_hits([{"type": "keypress", "keys": ["enter"]}], blocked) == []
    )
    assert blocked_actions_hits(actions, []) == []


# ---------------------------------------------------------------------------------------
# PolicyStore
# ---------------------------------------------------------------------------------------


def test_policy_store_defaults_update_and_persist(tmp_path):
    path = tmp_path / "data" / "policies.json"
    store = PolicyStore(path)
    initial = store.get()
    assert initial == PoliciesView()
    assert initial.blocked_apps == []
    assert initial.watch_mode is False
    assert initial.takeover_on_input is True
    assert initial.backups_enabled is True
    assert not path.exists()

    updated = store.update(
        {
            "blocked_apps": ["Banking", "banking.exe", "Notepad"],
            "watch_mode": True,
            "takeover_on_input": False,
            "backups_enabled": False,
            "dnd": {"enabled": True, "start": "22:00", "end": "07:00", "days": [0, 5]},
        }
    )
    assert updated.blocked_apps == ["Banking", "Notepad"]
    assert updated.watch_mode is True
    assert updated.takeover_on_input is False
    assert updated.backups_enabled is False
    assert updated.dnd.enabled is True and updated.dnd.days == [0, 5]
    assert path.exists()

    # A fresh store reads the same values back from disk.
    reloaded = PolicyStore(path).get()
    assert reloaded == updated

    # Partial updates leave other fields intact.
    partial = store.update({"watch_mode": False})
    assert partial.watch_mode is False
    assert partial.blocked_apps == ["Banking", "Notepad"]
    assert partial.dnd.enabled is True
    assert PolicyStore(path).get().watch_mode is False


def test_policy_store_memory_mode_and_invalid_updates():
    store = PolicyStore(None)
    assert store.get() == PoliciesView()
    store.update({"watch_mode": True})
    assert store.get().watch_mode is True
    with pytest.raises(PolicyError) as info:
        store.update({"blocked_apps": ["C:\\bad\\path"]})
    assert info.value.status == 400 and info.value.error == "invalid_policy"
    with pytest.raises(PolicyError) as info:
        store.update({"dnd": {"enabled": True, "start": "99:00"}})
    assert info.value.status == 400 and info.value.error == "invalid_policy"
    assert store.get().watch_mode is True  # failed update changed nothing


def test_policy_store_corrupt_file_fails_closed_and_is_not_overwritten(tmp_path):
    path = tmp_path / "policies.json"
    path.write_text("{not json", encoding="utf-8")
    store = PolicyStore(path)
    with pytest.raises(PolicyError) as info:
        store.get()
    assert info.value.status == 500 and info.value.error == "policies_corrupt"
    with pytest.raises(PolicyError) as info:
        store.update({"watch_mode": True})
    assert info.value.error == "policies_corrupt"
    assert path.read_text(encoding="utf-8") == "{not json"

    # Valid JSON with an unknown field is also treated as corrupt.
    path.write_text(json.dumps({"watch_mode": True, "bogus": 1}), encoding="utf-8")
    with pytest.raises(PolicyError):
        store.get()
    # An invalid blocked app entry on disk is corrupt too.
    path.write_text(
        json.dumps({"blocked_apps": ["C:\\Windows\\cmd.exe"]}), encoding="utf-8"
    )
    with pytest.raises(PolicyError):
        store.get()


# ---------------------------------------------------------------------------------------
# Policies HTTP API
# ---------------------------------------------------------------------------------------


def test_api_policies_get_patch_and_validation(make_client, tmp_path):
    policies = PolicyStore(tmp_path / "policies.json")
    client, _orch = make_client(
        app_settings=Settings(companion_url=None, openai_api_key=None),
        policies=policies,
    )

    r = client.get("/v1/policies")
    assert r.status_code == 200
    body = r.json()
    assert body["blocked_apps"] == []
    assert body["watch_mode"] is False
    assert body["takeover_on_input"] is True
    assert body["backups_enabled"] is True
    assert body["dnd"] == {
        "enabled": False,
        "start": "22:00",
        "end": "07:00",
        "days": None,
    }
    assert body["dnd_active"] is False
    assert "server_time" in body and 0 <= body["weekday"] <= 6

    r = client.patch("/v1/policies", json={"blocked_apps": ["Banking", "banking.exe"]})
    assert r.status_code == 200, r.text
    assert r.json()["blocked_apps"] == ["Banking"]

    r = client.patch(
        "/v1/policies",
        json={"watch_mode": True, "takeover_on_input": False, "backups_enabled": False},
    )
    assert r.status_code == 200
    assert r.json()["watch_mode"] is True
    assert r.json()["takeover_on_input"] is False
    assert r.json()["backups_enabled"] is False

    # An all-day DND policy shows dnd_active immediately.
    r = client.patch(
        "/v1/policies",
        json={"dnd": {"enabled": True, "start": "00:00", "end": "00:00"}},
    )
    assert r.status_code == 200
    assert r.json()["dnd_active"] is True
    assert r.json()["blocked_apps"] == ["Banking"]

    # Invalid payloads.
    assert client.patch("/v1/policies", json={}).status_code == 400
    r = client.patch("/v1/policies", json={"blocked_apps": ["C:\\Windows\\cmd.exe"]})
    assert r.status_code == 400 and r.json()["error"] == "invalid_policy"
    r = client.patch("/v1/policies", json={"dnd": None})
    assert r.status_code == 400 and r.json()["error"] == "invalid_policy"
    r = client.patch("/v1/policies", json={"watch_mode": None})
    assert r.status_code == 400 and r.json()["error"] == "invalid_policy"
    r = client.patch("/v1/policies", json={"watch_mode": "yes"})
    assert r.status_code == 400 and r.json()["error"] == "validation_failed"
    r = client.patch("/v1/policies", json={"bogus": True})
    assert r.status_code == 400 and r.json()["error"] == "validation_failed"
    r = client.patch("/v1/policies", json={"dnd": {"enabled": True, "start": "25:00"}})
    assert r.status_code == 400 and r.json()["error"] == "validation_failed"

    # The persisted file matches what the API reports.
    if policies.path is not None:
        assert (
            json.loads(policies.path.read_text(encoding="utf-8"))["watch_mode"] is True
        )


def test_api_policies_corrupt_file_returns_structured_error(make_client, tmp_path):
    path = tmp_path / "policies.json"
    path.write_text("{oops", encoding="utf-8")
    client, _orch = make_client(
        app_settings=Settings(companion_url=None, openai_api_key=None),
        policies=PolicyStore(path),
    )
    r = client.get("/v1/policies")
    assert r.status_code == 500
    assert r.json()["error"] == "policies_corrupt"
    r = client.patch("/v1/policies", json={"watch_mode": True})
    assert r.status_code == 500 and r.json()["error"] == "policies_corrupt"


# ---------------------------------------------------------------------------------------
# Watch mode (plain-English preview + approval every step)
# ---------------------------------------------------------------------------------------


def test_watch_mode_previews_and_requires_approval_for_safe_actions(
    make_client, tmp_path
):
    policies = PolicyStore(tmp_path / "policies.json")
    client, _orch = make_client(
        app_settings=Settings(companion_url=None, openai_api_key=None),
        policies=policies,
    )
    body = sim_body(
        "Write note",
        [write_file_turn("Writing", "write note.txt hi"), done_turn("Wrote it.")],
        success_criteria=[{"type": "file_exists", "path": "note.txt"}],
        watch=True,
    )
    created = create_task(client, body)
    waiting = wait_approval(client, created["id"])
    approval = waiting["pending_approval"]
    assert approval["source"] == "watch_mode"
    assert approval["summary"].startswith("Watch mode - Run 2 action(s):")
    assert any("Watch mode is on" in reason for reason in approval["reasons"])
    step = waiting["steps"][0]
    assert step["executed"] is False and step["blocked"] is False
    preview = step["preview"]
    assert [p["summary"] for p in preview] == [
        'type 17 chars: "write note.txt hi"',
        "press enter",
    ]
    assert all(p["requires_approval"] for p in preview)
    assert all(p["blocked"] is False for p in preview)
    assert all(p["risk_reasons"] == [] for p in preview)

    ok = approve(client, created["id"], approval["id"], "approve")
    assert ok.status_code == 200
    task = wait_task(client, created["id"])
    assert task["status"] == "completed"
    assert task["steps"][0]["approval"] == "approved"
    assert task["stats"]["approvals_requested"] == 1

    events = collect_stream(client, created["id"])
    types = [event["type"] for event in events]
    assert "actions.preview" in types
    preview_event = next(e for e in events if e["type"] == "actions.preview")
    assert preview_event["data"]["watch"] is True
    assert preview_event["data"]["preview"][0]["summary"].startswith("type ")


def test_watch_mode_from_policy_and_task_override(make_client, tmp_path):
    policies = PolicyStore(tmp_path / "policies.json")
    client, _orch = make_client(
        app_settings=Settings(companion_url=None, openai_api_key=None),
        policies=policies,
    )
    policies.update({"watch_mode": True})

    # No explicit `watch`: the policy default applies and pauses the task.
    body = sim_body(
        "Write note",
        [write_file_turn("Writing", "write note.txt yes"), done_turn("Done.")],
        success_criteria=[{"type": "file_exists", "path": "note.txt"}],
    )
    paused = create_task(client, body)
    waiting = wait_approval(client, paused["id"])
    assert waiting["pending_approval"]["source"] == "watch_mode"
    approve(client, paused["id"], waiting["pending_approval"]["id"], "approve")
    assert wait_task(client, paused["id"])["status"] == "completed"

    # Explicit `watch: false` overrides the policy and runs without pausing.
    body_fast = sim_body(
        "Write fast",
        [write_file_turn("Writing", "write fast.txt yes"), done_turn("Done.")],
        success_criteria=[{"type": "file_exists", "path": "fast.txt"}],
        watch=False,
    )
    fast = create_task(client, body_fast)
    final = wait_task(client, fast["id"])
    assert final["status"] == "completed"
    assert final["stats"]["approvals_requested"] == 0
    assert final["steps"][0]["approval"] == "none"
    assert any(p["requires_approval"] is False for p in final["steps"][0]["preview"])


def test_watch_mode_denied_step_does_not_run(make_client, tmp_path):
    policies = PolicyStore(tmp_path / "policies.json")
    client, _orch = make_client(
        app_settings=Settings(companion_url=None, openai_api_key=None),
        policies=policies,
    )
    body = sim_body(
        "Write note",
        [write_file_turn("Writing", "write note.txt no"), done_turn("Done.")],
        success_criteria=[{"type": "file_exists", "path": "note.txt"}],
        watch=True,
        max_steps=1,
    )
    created = create_task(client, body)
    waiting = wait_approval(client, created["id"])
    denied = approve(client, created["id"], waiting["pending_approval"]["id"], "deny")
    assert denied.status_code == 200
    task = wait_task(client, created["id"])
    assert task["steps"][0]["approval"] == "denied"
    assert task["steps"][0]["executed"] is False
    assert task["stats"]["actions_executed"] == 0
    assert task["status"] != "completed"


# ---------------------------------------------------------------------------------------
# App blocklist enforcement
# ---------------------------------------------------------------------------------------


def test_blocklist_blocks_typed_launch_without_approval(make_client, tmp_path):
    policies = PolicyStore(tmp_path / "policies.json")
    policies.update({"blocked_apps": ["notepad"]})
    client, _orch = make_client(
        app_settings=Settings(companion_url=None, openai_api_key=None),
        policies=policies,
    )
    body = sim_body(
        "Launch notepad",
        [
            {"say": "Opening Notepad", "actions": type_enter("start notepad")},
            done_turn("Opened."),
        ],
        success_criteria=[{"type": "file_exists", "path": "never.txt"}],
        max_steps=2,
    )
    created = create_task(client, body)
    task = wait_task(client, created["id"])
    assert task["status"] != "completed"
    assert task["stats"]["approvals_requested"] == 0
    assert task["stats"]["actions_blocked"] == 2
    assert task["stats"]["actions_executed"] == 0
    step = task["steps"][0]
    assert step["blocked"] is True
    assert step["executed"] is False
    assert all(p["blocked"] and not p["requires_approval"] for p in step["preview"])
    assert "notepad" in step["results"][0]["detail"]
    assert step["results"][0]["ok"] is False
    events = collect_stream(client, created["id"])
    blocked = [e for e in events if e["type"] == "actions.blocked"]
    assert blocked and blocked[0]["data"]["blocked_apps"] == ["notepad"]
    assert all(e["type"] != "safety.approval_required" for e in events)


def test_blocklist_blocks_when_foreground_app_is_blocked(make_client, tmp_path):
    policies = PolicyStore(tmp_path / "policies.json")
    policies.update({"blocked_apps": ["sim"]})  # SimDesktop's foreground app is "sim"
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
    task = wait_task(client, created["id"])
    assert task["status"] != "completed"
    assert task["steps"][0]["blocked"] is True
    assert task["stats"]["actions_executed"] == 0
    assert "sim" in task["steps"][0]["results"][0]["detail"]


def test_blocklist_other_apps_still_work(make_client, tmp_path):
    policies = PolicyStore(tmp_path / "policies.json")
    policies.update({"blocked_apps": ["banking", "notepad"]})
    client, _orch = make_client(
        app_settings=Settings(companion_url=None, openai_api_key=None),
        policies=policies,
    )
    body = sim_body(
        "Write note",
        [write_file_turn("Writing", "write note.txt ok"), done_turn("Done.")],
        success_criteria=[{"type": "file_exists", "path": "note.txt"}],
    )
    created = create_task(client, body)
    final = wait_task(client, created["id"])
    assert final["status"] == "completed"
    assert final["steps"][0]["blocked"] is False


def test_corrupt_policies_fail_closed(make_client, tmp_path):
    path = tmp_path / "policies.json"
    path.write_text("{broken", encoding="utf-8")
    client, _orch = make_client(
        app_settings=Settings(companion_url=None, openai_api_key=None),
        policies=PolicyStore(path),
    )
    body = sim_body(
        "Write note",
        [write_file_turn("Writing", "write note.txt hi"), done_turn("Done.")],
        success_criteria=[{"type": "file_exists", "path": "note.txt"}],
    )
    created = create_task(client, body)
    task = wait_task(client, created["id"])
    assert task["status"] == "failed"
    assert task["error"] == "policy_unavailable"
    assert task["stats"]["actions_executed"] == 0
    assert task["stats"]["actions_proposed"] == 0


# ---------------------------------------------------------------------------------------
# Do Not Disturb suppresses pet chatter (approvals still speak)
# ---------------------------------------------------------------------------------------


def test_dnd_suppresses_pet_speech_but_not_approval_prompts(make_client, tmp_path, pet):
    policies = PolicyStore(tmp_path / "policies.json")
    policies.update({"dnd": {"enabled": True, "start": "00:00", "end": "00:00"}})
    client, _orch = make_client(
        app_settings=Settings(companion_url=None, openai_api_key=None),
        policies=policies,
    )
    body = sim_body(
        "Write note",
        [write_file_turn("Writing", "write note.txt ok"), done_turn("Wrote it.")],
        success_criteria=[{"type": "file_exists", "path": "note.txt"}],
    )
    created = create_task(client, body)
    final = wait_task(client, created["id"])
    assert final["status"] == "completed"
    chatter = [call for call in pet.calls if call["animation"] != "waiting_approval"]
    assert chatter, "pet should still animate"
    assert all(call["speech"] is None for call in chatter), pet.calls
    assert all(call["duration_ms"] is not None for call in chatter)

    # A watched task still speaks its approval request while DND is on.
    pet.calls.clear()
    watched = sim_body(
        "Write note",
        [write_file_turn("Writing", "write note.txt ok"), done_turn("Wrote it.")],
        success_criteria=[{"type": "file_exists", "path": "note.txt"}],
        watch=True,
    )
    created = create_task(client, watched)
    waiting = wait_approval(client, created["id"])
    prompts = [call for call in pet.calls if call["animation"] == "waiting_approval"]
    assert prompts and isinstance(prompts[0]["speech"], str) and prompts[0]["speech"]
    approve(client, created["id"], waiting["pending_approval"]["id"], "approve")
    assert wait_task(client, created["id"])["status"] == "completed"
    chatter = [call for call in pet.calls if call["animation"] != "waiting_approval"]
    assert all(call["speech"] is None for call in chatter)


def test_no_dnd_keeps_pet_speech(make_client, pet):
    client, _orch = make_client()
    body = sim_body(
        "Write note",
        [write_file_turn("Writing", "write note.txt ok"), done_turn("Wrote it.")],
        success_criteria=[{"type": "file_exists", "path": "note.txt"}],
    )
    created = create_task(client, body)
    final = wait_task(client, created["id"])
    assert final["status"] == "completed"
    spoken = [call["speech"] for call in pet.calls if call["speech"]]
    assert any("Done!" in speech for speech in spoken)


# ---------------------------------------------------------------------------------------
# Takeover-on-input
# ---------------------------------------------------------------------------------------


class _TakeoverPlanner:
    """Turn 1 writes a file, turn 2 simulates human input before claiming done."""

    name = "takeover-test"

    def __init__(self, driver: SimDesktop) -> None:
        self.driver = driver
        self.turn = 0

    async def begin(self, request, driver):
        return None

    async def next_turn(self):
        self.turn += 1
        if self.turn == 1:
            return PlannerTurn(
                say="Writing",
                actions=[
                    {"type": "type", "text": "write note.txt hi"},
                    {"type": "keypress", "keys": ["enter"]},
                ],
            )
        if self.turn == 2:
            self.driver.simulate_user_input()
            return PlannerTurn(claim="Wrote it.")
        return PlannerTurn(claim="Wrote it.")

    async def submit(self, feedback: StepFeedback):
        return None


def _run_takeover(policies, driver):
    pet = RecordingPet()
    planner = _TakeoverPlanner(driver)
    orch = Orchestrator(
        Settings(companion_url=None, openai_api_key=None),
        pet=pet,
        planner_factory=lambda request, drv, settings: planner,
        desktop_factory=lambda request, settings: driver,
        policies=policies,
    )

    async def scenario():
        view = await orch.create_task(
            TaskRequest(
                goal="Write note",
                planner="openai",
                desktop="sim",
                success_criteria=[{"type": "file_exists", "path": "note.txt"}],
            )
        )
        for _ in range(400):
            current = orch.try_get(view.id)
            if current.status in ("completed", "failed", "cancelled", "unverified"):
                break
            await asyncio.sleep(0.01)
        await orch.shutdown()
        return current, pet

    return asyncio.run(scenario())


def test_takeover_on_input_cancels_task(tmp_path):
    policies = PolicyStore(tmp_path / "policies.json")
    driver = SimDesktop()
    final, pet = _run_takeover(policies, driver)
    assert final.status == "cancelled"
    assert final.error == "user_takeover"
    assert final.summary == "You took over, so I stopped."
    assert final.stats["takeovers"] == 1
    assert final.steps[0].executed is True  # turn 1 ran, then the human took over
    assert len(final.steps) == 1
    assert driver.files["note.txt"] == "hi"


def test_takeover_guard_can_be_disabled(tmp_path):
    policies = PolicyStore(tmp_path / "policies.json")
    policies.update({"takeover_on_input": False})
    driver = SimDesktop()
    final, _pet = _run_takeover(policies, driver)
    assert final.status == "completed"
    assert final.stats["takeovers"] == 0
