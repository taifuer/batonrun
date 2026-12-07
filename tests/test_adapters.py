"""Unit tests for all 4 CLI adapters: codex, agy, claude, opencode."""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from batonrun.adapters import get_adapter
from batonrun.models import RunRequest


def _make_fake_bin(directory: Path, name: str) -> Path:
    p = directory / name
    p.write_text("#!/bin/sh\necho '1.0.0'\n", encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return p


class TestAdapters(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.fake_codex = _make_fake_bin(self.bin_dir, "codex")
        self.fake_agy = _make_fake_bin(self.bin_dir, "agy")
        self.fake_claude = _make_fake_bin(self.bin_dir, "claude")
        self.fake_opencode = _make_fake_bin(self.bin_dir, "opencode")
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "BATONRUN_CODEX_BIN": str(self.fake_codex),
                "BATONRUN_HOME": str(self.root / "batonrun"),
                "BATONRUN_AGY_BIN": str(self.fake_agy),
                "BATONRUN_CLAUDE_BIN": str(self.fake_claude),
                "BATONRUN_OPENCODE_BIN": str(self.fake_opencode),
                "CODEX_HOME": str(self.root / "codex_home"),
                "ANTIGRAVITY_APP_DATA_DIR": str(self.root / "agy_home"),
                "CLAUDE_CONFIG_DIR": str(self.root / "claude_home"),
                "OPENCODE_DATA_DIR": str(self.root / "opencode_home"),
            },
        )
        self.env_patch.start()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_opencode_finds_installer_binary_outside_path(self) -> None:
        installed = self.root / ".opencode" / "bin"
        installed.mkdir(parents=True)
        binary = _make_fake_bin(installed, "opencode")
        adapter = get_adapter("opencode")
        with mock.patch.dict(os.environ, {"HOME": str(self.root), "PATH": "", "BATONRUN_OPENCODE_BIN": ""}):
            self.assertEqual(adapter.resolve_binary(), str(binary))
            with mock.patch.dict(os.environ, {"BATONRUN_OPENCODE_BIN": str(self.root / "missing")}):
                self.assertIsNone(adapter.resolve_binary())

    def test_opencode_reads_v2_database_and_legacy_history(self) -> None:
        adapter = get_adapter("opencode")
        data = adapter.data_dir()
        legacy = data / "storage" / "session" / "repo"
        legacy.mkdir(parents=True)
        for sid in ("ses_main", "ses_legacy"):
            (legacy / f"{sid}.json").write_text(json.dumps({"id": sid, "directory": "/work", "title": "legacy"}))
        database = data / "opencode.db"
        with closing(sqlite3.connect(database)) as db, db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE session_v2(id TEXT, directory TEXT, title TEXT, time_created INTEGER, time_updated INTEGER);
                CREATE TABLE session_message(id TEXT, session_id TEXT, type TEXT, seq INTEGER, data TEXT);
                CREATE TABLE session_part(message_id TEXT, session_id TEXT, type TEXT, ordinal INTEGER, data TEXT);
                INSERT INTO session_v2 VALUES ('ses_main','/work','current',1800000000000,1800000000050),
                                              ('ses_other','/else','newer',1800000000000,1900000000000);
                INSERT INTO session_message VALUES ('m2','ses_main','assistant',8,'{}'),
                                                   ('m1','ses_main','user',4,'{"text":"question"}');
                INSERT INTO session_part VALUES ('m2','ses_main','text',3,'{"text":"second"}'),
                                                ('m2','ses_main','reasoning',0,'{"text":"private reasoning"}'),
                                                ('m2','ses_main','tool',1,'{"text":"tool output"}'),
                                                ('m2','ses_main','text',2,'{"text":"first"}');
            """)
            self.assertEqual(adapter.session_root(), database)
            self.assertEqual([s.session_id for s in adapter.list_sessions(project_dir="/else", limit=1)], ["ses_other"])
            listed = adapter.list_sessions(project_dir="/work")
            self.assertCountEqual([s.session_id for s in listed], ["ses_main", "ses_legacy"])
            self.assertEqual(adapter.resolve_session_id("ses_ma"), "ses_main")
            with self.assertRaisesRegex(ValueError, "Ambiguous"):
                adapter.read_session("ses_")
            transcript = adapter.read_session("ses_main")
            self.assertIsNotNone(transcript)
            self.assertEqual(transcript.info.title, "current")
            self.assertEqual(transcript.info.source_path, str(database))
            self.assertEqual([(m.role, m.text) for m in transcript.messages],
                             [("user", "question"), ("assistant", "first\n\nsecond")])
            self.assertEqual(adapter.read_session("ses_legacy").info.title, "legacy")
            self.assertIsNone(adapter.read_session("missing"))

    def test_aliases(self) -> None:
        self.assertEqual(get_adapter("antigravity").name, "agy")
        self.assertEqual(get_adapter("claude-code").name, "claude")
        self.assertEqual(get_adapter("codex-cli").name, "codex")
        self.assertEqual(get_adapter("opencode").name, "opencode")

    def test_codex_commands_and_parsing(self) -> None:
        adapter = get_adapter("codex")

        # Fork command places -C and -s BEFORE `fork`, and flags AFTER `fork`
        req_fork = RunRequest(
            action="fork",
            workdir="/tmp/repo",
            prompt="Implement feature X",
            session_id="00000000-0000-4000-8000-000000000001",
            permission="write",
            model="o3",
            last_message_file="/tmp/last.md",
            is_git_repo=False,
        )
        spec = adapter.build_command(req_fork)
        self.assertEqual(spec.fork_mode, "native")
        self.assertEqual(spec.stdin_text, "Implement feature X")
        fork_idx = spec.argv.index("fork")
        self.assertLess(spec.argv.index("-C"), fork_idx)
        self.assertLess(spec.argv.index("-s"), fork_idx)
        self.assertIn("--skip-git-repo-check", spec.argv[fork_idx:])
        self.assertIn("--json", spec.argv[fork_idx:])
        self.assertEqual(spec.argv[-2:], [req_fork.session_id, "-"])

        # Resume command
        req_res = RunRequest(
            action="resume",
            workdir="/tmp/repo",
            prompt="Fix bug",
            session_id="new-thread-999",
            permission="read-only",
        )
        spec_r = adapter.build_command(req_res)
        self.assertIn("resume", spec_r.argv)
        self.assertIn("read-only", spec_r.argv)
        self.assertEqual(spec_r.argv[-2:], ["new-thread-999", "-"])

        # Parse JSONL + last message file
        last_file = self.root / "last.md"
        last_file.write_text("Final clean summary\n", encoding="utf-8")
        stdout = "\n".join(
            [
                "WARNING: stray line",
                json.dumps({"type": "thread.started", "thread_id": "new-thread-999"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"type": "agent_message", "text": "Intermediate text"},
                    }
                ),
                json.dumps(
                    {
                        "type": "turn.completed",
                        "usage": {"input_tokens": 100, "output_tokens": 25},
                    }
                ),
            ]
        )
        parsed = adapter.parse_output(stdout, "", last_message_file=last_file)
        self.assertEqual(parsed.session_id, "new-thread-999")
        self.assertEqual(parsed.final_message, "Final clean summary")
        self.assertEqual(parsed.usage["output_tokens"], 25)
        self.assertEqual(parsed.errors, [])

    def test_codex_session_read_and_lock_detection(self) -> None:
        codex_home = self.root / "codex_home"
        sess_dir = codex_home / "sessions" / "2026" / "11" / "30"
        sess_dir.mkdir(parents=True)
        locks = codex_home / "thread-writer-locks"
        locks.mkdir(parents=True)
        sid = "01a22c46-1111-2222-3333-444444444444"
        (locks / f"{sid}.lock").write_text("locked", encoding="utf-8")

        sfile = sess_dir / f"rollout-2026-11-30-{sid}.jsonl"
        rows = [
            {
                "timestamp": "2026-11-30T10:00:00Z",
                "type": "session_meta",
                "payload": {"id": sid, "cwd": "/tmp/demo-proj", "cli_version": "0.172.0"},
            },
            {
                "timestamp": "2026-11-30T10:00:01Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "<environment_context>noise</environment_context>"}],
                },
            },
            {
                "timestamp": "2026-11-30T10:00:02Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Build auth service"}],
                },
            },
            {
                "timestamp": "2026-11-30T10:00:03Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "phase": "commentary",
                    "content": [{"type": "output_text", "text": "Thinking commentary"}],
                },
            },
            {
                "timestamp": "2026-11-30T10:00:04Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "phase": "final_answer",
                    "content": [{"type": "output_text", "text": "Auth plan ready."}],
                },
            },
        ]
        sfile.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

        adapter = get_adapter("codex")
        listed = adapter.list_sessions(project_dir="/tmp/demo-proj")
        self.assertEqual(len(listed), 1)
        self.assertTrue(listed[0].locked)
        self.assertEqual(listed[0].title, "Build auth service")

        transcript = adapter.read_session(sid)
        assert transcript is not None
        self.assertEqual(len(transcript.messages), 2)
        self.assertEqual(transcript.messages[0].text, "Build auth service")
        self.assertEqual(transcript.messages[1].text, "Auth plan ready.")

    def test_agy_commands_parsing_and_transcript(self) -> None:
        adapter = get_adapter("agy")
        self.assertFalse(adapter.supports_native_fork)

        # Strict native fork raises NotImplementedError
        with self.assertRaises(NotImplementedError):
            adapter.build_command(
                RunRequest(
                    action="fork",
                    workdir="/tmp/repo",
                    prompt="Hi",
                    session_id="abc",
                    strict_native_fork=True,
                )
            )

        # Context-seeded fork uses preamble
        spec = adapter.build_command(
            RunRequest(
                action="fork",
                workdir="/tmp/repo",
                prompt="Original",
                session_id="abc",
                permission="read-only",
                fork_context_preamble="SEEDED PROMPT",
            )
        )
        self.assertEqual(spec.fork_mode, "context_seeded")
        self.assertIn("SEEDED PROMPT", spec.argv)
        self.assertIn("--mode", spec.argv)
        self.assertIn("plan", spec.argv)

        # Parse stream-json including silent permission denial warning
        stdout = "\n".join(
            [
                json.dumps({"type": "init", "conversation_id": "conv-123"}),
                json.dumps({"type": "tool", "name": "run_command", "status": "permission_denied"}),
                json.dumps({"type": "result", "conversation_id": "conv-123", "result": "Done!"}),
            ]
        )
        parsed = adapter.parse_output(stdout, "")
        self.assertEqual(parsed.session_id, "conv-123")
        self.assertEqual(parsed.final_message, "Done!")
        self.assertEqual(len(parsed.warnings), 1)

        # Read AGY transcript.jsonl
        conv_dir = self.root / "agy_home" / "brain" / "conv-123" / ".system_generated" / "logs"
        conv_dir.mkdir(parents=True)
        (conv_dir / "transcript.jsonl").write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "USER_INPUT",
                            "created_at": "2026-11-30T10:00:00Z",
                            "content": "<USER_REQUEST>\nHello AGY\n</USER_REQUEST>\n<ADDITIONAL_METADATA>x</ADDITIONAL_METADATA>",
                        }
                    ),
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "created_at": "2026-11-30T10:00:05Z",
                            "thinking": "internal",
                        }
                    ),
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "created_at": "2026-11-30T10:00:08Z",
                            "content": "Hi there!",
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        t = adapter.read_session("conv-123")
        assert t is not None
        self.assertEqual([m.text for m in t.messages], ["Hello AGY", "Hi there!"])

    def test_agy_native_result_and_incomplete_streams(self) -> None:
        adapter = get_adapter("agy")
        events = [
            {"event": "init", "conversation_id": "child", "init": {"cwd": "/tmp"}},
            {"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "partial"}},
            {"event": "step_update", "step_update": {"step_type": "tool", "tool_info": {
                "name": "run_command", "error": {"type": "permission_denied", "message": "needs approval"}}}},
            {"event": "result", "result": {"conversation_id": "child", "status": "SUCCESS",
                                           "response": "complete", "usage": {"total_tokens": 11007}}},
        ]
        parsed = adapter.parse_output("\n".join(map(json.dumps, events)), "")
        self.assertEqual((parsed.session_id, parsed.final_message, parsed.usage),
                         ("child", "complete", {"total_tokens": 11007}))
        self.assertTrue(parsed.warnings)
        self.assertFalse(parsed.errors)
        partial = adapter.parse_output("\n".join(map(json.dumps, events[:-1])), "")
        self.assertEqual(partial.final_message, "partial")
        self.assertTrue(partial.errors)
        for status in ("ERROR", "WAITING", "CANCELED", "RUNNING"):
            result = {"conversation_id": "child", "status": status, "response": ""}
            parsed = adapter.parse_output(json.dumps({"event": "result", "result": result}), "")
            self.assertEqual(parsed.session_id, "child")
            self.assertIn(status, parsed.errors[0])
        parsed = adapter.parse_output(json.dumps(events[-1]["result"], indent=2), "")
        self.assertEqual(parsed.final_message, "complete")

    def test_agy_terminal_response_takes_precedence_over_progress(self) -> None:
        adapter = get_adapter("agy")
        step = {"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "I will check."}}
        for reply, expected in (("", ""), ("  ", ""), (None, ""), ({}, "{}"), ([], "[]"), (False, "false"), (0, "0")):
            with self.subTest(reply=reply):
                result = {"event": "result", "result": {"status": "SUCCESS", "response": reply}}
                parsed = adapter.parse_output("\n".join(map(json.dumps, [step, result])), "")
                self.assertEqual(parsed.final_message, expected)
                self.assertFalse(parsed.errors)
        older = {"type": "result", "response": None, "text": "finished"}
        self.assertEqual(adapter.parse_output(json.dumps(older), "").final_message, "finished")

    def test_agy_filters_workspaces_before_applying_limit(self) -> None:
        a = get_adapter("agy")
        left, right = self.root / "left repo", self.root / "右"
        for sid in ("left", "right", "cached", "unknown"):
            logs = a.session_root() / sid / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            (logs / "transcript.jsonl").write_text(json.dumps({"type": "USER_INPUT", "content": "hi"}))
        with closing(sqlite3.connect(a.app_data_dir() / "conversation_summaries.db")) as db, db:
            db.execute("CREATE TABLE conversation_summaries(conversation_id TEXT, workspace_uris TEXT)")
            db.executemany("INSERT INTO conversation_summaries VALUES (?, ?)", [
                ("left", json.dumps([left.as_uri()])), ("right", json.dumps([right.as_uri()]))])
        cache = a.app_data_dir() / "cache"
        cache.mkdir()
        (cache / "last_conversations.json").write_text(json.dumps({str(left): "cached"}))
        self.assertEqual({s.session_id for s in a.list_sessions(project_dir=str(left))}, {"left", "cached"})
        self.assertEqual([s.session_id for s in a.list_sessions(project_dir=str(right), limit=1)], ["right"])
        self.assertEqual(a.read_session("right").info.cwd, str(right))
        self.assertEqual(len(a.list_sessions()), 4)

    def test_codex_prefix_matches_session_id_only(self) -> None:
        a = get_adapter("codex")
        root = a.session_root()
        root.mkdir(parents=True)
        for sid in ("019abcde-1111-2222-3333-444444444444", "019abcde-2222-2222-3333-444444444444"):
            (root / f"rollout-2026-12-01-{sid}.jsonl").write_text(json.dumps({
                "type": "session_meta", "payload": {"id": sid, "cwd": "/tmp"}}))
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            a.read_session("019abcde")
        self.assertEqual(a.read_session("019abcde-2").info.session_id, sid)
        self.assertEqual(a.read_session(sid).info.session_id, sid)
        self.assertIsNone(a.read_session("2026-12-01"))

    def test_opencode_read_only_rejected_for_all_actions(self) -> None:
        a = get_adapter("opencode")
        for action in ("start", "resume", "fork"):
            with self.assertRaisesRegex(ValueError, "does not support --permission read-only"):
                a.build_command(RunRequest(action, "/tmp", "review", session_id="src", permission="read-only"))

    def test_claude_commands_parsing_and_session(self) -> None:
        adapter = get_adapter("claude")
        spec = adapter.build_command(
            RunRequest(
                action="fork",
                workdir="/tmp/repo",
                prompt="Continue work",
                session_id="sess-old",
                permission="write",
                model="sonnet",
            )
        )
        self.assertEqual(spec.fork_mode, "native")
        self.assertIn("--resume", spec.argv)
        self.assertIn("--fork-session", spec.argv)
        self.assertIn("acceptEdits", spec.argv)
        self.assertEqual(spec.stdin_text, "Continue work")

        stdout = "\n".join(
            [
                json.dumps({"type": "system", "subtype": "init", "session_id": "sess-new"}),
                json.dumps(
                    {
                        "type": "result",
                        "session_id": "sess-new",
                        "result": "Implemented cleanly",
                        "is_error": False,
                        "total_cost_usd": 0.042,
                        "usage": {"input_tokens": 500, "output_tokens": 120},
                    }
                ),
            ]
        )
        parsed = adapter.parse_output(stdout, "")
        self.assertEqual(parsed.session_id, "sess-new")
        self.assertEqual(parsed.final_message, "Implemented cleanly")
        self.assertAlmostEqual(parsed.cost_usd or 0.0, 0.042)

        # Read Claude session file
        pdir = self.root / "claude_home" / "projects" / "demo"
        pdir.mkdir(parents=True)
        (pdir / "sess-old.jsonl").write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "user",
                            "sessionId": "sess-old",
                            "cwd": "/tmp/repo",
                            "timestamp": "2026-11-30T10:00:00Z",
                            "message": {"content": "Fix parser"},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "assistant",
                            "sessionId": "sess-old",
                            "cwd": "/tmp/repo",
                            "timestamp": "2026-11-30T10:00:10Z",
                            "message": {"content": [{"type": "text", "text": "Fixed!"}]},
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        tr = adapter.read_session("sess-old")
        assert tr is not None
        self.assertEqual([m.text for m in tr.messages], ["Fix parser", "Fixed!"])

    def test_opencode_commands_parsing_and_session(self) -> None:
        adapter = get_adapter("opencode")
        spec = adapter.build_command(
            RunRequest(
                action="fork",
                workdir="/tmp/repo",
                prompt="Refactor API",
                session_id="oc-1",
                permission="auto",
                model="openai/gpt-5",
            )
        )
        self.assertEqual(spec.fork_mode, "native")
        self.assertIn("--session", spec.argv)
        self.assertIn("--fork", spec.argv)
        self.assertIn("--auto", spec.argv)
        self.assertEqual(spec.argv[-1], "Refactor API")

        stdout = "\n".join(
            [
                json.dumps({"type": "text", "sessionID": "oc-2", "part": {"text": "Hello "}}),
                json.dumps({"type": "text", "sessionID": "oc-2", "part": {"text": "OpenCode"}}),
                json.dumps(
                    {
                        "type": "step_finish",
                        "sessionID": "oc-2",
                        "part": {"tokens": {"input": 10, "output": 5}, "cost": 0.01},
                    }
                ),
            ]
        )
        parsed = adapter.parse_output(stdout, "")
        self.assertEqual(parsed.session_id, "oc-2")
        self.assertEqual(parsed.final_message, "Hello OpenCode")
        self.assertAlmostEqual(parsed.cost_usd or 0.0, 0.01)

        # Read OpenCode storage
        storage = self.root / "opencode_home" / "storage"
        (storage / "session" / "proj1").mkdir(parents=True)
        (storage / "message" / "oc-1").mkdir(parents=True)
        (storage / "part" / "m1").mkdir(parents=True)
        (storage / "part" / "m2").mkdir(parents=True)
        (storage / "session" / "proj1" / "oc-1.json").write_text(
            json.dumps({"id": "oc-1", "directory": "/tmp/repo", "title": "OC Test"}),
            encoding="utf-8",
        )
        (storage / "message" / "oc-1" / "01.json").write_text(
            json.dumps({"id": "m1", "role": "user"}), encoding="utf-8"
        )
        (storage / "message" / "oc-1" / "02.json").write_text(
            json.dumps({"id": "m2", "role": "assistant"}), encoding="utf-8"
        )
        (storage / "part" / "m1" / "01.json").write_text(
            json.dumps({"type": "text", "text": "Question"}), encoding="utf-8"
        )
        (storage / "part" / "m2" / "01.json").write_text(
            json.dumps({"type": "text", "text": "Answer"}), encoding="utf-8"
        )
        tr = adapter.read_session("oc-1")
        assert tr is not None
        self.assertEqual([m.text for m in tr.messages], ["Question", "Answer"])


if __name__ == "__main__":
    unittest.main()
