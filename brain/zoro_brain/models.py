"""Pydantic request / response models for the Zoro Brain HTTP API."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

TaskStatus = Literal[
    "queued",
    "running",
    "awaiting_approval",
    "awaiting_question",
    "verifying",
    "completed",
    "failed",
    "cancelled",
    "unverified",
]

TERMINAL_STATUSES: frozenset[str] = frozenset(
    {"completed", "failed", "cancelled", "unverified"}
)

CriterionType = Literal[
    "file_exists",
    "file_absent",
    "file_contains",
    "file_not_contains",
    "file_equals",
    "file_sha256",
    "terminal_output_contains",
    "window_title_contains",
    "app_running",
    "clipboard_contains",
    "dir_contains",
]

ALLOWED_ACTION_TYPES: frozenset[str] = frozenset(
    {
        "click",
        "double_click",
        "move",
        "drag",
        "scroll",
        "keypress",
        "type",
        "wait",
        "screenshot",
    }
)


def utc_now() -> str:
    """ISO-8601 UTC timestamp with millisecond precision."""
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


class PendingSafetyCheck(BaseModel):
    """A safety check the model asked a human to confirm before its actions run."""

    id: str
    code: str | None = None
    message: str | None = None


class Criterion(BaseModel):
    """An independent, machine-checkable definition of task success."""

    model_config = ConfigDict(extra="forbid")

    type: CriterionType
    path: str | None = Field(default=None, max_length=512)
    text: str | None = Field(default=None, max_length=20_000)

    @model_validator(mode="after")
    def _validate(self) -> "Criterion":
        if self.type.startswith("file_"):
            if not self.path or not self.path.strip():
                raise ValueError(f"criterion `{self.type}` requires a non-empty `path`")
            if (
                self.type
                in ("file_contains", "file_not_contains", "file_equals", "file_sha256")
                and self.text is None
            ):
                raise ValueError(f"criterion `{self.type}` requires `text`")
            if self.type == "file_sha256":
                digest = (self.text or "").strip().lower()
                if len(digest) != 64 or any(
                    ch not in "0123456789abcdef" for ch in digest
                ):
                    raise ValueError(
                        "criterion `file_sha256` requires `text` to be a 64-character hex SHA-256 digest"
                    )
        elif self.type == "dir_contains":
            if not self.path or not self.path.strip():
                raise ValueError("criterion `dir_contains` requires a non-empty `path`")
            if not (self.text or "").strip():
                raise ValueError("criterion `dir_contains` requires non-empty `text`")
        elif self.type == "terminal_output_contains":
            if not (self.text or "").strip():
                raise ValueError(
                    "criterion `terminal_output_contains` requires non-empty `text`"
                )
        elif self.text is None:
            raise ValueError(f"criterion `{self.type}` requires `text`")
        elif self.type in (
            "window_title_contains",
            "app_running",
            "clipboard_contains",
        ):
            if not (self.text or "").strip():
                raise ValueError(f"criterion `{self.type}` requires non-empty `text`")
        return self

    def describe(self) -> str:
        if self.type == "terminal_output_contains":
            return f"terminal output contains {self.text!r}"
        if self.type in ("file_contains", "file_not_contains", "file_equals"):
            return f"{self.path} {self.type.removeprefix('file_')} {self.text!r}"
        if self.type == "file_sha256":
            return f"{self.path} sha256 {self.text!r}"
        if self.type == "window_title_contains":
            return f"the active window title contains {self.text!r}"
        if self.type == "app_running":
            return f"app {self.text!r} is running"
        if self.type == "clipboard_contains":
            return f"clipboard contains {self.text!r}"
        if self.type == "dir_contains":
            return f"directory {self.path} contains {self.text!r}"
        return f"{self.path} {self.type.removeprefix('file_')}"


class SimTurn(BaseModel):
    """One scripted planner turn for the deterministic `sim` planner."""

    model_config = ConfigDict(extra="forbid")

    say: str | None = Field(default=None, max_length=1000)
    actions: list[dict[str, Any]] = Field(default_factory=list)
    done: str | None = Field(default=None, max_length=2000)
    pending_safety_checks: list[PendingSafetyCheck] = Field(default_factory=list)
    fail: str | None = Field(default=None, max_length=1000)


class TaskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    goal: str = Field(min_length=1, max_length=4000)
    success_criteria: list[Criterion] = Field(default_factory=list, max_length=20)
    max_steps: int = Field(default=20, ge=1, le=100)
    max_seconds: float = Field(default=180.0, gt=0, le=3600)
    approval_timeout_seconds: float = Field(default=300.0, gt=0, le=3600)
    planner: Literal["auto", "sim", "openai"] = "auto"
    desktop: Literal["auto", "sim", "live"] = "auto"
    # When true and `success_criteria` is empty, the brain proposes verifiable criteria for the
    # goal before planning (used by voice commands, which arrive without hand-written criteria).
    auto_criteria: bool = False
    # Watch mode: preview every step in plain English and require human approval before any
    # action runs (even safe ones). None = use the Watch mode setting from /v1/policies.
    watch: bool | None = None
    sim_plan: list[SimTurn] | None = Field(default=None, max_length=200)
    initial_files: dict[str, str] | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    # Optional client key: repeating a create with the same key returns the existing task.
    idempotency_key: str | None = Field(default=None, max_length=128)

    @model_validator(mode="after")
    def _validate(self) -> "TaskRequest":
        if self.planner == "sim" and not self.sim_plan:
            raise ValueError("planner `sim` requires a non-empty `sim_plan`")
        if self.sim_plan is not None and self.planner == "openai":
            raise ValueError("`sim_plan` cannot be used with planner `openai`")
        if self.initial_files is not None:
            if len(self.initial_files) > 24:
                raise ValueError("`initial_files` supports at most 24 files")
            for path, content in self.initial_files.items():
                if (
                    not path
                    or len(path) > 64
                    or any(ch in path for ch in '/\\:*?"<>|')
                    or path.strip() != path
                ):
                    raise ValueError(f"invalid simulated file name: {path!r}")
                if len(content) > 4000:
                    raise ValueError(
                        f"simulated file {path!r} content is limited to 4000 characters"
                    )
        return self

    def sim_driver(self) -> "SimDriverRequest":
        return SimDriverRequest(
            sim_plan=self.sim_plan or [],
            initial_files=self.initial_files or {},
        )


class SimDriverRequest(BaseModel):
    """Internal: how a sim-planner task is wired to its deterministic planner + desktop."""

    sim_plan: list[SimTurn]
    initial_files: dict[str, str]


class ApproveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approval_id: str = Field(min_length=1, max_length=80)
    decision: Literal["approve", "deny"]
    note: str | None = Field(default=None, max_length=500)
    # Optional binding checks. When supplied they must match the pending approval exactly;
    # the voice loop always supplies both the spoken nonce and the action fingerprint.
    nonce: str | None = Field(default=None, max_length=80)
    fingerprint: str | None = Field(default=None, max_length=128)


class QuestionView(BaseModel):
    """A question the planner asked mid-task; the task waits until it is answered."""

    id: str
    question: str
    options: list[str] = Field(default_factory=list)
    created_at: str


class AnswerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question_id: str = Field(min_length=1, max_length=80)
    answer: str = Field(min_length=1, max_length=2000)


class ErrorResponse(BaseModel):
    ok: Literal[False] = False
    error: str
    message: str


class VerificationCheck(BaseModel):
    criterion: Criterion
    description: str
    passed: bool
    detail: str


class VerificationResult(BaseModel):
    status: Literal["verified", "failed", "unverifiable"]
    checks: list[VerificationCheck] = Field(default_factory=list)
    summary: str


class ApprovalRequestView(BaseModel):
    id: str
    summary: str
    actions: list[dict[str, Any]]
    reasons: list[str]
    checks: list[PendingSafetyCheck] = Field(default_factory=list)
    source: Literal["policy", "openai_safety_check", "watch_mode"]
    created_at: str
    # Spoken approvals must include this per-request phrase (e.g. "amber 42"), so ambient
    # "yes"/"ok" in the room can never approve a destructive action.
    nonce: str = ""
    # SHA-256 over the canonical action batch + checks: binds the approval to exactly what
    # the reviewer saw.
    fingerprint: str = ""


class ActionResultView(BaseModel):
    ok: bool
    detail: str


class ActionPreview(BaseModel):
    """Plain-English preview of one proposed action before it runs."""

    index: int
    action: dict[str, Any]
    summary: str
    risk_reasons: list[str] = Field(default_factory=list)
    requires_approval: bool = False
    blocked: bool = False


class StepView(BaseModel):
    index: int
    say: str | None = None
    actions: list[dict[str, Any]] = Field(default_factory=list)
    preview: list[ActionPreview] = Field(default_factory=list)
    approval: Literal["none", "approved", "denied", "timed_out"] = "none"
    executed: bool = False
    results: list[ActionResultView] = Field(default_factory=list)
    claim: str | None = None
    # True when the batch was refused by policy (for example a blocked app) without running.
    blocked: bool = False
    # Snapshot taken before this task's first executed action, when backups were enabled.
    backup_id: str | None = None


class ProofItem(BaseModel):
    description: str
    passed: bool
    detail: str


class ResultCard(BaseModel):
    """Human-facing summary of a finished task with its independent proof."""

    status: str
    headline: str
    goal: str
    claim: str | None = None
    verified: bool = False
    verification_summary: str | None = None
    proof: list[ProofItem] = Field(default_factory=list)
    steps_executed: int = 0
    undo_available: bool = False
    backup_id: str | None = None
    undone_at: str | None = None
    error: str | None = None
    error_message: str | None = None
    summary: str | None = None
    finished_at: str | None = None
    next_action: str | None = None


class TaskView(BaseModel):
    id: str
    session_id: str
    goal: str
    status: TaskStatus
    planner: str
    desktop: str
    created_at: str
    updated_at: str
    finished_at: str | None = None
    steps_used: int
    max_steps: int
    max_seconds: float
    claim: str | None = None
    verification: VerificationResult | None = None
    pending_approval: ApprovalRequestView | None = None
    pending_question: QuestionView | None = None
    error: str | None = None
    error_message: str | None = None
    summary: str | None = None
    stats: dict[str, int] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)
    success_criteria: list[Criterion] = Field(default_factory=list)
    steps: list[StepView] = Field(default_factory=list)
    # Workspace backup taken before the first executed action (None when nothing ran or
    # backups were disabled / too large).
    backup_id: str | None = None
    undo_available: bool = False
    undone_at: str | None = None
    # Populated for finished tasks; None while a task is still running.
    result_card: ResultCard | None = None


class CreateTaskResponse(BaseModel):
    task: TaskView


class UndoResponse(BaseModel):
    ok: Literal[True] = True
    task_id: str
    backup_id: str
    restored_files: list[str] = Field(default_factory=list)
    removed_files: list[str] = Field(default_factory=list)
    undone_at: str
    task: TaskView


class TranscribeResponse(BaseModel):
    transcript: str


class VoiceTaskResponse(BaseModel):
    """Result of `POST /v1/voice`: the transcript, the command after the wake word (if any), and the task."""

    transcript: str
    goal: str | None = None
    task: TaskView | None = None
    wake_matched: bool = False


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    name: Literal["zoro-brain"] = "zoro-brain"
    version: str
    model: str
    planner_available: dict[str, bool]
    companion_url: str | None
    voice_available: bool = False
    stt_model: str = ""
    offline_wake_available: bool = False
    active_connection: str | None = None
    connection_kind: str | None = None


class ConnectionModels(BaseModel):
    """Model roles for a connection: planner, independent criteria suggester, speech-to-text."""

    planner: str | None = Field(default=None, max_length=100)
    criteria: str | None = Field(default=None, max_length=100)
    stt: str | None = Field(default=None, max_length=100)


class ConnectionCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    kind: Literal["openai", "openai_compatible", "demo"]
    base_url: str | None = Field(default=None, max_length=2048)
    api_key: str | None = Field(default=None, max_length=4096)
    models: ConnectionModels | None = None


class ConnectionUpdateRequest(BaseModel):
    name: str | None = Field(default=None, max_length=64)
    base_url: str | None = Field(default=None, max_length=2048)
    api_key: str | None = Field(default=None, max_length=4096)
    models: ConnectionModels | None = None


class ConnectionView(BaseModel):
    """A connection as shown to clients: never includes the API key."""

    id: str
    name: str
    kind: Literal["openai", "openai_compatible", "demo"]
    base_url: str | None = None
    models: dict[str, str] = Field(default_factory=dict)
    has_key: bool = False
    key_hint: str = ""
    active: bool = False
    created_at: str | None = None
    updated_at: str | None = None


class ConnectionListResponse(BaseModel):
    connections: list[ConnectionView]
    active_id: str | None = None


class ConnectionResponse(BaseModel):
    connection: ConnectionView


class ConnectionProbeResponse(BaseModel):
    ok: bool
    connection_id: str
    status_code: int | None = None
    message: str
    latency_ms: int = 0
    model: str | None = None
