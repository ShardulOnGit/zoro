"""Provider connections and the Windows DPAPI credential vault.

A *connection* is one way for Zoro to reach a model provider:

``openai``
    The official OpenAI API (``https://api.openai.com/v1`` by default). Requires an
    API key.
``openai_compatible``
    Any endpoint that speaks the OpenAI **Responses API with the ``computer`` tool**
    (for example a self-hosted gateway or a local server). HTTPS is required, plain
    HTTP is accepted only for loopback hosts (``127.0.0.1`` / ``localhost`` / ``::1``).
``demo``
    The built-in deterministic brain (``sim`` planner): no key and no network.

Secrets never touch ``connections.json``: API keys are stored in ``secrets.dat``
encrypted with Windows DPAPI (current-user scope, extra entropy bound to Zoro), so
another Windows user or another machine cannot decrypt them. Only a masked hint
(last four characters) is kept in the plain metadata file for display.
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal
from urllib.parse import urlsplit

import httpx

from .models import utc_now

ConnectionKind = Literal["openai", "openai_compatible", "demo"]
CONNECTION_KINDS: tuple[str, ...] = ("openai", "openai_compatible", "demo")

DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_PLANNER_MODEL = "gpt-6.1-terra"
DEFAULT_STT_MODEL = "gpt-4o-transcribe"
DEFAULT_CRITERIA_MODEL = DEFAULT_PLANNER_MODEL

_LOOPBACK_NAMES = frozenset({"localhost", "127.0.0.1", "::1"})
_VAULT_ENTROPY = b"Zoro.CredentialVault.v1"
_CRYPTPROTECT_UI_FORBIDDEN = 0x1


class VaultError(RuntimeError):
    """The DPAPI vault could not encrypt or decrypt data."""


class ConnectionStoreError(Exception):
    """A connection operation failed; ``status``/``error`` map straight to the API."""

    def __init__(self, status: int, error: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.error = error
        self.message = message


@dataclass(frozen=True)
class OpenAICredentials:
    """Effective credentials + model roles for the OpenAI-style plane."""

    api_key: str | None = None
    base_url: str | None = None
    planner_model: str = DEFAULT_PLANNER_MODEL
    criteria_model: str = DEFAULT_CRITERIA_MODEL
    stt_model: str = DEFAULT_STT_MODEL
    kind: str = "env"
    error: str | None = None

    @property
    def available(self) -> bool:
        return bool(self.api_key)


@dataclass(frozen=True)
class RuntimeConnection:
    """A connection with its decrypted secret, ready to build provider clients."""

    id: str
    name: str
    kind: str
    base_url: str | None
    api_key: str | None
    planner_model: str
    criteria_model: str
    stt_model: str


# ---------------------------------------------------------------------------------------
# Windows DPAPI (ctypes, standard library only)
# ---------------------------------------------------------------------------------------


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _require_windows_dpapi() -> tuple[Any, Any]:
    if sys.platform != "win32":  # pragma: no cover - exercised on Windows only
        raise VaultError(
            "The credential vault requires Windows DPAPI; secrets cannot be stored safely on this platform."
        )
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    blob_ptr = ctypes.POINTER(_DataBlob)
    crypt32.CryptProtectData.argtypes = [
        blob_ptr,
        ctypes.c_wchar_p,
        blob_ptr,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        blob_ptr,
    ]
    crypt32.CryptProtectData.restype = ctypes.c_bool
    crypt32.CryptUnprotectData.argtypes = [
        blob_ptr,
        ctypes.POINTER(ctypes.c_wchar_p),
        blob_ptr,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        blob_ptr,
    ]
    crypt32.CryptUnprotectData.restype = ctypes.c_bool
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    return crypt32, kernel32


def _in_blob(data: bytes, keepalive: list[Any]) -> tuple[_DataBlob, Any]:
    buf = ctypes.create_string_buffer(data, len(data))
    keepalive.append(buf)
    return _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def dpapi_protect(data: bytes, entropy: bytes = _VAULT_ENTROPY) -> bytes:
    """Encrypt ``data`` for the current Windows user (DPAPI, user scope)."""
    crypt32, _ = _require_windows_dpapi()
    keep: list[Any] = []
    in_blob, _ = _in_blob(data, keep)
    ent_blob, _ = _in_blob(entropy, keep)
    out = _DataBlob()
    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "Zoro credential vault",
        ctypes.byref(ent_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out),
    )
    if not ok:
        raise VaultError(
            f"Windows DPAPI encryption failed (error {ctypes.get_last_error()})."
        )
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)  # type: ignore[attr-defined]


def dpapi_unprotect(data: bytes, entropy: bytes = _VAULT_ENTROPY) -> bytes:
    """Decrypt a blob produced by :func:`dpapi_protect` for the same Windows user."""
    crypt32, kernel32 = _require_windows_dpapi()
    keep: list[Any] = []
    in_blob, _ = _in_blob(data, keep)
    ent_blob, _ = _in_blob(entropy, keep)
    out = _DataBlob()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        ctypes.byref(ent_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out),
    )
    if not ok:
        raise VaultError(
            "Windows DPAPI decryption failed: the vault was created by another user or "
            f"is damaged (error {ctypes.get_last_error()})."
        )
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


# ---------------------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------------------


def default_data_dir() -> Path:
    """Per-user application data directory (``%APPDATA%\\Zoro`` on Windows)."""
    override = (os.environ.get("ZORO_DATA_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    appdata = (os.environ.get("APPDATA") or "").strip()
    if appdata:
        return Path(appdata) / "Zoro"
    return Path.home() / ".zoro"


def _is_loopback_hostname(hostname: str) -> bool:
    return hostname.strip().rstrip(".").lower() in _LOOPBACK_NAMES


def validate_base_url(raw: str | None, kind: str) -> str | None:
    """Validate a provider base URL; plain HTTP is accepted only for loopback hosts."""
    value = (raw or "").strip()
    if kind == "demo":
        if value:
            raise ConnectionStoreError(
                400, "invalid_connection", "The demo brain has no base URL."
            )
        return None
    if not value:
        if kind == "openai":
            return DEFAULT_OPENAI_BASE_URL
        raise ConnectionStoreError(
            400,
            "invalid_connection",
            "An OpenAI-compatible connection needs a base URL (for example https://host/v1).",
        )
    if len(value) > 2048:
        raise ConnectionStoreError(
            400, "invalid_connection", "The base URL is too long."
        )
    if any(ch in value for ch in ("\r", "\n", "\t", " ")):
        raise ConnectionStoreError(
            400, "invalid_connection", "The base URL must not contain whitespace."
        )
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ConnectionStoreError(
            400,
            "invalid_connection",
            "The base URL must be an absolute http(s) URL such as https://api.example.com/v1.",
        )
    if parts.username is not None or parts.password is not None:
        raise ConnectionStoreError(
            400,
            "invalid_connection",
            "Do not put credentials in the base URL; use the API key field instead.",
        )
    if parts.query or parts.fragment:
        raise ConnectionStoreError(
            400,
            "invalid_connection",
            "The base URL must not contain a query or fragment.",
        )
    if parts.scheme == "http" and not _is_loopback_hostname(parts.hostname):
        raise ConnectionStoreError(
            400,
            "insecure_base_url",
            "Plain http:// is only allowed for loopback servers (127.0.0.1 / localhost / ::1); "
            "use https:// for any other host.",
        )
    return value.rstrip("/")


def _clean_api_key(raw: Any, *, required: bool) -> str | None:
    if raw is None:
        if required:
            raise ConnectionStoreError(
                400, "api_key_required", "This connection requires an API key."
            )
        return None
    if not isinstance(raw, str):
        raise ConnectionStoreError(
            400, "invalid_connection", "The API key must be text."
        )
    key = raw.strip()
    if not key:
        if required:
            raise ConnectionStoreError(
                400, "api_key_required", "This connection requires an API key."
            )
        return None
    if len(key) > 4096:
        raise ConnectionStoreError(
            400, "invalid_connection", "The API key is too long."
        )
    if any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in key):
        raise ConnectionStoreError(
            400,
            "invalid_connection",
            "The API key must not contain spaces or control characters.",
        )
    return key


def _clean_name(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ConnectionStoreError(400, "invalid_connection", "The name must be text.")
    name = " ".join(raw.split())
    if not name:
        raise ConnectionStoreError(400, "invalid_connection", "The name is required.")
    if len(name) > 64:
        raise ConnectionStoreError(
            400, "invalid_connection", "The name is limited to 64 characters."
        )
    if any(ord(ch) < 0x20 for ch in name):
        raise ConnectionStoreError(
            400, "invalid_connection", "The name contains control characters."
        )
    return name


def _clean_models(raw: Any, kind: str, defaults: dict[str, str]) -> dict[str, str]:
    if kind == "demo":
        return {}
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConnectionStoreError(
            400,
            "invalid_connection",
            "`models` must be an object with planner/criteria/stt.",
        )
    allowed = {"planner", "criteria", "stt"}
    unknown = set(raw) - allowed
    if unknown:
        raise ConnectionStoreError(
            400,
            "invalid_connection",
            f"Unknown model role(s): {', '.join(sorted(unknown))}. Allowed: planner, criteria, stt.",
        )
    out = dict(defaults)
    for role, value in raw.items():
        if value is None:
            continue
        if not isinstance(value, str):
            raise ConnectionStoreError(
                400, "invalid_connection", f"models.{role} must be text."
            )
        value = value.strip()
        if not value:
            continue
        if len(value) > 100 or any(ord(ch) < 0x20 for ch in value):
            raise ConnectionStoreError(
                400,
                "invalid_connection",
                f"models.{role} is not a valid model name (1-100 printable characters).",
            )
        out[role] = value
    if kind == "openai_compatible" and not (raw.get("planner") or "").strip():
        raise ConnectionStoreError(
            400,
            "model_required",
            "An OpenAI-compatible connection needs `models.planner` (the model name at that provider).",
        )
    # Criteria defaults to the planner model unless explicitly chosen.
    if kind == "openai_compatible" and not (raw.get("criteria") or "").strip():
        out["criteria"] = out["planner"]
    return {role: out[role] for role in ("planner", "criteria", "stt")}


def _key_hint(key: str) -> str:
    tail = key[-4:] if len(key) >= 4 else key
    return f"...{tail}" if tail else ""


# ---------------------------------------------------------------------------------------
# Connection store
# ---------------------------------------------------------------------------------------


class ConnectionStore:
    """Persistent connection metadata + DPAPI-encrypted secrets, safe across threads."""

    def __init__(
        self,
        data_dir: str | os.PathLike[str],
        *,
        protector: Callable[[bytes], bytes] | None = None,
        deprotector: Callable[[bytes], bytes] | None = None,
        default_models: dict[str, str] | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self._connections_path = self.data_dir / "connections.json"
        self._secrets_path = self.data_dir / "secrets.dat"
        self._protector = protector or dpapi_protect
        self._deprotector = deprotector or dpapi_unprotect
        self._lock = threading.RLock()
        self._defaults = {
            "planner": DEFAULT_PLANNER_MODEL,
            "criteria": DEFAULT_CRITERIA_MODEL,
            "stt": DEFAULT_STT_MODEL,
        }
        if default_models:
            for role in ("planner", "criteria", "stt"):
                value = (default_models.get(role) or "").strip()
                if value:
                    self._defaults[role] = value
        self._state: dict[str, Any] | None = None
        self._secrets: dict[str, str] | None = None
        self._secrets_error: str | None = None

    # ---- persistence -------------------------------------------------------------
    def _empty_state(self) -> dict[str, Any]:
        return {"version": 1, "active_id": None, "connections": []}

    def _load_state(self) -> dict[str, Any]:
        if self._state is not None:
            return self._state
        if not self._connections_path.exists():
            self._state = self._empty_state()
            return self._state
        try:
            data = json.loads(self._connections_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ConnectionStoreError(
                500,
                "vault_corrupt",
                "The connections file is damaged and could not be read. Restore it from a "
                "backup or delete it to start over (stored keys stay in secrets.dat).",
            ) from exc
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("connections"), list)
            or data.get("version") != 1
        ):
            raise ConnectionStoreError(
                500, "vault_corrupt", "The connections file has an unknown format."
            )
        self._state = data
        return data

    def _save_state(self) -> None:
        assert self._state is not None
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._connections_path.with_suffix(".json.tmp")
        payload = json.dumps(self._state, indent=2, ensure_ascii=True)
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, self._connections_path)

    def _read_secrets(self) -> dict[str, str]:
        if self._secrets is not None:
            return self._secrets
        if self._secrets_error is not None:
            return {}
        if not self._secrets_path.exists():
            self._secrets = {}
            return self._secrets
        try:
            raw = base64.b64decode(self._secrets_path.read_text(encoding="ascii"))
            plain = self._deprotector(raw)
            data = json.loads(plain.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("secret payload is not an object")
            self._secrets = {str(k): str(v) for k, v in data.items()}
        except Exception as exc:  # noqa: BLE001 - any vault problem fails closed
            self._secrets_error = type(exc).__name__
            self._secrets = {}
        return self._secrets

    def _write_secrets(self, secrets: dict[str, str]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        plain = json.dumps(secrets, ensure_ascii=True).encode("utf-8")
        blob = self._protector(plain)
        encoded = base64.b64encode(blob)
        tmp = self._secrets_path.with_suffix(".dat.tmp")
        tmp.write_bytes(encoded)
        os.replace(tmp, self._secrets_path)
        self._secrets = dict(secrets)
        self._secrets_error = None

    # ---- views -------------------------------------------------------------------
    def _view(self, record: dict[str, Any], active_id: str | None) -> dict[str, Any]:
        return {
            "id": record["id"],
            "name": record["name"],
            "kind": record["kind"],
            "base_url": record.get("base_url"),
            "models": dict(record.get("models") or {}),
            "has_key": bool(record.get("has_key")),
            "key_hint": record.get("key_hint") or "",
            "active": record["id"] == active_id,
            "created_at": record.get("created_at"),
            "updated_at": record.get("updated_at"),
        }

    def _find(self, state: dict[str, Any], conn_id: str) -> dict[str, Any]:
        for record in state["connections"]:
            if record.get("id") == conn_id:
                return record
        raise ConnectionStoreError(
            404, "connection_not_found", f"No connection with id {conn_id!r}."
        )

    # ---- public API --------------------------------------------------------------
    def list_connections(self) -> list[dict[str, Any]]:
        with self._lock:
            state = self._load_state()
            active_id = state.get("active_id")
            return [self._view(record, active_id) for record in state["connections"]]

    def get_connection(self, conn_id: str) -> dict[str, Any]:
        with self._lock:
            state = self._load_state()
            return self._view(self._find(state, conn_id), state.get("active_id"))

    def active_id(self) -> str | None:
        with self._lock:
            return self._load_state().get("active_id")

    def create(self, payload: dict[str, Any]) -> dict[str, Any]:
        kind = payload.get("kind")
        if kind not in CONNECTION_KINDS:
            raise ConnectionStoreError(
                400,
                "invalid_connection",
                "kind must be one of: openai, openai_compatible, demo.",
            )
        name = _clean_name(payload.get("name"))
        base_url = validate_base_url(payload.get("base_url"), kind)
        models = _clean_models(payload.get("models"), kind, self._defaults)
        if kind == "demo":
            if payload.get("api_key"):
                raise ConnectionStoreError(
                    400,
                    "invalid_connection",
                    "The demo brain needs no API key.",
                )
            api_key = None
        else:
            api_key = _clean_api_key(payload.get("api_key"), required=kind == "openai")

        with self._lock:
            state = self._load_state()
            conn_id = "conn_" + uuid.uuid4().hex[:12]
            now = utc_now()
            record = {
                "id": conn_id,
                "name": name,
                "kind": kind,
                "base_url": base_url,
                "models": models,
                "has_key": api_key is not None,
                "key_hint": _key_hint(api_key) if api_key else "",
                "created_at": now,
                "updated_at": now,
            }
            if api_key is not None:
                secrets = dict(self._read_secrets())
                if self._secrets_error is not None:
                    # Do not overwrite a vault we could not read: it may hold other keys.
                    raise ConnectionStoreError(
                        500,
                        "vault_unavailable",
                        "The credential vault could not be decrypted, so new keys cannot be "
                        "saved safely. Remove secrets.dat to reset the vault and re-enter keys.",
                    )
                secrets[conn_id] = api_key
                self._write_secrets(secrets)
            elif self._secrets_error is None:
                # Make sure an existing secrets file stays readable; nothing to write.
                pass
            state["connections"].append(record)
            if not state.get("active_id"):
                state["active_id"] = conn_id
            self._save_state()
            return self._view(record, state.get("active_id"))

    def update(self, conn_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            state = self._load_state()
            record = self._find(state, conn_id)
            kind = record["kind"]
            if "name" in patch and patch["name"] is not None:
                record["name"] = _clean_name(patch["name"])
            if "base_url" in patch and patch["base_url"] is not None:
                record["base_url"] = validate_base_url(patch["base_url"], kind)
            if "models" in patch and patch["models"] is not None:
                merged = dict(record.get("models") or {})
                merged.update(patch["models"])
                record["models"] = _clean_models(merged, kind, self._defaults)
            if "api_key" in patch and patch["api_key"] is not None:
                if kind == "demo":
                    if patch["api_key"]:
                        raise ConnectionStoreError(
                            400,
                            "invalid_connection",
                            "The demo brain needs no API key.",
                        )
                else:
                    raw_key = patch["api_key"]
                    if isinstance(raw_key, str) and not raw_key.strip():
                        if kind == "openai":
                            raise ConnectionStoreError(
                                400,
                                "api_key_required",
                                "The OpenAI connection needs an API key; delete the connection instead.",
                            )
                        new_key = None
                    else:
                        new_key = _clean_api_key(raw_key, required=kind == "openai")
                    secrets = dict(self._read_secrets())
                    if self._secrets_error is not None and new_key is not None:
                        raise ConnectionStoreError(
                            500,
                            "vault_unavailable",
                            "The credential vault could not be decrypted, so keys cannot be "
                            "updated. Remove secrets.dat to reset the vault and re-enter keys.",
                        )
                    if new_key is not None:
                        secrets[conn_id] = new_key
                        record["has_key"] = True
                        record["key_hint"] = _key_hint(new_key)
                    else:
                        secrets.pop(conn_id, None)
                        record["has_key"] = False
                        record["key_hint"] = ""
                    if new_key is not None or self._secrets_error is None:
                        self._write_secrets(secrets)
            record["updated_at"] = utc_now()
            self._save_state()
            return self._view(record, state.get("active_id"))

    def delete(self, conn_id: str) -> None:
        with self._lock:
            state = self._load_state()
            record = self._find(state, conn_id)
            state["connections"] = [
                r for r in state["connections"] if r.get("id") != conn_id
            ]
            if state.get("active_id") == conn_id:
                remaining = state["connections"]
                state["active_id"] = remaining[0]["id"] if remaining else None
            if self._secrets_error is None and self._read_secrets():
                secrets = dict(self._read_secrets())
                if secrets.pop(conn_id, None) is not None:
                    self._write_secrets(secrets)
            elif not record.get("has_key"):
                pass
            self._save_state()

    def activate(self, conn_id: str) -> dict[str, Any]:
        with self._lock:
            state = self._load_state()
            record = self._find(state, conn_id)
            if record["kind"] == "openai" and not record.get("has_key"):
                raise ConnectionStoreError(
                    400,
                    "api_key_required",
                    "Set an API key before activating this connection.",
                )
            state["active_id"] = conn_id
            self._save_state()
            return self._view(record, conn_id)

    # ---- runtime credentials -----------------------------------------------------
    def runtime(self, conn_id: str | None = None) -> RuntimeConnection | None:
        with self._lock:
            state = self._load_state()
            target = conn_id or state.get("active_id")
            if not target:
                return None
            record = self._find(state, target)
            kind = record["kind"]
            models = record.get("models") or {}
            api_key: str | None = None
            if kind != "demo":
                api_key = self._read_secrets().get(record["id"])
                if (
                    api_key is None
                    and record.get("has_key")
                    and self._secrets_error is None
                ):
                    # Metadata says a key exists but the vault has none for it: fail closed.
                    self._secrets_error = "missing secret"
            return RuntimeConnection(
                id=record["id"],
                name=record["name"],
                kind=kind,
                base_url=record.get("base_url"),
                api_key=api_key,
                planner_model=models.get("planner") or self._defaults["planner"],
                criteria_model=models.get("criteria") or self._defaults["criteria"],
                stt_model=models.get("stt") or self._defaults["stt"],
            )

    def credentials(
        self, env_fallback: OpenAICredentials | None = None
    ) -> OpenAICredentials:
        """Effective OpenAI-plane credentials: the active connection wins over env vars.

        With no connections file or no active connection, ``env_fallback`` is returned
        unchanged (so a developer's ``OPENAI_API_KEY`` keeps working). Once a ``demo``
        connection is active the OpenAI plane is deliberately unavailable.
        """
        fallback = env_fallback or OpenAICredentials()
        with self._lock:
            try:
                state = self._load_state()
            except ConnectionStoreError as exc:
                return OpenAICredentials(kind="error", error=exc.message)
            target = state.get("active_id")
            if not target:
                return fallback
            try:
                record = self._find(state, target)
            except ConnectionStoreError as exc:
                return OpenAICredentials(kind="error", error=exc.message)
            kind = record["kind"]
            if kind == "demo":
                return OpenAICredentials(kind="demo")
            models = record.get("models") or {}
            api_key = self._read_secrets().get(record["id"])
            error: str | None = None
            if self._secrets_error is not None and record.get("has_key"):
                error = (
                    "The credential vault could not be decrypted (it may belong to another "
                    "Windows user or be damaged). Re-enter the API key in Connections."
                )
            elif record.get("has_key") and not api_key:
                error = "The API key for the active connection is missing from the vault. Re-enter it."
            elif kind == "openai" and not api_key:
                error = "The active OpenAI connection has no API key. Add one in Connections."
            return OpenAICredentials(
                api_key=api_key,
                base_url=record.get("base_url"),
                planner_model=models.get("planner") or self._defaults["planner"],
                criteria_model=models.get("criteria") or self._defaults["criteria"],
                stt_model=models.get("stt") or self._defaults["stt"],
                kind=kind,
                error=error,
            )

    # ---- probing -----------------------------------------------------------------
    async def probe(
        self,
        conn_id: str,
        *,
        timeout: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            state = self._load_state()
            record = self._find(state, conn_id)
            runtime = self.runtime(conn_id)
            assert runtime is not None
            vault_failed = self._secrets_error is not None
        return await probe_connection(
            runtime,
            has_key=bool(record.get("has_key")),
            vault_failed=vault_failed and bool(record.get("has_key")),
            timeout=timeout,
            transport=transport,
        )


# ---------------------------------------------------------------------------------------
# Connection probe (live provider check)
# ---------------------------------------------------------------------------------------


def _provider_error_text(response: httpx.Response, api_key: str | None) -> str:
    try:
        data = response.json()
    except ValueError:
        text = response.text or ""
    else:
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                text = str(err.get("message") or "")
            else:
                text = str(err or data.get("message") or "")
        else:
            text = ""
    if api_key:
        text = text.replace(api_key, "[redacted]")
    text = " ".join(text.split())
    return text[:200]


_ANTHROPIC_DEFAULT_BASE_URL = "https://api.anthropic.com"
_ANTHROPIC_VERSION = "2023-06-01"


def _probe_target(runtime: RuntimeConnection) -> tuple[str, str, str]:
    """Return ``(provider, url, display_base)`` for the API surface Zoro will actually use.

    The probe must speak the same protocol as the planner the orchestrator picks for this
    connection, otherwise a working Gemini / OpenRouter / Ollama / Anthropic setup would be
    reported as broken (or worse, a broken one as working).
    """
    from .providers import ANTHROPIC, GEMINI, OLLAMA, OPENROUTER, detect_provider

    creds = OpenAICredentials(
        api_key=runtime.api_key,
        base_url=runtime.base_url,
        planner_model=runtime.planner_model,
        kind=runtime.kind,
    )
    provider = detect_provider(creds)
    if provider == ANTHROPIC:
        base = (runtime.base_url or _ANTHROPIC_DEFAULT_BASE_URL).rstrip("/")
        return provider, f"{base}/v1/messages", base
    base = (runtime.base_url or DEFAULT_OPENAI_BASE_URL).rstrip("/")
    if provider in (GEMINI, OPENROUTER, OLLAMA):
        return provider, f"{base}/chat/completions", base
    return provider, f"{base}/responses", base


async def probe_connection(
    runtime: RuntimeConnection,
    *,
    has_key: bool,
    vault_failed: bool = False,
    timeout: float = 15.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Send one minimal request matching the provider's real API surface.

    OpenAI / Responses gateways get a tiny Responses call that also checks the
    ``computer`` tool; Gemini, OpenRouter and local Ollama get a chat-completions call;
    Anthropic gets a minimal Messages call. A local Ollama server needs no API key.
    """
    if runtime.kind == "demo":
        return {
            "ok": True,
            "status_code": None,
            "message": "Demo brain is built in: no network or API key needed. It only runs scripted tasks.",
            "latency_ms": 0,
            "model": None,
        }
    if vault_failed:
        return {
            "ok": False,
            "status_code": None,
            "message": "The stored API key could not be decrypted from the credential vault.",
            "latency_ms": 0,
            "model": runtime.planner_model,
        }

    provider, url, display_base = _probe_target(runtime)
    keyless_local = provider == "ollama" and not runtime.api_key and not has_key
    if not runtime.api_key and not keyless_local:
        if runtime.kind == "openai" or has_key:
            message = "No API key is available for this connection."
        else:
            message = "Enter an API key first; this provider needs one for the check."
        return {
            "ok": False,
            "status_code": None,
            "message": message,
            "latency_ms": 0,
            "model": runtime.planner_model,
        }

    headers: dict[str, str] = {"Content-Type": "application/json"}
    if provider == "anthropic":
        headers["x-api-key"] = runtime.api_key or ""
        headers["anthropic-version"] = _ANTHROPIC_VERSION
        body: dict[str, Any] = {
            "model": runtime.planner_model,
            "max_tokens": 16,
            "messages": [
                {"role": "user", "content": "Reply with the single word: pong."}
            ],
        }
        success_message = (
            f"Connected: {runtime.planner_model} answered the Anthropic Messages API."
        )
        reject_hint = (
            "The provider rejected the request (HTTP 400): check the model name and "
            "that this Anthropic endpoint accepts the Messages API."
        )
        not_found_hint = (
            f"HTTP 404: check the base URL and that model {runtime.planner_model!r} "
            "exists at this Anthropic endpoint."
        )
    elif provider in ("gemini", "openrouter", "ollama"):
        if runtime.api_key:
            headers["Authorization"] = f"Bearer {runtime.api_key}"
        body = {
            "model": runtime.planner_model,
            "messages": [
                {"role": "user", "content": "Reply with the single word: pong."}
            ],
            "max_tokens": 16,
        }
        success_message = (
            f"Connected: {runtime.planner_model} answered the OpenAI-compatible "
            "chat completions API."
        )
        reject_hint = (
            "The provider rejected the request (HTTP 400): check the model name and the "
            "base URL for this OpenAI-compatible chat completions endpoint."
        )
        not_found_hint = (
            f"HTTP 404: check the base URL and that model {runtime.planner_model!r} "
            "exists at this provider."
        )
    else:
        headers["Authorization"] = f"Bearer {runtime.api_key}"
        body = {
            "model": runtime.planner_model,
            "input": "Reply with the single word: pong. Do not call any tool.",
            "max_output_tokens": 16,
            # Zoro's planner drives the Responses API `computer` tool; an endpoint that
            # rejects the tool definition here cannot run Zoro tasks even if chat
            # completions work.
            "tools": [{"type": "computer"}],
        }
        success_message = (
            f"Connected: {runtime.planner_model} answered the Responses API and accepted "
            "the computer tool."
        )
        reject_hint = (
            "The provider rejected the request (HTTP 400): this endpoint or model must "
            "support the Responses API with the `computer` tool."
        )
        not_found_hint = (
            f"HTTP 404: check the base URL and that model {runtime.planner_model!r} exists "
            "and supports the Responses API with the computer tool."
        )

    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(
            timeout=timeout, transport=transport, follow_redirects=False
        ) as client:
            response = await client.post(url, headers=headers, json=body)
    except httpx.TimeoutException:
        return {
            "ok": False,
            "status_code": None,
            "message": f"The provider did not answer within {timeout:g}s.",
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "model": runtime.planner_model,
        }
    except httpx.HTTPError as exc:
        return {
            "ok": False,
            "status_code": None,
            "message": f"Could not reach {display_base}: {type(exc).__name__}.",
            "latency_ms": int((time.perf_counter() - started) * 1000),
            "model": runtime.planner_model,
        }
    latency_ms = int((time.perf_counter() - started) * 1000)
    status = response.status_code
    if 200 <= status < 300:
        return {
            "ok": True,
            "status_code": status,
            "message": success_message,
            "latency_ms": latency_ms,
            "model": runtime.planner_model,
        }
    detail = _provider_error_text(response, runtime.api_key)
    if status in (401, 403):
        message = f"The provider rejected the API key (HTTP {status})."
    elif status == 400:
        message = reject_hint
    elif status == 404:
        message = not_found_hint
    elif status == 429:
        message = "The provider rate-limited or quota-limited this key (HTTP 429)."
    else:
        message = f"The provider returned HTTP {status}."
    if detail:
        message += f" Provider said: {detail}"
    return {
        "ok": False,
        "status_code": status,
        "message": message,
        "latency_ms": latency_ms,
        "model": runtime.planner_model,
    }


def credential_fingerprint(creds: OpenAICredentials) -> str:
    """Short, non-reversible cache key so clients rebuild when the active key changes."""
    raw = f"{creds.kind}|{creds.base_url or ''}|{creds.api_key or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def is_gemini(creds: OpenAICredentials) -> bool:
    """True when the active connection points at Gemini's OpenAI-compatible endpoint.

    Gemini's compat layer (https://aistudio.google.com/docs/openai) exposes
    ``chat.completions`` (with function calling, vision and ``input_audio``) but NOT
    the Responses API or ``audio.transcriptions``. When this returns True the brain
    must use the Gemini-specific planner / transcriber / criteria suggester instead
    of the OpenAI Responses-API implementations. Detected by base URL or model name.
    """
    base = (creds.base_url or "").lower()
    model = (creds.planner_model or "").lower()
    return "generativelanguage.googleapis.com" in base or model.startswith("gemini")


__all__ = [
    "CONNECTION_KINDS",
    "ConnectionStore",
    "ConnectionStoreError",
    "DEFAULT_CRITERIA_MODEL",
    "DEFAULT_OPENAI_BASE_URL",
    "DEFAULT_PLANNER_MODEL",
    "DEFAULT_STT_MODEL",
    "OpenAICredentials",
    "RuntimeConnection",
    "VaultError",
    "credential_fingerprint",
    "default_data_dir",
    "dpapi_protect",
    "dpapi_unprotect",
    "is_gemini",
    "probe_connection",
    "validate_base_url",
]
