"""Public CLI regressions for run control, final responses and metadata contention."""
from __future__ import annotations

import fcntl
import json
import os
import select
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from batonrun.adapters import get_adapter
from batonrun.control import TurnControl, extend_turn
from batonrun.models import ModelSettings, RunRequest, SessionInfo, SessionMessage, SessionTranscript
from batonrun.runner import _terminate_process_group, run_process
from batonrun.service import BatonrunService
from batonrun.state import StateStore


CLI = Path(__file__).resolve().parents[1] / "bin" / "batonrun"
WORKER = '''#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
prompt = sys.stdin.read()
def emit(kind, **fields):
    print(json.dumps(dict(type=kind, **fields)), flush=True)
def tool(kind, id):
    emit("item." + kind, item=dict(id=id, type="command_execution", command=id))
def retries(count):
    for n in range(1, count+1):
        message = f"Reconnecting... {n}/5 (stream disconnected before completion: tls handshake eof)"
        emit("error", message=message)
        print(message, file=sys.stderr, flush=True)
sid = sys.argv[-2] if "resume" in sys.argv else "child-" + str(os.getpid())
if prompt in ("rollout-model", "other-native-turn"):
    from datetime import datetime, timezone
    sid = "a0000000-7111-4111-8111-111111111111" if prompt == "rollout-model" else "b0000000-7111-4111-8111-111111111111"
    root = Path(os.environ["CODEX_HOME"]) / "sessions"
    root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).isoformat()
    rows = [("event_msg", dict(type="task_started", turn_id="this-turn")),
            ("turn_context", dict(turn_id="this-turn", cwd=os.getcwd(), model="from-rollout", effort="max")),
            ("response_item", dict(type="message", role="user", content=prompt))]
    records = [dict(payload={}), dict(type="event_msg", payload=dict(type="task_started"), timestamp="invalid")]
    records.extend(dict(timestamp=stamp, ordinal=n, type=k, payload=p) for n, (k, p) in enumerate(rows))
    (root / f"rollout-fixture-{sid}.jsonl").write_text("".join(json.dumps(row) + "\\n" for row in records))
if prompt == "silent-exit": sys.exit(0)
if prompt in ("route-no-id", "route-parent", "route-child"):
    if prompt == "route-parent": emit("thread.started", thread_id=sys.argv[-2])
    if prompt == "route-child": emit("thread.started", thread_id=sid)
    with open("ignored-cache", "a") as cache: cache.write("called\\n")
    print("workspace routing discovery failed", file=sys.stderr)
    sys.exit(1)
emit("thread.started", thread_id=sid)
metadata = dict(model="reported-native", reasoning_effort="max") if prompt.startswith("live") else {}
if prompt == "other-native-turn": metadata["turn_id"] = "different-turn"
emit("turn.started", **metadata)
if prompt == "truncated":
    emit("item.completed", item=dict(type="agent_message", phase="commentary", text="Still working"))
    sys.exit(0)
if prompt in ("recovered","permanent","no-terminal","exit-bad","retry-no-reply"):
    retries(2)
if prompt == "permanent": emit("turn.failed", error=dict(message="quota exhausted"))
if prompt == "quota": emit("error", message="quota exhausted")
if prompt == "no-terminal": sys.exit(0)
if prompt == "file-only":
    Path(sys.argv[sys.argv.index("-o") + 1]).write_text("File final")
    sys.exit(0)
if prompt == "tool-quiet":
    tool("started","first")
    tool("started","second")
    tool("completed","second")
if prompt in ("think-quiet","tool-quiet","no-grace"): time.sleep(.53)
if prompt.startswith("grace"):
    tool("completed","test")
    time.sleep(.75 if prompt=="grace-ok" else 3)
if prompt.startswith("live"):
    emit("item.completed", item=dict(type="agent_message", phase="commentary", text="Checking the build."))
    tool("started","long-test")
    retries(2)
    for n in range(160):
        emit("diagnostic", data="x"*9000)
    tool("started", "short-test")
    tool("completed","short-test")
    Path("ready").touch()
    for _ in range(400):
        if Path("release").exists(): break
        time.sleep(.015)
    tool("completed","long-test")
if prompt.startswith("You are continuing"):
    Path("received").write_text(prompt)
text = "Verified worker reply." if prompt != "long" else "Final report " + "x"*3000
if prompt != "retry-no-reply":
    emit("item.completed", item=dict(type="agent_message", text=text, phase="final_answer"))
emit("turn.completed", usage=dict(output_tokens=9))
if prompt == "exit-bad": sys.exit(3)
'''


class RunControls(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "work"
        self.repo.mkdir()
        worker = self.root / "worker"
        worker.write_text(WORKER)
        worker.chmod(0o700)
        self.home = self.root / "state"
        self.env = dict(os.environ, BATONRUN_HOME=str(self.home), BATONRUN_CODEX_BIN=str(worker),
                        CODEX_HOME=str(self.root / "codex"), PYTHONIOENCODING="utf-8:strict")

    def cli(self, *args, expected=0):
        proc = subprocess.run([CLI, *map(str, args)], capture_output=True, text=True, env=self.env, timeout=12)
        self.assertEqual(proc.returncode, expected, (proc.stdout, proc.stderr))
        return proc

    def start(self, prompt, *args, expected=0):
        return json.loads(self.cli("start", "-a", "codex", "-C", self.repo, "-m", prompt, "--json",
                                   *args, expected=expected).stdout)

    def test_watch_pins_task_and_turn_and_finishes_before_next_interval(self):
        self.start("idle task awaiting review")
        id_file = self.root / "watch.id"
        with subprocess.Popen([CLI, "fork", "-a", "codex", "-C", self.repo, "--from", "existing-session",
                               "--permission", "readonly", "-m", "live", "--task-id-file", id_file,
                               "--json"], env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as worker:
            until = time.monotonic() + 6
            while not (self.repo / "ready").exists() and time.monotonic() < until:
                time.sleep(.02)
            self.assertTrue((self.repo / "ready").exists())
            tid = id_file.read_text().strip()
            pinned = BatonrunService(StateStore(self.home)).watch(tid, .02)
            self.assertEqual(next(pinned)["status"], "running")
            self.assertEqual(next(pinned)["status"], "running")
            with subprocess.Popen([CLI, "watch", "--latest", "--running", "-C", self.repo, "-a", "codex", "--interval", "600", "--jsonl"],
                                  env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as observer:
                try:
                    self.assertTrue(select.select([observer.stdout], [], [], 4)[0])
                    first = json.loads(observer.stdout.readline())
                    self.assertEqual((first["task_id"], first["turn_number"], first["status"]), (tid, 1, "running"))
                    self.assertEqual((first["permission"], first["fork_mode"], first["seed_summary_chars"],
                                      first["seed_summary_truncated"]), ("read-only", "native", 0, False))
                    (self.repo / "release").touch()
                    worker.communicate(timeout=5)
                    self.assertEqual(worker.returncode, 0)
                    self.cli("resume", tid, "-m", "follow-up")
                    self.start("another active task")
                    # This observer did not read the database between the first and second turns.
                    terminal = next(pinned)
                    self.assertEqual((terminal["turn_number"], terminal["status"]), (1, "ok"))
                    self.assertEqual(list(pinned), [])
                    out, err = observer.communicate(timeout=4)
                    self.assertEqual((observer.returncode, err), (0, ""))
                finally:
                    (self.repo / "release").touch()
                    if observer.poll() is None:
                        observer.terminate()
            self.assertEqual(len(out.splitlines()), 1)
            final = json.loads(out)
            self.assertEqual((final["turn_number"], final["status"], final["task_status"]), (1, "ok", "active"))
            self.assertEqual(final["last_agent_message"], "Checking the build.")
            self.assertTrue(final["last_agent_message_at"])
            self.assertEqual(final["recent_activities"][-1], "Finished long-test")
            self.assertEqual(final["tool_counts_by_type"], {"shell": 2})
            self.assertFalse(final["tool_counts_partial"])
            self.assertEqual(final["recent_agent_messages"], [
                {"text": "Checking the build.", "at": final["last_agent_message_at"], "truncated": False}])
            self.assertEqual(json.loads(self.cli("watch", tid, "--turn", 1, "--json").stdout)["turn_number"], 1)
            self.assertIsNone(json.loads(self.cli("progress", tid, "--json").stdout)["last_agent_message"])
            self.cli("watch", tid, "--interval", 0, expected=1)
            self.cli("watch", "--latest", "-C", self.repo, "--jsonl", expected=1)
            self.cli("progress", tid, "--turn", 9, "--json", expected=1)

    def test_old_sidecar_replays_only_the_bounded_window(self):
        run = self.start("truncated", expected=1)
        tid = run["task"]["task_id"]
        log = Path(run["turn"]["stdout_log"])
        sidecar = log.with_name("turn-01.progress.json")
        data = json.loads(sidecar.read_text())
        self.assertEqual(data.pop("last_agent_message"), "Still working")
        data.pop("last_agent_message_at")
        data.pop("recent_activities")
        data.pop("recent_agent_messages")
        data.pop("tool_counts_by_type")
        data.pop("tool_counts_partial")
        data["tools_completed"] = 5
        data["events_seen"] = 222  # Lifetime count from the old snapshot.
        sidecar.write_text(json.dumps(data))
        p = json.loads(self.cli("progress", tid, "--json").stdout)
        self.assertEqual((p["events_seen"], p["last_agent_message"], p["last_agent_message_at"]), (222, "Still working", None))
        self.assertEqual(p["recent_agent_messages"], [{"text": "Still working", "at": None, "truncated": False}])
        self.assertEqual(p["tool_counts_by_type"], {})
        self.assertTrue(p["tool_counts_partial"])
        with log.open("a") as stream:
            stream.write(json.dumps(dict(type="diagnostic", data="z"*70000)) + "\n")
        p = json.loads(self.cli("progress", tid, "--json").stdout)
        self.assertEqual((p["events_seen"], p["last_agent_message"], p["recent_activities"]), (222, None, []))

    def test_heartbeat_is_stderr_only_and_cannot_postpone_tool_idle(self):
        result = self.cli("start", "-a", "codex", "-C", self.repo, "-m", "tool-quiet", "--heartbeat-sec", ".07",
                          "--tool-idle-timeout", ".35", "--json", "--compact", expected=1)
        turn = json.loads(result.stdout)
        self.assertEqual(turn["timeout_reason"], "tool_idle")
        beats = [json.loads(line) for line in result.stderr.splitlines()]
        self.assertGreaterEqual(len(beats), 2)
        self.assertTrue(all(b["event"] == "heartbeat" and (b["task_id"], b["turn_number"]) == (turn["task_id"], 1)
                            for b in beats))
        self.assertEqual((beats[-1]["phase"], beats[-1]["tools_completed"]), ("tool", 1))
        watch = self.cli("watch", turn["task_id"], "--jsonl")
        self.assertEqual(json.loads(watch.stdout)["status"], "timeout")
        for action in (["resume", turn["task_id"]], ["fork", "-a", "codex", "-C", self.repo, "--from", "parent"]):
            run = self.cli(*action, "-m", "think-quiet", "--heartbeat-sec", ".12",
                           "--grace-on-active", "5", "--max-grace", "12", "--json")
            completed = json.loads(run.stdout)["turn"]
            self.assertEqual(completed["status"], "ok")
            snapshot = json.loads(self.cli("progress", completed["task_id"], "--json").stdout)
            self.assertEqual((snapshot["grace_used_sec"], snapshot["max_grace_sec"]), (0, 12))
            self.assertIn('"event": "heartbeat"', run.stderr)

    def test_cumulative_grace_requires_distinct_success_and_preserves_manual_extension(self):
        tid = self.start("ok")["task"]["task_id"]
        service = BatonrunService(StateStore(self.home))
        task = service.store.get_task(tid)
        reservation = service._new_turn(task, "resume", "codex", "review", task.active_session_id)
        clock = time.monotonic()
        parser = get_adapter("codex").output_parser()

        def finish(tool_id, success, elapsed):
            with patch("time.monotonic", return_value=clock + elapsed):
                parser.tool(tool_id, tool_id, finished=True, success=success)

        with service.store.running_turn(reservation) as turn:
            with TurnControl(turn, clock + 50, parser, grace=10, max_grace=25) as control:
                parser.tool("long", "long", finished=False)
                finish("unconfirmed", None, 45)
                self.assertFalse(control.total_expired(clock + 46, allow_grace=True))
                self.assertEqual(control.deadline, clock + 50)
                finish("one", True, 46)
                self.assertFalse(control.total_expired(clock + 46, allow_grace=True))
                self.assertEqual(control.deadline, clock + 60)
                finish("one", True, 55)
                self.assertFalse(control.total_expired(clock + 55, allow_grace=True))
                finish("failed", False, 56)
                self.assertFalse(control.total_expired(clock + 56, allow_grace=True))
                self.assertEqual(control.deadline, clock + 60)
                service.extend(tid, 7, turn.turn_number)
                finish("two", True, 58)
                self.assertFalse(control.total_expired(clock + 58, allow_grace=True))
                self.assertEqual(control.deadline, clock + 67)
                self.assertFalse(control.total_expired(clock + 65, allow_grace=True))
                finish("three", True, 73)
                self.assertFalse(control.total_expired(clock + 73, allow_grace=True))
                self.assertEqual(control.deadline, clock + 82)
                p = service.progress(tid)
                self.assertEqual((p["extended_sec"], p["grace_used_sec"], p["max_grace_sec"]), (7, 25, 25))
                finish("four", True, 81)
                self.assertTrue(control.total_expired(clock + 82, allow_grace=True))
            turn.status, turn.exit_code = "timeout", -124
        self.assertIn("3 extension", turn.warnings[-1])
        self.cli("start", "-a", "codex", "-C", self.repo, "-m", "invalid", "--max-grace", 60, expected=1)
        self.assertEqual(len(service.store.list_tasks()), 1)

    def test_network_failure_guidance_uses_verified_child_and_never_redispatches(self):
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        (self.repo / ".gitignore").write_text("ignored-cache\n")
        for prompt in ("route-no-id", "route-parent", "route-child"):
            args = ["start"] if prompt == "route-no-id" else ["fork", "--from", "parent"]
            result = self.cli(*args, "-a", "codex", "-C", self.repo, "-m", prompt, "--json", "--compact", expected=1)
            report = json.loads(result.stdout)
            tid = report["task_id"]
            advice = report["recovery"]
            self.assertEqual((advice["kind"], advice["dispatch"], advice["work_observed"]), ("transport_error", "attempted", False))
            self.assertEqual(report["changed_count"], 0)
            self.assertEqual(advice["next_action"], "inspect_then_resume" if prompt == "route-child" else "inspect_then_redispatch")
            self.assertEqual(report["task_status"], "active" if prompt == "route-child" else "failed")
            self.assertEqual(json.loads(self.cli("show", tid, "--json").stdout)["turns"][0]["recovery"], advice)
            self.assertIn(advice["hint"], self.cli("show", tid).stdout)
            if prompt != "route-child":
                self.cli("status", tid, "archived", "--note", "superseded")
        self.assertEqual((self.repo / "ignored-cache").read_text().splitlines(), ["called"]*3)
        self.assertNotIn("recovery", self.start("recovered")["turn"])

    def test_grace_rechecks_a_concurrent_phase_limit_change(self):
        tid = self.start("ok")["task"]["task_id"]
        service = BatonrunService(StateStore(self.home))
        for old_limit, new_limit in ((2, 0), (0, 2)):
            task = service.store.get_task(tid)
            turn = service._new_turn(task, "resume", "codex", "review", task.active_session_id)
            clock = time.monotonic()
            parser = get_adapter("codex").output_parser()
            with service.store.running_turn(turn), TurnControl(turn, clock + 10, parser, grace=5, max_grace=10) as control:
                control.start_idle(clock, 0, old_limit, None)
                parser.tool("long", "long", finished=False)
                with patch("time.monotonic", return_value=clock + 2):
                    parser.tool("check", "verify", finished=True, success=True)
                control.publish(clock + 2)
                service.extend(tid, number=turn.turn_number, tool_idle=new_limit)
                expired = control.total_expired(clock + 10, allow_grace=old_limit == 0)
                self.assertEqual(expired, new_limit > 0)
                self.assertEqual(service.progress(tid)["grace_used_sec"], 0 if expired else 5)
                turn.status, turn.exit_code = "ok", 0

    def test_inline_timings_success_errors_and_legacy_array(self):
        tid = self.start("ok")["task"]["task_id"]
        for command in (["progress", tid, "--compact"], ["show", tid, "--compact"], ["show", tid, "--last"],
                        ["status", tid, "--note", "checked"], ["list"]):
            result = self.cli(*command, "--json", "--include-timings")
            data = json.loads(result.stdout + result.stderr)
            self.assertEqual(set(data["timings_ms"]), {"total", "database", "recovery"})
            if command == ["list"]:
                self.assertEqual(data["tasks"][0]["task_id"], tid)
        self.assertIsInstance(json.loads(self.cli("list", "--json").stdout), list)
        result = self.cli("progress", "missing", "--json", "--include-timings", expected=1)
        error = json.loads(result.stdout + result.stderr)
        self.assertIn("error", error)
        self.assertIn("timings_ms", error)
        result = self.cli("progress", tid, "--json", "--timings")
        self.assertNotIn("timings_ms", json.loads(result.stdout))
        self.assertIn("timings_ms", json.loads(result.stderr))
        self.cli("progress", tid, "--json", "--timings", "--include-timings", expected=2)
        self.cli("show", tid, "--json", "--diff", "--include-timings", expected=1)

    def test_worker_files_are_owner_only_with_an_open_umask(self):
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        subprocess.run(["git", "-C", self.repo, "-c", "user.name=Test", "-c", "user.email=test@example.com",
                        "commit", "--allow-empty", "-qm", "base"], check=True)
        proc = subprocess.run([CLI, "start", "-a", "codex", "-C", self.repo, "--worktree", "-m", "file-only", "--json"],
                              env=self.env, umask=0, capture_output=True, text=True, timeout=12)
        self.assertEqual(proc.returncode, 0, (proc.stderr, proc.stdout))
        report = json.loads(proc.stdout)
        logdir = Path(report["turn"]["stdout_log"]).parent
        self.assertEqual((logdir / "turn-01.last.md").read_text(), "File final")
        for directory in (self.home, self.home / "logs", self.home / "locks", self.home / "worktrees",
                          Path(report["task"]["workdir"]), logdir):
            self.assertEqual(directory.stat().st_mode & 0o777, 0o700, directory)
        for path in [self.home / "state.db", *logdir.iterdir(), *(self.home / "locks").iterdir()]:
            self.assertEqual(path.stat().st_mode & 0o777, 0o600, path)

    def test_discovery_creates_private_cache_before_any_task(self):
        sessions = Path(self.env["CODEX_HOME"]) / "sessions"
        sessions.mkdir(parents=True)
        sid = "00000000-0000-4000-8000-000000000002"
        data = dict(type="session_meta", payload=dict(id=sid, cwd=str(self.repo)))
        (sessions / f"rollout-example-{sid}.jsonl").write_text(json.dumps(data) + "\n")
        proc = subprocess.run([CLI, "sessions", "--agent", "codex", "--json"], env=self.env, umask=0,
                              capture_output=True, text=True, timeout=12)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)[0]["session_id"], sid)
        self.assertFalse((self.home / "state.db").exists())
        self.assertEqual(self.home.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.home / "cache").stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.home / "cache/codex-sessions-v1.sqlite3").stat().st_mode & 0o777, 0o600)

    def test_permissions_check_reports_legacy_modes_without_changing_user_paths(self):
        for name in ("CODEX", "CLAUDE", "OPENCODE", "AGY"):
            self.env[f"BATONRUN_{name}_BIN"] = str(self.root / "uninstalled")
        def check(expected=0):
            return json.loads(self.cli("doctor", "--permissions", "--json", expected=expected).stdout)["permissions"]
        self.assertEqual(check()["status"], "not_created")
        self.assertFalse(self.home.exists())
        self.home.mkdir()
        self.home.chmod(0o755)
        logdir = self.home / "logs/t_12345678"
        logdir.mkdir(parents=True)
        for directory in (logdir.parent, logdir):
            directory.chmod(0o700)
        old_log = logdir / "turn-01.stdout.log"
        old_log.touch()
        old_log.chmod(0o644)
        checkout = self.home / "worktrees/t_12345678"
        checkout.mkdir(parents=True)
        for directory in (checkout.parent, checkout):
            directory.chmod(0o700)
        user_file = checkout / "source.py"
        user_file.touch()
        user_file.chmod(0o644)
        report = check(expected=1)
        self.assertEqual({e["path"] for e in report["examples"]}, {".", "logs/t_12345678/turn-01.stdout.log"})
        self.assertEqual(old_log.stat().st_mode & 0o777, 0o644)
        self.home.chmod(0o700)
        old_log.chmod(0o600)
        self.assertEqual(check()["status"], "ok")
        self.assertEqual(user_file.stat().st_mode & 0o777, 0o644)

    def test_native_terminal_retries_and_nonzero_exit(self):
        for prompt, status in (("recovered","ok"), ("permanent","error"), ("quota","error"),
                               ("no-terminal","error"), ("exit-bad","error"), ("retry-no-reply","no_reply"),
                               ("truncated","error"), ("file-only","ok")):
            with self.subTest(prompt=prompt):
                run = self.start(prompt, expected=int(status != "ok"))
                turn = run["turn"]
                self.assertEqual(turn["status"], status)
                self.assertTrue(run["task"]["active_session_id"])
                if prompt == "recovered":
                    self.assertFalse(turn["errors"])
                    self.assertEqual(len([s for s in turn["warnings"] if "Reconnecting" in s]), 2)
                    progress = json.loads(self.cli("progress", turn["task_id"], "--json").stdout)
                    self.assertEqual(progress["reconnect_count"], 2)
                elif status == "no_reply":
                    self.assertEqual((turn["reconnect_count"], turn["result_reason"]), (2, "no_reply"))
                    self.assertEqual(turn["recovery"]["kind"], "no_reply")
                elif status != "ok":
                    self.assertTrue(turn["errors"])
                    if prompt == "truncated":
                        self.assertFalse(Path(turn["stdout_log"]).with_name("turn-01.last.md").exists())
        tid = run["task"]["task_id"]
        response = self.cli("resume", tid, "-m", "silent-exit", "--json", expected=1)
        self.assertEqual(json.loads(response.stdout)["turn"]["status"], "error")

    def test_phase_idle_and_total_grace(self):
        for prompt, options, status, reason, grace in (
            ("think-quiet", ["--idle-timeout", ".2", "--reasoning-idle-timeout", "0"], "ok", None, False),
            ("think-quiet", ["--tool-idle-timeout", ".2", "--reasoning-idle-timeout", ".32"], "timeout", "reasoning_idle", False),
            ("tool-quiet", ["--tool-idle-timeout", ".28", "--reasoning-idle-timeout", "1.5"], "timeout", "tool_idle", False),
            ("tool-quiet", ["--tool-idle-timeout", "1.4", "--reasoning-idle-timeout", ".28"], "ok", None, False),
            ("think-quiet", ["--idle-timeout", ".23"], "timeout", "idle", False),
            ("grace-ok", ["--timeout", ".62", "--grace-on-active", "1.4"], "ok", None, True),
            ("grace-stop", ["--timeout", ".6", "--grace-on-active", ".45"], "timeout", "total", True),
            ("grace-stop", ["--idle-timeout", ".25", "--timeout", "1", "--grace-on-active", "3"], "timeout", "idle", False),
            ("no-grace", ["--timeout", ".35", "--grace-on-active", "3"], "timeout", "total", False),
        ):
            with self.subTest(prompt=prompt, options=options):
                turn = self.start(prompt, *options, expected=int(status!="ok"))["turn"]
                self.assertEqual((turn["status"], turn["timeout_reason"]), (status, reason))
                progress = json.loads(self.cli("progress", turn["task_id"], "--json").stdout)
                self.assertEqual(progress["grace_applied"], grace)
                self.assertIsNone(progress["remaining_sec"])
                self.assertIsNone(progress["current_tool_elapsed_sec"])
                self.assertEqual(any("grace" in w for w in turn["warnings"]), grace)

    def test_idle_termination_closes_extension_before_sending_signal(self):
        service = BatonrunService(StateStore(self.home))
        observed = []

        def terminate(proc):
            try:
                task = service.store.list_tasks()[0]
                with self.assertRaisesRegex(ValueError, "not executing"):
                    service.extend(task.task_id, 5, 1)
                observed.append(True)
            finally:
                _terminate_process_group(proc)

        with patch.dict(os.environ, self.env), patch("batonrun.runner._terminate_process_group", terminate):
            result = service.start_task(agent="codex", project_dir=str(self.repo), prompt="think-quiet",
                                        timeout_sec=4, reasoning_idle_timeout_sec=.25)
        self.assertEqual(observed, [True])
        self.assertEqual(result.turn.timeout_reason, "reasoning_idle")

    def test_standalone_parser_matches_run_classification(self):
        adapter = get_adapter("codex")
        retry = "Reconnecting... 2/5 (transport disconnected)"
        events = [dict(type="turn.started"), dict(type="error", message=retry),
                  dict(type="item.completed", item=dict(type="agent_message", text="answer")),
                  dict(type="turn.completed")]
        stream = "\n".join(map(json.dumps, events))
        outcome = adapter.parse_output(stream, retry)
        self.assertEqual((outcome.errors, outcome.warnings), ([], [retry]))
        self.assertIn(retry, adapter.parse_output(stream, retry, exit_code=3).errors)
        self.assertTrue(adapter.parse_output(json.dumps(events[0]), "").errors)

    def test_pipe_drain_and_missing_owner_cannot_acknowledge_extension(self):
        task_id = self.start("ok")["task"]["task_id"]
        service = BatonrunService(StateStore(self.home))
        task = service.store.get_task(task_id)
        pending = service._new_turn(task, "check", "check", "drain", task.active_session_id)
        delayed = "import time; time.sleep(.28); print('draining')"
        worker = f"import subprocess,sys; subprocess.Popen([sys.executable, '-c', {delayed!r}])"
        observed = []
        with service.store.running_turn(pending) as turn:
            _, info = service.store.current_turn(task_id)
            with TurnControl(turn, time.monotonic() + 5) as control:
                with self.assertRaisesRegex(ValueError, "already stopped"):
                    extend_turn(info, 1, self.root / "vanished.owner")

                def observe(line):
                    with self.assertRaisesRegex(ValueError, "not executing"):
                        service.extend(task_id, 2, turn.turn_number)
                    observed.append(line)

                result = run_process([sys.executable, "-c", worker], cwd=self.repo,
                                     control=control, on_stdout_line=observe)
            turn.status, turn.exit_code = "ok", result.exit_code
        self.assertEqual(observed, ["draining"])

    def test_live_progress_and_two_concurrent_extensions_survive_original_deadline(self):
        id_file = self.root / "job.id"
        proc = subprocess.Popen([CLI, "start", "-a", "codex", "-C", self.repo, "-m", "live", "--timeout", "1.8",
                                 "--model", "requested", "--effort", "high", "--task-id-file", id_file,
                                 "--json", "--compact"], env=self.env, text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        try:
            until = time.monotonic() + 5
            while not (self.repo / "ready").exists() and time.monotonic() < until:
                time.sleep(.02)
            self.assertTrue((self.repo / "ready").exists())
            tid = id_file.read_text().strip()
            self.assertIsNone(proc.poll())
            while time.monotonic() < until:
                p = json.loads(self.cli("progress", tid, "--json").stdout)
                if p["tools_completed"]: break
            self.assertEqual(p["phase"], "tool")
            self.assertTrue(p["near_timeout"])
            self.assertGreaterEqual(p["idle_elapsed_sec"], 0)
            self.assertIsNone(p["idle_remaining_sec"])
            self.assertEqual((p["requested_model"], p["requested_effort"]), ("requested","high"))
            self.assertEqual((p["effective_model"], p["effective_effort"]), ("reported-native","max"))
            self.assertEqual(p["effective_model_source"], "codex.turn.started")
            self.assertEqual((p["current_tool"], p["reconnect_count"], p["tools_completed"]), ("long-test", 2, 1))
            self.assertFalse(p["truncated"])
            self.assertGreater(p["current_tool_elapsed_sec"], 0)
            self.assertGreater(Path(p["stdout_log"]).stat().st_size, 1 << 20)
            self.cli("extend", tid, "--turn", 2, "--add", 10, expected=1)
            with ThreadPoolExecutor(2) as pool:
                results = list(pool.map(lambda _: json.loads(self.cli("extend", tid, "--turn", 1, "--add", 2, "--json").stdout), range(2)))
            self.assertEqual(sorted(r["extended_sec"] for r in results), [2, 4])
            time.sleep(1.82)
            p = json.loads(self.cli("progress", tid, "--json").stdout)
            self.assertEqual(p["status"], "running")
            self.assertGreater(p["remaining_sec"], 1)
            (self.repo / "release").touch()
            out, err = proc.communicate(timeout=6)
            self.assertEqual(proc.returncode, 0, (out, err))
            self.assertEqual(json.loads(out)["effective_effort_source"], "codex.turn.started")
            self.assertTrue(Path(json.loads(out)["last_md"]).is_file())
            self.cli("extend", tid, "--add", 1, expected=1)
            fallback = Path(p["stdout_log"]).with_name("turn-01.progress.json")
            fallback.write_text("invalid")
            p = json.loads(self.cli("progress", tid, "--json").stdout)
            self.assertTrue(p["truncated"])
            self.assertIsNone(p["current_tool_elapsed_sec"])
        finally:
            (self.repo / "release").touch()
            proc.communicate(timeout=8)

    def test_check_control_and_acceptance(self):
        tid = self.start("ok")["task"]["task_id"]
        self.cli("status", tid, "done", "--require-check", expected=1)
        check = self.cli("check", tid, "--tool-idle-timeout", ".2", "--json", "--", sys.executable,
                         "-c", "import time; time.sleep(2)", expected=1)
        self.assertEqual(json.loads(check.stdout)["timeout_reason"], "tool_idle")
        self.cli("status", tid, "--set", "done", "--require-check", expected=1)
        self.cli("check", tid, "--", sys.executable, "-c", "print('pass')")
        self.cli("status", tid, "done", "--require-check")
        self.cli("status", tid, "active", "--set", "done", expected=2)
        self.cli("resume", tid, "-m", "again")
        self.cli("status", tid, "--set", "done", "--require-check", expected=1)

    def test_check_extension_unlimited_and_stale_turn(self):
        tid = self.start("ok")["task"]["task_id"]
        release = self.repo / "release"
        script = ("import time\nfrom pathlib import Path\nPath('ready').touch()\n"
                  "while not Path('release').exists(): time.sleep(.025)")

        @contextmanager
        def checking(timeout):
            release.unlink(missing_ok=True)
            ready = self.repo / "ready"
            ready.unlink(missing_ok=True)
            with subprocess.Popen([CLI, "check", tid, "--timeout", timeout, "--json", "--", sys.executable, "-c", script],
                                  env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
                try:
                    until = time.monotonic() + 4
                    while not ready.exists() and time.monotonic() < until:
                        time.sleep(.02)
                    self.assertTrue(ready.exists())
                    yield
                finally:
                    release.touch()
                    out, err = proc.communicate(timeout=5)
                self.assertEqual(proc.returncode, 0, (out, err))

        with checking("0"):
            refused = self.cli("extend", tid, "--turn", 2, "--add", 1, "--json", expected=1)
            self.assertIn("unlimited", refused.stdout)
            self.cli("extend", tid, "--turn", 2, "--tool-idle-timeout", "6")
            p = json.loads(self.cli("progress", tid, "--json").stdout)
            self.assertEqual((p["phase"], p["idle_timeout_sec"]), ("tool", 6))
            self.assertGreater(p["idle_remaining_sec"], 0)
            self.assertFalse(p["near_timeout"])
            self.cli("extend", tid, "--turn", 2, "--reasoning-idle-timeout", "6", expected=1)
        with checking("3"):
            self.cli("extend", tid, "--turn", 2, "--add", 1, expected=1)
            extension = json.loads(self.cli("extend", tid, "--turn", 3, "--add", 15, "--json").stdout)
            original_remaining = extension["remaining_sec"] - extension["added_sec"]
            time.sleep(max(0, original_remaining) + 0.1)
            progress = json.loads(self.cli("progress", tid, "--json").stdout)
            self.assertEqual(progress["status"], "running")
            self.assertGreater(progress["remaining_sec"], 0)

    def test_early_grace_and_progress_fallback(self):
        with subprocess.Popen([CLI, "start", "-a", "codex", "-C", self.repo, "-m", "live", "--timeout", "8",
                               "--grace-on-active", "12", "--json"], env=self.env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as proc:
            try:
                until = time.monotonic() + 4
                ready = self.repo / "ready"
                while not ready.exists() and time.monotonic() < until:
                    time.sleep(.02)
                self.assertTrue(ready.exists())
                tid = StateStore(self.home).list_tasks()[0].task_id
                progress = json.loads(self.cli("progress", tid, "--json").stdout)
                self.assertTrue(progress["grace_applied"])
                self.assertGreater(progress["remaining_sec"], 12)
                self.cli("extend", tid, "--turn", 1, "--add", 1)
            finally:
                (self.repo / "release").touch()
                out, err = proc.communicate(timeout=6)
            self.assertEqual(proc.returncode, 0, (out, err))
        turn = json.loads(out)["turn"]
        self.assertEqual(len([s for s in turn["warnings"] if "grace" in s]), 1)
        sidecar = Path(turn["stdout_log"]).with_name("turn-01.progress.json")
        # A partial but syntactically valid sidecar must not hide native log evidence.
        sidecar.write_text(json.dumps(dict(task_id=tid, turn=1, events_seen=9999)))
        self.assertTrue(json.loads(self.cli("progress", tid, "--json").stdout)["truncated"])

    def test_last_reply_exact_turn_and_no_prompts(self):
        run = self.start("long")
        tid = run["task"]["task_id"]
        self.cli("check", tid, "--", sys.executable, "-c", "print(44)")
        report = json.loads(self.cli("inspect", tid, "--last-md", "--json").stdout)
        self.assertEqual(report["turn_number"], 1)
        self.assertGreater(len(report["report"]), 3000)
        self.assertNotIn("prompt", report)
        self.assertEqual(self.cli("show", tid, "--last").stdout, report["report"])
        def compact(number):
            return json.loads(self.cli("show", tid, "--turn", number, "--compact", "--json").stdout)
        self.assertEqual(compact(1)["last_md"], report["last_md"])
        self.assertIsNone(compact(2)["last_md"])
        self.assertIsNone(json.loads(self.cli("show", tid, "--last", "--turn", 2, "--json", expected=1).stdout)["report"])
        Path(report["last_md"]).unlink()
        self.assertIsNone(compact(1)["last_md"])
        self.assertEqual(self.cli("inspect", tid, "--last").stdout.strip(), run["turn"]["summary"])
        self.cli("resume", tid, "-m", "truncated", expected=1)
        self.assertIsNone(json.loads(self.cli("show", tid, "--last", "--json", expected=1).stdout)["report"])
        self.cli("show", tid, "--last", "--compact", "--json", expected=2)

    def test_metadata_current_schema_skips_schema_lock_and_wal_readers_continue(self):
        tid = self.start("ok")["task"]["task_id"]
        with ((self.home / "locks" / "schema.lock").open("rb") as lock,
              closing(sqlite3.connect(self.home / "state.db")) as db, db):
            fcntl.flock(lock, fcntl.LOCK_EX)
            db.execute("BEGIN IMMEDIATE")
            self.cli("progress", tid, "--json")
            self.cli("tasks", "--limit", 1, "--json")
            busy = self.cli("status", tid, "--set", "done", "--json", expected=1)
            self.assertIn("Retry", json.loads(busy.stdout)["error"])
            db.rollback()
            self.cli("status", tid, "--set", "done")

    def test_live_model_update_retries_without_blocking_the_worker_on_a_database_writer(self):
        tid = self.start("ok")["task"]["task_id"]
        store = StateStore(self.home, busy_timeout=2)
        turn = store.get_turn(tid)
        settings = ModelSettings(effective_model="reported", effective_model_source="test.event")
        with closing(sqlite3.connect(store.db_path)) as writer, writer:
            writer.execute("UPDATE turns SET status='running' WHERE id=?", (turn.id,))
            writer.commit()
            writer.execute("BEGIN IMMEDIATE")
            started = time.monotonic()
            store.record_model_settings(turn, settings)
            self.assertLess(time.monotonic() - started, 1)
            self.assertIsNone(turn.model_settings.effective_model)
            writer.rollback()
            store.record_model_settings(turn, settings)
            raw, = writer.execute("SELECT model_json FROM turns WHERE id=?", (turn.id,)).fetchone()
        self.assertEqual(turn.model_settings, settings)
        self.assertEqual(json.loads(raw)["effective_model_source"], "test.event")

    def test_idle_extension_wins_at_expiry_and_does_not_restart_the_clock(self):
        service = BatonrunService(StateStore(self.home))
        claim = TurnControl.expire_idle
        observations = []

        def intervene(control, now, last_activity):
            tid = control.turn.task_id
            before = service.progress(tid)
            service.extend(tid, number=1, reasoning_idle=2)
            after = service.progress(tid)
            observations.append((before, after))
            return claim(control, now, last_activity)

        with patch.dict(os.environ, self.env), patch.object(TurnControl, "expire_idle", intervene):
            run = service.start_task(agent="codex", project_dir=str(self.repo), prompt="think-quiet",
                                     timeout_sec=4, reasoning_idle_timeout_sec=.2)
        self.assertEqual(run.turn.status, "ok")
        before, after = observations[0]
        self.assertEqual((before["phase"], after["idle_timeout_sec"]), ("reasoning", 2))
        self.assertLess(after["idle_remaining_sec"], 2)
        self.assertIsNone(service.progress(run.task.task_id)["idle_remaining_sec"])
        self.cli("extend", run.task.task_id, "--reasoning-idle-timeout", 0, expected=1)

    def test_multiple_summaries_keep_order_and_share_one_character_budget(self):
        a, b = self.root / "design.md", self.root / "review.md"
        a.write_text("甲" * 8000)
        b.write_text("乙" * 8000)
        base = ["fork", "-a", "codex", "-C", self.repo, "--from", "review-parent", "-m", "implement", "--json"]
        seeds = ["--seed-summary", a, "--seed-summary", b]
        id_file = self.root / "fork.id"
        result = json.loads(self.cli(*base, *seeds, "--task-id-file", id_file).stdout)
        self.assertEqual(id_file.read_text().strip(), result["task"]["task_id"])
        received = (self.repo / "received").read_text()
        self.assertIn("## design.md\n\n" + a.read_text() + "\n\n## review.md\n\n" + b.read_text(), received)
        self.assertIn("16000", self.cli(*base, *seeds, "--seed-max-chars", 16000, expected=1).stdout)
        b.write_text("  ")
        self.assertIn("review.md", self.cli(*base, *seeds, expected=1).stdout)
        a.write_text("a" * 32001)
        self.cli(*base, "--seed-summary", a, expected=1)
        self.cli(*base, "--seed-summary", a, "--seed-max-chars", 33000)

    def test_cli_help_and_invalid_options_do_not_dispatch_or_create_check_turns(self):
        self.assertIn("Quick start", self.cli().stdout)
        tid = self.start("first")["task"]["task_id"]
        for args in ([tid, "--help"], ["--json", tid, "-h"]):
            self.assertIn("--repeat", self.cli("check", *args).stdout)
        for args in ([tid, "--typo", "--", "true"], ["--json", tid, "--timeout"], [tid, "--rep"]):
            self.cli("check", *args, expected=2)
        for args in ([tid], [tid, "--repeat"], [tid, "--repeat", "--", "true"], ["", "--", "true"]):
            self.cli("check", *args, expected=1)
        self.cli("show", tid, "--check", expected=1)
        self.cli("status", "-C", self.repo, "--set", "done", expected=1)
        self.cli("status", tid, "--require-check", expected=1)
        self.cli("resume", "", "-m", "wrong", expected=1)
        unknown = "t_12345678" if tid != "t_12345678" else "t_87654321"
        self.cli("resume", unknown, "-C", self.repo, "-a", "codex", "-m", "wrong", expected=1)
        self.cli("read", "", "-a", "antigravity", expected=1)
        self.cli("fork", "-C", self.repo, "-a", "codex", "--from", "", "-m", "wrong", expected=1)
        self.cli("resume", "--latest", "-C", "", "-m", "wrong", expected=1)
        self.cli("status", tid, "--note", "  ", expected=1)
        tasks = json.loads(self.cli("status", "-C", self.repo, "--json").stdout)
        self.assertEqual([(t["task_id"], t["turn_number"]) for t in tasks], [(tid, 1)])
        self.cli("check", tid, "true", "--help")
        self.assertEqual(json.loads(self.cli("show", tid, "--check", "--json").stdout)["command"], ["true", "--help"])

    def test_latest_scopes_permissions_and_turn_guard(self):
        first = self.start("review", "--permission", "readonly")["task"]["task_id"]
        other = self.root / "other"
        other.mkdir()
        self.cli("start", "-a", "codex", "-C", other, "-m", "unrelated")
        self.cli("check", first, "--", "true")
        progress = json.loads(self.cli("progress", first, "--json").stdout)
        self.assertEqual((progress["agent"], progress["action"]), ("codex", "check"))
        args = ["resume", "--latest", "-C", self.repo, "-a", "CODEX", "--json", "--compact"]
        reply = json.loads(self.cli(*args, "-m", "truncated", expected=1).stdout)
        self.assertEqual((reply["task_id"], reply["permission"]), (first, "read-only"))
        self.assertIn("--permission read-only", reply["recovery"]["hint"])
        service = BatonrunService(StateStore(self.home))
        with self.assertRaisesRegex(RuntimeError, "changed after --latest"):
            service.resume_task(first, expected_turn=2, prompt="wrong")
        second = self.start("other review")["task"]["task_id"]
        choices = json.loads(self.cli(*args, "-m", "ambiguous", expected=1).stdout)
        self.assertEqual({t["task_id"] for t in choices["candidates"]}, {first, second})
        self.assertFalse(choices["has_more"])
        self.assertNotIn("unrelated", choices["error"])
        self.assertEqual(service.store.get_task(first).turns_count, 3)
        self.assertEqual(service.store.get_task(second).turns_count, 1)
        self.cli("status", second, "done")
        updated = json.loads(self.cli(*args, "-m", "fix", "--permission", "write").stdout)
        self.assertEqual((updated["permission"], updated["turn_number"]), ("write", 4))

    def test_scoped_latest_list_and_timing_channels(self):
        first = self.start("first")["task"]["task_id"]
        other = self.root / "other"
        other.mkdir()
        self.cli("start", "-a", "codex", "-C", other, "-m", "different project")
        self.assertEqual(json.loads(self.cli("progress", "--latest", "-C", self.repo, "--json").stdout)["task_id"], first)
        second = self.start("second")["task"]["task_id"]
        self.assertIn("Multiple active", self.cli("inspect", "--latest", "-C", self.repo, expected=1).stderr)
        self.cli("status", second, "done")
        self.assertEqual(json.loads(self.cli("show", "--latest", "-C", self.repo, "-a", "codex", "--compact", "--json").stdout)["task_id"], first)
        self.cli("progress", "--latest", "-C", self.repo, "-a", "agy", expected=1)
        self.cli("extend", "--latest", "--add", 10, expected=2)
        for cmd in (["list", "-C", self.repo], ["progress", first], ["status", first, "active"]):
            out = self.cli(*cmd, "--timings", "--json")
            self.assertTrue(json.loads(out.stdout))
            timings = json.loads(out.stderr)["timings_ms"]
            self.assertEqual(set(timings), {"total", "database", "recovery"})
            self.assertGreaterEqual(timings["database"], 0)

    def test_running_filter_includes_done_and_checks_and_rejects_ambiguity(self):
        service = BatonrunService(StateStore(self.home))
        first = self.start("first", "--permission", "readonly")["task"]["task_id"]
        second = self.start("second")["task"]["task_id"]
        self.cli("status", first, "done")
        latest = ["progress", "--latest", "--running", "-C", self.repo, "-a", "codex", "--json"]
        self.assertIn("No running", self.cli(*latest, expected=1).stdout)
        self.cli("progress", first, "--running", expected=1)
        a, b = service.store.get_task(first), service.store.get_task(second)
        followup = service._new_turn(a, "resume", "codex", "review", a.active_session_id)
        followup.permission = "read-only"
        followup.model_settings = ModelSettings(effective_effort="high")
        with service.store.running_turn(followup) as resumed:
            listed = json.loads(self.cli("list", "--running", "--status", "done", "--json").stdout)
            self.assertEqual([(r["task_id"], r["permission"], r["last_duration_sec"]) for r in listed],
                             [(first, "read-only", None)])
            self.assertEqual(json.loads(self.cli(*latest).stdout)["turn_number"], 2)
            self.cli(*latest, "--turn", 1, expected=1)
            self.cli(*latest, "-a", "agy", expected=1)
            with service.store.running_turn(service._new_turn(b, "check", "check", "true", b.active_session_id)) as checking:
                self.assertIn(f"batonrun watch {second}", self.cli("status", "-C", self.repo).stdout)
                busy = self.cli("resume", "--latest", "-C", self.repo, "-m", "wait", expected=1)
                self.assertIn(f"batonrun watch {second}", busy.stderr)
                self.assertEqual({row["task_id"] for row in json.loads(self.cli("list", "--running", "--json").stdout)},
                                 {first, second})
                error = json.loads(self.cli(*latest, expected=1).stdout)["error"]
                self.assertIn(first, error)
                self.assertIn(second, error)
                checking.status = "ok"
            resumed.status = "ok"
        self.cli("check", first, "--", "true")
        rows = json.loads(self.cli("list", "--all", "--json").stdout)
        self.assertEqual(rows, json.loads(self.cli("list", "--status", "all", "--json").stdout))
        row = next(r for r in rows if r["task_id"] == first)
        self.assertEqual((row["last_turn_action"], row["last_turn_status"], row["permission"],
                          row["last_worker_turn_number"], row["effective_effort"]), ("check", "ok", "read-only", 2, "high"))
        self.assertGreaterEqual(row["last_duration_sec"], 0)

    def test_permissions_and_missing_binary_diagnostics_precede_dispatch(self):
        self.assertIn("--permission write", self.cli("start", "-a", "codex", "-C", self.repo, "-m", "test",
                      "--permission", "workspace-write", expected=2).stderr)
        denied = self.cli("start", "-a", "opencode", "-C", self.repo, "-m", "test", "--permission", "readonly",
                          "--json", expected=1)
        self.assertIn("does not support --permission read-only", denied.stdout)
        for binary, lookup in [(str(self.root / "missing"), "path"), ("batonrun-test-missing-worker", "PATH")]:
            self.env["BATONRUN_CODEX_BIN"] = binary
            receipt = self.root / "id"
            out = self.cli("fork", "--from", "a0000000-1111-4111-8111-111111111111",
                           "-a", "codex", "-C", self.repo, "-m", "test", "--worktree",
                           "--task-id-file", receipt, "--json", expected=1)
            data = json.loads(out.stdout)
            self.assertEqual(data["diagnostic"], dict(kind="cli_not_found", agent="codex", binary=binary,
                                                      lookup=lookup, override_env="BATONRUN_CODEX_BIN"))
            self.assertFalse(receipt.exists())
            self.assertEqual(json.loads(self.cli("list", "--all", "--json").stdout), [])
            self.assertFalse((self.home / "worktrees").exists())

    def test_concurrent_id_writers_publish_exactly_one_task(self):
        other = self.root / "other"
        other.mkdir()
        receipt = self.root / "shared.id"
        def launch(project):
            return subprocess.run([CLI, "start", "-a", "codex", "-C", project, "-m", "ok",
                                   "--task-id-file", receipt, "--json"], env=self.env, capture_output=True,
                                  text=True, timeout=8)
        with ThreadPoolExecutor(2) as pool:
            results = sorted(pool.map(launch, (self.repo, other)), key=lambda p:p.returncode)
        self.assertEqual([p.returncode for p in results], [0, 1])
        won, lost = (json.loads(p.stdout) for p in results)
        self.assertEqual(receipt.read_text(), won["task"]["task_id"] + "\n")
        self.assertIn("already exists", lost["turn"]["summary"])
        self.assertFalse(lost["turn"]["command"])

    def test_activity_preview_is_one_line_for_old_snapshots_and_log_fallback(self):
        run = self.start("ok")
        turn = run["turn"]
        log = Path(turn["stdout_log"])
        snapshot = log.with_name("turn-01.progress.json")
        text = ("stdout of the script\n" * 30).strip()
        data = json.loads(snapshot.read_text())
        data["last_activity"] = text
        snapshot.write_text(json.dumps(data))
        for fallback in (False, True):
            if fallback:
                snapshot.unlink()
                log.write_text(json.dumps(dict(type="item.completed", item=dict(type="agent_message", text=text))))
            p = json.loads(self.cli("progress", turn["task_id"], "--json").stdout)
            self.assertTrue(p["last_activity"])
            self.assertLessEqual(len(p["last_activity"]), 160)
            self.assertEqual(len(p["last_activity"].splitlines()), 1)

    def test_project_list_does_not_recover_other_projects(self):
        first = self.start("one")["task"]["task_id"]
        other = self.root / "other"
        other.mkdir()
        tid = json.loads(self.cli("start", "-a", "codex", "-C", other, "-m", "two", "--json").stdout)["task"]["task_id"]
        with closing(sqlite3.connect(self.home / "state.db")) as db, db:
            db.execute("UPDATE turns SET status='running' WHERE task_id=?", (tid,))
        self.assertEqual(json.loads(self.cli("list", "-C", self.repo, "--json").stdout)[0]["task_id"], first)
        with closing(sqlite3.connect(self.home / "state.db")) as db, db:
            self.assertEqual(db.execute("SELECT status FROM turns WHERE task_id=?", (tid,)).fetchone()[0], "running")
        self.cli("list", "-C", other)
        with closing(sqlite3.connect(self.home / "state.db")) as db, db:
            self.assertEqual(db.execute("SELECT status FROM turns WHERE task_id=?", (tid,)).fetchone()[0], "interrupted")

    def test_rollout_metadata_matches_only_this_worker_turn(self):
        first = self.start("rollout-model", "--model", "request", "--effort", "high")
        tr, tid = first["turn"], first["task"]["task_id"]
        self.assertEqual((tr["requested_model"], tr["requested_effort"]), ("request", "high"))
        self.assertEqual((tr["effective_model"], tr["effective_effort"]), ("from-rollout", "max"))
        self.assertEqual(tr["effective_effort_source"], "codex.rollout.turn_context")
        self.assertGreater(json.loads(self.cli("progress", tid, "--json").stdout)["rollout_bytes"], 0)
        # A matching prompt cannot override a different turn ID in the native stream.
        other = self.start("other-native-turn")["turn"]
        self.assertIsNone(other["effective_model"])
        self.assertNotIn("rollout_bytes", json.loads(self.cli("progress", other["task_id"], "--json").stdout))
        next_turn = json.loads(self.cli("resume", tid, "-m", "unreported", "--json").stdout)["turn"]
        self.assertIsNone(next_turn["requested_effort"])
        self.assertIsNone(next_turn["effective_model"])

    def test_provider_reports_do_not_infer_effort_from_model_name(self):
        cases = [
            ("agy", dict(event="init", init=dict(model="gemini-4-neon-xhigh")), "gemini-4-neon-xhigh", None),
            ("claude", dict(type="system", subtype="init", model="claude-reported", effort="high"), "claude-reported", "high"),
            ("opencode", dict(type="message.updated", properties=dict(info=dict(
                role="assistant", providerID="demo", modelID="local", variant="high"))), "demo/local", "high"),
            ("opencode", dict(type="step_start", part=dict(model=dict(id="free", providerID="demo", variant="default"))),
             "demo/free", "default"),
        ]
        for agent, event, model, effort in cases:
            parser = get_adapter(agent).output_parser()
            parser.feed(json.dumps(event))
            settings = parser.parsed.model_settings
            self.assertEqual((settings.effective_model, settings.effective_effort), (model, effort))
            self.assertIsNone(settings.requested_model)

    def test_opencode_uses_the_model_of_the_exact_assistant_message(self):
        root = self.root / "oc"
        root.mkdir()
        with closing(sqlite3.connect(root / "opencode.db")) as db, db:
            db.execute("CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT, data TEXT)")
            for session, message, role in (("current", "reply", "assistant"), ("other", "old", "assistant"),
                                           ("current", "user", "user")):
                body = json.dumps(dict(model=dict(id="demo", providerID="local", variant="high")))
                db.execute("INSERT INTO session_message VALUES (?,?,?,?)", (message, session, role, body))
        with patch.dict(os.environ, OPENCODE_DATA_DIR=str(root)):
            for message in ("reply", "old", "user", "missing"):
                parser = get_adapter("opencode").run_parser(self.repo, None)
                parser.feed(json.dumps(dict(type="step_start", sessionID="current",
                                           part=dict(sessionID="current", messageID=message))))
                parser.refresh_model(final=True)
                settings = parser.parsed.model_settings
                if message == "reply":
                    self.assertEqual((settings.effective_model, settings.effective_effort), ("local/demo", "high"))
                    self.assertEqual(settings.effective_model_source, "opencode.session_message")
                else:
                    self.assertIsNone(settings.effective_model)

    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 35), "fixture uses SQLite DROP COLUMN")
    def test_v3_turns_upgrade_without_inventing_historical_model(self):
        tid = self.start("old", "--model", "unknown-legacy")["task"]["task_id"]
        with closing(sqlite3.connect(self.home / "state.db")) as db, db:
            db.execute("ALTER TABLE turns DROP COLUMN model_json")
            db.execute("PRAGMA user_version=3")
        turn = json.loads(self.cli("show", tid, "--turn", 1, "--json").stdout)["turns"][0]
        self.assertIsNone(turn["effective_model"])
        self.assertIsNone(turn["requested_model"])
        self.assertEqual(turn["summary"], "Verified worker reply.")

    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 35), "fixture uses SQLite DROP COLUMN")
    def test_v4_fork_preserves_native_mode_and_unknown_seed_metadata(self):
        args = ["fork", "-a", "codex", "-C", self.repo, "--from", "a0000000-1111-4111-8111-111111111111",
                "-m", "ok", "--json", "--compact"]
        tid = json.loads(self.cli(*args).stdout)["task_id"]
        with closing(sqlite3.connect(self.home / "state.db")) as db, db:
            for name in ("seed_summary_chars", "seed_summary_truncated", "seed_source", "permission"):
                db.execute(f"ALTER TABLE turns DROP COLUMN {name}")
            db.execute("PRAGMA user_version=4")
        detail = json.loads(self.cli("progress", tid, "--json").stdout)
        self.assertEqual(detail["fork_mode"], "native")
        for key in ("seed_summary_chars", "seed_summary_truncated", "seed_source", "permission"):
            self.assertIsNone(detail[key])
        self.assertIsNone(json.loads(self.cli("list", "--all", "--json").stdout)[0]["permission"])

    def test_model_effort_on_three_actions(self):
        for action in ("start", "resume", "fork"):
            with self.subTest(action=action):
                req = RunRequest(action=action, workdir=str(self.repo), prompt="go", session_id="s",
                                 model="demo", effort="high")
                with patch.dict(os.environ, self.env):
                    cmd = get_adapter("codex").build_command(req).argv
                self.assertEqual(cmd[cmd.index("-c")+1], 'model_reasoning_effort="high"')
                for provider in ("agy","claude","opencode"):
                    adapter = get_adapter(provider)
                    with patch.object(adapter, "require_binary", return_value=provider):
                        if provider=="agy" and action=="fork": continue
                        cmd = adapter.build_command(req).argv
                    if provider == "opencode":
                        self.assertEqual(cmd[cmd.index("--model")+1], "demo#high")
                    else:
                        self.assertIn("high", cmd)
        adapter = get_adapter("opencode")
        with patch.object(adapter, "require_binary", return_value="opencode"):
            for model in (None, "provider/model#low"):
                req = RunRequest(action="start", workdir=".", prompt="go", model=model, effort="high")
                with self.assertRaisesRegex(ValueError, "requires|conflicts"):
                    adapter.build_command(req)
            req.model = "provider/model#high"
            self.assertIn("provider/model#high", adapter.build_command(req).argv)

    def test_native_fork_warning_counts_actual_user_turns_and_caps_file_reads(self):
        sid = "a0000000-1111-4111-8111-111111111111"
        source = self.root / "codex" / "sessions" / f"rollout-test-{sid}.jsonl"
        source.parent.mkdir(parents=True)
        for count, padding, warn in ((3, 0, False), (4, 0, True), (1, 260_000 + 4096, True)):
            with self.subTest(count=count, padding=padding):
                with source.open("w") as log:
                    for boilerplate in ("<environment_context>", "# AGENTS.md instructions", "<permissions instructions>"):
                        for content in (boilerplate, [dict(type="input_text", text=boilerplate)]):
                            print(json.dumps(dict(type="response_item", payload=dict(type="message", role="user",
                                                                                    content=content))), file=log)
                        print(json.dumps(dict(type="event_msg", payload=dict(type="user_message", message=boilerplate))), file=log)
                    for n in range(count):
                        for row in (dict(type="event_msg", payload=dict(type="user_message", message=str(n))),
                                    dict(type="response_item", payload=dict(type="message", role="user", content=str(n)))):
                            print(json.dumps(row), file=log)
                    if padding: print("x"*padding, file=log)
                fork = self.cli("fork", "-a", "codex", "-C", self.repo, "--from", sid, "-m", "ok", "--json")
                turn = json.loads(fork.stdout)["turn"]
                self.assertEqual(turn["fork_mode"], "native")
                self.assertEqual((turn["seed_source"], turn["seed_summary_chars"], turn["seed_summary_truncated"]),
                                 (None, 0, False))
                self.assertEqual("--auto-seed" in fork.stderr, warn)
                self.assertEqual(any("--auto-seed" in w for w in turn["warnings"]), warn)
                self.assertNotEqual(turn["session_id_after"], sid)

    def test_tracked_auto_seed_new_child_target_branch_budget_and_failure(self):
        git = ["git", "-C", str(self.repo), "-c", "user.name=Test", "-c", "user.email=test@localhost"]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "commit", "--allow-empty", "-qm", "base for worker"], check=True)
        base = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        subprocess.run([*git, "branch", "review-base", base], check=True)
        subprocess.run([*git, "commit", "--allow-empty", "-qm", "different main head"], check=True)
        parent = self.start("private original prompt")
        sid, tid = parent["task"]["active_session_id"], parent["task"]["task_id"]
        # Verification turns have independent logs and don't contribute to worker turn count.
        for _ in range(3): self.cli("check", tid, "--", "true")
        args = ["fork", "-a", "codex", "-C", self.repo, "--from", sid, "-m", "new", "--json"]
        self.assertNotIn("--auto-seed", self.cli(*args).stderr)
        for n in range(3): self.cli("resume", tid, "-m", f"private {n}")
        self.assertIn("--auto-seed", self.cli(*args).stderr)
        fork = json.loads(self.cli(*args, "--auto-seed", "--worktree", "review-base").stdout)
        self.assertEqual(fork["turn"]["fork_mode"], "context_seeded")
        self.assertEqual(fork["task"]["source_session_id"], sid)
        self.assertNotEqual(fork["task"]["active_session_id"], sid)
        received = (Path(fork["task"]["workdir"]) / "received").read_text()
        for value in (base, "base for worker", "Verified worker reply.", sid): self.assertIn(value, received)
        for value in ("private", "different main head"): self.assertNotIn(value, received)
        compact = json.loads(self.cli(*args, "--auto-seed", "--seed-max-chars", 15, "--compact").stdout)
        digest = (self.repo / "received").read_text().split("<PRIOR_SESSION_DIGEST>\n")[1].split("</PRIOR_SESSION_DIGEST>")[0]
        self.assertLessEqual(len(digest), 15)
        self.assertEqual((compact["fork_mode"], compact["seed_source"], compact["seed_summary_chars"],
                          compact["seed_summary_truncated"]), ("context_seeded", "auto", len(digest), True))
        handoff = self.root / "handoff.md"
        handoff.write_text("reviewed")
        for extra in (["--strict-native-fork"], ["--seed-summary", handoff], ["--seed-max-chars", "0"]):
            self.cli(*args, "--auto-seed", *extra, expected=1)
        self.cli("resume", tid, "-m", "truncated", expected=1)
        refused = self.cli(*args, "--auto-seed", expected=1)
        self.assertIn("--seed-summary", refused.stdout)

    def test_auto_seed_external_and_unverified_agy(self):
        sid = "c0000000-1111-4111-8111-111111111111"
        args = ["fork", "-a", "codex", "-C", self.repo, "--from", sid, "-m", "new", "--auto-seed", "--json"]
        self.cli(*args, expected=1)
        source = self.root / "codex" / "sessions" / f"rollout-{sid}.jsonl"
        source.parent.mkdir(parents=True)
        source.write_text(json.dumps(dict(type="session_meta", payload=dict(id=sid))) + "\n" +
                          json.dumps(dict(type="event_msg", payload=dict(type="task_complete", last_agent_message="external final"))) + "\n")
        self.cli(*args)
        self.assertIn("external final", (self.repo / "received").read_text())
        with source.open("a") as log:
            print(json.dumps(dict(type="event_msg", payload=dict(type="user_message", message="pending"))), file=log)
        self.cli(*args, expected=1)
        adapter = get_adapter("agy")
        transcript = SessionTranscript(SessionInfo("agy", sid, extra={"history_source":"unverified_branch"}),
                                       [SessionMessage("assistant", "retracted text")])
        with patch.object(type(adapter), "read_session", return_value=transcript):
            with self.assertRaisesRegex(ValueError, "--seed-summary"):
                BatonrunService(StateStore(self.home)).fork_task(agent="agy", project_dir=str(self.repo),
                    source_session_id=sid, prompt="new", auto_seed=True)


if __name__ == "__main__":
    unittest.main()
