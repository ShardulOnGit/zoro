"""Orchestrator provider-routing tests.

Prove the active connection drives the right planner: Anthropic -> AnthropicPlanner,
Gemini/OpenRouter/Ollama -> the shared ChatCompletionsPlanner, everything else ->
OpenAIPlanner. Each test monkeypatches the planner classes with spies that record
which one was constructed (and raise the handled PlannerExhausted so the task ends
cleanly), plus dummy client getters, then submits a task through the real API.
"""

from __future__ import annotations

import time

import zoro_brain.orchestrator as orch
from zoro_brain.config import Settings


def _install_planner_spies(monkeypatch) -> list[str]:
    """Replace the three planner classes with recorders; return the shared log."""
    chosen: list[str] = []

    def make_spy(name: str):
        class Spy:
            def __init__(self, client, **kwargs):
                chosen.append(name)

            async def begin(self, request, driver):
                return None

            async def next_turn(self):
                raise orch.PlannerExhausted("routing-spy")

            async def submit(self, feedback):
                return None

        Spy.name = name
        return Spy

    monkeypatch.setattr(orch, "AnthropicPlanner", make_spy("anthropic"))
    monkeypatch.setattr(orch, "ChatCompletionsPlanner", make_spy("chat"))
    monkeypatch.setattr(orch, "OpenAIPlanner", make_spy("openai"))
    return chosen


def _observe_routing(
    make_client, monkeypatch, settings: Settings, task_body: dict
) -> list[str]:
    chosen = _install_planner_spies(monkeypatch)
    client, orch_inst = make_client(app_settings=settings)

    async def dummy_openai_client():
        return object()

    async def dummy_anthropic_client(creds):
        return object()

    monkeypatch.setattr(orch_inst, "_get_openai_client", dummy_openai_client)
    monkeypatch.setattr(orch_inst, "_get_anthropic_client", dummy_anthropic_client)

    resp = client.post("/v1/tasks", json=task_body)
    assert resp.status_code == 201, resp.text
    task_id = resp.json()["task"]["id"]

    deadline = time.time() + 15
    while time.time() < deadline:
        status = client.get(f"/v1/tasks/{task_id}").json()["status"]
        if status in ("failed", "completed", "unverified", "cancelled"):
            break
        time.sleep(0.05)
    return chosen


_TASK = {
    "goal": "do a thing",
    "planner": "openai",
    "desktop": "sim",
    "success_criteria": [{"type": "file_exists", "path": "x.txt"}],
}


def test_routes_anthropic_to_anthropic_planner(make_client, monkeypatch):
    settings = Settings(
        companion_url=None,
        openai_api_key="sk-ant-test",
        openai_base_url="https://api.anthropic.com",
        model="claude-sonnet-4",
    )
    chosen = _observe_routing(make_client, monkeypatch, settings, dict(_TASK))
    assert chosen == ["anthropic"]


def test_routes_openrouter_to_chat_completions_planner(make_client, monkeypatch):
    settings = Settings(
        companion_url=None,
        openai_api_key="sk-or-test",
        openai_base_url="https://openrouter.ai/api/v1",
        model="openai/gpt-4o",
    )
    chosen = _observe_routing(make_client, monkeypatch, settings, dict(_TASK))
    assert chosen == ["chat"]


def test_routes_ollama_local_keyless_to_chat_completions_planner(
    make_client, monkeypatch
):
    # A local Ollama-style server needs no API key, but must still route to the
    # shared chat.completions planner.
    settings = Settings(
        companion_url=None,
        openai_api_key=None,
        openai_base_url="http://localhost:11434/v1",
        model="llama3",
    )
    chosen = _observe_routing(make_client, monkeypatch, settings, dict(_TASK))
    assert chosen == ["chat"]


def test_routes_gemini_to_chat_completions_planner(make_client, monkeypatch):
    settings = Settings(
        companion_url=None,
        openai_api_key="gemini-key",
        openai_base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        model="gemini-2.5-flash",
    )
    chosen = _observe_routing(make_client, monkeypatch, settings, dict(_TASK))
    assert chosen == ["chat"]


def test_routes_openai_to_openai_planner(make_client, monkeypatch):
    settings = Settings(
        companion_url=None,
        openai_api_key="sk-test",
        openai_base_url="https://api.openai.com/v1",
        model="gpt-4o",
    )
    chosen = _observe_routing(make_client, monkeypatch, settings, dict(_TASK))
    assert chosen == ["openai"]
