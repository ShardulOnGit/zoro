"""The ``zoro-cli`` command-line client (real brain via TestClient + mocked approval flow)."""

from __future__ import annotations

import json
import types
from typing import Any

import httpx

from helpers import create_task, done_turn, sim_body, wait_task, write_file_turn
from zoro_brain import cli
from zoro_brain.config import Settings
from zoro_brain.models import Criterion, SimTurn
from zoro_brain.planner import SimPlanner


class _FixedSuggester:
    """Stand-in for the OpenAI criteria suggester (deterministic, offline)."""

    def __init__(self, criteria: list[Criterion]) -> None:
        self.criteria = criteria
        self.goals: list[str] = []
        self.closed = False

    async def suggest(self, goal: str) -> list[Criterion]:
        self.goals.append(goal)
        return list(self.criteria)

    async def aclose(self) -> None:
        self.closed = True


def _notes_planner_factory(request, driver, settings):
    return SimPlanner(
        [
            SimTurn(
                say="Writing notes",
                actions=[
                    {"type": "type", "text": "write notes.txt hello"},
                    {"type": "keypress", "keys": ["enter"]},
                ],
            ),
            SimTurn(done="Wrote notes.txt."),
        ]
    )


def _notes_suggester() -> _FixedSuggester:
    return _FixedSuggester(
        [Criterion(type="file_contains", path="notes.txt", text="hello")]
    )


def run(client, argv: list[str], **kwargs: Any) -> tuple[int, list[str], list[str]]:
    out: list[str] = []
    err: list[str] = []
    kwargs.setdefault("interactive", False)
    code = cli.main(argv, client=client, out=out.append, err=err.append, **kwargs)
    return code, out, err


def _write_task(client) -> dict[str, Any]:
    body = sim_body(
        "Write notes",
        [
            write_file_turn("Writing", "write notes.txt hello"),
            done_turn("Wrote notes.txt."),
        ],
        success_criteria=[
            {"type": "file_contains", "path": "notes.txt", "text": "hello"}
        ],
    )
    created = create_task(client, body)
    return wait_task(client, created["id"])


def test_cli_health_text_and_json(make_client):
    client, _ = make_client()
    code, out, err = run(client, ["health"])
    assert code == 0 and not err
    text = "\n".join(out)
    assert "Zoro brain" in text
    assert "Planner available:" in text
    assert "Voice available:" in text

    code, out, err = run(client, ["--json", "health"])
    assert code == 0
    body = json.loads("\n".join(out))
    assert body["name"] == "zoro-brain" and body["status"] == "ok"

    # --json also works after the subcommand.
    code, out, _ = run(client, ["health", "--json"])
    assert code == 0 and json.loads("\n".join(out))["name"] == "zoro-brain"


def test_cli_policies_block_unblock_dnd_watch(make_client):
    client, _ = make_client()
    code, out, _ = run(client, ["policies"])
    assert code == 0
    text = "\n".join(out)
    assert "Do Not Disturb: off" in text
    assert "Watch mode: off" in text
    assert "Blocked apps: (none)" in text

    code, out, _ = run(client, ["block", "banking.exe", "Banking"])
    assert code == 0
    assert "Blocked apps: banking.exe" in "\n".join(out)
    assert client.get("/v1/policies").json()["blocked_apps"] == ["banking.exe"]

    code, out, _ = run(client, ["unblock", "BANKING"])
    assert code == 0
    assert "Blocked apps: (none)" in "\n".join(out)

    code, out, _ = run(client, ["dnd", "on"])
    assert code == 0 and "Do Not Disturb: ON" in "\n".join(out)
    assert client.get("/v1/policies").json()["dnd"]["enabled"] is True

    code, out, _ = run(client, ["watch", "on"])
    assert code == 0 and "Watch mode: ON" in "\n".join(out)
    assert client.get("/v1/policies").json()["watch_mode"] is True

    code, out, _ = run(client, ["watch", "off"])
    assert code == 0 and "Watch mode: off" in "\n".join(out)


def test_cli_policies_validation_error_exit_code(make_client):
    client, _ = make_client()
    # --json works before the subcommand too.
    code, out, err = run(client, ["--json", "policies"])
    assert code == 0 and not err
    # Bad args are rejected by argparse with exit code 2.
    code, out, err = run(client, ["block"])
    assert code == 2


def test_cli_status_journal_and_undo_roundtrip(make_client, tmp_path):
    settings = Settings(
        companion_url=None,
        openai_api_key=None,
        data_dir=str(tmp_path / "data"),
        workspace=str(tmp_path / "ws"),
    )
    client, orch = make_client(app_settings=settings)
    task = _write_task(client)
    assert task["status"] == "completed"

    code, out, _ = run(client, ["journal", "--limit", "5"])
    assert code == 0
    journal_text = "\n".join(out)
    assert task["id"] in journal_text and "completed" in journal_text

    code, out, _ = run(client, ["journal", "--status", "failed"])
    assert code == 0 and "0 of 0 task(s)" in "\n".join(out)

    code, out, _ = run(client, ["status", task["id"]])
    assert code == 0
    status_text = "\n".join(out)
    assert "Wrote notes.txt." in status_text
    assert "[PASS]" in status_text
    assert "Undo: available" in status_text

    driver = orch.records[task["id"]].driver
    assert driver.files == {"notes.txt": "hello"}

    code, out, _ = run(client, ["undo", task["id"]])
    assert code == 0
    undo_text = "\n".join(out)
    assert f"Undid task {task['id']}" in undo_text
    assert "Undone. " in undo_text
    assert driver.files == {}

    code, out, _ = run(client, ["status", task["id"], "--json"])
    assert code == 0
    undone = json.loads("\n".join(out))
    assert undone["undo_available"] is False and undone["undone_at"]


def test_cli_undo_unknown_task_is_client_error(make_client):
    client, _ = make_client()
    code, out, err = run(client, ["undo", "task_missing"])
    assert code == 2
    assert "task_not_found" in "\n".join(err)
    assert not out


def test_cli_routines_list_and_run(make_client, tmp_path):
    settings = Settings(
        companion_url=None,
        openai_api_key=None,
        data_dir=str(tmp_path / "data"),
        default_planner="openai",
        default_desktop="sim",
    )
    client, _ = make_client(
        app_settings=settings,
        planner_factory=_notes_planner_factory,
        criteria_suggester=_notes_suggester(),
    )
    code, out, _ = run(client, ["routines"])
    assert code == 0 and "No scheduled routines." in "\n".join(out)

    created = client.post(
        "/v1/routines",
        json={
            "name": "Morning notes",
            "goal": "write notes.txt with hello",
            "schedule": {"kind": "interval", "minutes": 60},
            "desktop": "sim",
        },
    )
    assert created.status_code == 201, created.text
    routine = created.json()["routine"]

    code, out, _ = run(client, ["routines"])
    assert code == 0
    text = "\n".join(out)
    assert routine["id"] in text and "Morning notes" in text and "enabled" in text

    code, out, _ = run(client, ["routine-run", routine["id"]])
    assert code == 0 and "Started task" in "\n".join(out)
    task_id = out[-1].split()[2].rstrip(".")
    finished = wait_task(client, task_id)
    assert finished["status"] == "completed", finished
    assert finished["result_card"]["verified"] is True

    code, out, err = run(client, ["routine-run", "routine_missing"])
    assert code == 2 and "routine_not_found" in "\n".join(err)


def test_cli_connections_and_setup_url(make_client, tmp_path):
    from zoro_brain.connections import ConnectionStore

    store = ConnectionStore(
        tmp_path / "c",
        protector=lambda raw: b"fake:" + raw,
        deprotector=lambda blob: blob[len(b"fake:") :],
    )
    client, _ = make_client(
        app_settings=Settings(companion_url=None, openai_api_key=None),
        connections=store,
    )
    code, out, _ = run(client, ["connections"])
    assert code == 0 and "No connections saved." in "\n".join(out)

    created = client.post(
        "/v1/connections",
        json={"name": "Demo", "kind": "demo"},
    )
    assert created.status_code == 201, created.text
    code, out, _ = run(client, ["connections"])
    assert code == 0
    text = "\n".join(out)
    assert "Demo [demo]" in text and "* " in text

    code, out, _ = run(client, ["--token", "tok-123", "setup-url"])
    assert code == 0
    assert out[-1].endswith("/ui/setup?token=tok-123")
    code, out, _ = run(client, ["setup-url"])
    assert code == 0 and out[-1].endswith("/ui/setup")


def test_cli_ask_without_key_reports_planner_unavailable(make_client):
    client, _ = make_client()
    code, out, err = run(
        client, ["ask", "do something", "--poll", "0.01", "--timeout", "5"]
    )
    assert code == 2
    assert "planner_unavailable" in "\n".join(err)


def test_cli_ask_real_brain_completes_and_undoes(make_client, tmp_path):
    settings = Settings(
        companion_url=None,
        openai_api_key=None,
        data_dir=str(tmp_path / "data"),
        workspace=str(tmp_path / "ws"),
        default_planner="openai",
        default_desktop="sim",
    )
    suggester = _notes_suggester()
    client, _ = make_client(
        app_settings=settings,
        planner_factory=_notes_planner_factory,
        criteria_suggester=suggester,
    )
    code, out, err = run(
        client,
        ["ask", "write notes.txt with hello", "--desktop", "sim", "--poll", "0.01"],
    )
    assert code == 0, (out, err)
    text = "\n".join(out)
    assert "Task task_" in text and "started: write notes.txt with hello" in text
    assert "Step 1: Writing notes" in text
    assert "Status: completed - independently verified" in text
    assert "Wrote notes.txt." in text
    assert "[PASS] notes.txt contains 'hello' - contains 'hello'" in text
    assert "Undo: available (`zoro-cli undo task_" in text
    assert suggester.goals == ["write notes.txt with hello"]
    task_id = out[0].split()[1]

    code, out, err = run(client, ["--json", "status", task_id])
    assert code == 0
    task = json.loads("\n".join(out))
    assert task["status"] == "completed" and task["result_card"]["verified"] is True

    code, out, err = run(client, ["undo", task_id])
    assert code == 0
    assert "Undone. " in "\n".join(out)


def test_cli_unreachable_brain_exits_2():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    client = httpx.Client(
        transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:7790"
    )
    code, out, err = run(client, ["health"])
    assert code == 2
    assert "Could not reach the Zoro brain" in "\n".join(err)
    client.close()


def _mock_brain(final_status: str = "completed"):
    """A scripted httpx transport: task -> awaiting_approval -> approve -> terminal."""
    state: dict[str, Any] = {"approve_body": None, "calls": [], "approved": False}
    final_task = {
        "id": "task_1",
        "session_id": "task_1",
        "status": final_status,
        "goal": "write notes.txt with hello",
        "steps": [],
        "result_card": {
            "status": final_status,
            "headline": "Wrote notes.txt."
            if final_status == "completed"
            else "Denied.",
            "verified": final_status == "completed",
            "proof": [
                {
                    "description": "notes.txt contains 'hello'",
                    "passed": True,
                    "detail": "contains 'hello'",
                }
            ],
            "steps_executed": 1,
            "undo_available": final_status == "completed",
            "next_action": None,
        },
        "undo_available": final_status == "completed",
        "undone_at": None,
    }
    pending = {
        "id": "apr_1",
        "summary": "Watch mode - type 'hello'",
        "actions": [{"type": "type", "text": "hello"}],
        "reasons": [
            "Watch mode is on: every step needs your approval before Zoro acts"
        ],
        "checks": [{"id": "chk_1", "message": "Typed text runs a command"}],
        "source": "watch_mode",
        "created_at": "2026-01-01T00:00:00Z",
        "nonce": "amber 42",
        "fingerprint": "f" * 64,
    }
    waiting_task = {
        "id": "task_1",
        "session_id": "task_1",
        "status": "awaiting_approval",
        "goal": "write notes.txt with hello",
        "steps": [
            {
                "index": 1,
                "say": "Typing",
                "preview": [
                    {
                        "index": 0,
                        "summary": "Type 'hello'",
                        "risk_reasons": [],
                        "blocked": False,
                    }
                ],
                "results": [],
            }
        ],
        "pending_approval": pending,
        "result_card": None,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        state["calls"].append((request.method, path))
        if request.method == "POST" and path == "/v1/tasks":
            payload = json.loads(request.content)
            state["create_body"] = payload
            return httpx.Response(
                201, json={"task": {"id": "task_1", "goal": payload["goal"]}}
            )
        if request.method == "GET" and path == "/v1/tasks/task_1":
            if state["approve_body"] is not None:
                return httpx.Response(200, json=final_task)
            return httpx.Response(200, json=waiting_task)
        if request.method == "POST" and path == "/v1/sessions/task_1/approve":
            state["approve_body"] = json.loads(request.content)
            return httpx.Response(200, json=waiting_task)
        return httpx.Response(404, json={"error": "not_found", "message": path})

    client = httpx.Client(
        transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:7790"
    )
    return client, state


def test_cli_ask_watch_mode_prompts_for_nonce_and_approves():
    client, state = _mock_brain("completed")
    prompts: list[str] = []

    def fake_input(prompt: str) -> str:
        prompts.append(prompt)
        return "Amber 42"

    code, out, err = run(
        client,
        ["ask", "write notes.txt with hello", "--watch", "--poll", "0.001"],
        input_fn=fake_input,
        interactive=True,
    )
    client.close()
    assert code == 0, (out, err)
    text = "\n".join(out)
    assert "Approval needed: Watch mode - type 'hello'" in text
    assert "Type 'hello'" in text
    assert "Typed text runs a command" in text
    assert "Status: completed - independently verified" in text
    assert "[PASS] notes.txt contains 'hello' - contains 'hello'" in text
    assert "Undo: available" in text
    assert prompts and "amber 42" in prompts[0]
    assert state["create_body"]["watch"] is True
    assert state["create_body"]["auto_criteria"] is True
    assert state["approve_body"] == {
        "approval_id": "apr_1",
        "decision": "approve",
        "nonce": "amber 42",
        "fingerprint": "f" * 64,
    }


def test_cli_ask_wrong_nonce_denies_and_exits_1():
    client, state = _mock_brain("cancelled")
    code, out, err = run(
        client,
        ["ask", "write notes.txt", "--poll", "0.001"],
        input_fn=lambda prompt: "yes",
        interactive=True,
    )
    client.close()
    assert code == 1
    assert state["approve_body"]["decision"] == "deny"
    assert "nonce" not in state["approve_body"]
    assert "Status: cancelled" in "\n".join(out)


def test_cli_ask_non_interactive_denies_and_approve_all_auto_approves():
    client, state = _mock_brain("cancelled")
    code, out, err = run(client, ["ask", "write notes.txt", "--poll", "0.001"])
    assert code == 1 and state["approve_body"]["decision"] == "deny"
    assert "No interactive terminal: denying this request." in "\n".join(out)
    client.close()

    client, state = _mock_brain("completed")
    code, out, err = run(
        client, ["ask", "write notes.txt", "--approve-all", "--poll", "0.001"]
    )
    client.close()
    assert code == 0
    assert state["approve_body"]["decision"] == "approve"
    assert state["approve_body"]["nonce"] == "amber 42"
    assert state["approve_body"]["fingerprint"] == "f" * 64
    assert "Auto-approving (--approve-all)." in "\n".join(out)


def test_cli_resolve_token_prefers_flag_then_env_then_file(monkeypatch, tmp_path):
    token_file = tmp_path / "token.txt"
    token_file.write_text("  file-token\n", encoding="utf-8")
    monkeypatch.delenv("ZORO_AUTH_TOKEN", raising=False)

    args = types.SimpleNamespace(token="flag-token", token_file=str(token_file))
    assert cli._resolve_token(args) == "flag-token"
    monkeypatch.setenv("ZORO_AUTH_TOKEN", "env-token")
    args.token = None
    assert cli._resolve_token(args) == "env-token"
    monkeypatch.delenv("ZORO_AUTH_TOKEN")
    assert cli._resolve_token(args) == "file-token"
    args.token_file = None
    resolved = cli._resolve_token(args)
    assert resolved is None or isinstance(resolved, str)


def test_cli_sends_bearer_token(make_client):
    settings = Settings(
        auth_token="secret-token-value", companion_url=None, openai_api_key=None
    )
    client, _ = make_client(app_settings=settings)
    # TestClient has no default Authorization header: the CLI must add it.
    code, out, err = run(client, ["--token", "secret-token-value", "health"])
    assert code == 0, err
    assert "Zoro brain" in "\n".join(out)
    code, out, err = run(client, ["--token", "wrong", "health"])
    assert code == 2
    assert "unauthorized" in "\n".join(err).lower()
