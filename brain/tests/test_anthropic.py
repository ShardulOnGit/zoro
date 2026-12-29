"""Anthropic planner tests using a fake httpx client (no network, no key)."""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

from zoro_brain.anthropic import AnthropicCriteriaSuggester, AnthropicPlanner
from zoro_brain.models import (
    Criterion,
    TaskRequest,
    VerificationCheck,
    VerificationResult,
)
from zoro_brain.planner import PlannerError, StepFeedback


# ---- fake httpx client (Anthropic Messages API surface) -----------------------------


class FakeResp:
    """Minimal httpx.Response stand-in: int status_code + SYNC json()."""

    def __init__(self, status_code: int = 200, payload: Any = None) -> None:
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self) -> Any:
        return self._payload


class FakeClient:
    """Scripted async POST client: pops a FakeResp (or raises a scripted exception)."""

    def __init__(self, script: list) -> None:
        self._script = list(script)
        self.calls: list[dict[str, Any]] = []

    async def post(self, url, *, json=None, headers=None):
        self.calls.append({"url": url, "json": json, "headers": headers})
        if not self._script:
            raise AssertionError("fake anthropic client script was exhausted")
        item = self._script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class FakeDriver:
    async def screenshot(self) -> bytes:
        return b"pngbytes"

    def describe(self) -> str:
        return "fake"


# ---- helpers -----------------------------------------------------------------------


def messages_resp(
    content: list[dict[str, Any]], stop_reason: str = "tool_use"
) -> FakeResp:
    return FakeResp(
        200,
        {
            "id": "msg_fake",
            "type": "message",
            "role": "assistant",
            "model": "claude-fake",
            "content": content,
            "stop_reason": stop_reason,
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
    )


def text_block(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def tool_use_block(
    block_id: str, name: str, tool_input: dict[str, Any]
) -> dict[str, Any]:
    return {"type": "tool_use", "id": block_id, "name": name, "input": tool_input}


def error_resp(status: int, message: str) -> FakeResp:
    return FakeResp(
        status, {"type": "error", "error": {"type": "api_error", "message": message}}
    )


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
    script: list, timeout: float = 120.0, **kwargs: Any
) -> tuple[AnthropicPlanner, FakeClient, FakeDriver]:
    client = FakeClient(script)
    planner = AnthropicPlanner(
        client,
        model="claude-fake",
        api_key="sk-ant-test",
        timeout_seconds=timeout,
        **kwargs,
    )
    return planner, client, FakeDriver()


def _feedback(**overrides: Any) -> StepFeedback:
    base: dict[str, Any] = {
        "step_index": 0,
        "actions": [],
        "results": [],
        "approval": "approved",
        "approval_note": None,
        "executed": True,
        "claim": None,
        "verification": None,
        "verified": None,
        "retry": False,
        "done": False,
    }
    base.update(overrides)
    return StepFeedback(**base)


def _tool_results(message: dict[str, Any]) -> list[dict[str, Any]]:
    content = message.get("content")
    if isinstance(content, list):
        return [
            b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"
        ]
    return []


# ---- tests: AnthropicPlanner --------------------------------------------------------


def test_begin_sets_system_and_first_user_message() -> None:
    planner, _client, driver = _planner([])
    asyncio.run(planner.begin(_req(), driver))

    assert "Task goal:" in planner._system
    assert "Create notes.txt with hello" in planner._system
    assert "notes.txt contains 'hello'" in planner._system
    assert len(planner._messages) == 1
    assert planner._messages[0]["role"] == "user"
    assert "Begin now" in planner._messages[0]["content"]


def test_next_turn_parses_computer_tool_use() -> None:
    planner, client, driver = _planner(
        [
            messages_resp(
                [
                    tool_use_block(
                        "c1",
                        "computer",
                        {"actions": [{"type": "type", "text": "hello"}]},
                    )
                ]
            )
        ]
    )
    asyncio.run(planner.begin(_req(), driver))

    turn = asyncio.run(planner.next_turn())

    assert len(turn.actions) == 1
    assert turn.actions[0] == {"type": "type", "text": "hello"}
    assert turn.claim is None
    assert planner._pending_computer == [("c1", [])]

    call = client.calls[0]
    assert call["url"] == "https://api.anthropic.com/v1/messages"
    body = call["json"]
    assert body["max_tokens"] == 4096
    assert body["model"] == "claude-fake"
    assert "Task goal:" in body["system"]
    assert body["tool_choice"] == {"type": "any"}
    tools = {t["name"]: t for t in body["tools"]}
    assert "computer" in tools
    assert tools["computer"]["input_schema"]["required"] == ["actions"]
    assert call["headers"]["x-api-key"] == "sk-ant-test"
    assert call["headers"]["anthropic-version"] == "2023-06-01"


def test_next_turn_parses_report_done() -> None:
    planner, _client, driver = _planner(
        [
            messages_resp(
                [tool_use_block("r1", "report_done", {"summary": "Created notes.txt"})],
                "end_turn",
            )
        ]
    )
    asyncio.run(planner.begin(_req(), driver))

    turn = asyncio.run(planner.next_turn())

    assert turn.claim == "Created notes.txt"
    assert turn.actions == []
    assert planner._pending_report == ["r1"]


def test_next_turn_parses_ask_user() -> None:
    planner, _client, driver = _planner(
        [
            messages_resp(
                [
                    tool_use_block(
                        "q1",
                        "ask_user",
                        {
                            "question": "Which folder?",
                            "options": ["Documents", "Desktop"],
                        },
                    )
                ]
            )
        ]
    )
    asyncio.run(planner.begin(_req(), driver))

    turn = asyncio.run(planner.next_turn())

    assert len(turn.tool_calls) == 1
    assert turn.tool_calls[0]["name"] == "ask_user"
    assert turn.tool_calls[0]["arguments"]["question"] == "Which folder?"
    assert turn.tool_calls[0]["arguments"]["options"] == ["Documents", "Desktop"]


def test_next_turn_mcp_tool_and_history() -> None:
    planner, _client, driver = _planner(
        [
            messages_resp(
                [
                    text_block("Looking things up."),
                    tool_use_block("m1", "myserver__mytool", {"arg": 1}),
                ]
            )
        ]
    )
    asyncio.run(planner.begin(_req(), driver))

    turn = asyncio.run(planner.next_turn())

    assert turn.say == "Looking things up."
    assert turn.tool_calls == [{"name": "myserver__mytool", "arguments": {"arg": 1}}]
    assert planner._pending_mcp == [("m1", "myserver__mytool")]
    # The assistant message keeps the raw text + tool_use blocks for history.
    assistant = planner._messages[-1]
    assert assistant["role"] == "assistant"
    assert [b["type"] for b in assistant["content"]] == ["text", "tool_use"]


def test_next_turn_plain_text_claim() -> None:
    planner, _client, driver = _planner(
        [messages_resp([text_block("I created notes.txt with hello.")], "end_turn")]
    )
    asyncio.run(planner.begin(_req(), driver))

    turn = asyncio.run(planner.next_turn())

    assert turn.claim == "I created notes.txt with hello."
    assert turn.say == "I created notes.txt with hello."
    assert turn.actions == []
    assert turn.tool_calls == []


def test_validate_actions_caps_and_drops_invalid() -> None:
    many = [{"type": "click", "x": i, "y": i} for i in range(15)]
    capped = AnthropicPlanner._validate_actions(many)
    assert len(capped) == 10

    invalid = [
        {"type": "type"},  # type without text -> dropped
        {"type": "keypress"},  # keypress without keys -> dropped
        {"type": "keypress", "keys": []},  # empty keys -> dropped
        {"type": "type", "text": ""},  # empty text -> dropped
        {"type": "click", "x": 1, "y": 2},  # valid
        {"type": "keypress", "keys": ["enter"]},  # valid
    ]
    assert AnthropicPlanner._validate_actions(invalid) == invalid[4:]


def test_next_turn_non_200_raises_planner_error() -> None:
    planner, _client, driver = _planner([error_resp(429, "rate limit exceeded")])
    asyncio.run(planner.begin(_req(), driver))

    try:
        asyncio.run(planner.next_turn())
        assert False, "expected PlannerError"
    except PlannerError as exc:
        assert "rate limit exceeded" in str(exc)


def test_next_turn_timeout_raises_planner_error() -> None:
    planner, _client, driver = _planner([asyncio.TimeoutError()])
    asyncio.run(planner.begin(_req(), driver))

    try:
        asyncio.run(planner.next_turn())
        assert False, "expected PlannerError"
    except PlannerError as exc:
        assert "timed out" in str(exc).lower()


def test_submit_after_computer_call_adds_tool_result_and_image() -> None:
    planner, _client, driver = _planner(
        [
            messages_resp(
                [
                    tool_use_block(
                        "c1",
                        "computer",
                        {"actions": [{"type": "click", "x": 1, "y": 2}]},
                    )
                ]
            )
        ]
    )
    asyncio.run(planner.begin(_req(), driver))
    asyncio.run(planner.next_turn())

    asyncio.run(planner.submit(_feedback()))

    last = planner._messages[-1]
    assert last["role"] == "user"
    results = _tool_results(last)
    assert len(results) == 1
    assert results[0]["tool_use_id"] == "c1"
    images = [b for b in last["content"] if b.get("type") == "image"]
    assert len(images) == 1
    assert images[0]["source"]["media_type"] == "image/png"
    assert images[0]["source"]["data"] == base64.b64encode(b"pngbytes").decode("ascii")
    assert planner._pending_computer == []


def test_submit_after_report_done_adds_verification_payload() -> None:
    planner, _client, driver = _planner(
        [
            messages_resp(
                [tool_use_block("r1", "report_done", {"summary": "Done"})], "end_turn"
            )
        ]
    )
    asyncio.run(planner.begin(_req(), driver))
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
    asyncio.run(
        planner.submit(
            _feedback(
                claim="Done",
                verification=verification,
                verified=False,
                retry=True,
            )
        )
    )

    # The tool_result carries the failure payload; the retry adds a FAILED message.
    result_messages = [
        m for m in planner._messages if m["role"] == "user" and _tool_results(m)
    ]
    assert len(result_messages) == 1
    payload = json.loads(_tool_results(result_messages[0])[0]["content"])
    assert payload == {
        "verified": False,
        "status": "unverifiable",
        "feedback": "File not found",
    }
    assert "FAILED" in planner._messages[-1]["content"]
    assert "notes.txt contains hello" in planner._messages[-1]["content"]
    assert planner._pending_report == []


def test_submit_default_nudge() -> None:
    planner, _client, driver = _planner([messages_resp([text_block("OK")], "end_turn")])
    asyncio.run(planner.begin(_req(), driver))
    asyncio.run(planner.next_turn())

    before = len(planner._messages)
    asyncio.run(planner.submit(_feedback()))

    assert len(planner._messages) == before + 1
    assert planner._messages[-1]["role"] == "user"
    assert "Continue:" in planner._messages[-1]["content"]


def test_anthropic_extra_tools_converted() -> None:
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
    planner, client, driver = _planner(
        [messages_resp([text_block("hi")], "end_turn")], extra_tools=extra
    )
    asyncio.run(planner.begin(_req(), driver))
    asyncio.run(planner.next_turn())

    tools = {t["name"]: t for t in client.calls[0]["json"]["tools"]}
    assert "myserver__mytool" in tools
    assert tools["myserver__mytool"]["input_schema"] == {
        "type": "object",
        "properties": {},
    }
    assert "function" not in tools["myserver__mytool"]


# ---- tests: AnthropicCriteriaSuggester ----------------------------------------------


def test_suggester_parses_criteria() -> None:
    payload = json.dumps(
        {
            "criteria": [
                {"type": "file_contains", "path": "notes.txt", "text": "hello"},
                {"type": "file_exists", "path": "report.txt", "text": ""},
            ]
        }
    )
    client = FakeClient([messages_resp([text_block(payload)], "end_turn")])
    suggester = AnthropicCriteriaSuggester(
        client, model="claude-fake", api_key="sk-ant-test", workspace=r"C:\ws\demo"
    )

    criteria = asyncio.run(suggester.suggest("Create notes.txt with hello"))

    assert criteria == [
        Criterion(type="file_contains", path="notes.txt", text="hello"),
        Criterion(type="file_exists", path="report.txt"),
    ]
    call = client.calls[0]
    assert call["url"] == "https://api.anthropic.com/v1/messages"
    body = call["json"]
    assert "tools" not in body
    assert body["max_tokens"] == 2048
    assert r"C:\ws\demo" in body["system"]
    assert "Goal: Create notes.txt with hello" in body["messages"][0]["content"]
    assert call["headers"]["x-api-key"] == "sk-ant-test"


def test_suggester_strips_markdown_fences() -> None:
    payload = '```json\n{"criteria": [{"type": "file_exists", "path": "a.txt", "text": ""}]}\n```'
    client = FakeClient([messages_resp([text_block(payload)], "end_turn")])
    suggester = AnthropicCriteriaSuggester(
        client, model="claude-fake", api_key="k", workspace=r"C:\ws"
    )

    criteria = asyncio.run(suggester.suggest("Make a file"))

    assert criteria == [Criterion(type="file_exists", path="a.txt")]


def test_suggester_timeout_raises_timeout_error() -> None:
    client = FakeClient([asyncio.TimeoutError()])
    suggester = AnthropicCriteriaSuggester(
        client,
        model="claude-fake",
        api_key="k",
        workspace=r"C:\ws",
        timeout_seconds=20.0,
    )

    try:
        asyncio.run(suggester.suggest("Make a file"))
        assert False, "expected TimeoutError"
    except TimeoutError as exc:
        assert "timed out" in str(exc)


def test_suggester_non_200_raises_runtime_error() -> None:
    client = FakeClient([error_resp(400, "invalid request")])
    suggester = AnthropicCriteriaSuggester(
        client, model="claude-fake", api_key="k", workspace=r"C:\ws"
    )

    try:
        asyncio.run(suggester.suggest("Make a file"))
        assert False, "expected RuntimeError"
    except RuntimeError as exc:
        assert "invalid request" in str(exc)


def test_suggester_aclose_returns_none() -> None:
    suggester = AnthropicCriteriaSuggester(
        FakeClient([]), model="claude-fake", api_key="k"
    )
    assert asyncio.run(suggester.aclose()) is None
