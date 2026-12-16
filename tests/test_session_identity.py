"""Verify adapter session identity and reads across forks and native rewinds."""
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from batonrun.adapters.agy import AgyAdapter
from batonrun.adapters.base import MessageWindow, trim_messages
from batonrun.adapters import codex as codex_module
from batonrun.adapters.claude import ClaudeAdapter
from batonrun.adapters.codex import CodexAdapter
from batonrun.adapters.codex_cache import RolloutCache
from batonrun.models import SessionInfo, SessionMessage
from batonrun.service import BatonrunService
from batonrun.state import StateStore


def write_rows(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def varint(number):
    data = bytearray()
    while number >= 128:
        data.append((number & 127) | 128)
        number >>= 7
    data.append(number)
    return bytes(data)


def field(number, data):
    if isinstance(data, int):
        return varint(number << 3) + varint(data)
    return varint(number << 3 | 2) + varint(len(data)) + data


class SessionIdentityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        cache_env = patch.dict(os.environ, {"BATONRUN_HOME": str(self.root / "batonrun")})
        cache_env.start()
        self.addCleanup(cache_env.stop)

    def test_codex_fork_identity_cwd_lock_and_bounded_tail(self):
        sid = "ab222222-2222-4222-8222-222222222222"
        origin = "a1111111-1111-4111-8111-111111111111"
        parent = "c3333333-3333-4333-8333-333333333333"
        old, middle, current = [str(self.root / project) for project in ("old", "middle", "new")]
        a = CodexAdapter()
        with patch.object(a, "codex_home", return_value=self.root):
            logs = a.session_root() / f"rollout-2026-12-01-{sid}.jsonl"
            rows = [{"type": "session_meta", "payload": {"id": origin, "cwd": old}},
                    {"type": "event_msg", "payload": {"type": "user_message", "message": "old question"}}]
            rows.extend([{"type": "event_msg", "payload": {"type": "task_started"}}] * 150)
            rows.extend([
                {"type": "session_meta", "payload": {"id": parent, "cwd": middle}},
                {"type": "session_meta", "payload": {"id": sid, "cwd": middle, "forked_from_id": parent}},
                {"type": "turn_context", "payload": {"cwd": current}},
                {"type": "event_msg", "payload": {"type": "user_message", "message": "new question"}},
                {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "new answer"}},
            ])
            write_rows(logs, rows)
            locks = self.root / "thread-writer-locks"
            locks.mkdir()
            (locks / f"{sid}.lock").touch()
            for directory in (old, middle, current):
                listed, = a.list_sessions(project_dir=directory)
                self.assertEqual((listed.session_id, listed.cwd, listed.locked), (sid, current, True))
                self.assertEqual(listed.extra["origin_session_id"], origin)
                self.assertEqual(listed.extra["forked_from_id"], parent)
            for lookup in (sid, sid.upper(), sid[:8].upper()):
                self.assertEqual(a.resolve_session_id(lookup), sid)
                tr = a.read_session(lookup, last_turns=1)
                self.assertEqual((tr.info.session_id, tr.info.cwd, tr.total_messages), (sid, current, 3))
                self.assertEqual([msg.text for msg in tr.messages], ["new question", "new answer"])
                self.assertTrue(tr.truncated)
            self.assertIsNone(a.read_session(origin))
            self.assertEqual(a.list_sessions(project_dir=str(self.root / "unknown")), [])

    def test_codex_metadata_cache_refreshes_changed_files_and_locks(self):
        codex = CodexAdapter()
        home, cache_home = self.root / "codex", self.root / "manual-state"
        project, elsewhere = str(self.root / "one"), str(self.root / "two")
        svc = BatonrunService(StateStore(cache_home))
        sid = "ab222222-2222-4222-8222-222222222222"
        other = "aa111111-1111-4111-8111-111111111111"
        directory = home / "sessions"
        first = directory / f"rollout-2026-12-01-{sid}.jsonl"
        second = directory / f"rollout-2026-12-01-{other}.jsonl"
        prompt = "private-user-title-DO-NOT-CACHE"
        reply = "private-worker-output-DO-NOT-CACHE"
        rows = [{"type": "session_meta", "payload": {"id": sid, "cwd": project}},
                {"type": "event_msg", "payload": {"type": "user_message", "message": prompt}},
                {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": reply}}]
        write_rows(first, rows)
        write_rows(second, [{"type": "session_meta", "payload": {"id": other, "cwd": elsewhere}}])
        with patch.object(CodexAdapter, "codex_home", return_value=home), \
                patch("batonrun.service.get_adapter", return_value=codex), \
                patch.object(codex, "_read_rollout", wraps=codex._read_rollout) as scan:
            found, = svc.list_sessions(agent="codex", project_dir=project)
            self.assertEqual((scan.call_count, found.title, found.locked), (2, prompt, False))
        cache = RolloutCache(cache_home, directory)
        self.assertEqual(len(cache.entries), 2)
        self.assertNotIn(prompt.encode(), cache.path.read_bytes())
        self.assertNotIn(reply.encode(), cache.path.read_bytes())
        self.assertFalse((Path(os.environ["BATONRUN_HOME"]) / "cache").exists())

        # A separate adapter and store reuse the persistent index.
        codex = CodexAdapter()
        svc = BatonrunService(StateStore(cache_home))
        with patch.object(CodexAdapter, "codex_home", return_value=home), \
                patch("batonrun.service.get_adapter", return_value=codex), \
                patch.object(codex, "_read_rollout", wraps=codex._read_rollout) as scan:
            lock = home / "thread-writer-locks" / f"{sid}.lock"
            lock.parent.mkdir()
            lock.touch()
            hot, = svc.list_sessions(agent="codex", project_dir=project)
            self.assertEqual((scan.call_count, hot.title, hot.locked), (0, prompt, True))
            lock.unlink()
            self.assertFalse(svc.list_sessions(agent="codex", project_dir=project)[0].locked)
            self.assertEqual(scan.call_count, 0)
            with second.open("a") as fp:
                fp.write(json.dumps({"type": "turn_context", "payload": {"cwd": project}}) + "\n")
            self.assertEqual({s.session_id for s in svc.list_sessions(agent="codex", project_dir=project)},
                             {sid, other})
            self.assertEqual(scan.call_count, 1)

            old = first.stat()
            replacement = self.root / "replacement"
            write_rows(replacement, [{**rows[0], "payload": {"id": sid, "cwd": elsewhere}}, *rows[1:]])
            self.assertEqual(replacement.stat().st_size, old.st_size)
            os.utime(replacement, ns=(old.st_atime_ns, old.st_mtime_ns))
            replacement.replace(first)
            result, = svc.list_sessions(agent="codex", project_dir=project)
            self.assertEqual((result.session_id, scan.call_count), (other, 2))
            second.unlink()
            self.assertEqual(svc.list_sessions(agent="codex", project_dir=project), [])
            self.assertEqual(scan.call_count, 2)
            self.assertNotIn(os.fsencode(second), RolloutCache(cache_home, directory).entries)

    def test_codex_unavailable_cache_and_changing_rollouts(self):
        a = CodexAdapter()
        a.cache_home = self.root / "cache-state"
        directory = self.root / "sessions"
        logs = directory / "legacy-name.jsonl"
        rows = [{"type": "session_meta", "payload": {"id": "legacy", "cwd": "/one"}}]
        write_rows(logs, rows)
        with patch.object(a, "codex_home", return_value=self.root):
            cache = RolloutCache(a.cache_home, directory)
            scan = a._read_rollout

            def change_after_read(path):
                result = scan(path)
                write_rows(path, [*rows, {"type": "turn_context", "payload": {"cwd": "/two"}}])
                return result

            with patch.object(a, "_read_rollout", side_effect=change_after_read):
                a.list_sessions()
            self.assertNotIn(os.fsencode(logs), RolloutCache(a.cache_home, directory).entries)
            self.assertEqual(a.list_sessions(project_dir="/two")[0].session_id, "legacy")
            self.assertTrue(cache.path.is_file())

            # An exclusive writer can prevent both reading and refreshing. Live
            # rollouts still determine the result, regardless of SQLite timeout.
            with closing(sqlite3.connect(cache.path)) as db, db:
                db.execute("BEGIN EXCLUSIVE")
                write_rows(logs, [*rows, {"type": "turn_context", "payload": {"cwd": "/three"}}])
                self.assertEqual(a.list_sessions(project_dir="/three")[0].cwd, "/three")

            real_connect = sqlite3.connect

            def readonly(path, **kwargs):
                if not kwargs.get("uri"):
                    raise sqlite3.OperationalError("attempt to write a readonly database")
                return real_connect(path, **kwargs)

            with patch("batonrun.adapters.codex_cache.sqlite3.connect", side_effect=readonly):
                self.assertEqual(a.list_sessions(project_dir="/three")[0].session_id, "legacy")
            cache.path.write_bytes(b"not a database")
            self.assertEqual(a.list_sessions(project_dir="/three")[0].session_id, "legacy")
            self.assertEqual(a.read_session("leg").info.session_id, "legacy")

    def test_hot_match_revalidates_its_rollout_before_returning_and_skips_large_irrelevant_rows(self):
        a = CodexAdapter()
        a.cache_home = self.root / "state"
        path = self.root / "sessions" / "legacy.jsonl"
        rows = [{"type": "session_meta", "payload": {"id": "old-session", "cwd": "/before"}},
                {"type": "event_msg", "payload": {"type": "user_message", "message": "old title"}},
                {"type": "response_item", "payload": {"type": "function_call_output", "output": "x" * 800000}},
                {"type": "turn_context", "payload": {"cwd": "/last"}}]
        write_rows(path, rows)
        with patch.object(a, "codex_home", return_value=self.root):
            with patch.object(codex_module, "_rollout_json", wraps=codex_module._rollout_json) as decode:
                self.assertEqual(a.list_sessions(project_dir="/before")[0].cwd, "/last")
                self.assertLess(max(len(call.args[0]) for call in decode.call_args_list), 1000)
            original_lookup = RolloutCache.lookup

            def replace_during_lookup(cache, original_path, signature):
                entry = original_lookup(cache, original_path, signature)
                self.assertIsNotNone(entry)
                new = self.root / "replacement"
                write_rows(new, [
                    {"type": "session_meta", "payload": {"id": "new-session", "cwd": "/after"}},
                    {"type": "event_msg", "payload": {"type": "user_message", "message": "new title"}},
                ])
                new.replace(original_path)
                return entry

            with patch.object(RolloutCache, "lookup", replace_during_lookup):
                self.assertEqual(a.list_sessions(project_dir="/before"), [])
            result, = a.list_sessions(project_dir="/after")
            self.assertEqual((result.session_id, result.title), ("new-session", "new title"))

    def test_exact_or_unambiguous_claude_and_agy_ids(self):
        claude, agy = ClaudeAdapter(), AgyAdapter()
        with patch.object(claude, "claude_home", return_value=self.root), patch.object(agy, "app_data_dir", return_value=self.root):
            for sid in ("abc", "abcd-one", "abcd-two"):
                write_rows(claude.session_root() / "project" / f"{sid}.jsonl",
                           [{"type": "user", "sessionId": "ancestor", "message": {"content": "question"}}])
                write_rows(agy._mirror_path(sid), [{"type": "USER_INPUT", "content": "question"}])
            for a in (claude, agy):
                with self.subTest(agent=a.name):
                    for target, canonical in (("ABC", "abc"), ("abcd-o", "abcd-one")):
                        self.assertEqual(a.resolve_session_id(target), canonical)
                        self.assertEqual(a.read_session(target).info.session_id, canonical)
                    for call in (a.read_session, a.resolve_session_id):
                        with self.assertRaisesRegex(ValueError, "Ambiguous"):
                            call("abcd")
                    self.assertIsNone(a.read_session("*"))

    def test_external_codex_resume_and_fork_send_child_id_to_cli(self):
        source = "abcdef00-1111-4111-8111-111111111111"
        origin = "a0000000-1111-4111-8111-111111111111"
        older, current = self.root / "older", self.root / "current"
        older.mkdir()
        current.mkdir()
        home = self.root / "codex"
        write_rows(home / "sessions" / f"rollout-2026-12-01-{source}.jsonl", [
            {"type": "session_meta", "payload": {"id": origin, "cwd": str(older)}},
            {"type": "turn_context", "payload": {"cwd": str(current)}},
        ])
        binary = self.root / "test-codex"
        binary.write_text(
            "#!/usr/bin/env python3\nimport sys, json\n"
            "sys.stdin.read()\n"
            "sid = 'new-child' if 'fork' in sys.argv else sys.argv[-2]\n"
            "print(json.dumps({'type': 'thread.started', 'thread_id': sid}))\n"
            "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'Done'}}))\n"
            "print(json.dumps({'type':'turn.completed'}))\n", encoding="utf-8")
        binary.chmod(0o700)
        store = StateStore(self.root / "state")
        svc = BatonrunService(store)
        with patch.object(CodexAdapter, "codex_home", return_value=home), patch.dict(
                os.environ, {"BATONRUN_CODEX_BIN": str(binary)}):
            res = svc.resume_task(source, agent="codex", prompt="resume")
            self.assertEqual((res.turn.status, res.task.workdir, res.turn.command[-2]),
                             ("ok", str(current), source))
            fork = svc.fork_task(agent="codex", project_dir=str(current), source_session_id="ABCDEF",
                                 prompt="fork")
            self.assertEqual((fork.turn.status, fork.task.source_session_id, fork.turn.command[-2]),
                             ("ok", source, source))

    def test_agy_reads_the_active_native_branch_including_reused_step_indices(self):
        a = AgyAdapter()
        with patch.object(a, "app_data_dir", return_value=self.root):
            database = self.root / "conversations" / "sample.db"
            database.parent.mkdir()
            metadata = field(1, field(1, 1800000000))
            with closing(sqlite3.connect(database)) as db, db:
                db.execute("CREATE TABLE trajectory_meta (cascade_id TEXT)")
                db.execute("INSERT INTO trajectory_meta VALUES ('sample')")
                db.execute("CREATE TABLE steps (idx INT, step_type INT, step_format INT, metadata BLOB, step_payload BLOB)")
                db.executemany("INSERT INTO steps VALUES (?, ?, 0, ?, ?)", [
                    (0, 14, metadata, field(19, field(2, b"current prompt"))),
                    (1, 15, metadata, field(20, field(14, b"private reasoning"))),
                    (2, 15, metadata, field(20, field(1, b"active answer"))),
                ])
            stale = [{"step_index": 0, "type": "USER_INPUT", "content": "rolled back"},
                     {"step_index": 2, "type": "PLANNER_RESPONSE", "content": "old answer"},
                     {"step_index": 4, "type": "USER_INPUT", "content": "extra discarded turn"}]
            write_rows(a._mirror_path("sample"), stale)
            tr = a.read_session("sam")
            self.assertEqual(tr.info.extra["history_source"], "active_branch")
            self.assertEqual(tr.info.source_path, str(database))
            self.assertEqual(tr.info.title, "current prompt")
            self.assertEqual(tr.total_messages, 2)
            self.assertEqual([m.text for m in tr.messages], ["current prompt", "active answer"])
            self.assertEqual(tr.messages[0].timestamp, "2027-01-15T08:00:00Z")
            real_connect = sqlite3.connect

            def read_only_connect(filename, **kwargs):
                if filename.startswith(database.as_uri() + "?"):
                    raise sqlite3.OperationalError("unable to open database file")
                return real_connect(filename, **kwargs)

            with patch("batonrun.adapters.agy.sqlite3.connect", side_effect=read_only_connect):
                self.assertEqual(a.read_session("sample").info.extra["history_source"], "active_branch")
                # If an active journal is inaccessible, an immutable copy of the main
                # file would omit committed changes. Surface that distinction.
                wal = Path(str(database) + "-wal")
                wal.write_bytes(b"pending WAL")
                self.assertEqual(a.read_session("sample").info.extra["history_source"], "unverified_branch")
                wal.unlink()
            a._mirror_path("sample").unlink()
            self.assertEqual([s.session_id for s in a.list_sessions()], ["sample"])
            self.assertEqual(a.read_session("sample").total_messages, 2)
            write_rows(a._mirror_path("sample"), stale)
            with closing(sqlite3.connect(database)) as db, db:
                db.execute("UPDATE steps SET step_format=31 WHERE idx=2")
            unverified = a.read_session("sample")
            self.assertEqual(unverified.info.extra["history_source"], "unverified_branch")
            self.assertIn("--seed-summary", unverified.info.extra["history_warning"])
            database.unlink()
            mirror = a.read_session("sample")
            self.assertEqual(mirror.info.extra["history_source"], "transcript_mirror")
            self.assertIn("rewound", mirror.info.extra["history_warning"])

    def test_message_windows_preserve_tail_and_original_message_counts(self):
        info = SessionInfo("codex", "demo")
        msgs = [SessionMessage("user", text) for text in ("hi", "x" * 1000, "y" * 50, "ok")]
        for last_turns in (0, 1, 3):
            for max_chars in (0, 1, 27, 60, 200, 4096):
                with self.subTest(last_turns=last_turns, max_chars=max_chars):
                    window = MessageWindow(last_turns, max_chars)
                    for msg in msgs:
                        window.append(msg)
                    kept, clipped = trim_messages(msgs, last_turns=last_turns, max_chars=max_chars)
                    tr = window.transcript(info)
                    self.assertEqual((tr.messages, tr.truncated, tr.total_messages), (kept, clipped, len(msgs)))


if __name__ == "__main__":
    unittest.main()
