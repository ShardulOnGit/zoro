"""Provider detection: which API surface the active connection speaks.

The brain supports several model providers, and they need different planner /
criteria-suggester implementations because they expose different API surfaces:

| Provider         | API surface                     | Planner (alias)              |
|------------------|---------------------------------|------------------------------|
| OpenAI           | Responses API (+ computer tool) | ``OpenAIPlanner``            |
| Gemini           | ``chat.completions``            | ``ChatCompletionsPlanner``   |
| OpenRouter       | ``chat.completions``            | ``ChatCompletionsPlanner``   |
| Ollama / local   | ``chat.completions``            | ``ChatCompletionsPlanner``   |
| Anthropic        | Messages API                    | ``AnthropicPlanner``         |
| demo             | none (scripted)                 | ``SimPlanner``               |

``GeminiPlanner`` is a provider-agnostic ``chat.completions`` planner (exported
under the clearer alias ``ChatCompletionsPlanner``), so Gemini, OpenRouter and
Ollama/local all share one implementation. This module maps a connection to the
right planner so the orchestrator never has to guess.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from .connections import OpenAICredentials, is_gemini

# Provider kinds.
OPENAI = "openai"
GEMINI = "gemini"
OPENROUTER = "openrouter"
OLLAMA = "ollama"
ANTHROPIC = "anthropic"
DEMO = "demo"

# Providers whose planner + criteria suggester speak chat.completions.
_CHAT_COMPLETIONS_PROVIDERS = frozenset({GEMINI, OPENROUTER, OLLAMA})

# Hostnames that indicate a local (Ollama / LM Studio / other) server.
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})


def _host_of(base_url: str) -> str:
    """Lowercased hostname of ``base_url`` ("" when it cannot be parsed)."""
    try:
        return (urlsplit(base_url).hostname or "").lower()
    except ValueError:
        return ""


def detect_provider(creds: OpenAICredentials) -> str:
    """Best-effort detection of the API surface for the active connection.

    Explicit host / model signals win; then local servers; OpenAI is the default
    (the historical behaviour). Never raises.
    """
    if is_gemini(creds):
        return GEMINI
    base = (creds.base_url or "").lower()
    model = (creds.planner_model or "").lower()
    kind = (creds.kind or "").lower()
    if kind == DEMO:
        return DEMO
    if "anthropic.com" in base or model.startswith("claude"):
        return ANTHROPIC
    if "openrouter.ai" in base:
        return OPENROUTER
    if _host_of(base) in _LOCAL_HOSTS:
        return OLLAMA
    return OPENAI


def uses_chat_completions(creds: OpenAICredentials) -> bool:
    """True when the planner + criteria suggester should use the generic
    chat.completions implementations (Gemini, OpenRouter, Ollama/local)."""
    return detect_provider(creds) in _CHAT_COMPLETIONS_PROVIDERS


def is_anthropic(creds: OpenAICredentials) -> bool:
    """True when the connection speaks the Anthropic Messages API."""
    return detect_provider(creds) == ANTHROPIC


def is_local(creds: OpenAICredentials) -> bool:
    """True for a local server (Ollama / LM Studio / other loopback endpoint).

    Local Ollama-style servers do not require a real API key; the brain supplies a
    placeholder so the OpenAI SDK client can be constructed.
    """
    return detect_provider(creds) == OLLAMA


__all__ = [
    "ANTHROPIC",
    "DEMO",
    "GEMINI",
    "OLLAMA",
    "OPENAI",
    "OPENROUTER",
    "detect_provider",
    "is_anthropic",
    "is_local",
    "uses_chat_completions",
]
