"""Gemini planner: drives Gemini models through the OpenAI-compatible chat/completions API.

Gemini's OpenAI compatibility layer (https://aistudio.google.com/docs/openai) supports
``chat.completions`` with function calling, vision (``image_url`` data URIs) and audio,
but NOT the Responses API that :class:`OpenAIPlanner` uses. This planner mirrors the
OpenAI planner's contract (:class:`PlannerTurn`, :class:`StepFeedback`) over
``chat.completions`` so Zoro can run on a Gemini API key with no changes to the
orchestrator.

Usage::

    from openai import AsyncOpenAI
    from zoro_brain.gemini import GeminiPlanner

    client = AsyncOpenAI(
        api_key="GEMINI_API_KEY",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
    )
    planner = GeminiPlanner(client, model="gemini-helium")
"""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

from .models import TaskRequest, VerificationResult
from .planner import PlannerError, PlannerTurn, StepFeedback


_COMPUTER_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "computer",
        "description": (
            "Perform actions on the computer desktop. Each call can contain multiple actions "
            "that execute in order. Supported action types: type, click, double_click, move, "
            "drag, scroll, keypress, wait, screenshot."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "actions": {
                    "type": "array",
                    "description": "Actions to execute, in order.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "type": {
                                "type": "string",
                                "enum": [
                                    "type",
                                    "click",
                                    "double_click",
                                    "move",
                                    "drag",
                                    "scroll",
                                    "keypress",
                                    "wait",
                                    "screenshot",
                                ],
                                "description": "Action type.",
                            },
                            "text": {
                                "type": "string",
                                "description": "Text to type (for type actions).",
                            },
                            "keys": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Keys to press (for keypress actions).",
                            },
                            "x": {
                                "type": "integer",
                                "description": "X coordinate (for click/move actions).",
                            },
                            "y": {
                                "type": "integer",
                                "description": "Y coordinate (for click/move actions).",
                            },
                            "button": {
                                "type": "string",
                                "enum": ["left", "right", "middle"],
                                "description": "Mouse button.",
                            },
                            "dx": {
                                "type": "integer",
                                "description": "Horizontal drag/scroll delta.",
                            },
                            "dy": {
                                "type": "integer",
                                "description": "Vertical drag/scroll delta.",
                            },
                        },
                        "required": ["type"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["actions"],
            "additionalProperties": False,
        },
        "strict": True,
    },
}

_ASK_USER_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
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
    },
}

_REPORT_DONE_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "report_done",
        "description": (
            "Declare the task complete. The runtime independently verifies every success "
            "criterion before accepting this; false or premature claims are rejected and sent back to you."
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
    },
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


def _parse_json_args(arguments: Any) -> Any:
    if isinstance(arguments, str):
        try:
            return json.loads(arguments)
        except Exception:  # noqa: BLE001
            return None
    return arguments


class GeminiPlanner:
    """Drives a Gemini model through the OpenAI-compatible chat/completions API.

    ``client`` is an ``openai.AsyncOpenAI`` instance whose ``base_url`` points at
    ``https://generativelanguage.googleapis.com/v1beta/openai/`` and whose ``api_key``
    is a Gemini API key.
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
        self._extra_tools = list(extra_tools or [])
        self._history: list[dict[str, Any]] = []
        # Pending call IDs captured during _parse, consumed by submit.
        self._pending_computer: list[tuple[str, list[dict[str, str]]]] = []
        self._pending_report: list[str] = []
        self._pending_unknown: list[tuple[str, str]] = []
        self._pending_mcp: list[tuple[str, str]] = []
        self.turns = 0

    def _tools(self) -> list[dict[str, Any]]:
        return [
            dict(_COMPUTER_TOOL),
            dict(_REPORT_DONE_TOOL),
            dict(_ASK_USER_TOOL),
        ] + [dict(tool) for tool in self._extra_tools]

    # ---- lifecycle -----------------------------------------------------------------
    async def begin(self, request: TaskRequest, driver: Any) -> None:
        self._driver = driver
        if request.success_criteria:
            criteria = "\n".join(f"- {c.describe()}" for c in request.success_criteria)
        else:
            criteria = "- (none were provided: the run will be marked unverified unless criteria are added)"
        system = (
            "You are Zoro, a desktop automation agent. You control the computer through "
            "the ``computer`` function tool. Work toward the goal in small verified steps.\n\n"
            f"Task goal:\n{request.goal}\n\n"
            f"Success criteria (checked independently after you call report_done):\n{criteria}\n\n"
            "Rules:\n"
            "- Use at most 5 actions per computer call. Prefer one or two actions per call.\n"
            "- Every `type` action MUST have a non-empty `text` field.\n"
            "- Every `keypress` action MUST have a non-empty `keys` array.\n"
            "- Inspect the current screen first, then act in small steps.\n"
            "- When you believe every criterion is satisfied, call report_done with a "
            "one-sentence summary. The runtime will verify your claim independently.\n"
            "- Do NOT retry the same failed action more than twice."
        )
        self._history = [
            {"role": "system", "content": system},
            {"role": "user", "content": "Begin now."},
        ]

    # ---- main turn -----------------------------------------------------------------
    async def next_turn(self) -> PlannerTurn:
        kwargs: dict[str, Any] = {
            "model": self._model,
            "messages": list(self._history),  # copy: history grows after the call
            "tools": self._tools(),
            "tool_choice": "required",
        }
        try:
            response = await asyncio.wait_for(
                self._client.chat.completions.create(**kwargs), timeout=self._timeout
            )
        except asyncio.TimeoutError as exc:
            raise PlannerError(
                f"Gemini planner timed out after {self._timeout:g}s"
            ) from exc
        except Exception as exc:  # noqa: BLE001 - normalize SDK/network failures
            raise PlannerError(
                f"Gemini planner request failed: {type(exc).__name__}: {exc}"
            ) from exc
        self.turns += 1

        choice = (
            _field(response, "choices", [None])[0]
            if _field(response, "choices")
            else None
        )
        if choice is None:
            raise PlannerError("Gemini response contained no choices.")
        message = _field(choice, "message", {})
        # Store a clean assistant message in history so tool responses can follow it.
        # The chat completions API requires: assistant(tool_calls) -> tool(results).
        # Strip Gemini-specific fields (extra_content/thought_signature) that would
        # confuse the API on follow-up calls.
        self._history.append(self._clean_assistant_message(message))
        return self._parse(message)

    @staticmethod
    def _clean_assistant_message(message: Any) -> dict[str, Any]:
        """Build a clean assistant message dict for conversation history.

        Strips Gemini-specific fields (extra_content, thought_signature) that would
        cause the API to reject the message on follow-up calls.
        """
        content = _field(message, "content", None)
        tool_calls_raw = _field(message, "tool_calls", None) or []
        clean: dict[str, Any] = {"role": "assistant", "content": content}
        if tool_calls_raw:
            clean_tool_calls: list[dict[str, Any]] = []
            for tc in tool_calls_raw:
                tc_dict = _as_dict(tc) or {}
                func = _field(tc_dict, "function", {}) or {}
                clean_tool_calls.append(
                    {
                        "id": str(_field(tc_dict, "id", "") or ""),
                        "type": "function",
                        "function": {
                            "name": str(_field(func, "name", "") or ""),
                            "arguments": str(_field(func, "arguments", "{}") or "{}"),
                        },
                    }
                )
            clean["tool_calls"] = clean_tool_calls
        return clean

    @staticmethod
    def _validate_actions(
        actions: list[dict[str, Any]], max_actions: int = 10
    ) -> list[dict[str, Any]]:
        """Filter and cap actions to prevent runaway loops and invalid actions.

        - Caps at ``max_actions`` per call.
        - Drops ``type`` actions without a valid ``text`` string.
        - Drops ``keypress`` actions without a valid ``keys`` array.
        """
        valid: list[dict[str, Any]] = []
        for action in actions:
            atype = action.get("type", "")
            if atype == "type":
                text = action.get("text")
                if not isinstance(text, str) or not text:
                    continue  # drop: type without valid text
            elif atype == "keypress":
                keys = action.get("keys")
                if not isinstance(keys, list) or not keys:
                    continue  # drop: keypress without valid keys
            valid.append(action)
            if len(valid) >= max_actions:
                break
        return valid

    def _parse(self, message: dict[str, Any]) -> PlannerTurn:
        turn = PlannerTurn()
        content = _field(message, "content", "") or ""
        if content:
            turn.say = str(content).strip() or None

        # Reset pending tracking for this turn.
        self._pending_computer = []
        self._pending_report = []
        self._pending_unknown = []
        self._pending_mcp = []

        tool_calls = _field(message, "tool_calls", []) or []
        for tc in tool_calls:
            tc_dict = _as_dict(tc) or {}
            name = str(_field(tc_dict, "function", {}).get("name", "") or "")
            call_id = str(_field(tc_dict, "id", "") or "")
            arguments = _field(tc_dict, "function", {}).get("arguments", "{}")

            if name == "computer":
                parsed_args = _parse_json_args(arguments)
                actions: list[dict[str, Any]] = []
                if isinstance(parsed_args, dict):
                    raw_actions = parsed_args.get("actions", [])
                    if isinstance(raw_actions, list):
                        for raw in raw_actions:
                            action = _as_dict(raw)
                            if isinstance(action, dict) and isinstance(
                                action.get("type"), str
                            ):
                                actions.append(action)
                # Guard against runaway action lists: cap at 10 per call and
                # drop obviously invalid entries (e.g. `type` without `text`).
                actions = self._validate_actions(actions)
                checks: list[dict[str, str]] = []
                turn.actions.extend(actions)
                if call_id:
                    self._pending_computer.append((call_id, checks))

            elif name == "report_done":
                parsed_args = _parse_json_args(arguments)
                claim: str | None = None
                if isinstance(parsed_args, dict):
                    claim = str(parsed_args.get("summary") or "").strip() or None
                if not claim:
                    claim = str(arguments).strip() if arguments else "Task complete."
                turn.claim = claim
                if call_id:
                    self._pending_report.append(call_id)

            elif name == "ask_user":
                parsed_args = _parse_json_args(arguments)
                if isinstance(parsed_args, dict):
                    turn.tool_calls.append(
                        {
                            "name": "ask_user",
                            "arguments": {
                                "question": parsed_args.get("question", ""),
                                "options": parsed_args.get("options", []),
                            },
                        }
                    )

            elif name:
                parsed_args = _parse_json_args(arguments)
                turn.tool_calls.append(
                    {
                        "name": name,
                        "arguments": parsed_args
                        if isinstance(parsed_args, dict)
                        else {},
                    }
                )
                if call_id:
                    self._pending_mcp.append((call_id, name))

            else:
                self._pending_unknown.append((call_id, name))

        # A plain-text final answer with no tool calls is treated as a completion claim,
        # verified just as strictly as report_done.
        if turn.claim is None and not turn.actions and not turn.tool_calls and turn.say:
            turn.claim = turn.say

        return turn

    # ---- feedback ------------------------------------------------------------------
    async def submit(self, feedback: StepFeedback) -> None:
        items: list[dict[str, Any]] = []

        # ---- computer call outputs (with screenshot) -------------------------------
        if self._pending_computer:
            try:
                png = await self._driver.screenshot()
            except Exception as exc:  # noqa: BLE001
                raise PlannerError(
                    f"could not capture a screenshot for the planner: {type(exc).__name__}: {exc}"
                ) from exc
            data_url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
            for call_id, checks in self._pending_computer:
                items.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": "Actions executed. Current screenshot below.",
                    }
                )
                items.append(
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "Current screen:"},
                            {
                                "type": "image_url",
                                "image_url": {"url": data_url},
                            },
                        ],
                    }
                )

        # ---- approval outcomes ------------------------------------------------------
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
                        f"The requested actions were {why} and were NOT executed.{note} "
                        "Do not retry the same actions; choose a different, safer approach "
                        "or explain why the task cannot proceed."
                    ),
                }
            )

        # ---- report_done verification ----------------------------------------------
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
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": json.dumps(payload),
                }
            )

        # ---- unknown tools ----------------------------------------------------------
        for call_id, name in self._pending_unknown:
            items.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": json.dumps({"error": f"unknown tool: {name}"}),
                }
            )

        # ---- MCP tool results -------------------------------------------------------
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
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": json.dumps(payload, ensure_ascii=False),
                }
            )

        # ---- verification failure feedback ------------------------------------------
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

        # ---- default nudge ----------------------------------------------------------
        if not items:
            items.append(
                {
                    "role": "user",
                    "content": (
                        "Continue: use the computer tool to make progress toward the goal, "
                        "or call report_done once every success criterion is verified."
                    ),
                }
            )

        # Append feedback as chat messages (Gemini/chat-completions conversation history).
        for item in items:
            self._history.append(item)

        # Clear pending tracking.
        self._pending_computer = []
        self._pending_report = []
        self._pending_unknown = []
        self._pending_mcp = []


# GeminiPlanner is a provider-agnostic chat.completions planner: it drives any
# endpoint that speaks the OpenAI chat.completions surface with function calling
# (Gemini, OpenRouter, Ollama/local, ...). This alias makes that explicit where
# the orchestrator routes planners.
ChatCompletionsPlanner = GeminiPlanner
