"""Small project and task views, without loading worker prompts or logs."""
from __future__ import annotations

import shlex
from typing import Any

from batonrun.models import TaskListItem
from batonrun.state import StateStore


def _next_step(task: TaskListItem, *, inspected: bool = False) -> tuple[str, str]:
    tid = task.task_id
    if task.last_turn_status == "running":
        return "watch", f"batonrun watch {tid} --turn {task.turns_count}"
    if task.status in ("done", "archived"):
        return "closed", ""
    if task.last_turn_status in ("interrupted", "timeout"):
        if inspected:
            return "inspect", f"Review logs with batonrun show {tid} --log before continuing."
        return "inspect", f"batonrun status {tid} --dirty-check"
    if task.last_turn_action == "check":
        if task.last_turn_status == "ok":
            return "confirm", f"After approval: batonrun status {tid} done --require-check"
        return "review_check", f"batonrun show {tid} --check"
    if task.last_turn_status != "ok" or not task.active_session_id:
        return "inspect", f"batonrun show {tid}"
    if task.last_check_turn_number is not None:
        return "recheck", f"Review with batonrun show {tid} --check before batonrun check {tid} --repeat"
    if task.permission == "read-only":
        return "review", f"batonrun show {tid} --last"
    return "review", f"batonrun show {tid} --diff"


def overview(task: TaskListItem, *, inspected: bool = False) -> dict[str, Any]:
    action, hint = _next_step(task, inspected=inspected)
    return {
        "task_id": task.task_id, "title": task.title, "agent": task.agent, "task_status": task.status,
        "group": task.group, "workflow_state": task.workflow_state,
        "project_dir": task.project_dir, "workdir": task.workdir, "active_session_id": task.active_session_id,
        "turn_number": task.turns_count, "action": task.last_turn_action, "status": task.last_turn_status,
        "last_worker_turn_number": task.last_worker_turn_number, "last_check_turn_number": task.last_check_turn_number,
        "permission": task.permission, "updated_at": task.updated_at, "next_action": action, "hint": hint,
    }


def _short_title(task: TaskListItem) -> str:
    title = " ".join(task.title.split())
    return title if len(title) <= 80 else title[:79] + "…"


def status_line(task: TaskListItem) -> str:
    latest = (f"#{task.turns_count} {task.last_turn_action} {task.last_turn_status}"
              if task.last_turn_action else "not started")
    group = f"  group={task.group}" if task.group else ""
    return f"{task.task_id}  {task.agent}  [{task.workflow_state}]  {latest}{group}  {_short_title(task)}"


class TaskSelectionError(ValueError):
    """Include a bounded choice list in both human and machine-readable errors."""

    def __init__(self, tasks: list[TaskListItem], scope: str, agent: str | None, running: bool, group: str | None):
        state = "running" if running else "active"
        filters = ["-C", scope] + (["-a", agent] if agent else [])
        if group:
            filters.extend(["--group", group])
        if running:
            filters.append("--running")
        elif not tasks:
            filters.append("--all")
        command = shlex.join(["batonrun", "list", *filters])
        self.candidates = [dict(task_id=t.task_id, title=_short_title(t), agent=t.agent, updated_at=t.updated_at,
                                turn_number=t.turns_count, status=t.last_turn_status) for t in tasks[:5]]
        self.has_more = len(tasks) > len(self.candidates)
        if not tasks:
            message = f"No {state} task for {scope}" + (f" with worker {agent}." if agent else ".")
        else:
            message = f"Multiple {state} tasks for {scope}. Select an explicit task ID."
            for task in tasks[:5]:
                message += f"\n  {status_line(task)}  {task.updated_at}"
            if self.has_more:
                message += "\n  …"
        super().__init__(f"{message}\nTry: {command}")


def select_task(store: StateStore, scope: str, agent: str | None, *, running: bool = False,
                group: str | None = None) -> TaskListItem:
    matches = store.list_tasks(project_dir=scope, agent=agent, limit=6, running=running,
                               status="all" if running else "active", group=group)
    if len(matches) != 1:
        raise TaskSelectionError(matches, scope, agent, running, group)
    return matches[0]
