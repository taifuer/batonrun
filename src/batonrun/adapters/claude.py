"""Adapter for Anthropic Claude Code CLI (`claude`)."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from batonrun.adapters.base import BaseAdapter, CommandSpec, MessageWindow, OutputParser, jsonl_history_size
from batonrun.models import RunRequest, SessionInfo, SessionMessage, SessionTranscript


def _extract_claude_content(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            txt = block.get("text")
            if isinstance(txt, str) and txt.strip():
                parts.append(txt.strip())
    return "\n\n".join(parts).strip()


class ClaudeOutput(OutputParser):
    def __init__(self) -> None:
        super().__init__()
        self._assistant_text = ""

    def event(self, event: dict[str, Any]) -> None:
        sid = event.get("session_id")
        if isinstance(sid, str) and sid.strip():
            self.parsed.session_id = sid.strip()
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init" and not event.get("parent_tool_use_id"):
            self.report_model("claude.system.init", event.get("model"), event.get("effort"))
        if kind in ("assistant", "user"):
            msg = event.get("message")
            if not isinstance(msg, dict):
                return
            content = msg.get("content")
            top_level = not event.get("parent_tool_use_id")
            public = kind == "assistant" and top_level and msg.get("model") != "<synthetic>"
            if kind == "assistant":
                if public:
                    self.report_model("claude.assistant.message", msg.get("model"), msg.get("effort"))
                text = _extract_claude_content(content)
                if text:
                    self._assistant_text = text
                    if public and isinstance(content, str):
                        self.message(text)
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if public and block.get("type") == "text" and isinstance(block.get("text"), str):
                        self.message(block["text"])
                    elif block.get("type") == "tool_use":
                        self.tool(block.get("id"), str(block.get("name") or "tool"), finished=False, confirm_message=top_level)
                    elif block.get("type") == "tool_result":
                        name = block.get("name")
                        self.tool(block.get("tool_use_id"), name if isinstance(name, str) else None,
                                  finished=True, success=not block.get("is_error"), confirm_message=top_level)
        elif kind == "result" or (not kind and "result" in event):
            self._pending_message = ""
            reply = event.get("result")
            if isinstance(reply, str) and reply.strip():
                self.parsed.final_message = reply.strip()
                self.final_reply_seen = True
                self.message(reply, intermediate=False)
            if event.get("is_error"):
                self.parsed.errors.append(str(reply or event.get("error") or "claude returned is_error=true"))
            if isinstance(event.get("usage"), dict):
                self.parsed.usage = event["usage"]
            cost = event.get("total_cost_usd")
            if isinstance(cost, (int, float)):
                self.parsed.cost_usd = float(cost)
                self.parsed.usage = {**self.parsed.usage, "total_cost_usd": float(cost)}
            denials = event.get("permission_denials")
            if isinstance(denials, list) and denials:
                self.parsed.warnings.append(f"Claude reported {len(denials)} permission denial(s)")

    def finish_reply(self, stderr: str, stderr_log: Path | None, last_message_file: Path | None) -> None:
        if not self.parsed.final_message:
            self.parsed.final_message = self._assistant_text


class ClaudeAdapter(BaseAdapter):
    output_parser = ClaudeOutput
    name = "claude"
    default_binary = "claude"
    env_binary_var = "BATONRUN_CLAUDE_BIN"
    supports_native_fork = True

    def claude_home(self) -> Path:
        env = os.environ.get("CLAUDE_CONFIG_DIR")
        if env:
            return Path(env).expanduser().resolve()
        return (Path.home() / ".claude").resolve()

    def session_root(self) -> Path:
        return self.claude_home() / "projects"

    def _permission_flags(self, permission: str) -> list[str]:
        if permission == "read-only":
            return ["--permission-mode", "plan"]
        if permission == "write":
            return ["--permission-mode", "acceptEdits"]
        if permission == "auto":
            return ["--permission-mode", "auto"]
        if permission == "yolo":
            return ["--permission-mode", "bypassPermissions", "--dangerously-skip-permissions"]
        raise ValueError(f"Unsupported permission mode: {permission}")

    def build_command(self, req: RunRequest) -> CommandSpec:
        binary = self.require_binary()
        argv: list[str] = [
            binary,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
        ]
        argv.extend(self._permission_flags(req.permission))

        fork_mode: str | None = None
        if req.action == "fork":
            if not req.session_id:
                raise ValueError("Claude fork requires source session_id")
            argv.extend(["--resume", req.session_id, "--fork-session"])
            fork_mode = "native"
        elif req.action == "resume":
            if not req.session_id:
                raise ValueError("Claude resume requires session_id")
            argv.extend(["--resume", req.session_id])
        elif req.action != "start":
            raise ValueError(f"Unsupported action for claude: {req.action}")

        if req.model:
            argv.extend(["--model", req.model])
        if req.effort:
            argv.extend(["--effort", req.effort])
        if req.add_dirs:
            argv.extend(["--add-dir", *req.add_dirs])
        if req.output_schema:
            schema_val = req.output_schema
            p = Path(schema_val)
            if p.is_file():
                schema_val = p.read_text(encoding="utf-8").strip()
            argv.extend(["--json-schema", schema_val])
        if req.extra_args:
            argv.extend(req.extra_args)

        return CommandSpec(argv=argv, stdin_text=req.prompt, fork_mode=fork_mode)

    def _parse_session_info(self, path: Path) -> SessionInfo | None:
        sid = path.stem
        cwd: str | None = None
        created_at: str | None = None
        first_user: str | None = None
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fp:
                for idx, line in enumerate(fp):
                    if idx > 80 and cwd and first_user:
                        break
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    if not cwd and obj.get("cwd"):
                        cwd = str(obj["cwd"])
                    if not created_at and obj.get("timestamp"):
                        created_at = str(obj["timestamp"])
                    if obj.get("type") == "user" and not obj.get("isMeta") and not first_user:
                        msg = obj.get("message") or {}
                        if isinstance(msg, dict):
                            txt = _extract_claude_content(msg.get("content"))
                            if txt:
                                first_user = txt.splitlines()[0][:100]
        except OSError:
            return None

        stat = path.stat()
        updated_at = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        return SessionInfo(
            agent=self.name,
            session_id=sid,
            cwd=cwd,
            created_at=created_at,
            updated_at=updated_at,
            title=first_user,
            source_path=str(path),
        )

    def _find_session_file(self, session_id: str) -> Path | None:
        root = self.session_root()
        if not session_id or not root.is_dir():
            return None
        prefix = session_id.casefold()
        files = [p for p in root.rglob("*.jsonl") if p.stem.casefold().startswith(prefix)]
        if not files:
            return None
        exact = [p for p in files if p.stem == session_id] or [p for p in files if p.stem.casefold() == prefix]
        candidates = exact or files
        if len({p.stem for p in candidates}) > 1:
            raise ValueError(f"Ambiguous Claude session prefix '{session_id}'. Use a full session ID.")
        top_level = [p for p in candidates if "subagents" not in p.relative_to(root).parts]
        candidates = top_level or candidates
        return max(candidates, key=lambda p: p.stat().st_mtime)

    def resolve_session_id(self, session_id: str) -> str:
        path = self._find_session_file(session_id)
        return path.stem if path else session_id

    def history_size(self, session_id: str, byte_limit: int, turn_limit: int) -> tuple[int, int]:
        def count(rows: Iterator[dict]) -> int:
            found = 0
            for row in rows:
                msg = row.get("message")
                if (row.get("type") == "user" and not row.get("isMeta") and isinstance(msg, dict)
                        and _extract_claude_content(msg.get("content"))):
                    found += 1
                    if found >= turn_limit:
                        break
            return found

        return jsonl_history_size(self._find_session_file(session_id), byte_limit, count)

    def list_sessions(
        self,
        *,
        project_dir: str | None = None,
        limit: int = 20,
    ) -> list[SessionInfo]:
        root = self.session_root()
        if not root.exists():
            return []
        norm_proj = str(Path(project_dir).expanduser().resolve()) if project_dir else None
        files = [
            p for p in root.rglob("*.jsonl") if "subagents" not in p.parts and not p.name.startswith("agent-")
        ]
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        results: list[SessionInfo] = []
        for path in files:
            if len(results) >= limit:
                break
            info = self._parse_session_info(path)
            if info is None:
                continue
            if norm_proj:
                if not info.cwd:
                    continue
                try:
                    cwd_norm = str(Path(info.cwd).expanduser().resolve())
                except OSError:
                    cwd_norm = info.cwd
                if cwd_norm != norm_proj:
                    continue
            results.append(info)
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
        info = self._parse_session_info(path) or SessionInfo(
            agent=self.name, session_id=session_id, source_path=str(path)
        )
        messages = MessageWindow(last_turns, max_chars)
        with path.open("r", encoding="utf-8", errors="replace") as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                t = obj.get("type")
                if t not in ("user", "assistant") or obj.get("isMeta"):
                    continue
                msg = obj.get("message") or {}
                if not isinstance(msg, dict):
                    continue
                txt = _extract_claude_content(msg.get("content"))
                if txt:
                    messages.append(
                        SessionMessage(role=t, text=txt, timestamp=obj.get("timestamp"))
                    )

        return messages.transcript(info)
