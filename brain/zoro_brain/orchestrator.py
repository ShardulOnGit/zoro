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
import sys
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from .companion import CompanionPet, NullPet
from .config import Settings
from .desktop import LiveDesktop, SimDesktop, validate_action
from .events import TERMINAL_EVENT_TYPES, EventBus
from .models import (
    ActionResultView,
    ApprovalRequestView,
    ApproveRequest,
    Criterion,
    PendingSafetyCheck,
    StepView,
    TaskRequest,
    TaskView,
    VerificationResult,
    utc_now,
)
from .planner import (
    OpenAIPlanner,
    Planner,
    PlannerError,
    PlannerExhausted,
    SimPlanner,
    StepFeedback,
)
from .safety import (
    RiskFinding,
    approval_speech,
    assess_actions,
    describe_action,
    summarize_actions,
)
from .verify import verify_criteria
from .voice import OpenAICriteriaSuggester

PlannerFactory = Callable[[TaskRequest, Any, Settings], Planner]
DesktopFactory = Callable[[TaskRequest, Settings], Any]

STAT_KEYS: tuple[str, ...] = (
    "planner_turns",
    "actions_proposed",
    "actions_executed",
    "actions_failed",
    "actions_denied",
    "approvals_requested",
    "approvals_granted",
    "verifications",
    "verify_rejections",
    "pet_reactions",
)

_TERMINAL_EVENT = {
    "completed": "task.completed",
    "failed": "task.failed",
    "cancelled": "task.cancelled",
    "unverified": "task.unverified",
}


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
    approval_wait_total: float = 0.0

    def to_view(self) -> TaskView:
        return TaskView(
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
            error=self.error,
            error_message=self.error_message,
            summary=self.summary,
            stats=dict(self.stats),
            metadata=dict(self.metadata),
            success_criteria=[item.model_copy(deep=True) for item in self.criteria],
            steps=[step.model_copy(deep=True) for step in self.steps],
        )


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
    ) -> None:
        self.settings = settings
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
        self._openai_client: Any = None

    # ---- public API ----------------------------------------------------------------
    def planner_available(self) -> dict[str, bool]:
        return {
            "sim": True,
            "openai": bool(
                self._planner_factory is not None or self.settings.openai_api_key
            ),
        }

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
        planner_name, desktop_name = self._resolve_planes(req)
        if not planner_name:
            raise ApiError(
                503,
                "planner_unavailable",
                "No planner is available: submit a task with `sim_plan` for the deterministic planner, or set OPENAI_API_KEY.",
            )
        if (
            planner_name == "openai"
            and self._planner_factory is None
            and not self.settings.openai_api_key
        ):
            raise ApiError(
                503,
                "planner_unavailable",
                "The OpenAI planner is not configured: set OPENAI_API_KEY (and optionally OPENAI_BASE_URL / ZORO_MODEL).",
            )
        if not desktop_name:
            raise ApiError(
                503,
                "desktop_unavailable",
                "The live desktop driver requires Windows. Use planner/desktop `sim` with `sim_plan` on this platform.",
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
        decision = "approve" if req.decision == "approve" else "deny"
        approval.future.set_result((decision, req.note))
        return record.to_view()

    async def cancel(self, task_id: str) -> TaskView:
        record = self._record(task_id)
        if record.terminal:
            raise ApiError(
                409,
                "task_not_running",
                f"Task {task_id} already finished with status {record.status!r}.",
            )
        record.cancel_requested = True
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
                summary="Task cancelled.",
                pet_anim="idle",
                pet_speech="Stopped.",
            )
        return record.to_view()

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
        if self._openai_client is not None:
            with contextlib.suppress(Exception):
                await self._openai_client.close()
            self._openai_client = None
        with contextlib.suppress(Exception):
            await self.pet.aclose()

    async def openai_client(self) -> Any:
        """The shared AsyncOpenAI client (used by the planner, voice and criteria helpers)."""
        return await self._get_openai_client()

    # ---- runtime helpers -----------------------------------------------------------
    def _resolve_planes(self, req: TaskRequest) -> tuple[str, str]:
        """Resolve ``auto`` planner/desktop choices and reject impossible combinations."""
        has_sim_plan = bool(req.sim_plan)
        has_key = self._planner_factory is not None or bool(
            self.settings.openai_api_key
        )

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
        if self._openai_client is None:
            try:
                from openai import AsyncOpenAI
            except Exception as exc:  # noqa: BLE001
                raise ApiError(
                    503,
                    "planner_unavailable",
                    f"The `openai` package is not installed: {exc}",
                ) from exc
            kwargs: dict[str, Any] = {
                "api_key": self.settings.openai_api_key,
                "max_retries": 1,
            }
            if self.settings.openai_base_url:
                kwargs["base_url"] = self.settings.openai_base_url
            self._openai_client = AsyncOpenAI(**kwargs)
        return self._openai_client

    async def _derive_criteria(self, goal: str) -> list[Criterion]:
        """Ask the criteria suggester for checkable file criteria for a spoken goal."""
        suggester = self._criteria_suggester
        if suggester is None:
            if not self.settings.openai_api_key:
                raise ApiError(
                    503,
                    "criteria_unavailable",
                    "`auto_criteria` needs the OpenAI key (for the criteria suggester) or explicit `success_criteria`.",
                )
            client = await self._get_openai_client()
            suggester = OpenAICriteriaSuggester(
                client,
                model=self.settings.model,
                workspace=self.settings.workspace,
                timeout_seconds=min(self.settings.planner_timeout_seconds, 45.0),
            )
            self._criteria_suggester = suggester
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

    async def _pet(
        self,
        record: TaskRecord,
        animation: str,
        speech: str | None = None,
        *,
        duration_ms: int | None = None,
        priority: int | None = None,
    ) -> bool:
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
        self.bus.publish(
            record.session_id,
            _TERMINAL_EVENT.get(status, "task.failed"),
            {"task": record.to_view().model_dump(mode="json")},
        )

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

    async def _run_inner(self, record: TaskRecord, req: TaskRequest) -> None:
        self._set_status(record, "running")

        if self._desktop_factory is not None:
            driver = self._desktop_factory(req, self.settings)
        elif record.desktop_name == "sim":
            driver = SimDesktop(req.initial_files)
        else:
            driver = LiveDesktop(workspace=self.settings.workspace)

        if self._planner_factory is not None:
            planner = self._planner_factory(req, driver, self.settings)
        elif record.planner_name == "sim":
            planner = SimPlanner(req.sim_plan or [])
        else:
            client = await self._get_openai_client()
            planner = OpenAIPlanner(
                client,
                model=self.settings.model,
                timeout_seconds=self.settings.planner_timeout_seconds,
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
            elapsed = loop.time() - started - record.approval_wait_total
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

            # ---- safety gate + act ----
            approval_state = "none"
            approval_note: str | None = None
            if runnable or turn.pending_safety_checks:
                findings = assess_actions(runnable)
                if findings or turn.pending_safety_checks:
                    outcome, approval_note = await self._request_approval(
                        record, req, runnable, findings, turn.pending_safety_checks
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
                    step.results = executed_results + rejected
            if not step.executed and rejected:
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

    async def _request_approval(
        self,
        record: TaskRecord,
        req: TaskRequest,
        runnable: list[dict[str, Any]],
        findings: list[RiskFinding],
        checks: list[dict[str, str]],
    ) -> tuple[str, str | None]:
        """Block until a human approves/denies, the timeout expires, or the task is cancelled."""
        loop = asyncio.get_running_loop()
        approval_id = "apr_" + uuid.uuid4().hex[:12]
        reasons: list[str] = []
        for finding in findings:
            if finding.reason not in reasons:
                reasons.append(finding.reason)
        if checks:
            reasons.append(
                "the model flagged a pending safety check that a human must acknowledge"
            )
        if runnable:
            described = summarize_actions(runnable)
            summary = f"Run {len(runnable)} action(s): " + "; ".join(described[:4])
            if len(described) > 4:
                summary += " ..."
        else:
            summary = "Acknowledge the pending safety checks to continue."
        view = ApprovalRequestView(
            id=approval_id,
            summary=summary,
            actions=runnable,
            reasons=reasons,
            checks=[PendingSafetyCheck(**check) for check in checks],
            source="openai_safety_check" if checks else "policy",
            created_at=utc_now(),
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
                decision, note = await asyncio.wait_for(
                    asyncio.shield(future), timeout=req.approval_timeout_seconds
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


__all__ = ["ApiError", "Orchestrator", "TERMINAL_EVENT_TYPES"]
