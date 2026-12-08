"""Adapter for Google Antigravity CLI (`agy`)."""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import tempfile
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from typing import Iterator
from urllib.parse import urlsplit
from urllib.request import url2pathname

from batonrun.adapters.base import BaseAdapter, CommandSpec, MessageWindow, OutputParser
from batonrun.models import RunRequest, SessionInfo, SessionMessage, SessionTranscript


_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)


def _varint(data: memoryview, pos: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 70, 7):
        if pos >= len(data):
            break
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7f) << shift
        if byte < 0x80:
            return value, pos
    raise ValueError("invalid native step varint")


def _field(data: memoryview, field: int, wire_type: int = 2) -> memoryview | int | None:
    """Read one protobuf field in agy's format-0 steps, skipping unrelated fields."""
    pos = 0
    while pos < len(data):
        tag, pos = _varint(data, pos)
        number, wire = divmod(tag, 8)
        if not number:
            raise ValueError("invalid native step field")
        if wire == 0:
            value, pos = _varint(data, pos)
        elif wire in (1, 2, 5):
            if wire == 2:
                size, pos = _varint(data, pos)
            else:
                size = 8 if wire == 1 else 4
            if size > len(data) - pos:
                raise ValueError("truncated native step field")
            value = data[pos:pos + size]
            pos += size
        else:
            raise ValueError("unsupported native step wire type")
        if number == field:
            if wire != wire_type:
                raise ValueError("unsupported native step field format")
            return value
    return None


@contextmanager
def _read_database(path: Path) -> Iterator[sqlite3.Connection]:
    """Open a consistent read-only snapshot, including on read-only home mounts."""
    with ExitStack() as stack:
        def connect(source: Path, *, immutable: bool = False) -> sqlite3.Connection:
            uri = source.as_uri() + ("?mode=ro&immutable=1" if immutable else "?mode=ro")
            return stack.enter_context(closing(sqlite3.connect(uri, uri=True, timeout=1)))

        try:
            db = connect(path)
            db.execute("BEGIN")
            db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        except sqlite3.OperationalError as exc:
            reason = str(exc).lower()
            if "unable to open" not in reason and "readonly" not in reason:
                raise
            # A checkpointed WAL-mode db can still require creating -shm on open.
            # Copy an unchanged, journal-free database; immutable=1 on the live file
            # could ignore committed WAL changes or race another process's checkpoint.
            def checkpoint() -> tuple[int, int, int, int]:
                for suffix in ("-wal", "-journal"):
                    try:
                        if Path(str(path) + suffix).stat().st_size:
                            raise sqlite3.OperationalError("active SQLite journal needs a readable snapshot")
                    except FileNotFoundError:
                        pass
                st = path.stat()
                return st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size

            before = checkpoint()
            directory = stack.enter_context(tempfile.TemporaryDirectory(prefix="batonrun-agy-"))
            copy = Path(directory) / "snapshot.db"
            shutil.copyfile(path, copy)
            if checkpoint() != before:
                raise sqlite3.OperationalError("native database changed while opening a read-only snapshot")
            db = connect(copy, immutable=True)
        yield db


def _native_messages(path: Path, sid: str, title_only: bool) -> Iterator[SessionMessage]:
    # agy 1.5.22 keeps only the active conversation in steps, including after /rewind.
    # Its generated text logs can retain another branch at exactly the same indices.
    with _read_database(path) as db:
        if not db.execute("SELECT 1 FROM trajectory_meta WHERE cascade_id=?", (sid,)).fetchone():
            raise ValueError("native conversation identity does not match the requested ID")
        query = """SELECT step_type, step_format, metadata, step_payload FROM steps
                   WHERE step_type IN (14, 15) ORDER BY idx"""
        if title_only:
            query = """SELECT step_type, step_format, metadata, step_payload FROM steps
                       WHERE step_type=14 ORDER BY idx LIMIT 1"""
        matched = False
        for kind, step_format, metadata, payload in db.execute(query):
            matched = True
            if step_format != 0 or not isinstance(payload, bytes):
                raise ValueError(f"unsupported native conversation step format {step_format}")
            # Only the visible user input and planner response fields are eligible.
            user = kind == 14
            body = _field(memoryview(payload), 19 if user else 20)
            if not isinstance(body, memoryview):
                raise ValueError("unsupported native conversation step payload")
            visible = _field(body, 2 if user else 1)
            if not isinstance(visible, memoryview):
                continue  # Tool-only and thinking-only steps have no visible text.
            text = bytes(visible).decode("utf-8").strip()
            if not text:
                continue
            timestamp = None
            if isinstance(metadata, bytes):
                created = _field(memoryview(metadata), 1)
                if isinstance(created, memoryview):
                    seconds = _field(created, 1, 0)
                    if isinstance(seconds, int):
                        timestamp = datetime.fromtimestamp(seconds, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            yield SessionMessage(role="user" if user else "assistant", text=text, timestamp=timestamp,
                                 phase=None if user else "response")
        if not matched and db.execute("SELECT 1 FROM steps LIMIT 1").fetchone():
            raise ValueError("unrecognized native conversation step types")


def _mirror_messages(path: Path) -> Iterator[SessionMessage]:
    with path.open(encoding="utf-8", errors="replace") as fp:
        for line in fp:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or not isinstance(row.get("content"), str):
                continue
            if row.get("type") == "USER_INPUT":
                text = _clean_agy_user_text(row["content"])
                if text:
                    yield SessionMessage(role="user", text=text, timestamp=row.get("created_at"))
            elif row.get("type") == "PLANNER_RESPONSE":
                text = row["content"].strip()
                if text:
                    yield SessionMessage(role="assistant", text=text, timestamp=row.get("created_at"), phase="response")


def _clean_agy_user_text(raw: str) -> str:
    m = _USER_REQUEST_RE.search(raw)
    if m:
        return m.group(1).strip()
    return raw.strip()


def _local_directory(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    if value.startswith("file:"):
        uri = urlsplit(value)
        if uri.netloc not in ("", "localhost"):
            return None
        value = url2pathname(uri.path)
    path = Path(value)
    return str(path.resolve()) if path.is_absolute() else None


class AgyOutput(OutputParser):
    def __init__(self) -> None:
        super().__init__()
        self._text = StringIO()
        self._saw_stream = False
        self._saw_result = False
        self._explicit_response = False

    def event(self, event: dict) -> None:
        kind = event.get("event") or event.get("type")
        self._saw_stream |= "event" in event
        if not kind and any(key in event for key in ("response", "result", "status")):
            kind = "result"
        inner = event.get(kind) if isinstance(kind, str) else None
        data = inner if isinstance(inner, dict) else event
        sid = (data.get("conversation_id") or event.get("conversation_id") or data.get("conversationId")
               or data.get("session_id") or data.get("sessionId"))
        if isinstance(sid, str) and sid.strip():
            self.parsed.session_id = sid.strip()

        if kind == "init":
            self.report_model("agy.init", data.get("model"), data.get("effort") or data.get("reasoning_effort"))
        if kind == "result":
            self._saw_result = True
            self._pending_message = ""
            status = str(data.get("status") or "").upper()
            # SUCCESS can explicitly record an empty reply following a tool denial.
            self._explicit_response = status == "SUCCESS" and "response" in data
            if self._explicit_response:
                reply = data["response"]
            else:
                reply = data.get("response") or data.get("text") or data.get("content")
            if reply is None and isinstance(inner, str):
                reply = inner
            if reply is None:
                self.parsed.final_message = ""
            elif isinstance(reply, str):
                self.parsed.final_message = reply.strip()
            else:
                self.parsed.final_message = json.dumps(reply, ensure_ascii=False)
            if self._explicit_response or self.parsed.final_message:
                self._text = StringIO()
            self.final_reply_seen = bool(self.parsed.final_message) and status in ("", "SUCCESS")
            if self.parsed.final_message:
                self.message(self.parsed.final_message, intermediate=False)
            if isinstance(data.get("usage"), dict):
                self.parsed.usage = data["usage"]
            error = data.get("error") or event.get("error")
            if "event" in event and not status:
                self.parsed.errors.append("agy result is missing its terminal status")
            elif error or data.get("is_error") or event.get("is_error") or (status and status != "SUCCESS"):
                self.parsed.errors.append(str(error or f"agy result: {status or 'ERROR'}"))
            return
        if kind in ("error", "fatal"):
            self.parsed.errors.append(str(data.get("message") or data.get("error") or data))
            return

        if kind in ("assistant", "response", "message", "text", "step_update"):
            if data.get("step_type") in (None, "agent_response"):
                text = (data.get("text_delta") or data.get("delta") or data.get("text")
                        or data.get("content") or data.get("message"))
                if isinstance(text, str):
                    self._text.write(text)
                    if (data.get("role", "assistant") == "assistant" and "tool_info" not in data
                            and (kind != "step_update" or data.get("step_type") == "agent_response")):
                        self.message(text, delta="text_delta" in data or "delta" in data, key=data.get("step_index"))
        tool = data.get("tool_info")
        denied = bool(data.get("permission_denied")) or any(
            word in str(data.get("status")).lower() for word in ("denied", "rejected"))
        if isinstance(tool, dict):
            name = str(tool.get("name") or data.get("tool_name") or "agy tool")
            state = data.get("state")
            terminal = state in ("DONE", "ERROR", "FAILED", "CANCELED", "CANCELLED")
            self.tool(data.get("step_index"), name, finished=terminal or bool(tool.get("error")) or denied,
                      success=state == "DONE" and not tool.get("error") and not denied, new_start=False)
        if isinstance(tool, dict) and tool.get("error"):
            self.parsed.warnings.append(f"{tool.get('name') or 'agy tool'}: {tool['error']}")
        elif denied:
            self.parsed.warnings.append(f"Tool permission denied: {data.get('name') or data.get('tool') or kind}")

    def finish_reply(self, stderr: str, stderr_log: Path | None, last_message_file: Path | None) -> None:
        result = self.parsed
        if self._saw_stream and not self._saw_result:
            result.errors.append("agy stream ended without a final result")
        if not result.final_message and not self._explicit_response:
            result.final_message = self._text.getvalue().strip()
        missing = {word for word in (b"permission", b"denied") if word.decode() not in stderr.lower()}
        if missing and stderr_log is not None and stderr_log.is_file():
            with stderr_log.open("rb") as stream:
                overlap = b""
                while missing and (chunk := stream.read(65536)):
                    sample = overlap + chunk.lower()
                    missing = {word for word in missing if word not in sample}
                    overlap = sample[-9:]
        if not missing:
            result.warnings.append("stderr mentions permission denied during headless agy run")


class AgyAdapter(BaseAdapter):
    output_parser = AgyOutput
    name = "agy"
    default_binary = "agy"
    env_binary_var = "BATONRUN_AGY_BIN"
    supports_native_fork = False  # `agy -p` has no native --fork; batonrun supports context-seeded fork

    def app_data_dir(self) -> Path:
        env = os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
        if env:
            return Path(env).expanduser().resolve()
        return (Path.home() / ".gemini" / "antigravity-cli").resolve()

    def session_root(self) -> Path:
        return self.app_data_dir() / "brain"

    def _permission_flags(self, permission: str) -> list[str]:
        if permission == "read-only":
            return ["--mode", "plan"]
        if permission == "write":
            return ["--mode", "accept-edits"]
        if permission == "auto":
            return ["--mode", "auto"]
        if permission == "yolo":
            return ["--mode", "auto", "--dangerously-skip-permissions"]
        raise ValueError(f"Unsupported permission mode: {permission}")

    def build_command(self, req: RunRequest) -> CommandSpec:
        binary = self.require_binary()

        prompt = req.prompt
        fork_mode: str | None = None
        if req.action == "fork":
            if req.strict_native_fork:
                raise NotImplementedError(
                    "Antigravity CLI (`agy -p`) does not support native headless fork. "
                    "Omit --strict-native-fork to use batonrun's context-seeded fork."
                )
            if req.fork_context_preamble:
                prompt = req.fork_context_preamble
            fork_mode = "context_seeded"

        argv: list[str] = [binary, "-p", prompt, "--output-format", "stream-json"]
        argv.extend(self._permission_flags(req.permission))

        if req.action == "resume":
            if not req.session_id:
                raise ValueError("agy resume requires session_id")
            argv.extend(["--conversation", req.session_id])

        if req.model:
            argv.extend(["--model", req.model])
        if req.effort:
            argv.extend(["--effort", req.effort])
        for extra_dir in req.add_dirs:
            argv.extend(["--add-dir", extra_dir])
        if req.output_schema:
            argv.extend(["--json-schema", req.output_schema])
        if req.extra_args:
            argv.extend(req.extra_args)

        return CommandSpec(argv=argv, stdin_text=None, fork_mode=fork_mode)

    def _session_workspaces(self) -> dict[str, list[str]]:
        # agy's local summary index includes all workspace URIs for each conversation.
        root = self.app_data_dir()
        result: dict[str, list[str]] = {}
        index = root / "conversation_summaries.db"
        if index.is_file():
            try:
                with _read_database(index) as db:
                    for sid, raw in db.execute("SELECT conversation_id, workspace_uris FROM conversation_summaries"):
                        try:
                            uris = json.loads(raw or "[]")
                        except (TypeError, ValueError):
                            continue
                        if isinstance(uris, list):
                            result[sid] = [path for uri in uris if (path := _local_directory(uri))]
            except (OSError, sqlite3.Error):
                pass  # Older CLI versions may only have the directory-scoped resume cache.
        try:
            cache = json.loads((root / "cache" / "last_conversations.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return result
        indexed = {sid for sid, paths in result.items() if paths}
        if isinstance(cache, dict):
            for directory, sid in cache.items():
                path = _local_directory(directory)
                if path and isinstance(sid, str) and sid not in indexed:
                    result.setdefault(sid, []).append(path)
        return result

    def _mirror_path(self, sid: str) -> Path:
        return self.session_root() / sid / ".system_generated" / "logs" / "transcript.jsonl"

    def _session_sources(self) -> dict[str, Path]:
        sources = {path.stem: path for path in (self.app_data_dir() / "conversations").glob("*.db")
                   if path.is_file()}
        root = self.session_root()
        if root.is_dir():
            for child in root.iterdir():
                if child.name not in sources:
                    mirror = self._mirror_path(child.name)
                    if mirror.is_file():
                        sources[child.name] = mirror
        return sources

    def _find_session(self, session_id: str) -> tuple[str, Path] | None:
        if not session_id or Path(session_id).name != session_id or session_id in (".", ".."):
            return None
        native = self.app_data_dir() / "conversations" / f"{session_id}.db"
        if native.is_file():
            return session_id, native
        mirror = self._mirror_path(session_id)
        if mirror.is_file():
            return session_id, mirror
        prefix = session_id.casefold()
        matches = [(sid, path) for sid, path in self._session_sources().items() if sid.casefold().startswith(prefix)]
        exact = [(sid, path) for sid, path in matches if sid.casefold() == prefix]
        matches = exact or matches
        if len(matches) > 1:
            raise ValueError(f"Ambiguous agy session prefix '{session_id}'. Use a full conversation ID.")
        return matches[0] if matches else None

    def resolve_session_id(self, session_id: str) -> str:
        match = self._find_session(session_id)
        return match[0] if match else session_id

    def _read_history(self, sid: str, source: Path, workspaces: list[str], *,
                      last_turns: int = 20, max_chars: int = 12000, title_only: bool = False) -> SessionTranscript:
        info = SessionInfo(agent=self.name, session_id=sid, cwd=workspaces[0] if workspaces else None,
                           extra={"workspace_paths": workspaces}, source_path=str(source))
        info.updated_at = datetime.fromtimestamp(source.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        def collect(messages: Iterator[SessionMessage]) -> SessionTranscript:
            window = MessageWindow(last_turns, max_chars)
            with closing(messages):
                for msg in messages:
                    info.created_at = info.created_at or msg.timestamp
                    if msg.role == "user" and not info.title:
                        info.title = msg.text[:100].splitlines()[0]
                        if title_only:
                            break
                    if not title_only:
                        window.append(msg)
            return window.transcript(info)

        if source.suffix == ".db":
            info.extra["history_source"] = "active_branch"
            try:
                return collect(_native_messages(source, sid, title_only))
            except (sqlite3.Error, ValueError, OverflowError, OSError) as exc:
                info.extra["history_source"] = "unverified_branch"
                info.extra["history_warning"] = (
                    f"Could not verify agy's active branch ({exc}). The transcript mirror may include "
                    "rewound messages. Use --seed-summary with a reviewed summary for a new conversation."
                )
                info.created_at, info.title = None, None
                source = self._mirror_path(sid)
                if not source.is_file():
                    return SessionTranscript(info=info)
                info.source_path = str(source)
        else:
            info.extra["history_source"] = "transcript_mirror"
            info.extra["history_warning"] = (
                "Only agy's transcript mirror is available. It may include rewound messages; "
                "use --seed-summary for a handoff with a reviewed summary."
            )
        return collect(_mirror_messages(source))

    def list_sessions(
        self,
        *,
        project_dir: str | None = None,
        limit: int = 20,
    ) -> list[SessionInfo]:
        sources = self._session_sources()
        workspaces = self._session_workspaces()
        project = str(Path(project_dir).expanduser().resolve()) if project_dir else None
        candidates = sorted(sources.items(), key=lambda item: item[1].stat().st_mtime, reverse=True)
        results: list[SessionInfo] = []
        for sid, source in candidates:
            if len(results) >= limit:
                break
            paths = workspaces.get(sid, [])
            if project and project not in paths:
                continue
            results.append(self._read_history(sid, source, paths, title_only=True).info)
        return results

    def read_session(
        self,
        session_id: str,
        *,
        last_turns: int = 20,
        max_chars: int = 12000,
    ) -> SessionTranscript | None:
        match = self._find_session(session_id)
        if match is None:
            return None
        sid, source = match
        return self._read_history(sid, source, self._session_workspaces().get(sid, []),
                                  last_turns=last_turns, max_chars=max_chars)
