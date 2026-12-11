from collections import defaultdict
from datetime import datetime, timedelta, timezone
import csv
import logging
import math
import queue
import threading
import time
import traceback
import webbrowser

import customtkinter as ctk
import tkinter as tk
from tkinter import BooleanVar, Menu, StringVar, filedialog, ttk

import config
from data_collector import (
    estimate_history_requests,
    fetch_and_save_football_history,
    load_history_with_backfill,
)
from database import (
    close_connection_pool,
    count_pending_predictions,
    get_efficiency_rows,
    get_model_accuracy_report,
    get_prediction_summary,
    get_predictions_journal,
    get_risk_snapshot_rows,
    get_settled_prediction_rows,
    get_upcoming_matches,
    get_upcoming_odds,
    init_db,
    save_prediction_signals,
    save_analysis_candidates,
    settle_analysis_log,
    settle_predictions,
    update_closing_odds,
)
import backtesting
import backtest_metrics
import calibration
import model_evaluator
import risk
from event_card import EventCardView
from filters import (
    FIXED_TREE_COLUMN_WIDTHS,
    MARKET_FILTERS,
    DisplayRow,
    calculate_tree_column_widths,
    favorite_match_key,
    filter_display_rows,
    format_local_datetime,
    prepare_display_row,
    refresh_display_row,
    verdict_status_tag,
)
from odds_collector import (
    estimate_upcoming_odds_requests,
    fetch_and_save_upcoming_odds,
)
from espn_client import ESPN_LEAGUES
import source_health
from predictor import (
    MODEL_LINE_BOOKMAKER,
    MODEL_LINE_VERDICT,
    MODEL_VERSION,
    analyze_match,
    build_main_advice,
    display_team_name,
    clear_prediction_stats_cache,
    generate_markets,
    get_verdict,
    load_user_settings,
    model_fair_odds,
    save_user_settings,
)
from ui_theme import (
    RADIUS,
    SPACING,
    THEME_COLORS,
    THEME_LABELS,
    THEME_MODE_BY_LABEL,
    TREE_FONT_SIZE,
    TREE_HEADING_FONT_SIZE,
    _font,
    _theme_color,
    _ttk_font,
    apply_window_icon,
    mono_font,
    resolve_fonts,
    tree_row_height,
)
import ui_animations

# Текстовые бейджи колонки «Оценка»: чистый символ + статус вместо
# длинного вердикта. Ключи — теги строк таблицы.
VERDICT_BADGE_BY_TAG = {
    "positive": "● СТАВИТЬ",
    "negative": "⊘ ПРОПУСТИТЬ",
    "unpriced": "◷ ОЖИДАНИЕ",
    "model": "◐ ЛИНИЯ МОДЕЛИ",
}

logger = logging.getLogger(__name__)

# After a refresh the button stays disabled for this long, with a
# countdown on it, so hammering refresh cannot hammer the sources. The
# cooldown covers the fast stage (line + schedule, ~30-60 s); the history
# collection that follows it runs while the table is already on screen,
# so the cooldown must not be longer than the fast stage itself.
REFRESH_COOLDOWN_SECONDS = 60

SPORT_NAMES = {
    "football": "Футбол",
    "hockey": "Хоккей",
    "basketball": "Баскетбол",
    "ufc": "Единоборства",
    "tennis": "Теннис",
}
SPORT_ICONS = {
    "football": "⚽",
    "hockey": "🏒",
    "basketball": "🏀",
    "ufc": "🥊",
    "tennis": "🎾",
}
# Two sidebar modes: full navigation panel and a narrow icon rail.
SIDEBAR_EXPANDED_WIDTH = 250
SIDEBAR_COLLAPSED_WIDTH = 58
SPORT_CODES = tuple(SPORT_NAMES)
NAVIGATION_SECTIONS = (
    (
        "football",
        "Футбол",
        (
            ("Англия. Премьер-лига", "Англия. Премьер-лига"),
            ("Италия. Серия А", "Италия. Серия А"),
            ("Италия. Кубок", "Италия. Кубок"),
            ("Испания. Ла Лига", "Испания. Ла Лига"),
            ("Испания. Кубок", "Испания. Кубок Испании"),
            ("Германия. Бундеслига", "Германия. Бундеслига"),
            ("Франция. Лига 1", "Франция. Лига 1"),
            ("Нидерланды. Эредивизи", "Нидерланды. Эредивизи"),
            ("Португалия. Примейра", "Португалия. Примейра"),
            ("США. MLS", "США. MLS"),
        ),
    ),
    (
        "hockey",
        "Хоккей",
        (
            ("NHL", "NHL"),
            ("США. NCAA. Мужчины", "США. NCAA. Мужчины"),
            ("США. NCAA. Женщины", "США. NCAA. Женщины"),
            ("Олимпиада. Мужчины", "Олимпиада. Мужчины"),
            ("Олимпиада. Женщины", "Олимпиада. Женщины"),
        ),
    ),
    (
        "basketball",
        "Баскетбол",
        (("NBA", "NBA"),),
    ),
    (
        "ufc",
        "Единоборства",
        (("UFC / UFC Fight Night", "UFC"),),
    ),
    (
        "tennis",
        "Теннис",
        (
            ("ATP", "ATP"),
            ("WTA", "WTA"),
            ("Challenger", "Challenger"),
            ("ITF", "ITF"),
        ),
    ),
)
STRATEGY_LABELS = {
    "conservative": "Консервативный",
    "balanced": "Сбалансированный",
    "aggressive": "Агрессивный",
}

# Периоды журнала прогнозов: (подпись, дней назад; None = вся история).
JOURNAL_PERIODS = (
    ("7 дней", 7),
    ("30 дней", 30),
    ("90 дней", 90),
    ("Всё время", None),
)
JOURNAL_STATUS_LABELS = {
    "": "Все статусы",
    "pending": "Ожидание",
    "won": "Прошло",
    "lost": "Не прошло",
    "push": "Возврат",
}
JOURNAL_CSV_HEADERS = (
    "Матч", "Лига", "Дата матча", "Рынок", "Исход", "Кэф на момент прогноза",
    "Модель, %", "Рынок, %", "EV на момент, %", "Версия модели", "Статус",
    "Результат", "Closing odds", "EV по закрытию, %", "Создан",
)

JOURNAL_STATUS_COLORS = {
    "pending": "muted",
    "won": "positive",
    "lost": "negative",
    "push": "muted",
}


def _journal_market_label(market_type, selection, line):
    """Short Russian market label for a stored prediction row."""
    if market_type == "moneyline":
        return {"home": "П1", "draw": "Х", "away": "П2"}.get(
            selection, selection or ""
        )
    if market_type in ("total", "team_total"):
        side = {"over": "Б", "under": "М"}.get(selection, selection or "")
        prefix = "ИТ" if market_type == "team_total" else "Т"
        return f"{prefix}{side} {line:g}"
    if market_type == "spread":
        side = "Ф1" if selection == "home" else "Ф2"
        return f"{side} {line:+g}"
    if market_type == "both_teams_to_score":
        return "ОЗ да" if selection == "yes" else "ОЗ нет"
    if market_type == "correct_score":
        return f"Счёт {selection}"
    return f"{market_type} {selection}".strip()


def _flat_stake_ev(odds, probability):
    """EV of a 1-unit flat stake in percent; None when data is missing."""
    if odds is None or probability is None:
        return None
    try:
        odds = float(odds)
        probability = float(probability)
    except (TypeError, ValueError):
        return None
    if odds <= 1 or not 0 <= probability <= 1:
        return None
    return (odds * probability - 1) * 100


def _csv_safe(value):
    """Neutralize Excel/LibreOffice formula injection in exported cells.

    A cell starting with =, +, - or @ is interpreted as a formula by
    spreadsheet apps; team and league names come from external feeds, so
    prefix an apostrophe (the standard escape) before writing. Plain
    numbers (EV strings like «+12.3») stay untouched.
    """
    if (
        isinstance(value, str)
        and value[:1] in ("=", "+", "-", "@")
        and not _is_plain_number(value)
    ):
        return f"'{value}"
    return value


def _is_plain_number(value):
    try:
        float(value.replace(",", "."))
    except (TypeError, ValueError):
        return False
    return True


# Периоды страницы «Эффективность»: (подпись, дней назад; None = вся история).
EFFICIENCY_PERIODS = (
    ("7 дней", 7),
    ("30 дней", 30),
    ("90 дней", 90),
    ("Всё время", None),
)
PERFORMANCE_METRIC_LABELS = {
    "bets": "Ставок (прошло)",
    "win_rate": "Win rate",
    "roi": "ROI",
    "profit": "Прибыль",
    "max_drawdown": "Просадка банка",
    "brier": "Brier",
    "avg_clv": "Средний CLV",
}


def _row_settled_at(row):
    """Row settle timestamp as an aware UTC datetime; None when unknown."""
    value = row.get("settled_at") or row.get("created_at")
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(
                value.replace("Z", "+00:00")
            )
        except ValueError:
            return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


def compute_efficiency_metrics(rows, since=None):
    """Flat-stake-1 metrics over settled rows (oldest first), period-filtered.

    Returns a dict: bets, wins, win_rate, roi, profit, brier, avg_clv,
    max_drawdown and the equity curve (cumulative profit list). Any metric
    without underlying data is None — the UI shows «недостаточно данных».
    """
    settled = [row for row in rows if row.get("status") in ("won", "lost")]
    if since is not None:
        settled = [
            row for row in settled
            if (stamp := _row_settled_at(row)) is not None and stamp >= since
        ]
    if not settled:
        return {
            "bets": 0, "wins": 0, "win_rate": None, "roi": None,
            "profit": None, "brier": None, "avg_clv": None,
            "max_drawdown": None, "equity": [], "clv_samples": 0,
        }

    wins = 0
    profit = 0.0
    peak = 0.0
    max_drawdown = 0.0
    equity = []
    probabilities = []
    outcomes = []
    clv_values = []
    for row in settled:
        odds = row.get("odds")
        if (
            not isinstance(odds, (int, float))
            or isinstance(odds, bool)
            or not math.isfinite(odds)
            or odds <= 1
        ):
            continue
        if row["status"] == "won":
            wins += 1
            profit += odds - 1.0
        else:
            profit -= 1.0
        equity.append(profit)
        peak = max(peak, profit)
        max_drawdown = max(max_drawdown, peak - profit)
        model_prob = row.get("model_prob")
        if (
            isinstance(model_prob, (int, float))
            and not isinstance(model_prob, bool)
            and math.isfinite(model_prob)
            and 0 <= model_prob <= 1
        ):
            probabilities.append(float(model_prob))
            outcomes.append(1.0 if row["status"] == "won" else 0.0)
        clv = model_evaluator.closing_line_value(
            row.get("odds"), row.get("closing_odds")
        )
        if clv is not None:
            clv_values.append(clv)

    bets = len(equity)
    if not bets:
        return {
            "bets": 0, "wins": 0, "win_rate": None, "roi": None,
            "profit": None, "brier": None, "avg_clv": None,
            "max_drawdown": None, "equity": [], "clv_samples": 0,
        }
    return {
        "bets": bets,
        "wins": wins,
        "win_rate": wins / bets * 100,
        "roi": profit / bets * 100,
        "profit": profit,
        "brier": (
            backtest_metrics.brier_score(probabilities, outcomes)
            if probabilities else None
        ),
        "avg_clv": (
            sum(clv_values) / len(clv_values) * 100 if clv_values else None
        ),
        "max_drawdown": max_drawdown,
        "equity": equity,
        "clv_samples": len(clv_values),
    }
STRATEGY_MODE_BY_LABEL = {
    label: mode for mode, label in STRATEGY_LABELS.items()
}
STRATEGY_DESCRIPTIONS = {
    "conservative": "Низкий риск · Kelly 0,125 · максимум 2,5% · EV от 5%",
    "balanced": "Умеренный риск · Kelly 0,25 · максимум 5% · EV от 2%",
    "aggressive": "Высокий риск · Kelly 0,50 · максимум 10% · EV выше 0%",
}
CSV_EXPORT_HEADERS = (
    "Матч", "Лига", "Дата (местное)", "Букмекер", "Обновлено",
    "Исход", "Коэфф.", "Модель, %", "Линия БК, %", "EV, %", "Оценка",
)
ctk.set_default_color_theme("blue")


class BettingAdvisorApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        # Выбрать Inter/Segoe UI (интерфейс) и Cascadia Mono/Consolas
        # (числа) до создания виджетов.
        resolve_fonts(self)

        self.title(
            f"Спортивная линия — аналитика прогнозов v{config.APP_VERSION}"
        )
        self.geometry("1500x850")
        self.minsize(1100, 650)
        self.protocol("WM_DELETE_WINDOW", self._close_application)
        # Фирменная иконка окна (не критично для запуска).
        apply_window_icon(self)
        self.settings = load_user_settings()
        self.active_theme = self.settings["theme"]
        self.theme_colors = THEME_COLORS
        self.settings_card_frames = []
        self.open_event_card_widgets = {}
        self.event_card_views = {}
        self._sidebar_sections = {}
        self.kpi_cards = []
        self.prediction_summaries = {}
        self.current_page = "matches"
        ctk.set_appearance_mode(self.active_theme)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        self.results_queue = queue.Queue()
        self.event_history_queue = queue.Queue()
        self._load_active = False
        self._closing = False
        self._pool_closed = False
        self._pool_close_lock = threading.Lock()
        self._worker_thread = None
        self._data_worker_finished = threading.Event()
        self._data_worker_finished.set()
        self._event_history_workers = set()
        self._event_history_workers_lock = threading.Lock()
        # Ключи событий, для которых догрузка истории уже идёт: повторное
        # открытие карточки не должно запускать второй сетевой обход.
        self._event_history_fetching = set()
        self._cancel_event = threading.Event()
        self._pending_resize = None
        self._pending_resize_width = None
        self.display_rows: list[DisplayRow] = []
        self.matches = []
        self.event_cards = {}
        self.event_windows = {}
        self.tree_item_to_event = {}
        self._tree_item_to_row_key = {}
        self._tree_row_state = {}
        self.favorites = {
            tuple(key) for key in self.settings["favorite_matches"]
        }
        self.show_favorites = False
        self.selected_league = None
        self.selected_sport = None
        self.sidebar_collapsed = bool(
            self.settings.get("sidebar_collapsed", False)
        )
        self.collapsed_sports = set(
            self.settings.get("collapsed_sports", [])
        )
        self.section_expanded = {
            title: title not in self.collapsed_sports
            for _, title, _ in NAVIGATION_SECTIONS
        }
        self.sort_mode = "model_prob"
        self.sort_descending = True
        self.market_filter = StringVar(value="Все рынки")
        self.only_bets = BooleanVar(value=False)
        self.only_top_one = BooleanVar(value=True)

        self._build_sidebar()
        self._build_main_panel()
        self._build_settings_page()
        self._build_accuracy_page()
        self._build_journal_page()
        self._build_performance_page()
        self._apply_theme(self.active_theme)
        self.after(100, self._poll_results)
        if self.settings["auto_refresh_on_start"]:
            self.after(250, self.load_data)

    def _close_application(self):
        if self._closing:
            return
        self._closing = True
        ui_animations.cancel_all()
        self._cancel_event.set()
        worker = self._worker_thread
        history_lock = self.__dict__.get("_event_history_workers_lock")
        if history_lock is not None:
            with history_lock:
                history_workers_active = any(
                    thread.is_alive()
                    for thread in self._event_history_workers
                )
        else:
            history_workers_active = False
        if (
            worker is not None and worker.is_alive()
        ) or history_workers_active:
            self.destroy()
            return
        # Closing the pool can wait on checked-out connections; do it on
        # a background thread so the window never freezes on exit. The
        # atexit hook in database.py remains as a last-resort backstop.
        threading.Thread(target=self._close_pool_once, daemon=True).start()
        self.destroy()

    def _close_pool_once(self):
        lock = getattr(self, "_pool_close_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._pool_close_lock = lock
        with lock:
            if getattr(self, "_pool_closed", False):
                return
            self._pool_closed = True
            try:
                close_connection_pool()
            except Exception:
                self._pool_closed = False
                raise

    def _close_pool_if_idle(self):
        current_thread = threading.current_thread()
        worker = self.__dict__.get("_worker_thread")
        worker_finished = self.__dict__.get("_data_worker_finished")
        if (
            worker is not None
            and worker is not current_thread
            and worker.is_alive()
            and (worker_finished is None or not worker_finished.is_set())
        ):
            return
        workers_lock = self.__dict__.get("_event_history_workers_lock")
        if workers_lock is not None:
            with workers_lock:
                if any(
                    thread is not current_thread and thread.is_alive()
                    for thread in self._event_history_workers
                ):
                    return
        self._close_pool_once()

    def _load_cancelled(self):
        state = self.__dict__
        cancel_event = state.get("_cancel_event")
        return (
            state.get("_closing", False)
            or cancel_event is not None and cancel_event.is_set()
        )

    def _hex_theme(self, name):
        """Единый hex-цвет текущей темы (для анимаций и tk.Canvas)."""
        theme = self.__dict__.get("active_theme", "dark")
        return _theme_color(name, theme)

    def _build_sidebar(self):
        self.sidebar = ctk.CTkFrame(
            self,
            width=270,
            corner_radius=RADIUS["flat"],
            fg_color=self.theme_colors["sidebar"],
        )
        self.sidebar.grid(row=0, column=0, sticky="nsew")
        self.sidebar.grid_propagate(False)
        self.sidebar.grid_rowconfigure(3, weight=1)

        brand = ctk.CTkFrame(self.sidebar, fg_color="transparent")
        brand.grid(row=0, column=0, sticky="ew", padx=18, pady=(22, 24))
        self.sidebar_brand = brand
        self.sidebar_collapse_button = ctk.CTkButton(
            brand,
            text="|←",
            width=30,
            height=26,
            corner_radius=RADIUS["compact"],
            font=_font(12, "bold"),
            fg_color="transparent",
            hover_color=self.theme_colors["hover"],
            text_color=self.theme_colors["muted"],
            command=self._toggle_sidebar_collapse,
        )
        self.sidebar_collapse_button.pack(side="right", anchor="n")
        self.brand_title_label = ctk.CTkLabel(
            brand,
            text="Спортивная линия",
            font=_font(18, "bold"),
            text_color=self.theme_colors["text"],
            anchor="w",
        )
        self.brand_title_label.pack(fill="x")
        self.brand_subtitle_label = ctk.CTkLabel(
            brand,
            text=(
                "АНАЛИТИКА И РЫНКИ"
                f"  ·  v{config.APP_VERSION}"
            ),
            font=_font(10, "bold"),
            text_color=self.theme_colors["muted"],
            anchor="w",
        )
        self.brand_subtitle_label.pack(fill="x", pady=(3, 0))

        self.all_matches_button = ctk.CTkButton(
            self.sidebar,
            text="Все матчи  ·  0",
            anchor="w",
            height=40,
            corner_radius=RADIUS["control"],
            font=_font(13, "bold"),
            fg_color=self.theme_colors["card"],
            hover_color=self.theme_colors["hover"],
            command=self._select_all_leagues,
        )
        self.all_matches_button.grid(
            row=1, column=0, sticky="ew", padx=12, pady=(0, 6)
        )

        self.favorites_button = ctk.CTkButton(
            self.sidebar,
            text="★  Избранное · 0",
            anchor="w",
            height=40,
            corner_radius=RADIUS["control"],
            font=_font(13),
            fg_color="transparent",
            hover_color=self.theme_colors["hover"],
            text_color=self.theme_colors["text"],
            command=self._select_favorites,
        )
        self.favorites_button.grid(
            row=2, column=0, sticky="ew", padx=12, pady=(0, 12)
        )

        self.sidebar_scroll = ctk.CTkScrollableFrame(
            self.sidebar,
            fg_color="transparent",
            scrollbar_button_color=self.theme_colors["muted"],
        )
        self.sidebar_scroll.grid(
            row=3, column=0, sticky="nsew", padx=8, pady=(0, 8)
        )
        self.sidebar_footer = ctk.CTkFrame(
            self.sidebar,
            fg_color="transparent",
            border_color=self.theme_colors["border"],
            border_width=1,
            corner_radius=RADIUS["card"],
        )
        self.sidebar_footer.grid(
            row=4, column=0, sticky="ew", padx=12, pady=(8, 8)
        )
        self.journal_button = ctk.CTkButton(
            self.sidebar,
            text="📒 Журнал прогнозов",
            anchor="w",
            height=40,
            corner_radius=RADIUS["control"],
            font=_font(13, "bold"),
            fg_color="transparent",
            hover_color=self.theme_colors["hover"],
            text_color=self.theme_colors["text"],
            command=self._show_journal,
        )
        self.journal_button.grid(
            row=5, column=0, sticky="ew", padx=12, pady=(0, 14)
        )
        self.performance_button = ctk.CTkButton(
            self.sidebar,
            text="📈 Эффективность",
            anchor="w",
            height=40,
            corner_radius=RADIUS["control"],
            font=_font(13, "bold"),
            fg_color="transparent",
            hover_color=self.theme_colors["hover"],
            text_color=self.theme_colors["text"],
            command=self._show_performance,
        )
        self.performance_button.grid(
            row=6, column=0, sticky="ew", padx=12, pady=(0, 14)
        )
        self.accuracy_button = ctk.CTkButton(
            self.sidebar,
            text="📊 Точность модели",
            anchor="w",
            height=40,
            corner_radius=RADIUS["control"],
            font=_font(13, "bold"),
            fg_color="transparent",
            hover_color=self.theme_colors["hover"],
            text_color=self.theme_colors["text"],
            command=self._show_accuracy,
        )
        self.accuracy_button.grid(
            row=7, column=0, sticky="ew", padx=12, pady=(0, 14)
        )
        ctk.CTkLabel(
            self.sidebar_footer,
            text="ТЕМА",
            font=_font(10, "bold"),
            text_color=self.theme_colors["muted"],
            anchor="w",
        ).pack(
            fill="x", padx=SPACING["card"], pady=(SPACING["card"], 4)
        )
        self.sidebar_theme_switch = ctk.CTkSegmentedButton(
            self.sidebar_footer,
            values=list(THEME_LABELS.values()),
            command=self._on_sidebar_theme_changed,
            selected_color=self.theme_colors["accent"],
            selected_hover_color=self.theme_colors["accent"],
            unselected_color=self.theme_colors["table_header"],
            unselected_hover_color=self.theme_colors["hover"],
            text_color=self.theme_colors["text"],
            font=_font(11, "bold"),
            corner_radius=RADIUS["compact"],
            height=32,
        )
        self.sidebar_theme_switch.set(THEME_LABELS[self.active_theme])
        self.sidebar_theme_switch.pack(
            fill="x", padx=SPACING["card"], pady=(0, SPACING["card"])
        )
        self.support_button = ctk.CTkButton(
            self.sidebar_footer,
            text="💜 Поддержать проект",
            height=32,
            corner_radius=RADIUS["compact"],
            font=_font(11, "bold"),
            fg_color=self.theme_colors["table_header"],
            hover_color=self.theme_colors["hover"],
            text_color=self.theme_colors["text"],
            command=self._open_support_page,
        )
        self.support_button.pack(
            fill="x", padx=SPACING["card"], pady=(0, SPACING["card"])
        )
        self.settings_button = ctk.CTkButton(
            self.sidebar,
            text="⚙ Настройки",
            anchor="w",
            height=40,
            corner_radius=RADIUS["control"],
            font=_font(13, "bold"),
            fg_color="transparent",
            hover_color=self.theme_colors["hover"],
            text_color=self.theme_colors["text"],
            command=self._show_settings,
        )
        self.settings_button.grid(
            row=8, column=0, sticky="ew", padx=12, pady=(0, 14)
        )
        self._build_sidebar_rail()
        self._apply_sidebar_mode()
        self._render_sidebar()

    def _build_sidebar_rail(self):
        """Narrow vertical icon strip shown when the sidebar is collapsed."""
        self.sidebar_rail = ctk.CTkFrame(
            self.sidebar, fg_color="transparent"
        )
        self.rail_buttons = {}

        def rail_button(key, text, command, tooltip=None, bold=False):
            button = ctk.CTkButton(
                self.sidebar_rail,
                text=text,
                width=40,
                height=38,
                corner_radius=RADIUS["compact"],
                font=_font(15 if not bold else 12, "bold"),
                fg_color="transparent",
                hover_color=self.theme_colors["hover"],
                text_color=self.theme_colors["text"],
                command=command,
            )
            button.pack(fill="x", padx=7, pady=2)
            self.rail_buttons[key] = button
            if tooltip:
                self._attach_tooltip(button, tooltip)
            return button

        rail_button(
            "all", "Все", self._select_all_leagues,
            tooltip="Все матчи", bold=True,
        )
        rail_button(
            "favorites", "★", self._select_favorites,
            tooltip="Избранное",
        )
        for sport, title, _leagues in NAVIGATION_SECTIONS:
            rail_button(
                f"sport:{sport}",
                SPORT_ICONS.get(sport, title[:1]),
                lambda s=sport: self._select_sport(s),
                tooltip=SPORT_NAMES.get(sport, title),
            )
        rail_button(
            "theme",
            "🌓",
            self._toggle_theme_from_rail,
            tooltip="Сменить тему",
        )
        rail_button(
            "journal", "📒", self._show_journal,
            tooltip="Журнал прогнозов",
        )
        rail_button(
            "performance", "📈", self._show_performance,
            tooltip="Эффективность",
        )
        rail_button(
            "accuracy", "📊", self._show_accuracy,
            tooltip="Точность модели",
        )
        rail_button("settings", "⚙", self._show_settings, tooltip="Настройки")

    def _attach_tooltip(self, widget, text):
        widget.tooltip_text = text
        widget.bind("<Enter>", self._on_tooltip_enter)
        widget.bind("<Leave>", self._on_tooltip_leave)
        widget.bind("<ButtonPress>", self._on_tooltip_leave)

    def _on_tooltip_enter(self, event=None):
        widget = event.widget if event else None
        if widget is None:
            return
        self._tooltip_after = self.after(500, lambda: self._show_tooltip(widget))

    def _on_tooltip_leave(self, event=None):
        if getattr(self, "_tooltip_after", None) is not None:
            self.after_cancel(self._tooltip_after)
            self._tooltip_after = None
        tooltip = getattr(self, "_tooltip_window", None)
        if tooltip is not None and tooltip.winfo_exists():
            tooltip.destroy()
        self._tooltip_window = None

    def _show_tooltip(self, widget):
        if not widget.winfo_exists():
            return
        tooltip = ctk.CTkToplevel(self)
        tooltip.wm_overrideredirect(True)
        tooltip.wm_geometry(
            f"+{widget.winfo_rootx() + widget.winfo_width() + 6}"
            f"+{widget.winfo_rooty() + widget.winfo_height() // 2 - 14}"
        )
        label = ctk.CTkLabel(
            tooltip,
            text=getattr(widget, "tooltip_text", ""),
            font=_font(11),
            text_color=self.theme_colors["text"],
            fg_color=self.theme_colors["card"],
            corner_radius=RADIUS["compact"],
            padx=8,
            pady=4,
        )
        label.pack()
        self._tooltip_window = tooltip

    def _toggle_theme_from_rail(self):
        other = "light" if self.active_theme == "dark" else "dark"
        self._on_sidebar_theme_changed(THEME_LABELS[other])

    def _apply_sidebar_mode(self):
        """Switch the sidebar between the full panel and the icon rail."""
        widgets_to_hide = (
            self.all_matches_button,
            self.favorites_button,
            self.sidebar_scroll,
            self.sidebar_footer,
            self.settings_button,
            self.journal_button,
            self.performance_button,
            # Without hiding the accuracy button its required width keeps
            # grid column 0 at ~150px and pushes the expand button past
            # the clipped 58px strip, so the collapsed rail looks gone.
            self.accuracy_button,
        )
        if self.sidebar_collapsed:
            self.sidebar.configure(width=SIDEBAR_COLLAPSED_WIDTH)
            for widget in widgets_to_hide:
                widget.grid_remove()
            self.brand_title_label.pack_forget()
            self.brand_subtitle_label.pack_forget()
            # Default brand padding (18px each side) does not fit into
            # the collapsed width either; narrow it so →| stays visible.
            self.sidebar_brand.grid_configure(padx=4)
            self.sidebar_collapse_button.configure(text="→|")
            self.sidebar_rail.grid(row=3, column=0, sticky="n", pady=(8, 0))
        else:
            self.sidebar.configure(width=SIDEBAR_EXPANDED_WIDTH)
            self.sidebar_rail.grid_remove()
            self.sidebar_collapse_button.configure(text="|←")
            self.sidebar_brand.grid_configure(padx=18)
            self.brand_title_label.pack(fill="x")
            self.brand_subtitle_label.pack(fill="x", pady=(3, 0))
            self.all_matches_button.grid(
                row=1, column=0, sticky="ew", padx=12, pady=(0, 6)
            )
            self.favorites_button.grid(
                row=2, column=0, sticky="ew", padx=12, pady=(0, 12)
            )
            self.sidebar_scroll.grid(
                row=3, column=0, sticky="nsew", padx=8, pady=(0, 8)
            )
            self.sidebar_footer.grid(
                row=4, column=0, sticky="ew", padx=12, pady=(8, 8)
            )
            self.journal_button.grid(
                row=5, column=0, sticky="ew", padx=12, pady=(0, 14)
            )
            self.performance_button.grid(
                row=6, column=0, sticky="ew", padx=12, pady=(0, 14)
            )
            self.accuracy_button.grid(
                row=7, column=0, sticky="ew", padx=12, pady=(0, 14)
            )
            self.settings_button.grid(
                row=8, column=0, sticky="ew", padx=12, pady=(0, 14)
            )
        self.sidebar.grid_propagate(False)

    def _toggle_sidebar_collapse(self):
        self.sidebar_collapsed = not self.sidebar_collapsed
        self._persist_sidebar_state()
        self._apply_sidebar_mode()
        self._render_sidebar()

    def _persist_sidebar_state(self):
        """Save the collapsed panel and collapsed sports to user settings."""
        try:
            self.settings = save_user_settings({
                **self.settings,
                "sidebar_collapsed": self.sidebar_collapsed,
                "collapsed_sports": sorted(self.collapsed_sports),
                "favorite_matches": [
                    list(key) for key in sorted(getattr(self, "favorites", set()))
                ],
            })
        except (RuntimeError, ValueError) as exc:
            logger.exception("Could not persist sidebar state")
            if hasattr(self, "settings_status"):
                self.settings_status.configure(
                    text=f"Не удалось сохранить состояние меню: {exc}",
                    text_color=self.theme_colors["negative"],
                )

    def _select_sport(self, sport):
        """Filter the table to one sport (used by the collapsed rail)."""
        self.selected_sport = sport
        self.selected_league = None
        self.show_favorites = False
        self._show_matches()
        self._render_sidebar()
        self._render_rows()

    def _build_main_panel(self):
        self.main_panel = ctk.CTkFrame(self, fg_color=self.theme_colors["main"])
        self.main_panel.grid(
            row=0, column=1, sticky="nsew",
            padx=SPACING["section"], pady=SPACING["section"],
        )
        self.main_panel.grid_columnconfigure(0, weight=1)
        self.main_panel.grid_rowconfigure(0, weight=1)
        self.matches_view = ctk.CTkFrame(
            self.main_panel, fg_color="transparent"
        )
        self.matches_view.grid(row=0, column=0, sticky="nsew")
        self.matches_view.grid_columnconfigure(0, weight=1)
        self.matches_view.grid_rowconfigure(2, weight=1)

        self.toolbar = ctk.CTkFrame(
            self.matches_view,
            fg_color=self.theme_colors["toolbar"],
            border_color=self.theme_colors["border"],
            border_width=1,
            corner_radius=RADIUS["card"],
        )
        self.toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 14))
        self.toolbar.grid_columnconfigure(1, weight=1)

        self.btn_refresh = ctk.CTkButton(
            self.toolbar,
            text="↻ Обновить",
            command=self.load_data,
            width=140,
            height=32,
            corner_radius=RADIUS["pill"],
            font=_font(12, "bold"),
            fg_color=self.theme_colors["accent"],
            hover_color=self.theme_colors["accent_hover"],
            border_width=1,
            border_color=self.theme_colors["accent"],
        )
        ui_animations.hover_tween(
            self.btn_refresh, "border_color",
            self._hex_theme("accent"), self._hex_theme("accent_hover"),
        )
        self.btn_refresh.grid(
            row=0, column=0,
            padx=(SPACING["card"], SPACING["control"]),
            pady=(SPACING["card"], SPACING["control"]),
        )

        self.market_selector = ctk.CTkSegmentedButton(
            self.toolbar,
            values=list(MARKET_FILTERS),
            command=self._set_market_filter,
            font=_font(11),
            height=32,
            corner_radius=RADIUS["pill"],
            fg_color=self.theme_colors["card"],
            selected_color=self.theme_colors["accent"],
            selected_hover_color=self.theme_colors["accent_hover"],
            unselected_color=self.theme_colors["card"],
            unselected_hover_color=self.theme_colors["hover"],
            text_color=self.theme_colors["muted"],
        )
        self.market_selector.set("Все рынки")
        self.market_selector.grid(
            row=0, column=1, sticky="ew", padx=8, pady=(14, 10)
        )

        export_frame = ctk.CTkFrame(
            self.toolbar, fg_color="transparent"
        )
        export_frame.grid(
            row=0, column=2, sticky="e",
            padx=(0, SPACING["card"]), pady=(SPACING["card"], SPACING["control"]),
        )
        self.btn_export_csv = ctk.CTkButton(
            export_frame,
            text="⬇ CSV",
            width=92,
            height=32,
            corner_radius=RADIUS["pill"],
            font=_font(12, "bold"),
            fg_color=self.theme_colors["card"],
            hover_color=self.theme_colors["hover"],
            text_color=self.theme_colors["text"],
            border_width=1,
            border_color=self.theme_colors["border"],
            command=self._export_table_csv,
        )
        self.btn_export_csv.pack(side="left", padx=(0, 6))
        ui_animations.hover_tween(
            self.btn_export_csv, "border_color",
            self._hex_theme("border"), self._hex_theme("faint"),
        )
        self.btn_copy_table = ctk.CTkButton(
            export_frame,
            text="⧉ Копировать",
            width=118,
            height=32,
            corner_radius=RADIUS["pill"],
            font=_font(12),
            fg_color=self.theme_colors["card"],
            hover_color=self.theme_colors["hover"],
            text_color=self.theme_colors["text"],
            border_width=1,
            border_color=self.theme_colors["border"],
            command=self._copy_table_to_clipboard,
        )
        self.btn_copy_table.pack(side="left")
        ui_animations.hover_tween(
            self.btn_copy_table, "border_color",
            self._hex_theme("border"), self._hex_theme("faint"),
        )

        search_frame = ctk.CTkFrame(
            self.toolbar, fg_color="transparent"
        )
        search_frame.grid(
            row=1, column=0, sticky="w",
            padx=SPACING["card"], pady=(0, SPACING["card"]),
        )
        self.search_var = ctk.StringVar(master=self, value="")
        self.search_entry = ctk.CTkEntry(
            search_frame,
            width=260,
            height=36,
            corner_radius=RADIUS["control"],
            font=_font(12),
            fg_color=self.theme_colors["table"],
            border_color=self.theme_colors["border"],
            text_color=self.theme_colors["text"],
            placeholder_text="🔍 Поиск команды или лиги...",
            textvariable=self.search_var,
        )
        self.search_entry.pack(side="left")
        self.search_reset_button = ctk.CTkButton(
            search_frame,
            text="✕",
            width=36,
            height=36,
            corner_radius=RADIUS["control"],
            font=_font(12, "bold"),
            fg_color=self.theme_colors["table_header"],
            hover_color=self.theme_colors["hover"],
            text_color=self.theme_colors["muted"],
            command=self._clear_search,
        )
        self.search_reset_button.pack(side="left", padx=(6, 0))
        # Live search: the diffing table renderer makes per-keystroke
        # redraws cheap, so filtering follows the text immediately.
        self.search_var.trace_add("write", self._on_search_changed)

        self.only_top_one_checkbox = ctk.CTkCheckBox(
            self.toolbar,
            text="Только Топ-1 самый надёжный исход на матч",
            variable=self.only_top_one,
            command=self._render_rows,
            font=_font(11),
        )
        self.only_top_one_checkbox.grid(
            row=1, column=1, sticky="w",
            padx=(0, SPACING["card"]), pady=(0, SPACING["card"])
        )
        self.only_bets_checkbox = ctk.CTkCheckBox(
            self.toolbar,
            text="Только прогнозы «СТАВИТЬ»",
            variable=self.only_bets,
            command=self._render_rows,
            font=_font(11),
        )
        self.only_bets_checkbox.grid(
            row=1, column=2, sticky="e",
            padx=SPACING["card"], pady=(0, SPACING["card"])
        )

        self.kpi_strip = ctk.CTkFrame(
            self.matches_view, fg_color="transparent"
        )
        self.kpi_strip.grid(row=1, column=0, sticky="ew", pady=(0, 14))
        for column in range(4):
            self.kpi_strip.grid_columnconfigure(column, weight=1, uniform="kpi")
        for column, (title, badge, color) in enumerate((
            ("Активных событий", "РАСПИСАНИЕ", "accent"),
            ("Сигналов СТАВИТЬ", "МОДЕЛЬ", "positive"),
            ("Точность на дистанции (%)", "ИСТОРИЯ", "accent"),
            ("Общий ROI (%)", "ИСТОРИЯ", "positive"),
        )):
            card = ctk.CTkFrame(
                self.kpi_strip,
                fg_color=self.theme_colors["card"],
                border_color=self.theme_colors["border"],
                border_width=1,
                corner_radius=RADIUS["kpi"],
            )
            card.grid(
                row=0, column=column, sticky="ew",
                padx=(0 if column == 0 else 6, 0 if column == 3 else 6),
            )
            card.grid_columnconfigure(1, weight=1)
            indicator = ctk.CTkLabel(
                card,
                text="●",
                font=_font(10, "bold"),
                text_color=self.theme_colors[color],
            )
            indicator.grid(
                row=0, column=0, sticky="w",
                padx=(SPACING["card"], 4), pady=(SPACING["control"], 3)
            )
            ctk.CTkLabel(
                card,
                text=badge,
                font=_font(10, "bold"),
                text_color=self.theme_colors["faint"],
                anchor="w",
            ).grid(
                row=0, column=1, sticky="w",
                padx=(0, SPACING["card"]), pady=(SPACING["control"], 3),
            )
            ctk.CTkLabel(
                card,
                text=title,
                font=_font(11),
                text_color=self.theme_colors["muted"],
                anchor="w",
            ).grid(
                row=1, column=0, columnspan=2, sticky="w",
                padx=SPACING["card"],
            )
            value = ctk.CTkLabel(
                card,
                text="—",
                font=mono_font(28, "bold"),
                text_color=(
                    self.theme_colors["accent"] if column == 0
                    else self.theme_colors["text"]
                ),
                anchor="w",
            )
            value.grid(
                row=2, column=0, columnspan=2, sticky="w",
                padx=SPACING["card"], pady=(1, SPACING["card"]),
            )
            self.kpi_cards.append({
                "frame": card,
                "value": value,
                "badge": badge,
                "color": color,
                "indicator": indicator,
            })
            # Плавная подсветка карточки при наведении (микро-анимация).
            ui_animations.hover_tween(
                card, "border_color",
                self._hex_theme("border"), self._hex_theme("faint"),
            )

        self.tree_frame = ctk.CTkFrame(
            self.matches_view,
            fg_color=self.theme_colors["table"],
            border_color=self.theme_colors["border"],
            border_width=1,
            corner_radius=RADIUS["card"],
        )
        self.tree_frame.grid(row=2, column=0, sticky="nsew")
        self.tree_frame.grid_columnconfigure(0, weight=1)
        self.tree_frame.grid_rowconfigure(0, weight=1)

        columns = (
            "match", "bookmaker", "updated", "outcome", "odds",
            "model_prob", "market_prob", "ev", "verdict",
        )
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure(
            "Sports.Treeview",
            background=_theme_color("table", self.active_theme),
            fieldbackground=_theme_color("table", self.active_theme),
            foreground=_theme_color("text", self.active_theme),
            rowheight=tree_row_height(self),
            borderwidth=0,
            font=_ttk_font(TREE_FONT_SIZE),
        )
        style.configure(
            "Sports.Treeview.Heading",
            background=_theme_color("table_header", self.active_theme),
            foreground=_theme_color("muted", self.active_theme),
            font=_ttk_font(TREE_HEADING_FONT_SIZE, "bold"),
            relief="flat",
        )
        style.map(
            "Sports.Treeview",
            background=[(
                "selected", _theme_color("selected", self.active_theme)
            )],
            foreground=[("selected", _theme_color("text", self.active_theme))],
        )
        self.tree = ttk.Treeview(
            self.tree_frame,
            columns=columns,
            show="headings",
            style="Sports.Treeview",
        )
        self.tree.bind("<Configure>", self._resize_tree_columns, add="+")
        self.tree.bind("<Double-1>", self._open_selected_event)
        self.tree.bind("<Button-3>", self._show_match_context_menu)
        self.tree.bind("<Motion>", self._on_tree_hover, add="+")
        self.tree.bind("<Leave>", self._clear_tree_hover, add="+")
        self.tree.heading(
            "match", text="Матч", command=self._cycle_match_sort
        )
        self.tree.heading("bookmaker", text="Букмекер")
        self.tree.heading("updated", text="Обновл.")
        self.tree.heading("outcome", text="Исход")
        self.tree.heading(
            "odds", text="Коэфф.",
            command=lambda: self._toggle_sort("odds"),
        )
        self.tree.heading(
            "model_prob",
            text="Модель, %",
            command=lambda: self._toggle_sort("model_prob"),
        )
        self.tree.heading("market_prob", text="Линия БК, %")
        self.tree.heading(
            "ev", text="EV (%)",
            command=lambda: self._toggle_sort("ev"),
        )
        self.tree.heading("verdict", text="Оценка")
        self._update_sort_headers()

        for column, anchor in (
            ("match", "w"),
            ("bookmaker", "center"),
            ("updated", "center"),
            ("outcome", "center"),
            ("odds", "center"),
            ("model_prob", "center"),
            ("market_prob", "center"),
            ("ev", "center"),
            ("verdict", "center"),
        ):
            initial_width = FIXED_TREE_COLUMN_WIDTHS.get(
                column, 440 if column == "match" else 145
            )
            self.tree.column(
                column, width=initial_width, stretch=False, anchor=anchor
            )

        self.tree.tag_configure(
            "positive",
            foreground=_theme_color("positive", self.active_theme),
        )
        self.tree.tag_configure(
            "negative",
            foreground=_theme_color("negative", self.active_theme),
        )
        self.tree.tag_configure(
            "unpriced",
            foreground=_theme_color("unpriced", self.active_theme),
        )
        self.tree.tag_configure(
            "model",
            foreground=_theme_color("accent", self.active_theme),
        )
        self.tree.tag_configure(
            "row_hover",
            background=_theme_color("hover", self.active_theme),
        )
        self._hovered_tree_item = None
        scrollbar = ttk.Scrollbar(
            self.tree_frame, orient="vertical", command=self.tree.yview
        )
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.grid(row=0, column=0, sticky="nsew", padx=1, pady=1)
        self.after_idle(self._resize_tree_columns)
        scrollbar.grid(row=0, column=1, sticky="ns", pady=1)

        self.status_label = ctk.CTkLabel(
            self.matches_view,
            text="",
            font=_font(11),
            text_color=self.theme_colors["muted"],
            anchor="w",
        )
        self.status_label.grid(
            row=3, column=0, sticky="ew", padx=4, pady=(9, 0)
        )
        self.source_health_label = ctk.CTkLabel(
            self.matches_view,
            text="",
            font=_font(11),
            text_color=self.theme_colors["muted"],
            anchor="w",
        )
        self.source_health_label.grid(
            row=4, column=0, sticky="ew", padx=4, pady=(2, 0)
        )
        self.source_health_label.bind(
            "<Button-1>", self._show_source_health_details
        )
        self.empty_state_label = ctk.CTkLabel(
            self.tree_frame,
            text="",
            font=_font(13),
            text_color=self.theme_colors["muted"],
            justify="center",
        )
        self.empty_state_label.place_forget()
        self._render_source_health()
        self._update_kpi_cards()

    def _update_kpi_cards(self, summaries=None, filtered_rows=None):
        if summaries is not None:
            self.prediction_summaries = summaries
        if not self.kpi_cards:
            return

        wins = sum(
            summary.get("wins", 0)
            for summary in self.prediction_summaries.values()
        )
        losses = sum(
            summary.get("losses", 0)
            for summary in self.prediction_summaries.values()
        )
        settled = sum(
            summary.get("settled", 0)
            for summary in self.prediction_summaries.values()
        )
        accuracy = wins / (wins + losses) * 100 if wins + losses else None
        roi = (
            sum(
                summary["roi"] * summary.get("settled", 0)
                for summary in self.prediction_summaries.values()
                if summary.get("roi") is not None
            ) / settled
            if settled else None
        )
        if filtered_rows is None:
            filtered_rows = BettingAdvisorApp._get_filtered_rows(self)
        signals = sum(row.tag == "positive" for row in filtered_rows)
        values = (
            str(len(self.matches)),
            str(signals),
            f"{accuracy:.1f}%" if accuracy is not None else "—",
            f"{roi:+.1f}%" if roi is not None else "—",
        )
        for card, value in zip(self.kpi_cards, values):
            # Count-Up (260 мс, ease-out): число пробегает от
            # предыдущего значения к новому.
            ui_animations.count_up(self, card["value"], value)
            card["frame"].configure(
                fg_color=self.theme_colors["card"],
                border_color=self.theme_colors["border"],
            )

    def _get_filtered_rows(self):
        search_var = getattr(self, "search_var", None)
        return filter_display_rows(
            self.display_rows,
            selected_league=self.selected_league,
            selected_sport=getattr(self, "selected_sport", None),
            market_filter=self.market_filter.get(),
            only_bets=self.only_bets.get(),
            only_top_one=self.only_top_one.get(),
            min_odds=self.settings["min_odds"],
            sort_mode=self.sort_mode,
            sort_descending=self.sort_descending,
            favorite_keys=(
                self.favorites
                if getattr(self, "show_favorites", False) else None
            ),
            search_query=(search_var.get() if search_var is not None else ""),
        )

    def _on_search_changed(self, *_args):
        self._render_rows()

    def _clear_search(self):
        self.search_var.set("")
        self._render_rows()

    def _table_export_rows(self):
        """Current filtered rows as plain-text values for CSV/clipboard."""
        return [
            [
                row.match_label,
                row.league_name,
                format_local_datetime(row.match_date),
                row.bookmaker,
                row.updated_label,
                row.outcome,
                row.odds_label,
                row.probability_label,
                row.market_probability_label,
                row.ev_label,
                row.verdict,
            ]
            for row in self._get_filtered_rows()
        ]

    def _export_table_csv(self):
        rows = self._table_export_rows()
        if not rows:
            self.status_label.configure(text="Таблица пуста — экспортировать нечего.")
            return
        filename = filedialog.asksaveasfilename(
            parent=self,
            defaultextension=".csv",
            filetypes=[("CSV (Excel)", "*.csv"), ("Все файлы", "*.*")],
            initialfile=(
                f"прогнозы_{datetime.now():%Y-%m-%d_%H%M}.csv"
            ),
        )
        if not filename:
            return
        with open(filename, "w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle, delimiter=";")
            writer.writerow(CSV_EXPORT_HEADERS)
            writer.writerows(
                [_csv_safe(value) for value in row] for row in rows
            )
        self.status_label.configure(
            text=f"Экспортировано строк: {len(rows)} → {filename}"
        )

    def _copy_table_to_clipboard(self):
        rows = self._table_export_rows()
        if not rows:
            self.status_label.configure(text="Таблица пуста — копировать нечего.")
            return
        lines = ["\t".join(CSV_EXPORT_HEADERS)]
        lines.extend("\t".join(values) for values in rows)
        self.clipboard_clear()
        self.clipboard_append("\n".join(lines))
        self.status_label.configure(
            text=f"Скопировано строк: {len(rows)} — вставьте в Excel или письмо."
        )

    def _clear_tree_hover(self, _event=None):
        item = getattr(self, "_hovered_tree_item", None)
        if not item:
            return
        if self.tree.exists(item):
            tags = tuple(
                tag for tag in self.tree.item(item, "tags")
                if tag != "row_hover"
            )
            self.tree.item(item, tags=tags)
        self._hovered_tree_item = None

    def _on_tree_hover(self, event):
        item = self.tree.identify_row(event.y)
        if item == self._hovered_tree_item:
            return
        self._clear_tree_hover()
        if not item:
            return
        tags = tuple(self.tree.item(item, "tags"))
        self.tree.item(item, tags=(*tags, "row_hover"))
        self._hovered_tree_item = item

    def _build_settings_page(self):
        self.settings_view = ctk.CTkScrollableFrame(
            self.main_panel, fg_color="transparent"
        )
        self.settings_view.grid(row=0, column=0, sticky="nsew")
        self.settings_view.grid_columnconfigure(0, weight=1)
        self.settings_view.grid_columnconfigure(1, weight=1)
        self.settings_view.grid_remove()
        self.settings_title_label = ctk.CTkLabel(
            self.settings_view,
            text="Настройки",
            font=_font(20, "bold"),
            anchor="w",
        )
        self.settings_title_label.grid(
            row=0, column=0, sticky="ew",
            padx=14, pady=(18, 5),
        )
        self.settings_back_button = ctk.CTkButton(
            self.settings_view,
            text="← Назад к матчам",
            width=180,
            height=36,
            corner_radius=RADIUS["control"],
            font=_font(12, "bold"),
            fg_color=self.theme_colors["accent"],
            hover_color=self.theme_colors["accent_hover"],
            command=self._show_matches,
        )
        self.settings_back_button.grid(
            row=0, column=1, sticky="e",
            padx=14, pady=(18, 5),
        )
        ctk.CTkLabel(
            self.settings_view,
            text="Параметры стратегии, ставки и оформления приложения",
            font=_font(12),
            text_color=self.theme_colors["muted"],
            anchor="w",
        ).grid(
            row=1, column=0, columnspan=2, sticky="ew",
            padx=14, pady=(0, 18),
        )

        theme_card = self._settings_card(
            2, 0, "Цветовая тема", "Применяется сразу, без перезапуска."
        )
        self.theme_selector = ctk.CTkSegmentedButton(
            theme_card,
            values=list(THEME_LABELS.values()),
            command=self._on_settings_theme_changed,
            font=_font(12),
            corner_radius=RADIUS["compact"],
        )
        self.theme_selector.set(THEME_LABELS[self.settings["theme"]])
        self.theme_selector.pack(
            fill="x", padx=SPACING["card"],
            pady=(SPACING["card"], SPACING["card"]),
        )

        deposit_card = self._settings_card(
            2, 1, "Ваш депозит по умолчанию (₽)", "Используется в карточке события."
        )
        self.settings_deposit_entry = ctk.CTkEntry(
            deposit_card, height=36, font=_font(13)
        )
        self.settings_deposit_entry.insert(0, str(self.settings["deposit"]))
        self.settings_deposit_entry.pack(
            fill="x", padx=SPACING["card"],
            pady=(SPACING["card"], SPACING["card"]),
        )

        strategy_card = self._settings_card(
            3, 0, "Режим стратегии", "Уровень риска определяет порог EV и размер ставки."
        )
        self.strategy_selector = ctk.CTkSegmentedButton(
            strategy_card,
            values=list(STRATEGY_LABELS.values()),
            command=self._on_strategy_changed,
            font=_font(12),
            corner_radius=RADIUS["compact"],
        )
        self.strategy_selector.set(
            STRATEGY_LABELS[self.settings["strategy_mode"]]
        )
        self.strategy_selector.pack(
            fill="x", padx=SPACING["card"], pady=(SPACING["card"], 6)
        )
        self.strategy_description = ctk.CTkLabel(
            strategy_card,
            text=STRATEGY_DESCRIPTIONS[self.settings["strategy_mode"]],
            font=_font(11),
            text_color=self.theme_colors["muted"],
            anchor="w",
            wraplength=480,
        )
        self.strategy_description.pack(
            fill="x", padx=SPACING["card"], pady=(2, 6)
        )
        # Предупреждение о калибровке: в aggressive-пресете показывается,
        # когда выборка завершённых прогнозов по рынку меньше порога.
        self.strategy_warning_label = ctk.CTkLabel(
            strategy_card,
            text="",
            font=_font(11),
            anchor="w",
            wraplength=480,
            justify="left",
        )
        self.strategy_warning_label.pack(
            fill="x", padx=SPACING["card"], pady=(0, SPACING["card"])
        )

        odds_card = self._settings_card(
            3, 1, "Минимальный коэффициент отбора",
            "Применяется к реальным линиям в фильтре «Топ-1».",
        )
        self.min_odds_entry = ctk.CTkEntry(
            odds_card, height=36, font=_font(13)
        )
        self.min_odds_entry.insert(0, str(self.settings["min_odds"]))
        self.min_odds_entry.pack(
            fill="x", padx=SPACING["card"],
            pady=(SPACING["card"], SPACING["card"]),
        )

        refresh_card = self._settings_card(
            4, 0, "Автообновление при запуске",
            "Загружает расписание и линию сразу после открытия приложения.",
        )
        self.auto_refresh_var = BooleanVar(
            value=self.settings["auto_refresh_on_start"]
        )
        self.auto_refresh_switch = ctk.CTkSwitch(
            refresh_card,
            text="Обновлять линию при запуске",
            variable=self.auto_refresh_var,
            font=_font(12),
        )
        self.auto_refresh_switch.pack(
            anchor="w", padx=SPACING["card"],
            pady=(SPACING["card"], SPACING["card"]),
        )

        leagues_card = self._settings_card(
            4, 1, "Лиги для обновления",
            "Отметьте турниры, которые собирать при «Обновить линию».",
        )
        enabled = self.settings.get("enabled_leagues")
        enabled_set = (
            set(ESPN_LEAGUES) if enabled is None else set(enabled)
        )
        self.league_checkboxes = {}
        for code, league_data in ESPN_LEAGUES.items():
            sport = league_data["sport"]
            variable = BooleanVar(value=code in enabled_set)
            checkbox = ctk.CTkCheckBox(
                leagues_card,
                text=(
                    f"{SPORT_ICONS.get(sport, '•')}  "
                    f"{league_data['league_name']}  ({code})"
                ),
                variable=variable,
                font=_font(11),
            )
            checkbox.pack(
                anchor="w", padx=SPACING["card"], pady=2,
            )
            self.league_checkboxes[code] = checkbox

        actions = ctk.CTkFrame(self.settings_view, fg_color="transparent")
        actions.grid(
            row=5, column=0, columnspan=2, sticky="ew",
            padx=10, pady=(14, 20),
        )
        self.save_settings_button = ctk.CTkButton(
            actions,
            text="Сохранить настройки",
            width=190,
            height=38,
            corner_radius=RADIUS["control"],
            font=_font(12, "bold"),
            fg_color=self.theme_colors["accent"],
            command=self._save_settings,
        )
        self.save_settings_button.pack(side="left", padx=4)
        self.settings_status = ctk.CTkLabel(
            actions, text="", font=_font(11),
            text_color=self.theme_colors["muted"], anchor="w"
        )
        self.settings_status.pack(side="left", padx=12)

    def _settings_card(self, row, column, title, description):
        card = ctk.CTkFrame(
            self.settings_view,
            fg_color=self.theme_colors["card"],
            border_color=self.theme_colors["border"],
            border_width=1,
            corner_radius=RADIUS["card"],
        )
        card.grid(
            row=row,
            column=column,
            sticky="nsew",
            padx=8,
            pady=8,
        )
        ctk.CTkLabel(
            card,
            text=title,
            font=_font(14, "bold"),
            anchor="w",
        ).pack(fill="x", padx=16, pady=(16, 4))
        ctk.CTkLabel(
            card,
            text=description,
            font=_font(11),
            text_color=self.theme_colors["muted"],
            anchor="w",
            wraplength=480,
        ).pack(fill="x", padx=SPACING["card"], pady=(0, SPACING["card"]))
        self.settings_card_frames.append(card)
        return card

    def _build_journal_page(self):
        self.journal_view = ctk.CTkScrollableFrame(
            self.main_panel, fg_color="transparent"
        )
        self.journal_view.grid(row=0, column=0, sticky="nsew")
        self.journal_view.grid_columnconfigure(0, weight=1)
        self.journal_view.grid_remove()
        self.journal_title_label = ctk.CTkLabel(
            self.journal_view,
            text="Журнал прогнозов",
            font=_font(20, "bold"),
            anchor="w",
        )
        self.journal_title_label.grid(
            row=0, column=0, sticky="ew", padx=14, pady=(18, 5),
        )
        journal_header_buttons = ctk.CTkFrame(
            self.journal_view, fg_color="transparent"
        )
        journal_header_buttons.grid(
            row=0, column=1, sticky="e", padx=14, pady=(18, 5),
        )
        self.journal_export_button = ctk.CTkButton(
            journal_header_buttons,
            text="⬇ CSV",
            width=92,
            height=36,
            corner_radius=RADIUS["control"],
            font=_font(12, "bold"),
            command=self._export_journal_csv,
        )
        self.journal_export_button.pack(side="left", padx=(0, 8))
        self.journal_refresh_button = ctk.CTkButton(
            journal_header_buttons,
            text="Обновить",
            width=120,
            height=36,
            corner_radius=RADIUS["control"],
            font=_font(12),
            command=self._refresh_journal_page,
        )
        self.journal_refresh_button.pack(side="left", padx=(0, 8))
        self.journal_back_button = ctk.CTkButton(
            journal_header_buttons,
            text="← Назад к матчам",
            width=180,
            height=36,
            corner_radius=RADIUS["control"],
            font=_font(12, "bold"),
            fg_color=self.theme_colors["accent"],
            hover_color=self.theme_colors["accent_hover"],
            command=self._show_matches,
        )
        self.journal_back_button.pack(side="left")

        ctk.CTkLabel(
            self.journal_view,
            text=(
                "Каждый сигнал записан до начала матча: кэф, вероятности "
                "модели и рынка зафиксированы на момент прогноза; closing "
                "odds обновляется при каждом пересчёте линии. EV по закрытию "
                "считается по той же вероятности модели, но по финальному кэфу."
            ),
            font=_font(12),
            text_color=self.theme_colors["muted"],
            anchor="w",
            wraplength=980,
            justify="left",
        ).grid(
            row=1, column=0, columnspan=2, sticky="ew",
            padx=14, pady=(0, 10),
        )

        filters_frame = ctk.CTkFrame(
            self.journal_view, fg_color="transparent"
        )
        filters_frame.grid(
            row=2, column=0, columnspan=2, sticky="ew", padx=14, pady=(0, 10)
        )
        sport_options = ("Все виды спорта",) + tuple(
            SPORT_NAMES[sport] for sport in SPORT_CODES
        )
        self.journal_sport_selector = ctk.CTkSegmentedButton(
            filters_frame,
            values=sport_options,
            command=lambda _v: self._refresh_journal_page(),
            font=_font(11),
            corner_radius=RADIUS["compact"],
        )
        self.journal_sport_selector.set(sport_options[0])
        self.journal_sport_selector.grid(row=0, column=0, sticky="w")

        self.journal_period_selector = ctk.CTkSegmentedButton(
            filters_frame,
            values=[label for label, _days in JOURNAL_PERIODS],
            command=lambda _v: self._refresh_journal_page(),
            font=_font(11),
            corner_radius=RADIUS["compact"],
        )
        self.journal_period_selector.set(JOURNAL_PERIODS[1][0])
        self.journal_period_selector.grid(
            row=1, column=0, sticky="w", pady=(6, 0)
        )

        self.journal_status_var = StringVar(
            value=JOURNAL_STATUS_LABELS[""]
        )
        self.journal_status_selector = ctk.CTkOptionMenu(
            filters_frame,
            values=list(JOURNAL_STATUS_LABELS.values()),
            command=lambda _v: self._refresh_journal_page(),
            variable=self.journal_status_var,
            font=_font(11),
            width=170,
        )
        self.journal_status_selector.set(JOURNAL_STATUS_LABELS[""])
        self.journal_status_selector.grid(
            row=0, column=1, sticky="e", padx=(10, 0)
        )

        self.journal_table_frame = ctk.CTkFrame(
            self.journal_view,
            fg_color=self.theme_colors["table"],
            border_color=self.theme_colors["border"],
            border_width=1,
            corner_radius=RADIUS["card"],
        )
        self.journal_table_frame.grid(
            row=3, column=0, columnspan=2, sticky="nsew", pady=(0, 8)
        )
        self.journal_table_frame.grid_columnconfigure(0, weight=1)
        self.journal_table_frame.grid_rowconfigure(0, weight=1)
        journal_columns = (
            "match", "league", "match_date", "market", "odds", "model_prob",
            "market_prob", "ev", "model_version", "status", "result",
            "closing_odds", "closing_ev",
        )
        self.journal_tree = ttk.Treeview(
            self.journal_table_frame,
            columns=journal_columns,
            show="headings",
            style="Sports.Treeview",
        )
        for column, heading, width, anchor in (
            ("match", "Матч", 230, "w"),
            ("league", "Лига", 150, "w"),
            ("match_date", "Дата", 140, "center"),
            ("market", "Рынок", 110, "center"),
            ("odds", "Кэф", 70, "center"),
            ("model_prob", "Модель, %", 100, "center"),
            ("market_prob", "Рынок, %", 100, "center"),
            ("ev", "EV, %", 80, "center"),
            ("model_version", "Версия", 180, "center"),
            ("status", "Статус", 100, "center"),
            ("result", "Результат", 90, "center"),
            ("closing_odds", "Closing", 80, "center"),
            ("closing_ev", "EV закр., %", 100, "center"),
        ):
            self.journal_tree.heading(column, text=heading)
            self.journal_tree.column(
                column, width=width, stretch=False, anchor=anchor
            )
        self.journal_tree.tag_configure(
            "row_won",
            foreground=_theme_color("positive", self.active_theme),
        )
        self.journal_tree.tag_configure(
            "row_lost",
            foreground=_theme_color("negative", self.active_theme),
        )
        self.journal_tree.grid(row=0, column=0, sticky="nsew", padx=1, pady=1)
        self.journal_status = ctk.CTkLabel(
            self.journal_view,
            text="",
            font=_font(11),
            text_color=self.theme_colors["muted"],
            anchor="w",
            wraplength=980,
            justify="left",
        )
        self.journal_status.grid(
            row=4, column=0, columnspan=2, sticky="ew",
            padx=14, pady=(0, 20),
        )

    def _build_performance_page(self):
        self.performance_view = ctk.CTkScrollableFrame(
            self.main_panel, fg_color="transparent"
        )
        self.performance_view.grid(row=0, column=0, sticky="nsew")
        self.performance_view.grid_columnconfigure(0, weight=1)
        self.performance_view.grid_columnconfigure(1, weight=1)
        self.performance_view.grid_remove()
        self.performance_title_label = ctk.CTkLabel(
            self.performance_view,
            text="Эффективность",
            font=_font(20, "bold"),
            anchor="w",
        )
        self.performance_title_label.grid(
            row=0, column=0, sticky="ew", padx=14, pady=(18, 5),
        )
        performance_header_buttons = ctk.CTkFrame(
            self.performance_view, fg_color="transparent"
        )
        performance_header_buttons.grid(
            row=0, column=1, sticky="e", padx=14, pady=(18, 5),
        )
        self.performance_refresh_button = ctk.CTkButton(
            performance_header_buttons,
            text="Обновить",
            width=120,
            height=36,
            corner_radius=RADIUS["control"],
            font=_font(12),
            command=self._refresh_performance_page,
        )
        self.performance_refresh_button.pack(side="left", padx=(0, 8))
        self.performance_back_button = ctk.CTkButton(
            performance_header_buttons,
            text="← Назад к матчам",
            width=180,
            height=36,
            corner_radius=RADIUS["control"],
            font=_font(12, "bold"),
            fg_color=self.theme_colors["accent"],
            hover_color=self.theme_colors["accent_hover"],
            command=self._show_matches,
        )
        self.performance_back_button.pack(side="left")
        ctk.CTkLabel(
            self.performance_view,
            text=(
                "Все метрики считаются по записям журнала прогнозов "
                "(равная ставка 1 ед. на каждый сигнал «СТАВИТЬ»), только "
                "рассчитанные прогнозы. Прогнозы, по которым ещё нет "
                "результата, в ROI не попадают."
            ),
            font=_font(12),
            text_color=self.theme_colors["muted"],
            anchor="w",
            wraplength=980,
            justify="left",
        ).grid(
            row=1, column=0, columnspan=2, sticky="ew",
            padx=14, pady=(0, 10),
        )

        # KPI-карточка на период: ставки, win rate, ROI, прибыль,
        # просадка банка, Brier, средний CLV.
        self.performance_metric_cards = []
        for column, (title, _days) in enumerate(EFFICIENCY_PERIODS):
            card = ctk.CTkFrame(
                self.performance_view,
                fg_color=self.theme_colors["card"],
                border_color=self.theme_colors["border"],
                border_width=1,
                corner_radius=RADIUS["card"],
            )
            card.grid(
                row=2, column=column, sticky="ew",
                padx=(0 if column == 0 else 6, 0 if column == 3 else 6),
                pady=(0, 14),
            )
            ctk.CTkLabel(
                card,
                text=title,
                font=_font(13, "bold"),
                text_color=self.theme_colors["text"],
                anchor="w",
            ).grid(
                row=0, column=0, columnspan=2, sticky="w",
                padx=SPACING["card"], pady=(SPACING["card"], 4),
            )
            labels = {}
            for row, key in enumerate(
                ("bets", "win_rate", "roi", "profit", "max_drawdown",
                 "brier", "avg_clv"),
                start=1,
            ):
                name = ctk.CTkLabel(
                    card,
                    text=PERFORMANCE_METRIC_LABELS[key],
                    font=_font(11),
                    text_color=self.theme_colors["muted"],
                    anchor="w",
                )
                name.grid(
                    row=row, column=0, sticky="w", padx=SPACING["card"]
                )
                value = ctk.CTkLabel(
                    card,
                    text="—",
                    font=_font(12, "bold"),
                    text_color=self.theme_colors["text"],
                    anchor="e",
                )
                value.grid(
                    row=row, column=1, sticky="e",
                    padx=SPACING["card"],
                    pady=(0, SPACING["compact"]) if key == "avg_clv" else (0, 1),
                )
                labels[key] = value
            self.performance_metric_cards.append(
                {"frame": card, "labels": labels}
            )

        self.performance_status = ctk.CTkLabel(
            self.performance_view,
            text="",
            font=_font(11),
            text_color=self.theme_colors["muted"],
            anchor="w",
            wraplength=980,
            justify="left",
        )
        self.performance_status.grid(
            row=3, column=0, columnspan=2, sticky="ew",
            padx=14, pady=(0, 10),
        )

        # График накопленной прибыли (кривая банка) на tk.Canvas —
        # без внешних зависимостей.
        chart_card = ctk.CTkFrame(
            self.performance_view,
            fg_color=self.theme_colors["card"],
            border_color=self.theme_colors["border"],
            border_width=1,
            corner_radius=RADIUS["card"],
        )
        chart_card.grid(
            row=4, column=0, columnspan=2, sticky="nsew",
            padx=14, pady=(0, 20),
        )
        chart_card.grid_columnconfigure(0, weight=1)
        self.performance_chart_card = chart_card
        ctk.CTkLabel(
            chart_card,
            text="Кривая банка (накопленная прибыль, flat 1 ед.)",
            font=_font(13, "bold"),
            text_color=self.theme_colors["text"],
            anchor="w",
        ).grid(
            row=0, column=0, sticky="w",
            padx=SPACING["card"], pady=(SPACING["card"], 4),
        )
        self.performance_chart = tk.Canvas(
            chart_card,
            height=220,
            highlightthickness=0,
            bg=self._canvas_bg_color(),
        )
        self.performance_chart.grid(
            row=1, column=0, sticky="nsew",
            padx=SPACING["card"], pady=(0, SPACING["card"]),
        )
        chart_card.grid_rowconfigure(1, weight=1)

    def _canvas_bg_color(self):
        return _theme_color("table", self.active_theme)

    def _refresh_performance_page(self):
        """Load efficiency metrics for every period from predictions_history."""
        try:
            rows = get_efficiency_rows()
            pending = count_pending_predictions()
        except Exception as exc:
            logger.exception("Non-fatal: efficiency load failed")
            self.performance_status.configure(
                text=f"Не удалось загрузить эффективность: {exc}",
                text_color=self.theme_colors["negative"],
            )
            return
        now = datetime.now(timezone.utc)
        period_metrics = []
        for title, days in EFFICIENCY_PERIODS:
            since = (
                now - timedelta(days=days) if days is not None else None
            )
            period_metrics.append(
                (title, compute_efficiency_metrics(rows, since))
            )
        all_time = period_metrics[-1][1]
        self._performance_period_metrics = period_metrics
        for (title, metrics), card in zip(
            period_metrics, self.performance_metric_cards
        ):
            card["labels"]["bets"].configure(
                text=(
                    f"{metrics['bets']} (↑{metrics['wins']})"
                    if metrics["bets"] else "—"
                )
            )
            card["labels"]["win_rate"].configure(
                text=(
                    f"{metrics['win_rate']:.1f}%"
                    if metrics["win_rate"] is not None else "—"
                )
            )
            card["labels"]["roi"].configure(
                text=(
                    f"{metrics['roi']:+.1f}%"
                    if metrics["roi"] is not None else "—"
                )
            )
            card["labels"]["profit"].configure(
                text=(
                    f"{metrics['profit']:+.2f} ед."
                    if metrics["profit"] is not None else "—"
                )
            )
            card["labels"]["max_drawdown"].configure(
                text=(
                    f"−{metrics['max_drawdown']:.2f} ед."
                    if metrics["max_drawdown"] is not None else "—"
                )
            )
            card["labels"]["brier"].configure(
                text=(
                    f"{metrics['brier']:.3f}"
                    if metrics["brier"] is not None else "—"
                )
            )
            card["labels"]["avg_clv"].configure(
                text=(
                    f"{metrics['avg_clv']:+.1f}%"
                    if metrics["avg_clv"] is not None else "—"
                )
            )

        parts = []
        if all_time["bets"]:
            parts.append(
                f"Всего рассчитано: {all_time['bets']} "
                f"(прошло: {all_time['wins']})"
            )
        if pending:
            parts.append(f"ожидают расчёта: {pending}")
        if parts:
            parts.append("Метрика «—» = за период нет рассчитанных прогнозов.")
            self.performance_status.configure(
                text="  ·  ".join(parts),
                text_color=self.theme_colors["muted"],
            )
        else:
            self.performance_status.configure(
                text=(
                    "Недостаточно данных: страница наполняется рассчитанными "
                    "сигналами «СТАВИТЬ» из журнала прогнозов. Запустите "
                    "«Обновить линию» и дождитесь расчёта матчей."
                ),
                text_color=self.theme_colors["muted"],
            )
        self._draw_performance_chart(all_time["equity"])

    def _draw_performance_chart(self, equity):
        """Cumulative bank curve on tk.Canvas; honest empty state."""
        canvas = self.performance_chart
        canvas.delete("all")
        width = max(int(canvas.winfo_width() or 900), 200)
        height = max(int(canvas.winfo_height() or 220), 100)
        canvas.configure(width=width, height=height)
        accent = _theme_color("accent", self.active_theme)
        muted = _theme_color("muted", self.active_theme)
        if not equity:
            canvas.create_text(
                width // 2, height // 2,
                text="Недостаточно данных за период",
                fill=muted,
                font=_ttk_font(12),
            )
            return
        left, right = 8, width - 8
        top, bottom = 8, height - 8
        values = [0.0] + list(equity)
        lo, hi = min(values), max(values)
        if math.isclose(hi, lo):
            hi = lo + 1.0
        span = hi - lo

        def px(i):
            return left + (right - left) * i / (len(values) - 1)

        def py(v):
            return bottom - (bottom - top) * (v - lo) / span

        # Zero line when the curve crosses it.
        if lo < 0 < hi:
            zero_y = py(0.0)
            canvas.create_line(
                left, zero_y, right, zero_y,
                fill=muted, dash=(4, 4),
            )
        points = []
        for i, value in enumerate(values):
            points.extend((px(i), py(value)))
        canvas.create_line(*points, fill=accent, width=2)
        canvas.create_text(
            right, top - 2 + 10,
            text=f"{lo:+.1f} … {hi:+.1f} ед.",
            fill=muted, anchor="ne", font=_ttk_font(10),
        )

    def _journal_filters(self):
        """Current journal filters as get_predictions_journal arguments."""
        sport_label = self.journal_sport_selector.get()
        sport = None
        if sport_label != "Все виды спорта":
            sport = next(
                (
                    code for code, name in SPORT_NAMES.items()
                    if name == sport_label
                ),
                None,
            )
        days = next(
            days
            for label, days in JOURNAL_PERIODS
            if label == self.journal_period_selector.get()
        )
        date_from = None
        if days is not None:
            date_from = datetime.now(timezone.utc) - timedelta(days=days)
        status_label = self.journal_status_var.get()
        status = next(
            (
                code for code, label in JOURNAL_STATUS_LABELS.items()
                if label == status_label
            ),
            None,
        )
        return sport, status, date_from

    def _journal_result_label(self, row):
        if row.get("actual_home_score") is None:
            return "—"
        return (
            f"{row['actual_home_score']}:{row['actual_away_score']}"
        )

    def _journal_table_rows(self, rows):
        """Journal DB rows as display tuples for the Treeview and CSV."""
        table_rows = []
        for row in rows:
            match_label = (
                f"{display_team_name(row['home_team'])} — "
                f"{display_team_name(row['away_team'])}"
            )
            model_prob = row.get("model_prob")
            market_prob = row.get("market_prob")
            status = row.get("status") or "pending"
            status_label = JOURNAL_STATUS_LABELS.get(status, status)
            closing_ev = _flat_stake_ev(row.get("closing_odds"), model_prob)
            created = row.get("created_at")
            table_rows.append((
                match_label,
                row.get("league_name") or "—",
                format_local_datetime(row["match_date"]),
                _journal_market_label(
                    row["market_type"], row["selection"], row["market_line"]
                ),
                f"{row['odds']:.2f}",
                f"{model_prob * 100:.1f}" if model_prob is not None else "—",
                (
                    f"{market_prob * 100:.1f}"
                    if market_prob is not None else "—"
                ),
                f"{row['ev'] * 100:+.1f}" if row.get("ev") is not None else "—",
                row.get("model_version") or "—",
                status_label,
                self._journal_result_label(row),
                (
                    f"{row['closing_odds']:.2f}"
                    if row.get("closing_odds") is not None else "—"
                ),
                f"{closing_ev:+.1f}" if closing_ev is not None else "—",
                (
                    format_local_datetime(created)
                    if created is not None else "—"
                ),
                status,
            ))
        return table_rows

    def _refresh_journal_page(self):
        """Load the journal rows from the DB with the current filters."""
        sport, status, date_from = self._journal_filters()
        try:
            rows = get_predictions_journal(
                sport=sport, status=status, date_from=date_from,
            )
        except Exception as exc:
            logger.exception("Non-fatal: journal load failed")
            self.journal_status.configure(
                text=f"Не удалось загрузить журнал: {exc}",
                text_color=self.theme_colors["negative"],
            )
            return
        self._journal_rows = rows
        table_rows = self._journal_table_rows(rows)
        self.journal_tree.delete(*self.journal_tree.get_children())
        for values in table_rows:
            status = values[-1]
            self.journal_tree.insert(
                "", "end",
                values=values[:-1],
                tags=(f"row_{status}",) if status in ("won", "lost") else (),
            )
        if not rows:
            self.journal_status.configure(
                text=(
                    "Недостаточно данных: журнал наполняется сигналами "
                    "«СТАВИТЬ» при обновлении линии. Запустите "
                    "«Обновить линию» или выберите другой период."
                ),
                text_color=self.theme_colors["muted"],
            )
            return
        pending = sum(1 for row in rows if row.get("status") == "pending")
        settled = len(rows) - pending
        self.journal_status.configure(
            text=(
                f"Записей: {len(rows)} "
                f"(ожидают расчёта: {pending}, рассчитано: {settled})"
            ),
            text_color=self.theme_colors["muted"],
        )

    def _export_journal_csv(self):
        rows = self._journal_rows if hasattr(self, "_journal_rows") else []
        if not rows:
            self.journal_status.configure(
                text="Журнал пуст — экспортировать нечего."
            )
            return
        table_rows = self._journal_table_rows(rows)
        filename = filedialog.asksaveasfilename(
            parent=self,
            defaultextension=".csv",
            filetypes=[("CSV (Excel)", "*.csv"), ("Все файлы", "*.*")],
            initialfile=(
                f"журнал_прогнозов_{datetime.now():%Y-%m-%d_%H%M}.csv"
            ),
        )
        if not filename:
            return
        with open(filename, "w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle, delimiter=";")
            writer.writerow(JOURNAL_CSV_HEADERS)
            writer.writerows(
                [_csv_safe(value) for value in values[:-1]]
                for values in table_rows
            )
        self.journal_status.configure(
            text=f"Экспортировано строк: {len(table_rows)} → {filename}"
        )

    def _build_accuracy_page(self):
        self.accuracy_view = ctk.CTkScrollableFrame(
            self.main_panel, fg_color="transparent"
        )
        self.accuracy_view.grid(row=0, column=0, sticky="nsew")
        self.accuracy_view.grid_columnconfigure(0, weight=1)
        self.accuracy_view.grid_columnconfigure(1, weight=1)
        self.accuracy_view.grid_remove()
        self.accuracy_title_label = ctk.CTkLabel(
            self.accuracy_view,
            text="Точность модели",
            font=_font(20, "bold"),
            anchor="w",
        )
        self.accuracy_title_label.grid(
            row=0, column=0, sticky="ew",
            padx=14, pady=(18, 5),
        )
        accuracy_header_buttons = ctk.CTkFrame(
            self.accuracy_view, fg_color="transparent"
        )
        accuracy_header_buttons.grid(
            row=0, column=1, sticky="e",
            padx=14, pady=(18, 5),
        )
        self.accuracy_refresh_button = ctk.CTkButton(
            accuracy_header_buttons,
            text="Обновить",
            width=120,
            height=36,
            corner_radius=RADIUS["control"],
            font=_font(12),
            command=self._refresh_accuracy_page,
        )
        self.accuracy_refresh_button.pack(side="left", padx=(0, 8))
        self.accuracy_back_button = ctk.CTkButton(
            accuracy_header_buttons,
            text="← Назад к матчам",
            width=180,
            height=36,
            corner_radius=RADIUS["control"],
            font=_font(12, "bold"),
            fg_color=self.theme_colors["accent"],
            hover_color=self.theme_colors["accent_hover"],
            command=self._show_matches,
        )
        self.accuracy_back_button.pack(side="left")
        ctk.CTkLabel(
            self.accuracy_view,
            text=(
                "Статистика рассчитанных прогнозов «СТАВИТЬ» по сохранённой "
                "истории: точность вердиктов и реализованный ROI при равной "
                "ставке по каждой линии."
            ),
            font=_font(12),
            text_color=self.theme_colors["muted"],
            anchor="w",
            wraplength=980,
            justify="left",
        ).grid(
            row=1, column=0, columnspan=2, sticky="ew",
            padx=14, pady=(0, 18),
        )

        self.accuracy_summary_cards = []
        for column, (title, badge, color) in enumerate((
            ("Рассчитано прогнозов", "ИСТОРИЯ", "accent"),
            ("Точность вердиктов", "ФАКТ", "accent"),
            ("ROI (реализованный EV)", "ФАКТ", "positive"),
            ("Средний предсказанный EV", "МОДЕЛЬ", "positive"),
        )):
            card = ctk.CTkFrame(
                self.accuracy_view,
                fg_color=self.theme_colors["card"],
                border_color=self.theme_colors["border"],
                border_width=1,
                corner_radius=RADIUS["card"],
            )
            card.grid(
                row=2, column=column, sticky="ew",
                padx=(0 if column == 0 else 6, 0 if column == 3 else 6),
                pady=(0, 14),
            )
            card.grid_columnconfigure(1, weight=1)
            indicator = ctk.CTkLabel(
                card,
                text="●",
                font=_font(11, "bold"),
                text_color=self.theme_colors[color],
            )
            indicator.grid(
                row=0, column=0, sticky="w",
                padx=(SPACING["card"], 6), pady=(SPACING["control"], 3)
            )
            ctk.CTkLabel(
                card,
                text=badge,
                font=_font(9, "bold"),
                text_color=self.theme_colors["muted"],
                anchor="w",
            ).grid(
                row=0, column=1, sticky="w",
                padx=(0, SPACING["card"]), pady=(SPACING["control"], 3),
            )
            ctk.CTkLabel(
                card,
                text=title,
                font=_font(11),
                text_color=self.theme_colors["muted"],
                anchor="w",
            ).grid(
                row=1, column=0, columnspan=2, sticky="w",
                padx=SPACING["card"],
            )
            value = ctk.CTkLabel(
                card,
                text="—",
                font=_font(20, "bold"),
                text_color=self.theme_colors["text"],
                anchor="w",
            )
            value.grid(
                row=2, column=0, columnspan=2, sticky="w",
                padx=SPACING["card"], pady=(1, SPACING["card"]),
            )
            self.accuracy_summary_cards.append({
                "frame": card,
                "indicator": indicator,
                "value": value,
                "color": color,
            })

        # Метрики калибровки ансамбля: Brier/LogLoss по финальным
        # вероятностям модели, ECE по бинам и средний CLV.
        self.accuracy_metric_cards = []
        for column, (title, badge, color) in enumerate((
            ("Brier Score · модель", "КАЛИБРОВКА", "accent"),
            ("Log Loss · модель", "КАЛИБРОВКА", "accent"),
            ("ECE · модель", "КАЛИБРОВКА", "accent"),
            ("CLV средний", "ЗАКРЫТИЕ", "positive"),
        )):
            card = ctk.CTkFrame(
                self.accuracy_view,
                fg_color=self.theme_colors["card"],
                border_color=self.theme_colors["border"],
                border_width=1,
                corner_radius=RADIUS["card"],
            )
            card.grid(
                row=3, column=column, sticky="ew",
                padx=(0 if column == 0 else 6, 0 if column == 3 else 6),
                pady=(0, 14),
            )
            card.grid_columnconfigure(1, weight=1)
            ctk.CTkLabel(
                card,
                text=badge,
                font=_font(9, "bold"),
                text_color=self.theme_colors["muted"],
                anchor="w",
            ).grid(
                row=0, column=0, sticky="w",
                padx=(SPACING["card"], 0), pady=(SPACING["control"], 3),
            )
            ctk.CTkLabel(
                card,
                text=title,
                font=_font(11),
                text_color=self.theme_colors["muted"],
                anchor="w",
            ).grid(
                row=1, column=0, sticky="w", padx=SPACING["card"],
            )
            value = ctk.CTkLabel(
                card,
                text="—",
                font=_font(20, "bold"),
                text_color=self.theme_colors["text"],
                anchor="w",
            )
            value.grid(
                row=2, column=0, sticky="w",
                padx=SPACING["card"], pady=(1, SPACING["card"]),
            )
            self.accuracy_metric_cards.append({"value": value})

        ctk.CTkLabel(
            self.accuracy_view,
            text=(
                "Сравнение стратегий на тестовом отрезке хронологического "
                "бэктеста (60% train / 20% validation / 20% test, без "
                "перемешивания): только модель, только рынок (девиг) и "
                "ансамбль Logistic Stacking. ROI — flat-ставка по value-отбору."
            ),
            font=_font(12),
            text_color=self.theme_colors["muted"],
            anchor="w",
            wraplength=980,
            justify="left",
        ).grid(
            row=4, column=0, columnspan=2, sticky="ew",
            padx=14, pady=(0, 8),
        )
        self.strategy_table_frame = ctk.CTkFrame(
            self.accuracy_view,
            fg_color=self.theme_colors["table"],
            border_color=self.theme_colors["border"],
            border_width=1,
            corner_radius=RADIUS["card"],
        )
        self.strategy_table_frame.grid(
            row=5, column=0, columnspan=2, sticky="nsew", pady=(0, 8)
        )
        self.strategy_table_frame.grid_columnconfigure(0, weight=1)
        self.strategy_table_frame.grid_rowconfigure(0, weight=1)
        strategy_columns = (
            "strategy", "count", "brier", "log_loss", "ece", "roi",
            "value_bets",
        )
        self.strategy_tree = ttk.Treeview(
            self.strategy_table_frame,
            columns=strategy_columns,
            show="headings",
            style="Sports.Treeview",
            height=3,
        )
        for column, heading, width, anchor in (
            ("strategy", "Стратегия", 220, "w"),
            ("count", "Прогнозов", 100, "center"),
            ("brier", "Brier", 100, "center"),
            ("log_loss", "Log Loss", 110, "center"),
            ("ece", "ECE", 100, "center"),
            ("roi", "ROI, %", 110, "center"),
            ("value_bets", "Value-ставок", 120, "center"),
        ):
            self.strategy_tree.heading(column, text=heading)
            self.strategy_tree.column(
                column, width=width, stretch=False, anchor=anchor
            )
        self.strategy_tree.grid(row=0, column=0, sticky="nsew", padx=1, pady=1)

        self.accuracy_table_frame = ctk.CTkFrame(
            self.accuracy_view,
            fg_color=self.theme_colors["table"],
            border_color=self.theme_colors["border"],
            border_width=1,
            corner_radius=RADIUS["card"],
        )
        self.accuracy_table_frame.grid(
            row=6, column=0, columnspan=2, sticky="nsew", pady=(0, 8)
        )
        self.accuracy_table_frame.grid_columnconfigure(0, weight=1)
        self.accuracy_table_frame.grid_rowconfigure(0, weight=1)
        accuracy_columns = (
            "sport", "settled", "wins", "losses", "pushes",
            "accuracy", "avg_ev", "roi",
        )
        self.accuracy_tree = ttk.Treeview(
            self.accuracy_table_frame,
            columns=accuracy_columns,
            show="headings",
            style="Sports.Treeview",
        )
        for column, heading, width, anchor in (
            ("sport", "Вид спорта", 170, "w"),
            ("settled", "Рассчитано", 110, "center"),
            ("wins", "Прошло", 90, "center"),
            ("losses", "Не прошло", 100, "center"),
            ("pushes", "Возвраты", 100, "center"),
            ("accuracy", "Точность, %", 120, "center"),
            ("avg_ev", "Средний EV, %", 130, "center"),
            ("roi", "ROI, %", 100, "center"),
        ):
            self.accuracy_tree.heading(column, text=heading)
            self.accuracy_tree.column(
                column, width=width, stretch=False, anchor=anchor
            )
        self.accuracy_tree.grid(row=0, column=0, sticky="nsew", padx=1, pady=1)
        self.accuracy_status = ctk.CTkLabel(
            self.accuracy_view,
            text="",
            font=_font(11),
            text_color=self.theme_colors["muted"],
            anchor="w",
            wraplength=980,
            justify="left",
        )
        self.accuracy_status.grid(
            row=7, column=0, columnspan=2, sticky="ew",
            padx=14, pady=(0, 20),
        )

    def _refresh_accuracy_page(self):
        """Load the settled-prediction report and ensemble metrics."""
        try:
            report = get_model_accuracy_report()
            settled_rows = get_settled_prediction_rows(limit=2000)
        except Exception as exc:
            logger.exception("Non-fatal: accuracy report load failed")
            self.accuracy_status.configure(
                text=f"Не удалось загрузить отчёт: {exc}",
                text_color=self.theme_colors["negative"],
            )
            return
        totals = report["totals"]
        rows = report["rows"]
        values = (
            str(totals["settled"]),
            (
                f"{totals['accuracy']:.1f}%"
                if totals["accuracy"] is not None else "—"
            ),
            f"{totals['roi']:+.1f}%" if totals["roi"] is not None else "—",
            "—",
        )
        if rows:
            avg_ev = (
                sum(row["avg_ev"] * row["settled"] for row in rows)
                / totals["settled"]
            )
            values = (*values[:3], f"{avg_ev:+.1f}%")
        for card, value in zip(self.accuracy_summary_cards, values):
            card["value"].configure(text=value)

        self._refresh_ensemble_metrics(settled_rows)

        self.accuracy_tree.delete(*self.accuracy_tree.get_children())
        for row in rows:
            self.accuracy_tree.insert("", "end", values=(
                SPORT_NAMES.get(row["sport"], row["sport"]),
                row["settled"],
                row["wins"],
                row["losses"],
                row["pushes"],
                (
                    f"{row['accuracy']:.1f}"
                    if row["accuracy"] is not None else "—"
                ),
                f"{row['avg_ev']:+.1f}" if row["settled"] else "—",
                f"{row['roi']:+.1f}" if row["roi"] is not None else "—",
            ))
        if not rows:
            self.accuracy_status.configure(
                text=(
                    "Данных пока нет: отчёт наполнится, когда сигналы "
                    "«СТАВИТЬ» начнут рассчитываться по завершённым матчам. "
                    "Запустите «Обновить линию» и дождитесь завершения игр."
                ),
                text_color=self.theme_colors["muted"],
            )
        else:
            backtest_note = getattr(
                self, "_last_backtest_summary", ""
            ) or ""
            self.accuracy_status.configure(
                text=(
                    "Точность считается по завершённым ставкам (победа или "
                    "поражение); возвраты не влияют на неё. ROI — фактическая "
                    "прибыль на единицу ставки, средний EV — ожидание модели "
                    "на момент сохранения сигнала. Метрики калибровки "
                    "считаются по вероятностям, CLV — по ставкам с известной "
                    "закрывающей линией (closing_odds)." + backtest_note
                ),
                text_color=self.theme_colors["muted"],
            )
        self._refresh_strategy_warning()

    def _refresh_ensemble_metrics(self, settled_rows):
        """Brier/LogLoss/ECE модели и рынка, CLV и таблица 3 стратегий."""
        metric_values = ["—", "—", "—", "—"]
        if settled_rows:
            outcomes = [row["outcome"] for row in settled_rows]
            model_probs = [
                row["model_prob"] for row in settled_rows
            ]
            market_probs = [
                (
                    row["market_prob"]
                    if model_evaluator.is_valid_probability(row["market_prob"])
                    else 1.0 / row["odds"]
                )
                for row in settled_rows
            ]
            try:
                metrics = model_evaluator.evaluate_probability_set(
                    model_probs, outcomes
                )
                market_metrics = model_evaluator.evaluate_probability_set(
                    market_probs, outcomes
                )
                clv = model_evaluator.mean_clv(settled_rows)
            except ValueError:
                metrics = market_metrics = None
            if metrics is not None:
                metric_values = [
                    f"{metrics['brier']:.4f}",
                    f"{metrics['log_loss']:.4f}",
                    f"{metrics['ece']:.4f}",
                    f"{clv:+.2%}" if clv is not None else "—",
                ]
                market_note = (
                    f" Рынок (девиг): Brier {market_metrics['brier']:.4f}, "
                    f"Log Loss {market_metrics['log_loss']:.4f}."
                )
            else:
                market_note = ""
        else:
            market_note = ""
        for card, value in zip(self.accuracy_metric_cards, metric_values):
            card["value"].configure(text=value)

        self.strategy_tree.delete(*self.strategy_tree.get_children())
        strategy_names = {
            "model": "Только модель",
            "market": "Только рынок (девиг)",
            "ensemble": "Ансамбль (Logistic Stacking)",
        }
        backtest = None
        if settled_rows:
            try:
                backtest = backtesting.run_backtest(settled_rows)
            except Exception:
                logger.exception("Non-fatal: backtest failed")
        if backtest is None:
            return
        for key, name in strategy_names.items():
            stats = backtest["strategies"].get(key, {"count": 0})
            if stats.get("count"):
                self.strategy_tree.insert("", "end", values=(
                    name,
                    stats["count"],
                    f"{stats['brier']:.4f}",
                    f"{stats['log_loss']:.4f}",
                    f"{stats['ece']:.4f}",
                    (
                        f"{stats['roi']:+.1f}"
                        if stats.get("roi") is not None else "—"
                    ),
                    stats.get("value_bets", 0),
                ))
            else:
                self.strategy_tree.insert("", "end", values=(
                    name, 0, "—", "—", "—", "—", 0,
                ))
        self._last_backtest_summary = (
            f" Бэктест: train {backtest['train_size']} / validation "
            f"{backtest['validation_size']} / test {backtest['test_size']} "
            f"прогнозов.{market_note}"
        )

    def _market_calibration_sample_sizes(self):
        """Settled sample per (sport, market_type) for the preset warning."""
        sizes = {}
        try:
            settled_rows = get_settled_prediction_rows(limit=2000)
        except Exception:
            logger.exception("Non-fatal: calibration sample load failed")
            return sizes
        for row in settled_rows:
            key = (row["sport"], row["market_type"])
            sizes[key] = sizes.get(key, 0) + 1
        return sizes

    def _refresh_strategy_warning(self):
        """Warn on the aggressive preset when calibration data is thin."""
        if (
            not hasattr(self, "strategy_warning_label")
            or self.strategy_warning_label is None
        ):
            return
        if self.settings["strategy_mode"] != "aggressive":
            self.strategy_warning_label.configure(text="")
            return
        sizes = self._market_calibration_sample_sizes()
        insufficient = [
            key for key, count in sizes.items()
            if count < calibration.MIN_TRAINING_SAMPLE
        ]
        if len(sizes) < 1 or len(insufficient) == len(sizes):
            self.strategy_warning_label.configure(
                text=(
                    "⚠️ Агрессивный режим: выборка завершённых прогнозов "
                    f"меньше порога калибровки ({calibration.MIN_TRAINING_SAMPLE} "
                    "по рынку) — ансамбль работает в fallback-режиме "
                    "(0.25 модель / 0.75 рынок), EV-оценки менее надёжны."
                ),
                text_color=self.theme_colors["warning"],
            )
        elif insufficient:
            detail = ", ".join(
                f"{SPORT_NAMES.get(sport, sport)}/{market_type}"
                for sport, market_type in insufficient
            )
            self.strategy_warning_label.configure(
                text=(
                    f"⚠️ Агрессивный режим: по рынкам ({detail}) выборка "
                    f"меньше порога калибровки "
                    f"({calibration.MIN_TRAINING_SAMPLE}) — вес смещён к рынку."
                ),
                text_color=self.theme_colors["warning"],
            )
        else:
            self.strategy_warning_label.configure(text="")

    def _on_settings_theme_changed(self, label):
        theme = THEME_MODE_BY_LABEL[label]
        self._apply_theme(theme)
        self._persist_theme(theme)

    def _open_support_page(self):
        """Открывает страницу поддержки (Boosty); сбой не мешает работе."""
        try:
            webbrowser.open(config.SUPPORT_URL)
        except Exception:
            logging.getLogger(__name__).debug(
                "Не удалось открыть страницу поддержки", exc_info=True
            )

    def _on_sidebar_theme_changed(self, label):
        theme = THEME_MODE_BY_LABEL[label]
        self._apply_theme(theme)
        self._persist_theme(theme)

    def _persist_theme(self, theme):
        try:
            self.settings = save_user_settings({
                **self.settings,
                "theme": theme,
                "favorite_matches": [
                    list(key) for key in sorted(self.favorites)
                ],
            })
        except (RuntimeError, ValueError) as exc:
            logger.exception("Could not persist theme setting")
            if hasattr(self, "settings_status"):
                self.settings_status.configure(
                    text=f"Не удалось сохранить тему: {exc}",
                    text_color=self.theme_colors["negative"],
                )

    def _on_strategy_changed(self, label):
        mode = STRATEGY_MODE_BY_LABEL[label]
        self.strategy_description.configure(
            text=STRATEGY_DESCRIPTIONS[mode]
        )
        self._refresh_strategy_warning()

    def _apply_theme(self, theme):
        self.active_theme = theme
        self.theme_colors = THEME_COLORS
        colors = self.theme_colors
        ttk_colors = {
            name: _theme_color(name, theme)
            for name in (
                "table",
                "table_header",
                "text",
                "hover",
                "selected",
                "positive",
                "negative",
                "unpriced",
                "accent",
            )
        }
        ctk.set_appearance_mode(theme)
        # Плавный переход фона окна и сайдбара (160 мс, ease-out)
        # вместо мгновенной перекраски.
        ui_animations.tween_color(
            self, self, "fg_color", colors["main"][0 if theme == "light" else 1]
        )
        ui_animations.tween_color(
            self, self.sidebar, "fg_color",
            colors["sidebar"][0 if theme == "light" else 1],
        )
        self.all_matches_button.configure(
            hover_color=colors["hover"],
            text_color=colors["text"],
        )
        self.favorites_button.configure(
            fg_color=colors["selected"]
            if self.show_favorites and self.current_page == "matches"
            else "transparent",
            hover_color=colors["hover"],
            text_color=colors["text"],
        )
        self.sidebar_footer.configure(
            fg_color=colors["sidebar"],
            border_color=colors["border"],
        )
        self.sidebar_theme_switch.configure(
            selected_color=colors["accent"],
            selected_hover_color=colors["accent"],
            unselected_color=colors["table_header"],
            unselected_hover_color=colors["hover"],
            text_color=colors["text"],
        )
        self.sidebar_theme_switch.set(THEME_LABELS[theme])
        if hasattr(self, "theme_selector"):
            self.theme_selector.set(THEME_LABELS[theme])
        for control in (
            self.market_selector,
            self.theme_selector,
            self.strategy_selector,
        ):
            control.configure(
                selected_color=colors["accent"],
                selected_hover_color=_theme_color("accent_hover", theme),
                unselected_color=colors["table_header"],
                unselected_hover_color=colors["hover"],
                text_color=colors["text"],
            )
        self.only_top_one_checkbox.configure(
            fg_color=colors["accent"],
            hover_color=_theme_color("accent_hover", theme),
        )
        self.only_bets_checkbox.configure(
            fg_color=colors["accent"],
            hover_color=_theme_color("accent_hover", theme),
        )
        self.auto_refresh_switch.configure(
            progress_color=colors["accent"],
            button_hover_color=colors["hover"],
        )
        self.settings_deposit_entry.configure(
            fg_color=colors["table"],
            border_color=colors["border"],
            text_color=colors["text"],
        )
        self.min_odds_entry.configure(
            fg_color=colors["table"],
            border_color=colors["border"],
            text_color=colors["text"],
        )
        self.settings_button.configure(
            hover_color=colors["hover"],
            text_color=colors["text"],
        )
        self.sidebar_scroll.configure(
            scrollbar_button_color=colors["muted"]
        )
        self.main_panel.configure(fg_color=colors["main"])
        self.toolbar.configure(
            fg_color=colors["toolbar"],
            border_color=colors["border"],
        )
        self.tree_frame.configure(
            fg_color=colors["table"],
            border_color=colors["border"],
        )
        self.btn_refresh.configure(
            fg_color=colors["accent"],
            hover_color=_theme_color("accent_hover", theme),
        )
        self.save_settings_button.configure(
            fg_color=colors["accent"],
            hover_color=_theme_color("accent_hover", theme),
        )
        self.settings_back_button.configure(
            fg_color=colors["accent"],
            hover_color=_theme_color("accent_hover", theme),
        )
        self.accuracy_back_button.configure(
            fg_color=colors["accent"],
            hover_color=_theme_color("accent_hover", theme),
        )
        self.journal_back_button.configure(
            fg_color=colors["accent"],
            hover_color=_theme_color("accent_hover", theme),
        )
        self.journal_sport_selector.configure(
            selected_color=colors["accent"],
            selected_hover_color=_theme_color("accent_hover", theme),
            unselected_color=colors["table_header"],
            unselected_hover_color=colors["hover"],
            text_color=colors["text"],
        )
        self.journal_period_selector.configure(
            selected_color=colors["accent"],
            selected_hover_color=_theme_color("accent_hover", theme),
            unselected_color=colors["table_header"],
            unselected_hover_color=colors["hover"],
            text_color=colors["text"],
        )
        self.journal_status_selector.configure(
            fg_color=colors["table_header"],
            button_color=colors["table_header"],
            button_hover_color=colors["hover"],
            text_color=colors["text"],
        )
        self.journal_title_label.configure(text_color=colors["text"])
        self.journal_status.configure(text_color=colors["muted"])
        self.journal_table_frame.configure(
            fg_color=colors["table"],
            border_color=colors["border"],
        )
        self.journal_tree.tag_configure(
            "row_won", foreground=_theme_color("positive", theme)
        )
        self.journal_tree.tag_configure(
            "row_lost", foreground=_theme_color("negative", theme)
        )
        self.performance_title_label.configure(text_color=colors["text"])
        self.performance_status.configure(text_color=colors["muted"])
        for card in self.performance_metric_cards:
            card["frame"].configure(
                fg_color=colors["card"],
                border_color=colors["border"],
            )
            for value in card["labels"].values():
                value.configure(text_color=colors["text"])
        self.performance_chart_card.configure(
            fg_color=colors["card"],
            border_color=colors["border"],
        )
        self.performance_chart.configure(
            bg=_theme_color("table", theme)
        )
        if getattr(self, "_performance_period_metrics", None):
            self._draw_performance_chart(
                self._performance_period_metrics[-1][1]["equity"]
            )
        self.accuracy_title_label.configure(text_color=colors["text"])
        self.accuracy_status.configure(text_color=colors["muted"])
        self.accuracy_table_frame.configure(
            fg_color=colors["table"],
            border_color=colors["border"],
        )
        for card in self.accuracy_summary_cards:
            card["frame"].configure(
                fg_color=colors["card"],
                border_color=colors["border"],
            )
            card["indicator"].configure(text_color=colors[card["color"]])
            card["value"].configure(text_color=colors["text"])
        for checkbox in getattr(self, "league_checkboxes", {}).values():
            checkbox.configure(
                fg_color=colors["accent"],
                hover_color=_theme_color("accent_hover", theme),
            )
        self.status_label.configure(text_color=colors["muted"])
        if hasattr(self, "source_health_label"):
            self.source_health_label.configure(text_color=colors["muted"])
            self._render_source_health()
        if hasattr(self, "empty_state_label"):
            self.empty_state_label.configure(text_color=colors["muted"])
        if hasattr(self, "search_entry"):
            self.search_entry.configure(
                fg_color=colors["table"],
                border_color=colors["border"],
                text_color=colors["text"],
            )
            self.search_reset_button.configure(
                fg_color=colors["table_header"],
                hover_color=colors["hover"],
                text_color=colors["muted"],
            )

        self.sidebar_collapse_button.configure(
            fg_color="transparent",
            hover_color=colors["hover"],
            text_color=colors["muted"],
        )
        self.sidebar_rail.configure(fg_color="transparent")
        for key, button in self.rail_buttons.items():
            button.configure(
                fg_color="transparent",
                hover_color=colors["hover"],
                text_color=colors["text"],
            )
        # State-dependent colors (active highlight) come from _render_sidebar.
        if hasattr(self, "_sidebar_sections") and self._sidebar_sections:
            for widgets in self._sidebar_sections.values():
                widgets["header_button"].configure(
                    fg_color="transparent",
                    hover_color=colors["hover"],
                    text_color=colors["text"],
                )
                widgets["arrow_label"].configure(text_color=colors["muted"])
                widgets["count_label"].configure(
                    fg_color=colors["table_header"],
                    text_color=colors["muted"],
                )
                for row_widgets in widgets["rows"].values():
                    row_widgets["league_button"].configure(
                        fg_color="transparent",
                        hover_color=colors["hover"],
                        text_color=colors["text"],
                    )
                    row_widgets["count_label"].configure(
                        text_color=colors["muted"]
                    )
        self._render_sidebar()

        style = ttk.Style(self)
        style.configure(
            "Sports.Treeview",
            background=ttk_colors["table"],
            fieldbackground=ttk_colors["table"],
            foreground=ttk_colors["text"],
            rowheight=tree_row_height(self),
            font=_ttk_font(TREE_FONT_SIZE),
        )
        style.configure(
            "Sports.Treeview.Heading",
            background=ttk_colors["table_header"],
            foreground=ttk_colors["text"],
            font=_ttk_font(TREE_HEADING_FONT_SIZE, "bold"),
        )
        style.map(
            "Sports.Treeview",
            background=[("selected", ttk_colors["selected"])],
            foreground=[("selected", ttk_colors["text"])],
        )
        self.tree.tag_configure("positive", foreground=ttk_colors["positive"])
        self.tree.tag_configure("negative", foreground=ttk_colors["negative"])
        self.tree.tag_configure("unpriced", foreground=ttk_colors["unpriced"])
        self.tree.tag_configure("model", foreground=ttk_colors["accent"])
        self.tree.tag_configure(
            "row_hover", background=ttk_colors["hover"]
        )

        for frame in self.settings_card_frames:
            frame.configure(
                fg_color=colors["card"], border_color=colors["border"]
            )
        for card in self.kpi_cards:
            card["frame"].configure(
                fg_color=colors["card"], border_color=colors["border"]
            )
            card["value"].configure(text_color=colors["text"])
            card["indicator"].configure(
                text_color=_theme_color(card["color"], theme)
            )
        if hasattr(self, "strategy_description"):
            self.strategy_description.configure(text_color=colors["muted"])
            self.settings_status.configure(text_color=colors["muted"])
        for widgets in self.open_event_card_widgets.values():
            window = widgets["window"]
            if not window.winfo_exists():
                continue
            window.configure(fg_color=colors["main"])
            widgets["analysis_frame"].configure(
                fg_color=colors["table"],
                border_color=colors["border"],
            )
            widgets["analysis_heading"].configure(text_color=colors["text"])
            widgets["analysis_label"].configure(text_color=colors["text"])
            widgets["apply_history_theme"]()
            widgets["missing_event_label"].configure(
                text_color=colors["negative"]
            )
            widgets["favorite_button"].configure(
                fg_color=colors["toolbar"],
                hover_color=colors["hover"],
            )
            widgets["deposit_frame"].configure(
                fg_color=colors["toolbar"],
                border_color=colors["border"],
            )
            widgets["deposit_entry"].configure(
                fg_color=colors["table"],
                border_color=colors["border"],
                text_color=colors["text"],
            )
            widgets["advice_frame"].configure(
                fg_color=colors["table"], border_color=colors["border"]
            )
            widgets["apply_advice_theme"]()
            apply_market_theme = widgets.get("apply_market_theme")
            if callable(apply_market_theme):
                apply_market_theme()
            apply_scroll_theme = widgets.get("apply_scroll_theme")
            if callable(apply_scroll_theme):
                apply_scroll_theme()
            widgets["market_frame"].configure(
                fg_color=colors["table"],
                border_color=colors["border"],
            )
            widgets["empty_markets_label"].configure(text_color=colors["muted"])
            for label in widgets["muted_labels"]:
                label.configure(text_color=colors["muted"])

        self._render_sidebar()

    def _show_settings(self):
        self.current_page = "settings"
        self.matches_view.grid_remove()
        self.accuracy_view.grid_remove()
        self.journal_view.grid_remove()
        self.performance_view.grid_remove()
        self.settings_view.grid()
        self._render_sidebar()

    def _show_matches(self):
        self.current_page = "matches"
        self.settings_view.grid_remove()
        self.accuracy_view.grid_remove()
        self.journal_view.grid_remove()
        self.performance_view.grid_remove()
        self.matches_view.grid()
        self._render_sidebar()

    def _show_accuracy(self):
        self.current_page = "accuracy"
        self.matches_view.grid_remove()
        self.settings_view.grid_remove()
        self.journal_view.grid_remove()
        self.performance_view.grid_remove()
        self.accuracy_view.grid()
        self._render_sidebar()
        self._refresh_accuracy_page()

    def _show_journal(self):
        self.current_page = "journal"
        self.matches_view.grid_remove()
        self.settings_view.grid_remove()
        self.accuracy_view.grid_remove()
        self.performance_view.grid_remove()
        self.journal_view.grid()
        self._render_sidebar()
        self._refresh_journal_page()

    def _show_performance(self):
        self.current_page = "performance"
        self.matches_view.grid_remove()
        self.settings_view.grid_remove()
        self.accuracy_view.grid_remove()
        self.journal_view.grid_remove()
        self.performance_view.grid()
        self._render_sidebar()
        self._refresh_performance_page()

    def _save_settings(self):
        try:
            deposit = float(
                self.settings_deposit_entry.get().strip().replace(",", ".")
            )
            min_odds = float(
                self.min_odds_entry.get().strip().replace(",", ".")
            )
            if not math.isfinite(deposit):
                raise ValueError("Депозит должен быть конечным числом.")
            if not math.isfinite(min_odds):
                raise ValueError("Минимальный коэффициент должен быть конечным числом.")
            values = {
                "deposit": deposit,
                "strategy_mode": STRATEGY_MODE_BY_LABEL[
                    self.strategy_selector.get()
                ],
                "min_odds": min_odds,
                "auto_refresh_on_start": self.auto_refresh_var.get(),
                "theme": THEME_MODE_BY_LABEL[self.theme_selector.get()],
                "favorite_matches": [
                    list(key) for key in sorted(self.favorites)
                ],
            }
            enabled_leagues = [
                code for code, checkbox in self.league_checkboxes.items()
                if checkbox.get()
            ]
            if not enabled_leagues:
                raise ValueError("Выберите хотя бы одну лигу для обновления.")
            if set(enabled_leagues) == set(ESPN_LEAGUES):
                # All leagues on: keep the setting open so new leagues
                # added later are collected without editing the file.
                values["enabled_leagues"] = None
            else:
                values["enabled_leagues"] = enabled_leagues
            self.settings = save_user_settings(values)
        except (ValueError, KeyError, RuntimeError) as exc:
            self.settings_status.configure(
                text=f"Не удалось сохранить: {exc}",
                text_color=self.theme_colors["negative"],
            )
            return

        self._apply_theme(self.settings["theme"])
        self._recalculate_cached_predictions()
        for widgets in self.open_event_card_widgets.values():
            widgets["deposit_var"].set(str(self.settings["deposit"]))
            widgets["refresh"]()
        self._render_rows()
        self.settings_status.configure(
            text="Настройки сохранены. Прогнозы пересчитаны.",
            text_color=self.theme_colors["positive"],
        )

    def _recalculate_cached_predictions(self):
        for card in self.event_cards.values():
            for market in card["markets"]:
                if market.get("model_prob") is None or market.get("odds") is None:
                    continue
                market["verdict"], market["ev"] = get_verdict(
                    market["model_prob"],
                    market["odds"],
                    market.get("push_prob", 0.0),
                    strategy_mode=self.settings["strategy_mode"],
                )
                market["status_tag"] = verdict_status_tag(
                    market["verdict"], market.get("odds")
                )

        refreshed_rows = []
        for row in self.display_rows:
            card = self.event_cards.get(row.event_key)
            if card is None:
                refreshed_rows.append(row)
                continue
            market_index = row.market_index
            if market_index >= len(card["markets"]):
                refreshed_rows.append(row)
                continue
            market = card["markets"][market_index]
            if market.get("model_prob") is None or market.get("odds") is None:
                refreshed_rows.append(row)
                continue
            refreshed_rows.append(refresh_display_row(row, market))
        self.display_rows = refreshed_rows

    def _render_sidebar(self):
        if self.sidebar_collapsed:
            # Re-assert the collapsed layout only when it has drifted
            # (first paint or a mode switch): _apply_sidebar_mode runs
            # ~15 Tk configure calls, and _render_sidebar fires on every
            # data refresh, favorites toggle and league selection.
            if not self.sidebar_rail.winfo_ismapped():
                self._apply_sidebar_mode()
            self._render_sidebar_rail()
            return
        # One pass over matches instead of a full scan per league row.
        league_counts = {}
        for match in self.matches:
            name = match.get("league_name")
            league_counts[name] = league_counts.get(name, 0) + 1

        def league_count(name):
            return league_counts.get(name, 0)

        self.all_matches_button.configure(
            text=f"Все матчи  ·  {len(self.matches)}",
            fg_color=(
                self.theme_colors["selected"]
                if (
                    self.selected_league is None
                    and not self.show_favorites
                    and self.current_page == "matches"
                )
                else self.theme_colors["card"]
            ),
        )
        self.favorites_button.configure(
            text=f"★ Избранное  ·  {len(self.favorites)}",
            fg_color=(
                self.theme_colors["selected"]
                if self.show_favorites and self.current_page == "matches"
                else "transparent"
            ),
        )
        self.settings_button.configure(
            fg_color=(
                self.theme_colors["selected"]
                if self.current_page == "settings"
                else "transparent"
            ),
            hover_color=self.theme_colors["hover"],
            text_color=self.theme_colors["text"],
        )
        self.journal_button.configure(
            fg_color=(
                self.theme_colors["selected"]
                if self.current_page == "journal"
                else "transparent"
            ),
            hover_color=self.theme_colors["hover"],
            text_color=self.theme_colors["text"],
        )
        self.performance_button.configure(
            fg_color=(
                self.theme_colors["selected"]
                if self.current_page == "performance"
                else "transparent"
            ),
            hover_color=self.theme_colors["hover"],
            text_color=self.theme_colors["text"],
        )
        self.accuracy_button.configure(
            fg_color=(
                self.theme_colors["selected"]
                if self.current_page == "accuracy"
                else "transparent"
            ),
            hover_color=self.theme_colors["hover"],
            text_color=self.theme_colors["text"],
        )

        if not self._sidebar_sections:
            for _sport, title, leagues in NAVIGATION_SECTIONS:
                self._add_sidebar_section(_sport, title, leagues)

        for title, widgets in self._sidebar_sections.items():
            self.section_expanded.setdefault(title, True)
            is_expanded = self.section_expanded[title]
            count = sum(
                league_count(name) for _, name in widgets["leagues"]
            )
            widgets["header_button"].configure(
                text=(
                    f"{widgets['icon']}  {title}"
                ),
                hover_color=self.theme_colors["hover"],
                text_color=self.theme_colors["text"],
            )
            widgets["arrow_label"].configure(
                text=("^" if is_expanded else "v"),
                text_color=self.theme_colors["muted"],
            )
            widgets["count_label"].configure(
                text=str(count),
                fg_color=self.theme_colors["table_header"],
                text_color=self.theme_colors["muted"],
            )
            if not widgets.get("animating"):
                if is_expanded:
                    if not widgets["content"].winfo_manager():
                        widgets["content"].pack(
                            fill="x", padx=(10, 0), pady=(2, 0)
                        )
                else:
                    widgets["content"].pack_forget()

            for league_name, row_widgets in widgets["rows"].items():
                if not row_widgets["row"].winfo_manager():
                    row_widgets["row"].pack(fill="x", pady=1)
                row_widgets["league_button"].configure(
                    fg_color=(
                        self.theme_colors["selected"]
                        if (
                            self.selected_league == league_name
                            and not self.show_favorites
                            and self.current_page == "matches"
                        )
                        else "transparent"
                    ),
                    hover_color=self.theme_colors["hover"],
                    text_color=self.theme_colors["text"],
                )
                row_widgets["count_label"].configure(
                    text=str(league_count(league_name)),
                    text_color=self.theme_colors["muted"],
                )

    def _add_sidebar_section(self, sport, title, leagues):
        section = ctk.CTkFrame(
            self.sidebar_scroll,
            fg_color=self.theme_colors["card"],
            border_color=self.theme_colors["border"],
            border_width=1,
            corner_radius=RADIUS["card"],
        )
        section.pack(fill="x", pady=(8, 2))

        header = ctk.CTkFrame(section, fg_color="transparent")
        header.pack(fill="x", padx=6, pady=4)
        header_button = ctk.CTkButton(
            header,
            text=f"{SPORT_ICONS.get(sport, '')}  {title}".strip(),
            anchor="w",
            height=32,
            corner_radius=RADIUS["compact"],
            font=_font(11, "bold"),
            fg_color="transparent",
            hover_color=self.theme_colors["hover"],
            text_color=self.theme_colors["text"],
            command=lambda name=title: self._toggle_section(name),
        )
        header_button.pack(side="left", fill="x", expand=True)
        arrow_label = ctk.CTkLabel(
            header,
            text="^",
            width=18,
            font=_font(11, "bold"),
            text_color=self.theme_colors["muted"],
        )
        arrow_label.pack(side="right", padx=(0, 6))
        header_count_label = ctk.CTkLabel(
            header,
            text="0",
            font=_font(10, "bold"),
            text_color=self.theme_colors["muted"],
            fg_color=self.theme_colors["table_header"],
            corner_radius=RADIUS["compact"],
            width=30,
        )
        header_count_label.pack(side="right")

        content = ctk.CTkFrame(section, fg_color="transparent")
        row_widgets_by_league = {}
        for label, league_name in leagues:
            row = ctk.CTkFrame(content, fg_color="transparent")
            league_button = ctk.CTkButton(
                row,
                text=label,
                anchor="w",
                height=32,
                corner_radius=RADIUS["compact"],
                font=_font(11),
                fg_color="transparent",
                hover_color=self.theme_colors["hover"],
                text_color=self.theme_colors["text"],
                command=lambda name=league_name: self._select_league(name),
            )
            league_button.pack(side="left", fill="x", expand=True)
            row_count_label = ctk.CTkLabel(
                row,
                text="0",
                font=_font(10),
                text_color=self.theme_colors["muted"],
                width=28,
            )
            row_count_label.pack(side="right", padx=(2, 4))
            row_widgets_by_league[league_name] = {
                "row": row,
                "league_button": league_button,
                "count_label": row_count_label,
            }

        self._sidebar_sections[title] = {
            "sport": sport,
            "icon": SPORT_ICONS.get(sport, ""),
            "leagues": list(leagues),
            "header_button": header_button,
            "arrow_label": arrow_label,
            "count_label": header_count_label,
            "content": content,
            "rows": row_widgets_by_league,
            "animating": False,
            "anim_after": None,
        }

    def _toggle_section(self, title):
        self.section_expanded[title] = not self.section_expanded.get(title, True)
        widgets = self._sidebar_sections.get(title)
        if widgets is not None:
            if self.section_expanded[title]:
                self.collapsed_sports.discard(title)
            else:
                self.collapsed_sports.add(title)
            self._persist_sidebar_state()
            self._animate_section(widgets, self.section_expanded[title])
            self._render_sidebar()

    def _animate_section(self, widgets, expand):
        """Smoothly reveal or hide a sport section's league list."""
        content = widgets["content"]
        if widgets.get("anim_after") is not None:
            self.after_cancel(widgets["anim_after"])
            widgets["anim_after"] = None

        if expand:
            if not content.winfo_manager():
                content.pack(fill="x", padx=(10, 0), pady=(2, 0))
            content.update_idletasks()
            target_height = content.winfo_reqheight()
            if target_height <= 1:
                content.pack_propagate(True)
                widgets["animating"] = False
                return
            content.pack_propagate(False)
            content.configure(height=1)
            start_height = 1
        else:
            start_height = content.winfo_height()
            if start_height <= 1:
                content.pack_forget()
                content.pack_propagate(True)
                return
            content.pack_propagate(False)
            target_height = 1

        widgets["animating"] = True
        step = max(10, abs(target_height - start_height) // 8)
        current = start_height

        def tick():
            nonlocal current
            current += step if expand else -step
            done = (
                current >= target_height
                if expand
                else current <= target_height
            )
            if done:
                content.configure(height=target_height)
                if expand:
                    content.pack_propagate(True)
                else:
                    content.pack_forget()
                    content.pack_propagate(True)
                widgets["animating"] = False
                widgets["anim_after"] = None
                return
            content.configure(height=max(1, current))
            widgets["anim_after"] = self.after(12, tick)

        tick()

    def _render_sidebar_rail(self):
        colors = self.theme_colors
        active = colors["selected"]
        idle = "transparent"

        def paint(key, is_active):
            self.rail_buttons[key].configure(
                fg_color=active if is_active else idle,
                text_color=colors["text"],
            )

        paint(
            "all",
            self.selected_league is None
            and self.selected_sport is None
            and not self.show_favorites
            and self.current_page == "matches",
        )
        paint("favorites", self.show_favorites and self.current_page == "matches")
        for sport, _title, _leagues in NAVIGATION_SECTIONS:
            paint(
                f"sport:{sport}",
                self.selected_sport == sport
                and not self.show_favorites
                and self.current_page == "matches",
            )
        paint("settings", self.current_page == "settings")
        paint("accuracy", self.current_page == "accuracy")

    def _select_all_leagues(self):
        self.selected_league = None
        self.selected_sport = None
        self.show_favorites = False
        self._show_matches()
        self._render_sidebar()
        self._render_rows()

    def _select_favorites(self):
        self.selected_league = None
        self.selected_sport = None
        self.show_favorites = True
        self._show_matches()
        self._render_sidebar()
        self._render_rows()

    def _select_league(self, league_name):
        self.selected_league = league_name
        self.selected_sport = None
        self.show_favorites = False
        self._show_matches()
        self._render_sidebar()
        self._render_rows()

    def _persist_favorites(self):
        values = {
            **self.settings,
            "favorite_matches": [
                list(key) for key in sorted(self.favorites)
            ],
        }
        self.settings = save_user_settings(values)

    def _toggle_favorite_match(self, match):
        key = favorite_match_key(
            match["sport"],
            match["match_date"],
            match["home_team"],
            match["away_team"],
        )
        was_favorite = key in self.favorites
        if was_favorite:
            self.favorites.remove(key)
        else:
            self.favorites.add(key)
        try:
            self._persist_favorites()
        except (RuntimeError, ValueError) as exc:
            if was_favorite:
                self.favorites.add(key)
            else:
                self.favorites.remove(key)
            self.status_label.configure(
                text=f"Не удалось сохранить избранное: {exc}"
            )
            return False

        self._render_sidebar()
        self._render_rows()
        for view in self.event_card_views.values():
            view.update_favorite_button()
        return True

    def _reconcile_favorites(self, matches):
        scheduled_keys = {
            favorite_match_key(
                match["sport"],
                match["match_date"],
                match["home_team"],
                match["away_team"],
            )
            for match in matches
        }
        now = datetime.now(timezone.utc)
        stale = set()
        for key in self.favorites - scheduled_keys:
            # Favorites come from user_settings.json, which may hold a
            # date written by an older version or edited by hand: a
            # broken or timezone-naive value must never crash the load.
            try:
                match_date = datetime.fromisoformat(key[1])
            except (TypeError, ValueError, IndexError):
                stale.add(key)
                continue
            if match_date.tzinfo is None:
                match_date = match_date.replace(tzinfo=timezone.utc)
            if match_date <= now:
                stale.add(key)
        if not stale:
            return None
        previous = self.favorites.copy()
        self.favorites.difference_update(stale)
        try:
            self._persist_favorites()
        except (RuntimeError, ValueError) as exc:
            self.favorites = previous
            return f"Избранное не обновлено: {exc}"
        return None

    def _show_match_context_menu(self, event):
        item = self.tree.identify_row(event.y)
        if not item:
            return "break"
        event_key = self.tree_item_to_event.get(item)
        card = self.event_cards.get(event_key)
        if card is None:
            return "break"
        key = favorite_match_key(
            card["sport"],
            card["match_date"],
            card["home_team"],
            card["away_team"],
        )
        menu = getattr(self, "match_context_menu", None)
        if menu is None:
            menu = Menu(self, tearoff=0)
            self.match_context_menu = menu
        else:
            menu.delete(0, "end")
        menu.add_command(
            label=(
                "Убрать из избранного"
                if key in self.favorites else "Добавить в избранное"
            ),
            command=lambda match=card: self._toggle_favorite_match(match),
        )
        menu.tk_popup(event.x_root, event.y_root)
        return "break"

    def _render_source_health(self):
        """Status line: the last success/failure moment of each source."""
        label = self.__dict__.get("source_health_label")
        if label is None:
            return
        parts = []
        for name, source in source_health.SOURCE_TITLES:
            event = source_health.snapshot().get(source)
            if event is None:
                parts.append(f"{name}: —")
                continue
            state = "ок" if event["ok"] else "ошибка"
            text = f"{name}: {state}"
            status = event.get("http_status")
            if status is not None and status != 200:
                text += f" (HTTP {status})"
            note = event.get("note")
            if note:
                text += f" — {note}"
            parts.append(text)
        label.configure(text="Источники:  " + "  ·  ".join(parts))

    def _show_source_health_details(self, _event=None):
        """Окно диагностики источников по клику на строку статуса."""
        events = source_health.snapshot()
        window = tk.Toplevel(self)
        window.title("Состояние источников данных")
        window.geometry("+%d+%d" % (
            self.winfo_rootx() + 80, self.winfo_rooty() + 80,
        ))
        tree = ttk.Treeview(
            window,
            columns=(
                "source", "status", "http", "success", "attempt",
                "events", "matches", "lines", "note",
            ),
            show="headings",
            style="Sports.Treeview",
        )
        for column, heading, width in (
            ("source", "Источник", 140),
            ("status", "Статус", 80),
            ("http", "HTTP", 55),
            ("success", "Посл. успех", 130),
            ("attempt", "Посл. попытка", 130),
            ("events", "Событий", 70),
            ("matches", "Матчей", 70),
            ("lines", "Линий", 70),
            ("note", "Примечание", 280),
        ):
            tree.heading(column, text=heading)
            tree.column(column, width=width, anchor="w")
        tree.pack(fill="both", expand=True, padx=8, pady=8)
        for name, source in source_health.SOURCE_TITLES:
            event = events.get(source)
            if event is None:
                tree.insert("", "end", values=(name, "—", *[""] * 7))
                continue
            tree.insert("", "end", values=(
                name,
                "Доступен" if event["ok"] else "Ошибка",
                event.get("http_status") if event.get("http_status")
                is not None else "—",
                (
                    format_local_datetime(event["last_success"])
                    if event.get("last_success") else "—"
                ),
                (
                    format_local_datetime(event["last_attempt"])
                    if event.get("last_attempt") else "—"
                ),
                event.get("events_fetched") or 0,
                event.get("matches_saved") or 0,
                event.get("lines_fetched") or 0,
                event.get("note") or "",
            ))
        window.transient(self)
        window.grab_set()

    def _empty_state_hint(self, rows):
        """Explain an empty table instead of showing a bare screen."""
        if rows:
            return None
        selected_sport = self.__dict__.get("selected_sport")
        espn_event = source_health.snapshot().get(source_health.ESPN)
        if espn_event is not None and not espn_event["ok"]:
            return (
                "ESPN недоступен — показаны сохранённые данные из базы. "
                "Попробуйте обновиться позже."
            )
        if selected_sport == "tennis" and not any(
            getattr(row, "sport", None) == "tennis" for row in rows
        ):
            return (
                "🎾 Теннис: в туре ATP/WTA межсезонье или нет активных сеток — "
                "матчи появятся ближе к старту турниров."
            )
        return "Нет матчей по выбранным фильтрам. Попробуйте обновить линию."

    def _update_empty_state(self, rows):
        label = self.__dict__.get("empty_state_label")
        if label is None:
            return
        hint = self._empty_state_hint(rows)
        if hint is None:
            label.place_forget()
        else:
            label.configure(text=hint)
            label.place(relx=0.5, rely=0.5, anchor="center")

    @staticmethod
    def _format_cooldown(remaining_seconds):
        remaining = max(0, int(remaining_seconds))
        return f"{remaining // 60}:{remaining % 60:02d}"

    def _apply_refresh_cooldown(self):
        """Keep the refresh button disabled until the cooldown ends."""
        remaining = (
            self.__dict__.get("_refresh_ready_at", 0.0) - time.monotonic()
        )
        if remaining <= 0:
            if self.__dict__.get("_load_active", False):
                # The cooldown is shorter than a full refresh; the worker
                # is still running, and the poll loop re-applies the
                # cooldown state when it delivers the final result.
                return
            self._refresh_button_ready = True
            self.btn_refresh.configure(state="normal", text="↻ Обновить")
            return
        self._refresh_button_ready = False
        self.btn_refresh.configure(
            state="disabled",
            text=f"Обновить ({self._format_cooldown(remaining)})",
        )
        self.after(1000, self._tick_refresh_cooldown)

    def _tick_refresh_cooldown(self):
        if self.__dict__.get("_closing", False):
            return
        try:
            self._apply_refresh_cooldown()
        except Exception:
            # A dead tick chain must never leave the button stuck on
            # "Обновить (0:00)"; restore it and let the polling loop's
            # safety net keep it correct.
            logger.exception("Refresh cooldown tick failed")
            self._refresh_button_ready = False
            self._ensure_refresh_button_ready()

    def _ensure_refresh_button_ready(self):
        """Safety net: re-enable the button once its cooldown has expired."""
        if self.__dict__.get("_load_active", False):
            return
        if time.monotonic() < self.__dict__.get("_refresh_ready_at", 0.0):
            return
        if self.__dict__.get("_refresh_button_ready", True):
            return
        self._refresh_button_ready = True
        self.btn_refresh.configure(state="normal", text="↻ Обновить")

    def _refresh_window_note(self):
        """Human-readable window note so a long refresh does not look hung."""
        enabled = self.settings.get("enabled_leagues")
        codes = set(ESPN_LEAGUES) if enabled is None else set(enabled)
        if any(code.startswith("tennis/") for code in codes):
            return "окно 14 дней, теннис — 30"
        return "окно 14 дней"

    def _report_progress(self, text):
        """Show a stage update from the worker thread.

        Tk is not thread-safe, so the label is never touched directly
        from the worker: the update is scheduled onto the UI thread
        through after(0, ...).
        """
        if self.__dict__.get("_closing", False):
            return
        try:
            self.after(0, lambda: self._set_status_text(text))
        except Exception:
            # The window can go away while a worker is still finishing.
            logger.debug("Progress update skipped: UI is gone", exc_info=True)

    def _set_status_text(self, text):
        """Main-thread setter for the status label."""
        if self.__dict__.get("_closing", False):
            return
        try:
            self.status_label.configure(text=text)
        except Exception:
            logger.debug("Status label update skipped", exc_info=True)

    def _estimate_refresh_requests(self, enabled_leagues):
        """Approximate ESPN request counts for the fast and history stages."""
        odds_requests = 0
        history_requests = 0
        try:
            odds_requests = estimate_upcoming_odds_requests(
                enabled_leagues=enabled_leagues
            )
        except Exception:
            logger.exception("Non-fatal: odds request estimate failed")
        try:
            history_requests = estimate_history_requests(
                enabled_leagues=enabled_leagues
            )
        except Exception:
            logger.exception("Non-fatal: history request estimate failed")
        return odds_requests, history_requests

    def load_data(self):
        if self._closing or self._load_active:
            return
        if time.monotonic() < self.__dict__.get("_refresh_ready_at", 0.0):
            return
        self._load_active = True
        self._refresh_ready_at = (
            time.monotonic() + REFRESH_COOLDOWN_SECONDS
        )
        self._cancel_event = threading.Event()
        worker_finished = self.__dict__.get("_data_worker_finished")
        if worker_finished is not None:
            worker_finished.clear()
        self.btn_refresh.configure(state="disabled", text="Обновляю...")
        self._refresh_button_ready = False
        self.status_label.configure(
            text=f"Обновляю результаты, расписание и коэффициенты… "
                 f"({self._refresh_window_note()})"
        )
        self._start_loading_pulse()
        self._worker_thread = threading.Thread(
            target=self.process_data, daemon=True
        )
        self._worker_thread.start()

    def _start_loading_pulse(self):
        """Пульсация акцента кнопки и статуса на время фоновой загрузки."""
        self._stop_loading_pulse()
        stoppers = [
            ui_animations.pulse_start(
                self, self.btn_refresh, "border_color",
                self._hex_theme("accent"), self._hex_theme("accent_hover"),
            ),
            ui_animations.pulse_start(
                self, self.status_label, "text_color",
                self._hex_theme("muted"), self._hex_theme("accent"),
            ),
        ]
        self._loading_pulse_stoppers = stoppers

    def _stop_loading_pulse(self):
        for stop in self.__dict__.get("_loading_pulse_stoppers") or ():
            try:
                stop()
            except (tk.TclError, AttributeError, RuntimeError):
                pass
        self._loading_pulse_stoppers = []

    def _load_grouped_quotes(self):
        """Read the saved odds from the database, grouped per event."""
        grouped_quotes = defaultdict(list)
        warnings = []
        for sport in SPORT_CODES:
            try:
                for quote in get_upcoming_odds(sport, limit=2000):
                    grouped_quotes[
                        (sport, quote["external_event_id"])
                    ].append(quote)
            except Exception as exc:
                logger.exception(
                    "Non-fatal: odds load failed for %s", sport
                )
                warnings.append(f"Загрузка линии ({SPORT_NAMES[sport]}): {exc}")
        return grouped_quotes, warnings

    def _build_match_views(
        self, matches, grouped_quotes, strategy_mode, risk_snapshot=None,
    ):
        """Analyze matches and build table rows, event cards and signals."""
        display_rows = []
        event_cards = {}
        prediction_signals = []
        analysis_candidates = []

        for match in matches:
            if self._load_cancelled():
                break
            sport = match["sport"]
            if sport not in SPORT_NAMES:
                continue
            match_quotes = grouped_quotes.get(
                (sport, match["external_event_id"]), []
            )
            if match_quotes:
                results = analyze_match(
                    sport,
                    match["home_team"],
                    match["away_team"],
                    match_quotes,
                    league_name=match["league_name"],
                    strategy_mode=strategy_mode,
                    home_record=match.get("home_record"),
                    away_record=match.get("away_record"),
                )
            else:
                # No bookmaker line collected for the event (ESPN currently
                # publishes no UFC odds at all). Show the model's margin-free
                # fair line instead of a dead "линия недоступна" row, so the
                # table and the event card stay fully readable.
                results = []
                for market in generate_markets(
                    sport,
                    match["home_team"],
                    match["away_team"],
                    league_name=match["league_name"],
                    home_record=match.get("home_record"),
                    away_record=match.get("away_record"),
                ):
                    fair_odds = model_fair_odds(market.get("model_prob"))
                    if fair_odds is None:
                        continue
                    results.append({
                        **market,
                        "odds": fair_odds,
                        "market_prob": None,
                        "ev": None,
                        "verdict": MODEL_LINE_VERDICT,
                        "bookmaker": MODEL_LINE_BOOKMAKER,
                        "is_model_line": True,
                        "last_updated_at": None,
                    })

            event_key = (sport, match["external_event_id"])
            if match_quotes:
                # Аудиторская запись события: верхний кандидат проходит
                # строгий фильтр допуска, и его статус с причинами отказа
                # сохраняется в analysis_log даже без VALUE — так
                # калибровка мониторится по всем прогнозам, а не только
                # по отобранным ставкам.
                advice = build_main_advice(
                    results,
                    sport=sport,
                    home_team=match["home_team"],
                    away_team=match["away_team"],
                    strategy_mode=strategy_mode,
                )
                if (
                    advice.get("odds") is not None
                    and not advice.get("is_model_line")
                    and advice.get("market_type") is not None
                ):
                    analysis_candidates.append({
                        "sport": sport,
                        "league_name": match["league_name"],
                        "external_event_id": match["external_event_id"],
                        "match_date": match["match_date"],
                        "home_team": match["home_team"],
                        "away_team": match["away_team"],
                        "market_type": advice["market_type"],
                        "market_line": advice["market_line"],
                        "selection": advice["selection"],
                        "outcome": advice["outcome"],
                        "bookmaker": advice["bookmaker"],
                        "odds": advice["odds"],
                        "model_prob": advice["model_prob"],
                        "raw_model_prob": advice["raw_model_prob"],
                        "market_prob": advice["market_prob"],
                        "advice_status": advice["status"],
                        "rejection_reasons": advice["rejection_reasons"],
                        "confidence_level": advice["confidence"],
                        "uncertainty_pp": advice["uncertainty_pp"],
                        "ev": advice["ev"],
                        "model_version": MODEL_VERSION,
                    })
            event_cards[event_key] = {
                "risk_snapshot": risk_snapshot,
                "sport": sport,
                "home_team": match["home_team"],
                "away_team": match["away_team"],
                "league_name": match["league_name"],
                "match_date": match["match_date"],
                "home_record": match.get("home_record"),
                "away_record": match.get("away_record"),
                "event_url": match.get("event_url"),
                "expected_home_score": (
                    results[0].get("expected_home_score")
                    if results else None
                ),
                "expected_away_score": (
                    results[0].get("expected_away_score")
                    if results else None
                ),
                "markets": results,
            }
            for market_index, result in enumerate(results):
                verdict = result["verdict"]
                result["status_tag"] = verdict_status_tag(
                    verdict, result.get("odds")
                )
                display_rows.append(prepare_display_row(
                    match, result, market_index, SPORT_NAMES
                ))

                if result.get("odds") is not None and "СТАВИТЬ" in verdict:
                    prediction_signals.append({
                        "sport": sport,
                        "league_name": match["league_name"],
                        "external_event_id": match["external_event_id"],
                        "match_date": match["match_date"],
                        "home_team": match["home_team"],
                        "away_team": match["away_team"],
                        "market_type": result["market_type"],
                        "market_line": result["market_line"],
                        "selection": result["selection"],
                        "outcome": result["outcome"],
                        "bookmaker": result["bookmaker"],
                        "odds": result["odds"],
                        "model_prob": result["model_prob"],
                        "raw_model_prob": result.get("raw_model_prob"),
                        "market_prob": result.get("market_prob"),
                        "model_version": result.get("model_version"),
                        "ev": result["ev"],
                        "stake_fraction": result.get("recommended_fraction"),
                        "verdict": verdict,
                    })

        return display_rows, event_cards, prediction_signals, analysis_candidates

    def _load_risk_snapshot(self):
        """Снимок риска для лимитов ставок; сбой БД -> None (без лимитов)."""
        try:
            rows = get_risk_snapshot_rows()
        except Exception:
            logger.exception("Non-fatal: risk snapshot load failed")
            return None
        try:
            return risk.build_snapshot(
                rows, datetime.now(timezone.utc),
                float(self.settings.get("deposit") or 0.0),
            )
        except Exception:
            logger.exception("Non-fatal: risk snapshot build failed")
            return None

    def _save_prediction_signals(self, prediction_signals, warnings):
        try:
            return save_prediction_signals(prediction_signals)
        except Exception as exc:
            logger.exception("Non-fatal: prediction signals save failed")
            warnings.append(f"Сохранение прогнозов: {exc}")
            return None

    def _load_prediction_summaries(self):
        prediction_summaries = {}
        warnings = []
        for sport in SPORT_CODES:
            try:
                prediction_summaries[sport] = get_prediction_summary(sport)
            except Exception as exc:
                logger.exception(
                    "Non-fatal: prediction summary load failed for %s",
                    sport,
                )
                warnings.append(f"Статистика ({SPORT_NAMES[sport]}): {exc}")
        return prediction_summaries, warnings

    def process_data(self):
        try:
            if self._load_cancelled():
                return
            strategy_mode = self.settings["strategy_mode"]
            if not init_db():
                raise RuntimeError("Не удалось подготовить таблицы базы данных.")
            if self._load_cancelled():
                return
            clear_prediction_stats_cache()

            warnings = []
            enabled_leagues = self.settings.get("enabled_leagues")
            total_stages = 4

            def announce(step, text):
                self._report_progress(
                    f"Шаг {step} из {total_stages}: {text}"
                )

            # The request estimates are computed up front so every stage
            # can show how much network work is behind it.
            odds_requests, history_requests = (
                self._estimate_refresh_requests(enabled_leagues)
            )

            # Fast stage first: the line and the schedule reach the screen
            # in tens of seconds, and the season history is collected
            # afterwards, while the table is already visible.
            line_note = self._refresh_window_note()
            if odds_requests:
                announce(
                    1,
                    f"Обновляю линию ({line_note}, ≈{odds_requests} запросов)",
                )
            else:
                announce(1, f"Обновляю линию ({line_note})")
            # Non-fatal steps: a failure is logged with its traceback and
            # surfaced as a warning; the rest of the load keeps going.
            try:
                odds_saved = fetch_and_save_upcoming_odds(
                    enabled_leagues=enabled_leagues,
                    progress_callback=lambda text: announce(1, text),
                )
            except Exception as exc:
                odds_saved = None
                logger.exception("Non-fatal: odds collection failed")
                warnings.append(f"Коэффициенты: {exc}")
            if self._load_cancelled():
                return

            announce(2, "Рассчитываю предварительные прогнозы…")
            grouped_quotes, quote_warnings = self._load_grouped_quotes()
            warnings.extend(quote_warnings)

            # Fatal step: without the schedule there is nothing to display,
            # so the whole load is aborted with an "error" result.
            try:
                matches = get_upcoming_matches(limit=2000)
            except Exception as exc:
                source_health.record(source_health.DATABASE, False)
                logger.exception("Fatal: upcoming matches load failed")
                raise RuntimeError(
                    "Не удалось загрузить расписание матчей."
                ) from exc
            source_health.record(source_health.DATABASE, True)
            if self._load_cancelled():
                return
            risk_snapshot = self._load_risk_snapshot()
            (
                display_rows, event_cards, prediction_signals,
                analysis_candidates,
            ) = self._build_match_views(
                matches, grouped_quotes, strategy_mode,
                risk_snapshot=risk_snapshot,
            )
            if self._load_cancelled():
                return

            predictions_saved = self._save_prediction_signals(
                prediction_signals, warnings
            )
            if self._load_cancelled():
                return
            prediction_summaries, summary_warnings = (
                self._load_prediction_summaries()
            )
            warnings.extend(summary_warnings)

            # Preliminary render: the table appears now, and the final
            # result pushed below replaces it once the history has been
            # collected and the predictions recalculated.
            fast_summary = []
            if odds_saved is not None:
                fast_summary.append(f"Записей коэффициентов: {odds_saved}")
            fast_summary.append(f"Загружено матчей: {len(matches)}")
            fast_summary.extend(warnings)
            self.results_queue.put((
                "partial",
                (
                    display_rows,
                    matches,
                    event_cards,
                    " | ".join(fast_summary)
                    + "  ·  идёт сбор истории сезона…",
                    prediction_summaries,
                ),
            ))
            if self._load_cancelled():
                return

            if history_requests:
                announce(
                    3,
                    f"Собираю историю сезона… (≈{history_requests} запросов)",
                )
            else:
                announce(3, "Собираю историю сезона…")
            try:
                results_saved = fetch_and_save_football_history(
                    enabled_leagues=enabled_leagues
                )
            except Exception as exc:
                results_saved = None
                logger.exception("Non-fatal: results collection failed")
                warnings.append(f"Результаты: {exc}")
            if self._load_cancelled():
                return

            announce(4, "Рассчитываю прогнозы…")
            settled_counts = {}
            for sport in SPORT_CODES:
                if self._load_cancelled():
                    return
                try:
                    settled_counts[sport] = settle_predictions(sport)
                except Exception as exc:
                    logger.exception(
                        "Non-fatal: prediction settlement failed for %s",
                        sport,
                    )
                    warnings.append(f"Расчёт прогнозов ({SPORT_NAMES[sport]}): {exc}")

            # Re-read the schedule and rebuild the views so team records
            # and verdicts reflect the freshly collected history.
            grouped_quotes, quote_warnings = self._load_grouped_quotes()
            warnings.extend(quote_warnings)
            try:
                matches = get_upcoming_matches(limit=2000)
            except Exception as exc:
                source_health.record(source_health.DATABASE, False)
                logger.exception("Fatal: upcoming matches load failed")
                raise RuntimeError(
                    "Не удалось загрузить расписание матчей."
                ) from exc
            source_health.record(source_health.DATABASE, True)
            if self._load_cancelled():
                return
            risk_snapshot = self._load_risk_snapshot()
            (
                display_rows, event_cards, prediction_signals,
                analysis_candidates,
            ) = self._build_match_views(
                matches, grouped_quotes, strategy_mode,
                risk_snapshot=risk_snapshot,
            )
            if self._load_cancelled():
                return

            predictions_saved = self._save_prediction_signals(
                prediction_signals, warnings
            )
            if self._load_cancelled():
                return
            # The freshly collected line doubles as the closing line for
            # pending predictions of not-yet-started matches; original
            # odds, raw_model_prob and final model_prob stay untouched.
            try:
                update_closing_odds(prediction_signals)
            except Exception as exc:
                logger.exception("Non-fatal: closing odds update failed")
                warnings.append(f"Закрывающая линия: {exc}")
            if self._load_cancelled():
                return
            try:
                save_analysis_candidates(analysis_candidates)
            except Exception as exc:
                logger.exception("Non-fatal: analysis log save failed")
                warnings.append(f"Журнал анализа: {exc}")
            for sport in SPORT_CODES:
                try:
                    settle_analysis_log(sport)
                except Exception:
                    logger.exception(
                        "Non-fatal: analysis settlement failed for %s", sport,
                    )
            if self._load_cancelled():
                return
            prediction_summaries, summary_warnings = (
                self._load_prediction_summaries()
            )
            warnings.extend(summary_warnings)

            summary = []
            if results_saved is not None:
                summary.append(f"Новых результатов: {results_saved}")
            if settled_counts:
                summary.append(
                    f"Завершено прогнозов: {sum(settled_counts.values())}"
                )
            if odds_saved is not None:
                summary.append(f"Записей коэффициентов: {odds_saved}")
            if predictions_saved is not None:
                summary.append(f"Новых сигналов: {predictions_saved}")
            summary.append(f"Загружено матчей: {len(matches)}")
            summary.extend(warnings)
            self.results_queue.put((
                "success",
                (
                    display_rows,
                    matches,
                    event_cards,
                    " | ".join(summary),
                    prediction_summaries,
                ),
            ))
        except Exception as exc:
            logger.exception("Fatal: background data worker failed")
            self.results_queue.put(("error", str(exc)))
        finally:
            worker_finished = self.__dict__.get("_data_worker_finished")
            if worker_finished is not None:
                worker_finished.set()
            if self.__dict__.get("_closing", False):
                self._close_pool_if_idle()

    def _poll_results(self):
        if self._closing:
            return
        try:
            self._poll_results_once()
        finally:
            # The polling loop must survive any exception thrown while
            # delivering results, otherwise the refresh button stays
            # disabled and open cards never receive their history.
            if not self._closing:
                self.after(100, self._poll_results)
                # Independent of the countdown's after-chain: an expired
                # cooldown always restores the button within 100ms.
                self._ensure_refresh_button_ready()

    def _poll_results_once(self):
        history_queue = self.__dict__.get("event_history_queue")
        if history_queue is not None:
            while True:
                try:
                    event_key, view, history, error = (
                        history_queue.get_nowait()
                    )
                except queue.Empty:
                    break
                if self.event_card_views.get(event_key) is view:
                    view.set_team_history(history, error)

        try:
            status, payload = self.results_queue.get_nowait()
        except queue.Empty:
            return

        if status == "error":
            self.status_label.configure(text=f"Ошибка загрузки: {payload}")
        else:
            # "partial" renders the fast stage's line while the worker
            # keeps collecting history; only "success" ends the load.
            (
                display_rows,
                matches,
                self.event_cards,
                summary,
                prediction_summaries,
            ) = payload
            self.display_rows = display_rows
            self.matches = matches
            favorite_warning = self._reconcile_favorites(matches)
            self._recalculate_cached_predictions()
            self._update_kpi_cards(prediction_summaries)
            if self.current_page == "accuracy":
                self._refresh_accuracy_page()
            for widgets in self.open_event_card_widgets.values():
                widgets["refresh"]()
            self._render_sidebar()
            self._render_rows()
            status_text = (
                f"{summary}  ·  Показано исходов: "
                f"{len(self.tree.get_children())}"
            )
            if self.show_favorites and not self.favorites:
                status_text += (
                    "  ·  Избранное пусто: добавьте матч в карточке "
                    "или через контекстное меню"
                )
            if favorite_warning:
                status_text += f"  ·  {favorite_warning}"
            self.status_label.configure(text=status_text)
            if status == "success":
                # Toast о новых сигналах «● СТАВИТЬ» — только по
                # финальному расчёту (partial может не иметь части линии).
                self._toast_new_signals()

        self._render_source_health()
        if status != "partial":
            self._stop_loading_pulse()
            self._load_active = False
            self._apply_refresh_cooldown()

    def _collect_current_signal_keys(self):
        """Ключи всех текущих сигналов «● СТАВИТЬ» из event_cards."""
        keys = set()
        for event_key, card in (self.event_cards or {}).items():
            for market in card.get("markets") or []:
                verdict = market.get("verdict") or ""
                if "СТАВИТЬ" not in verdict.upper():
                    continue
                keys.add((
                    event_key, market.get("market_type"),
                    market.get("market_line"), market.get("selection"),
                ))
        return keys

    def _toast_new_signals(self):
        """Toast-уведомления о сигналах, появившихся после обновления."""
        try:
            current = self._collect_current_signal_keys()
            previous = self.__dict__.get("_previous_signal_keys")
            self._previous_signal_keys = current
            if previous is None:
                # Первый запуск: фиксируем базу, ничего не всплывает.
                return
            new_keys = sorted(current - previous)[:3]
            offset_y = 0
            for key in new_keys:
                card = self.event_cards.get(key[0])
                if card is None:
                    continue
                ui_animations.SignalToast(
                    self,
                    "● Новый сигнал СТАВИТЬ",
                    (
                        f"{card.get('home_team')} — "
                        f"{card.get('away_team')}"
                    ),
                    on_click=lambda event_key=key[0]: (
                        self._open_event_card(event_key)
                    ),
                    bg=self._hex_theme("card"),
                    fg=self._hex_theme("text"),
                    accent=self._hex_theme("accent"),
                    offset_y=offset_y,
                )
                offset_y += 90
        except Exception:
            # Уведомление не должно ломать обновление линии.
            logger.exception("Non-fatal: signal toast failed")

    def _render_rows(self):
        if getattr(self, "_hovered_tree_item", None):
            self._clear_tree_hover()
        rows = BettingAdvisorApp._get_filtered_rows(self)

        item_to_key = dict(self._tree_item_to_row_key)
        items_by_key = {
            row_key: item
            for item in self.tree.get_children()
            if (row_key := item_to_key.get(item)) is not None
        }
        rendered_items = {}
        rendered_item_by_key = {}
        row_state = {}
        desired_order = []
        for row in rows:
            row_key = row.row_key
            desired_order.append(row_key)
            item = items_by_key.pop(row_key, None)
            # Колонка «Оценка»: компактный бейдж вместо длинного вердикта
            # (CSV и сортировка используют исходные значения row.values).
            values = (*row.values[:-1], VERDICT_BADGE_BY_TAG.get(
                row.tag, row.values[-1]
            ))
            state = (values, row.tag)
            if item is None:
                item = self.tree.insert(
                    "", "end", values=values, tags=(row.tag,)
                )
                item_to_key[item] = row_key
            elif self._tree_row_state.get(row_key) != state:
                self.tree.item(item, values=values, tags=(row.tag,))
            rendered_items[item] = row.event_key
            rendered_item_by_key[row_key] = item
            row_state[row_key] = state

        for item in items_by_key.values():
            self.tree.delete(item)
            item_to_key.pop(item, None)

        current_order = [
            item_to_key.get(item)
            for item in self.tree.get_children()
        ]
        if current_order != desired_order:
            for index, row_key in enumerate(desired_order):
                item = rendered_item_by_key[row_key]
                if self.tree.index(item) != index:
                    self.tree.move(item, "", index)

        self.tree_item_to_event = rendered_items
        self._tree_item_to_row_key = {
            item: row_key for item, row_key in item_to_key.items()
            if item in rendered_items
        }
        self._tree_row_state = row_state
        update_kpi_cards = getattr(self, "_update_kpi_cards", None)
        if callable(update_kpi_cards):
            update_kpi_cards(filtered_rows=rows)
        update_empty_state = getattr(self, "_update_empty_state", None)
        if callable(update_empty_state):
            update_empty_state(rows)
        if (
            getattr(self, "show_favorites", False)
            and not rows
            and hasattr(self, "status_label")
        ):
            self.status_label.configure(
                text=(
                    "В избранном пока нет матчей. Добавьте матч в карточке "
                    "события или через контекстное меню."
                )
            )

    def _open_selected_event(self, event):
        row_id = self.tree.identify_row(event.y)
        if not row_id:
            # A double click outside the rows must not open anything.
            return
        event_key = self.tree_item_to_event.get(row_id)
        if event_key is not None:
            self._open_event_card(event_key)

    def _open_event_card(self, event_key):
        card = self.event_cards.get(event_key)
        if not card:
            return

        existing_window = self.event_windows.get(event_key)
        if existing_window is not None and existing_window.winfo_exists():
            existing_window.lift()
            existing_window.focus_force()
            return

        view = EventCardView(self, event_key, card)
        # The view must be cached before the history worker starts: the
        # worker's result is only delivered to the cached view.
        if self.event_card_views.get(event_key) is not view:
            self.event_card_views[event_key] = view
        self._load_event_history(event_key, view, card)

    def _load_event_history(self, event_key, view, card):
        def load():
            try:
                # История с авто-догрузкой: если в БД у участника меньше
                # минимума матчей, воркер сам подтягивает последние
                # завершённые игры (ESPN / Tennis Explorer results),
                # сохраняет их без дубликатов и перечитывает выборку.
                history = load_history_with_backfill(
                    card["sport"],
                    card["home_team"],
                    card["away_team"],
                    league_name=card.get("league_name"),
                )
            except Exception as exc:
                logger.error(
                    "Failed to load match history for %r:\n%s",
                    event_key,
                    traceback.format_exc(),
                )
                self.event_history_queue.put((
                    event_key, view, None, str(exc),
                ))
            else:
                self.event_history_queue.put((
                    event_key, view, history, None,
                ))
            finally:
                with self._event_history_workers_lock:
                    self._event_history_workers.discard(
                        threading.current_thread()
                    )
                    self._event_history_fetching.discard(event_key)
                if self.__dict__.get("_closing", False):
                    self._close_pool_if_idle()

        # Повторное открытие карточки не запускает вторую догрузку:
        # первая воркер-нить доставит результат через очередь.
        worker = threading.Thread(target=load, daemon=True)
        with self._event_history_workers_lock:
            if event_key in self._event_history_fetching:
                return
            self._event_history_fetching.add(event_key)
            self._event_history_workers.add(worker)
        worker.start()

    def _set_market_filter(self, value):
        self.market_filter.set(value)
        self._render_rows()

    def _resize_tree_columns(self, event=None):
        width = event.width if event is not None else self.tree.winfo_width()
        if width <= 1:
            return
        pending_resize = getattr(self, "_pending_resize", None)
        if pending_resize is not None:
            self.after_cancel(pending_resize)
        self._pending_resize_width = width
        self._pending_resize = self.after(
            40,
            lambda: BettingAdvisorApp._apply_tree_column_widths(self),
        )

    def _apply_tree_column_widths(self):
        self._pending_resize = None
        width = self._pending_resize_width
        if width is None or width <= 1:
            return
        for column, column_width in calculate_tree_column_widths(width).items():
            self.tree.column(column, width=column_width, stretch=False)

    def _update_sort_headers(self):
        labels = {
            "match_date": "Матч",
            "odds": "Коэфф.",
            "model_prob": "Модель, %",
            "ev": "EV (%)",
        }
        if self.sort_mode in labels:
            direction = "▼" if self.sort_descending else "▲"
            labels[self.sort_mode] = f"{labels[self.sort_mode]} {direction}"

        self.tree.heading(
            "match",
            text=labels["match_date"],
            command=self._cycle_match_sort,
        )
        self.tree.heading(
            "odds",
            text=labels["odds"],
            command=lambda: self._toggle_sort("odds"),
        )
        self.tree.heading(
            "model_prob",
            text=labels["model_prob"],
            command=lambda: self._toggle_sort("model_prob"),
        )
        self.tree.heading(
            "ev",
            text=labels["ev"],
            command=lambda: self._toggle_sort("ev"),
        )

    def _toggle_sort(self, column):
        if self.sort_mode == column:
            self.sort_descending = not self.sort_descending
        else:
            self.sort_mode = column
            self.sort_descending = True
        self._update_sort_headers()
        self._render_rows()

    def _cycle_match_sort(self):
        if self.sort_mode != "match_date":
            self.sort_mode = "match_date"
            self.sort_descending = False
        elif not self.sort_descending:
            self.sort_descending = True
        else:
            self.sort_mode = "model_prob"
            self.sort_descending = True
        self._update_sort_headers()
        self._render_rows()


if __name__ == "__main__":
    app = BettingAdvisorApp()
    app.mainloop()
