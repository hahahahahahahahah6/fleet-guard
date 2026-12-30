"""Configuration: defaults < ~/.fleet-guard/config.json < FLEET_GUARD_* env vars."""
from __future__ import annotations

import json
import os
from pathlib import Path

DEFAULTS = {
    # where ledger.jsonl / watch.json / config.json live
    "state_dir": "~/.fleet-guard",
    # max agent background processes machine-wide (default: half the CPU cores)
    "bg_quota": max(1, (os.cpu_count() or 2) // 2),
    # Stop hook warns when more than this many watched processes are still busy
    "busy_alert_threshold": 4,
    # watchdog: kill a watched process whose log went quiet for this long
    "stall_timeout_s": 600,
    "watch_interval_s": 30,
    # SIGTERM -> SIGKILL grace period when killing a process tree
    "kill_grace_s": 5,
    # agent scratch dirs to watch, e.g. ["~/.claude/scratch", "/tmp/agent-work"]
    "scratch_dirs": [],
    # alert when a scratch dir exceeds this size
    "disk_max_bytes": 10 * 1024**3,
    # alert when a scratch dir's filesystem has less free space than this
    "disk_min_free_bytes": 5 * 1024**3,
    # move an over-limit scratch dir aside instead of only alerting
    "disk_quarantine": False,
}

# env var -> (config key, parser)
_ENV_MAP = {
    "FLEET_GUARD_STATE_DIR": ("state_dir", str),
    "FLEET_GUARD_BG_QUOTA": ("bg_quota", int),
    "FLEET_GUARD_BUSY_ALERT": ("busy_alert_threshold", int),
    "FLEET_GUARD_STALL_TIMEOUT": ("stall_timeout_s", float),
    "FLEET_GUARD_WATCH_INTERVAL": ("watch_interval_s", float),
    "FLEET_GUARD_KILL_GRACE": ("kill_grace_s", float),
    "FLEET_GUARD_SCRATCH_DIRS": ("scratch_dirs", lambda v: [p for p in v.split(os.pathsep) if p]),
    "FLEET_GUARD_DISK_MAX_BYTES": ("disk_max_bytes", int),
    "FLEET_GUARD_DISK_MIN_FREE": ("disk_min_free_bytes", int),
    "FLEET_GUARD_DISK_QUARANTINE": ("disk_quarantine", lambda v: v.strip().lower() in ("1", "true", "yes")),
}

ENV_MARKER = "FLEET_GUARD_SESSION_ID"


def sanitize(cfg=None):
    cfg = cfg if isinstance(cfg, dict) else {}
    result = dict(DEFAULTS)
    for key, default in DEFAULTS.items():
        value = cfg.get(key, default)
        try:
            if key in ("bg_quota", "busy_alert_threshold", "disk_max_bytes", "disk_min_free_bytes"):
                if isinstance(value, bool) or isinstance(value, float) and not value.is_integer():
                    raise ValueError()
                value = int(value)
                if value < (1 if key == "bg_quota" else 0):
                    raise ValueError()
            elif key in ("stall_timeout_s", "watch_interval_s", "kill_grace_s"):
                import math
                if isinstance(value, bool):
                    raise ValueError()
                value = float(value)
                if not math.isfinite(value) or value < 0 or (value == 0 and key != "kill_grace_s"):
                    raise ValueError()
            elif key == "scratch_dirs":
                if isinstance(value, str):
                    value = [value]
                if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                    raise ValueError()
                value = list(value)
            elif key == "disk_quarantine":
                if isinstance(value, str):
                    v = value.strip().lower()
                    if v not in ("true", "false", "1", "0", "yes", "no"):
                        raise ValueError()
                    value = v in ("true", "1", "yes")
                elif isinstance(value, bool):
                    pass
                elif isinstance(value, int) and value in (0, 1):
                    value = bool(value)
                else:
                    raise ValueError()
            elif key == "state_dir":
                if not isinstance(value, str) or not value.strip():
                    raise ValueError()
            result[key] = value
        except (ValueError, TypeError, OverflowError):
            result[key] = default
    return result


def _load_file(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, UnicodeError):
        return {}


def load():
    location = os.environ.get("FLEET_GUARD_STATE_DIR") or DEFAULTS["state_dir"]
    path = Path(os.path.expandvars(os.path.expanduser(location)))
    cfg = dict(DEFAULTS)
    cfg.update(_load_file(path / "config.json"))
    for name, (key, _parser) in _ENV_MAP.items():
        if name in os.environ:
            raw = os.environ[name]
            cfg[key] = [p for p in raw.split(os.pathsep) if p] if key == "scratch_dirs" else raw
    return sanitize(cfg)


def state_dir(cfg=None):
    cfg = load() if cfg is None else sanitize(cfg)
    d = Path(os.path.expandvars(os.path.expanduser(cfg["state_dir"])))
    d.mkdir(parents=True, exist_ok=True)
    return d
