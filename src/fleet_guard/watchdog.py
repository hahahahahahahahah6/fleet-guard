"""Stall watchdog: log-quiet watched processes get snapshotted, then killed.

Register long-running agent processes with `fleet-guard watch add --pid … --log …`.
The daemon (or a cron tick of `watchdog-once`) checks each entry: if the
process is alive but its log file has not grown/changed for longer than the
stall timeout, capture a diagnostic snapshot and kill the whole process tree.
"""
from __future__ import annotations

import json
import math
import tempfile
import contextlib
import fcntl
import os
import sys
import time

from . import config, diagnostics, ledger, procutil

WATCH_FILE = "watch.json"
DUMP_DIR = "dumps"


def _watch_path(cfg: dict) -> "Path":
    from pathlib import Path
    return config.state_dir(cfg) / WATCH_FILE


def _load_watch(cfg: dict) -> dict:
    try:
        from pathlib import Path  # noqa: F401  (kept local for clarity)
        data = json.loads(_watch_path(cfg).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}  # fail-open: corrupt state never blocks the watchdog


def _save_watch(entries: dict, cfg: dict) -> None:
    p = _watch_path(cfg)
    fd, tmp = tempfile.mkstemp(prefix=".watch-", dir=p.parent)
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(entries, fh, indent=2)
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


@contextlib.contextmanager
def _locked(cfg):
    lock_path = _watch_path(cfg).with_suffix(".lock")
    with open(lock_path, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _positive(value):
    try:
        return not isinstance(value, bool) and math.isfinite(float(value)) and float(value) > 0
    except (ValueError, TypeError, OverflowError):
        return False


def _valid(entry, key):
    if not isinstance(entry, dict):
        return False
    pid = entry.get("pid")
    added = entry.get("added")
    return (isinstance(pid, int) and not isinstance(pid, bool) and pid > 1 and str(pid) == str(key)
            and isinstance(entry.get("log"), str) and bool(entry["log"])
            and isinstance(added, (int, float)) and not isinstance(added, bool) and math.isfinite(added))


def add(pid: int, log: str, timeout_s: float | None = None,
        session_id: str | None = None, label: str = "", cfg: dict | None = None) -> dict:
    cfg = config.sanitize(config.load() if cfg is None else cfg)
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1 or pid == os.getpid() or pid in procutil.ancestor_pids() or not procutil.is_alive(pid):
        raise ValueError("pid must identify a live, unprotected process")
    if timeout_s is not None and not _positive(timeout_s):
        raise ValueError("timeout must be finite and greater than zero")
    if not isinstance(log, str) or not log:
        raise ValueError("log must be a non-empty path")
    log = os.path.abspath(os.path.expanduser(log))
    session_id = str(session_id) if session_id is not None else None
    label = str(label) if label is not None else ""
    entry = {
        "pid": pid,
        "log": log,
        "added": time.time(),
        "timeout": timeout_s if timeout_s is not None else float(cfg["stall_timeout_s"]),
        "session_id": session_id,
        "label": label,
        "start_time": procutil.process_start_time(pid),
        "cmdline": next((p.get("cmdline", "") for p in procutil.iter_processes() if p["pid"] == pid), ""),
    }
    with _locked(cfg):
        entries = _load_watch(cfg)
        entries[str(pid)] = entry
        _save_watch(entries, cfg)
    ledger.append("watch.add", session_id, {"pid": pid, "log": log,
                                            "timeout_s": entry["timeout"]}, cfg)
    return entry


def remove(pid: int, cfg: dict | None = None) -> bool:
    cfg = config.sanitize(config.load() if cfg is None else cfg)
    with _locked(cfg):
        entries = _load_watch(cfg)
        if str(pid) in entries:
            del entries[str(pid)]
            _save_watch(entries, cfg)
            return True
    return False


def list_entries(cfg: dict | None = None) -> list[dict]:
    cfg = config.sanitize(config.load() if cfg is None else cfg)
    return sorted((v for k, v in _load_watch(cfg).items() if _valid(v, k)), key=lambda e: e["pid"])


def live_watched(cfg: dict | None = None) -> list[dict]:
    """Watched entries whose process is still alive (for the Stop hook)."""
    cfg = config.sanitize(config.load() if cfg is None else cfg)
    return [e for e in list_entries(cfg) if procutil.is_alive(e["pid"]) and
            (e.get("start_time") is None or procutil.process_start_time(e["pid"]) == e["start_time"])]


def _log_mtime(entry: dict) -> float:
    try:
        return os.path.getmtime(entry["log"])
    except OSError:
        return float(entry.get("added", 0))  # no log yet: grace from add time


def check_once(cfg: dict | None = None, now: float | None = None) -> list[dict]:
    """One watchdog pass. Returns the list of actions taken (for tests/CLI)."""
    cfg = config.sanitize(config.load() if cfg is None else cfg)
    now = time.time() if now is None else now
    entries = _load_watch(cfg)
    actions: list[dict] = []
    removed = {}
    for key, entry in list(entries.items()):
        if not _valid(entry, key):
            removed[key] = entry
            actions.append({"action": "deregister-invalid", "key": key})
            continue
        pid = entry["pid"]
        if not procutil.is_alive(pid):
            removed[key] = entry
            ledger.append("watch.exit", entry.get("session_id"),
                          {"pid": pid, "label": entry.get("label", "")}, cfg)
            actions.append({"action": "deregister-exited", "pid": pid})
            continue
        start = entry.get("start_time")
        if start is not None and procutil.process_start_time(pid) != start:
            removed[key] = entry
            ledger.append("watch.pid-reused", entry.get("session_id"), {"pid": pid}, cfg)
            actions.append({"action": "deregister-pid-reused", "pid": pid})
            continue
        idle_s = now - _log_mtime(entry)
        timeout = float(entry["timeout"]) if _positive(entry.get("timeout")) else cfg["stall_timeout_s"]
        if idle_s > timeout:
            dump_dir = config.state_dir(cfg) / DUMP_DIR
            dump = diagnostics.snapshot(pid, dump_dir)
            result = procutil.kill_tree(pid, cfg["kill_grace_s"], expected_start_time=start)
            removed[key] = entry
            if result.get("refused"):
                ledger.append("watch.pid-reused", entry.get("session_id"), {"pid": pid, "reason": result["refused"]}, cfg)
                actions.append({"action": "deregister-pid-reused", "pid": pid})
                continue
            ledger.append("watchdog.stall-kill", entry.get("session_id"), {
                "pid": pid, "label": entry.get("label", ""),
                "idle_s": round(idle_s, 1), "timeout_s": timeout,
                "dump": str(dump) if dump else None,
                "sigkilled": result["sigkilled"],
            }, cfg)
            actions.append({"action": "stall-kill", "pid": pid,
                            "idle_s": round(idle_s, 1),
                            "dump": str(dump) if dump else None})
    if removed:
        with _locked(cfg):
            current = _load_watch(cfg)
            for key, value in removed.items():
                if key in current and current[key] == value:
                    del current[key]
            _save_watch(current, cfg)
    return actions


def daemon(interval_s: float | None = None, cfg: dict | None = None) -> int:
    cfg = config.sanitize(config.load() if cfg is None else cfg)
    interval = interval_s if interval_s is not None else float(cfg["watch_interval_s"])
    if not _positive(interval):
        raise ValueError("interval must be finite and greater than zero")
    interval = float(interval)
    print(f"fleet-guard watchdog running (interval {interval}s). Ctrl-C to stop.",
          file=sys.stderr)
    try:
        while True:
            try:
                for action in check_once(cfg):
                    print(f"fleet-guard watchdog: {action}", file=sys.stderr)
            except Exception as exc:
                print(f"fleet-guard watchdog pass failed: {exc}", file=sys.stderr)
            time.sleep(interval)
    except KeyboardInterrupt:
        print("fleet-guard watchdog stopped.", file=sys.stderr)
        return 0
