"""Adapter for OpenCode CLI (`opencode`)."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from itertools import groupby
from io import StringIO
from pathlib import Path
from typing import Any

from batonrun.adapters.base import BaseAdapter, CommandSpec, OutputParser, trim_messages
from batonrun.models import RunRequest, SessionInfo, SessionMessage, SessionTranscript


def _timestamp(value: Any) -> str | None:
    if isinstance(value, (int, float)):
        seconds = value / 1000.0 if value > 1e12 else value
        return datetime.fromtimestamp(seconds, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return value if isinstance(value, str) else None


class OpenCodeOutput(OutputParser):
    def __init__(self, database: Path | None = None) -> None:
        super().__init__()
        self._text = StringIO()
        self._database = database
        self._message_id: str | None = None
        self._reported_message: tuple[str, str] | None = None
        self._next_probe = 0.0

    def _model(self, source: str, model: object, provider: object = None, variant: object = None) -> None:
        if isinstance(model, dict):
            provider = model.get("providerID", provider)
            variant = model.get("variant", variant)
            model = model.get("id")
        if isinstance(model, str) and model and isinstance(provider, str) and provider:
            model = f"{provider}/{model}"
        self.report_model(source, model, variant)

    def refresh_model(self, *, final: bool = False) -> None:
        # Headless step events can identify the assistant message without including its model.
        sid = self.parsed.session_id
        if self._database is None or not sid or not self._message_id:
            return
        key = (sid, self._message_id)
        if key == self._reported_message or (not final and time.monotonic() < self._next_probe):
            return
        self._next_probe = time.monotonic() + 2
        try:
            with closing(sqlite3.connect(self._database.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
                row = db.execute("""SELECT json_extract(data, '$.model.id'), json_extract(data, '$.model.providerID'),
                    json_extract(data, '$.model.variant') FROM session_message
                    WHERE session_id=? AND id=? AND type='assistant'""", key).fetchone()
        except (sqlite3.Error, OSError):
            return
        if row and row[0]:
            self._model("opencode.session_message", *row)
            self._reported_message = key

    def event(self, event: dict[str, Any]) -> None:
        part = event.get("part") if isinstance(event.get("part"), dict) else {}
        sid = event.get("sessionID") or event.get("session_id")
        if not sid and not self.parsed.session_id:
            sid = part.get("sessionID")
        if isinstance(sid, str) and sid.strip():
            self.parsed.session_id = sid.strip()

        kind = event.get("type")
        if (kind in ("step_start", "step_finish", "text") and isinstance(part.get("messageID"), str)
                and part.get("sessionID", self.parsed.session_id) == self.parsed.session_id):
            self._message_id = part["messageID"]
        if kind == "message.updated":
            props = event.get("properties")
            info = props.get("info") if isinstance(props, dict) else None
            if (isinstance(info, dict) and info.get("role") == "assistant"
                    and (not self.parsed.session_id or info.get("sessionID", self.parsed.session_id) == self.parsed.session_id)):
                self._model("opencode.message.updated", info.get("model") or info.get("modelID"),
                            info.get("providerID"), info.get("variant"))
        elif kind in ("step_start", "step_finish"):
            self._model(f"opencode.{kind}", part.get("model"), part.get("providerID"), part.get("variant"))
        if kind == "text":
            text = part.get("text") or event.get("text")
            if isinstance(text, str):
                self._text.write(text)
                if (not part.get("ignored") and not part.get("synthetic") and part.get("type", "text") == "text"
                        and part.get("role", event.get("role", "assistant")) == "assistant"):
                    self.message(text, delta=True, key=(part.get("messageID"), part.get("id")))
        elif kind == "tool_use":
            state = part.get("state") or {}
            status = state.get("status") if isinstance(state, dict) else None
            metadata = state.get("metadata") if isinstance(state, dict) else None
            code = metadata.get("exit") if isinstance(metadata, dict) else None
            self.tool(part.get("callID") or part.get("id"), str(part.get("tool") or "tool"),
                      finished=status in ("completed", "error", "cancelled", "canceled"),
                      success=status == "completed" and not state.get("error") and code in (None, 0),
                      new_start=False)
        elif kind == "step_finish":
            tokens = part.get("tokens") or event.get("tokens")
            if isinstance(tokens, dict):
                self.parsed.usage.update(tokens)
            cost = part.get("cost", event.get("cost"))
            if isinstance(cost, (int, float)):
                self.parsed.cost_usd = (self.parsed.cost_usd or 0.0) + float(cost)
                self.parsed.usage["cost_usd"] = self.parsed.cost_usd
            self.final_reply_seen = part.get("reason") in ("stop", "end_turn") and self._text.tell() > 0
            if self.final_reply_seen:
                self._pending_message = ""
        elif kind == "error":
            self.parsed.errors.append(str(event.get("error") or event.get("message") or event))

    def finish_reply(self, stderr: str, stderr_log: Path | None, last_message_file: Path | None) -> None:
        if self._text.tell():
            self.parsed.final_message = self._text.getvalue().strip()


class OpenCodeAdapter(BaseAdapter):
    output_parser = OpenCodeOutput
    name = "opencode"
    default_binary = "opencode"
    env_binary_var = "BATONRUN_OPENCODE_BIN"
    supports_native_fork = True
    # OpenCode's configurable plan agent can still write plan files and use shell tools.
    supported_permissions = ("write", "auto", "yolo")

    def run_parser(self, workdir: Path, stdin_text: str | None) -> OpenCodeOutput:
        return OpenCodeOutput(self.data_dir() / "opencode.db")

    def resolve_binary(self) -> str | None:
        candidate = super().resolve_binary()
        if candidate or os.environ.get(self.env_binary_var):
            return candidate
        installed = Path.home() / ".opencode" / "bin" / "opencode"
        return str(installed) if installed.is_file() and os.access(installed, os.X_OK) else None

    def data_dir(self) -> Path:
        env = os.environ.get("OPENCODE_DATA_DIR")
        if env:
            return Path(env).expanduser().resolve()
        xdg = os.environ.get("XDG_DATA_HOME")
        base = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "share")
        return (base / "opencode").resolve()

    def session_root(self) -> Path:
        data = self.data_dir()
        database = data / "opencode.db"
        return database if database.is_file() else data / "storage" / "session"

    def build_command(self, req: RunRequest) -> CommandSpec:
        self.validate_permission(req.permission)
        binary = self.require_binary()
        argv: list[str] = [binary, "run", "--format", "json"]

        fork_mode: str | None = None
        if req.action == "fork":
            if not req.session_id:
                raise ValueError("opencode fork requires source session_id")
            argv.extend(["--session", req.session_id, "--fork"])
            fork_mode = "native"
        elif req.action == "resume":
            if not req.session_id:
                raise ValueError("opencode resume requires session_id")
            argv.extend(["--session", req.session_id])
        elif req.action != "start":
            raise ValueError(f"Unsupported action for opencode: {req.action}")

        model = req.model
        if req.effort:
            if not model:
                raise ValueError("OpenCode --effort requires --model provider/model to select a variant.")
            name, marker, variant = model.partition("#")
            if marker and variant != req.effort:
                raise ValueError("OpenCode --effort conflicts with the variant in --model.")
            if "#" in req.effort or not req.effort.strip():
                raise ValueError("Invalid OpenCode model variant.")
            model = f"{name}#{req.effort}"
        if model:
            argv.extend(["--model", model])
        if req.permission in ("auto", "yolo"):
            argv.append("--auto")
        if req.extra_args:
            argv.extend(req.extra_args)

        argv.append(req.prompt)
        return CommandSpec(argv=argv, stdin_text=None, fork_mode=fork_mode)

    def _parse_session_file(self, path: Path) -> SessionInfo | None:
        try:
            obj = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(obj, dict):
            return None
        sid = obj.get("id") or path.stem
        cwd = obj.get("directory") or obj.get("cwd")
        title = obj.get("title")
        time_obj = obj.get("time") if isinstance(obj.get("time"), dict) else {}
        created_ts = time_obj.get("created")
        updated_ts = time_obj.get("updated")

        return SessionInfo(
            agent=self.name,
            session_id=str(sid),
            cwd=str(cwd) if cwd else None,
            created_at=_timestamp(created_ts),
            updated_at=_timestamp(updated_ts) or _timestamp(path.stat().st_mtime),
            title=str(title) if title else None,
            source_path=str(path),
        )

    def _sessions(self, project_dir: str | None, prefix: str, limit: int) -> list[SessionInfo]:
        if limit <= 0:
            return []
        project = str(Path(project_dir).expanduser().resolve()) if project_dir else None
        data = self.data_dir()
        database = data / "opencode.db"
        legacy = data / "storage" / "session"
        results: dict[str, SessionInfo] = {}
        if database.is_file():
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_v2'").fetchone():
                    query = """SELECT id, directory, title, time_created, time_updated FROM session_v2
                               WHERE (? IS NULL OR directory = ?) AND instr(id, ?) = 1
                               ORDER BY (id = ?) DESC, time_updated DESC, id LIMIT ?"""
                    for sid, cwd, title, created, updated in db.execute(query, (project, project, prefix, prefix, limit)):
                        results[sid] = SessionInfo(agent=self.name, session_id=sid, cwd=cwd, title=title,
                                                   created_at=_timestamp(created), updated_at=_timestamp(updated),
                                                   source_path=str(database))
                elif not legacy.is_dir() and db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone():
                    raise sqlite3.DatabaseError("Unsupported OpenCode session database: missing session_v2 table")

        files = sorted((p for p in legacy.rglob("*.json") if p.stem.startswith(prefix)),
                       key=lambda p: (p.stem == prefix, p.stat().st_mtime), reverse=True)
        legacy_count = 0
        for path in files:
            info = self._parse_session_file(path)
            if not info or info.session_id in results or not info.session_id.startswith(prefix):
                continue
            if project and (not info.cwd or str(Path(info.cwd).expanduser().resolve()) != project):
                continue
            results[info.session_id] = info
            legacy_count += 1
            if legacy_count == limit:
                break
        return sorted(results.values(), key=lambda s: (s.session_id == prefix, s.updated_at or ""),
                      reverse=True)[:limit]

    def list_sessions(self, *, project_dir: str | None = None, limit: int = 20) -> list[SessionInfo]:
        return self._sessions(project_dir, "", limit)

    def _find_session(self, session_id: str) -> SessionInfo | None:
        matches = self._sessions(None, session_id, 2) if session_id else []
        if len(matches) > 1 and matches[0].session_id != session_id:
            raise ValueError(f"Ambiguous OpenCode session prefix '{session_id}'. Use a full session ID.")
        return matches[0] if matches else None

    def resolve_session_id(self, session_id: str) -> str:
        info = self._find_session(session_id)
        return info.session_id if info else session_id

    def history_size(self, session_id: str, byte_limit: int, turn_limit: int) -> tuple[int, int]:
        database = self.data_dir() / "opencode.db"
        if database.is_file():
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name='session_message'").fetchone():
                    rows = conn.execute("SELECT 1 FROM session_message WHERE session_id=? AND type='user' LIMIT ?",
                                        (session_id, turn_limit)).fetchall()
                    if rows:
                        return 0, len(rows)
        messages = self.data_dir() / "storage" / "message" / session_id
        size = found = 0
        if session_id == Path(session_id).name and messages.is_dir():
            for path in messages.glob("*.json"):
                size += path.stat().st_size
                if size > byte_limit:
                    break
                with path.open("rb") as stream:
                    item = json.loads(stream.read(byte_limit + 1))
                if isinstance(item, dict) and item.get("role") == "user":
                    found += 1
                    if found >= turn_limit:
                        break
        return size, found

    def read_session(
        self,
        session_id: str,
        *,
        last_turns: int = 20,
        max_chars: int = 12000,
    ) -> SessionTranscript | None:
        info = self._find_session(session_id)
        if info is None:
            return None
        database = self.data_dir() / "opencode.db"
        if info.source_path == str(database):
            messages = self._sqlite_messages(database, info.session_id)
        else:
            messages = self._legacy_messages(info.session_id)
        kept, truncated = trim_messages(messages, last_turns=last_turns, max_chars=max_chars)
        return SessionTranscript(info=info, messages=kept, total_messages=len(messages), truncated=truncated)

    def _sqlite_messages(self, database: Path, sid: str) -> list[SessionMessage]:
        # OpenCode 2 stores prompts on user messages and visible replies in ordered text parts.
        query = """
            SELECT id, type, seq, 0 AS ordinal, data FROM session_message
            WHERE session_id=? AND type='user'
            UNION ALL
            SELECT m.id, m.type, m.seq, p.ordinal, p.data FROM session_message m
            JOIN session_part p ON p.session_id=m.session_id AND p.message_id=m.id
            WHERE m.session_id=? AND m.type='assistant' AND p.type='text'
            ORDER BY seq, ordinal
        """
        messages = []
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            for (_, role), rows in groupby(db.execute(query, (sid, sid)), key=lambda row: row[:2]):
                texts = []
                for *_, raw in rows:
                    try:
                        part = json.loads(raw)
                    except (ValueError, TypeError):
                        continue
                    text = part.get("text") if isinstance(part, dict) else None
                    if isinstance(text, str) and text.strip():
                        texts.append(text)
                if texts:
                    messages.append(SessionMessage(role=role, text="\n\n".join(texts)))
        return messages

    def _legacy_messages(self, sid: str) -> list[SessionMessage]:
        storage = self.data_dir() / "storage"
        msg_dir = storage / "message" / sid
        part_root = storage / "part"
        messages: list[SessionMessage] = []

        if msg_dir.is_dir():
            msg_files = sorted(msg_dir.glob("*.json"), key=lambda p: p.stat().st_mtime)
            for mf in msg_files:
                try:
                    mobj = json.loads(mf.read_text(encoding="utf-8", errors="replace"))
                except (OSError, json.JSONDecodeError):
                    continue
                if not isinstance(mobj, dict):
                    continue
                role = mobj.get("role")
                if role not in ("user", "assistant"):
                    continue
                mid = mobj.get("id") or mf.stem
                texts: list[str] = []
                pdir = part_root / str(mid)
                if pdir.is_dir():
                    for pf in sorted(pdir.glob("*.json"), key=lambda p: p.name):
                        try:
                            pobj = json.loads(pf.read_text(encoding="utf-8", errors="replace"))
                        except (OSError, json.JSONDecodeError):
                            continue
                        if isinstance(pobj, dict) and pobj.get("type") == "text":
                            txt = str(pobj.get("text") or "").strip()
                            if txt:
                                texts.append(txt)
                elif isinstance(mobj.get("content"), str) and mobj["content"].strip():
                    texts.append(mobj["content"].strip())
                if texts:
                    messages.append(
                        SessionMessage(role=role, text="\n\n".join(texts))
                    )

        return messages
