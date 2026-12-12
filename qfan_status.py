"""Shared state for the running qfan (auto grab) process.

The qfan job and the Flask server run in the same container and share
``DATA_DIR``.  ``run_qfan`` writes this file once every user account has been
bound, and removes it when the run finishes.  The server reads it to refuse
operations that would rebind an account (and therefore kick the qfan session).
"""

from __future__ import annotations

import json
import os
import time

from config_utils import QFAN_RUNNING_FILE

# Safety net: a status file older than this is ignored even if its pid happens
# to be reused after a container restart.
MAX_RUN_SECONDS = 6 * 60 * 60


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _read_raw():
    try:
        with open(QFAN_RUNNING_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def mark_running(user_nos, pid=None):
    """Record that qfan is running for ``user_nos`` (atomically)."""
    state = {
        "pid": int(pid if pid is not None else os.getpid()),
        "started_at": int(time.time()),
        "users": sorted({str(u) for u in user_nos if u}),
    }
    QFAN_RUNNING_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = QFAN_RUNNING_FILE.with_name(QFAN_RUNNING_FILE.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, QFAN_RUNNING_FILE)
    return state


def clear_running(pid=None):
    """Remove the status file, but only if it belongs to ``pid``."""
    pid = int(pid if pid is not None else os.getpid())
    state = _read_raw()
    if state is not None and state.get("pid") != pid:
        return
    try:
        QFAN_RUNNING_FILE.unlink()
    except FileNotFoundError:
        pass


def get_running_state():
    """Return the active state as ``{"pid", "started_at", "users": set}``.

    Returns ``None`` when no run is active.  A stale file (dead pid or too old)
    is treated as inactive so a crashed run can never lock users out forever.
    """
    state = _read_raw()
    if state is None:
        return None

    pid = state.get("pid")
    if not isinstance(pid, int) or not _pid_alive(pid):
        return None

    try:
        started = float(state.get("started_at") or 0)
    except (TypeError, ValueError):
        started = 0
    if started and time.time() - started > MAX_RUN_SECONDS:
        return None

    users = state.get("users") or []
    if not isinstance(users, list):
        users = []
    state["users"] = {str(u) for u in users if u}
    return state


def is_running():
    return get_running_state() is not None


def is_bound(user_no):
    """True when ``user_no`` is currently bound by a running qfan process."""
    if not user_no:
        return False
    state = get_running_state()
    return bool(state and str(user_no) in state["users"])
