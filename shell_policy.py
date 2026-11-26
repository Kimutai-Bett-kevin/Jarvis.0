"""Policy-bound command parsing and execution for the single-user JARVIS MVP.

This is an argv runner, not a shell. It deliberately accepts a small set of
engineering diagnostics and test runners. Linux executions use bubblewrap;
test runners additionally require a working network syscall filter.
"""

from __future__ import annotations

import os
import pathlib
import platform
import shlex
import shutil
import linux_sandbox


MAX_COMMAND_CHARS = 2_000
ALLOWED_EXECUTABLES = {"git", "pytest", "python", "python3", "rg", "ls", "pwd", "cat"}
GIT_READ_COMMANDS = {"status", "diff", "log", "branch", "rev-parse", "ls-files"}
SHELL_OPERATORS = set(";&|<>\n\r`$")


class CommandPolicyError(ValueError):
    """The requested command does not fit the configured execution policy."""


def project_roots() -> list[pathlib.Path]:
    """Return canonical project roots, defaulting to this JARVIS checkout."""
    configured = os.environ.get("JARVIS_PROJECT_ROOTS", "")
    paths = [part.strip() for part in configured.split(os.pathsep) if part.strip()]
    if not paths:
        paths = [str(pathlib.Path(__file__).resolve().parent)]
    roots = []
    for value in paths:
        path = pathlib.Path(value).expanduser().resolve()
        if path.is_dir() and path not in roots:
            roots.append(path)
    return roots


def _within(path: pathlib.Path, root: pathlib.Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _validate_git(argv: list[str]) -> None:
    if len(argv) < 2 or argv[1] not in GIT_READ_COMMANDS:
        raise CommandPolicyError("Git access is limited to status, diff, log, branch, rev-parse, and ls-files.")
    subcommand = argv[1]
    args = argv[2:]
    if any(arg in {"-o", "--output"} or arg.startswith("--output=") for arg in args):
        raise CommandPolicyError("Git output redirection is not allowed.")
    allowed_options = {
        "status": {"--short", "-s", "--branch", "--porcelain"},
        "diff": {"--cached"},
        "log": set(),
        "branch": {"--show-current", "--list", "-a", "-r"},
        "rev-parse": {"--show-toplevel", "--abbrev-ref", "HEAD"},
        "ls-files": {"--cached"},
    }
    if subcommand == "log" and args:
        if len(args) != 2 or args[0] not in {"-n", "--max-count"} or not args[1].isdigit():
            raise CommandPolicyError("git log is limited to an optional numeric result count.")
    elif any(arg not in allowed_options[subcommand] for arg in args):
        raise CommandPolicyError(f"Options and path filters are not allowed for git {subcommand}.")
    if subcommand == "branch" and any(arg not in {"--show-current", "--list", "-a", "-r"} for arg in args):
        raise CommandPolicyError("Only read-only git branch listing options are allowed.")
    if subcommand == "rev-parse" and any(arg not in {"--show-toplevel", "--abbrev-ref", "HEAD"} for arg in args):
        raise CommandPolicyError("Only read-only git rev-parse options are allowed.")
    if subcommand == "diff":
        # The repo may configure external diff drivers; do not invoke them.
        argv[2:2] = ["--no-ext-diff", "--no-textconv"]


def _validate_python(argv: list[str]) -> None:
    allowed = argv[1:3] in (["-m", "pytest"], ["-m", "unittest"])
    if not allowed:
        raise CommandPolicyError("Python is limited to running pytest or unittest modules; scripts and -c are disabled.")
    if argv[2] == "pytest" and len(argv) != 3:
        raise CommandPolicyError("pytest runs discovery in the approved project directory; custom paths and options are disabled.")
    if argv[2] == "unittest" and argv[3:] not in ([], ["discover"]):
        raise CommandPolicyError("unittest is limited to default discovery in the approved project directory.")


def _validate_read_paths(executable: str, argv: list[str], cwd: pathlib.Path, root: pathlib.Path) -> None:
    """Keep file-reading utilities from escaping the selected project root."""
    if executable == "git":
        if not any((ancestor / ".git").exists() for ancestor in [cwd, *cwd.parents] if _within(ancestor, root)):
            raise CommandPolicyError("Git commands require a repository contained within the configured project root.")
        return
    if executable == "pwd":
        if len(argv) != 1:
            raise CommandPolicyError("pwd does not accept arguments under this policy.")
        return
    if executable == "rg":
        if len(argv) < 2 or argv[1].startswith("-"):
            raise CommandPolicyError("rg is limited to `rg PATTERN [PATH ...]` without options.")
        path_args = argv[2:]
    elif executable == "cat":
        if len(argv) < 2 or any(arg.startswith("-") for arg in argv[1:]):
            raise CommandPolicyError("cat requires project-relative file paths and does not accept options.")
        path_args = argv[1:]
    elif executable == "ls":
        if any(arg.startswith("-") for arg in argv[1:]):
            raise CommandPolicyError("ls options are disabled; provide project-relative paths only.")
        path_args = argv[1:]
    else:
        return
    for value in path_args:
        candidate = pathlib.Path(value).expanduser()
        path = candidate.resolve() if candidate.is_absolute() else (cwd / candidate).resolve()
        if not _within(path, root):
            raise CommandPolicyError(f"Path '{value}' is outside the configured project root.")


def prepare_command(command: str, working_directory: str = "", additional_roots: list[str] | None = None) -> dict:
    """Parse and validate a staged command; return the exact approved argv/cwd."""
    if not isinstance(command, str) or not command.strip() or len(command) > MAX_COMMAND_CHARS:
        raise CommandPolicyError(f"Enter a command of 1–{MAX_COMMAND_CHARS} characters.")
    if any(char in SHELL_OPERATORS for char in command):
        raise CommandPolicyError("Shell operators, substitutions, and command chaining are disabled.")
    try:
        argv = shlex.split(command, posix=True)
    except ValueError as exc:
        raise CommandPolicyError(f"Could not parse command: {exc}") from exc
    if not argv:
        raise CommandPolicyError("The command is empty.")

    executable = pathlib.Path(argv[0]).name
    if argv[0] != executable or executable not in ALLOWED_EXECUTABLES:
        raise CommandPolicyError(f"'{argv[0]}' is not an approved executable. Allowed: {', '.join(sorted(ALLOWED_EXECUTABLES))}.")
    if executable == "git":
        _validate_git(argv)
    elif executable in {"python", "python3", "pytest"}:
        if executable == "pytest" and len(argv) != 1:
            raise CommandPolicyError("pytest runs discovery in the approved project directory; custom paths and options are disabled.")
        if executable != "pytest":
            _validate_python(argv)

    roots = project_roots()
    isolated_roots: set[pathlib.Path] = set()
    for value in additional_roots or []:
        try:
            extra = pathlib.Path(value).expanduser().resolve(strict=True)
        except (OSError, TypeError):
            raise CommandPolicyError("The approved task workspace is unavailable.")
        isolated_roots.add(extra)
        if extra.is_dir() and extra not in roots:
            roots.append(extra)
    if not roots:
        raise CommandPolicyError("No valid project root is configured. Set JARVIS_PROJECT_ROOTS to an existing directory.")
    requested = pathlib.Path(working_directory).expanduser() if working_directory else roots[0]
    if not requested.is_absolute():
        requested = roots[0] / requested
    cwd = requested.resolve()
    if not cwd.is_dir() or not any(_within(cwd, root) for root in roots):
        raise CommandPolicyError("The working directory must be an existing directory inside a configured project root.")
    root = next(root for root in roots if _within(cwd, root))
    _validate_read_paths(executable, argv, cwd, root)
    worktree_git = None
    if executable == "git":
        try:
            worktree_git = linux_sandbox.inspect_git_worktree(root, roots)
        except linux_sandbox.SandboxUnavailable as exc:
            raise CommandPolicyError(str(exc)) from exc

    resolved = shutil.which(executable)
    if not resolved:
        raise CommandPolicyError(f"'{executable}' is not installed or is not on PATH.")
    trusted_system_root = pathlib.Path("/usr").resolve()
    if not _within(pathlib.Path(resolved).resolve(), trusted_system_root):
        raise CommandPolicyError("The executable must resolve to a trusted system binary under /usr.")
    if platform.system() != "Linux" or not shutil.which("bwrap") or not hasattr(os, "memfd_create"):
        raise CommandPolicyError("Approved commands require Linux bubblewrap/seccomp isolation; nothing was staged.")
    # Writable access is only ever granted inside an approved, isolated task
    # workspace (a prepared git worktree) -- never on the real project
    # checkout passed in `additional_roots`, regardless of which executable
    # is running.
    writable = executable in {"pytest", "python", "python3"} and root in isolated_roots
    return {
        "argv": [resolved, *argv[1:]],
        "display_argv": argv,
        "cwd": str(cwd),
        "project_root": str(root),
        "requires_network_isolation": executable in {"pytest", "python", "python3"},
        "writable": writable,
        "env": safe_environment(),
        "worktree_git": worktree_git,
    }


def execute_prepared(prepared: dict, timeout: int = 120) -> dict:
    """Run only inside the Linux filesystem/syscall sandbox."""
    result = linux_sandbox.execute_prepared(prepared, timeout=timeout)
    output = result["output"].strip() or "(no output)"
    if result.get("truncated"):
        output += "\n[... output truncated]"
    return {"exit_code": result["exit_code"], "output": output}


def safe_environment() -> dict:
    """Environment passed to child processes; never inherit provider secrets."""
    env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "TERM") if key in os.environ}
    env.update({
        "PYTHONDONTWRITEBYTECODE": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_PAGER": "cat",
        "PAGER": "cat",
    })
    return env
