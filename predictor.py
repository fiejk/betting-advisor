# predictor.py
import json
import logging
import math
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from database import (
    clear_team_stats_cache,
    get_chess_h2h_series,
    get_chess_player_form,
    get_tennis_results,
    get_team_goal_stats,
    get_team_win_stats,
)


logger = logging.getLogger(__name__)

SMOOTHING_MATCHES = 5.0
MAX_GOALS = 12
MARKET_PROBABILITY_WEIGHT = 0.5
# Chess (Lichess): White scores about +35 Elo worth of expectation from
# the first move, and top-level games end in a draw roughly a third of
# the time; both feed the Elo-based W/D/L model.
CHESS_WHITE_ELO_ADVANTAGE = 35.0
CHESS_BASE_DRAW_RATE = 0.35
# Recent form (last CHESS_FORM_LOOKBACK games per player from
# match_history) shifts the Elo gap by up to CHESS_FORM_ELO_BONUS and
# the personal-series score by up to CHESS_SERIES_MAX_GAMES net wins at
# CHESS_SERIES_GAME_ELO each. The observed draw share of those same
# games replaces the fixed base draw rate, smoothed toward it by
# CHESS_DRAW_RATE_SMOOTHING pseudo-games and clamped to a sane band.
CHESS_FORM_LOOKBACK = 5
CHESS_FORM_ELO_BONUS = 60.0
CHESS_SERIES_GAME_ELO = 20.0
CHESS_SERIES_MAX_GAMES = 2.0
CHESS_DRAW_RATE_SMOOTHING = 5.0
CHESS_DRAW_RATE_MIN = 0.15
CHESS_DRAW_RATE_MAX = 0.55
# Tennis: a standard K-factor Elo over the stored season history rates
# the players for the two-way match-winner model (tennis has no draws).
TENNIS_BASE_ELO = 1500.0
TENNIS_ELO_K_FACTOR = 32.0
# Football correct-score market: the most likely exact scorelines.
CORRECT_SCORE_MARKET_SIZE = 5
DEFAULT_USER_SETTINGS = {
    "deposit": 5000.0,
    "strategy_mode": "balanced",
    "min_odds": 1.30,
    "auto_refresh_on_start": False,
    "theme": "dark",
    "favorite_matches": [],
    "sidebar_collapsed": False,
    "collapsed_sports": [],
    # None means every registered ESPN league; a list restricts the
    # collection to those league codes. Chess is independent of this.
    "enabled_leagues": None,
}
STRATEGY_PRESETS = {
    "conservative": {
        "kelly_multiplier": 0.125,
        "max_fraction": 0.025,
        "min_ev": 0.05,
        "inclusive": True,
    },
    "balanced": {
        "kelly_multiplier": 0.25,
        "max_fraction": 0.05,
        "min_ev": 0.02,
        "inclusive": True,
    },
    "aggressive": {
        "kelly_multiplier": 0.50,
        "max_fraction": 0.10,
        "min_ev": 0.0,
        "inclusive": False,
    },
}


def clear_prediction_stats_cache():
    """Start a fresh set of database aggregates for a prediction run."""
    clear_team_stats_cache()


def _app_dir():
    """Directory holding user-editable files (settings next to the exe)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _settings_path(settings_path=None):
    return (
        Path(settings_path)
        if settings_path is not None
        else _app_dir() / "user_settings.json"
    )


def validate_user_settings(settings):
    if not isinstance(settings, dict):
        raise ValueError("Настройки должны быть JSON-объектом.")

    validated = {**DEFAULT_USER_SETTINGS, **settings}
    for key in ("deposit", "min_odds"):
        value = validated[key]
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
        ):
            raise ValueError(f"Параметр {key} должен быть конечным числом.")
        if key == "deposit" and value < 0:
            raise ValueError("Депозит не может быть отрицательным.")
        if key == "min_odds" and value <= 1:
            raise ValueError("Минимальный коэффициент должен быть больше 1.")

    if (
        not isinstance(validated["strategy_mode"], str)
        or validated["strategy_mode"] not in STRATEGY_PRESETS
    ):
        raise ValueError("Неизвестный режим стратегии.")
    if not isinstance(validated["auto_refresh_on_start"], bool):
        raise ValueError("Параметр автообновления должен быть логическим.")
    if not isinstance(validated["sidebar_collapsed"], bool):
        raise ValueError("Состояние бокового меню должно быть логическим.")
    collapsed_sports = validated["collapsed_sports"]
    if not isinstance(collapsed_sports, list) or any(
        not isinstance(title, str) or not title.strip()
        for title in collapsed_sports
    ):
        raise ValueError(
            "Список свёрнутых видов спорта должен быть списком названий."
        )
    seen_collapsed = set()
    normalized_collapsed = []
    for title in collapsed_sports:
        title = title.strip()
        if title not in seen_collapsed:
            normalized_collapsed.append(title)
            seen_collapsed.add(title)
    validated["collapsed_sports"] = normalized_collapsed
    enabled_leagues = validated["enabled_leagues"]
    if enabled_leagues is not None:
        if not isinstance(enabled_leagues, list) or any(
            not isinstance(code, str) or not code.strip()
            for code in enabled_leagues
        ):
            raise ValueError(
                "Список включённых лиг должен быть списком кодов лиг."
            )
        seen_leagues = set()
        normalized_leagues = []
        for code in enabled_leagues:
            code = code.strip()
            if code not in seen_leagues:
                normalized_leagues.append(code)
                seen_leagues.add(code)
        validated["enabled_leagues"] = normalized_leagues
    if (
        not isinstance(validated["theme"], str)
        or validated["theme"] not in {"dark", "light"}
    ):
        raise ValueError("Тема должна быть dark или light.")
    favorite_matches = validated["favorite_matches"]
    if not isinstance(favorite_matches, list):
        raise ValueError("Избранные матчи должны быть списком ключей.")
    normalized_favorites = []
    seen_favorites = set()
    for favorite in favorite_matches:
        if (
            not isinstance(favorite, (list, tuple))
            or len(favorite) != 4
            or any(
                not isinstance(part, str) or not part.strip()
                for part in favorite
            )
        ):
            raise ValueError(
                "Ключ избранного матча должен содержать спорт, дату и команды."
            )
        key = tuple(part.strip() for part in favorite)
        try:
            match_date = datetime.fromisoformat(
                key[1].replace("Z", "+00:00")
            )
        except ValueError as exc:
            raise ValueError(
                "Дата ключа избранного матча должна быть ISO-формата."
            ) from exc
        if match_date.tzinfo is None:
            match_date = match_date.replace(tzinfo=timezone.utc)
        key = (
            key[0],
            match_date.astimezone(timezone.utc).isoformat(),
            key[2],
            key[3],
        )
        if key not in seen_favorites:
            normalized_favorites.append(list(key))
            seen_favorites.add(key)

    validated["deposit"] = float(validated["deposit"])
    validated["min_odds"] = float(validated["min_odds"])
    validated["favorite_matches"] = normalized_favorites
    return {key: validated[key] for key in DEFAULT_USER_SETTINGS}


def load_user_settings(settings_path=None):
    path = _settings_path(settings_path)
    try:
        with path.open("r", encoding="utf-8") as settings_file:
            loaded = json.load(settings_file)
    except FileNotFoundError:
        return validate_user_settings(DEFAULT_USER_SETTINGS)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Некорректный JSON настроек: {path}") from exc
    except OSError as exc:
        raise RuntimeError(f"Не удалось прочитать настройки: {path}") from exc
    return validate_user_settings(loaded)


def save_user_settings(settings, settings_path=None):
    path = _settings_path(settings_path)
    validated = validate_user_settings(settings)
    try:
        with path.open("w", encoding="utf-8") as settings_file:
            json.dump(validated, settings_file, ensure_ascii=False, indent=2)
            settings_file.write("\n")
    except OSError as exc:
        raise RuntimeError(f"Не удалось сохранить настройки: {path}") from exc
    return validated

TEAM_NAME_ALIASES = {
    "man utd": "manchester united",
    "man united": "manchester united",
    "manchester utd": "manchester united",
    "spurs": "tottenham hotspur",
    "tottenham": "tottenham hotspur",
    "wolves": "wolverhampton wanderers",
    "wolverhampton": "wolverhampton wanderers",
}

TEAM_NAME_TRANSLATIONS = {
    "arsenal": "Арсенал",
    "aston villa": "Астон Вилла",
    "afc bournemouth": "Борнмут",
    "bournemouth": "Борнмут",
    "bradford city": "Брэдфорд Сити",
    "barnsley": "Барнсли",
    "birmingham city": "Бирмингем Сити",
    "blackburn rovers": "Блэкберн Роверс",
    "blackpool": "Блэкпул",
    "bolton wanderers": "Болтон Уондерерс",
    "brentford": "Брентфорд",
    "brighton & hove albion": "Брайтон энд Хоув Альбион",
    "brighton and hove albion": "Брайтон энд Хоув Альбион",
    "brighton": "Брайтон энд Хоув Альбион",
    "burnley": "Бернли",
    "cardiff city": "Кардифф Сити",
    "charlton athletic": "Чарльтон Атлетик",
    "chelsea": "Челси",
    "coventry city": "Ковентри Сити",
    "crystal palace": "Кристал Пэлас",
    "derby county": "Дерби Каунти",
    "everton": "Эвертон",
    "fulham": "Фулхэм",
    "huddersfield town": "Хаддерсфилд Таун",
    "hull city": "Халл Сити",
    "ipswich town": "Ипсвич Таун",
    "leeds united": "Лидс Юнайтед",
    "leicester city": "Лестер Сити",
    "leicester": "Лестер Сити",
    "liverpool": "Ливерпуль",
    "luton town": "Лутон Таун",
    "manchester city": "Манчестер Сити",
    "man city": "Манчестер Сити",
    "manchester united": "Манчестер Юнайтед",
    "middlesbrough": "Мидлсбро",
    "newcastle united": "Ньюкасл Юнайтед",
    "newcastle": "Ньюкасл Юнайтед",
    "norwich city": "Норвич Сити",
    "nottingham forest": "Ноттингем Форест",
    "oldham athletic": "Олдем Атлетик",
    "portsmouth": "Портсмут",
    "queens park rangers": "Куинз Парк Рейнджерс",
    "qpr": "Куинз Парк Рейнджерс",
    "reading": "Рединг",
    "sheffield united": "Шеффилд Юнайтед",
    "sheffield wednesday": "Шеффилд Уэнсдей",
    "southampton": "Саутгемптон",
    "stoke city": "Сток Сити",
    "sunderland": "Сандерленд",
    "swansea city": "Суонси Сити",
    "tottenham hotspur": "Тоттенхэм Хотспур",
    "watford": "Уотфорд",
    "west bromwich albion": "Вест Бромвич Альбион",
    "west ham united": "Вест Хэм Юнайтед",
    "west ham": "Вест Хэм Юнайтед",
    "wigan athletic": "Уиган Атлетик",
    "wimbledon": "Уимблдон",
    "wolverhampton wanderers": "Вулверхэмптон Уондерерс",
    "alaves": "Алавес",
    "athletic bilbao": "Атлетик Бильбао",
    "athletic club": "Атлетик Бильбао",
    "atletico madrid": "Атлетико Мадрид",
    "atletico de madrid": "Атлетико Мадрид",
    "atlético madrid": "Атлетико Мадрид",
    "atlético de madrid": "Атлетико Мадрид",
    "barcelona": "Барселона",
    "celta vigo": "Сельта",
    "elche": "Эльче",
    "espanyol": "Эспаньол",
    "getafe": "Хетафе",
    "girona": "Жирона",
    "levante": "Леванте",
    "mallorca": "Мальорка",
    "osasuna": "Осасуна",
    "oviedo": "Овьедо",
    "rayo vallecano": "Райо Вальекано",
    "real betis": "Реал Бетис",
    "real madrid": "Реал Мадрид",
    "real sociedad": "Реал Сосьедад",
    "sevilla": "Севилья",
    "valencia": "Валенсия",
    "villarreal": "Вильярреал",
    "atalanta": "Аталанта",
    "bologna": "Болонья",
    "cagliari": "Кальяри",
    "como": "Комо",
    "cremonese": "Кремонезе",
    "fiorentina": "Фиорентина",
    "genoa": "Дженоа",
    "inter": "Интер",
    "internazionale": "Интер",
    "juventus": "Ювентус",
    "ac milan": "Милан",
    "as roma": "Рома",
    "inter milan": "Интер",
    "fc internazionale": "Интер",
    "lazio": "Лацио",
    "lecce": "Лечче",
    "milan": "Милан",
    "monza": "Монца",
    "napoli": "Наполи",
    "parma": "Парма",
    "pisa": "Пиза",
    "roma": "Рома",
    "sassuolo": "Сассуоло",
    "torino": "Торино",
    "udinese": "Удинезе",
    "hellas verona": "Верона",
    "anaheim ducks": "Анахайм Дакс",
    "boston bruins": "Бостон Брюинз",
    "buffalo sabres": "Баффало Сейбрз",
    "calgary flames": "Калгари Флэймз",
    "carolina hurricanes": "Каролина Харрикейнз",
    "chicago blackhawks": "Чикаго Блэкхокс",
    "colorado avalanche": "Колорадо Эвеланш",
    "columbus blue jackets": "Коламбус Блю Джекетс",
    "dallas stars": "Даллас Старз",
    "detroit red wings": "Детройт Ред Уингз",
    "edmonton oilers": "Эдмонтон Ойлерз",
    "florida panthers": "Флорида Пантерз",
    "los angeles kings": "Лос-Анджелес Кингз",
    "minnesota wild": "Миннесота Уайлд",
    "montreal canadiens": "Монреаль Канадиенс",
    "nashville predators": "Нэшвилл Предаторз",
    "new jersey devils": "Нью-Джерси Девилз",
    "new york islanders": "Нью-Йорк Айлендерс",
    "new york rangers": "Нью-Йорк Рейнджерс",
    "ottawa senators": "Оттава Сенаторз",
    "philadelphia flyers": "Филадельфия Флайерз",
    "pittsburgh penguins": "Питтсбург Пингвинз",
    "san jose sharks": "Сан-Хосе Шаркс",
    "seattle kraken": "Сиэтл Кракен",
    "st. louis blues": "Сент-Луис Блюз",
    "tampa bay lightning": "Тампа-Бэй Лайтнинг",
    "toronto maple leafs": "Торонто Мейпл Лифс",
    "utah mammoth": "Юта Маммот",
    "utah hockey club": "Юта Маммот",
    "vancouver canucks": "Ванкувер Кэнакс",
    "vegas golden knights": "Вегас Голден Найтс",
    "washington capitals": "Вашингтон Кэпиталз",
    "winnipeg jets": "Виннипег Джетс",
    "atlanta hawks": "Атланта Хокс",
    "boston celtics": "Бостон Селтикс",
    "brooklyn nets": "Бруклин Нетс",
    "charlotte hornets": "Шарлотт Хорнетс",
    "chicago bulls": "Чикаго Буллз",
    "cleveland cavaliers": "Кливленд Кавальерс",
    "dallas mavericks": "Даллас Маверикс",
    "denver nuggets": "Денвер Наггетс",
    "detroit pistons": "Детройт Пистонс",
    "golden state warriors": "Голден Стэйт Уорриорз",
    "houston rockets": "Хьюстон Рокетс",
    "indiana pacers": "Индиана Пэйсерс",
    "la clippers": "Лос-Анджелес Клипперс",
    "los angeles clippers": "Лос-Анджелес Клипперс",
    "los angeles lakers": "Лос-Анджелес Лейкерс",
    "memphis grizzlies": "Мемфис Гриззлис",
    "miami heat": "Майами Хит",
    "milwaukee bucks": "Милуоки Бакс",
    "minnesota timberwolves": "Миннесота Тимбервулвз",
    "new orleans pelicans": "Нью-Орлеан Пеликанс",
    "new york knicks": "Нью-Йорк Никс",
    "oklahoma city thunder": "Оклахома-Сити Тандер",
    "orlando magic": "Орландо Мэджик",
    "philadelphia 76ers": "Филадельфия Севенти Сиксерс",
    "phoenix suns": "Финикс Санз",
    "portland trail blazers": "Портленд Трэйл Блэйзерс",
    "sacramento kings": "Сакраменто Кингз",
    "san antonio spurs": "Сан-Антонио Спёрс",
    "toronto raptors": "Торонто Рэпторс",
    "utah jazz": "Юта Джаз",
    "washington wizards": "Вашингтон Уизардс",
}


def normalize_team_name(team: str) -> str:
    """Normalize ESPN names and known short names to the database lookup form."""
    normalized = " ".join(team.strip().casefold().split())
    normalized = re.sub(r"\s+(?:fc|afc)\.?$", "", normalized)
    return TEAM_NAME_ALIASES.get(normalized, normalized)


def display_team_name(team: str) -> str:
    """Translate known English club names for display without changing DB keys."""
    normalized = normalize_team_name(team)
    return TEAM_NAME_TRANSLATIONS.get(normalized, team)


def calculate_ev(model_probability, odds, push_probability=0.0):
    """
    Рассчитывает Expected Value (Математическое ожидание).
    model_probability: вероятность в долях от 1 (например, 0.45 для 45%)
    odds: коэффициент букмекера (например, 2.50)
    """
    if (
        isinstance(model_probability, bool)
        or not isinstance(model_probability, (int, float))
        or not math.isfinite(model_probability)
        or not 0 <= model_probability <= 1
        or isinstance(push_probability, bool)
        or not isinstance(push_probability, (int, float))
        or not math.isfinite(push_probability)
        or not 0 <= push_probability <= 1
        or isinstance(odds, bool)
        or not isinstance(odds, (int, float))
        or not math.isfinite(odds)
        or odds <= 1.0
    ):
        return None
    return model_probability * odds + push_probability - 1


def recommended_kelly_fraction(
    model_probability, odds, strategy_mode=None, expected_value=None
):
    """Return the strategy-sized Kelly share when its EV threshold is met."""
    if (
        isinstance(model_probability, bool)
        or not isinstance(model_probability, (int, float))
        or not math.isfinite(model_probability)
        or not 0 <= model_probability <= 1
        or isinstance(odds, bool)
        or not isinstance(odds, (int, float))
        or not math.isfinite(odds)
        or odds <= 1
    ):
        return 0.0

    if strategy_mode is None:
        strategy_mode = load_user_settings()["strategy_mode"]
    preset = STRATEGY_PRESETS.get(strategy_mode)
    if preset is None:
        raise ValueError(f"Неизвестный режим стратегии: {strategy_mode}")

    ev = (
        model_probability * odds - 1
        if expected_value is None else expected_value
    )
    if (
        isinstance(ev, bool)
        or not isinstance(ev, (int, float))
        or not math.isfinite(ev)
        or (
            ev <= preset["min_ev"]
            if not preset["inclusive"]
            else ev < preset["min_ev"]
        )
        or ev <= 0
    ):
        return 0.0
    kelly_share = preset["kelly_multiplier"] * ev / (odds - 1)
    return min(preset["max_fraction"], kelly_share)


def expected_score_from_elo(rating_difference):
    """Logistic Elo expectation E = 1 / (1 + 10^(-difference/400))."""
    if (
        isinstance(rating_difference, bool)
        or not isinstance(rating_difference, (int, float))
        or not math.isfinite(rating_difference)
    ):
        return None
    return 1.0 / (1.0 + 10.0 ** (-rating_difference / 400.0))


def parse_elo_record(record):
    """Extract an Elo rating from a record string like "Эло 2720"."""
    if not isinstance(record, str):
        return None
    match = re.search(r"\b(\d{4,5})\b", record)
    if match is None:
        return None
    return int(match.group(1))


def chess_outcome_probabilities(white_elo, black_elo, draw_rate=None):
    """White win / draw / black win probabilities from the Elo difference.

    The Elo expectation E = P(win) + 0.5·P(draw) is shifted by White's
    first-move bonus (+35 Elo); the base top-level draw share fills the
    remainder, clamped so all three outcomes stay non-negative.
    """
    if draw_rate is None:
        draw_rate = CHESS_BASE_DRAW_RATE
    if (
        isinstance(white_elo, bool)
        or not isinstance(white_elo, (int, float))
        or not math.isfinite(white_elo)
        or isinstance(black_elo, bool)
        or not isinstance(black_elo, (int, float))
        or not math.isfinite(black_elo)
        or isinstance(draw_rate, bool)
        or not isinstance(draw_rate, (int, float))
        or not math.isfinite(draw_rate)
        or not 0 <= draw_rate <= 1
    ):
        return None
    effective_difference = (
        white_elo + CHESS_WHITE_ELO_ADVANTAGE - black_elo
    )
    expected = expected_score_from_elo(effective_difference)
    p_white = max(0.0, expected - draw_rate / 2)
    p_black = max(0.0, 1 - expected - draw_rate / 2)
    p_draw = 1 - p_white - p_black
    return {"home": p_white, "draw": p_draw, "away": p_black}


def _chess_form_score(form):
    """Points per game (win 1, draw 0.5) over the recent games; None if unknown."""
    if not isinstance(form, dict):
        return None
    games = form.get("games") or 0
    if not games:
        return None
    return (
        (form.get("wins") or 0) + 0.5 * (form.get("draws") or 0)
    ) / games


def _chess_form_elo_adjustment(home_form, away_form):
    """Elo-equivalent swing from the recent-form contrast of the players."""
    home_score = _chess_form_score(home_form)
    away_score = _chess_form_score(away_form)
    if home_score is None and away_score is None:
        return 0.0
    # A player with no stored games counts as an average performer.
    if home_score is None:
        home_score = 0.5
    if away_score is None:
        away_score = 0.5
    return (home_score - away_score) * CHESS_FORM_ELO_BONUS


def _chess_dynamic_draw_rate(home_form, away_form):
    """Draw share of the players' recent games, smoothed toward the base."""
    forms = [
        form for form in (home_form, away_form) if isinstance(form, dict)
    ]
    games = sum(form.get("games") or 0 for form in forms)
    draws = sum(form.get("draws") or 0 for form in forms)
    rate = (
        draws + CHESS_BASE_DRAW_RATE * CHESS_DRAW_RATE_SMOOTHING
    ) / (games + CHESS_DRAW_RATE_SMOOTHING)
    return min(CHESS_DRAW_RATE_MAX, max(CHESS_DRAW_RATE_MIN, rate))


def _chess_series_elo_adjustment(h2h):
    """Elo-equivalent swing from the running score of the personal series."""
    if not isinstance(h2h, dict):
        return 0.0
    net_games = (h2h.get("home_wins") or 0) - (h2h.get("away_wins") or 0)
    net_games = max(
        -CHESS_SERIES_MAX_GAMES, min(CHESS_SERIES_MAX_GAMES, net_games)
    )
    return net_games * CHESS_SERIES_GAME_ELO


def _chess_context(home_team, away_team):
    """Recent form and head-to-head series from match_history; fail-safe."""
    if not (
        isinstance(home_team, str) and home_team.strip()
        and isinstance(away_team, str) and away_team.strip()
    ):
        return None, None, None
    try:
        home_form = get_chess_player_form(home_team, CHESS_FORM_LOOKBACK)
        away_form = get_chess_player_form(away_team, CHESS_FORM_LOOKBACK)
        h2h = get_chess_h2h_series(home_team, away_team)
    except ConnectionError:
        # No live database pool: form stays unknown without noise.
        logger.debug(
            "Форма шахматистов недоступна без базы данных (%s — %s).",
            home_team, away_team,
        )
        return None, None, None
    except Exception:
        # Form is an enhancement: a database hiccup must never stop the
        # schedule or the pricing from rendering.
        logger.warning(
            "Не удалось загрузить форму шахматистов (%s — %s).",
            home_team, away_team, exc_info=True,
        )
        return None, None, None
    return home_form, away_form, h2h


def _chess_probability(
    home_record, away_record, home_team=None, away_team=None,
):
    """W/D/L probabilities for the current match from stored Elo records.

    With team names given, the Elo gap is corrected by the players'
    recent form and their personal series, and the fixed base draw rate
    is replaced by the observed draw share of their recent games.
    """
    white_elo = parse_elo_record(home_record)
    black_elo = parse_elo_record(away_record)
    if white_elo is None or black_elo is None:
        return None
    elo_adjustment = 0.0
    draw_rate = CHESS_BASE_DRAW_RATE
    if home_team and away_team:
        home_form, away_form, h2h = _chess_context(home_team, away_team)
        elo_adjustment = (
            _chess_form_elo_adjustment(home_form, away_form)
            + _chess_series_elo_adjustment(h2h)
        )
        draw_rate = _chess_dynamic_draw_rate(home_form, away_form)
    return chess_outcome_probabilities(
        white_elo + elo_adjustment,
        black_elo,
        draw_rate=draw_rate,
    )


def tennis_elo_ratings(
    results, base_elo=TENNIS_BASE_ELO, k_factor=TENNIS_ELO_K_FACTOR
):
    """Iterative Elo ratings from chronological (home, away, home_won) rows.

    Every stored match updates both players' ratings with the standard
    K-factor rule; unrated players start at ``base_elo``.
    """
    ratings = {}
    for home_team, away_team, home_won in results:
        home_key = normalize_team_name(home_team)
        away_key = normalize_team_name(away_team)
        home_elo = ratings.get(home_key, base_elo)
        away_elo = ratings.get(away_key, base_elo)
        expected_home = expected_score_from_elo(home_elo - away_elo)
        if expected_home is None:
            continue
        delta = k_factor * ((1.0 if home_won else 0.0) - expected_home)
        ratings[home_key] = home_elo + delta
        ratings[away_key] = away_elo - delta
    return ratings


def _tennis_rating_context(home_team, away_team, league_name):
    """Elo ratings of both players from stored history; fail-safe."""
    try:
        results = (
            get_tennis_results()
            if league_name is None else
            get_tennis_results(league_name)
        )
    except ConnectionError:
        # No live database pool: ratings stay unknown without noise.
        logger.debug(
            "Tennis ratings unavailable without a database connection: %s vs %s",
            home_team, away_team,
        )
        return None, None
    except Exception:
        logger.exception(
            "Unable to load tennis history for ratings: %s vs %s",
            home_team, away_team,
        )
        return None, None
    ratings = tennis_elo_ratings(results)
    home_key = normalize_team_name(home_team)
    away_key = normalize_team_name(away_team)
    return ratings.get(home_key), ratings.get(away_key)


def _tennis_match_probability(home_team, away_team, league_name=None):
    """P(first player wins the match) from Elo, falling back to win rates."""
    home_elo, away_elo = _tennis_rating_context(
        home_team, away_team, league_name
    )
    if home_elo is not None and away_elo is not None:
        return expected_score_from_elo(home_elo - away_elo)

    stats_args = (
        "tennis",
        normalize_team_name(home_team),
        normalize_team_name(away_team),
    )
    try:
        statistics = (
            get_team_win_stats(*stats_args)
            if league_name is None else
            get_team_win_stats(*stats_args, league_name)
        )
    except ConnectionError:
        # No live database pool: the win-rate fallback is unavailable.
        logger.debug(
            "Tennis win rates unavailable without a database connection: %s vs %s",
            home_team, away_team,
        )
        return None
    home_stats = statistics.get(normalize_team_name(home_team))
    away_stats = statistics.get(normalize_team_name(away_team))
    if not home_stats or not away_stats:
        return None
    home_rate = (home_stats["wins"] + 3) / (home_stats["match_count"] + 6)
    away_rate = (away_stats["wins"] + 3) / (away_stats["match_count"] + 6)
    total_rate = home_rate + away_rate
    return home_rate / total_rate if total_rate else None


def get_verdict(
    model_probability, odds, push_probability=0.0, strategy_mode=None
):
    """Возвращает текстовый вердикт на основе EV."""
    ev = calculate_ev(model_probability, odds, push_probability)
    if ev is None:
        return "⚠️ НЕДОСТАТОЧНО ДАННЫХ", None
    if strategy_mode is None:
        strategy_mode = load_user_settings()["strategy_mode"]
    preset = STRATEGY_PRESETS.get(strategy_mode)
    if preset is None:
        raise ValueError(f"Неизвестный режим стратегии: {strategy_mode}")
    qualifies = (
        ev > preset["min_ev"]
        if not preset["inclusive"]
        else ev >= preset["min_ev"]
    )
    if qualifies:
        return "✅ СТАВИТЬ", ev
    else:
        return "❌ ПРОПУСТИТЬ", ev


def _smoothed_average(team_split, field, league_average):
    if not team_split or not team_split["match_count"]:
        return league_average

    observed_average = team_split[field]
    if observed_average is None:
        return league_average

    match_count = team_split["match_count"]
    return (
        observed_average * match_count
        + league_average * SMOOTHING_MATCHES
    ) / (match_count + SMOOTHING_MATCHES)


def _normal_score_distribution(mean, standard_deviation):
    standard_deviation = max(standard_deviation, 1.0)
    maximum = min(220, max(1, math.ceil(mean + 5 * standard_deviation)))
    minimum = max(0, math.floor(mean - 5 * standard_deviation))

    def cdf(value):
        return 0.5 * (1 + math.erf(
            (value - mean) / (standard_deviation * math.sqrt(2))
        ))

    distribution = [0.0] * (maximum + 1)
    for score in range(minimum, maximum + 1):
        lower = max(-0.5, score - 0.5)
        distribution[score] = max(0.0, cdf(score + 0.5) - cdf(lower))

    total = sum(distribution)
    if total <= 0:
        return None
    return [probability / total for probability in distribution]


def _score_matrix(home_distribution, away_distribution):
    return [
        [
            home_probability * away_probability
            for away_probability in away_distribution
        ]
        for home_probability in home_distribution
    ]


def get_score_probability_matrix(
    sport, home_team, away_team, league_name=None
):
    """Build a normalized score matrix from league-scoped team statistics."""
    sport = "ufc" if sport == "mma" else sport
    stats_args = (
        sport,
        normalize_team_name(home_team),
        normalize_team_name(away_team),
    )
    goal_stats = (
        get_team_goal_stats(*stats_args)
        if league_name is None else
        get_team_goal_stats(*stats_args, league_name)
    )
    if not goal_stats:
        return None

    league_home_avg = goal_stats[0]["league_home_avg"]
    league_away_avg = goal_stats[0]["league_away_avg"]
    if (
        league_home_avg is None
        or league_away_avg is None
        or league_home_avg <= 0
        or league_away_avg <= 0
    ):
        return None

    splits = {
        (row["team_role"], row["venue"]): row
        for row in goal_stats
    }

    home_attack = _smoothed_average(
        splits.get(("home_team", "home")),
        "goals_for_avg",
        league_home_avg,
    )
    away_defence = _smoothed_average(
        splits.get(("away_team", "away")),
        "goals_against_avg",
        league_home_avg,
    )
    away_attack = _smoothed_average(
        splits.get(("away_team", "away")),
        "goals_for_avg",
        league_away_avg,
    )
    home_defence = _smoothed_average(
        splits.get(("home_team", "home")),
        "goals_against_avg",
        league_away_avg,
    )

    if sport in {"basketball", "tennis"}:
        # Basketball points and tennis games are both modeled with
        # normal per-side distributions; tennis "home"/"away" roles are
        # the arbitrary first/second player, so both sides share the
        # same default spread.
        default_sd = 12.0 if sport == "basketball" else 2.5
        home_mean = (home_attack + away_defence) / 2
        away_mean = (away_attack + home_defence) / 2
        home_sd = (
            splits.get(("home_team", "home"), {}).get("goals_for_stddev")
            or goal_stats[0].get("league_home_stddev")
            or default_sd
        )
        away_sd = (
            splits.get(("away_team", "away"), {}).get("goals_for_stddev")
            or goal_stats[0].get("league_away_stddev")
            or default_sd
        )
        home_distribution = _normal_score_distribution(home_mean, home_sd)
        away_distribution = _normal_score_distribution(away_mean, away_sd)
        if home_distribution is None or away_distribution is None:
            return None
        return _score_matrix(home_distribution, away_distribution)

    home_attack_strength = home_attack / league_home_avg
    away_defence_weakness = away_defence / league_home_avg
    away_attack_strength = away_attack / league_away_avg
    home_defence_weakness = home_defence / league_away_avg
    home_rate = (
        league_home_avg * home_attack_strength * away_defence_weakness
    )
    away_rate = (
        league_away_avg * away_attack_strength * home_defence_weakness
    )
    if (
        not math.isfinite(home_rate)
        or not math.isfinite(away_rate)
        or home_rate < 0
        or away_rate < 0
    ):
        return None

    home_distribution = [
        math.exp(-home_rate) * home_rate ** goals / math.factorial(goals)
        for goals in range(MAX_GOALS + 1)
    ]
    away_distribution = [
        math.exp(-away_rate) * away_rate ** goals / math.factorial(goals)
        for goals in range(MAX_GOALS + 1)
    ]
    matrix = _score_matrix(home_distribution, away_distribution)
    total_probability = sum(sum(row) for row in matrix)
    if total_probability <= 0:
        return None
    return [
        [probability / total_probability for probability in row]
        for row in matrix
    ]


def _score_means(score_matrix):
    home_mean = sum(
        home_score * sum(row)
        for home_score, row in enumerate(score_matrix)
    )
    away_mean = sum(
        away_score * probability
        for row in score_matrix
        for away_score, probability in enumerate(row)
    )
    return home_mean, away_mean


class _MatrixSummary:
    """Marginal distributions of a score matrix, computed once.

    Every market (totals, spreads, team totals, ...) only needs one of
    these marginal distributions, so precomputing them once per matrix
    turns each market price from a full O(n^2) matrix pass into a pass
    over a single one-dimensional distribution.
    """

    def __init__(self, score_matrix):
        self.total_dist = {}
        self.margin_dist = {}
        self.home_dist = {}
        self.away_dist = {}
        self.home_win = 0.0
        self.away_win = 0.0
        self.draw = 0.0
        self.both_scored = 0.0
        for home_goals, row in enumerate(score_matrix):
            for away_goals, score_probability in enumerate(row):
                if not score_probability:
                    continue
                self.total_dist[home_goals + away_goals] = (
                    self.total_dist.get(home_goals + away_goals, 0.0)
                    + score_probability
                )
                self.margin_dist[home_goals - away_goals] = (
                    self.margin_dist.get(home_goals - away_goals, 0.0)
                    + score_probability
                )
                self.home_dist[home_goals] = (
                    self.home_dist.get(home_goals, 0.0) + score_probability
                )
                self.away_dist[away_goals] = (
                    self.away_dist.get(away_goals, 0.0) + score_probability
                )
                if home_goals > away_goals:
                    self.home_win += score_probability
                elif home_goals < away_goals:
                    self.away_win += score_probability
                else:
                    self.draw += score_probability
                if home_goals > 0 and away_goals > 0:
                    self.both_scored += score_probability


def _top_score_cells(score_matrix, count):
    """The `count` most likely exact scorelines of a score matrix.

    Ties break toward the lower score so the ordering is deterministic.
    """
    cells = [
        (home_goals, away_goals, probability)
        for home_goals, row in enumerate(score_matrix)
        for away_goals, probability in enumerate(row)
        if probability > 0
    ]
    cells.sort(key=lambda cell: (-cell[2], cell[0], cell[1]))
    return [
        ((home_goals, away_goals), probability)
        for home_goals, away_goals, probability in cells[:count]
    ]


def _margin_outcomes(distribution, line, tolerance=1e-9):
    """Win/push probabilities for over (margin = value - line)."""
    win_probability = 0.0
    push_probability = 0.0
    for value, probability in sorted(distribution.items()):
        margin = value - line
        if abs(margin) <= tolerance:
            push_probability += probability
        elif margin > 0:
            win_probability += probability
    return win_probability, push_probability


def _market_probabilities(
    score_matrix, quote, sport="football", summary=None,
):
    if summary is None:
        summary = _MatrixSummary(score_matrix)
    market_type = quote["market_type"]
    selection = quote["selection"]
    line = float(quote["market_line"])

    if market_type == "moneyline":
        if sport in {"hockey", "basketball"}:
            # Regular-time draws are decided in overtime, so the draw
            # probability is split evenly between both sides. A draw
            # quote has no model price here.
            if selection == "draw":
                return None
            if selection == "home":
                return summary.home_win + summary.draw / 2, 0.0
            if selection == "away":
                return summary.away_win + summary.draw / 2, 0.0
            return None
        win_probability = {
            "home": summary.home_win,
            "draw": summary.draw,
            "away": summary.away_win,
        }.get(selection)
        if win_probability is None:
            return None
        return win_probability, 0.0

    if market_type == "total":
        if selection not in {"over", "under"}:
            return None
        if selection == "over":
            return _margin_outcomes(summary.total_dist, line)
        under_distribution = {
            -total: probability
            for total, probability in summary.total_dist.items()
        }
        return _margin_outcomes(under_distribution, -line)

    if market_type == "spread":
        if selection not in {"home", "away"}:
            return None
        if selection == "home":
            return _margin_outcomes(summary.margin_dist, line)
        away_distribution = {
            -goals_margin: probability
            for goals_margin, probability in summary.margin_dist.items()
        }
        return _margin_outcomes(away_distribution, -line)

    if market_type == "team_total":
        if selection not in {
            "home_over", "home_under", "away_over", "away_under"
        }:
            return None
        team_distribution = (
            summary.home_dist if selection.startswith("home_")
            else summary.away_dist
        )
        if selection.endswith("_over"):
            return _margin_outcomes(team_distribution, line)
        under_distribution = {
            -score: probability
            for score, probability in team_distribution.items()
        }
        return _margin_outcomes(under_distribution, -line)

    if market_type == "both_teams_to_score":
        if selection not in {"yes", "no"}:
            return None
        if selection == "yes":
            return summary.both_scored, 0.0
        return 1 - summary.both_scored, 0.0

    if market_type == "correct_score":
        match = re.fullmatch(r"\s*(\d+)\s*:\s*(\d+)\s*", str(selection))
        if match is None:
            return None
        home_goals, away_goals = (int(value) for value in match.groups())
        try:
            return score_matrix[home_goals][away_goals], 0.0
        except IndexError:
            # A scoreline beyond the model grid cannot happen by design.
            return 0.0, 0.0

    return None


def _no_vig_market_probabilities(odds_rows, sport="football"):
    """Normalize complete bookmaker markets to probabilities without margin."""
    expected_selections = {
        "total": {"over", "under"},
        "spread": {"home", "away"},
        "both_teams_to_score": {"yes", "no"},
    }
    grouped_quotes = {}

    for index, quote in enumerate(odds_rows):
        market_type = quote.get("market_type")
        if market_type == "moneyline":
            expected = (
                {"home", "away"}
                if sport in {"hockey", "basketball", "ufc", "mma", "tennis"}
                else {"home", "draw", "away"}
            )
        else:
            expected = expected_selections.get(market_type)
        if expected is None:
            continue

        try:
            odds = float(quote["odds"])
            line = float(quote.get("market_line") or 0)
        except (KeyError, TypeError, ValueError):
            continue
        if not math.isfinite(odds) or odds <= 1:
            continue

        bookmaker = quote.get("bookmaker_key") or quote.get("bookmaker")
        line_key = 0.0 if market_type == "moneyline" else abs(line)
        group_key = (market_type, bookmaker, line_key)
        grouped_quotes.setdefault(group_key, {})[quote.get("selection")] = (
            index,
            odds,
        )

    no_vig_probabilities = {}
    for (market_type, _, _), selections in grouped_quotes.items():
        if market_type == "moneyline":
            expected = (
                {"home", "away"}
                if sport in {"hockey", "basketball", "ufc", "mma", "tennis"}
                else {"home", "draw", "away"}
            )
        else:
            expected = expected_selections[market_type]
        if set(selections) != expected:
            continue

        implied_probabilities = {
            selection: 1 / odds
            for selection, (_, odds) in selections.items()
        }
        overround = sum(implied_probabilities.values())
        if not math.isfinite(overround) or overround <= 0:
            continue

        market_margin = overround - 1
        for selection, implied_probability in implied_probabilities.items():
            index = selections[selection][0]
            no_vig_probabilities[index] = {
                "probability": implied_probability / overround,
                "margin": market_margin,
            }

    return no_vig_probabilities


def _blend_market_probability(
    model_probability,
    push_probability,
    market_probability,
):
    if market_probability is None or push_probability >= 1:
        return model_probability

    non_push_probability = 1 - push_probability
    model_conditional_probability = model_probability / non_push_probability
    blended_conditional_probability = (
        (1 - MARKET_PROBABILITY_WEIGHT) * model_conditional_probability
        + MARKET_PROBABILITY_WEIGHT * market_probability
    )
    return blended_conditional_probability * non_push_probability


def _outcome_label(
    market_type, selection, line, home_team, away_team, sport="football"
):
    if market_type == "moneyline":
        if sport == "chess":
            if selection == "home":
                return f"Победа белых: {display_team_name(home_team)} (П1)"
            if selection == "draw":
                return "Ничья (Х)"
            if selection == "away":
                return f"Победа чёрных: {display_team_name(away_team)} (П2)"
            return None
        if selection == "home":
            return f"Победа: {display_team_name(home_team)} (П1)"
        if selection == "draw":
            return "Ничья (Х)"
        if selection == "away":
            return f"Победа: {display_team_name(away_team)} (П2)"
    elif market_type == "total":
        if selection not in {"over", "under"}:
            return None
        direction = "больше" if selection == "over" else "меньше"
        shorthand = "ТБ" if selection == "over" else "ТМ"
        return f"Общий тотал: {direction} {line:g} ({shorthand} {line:g})"
    elif market_type == "spread":
        if selection not in {"home", "away"}:
            return None
        team = home_team if selection == "home" else away_team
        return f"Фора {display_team_name(team)} ({line:+g})"
    elif market_type == "team_total":
        is_home_team = selection.startswith("home_")
        team = home_team if is_home_team else away_team
        team_number = "1" if is_home_team else "2"
        direction = "больше" if selection.endswith("_over") else "меньше"
        market_code = "ИТБ" if selection.endswith("_over") else "ИТМ"
        metric = {
            "football": "Голы",
            "hockey": "Шайбы",
            "basketball": "Очки",
        }.get(sport, "Голы")
        return (
            f"{metric} {display_team_name(team)}: {direction} {line:g} "
            f"({market_code}{team_number} {line:g})"
        )
    elif market_type == "both_teams_to_score":
        return "Обе забьют: Да" if selection == "yes" else "Обе забьют: Нет"
    elif market_type == "correct_score":
        score = str(selection).replace(" ", "")
        return f"Точный счёт: {score}" if score else None
    return None


def _fighter_record_rate(record):
    if not isinstance(record, str):
        return None
    match = re.match(r"\s*(\d+)\s*-\s*(\d+)\s*-\s*(\d+)", record)
    if not match:
        return None
    wins, losses, draws = (int(value) for value in match.groups())
    total = wins + losses + draws
    if not total:
        return None
    return (wins + draws / 2 + 3) / (total + 6)


def _ufc_statistics_probability(
    home_team, away_team, league_name, odds_rows=None,
    home_record=None, away_record=None,
):
    if odds_rows:
        for quote in odds_rows:
            home_record = home_record or quote.get("home_record")
            away_record = away_record or quote.get("away_record")
            if home_record and away_record:
                break
    home_rate = _fighter_record_rate(home_record)
    away_rate = _fighter_record_rate(away_record)
    if home_rate is not None and away_rate is not None:
        total_rate = home_rate + away_rate
        return home_rate / total_rate if total_rate else None

    stats_args = (
        "ufc",
        normalize_team_name(home_team),
        normalize_team_name(away_team),
    )
    statistics = (
        get_team_win_stats(*stats_args)
        if league_name is None else
        get_team_win_stats(*stats_args, league_name)
    )
    home_stats = statistics.get(normalize_team_name(home_team))
    away_stats = statistics.get(normalize_team_name(away_team))
    if not home_stats or not away_stats:
        return None

    home_rate = (home_stats["wins"] + 3) / (home_stats["match_count"] + 6)
    away_rate = (away_stats["wins"] + 3) / (away_stats["match_count"] + 6)
    total_rate = home_rate + away_rate
    return home_rate / total_rate if total_rate else None


def _match_analysis_strengths(sport, home_team, away_team, league_name):
    sport = "ufc" if sport == "mma" else sport
    if sport not in {"football", "hockey", "basketball"}:
        return None

    stats_args = (
        sport,
        normalize_team_name(home_team),
        normalize_team_name(away_team),
    )
    goal_stats = (
        get_team_goal_stats(*stats_args)
        if league_name is None else
        get_team_goal_stats(*stats_args, league_name)
    )
    if not goal_stats:
        return None

    league_home_avg = goal_stats[0].get("league_home_avg")
    league_away_avg = goal_stats[0].get("league_away_avg")
    if (
        isinstance(league_home_avg, bool)
        or not isinstance(league_home_avg, (int, float))
        or not math.isfinite(league_home_avg)
        or isinstance(league_away_avg, bool)
        or not isinstance(league_away_avg, (int, float))
        or not math.isfinite(league_away_avg)
        or league_home_avg <= 0
        or league_away_avg <= 0
    ):
        return None

    splits = {
        (row["team_role"], row["venue"]): row for row in goal_stats
    }
    home_attack = _smoothed_average(
        splits.get(("home_team", "home")),
        "goals_for_avg",
        league_home_avg,
    )
    home_defense = _smoothed_average(
        splits.get(("home_team", "home")),
        "goals_against_avg",
        league_away_avg,
    )
    away_attack = _smoothed_average(
        splits.get(("away_team", "away")),
        "goals_for_avg",
        league_away_avg,
    )
    away_defense = _smoothed_average(
        splits.get(("away_team", "away")),
        "goals_against_avg",
        league_home_avg,
    )
    return {
        "home_attack": home_attack / league_home_avg,
        "home_defense": home_defense / league_away_avg,
        "away_attack": away_attack / league_away_avg,
        "away_defense": away_defense / league_home_avg,
    }


def _is_probability(value):
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and 0 <= value <= 1
    )


def generate_match_analysis_summary(
    sport,
    home_team,
    away_team,
    expected_home,
    expected_away,
    markets,
    league_name=None,
    home_record=None,
    away_record=None,
):
    """Create a concise, evidence-based three-part match analysis."""
    home_name = display_team_name(home_team)
    away_name = display_team_name(away_team)
    is_ufc = sport in {"ufc", "mma"}
    score_units = {
        "football": "xG",
        "hockey": "шайбы",
        "basketball": "очка",
        "tennis": "гейма",
    }
    has_expected_scores = all(
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        for value in (expected_home, expected_away)
    )
    is_chess = sport == "chess"
    if is_chess:
        white_elo = parse_elo_record(home_record)
        black_elo = parse_elo_record(away_record)
        if white_elo is not None and black_elo is not None:
            difference = white_elo + CHESS_WHITE_ELO_ADVANTAGE - black_elo
            favourite = home_name if difference > 0 else away_name
            scenario_text = (
                f"Сценарий партии: {home_name} (Эло {white_elo}, белые) — "
                f"{away_name} (Эло {black_elo}, чёрные). Перевес с учётом "
                f"бонуса первого хода белых (+{CHESS_WHITE_ELO_ADVANTAGE:g} Эло): "
                f"{difference:+g} в пользу {favourite}; вероятности исходов "
                "(победа белых, ничья, победа чёрных) рассчитаны по "
                "логистической модели Эло и скорректированы формой "
                f"соперников за последние {CHESS_FORM_LOOKBACK:g} партий и "
                "счётом их личной серии (при наличии истории в базе). Итог "
                "также зависит от текущей формы соперников по последним "
                "партиям (кольцевые диаграммы карточки)."
            )
        else:
            scenario_text = (
                "Сценарий партии: рейтинги Эло соперников неизвестны, "
                "оценка вероятностей опирается на доступные коэффициенты."
            )
    elif (
        not is_ufc
        and has_expected_scores
    ):
        total = expected_home + expected_away
        margin = expected_home - expected_away
        thresholds = {
            "football": (2.1, 3.0, 0.35),
            "hockey": (4.5, 6.5, 0.7),
            "basketball": (195, 230, 6.5),
            "tennis": (20.5, 27.5, 2.5),
        }
        low_total, high_total, clear_margin = thresholds.get(
            sport, (0, 0, 0)
        )
        if total < low_total:
            tempo = "сдержанный"
        elif total > high_total:
            tempo = "высокий"
        else:
            tempo = "умеренный"
        if margin > clear_margin:
            scenario = f"модель склоняется к {home_name}"
        elif margin < -clear_margin:
            scenario = f"модель склоняется к {away_name}"
        else:
            scenario = "ожидается близкая игра без явного перевеса по счёту"
        scenario_text = (
            f"Сценарий игры и темп: {tempo}; ожидаемый результат — "
            f"{home_name} {expected_home:.2f} — {expected_away:.2f} "
            f"{away_name} ({score_units.get(sport, 'единиц')}, "
            f"суммарно {total:.2f}). {scenario}."
        )
        strengths = _match_analysis_strengths(
            sport, home_team, away_team, league_name
        )
        if strengths:
            relative = lambda value: f"{(value - 1) * 100:+.0f}%"
            scenario_text += (
                f" Сила атаки к среднему лиги: {home_name} "
                f"{relative(strengths['home_attack'])}, {away_name} "
                f"{relative(strengths['away_attack'])}; уязвимость защиты "
                f"(допущенные голы/очки к среднему): {home_name} "
                f"{relative(strengths['home_defense'])}, {away_name} "
                f"{relative(strengths['away_defense'])}."
            )
    elif is_ufc:
        scenario_text = (
            f"Сценарий боя: {home_name} ({home_record or 'рекорд не указан'}) "
            f"против {away_name} ({away_record or 'рекорд не указан'}); "
            "оценка вероятности строится по статистике бойцов и доступным "
            "котировкам, а не по голевой модели."
        )
    else:
        scenario_text = (
            "Сценарий игры и темп: данных недостаточно для оценки ожидаемого "
            "счёта; разбор опирается на вероятности доступных рынков."
        )

    priced_markets = []
    for market in markets:
        probability = market.get("raw_model_prob")
        if probability is None:
            probability = market.get("model_prob")
        odds = market.get("odds")
        if (
            not _is_probability(probability)
            or isinstance(odds, bool)
            or not isinstance(odds, (int, float))
            or not math.isfinite(odds)
            or odds <= 1
        ):
            continue
        market_probability = market.get("market_prob")
        probability_source = "оценка по коэффициенту"
        if not _is_probability(market_probability):
            market_probability = 1 / odds
        else:
            probability_source = "вероятность линии без маржи"
        priced_markets.append((
            abs(probability - market_probability),
            probability - market_probability,
            market,
            probability,
            market_probability,
            probability_source,
        ))

    if priced_markets:
        priced_markets.sort(key=lambda item: item[0], reverse=True)
        discrepancies = []
        for _, difference, market, model_probability, line_probability, source in (
            priced_markets[:2]
        ):
            if difference > 0.005:
                direction = "модель видит недооценку"
            elif difference < -0.005:
                direction = "модель видит переоценку"
            else:
                direction = "существенного перекоса нет"
            discrepancies.append(
                f"{market.get('outcome', 'Исход')}: модель "
                f"{model_probability * 100:.1f}% против {line_probability * 100:.1f}% "
                f"({source}, {difference * 100:+.1f} п.п.; кэф. "
                f"{market['odds']:.2f}) — {direction}"
            )
        line_text = (
            "Сравнение с линией букмекера: "
            + "; ".join(discrepancies)
            + "."
        )
    else:
        line_text = (
            "Сравнение с линией букмекера: доступных коэффициентов для "
            "сравнения нет."
        )

    candidate_markets = [
        market for market in markets
        if _is_probability(market.get("model_prob"))
    ]
    main_market = max(
        candidate_markets,
        key=lambda market: market["model_prob"],
        default=None,
    )
    if main_market is None:
        assumption_text = (
            "Главное предположение модели: недостаточно данных, чтобы "
            "выделить наиболее вероятный исход."
        )
    else:
        probability = main_market["model_prob"]
        details = f"{main_market.get('outcome', 'исход')} — {probability * 100:.1f}%"
        if main_market.get("odds") is not None:
            details += f" при коэффициенте {main_market['odds']:.2f}"
        if is_ufc:
            assumption_text = (
                f"Главное предположение модели: по статистике бойцов наиболее "
                f"вероятен {details}; итог зависит от того, насколько их "
                "прошлые результаты отражают текущую форму."
            )
        elif is_chess:
            assumption_text = (
                f"Главное предположение модели: по разнице рейтингов Эло и "
                f"цвету фигур наиболее вероятен {details}; итог зависит от "
                "текущей формы соперников и точности их игры в партии."
            )
        else:
            assumption_text = (
                f"Главное предположение модели: базовый сценарий — {details}; "
                "оценка учитывает силу атаки и уязвимость защиты, но не "
                "предсказывает конкретные игровые эпизоды."
            )

    return "\n\n".join((
        scenario_text,
        line_text,
        assumption_text,
    ))


def analyze_match(
    sport, home_team, away_team, odds_rows, league_name=None,
    strategy_mode=None, home_record=None, away_record=None,
):
    """Estimate offered markets with sport-specific score or fighter models."""
    results = []
    if not odds_rows:
        return results
    if strategy_mode is None:
        strategy_mode = load_user_settings()["strategy_mode"]

    if league_name is None:
        league_name = next(
            (quote.get("league_name") for quote in odds_rows
             if quote.get("league_name")),
            None,
        )
    is_ufc = sport in {"ufc", "mma"}
    is_tennis = sport == "tennis"
    model_sport = "ufc" if is_ufc else sport
    if is_ufc or sport == "chess":
        score_matrix = None
    elif league_name is None:
        score_matrix = get_score_probability_matrix(
            model_sport, home_team, away_team
        )
    else:
        score_matrix = get_score_probability_matrix(
            model_sport, home_team, away_team, league_name
        )
    expected_home_score, expected_away_score = (
        _score_means(score_matrix)
        if score_matrix is not None else (None, None)
    )
    matrix_summary = (
        _MatrixSummary(score_matrix) if score_matrix is not None else None
    )
    fighter_probability = (
        _ufc_statistics_probability(
            home_team, away_team, league_name, odds_rows
        )
        if is_ufc else None
    )
    no_vig_probabilities = _no_vig_market_probabilities(
        odds_rows, model_sport
    )
    chess_probability = (
        _chess_probability(
            home_record, away_record, home_team, away_team
        )
        if sport == "chess" else None
    )
    tennis_probability = (
        _tennis_match_probability(home_team, away_team, league_name)
        if sport == "tennis" else None
    )
    for quote_index, quote in enumerate(odds_rows):
        market_type = quote["market_type"]
        selection = quote["selection"]
        line = float(quote["market_line"])
        outcome = _outcome_label(
            market_type, selection, line, home_team, away_team, model_sport
        )
        if outcome is None:
            continue

        model_probability = None
        raw_model_probability = None
        market_data = None
        push_probability = 0.0
        ev = None
        if is_ufc and selection not in {"home", "away"}:
            # Draws are not modelled for MMA: never price a draw quote
            # with a fighter win probability.
            verdict = "⚠️ НЕДОСТАТОЧНО ДАННЫХ"
        elif is_ufc:
            market_data = no_vig_probabilities.get(quote_index)
            market_probability = (
                market_data["probability"] if market_data else None
            )
            if fighter_probability is None and market_probability is None:
                verdict = "⚠️ НЕДОСТАТОЧНО ДАННЫХ"
            else:
                raw_model_probability = fighter_probability
                if fighter_probability is None:
                    model_probability = market_probability
                elif market_probability is None:
                    model_probability = fighter_probability
                else:
                    model_probability = _blend_market_probability(
                        fighter_probability, 0.0, market_probability
                    )
                if selection == "away":
                    raw_model_probability = (
                        1 - fighter_probability
                        if fighter_probability is not None else None
                    )
                    if fighter_probability is not None and market_probability is not None:
                        model_probability = 1 - _blend_market_probability(
                            fighter_probability,
                            0.0,
                            1 - market_probability,
                        )
                    elif fighter_probability is not None:
                        model_probability = 1 - fighter_probability
                    elif market_probability is not None:
                        model_probability = market_probability
                verdict, ev = get_verdict(
                    model_probability, quote["odds"], strategy_mode=strategy_mode
                )
        elif sport == "chess":
            if chess_probability is None or (
                market_type != "moneyline"
                or selection not in {"home", "draw", "away"}
            ):
                verdict = "⚠️ НЕДОСТАТОЧНО ДАННЫХ"
            else:
                raw_model_probability = chess_probability[selection]
                market_data = no_vig_probabilities.get(quote_index)
                market_probability = (
                    market_data["probability"] if market_data else None
                )
                model_probability = _blend_market_probability(
                    raw_model_probability, 0.0, market_probability
                )
                verdict, ev = get_verdict(
                    model_probability,
                    quote["odds"],
                    strategy_mode=strategy_mode,
                )
        elif is_tennis and market_type == "moneyline":
            # A tennis score matrix models games, not match wins (a
            # player can take the match on equal games), so the match
            # winner comes from the Elo model instead.
            if selection not in {"home", "away"}:
                verdict = "⚠️ НЕДОСТАТОЧНО ДАННЫХ"
            else:
                selection_probability = (
                    tennis_probability
                    if selection == "home"
                    else (
                        1 - tennis_probability
                        if tennis_probability is not None else None
                    )
                )
                market_data = no_vig_probabilities.get(quote_index)
                market_probability = (
                    market_data["probability"] if market_data else None
                )
                if selection_probability is None and market_probability is None:
                    verdict = "⚠️ НЕДОСТАТОЧНО ДАННЫХ"
                else:
                    raw_model_probability = (
                        selection_probability
                        if selection_probability is not None
                        else market_probability
                    )
                    if market_probability is not None:
                        model_probability = _blend_market_probability(
                            raw_model_probability, 0.0, market_probability
                        )
                    else:
                        model_probability = raw_model_probability
                    verdict, ev = get_verdict(
                        model_probability, quote["odds"], strategy_mode=strategy_mode
                    )
        elif score_matrix is None:
            verdict = "⚠️ НЕДОСТАТОЧНО ДАННЫХ"
        else:
            probabilities = _market_probabilities(
                score_matrix, quote, model_sport, summary=matrix_summary
            )
            if probabilities is None:
                continue
            raw_model_probability, push_probability = probabilities
            market_data = no_vig_probabilities.get(quote_index)
            market_probability = (
                market_data["probability"] if market_data else None
            )
            model_probability = _blend_market_probability(
                raw_model_probability,
                push_probability,
                market_probability,
            )
            verdict, ev = get_verdict(
                model_probability,
                quote["odds"],
                push_probability,
                strategy_mode,
            )

        results.append({
            "outcome": outcome,
            "market_type": market_type,
            "market_line": line,
            "selection": selection,
            "odds": quote["odds"],
            "model_prob": model_probability,
            "recommended_fraction": recommended_kelly_fraction(
                model_probability,
                quote["odds"],
                strategy_mode=strategy_mode,
                expected_value=ev,
            ),
            "raw_model_prob": raw_model_probability,
            "market_prob": (
                market_data["probability"]
                if market_data else None
            ),
            "market_margin": (
                market_data["margin"]
                if market_data else None
            ),
            "push_prob": push_probability,
            "ev": ev,
            "verdict": verdict,
            "bookmaker": quote.get("bookmaker", "ESPN"),
            "last_updated_at": quote.get("last_updated_at"),
            "expected_home_score": expected_home_score,
            "expected_away_score": expected_away_score,
        })
    return results


def generate_markets(
    sport, home_team, away_team, league_name=None,
    home_record=None, away_record=None,
):
    """Generate standard model-priced markets even when odds are unavailable."""
    is_ufc = sport in {"ufc", "mma"}
    expected_home_score = None
    expected_away_score = None
    if is_ufc:
        home_probability = _ufc_statistics_probability(
            home_team,
            away_team,
            league_name,
            home_record=home_record,
            away_record=away_record,
        )
        if home_probability is None:
            return []
        candidates = [
            ("moneyline", 0.0, "home", home_probability),
            ("moneyline", 0.0, "away", 1 - home_probability),
        ]
    elif sport == "chess":
        chess_probability = _chess_probability(
            home_record, away_record, home_team, away_team
        )
        if chess_probability is None:
            return []
        candidates = [
            ("moneyline", 0.0, "home", chess_probability["home"]),
            ("moneyline", 0.0, "draw", chess_probability["draw"]),
            ("moneyline", 0.0, "away", chess_probability["away"]),
        ]
    elif sport == "tennis":
        # Match winner from Elo; game totals and handicaps from the
        # per-player normal games model.
        candidates = []
        home_probability = _tennis_match_probability(
            home_team, away_team, league_name
        )
        if home_probability is not None:
            candidates.extend((
                ("moneyline", 0.0, "home", home_probability),
                ("moneyline", 0.0, "away", 1 - home_probability),
            ))
        matrix = (
            get_score_probability_matrix(sport, home_team, away_team)
            if league_name is None else
            get_score_probability_matrix(
                sport, home_team, away_team, league_name
            )
        )
        if matrix is not None:
            expected_home_score, expected_away_score = _score_means(matrix)
            matrix_summary = _MatrixSummary(matrix)

            def model_probability(market_type, selection, line):
                probability, _ = _market_probabilities(
                    matrix,
                    {
                        "market_type": market_type,
                        "selection": selection,
                        "market_line": line,
                    },
                    sport,
                    summary=matrix_summary,
                )
                return probability

            total_mean = expected_home_score + expected_away_score
            for line in (
                round(total_mean - 6.5, 1),
                round(total_mean - 2.5, 1),
                round(total_mean + 1.5, 1),
                round(total_mean + 5.5, 1),
            ):
                for selection in ("over", "under"):
                    probability = model_probability("total", selection, line)
                    candidates.append(("total", line, selection, probability))
            for spread_line in (-3.5, -1.5, 1.5, 3.5):
                for selection, line in (
                    ("home", spread_line),
                    ("away", -spread_line),
                ):
                    probability = model_probability("spread", selection, line)
                    candidates.append(("spread", line, selection, probability))
        if not candidates:
            return []
    else:
        sport = "ufc" if sport == "mma" else sport
        if league_name is None:
            matrix = get_score_probability_matrix(
                sport, home_team, away_team
            )
        else:
            matrix = get_score_probability_matrix(
                sport, home_team, away_team, league_name
            )
        if matrix is None:
            return []
        expected_home_score, expected_away_score = _score_means(matrix)
        matrix_summary = _MatrixSummary(matrix)

        def model_probability(market_type, selection, line):
            probability, _ = _market_probabilities(
                matrix,
                {
                    "market_type": market_type,
                    "selection": selection,
                    "market_line": line,
                },
                sport,
                summary=matrix_summary,
            )
            return probability

        candidates = []
        outcomes = (
            ("home", "draw", "away")
            if sport == "football"
            else ("home", "away")
        )
        for selection in outcomes:
            probability = model_probability("moneyline", selection, 0)
            candidates.append(("moneyline", 0.0, selection, probability))

        if sport in {"football", "hockey"}:
            total_lines = (
                (0.5, 1.5, 2.5, 3.5, 4.5)
                if sport == "football" else (3.5, 4.5, 5.5, 6.5, 7.5)
            )
            for line in total_lines:
                for selection in ("over", "under"):
                    probability = model_probability("total", selection, line)
                    candidates.append(("total", line, selection, probability))
            for spread_line in (-1.5, -0.5, 0.5, 1.5):
                for selection, line in (
                    ("home", spread_line),
                    ("away", -spread_line),
                ):
                    probability = model_probability("spread", selection, line)
                    candidates.append(("spread", line, selection, probability))
            for selection in (
                "home_over", "home_under", "away_over", "away_under"
            ):
                lines = (
                    (1.5,)
                    if sport == "hockey" and selection.endswith("_over")
                    else (0.5, 1.5)
                )
                for line in lines:
                    probability = model_probability(
                        "team_total", selection, line
                    )
                    candidates.append(
                        ("team_total", line, selection, probability)
                    )
            for selection in ("yes", "no"):
                probability = model_probability(
                    "both_teams_to_score", selection, 0
                )
                candidates.append(
                    ("both_teams_to_score", 0.0, selection, probability)
                )
            if sport == "football":
                for (home_goals, away_goals), probability in (
                    _top_score_cells(matrix, CORRECT_SCORE_MARKET_SIZE)
                ):
                    candidates.append((
                        "correct_score",
                        0.0,
                        f"{home_goals}:{away_goals}",
                        probability,
                    ))
        else:
            home_mean, away_mean = _score_means(matrix)
            total_mean = home_mean + away_mean
            for line in (
                round(total_mean - 15.5, 1),
                round(total_mean - 5.5, 1),
                round(total_mean + 4.5, 1),
                round(total_mean + 14.5, 1),
            ):
                for selection in ("over", "under"):
                    probability = model_probability("total", selection, line)
                    candidates.append(("total", line, selection, probability))
            for spread_line in (-10.5, -5.5, 5.5, 10.5):
                for selection, line in (
                    ("home", spread_line),
                    ("away", -spread_line),
                ):
                    probability = model_probability("spread", selection, line)
                    candidates.append(("spread", line, selection, probability))
            for team, mean in (("home", home_mean), ("away", away_mean)):
                for line in (
                    round(mean - 10.5, 1),
                    round(mean - 0.5, 1),
                    round(mean + 9.5, 1),
                ):
                    for direction in ("over", "under"):
                        selection = f"{team}_{direction}"
                        probability = model_probability(
                            "team_total", selection, line
                        )
                        candidates.append(
                            ("team_total", line, selection, probability)
                        )

    return [
        {
            "market_type": market_type,
            "market_line": line,
            "selection": selection,
            "outcome": _outcome_label(
                market_type,
                selection,
                line,
                home_team,
                away_team,
                "ufc" if is_ufc else sport,
            ),
            "model_prob": probability,
            "odds": None,
            "expected_home_score": expected_home_score,
            "expected_away_score": expected_away_score,
        }
        for market_type, line, selection, probability in candidates
    ]
