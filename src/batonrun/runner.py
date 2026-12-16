"""Subprocess execution with process-group cleanup, streaming logs, and workdir locking."""
from __future__ import annotations

import codecs
import contextlib
import fcntl
import hashlib
import os
import re
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterator

if TYPE_CHECKING:
    from batonrun.control import TurnControl


@dataclass(frozen=True)
class ProcessOptions:
    """Per-launch options only. Do not include environment values in recorded argv."""
    env: tuple[str, ...] = ()
    tmp_base: Path | None = None
    nice: int = 0

    def __post_init__(self) -> None:
        if not 0 <= self.nice <= 19:
            raise ValueError("--nice must be between 0 and 19.")
        for pair in self.env:
            name, separator, value = pair.partition("=")
            if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or "\0" in value:
                raise ValueError("Use --env NAME=VALUE with a valid environment variable name.")
            if self.tmp_base and name in ("TMPDIR", "TEMP", "TMP"):
                raise ValueError("--isolated-tmpdir sets TMPDIR, TEMP and TMP. Omit these --env entries.")
        if self.tmp_base is not None and not self.tmp_base.is_dir():
            raise ValueError(f"Temporary directory base does not exist: {self.tmp_base}")

    def environment(self, stack: contextlib.ExitStack) -> tuple[dict[str, str], int]:
        values = dict(pair.split("=", 1) for pair in self.env)
        tmp_fd = -1
        if self.tmp_base is not None:
            directory = tempfile.mkdtemp(prefix="batonrun-", dir=str(self.tmp_base.resolve()))
            tmp_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, tmp_fd)
            stack.callback(_cleanup_tmp, directory, tmp_fd)
            values.update(TMPDIR=directory, TEMP=directory, TMP=directory)
        return values, tmp_fd


def _cleanup_tmp(directory: str, tmp_fd: int) -> None:
    # Never sweep the base, a renamed replacement or an inherited TMPDIR.
    with contextlib.suppress(OSError):
        if tmp_fd >= 0 and os.path.samestat(os.fstat(tmp_fd), os.lstat(directory)):
            shutil.rmtree(directory, ignore_errors=True)


@dataclass
class ProcessResult:
    exit_code: int
    stdout: str
    stderr: str
    duration_sec: float
    timed_out: bool
    timeout_reason: str | None = None


@contextlib.contextmanager
def workdir_lock(locks_root: Path, workdir: Path, wait_sec: float | None = 2.0) -> Iterator[int]:
    """Yield an fd that the worker's guardian can retain if the runner dies."""
    # The guardian also runs this file as an isolated, stdlib-only script.
    from batonrun.models import display_text
    from batonrun.private_files import private_opener

    locks_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = hashlib.sha256(os.fsencode(workdir.resolve())).hexdigest()[:16]
    lock_file = locks_root / f"workdir-{key}.lock"
    start = time.monotonic()
    announced = False
    with open(lock_file, "a+", encoding="utf-8", errors="backslashreplace", opener=private_opener) as fp:
        while True:
            try:
                fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                fp.seek(0)
                owner = fp.readline(1024).strip() or lock_file.name
                elapsed = time.monotonic() - start
                if wait_sec is not None and elapsed >= wait_sec:
                    raise RuntimeError(f"Workdir is busy after {elapsed:.2f}s (lock held by {owner}): {workdir.resolve()}")
                if not announced:
                    print(display_text(f"Waiting for workdir lock held by {owner}"), file=sys.stderr, flush=True)
                    announced = True
                time.sleep(min(0.1, wait_sec - elapsed) if wait_sec is not None else 0.1)
        fp.seek(0)
        fp.truncate()
        fp.write(f"pid={os.getpid()} workdir={workdir.resolve()}\n")
        fp.flush()
        if announced:
            print(display_text(f"Acquired workdir lock after {time.monotonic() - start:.2f}s: {workdir.resolve()}"),
                  file=sys.stderr, flush=True)
        # Closing the last fd releases flock. LOCK_UN would also unlock inherited duplicates.
        yield fp.fileno()


def _terminate_process_group(proc: subprocess.Popen) -> None:
    # start_new_session makes the group ID equal to the original PID. Its children
    # can still be writing after the group leader has exited.
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        proc.wait()
        return
    deadline = time.monotonic() + 0.4
    while time.monotonic() < deadline:
        proc.poll()
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.02)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()


def _guard_worker(parent_pipe: int, nice: int, tmp_fd: int, argv: list[str]) -> int:
    """Hold the workdir lock across worker execution, even if the caller is SIGKILLed."""
    with selectors.DefaultSelector() as selector:
        notify_read, notify_write = os.pipe()
        os.set_blocking(notify_write, False)
        signal.set_wakeup_fd(notify_write)
        signal.signal(signal.SIGCHLD, lambda *_: None)
        selector.register(notify_read, selectors.EVENT_READ)
        selector.register(parent_pipe, selectors.EVENT_READ)
        try:
            if nice:
                os.nice(nice)
            worker = subprocess.Popen(argv)  # Only stdio passes into the native CLI.
        except OSError as exc:
            print(f"Could not launch {argv[0]}: {exc}", file=sys.stderr, flush=True)
            return 127 if isinstance(exc, FileNotFoundError) else 126
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        os.close(0)
        while True:
            ready = selector.select()
            if any(key.fd == parent_pipe for key, _ in ready):
                # The control pipe has no writers once the runner is gone. Stop
                # every member of this private group before releasing its lock.
                os.killpg(os.getpgrp(), signal.SIGTERM)
                try:
                    worker.wait(timeout=0.4)
                except subprocess.TimeoutExpired:
                    pass
                else:
                    if tmp_fd >= 0:
                        _cleanup_tmp(os.environ["TMPDIR"], tmp_fd)
                os.killpg(os.getpgrp(), signal.SIGKILL)
            os.read(notify_read, 128)
            status = worker.poll()
            if status is not None:
                if status < 0:
                    sig = -status
                    if sig not in (signal.SIGKILL, signal.SIGSTOP):
                        signal.signal(sig, signal.SIG_DFL)
                    os.kill(os.getpid(), sig)
                return status


_TAIL_BYTES = 64 * 1024


def run_process(
    cmd: list[str],
    *,
    cwd: Path,
    stdin_text: str | None = None,
    stdout_log: Path | None = None,
    stderr_log: Path | None = None,
    timeout_sec: float = 1800,
    idle_timeout_sec: float = 0,
    stream_stderr: bool = False,
    env: dict[str, str] | None = None,
    options: ProcessOptions = ProcessOptions(),
    on_stdout_line: Callable[[str], None] | None = None,
    on_stderr_line: Callable[[str], None] | None = None,
    control: TurnControl | None = None,
    tool_idle_sec: float | None = None,
    reasoning_idle_sec: float | None = None,
    pass_fds: tuple[int, ...] = (),
) -> ProcessResult:
    """Spool complete byte streams, return bounded tails and deliver JSONL events as they arrive."""
    from batonrun.private_files import private_opener

    start = time.monotonic()
    if control:
        control.start_idle(start, idle_timeout_sec, tool_idle_sec, reasoning_idle_sec)
    stdin = memoryview((stdin_text or "").encode("utf-8", "replace"))
    with contextlib.ExitStack() as stack:
        logs = {}
        for name, path in (("stdout", stdout_log), ("stderr", stderr_log)):
            if path is not None:
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                logs[name] = stack.enter_context(open(path, "wb", opener=private_opener))
        selector = stack.enter_context(selectors.DefaultSelector())
        tails = {"stdout": bytearray(), "stderr": bytearray()}
        pending = bytearray()  # Only the current incomplete native JSONL event.
        stderr_pending = bytearray()
        stderr_overflow = False
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        additions, tmp_fd = options.environment(stack)
        environment = {**os.environ, **(env or {}), **additions}
        if tmp_fd >= 0:
            pass_fds = (*pass_fds, tmp_fd)
        if pass_fds or options.nice:
            # A separate process owns the lock during execution so the native CLI
            # can freely close inherited fds. Its control pipe also detects SIGKILL.
            read_fd, write_fd = os.pipe()
            stack.callback(os.close, write_fd)
            cmd = [sys.executable, "-I", str(Path(__file__).resolve()), str(read_fd), str(options.nice), str(tmp_fd), *cmd]
            pass_fds = (*pass_fds, read_fd)
        try:
            proc = subprocess.Popen(
                cmd, cwd=cwd, stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
                bufsize=0, pass_fds=pass_fds, env=environment,
            )
        finally:
            if pass_fds:
                os.close(read_fd)
        last_activity = start
        last_output = None
        timeout_reason = None
        drain_deadline = None

        def close_stream(stream) -> None:
            selector.unregister(stream)
            stream.close()

        def feed_lines(chunk: bytes) -> None:
            if on_stdout_line is None:
                return
            parts = chunk.split(b"\n")
            for part in parts[:-1]:
                pending.extend(part)
                on_stdout_line(pending.decode("utf-8", "replace"))
                pending.clear()
            pending.extend(parts[-1])

        def feed_stderr(chunk: bytes) -> None:
            nonlocal stderr_overflow
            if on_stderr_line is None:
                return
            # Only short diagnostic lines are relevant. Don't buffer arbitrary tool output.
            parts = chunk.split(b"\n")
            for index, part in enumerate(parts):
                if len(stderr_pending) + len(part) > 8192:
                    stderr_overflow = True
                if not stderr_overflow:
                    stderr_pending.extend(part)
                if index + 1 < len(parts):
                    if not stderr_overflow:
                        on_stderr_line(stderr_pending.decode("utf-8", "replace"))
                    stderr_pending.clear()
                    stderr_overflow = False

        try:
            for name in ("stdout", "stderr", "stdin"):
                stream = getattr(proc, name)
                if stream is None:
                    continue
                stack.callback(stream.close)
                if name == "stdin" and not stdin:
                    stream.close()
                    continue
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_WRITE if name == "stdin" else selectors.EVENT_READ, name)

            while selector.get_map() or proc.poll() is None:
                now = time.monotonic()
                idle_sec, idle_reason = idle_timeout_sec, "idle"
                if control:
                    control.publish(last_output)
                    idle_sec, idle_reason = control.idle_limit(now)
                idle_deadline = last_activity + idle_sec if idle_sec else float("inf")
                total_deadline = (control.deadline if control else start + timeout_sec if timeout_sec else None)
                if drain_deadline is None and proc.poll() is not None:
                    # A successful worker may have started a background service
                    # that inherited its pipes. Give pending output time to drain.
                    drain_deadline = now + 0.5
                    if control:
                        control.close_deadline()
                if drain_deadline is None:
                    # Parsing the previous event can take time. Drain bytes that
                    # are ready before deciding the worker has been idle.
                    if control:
                        if control.total_expired(now, allow_grace=now < idle_deadline):
                            timeout_reason = "total"
                        total_deadline = control.deadline
                    elif total_deadline is not None and now >= total_deadline:
                        timeout_reason = "total"
                    if (not timeout_reason and now >= idle_deadline
                            and not any(key.data != "stdin" for key, _ in selector.select(0))):
                        timeout_reason = control.expire_idle(now, last_activity) if control else idle_reason
                    if timeout_reason:
                        if control:
                            control.close_deadline()
                        _terminate_process_group(proc)
                        drain_deadline = time.monotonic() + 0.5
                    elif control:
                        control.heartbeat(now)
                if drain_deadline is not None and now >= drain_deadline:
                    break
                wait_until = drain_deadline or min(total_deadline or float("inf"), idle_deadline)
                for key, _ in selector.select(max(0.0, min(0.1, wait_until - now))):
                    name = key.data
                    stream = key.fileobj
                    if name == "stdin":
                        try:
                            sent = os.write(stream.fileno(), stdin[:65536])
                            stdin = stdin[sent:]
                        except BrokenPipeError:
                            stdin = stdin[:0]
                        if not stdin:
                            close_stream(stream)
                        continue
                    chunk = os.read(stream.fileno(), 65536)
                    if not chunk:
                        close_stream(stream)
                        continue
                    last_activity = time.monotonic()
                    last_output = last_activity
                    if name in logs:
                        logs[name].write(chunk)
                        logs[name].flush()
                    tail = tails[name]
                    tail.extend(chunk)
                    del tail[:-_TAIL_BYTES]
                    if name == "stdout":
                        feed_lines(chunk)
                    else:
                        feed_stderr(chunk)
                        if stream_stderr:
                            sys.stderr.write(decoder.decode(chunk))
                            sys.stderr.flush()
            if pending and on_stdout_line is not None:
                on_stdout_line(pending.decode("utf-8", "replace"))
            if stderr_pending and not stderr_overflow and on_stderr_line is not None:
                on_stderr_line(stderr_pending.decode("utf-8", "replace"))
            if control:
                control.publish(last_output, force=True)
            if stream_stderr:
                sys.stderr.write(decoder.decode(b"", final=True))
                sys.stderr.flush()
        except BaseException:
            _terminate_process_group(proc)
            raise
        status = proc.wait()
        return ProcessResult(
            exit_code=-124 if timeout_reason else status,
            stdout=tails["stdout"].decode("utf-8", "replace"),
            stderr=tails["stderr"].decode("utf-8", "replace"),
            duration_sec=round(time.monotonic() - start, 2),
            timed_out=bool(timeout_reason), timeout_reason=timeout_reason,
        )


if __name__ == "__main__":
    os._exit(_guard_worker(int(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]), sys.argv[4:]))
