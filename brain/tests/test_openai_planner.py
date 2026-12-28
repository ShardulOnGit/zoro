"""OpenAI computer-tool planner tests using a fake Responses client (no network, no key)."""

from __future__ import annotations

import asyncio
import base64
import json
import time

from conftest import RecordingPet
from zoro_brain.config import Settings
from zoro_brain.desktop import DesktopError, SimDesktop
from zoro_brain.models import TERMINAL_STATUSES, ApproveRequest, TaskRequest
from zoro_brain.orchestrator import Orchestrator
from zoro_brain.planner import OpenAIPlanner


# ---- fake OpenAI Responses client ------------------------------------------------------


def resp(response_id: str, *items: dict) -> dict:
    return {"id": response_id, "status": "completed", "output": list(items)}


def computer_call(
    call_id: str,
    actions: list[dict] | None = None,
    *,
    action: dict | None = None,
    checks=None,
) -> dict:
    item: dict = {
        "type": "computer_call",
        "call_id": call_id,
        "pending_safety_checks": checks or [],
        "status": "completed",
    }
    if actions is not None:
        item["actions"] = actions
    if action is not None:
        item["action"] = action
    return item


def report_done(call_id: str, summary: str) -> dict:
    return {
        "type": "function_call",
        "call_id": call_id,
        "name": "report_done",
        "arguments": json.dumps({"summary": summary}),
    }


def message(text: str) -> dict:
    return {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text}],
    }


def type_enter(text: str) -> list[dict]:
    return [{"type": "type", "text": text}, {"type": "keypress", "keys": ["ENTER"]}]


class FakeResponses:
    def __init__(self, script: list) -> None:
        self.script = list(script)
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if not self.script:
            raise AssertionError("fake OpenAI script was exhausted")
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class FakeClient:
    def __init__(self, script: list) -> None:
        self.responses = FakeResponses(script)

    async def close(self) -> None:
        return None


def run_scenario(
    script_or_client,
    body: dict,
    *,
    approvals: list[str] | None = None,
    max_verify_retries: int = 2,
    model: str = "gpt-test",
    desktop_factory=None,
    planner_timeout: float = 5.0,
):
    """Run one task against the fake OpenAI client. Returns (final_view, fake, pet, seen_approvals)."""
    fake = (
        script_or_client
        if isinstance(script_or_client, FakeClient)
        else FakeClient(script_or_client)
    )
    pet = RecordingPet()
    settings = Settings(
        companion_url=None, openai_api_key=None, max_verify_retries=max_verify_retries
    )
    decisions = list(approvals or [])
    seen_approvals = []

    async def scenario():
        orch = Orchestrator(
            settings,
            pet=pet,
            planner_factory=lambda req, driver, st: OpenAIPlanner(
                fake, model=model, timeout_seconds=planner_timeout
            ),
            desktop_factory=desktop_factory,
        )
        try:
            view = await orch.create_task(TaskRequest(**body))
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                current = orch.try_get(view.id)
                if current.status == "awaiting_approval":
                    seen_approvals.append(current.pending_approval)
                    decision = decisions.pop(0) if decisions else "approve"
                    await orch.approve(
                        view.id,
                        ApproveRequest(
                            approval_id=current.pending_approval.id,
                            decision=decision,
                            note="from test",
                            fingerprint=current.pending_approval.fingerprint or None,
                            nonce=current.pending_approval.nonce or None,
                        ),
                    )
                if current.status in TERMINAL_STATUSES:
                    return current
                await asyncio.sleep(0.005)
            raise AssertionError("task did not finish in time")
        finally:
            await orch.shutdown()

    final = asyncio.run(scenario())
    return final, fake, pet, seen_approvals


def base_body(goal: str, criteria: list[dict], **extra) -> dict:
    body: dict = {
        "goal": goal,
        "planner": "openai",
        "desktop": "sim",
        "success_criteria": criteria,
    }
    body.update(extra)
    return body


# ---- tests -----------------------------------------------------------------------------


def test_computer_call_then_report_done_is_verified():
    script = [
        resp("r1", computer_call("c1", type_enter("write a.txt hello"))),
        resp("r2", report_done("d1", "Created a.txt with 'hello'.")),
    ]
    final, fake, pet, _ = run_scenario(
        script,
        base_body(
            "Create a.txt containing hello",
            [{"type": "file_contains", "path": "a.txt", "text": "hello"}],
        ),
    )
    assert final.status == "completed", final
    assert final.claim == "Created a.txt with 'hello'."
    assert final.verification.status == "verified"
    assert final.stats["planner_turns"] == 2
    assert final.stats["actions_executed"] == 2
    assert final.steps[0].executed is True and final.steps[0].approval == "none"
    assert final.steps[1].claim == "Created a.txt with 'hello'."

    calls = fake.responses.calls
    assert len(calls) == 2
    first, second = calls

    # Request shape: model, computer tool + report_done function, instructions, first user message.
    assert first["model"] == "gpt-test"
    assert "previous_response_id" not in first
    assert {"type": "computer"} in first["tools"]
    function_tools = [tool for tool in first["tools"] if tool["type"] == "function"]
    assert {tool["name"] for tool in function_tools} == {"report_done", "ask_user"}
    assert function_tools[0]["strict"] is True
    assert function_tools[0]["parameters"]["required"] == ["summary"]
    assert "report_done" in first["instructions"]
    assert first["input"][0]["role"] == "user"
    assert "Create a.txt containing hello" in first["input"][0]["content"]
    assert "a.txt contains 'hello'" in first["input"][0]["content"]
    assert "simulated" in first["input"][0]["content"]

    # Second request: chained by previous_response_id, carries the screenshot for the computer call.
    assert second["previous_response_id"] == "r1"
    assert len(second["input"]) == 1
    output_item = second["input"][0]
    assert output_item["type"] == "computer_call_output"
    assert output_item["call_id"] == "c1"
    assert "acknowledged_safety_checks" not in output_item
    shot = output_item["output"]
    assert shot["type"] == "computer_screenshot"
    prefix = "data:image/png;base64,"
    assert shot["image_url"].startswith(prefix)
    png = base64.b64decode(shot["image_url"][len(prefix) :])
    assert png.startswith(b"\x89PNG\r\n\x1a\n")

    assert pet.animations[-1] == "celebrate"


def test_model_safety_check_pauses_for_human_and_is_acknowledged_when_approved():
    checks = [
        {"id": "sc_1", "code": "malicious_instructions", "message": "Suspicious step"}
    ]
    script = [
        resp("r1", computer_call("c1", type_enter("write b.txt ok"), checks=checks)),
        resp("r2", report_done("d1", "Wrote b.txt.")),
    ]
    final, fake, pet, seen = run_scenario(
        script,
        base_body("Write b.txt", [{"type": "file_exists", "path": "b.txt"}]),
        approvals=["approve"],
    )
    assert len(seen) == 1
    assert seen[0].source == "openai_safety_check"
    assert [check.id for check in seen[0].checks] == ["sc_1"]
    assert any("safety check" in reason for reason in seen[0].reasons)
    assert "waiting_approval" in pet.animations

    output_item = fake.responses.calls[1]["input"][0]
    assert output_item["type"] == "computer_call_output"
    assert output_item["acknowledged_safety_checks"] == checks
    assert final.status == "completed", final
    assert final.stats["approvals_granted"] == 1
    assert final.steps[0].approval == "approved" and final.steps[0].executed is True


def test_model_safety_check_denied_is_not_acknowledged_and_actions_never_run():
    checks = [{"id": "sc_9", "code": "x", "message": "y"}]
    script = [
        resp("r1", computer_call("c1", type_enter("write c.txt ok"), checks=checks)),
        resp("r2", report_done("d1", "Could not write c.txt: the action was denied.")),
        resp("r3", report_done("d2", "Could not write c.txt: the action was denied.")),
        resp("r4", report_done("d3", "Could not write c.txt: the action was denied.")),
    ]
    final, fake, pet, seen = run_scenario(
        script,
        base_body("Write c.txt", [{"type": "file_exists", "path": "c.txt"}]),
        approvals=["deny"],
    )
    assert len(seen) == 1
    calls = fake.responses.calls

    # Feedback after the denial: screenshot output WITHOUT acknowledgement + explicit denial message.
    after_denial = calls[1]["input"]
    assert (
        after_denial[0]["type"] == "computer_call_output"
        and after_denial[0]["call_id"] == "c1"
    )
    assert "acknowledged_safety_checks" not in after_denial[0]
    denial_notes = [i for i in after_denial if i.get("role") == "user"]
    assert (
        denial_notes
        and "DENIED" in denial_notes[0]["content"]
        and "NOT executed" in denial_notes[0]["content"]
    )
    assert "from test" in denial_notes[0]["content"]

    # The denied actions were never executed, so the claim fails verification and is fed back.
    after_claim = calls[2]["input"]
    fn_output = [i for i in after_claim if i.get("type") == "function_call_output"]
    assert len(fn_output) == 1 and fn_output[0]["call_id"] == "d1"
    payload = json.loads(fn_output[0]["output"])
    assert payload["verified"] is False and payload["status"] == "failed"
    assert "file not found" in payload["feedback"]
    assert any(
        i.get("role") == "user" and "FAILED" in i.get("content", "")
        for i in after_claim
    )

    assert final.status == "unverified"
    assert final.error == "verification_failed"
    assert final.stats["verify_rejections"] == 3
    assert (
        final.steps[0].approval == "denied"
        and final.steps[0].executed is False
        and final.steps[0].results == []
    )
    assert "celebrate" not in pet.animations


def test_failed_verification_is_fed_back_and_fixed_on_a_later_turn():
    script = [
        resp("r1", computer_call("c1", type_enter("write notes.txt goodbye"))),
        resp("r2", report_done("d1", "Wrote notes.txt.")),
        resp("r3", computer_call("c2", type_enter("write notes.txt hello"))),
        resp("r4", report_done("d2", "Wrote hello to notes.txt.")),
    ]
    final, fake, pet, _ = run_scenario(
        script,
        base_body(
            "Write hello into notes.txt",
            [{"type": "file_contains", "path": "notes.txt", "text": "hello"}],
        ),
    )
    calls = fake.responses.calls
    assert len(calls) == 4
    assert [c.get("previous_response_id") for c in calls[1:]] == ["r1", "r2", "r3"]
    assert calls[2]["input"][0]["type"] == "function_call_output"
    assert calls[2]["input"][0]["call_id"] == "d1"
    assert json.loads(calls[2]["input"][0]["output"])["verified"] is False
    failed_notes = [i for i in calls[2]["input"] if i.get("role") == "user"]
    assert (
        failed_notes
        and "FAILED" in failed_notes[0]["content"]
        and "does not contain" in failed_notes[0]["content"]
    )

    assert final.status == "completed", final
    assert final.claim == "Wrote hello to notes.txt."
    assert final.stats["verify_rejections"] == 1
    assert final.stats["verifications"] == 2
    assert pet.animations[-1] == "celebrate"


def test_plain_text_final_answer_is_treated_as_a_claim_and_verified():
    script = [resp("r1", message("Task complete: done.txt exists."))]
    final, fake, pet, _ = run_scenario(
        script,
        base_body(
            "Check done.txt",
            [{"type": "file_exists", "path": "done.txt"}],
            initial_files={"done.txt": "yes"},
        ),
    )
    assert len(fake.responses.calls) == 1
    assert final.status == "completed"
    assert final.claim == "Task complete: done.txt exists."
    assert (
        final.steps[0].actions == []
        and final.steps[0].claim == "Task complete: done.txt exists."
    )
    assert final.verification.status == "verified"


def test_false_plain_text_claim_is_rejected_not_reported_as_done():
    script = [
        resp("r1", message("Done!")),
        resp("r2", report_done("d1", "Done!")),
        resp("r3", report_done("d2", "Done!")),
    ]
    final, fake, pet, _ = run_scenario(
        script,
        base_body(
            "Write missing.txt", [{"type": "file_exists", "path": "missing.txt"}]
        ),
    )
    assert final.status == "unverified"
    assert final.stats["verify_rejections"] == 3
    retry_input = fake.responses.calls[1]["input"]
    assert (
        len(retry_input) == 1
        and retry_input[0]["role"] == "user"
        and "FAILED" in retry_input[0]["content"]
    )
    assert final.steps[0].claim == "Done!"
    assert "celebrate" not in pet.animations


def test_single_action_fallback_and_uppercase_key_names():
    script = [
        resp(
            "r1",
            computer_call("c1", action={"type": "type", "text": "write legacy.txt ok"}),
        ),
        resp("r2", computer_call("c2", action={"type": "keypress", "keys": ["ENTER"]})),
        resp("r3", report_done("d1", "Wrote legacy.txt.")),
    ]
    final, fake, _, _ = run_scenario(
        script,
        base_body(
            "Write legacy.txt",
            [{"type": "file_contains", "path": "legacy.txt", "text": "ok"}],
        ),
    )
    assert final.status == "completed", final
    calls = fake.responses.calls
    assert [
        c["call_id"] for c in calls[1]["input"] if c["type"] == "computer_call_output"
    ] == ["c1"]
    assert [
        c["call_id"] for c in calls[2]["input"] if c["type"] == "computer_call_output"
    ] == ["c2"]


def test_planner_transport_error_fails_task_cleanly():
    final, fake, pet, _ = run_scenario(
        [RuntimeError("network down")],
        base_body("Anything", [{"type": "file_exists", "path": "a"}]),
    )
    assert final.status == "failed"
    assert final.error == "planner_error"
    assert "network down" in final.error_message
    assert final.verification is None
    assert pet.animations[-1] == "oops"


def test_failed_response_status_is_a_planner_error():
    script = [
        {
            "id": "r1",
            "status": "failed",
            "error": {"message": "model overloaded"},
            "output": [],
        }
    ]
    final, _, _, _ = run_scenario(
        script, base_body("Anything", [{"type": "file_exists", "path": "a"}])
    )
    assert final.status == "failed" and final.error == "planner_error"
    assert "model overloaded" in final.error_message


def test_planner_timeout_fails_task_cleanly():
    class SlowResponses:
        async def create(self, **kwargs):
            await asyncio.sleep(1.0)

    fake = FakeClient([])
    fake.responses = SlowResponses()
    started = time.monotonic()
    final, _, pet, _ = run_scenario(
        fake,
        base_body("Anything", [{"type": "file_exists", "path": "a"}]),
        planner_timeout=0.05,
    )
    assert time.monotonic() - started < 1.0
    assert final.status == "failed" and final.error == "planner_error"
    assert "timed out" in final.error_message
    assert pet.animations[-1] == "oops"


def test_screenshot_failure_while_building_tool_output_fails_task_cleanly():
    class BrokenShotSim(SimDesktop):
        async def screenshot(self) -> bytes:
            raise DesktopError("no screen available")

    script = [resp("r1", computer_call("c1", [{"type": "wait"}]))]
    final, _, pet, _ = run_scenario(
        script,
        base_body("Anything", []),
        desktop_factory=lambda request, settings: BrokenShotSim(request.initial_files),
    )
    assert final.status == "failed" and final.error == "planner_error"
    assert "could not capture a screenshot" in final.error_message
    assert "no screen available" in final.error_message
    assert pet.animations[-1] == "oops"
