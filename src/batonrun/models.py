"""Core data models for batonrun."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any


PERMISSION_MODES = ("read-only", "write", "auto", "yolo")
TASK_STATUSES = ("active", "done", "archived", "failed")
WORKFLOW_STATES = ("not_started", "running", "awaiting_review", "interrupted", "needs_attention",
                   "done", "archived", "failed")
MANUAL_SEED_CHARS = 32_000
AUTO_SEED_CHARS = 12_000


def display_text(text: str) -> str:
    """Keep Unicode readable and escape undecodable POSIX filename bytes in text output."""
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


@dataclass
class SessionMessage:
    role: str  # "user" | "assistant"
    text: str
    timestamp: str | None = None
    phase: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SessionInfo:
    agent: str
    session_id: str
    cwd: str | None = None
    updated_at: str | None = None
    created_at: str | None = None
    title: str | None = None
    source_path: str | None = None
    locked: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SessionTranscript:
    info: SessionInfo
    messages: list[SessionMessage] = field(default_factory=list)
    total_messages: int = 0
    truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "info": self.info.to_dict(),
            "messages": [m.to_dict() for m in self.messages],
            "total_messages": self.total_messages,
            "truncated": self.truncated,
        }


@dataclass
class AgentDoctorInfo:
    agent: str
    binary: str
    resolved_path: str | None
    available: bool
    version: str | None = None
    supports_native_fork: bool = True
    session_dir: str | None = None
    session_dir_exists: bool = False
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RunRequest:
    action: str  # "start" | "fork" | "resume"
    workdir: str
    prompt: str
    session_id: str | None = None
    permission: str = "write"
    model: str | None = None
    effort: str | None = None
    add_dirs: list[str] = field(default_factory=list)
    output_schema: str | None = None
    extra_args: list[str] = field(default_factory=list)
    last_message_file: str | None = None
    is_git_repo: bool = True
    strict_native_fork: bool = False
    fork_context_preamble: str | None = None


@dataclass(frozen=True)
class ModelSettings:
    requested_model: str | None = None
    requested_effort: str | None = None
    effective_model: str | None = None
    effective_effort: str | None = None
    effective_model_source: str | None = None
    effective_effort_source: str | None = None


@dataclass(frozen=True)
class SeedContext:
    source: str
    text: str
    truncated: bool


@dataclass
class ParsedOutput:
    session_id: str | None = None
    final_message: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    cost_usd: float | None = None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    event_count: int = 0
    model_settings: ModelSettings = field(default_factory=ModelSettings)


@dataclass(kw_only=True)
class GitReceipt:
    """Historical metadata. Unknown values stay null, including on old turns."""
    head_before: str | None = None
    head_after: str | None = None
    branch_before: str | None = None
    branch: str | None = None
    head_change: str | None = None
    commit_count: int | None = None
    commits_created: list[dict[str, str]] | None = None
    working_tree_clean: bool | None = None
    untracked_count: int | None = None


@dataclass
class GitEvidence(GitReceipt):
    is_git_repo: bool = False
    changed_files: list[str] = field(default_factory=list)
    all_dirty_files: list[str] = field(default_factory=list)
    diff_stat: str = ""
    diff_file: str | None = None
    evidence_status: str = "complete"
    warnings: list[str] = field(default_factory=list)

    # Keep the evidence preview small. Store the complete list once, on the turn.
    additional_commits: list[dict[str, str]] = field(default_factory=list, repr=False)

    def receipt(self) -> GitReceipt:
        receipt = GitReceipt(**{f.name: getattr(self, f.name) for f in fields(GitReceipt)})
        if self.additional_commits:
            receipt.commits_created = (self.commits_created or []) + self.additional_commits
        return receipt

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("additional_commits")
        return data


@dataclass
class TurnInfo:
    """Fields used by live observers without loading prompts, replies or patches."""
    task_id: str
    turn_number: int
    agent: str
    status: str
    stdout_log: str | None
    stderr_log: str | None
    created_at: str
    duration_sec: float
    evidence_status: str
    timeout_reason: str | None
    model_settings: ModelSettings = field(default_factory=ModelSettings)
    permission: str | None = None
    fork_mode: str | None = None
    seed_source: str | None = None
    seed_summary_chars: int | None = None
    seed_summary_truncated: bool | None = None
    action: str | None = None
    result_reason: str | None = None


@dataclass
class TurnRecord:
    id: int | None
    task_id: str
    turn_number: int
    action: str  # "start" | "fork" | "resume" | "check"
    agent: str
    prompt: str
    session_id_before: str | None
    session_id_after: str | None
    fork_mode: str | None  # "native" | "context_seeded" | None
    exit_code: int
    status: str  # running, ok, no_reply, error, timeout, or interrupted
    duration_sec: float
    summary: str
    command: list[str]
    stdout_log: str | None
    stderr_log: str | None
    diff_file: str | None
    changed_files: list[str]
    diff_stat: str
    usage: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    created_at: str = ""
    evidence_status: str = "unknown"
    timeout_reason: str | None = None
    model_settings: ModelSettings = field(default_factory=ModelSettings)
    permission: str | None = None
    seed_source: str | None = None
    seed_summary_chars: int | None = None
    seed_summary_truncated: bool | None = None
    git: GitReceipt = field(default_factory=GitReceipt)
    tools_completed: int | None = None
    reconnect_count: int | None = None
    result_reason: str | None = None

    def __post_init__(self) -> None:
        # Also recognize older agy turns stored as successful with no recorded reply.
        if self.agent == "agy" and self.status == "ok" and not self.summary.strip():
            self.status = "no_reply"

    def reply_path(self) -> Path | None:
        if not self.stdout_log or self.action == "check" or self.status in ("running", "no_reply", "interrupted"):
            return None
        path = Path(self.stdout_log).parent / f"turn-{self.turn_number:02d}.last.md"
        try:
            return path if path.is_file() and path.stat().st_size else None
        except FileNotFoundError:
            return None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.update(data.pop("model_settings"))
        if self.usage:
            data["usage_context"] = self.usage_context()
        return data

    def usage_context(self) -> dict[str, Any]:
        """Describe the provider counters without treating a resumed thread total as a turn delta."""
        source = {
            "codex": "turn.completed.usage", "agy": "result.usage",
            "claude": "result.usage", "opencode": "step_finish.tokens",
        }.get(self.agent, "worker")
        context: dict[str, Any] = {"source": source, "scope": "provider_unspecified"}
        if self.agent == "opencode":
            context["scope"] = "latest_reported_value_per_step_field"
            if "cost_usd" in self.usage:
                context["cost_scope"] = "sum_of_reported_steps_in_this_run"
        # Some protocol versions expose explicit per-turn and cumulative counters.
        for label, keys in (("last_turn", ("last_token_usage", "last")),
                            ("session_total", ("total_token_usage", "total"))):
            for key in keys:
                if isinstance(self.usage.get(key), dict):
                    context[label] = self.usage[key]
                    break
        if "last_turn" in context or "session_total" in context:
            context["scope"] = "explicit_provider_counters"
        return context


@dataclass
class TaskRecord:
    task_id: str
    title: str
    agent: str
    project_dir: str
    workdir: str
    isolation: str  # "in_place" | "worktree"
    worktree_branch: str | None
    source_session_id: str | None
    active_session_id: str | None
    status: str  # "active" | "done" | "archived" | "failed"
    turns_count: int
    notes: str
    created_at: str
    updated_at: str
    group: str | None = field(default=None, kw_only=True)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TaskListItem(TaskRecord):
    workflow_state: str
    last_turn_action: str | None
    last_turn_status: str | None
    last_duration_sec: float | None
    last_worker_turn_number: int | None
    effective_effort: str | None
    permission: str | None
    last_check_turn_number: int | None = None
