"""Provider-detection tests: which API surface each connection speaks."""

from __future__ import annotations

from zoro_brain.connections import OpenAICredentials
from zoro_brain.providers import (
    ANTHROPIC,
    DEMO,
    GEMINI,
    OLLAMA,
    OPENAI,
    OPENROUTER,
    detect_provider,
    is_anthropic,
    is_local,
    uses_chat_completions,
)


def _creds(**kwargs) -> OpenAICredentials:
    return OpenAICredentials(**kwargs)


# ---- detect_provider ------------------------------------------------------------


def test_detect_gemini_by_base_url():
    c = _creds(
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        planner_model="gemini-2.5-flash",
    )
    assert detect_provider(c) == GEMINI


def test_detect_gemini_by_model_name():
    # No base URL, but a gemini* planner model is enough.
    c = _creds(base_url=None, planner_model="gemini-2.5-pro")
    assert detect_provider(c) == GEMINI


def test_detect_openrouter():
    c = _creds(base_url="https://openrouter.ai/api/v1", planner_model="openai/gpt-4o")
    assert detect_provider(c) == OPENROUTER


def test_detect_ollama_localhost():
    c = _creds(base_url="http://localhost:11434/v1", planner_model="llama3")
    assert detect_provider(c) == OLLAMA


def test_detect_local_127():
    c = _creds(base_url="http://127.0.0.1:11434/v1", planner_model="mistral")
    assert detect_provider(c) == OLLAMA


def test_detect_anthropic_by_base_url():
    c = _creds(base_url="https://api.anthropic.com", planner_model="claude-sonnet-4")
    assert detect_provider(c) == ANTHROPIC


def test_detect_anthropic_by_model_name():
    c = _creds(base_url=None, planner_model="claude-3-5-sonnet")
    assert detect_provider(c) == ANTHROPIC


def test_detect_openai_default():
    c = _creds(base_url="https://api.openai.com/v1", planner_model="gpt-6.1-terra")
    assert detect_provider(c) == OPENAI


def test_detect_openai_when_no_base_url():
    c = _creds(base_url=None, planner_model="gpt-4o")
    assert detect_provider(c) == OPENAI


def test_detect_demo_kind():
    c = _creds(kind="demo")
    assert detect_provider(c) == DEMO


def test_detect_handles_malformed_base_url_without_raising():
    c = _creds(base_url="not a url", planner_model="gpt")
    assert detect_provider(c) == OPENAI


def test_detect_empty_creds_defaults_to_openai():
    assert detect_provider(_creds()) == OPENAI


# ---- predicate helpers ----------------------------------------------------------


def test_uses_chat_completions_true_for_gemini_openrouter_ollama():
    assert (
        uses_chat_completions(
            _creds(
                base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
                planner_model="gemini-2.5-flash",
            )
        )
        is True
    )
    assert (
        uses_chat_completions(
            _creds(base_url="https://openrouter.ai/api/v1", planner_model="x")
        )
        is True
    )
    assert (
        uses_chat_completions(
            _creds(base_url="http://localhost:11434/v1", planner_model="llama3")
        )
        is True
    )


def test_uses_chat_completions_false_for_anthropic_and_openai():
    assert (
        uses_chat_completions(
            _creds(base_url="https://api.anthropic.com", planner_model="claude")
        )
        is False
    )
    assert (
        uses_chat_completions(
            _creds(base_url="https://api.openai.com/v1", planner_model="gpt")
        )
        is False
    )


def test_is_anthropic():
    assert (
        is_anthropic(
            _creds(base_url="https://api.anthropic.com", planner_model="claude")
        )
        is True
    )
    assert (
        is_anthropic(_creds(base_url="https://api.openai.com/v1", planner_model="gpt"))
        is False
    )


def test_is_local():
    assert (
        is_local(_creds(base_url="http://localhost:11434/v1", planner_model="llama3"))
        is True
    )
    assert (
        is_local(_creds(base_url="https://api.openai.com/v1", planner_model="gpt"))
        is False
    )
    assert is_local(_creds()) is False


def test_chat_completions_planner_alias_is_gemini_planner():
    # ChatCompletionsPlanner is the provider-agnostic alias for GeminiPlanner, so
    # OpenRouter / Ollama / Gemini all share one planner implementation.
    from zoro_brain.gemini import ChatCompletionsPlanner, GeminiPlanner

    assert ChatCompletionsPlanner is GeminiPlanner
