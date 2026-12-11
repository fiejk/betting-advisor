from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
import math
import re
from threading import Lock, local

import requests

import source_health
import tennis_provider
from database import prune_stale_data, save_current_matches, save_current_odds
from espn_client import (
    DEFAULT_HEADERS,
    ESPN_LEAGUES,
    competitor_names,
    fetch_events,
    is_supported_event,
    is_tbd_participant,
    parse_utc_datetime,
    resolve_leagues,
)


logger = logging.getLogger(__name__)

# ATP/WTA calendars are tournament-driven: draws appear weeks before the
# event, so a short window misses the next season's early rounds. Tennis
# keeps a 30-day floor even when a caller asks for a shorter window; the
# other leagues sweep two weeks, which is enough for their fixture lists
# without stretching one refresh to ~250 throttled ESPN requests.
DEFAULT_DAYS_AHEAD = 14
TENNIS_DAYS_AHEAD = 30
# ESPN does not return tennis events with participants (the schedule
# comes from Tennis Explorer), so ESPN tennis is only probed for
# today/tomorrow instead of a 30-day per-day sweep that burned ~60
# empty requests every refresh.
TENNIS_ESPN_PROBE_DAYS = 1


def _league_days_ahead(league_code, days_ahead):
    if ESPN_LEAGUES[league_code]["sport"] == "tennis":
        return max(days_ahead, TENNIS_DAYS_AHEAD)
    return days_ahead


def _espn_request_span(league_code, days_ahead):
    """Число посуточных ESPN-запросов для лиги в одном обновлении."""
    if ESPN_LEAGUES[league_code]["sport"] == "tennis":
        return min(days_ahead, TENNIS_ESPN_PROBE_DAYS) + 1
    return days_ahead + 1


def estimate_upcoming_odds_requests(
    enabled_leagues=None, days_ahead=DEFAULT_DAYS_AHEAD,
):
    """Estimate the ESPN requests of one odds refresh.

    Each league is fetched as one inclusive date range, which the shared
    client requests one day at a time: one request per day per league.
    Tennis leagues only probe today/tomorrow (see TENNIS_ESPN_PROBE_DAYS).
    """
    leagues = resolve_leagues(None, enabled_leagues)
    return sum(
        _espn_request_span(league_code, days_ahead)
        for league_code in leagues
    )


# ---------------------------------------------------------------------------
# Supplemental tennis schedule (Sofascore public feed).
#
# In December the main ATP/WTA tours are paused and ESPN's scoreboards come
# back empty, so the schedule (and the whole tennis section) goes dark even
# though Challengers and WTA 125 events are being played. This open,
# key-less JSON feed fills those gaps with a 3-day lookahead. It is strictly
# supplementary: any network failure, block page or schema surprise is
# logged and skipped — it must never break the ESPN collection run.
# ---------------------------------------------------------------------------
SOFA_TENNIS_SCHEDULE_URLS = (
    "https://api.sofascore.com/api/v1/sport/tennis/scheduled-events/{date}",
    # Mirror host: whichever endpoint the antibot filter lets through.
    "https://api.sofascore.app/api/v1/sport/tennis/scheduled-events/{date}",
)
SOFA_TENNIS_DAYS_AHEAD = 3
SOFA_TENNIS_REQUEST_TIMEOUT = 10
# Singles categories that map onto the app's ATP/WTA menu leagues.
SOFA_TENNIS_CATEGORY_LEAGUES = {
    "atp": "ATP",
    "atp challenger": "ATP",
    "wta": "WTA",
    "wta 125": "WTA",
}


def _sofa_tennis_league(event):
    """Menu league for a singles ATP/WTA/Challenger/125 event, else None."""
    tournament = event.get("tournament") or {}
    category = tournament.get("category") or {}
    category_name = str(category.get("name") or "").strip()
    league = SOFA_TENNIS_CATEGORY_LEAGUES.get(category_name.casefold())
    if league is None:
        return None
    haystack = " ".join((
        category_name,
        str(tournament.get("name") or ""),
        str(event.get("name") or ""),
    )).casefold()
    # Doubles ties and junior events have no place in the 2-way Elo model.
    if "doubles" in haystack or "juniors" in haystack or " u18" in haystack:
        return None
    return league


def _sofa_event_start(event):
    timestamp = event.get("startTimestamp")
    if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)):
        return None
    if not math.isfinite(timestamp):
        return None
    return datetime.fromtimestamp(timestamp, tz=timezone.utc)


# Запомненный статус блокировки Sofascore (HTTP 403) на текущую сессию
# процесса: после полной блокировки источник не долбится повторно.
_sofa_blocked_session = False

# Sofascore по умолчанию отключён: его антибот-фильтр стабильно
# отвечает HTTP 403, и каждый цикл обновления тратил время на заведомо
# пустые запросы. Источник остаётся в коде — его можно включить явно
# (когда блокировка снимется) вызовом set_sofascore_enabled(True).
_sofascore_enabled = False


def set_sofascore_enabled(enabled):
    """Включить/выключить запросы к Sofascore (по умолчанию выключен)."""
    global _sofascore_enabled
    _sofascore_enabled = bool(enabled)


def is_sofascore_enabled():
    return _sofascore_enabled


def fetch_sofa_tennis_events(days_ahead=SOFA_TENNIS_DAYS_AHEAD,
                             refreshed_at=None, session=None):
    """Raw Sofascore tennis events for the next days; [] on any failure."""
    global _sofa_blocked_session
    if _sofa_blocked_session:
        # Sofascore уже вернул блокировку (403) в этой сессии процесса —
        # не долбим его повторно пустыми запросами.
        return []
    if refreshed_at is None:
        refreshed_at = datetime.now(timezone.utc)
    events = []
    days_fetched = 0
    consecutive_failures = 0
    owns_session = session is None
    session = session or requests.Session()
    try:
        for offset in range(max(1, days_ahead)):
            day = (refreshed_at + timedelta(days=offset)).date()
            payload = None
            for url_template in SOFA_TENNIS_SCHEDULE_URLS:
                try:
                    response = session.get(
                        url_template.format(date=f"{day:%Y-%m-%d}"),
                        headers=DEFAULT_HEADERS,
                        timeout=SOFA_TENNIS_REQUEST_TIMEOUT,
                    )
                    response.raise_for_status()
                    payload = response.json()
                    break
                except (requests.RequestException, ValueError) as exc:
                    # A blocked or broken day shrinks the lookahead; it
                    # never fails the collection run.
                    logger.info(
                        "Sofascore tennis schedule for %s skipped: %s",
                        day, exc,
                    )
            if payload is None:
                consecutive_failures += 1
                if consecutive_failures >= 2:
                    # Два дня подряд без ответа ни от одного хоста —
                    # типичная картина 403-блокировки: оставшиеся дни
                    # вернут то же самое, прекращаем попытки.
                    break
                continue
            consecutive_failures = 0
            days_fetched += 1
            day_events = (
                payload.get("events") if isinstance(payload, dict) else None
            )
            if isinstance(day_events, list):
                events.extend(
                    event for event in day_events if isinstance(event, dict)
                )
    finally:
        if owns_session:
            session.close()
    if not days_fetched:
        # Every day on every host failed (Sofascore's antibot filter has
        # returned 403 since late 2025). Say so once at warning level so
        # the silent gap in the tennis schedule is diagnosable instead of
        # looking like an empty real-world calendar.
        logger.warning(
            "Sofascore tennis schedule unavailable: all %d day(s) failed "
            "on every host; the supplemental tennis feed contributed no "
            "matches this run.", max(1, days_ahead),
        )
        # Запоминаем блокировку на текущую сессию процесса.
        _sofa_blocked_session = True
    else:
        _sofa_blocked_session = False
    return events


def reset_sofa_session_state():
    """Сбросить запомненный статус блокировки Sofascore (для тестов)."""
    global _sofa_blocked_session
    _sofa_blocked_session = False


def _build_sofa_tennis_rows(events, refreshed_at):
    rows = []
    seen = set()
    for event in events:
        league = _sofa_tennis_league(event)
        if league is None:
            continue
        commence_time = _sofa_event_start(event)
        if commence_time is None or commence_time <= refreshed_at:
            continue
        home_team = str((event.get("homeTeam") or {}).get("name") or "").strip()
        away_team = str((event.get("awayTeam") or {}).get("name") or "").strip()
        if not home_team or not away_team:
            continue
        if is_tbd_participant(home_team) or is_tbd_participant(away_team):
            continue
        external_id = event.get("id")
        if external_id in (None, ""):
            continue
        external_id = f"sofa-{external_id}"[:100]
        key = (external_id, home_team, away_team)
        if key in seen:
            continue
        seen.add(key)
        rows.append((
            external_id,
            "tennis",
            league,
            commence_time,
            home_team,
            away_team,
            None,
            None,
            refreshed_at,
        ))
    return rows


def _tennis_dedupe_key(home_team, away_team, commence_time):
    # ESPN and Sofascore may disagree on home/away order, so the pair is
    # matched order-insensitively on the same UTC day.
    pair = tuple(sorted((home_team.casefold(), away_team.casefold())))
    return ("tennis", pair, commence_time.date())


def merge_sofa_tennis_rows(schedule_rows, sofa_rows):
    """Sofa rows not already covered by ESPN (same players, same day)."""
    seen = set()
    for row in schedule_rows:
        if row[1] == "tennis":
            seen.add(_tennis_dedupe_key(row[4], row[5], row[3]))
    merged = []
    for row in sofa_rows:
        key = _tennis_dedupe_key(row[4], row[5], row[3])
        if key in seen:
            continue
        seen.add(key)
        merged.append(row)
    return merged


def _build_tennis_provider_schedule_rows(matches, refreshed_at):
    """Строки расписания формата ESPN из матчей Tennis Explorer."""
    rows = []
    for match in matches or []:
        rows.append((
            str(match["external_event_id"]),
            "tennis",
            match["league"],
            match["match_date"],
            match["home_team"],
            match["away_team"],
            None,
            None,
            refreshed_at,
        ))
    return rows


def _build_tennis_provider_odds_rows(
    matches, refreshed_at, source_name=None, source_title=None,
):
    """Котировки теннисного aggregator-источника в формате current_odds.

    Это реальные отображаемые коэффициенты страницы, но без указания
    конторы — поэтому честная подпись источника, а не выдуманный
    букмекер. Линия moneyline: selection home/away, линия 0.0.
    По умолчанию — Tennis Explorer; BetExplorer передаёт свои
    source_name/source_title.
    """
    source_name = source_name or tennis_provider.SOURCE_NAME
    source_title = source_title or tennis_provider.SOURCE_TITLE
    rows = []
    for match in matches or []:
        home_price = match.get("odds_home")
        away_price = match.get("odds_away")
        for selection, price in (
            ("home", home_price),
            ("away", away_price),
        ):
            if price is None or price <= 1.0:
                continue
            rows.append((
                str(match["external_event_id"]),
                "tennis",
                match["match_date"],
                match["home_team"],
                match["away_team"],
                source_name,
                source_title,
                "moneyline",
                0.0,
                selection,
                float(price),
                refreshed_at,
                match["league"],
            ))
    return rows


def _american_to_decimal(value):
    if value is None or isinstance(value, bool):
        return None

    text = str(value).strip().upper()
    if text in {"EVEN", "EV"}:
        return 2.0

    try:
        price = float(text)
    except ValueError:
        return None
    if not math.isfinite(price) or price == 0:
        return None

    if text.startswith(("+", "-")) or abs(price) >= 100:
        decimal_odds = 1 + (price / 100 if price > 0 else 100 / abs(price))
    else:
        decimal_odds = price

    return decimal_odds if decimal_odds > 1 else None


def _latest_quote(side_data):
    if not isinstance(side_data, dict):
        return None, _american_to_decimal(side_data)

    for timing in ("close", "open"):
        quote = side_data.get(timing)
        if isinstance(quote, dict):
            price = _american_to_decimal(quote.get("odds"))
            if price is not None:
                return quote.get("line"), price

    price = _american_to_decimal(side_data.get("odds"))
    return side_data.get("line"), price


def _parse_line(value):
    if value is None:
        return None
    match = re.search(r"[-+]?\d+(?:\.\d+)?", str(value))
    if not match:
        return None
    try:
        line = float(match.group())
    except ValueError:
        return None
    return line if math.isfinite(line) else None


def _parse_team_line(value):
    if not isinstance(value, str):
        return None
    match = re.search(
        r"\b([A-Z0-9]{2,5})\s+([+-]?\d+(?:\.\d+)?|EVEN|EV)\b",
        value,
        re.IGNORECASE,
    )
    if not match:
        return None
    return match.group(1).upper(), match.group(2).upper()


def _team_selection(abbreviation, home_abbreviation, away_abbreviation):
    if not abbreviation:
        return None
    if abbreviation.upper() == str(home_abbreviation or "").upper():
        return "home"
    if abbreviation.upper() == str(away_abbreviation or "").upper():
        return "away"
    return None


def _competitor_abbreviations(competition):
    abbreviations = {}
    for competitor in competition.get("competitors") or []:
        if not isinstance(competitor, dict):
            continue
        side = competitor.get("homeAway")
        team = competitor.get("team") or {}
        abbreviation = team.get("abbreviation")
        if side in {"home", "away"} and abbreviation:
            abbreviations[side] = str(abbreviation)
    return abbreviations.get("home"), abbreviations.get("away")


def _market_quotes(
    odds,
    sport=None,
    home_abbreviation=None,
    away_abbreviation=None,
):
    quotes = []
    keep_unpriced_lines = sport in {"hockey", "basketball"}

    moneyline = odds.get("moneyline") or {}
    details = odds.get("details")
    details_pick = _parse_team_line(details)
    details_price = None
    details_selection = None
    if details_pick:
        details_selection = _team_selection(
            details_pick[0], home_abbreviation, away_abbreviation
        )
        details_price = _american_to_decimal(details_pick[1])
        if details_pick[1] not in {"EVEN", "EV"}:
            try:
                if abs(float(details_pick[1])) < 100:
                    details_price = None
            except ValueError:
                details_price = None

    if isinstance(moneyline, dict):
        for selection in ("home", "draw", "away"):
            _, price = _latest_quote(moneyline.get(selection))
            if price is None and selection in {"home", "away"}:
                side = odds.get(f"{selection}TeamOdds") or {}
                if isinstance(side, dict):
                    price = _american_to_decimal(
                        side.get("moneyLine") or side.get("moneyline")
                    )
            if (
                price is None
                and selection in {"home", "away"}
                and selection == details_selection
            ):
                price = details_price
            if selection == "draw" and price is None:
                price = _american_to_decimal(
                    (odds.get("drawOdds") or {}).get("moneyLine")
                )
            if price is not None:
                quotes.append(("moneyline", 0.0, selection, price))

    total = odds.get("total") or {}
    if isinstance(total, dict):
        for selection in ("over", "under"):
            raw_line, price = _latest_quote(total.get(selection))
            line = _parse_line(raw_line)
            if line is None:
                line = _parse_line(odds.get("overUnder"))
            if line is not None and (price is not None or keep_unpriced_lines):
                quotes.append(("total", abs(line), selection, price))

    spread = odds.get("pointSpread") or odds.get("spread") or {}
    spread_lines = {}
    spread_prices = {}
    if isinstance(spread, dict) and any(
        selection in spread for selection in ("home", "away")
    ):
        for selection in ("home", "away"):
            side_data = spread.get(selection)
            if isinstance(side_data, dict):
                raw_line, price = _latest_quote(side_data)
            else:
                raw_line, price = side_data, None
            line = _parse_line(raw_line)
            if line is not None:
                spread_lines[selection] = line
            spread_prices[selection] = price
    else:
        raw_line, generic_price = (
            _latest_quote(spread) if isinstance(spread, dict)
            else (spread, None)
        )
        line = _parse_line(raw_line)
        team_line = _parse_team_line(raw_line) or details_pick
        side = None
        if team_line:
            parsed_detail_line = _parse_line(team_line[1])
            if parsed_detail_line is not None and abs(parsed_detail_line) < 100:
                if line is None or math.isclose(abs(line), abs(parsed_detail_line)):
                    line = parsed_detail_line
                    side = _team_selection(
                        team_line[0], home_abbreviation, away_abbreviation
                    )
        if line is not None and abs(line) < 100:
            side = side or "home"
            opposite = "away" if side == "home" else "home"
            spread_lines[side] = line
            spread_lines[opposite] = -line
            spread_prices[side] = generic_price
            spread_prices[opposite] = None

    if len(spread_lines) == 1:
        selection, line = next(iter(spread_lines.items()))
        opposite = "away" if selection == "home" else "home"
        spread_lines[opposite] = -line
        spread_prices.setdefault(opposite, None)
    for selection in ("home", "away"):
        line = spread_lines.get(selection)
        price = spread_prices.get(selection)
        if line is not None and (price is not None or keep_unpriced_lines):
            quotes.append(("spread", line, selection, price))

    return quotes


def _competitor_names(competition, sport):
    return competitor_names(competition, sport)


def _fighter_record(competitor):
    for record in competitor.get("records") or []:
        if not isinstance(record, dict):
            continue
        if record.get("name") == "overall" or record.get("type") == "total":
            summary = record.get("summary")
            return str(summary) if summary is not None else None
    return None


def _build_odds_rows(events, refreshed_at, league="soccer/eng.1"):
    rows = []
    seen = set()
    league_data = ESPN_LEAGUES[league]

    for event in events:
        if not isinstance(event, dict) or not is_supported_event(league, event):
            continue
        try:
            event_id = str(event["id"])
            commence_time = parse_utc_datetime(event["date"])
            competitions = event["competitions"]
        except (KeyError, TypeError, ValueError):
            continue

        if (
            commence_time <= refreshed_at
            or not isinstance(competitions, list)
            or not competitions
        ):
            continue

        for competition in competitions:
            if not isinstance(competition, dict):
                continue
            home_team, away_team = _competitor_names(
                competition, league_data["sport"]
            )
            if not home_team or not away_team:
                continue
            home_abbreviation, away_abbreviation = _competitor_abbreviations(
                competition
            )

            competition_id = str(competition.get("id") or event_id)
            competition_odds = competition.get("odds")
            if not competition_odds and league_data["sport"] != "ufc":
                competition_odds = event.get("odds")
            for odds in competition_odds or []:
                if not isinstance(odds, dict):
                    continue
                provider = odds.get("provider") or {}
                if not isinstance(provider, dict):
                    continue
                bookmaker_name = provider.get("displayName") or provider.get("name")
                bookmaker_key = provider.get("id") or bookmaker_name
                if not bookmaker_name or not bookmaker_key:
                    continue

                for market_type, market_line, selection, price in _market_quotes(
                    odds,
                    league_data["sport"],
                    home_abbreviation,
                    away_abbreviation,
                ):
                    key = (
                        competition_id,
                        str(bookmaker_key),
                        market_type,
                        market_line,
                        selection,
                    )
                    if key in seen:
                        continue
                    seen.add(key)

                    rows.append((
                        competition_id,
                        league_data["sport"],
                        commence_time,
                        home_team,
                        away_team,
                        str(bookmaker_key)[:100],
                        str(bookmaker_name)[:100],
                        market_type,
                        market_line,
                        selection,
                        price,
                        refreshed_at,
                        league_data["league_name"],
                    ))

    return rows


def _build_schedule_rows(events, refreshed_at, league):
    rows = []
    league_data = ESPN_LEAGUES[league]
    seen = set()
    for event in events:
        if not isinstance(event, dict) or not is_supported_event(league, event):
            continue
        competitions = event.get("competitions")
        if not isinstance(competitions, list):
            continue
        for competition in competitions:
            if not isinstance(competition, dict):
                continue
            date_value = competition.get("date") or event.get("date")
            if not isinstance(date_value, str):
                continue
            try:
                commence_time = parse_utc_datetime(date_value)
            except (TypeError, ValueError):
                continue
            if commence_time <= refreshed_at:
                continue
            home_team, away_team = _competitor_names(
                competition, league_data["sport"]
            )
            external_event_id = competition.get("id") or event.get("id")
            if not external_event_id or not home_team or not away_team:
                continue
            home_record = None
            away_record = None
            if league_data["sport"] == "ufc":
                fighters = [
                    competitor
                    for competitor in competition.get("competitors") or []
                    if isinstance(competitor, dict)
                    and (competitor.get("athlete") or {}).get("displayName")
                ]
                fighters.sort(key=lambda item: item.get("order", 0))
                if len(fighters) >= 2:
                    home_record = _fighter_record(fighters[0])
                    away_record = _fighter_record(fighters[1])
            key = (str(external_event_id), home_team, away_team)
            if key in seen:
                continue
            seen.add(key)
            rows.append((
                str(external_event_id),
                league_data["sport"],
                league_data["league_name"],
                commence_time,
                home_team,
                away_team,
                home_record,
                away_record,
                refreshed_at,
            ))
    return rows


def _fetch_events(league, event_date, session=None, end_date=None,
                  failed_days=None):
    """Compatibility wrapper for an ESPN date range, defaulting to one day."""
    return fetch_events(
        league, event_date, end_date, session, limit=1000,
        failed_days=failed_days,
    )


def fetch_and_save_upcoming_odds(days_ahead=DEFAULT_DAYS_AHEAD, league=None,
                                 enabled_leagues=None,
                                 progress_callback=None):
    """Fetch upcoming odds from the allowlisted leagues and save decimal prices.

    ``progress_callback`` — необязательный колбэк для живого статуса в GUI:
    вызывается из рабочего потока с коротким текстом о завершении каждой
    лиги и о переходе между теннисными источниками.
    """
    if not 1 <= days_ahead <= 31:
        raise ValueError("Период обновления должен быть от 1 до 31 дня.")

    def report(text):
        if progress_callback is None:
            return
        try:
            progress_callback(text)
        except Exception:
            # Прогресс — вспомогательный сигнал: сбой GUI-колбэка не
            # должен прерывать сбор линии.
            logger.debug("Progress callback failed", exc_info=True)

    leagues = resolve_leagues(league, enabled_leagues)

    refreshed_at = datetime.now(timezone.utc)
    today = refreshed_at.date()
    requests_to_make = [
        (league_code, today, today + timedelta(days=_espn_request_span(
            league_code, days_ahead
        ) - 1))
        for league_code in leagues
    ]
    events_by_league = {league_code: [] for league_code in leagues}
    worker_sessions = local()
    opened_sessions = []
    sessions_lock = Lock()

    def fetch_event(task):
        league_code, start_date, end_date = task
        session = getattr(worker_sessions, "session", None)
        if session is None:
            session = requests.Session()
            worker_sessions.session = session
            with sessions_lock:
                opened_sessions.append(session)
        failed_days = []
        events = _fetch_events(
            league_code, start_date, session, end_date,
            failed_days=failed_days,
        )
        return league_code, events, len(failed_days)

    incomplete_leagues = {}
    league_total = len(requests_to_make)
    league_labels = {
        league_code: ESPN_LEAGUES[league_code]["league_name"]
        for league_code in leagues
    }
    # Tennis Explorer (основной источник тенниса) грузится параллельно
    # с ESPN-сбором: его ~30 последовательных запросов иначе добавляли
    # бы десятки секунд поверх ESPN-фазы.
    te_future = None
    te_executor = None
    if any(
        league_code in {"tennis/atp", "tennis/wta"} for league_code in leagues
    ):
        tennis_days = _league_days_ahead("tennis/atp", days_ahead)
        report("Теннис: Tennis Explorer…")
        te_executor = ThreadPoolExecutor(max_workers=1)
        te_future = te_executor.submit(
            tennis_provider.fetch_tennis_explorer_matches,
            today,
            days_ahead=tennis_days,
        )
    try:
        with ThreadPoolExecutor(max_workers=8) as executor:
            futures = {
                executor.submit(fetch_event, task): task[0]
                for task in requests_to_make
            }
            for done, future in enumerate(as_completed(futures), start=1):
                league_code = futures[future]
                try:
                    _, events, failed_days = future.result()
                except Exception:
                    logger.exception(
                        "Unable to load upcoming ESPN events for %s",
                        league_code,
                    )
                    events = []
                    failed_days = 1
                if failed_days:
                    incomplete_leagues[league_code] = failed_days
                events_by_league[league_code].extend(events)
                report(
                    f"Линия: {league_labels[league_code]} "
                    f"({done}/{league_total})"
                )
    finally:
        for session in opened_sessions:
            session.close()
        if te_executor is not None:
            te_executor.shutdown(wait=False)

    schedule_rows = []
    odds_rows = []
    sofa_rows = []
    for league_code in leagues:
        schedule_rows.extend(_build_schedule_rows(
            events_by_league[league_code], refreshed_at, league_code
        ))
        odds_rows.extend(_build_odds_rows(
            events_by_league[league_code], refreshed_at, league_code
        ))

    if any(
        league_code in {"tennis/atp", "tennis/wta"} for league_code in leagues
    ):
        # Fallback-цепочка тенниса: ESPN (основной) → Sofascore (403
        # с конца 2026 года, остаётся для совместимости) → Tennis
        # Explorer (альтернативный). Все источники пробуются, строки
        # дедуплицируются: первая пара «игроки+день» выигрывает.
        espn_tennis_rows = [
            row for row in schedule_rows if row[1] == "tennis"
        ]
        if any(
            league_code in {"tennis/atp", "tennis/wta"}
            and league_code not in incomplete_leagues
            for league_code in leagues
        ):
            source_health.record(
                source_health.ESPN_TENNIS,
                ok=True,
                http_status=200,
                events_fetched=len(espn_tennis_rows),
                note=(
                    "матчей пока нет (межсезонье/турнир не начался)"
                    if not espn_tennis_rows else None
                ),
            )
        else:
            source_health.record(
                source_health.ESPN_TENNIS,
                ok=False,
                note="дни расписания ESPN не получены",
            )

        # Tennis Explorer был запущен параллельно с ESPN-сбором —
        # забираем готовый результат (fetch возвращает [] при сбоях).
        if te_future is not None:
            te_matches = te_future.result()
        else:
            te_matches = tennis_provider.fetch_tennis_explorer_matches(
                today, days_ahead=tennis_days
            )
        te_schedule_rows = _build_tennis_provider_schedule_rows(
            te_matches, refreshed_at
        )
        if te_matches:
            source_health.record(
                source_health.TENNIS_EXPLORER,
                ok=True,
                http_status=200,
                events_fetched=len(te_matches),
                matches_saved=len(te_schedule_rows),
            )
        else:
            source_health.record(
                source_health.TENNIS_EXPLORER,
                ok=False,
                note="расписание не получено",
            )

        # Sofascore по умолчанию отключён (стабильный HTTP 403): без
        # явного включения запросы не делаются, а панель здоровья
        # показывает честную причину, а не «пустое расписание».
        sofa_rows = []
        if is_sofascore_enabled():
            report("Теннис: Sofascore…")
            try:
                sofa_rows = _build_sofa_tennis_rows(
                    fetch_sofa_tennis_events(refreshed_at=refreshed_at),
                    refreshed_at,
                )
                if sofa_rows:
                    source_health.record(
                        source_health.SOFASCORE,
                        ok=True,
                        events_fetched=len(sofa_rows),
                    )
                else:
                    source_health.record(
                        source_health.SOFASCORE,
                        ok=False,
                        note="расписание пустое или доступ заблокирован",
                    )
            except Exception:
                # The supplemental feed must never break the ESPN run.
                logger.exception(
                    "Sofascore tennis schedule supplement failed"
                )
                source_health.record(
                    source_health.SOFASCORE,
                    ok=False,
                    note="ошибка запроса к Sofascore",
                )
        else:
            report("Теннис: Sofascore отключён…")
            source_health.record(
                source_health.SOFASCORE,
                ok=False,
                note="отключён по умолчанию (403)",
            )
        if sofa_rows:
            schedule_rows = schedule_rows + merge_sofa_tennis_rows(
                schedule_rows, sofa_rows
            )

        # merge_sofa_tennis_rows возвращает только не покрытые строки —
        # их нужно ДОБАВИТЬ к расписанию, а не заменить им его.
        schedule_rows = schedule_rows + merge_sofa_tennis_rows(
            schedule_rows, te_schedule_rows
        )
        # Коэффициенты Tennis Explorer сохраняются только для матчей,
        # которые реально попали в расписание (не задублированы ESPN).
        kept_ids = {row[0] for row in schedule_rows if row[1] == "tennis"}
        kept_matches = [
            match for match in te_matches
            if match["external_event_id"] in kept_ids
        ]
        odds_rows.extend(_build_tennis_provider_odds_rows(
            kept_matches, refreshed_at
        ))

        # Резервный источник: если Tennis Explorer не дал расписание,
        # пробуем BetExplorer (страховка на переезд TE, без API-ключа).
        if not te_matches:
            report("Теннис: BetExplorer (резерв)…")
            try:
                be_matches = tennis_provider.fetch_betexplorer_tennis(
                    "schedule"
                )
            except Exception:
                logger.exception("BetExplorer schedule fetch failed")
                be_matches = []
            be_schedule_rows = _build_tennis_provider_schedule_rows(
                be_matches, refreshed_at
            )
            if be_matches:
                source_health.record(
                    source_health.BETEXPLORER,
                    ok=True,
                    http_status=200,
                    events_fetched=len(be_matches),
                    matches_saved=len(be_schedule_rows),
                )
            else:
                source_health.record(
                    source_health.BETEXPLORER,
                    ok=False,
                    note="резервное расписание не получено",
                )
            schedule_rows = schedule_rows + merge_sofa_tennis_rows(
                schedule_rows, be_schedule_rows
            )
            be_kept_ids = {
                row[0] for row in schedule_rows if row[1] == "tennis"
            }
            be_kept_matches = [
                match for match in be_matches
                if match["external_event_id"] in be_kept_ids
            ]
            odds_rows.extend(_build_tennis_provider_odds_rows(
                be_kept_matches,
                refreshed_at,
                source_name=tennis_provider.SOURCE_NAME_BETEXPLORER,
                source_title=tennis_provider.SOURCE_TITLE_BETEXPLORER,
            ))

    # Диагностика UFC: расписание есть, линии ещё нет — это не
    # ошибка источника, а ожидание публикации коэффициентов.
    # Работает независимо от того, запрашивался ли теннис.
    ufc_matches = sum(1 for row in schedule_rows if row[1] == "ufc")
    ufc_odds = sum(1 for row in odds_rows if row[1] == "ufc")
    if ufc_matches:
        source_health.record(
            source_health.UFC_ODDS,
            ok=True,
            events_fetched=ufc_matches,
            lines_fetched=ufc_odds,
            note=(
                "ожидается публикация коэффициентов"
                if not ufc_odds else None
            ),
        )

    save_current_matches(schedule_rows)
    total_saved = save_current_odds(odds_rows)
    try:
        prune_stale_data()
    except Exception:
        # Pruning is housekeeping; a failure here must not discard the
        # freshly collected schedule and odds.
        logger.exception("Pruning stale odds rows failed")

    logger.info("Updated %s ESPN odds records", total_saved)
    if incomplete_leagues:
        # A silently missing day empties the schedule for that date; the
        # caller (and through it the user) must learn about the gaps.
        detail = "; ".join(
            f"{league}: пропущено {days} дн."
            for league, days in sorted(incomplete_leagues.items())
        )
        raise RuntimeError(
            "Коэффициенты загружены не полностью "
            f"(записей сохранено: {total_saved}). {detail}. "
            "Повторите обновление."
        )
    return total_saved


if __name__ == "__main__":
    fetch_and_save_upcoming_odds()
