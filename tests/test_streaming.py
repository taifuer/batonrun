"""Streaming and process lifetime regressions shared by the four CLI adapters."""
from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from batonrun.adapters import get_adapter
from batonrun.adapters.base import read_progress
from batonrun.runner import run_process, workdir_lock


class TestStreaming(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_large_stdout_spools_full_bytes_and_keeps_early_id(self) -> None:
        output = self.root / "stdout.log"
        script = """
import json, sys
print(json.dumps({"type": "thread.started", "thread_id": "early-id"}))
event = json.dumps({"type": "diagnostic", "padding": "X" * 20000}) + "\\n"
for _ in range(120):
    sys.stdout.write(event)
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "finished"}}))
sys.stdout.flush()
sys.stdout.buffer.write(b"unterminated raw byte: \\xff")
"""
        parser = get_adapter("codex").output_parser()
        run = run_process([sys.executable, "-c", script], cwd=self.root, stdout_log=output,
                          on_stdout_line=parser.feed)
        self.assertEqual(run.exit_code, 0)
        self.assertLessEqual(len(run.stdout), 65536)
        self.assertNotIn("early-id", run.stdout)
        self.assertGreater(output.stat().st_size, 2_000_000)
        with output.open("rb") as fp:
            fp.seek(-3, os.SEEK_END)
            self.assertEqual(fp.read(), b": \xff")
        parsed = parser.finish(run.stdout, run.stderr)
        self.assertEqual((parsed.event_count, parsed.session_id, parsed.final_message),
                         (122, "early-id", "finished"))
        progress = read_progress("codex", output)
        self.assertTrue(progress["truncated"])
        self.assertEqual(progress["last_activity"], "finished")

    def test_idle_deadline_sees_bytes_before_newline_and_stderr_stream_is_separate(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        script = """
import os, time
os.write(1, b'{"type":"text","sessionID":"s","text":"')
for _ in range(5):
    time.sleep(0.06)
    os.write(1, b'a')
os.write(1, b'"}')
os.write(2, "界".encode())
"""
        parser = get_adapter("opencode").output_parser()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            run = run_process([sys.executable, "-c", script], cwd=self.root, timeout_sec=4,
                              idle_timeout_sec=0.25, stream_stderr=True, on_stdout_line=parser.feed)
        self.assertFalse(run.timed_out)
        self.assertEqual((stdout.getvalue(), stderr.getvalue()), ("", "界"))
        self.assertEqual(parser.finish(run.stdout, run.stderr).final_message, "aaaaa")

    def test_large_prompt_and_full_output_pipes_do_not_deadlock(self) -> None:
        script = """
import os, sys
sys.stdout.buffer.write(b'x' * 200000 + b'\\n')
sys.stderr.buffer.write(b'y' * 200000)
size = len(sys.stdin.buffer.read())
print(os.environ["CHECK_MARKER"], size)
"""
        prompt = "测试" * 80000
        out, err = self.root / "out", self.root / "err"
        result = run_process([sys.executable, "-c", script], cwd=self.root, stdin_text=prompt,
                             stdout_log=out, stderr_log=err, timeout_sec=5, env={"CHECK_MARKER": "done"})
        self.assertEqual(result.exit_code, 0)
        self.assertTrue(result.stdout.endswith(f"done {len(prompt.encode())}\n"))
        self.assertEqual(err.stat().st_size, 200000)
        self.assertGreater(out.stat().st_size, 200000)
        progress = read_progress("check", None, err)
        self.assertIsNotNone(progress["last_activity_at"])
        self.assertEqual(progress["last_activity"], "y" * 159 + "…")

    def test_progress_tool_and_message_are_public_events(self) -> None:
        output = self.root / "stdout.log"
        events = [
            {"event": "init", "conversation_id": "s"},
            {"event": "step_update", "step_update": {"step_type": "tool", "step_index": 2, "state": "ACTIVE",
                                                   "tool_info": {"name": "read_file"}}},
            {"event": "step_update", "step_update": {"step_type": "tool", "step_index": 2, "state": "DONE",
                                                   "tool_info": {"name": "read_file"}}},
            {"event": "step_update", "step_update": {"step_type": "thinking", "text_delta": "internal"}},
        ]
        output.write_text("\n".join(map(json.dumps, events[:2])))
        self.assertEqual(read_progress("agy", output)["current_tool"], "read_file")
        output.write_text("\n".join(map(json.dumps, events)))
        result = read_progress("agy", output)
        self.assertIsNone(result["current_tool"])
        self.assertEqual((result["tools_completed"], result["events_seen"]), (1, 4))
        self.assertNotIn("internal", result["last_activity"])

    def test_hard_and_idle_timeout_reasons(self) -> None:
        flood = "import os,time\nwhile True: os.write(2,b'.'); time.sleep(.025)"
        for hard, idle, script, reason in [
            (0.32, 0.2, flood, "total"),
            (3, 0.2, "import time; time.sleep(5)", "idle"),
        ]:
            with self.subTest(reason=reason):
                result = run_process([sys.executable, "-c", script], cwd=self.root,
                                     timeout_sec=hard, idle_timeout_sec=idle)
                self.assertEqual((result.timed_out, result.timeout_reason, result.exit_code), (True, reason, -124))

    def test_large_legacy_reply_and_early_stderr_warning_survive_tail_capture(self) -> None:
        out, err = self.root / "out", self.root / "err"
        text = "Reply" * 20000
        out.write_text(json.dumps(dict(status="SUCCESS", response=text), indent=2))
        # Spanning the scanner's chunk boundary must count as the same word.
        err.write_bytes(b"X" * 65534 + b"Permission denied\n" + b"x" * 70000)
        parser = get_adapter("agy").output_parser()
        for line in out.read_text().splitlines():
            parser.feed(line)
        parsed = parser.finish(out.read_text()[-65536:], "", stdout_log=out, stderr_log=err)
        self.assertEqual(parsed.final_message, text)
        self.assertTrue(any("permission denied" in warning for warning in parsed.warnings))

    def test_controller_kill_releases_workspace_after_terminating_orphan_group(self) -> None:
        # A separate lock held by a TERM-resistant grandchild proves it exited as well.
        native = self.root / "native.py"
        native.write_text(
            "import subprocess, sys, time\n"
            "subprocess.Popen([sys.executable, 'child.py'])\ntime.sleep(30)\n"
        )
        (self.root / "child.py").write_text(
            "import fcntl, signal, time\nfrom pathlib import Path\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "lease=open('child.lock','w'); fcntl.flock(lease,fcntl.LOCK_EX)\n"
            "Path('ready').touch(); time.sleep(30)\n"
        )
        code = (
            "import sys\nfrom pathlib import Path\nfrom batonrun.runner import run_process, workdir_lock\n"
            "root=Path.cwd()\nwith workdir_lock(root/'locks',root) as fd:\n"
            "    run_process([sys.executable,'native.py'],cwd=root,pass_fds=(fd,))\n"
        )
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
        with subprocess.Popen([sys.executable, "-c", code], cwd=self.root, env=env) as owner:
            try:
                deadline = time.monotonic() + 6
                while not (self.root / "ready").exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue((self.root / "ready").exists())
                with self.assertRaisesRegex(RuntimeError, r"busy.*pid="):
                    with workdir_lock(self.root / "locks", self.root, wait_sec=0):
                        self.fail("overlapping lock acquired")
            finally:
                owner.kill()
                owner.wait(timeout=3)
        with contextlib.redirect_stderr(io.StringIO()), workdir_lock(self.root / "locks", self.root, 4):
            with (self.root / "child.lock").open("rb") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_completed_worker_can_leave_an_intentional_background_service(self) -> None:
        child = "import time; from pathlib import Path; time.sleep(1); Path('served').touch()"
        script = "import sys, subprocess; subprocess.Popen([sys.executable, '-c', sys.argv[1]])"
        with workdir_lock(self.root / "locks", self.root) as fd:
            run = run_process([sys.executable, "-c", script, child], cwd=self.root, pass_fds=(fd,))
        self.assertEqual(run.exit_code, 0)
        deadline = time.monotonic() + 3
        while not (self.root / "served").exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue((self.root / "served").exists())
