"""Disk guard: alert (and optionally quarantine) runaway agent scratch dirs."""
from __future__ import annotations

import os
import shutil
import sys
import time

from . import config, ledger


def du_bytes(path: str) -> int:
    import stat
    total = 0
    seen = set()
    for root, dirs, files in os.walk(path, followlinks=False, onerror=lambda *a: None):
        for name in dirs + files:
            try:
                st = os.lstat(os.path.join(root, name))
                if stat.S_ISLNK(st.st_mode):
                    total += st.st_size
                elif stat.S_ISREG(st.st_mode):
                    identity = (st.st_dev, st.st_ino)
                    if st.st_nlink > 1 and identity in seen:
                        continue
                    seen.add(identity)
                    total += st.st_size
            except OSError:
                continue
    return total


def _quarantine(path, cfg):
    from pathlib import Path
    import uuid
    target = Path(path).resolve()
    home = Path.home().resolve()
    state = config.state_dir(cfg).resolve()
    if target == Path(target.anchor) or target == home or target == state or target in home.parents or target in state.parents:
        raise ValueError("refusing to quarantine protected directory or its ancestor")
    dest = str(target) + ".quarantined-" + str(int(time.time())) + "-" + uuid.uuid4().hex
    shutil.move(str(target), dest)
    return dest


def _fmt(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


def check(cfg: dict | None = None) -> list[dict]:
    """Check scratch dirs. Returns alert dicts; alerts also go to the ledger."""
    cfg = config.sanitize(config.load() if cfg is None else cfg)
    alerts: list[dict] = []
    max_bytes = int(cfg["disk_max_bytes"])
    min_free = int(cfg["disk_min_free_bytes"])
    for raw in cfg["scratch_dirs"]:
        path = os.path.expandvars(os.path.expanduser(str(raw)))
        if not os.path.isdir(path):
            continue
        usage = du_bytes(path)
        try:
            free = shutil.disk_usage(path).free
        except OSError:
            free = None
        alert: dict | None = None
        if usage > max_bytes:
            alert = {"dir": path, "kind": "over-limit",
                     "usage_bytes": usage, "limit_bytes": max_bytes}
            if cfg["disk_quarantine"]:
                try:
                    alert["quarantined_to"] = _quarantine(path, cfg)
                except (OSError, ValueError) as exc:
                    alert["quarantine_error"] = str(exc)
        if free is not None and free < min_free:
            if alert:
                alerts.append(alert)
                ledger.append("disk.alert", None, alert, cfg)
            alert = {"dir": path, "kind": "low-free",
                     "free_bytes": free, "min_free_bytes": min_free}
        if alert:
            alerts.append(alert)
            ledger.append("disk.alert", None, alert, cfg)
            print(f"fleet-guard disk alert: {path} {_fmt(usage)} "
                  f"({alert['kind']})", file=sys.stderr)
    return alerts
