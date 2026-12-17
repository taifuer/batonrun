"""End-to-end batch, execution environment and historical receipt tests."""
from __future__ import annotations

import json
import os
import shutil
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
if prompt == "batch":
    for i in range(7):
        subprocess.run(["git", "commit", "--allow-empty", "-qm", f"batch {i}"], check=True)
if prompt == "report":
    reply = "报告" * 1100 + "[file](sandbox:/mnt/data/result.txt)"
if prompt == "shared":
    tmp = Path(os.environ["TMPDIR"])
    reply = json.dumps([str(tmp), tmp.stat().st_mode & 0o7777, sorted(os.sched_getaffinity(0))])
if prompt == "hold":
    gate = Path(os.environ["CODEX_HOME"])
    gate.mkdir(exist_ok=True)
    (gate / "ready").touch()
    for _ in range(200):
        if (gate / "finish").exists(): break
        time.sleep(.05)
if prompt.startswith("loop"):
    for n in range(1, 5):
        time.sleep(.2)
        msg = f"Reconnecting... {n}/5 (idle timeout waiting for websocket)"
        if prompt != "loop-stderr":
            emit("error", message=msg)
        if prompt != "loop-stdout":
            print(msg, file=sys.stderr, flush=True)
        if prompt == "loop-recovered" and n == 2: break
    if prompt != "loop-recovered": time.sleep(3)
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

    def test_reconnect_stall_activity_and_file_heartbeat(self):
        for mode in ("loop", "loop-stdout", "loop-stderr"):
            heartbeat = self.root / (mode + ".jsonl")
            proc = self.cli("start", "-a", "codex", "-m", mode, "--json", "--compact",
                            "--heartbeat-file", heartbeat, "--reasoning-idle-timeout", ".95", "--timeout", "6",
                            "--auto-done", "--group", "stalls", code=1)
            receipt = json.loads(proc.stdout + proc.stderr)
            self.assertEqual(receipt["timeout_reason"], "reasoning_idle")
            self.assertEqual(receipt["task_status"], "active")
            self.assertEqual(receipt["recovery"]["next_action"], "inspect_then_split")
            self.assertLess(receipt["duration_sec"], 1.65)
            self.assertEqual(receipt["reconnect_count"], 4)
            self.assertEqual(heartbeat.stat().st_mode & 0o777, 0o600)
            beats = [json.loads(line) for line in heartbeat.read_text().splitlines()]
            alert = next(b for b in beats if b.get("stalled_reconnect_loop"))
            self.assertEqual(alert["consecutive_reconnects"], 2)
            self.assertGreater(alert["idle_elapsed_sec"], .35)
            self.assertIn("websocket", alert["last_reconnect_message"])
            self.assertLess(alert["last_productive_activity_at"], alert["last_reconnect_at"])
            tid = receipt["task_id"]
            for data in (receipt, self.query("show", tid, "--compact"), self.query("progress", tid)):
                self.assertTrue(data["stalled_reconnect_loop"])
                self.assertEqual(data["last_reconnect_at"], receipt["last_reconnect_at"])
            resumed = self.query("resume", tid, "-m", "loop-recovered", "--compact")
            self.assertIn("--seed-summary FILE", resumed["warnings"][0])
            self.assertEqual((resumed["status"], resumed["consecutive_reconnects"]), ("ok", 0))
            self.assertFalse(resumed["stalled_reconnect_loop"])
        summary = self.query("tasks", "--summary", "--group", "stalls")
        self.assertEqual(summary["worker_statuses"], {"ok": 3, "timeout": 3})
        self.assertEqual((summary["reconnect_count"], summary["reconnected_task_count"]), (18, 3))

    def test_large_rollout_and_configurable_reply(self):
        result = self.start("report", "--summary-chars", "2000")
        self.assertEqual(len(result["summary"]), 2000)
        self.assertTrue(result["summary_truncated"])
        self.assertIn("absolute local path", str(result["warnings"]))
        self.assertIn("sandbox:", Path(result["last_md"]).read_text())
        tid = result["task_id"]
        hidden = self.query("show", tid, "--compact", "--summary-chars", "0")
        self.assertEqual(hidden["summary"], "")
        self.assertGreater(hidden["summary_chars"], 2200)
        path = self.root / "native" / "sessions" / ("rollout-" + result["session_id"] + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as fp:
            fp.truncate(3 * 1024 * 1024)
        proc = self.cli("resume", tid, "-m", "more", "--json")
        self.assertIn("Large resume log", proc.stderr)
        self.assertIn("--auto-seed", json.loads(proc.stdout)["turn"]["warnings"][0])
        self.cli("start", "-a", "codex", "-m", "unused", "--summary-chars", "50", "--json", code=1)
        self.cli("show", tid, "--compact", "--summary-chars", "-1", "--json", code=1)
        self.assertEqual(len(self.query("tasks")), 1)

    def test_done_only_on_success_and_group_preview(self):
        def new(prompt, *flags, code=0):
            return self.start(prompt, "--group", "rel", *flags, code=code)

        def check(tid, *flags, ok=True):
            result = self.cli("check", tid, *flags, "--json", "--", "true" if ok else "false", code=0 if ok else 1)
            return json.loads(result.stdout)

        done = new("retry-ok", "--auto-done")
        self.assertEqual(done["task_status"], "done")
        empty = new("empty", "--auto-done", code=1)
        self.assertEqual(empty["task_status"], "active")
        after_empty = check(empty["task_id"], "--auto-done")
        self.assertIn("worker_no_reply", str(after_empty["warnings"]))
        self.assertEqual(after_empty["task_status"], "active")
        verified = new("done")["task_id"]
        check(verified)
        stale = new("stale")["task_id"]
        check(stale)
        self.query("resume", stale, "-m", "later")
        failed = new("failed")["task_id"]
        self.assertEqual(check(failed, "--auto-done", ok=False)["task_status"], "active")
        repeat = new("repeat")["task_id"]
        check(repeat)
        replay = self.query("check", repeat, "--repeat", "--auto-done", "--compact")
        self.assertEqual(replay["task_status"], "done")
        archived = new("archived")["task_id"]
        self.query("status", archived, "archived")
        self.assertEqual(check(archived, "--auto-done")["task_status"], "archived")
        other = self.start("other", "--group", "other")["task_id"]
        preview = self.query("status", "--group", "rel", "done", "--require-check", "--dry-run")
        self.assertEqual(preview["eligible"], [verified])
        self.assertEqual(preview["changed"], [])
        reasons = {s["task_id"]: s["reason"] for s in preview["skipped"]}
        self.assertEqual(reasons[stale], "needs_check")
        self.assertEqual(reasons[archived], "archived")
        self.assertEqual(reasons[failed], "check_error")
        self.assertEqual(reasons[done["task_id"]], "done")
        self.assertNotIn(other, reasons)
        closed = self.query("status", "-C", ".", "--group", "rel", "--set", "done", "--require-check")
        self.assertEqual(closed["changed"], [verified])
        self.assertEqual(self.query("status", "--group", "rel", "done")["changed"], [stale])
        stats = self.query("tasks", "-C", ".", "--group", "rel", "--summary")
        self.assertEqual((stats["passed_checks"], stats["failed_checks"]), (6, 1))
        self.assertAlmostEqual(stats["check_pass_rate"], 6/7, places=4)
        self.assertEqual(stats["failed_worker_turns"], 1)
        self.assertEqual(stats["states"]["done"], 4)
        self.assertGreater(stats["wall_span_sec"], 0)
        self.cli("status", "--dry-run", code=1)

    def test_commit_history_not_limited_to_preview(self):
        run = self.start("batch", "--group", "release")
        self.assertEqual((len(run["commits_created"]), run["commits_omitted"]), (5, 2))
        report = self.query("tasks", "--summary", "--group", "release")
        self.assertTrue(report["commits_complete"])
        self.assertEqual(report["unique_commit_count"], 7)
        self.assertEqual({c["subject"] for c in report["commits_created"]}, {f"batch {i}" for i in range(7)})
        # Older receipts retained only the first five hashes. Repeated hashes
        # still count per turn, but must appear only once in the release list.
        other = self.start("short", "--group", "release")
        with closing(sqlite3.connect(self.home / "state.db")) as db, db:
            old = json.dumps(dict(commit_count=7, commits_created=run["commits_created"]))
            db.execute("UPDATE turns SET git_json=? WHERE task_id=?", (old, run["task_id"]))
            repeated = json.dumps(dict(commit_count=1, commits_created=run["commits_created"][:1]))
            db.execute("UPDATE turns SET git_json=? WHERE task_id=?", (repeated, other["task_id"]))
        mixed = self.query("tasks", "--summary", "--group", "release")
        self.assertEqual((mixed["commit_count"], mixed["unique_commit_count"]), (8, 5))
        self.assertEqual(mixed["partial_commit_turns"], 1)
        self.assertFalse(mixed["commits_complete"])

    @unittest.skipUnless(hasattr(os, "sched_getaffinity"), "requires Linux CPU affinity")
    def test_resource_controls_reach_worker_and_check(self):
        cpu = min(os.sched_getaffinity(0))
        flags = ("--cpus", f"{cpu}-{cpu},{cpu}", "--isolated-tmpdir", self.root, "--isolated-tmpdir-shared")
        started = self.start("shared", *flags)
        tid = started["task_id"]
        for result in (started, self.query("resume", tid, "-m", "shared", *flags, "--compact"),
                       self.query("fork", "-a", "codex", "--from", "parent", "-m", "shared", *flags, "--compact")):
            tmp, mode, cpus = json.loads(result["summary"])
            self.assertEqual((mode, cpus), (0o1777, [cpu]))
            self.assertFalse(Path(tmp).exists())
        if shutil.which("ionice"):
            script = ("import os,subprocess; print(sorted(os.sched_getaffinity(0)),"
                      " oct(os.stat(os.environ['TMPDIR']).st_mode & 0o7777),"
                      " subprocess.check_output(['ionice'], text=True).strip())")
            result = self.cli("check", tid, *flags, "--ionice-idle", "--json", "--compact",
                              "--summary-chars", "100", "--", sys.executable, "-c", script)
            self.assertEqual(json.loads(result.stdout)["summary"].strip(), f"[{cpu}] 0o1777 idle")
            last = self.cli("check", tid, *flags, "--ionice-idle", "--repeat", "--json", "--compact", "--summary-chars", "1")
            self.assertEqual(json.loads(last.stdout)["summary"], "…")
        for value in ("", "1:4", "3-2", "0-999999999", str(max(os.sched_getaffinity(0)) + 1)):
            self.assertIn("--cpus", self.start("invalid", "--cpus", value, code=1)["error"])
        self.assertEqual(len(self.query("tasks")), 2)

    def test_heartbeat_file_is_new_and_check_flags_do_not_leak(self):
        path = self.root / "beat"
        proc = self.cli("start", "-a", "codex", "-m", "done", "--heartbeat-file", path,
                        "--reasoning-idle-timeout", "300", "--effort", "xhigh", "--json", "--compact")
        self.assertFalse(proc.stderr)
        tid = json.loads(proc.stdout)["task_id"]
        self.assertEqual(json.loads(path.read_text())["event"], "warning")
        saved = path.read_bytes()
        link = self.root / "link"
        link.symlink_to(path)
        for target in (path, link, self.root / "missing" / "file"):
            self.assertIn("--heartbeat-file", self.start("invalid", "--heartbeat-file", target, code=1)["error"])
        self.assertEqual(saved, path.read_bytes())
        beat = self.root / "check.jsonl"
        self.start("invalid", "--task-id-file", beat, "--heartbeat-file", beat, code=1)
        self.assertFalse(beat.exists())
        cmd = (sys.executable, "-c", "import sys,time;time.sleep(.35);print(*sys.argv[1:])", "--cpus", "child")
        check = self.cli("check", tid, "--heartbeat-file", beat, "--heartbeat-sec", ".1", "--json", "--compact", "--", *cmd)
        self.assertEqual(json.loads(check.stdout + check.stderr)["summary"].strip(), "--cpus child")
        self.assertEqual(json.loads(beat.read_text().splitlines()[0])["event"], "heartbeat")
        self.assertEqual(len(self.query("tasks")), 1)

    def test_concurrent_readers_exclude_same_session_writers_and_checks(self):
        gate = self.root / "native"
        readonly = ("--permission", "read-only", "--lock-wait", "0")
        cmd = [CLI, "start", "-a", "codex", "-m", "hold", "--group", "held", *readonly, "--json"]
        with subprocess.Popen(cmd, cwd=self.repo, env=self.env, text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as proc:
            try:
                for _ in range(100):
                    if (gate / "ready").is_file() or proc.poll() is not None:
                        break
                    time.sleep(.05)
                self.assertTrue((gate / "ready").exists())
                running = self.query("status", "--group", "held")[0]
                tid = running["task_id"]
                other = self.start("independent", *readonly)
                self.assertEqual(other["status"], "ok")
                for flags in (("--permission", "write"), ("--permission", "auto"), ("--permission", "yolo"),
                              ("--permission", "read-only", "--extra-arg=--flag"),
                              ("--permission", "read-only", "--add-dir", str(self.root))):
                    result = self.start("blocked", *flags, "--lock-wait", "0", code=1)
                    self.assertIn("Workdir is busy", result["error"])
                blocked = self.query("resume", tid, "-m", "blocked", *readonly, code=1)
                self.assertIn("Workdir is busy", blocked["error"])
                self.assertIn("Workdir is busy", self.cli("check", other["task_id"], "--lock-wait", "0",
                                                          "--", "true", code=1).stderr)
                report = self.query("status", "--group", "held", "done")
                self.assertEqual(report["skipped"], [{"task_id": tid, "reason": "running"}])
            finally:
                (gate / "finish").touch()
                out, err = proc.communicate(timeout=8)
        self.assertEqual(proc.returncode, 0, (out, err))
        self.assertEqual(self.query("resume", tid, "-m", "later", *readonly)["turn"]["turn_number"], 2)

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
