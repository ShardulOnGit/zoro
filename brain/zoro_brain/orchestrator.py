"""Task orchestrator: the Skydive-style loop.

    perceive (planner sees the screen after every action batch)
      -> plan (planner proposes actions and/or a completion claim)
      -> safety gate (policy findings or model safety checks => human approval blocks execution)
      -> act (desktop driver)
      -> verify (independent criteria check of every completion claim)
      -> report (task result + events + pet reactions)

A completion claim is only accepted when the independent verifier passes every success
criterion. Failed claims are fed back to the planner and retried a bounded number of times;
if they never pass, the task ends ``unverified`` - never ``completed``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
import logging
import secrets
import sys
import uuid
from datetime import datetime, timezone
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .backups import BackupStore, BackupTooLarge, apply_snapshot
from .companion import CompanionPet, NullPet
from .config import Settings
from .desktop import LiveDesktop, SimDesktop, validate_action
from .events import TERMINAL_EVENT_TYPES, EventBus
from .history import HistoryStore
from .models import (
    TERMINAL_STATUSES,
    ActionPreview,
    ActionResultView,
    AnswerRequest,
    ApprovalRequestView,
    ApproveRequest,
    Criterion,
    PendingSafetyCheck,
    ProofItem,
    QuestionView,
    ResultCard,
    StepView,
    TaskRequest,
    TaskView,
    UndoResponse,
    VerificationResult,
    utc_now,
)
from .anthropic import AnthropicCriteriaSuggester, AnthropicPlanner
from .gemini import ChatCompletionsPlanner
from .gemini_voice import GeminiCriteriaSuggester
from .planner import (
    OpenAIPlanner,
    Planner,
    PlannerError,
    PlannerExhausted,
    SimPlanner,
    StepFeedback,
)
from .policies import PoliciesView, PolicyError, PolicyStore
from .safety import (
    RiskFinding,
    approval_speech,
    assess_actions,
    blocked_actions_hits,
    blocked_app_hits,
    describe_action,
    summarize_actions,
)
from .verify import verify_criteria
from .voice import OpenAICriteriaSuggester
from .security import RateLimiter
from .connections import (
    ConnectionStore,
    ConnectionStoreError,
    OpenAICredentials,
    credential_fingerprint,
)
from .providers import is_anthropic, is_local, uses_chat_completions

logger = logging.getLogger("zoro_brain.orchestrator")

PlannerFactory = Callable[[TaskRequest, Any, Settings], Planner]
DesktopFactory = Callable[[TaskRequest, Settings], Any]

STAT_KEYS: tuple[str, ...] = (
    "planner_turns",
    "actions_proposed",
    "actions_executed",
    "actions_failed",
    "actions_denied",
    "actions_blocked",
    "takeovers",
    "approvals_requested",
    "approvals_granted",
    "verifications",
    "verify_rejections",
    "pet_reactions",
    "backups_created",
)

_TERMINAL_EVENT = {
    "completed": "task.completed",
    "failed": "task.failed",
    "cancelled": "task.cancelled",
    "unverified": "task.unverified",
}

_NONCE_WORDS: tuple[str, ...] = (
    "amber",
    "birch",
    "cobalt",
    "delta",
    "ember",
    "flint",
    "gamma",
    "hazel",
    "indigo",
    "juno",
    "kestrel",
    "lumen",
    "maple",
    "nova",
    "onyx",
    "pearl",
    "quartz",
    "raven",
    "sierra",
    "topaz",
    "umber",
    "violet",
    "willow",
    "xenon",
    "yarrow",
    "zephyr",
)


def make_nonce() -> str:
    """A short, easy-to-repeat spoken phrase (e.g. "amber 42")."""
    return f"{secrets.choice(_NONCE_WORDS)} {secrets.randbelow(90) + 10}"


def approval_fingerprint(
    actions: list[dict[str, Any]], checks: list[dict[str, str]]
) -> str:
    """SHA-256 over the exact action batch and safety checks shown to the reviewer."""
    canonical = json.dumps(
        {"actions": actions, "checks": checks},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ApiError(Exception):
    """An error with a stable machine-readable code, rendered as ``{ok:false,error,message}``."""

    def __init__(self, status: int, error: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.error = error
        self.message = message


def _short(text: str, limit: int) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= limit else flat[: limit - 3] + "..."


@dataclass
class _Approval:
    view: ApprovalRequestView
    future: asyncio.Future[tuple[str, str | None]]


@dataclass
class _Question:
    view: QuestionView
    future: asyncio.Future[str]


def make_result_card(view: TaskView) -> ResultCard:
    """Build the human-facing result card (headline + independent proof) for a task."""
    verification = view.verification
    verified = (
        view.status == "completed"
        and verification is not None
        and verification.status == "verified"
    )
    proof = [
        ProofItem(
            description=check.description,
            passed=check.passed,
            detail=check.detail,
        )
        for check in (verification.checks if verification is not None else [])
    ]
    if view.status == "completed":
        headline = (
            view.claim or view.summary or "Task completed and independently verified."
        )
    elif view.status == "unverified":
        headline = (
            (verification.summary if verification is not None else None)
            or view.summary
            or "The task could not be independently verified."
        )
    elif view.status == "failed":
        headline = view.error_message or view.summary or "The task failed."
    elif view.status == "cancelled":
        headline = view.summary or "Task cancelled."
    else:
        headline = view.summary or f"Task {view.status}."
    if view.undone_at:
        headline = "Undone. " + headline
        next_action = (
            "This task was undone; the workspace was restored to its earlier state."
        )
    elif view.undo_available:
        next_action = "Undo is available if the result is not what you wanted."
    elif view.status == "unverified":
        next_action = "Check the proof below, or retry with clearer success criteria."
    elif view.status == "failed":
        next_action = "Read the error above, fix the cause, then try again."
    else:
        next_action = None
    return ResultCard(
        status=view.status,
        headline=headline,
        goal=view.goal,
        claim=view.claim,
        verified=verified,
        verification_summary=verification.summary if verification is not None else None,
        proof=proof,
        steps_executed=sum(1 for step in view.steps if step.executed),
        undo_available=bool(view.undo_available),
        backup_id=view.backup_id,
        undone_at=view.undone_at,
        error=view.error,
        error_message=view.error_message,
        summary=view.summary,
        finished_at=view.finished_at,
        next_action=next_action,
    )


@dataclass
class TaskRecord:
    id: str
    session_id: str
    goal: str
    planner_name: str
    desktop_name: str
    created_at: str
    updated_at: str
    max_steps: int
    max_seconds: float
    metadata: dict[str, Any] = field(default_factory=dict)
    status: str = "queued"
    finished_at: str | None = None
    steps_used: int = 0
    claim: str | None = None
    verification: VerificationResult | None = None
    pending_approval: ApprovalRequestView | None = None
    pending_question: QuestionView | None = None
    error: str | None = None
    error_message: str | None = None
    summary: str | None = None
    stats: dict[str, int] = field(default_factory=dict)
    steps: list[StepView] = field(default_factory=list)
    criteria: list[Criterion] = field(default_factory=list)
    terminal: bool = False
    cancel_requested: bool = False
    runner: asyncio.Task[None] | None = None
    approval: _Approval | None = None
    question: _Question | None = None
    approval_wait_total: float = 0.0
    driver: Any = None
    backup_id: str | None = None
    backup_attempted: bool = False
    undone_at: str | None = None

    def to_view(self) -> TaskView:
        view = TaskView(
            id=self.id,
            session_id=self.session_id,
            goal=self.goal,
            status=self.status,  # type: ignore[arg-type]
            planner=self.planner_name,
            desktop=self.desktop_name,
            created_at=self.created_at,
            updated_at=self.updated_at,
            finished_at=self.finished_at,
            steps_used=self.steps_used,
            max_steps=self.max_steps,
            max_seconds=self.max_seconds,
            claim=self.claim,
            verification=self.verification,
            pending_approval=self.pending_approval,
            pending_question=self.pending_question,
            error=self.error,
            error_message=self.error_message,
            summary=self.summary,
            stats=dict(self.stats),
            metadata=dict(self.metadata),
            success_criteria=[item.model_copy(deep=True) for item in self.criteria],
            steps=[step.model_copy(deep=True) for step in self.steps],
            backup_id=self.backup_id,
            undo_available=bool(self.backup_id) and self.undone_at is None,
            undone_at=self.undone_at,
        )
        if self.terminal:
            view.result_card = make_result_card(view)
        return view


class Orchestrator:
    """Owns tasks, the event bus, the pet client and the background runners."""

    def __init__(
        self,
        settings: Settings,
        *,
        pet: Any = None,
        planner_factory: PlannerFactory | None = None,
        desktop_factory: DesktopFactory | None = None,
        criteria_suggester: Any = None,
        connections: ConnectionStore | None = None,
        history: HistoryStore | None = None,
        policies: PolicyStore | None = None,
        backups: BackupStore | None = None,
        mcp: Any = None,
    ) -> None:
        self.settings = settings
        self._history = history
        self._policies = policies if policies is not None else PolicyStore(None)
        if backups is not None:
            self._backups = backups
        elif settings.data_dir:
            self._backups = BackupStore(Path(settings.data_dir) / ".zoro" / "backups")
        else:
            self._backups = BackupStore(None)
        self.bus = EventBus(history_limit=settings.event_history_limit)
        if pet is not None:
            self.pet = pet
        elif settings.companion_url:
            self.pet = CompanionPet(settings.companion_url)
        else:
            self.pet = NullPet()
        self.records: dict[str, TaskRecord] = {}
        self._planner_factory = planner_factory
        self._desktop_factory = desktop_factory
        self._criteria_suggester = criteria_suggester
        self._injected_suggester = criteria_suggester
        self._suggester_key: str | None = None
        self._connections = connections
        self._mcp = mcp
        self._openai_client: Any = None
        self._openai_client_key: str | None = None
        self._anthropic_client: Any = None
        self._anthropic_client_key: str | None = None
        # Single-flight live desktop: one task drives the real mouse/keyboard/screen at a
        # time; additional live tasks wait (FIFO) in a bounded queue.
        self._live_lock = asyncio.Lock()
        self._live_pending = 0
        self._day: str | None = None
        self._day_count = 0
        self._idempotency: dict[str, str] = {}
        self._task_limiter = RateLimiter(settings.tasks_per_minute, 60.0)

    # ---- public API ----------------------------------------------------------------
    def credentials(self) -> OpenAICredentials:
        """Effective OpenAI-plane credentials: active vault connection, else env vars."""
        env = OpenAICredentials(
            api_key=self.settings.openai_api_key,
            base_url=self.settings.openai_base_url,
            planner_model=self.settings.model,
            criteria_model=self.settings.model,
            stt_model=self.settings.stt_model,
            kind="env",
        )
        if self._connections is None:
            return env
        try:
            return self._connections.credentials(env)
        except ConnectionStoreError as exc:  # pragma: no cover - defensive
            return OpenAICredentials(kind="error", error=exc.message)

    def active_connection(self) -> dict[str, Any] | None:
        """Public view of the active connection (for /health); None without a vault."""
        if self._connections is None:
            return None
        try:
            active_id = self._connections.active_id()
            if not active_id:
                return None
            return self._connections.get_connection(active_id)
        except ConnectionStoreError:
            return None

    def _connection_ready(self, creds: OpenAICredentials) -> bool:
        """True when the active connection can drive a planner.

        A real API key is the normal case; a local (Ollama-style) server needs no
        key, so it is ready even when ``creds.api_key`` is empty.
        """
        return creds.available or is_local(creds)

    def _has_openai(self) -> bool:
        return self._planner_factory is not None or self._connection_ready(
            self.credentials()
        )

    def planner_available(self) -> dict[str, bool]:
        return {"sim": True, "openai": self._has_openai()}

    def list_tasks(self) -> list[TaskView]:
        ordered = sorted(
            self.records.values(), key=lambda r: r.created_at, reverse=True
        )
        return [record.to_view() for record in ordered]

    def try_get(self, task_id: str) -> TaskView | None:
        record = self.records.get(task_id)
        return record.to_view() if record is not None else None

    def get_task(self, task_id: str) -> TaskView:
        return self._record(task_id).to_view()

    def _record(self, task_id: str) -> TaskRecord:
        record = self.records.get(task_id)
        if record is None:
            raise ApiError(404, "task_not_found", f"No task with id {task_id!r}.")
        return record

    async def create_task(self, req: TaskRequest) -> TaskView:
        idem_key = (req.idempotency_key or "").strip() or None
        if idem_key is not None:
            existing_id = self._idempotency.get(idem_key)
            if existing_id is not None and existing_id in self.records:
                return self.records[existing_id].to_view()

        planner_name, desktop_name = self._resolve_planes(req)
        if not planner_name:
            raise ApiError(
                503,
                "planner_unavailable",
                "No planner is available: submit a task with `sim_plan` for the deterministic planner, or set OPENAI_API_KEY.",
            )
        if planner_name == "openai" and self._planner_factory is None:
            creds = self.credentials()
            if not self._connection_ready(creds):
                raise ApiError(
                    503,
                    "planner_unavailable",
                    "The OpenAI planner is not configured: "
                    + (
                        creds.error
                        or "no OpenAI connection is active. Open Connections and add an API "
                        "key (or activate the demo brain for offline tasks)."
                    ),
                )
        if not desktop_name:
            raise ApiError(
                503,
                "desktop_unavailable",
                "The live desktop driver requires Windows. Use planner/desktop `sim` with `sim_plan` on this platform.",
            )

        # Sliding-window rate limit before any model work happens.
        allowed, retry_after = self._task_limiter.check()
        if not allowed:
            raise ApiError(
                429,
                "rate_limited",
                f"Too many tasks created; retry in about {int(retry_after) + 1}s.",
            )

        # Cost guard: bounded tasks per UTC day.
        today = datetime.now(timezone.utc).date().isoformat()
        if today != self._day:
            self._day, self._day_count = today, 0
        if self._day_count >= self.settings.daily_task_limit:
            raise ApiError(
                429,
                "daily_limit_reached",
                f"The daily task limit ({self.settings.daily_task_limit}) has been reached. Try again tomorrow.",
            )

        # Single-flight live desktop: bounded FIFO queue with backpressure.
        if desktop_name == "live":
            capacity = 1 + max(0, int(self.settings.max_queued_tasks))
            if self._live_pending >= capacity:
                raise ApiError(
                    429,
                    "queue_full",
                    f"Too many live desktop tasks are already queued (limit {capacity - 1}). Wait for one to finish or cancel it first.",
                )

        # Spoken (or other criteria-less) goals get model-proposed criteria that the
        # independent verifier then checks on the real desktop - the planner never
        # verifies its own work.
        effective_req = req
        if req.auto_criteria and not req.success_criteria:
            criteria = await self._derive_criteria(req.goal)
            effective_req = req.model_copy(update={"success_criteria": criteria})

        now = utc_now()
        task_id = "task_" + uuid.uuid4().hex[:16]
        record = TaskRecord(
            id=task_id,
            session_id=task_id,
            goal=req.goal,
            planner_name=planner_name,
            desktop_name=desktop_name,
            created_at=now,
            updated_at=now,
            max_steps=req.max_steps,
            max_seconds=req.max_seconds,
            metadata=dict(req.metadata),
            stats={key: 0 for key in STAT_KEYS},
            criteria=list(effective_req.success_criteria),
        )
        self.records[task_id] = record
        self._day_count += 1
        if desktop_name == "live":
            self._live_pending += 1
        if idem_key is not None:
            self._idempotency[idem_key] = task_id
            while len(self._idempotency) > 2000:
                self._idempotency.pop(next(iter(self._idempotency)))
        self.bus.publish(
            record.session_id,
            "task.created",
            {"task": record.to_view().model_dump(mode="json")},
        )
        record.runner = asyncio.create_task(
            self._run(record, effective_req), name=f"zoro-{task_id}"
        )
        return record.to_view()

    async def approve(self, session_id: str, req: ApproveRequest) -> TaskView:
        record = self._record(session_id)
        approval = record.approval
        if record.terminal or approval is None:
            raise ApiError(
                409,
                "no_pending_approval",
                "This task is not waiting for an approval decision.",
            )
        if approval.view.id != req.approval_id:
            raise ApiError(
                409,
                "approval_mismatch",
                f"The pending approval id is {approval.view.id!r}, not {req.approval_id!r}.",
            )
        if approval.future.done():
            raise ApiError(
                409,
                "approval_already_resolved",
                "This approval request has already been resolved.",
            )
        if req.decision == "approve":
            # Bind the approval to exactly the batch the reviewer saw: a re-planned batch
            # (different fingerprint) or a stale nonce can never be approved by accident.
            expected_fp = approval.view.fingerprint
            if expected_fp:
                if not req.fingerprint:
                    raise ApiError(
                        409,
                        "approval_fingerprint_required",
                        "Approving requires the `fingerprint` of the pending approval batch.",
                    )
                if req.fingerprint != expected_fp:
                    raise ApiError(
                        409,
                        "approval_mismatch",
                        "The approval fingerprint does not match the pending action batch; review it again.",
                    )
            expected_nonce = approval.view.nonce
            if expected_nonce:
                if not req.nonce or not secrets.compare_digest(
                    req.nonce.strip().lower(), expected_nonce.strip().lower()
                ):
                    raise ApiError(
                        409,
                        "nonce_mismatch",
                        "The spoken confirmation phrase does not match the pending approval.",
                    )
        decision = "approve" if req.decision == "approve" else "deny"
        approval.future.set_result((decision, req.note))
        return record.to_view()

    async def answer_question(self, session_id: str, req: AnswerRequest) -> TaskView:
        """Resolve a mid-task question with the human's answer."""
        record = self._record(session_id)
        question = record.question
        if record.terminal or question is None:
            raise ApiError(
                409,
                "no_pending_question",
                "This task is not waiting for an answer.",
            )
        if question.view.id != req.question_id:
            raise ApiError(
                409,
                "question_mismatch",
                f"The pending question id is {question.view.id!r}, not {req.question_id!r}.",
            )
        if question.future.done():
            raise ApiError(
                409,
                "question_already_resolved",
                "This question has already been answered or timed out.",
            )
        question.future.set_result(req.answer.strip())
        return record.to_view()

    def _cancel_driver(self, record: TaskRecord) -> None:
        driver = record.driver
        cancel = getattr(driver, "cancel", None)
        if callable(cancel):
            with contextlib.suppress(Exception):
                cancel()

    async def cancel(self, task_id: str) -> TaskView:
        record = self._record(task_id)
        if record.terminal:
            raise ApiError(
                409,
                "task_not_running",
                f"Task {task_id} already finished with status {record.status!r}.",
            )
        await self._cancel_record(record)
        return record.to_view()

    async def _cancel_record(
        self, record: TaskRecord, *, summary: str = "Task cancelled."
    ) -> None:
        record.cancel_requested = True
        # Stop physical input first (cooperative flag checked in ~10 ms slices inside the
        # live driver thread) so a cancelled task cannot keep typing or clicking.
        self._cancel_driver(record)
        approval = record.approval
        if approval is not None and not approval.future.done():
            approval.future.set_result(("cancelled", "task cancelled"))
        runner = record.runner
        if runner is not None and not runner.done():
            runner.cancel()
            await asyncio.wait({runner}, timeout=3.0)
        if not record.terminal:
            await self._finish(
                record,
                "cancelled",
                summary=summary,
                pet_anim="idle",
                pet_speech="Stopped.",
            )

    async def emergency_stop(self) -> list[TaskView]:
        """Stop every active task and release held input; returns the cancelled tasks."""
        active = [
            record for record in list(self.records.values()) if not record.terminal
        ]
        for record in active:
            record.cancel_requested = True
            self._cancel_driver(record)
        await asyncio.gather(
            *(
                self._cancel_record(record, summary="Stopped by emergency stop.")
                for record in active
            ),
            return_exceptions=True,
        )
        self.bus.publish(
            "system",
            "system.emergency_stop",
            {"cancelled": [record.id for record in active]},
        )
        return [record.to_view() for record in active]

    async def shutdown(self) -> None:
        runners = [
            r.runner
            for r in self.records.values()
            if r.runner is not None and not r.runner.done()
        ]
        for runner in runners:
            runner.cancel()
        for runner in runners:
            with contextlib.suppress(Exception):
                await asyncio.wait({runner}, timeout=1.0)
        if self._criteria_suggester is not None:
            with contextlib.suppress(Exception):
                await self._criteria_suggester.aclose()
            self._criteria_suggester = None
        if self._mcp is not None:
            with contextlib.suppress(Exception):
                await self._mcp.close_all()
        if self._openai_client is not None:
            with contextlib.suppress(Exception):
                await self._openai_client.close()
            self._openai_client = None
            self._openai_client_key = None
        if self._anthropic_client is not None:
            with contextlib.suppress(Exception):
                await self._anthropic_client.aclose()
            self._anthropic_client = None
            self._anthropic_client_key = None
        with contextlib.suppress(Exception):
            await self.pet.aclose()

    async def openai_client(self) -> Any:
        """The shared AsyncOpenAI client (used by the planner, voice and criteria helpers)."""
        return await self._get_openai_client()

    # ---- runtime helpers -----------------------------------------------------------
    def _resolve_planes(self, req: TaskRequest) -> tuple[str, str]:
        """Resolve ``auto`` planner/desktop choices and reject impossible combinations."""
        has_sim_plan = bool(req.sim_plan)
        has_key = self._has_openai()

        planner = req.planner
        if planner == "auto":
            if self.settings.default_planner in ("sim", "openai"):
                planner = self.settings.default_planner
            elif has_sim_plan:
                planner = "sim"
            elif has_key:
                planner = "openai"
            else:
                planner = ""
        if planner == "sim" and not has_sim_plan:
            raise ApiError(
                400,
                "missing_sim_plan",
                "The scripted `sim` planner needs a non-empty `sim_plan` (or leave planner as `auto`).",
            )

        desktop = req.desktop
        if desktop == "auto":
            if self.settings.default_desktop in ("sim", "live"):
                desktop = self.settings.default_desktop
            elif has_sim_plan:
                desktop = "sim"
            elif sys.platform == "win32" or self._desktop_factory is not None:
                desktop = "live"
            else:
                desktop = ""

        if planner == "sim" and desktop == "live":
            raise ApiError(
                400,
                "invalid_combination",
                "planner `sim` is a scripted planner and cannot drive the live desktop; use planner `openai` with desktop `live`.",
            )
        if (
            desktop == "live"
            and sys.platform != "win32"
            and self._desktop_factory is None
        ):
            desktop = ""
        return planner, desktop

    async def _get_openai_client(self) -> Any:
        creds = self.credentials()
        # Local (Ollama-style) servers do not require a real key; the OpenAI SDK
        # still insists on a non-empty one, so supply a placeholder.
        api_key = creds.api_key or ("ollama" if is_local(creds) else None)
        if not api_key:
            raise ApiError(
                503,
                "connection_unavailable",
                creds.error
                or "No OpenAI key is configured: add a connection with an API key, or set OPENAI_API_KEY.",
            )
        key = credential_fingerprint(creds)
        if self._openai_client is not None and self._openai_client_key == key:
            return self._openai_client
        try:
            from openai import AsyncOpenAI
        except Exception as exc:  # noqa: BLE001
            raise ApiError(
                503,
                "planner_unavailable",
                f"The `openai` package is not installed: {exc}",
            ) from exc
        kwargs: dict[str, Any] = {
            "api_key": api_key,
            "max_retries": 1,
        }
        if creds.base_url:
            kwargs["base_url"] = creds.base_url
        old_client = self._openai_client
        self._openai_client = AsyncOpenAI(**kwargs)
        self._openai_client_key = key
        if old_client is not None:
            with contextlib.suppress(Exception):
                await old_client.close()
        return self._openai_client

    async def _get_anthropic_client(self, creds: OpenAICredentials) -> Any:
        """An httpx client for the Anthropic Messages API (cached per connection).

        The AnthropicPlanner builds absolute ``{base_url}/v1/messages`` URLs and adds
        the ``x-api-key`` / ``anthropic-version`` headers itself, so this client is
        plain transport.
        """
        import httpx  # lazy: only Anthropic connections need it

        if not (creds.api_key or ""):
            raise ApiError(
                503,
                "connection_unavailable",
                creds.error
                or "No Anthropic API key is configured: add a connection with an API key.",
            )
        key = credential_fingerprint(creds)
        if self._anthropic_client is not None and self._anthropic_client_key == key:
            return self._anthropic_client
        old_client = self._anthropic_client
        self._anthropic_client = httpx.AsyncClient(timeout=120.0)
        self._anthropic_client_key = key
        if old_client is not None:
            with contextlib.suppress(Exception):
                await old_client.aclose()
        return self._anthropic_client

    async def _derive_criteria(self, goal: str) -> list[Criterion]:
        """Ask the criteria suggester for checkable file criteria for a spoken goal."""
        creds = self.credentials()
        suggester = self._criteria_suggester
        key = credential_fingerprint(creds)
        if (
            suggester is not None
            and self._injected_suggester is None
            and self._suggester_key != key
        ):
            # The active connection changed: never reuse a suggester built for the old one.
            with contextlib.suppress(Exception):
                await suggester.aclose()
            suggester = None
            self._criteria_suggester = None
        if suggester is None:
            if not self._connection_ready(creds):
                raise ApiError(
                    503,
                    "criteria_unavailable",
                    creds.error
                    or "`auto_criteria` needs an active OpenAI connection (for the criteria suggester) or explicit `success_criteria`.",
                )
            if is_anthropic(creds):
                client = await self._get_anthropic_client(creds)
                suggester = AnthropicCriteriaSuggester(
                    client,
                    model=creds.criteria_model,
                    api_key=creds.api_key or "",
                    base_url=creds.base_url or "https://api.anthropic.com",
                    workspace=self.settings.workspace,
                    timeout_seconds=min(self.settings.planner_timeout_seconds, 45.0),
                )
            elif uses_chat_completions(creds):
                client = await self._get_openai_client()
                suggester = GeminiCriteriaSuggester(
                    client,
                    model=creds.criteria_model,
                    workspace=self.settings.workspace,
                    timeout_seconds=min(self.settings.planner_timeout_seconds, 45.0),
                )
            else:
                client = await self._get_openai_client()
                suggester = OpenAICriteriaSuggester(
                    client,
                    model=creds.criteria_model,
                    workspace=self.settings.workspace,
                    timeout_seconds=min(self.settings.planner_timeout_seconds, 45.0),
                )
            self._criteria_suggester = suggester
            self._suggester_key = key
        try:
            criteria = list(await suggester.suggest(goal))
        except asyncio.CancelledError:
            raise
        except ApiError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ApiError(
                502,
                "criteria_failed",
                f"Could not work out how to verify that goal: {type(exc).__name__}: {exc}",
            ) from exc
        if not criteria:
            raise ApiError(
                400,
                "criteria_required",
                "No verifiable success criteria could be derived for this goal: the model proposed none "
                "(the goal may not leave a file result). Ask for a goal with a file outcome, or pass explicit `success_criteria`.",
            )
        return criteria

    @staticmethod
    def _inc(record: TaskRecord, key: str, amount: int = 1) -> None:
        record.stats[key] = record.stats.get(key, 0) + amount

    def _set_status(self, record: TaskRecord, status: str) -> None:
        if record.terminal or record.status == status:
            return
        record.status = status
        record.updated_at = utc_now()
        self.bus.publish(record.session_id, "task.status", {"status": status})

    def _load_policies(self) -> PoliciesView | None:
        """Current policies; None when the file is corrupt (callers fail closed)."""
        try:
            return self._policies.get()
        except PolicyError:
            logger.exception("policy store is unreadable")
            return None

    def _dnd_active(self) -> bool:
        try:
            return self._policies.is_dnd_active()
        except Exception:  # noqa: BLE001 - unreadable policies fail closed: stay quiet
            return True

    @staticmethod
    def _takeover_seen(driver: Any) -> bool:
        check = getattr(driver, "takeover_detected", None)
        if not callable(check):
            return False
        try:
            return bool(check())
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    async def _foreground_app(driver: Any) -> str | None:
        probe = getattr(driver, "foreground_app", None)
        try:
            if callable(probe):
                value = probe()
                if inspect.isawaitable(value):
                    value = await value
                return value if isinstance(value, str) and value else None
            if isinstance(probe, str) and probe:
                return probe
            alt = getattr(driver, "foreground_app_name", None)
            if callable(alt):
                value = alt()
                if inspect.isawaitable(value):
                    value = await value
                return value if isinstance(value, str) and value else None
        except Exception:  # noqa: BLE001 - unknown foreground app cannot block by itself
            return None
        return None

    async def _takeover_stop(self, record: TaskRecord) -> None:
        self._inc(record, "takeovers")
        await self._finish(
            record,
            "cancelled",
            error="user_takeover",
            message=(
                "You moved the mouse or typed while Zoro was working, so it stopped "
                "and handed control back to you."
            ),
            summary="You took over, so I stopped.",
            pet_anim="idle",
            pet_speech="You took over, so I stopped.",
        )

    def _publish_backup_skipped(
        self, record: TaskRecord, step_index: int, reason: str, detail: str
    ) -> None:
        self.bus.publish(
            record.session_id,
            "backup.skipped",
            {
                "task_id": record.id,
                "step": step_index,
                "reason": reason,
                "detail": detail,
            },
        )

    async def _backup_before_step(
        self, record: TaskRecord, step: StepView, driver: Any
    ) -> None:
        """Snapshot the workspace once per task, right before its first action runs."""
        record.backup_attempted = True
        snapshot = getattr(driver, "snapshot_workspace", None)
        if not callable(snapshot):
            return
        try:
            files = snapshot()
            if inspect.isawaitable(files):
                files = await files
        except BackupTooLarge as exc:
            self._publish_backup_skipped(record, step.index, "too_large", str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - no backup still allows the action
            logger.exception("workspace snapshot failed for task %s", record.id)
            self._publish_backup_skipped(
                record, step.index, "snapshot_failed", f"{type(exc).__name__}: {exc}"
            )
            return
        if not isinstance(files, dict):
            return
        workspace = getattr(driver, "workspace", None)
        workspace_arg: str | None = None
        if workspace is not None:
            try:
                workspace_arg = str(Path(workspace).resolve())
            except (OSError, TypeError, ValueError):
                workspace_arg = None
        try:
            info = await asyncio.to_thread(
                self._backups.create,
                record.id,
                step.index,
                files,
                workspace=workspace_arg,
            )
        except BackupTooLarge as exc:
            self._publish_backup_skipped(record, step.index, "too_large", str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - a failed backup must not crash the task
            logger.exception("failed to store backup for task %s", record.id)
            self._publish_backup_skipped(
                record, step.index, "store_failed", f"{type(exc).__name__}: {exc}"
            )
            return
        record.backup_id = info.id
        step.backup_id = info.id
        self._inc(record, "backups_created")
        self.bus.publish(
            record.session_id,
            "backup.created",
            {
                "task_id": record.id,
                "backup_id": info.id,
                "step": step.index,
                "file_count": info.file_count,
                "total_bytes": info.total_bytes,
            },
        )

    async def undo_task(self, task_id: str) -> UndoResponse:
        """Restore the workspace snapshot taken before a finished task's first action."""
        record = self.records.get(task_id)
        if record is None:
            if self._history is None:
                raise ApiError(404, "task_not_found", f"No task with id {task_id!r}.")
            snapshot = self._history.get(task_id)
            if snapshot is None:
                raise ApiError(404, "task_not_found", f"No task with id {task_id!r}.")
            if snapshot.get("status") not in TERMINAL_STATUSES:
                raise ApiError(
                    409,
                    "task_running",
                    "Wait for the task to finish before undoing it.",
                )
            if snapshot.get("undone_at"):
                raise ApiError(
                    409, "undo_already_done", "This task has already been undone."
                )
            backup_id = snapshot.get("backup_id")
            if not backup_id:
                raise ApiError(
                    409,
                    "undo_unavailable",
                    "This task has no backup to undo (nothing was executed, backups were off, or the workspace was too large to snapshot).",
                )
            info = self._backups.get(backup_id)
            if info is None:
                raise ApiError(
                    409,
                    "backup_missing",
                    f"The backup for task {task_id!r} is no longer available.",
                )
            if not info.workspace:
                raise ApiError(
                    409,
                    "undo_unavailable",
                    "This backup has no workspace location to restore.",
                )
            try:
                files = self._backups.read_files(backup_id)
                restored, removed = await asyncio.to_thread(
                    apply_snapshot, Path(info.workspace), files
                )
            except Exception as exc:  # noqa: BLE001
                raise ApiError(
                    500, "undo_failed", f"Could not restore the backup: {exc}"
                ) from exc
            view = TaskView.model_validate(snapshot)
            view.undone_at = utc_now()
            view.undo_available = False
            view.result_card = make_result_card(view)
            stored = view.model_dump(mode="json")
            try:
                self._history.record(stored)
            except Exception:  # noqa: BLE001 - journal failure must not fail the undo
                logger.exception("failed to update history after undo of %s", task_id)
            return UndoResponse(
                task_id=task_id,
                backup_id=backup_id,
                restored_files=restored,
                removed_files=removed,
                undone_at=view.undone_at,
                task=view,
            )

        if not record.terminal:
            raise ApiError(
                409, "task_running", "Wait for the task to finish before undoing it."
            )
        if record.undone_at:
            raise ApiError(
                409, "undo_already_done", "This task has already been undone."
            )
        if not record.backup_id:
            raise ApiError(
                409,
                "undo_unavailable",
                "This task has no backup to undo (nothing was executed, backups were off, or the workspace was too large to snapshot).",
            )
        info = self._backups.get(record.backup_id)
        if info is None:
            raise ApiError(
                409,
                "backup_missing",
                f"The backup for task {task_id!r} is no longer available.",
            )
        try:
            files = self._backups.read_files(record.backup_id)
        except Exception as exc:  # noqa: BLE001
            raise ApiError(
                409, "backup_missing", f"Could not read the backup: {exc}"
            ) from exc
        driver = record.driver
        restore = (
            getattr(driver, "restore_workspace", None) if driver is not None else None
        )
        try:
            if callable(restore):
                outcome = await asyncio.to_thread(restore, files)
                if inspect.isawaitable(outcome):
                    outcome = await outcome
                restored, removed = outcome if outcome else ([], [])
            elif info.workspace:
                restored, removed = await asyncio.to_thread(
                    apply_snapshot, Path(info.workspace), files
                )
            else:
                raise ApiError(
                    409,
                    "undo_unavailable",
                    "This backup has no workspace location to restore.",
                )
        except ApiError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ApiError(
                500, "undo_failed", f"Could not restore the backup: {exc}"
            ) from exc

        record.undone_at = utc_now()
        record.updated_at = record.undone_at
        view = record.to_view()
        self.bus.publish(
            record.session_id,
            "task.undone",
            {
                "task": view.model_dump(mode="json"),
                "backup_id": record.backup_id,
                "restored_files": list(restored),
                "removed_files": list(removed),
            },
        )
        if self._history is not None:
            try:
                self._history.record(view.model_dump(mode="json"))
            except Exception:  # noqa: BLE001 - journal failure must not fail the undo
                logger.exception("failed to update history after undo of %s", record.id)
        return UndoResponse(
            task_id=record.id,
            backup_id=record.backup_id,
            restored_files=list(restored),
            removed_files=list(removed),
            undone_at=record.undone_at,
            task=view,
        )

    async def _pet(
        self,
        record: TaskRecord,
        animation: str,
        speech: str | None = None,
        *,
        duration_ms: int | None = None,
        priority: int | None = None,
    ) -> bool:
        # Do Not Disturb silences chatter; approval prompts still speak because the task
        # is blocked on the human.
        if (
            speech is not None
            and animation != "waiting_approval"
            and self._dnd_active()
        ):
            speech = None
        applied = False
        try:
            applied = bool(
                await self.pet.react(
                    animation, speech, duration_ms=duration_ms, priority=priority
                )
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the pet is best-effort
            applied = False
        self._inc(record, "pet_reactions")
        self.bus.publish(
            record.session_id,
            "pet.reaction",
            {"animation": animation, "speech": speech, "applied": applied},
        )
        return applied

    async def _finish(
        self,
        record: TaskRecord,
        status: str,
        *,
        error: str | None = None,
        message: str | None = None,
        claim: str | None = None,
        summary: str | None = None,
        pet_anim: str | None = None,
        pet_speech: str | None = None,
        pet_duration_ms: int | None = None,
    ) -> None:
        if record.terminal:
            return
        record.terminal = True
        record.status = status
        record.error = error
        record.error_message = message
        if claim is not None:
            record.claim = claim
        if summary is not None:
            record.summary = summary
        record.finished_at = utc_now()
        record.updated_at = record.finished_at
        record.pending_approval = None
        record.approval = None
        if pet_anim:
            try:
                await self._pet(
                    record,
                    pet_anim,
                    pet_speech,
                    duration_ms=pet_duration_ms,
                    priority=2,
                )
            except asyncio.CancelledError:
                pass  # the task is ending; the terminal event below must still be published
        snapshot = record.to_view().model_dump(mode="json")
        self.bus.publish(
            record.session_id,
            _TERMINAL_EVENT.get(status, "task.failed"),
            {"task": snapshot},
        )
        if self._history is not None:
            try:
                self._history.record(snapshot)
            except Exception:  # noqa: BLE001 - a journal failure must never fail the task
                logger.exception("failed to persist task %s to history", record.id)

    # ---- the loop -------------------------------------------------------------------
    async def _run(self, record: TaskRecord, req: TaskRequest) -> None:
        try:
            await self._run_inner(record, req)
        except asyncio.CancelledError:
            await self._finish(
                record,
                "cancelled",
                summary="Task cancelled.",
                pet_anim="idle",
                pet_speech="Stopped.",
            )
        except ApiError as exc:
            await self._finish(
                record,
                "failed",
                error=exc.error,
                message=exc.message,
                pet_anim="oops",
                pet_speech="I hit a snag setting that up.",
            )
        except Exception as exc:  # noqa: BLE001
            await self._finish(
                record,
                "failed",
                error="internal_error",
                message=f"{type(exc).__name__}: {exc}",
                pet_anim="oops",
                pet_speech="Something went wrong on my side.",
            )
        finally:
            if record.desktop_name == "live":
                self._live_pending = max(0, self._live_pending - 1)

    async def _run_inner(self, record: TaskRecord, req: TaskRequest) -> None:
        # Live tasks share one physical mouse/keyboard/screen: run them one at a time.
        if record.desktop_name == "live":
            async with self._live_lock:
                if record.cancel_requested:
                    await self._finish(
                        record,
                        "cancelled",
                        summary="Task cancelled.",
                        pet_anim="idle",
                        pet_speech="Stopped.",
                    )
                    return
                await self._run_task(record, req)
            return
        await self._run_task(record, req)

    async def _run_task(self, record: TaskRecord, req: TaskRequest) -> None:
        self._set_status(record, "running")

        # Policies gate everything: a corrupt policy file fails closed before any input.
        initial_policies = self._load_policies()
        if initial_policies is None:
            await self._finish(
                record,
                "failed",
                error="policy_unavailable",
                message=(
                    "The policy file could not be read, so Zoro will not act. "
                    "Fix or remove policies.json and try again."
                ),
                pet_anim="oops",
                pet_speech="My safety policies are unreadable, so I won't act.",
            )
            return
        watch = (
            bool(req.watch) if req.watch is not None else initial_policies.watch_mode
        )

        if self._desktop_factory is not None:
            driver = self._desktop_factory(req, self.settings)
        elif record.desktop_name == "sim":
            driver = SimDesktop(req.initial_files)
        else:
            driver = LiveDesktop(workspace=self.settings.workspace)
        record.driver = driver

        if self._planner_factory is not None:
            planner = self._planner_factory(req, driver, self.settings)
        elif record.planner_name == "sim":
            planner = SimPlanner(req.sim_plan or [])
        else:
            creds = self.credentials()
            extra_tools: list[dict[str, Any]] = []
            if self._mcp is not None:
                try:
                    extra_tools = await self._mcp.tools()
                except Exception:  # noqa: BLE001 - MCP failure must not block planning
                    extra_tools = []
            if is_anthropic(creds):
                client = await self._get_anthropic_client(creds)
                planner = AnthropicPlanner(
                    client,
                    model=creds.planner_model,
                    api_key=creds.api_key or "",
                    base_url=creds.base_url or "https://api.anthropic.com",
                    timeout_seconds=self.settings.planner_timeout_seconds,
                    extra_tools=extra_tools,
                )
            elif uses_chat_completions(creds):
                client = await self._get_openai_client()
                planner = ChatCompletionsPlanner(
                    client,
                    model=creds.planner_model,
                    timeout_seconds=self.settings.planner_timeout_seconds,
                    extra_tools=extra_tools,
                )
            else:
                client = await self._get_openai_client()
                planner = OpenAIPlanner(
                    client,
                    model=creds.planner_model,
                    timeout_seconds=self.settings.planner_timeout_seconds,
                    extra_tools=extra_tools,
                )

        await planner.begin(req, driver)
        await self._pet(
            record,
            "think",
            f"On it: {_short(req.goal, 70)}",
            duration_ms=4000,
            priority=2,
        )

        loop = asyncio.get_running_loop()
        started = loop.time()
        steps_used = 0
        verify_rejections = 0

        while True:
            if record.cancel_requested:
                await self._finish(
                    record,
                    "cancelled",
                    summary="Task cancelled.",
                    pet_anim="idle",
                    pet_speech="Stopped.",
                )
                return
            current_policies = self._load_policies()
            if current_policies is None:
                await self._finish(
                    record,
                    "failed",
                    error="policy_unavailable",
                    message=(
                        "The policy file could not be read, so Zoro stopped before acting."
                    ),
                    pet_anim="oops",
                    pet_speech="My safety policies are unreadable, so I stopped.",
                )
                return
            blocked_apps = list(current_policies.blocked_apps)
            takeover_guard = current_policies.takeover_on_input
            elapsed = loop.time() - started
            remaining = req.max_seconds - elapsed
            if remaining <= 0:
                await self._finish(
                    record,
                    "failed",
                    error="timeout",
                    message=f"Task exceeded its time budget of {req.max_seconds:g}s before completion was verified.",
                    pet_anim="oops",
                    pet_speech="I ran out of time on that one.",
                )
                return
            if steps_used >= req.max_steps:
                await self._finish(
                    record,
                    "failed",
                    error="max_steps_exceeded",
                    message=f"Task used all {req.max_steps} planner steps before completion was verified.",
                    pet_anim="oops",
                    pet_speech="That took too many steps - I stopped.",
                )
                return

            # ---- plan ----
            try:
                turn = await asyncio.wait_for(planner.next_turn(), timeout=remaining)
            except asyncio.TimeoutError:
                await self._finish(
                    record,
                    "failed",
                    error="timeout",
                    message=f"Task exceeded its time budget of {req.max_seconds:g}s while waiting for the planner.",
                    pet_anim="oops",
                    pet_speech="I ran out of time on that one.",
                )
                return
            except PlannerExhausted:
                await self._finish(
                    record,
                    "failed",
                    error="planner_exhausted",
                    message="The scripted plan ended before the task claimed completion.",
                    pet_anim="oops",
                    pet_speech="My script ran out before I finished.",
                )
                return
            except PlannerError as exc:
                await self._finish(
                    record,
                    "failed",
                    error="planner_error",
                    message=str(exc),
                    pet_anim="oops",
                    pet_speech="I lost my train of thought.",
                )
                return

            if takeover_guard and self._takeover_seen(driver):
                await self._takeover_stop(record)
                return

            steps_used += 1
            record.steps_used = steps_used
            self._inc(record, "planner_turns")
            record.updated_at = utc_now()
            step = StepView(index=steps_used, say=turn.say)
            record.steps.append(step)
            self.bus.publish(
                record.session_id,
                "step.started",
                {
                    "index": steps_used,
                    "say": turn.say,
                    "actions": turn.actions,
                    "pending_safety_checks": turn.pending_safety_checks,
                },
            )
            if turn.say:
                self.bus.publish(
                    record.session_id,
                    "planner.say",
                    {"index": steps_used, "text": turn.say},
                )

            # ---- validate proposed actions ----
            runnable: list[dict[str, Any]] = []
            rejected: list[ActionResultView] = []
            for raw in turn.actions:
                normalized, err = validate_action(raw)
                if err is not None or normalized is None:
                    rejected.append(
                        ActionResultView(ok=False, detail=err or "invalid action")
                    )
                else:
                    runnable.append(normalized)
            for res in rejected:
                self.bus.publish(
                    record.session_id,
                    "action.result",
                    {
                        "step": steps_used,
                        "index": None,
                        "action": None,
                        "ok": False,
                        "detail": res.detail,
                    },
                )
                self._inc(record, "actions_failed")
            self._inc(record, "actions_proposed", len(runnable))

            # ---- execute MCP tool calls the planner requested ----
            tool_results: list[dict[str, Any]] = []
            for call in turn.tool_calls:
                name = str(call.get("name") or "")
                arguments = call.get("arguments")
                if not isinstance(arguments, dict):
                    arguments = {}
                if name == "ask_user":
                    outcome = await self._ask_user(record, req, arguments)
                elif self._mcp is None:
                    outcome = {
                        "name": name,
                        "ok": False,
                        "detail": "No MCP servers are configured.",
                    }
                else:
                    try:
                        result = await self._mcp.call(name, arguments)
                        outcome = {
                            "name": name,
                            "ok": bool(getattr(result, "ok", False)),
                            "detail": str(getattr(result, "detail", "") or ""),
                        }
                    except Exception as exc:  # noqa: BLE001 - one bad call must not kill the task
                        outcome = {"name": name, "ok": False, "detail": str(exc)}
                tool_results.append(outcome)
                self.bus.publish(
                    record.session_id,
                    "mcp.call",
                    {
                        "step": steps_used,
                        "tool": outcome["name"],
                        "arguments": arguments,
                        "ok": outcome["ok"],
                        "detail": outcome["detail"],
                    },
                )

            if turn.claim is None:
                if runnable:
                    line = turn.say or describe_action(runnable[0])
                    await self._pet(
                        record, "work", _short(line, 120), duration_ms=4000, priority=2
                    )
                else:
                    await self._pet(
                        record,
                        "think",
                        turn.say or "Hmm, let me think...",
                        duration_ms=4000,
                        priority=2,
                    )

            # ---- safety gate + preview + act ----
            findings = assess_actions(runnable) if runnable else []
            blocked_hits: list[str] = []
            if runnable and blocked_apps:
                blocked_hits = blocked_actions_hits(runnable, blocked_apps)
                if not blocked_hits:
                    foreground = await self._foreground_app(driver)
                    if foreground:
                        blocked_hits = blocked_app_hits(foreground, blocked_apps)

            reasons_by_action: dict[int, list[str]] = {}
            for finding in findings:
                bucket = reasons_by_action.setdefault(finding.action_index, [])
                if finding.reason not in bucket:
                    bucket.append(finding.reason)
            needs_approval = bool(findings or turn.pending_safety_checks or watch)
            preview = [
                ActionPreview(
                    index=index,
                    action=action,
                    summary=describe_action(action),
                    risk_reasons=reasons_by_action.get(index, []),
                    requires_approval=needs_approval and not blocked_hits,
                    blocked=bool(blocked_hits),
                )
                for index, action in enumerate(runnable)
            ]
            step.preview = preview
            self.bus.publish(
                record.session_id,
                "actions.preview",
                {
                    "step": steps_used,
                    "watch": watch,
                    "blocked_apps": blocked_hits,
                    "preview": [item.model_dump(mode="json") for item in preview],
                    "pending_safety_checks": turn.pending_safety_checks,
                },
            )

            approval_state = "none"
            approval_note: str | None = None
            if runnable or turn.pending_safety_checks:
                if blocked_hits:
                    # Hard policy stop: no approval can override the app blocklist.
                    detail = (
                        "Blocked by policy: "
                        + ", ".join(blocked_hits)
                        + " is on the app blocklist."
                    )
                    step.blocked = True
                    step.results = [ActionResultView(ok=False, detail=detail)] * max(
                        1, len(runnable)
                    )
                    self._inc(record, "actions_blocked", max(1, len(runnable)))
                    self.bus.publish(
                        record.session_id,
                        "actions.blocked",
                        {
                            "step": steps_used,
                            "reason": "blocked_app",
                            "blocked_apps": blocked_hits,
                            "actions": runnable,
                        },
                    )
                    await self._pet(
                        record,
                        "oops",
                        _short(detail, 160),
                        duration_ms=3500,
                        priority=2,
                    )
                else:
                    if needs_approval:
                        approval_budget = max(
                            0.0,
                            min(
                                req.approval_timeout_seconds,
                                req.max_seconds - (loop.time() - started),
                            ),
                        )
                        outcome, approval_note = await self._request_approval(
                            record,
                            req,
                            runnable,
                            findings,
                            turn.pending_safety_checks,
                            wait_budget=approval_budget,
                            watch=watch,
                        )
                        if outcome == "cancelled":
                            await self._finish(
                                record,
                                "cancelled",
                                summary="Task cancelled.",
                                pet_anim="idle",
                                pet_speech="Stopped.",
                            )
                            return
                        approval_state = outcome

                    if approval_state in ("denied", "timed_out"):
                        step.approval = approval_state
                        self._inc(record, "actions_denied", len(runnable))
                        self.bus.publish(
                            record.session_id,
                            "actions.skipped",
                            {
                                "step": steps_used,
                                "reason": approval_state,
                                "actions": runnable,
                            },
                        )
                        if approval_state == "timed_out":
                            await self._pet(
                                record,
                                "oops",
                                "No answer in time, so I skipped that.",
                                duration_ms=3500,
                                priority=2,
                            )
                    elif runnable:
                        if approval_state == "approved":
                            step.approval = "approved"
                        if (
                            current_policies.backups_enabled
                            and not record.backup_attempted
                        ):
                            await self._backup_before_step(record, step, driver)
                        step.executed = True
                        executed_results: list[ActionResultView] = []
                        for index, action in enumerate(runnable):
                            if record.cancel_requested:
                                await self._finish(
                                    record,
                                    "cancelled",
                                    summary="Task cancelled.",
                                    pet_anim="idle",
                                    pet_speech="Stopped.",
                                )
                                return
                            result = await driver.execute(action)
                            executed_results.append(
                                ActionResultView(ok=result.ok, detail=result.detail)
                            )
                            self._inc(
                                record,
                                "actions_executed" if result.ok else "actions_failed",
                            )
                            self.bus.publish(
                                record.session_id,
                                "action.result",
                                {
                                    "step": steps_used,
                                    "index": index,
                                    "action": action,
                                    "ok": result.ok,
                                    "detail": result.detail,
                                },
                            )
                            if takeover_guard and self._takeover_seen(driver):
                                step.results = executed_results
                                await self._takeover_stop(record)
                                return
                        step.results = executed_results + rejected
            if not step.executed and rejected and not step.blocked:
                step.results = rejected

            # ---- verify completion claim ----
            verified: bool | None = None
            verification: VerificationResult | None = None
            retry = False
            done = False

            if turn.claim is not None:
                step.claim = turn.claim
                self._set_status(record, "verifying")
                self.bus.publish(
                    record.session_id,
                    "verification.started",
                    {"step": steps_used, "claim": turn.claim},
                )
                await self._pet(
                    record,
                    "think",
                    f"Checking if that's really done: {_short(turn.claim, 90)}",
                    duration_ms=4000,
                    priority=2,
                )
                verification = await verify_criteria(driver, req.success_criteria)
                self._inc(record, "verifications")
                record.verification = verification
                verified = verification.status == "verified"
                self.bus.publish(
                    record.session_id,
                    "verification.result",
                    {
                        "step": steps_used,
                        "claim": turn.claim,
                        "verified": verified,
                        "verification": verification.model_dump(mode="json"),
                    },
                )
                if verified:
                    done = True
                    await self._finish(
                        record,
                        "completed",
                        claim=turn.claim,
                        summary=turn.claim,
                        pet_anim="celebrate",
                        pet_speech=f"Done! {turn.claim}",
                        pet_duration_ms=6000,
                    )
                    return
                if verification.status == "unverifiable":
                    done = True
                    await self._finish(
                        record,
                        "unverified",
                        claim=turn.claim,
                        error="no_criteria",
                        message=(
                            "The planner claimed completion, but the task defines no success criteria, "
                            "so the claim cannot be verified."
                        ),
                        pet_anim="oops",
                        pet_speech="Done? I can't verify that without success criteria.",
                    )
                    return
                verify_rejections += 1
                self._inc(record, "verify_rejections")
                self._set_status(record, "running")
                if verify_rejections > self.settings.max_verify_retries:
                    done = True
                    await self._finish(
                        record,
                        "unverified",
                        claim=turn.claim,
                        error="verification_failed",
                        message=(
                            f"Completion was claimed {verify_rejections} times, but independent verification "
                            f"failed: {_short(verification.summary, 300)}"
                        ),
                        pet_anim="oops",
                        pet_speech="Not actually done - I checked. I won't say it's finished.",
                    )
                    return
                retry = True
                await self._pet(
                    record,
                    "oops",
                    f"Not done yet: {verification.summary}",
                    duration_ms=5000,
                    priority=2,
                )

            feedback = StepFeedback(
                step_index=steps_used,
                actions=runnable,
                results=[result.model_dump() for result in step.results],
                approval=approval_state,
                approval_note=approval_note,
                executed=step.executed,
                claim=turn.claim,
                verification=verification,
                verified=verified,
                retry=retry,
                done=done,
                tool_results=tool_results,
            )
            try:
                await planner.submit(feedback)
            except PlannerError as exc:
                await self._finish(
                    record,
                    "failed",
                    error="planner_error",
                    message=str(exc),
                    pet_anim="oops",
                    pet_speech="I lost my train of thought.",
                )
                return

    async def _ask_user(
        self, record: TaskRecord, req: TaskRequest, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """Pause the task with a question to the human; wait for the answer (or timeout).

        Returns the outcome dict fed back to the planner as the `ask_user` tool result.
        """
        loop = asyncio.get_running_loop()
        question_text = str(arguments.get("question") or "").strip()
        if not question_text:
            return {
                "name": "ask_user",
                "ok": False,
                "detail": "The question was empty; ask again with a real question.",
            }
        raw_options = arguments.get("options") or []
        options: list[str] = []
        if isinstance(raw_options, list):
            for item in raw_options:
                text = str(item).strip()
                if text and text not in options:
                    options.append(text[:200])
                if len(options) >= 8:
                    break
        question_id = f"q{secrets.token_hex(6)}"
        view = QuestionView(
            id=question_id,
            question=question_text[:2000],
            options=options,
            created_at=utc_now(),
        )
        future: asyncio.Future[str] = loop.create_future()
        record.question = _Question(view=view, future=future)
        record.pending_question = view
        self._inc(record, "questions_asked")
        record.status = "awaiting_question"
        record.updated_at = utc_now()
        self.bus.publish(
            record.session_id, "task.status", {"status": "awaiting_question"}
        )
        self.bus.publish(
            record.session_id,
            "task.question",
            {"question": view.model_dump(mode="json")},
        )
        await self._pet(
            record,
            "waiting_approval",
            _short(f"Question: {question_text}", 160),
            duration_ms=600_000,
            priority=3,
        )
        decision = ""
        try:
            budget = max(0.0, req.approval_timeout_seconds)
            decision = await asyncio.wait_for(asyncio.shield(future), timeout=budget)
        except asyncio.TimeoutError:
            decision = ""
        finally:
            if record.question is not None and record.question.future is future:
                record.question = None
                record.pending_question = None
            if record.status == "awaiting_question":
                record.status = "running"
                record.updated_at = utc_now()
                self.bus.publish(
                    record.session_id, "task.status", {"status": "running"}
                )
        if decision:
            return {"name": "ask_user", "ok": True, "detail": decision}
        return {
            "name": "ask_user",
            "ok": False,
            "detail": (
                "The human did not answer in time. Continue with a reasonable assumption "
                "and state that assumption in your final claim."
            ),
        }

    async def _request_approval(
        self,
        record: TaskRecord,
        req: TaskRequest,
        runnable: list[dict[str, Any]],
        findings: list[RiskFinding],
        checks: list[dict[str, str]],
        *,
        wait_budget: float | None = None,
        watch: bool = False,
    ) -> tuple[str, str | None]:
        """Block until a human approves/denies, the timeout expires, or the task is cancelled."""
        loop = asyncio.get_running_loop()
        approval_id = "apr_" + uuid.uuid4().hex[:12]
        nonce = make_nonce()
        fingerprint = approval_fingerprint(runnable, checks)
        reasons: list[str] = []
        for finding in findings:
            if finding.reason not in reasons:
                reasons.append(finding.reason)
        if checks:
            reasons.append(
                "the model flagged a pending safety check that a human must acknowledge"
            )
        if watch and not findings and not checks:
            reasons.append(
                "Watch mode is on: every step needs your approval before Zoro acts"
            )
        if runnable:
            described = summarize_actions(runnable)
            summary = f"Run {len(runnable)} action(s): " + "; ".join(described[:4])
            if len(described) > 4:
                summary += " ..."
        else:
            summary = "Acknowledge the pending safety checks to continue."
        if watch and not findings and not checks:
            summary = "Watch mode - " + summary
        source: str = (
            "openai_safety_check"
            if checks
            else ("watch_mode" if watch and not findings else "policy")
        )
        view = ApprovalRequestView(
            id=approval_id,
            summary=summary,
            actions=runnable,
            reasons=reasons,
            checks=[PendingSafetyCheck(**check) for check in checks],
            source=source,
            created_at=utc_now(),
            nonce=nonce,
            fingerprint=fingerprint,
        )
        future: asyncio.Future[tuple[str, str | None]] = loop.create_future()
        record.approval = _Approval(view=view, future=future)
        record.pending_approval = view
        self._inc(record, "approvals_requested")
        record.status = "awaiting_approval"
        record.updated_at = utc_now()
        self.bus.publish(
            record.session_id, "task.status", {"status": "awaiting_approval"}
        )
        self.bus.publish(
            record.session_id,
            "safety.approval_required",
            {"approval": view.model_dump(mode="json")},
        )

        decision = "timed_out"
        note: str | None = None
        waited_from = loop.time()
        wait_applied = False
        try:
            wait_applied = await self._pet(
                record,
                "waiting_approval",
                approval_speech(findings, len(runnable), len(checks)),
                duration_ms=600_000,
                priority=3,
            )
            try:
                budget = (
                    req.approval_timeout_seconds
                    if wait_budget is None
                    else max(0.0, float(wait_budget))
                )
                if budget <= 0:
                    raise asyncio.TimeoutError
                decision, note = await asyncio.wait_for(
                    asyncio.shield(future), timeout=budget
                )
            except asyncio.TimeoutError:
                decision, note = "timed_out", None
        finally:
            record.approval_wait_total += loop.time() - waited_from
            if record.approval is not None and record.approval.future is future:
                record.approval = None
                record.pending_approval = None
            if not record.terminal:
                record.status = "running"
                record.updated_at = utc_now()

        if decision == "approve":
            self._inc(record, "approvals_granted")
        self.bus.publish(
            record.session_id,
            "safety.approval_resolved",
            {"approval_id": approval_id, "decision": decision, "note": note},
        )
        if wait_applied:
            # The waiting layer was applied at priority 3. Clear it with a bare "idle"
            # reset, otherwise later reactions (work, oops, celebrate at priority 2) would
            # be rejected as lower priority and the pet would stay stuck on "wait".
            await self._pet(record, "idle")
        # The event carries the raw decision ("approve"/"deny"); the loop works with the
        # step vocabulary ("approved"/"denied"/"timed_out"/"cancelled").
        outcome = {"approve": "approved", "deny": "denied"}.get(decision, decision)
        return outcome, note


__all__ = [
    "ApiError",
    "Orchestrator",
    "TERMINAL_EVENT_TYPES",
    "approval_fingerprint",
    "make_nonce",
]
