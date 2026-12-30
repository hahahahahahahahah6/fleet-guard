"""Append-only JSONL ledger. Every guard action lands here.

One JSON object per line, fsync'ed on write. The ledger is append-only by
convention: fleet-guard itself never rewrites or truncates it.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from . import config


def path(cfg: dict | None = None) -> Path:
    return config.state_dir(cfg) / "ledger.jsonl"


def append(event: str, session_id: str | None = None, details: dict | None = None,
           cfg: dict | None = None) -> dict:
    if session_id is not None and not isinstance(session_id, str):
        try:
            session_id = str(session_id)
        except Exception:
            session_id = None
    if not isinstance(details, dict):
        try:
            details = {"value": str(details)} if details is not None else {}
        except Exception:
            details = {}
    record = {"ts": datetime.now(timezone.utc).isoformat(), "event": event,
              "session_id": session_id, "details": details}
    payload = (json.dumps(record, default=str) + "\n").encode("utf-8")
    fd = os.open(path(cfg), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        if os.write(fd, payload) != len(payload):
            raise OSError("short ledger write")
        os.fsync(fd)
    finally:
        os.close(fd)
    return record


def tail(n: int = 20, cfg: dict | None = None) -> list[dict]:
    if n <= 0:
        return []
    try:
        lines = path(cfg).read_bytes().splitlines()
    except OSError:
        return []
    records = []
    for line in lines:
        try:
            record = json.loads(line.decode("utf-8-sig"))
            if isinstance(record, dict):
                records.append(record)
        except (ValueError, UnicodeError):
            continue
    return records[-n:]
