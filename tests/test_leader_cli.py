"""Leader-facing output, fallback discovery and an explicit summary handoff."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from batonrun.adapters.agy import AgyAdapter
from batonrun.adapters.codex import CodexAdapter
from batonrun.adapters.opencode import OpenCodeAdapter
from batonrun.cli import main
from batonrun.diagnostics import probe_auth
from batonrun.models import SessionInfo, SessionTranscript
from batonrun.service import BatonrunService
from batonrun.state import StateStore


CLI = Path(__file__).resolve().parents[1] / "bin" / "batonrun"
WORKER = '''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
prompt = sys.stdin.read()
sid = sys.argv[-2] if "resume" in sys.argv else "child-session"
print(json.dumps({"type": "thread.started", "thread_id": sid}), flush=True)
for n in range(50):
    Path(f"file{n}").write_text("ok")
with open(b"raw-\\xff", "wb") as file:
    file.write(b"bytes")
Path("received").write_text(prompt)
print(json.dumps({"type":"item.completed", "item":{"type":"agent_message", "text":"完成"}}))
print(json.dumps({"type":"turn.completed", "usage":{"input_tokens":13,"cached_input_tokens":9}}))
'''


class TestLeaderCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "project"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=Test", "-c",
                        "user.email=test@localhost", "commit", "--allow-empty", "-qm", "base"], check=True)
        self.worker = self.root / "fake-codex"
        self.worker.write_text(WORKER)
        self.worker.chmod(0o700)
        self.env = dict(os.environ, BATONRUN_HOME=str(self.root / "state"),
                        BATONRUN_CODEX_BIN=str(self.worker), PYTHONIOENCODING="utf-8:strict")

    def cli(self, *args, success=True, cwd=None):
        proc = subprocess.run([str(CLI), *args], env=self.env, cwd=cwd, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=15)
        self.assertEqual(proc.returncode == 0, success, (proc.stdout[:800], proc.stderr[:800]))
        return proc.stdout.decode("utf-8")

    def test_review_fix_repeat_and_close_in_the_original_worktree(self):
        def run(*args, success=True):
            return self.cli(*args, cwd=self.repo, success=success)

        self.assertEqual(json.loads(run("status", "--json")), [])
        result = json.loads(run("start", "-a", "Codex-CLI", "-m", "first", "--worktree", "--compact", "--json"))
        tid = result["task_id"]
        self.assertEqual(result["project_dir"], str(self.repo))
        self.assertNotEqual(result["workdir"], str(self.repo))
        self.assertFalse((self.repo / "received").exists())
        patch = Path(result["diff_file"]).read_bytes()
        script = ("import sys, pathlib; print(repr(sys.argv[1:])); "
                  "sys.exit(0 if pathlib.Path('received').read_text().strip() == 'fixed' else 'missing fix')")
        args = ["a b", "$HOME", "", "--help", "--json", "--repeat", "--"]
        command = [sys.executable, "-c", script, *args]
        failed = json.loads(run("check", "--json", tid, "--timeout", "10", "--", *command, success=False))
        self.assertEqual(failed["command"], command)
        self.assertIn("missing fix", run("show", tid, "--stderr"))
        self.assertIn(repr(args), run("show", tid, "--log"))
        self.assertIn("--check", run("status"))
        self.assertEqual(subprocess.check_output([CLI, "show", tid, "--diff"], env=self.env), patch)
        self.assertIn("No diff", run("show", tid, "--turn", "2", "--diff"))
        self.assertIn("missing fix", run("show", "--latest", "--check"))
        run("show", tid, "--turn", "1", "--check", success=False)
        run("status", tid, "done", "--require-check", success=False)
        fixed = json.loads(run("resume", "--latest", "-m", "fixed", "--json", "--compact"))
        self.assertEqual((fixed["turn_number"], fixed["active_session_id"], fixed["workdir"]),
                         (3, result["active_session_id"], result["workdir"]))
        self.assertEqual(json.loads(run("show", tid, "--check", "--json")), failed)
        status = json.loads(run("status", tid[:7], "--json"))
        self.assertEqual((status["last_check_turn_number"], status["next_action"]), (2, "recheck"))
        passed = json.loads(run("check", tid, "--repeat", "--json"))
        self.assertEqual((passed["turn_number"], passed["command"], passed["status"]), (4, command, "ok"))
        self.assertIn(repr(args), passed["summary"])
        self.assertIn("--require-check", run("status"))
        run("status", tid, "done", "--require-check")
        self.assertEqual(json.loads(run("status", "--json")), [])
        self.assertEqual(json.loads(run("status", tid, "--json"))["task_status"], "done")
        run("resume", "--latest", "-m", "closed", success=False)
        self.assertEqual(json.loads(run("show", tid, "--check", "--turn", "2", "--json")), failed)

    def test_compact_output_single_turn_and_non_utf8_round_trip(self):
        output = self.cli("start", "-a", "codex", "-C", str(self.repo), "-m", "交接" * 3600,
                          "--json", "--compact")
        self.assertLess(len(output.encode()), 4096)
        turn = json.loads(output)
        task = turn["task_id"]
        self.assertEqual((turn["changed_count"], turn["active_session_id"]), (52, "child-session"))
        detail = json.loads(self.cli("show", task, "--turn", "1", "--json"))["turns"][0]
        self.assertIn(b"raw-\xff", list(map(os.fsencode, detail["changed_files"])))
        self.assertEqual(detail["usage_context"]["source"], "turn.completed.usage")
        self.assertEqual(detail["usage"]["cached_input_tokens"], 9)
        self.cli("resume", task, "-m", "again", "--json")
        self.assertEqual([t["turn_number"] for t in json.loads(
            self.cli("show", task, "--turn", "1", "--json"))["turns"]], [1])
        self.assertNotIn("#02", self.cli("show", task, "--turn", "1"))
        self.assertEqual(json.loads(self.cli("show", task, "--compact", "--json"))["turn_number"], 2)
        self.assertIn("999", json.loads(self.cli("show", task, "--turn", "999", "--json",
                                                   success=False))["error"])
        checked = json.loads(self.cli("check", task, "--timeout", "8", "--json", "--", sys.executable,
                                      "-c", "print('check options passed')"))
        self.assertIn("check options passed", checked["summary"])
        self.assertEqual(json.loads(self.cli("progress", task, "--json"))["turn_number"], 3)
        compact = json.loads(self.cli("check", task, "--json", "--compact", "--", sys.executable,
                                      "-c", "import sys; print('x' * 800); print('精简验收', file=sys.stderr)"))
        self.assertEqual((compact["action"], compact["turn_number"], compact["status"]), ("check", 4, "ok"))
        self.assertLessEqual(len(compact["summary"]), 420)
        self.assertTrue(compact["summary"].endswith("精简验收"))
        self.assertEqual(Path(compact["stderr_log"]).read_text().strip(), "精简验收")
        self.assertNotIn("command", compact)
        self.assertNotIn("prompt", compact)
        with closing(sqlite3.connect(self.root / "state" / "state.db")) as db, db:
            db.execute("UPDATE turns SET warnings_json=?, errors_json=? WHERE task_id=? AND turn_number=1",
                       (json.dumps(["a", "b", "c"]), json.dumps(["1", "2", "3", "4"]), task))
        preview = json.loads(self.cli("show", task, "--turn", "1", "--json", "--compact"))
        self.assertEqual((preview["warnings"], preview["warning_count"], preview["warnings_omitted"]), (["a", "b"], 3, 1))
        self.assertEqual((preview["errors"], preview["error_count"], preview["errors_omitted"]), (["1", "2"], 4, 2))

    def test_strict_console_with_non_utf8_project_and_submodule(self):
        project_name = "项目" + os.fsdecode(b"-\xfe")
        module_name = "模块" + os.fsdecode(b"-\xff")
        self.repo = self.repo.rename(self.root / project_name)
        submodule = self.repo / module_name
        subprocess.run(["git", "init", "-q", str(submodule)], check=True)
        commit = ["git", "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit",
                  "--allow-empty", "-qm", "base"]
        subprocess.run(commit, cwd=submodule, check=True)
        subprocess.run(["git", "add", "--", module_name], cwd=self.repo, capture_output=True, check=True)
        subprocess.run(commit, cwd=self.repo, check=True)
        self.worker.write_text(WORKER +
                               "\nPath(os.environ['TEST_MODULE'], 'note').write_text('已修改')\n"
                               "Path('file0').write_bytes(b'patch-\\xff\\n')\n", encoding="utf-8")
        self.env.update(TEST_MODULE=module_name, ANTIGRAVITY_APP_DATA_DIR=str(self.root / "no-agy"))
        report = json.loads(self.cli("start", "-a", "codex", "-C", str(self.repo), "-m", "办事", "--json"))
        task = report["task"]["task_id"]
        turn = report["turn"]
        self.assertTrue(any(module_name in warning for warning in turn["warnings"]), turn["warnings"])
        patch_bytes = Path(turn["diff_file"]).read_bytes()
        self.assertIn(b"patch-\xff", patch_bytes)

        # CPython always backslash-escapes process stderr by default, so exercise
        # both output channels with explicitly strict UTF-8 streams.
        def console(*args):
            out, err = io.BytesIO(), io.BytesIO()
            with io.TextIOWrapper(out, encoding="utf-8", errors="strict", write_through=True) as stdout, \
                    io.TextIOWrapper(err, encoding="utf-8", errors="strict", write_through=True) as stderr, \
                    mock.patch.dict(os.environ, self.env), redirect_stdout(stdout), redirect_stderr(stderr):
                result = main(list(args))
                return result, out.getvalue(), err.getvalue()

        with self.subTest(flag="show"):
            status, out, err = console("show", task)
            self.assertEqual((status, err), (0, b""))
            self.assertIn(r"项目-\udcfe", out.decode())
            self.assertIn(r"模块-\udcff", out.decode())
        for flag, expected in (("--diff", patch_bytes), ("--log", Path(turn["stdout_log"]).read_bytes())):
            with self.subTest(flag=flag):
                status, out, err = console("show", task, flag)
                self.assertEqual((status, out), (0, expected))
                self.assertIn(r"模块-\udcff", err.decode())
        status, out, err = console("read", module_name, "--agent", "agy")
        self.assertEqual((status, out), (1, b""))
        self.assertIn(r"模块-\udcff", err.decode())
        status, out, err = console("resume", task, "-m", "继续", "--stream", "--json", "--compact")
        self.assertEqual((status, json.loads(out)["status"]), (0, "ok"))
        self.assertIn(r"项目-\udcfe", err.decode())
        status, out, err = console("check", task, "--stream", "--json", "--", sys.executable, "-c", "pass")
        self.assertEqual((status, json.loads(out)["status"]), (0, "ok"))
        self.assertIn(r"项目-\udcfe", err.decode())

    def test_explicit_summary_starts_new_child_and_records_parent(self):
        summary = self.root / "summary.md"
        summary.write_text("用现有测试验收。", encoding="utf-8")
        parent = "fa000000-0000-4000-8000-000000000001"
        args = ["fork", "--agent", "codex", "-C", str(self.repo), "--from", parent,
                "--seed-summary", str(summary), "-m", "实现", "--json"]
        self.assertIn("fork mode", json.loads(self.cli(*args, "--strict-native-fork", success=False))["error"])
        report = json.loads(self.cli(*args))
        self.assertEqual(report["task"]["source_session_id"], parent)
        self.assertEqual(report["task"]["active_session_id"], "child-session")
        self.assertEqual(report["turn"]["fork_mode"], "context_seeded")
        self.assertNotIn("fork", report["turn"]["command"])
        received = (self.repo / "received").read_text()
        digest = received.split("<PRIOR_SESSION_DIGEST>\n", 1)[1].split("</PRIOR_SESSION_DIGEST>", 1)[0]
        tid = report["task"]["task_id"]
        for result in (report["turn"], json.loads(self.cli("progress", tid, "--json")),
                       json.loads(self.cli("show", tid, "--json", "--compact"))):
            self.assertEqual((result["seed_source"], result["seed_summary_chars"], result["seed_summary_truncated"]),
                             ("manual", len(digest), False))
        for expected in [parent, "Target Git HEAD", summary.read_text(), "<NEW_TASK>\n实现"]:
            self.assertIn(expected, received)

    def test_seed_summary_uses_the_selected_worktree_head(self):
        git = ["git", "-C", str(self.repo), "-c", "user.name=Test", "-c", "user.email=test@localhost"]
        base = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        subprocess.run([*git, "branch", "review-base", base], check=True)
        subprocess.run([*git, "commit", "--allow-empty", "-qm", "move project head"], check=True)
        summary = self.root / "handoff.md"
        summary.write_text("使用验收分支。")
        report = json.loads(self.cli("fork", "-a", "codex", "-C", str(self.repo), "--from",
                                     "fa000000-0000-4000-8000-000000000001", "--worktree", "review-base",
                                     "--seed-summary", str(summary), "-m", "继续", "--json"))
        workdir = Path(report["task"]["workdir"])
        received = (workdir / "received").read_text()
        self.assertIn(f"Target Git HEAD: {base}\n", received)
        self.assertIn(f"Target workdir: {workdir}\n", received)

    def test_unverified_agy_branch_requires_reviewed_seed_before_dispatch(self):
        source = SessionInfo("agy", "old-thread", extra={"history_source": "unverified_branch"})
        store = StateStore(self.root / "state")
        with mock.patch.object(AgyAdapter, "read_session", return_value=SessionTranscript(source)):
            with self.assertRaisesRegex(ValueError, "--seed-summary"):
                BatonrunService(store).fork_task(agent="agy", project_dir=str(self.repo),
                                                 source_session_id=source.session_id, prompt="next")
        self.assertEqual(store.list_tasks(status="all"), [])

    def test_broken_opencode_storage_does_not_hide_other_providers(self):
        data = self.root / "opencode"
        data.mkdir()
        (data / "opencode.db").write_bytes(b"not an SQLite file")
        codex = CodexAdapter()
        opencode = OpenCodeAdapter()
        messages = []
        with mock.patch.object(codex, "list_sessions", return_value=[SessionInfo("codex", "child")]), \
                mock.patch.object(opencode, "data_dir", return_value=data), \
                mock.patch("batonrun.service.all_adapters", return_value=[codex, opencode]):
            service = BatonrunService(StateStore(self.root / "state"))
            self.assertEqual([s.session_id for s in service.list_sessions(on_warning=messages.append)], ["child"])
            self.assertIn("opencode", messages[0])
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(main(["sessions", "--json"]), 0)
            self.assertEqual(json.loads(out.getvalue())[0]["session_id"], "child")
            self.assertIn("opencode", err.getvalue())
            with mock.patch("batonrun.service.get_adapter", return_value=opencode):
                with self.assertRaisesRegex(RuntimeError, "opencode"):
                    service.read_session("ses_demo", agent="opencode")

    def test_auth_status_never_echoes_credentials_or_cli_errors(self):
        for name, output, status in (
            ("codex", "Logged in using credential secret-example", "logged_in"),
            ("claude", '{"loggedIn":false,"account":"secret-example"}', "not_logged_in"),
            ("opencode", '[{"name":"secret-example"}]', "credentials_configured"),
            ("agy", '{"status":"SUCCESS","response":"secret-example"}', "quota_available"),
        ):
            with self.subTest(agent=name):
                proc = subprocess.CompletedProcess([], 0, output, "secret-example")
                with mock.patch("batonrun.diagnostics.subprocess.run", return_value=proc):
                    result = probe_auth(name, str(self.worker))
                self.assertEqual(result["status"], status)
                self.assertNotIn("secret-example", json.dumps(result))
