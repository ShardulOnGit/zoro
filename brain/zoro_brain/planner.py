"""Planners: the deterministic scripted planner (``sim``) and the OpenAI ``computer`` tool planner.

A planner is a stateful per-task object driven by the orchestrator:

    await planner.begin(request, driver)
    loop:
        turn = await planner.next_turn()           # either actions, a completion claim, or both
        ... orchestrator gates, executes, verifies ...
        await planner.submit(feedback)             # tool outputs + verification result for the next turn
"""

from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import dataclass, field
from typing import Any, Protocol

from .models import SimTurn, TaskRequest, VerificationResult


class PlannerExhausted(Exception):
    """The scripted planner ran out of turns before claiming completion."""


class PlannerError(Exception):
    """The planner could not produce a turn (model/API/transport failure)."""


@dataclass
class PlannerTurn:
    say: str | None = None
    actions: list[dict[str, Any]] = field(default_factory=list)
    claim: str | None = None
    pending_safety_checks: list[dict[str, str]] = field(default_factory=list)
    # MCP tool calls the planner wants executed (name + arguments); the orchestrator
    # runs them and reports the outcomes back through StepFeedback.tool_results.
    tool_calls: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class StepFeedback:
    step_index: int
    actions: list[dict[str, Any]]
    results: list[dict[str, Any]]
    approval: str  # none | approved | denied | timed_out
    approval_note: str | None
    executed: bool
    claim: str | None
    verification: VerificationResult | None
    verified: bool | None
    retry: bool  # a completion claim was rejected; the planner should keep working
    done: (
        bool  # the orchestrator has finished the task; no more turns will be requested
    )
    # Outcomes of this step's MCP tool calls, in the order the planner requested them:
    # {"name": str, "ok": bool, "detail": str}.
    tool_results: list[dict[str, Any]] = field(default_factory=list)


class Planner(Protocol):
    name: str

    async def begin(self, request: TaskRequest, driver: Any) -> None: ...

    async def next_turn(self) -> PlannerTurn: ...

    async def submit(self, feedback: StepFeedback) -> None: ...


class SimPlanner:
    """Plays back a scripted list of turns. ``fail`` aborts the run with a planner error."""

    name = "sim"

    def __init__(self, plan: list[SimTurn]) -> None:
        self._plan = list(plan)
        self._index = 0

    async def begin(self, request: TaskRequest, driver: Any) -> None:
        return None

    async def next_turn(self) -> PlannerTurn:
        if self._index >= len(self._plan):
            raise PlannerExhausted("scripted plan ended before claiming completion")
        turn = self._plan[self._index]
        self._index += 1
        if turn.fail:
            raise PlannerError(turn.fail)
        return PlannerTurn(
            say=turn.say,
            actions=[dict(action) for action in turn.actions],
            claim=turn.done,
            pending_safety_checks=[
                check.model_dump() for check in turn.pending_safety_checks
            ],
        )

    async def submit(self, feedback: StepFeedback) -> None:
        return None


# --------------------------------------------------------------------------------------
# OpenAI Responses API planner
# --------------------------------------------------------------------------------------

PLANNER_INSTRUCTIONS = (
    "You are Zoro Brain, a careful desktop agent controlling a Windows computer through the "
    "`computer` tool.\n"
    "- Start by looking at the screen. Work in small batches of actions and check the screenshot "
    "you receive after each batch to confirm the result before continuing.\n"
    "- Only rely on what you can actually see or verify. If an action did not work, adjust instead "
    "of repeating it blindly.\n"
    "- Some actions need human approval (destructive commands, dangerous key combinations, or "
    "safety checks flagged by the API). The run pauses while a human decides. If a request is "
    "denied or times out, those actions were NOT executed: do not retry them, choose a safe "
    "alternative or explain the blocker.\n"
    "- If the goal is genuinely ambiguous, call `ask_user` with one short question (and optional "
    "answer options) instead of guessing. The task pauses until a human answers or the request "
    "times out; on timeout, make a reasonable assumption and state it in your final claim.\n"
    "- Completion is only accepted through the `report_done` function. Your claim is then checked "
    "independently against the success criteria on the real desktop/filesystem. Never call "
    "`report_done` until you have confirmed that every criterion is actually satisfied.\n"
    "- If the task is blocked or impossible, do not pretend it is finished; explain the blocker "
    "briefly and try another approach.\n"
)

_COMPUTER_TOOL: dict[str, Any] = {"type": "computer"}

_ASK_USER_TOOL: dict[str, Any] = {
    "type": "function",
    "name": "ask_user",
    "description": (
        "Ask the human a clarifying question and wait for their answer. The task pauses "
        "until an answer arrives (or times out). Use it when the goal is ambiguous and a "
        "wrong guess would waste work; do not overuse it for details you can decide yourself."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "question": {
                "type": "string",
                "description": "The question to show the human, phrased so it can be answered in one short sentence.",
            },
            "options": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional short answer choices (0-8) the human can pick from.",
            },
        },
        "required": ["question"],
        "additionalProperties": False,
    },
    "strict": True,
}

_REPORT_DONE_TOOL: dict[str, Any] = {
    "type": "function",
    "name": "report_done",
    "description": (
        "Declare the task complete. The runtime independently verifies every success criterion "
        "before accepting this; false or premature claims are rejected and sent back to you."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "summary": {
                "type": "string",
                "description": "One sentence describing what was actually accomplished and verified.",
            }
        },
        "required": ["summary"],
        "additionalProperties": False,
    },
    "strict": True,
}


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _as_dict(obj: Any) -> dict[str, Any] | None:
    if isinstance(obj, dict):
        return dict(obj)
    dumper = getattr(obj, "model_dump", None)
    if callable(dumper):
        return dumper(exclude_none=True)
    return None


class OpenAIPlanner:
    """Drives the OpenAI Responses API with the batched ``computer`` tool plus ``report_done``.

    ``client`` is an object with an async ``responses.create(**kwargs)`` (normally
    ``openai.AsyncOpenAI``); tests inject a fake.
    """

    name = "openai"

    def __init__(
        self,
        client: Any,
        *,
        model: str,
        timeout_seconds: float = 120.0,
        extra_tools: list[dict[str, Any]] | None = None,
    ) -> None:
        self._client = client
        self._model = model
        self._timeout = timeout_seconds
        # Extra OpenAI-style function tools (e.g. MCP server tools) offered alongside
        # `computer` and `report_done`.
        self._extra_tools = list(extra_tools or [])
        self._driver: Any = None
        self._previous_response_id: str | None = None
        self._pending_inputs: list[dict[str, Any]] = []
        self._pending_computer: list[tuple[str, list[dict[str, str]]]] = []
        self._pending_report: list[str] = []
        self._pending_unknown: list[tuple[str, str]] = []
        # (call_id, tool name) for MCP-style function calls, in the order requested.
        self._pending_mcp: list[tuple[str, str]] = []
        self.turns = 0

    def _tools(self) -> list[dict[str, Any]]:
        return [
            dict(_COMPUTER_TOOL),
            dict(_REPORT_DONE_TOOL),
            dict(_ASK_USER_TOOL),
        ] + [dict(tool) for tool in self._extra_tools]

    async def begin(self, request: TaskRequest, driver: Any) -> None:
        self._driver = driver
        if request.success_criteria:
            criteria = "\n".join(f"- {c.describe()}" for c in request.success_criteria)
        else:
            criteria = "- (none were provided: the run will be marked unverified unless criteria are added)"
        first = (
            f"Task goal:\n{request.goal}\n\n"
            f"Success criteria (checked independently after you call report_done):\n{criteria}\n\n"
            f"Environment: {driver.describe()}\n\n"
            "Begin now: inspect the current screen, then work toward the goal in small verified steps."
        )
        self._pending_inputs = [{"role": "user", "content": first}]
        self._previous_response_id = None

    async def next_turn(self) -> PlannerTurn:
        kwargs: dict[str, Any] = {
            "model": self._model,
            "tools": self._tools(),
            "instructions": PLANNER_INSTRUCTIONS,
            "input": self._pending_inputs,
        }
        if self._previous_response_id:
            kwargs["previous_response_id"] = self._previous_response_id
        self._pending_inputs = []
        try:
            response = await asyncio.wait_for(
                self._client.responses.create(**kwargs), timeout=self._timeout
            )
        except asyncio.TimeoutError as exc:
            raise PlannerError(
                f"OpenAI planner timed out after {self._timeout:g}s"
            ) from exc
        except Exception as exc:  # noqa: BLE001 - normalize SDK/network failures
            raise PlannerError(
                f"OpenAI planner request failed: {type(exc).__name__}: {exc}"
            ) from exc
        self.turns += 1

        error = _field(response, "error")
        status = _field(response, "status")
        if error or status == "failed":
            if error:
                message = str(_field(error, "message") or error)
            else:
                message = "response status is failed"
            raise PlannerError(f"OpenAI response failed: {message}")
        response_id = _field(response, "id")
        if response_id:
            self._previous_response_id = str(response_id)
        output = _field(response, "output", []) or []
        return self._parse(output)

    def _parse(self, output: list[Any]) -> PlannerTurn:
        turn = PlannerTurn()
        texts: list[str] = []
        self._pending_computer = []
        self._pending_report = []
        self._pending_unknown = []
        self._pending_mcp = []

        for item in output:
            item_type = _field(item, "type")
            if item_type == "computer_call":
                call_id = str(_field(item, "call_id") or _field(item, "id") or "")
                raw_actions = _field(item, "actions")
                if raw_actions is None:
                    single = _field(item, "action")
                    raw_actions = [single] if single is not None else []
                actions: list[dict[str, Any]] = []
                for raw in raw_actions:
                    action = _as_dict(raw)
                    if isinstance(action, dict) and isinstance(action.get("type"), str):
                        actions.append(action)
                checks: list[dict[str, str]] = []
                for check in _field(item, "pending_safety_checks") or []:
                    data = _as_dict(check) or {}
                    if data.get("id"):
                        normalized = {
                            "id": str(data["id"]),
                            "code": str(data.get("code") or ""),
                            "message": str(data.get("message") or ""),
                        }
                        checks.append(normalized)
                        if all(
                            existing["id"] != normalized["id"]
                            for existing in turn.pending_safety_checks
                        ):
                            turn.pending_safety_checks.append(normalized)
                if call_id:
                    self._pending_computer.append((call_id, checks))
                turn.actions.extend(actions)

            elif item_type == "function_call":
                name = str(_field(item, "name") or "")
                call_id = str(_field(item, "call_id") or "")
                arguments = _field(item, "arguments")
                if name == "report_done":
                    claim: str | None = None
                    parsed: Any = None
                    if isinstance(arguments, str):
                        try:
                            parsed = json.loads(arguments)
                        except Exception:  # noqa: BLE001
                            parsed = None
                    elif isinstance(arguments, dict):
                        parsed = arguments
                    if isinstance(parsed, dict):
                        claim = str(parsed.get("summary") or "").strip() or None
                    if not claim:
                        claim = (
                            str(arguments).strip() if arguments else ""
                        ) or "Task complete."
                    turn.claim = claim if not turn.claim else f"{turn.claim} {claim}"
                    if call_id:
                        self._pending_report.append(call_id)
                elif name:
                    # An MCP (or other extra function) tool call: parse its arguments
                    # and let the orchestrator execute it.
                    parsed_args: Any = None
                    if isinstance(arguments, str):
                        try:
                            parsed_args = json.loads(arguments)
                        except Exception:  # noqa: BLE001
                            parsed_args = None
                    elif isinstance(arguments, dict):
                        parsed_args = arguments
                    if not isinstance(parsed_args, dict):
                        parsed_args = {}
                    turn.tool_calls.append({"name": name, "arguments": parsed_args})
                    if call_id:
                        self._pending_mcp.append((call_id, name))
                else:
                    self._pending_unknown.append((call_id, name))

            elif item_type == "message":
                for part in _field(item, "content") or []:
                    part_type = _field(part, "type")
                    if part_type in ("output_text", "text"):
                        text = _field(part, "text")
                        if text:
                            texts.append(str(text))

        joined = "\n".join(t.strip() for t in texts if t and t.strip()).strip()
        turn.say = joined or None
        if (
            turn.claim is None
            and not turn.actions
            and not turn.tool_calls
            and not turn.pending_safety_checks
            and not self._pending_report
            and not self._pending_unknown
            and turn.say
        ):
            # A plain-text final answer is a completion claim too, and is verified just as strictly.
            turn.claim = turn.say
        return turn

    async def submit(self, feedback: StepFeedback) -> None:
        items: list[dict[str, Any]] = []

        if self._pending_computer:
            try:
                png = await self._driver.screenshot()
            except Exception as exc:  # noqa: BLE001
                raise PlannerError(
                    f"could not capture a screenshot for the planner: {type(exc).__name__}: {exc}"
                ) from exc
            data_url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
            for call_id, checks in self._pending_computer:
                item: dict[str, Any] = {
                    "type": "computer_call_output",
                    "call_id": call_id,
                    "output": {"type": "computer_screenshot", "image_url": data_url},
                }
                if checks and feedback.approval == "approved" and feedback.executed:
                    item["acknowledged_safety_checks"] = checks
                items.append(item)

        if feedback.approval in ("denied", "timed_out"):
            if feedback.approval == "denied":
                why = "DENIED by the human reviewer"
            else:
                why = "not approved because the approval request timed out"
            note = (
                f" Reviewer note: {feedback.approval_note}"
                if feedback.approval_note
                else ""
            )
            items.append(
                {
                    "role": "user",
                    "content": (
                        f"The requested actions were {why} and were NOT executed.{note} Do not retry the same "
                        "actions; choose a different, safer approach or explain why the task cannot proceed."
                    ),
                }
            )

        for call_id in self._pending_report:
            if feedback.verified is True:
                payload: dict[str, Any] = {"verified": True, "status": "verified"}
            elif feedback.verification is not None:
                payload = {
                    "verified": False,
                    "status": feedback.verification.status,
                    "feedback": feedback.verification.summary,
                }
            else:
                payload = {"verified": False, "status": "unverified"}
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": json.dumps(payload),
                }
            )

        for call_id, name in self._pending_unknown:
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": json.dumps({"error": f"unknown tool: {name}"}),
                }
            )

        for index, (call_id, name) in enumerate(self._pending_mcp):
            if index < len(feedback.tool_results):
                result = feedback.tool_results[index]
                payload = {
                    "ok": bool(result.get("ok", False)),
                    "detail": str(result.get("detail") or ""),
                }
            else:
                payload = {"ok": False, "detail": "no result reported for this call"}
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": json.dumps(payload, ensure_ascii=False),
                }
            )

        if feedback.retry and feedback.verification is not None:
            failed = [c for c in feedback.verification.checks if not c.passed]
            bullets = (
                "\n".join(f"- {c.description}: {c.detail}" for c in failed[:8])
                or f"- {feedback.verification.summary}"
            )
            items.append(
                {
                    "role": "user",
                    "content": (
                        "Independent verification of your completion claim FAILED. The task is NOT complete:\n"
                        f"{bullets}\n"
                        "Fix these issues, confirm the result, then call report_done again only when every "
                        "criterion actually holds."
                    ),
                }
            )

        if not items:
            items.append(
                {
                    "role": "user",
                    "content": "Continue: use the computer tool to make progress toward the goal, or call report_done once every success criterion is verified.",
                }
            )

        self._pending_inputs = items
        self._pending_computer = []
        self._pending_report = []
        self._pending_unknown = []
        self._pending_mcp = []
