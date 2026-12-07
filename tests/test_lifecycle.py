"""Regression cases for dispatch, crash recovery and worktree rollback."""
import fcntl
import json
import os
import select
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest import mock

from batonrun.adapters.codex import CodexAdapter
from batonrun.runner import workdir_lock
from batonrun.service import BatonrunService
from batonrun.state import StateStore


CLI = Path(__file__).resolve().parents[1] / "bin" / "batonrun"
WORKER = '''#!/usr/bin/env python3
import json
import os
import sys
import time
from pathlib import Path
args = sys.argv[1:]
prompt = sys.stdin.read().strip()
sid = args[-2] if "resume" in args else "test-child"
if prompt == "change id":
    sid = "different-child"
if prompt == "echo parent":
    print(json.dumps({"type": "thread.started", "thread_id": args[-2]}), flush=True)
if prompt != "no id":
    print(json.dumps({"type": "thread.started", "thread_id": sid}), flush=True)
if prompt == "conflict and hold":
    for different in ("different-child", sid):
        print(json.dumps({"type":"thread.started", "thread_id":different}), flush=True)
    time.sleep(20)
if prompt in ("hold", "delay", "idle"):
    print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"Starting inspection."}}), flush=True)
    time.sleep(20 if prompt == "hold" else 0.6)
if prompt == "bytes":
    with open(b"file-\\xff", "wb") as fp:
        fp.write(b"content")
print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"OK"}}), flush=True)
print(json.dumps({"type":"turn.completed","usage":{}}), flush=True)
'''


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "project"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "--allow-empty", "-qm", "base")
        self.worker = self.root / "worker"
        self.worker.write_text(WORKER)
        self.worker.chmod(0o700)
        self.db = StateStore(self.root / "batonrun")
        env = mock.patch.dict(os.environ, {"BATONRUN_HOME": str(self.db.home), "BATONRUN_CODEX_BIN": str(self.worker)})
        env.start()
        self.addCleanup(env.stop)
        self.service = BatonrunService(self.db)

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True)

    def start(self, prompt, **kwargs):
        return self.service.start_task(agent="codex", project_dir=str(self.repo), prompt=prompt, **kwargs)

    def test_running_row_progress_and_recovery_after_outer_sigkill(self):
        with subprocess.Popen([CLI, "start", "-a", "codex", "-C", self.repo, "-m", "hold", "--json"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as wrapper:
            try:
                deadline = time.monotonic() + 8
                progress = {}
                while time.monotonic() < deadline:
                    tasks = self.db.list_tasks()
                    if tasks:
                        progress = self.service.progress(tasks[0].task_id)
                        if progress["active_session_id"] and progress["last_activity"]:
                            break
                    if wrapper.poll() is not None:
                        self.fail(wrapper.stderr.read())
                    time.sleep(.025)
                self.assertEqual(progress["status"], "running")
                self.assertEqual(progress["turn_number"], 1)
                self.assertEqual(progress["active_session_id"], "test-child")
                self.assertIn("Starting inspection", progress["last_activity"])
                tid = progress["task_id"]
                first_log = Path(progress["stdout_log"]).read_bytes()
            finally:
                wrapper.kill()
                wrapper.wait(timeout=5)
        interrupted = self.db.get_turn(tid)
        self.assertEqual(interrupted.status, "interrupted")
        self.assertEqual(interrupted.session_id_after, "test-child")
        next_round = self.service.resume_task(tid, prompt="continue", lock_wait_sec=3)
        self.assertEqual(next_round.turn.turn_number, 2)
        self.assertEqual(next_round.turn.status, "ok")
        self.assertEqual(next_round.turn.command[-2], "test-child")
        self.assertEqual(Path(interrupted.stdout_log).read_bytes(), first_log)
        self.assertEqual([t.status for t in self.db.list_turns(tid)], ["interrupted", "ok"])

    def test_lifecycle_and_worker_identity(self):
        first = self.start("ok")
        tid = first.task.task_id
        self.db.update_task(tid, status="done")
        with self.assertRaisesRegex(ValueError, "belongs to codex"):
            self.service.resume_task(tid, agent="agy", prompt="wrong")
        self.assertEqual(self.db.get_task(tid).turns_count, 1)
        review = self.service.resume_task(tid, permission="read-only", prompt="audit")
        self.assertEqual(review.task.status, "done")
        reviewed = self.service.resume_task(tid, permission="read-only", reopen=True, prompt="reopen")
        self.assertEqual(reviewed.task.status, "active")
        self.db.update_task(tid, status="done")
        conflict = self.service.resume_task(tid, prompt="change id")
        self.assertEqual(conflict.task.status, "active")
        self.assertEqual(conflict.turn.status, "error")
        self.assertEqual(conflict.task.active_session_id, "test-child")
        self.db.update_task(tid, status="archived")
        with self.assertRaisesRegex(RuntimeError, "archived"):
            self.service.resume_task(tid, prompt="closed")
        no_id = self.start("no id")
        self.assertEqual((no_id.turn.status, no_id.task.status, no_id.task.active_session_id),
                         ("error", "failed", None))

    def test_conflicting_native_ids_stay_revoked_across_sigkill_and_log_rotation(self):
        for action in ("start", "fork", "resume"):
            with self.subTest(action=action):
                args = [CLI, action, "-a", "codex", "-C", self.repo, "-m", "conflict and hold", "--json"]
                expected_id = None
                if action == "fork":
                    args += ["--from", "parent"]
                if action == "resume":
                    existing = self.start("ok")
                    expected_id = existing.task.active_session_id
                    args += [existing.task.task_id]
                found = None
                with subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as wrapper:
                    try:
                        deadline = time.monotonic() + 8
                        while time.monotonic() < deadline:
                            for task in self.db.list_tasks():
                                tr = self.db.get_turn(task.task_id)
                                if tr and tr.action == action and tr.status == "running" and tr.errors:
                                    found = tr
                                    break
                            if found:
                                break
                            if wrapper.poll() is not None:
                                self.fail(wrapper.stderr.read())
                            time.sleep(.025)
                        self.assertIsNotNone(found)
                        self.assertIn("conflicting session ID", found.errors[0])
                        self.assertEqual(self.db.get_task(found.task_id).active_session_id, expected_id)
                        self.assertEqual(found.session_id_after, expected_id)
                    finally:
                        wrapper.kill()
                        wrapper.wait(timeout=5)
                # The durable rejection must survive partial/missing worker logs.
                Path(found.stdout_log).write_text('{"type":"thread.started","thread_id":"test-child"}\n')
                recovered = self.db.get_turn(found.task_id)
                self.assertEqual(recovered.status, "interrupted")
                self.assertEqual(recovered.session_id_after, expected_id)
                if action == "resume":
                    self.assertEqual(self.service.resume_task(found.task_id, prompt="more").turn.status, "ok")
                else:
                    with self.assertRaisesRegex(RuntimeError, "no verified active_session_id"):
                        self.service.resume_task(found.task_id, prompt="more")

    def test_crash_rechecks_late_identity_events_even_with_an_earlier_persisted_id(self):
        first = self.service.fork_task(agent="codex", project_dir=str(self.repo), source_session_id="parent",
                                       prompt="echo parent")
        self.assertEqual((first.turn.status, first.task.active_session_id), ("ok", "test-child"))
        with closing(sqlite3.connect(self.db.db_path)) as db, db:
            db.execute("UPDATE turns SET status='running' WHERE id=?", (first.turn.id,))
        self.assertEqual(self.db.get_turn(first.task.task_id).session_id_after, "test-child")
        with closing(sqlite3.connect(self.db.db_path)) as db, db:
            db.execute("UPDATE turns SET status='running', errors_json='[]' WHERE id=?", (first.turn.id,))
        # Model death between the log flush and the parser transaction for a later event.
        with Path(first.turn.stdout_log).open("a") as log:
            log.write('{"type":"thread.started","thread_id":"other-child"}\n')
        recovered = self.db.get_turn(first.task.task_id)
        self.assertTrue(any("conflicting session ID" in e for e in recovered.errors))
        self.assertIsNone(recovered.session_id_after)
        self.assertIsNone(self.db.get_task(first.task.task_id).active_session_id)

    def test_killing_start_while_it_waits_does_not_create_an_empty_task(self):
        self.db.ensure_initialized()
        with workdir_lock(self.db.locks_root, self.repo), subprocess.Popen(
            [CLI, "start", "-a", "codex", "-C", self.repo, "-m", "queued", "--stream"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        ) as wrapper:
            try:
                self.assertTrue(select.select([wrapper.stderr], [], [], 6)[0])
                self.assertIn(b"Waiting for workdir lock", wrapper.stderr.readline())
                self.assertEqual(self.db.list_tasks(status="all"), [])
            finally:
                wrapper.kill()
                wrapper.wait(timeout=5)
        self.assertEqual(self.db.list_tasks(status="all"), [])

    def test_external_enrollment_timeout_cannot_bind_an_unused_project(self):
        wrong = self.root / "wrong"
        wrong.mkdir()
        self.db.ensure_initialized()
        with workdir_lock(self.db.locks_root, wrong), self.assertRaisesRegex(RuntimeError, "Workdir is busy"):
            self.service.resume_task("external-worker", agent="codex", project_dir=str(wrong),
                                     prompt="busy", lock_wait_sec=0)
        self.assertEqual(self.db.list_tasks(status="all"), [])
        successful = self.service.resume_task("external-worker", agent="codex", project_dir=str(self.repo), prompt="ok")
        self.assertEqual((successful.task.turns_count, successful.task.workdir), (1, str(self.repo)))

    def test_concurrent_external_enrollments_with_different_projects_share_the_winner(self):
        other = self.root / "other-project"
        other.mkdir()
        self.db.ensure_initialized()
        before_registration = threading.Barrier(2)
        add_turn = StateStore.add_turn
        def reserve(store, turn, *, new_task=None, relocate_from=None):
            if new_task is not None and turn.action == "resume":
                before_registration.wait(timeout=6)
            return add_turn(store, turn, new_task=new_task, relocate_from=relocate_from)
        def resume(directory):
            return BatonrunService(StateStore(self.db.home)).resume_task(
                "external-worker", agent="codex", project_dir=str(directory), prompt="continue")
        with mock.patch.object(StateStore, "add_turn", reserve), ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(resume, [self.repo, other]))
        tasks = self.db.list_tasks(status="all")
        self.assertEqual(len(tasks), 1)
        self.assertEqual({result.task.task_id for result in results}, {tasks[0].task_id})
        self.assertEqual(sorted(result.turn.turn_number for result in results), [1, 2])
        for result in results:
            argv = result.turn.command
            self.assertEqual(argv[argv.index("-C") + 1], tasks[0].workdir)
        self.assertEqual(list(self.db.logs_root.iterdir()), [self.db.logs_root / tasks[0].task_id])

    def test_explicit_project_corrects_a_legacy_empty_raw_enrollment_only_on_dispatch(self):
        old = self.root / "stale"
        old.mkdir()
        sid = "a6acd7e4-1111-4111-8111-111111111111"
        draft = self.db.create_task(title="Legacy enrollment", agent="codex", project_dir=str(old), workdir=str(old),
                                    source_session_id=sid, active_session_id=sid, notes="Keep this note.")
        def resume():
            return self.service.resume_task(sid, agent="codex", project_dir=str(self.repo), prompt="ok",
                                            lock_wait_sec=0)
        with workdir_lock(self.db.locks_root, self.repo), self.assertRaisesRegex(RuntimeError, "Workdir is busy"):
            resume()
        with workdir_lock(self.db.locks_root, old), self.assertRaisesRegex(RuntimeError, "Previous workdir is busy"):
            resume()
        self.assertEqual(self.db.get_task(draft.task_id).workdir, str(old))
        for name in ("turn-01.stdout.log", "turn-01.stderr.log", "turn-01.diff", "turn-01.last.md", "other.evidence"):
            artifact = self.db.task_log_dir(draft.task_id) / name
            artifact.write_bytes(b"old worker evidence, keep")
            with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, "Cannot move the existing enrollment"):
                resume()
            self.assertEqual(artifact.read_bytes(), b"old worker evidence, keep")
            artifact.unlink()
        result = resume()
        self.assertEqual((result.task.task_id, result.task.workdir, result.task.turns_count),
                         (draft.task_id, str(self.repo), 1))
        self.assertEqual((result.task.title, result.task.notes), ("Legacy enrollment", "Keep this note."))
        sessions = self.root / "native"
        sessions.mkdir()
        (sessions / f"rollout-2026-12-01-{sid}.jsonl").write_text(json.dumps(
            {"type": "session_meta", "payload": {"id": sid, "cwd": str(old)}}) + "\n")
        with mock.patch.object(CodexAdapter, "session_root", return_value=sessions):
            again = self.service.resume_task(sid[:8], agent="codex", project_dir=str(old / "missing"), prompt="ok")
        self.assertEqual((again.task.task_id, again.task.workdir, again.turn.turn_number),
                         (draft.task_id, str(self.repo), 2))
        self.assertEqual(len(self.db.list_tasks(status="all")), 1)

    def test_raw_resume_recovers_logged_id_before_enrolling_in_another_directory(self):
        first = self.service.fork_task(agent="codex", project_dir=str(self.repo), source_session_id="parent",
                                       prompt="echo parent", use_worktree=True)
        with closing(sqlite3.connect(self.db.db_path)) as db, db:
            db.execute("UPDATE turns SET status='running',session_id_after=NULL WHERE id=?", (first.turn.id,))
            db.execute("UPDATE tasks SET active_session_id=NULL WHERE task_id=?", (first.task.task_id,))
        lease = self.db.locks_root / f"{first.task.task_id}-1.owner"
        with lease.open("wb") as owner, workdir_lock(self.db.locks_root, Path(first.task.workdir)):
            fcntl.flock(owner, fcntl.LOCK_EX)
            # The ID is already in stdout but the original wrapper is still alive.
            with self.assertRaisesRegex(RuntimeError, "Workdir is busy"):
                self.service.resume_task("test-child", agent="codex", project_dir=str(self.repo),
                                         prompt="early", lock_wait_sec=0)
        # First command after the crash, with a different caller-supplied project.
        recovered = BatonrunService(StateStore(self.db.home)).resume_task(
            "test-child", agent="codex", project_dir=str(self.repo), prompt="continue")
        self.assertEqual((recovered.task.task_id, recovered.task.workdir), (first.task.task_id, first.task.workdir))
        self.assertEqual(recovered.turn.turn_number, 2)
        self.assertEqual(self.db.get_turn(first.task.task_id, 1).status, "interrupted")
        argv = recovered.turn.command
        self.assertEqual(argv[argv.index("-C")+1], first.task.workdir)

    def test_predispatch_failure_and_worktree_rollback(self):
        initial_worktrees = self.git("worktree", "list", "--porcelain")
        with mock.patch.dict(os.environ, {"BATONRUN_CODEX_BIN": str(self.root / "absent")}):
            with self.assertRaisesRegex(RuntimeError, "not found"):
                self.start("hi", use_worktree=True)
        self.assertEqual(self.git("worktree", "list", "--porcelain"), initial_worktrees)
        self.assertFalse(self.db.list_tasks(status="all"))
        self.git("branch", "keep-existing")
        initial_refs = self.git("show-ref")
        for branch in (None, "keep-existing", "new-explicit"):
            with self.subTest(branch=branch), mock.patch("batonrun.service.capture_snapshot", side_effect=RuntimeError("bad snapshot")):
                failed = self.start("hi", use_worktree=True, worktree_branch=branch)
                self.assertEqual(failed.task.status, "failed")
                self.assertEqual(failed.task.turns_count, 1)
                self.assertEqual(failed.turn.evidence_status, "not_started")
                self.assertIn("Before worker dispatch", failed.turn.summary)
                self.assertFalse(Path(failed.task.workdir).exists())
                self.assertEqual(self.git("show-ref"), initial_refs)
                self.assertEqual(self.git("worktree", "list", "--porcelain"), initial_worktrees)

    def test_rollback_preserves_user_files(self):
        def changed_before_dispatch(workdir):
            (workdir / "someone-elses-file").write_bytes(b"keep")
            raise RuntimeError("initial evidence failed")
        with mock.patch("batonrun.service.capture_snapshot", side_effect=changed_before_dispatch):
            failed = self.start("hi", use_worktree=True)
        self.assertTrue(any("retained" in w for w in failed.turn.warnings))
        self.assertEqual((Path(failed.task.workdir) / "someone-elses-file").read_bytes(), b"keep")

    def test_failed_checkout_hook_rolls_back_only_the_new_worktree_and_branch(self):
        hook = self.repo / ".git" / "hooks" / "post-checkout"
        hook.write_text("#!/bin/sh\nexit 19\n")
        hook.chmod(0o700)
        refs = self.git("show-ref")
        checkouts = self.git("worktree", "list", "--porcelain")
        with self.assertRaisesRegex(RuntimeError, "worktree add failed"):
            self.start("hi", use_worktree=True)
        self.assertEqual(self.git("show-ref"), refs)
        self.assertEqual(self.git("worktree", "list", "--porcelain"), checkouts)
        self.assertEqual(list(self.db.worktrees_root.iterdir()), [])

    def test_lock_wait_uses_the_total_budget_and_idle_has_own_reason(self):
        first = self.start("ok")
        tid = first.task.task_id
        held = threading.Event()
        def own_lock():
            with workdir_lock(self.db.locks_root, self.repo):
                held.set()
                time.sleep(.70)
        holder = threading.Thread(target=own_lock)
        holder.start()
        try:
            self.assertTrue(held.wait(3))
            with self.assertRaisesRegex(RuntimeError, "Workdir is busy"):
                self.service.resume_task(tid, prompt="fast", timeout_sec=0, lock_wait_sec=0)
            delayed = self.service.resume_task(tid, prompt="delay", timeout_sec=1.0)
        finally:
            holder.join()
        self.assertEqual((delayed.turn.status, delayed.turn.timeout_reason), ("timeout", "total"))
        self.assertTrue(delayed.turn.summary.startswith("[TIMED OUT]"))
        idle = self.service.resume_task(tid, prompt="idle", idle_timeout_sec=.3, timeout_sec=5)
        self.assertEqual((idle.turn.status, idle.turn.timeout_reason), ("timeout", "idle"))
        self.assertIn("Starting inspection.", idle.turn.summary)
        self.assertFalse((Path(idle.turn.stdout_log).parent / f"turn-{idle.turn.turn_number:02d}.last.md").exists())

    def test_byte_paths_survive_persistence_and_json(self):
        project = self.repo.with_name(os.fsdecode(b"project-\xff"))
        self.repo.rename(project)
        self.repo = project
        proc = subprocess.run([CLI, "start", "-a", "codex", "-C", self.repo, "-m", "bytes", "--json"],
                              env=dict(os.environ, PYTHONIOENCODING="utf-8:strict"), capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        output = json.loads(proc.stdout.decode("utf-8"))
        self.assertEqual(os.fsencode(output["turn"]["changed_files"][0]), b"file-\xff")
        stored = self.db.get_turn(output["task"]["task_id"])
        self.assertEqual(stored.changed_files, output["evidence"]["changed_files"])
        self.assertEqual(self.db.list_tasks(project_dir=str(project))[0].workdir, str(project))
        self.assertEqual(self.service.resume_task(stored.task_id, prompt="more").turn.status, "ok")

    def test_v1_orphan_init_enrolls_once_without_guessing_external_resumes(self):
        ids = {}
        for case in ("start", "fork", "invalid fork", "external", "collision", "multiple IDs"):
            t = self.db.create_task(title=case, agent="codex", project_dir=str(self.repo), workdir=str(self.repo),
                                    source_session_id=None if case == "start" else "parent",
                                    active_session_id="parent" if case == "external" else None)
            ids[case] = t.task_id
            logs = self.db.task_log_dir(t.task_id)
            stdout = logs / "turn-01.stdout.log"
            stdout.write_text(json.dumps({"type":"thread.started", "thread_id":"parent" if case == "invalid fork" else "child"})+"\n")
            if case == "collision":
                extra = logs / "retry-01-alternate"
                extra.mkdir()
                (extra / stdout.name).write_text(stdout.read_text())
            if case == "multiple IDs":
                with stdout.open("a") as log:
                    log.write('{"type":"thread.started","thread_id":"child-2"}\n')
        with closing(sqlite3.connect(self.db.db_path)) as db, db:
            db.execute("ALTER TABLE turns DROP COLUMN evidence_status")
            db.execute("ALTER TABLE turns DROP COLUMN timeout_reason")
            db.execute("PRAGMA user_version=1")
        new = StateStore(self.db.home)
        for case in ("start","fork"):
            with self.subTest(case=case):
                r = new.get_turn(ids[case])
                self.assertEqual((r.turn_number,r.action,r.status,r.session_id_after), (1,case,"interrupted","child"))
                self.assertEqual(new.get_task(ids[case]).active_session_id, "child")
                self.assertEqual(len(StateStore(self.db.home).list_turns(ids[case])),1)
        for case in ("external","invalid fork","collision","multiple IDs"):
            self.assertIsNone(new.get_turn(ids[case]))
