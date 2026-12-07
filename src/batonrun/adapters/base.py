"""Abstract adapter interface and shared helpers for agent CLIs."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from batonrun.models import (
    AgentDoctorInfo,
    PERMISSION_MODES,
    ParsedOutput,
    RunRequest,
    SessionInfo,
    SessionMessage,
    SessionTranscript,
)


@dataclass
class CommandSpec:
    argv: list[str]
    stdin_text: str | None = None
    fork_mode: str | None = None  # "native" | "context_seeded" | None


def iter_json_lines(text: str) -> Iterator[dict[str, Any]]:
    """Yield JSON objects from NDJSON output, tolerating stray non-JSON lines."""
    for raw in text.split("\n"):
        line = raw.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(obj, dict):
            yield obj


def activity_preview(text: str) -> str:
    line = " ".join(text.split())
    return line if len(line) <= 160 else line[:159] + "…"


def jsonl_history_size(path: Path | None, budget: int, count_turns: Callable[[Iterator[dict]], int]) -> tuple[int, int]:
    if path is None:
        return 0, 0
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if size > budget:
            return size, 0
        data = stream.read(budget + 1)  # Bound reads even if a live session grows after fstat.
    return len(data), count_turns(iter_json_lines(data.decode("utf-8", "replace")))


class OutputParser:
    """Reduce a single worker's JSONL stream as each complete event arrives."""

    def __init__(self) -> None:
        self.parsed = ParsedOutput()
        self.last_activity = ""
        self.final_reply_seen = False
        self.tools_completed = 0
        self._active_tools: dict[str, tuple[str, float]] = {}
        self._finished_tools: set[str] = set()
        self.last_tool_completed_at: float | None = None
        self.reconnect_count = 0
        self._showing_message = False

    def report_model(self, source: str, model: object = None, effort: object = None) -> None:
        settings = self.parsed.model_settings
        if isinstance(model, str) and model.strip():
            settings = replace(settings, effective_model=model.strip(), effective_model_source=source)
        if isinstance(effort, str) and effort.strip():
            settings = replace(settings, effective_effort=effort.strip(), effective_effort_source=source)
        self.parsed.model_settings = settings

    def refresh_model(self, *, final: bool = False) -> None:
        """Optionally pick up model metadata written outside the native event stream."""

    @property
    def current_tool(self) -> str | None:
        return next(reversed(self._active_tools.values()), (None, None))[0]

    @property
    def current_tool_started_at(self) -> float | None:
        return next(reversed(self._active_tools.values()), (None, None))[1]

    def tool(self, tool_id: object, name: str, *, finished: bool) -> None:
        label = " ".join(name[:400].split())
        key = str(tool_id if tool_id is not None else label)
        self._showing_message = False
        if finished:
            if tool_id is not None:
                if key in self._finished_tools:
                    return
                self._finished_tools.add(key)
            previous = self._active_tools.pop(key, None)
            self.tools_completed += 1
            self.last_tool_completed_at = time.monotonic()
            self.last_activity = f"Finished {previous[0] if previous else label}"
        else:
            self._finished_tools.discard(key)
            previous = self._active_tools.get(key)
            self._active_tools[key] = (label, previous[1] if previous else time.time())
            self.last_activity = f"Running {label}"

    def message(self, text: str, *, delta: bool = False) -> None:
        preview = self.last_activity + text[-400:] if delta and self._showing_message else text[-400:]
        self.last_activity = preview[-400:]
        self._showing_message = True

    def feed(self, line: str) -> None:
        for event in iter_json_lines(line):
            self.parsed.event_count += 1
            self.event(event)

    def event(self, event: dict[str, Any]) -> None:
        raise NotImplementedError

    def stderr_line(self, line: str) -> None:
        pass

    def classify_exit(self, successful_exit: bool) -> None:
        """Resolve provider diagnostics that depend on the native process outcome."""

    def finish(
        self, stdout: str, stderr: str, *, last_message_file: Path | None = None,
        stdout_log: Path | None = None, stderr_log: Path | None = None,
    ) -> ParsedOutput:
        if not self.parsed.event_count:
            # Some older CLIs emit a single, pretty-printed JSON result.
            # Plain stdout is itself their final reply and may exceed the captured tail.
            if stdout_log and stdout_log.is_file():
                stdout = stdout_log.read_text(encoding="utf-8", errors="replace")
            try:
                event = json.loads(stdout) if stdout.lstrip().startswith("{") else None
            except (ValueError, RecursionError):
                event = None
            if isinstance(event, dict):
                self.parsed.event_count = 1
                self.event(event)
            else:
                self.parsed.final_message = stdout.strip()
        self.finish_reply(stderr, stderr_log, last_message_file)
        return self.parsed

    def finish_reply(self, stderr: str, stderr_log: Path | None, last_message_file: Path | None) -> None:
        pass


def _log_window(path: str | Path | None, limit: int, *, complete_lines: bool = True) -> tuple[list[str], float, bool]:
    if not path:
        return [], 0.0, False
    try:
        with Path(path).open("rb") as stream:
            stat = os.fstat(stream.fileno())
            start = max(0, stat.st_size - limit)
            stream.seek(max(0, start - 1))
            data = stream.read(limit + 1)
            if start:
                data = data.partition(b"\n")[2] if complete_lines else data[1:]
    except FileNotFoundError:
        return [], 0.0, False
    return data.decode("utf-8", "replace").split("\n"), stat.st_mtime if stat.st_size else 0.0, bool(start)


def read_progress(agent: str, stdout_log: str | Path | None, stderr_log: str | Path | None = None) -> dict[str, Any]:
    """Summarize the recent log window. Tool and event counts refer to that window."""
    from batonrun.adapters import SUPPORTED_AGENTS, get_adapter

    structured = agent in SUPPORTED_AGENTS
    lines, stdout_time, clipped = _log_window(stdout_log, 64 * 1024, complete_lines=structured)
    errors, stderr_time, stderr_clipped = _log_window(stderr_log, 4096, complete_lines=False)
    latest = max(stdout_time, stderr_time)
    timestamp = datetime.fromtimestamp(latest, timezone.utc).isoformat() if latest else None
    progress: dict[str, Any] = dict(last_activity="", last_activity_at=timestamp, current_tool=None,
                                     tools_completed=0, events_seen=0, reconnect_count=0, truncated=clipped or stderr_clipped)
    stderr_last = next((line[-400:] for line in reversed(errors) if line.strip()), "")
    if not structured:
        stdout_last = next((line[-400:] for line in reversed(lines) if line.strip()), "")
        last = stderr_last if stderr_last and stderr_time > stdout_time else stdout_last or stderr_last
        progress["last_activity"] = activity_preview(last)
        return progress
    parser = get_adapter(agent).output_parser()
    for line in lines:
        parser.feed(line)
    for line in errors:
        parser.stderr_line(line)
    progress.update(last_activity=activity_preview(parser.last_activity.strip() or stderr_last), current_tool=parser.current_tool,
                    tools_completed=parser.tools_completed, events_seen=parser.parsed.event_count,
                    reconnect_count=parser.reconnect_count)
    return progress


def trim_messages(
    messages: list[SessionMessage],
    *,
    last_turns: int = 20,
    max_chars: int = 12000,
) -> tuple[list[SessionMessage], bool]:
    """Keep the most recent messages within turn and character budgets."""
    if not messages:
        return [], False
    truncated = False
    sliced = messages
    if last_turns > 0 and len(sliced) > last_turns * 2:
        sliced = sliced[-(last_turns * 2) :]
        truncated = True

    marker = "...[earlier text truncated]\n"
    if max_chars > 0:
        kept_rev: list[SessionMessage] = []
        used = 0
        for msg in reversed(sliced):
            txt = msg.text
            if not txt.strip():
                continue
            remaining = max_chars - used
            if remaining <= 0:
                truncated = True
                break
            if len(txt) > remaining:
                body = txt.rstrip()
                if len(body) <= remaining:
                    clipped = body
                elif remaining > len(marker):
                    clipped = marker + body[-(remaining - len(marker)) :]
                else:
                    clipped = body[-remaining:]
                kept_rev.append(
                    SessionMessage(
                        role=msg.role,
                        text=clipped,
                        timestamp=msg.timestamp,
                        phase=msg.phase,
                    )
                )
                truncated = True
                if len(body) <= remaining:
                    used += len(body)
                    continue
                break
            kept_rev.append(msg)
            used += len(txt)
        sliced = list(reversed(kept_rev))

    return sliced, truncated


class MessageWindow:
    """Keep the requested suffix as the reader streams nonempty, stripped messages."""

    def __init__(self, last_turns: int, max_chars: int) -> None:
        self.limit = last_turns * 2
        self.max_chars = max_chars
        self.total = 0
        self._messages: deque[SessionMessage] = deque()
        self._chars = 0
        self._clipped = False

    def append(self, msg: SessionMessage) -> None:
        self.total += 1
        if self.max_chars > 0 and len(msg.text) > self.max_chars:
            clipped, _ = trim_messages([msg], max_chars=self.max_chars)
            msg = clipped[0]
            self._clipped = True
        self._messages.append(msg)
        self._chars += len(msg.text)
        while (self.limit > 0 and len(self._messages) > self.limit) or (
            self.max_chars > 0 and self._chars - len(self._messages[0].text) >= self.max_chars
        ):
            self._chars -= len(self._messages.popleft().text)

    def transcript(self, info: SessionInfo) -> SessionTranscript:
        kept, clipped = trim_messages(list(self._messages), last_turns=0, max_chars=self.max_chars)
        return SessionTranscript(info=info, messages=kept, total_messages=self.total,
                                 truncated=self._clipped or clipped or len(kept) < self.total)


def format_transcript_markdown(transcript: SessionTranscript) -> str:
    """Render a clean Markdown digest of a session for human or Leader consumption."""
    info = transcript.info
    lines: list[str] = [
        f"# Session Digest ({info.agent})",
        f"- **session_id**: `{info.session_id}`",
    ]
    if info.cwd:
        lines.append(f"- **cwd**: `{info.cwd}`")
    if info.updated_at:
        lines.append(f"- **updated_at**: `{info.updated_at}`")
    if info.locked:
        lines.append("- **locked**: `true` (active writer lock detected; prefer `fork` over direct `resume`)")
    if info.source_path:
        lines.append(f"- **source**: `{info.source_path}`")
    if info.extra.get("history_warning"):
        lines.append(f"- **history warning**: {info.extra['history_warning']}")
    lines.append(
        f"- **messages**: showing {len(transcript.messages)} of {transcript.total_messages}"
        + (" (truncated)" if transcript.truncated else "")
    )
    lines.append("")

    for idx, msg in enumerate(transcript.messages, 1):
        role_label = "User" if msg.role == "user" else "Assistant"
        meta = f" ({msg.timestamp})" if msg.timestamp else ""
        lines.append(f"## [{idx}] {role_label}{meta}")
        lines.append(msg.text.strip())
        lines.append("")

    return "\n".join(lines).strip() + "\n"


def build_context_seed_prompt(transcript: SessionTranscript | str, new_prompt: str) -> str:
    """Build the first prompt of a new session from a transcript or a reviewed summary."""
    digest = format_transcript_markdown(transcript) if isinstance(transcript, SessionTranscript) else transcript
    return (
        "You are continuing work branched (context-seeded fork) from a prior conversation.\n"
        "Treat the digest below as prior context and decisions; do not assume the original "
        "conversation was modified.\n\n"
        "<PRIOR_SESSION_DIGEST>\n"
        f"{digest}"
        "</PRIOR_SESSION_DIGEST>\n\n"
        "<NEW_TASK>\n"
        f"{new_prompt.strip()}\n"
        "</NEW_TASK>\n"
    )


class BaseAdapter(ABC):
    cache_home: Path | None = None
    name: str
    default_binary: str
    env_binary_var: str
    supports_native_fork: bool = True
    supported_permissions = PERMISSION_MODES
    output_parser: type[OutputParser]

    def run_parser(self, workdir: Path, stdin_text: str | None) -> OutputParser:
        return self.output_parser()

    def validate_permission(self, permission: str) -> None:
        if permission not in self.supported_permissions:
            raise ValueError(f"{self.name} does not support --permission {permission}. "
                             f"Supported modes: {', '.join(self.supported_permissions)}.")

    def resolve_session_id(self, session_id: str) -> str:
        return session_id

    def configured_binary(self) -> str:
        return os.environ.get(self.env_binary_var) or self.default_binary

    def resolve_binary(self) -> str | None:
        raw = self.configured_binary()
        if os.path.sep in raw:
            p = Path(raw).expanduser()
            return str(p) if p.is_file() and os.access(p, os.X_OK) else None
        return shutil.which(raw)

    def require_binary(self) -> str:
        resolved = self.resolve_binary()
        if not resolved:
            raise RuntimeError(
                f"CLI binary for '{self.name}' not found (looked for '{self.configured_binary()}'). "
                f"Install it or set {self.env_binary_var}."
            )
        return resolved

    @abstractmethod
    def session_root(self) -> Path:
        ...

    def probe_version(self, binary_path: str) -> tuple[str | None, str | None]:
        try:
            proc = subprocess.run(
                [binary_path, "--version"],
                capture_output=True,
                text=True,
                timeout=8,
                errors="replace",
            )
            combined = "\n".join(
                line.strip()
                for line in (proc.stdout + "\n" + proc.stderr).splitlines()
                if line.strip() and not line.strip().startswith("WARNING:")
            )
            first_line = combined.splitlines()[0] if combined else None
            if proc.returncode == 0:
                return first_line, None
            return first_line, f"exit {proc.returncode}"
        except Exception as exc:
            return None, str(exc)

    def doctor(self) -> AgentDoctorInfo:
        binary_cfg = self.configured_binary()
        resolved = self.resolve_binary()
        sroot = self.session_root()
        if not resolved:
            return AgentDoctorInfo(
                agent=self.name,
                binary=binary_cfg,
                resolved_path=None,
                available=False,
                supports_native_fork=self.supports_native_fork,
                session_dir=str(sroot),
                session_dir_exists=sroot.exists(),
                error="binary not found in PATH",
            )
        version, err = self.probe_version(resolved)
        return AgentDoctorInfo(
            agent=self.name,
            binary=binary_cfg,
            resolved_path=resolved,
            available=err is None,
            version=version,
            supports_native_fork=self.supports_native_fork,
            session_dir=str(sroot),
            session_dir_exists=sroot.exists(),
            error=err,
        )

    @abstractmethod
    def build_command(self, req: RunRequest) -> CommandSpec:
        ...

    def parse_output(
        self,
        stdout: str,
        stderr: str,
        *,
        last_message_file: Path | None = None,
        exit_code: int = 0,
    ) -> ParsedOutput:
        parser = self.output_parser()
        parser.feed(stdout)
        for line in stderr.splitlines():
            parser.stderr_line(line)
        parsed = parser.finish(stdout, stderr, last_message_file=last_message_file)
        parser.classify_exit(exit_code == 0)
        return parsed

    def history_size(self, session_id: str, byte_limit: int, turn_limit: int) -> tuple[int, int]:
        """Return bytes and/or user turns where native storage provides a cheap estimate."""
        return 0, 0

    @abstractmethod
    def list_sessions(
        self,
        *,
        project_dir: str | None = None,
        limit: int = 20,
    ) -> list[SessionInfo]:
        ...

    @abstractmethod
    def read_session(
        self,
        session_id: str,
        *,
        last_turns: int = 20,
        max_chars: int = 12000,
    ) -> SessionTranscript | None:
        ...
