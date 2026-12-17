"""Adapter for OpenAI Codex CLI (`codex`)."""
from __future__ import annotations

import json
import os
import re
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Iterator

from batonrun.adapters.base import BaseAdapter, CommandSpec, MessageWindow, OutputParser, activity_preview, jsonl_history_size
from batonrun.adapters.codex_cache import RolloutCache, file_signature
from batonrun.models import RunRequest, SessionInfo, SessionMessage, SessionTranscript
from batonrun.state import get_batonrun_home


_ROLLOUT_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.IGNORECASE)
_ROW_TYPE = re.compile(rb'^\s*\{\s*(?:(?:"timestamp"\s*:\s*"[^"\\]{0,80}"|"ordinal"\s*:\s*\d+)\s*,\s*)*'
                       rb'"type"\s*:\s*"([a-z_]+)"\s*[,}]')
_SCAN_BLOCK = 256 * 1024

_BOILERPLATE_MARKERS = (
    "<environment_context>",
    "<permissions instructions>",
    "# AGENTS.md instructions",
    "<INSTRUCTIONS>",
)


def _extract_codex_text(content: Any, *, user: bool = False) -> str:
    if isinstance(content, str):
        return "" if user and content.lstrip().startswith(_BOILERPLATE_MARKERS) else content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if isinstance(item, dict) and item.get("type") in ("input_text", "output_text", "text"):
            txt = item.get("text")
            if isinstance(txt, str) and txt.strip():
                if user and txt.lstrip().startswith(_BOILERPLATE_MARKERS):
                    continue
                parts.append(txt.strip())
    return "\n\n".join(parts).strip()


def _rollout_line(fp: BinaryIO, need_messages: bool) -> tuple[bytes, int]:
    """Skip ordinary tool/output records without decoding or buffering giant lines."""
    first = fp.readline(_SCAN_BLOCK)
    size = len(first)
    if not first:
        return b"", 0
    header = _ROW_TYPE.match(first, 0, 256)
    kind = header.group(1) if header else None
    needed = kind in (None, b"session_meta", b"turn_context") or (
        need_messages and kind in (b"event_msg", b"response_item")
    )
    if size == _SCAN_BLOCK and not first.endswith(b"\n"):
        if needed:
            rest = fp.readline()
            return first + rest, size + len(rest)
        block = first
        while len(block) == _SCAN_BLOCK and not block.endswith(b"\n"):
            block = fp.readline(_SCAN_BLOCK)
            size += len(block)
    return first if needed else b"", size


def _rollout_json(raw: bytes) -> dict[str, Any]:
    try:
        return json.loads(raw)
    except UnicodeDecodeError:
        return json.loads(raw.decode("utf-8", errors="replace"))


def _rollout_message(row: dict[str, Any]) -> SessionMessage | None:
    payload = row.get("payload")
    if not isinstance(payload, dict):
        return None
    phase = None
    if row.get("type") == "response_item" and payload.get("type") == "message":
        role, phase = payload.get("role"), payload.get("phase")
        if role not in ("user", "assistant") or (role == "assistant" and phase == "commentary"):
            return None
        text = _extract_codex_text(payload.get("content"), user=role == "user").strip()
    elif row.get("type") == "event_msg" and payload.get("type") == "user_message":
        role, text = "user", _extract_codex_text(payload.get("message"), user=True).strip()
    elif row.get("type") == "event_msg" and payload.get("type") == "task_complete":
        role, phase = "assistant", "final_answer"
        text = str(payload.get("last_agent_message") or "").strip()
    else:
        return None
    return SessionMessage(role=role, text=text, timestamp=row.get("timestamp"), phase=phase) if text else None


def loopback_error(text: str) -> bool:
    for line in text.lower().splitlines():
        if (any(token in line for token in ("eperm", "eacces", "operation not permitted", "permission denied"))
                and any(token in line for token in ("127.0.0.1", "localhost", "::1"))
                and ("bind" in line or "listen" in line)):
            return True
    return False


class CodexOutput(OutputParser):
    _retry = re.compile(r"^Reconnecting(?:\.{3}|…)\s*(\d+)\s*/\s*(\d+)\b", re.I)

    def __init__(self, session_root: Path | None = None, workdir: Path | None = None,
                 prompt: str | None = None) -> None:
        super().__init__()
        self._session_root = session_root
        self._workdir = workdir
        self._prompt = prompt
        self._launched_ms = time.time_ns() // 1_000_000
        self._next_probe = 0.0
        self._rollout: Path | None = None
        self._signature: tuple[int, int, int] | None = None
        self._native_turn: str | None = None
        self.completed = False
        self.loopback_denied = False
        self._retry_counts = {"stdout": Counter(), "stderr": Counter()}
        self._retry_messages: dict[str, None] = {}
        self._last_retry_at: str | None = None
        self._last_retry: str | None = None
        self._retry_reason = ""
        self._same_reason = self._consecutive = 0

    def reconnect_fields(self) -> dict[str, Any]:
        return dict(last_reconnect_at=self._last_retry_at, last_reconnect_message=self._last_retry,
                    consecutive_reconnects=self._consecutive, stalled_reconnect_loop=self._same_reason >= 2)

    def productive_event(self, event: dict[str, Any]) -> bool:
        kind = event.get("type")
        if kind in ("error", "turn.failed"):
            return False
        if kind in ("item.started", "item.updated", "item.completed", "turn.completed"):
            self._same_reason = self._consecutive = 0
        # Repeated connection headers are not evidence of progress.
        return not self._consecutive or kind not in ("thread.started", "turn.started")

    def refresh_model(self, *, final: bool = False) -> None:
        # Some exec versions only report the model and effort in the local rollout.
        # Look at the exact child thread, even when a fork copied its parent's history.
        sid = self.parsed.session_id
        if self._session_root is None or not sid or not _ROLLOUT_ID.fullmatch(sid):
            return
        settings = self.parsed.model_settings
        now = time.monotonic()
        if not final and now < self._next_probe:
            return
        self._next_probe = now + 2
        try:
            if self._rollout is None:
                self._rollout = next((p for p in self._session_root.rglob(f"*{sid}.jsonl")
                                      if CodexAdapter._rollout_id(p) == sid.lower()), None)
            if self._rollout is None:
                return
            with self._rollout.open("rb") as stream:
                st = os.fstat(stream.fileno())
                signature = (st.st_ino, st.st_size, st.st_mtime_ns)
                if self._signature == signature:
                    return
                previous = self._signature
                self._signature = signature
                if (self.rollout_activity and previous and previous[0] == st.st_ino
                        and 0 <= st.st_size - previous[1] <= 1024 * 1024):
                    # A different client can start another turn on this thread. Re-verify
                    # if the append crosses a task boundary, including a split record.
                    stream.seek(max(0, previous[1] - 32))
                    if b'"task_started"' not in stream.read(st.st_size - stream.tell()):
                        self._record_activity(st)
                        return
                self.rollout_activity.clear()
                offset = max(0, st.st_size - 1024 * 1024)
                stream.seek(max(0, offset - 1))
                data = stream.read(1024 * 1024 + 1)
            if offset:
                data = data.partition(b"\n")[2]
            context = self._matched_context(data)
            if context:
                self._record_activity(st)
                self.report_model("codex.rollout.turn_context",
                                  context.get("model") if not settings.effective_model else None,
                                  context.get("effort") if not settings.effective_effort else None)
        except (OSError, ValueError, RecursionError, OverflowError):
            return  # Optional telemetry cannot prevent dispatch or a successful turn.

    def _record_activity(self, st: os.stat_result) -> None:
        self.rollout_activity = dict(rollout_bytes=st.st_size,
                                     rollout_updated_at=datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat())

    def _matched_context(self, data: bytes) -> dict | None:
        turn_id, context, matched_prompt = None, None, False
        for line in data.splitlines():
            header = _ROW_TYPE.match(line, 0, 256)
            if header and header[1] not in (b"event_msg", b"turn_context", b"response_item"):
                continue
            try:
                row = _rollout_json(line)
            except ValueError:
                continue  # The worker may still be appending the last record.
            if not isinstance(row, dict):
                continue
            payload = row.get("payload")
            if not isinstance(payload, dict):
                continue
            kind = row.get("type")
            if kind == "event_msg" and payload.get("type") == "task_started":
                turn_id, context, matched_prompt = None, None, False
                stamp = row.get("timestamp")
                if not isinstance(stamp, str):
                    continue
                try:
                    started = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                    if started.tzinfo and round(started.timestamp() * 1000) >= self._launched_ms:
                        turn_id = payload.get("turn_id")
                except (ValueError, OverflowError, OSError):
                    continue
            elif turn_id and kind == "turn_context" and payload.get("turn_id") == turn_id:
                if payload.get("cwd") == str(self._workdir):
                    context = payload
            elif turn_id and not matched_prompt:
                msg = _rollout_message(row)
                matched_prompt = bool(msg and msg.role == "user" and self._prompt and msg.text == self._prompt.strip())
        if self._native_turn:
            return context if turn_id == self._native_turn else None
        return context if turn_id and matched_prompt else None

    def _record_retry(self, message: str, stream: str) -> bool:
        match = self._retry.match(message.strip())
        if not match:
            return False
        attempt = match.groups()
        counts = self._retry_counts[stream]
        counts[attempt] += 1
        other = self._retry_counts["stderr" if stream == "stdout" else "stdout"]
        if counts[attempt] > other[attempt]:
            self.reconnect_count += 1
            self._consecutive += 1
            reason = message.strip()[match.end():].strip().casefold()
            self._same_reason = self._same_reason + 1 if reason == self._retry_reason else 1
            self._retry_reason = reason
            self._last_retry_at = datetime.now(timezone.utc).isoformat()
            self._last_retry = activity_preview(message, 320)
        self._retry_messages[message.strip()] = None
        return True

    def feed(self, line: str) -> bool:
        if not line.strip() or self._record_retry(line, "stdout"):
            return False
        return super().feed(line)

    def stderr_line(self, line: str) -> bool:
        if line.lstrip().startswith("{"):
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                event = None
            if isinstance(event, dict) and event.get("type") in ("error", "turn.failed"):
                self._record_retry(self._error_message(event), "stderr")
                return False
        return not self._record_retry(line, "stderr") and bool(line.strip())

    @staticmethod
    def _error_message(event: dict[str, Any]) -> str:
        error = event.get("error")
        if isinstance(error, dict):
            error = error.get("message") or json.dumps(error, ensure_ascii=False)
        return str(error or event.get("message") or event)

    def event(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "turn.started":
            self._signature = None
            self.rollout_activity.clear()
            turn_id = event.get("turn_id")
            self._native_turn = turn_id if isinstance(turn_id, str) else None
            self.report_model("codex.turn.started", event.get("model"), event.get("reasoning_effort") or event.get("effort"))
            self.completed = self.final_reply_seen = False
            self.parsed.final_message = ""
            self.last_agent_message = self.last_agent_message_at = None
            self._pending_message = ""
            self.recent_agent_messages.clear()
            self._active_tools.clear()
            self._finished_tools.clear()
            self.recent_activities.clear()
            self.last_tool_completed_at = self.last_tool_success = None
            self.last_activity = ""
        elif kind == "thread.started":
            sid = event.get("thread_id") or event.get("session_id")
            if isinstance(sid, str) and sid.strip():
                if sid.strip() != self.parsed.session_id:
                    self._rollout = self._signature = None
                    self.rollout_activity.clear()
                self.parsed.session_id = sid.strip()
        elif kind in ("item.started", "item.updated", "item.completed"):
            item = event.get("item")
            if not isinstance(item, dict):
                return
            item_type = item.get("type")
            if item_type in ("agent_message", "message"):
                phase = item.get("phase")
                if item.get("role", "assistant") != "assistant" or phase not in (None, "commentary", "final_answer"):
                    return
                text = item.get("text") or _extract_codex_text(item.get("content"))
                if isinstance(text, str) and text.strip():
                    if item_type == "agent_message" or item.get("role") == "assistant":
                        self.message(text, key=item.get("id"), intermediate=None if phase is None else phase == "commentary")
                    if kind == "item.completed" and item.get("phase") in (None, "final_answer"):
                        self.parsed.final_message = text.strip()
                    if kind == "item.completed" and item.get("phase") == "final_answer":
                        self.final_reply_seen = True
            elif item_type in ("command_execution", "file_change", "mcp_tool_call", "web_search",
                               "collab_tool_call", "dynamic_tool_call"):
                name = item.get("command") or item.get("tool") or item_type
                status, code = item.get("status"), item.get("exit_code")
                success = None
                result = item.get("result")
                if item_type == "command_execution" and kind == "item.completed":
                    output = item.get("aggregated_output")
                    if isinstance(output, str) and loopback_error(output):
                        self.loopback_denied = True
                if (item.get("error") or (isinstance(result, dict) and result.get("isError"))
                        or status in ("failed", "error", "declined", "cancelled", "canceled")):
                    success = False
                elif isinstance(code, int):
                    success = code == 0
                elif status in ("completed", "success", "succeeded"):
                    success = True
                self.tool(item.get("id"), str(name), finished=kind == "item.completed", success=success,
                          new_start=kind == "item.started", native_type=item_type)
        elif kind == "turn.completed":
            self.completed = True
            if isinstance(event.get("usage"), dict):
                self.parsed.usage = event["usage"]
            self.final_reply_seen = bool(self.parsed.final_message)
        elif kind in ("turn.failed", "error"):
            message = self._error_message(event)
            if kind == "turn.failed" or not self._record_retry(message, "stdout"):
                self.parsed.errors.append(message)
                self.result_reason = "provider_error"

    def classify_exit(self, successful_exit: bool) -> None:
        if successful_exit and self.completed and not self.parsed.errors:
            self.parsed.warnings.extend(self._retry_messages)
            if not self.final_reply_seen:
                self.result_reason = "no_reply"
            return
        self.parsed.errors.extend(self._retry_messages)
        if not self.completed and (not self.final_reply_seen or self._retry_messages):
            self.result_reason = self.result_reason or "incomplete"
            self.parsed.errors.append("Codex stream ended before turn.completed or a confirmed final reply.")

    def finish_reply(self, stderr: str, stderr_log: Path | None, last_message_file: Path | None) -> None:
        if last_message_file is not None and last_message_file.is_file():
            text = last_message_file.read_text(encoding="utf-8", errors="replace").strip()
            if text:
                self.parsed.final_message = text
                self.final_reply_seen = True


class CodexAdapter(BaseAdapter):
    output_parser = CodexOutput
    name = "codex"
    default_binary = "codex"
    env_binary_var = "BATONRUN_CODEX_BIN"
    supports_native_fork = True

    def run_parser(self, workdir: Path, stdin_text: str | None) -> CodexOutput:
        return CodexOutput(self.session_root(), workdir, stdin_text)

    def codex_home(self) -> Path:
        env = os.environ.get("CODEX_HOME")
        if env:
            return Path(env).expanduser().resolve()
        return (Path.home() / ".codex").resolve()

    def session_root(self) -> Path:
        return self.codex_home() / "sessions"

    def _is_locked(self, session_id: str) -> bool:
        lock_path = self.codex_home() / "thread-writer-locks" / f"{session_id}.lock"
        return lock_path.exists()

    def _sandbox_flags(self, permission: str) -> list[str]:
        if permission == "read-only":
            return ["-s", "read-only"]
        if permission == "write":
            return ["-s", "workspace-write"]
        if permission == "auto":
            return ["--approve-for-me"]
        if permission == "yolo":
            return ["--dangerously-bypass-approvals-and-sandbox"]
        raise ValueError(f"Unsupported permission mode: {permission}")

    def build_command(self, req: RunRequest) -> CommandSpec:
        binary = self.require_binary()
        argv: list[str] = [binary, "exec", "-C", req.workdir]
        argv.extend(self._sandbox_flags(req.permission))
        for extra_dir in req.add_dirs:
            argv.extend(["--add-dir", extra_dir])

        sub_flags: list[str] = []
        if req.model:
            sub_flags.extend(["-m", req.model])
        if req.effort:
            sub_flags.extend(["-c", "model_reasoning_effort=" + json.dumps(req.effort)])
        if not req.is_git_repo:
            sub_flags.append("--skip-git-repo-check")
        if req.output_schema:
            sub_flags.extend(["--output-schema", req.output_schema])
        sub_flags.append("--json")
        if req.last_message_file:
            sub_flags.extend(["-o", req.last_message_file])
        if req.extra_args:
            sub_flags.extend(req.extra_args)

        if req.action == "start":
            argv.extend(sub_flags)
            argv.append("-")
            return CommandSpec(argv=argv, stdin_text=req.prompt, fork_mode=None)

        if req.action == "fork":
            if not req.session_id:
                raise ValueError("Codex fork requires source session_id")
            argv.append("fork")
            argv.extend(sub_flags)
            argv.extend([req.session_id, "-"])
            return CommandSpec(argv=argv, stdin_text=req.prompt, fork_mode="native")

        if req.action == "resume":
            if not req.session_id:
                raise ValueError("Codex resume requires session_id")
            argv.append("resume")
            argv.extend(sub_flags)
            argv.extend([req.session_id, "-"])
            return CommandSpec(argv=argv, stdin_text=req.prompt, fork_mode=None)

        raise ValueError(f"Unsupported action for codex: {req.action}")

    @staticmethod
    def _rollout_id(path: Path) -> str | None:
        match = _ROLLOUT_ID.search(path.stem)
        if match and (path.stem.startswith("rollout-") or match.start() == 0):
            return match.group().lower()
        return None

    def _read_rollout(self, path: Path, *, include_messages: bool = False,
                      last_turns: int = 20, max_chars: int = 12000) -> tuple[SessionTranscript, int | None] | None:
        # A fork can copy its ancestors' session_meta and turn_context records.
        file_id = self._rollout_id(path)
        meta_id: str | None = None
        first_meta_id: str | None = None
        cwd: str | None = None
        directories: dict[str, str] = {}
        created_at: str | None = None
        title: str | None = None
        title_offset: int | None = None
        extra: dict[str, Any] = {}
        responses = MessageWindow(last_turns, max_chars)
        events = MessageWindow(last_turns, max_chars)
        try:
            with path.open("rb", buffering=_SCAN_BLOCK) as fp:
                offset = 0
                while True:
                    position = offset
                    line, size = _rollout_line(fp, need_messages=include_messages or title is None)
                    if not size:
                        break
                    offset += size
                    if not line:
                        continue
                    try:
                        obj = _rollout_json(line)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict) or not isinstance(obj.get("payload"), dict):
                        continue
                    kind, payload, ts = obj.get("type"), obj["payload"], obj.get("timestamp")
                    if kind in ("session_meta", "turn_context"):
                        directory = payload.get("cwd")
                        if isinstance(directory, str) and "\0" not in directory and Path(directory).is_absolute():
                            if directory not in directories:
                                directories[directory] = os.path.realpath(directory)
                            cwd = directories[directory]
                        if kind == "session_meta":
                            recorded_id = payload.get("id") or payload.get("session_id")
                            if isinstance(recorded_id, str) and recorded_id:
                                meta_id = recorded_id.lower() if _ROLLOUT_ID.fullmatch(recorded_id) else recorded_id
                                first_meta_id = first_meta_id or meta_id
                            if not file_id or meta_id == file_id:
                                created_at = payload.get("timestamp") or ts or created_at
                                extra.update({key: payload[key] for key in ("cli_version", "source", "forked_from_id")
                                              if payload.get(key)})
                        continue

                    if title and not include_messages:
                        continue
                    message = _rollout_message(obj)
                    if message:
                        if not title and message.role == "user":
                            title = message.text[:100].splitlines()[0]
                            title_offset = position
                        if include_messages:
                            window = responses if kind == "response_item" else events
                            window.append(message)
            mtime = path.stat().st_mtime
        except OSError:
            return None

        sid = file_id or meta_id
        if not sid:
            return None
        if first_meta_id and first_meta_id != sid:
            extra["origin_session_id"] = first_meta_id
        extra["workspace_paths"] = list(dict.fromkeys(directories.values()))
        info = SessionInfo(
            agent=self.name, session_id=sid, cwd=cwd, created_at=created_at,
            updated_at=datetime.fromtimestamp(mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            title=title, source_path=str(path), locked=self._is_locked(sid), extra=extra,
        )
        return (responses if responses.total else events).transcript(info), title_offset

    def _find_session_file(self, session_id: str) -> Path | None:
        root = self.session_root()
        if not session_id or not root.is_dir():
            return None
        matches: dict[str, Path] = {}
        for path in sorted(root.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True):
            sid = self._rollout_id(path)
            if not sid:
                transcript = self._read_rollout(path)
                if transcript is None:
                    continue
                sid = transcript[0].info.session_id
            prefix = session_id.lower() if _ROLLOUT_ID.fullmatch(sid) else session_id
            if sid == prefix:
                return path
            if sid.startswith(prefix):
                matches.setdefault(sid, path)
        if len(matches) > 1:
            raise ValueError(f"Ambiguous Codex session prefix '{session_id}'. Use a full session ID.")
        return next(iter(matches.values()), None)

    def resolve_session_id(self, session_id: str) -> str:
        if _ROLLOUT_ID.fullmatch(session_id):
            return session_id.lower()
        path = self._find_session_file(session_id)
        if path:
            sid = self._rollout_id(path)
            if sid:
                return sid
            transcript = self._read_rollout(path)
            if transcript:
                return transcript[0].info.session_id
        return session_id

    def history_size(self, session_id: str, byte_limit: int, turn_limit: int) -> tuple[int, int]:
        # Native rollouts include the exact UUID in their filename. A warning
        # should never force JSON decoding of unrelated historical sessions.
        def count(rows: Iterator[dict]) -> int:
            responses = events = 0
            for row in rows:
                message = _rollout_message(row)
                if message and message.role == "user":
                    if row.get("type") == "event_msg":
                        events += 1
                    else:
                        responses += 1
                    if max(responses, events) >= turn_limit:
                        break
            return max(responses, events)

        if not _ROLLOUT_ID.fullmatch(session_id):
            return 0, 0
        path = next((p for p in self.session_root().rglob(f"*{session_id}.jsonl")
                     if self._rollout_id(p) == session_id), None)
        return jsonl_history_size(path, byte_limit, count)

    def list_sessions(
        self,
        *,
        project_dir: str | None = None,
        limit: int = 20,
    ) -> list[SessionInfo]:
        root = self.session_root()
        if not root.is_dir() or limit <= 0:
            return []
        project = str(Path(project_dir).expanduser().resolve()) if project_dir else None
        cache = RolloutCache(self.cache_home or get_batonrun_home(), root)
        files = []
        for path in root.rglob("*.jsonl"):
            try:
                files.append((path, path.stat()))
            except FileNotFoundError:
                continue
        files.sort(key=lambda item: item[1].st_mtime_ns, reverse=True)
        results: list[SessionInfo] = []
        for path, st in files:
            if len(results) >= limit:
                break
            signature = file_signature(st)
            hit = cache.lookup(path, signature)
            if hit:
                info, title_offset = hit
                if project and project not in info.extra["workspace_paths"]:
                    continue
                if title_offset is not None:
                    try:
                        with path.open("rb") as fp:
                            fp.seek(title_offset)
                            message = _rollout_message(_rollout_json(fp.readline()))
                        if message and message.role == "user":
                            info.title = message.text[:100].splitlines()[0]
                    except (OSError, ValueError, TypeError, AttributeError, OverflowError):
                        pass
                # Another file may have replaced this path since the directory
                # listing, including while its title was being read.
                try:
                    current = file_signature(path.stat())
                except FileNotFoundError:
                    continue
                if current == signature and (title_offset is None or info.title):
                    info.locked = self._is_locked(info.session_id)
                    results.append(info)
                    continue
                signature = current
            scanned = self._read_rollout(path)
            if scanned is None:
                continue
            transcript, title_offset = scanned
            try:
                if file_signature(path.stat()) == signature:
                    cache.remember(path, signature, transcript.info, title_offset)
            except FileNotFoundError:
                continue
            if not project or project in transcript.info.extra["workspace_paths"]:
                results.append(transcript.info)
        cache.save({os.fsencode(path) for path, _ in files})
        return results

    def read_session(
        self,
        session_id: str,
        *,
        last_turns: int = 20,
        max_chars: int = 12000,
    ) -> SessionTranscript | None:
        path = self._find_session_file(session_id)
        if path is None:
            return None
        result = self._read_rollout(path, include_messages=True, last_turns=last_turns, max_chars=max_chars)
        return result[0] if result else None
