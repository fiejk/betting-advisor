from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import (
    datetime,
    time as datetime_time,
    timedelta,
    timezone,
)
import logging
import math
from threading import Lock, local

import requests

import config
import tennis_provider
from espn_client import (
    ATHLETE_SPORTS,
    ESPN_LEAGUES,
    competitor_pair,
    event_competitions,
    fetch_events,
    is_preseason_event,
    is_supported_event,
    parse_utc_datetime,
    resolve_leagues,
)
from database import (
    add_match_results,
    get_last_collected_dates,
    get_team_recent_and_h2h,
    set_collected_through,
)


# Days re-checked on every refresh so late-postponed fixtures and
# results updated right after match day are still picked up.
HISTORY_OVERLAP_DAYS = 3
logger = logging.getLogger(__name__)


def _season_start_for_sport(sport, now=None):
    now = now or datetime.now(timezone.utc)
    season_start_month = config.SEASON_START_MONTH.get(sport, 1)
    season_start_year = (
        now.year if now.month >= season_start_month else now.year - 1
    )
    return datetime(
        season_start_year, season_start_month, 1, tzinfo=timezone.utc
    ).date()


def _season_start_for_league(league, now=None):
    """Season start honoring per-league calendar overrides (e.g. MLS)."""
    league_month = config.SEASON_START_MONTH_BY_LEAGUE.get(league)
    if league_month is None:
        return _season_start_for_sport(ESPN_LEAGUES[league]["sport"], now)
    now = now or datetime.now(timezone.utc)
    season_start_year = now.year if now.month >= league_month else now.year - 1
    return datetime(
        season_start_year, league_month, 1, tzinfo=timezone.utc
    ).date()


def _tennis_games_won(competitor):
    """Total games won by a tennis player, summed over set linescores."""
    linescores = competitor.get("linescores")
    if not isinstance(linescores, list) or not linescores:
        return None
    total = 0
    for line in linescores:
        if isinstance(line, dict):
            value = line.get("value")
        else:
            value = line
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if not math.isfinite(value) or value < 0:
            return None
        total += int(value)
    return total


def _parse_completed_competition(event, competition, league):
    sport = ESPN_LEAGUES[league]["sport"]
    use_athlete = sport in ATHLETE_SPORTS
    is_ufc = sport == "ufc"
    status = (competition.get("status") or event.get("status") or {}).get("type") or {}
    if not status.get("completed"):
        return None

    pair = competitor_pair(competition, use_athlete)
    if not pair:
        return None
    (home, home_name), (away, away_name) = pair
    if is_ufc:
        home_won = bool(home.get("winner"))
        away_won = bool(away.get("winner"))
        if not home_won and not away_won:
            home_score = away_score = 0
        else:
            home_score, away_score = int(home_won), int(away_won)
    elif sport == "tennis":
        home_score = _tennis_games_won(home)
        away_score = _tennis_games_won(away)
        home_won = bool(home.get("winner"))
        away_won = bool(away.get("winner"))
        if home_score is None or away_score is None or home_won == away_won:
            # Retired/walkover matches without a games breakdown are
            # unusable both for the Elo model and for the games totals.
            return None
        winner = "home" if home_won else "away"
    else:
        try:
            home_score = int(home["score"])
            away_score = int(away["score"])
        except (KeyError, TypeError, ValueError):
            return None

    if sport != "tennis":
        winner = (
            "home" if home_score > away_score else
            "away" if away_score > home_score else
            "draw"
        )
    date_value = competition.get("date") or event.get("date")
    if not isinstance(date_value, str):
        return None
    try:
        match_date = parse_utc_datetime(date_value).date()
    except (TypeError, ValueError):
        return None

    return (
        sport,
        datetime.combine(match_date, datetime_time.min, tzinfo=timezone.utc),
        home_name,
        away_name,
        home_score,
        away_score,
        winner,
        ESPN_LEAGUES[league]["league_name"],
    )


def _completed_results_for_range(
    league, range_start, today, session, failed_days=None,
):
    results = []
    failed_days = [] if failed_days is None else failed_days
    seen_event_ids = set()
    for event in (
        ev
        for d in range(0, (today - range_start).days + 1, 14)
        for ev in fetch_events(
            league,
            range_start + timedelta(days=d),
            min(range_start + timedelta(days=d + 13), today),
            session,
            failed_days=failed_days,
        )
    ):
        if not isinstance(event, dict):
            continue
        event_id = event.get("id")
        if event_id is not None:
            if event_id in seen_event_ids:
                continue
            seen_event_ids.add(event_id)
        if (
            not isinstance(event, dict)
            or not is_supported_event(league, event)
            or is_preseason_event(league, event)
        ):
            continue
        try:
            event_date = parse_utc_datetime(event["date"]).date()
        except (KeyError, TypeError, ValueError):
            continue
        # A tennis "event" is a whole tournament whose date is the
        # tournament start, so it may begin before the requested range
        # while its matches fall inside it; grouping-based events are
        # therefore not filtered by the event date here — each parsed
        # match below carries its own date.
        filters_by_event_date = (
            isinstance(event.get("competitions"), list)
            and bool(event["competitions"])
        )
        if (
            filters_by_event_date
            and (event_date < range_start or event_date > today)
        ):
            continue

        for competition in event_competitions(event):
            result = _parse_completed_competition(event, competition, league)
            if result is None:
                continue
            if result[1].date() < range_start or result[1].date() > today:
                continue
            results.append(result)
    return results


def _history_fetch_starts(leagues, now, today, progress):
    """Return (league, fetch_start) per league, honoring collection progress."""
    starts = []
    for league in leagues:
        season_start = _season_start_for_league(league, now)

        fetch_start = season_start
        last_collected = progress.get(league)
        if last_collected is not None and last_collected >= season_start:
            incremental_start = (
                last_collected - timedelta(days=HISTORY_OVERLAP_DAYS)
            )
            if incremental_start > season_start:
                fetch_start = incremental_start
        starts.append((league, fetch_start))
    return starts


def estimate_history_requests(enabled_leagues=None):
    """Estimate the ESPN requests needed to bring history up to date.

    Mirrors fetch_and_save_football_history: one request per 14-day
    window per league, starting after the last fully collected day.
    """
    leagues = resolve_leagues(None, enabled_leagues)
    now = datetime.now(timezone.utc)
    today = now.date()
    progress = get_last_collected_dates()
    total = 0
    for _, fetch_start in _history_fetch_starts(leagues, now, today, progress):
        days = max((today - fetch_start).days + 1, 1)
        total += math.ceil(days / 14)
    return total


def fetch_and_save_football_history(
    competition_code=None, enabled_leagues=None,
):
    """Fetch completed results for the current seasons of the allowed ESPN leagues."""
    leagues = resolve_leagues(competition_code, enabled_leagues)

    now = datetime.now(timezone.utc)
    today = now.date()
    # Already-collected matches are not re-fetched: each refresh only
    # downloads the days since the last fully collected one. The overlap
    # also re-checks recent days so late-postponed fixtures are picked up.
    request_tasks = _history_fetch_starts(
        leagues, now, today, get_last_collected_dates()
    )
    for league, fetch_start in request_tasks:
        logger.info(
            "Loading ESPN results for %s from %s", league, fetch_start
        )

    worker_sessions = local()
    opened_sessions = []
    sessions_lock = Lock()

    def fetch_league(task):
        league, range_start = task
        session = getattr(worker_sessions, "session", None)
        if session is None:
            session = requests.Session()
            worker_sessions.session = session
            with sessions_lock:
                opened_sessions.append(session)
        failed_days = []
        results = _completed_results_for_range(
            league, range_start, today, session, failed_days=failed_days
        )
        return league, range_start, results, len(failed_days)

    all_results = []
    seen = set()
    incomplete_leagues = {}
    completed_leagues = []
    try:
        with ThreadPoolExecutor(max_workers=8) as executor:
            futures = {
                executor.submit(fetch_league, task): task[0]
                for task in request_tasks
            }
            for future in as_completed(futures):
                league = futures[future]
                try:
                    _, range_start, results, failed_days = future.result()
                except Exception:
                    logger.exception(
                        "Unable to load ESPN history for %s", league
                    )
                    range_start = None
                    failed_days = 1
                    results = []
                for result in results:
                    key = (league, result[1], result[2], result[3])
                    if key not in seen:
                        seen.add(key)
                        all_results.append(result)
                if failed_days:
                    incomplete_leagues[league] = failed_days
                elif range_start is not None:
                    completed_leagues.append((league, today))
    finally:
        for session in opened_sessions:
            session.close()

    saved_count = add_match_results(all_results)
    logger.info("Saved %s new ESPN results", saved_count)
    for league, day in completed_leagues:
        set_collected_through(league, day)
    if incomplete_leagues:
        # Partial history silently poisons the prediction model, so the
        # caller (and through it the user) must learn about the gaps.
        detail = "; ".join(
            f"{league}: пропущено {days} дн."
            for league, days in sorted(incomplete_leagues.items())
        )
        raise RuntimeError(
            "История матчей загружена не полностью "
            f"(сохранено результатов: {saved_count}). {detail}. "
            "Повторите обновление."
        )
    return saved_count


if __name__ == "__main__":
    fetch_and_save_football_history()


# ---------------------------------------------------------------------------
# On-demand history for the event card («Последние матчи»)
# ---------------------------------------------------------------------------

# Сколько последних дней догружать при нехватке истории в БД.
CARD_HISTORY_DAYS_BACK = 10
# Минимум матчей у каждого участника, при котором догрузка не нужна.
CARD_HISTORY_MIN_RECENT = 7


def _espn_leagues_for_sport(sport, league_name=None):
    """ESPN-коды лиг спорта; при совпадении названия — только они."""
    exact = [
        code for code, meta in ESPN_LEAGUES.items()
        if meta["sport"] == sport and meta["league_name"] == league_name
    ]
    if exact:
        return exact
    return [
        code for code, meta in ESPN_LEAGUES.items()
        if meta["sport"] == sport
    ]


def fetch_and_save_espn_history(sport, league_name=None, days_back=None,
                                today=None):
    """Догрузить завершённые матчи ESPN за последние days_back дней.

    Используется карточкой события, когда в БД у участника меньше
    минимума матчей. Прогресс глобального сбора (collection_progress)
    не затрагивается: полный обход сезона по-прежнему перепроверит эти
    дни с перекрытием. Возвращает число новых сохранённых результатов.
    """
    days_back = days_back or CARD_HISTORY_DAYS_BACK
    today = today or datetime.now(timezone.utc).date()
    range_start = today - timedelta(days=max(1, int(days_back)) - 1)
    saved_total = 0
    session = requests.Session()
    try:
        for league in _espn_leagues_for_sport(sport, league_name):
            results = _completed_results_for_range(
                league, range_start, today, session
            )
            if results:
                saved_total += add_match_results(results)
    finally:
        session.close()
    return saved_total


def fetch_and_save_tennis_history(days_back=None, today=None):
    """Догрузить завершённые теннисные матчи Tennis Explorer.

    Источник расписания тенниса не отдаёт счёта завершённых игр через
    ESPN (пустые турниры-заглушки), поэтому история берётся со страниц
    «results» Tennis Explorer и сохраняется в match_history без
    дубликатов (ON CONFLICT DO NOTHING). Если Tennis Explorer недоступен
    — резервный источник BetExplorer (страховка на переезд TE).
    """
    days_back = days_back or CARD_HISTORY_DAYS_BACK
    today = today or datetime.now(timezone.utc).date()
    completed = tennis_provider.fetch_tennis_explorer_results(
        today, days_back=days_back
    )
    if not completed:
        try:
            completed = tennis_provider.fetch_betexplorer_tennis("results")
        except Exception:
            logger.exception("BetExplorer results fetch failed")
            completed = []
    if not completed:
        return 0
    rows = []
    for result in completed:
        home_sets, away_sets = result["home_sets"], result["away_sets"]
        rows.append((
            "tennis",
            result["match_date"],
            result["home_team"],
            result["away_team"],
            home_sets,
            away_sets,
            "home" if home_sets > away_sets else "away",
            result["league"],
        ))
    return add_match_results(rows)


def fetch_and_save_recent_history(sport, league_name=None, days_back=None,
                                  today=None):
    """Точечная догрузка истории для карточки (все виды спорта)."""
    if sport == "tennis":
        return fetch_and_save_tennis_history(
            days_back=days_back, today=today
        )
    return fetch_and_save_espn_history(
        sport, league_name=league_name, days_back=days_back, today=today
    )


def load_history_with_backfill(
    sport, home_team, away_team, league_name=None, limit=10,
    min_recent=None, days_back=None,
):
    """История карточки с автоматической догрузкой при нехватке.

    Сначала читается локальная БД. Если у кого-то из участников меньше
    min_recent сыгранных матчей, в фоне (вызывающий воркер) догружаются
    последние завершённые матчи — ESPN для командных видов спорта и
    UFC, страницы результатов Tennis Explorer для тенниса — и выборка
    повторяется. Поле ``notice`` честно объясняет, откуда история и
    почему её может быть меньше запрошенной.
    """
    min_recent = CARD_HISTORY_MIN_RECENT if min_recent is None else min_recent
    history = get_team_recent_and_h2h(sport, home_team, away_team, limit)
    notices = []
    if (
        len(history["home_recent"]) >= min_recent
        and len(history["away_recent"]) >= min_recent
    ):
        return history

    saved = 0
    fetch_error = None
    try:
        saved = fetch_and_save_recent_history(
            sport, league_name=league_name, days_back=days_back
        )
    except Exception as exc:
        fetch_error = exc
        logger.warning(
            "Догрузка истории %s/%s не удалась: %s",
            sport, league_name, exc,
        )
    if saved:
        # Новые результаты могли относиться и к другим парам — после
        # записи всегда перечитываем выборку.
        history = get_team_recent_and_h2h(sport, home_team, away_team, limit)
        notices.append(
            f"История догружена: +{saved} завершённых матчей."
        )
    elif fetch_error is not None:
        notices.append(
            "Догрузка истории недоступна "
            f"({type(fetch_error).__name__}): показаны данные из базы."
        )
    else:
        notices.append(
            "За последние дни новых завершённых матчей не найдено."
        )

    missing = []
    if len(history["home_recent"]) < min_recent:
        missing.append(home_team)
    if len(history["away_recent"]) < min_recent:
        missing.append(away_team)
    if missing:
        notices.append(
            "Найдено меньше {} матчей для: {}. История может быть "
            "неполной.".format(min_recent, ", ".join(missing))
        )
    history["notice"] = " ".join(notices)
    return history
