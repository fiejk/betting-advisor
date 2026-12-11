# tennis_provider.py
"""Альтернативный источник теннисного расписания: Tennis Explorer.

Sofascore (прежний дополнительный источник) отвечает HTTP 403 на всех
хостах, а ESPN в теннисном scoreboard вне игровых дней отдаёт только
турниры-«заглушки» без участников. Tennis Explorer — открытая страница
расписания без API-ключа и без антибот-барьера: матчи ATP, WTA и
Challenger с участниками, временем старта и коэффициентами.

Адаптер независим: не знает ни о базе, ни о GUI, ни о модели. Родитель
(odds_collector) сам решает, когда вызывать провайдер и как мержить
результаты со строками ESPN. Никаких фиктивных матчей: пустой или
ошибочный ответ — пустой список и причина в health-отчёте.
"""
import logging
import re
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

import requests

logger = logging.getLogger(__name__)

MATCHES_URL = (
    "https://www.tennisexplorer.com/matches/"
    "?type=all&year={year}&month={month}&day={day}"
)
# Страницы завершённых матчей: тот же табличный формат, что и
# расписание, плюс td.result (выигранные сеты) и td.score (геймы).
RESULTS_URL = (
    "https://www.tennisexplorer.com/results/"
    "?type=all&year={year}&month={month}&day={day}"
)
SOURCE_NAME = "tennisexplorer"
SOURCE_TITLE = "Tennis Explorer"

_DEFAULT_TIMEOUT = 20.0

# Сегменты тура на странице. Challenger и ITF отличаются названием
# турнира («... challenger», «... itf»), т.к. сайт делит только по туру.
_TOUR_SEGMENTS = (
    ("atp-men", "ATP"),
    ("wta-women", "WTA"),
    ("wta-men", "WTA"),
    ("chall", "Challenger"),
)


def _last_sunday_day(year, month):
    """Число последнего воскресенья месяца (правило перехода EU/DST)."""
    if month == 12:
        last_day = datetime(year + 1, 1, 1) - timedelta(days=1)
    else:
        last_day = datetime(year, month + 1, 1) - timedelta(days=1)
    return last_day.day - ((last_day.weekday() + 1) % 7)


def _cet_offset_hours(moment_utc):
    """Смещение Центральной Европы: +1 (CET) зимой, +2 (CEST) летом.

    zoneinfo на Windows требует пакета tzdata, которого нет в
    requirements, поэтому переход вычисляется по правилам EU напрямую:
    последнее воскресенье марта 01:00 UTC → летнее время.
    """
    year = moment_utc.year
    dst_start = datetime(year, 3, _last_sunday_day(year, 3), 1, 0)
    dst_end = datetime(year, 10, _last_sunday_day(year, 10), 1, 0)
    naive = moment_utc.replace(tzinfo=None)
    if dst_start <= naive < dst_end:
        return 2
    return 1


def _cet_to_utc(naive_local):
    """Локальное время страницы (CET/CEST) → aware UTC datetime."""
    offset = _cet_offset_hours(
        naive_local.replace(tzinfo=timezone.utc)
    )
    return naive_local.replace(tzinfo=timezone.utc) - timedelta(
        hours=offset
    )


class _ScheduleParser(HTMLParser):
    """Разбор таблицы «matches» Tennis Explorer.

    Структура страницы: заголовок турнира (tr.head) со ссылкой вида
    «/next-gen-atp-finals/2026/atp-men/», затем пары строк матча:
    первая — td.first.time («14:00») + первый игрок (td.t-name a с
    /player/…), вторая — второй игрок. Коэффициенты — td.course
    (rowspan=2): домашний и гостевой. Id матча — ссылка
    «/match-detail/?id=3398660».
    """

    def __init__(self):
        super().__init__()
        self.matches = []
        self._league = None
        self._tournament = None
        self._current = None
        self._row_kind = None  # None | 'head' | 'player1' | 'player2'
        self._cell_classes = None
        self._buf = []
        self._href = None
        self._course_values = []
        # Время стоит в ячейке ДО ссылки первого игрока, поэтому
        # запоминается на уровне строки матча.
        self._pending_time = None
        # Поля страницы результатов: выигранные сеты и геймы по сетам
        # для каждой из двух строк матча. <sup> внутри td.score —
        # тай-брейк («7<sup>3</sup>»), его цифры в счёт не входят.
        self._in_sup = False
        self._row_results = []
        self._row_scores = []
        self._p1_sets = None
        self._p1_scores = []

    def handle_starttag(self, tag, attrs):
        if tag == "sup":
            self._in_sup = True
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        if tag == "tr":
            if "head" in classes and "flags" in classes:
                self._row_kind = "head"
            elif self._current is not None:
                self._row_kind = "player2"
            else:
                self._row_kind = "player1"
                self._pending_time = None
                self._course_values = []
                self._row_results = []
                self._row_scores = []
        elif tag == "td":
            self._cell_classes = classes
            self._buf = []
        elif tag == "a":
            # Ссылки внутри ячейки времени (стримы, ТВ) сбрасывают
            # буфер — время нужно извлечь до этого.
            if (
                self._pending_time is None
                and self._cell_classes
                and "first" in self._cell_classes
                and "time" in self._cell_classes
            ):
                found = re.search(
                    r"\b(\d{1,2}:\d{2})\b", "".join(self._buf)
                )
                if found:
                    self._pending_time = found.group(1)
            self._href = attrs.get("href")
            self._buf = []

    def handle_data(self, data):
        if self._in_sup:
            return
        if self._href is not None or self._cell_classes is not None:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if tag == "sup":
            self._in_sup = False
        elif tag == "a":
            self._consume_link()
        elif tag == "td":
            self._consume_cell()
        elif tag == "tr":
            self._finish_row()

    # --- parts -------------------------------------------------------------

    def _consume_link(self):
        text = "".join(self._buf).strip()
        href = self._href
        self._href = None
        self._buf = []
        if not href:
            return
        if self._row_kind == "head" and text:
            if "type=double" in href:
                # Парные матчи: модель считает одиночные встречи, а
                # дубли в расписании создали бы фиктивных участников.
                self._league = None
                self._tournament = text
                return
            league = next(
                (
                    base for needle, base in _TOUR_SEGMENTS
                    if needle in href
                ),
                None,
            )
            if league is not None:
                name = text.casefold()
                if league == "ATP" and "challenger" in name:
                    league = "Challenger"
                elif league == "WTA" and "itf" in name:
                    league = "ITF"
                self._league = league
                self._tournament = text
            return
        if "match-detail" in href and self._current is not None:
            found = re.search(r"id=(\d+)", href)
            if found:
                self._current["match_id"] = found.group(1)
            return
        if (
            self._row_kind in ("player1", "player2")
            and "/player/" in href
            and text
        ):
            if self._row_kind == "player1":
                self._current = {
                    "player1": text,
                    "player2": None,
                    "time": self._pending_time,
                    "match_id": None,
                    "league": self._league,
                }
            elif self._current is not None:
                self._current["player2"] = text

    def _consume_cell(self):
        classes = self._cell_classes or []
        text = "".join(self._buf).strip()
        self._buf = []
        self._cell_classes = None
        if "first" in classes and "time" in classes:
            # Ячейка времени содержит вложенные блоки (стримы, ТВ) —
            # время достаётся первым совпадением «ЧЧ:ММ».
            if self._pending_time is None:
                found = re.search(r"\b(\d{1,2}:\d{2})\b", text)
                if found:
                    self._pending_time = found.group(1)
        elif "course" in classes:
            try:
                self._course_values.append(float(text))
            except ValueError:
                pass
        elif "result" in classes:
            # td.result — выигранные сеты в строке игрока (страница
            # результатов). Нечисловой текст (W/L, «—») оставит None:
            # такие матчи в историю не попадают.
            try:
                self._row_results.append(int(text))
            except ValueError:
                self._row_results.append(None)
        elif "score" in classes and self._row_kind in (
            "player1", "player2"
        ):
            self._row_scores.append(text)

    def _finish_row(self):
        if self._row_kind == "player1":
            # Счёт первой строки матча нужен подклассу результатов;
            # базовый парсер расписания его просто игнорирует.
            self._p1_sets = self._row_results[:]
            self._p1_scores = self._row_scores[:]
        if self._row_kind == "player2" and self._current is not None:
            self._flush_match()
        self._row_kind = None
        self._row_results = []
        self._row_scores = []

    def _flush_match(self):
        match = self._current
        self._current = None
        if not match or not match["player1"] or not match["player2"]:
            return
        # Секции парных матчей не дают лиги — такие строки отбрасываются.
        if not match.get("league"):
            return
        if len(self._course_values) >= 2:
            match["odds_home"], match["odds_away"] = self._course_values[:2]
        else:
            match["odds_home"] = match["odds_away"] = None
        self._course_values = []
        match["tournament"] = self._tournament
        if match["time"]:
            self.matches.append(match)


def _parse_time(time_text, day):
    """«14:00» + дата страницы → aware UTC datetime; None при сбое."""
    try:
        hour, minute = (int(part) for part in time_text.split(":")[:2])
    except (AttributeError, ValueError):
        return None
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        return None
    naive = datetime(day.year, day.month, day.day, hour, minute)
    # Время страницы — CET: полночь страницы может приходиться на
    # соседний день UTC — это корректный сдвиг часового пояса.
    return _cet_to_utc(naive)


def parse_schedule_html(html_text, day):
    """HTML одного дня → список словарей матчей (без времени-None)."""
    parser = _ScheduleParser()
    parser.feed(html_text)
    parsed = []
    for match in parser.matches:
        match_date = _parse_time(match["time"], day)
        if match_date is None:
            continue
        parsed.append(
            {
                "external_event_id": (
                    f"te-{match['match_id']}"
                    if match["match_id"]
                    else (
                        f"te-{match['player1']}-{match['player2']}"
                        f"-{day.isoformat()}"
                    )
                ),
                "league": match["league"],
                "tournament": match["tournament"],
                "match_date": match_date,
                "home_team": match["player1"],
                "away_team": match["player2"],
                "odds_home": match["odds_home"],
                "odds_away": match["odds_away"],
            }
        )
    return parsed


def fetch_tennis_explorer_matches(
    day, session=None, timeout=_DEFAULT_TIMEOUT, days_ahead=1,
):
    """Матчи Tennis Explorer начиная с day за days_ahead дней.

    Возвращает список словарей parse_schedule_html. Ошибки сети и
    не-200 дают [] — родитель решает, считать ли это «пустым
    расписанием» и переключаться ли на другой источник. Ответы
    нормализуются родителем; провайдер никогда не выдумывает матчи.
    """
    matches = []
    own_session = session is None
    if own_session:
        session = requests.Session()
        session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "en-US,en;q=0.9",
            }
        )
    try:
        for offset in range(max(1, int(days_ahead))):
            current_day = day + timedelta(days=offset)
            url = MATCHES_URL.format(
                year=current_day.year,
                month=current_day.month,
                day=current_day.day,
            )
            try:
                response = session.get(url, timeout=timeout)
            except requests.RequestException as exc:
                logger.warning(
                    "Tennis Explorer запрос %s не удался: %s",
                    current_day, exc,
                )
                continue
            if response.status_code != 200:
                logger.warning(
                    "Tennis Explorer %s: HTTP %s",
                    current_day, response.status_code,
                )
                continue
            try:
                matches.extend(parse_schedule_html(response.text, current_day))
            except Exception:
                logger.exception(
                    "Tennis Explorer %s: не удалось разобрать страницу",
                    current_day,
                )
        return matches
    finally:
        if own_session:
            session.close()


def normalize_player_name(name):
    """Нормализация имени игрока для дедупликации между источниками."""
    return " ".join(str(name or "").casefold().split())


def dedupe_matches(matches):
    """Убирает повторы: та же пара игроков в один день.

    Порядок игроков не важен (дома/в гостях в теннисе условен), регистр
    и лишние пробелы нормализуются. Первый источник в списке имеет
    приоритет — ESPN-строки передают раньше Tennis Explorer.
    """
    seen = {}
    for match in matches or []:
        pair = tuple(sorted((
            normalize_player_name(match["home_team"]),
            normalize_player_name(match["away_team"]),
        )))
        key = (match["match_date"].date(), pair)
        if key not in seen:
            seen[key] = match
    return list(seen.values())


class _ResultsParser(_ScheduleParser):
    """Разбор страницы «results» Tennis Explorer.

    Формат совпадает с расписанием, но в каждой строке игрока есть
    td.result (выигранные сеты) и td.score (геймы по сетам). Матч
    попадает в результат только при известном победителе: оба числа
    сетов числовые и разные. Отмены,walkover'ы без счёта и «висящие»
    матчи отбрасываются — фиктивных результатов не создаётся.
    """

    def __init__(self):
        super().__init__()
        self.results = []
        self._p2_sets = None
        self._p2_scores = []

    def _finish_row(self):
        if self._row_kind == "player2":
            self._p2_sets = self._row_results[:]
            self._p2_scores = self._row_scores[:]
        super()._finish_row()

    def _flush_match(self):
        match = self._current
        p1_sets, p2_sets = self._p1_sets, self._p2_sets
        p1_scores, p2_scores = self._p1_scores, self._p2_scores
        self._current = None
        self._p1_sets = self._p2_sets = None
        self._p1_scores = self._p2_scores = []
        if (
            not match
            or not match.get("player1")
            or not match.get("player2")
            or not match.get("league")
            or not match.get("time")
        ):
            return
        if (
            not p1_sets
            or not p2_sets
            or len(p1_sets) != 1
            or len(p2_sets) != 1
        ):
            return
        home_sets, away_sets = p1_sets[0], p2_sets[0]
        if home_sets is None or away_sets is None or home_sets == away_sets:
            # Нет счёта по сетам или победитель не определён.
            return
        games = _format_games_score(p1_scores, p2_scores)
        match_id = match.get("match_id")
        if match_id:
            external_event_id = f"te-r-{match_id}"
        else:
            external_event_id = (
                f"te-r-{match['player1']}-{match['player2']}-"
                f"{_match_day_stamp(match['time'])}"
            )
        self.results.append(
            {
                "external_event_id": external_event_id,
                "league": match["league"],
                "tournament": match.get("tournament"),
                "match_date": _parse_time(match["time"], self.day),
                "home_team": match["player1"],
                "away_team": match["player2"],
                "home_sets": home_sets,
                "away_sets": away_sets,
                "games": games,
            }
        )


def _format_games_score(p1_scores, p2_scores):
    """Пары td.score двух строк → '7:6, 6:3' (тай-брейки отброшены)."""
    pairs = []
    for first, second in zip(p1_scores, p2_scores):
        first = _leading_int(first)
        second = _leading_int(second)
        if first is None or second is None:
            break
        pairs.append(f"{first}:{second}")
    return ", ".join(pairs)


def _leading_int(text):
    found = re.match(r"\s*(\d+)", str(text or ""))
    return int(found.group(1)) if found else None


def _match_day_stamp(time_text):
    return re.sub(r"\D", "", str(time_text or "")) or "unknown"


def parse_results_html(html_text, day):
    """HTML страницы результатов одного дня → список завершённых матчей."""
    parser = _ResultsParser()
    parser.day = day
    parser.feed(html_text)
    return [
        result for result in parser.results
        if result["match_date"] is not None
    ]


def fetch_tennis_explorer_results(
    day, session=None, timeout=_DEFAULT_TIMEOUT, days_back=10,
    max_days=None,
):
    """Завершённые матчи Tennis Explorer за days_back дней до day.

    Обходит страницы /results/ от предыднего дня вглубь прошлого.
    Возвращает список словарей parse_results_html. Сетевые ошибки и
    не-200 дают пропущенный день (не исключение); фиктивные матчи
    не создаются никогда.
    """
    results = []
    own_session = session is None
    if own_session:
        session = requests.Session()
        session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "en-US,en;q=0.9",
            }
        )
    limit = max(1, int(days_back))
    if max_days is not None:
        limit = min(limit, max(1, int(max_days)))
    try:
        for offset in range(1, limit + 1):
            current_day = day - timedelta(days=offset)
            url = RESULTS_URL.format(
                year=current_day.year,
                month=current_day.month,
                day=current_day.day,
            )
            try:
                response = session.get(url, timeout=timeout)
            except requests.RequestException as exc:
                logger.warning(
                    "Tennis Explorer results %s не удался: %s",
                    current_day, exc,
                )
                continue
            if response.status_code != 200:
                logger.warning(
                    "Tennis Explorer results %s: HTTP %s",
                    current_day, response.status_code,
                )
                continue
            try:
                results.extend(
                    parse_results_html(response.text, current_day)
                )
            except Exception:
                logger.exception(
                    "Tennis Explorer results %s: не удалось разобрать",
                    current_day,
                )
        return results
    finally:
        if own_session:
            session.close()


# ---------------------------------------------------------------------------
# Резервный источник: BetExplorer (страховка на случай переезда
# Tennis Explorer). Открытые страницы без API-ключа и антибота;
# структура строк: tr[data-fro][data-dt] с игроками, кэфами в
# data-odd и счётом для завершённых матчей.
# ---------------------------------------------------------------------------

BETEXPLORER_NEXT_URL = "https://www.betexplorer.com/next/tennis/"
BETEXPLORER_RESULTS_URL = "https://www.betexplorer.com/tennis/results/"
SOURCE_NAME_BETEXPLORER = "betexplorer"
SOURCE_TITLE_BETEXPLORER = "BetExplorer (резерв)"

_BETEXPLORER_ROW_RE = re.compile(
    r'<tr data-fro="[^"]*" data-dt="([^"]+)"[^>]*>(.*?)</tr>', re.S
)
# Префикс типа тура в href матча → лига модели. Пары проверены живой
# страницей: atp-singles, challenger-men-singles, itf-women-singles и
# т.п.; парные (doubles) отбрасываются целиком.
_BETEXPLORER_TOUR_LEAGUE = (
    ("challenger", "Challenger"),
    ("itf", "ITF"),
    ("wta", "WTA"),
    ("atp", "ATP"),
)


def _betexplorer_teams(row):
    """Пары (сторона, игрок) строки; None для парных и битых строк."""
    teams = re.findall(
        r'table-main__teamLine--(home|away)"[^>]*>(?:<strong>)?([^<]+)',
        row,
    )
    if len(teams) != 2:
        return None
    (side1, player1), (side2, player2) = teams
    if side1 == side2 or "/" in player1 or "/" in player2:
        # Парные матчи: модель считает одиночные встречи.
        return None
    return player1.strip(), player2.strip()


def _betexplorer_row_context(row):
    """(тур-тип, id матча) из href строки; None при сбое."""
    href = re.search(r'href="(/tennis/[^"]+)"', row)
    if not href:
        return None
    parts = href.group(1).strip("/").split("/")
    if len(parts) < 4:
        return None
    return parts[1], parts[-1]


def parse_betexplorer_html(html_text, mode):
    """HTML BetExplorer → список матчей; mode 'schedule' | 'results'.

    Расписание — строки без пометки FIN (будущие матчи, кэфы в
    data-odd); результаты — только FIN с числовым счётом по сетам.
    Никаких фиктивных матчей: битые строки и пары без счёта
    отбрасываются.
    """
    if mode not in ("schedule", "results"):
        raise ValueError("mode must be 'schedule' or 'results'")
    matches = []
    for dt_text, row in _BETEXPLORER_ROW_RE.findall(html_text):
        is_finished = "table-main__time--fin" in row
        if (mode == "schedule") == is_finished:
            continue
        teams = _betexplorer_teams(row)
        context = _betexplorer_row_context(row)
        if teams is None or context is None:
            continue
        tour_type, match_id = context
        if "doubles" in tour_type:
            continue
        league = next(
            (
                base for prefix, base in _BETEXPLORER_TOUR_LEAGUE
                if tour_type.startswith(prefix)
            ),
            None,
        )
        if league is None:
            continue
        try:
            day, month, year, hour, minute = (
                int(part) for part in dt_text.split(",")
            )
            # Время страницы — CET (как у Tennis Explorer).
            match_date = _cet_to_utc(
                datetime(year, month, day, hour, minute)
            )
        except (TypeError, ValueError):
            continue
        match = {
            "external_event_id": f"be-{match_id}",
            "league": league,
            "tournament": None,
            "match_date": match_date,
            "home_team": teams[0],
            "away_team": teams[1],
            "odds_home": None,
            "odds_away": None,
        }
        odds = re.findall(r'data-odd="([\d.]+)"', row)
        if len(odds) >= 2:
            match["odds_home"] = float(odds[0])
            match["odds_away"] = float(odds[1])
        if mode == "results":
            score = re.search(
                r'table-main__result[^>]*>\s*<a[^>]*>\s*<strong>'
                r'(\d+):(\d+)</strong>',
                row,
            )
            if not score:
                continue
            home_sets, away_sets = int(score.group(1)), int(score.group(2))
            if home_sets == away_sets:
                continue
            match["home_sets"] = home_sets
            match["away_sets"] = away_sets
            partial = re.search(
                r'table-main__partial[^>]*>\s*\(([^)]+)\)', row
            )
            match["games"] = partial.group(1) if partial else ""
        matches.append(match)
    return matches


def fetch_betexplorer_tennis(
    mode="schedule", session=None, timeout=_DEFAULT_TIMEOUT,
):
    """Матчи BetExplorer ('schedule' | 'results'); [] при сбоях."""
    url = (
        BETEXPLORER_NEXT_URL if mode == "schedule"
        else BETEXPLORER_RESULTS_URL
    )
    own_session = session is None
    if own_session:
        session = requests.Session()
        session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "en-US,en;q=0.9",
            }
        )
    try:
        try:
            response = session.get(url, timeout=timeout)
        except requests.RequestException as exc:
            logger.warning("BetExplorer запрос %s не удался: %s", url, exc)
            return []
        if response.status_code != 200:
            logger.warning(
                "BetExplorer %s: HTTP %s", url, response.status_code
            )
            return []
        try:
            return parse_betexplorer_html(response.text, mode)
        except Exception:
            logger.exception("BetExplorer %s: не удалось разобрать", url)
            return []
    finally:
        if own_session:
            session.close()
