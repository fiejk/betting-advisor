from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, time as datetime_time, timezone
import math

from predictor import display_team_name, normalize_team_name


MARKET_FILTERS = (
    "Все рынки",
    "Голы / Инд. тоталы",
    "Общие тоталы",
    "Исходы и форы",
)
MARKET_TYPES_BY_FILTER = {
    "Все рынки": None,
    "Голы / Инд. тоталы": {"team_total", "both_teams_to_score"},
    "Общие тоталы": {"total"},
    "Исходы и форы": {"moneyline", "spread", "correct_score"},
}
SORTABLE_COLUMNS = {
    "match_date": "match_date",
    "odds": "odds",
    "model_prob": "probability",
    "ev": "ev",
}
FIXED_TREE_COLUMN_WIDTHS = {
    "bookmaker": 100,
    "updated": 100,
    "odds": 64,
    "model_prob": 98,
    "market_prob": 104,
    "ev": 64,
    "verdict": 124,
}


@dataclass(slots=True)
class DisplayRow:
    match_label: str
    bookmaker: str
    updated_label: str
    outcome: str
    odds_label: str
    probability_label: str
    market_probability_label: str
    ev_label: str
    verdict: str
    tag: str
    sport: str
    league_name: str
    event_id: str
    event_key: tuple
    market_index: int
    market_type: str
    probability: float | None
    odds: float | None
    ev: float | None
    match_date: datetime
    selection: str
    market_line: float
    home_team: str = ""
    away_team: str = ""
    favorite_key: tuple | None = None

    def __post_init__(self):
        if self.favorite_key is None and self.match_date is not None:
            try:
                self.favorite_key = favorite_match_key(
                    self.sport,
                    self.match_date,
                    self.home_team,
                    self.away_team,
                )
            except (TypeError, ValueError):
                self.favorite_key = None

    @property
    def values(self):
        return (
            self.match_label,
            self.bookmaker,
            self.updated_label,
            self.outcome,
            self.odds_label,
            self.probability_label,
            self.market_probability_label,
            self.ev_label,
            self.verdict,
        )

    @property
    def row_key(self):
        return (
            self.event_key,
            self.market_type,
            self.market_line,
            self.selection,
            self.bookmaker,
        )

def favorite_match_key(sport, match_date, home_team, away_team):
    if isinstance(match_date, str):
        match_date = datetime.fromisoformat(
            match_date.replace("Z", "+00:00")
        )
    if isinstance(match_date, date) and not isinstance(match_date, datetime):
        match_date = datetime.combine(
            match_date, datetime_time.min, tzinfo=timezone.utc
        )
    if not isinstance(match_date, datetime):
        raise TypeError("Favorite match identity requires a match date.")
    if match_date.tzinfo is None:
        match_date = match_date.replace(tzinfo=timezone.utc)
    if (
        not isinstance(sport, str)
        or not sport.strip()
        or not isinstance(home_team, str)
        or not isinstance(away_team, str)
    ):
        raise ValueError("Favorite match identity requires sport and teams.")
    normalized_home = normalize_team_name(home_team)
    normalized_away = normalize_team_name(away_team)
    if not normalized_home or not normalized_away:
        raise ValueError("Favorite match identity requires sport and teams.")
    return (
        sport.strip(),
        match_date.astimezone(timezone.utc).isoformat(),
        normalized_home,
        normalized_away,
    )


@dataclass(frozen=True, slots=True)
class _SortableRow:
    row: DisplayRow
    value: float


def calculate_tree_column_widths(widget_width):
    fixed_width = sum(FIXED_TREE_COLUMN_WIDTHS.values())
    available_width = max(0, int(widget_width) - fixed_width - 2)
    match_width = int(available_width * 0.55)
    return {
        "match": match_width,
        **FIXED_TREE_COLUMN_WIDTHS,
        "outcome": available_width - match_width,
    }


def format_local_datetime(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if isinstance(value, date) and not isinstance(value, datetime):
        value = datetime.combine(value, datetime_time.min, tzinfo=timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone().strftime("%d.%m %H:%M")


def prepare_display_row(match, result, market_index, sport_names):
    sport = match["sport"]
    event_id = str(match["external_event_id"])
    home_team = match["home_team"]
    away_team = match["away_team"]
    league_name = match["league_name"]
    odds = result.get("odds")
    probability = result.get("model_prob")
    market_probability = result.get("market_prob")
    ev = result.get("ev")
    verdict = result["verdict"]
    status_tag = result.get("status_tag") or verdict_status_tag(verdict, odds)
    updated_at = result.get("last_updated_at")
    odds_label = f"{odds:.2f}" if odds is not None else "—"
    opening_odds = result.get("opening_odds")
    if odds is not None and opening_odds:
        try:
            opening_value = float(opening_odds)
        except (TypeError, ValueError):
            opening_value = None
        if (
            opening_value is not None and opening_value > 1.0 and odds > 1.0
        ):
            change = odds / opening_value - 1.0
            if abs(change) >= 0.02:
                odds_label = (
                    f"{odds_label} {'↓' if change < 0 else '↑'}"
                )
    return DisplayRow(
        match_label=(
            f"{sport_names[sport]}  ·  {league_name}  ·  "
            f"{format_local_datetime(match['match_date'])}  ·  "
            f"{display_team_name(home_team)} — {display_team_name(away_team)}"
        ),
        bookmaker=result["bookmaker"],
        updated_label=(
            format_local_datetime(updated_at) if updated_at else "—"
        ),
        outcome=result["outcome"],
        odds_label=odds_label,
        probability_label=(
            f"{probability * 100:.1f}%" if probability is not None else "—"
        ),
        market_probability_label=(
            f"{market_probability * 100:.1f}%"
            if market_probability is not None else "—"
        ),
        ev_label=f"{ev * 100:+.1f}%" if ev is not None else "—",
        verdict=verdict,
        tag=status_tag,
        sport=sport,
        league_name=league_name,
        event_id=event_id,
        event_key=(sport, event_id),
        market_index=market_index,
        market_type=result["market_type"],
        probability=probability,
        odds=odds,
        ev=ev,
        match_date=match["match_date"],
        selection=result["selection"],
        market_line=result["market_line"],
        home_team=home_team,
        away_team=away_team,
        favorite_key=favorite_match_key(
            sport, match["match_date"], home_team, away_team
        ),
    )


def _top_pick_key(row):
    """Sort key for the per-match top pick: max EV, then model prob."""
    ev = row.ev if isinstance(row.ev, (int, float)) else float("-inf")
    probability = row.probability if row.probability is not None else -1.0
    return (ev, probability)


def verdict_status_tag(verdict, odds):
    normalized_verdict = (verdict or "").upper()
    if "СТАВИТЬ" in normalized_verdict:
        return "positive"
    if "ЛИНИЯ МОДЕЛИ" in normalized_verdict:
        # The margin-free model line shown when no bookmaker line is
        # available: priced, but never a betting signal.
        return "model"
    if (
        odds is None
        or "НЕДОСТАТОЧНО ДАННЫХ" in normalized_verdict
        or "НЕДОСТУПНА" in normalized_verdict
    ):
        return "unpriced"
    return "negative"


def refresh_display_row(row, market):
    probability = market.get("model_prob")
    odds = market.get("odds")
    market_probability = market.get("market_prob")
    ev = market.get("ev")
    verdict = market["verdict"]
    status_tag = market.get("status_tag") or verdict_status_tag(verdict, odds)
    return replace(
        row,
        outcome=market["outcome"],
        odds_label=f"{odds:.2f}" if odds is not None else "—",
        probability_label=(
            f"{probability * 100:.1f}%" if probability is not None else "—"
        ),
        market_probability_label=(
            f"{market_probability * 100:.1f}%"
            if market_probability is not None else "—"
        ),
        ev_label=f"{ev * 100:+.1f}%" if ev is not None else "—",
        verdict=verdict,
        tag=status_tag,
        probability=probability,
        odds=odds,
        ev=ev,
    )


def filter_display_rows(
    display_rows,
    selected_league=None,
    selected_sport=None,
    market_filter="Все рынки",
    only_bets=False,
    only_top_one=False,
    probability_sort_descending=True,
    min_odds=1.30,
    sort_mode="model_prob",
    sort_descending=None,
    favorite_keys=None,
    search_query="",
):
    market_types = MARKET_TYPES_BY_FILTER.get(market_filter)

    def league_sport_matches(row):
        # A selected league takes precedence: it must not be widened
        # back to the whole sport by the sport-only clause.
        if selected_league is not None:
            return row.league_name == selected_league
        if selected_sport is not None:
            return row.sport == selected_sport
        return True

    rows = [
        row for row in display_rows
        if league_sport_matches(row)
        and (market_types is None or row.market_type in market_types)
        and (not only_bets or "СТАВИТЬ" in row.verdict)
        and (
            favorite_keys is None
            or bool(favorite_keys) and row.favorite_key in favorite_keys
        )
    ]

    # Live search: case-insensitive substring match over team/player
    # names and league. match_label already carries sport, league and
    # both display names, so it doubles as the searchable text.
    needle = str(search_query or "").strip().casefold()
    if needle:
        rows = [
            row for row in rows
            if needle in " ".join((
                row.match_label,
                row.home_team,
                row.away_team,
                row.league_name,
            )).casefold()
        ]

    if only_top_one:
        rows_by_match = defaultdict(list)
        for row in rows:
            rows_by_match[(row.sport, row.event_id)].append(row)

        best_rows = []
        for match_rows in rows_by_match.values():
            qualified_rows = [
                row for row in match_rows
                if isinstance(row.odds, (int, float))
                and row.odds >= min_odds
                and row.probability is not None
            ]
            if qualified_rows:
                # The top pick per match is the market with the highest
                # EV; rows without a computed EV fall back to the model
                # probability (old behavior).
                best_rows.append(
                    max(qualified_rows, key=_top_pick_key)
                )
            elif all(row.odds is None for row in match_rows):
                statistical_rows = [
                    row for row in match_rows if row.probability is not None
                ]
                if statistical_rows:
                    best_rows.append(
                        max(statistical_rows, key=_top_pick_key)
                    )
        rows = best_rows

    if sort_descending is None:
        sort_descending = probability_sort_descending
    if sort_mode not in SORTABLE_COLUMNS:
        sort_mode = "model_prob"

    field = SORTABLE_COLUMNS[sort_mode]
    value_getter = (
        _datetime_sort_value if sort_mode == "match_date"
        else _numeric_sort_value
    )
    sortable_rows = []
    unpriced_rows = []
    for row in rows:
        value = value_getter(getattr(row, field))
        if value is None:
            unpriced_rows.append(row)
        else:
            sortable_rows.append(_SortableRow(row, value))

    tie_breaker = lambda row: (row.match_label, row.outcome)
    sortable_rows.sort(key=lambda item: tie_breaker(item.row))
    sortable_rows.sort(
        key=lambda item: item.value,
        reverse=sort_descending,
    )
    unpriced_rows.sort(key=tie_breaker)
    return [item.row for item in sortable_rows] + unpriced_rows


def _numeric_sort_value(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    if not isinstance(value, str):
        return None

    text = value.strip()
    if not text or text == "—":
        return None
    is_percent = text.endswith("%")
    try:
        number = float(text.rstrip("%").replace(" ", "").replace(",", "."))
    except ValueError:
        return None
    if not math.isfinite(number):
        return None
    return number / 100 if is_percent else number


def _datetime_sort_value(value):
    if isinstance(value, str):
        text = value.strip()
        if not text or text == "—":
            return None
        try:
            value = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.timestamp()
