"""Create approved, task-scoped Git worktrees without altering the source checkout."""

from __future__ import annotations

import hashlib
import os
import pathlib
import re
import shutil
import stat
import subprocess

import linux_sandbox


MAX_TRACKED_PATCH_BYTES = 20 * 1024 * 1024
MAX_UNTRACKED_FILE_BYTES = 15 * 1024 * 1024
MAX_UNTRACKED_TOTAL_BYTES = 100 * 1024 * 1024


class WorkspaceError(ValueError):
    """The source checkout cannot be copied safely to a task worktree."""


def _git_env() -> dict[str, str]:
    env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL") if key in os.environ}
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    })
    return env


def _git(root: pathlib.Path, *args: str, input_bytes: bytes | None = None, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["git", "-C", str(root), *args], input=input_bytes, capture_output=True,
        timeout=30, env=_git_env(), check=False,
    )
    if check and result.returncode:
        raise WorkspaceError("Git could not prepare the isolated project workspace.")
    return result


def _is_sensitive(relative: str) -> bool:
    parts = pathlib.PurePosixPath(relative).parts
    sensitive_dirs = {name.lower() for name in linux_sandbox.SENSITIVE_DIRS}
    sensitive_names = {name.lower() for name in linux_sandbox.SENSITIVE_NAMES}
    sensitive_names.discard("settings.json")
    sensitive_names.add(".git")
    for part in parts:
        lower = part.lower()
        if (lower in sensitive_dirs or lower in sensitive_names or lower.startswith(".env")
                or (lower == "settings.json" and "whatsapp" in {item.lower() for item in parts})
                or any(marker in lower for marker in ("secret", "credential", "token"))
                or lower.endswith(linux_sandbox.SENSITIVE_SUFFIXES)):
            return True
    return False


def _safe_relative(value: str) -> pathlib.PurePosixPath:
    path = pathlib.PurePosixPath(value)
    if (not value or "\x00" in value or "\\" in value or path.is_absolute()
            or any(part in {"", ".", ".."} for part in path.parts)):
        raise WorkspaceError("The checkout contains a path that cannot be copied safely.")
    if _is_sensitive(value):
        raise WorkspaceError("The checkout has changes to a credential or sensitive path; those changes were not copied.")
    return path


def _repo_root(root: pathlib.Path) -> pathlib.Path:
    canonical = root.expanduser().resolve()
    result = _git(canonical, "rev-parse", "--show-toplevel")
    discovered = pathlib.Path(result.stdout.decode().strip()).resolve()
    if discovered != canonical:
        raise WorkspaceError("Select the Git repository root itself before preparing a task workspace.")
    return canonical


def validate_workspace(source_root: str, workspace_path: str, branch_name: str) -> bool:
    try:
        source = _repo_root(pathlib.Path(source_root))
        workspace = pathlib.Path(workspace_path).expanduser().resolve(strict=True)
        if not workspace.is_dir():
            return False
        top_level = pathlib.Path(_git(workspace, "rev-parse", "--show-toplevel").stdout.decode().strip()).resolve()
        branch = _git(workspace, "branch", "--show-current").stdout.decode().strip()
        common_raw = _git(workspace, "rev-parse", "--git-common-dir").stdout.decode().strip()
        common = pathlib.Path(common_raw)
        if not common.is_absolute():
            common = (workspace / common).resolve()
        return top_level == workspace and branch == branch_name and common.resolve() == (source / ".git").resolve()
    except (OSError, WorkspaceError, subprocess.SubprocessError, UnicodeError):
        return False


def _snapshot(root: pathlib.Path) -> dict:
    root = _repo_root(root)
    head = _git(root, "rev-parse", "HEAD").stdout.decode().strip()
    tracked_raw = _git(root, "ls-files", "-z").stdout
    try:
        tracked_files = [entry.decode("utf-8") for entry in tracked_raw.split(b"\0") if entry]
    except UnicodeDecodeError as exc:
        raise WorkspaceError("The checkout contains a non-UTF-8 path that cannot be reviewed safely.") from exc
    if any(_is_sensitive(name) for name in tracked_files):
        raise WorkspaceError("The repository tracks a credential or sensitive path; no workspace snapshot was made.")
    changed_raw = _git(root, "diff", "--name-only", "-z", "HEAD", "--").stdout
    try:
        changed = [entry.decode("utf-8") for entry in changed_raw.split(b"\0") if entry]
    except UnicodeDecodeError as exc:
        raise WorkspaceError("The checkout contains a non-UTF-8 path that cannot be reviewed safely.") from exc
    for name in changed:
        _safe_relative(name)
    patch = _git(root, "diff", "--no-ext-diff", "--no-textconv", "--binary", "HEAD", "--").stdout
    if len(patch) > MAX_TRACKED_PATCH_BYTES:
        raise WorkspaceError("The checkout has too much tracked work in progress to snapshot safely.")

    untracked_raw = _git(root, "ls-files", "--others", "--exclude-standard", "-z").stdout
    try:
        untracked_names = [entry.decode("utf-8") for entry in untracked_raw.split(b"\0") if entry]
    except UnicodeDecodeError as exc:
        raise WorkspaceError("The checkout contains a non-UTF-8 path that cannot be reviewed safely.") from exc
    untracked = []
    total = 0
    for name in sorted(untracked_names):
        relative = _safe_relative(name)
        source = root.joinpath(*relative.parts)
        current = root
        for part in relative.parts:
            current = current / part
            info = current.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise WorkspaceError("Untracked symlinks cannot be copied into an isolated task workspace.")
        info = source.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise WorkspaceError("Only regular untracked files can be copied into an isolated task workspace.")
        if info.st_size > MAX_UNTRACKED_FILE_BYTES:
            raise WorkspaceError("An untracked file is too large to snapshot safely.")
        content = source.read_bytes()
        if len(content) > MAX_UNTRACKED_FILE_BYTES:
            raise WorkspaceError("An untracked file changed size while being read.")
        total += len(content)
        if total > MAX_UNTRACKED_TOTAL_BYTES:
            raise WorkspaceError("Untracked files exceed the task workspace snapshot limit.")
        untracked.append({
            "path": name,
            "sha256": hashlib.sha256(content).hexdigest(),
            "size": len(content),
            "mode": info.st_mode & 0o777,
            "content": content,
        })
    return {
        "root": str(root), "head": head,
        "changed_files": changed,
        "diff": patch,
        "diff_sha256": hashlib.sha256(patch).hexdigest(),
        "untracked": untracked,
    }


def stage_workspace(repo_root: str, task_id: str, workspace_base: str) -> dict:
    root = pathlib.Path(repo_root).expanduser().resolve()
    base = pathlib.Path(workspace_base).expanduser().resolve()
    try:
        base.relative_to(root)
    except ValueError:
        pass
    else:
        raise WorkspaceError("The task workspace folder must be outside the source checkout.")
    if not all(char in "0123456789abcdef" for char in task_id) or len(task_id) != 32:
        raise WorkspaceError("Invalid task identity.")
    snapshot = _snapshot(root)
    branch = f"jarvis/task/{task_id}"
    path = base / f"{root.name}-{task_id}"
    if path.exists() or path.is_symlink():
        raise WorkspaceError("The task workspace path already exists.")
    ref = _git(root, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False)
    if ref.returncode == 0:
        raise WorkspaceError("The task branch already exists.")
    return {
        "source_root": snapshot["root"], "workspace_base": str(base),
        "workspace_path": str(path), "branch_name": branch,
        "base_commit": snapshot["head"],
        "diff_sha256": snapshot["diff_sha256"],
        "changed_files": snapshot["changed_files"],
        "untracked_files": [
            {key: item[key] for key in ("path", "sha256", "size", "mode")}
            for item in snapshot["untracked"]
        ],
    }


def create_workspace(payload: dict) -> dict:
    root = pathlib.Path(payload["source_root"]).resolve()
    expected = {
        "head": payload["base_commit"],
        "diff_sha256": payload["diff_sha256"],
        "changed_files": payload["changed_files"],
        "untracked_files": payload["untracked_files"],
    }
    snapshot = _snapshot(root)
    actual = {
        "head": snapshot["head"],
        "diff_sha256": snapshot["diff_sha256"],
        "changed_files": snapshot["changed_files"],
        "untracked_files": [
            {key: item[key] for key in ("path", "sha256", "size", "mode")}
            for item in snapshot["untracked"]
        ],
    }
    if actual != expected:
        raise WorkspaceError("The source checkout changed after review; no branch or workspace was created.")
    base = pathlib.Path(payload["workspace_base"]).resolve()
    path = pathlib.Path(payload["workspace_path"]).resolve()
    if path.parent != base or path.exists() or path.is_symlink():
        raise WorkspaceError("The reviewed task workspace path is unavailable.")
    branch = payload["branch_name"]
    ref = _git(root, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False)
    if ref.returncode == 0:
        raise WorkspaceError("The reviewed task branch already exists.")

    created = False
    try:
        base.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(base, 0o700)
        _git(root, "worktree", "add", "-b", branch, str(path), snapshot["head"])
        created = True
        if snapshot["diff"]:
            _git(path, "apply", "--binary", "--whitespace=nowarn", input_bytes=snapshot["diff"])
        for item in snapshot["untracked"]:
            relative = _safe_relative(item["path"])
            target = path.joinpath(*relative.parts)
            current = path
            for part in relative.parts[:-1]:
                current = current / part
                if current.is_symlink():
                    raise WorkspaceError("A tracked symlink blocks an untracked file path.")
                current.mkdir(exist_ok=True)
            if target.exists() or target.is_symlink():
                raise WorkspaceError("An untracked file collides with content in the task branch.")
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), item["mode"])
            try:
                view = memoryview(item["content"])
                while view:
                    written = os.write(fd, view)
                    view = view[written:]
                os.fsync(fd)
            finally:
                os.close(fd)
        after = _snapshot(root)
        if {
            "head": after["head"],
            "diff_sha256": after["diff_sha256"],
            "changed_files": after["changed_files"],
            "untracked_files": [
                {key: item[key] for key in ("path", "sha256", "size", "mode")}
                for item in after["untracked"]
            ],
        } != expected:
            raise WorkspaceError("The source checkout changed while it was being copied; the task branch was removed.")
        for item in snapshot["untracked"]:
            copied = path.joinpath(*pathlib.PurePosixPath(item["path"]).parts).read_bytes()
            if hashlib.sha256(copied).hexdigest() != item["sha256"]:
                raise WorkspaceError("A copied file failed its integrity check; the task branch was removed.")
        return {
            "workspace_path": str(path), "branch_name": branch,
            "base_commit": snapshot["head"],
            "copied_changes": len(snapshot["changed_files"]) + len(snapshot["untracked"]),
        }
    except Exception:
        if created:
            _git(root, "worktree", "remove", "--force", str(path), check=False)
            _git(root, "branch", "-D", branch, check=False)
        elif path.exists() and path.parent == base:
            shutil.rmtree(path, ignore_errors=True)
        raise


def remove_workspace(source_root: str, workspace_path: str, workspace_base: str, branch_name: str) -> None:
    root = _repo_root(pathlib.Path(source_root))
    path = pathlib.Path(workspace_path).resolve(strict=False)
    base = pathlib.Path(workspace_base).resolve(strict=False)
    if (path.parent != base or not re.fullmatch(r"jarvis/task/[0-9a-f]{32}", branch_name)
            or path == root or root in path.parents):
        raise WorkspaceError("Invalid workspace cleanup path.")
    if path.exists() and validate_workspace(str(root), str(path), branch_name):
        _git(root, "worktree", "remove", "--force", str(path))
        _git(root, "branch", "-D", branch_name)
