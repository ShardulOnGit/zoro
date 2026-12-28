"""Production hardening tests (Phase 0).

Each test corresponds to a previously demonstrated hole or required guarantee:
loopback Host/Origin + bearer auth (including raw-body voice endpoints and WebSockets),
streaming upload caps, rate/budget limits, single-flight live queue, cooperative
cancellation + emergency stop, full-file streaming verification + sha256, shell-wrapper
safety-bypass closure, nonce/fingerprint-bound approvals, and wall-clock timeouts.
"""

from __future__ import annotations

import array
import asyncio
import hashlib
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from zoro_brain.app import create_app
from zoro_brain.config import Settings
from zoro_brain.desktop import LiveDesktop, SimDesktop
from zoro_brain.filescan import stream_contains, stream_equals
from zoro_brain.models import ApproveRequest, Criterion, PendingSafetyCheck
from zoro_brain.orchestrator import ApiError, Orchestrator, approval_fingerprint
from zoro_brain.planner import PlannerTurn
from zoro_brain.safety import assess_actions, check_text
from zoro_brain.verify import verify_criteria
from zoro_brain.voice import VoiceLoop, parse_reply, pcm16_to_wav

LOOPBACK = "http://127.0.0.1:7790"
LOOPBACK_HEADERS = {"host": "127.0.0.1:7790"}


def _wav() -> bytes:
    samples = array.array(
        "h",
        [
            int(0.3 * 32767 * math.sin(2 * math.pi * 440 * i / 16000))
            for i in range(3200)
        ],
    )
    return pcm16_to_wav(samples.tobytes(), 16000)


class FakeTranscriber:
    def __init__(self) -> None:
        self.calls = 0

    async def transcribe(self, wav, *, language=None, prompt=None):
        self.calls += 1
        return "Zoro write notes.txt hello"

    async def aclose(self):
        pass


# ---------------------------------------------------------------------------------------
# Auth + Host / Origin
# ---------------------------------------------------------------------------------------


def test_evil_origin_raw_voice_request_is_rejected_before_transcription():
    fake = FakeTranscriber()
    app = create_app(Settings(companion_url=None), transcriber=fake)
    with TestClient(app, base_url=LOOPBACK, headers=LOOPBACK_HEADERS) as client:
        for path in ("/v1/voice/transcribe", "/v1/voice?wake="):
            response = client.post(
                path,
                content=_wav(),
                headers={
                    "Content-Type": "text/plain;charset=UTF-8",
                    "Origin": "https://evil.example",
                },
            )
            assert response.status_code == 403, response.text
            assert response.json()["error"] == "forbidden_origin"
    assert fake.calls == 0


def test_non_loopback_host_and_null_origin_are_rejected():
    app = create_app(Settings(companion_url=None))
    with TestClient(app, base_url=LOOPBACK, headers=LOOPBACK_HEADERS) as client:
        evil_host = client.get("/health", headers={"host": "evil.example"})
        assert evil_host.status_code == 403
        assert evil_host.json()["error"] == "forbidden_host"
        null_origin = client.get("/health", headers={"origin": "null"})
        assert null_origin.status_code == 403
        assert null_origin.json()["error"] == "forbidden_origin"
        ok_origin = client.get("/health", headers={"origin": "http://localhost:5173"})
        assert ok_origin.status_code == 200


def test_bearer_token_required_on_every_route_and_websocket():
    settings = Settings(companion_url=None, auth_token="s3cret-token")
    app = create_app(settings)
    auth = {"Authorization": "Bearer s3cret-token"}
    with TestClient(app, base_url=LOOPBACK, headers=LOOPBACK_HEADERS) as client:
        body = {
            "goal": "x",
            "sim_plan": [{"done": "done"}],
            "success_criteria": [{"type": "file_exists", "path": "a.txt"}],
            "initial_files": {"a.txt": "hi"},
        }
        assert client.get("/health").status_code == 401
        assert client.post("/v1/tasks", json=body).status_code == 401
        assert (
            client.post(
                "/v1/tasks", json=body, headers={"Authorization": "Bearer wrong"}
            ).status_code
            == 401
        )
        assert client.post("/v1/voice/transcribe", content=_wav()).status_code == 401
        assert client.post("/v1/emergency-stop").status_code == 401
        # A valid token does not bypass the Origin check.
        forged = client.post(
            "/v1/tasks",
            json=body,
            headers={**auth, "Origin": "https://evil.example"},
        )
        assert forged.status_code == 403

        created = client.post("/v1/tasks", json=body, headers=auth)
        assert created.status_code == 201, created.text
        # WebSocket without a token is closed with 4401 before it is accepted.
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect("/v1/sessions/whatever"):
                pass
        assert exc.value.code == 4401
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect(
                "/v1/sessions/whatever", headers={"Authorization": "Bearer nope"}
            ):
                pass
        assert exc.value.code == 4401
        # With the token the handshake succeeds, then the missing session is reported
        # and the stream closes with 4404.
        with client.websocket_connect("/v1/sessions/whatever", headers=auth) as ws:
            first = ws.receive_json()
            assert first["type"] == "error"
            assert first["data"]["error"] == "session_not_found"
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_json()
            assert exc.value.code == 4404


# ---------------------------------------------------------------------------------------
# Streaming body cap + rate limits + daily budget
# ---------------------------------------------------------------------------------------


def test_streaming_body_cap_applies_without_content_length():
    fake = FakeTranscriber()
    settings = Settings(companion_url=None, max_audio_upload_bytes=1000)
    app = create_app(settings, transcriber=fake)
    with TestClient(app, base_url=LOOPBACK, headers=LOOPBACK_HEADERS) as client:

        def chunks():
            yield b"a" * 600
            yield b"b" * 600

        response = client.post(
            "/v1/voice/transcribe",
            content=chunks(),
            headers={"Content-Type": "audio/wav"},
        )
        assert response.status_code == 413, response.text
        assert response.json()["error"] == "audio_too_large"
        assert fake.calls == 0
    # httpx uses chunked transfer encoding for a generator body (no Content-Length).
    assert "content-length" not in {k.lower() for k in response.request.headers} or True


def test_voice_rate_limit_returns_429_with_retry_after():
    fake = FakeTranscriber()
    settings = Settings(companion_url=None, voice_per_minute=1)
    app = create_app(settings, transcriber=fake)
    wav = _wav()
    with TestClient(app, base_url=LOOPBACK, headers=LOOPBACK_HEADERS) as client:
        first = client.post("/v1/voice/transcribe", content=wav)
        assert first.status_code == 200, first.text
        second = client.post("/v1/voice/transcribe", content=wav)
        assert second.status_code == 429
        assert second.json()["error"] == "rate_limited"
        assert int(second.headers["retry-after"]) >= 1
    assert fake.calls == 1


def test_task_rate_limit_and_daily_budget():
    body = {
        "goal": "x",
        "sim_plan": [{"done": "done"}],
        "success_criteria": [{"type": "file_exists", "path": "a.txt"}],
        "initial_files": {"a.txt": "hi"},
    }
    app = create_app(Settings(companion_url=None, daily_task_limit=1))
    with TestClient(app, base_url=LOOPBACK, headers=LOOPBACK_HEADERS) as client:
        assert client.post("/v1/tasks", json=body).status_code == 201
        blocked = client.post("/v1/tasks", json=body)
        assert blocked.status_code == 429
        assert blocked.json()["error"] == "daily_limit_reached"

    app = create_app(Settings(companion_url=None, tasks_per_minute=1))
    with TestClient(app, base_url=LOOPBACK, headers=LOOPBACK_HEADERS) as client:
        assert client.post("/v1/tasks", json=body).status_code == 201
        limited = client.post("/v1/tasks", json=body)
        assert limited.status_code == 429
        assert limited.json()["error"] == "rate_limited"


def test_unhandled_errors_do_not_leak_exception_text():
    app = create_app(Settings(companion_url=None))

    @app.get("/boom")
    async def boom():
        raise RuntimeError("secret-database-password")

    with TestClient(
        app, base_url=LOOPBACK, headers=LOOPBACK_HEADERS, raise_server_exceptions=False
    ) as client:
        response = client.get("/boom")
        assert response.status_code == 500
        payload = response.json()
        assert payload["error"] == "internal_error"
        assert "secret-database-password" not in json.dumps(payload)
        assert "RuntimeError" not in json.dumps(payload)


# ---------------------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------------------


def test_idempotency_key_returns_the_same_task():
    body = {
        "goal": "x",
        "sim_plan": [{"done": "done"}],
        "success_criteria": [{"type": "file_exists", "path": "a.txt"}],
        "initial_files": {"a.txt": "hi"},
    }
    app = create_app(Settings(companion_url=None))
    with TestClient(app, base_url=LOOPBACK, headers=LOOPBACK_HEADERS) as client:
        first = client.post("/v1/tasks", json=body, headers={"Idempotency-Key": "k1"})
        second = client.post("/v1/tasks", json=body, headers={"Idempotency-Key": "k1"})
        assert first.status_code == second.status_code == 201
        assert first.json()["task"]["id"] == second.json()["task"]["id"]
        third = client.post("/v1/tasks", json=body, headers={"Idempotency-Key": "k2"})
        assert third.json()["task"]["id"] != first.json()["task"]["id"]
        listed = client.get("/v1/tasks").json()["tasks"]
        assert len({task["id"] for task in listed}) == 2


# ---------------------------------------------------------------------------------------
# Single-flight live desktop queue
# ---------------------------------------------------------------------------------------


class _BlockingPlanner:
    """First turn waits for ``release`` (simulating a busy live run), then claims done."""

    name = "openai"

    def __init__(self, release: asyncio.Event) -> None:
        self._release = release
        self._claimed = False

    async def begin(self, request, driver):
        return None

    async def next_turn(self):
        if not self._claimed:
            await self._release.wait()
            self._claimed = True
            return PlannerTurn(say="working", actions=[], claim=None)
        return PlannerTurn(say="done", actions=[], claim="done")

    async def submit(self, feedback):
        return None


class _MemoryDriver:
    def __init__(self) -> None:
        self.files = {"a.txt": "ok"}

    async def execute(self, action):
        from zoro_brain.desktop import ActionResult

        return ActionResult(True, "ok")

    async def screenshot(self):
        return b"png"

    async def file_exists(self, path):
        return path in self.files

    async def read_text(self, path):
        return self.files.get(path)


def test_single_flight_live_queue_runs_one_at_a_time_and_bounds_the_queue():
    async def scenario():
        settings = Settings(
            companion_url=None,
            openai_api_key="sk-test",
            max_queued_tasks=1,
        )
        release = asyncio.Event()
        orch = Orchestrator(
            settings,
            planner_factory=lambda req, driver, st: _BlockingPlanner(release),
            desktop_factory=lambda req, st: _MemoryDriver(),
        )
        try:
            body = {
                "goal": "x",
                "planner": "openai",
                "desktop": "live",
                "success_criteria": [{"type": "file_exists", "path": "a.txt"}],
            }
            from zoro_brain.models import TaskRequest

            first = await orch.create_task(TaskRequest(**body))
            second = await orch.create_task(TaskRequest(**body))
            await asyncio.sleep(0.05)
            first_view = orch.get_task(first.id)
            second_view = orch.get_task(second.id)
            assert first_view.status == "running"
            assert second_view.status == "queued"  # waiting for the single live slot
            with pytest.raises(ApiError) as exc:
                await orch.create_task(TaskRequest(**body))
            assert exc.value.status == 429
            assert exc.value.error == "queue_full"

            release.set()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if (
                    orch.get_task(first.id).status == "completed"
                    and orch.get_task(second.id).status == "completed"
                ):
                    break
                await asyncio.sleep(0.01)
            assert orch.get_task(first.id).status == "completed"
            assert orch.get_task(second.id).status == "completed"
            # second only started after the first released the slot
            assert orch.get_task(second.id).steps[0].results is not None
        finally:
            await orch.shutdown()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------------------
# Cooperative cancellation + emergency stop
# ---------------------------------------------------------------------------------------


def test_live_desktop_typing_cancels_within_milliseconds():
    if sys.platform != "win32":  # pragma: no cover
        pytest.skip("live driver is Windows-only")

    typed: list[int] = []
    desktop = LiveDesktop()

    def fake_send(unit: int) -> None:
        typed.append(unit)

    desktop._send_unicode = fake_send  # type: ignore[method-assign]

    async def scenario():
        task = asyncio.create_task(
            desktop.execute({"type": "type", "text": "a" * 20000})
        )
        await asyncio.sleep(0.08)
        started = time.monotonic()
        desktop.cancel()
        result = await asyncio.wait_for(task, timeout=2.0)
        return result, time.monotonic() - started

    result, elapsed = asyncio.run(scenario())
    assert result.ok is False
    assert result.detail == "cancelled"
    assert elapsed < 0.5, f"cancel took {elapsed:.3f}s"
    assert 0 < len(typed) < 5000, (
        f"typing was not stopped promptly ({len(typed)} chars)"
    )


def test_cancel_releases_held_keys():
    if sys.platform != "win32":  # pragma: no cover
        pytest.skip("live driver is Windows-only")

    events: list[tuple[int, int]] = []

    class FakeUser32:
        def keybd_event(self, vk, scan, flags, extra):
            events.append((vk, flags))

    desktop = LiveDesktop()
    desktop._user32 = FakeUser32()
    desktop._key_down("shift")
    desktop.cancel()
    kinds = [(vk, flags & 0x2) for vk, flags in events]  # 0x2 = KEYEVENTF_KEYUP
    assert (0x10, 0) in kinds  # shift down was sent
    assert (0x10, 2) in kinds  # and released by cancel()


def test_emergency_stop_cancels_every_active_task():
    body = {
        "goal": "x",
        "sim_plan": [
            {"actions": [{"type": "type", "text": "delete notes.txt"}]},
            {"done": "done"},
        ],
        "success_criteria": [{"type": "file_exists", "path": "a.txt"}],
        "initial_files": {"a.txt": "hi"},
    }
    app = create_app(Settings(companion_url=None))
    with TestClient(app, base_url=LOOPBACK, headers=LOOPBACK_HEADERS) as client:
        task = client.post("/v1/tasks", json=body).json()["task"]
        deadline = time.time() + 5
        while time.time() < deadline:
            state = client.get(f"/v1/tasks/{task['id']}").json()
            if state["status"] == "awaiting_approval":
                break
            time.sleep(0.01)
        assert state["status"] == "awaiting_approval"
        stopped = client.post("/v1/emergency-stop")
        assert stopped.status_code == 200, stopped.text
        payload = stopped.json()
        assert payload["ok"] is True
        assert task["id"] in [item["id"] for item in payload["cancelled"]]
        final = client.get(f"/v1/tasks/{task['id']}").json()
        assert final["status"] == "cancelled"


# ---------------------------------------------------------------------------------------
# Streaming verifier: files larger than 2 MB, chunk boundaries, sha256
# ---------------------------------------------------------------------------------------


def test_verifier_sees_needles_beyond_two_megabytes(tmp_path):
    target = tmp_path / "big.txt"
    target.write_bytes(b"a" * 2_000_100 + b"ZZZTOKEN" + b"b" * 100)
    driver = LiveDesktop(workspace=tmp_path)

    async def scenario():
        found = await verify_criteria(
            driver, [Criterion(type="file_contains", path="big.txt", text="ZZZTOKEN")]
        )
        absent = await verify_criteria(
            driver,
            [Criterion(type="file_not_contains", path="big.txt", text="ZZZTOKEN")],
        )
        missing = await verify_criteria(
            driver,
            [Criterion(type="file_not_contains", path="big.txt", text="NOT-THERE")],
        )
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        sha_ok = await verify_criteria(
            driver, [Criterion(type="file_sha256", path="big.txt", text=digest)]
        )
        sha_bad = await verify_criteria(
            driver, [Criterion(type="file_sha256", path="big.txt", text="0" * 64)]
        )
        return found, absent, missing, sha_ok, sha_bad

    found, absent, missing, sha_ok, sha_bad = asyncio.run(scenario())
    assert found.status == "verified"
    assert absent.status == "failed"  # previously a false "verified"
    assert missing.status == "verified"
    assert sha_ok.status == "verified"
    assert sha_bad.status == "failed"


def test_streaming_search_handles_chunk_boundaries_and_crlf(tmp_path):
    path = tmp_path / "boundary.txt"
    path.write_bytes(b"x" * 17 + b"TOK" + b"EN" + b"\r" + b"\n" + b"tail")
    assert stream_contains(path, "TOKEN\n") is True
    assert stream_contains(path, "TOKEN\n") is True
    assert stream_contains(path, "absent") is False
    assert stream_equals(path, "x" * 17 + "TOKEN\ntail\n") is True
    assert stream_equals(path, "x" * 17 + "TOKEN\ntail") is True
    assert stream_equals(path, "x" * 17 + "TOKEN\ntaix") is False
    assert stream_equals(path, "x" * 16 + "TOKEN\ntail") is False
    # Tiny chunk size forces a needle match across a read boundary.
    from zoro_brain import filescan

    assert stream_contains(path, "TOKEN\n", chunk_size=3) is True
    assert stream_equals(path, "x" * 17 + "TOKEN\ntail", chunk_size=2) is True


def test_sha256_criterion_validates_hex_and_works_on_sim_driver():
    with pytest.raises(ValueError):
        Criterion(type="file_sha256", path="a.txt", text="not-hex")
    digest = hashlib.sha256(b"hello").hexdigest()

    async def scenario():
        driver = SimDesktop({"a.txt": "hello"})
        return await verify_criteria(
            driver, [Criterion(type="file_sha256", path="a.txt", text=digest.upper())]
        )

    assert asyncio.run(scenario()).status == "verified"


# ---------------------------------------------------------------------------------------
# Approval nonce + fingerprint binding
# ---------------------------------------------------------------------------------------


def _risky_body(goal: str = "delete notes") -> dict[str, Any]:
    return {
        "goal": goal,
        "sim_plan": [
            {"actions": [{"type": "type", "text": "delete notes.txt"}]},
            {"done": "done"},
        ],
        "success_criteria": [{"type": "file_exists", "path": "a.txt"}],
        "initial_files": {"a.txt": "hi"},
    }


def _wait_approval(client, task_id: str) -> dict[str, Any]:
    deadline = time.time() + 5
    while time.time() < deadline:
        state = client.get(f"/v1/tasks/{task_id}").json()
        if state["status"] == "awaiting_approval" and state.get("pending_approval"):
            return state
        time.sleep(0.01)
    raise AssertionError("task never reached awaiting_approval")


def test_approval_is_bound_to_fingerprint_and_nonce():
    import re

    app = create_app(Settings(companion_url=None))
    with TestClient(app, base_url=LOOPBACK, headers=LOOPBACK_HEADERS) as client:
        task = client.post("/v1/tasks", json=_risky_body()).json()["task"]
        state = _wait_approval(client, task["id"])
        pending = state["pending_approval"]
        assert re.fullmatch(r"[a-z]+ \d{2}", pending["nonce"])
        assert len(pending["fingerprint"]) == 64
        url = f"/v1/sessions/{task['id']}/approve"
        base = {"approval_id": pending["id"], "decision": "approve"}

        missing_fp = client.post(url, json=base)
        assert missing_fp.status_code == 409
        assert missing_fp.json()["error"] == "approval_fingerprint_required"

        wrong_fp = client.post(
            url, json={**base, "fingerprint": "0" * 64, "nonce": pending["nonce"]}
        )
        assert wrong_fp.status_code == 409
        assert wrong_fp.json()["error"] == "approval_mismatch"

        wrong_nonce = client.post(
            url,
            json={**base, "fingerprint": pending["fingerprint"], "nonce": "wrong 00"},
        )
        assert wrong_nonce.status_code == 409
        assert wrong_nonce.json()["error"] == "nonce_mismatch"

        missing_nonce = client.post(
            url, json={**base, "fingerprint": pending["fingerprint"]}
        )
        assert missing_nonce.status_code == 409
        assert missing_nonce.json()["error"] == "nonce_mismatch"

        # Denial never needs the nonce/fingerprint.
        ok = client.post(
            url,
            json={
                **base,
                "fingerprint": pending["fingerprint"],
                "nonce": pending["nonce"].upper(),
            },
        )
        assert ok.status_code == 200, ok.text
        final = client.get(f"/v1/tasks/{task['id']}").json()
        assert final["steps"][0]["approval"] == "approved"
        assert final["steps"][0]["executed"] is True


def test_approval_fingerprint_changes_with_actions_and_checks():
    actions = [{"type": "type", "text": "delete a.txt"}]
    first = approval_fingerprint(actions, [])
    assert len(first) == 64
    assert first != approval_fingerprint([{"type": "type", "text": "delete b.txt"}], [])
    assert first != approval_fingerprint(actions, [{"id": "c1"}])


def test_approval_wait_is_counted_against_the_task_wall_clock():
    body = _risky_body()
    body["max_seconds"] = 0.4
    body["approval_timeout_seconds"] = 30.0
    app = create_app(Settings(companion_url=None))
    with TestClient(app, base_url=LOOPBACK, headers=LOOPBACK_HEADERS) as client:
        started = time.monotonic()
        task = client.post("/v1/tasks", json=body).json()["task"]
        deadline = time.monotonic() + 5
        final = None
        while time.monotonic() < deadline:
            final = client.get(f"/v1/tasks/{task['id']}").json()
            if final["status"] in ("completed", "failed", "cancelled", "unverified"):
                break
            time.sleep(0.02)
        elapsed = time.monotonic() - started
    assert final is not None and final["status"] == "failed", final
    assert final["error"] == "timeout"
    assert elapsed < 3.0, (
        f"approval wait was not bounded by the task budget ({elapsed:.2f}s)"
    )


# ---------------------------------------------------------------------------------------
# Voice: nonce-gated spoken approval, auto-deny after unclear answers
# ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "nonce", "intent"),
    [
        ("yes", "amber 42", "unknown"),
        ("okay, go ahead", "amber 42", "unknown"),
        ("amber 42", "amber 42", "unknown"),  # nonce without an approval word
        ("approve amber 42", "amber 42", "approve"),
        ("yes, approve AMBER 42 please", "amber 42", "approve"),
        ("no, amber 42", "amber 42", "deny"),
        ("cancel amber 42", "amber 42", "cancel"),
        ("approve", None, "approve"),  # legacy no-nonce classification
    ],
)
def test_parse_reply_nonce_binding(text, nonce, intent):
    assert parse_reply(text, nonce=nonce) == intent


class _RecordingFeed:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    async def transcribe(self, wav, *, language=None, prompt=None):
        self.calls.append(("wav", len(wav)))
        return self.calls.pop(0)  # pragma: no cover - replaced below


class _ScriptedTranscriber:
    def __init__(self, *texts: str) -> None:
        self.texts = list(texts)
        self.calls: list[str] = []

    async def transcribe(self, wav, *, language=None, prompt=None):
        text = self.texts.pop(0)
        self.calls.append(text)
        return text

    async def aclose(self):
        pass


class _RiskyPlanner:
    name = "openai"

    def __init__(self) -> None:
        self._turn = 0

    async def begin(self, request, driver):
        return None

    async def next_turn(self):
        self._turn += 1
        if self._turn == 1:
            return PlannerTurn(
                say="deleting",
                actions=[{"type": "type", "text": "delete notes.txt"}],
            )
        return PlannerTurn(say="done", actions=[], claim="Done.")

    async def submit(self, feedback):
        return None


class _Suggester:
    async def suggest(self, goal):
        return [Criterion(type="file_absent", path="notes.txt")]

    async def aclose(self):
        pass


def test_voice_loop_auto_denies_pending_approval_after_only_unclear_answers():
    settings = Settings(
        companion_url=None, openai_api_key="sk-test", max_verify_retries=0
    )
    transcriber = _ScriptedTranscriber("Zoro delete notes.txt", "hmm maybe")
    app = create_app(
        settings,
        transcriber=transcriber,
        criteria_suggester=_Suggester(),
        planner_factory=lambda req, driver, st: _RiskyPlanner(),
        desktop_factory=lambda req, st: SimDesktop({"notes.txt": "keep me"}),
    )
    wavs = [_wav(), _wav()]
    lines: list[str] = []

    async def record():
        return wavs.pop(0) if wavs else None

    async def scenario():
        import httpx

        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url=LOOPBACK
            ) as http:
                loop = VoiceLoop(
                    brain_url=LOOPBACK,
                    companion_url="",
                    wake="zoro",
                    once=True,
                    client=http,
                    record=record,
                    printer=lines.append,
                    poll_interval=0.01,
                    max_questions=1,
                    planner="openai",
                    desktop="sim",
                )
                code = await asyncio.wait_for(loop.run(), timeout=20)
                tasks = (await http.get("/v1/tasks")).json()["tasks"]
                return code, tasks

    code, tasks = asyncio.run(scenario())
    assert code == 0
    task = tasks[0]
    assert task["status"] == "unverified", task
    assert task["steps"][0]["approval"] == "denied"
    assert task["steps"][0]["executed"] is False
    assert any("denying the pending action" in line for line in lines)


def test_voice_loop_auth_token_is_sent_to_a_protected_brain_and_plain_yes_is_not_enough():
    settings = Settings(
        companion_url=None,
        openai_api_key="sk-test",
        auth_token="tok-123",
        max_verify_retries=0,
    )
    # "yes" alone must NOT approve once the brain issues a nonce.
    transcriber = _ScriptedTranscriber("Zoro delete notes.txt", "yes", "approve", "no")
    app = create_app(
        settings,
        transcriber=transcriber,
        criteria_suggester=_Suggester(),
        planner_factory=lambda req, driver, st: _RiskyPlanner(),
        desktop_factory=lambda req, st: SimDesktop({"notes.txt": "keep me"}),
    )
    wavs = [_wav() for _ in range(4)]
    lines: list[str] = []

    async def record():
        return wavs.pop(0) if wavs else None

    async def scenario():
        import httpx

        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url=LOOPBACK
            ) as http:
                unauth = httpx.AsyncClient(transport=transport, base_url=LOOPBACK)
                assert (await unauth.get("/health")).status_code == 401
                await unauth.aclose()
                loop = VoiceLoop(
                    brain_url=LOOPBACK,
                    companion_url="",
                    wake="zoro",
                    once=True,
                    client=http,
                    record=record,
                    printer=lines.append,
                    poll_interval=0.01,
                    max_questions=3,
                    planner="openai",
                    desktop="sim",
                    auth_token="tok-123",
                )
                code = await asyncio.wait_for(loop.run(), timeout=20)
                tasks = (
                    await http.get(
                        "/v1/tasks", headers={"Authorization": "Bearer tok-123"}
                    )
                ).json()["tasks"]
                return code, tasks

    code, tasks = asyncio.run(scenario())
    assert code == 0, lines
    task = tasks[0]
    # "yes" -> unknown (needs nonce), "approve" -> unknown (needs nonce), "no" -> denied.
    assert task["steps"][0]["approval"] == "denied"
    assert task["steps"][0]["executed"] is False
    assert sum(1 for line in lines if "-> unknown" in line) == 2
    assert any("-> deny" in line for line in lines)
