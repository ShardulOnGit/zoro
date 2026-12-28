from __future__ import annotations

import json
import time
from typing import Any, Callable

TERMINAL = {"completed", "failed", "cancelled", "unverified"}


def wait_task(
    client,
    task_id: str,
    *,
    timeout: float = 8.0,
    until: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """Poll GET /v1/tasks/{id} until terminal (or until ``until`` is satisfied)."""
    deadline = time.time() + timeout
    last: dict[str, Any] | None = None
    while time.time() < deadline:
        response = client.get(f"/v1/tasks/{task_id}")
        assert response.status_code == 200, response.text
        last = response.json()
        if until is not None:
            if until(last):
                return last
        elif last["status"] in TERMINAL:
            return last
        time.sleep(0.01)
    status = last.get("status") if last else None
    error = (last or {}).get("error")
    raise AssertionError(
        f"timed out waiting for task {task_id}: status={status!r} error={error!r}"
    )


def create_task(client, body: dict[str, Any]) -> dict[str, Any]:
    response = client.post("/v1/tasks", json=body)
    assert response.status_code == 201, response.text
    return response.json()["task"]


def sim_body(goal: str, plan: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"goal": goal, "sim_plan": plan}
    body.update(extra)
    return body


def wait_approval(client, task_id: str, timeout: float = 8.0) -> dict[str, Any]:
    return wait_task(
        client,
        task_id,
        timeout=timeout,
        until=lambda task: (
            task["status"] == "awaiting_approval"
            and task.get("pending_approval") is not None
        ),
    )


def approve(
    client,
    session_id: str,
    approval_id: str,
    decision: str = "approve",
    note: str | None = None,
    *,
    nonce: str | None = None,
    fingerprint: str | None = None,
):
    if decision == "approve" and nonce is None and fingerprint is None:
        # Approvals are bound to the pending batch: pick up the nonce/fingerprint the API
        # would show the reviewer (tests that pass an explicit nonce/fingerprint skip this).
        current = client.get(f"/v1/tasks/{session_id}")
        if current.status_code == 200:
            pending = current.json().get("pending_approval") or {}
            nonce = pending.get("nonce") or None
            fingerprint = pending.get("fingerprint") or None
    body: dict[str, Any] = {"approval_id": approval_id, "decision": decision}
    if note is not None:
        body["note"] = note
    if nonce is not None:
        body["nonce"] = nonce
    if fingerprint is not None:
        body["fingerprint"] = fingerprint
    return client.post(f"/v1/sessions/{session_id}/approve", json=body)


def collect_stream(client, session_id: str, after: int = 0) -> list[dict[str, Any]]:
    """Connect to the session WebSocket and collect messages until stream.end (or disconnect)."""
    messages: list[dict[str, Any]] = []
    with client.websocket_connect(f"/v1/sessions/{session_id}?after={after}") as ws:
        while True:
            message = ws.receive_json()
            messages.append(message)
            if message.get("type") == "stream.end":
                break
    return messages


def ws_close_code(ws) -> int | None:
    """After the server closes a WebSocket, ``receive_json`` raises WebSocketDisconnect."""
    from starlette.websockets import WebSocketDisconnect

    try:
        ws.receive_json()
    except WebSocketDisconnect as exc:
        return exc.code
    return None


def done_turn(summary: str) -> dict[str, Any]:
    return {"done": summary}


def terminal_actions(*actions: dict[str, Any]) -> list[dict[str, Any]]:
    return list(actions)


def type_enter(text: str) -> list[dict[str, Any]]:
    return [{"type": "type", "text": text}, {"type": "keypress", "keys": ["enter"]}]


def write_file_turn(say: str, command: str) -> dict[str, Any]:
    return {"say": say, "actions": type_enter(command)}


def json_dump(data: Any) -> str:
    return json.dumps(data)
