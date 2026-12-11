# source_health.py
"""In-memory health of the external data sources (ESPN, Tennis
Explorer, Sofascore, database).

Collectors record the outcome of their last attempt plus diagnostic
counters; the GUI renders the snapshot in the status line and in a
details panel, so an empty section can be told apart from a broken
network. The store is deliberately process-local: it must never add a
database or filesystem dependency to collecting.

Правило честности: статус «Доступен» ставится только на реальный
успешный ответ источника. HTTP-ошибка, пустое расписание или сбой
парсинга записываются как есть — с кодом ответа и текстом ошибки.
"""
import threading
from datetime import datetime, timezone

ESPN = "espn"
ESPN_TENNIS = "espn-tennis"
TENNIS_EXPLORER = "tennisexplorer"
SOFASCORE = "sofascore"
BETEXPLORER = "betexplorer"
UFC_ODDS = "ufc-odds"
DATABASE = "db"

# Порядок отображения в GUI: имя для пользователя → ключ хранилища.
SOURCE_TITLES = (
    ("ESPN", ESPN),
    ("ESPN Теннис", ESPN_TENNIS),
    ("Tennis Explorer", TENNIS_EXPLORER),
    ("Sofascore", SOFASCORE),
    ("BetExplorer (резерв)", BETEXPLORER),
    ("UFC коэффициенты", UFC_ODDS),
    ("БД", DATABASE),
)

_LOCK = threading.Lock()
_EVENTS = {}


def record(
    source,
    ok,
    moment=None,
    http_status=None,
    events_fetched=None,
    matches_saved=None,
    lines_fetched=None,
    note=None,
):
    """Записать исход последней попытки источника.

    ok            — источник реально ответил успехом (не «пусто»);
    moment        — момент попытки (по умолчанию сейчас);
    http_status   — HTTP-код последнего ответа (если был);
    events_fetched / matches_saved / lines_fetched — счётчики последней
                    попытки (None — не меняет накопленный итог);
    note          — человекочитаемое пояснение («ожидается публикация
                    коэффициентов», «расписание пусто» и т.п.).
    """
    if not isinstance(source, str) or not source.strip():
        return
    if moment is None:
        moment = datetime.now(timezone.utc)
    elif moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    with _LOCK:
        entry = _EVENTS.setdefault(
            source.strip(),
            {
                "ok": False,
                "http_status": None,
                "last_success": None,
                "last_attempt": None,
                "events_fetched": 0,
                "matches_saved": 0,
                "lines_fetched": 0,
                "note": None,
            },
        )
        entry["ok"] = bool(ok)
        entry["last_attempt"] = moment
        if ok:
            entry["last_success"] = moment
        if http_status is not None:
            entry["http_status"] = http_status
        for key, value in (
            ("events_fetched", events_fetched),
            ("matches_saved", matches_saved),
            ("lines_fetched", lines_fetched),
        ):
            if value is not None:
                entry[key] = entry.get(key, 0) + int(value)
        entry["note"] = note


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
