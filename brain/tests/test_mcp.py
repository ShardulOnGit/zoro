"""MCP client tests: real stdio JSON-RPC against a tiny fake server, plus
planner/orchestrator integration. No network, no API key."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

from conftest import RecordingPet
from zoro_brain.config import Settings
from zoro_brain.desktop import SimDesktop
from zoro_brain.mcp import (
    McpClient,
    McpError,
    McpManager,
    McpServerSpec,
    unique_tool_name,
)
from zoro_brain.models import TaskRequest
from zoro_brain.orchestrator import Orchestrator
from zoro_brain.planner import OpenAIPlanner, PlannerTurn

FAKE_SERVER = str(Path(__file__).with_name("fake_mcp_server.py"))


def spec(name: str = "fake") -> McpServerSpec:
    return McpServerSpec(name=name, command=sys.executable, args=[FAKE_SERVER])


# ---- McpServerSpec ------------------------------------------------------------------


def test_server_spec_round_trip() -> None:
    parsed = McpServerSpec.from_dict(
        {
            "name": "files",
            "command": "npx",
            "args": ["-y", "@modelcontextprotocol/server-filesystem", "C:\\work"],
            "env": {"ROOT": "C:\\work"},
        }
    )
    assert parsed.name == "files"
    assert parsed.command == "npx"
    assert parsed.args[0] == "-y"
    assert parsed.env == {"ROOT": "C:\\work"}


def test_server_spec_rejects_bad_entries() -> None:
    for bad in (
        {"command": "npx"},  # no name
        {"name": "x"},  # no command
        {"name": "x", "command": "npx", "args": "not-a-list"},
        {"name": "x", "command": "npx", "env": {"k": 5}},
    ):
        try:
            McpServerSpec.from_dict(bad)
        except ValueError:
            continue
        raise AssertionError(f"expected ValueError for {bad}")


# ---- McpClient ------------------------------------------------------------------------


def test_client_handshake_list_and_call() -> None:
    async def scenario() -> None:
        client = McpClient(spec())
        try:
            info = await client.initialize()
            assert info.get("serverInfo", {}).get("name") == "fake-zoro-mcp"
            tools = await client.list_tools()
            assert {t["name"] for t in tools} == {"echo", "add"}
            result = await client.call_tool("echo", {"text": "hello zoro"})
            assert result.ok and result.detail == "hello zoro"
            result = await client.call_tool("add", {"a": 2, "b": 3})
            assert result.ok and result.detail == "5"
        finally:
            await client.close()

    asyncio.run(scenario())


def test_client_unknown_tool_raises_mcp_error() -> None:
    async def scenario() -> None:
        client = McpClient(spec())
        try:
            await client.initialize()
            try:
                await client.call_tool("no_such_tool", {})
            except McpError as exc:
                assert "unknown tool" in str(exc)
            else:
                raise AssertionError("expected McpError for unknown tool")
        finally:
            await client.close()

    asyncio.run(scenario())


def test_client_tool_is_error_result() -> None:
    async def scenario() -> None:
        client = McpClient(spec())
        try:
            await client.initialize()
            result = await client.call_tool("add", {"a": "two", "b": 3})
            assert not result.ok and result.is_error
            assert "numbers" in result.detail
        finally:
            await client.close()

    asyncio.run(scenario())


def test_client_missing_command_fails_cleanly() -> None:
    async def scenario() -> None:
        client = McpClient(
            McpServerSpec(name="ghost", command="zoro-no-such-command-xyz")
        )
        try:
            await client.start()
            raise AssertionError("expected McpError when the command cannot start")
        except McpError as exc:
            assert "could not start" in str(exc)
        finally:
            await client.close()

    asyncio.run(scenario())


# ---- unique names + manager -----------------------------------------------------------


def test_unique_tool_name_sanitizes_and_dedupes() -> None:
    taken: set[str] = set()
    assert unique_tool_name("files", "read_file", taken) == "files__read_file"
    assert unique_tool_name("files", "read_file", taken) == "files__read_file_2"
    assert unique_tool_name("my.server!", "do-thing", taken) == "my_server___do-thing"


def test_manager_aggregates_and_dispatches() -> None:
    async def scenario() -> None:
        manager = McpManager([spec("alpha"), spec("beta")])
        try:
            tools = await manager.tools()
            names = {t["name"] for t in tools}
            assert names == {"alpha__echo", "alpha__add", "beta__echo", "beta__add"}
            for tool in tools:
                assert tool["type"] == "function"
                assert tool["parameters"]["type"] == "object"
            result = await manager.call("alpha__echo", {"text": "ping"})
            assert result.ok and result.detail == "ping"
            result = await manager.call("beta__add", {"a": 20, "b": 22})
            assert result.ok and result.detail == "42"
        finally:
            await manager.close_all()

    asyncio.run(scenario())


def test_manager_tolerates_broken_server() -> None:
    async def scenario() -> None:
        manager = McpManager(
            [
                McpServerSpec(name="ghost", command="zoro-no-such-command-xyz"),
                spec("healthy"),
            ]
        )
        try:
            tools = await manager.tools()
            assert {t["name"] for t in tools} == {"healthy__echo", "healthy__add"}
        finally:
            await manager.close_all()

    asyncio.run(scenario())


def test_manager_from_settings() -> None:
    settings = Settings(
        companion_url=None,
        openai_api_key=None,
        mcp_servers=[
            {"name": "fake", "command": sys.executable, "args": [FAKE_SERVER]},
            {"command": "no-name-here"},  # skipped
        ],
    )
    manager = McpManager.from_settings(settings)
    assert manager is not None
    assert len(manager._specs) == 1
    assert McpManager.from_settings(Settings(companion_url=None)) is None


# ---- planner integration ----------------------------------------------------------------


def _fn_call(call_id: str, name: str, arguments: dict) -> dict:
    return {
        "type": "function_call",
        "call_id": call_id,
        "name": name,
        "arguments": json.dumps(arguments),
    }


def test_planner_emits_mcp_tool_calls_and_reports_results() -> None:
    async def scenario() -> None:
        class FakeResponses:
            def __init__(self, script: list) -> None:
                self.script = list(script)
                self.calls: list[dict] = []

            async def create(self, **kwargs):
                self.calls.append(kwargs)
                item = self.script.pop(0)
                return item

        class FakeClient:
            def __init__(self, script: list) -> None:
                self.responses = FakeResponses(script)

            async def close(self) -> None:
                return None

        script = [
            {
                "id": "r1",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [
                            {"type": "output_text", "text": "Let me read the file."}
                        ],
                    },
                    _fn_call("call_1", "files__read_file", {"path": "notes.txt"}),
                ],
            },
            {
                "id": "r2",
                "status": "completed",
                "output": [
                    _fn_call(
                        "call_2",
                        "report_done",
                        {"summary": "Read the file and summarized it."},
                    )
                ],
            },
        ]
        planner = OpenAIPlanner(
            FakeClient(script),
            model="gpt-test",
            extra_tools=[
                {
                    "type": "function",
                    "name": "files__read_file",
                    "description": "Read a file.",
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
        )
        request = TaskRequest(goal="Summarize notes.txt")
        await planner.begin(request, SimDesktop({}))
        turn = await planner.next_turn()
        assert turn.tool_calls == [
            {"name": "files__read_file", "arguments": {"path": "notes.txt"}}
        ]
        # The extra tool was offered to the model.
        offered = planner._client.responses.calls[0]["tools"]
        assert "files__read_file" in {t.get("name") for t in offered}

        from zoro_brain.planner import StepFeedback
        from zoro_brain.models import VerificationResult

        await planner.submit(
            StepFeedback(
                step_index=1,
                actions=[],
                results=[],
                approval="none",
                approval_note=None,
                executed=False,
                claim=None,
                verification=None,
                verified=None,
                retry=False,
                done=False,
                tool_results=[
                    {"name": "files__read_file", "ok": True, "detail": "file contents"}
                ],
            )
        )
        turn2 = await planner.next_turn()
        assert turn2.claim == "Read the file and summarized it."
        # The MCP result was fed back as a function_call_output.
        second_input = planner._client.responses.calls[1]["input"]
        outputs = [
            item for item in second_input if item.get("type") == "function_call_output"
        ]
        assert outputs[0]["call_id"] == "call_1"
        payload = json.loads(outputs[0]["output"])
        assert payload == {"ok": True, "detail": "file contents"}

    asyncio.run(scenario())


# ---- orchestrator integration -----------------------------------------------------------


def test_orchestrator_executes_mcp_tool_calls() -> None:
    class ToolPlanner:
        """First turn calls an MCP tool, second claims completion."""

        name = "tools"

        def __init__(self) -> None:
            self.turns = 0
            self.feedbacks: list = []

        async def begin(self, request, driver) -> None:
            return None

        async def next_turn(self) -> PlannerTurn:
            self.turns += 1
            if self.turns == 1:
                return PlannerTurn(
                    say="Checking the note with the echo tool.",
                    tool_calls=[
                        {
                            "name": "fake__echo",
                            "arguments": {"text": "note ok"},
                        }
                    ],
                )
            return PlannerTurn(claim="Verified the note exists.", actions=[])

        async def submit(self, feedback) -> None:
            self.feedbacks.append(feedback)

    async def scenario() -> None:
        pet = RecordingPet()
        settings = Settings(companion_url=None, openai_api_key=None)
        planner = ToolPlanner()
        manager = McpManager([spec("fake")])
        orch = Orchestrator(
            settings,
            pet=pet,
            planner_factory=lambda req, driver, st: planner,
            desktop_factory=lambda req, st: SimDesktop(req.initial_files or {}),
            mcp=manager,
        )
        try:
            view = await orch.create_task(
                TaskRequest(
                    goal="Confirm the note file exists.",
                    planner="openai",
                    desktop="sim",
                    success_criteria=[
                        {"type": "file_exists", "path": "note.txt", "text": ""}
                    ],
                    initial_files={"note.txt": "hello"},
                    sim_plan=None,
                )
            )
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                current = orch.try_get(view.id)
                if current.status in ("completed", "failed", "unverified", "cancelled"):
                    break
                await asyncio.sleep(0.05)
            assert current.status == "completed", current.status
            assert planner.turns == 2
            first_feedback = planner.feedbacks[0]
            assert first_feedback.tool_results == [
                {"name": "fake__echo", "ok": True, "detail": "note ok"}
            ]
            events = [e.to_dict() for e in orch.bus.history(view.session_id)]
            mcp_events = [e for e in events if e["type"] == "mcp.call"]
            assert len(mcp_events) == 1
            assert mcp_events[0]["data"]["tool"] == "fake__echo"
            assert mcp_events[0]["data"]["ok"] is True
        finally:
            await orch.shutdown()

    asyncio.run(scenario())
