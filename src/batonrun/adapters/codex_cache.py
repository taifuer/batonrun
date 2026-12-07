"""Discardable index of rollout metadata for Codex session discovery."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from batonrun.models import SessionInfo
from batonrun.private_files import reserve_database


def file_signature(st: os.stat_result) -> str:
    return f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}:{st.st_ctime_ns}"


class RolloutCache:
    def __init__(self, home: Path, root: Path) -> None:
        self.path = home / "cache" / "codex-sessions-v1.sqlite3"
        self.root = os.fsencode(root)
        self.entries: dict[bytes, tuple[str, str]] = {}
        self.pending: list[tuple[bytes, bytes, str, str]] = []
        try:
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=0.05)) as db:
                self.entries = {path: (signature, metadata) for path, signature, metadata in db.execute(
                    "SELECT path, signature, metadata FROM rollouts WHERE root=?", (self.root,)
                )}
        except (OSError, sqlite3.Error):
            pass

    def lookup(self, path: Path, signature: str) -> tuple[SessionInfo, int | None] | None:
        entry = self.entries.get(os.fsencode(path))
        if not entry or entry[0] != signature:
            return None
        try:
            data = json.loads(entry[1])
            sid = data["session_id"]
            extra = data["extra"]
            offset = data["title_offset"]
            paths = extra["workspace_paths"]
            if not isinstance(sid, str) or not sid or not isinstance(paths, list):
                return None
            if not all(isinstance(item, str) for item in paths):
                return None
            if any(data[key] is not None and not isinstance(data[key], str)
                   for key in ("cwd", "created_at", "updated_at")):
                return None
            if offset is not None and (type(offset) is not int or offset < 0):
                return None
            info = SessionInfo(agent="codex", session_id=sid, cwd=data["cwd"], created_at=data["created_at"],
                               updated_at=data["updated_at"], source_path=str(path), extra=extra)
            return info, offset
        except (ValueError, KeyError, TypeError):
            return None

    def remember(self, path: Path, signature: str, info: SessionInfo, title_offset: int | None) -> None:
        # A Codex title is an excerpt of a user prompt. Retain its location, never
        # the message text. Writer lock status is also intentionally absent.
        data = {"session_id": info.session_id, "cwd": info.cwd, "created_at": info.created_at,
                "updated_at": info.updated_at, "extra": info.extra, "title_offset": title_offset}
        self.pending.append((self.root, os.fsencode(path), signature, json.dumps(data)))

    def save(self, live_paths: set[bytes]) -> None:
        removed = self.entries.keys() - live_paths
        if not self.pending and not removed:
            return
        try:
            self.path.parent.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            reserve_database(self.path)
            with closing(sqlite3.connect(os.fsencode(self.path), timeout=0.05)) as db, db:
                db.execute("""CREATE TABLE IF NOT EXISTS rollouts (
                    root BLOB, path BLOB, signature TEXT NOT NULL, metadata TEXT NOT NULL,
                    PRIMARY KEY (root, path)) WITHOUT ROWID""")
                db.executemany("INSERT OR REPLACE INTO rollouts VALUES (?,?,?,?)", self.pending)
                db.executemany("DELETE FROM rollouts WHERE root=? AND path=? AND signature=?",
                               ((self.root, path, self.entries[path][0]) for path in removed))
        except (OSError, sqlite3.Error):
            pass  # The source rollouts remain authoritative when no cache is writable.
