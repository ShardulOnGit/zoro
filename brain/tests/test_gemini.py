"""Gemini planner tests using a fake chat/completions client (no network, no key)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from zoro_brain.desktop import SimDesktop
from zoro_brain.gemini import GeminiPlanner
from zoro_brain.models import (
    Criterion,
    TaskRequest,
    VerificationCheck,
    VerificationResult,
)
from zoro_brain.planner import StepFeedback


# ---- fake OpenAI-compatible chat client (Gemini surface) --------------------------


def tool_call_msg(tool_calls: list[dict[str, Any]], content: str | None = None) -> dict:
    """Build an assistant message dict with optional tool_calls and text content."""
    msg: dict[str, Any] = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return msg


def chat_resp(message: dict) -> dict:
    """Wrap a message dict in a chat completion response envelope."""
    return {
        "id": "chatcmpl_fake",
        "model": "gemini-helium",
        "choices": [{"index": 0, "message": message}],
    }


def computer_tc(call_id: str, actions: list[dict] | None = None) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": "computer",
            "arguments": json.dumps({"actions": actions or []}),
        },
    }


def report_done_tc(call_id: str, summary: str) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": "report_done",
            "arguments": json.dumps({"summary": summary}),
        },
    }


def ask_user_tc(
    call_id: str, question: str, options: list[str] | None = None
) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": "ask_user",
            "arguments": json.dumps({"question": question, "options": options or []}),
        },
    }


class FakeCompletions:
    def __init__(self, script: list) -> None:
        self.script = list(script)
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if not self.script:
            raise AssertionError("fake chat completions script was exhausted")
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class FakeChat:
    def __init__(self, completions: FakeCompletions) -> None:
        self.completions = completions


class FakeClient:
    def __init__(self, script: list) -> None:
        self._completions = FakeCompletions(script)
        self.chat = FakeChat(self._completions)


# ---- helpers -----------------------------------------------------------------------


def _req() -> TaskRequest:
    return TaskRequest(
        goal="Create notes.txt with hello",
        planner="openai",
        desktop="sim",
        success_criteria=[
            Criterion(type="file_contains", path="notes.txt", text="hello")
        ],
    )


def _planner(
    script: list, timeout: float = 120.0
) -> tuple[GeminiPlanner, FakeClient, SimDesktop]:
    client = FakeClient(script)
    planner = GeminiPlanner(client, model="gemini-helium", timeout_seconds=timeout)
    desktop = SimDesktop()
    return planner, client, desktop


# ---- tests ------------------------------------------------------------------------


def test_gemini_begin_sets_history() -> None:
    planner, _client, desktop = _planner([chat_resp(tool_call_msg([], "Hello"))])
    asyncio.run(planner.begin(_req(), desktop))

    assert len(planner._history) == 2
    assert planner._history[0]["role"] == "system"
    assert "Task goal:" in planner._history[0]["content"]
    assert planner._history[1]["role"] == "user"
    assert planner._history[1]["content"] == "Begin now."


def test_gemini_next_turn_computer_actions() -> None:
    msg = tool_call_msg([computer_tc("c1", [{"type": "type", "text": "hello"}])])
    planner, _client, desktop = _planner([chat_resp(msg)])
    asyncio.run(planner.begin(_req(), desktop))

    turn = asyncio.run(planner.next_turn())

    assert turn.say is None or turn.say == ""
    assert len(turn.actions) == 1
    assert turn.actions[0] == {"type": "type", "text": "hello"}
    assert turn.claim is None
    assert len(planner._pending_computer) == 1
    assert planner._pending_computer[0][0] == "c1"


def test_gemini_next_turn_report_done() -> None:
    msg = tool_call_msg([report_done_tc("r1", "Created notes.txt")])
    planner, _client, desktop = _planner([chat_resp(msg)])
    asyncio.run(planner.begin(_req(), desktop))

    turn = asyncio.run(planner.next_turn())

    assert turn.claim == "Created notes.txt"
    assert turn.actions == []
    assert len(planner._pending_report) == 1
    assert planner._pending_report[0] == "r1"


def test_gemini_next_turn_ask_user() -> None:
    msg = tool_call_msg([ask_user_tc("q1", "Which folder?", ["Documents", "Desktop"])])
    planner, _client, desktop = _planner([chat_resp(msg)])
    asyncio.run(planner.begin(_req(), desktop))

    turn = asyncio.run(planner.next_turn())

    assert len(turn.tool_calls) == 1
    assert turn.tool_calls[0]["name"] == "ask_user"
    assert turn.tool_calls[0]["arguments"]["question"] == "Which folder?"
    assert turn.tool_calls[0]["arguments"]["options"] == ["Documents", "Desktop"]


def test_gemini_next_turn_plain_text_claim() -> None:
    msg = tool_call_msg([], "I created notes.txt with hello.")
    planner, _client, desktop = _planner([chat_resp(msg)])
    asyncio.run(planner.begin(_req(), desktop))

    turn = asyncio.run(planner.next_turn())

    assert turn.claim == "I created notes.txt with hello."
    assert turn.say == "I created notes.txt with hello."
    assert turn.actions == []
    assert turn.tool_calls == []


def test_gemini_submit_default_nudge() -> None:
    planner, _client, desktop = _planner([chat_resp(tool_call_msg([], "OK"))])
    asyncio.run(planner.begin(_req(), desktop))
    asyncio.run(planner.next_turn())

    feedback = StepFeedback(
        step_index=0,
        actions=[{"type": "type", "text": "hello"}],
        results=[{"ok": True, "detail": "typed"}],
        approval="approved",
        approval_note=None,
        executed=True,
        claim=None,
        verification=None,
        verified=None,
        retry=False,
        done=False,
    )
    asyncio.run(planner.submit(feedback))

    # A default nudge was added since there were no pending tool outputs.
    # History: system + user + assistant + nudge
    assert len(planner._history) == 4
    assert planner._history[3]["role"] == "user"
    assert "Continue:" in planner._history[3]["content"]


def test_gemini_submit_verification_failure() -> None:
    planner, _client, desktop = _planner([chat_resp(tool_call_msg([], "Retrying"))])
    asyncio.run(planner.begin(_req(), desktop))
    asyncio.run(planner.next_turn())

    criterion = Criterion(type="file_contains", path="notes.txt", text="hello")
    verification = VerificationResult(
        status="unverifiable",
        summary="File not found",
        checks=[
            VerificationCheck(
                criterion=criterion,
                description="notes.txt contains hello",
                passed=False,
                detail="missing",
            )
        ],
    )
    feedback = StepFeedback(
        step_index=0,
        actions=[],
        results=[],
        approval="none",
        approval_note=None,
        executed=False,
        claim="Done.",
        verification=verification,
        verified=False,
        retry=True,
        done=False,
    )
    asyncio.run(planner.submit(feedback))

    # History: system + user + assistant + verification-failure-user
    assert len(planner._history) == 4
    assert planner._history[3]["role"] == "user"
    assert "FAILED" in planner._history[3]["content"]
    assert "notes.txt contains hello" in planner._history[3]["content"]


def test_gemini_timeout_raises_planner_error() -> None:
    planner, client, desktop = _planner([], timeout=0.001)
    asyncio.run(planner.begin(_req(), desktop))

    async def slow_create(**kwargs):
        raise asyncio.TimeoutError()

    client._completions.create = slow_create  # type: ignore[method-assign]

    try:
        asyncio.run(planner.next_turn())
        assert False, "expected PlannerError"
    except Exception as exc:
        assert "timed out" in str(exc).lower()


def test_gemini_api_error_raises_planner_error() -> None:
    planner, client, desktop = _planner([])
    asyncio.run(planner.begin(_req(), desktop))

    async def failing_create(**kwargs):
        raise RuntimeError("network down")

    client._completions.create = failing_create  # type: ignore[method-assign]

    try:
        asyncio.run(planner.next_turn())
        assert False, "expected PlannerError"
    except Exception as exc:
        assert "network down" in str(exc)


def test_gemini_tools_offered() -> None:
    planner, client, desktop = _planner([chat_resp(tool_call_msg([], "hi"))])
    asyncio.run(planner.begin(_req(), desktop))
    asyncio.run(planner.next_turn())

    call_kwargs = client._completions.calls[0]
    tools = call_kwargs["tools"]
    tool_names = [t["function"]["name"] for t in tools]
    assert "computer" in tool_names
    assert "report_done" in tool_names
    assert "ask_user" in tool_names
    assert call_kwargs["tool_choice"] == "required"
    assert call_kwargs["model"] == "gemini-helium"
    assert len(call_kwargs["messages"]) == 2  # system + user


def test_gemini_mcp_extra_tools() -> None:
    extra = [
        {
            "type": "function",
            "function": {
                "name": "myserver__mytool",
                "description": "A custom MCP tool.",
                "parameters": {"type": "object", "properties": {}},
            },
        }
    ]
    client = FakeClient([chat_resp(tool_call_msg([], "hi"))])
    planner = GeminiPlanner(client, model="gemini-helium", extra_tools=extra)
    desktop = SimDesktop()
    asyncio.run(planner.begin(_req(), desktop))
    asyncio.run(planner.next_turn())

    tool_names = [t["function"]["name"] for t in client._completions.calls[0]["tools"]]
    assert "myserver__mytool" in tool_names


def test_gemini_submit_computer_screenshot_feedback() -> None:
    """After a computer tool call, submit should add tool + user-with-image messages."""
    planner, _client, desktop = _planner(
        [chat_resp(tool_call_msg([computer_tc("c1")]))]
    )
    asyncio.run(planner.begin(_req(), desktop))
    asyncio.run(planner.next_turn())

    feedback = StepFeedback(
        step_index=0,
        actions=[{"type": "click", "x": 10, "y": 20}],
        results=[{"ok": True, "detail": "clicked"}],
        approval="approved",
        approval_note=None,
        executed=True,
        claim=None,
        verification=None,
        verified=None,
        retry=False,
        done=False,
    )
    asyncio.run(planner.submit(feedback))

    # history: system + user + tool_output + user_with_image
    assert len(planner._history) == 5
    assert planner._history[3]["role"] == "tool"
    assert planner._history[3]["tool_call_id"] == "c1"
    assert planner._history[4]["role"] == "user"
    # The user message should contain an image_url part
    content = planner._history[4]["content"]
    assert isinstance(content, list)
    image_parts = [p for p in content if p.get("type") == "image_url"]
    assert len(image_parts) == 1
    assert image_parts[0]["image_url"]["url"].startswith("data:image/png;base64,")


def test_gemini_submit_denial_feedback() -> None:
    planner, _client, desktop = _planner(
        [chat_resp(tool_call_msg([computer_tc("c1")]))]
    )
    asyncio.run(planner.begin(_req(), desktop))
    asyncio.run(planner.next_turn())

    feedback = StepFeedback(
        step_index=0,
        actions=[{"type": "type", "text": "rm -rf /"}],
        results=[],
        approval="denied",
        approval_note="Too dangerous",
        executed=False,
        claim=None,
        verification=None,
        verified=None,
        retry=False,
        done=False,
    )
    asyncio.run(planner.submit(feedback))

    # history: system + user + tool_output + user_with_image + denial_user
    assert len(planner._history) == 6
    denial_msg = planner._history[5]
    assert denial_msg["role"] == "user"
    assert "DENIED" in denial_msg["content"]
    assert "Too dangerous" in denial_msg["content"]
