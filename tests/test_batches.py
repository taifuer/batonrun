"""End-to-end batch, execution environment and historical receipt tests."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from batonrun.control import DeadlineAlerts, _timeout_fields

CLI = Path(__file__).resolve().parents[1] / "bin" / "batonrun"

WORKER = r'''#!/usr/bin/env python3
import json, os, subprocess, sys, time, uuid
from datetime import datetime, timezone
from pathlib import Path

def emit(kind, **values):
    print(json.dumps(dict(type=kind, **values)), flush=True)

prompt = sys.stdin.read().strip()
sid = sys.argv[-2] if "resume" in sys.argv else str(uuid.uuid4())
emit("thread.started", thread_id=sid)
emit("turn.started", turn_id="mine")
reply = "Done"
if prompt == "commit":
    Path("worker.txt").write_text("new")
    subprocess.run(["git", "add", "worker.txt"], check=True)
    subprocess.run(["git", "commit", "-qm", "worker change"], check=True)
    emit("item.completed", item=dict(id="one", type="command_execution", command="commit", exit_code=0))
if prompt in ("tmp", "pause"):
    tmp = Path(os.environ["TMPDIR"])
    assert tmp.is_dir() and tmp == Path(os.environ["TEMP"]) == Path(os.environ["TMP"])
    assert os.environ["THREAD_COUNT"] == "2" and os.environ["MARKER"] == "abc=def"
    (tmp / "scratch").write_text("temporary")
    Path("actual-tmp").write_text(str(tmp))
    assert os.nice(0) >= 1
    if prompt == "pause": time.sleep(10)
if prompt == "interrupt":
    emit("item.completed", item=dict(type="agent_message", phase="commentary", text="Saving progress"))
    Path("actual-tmp").write_text(os.environ["TMPDIR"])
    time.sleep(15)
if prompt == "quiet":
    emit("item.completed", item=dict(type="agent_message", phase="commentary", text="Writing report"))
    root = Path(os.environ["CODEX_HOME"]) / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    path = root / ("rollout-" + sid + ".jsonl")
    with path.open("w") as stream:
        def row(kind, **payload):
            stream.write(json.dumps(dict(timestamp=datetime.now(timezone.utc).isoformat(), type=kind, payload=payload)) + "\n")
            stream.flush()
        row("event_msg", type="task_started", turn_id="mine")
        row("turn_context", turn_id="mine", cwd=os.getcwd(), model="test", effort="max")
        for i in range(100):
            row("event_msg", type="test", count=i)
            time.sleep(.08)
if prompt == "listener":
    emit("item.completed", item=dict(id="http", type="command_execution", exit_code=1,
         aggregated_output="Error: listen EPERM: operation not permitted 127.0.0.1:0"))
if prompt.startswith("retry"):
    emit("error", message="Reconnecting... 1/5")
    Path(sys.argv[sys.argv.index("-o") + 1]).write_text(reply)
    if prompt == "retry-failed":
        emit("turn.failed", error=dict(message="provider failed"))
    if prompt != "retry-ok": sys.exit(0)
if prompt == "empty":
    emit("item.completed", item=dict(type="agent_message", phase="commentary", text="Checking"))
else:
    emit("item.completed", item=dict(type="agent_message", text=reply, phase="final_answer"))
emit("turn.completed")
'''


class BatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "project"
        self.repo.mkdir()
        worker = self.root / "codex"
        worker.write_text(WORKER)
        worker.chmod(0o700)
        self.home = self.root / "state"
        self.env = dict(os.environ, BATONRUN_HOME=str(self.home), BATONRUN_CODEX_BIN=str(worker),
                        CODEX_HOME=str(self.root / "native"))
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("commit", "--allow-empty", "-qm", "base")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True).strip()

    def cli(self, *args, code=0):
        proc = subprocess.run([CLI, *args], cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=12)
        self.assertEqual(proc.returncode, code, (proc.stdout, proc.stderr))
        return proc

    def query(self, *args, code=0):
        return json.loads(self.cli(*args, "--json", code=code).stdout)

    def start(self, prompt, *args, code=0):
        return self.query("start", "-a", "codex", "-m", prompt, "--compact", *args, code=code)

    def test_group_scope_review_history_and_summary(self):
        first = self.start("commit", "--group", "v1")
        tid = first["task_id"]
        other = self.query("fork", "-a", "codex", "--from", "parent", "--group", "v2", "-m", "do it")
        self.assertEqual(other["task"]["group"], "v2")
        self.assertEqual(self.query("status", "--group", "v1")[0]["workflow_state"], "awaiting_review")
        self.assertEqual(self.query("show", "--latest", "--group", "v1", "--compact")["task_id"], tid)
        self.assertEqual(self.query("resume", "--latest", "--group", "v1", "-m", "review")["task"]["task_id"], tid)
        self.cli("check", tid, "--", "false", code=1)
        self.assertEqual(self.query("tasks", "--state", "needs_attention")[0]["task_id"], tid)
        self.cli("check", tid, "--", "true")
        self.cli("status", tid, "done", "--require-check")
        self.assertEqual(self.query("tasks", "--group", "v1"), [])
        message = self.cli("list", "-C", ".", "--group", "v1", "-a", "codex").stdout
        self.assertIn("1 in history", message)
        self.assertIn("-C . -a codex --group v1 --all", message)
        result = self.query("list", "--group", "v1", "--summary", "--include-timings")
        self.assertEqual(result["states"], {"done": 1})
        self.assertEqual((result["task_count"], result["turn_count"], result["failed_turn_count"]), (1, 4, 1))
        self.assertEqual((result["commit_count"], result["tools_completed"], result["finished_checks"]), (1, 1, 2))
        self.assertGreater(result["cumulative_duration_sec"], 0)
        self.assertEqual(self.query("status", tid, "--group", "release")["group"], "release")
        self.assertIsNone(self.query("status", tid, "--clear-group")["group"])
        self.assertEqual(self.query("tasks", "--state", "done")[0]["task_id"], tid)
        self.query("status", "--dirty-check", code=1)
        self.query("status", tid, "failed", "--dirty-check", code=1)
        self.query("start", "-a", "codex", "-m", "invalid", "--group", " ", code=1)
        self.assertEqual(self.query("tasks", "--summary")["task_count"], 2)

    def test_worker_git_receipt_and_live_worktree_are_distinct(self):
        base = self.git("rev-parse", "HEAD")
        run = self.start("commit")
        tid = run["task_id"]
        head = self.git("rev-parse", "HEAD")
        self.assertEqual((run["head_before"], run["head_after"], run["commit_count"]), (base, head, 1))
        self.assertEqual(run["commits_created"], [{"hash": head, "subject": "worker change"}])
        self.assertTrue(run["working_tree_clean"])
        self.assertEqual((run["changed_count"], run["untracked_count"]), (1, 0))
        self.cli("check", tid, "--", "true")
        path = self.repo / "worker.txt"
        path.write_text("staged")
        self.git("add", "worker.txt")
        path.write_text("changed again")
        (self.repo / "two words").touch()
        live = self.query("status", tid, "--dirty-check")["dirty_check"]
        self.assertFalse(live["working_tree_clean"])
        self.assertEqual(live["staged"], ["worker.txt"])
        self.assertEqual(live["unstaged"], ["worker.txt"])
        self.assertEqual(live["untracked"], ["two words"])
        self.assertEqual(live["worker_turn"], 1)
        self.assertNotIn("dirty_check", self.query("status", tid))
        stored = self.query("show", tid, "--turn", "1")["turns"][0]["git"]
        compact = self.query("show", tid, "--turn", "1", "--compact")
        for key, value in stored.items():
            self.assertEqual(compact[key], value)
            self.assertEqual(value, run[key])
        self.repo.rename(self.root / "old")
        self.repo.mkdir()
        self.assertEqual(self.query("status", tid, "--dirty-check")["dirty_check"]["status"], "not_applicable")

    def test_env_priority_and_private_tmp_are_per_launch(self):
        flags = ["--nice", "1", "--env", "THREAD_COUNT=2", "--env", "MARKER=abc=def",
                 "--isolated-tmpdir", str(self.root)]
        tid = self.start("tmp", *flags)["task_id"]
        paths = [(self.repo / "actual-tmp").read_text()]
        for cmd in (["resume", tid], ["fork", "-a", "codex", "--from", "parent"]):
            self.cli(*cmd, "-m", "tmp", *flags)
            paths.append((self.repo / "actual-tmp").read_text())
        self.start("pause", *flags, "--idle-timeout", ".7", code=1)
        paths.append((self.repo / "actual-tmp").read_text())
        self.assertEqual(len(set(paths)), 4)
        for path in map(Path, paths):
            self.assertEqual(path.parent, self.root)
            self.assertFalse(path.exists())
        command = [sys.executable, "-c", "import os; print(os.environ.get('THREAD_COUNT','na'),os.environ.get('TMPDIR',''))"]
        check = json.loads(self.cli("check", tid, *flags, "--json", "--", *command).stdout)
        self.assertEqual(check["command"], command)
        self.assertTrue(check["summary"].startswith("2 "))
        self.assertFalse(Path(check["summary"][2:]).exists())
        again = self.query("check", tid, "--repeat", "--env", "THREAD_COUNT=3")
        self.assertTrue(again["summary"].startswith("3"))
        self.assertNotIn("abc=def", self.cli("show", tid, "--json").stdout)
        self.assertNotIn(b"abc=def", (self.home / "state.db").read_bytes())
        for args in (["--nice", "-1"], ["--env", "not-valid"], ["--env", "TMPDIR=bad", "--isolated-tmpdir"],
                     ["--isolated-tmpdir", str(self.root / "absent")]):
            self.cli("check", tid, *args, "--", "true", code=1)
        self.assertEqual(self.query("status", tid)["turn_number"], 4)

    def test_reconnect_empty_and_loopback_diagnosis(self):
        for prompt, code, status, reason in (("retry-ok", 0, "ok", None), ("retry-partial", 1, "error", "incomplete"),
                                              ("retry-failed", 1, "error", "provider_error"),
                                              ("empty", 1, "no_reply", "no_reply")):
            reply = self.start(prompt, code=code)
            self.assertEqual((reply["status"], reply["result_reason"]), (status, reason))
            self.assertEqual(reply["reconnect_count"], int(prompt.startswith("retry")))
            stored = self.query("show", reply["task_id"], "--compact")
            self.assertEqual(stored["result_reason"], reason)
            self.assertEqual(self.query("progress", reply["task_id"])["result_reason"], reason)
            if prompt == "retry-partial":
                self.assertEqual(stored["recovery"]["kind"], "incomplete")
                self.assertTrue(Path(stored["last_md"]).exists())
            if prompt == "empty":
                self.assertIsNone(stored["last_md"])
        listener = self.start("listener")
        self.assertIn("batonrun check " + listener["task_id"], " ".join(listener["warnings"]))
        self.assertNotIn("localhost", str(self.start("listener", "--permission", "read-only")["warnings"]))

    def test_interrupted_wrapper_keeps_changes_and_cleans_only_its_tmp(self):
        receipt = self.root / "receipt"
        sentinel = self.root / "batonrun-unrelated"
        sentinel.mkdir()
        with subprocess.Popen([CLI, "start", "-a", "codex", "-m", "interrupt", "--task-id-file", receipt,
                               "--isolated-tmpdir", self.root], cwd=self.repo, env=self.env) as worker:
            try:
                marker = self.repo / "actual-tmp"
                end = time.monotonic() + 5
                while (not marker.exists() or not marker.stat().st_size) and time.monotonic() < end:
                    time.sleep(.02)
                tmp = Path(marker.read_text())
                self.assertTrue(tmp.is_dir())
                tid = receipt.read_text().strip()
                # The worker can create the marker before the wrapper has drained stdout.
                # Kill after the event is durable, even if the progress snapshot lags behind.
                log = self.home / "logs" / tid / "turn-01.stdout.log"
                while b"Saving progress" not in log.read_bytes() and time.monotonic() < end:
                    time.sleep(.01)
                self.assertIn(b"Saving progress", log.read_bytes())
            finally:
                worker.kill()
                worker.wait(timeout=5)
        end = time.monotonic() + 3
        while tmp.exists() and time.monotonic() < end:
            time.sleep(.02)
        self.assertFalse(tmp.exists())
        self.assertTrue(sentinel.is_dir())
        status = self.query("status", tid, "--dirty-check")
        self.assertEqual(status["workflow_state"], "interrupted")
        self.assertEqual(status["dirty_check"]["last_agent_message"], "Saving progress")
        self.assertIn("actual-tmp", status["dirty_check"]["untracked"])
        self.assertEqual(self.query("tasks", "--state", "interrupted")[0]["task_id"], tid)

    def test_check_timeout_heartbeat_and_options_on_either_side_of_task(self):
        tid = self.start("ok")["task_id"]
        result = self.cli("check", "--isolated-tmpdir", self.root, "--json", tid, "--heartbeat-sec", "600",
                          "--tool-idle-timeout", "1.2", "--", sys.executable, "-c", "import time; time.sleep(4)", code=1)
        self.assertEqual(json.loads(result.stdout)["timeout_reason"], "tool_idle")
        alert = json.loads(result.stderr)
        self.assertEqual(alert["timeout_alert_reasons"], ["tool_idle"])
        self.assertEqual(alert["phase"], "tool")

    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 35), "SQLite DROP COLUMN needed for old fixture")
    def test_v5_migration_keeps_evidence_unknown(self):
        tid = self.start("commit")["task_id"]
        with closing(sqlite3.connect(self.home / "state.db")) as db, db:
            db.execute("DROP INDEX idx_tasks_group")
            db.execute("ALTER TABLE tasks DROP COLUMN group_name")
            for column in ("git_json", "tools_completed", "result_reason", "reconnect_count"):
                db.execute(f"ALTER TABLE turns DROP COLUMN {column}")
            db.execute("PRAGMA user_version=5")
        old = self.query("show", tid, "--compact")
        for key in ("commit_count", "head_before", "working_tree_clean", "tools_completed", "group", "reconnect_count"):
            self.assertIsNone(old[key])
        self.assertEqual(self.query("list", "--summary")["unknown_commit_turns"], 1)
        self.assertEqual(self.query("resume", tid, "-m", "continue", "--compact")["commit_count"], 0)

    def test_long_interval_warns_before_idle_timeout_and_preserves_last_update(self):
        receipt = self.root / "started"
        with subprocess.Popen([CLI, "start", "-a", "codex", "-m", "quiet", "--task-id-file", receipt,
                               "--heartbeat-sec", "600", "--timeout", "300", "--reasoning-idle-timeout", "3.2",
                               "--effort", "xhigh", "--json"], cwd=self.repo, env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
            end = time.monotonic() + 4
            while not receipt.exists() and time.monotonic() < end:
                time.sleep(.02)
            tid = receipt.read_text().strip()
            active = self.query("show", "--latest", "--running", "--compact")
            self.assertEqual((active["task_id"], active["status"]), (tid, "running"))
            reports = [json.loads(line) for line in self.cli("watch", tid, "--interval", "600", "--jsonl").stdout.splitlines()]
            stdout, stderr = proc.communicate(timeout=6)
        self.assertEqual(json.loads(stdout)["turn"]["timeout_reason"], "reasoning_idle")
        self.assertEqual([r["status"] for r in reports], ["running", "running", "timeout"])
        beats = [json.loads(line) for line in stderr.splitlines()]
        self.assertEqual([b["event"] for b in beats], ["warning", "heartbeat"])
        for alert in (reports[1], beats[1]):
            self.assertTrue(alert["timeout_alert"])
            self.assertEqual(alert["near_timeout_reason"], "reasoning_idle")
            self.assertLessEqual(alert["idle_remaining_sec"], .8)
            self.assertGreater(alert["rollout_bytes"], 0)
            self.assertIn("rollout_updated_at", alert)
        dirty = self.query("status", tid, "--dirty-check")["dirty_check"]
        self.assertEqual(dirty["last_agent_message"], "Writing report")
        self.assertEqual(self.start("ok", "--effort", "max", "--reasoning-idle-timeout", "0")["warning_count"], 0)

    def test_alert_deduplication_and_rearming(self):
        alerts = DeadlineAlerts()
        def sample(now, deadline=1000, since=0, limit=900, reason="tool_idle"):
            return _timeout_fields(now, deadline, 1000, since, limit, reason, alerts)
        self.assertFalse(sample(779)["timeout_alert"])
        self.assertEqual(sample(780)["near_timeout_reason"], "tool_idle")
        self.assertFalse(sample(781)["timeout_alert"])
        self.assertEqual(sample(880)["timeout_alert_reasons"], ["total"])
        self.assertEqual(sample(881, since=881)["near_timeout_reason"], "total")
        self.assertFalse(sample(882, deadline=1500, since=881)["timeout_alert"])
        self.assertTrue(sample(1381, deadline=1500, since=881)["timeout_alert"])
        self.assertEqual(sample(1390, deadline=None, since=1300, limit=100, reason="idle")["near_timeout_reason"], "idle")
