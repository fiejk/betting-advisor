# database.py
import atexit
from datetime import date, datetime, time as datetime_time, timezone
from functools import lru_cache
import logging
import re
from threading import Lock

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from config import DB_CONFIG, SEASON_START_MONTH


logger = logging.getLogger(__name__)

_CONNECTION_POOL = None
_POOL_LOCK = Lock()


class _PooledConnection:
    def __init__(self, pool, connection):
        self._pool = pool
        self._connection = connection
        self._returned = False

    def __getattr__(self, name):
        return getattr(self._connection, name)

    def close(self):
        if not self._returned:
            try:
                # Transactions are managed explicitly by callers
                # (commit before close); a connection closed with an
                # open transaction is rolled back so partial work is
                # never committed implicitly.
                self._connection.rollback()
            except Exception:
                # The connection is broken; returning it to the pool
                # lets the pool detect and discard it.
                pass
            finally:
                self._pool.putconn(self._connection)
                self._returned = True


def _utc_datetime(value):
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, date):
        return datetime.combine(value, datetime_time.min, tzinfo=timezone.utc)
    raise TypeError("Database timestamps must be dates or datetimes.")


def _get_connection_pool():
    global _CONNECTION_POOL
    with _POOL_LOCK:
        if _CONNECTION_POOL is None:
            pool = ConnectionPool(
                conninfo="",
                kwargs={**DB_CONFIG, "row_factory": dict_row},
                min_size=1,
                max_size=8,
                timeout=5,
                open=False,
            )
            try:
                pool.open(wait=True, timeout=5)
            except Exception:
                pool.close()
                raise
            _CONNECTION_POOL = pool
        return _CONNECTION_POOL


def get_connection():
    """Get a checked-out connection from the reusable PostgreSQL pool."""
    try:
        pool = _get_connection_pool()
        return _PooledConnection(pool, pool.getconn(timeout=5))
    except Exception as e:
        logger.error("Ошибка подключения к БД: %s", e)
        return None


def close_connection_pool():
    """Close the shared pool when the application is shutting down."""
    global _CONNECTION_POOL
    with _POOL_LOCK:
        pool = _CONNECTION_POOL
        _CONNECTION_POOL = None
    if pool is not None:
        pool.close()


atexit.register(close_connection_pool)


def _current_season_start(sport):
    month = SEASON_START_MONTH.get(sport, 1)
    now = datetime.now(timezone.utc)
    year = now.year if now.month >= month else now.year - 1
    return datetime(year, month, 1, tzinfo=timezone.utc).date()

def _migration_1_create_tables(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS match_history (
            id SERIAL PRIMARY KEY,
            sport VARCHAR(50) NOT NULL,
            league_name VARCHAR(150) NOT NULL DEFAULT 'Unknown',
            match_date DATE NOT NULL,
            home_team VARCHAR(100) NOT NULL,
            away_team VARCHAR(100) NOT NULL,
            home_score INT,
            away_score INT,
            winner VARCHAR(100)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS current_odds (
            id SERIAL PRIMARY KEY,
            external_event_id VARCHAR(100),
            sport VARCHAR(50) NOT NULL,
            league_name VARCHAR(150) NOT NULL DEFAULT 'Unknown',
            match_date TIMESTAMP NOT NULL,
            home_team VARCHAR(100) NOT NULL,
            away_team VARCHAR(100) NOT NULL,
            bookmaker_key VARCHAR(100) NOT NULL,
            bookmaker VARCHAR(100) NOT NULL,
            market_type VARCHAR(20) NOT NULL DEFAULT 'moneyline',
            market_line DOUBLE PRECISION NOT NULL DEFAULT 0,
            selection VARCHAR(20) NOT NULL DEFAULT 'home',
            odds FLOAT,
            home_odds FLOAT,
            away_odds FLOAT,
            draw_odds FLOAT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            last_updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS current_matches (
            external_event_id VARCHAR(100) NOT NULL,
            sport VARCHAR(50) NOT NULL,
            league_name VARCHAR(150) NOT NULL,
            match_date TIMESTAMP NOT NULL,
            home_team VARCHAR(100) NOT NULL,
            away_team VARCHAR(100) NOT NULL,
            home_record VARCHAR(40),
            away_record VARCHAR(40),
            event_url VARCHAR(255),
            last_updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (sport, external_event_id)
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS predictions_history (
            id BIGSERIAL PRIMARY KEY,
            sport VARCHAR(50) NOT NULL,
            league_name VARCHAR(150) NOT NULL DEFAULT 'Unknown',
            external_event_id VARCHAR(100),
            match_date TIMESTAMP NOT NULL,
            home_team VARCHAR(100) NOT NULL,
            away_team VARCHAR(100) NOT NULL,
            market_type VARCHAR(20) NOT NULL,
            market_line DOUBLE PRECISION NOT NULL DEFAULT 0,
            selection VARCHAR(20) NOT NULL,
            outcome VARCHAR(100) NOT NULL,
            bookmaker VARCHAR(100) NOT NULL,
            odds DOUBLE PRECISION NOT NULL,
            model_prob DOUBLE PRECISION NOT NULL,
            ev DOUBLE PRECISION NOT NULL,
            status VARCHAR(12) NOT NULL DEFAULT 'pending',
            actual_home_score INT,
            actual_away_score INT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            settled_at TIMESTAMPTZ
        )
    """)


def _migration_2_upgrade_legacy_schema(cur):
    cur.execute("""
        ALTER TABLE match_history
        ADD COLUMN IF NOT EXISTS league_name VARCHAR(150)
        NOT NULL DEFAULT 'Unknown'
    """)
    cur.execute("""
        ALTER TABLE current_odds
        ADD COLUMN IF NOT EXISTS league_name VARCHAR(150)
        NOT NULL DEFAULT 'Unknown'
    """)
    cur.execute("""
        ALTER TABLE current_matches
        ADD COLUMN IF NOT EXISTS home_record VARCHAR(40)
    """)
    cur.execute("""
        ALTER TABLE current_matches
        ADD COLUMN IF NOT EXISTS away_record VARCHAR(40)
    """)
    cur.execute("""
        ALTER TABLE current_odds
        ADD COLUMN IF NOT EXISTS external_event_id VARCHAR(100)
    """)
    cur.execute("""
        ALTER TABLE current_odds
        ADD COLUMN IF NOT EXISTS last_updated_at TIMESTAMPTZ
        NOT NULL DEFAULT CURRENT_TIMESTAMP
    """)
    cur.execute("""
        ALTER TABLE current_odds
        ADD COLUMN IF NOT EXISTS bookmaker_key VARCHAR(100)
    """)
    cur.execute("""
        UPDATE current_odds
        SET bookmaker_key = bookmaker
        WHERE bookmaker_key IS NULL
    """)
    cur.execute("""
        ALTER TABLE current_odds
        ALTER COLUMN bookmaker_key SET NOT NULL
    """)
    cur.execute("""
        ALTER TABLE current_odds
        ALTER COLUMN bookmaker TYPE VARCHAR(100)
    """)
    cur.execute("""
        ALTER TABLE current_odds
        ADD COLUMN IF NOT EXISTS market_type VARCHAR(20)
        NOT NULL DEFAULT 'moneyline'
    """)
    cur.execute("""
        ALTER TABLE current_odds
        ADD COLUMN IF NOT EXISTS market_line DOUBLE PRECISION
        NOT NULL DEFAULT 0
    """)
    cur.execute("""
        ALTER TABLE current_odds
        ADD COLUMN IF NOT EXISTS selection VARCHAR(20)
        NOT NULL DEFAULT 'home'
    """)
    cur.execute("""
        ALTER TABLE current_odds
        ADD COLUMN IF NOT EXISTS odds FLOAT
    """)
    cur.execute("""
        UPDATE current_odds
        SET odds = home_odds
        WHERE market_type = 'moneyline'
          AND selection = 'home'
          AND odds IS NULL
          AND home_odds IS NOT NULL
    """)
    cur.execute("DROP INDEX IF EXISTS uq_current_odds_event_bookmaker")
    for selection, legacy_column in (
        ("draw", "draw_odds"),
        ("away", "away_odds"),
    ):
        cur.execute(f"""
            INSERT INTO current_odds (
                external_event_id, sport, match_date, home_team, away_team,
                bookmaker_key, bookmaker, market_type, market_line,
                selection, odds, last_updated_at
            )
            SELECT
                source.external_event_id, source.sport, source.match_date,
                source.home_team, source.away_team, source.bookmaker_key,
                source.bookmaker, 'moneyline', 0, %s,
                source.{legacy_column}, source.last_updated_at
            FROM current_odds AS source
            WHERE source.market_type = 'moneyline'
              AND source.selection = 'home'
              AND source.{legacy_column} IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1
                  FROM current_odds AS existing
                  WHERE existing.sport = source.sport
                    AND (
                        (
                            source.external_event_id IS NOT NULL
                            AND existing.external_event_id =
                                source.external_event_id
                        )
                        OR (
                            source.external_event_id IS NULL
                            AND existing.external_event_id IS NULL
                            AND existing.match_date = source.match_date
                            AND existing.home_team = source.home_team
                            AND existing.away_team = source.away_team
                        )
                    )
                    AND existing.bookmaker_key = source.bookmaker_key
                    AND existing.market_type = 'moneyline'
                    AND existing.market_line = 0
                    AND existing.selection = %s
              )
        """, (selection, selection))
    cur.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_current_odds_market_quote
        ON current_odds (
            sport, external_event_id, bookmaker_key,
            market_type, market_line, selection
        )
    """)
    cur.execute("""
        ALTER TABLE predictions_history
        ADD COLUMN IF NOT EXISTS league_name VARCHAR(150)
        NOT NULL DEFAULT 'Unknown'
    """)
    cur.execute("DROP INDEX IF EXISTS uq_prediction_event_market")
    cur.execute("""
        CREATE UNIQUE INDEX uq_prediction_event_market
        ON predictions_history (
            sport, league_name, external_event_id,
            market_type, market_line, selection
        )
        WHERE external_event_id IS NOT NULL
    """)
    cur.execute("DROP INDEX IF EXISTS uq_prediction_fixture_market")
    cur.execute("""
        CREATE UNIQUE INDEX uq_prediction_fixture_market
        ON predictions_history (
            sport, league_name, match_date, home_team, away_team,
            market_type, market_line, selection
        )
        WHERE external_event_id IS NULL
    """)


def _migration_3_deduplicate_match_history(cur):
    cur.execute("""
        DELETE FROM match_history a
        USING match_history b
        WHERE a.id > b.id
          AND (
              a.sport, a.league_name, a.match_date, a.home_team, a.away_team
          ) = (
              b.sport, b.league_name, b.match_date, b.home_team, b.away_team
          )
    """)
    cur.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_match_history
        ON match_history (
            sport, league_name, match_date, home_team, away_team
        )
    """)


def _migration_4_utc_timestamps_and_lookup_indexes(cur):
    for table, column in (
        ("match_history", "match_date"),
        ("current_odds", "match_date"),
        ("current_odds", "created_at"),
        ("current_matches", "match_date"),
        ("predictions_history", "match_date"),
    ):
        cur.execute(f"""
            ALTER TABLE {table}
            ALTER COLUMN {column} TYPE TIMESTAMPTZ
            USING {column}::timestamp AT TIME ZONE 'UTC'
        """)

    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_match_history_sport_match_date
        ON match_history (sport, match_date)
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


def _migration_5_deduplicate_legacy_odds(cur):
    # Legacy quotes stored with external_event_id IS NULL could never be
    # updated by ON CONFLICT (NULL != NULL): every refresh appended new
    # rows. Deduplicate them, then pin uniqueness with a partial index
    # so upserts by the legacy conflict target are well-defined.
    cur.execute("""
        DELETE FROM current_odds a
        USING current_odds b
        WHERE a.id > b.id
          AND a.external_event_id IS NULL
          AND b.external_event_id IS NULL
          AND (a.sport, a.bookmaker_key, a.match_date, a.home_team,
               a.away_team, a.market_type, a.market_line, a.selection)
            = (b.sport, b.bookmaker_key, b.match_date, b.home_team,
               b.away_team, b.market_type, b.market_line, b.selection)
    """)
    cur.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_current_odds_legacy_quote
        ON current_odds (
            sport, bookmaker_key, match_date, home_team, away_team,
            market_type, market_line, selection
        )
        WHERE external_event_id IS NULL
    """)


def _migration_6_collection_progress(cur):
    # Tracks through which date each ESPN league's completed-results
    # history has been fully collected, so refreshes only download the
    # new days instead of re-sweeping the whole season.
    cur.execute("""
        CREATE TABLE IF NOT EXISTS collection_progress (
            league_code VARCHAR(100) PRIMARY KEY,
            collected_through DATE NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)


def _migration_7_event_urls(cur):
    # Web page of the source event (e.g. a Lichess broadcast round) so
    # the event card can offer a link back to the live stream.
    cur.execute("""
        ALTER TABLE current_matches
        ADD COLUMN IF NOT EXISTS event_url VARCHAR(255)
    """)


_SCHEMA_MIGRATIONS = (
    (1, _migration_1_create_tables),
    (2, _migration_2_upgrade_legacy_schema),
    (3, _migration_3_deduplicate_match_history),
    (4, _migration_4_utc_timestamps_and_lookup_indexes),
    (5, _migration_5_deduplicate_legacy_odds),
    (6, _migration_6_collection_progress),
    (7, _migration_7_event_urls),
)


def init_db():
    """Create the version table and apply each pending migration once."""
    conn = get_connection()
    if not conn:
        return False

    try:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS schema_version (
                    version INTEGER PRIMARY KEY,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cur.execute("LOCK TABLE schema_version IN EXCLUSIVE MODE")
            cur.execute("""
                SELECT COALESCE(MAX(version), 0) AS version
                FROM schema_version
            """)
            current_version = cur.fetchone()["version"]
            latest_version = _SCHEMA_MIGRATIONS[-1][0]
            if current_version > latest_version:
                raise RuntimeError(
                    f"Версия схемы БД {current_version} новее поддерживаемой "
                    f"{latest_version}."
                )

            for version, migration in _SCHEMA_MIGRATIONS:
                if version <= current_version:
                    continue
                migration(cur)
                cur.execute(
                    "INSERT INTO schema_version (version) VALUES (%s::integer)",
                    (version,),
                )
                current_version = version

        conn.commit()
        logger.info("Схема базы данных готова (версия %s).", current_version)
        return True
    except Exception as e:
        logger.error("Ошибка при инициализации схемы базы данных: %s", e)
        conn.rollback()
        return False
    finally:
        conn.close()
def add_match_result(
    sport, match_date, home_team, away_team, home_score, away_score,
    league_name="Unknown",
):
    """Добавляет результат прошедшего матча в историю."""
    # Определяем победителя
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
                VALUES (
                    %s::text, %s::text, %s::timestamptz, %s::text,
                    %s::text, %s::integer, %s::integer, %s::text
                )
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
                VALUES (%s::text, %s::date, CURRENT_TIMESTAMP)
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
                    selection, odds, last_updated_at, league_name
                )
                VALUES (
                    %s::text, %s::text, %s::timestamptz, %s::text, %s::text,
                    %s::text, %s::text, %s::text, %s::double precision,
                    %s::text, %s::double precision, %s::timestamptz, %s::text
                )
                ON CONFLICT {target}
                DO UPDATE SET
                    match_date = EXCLUDED.match_date,
                    home_team = EXCLUDED.home_team,
                    away_team = EXCLUDED.away_team,
                    bookmaker = EXCLUDED.bookmaker,
                    odds = EXCLUDED.odds,
                    last_updated_at = EXCLUDED.last_updated_at,
                    league_name = EXCLUDED.league_name
            """
            if identified_rows:
                cur.executemany(
                    upsert_sql.format(target="""
                        (
                            sport, external_event_id, bookmaker_key,
                            market_type, market_line, selection
                        )
                    """),
                    identified_rows,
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
                    legacy_rows,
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
                VALUES (
                    %s::text, %s::text, %s::text, %s::timestamptz,
                    %s::text, %s::text, %s::text, %s::text,
                    %s::text, %s::timestamptz
                )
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

    try:
        with conn.cursor() as cur:
            deleted = {}
            for table in ("current_matches", "current_odds"):
                cur.execute(f"""
                    DELETE FROM {table}
                    WHERE match_date < CURRENT_TIMESTAMP
                          - (%s::integer * INTERVAL '1 day')
                """, (keep_days,))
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

    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT external_event_id, sport, league_name, match_date,
                       home_team, away_team, home_record, away_record,
                       event_url, last_updated_at
                FROM current_matches
                WHERE (
                    match_date >= CURRENT_TIMESTAMP
                    -- Chess rounds start hours before their last games,
                    -- so already-started live games must stay visible.
                    OR (sport = 'chess'
                        AND match_date >= CURRENT_TIMESTAMP - INTERVAL '12 hours')
                )
                  AND (%s::text IS NULL OR sport = %s::text)
                  AND (%s::text IS NULL OR league_name = %s::text)
                ORDER BY match_date ASC, league_name ASC
                LIMIT %s
            """, (sport, sport, league_name, league_name, limit))
            return cur.fetchall()
    except Exception as e:
        logger.error("Ошибка при загрузке расписания: %s", e)
        raise
    finally:
        conn.close()


def _require_initialized_pool():
    """Refuse to serve chess form lookups without a live pool.

    Form is an enhancement to the Elo model, so it must never trigger a
    cold pool open: when the database is unreachable that open blocks
    for the full pool timeout on every call. An initialized pool means
    the application is already talking to the database.
    """
    if _CONNECTION_POOL is None:
        raise ConnectionError("Пул соединений к базе данных не инициализирован.")


def get_chess_player_form(player, last_n=5):
    """W/D/L of a chess player over their last games in match_history.

    Returns {"wins", "draws", "losses", "games"} or None when the
    player has no stored games; orientation-aware, so a win is counted
    regardless of playing white or black.
    """
    _require_initialized_pool()
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")

    try:
        with conn.cursor() as cur:
            cur.execute("""
                WITH player_games AS (
                    SELECT winner,
                           lower(trim(home_team)) = lower(trim(%s)) AS is_home
                    FROM match_history
                    WHERE sport = 'chess'
                      AND (lower(trim(home_team)) = lower(trim(%s))
                           OR lower(trim(away_team)) = lower(trim(%s)))
                    ORDER BY match_date DESC, id DESC
                    LIMIT %s
                )
                SELECT
                    COUNT(*) AS games,
                    COUNT(*) FILTER (
                        WHERE winner = CASE WHEN is_home
                            THEN 'home' ELSE 'away' END
                    ) AS wins,
                    COUNT(*) FILTER (WHERE winner = 'draw') AS draws,
                    COUNT(*) FILTER (
                        WHERE winner = CASE WHEN is_home
                            THEN 'away' ELSE 'home' END
                    ) AS losses
                FROM player_games
            """, (player, player, player, last_n))
            row = cur.fetchone()
            if not row or not row["games"]:
                return None
            return {
                "wins": row["wins"],
                "draws": row["draws"],
                "losses": row["losses"],
                "games": row["games"],
            }
    except Exception as e:
        logger.error("Ошибка при загрузке формы шахматиста: %s", e)
        raise
    finally:
        conn.close()


def get_chess_h2h_series(home_player, away_player, last_n=10):
    """Game score in the personal series between two chess players.

    Returns {"home_wins", "away_wins", "draws", "games"} over the last
    mutual games, oriented to the current fixture, or None when the
    players have never met in stored history.
    """
    _require_initialized_pool()
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")

    try:
        with conn.cursor() as cur:
            cur.execute("""
                WITH series_games AS (
                    SELECT winner,
                           lower(trim(home_team)) = lower(trim(%s)) AS is_home
                    FROM match_history
                    WHERE sport = 'chess'
                      AND ((lower(trim(home_team)) = lower(trim(%s))
                            AND lower(trim(away_team)) = lower(trim(%s)))
                        OR (lower(trim(home_team)) = lower(trim(%s))
                            AND lower(trim(away_team)) = lower(trim(%s))))
                    ORDER BY match_date DESC, id DESC
                    LIMIT %s
                )
                SELECT
                    COUNT(*) AS games,
                    COUNT(*) FILTER (
                        WHERE winner = CASE WHEN is_home
                            THEN 'home' ELSE 'away' END
                    ) AS home_wins,
                    COUNT(*) FILTER (
                        WHERE winner = CASE WHEN is_home
                            THEN 'away' ELSE 'home' END
                    ) AS away_wins,
                    COUNT(*) FILTER (WHERE winner = 'draw') AS draws
                FROM series_games
            """, (
                home_player, home_player, away_player,
                away_player, home_player, last_n,
            ))
            row = cur.fetchone()
            if not row or not row["games"]:
                return None
            return {
                "home_wins": row["home_wins"],
                "away_wins": row["away_wins"],
                "draws": row["draws"],
                "games": row["games"],
            }
    except Exception as e:
        logger.error("Ошибка при загрузке серии матча: %s", e)
        raise
    finally:
        conn.close()


def get_team_recent_and_h2h(sport, home_team, away_team, limit=5):
    """Return each team's recent played games and recent head-to-head games."""
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")

    normalized_matches = """
        WITH normalized_matches AS (
            SELECT
                id,
                match_date,
                home_team,
                away_team,
                home_score,
                away_score,
                regexp_replace(
                    lower(trim(home_team)),
                    '[[:space:]]+(fc|afc)[.]?$',
                    ''
                ) AS home_team_key,
                regexp_replace(
                    lower(trim(away_team)),
                    '[[:space:]]+(fc|afc)[.]?$',
                    ''
                ) AS away_team_key
            FROM match_history
            WHERE sport = %s
              AND home_score IS NOT NULL
              AND away_score IS NOT NULL
              AND match_date <= CURRENT_TIMESTAMP
        )
    """
    team_key_sql = """
        regexp_replace(
            lower(trim(%s)),
            '[[:space:]]+(fc|afc)[.]?$',
            ''
        )
    """
    recent_sql = normalized_matches + f"""
        SELECT
            match_date,
            home_team,
            away_team,
            home_score,
            away_score,
            CASE WHEN home_team_key = {team_key_sql}
                 THEN 'home' ELSE 'away' END AS team_side
        FROM normalized_matches
        WHERE home_team_key = {team_key_sql}
           OR away_team_key = {team_key_sql}
        ORDER BY match_date DESC, id DESC
        LIMIT %s
    """
    h2h_sql = normalized_matches + f"""
        SELECT
            match_date,
            home_team,
            away_team,
            home_score,
            away_score,
            home_team_key = {team_key_sql} AS home_team_is_home
        FROM normalized_matches
        WHERE (
            home_team_key = {team_key_sql}
            AND away_team_key = {team_key_sql}
        ) OR (
            home_team_key = {team_key_sql}
            AND away_team_key = {team_key_sql}
        )
        ORDER BY match_date DESC, id DESC
        LIMIT %s
    """
    # The two h2h branches above look identical but bind mirrored
    # parameters: (home, away) for the first team, then (away, home).
    # Params order: sport, is_home_marker, branch1, branch2, limit.

    try:
        with conn.cursor() as cur:
            cur.execute(recent_sql, (
                sport, home_team, home_team, home_team, limit,
            ))
            home_recent = cur.fetchall()
            cur.execute(recent_sql, (
                sport, away_team, away_team, away_team, limit,
            ))
            away_recent = cur.fetchall()
            cur.execute(h2h_sql, (
                sport, home_team, home_team, away_team, away_team, home_team,
                limit,
            ))
            head_to_head = cur.fetchall()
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


def get_upcoming_odds(sport, limit=500):
    """Возвращает ближайшие сохраненные котировки для выбранного спорта."""
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")

    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT odds_row.sport, odds_row.match_date, odds_row.home_team,
                       odds_row.away_team, odds_row.external_event_id,
                       odds_row.bookmaker, odds_row.last_updated_at,
                       odds_row.bookmaker_key, odds_row.market_type,
                       odds_row.market_line, odds_row.selection, odds_row.odds,
                       odds_row.league_name, fixture.home_record,
                       fixture.away_record
                FROM current_odds AS odds_row
                LEFT JOIN current_matches AS fixture
                  ON fixture.sport = odds_row.sport
                 AND fixture.external_event_id = odds_row.external_event_id
                WHERE odds_row.sport = %s::text
                  AND odds_row.match_date >=
                      CURRENT_TIMESTAMP
                  AND odds_row.odds IS NOT NULL
                ORDER BY odds_row.match_date ASC, odds_row.market_type ASC,
                         odds_row.market_line ASC, odds_row.bookmaker ASC,
                         odds_row.selection ASC
                LIMIT %s
            """, (sport, limit))
            return cur.fetchall()
    except Exception as e:
        logger.error("Ошибка при загрузке коэффициентов: %s", e)
        raise
    finally:
        conn.close()


def _team_stats_key(team_name):
    return re.sub(
        r"\s+(fc|afc)\.?$",
        "",
        " ".join(str(team_name).strip().casefold().split()),
    )


@lru_cache(maxsize=32)
def _load_team_goal_stats(sport, league_name, season_start):
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")

    try:
        with conn.cursor() as cur:
            cur.execute("""
                WITH completed_matches AS (
                    SELECT
                        regexp_replace(
                            lower(trim(home_team)),
                            '[[:space:]]+(fc|afc)[.]?$',
                            ''
                        ) AS home_team_key,
                        regexp_replace(
                            lower(trim(away_team)),
                            '[[:space:]]+(fc|afc)[.]?$',
                            ''
                        ) AS away_team_key,
                        home_score,
                        away_score
                    FROM match_history
                    WHERE sport = %s::text
                      AND match_date >= (%s::date::timestamp AT TIME ZONE 'UTC')
                      AND (%s::text IS NULL OR league_name = %s::text)
                      AND home_score IS NOT NULL
                      AND away_score IS NOT NULL
                ),
                league_stats AS (
                    SELECT
                        AVG(home_score)::double precision AS league_home_avg,
                        AVG(away_score)::double precision AS league_away_avg,
                        STDDEV_POP(home_score)::double precision AS league_home_stddev,
                        STDDEV_POP(away_score)::double precision AS league_away_stddev
                    FROM completed_matches
                ),
                team_splits AS (
                    SELECT
                        home_team_key AS team_key,
                        'home'::text AS venue,
                        COUNT(*) AS match_count,
                        AVG(home_score)::double precision AS goals_for_avg,
                        AVG(away_score)::double precision AS goals_against_avg,
                        STDDEV_POP(home_score)::double precision AS goals_for_stddev,
                        STDDEV_POP(away_score)::double precision AS goals_against_stddev
                    FROM completed_matches
                    GROUP BY home_team_key
                    UNION ALL
                    SELECT
                        away_team_key AS team_key,
                        'away'::text AS venue,
                        COUNT(*) AS match_count,
                        AVG(away_score)::double precision AS goals_for_avg,
                        AVG(home_score)::double precision AS goals_against_avg,
                        STDDEV_POP(away_score)::double precision AS goals_for_stddev,
                        STDDEV_POP(home_score)::double precision AS goals_against_stddev
                    FROM completed_matches
                    GROUP BY away_team_key
                )
                SELECT
                    team_splits.team_key,
                    team_splits.venue,
                    team_splits.match_count,
                    team_splits.goals_for_avg,
                    team_splits.goals_against_avg,
                    team_splits.goals_for_stddev,
                    team_splits.goals_against_stddev,
                    league_stats.league_home_avg,
                    league_stats.league_away_avg,
                    league_stats.league_home_stddev,
                    league_stats.league_away_stddev
                FROM team_splits
                CROSS JOIN league_stats
            """, (sport, season_start, league_name, league_name))
            rows = cur.fetchall()
            if not rows:
                return None

            league_averages = {
                key: rows[0][key]
                for key in (
                    "league_home_avg",
                    "league_away_avg",
                    "league_home_stddev",
                    "league_away_stddev",
                )
            }
            teams = {}
            for row in rows:
                teams.setdefault(row["team_key"], {})[row["venue"]] = {
                    key: row[key]
                    for key in (
                        "match_count",
                        "goals_for_avg",
                        "goals_against_avg",
                        "goals_for_stddev",
                        "goals_against_stddev",
                    )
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
                WITH participants AS (
                    SELECT
                        regexp_replace(lower(trim(home_team)),
                            '[[:space:]]+(fc|afc)[.]?$', '') AS team_key,
                        CASE WHEN winner = 'home' THEN 1 ELSE 0 END AS won
                    FROM match_history
                    WHERE sport = %s::text
                      AND match_date >= (%s::date::timestamp AT TIME ZONE 'UTC')
                      AND (%s::text IS NULL OR league_name = %s::text)
                    UNION ALL
                    SELECT
                        regexp_replace(lower(trim(away_team)),
                            '[[:space:]]+(fc|afc)[.]?$', '') AS team_key,
                        CASE WHEN winner = 'away' THEN 1 ELSE 0 END AS won
                    FROM match_history
                    WHERE sport = %s::text
                      AND match_date >= (%s::date::timestamp AT TIME ZONE 'UTC')
                      AND (%s::text IS NULL OR league_name = %s::text)
                )
                SELECT
                    team_key,
                    COUNT(*) AS match_count,
                    SUM(won) AS wins
                FROM participants
                GROUP BY team_key
            """, (
                sport, season_start, league_name, league_name,
                sport, season_start, league_name, league_name,
            ))
            return {
                row["team_key"]: {
                    "match_count": row["match_count"],
                    "wins": row["wins"] or 0,
                }
                for row in cur.fetchall()
            }
    except Exception as e:
        logger.error("Ошибка при загрузке статистики бойцов: %s", e)
        raise
    finally:
        conn.close()


def clear_team_stats_cache():
    """Clear season-level aggregates after history changes or before analysis."""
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
                SELECT home_team, away_team, winner
                FROM match_history
                WHERE sport = 'tennis'
                  AND match_date >= (%s::date::timestamp AT TIME ZONE 'UTC')
                  AND (%s::text IS NULL OR league_name = %s::text)
                  AND winner IN ('home', 'away')
                ORDER BY match_date ASC, id ASC
            """, (season_start, league_name, league_name))
            return [
                (row["home_team"], row["away_team"], row["winner"] == "home")
                for row in cur.fetchall()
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
                        odds, model_prob, ev
                    )
                    VALUES (
                        %s::text, %s::text, %s::text, %s::timestamptz,
                        %s::text, %s::text, %s::text, %s::double precision,
                        %s::text, %s::text, %s::text, %s::double precision,
                        %s::double precision, %s::double precision
                    )
                    ON CONFLICT DO NOTHING
                    RETURNING id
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
                    float(signal["ev"]),
                ))
                if cur.fetchone():
                    saved_count += 1
        conn.commit()
        return saved_count
    except Exception as e:
        conn.rollback()
        logger.error("Ошибка при сохранении прогнозов: %s", e)
        raise
    finally:
        conn.close()


def settle_predictions(sport):
    """Settle pending predictions against completed results in match_history."""
    conn = get_connection()
    if not conn:
        raise ConnectionError("Не удалось подключиться к базе данных.")

    try:
        with conn.cursor() as cur:
            cur.execute("""
                WITH team_aliases(short_name, canonical) AS (
                    VALUES
                        ('man utd', 'manchester united'),
                        ('man united', 'manchester united'),
                        ('manchester utd', 'manchester united'),
                        ('spurs', 'tottenham hotspur'),
                        ('tottenham', 'tottenham hotspur'),
                        ('wolves', 'wolverhampton wanderers'),
                        ('wolverhampton', 'wolverhampton wanderers')
                ),
                raw_results AS (
                    SELECT
                        id,
                        sport,
                        league_name,
                        match_date,
                        home_score,
                        away_score,
                        regexp_replace(
                            regexp_replace(
                                LOWER(TRIM(home_team)),
                                '\\s+',
                                ' ',
                                'g'
                            ),
                            '[[:space:]]+(fc|afc)[.]?$',
                            ''
                        ) AS raw_home_team_key,
                        regexp_replace(
                            regexp_replace(
                                LOWER(TRIM(away_team)),
                                '\\s+',
                                ' ',
                                'g'
                            ),
                            '[[:space:]]+(fc|afc)[.]?$',
                            ''
                        ) AS raw_away_team_key
                    FROM match_history
                    WHERE sport = %s::text
                      AND home_score IS NOT NULL
                      AND away_score IS NOT NULL
                ),
                canonical_results AS (
                    SELECT
                        result.id,
                        result.sport,
                        result.league_name,
                        result.match_date,
                        result.home_score,
                        result.away_score,
                        COALESCE(home_alias.canonical, result.raw_home_team_key)
                            AS home_team_key,
                        COALESCE(away_alias.canonical, result.raw_away_team_key)
                            AS away_team_key
                    FROM raw_results AS result
                    LEFT JOIN team_aliases AS home_alias
                      ON home_alias.short_name = result.raw_home_team_key
                    LEFT JOIN team_aliases AS away_alias
                      ON away_alias.short_name = result.raw_away_team_key
                ),
                normalized_results AS (
                    SELECT DISTINCT ON (
                        sport, league_name,
                        (match_date AT TIME ZONE 'UTC')::date,
                        home_team_key,
                        away_team_key
                    )
                        id,
                        sport,
                        league_name,
                        (match_date AT TIME ZONE 'UTC')::date AS match_date,
                        home_score,
                        away_score,
                        home_team_key,
                        away_team_key
                    FROM canonical_results
                    ORDER BY sport, league_name,
                             (match_date AT TIME ZONE 'UTC')::date,
                             home_team_key, away_team_key, id DESC
                ),
                raw_predictions AS (
                    SELECT
                        id,
                        sport,
                        league_name,
                        (match_date AT TIME ZONE 'UTC')::date AS match_date,
                        market_type,
                        market_line,
                        selection,
                        regexp_replace(
                            regexp_replace(
                                LOWER(TRIM(home_team)),
                                '\\s+',
                                ' ',
                                'g'
                            ),
                            '[[:space:]]+(fc|afc)[.]?$',
                            ''
                        ) AS raw_home_team_key,
                        regexp_replace(
                            regexp_replace(
                                LOWER(TRIM(away_team)),
                                '\\s+',
                                ' ',
                                'g'
                            ),
                            '[[:space:]]+(fc|afc)[.]?$',
                            ''
                        ) AS raw_away_team_key
                    FROM predictions_history
                    WHERE sport = %s::text
                      AND status = 'pending'
                ),
                normalized_predictions AS (
                    SELECT
                        prediction.id,
                        prediction.sport,
                        prediction.league_name,
                        prediction.match_date,
                        prediction.market_type,
                        prediction.market_line,
                        prediction.selection,
                        COALESCE(home_alias.canonical, prediction.raw_home_team_key)
                            AS home_team_key,
                        COALESCE(away_alias.canonical, prediction.raw_away_team_key)
                            AS away_team_key
                    FROM raw_predictions AS prediction
                    LEFT JOIN team_aliases AS home_alias
                      ON home_alias.short_name = prediction.raw_home_team_key
                    LEFT JOIN team_aliases AS away_alias
                      ON away_alias.short_name = prediction.raw_away_team_key
                ),
                resolved AS (
                    SELECT
                        prediction.id,
                        prediction.market_type,
                        prediction.market_line,
                        prediction.selection,
                        result.home_score,
                        result.away_score
                    FROM normalized_predictions AS prediction
                    JOIN normalized_results AS result
                      ON result.sport = prediction.sport
                     AND result.league_name = prediction.league_name
                     AND result.match_date = prediction.match_date
                     AND result.home_team_key = prediction.home_team_key
                     AND result.away_team_key = prediction.away_team_key
                    WHERE (
                        prediction.market_type = 'moneyline'
                        AND prediction.selection IN ('home', 'draw', 'away')
                    ) OR (
                        prediction.market_type = 'total'
                        AND prediction.selection IN ('over', 'under')
                    ) OR (
                        prediction.market_type = 'spread'
                        AND prediction.selection IN ('home', 'away')
                    )
                )
                UPDATE predictions_history AS prediction
                SET status = CASE
                        WHEN resolved.market_type = 'moneyline'
                          AND (
                            (resolved.selection = 'home'
                             AND resolved.home_score > resolved.away_score)
                            OR (resolved.selection = 'draw'
                             AND resolved.home_score = resolved.away_score)
                            OR (resolved.selection = 'away'
                             AND resolved.home_score < resolved.away_score)
                          ) THEN 'won'
                        WHEN resolved.market_type = 'total'
                          AND resolved.home_score + resolved.away_score
                              = resolved.market_line THEN 'push'
                        WHEN resolved.market_type = 'total'
                          AND (
                            (resolved.selection = 'over'
                             AND resolved.home_score + resolved.away_score
                                 > resolved.market_line)
                            OR (resolved.selection = 'under'
                             AND resolved.home_score + resolved.away_score
                                 < resolved.market_line)
                          ) THEN 'won'
                        WHEN resolved.market_type = 'spread'
                          AND (
                            (resolved.selection = 'home'
                             AND abs(
                                 resolved.home_score + resolved.market_line
                                 - resolved.away_score
                             ) <= 1e-9)
                            OR (resolved.selection = 'away'
                             AND abs(
                                 resolved.away_score + resolved.market_line
                                 - resolved.home_score
                             ) <= 1e-9)
                          ) THEN 'push'
                        WHEN resolved.market_type = 'spread'
                          AND (
                            (resolved.selection = 'home'
                             AND resolved.home_score + resolved.market_line
                                 > resolved.away_score)
                            OR (resolved.selection = 'away'
                             AND resolved.away_score + resolved.market_line
                                 > resolved.home_score)
                          ) THEN 'won'
                        ELSE 'lost'
                    END,
                    actual_home_score = resolved.home_score,
                    actual_away_score = resolved.away_score,
                    settled_at = CURRENT_TIMESTAMP
                FROM resolved
                WHERE prediction.id = resolved.id
                  AND prediction.status = 'pending'
            """, (sport, sport))
            settled_count = cur.rowcount
        conn.commit()
        return settled_count
    except Exception as e:
        conn.rollback()
        logger.error("Ошибка при расчете результатов прогнозов: %s", e)
        raise
    finally:
        conn.close()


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
                WHERE sport = %s::text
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
    """Build the accuracy report body from grouped SQL rows."""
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
