# chess_client.py
"""Chess data collection from the free open Lichess broadcast API.

Lichess (https://lichess.org) needs no API key. The client reads the top
broadcasts (GET /api/broadcast, newline-delimited JSON) and the JSON feeds
of their rounds (GET /api/broadcast/-/-/{roundId}), extracting player names
(White/Black), their Elo ratings, the tournament name and the game result
(1-0, 0-1, 1/2-1/2). Completed games are saved to match_history
(sport="chess"), running and upcoming games to current_matches. Lichess
publishes no bookmaker odds, so this client feeds the schedule and the Elo
model rather than the odds collector.
"""
from datetime import datetime, timedelta, timezone
import json
import logging
import time

import requests

import config
import source_health
from database import add_match_results, save_current_matches


logger = logging.getLogger(__name__)

BASE_URL = config.LI_CHESS_BASE_URL
SPORT = "chess"

_MAX_ATTEMPTS = 3
_INITIAL_BACKOFF_SECONDS = 0.5
_REQUEST_TIMEOUT = 20

# Polite-crawling caps: how many rounds to read per refresh and how far
# back completed games are still accepted into match_history.
_MAX_ROUNDS = 8
_HISTORY_DAYS = 90

_JSON_HEADERS = {"Accept": "application/json"}

# Lichess marks a draw as "½-½"; the rest of the project stores the PGN
# spelling "1/2-1/2". Integer match_history columns cannot hold 1/2, so
# results are saved on a doubled-points scale (win 1-0, draw 1-1,
# loss 0-1); the separate winner column keeps the real outcome.
_STATUS_ALIASES = {
    "1-0": "1-0",
    "0-1": "0-1",
    "½-½": "1/2-1/2",
    "1/2-1/2": "1/2-1/2",
    "*": "*",
}
_RESULT_SCORES = {
    "1-0": (1, 0),
    "0-1": (0, 1),
    "1/2-1/2": (1, 1),
}


def _request(path, session=None):
    """GET a Lichess endpoint with bounded retries; return decoded text."""
    owns_session = session is None
    session = session or requests.Session()
    url = f"{BASE_URL}{path}"
    try:
        for attempt in range(_MAX_ATTEMPTS):
            try:
                response = session.get(url, timeout=_REQUEST_TIMEOUT)
            except requests.RequestException as exc:
                if attempt == _MAX_ATTEMPTS - 1:
                    raise RuntimeError(
                        f"Не удалось подключиться к Lichess ({path})."
                    ) from exc
                delay = _INITIAL_BACKOFF_SECONDS * (2 ** attempt)
                logger.warning(
                    "Lichess request failed for %s; retrying in %.1fs",
                    path,
                    delay,
                )
                time.sleep(delay)
                continue

            if response.status_code == 200:
                return response.text
            if response.status_code == 429 or response.status_code >= 500:
                if attempt < _MAX_ATTEMPTS - 1:
                    delay = _INITIAL_BACKOFF_SECONDS * (2 ** attempt)
                    logger.warning(
                        "Lichess returned HTTP %s for %s; retrying in %.1fs",
                        response.status_code,
                        path,
                        delay,
                    )
                    time.sleep(delay)
                    continue
            raise RuntimeError(
                f"Lichess вернул HTTP {response.status_code} ({path})."
            )
        raise RuntimeError(f"Не удалось загрузить данные Lichess ({path}).")
    finally:
        if owns_session:
            session.close()


def fetch_broadcasts(session=None):
    """Parse the top-broadcasts NDJSON feed into a list of broadcasts.

    Every line of /api/broadcast carries one broadcast: its tournament
    ("tour") and the list of its rounds.
    """
    try:
        text = _request("/api/broadcast", session)
    except RuntimeError as exc:
        source_health.record(source_health.LI_CHESS, False)
        raise RuntimeError(f"Список трансляций Lichess недоступен: {exc}") from exc
    source_health.record(source_health.LI_CHESS, True)
    broadcasts = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            broadcast = json.loads(line)
        except ValueError:
            continue
        if isinstance(broadcast, dict):
            broadcasts.append(broadcast)
    if not broadcasts:
        raise RuntimeError("Lichess вернул пустой список трансляций.")
    return broadcasts


def broadcast_rounds(payload, now=None):
    """Flatten broadcast payloads into round descriptors.

    Returns a list of {"id", "tournament", "starts_at_ms"} dicts; the
    tournament name falls back to the GUI menu pseudo-league.
    """
    now_ms = _utc_to_epoch_ms(now or datetime.now(timezone.utc))
    rounds = []
    for broadcast in payload or []:
        if not isinstance(broadcast, dict):
            continue
        tour = broadcast.get("tour") or {}
        tournament = str(tour.get("name") or "").strip()
        if not tournament:
            tournament = config.CHESS_MENU_LEAGUE
        for round_info in broadcast.get("rounds") or []:
            if not isinstance(round_info, dict):
                continue
            round_id = str(round_info.get("id") or "").strip()
            if not round_id:
                continue
            starts_at_ms = round_info.get("startsAt")
            if isinstance(starts_at_ms, bool) or not isinstance(
                starts_at_ms, (int, float)
            ):
                starts_at_ms = None
            rounds.append({
                "id": round_id,
                "tournament": tournament,
                # None means the round has no published start time yet.
                "starts_at_ms": starts_at_ms,
                "started": (
                    starts_at_ms is not None and starts_at_ms <= now_ms
                ),
            })
    return rounds


def fetch_round(round_id, session=None):
    """Load one broadcast round and return its normalized games."""
    path = f"/api/broadcast/-/-/{round_id}"
    try:
        payload = json.loads(_request(path, session))
    except (RuntimeError, ValueError) as exc:
        raise RuntimeError(f"Раунд {round_id} недоступен: {exc}") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(
            f"Lichess вернул неожиданный формат раунда {round_id}."
        )
    return parse_round_games(payload)


def parse_round_games(round_payload):
    """Extract normalized games from a round-info JSON payload."""
    games = []
    for game in (round_payload or {}).get("games") or []:
        if not isinstance(game, dict):
            continue
        players = [
            player
            for player in game.get("players") or []
            if isinstance(player, dict)
        ]
        if len(players) < 2:
            continue
        white, black = players[0], players[1]
        games.append({
            "id": str(game.get("id") or "").strip(),
            "white": str(white.get("name") or "").strip(),
            "black": str(black.get("name") or "").strip(),
            "white_elo": _parse_elo(white.get("rating")),
            "black_elo": _parse_elo(black.get("rating")),
            "result": _normalize_status(game.get("status")),
        })
    return games


def _normalize_status(value):
    return _STATUS_ALIASES.get(str(value or "").strip())


def _parse_elo(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = int(value)
    return value if value > 0 else None


def _utc_to_epoch_ms(value):
    return int(value.timestamp() * 1000)


def _epoch_ms_to_utc(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc)


def round_url(round_id):
    """Public web page of a broadcast round, linked from the event card."""
    round_id = str(round_id or "").strip()
    if not round_id:
        return None
    return f"{BASE_URL}/broadcast/-/-/{round_id}"


def history_row(game, tournament, season_start, today, round_start):
    """Convert a completed game into a match_history row, or None."""
    if not isinstance(game, dict) or round_start is None:
        return None
    result = game.get("result")
    if result not in _RESULT_SCORES:
        return None
    white = game.get("white")
    black = game.get("black")
    if not white or not black:
        return None
    match_date = round_start.date()
    if match_date < season_start or match_date > today:
        return None
    home_score, away_score = _RESULT_SCORES[result]
    winner = (
        "home" if home_score > away_score else
        "away" if away_score > home_score else
        "draw"
    )
    return (
        SPORT,
        match_date,
        white,
        black,
        home_score,
        away_score,
        winner,
        tournament,
    )


def schedule_row(game, tournament, refreshed_at, round_start, round_url=None):
    """Convert a running or upcoming game into a current_matches row."""
    if not isinstance(game, dict):
        return None
    # "*"-marked and still unresulted pairings are current; completed
    # games belong to match_history, not to the schedule.
    if game.get("result") in _RESULT_SCORES:
        return None
    external_id = game.get("id")
    white = game.get("white")
    black = game.get("black")
    if not external_id or not white or not black:
        return None
    white_elo = game.get("white_elo")
    black_elo = game.get("black_elo")
    return (
        external_id,
        SPORT,
        tournament,
        round_start or refreshed_at,
        white,
        black,
        f"Эло {white_elo}" if white_elo else None,
        f"Эло {black_elo}" if black_elo else None,
        round_url,
        refreshed_at,
    )


def fetch_and_save_chess_history(session=None, now=None):
    """Save recently finished broadcast games to match_history."""
    now = now or datetime.now(timezone.utc)
    today = now.date()
    season_start = today - timedelta(days=_HISTORY_DAYS)
    try:
        broadcasts = fetch_broadcasts(session)
    except RuntimeError as exc:
        logger.warning("Chess history unavailable: %s", exc)
        return 0

    started_rounds = [
        round_info
        for round_info in broadcast_rounds(broadcasts, now)
        if round_info["started"]
    ]
    started_rounds.sort(key=lambda item: -item["starts_at_ms"])

    results = []
    for round_info in started_rounds[:_MAX_ROUNDS]:
        try:
            games = fetch_round(round_info["id"], session)
        except RuntimeError as exc:
            logger.warning("Chess round %s skipped: %s", round_info["id"], exc)
            continue
        round_start = _epoch_ms_to_utc(round_info["starts_at_ms"])
        for game in games:
            row = history_row(
                game,
                round_info["tournament"],
                season_start,
                today,
                round_start,
            )
            if row is not None:
                results.append(row)

    saved = add_match_results(results)
    logger.info("Saved %s chess results", saved)
    return saved


def fetch_and_save_chess_upcoming(days_ahead=7, session=None, now=None):
    """Save running and upcoming broadcast games to current_matches."""
    now = now or datetime.now(timezone.utc)
    deadline = now + timedelta(days=max(1, days_ahead))
    deadline_ms = _utc_to_epoch_ms(deadline)
    try:
        broadcasts = fetch_broadcasts(session)
    except RuntimeError as exc:
        logger.warning("Chess schedule unavailable: %s", exc)
        return 0

    candidate_rounds = [
        round_info
        for round_info in broadcast_rounds(broadcasts, now)
        if round_info["starts_at_ms"] is None
        or round_info["starts_at_ms"] <= deadline_ms
    ]
    candidate_rounds.sort(
        key=lambda item: (
            item["starts_at_ms"]
            if item["starts_at_ms"] is not None
            else float("inf")
        )
    )

    rows = []
    seen_games = set()
    for round_info in candidate_rounds[:_MAX_ROUNDS]:
        try:
            games = fetch_round(round_info["id"], session)
        except RuntimeError as exc:
            logger.warning("Chess round %s skipped: %s", round_info["id"], exc)
            continue
        round_start = _epoch_ms_to_utc(round_info["starts_at_ms"])
        round_link = round_url(round_info["id"])
        for game in games:
            row = schedule_row(
                game, round_info["tournament"], now, round_start, round_link
            )
            if row is None:
                continue
            key = (row[0], row[4], row[5])
            if key in seen_games:
                continue
            seen_games.add(key)
            rows.append(row)

    save_current_matches(rows)
    logger.info("Saved %s chess schedule entries", len(rows))
    return len(rows)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    fetch_and_save_chess_history()
    fetch_and_save_chess_upcoming()
