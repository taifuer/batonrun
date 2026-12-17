"""SQLite persistence layer for batonrun tasks and turns."""
from __future__ import annotations

import fcntl
import errno
import json
import os
import sqlite3
import subprocess
import time
import uuid
from contextlib import closing, contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from batonrun.models import GitReceipt, ModelSettings, TaskListItem, TaskRecord, TurnInfo, TurnRecord, display_text
from batonrun.private_files import private_opener, reserve_database


_SCHEMA_VERSION = 6
# Workflow describes current work, independent of the Leader's lifecycle decision.
_TURN_STATUS = """CASE WHEN {r}.agent='agy' AND {r}.status='ok' AND {r}.evidence_status='unknown'
    AND trim({r}.summary)='' THEN 'no_reply' ELSE {r}.status END"""
_LAST_STATUS = _TURN_STATUS.format(r="r")
_WORKFLOW = f"""CASE WHEN r.status='running' THEN 'running'
    WHEN t.status!='active' THEN t.status WHEN r.id IS NULL THEN 'not_started'
    WHEN r.status='interrupted' THEN 'interrupted'
    WHEN ({_LAST_STATUS})='ok' THEN 'awaiting_review' ELSE 'needs_attention' END"""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_batonrun_home() -> Path:
    env = os.environ.get("BATONRUN_HOME")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / ".batonrun").resolve()


def _db_path(path: str | None) -> str | bytes | None:
    if path is None:
        return None
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        # UNIX directory entries can contain arbitrary bytes; SQL TEXT cannot.
        return os.fsencode(path)
    return path


def _read_path(value: str | bytes | None) -> str | None:
    return os.fsdecode(value) if value is not None else None


class ConflictingSessionIDs(ValueError):
    def __init__(self, expected: str, reported: str):
        super().__init__(f"Worker reported a conflicting session ID ({reported}); expected {expected}.")


class SessionAlreadyEnrolled(Exception):
    """A competing first turn acquired and published the authoritative workdir."""

    def __init__(self, task: TaskRecord):
        super().__init__(task.task_id)
        self.task = task


class StateStore:
    """Manages SQLite state and log directories under BATONRUN_HOME."""

    def __init__(self, home: Path | None = None, *, busy_timeout: float = 30) -> None:
        self.home = (home or get_batonrun_home()).resolve()
        self.logs_root = self.home / "logs"
        self.locks_root = self.home / "locks"
        self.worktrees_root = self.home / "worktrees"
        self.db_path = self.home / "state.db"
        self._initialized = False
        self.busy_timeout = busy_timeout
        self.state_seconds = 0.0
        self.recovery_seconds = 0.0

    def ensure_initialized(self) -> None:
        if self._initialized:
            return
        if self.db_path.is_file():
            with closing(self._raw_connect()) as conn:
                if conn.execute("PRAGMA user_version").fetchone()[0] >= _SCHEMA_VERSION:
                    self._initialized = True
                    return
        for directory in (self.home, self.logs_root, self.locks_root, self.worktrees_root):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        # SQLite's first transition to WAL can return BUSY immediately when two
        # processes request it at once. Serialize only schema setup/migration.
        with open(self.locks_root / "schema.lock", "a+b", opener=private_opener) as schema_lock:
            fcntl.flock(schema_lock.fileno(), fcntl.LOCK_EX)
            reserve_database(self.db_path)
            self._init_db()
        self._initialized = True

    @contextmanager
    def _connect(self, *, timeout: float | None = None) -> Iterator[sqlite3.Connection]:
        started = time.monotonic()
        try:
            self.ensure_initialized()
            with closing(self._raw_connect(timeout=timeout)) as conn, conn:
                yield conn
        finally:
            self.state_seconds += time.monotonic() - started

    def _raw_connect(self, *, timeout: float | None = None) -> sqlite3.Connection:
        conn = sqlite3.connect(os.fsencode(self.db_path), timeout=self.busy_timeout if timeout is None else timeout)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_db(self) -> None:
        with closing(self._raw_connect()) as conn, conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version >= _SCHEMA_VERSION:
                return
            if version >= 2:
                conn.execute("BEGIN IMMEDIATE")
                if version == 2:
                    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status_updated ON tasks(status, updated_at DESC)")
                self._add_turn_metadata(conn)
                return
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    agent TEXT NOT NULL,
                    project_dir TEXT NOT NULL,
                    workdir TEXT NOT NULL,
                    isolation TEXT NOT NULL,
                    worktree_branch TEXT,
                    source_session_id TEXT,
                    active_session_id TEXT,
                    status TEXT NOT NULL DEFAULT 'active',
                    turns_count INTEGER NOT NULL DEFAULT 0,
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
                    turn_number INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    agent TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    session_id_before TEXT,
                    session_id_after TEXT,
                    fork_mode TEXT,
                    exit_code INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    duration_sec REAL NOT NULL,
                    summary TEXT NOT NULL,
                    command_json TEXT NOT NULL,
                    stdout_log TEXT,
                    stderr_log TEXT,
                    diff_file TEXT,
                    changed_files_json TEXT NOT NULL,
                    diff_stat TEXT NOT NULL,
                    usage_json TEXT NOT NULL,
                    warnings_json TEXT NOT NULL,
                    errors_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_tasks_updated ON tasks(updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_dir);
                """
            )
            conn.execute("BEGIN IMMEDIATE")
            if version == 0:
                self._migrate_turns(conn)
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(turns)")}
            if "evidence_status" not in columns:
                conn.execute("ALTER TABLE turns ADD COLUMN evidence_status TEXT NOT NULL DEFAULT 'unknown'")
            if "timeout_reason" not in columns:
                conn.execute("ALTER TABLE turns ADD COLUMN timeout_reason TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_turns_running ON turns(task_id) WHERE status='running'")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_session ON tasks(active_session_id,agent)")
            self._add_turn_metadata(conn)
            self._recover_legacy_first_turns(conn)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status_updated ON tasks(status, updated_at DESC)")

    @staticmethod
    def _add_turn_metadata(conn: sqlite3.Connection) -> None:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(turns)")}
        for name, definition in (("model_json", "TEXT NOT NULL DEFAULT '{}'"), ("permission", "TEXT"),
                                 ("seed_source", "TEXT"), ("seed_summary_chars", "INTEGER"),
                                 ("seed_summary_truncated", "INTEGER"), ("git_json", "TEXT NOT NULL DEFAULT '{}'"),
                                 ("tools_completed", "INTEGER"), ("reconnect_count", "INTEGER"), ("result_reason", "TEXT")):
            if name not in columns:
                conn.execute(f"ALTER TABLE turns ADD COLUMN {name} {definition}")
        if "group_name" not in {row["name"] for row in conn.execute("PRAGMA table_info(tasks)")}:
            conn.execute("ALTER TABLE tasks ADD COLUMN group_name TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_group ON tasks(group_name,updated_at DESC)")
        conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")

    def _recover_legacy_first_turns(self, conn: sqlite3.Connection) -> None:
        # v1 created the task and logs before dispatch, but wrote the first
        # turn only at exit. A verified init event can recover that exact task.
        from batonrun.git_ops import git_repo_root
        from batonrun.runner import workdir_lock

        candidates = conn.execute(
            "SELECT * FROM tasks WHERE turns_count=0 AND active_session_id IS NULL AND status='active'"
        ).fetchall()
        for task in candidates:
            log_dir = self.logs_root / task["task_id"]
            stdout = log_dir / "turn-01.stdout.log"
            workdir = Path(os.fsdecode(task["workdir"]))
            if (not workdir.is_dir() or not stdout.is_file()
                    or set(log_dir.rglob("*.stdout.log")) != {stdout}):
                continue
            action = "fork" if task["source_session_id"] else "start"
            try:
                root = git_repo_root(workdir) or workdir
                with workdir_lock(self.locks_root, root, wait_sec=0):
                    sid = self._session_from_log(task["agent"], stdout, task["source_session_id"])
                    if not sid:
                        continue
                    stderr = log_dir / "turn-01.stderr.log"
                    diff = log_dir / "turn-01.diff"
                    note = "Recovered an interrupted legacy run from its worker log. Its prompt and command were not recorded."
                    turn = TurnRecord(
                        id=None, task_id=task["task_id"], turn_number=1, action=action, agent=task["agent"],
                        prompt="", session_id_before=task["source_session_id"], session_id_after=sid,
                        fork_mode=None, exit_code=-1, status="interrupted", duration_sec=0.0, summary=note,
                        command=[], stdout_log=str(stdout), stderr_log=str(stderr) if stderr.exists() else None,
                        diff_file=str(diff) if diff.exists() else None, changed_files=[], diff_stat="",
                        warnings=[note], created_at=task["created_at"], evidence_status="partial",
                    )
                    self._insert_turn(conn, turn)
                    conn.execute("UPDATE tasks SET turns_count=1, active_session_id=? WHERE task_id=?",
                                 (sid, task["task_id"]))
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                # A live pre-upgrade writer or an unrecognized vendor event is
                # not proof of interruption. Leave the original evidence intact.
                continue

    @staticmethod
    def _migrate_turns(conn: sqlite3.Connection) -> None:
        # Older versions could log multiple executions under the same turn number.
        # Keep every row and its stored paths, even if the original logs collided.
        duplicates: dict[str, set[int]] = {}
        for task_id, number in conn.execute(
            "SELECT task_id, turn_number FROM turns GROUP BY task_id, turn_number HAVING COUNT(*) > 1"
        ):
            duplicates.setdefault(task_id, set()).add(number)
        for task_id, shared in duplicates.items():
            previous = 0
            rows = conn.execute(
                "SELECT id, turn_number, warnings_json FROM turns WHERE task_id=? ORDER BY turn_number, id",
                (task_id,),
            ).fetchall()
            for row in rows:
                old_number = row["turn_number"]
                number = max(old_number, previous + 1)
                warnings = json.loads(row["warnings_json"])
                if old_number in shared:
                    warnings.append(f"Legacy turn {old_number} was shared. Its logs may have been overwritten.")
                conn.execute("UPDATE turns SET turn_number=?, warnings_json=? WHERE id=?",
                             (number, json.dumps(warnings), row["id"]))
                previous = number
        conn.execute("CREATE UNIQUE INDEX idx_turns_unique_number ON turns(task_id, turn_number)")
        conn.execute("DROP INDEX IF EXISTS idx_turns_task")
        conn.execute("""UPDATE tasks SET turns_count=COALESCE(
                     (SELECT MAX(turn_number) FROM turns WHERE turns.task_id=tasks.task_id), 0)""")

        invalid = conn.execute(
            """SELECT id, task_id, errors_json FROM turns WHERE action='fork' AND
               (NULLIF(session_id_after, '') IS NULL OR session_id_after=session_id_before)"""
        ).fetchall()
        for row in invalid:
            errors = json.loads(row["errors_json"])
            errors.append("Legacy fork has no verified child session ID.")
            conn.execute(
                """UPDATE turns SET errors_json=?, status=CASE WHEN status='ok' THEN 'error' ELSE status END
                   WHERE id=?""", (json.dumps(errors), row["id"]),
            )
            conn.execute(
                """UPDATE tasks SET active_session_id=NULL,
                   status=CASE WHEN status='active' THEN 'failed' ELSE status END
                   WHERE task_id=? AND (NULLIF(active_session_id, '') IS NULL OR active_session_id=source_session_id)""",
                (row["task_id"],),
            )

    def task_log_dir(self, task_id: str) -> Path:
        self.ensure_initialized()
        path = self.logs_root / task_id
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        return path

    def turn_log_dir(self, task_id: str, number: int) -> Path:
        path = self.task_log_dir(task_id)
        # Preserve evidence left by a process interrupted before the SQLite commit.
        if any(path.glob(f"turn-{number:02d}.*")):
            path = path / f"retry-{number:02d}-{uuid.uuid4().hex}"
            path.mkdir(mode=0o700)
        return path

    @staticmethod
    def new_task_id() -> str:
        return f"t_{uuid.uuid4().hex[:8]}"

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> TaskRecord:
        return TaskRecord(
            task_id=row["task_id"],
            title=row["title"],
            agent=row["agent"],
            project_dir=_read_path(row["project_dir"]),
            workdir=_read_path(row["workdir"]),
            isolation=row["isolation"],
            worktree_branch=row["worktree_branch"],
            source_session_id=row["source_session_id"],
            active_session_id=row["active_session_id"],
            status=row["status"],
            turns_count=row["turns_count"],
            notes=row["notes"],
            created_at=row["created_at"],
            updated_at=row["updated_at"], group=row["group_name"],
        )

    @staticmethod
    def _row_to_turn(row: sqlite3.Row) -> TurnRecord:
        return TurnRecord(
            id=row["id"],
            task_id=row["task_id"],
            turn_number=row["turn_number"],
            action=row["action"],
            agent=row["agent"],
            prompt=row["prompt"],
            session_id_before=row["session_id_before"],
            session_id_after=row["session_id_after"],
            fork_mode=row["fork_mode"],
            exit_code=row["exit_code"],
            status=row["status"],
            duration_sec=row["duration_sec"],
            summary=row["summary"],
            command=json.loads(row["command_json"]),
            stdout_log=_read_path(row["stdout_log"]),
            stderr_log=_read_path(row["stderr_log"]),
            diff_file=_read_path(row["diff_file"]),
            changed_files=json.loads(row["changed_files_json"]),
            diff_stat=row["diff_stat"],
            usage=json.loads(row["usage_json"]),
            warnings=json.loads(row["warnings_json"]),
            errors=json.loads(row["errors_json"]),
            created_at=row["created_at"],
            evidence_status=row["evidence_status"],
            timeout_reason=row["timeout_reason"],
            model_settings=ModelSettings(**json.loads(row["model_json"])),
            permission=row["permission"], seed_source=row["seed_source"], seed_summary_chars=row["seed_summary_chars"],
            seed_summary_truncated=None if row["seed_summary_truncated"] is None else bool(row["seed_summary_truncated"]),
            git=GitReceipt(**json.loads(row["git_json"])), tools_completed=row["tools_completed"],
            reconnect_count=row["reconnect_count"], result_reason=row["result_reason"],
        )

    def create_task(
        self,
        *,
        title: str,
        agent: str,
        project_dir: str,
        workdir: str,
        isolation: str = "in_place",
        worktree_branch: str | None = None,
        source_session_id: str | None = None,
        active_session_id: str | None = None,
        task_id: str | None = None,
        notes: str = "",
        reuse_active_session: bool = False,
        defer_until_dispatch: bool = False,
        group: str | None = None,
    ) -> TaskRecord:
        """Create an enrollment or stage a new task for atomic publication with its first turn."""
        now = utc_now()
        task = TaskRecord(
            task_id=task_id or self.new_task_id(), title=title, agent=agent, project_dir=project_dir,
            workdir=workdir, isolation=isolation, worktree_branch=worktree_branch,
            source_session_id=source_session_id, active_session_id=active_session_id,
            status="active", turns_count=0, notes=notes, created_at=now, updated_at=now, group=group,
        )
        if defer_until_dispatch:
            return task
        with self._connect() as conn:
            if reuse_active_session:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM tasks WHERE agent=? AND active_session_id=? ORDER BY updated_at DESC LIMIT 1",
                    (agent, active_session_id),
                ).fetchone()
                if row is not None:
                    return self._row_to_task(row)
            self._insert_task(conn, task)
        return task

    @staticmethod
    def _insert_task(conn: sqlite3.Connection, task: TaskRecord) -> None:
        values = task.to_dict()
        values["group_name"] = values.pop("group")
        values.update(project_dir=_db_path(task.project_dir), workdir=_db_path(task.workdir),
                      title=display_text(task.title), notes=display_text(task.notes))
        columns = ", ".join(values)
        names = ", ".join(":" + key for key in values)
        conn.execute(f"INSERT INTO tasks ({columns}) VALUES ({names})", values)

    def _task(self, conn: sqlite3.Connection, task_id: str) -> TaskRecord | None:
        if not task_id.strip():
            raise ValueError("Empty task ID. Use 'batonrun status' to find a task.")
        if not conn.execute("SELECT 1 FROM tasks WHERE task_id=?", (task_id,)).fetchone():
            rows = conn.execute("SELECT task_id FROM tasks WHERE instr(task_id, ?) = 1 LIMIT 2",
                                (task_id,)).fetchall()
            if not rows:
                return None
            if len(rows) > 1:
                raise ValueError(f"Ambiguous task prefix '{task_id}'. Use a full task ID.")
            task_id = rows[0]["task_id"]
        self._recover_interrupted(conn, task_id)
        return self._row_to_task(conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone())

    def get_task(self, task_id: str) -> TaskRecord | None:
        with self._connect() as conn:
            return self._task(conn, task_id)

    def current_turn(self, target: str, number: int | None = None) -> tuple[TaskRecord, TurnInfo | None]:
        with self._connect() as conn:
            task = self._task(conn, target)
            if task is None:
                raise KeyError(f"Task not found: {target}")
            row = conn.execute("""SELECT task_id, turn_number, action, agent, CASE WHEN agent='agy' AND status='ok'
                AND evidence_status='unknown' AND trim(summary)='' THEN 'no_reply' ELSE status END AS status,
                stdout_log, stderr_log, created_at, duration_sec, evidence_status, timeout_reason, result_reason, model_json,
                permission, fork_mode, seed_source, seed_summary_chars, seed_summary_truncated FROM turns
                WHERE task_id=? AND turn_number=?""", (task.task_id, task.turns_count if number is None else number)).fetchone()
            if row is None:
                if number is not None:
                    raise ValueError(f"Turn {number} does not exist for task {task.task_id}.")
                return task, None
            fields = dict(row)
            fields["model_settings"] = ModelSettings(**json.loads(fields.pop("model_json")))
            if fields["seed_summary_truncated"] is not None:
                fields["seed_summary_truncated"] = bool(fields["seed_summary_truncated"])
            for key in ("stdout_log", "stderr_log"):
                fields[key] = _read_path(fields[key])
            return task, TurnInfo(**fields)

    def _active_session(
        self, conn: sqlite3.Connection, session_id: str, agent: str | None,
    ) -> TaskRecord | None:
        rows = conn.execute(
            """SELECT * FROM tasks WHERE active_session_id=? AND (? IS NULL OR agent=?)
               ORDER BY (turns_count > 0) DESC, updated_at DESC, task_id""", (session_id, agent, agent),
        ).fetchall()
        if not rows:
            return None
        if len({r["agent"] for r in rows}) > 1:
            raise ValueError(f"Session '{session_id}' belongs to multiple CLIs. Specify --agent.")
        return self._row_to_task(rows[0])

    def source_history(self, agent: str, sid: str) -> tuple[TaskRecord | None, int]:
        """Look up tracked worker turns without reading native logs or counting check turns."""
        if not self.db_path.exists():
            return None, 0
        with self._connect() as conn:
            task = self._active_session(conn, sid, agent)
            if task is None:
                return None, 0
            count = conn.execute("SELECT COUNT(*) FROM turns WHERE task_id=? AND action!='check'",
                                 (task.task_id,)).fetchone()[0]
            return task, count

    def find_task_by_active_session(self, session_id: str, agent: str | None = None) -> TaskRecord | None:
        with self._connect() as conn:
            found = self._active_session(conn, session_id, agent)
            # A dead wrapper may only have flushed its native ID to stdout. Scan
            # running rows, not completed histories, before treating the ID as external.
            if found and found.turns_count:
                self._recover_interrupted(conn, found.task_id)
            else:
                self._recover_interrupted(conn, agent=agent)
            return self._session_for_dispatch(conn, session_id, agent)

    def _session_for_dispatch(
        self, conn: sqlite3.Connection, session_id: str, agent: str | None,
    ) -> TaskRecord | None:
        found = self._active_session(conn, session_id, agent)
        if found and found.turns_count:
            return found
        # A live wrapper may have flushed its init event but not committed it yet.
        # Route to its workdir and let the normal lock/identity checks confirm it.
        pending = conn.execute(
            """SELECT t.*, r.stdout_log FROM turns r JOIN tasks t ON t.task_id=r.task_id
               WHERE r.status='running' AND r.action IN ('start','fork') AND r.session_id_after IS NULL
               AND r.errors_json='[]' AND t.active_session_id IS NULL AND t.turns_count=r.turn_number
               AND (? IS NULL OR t.agent=?)""", (agent, agent),
        ).fetchall()
        match = None
        for row in pending:
            try:
                sid = self._session_from_log(row["agent"], Path(os.fsdecode(row["stdout_log"])), row["source_session_id"])
            except (OSError, ValueError):
                continue
            if sid == session_id:
                if match is not None:
                    raise ValueError(f"Multiple running tasks report '{session_id}'. Use a task ID.")
                match = self._row_to_task(row)
        return match or found

    @staticmethod
    def _filters(project: str | None, agent: str | None, group: str | None, status: str | None,
                 state: str | None = None, task_id: str | None = None) -> tuple[str, list[Any]]:
        clauses, params = [], []
        for field, value in (("t.task_id", task_id), ("t.project_dir", _db_path(project)), ("t.agent", agent),
                             ("t.group_name", group), ("t.status", None if status == "all" else status),
                             (_WORKFLOW, state)):
            if value is not None:
                clauses.append(f"{field} = ?")
                params.append(value)
        return ("WHERE " + " AND ".join(clauses) if clauses else ""), params

    def list_tasks(
        self,
        *,
        project_dir: str | None = None,
        agent: str | None = None,
        status: str | None = "active",
        limit: int = 50,
        running: bool = False,
        task_id: str | None = None,
        group: str | None = None,
        state: str | None = None,
    ) -> list[TaskListItem]:
        if not self.db_path.exists():
            return []
        norm = str(Path(project_dir).expanduser().resolve()) if project_dir else None
        where, params = self._filters(norm, agent, group, status, "running" if running else state, task_id)
        # A later independent check has its own outcome but no worker permission or effort.
        sql = f"""SELECT t.*, r.action AS last_turn_action,
            {_LAST_STATUS} AS last_turn_status, {_WORKFLOW} AS workflow_state,
            CASE WHEN r.status!='running' THEN r.duration_sec END AS last_duration_sec,
            w.turn_number AS last_worker_turn_number, w.model_json, w.permission,
            CASE WHEN r.action='check' THEN r.turn_number ELSE (
                SELECT turn_number FROM turns WHERE task_id=t.task_id AND action='check'
                ORDER BY turn_number DESC LIMIT 1
            ) END AS last_check_turn_number
            FROM tasks t LEFT JOIN turns r ON r.task_id=t.task_id AND r.turn_number=t.turns_count
            LEFT JOIN turns w ON w.id=CASE WHEN r.action!='check' THEN r.id ELSE (
                SELECT id FROM turns WHERE task_id=t.task_id AND action!='check' ORDER BY turn_number DESC LIMIT 1
            ) END {where} ORDER BY t.updated_at DESC, t.task_id LIMIT ?"""
        params.append(limit)
        with self._connect() as conn:
            self._recover_interrupted(conn, task_id=task_id, project=norm, task_agent=agent)
            rows = conn.execute(sql, params).fetchall()
        return [TaskListItem(**vars(self._row_to_task(r)), last_turn_action=r["last_turn_action"],
                             workflow_state=r["workflow_state"],
                             last_turn_status=r["last_turn_status"], last_duration_sec=r["last_duration_sec"],
                             last_worker_turn_number=r["last_worker_turn_number"], permission=r["permission"],
                             last_check_turn_number=r["last_check_turn_number"],
                             effective_effort=json.loads(r["model_json"] or "{}").get("effective_effort")) for r in rows]

    def history_count(self, project_dir: str | None, agent: str | None, group: str | None) -> int:
        if not self.db_path.exists():
            return 0
        project = str(Path(project_dir).expanduser().resolve()) if project_dir else None
        where, params = self._filters(project, agent, group, None)
        with self._connect() as conn:
            return conn.execute(f"SELECT count(*) FROM tasks t {where}", params).fetchone()[0]

    def task_summary(self, *, project_dir: str | None, agent: str | None, group: str | None,
                     status: str | None, state: str | None) -> dict[str, Any]:
        """Aggregate all matching tasks without loading prompts, replies or per-turn logs."""
        project = str(Path(project_dir).expanduser().resolve()) if project_dir else None
        where, params = self._filters(project, agent, group, status, state)
        counts: dict[str, int] = {}
        turns = failures = checks = tools = commits = unknown_tools = unknown_commits = 0
        duration = 0.0
        passed = reconnects = unknown_reconnects = incomplete_commits = 0
        retried = set()
        worker_statuses: dict[str, int] = {}
        unique: dict[str, dict[str, str]] = {}
        first = last = None
        unknown_starts = 0
        if self.db_path.exists():
            with self._connect() as conn:
                self._recover_interrupted(conn, project=project, task_agent=agent)
                rows = conn.execute(f"""SELECT t.task_id, {_WORKFLOW} AS workflow, a.action,
                    {_TURN_STATUS.format(r="a")} AS status, a.duration_sec, a.tools_completed, a.git_json,
                    a.reconnect_count, a.evidence_status, julianday(a.created_at) AS started
                    FROM tasks t LEFT JOIN turns r ON r.task_id=t.task_id AND r.turn_number=t.turns_count
                    LEFT JOIN turns a ON a.task_id=t.task_id {where} ORDER BY t.task_id,a.turn_number""", params)
                previous = None
                for row in rows:
                    if row["task_id"] != previous:
                        previous = row["task_id"]
                        key = row["workflow"]
                        counts[key] = counts.get(key, 0) + 1
                    if not row["action"]:
                        continue
                    turns += 1
                    if row["status"] == "running":
                        continue
                    status_key = row["status"]
                    failures += status_key != "ok"
                    duration += row["duration_sec"]
                    if row["started"] is None or row["evidence_status"] == "unknown":
                        unknown_starts += 1
                    else:
                        start = row["started"] * 86400
                        end = start + row["duration_sec"]
                        first = start if first is None else min(start, first)
                        last = end if last is None else max(end, last)
                    if row["action"] == "check":
                        checks += 1
                        passed += status_key == "ok"
                        continue
                    worker_statuses[status_key] = worker_statuses.get(status_key, 0) + 1
                    unknown_reconnects += row["reconnect_count"] is None
                    if row["reconnect_count"]:
                        reconnects += row["reconnect_count"]
                        retried.add(row["task_id"])
                    git = json.loads(row["git_json"])
                    count = git.get("commit_count")
                    entries = git.get("commits_created") or []
                    unknown_commits += count is None
                    incomplete_commits += count is not None and len(entries) < count
                    commits += count or 0
                    for entry in entries:
                        unique[entry["hash"]] = entry
                    unknown_tools += row["tools_completed"] is None
                    tools += row["tools_completed"] or 0
        success = worker_statuses.get("ok", 0)
        span = round(last - first, 2) if first is not None and not unknown_starts else None
        return dict(group=group, task_count=sum(counts.values()), states=counts, turn_count=turns,
                    failed_turn_count=failures, worker_statuses=worker_statuses, successful_worker_turns=success,
                    failed_worker_turns=sum(worker_statuses.values()) - success,
                    finished_checks=checks, passed_checks=passed, failed_checks=checks - passed,
                    check_pass_rate=round(passed / checks, 4) if checks else None,
                    cumulative_duration_sec=round(duration, 2), wall_span_sec=span,
                    reconnect_count=reconnects, reconnected_task_count=len(retried),
                    unknown_reconnect_turns=unknown_reconnects, tools_completed=tools,
                    commit_count=commits, commits_created=list(unique.values()), unique_commit_count=len(unique),
                    commits_complete=not (unknown_commits or incomplete_commits), partial_commit_turns=incomplete_commits,
                    unknown_tool_turns=unknown_tools, unknown_commit_turns=unknown_commits)

    @staticmethod
    def _completion_blocker(conn: sqlite3.Connection, task_id: str, require_check: bool) -> str | None:
        """Call inside the transaction that records the final turn or closes the group."""
        latest = conn.execute("""SELECT action, status, exit_code FROM turns
            WHERE task_id=? ORDER BY turn_number DESC LIMIT 1""", (task_id,)).fetchone()
        if not latest:
            return "not_started"
        if latest["status"] == "running":
            return "running"
        if latest["action"] == "check" and (latest["status"] != "ok" or latest["exit_code"] != 0):
            return "check_" + latest["status"]
        worker = conn.execute(f"""SELECT {_LAST_STATUS}, exit_code FROM turns r WHERE task_id=?
            AND action!='check' ORDER BY turn_number DESC LIMIT 1""", (task_id,)).fetchone()
        if not worker:
            return "missing_worker"
        if worker[0] != "ok":
            return "worker_" + worker[0]
        if worker[1] != 0:
            return "worker_exit"
        if require_check and latest["action"] != "check":
            return "needs_check"
        return None

    def complete_group(self, *, project_dir: str, group: str, agent: str | None,
                       require_check: bool, dry_run: bool) -> dict[str, Any]:
        if not group or not group.strip():
            raise ValueError("Group completion requires --group NAME.")
        project = str(Path(project_dir).expanduser().resolve())
        where, params = self._filters(project, agent, group, None)
        eligible, skipped = [], []
        with self._connect() as conn:
            if not dry_run:
                self._recover_interrupted(conn, project=project, task_agent=agent)
            conn.execute("BEGIN" if dry_run else "BEGIN IMMEDIATE")
            rows = conn.execute(f"SELECT t.task_id, t.status FROM tasks t {where} ORDER BY t.task_id", params)
            for task_id, status in rows.fetchall():
                reason = status if status != "active" else self._completion_blocker(conn, task_id, require_check)
                if reason:
                    skipped.append(dict(task_id=task_id, reason=reason))
                else:
                    eligible.append(task_id)
            if not dry_run:
                now = utc_now()
                conn.executemany("UPDATE tasks SET status='done', updated_at=? WHERE task_id=? AND status='active'",
                                 [(now, tid) for tid in eligible])
        return dict(group=group, project_dir=project, agent=agent, dry_run=dry_run, require_check=require_check,
                    eligible=eligible, changed=[] if dry_run else eligible, skipped=skipped)

    def last_check(self, task_id: str) -> TurnRecord:
        """Select the same independent check for review and for replay."""
        with self._connect() as conn:
            row = conn.execute("""SELECT * FROM turns
                WHERE task_id=? AND action='check' ORDER BY turn_number DESC LIMIT 1""", (task_id,)).fetchone()
        if row is None:
            raise ValueError(f"No check for {task_id}. Run 'batonrun check {task_id} -- COMMAND' first.")
        return self._row_to_turn(row)

    def update_task(
        self,
        task_id: str,
        *,
        active_session_id: str | None = None,
        status: str | None = None,
        title: str | None = None,
        notes: str | None = None,
        append_note: str | None = None,
        workdir: str | None = None,
        isolation: str | None = None,
        worktree_branch: str | None = None,
        require_check: bool = False,
        group: str | None = None,
    ) -> TaskRecord:
        existing = self.get_task(task_id)
        if existing is None:
            raise KeyError(f"Task not found: {task_id}")
        updates: dict[str, Any] = {"updated_at": utc_now()}
        if active_session_id is not None:
            updates["active_session_id"] = active_session_id
        if status is not None:
            updates["status"] = status
        if group is not None:
            updates["group_name"] = group or None
        if title is not None:
            updates["title"] = display_text(title)
        if notes is not None:
            updates["notes"] = display_text(notes)
        if workdir is not None:
            updates["workdir"] = _db_path(workdir)
        if isolation is not None:
            updates["isolation"] = isolation
        if worktree_branch is not None:
            updates["worktree_branch"] = worktree_branch

        set_sql = ", ".join(f"{k} = ?" for k in updates)
        params = list(updates.values())
        if append_note and notes is None:
            set_sql += ", notes=CASE WHEN notes='' THEN '' ELSE notes || char(10) END || ?"
            params.append(display_text(f"[{utc_now()}] {append_note}"))
        with self._connect() as conn:
            if require_check:
                if status != "done":
                    raise ValueError("--require-check applies to --set done.")
                conn.execute("BEGIN IMMEDIATE")
                latest = conn.execute("SELECT action, status FROM turns WHERE task_id=? ORDER BY turn_number DESC LIMIT 1",
                                      (existing.task_id,)).fetchone()
                if not latest or tuple(latest) != ("check", "ok"):
                    raise ValueError("Completion requires a passing check after the latest worker turn.")
            conn.execute(f"UPDATE tasks SET {set_sql} WHERE task_id = ?", [*params, existing.task_id])
            row = conn.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (existing.task_id,)
            ).fetchone()
        return self._row_to_task(row)

    @staticmethod
    def _turn_values(turn: TurnRecord) -> dict[str, Any]:
        # JSON escapes preserve non-UTF-8 POSIX paths through SQLite TEXT.
        return {
            "task_id": turn.task_id, "turn_number": turn.turn_number,
            "action": turn.action, "agent": turn.agent, "prompt": display_text(turn.prompt),
            "session_id_before": turn.session_id_before, "session_id_after": turn.session_id_after,
            "fork_mode": turn.fork_mode, "exit_code": turn.exit_code, "status": turn.status,
            "duration_sec": turn.duration_sec, "summary": turn.summary,
            "command_json": json.dumps(turn.command), "stdout_log": _db_path(turn.stdout_log),
            "stderr_log": _db_path(turn.stderr_log), "diff_file": _db_path(turn.diff_file),
            "changed_files_json": json.dumps(turn.changed_files), "diff_stat": display_text(turn.diff_stat),
            "usage_json": json.dumps(turn.usage), "warnings_json": json.dumps(turn.warnings),
            "errors_json": json.dumps(turn.errors), "created_at": turn.created_at or utc_now(),
            "evidence_status": turn.evidence_status, "timeout_reason": turn.timeout_reason,
            "model_json": json.dumps(asdict(turn.model_settings)),
            "permission": turn.permission, "seed_source": turn.seed_source,
            "seed_summary_chars": turn.seed_summary_chars, "seed_summary_truncated": turn.seed_summary_truncated,
            "git_json": json.dumps(asdict(turn.git)), "tools_completed": turn.tools_completed,
            "reconnect_count": turn.reconnect_count, "result_reason": turn.result_reason,
        }

    @staticmethod
    def _finish_task(conn: sqlite3.Connection, turn: TurnRecord) -> None:
        # Keep a later explicit status update and never let an older turn rebind a task.
        if turn.action in ("check", "resume"):
            conn.execute("UPDATE tasks SET updated_at=? WHERE task_id=?", (utc_now(), turn.task_id))
            return
        missing_id = turn.action in ("start", "fork") and not turn.session_id_after
        conn.execute(
            """UPDATE tasks SET active_session_id=?, updated_at=?,
               status=CASE WHEN ? AND status='active' THEN 'failed' ELSE status END
               WHERE task_id=? AND turns_count=?""",
            (turn.session_id_after, utc_now(), missing_id, turn.task_id, turn.turn_number),
        )

    def _insert_turn(self, conn: sqlite3.Connection, turn: TurnRecord) -> int:
        values = self._turn_values(turn)
        columns = ", ".join(values)
        placeholders = ", ".join("?" for _ in values)
        cur = conn.execute(f"INSERT INTO turns ({columns}) VALUES ({placeholders})", tuple(values.values()))
        return cur.lastrowid

    def add_turn(
        self, turn: TurnRecord, *, new_task: TaskRecord | None = None, relocate_from: str | None = None,
    ) -> TurnRecord:
        """Reserve a turn number and publish a new task atomically with its first turn."""
        with self._connect() as conn:
            if new_task is not None and turn.action == "resume":
                self._recover_interrupted(conn, agent=turn.agent)
            conn.execute("BEGIN IMMEDIATE")
            if new_task is not None:
                if turn.action == "resume":
                    # Different projects have different workdir locks. The decision to
                    # enroll this native session must be serialized across all of them.
                    existing = self._session_for_dispatch(conn, turn.session_id_before, turn.agent)
                    if (existing and relocate_from is not None and existing.task_id == new_task.task_id
                            and existing.turns_count == 0 and existing.workdir == relocate_from
                            and existing.status == "active" and existing.isolation == "in_place"
                            and existing.source_session_id == existing.active_session_id):
                        conn.execute("UPDATE tasks SET project_dir=?, workdir=? WHERE task_id=?",
                                     (_db_path(new_task.project_dir), _db_path(new_task.workdir), existing.task_id))
                    elif existing is not None:
                        conn.commit()  # Keep any newly recovered binding before switching workdirs.
                        raise SessionAlreadyEnrolled(existing)
                    elif relocate_from is not None:
                        raise RuntimeError(f"Enrollment {new_task.task_id} changed before dispatch. Look up its current session ID.")
                    else:
                        self._insert_task(conn, new_task)
                else:
                    self._insert_task(conn, new_task)
            updated = conn.execute(
                """UPDATE tasks SET turns_count=?, updated_at=?
                   WHERE task_id=? AND turns_count=?""",
                (turn.turn_number, utc_now(), turn.task_id, turn.turn_number - 1),
            )
            if updated.rowcount != 1:
                raise RuntimeError(f"Turn {turn.turn_number} is no longer next for task {turn.task_id}")
            turn_id = self._insert_turn(conn, turn)
            if turn.status != "running":
                self._finish_task(conn, turn)
            row = conn.execute("SELECT * FROM turns WHERE id=?", (turn_id,)).fetchone()
        if new_task is not None:
            new_task.turns_count = turn.turn_number
        return self._row_to_turn(row)

    @contextmanager
    def running_turn(
        self, turn: TurnRecord, *, new_task: TaskRecord | None = None, relocate_from: str | None = None,
        auto_done: bool = False,
    ) -> Iterator[TurnRecord]:
        # A separate lease survives log rotation and identifies this exact wrapper
        # instance even across PID reuse or a reboot. Only the parent holds it.
        lease = self.locks_root / f"{turn.task_id}-{turn.turn_number}.owner"
        with open(lease, "ab", opener=private_opener) as owner:
            fcntl.flock(owner, fcntl.LOCK_EX)
            try:
                turn = self.add_turn(turn, new_task=new_task, relocate_from=relocate_from)
            except SessionAlreadyEnrolled:
                lease.unlink(missing_ok=True)
                # This proposed ID never became a task; no worker touched its logs.
                try:
                    Path(turn.stdout_log).parent.rmdir()
                except OSError as exc:
                    if exc.errno not in (errno.ENOENT, errno.ENOTEMPTY):
                        raise
                raise
            try:
                for path in (turn.stdout_log, turn.stderr_log):
                    if path is not None:
                        Path(path).touch(mode=0o600, exist_ok=False)
                yield turn
            except BaseException as exc:
                turn.status = "interrupted" if isinstance(exc, (KeyboardInterrupt, SystemExit)) else "error"
                turn.exit_code = 130 if turn.status == "interrupted" else 1
                turn.summary = f"Turn {turn.status}: {str(exc) or type(exc).__name__}"
                turn.errors.append(turn.summary)
                turn.evidence_status = "partial"
                raise
            finally:
                self._finish_turn(turn, auto_done=auto_done)
                lease.unlink(missing_ok=True)

    def record_dispatch(self, turn: TurnRecord, *, reopen: bool) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE turns SET command_json=?, fork_mode=? WHERE id=? AND status='running'",
                         (json.dumps(turn.command), turn.fork_mode, turn.id))
            if reopen:
                conn.execute("UPDATE tasks SET status='active', updated_at=? WHERE task_id=? AND turns_count=?",
                             (utc_now(), turn.task_id, turn.turn_number))

    def record_session(self, turn: TurnRecord, session_id: str) -> None:
        with self._connect() as conn:
            changed = conn.execute(
                """UPDATE turns SET session_id_after=? WHERE id=? AND status='running'
                   AND session_id_after IS NULL AND errors_json='[]'""",
                (session_id, turn.id),
            )
            if changed.rowcount != 1:
                return
            conn.execute("UPDATE tasks SET active_session_id=?, updated_at=? WHERE task_id=? AND turns_count=?",
                         (session_id, utc_now(), turn.task_id, turn.turn_number))
        turn.session_id_after = session_id

    def record_model_settings(self, turn: TurnRecord, settings: ModelSettings) -> None:
        try:
            with self._connect(timeout=0) as conn:
                conn.execute("UPDATE turns SET model_json=? WHERE id=? AND status='running'",
                             (json.dumps(asdict(settings)), turn.id))
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                # Retry on the next snapshot. The final turn also saves the observed settings.
                return
            raise
        turn.model_settings = settings

    def record_session_conflict(self, turn: TurnRecord, reported: str) -> None:
        assert turn.session_id_after is not None
        turn.errors.append(str(ConflictingSessionIDs(turn.session_id_after, reported)))
        if turn.action != "resume":
            turn.session_id_after = None
        with self._connect() as conn:
            changed = conn.execute(
                "UPDATE turns SET session_id_after=?,errors_json=? WHERE id=? AND status='running'",
                (turn.session_id_after, json.dumps(turn.errors), turn.id),
            )
            if changed.rowcount and turn.action != "resume":
                conn.execute("UPDATE tasks SET active_session_id=NULL, updated_at=? WHERE task_id=? AND turns_count=?",
                             (utc_now(), turn.task_id, turn.turn_number))

    def _finish_turn(self, turn: TurnRecord, *, auto_done: bool = False) -> None:
        # SQLite TEXT cannot represent isolated surrogates in provider/error text.
        # Path lists use reversible JSON escaping in _turn_values.
        turn.summary = display_text(turn.summary)
        values = self._turn_values(turn)
        sets = ", ".join(f"{key}=?" for key in values)
        with self._connect() as conn:
            updated = conn.execute(f"UPDATE turns SET {sets} WHERE id=? AND status='running'",
                                   (*values.values(), turn.id))
            if updated.rowcount != 1:
                raise RuntimeError(f"Turn {turn.turn_number} of {turn.task_id} is already finalized")
            self._finish_task(conn, turn)
            if auto_done and turn.action in ("start", "check") and turn.status == "ok" and turn.exit_code == 0:
                reason = self._completion_blocker(conn, turn.task_id, require_check=turn.action == "check")
                if not reason:
                    changed = conn.execute("""UPDATE tasks SET status='done'
                        WHERE task_id=? AND turns_count=? AND status='active'""", (turn.task_id, turn.turn_number))
                    if not changed.rowcount:
                        reason = "task no longer active or turn superseded"
                if reason:
                    turn.warnings.append(f"Auto-done skipped: {reason}")
                    conn.execute("UPDATE turns SET warnings_json=? WHERE id=?", (json.dumps(turn.warnings), turn.id))

    @staticmethod
    def _session_from_log(
        agent: str, path: Path, source_session_id: str | None, recorded_id: str | None = None,
    ) -> str | None:
        """Check all durable identity events against one another and the earlier SQLite binding."""
        from batonrun.adapters import get_adapter
        parser = get_adapter(agent).output_parser()
        found = None
        with path.open("rb") as log:
            # A live startup is a moving log. Inspect only the bytes present when opened.
            remaining = os.fstat(log.fileno()).st_size
            while remaining:
                line = log.readline(remaining)
                if not line:
                    break
                remaining -= len(line)
                parser.feed(line.decode("utf-8", errors="replace"))
                candidate = parser.parsed.session_id
                if not candidate or (found is None and candidate == source_session_id):
                    continue
                if found is not None and candidate != found:
                    raise ConflictingSessionIDs(found, candidate)
                if recorded_id is not None and candidate != recorded_id:
                    raise ConflictingSessionIDs(recorded_id, candidate)
                found = candidate
        return found or recorded_id

    def _recover_interrupted(
        self, conn: sqlite3.Connection, task_id: str | None = None, *, agent: str | None = None,
        project: str | None = None, task_agent: str | None = None,
    ) -> None:
        started = time.monotonic()
        try:
            self._recover_running(conn, task_id, agent, project, task_agent)
        finally:
            self.recovery_seconds += time.monotonic() - started

    def _recover_running(
        self, conn: sqlite3.Connection, task_id: str | None, agent: str | None,
        project: str | None, task_agent: str | None,
    ) -> None:
        sql = "SELECT id, task_id, turn_number FROM turns WHERE status='running'"
        if task_id is not None:
            rows = conn.execute(sql + " AND task_id=?", (task_id,))
        elif agent is not None:
            rows = conn.execute(sql + " AND agent=?", (agent,))
        elif project or task_agent:
            filters, params = [], []
            if project:
                filters.append("project_dir=?")
                params.append(_db_path(project))
            if task_agent:
                filters.append("agent=?")
                params.append(task_agent)
            rows = conn.execute(sql + " AND task_id IN (SELECT task_id FROM tasks WHERE "
                                + " AND ".join(filters) + ")", params)
        else:
            rows = conn.execute(sql)
        for row in rows.fetchall():
            lease = self.locks_root / f"{row['task_id']}-{row['turn_number']}.owner"
            try:
                with lease.open("rb") as owner:
                    try:
                        fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue
            except FileNotFoundError:
                pass
            except OSError:
                # An inaccessible lease alone cannot prove its owner died.
                continue
            row = conn.execute("SELECT * FROM turns WHERE id=? AND status='running'", (row["id"],)).fetchone()
            if row is None:
                continue
            path = Path(os.fsdecode(row["stdout_log"]))
            sid = row["session_id_after"]
            turn = self._row_to_turn(row)
            # A running turn with an error and a cleared binding has already revoked
            # the ID. Even a subsequently rotated log cannot make it resumable.
            if (sid or not turn.errors) and path.is_file() and turn.action in ("fork", "start"):
                try:
                    sid = self._session_from_log(row["agent"], path, row["session_id_before"], sid)
                except ConflictingSessionIDs as exc:
                    sid = None
                    turn.errors.append(str(exc))
                except (OSError, ValueError):
                    pass
            turn.session_id_after = sid
            turn.status, turn.exit_code = "interrupted", -1
            turn.summary = "BatonRun was interrupted. Inspect this turn's logs before resuming."
            turn.errors.append(turn.summary)
            turn.evidence_status = "partial"
            # Duration can only be bounded after a crash. Log mtime is the last
            # recorded activity, whereas recovery may happen days later.
            started = datetime.fromisoformat(turn.created_at.replace("Z", "+00:00")).timestamp()
            try:
                last_active = path.stat().st_mtime
            except FileNotFoundError:
                last_active = started
            turn.duration_sec = round(max(0.0, last_active - started), 2)
            updated = conn.execute(
                """UPDATE turns SET session_id_after=?, status=?, exit_code=?, summary=?,
                   errors_json=?, evidence_status=?, duration_sec=? WHERE id=? AND status='running'""",
                (sid, turn.status, turn.exit_code, turn.summary, json.dumps(turn.errors),
                 turn.evidence_status, turn.duration_sec, turn.id),
            )
            if updated.rowcount:
                self._finish_task(conn, turn)
                lease.unlink(missing_ok=True)
            conn.commit()  # Release the writer before inspecting another interrupted log.

    def list_turns(self, task_id: str) -> list[TurnRecord]:
        with self._connect() as conn:
            self._recover_interrupted(conn, task_id)
            rows = conn.execute(
                "SELECT * FROM turns WHERE task_id = ? ORDER BY turn_number ASC",
                (task_id,),
            ).fetchall()
        return [self._row_to_turn(r) for r in rows]

    def get_turn(self, task_id: str, turn_number: int | None = None, *, worker_only: bool = False) -> TurnRecord | None:
        with self._connect() as conn:
            self._recover_interrupted(conn, task_id)
            if turn_number is None:
                worker = " AND action!='check'" if worker_only else ""
                row = conn.execute(
                    f"SELECT * FROM turns WHERE task_id = ?{worker} ORDER BY turn_number DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM turns WHERE task_id = ? AND turn_number = ?",
                    (task_id, turn_number),
                ).fetchone()
        return self._row_to_turn(row) if row is not None else None
