"""Unit tests for git snapshots, incremental in-place diffing, and worktrees."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from batonrun.git_ops import (
    capture_snapshot,
    collect_evidence,
    create_worktree,
    is_git_repo,
    remove_worktree,
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True)


class TestGitOps(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        _git(self.repo, "init")
        _git(self.repo, "config", "user.email", "test@example.com")
        _git(self.repo, "config", "user.name", "Test User")
        (self.repo / "base.txt").write_text("v1\n", encoding="utf-8")
        (self.repo / "untouched.txt").write_text("keep\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "init")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_in_place_incremental_detection_with_preexisting_dirty_files(self) -> None:
        # User already has an uncommitted dirty file BEFORE worker runs
        (self.repo / "untouched.txt").write_text("user local edit\n", encoding="utf-8")
        (self.repo / "user_note.txt").write_text("preexisting untracked\n", encoding="utf-8")

        diff_out = self.root / "turn.diff"
        with capture_snapshot(self.repo) as before:
            (self.repo / "base.txt").write_text("v2 by worker\n", encoding="utf-8")
            (self.repo / "worker_new.py").write_text("print('hi')\n", encoding="utf-8")
            ev = collect_evidence(before, self.repo, diff_output_path=diff_out)
        self.assertTrue(ev.is_git_repo)
        self.assertEqual(ev.changed_files, ["base.txt", "worker_new.py"])
        self.assertIn("untouched.txt", ev.all_dirty_files)
        self.assertIn("user_note.txt", ev.all_dirty_files)
        self.assertEqual(ev.untracked_count, 2)
        self.assertFalse(ev.working_tree_clean)
        self.assertTrue(diff_out.is_file())
        diff_text = diff_out.read_text(encoding="utf-8")
        self.assertIn("v2 by worker", diff_text)
        self.assertIn("+++ b/worker_new.py", diff_text)
        self.assertNotIn("untouched.txt", diff_text + ev.diff_stat)
        self.assertNotIn("user_note.txt", diff_text + ev.diff_stat)
        _git(self.repo, "apply", "--reverse", "--check", str(diff_out))
        with capture_snapshot(self.repo) as before:
            noop = collect_evidence(before, self.repo, self.root / "noop.diff")
        self.assertEqual(noop.changed_files, [])
        self.assertEqual(noop.diff_stat, "")
        self.assertIsNone(noop.diff_file)
        self.assertFalse((self.root / "noop.diff").exists())

    def test_git_receipt_counts_newly_reachable_history_and_bounds_previews(self):
        with capture_snapshot(self.repo) as before:
            _git(self.repo, "switch", "-c", "topic")
            for index in range(7):
                _git(self.repo, "commit", "--allow-empty", "-m", f"step {index} " + "x"*150)
            result = collect_evidence(before, self.repo)
        self.assertEqual(result.head_change, "fast_forward")
        self.assertNotEqual(result.branch_before, result.branch)
        self.assertEqual((result.commit_count, len(result.commits_created)), (7, 5))
        self.assertEqual(result.commits_created[0]["hash"], result.head_after)
        self.assertEqual(len(result.commits_created[0]["subject"]), 120)
        with capture_snapshot(self.repo) as before:
            _git(self.repo, "switch", "--detach", result.head_before)
            _git(self.repo, "commit", "--allow-empty", "-m", "alternate")
            result = collect_evidence(before, self.repo)
        self.assertEqual(result.head_change, "non_fast_forward")
        self.assertEqual(result.commit_count, 1)
        self.assertEqual(result.commits_created[0]["subject"], "alternate")

    def test_receipt_initial_commit(self):
        repo = self.root / "unborn"
        repo.mkdir()
        _git(repo, "init")
        with capture_snapshot(repo) as before:
            _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "--allow-empty", "-m", "initial")
            receipt = collect_evidence(before, repo)
        self.assertEqual((receipt.head_change, receipt.commit_count), ("initial", 1))
        self.assertIsNone(receipt.head_before)
        self.assertTrue(receipt.working_tree_clean)

    def test_patch_uses_dirty_content_even_if_worker_commits(self) -> None:
        file = self.repo / "base.txt"
        file.write_text("staged by user\n")
        _git(self.repo, "add", "base.txt")
        file.write_text("unstaged by user\n")
        with capture_snapshot(self.repo) as before:
            file.write_text("worker revision\n")
            _git(self.repo, "add", "base.txt")
            _git(self.repo, "commit", "-m", "worker turn")
            ev = collect_evidence(before, self.repo, self.root / "turn.diff")
        patch = Path(ev.diff_file).read_text()
        self.assertEqual(ev.changed_files, ["base.txt"])
        self.assertNotEqual(ev.head_before, ev.head_after)
        self.assertIn("-unstaged by user\n+worker revision", patch)
        self.assertNotIn("-staged by user", patch)
        self.assertNotIn("-v1", patch)

    def test_unborn_repo_binary_names_symlinks_and_index(self) -> None:
        repo = self.root / "empty repo"
        repo.mkdir()
        _git(repo, "init")
        (repo / ".gitignore").write_text("ignored\n")
        (repo / "ignored").write_text("ignore me")
        (repo / "staged").write_text("user staged")
        _git(repo, "add", "staged")
        index = repo / ".git" / "index"
        before_index = index.read_bytes()
        external = self.root / "outside"
        external.write_text("external contents")
        name = "换行\nname.bin"
        out = self.root / "turn.diff"
        with capture_snapshot(repo) as before:
            (repo / name).write_bytes(b"abc\0\xff")
            (repo / "link").symlink_to(external)
            ev = collect_evidence(before, repo, out)
        self.assertEqual(ev.changed_files, ["link", name])
        self.assertIn(b"GIT binary patch", out.read_bytes())
        self.assertNotIn(b"external contents", out.read_bytes())
        self.assertEqual(index.read_bytes(), before_index)
        _git(repo, "apply", "--reverse", "--check", str(out))

    def test_non_git_directory_graceful(self) -> None:
        plain = self.root / "plain"
        plain.mkdir()
        self.assertFalse(is_git_repo(plain))
        snap = capture_snapshot(plain)
        ev = collect_evidence(snap, plain)
        self.assertFalse(ev.is_git_repo)
        self.assertEqual(ev.changed_files, [])

    def test_worktree_create_and_remove(self) -> None:
        wt_root = self.root / "worktrees"
        wt_path, branch = create_worktree(self.repo, wt_root, "t_wt01")
        self.assertTrue(wt_path.is_dir())
        self.assertEqual(branch, "batonrun/t_wt01")
        self.assertTrue((wt_path / "base.txt").is_file())
        remove_worktree(self.repo, wt_path, force=True)
        self.assertFalse(wt_path.exists())


if __name__ == "__main__":
    unittest.main()
