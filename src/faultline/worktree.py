"""Isolated Git checkouts for reviewable SQL edits."""

from __future__ import annotations

import os
from pathlib import Path, PureWindowsPath
import subprocess
import tempfile
from uuid import uuid4


def _git(directory: Path, *args: str, env: dict | None = None) -> str:
    # A caller running inside a Git hook may have exported its own index or tree.
    isolated = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    result = subprocess.run(
        ["git", "--literal-pathspecs", "-C", str(directory), *args],
        env={**isolated, **(env or {})}, capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"git {args[0]} failed")
    return result.stdout


def _relative_path(value: str | Path) -> Path:
    path = Path(value)
    windows = PureWindowsPath(value)
    if (path.anchor or windows.anchor or ":" in str(value)
            or any(part.lower() in {"..", ".git"} for part in windows.parts)):
        raise ValueError(f"Unsafe repository path: {value!r}")
    return path


class GitWorktreeSandbox:
    """Check out committed HEAD. Only explicitly retained branches survive exit."""

    def __init__(self, repo_path, branch_prefix="faultline/fix", *, keep_branch=False):
        self.repo_path = Path(repo_path).resolve()
        try:
            root = _git(self.repo_path, "rev-parse", "--show-toplevel").strip()
            self.head = _git(self.repo_path, "rev-parse", "--verify", "HEAD").strip()
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"Expected a Git checkout with a commit at {self.repo_path}") from exc
        if Path(root).resolve() != self.repo_path:
            raise ValueError("Pass the Git repository root and use dbt_subdir for subprojects")
        self.branch = f"{branch_prefix}-{uuid4().hex}"
        self.keep_branch = keep_branch
        self.path: Path | None = None
        self._edits: set[str] = set()
        self._added = False

    def __enter__(self):
        if self.path is not None:
            raise RuntimeError("Sandbox already active")
        _git(self.repo_path, "check-ref-format", "--branch", self.branch)
        if _git(self.repo_path, "branch", "--list", self.branch).strip():
            raise RuntimeError(f"Branch already exists: {self.branch}")
        self._temp = tempfile.TemporaryDirectory(prefix="faultline_git_")
        self.path = Path(self._temp.name).resolve() / "checkout"
        try:
            if self.path.is_relative_to(self.repo_path):
                raise ValueError("Temporary directory must be outside the repository")
            _git(self.repo_path, "worktree", "add", "-b", self.branch, str(self.path), "HEAD")
            self._added = True
            if _git(self.path, "rev-parse", "HEAD").strip() != self.head:
                raise RuntimeError("Repository HEAD changed since diagnosis")
        except BaseException:
            self._cleanup(keep=False)
            raise
        return self

    def _cleanup(self, *, keep: bool):
        try:
            if self._added or (self.path / ".git").exists():
                _git(self.repo_path, "worktree", "remove", "--force", str(self.path))
            if not keep and _git(self.repo_path, "branch", "--list", self.branch).strip():
                _git(self.repo_path, "branch", "-D", "--", self.branch)
        finally:
            self._temp.cleanup()
            self.path = None
            self._added = False
            self._edits.clear()

    def __exit__(self, exc_type, exc_value, traceback):
        self._cleanup(keep=self.keep_branch)

    def apply_sql_edit(self, rel_path, content: str) -> Path:
        """Stage exactly this SQL file, excluding build outputs and holdout data."""
        if self.path is None:
            raise RuntimeError("Sandbox is not active")
        rel = _relative_path(rel_path)
        target = self.path / rel
        if rel.suffix.lower() != ".sql" or target.resolve() != target:
            raise ValueError(f"Expected a SQL path inside the worktree: {rel_path!r}")
        target.parent.mkdir(parents=True, exist_ok=True)
        # Replacing a directory entry also avoids writing through an existing hard link.
        with tempfile.NamedTemporaryFile(dir=target.parent, delete_on_close=False) as edit:
            edit.write(content.encode("utf-8"))
            edit.close()
            Path(edit.name).replace(target)
        _git(self.path, "add", "--", rel.as_posix())
        self._edits.add(rel.as_posix())
        return target

    def git_diff(self) -> str:
        if self.path is None:
            raise RuntimeError("Sandbox is not active")
        if not self._edits:
            return ""
        return _git(self.path, "diff", "--cached", "--no-color", "--no-ext-diff",
                    "HEAD", "--", *sorted(self._edits))

    def commit_repair(self, message, author_name="Faultline Bot",
                      author_email="faultline-bot@users.noreply.github.com") -> str:
        if not self._edits or not self.git_diff():
            raise ValueError("No SQL edits to commit")
        if _git(self.path, "diff", "--name-only", "--", *sorted(self._edits)):
            raise RuntimeError("SQL changed after staging")
        identity = {
            "GIT_AUTHOR_NAME": author_name, "GIT_AUTHOR_EMAIL": author_email,
            "GIT_COMMITTER_NAME": author_name, "GIT_COMMITTER_EMAIL": author_email,
        }
        _git(self.path, "commit", "--no-gpg-sign", "-m", message, "--only", "--",
             *sorted(self._edits), env=identity)
        return _git(self.path, "rev-parse", "HEAD").strip()
