"""Unit tests for submodule/gitlink snapshot detection and partial Git evidence."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from batonrun.git_ops import capture_snapshot, collect_evidence


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "protocol.file.allow=always", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout


def _init_repo(path: Path, files: dict[str, str], msg: str = "init") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test User")
    for rel, content in files.items():
        fp = path / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-m", msg)
    return path


def _real_git_index(repo: Path) -> Path:
    raw = _git(repo, "rev-parse", "--path-format=absolute", "--git-path", "index").strip()
    return Path(raw)


class TestSubmoduleEvidence(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.upstream_lib = _init_repo(self.root / "upstream_lib", {"mod.py": "x = 1\n"})
        self.repo = _init_repo(self.root / "super", {"app.txt": "root v1\n"})
        _git(self.repo, "submodule", "add", str(self.upstream_lib), "lib")
        _git(self.repo, "commit", "-m", "add lib submodule")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_clean_and_unchanged_dirty_submodule_not_reported(self) -> None:
        lib = self.repo / "lib"
        lib_index = _real_git_index(lib)
        before_index_bytes = lib_index.read_bytes()

        # 1. Clean submodule untouched
        with capture_snapshot(self.repo) as before:
            ev_clean = collect_evidence(before, self.repo, self.root / "clean.diff")
        self.assertEqual(ev_clean.changed_files, [])
        self.assertEqual(ev_clean.evidence_status, "complete")
        self.assertEqual(ev_clean.warnings, [])
        self.assertIsNone(ev_clean.diff_file)
        self.assertEqual(lib_index.read_bytes(), before_index_bytes)

        # 2. Pre-existing dirty submodule (tracked + untracked) untouched during turn
        (lib / "mod.py").write_text("x = 2\n", encoding="utf-8")
        (lib / "scratch.txt").write_text("preexisting\n", encoding="utf-8")
        before_index_bytes = lib_index.read_bytes()

        with capture_snapshot(self.repo) as before:
            ev_dirty_idle = collect_evidence(before, self.repo, self.root / "idle.diff")
        self.assertEqual(ev_dirty_idle.changed_files, [])
        self.assertEqual(ev_dirty_idle.evidence_status, "complete")
        self.assertEqual(ev_dirty_idle.warnings, [])
        self.assertIn("lib", ev_dirty_idle.all_dirty_files)
        self.assertIsNone(ev_dirty_idle.diff_file)
        self.assertEqual(lib_index.read_bytes(), before_index_bytes)

    def test_submodule_internal_edit_with_unchanged_head_marks_partial(self) -> None:
        lib = self.repo / "lib"
        lib_index = _real_git_index(lib)
        before_index_bytes = lib_index.read_bytes()

        with capture_snapshot(self.repo) as before:
            (lib / "mod.py").write_text("x = 99\n", encoding="utf-8")
            ev = collect_evidence(before, self.repo, self.root / "turn.diff")

        self.assertEqual(ev.changed_files, ["lib"])
        self.assertEqual(ev.evidence_status, "partial")
        self.assertEqual(len(ev.warnings), 1)
        self.assertIn("lib", ev.warnings[0])
        self.assertIn("working tree changed", ev.warnings[0])
        self.assertIsNone(ev.diff_file)
        self.assertEqual(lib_index.read_bytes(), before_index_bytes)

    def test_preexisting_dirty_submodule_further_edited_and_reverted(self) -> None:
        lib = self.repo / "lib"
        (lib / "mod.py").write_text("x = 2\n", encoding="utf-8")

        # Further modify an already-dirty tracked file (HEAD unchanged)
        with capture_snapshot(self.repo) as before:
            (lib / "mod.py").write_text("x = 3\n", encoding="utf-8")
            ev_more = collect_evidence(before, self.repo, self.root / "more.diff")
        self.assertEqual(ev_more.changed_files, ["lib"])
        self.assertEqual(ev_more.evidence_status, "partial")
        self.assertEqual(len(ev_more.warnings), 1)
        self.assertIn("lib", ev_more.warnings[0])

        # Revert back to clean (HEAD still unchanged)
        with capture_snapshot(self.repo) as before:
            (lib / "mod.py").write_text("x = 1\n", encoding="utf-8")
            ev_revert = collect_evidence(before, self.repo, self.root / "revert.diff")
        self.assertEqual(ev_revert.changed_files, ["lib"])
        self.assertEqual(ev_revert.evidence_status, "partial")
        self.assertEqual(len(ev_revert.warnings), 1)
        self.assertIn("lib", ev_revert.warnings[0])

    def test_submodule_untracked_only_add_modify_delete(self) -> None:
        lib = self.repo / "lib"
        untracked = lib / "new_file.txt"

        # Add untracked
        with capture_snapshot(self.repo) as before:
            untracked.write_text("v1\n", encoding="utf-8")
            ev_add = collect_evidence(before, self.repo, self.root / "add.diff")
        self.assertEqual(ev_add.changed_files, ["lib"])
        self.assertEqual(ev_add.evidence_status, "partial")
        self.assertEqual(len(ev_add.warnings), 1)

        # Untouched with untracked present -> no change
        with capture_snapshot(self.repo) as before:
            ev_idle = collect_evidence(before, self.repo, self.root / "idle.diff")
        self.assertEqual(ev_idle.changed_files, [])
        self.assertEqual(ev_idle.evidence_status, "complete")
        self.assertEqual(ev_idle.warnings, [])

        # Modify untracked
        with capture_snapshot(self.repo) as before:
            untracked.write_text("v2\n", encoding="utf-8")
            ev_mod = collect_evidence(before, self.repo, self.root / "mod.diff")
        self.assertEqual(ev_mod.changed_files, ["lib"])
        self.assertEqual(ev_mod.evidence_status, "partial")

        # Delete untracked
        with capture_snapshot(self.repo) as before:
            untracked.unlink()
            ev_del = collect_evidence(before, self.repo, self.root / "del.diff")
        self.assertEqual(ev_del.changed_files, ["lib"])
        self.assertEqual(ev_del.evidence_status, "partial")

    def test_submodule_index_only_change_detected(self) -> None:
        lib = self.repo / "lib"
        (lib / "mod.py").write_text("x = 10\n", encoding="utf-8")

        # Worker only stages the already-dirty file (disk content and HEAD unchanged)
        with capture_snapshot(self.repo) as before:
            _git(lib, "add", "mod.py")
            ev = collect_evidence(before, self.repo, self.root / "stage.diff")

        self.assertEqual(ev.changed_files, ["lib"])
        self.assertEqual(ev.evidence_status, "partial")
        self.assertEqual(len(ev.warnings), 1)
        self.assertIn("lib", ev.warnings[0])
        self.assertIn("index changed", ev.warnings[0])

    def test_unchanged_dirty_sibling_submodule_excluded(self) -> None:
        upstream_other = _init_repo(self.root / "upstream_other", {"other.py": "y = 1\n"})
        _git(self.repo, "submodule", "add", str(upstream_other), "other")
        _git(self.repo, "commit", "-m", "add other submodule")

        # Pre-dirty `other` and leave it untouched during the turn
        (self.repo / "other" / "other.py").write_text("y = 999\n", encoding="utf-8")
        (self.repo / "other" / "untracked.txt").write_text("stay\n", encoding="utf-8")

        diff_out = self.root / "mixed.diff"
        with capture_snapshot(self.repo) as before:
            (self.repo / "app.txt").write_text("root v2\n", encoding="utf-8")
            (self.repo / "lib" / "mod.py").write_text("x = 42\n", encoding="utf-8")
            ev = collect_evidence(before, self.repo, diff_out)

        self.assertEqual(ev.changed_files, ["app.txt", "lib"])
        self.assertNotIn("other", ev.changed_files)
        self.assertEqual(ev.evidence_status, "partial")
        self.assertEqual(len(ev.warnings), 1)
        self.assertIn("lib", ev.warnings[0])
        self.assertNotIn("other", ev.warnings[0])
        # Superproject patch remains a clean, applicable Git patch for app.txt
        self.assertEqual(ev.diff_file, str(diff_out))
        _git(self.repo, "apply", "--reverse", "--check", str(diff_out))

    def test_submodule_is_identified_by_its_index_entry_after_gitmodules_is_removed(self) -> None:
        (self.repo / ".gitmodules").unlink()
        with capture_snapshot(self.repo) as before:
            (self.repo / "lib" / "mod.py").write_text("value = 9\n")
            evidence = collect_evidence(before, self.repo)
        self.assertEqual(evidence.changed_files, ["lib"])
        self.assertEqual(evidence.evidence_status, "partial")

    def test_unregistered_clone_is_tracked_across_turns_without_staging_it(self) -> None:
        rel = "vendor/clone"
        nested = self.repo / rel
        index = _real_git_index(self.repo)
        original = index.read_bytes()
        with capture_snapshot(self.repo) as first:
            _git(self.repo, "clone", str(self.upstream_lib), rel)
            self.assertEqual(collect_evidence(first, self.repo).changed_files, [rel])
        (nested / "mod.py").write_text("preexisting change\n")
        with capture_snapshot(self.repo) as second:
            (nested / "mod.py").write_text("further change\n")
            evidence = collect_evidence(second, self.repo)
        self.assertEqual((evidence.changed_files, evidence.evidence_status), ([rel], "partial"))
        with capture_snapshot(self.repo) as idle:
            self.assertEqual(collect_evidence(idle, self.repo).evidence_status, "complete")
        self.assertEqual(index.read_bytes(), original)

    def test_unregistered_broken_checkout_preserves_parent_patch(self) -> None:
        rel = "vendor/unfinished"
        nested = self.repo / rel
        nested.mkdir(parents=True)
        _git(nested, "init")
        (nested / "file").write_text("new file\n")
        patch = self.root / "parent.diff"
        for marker in ("unborn", "invalid gitdir"):
            with self.subTest(marker=marker):
                if marker == "invalid gitdir":
                    (nested / ".git").rename(self.root / "unfinished.git")
                    (nested / ".git").write_text("gitdir: /nonexistent/batonrun-test\n")
                with capture_snapshot(self.repo) as before:
                    (self.repo / "app.txt").write_text(marker + "\n")
                    evidence = collect_evidence(before, self.repo, patch)
                self.assertEqual((evidence.changed_files, evidence.evidence_status), (["app.txt"], "partial"))
                self.assertTrue(any(rel in warning for warning in evidence.warnings))
                _git(self.repo, "apply", "--reverse", "--check", str(patch))

    def test_submodule_path_with_spaces_and_cjk(self) -> None:
        rel = "third party/子模块 sub"
        upstream_space = _init_repo(self.root / "upstream_space", {"data.txt": "a\n"})
        _git(self.repo, "submodule", "add", str(upstream_space), rel)
        _git(self.repo, "commit", "-m", "add spaced submodule")

        sub = self.repo / rel
        with capture_snapshot(self.repo) as before:
            (sub / "data.txt").write_text("b\n", encoding="utf-8")
            ev = collect_evidence(before, self.repo, self.root / "space.diff")
        self.assertEqual(ev.changed_files, [rel])
        self.assertEqual(ev.evidence_status, "partial")
        self.assertEqual(len(ev.warnings), 1)
        self.assertIn(rel, ev.warnings[0])

        # Subsequent untouched turn stays complete
        with capture_snapshot(self.repo) as before:
            ev_idle = collect_evidence(before, self.repo, self.root / "space_idle.diff")
        self.assertEqual(ev_idle.changed_files, [])
        self.assertEqual(ev_idle.evidence_status, "complete")
        self.assertEqual(ev_idle.warnings, [])

    def test_submodule_init_deinit_delete_and_head_bump(self) -> None:
        # Clone without initializing submodules
        clone = self.root / "clone"
        _git(self.root, "clone", str(self.repo), str(clone))
        _git(clone, "config", "user.email", "test@example.com")
        _git(clone, "config", "user.name", "Test User")

        # 1. Initialize submodule (gitlink OID unchanged!)
        with capture_snapshot(clone) as before:
            _git(clone, "submodule", "update", "--init", "lib")
            ev_init = collect_evidence(before, clone, self.root / "init.diff")
        self.assertEqual(ev_init.changed_files, ["lib"])
        self.assertEqual(ev_init.evidence_status, "partial")
        self.assertEqual(len(ev_init.warnings), 1)
        self.assertIn("initialized", ev_init.warnings[0])

        # 2. Commit inside submodule (HEAD bump)
        with capture_snapshot(clone) as before:
            (clone / "lib" / "mod.py").write_text("x = 77\n", encoding="utf-8")
            _git(clone / "lib", "config", "user.email", "test@example.com")
            _git(clone / "lib", "config", "user.name", "Test User")
            _git(clone / "lib", "add", "mod.py")
            _git(clone / "lib", "commit", "-m", "bump lib")
            ev_bump = collect_evidence(before, clone, self.root / "bump.diff")
        self.assertEqual(ev_bump.changed_files, ["lib"])
        self.assertEqual(ev_bump.evidence_status, "partial")
        self.assertEqual(len(ev_bump.warnings), 1)
        self.assertIn("HEAD/commit updated", ev_bump.warnings[0])
        self.assertIsNotNone(ev_bump.diff_file)

        # 3. Deinitialize submodule (gitlink OID unchanged!)
        with capture_snapshot(clone) as before:
            _git(clone, "submodule", "deinit", "-f", "lib")
            ev_deinit = collect_evidence(before, clone, self.root / "deinit.diff")
        self.assertEqual(ev_deinit.changed_files, ["lib"])
        self.assertEqual(ev_deinit.evidence_status, "partial")
        self.assertEqual(len(ev_deinit.warnings), 1)
        self.assertIn("deinitialized", ev_deinit.warnings[0])

        # 4. Delete submodule via git rm
        with capture_snapshot(clone) as before:
            _git(clone, "rm", "-f", "lib")
            ev_rm = collect_evidence(before, clone, self.root / "rm.diff")
        self.assertIn("lib", ev_rm.changed_files)
        self.assertEqual(ev_rm.evidence_status, "partial")
        self.assertTrue(any("lib" in w and "removed" in w for w in ev_rm.warnings))

    def test_nested_submodules_and_broken_submodule_partial_evidence(self) -> None:
        upstream_a = _init_repo(self.root / "inner_a_src", {"a.txt": "a1\n"})
        upstream_b = _init_repo(self.root / "inner_b_src", {"b.txt": "b1\n"})
        upstream_outer = _init_repo(self.root / "outer_src", {"outer.txt": "o1\n"})
        _git(upstream_outer, "submodule", "add", str(upstream_a), "inner_a")
        _git(upstream_outer, "submodule", "add", str(upstream_b), "inner_b")
        _git(upstream_outer, "commit", "-m", "add nested submodules")

        _git(self.repo, "submodule", "add", str(upstream_outer), "outer")
        _git(self.repo, "submodule", "update", "--init", "--recursive", "outer")
        _git(self.repo, "commit", "-m", "add outer with nested")

        # Pre-dirty inner_a and leave it unchanged; edit only inner_b (HEAD unchanged everywhere)
        (self.repo / "outer" / "inner_a" / "a.txt").write_text("a_dirty\n", encoding="utf-8")

        with capture_snapshot(self.repo) as before:
            (self.repo / "outer" / "inner_b" / "b.txt").write_text("b2\n", encoding="utf-8")
            ev_nested = collect_evidence(before, self.repo, self.root / "nested.diff")

        self.assertEqual(ev_nested.changed_files, ["outer/inner_b"])
        self.assertEqual(ev_nested.evidence_status, "partial")
        self.assertEqual(len(ev_nested.warnings), 1)
        self.assertIn("outer/inner_b", ev_nested.warnings[0])
        self.assertNotIn("inner_a", ev_nested.warnings[0])

        # Broken submodule .git metadata should not crash snapshot or lose superproject patch
        broken_dot_git = self.repo / "lib" / ".git"
        original_dot_git = broken_dot_git.read_text(encoding="utf-8")
        broken_diff = self.root / "broken.diff"
        pre_broken_diff = self.root / "pre_broken.diff"
        try:
            with capture_snapshot(self.repo) as before:
                broken_dot_git.write_text("gitdir: /nonexistent/broken/path\n", encoding="utf-8")
                (self.repo / "app.txt").write_text("root v2 while lib broken\n", encoding="utf-8")
                ev_broken = collect_evidence(before, self.repo, broken_diff)
            self.assertEqual(ev_broken.changed_files, ["app.txt", "lib"])
            self.assertEqual(ev_broken.evidence_status, "partial")
            self.assertTrue(any("lib" in w for w in ev_broken.warnings))
            self.assertEqual(ev_broken.diff_file, str(broken_diff))
            self.assertIn("+root v2 while lib broken", broken_diff.read_text(encoding="utf-8"))
            _git(self.repo, "apply", "--reverse", "--check", str(broken_diff))

            # Already-broken submodule before capture still allows superproject patch & marks partial
            with capture_snapshot(self.repo) as before:
                (self.repo / "app.txt").write_text("root v3 while lib already broken\n", encoding="utf-8")
                ev_pre = collect_evidence(before, self.repo, pre_broken_diff)
            self.assertEqual(ev_pre.changed_files, ["app.txt"])
            self.assertEqual(ev_pre.evidence_status, "partial")
            self.assertTrue(any("lib" in w for w in ev_pre.warnings))
            self.assertEqual(ev_pre.diff_file, str(pre_broken_diff))
            _git(self.repo, "apply", "--reverse", "--check", str(pre_broken_diff))
        finally:
            broken_dot_git.write_text(original_dot_git, encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
