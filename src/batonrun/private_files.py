"""POSIX creation modes for BatonRun's own state and evidence."""
from __future__ import annotations

import os
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


def private_opener(name: str, flags: int) -> int:
    return os.open(name, flags | os.O_NOFOLLOW, 0o600)


def reserve_database(path: Path) -> None:
    # SQLite derives its journal and WAL modes from the main database.
    try:
        path.touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        pass


@contextmanager
def native_reply_file(path: Path) -> Iterator[None]:
    # Codex opens its own -o file. Reserve it before dispatch and preserve a
    # nonempty reply if the worker fails after writing it.
    path.touch(mode=0o600, exist_ok=False)
    try:
        yield
    finally:
        try:
            with open(path, "rb", opener=private_opener) as reply:
                info = os.fstat(reply.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise OSError("Expected a regular worker reply file with one link")
                if not info.st_size:
                    path.unlink()
                elif info.st_mode & 0o077:
                    os.fchmod(reply.fileno(), info.st_mode & 0o600)
        except FileNotFoundError:
            pass
