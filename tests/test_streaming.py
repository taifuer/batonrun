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

    def test_codex_reconnect_streams_and_reason_changes(self):
        parser = get_adapter("codex").output_parser()
        def retry(n, reason):
            return f"Reconnecting... {n}/5 ({reason})"
        self.assertFalse(parser.feed(retry(1, "tls")))
        self.assertFalse(parser.stderr_line(json.dumps(dict(type="error", error={"message": retry(1, "tls")}))))
        self.assertEqual(parser.reconnect_count, 1)
        self.assertFalse(parser.stderr_line(retry(2, "websocket idle")))
        self.assertFalse(parser.reconnect_fields()["stalled_reconnect_loop"])
        self.assertFalse(parser.feed('{"type":"turn.started"}'))
        self.assertFalse(parser.feed(json.dumps(dict(type="error", message=retry(3, "websocket idle")))))
        self.assertTrue(parser.reconnect_fields()["stalled_reconnect_loop"])
        self.assertTrue(parser.feed('{"type":"item.completed","item":{"type":"command_execution"}}'))
        self.assertEqual(parser.reconnect_fields()["consecutive_reconnects"], 0)
        self.assertEqual(parser.reconnect_count, 3)

    def test_slow_fragments_credit_real_output_only(self):
        # A large tool event may span a full idle period. When the line proves
        # to be a reconnect, its fragments must stop extending the deadline.
        for kind in ("item.completed", "error"):
            parser = get_adapter("codex").output_parser()
            script = (
                "import time,sys,json\n"
                "line=json.dumps(dict(type=sys.argv[1],message='Reconnecting... 1/5'))\n"
                "for part in [line[:5],line[5:10],line[10:15],line[15:]]:\n"
                "    print(part,end='',flush=True);time.sleep(.15)\n"
                "print(flush=True);time.sleep(.2)\n"
            )
            result = run_process([sys.executable, "-c", script, kind], cwd=self.root,
                                 timeout_sec=4, idle_timeout_sec=.5, on_stdout_line=parser.feed)
            self.assertEqual(result.timed_out, kind == "error")
            self.assertEqual(parser.reconnect_count, int(kind == "error"))

    def test_intermediate_messages_survive_tools_and_final_replies_on_all_four_clis(self):
        codex = lambda kind, **item: dict(type="item." + kind, item=item)
        claude = lambda role, *blocks: dict(type=role, message={"content": list(blocks)})
        agy = lambda **data: dict(event="step_update", step_update=data)
        cases = {
            "codex": [
                codex("completed", type="agent_message", phase="commentary", text="Checking\n tests"),
                codex("completed", type="reasoning", text="private"),
                codex("completed", type="command_execution", id="a", command="verify", exit_code=0),
                codex("completed", type="agent_message", phase="final_answer", text="final"),
            ],
            "claude": [
                claude("assistant", dict(type="text", text="Checking tests"), dict(type="thinking", thinking="private")),
                claude("assistant", dict(type="tool_use", id="a", name="verify")),
                claude("user", dict(type="tool_result", tool_use_id="a", content="raw output")),
                dict(type="result", result="final"),
            ],
            "opencode": [
                dict(type="text", part=dict(text="Checking ")), dict(type="text", part=dict(text="tests")),
                dict(type="reasoning", part=dict(text="private")),
                dict(type="tool_use", part=dict(callID="a", tool="verify", state=dict(status="completed"))),
                dict(type="text", part=dict(text="final")), dict(type="step_finish", part=dict(reason="stop")),
            ],
            "agy": [
                agy(step_type="agent_response", text_delta="Checking "), agy(step_type="agent_response", text_delta="tests"),
                agy(step_type="thinking", text_delta="private"),
                agy(step_type="tool", step_index=0, state="DONE", tool_info=dict(name="verify")),
                dict(event="result", result=dict(status="SUCCESS", response="final")),
            ],
        }
        for agent, rows in cases.items():
            with self.subTest(agent=agent):
                parser = get_adapter(agent).output_parser()
                for event in rows:
                    parser.feed(json.dumps(event))
                messages = parser.progress_messages()
                self.assertEqual(messages["last_agent_message"], "Checking tests")
                expected_category = "shell" if agent == "codex" else "other"
                self.assertEqual(messages["tool_counts_by_type"], {expected_category: 1})
                self.assertEqual([m["text"] for m in messages["recent_agent_messages"]], ["Checking tests"])
                self.assertIsNotNone(messages["last_agent_message_at"])
                self.assertEqual(messages["recent_activities"][-1], "Finished verify")
                self.assertTrue(parser.last_tool_success)
                path = self.root / agent
                path.write_text("\n".join(map(json.dumps, rows)))
                replay = read_progress(agent, path)
                self.assertEqual(replay["last_agent_message"], "Checking tests")
                self.assertIsNone(replay["last_agent_message_at"])
                self.assertEqual(replay["recent_agent_messages"], [{"text": "Checking tests", "truncated": False, "at": None}])
                # The closing text and terminal event alone cannot establish intermediate progress.
                path.write_text(json.dumps(rows[-1] if agent != "opencode" else rows[-2]))
                self.assertIsNone(read_progress(agent, path)["last_agent_message"])

    def test_progress_message_updates_and_native_tool_classification(self):
        parser = get_adapter("codex").output_parser()
        for index, text in enumerate(("old", "second", "third", "界" * 401)):
            for phase, content in (("updated", text[:3]), ("completed", text)):
                parser.event(dict(type="item." + phase, item=dict(id=index, type="agent_message", phase="commentary", text=content)))
        parser.event(dict(type="item.completed", item=dict(id="s", type="command_execution", command="apply_patch this", exit_code=0)))
        for key, name in enumerate(("Read", "Edit", "WebSearch", "mcp__demo__search", "Unknown")):
            parser.tool(str(key), name, finished=False)
            parser.tool(str(key), None, finished=True)
            parser.tool(str(key), name, finished=True)
        messages = parser.progress_messages()
        self.assertEqual([m["text"] for m in messages["recent_agent_messages"]], ["second", "third", "界" * 399 + "…"])
        self.assertTrue(messages["recent_agent_messages"][-1]["truncated"])
        self.assertEqual(messages["tool_counts_by_type"], dict(shell=1, file_read=1, file_change=1, web_search=1, mcp=1, other=1))
        self.assertEqual(sum(messages["tool_counts_by_type"].values()), parser.tools_completed)
        self.assertEqual(parser.last_agent_message, "界" * 199 + "…")

    def test_tool_overlap_duplicate_events_and_bounded_progress(self):
        parser = get_adapter("codex").output_parser()
        parser.tool("a", "first", finished=False)
        parser.message("final-looking unphased text")
        parser.tool("a", "first", finished=True, success=True)
        self.assertIsNone(parser.last_agent_message)
        parser.message("检" * 250, intermediate=True)
        stamp = parser.last_agent_message_at
        parser.tool("b", "second\n tool", finished=False)
        parser.tool("b", "second tool", finished=False)
        parser.tool("c", "third", finished=False)
        parser.tool("c", "third", finished=True, success=False)
        parser.tool("c", "third", finished=True, success=True)
        self.assertEqual(parser.last_agent_message, "检" * 199 + "…")
        self.assertEqual(parser.last_agent_message_at, stamp)
        self.assertEqual(list(parser.recent_activities), ["Running second tool", "Running third", "Failed third"])
        self.assertEqual((parser.current_tool, parser.tools_completed, parser.last_tool_success), ("second tool", 2, False))
        parser.feed('{"type":"turn.started"}')
        self.assertIsNone(parser.last_agent_message)

    def test_failed_or_anonymous_tools_cannot_confirm_success_for_renewal(self):
        cases = {
            "codex": dict(type="item.completed", item=dict(id="a", type="command_execution", status="completed", exit_code=1)),
            "claude": dict(type="user", message=dict(content=[dict(type="tool_result", tool_use_id="a", is_error=True)])),
            "opencode": dict(type="tool_use", part=dict(callID="a", state=dict(status="completed", metadata=dict(exit=1)))),
            "agy": dict(event="step_update", step_update=dict(step_index=3, state="DONE", tool_info=dict(error="denied"))),
        }
        for agent, event in cases.items():
            with self.subTest(agent=agent):
                parser = get_adapter(agent).output_parser()
                parser.feed(json.dumps(event))
                self.assertEqual(parser.tools_completed, 1)
                self.assertIs(parser.last_tool_success, False)
                parser.tool(None, "anonymous", finished=True, success=True)
                self.assertIsNone(parser.last_tool_success)

    def test_user_private_and_untyped_tool_text_never_becomes_a_worker_update(self):
        events = {
            "codex": dict(type="item.completed", item=dict(type="message", content=[dict(type="input_text", text="user")])),
            "opencode": dict(type="text", part=dict(role="user", text="user")),
            "agy": dict(event="step_update", step_update=dict(text="raw tool output", tool_info=dict(name="shell"))),
            "claude": dict(type="assistant", message=dict(content=[dict(type="thinking", thinking="private")])),
        }
        for agent, event in events.items():
            with self.subTest(agent=agent):
                parser = get_adapter(agent).output_parser()
                parser.feed(json.dumps(event))
                parser.tool("new", "verify", finished=False)
                self.assertIsNone(parser.last_agent_message)
        parser = get_adapter("claude").output_parser()
        parser.feed(json.dumps(dict(type="assistant", message=dict(content=[
            dict(type="tool_use", id="a", name="agent"), dict(type="text", text="Possible final reply")]))))
        parser.feed(json.dumps(dict(type="assistant", parent_tool_use_id="a", message=dict(content=[
            dict(type="tool_use", id="b", name="nested")]))))
        self.assertIsNone(parser.last_agent_message)

    def test_clipped_log_with_an_orphan_tool_completion_cannot_confirm_ambiguous_text(self):
        tool = dict(type="command_execution", id="long", command="long test")
        rows = [dict(type="item.started", item=tool), dict(type="padding", unused="x"*70000),
                dict(type="item.completed", item=dict(type="agent_message", text="Possible final reply")),
                dict(type="item.completed", item=tool)]
        path = self.root / "clipped"
        path.write_text("\n".join(map(json.dumps, rows)))
        p = read_progress("codex", path)
        self.assertTrue(p["truncated"])
        self.assertIsNone(p["last_agent_message"])
        self.assertEqual(p["recent_activities"], ["Finished long test"])

    def test_same_name_anonymous_tools_keep_phase_until_both_finish(self):
        parser = get_adapter("codex").output_parser()
        def emit(kind, **fields):
            parser.feed(json.dumps(dict(type="item." + kind, item=dict(type="command_execution", command="verify", **fields))))
        emit("started", id="verify")
        emit("started")
        emit("started")
        emit("updated")
        emit("completed", exit_code=0)
        self.assertEqual(parser.current_tool, "verify")
        self.assertIsNone(parser.current_tool_started_at)
        self.assertIsNone(parser.last_tool_success)
        emit("completed", exit_code=0)
        self.assertEqual(parser.current_tool, "verify")  # The explicitly identified tool is still open.
        self.assertIsNotNone(parser.current_tool_started_at)
        emit("completed", exit_code=0, id="verify")
        self.assertIsNone(parser.current_tool)
        self.assertEqual(parser.tools_completed, 3)

        # A provider publishing only status snapshots can repeat ACTIVE for the same anonymous step.
        parser = get_adapter("agy").output_parser()
        for state in ("ACTIVE", "ACTIVE", "DONE"):
            parser.feed(json.dumps(dict(event="step_update", step_update=dict(state=state, tool_info=dict(name="verify")))))
        self.assertIsNone(parser.current_tool)
        self.assertEqual(parser.tools_completed, 1)

        parser = get_adapter("claude").output_parser()
        parser.feed(json.dumps(dict(type="assistant", message=dict(content=[
            dict(type="tool_use", name="first"), dict(type="tool_use", name="second")]))))
        end = json.dumps(dict(type="user", message=dict(content=[dict(type="tool_result")])))
        parser.feed(end)
        self.assertEqual(parser.current_tool, "tool")
        self.assertIsNone(parser.current_tool_started_at)
        parser.feed(end)
        self.assertIsNone(parser.current_tool)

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
