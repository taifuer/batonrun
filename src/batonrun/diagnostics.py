"""Local state permission checks and native CLI authentication diagnostics."""
from __future__ import annotations

import json
import re
import stat
import subprocess
from pathlib import Path
from typing import Any


_AUTH_COMMANDS = {
    "codex": ["login", "status"],
    "claude": ["auth", "status", "--json"],
    "opencode": ["auth", "list", "--format", "json"],
    "agy": ["usage", "--json"],
}


def storage_permissions(home: Path) -> dict[str, Any]:
    """Inspect modes on managed paths, without opening logs or traversing worktrees."""
    examples = []
    checked = issue_count = 0

    def issue(path: Path, detail: str) -> None:
        nonlocal issue_count
        issue_count += 1
        if len(examples) < 10:
            examples.append({"path": str(path.relative_to(home)), "detail": detail})

    def inspect(path: Path) -> int:
        nonlocal checked
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            return 0
        except OSError as exc:
            issue(path, exc.strerror or "Cannot inspect")
            return 0
        checked += 1
        if stat.S_ISLNK(mode):
            issue(path, "symbolic link")
        elif mode & 0o077:
            issue(path, format(stat.S_IMODE(mode), "04o"))
        return mode

    def children(path: Path) -> list[Path]:
        try:
            return list(path.iterdir())
        except OSError as exc:
            issue(path, exc.strerror or "Cannot list directory")
            return []

    def logs(directory: Path) -> None:
        for item in children(directory):
            if item.name.startswith("turn-"):
                inspect(item)
            elif item.name.startswith("retry-") and stat.S_ISDIR(inspect(item)):
                for retry_file in children(item):
                    if retry_file.name.startswith("turn-"):
                        inspect(retry_file)

    if stat.S_ISDIR(inspect(home)):
        for suffix in ("", "-wal", "-shm", "-journal"):
            inspect(home / ("state.db" + suffix))
        for name in ("logs", "locks", "worktrees", "cache"):
            directory = home / name
            if not stat.S_ISDIR(inspect(directory)):
                continue
            for entry in children(directory):
                if name in ("logs", "worktrees") and re.fullmatch(r"t_[0-9a-f]{8}", entry.name):
                    if stat.S_ISDIR(inspect(entry)) and name == "logs":
                        logs(entry)
                elif name == "locks" and entry.name.endswith((".lock", ".owner")):
                    inspect(entry)
                elif name == "cache" and entry.name.startswith("codex-sessions-v1.sqlite3"):
                    inspect(entry)
    status = "review" if issue_count else ("ok" if checked else "not_created")
    return {"status": status, "checked": checked, "issue_count": issue_count, "examples": examples}


def probe_auth(agent: str, binary: str | None) -> dict[str, Any]:
    args = _AUTH_COMMANDS[agent]
    result: dict[str, Any] = {"status": "unknown", "check": " ".join(args)}
    if not binary:
        return result
    try:
        proc = subprocess.run([binary, *args], stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, errors="replace", timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return result
    # Even status commands may emit account identifiers or a partial key. Only
    # recognized states and the exit code leave this function.
    result["exit_code"] = proc.returncode
    if agent == "codex":
        lines = (proc.stdout + "\n" + proc.stderr).lower().splitlines()
        if any(line.strip().startswith("not logged in") for line in lines):
            result["status"] = "not_logged_in"
        elif proc.returncode == 0 and any(line.strip().startswith("logged in") for line in lines):
            result["status"] = "logged_in"
        return result
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return result
    if agent == "claude" and isinstance(data, dict) and isinstance(data.get("loggedIn"), bool):
        result["status"] = "logged_in" if data["loggedIn"] else "not_logged_in"
    elif agent == "opencode" and proc.returncode == 0 and isinstance(data, list):
        result["status"] = "credentials_configured" if data else "no_saved_credentials"
    elif agent == "agy" and proc.returncode == 0 and isinstance(data, dict):
        if str(data.get("status", "")).upper() == "SUCCESS":
            result["status"] = "quota_available"
    return result
