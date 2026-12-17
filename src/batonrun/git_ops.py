"""Git snapshot, incremental diff evidence, and optional worktree isolation."""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from batonrun.models import GitEvidence

_GIT_REPO_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_SUPER_PREFIX",
)
_MAX_SUBMODULE_DEPTH = 8


def _submodule_env() -> dict[str, str]:
    env = dict(os.environ)
    for key in _GIT_REPO_ENV_VARS:
        env.pop(key, None)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _run_git(cwd: Path, args: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        errors="replace",
    )


def is_git_repo(path: Path) -> bool:
    if not path.exists():
        return False
    proc = _run_git(path, ["rev-parse", "--is-inside-work-tree"])
    return proc.returncode == 0 and proc.stdout.strip() == "true"


def git_repo_root(path: Path) -> Path | None:
    proc = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=path, capture_output=True, timeout=30)
    if proc.returncode != 0:
        return None
    out = proc.stdout.removesuffix(b"\n")
    return Path(os.fsdecode(out)).resolve() if out else None


def _git_output(
    root: Path, args: list[str], env: dict[str, str], *, output: BinaryIO | None = None,
) -> bytes:
    command = [
        "git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
        "-c", "core.splitIndex=false", *args,
    ]
    proc = subprocess.run(
        command, cwd=root, env=env, stdout=output or subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
    )
    if proc.returncode:
        detail = proc.stderr.decode("utf-8", errors="backslashreplace").strip()
        raise RuntimeError(f"Git evidence failed ({args[0]}): {detail}")
    return proc.stdout or b""


@dataclass(frozen=True)
class SubmoduleState:
    status: str  # "checked_out" | "uninitialized" | "missing" | "error"
    head: str | None = None
    index_digest: str | None = None
    worktree_tree: str | None = None
    error: str | None = None


@dataclass
class RepoSnapshot:
    is_git: bool
    root: Path
    head: str | None = None
    branch: str | None = None
    tree: str | None = None
    scratch: tempfile.TemporaryDirectory | None = None
    submodules: dict[str, SubmoduleState] = field(default_factory=dict)

    def __enter__(self) -> RepoSnapshot:
        return self

    def __exit__(self, *exc: object) -> None:
        if self.scratch is not None:
            self.scratch.cleanup()


def _snapshot_env(root: Path, scratch: Path, *, base_env: dict[str, str] | None = None) -> dict[str, str]:
    # Preserve the real index's tracked/ignored and sparse-checkout semantics.
    # All blob, tree and index writes go to private temporary storage.
    env = dict(os.environ if base_env is None else base_env, GIT_OPTIONAL_LOCKS="0")

    def git_path(name: str) -> Path:
        raw = _git_output(root, ["rev-parse", "--path-format=absolute", "--git-path", name], env)
        return Path(os.fsdecode(raw.removesuffix(b"\n")))

    source_index = git_path("index")
    original_objects = git_path("objects")
    objects = scratch / "objects"
    objects.mkdir(parents=True, exist_ok=True)
    index = scratch / "index"
    if source_index.is_file():
        shutil.copy2(source_index, index)
    else:
        index.unlink(missing_ok=True)
    # info/alternates accepts a literal path per line, including paths containing colons.
    info = objects / "info"
    info.mkdir(exist_ok=True)
    (info / "alternates").write_bytes(os.fsencode(original_objects) + b"\n")
    env.update(GIT_INDEX_FILE=str(index), GIT_OBJECT_DIRECTORY=str(objects))
    return env


def _write_worktree(root: Path, env: dict[str, str], exclude: list[str] | None = None) -> str:
    pathspecs = [".", *(f":(top,literal,exclude){p}" for p in (exclude or ()))]
    _git_output(root, ["add", "--all", "--", *pathspecs], env)
    return _git_output(root, ["write-tree"], env).decode("ascii").strip()


def _untracked_checkouts(root: Path, env: dict[str, str]) -> set[str]:
    # Git reports an unregistered checkout (including an unborn one) as a
    # directory ending in '/'. If its .git is broken, Git may list individual
    # files instead. Check their ancestors once, respecting Git's ignore rules.
    raw = _git_output(root, ["ls-files", "--others", "--exclude-standard", "-z"], env)
    paths: set[str] = set()
    examined = {""}
    for entry in raw.split(b"\0"):
        if entry.endswith(b"/"):
            paths.add(os.fsdecode(entry[:-1]))
            continue
        parent = os.path.dirname(os.fsdecode(entry))
        while parent not in examined:
            examined.add(parent)
            if os.path.lexists(root / parent / ".git"):
                paths.add(parent)
            parent = os.path.dirname(parent)
    return paths


def _capture_submodules(
    root: Path, *, prefix: str = "", depth: int = 0, index: bytes | None = None,
) -> tuple[dict[str, SubmoduleState], list[str]]:
    """Fingerprint registered and worktree-only checkouts which a parent patch cannot cover."""
    env = _submodule_env()
    if index is None:
        index_env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
        index = _git_output(root, ["ls-files", "--stage", "-z"], index_env)
    else:
        index_env = env
    paths = _untracked_checkouts(root, index_env)
    if b"160000 " in index:
        paths.update(os.fsdecode(record.split(b"\t", 1)[1]) for record in index.split(b"\0")
                     if record.startswith(b"160000 "))
    states: dict[str, SubmoduleState] = {}
    broken: list[str] = []
    for rel in sorted(paths):
        if any(str(parent) in paths for parent in Path(rel).parents):
            continue  # The nearest checkout owns discovery of its nested repositories.
        path = root / rel
        name = f"{prefix}/{rel}" if prefix else rel
        if not path.exists() and not path.is_symlink():
            states[name] = SubmoduleState("missing")
            continue
        try:
            if depth >= _MAX_SUBMODULE_DEPTH or path.resolve() != path or not path.is_dir():
                raise ValueError("submodule nesting or directory cannot be verified")
            if not (path / ".git").exists() and not (path / ".git").is_symlink():
                states[name] = SubmoduleState("uninitialized")
                continue
            top = _git_output(path, ["rev-parse", "--show-toplevel"], env).removesuffix(b"\n")
            if Path(os.fsdecode(top)).resolve() != path:
                raise ValueError("submodule working directory cannot be verified")
            head = _git_output(path, ["rev-parse", "--verify", "HEAD"], env).decode("ascii").strip()
            stage = _git_output(path, ["ls-files", "--stage", "-z"], env)
            nested, excluded = _capture_submodules(path, prefix=name, depth=depth + 1, index=stage)
            states.update(nested)
            # Only the object ID is compared between turns. Drop the private
            # index and object store as soon as this submodule has been hashed.
            with tempfile.TemporaryDirectory(prefix="batonrun-submodule-") as tmp:
                tree = _write_worktree(path, _snapshot_env(path, Path(tmp), base_env=env), exclude=excluded)
            states[name] = SubmoduleState("checked_out", head, hashlib.sha256(stage).hexdigest(), tree)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            states[name] = SubmoduleState("error", error=str(exc))
            broken.append(rel)
    return states, broken


def _diff_submodules(
    before: dict[str, SubmoduleState], after: dict[str, SubmoduleState], gitlink_changes: set[str],
) -> tuple[set[str], list[str]]:
    changed: set[str] = set()
    warnings: list[str] = []
    replaced: set[str] = set()
    for path in sorted(before.keys() | after.keys() | gitlink_changes):
        old, new = before.get(path), after.get(path)
        error = next((state.error for state in (new, old) if state and state.status == "error"), None)
        if old == new and path not in gitlink_changes:
            if error:
                warnings.append(f"Could not inspect submodule '{path}': {error}")
            continue
        if not error and any(path.startswith(parent + "/") for parent in replaced):
            continue
        changed.add(path)
        if error:
            detail = f"could not be inspected: {error}"
        elif old is None and new is None:
            detail = "gitlink changed"
        elif old is None:
            detail = "added"
            replaced.add(path)
        elif new is None or new.status == "missing":
            detail = "removed"
            replaced.add(path)
        elif old.status != new.status:
            detail = "initialized" if new.status == "checked_out" else "deinitialized"
            replaced.add(path)
        else:
            reasons = []
            if old.head != new.head or path in gitlink_changes:
                reasons.append("HEAD/commit updated")
            if old.worktree_tree != new.worktree_tree:
                reasons.append("working tree changed")
            if old.index_digest != new.index_digest:
                reasons.append("index changed")
            detail = ", ".join(reasons) or "state changed"
        warnings.append(f"Submodule '{path}' ({detail}). Its internal files are outside the superproject patch.")
    return changed, warnings


def _worktree_status(root: Path, broken_direct: list[str]) -> tuple[dict[str, list[str]], str | None]:
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    base_args = ["status", "--porcelain=v1", "--no-renames", "-z", "-uall"]
    warning = None
    try:
        paths = [".", *(f":(top,literal,exclude){rel}" for rel in broken_direct)]
        raw = _git_output(root, [*base_args, "--ignore-submodules=none", "--", *paths], env)
    except RuntimeError as exc:
        raw = _git_output(root, [*base_args, "--ignore-submodules=all"], env)
        warning = f"Git status omitted submodule details: {exc}"
    entries = {"staged": [], "unstaged": [], "untracked": [], "unverified": sorted(broken_direct)}
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        path = os.fsdecode(entry[3:])
        if entry.startswith(b"??"):
            entries["untracked"].append(path)
        else:
            if entry[:1] != b" ":
                entries["staged"].append(path)
            if entry[1:2] != b" ":
                entries["unstaged"].append(path)
    return entries, warning


def inspect_worktree(workdir: Path) -> dict:
    """Live status, kept separate from the evidence captured on worker exit."""
    try:
        if not workdir.is_dir():
            return {"status": "missing", "working_tree_clean": None}
        root = git_repo_root(workdir)
        if root is None:
            return {"status": "not_applicable", "working_tree_clean": None}
        entries, warning = _worktree_status(root, [])
        return dict(status="partial" if warning else "complete", root=str(root), warning=warning,
                    working_tree_clean=None if warning else not any(entries.values()), **entries)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        return {"status": "unavailable", "working_tree_clean": None, "warning": str(exc)}


def _commit_range(root: Path, evidence: GitEvidence) -> None:
    """Compare reachability, without attributing commits or contacting a remote."""
    before, after = evidence.head_before, evidence.head_after
    if before == after:
        evidence.head_change = "unchanged" if after else "unborn"
        evidence.commit_count, evidence.commits_created = 0, []
        return
    if not after:
        evidence.head_change = "removed"
        return
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    if before:
        raw = _git_output(root, ["rev-list", "--left-right", "--count", f"{before}...{after}", "--"], env)
        removed, added = map(int, raw.split())
        evidence.head_change = "non_fast_forward" if removed else "fast_forward"
    else:
        added = int(_git_output(root, ["rev-list", "--count", after, "--"], env))
        evidence.head_change = "initial"
    revisions = f"{before}..{after}" if before else after
    commits = []
    if added:
        raw = _git_output(root, ["log", "--no-notes", "--no-show-signature", "-z",
                                 "--format=%H%x00%s", revisions, "--"], env)
        parts = raw.removesuffix(b"\0").split(b"\0")
        for oid, subject in zip(parts[::2], parts[1::2]):
            commits.append({"hash": oid.decode("ascii"), "subject": subject.decode("utf-8", "replace")[:120]})
    evidence.commit_count, evidence.commits_created = added, commits[:5]
    evidence.additional_commits = commits[5:]


def capture_snapshot(workdir: Path) -> RepoSnapshot:
    workdir = workdir.resolve()
    root = git_repo_root(workdir)
    if root is None:
        return RepoSnapshot(is_git=False, root=workdir)
    head = _run_git(root, ["rev-parse", "--verify", "HEAD"])
    branch = _run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"])
    scratch = tempfile.TemporaryDirectory(prefix="batonrun-git-")
    try:
        scratch_path = Path(scratch.name)
        submodules, broken_direct = _capture_submodules(root)
        env = _snapshot_env(root, scratch_path)
        tree = _write_worktree(root, env, exclude=broken_direct)
        return RepoSnapshot(
            is_git=True,
            root=root,
            head=head.stdout.strip() if not head.returncode else None,
            branch=branch.stdout.strip() if not branch.returncode else None,
            tree=tree,
            scratch=scratch,
            submodules=submodules,
        )
    except BaseException:
        scratch.cleanup()
        raise


def collect_evidence(
    before: RepoSnapshot,
    workdir: Path,
    diff_output_path: Path | None = None,
) -> GitEvidence:
    if before.scratch is None or before.tree is None:
        return GitEvidence(is_git_repo=False)

    root = git_repo_root(workdir)
    if root != before.root:
        raise RuntimeError(f"Git worktree at {workdir} changed during this turn")

    after_submodules, broken_direct = _capture_submodules(root)

    entries, status_warning = _worktree_status(root, broken_direct)
    dirty = sorted(set().union(*entries.values()))
    env = _snapshot_env(root, Path(before.scratch.name))
    after_tree = _write_worktree(root, env, exclude=broken_direct)
    head = _run_git(root, ["rev-parse", "--verify", "HEAD"])
    branch = _run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"])
    evidence = GitEvidence(
        is_git_repo=True,
        head_before=before.head,
        branch_before=before.branch,
        head_after=head.stdout.strip() if not head.returncode else None,
        branch=branch.stdout.strip() if not branch.returncode else None,
        all_dirty_files=dirty,
        working_tree_clean=None if status_warning or broken_direct else not dirty,
        untracked_count=None if status_warning or broken_direct else len(entries["untracked"]),
    )
    try:
        _commit_range(root, evidence)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        evidence.evidence_status = "partial"
        evidence.warnings.append(f"Could not compare Git commits: {exc}")
    if status_warning:
        evidence.evidence_status = "partial"
        evidence.warnings.append(status_warning)

    changed_set: set[str] = set()
    diff_gitlinks: set[str] = set()
    if before.tree != after_tree:
        revisions = [before.tree, after_tree, "--"]
        options = ["diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames"]
        raw_diff = _git_output(root, [*options, "--raw", "-z", *revisions], env)
        tokens = raw_diff.split(b"\0")
        for idx in range(0, len(tokens) - 1, 2):
            header, path_bytes = tokens[idx], tokens[idx + 1]
            if not header or not path_bytes:
                continue
            path = os.fsdecode(path_bytes)
            changed_set.add(path)
            parts = header.lstrip(b":").split(b" ")
            if len(parts) >= 2 and (parts[0] == b"160000" or parts[1] == b"160000"):
                diff_gitlinks.add(path)
        stat = _git_output(root, [*options, "--stat", *revisions], env)
        evidence.diff_stat = stat.decode("utf-8", errors="replace").strip()
        if diff_output_path is not None:
            diff_output_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=diff_output_path.parent, delete=False) as patch:
                try:
                    patch_options = ["--src-prefix=a/", "--dst-prefix=b/", "--binary", "--full-index"]
                    _git_output(root, [*options, *patch_options, *revisions], env, output=patch)
                    os.replace(patch.name, diff_output_path)
                finally:
                    Path(patch.name).unlink(missing_ok=True)
            evidence.diff_file = str(diff_output_path)

    sub_changed, sub_warnings = _diff_submodules(before.submodules, after_submodules, diff_gitlinks)
    changed_set.update(sub_changed)
    if sub_warnings:
        evidence.evidence_status = "partial"
    evidence.warnings.extend(sub_warnings)
    evidence.changed_files = sorted(changed_set)
    return evidence


@dataclass(frozen=True)
class ManagedWorktree:
    path: Path
    branch: str
    initial_head: str
    created_branch: bool


def create_managed_worktree(
    project_dir: Path,
    worktrees_root: Path,
    task_id: str,
    branch_name: str | None = None,
) -> ManagedWorktree:
    """Create an isolated git worktree for a task."""
    root = git_repo_root(project_dir)
    if root is None:
        raise RuntimeError(f"Cannot create worktree: {project_dir} is not inside a git repository")

    branch = branch_name or f"batonrun/{task_id}"
    target = worktrees_root.resolve() / task_id
    if target.parent != worktrees_root.resolve():
        raise ValueError(f"Invalid managed worktree name: {task_id}")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)

    # Check if branch already exists
    ref_check = _run_git(root, ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"])
    created_branch = ref_check.returncode != 0
    initial_ref = "HEAD" if created_branch else f"refs/heads/{branch}"
    initial = _run_git(root, ["rev-parse", "--verify", initial_ref])
    if initial.returncode != 0:
        raise RuntimeError(f"Cannot create a worktree from {initial_ref}: {initial.stderr.strip()}")
    target.mkdir(mode=0o700)  # Reserve this exact path; an existing directory belongs to another operation.
    receipt = ManagedWorktree(target, branch, initial.stdout.strip(), False)
    try:
        if created_branch:
            proc = _run_git(root, ["branch", "--", branch, receipt.initial_head])
            if proc.returncode:
                raise RuntimeError(f"git branch failed: {proc.stderr.strip()}")
            receipt = ManagedWorktree(target, branch, receipt.initial_head, True)
        proc = _run_git(root, ["worktree", "add", "--", str(target), branch])
        if proc.returncode:
            raise RuntimeError(f"git worktree add failed: {proc.stderr.strip() or proc.stdout.strip()}")
    except BaseException as exc:
        # A failing post-checkout hook can leave a fully registered checkout.
        try:
            if target.is_dir() and git_repo_root(target) == target:
                discard_unused_worktree(root, receipt)
            else:
                if target.exists():
                    target.rmdir()  # Only an empty directory may be reclaimed here.
                if receipt.created_branch:
                    _delete_unused_branch(root, receipt)
        except (OSError, RuntimeError, subprocess.SubprocessError) as recovery_error:
            raise RuntimeError(f"{exc}. Worktree cleanup: {recovery_error}") from exc
        raise
    return receipt


def create_worktree(
    project_dir: Path, worktrees_root: Path, task_id: str, branch_name: str | None = None,
) -> tuple[Path, str]:
    checkout = create_managed_worktree(project_dir, worktrees_root, task_id, branch_name)
    return checkout.path, checkout.branch


def discard_unused_worktree(project_dir: Path, checkout: ManagedWorktree) -> None:
    """Unwind pre-dispatch setup only while this exact checkout is still pristine."""
    root = git_repo_root(project_dir)
    if root is None or git_repo_root(checkout.path) != checkout.path:
        raise RuntimeError(f"Worktree identity changed; retained {checkout.path}")
    branch = _run_git(checkout.path, ["symbolic-ref", "-q", "HEAD"])
    head = _run_git(checkout.path, ["rev-parse", "--verify", "HEAD"])
    ref = f"refs/heads/{checkout.branch}"
    dirty = _run_git(checkout.path, ["status", "--porcelain", "--untracked-files=all",
                                     "--ignored=matching", "--ignore-submodules=none"])
    if (branch.stdout.strip() != ref or head.stdout.strip() != checkout.initial_head
            or dirty.returncode or dirty.stdout):
        raise RuntimeError(f"Worktree changed during setup; retained {checkout.path}")
    remove_worktree(root, checkout.path)
    if checkout.created_branch:
        _delete_unused_branch(root, checkout)


def _delete_unused_branch(root: Path, checkout: ManagedWorktree) -> None:
    ref = f"refs/heads/{checkout.branch}"
    in_use = _run_git(root, ["for-each-ref", "--format=%(worktreepath)", ref])
    if in_use.returncode or in_use.stdout.strip():
        raise RuntimeError(f"Branch in use; retained {checkout.branch}")
    deleted = _run_git(root, ["update-ref", "-d", ref, checkout.initial_head])
    if deleted.returncode:
        raise RuntimeError(f"Branch changed during setup; retained {checkout.branch}")


def remove_worktree(project_dir: Path, worktree_path: Path, force: bool = False) -> None:
    root = git_repo_root(project_dir) or project_dir
    args = ["worktree", "remove"]
    if force:
        args.append("--force")
    args.append(str(worktree_path))
    proc = _run_git(root, args)
    if proc.returncode != 0:
        raise RuntimeError(f"git worktree remove failed: {proc.stderr.strip() or proc.stdout.strip()}")
