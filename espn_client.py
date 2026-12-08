import logging
import math
import time
from datetime import datetime, timedelta, timezone
from threading import Lock

import requests

import source_health

API_URL = "https://site.api.espn.com/apis/site/v2/sports/{league}/scoreboard"
ESPN_LEAGUES = {
    "soccer/eng.1": {
        "sport": "football",
        "league_name": "Англия. Премьер-лига",
    },
    "soccer/ita.1": {
        "sport": "football",
        "league_name": "Италия. Серия А",
    },
    "soccer/ita.coppa_italia": {
        "sport": "football",
        "league_name": "Италия. Кубок",
    },
    "soccer/esp.1": {
        "sport": "football",
        "league_name": "Испания. Ла Лига",
    },
    "soccer/esp.copa_del_rey": {
        "sport": "football",
        "league_name": "Испания. Кубок Испании",
    },
    "soccer/ger.1": {
        "sport": "football",
        "league_name": "Германия. Бундеслига",
    },
    "soccer/fra.1": {
        "sport": "football",
        "league_name": "Франция. Лига 1",
    },
    "soccer/ned.1": {
        "sport": "football",
        "league_name": "Нидерланды. Эредивизи",
    },
    "soccer/por.1": {
        "sport": "football",
        "league_name": "Португалия. Примейра",
    },
    "soccer/usa.1": {
        "sport": "football",
        "league_name": "США. MLS",
    },
    "hockey/nhl": {
        "sport": "hockey",
        "league_name": "NHL",
    },
    # Дополнительные хоккейные турниры 5.8.0. Каждый slug проверен
    # живым запросом к scoreboard (HTTP 200 + непустой фид событий с
    # датами, участниками и счетами завершённых матчей). Слаги, которые
    # ESPN отвечает HTTP 400 (федеративные лиги вне scoreboards API),
    # сознательно не подключены: ahl, khl, shl, liiga, del, echl,
    # champions-hockey-league, hockey-world-championship, world-juniors,
    # spengler-cup, czech-extraliga и т.п. — их добавление ломало бы
    # сбор (каждый день сезона давал бы HTTP 400) и засоряло бы логи.
    "hockey/mens-college-hockey": {
        "sport": "hockey",
        "league_name": "США. NCAA. Мужчины",
    },
    "hockey/womens-college-hockey": {
        "sport": "hockey",
        "league_name": "США. NCAA. Женщины",
    },
    "hockey/olympics-mens-ice-hockey": {
        "sport": "hockey",
        "league_name": "Олимпиада. Мужчины",
    },
    "hockey/olympics-womens-ice-hockey": {
        "sport": "hockey",
        "league_name": "Олимпиада. Женщины",
    },
    "basketball/nba": {
        "sport": "basketball",
        "league_name": "NBA",
    },
    "mma/ufc": {
        "sport": "ufc",
        "league_name": "UFC",
    },
    "tennis/atp": {
        "sport": "tennis",
        "league_name": "ATP",
    },
    "tennis/wta": {
        "sport": "tennis",
        "league_name": "WTA",
    },
}

_MAX_ATTEMPTS = 4
_INITIAL_BACKOFF_SECONDS = 0.5
# A season sweep issues one request per day per league; spacing request
# starts out across all worker threads keeps the total rate polite and
# makes HTTP 429 responses from ESPN much less likely. 0.06s keeps a
# full ~260-request line refresh near ~16-18s (verified live without
# HTTP 429); 429s themselves are retried with backoff.
_MIN_REQUEST_INTERVAL_SECONDS = 0.06
_RETRY_AFTER_CAP_SECONDS = 120.0
_request_spacing_lock = Lock()
_last_request_started_at = 0.0
logger = logging.getLogger(__name__)

# A browser-like User-Agent and JSON Accept header reduce the chance of
# ESPN's antibot filter answering with HTTP 403.
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}


def resolve_leagues(competition_code=None, enabled_leagues=None):
    """Leagues to collect: an explicit code, the allowlist, or all."""
    if competition_code:
        if competition_code not in ESPN_LEAGUES:
            raise ValueError(
                "Разрешены только турниры ESPN из списка проекта: "
                f"{competition_code}"
            )
        return [competition_code]
    if enabled_leagues is None:
        return list(ESPN_LEAGUES)
    enabled = set(enabled_leagues)
    return [code for code in ESPN_LEAGUES if code in enabled]


def is_supported_event(league, event):
    """Exclude non-UFC series exposed under ESPN's combined MMA league."""
    event_name = str(event.get("name") or "").casefold()
    return league != "mma/ufc" or "contender series" not in event_name


def is_preseason_event(league, event):
    """Identify NHL/NBA preseason events from ESPN's season metadata."""
    if league not in {"hockey/nhl", "basketball/nba"}:
        return False

    season = event.get("season")
    season_type = season.get("type") if isinstance(season, dict) else None
    if season_type is None:
        season_type = event.get("seasonType")

    if isinstance(season_type, dict):
        if str(season_type.get("id") or "").strip() == "1":
            return True
        descriptors = " ".join(
            str(season_type.get(key) or "")
            for key in ("name", "slug", "abbreviation")
        )
        return "preseason" in descriptors.casefold()

    return str(season_type or "").strip().casefold() in {
        "1",
        "preseason",
        "pre-season",
    }


def is_tbd_participant(name):
    return isinstance(name, str) and name.strip().casefold() == "tbd"


def parse_utc_datetime(value):
    if not isinstance(value, str):
        raise ValueError("ESPN event date must be a string")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def event_competitions(event):
    competitions = event.get("competitions")
    if isinstance(competitions, list) and competitions:
        return [
            competition
            for competition in competitions
            if isinstance(competition, dict)
        ]
    # Tennis tournaments expose their matches under groupings
    # (singles/doubles draws) instead of a competitions list. Doubles
    # pairs are not supported by the single-participant model.
    grouped = []
    for grouping in event.get("groupings") or []:
        if not isinstance(grouping, dict):
            continue
        grouping_type = grouping.get("grouping") or {}
        if "doubles" in str(grouping_type.get("slug") or "").casefold():
            continue
        grouped.extend(
            competition
            for competition in grouping.get("competitions") or []
            if isinstance(competition, dict)
        )
    return grouped


ATHLETE_SPORTS = {"ufc", "mma", "tennis"}


def competitor_pair(competition, use_athlete=False):
    """Return ESPN competitor objects with their normalized participant names."""
    competitors = competition.get("competitors")
    if not isinstance(competitors, list):
        return None

    parsed = []
    for competitor in competitors:
        if not isinstance(competitor, dict):
            continue
        person = (
            competitor.get("athlete")
            if use_athlete
            else competitor.get("team")
        )
        name = person.get("displayName") if isinstance(person, dict) else None
        if name and not is_tbd_participant(name):
            parsed.append((competitor, name))

    if len(parsed) < 2:
        return None
    if use_athlete:
        parsed.sort(key=lambda item: item[0].get("order", 0))
        return parsed[0], parsed[1]

    home = next(
        (item for item in parsed if item[0].get("homeAway") == "home"),
        None,
    )
    away = next(
        (item for item in parsed if item[0].get("homeAway") == "away"),
        None,
    )
    return (home, away) if home and away else None


def competitor_names(competition, sport):
    pair = competitor_pair(competition, sport in ATHLETE_SPORTS)
    if not pair:
        return None, None
    return pair[0][1], pair[1][1]


def fetch_events(
    league, start_date, end_date=None, session=None, limit=1000,
    failed_days=None,
):
    """Fetch ESPN events for an inclusive UTC date range with retry backoff.

    ESPN's scoreboard endpoint rejects multi-day "YYYYMMDD-YYYYMMDD"
    ranges with HTTP 400, so a range is requested one day at a time;
    a day that keeps failing is skipped instead of aborting the league.
    Skipped days are appended to ``failed_days`` (when provided) so the
    caller can tell a legitimately empty range from an incomplete one.
    """
    if end_date is None:
        end_date = start_date
    if end_date < start_date:
        raise ValueError("The ESPN date range end must not precede its start.")

    owns_session = session is None
    session = session or requests.Session()
    try:
        if end_date == start_date:
            return _fetch_events_for_day(league, start_date, session, limit)
        events = []
        failed = []
        day = start_date
        while day <= end_date:
            try:
                events.extend(
                    _fetch_events_for_day(league, day, session, limit)
                )
            except RuntimeError as exc:
                logger.warning(
                    "ESPN day %s for %s skipped: %s", day, league, exc
                )
                failed.append(day)
            day += timedelta(days=1)
        if failed:
            if failed_days is not None:
                failed_days.extend(failed)
            logger.error(
                "ESPN collection for %s is incomplete: %d of %d days "
                "failed (%s)",
                league,
                len(failed),
                (end_date - start_date).days + 1,
                ", ".join(str(day) for day in failed),
            )
        return events
    finally:
        if owns_session:
            session.close()


def _throttle_request():
    """Ensure a minimum interval between request starts, globally."""
    global _last_request_started_at
    with _request_spacing_lock:
        wait = (
            _last_request_started_at
            + _MIN_REQUEST_INTERVAL_SECONDS
            - time.monotonic()
        )
        if wait > 0:
            time.sleep(wait)
        _last_request_started_at = time.monotonic()


def _retry_after_seconds(response, cap=_RETRY_AFTER_CAP_SECONDS):
    """Parse a numeric Retry-After header, returning seconds or None."""
    try:
        raw = response.headers.get("Retry-After")
    except (AttributeError, TypeError):
        return None
    if not isinstance(raw, (str, int, float)) or isinstance(raw, bool):
        return None
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        # HTTP-date Retry-After values are not supported.
        return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return min(seconds, cap)


def _fetch_events_for_day(league, day, session, limit=1000):
    """Fetch one UTC day of ESPN events, tracking the source health."""
    try:
        events = _request_events_for_day(league, day, session, limit)
    except Exception:
        source_health.record(source_health.ESPN, False)
        raise
    source_health.record(source_health.ESPN, True)
    return events


def _request_events_for_day(league, day, session, limit=1000):
    """Fetch one UTC day of ESPN events with bounded retries."""
    for name, value in DEFAULT_HEADERS.items():
        session.headers.setdefault(name, value)
    for attempt in range(_MAX_ATTEMPTS):
        _throttle_request()
        try:
            response = session.get(
                API_URL.format(league=league),
                params={"dates": f"{day:%Y%m%d}", "limit": limit},
                timeout=20,
            )
        except requests.RequestException as exc:
            if attempt == _MAX_ATTEMPTS - 1:
                raise RuntimeError(
                    f"Не удалось подключиться к ESPN для турнира {league}."
                ) from exc
            delay = _INITIAL_BACKOFF_SECONDS * (2 ** attempt)
            logger.warning(
                "ESPN request failed for %s; retrying in %.1f seconds",
                league,
                delay,
            )
            time.sleep(delay)
            continue

        if response.status_code == 200:
            break
        if response.status_code == 400:
            # ESPN rejects out-of-window dates (empty cup weeks, dates
            # beyond the available archive) with HTTP 400. Treat the
            # day as empty instead of failing the whole collection run.
            logger.info(
                "ESPN returned HTTP 400 for %s on %s; treating as no events",
                league,
                day,
            )
            return []
        if (
            response.status_code == 403
            or response.status_code == 429
            or response.status_code >= 500
        ) and attempt < _MAX_ATTEMPTS - 1:
            # 403 is the antibot filter and 429 rate limiting: both are
            # usually transient, so a paused retry beats losing the day.
            # Honor Retry-After when the server sends one.
            delay = _retry_after_seconds(response)
            if delay is None:
                delay = _INITIAL_BACKOFF_SECONDS * (2 ** attempt)
            logger.warning(
                "ESPN returned HTTP %s for %s; retrying in %.1f seconds",
                response.status_code,
                league,
                delay,
            )
            time.sleep(delay)
            continue
        raise RuntimeError(
            f"ESPN вернул HTTP {response.status_code} для турнира {league}."
        )

    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError(
            f"ESPN вернул некорректный JSON для турнира {league}."
        ) from exc
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("events"), list)
    ):
        raise RuntimeError(
            f"ESPN вернул неожиданный формат расписания для турнира {league}."
        )
    events = payload["events"]
    if len(events) >= limit:
        logger.warning(
            "ESPN returned %s events for %s (limit %s); results may be truncated",
            len(events),
            league,
            limit,
        )
    return events
