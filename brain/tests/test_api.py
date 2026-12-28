"""End-to-end API tests against the deterministic sim plane (no network, no OpenAI key)."""

from __future__ import annotations

import time

import pytest
from starlette.websockets import WebSocketDisconnect

from conftest import RecordingPet
from helpers import (
    TERMINAL,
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

RISKY_DELETE = type_enter("delete notes.txt")


# --------------------------------------------------------------------------------------
# health + basic routing
# --------------------------------------------------------------------------------------


def test_health_reports_capabilities(client):
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["name"] == "zoro-brain"
    assert body["version"] == "0.1.0"
    assert body["model"] == "gpt-6.1-terra"
    assert body["planner_available"] == {"sim": True, "openai": False}
    assert body["companion_url"] is None
    assert client.get("/v1/health").json() == body


def test_unknown_routes_and_tasks_return_structured_errors(client):
    response = client.get("/v1/tasks/task_missing")
    assert response.status_code == 404
    assert response.json()["ok"] is False
    assert response.json()["error"] == "task_not_found"

    response = client.post("/v1/tasks/task_missing/cancel")
    assert response.status_code == 404
    assert response.json()["error"] == "task_not_found"

    response = approve(client, "task_missing", "apr_x")
    assert response.status_code == 404
    assert response.json()["error"] == "task_not_found"

    response = client.get("/v1/nope")
    assert response.status_code == 404


def test_openapi_document_is_valid(client):
    schema = client.get("/openapi.json").json()
    assert schema["info"]["title"] == "Zoro Brain"
    for path in (
        "/v1/tasks",
        "/v1/tasks/{task_id}",
        "/v1/tasks/{task_id}/cancel",
        "/v1/sessions/{session_id}/approve",
    ):
        assert path in schema["paths"]


# --------------------------------------------------------------------------------------
# verification: the happy path and false "done" claims
# --------------------------------------------------------------------------------------


def test_sim_task_completes_only_after_independent_verification(client, pet):
    body = sim_body(
        "Append ' world' to notes.txt",
        [
            write_file_turn("Appending now.", "append notes.txt  world"),
            done_turn("Appended ' world' to notes.txt."),
        ],
        initial_files={"notes.txt": "hello"},
        success_criteria=[
            {"type": "file_contains", "path": "notes.txt", "text": "hello world"}
        ],
    )
    created = create_task(client, body)
    assert created["planner"] == "sim" and created["desktop"] == "sim"
    assert created["status"] in ("queued", "running", "completed")
    assert created["stats"]["approvals_requested"] == 0

    task = wait_task(client, created["id"])
    assert task["status"] == "completed"
    assert task["error"] is None
    assert task["summary"] == "Appended ' world' to notes.txt."
    assert task["claim"] == "Appended ' world' to notes.txt."
    assert task["verification"]["status"] == "verified"
    assert task["verification"]["checks"][0]["passed"] is True
    assert task["steps_used"] == 2
    assert task["finished_at"] is not None

    assert task["stats"]["planner_turns"] == 2
    assert task["stats"]["actions_executed"] == 2
    assert task["stats"]["verifications"] == 1
    assert task["stats"]["verify_rejections"] == 0
    assert task["steps"][0]["executed"] is True
    assert task["steps"][0]["approval"] == "none"
    assert task["steps"][0]["results"][0]["ok"] is True
    assert task["steps"][1]["claim"] == "Appended ' world' to notes.txt."

    # The pet narrated: start -> work -> checking -> celebrate.
    assert pet.animations[0] == "think"
    assert "work" in pet.animations
    assert pet.animations[-1] == "celebrate"
    assert pet.calls[-1]["speech"] == "Done! Appended ' world' to notes.txt."
    assert pet.calls[-1]["duration_ms"] == 6000


def test_every_criterion_type_against_the_sim_plane(client):
    plan = [
        write_file_turn("Writing", "write report.txt alpha beta"),
        {"say": "Appending", "actions": [{"type": "keypress", "keys": ["ENTER"]}]},
        done_turn("Wrote report.txt"),
    ]
    body = sim_body(
        "Write report.txt",
        plan,
        initial_files={"old.txt": "stale"},
        success_criteria=[
            {"type": "file_exists", "path": "report.txt"},
            {"type": "file_absent", "path": "missing.txt"},
            {"type": "file_contains", "path": "report.txt", "text": "alpha beta"},
            {"type": "file_not_contains", "path": "report.txt", "text": "gamma"},
            {"type": "file_equals", "path": "report.txt", "text": "alpha beta"},
            {"type": "terminal_output_contains", "text": "wrote report.txt"},
        ],
    )
    # The second turn's stray Enter is harmless: an empty Enter executes nothing.
    task = wait_task(client, create_task(client, body)["id"])
    assert task["status"] == "completed", task
    assert len(task["verification"]["checks"]) == 6
    assert all(check["passed"] for check in task["verification"]["checks"])


def test_false_done_claims_never_become_completed(client, pet):
    body = sim_body(
        "Write report.txt",
        [
            done_turn("Wrote report.txt."),
            done_turn("Wrote report.txt."),
            done_turn("Wrote report.txt."),
        ],
        success_criteria=[{"type": "file_exists", "path": "report.txt"}],
    )
    task = wait_task(client, create_task(client, body)["id"])
    assert task["status"] == "unverified"
    assert task["status"] != "completed"
    assert task["error"] == "verification_failed"
    assert "3 times" in task["error_message"]
    assert task["claim"] == "Wrote report.txt."
    assert task["verification"]["status"] == "failed"
    assert task["verification"]["checks"][0]["detail"] == "file not found"
    assert task["stats"]["verify_rejections"] == 3
    assert task["stats"]["verifications"] == 3
    assert task["steps_used"] == 3
    assert all(step["claim"] == "Wrote report.txt." for step in task["steps"])
    assert "celebrate" not in pet.animations
    assert pet.animations[-1] == "oops"
    assert "Not actually done" in pet.calls[-1]["speech"]


def test_rejected_claim_can_be_fixed_and_then_verified(client, pet):
    body = sim_body(
        "Write notes.txt",
        [
            done_turn("Wrote notes.txt."),
            write_file_turn("Writing it for real now.", "write notes.txt finally"),
            done_turn("Wrote notes.txt for real."),
        ],
        success_criteria=[
            {"type": "file_contains", "path": "notes.txt", "text": "finally"}
        ],
    )
    task = wait_task(client, create_task(client, body)["id"])
    assert task["status"] == "completed"
    assert task["claim"] == "Wrote notes.txt for real."
    assert task["stats"]["verify_rejections"] == 1
    assert task["stats"]["verifications"] == 2
    assert task["stats"]["actions_executed"] == 2
    assert task["steps"][0]["claim"] == "Wrote notes.txt."
    assert pet.animations.count("oops") >= 1
    assert pet.animations[-1] == "celebrate"


def test_claim_without_criteria_is_unverifiable_never_completed(client, pet):
    body = sim_body("Do something", [done_turn("All done!")])
    task = wait_task(client, create_task(client, body)["id"])
    assert task["status"] == "unverified"
    assert task["error"] == "no_criteria"
    assert task["verification"]["status"] == "unverifiable"
    assert task["verification"]["checks"] == []
    assert task["stats"]["verify_rejections"] == 0
    assert "celebrate" not in pet.animations
    assert pet.animations[-1] == "oops"


def test_max_verify_retries_is_configurable(make_client, pet):
    settings = Settings(companion_url=None, openai_api_key=None, max_verify_retries=0)
    client, _ = make_client(app_settings=settings, pet_override=pet)
    body = sim_body(
        "Write x.txt",
        [done_turn("Wrote x.txt."), done_turn("Wrote x.txt.")],
        success_criteria=[{"type": "file_exists", "path": "x.txt"}],
    )
    task = wait_task(client, create_task(client, body)["id"])
    assert task["status"] == "unverified"
    assert task["steps_used"] == 1
    assert task["stats"]["verify_rejections"] == 1


# --------------------------------------------------------------------------------------
# safety gate + approvals
# --------------------------------------------------------------------------------------


def test_risky_action_waits_for_approval_and_executes_when_approved(client, pet):
    body = sim_body(
        "Delete notes.txt",
        [
            {"say": "Deleting notes.txt.", "actions": RISKY_DELETE},
            done_turn("Deleted notes.txt."),
        ],
        initial_files={"notes.txt": "bye"},
        success_criteria=[{"type": "file_absent", "path": "notes.txt"}],
    )
    created = create_task(client, body)
    task_id = created["id"]

    waiting = wait_approval(client, task_id)
    approval = waiting["pending_approval"]
    assert waiting["status"] == "awaiting_approval"
    assert approval["source"] == "policy"
    assert approval["checks"] == []
    assert any("delete command" in reason for reason in approval["reasons"])
    assert len(approval["actions"]) == 2
    assert approval["actions"][0] == {"type": "type", "text": "delete notes.txt"}
    assert waiting["stats"]["approvals_requested"] == 1
    assert waiting["stats"]["actions_executed"] == 0
    # Nothing has run yet: the pet is visibly waiting for a human.
    assert pet.animations[-1] == "waiting_approval"
    assert pet.calls[-1]["priority"] == 3
    assert "Okay to proceed?" in pet.calls[-1]["speech"]

    # Wrong approval id is rejected and leaves the request pending.
    bad = approve(client, task_id, "apr_wrong", "approve")
    assert bad.status_code == 409 and bad.json()["error"] == "approval_mismatch"

    ok = approve(client, task_id, approval["id"], "approve", note="go ahead")
    assert ok.status_code == 200
    task = wait_task(client, task_id)
    assert task["status"] == "completed", task
    assert task["pending_approval"] is None
    assert task["steps"][0]["approval"] == "approved"
    assert task["steps"][0]["executed"] is True
    assert task["verification"]["status"] == "verified"
    assert task["stats"]["approvals_requested"] == 1
    assert task["stats"]["approvals_granted"] == 1
    assert task["stats"]["actions_denied"] == 0
    assert task["stats"]["actions_executed"] == 2
    assert pet.animations[-1] == "celebrate"
    # The priority-3 waiting layer is cleared with a bare "idle" reset once a decision
    # arrives, so lower-priority reactions (work, celebrate) are not rejected.
    wait_at = pet.animations.index("waiting_approval")
    assert "idle" in pet.animations[wait_at + 1 :]
    reset_call = next(
        call for call in pet.calls[wait_at + 1 :] if call["animation"] == "idle"
    )
    assert reset_call["speech"] is None and reset_call["duration_ms"] is None


def test_denied_actions_are_skipped_and_never_executed(client, pet):
    body = sim_body(
        "Delete notes.txt",
        [
            {"say": "Deleting notes.txt.", "actions": RISKY_DELETE},
            done_turn("Deletion was denied; notes.txt is unchanged."),
        ],
        initial_files={"notes.txt": "keep me"},
        success_criteria=[{"type": "file_exists", "path": "notes.txt"}],
    )
    task_id = create_task(client, body)["id"]
    waiting = wait_approval(client, task_id)
    response = approve(
        client, task_id, waiting["pending_approval"]["id"], "deny", note="not today"
    )
    assert response.status_code == 200
    task = wait_task(client, task_id)
    assert task["status"] == "completed", task
    assert task["steps"][0]["approval"] == "denied"
    assert task["steps"][0]["executed"] is False
    assert task["steps"][0]["results"] == []
    assert task["verification"]["status"] == "verified"  # notes.txt still exists
    assert task["stats"]["approvals_requested"] == 1
    assert task["stats"]["approvals_granted"] == 0
    assert task["stats"]["actions_denied"] == 2
    assert task["stats"]["actions_executed"] == 0
    assert "waiting_approval" in pet.animations


def test_approval_timeout_skips_actions(make_client, pet):
    settings = Settings(companion_url=None, openai_api_key=None)
    client, _ = make_client(app_settings=settings, pet_override=pet)
    body = sim_body(
        "Delete notes.txt",
        [{"actions": RISKY_DELETE}, done_turn("notes.txt still exists.")],
        initial_files={"notes.txt": "still here"},
        success_criteria=[{"type": "file_exists", "path": "notes.txt"}],
        approval_timeout_seconds=0.2,
    )
    started = time.time()
    task = wait_task(client, create_task(client, body)["id"])
    assert task["status"] == "completed", task
    assert time.time() - started >= 0.15
    assert task["steps"][0]["approval"] == "timed_out"
    assert task["steps"][0]["executed"] is False
    assert task["stats"]["approvals_requested"] == 1
    assert task["stats"]["approvals_granted"] == 0
    assert task["stats"]["actions_denied"] == 2
    assert any(
        call["animation"] == "oops" and "No answer in time" in call["speech"]
        for call in pet.calls
    )


def test_model_pending_safety_check_uses_the_same_approval_flow(client, pet):
    body = sim_body(
        "Write flag.txt",
        [
            {
                "say": "Writing the flag.",
                "actions": type_enter("write flag.txt ok"),
                "pending_safety_checks": [
                    {
                        "id": "sc_1",
                        "code": "malicious_instructions",
                        "message": "Model flagged this step",
                    }
                ],
            },
            done_turn("Wrote flag.txt."),
        ],
        success_criteria=[{"type": "file_contains", "path": "flag.txt", "text": "ok"}],
    )
    task_id = create_task(client, body)["id"]
    waiting = wait_approval(client, task_id)
    approval = waiting["pending_approval"]
    assert approval["source"] == "openai_safety_check"
    assert approval["checks"] == [
        {
            "id": "sc_1",
            "code": "malicious_instructions",
            "message": "Model flagged this step",
        }
    ]
    assert any("safety check" in reason for reason in approval["reasons"])
    assert approve(client, task_id, approval["id"], "approve").status_code == 200
    task = wait_task(client, task_id)
    assert task["status"] == "completed", task
    assert task["steps"][0]["approval"] == "approved"
    assert task["stats"]["approvals_granted"] == 1


def test_split_typed_command_still_triggers_the_gate(client):
    body = sim_body(
        "Type a dangerous command",
        [
            {
                "actions": [
                    {"type": "type", "text": "r"},
                    {"type": "type", "text": "m -rf /tmp/zoro-test"},
                    {"type": "type", "text": " never"},
                ]
            },
            done_turn("Done"),
            done_turn("Done"),
            done_turn("Done"),
        ],
        success_criteria=[{"type": "file_exists", "path": "never.txt"}],
    )
    task_id = create_task(client, body)["id"]
    waiting = wait_approval(client, task_id)
    assert any(
        "delete command" in reason for reason in waiting["pending_approval"]["reasons"]
    )
    assert (
        approve(client, task_id, waiting["pending_approval"]["id"], "deny").status_code
        == 200
    )
    finish = wait_task(client, task_id)
    assert finish["status"] == "unverified"
    assert finish["steps"][0]["approval"] == "denied"


def test_dangerous_key_chord_requires_approval(client):
    body = sim_body(
        "Open Run dialog",
        [
            {"actions": [{"type": "keypress", "keys": ["WIN", "r"]}]},
            done_turn("Opened it"),
        ],
        success_criteria=[{"type": "file_exists", "path": "nothing.txt"}],
    )
    task_id = create_task(client, body)["id"]
    waiting = wait_approval(client, task_id)
    assert waiting["pending_approval"]["source"] == "policy"
    assert any(
        "Run dialog" in reason for reason in waiting["pending_approval"]["reasons"]
    )
    approve(client, task_id, waiting["pending_approval"]["id"], "deny")
    wait_task(client, task_id)


def test_safe_actions_never_ask_for_approval(client, pet):
    body = sim_body(
        "Type a greeting",
        [
            {"actions": type_enter("write hello.txt hi there")},
            done_turn("Wrote hello.txt."),
        ],
        success_criteria=[
            {"type": "file_contains", "path": "hello.txt", "text": "hi there"}
        ],
    )
    task = wait_task(client, create_task(client, body)["id"])
    assert task["status"] == "completed"
    assert task["stats"]["approvals_requested"] == 0
    assert "waiting_approval" not in pet.animations


def test_approve_errors_when_nothing_is_pending(make_client, pet):
    client, _ = make_client()
    body = sim_body(
        "Quick",
        [done_turn("Done")],
        success_criteria=[{"type": "file_exists", "path": "x"}],
    )
    task = wait_task(client, create_task(client, body)["id"])
    response = approve(client, task["id"], "apr_whatever")
    assert response.status_code == 409
    assert response.json()["error"] == "no_pending_approval"


# --------------------------------------------------------------------------------------
# cancellation
# --------------------------------------------------------------------------------------


def test_cancel_while_awaiting_approval(client, pet):
    body = sim_body(
        "Delete notes.txt",
        [{"actions": RISKY_DELETE}, done_turn("Deleted")],
        initial_files={"notes.txt": "x"},
        success_criteria=[{"type": "file_absent", "path": "notes.txt"}],
    )
    task_id = create_task(client, body)["id"]
    waiting = wait_approval(client, task_id)
    approval_id = waiting["pending_approval"]["id"]

    response = client.post(f"/v1/tasks/{task_id}/cancel")
    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"

    task = client.get(f"/v1/tasks/{task_id}").json()
    assert task["status"] == "cancelled"
    assert task["summary"] == "Task cancelled."
    assert task["pending_approval"] is None
    assert task["error"] is None
    assert task["stats"]["actions_executed"] == 0
    assert pet.animations[-1] == "idle"
    assert pet.calls[-1]["speech"] == "Stopped."

    late = approve(client, task_id, approval_id, "approve")
    assert late.status_code == 409
    assert late.json()["error"] == "no_pending_approval"

    again = client.post(f"/v1/tasks/{task_id}/cancel")
    assert again.status_code == 409
    assert again.json()["error"] == "task_not_running"

    types = [message["type"] for message in collect_stream(client, task_id)]
    assert "task.cancelled" in types
    assert types[-2:] == ["task.cancelled", "stream.end"]


def test_cancel_after_completion_is_rejected(client):
    body = sim_body(
        "Quick",
        [done_turn("Done")],
        success_criteria=[{"type": "file_exists", "path": "x"}],
    )
    task = wait_task(client, create_task(client, body)["id"])
    response = client.post(f"/v1/tasks/{task['id']}/cancel")
    assert response.status_code == 409
    assert response.json()["error"] == "task_not_running"


# --------------------------------------------------------------------------------------
# failures + limits + resilience
# --------------------------------------------------------------------------------------


def test_planner_error_fails_task(client, pet):
    body = sim_body("Do it", [{"fail": "simulated model outage"}], success_criteria=[])
    task = wait_task(client, create_task(client, body)["id"])
    assert task["status"] == "failed"
    assert task["error"] == "planner_error"
    assert "simulated model outage" in task["error_message"]
    assert task["verification"] is None
    assert pet.animations[-1] == "oops"


def test_planner_exhausted_fails_task(client):
    body = sim_body(
        "Do it",
        [{"say": "Looking around", "actions": [{"type": "screenshot"}]}],
        success_criteria=[{"type": "file_exists", "path": "x"}],
    )
    task = wait_task(client, create_task(client, body)["id"])
    assert task["status"] == "failed"
    assert task["error"] == "planner_exhausted"
    assert task["steps_used"] == 1


def test_max_steps_is_enforced(client):
    body = sim_body(
        "Loop",
        [{"actions": [{"type": "wait"}]}, {"actions": [{"type": "wait"}]}],
        max_steps=1,
        success_criteria=[{"type": "file_exists", "path": "x"}],
    )
    task = wait_task(client, create_task(client, body)["id"])
    assert task["status"] == "failed"
    assert task["error"] == "max_steps_exceeded"
    assert task["steps_used"] == 1


def test_task_timeout_fails_hanging_planner(make_client, pet):
    import asyncio

    class HangingPlanner:
        name = "hang"

        async def begin(self, request, driver):
            return None

        async def next_turn(self):
            await asyncio.sleep(30)

        async def submit(self, feedback):
            return None

    client, _ = make_client(
        pet_override=pet,
        planner_factory=lambda request, driver, settings: HangingPlanner(),
    )
    body = {
        "goal": "Hang",
        "planner": "openai",
        "desktop": "sim",
        "max_seconds": 0.2,
        "success_criteria": [],
    }
    started = time.time()
    task = wait_task(client, create_task(client, body)["id"], timeout=5)
    assert task["status"] == "failed"
    assert task["error"] == "timeout"
    assert time.time() - started < 3
    assert pet.animations[-1] == "oops"


def test_cancel_hanging_planner_marks_task_cancelled():
    import asyncio

    from zoro_brain.config import Settings
    from zoro_brain.desktop import SimDesktop
    from zoro_brain.models import TaskRequest
    from zoro_brain.orchestrator import Orchestrator

    class HangingPlanner:
        name = "hang"

        async def begin(self, request, driver):
            return None

        async def next_turn(self):
            await asyncio.sleep(30)

        async def submit(self, feedback):
            return None

    async def scenario():
        pet = RecordingPet()
        orch = Orchestrator(
            Settings(companion_url=None),
            pet=pet,
            planner_factory=lambda request, driver, settings: HangingPlanner(),
            desktop_factory=lambda request, settings: SimDesktop(request.initial_files),
        )
        view = await orch.create_task(
            TaskRequest(goal="Hang", planner="openai", desktop="sim")
        )
        for _ in range(100):
            current = orch.try_get(view.id)
            if current.status == "running":
                break
            await asyncio.sleep(0.01)
        assert current.status == "running"
        cancelled = await orch.cancel(view.id)
        assert cancelled.status == "cancelled"
        types = [event.type for event in orch.bus.history(view.id)]
        assert "task.cancelled" in types
        assert types.count("task.cancelled") == 1
        assert pet.animations[-1] == "idle"
        await orch.shutdown()

    asyncio.run(scenario())


def test_invalid_actions_are_reported_but_do_not_crash_the_run(client):
    body = sim_body(
        "Mixed actions",
        [
            {
                "actions": [
                    {"type": "teleport", "x": 1},
                    {"type": "click", "x": "not-a-number", "y": 4},
                    {"type": "drag", "path": [{"x": 1, "y": 1}]},
                    {"type": "wait"},
                ]
            },
            done_turn("Did what I could."),
        ],
        success_criteria=[],
    )
    task = wait_task(client, create_task(client, body)["id"])
    assert (
        task["status"] == "unverified"
    )  # claimed done, but no criteria -> never completed
    step = task["steps"][0]
    assert step["executed"] is True
    details = [result["detail"] for result in step["results"]]
    assert any("unsupported action type" in d for d in details)
    assert any("`x` must be an integer" in d for d in details)
    assert any("2..64 points" in d for d in details)
    assert details.count("waited") == 1
    assert task["stats"]["actions_proposed"] == 1
    assert task["stats"]["actions_executed"] == 1
    assert task["stats"]["actions_failed"] == 3


def test_unresponsive_pet_client_does_not_block_completion(make_client):
    class BrokenPet:
        def __init__(self):
            self.calls = 0
            self.closed = False

        async def react(
            self, animation, speech=None, *, duration_ms=None, priority=None
        ):
            self.calls += 1
            raise RuntimeError("companion exploded")

        async def aclose(self):
            self.closed = True

    broken = BrokenPet()
    client, _ = make_client(pet_override=broken)
    body = sim_body(
        "Write a.txt",
        [write_file_turn("Writing", "write a.txt ok"), done_turn("Wrote a.txt.")],
        success_criteria=[{"type": "file_exists", "path": "a.txt"}],
    )
    task = wait_task(client, create_task(client, body)["id"])
    assert task["status"] == "completed"
    assert broken.calls > 0
    reactions = [
        m for m in collect_stream(client, task["id"]) if m["type"] == "pet.reaction"
    ]
    assert reactions and all(r["data"]["applied"] is False for r in reactions)


# --------------------------------------------------------------------------------------
# request validation
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "expected_status", "expected_error"),
    [
        ({}, 400, "validation_failed"),
        ({"goal": ""}, 400, "validation_failed"),
        (
            {"goal": "x", "planner": "sim"},
            400,
            "validation_failed",
        ),  # sim needs sim_plan
        (
            {"goal": "x", "planner": "openai", "sim_plan": [{"done": "x"}]},
            400,
            "validation_failed",
        ),
        (
            {"goal": "x", "sim_plan": [{"done": "x"}], "desktop": "live"},
            400,
            "invalid_combination",
        ),
        (
            {"goal": "x", "sim_plan": [{"done": "x"}], "bogus": True},
            400,
            "validation_failed",
        ),
        ({"goal": "x", "sim_plan": [{"surprise": 1}]}, 400, "validation_failed"),
        (
            {"goal": "x", "max_steps": 0, "sim_plan": [{"done": "x"}]},
            400,
            "validation_failed",
        ),
        (
            {"goal": "x", "max_steps": 101, "sim_plan": [{"done": "x"}]},
            400,
            "validation_failed",
        ),
        (
            {"goal": "x", "max_seconds": 0, "sim_plan": [{"done": "x"}]},
            400,
            "validation_failed",
        ),
        (
            {
                "goal": "x",
                "sim_plan": [{"done": "x"}],
                "success_criteria": [{"type": "file_contains", "path": "a.txt"}],
            },
            400,
            "validation_failed",
        ),
        (
            {
                "goal": "x",
                "sim_plan": [{"done": "x"}],
                "success_criteria": [{"type": "file_exists"}],
            },
            400,
            "validation_failed",
        ),
        (
            {
                "goal": "x",
                "sim_plan": [{"done": "x"}],
                "success_criteria": [{"type": "teleport", "path": "a"}],
            },
            400,
            "validation_failed",
        ),
        (
            {
                "goal": "x",
                "sim_plan": [{"done": "x"}],
                "success_criteria": [{"type": "terminal_output_contains"}],
            },
            400,
            "validation_failed",
        ),
        (
            {
                "goal": "x",
                "sim_plan": [{"done": "x"}],
                "success_criteria": [{"type": "file_exists", "path": "a", "extra": 1}],
            },
            400,
            "validation_failed",
        ),
        (
            {
                "goal": "x",
                "sim_plan": [{"done": "x"}],
                "initial_files": {"../evil": "x"},
            },
            400,
            "validation_failed",
        ),
        (
            {
                "goal": "x",
                "sim_plan": [{"done": "x"}],
                "initial_files": {"a.txt": "x" * 4001},
            },
            400,
            "validation_failed",
        ),
        ({"goal": "x" * 4001, "sim_plan": [{"done": "x"}]}, 400, "validation_failed"),
        ({"goal": "x", "sim_plan": [{"done": "x" * 2001}]}, 400, "validation_failed"),
    ],
)
def test_invalid_task_requests_are_rejected(
    client, body, expected_status, expected_error
):
    response = client.post("/v1/tasks", json=body)
    assert response.status_code == expected_status, response.text
    payload = response.json()
    assert payload["ok"] is False
    assert payload["error"] == expected_error
    assert payload["message"]
    assert client.get("/v1/tasks").json()["tasks"] == []


def test_planner_unavailable_without_key_or_plan(client):
    response = client.post("/v1/tasks", json={"goal": "Open Notepad"})
    assert response.status_code == 503
    assert response.json()["error"] == "planner_unavailable"

    response = client.post(
        "/v1/tasks",
        json={"goal": "Open Notepad", "planner": "openai", "desktop": "sim"},
    )
    assert response.status_code == 503
    assert response.json()["error"] == "planner_unavailable"


def test_default_planner_setting_sim_requires_a_sim_plan(make_client, pet):
    settings = Settings(companion_url=None, openai_api_key=None, default_planner="sim")
    client, _ = make_client(app_settings=settings, pet_override=pet)
    response = client.post("/v1/tasks", json={"goal": "Do something"})
    assert response.status_code == 400
    assert response.json()["error"] == "missing_sim_plan"

    body = sim_body(
        "Write a.txt",
        [write_file_turn("Writing", "write a.txt ok"), done_turn("Wrote a.txt.")],
        success_criteria=[{"type": "file_exists", "path": "a.txt"}],
    )
    created = create_task(client, body)
    assert created["planner"] == "sim" and created["desktop"] == "sim"
    task = wait_task(client, created["id"])
    assert task["status"] == "completed"


def test_default_planner_setting_openai_without_key_is_reported_unavailable(
    make_client, pet
):
    settings = Settings(
        companion_url=None, openai_api_key=None, default_planner="openai"
    )
    client, _ = make_client(app_settings=settings, pet_override=pet)
    response = client.post("/v1/tasks", json={"goal": "Open Notepad"})
    assert response.status_code == 503
    assert response.json()["error"] == "planner_unavailable"
    assert "OpenAI planner is not configured" in response.json()["message"]


def test_approve_request_body_is_validated(client):
    body = sim_body(
        "Delete",
        [{"actions": RISKY_DELETE}],
        initial_files={"notes.txt": "x"},
        success_criteria=[{"type": "file_exists", "path": "notes.txt"}],
    )
    task_id = create_task(client, body)["id"]
    wait_approval(client, task_id)
    bad = client.post(
        f"/v1/sessions/{task_id}/approve",
        json={"approval_id": "x", "decision": "maybe"},
    )
    assert bad.status_code == 400
    assert bad.json()["error"] == "validation_failed"
    bad = client.post(f"/v1/sessions/{task_id}/approve", json={"decision": "approve"})
    assert bad.status_code == 400
    # still pending, so a valid denial resolves it and lets the test finish cleanly
    current = wait_approval(client, task_id)
    assert (
        approve(client, task_id, current["pending_approval"]["id"], "deny").status_code
        == 200
    )
    wait_task(client, task_id)


# --------------------------------------------------------------------------------------
# WebSocket streaming
# --------------------------------------------------------------------------------------


def test_stream_replays_history_then_ends_for_finished_task(client):
    body = sim_body(
        "Write WS test",
        [write_file_turn("Writing", "write ws.txt ok"), done_turn("Wrote ws.txt.")],
        success_criteria=[{"type": "file_contains", "path": "ws.txt", "text": "ok"}],
    )
    task = wait_task(client, create_task(client, body)["id"])
    messages = collect_stream(client, task["id"])
    types = [message["type"] for message in messages]
    assert types[0] == "task.created"
    assert types[-3:] == ["task.completed", "pet.reaction", "stream.end"] or types[
        -2:
    ] == ["task.completed", "stream.end"]
    assert "task.completed" in types and "stream.end" in types
    assert types.count("stream.end") == 1
    seqs = [message["seq"] for message in messages if message["type"] != "stream.end"]
    assert seqs == sorted(seqs) and len(seqs) == len(set(seqs))
    assert all(
        {"session_id", "seq", "ts", "type", "data"} <= set(message)
        for message in messages
    )
    for expected in (
        "task.status",
        "step.started",
        "planner.say",
        "pet.reaction",
        "action.result",
        "verification.started",
        "verification.result",
        "task.completed",
    ):
        assert expected in types, expected
    completed = next(
        message for message in messages if message["type"] == "task.completed"
    )
    assert completed["data"]["task"]["status"] == "completed"
    assert messages[-1]["data"]["reason"] == "task.completed"
    assert messages[-1]["seq"] == completed["seq"]


def test_stream_after_parameter_skips_earlier_events(client):
    body = sim_body(
        "Quick",
        [done_turn("Done"), done_turn("Done"), done_turn("Done")],
        success_criteria=[{"type": "file_exists", "path": "x"}],
    )
    task = wait_task(client, create_task(client, body)["id"])
    assert task["status"] == "unverified", task
    full = collect_stream(client, task["id"])
    terminal = next(message for message in full if message["type"] == "task.unverified")
    tail = collect_stream(client, task["id"], after=terminal["seq"])
    assert [message["type"] for message in tail] == ["stream.end"]
    assert tail[0]["seq"] == terminal["seq"]
    partial = collect_stream(client, task["id"], after=terminal["seq"] - 1)
    assert [message["type"] for message in partial] == ["task.unverified", "stream.end"]


def test_stream_unknown_session_sends_error_and_closes_4404(client):
    with client.websocket_connect("/v1/sessions/session_missing") as ws:
        message = ws.receive_json()
        assert message["type"] == "error"
        assert message["data"]["error"] == "session_not_found"
        with pytest.raises(WebSocketDisconnect) as excinfo:
            ws.receive_json()
        assert excinfo.value.code == 4404


def test_stream_live_events_ping_pong_and_approval_roundtrip(client, pet):
    body = sim_body(
        "Delete notes.txt",
        [
            {"say": "Deleting.", "actions": RISKY_DELETE},
            done_turn("Deleted notes.txt."),
        ],
        initial_files={"notes.txt": "x"},
        success_criteria=[{"type": "file_absent", "path": "notes.txt"}],
    )
    task_id = create_task(client, body)["id"]
    wait_approval(client, task_id)

    with client.websocket_connect(f"/v1/sessions/{task_id}") as ws:
        # Replay what already happened; the last message should be the approval request.
        replayed = []
        while True:
            message = ws.receive_json()
            replayed.append(message)
            if (
                message["type"] == "pet.reaction"
                and message["data"]["animation"] == "waiting_approval"
            ):
                break
        replayed_types = [message["type"] for message in replayed]
        assert replayed_types[0] == "task.created"
        assert "safety.approval_required" in replayed_types
        assert "stream.end" not in replayed_types

        # Ping/pong works on the live connection.
        ws.send_json({"type": "ping"})
        pong = ws.receive_json()
        assert pong["type"] == "pong"
        assert pong["session_id"] == task_id

        # Approve from a second connection; the stream keeps pushing live events.
        current = client.get(f"/v1/tasks/{task_id}").json()
        approval_id = current["pending_approval"]["id"]
        assert (
            client.post(
                f"/v1/sessions/{task_id}/approve",
                json={
                    "approval_id": approval_id,
                    "decision": "approve",
                    "nonce": current["pending_approval"]["nonce"],
                    "fingerprint": current["pending_approval"]["fingerprint"],
                },
            ).status_code
            == 200
        )

        live = []
        while True:
            message = ws.receive_json()
            live.append(message)
            if message["type"] == "stream.end":
                break
        live_types = [message["type"] for message in live]
        assert live_types[0] == "safety.approval_resolved"
        assert live[0]["data"]["decision"] == "approve"
        assert "action.result" in live_types
        assert "verification.result" in live_types
        assert "task.completed" in live_types
        assert live_types[-2:] == ["task.completed", "stream.end"]
        # Replay + ping pong + live events share one strictly increasing sequence.
        seqs = [
            m["seq"] for m in replayed + live if m["type"] not in ("pong", "stream.end")
        ]
        assert seqs == sorted(seqs)
        assert len(seqs) == len(set(seqs))
        assert (
            live[-1]["seq"] == live[-2]["seq"]
        )  # stream.end mirrors the terminal event seq

    final = client.get(f"/v1/tasks/{task_id}").json()
    assert final["status"] == "completed"
    assert pet.animations[-1] == "celebrate"


def test_stream_invalid_after_parameter_is_rejected(client):
    body = sim_body(
        "Quick",
        [done_turn("Done")],
        success_criteria=[{"type": "file_exists", "path": "x"}],
    )
    task = wait_task(client, create_task(client, body)["id"])
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(f"/v1/sessions/{task['id']}?after=-5") as ws:
            ws.receive_json()


def test_list_tasks_returns_newest_first(client):
    first = wait_task(
        client,
        create_task(
            client,
            sim_body(
                "one",
                [done_turn("d")],
                success_criteria=[{"type": "file_exists", "path": "z"}],
            ),
        )["id"],
    )
    time.sleep(0.01)
    second = wait_task(
        client,
        create_task(
            client,
            sim_body(
                "two",
                [done_turn("d")],
                success_criteria=[{"type": "file_exists", "path": "z"}],
            ),
        )["id"],
    )
    tasks = client.get("/v1/tasks").json()["tasks"]
    ids = [task["id"] for task in tasks]
    assert ids[:2] == [second["id"], first["id"]]
    assert all(task["status"] in TERMINAL for task in tasks)
