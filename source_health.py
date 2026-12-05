# source_health.py
"""In-memory health of the external data sources (ESPN, Lichess, database).

Collectors record the moment of their last success or failure; the GUI
renders the snapshot in the status line, so an empty table can be told
apart from a broken network. The store is deliberately process-local:
it must never add a database or filesystem dependency to collecting.
"""
import threading
from datetime import datetime, timezone

ESPN = "espn"
LI_CHESS = "lichess"
DATABASE = "db"

_LOCK = threading.Lock()
_EVENTS = {}


def record(source, ok, moment=None):
    """Remember the last success/failure moment for a source."""
    if not isinstance(source, str) or not source.strip():
        return
    if moment is None:
        moment = datetime.now(timezone.utc)
    elif moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    with _LOCK:
        _EVENTS[source.strip()] = {"ok": bool(ok), "at": moment}


def snapshot():
    """Copy of all recorded events, safe to read from any thread."""
    with _LOCK:
        return {
            source: dict(entry) for source, entry in _EVENTS.items()
        }


def reset():
    """Forget all events (used by tests and after a theme-independent
    re-import of the app state)."""
    with _LOCK:
        _EVENTS.clear()
