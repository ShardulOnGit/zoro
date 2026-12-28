from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from zoro_brain.app import create_app  # noqa: E402
from zoro_brain.config import Settings  # noqa: E402


class RecordingPet:
    """Test double for the companion pet that records every reaction."""

    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[dict[str, object]] = []
        self.fail = fail
        self.closed = False

    async def react(
        self, animation, speech=None, *, duration_ms=None, priority=None
    ) -> bool:
        self.calls.append(
            {
                "animation": animation,
                "speech": speech,
                "duration_ms": duration_ms,
                "priority": priority,
            }
        )
        if self.fail:
            raise RuntimeError("companion is unreachable")
        return True

    async def aclose(self) -> None:
        self.closed = True

    @property
    def animations(self) -> list[str]:
        return [str(call["animation"]) for call in self.calls]


@pytest.fixture
def pet() -> RecordingPet:
    return RecordingPet()


@pytest.fixture
def settings() -> Settings:
    return Settings(companion_url=None, openai_api_key=None)


@pytest.fixture
def make_client(settings, pet):
    """Factory that builds a started TestClient plus its Orchestrator (cleaned up afterwards)."""
    clients: list[TestClient] = []

    def _make(*, app_settings: Settings | None = None, pet_override=None, **kwargs):
        app = create_app(
            app_settings or settings,
            pet=pet if pet_override is None else pet_override,
            **kwargs,
        )
        client = TestClient(
            app,
            base_url="http://127.0.0.1:7790",
            headers={"host": "127.0.0.1:7790"},
        )
        client.__enter__()
        clients.append(client)
        return client, app.state.orchestrator

    yield _make
    for client in clients:
        client.__exit__(None, None, None)


@pytest.fixture
def client(make_client):
    test_client, _orch = make_client()
    return test_client
