# database.py
"""SQLite storage for Betting Advisor.

The database is a single file under the per-OS application data
directory (see config.get_app_data_dir), so the application runs on any
clean Windows, macOS or Linux machine without installing a database
server. Connections use WAL journaling and a busy timeout, so GUI
worker threads can read while a refresh writes. Timestamps are
stored as UTC ISO strings and converted back to aware datetimes on
read, which keeps the previous PostgreSQL (TIMESTAMPTZ) semantics.
"""
import atexit
from datetime import date, datetime, time as datetime_time, timedelta, timezone
from functools import lru_cache
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import statistics
import unicodedata

from config import SEASON_START_MONTH, get_app_data_dir


logger = logging.getLogger(__name__)

_SCHEMA_VERSION = 13

# v8: market-aware ensemble columns of predictions_history. Applied with a
# guarded ALTER TABLE so existing v7 databases keep their rows intact.
_V8_PREDICTION_COLUMNS = (
    ("raw_model_prob", "REAL"),
    ("market_prob", "REAL"),
    ("closing_odds", "REAL"),
    ("model_version", "TEXT"),
)

# v9: chess (Lichess) collection was removed in v5.7.0. No columns change;
# historical rows with sport = 'chess' stay in the database but are
# excluded from accuracy reports and ensemble training by query filters.

# v11: strict admission audit trail of predictions_history. Every analyzed
# top signal is stored with its admission outcome, not only accepted bets:
# calibration and degradation monitoring need the rejected candidates too.
# All columns are nullable — old rows keep their values untouched.
_V11_PREDICTION_COLUMNS = (
    ("advice_status", "TEXT"),
    ("rejection_reasons", "TEXT"),
    ("uncertainty_pp", "REAL"),
    ("confidence_level", "TEXT"),
    ("uncertainty", "TEXT"),
    ("stake_fraction", "REAL"),
)

# v13: opening_odds — первый зафиксированный коэффициент события.
# Заполняется при самой первой вставке строки и больше никогда не
# перезаписывается: движение линии считается от него.
_V13_ODDS_COLUMNS = (
    ("opening_odds", "REAL"),
)

_MEMORY_CONNECTION = None
_DB_INITIALIZED = False

# Team spellings that must resolve to the same club when settling
# predictions against stored results.
_TEAM_ALIASES = {
    "man utd": "manchester united",
    "man united": "manchester united",
    "manchester utd": "manchester united",
    "spurs": "tottenham hotspur",
    "tottenham": "tottenham hotspur",
    "wolves": "wolverhampton wanderers",
    "wolverhampton": "wolverhampton wanderers",
}


# ---------------------------------------------------------------------------
# Datetime plumbing: aware UTC datetimes <-> ISO text in the file.
# ---------------------------------------------------------------------------

def _utc_datetime(value):
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, date):
        return datetime.combine(value, datetime_time.min, tzinfo=timezone.utc)
    raise TypeError("Database timestamps must be dates or datetimes.")


def _adapt_datetime(value):
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc)
    return value.strftime("%Y-%m-%d %H:%M:%S.%f")


def _adapt_date(value):
    return value.isoformat()


def _convert_timestamp(raw):
    text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
    text = text.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    normalized = text.replace("T", " ")
    try:
        value = datetime.fromisoformat(normalized)
    except ValueError:
        value = datetime.strptime(normalized.split(".")[0], "%Y-%m-%d %H:%M:%S")
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _convert_date(raw):
    text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
    return date.fromisoformat(text.strip()[:10])


sqlite3.register_adapter(datetime, _adapt_datetime)
sqlite3.register_adapter(date, _adapt_date)
sqlite3.register_converter("TIMESTAMP", _convert_timestamp)
sqlite3.register_converter("DATE", _convert_date)


class _CursorContext:
    """sqlite3 cursor with psycopg-style context manager support."""

    def __init__(self, cursor):
        self._cursor = cursor

    def __enter__(self):
        return self._cursor

    def __exit__(self, *args):
        return False

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class _Connection:
    """sqlite3 connection whose cursor() supports `with conn.cursor() as cur`."""

    def __init__(self, connection):
        self._connection = connection

    def __getattr__(self, name):
        return getattr(self._connection, name)

    def cursor(self, *args, **kwargs):
        return _CursorContext(self._connection.cursor(*args, **kwargs))


def _dict_row_factory(cursor, row):
    return {column[0]: row[index] for index, column in enumerate(cursor.description)}


# ---------------------------------------------------------------------------
# Connections
# ---------------------------------------------------------------------------

def _default_db_path():
    return str(get_app_data_dir() / "betting_advisor.db")


def _db_path():
    """Database file location; BETTING_ADVISOR_DB overrides it for tests."""
    return (os.environ.get("BETTING_ADVISOR_DB") or "").strip() \
        or _default_db_path()


def _configure(conn):
    conn.row_factory = _dict_row_factory
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def _open_file_connection(path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    return _Connection(_configure(sqlite3.connect(
        path, timeout=30, detect_types=sqlite3.PARSE_DECLTYPES
    )))


def get_connection():
    """Open a SQLite connection; None when the database cannot be opened.

    File databases get a fresh connection per call (safe across threads:
    WAL plus the busy timeout serialize writers). In-memory databases
    share one cached connection, because each ``:memory:`` connection is
    its own empty database.
    """
    global _DB_INITIALIZED, _MEMORY_CONNECTION
    try:
        path = _db_path()
        if path == ":memory:":
            if _MEMORY_CONNECTION is None:
                _MEMORY_CONNECTION = sqlite3.connect(
                    ":memory:", timeout=30,
                    detect_types=sqlite3.PARSE_DECLTYPES,
                    check_same_thread=False,
                )
                _configure(_MEMORY_CONNECTION)
            _DB_INITIALIZED = True
            return _MemoryConnection(_Connection(_MEMORY_CONNECTION))
        connection = _open_file_connection(path)
        _DB_INITIALIZED = True
        return connection
    except Exception as e:
        logger.error("Ошибка подключения к БД: %s", e)
        return None


class _MemoryConnection:
    """Wrapper whose close() keeps the shared in-memory database alive."""

    def __init__(self, connection):
        self._connection = connection

    def __getattr__(self, name):
        return getattr(self._connection, name)

    def close(self):
        pass


def close_connection_pool():
    """Kept for API compatibility: closes the shared in-memory connection."""
    global _MEMORY_CONNECTION, _DB_INITIALIZED
    connection = _MEMORY_CONNECTION
    _MEMORY_CONNECTION = None
    _DB_INITIALIZED = False
    if connection is not None:
        try:
            connection.close()
        except Exception:
            pass


atexit.register(close_connection_pool)


def _require_initialized_db():
    """Refuse history lookups before the application opened the database.

    Stats are an enhancement to the models, so they must never trigger a
    cold open: when the application has not initialized its storage the
    lookup fails fast instead of creating an empty database.
    """
    if not _DB_INITIALIZED:
        raise ConnectionError("База данных не инициализирована.")


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

def _create_schema(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS match_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sport TEXT NOT NULL,
            league_name TEXT NOT NULL DEFAULT 'Unknown',
            match_date TIMESTAMP NOT NULL,
            home_team TEXT NOT NULL,
            away_team TEXT NOT NULL,
            home_score INTEGER,
            away_score INTEGER,
            winner TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS current_odds (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            external_event_id TEXT,
            sport TEXT NOT NULL,
            league_name TEXT NOT NULL DEFAULT 'Unknown',
            match_date TIMESTAMP NOT NULL,
            home_team TEXT NOT NULL,
            away_team TEXT NOT NULL,
            bookmaker_key TEXT NOT NULL,
            bookmaker TEXT NOT NULL,
            market_type TEXT NOT NULL DEFAULT 'moneyline',
            market_line REAL NOT NULL DEFAULT 0,
            selection TEXT NOT NULL DEFAULT 'home',
            odds REAL,
            opening_odds REAL,
            home_odds REAL,
            away_odds REAL,
            draw_odds REAL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            last_updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS current_matches (
            external_event_id TEXT NOT NULL,
            sport TEXT NOT NULL,
            league_name TEXT NOT NULL,
            match_date TIMESTAMP NOT NULL,
            home_team TEXT NOT NULL,
            away_team TEXT NOT NULL,
            home_record TEXT,
            away_record TEXT,
            event_url TEXT,
            last_updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (sport, external_event_id)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS predictions_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sport TEXT NOT NULL,
            league_name TEXT NOT NULL DEFAULT 'Unknown',
            external_event_id TEXT,
            match_date TIMESTAMP NOT NULL,
            home_team TEXT NOT NULL,
            away_team TEXT NOT NULL,
            market_type TEXT NOT NULL,
            market_line REAL NOT NULL DEFAULT 0,
            selection TEXT NOT NULL,
            outcome TEXT NOT NULL,
            bookmaker TEXT NOT NULL,
            odds REAL NOT NULL,
            model_prob REAL NOT NULL,
            raw_model_prob REAL,
            market_prob REAL,
            closing_odds REAL,
            model_version TEXT,
            ev REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            actual_home_score INTEGER,
            actual_away_score INTEGER,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            settled_at TIMESTAMP
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS analysis_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sport TEXT NOT NULL,
            league_name TEXT NOT NULL DEFAULT 'Unknown',
            external_event_id TEXT,
            match_date TIMESTAMP NOT NULL,
            home_team TEXT NOT NULL,
            away_team TEXT NOT NULL,
            market_type TEXT NOT NULL,
            market_line REAL NOT NULL DEFAULT 0,
            selection TEXT NOT NULL,
            outcome TEXT NOT NULL,
            bookmaker TEXT,
            odds REAL,
            model_prob REAL,
            raw_model_prob REAL,
            market_prob REAL,
            closing_odds REAL,
            advice_status TEXT,
            rejection_reasons TEXT,
            confidence_level TEXT,
            uncertainty_pp REAL,
            ev REAL,
            model_version TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            home_score INTEGER,
            away_score INTEGER,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            settled_at TIMESTAMP
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS collection_progress (
            league_code TEXT PRIMARY KEY,
            collected_through DATE NOT NULL,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    # Unique constraints backing the upsert conflict targets.
    cur.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_match_history
        ON match_history (
            sport, league_name, match_date, home_team, away_team
        )
    """)
    cur.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_current_odds_market_quote
        ON current_odds (
            sport, external_event_id, bookmaker_key,
            market_type, market_line, selection
        )
    """)
    cur.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_current_odds_legacy_quote
        ON current_odds (
            sport, bookmaker_key, match_date, home_team, away_team,
            market_type, market_line, selection
        )
        WHERE external_event_id IS NULL
    """)
    cur.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_prediction_event_market
        ON predictions_history (
            sport, league_name, external_event_id,
            market_type, market_line, selection
        )
        WHERE external_event_id IS NOT NULL
    """)
    cur.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_prediction_fixture_market
        ON predictions_history (
            sport, league_name, match_date, home_team, away_team,
            market_type, market_line, selection
        )
        WHERE external_event_id IS NULL
    """)
    # analysis_log: один кандидат на событие/матч + рынок/линию/выбор.
    # ON CONFLICT DO NOTHING в save_analysis_candidates опирается на
    # этот уникальный индекс; дубликаты из старых прогонов удаляются.
    cur.execute("""
        DELETE FROM analysis_log
        WHERE id NOT IN (
            SELECT MIN(id) FROM analysis_log GROUP BY
                sport,
                COALESCE(
                    external_event_id,
                    league_name || '|' || match_date || '|'
                    || home_team || '|' || away_team
                ),
                market_type, market_line, selection
        )
    """)
    cur.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_analysis_log_candidate
        ON analysis_log (
            sport,
            COALESCE(
                external_event_id,
                league_name || '|' || match_date || '|'
                || home_team || '|' || away_team
            ),
            market_type, market_line, selection
        )
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_match_history_sport_match_date
        ON match_history (sport, match_date)
    """)
    # Card recent-form lookup scans only completed matches, newest
    # first; the partial index keeps that bounded and index-driven.
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_match_history_completed
        ON match_history (sport, match_date DESC)
        WHERE home_score IS NOT NULL AND away_score IS NOT NULL
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_current_odds_sport_match_date
        ON current_odds (sport, match_date)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_predictions_pending_sport_match_date
        ON predictions_history (sport, match_date)
        WHERE status = 'pending'
    """)
    # Journal/efficiency reports scan settled rows per sport; the index
    # keeps those reports fast as predictions_history grows. Schema v10:
    # indexes only, no column changes and no data migration.
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_predictions_settled_sport
        ON predictions_history (sport, status)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_current_matches_sport_match_date
        ON current_matches (sport, match_date)
    """)


def _table_columns(cur, table):
    cur.execute(f"PRAGMA table_info({table})")
    return {row["name"] for row in cur.fetchall()}


def _add_columns_if_missing(cur, table, columns):
    """Idempotent ALTER TABLE for columns introduced by a later schema."""
    existing = _table_columns(cur, table)
    for name, ddl in columns:
        if name not in existing:
            cur.execute(
                f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"
            )


def _migrate_schema(cur, from_version):
    """Bring an older schema up to _SCHEMA_VERSION without touching data."""
    if from_version < 8:
        _add_columns_if_missing(
            cur, "predictions_history", _V8_PREDICTION_COLUMNS
        )
    # v9 keeps the layout unchanged: only the chess collection stopped.
    if from_version < 11:
        _add_columns_if_missing(
            cur, "predictions_history", _V11_PREDICTION_COLUMNS
        )
    # v12: partial index for the event card's recent-form lookup —
    # only completed matches are scanned, newest first.
    if from_version < 12:
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_match_history_completed
            ON match_history (sport, match_date DESC)
            WHERE home_score IS NOT NULL AND away_score IS NOT NULL
        """)

    # v13: opening_odds — первый зафиксированный кэф без перезаписи.
    if from_version < 13:
        _add_columns_if_missing(cur, "current_odds", _V13_ODDS_COLUMNS)


def init_db():
    """Create the schema and record the layout version once per file."""
    conn = get_connection()
    if not conn:
        return False

    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS schema_version (
                    version INTEGER PRIMARY KEY,
                    applied_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("""
                SELECT COALESCE(MAX(version), 0) AS version
                FROM schema_version
            """)
            current_version = cur.fetchone()["version"]
            if current_version > _SCHEMA_VERSION:
                raise RuntimeError(
                    f"Версия схемы БД {current_version} новее поддерживаемой "
                    f"{_SCHEMA_VERSION}."
                )
            if current_version < _SCHEMA_VERSION:
                _create_schema(cur)
                _migrate_schema(cur, current_version)
                cur.execute("DELETE FROM schema_version")
                cur.execute(
                    "INSERT INTO schema_version (version) VALUES (?)",
                    (_SCHEMA_VERSION,),
                )
                current_version = _SCHEMA_VERSION

        conn.commit()
        logger.info("Схема базы данных готова (версия %s).", current_version)
        return True
    except Exception as e:
        logger.error("Ошибка при инициализации схемы базы данных: %s", e)
        conn.rollback()
        return False
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Match history
# ---------------------------------------------------------------------------

def add_match_result(
    sport, match_date, home_team, away_team, home_score, away_score,
    league_name="Unknown",
):
    """Добавляет результат прошедшего матча в историю."""
    if home_score > away_score:
        winner = "home"
    elif away_score > home_score:
        winner = "away"
    else:
        winner = "draw"

    return add_match_results([
        (
            sport, match_date, home_team, away_team, home_score, away_score,
            winner, league_name,
        )
    ]) == 1


def add_match_results(matches):
    """Insert match results in a batch, ignoring already-stored fixtures."""
    if not matches:
        return 0

    normalized_matches = []
    for match in matches:
        if len(match) == 7:
            (
                sport, match_date, home_team, away_team, home_score,
                away_score, winner,
            ) = match
            league_name = "Unknown"
        elif len(match) == 8:
            (
                sport, match_date, home_team, away_team, home_score,
                away_score, winner, league_name,
            ) = match
        else:
            raise ValueError("Результат матча должен содержать 7 или 8 полей.")
        normalized_matches.append((
            sport, league_name, _utc_datetime(match_date), home_team, away_team,
            home_score, away_score, winner,
        ))

    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")

    try:
        with conn.cursor() as cur:
            cur.executemany("""
                INSERT INTO match_history (
                    sport, league_name, match_date, home_team, away_team,
                    home_score, away_score, winner
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (
                    sport, league_name, match_date, home_team, away_team
                ) DO NOTHING
            """, normalized_matches)
            saved_count = cur.rowcount
        conn.commit()
        if saved_count:
            clear_team_stats_cache()
        return saved_count
    except Exception as e:
        conn.rollback()
        logger.error("Ошибка при добавлении результатов: %s", e)
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Collection progress (incremental ESPN history sweeps)
# ---------------------------------------------------------------------------

def get_last_collected_dates():
    """Return {league_code: date} of fully collected ESPN history."""
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")

    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT league_code, collected_through
                FROM collection_progress
            """)
            return {
                row["league_code"]: row["collected_through"]
                for row in cur.fetchall()
            }
    except Exception as e:
        logger.error("Ошибка при загрузке прогресса сбора истории: %s", e)
        raise
    finally:
        conn.close()


def set_collected_through(league_code, day):
    """Record that a league's history is fully collected through `day`."""
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")

    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO collection_progress (
                    league_code, collected_through, updated_at
                )
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT (league_code)
                DO UPDATE SET
                    collected_through = EXCLUDED.collected_through,
                    updated_at = CURRENT_TIMESTAMP
            """, (league_code, day))
        conn.commit()
    except Exception as e:
        conn.rollback()
        logger.error("Ошибка при сохранении прогресса сбора истории: %s", e)
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Current schedule and odds
# ---------------------------------------------------------------------------

def save_current_odds(odds_rows):
    """Сохраняет или обновляет отдельные котировки для события и рынка."""
    if not odds_rows:
        return 0

    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")

    try:
        with conn.cursor() as cur:
            normalized_rows = []
            for row in odds_rows:
                row = (*row, "Unknown") if len(row) == 12 else row
                if len(row) == 13:
                    row = (row[0], row[1], _utc_datetime(row[2]), *row[3:])
                    if not row[-1]:
                        row = (*row[:12], "Unknown")
                normalized_rows.append(row)
            if any(len(row) != 13 for row in normalized_rows):
                raise ValueError(
                    "Строка коэффициентов должна содержать 12 или 13 полей."
                )
            identified_rows = [
                row for row in normalized_rows if row[0] is not None
            ]
            legacy_rows = [
                row for row in normalized_rows if row[0] is None
            ]
            upsert_sql = """
                INSERT INTO current_odds (
                    external_event_id, sport, match_date, home_team, away_team,
                    bookmaker_key, bookmaker, market_type, market_line,
                    selection, odds, last_updated_at, league_name,
                    opening_odds
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?)
                ON CONFLICT {target}
                DO UPDATE SET
                    match_date = EXCLUDED.match_date,
                    home_team = EXCLUDED.home_team,
                    away_team = EXCLUDED.away_team,
                    bookmaker = EXCLUDED.bookmaker,
                    odds = EXCLUDED.odds,
                    opening_odds = COALESCE(
                        current_odds.opening_odds, EXCLUDED.opening_odds
                    ),
                    last_updated_at = EXCLUDED.last_updated_at,
                    league_name = EXCLUDED.league_name
            """
            # opening_odds при первой вставке = текущий кэф; при последующих
            # обновлениях COALESCE хранит первый зафиксированный кэф.

            def _with_opening(row):
                return (*row, row[10])

            if identified_rows:
                cur.executemany(
                    upsert_sql.format(target="""
                        (
                            sport, external_event_id, bookmaker_key,
                            market_type, market_line, selection
                        )
                    """),
                    [_with_opening(row) for row in identified_rows],
                )
            if legacy_rows:
                # ON CONFLICT never fires on a NULL key, so legacy rows
                # without external_event_id need their own conflict
                # target backed by a partial unique index.
                cur.executemany(
                    upsert_sql.format(target="""
                        (
                            sport, bookmaker_key, match_date, home_team,
                            away_team, market_type, market_line, selection
                        ) WHERE external_event_id IS NULL
                    """),
                    [_with_opening(row) for row in legacy_rows],
                )
        conn.commit()
        return len(odds_rows)
    except Exception as e:
        conn.rollback()
        logger.error("Ошибка при сохранении коэффициентов: %s", e)
        raise
    finally:
        conn.close()


def save_current_matches(match_rows):
    """Upsert scheduled fixtures independently of whether odds are available."""
    if not match_rows:
        return 0

    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")

    try:
        with conn.cursor() as cur:
            # Rows may omit the optional event_url column, which sits
            # before last_updated_at in the table.
            padded_rows = [
                (*row[:8], None, *row[8:]) if len(row) < 10 else tuple(row)
                for row in match_rows
            ]
            padded_rows = [
                (*row[:3], _utc_datetime(row[3]), *row[4:])
                for row in padded_rows
            ]
            cur.executemany("""
                INSERT INTO current_matches (
                    external_event_id, sport, league_name, match_date,
                    home_team, away_team, home_record, away_record,
                    event_url, last_updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (sport, external_event_id)
                DO UPDATE SET
                    league_name = EXCLUDED.league_name,
                    match_date = EXCLUDED.match_date,
                    home_team = EXCLUDED.home_team,
                    away_team = EXCLUDED.away_team,
                    home_record = EXCLUDED.home_record,
                    away_record = EXCLUDED.away_record,
                    event_url = EXCLUDED.event_url,
                    last_updated_at = EXCLUDED.last_updated_at
            """, padded_rows)
        conn.commit()
        return len(match_rows)
    except Exception as e:
        conn.rollback()
        logger.error("Ошибка при сохранении расписания: %s", e)
        raise
    finally:
        conn.close()


def prune_stale_data(keep_days=2):
    """Delete finished fixtures and their odds from the current tables.

    current_matches and current_odds only ever receive upserts, so
    without pruning they grow without bound; every reader filters on
    match_date >= now, which makes past rows safe to drop.
    """
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")

    cutoff = datetime.now(timezone.utc) - timedelta(days=keep_days)
    try:
        with conn.cursor() as cur:
            deleted = {}
            for table in ("current_matches", "current_odds"):
                cur.execute(
                    f"DELETE FROM {table} WHERE match_date < ?", (cutoff,)
                )
                deleted[table] = cur.rowcount
        conn.commit()
        if any(deleted.values()):
            logger.info(
                "Удалены устаревшие строки: %s из расписания, %s из коэффициентов.",
                deleted["current_matches"],
                deleted["current_odds"],
            )
        return deleted
    except Exception as e:
        conn.rollback()
        logger.error("Ошибка при очистке устаревших данных: %s", e)
        raise
    finally:
        conn.close()


def get_upcoming_matches(sport=None, limit=500, league_name=None):
    """Return upcoming scheduled fixtures, including fixtures without odds."""
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")

    now = datetime.now(timezone.utc)
    clauses = ["match_date >= ?"]
    params = [now]
    if sport is not None:
        clauses.append("sport = ?")
        params.append(sport)
    if league_name is not None:
        clauses.append("league_name = ?")
        params.append(league_name)
    params.append(limit)
    try:
        with conn.cursor() as cur:
            cur.execute(f"""
                SELECT external_event_id, sport, league_name, match_date,
                       home_team, away_team, home_record, away_record,
                       event_url, last_updated_at
                FROM current_matches
                WHERE {" AND ".join(clauses)}
                ORDER BY match_date ASC, league_name ASC
                LIMIT ?
            """, params)
            return cur.fetchall()
    except Exception as e:
        logger.error("Ошибка при загрузке расписания: %s", e)
        raise
    finally:
        conn.close()


def get_upcoming_odds(sport, limit=500):
    """Возвращает ближайшие сохраненные котировки для выбранного спорта."""
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")

    now = datetime.now(timezone.utc)
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT odds_row.sport, odds_row.match_date, odds_row.home_team,
                       odds_row.away_team, odds_row.external_event_id,
                       odds_row.bookmaker, odds_row.last_updated_at,
                       odds_row.bookmaker_key, odds_row.market_type,
                       odds_row.market_line, odds_row.selection, odds_row.odds,
                       odds_row.opening_odds,
                       odds_row.league_name, fixture.home_record,
                       fixture.away_record
                FROM current_odds AS odds_row
                LEFT JOIN current_matches AS fixture
                  ON fixture.sport = odds_row.sport
                 AND fixture.external_event_id = odds_row.external_event_id
                WHERE odds_row.sport = ?
                  AND odds_row.match_date >= ?
                  AND odds_row.odds IS NOT NULL
                ORDER BY odds_row.match_date ASC, odds_row.market_type ASC,
                         odds_row.market_line ASC, odds_row.bookmaker ASC,
                         odds_row.selection ASC
                LIMIT ?
            """, (sport, now, limit))
            return cur.fetchall()
    except Exception as e:
        logger.error("Ошибка при загрузке коэффициентов: %s", e)
        raise
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# History lookups feeding the models
# ---------------------------------------------------------------------------

def _team_key(team_name):
    """Folded key: lower/trim, diacritics stripped, fc/afc suffix off.

    «Núñez R.» и «nunez r.» дают один ключ; регистр, диакритика,
    точки и лишние пробелы не влияют на сравнение.
    """
    return _fold_name(
        re.sub(r"\s+(fc|afc)\.?$", "", str(team_name).strip())
    )


def _fold_name(name):
    """casefold без диакритики, точек и лишних разделителей."""
    text = unicodedata.normalize("NFKD", str(name or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.casefold().replace(".", " ")
    return " ".join(re.sub(r"[^\w\s]", " ", text).split())


def _initials_compatible(key_a, key_b):
    """Совпадение «Фамилия И.» ↔ «Имя Фамилия» (теннис/единоборства).

    Оба ключа уже folded. Совпадение засчитывается только при равной
    фамилии и непротиворечивых инициалах: «cunha j» и «joao cunha» —
    один игрок, «joao cunha» и «joana cunha» — нет.
    """
    def parse(key):
        tokens = key.split()
        surname = next(
            (token for token in reversed(tokens) if len(token) > 1), None
        )
        if surname is None:
            return None
        initials = {token for token in tokens if len(token) == 1}
        given = {
            token[0] for token in tokens
            if len(token) > 1 and token != surname
        }
        return surname, initials, given, bool(initials)

    first, second = parse(key_a), parse(key_b)
    if first is None or second is None:
        return False
    if first[0] != second[0]:
        return False
    if not first[3] and not second[3]:
        # Полные имена с одинаковой фамилией, но без инициалов уже не
        # совпали дословно — это разные участники (Joao/Joana Cunha).
        return False
    if first[1] and not first[1] <= (second[1] | second[2]):
        return False
    if second[1] and not second[1] <= (first[1] | first[2]):
        return False
    return True


def _names_match(key_a, key_b):
    """Устойчивое сравнение имён: точное, алиас, инициалы."""
    if key_a == key_b:
        return True
    if _canonical_team_key(key_a) == _canonical_team_key(key_b):
        return True
    return _initials_compatible(key_a, key_b)


def _canonical_team_key(team_name):
    key = _team_key(team_name)
    return _TEAM_ALIASES.get(key, key)


def _as_utc_date(value):
    """UTC calendar date of a stored timestamp value."""
    if isinstance(value, str):
        value = _convert_timestamp(value)
    return value.astimezone(timezone.utc).date()


def _team_stats_key(team_name):
    return _team_key(team_name)


# Верхняя граница сканирования истории для карточки: последние
# завершённые матчи спорта по индексу (sport, match_date). Форма
# «последние 7–10 игр» не требует полной таблицы, а границы запроса
# делают выборку постоянной по времени даже на большой истории.
_HISTORY_SCAN_LIMIT = 1500


def get_team_recent_and_h2h(sport, home_team, away_team, limit=10):
    """Return each team's recent played games and recent head-to-head games."""
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")

    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, match_date, home_team, away_team,
                       home_score, away_score
                FROM match_history
                WHERE sport = ?
                  AND home_score IS NOT NULL
                  AND away_score IS NOT NULL
                  AND match_date <= ?
                ORDER BY match_date DESC, id DESC
                LIMIT ?
            """, (
                sport,
                datetime.now(timezone.utc),
                max(_HISTORY_SCAN_LIMIT, limit * 3),
            ))
            rows = cur.fetchall()

        home_key = _team_key(home_team)
        away_key = _team_key(away_team)
        home_recent = []
        away_recent = []
        head_to_head = []
        for row in rows:
            row_home_key = _team_key(row["home_team"])
            row_away_key = _team_key(row["away_team"])
            home_in_row = (
                _names_match(row_home_key, home_key)
                or _names_match(row_away_key, home_key)
            )
            away_in_row = (
                _names_match(row_home_key, away_key)
                or _names_match(row_away_key, away_key)
            )
            if home_in_row and len(home_recent) < limit:
                home_recent.append({
                    **row,
                    "team_side": (
                        "home"
                        if _names_match(row_home_key, home_key)
                        else "away"
                    ),
                })
            if away_in_row and len(away_recent) < limit:
                away_recent.append({
                    **row,
                    "team_side": (
                        "home"
                        if _names_match(row_home_key, away_key)
                        else "away"
                    ),
                })
            if (
                home_in_row
                and away_in_row
                and home_key != away_key
                and len(head_to_head) < limit
            ):
                head_to_head.append({
                    **row,
                    "home_team_is_home": (
                        _names_match(row_home_key, home_key)
                    ),
                })
            if (
                len(home_recent) >= limit
                and len(away_recent) >= limit
                and len(head_to_head) >= limit
            ):
                break
        return {
            "home_recent": home_recent,
            "away_recent": away_recent,
            "head_to_head": head_to_head,
        }
    except Exception as e:
        logger.error("Ошибка при загрузке истории матчей команд: %s", e)
        raise
    finally:
        conn.close()


@lru_cache(maxsize=32)
def _load_team_goal_stats(sport, league_name, season_start):
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")

    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT league_name, home_team, away_team, home_score, away_score
                FROM match_history
                WHERE sport = ?
                  AND match_date >= ?
                  AND home_score IS NOT NULL
                  AND away_score IS NOT NULL
                ORDER BY id ASC
            """, (sport, _utc_datetime(season_start)))
            rows = cur.fetchall()
        if league_name is not None:
            rows = [
                row for row in rows if row["league_name"] == league_name
            ]
        if not rows:
            return None

        league_home_scores = []
        league_away_scores = []
        splits = {}
        for row in rows:
            league_home_scores.append(row["home_score"])
            league_away_scores.append(row["away_score"])
            for key, venue, for_score, against_score in (
                (_team_stats_key(row["home_team"]), "home",
                 row["home_score"], row["away_score"]),
                (_team_stats_key(row["away_team"]), "away",
                 row["away_score"], row["home_score"]),
            ):
                split = splits.setdefault(key, {}).setdefault(venue, {
                    "goals": [], "against": [],
                })
                split["goals"].append(for_score)
                split["against"].append(against_score)

        def _stats(values):
            return {
                "avg": statistics.fmean(values),
                "stddev": statistics.pstdev(values),
            }

        teams = {}
        for key, venues in splits.items():
            for venue, split in venues.items():
                goals = _stats(split["goals"])
                against = _stats(split["against"])
                teams.setdefault(key, {})[venue] = {
                    "match_count": len(split["goals"]),
                    "goals_for_avg": goals["avg"],
                    "goals_against_avg": against["avg"],
                    "goals_for_stddev": goals["stddev"],
                    "goals_against_stddev": against["stddev"],
                }

        league_averages = {
            "league_home_avg": statistics.fmean(league_home_scores),
            "league_away_avg": statistics.fmean(league_away_scores),
            "league_home_stddev": statistics.pstdev(league_home_scores),
            "league_away_stddev": statistics.pstdev(league_away_scores),
        }
        return {"league": league_averages, "teams": teams}
    except Exception as e:
        logger.error("Ошибка при загрузке голевой статистики: %s", e)
        raise
    finally:
        conn.close()


@lru_cache(maxsize=32)
def _load_team_win_stats(sport, league_name, season_start):
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")

    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT league_name, home_team, away_team, winner
                FROM match_history
                WHERE sport = ?
                  AND match_date >= ?
                ORDER BY id ASC
            """, (sport, _utc_datetime(season_start)))
            rows = cur.fetchall()
        if league_name is not None:
            rows = [
                row for row in rows if row["league_name"] == league_name
            ]
        stats = {}
        for row in rows:
            for key, won in (
                (_team_stats_key(row["home_team"]), row["winner"] == "home"),
                (_team_stats_key(row["away_team"]), row["winner"] == "away"),
            ):
                entry = stats.setdefault(key, {"match_count": 0, "wins": 0})
                entry["match_count"] += 1
                if won:
                    entry["wins"] += 1
        return stats
    except Exception as e:
        logger.error("Ошибка при загрузке статистики бойцов: %s", e)
        raise
    finally:
        conn.close()


# Bumped on every stats-cache invalidation so dependant caches (e.g. the
# predictor's score-matrix bundle cache) can key on it instead of being
# cleared from several places.
_stats_generation = 0


def team_stats_generation():
    """Monotonic counter of team-stats changes (invalidations)."""
    return _stats_generation


def clear_team_stats_cache():
    """Clear season-level aggregates after history changes or before analysis."""
    global _stats_generation
    _stats_generation += 1
    _load_team_goal_stats.cache_clear()
    _load_team_win_stats.cache_clear()
    _load_tennis_results.cache_clear()


@lru_cache(maxsize=8)
def _load_tennis_results(league_name, season_start):
    """Chronological completed tennis matches feeding the Elo model.

    Returns (home_team, away_team, home_won) tuples ordered by date; the
    season_start bound keeps the rating window comparable to the other
    per-season aggregates.
    """
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")

    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT league_name, home_team, away_team, winner
                FROM match_history
                WHERE sport = 'tennis'
                  AND match_date >= ?
                  AND winner IN ('home', 'away')
                ORDER BY match_date ASC, id ASC
            """, (_utc_datetime(season_start),))
            rows = cur.fetchall()
        if league_name is not None:
            rows = [
                row for row in rows if row["league_name"] == league_name
            ]
        return [
            (row["home_team"], row["away_team"], row["winner"] == "home")
            for row in rows
        ]
    except Exception as e:
        logger.error("Ошибка при загрузке истории тенниса: %s", e)
        raise
    finally:
        conn.close()


def get_tennis_results(league_name=None):
    """Season-scoped chronological tennis results for the Elo model."""
    return _load_tennis_results(
        league_name, _current_season_start("tennis")
    )


def get_team_goal_stats(sport, home_team, away_team, league_name=None):
    """Return a team's season aggregate from the cached league statistics."""
    aggregates = _load_team_goal_stats(
        sport, league_name, _current_season_start(sport)
    )
    if not aggregates:
        return None
    league_stats = aggregates["league"]
    if league_stats["league_home_avg"] is None:
        return None

    rows = []
    for role, team_name in (
        ("home_team", home_team),
        ("away_team", away_team),
    ):
        team_splits = aggregates["teams"].get(_team_stats_key(team_name), {})
        for venue in ("home", "away"):
            split = team_splits.get(venue, {})
            rows.append({
                "team_role": role,
                "venue": venue,
                "match_count": split.get("match_count", 0),
                "goals_for_avg": split.get("goals_for_avg"),
                "goals_against_avg": split.get("goals_against_avg"),
                "goals_for_stddev": split.get("goals_for_stddev"),
                "goals_against_stddev": split.get("goals_against_stddev"),
                **league_stats,
            })
    return rows


def get_team_win_stats(sport, home_team, away_team, league_name=None):
    """Return win aggregates for the requested fighters from the league cache."""
    aggregates = _load_team_win_stats(
        sport, league_name, _current_season_start(sport)
    )
    requested = {_team_stats_key(home_team), _team_stats_key(away_team)}
    return {
        key: dict(aggregates[key])
        for key in requested
        if key in aggregates
    }


# ---------------------------------------------------------------------------
# Predictions
# ---------------------------------------------------------------------------

def _optional_float(value):
    """None-safe REAL binding for optional probability columns."""
    if value is None:
        return None
    return float(value)


def save_prediction_signals(signals):
    """Save qualifying signals once per fixture, market, line, and selection."""
    best_signals = {}
    for signal in signals:
        verdict = signal.get("verdict", "")
        if "СТАВИТЬ" not in verdict or "ПРОПУСТИТЬ" in verdict:
            continue
        match_date = _utc_datetime(signal["match_date"])

        event_id = signal.get("external_event_id")
        if event_id is not None:
            fixture_key = (
                "event",
                signal["sport"],
                signal.get("league_name", "Unknown"),
                event_id,
            )
        else:
            fixture_key = (
                "fixture",
                signal["sport"],
                signal.get("league_name", "Unknown"),
                match_date,
                signal["home_team"],
                signal["away_team"],
            )
        key = (
            *fixture_key,
            signal["market_type"],
            float(signal["market_line"]),
            signal["selection"],
        )
        current = best_signals.get(key)
        if current is None or signal["ev"] > current["ev"]:
            best_signals[key] = {**signal, "match_date": match_date}

    if not best_signals:
        return 0

    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")

    try:
        saved_count = 0
        with conn.cursor() as cur:
            for signal in best_signals.values():
                cur.execute("""
                    INSERT INTO predictions_history (
                        sport, league_name, external_event_id, match_date,
                        home_team, away_team,
                        market_type, market_line, selection, outcome, bookmaker,
                        odds, model_prob, raw_model_prob, market_prob,
                        model_version, ev, stake_fraction
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT DO NOTHING
                """, (
                    signal["sport"],
                    signal.get("league_name", "Unknown"),
                    signal.get("external_event_id"),
                    signal["match_date"],
                    signal["home_team"],
                    signal["away_team"],
                    signal["market_type"],
                    float(signal["market_line"]),
                    signal["selection"],
                    signal["outcome"],
                    signal["bookmaker"],
                    float(signal["odds"]),
                    float(signal["model_prob"]),
                    _optional_float(signal.get("raw_model_prob")),
                    _optional_float(signal.get("market_prob")),
                    signal.get("model_version"),
                    float(signal["ev"]),
                    _optional_float(signal.get("stake_fraction")),
                ))
                saved_count += max(0, cur.rowcount)
        conn.commit()
        return saved_count
    except Exception as e:
        conn.rollback()
        logger.error("Ошибка при сохранении прогнозов: %s", e)
        raise
    finally:
        conn.close()


def get_predictions_journal(
    sport=None, status=None, date_from=None, date_to=None, limit=2000,
):
    """Saved pre-match signals for the GUI journal page.

    Every signal was written before its match started; the row carries the
    probabilities captured at prediction time (odds, model_prob,
    raw_model_prob, market_prob, ev) plus the later-updated closing_odds
    and the settlement status. Filters: sport, status ('pending', 'won',
    'lost', 'push'), and an inclusive match_date range (UTC datetimes or
    dates). Newest matches first.
    """
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")

    clauses = []
    params = []
    if sport:
        clauses.append("sport = ?")
        params.append(sport)
    if status:
        clauses.append("status = ?")
        params.append(status)
    if date_from is not None:
        clauses.append("match_date >= ?")
        params.append(_utc_datetime(date_from))
    if date_to is not None:
        clauses.append("match_date <= ?")
        params.append(_utc_datetime(date_to))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    try:
        with conn.cursor() as cur:
            cur.execute(f"""
                SELECT id, sport, league_name, external_event_id, match_date,
                       home_team, away_team, market_type, market_line,
                       selection, outcome, bookmaker, odds, model_prob,
                       raw_model_prob, market_prob, ev, model_version,
                       closing_odds, status, created_at, settled_at,
                       actual_home_score, actual_away_score
                FROM predictions_history
                {where}
                ORDER BY match_date DESC, id DESC
                LIMIT ?
            """, (*params, limit))
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error("Ошибка при загрузке журнала прогнозов: %s", e)
        raise
    finally:
        conn.close()


def update_closing_odds(signals):
    """Refresh closing_odds of pending pre-match predictions from a new line.

    Called after a repeated odds collection before the matches start: the
    current odds snapshot becomes the closing line for predictions that
    have not kicked off yet, while the original odds, raw_model_prob and
    final model_prob stay untouched. Returns the number of rows updated.
    """
    if not signals:
        return 0
    now = datetime.now(timezone.utc)
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")
    try:
        closing_updates = {}
        for signal in signals:
            odds = signal.get("odds")
            try:
                odds = float(odds)
            except (TypeError, ValueError):
                continue
            if not odds or odds <= 1:
                continue
            if signal.get("external_event_id") is not None:
                key = (
                    "event", signal["sport"],
                    signal.get("league_name", "Unknown"),
                    signal["external_event_id"],
                    signal["market_type"], float(signal["market_line"]),
                    signal["selection"],
                )
            else:
                key = (
                    "fixture", signal["sport"],
                    signal.get("league_name", "Unknown"),
                    _utc_datetime(signal["match_date"]),
                    signal["home_team"], signal["away_team"],
                    signal["market_type"], float(signal["market_line"]),
                    signal["selection"],
                )
            closing_updates[key] = odds
        if not closing_updates:
            return 0

        updated_count = 0
        with conn.cursor() as cur:
            for key, odds in closing_updates.items():
                if key[0] == "event":
                    _, sport, league_name, event_id, market_type, line, selection = key
                    cur.execute("""
                        UPDATE predictions_history
                        SET closing_odds = ?
                        WHERE sport = ? AND league_name = ?
                          AND external_event_id = ?
                          AND market_type = ? AND market_line = ?
                          AND selection = ?
                          AND status = 'pending'
                          AND match_date > ?
                    """, (odds, sport, league_name, event_id,
                          market_type, line, selection, now))
                else:
                    (_, sport, league_name, match_date, home_team,
                     away_team, market_type, line, selection) = key
                    cur.execute("""
                        UPDATE predictions_history
                        SET closing_odds = ?
                        WHERE sport = ? AND league_name = ?
                          AND external_event_id IS NULL
                          AND match_date = ? AND home_team = ? AND away_team = ?
                          AND market_type = ? AND market_line = ?
                          AND selection = ?
                          AND status = 'pending'
                          AND match_date > ?
                    """, (odds, sport, league_name, match_date,
                          home_team, away_team, market_type, line,
                          selection, now))
                updated_count += max(0, cur.rowcount)
        conn.commit()
        if updated_count:
            logger.info("Обновлена закрывающая линия для %d прогнозов.", updated_count)
        return updated_count
    except Exception as e:
        conn.rollback()
        logger.error("Ошибка при обновлении закрывающей линии: %s", e)
        raise
    finally:
        conn.close()


def get_settled_prediction_rows(sport=None, limit=500):
    """Chronologically settled predictions for calibration and backtesting.

    Returns rows with the separate probabilities stored since schema v8
    (raw_model_prob, market_prob, closing_odds, model_version) plus the
    taken odds and outcome, ordered oldest first so downstream training
    sees a strict time series. Only decided predictions (won/lost) are
    returned; pushes carry no binary outcome.
    """
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")
    try:
        with conn.cursor() as cur:
            if sport is None:
                cur.execute("""
                    SELECT id, sport, league_name, market_type, market_line,
                           selection, match_date, created_at, settled_at,
                           odds, model_prob, raw_model_prob, market_prob,
                           closing_odds, model_version, status
                    FROM predictions_history
                    WHERE status IN ('won', 'lost')
                      AND sport != 'chess'
                    ORDER BY COALESCE(settled_at, created_at) ASC, id ASC
                    LIMIT ?
                """, (limit,))
            else:
                cur.execute("""
                    SELECT id, sport, league_name, market_type, market_line,
                           selection, match_date, created_at, settled_at,
                           odds, model_prob, raw_model_prob, market_prob,
                           closing_odds, model_version, status
                    FROM predictions_history
                    WHERE sport = ? AND status IN ('won', 'lost')
                    ORDER BY COALESCE(settled_at, created_at) ASC, id ASC
                    LIMIT ?
                """, (sport, limit))
            rows = [dict(row) for row in cur.fetchall()]
        for row in rows:
            row["outcome"] = 1.0 if row["status"] == "won" else 0.0
        return rows
    except Exception as e:
        logger.error("Ошибка при загрузке осевших прогнозов: %s", e)
        raise
    finally:
        conn.close()


def get_efficiency_rows(sport=None):
    """All settled bet-signal rows (oldest first) for the efficiency page.

    Same population as get_settled_prediction_rows (won/lost, chess
    excluded) but unbounded: the dashboard aggregates ROI, win rate, Brier,
    CLV and bank drawdown over whole periods, so every settled row counts.
    Rows carry settled_at/created_at as stored; the GUI parses timestamps.
    """
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")
    clauses = ["status IN ('won', 'lost')", "sport != 'chess'"]
    params = []
    if sport:
        clauses.append("sport = ?")
        params.append(sport)
    where = "WHERE " + " AND ".join(clauses)
    try:
        with conn.cursor() as cur:
            cur.execute(f"""
                SELECT id, sport, league_name, match_date, created_at,
                       settled_at, odds, model_prob, closing_odds, status
                FROM predictions_history
                {where}
                ORDER BY COALESCE(settled_at, created_at) ASC, id ASC
            """, params)
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error("Ошибка при загрузке данных эффективности: %s", e)
        raise
    finally:
        conn.close()


def count_pending_predictions(sport=None):
    """Pending bet-signal count (chess excluded) for the honesty line."""
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")
    clauses = ["status = 'pending'", "sport != 'chess'"]
    params = []
    if sport:
        clauses.append("sport = ?")
        params.append(sport)
    where = "WHERE " + " AND ".join(clauses)
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT COUNT(*) AS cnt FROM predictions_history {where}",
                params,
            )
            row = cur.fetchone()
        return int(row["cnt"]) if row else 0
    except Exception as e:
        logger.error("Ошибка при подсчёте ожидающих прогнозов: %s", e)
        raise
    finally:
        conn.close()


def _fixture_results_map(cur, sport):
    """(league, date, home, away) -> (home_score, away_score) по match_history."""
    cur.execute("""
        SELECT league_name, match_date, home_team, away_team,
               home_score, away_score
        FROM match_history
        WHERE sport = ?
          AND home_score IS NOT NULL
          AND away_score IS NOT NULL
        ORDER BY id ASC
    """, (sport,))
    results = {}
    for row in cur.fetchall():
        results[(
            row["league_name"],
            _as_utc_date(row["match_date"]),
            _canonical_team_key(row["home_team"]),
            _canonical_team_key(row["away_team"]),
        )] = (row["home_score"], row["away_score"])
    return results


def save_analysis_candidates(entries):
    """Сохраняет всех проанализированных кандидатов события в analysis_log.

    В отличие от predictions_history (только принятые ставки) сюда
    попадает и верхний кандидат с отказом — с его статусом допуска,
    причинами отказа и неопределённостью. Это делает калибровку и
    мониторинг деградации честными: выборка не ограничена отобранными
    ставками. Дедупликация — по событию, рынку, линии и выбору.
    """
    best = {}
    for entry in entries:
        match_date = _utc_datetime(entry["match_date"])
        event_id = entry.get("external_event_id")
        if event_id is not None:
            fixture_key = ("event", entry["sport"], event_id)
        else:
            fixture_key = (
                "fixture", entry["sport"], entry.get("league_name", "Unknown"),
                match_date, entry["home_team"], entry["away_team"],
            )
        key = (
            *fixture_key,
            entry["market_type"],
            float(entry["market_line"]),
            entry["selection"],
        )
        current = best.get(key)
        if current is None or (entry.get("ev") or -1e9) > (current.get("ev") or -1e9):
            best[key] = {**entry, "match_date": match_date}

    if not best:
        return 0
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")
    try:
        saved_count = 0
        with conn.cursor() as cur:
            for entry in best.values():
                cur.execute("""
                    INSERT INTO analysis_log (
                        sport, league_name, external_event_id, match_date,
                        home_team, away_team,
                        market_type, market_line, selection, outcome, bookmaker,
                        odds, model_prob, raw_model_prob, market_prob,
                        advice_status, rejection_reasons, confidence_level,
                        uncertainty_pp, ev, model_version
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT DO NOTHING
                """, (
                    entry["sport"],
                    entry.get("league_name", "Unknown"),
                    entry.get("external_event_id"),
                    entry["match_date"],
                    entry["home_team"],
                    entry["away_team"],
                    entry["market_type"],
                    float(entry["market_line"]),
                    entry["selection"],
                    entry["outcome"],
                    entry.get("bookmaker"),
                    _optional_float(entry.get("odds")),
                    _optional_float(entry.get("model_prob")),
                    _optional_float(entry.get("raw_model_prob")),
                    _optional_float(entry.get("market_prob")),
                    entry.get("advice_status"),
                    (
                        json.dumps(entry["rejection_reasons"], ensure_ascii=False)
                        if entry.get("rejection_reasons") else None
                    ),
                    entry.get("confidence_level"),
                    _optional_float(entry.get("uncertainty_pp")),
                    _optional_float(entry.get("ev")),
                    entry.get("model_version"),
                ))
                saved_count += max(0, cur.rowcount)
        conn.commit()
        return saved_count
    except Exception as e:
        conn.rollback()
        logger.error("Ошибка при сохранении кандидатов анализа: %s", e)
        raise
    finally:
        conn.close()


def settle_analysis_log(sport):
    """Settle pending analysis_log rows against completed results."""
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")

    now = datetime.now(timezone.utc)
    try:
        with conn.cursor() as cur:
            results = _fixture_results_map(cur, sport)
            cur.execute("""
                SELECT id, league_name, match_date, home_team, away_team,
                       market_type, market_line, selection
                FROM analysis_log
                WHERE sport = ? AND status = 'pending'
            """, (sport,))
            updates = []
            for row in cur.fetchall():
                prediction_key = (
                    row["league_name"],
                    _as_utc_date(row["match_date"]),
                    _canonical_team_key(row["home_team"]),
                    _canonical_team_key(row["away_team"]),
                )
                scores = results.get(prediction_key)
                if scores is None:
                    continue
                home_score, away_score = scores
                updates.append((
                    _prediction_outcome(row, home_score, away_score),
                    home_score,
                    away_score,
                    now,
                    row["id"],
                ))
            if updates:
                cur.executemany("""
                    UPDATE analysis_log
                    SET status = ?,
                        home_score = ?,
                        away_score = ?,
                        settled_at = ?
                    WHERE id = ? AND status = 'pending'
                """, updates)
            settled_count = cur.rowcount if updates else 0
        conn.commit()
        return settled_count
    except Exception as e:
        conn.rollback()
        logger.error("Ошибка при расчете результатов анализа: %s", e)
        raise
    finally:
        conn.close()


def get_settled_analysis_rows(sport, market_type=None, limit=1000):
    """Осевшие кандидаты analysis_log (хронологический порядок, старые в начале).

    Строки содержат model_prob/raw_model_prob, market_prob, advice_status,
    uncertainty_pp, odds и outcome — этого достаточно для мониторинга
    калибровки и деградации per (sport, market_type).
    """
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")
    clauses = ["sport = ?", "status IN ('won', 'lost', 'push')"]
    params = [sport]
    if market_type is not None:
        clauses.append("market_type = ?")
        params.append(market_type)
    where = "WHERE " + " AND ".join(clauses)
    try:
        with conn.cursor() as cur:
            cur.execute(f"""
                SELECT id, sport, league_name, match_date, market_type,
                       market_line, selection, model_prob, raw_model_prob,
                       market_prob, odds, advice_status, rejection_reasons,
                       confidence_level, uncertainty_pp, ev, model_version,
                       status, created_at, settled_at
                FROM analysis_log
                {where}
                ORDER BY COALESCE(settled_at, created_at) ASC, id ASC
                LIMIT ?
            """, [*params, int(limit)])
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error("Ошибка при загрузке кандидатов анализа: %s", e)
        raise
    finally:
        conn.close()


def get_risk_snapshot_rows(days=8):
    """Строки журнала для снимка риска: pending + осевшие за N дней.

    Возвращает только поля, нужные риск-лимитам: статус, время создания
    и расчёта, долю ставки, лигу и идентификатор события.
    """
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT sport, league_name, external_event_id, match_date,
                       home_team, away_team, stake_fraction, status,
                       created_at, settled_at
                FROM predictions_history
                WHERE status = 'pending'
                   OR (settled_at IS NOT NULL
                       AND settled_at >= datetime('now', ?))
                ORDER BY COALESCE(settled_at, created_at) ASC, id ASC
            """, (f'-{int(days)} days',))
            return [dict(row) for row in cur.fetchall()]
    except Exception as e:
        logger.error("Ошибка при загрузке данных для снимка риска: %s", e)
        raise
    finally:
        conn.close()


def settle_predictions(sport):
    """Settle pending predictions against completed results in match_history."""
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")

    now = datetime.now(timezone.utc)
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT id, league_name, match_date, home_team, away_team,
                       home_score, away_score
                FROM match_history
                WHERE sport = ?
                  AND home_score IS NOT NULL
                  AND away_score IS NOT NULL
                ORDER BY id ASC
            """, (sport,))
            results = {}
            for row in cur.fetchall():
                fixture_key = (
                    row["league_name"],
                    _as_utc_date(row["match_date"]),
                    _canonical_team_key(row["home_team"]),
                    _canonical_team_key(row["away_team"]),
                )
                results[fixture_key] = (row["home_score"], row["away_score"])

            cur.execute("""
                SELECT id, league_name, match_date, home_team, away_team,
                       market_type, market_line, selection
                FROM predictions_history
                WHERE sport = ? AND status = 'pending'
            """, (sport,))
            updates = []
            for row in cur.fetchall():
                prediction_key = (
                    row["league_name"],
                    _as_utc_date(row["match_date"]),
                    _canonical_team_key(row["home_team"]),
                    _canonical_team_key(row["away_team"]),
                )
                scores = results.get(prediction_key)
                if scores is None:
                    continue
                home_score, away_score = scores
                updates.append((
                    _prediction_outcome(row, home_score, away_score),
                    home_score,
                    away_score,
                    now,
                    row["id"],
                ))
            if updates:
                cur.executemany("""
                    UPDATE predictions_history
                    SET status = ?,
                        actual_home_score = ?,
                        actual_away_score = ?,
                        settled_at = ?
                    WHERE id = ? AND status = 'pending'
                """, updates)
            settled_count = cur.rowcount if updates else 0
        conn.commit()
        return settled_count
    except Exception as e:
        conn.rollback()
        logger.error("Ошибка при расчете результатов прогнозов: %s", e)
        raise
    finally:
        conn.close()


def _prediction_outcome(prediction, home_score, away_score):
    """Won/push/lost verdict for a settled market, mirroring the old SQL."""
    market_type = prediction["market_type"]
    selection = prediction["selection"]
    market_line = prediction["market_line"]
    if market_type == "moneyline":
        if selection == "home" and home_score > away_score:
            return "won"
        if selection == "draw" and home_score == away_score:
            return "won"
        if selection == "away" and home_score < away_score:
            return "won"
        return "lost"
    if market_type == "total":
        total = home_score + away_score
        if abs(total - market_line) <= 1e-9:
            return "push"
        if selection == "over" and total > market_line:
            return "won"
        if selection == "under" and total < market_line:
            return "won"
        return "lost"
    if market_type == "spread":
        if selection == "home":
            margin = home_score + market_line - away_score
        else:
            margin = away_score + market_line - home_score
        if abs(margin) <= 1e-9:
            return "push"
        return "won" if margin > 0 else "lost"
    return "lost"


def get_prediction_summary(sport):
    """Return settled prediction counts, accuracy, and flat-stake ROI."""
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")

    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT
                    COUNT(*) FILTER (WHERE status = 'won') AS wins,
                    COUNT(*) FILTER (WHERE status = 'lost') AS losses,
                    COUNT(*) FILTER (WHERE status = 'push') AS pushes,
                    COALESCE(SUM(
                        CASE
                            WHEN status = 'won' THEN odds - 1
                            WHEN status = 'lost' THEN -1
                            ELSE 0
                        END
                    ), 0) AS net_profit
                FROM predictions_history
                WHERE sport = ?
                  AND status IN ('won', 'lost', 'push')
            """, (sport,))
            result = cur.fetchone()

        wins = result["wins"] or 0
        losses = result["losses"] or 0
        pushes = result["pushes"] or 0
        settled_count = wins + losses + pushes
        decided_count = wins + losses
        net_profit = float(result["net_profit"] or 0)
        return {
            "wins": wins,
            "losses": losses,
            "pushes": pushes,
            "settled": settled_count,
            "accuracy": wins / decided_count * 100 if decided_count else None,
            "roi": net_profit / settled_count * 100 if settled_count else None,
        }
    except Exception as e:
        logger.error("Ошибка при загрузке статистики прогнозов: %s", e)
        raise
    finally:
        conn.close()


def _aggregate_accuracy_rows(rows):
    """Build the accuracy report body from grouped rows."""
    report_rows = []
    totals = {
        "wins": 0, "losses": 0, "pushes": 0,
        "settled": 0, "net_profit": 0.0,
    }
    for row in rows:
        wins = row["wins"] or 0
        losses = row["losses"] or 0
        pushes = row["pushes"] or 0
        settled_count = wins + losses + pushes
        decided_count = wins + losses
        net_profit = float(row["net_profit"] or 0)
        report_rows.append({
            "sport": row["sport"],
            "wins": wins,
            "losses": losses,
            "pushes": pushes,
            "settled": settled_count,
            "accuracy": wins / decided_count * 100 if decided_count else None,
            "roi": net_profit / settled_count * 100 if settled_count else None,
            "avg_ev": float(row["avg_ev"] or 0) * 100,
        })
        totals["wins"] += wins
        totals["losses"] += losses
        totals["pushes"] += pushes
        totals["settled"] += settled_count
        totals["net_profit"] += net_profit
    decided = totals["wins"] + totals["losses"]
    totals["accuracy"] = (
        totals["wins"] / decided * 100 if decided else None
    )
    totals["roi"] = (
        totals["net_profit"] / totals["settled"] * 100
        if totals["settled"] else None
    )
    return {"rows": report_rows, "totals": totals}


def get_model_accuracy_report():
    """Per-sport settled prediction accuracy and realized flat-stake ROI.

    Complements get_prediction_summary with the mean predicted EV, so the
    page can contrast what the model expected with what the line actually
    returned. Returns {"rows": [...], "totals": {...}}; accuracy is over
    decided predictions (wins + losses), ROI over all settled ones.
    """
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")

    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT
                    sport,
                    COUNT(*) FILTER (WHERE status = 'won') AS wins,
                    COUNT(*) FILTER (WHERE status = 'lost') AS losses,
                    COUNT(*) FILTER (WHERE status = 'push') AS pushes,
                    COALESCE(SUM(
                        CASE
                            WHEN status = 'won' THEN odds - 1
                            WHEN status = 'lost' THEN -1
                            ELSE 0
                        END
                    ), 0) AS net_profit,
                    COALESCE(AVG(ev), 0) AS avg_ev
                FROM predictions_history
                WHERE status IN ('won', 'lost', 'push')
                  AND sport != 'chess'
                GROUP BY sport
                ORDER BY sport
            """)
            rows = cur.fetchall()
    except Exception as e:
        logger.error("Ошибка при загрузке отчёта точности: %s", e)
        raise
    finally:
        conn.close()

    return _aggregate_accuracy_rows(rows)


def _current_season_start(sport):
    month = SEASON_START_MONTH.get(sport, 1)
    now = datetime.now(timezone.utc)
    year = now.year if now.month >= month else now.year - 1
    return datetime(year, month, 1, tzinfo=timezone.utc).date()
