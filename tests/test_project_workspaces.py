"""Git task worktree creation and source-preservation checks."""

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import project_workspaces


def git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True)
    return result.stdout.strip()


def initialize_repo(root: Path) -> None:
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "JARVIS tests")
    git(root, "config", "user.email", "jarvis-tests@example.invalid")
    (root / ".gitignore").write_text(".env\n")
    (root / "app.py").write_text("print('committed')\n")
    (root / "settings.json").write_text("{}\n")
    git(root, "add", ".gitignore", "app.py", "settings.json")
    git(root, "commit", "-qm", "baseline")


class ProjectWorkspaceTests(unittest.TestCase):
    def test_approved_snapshot_copies_dirty_and_untracked_work_without_touching_source(self):
        with tempfile.TemporaryDirectory(prefix="jarvis-worktree-test-") as directory:
            base = Path(directory)
            repo = base / "source"
            workspace_base = base / "worktrees"
            initialize_repo(repo)
            (repo / "app.py").write_text("print('user change')\n")
            (repo / "new_module.py").write_text("VALUE = 7\n")
            (repo / ".env").write_text("must not be copied\n")
            original_status = git(repo, "status", "--short")
            task_id = "a" * 32

            staged = project_workspaces.stage_workspace(str(repo), task_id, str(workspace_base))
            self.assertEqual(staged["changed_files"], ["app.py"])
            self.assertEqual([item["path"] for item in staged["untracked_files"]], ["new_module.py"])
            self.assertFalse(workspace_base.exists())

            created = project_workspaces.create_workspace(staged)
            worktree = Path(created["workspace_path"])
            self.assertEqual(stat.S_IMODE(workspace_base.stat().st_mode), 0o700)
            self.assertEqual(created["branch_name"], f"jarvis/task/{task_id}")
            self.assertEqual(git(worktree, "branch", "--show-current"), created["branch_name"])
            self.assertEqual((worktree / "app.py").read_text(), "print('user change')\n")
            self.assertEqual((worktree / "new_module.py").read_text(), "VALUE = 7\n")
            self.assertFalse((worktree / ".env").exists())
            self.assertEqual((repo / "app.py").read_text(), "print('user change')\n")
            self.assertEqual(git(repo, "branch", "--show-current"), "main")
            self.assertEqual(git(repo, "status", "--short"), original_status)
            self.assertTrue(project_workspaces.validate_workspace(str(repo), str(worktree), created["branch_name"]))

            project_workspaces.remove_workspace(
                str(repo), str(worktree), str(workspace_base), created["branch_name"]
            )
            self.assertFalse(worktree.exists())
            self.assertEqual(git(repo, "branch", "--show-current"), "main")

    def test_workspace_approval_is_invalidated_when_source_changes_after_review(self):
        with tempfile.TemporaryDirectory(prefix="jarvis-worktree-stale-") as directory:
            base = Path(directory)
            repo = base / "source"
            initialize_repo(repo)
            (repo / "app.py").write_text("reviewed change\n")
            staged = project_workspaces.stage_workspace(str(repo), "b" * 32, str(base / "worktrees"))
            (repo / "app.py").write_text("changed after review\n")
            with self.assertRaises(project_workspaces.WorkspaceError):
                project_workspaces.create_workspace(staged)
            self.assertFalse((base / "worktrees").exists())
            self.assertEqual(git(repo, "branch", "--show-current"), "main")

    def test_sensitive_tracked_changes_and_untracked_symlinks_are_refused(self):
        with tempfile.TemporaryDirectory(prefix="jarvis-worktree-reject-") as directory:
            base = Path(directory)
            repo = base / "source"
            initialize_repo(repo)
            (repo / ".env").write_text("SYNTHETIC_TEST_VALUE=baseline\n")
            git(repo, "add", "-f", ".env")
            git(repo, "commit", "-qm", "synthetic config fixture")
            (repo / ".env").write_text("SYNTHETIC_TEST_VALUE=changed\n")
            with self.assertRaises(project_workspaces.WorkspaceError):
                project_workspaces.stage_workspace(str(repo), "c" * 32, str(base / "worktrees"))

            git(repo, "checkout", "--", ".env")
            (repo / "app.py").write_text("print('committed')\n")
            external = base / "outside.txt"
            external.write_text("not copied\n")
            (repo / "link.txt").symlink_to(external)
            with self.assertRaises(project_workspaces.WorkspaceError):
                project_workspaces.stage_workspace(str(repo), "d" * 32, str(base / "worktrees"))


if __name__ == "__main__":
    unittest.main()
