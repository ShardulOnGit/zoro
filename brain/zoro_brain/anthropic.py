"""Anthropic (Claude) planner: drives Anthropic models through the Messages API over httpx.

Anthropic's Messages API (https://docs.anthropic.com/en/api/messages) is a THIRD surface,
distinct from both the OpenAI Responses API (:class:`OpenAIPlanner`) and the
OpenAI-compatible chat/completions layer (:class:`GeminiPlanner`): it uses a top-level
``system`` string, ``input_schema`` tool definitions, ``tool_use``/``tool_result``
content blocks, and a required ``max_tokens``. This planner mirrors the planner
contract (:class:`PlannerTurn`, :class:`StepFeedback`) over plain ``httpx`` so Zoro can
run on an Anthropic API key with no changes to the orchestrator and no new dependencies
(the ``anthropic`` SDK is deliberately NOT used).

Usage::

    import httpx
    from zoro_brain.anthropic import AnthropicPlanner

    client = httpx.AsyncClient()
    planner = AnthropicPlanner(client, model="claude-sonnet-4-5", api_key="sk-ant-...")
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
from typing import Any

from .gemini import (
    _ASK_USER_TOOL as _GEMINI_ASK_USER_TOOL,
)
from .gemini import (
    _COMPUTER_TOOL as _GEMINI_COMPUTER_TOOL,
)
from .gemini import (
    _REPORT_DONE_TOOL as _GEMINI_REPORT_DONE_TOOL,
)
from .models import Criterion, TaskRequest
from .planner import PlannerError, PlannerTurn, StepFeedback
from .voice import _CRITERIA_INSTRUCTIONS, parse_criteria_payload


_ANTHROPIC_VERSION = "2023-06-01"
_DEFAULT_BASE_URL = "https://api.anthropic.com"


def _openai_tool_to_anthropic(tool: dict[str, Any]) -> dict[str, Any]:
    """Convert an OpenAI-format function tool to Anthropic's tool format.

    ``{"type":"function","function":{"name","description","parameters"}}`` becomes
    ``{"name","description","input_schema"}``. OpenAI-only keys such as ``strict``
    are dropped.
    """
    func = tool.get("function") if isinstance(tool.get("function"), dict) else tool
    parameters = func.get("parameters")
    if not isinstance(parameters, dict):
        parameters = {"type": "object", "properties": {}}
    return {
        "name": str(func.get("name", "") or ""),
        "description": str(func.get("description", "") or ""),
        "input_schema": parameters,
    }


def _as_anthropic_tool(openai_tool: dict[str, Any]) -> dict[str, Any]:
    """Anthropic-format tool built from a Gemini-style OpenAI tool definition."""
    return _openai_tool_to_anthropic(openai_tool)


_COMPUTER_TOOL_ANTHROPIC: dict[str, Any] = _as_anthropic_tool(_GEMINI_COMPUTER_TOOL)
_REPORT_DONE_TOOL_ANTHROPIC: dict[str, Any] = _as_anthropic_tool(
    _GEMINI_REPORT_DONE_TOOL
)
_ASK_USER_TOOL_ANTHROPIC: dict[str, Any] = _as_anthropic_tool(_GEMINI_ASK_USER_TOOL)


def _error_message(payload: Any, fallback: str) -> str:
    """Extract the human-readable message from an Anthropic error response body."""
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            message = error.get("message")
            if isinstance(message, str) and message.strip():
                return message.strip()
        elif isinstance(error, str) and error.strip():
            return error.strip()
    return fallback


def _strip_fences(text: str) -> str:
    """Remove surrounding markdown code fences (```json ... ```) from model output."""
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    body = stripped[3:]
    if body[:4].lower() == "json":
        body = body[4:]
    if body.endswith("```"):
        body = body[:-3]
    return body.strip()


class AnthropicPlanner:
    """Drives a Claude model through the Anthropic Messages API over plain httpx.

    ``client`` is an httpx-like object supporting
    ``await client.post(url, *, json=None, headers=None)`` where the response has an
    int ``status_code`` and a SYNC ``json()`` method returning a dict. Tests inject a
    fake; production passes ``httpx.AsyncClient``.
    """

    name = "anthropic"

    def __init__(
        self,
        client: Any,
        *,
        model: str,
        api_key: str,
        base_url: str = _DEFAULT_BASE_URL,
        timeout_seconds: float = 120.0,
        extra_tools: list[dict[str, Any]] | None = None,
    ) -> None:
        self._client = client
        self._model = model
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds
        # Extra OpenAI-style function tools (e.g. MCP server tools) offered alongside
        # `computer` and `report_done`; converted to Anthropic format on each request.
        self._extra_tools = list(extra_tools or [])
        self._driver: Any = None
        self._system = ""
        self._messages: list[dict[str, Any]] = []
        # Pending call IDs captured during parsing, consumed by submit.
        self._pending_computer: list[tuple[str, list[dict[str, str]]]] = []
        self._pending_report: list[str] = []
        self._pending_mcp: list[tuple[str, str]] = []
        self.turns = 0

    def _tools(self) -> list[dict[str, Any]]:
        return [
            dict(_COMPUTER_TOOL_ANTHROPIC),
            dict(_REPORT_DONE_TOOL_ANTHROPIC),
            dict(_ASK_USER_TOOL_ANTHROPIC),
        ] + [_openai_tool_to_anthropic(tool) for tool in self._extra_tools]

    def _headers(self) -> dict[str, str]:
        return {
            "x-api-key": self._api_key,
            "anthropic-version": _ANTHROPIC_VERSION,
            "content-type": "application/json",
        }

    # ---- lifecycle -----------------------------------------------------------------
    async def begin(self, request: TaskRequest, driver: Any) -> None:
        self._driver = driver
        if request.success_criteria:
            criteria = "\n".join(f"- {c.describe()}" for c in request.success_criteria)
        else:
            criteria = "- (none were provided: the run will be marked unverified unless criteria are added)"
        # Anthropic uses a top-level `system` string, not a system message.
        self._system = (
            "You are Zoro, a desktop automation agent. You control the computer through "
            "the ``computer`` tool. Work toward the goal in small verified steps.\n\n"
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
        self._messages = [
            {
                "role": "user",
                "content": (
                    f"Environment: {driver.describe()}\n\n"
                    "Begin now: inspect the current screen, then work toward the goal "
                    "in small verified steps."
                ),
            }
        ]

    # ---- main turn -----------------------------------------------------------------
    async def next_turn(self) -> PlannerTurn:
        body: dict[str, Any] = {
            "model": self._model,
            "max_tokens": 4096,
            "system": self._system,
            "messages": list(self._messages),  # copy: history grows after the call
            "tools": self._tools(),
            "tool_choice": {"type": "any"},
        }
        url = f"{self._base_url}/v1/messages"
        try:
            resp = await asyncio.wait_for(
                self._client.post(url, json=body, headers=self._headers()),
                timeout=self._timeout,
            )
        except asyncio.TimeoutError as exc:
            raise PlannerError(
                f"Anthropic planner timed out after {self._timeout:g}s"
            ) from exc
        except Exception as exc:  # noqa: BLE001 - normalize transport failures
            raise PlannerError(
                f"Anthropic planner request failed: {type(exc).__name__}: {exc}"
            ) from exc
        self.turns += 1

        status_code = getattr(resp, "status_code", 200)
        if status_code != 200:
            try:
                payload = resp.json()
            except Exception:  # noqa: BLE001 - error body may not be JSON
                payload = None
            message = _error_message(
                payload, f"Anthropic API returned HTTP {status_code}"
            )
            raise PlannerError(f"Anthropic API error: {message}")

        try:
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise PlannerError(
                f"Anthropic planner response was not valid JSON: {exc}"
            ) from exc
        content = payload.get("content") if isinstance(payload, dict) else None
        if not isinstance(content, list):
            raise PlannerError("Anthropic response contained no content blocks.")
        return self._parse(content)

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

    def _parse(self, content: list[Any]) -> PlannerTurn:
        """Turn Anthropic content blocks into a PlannerTurn and record history."""
        turn = PlannerTurn()
        texts: list[str] = []
        # Keep only the blocks the API expects back in the assistant message.
        assistant_blocks: list[dict[str, Any]] = []
        self._pending_computer = []
        self._pending_report = []
        self._pending_mcp = []

        for block in content:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type == "text":
                text = block.get("text")
                if isinstance(text, str) and text.strip():
                    texts.append(text.strip())
                assistant_blocks.append(dict(block))
            elif block_type == "tool_use":
                assistant_blocks.append(dict(block))
                name = str(block.get("name", "") or "")
                call_id = str(block.get("id", "") or "")
                tool_input = block.get("input")
                if not isinstance(tool_input, dict):
                    tool_input = {}

                if name == "computer":
                    raw_actions = tool_input.get("actions", [])
                    actions: list[dict[str, Any]] = []
                    if isinstance(raw_actions, list):
                        for raw in raw_actions:
                            if isinstance(raw, dict) and isinstance(
                                raw.get("type"), str
                            ):
                                actions.append(raw)
                    # Guard against runaway action lists: cap at 10 per call and
                    # drop obviously invalid entries (e.g. `type` without `text`).
                    actions = self._validate_actions(actions)
                    turn.actions.extend(actions)
                    if call_id:
                        self._pending_computer.append((call_id, []))
                elif name == "report_done":
                    claim = str(tool_input.get("summary") or "").strip() or None
                    if not claim:
                        claim = "Task complete."
                    turn.claim = claim
                    if call_id:
                        self._pending_report.append(call_id)
                elif name == "ask_user":
                    turn.tool_calls.append(
                        {
                            "name": "ask_user",
                            "arguments": {
                                "question": tool_input.get("question", ""),
                                "options": tool_input.get("options", []),
                            },
                        }
                    )
                elif name:
                    # An MCP (or other extra) tool call: the orchestrator executes it
                    # and reports the outcome back through StepFeedback.tool_results.
                    turn.tool_calls.append({"name": name, "arguments": tool_input})
                    if call_id:
                        self._pending_mcp.append((call_id, name))

        turn.say = "\n".join(texts).strip() or None
        # Store the assistant message so tool_results can follow it.
        if not assistant_blocks:
            assistant_blocks = [{"type": "text", "text": turn.say or ""}]
        self._messages.append({"role": "assistant", "content": assistant_blocks})

        # A plain-text final answer with no tool calls is treated as a completion
        # claim, verified just as strictly as report_done.
        if turn.claim is None and not turn.actions and not turn.tool_calls and turn.say:
            turn.claim = turn.say

        return turn

    # ---- feedback ------------------------------------------------------------------
    async def submit(self, feedback: StepFeedback) -> None:
        # ---- computer call results (with screenshot) --------------------------------
        if self._pending_computer:
            try:
                png = await self._driver.screenshot()
            except Exception as exc:  # noqa: BLE001
                raise PlannerError(
                    f"could not capture a screenshot for the planner: {type(exc).__name__}: {exc}"
                ) from exc
            image_block = {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": "image/png",
                    "data": base64.b64encode(png).decode("ascii"),
                },
            }
            first = True
            for call_id, _checks in self._pending_computer:
                content: list[dict[str, Any]] = [
                    {
                        "type": "tool_result",
                        "tool_use_id": call_id,
                        "content": "Actions executed.",
                    }
                ]
                if first:
                    content.append(image_block)
                    first = False
                self._messages.append({"role": "user", "content": content})

        # ---- approval outcomes -------------------------------------------------------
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
            self._messages.append(
                {
                    "role": "user",
                    "content": (
                        f"The requested actions were {why} and were NOT executed.{note} "
                        "Do not retry the same actions; choose a different, safer approach "
                        "or explain why the task cannot proceed."
                    ),
                }
            )

        # ---- report_done verification ------------------------------------------------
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
            self._messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": call_id,
                            "content": json.dumps(payload),
                        }
                    ],
                }
            )

        # ---- MCP tool results ----------------------------------------------------------
        for index, (call_id, _name) in enumerate(self._pending_mcp):
            if index < len(feedback.tool_results):
                result = feedback.tool_results[index]
                payload = {
                    "ok": bool(result.get("ok", False)),
                    "detail": str(result.get("detail") or ""),
                }
            else:
                payload = {"ok": False, "detail": "no result reported for this call"}
            self._messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": call_id,
                            "content": json.dumps(payload, ensure_ascii=False),
                        }
                    ],
                }
            )

        # ---- verification failure feedback ----------------------------------------------
        if feedback.retry and feedback.verification is not None:
            failed = [c for c in feedback.verification.checks if not c.passed]
            bullets = (
                "\n".join(f"- {c.description}: {c.detail}" for c in failed[:8])
                or f"- {feedback.verification.summary}"
            )
            self._messages.append(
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

        # ---- default nudge -----------------------------------------------------------------
        if (
            not self._pending_computer
            and not self._pending_report
            and not self._pending_mcp
            and feedback.approval not in ("denied", "timed_out")
            and not (feedback.retry and feedback.verification is not None)
        ):
            self._messages.append(
                {
                    "role": "user",
                    "content": (
                        "Continue: use the computer tool to make progress toward the goal, "
                        "or call report_done once every success criterion is verified."
                    ),
                }
            )

        # Clear pending tracking.
        self._pending_computer = []
        self._pending_report = []
        self._pending_mcp = []


class AnthropicCriteriaSuggester:
    """Ask a Claude model for independently checkable file criteria for a goal."""

    def __init__(
        self,
        client: Any,
        *,
        model: str,
        api_key: str,
        workspace: str | None = None,
        timeout_seconds: float = 45.0,
        base_url: str = _DEFAULT_BASE_URL,
    ) -> None:
        self._client = client
        self.model = model
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.workspace = workspace
        self.timeout_seconds = timeout_seconds

    async def suggest(self, goal: str) -> list[Criterion]:
        workspace = self.workspace or os.getcwd()
        body: dict[str, Any] = {
            "model": self.model,
            "max_tokens": 2048,
            "system": _CRITERIA_INSTRUCTIONS.format(workspace=workspace),
            "messages": [
                {
                    "role": "user",
                    "content": (
                        f"Goal: {goal}\n\nRespond with ONLY a JSON object of the form "
                        '{"criteria": [...]} where each item has type, path, text. '
                        "No markdown, no code fences."
                    ),
                }
            ],
        }
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": _ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        url = f"{self.base_url}/v1/messages"
        try:
            resp = await asyncio.wait_for(
                self._client.post(url, json=body, headers=headers),
                timeout=self.timeout_seconds,
            )
        except asyncio.TimeoutError as exc:
            raise TimeoutError(
                f"criteria suggestion timed out after {self.timeout_seconds:g}s"
            ) from exc
        except Exception as exc:  # noqa: BLE001 - normalize transport failures
            raise RuntimeError(
                f"criteria suggestion failed: {type(exc).__name__}: {exc}"
            ) from exc

        status_code = getattr(resp, "status_code", 200)
        try:
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                f"criteria suggestion response was not valid JSON: {exc}"
            ) from exc
        if status_code != 200:
            message = _error_message(
                payload, f"Anthropic API returned HTTP {status_code}"
            )
            raise RuntimeError(f"criteria suggestion failed: {message}")

        content = payload.get("content") if isinstance(payload, dict) else None
        texts: list[str] = []
        if isinstance(content, list):
            for block in content:
                if (
                    isinstance(block, dict)
                    and block.get("type") == "text"
                    and isinstance(block.get("text"), str)
                ):
                    texts.append(block["text"])
        return parse_criteria_payload(_strip_fences("\n".join(texts)))

    async def aclose(self) -> None:
        return None
