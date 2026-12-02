"""Last-call outcome per service ("is it actually usable?"), kept in the kv
table. Writes are cheap and failure-tolerant; reads never touch the network.
Never stores cookies, tokens or headers: only a code and a sanitised message."""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from . import db

OK_THROTTLE_S = 30.0
_last_ok_write: Dict[str, float] = {}
_SENSITIVE = re.compile(r"cookie|authorization|sapisid|x-goog|bearer|token", re.I)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _kv_set(key: str, value: str) -> None:
    try:
        conn = db.connect()
        try:
            db.kv_set(conn, key, value)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - health bookkeeping must never break a request
        pass


def _kv_get(key: str) -> Optional[str]:
    try:
        conn = db.connect()
        try:
            return db.kv_get(conn, key)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return None


def record_ok(service: str) -> None:
    """Remember a successful real call (at most one write per 30 s)."""
    mono = time.monotonic()
    prev = _last_ok_write.get(service)
    if prev is not None and mono - prev < OK_THROTTLE_S:
        return
    _last_ok_write[service] = mono
    _kv_set(f"{service}:last_ok_at", _now().isoformat())


def record_error(service: str, code: str, message: str) -> None:
    """Remember a failed real call. ``code``: blocked | auth | error | rate_limited."""
    _last_ok_write.pop(service, None)  # next success must be written at once
    msg = " ".join(str(message).split())
    if _SENSITIVE.search(msg):
        msg = "(message withheld)"
    _kv_set(f"{service}:last_error",
            json.dumps({"at": _now().isoformat(), "code": code, "message": msg[:300]}))


def _parse(ts: Any) -> Optional[datetime]:
    try:
        dt = datetime.fromisoformat(str(ts))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:  # noqa: BLE001
        return None


def read(service: str) -> tuple[Optional[str], Optional[dict]]:
    ok = _kv_get(f"{service}:last_ok_at")
    err = None
    raw = _kv_get(f"{service}:last_error")
    if raw:
        try:
            err = json.loads(raw)
            if not isinstance(err, dict):
                err = None
        except Exception:  # noqa: BLE001
            err = None
    return ok, err


def compute(service: str, connected: bool, blocked_state: Optional[str] = None,
            blocked_message: Optional[str] = None, name: str = "") -> dict:
    """Health fields for /api/status. ``blocked_state`` is the health value to use
    while a block/limit is active ("blocked" / "rate_limited") or None."""
    ok_at, err = read(service)
    base = {"last_ok_at": ok_at, "last_error": err}
    if not connected:
        return {**base, "health": "disconnected", "health_message": f"{name} is not connected."}
    if blocked_state:
        return {**base, "health": blocked_state,
                "health_message": blocked_message or f"{name} is temporarily unavailable."}
    ok_dt = _parse(ok_at) if ok_at else None
    err_dt = _parse(err.get("at")) if err else None
    if err_dt and (ok_dt is None or err_dt > ok_dt):
        text = err.get("message") or "the last request failed"
        if err.get("code") == "auth":
            return {**base, "health": "auth_error",
                    "health_message": f"{name} rejected the saved login. Reconnect it on the Connections page."}
        return {**base, "health": "error", "health_message": f"The last {name} request failed: {text}"}
    if ok_dt:
        return {**base, "health": "ok", "health_message": f"{name} is working."}
    return {**base, "health": "unknown",
            "health_message": f"{name} is connected but has not been used yet. Use Check now to test it."}
