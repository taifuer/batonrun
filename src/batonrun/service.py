"""High-level orchestration service layer for batonrun."""
from __future__ import annotations

import json
import math
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import warnings
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from batonrun.adapters import all_adapters, get_adapter
from batonrun.adapters.codex import CodexOutput, loopback_error
from batonrun.adapters.base import BaseAdapter, activity_preview, build_context_seed_prompt, format_transcript_markdown
from batonrun.control import DeadlineAlerts, TurnControl, activity_fields, extend_turn, progress_fields
from batonrun.diagnostics import probe_auth, storage_permissions
from batonrun.git_ops import (
    capture_snapshot,
    collect_evidence,
    ManagedWorktree,
    create_managed_worktree,
    discard_unused_worktree,
    git_repo_root,
    is_git_repo,
    inspect_worktree,
    remove_worktree,
)
from batonrun.models import (
    AUTO_SEED_CHARS,
    GitEvidence,
    MANUAL_SEED_CHARS,
    ModelSettings,
    RunRequest,
    SeedContext,
    SessionInfo,
    SessionTranscript,
    TaskListItem,
    TaskRecord,
    TurnInfo,
    TurnRecord,
    display_text,
)
from batonrun.private_files import native_reply_file, private_opener
from batonrun.runner import ProcessOptions, run_process, workdir_lock
from batonrun.state import SessionAlreadyEnrolled, StateStore


def _publish_task_id(path: Path, task_id: str) -> None:
    """Make a complete ID visible exactly once, including for concurrent launches."""
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="ascii") as tmp:
        tmp.write(task_id + "\n")
        tmp.flush()
        try:
            os.link(tmp.name, path)
        except FileExistsError as exc:
            raise ValueError(f"--task-id-file already exists: {path}. Choose a new path for this launch.") from exc


@dataclass(frozen=True)
class PhaseLimits:
    tool: float | None = None
    reasoning: float | None = None
    grace: float = 0
    max_grace: float | None = None
    heartbeat: float = 0

    def deadline(self, timeout: float, lock_wait: float | None, idle: float) -> float | None:
        for value in (timeout, lock_wait, idle, self.tool, self.reasoning, self.grace, self.max_grace, self.heartbeat):
            if value is not None and (not math.isfinite(value) or value < 0):
                raise ValueError("Timeouts must be nonnegative and finite.")
        if self.max_grace is not None and not (self.grace > 0 and self.max_grace > 0 and timeout > 0):
            raise ValueError("--max-grace requires positive --grace-on-active, --max-grace and --timeout.")
        if not math.isfinite(timeout + (self.grace if self.max_grace is None else self.max_grace)):
            raise ValueError("The total timeout plus the automatic grace budget must be finite.")
        return time.monotonic() + timeout if timeout else None


def _transport_error(diagnostic: str) -> str | None:
    for line in diagnostic.lower().splitlines():
        if any(word in line for word in ("reconnecting...", "unauthorized", "forbidden", "permission denied",
                                         "quota", "rate limit", "401 ", "403 ", "429 ")):
            continue
        for marker in ("workspace routing discovery failed", "error sending request", "connection reset by peer",
                       "temporary failure in name resolution", "tls handshake timeout", "connection refused"):
            if marker in line:
                return marker
    return None


def recovery_advice(task: TaskRecord, turn: TurnRecord) -> dict[str, Any] | None:
    if turn.action not in ("start", "fork", "resume") or turn.status not in ("error", "interrupted", "timeout", "no_reply"):
        return None
    before_dispatch = turn.evidence_status == "not_started" and turn.summary.startswith("Before worker dispatch:")
    transport = any(_transport_error(error) for error in turn.errors)
    if before_dispatch:
        kind = "before_dispatch"
    elif transport and turn.status == "error":
        kind = "transport_error"
    elif turn.status == "error" and turn.result_reason == "incomplete":
        kind = "incomplete"
    else:
        kind = turn.status
    fields = progress_fields(turn)
    observed = bool(turn.changed_files or turn.reply_path() or fields.get("tools_completed")
                    or fields.get("recent_activities") or fields.get("last_agent_message"))
    if not observed and not before_dispatch and "recent_activities" not in fields:
        observed = None
    if task.turns_count > turn.turn_number:
        action, hint = "inspect_later_turns", f"Inspect the subsequent turns with batonrun show {task.task_id}."
    elif turn.session_id_after and turn.session_id_after == task.active_session_id:
        reopen = " --reopen" if task.status == "archived" else ""
        action = "inspect_then_resume"
        permission = " --permission read-only" if turn.permission == "read-only" else ""
        hint = (f"Inspect the logs and workdir, then continue with "
                f"batonrun resume {task.task_id}{reopen}{permission} -m 'Describe the remaining work'")
    elif turn.action == "resume":
        action = "inspect_session"
        hint = f"Inspect the session and changes with batonrun show {task.task_id} before continuing."
    else:
        action = "inspect_then_redispatch"
        hint = (f"No verified worker session is available. Inspect this turn and its workdir. "
                f"If a new dispatch is appropriate, run {turn.action} again "
                "with a fresh receipt path if using --task-id-file.")
    if fields.get("stalled_reconnect_loop") and task.turns_count == turn.turn_number:
        action = "inspect_then_split"
        hint = ("Repeated reconnects without progress. Inspect the workdir and logs. "
                "Split the work into smaller start tasks or fork with a reviewed --seed-summary FILE.")
    if kind == "incomplete":
        hint = "Missing completion event. Verify any saved reply and changes before retrying. " + hint
    if kind == "no_reply":
        hint = "No final reply. Check for completed work and permission prompts. " + hint
    if kind == "transport_error" and not observed:
        hint = "Request delivery is unknown. " + hint
    dispatch = "attempted" if turn.command or fields.get("events_seen") else "unknown"
    if before_dispatch:
        dispatch = "not_started"
    return dict(kind=kind, dispatch=dispatch, work_observed=observed, next_action=action, hint=hint)


def turn_details(task: TaskRecord, turn: TurnRecord) -> dict[str, Any]:
    data = turn.to_dict()
    data.update(activity_fields(turn))
    advice = recovery_advice(task, turn)
    if advice:
        data["recovery"] = advice
    return data


@dataclass
class ExecutionReport:
    task: TaskRecord
    turn: TurnRecord
    evidence: GitEvidence

    def to_dict(self) -> dict[str, Any]:
        return {
            "task": self.task.to_dict(),
            "turn": turn_details(self.task, self.turn),
            "evidence": self.evidence.to_dict(),
        }


def _default_title(prompt: str, fallback: str) -> str:
    for line in prompt.splitlines():
        s = line.strip()
        if s:
            return s[:80]
    return fallback


class BatonrunService:
    """Tool-layer bridge coordinating local agent CLIs, sessions, and objective evidence."""

    def __init__(self, store: StateStore | None = None) -> None:
        self.store = store or StateStore()

    def doctor(self, *, auth: bool = False, permissions: bool = False) -> dict[str, Any]:
        git_path = shutil.which("git")
        agents = []
        for adapter in all_adapters():
            info = adapter.doctor()
            entry = info.to_dict()
            entry["supported_permissions"] = list(adapter.supported_permissions)
            if auth:
                entry["auth"] = probe_auth(adapter.name, info.resolved_path)
            agents.append(entry)
        result = {
            "batonrun_home": str(self.store.home),
            "db_path": str(self.store.db_path),
            "git": {"available": git_path is not None, "path": git_path},
            "agents": agents,
        }
        if permissions:
            result["permissions"] = storage_permissions(self.store.home)
        return result

    def list_sessions(
        self,
        *,
        agent: str | None = None,
        project_dir: str | None = None,
        limit: int = 20,
        on_warning: Callable[[str], None] | None = None,
    ) -> list[SessionInfo]:
        adapters = [get_adapter(agent)] if agent and agent != "all" else all_adapters()
        sessions: list[SessionInfo] = []
        for adapter in adapters:
            try:
                adapter.cache_home = self.store.home
                sessions.extend(adapter.list_sessions(project_dir=project_dir, limit=limit))
            except (OSError, sqlite3.Error) as exc:
                message = f"Cannot list {adapter.name} sessions in {adapter.session_root()}: {exc}"
                if agent and agent != "all":
                    raise RuntimeError(message) from exc
                if on_warning is None:
                    warnings.warn(message, RuntimeWarning, stacklevel=2)
                else:
                    on_warning(message)
        sessions.sort(key=lambda s: s.updated_at or "", reverse=True)
        return sessions[:limit]

    def read_session(
        self,
        session_id: str,
        *,
        agent: str = "auto",
        last_turns: int = 20,
        max_chars: int = 12000,
    ) -> SessionTranscript:
        if not session_id.strip():
            raise ValueError("Empty session ID. Use 'batonrun sessions -C .' to find a session.")
        if agent and agent != "auto":
            adapter = get_adapter(agent)
            try:
                transcript = adapter.read_session(session_id, last_turns=last_turns, max_chars=max_chars)
            except (OSError, sqlite3.Error) as exc:
                raise RuntimeError(f"Cannot read {adapter.name} session '{session_id}': {exc}") from exc
            if transcript is None:
                raise FileNotFoundError(
                    f"Session '{session_id}' not found under {adapter.name} ({adapter.session_root()})"
                )
            return transcript

        matches = []
        failed = []
        for adapter in all_adapters():
            try:
                transcript = adapter.read_session(session_id, last_turns=last_turns, max_chars=max_chars)
            except (OSError, sqlite3.Error) as exc:
                failed.append(f"{adapter.name}: {exc}")
                continue
            if transcript is not None:
                matches.append(transcript)
        exact = [t for t in matches if t.info.session_id == session_id or
                 (t.info.agent == "codex" and t.info.session_id.casefold() == session_id.casefold())]
        candidates = exact or matches
        if len(candidates) > 1:
            names = ", ".join(t.info.agent for t in candidates)
            raise ValueError(f"Session '{session_id}' matches multiple agents ({names}). Specify --agent.")
        if candidates and (exact or not failed):
            return candidates[0]
        if failed:
            raise RuntimeError(f"Cannot identify '{session_id}' across all session stores. "
                               f"Specify --agent. {'; '.join(failed)}")

        raise FileNotFoundError(
            f"Session '{session_id}' not found in any supported CLI session store "
            "(codex, agy, claude, opencode)."
        )

    @staticmethod
    def _remaining(deadline: float | None) -> float:
        if deadline is None:
            return 0
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Total timeout expired before worker dispatch.")
        return remaining

    @contextmanager
    def _locked_task(
        self, task: TaskRecord, deadline: float | None, lock_wait_sec: float | None, *, new: bool = False,
        shared: bool = False,
    ) -> Iterator[tuple[TaskRecord, tuple[int, ...]]]:
        workdir = Path(task.workdir)
        if not workdir.is_dir():
            raise FileNotFoundError(f"Workdir for task {task.task_id} is missing: {workdir}")
        lock_dir = git_repo_root(workdir) or workdir
        wait_sec = 10.0 if lock_wait_sec is None else lock_wait_sec
        if deadline is not None:
            wait_sec = min(wait_sec, self._remaining(deadline))
        until = time.monotonic() + wait_sec
        with ExitStack() as stack:
            locks = self.store.locks_root
            fds = [stack.enter_context(workdir_lock(locks, lock_dir, wait_sec, shared=shared))]
            if shared:
                # The same native session always resolves to its enrolled task.
                # Hold this second lock even before start publishes its session ID.
                remaining = max(0.0, until - time.monotonic())
                fds.append(stack.enter_context(workdir_lock(locks, lock_dir, remaining, task_id=task.task_id)))
            current = task if new else self.store.get_task(task.task_id)
            if current is None:
                raise KeyError(f"Task not found: {task.task_id}")
            if not workdir.is_dir() or Path(current.workdir) != workdir:
                raise RuntimeError(f"Task workdir changed while waiting for the lock: {workdir}")
            yield current, tuple(fds)

    @contextmanager
    def _new_task(
        self, adapter: BaseAdapter, project_dir: Path, title: str, source: str | None,
        use_worktree: bool, branch: str | None, group: str | None,
    ) -> Iterator[tuple[TaskRecord, ManagedWorktree | None]]:
        adapter.require_binary()
        self.store.ensure_initialized()
        tid = self.store.new_task_id()
        checkout = (create_managed_worktree(project_dir, self.store.worktrees_root, tid, branch)
                    if use_worktree else None)
        task = None
        try:
            task = self.store.create_task(
                task_id=tid, title=title, agent=adapter.name, project_dir=str(project_dir),
                workdir=str(checkout.path if checkout else project_dir),
                isolation="worktree" if checkout else "in_place",
                worktree_branch=checkout.branch if checkout else None, source_session_id=source,
                defer_until_dispatch=True, group=group,
            )
            yield task, checkout
        except BaseException:
            # Once a turn has started its worker may already have made changes.
            if checkout and (task is None or task.turns_count == 0):
                discard_unused_worktree(project_dir, checkout)
            raise

    def _new_turn(
        self, task: TaskRecord, action: str, agent: str, prompt: str, session_id: str | None,
    ) -> TurnRecord:
        number = task.turns_count + 1
        log_dir = self.store.turn_log_dir(task.task_id, number)
        stem = f"turn-{number:02d}" + (".check" if action == "check" else "")
        return TurnRecord(
            id=None, task_id=task.task_id, turn_number=number, action=action, agent=agent, prompt=prompt,
            session_id_before=session_id, session_id_after=session_id if action in ("resume", "check") else None,
            fork_mode=None, exit_code=-1, status="running", duration_sec=0.0, summary="",
            command=[], stdout_log=str(log_dir / (stem + ".stdout.log")),
            stderr_log=str(log_dir / (stem + ".stderr.log")), diff_file=None, changed_files=[],
            diff_stat="", created_at=datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        )

    def _guard_unused_enrollment(
        self, task: TaskRecord, old_workdir: str, guards: ExitStack,
    ) -> None:
        old = Path(old_workdir)
        desired = Path(task.workdir)
        remedy = (f"To continue in {old}, use 'batonrun resume {task.task_id}'. "
                  f"For independent work in {desired}, use 'batonrun fork --from {task.active_session_id}' with -C.")
        if not old.is_dir():
            raise RuntimeError(f"Cannot verify the previous workdir of {task.task_id}: {old}. {remedy}")
        old_root = git_repo_root(old) or old
        if old_root != (git_repo_root(desired) or desired):
            try:
                # The destination is already locked. Never deadlock two reciprocal moves.
                guards.enter_context(workdir_lock(self.store.locks_root, old_root, wait_sec=0))
            except RuntimeError as exc:
                raise RuntimeError(f"Previous workdir is busy. Retry after its worker exits. {remedy}") from exc
        current = self.store.get_task(task.task_id)
        if current is None or current.active_session_id != task.active_session_id:
            raise RuntimeError(f"Enrollment {task.task_id} changed. Look up its current native session ID.")
        if current.turns_count or current.workdir != old_workdir:
            raise SessionAlreadyEnrolled(current)
        try:
            has_artifacts = any((self.store.logs_root / task.task_id).iterdir())
        except FileNotFoundError:
            has_artifacts = False
        except OSError as exc:
            raise RuntimeError(f"Cannot inspect earlier work for {task.task_id}. {remedy}") from exc
        if (has_artifacts or current.status != "active" or current.isolation != "in_place"
                or current.source_session_id != current.active_session_id):
            raise RuntimeError(f"Cannot move the existing enrollment {task.task_id}. {remedy}")

    def _execute_turn(
        self,
        *,
        task: TaskRecord,
        adapter: BaseAdapter,
        action: str,
        prompt: str,
        session_id: str | None,
        permission: str,
        model: str | None,
        effort: str | None,
        add_dirs: list[str],
        output_schema: str | None,
        extra_args: list[str],
        deadline: float | None,
        lock_wait_sec: float | None,
        idle_timeout_sec: float,
        phases: PhaseLimits,
        options: ProcessOptions,
        stream_stderr: bool,
        strict_native_fork: bool,
        task_id_file: Path | None = None,
        seed: SeedContext | None = None,
        history_warning: str | None = None,
        reopen: bool = False,
        checkout: ManagedWorktree | None = None,
        enroll: bool = False,
        relocate_from: str | None = None,
        expected_turn: int | None = None,
    ) -> ExecutionReport:
        new = action in ("start", "fork") or enroll or relocate_from is not None
        shared = adapter.name == "codex" and permission == "read-only" and not (extra_args or add_dirs)
        with self._locked_task(task, deadline, lock_wait_sec, new=new, shared=shared) as (task, lock_fds), ExitStack() as guards:
            workdir = Path(task.workdir)
            if relocate_from is not None:
                self._guard_unused_enrollment(task, relocate_from, guards)
            if action == "resume":
                if expected_turn is not None and (task.status != "active" or task.turns_count != expected_turn):
                    raise RuntimeError(f"Task {task.task_id} changed after --latest selection. Check its status first.")
                if task.status == "archived" and not reopen:
                    raise RuntimeError(f"Task {task.task_id} is archived. Use --reopen to resume it.")
                if not task.active_session_id:
                    raise RuntimeError(f"Task {task.task_id} has no verified active_session_id to resume.")
                if session_id is not None and session_id != task.active_session_id:
                    raise RuntimeError(f"Task {task.task_id} no longer verifies native session '{session_id}'.")
                session_id = task.active_session_id
            if action == "resume" and adapter.name == "codex":
                history_warning = self._resume_warning(adapter, task, session_id)
            reservation = self._new_turn(task, action, adapter.name, prompt, session_id)
            reservation.model_settings = ModelSettings(requested_model=model, requested_effort=effort)
            reservation.permission = permission
            if action == "fork":
                reservation.fork_mode = "context_seeded" if seed else "native"
                reservation.seed_source = seed.source if seed else None
                reservation.seed_summary_chars = len(seed.text) if seed else 0
                reservation.seed_summary_truncated = seed.truncated if seed else False
            if history_warning:
                reservation.warnings.append(history_warning)
            with self.store.running_turn(reservation, new_task=task if new else None, relocate_from=relocate_from,
                                         auto_done=options.auto_done) as turn:
                guards.close()  # A committed first turn makes the destination authoritative.
                if stream_stderr:
                    print(display_text(f"Task {task.task_id}, turn {turn.turn_number}, workdir {workdir}"),
                          file=sys.stderr, flush=True)
                prefix = Path(turn.stdout_log).parent / f"turn-{turn.turn_number:02d}"
                last_msg = prefix.with_suffix(".last.md")
                evidence = GitEvidence(evidence_status="not_started")
                with ExitStack() as context:
                    try:
                        if task_id_file is not None:
                            _publish_task_id(task_id_file, task.task_id)
                        req = RunRequest(
                            action="start" if seed else action,
                            workdir=str(workdir), prompt=build_context_seed_prompt(seed.text, prompt) if seed else prompt,
                            session_id=session_id, permission=permission, model=model, effort=effort,
                            add_dirs=[str(Path(d).expanduser().resolve()) for d in add_dirs],
                            output_schema=output_schema, extra_args=extra_args,
                            last_message_file=str(last_msg), is_git_repo=is_git_repo(workdir),
                            strict_native_fork=strict_native_fork,
                        )
                        spec = adapter.build_command(req)
                        turn.command = spec.argv
                        turn.fork_mode = "context_seeded" if seed else spec.fork_mode
                        self._remaining(deadline)
                        before = context.enter_context(capture_snapshot(workdir))
                        self._remaining(deadline)
                    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                        turn.status = "timeout" if isinstance(exc, TimeoutError) else "error"
                        turn.timeout_reason = "total" if turn.status == "timeout" else None
                        turn.exit_code = -124 if turn.status == "timeout" else 1
                        turn.summary = f"Before worker dispatch: {exc}"
                        turn.errors.append(turn.summary)
                        if checkout:
                            try:
                                discard_unused_worktree(Path(task.project_dir), checkout)
                            except (OSError, RuntimeError, subprocess.SubprocessError) as cleanup_err:
                                turn.warnings.append(str(cleanup_err))
                    else:
                        if adapter.name == "codex":
                            context.enter_context(native_reply_file(last_msg))
                        self.store.record_dispatch(turn, reopen=action == "resume" and (reopen or permission != "read-only"))
                        self._run_worker(turn, adapter, workdir, spec.stdin_text, last_msg, deadline,
                                         idle_timeout_sec, stream_stderr, lock_fds, phases, options)
                        try:
                            evidence = collect_evidence(before, workdir, diff_output_path=prefix.with_suffix(".diff"))
                            if not evidence.is_git_repo:
                                evidence.evidence_status = "not_applicable"
                        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                            evidence = GitEvidence(is_git_repo=before.is_git, head_before=before.head,
                                                   evidence_status="unavailable",
                                                   warnings=[f"Could not capture the worker's Git diff: {exc}"])
                turn.git = evidence.receipt()
                turn.changed_files = evidence.changed_files
                turn.diff_file = evidence.diff_file
                turn.diff_stat = evidence.diff_stat
                turn.evidence_status = evidence.evidence_status
                turn.warnings.extend(evidence.warnings)
            updated = self.store.get_task(task.task_id)
            assert updated is not None
            return ExecutionReport(updated, turn, evidence)

    def _run_worker(
        self, turn: TurnRecord, adapter: BaseAdapter, workdir: Path, stdin_text: str | None,
        last_msg: Path, deadline: float | None, idle_timeout_sec: float, stream_stderr: bool, lock_fds: tuple[int, ...],
        phases: PhaseLimits, options: ProcessOptions,
    ) -> None:
        parser = adapter.run_parser(workdir, stdin_text)
        parser.parsed.model_settings = turn.model_settings
        reasoning_limit = phases.reasoning if phases.reasoning is not None else idle_timeout_sec
        if (turn.model_settings.requested_effort or "").lower() in ("xhigh", "max") and 0 < reasoning_limit < 600:
            caution = (f"High effort with {reasoning_limit:g}s reasoning idle limit. For long replies, consider "
                       "--reasoning-idle-timeout 900 or 0 with a total timeout.")
            turn.warnings.append(caution)

        def bind_session(sid: str | None) -> None:
            if not sid or turn.errors:
                return
            if turn.session_id_after is None:
                if turn.action != "fork" or sid != turn.session_id_before:
                    self.store.record_session(turn, sid)
            elif sid != turn.session_id_after:
                self.store.record_session_conflict(turn, sid)

        def observe(line: str) -> bool:
            productive = parser.feed(line)
            bind_session(parser.parsed.session_id)
            return productive

        def publish_model() -> None:
            if turn.session_id_after and turn.session_id_after == parser.parsed.session_id:
                parser.refresh_model()
            if parser.parsed.model_settings != turn.model_settings:
                self.store.record_model_settings(turn, parser.parsed.model_settings)

        try:
            with TurnControl(turn, deadline, parser, grace=phases.grace, max_grace=phases.max_grace,
                             heartbeat_sec=phases.heartbeat, heartbeat_file=options.heartbeat_file,
                             on_publish=publish_model) as control:
                for warning in tuple(turn.warnings):
                    control.warn(warning)
                result = run_process(turn.command, cwd=workdir, stdin_text=stdin_text,
                                     stdout_log=Path(turn.stdout_log), stderr_log=Path(turn.stderr_log),
                                     timeout_sec=self._remaining(deadline), idle_timeout_sec=idle_timeout_sec,
                                     control=control, options=options, tool_idle_sec=phases.tool, reasoning_idle_sec=phases.reasoning,
                                     stream_stderr=stream_stderr, on_stdout_line=observe, pass_fds=lock_fds,
                                     on_stderr_line=parser.stderr_line if adapter.name == "codex" else None)
        except TimeoutError as exc:
            turn.status, turn.exit_code, turn.timeout_reason = "timeout", -124, "total"
            turn.summary = f"[TIMED OUT] {exc}"
            turn.errors.append(turn.summary)
            return
        except OSError as exc:
            turn.status, turn.exit_code = "error", 1
            turn.summary = f"Worker launch failed: {exc}"
            turn.errors.append(turn.summary)
            return

        parsed = parser.finish(result.stdout, result.stderr, last_message_file=last_msg if last_msg.is_file() else None,
                               stdout_log=Path(turn.stdout_log), stderr_log=Path(turn.stderr_log))
        bind_session(parsed.session_id)
        if turn.session_id_after and turn.session_id_after == parsed.session_id:
            parser.refresh_model(final=True)
        turn.model_settings = parsed.model_settings
        parser.classify_exit(result.exit_code == 0 and not result.timed_out and not turn.errors)
        turn.exit_code, turn.duration_sec = result.exit_code, result.duration_sec
        turn.usage = parsed.usage
        turn.tools_completed = parser.tools_completed
        turn.reconnect_count = parser.reconnect_count
        turn.result_reason = parser.result_reason
        if (isinstance(parser, CodexOutput) and turn.permission == "write"
                and (parser.loopback_denied or loopback_error(result.stderr) or loopback_error(parsed.final_message))):
            turn.warnings.append(f"Codex write may restrict localhost listeners. Review the test, then run "
                                 f"batonrun check {turn.task_id} -- COMMAND where binding is allowed.")
        turn.warnings.extend(parsed.warnings)
        if re.search(r"sandbox:/+", parsed.final_message, re.I):
            turn.warnings.append("Worker reply contains a sandbox: link. Request a verified absolute local path.")
        turn.errors.extend(parsed.errors)
        if turn.action == "fork" and not turn.session_id_after:
            turn.errors.append("Fork did not return a distinct child session ID; this task cannot be resumed.")
        if turn.action == "start" and not turn.session_id_after and result.exit_code == 0:
            turn.errors.append("Worker did not return a session ID; this task cannot be resumed.")

        if result.timed_out:
            turn.status = "timeout"
            turn.timeout_reason = result.timeout_reason or "total"
            turn.errors.append(f"Worker reached its {turn.timeout_reason} timeout.")
            turn.summary = f"[TIMED OUT] {turn.errors[-1]}"
            if parser.last_activity:
                turn.summary += f" Last activity: {parser.last_activity}"
            if parser.final_reply_seen and parsed.final_message:
                turn.summary += f"\nFinal reply:\n{parsed.final_message}"
        else:
            # A broken native stream can leave only our generic EOF error in stdout
            # while the provider writes its actual routing diagnostic to stderr.
            if (result.exit_code and turn.errors and not parser.final_reply_seen
                    and all(e.startswith("Codex stream ended") or e.startswith("Fork did not return")
                            or e.startswith("Reconnecting...") for e in turn.errors)):
                diagnostic = _transport_error(result.stderr[-8192:])
                if diagnostic:
                    turn.errors.insert(0, f"Worker transport error: {diagnostic}")
                    turn.result_reason = "transport_error"
            if result.exit_code and not turn.errors:
                tail = "\n".join(result.stderr.strip().splitlines()[-8:])
                turn.errors.append(f"CLI exited with code {result.exit_code}" + (f": {tail}" if tail else ""))
            turn.status = "error" if turn.errors or result.exit_code else "ok"
            if turn.status == "ok" and adapter.name in ("agy", "codex") and not parsed.final_message.strip():
                turn.status = turn.result_reason = "no_reply"
            if turn.errors and not parser.final_reply_seen:
                turn.summary = f"[ERROR] {turn.errors[0]}"
            else:
                turn.summary = parsed.final_message or (f"[ERROR] {turn.errors[0]}" if turn.errors else "")
        if turn.status == "timeout":
            turn.result_reason = turn.timeout_reason
        if (parsed.final_message and (turn.status == "ok" or parser.final_reply_seen)
                and (not last_msg.is_file() or last_msg.stat().st_size == 0)):
            with open(last_msg, "w", encoding="utf-8", errors="backslashreplace", opener=private_opener) as reply:
                reply.write(parsed.final_message + "\n")

    def start_task(
        self,
        *,
        agent: str,
        project_dir: str,
        prompt: str,
        title: str | None = None,
        permission: str = "write",
        model: str | None = None,
        effort: str | None = None,
        add_dirs: list[str] | None = None,
        output_schema: str | None = None,
        extra_args: list[str] | None = None,
        group: str | None = None,
        use_worktree: bool = False,
        worktree_branch: str | None = None,
        timeout_sec: float = 1800,
        lock_wait_sec: float | None = None,
        idle_timeout_sec: float = 0,
        tool_idle_timeout_sec: float | None = None,
        reasoning_idle_timeout_sec: float | None = None,
        grace_on_active_sec: float = 0,
        max_grace_sec: float | None = None,
        heartbeat_sec: float = 0,
        options: ProcessOptions = ProcessOptions(),
        stream_stderr: bool = False,
        task_id_file: Path | None = None,
    ) -> ExecutionReport:
        phases = PhaseLimits(tool_idle_timeout_sec, reasoning_idle_timeout_sec, grace_on_active_sec,
                             max_grace_sec, heartbeat_sec)
        deadline = phases.deadline(timeout_sec, lock_wait_sec, idle_timeout_sec)
        adapter = get_adapter(agent)
        adapter.validate_permission(permission)
        proj_path = Path(project_dir).expanduser().resolve()
        if not proj_path.is_dir():
            raise FileNotFoundError(f"Project directory does not exist: {proj_path}")

        name = title or _default_title(prompt, f"{adapter.name} task")
        with self._new_task(adapter, proj_path, name, None,
                            use_worktree, worktree_branch, group) as (task, checkout):
            return self._execute_turn(
                task=task, adapter=adapter, action="start", prompt=prompt,
                session_id=None, permission=permission, model=model, effort=effort,
                add_dirs=add_dirs or [], output_schema=output_schema, extra_args=extra_args or [],
                deadline=deadline, lock_wait_sec=lock_wait_sec, idle_timeout_sec=idle_timeout_sec, phases=phases, options=options,
                stream_stderr=stream_stderr, checkout=checkout,
                strict_native_fork=False, task_id_file=task_id_file,
            )

    def fork_task(
        self,
        *,
        agent: str,
        project_dir: str,
        source_session_id: str,
        prompt: str,
        title: str | None = None,
        permission: str = "write",
        model: str | None = None,
        effort: str | None = None,
        add_dirs: list[str] | None = None,
        output_schema: str | None = None,
        extra_args: list[str] | None = None,
        group: str | None = None,
        use_worktree: bool = False,
        worktree_branch: str | None = None,
        timeout_sec: float = 1800,
        lock_wait_sec: float | None = None,
        idle_timeout_sec: float = 0,
        tool_idle_timeout_sec: float | None = None,
        reasoning_idle_timeout_sec: float | None = None,
        grace_on_active_sec: float = 0,
        max_grace_sec: float | None = None,
        heartbeat_sec: float = 0,
        options: ProcessOptions = ProcessOptions(),
        stream_stderr: bool = False,
        strict_native_fork: bool = False,
        seed_max_chars: int | None = None,
        seed_summary: str | None = None,
        auto_seed: bool = False,
        task_id_file: Path | None = None,
    ) -> ExecutionReport:
        if not source_session_id.strip():
            raise ValueError("Empty --from session ID. Use 'batonrun sessions -C .' to find a session.")
        phases = PhaseLimits(tool_idle_timeout_sec, reasoning_idle_timeout_sec, grace_on_active_sec,
                             max_grace_sec, heartbeat_sec)
        deadline = phases.deadline(timeout_sec, lock_wait_sec, idle_timeout_sec)
        adapter = get_adapter(agent)
        adapter.validate_permission(permission)
        proj_path = Path(project_dir).expanduser().resolve()
        if not proj_path.is_dir():
            raise FileNotFoundError(f"Project directory does not exist: {proj_path}")

        seed: SeedContext | None = None
        history_warning = None
        auto_report = None
        if seed_max_chars is None:
            seed_max_chars = MANUAL_SEED_CHARS if seed_summary is not None else AUTO_SEED_CHARS
        if auto_seed:
            if seed_summary is not None or strict_native_fork:
                raise ValueError("--auto-seed is mutually exclusive with --seed-summary and --strict-native-fork.")
            if seed_max_chars <= 0:
                raise ValueError("--auto-seed requires a positive --seed-max-chars budget.")
            source_session_id = adapter.resolve_session_id(source_session_id)
            auto_report, source_session_id, history_warning, report_clipped = self._auto_report(
                adapter, source_session_id, seed_max_chars)
        elif seed_summary is not None:
            if strict_native_fork:
                raise ValueError("--seed-summary and --strict-native-fork select different fork modes.")
            if not seed_summary.strip():
                raise ValueError("The supplied seed summary is empty.")
            if seed_max_chars > 0 and len(seed_summary) > seed_max_chars:
                raise ValueError(f"Summary exceeds --seed-max-chars {seed_max_chars}. "
                                 "Increase the limit to pass the entire summary.")
            source_session_id = adapter.resolve_session_id(source_session_id)
        elif adapter.supports_native_fork:
            source_session_id = adapter.resolve_session_id(source_session_id)
            history_warning = self._fork_warning(adapter, source_session_id)
        else:
            if strict_native_fork:
                raise NotImplementedError(
                    f"Agent '{adapter.name}' does not support native headless fork."
                )
            transcript = adapter.read_session(
                source_session_id, last_turns=20, max_chars=seed_max_chars
            )
            if transcript is None:
                raise FileNotFoundError(
                    f"Cannot perform context-seeded fork for '{adapter.name}': "
                    f"session '{source_session_id}' not found under {adapter.session_root()}"
                )
            if transcript.info.extra.get("history_source") == "unverified_branch":
                raise ValueError("Cannot verify the active agy branch for an automatic fork. "
                                 "Supply a reviewed summary with --seed-summary FILE.")
            history_warning = transcript.info.extra.get("history_warning")
            source_session_id = transcript.info.session_id
            seed = SeedContext("transcript", format_transcript_markdown(transcript), transcript.truncated)

        name = title or _default_title(prompt, f"fork {source_session_id[:8]}")
        with self._new_task(adapter, proj_path, name, source_session_id,
                            use_worktree, worktree_branch, group) as (task, checkout):
            if auto_report is not None:
                # Reserve room for the worker reply even with a small total budget.
                log = subprocess.run(["git", "log", "-3", "--format=%H %s"], cwd=task.workdir,
                                     capture_output=True, text=True, errors="replace", timeout=5) if shutil.which("git") else None
                context = (f"Source: {adapter.name} {source_session_id}\nTarget workdir: {task.workdir}\n"
                           + ("Target Git log (HEAD first):\n" + log.stdout[:1200] if log and log.returncode == 0 else ""))
                context = context.rstrip() + "\n\n"
                prefix = context[:seed_max_chars - min(len(auto_report), (seed_max_chars + 1) // 2)]
                digest = prefix + auto_report[:seed_max_chars - len(prefix)]
                clipped = (report_clipped or len(digest) < len(context) + len(auto_report)
                           or bool(log and log.returncode == 0 and len(log.stdout) > 1200))
                seed = SeedContext("auto", digest, clipped)
            elif seed_summary is not None:
                # An existing worktree branch may start at a different commit than the project.
                digest = (f"Leader-provided summary of {adapter.name} session {source_session_id}\n"
                          f"Target project: {proj_path}\nTarget workdir: {task.workdir}\n")
                head = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=task.workdir,
                                      capture_output=True, text=True, timeout=5)
                if head.returncode == 0:
                    digest += f"Target Git HEAD: {head.stdout.strip()}\n"
                seed = SeedContext("manual", digest + "\n" + seed_summary.strip() + "\n", False)
            return self._execute_turn(
                task=task, adapter=adapter, action="fork", prompt=prompt,
                session_id=source_session_id, permission=permission, model=model, effort=effort,
                add_dirs=add_dirs or [], output_schema=output_schema, extra_args=extra_args or [],
                deadline=deadline, lock_wait_sec=lock_wait_sec, idle_timeout_sec=idle_timeout_sec, phases=phases, options=options,
                stream_stderr=stream_stderr, checkout=checkout,
                strict_native_fork=strict_native_fork, seed=seed,
                history_warning=history_warning, task_id_file=task_id_file,
            )

    @staticmethod
    def _verified_report(turn: TurnRecord | None, sid: str) -> bool:
        return bool(turn and turn.status == "ok" and turn.session_id_after == sid and turn.summary.strip())

    def _auto_report(self, adapter: BaseAdapter, sid: str, budget: int) -> tuple[str, str, str | None, bool]:
        task, count = self.store.source_history(adapter.name, sid)
        if task and count:
            latest = self.store.get_turn(task.task_id, worker_only=True)
            if latest is None or not self._verified_report(latest, sid):
                raise ValueError("The latest tracked worker turn has no verified successful handoff. "
                                 "Inspect its evidence and use --seed-summary FILE.")
            if adapter.name != "agy":
                files = "\n".join(latest.changed_files[:12])
                report = latest.summary.strip() + ("\n\nChanged files:\n" + files if files else "")
                return report, sid, None, len(latest.changed_files) > 12
        # agy's native active branch can change when the user rewinds the TUI.
        transcript = adapter.read_session(sid, last_turns=1, max_chars=budget)
        if transcript is None:
            raise FileNotFoundError(f"Cannot auto-seed from unknown {adapter.name} session '{sid}'.")
        if transcript.info.extra.get("history_source") == "unverified_branch":
            raise ValueError("Cannot verify the active agy branch. Use --seed-summary FILE.")
        if not transcript.messages or transcript.messages[-1].role != "assistant":
            raise ValueError("No final worker reply at the end of the source session. Use --seed-summary FILE.")
        return (transcript.messages[-1].text, transcript.info.session_id,
                transcript.info.extra.get("history_warning"), transcript.truncated)

    def _resume_warning(self, adapter: BaseAdapter, task: TaskRecord, sid: str) -> str | None:
        # Log size is a hint, not a token count. Prefer actual evidence of a stalled turn.
        previous = self.store.get_turn(task.task_id, worker_only=True) if task.turns_count else None
        stalled = previous and activity_fields(previous).get("stalled_reconnect_loop")
        budget = 2560 * 1024
        try:
            # A zero read budget gets the size from fstat without decoding a rollout.
            size, _ = adapter.history_size(sid, 0, 1)
        except (OSError, sqlite3.Error, ValueError):
            size = 0
        if not stalled and size <= budget:
            return None
        reason = "Previous reconnect loop" if stalled else f"Large resume log ({size:,} bytes)"
        seed = "--auto-seed" if self._verified_report(previous, sid) else "--seed-summary FILE"
        return f"{reason}. If progress stalls, split into smaller start tasks or fork with {seed}."

    def _fork_warning(self, adapter: BaseAdapter, sid: str) -> str | None:
        source, turns = self.store.source_history(adapter.name, sid)
        size = 0
        if turns <= 3:
            try:
                size, native_turns = adapter.history_size(sid, 256 * 1024, 4)
                turns = max(turns, native_turns)
            except (OSError, sqlite3.Error, ValueError):
                pass  # Optional size diagnostics cannot prevent a native fork.
        if size > 256 * 1024 or turns > 3:
            reason = f"{size:,} bytes" if size > 256 * 1024 else f"at least {turns} worker/user turns"
            seed = "--auto-seed or --seed-summary FILE"
            if source and source.turns_count:
                previous = self.store.get_turn(source.task_id, worker_only=True)
                if not self._verified_report(previous, sid):
                    seed = "--seed-summary FILE"
            return (f"Large fork source ({reason}). Native fork inherits its history. "
                    f"Use {seed} for a smaller independent session.")
        return None

    def resume_task(
        self,
        target: str,
        *,
        prompt: str,
        agent: str | None = None,
        project_dir: str | None = None,
        title: str | None = None,
        permission: str = "write",
        model: str | None = None,
        effort: str | None = None,
        add_dirs: list[str] | None = None,
        output_schema: str | None = None,
        extra_args: list[str] | None = None,
        timeout_sec: float = 1800,
        lock_wait_sec: float | None = None,
        idle_timeout_sec: float = 0,
        tool_idle_timeout_sec: float | None = None,
        reasoning_idle_timeout_sec: float | None = None,
        grace_on_active_sec: float = 0,
        max_grace_sec: float | None = None,
        heartbeat_sec: float = 0,
        options: ProcessOptions = ProcessOptions(),
        reopen: bool = False,
        stream_stderr: bool = False,
        expected_turn: int | None = None,
    ) -> ExecutionReport:
        phases = PhaseLimits(tool_idle_timeout_sec, reasoning_idle_timeout_sec, grace_on_active_sec,
                             max_grace_sec, heartbeat_sec)
        deadline = phases.deadline(timeout_sec, lock_wait_sec, idle_timeout_sec)
        agent = get_adapter(agent).name if agent else None
        task = self.store.get_task(target)
        if task is None and (expected_turn is not None or re.fullmatch(r"t_[0-9a-fA-F]{0,8}", target)):
            raise ValueError(f"Unknown task ID '{target}'. Use 'batonrun list --all' to check the ID.")
        requested_sid = None
        if task is None:
            requested_sid = target
            task = self.store.find_task_by_active_session(target, agent)
        enroll = False
        if task is None:
            task, requested_sid, enroll = self._prepare_enrollment(target, agent, project_dir, title, prompt, permission)
        if agent and agent != task.agent:
            raise ValueError(f"Task {task.task_id} belongs to {task.agent}, not {agent}.")
        adapter = get_adapter(task.agent)
        adapter.validate_permission(permission)
        while True:
            relocate_from = None
            if (requested_sid and project_dir and not enroll and task.turns_count == 0
                    and task.isolation == "in_place" and task.source_session_id == task.active_session_id):
                desired = str(Path(project_dir).expanduser().resolve())
                if desired != task.workdir:
                    relocate_from = task.workdir
                    task = replace(task, project_dir=desired, workdir=desired)
            try:
                return self._execute_turn(
                    task=task, adapter=adapter, action="resume", prompt=prompt, session_id=requested_sid,
                    permission=permission, model=model, effort=effort, add_dirs=add_dirs or [],
                    output_schema=output_schema, extra_args=extra_args or [], deadline=deadline,
                    lock_wait_sec=lock_wait_sec, idle_timeout_sec=idle_timeout_sec, phases=phases, options=options, reopen=reopen,
                    stream_stderr=stream_stderr, strict_native_fork=False, enroll=enroll, relocate_from=relocate_from,
                    expected_turn=expected_turn,
                )
            except SessionAlreadyEnrolled as winner:
                # The provisional workdir lock has been released. Only first-time
                # enrollment can raise this; the second pass uses the persisted task.
                task, enroll = winner.task, False

    def _prepare_enrollment(
        self, target: str, agent: str | None, project_dir: str | None, title: str | None,
        prompt: str, permission: str,
    ) -> tuple[TaskRecord, str, bool]:
        # Prepare a proposal; only successful reservation of turn 1 publishes it.
        detected_cwd: str | None = None
        detected_agent = agent
        if not detected_agent or not project_dir:
            try:
                transcript = self.read_session(target, agent=detected_agent or "auto", last_turns=1)
                detected_agent = detected_agent or transcript.info.agent
                detected_cwd = transcript.info.cwd
            except FileNotFoundError:
                pass

        if not detected_agent:
            raise ValueError(
                f"'{target}' is not a known batonrun task ID and its CLI could not be auto-detected. "
                "Specify --agent (codex|agy|claude|opencode) and --project <dir>."
            )
        adapter = get_adapter(detected_agent)
        target = adapter.resolve_session_id(target)
        # A unique native prefix can name an existing task or a leased worktree.
        # Its registered directory is authoritative even when the caller supplied a stale -C.
        known = self.store.find_task_by_active_session(target, adapter.name)
        if known is not None:
            return known, target, False

        resolved_proj = project_dir or detected_cwd
        if not resolved_proj:
            raise ValueError(
                f"Cannot infer project directory for external session '{target}'. Specify --project <dir>."
            )
        proj_path = Path(resolved_proj).expanduser().resolve()
        if not proj_path.is_dir():
            raise FileNotFoundError(f"Project directory does not exist: {proj_path}")

        adapter.validate_permission(permission)
        adapter.require_binary()
        candidate = self.store.create_task(
            title=title or _default_title(prompt, f"resume {target[:8]}"),
            agent=adapter.name,
            project_dir=str(proj_path),
            workdir=str(proj_path),
            isolation="in_place",
            source_session_id=target,
            active_session_id=target,
            defer_until_dispatch=True,
        )
        return candidate, target, True

    def run_check(
        self, task_id: str, command: list[str], *, timeout_sec: float = 600,
        lock_wait_sec: float | None = None, idle_timeout_sec: float = 0, stream_stderr: bool = False,
        tool_idle_timeout_sec: float | None = None, repeat: bool = False,
        options: ProcessOptions = ProcessOptions(), heartbeat_sec: float = 0,
    ) -> TurnRecord:
        deadline = PhaseLimits(tool=tool_idle_timeout_sec, heartbeat=heartbeat_sec).deadline(
            timeout_sec, lock_wait_sec, idle_timeout_sec)
        if repeat and command:
            raise ValueError("Use --repeat alone or provide a new check command after '--'.")
        if not repeat and (not command or not command[0]):
            raise ValueError("Provide a check command after '--' or use --repeat to rerun the last check.")
        task = self.store.get_task(task_id)
        if task is None:
            raise KeyError(f"Task not found: {task_id}")
        previous_turn = task.turns_count
        with self._locked_task(task, deadline, lock_wait_sec) as (task, lock_fds):
            if repeat:
                if previous_turn != task.turns_count:
                    raise RuntimeError(f"Task {task.task_id} changed while waiting. Inspect it before repeating a check.")
                # Replay the original argument vector without reparsing the displayed command.
                command = self.store.last_check(task.task_id).command
                if not (isinstance(command, list) and command and command[0] and all(isinstance(s, str) for s in command)):
                    raise ValueError(f"Invalid saved command for {task.task_id}. Provide a new check command.")
            pending = self._new_turn(task, "check", "check", shlex.join(command), task.active_session_id)
            pending.command = command
            with self.store.running_turn(pending, auto_done=options.auto_done) as turn:
                if stream_stderr:
                    print(display_text(f"Task {task.task_id}, turn {turn.turn_number}, workdir {task.workdir}"),
                          file=sys.stderr, flush=True)
                turn.evidence_status = "not_applicable"
                try:
                    with TurnControl(turn, deadline, heartbeat_sec=heartbeat_sec,
                                     heartbeat_file=options.heartbeat_file) as control:
                        result = run_process(
                            command, cwd=Path(task.workdir), stdout_log=Path(turn.stdout_log),
                            stderr_log=Path(turn.stderr_log), timeout_sec=self._remaining(deadline),
                            control=control, options=options, tool_idle_sec=tool_idle_timeout_sec,
                            idle_timeout_sec=idle_timeout_sec, pass_fds=lock_fds, stream_stderr=stream_stderr,
                        )
                except TimeoutError as exc:
                    turn.status, turn.exit_code, turn.timeout_reason = "timeout", -124, "total"
                    turn.summary = f"[TIMED OUT] {exc}"
                    turn.errors.append(turn.summary)
                except OSError as exc:
                    turn.status, turn.exit_code = "error", 1
                    turn.summary = f"Check command failed: {exc}"
                    turn.errors.append(turn.summary)
                else:
                    combined = (result.stdout.strip() + "\n" + result.stderr.strip()).strip()
                    turn.summary = "\n".join(combined.splitlines()[-40:]) or "(no output)"
                    turn.exit_code, turn.duration_sec = result.exit_code, result.duration_sec
                    if result.timed_out:
                        turn.status, turn.timeout_reason = "timeout", result.timeout_reason or "total"
                        turn.errors.append(f"Check command reached its {turn.timeout_reason} timeout.")
                        turn.summary = f"[TIMED OUT] {turn.errors[0]}\n{turn.summary}"
                    elif result.exit_code:
                        turn.status = "error"
                        turn.errors.append(f"Check command exited with code {result.exit_code}")
                    else:
                        turn.status = "ok"
                return turn

    def dirty_check(self, task: TaskListItem) -> dict[str, Any]:
        snapshot = inspect_worktree(Path(task.workdir))
        snapshot["observed_at"] = datetime.now(timezone.utc).isoformat()
        if task.last_worker_turn_number is not None:
            fields = self.progress(task.task_id, task.last_worker_turn_number)
            snapshot.update(worker_turn=task.last_worker_turn_number, last_agent_message=fields.get("last_agent_message"),
                            last_agent_message_at=fields.get("last_agent_message_at"))
        return snapshot

    def progress(self, task_id: str, number: int | None = None) -> dict[str, Any]:
        return self._progress(*self.store.current_turn(task_id, number))

    def watch(self, task_id: str, interval: float, number: int | None = None) -> Iterator[dict[str, Any]]:
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError("--interval must be positive and finite.")
        task, turn = self.store.current_turn(task_id, number)
        alerts = DeadlineAlerts()
        next_report = time.monotonic() + interval
        fields = progress_fields(turn, alerts)
        yield self._progress(task, turn, fields)
        stalled = fields.get("stalled_reconnect_loop", False)
        while turn and turn.status == "running":
            # Pin this turn. Between reports only read metadata and the small live sidecars.
            remaining = min((v for v in (fields["remaining_sec"], fields["idle_remaining_sec"])
                             if v is not None), default=60)
            poll = max(0.05, min(1.0, remaining / 8)) if fields["phase"] else 0.1
            time.sleep(min(poll, max(0.0, next_report - time.monotonic())))
            task, turn = self.store.current_turn(task.task_id, turn.turn_number)
            now = time.monotonic()
            fields = progress_fields(turn, alerts)
            alert = fields.get("stalled_reconnect_loop", False) and not stalled
            stalled = fields.get("stalled_reconnect_loop", False)
            if turn.status != "running" or now >= next_report or fields["timeout_alert"] or alert:
                if now >= next_report:
                    next_report = now + interval
                yield self._progress(task, turn, fields)

    @staticmethod
    def _progress(task: TaskRecord, turn: TurnInfo | None,
                  fields: dict[str, Any] | None = None) -> dict[str, Any]:
        from batonrun.adapters.base import read_progress
        elapsed = turn.duration_sec if turn else 0.0
        if turn and turn.status == "running":
            started = datetime.fromisoformat(turn.created_at.replace("Z", "+00:00")).timestamp()
            elapsed = round(max(0.0, time.time() - started), 2)
        # Older releases wrote created_at after completion, with no start timestamp.
        started_at = turn.created_at if turn and (turn.status == "running" or turn.evidence_status != "unknown") else None
        if fields is None:
            fields = progress_fields(turn)
        if "events_seen" not in fields or (turn and turn.agent == "check"):
            fields.update(read_progress(turn.agent if turn else task.agent, turn.stdout_log if turn else None,
                                        turn.stderr_log if turn else None))
            if not turn or turn.status != "running":
                fields["current_tool"] = None
        else:
            if any(k not in fields for k in ("last_agent_message", "recent_agent_messages", "tool_counts_by_type")):
                replay = read_progress(turn.agent, turn.stdout_log)
                if "tool_counts_by_type" not in fields:
                    fields["tool_counts_partial"] = replay["tool_counts_partial"] or replay["tools_completed"] != fields["tools_completed"]
                for key in ("last_agent_message", "last_agent_message_at", "recent_activities",
                            "recent_agent_messages", "tool_counts_by_type"):
                    fields.setdefault(key, replay[key])
            if not fields["last_activity"] and turn.stderr_log:
                stderr = read_progress("check", None, turn.stderr_log)
                if stderr["last_activity"]:
                    fields["last_activity"] = stderr["last_activity"]
                    fields["last_activity_at"] = stderr["last_activity_at"]
        fields["last_activity"] = activity_preview(fields["last_activity"])
        if turn and turn.status == "interrupted" and turn.agent != "check":
            # SIGKILL may have landed between a flushed event and the next progress snapshot.
            replay = read_progress(turn.agent, turn.stdout_log)
            if replay["last_agent_message"] and replay["last_agent_message"] != fields["last_agent_message"]:
                fields.update(last_agent_message=replay["last_agent_message"], last_agent_message_at=None,
                              recent_agent_messages=replay["recent_agent_messages"])
        return {
            "task_id": task.task_id, "task_status": task.status, "group": task.group, "active_session_id": task.active_session_id,
            "agent": task.agent, "action": turn.action if turn else None,
            "turn_number": turn.turn_number if turn else None, "status": turn.status if turn else "not_started",
            "started_at": started_at, "elapsed_sec": elapsed,
            "stdout_log": turn.stdout_log if turn else None, "stderr_log": turn.stderr_log if turn else None,
            "timeout_reason": turn.timeout_reason if turn else None,
            "result_reason": turn.result_reason if turn else None,
            "permission": turn.permission if turn else None, "fork_mode": turn.fork_mode if turn else None,
            "seed_source": turn.seed_source if turn else None,
            "seed_summary_chars": turn.seed_summary_chars if turn else None,
            "seed_summary_truncated": turn.seed_summary_truncated if turn else None,
            **asdict(turn.model_settings if turn else ModelSettings()),
            **fields,
        }

    def extend(self, target: str, add: float | None = None, number: int | None = None, *,
               tool_idle: float | None = None, reasoning_idle: float | None = None) -> dict[str, Any]:
        task, turn = self.store.current_turn(target)
        if turn is None or (number is not None and number != turn.turn_number):
            raise ValueError(f"No matching current turn for task {task.task_id}. Check progress first.")
        owner = self.store.locks_root / f"{task.task_id}-{turn.turn_number}.owner"
        return extend_turn(turn, add, owner, tool_idle=tool_idle, reasoning_idle=reasoning_idle)

    def last_reply(self, target: str, number: int | None) -> dict[str, Any]:
        task = self.store.get_task(target)
        if task is None:
            raise KeyError(f"Task not found: {target}")
        turn = self.store.get_turn(task.task_id, number, worker_only=True)
        if turn is None:
            raise ValueError(f"No matching worker turn in task {task.task_id}.")
        report, path = None, turn.reply_path()
        if turn.action != "check" and turn.status not in ("running", "no_reply", "interrupted"):
            if path:
                report = path.read_text(encoding="utf-8", errors="replace")
            if not (report or "").strip() and turn.status == "ok" and turn.summary.strip():
                path = None
                report = turn.summary
        return dict(task_id=task.task_id, turn_number=turn.turn_number, action=turn.action, status=turn.status,
                    session_id=turn.session_id_after, last_md=str(path) if path else None,
                    report=report if report and report.strip() else None, warnings=turn.warnings)

    def cleanup_worktree(self, task_id: str, *, force: bool = False) -> TaskRecord:
        task = self.store.get_task(task_id)
        if task is None:
            raise KeyError(f"Task not found: {task_id}")
        if task.isolation != "worktree":
            raise RuntimeError(f"Task {task.task_id} is not using a managed worktree (isolation={task.isolation})")
        if task.status == "archived" and not Path(task.workdir).exists():
            return task
        with self._locked_task(task, None, 10.0) as (task, _):
            remove_worktree(Path(task.project_dir), Path(task.workdir), force=force)
            return self.store.update_task(task.task_id, status="archived",
                                          append_note=f"Removed managed worktree {task.workdir}")
