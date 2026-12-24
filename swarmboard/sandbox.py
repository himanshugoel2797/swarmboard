"""Sandboxed workspace/shell tools for the built-in swarmboard agent loop (stdlib-only).

Honest isolation modes:
- ``bubblewrap`` (Linux + bwrap): root filesystem read-only, workspace bind-mounted rw, new pid/ipc/uts
  namespaces, network unshared by default (``--unshare-net``; no egress), capabilities dropped.
- ``unprivileged`` fallback (when bwrap is unavailable): unprivileged subprocess in the per-attempt
  workspace with scrubbed env allowlist, cwd containment, output caps, timeout/process-tree kill and
  POSIX rlimits where available. **This fallback is weaker isolation and is NOT egress-isolated** —
  the status reports ``strong_isolation=False``/``network_isolated=False`` honestly.

Workspace filesystem tools enforce path containment (absolute paths, ``..``, symlink escapes rejected)
and size limits; no host pip/apt installs are performed by these helpers.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any

DEFAULT_MAX_OUTPUT_BYTES = 64 * 1024
DEFAULT_MAX_FILE_BYTES = 2 * 1024 * 1024
DEFAULT_TIMEOUT_SECONDS = 60.0
DEFAULT_ENV_ALLOWLIST = (
    "PATH",
    "LANG",
    "LC_ALL",
    "PYTHONIOENCODING",
    "PYTHONUNBUFFERED",
    "SYSTEMROOT",
    "COMSPEC",
    "TEMP",
    "TMP",
    "TMPDIR",
)
DEFAULT_IGNORED_DIRS = {".git", ".hg", ".svn", "__pycache__", "node_modules", ".venv", "venv", ".tmp"}


class SandboxError(Exception):
    def __init__(self, message: str, *, code: str = "sandbox_error"):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class SandboxConfig:
    workspace_root: str | None = None
    mode: str = "auto"  # auto | bubblewrap | unprivileged
    network: str = "none"  # bubblewrap only: none (default, no egress) | host (explicit weaker policy)
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    default_timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    env_allowlist: tuple[str, ...] = DEFAULT_ENV_ALLOWLIST
    memory_mb: int | None = None
    cpu_seconds: int | None = None
    allow_weak_fallback: bool = False

    def __post_init__(self) -> None:
        if self.mode not in ("auto", "bubblewrap", "unprivileged"):
            raise ValueError("mode must be auto|bubblewrap|unprivileged")
        if self.network not in ("none", "host"):
            raise ValueError("network must be none|host")
        self.max_output_bytes = max(1024, int(self.max_output_bytes))
        self.max_file_bytes = max(1024, int(self.max_file_bytes))
        self.default_timeout_seconds = max(0.1, float(self.default_timeout_seconds))


def probe_bwrap(bwrap: str) -> str | None:
    """Actually run a minimal bubblewrap sandbox; return None if it works, else an error string."""
    try:
        proc = subprocess.run(
            [bwrap, "--ro-bind", "/", "/", "--unshare-net", "--die-with-parent", "true"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception as exc:  # noqa: BLE001
        return str(exc)[:300]
    if proc.returncode == 0:
        return None
    err = (proc.stderr or proc.stdout or f"bwrap exited {proc.returncode}").strip()
    return err[:300]


def detect_mode(config: SandboxConfig) -> tuple[str, str | None]:
    """Return (mode, bwrap_path). Auto mode probes bwrap for real and falls back honestly if it cannot run."""
    if config.mode == "unprivileged":
        return "unprivileged", None
    bwrap = shutil.which("bwrap") if sys.platform.startswith("linux") else None
    if config.mode == "bubblewrap":
        if not bwrap:
            raise SandboxError("bubblewrap requested but bwrap was not found on PATH", code="sandbox_unavailable")
        err = probe_bwrap(bwrap)
        if err:
            raise SandboxError(f"bubblewrap requested but probe failed: {err}", code="sandbox_unavailable")
        return "bubblewrap", bwrap
    if bwrap and probe_bwrap(bwrap) is None:
        return "bubblewrap", bwrap
    return "unprivileged", None


def sandbox_info(config: SandboxConfig | None = None) -> dict[str, Any]:
    cfg = config or SandboxConfig()
    mode, bwrap = detect_mode(cfg)
    if mode == "bubblewrap":
        return {
            "mode": "bubblewrap",
            "strong_isolation": True,
            "network_isolated": cfg.network == "none",
            "network_policy": cfg.network,
            "bwrap": bwrap,
            "notes": "rootfs read-only, workspace rw bind, namespaces, capabilities dropped; network unshared unless network=host",
        }
    notes = "FALLBACK weaker isolation: unprivileged process + env scrub + cwd containment + limits; NOT egress-isolated"
    if cfg.mode == "auto" and sys.platform.startswith("linux"):
        bwrap_bin = shutil.which("bwrap")
        if bwrap_bin:
            err = probe_bwrap(bwrap_bin)
            if err:
                notes += f" (bubblewrap probe failed: {err})"
    return {
        "mode": "unprivileged",
        "strong_isolation": False,
        "network_isolated": False,
        "network_policy": "host",
        "bwrap": None,
        "notes": notes,
    }


def _env_for_child(workspace: str, config: SandboxConfig, extra: dict[str, str] | None = None) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in config.env_allowlist:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    env["PYTHONUNBUFFERED"] = "1"
    env["HOME"] = workspace
    env["TMPDIR"] = workspace
    env["TEMP"] = workspace
    env["TMP"] = workspace
    if extra:
        for k, v in extra.items():
            if k and isinstance(v, str):
                env[str(k)] = v
    return env


def build_bwrap_argv(bwrap: str, command: str, workspace: str, config: SandboxConfig) -> list[str]:
    ws = os.path.realpath(workspace)
    argv = [
        bwrap,
        "--die-with-parent",
        "--new-session",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--cap-drop",
        "ALL",
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--tmpfs",
        "/tmp",
    ]
    bound = False
    if config.workspace_root:
        root = os.path.realpath(config.workspace_root)
        if root not in ("/", "/tmp", "/proc", "/dev") and (ws == root or ws.startswith(root + os.sep)):
            # Mask the data directory that contains the workspace root (e.g. /var/lib/swarmboard:
            # DB, artifact storage, tokens, sibling workspaces/attempts) so the sandbox only sees its workspace.
            parent = os.path.dirname(root)
            mask = parent if parent not in ("/", "", "/tmp", "/proc", "/dev") else root
            argv += ["--tmpfs", mask]
            rel_parent = os.path.relpath(os.path.dirname(ws), mask)
            if rel_parent not in (".", ""):
                cur = mask
                for part in rel_parent.split(os.sep):
                    cur = os.path.join(cur, part)
                    argv += ["--dir", cur]
            argv += ["--bind", ws, ws]
            bound = True
    if not bound:
        argv += ["--bind", ws, ws]
    if os.path.isdir("/etc/swarmboard"):
        argv += ["--tmpfs", "/etc/swarmboard"]
    argv += ["--chdir", ws]
    if config.network == "none":
        argv.append("--unshare-net")
    argv += ["--clearenv"]
    for key in config.env_allowlist:
        val = os.environ.get(key)
        if val is not None:
            argv += ["--setenv", key, val]
    argv += ["--setenv", "PYTHONUNBUFFERED", "1", "--setenv", "HOME", ws, "--setenv", "TMPDIR", ws, "--setenv", "TEMP", ws, "--setenv", "TMP", ws]
    argv += ["--", "/bin/sh", "-c", command]
    return argv


def _read_capped(stream: Any, cap: int, result: dict[str, Any], key: str, truncated_key: str) -> None:
    chunks: list[bytes] = []
    total = 0
    truncated = False
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8", errors="replace")
            take = b""
            if total < cap:
                take = chunk[: cap - total]
                chunks.append(take)
                total += len(take)
            if total >= cap and len(chunk) > len(take):
                truncated = True
    except Exception:
        pass
    result[key] = b"".join(chunks).decode("utf-8", errors="replace")
    result[truncated_key] = truncated


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, timeout=5)
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _preexec_limits(config: SandboxConfig, timeout: float):
    if os.name == "nt":
        return None

    def _fn() -> None:
        try:
            os.setsid()
        except Exception:
            pass
        try:
            import resource

            cpu = int(config.cpu_seconds or max(1, int(timeout + 2)))
            resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
            if config.memory_mb:
                mem = int(config.memory_mb) * 1024 * 1024
                resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
            fsize = int(config.max_file_bytes)
            resource.setrlimit(resource.RLIMIT_FSIZE, (fsize, fsize))
        except Exception:
            pass

    return _fn


def run_shell(
    command: str,
    workspace: str,
    *,
    timeout: float | None = None,
    config: SandboxConfig | None = None,
    env: dict[str, str] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Run a shell command in the sandboxed workspace; returns structured result."""
    cfg = config or SandboxConfig()
    ws = os.path.realpath(workspace)
    if not os.path.isdir(ws):
        raise SandboxError(f"workspace does not exist: {workspace}", code="workspace_missing")
    if cfg.workspace_root:
        root = os.path.realpath(cfg.workspace_root)
        try:
            if os.path.commonpath([root, ws]) != root:
                raise SandboxError("workspace is outside configured workspace_root", code="workspace_outside_root")
        except ValueError:
            raise SandboxError("workspace is outside configured workspace_root", code="workspace_outside_root")
    mode, bwrap = detect_mode(cfg)
    if mode != "bubblewrap" and cfg.mode == "auto" and not cfg.allow_weak_fallback:
        msg = (
            "sandbox_unavailable: bubblewrap strong isolation is not available; shell execution is disabled in auto mode. "
            "Install/enable bubblewrap, or explicitly set sandbox.mode=unprivileged or sandbox.allow_weak_fallback=true to accept weaker isolation."
        )
        return {
            "command": command,
            "mode": "unavailable",
            "isolation": "refused",
            "network_isolated": False,
            "exit_code": 126,
            "ok": False,
            "timed_out": False,
            "cancelled": False,
            "stdout": "",
            "stderr": msg,
            "stdout_truncated": False,
            "stderr_truncated": False,
            "duration_ms": 0.0,
            "error": msg,
        }
    timeout = cfg.default_timeout_seconds if timeout is None else max(0.1, float(timeout))
    child_env = _env_for_child(ws, cfg, env)
    if mode == "bubblewrap" and bwrap:
        argv: Any = build_bwrap_argv(bwrap, command, ws, cfg)
        use_shell = False
    else:
        argv = command
        use_shell = True
    popen_kwargs: dict[str, Any] = {
        "cwd": ws,
        "env": child_env,
        "shell": use_shell,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["preexec_fn"] = _preexec_limits(cfg, timeout)
    start = time.monotonic()
    proc = subprocess.Popen(argv, **popen_kwargs)
    result: dict[str, Any] = {}
    t_out = threading.Thread(target=_read_capped, args=(proc.stdout, cfg.max_output_bytes, result, "stdout", "stdout_truncated"), daemon=True)
    t_err = threading.Thread(target=_read_capped, args=(proc.stderr, cfg.max_output_bytes, result, "stderr", "stderr_truncated"), daemon=True)
    t_out.start()
    t_err.start()
    timed_out = False
    cancelled = False
    deadline = start + timeout
    while proc.poll() is None:
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            _kill_tree(proc)
            break
        if time.monotonic() >= deadline:
            timed_out = True
            _kill_tree(proc)
            break
        time.sleep(0.02)
    try:
        proc.wait(timeout=5)
    except Exception:
        _kill_tree(proc)
    t_out.join(timeout=2)
    t_err.join(timeout=2)
    try:
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()
    except Exception:
        pass
    exit_code = proc.returncode if proc.returncode is not None else -9
    if timed_out:
        exit_code = 124
    elif cancelled:
        exit_code = 130
    return {
        "command": command,
        "mode": mode,
        "isolation": "strong" if mode == "bubblewrap" else "weak_fallback",
        "network_isolated": bool(mode == "bubblewrap" and cfg.network == "none"),
        "exit_code": int(exit_code),
        "ok": bool(exit_code == 0 and not timed_out and not cancelled),
        "timed_out": timed_out,
        "cancelled": cancelled,
        "stdout": result.get("stdout", ""),
        "stderr": result.get("stderr", ""),
        "stdout_truncated": bool(result.get("stdout_truncated", False)),
        "stderr_truncated": bool(result.get("stderr_truncated", False)),
        "duration_ms": round((time.monotonic() - start) * 1000.0, 3),
    }


class WorkspaceTools:
    """Path-contained workspace filesystem tools for the agent loop."""

    def __init__(self, workspace: str, *, max_file_bytes: int = DEFAULT_MAX_FILE_BYTES, max_results: int = 200):
        self.workspace = os.path.realpath(workspace)
        self.max_file_bytes = max(1024, int(max_file_bytes))
        self.max_results = max(1, int(max_results))

    def resolve(self, rel_path: str, *, allow_missing: bool = False) -> str:
        if not isinstance(rel_path, str) or not rel_path.strip():
            raise SandboxError("path is required", code="invalid_path")
        if os.path.isabs(rel_path) or re.match(r"^[A-Za-z]:[\\/]", rel_path):
            raise SandboxError(f"absolute path not allowed: {rel_path}", code="path_escape")
        if "\x00" in rel_path:
            raise SandboxError("NUL in path", code="invalid_path")
        candidate = os.path.realpath(os.path.join(self.workspace, rel_path))
        try:
            if os.path.commonpath([self.workspace, candidate]) != self.workspace:
                raise SandboxError(f"path escapes workspace: {rel_path}", code="path_escape")
        except ValueError:
            raise SandboxError(f"path escapes workspace: {rel_path}", code="path_escape")
        if not allow_missing and not os.path.exists(candidate):
            raise SandboxError(f"path not found: {rel_path}", code="not_found")
        # If target exists as symlink, realpath already resolved; ensure still contained (checked above).
        return candidate

    def list_files(self, rel_path: str = ".", *, max_entries: int | None = None) -> list[dict[str, Any]]:
        base = self.resolve(rel_path)
        if not os.path.isdir(base):
            raise SandboxError(f"not a directory: {rel_path}", code="not_directory")
        cap = self.max_results if max_entries is None else max(1, int(max_entries))
        out: list[dict[str, Any]] = []
        for root, dirs, files in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in DEFAULT_IGNORED_DIRS)
            for name in sorted(files):
                full = os.path.join(root, name)
                rel = os.path.relpath(full, self.workspace).replace(os.sep, "/")
                try:
                    size = os.path.getsize(full)
                except OSError:
                    size = 0
                out.append({"path": rel, "type": "file", "size": size})
                if len(out) >= cap:
                    return out
            for name in dirs:
                full = os.path.join(root, name)
                rel = os.path.relpath(full, self.workspace).replace(os.sep, "/")
                out.append({"path": rel + "/", "type": "dir"})
                if len(out) >= cap:
                    return out
        return out

    def read_file(self, rel_path: str, *, max_bytes: int | None = None) -> str:
        full = self.resolve(rel_path)
        if not os.path.isfile(full):
            raise SandboxError(f"not a file: {rel_path}", code="not_file")
        cap = self.max_file_bytes if max_bytes is None else max(1, int(max_bytes))
        size = os.path.getsize(full)
        if size > self.max_file_bytes:
            raise SandboxError(f"file too large ({size} bytes > {self.max_file_bytes})", code="file_too_large")
        with open(full, "rb") as fh:
            data = fh.read(cap)
        return data.decode("utf-8", errors="replace")

    def write_file(self, rel_path: str, content: str) -> dict[str, Any]:
        if not isinstance(content, str):
            raise SandboxError("content must be a string", code="invalid_content")
        data = content.encode("utf-8")
        if len(data) > self.max_file_bytes:
            raise SandboxError(f"content too large ({len(data)} bytes > {self.max_file_bytes})", code="file_too_large")
        full = self.resolve(rel_path, allow_missing=True)
        parent = os.path.dirname(full)
        # ensure parent doesn't escape through a symlink
        parent_real = os.path.realpath(parent)
        try:
            if os.path.commonpath([self.workspace, parent_real]) != self.workspace:
                raise SandboxError(f"path escapes workspace: {rel_path}", code="path_escape")
        except ValueError:
            raise SandboxError(f"path escapes workspace: {rel_path}", code="path_escape")
        os.makedirs(parent_real, exist_ok=True)
        with open(full, "wb") as fh:
            fh.write(data)
        return {"path": os.path.relpath(full, self.workspace).replace(os.sep, "/"), "bytes": len(data)}

    def edit_file(self, rel_path: str, old: str, new: str, *, count: int = 1) -> dict[str, Any]:
        if not isinstance(old, str) or old == "":
            raise SandboxError("old string must be non-empty", code="invalid_edit")
        if not isinstance(new, str):
            raise SandboxError("new string must be a string", code="invalid_edit")
        text = self.read_file(rel_path)
        occurrences = text.count(old)
        if occurrences == 0:
            raise SandboxError("old string not found", code="edit_not_found")
        if count == 0:
            updated = text.replace(old, new)
            replaced = occurrences
        else:
            updated = text.replace(old, new, int(count))
            replaced = min(occurrences, int(count))
        self.write_file(rel_path, updated)
        return {"path": rel_path, "replaced": replaced, "occurrences": occurrences}

    def search_files(self, pattern: str, rel_path: str = ".", *, max_results: int | None = None) -> list[dict[str, Any]]:
        try:
            rx = re.compile(pattern)
        except re.error as exc:
            raise SandboxError(f"invalid regex: {exc}", code="invalid_pattern")
        base = self.resolve(rel_path)
        cap = self.max_results if max_results is None else max(1, int(max_results))
        results: list[dict[str, Any]] = []
        files: list[str] = []
        if os.path.isfile(base):
            files = [base]
        else:
            for root, dirs, names in os.walk(base):
                dirs[:] = sorted(d for d in dirs if d not in DEFAULT_IGNORED_DIRS)
                for name in sorted(names):
                    files.append(os.path.join(root, name))
        for full in files:
            try:
                if os.path.getsize(full) > self.max_file_bytes:
                    continue
                with open(full, "rb") as fh:
                    raw = fh.read()
                if b"\x00" in raw[:4096]:
                    continue
                text = raw.decode("utf-8", errors="replace")
            except OSError:
                continue
            rel = os.path.relpath(full, self.workspace).replace(os.sep, "/")
            for lineno, line in enumerate(text.splitlines(), start=1):
                if rx.search(line):
                    results.append({"path": rel, "line": lineno, "text": line[:500]})
                    if len(results) >= cap:
                        return results
        return results
