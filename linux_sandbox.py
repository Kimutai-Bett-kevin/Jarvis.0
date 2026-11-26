"""Linux process and filesystem sandbox using bubblewrap plus seccomp."""

from __future__ import annotations

import os
import pathlib
import platform
import selectors
import shutil
import struct
import subprocess
import time
from functools import lru_cache


WORKSPACE = pathlib.Path("/workspace")
MAX_OUTPUT_BYTES = 256_000
SENSITIVE_DIRS = {".aws", ".ssh", ".gnupg", ".docker", ".kube", "secrets", "credentials", "private"}
SKIP_SCAN_DIRS = {".git"}
SENSITIVE_NAMES = {
    ".netrc", ".npmrc", ".pypirc", ".token", "allowlist.json", "settings.json",
    "credentials", "credentials.json", "secrets.json", "service-account.json",
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa",
}
SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".kdbx", ".mobileprovision")


class SandboxUnavailable(RuntimeError):
    pass


def _syscalls(machine: str) -> tuple[int, int, list[int], list[int]]:
    if machine in {"x86_64", "amd64"}:
        return 0xC000003E, 41, [53], [42, 43, 44, 45, 46, 47, 48, 49, 50, 288, 299, 307,
                                           165, 166, 155, 161, 308, 272, 304, 425, 321]
    if machine in {"aarch64", "arm64"}:
        return 0xC00000B7, 198, [199], [203, 202, 206, 207, 211, 212, 210, 200, 201, 242, 243, 269,
                                           40, 39, 41, 51, 268, 97, 265, 425, 280]
    raise SandboxUnavailable(f"No syscall filter is configured for Linux architecture '{machine}'.")


def _seccomp_program() -> bytes:
    """Build a classic BPF filter: deny network sockets except AF_UNIX IPC."""
    arch, socket_nr, socketpair_nrs, denied_nrs = _syscalls(platform.machine())
    instructions: list[tuple[int, int, int, int]] = []

    def stmt(code: int, value: int) -> None:
        instructions.append((code, 0, 0, value))

    def jump(code: int, value: int, yes: int, no: int) -> None:
        instructions.append((code, yes, no, value))

    # seccomp_data.arch at byte 4; kill unknown ABIs to prevent syscall-number bypass.
    stmt(0x20, 4)                            # BPF_LD | BPF_W | BPF_ABS
    jump(0x15, arch, 1, 0)                  # BPF_JMP | BPF_JEQ | BPF_K
    stmt(0x06, 0x80000000)                  # SECCOMP_RET_KILL_PROCESS
    stmt(0x20, 0)                            # syscall number
    jump(0x45, 0x40000000, 0, 1)            # reject x32 ABI on x86_64 (harmless on arm64)
    stmt(0x06, 0x80000000)
    stmt(0x20, 0)

    # Permit AF_UNIX socket/socketpair for local test-runner IPC only.
    for nr in [socket_nr, *socketpair_nrs]:
        jump(0x15, nr, 0, 3)
        stmt(0x20, 16)                       # args[0], socket domain
        jump(0x15, 1, 1, 0)                 # AF_UNIX skips the deny instruction
        stmt(0x06, 0x00050001)               # SECCOMP_RET_ERRNO | EPERM

    for nr in denied_nrs:
        jump(0x15, nr, 0, 1)
        stmt(0x06, 0x00050001)
    stmt(0x06, 0x7FFF0000)                   # SECCOMP_RET_ALLOW
    return b"".join(struct.pack("=HBBI", *instruction) for instruction in instructions)


def _hidden_paths(root: pathlib.Path) -> list[tuple[str, str]]:
    """Return (kind, relative path) entries for credentials hidden in the workspace."""
    hidden: set[tuple[str, str]] = set()
    for current, directories, files in os.walk(root, followlinks=False):
        current_path = pathlib.Path(current)
        for name in list(directories):
            path = current_path / name
            relative = path.relative_to(root).as_posix()
            config_cli_dir = ".config" in path.relative_to(root).parts[:-1] and name.lower() in {"gh", "gcloud", "containers"}
            if name.lower().startswith(".env") or name.lower() in SENSITIVE_DIRS or config_cli_dir:
                hidden.add(("dir", relative))
                directories.remove(name)
            elif name in SKIP_SCAN_DIRS:
                directories.remove(name)
        for name in files:
            path = current_path / name
            lower = name.lower()
            if (
                lower.startswith(".env")
                or lower in SENSITIVE_NAMES
                or any(marker in lower for marker in ("secret", "credential", "token"))
                or lower.endswith(SENSITIVE_SUFFIXES)
            ):
                hidden.add(("file", path.relative_to(root).as_posix()))
    git_config = root / ".git" / "config"
    if git_config.is_file():
        hidden.add(("git-config", ".git/config"))
    return sorted(hidden)


def _mapped_path(value: str, root: pathlib.Path) -> str:
    candidate = pathlib.Path(value)
    if candidate.is_absolute():
        try:
            relative = candidate.resolve(strict=False).relative_to(root)
            return str(WORKSPACE / relative)
        except ValueError:
            return value
    return value


def inspect_git_worktree(root: pathlib.Path, authorized_roots: list[pathlib.Path]) -> dict | None:
    """Resolve a linked worktree's metadata only when its common Git dir is authorized."""
    git_marker = root / ".git"
    if git_marker.is_dir():
        return None
    if not git_marker.is_file() or git_marker.is_symlink():
        return None
    try:
        if git_marker.stat().st_size > 4096:
            raise SandboxUnavailable("The worktree metadata pointer is invalid.")
        marker = git_marker.read_text().strip()
        if not marker.startswith("gitdir: "):
            raise SandboxUnavailable("The worktree metadata pointer is invalid.")
        gitdir_value = pathlib.Path(marker[8:])
        gitdir = (gitdir_value if gitdir_value.is_absolute() else root / gitdir_value).resolve(strict=True)
        for allowed in authorized_roots:
            common = (allowed / ".git").resolve(strict=True)
            expected_worktrees = common / "worktrees"
            try:
                gitdir.relative_to(expected_worktrees)
            except ValueError:
                continue
            common_file = gitdir / "commondir"
            if not common_file.is_file() or common_file.stat().st_size > 4096:
                raise SandboxUnavailable("The linked worktree metadata is incomplete.")
            common_value = pathlib.Path(common_file.read_text().strip())
            resolved_common = (common_value if common_value.is_absolute() else gitdir / common_value).resolve(strict=True)
            if resolved_common != common:
                raise SandboxUnavailable("The linked worktree points to an unauthorized Git directory.")
            alternates = common / "objects" / "info" / "alternates"
            if alternates.is_file() and alternates.stat().st_size:
                raise SandboxUnavailable("Git object alternates are not supported inside the command sandbox.")
            return {"gitdir": str(gitdir), "common_dir": str(common)}
        raise SandboxUnavailable("The linked worktree Git directory is outside authorized project roots.")
    except OSError as exc:
        raise SandboxUnavailable("The linked worktree Git metadata could not be validated.") from exc


def _sandbox_argv(
    prepared: dict,
    bwrap: str,
    seccomp_fd: int | None,
    *,
    read_only: bool,
) -> tuple[list[str], tuple[int, ...]]:
    root = pathlib.Path(prepared["project_root"]).resolve()
    cwd = pathlib.Path(prepared["cwd"]).resolve()
    try:
        workspace_cwd = WORKSPACE / cwd.relative_to(root)
    except ValueError as exc:
        raise SandboxUnavailable("The command directory moved outside its configured project root.") from exc

    argv = [bwrap,
        "--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
        "--die-with-parent", "--new-session",
        "--dir", "/usr", "--ro-bind", "/usr", "/usr",
        "--symlink", "usr/bin", "/bin",
        "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/lib64", "/lib64",
        "--dir", "/etc",
    ]
    ld_cache = pathlib.Path("/etc/ld.so.cache")
    if ld_cache.is_file():
        argv.extend(["--ro-bind", str(ld_cache), "/etc/ld.so.cache"])
    argv.extend(["--dir", str(WORKSPACE), "--ro-bind" if read_only else "--bind", str(root), str(WORKSPACE)])
    metadata_fds: list[int] = []

    def _empty_data_fd() -> int:
        # bwrap consumes a --ro-bind-data fd after its first use, so every
        # destination needs its own fd rather than sharing one.
        fd = os.memfd_create("jarvis-empty-data", flags=0)
        metadata_fds.append(fd)
        return fd

    worktree_git = prepared.get("worktree_git")
    if worktree_git:
        gitdir = pathlib.Path(worktree_git["gitdir"]).resolve(strict=True)
        common_dir = pathlib.Path(worktree_git["common_dir"]).resolve(strict=True)
        marker_fd = os.memfd_create("jarvis-worktree-marker", flags=0)
        commondir_fd = os.memfd_create("jarvis-worktree-commondir", flags=0)
        gitdir_fd = os.memfd_create("jarvis-worktree-gitdir", flags=0)
        metadata_fds.extend([marker_fd, commondir_fd, gitdir_fd])
        os.write(marker_fd, b"gitdir: /run/jarvis/worktree\n")
        os.write(commondir_fd, b"../common\n")
        os.write(gitdir_fd, b"/workspace/.git\n")
        for fd in (marker_fd, commondir_fd, gitdir_fd):
            os.lseek(fd, 0, os.SEEK_SET)
        argv.extend([
            "--dir", "/run", "--dir", "/run/jarvis",
            "--ro-bind", str(common_dir), "/run/jarvis/common",
            "--ro-bind", str(gitdir), "/run/jarvis/worktree",
            "--ro-bind-data", str(marker_fd), "/workspace/.git",
            "--ro-bind-data", str(commondir_fd), "/run/jarvis/worktree/commondir",
            "--ro-bind-data", str(gitdir_fd), "/run/jarvis/worktree/gitdir",
            "--ro-bind-data", str(_empty_data_fd()), "/run/jarvis/common/config",
        ])
        worktree_config = gitdir / "config.worktree"
        if worktree_config.exists():
            argv.extend(["--ro-bind-data", str(_empty_data_fd()), "/run/jarvis/worktree/config.worktree"])

    for kind, relative in _hidden_paths(root):
        destination = str(WORKSPACE / relative)
        if kind == "dir":
            argv.extend(["--tmpfs", destination])
        else:
            argv.extend(["--ro-bind-data", str(_empty_data_fd()), destination])

    argv.extend([
        "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
        "--chdir", str(workspace_cwd),
    ])
    if seccomp_fd is not None:
        argv.extend(["--seccomp", str(seccomp_fd)])
    argv.append("--")
    command_argv = [_mapped_path(value, root) for value in prepared["argv"]]
    return [*argv, *command_argv], tuple(metadata_fds)


@lru_cache(maxsize=4)
def _seccomp_available(bwrap: str) -> bool:
    """Probe filter support with /usr/bin/true; never run project code in the probe."""
    fd = os.memfd_create("jarvis-seccomp-probe", flags=0)
    os.write(fd, _seccomp_program())
    command = [
        bwrap, "--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts",
        "--die-with-parent", "--dir", "/usr", "--ro-bind", "/usr", "/usr",
        "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/lib64", "/lib64", "--dir", "/etc",
    ]
    cache = pathlib.Path("/etc/ld.so.cache")
    if cache.is_file():
        command.extend(["--ro-bind", str(cache), "/etc/ld.so.cache"])
    command.extend(["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--seccomp", str(fd), "--", "/usr/bin/true"])
    try:
        result = subprocess.run(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            env={"PATH": "/usr/bin:/bin"}, pass_fds=(fd,), timeout=4, check=False,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False
    finally:
        os.close(fd)


def execute_prepared(prepared: dict, *, timeout: int, max_output_bytes: int = MAX_OUTPUT_BYTES) -> dict:
    if platform.system() != "Linux":
        raise SandboxUnavailable("OS-isolated command execution is currently available on Linux only.")
    bwrap = shutil.which("bwrap")
    if not bwrap or not hasattr(os, "memfd_create"):
        raise SandboxUnavailable("Linux command execution requires bubblewrap and memfd support; nothing was run.")

    requires_network_isolation = bool(prepared.get("requires_network_isolation"))
    filtered = _seccomp_available(bwrap)
    if requires_network_isolation and not filtered:
        raise SandboxUnavailable(
            "This host blocks seccomp/network isolation; test code was not run. "
            "Read-only project commands remain available."
        )

    seccomp_fd = os.memfd_create("jarvis-seccomp", flags=0) if filtered else None
    if seccomp_fd is not None:
        os.write(seccomp_fd, _seccomp_program())
    try:
        sandbox_command, metadata_fds = _sandbox_argv(
            prepared, bwrap, seccomp_fd, read_only=not prepared.get("writable")
        )
        child_env = dict(prepared["env"])
        child_env["HOME"] = "/tmp"
        child_env["PATH"] = "/usr/local/bin:/usr/bin:/bin"
        child_env["TMPDIR"] = "/tmp"
        inherited_fds = tuple([*metadata_fds] + ([seccomp_fd] if seccomp_fd is not None else []))
        process = subprocess.Popen(
            sandbox_command,
            cwd="/",
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            close_fds=True,
            pass_fds=inherited_fds,
        )
        assert process.stdout is not None
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)
        output = bytearray()
        truncated = False
        deadline = time.monotonic() + timeout
        try:
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    process.kill()
                    process.wait()
                    raise subprocess.TimeoutExpired(prepared["argv"], timeout)
                for key, _ in selector.select(min(remaining, 0.25)):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    available = max_output_bytes - len(output)
                    if available > 0:
                        output.extend(chunk[:available])
                    if len(chunk) > available:
                        truncated = True
            try:
                return_code = process.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise subprocess.TimeoutExpired(prepared["argv"], timeout)
        finally:
            selector.close()
            process.stdout.close()
    finally:
        for fd in locals().get("metadata_fds", ()):
            os.close(fd)
        if seccomp_fd is not None:
            os.close(seccomp_fd)

    return {
        "exit_code": return_code,
        "output": output.decode("utf-8", errors="replace"),
        "truncated": truncated,
    }
