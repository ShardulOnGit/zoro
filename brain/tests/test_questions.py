"""Mid-task question tests: the planner's `ask_user` tool pauses a task until a
human answers via POST /v1/tasks/{id}/question (or the request times out)."""

from __future__ import annotations

import time

from conftest import RecordingPet
from zoro_brain.config import Settings
from zoro_brain.desktop import SimDesktop
from zoro_brain.models import TaskRequest
from zoro_brain.orchestrator import Orchestrator
from zoro_brain.planner import OpenAIPlanner, PlannerTurn


class QuestionPlanner:
    """Turn 1 asks the human a question; turn 2 claims completion."""

    name = "question-demo"

    def __init__(self, question: str, options: list[str] | None = None) -> None:
        self._question = question
        self._options = options or []
        self.turns = 0
        self.feedbacks: list = []

    async def begin(self, request, driver) -> None:
        return None

    async def next_turn(self) -> PlannerTurn:
        self.turns += 1
        if self.turns == 1:
            return PlannerTurn(
                say="I need to know where to save the file.",
                tool_calls=[
                    {
                        "name": "ask_user",
                        "arguments": {
                            "question": self._question,
                            "options": self._options,
                        },
                    }
                ],
            )
        return PlannerTurn(claim="Saved the file where the human asked.", actions=[])

    async def submit(self, feedback) -> None:
        self.feedbacks.append(feedback)


def _wait_terminal(orch: Orchestrator, task_id: str, timeout: float = 10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        view = orch.try_get(task_id)
        if view.status in ("completed", "failed", "unverified", "cancelled"):
            return view
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} never reached a terminal state")


def test_openai_planner_offers_ask_user_tool() -> None:
    class FakeClient:
        class responses:
            @staticmethod
            async def create(**kwargs):
                return {"id": "r", "status": "completed", "output": []}

    planner = OpenAIPlanner(FakeClient(), model="gpt-test")
    names = {tool.get("name") for tool in planner._tools()}
    assert "ask_user" in names
    assert "report_done" in names


def test_task_pauses_for_question_and_resumes_with_answer(make_client) -> None:
    pet = RecordingPet()
    planner = QuestionPlanner(
        "Which folder should I save to?", ["Documents", "Desktop"]
    )
    client, orch = make_client(
        app_settings=Settings(companion_url=None, openai_api_key=None),
        pet_override=pet,
        planner_factory=lambda req, driver, st: planner,
        desktop_factory=lambda req, st: SimDesktop(req.initial_files or {}),
    )
    created = client.post(
        "/v1/tasks",
        json={
            "goal": "Save a notes file.",
            "planner": "openai",
            "desktop": "sim",
            "success_criteria": [
                {"type": "file_exists", "path": "note.txt", "text": ""}
            ],
            "initial_files": {"note.txt": "hello"},
        },
    )
    assert created.status_code == 201, created.text
    task_id = created.json()["task"]["id"]

    # The task must pause with the question visible.
    deadline = time.monotonic() + 10
    view = None
    while time.monotonic() < deadline:
        snapshot = client.get(f"/v1/tasks/{task_id}").json()
        if snapshot["status"] == "awaiting_question":
            view = snapshot
            break
        time.sleep(0.05)
    assert view is not None, "task never reached awaiting_question"
    question = view["pending_question"]
    assert question["question"] == "Which folder should I save to?"
    assert question["options"] == ["Documents", "Desktop"]
    assert question["id"]

    # Answering with the wrong id is a 409.
    wrong = client.post(
        f"/v1/tasks/{task_id}/question",
        json={"question_id": "qwrong", "answer": "Documents"},
    )
    assert wrong.status_code == 409
    assert wrong.json()["error"] == "question_mismatch"

    answered = client.post(
        f"/v1/tasks/{task_id}/question",
        json={"question_id": question["id"], "answer": "Documents folder please"},
    )
    assert answered.status_code == 200, answered.text

    final = _wait_terminal(orch, task_id)
    assert final.status == "completed", final.summary
    assert final.pending_question is None
    first_feedback = planner.feedbacks[0]
    assert first_feedback.tool_results == [
        {
            "name": "ask_user",
            "ok": True,
            "detail": "Documents folder please",
        }
    ]
    # The pet reacted to the waiting state.
    assert "waiting_approval" in pet.animations


def test_question_times_out_and_planner_continues(make_client) -> None:
    pet = RecordingPet()
    planner = QuestionPlanner("Pick a name for the file.")
    client, orch = make_client(
        app_settings=Settings(companion_url=None, openai_api_key=None),
        pet_override=pet,
        planner_factory=lambda req, driver, st: planner,
        desktop_factory=lambda req, st: SimDesktop(req.initial_files or {}),
    )
    created = client.post(
        "/v1/tasks",
        json={
            "goal": "Name and save a file.",
            "planner": "openai",
            "desktop": "sim",
            "approval_timeout_seconds": 0.5,
            "success_criteria": [
                {"type": "file_exists", "path": "out.txt", "text": ""}
            ],
            "initial_files": {"out.txt": "data"},
        },
    )
    assert created.status_code == 201, created.text
    task_id = created.json()["task"]["id"]

    final = _wait_terminal(orch, task_id, timeout=15)
    assert final.status == "completed", final.summary
    first_feedback = planner.feedbacks[0]
    result = first_feedback.tool_results[0]
    assert result["name"] == "ask_user"
    assert result["ok"] is False
    assert "did not answer in time" in result["detail"]
    assert final.pending_question is None


def test_answering_without_pending_question_is_409(make_client) -> None:
    pet = RecordingPet()
    client, orch = make_client(
        app_settings=Settings(companion_url=None, openai_api_key=None),
        pet_override=pet,
        planner_factory=lambda req, driver, st: QuestionPlanner("Q?"),
        desktop_factory=lambda req, st: SimDesktop(req.initial_files or {}),
    )
    created = client.post(
        "/v1/tasks",
        json={
            "goal": "Do a thing.",
            "planner": "openai",
            "desktop": "sim",
            "approval_timeout_seconds": 0.5,
            "success_criteria": [{"type": "file_exists", "path": "x.txt", "text": ""}],
            "initial_files": {"x.txt": "y"},
        },
    )
    task_id = created.json()["task"]["id"]
    _wait_terminal(orch, task_id)
    late = client.post(
        f"/v1/tasks/{task_id}/question",
        json={"question_id": "q1", "answer": "late"},
    )
    assert late.status_code == 409
    assert late.json()["error"] == "no_pending_question"
