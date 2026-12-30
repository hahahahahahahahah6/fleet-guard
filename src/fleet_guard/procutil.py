"""Process inspection and tree-kill utilities. Stdlib only.

Linux uses /proc directly (fast, no subprocess). Other platforms fall back to
`ps`. Environment-marker reads only work on Linux; elsewhere they return None
and attribution-based features degrade gracefully (fail-open).
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

_IS_LINUX = sys.platform.startswith("linux")


def _iter_proc_linux() -> list[dict]:
    procs = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            with open(f"/proc/{pid}/stat", "rb") as fh:
                stat = fh.read()
            # comm is parenthesised and may contain spaces/parens: split at last ')'
            rparen = stat.rfind(b")")
            parts = stat[rparen + 2:].split()
            ppid = int(parts[1])
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                cmdline = fh.read().replace(b"\0", b" ").decode(errors="replace").strip()
            procs.append({"pid": pid, "ppid": ppid, "cmdline": cmdline})
        except (OSError, ValueError, IndexError):
            continue  # process vanished mid-scan
    return procs


def _iter_proc_ps() -> list[dict]:
    try:
        out = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,command="],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    procs = []
    for line in out.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 2:
            continue
        try:
            procs.append({
                "pid": int(parts[0]),
                "ppid": int(parts[1]),
                "cmdline": parts[2] if len(parts) > 2 else "",
            })
        except ValueError:
            continue
    return procs


def iter_processes() -> list[dict]:
    """Return [{pid, ppid, cmdline}] for visible processes."""
    if _IS_LINUX:
        try:
            return _iter_proc_linux()
        except OSError:
            pass
    return _iter_proc_ps()


def children_map(procs: list[dict] | None = None) -> dict[int, list[int]]:
    cmap: dict[int, list[int]] = {}
    for p in (iter_processes() if procs is None else procs):
        cmap.setdefault(p["ppid"], []).append(p["pid"])
    return cmap


def subtree_pids(root: int, cmap: dict[int, list[int]] | None = None) -> list[int]:
    """root + all descendants, children before parents (safe kill order)."""
    cmap = cmap if cmap is not None else children_map()
    ordered = []
    stack = [root]
    seen = set()
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        ordered.append(pid)
        stack.extend(cmap.get(pid, []))
    return list(reversed(ordered))


def _stat(pid):
    if not _IS_LINUX:
        return None
    try:
        with open(f"/proc/{pid}/stat", "rb") as fh:
            raw = fh.read()
        end = raw.rfind(b")")
        if end < 0:
            return None
        return raw[end + 2:].split()
    except OSError:
        return None


def process_start_time(pid):
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        return int(_stat(pid)[19])
    except (TypeError, IndexError, ValueError):
        return None


def ancestor_pids():
    parents = {p["pid"]: p["ppid"] for p in iter_processes()}
    result = set()
    pid = os.getpid()
    while pid in parents:
        pid = parents[pid]
        if pid <= 0 or pid in result or pid == os.getpid():
            break
        result.add(pid)
    return result


def is_alive(pid: int) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    stat = _stat(pid)
    if stat and stat[0] in (b"Z", b"X", b"x"):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False
    return True


def read_environ(pid: int) -> dict[str, str] | None:
    """Process environment as a dict. Linux-only; None elsewhere/unreadable."""
    if not _IS_LINUX:
        return None
    try:
        with open(f"/proc/{pid}/environ", "rb") as fh:
            raw = fh.read()
    except OSError:
        return None
    env: dict[str, str] = {}
    for item in raw.split(b"\0"):
        if b"=" in item:
            k, v = item.split(b"=", 1)
            env[k.decode(errors="replace")] = v.decode(errors="replace")
    return env


def procs_with_env(key: str, value: str | None = None) -> list[dict]:
    """Processes carrying an environment marker (excludes this process)."""
    me = os.getpid()
    hits = []
    for p in iter_processes():
        if p["pid"] == me:
            continue
        env = read_environ(p["pid"])
        if not env or key not in env:
            continue
        if value is not None and env[key] != value:
            continue
        hits.append(p)
    return hits


def kill_tree(root: int, grace_s: float = 5.0, expected_start_time=None) -> dict:
    import math
    protected = ancestor_pids() | {os.getpid(), 0, 1}
    reason = None
    if not isinstance(root, int) or isinstance(root, bool) or root <= 1 or root in protected:
        reason = "invalid or protected root"
    elif expected_start_time is not None and process_start_time(root) != expected_start_time:
        reason = "process start time differs"
    if reason:
        return {"signalled": [], "sigkilled": [], "refused": reason}
    try:
        if isinstance(grace_s, bool):
            raise ValueError()
        grace_s = float(grace_s)
        if not math.isfinite(grace_s) or grace_s < 0:
            raise ValueError()
    except (TypeError, ValueError, OverflowError):
        grace_s = 5.0
    targets = [p for p in subtree_pids(root) if isinstance(p, int) and p > 1 and p not in protected and is_alive(p)]
    signalled = []
    for pid in targets:
        try:
            os.kill(pid, signal.SIGTERM)
            signalled.append(pid)
        except (OSError, OverflowError):
            pass
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline and any(is_alive(p) for p in signalled):
        time.sleep(min(0.05, max(0, deadline - time.monotonic())))
    killed = []
    for pid in signalled:
        if is_alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
                killed.append(pid)
            except OSError:
                pass
    return {"signalled": signalled, "sigkilled": killed}
