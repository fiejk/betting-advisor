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

    def handle_starttag(self, tag, attrs):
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
        if self._href is not None or self._cell_classes is not None:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if tag == "a":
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

    def _finish_row(self):
        if self._row_kind == "player2" and self._current is not None:
            self._flush_match()
        self._row_kind = None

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
