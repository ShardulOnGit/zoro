"""FastAPI application for Zoro Brain.

Routes
------
GET  /health, /v1/health                  service + planner + voice availability
POST /v1/tasks                            submit a task (201, runs in the background)
GET  /v1/tasks                            list tasks (newest first)
GET  /v1/tasks/{id}                       task snapshot (steps, claim, verification, stats)
GET  /v1/perceive                          UIA snapshot of the foreground window (503 when unavailable)
POST /v1/tasks/{id}/cancel                cancel a running / awaiting task
POST /v1/tasks/{id}/question              answer a mid-task question (planner `ask_user`)
POST /v1/sessions/{id}/approve            approve or deny a pending safety approval
POST /v1/voice/transcribe                 raw WAV body -> {transcript} (speech-to-text)
POST /v1/voice                            raw WAV body -> transcript, wake word, spoken goal -> task
WS   /v1/sessions/{id}?after=<seq>        replay events after `after`, then stream live until
                                          the terminal event, then send `stream.end` and close
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
from contextlib import asynccontextmanager
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Literal

from fastapi import FastAPI, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from . import __version__
from .config import Settings
from .connections import ConnectionStore, ConnectionStoreError
from .events import TERMINAL_EVENT_TYPES
from .history import HistoryStore
from .mcp import McpManager
from .models import (
    ApproveRequest,
    AnswerRequest,
    ConnectionCreateRequest,
    ConnectionListResponse,
    ConnectionProbeResponse,
    ConnectionResponse,
    ConnectionUpdateRequest,
    CreateTaskResponse,
    Criterion,
    HealthResponse,
    TaskRequest,
    TaskView,
    UndoResponse,
    TranscribeResponse,
    VoiceTaskResponse,
    utc_now,
)
from .orchestrator import ApiError, DesktopFactory, Orchestrator, PlannerFactory
from . import i18n, perception
from .policies import (
    PoliciesResponse,
    PolicyError,
    PolicyStore,
    PolicyUpdateRequest,
)
from .routines import (
    RoutineCreateRequest,
    RoutineError,
    RoutineListResponse,
    RoutineResponse,
    RoutineRunResponse,
    RoutineScheduler,
    RoutineStore,
    RoutineUpdateRequest,
)
from .security import RateLimiter, SecurityMiddleware
from .voice import (
    Transcriber,
    VoiceError,
    VoiceService,
    effective_stt_model,
    match_wake,
)
from .wake_word import is_local_speech_available

logger = logging.getLogger("zoro_brain.app")


@lru_cache(maxsize=1)
def _offline_wake_available() -> bool:
    """Cached probe for Windows local speech recognition (used by /health).

    The registry probe is cheap but /health is polled, so we resolve it once per
    process. Failures are reported as False by :func:`is_local_speech_available`.
    """
    return is_local_speech_available()


class TaskListResponse(BaseModel):
    tasks: list[TaskView]


def _error_payload(error: str, message: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"ok": False, "error": error, "message": message}
    payload.update(extra)
    return payload


def create_app(
    settings: Settings | None = None,
    *,
    pet: Any = None,
    planner_factory: PlannerFactory | None = None,
    desktop_factory: DesktopFactory | None = None,
    criteria_suggester: Any = None,
    transcriber: Transcriber | None = None,
    transcriber_factory: Callable[[Settings], Transcriber] | None = None,
    connections: ConnectionStore | None = None,
    history: HistoryStore | None = None,
    routines: RoutineStore | None = None,
    policies: PolicyStore | None = None,
    backups: Any = None,
    mcp: Any = None,
) -> FastAPI:
    """Build the ASGI app. Dependencies can be injected for tests."""
    settings = settings or Settings.from_env()
    if connections is None and settings.data_dir:
        connections = ConnectionStore(settings.data_dir)
    if policies is None:
        policies = PolicyStore(
            Path(settings.data_dir) / "policies.json" if settings.data_dir else None
        )
    db_path = Path(settings.data_dir) / "zoro.db" if settings.data_dir else None
    owns_history = history is None
    owns_routines = routines is None
    if history is None and db_path is not None:
        history = HistoryStore(db_path)
    if routines is None and db_path is not None:
        routines = RoutineStore(db_path)
    if mcp is None:
        mcp = McpManager.from_settings(settings)
    orchestrator = Orchestrator(
        settings,
        pet=pet,
        planner_factory=planner_factory,
        desktop_factory=desktop_factory,
        criteria_suggester=criteria_suggester,
        connections=connections,
        history=history,
        policies=policies,
        backups=backups,
        mcp=mcp,
    )
    voice_service = VoiceService(
        settings,
        orchestrator,
        transcriber=transcriber,
        transcriber_factory=transcriber_factory,
    )

    async def _enqueue_routine(routine: dict[str, Any]) -> str:
        criteria = [
            Criterion.model_validate(item)
            for item in (routine.get("success_criteria") or [])
        ]
        request = TaskRequest(
            goal=routine["goal"],
            planner=routine["planner"],
            desktop=routine["desktop"],
            auto_criteria=bool(routine.get("auto_criteria")) and not criteria,
            success_criteria=criteria,
            max_steps=int(routine.get("max_steps", 20)),
            max_seconds=float(routine.get("max_seconds", 240.0)),
            metadata={
                "source": "routine",
                "routine_id": routine["id"],
                "routine_name": routine["name"],
            },
        )
        view = await orchestrator.create_task(request)
        return view.id

    scheduler: RoutineScheduler | None = None
    if routines is not None:
        scheduler = RoutineScheduler(
            routines, _enqueue_routine, poll_seconds=settings.routine_poll_seconds
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        active_scheduler = app.state.routine_scheduler
        if active_scheduler is not None:
            active_scheduler.start()
        try:
            yield
        finally:
            if active_scheduler is not None:
                await active_scheduler.stop()
            await app.state.orchestrator.shutdown()
            await app.state.voice_service.aclose()
            if owns_history and history is not None:
                history.close()
            if owns_routines and routines is not None:
                routines.close()

    app = FastAPI(
        title="Zoro Brain",
        version=__version__,
        description="Streaming desktop-agent orchestrator: perceive, plan, gate, act, verify. Voice: POST raw WAV to /v1/voice.",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.orchestrator = orchestrator
    app.state.voice_service = voice_service
    app.state.connections = connections
    app.state.policies = policies
    app.state.history = history
    app.state.routines = routines
    app.state.routine_scheduler = scheduler
    # Host/Origin validation + bearer-token auth run before any route or body parsing.
    app.add_middleware(SecurityMiddleware, settings=settings)
    voice_limiter = RateLimiter(settings.voice_per_minute, 60.0)

    # ---- error handling ----------------------------------------------------------
    @app.exception_handler(ApiError)
    async def _api_error(_request: Any, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status, content=_error_payload(exc.error, exc.message)
        )

    @app.exception_handler(VoiceError)
    async def _voice_error(_request: Any, exc: VoiceError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status, content=_error_payload(exc.error, exc.message)
        )

    @app.exception_handler(ConnectionStoreError)
    async def _connection_error(
        _request: Any, exc: ConnectionStoreError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status, content=_error_payload(exc.error, exc.message)
        )

    @app.exception_handler(RoutineError)
    async def _routine_error(_request: Any, exc: RoutineError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status, content=_error_payload(exc.error, exc.message)
        )

    @app.exception_handler(PolicyError)
    async def _policy_error(_request: Any, exc: PolicyError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status, content=_error_payload(exc.error, exc.message)
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(
        _request: Any, exc: RequestValidationError
    ) -> JSONResponse:
        parts: list[str] = []
        details: list[dict[str, Any]] = []
        for err in exc.errors()[:8]:
            loc = ".".join(
                str(p) for p in err.get("loc", ()) if p not in ("body", "query", "path")
            )
            message = str(err.get("msg", "invalid value"))
            parts.append(f"{loc or 'request'}: {message}")
            details.append(
                {
                    "loc": [str(p) for p in err.get("loc", ())],
                    "msg": message,
                    "type": str(err.get("type", "")),
                }
            )
        return JSONResponse(
            status_code=400,
            content=_error_payload(
                "validation_failed",
                "; ".join(parts) or "Request validation failed.",
                detail=details,
            ),
        )

    @app.exception_handler(Exception)
    async def _unhandled_error(request: Request, exc: Exception) -> JSONResponse:
        # Log the detail locally; never return internal exception text to callers.
        logger.exception("Unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=500,
            content=_error_payload(
                "internal_error",
                "An unexpected internal error occurred. Check the Zoro logs for details.",
            ),
        )

    # ---- local UI (activity journal) ---------------------------------------------
    @app.api_route(
        "/ui",
        methods=["GET", "HEAD"],
        response_class=HTMLResponse,
        include_in_schema=False,
    )
    async def journal_ui() -> HTMLResponse:
        page = Path(__file__).with_name("static") / "journal.html"
        try:
            html = page.read_text(encoding="utf-8")
        except OSError as exc:
            raise ApiError(
                500,
                "ui_unavailable",
                f"The journal page is missing from the install: {exc}",
            ) from exc
        html = html.replace("/*ZORO_I18N*/", i18n.catalog_json())
        return HTMLResponse(
            html,
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": (
                    "default-src 'none'; style-src 'unsafe-inline'; "
                    "script-src 'unsafe-inline'; connect-src 'self'; "
                    "img-src 'none'; base-uri 'none'; form-action 'none'; "
                    "frame-ancestors 'none'"
                ),
            },
        )

    @app.api_route(
        "/ui/journal",
        methods=["GET", "HEAD"],
        response_class=HTMLResponse,
        include_in_schema=False,
    )
    async def journal_alias() -> HTMLResponse:
        return await journal_ui()

    def _ui_page(filename: str, label: str) -> HTMLResponse:
        page = Path(__file__).with_name("static") / filename
        try:
            html = page.read_text(encoding="utf-8")
        except OSError as exc:
            raise ApiError(
                500,
                "ui_unavailable",
                f"The {label} page is missing from the install: {exc}",
            ) from exc
        html = html.replace("/*ZORO_I18N*/", i18n.catalog_json())
        return HTMLResponse(
            html,
            headers={
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": (
                    "default-src 'none'; style-src 'unsafe-inline'; "
                    "script-src 'unsafe-inline'; connect-src 'self'; "
                    "img-src 'none'; base-uri 'none'; form-action 'none'; "
                    "frame-ancestors 'none'"
                ),
            },
        )

    @app.api_route(
        "/ui/setup",
        methods=["GET", "HEAD"],
        response_class=HTMLResponse,
        include_in_schema=False,
    )
    async def setup_ui() -> HTMLResponse:
        return _ui_page("setup.html", "setup")

    # ---- health ------------------------------------------------------------------
    @app.get("/health", response_model=HealthResponse)
    @app.get("/v1/health", response_model=HealthResponse)
    async def health() -> HealthResponse:
        creds = orchestrator.credentials()
        active = orchestrator.active_connection()
        return HealthResponse(
            version=__version__,
            model=creds.planner_model,
            planner_available=orchestrator.planner_available(),
            companion_url=settings.companion_url or None,
            voice_available=voice_service.available(),
            stt_model=effective_stt_model(creds, settings),
            offline_wake_available=_offline_wake_available(),
            active_connection=active["id"] if active else None,
            connection_kind=active["kind"] if active else None,
        )

    # ---- connections (credential vault) --------------------------------------------
    def _require_connections() -> ConnectionStore:
        if connections is None:
            raise ConnectionStoreError(
                503,
                "vault_unavailable",
                "The credential vault is disabled: start the brain with a data directory "
                "(ZORO_DATA_DIR or the default %APPDATA%\\Zoro).",
            )
        return connections

    @app.get("/v1/connections", response_model=ConnectionListResponse)
    async def list_connections() -> ConnectionListResponse:
        store = _require_connections()
        return ConnectionListResponse(
            connections=store.list_connections(), active_id=store.active_id()
        )

    @app.post("/v1/connections", status_code=201, response_model=ConnectionResponse)
    async def create_connection(request: ConnectionCreateRequest) -> ConnectionResponse:
        store = _require_connections()
        payload = request.model_dump(exclude_none=True)
        if request.models is not None:
            payload["models"] = request.models.model_dump(exclude_none=True)
        return ConnectionResponse(connection=store.create(payload))

    @app.get("/v1/connections/{conn_id}", response_model=ConnectionResponse)
    async def get_connection(conn_id: str) -> ConnectionResponse:
        store = _require_connections()
        return ConnectionResponse(connection=store.get_connection(conn_id))

    @app.patch("/v1/connections/{conn_id}", response_model=ConnectionResponse)
    async def update_connection(
        conn_id: str, request: ConnectionUpdateRequest
    ) -> ConnectionResponse:
        store = _require_connections()
        patch = request.model_dump(exclude_unset=True)
        if request.models is not None:
            patch["models"] = request.models.model_dump(exclude_none=True)
        if "name" in patch and patch["name"] is None:
            patch.pop("name")
        if "base_url" in patch and patch["base_url"] is None:
            patch.pop("base_url")
        return ConnectionResponse(connection=store.update(conn_id, patch))

    @app.delete("/v1/connections/{conn_id}")
    async def delete_connection(conn_id: str) -> dict[str, Any]:
        store = _require_connections()
        store.delete(conn_id)
        return {"ok": True}

    @app.post("/v1/connections/{conn_id}/activate", response_model=ConnectionResponse)
    async def activate_connection(conn_id: str) -> ConnectionResponse:
        store = _require_connections()
        return ConnectionResponse(connection=store.activate(conn_id))

    @app.post("/v1/connections/{conn_id}/probe", response_model=ConnectionProbeResponse)
    async def probe_connection(conn_id: str) -> ConnectionProbeResponse:
        store = _require_connections()
        result = await store.probe(conn_id)
        return ConnectionProbeResponse(connection_id=conn_id, **result)

    # ---- safety policies (blocklist, DND, Watch mode, takeover guard) -------------
    @app.get("/v1/policies", response_model=PoliciesResponse)
    async def get_policies() -> PoliciesResponse:
        return policies.response()

    @app.patch("/v1/policies", response_model=PoliciesResponse)
    async def update_policies(request: PolicyUpdateRequest) -> PoliciesResponse:
        patch: dict[str, Any] = {}
        if "blocked_apps" in request.model_fields_set:
            patch["blocked_apps"] = request.blocked_apps
        if "dnd" in request.model_fields_set:
            if request.dnd is None:
                raise PolicyError(
                    400,
                    "invalid_policy",
                    "`dnd` cannot be null; send a DND policy object.",
                )
            patch["dnd"] = request.dnd.model_dump(mode="json")
        for flag in ("watch_mode", "takeover_on_input", "backups_enabled"):
            if flag in request.model_fields_set:
                value = getattr(request, flag)
                if value is None:
                    raise PolicyError(
                        400, "invalid_policy", f"`{flag}` cannot be null."
                    )
                patch[flag] = value
        if not patch:
            raise PolicyError(400, "invalid_policy", "No policy fields were provided.")
        policies.update(patch)
        return policies.response()

    # ---- tasks -------------------------------------------------------------------
    @app.post("/v1/tasks", status_code=201, response_model=CreateTaskResponse)
    async def create_task(request: TaskRequest, raw_request: Request) -> Any:
        header_key = (raw_request.headers.get("idempotency-key") or "").strip()
        if header_key and not request.idempotency_key:
            if len(header_key) > 128:
                raise ApiError(
                    400,
                    "invalid_idempotency_key",
                    "Idempotency-Key is limited to 128 characters.",
                )
            request = request.model_copy(update={"idempotency_key": header_key})
        view = await orchestrator.create_task(request)
        return CreateTaskResponse(task=view)

    @app.post("/v1/emergency-stop")
    async def emergency_stop() -> JSONResponse:
        cancelled = await orchestrator.emergency_stop()
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "cancelled": [view.model_dump(mode="json") for view in cancelled],
            },
        )

    @app.get("/v1/tasks", response_model=TaskListResponse)
    async def list_tasks() -> TaskListResponse:
        return TaskListResponse(tasks=orchestrator.list_tasks())

    @app.get("/v1/perceive")
    async def perceive() -> JSONResponse:
        """UIA snapshot of the foreground window (Tier 2 perception)."""
        report = perception.describe_foreground()
        status = 200 if report is not None and report.get("available") else 503
        return JSONResponse(status_code=status, content=report)

    @app.get("/v1/tasks/{task_id}", response_model=TaskView)
    async def get_task(task_id: str) -> TaskView:
        return orchestrator.get_task(task_id)

    @app.post("/v1/tasks/{task_id}/cancel", response_model=TaskView)
    async def cancel_task(task_id: str) -> TaskView:
        return await orchestrator.cancel(task_id)

    @app.post("/v1/tasks/{task_id}/undo", response_model=UndoResponse)
    async def undo_task(task_id: str) -> UndoResponse:
        return await orchestrator.undo_task(task_id)

    @app.post("/v1/tasks/{task_id}/question", response_model=TaskView)
    async def answer_question(task_id: str, request: AnswerRequest) -> TaskView:
        return await orchestrator.answer_question(task_id, request)

    @app.post("/v1/sessions/{session_id}/approve", response_model=TaskView)
    async def approve(session_id: str, request: ApproveRequest) -> TaskView:
        return await orchestrator.approve(session_id, request)

    # ---- activity journal (durable history) ----------------------------------------
    def _require_history() -> HistoryStore:
        if history is None:
            raise ApiError(
                503,
                "history_unavailable",
                "Task history is disabled: start the brain with a data directory "
                "(ZORO_DATA_DIR or the default %APPDATA%\\Zoro).",
            )
        return history

    @app.get("/v1/history")
    async def list_history(
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        status: Literal["completed", "failed", "cancelled", "unverified"]
        | None = Query(default=None),
        planner: Literal["sim", "openai"] | None = Query(default=None),
        q: str | None = Query(default=None, max_length=200),
    ) -> dict[str, Any]:
        store = _require_history()
        page = store.list(
            limit=limit, offset=offset, status=status, planner=planner, query=q
        )
        page["stats"] = store.stats()
        return page

    @app.get("/v1/history/{task_id}")
    async def get_history_task(task_id: str) -> dict[str, Any]:
        store = _require_history()
        snapshot = store.get(task_id)
        if snapshot is not None:
            return snapshot
        live = orchestrator.try_get(task_id)
        if live is not None:
            return live.model_dump(mode="json")
        raise ApiError(404, "task_not_found", f"No task with id {task_id!r}.")

    # ---- scheduled routines --------------------------------------------------------
    def _require_routines() -> tuple[RoutineStore, RoutineScheduler]:
        if routines is None or scheduler is None:
            raise RoutineError(
                503,
                "routines_unavailable",
                "Routines are disabled: start the brain with a data directory "
                "(ZORO_DATA_DIR or the default %APPDATA%\\Zoro).",
            )
        return routines, scheduler

    @app.get("/v1/routines", response_model=RoutineListResponse)
    async def list_routines() -> RoutineListResponse:
        store, sched = _require_routines()
        return RoutineListResponse(
            routines=store.list_routines(),
            server_time=utc_now(),
            scheduler_running=sched.running,
            weekday=datetime.now().astimezone().weekday(),
        )

    @app.post("/v1/routines", status_code=201, response_model=RoutineResponse)
    async def create_routine(request: RoutineCreateRequest) -> RoutineResponse:
        store, _sched = _require_routines()
        payload = request.model_dump(exclude_none=True)
        if request.success_criteria is not None:
            payload["success_criteria"] = [
                item.model_dump(mode="json", exclude_none=True)
                for item in request.success_criteria
            ]
        if request.schedule is not None:
            payload["schedule"] = request.schedule.model_dump(exclude_none=True)
        return RoutineResponse(routine=store.create(payload))

    @app.get("/v1/routines/{routine_id}", response_model=RoutineResponse)
    async def get_routine(routine_id: str) -> RoutineResponse:
        store, _sched = _require_routines()
        return RoutineResponse(routine=store.get(routine_id))

    @app.patch("/v1/routines/{routine_id}", response_model=RoutineResponse)
    async def update_routine(
        routine_id: str, request: RoutineUpdateRequest
    ) -> RoutineResponse:
        store, _sched = _require_routines()
        patch = request.model_dump(exclude_unset=True)
        if "success_criteria" in patch and request.success_criteria is not None:
            patch["success_criteria"] = [
                item.model_dump(mode="json", exclude_none=True)
                for item in request.success_criteria
            ]
        if "schedule" in patch and request.schedule is not None:
            patch["schedule"] = request.schedule.model_dump(exclude_none=True)
        return RoutineResponse(routine=store.update(routine_id, patch))

    @app.delete("/v1/routines/{routine_id}")
    async def delete_routine(routine_id: str) -> dict[str, Any]:
        store, _sched = _require_routines()
        store.delete(routine_id)
        return {"ok": True}

    @app.post(
        "/v1/routines/{routine_id}/run-now",
        status_code=202,
        response_model=RoutineRunResponse,
    )
    async def run_routine_now(routine_id: str) -> RoutineRunResponse:
        store, sched = _require_routines()
        store.get(routine_id)  # 404 before touching the scheduler
        updated = await sched.run_now(routine_id)
        return RoutineRunResponse(task_id=updated.get("last_task_id"), routine=updated)

    # ---- voice -------------------------------------------------------------------
    def _voice_rate_checked() -> JSONResponse | None:
        allowed, retry_after = voice_limiter.check()
        if allowed:
            return None
        headers = {"Retry-After": str(max(1, int(math.ceil(retry_after))))}
        return JSONResponse(
            status_code=429,
            content=_error_payload(
                "rate_limited",
                "Too many voice requests; slow down and try again shortly.",
            ),
            headers=headers,
        )

    async def _read_audio(request: Request) -> bytes:
        """Read a raw audio body, enforcing the upload cap while streaming (not just Content-Length)."""
        limit = max(1, int(settings.max_audio_upload_bytes))
        declared = request.headers.get("content-length")
        if declared is not None:
            with contextlib.suppress(ValueError):
                if int(declared) > limit:
                    raise VoiceError(
                        413, "audio_too_large", "Audio upload is too large."
                    )
        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            if not chunk:
                continue
            total += len(chunk)
            if total > limit:
                raise VoiceError(413, "audio_too_large", "Audio upload is too large.")
            chunks.append(chunk)
        return b"".join(chunks)

    @app.post("/v1/voice/transcribe", response_model=TranscribeResponse)
    async def transcribe_voice(
        request: Request, language: str | None = Query(default=None, max_length=16)
    ) -> Any:
        limited = _voice_rate_checked()
        if limited is not None:
            return limited
        audio = await _read_audio(request)
        text = await voice_service.transcribe(audio, language=language)
        return TranscribeResponse(transcript=text)

    @app.post("/v1/voice")
    async def voice_task(
        request: Request,
        wake: str | None = Query(
            default=None,
            max_length=80,
            description="Wake word the transcript must contain; omitted means any speech is a command.",
        ),
        planner: Literal["auto", "sim", "openai"] = Query(default="auto"),
        desktop: Literal["auto", "sim", "live"] = Query(default="auto"),
        language: str | None = Query(default=None, max_length=16),
    ) -> JSONResponse:
        limited = _voice_rate_checked()
        if limited is not None:
            return limited
        audio = await _read_audio(request)
        transcript = await voice_service.transcribe(audio, language=language)
        goal = match_wake(transcript, wake)
        if goal is None:
            payload = VoiceTaskResponse(transcript=transcript, wake_matched=False)
            return JSONResponse(
                status_code=200, content=payload.model_dump(mode="json")
            )
        if not goal.strip():
            raise ApiError(
                400,
                "empty_command",
                "The wake word was heard but no command followed it.",
            )
        task_request = TaskRequest(
            goal=goal,
            planner=planner,
            desktop=desktop,
            auto_criteria=True,
            metadata={"source": "voice"},
        )
        view = await orchestrator.create_task(task_request)
        payload = VoiceTaskResponse(
            transcript=transcript, goal=goal, task=view, wake_matched=True
        )
        return JSONResponse(status_code=201, content=payload.model_dump(mode="json"))

    # ---- streaming ---------------------------------------------------------------
    @app.websocket("/v1/sessions/{session_id}")
    async def session_stream(
        websocket: WebSocket, session_id: str, after: int = Query(default=0, ge=0)
    ) -> None:
        await websocket.accept()
        orch: Orchestrator = websocket.app.state.orchestrator
        bus = orch.bus
        if orch.try_get(session_id) is None:
            with contextlib.suppress(Exception):
                await websocket.send_json(
                    {
                        "session_id": session_id,
                        "seq": 0,
                        "ts": utc_now(),
                        "type": "error",
                        "data": {
                            "error": "session_not_found",
                            "message": f"No session with id {session_id!r}.",
                        },
                    }
                )
                await websocket.close(code=4404)
            return

        queue = bus.subscribe(session_id)
        last = after

        async def safe_send(payload: dict[str, Any]) -> bool:
            try:
                await websocket.send_json(payload)
                return True
            except Exception:  # noqa: BLE001 - client went away
                return False

        async def close_stream() -> None:
            with contextlib.suppress(Exception):
                await websocket.close(code=1000)

        async def pump() -> None:
            nonlocal last

            async def deliver(event: Any) -> bool:
                nonlocal last
                if event.seq <= last:
                    return True
                if not await safe_send(event.to_dict()):
                    return False
                last = event.seq
                if event.type in TERMINAL_EVENT_TYPES:
                    await safe_send(
                        {
                            "session_id": session_id,
                            "seq": last,
                            "ts": utc_now(),
                            "type": "stream.end",
                            "data": {"reason": event.type},
                        }
                    )
                    await close_stream()
                    return False
                return True

            history = bus.history(session_id)
            for event in history:
                if not await deliver(event):
                    return
            if history and history[-1].type in TERMINAL_EVENT_TYPES:
                # The client resumed after the terminal event (e.g. ?after=<terminal seq>), so
                # nothing live will ever arrive: close the stream now.
                await safe_send(
                    {
                        "session_id": session_id,
                        "seq": max(last, history[-1].seq),
                        "ts": utc_now(),
                        "type": "stream.end",
                        "data": {"reason": history[-1].type},
                    }
                )
                await close_stream()
                return
            while True:
                event = await queue.get()
                if not await deliver(event):
                    return

        async def listen() -> None:
            while True:
                try:
                    raw = await websocket.receive_text()
                except WebSocketDisconnect:
                    return
                except RuntimeError:
                    return
                try:
                    message = json.loads(raw)
                except Exception:  # noqa: BLE001
                    message = None
                if isinstance(message, dict) and message.get("type") == "ping":
                    ok = await safe_send(
                        {
                            "session_id": session_id,
                            "seq": last,
                            "ts": utc_now(),
                            "type": "pong",
                            "data": {},
                        }
                    )
                    if not ok:
                        return

        pump_task = asyncio.create_task(pump())
        listen_task = asyncio.create_task(listen())
        try:
            _done, pending = await asyncio.wait(
                {pump_task, listen_task}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            for task in pending:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            with contextlib.suppress(asyncio.CancelledError, Exception):
                pump_task.result()
        finally:
            bus.unsubscribe(session_id, queue)

    return app
