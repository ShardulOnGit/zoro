"""Connection picker + DPAPI credential vault: unit, store, probe and API tests."""

from __future__ import annotations

import base64
import json
import sys

import httpx
import pytest

from zoro_brain.config import Settings
from zoro_brain.connections import (
    ConnectionStore,
    ConnectionStoreError,
    DEFAULT_OPENAI_BASE_URL,
    OpenAICredentials,
    RuntimeConnection,
    dpapi_protect,
    dpapi_unprotect,
    probe_connection,
    validate_base_url,
)
from zoro_brain.models import TaskRequest


def _fake_protector(data: bytes) -> bytes:
    return b"fake:" + data[::-1]


def _fake_deprotector(blob: bytes) -> bytes:
    if not blob.startswith(b"fake:"):
        raise ValueError("not a fake vault blob")
    return blob[5:][::-1]


def _store(tmp_path, **kwargs) -> ConnectionStore:
    return ConnectionStore(
        tmp_path,
        protector=kwargs.pop("protector", _fake_protector),
        deprotector=kwargs.pop("deprotector", _fake_deprotector),
        **kwargs,
    )


def _openai_payload(**overrides):
    payload = {
        "name": "Personal OpenAI",
        "kind": "openai",
        "api_key": "sk-test-secret-abcd1234",
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------------------
# DPAPI
# ---------------------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is Windows-only")
def test_dpapi_roundtrip_and_wrong_entropy():
    secret = b'{"conn_1":"sk-live-not-in-plaintext"}'
    blob = dpapi_protect(secret)
    assert blob != secret
    assert b"sk-live-not-in-plaintext" not in blob
    assert dpapi_unprotect(blob) == secret
    with pytest.raises(Exception):
        dpapi_unprotect(blob, entropy=b"wrong-entropy")
    with pytest.raises(Exception):
        dpapi_unprotect(b"garbage")


@pytest.mark.skipif(sys.platform != "win32", reason="DPAPI is Windows-only")
def test_real_dpapi_store_never_writes_plaintext_key(tmp_path):
    store = ConnectionStore(tmp_path)
    view = store.create(_openai_payload(api_key="sk-real-secret-wxyz9876"))
    assert view["has_key"] is True
    assert view["key_hint"] == "...9876"
    assert "api_key" not in view
    raw_meta = (tmp_path / "connections.json").read_text(encoding="utf-8")
    raw_vault = (tmp_path / "secrets.dat").read_bytes()
    assert "sk-real-secret-wxyz9876" not in raw_meta
    assert b"sk-real-secret-wxyz9876" not in base64.b64decode(raw_vault)
    assert store.runtime(view["id"]).api_key == "sk-real-secret-wxyz9876"
    # A fresh store instance (new process) can still decrypt for the same user.
    assert ConnectionStore(tmp_path).credentials().api_key == "sk-real-secret-wxyz9876"


# ---------------------------------------------------------------------------------------
# Base URL validation
# ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "kind", "expected"),
    [
        (None, "openai", DEFAULT_OPENAI_BASE_URL),
        ("", "openai", DEFAULT_OPENAI_BASE_URL),
        ("https://api.openai.com/v1/", "openai", "https://api.openai.com/v1"),
        (
            "https://gateway.example.com/v1",
            "openai_compatible",
            "https://gateway.example.com/v1",
        ),
        ("http://127.0.0.1:8000/v1", "openai_compatible", "http://127.0.0.1:8000/v1"),
        (
            "http://localhost:11434/v1/",
            "openai_compatible",
            "http://localhost:11434/v1",
        ),
        ("http://[::1]:8080/v1", "openai_compatible", "http://[::1]:8080/v1"),
        (None, "demo", None),
    ],
)
def test_validate_base_url_accepts(raw, kind, expected):
    assert validate_base_url(raw, kind) == expected


@pytest.mark.parametrize(
    ("raw", "kind", "error"),
    [
        (None, "openai_compatible", "invalid_connection"),
        ("http://gateway.example.com/v1", "openai_compatible", "insecure_base_url"),
        ("http://127.0.0.1.evil.example/v1", "openai_compatible", "insecure_base_url"),
        ("ftp://127.0.0.1/v1", "openai_compatible", "invalid_connection"),
        (
            "https://user:pass@gateway.example.com/v1",
            "openai_compatible",
            "invalid_connection",
        ),
        (
            "https://gateway.example.com/v1?x=1",
            "openai_compatible",
            "invalid_connection",
        ),
        (
            "https://gateway.example.com/v1#frag",
            "openai_compatible",
            "invalid_connection",
        ),
        ("https://gateway.example.com/v 1", "openai_compatible", "invalid_connection"),
        (
            "https://" + "a" * 3000 + ".example.com/v1",
            "openai_compatible",
            "invalid_connection",
        ),
        ("https://gateway.example.com/v1", "demo", "invalid_connection"),
        ("", "demo", None),
    ],
)
def test_validate_base_url_rejects(raw, kind, error):
    if error is None:
        assert validate_base_url(raw, kind) is None
        return
    with pytest.raises(ConnectionStoreError) as info:
        validate_base_url(raw, kind)
    assert info.value.error == error


# ---------------------------------------------------------------------------------------
# Store CRUD + secret handling
# ---------------------------------------------------------------------------------------


def test_store_crud_vault_secrecy_and_active_switch(tmp_path):
    store = _store(tmp_path)
    first = store.create(_openai_payload())
    assert first["active"] is True
    assert first["has_key"] is True
    assert first["key_hint"] == "...1234"
    assert first["models"] == {
        "planner": "gpt-6.1-terra",
        "criteria": "gpt-6.1-terra",
        "stt": "gpt-4o-transcribe",
    }
    assert "api_key" not in first

    # The plaintext key is in neither the metadata file nor the on-disk vault blob.
    raw_meta = (tmp_path / "connections.json").read_text(encoding="utf-8")
    raw_vault = (tmp_path / "secrets.dat").read_bytes()
    assert "sk-test-secret-abcd1234" not in raw_meta
    assert b"sk-test-secret-abcd1234" not in base64.b64decode(raw_vault)

    second = store.create(
        {
            "name": "Gateway",
            "kind": "openai_compatible",
            "base_url": "https://gateway.example.com/v1",
            "api_key": "gw-key-9999",
            "models": {"planner": "local-planner", "stt": "local-stt"},
        }
    )
    # Criteria defaults to the planner model for compatible providers.
    assert second["models"] == {
        "planner": "local-planner",
        "criteria": "local-planner",
        "stt": "local-stt",
    }
    assert second["active"] is False
    assert store.active_id() == first["id"]

    # Activating the second connection switches which key the runtime resolves.
    store.activate(second["id"])
    runtime = store.runtime()
    assert runtime.id == second["id"]
    assert runtime.api_key == "gw-key-9999"
    assert runtime.base_url == "https://gateway.example.com/v1"
    assert runtime.planner_model == "local-planner"
    assert runtime.criteria_model == "local-planner"
    assert runtime.stt_model == "local-stt"

    # Update name + rotate key + keep other fields; vault holds both keys.
    updated = store.update(
        second["id"], {"name": "Work gateway", "api_key": "gw-key-rotated-7777"}
    )
    assert updated["name"] == "Work gateway"
    assert updated["key_hint"] == "...7777"
    state = json.loads((tmp_path / "connections.json").read_text(encoding="utf-8"))
    assert len(state["connections"]) == 2
    assert store.runtime(first["id"]).api_key == "sk-test-secret-abcd1234"
    assert store.runtime(second["id"]).api_key == "gw-key-rotated-7777"

    # Deleting the active connection removes its secret and activates the survivor.
    store.delete(second["id"])
    views = store.list_connections()
    assert [v["id"] for v in views] == [first["id"]]
    assert views[0]["active"] is True
    assert store.runtime().api_key == "sk-test-secret-abcd1234"
    stored = json.loads(
        _fake_deprotector(base64.b64decode((tmp_path / "secrets.dat").read_bytes()))
    )
    assert list(stored) == [first["id"]]

    with pytest.raises(ConnectionStoreError) as info:
        store.get_connection(second["id"])
    assert info.value.status == 404


def test_store_demo_connection_and_activation(tmp_path):
    store = _store(tmp_path)
    demo = store.create({"name": "Demo", "kind": "demo"})
    assert demo["kind"] == "demo"
    assert demo["has_key"] is False
    assert not (tmp_path / "secrets.dat").exists()
    assert store.credentials(OpenAICredentials(api_key="env-key")).available is False
    assert store.credentials(OpenAICredentials(api_key="env-key")).kind == "demo"
    assert store.runtime().api_key is None


def test_store_validation_errors(tmp_path):
    store = _store(tmp_path)
    bad_payloads = [
        ({"name": "X", "kind": "gemini"}, "invalid_connection"),
        ({"name": "  ", "kind": "demo"}, "invalid_connection"),
        ({"name": "n" * 65, "kind": "demo"}, "invalid_connection"),
        ({"name": "Demo", "kind": "demo", "api_key": "k"}, "invalid_connection"),
        ({"name": "O", "kind": "openai"}, "api_key_required"),
        ({"name": "O", "kind": "openai", "api_key": "   "}, "api_key_required"),
        ({"name": "O", "kind": "openai", "api_key": "has space"}, "invalid_connection"),
        ({"name": "O", "kind": "openai", "api_key": "a\nb"}, "invalid_connection"),
        (
            {
                "name": "C",
                "kind": "openai_compatible",
                "base_url": "https://x.example/v1",
                "api_key": "k",
            },
            "model_required",
        ),
        (
            {"name": "O", "kind": "openai", "api_key": "k", "models": {"vision": "m"}},
            "invalid_connection",
        ),
        (
            {"name": "O", "kind": "openai", "api_key": "k", "models": {"planner": 123}},
            "invalid_connection",
        ),
        (
            {
                "name": "O",
                "kind": "openai",
                "api_key": "k",
                "models": {"planner": "m" * 101},
            },
            "invalid_connection",
        ),
        (
            {
                "name": "O",
                "kind": "openai",
                "api_key": "k",
                "base_url": "http://example.com/v1",
            },
            "insecure_base_url",
        ),
    ]
    for payload, error in bad_payloads:
        with pytest.raises(ConnectionStoreError) as info:
            store.create(payload)
        assert info.value.error == error, payload

    # Nothing was persisted by the failed attempts.
    assert store.list_connections() == []
    assert not (tmp_path / "connections.json").exists()


def test_store_model_update_and_key_removal(tmp_path):
    store = _store(tmp_path)
    conn = store.create(
        {
            "name": "Gateway",
            "kind": "openai_compatible",
            "base_url": "https://gateway.example.com/v1",
            "models": {"planner": "m1", "criteria": "c1", "stt": "s1"},
        }
    )
    assert conn["has_key"] is False
    # No key needed for a keyless local/compatible endpoint.
    assert store.credentials().available is False
    assert store.credentials().error is None

    updated = store.update(
        conn["id"],
        {"api_key": "k-12345678", "models": {"planner": "m2"}},
    )
    assert updated["has_key"] is True
    assert updated["models"]["planner"] == "m2"
    # Partial model update keeps the other roles.
    assert updated["models"]["criteria"] == "c1"
    assert updated["models"]["stt"] == "s1"
    assert store.runtime().api_key == "k-12345678"

    # Blank key removes the stored secret for compatible connections.
    cleared = store.update(conn["id"], {"api_key": ""})
    assert cleared["has_key"] is False
    assert store.runtime().api_key is None
    assert store.credentials().available is False
    assert store.credentials().error is None

    # Removing the key from a keyed OpenAI connection is rejected.
    openai = store.create(_openai_payload())
    with pytest.raises(ConnectionStoreError) as info:
        store.update(openai["id"], {"api_key": "  "})
    assert info.value.error == "api_key_required"
    assert store.runtime(openai["id"]).api_key == "sk-test-secret-abcd1234"


def test_env_fallback_and_env_precedence(tmp_path):
    store = _store(tmp_path)
    env = OpenAICredentials(
        api_key="env-key",
        base_url=None,
        planner_model="env-model",
        criteria_model="env-model",
        stt_model="env-stt",
        kind="env",
    )
    # No connections file yet: env fallback is returned untouched.
    assert store.credentials(env) is env

    conn = store.create(
        _openai_payload(
            base_url="https://proxy.example.com/v1",
            models={"planner": "vault-model", "criteria": "vault-crit"},
        )
    )
    creds = store.credentials(env)
    assert creds.kind == "openai"
    assert creds.api_key == "sk-test-secret-abcd1234"
    assert creds.base_url == "https://proxy.example.com/v1"
    assert creds.planner_model == "vault-model"
    assert creds.criteria_model == "vault-crit"
    # Unset roles fall back to store defaults (not the env values).
    assert creds.stt_model == "gpt-4o-transcribe"

    store.activate(store.create({"name": "Demo", "kind": "demo"})["id"])
    demo_creds = store.credentials(env)
    assert demo_creds.kind == "demo"
    assert demo_creds.available is False

    store.activate(conn["id"])
    assert store.credentials(env).api_key == "sk-test-secret-abcd1234"


def test_corrupt_vault_fails_closed(tmp_path):
    store = _store(tmp_path)
    conn = store.create(_openai_payload())
    # Corrupt the vault: decryption now throws.
    (tmp_path / "secrets.dat").write_bytes(base64.b64encode(b"corrupted"))
    fresh = _store(tmp_path)
    creds = fresh.credentials()
    assert creds.kind == "openai"
    assert creds.available is False
    assert creds.error and "vault" in creds.error.lower()
    assert fresh.runtime(conn["id"]).api_key is None
    # Saving a new key must not overwrite the unreadable vault (it may hold other keys).
    with pytest.raises(ConnectionStoreError) as info:
        fresh.create(_openai_payload(name="Second"))
    assert info.value.status == 500
    assert info.value.error == "vault_unavailable"
    assert fresh.list_connections()[0]["id"] == conn["id"]
    # Rotating the key is also refused, and the broken vault is left byte-identical.
    with pytest.raises(ConnectionStoreError) as info:
        fresh.update(conn["id"], {"api_key": "new-key-0000"})
    assert info.value.error == "vault_unavailable"
    # Demo connections (no secret) stay usable.
    demo = fresh.create({"name": "Demo", "kind": "demo"})
    assert demo["kind"] == "demo"


def test_corrupt_metadata_is_reported(tmp_path):
    (tmp_path / "connections.json").write_text("{not json", encoding="utf-8")
    store = _store(tmp_path)
    with pytest.raises(ConnectionStoreError) as info:
        store.list_connections()
    assert info.value.status == 500
    assert info.value.error == "vault_corrupt"
    creds = store.credentials()
    assert creds.kind == "error"
    assert creds.available is False


def test_create_connection_with_bad_vault_file_does_not_overwrite(tmp_path):
    store = _store(tmp_path)
    store.create(_openai_payload())
    blob = (tmp_path / "secrets.dat").read_bytes()
    broken = _store(
        tmp_path, deprotector=lambda data: (_ for _ in ()).throw(ValueError("no"))
    )
    with pytest.raises(ConnectionStoreError):
        broken.create(_openai_payload(name="Other"))
    assert (tmp_path / "secrets.dat").read_bytes() == blob


def test_missing_secret_for_keyed_connection_errors(tmp_path):
    store = _store(tmp_path)
    conn = store.create(_openai_payload())
    # Drop the secret from the vault but keep metadata saying a key exists.
    (tmp_path / "secrets.dat").write_bytes(base64.b64encode(_fake_protector(b"{}")))
    fresh = _store(tmp_path)
    creds = fresh.credentials()
    assert creds.available is False
    assert creds.error and "missing" in creds.error.lower()
    assert fresh.runtime(conn["id"]).api_key is None


# ---------------------------------------------------------------------------------------
# Probing
# ---------------------------------------------------------------------------------------


def _runtime(**overrides) -> RuntimeConnection:
    values = dict(
        id="conn_1",
        name="Test",
        kind="openai",
        base_url=DEFAULT_OPENAI_BASE_URL,
        api_key="sk-secret-key",
        planner_model="gpt-6.1-terra",
        criteria_model="gpt-6.1-terra",
        stt_model="gpt-4o-transcribe",
    )
    values.update(overrides)
    return RuntimeConnection(**values)


def _run_probe(runtime, handler, **kwargs):
    import asyncio

    transport = httpx.MockTransport(handler)
    return asyncio.run(
        probe_connection(runtime, has_key=True, transport=transport, **kwargs)
    )


def test_probe_success_sends_responses_request():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"id": "resp_1", "output": []})

    result = _run_probe(_runtime(base_url="https://gateway.example.com/v1"), handler)
    assert result["ok"] is True
    assert result["status_code"] == 200
    assert result["model"] == "gpt-6.1-terra"
    assert seen["url"] == "https://gateway.example.com/v1/responses"
    assert seen["auth"] == "Bearer sk-secret-key"
    assert seen["body"]["model"] == "gpt-6.1-terra"
    assert seen["body"]["input"]
    assert seen["body"]["max_output_tokens"] > 0
    assert seen["body"]["tools"] == [{"type": "computer"}]
    assert "computer tool" in result["message"]


def test_probe_rejects_bad_key_without_leaking_it():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={"error": {"message": "Incorrect API key provided: sk-secret-key"}},
        )

    result = _run_probe(_runtime(), handler)
    assert result["ok"] is False
    assert result["status_code"] == 401
    assert "rejected the API key" in result["message"]
    assert "sk-secret-key" not in result["message"]
    assert "[redacted]" in result["message"]


def test_probe_handles_404_429_500_and_text_errors():
    for status, needle in ((404, "base URL"), (429, "rate-limited"), (500, "HTTP 500")):
        result = _run_probe(
            _runtime(), lambda request, s=status: httpx.Response(s, text="nope")
        )
        assert result["ok"] is False
        assert result["status_code"] == status
        assert needle in result["message"]


def test_probe_timeout_and_network_error():
    def timeout(request: httpx.Request):
        raise httpx.ReadTimeout("slow", request=request)

    result = _run_probe(_runtime(), timeout, timeout=1.5)
    assert result["ok"] is False
    assert "1.5s" in result["message"]

    def refused(request: httpx.Request):
        raise httpx.ConnectError("refused", request=request)

    result = _run_probe(_runtime(), refused)
    assert result["ok"] is False
    assert "ConnectError" in result["message"]


def test_probe_gemini_speaks_chat_completions_with_bearer_key():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "pong"}}]})

    runtime = _runtime(
        kind="openai_compatible",
        name="Gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        api_key="AIza-secret-key",
        planner_model="gemini-2.5-flash",
    )
    result = _run_probe(runtime, handler)
    assert result["ok"] is True, result
    assert result["status_code"] == 200
    assert result["model"] == "gemini-2.5-flash"
    assert seen["url"] == (
        "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    )
    assert seen["auth"] == "Bearer AIza-secret-key"
    assert seen["body"]["model"] == "gemini-2.5-flash"
    assert seen["body"]["messages"][0]["role"] == "user"
    assert seen["body"]["max_tokens"] > 0
    # Gemini's compat layer has no Responses API: never send it there.
    assert "tools" not in seen["body"]
    assert "chat completions" in result["message"]


def test_probe_openrouter_uses_chat_completions():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"choices": []})

    runtime = _runtime(
        kind="openai_compatible",
        name="OpenRouter",
        base_url="https://openrouter.ai/api/v1",
        api_key="sk-or-secret",
        planner_model="openai/gpt-4o",
    )
    result = _run_probe(runtime, handler)
    assert result["ok"] is True, result
    assert seen["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert seen["auth"] == "Bearer sk-or-secret"


def test_probe_local_ollama_needs_no_api_key():
    import asyncio

    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": []})

    runtime = _runtime(
        kind="openai_compatible",
        name="Ollama",
        base_url="http://127.0.0.1:11434/v1",
        api_key=None,
        planner_model="llama3",
    )
    transport = httpx.MockTransport(handler)
    result = asyncio.run(probe_connection(runtime, has_key=False, transport=transport))
    assert result["ok"] is True, result
    assert result["model"] == "llama3"
    assert seen["url"] == "http://127.0.0.1:11434/v1/chat/completions"
    # A local server needs no Authorization header at all.
    assert seen["auth"] is None
    assert seen["body"]["model"] == "llama3"


def test_probe_custom_remote_gateway_without_key_still_requires_one():
    import asyncio

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no request should be sent without a key")

    runtime = _runtime(
        kind="openai_compatible",
        name="Remote gateway",
        base_url="https://gateway.example.com/v1",
        api_key=None,
        planner_model="gw-model",
    )
    result = asyncio.run(
        probe_connection(runtime, has_key=False, transport=httpx.MockTransport(handler))
    )
    assert result["ok"] is False
    assert result["status_code"] is None
    assert "API key" in result["message"]


def test_probe_anthropic_uses_messages_api_and_redacts_key():
    seen = {}

    def ok_handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["x_api_key"] = request.headers.get("x-api-key")
        seen["version"] = request.headers.get("anthropic-version")
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"content": [{"type": "text", "text": "pong"}]})

    runtime = _runtime(
        kind="openai_compatible",
        name="Anthropic",
        base_url="https://api.anthropic.com",
        api_key="sk-ant-secret-key",
        planner_model="claude-sonnet-4",
    )
    result = _run_probe(runtime, ok_handler)
    assert result["ok"] is True, result
    assert result["model"] == "claude-sonnet-4"
    assert seen["url"] == "https://api.anthropic.com/v1/messages"
    assert seen["x_api_key"] == "sk-ant-secret-key"
    assert seen["version"] == "2023-06-01"
    assert seen["auth"] is None
    assert seen["body"]["model"] == "claude-sonnet-4"
    assert seen["body"]["max_tokens"] > 0
    assert seen["body"]["messages"][0]["role"] == "user"
    assert "tools" not in seen["body"]
    assert "Messages API" in result["message"]

    def bad_key(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={
                "type": "error",
                "error": {
                    "type": "authentication_error",
                    "message": "invalid x-api-key sk-ant-secret-key",
                },
            },
        )

    failed = _run_probe(runtime, bad_key)
    assert failed["ok"] is False
    assert failed["status_code"] == 401
    assert "rejected the API key" in failed["message"]
    assert "sk-ant-secret-key" not in failed["message"]
    assert "[redacted]" in failed["message"]


def test_probe_demo_and_missing_key_local_paths():
    import asyncio

    demo = asyncio.run(
        probe_connection(
            _runtime(kind="demo", api_key=None, base_url=None, planner_model=""),
            has_key=False,
        )
    )
    assert demo["ok"] is True

    no_key = asyncio.run(probe_connection(_runtime(api_key=None), has_key=True))
    assert no_key["ok"] is False
    assert "No API key" in no_key["message"]

    vault_failed = asyncio.run(
        probe_connection(_runtime(), has_key=True, vault_failed=True)
    )
    assert vault_failed["ok"] is False
    assert "decrypted" in vault_failed["message"]


# ---------------------------------------------------------------------------------------
# HTTP API
# ---------------------------------------------------------------------------------------


@pytest.fixture
def conn_client(make_client, tmp_path):
    store = _store(tmp_path)
    client, orch = make_client(
        app_settings=Settings(companion_url=None, openai_api_key=None),
        connections=store,
    )
    return client, orch, store, tmp_path


def test_api_connections_crud_and_masked_key(conn_client):
    client, _orch, _store_obj, tmp_path = conn_client
    r = client.post(
        "/v1/connections",
        json={"name": "My OpenAI", "kind": "openai", "api_key": "sk-api-secret-4321"},
    )
    assert r.status_code == 201, r.text
    conn = r.json()["connection"]
    assert conn["active"] is True
    assert conn["key_hint"] == "...4321"
    assert conn["has_key"] is True
    assert "api_key" not in conn
    assert "sk-api-secret-4321" not in r.text
    conn_id = conn["id"]

    r = client.get("/v1/connections")
    assert r.status_code == 200
    body = r.json()
    assert body["active_id"] == conn_id
    assert len(body["connections"]) == 1
    assert "sk-api-secret-4321" not in r.text

    # Compatible provider with custom roles.
    r = client.post(
        "/v1/connections",
        json={
            "name": "Local gateway",
            "kind": "openai_compatible",
            "base_url": "http://127.0.0.1:9000/v1",
            "models": {"planner": "local-model"},
        },
    )
    assert r.status_code == 201, r.text
    gw = r.json()["connection"]
    assert gw["models"] == {
        "planner": "local-model",
        "criteria": "local-model",
        "stt": "gpt-4o-transcribe",
    }
    assert gw["active"] is False

    r = client.post(f"/v1/connections/{gw['id']}/activate")
    assert r.status_code == 200
    assert r.json()["connection"]["active"] is True
    assert client.get("/v1/connections").json()["active_id"] == gw["id"]

    r = client.patch(
        f"/v1/connections/{gw['id']}",
        json={"name": "Renamed", "api_key": "gw-key-1111"},
    )
    assert r.status_code == 200
    assert r.json()["connection"]["name"] == "Renamed"
    assert r.json()["connection"]["key_hint"] == "...1111"
    assert "gw-key-1111" not in r.text

    # Health reflects the active connection and its models.
    h = client.get("/health").json()
    assert h["active_connection"] == gw["id"]
    assert h["connection_kind"] == "openai_compatible"
    assert h["model"] == "local-model"
    assert h["planner_available"]["openai"] is True

    r = client.delete(f"/v1/connections/{gw['id']}")
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert client.get("/v1/connections").json()["active_id"] == conn_id

    r = client.get(f"/v1/connections/{gw['id']}")
    assert r.status_code == 404
    assert r.json()["error"] == "connection_not_found"

    # Nothing secret reached the metadata file.
    assert "sk-api-secret-4321" not in (tmp_path / "connections.json").read_text(
        encoding="utf-8"
    )


def test_api_connections_validation_errors(conn_client):
    client, *_ = conn_client
    r = client.post(
        "/v1/connections",
        json={
            "name": "Bad",
            "kind": "openai_compatible",
            "base_url": "http://example.com/v1",
            "api_key": "k",
            "models": {"planner": "m"},
        },
    )
    assert r.status_code == 400
    assert r.json()["error"] == "insecure_base_url"
    r = client.post("/v1/connections", json={"name": "Bad", "kind": "openai"})
    assert r.status_code == 400
    assert r.json()["error"] == "api_key_required"
    r = client.post("/v1/connections", json={"name": "Bad", "kind": "gemini"})
    assert r.status_code == 400
    assert r.json()["error"] == "validation_failed"
    r = client.post("/v1/connections/conn_missing/activate")
    assert r.status_code == 404
    r = client.post("/v1/connections/conn_missing/probe")
    assert r.status_code == 404


def test_api_probe_demo_connection(conn_client):
    client, *_ = conn_client
    conn = client.post("/v1/connections", json={"name": "Demo", "kind": "demo"}).json()[
        "connection"
    ]
    r = client.post(f"/v1/connections/{conn['id']}/probe")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["connection_id"] == conn["id"]
    assert "Demo" in body["message"]


def test_api_demo_connection_blocks_openai_planner(conn_client):
    client, orch, _store_obj, _tmp = conn_client
    client.post("/v1/connections", json={"name": "Demo", "kind": "demo"})
    h = client.get("/health").json()
    assert h["connection_kind"] == "demo"
    assert h["planner_available"]["openai"] is False
    r = client.post(
        "/v1/tasks", json={"goal": "Say hello", "planner": "openai", "desktop": "sim"}
    )
    assert r.status_code == 503
    assert r.json()["error"] == "planner_unavailable"
    # Auto planner falls back to sim on the demo brain.
    r = client.post(
        "/v1/tasks",
        json={
            "goal": "Say hello",
            "planner": "auto",
            "desktop": "sim",
            "sim_plan": [{"done": "hello"}],
        },
    )
    assert r.status_code == 201, r.text
    assert r.json()["task"]["planner"] == "sim"


def test_api_task_uses_active_connection_planner_model(conn_client):
    client, orch, *_ = conn_client
    conn = client.post(
        "/v1/connections",
        json={
            "name": "Gateway",
            "kind": "openai_compatible",
            "base_url": "https://gateway.example.com/v1",
            "api_key": "gw-12345678",
            "models": {"planner": "gateway-planner", "criteria": "gateway-crit"},
        },
    ).json()["connection"]
    creds = orch.credentials()
    assert creds.planner_model == "gateway-planner"
    assert creds.criteria_model == "gateway-crit"
    assert client.get("/health").json()["model"] == "gateway-planner"
    # planner=sim never depends on the OpenAI connection.
    r = client.post(
        "/v1/tasks",
        json={
            "goal": "Write note",
            "planner": "sim",
            "desktop": "sim",
            "sim_plan": [{"done": "ok"}],
        },
    )
    assert r.status_code == 201, r.text
    # Deleting the active connection falls back to env (none here): openai becomes unavailable.
    client.delete(f"/v1/connections/{conn['id']}")
    assert client.get("/health").json()["planner_available"]["openai"] is False
    assert client.get("/health").json()["active_connection"] is None


def test_api_corrupt_metadata_returns_structured_error(make_client, tmp_path):
    store = _store(tmp_path)
    client, _ = make_client(
        app_settings=Settings(companion_url=None, openai_api_key=None),
        connections=store,
    )
    (tmp_path / "connections.json").write_text("garbage", encoding="utf-8")
    from fastapi.testclient import TestClient

    from zoro_brain.app import create_app

    app = create_app(
        Settings(companion_url=None, openai_api_key=None),
        pet=None,
        connections=_store(tmp_path),
    )
    with TestClient(
        app, base_url="http://127.0.0.1:7790", headers={"host": "127.0.0.1:7790"}
    ) as raw_client:
        r = raw_client.get("/v1/connections")
    assert r.status_code == 500
    assert r.json()["error"] == "vault_corrupt"
    assert "JSONDecodeError" not in r.text
