"""Command-line interface for batonrun."""
from __future__ import annotations

import argparse
import json
import math
import shlex
import shutil
import sqlite3
import sys
import time
from dataclasses import asdict
from importlib.resources import files
from pathlib import Path
from typing import Any, TextIO

from batonrun import __version__
from batonrun.adapters import SUPPORTED_AGENTS, canonical_agent
from batonrun.adapters.base import BinaryNotFoundError, format_transcript_markdown
from batonrun.models import (MANUAL_SEED_CHARS, PERMISSION_MODES, TASK_STATUSES, WORKFLOW_STATES,
                             TaskRecord, TurnRecord, display_text)
from batonrun.control import activity_fields
from batonrun.runner import ProcessOptions, cpu_list
from batonrun.service import BatonrunService, ExecutionReport, recovery_advice, turn_details
from batonrun.state import StateStore
from batonrun.task_view import TaskSelectionError, overview, select_task, status_line


def _read_prompt(prompt: str | None, prompt_file: str | None) -> str:
    if prompt is not None and prompt_file is not None:
        raise ValueError("Specify either --prompt or --prompt-file, not both.")
    if prompt_file is not None:
        if prompt_file == "-":
            text = sys.stdin.read()
        else:
            text = Path(prompt_file).expanduser().read_text(encoding="utf-8")
    elif prompt == "-":
        text = sys.stdin.read()
    elif prompt is not None:
        text = prompt
    elif not sys.stdin.isatty():
        text = sys.stdin.read()
    else:
        raise ValueError("Missing prompt. Provide --prompt, --prompt-file, or pipe via stdin.")

    text = text.strip()
    if not text:
        raise ValueError("Empty prompt. Use -m 'task description', -f FILE, or pipe text via stdin.")
    return text


def _print_text(text: str, *, file: TextIO | None = None, end: str = "\n") -> None:
    print(display_text(text), file=file, end=end)


def _read_seed_summaries(paths: list[Path], budget: int | None) -> str | None:
    if not paths:
        return None
    limit = MANUAL_SEED_CHARS if budget is None else budget
    parts = []
    length = 0
    for path in paths:
        heading = f"## {path.name}\n\n" if len(paths) > 1 else ""
        length += len(heading) + (2 if parts else 0)
        with path.open(encoding="utf-8") as stream:
            body = stream.read(max(0, limit - length) + 1) if limit > 0 else stream.read()
        length += len(body)
        if limit > 0 and length > limit:
            raise ValueError(f"Summary exceeds --seed-max-chars {limit} at {path}. Increase the combined budget.")
        if not body.strip():
            raise ValueError(f"Empty seed summary: {path}")
        parts.append(heading + body)
    return "\n\n".join(parts)


def _print_json(data: Any, *, compact: bool = False) -> None:
    options = {"separators": (",", ":")} if compact else {"indent": 2}
    _print_text(json.dumps(data, ensure_ascii=False, **options))


def _preview(text: str, limit: int, *, tail: bool = False) -> str:
    if len(text) <= limit:
        return text
    if limit <= 1:
        return "…"[:limit]
    return "…" + text[-(limit - 1):] if tail else text[:limit - 1] + "…"


def _print_model_settings(values: dict[str, Any], indent: str = "") -> None:
    for field in ("model", "effort"):
        requested = values.get("requested_" + field)
        effective = values.get("effective_" + field)
        if requested is not None or effective is not None:
            source = values.get("effective_" + field + "_source")
            detail = f"{effective} ({source})" if effective is not None else "unreported"
            _print_text(f"{indent}{field}: {detail}" + (f", requested {requested}" if requested else ""))


def _compact_turn(task: TaskRecord, turn: TurnRecord | None, summary_chars: int = 420) -> dict[str, Any]:
    data = {"task_id": task.task_id, "task_status": task.status, "agent": task.agent,
            "project_dir": task.project_dir, "workdir": task.workdir, "isolation": task.isolation,
            "worktree_branch": task.worktree_branch, "group": task.group,
            "active_session_id": task.active_session_id, "turn_number": None}
    if turn is not None:
        path = turn.reply_path()
        data.update(activity_fields(turn))
        if turn.action != "check":
            data.update(asdict(turn.git))
            if turn.git.commits_created is not None:
                data["commits_created"] = turn.git.commits_created[:5]
                data["commits_omitted"] = max(0, (turn.git.commit_count or 0) - len(data["commits_created"]))
            data.update(reconnect_count=turn.reconnect_count, tools_completed=turn.tools_completed,
                        result_reason=turn.result_reason)
        data.update(turn_number=turn.turn_number, action=turn.action, session_id=turn.session_id_after,
                    status=turn.status, exit_code=None if turn.status == "running" else turn.exit_code,
                    duration_sec=turn.duration_sec, timeout_reason=turn.timeout_reason,
                    summary=_preview(turn.summary, summary_chars, tail=turn.action == "check"),
                    summary_chars=len(turn.summary), summary_truncated=len(turn.summary) > summary_chars,
                    changed_count=len(turn.changed_files),
                    evidence_status=turn.evidence_status, diff_file=turn.diff_file, stdout_log=turn.stdout_log,
                    stderr_log=turn.stderr_log, last_md=str(path) if path else None, **asdict(turn.model_settings),
                    permission=turn.permission, fork_mode=turn.fork_mode, seed_source=turn.seed_source,
                    seed_summary_chars=turn.seed_summary_chars, seed_summary_truncated=turn.seed_summary_truncated,
                    errors=[_preview(s, 150) for s in turn.errors[:2]], error_count=len(turn.errors),
                    errors_omitted=max(0, len(turn.errors) - 2), warnings_omitted=max(0, len(turn.warnings) - 2),
                    warnings=[_preview(s, 150) for s in turn.warnings[:2]], warning_count=len(turn.warnings))
        advice = recovery_advice(task, turn)
        if advice:
            data["recovery"] = advice
    return data


def _print_git(turn: TurnRecord, indent: str = "") -> None:
    git = turn.git
    if git.head_change:
        state = {True: "clean", False: "dirty", None: "unknown"}[git.working_tree_clean]
        _print_text(f"{indent}Git: {git.branch or '-'}  {(git.head_before or '-')[:10]} -> "
                    f"{(git.head_after or '-')[:10]} ({git.head_change})  commits={git.commit_count}  "
                    f"tree={state}  untracked={git.untracked_count}")
        for commit in (git.commits_created or [])[:5]:
            _print_text(f"{indent}  {commit['hash'][:10]}  {commit['subject']}")


def _print_report(report: ExecutionReport, *, as_json: bool, compact: bool = False, summary_chars: int = 420) -> None:
    if as_json:
        data = _compact_turn(report.task, report.turn, summary_chars) if compact else report.to_dict()
        _print_json(data, compact=compact)
        return
    t = report.task
    turn = report.turn
    ev = report.evidence
    _print_text(f"Task:       {t.task_id} ({t.title})")
    _print_text(f"Turn:       #{turn.turn_number}")
    _print_text(f"Agent:      {turn.agent}  |  Action: {turn.action}" + (f" ({turn.fork_mode})" if turn.fork_mode else ""))
    _print_text(f"Task state: {t.status}")
    _print_text(f"Status:     {turn.status} (exit={turn.exit_code}, {turn.duration_sec}s)")
    _print_model_settings(asdict(turn.model_settings))
    _print_text(f"Project:    {t.project_dir}")
    _print_text(f"Workdir:    {t.workdir} [{t.isolation}]" + (f" (branch={t.worktree_branch})" if t.worktree_branch else ""))
    if turn.session_id_before and turn.session_id_before != turn.session_id_after:
        _print_text(f"Session:    {turn.session_id_before} -> {turn.session_id_after or '(none)'}")
    else:
        _print_text(f"Session:    {turn.session_id_after or '(none)'}")
    if turn.usage:
        _print_text(f"Usage:      {json.dumps(turn.usage, ensure_ascii=False)} ({turn.usage_context()['scope']})")
    if ev.is_git_repo:
        _print_git(turn)
        _print_text(f"Changed:    {len(ev.changed_files)} file(s) in this turn")
        if ev.changed_files:
            for f in ev.changed_files[:20]:
                _print_text(f"  - {f}")
            if len(ev.changed_files) > 20:
                _print_text(f"  ... (+{len(ev.changed_files) - 20} more)")
        if ev.diff_stat:
            print("Diff Stat:")
            for line in ev.diff_stat.splitlines():
                _print_text(f"  {line}")
        if ev.diff_file:
            _print_text(f"Diff Patch: {ev.diff_file}")
    if turn.stdout_log:
        _print_text(f"Logs:       stdout={turn.stdout_log}")
        if turn.stderr_log:
            _print_text(f"            stderr={turn.stderr_log}")
    for w in turn.warnings:
        _print_text(f"WARNING:    {w}")
    for e in turn.errors:
        _print_text(f"ERROR:      {e}")
    advice = recovery_advice(t, turn)
    if advice:
        _print_text(f"Recovery ({advice['kind']}): {advice['hint']}")
    print("\n--- Worker Summary ---")
    if turn.status == "no_reply":
        print("No final reply was recorded. Review this turn's warnings and changes before retrying.")
    else:
        _print_text(turn.summary or "(empty)")


def _print_check(turn: TurnRecord) -> None:
    result = "" if turn.status == "running" else f" exit={turn.exit_code} ({turn.duration_sec}s)"
    _print_text(f"Check #{turn.turn_number:02d} [{turn.status}]{result}")
    _print_text(f"Command: {shlex.join(turn.command)}")
    _print_text(f"Logs:    {turn.stdout_log}")
    if turn.stderr_log:
        _print_text(f"         {turn.stderr_log}")
    for warning in turn.warnings:
        _print_text(f"WARNING: {warning}")
    if turn.summary:
        print("\n--- Output Tail ---")
        _print_text(turn.summary)


def _seconds(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0:
        raise argparse.ArgumentTypeError("seconds must be finite and nonnegative")
    return seconds


def _add_time_limits(parser: argparse.ArgumentParser, default: int) -> None:
    parser.add_argument("--timeout", type=_seconds, default=default,
                        help=f"Total seconds for lock wait and execution (default: {default}, 0 disables)")
    parser.add_argument("--lock-wait", type=_seconds, help="Maximum seconds to wait for the workdir (default: 10)")
    parser.add_argument("--idle-timeout", type=_seconds, default=0,
                        help="Stop after this many seconds without productive output (Codex reconnects do not reset it)")
    parser.add_argument("--tool-idle-timeout", type=_seconds,
                        help="Idle seconds during a tool or check (inherits --idle-timeout). Redirected tests can be "
                             "silent for minutes. Allow 480–600s or use 0 to disable this phase limit.")


def _add_process_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--env", action="append", default=[], metavar="NAME=VALUE",
                        help="Set a non-secret child process variable for this run (repeatable)")
    parser.add_argument("--nice", type=int, default=0, help="Increase the child niceness by 0–19 (lower priority)")
    parser.add_argument("--cpus", metavar="LIST", help="Restrict child CPU affinity, e.g. 0,2-3 (Linux)")
    parser.add_argument("--ionice-idle", action="store_true", help="Run the child with ionice -c 3")
    parser.add_argument("--isolated-tmpdir-shared", action="store_true",
                        help="Create a sticky 1777 temp directory for cross-user tests (default base: /var/tmp)")
    parser.add_argument("--isolated-tmpdir", type=Path, nargs="?", const=Path("/var/tmp"), metavar="BASE",
                        help="Create and clean up a private 0700 temporary directory under BASE (default: /var/tmp)")
    parser.add_argument("--heartbeat-file", type=Path, metavar="PATH",
                        help="Send heartbeats to a new private JSONL file (default interval: 60 seconds)")
    parser.add_argument("--heartbeat-sec", type=_seconds, default=0,
                        help="JSON heartbeat interval in seconds (default: off, or 60 with --heartbeat-file)")


def _process_options(args: argparse.Namespace) -> ProcessOptions:
    base = args.isolated_tmpdir or (Path("/var/tmp") if args.isolated_tmpdir_shared else None)
    if args.heartbeat_file and getattr(args, "task_id_file", None):
        if args.heartbeat_file.expanduser().resolve() == args.task_id_file.expanduser().resolve():
            raise ValueError("--heartbeat-file and --task-id-file require separate paths.")
    return ProcessOptions(env=tuple(args.env), tmp_base=base.expanduser().resolve() if base else None,
                          nice=args.nice, cpus=cpu_list(args.cpus) if args.cpus is not None else (),
                          ionice_idle=args.ionice_idle, tmp_shared=args.isolated_tmpdir_shared,
                          heartbeat_file=args.heartbeat_file.expanduser().absolute() if args.heartbeat_file else None,
                          auto_done=getattr(args, "auto_done", False))


def _permission(value: str) -> str:
    if value == "workspace-write":
        raise argparse.ArgumentTypeError("For Codex use --permission write (maps to -s workspace-write).")
    return "read-only" if value == "readonly" else value


def _add_common_run_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--prompt", "-m", help="Prompt text (or '-' to read from stdin)")
    parser.add_argument("--prompt-file", "-f", help="Read literal Markdown/code from a file, or '-' for stdin")
    parser.add_argument(
        "--permission",
        type=_permission,
        choices=PERMISSION_MODES,
        default="write",
        help="Default: write. read-only (alias readonly) / write map to Codex -s read-only / workspace-write, "
             "Claude Code plan / acceptEdits and agy plan / accept-edits. OpenCode supports write, auto and yolo. "
             "Codex write may block localhost listeners (EPERM). Review HTTP tests and run them with "
             "batonrun check in an environment that permits binding.",
    )
    parser.add_argument("--model", help="Override model passed to the worker CLI")
    parser.add_argument("--effort", help="Native reasoning effort or OpenCode variant (OpenCode requires --model)")
    parser.add_argument(
        "--add-dir",
        action="append",
        default=[],
        help="Additional directory to expose to the worker CLI (repeatable)",
    )
    parser.add_argument("--output-schema", help="JSON schema path or string for structured final output")
    parser.add_argument(
        "--extra-arg",
        action="append",
        default=[],
        help="Raw extra argument passed through to the underlying CLI (repeatable)",
    )
    _add_time_limits(parser, 1800)
    parser.add_argument("--reasoning-idle-timeout", type=_seconds,
                        help="Idle seconds with no reported active tool. High effort can be silent for 10+ minutes. "
                             "Defaults to --idle-timeout; 0 disables this phase limit.")
    parser.add_argument("--grace-on-active", type=_seconds, default=0,
                        help="Seconds of total-time grace for recent tool completion (one grant by default)")
    parser.add_argument("--max-grace", type=_seconds,
                        help="Total automatic grace budget for this turn. Each grant requires a distinct recent successful tool.")
    _add_process_options(parser)
    parser.add_argument("--stream", action="store_true", help="Mirror worker stderr progress live")
    parser.add_argument("--json", action="store_true", help="Output structured JSON")
    parser.add_argument("--compact", action="store_true", help="With --json, print a short result for the leader")


def _install_skill(target: str) -> dict[str, Any]:
    src = files("batonrun").joinpath("skills", "batonrun-leader", "SKILL.md")
    if not src.is_file():  # Direct checkout or editable install.
        src = Path(__file__).resolve().parents[2] / "skills" / "batonrun-leader" / "SKILL.md"
    template = src.read_bytes()

    home = Path.home()
    targets_map = {
        "agy": home / ".gemini" / "config" / "skills" / "batonrun-leader" / "SKILL.md",
        "claude": home / ".claude" / "skills" / "batonrun-leader" / "SKILL.md",
        "codex": home / ".codex" / "skills" / "batonrun-leader" / "SKILL.md",
        "opencode": home / ".config" / "opencode" / "skills" / "batonrun-leader" / "SKILL.md",
    }
    selected = list(targets_map.keys()) if target == "all" else [target]
    installed: list[str] = []
    for key in selected:
        dst = targets_map[key]
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(template)
        installed.append(str(dst))
    return {"source": str(src), "installed": installed}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="batonrun",
        description="Delegate work to local agent CLIs and verify the results in the task workdir.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Quick start (current project):
  batonrun doctor
  batonrun sessions -a codex -C .
  batonrun start -a codex -m "Implement the change and add tests"
  batonrun status
  batonrun show --latest --diff
  batonrun check TASK -- python3 -m unittest
  batonrun show TASK --check
  batonrun resume TASK -m "Fix the failing test"
  batonrun check TASK --repeat
  batonrun status TASK done --require-check

Replace TASK with a task ID or unique prefix. Use 'batonrun COMMAND -h' for details.""",
    )
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)

    # doctor
    p_doc = sub.add_parser("doctor", help="Check installed agent CLIs (codex, agy, claude, opencode) and git")
    p_doc.add_argument("--json", action="store_true", help="Output JSON")
    p_doc.add_argument("--auth", action="store_true", help="Check login or credential status through each native CLI")
    p_doc.add_argument("--permissions", action="store_true",
                       help="Inspect local state modes and report paths with group or other access")

    # sessions
    p_sess = sub.add_parser("sessions", help="List discoverable local sessions across agent CLIs")
    p_sess.add_argument("--agent", "-a", type=canonical_agent,
                        choices=("all", *SUPPORTED_AGENTS), default="all")
    p_sess.add_argument("--project", "-C", help="Filter sessions by project working directory")
    p_sess.add_argument("--limit", type=int, default=20)
    p_sess.add_argument("--json", action="store_true")

    # read
    p_read = sub.add_parser("read", help="Read and distill an existing local CLI session (zero model calls)")
    p_read.add_argument("session_id", help="Session ID (or unambiguous prefix)")
    p_read.add_argument("--agent", "-a", type=canonical_agent,
                        choices=("auto", *SUPPORTED_AGENTS), default="auto")
    p_read.add_argument("--last-turns", type=int, default=20, help="Keep last N turns (default: 20)")
    p_read.add_argument("--max-chars", type=int, default=12000, help="Max total text chars (default: 12000)")
    p_read.add_argument("--json", action="store_true")

    # start
    p_start = sub.add_parser("start", help="Start a new tracked worker session")
    p_start.add_argument("--agent", "-a", type=canonical_agent, required=True, choices=SUPPORTED_AGENTS)
    p_start.add_argument("--project", "-C", default=".", help="Target project (default: current directory)")
    p_start.add_argument("--title", "-t", help="Short human-readable task title")
    p_start.add_argument(
        "--worktree",
        nargs="?",
        const="__AUTO__",
        default=None,
        help="Optional: isolate edits in a managed git worktree (optionally pass branch name)",
    )
    _add_common_run_args(p_start)

    # fork
    p_fork = sub.add_parser("fork", help="Fork an existing CLI session into a new tracked task")
    p_fork.add_argument("--agent", "-a", type=canonical_agent, required=True, choices=SUPPORTED_AGENTS)
    p_fork.add_argument("--project", "-C", default=".", help="Target project (default: current directory)")
    p_fork.add_argument("--from", dest="source_session_id", required=True, help="Existing session ID to fork")
    p_fork.add_argument("--title", "-t", help="Short human-readable task title")
    p_fork.add_argument(
        "--worktree",
        nargs="?",
        const="__AUTO__",
        default=None,
        help="Optional: isolate edits in a managed git worktree (optionally pass branch name)",
    )
    p_fork.add_argument(
        "--strict-native-fork",
        action="store_true",
        help="Fail instead of falling back to context-seeded fork when a CLI lacks native headless fork (e.g. agy)",
    )
    p_fork.add_argument(
        "--seed-max-chars",
        type=int,
        help="Combined character budget (default: 32000 for reviewed files, 12000 for automatic context)",
    )
    p_fork.add_argument("--seed-summary", type=Path, metavar="FILE", action="append", default=[],
                        help="Reviewed UTF-8 summary. Repeat to combine files in the supplied order")
    p_fork.add_argument("--auto-seed", action="store_true",
                        help="Start an independent child with the source worker reply and target Git history")
    _add_common_run_args(p_fork)
    for dispatch in (p_start, p_fork):
        dispatch.add_argument("--group", help="Group this task with other batches, e.g. release-1.2")
        dispatch.add_argument("--task-id-file", type=Path, metavar="PATH",
                              help="Create this new file with the task ID as soon as the first turn is registered")

    # resume
    p_res = sub.add_parser("resume", help="Continue a tracked batonrun task (or raw external session ID)",
                           epilog="With --latest, a read-only worker stays read-only unless you set --permission.")
    target = p_res.add_mutually_exclusive_group(required=True)
    target.add_argument("target", nargs="?", help="Task ID, unique task prefix or native CLI session ID")
    target.add_argument("--latest", action="store_true", help="Continue the only active task in this project")
    p_res.add_argument("--agent", "-a", type=canonical_agent, choices=SUPPORTED_AGENTS, help="Worker for --latest or a native session")
    p_res.add_argument("--project", "-C", help="Project for --latest (default: current directory) or a native session")
    p_res.add_argument("--title", "-t", help="Title if enrolling an untracked raw session ID")
    p_res.add_argument("--reopen", action="store_true", help="Reopen a completed task even for a read-only follow-up")
    _add_common_run_args(p_res)
    p_res.set_defaults(permission=None)

    # tasks
    p_tasks = sub.add_parser("tasks", aliases=["list"], help="List tracked multi-project batonrun tasks")
    p_tasks.add_argument("--project", "-C", help="Filter by project directory")
    p_tasks.add_argument("--agent", "-a", type=canonical_agent, choices=SUPPORTED_AGENTS)
    status_filter = p_tasks.add_mutually_exclusive_group()
    status_filter.add_argument("--status", choices=("all", *TASK_STATUSES), help="Task lifecycle (default: active)")
    status_filter.add_argument("--all", dest="status", action="store_const", const="all", help="Alias for --status all")
    workflow = p_tasks.add_mutually_exclusive_group()
    workflow.add_argument("--running", action="store_true", help="Alias for --state running")
    workflow.add_argument("--state", choices=WORKFLOW_STATES, help="Filter by current workflow state")
    p_tasks.add_argument("--group", help="Filter by task group")
    size = p_tasks.add_mutually_exclusive_group()
    size.add_argument("--summary", action="store_true", help="Aggregate all matching tasks and turns (default: all statuses)")
    size.add_argument("--limit", type=int, default=50)
    p_tasks.add_argument("--json", action="store_true")

    # show
    p_show = sub.add_parser("show", aliases=["inspect"], help="Inspect task details, replies, diff patch, or raw logs")
    p_show.add_argument("--turn", type=int, help="Select this exact turn, including checks")
    view = p_show.add_mutually_exclusive_group()
    view.add_argument("--diff", action="store_true", help="Print the latest worker patch, skipping checks")
    view.add_argument("--check", action="store_true", help="Review the last check command and result without running it")
    view.add_argument("--log", action="store_true", help="Print raw stdout log for the turn")
    view.add_argument("--stderr", action="store_true", help="Print the stderr log for the turn")
    view.add_argument("--last", "--last-md", action="store_true", help="Print the latest worker reply or select --turn N")
    p_show.add_argument("--json", action="store_true")
    view.add_argument("--compact", action="store_true", help="With --json, summarize the selected or latest turn")

    p_progress = sub.add_parser("progress", help="Read current activity or the last completed turn")
    p_watch = sub.add_parser("watch", help="Report progress until the selected turn finishes")
    for reader in (p_show, p_progress, p_watch):
        target = reader.add_mutually_exclusive_group(required=True)
        target.add_argument("task_id", nargs="?", help="Task ID or unambiguous prefix")
        target.add_argument("--latest", action="store_true", help="Select the only active task in this project")
        reader.add_argument("--project", "-C", help="Project for --latest (default: current directory)")
        reader.add_argument("--agent", "-a", type=canonical_agent, choices=SUPPORTED_AGENTS, help="Narrow --latest to this worker")
    for selector in (p_progress, p_watch, p_show, p_res):
        selector.add_argument("--group", help="Narrow --latest to this task group")
    p_progress.add_argument("--json", action="store_true")
    p_progress.add_argument("--compact", action="store_true", help="Print JSON on a single line")
    p_show.add_argument("--running", action="store_true", help="With --latest, pin the only running turn")
    for reader in (p_progress, p_watch):
        reader.add_argument("--running", action="store_true", help="With --latest, select and pin the only running turn")
        reader.add_argument("--turn", type=int, help="Observe this exact turn (default: current turn at startup)")
    p_watch.add_argument("--interval", type=_seconds, default=600, help="Seconds between reports (default: 600)")
    p_watch.add_argument("--jsonl", "--json", dest="json", action="store_true", help="Write one JSON object per report")

    p_extend = sub.add_parser("extend", help="Extend the current worker or check without restarting it")
    p_extend.add_argument("task_id")
    p_extend.add_argument("--add", type=_seconds, help="Positive number of seconds to add to the total deadline")
    p_extend.add_argument("--tool-idle-timeout", type=_seconds, help="Set tool idle limit for this turn (0 disables)")
    p_extend.add_argument("--reasoning-idle-timeout", type=_seconds, help="Set reasoning idle limit for this turn (0 disables)")
    p_extend.add_argument("--turn", type=int, help="Pin this turn for a scheduled extension (default: current running turn)")
    p_extend.add_argument("--json", action="store_true")

    # status
    p_stat = sub.add_parser("status", help="See current project tasks, inspect one task or update its status",
                            epilog="Run 'batonrun status' here or 'batonrun status TASK' for one task. "
                                   "After acceptance: batonrun status TASK done --require-check. "
                                   "Preview a batch: batonrun status -C . --group NAME done --require-check --dry-run")
    p_stat.add_argument("task_id", nargs="?", help="Task ID or prefix (omit to see active tasks here)")
    p_stat.add_argument("-C", "--project", help="Project for the overview or group completion (default: current directory)")
    p_stat.add_argument("-a", "--agent", type=canonical_agent, choices=SUPPORTED_AGENTS, help="Filter the project overview or group completion")
    status = p_stat.add_mutually_exclusive_group()
    status.add_argument("status_value", metavar="STATUS", nargs="?", choices=TASK_STATUSES, help="New task status")
    status.add_argument("--set", dest="new_status", choices=TASK_STATUSES, help="Set task status")
    groups = p_stat.add_mutually_exclusive_group()
    groups.add_argument("--group", help="Filter the overview, or assign a group when given a task ID")
    groups.add_argument("--clear-group", action="store_true", help="Remove this task from its group")
    p_stat.add_argument("--dirty-check", action="store_true",
                        help="Inspect one task's current worktree and last public worker update")
    p_stat.add_argument("--note", help="Append a timestamped note to the task")
    p_stat.add_argument("--require-check", action="store_true", help="Only mark done if the latest turn is a passing check")
    p_stat.add_argument("--dry-run", "--preview", action="store_true",
                        help="Preview group completion: status --group NAME done --dry-run")
    p_stat.add_argument("--json", action="store_true")
    for command in (p_tasks, p_progress, p_stat, p_show):
        timing = command.add_mutually_exclusive_group()
        timing.add_argument("--timings", action="store_true", help="Write command, database and recovery timings to stderr")
        timing.add_argument("--include-timings", action="store_true", help="Include timings_ms in the JSON result (list uses a tasks array)")

    # check
    p_chk = sub.add_parser("check", allow_abbrev=False, help="Run or repeat verification in the task workdir",
                           epilog="Example: batonrun check TASK -- python3 -m unittest. "
                                  "Review the last command with 'batonrun show TASK --check' before using --repeat.")
    p_chk.add_argument("task_id", help="BatonRun task ID (or prefix)")
    _add_time_limits(p_chk, 600)
    _add_process_options(p_chk)
    p_chk.add_argument("--stream", action="store_true")
    p_chk.add_argument("--repeat", action="store_true", help="Reuse this task's last check command and arguments")
    p_chk.add_argument("--json", action="store_true")
    p_chk.add_argument("--compact", action="store_true", help="With --json, print a short verification result")
    p_chk.add_argument("cmd", nargs=argparse.REMAINDER, help="Command to execute (prefix with '--')")

    for command in (p_start, p_fork, p_res, p_show, p_chk):
        command.add_argument("--summary-chars", type=int, metavar="N",
                             help="With --json --compact, include up to N summary characters (default: 420)")
    p_start.add_argument("--auto-done", action="store_true", help="Mark a successful one-shot task done")
    p_chk.add_argument("--auto-done", action="store_true", help="Mark done if both latest worker and check succeeded")

    # worktree-cleanup
    p_wt = sub.add_parser("worktree-cleanup", help="Remove a batonrun-managed git worktree")
    p_wt.add_argument("task_id", help="BatonRun task ID")
    p_wt.add_argument("--force", action="store_true")
    p_wt.add_argument("--json", action="store_true")

    # install-skill
    p_sk = sub.add_parser("install-skill", help="Install the bundled batonrun-leader SKILL.md for local agent CLIs")
    p_sk.add_argument("--target", type=canonical_agent, choices=(*SUPPORTED_AGENTS, "all"), default="agy")
    p_sk.add_argument("--json", action="store_true")

    return parser


def _dispatch(service: BatonrunService, args: argparse.Namespace, expected_turn: int | None) -> ExecutionReport:
    """Keep worker options identical for new sessions, forks and follow-ups."""
    options: dict[str, Any] = dict(
        agent=args.agent, project_dir=args.project, title=args.title,
        prompt=_read_prompt(args.prompt, args.prompt_file), permission=args.permission or "write",
        model=args.model, effort=args.effort, add_dirs=args.add_dir,
        output_schema=args.output_schema, extra_args=args.extra_arg,
        timeout_sec=args.timeout, lock_wait_sec=args.lock_wait, idle_timeout_sec=args.idle_timeout,
        tool_idle_timeout_sec=args.tool_idle_timeout, reasoning_idle_timeout_sec=args.reasoning_idle_timeout,
        grace_on_active_sec=args.grace_on_active, max_grace_sec=args.max_grace,
        heartbeat_sec=args.heartbeat_sec, stream_stderr=args.stream, options=_process_options(args),
    )
    if args.command == "resume":
        return service.resume_task(args.target, reopen=args.reopen, expected_turn=expected_turn, **options)
    options.update(
        task_id_file=args.task_id_file, use_worktree=args.worktree is not None, group=args.group,
        worktree_branch=None if args.worktree == "__AUTO__" else args.worktree,
    )
    if args.command == "start":
        return service.start_task(**options)
    return service.fork_task(
        source_session_id=args.source_session_id, strict_native_fork=args.strict_native_fork,
        seed_max_chars=args.seed_max_chars, auto_seed=args.auto_seed,
        seed_summary=_read_seed_summaries(args.seed_summary, args.seed_max_chars), **options,
    )


def _check_argv(argv: list[str]) -> list[str]:
    """Move check options before TASK, leaving the child's entire argv untouched."""
    options, task = [], []
    i = 1
    while i < len(argv) and argv[i] != "--":
        arg = argv[i]
        if not arg.startswith("-"):
            if task:
                break
            task.append(arg)
        else:
            options.append(arg)
            if arg == "--isolated-tmpdir":
                # With no base, don't let argparse consume the task ID after reordering.
                has_base = (i + 1 < len(argv) and not argv[i + 1].startswith("-")
                            and (task or not argv[i + 1].startswith("t_")))
                if has_base:
                    i += 1
                    options[-1] += "=" + argv[i]
                else:
                    options[-1] += "=/var/tmp"
            elif arg in ("--timeout", "--lock-wait", "--idle-timeout", "--tool-idle-timeout",
                         "--env", "--nice", "--heartbeat-sec", "--heartbeat-file", "--cpus", "--summary-chars"):
                i += 1
                if i == len(argv):
                    # Keep the task ID out of the missing option's value slot.
                    return ["check", *options]
                options.append(argv[i])
        i += 1
    return ["check", *options, *task, *argv[i:]]


def main(argv: list[str] | None = None) -> int:
    started = time.monotonic()
    parser = build_parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        parser.print_help()
        return 0
    args = parser.parse_args(_check_argv(argv) if argv[0] == "check" else argv)
    metadata = args.command in ("progress", "watch", "tasks", "list", "status", "extend", "show", "inspect")
    service = BatonrunService(StateStore(busy_timeout=1.0 if metadata else 30.0))

    def timings() -> dict[str, float]:
        store = service.store
        return dict(total=round((time.monotonic() - started) * 1000, 2),
                    database=round((store.state_seconds - store.recovery_seconds) * 1000, 2),
                    recovery=round(store.recovery_seconds * 1000, 2))

    def metadata_json(data: dict | list, *, compact: bool = False) -> None:
        if getattr(args, "include_timings", False):
            data = {"tasks": data} if isinstance(data, list) else data
            data = {**data, "timings_ms": timings()}
        _print_json(data, compact=compact)

    try:
        if getattr(args, "project", None) == "":
            raise ValueError("Empty project path. Use -C . for the current directory.")
        raw = any(getattr(args, key, False) for key in ("log", "diff", "stderr"))
        if getattr(args, "include_timings", False) and (not args.json or raw):
            raise ValueError("--include-timings requires JSON output without --log, --stderr or --diff.")
        if getattr(args, "compact", False) and (not args.json or raw):
            raise ValueError("--compact requires JSON output without --log, --stderr or --diff.")
        if getattr(args, "summary_chars", None) is not None:
            if not args.compact or args.summary_chars < 0:
                raise ValueError("--summary-chars requires --json --compact and a nonnegative integer.")
        else:
            args.summary_chars = 420
        if getattr(args, "group", None) is not None:
            args.group = args.group.strip()
            if not args.group or len(args.group) > 100 or not args.group.isprintable():
                raise ValueError("--group must be a printable name of 1–100 characters.")
        expected_turn = None
        if args.command in ("progress", "watch", "show", "inspect", "resume"):
            running = getattr(args, "running", False)
            if args.group and not args.latest:
                raise ValueError("--group requires --latest here. Use 'status TASK --group NAME' to assign a group.")
            if args.latest:
                selected = select_task(service.store, args.project or ".", args.agent, running=running, group=args.group)
                args.task_id = selected.task_id
                if args.command == "resume":
                    if selected.last_turn_status == "running":
                        raise ValueError(f"Task {selected.task_id} is running. Use 'batonrun watch {selected.task_id}'.")
                    if not selected.active_session_id:
                        raise ValueError(f"No verified session. Inspect 'batonrun show {selected.task_id}' first.")
                    args.target = selected.task_id
                    expected_turn = selected.turns_count
                    if args.permission is None and selected.permission == "read-only":
                        args.permission = "read-only"
                if running:
                    if args.turn is not None and args.turn != selected.turns_count:
                        raise ValueError(f"The selected running turn is {selected.turns_count}, not {args.turn}.")
                    args.turn = selected.turns_count
            elif running:
                raise ValueError("--running requires --latest when observing a turn.")
            elif args.command != "resume" and (args.project or args.agent):
                raise ValueError("--project and --agent select a task only with --latest.")
        if args.command == "doctor":
            data = service.doctor(auth=args.auth, permissions=args.permissions)
            if args.json:
                _print_json(data)
            else:
                _print_text(f"BatonRun Home: {data['batonrun_home']}")
                _print_text(f"State DB:      {data['db_path']}")
                if args.permissions:
                    check = data["permissions"]
                    _print_text(f"State permissions: {check['status']} ({check['issue_count']} to review, {check['checked']} checked)")
                    for entry in check["examples"]:
                        _print_text(f"  {entry['detail']}  {entry['path']}")
                g = data["git"]
                _print_text(f"git:        {'OK' if g['available'] else 'MISSING'} ({g['path'] or '-'})")
                print("\nAgent CLIs:")
                for a in data["agents"]:
                    flag = "OK" if a["available"] else "UNAVAILABLE"
                    fork_tag = "native-fork" if a["supports_native_fork"] else "context-seed-fork"
                    ver = a["version"] or a["error"] or "-"
                    _print_text(
                        f"  - {a['agent']:<9} [{flag:<11}] ({fork_tag})  {ver}"
                        f"  | sessions={'yes' if a['session_dir_exists'] else 'no'} ({a['session_dir']})"
                    )
                    if args.auth:
                        _print_text(f"    auth: {a['auth']['status']} ({a['auth']['check']})")
                    _print_text(f"    permissions: {', '.join(a['supported_permissions'])}")
            return int(args.permissions and data["permissions"]["status"] == "review")

        if args.command == "sessions":
            sessions = service.list_sessions(
                agent=args.agent, project_dir=args.project, limit=args.limit,
                on_warning=lambda message: _print_text(f"WARNING: {message}", file=sys.stderr),
            )
            if args.json:
                _print_json([s.to_dict() for s in sessions])
            elif not sessions:
                print("No local sessions found matching filter.")
            else:
                for s in sessions:
                    lock = " [LOCKED]" if s.locked else ""
                    _print_text(
                        f"{s.agent:<8} {s.session_id}  {s.updated_at or '-':<20}{lock}"
                    )
                    if s.cwd:
                        _print_text(f"         cwd:   {s.cwd}")
                    if s.title:
                        _print_text(f"         title: {s.title}")
            return 0

        if args.command == "read":
            transcript = service.read_session(
                args.session_id,
                agent=args.agent,
                last_turns=args.last_turns,
                max_chars=args.max_chars,
            )
            if args.json:
                _print_json(transcript.to_dict())
            else:
                _print_text(format_transcript_markdown(transcript), end="")
            return 0

        if args.command in ("start", "fork", "resume"):
            report = _dispatch(service, args, expected_turn)
            _print_report(report, as_json=args.json, compact=args.compact, summary_chars=args.summary_chars)
            return 0 if report.turn.status == "ok" else 1

        if args.command == "watch":
            try:
                for snapshot in service.watch(args.task_id, args.interval, args.turn):
                    if args.json:
                        _print_json(snapshot, compact=True)
                    else:
                        line = (f"{snapshot['task_id']} turn={snapshot['turn_number']} {snapshot['status']} "
                                f"elapsed={snapshot['elapsed_sec']}s tools={snapshot['tools_completed']} "
                                f"agent={snapshot['agent']} action={snapshot['action'] or '-'}")
                        if snapshot["phase"]:
                            line += f" phase={snapshot['phase']}"
                        if snapshot["remaining_sec"] is not None:
                            line += f" remaining={snapshot['remaining_sec']}s"
                        if snapshot["idle_remaining_sec"] is not None:
                            line += f" idle_remaining={snapshot['idle_remaining_sec']}s"
                        if snapshot["near_timeout_reason"]:
                            line += f" near_timeout={snapshot['near_timeout_reason']} ({snapshot['near_timeout_remaining_sec']}s)"
                        if snapshot.get("last_reconnect_message"):
                            key = "stalled_reconnect_loop" if snapshot.get("stalled_reconnect_loop") else "last_reconnect"
                            line += f" {key}={snapshot['last_reconnect_message']}"
                        if snapshot["timeout_alert"]:
                            line += " alert=" + ",".join(snapshot["timeout_alert_reasons"])
                        _print_text(line + "  " + (snapshot["last_agent_message"] or snapshot["last_activity"]))
                    sys.stdout.flush()
            except KeyboardInterrupt:
                return 130
            return 0

        if args.command == "progress":
            progress = service.progress(args.task_id, args.turn)
            if args.json:
                metadata_json(progress, compact=args.compact)
            else:
                _print_text(f"{progress['task_id']}  turn={progress['turn_number']}  "
                            f"{progress['status']}  elapsed={progress['elapsed_sec']}s  "
                            f"agent={progress['agent']} action={progress['action'] or '-'}")
                _print_model_settings(progress)
                if progress["phase"]:
                    idle_left = progress["idle_remaining_sec"]
                    idle = "idle limit disabled" if idle_left is None else f"{idle_left}s until idle timeout"
                    _print_text(f"Phase: {progress['phase']}  silent {progress['idle_elapsed_sec']}s  {idle}")
                if progress.get("rollout_updated_at"):
                    _print_text(f"Codex rollout: {progress['rollout_updated_at']} ({progress['rollout_bytes']} bytes)")
                if progress["near_timeout_reason"]:
                    _print_text(f"Near timeout: {progress['near_timeout_reason']} in {progress['near_timeout_remaining_sec']}s.")
                elif progress["near_timeout"]:
                    _print_text("Total deadline is within 90s.")
                if progress.get("current_tool"):
                    elapsed = progress["current_tool_elapsed_sec"]
                    _print_text(f"Tool: {progress['current_tool']}" + (f" ({elapsed}s)" if elapsed is not None else ""))
                if progress.get("last_reconnect_message"):
                    label = "Stalled reconnect loop" if progress.get("stalled_reconnect_loop") else "Last reconnect"
                    _print_text(f"{label}: {progress['last_reconnect_message']}")
                if progress["remaining_sec"] is not None or progress["reconnect_count"]:
                    _print_text(f"Remaining: {progress['remaining_sec']}s  Reconnects: {progress['reconnect_count']}"
                                if progress["remaining_sec"] is not None else f"Reconnects: {progress['reconnect_count']}")
                if progress.get("events_seen") or progress.get("tools_completed"):
                    scope = " in recent log" if progress.get("truncated") else ""
                    _print_text(f"Tools completed{scope}: {progress['tools_completed']}")
                if progress.get("last_activity") or progress.get("last_activity_at"):
                    _print_text(f"Last activity: {progress.get('last_activity_at') or ''}  {progress['last_activity']}")
                if progress["last_agent_message"]:
                    _print_text(f"Worker update: {progress['last_agent_message']}")
                if progress.get("stdout_log"):
                    _print_text(f"Log: {progress['stdout_log']}")
            return 0

        if args.command == "extend":
            result = service.extend(args.task_id, args.add, args.turn, tool_idle=args.tool_idle_timeout,
                                    reasoning_idle=args.reasoning_idle_timeout)
            if args.json:
                _print_json(result)
            else:
                remaining = result["remaining_sec"]
                _print_text(f"{result['task_id']} turn {result['turn_number']}  "
                            + (f"{remaining}s remaining" if remaining is not None else "unlimited total time"))
                for phase in ("tool", "reasoning"):
                    if getattr(args, phase + "_idle_timeout") is not None:
                        _print_text(f"{phase} idle limit: {result[phase + '_idle_timeout_sec']}s (0 disables)")
            return 0

        if args.command in ("tasks", "list"):
            state = "running" if args.running else args.state
            status = args.status or ("all" if state or args.summary else "active")
            filters = dict(project_dir=args.project, agent=args.agent, group=args.group, status=status, state=state)
            if args.summary:
                summary = service.store.task_summary(**filters)
                if args.json:
                    metadata_json(summary)
                else:
                    _print_text(f"Tasks: {summary['task_count']}  " + "  ".join(
                        f"{k}={v}" for k, v in sorted(summary["states"].items())))
                    _print_text(f"Workers: ok={summary['successful_worker_turns']}  failed={summary['failed_worker_turns']}  "
                                f"checks passed={summary['passed_checks']}/{summary['finished_checks']}")
                    span = summary["wall_span_sec"]
                    _print_text(f"Turns: {summary['turn_count']}  unsuccessful={summary['failed_turn_count']}  "
                                f"cumulative={summary['cumulative_duration_sec']}s  span={str(span)+'s' if span is not None else '?'}")
                    _print_text(f"Tools: {summary['tools_completed']}  Reconnects: {summary['reconnect_count']} "
                                f"({summary['reconnected_task_count']} tasks)  Commits: {summary['commit_count']} "
                                f"({summary['unique_commit_count']} unique recorded)")
                    if summary["unknown_tool_turns"] or summary["unknown_reconnect_turns"] or not summary["commits_complete"]:
                        _print_text(f"Missing turn counts: tools={summary['unknown_tool_turns']}  "
                                    f"reconnects={summary['unknown_reconnect_turns']}  commits={summary['unknown_commit_turns']}  "
                                    f"partial commit lists={summary['partial_commit_turns']}")
                    for commit in summary["commits_created"]:
                        _print_text(f"  {commit['hash']}  {commit['subject']}")
                return 0
            tasks = service.store.list_tasks(**filters, limit=args.limit)
            if args.json:
                metadata_json([t.to_dict() for t in tasks])
            elif not tasks:
                history = service.store.history_count(args.project, args.agent, args.group)
                if state or args.status or args.limit == 0:
                    print("No tasks match these filters.")
                elif history:
                    flags = [part for flag, value in (("-C", args.project), ("-a", args.agent), ("--group", args.group))
                             if value for part in (flag, value)]
                    command = shlex.join(["batonrun", "tasks", *flags, "--all"])
                    _print_text(f"No active tracked tasks. {history} in history. See: {command}")
                else:
                    print("No tracked tasks found.")
            else:
                for t in tasks:
                    _print_text(
                        f"{t.task_id}  [{t.status:<8}]  {t.agent:<8} turns={t.turns_count:<2}  {t.updated_at}  {t.title}"
                    )
                    group = f"  group={t.group}" if t.group else ""
                    _print_text(f"          project: {t.project_dir} ({t.isolation})  {t.workflow_state}{group}")
                    if t.last_turn_action:
                        _print_text(f"          last: {t.last_turn_action} {t.last_turn_status}"
                                    + (f" ({t.last_duration_sec}s)" if t.last_duration_sec is not None else ""))
                    if t.workdir != t.project_dir:
                        _print_text(f"          workdir: {t.workdir} (branch={t.worktree_branch})")
                    sess_str = t.active_session_id or "(none)"
                    if t.source_session_id and t.source_session_id != t.active_session_id:
                        sess_str = f"{t.source_session_id} -> {sess_str}"
                    _print_text(f"          session: {sess_str}")
            return 0

        if args.command in ("show", "inspect"):
            if args.last:
                reply = service.last_reply(args.task_id, args.turn)
                if args.json:
                    metadata_json(reply)
                else:
                    for warning in reply["warnings"]:
                        _print_text(f"WARNING: {warning}", file=sys.stderr)
                    if reply["report"] is None:
                        _print_text(f"No final worker reply for turn {reply['turn_number']} ({reply['action']}, {reply['status']}).",
                                    file=sys.stderr)
                    else:
                        _print_text(reply["report"], end="" if reply["report"].endswith("\n") else "\n")
                return 0 if reply["report"] is not None else 1
            task = service.store.get_task(args.task_id)
            if task is None:
                raise KeyError(f"Task not found: {args.task_id}")
            if args.check:
                check = (service.store.last_check(task.task_id) if args.turn is None
                         else service.store.get_turn(task.task_id, args.turn))
                if check is None or check.action != "check":
                    raise ValueError(f"Turn {args.turn} is not a check for task {task.task_id}.")
                if args.json:
                    metadata_json(check.to_dict())
                else:
                    _print_check(check)
                return 0
            one_turn = args.turn is not None or raw or args.compact
            if one_turn:
                selected_turn = service.store.get_turn(task.task_id, args.turn, worker_only=args.diff)
                if selected_turn is None and args.turn is not None:
                    raise ValueError(f"Turn {args.turn} does not exist for task {task.task_id}.")
                turns = [selected_turn] if selected_turn else []
            else:
                selected_turn = None
                turns = service.store.list_turns(task.task_id)
            if selected_turn and raw:
                for warning in selected_turn.warnings:
                    _print_text(f"WARNING: {warning}", file=sys.stderr)
            if args.diff:
                if selected_turn is None or not selected_turn.diff_file:
                    print("No diff file recorded for this turn.")
                    return 0
                with Path(selected_turn.diff_file).open("rb") as patch:
                    output = getattr(sys.stdout, "buffer", None)
                    if output is None:
                        sys.stdout.write(patch.read().decode("utf-8", errors="replace"))
                    else:
                        shutil.copyfileobj(patch, output)
                return 0
            if args.log or args.stderr:
                channel = "stderr" if args.stderr else "stdout"
                log = getattr(selected_turn, channel + "_log", None)
                if not log:
                    print(f"No {channel} log recorded for this turn.")
                    return 0
                with Path(log).open(encoding="utf-8", errors="replace") as stream:
                    shutil.copyfileobj(stream, sys.stdout)
                return 0
            if args.compact:
                metadata_json(_compact_turn(task, selected_turn, args.summary_chars), compact=True)
                return 0
            if args.json:
                metadata_json({"task": task.to_dict(), "turns": [turn_details(task, x) for x in turns]})
                return 0
            _print_text(f"Task:       {task.task_id} ({task.title})")
            _print_text(f"Status:     {task.status}  |  Agent: {task.agent}  |  Isolation: {task.isolation}")
            _print_text(f"Project:    {task.project_dir}")
            _print_text(f"Workdir:    {task.workdir}" + (f" (branch={task.worktree_branch})" if task.worktree_branch else ""))
            _print_text(f"Source ID:  {task.source_session_id or '-'}")
            _print_text(f"Active ID:  {task.active_session_id or '-'}")
            if task.notes:
                _print_text(f"Notes:\n{task.notes}")
            _print_text(f"\nTurns ({len(turns)}):")
            for tr in turns:
                _print_text(
                    f"  #{tr.turn_number:02d} [{tr.action:<6}] {tr.status:<7} exit={tr.exit_code} "
                    f"{tr.duration_sec}s changed={len(tr.changed_files)} session={tr.session_id_after or '-'}"
                )
                _print_model_settings(asdict(tr.model_settings), indent="      ")
                _print_git(tr, indent="      ")
                first_line = (tr.summary.splitlines()[0] if tr.summary else "")[:120]
                if first_line:
                    _print_text(f"      summary: {first_line}")
                for warning in tr.warnings:
                    _print_text(f"      warning: {warning}")
                advice = recovery_advice(task, tr)
                if advice:
                    _print_text(f"      recovery ({advice['kind']}): {advice['hint']}")
            return 0

        if args.command == "status":
            args.new_status = args.new_status or args.status_value
            if args.note is not None and not args.note.strip():
                raise ValueError("The review note is empty.")
            if args.group and args.task_id == "done" and not args.new_status:
                args.task_id, args.new_status = None, "done"
            if args.group and args.task_id is None and args.new_status == "done":
                if args.note or args.dirty_check:
                    raise ValueError("--note and --dirty-check apply only to a single task.")
                outcome = service.store.complete_group(project_dir=args.project or ".", agent=args.agent,
                                                       group=args.group, require_check=args.require_check,
                                                       dry_run=args.dry_run)
                if args.json:
                    metadata_json(outcome)
                else:
                    label = "Would close" if args.dry_run else "Closed"
                    _print_text(f"{label} {len(outcome['eligible'])} tasks in {args.group}: "
                                + " ".join(outcome["eligible"]))
                    for item in outcome["skipped"]:
                        _print_text(f"Skipped {item['task_id']}: {item['reason']}")
                return 0
            if args.dry_run:
                raise ValueError("--dry-run requires status --group NAME done.")
            assignment = args.group if args.task_id else None
            if args.clear_group:
                assignment = ""
            updating = bool(args.new_status or args.note or args.require_check or assignment is not None)
            if args.dirty_check and (not args.task_id or updating):
                raise ValueError("--dirty-check requires a single task ID without updates.")
            if (args.task_id is not None or updating) and (args.project or args.agent):
                raise ValueError("--project and --agent only filter the project overview.")
            if not updating:
                if args.task_id is None:
                    tasks = service.store.list_tasks(project_dir=args.project or ".", agent=args.agent,
                                                     group=args.group, limit=-1)
                else:
                    task = service.store.get_task(args.task_id)
                    if task is None:
                        raise ValueError(f"Task not found: {args.task_id}")
                    tasks = service.store.list_tasks(task_id=task.task_id, status="all")
                dirty = service.dirty_check(tasks[0]) if args.dirty_check else None
                if args.json:
                    reports = [overview(t, inspected=args.dirty_check) for t in tasks]
                    if dirty:
                        reports[0]["dirty_check"] = dirty
                    metadata_json(reports if args.task_id is None else reports[0])
                elif not tasks:
                    filters = ["-C", args.project or "."] + (["-a", args.agent] if args.agent else [])
                    if args.group:
                        filters.extend(["--group", args.group])
                    _print_text(f"No matching active tasks. See history: batonrun list {shlex.join(filters)} --all")
                else:
                    for t in tasks:
                        _print_text(status_line(t))
                        if args.task_id is not None:
                            _print_text(f"  Workdir: {t.workdir}")
                            _print_text(f"  Session: {t.active_session_id or '-'}")
                            if t.last_check_turn_number and t.last_worker_turn_number:
                                stale = " (before latest worker turn)" if t.last_check_turn_number < t.last_worker_turn_number else ""
                                _print_text(f"  Worker: #{t.last_worker_turn_number}  Check: #{t.last_check_turn_number}{stale}")
                        if dirty:
                            _print_text(f"  Current worktree ({dirty['observed_at']}): {dirty['status']}")
                            if dirty.get("working_tree_clean"):
                                print("    Clean")
                            for key in ("staged", "unstaged", "untracked", "unverified"):
                                for path in dirty.get(key, []):
                                    _print_text(f"    {key}: {path}")
                            if dirty.get("warning"):
                                _print_text(f"  Warning: {dirty['warning']}")
                            if dirty.get("last_agent_message"):
                                _print_text(f"  Worker #{dirty['worker_turn']}: {dirty['last_agent_message']}")
                        hint = overview(t, inspected=args.dirty_check)["hint"]
                        if hint:
                            _print_text(f"  {hint}")
                return 0
            if not args.task_id or not (args.new_status or args.note or assignment is not None):
                raise ValueError("To update a task, provide its ID and a status or --note.")
            updated = service.store.update_task(
                args.task_id, status=args.new_status, append_note=args.note, require_check=args.require_check, group=assignment
            )
            if args.json:
                metadata_json(updated.to_dict())
            else:
                _print_text(f"Updated {updated.task_id}: status={updated.status}" +
                            (f" group={updated.group or '-'}" if assignment is not None else ""))
            return 0

        if args.command == "check":
            turn = service.run_check(
                args.task_id, args.cmd, repeat=args.repeat, timeout_sec=args.timeout, stream_stderr=args.stream,
                options=_process_options(args), heartbeat_sec=args.heartbeat_sec,
                lock_wait_sec=args.lock_wait, idle_timeout_sec=args.idle_timeout, tool_idle_timeout_sec=args.tool_idle_timeout,
            )
            if args.compact or args.auto_done:
                task = service.store.get_task(turn.task_id)
                assert task is not None
            if args.compact:
                _print_json(_compact_turn(task, turn, args.summary_chars), compact=True)
            elif args.json:
                data = turn.to_dict()
                if args.auto_done:
                    data["task_status"] = task.status
                _print_json(data)
            else:
                if args.auto_done:
                    _print_text(f"Task {task.task_id}: {task.status}")
                _print_check(turn)
            return 0 if turn.status == "ok" else 1

        if args.command == "worktree-cleanup":
            updated = service.cleanup_worktree(args.task_id, force=args.force)
            if args.json:
                _print_json(updated.to_dict())
            else:
                _print_text(f"Cleaned up worktree for {updated.task_id} (status={updated.status})")
            return 0

        if args.command == "install-skill":
            res = _install_skill(args.target)
            if args.json:
                _print_json(res)
            else:
                for p in res["installed"]:
                    _print_text(f"Installed skill: {p}")
            return 0

        parser.error(f"Unknown command: {args.command}")
        return 2

    except Exception as exc:
        message = str(exc.args[0]) if isinstance(exc, KeyError) and exc.args else str(exc)
        if metadata and isinstance(exc, sqlite3.OperationalError) and ("locked" in message or "busy" in message):
            message += ". Another process holds the BatonRun database lock. Retry after its transaction finishes."
        if getattr(args, "json", False):
            detail = {"error": message, "error_type": type(exc).__name__}
            if isinstance(exc, TaskSelectionError):
                detail.update(error_type="ValueError", candidates=exc.candidates, has_more=exc.has_more)
            if isinstance(exc, BinaryNotFoundError):
                detail.update(error_type="RuntimeError", diagnostic=exc.diagnostic)
            metadata_json(detail,
                          compact=args.command == "watch" or getattr(args, "compact", False))
        else:
            _print_text(f"Error: {message}", file=sys.stderr)
        return 1
    finally:
        if getattr(args, "timings", False):
            _print_text(json.dumps({"timings_ms": timings()}), file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
