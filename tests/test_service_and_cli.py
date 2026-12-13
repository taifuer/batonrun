"""End-to-end tests for BatonrunService and CLI using realistic mock CLI workers."""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest import mock

from batonrun.cli import main as cli_main
from batonrun.service import BatonrunService
from batonrun.state import StateStore


MOCK_CODEX_SCRIPT = r"""#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.172.0-mock")
    sys.exit(0)

# Parse -C, -o, action
cwd = os.getcwd()
out_last = None
i = 0
action = "start"
source_id = None
while i < len(args):
    a = args[i]
    if a == "-C":
        cwd = args[i + 1]
        i += 2
    elif a == "-o":
        out_last = args[i + 1]
        i += 2
    elif a in ("fork", "resume"):
        action = a
        i += 1
    else:
        i += 1

if action in ("fork", "resume"):
    # last two args are <session_id> "-"
    source_id = args[-2]

prompt = sys.stdin.read().strip()

if "SLEEP_FOREVER" in prompt:
    time.sleep(30)
if prompt == "slow resume":
    Path(os.environ["BATONRUN_HOME"], "worker-started").touch()
    time.sleep(0.6)

target = Path(cwd)
if action == "start":
    tid = "codex-thread-start-001"
    (target / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    msg = f"Started task with prompt: {prompt}"
elif action == "fork":
    tid = f"codex-thread-forked-from-{source_id[:8]}"
    (target / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    msg = f"Forked {source_id} -> {tid}. Applied change."
else:
    tid = source_id
    (target / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
    msg = f"Resumed {tid} with feedback: {prompt}"

if prompt == "same fork ID":
    tid = source_id
elif prompt == "missing fork ID":
    tid = None
if out_last:
    Path(out_last).write_text(msg + "\n", encoding="utf-8")

if tid:
    print(json.dumps({"type": "thread.started", "thread_id": tid}))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": msg}}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 50, "output_tokens": 20}}))
"""

MOCK_AGY_SCRIPT = r"""#!/usr/bin/env python3
import json, sys
from pathlib import Path
args = sys.argv[1:]
if args == ["--version"]:
    print("1.5.20-mock")
    sys.exit(0)
prompt = args[args.index("-p") + 1]
has_digest = "<PRIOR_SESSION_DIGEST>" in prompt
cid = "agy-conv-new-777"
print(json.dumps({"event": "init", "conversation_id": cid}))
response = f"seed={has_digest}"
if prompt == "one edit then permission denied":
    Path("partial.txt").write_text("first edit\n")
    print(json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response",
                                                              "text_delta": "I will run the checks."}}))
    print(json.dumps({"event": "step_update", "step_update": {"tool_info": {
        "name": "run_command", "error": {"type": "permission_denied"}}}}))
    response = ""
print(json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS",
                                              "response": response, "usage": {"total_tokens": 17}}}))
"""


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True)


class TestServiceAndCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.batonrun_home = self.root / "batonrun_home"
        self.repo = self.root / "project_alpha"
        self.repo.mkdir()
        _git(self.repo, "init")
        _git(self.repo, "config", "user.email", "dev@example.com")
        _git(self.repo, "config", "user.name", "Dev")
        (self.repo / "app.py").write_text("VALUE = 0\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "initial")

        self.mock_codex = self.root / "mock_codex"
        self.mock_codex.write_text(MOCK_CODEX_SCRIPT, encoding="utf-8")
        self.mock_codex.chmod(self.mock_codex.stat().st_mode | stat.S_IXUSR)

        self.mock_agy = self.root / "mock_agy"
        self.mock_agy.write_text(MOCK_AGY_SCRIPT, encoding="utf-8")
        self.mock_agy.chmod(self.mock_agy.stat().st_mode | stat.S_IXUSR)

        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "BATONRUN_HOME": str(self.batonrun_home),
                "BATONRUN_CODEX_BIN": str(self.mock_codex),
                "BATONRUN_AGY_BIN": str(self.mock_agy),
                "ANTIGRAVITY_APP_DATA_DIR": str(self.root / "agy_data"),
                "CODEX_HOME": str(self.root / "codex_data"),
            },
        )
        self.env_patch.start()
        self.service = BatonrunService(StateStore(self.batonrun_home))

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_fork_resume_check_full_lifecycle(self) -> None:
        # 1. Fork existing session (in-place by default)
        rep1 = self.service.fork_task(
            agent="codex",
            project_dir=str(self.repo),
            source_session_id="01a22c46-old-session",
            prompt="Implement v2",
        )
        self.assertEqual(rep1.turn.status, "ok")
        self.assertEqual(rep1.turn.fork_mode, "native")
        self.assertEqual(rep1.task.isolation, "in_place")
        self.assertEqual(rep1.task.source_session_id, "01a22c46-old-session")
        self.assertEqual(rep1.task.active_session_id, "codex-thread-forked-from-01a22c46")
        self.assertEqual(rep1.evidence.changed_files, ["app.py"])
        self.assertEqual((self.repo / "app.py").read_text(encoding="utf-8"), "VALUE = 2\n")

        # 2. Independent verification check fails when expecting VALUE == 3
        chk1 = self.service.run_check(
            rep1.task.task_id,
            [sys.executable, "-B", "-c", "import app; assert app.VALUE == 3"],
        )
        self.assertEqual(chk1.status, "error")
        self.assertNotEqual(chk1.exit_code, 0)

        # 3. Resume SAME batonrun task -> must resume forked thread ID, NOT re-fork old ID
        rep2 = self.service.resume_task(
            rep1.task.task_id,
            prompt="Change VALUE to 3",
        )
        self.assertEqual(rep2.turn.status, "ok")
        self.assertEqual(rep2.turn.session_id_before, "codex-thread-forked-from-01a22c46")
        self.assertEqual(rep2.turn.session_id_after, "codex-thread-forked-from-01a22c46")
        self.assertEqual((self.repo / "app.py").read_text(encoding="utf-8"), "VALUE = 3\n")

        # 4. Verification check now passes
        chk2 = self.service.run_check(
            rep1.task.task_id,
            [sys.executable, "-B", "-c", "import app; assert app.VALUE == 3; print('PASS')"],
        )
        self.assertEqual(chk2.status, "ok")
        self.assertIn("PASS", chk2.summary)

    def test_agy_context_seeded_fork(self) -> None:
        # Prepare a local AGY transcript to fork from
        conv_dir = (
            self.root / "agy_data" / "brain" / "agy-orig-1" / ".system_generated" / "logs"
        )
        conv_dir.mkdir(parents=True)
        (conv_dir / "transcript.jsonl").write_text(
            json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>Plan X</USER_REQUEST>"})
            + "\n"
            + json.dumps({"type": "PLANNER_RESPONSE", "content": "Decision Y"})
            + "\n",
            encoding="utf-8",
        )
        rep = self.service.fork_task(
            agent="agy",
            project_dir=str(self.repo),
            source_session_id="agy-orig-1",
            prompt="Execute Decision Y",
        )
        self.assertEqual(rep.turn.status, "ok")
        self.assertEqual(rep.turn.fork_mode, "context_seeded")
        self.assertEqual(rep.turn.seed_source, "transcript")
        self.assertGreater(rep.turn.seed_summary_chars, len("Plan X Decision Y"))
        self.assertFalse(rep.turn.seed_summary_truncated)
        clipped = self.service.fork_task(agent="agy", project_dir=str(self.repo), source_session_id="agy-orig-1",
                                         prompt="Review the decision", seed_max_chars=4)
        self.assertTrue(clipped.turn.seed_summary_truncated)
        self.assertEqual(rep.turn.summary, "seed=True")
        self.assertEqual(rep.turn.usage, {"total_tokens": 17})
        self.assertEqual(rep.task.active_session_id, "agy-conv-new-777")

    def test_agy_no_reply_reports_partial_work_and_keeps_session_resumable(self) -> None:
        cli = Path(__file__).resolve().parents[1] / "bin" / "batonrun"
        result = subprocess.run([cli, "start", "--agent", "agy", "-C", str(self.repo),
                                 "-m", "one edit then permission denied", "--json"], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        turn = report["turn"]
        self.assertEqual((turn["status"], turn["exit_code"], turn["summary"]), ("no_reply", 0, ""))
        self.assertEqual((turn["recovery"]["kind"], turn["recovery"]["next_action"]),
                         ("no_reply", "inspect_then_resume"))
        self.assertIn("permission_denied", turn["warnings"][0])
        self.assertEqual(turn["changed_files"], ["partial.txt"])
        self.assertTrue(Path(turn["stdout_log"]).is_file())
        self.assertIn("+first edit", Path(turn["diff_file"]).read_text())
        task = report["task"]
        self.assertEqual((task["status"], task["turns_count"]), ("active", 1))
        tid = task["task_id"]
        with closing(sqlite3.connect(self.service.store.db_path)) as db, db:
            self.assertEqual(db.execute("SELECT status FROM turns WHERE task_id=?", (tid,)).fetchone()[0], "no_reply")
            db.execute("UPDATE turns SET status='ok' WHERE task_id=?", (tid,))  # Earlier BatonRun recorded exit 0.
        history = json.loads(subprocess.check_output([cli, "show", tid, "--json"]))
        self.assertEqual(history["turns"][0]["status"], "no_reply")
        continuation = json.loads(subprocess.check_output([cli, "resume", tid, "-m", "summarize", "--json"]))
        self.assertEqual((continuation["turn"]["status"], continuation["task"]["turns_count"]), ("ok", 2))
        self.assertEqual(continuation["turn"]["session_id_before"], task["active_session_id"])
        self.assertEqual(continuation["turn"]["session_id_after"], task["active_session_id"])

    def test_invalid_fork_is_recorded_and_cannot_resume(self) -> None:
        for prompt in ("same fork ID", "missing fork ID"):
            result = self.service.fork_task(agent="codex", project_dir=str(self.repo),
                                            source_session_id="original", prompt=prompt)
            self.assertEqual(result.turn.status, "error")
            self.assertTrue(result.turn.errors)
            self.assertEqual(result.task.status, "failed")
            self.assertIsNone(result.task.active_session_id)
            with self.assertRaisesRegex(RuntimeError, "no verified active_session_id"):
                self.service.resume_task(result.task.task_id, prompt="more")
            self.assertEqual(len(self.service.store.list_turns(result.task.task_id)), 1)

    def test_concurrent_resumes_and_check_keep_distinct_evidence(self) -> None:
        start = self.service.start_task(agent="codex", project_dir=str(self.repo), prompt="start")
        tid = start.task.task_id
        marker = self.batonrun_home / "worker-started"
        def resume(prompt: str):
            return BatonrunService().resume_task(tid, prompt=prompt).turn
        with ThreadPoolExecutor(max_workers=3) as pool:
            slow = pool.submit(resume, "slow resume")
            deadline = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(marker.exists())
            fast = pool.submit(resume, "second resume")
            check = pool.submit(BatonrunService().run_check, tid,
                                [sys.executable, "-c", "import app; print(app.VALUE)"])
            first, second, checked = slow.result(), fast.result(), check.result()
        self.assertEqual(first.turn_number, 2)
        self.assertEqual({second.turn_number, checked.turn_number}, {3, 4})
        self.assertEqual(checked.summary, "3")
        self.assertNotEqual(first.stdout_log, second.stdout_log)
        self.assertIn("slow resume", Path(first.stdout_log).read_text())
        self.assertIn("second resume", Path(second.stdout_log).read_text())
        self.assertEqual(self.service.store.get_task(tid).turns_count, 4)

    def test_concurrent_processes_enroll_raw_session_on_first_use(self) -> None:
        cli = Path(__file__).resolve().parents[1] / "bin" / "batonrun"
        def resume(i: int):
            proc = subprocess.run(
                [str(cli), "resume", "external-worker", "--agent", "codex", "-C", str(self.repo),
                 "-m", f"round {i}", "--json"],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            return json.loads(proc.stdout)
        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(resume, range(5)))
        self.assertEqual(len({r["task"]["task_id"] for r in results}), 1)
        self.assertEqual(sorted(r["turn"]["turn_number"] for r in results), [1, 2, 3, 4, 5])
        self.assertEqual(len({r["turn"]["stdout_log"] for r in results}), 5)

    def test_diff_failure_keeps_worker_session_and_logs(self) -> None:
        with mock.patch("batonrun.service.collect_evidence", side_effect=RuntimeError("worktree changed")):
            result = self.service.fork_task(agent="codex", project_dir=str(self.repo),
                                            source_session_id="original", prompt="work")
        self.assertEqual(result.turn.status, "ok")
        self.assertEqual(result.turn.evidence_status, "unavailable")
        self.assertIn("worktree changed", " ".join(result.turn.warnings))
        self.assertNotEqual(result.task.active_session_id, "original")
        self.assertTrue(Path(result.turn.stdout_log).is_file())
        self.assertEqual(self.service.resume_task(result.task.task_id, prompt="more").turn.status, "ok")

    def test_show_diff_preserves_patch_bytes(self) -> None:
        result = self.service.start_task(agent="codex", project_dir=str(self.repo), prompt="edit")
        # A Git text patch may contain CRLF or text in the repository's own encoding.
        patch = b"--- a/file\n+++ b/file\n@@ -1 +1 @@\n-ol\xe9\r\n+ok\r\n"
        Path(result.turn.diff_file).write_bytes(patch)
        cli = Path(__file__).resolve().parents[1] / "bin" / "batonrun"
        self.assertEqual(subprocess.check_output([cli, "show", result.task.task_id, "--diff"]), patch)

    def test_legacy_collisions_and_invalid_fork_migrate_without_losing_rows(self) -> None:
        first = self.service.fork_task(agent="codex", project_dir=str(self.repo),
                                       source_session_id="original", prompt="work")
        tid = first.task.task_id
        second = self.service.resume_task(tid, prompt="continue").turn
        third = self.service.run_check(tid, [sys.executable, "-c", "print('check')"])
        with closing(sqlite3.connect(self.service.store.db_path)) as db, db:
            db.execute("DROP INDEX idx_turns_unique_number")
            db.execute("PRAGMA user_version=0")
            db.execute("UPDATE turns SET turn_number=2 WHERE id=?", (third.id,))
            db.execute("UPDATE turns SET session_id_after=session_id_before WHERE id=?", (first.turn.id,))
            db.execute("UPDATE tasks SET turns_count=2, active_session_id=source_session_id WHERE task_id=?", (tid,))
        self.service = BatonrunService(StateStore(self.batonrun_home))
        turns = self.service.store.list_turns(tid)
        self.assertEqual([x.id for x in turns], [first.turn.id, second.id, third.id])
        self.assertEqual([x.turn_number for x in turns], [1, 2, 3])
        self.assertEqual([x.stdout_log for x in turns], [first.turn.stdout_log, second.stdout_log, third.stdout_log])
        self.assertTrue(all(x.warnings for x in turns[1:]))
        self.assertEqual(turns[0].status, "error")
        with self.assertRaisesRegex(RuntimeError, "no verified"):
            self.service.resume_task(tid, prompt="more")
        self.assertEqual(self.service.run_check(tid, [sys.executable, "-V"]).turn_number, 4)
        with closing(sqlite3.connect(self.service.store.db_path)) as db, db, self.assertRaises(sqlite3.IntegrityError):
            db.execute("UPDATE turns SET turn_number=1 WHERE id=?", (second.id,))
        self.assertEqual(BatonrunService().store.get_turn(tid, 3).warnings, turns[2].warnings)

    def test_unsupported_permission_rejects_before_task_or_worktree_creation(self) -> None:
        with self.assertRaisesRegex(ValueError, "read-only"):
            self.service.start_task(agent="opencode", project_dir=str(self.repo), prompt="review",
                                    permission="read-only", use_worktree=True)
        self.assertFalse(self.service.store.worktrees_root.exists())
        self.assertFalse(self.service.store.list_tasks())

    def test_timeout_kills_process_group(self) -> None:
        rep = self.service.start_task(
            agent="codex",
            project_dir=str(self.repo),
            prompt="SLEEP_FOREVER",
            timeout_sec=1,
        )
        self.assertEqual(rep.turn.status, "timeout")
        self.assertEqual(rep.turn.exit_code, -124)

    def test_worktree_mode_isolates_from_main_repo(self) -> None:
        rep = self.service.start_task(
            agent="codex",
            project_dir=str(self.repo),
            prompt="Edit in worktree",
            use_worktree=True,
        )
        self.assertEqual(rep.turn.status, "ok")
        self.assertEqual(rep.task.isolation, "worktree")
        # Main repo remains untouched!
        self.assertEqual((self.repo / "app.py").read_text(encoding="utf-8"), "VALUE = 0\n")
        # Worktree has the edit!
        self.assertEqual((Path(rep.task.workdir) / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")

        self.service.cleanup_worktree(rep.task.task_id, force=True)
        self.assertFalse(Path(rep.task.workdir).exists())

    def test_cli_json_workflow(self) -> None:
        # Exercise CLI entry point directly
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["doctor", "--json"])
        self.assertEqual(rc, 0)
        self.assertIn("codex", buf.getvalue())

        # Run via subprocess to verify bin/batonrun works cleanly end-to-end
        bin_batonrun = Path(__file__).resolve().parent.parent / "bin" / "batonrun"
        env = os.environ.copy()
        proc = subprocess.run(
            [
                str(bin_batonrun),
                "fork",
                "--agent",
                "codex",
                "--project",
                str(self.repo),
                "--from",
                "orig-9999",
                "--prompt",
                "CLI fork test",
                "--json",
            ],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        tid = data["task"]["task_id"]
        self.assertEqual(data["task"]["active_session_id"], "codex-thread-forked-from-orig-999")

        proc_tasks = subprocess.run(
            [str(bin_batonrun), "tasks", "--json"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc_tasks.returncode, 0)
        tasks = json.loads(proc_tasks.stdout)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["task_id"], tid)


if __name__ == "__main__":
    unittest.main()
