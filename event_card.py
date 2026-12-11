import math

import customtkinter as ctk
import tkinter as tk
from tkinter import Canvas, StringVar, ttk

from filters import favorite_match_key, format_local_datetime, verdict_status_tag
from predictor import (
    ADVICE_STATUS_NO_BET,
    ADVICE_STATUS_VALUE,
    ADVICE_STATUS_WAITING,
    build_main_advice,
    display_team_name,
    generate_match_analysis_summary,
    recommended_kelly_fraction,
)
from ui_theme import (
    FONT_FAMILY,
    RADIUS,
    SPACING,
    _font,
    _tk_font_size,
    apply_window_icon,
    mono_font,
)
import ui_animations

# Русские индикаторы формы в блоке «Последние матчи»: В — победа,
# Н — ничья, П — поражение. Внутренние коды W/D/L не меняются.
RESULT_LABELS = {"W": "В", "D": "Н", "L": "П"}


def _best_odds_suffix(market, odds):
    """Hint appended to the outcome when another source beats the quote.

    None when the shown odds are already the best available (single
    source, or no better quote collected): nothing is invented.
    """
    best_odds = market.get("best_odds")
    if odds is None or best_odds is None:
        return None
    try:
        if not float(best_odds) > float(odds) + 1e-9:
            return None
    except (TypeError, ValueError):
        return None
    return (
        f"  ·  лучший кэф: {float(best_odds):.2f} "
        f"({market.get('best_odds_source')})"
    )


_ODDS_MOVE_THRESHOLD = 0.02


def _movement_suffix(market, odds):
    """Hint about line movement since the first collected odds.

    «линия: 2.15 → 1.88 ↓» при падении кэфа и «↑» при росте; None,
    пока opening_odds не записан или движение меньше 2%.
    """
    opening = market.get("opening_odds")
    if odds is None or opening is None:
        return None
    try:
        opening = float(opening)
        odds = float(odds)
    except (TypeError, ValueError):
        return None
    if opening <= 1.0 or odds <= 1.0:
        return None
    change = odds / opening - 1.0
    if abs(change) < _ODDS_MOVE_THRESHOLD:
        return None
    arrow = "↓" if change < 0 else "↑"
    return f"  ·  линия: {opening:.2f} → {odds:.2f} {arrow}"


class _CollapsibleSection(ctk.CTkFrame):
    """Компактный сворачиваемый раздел карточки (клик по заголовку).

    Держит карточку чистой: разворачиваются только те подробности,
    которые нужны пользователю прямо сейчас. Все цвета обновляются
    централизованно через apply_theme при смене темы.
    """

    def __init__(self, master, title, app):
        super().__init__(master, fg_color="transparent")
        self._title = title
        self._is_open = False
        colors = app.theme_colors
        self.toggle_button = ctk.CTkButton(
            self,
            text=f"▸  {title}",
            anchor="w",
            height=30,
            corner_radius=RADIUS["compact"],
            fg_color=colors["card"],
            hover_color=colors["hover"],
            text_color=colors["muted"],
            font=_font(11, "bold"),
            command=self.toggle,
        )
        self.toggle_button.pack(fill="x")
        self.content = ctk.CTkFrame(
            self,
            fg_color=colors["card"],
            corner_radius=RADIUS["compact"],
        )
        self.label = ctk.CTkLabel(
            self.content,
            text="",
            font=_font(11),
            text_color=colors["text"],
            anchor="nw",
            justify="left",
            wraplength=560,
        )
        self.label.pack(fill="x", padx=10, pady=8)

    def toggle(self):
        self._is_open = not self._is_open
        if self._is_open:
            self.toggle_button.configure(text=f"▾  {self._title}")
            self.content.pack(fill="x", pady=(2, 0))
            self._animate_expand()
        else:
            self.toggle_button.configure(text=f"▸  {self._title}")
            self._animate_collapse()

    def _animate_expand(self):
        """Плавное раскрытие содержимого секции (ease-out по высоте)."""
        window = self._owner_window()
        if window is None:
            return
        try:
            window.update_idletasks()
            target = self.content.winfo_reqheight()
        except (tk.TclError, AttributeError):
            return
        if target <= 1:
            return
        try:
            self.content.pack_propagate(False)
            self.content.configure(height=0)
        except (tk.TclError, AttributeError):
            return
        ui_animations.tween_height(
            window, self.content, target, duration_ms=180,
            on_done=self._release_height,
        )

    def _animate_collapse(self):
        """Плавное сворачивание: высота к нулю, затем pack_forget."""
        window = self._owner_window()
        if window is None:
            self.content.pack_forget()
            return
        try:
            window.update_idletasks()
            start = self.content.winfo_height()
        except (tk.TclError, AttributeError):
            self.content.pack_forget()
            return
        if start <= 1:
            self.content.pack_forget()
            return
        try:
            self.content.pack_propagate(False)
        except (tk.TclError, AttributeError):
            self.content.pack_forget()
            return

        def finish():
            self.content.pack_forget()
            self._release_height()

        ui_animations.tween_height(
            window, self.content, 0, duration_ms=160, on_done=finish,
        )

    def _release_height(self):
        """Вернуть секции автоматическую высоту после анимации."""
        try:
            self.content.pack_propagate(True)
            self.content.configure(height=0)
        except (tk.TclError, AttributeError):
            pass

    def _owner_window(self):
        owner = self.master
        while owner is not None:
            try:
                if isinstance(owner, (ctk.CTkToplevel, ctk.CTk,
                                      tk.Toplevel, tk.Tk)):
                    return owner
                owner = owner.master
            except (AttributeError, tk.TclError):
                return None
        return None

    def set_open(self, is_open):
        if is_open != self._is_open:
            self.toggle()

    def apply_theme(self, colors):
        self.toggle_button.configure(
            fg_color=colors["card"],
            hover_color=colors["hover"],
            text_color=colors["muted"],
        )
        self.content.configure(fg_color=colors["card"])
        self.label.configure(text_color=colors["text"])


class EventCardView:
    def __init__(self, app, event_key, card):
        self.app = app
        self.event_key = event_key
        self.initial_card = card
        self.card_sport = card.get("sport")
        self._pending_refresh = None
        self._selected_market_key = None
        self._market_by_item = {}
        self._updating_market_tree = False
        self._analysis_cache_card = None
        self._analysis_cache_summary = None
        self._history_row_labels = []
        self._history_muted_labels = []
        self._history_error_label = None
        self._history_notice_label = None
        self._history_donuts = []
        self._history_subcards = []
        self._recent_rows = []
        self._advice_status_tag = "unpriced"
        self._advice_ev_positive = False
        self._build()

    def _build(self):
        app = self.app
        card = self.initial_card
        window = ctk.CTkToplevel(app)
        self.window = window
        window.title(
            f"{display_team_name(card['home_team'])} — "
            f"{display_team_name(card['away_team'])}"
        )
        window.geometry("980x760")
        window.minsize(820, 620)
        window.transient(app)
        # Фирменная иконка карточки (не критично для запуска).
        apply_window_icon(window)
        # Match the main window's background from the first paint; without
        # this the toplevel keeps CustomTkinter's default gray until the
        # next theme switch.
        window.configure(fg_color=app.theme_colors["main"])
        window.grid_columnconfigure(0, weight=1)
        window.grid_rowconfigure(0, weight=1)
        app.event_windows[self.event_key] = window

        def close_window():
            ui_animations.cancel(window)
            self._cancel_pending_refresh()
            app.event_windows.pop(self.event_key, None)
            app.open_event_card_widgets.pop(self.event_key, None)
            app.event_card_views.pop(self.event_key, None)
            window.destroy()

        window.protocol("WM_DELETE_WINDOW", close_window)
        # A scrollable container: every card section lives inside it, so
        # the card is reachable to the bottom even on small windows.
        content = ctk.CTkScrollableFrame(
            window,
            fg_color="transparent",
            scrollbar_button_color=app.theme_colors["muted"],
            scrollbar_button_hover_color=app.theme_colors["text"],
        )
        self._scroll_frame = content
        content.grid(
            row=0, column=0, sticky="nsew",
            padx=SPACING["section"], pady=SPACING["section"],
        )
        content.grid_columnconfigure(0, weight=1)
        content.grid_columnconfigure(1, weight=0)

        self.title_label = ctk.CTkLabel(
            content,
            text=(
                f"{display_team_name(card['home_team'])} — "
                f"{display_team_name(card['away_team'])}"
            ),
            font=_font(20, "bold"),
            anchor="w",
        )
        self.title_label.grid(
            row=0, column=0, sticky="ew", pady=(0, 3)
        )
        self.favorite_button = ctk.CTkButton(
            content,
            text="☆ В избранное",
            width=145,
            height=36,
            corner_radius=RADIUS["control"],
            font=_font(11, "bold"),
            fg_color=app.theme_colors["toolbar"],
            hover_color=app.theme_colors["hover"],
            text_color=app.theme_colors["text"],
            command=self._toggle_favorite,
        )
        self.favorite_button.grid(
            row=0, column=1, sticky="e",
            padx=(SPACING["control"], 0), pady=(0, 3)
        )
        self.secondary_label = ctk.CTkLabel(
            content,
            text=(
                f"{card['league_name']}  ·  "
                f"{format_local_datetime(card['match_date'])}"
            ),
            text_color=app.theme_colors["muted"],
            anchor="w",
        )
        self.secondary_label.grid(
            row=1, column=0, columnspan=2, sticky="ew", pady=(0, 5)
        )
        self.analysis_frame = ctk.CTkFrame(
            content,
            fg_color=app.theme_colors["table"],
            border_color=app.theme_colors["border"],
            border_width=1,
            corner_radius=RADIUS["card"],
        )
        self.analysis_frame.grid(
            row=2, column=0, columnspan=2, sticky="ew", pady=(3, 12)
        )
        self.missing_event_label = ctk.CTkLabel(
            self.analysis_frame,
            text="",
            font=_font(11, "bold"),
            text_color=app.theme_colors["negative"],
            anchor="w",
        )
        self.analysis_heading = ctk.CTkLabel(
            self.analysis_frame,
            text="Аналитический разбор и предположения",
            font=_font(14, "bold"),
            text_color=app.theme_colors["text"],
            anchor="w",
        )
        self.analysis_heading.pack(
            fill="x", padx=SPACING["card"], pady=(SPACING["card"], 4)
        )
        self.analysis_label = ctk.CTkLabel(
            self.analysis_frame,
            text=self._analysis_summary(card),
            font=_font(13),
            text_color=app.theme_colors["text"],
            anchor="nw",
            justify="left",
            wraplength=600,
        )
        self.analysis_label.pack(
            fill="x", padx=SPACING["card"], pady=(0, SPACING["card"])
        )
        self._analysis_wraplength = 600
        self.analysis_frame.bind("<Configure>", self._resize_analysis_text)

        self.history_frame = ctk.CTkFrame(
            content,
            fg_color=app.theme_colors["table"],
            border_color=app.theme_colors["border"],
            border_width=1,
            corner_radius=RADIUS["card"],
        )
        self.history_frame.grid(
            row=3, column=0, columnspan=2, sticky="ew", pady=(0, 12)
        )
        self.history_heading = ctk.CTkLabel(
            self.history_frame,
            text="Последние матчи",
            font=_font(14, "bold"),
            text_color=app.theme_colors["text"],
            anchor="w",
        )
        self.history_heading.pack(
            fill="x", padx=SPACING["card"], pady=(SPACING["card"], 5)
        )
        self.history_columns = ctk.CTkFrame(
            self.history_frame, fg_color="transparent"
        )
        self.history_columns.pack(
            fill="x", padx=SPACING["card"], pady=(0, 5)
        )
        self.history_columns.grid_columnconfigure(0, weight=1)
        self.history_columns.grid_columnconfigure(1, weight=1)
        (
            self.home_history_column,
            self.home_history_heading,
        ) = self._build_history_column(
            self.history_columns, card["home_team"], 0
        )
        (
            self.away_history_column,
            self.away_history_heading,
        ) = self._build_history_column(
            self.history_columns, card["away_team"], 1
        )
        self.h2h_frame = ctk.CTkFrame(
            self.history_frame, fg_color="transparent"
        )
        self.h2h_heading = ctk.CTkLabel(
            self.h2h_frame,
            text="Личные встречи",
            font=_font(12, "bold"),
            text_color=app.theme_colors["text"],
            anchor="w",
        )
        self.h2h_heading.pack(fill="x", pady=(2, 2))
        self.h2h_rows_frame = ctk.CTkFrame(
            self.h2h_frame, fg_color="transparent"
        )
        self.h2h_rows_frame.pack(fill="x")
        self.h2h_frame.pack_forget()
        for rows_frame in (
            self.home_history_column, self.away_history_column
        ):
            label = ctk.CTkLabel(
                rows_frame,
                text="Загружаем историю матчей…",
                font=_font(11),
                text_color=app.theme_colors["muted"],
                anchor="w",
            )
            label.pack(fill="x")
            self._history_muted_labels.append(label)

        self.deposit_frame = ctk.CTkFrame(
            content,
            fg_color=app.theme_colors["toolbar"],
            border_color=app.theme_colors["border"],
            border_width=1,
            corner_radius=RADIUS["card"],
        )
        self.deposit_frame.grid(
            row=4, column=0, columnspan=2, sticky="ew", pady=(0, 10)
        )
        ctk.CTkLabel(
            self.deposit_frame,
            text="Ваш депозит (₽)",
            font=_font(12, "bold"),
        ).pack(
            side="left", padx=(SPACING["card"], 8), pady=SPACING["card"]
        )
        self.deposit_var = StringVar(
            master=window, value=str(app.settings["deposit"])
        )
        self.deposit_entry = ctk.CTkEntry(
            self.deposit_frame,
            width=160,
            height=34,
            font=_font(12),
            textvariable=self.deposit_var,
        )
        self.deposit_entry.pack(
            side="left", padx=(0, SPACING["card"]), pady=SPACING["card"]
        )

        self.advice_frame = ctk.CTkFrame(
            content,
            fg_color=app.theme_colors["table"],
            border_color=app.theme_colors["border"],
            border_width=1,
            corner_radius=RADIUS["card"],
        )
        self.advice_frame.grid(
            row=5, column=0, columnspan=2, sticky="ew", pady=(0, 12)
        )
        self.advice_title = ctk.CTkLabel(
            self.advice_frame,
            text="Главный совет модели",
            font=_font(14, "bold"),
            text_color=app.theme_colors["text"],
            anchor="w",
        )
        self.advice_title.pack(
            fill="x", padx=SPACING["card"], pady=(SPACING["card"], 3)
        )
        # Визуальный центр блока — статус и выбранный исход, а не кнопка
        # ставки: размер ставки вынесен ниже в строку расчёта.
        self.advice_head_row = ctk.CTkFrame(
            self.advice_frame, fg_color="transparent"
        )
        self.advice_head_row.pack(fill="x", padx=SPACING["card"], pady=3)
        self.advice_status = ctk.CTkLabel(
            self.advice_head_row,
            text="",
            font=_font(12, "bold"),
            fg_color=app.theme_colors["unpriced_badge"],
            text_color=app.theme_colors["unpriced"],
            corner_radius=RADIUS["compact"],
            padx=SPACING["badge"],
            pady=6,
        )
        self.advice_status.pack(side="left", padx=(0, 10))
        self.advice_outcome = ctk.CTkLabel(
            self.advice_head_row,
            text="",
            font=_font(16, "bold"),
            anchor="w",
            text_color=app.theme_colors["text"],
        )
        self.advice_outcome.pack(side="left", fill="x", expand=True)
        self.advice_win_condition = ctk.CTkLabel(
            self.advice_frame,
            text="",
            font=_font(11),
            text_color=app.theme_colors["muted"],
            anchor="w",
        )
        self.advice_win_condition.pack(
            fill="x", padx=SPACING["card"], pady=(2, 4)
        )
        self.advice_prob_row = ctk.CTkFrame(
            self.advice_frame, fg_color="transparent"
        )
        self.advice_prob_row.pack(
            fill="x", padx=SPACING["card"], pady=(2, 2)
        )
        self.advice_prob_model = ctk.CTkLabel(
            self.advice_prob_row,
            text="",
            font=mono_font(11, "bold"),
            text_color=app.theme_colors["text"],
        )
        self.advice_prob_model.pack(side="left")
        self.advice_prob_canvas = Canvas(
            self.advice_prob_row,
            width=180,
            height=30,
            highlightthickness=0,
            bd=0,
            background=self._hex("card"),
        )
        self.advice_prob_canvas.pack(
            side="left", fill="x", expand=True, padx=10
        )
        self.advice_prob_canvas.bind(
            "<Configure>", lambda _event: self._draw_probability_bar()
        )
        self.advice_prob_market = ctk.CTkLabel(
            self.advice_prob_row,
            text="",
            font=mono_font(11, "bold"),
            text_color=app.theme_colors["text"],
        )
        self.advice_prob_market.pack(side="left")
        self.advice_edge = ctk.CTkLabel(
            self.advice_prob_row,
            text="",
            font=_font(12, "bold"),
            fg_color=app.theme_colors["card"],
            text_color=app.theme_colors["muted"],
            corner_radius=RADIUS["compact"],
            padx=SPACING["badge"],
            pady=4,
        )
        self.advice_edge.pack(side="left", padx=(10, 0))
        self.advice_ev_row = ctk.CTkFrame(
            self.advice_frame, fg_color="transparent"
        )
        self.advice_ev_row.pack(fill="x", padx=SPACING["card"], pady=(4, 0))
        self.advice_ev = ctk.CTkLabel(
            self.advice_ev_row,
            text="",
            font=mono_font(11, "bold"),
            fg_color=app.theme_colors["card"],
            text_color=app.theme_colors["muted"],
            corner_radius=RADIUS["compact"],
            padx=SPACING["badge"],
            pady=5,
        )
        self.advice_ev.pack(side="left", padx=(0, 7))
        self.advice_ev_explanation = ctk.CTkLabel(
            self.advice_ev_row,
            text="",
            font=_font(10),
            text_color=app.theme_colors["muted"],
            anchor="w",
            justify="left",
        )
        self.advice_ev_explanation.pack(
            side="left", fill="x", expand=True, padx=(0, 7)
        )
        # Ставка — не главный акцент: строка суммы и доли Kelly ниже
        # сравнения вероятностей.
        self.advice_stake = ctk.CTkLabel(
            self.advice_frame,
            text="",
            font=mono_font(13, "bold"),
            anchor="w",
            text_color=app.theme_colors["text"],
        )
        self.advice_stake.pack(
            fill="x", padx=SPACING["card"], pady=(8, 0)
        )
        self.advice_kelly = ctk.CTkLabel(
            self.advice_frame,
            text="",
            font=_font(10),
            anchor="w",
            text_color=app.theme_colors["muted"],
        )
        self.advice_kelly.pack(fill="x", padx=SPACING["card"], pady=(1, 0))
        self.advice_note = ctk.CTkLabel(
            self.advice_frame,
            text="",
            font=_font(11),
            anchor="w",
            text_color=app.theme_colors["muted"],
        )
        self.advice_note.pack(
            fill="x", padx=SPACING["card"], pady=(2, 6)
        )
        # Три сворачиваемых раздела подробностей.
        self.advice_factors_section = _CollapsibleSection(
            self.advice_frame, "Почему выбран этот исход?", app
        )
        self.advice_factors_section.pack(
            fill="x", padx=SPACING["card"], pady=(0, 2)
        )
        self.advice_factors = self.advice_factors_section.label
        self.advice_reliability_section = _CollapsibleSection(
            self.advice_frame, "Надёжность прогноза", app
        )
        self.advice_reliability_section.pack(
            fill="x", padx=SPACING["card"], pady=(0, 2)
        )
        self.advice_reliability = self.advice_reliability_section.label
        self.advice_confident_section = _CollapsibleSection(
            self.advice_frame, "Почему модель уверена", app
        )
        self.advice_confident_section.pack(
            fill="x", padx=SPACING["card"], pady=(0, 2)
        )
        self.advice_confident = self.advice_confident_section.label
        self.advice_doubts_section = _CollapsibleSection(
            self.advice_frame, "Почему модель может ошибиться", app
        )
        self.advice_doubts_section.pack(
            fill="x", padx=SPACING["card"], pady=(0, 2)
        )
        self.advice_doubts = self.advice_doubts_section.label
        self.advice_stake_section = _CollapsibleSection(
            self.advice_frame, "Расчёт ставки", app
        )
        self.advice_stake_section.pack(
            fill="x", padx=SPACING["card"], pady=(0, SPACING["card"])
        )
        self.advice_stake_details = self.advice_stake_section.label
        self._advice_probs = {"model": None, "market": None}
        self._advice_wraplength = 600
        self.advice_frame.bind("<Configure>", self._resize_advice_text)

        self.markets_heading = ctk.CTkLabel(
            content,
            text="Другие доступные рынки",
            font=_font(14, "bold"),
            anchor="w",
        )
        self.markets_heading.grid(
            row=6, column=0, columnspan=2, sticky="ew", pady=(0, 6)
        )
        self.odds_sources_note = ctk.CTkLabel(
            content,
            text=(
                "«Лучший кэф» сравнивает все собранные источники линии "
                "(сейчас — ESPN/Sofascore): если источник один, он "
                "совпадает с основным коэффициентом."
            ),
            font=_font(11),
            anchor="w",
            justify="left",
            text_color=app.theme_colors["muted"],
        )
        self.odds_sources_note.grid(
            row=7, column=0, columnspan=2, sticky="ew", pady=(0, 4)
        )
        self.market_frame = ctk.CTkFrame(
            content,
            fg_color=app.theme_colors["table"],
            border_color=app.theme_colors["border"],
            border_width=1,
            corner_radius=RADIUS["card"],
        )
        self.market_frame.grid(
            row=8, column=0, columnspan=2, sticky="ew"
        )
        self.market_frame.grid_columnconfigure(0, weight=1)
        self.market_frame.grid_rowconfigure(0, weight=1)
        self.market_tree = ttk.Treeview(
            self.market_frame,
            columns=("outcome", "odds", "probability", "ev", "hint"),
            show="headings",
            style="Sports.Treeview",
        )
        for column, heading, width in (
            ("outcome", "Исход", 450),
            ("odds", "Коэфф.", 85),
            ("probability", "Вероятность модели", 150),
            ("ev", "EV (%)", 100),
            ("hint", "Подсказка (% / ₽)", 155),
        ):
            self.market_tree.heading(column, text=heading)
            self.market_tree.column(
                column,
                width=width,
                anchor="w" if column == "outcome" else "center",
            )
        scrollbar = ttk.Scrollbar(
            self.market_frame,
            orient="vertical",
            command=self.market_tree.yview,
        )
        self.market_tree.configure(yscrollcommand=scrollbar.set)
        self.market_tree.bind("<<TreeviewSelect>>", self._on_market_select)
        self.market_tree.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        self._configure_market_tree_tags()
        self.empty_markets_label = ctk.CTkLabel(
            content,
            text="Другие рынки не найдены.",
            text_color=app.theme_colors["muted"],
            anchor="w",
        )

        self.widgets = {
            "window": window,
            "title_label": self.title_label,
            "favorite_button": self.favorite_button,
            "secondary_label": self.secondary_label,
            "analysis_frame": self.analysis_frame,
            "history_frame": self.history_frame,
            "history_heading": self.history_heading,
            "apply_history_theme": self._apply_history_theme,
            "missing_event_label": self.missing_event_label,
            "analysis_heading": self.analysis_heading,
            "analysis_label": self.analysis_label,
            "deposit_var": self.deposit_var,
            "deposit_entry": self.deposit_entry,
            "deposit_frame": self.deposit_frame,
            "advice_frame": self.advice_frame,
            "advice_title": self.advice_title,
            "advice_status": self.advice_status,
            "advice_outcome": self.advice_outcome,
            "advice_stake": self.advice_stake,
            "advice_kelly": self.advice_kelly,
            "advice_badges": (
                self.advice_status,
                self.advice_edge,
                self.advice_ev,
            ),
            "advice_note": self.advice_note,
            "apply_advice_theme": self._apply_advice_theme,
            "market_frame": self.market_frame,
            "empty_markets_label": self.empty_markets_label,
            "apply_market_theme": self._configure_market_tree_tags,
            "apply_scroll_theme": self._apply_scroll_theme,
            "muted_labels": (
                self.secondary_label, self.odds_sources_note,
            ),
            "refresh": self.refresh,
        }
        app.event_card_views[self.event_key] = self
        app.open_event_card_widgets[self.event_key] = self.widgets
        # CTkScrollableFrame already routes <MouseWheel> from every inner
        # widget (bind_all) to its canvas; the market tree keeps its own
        # scrolling and must not scroll the card at the same time.
        self._bind_market_tree_wheel()
        self.deposit_var.trace_add("write", self._schedule_refresh)
        self.refresh()

    def _bind_market_tree_wheel(self):
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.market_tree.bind(sequence, self._on_market_tree_wheel)

    def _on_market_tree_wheel(self, event):
        scroll = 0
        if event.num == 4 or getattr(event, "delta", 0) > 0:
            scroll = -1
        elif event.num == 5 or getattr(event, "delta", 0) < 0:
            scroll = 1
        if scroll:
            self.market_tree.yview_scroll(scroll, "units")
        return "break"

    def _apply_scroll_theme(self):
        colors = self.app.theme_colors
        self._scroll_frame.configure(
            scrollbar_button_color=colors["muted"],
            scrollbar_button_hover_color=colors["text"],
        )

    def _configure_market_tree_tags(self):
        """Red/green (and neutral) row colors of the market list."""
        colors = self.app.theme_colors

        def _single(name):
            return colors[name][
                0 if ctk.get_appearance_mode() == "Light" else 1
            ]

        self.market_tree.tag_configure(
            "positive", foreground=_single("positive")
        )
        self.market_tree.tag_configure(
            "negative", foreground=_single("negative")
        )
        self.market_tree.tag_configure(
            "unpriced", foreground=_single("unpriced")
        )
        self.market_tree.tag_configure("model", foreground=_single("accent"))

    def _hex(self, name):
        """Single hex color for tk.Canvas widgets (they reject CTk tuples)."""
        return self.app.theme_colors[name][
            0 if ctk.get_appearance_mode() == "Light" else 1
        ]

    def _cancel_pending_refresh(self):
        if self._pending_refresh is not None:
            self.window.after_cancel(self._pending_refresh)
            self._pending_refresh = None

    def _schedule_refresh(self, *_):
        self._cancel_pending_refresh()
        self._pending_refresh = self.window.after(300, self._run_pending_refresh)

    def _run_pending_refresh(self):
        self._pending_refresh = None
        self.refresh()

    def refresh(self):
        self._cancel_pending_refresh()
        card = self.app.event_cards.get(self.event_key)
        is_missing = card is None
        if is_missing:
            card = self.initial_card
        self.title_label.configure(
            text=(
                f"{display_team_name(card['home_team'])} — "
                f"{display_team_name(card['away_team'])}"
            )
        )
        self.update_favorite_button(card)
        self.secondary_label.configure(
            text=(
                f"{card['league_name']}  ·  "
                f"{format_local_datetime(card['match_date'])}"
            )
        )
        if is_missing:
            self.missing_event_label.configure(
                text="⚠ Событие исчезло из линии после обновления."
            )
            self.missing_event_label.pack(
                fill="x", padx=SPACING["card"],
                pady=(SPACING["control"], 0), before=self.analysis_heading
            )
        else:
            self.missing_event_label.pack_forget()
        self.analysis_label.configure(text=self._analysis_summary(card))
        self._update(card)

    def _choose_main_advice(self, markets):
        if not markets:
            return None
        # The main advice is the market with the highest expected value
        # among the model's bet signals; without any bet signal the best
        # priced market is shown, and only when EV is unavailable
        # everywhere does the Kelly-based choice remain as fallback.
        def ev_key(market):
            ev = market.get("ev")
            return ev if isinstance(ev, (int, float)) else float("-inf")

        bet_markets = [
            market for market in markets
            if "СТАВИТЬ" in (market.get("verdict") or "").upper()
        ]
        if bet_markets:
            return max(bet_markets, key=ev_key)
        priced_markets = [
            market for market in markets if market.get("ev") is not None
        ]
        if priced_markets:
            return max(priced_markets, key=ev_key)
        return max(
            markets,
            key=lambda market: (
                recommended_kelly_fraction(
                    market.get("model_prob"),
                    market.get("odds"),
                    strategy_mode=self.app.settings["strategy_mode"],
                    expected_value=market.get("ev"),
                ),
                market.get("model_prob")
                if market.get("model_prob") is not None else -1,
            ),
        )

    def _analysis_summary(self, card):
        if card is self._analysis_cache_card:
            return self._analysis_cache_summary
        summary = card.get("analysis_summary")
        if not summary:
            summary = generate_match_analysis_summary(
                card["sport"],
                card["home_team"],
                card["away_team"],
                card.get("expected_home_score"),
                card.get("expected_away_score"),
                card.get("markets", []),
                league_name=card.get("league_name"),
                home_record=card.get("home_record"),
                away_record=card.get("away_record"),
            )
        self._analysis_cache_card = card
        self._analysis_cache_summary = summary
        return summary

    def _build_history_column(self, parent, team_name, column):
        frame = ctk.CTkFrame(parent, fg_color="transparent")
        frame.grid(
            row=0, column=column, sticky="nsew",
            padx=(0, 8) if column == 0 else (8, 0),
        )
        heading = ctk.CTkLabel(
            frame,
            text=display_team_name(team_name),
            font=_font(11, "bold"),
            text_color=self.app.theme_colors["text"],
            anchor="w",
        )
        heading.pack(fill="x", pady=(0, 4))
        colors = self.app.theme_colors
        subcard = ctk.CTkFrame(
            frame,
            fg_color=colors["card"],
            border_color=colors["border"],
            border_width=1,
            corner_radius=RADIUS["compact"],
        )
        subcard.pack(fill="both", expand=True)
        self._history_subcards.append(subcard)
        canvas = Canvas(
            subcard,
            width=104,
            height=104,
            highlightthickness=0,
            bd=0,
            background=self._hex("card"),
        )
        canvas.grid(row=0, column=0, padx=(10, 6), pady=10)
        rows = ctk.CTkFrame(subcard, fg_color="transparent")
        rows.grid(row=0, column=1, sticky="w", padx=(0, 10), pady=8)
        side = "home" if column == 0 else "away"
        self._history_donuts.append(
            {"canvas": canvas, "side": side, "matches": []}
        )
        return rows, heading

    @staticmethod
    def _result_for_side(home_score, away_score, team_side):
        if home_score == away_score:
            return "D"
        won = (
            home_score > away_score
            if team_side == "home"
            else away_score > home_score
        )
        return "W" if won else "L"

    @classmethod
    def _history_stats(cls, matches):
        """Return (wins, draws, losses) counts for one team's matches."""
        wins = draws = losses = 0
        for match in matches:
            result = cls._result_for_side(
                match["home_score"], match["away_score"], match["team_side"]
            )
            if result == "W":
                wins += 1
            elif result == "D":
                draws += 1
            else:
                losses += 1
        return wins, draws, losses

    def _update_history_donut(self, side, matches):
        record = next(
            (
                donut for donut in self._history_donuts
                if donut["side"] == side
            ),
            None,
        )
        if record is None:
            return
        record["matches"] = matches
        self._draw_history_donut(record)

    def _draw_history_donut(self, record):
        canvas = record["canvas"]
        canvas.configure(background=self._hex("card"))
        canvas.delete("all")
        wins, draws, losses = self._history_stats(record["matches"])
        total = wins + draws + losses
        size = 104
        ring = 11
        pad = ring // 2 + 2
        bbox = (pad, pad, size - pad, size - pad)
        segments = (
            (wins, self._hex("positive")),
            (draws, self._hex("muted")),
            (losses, self._hex("negative")),
        )
        if total == 0:
            canvas.create_arc(
                bbox, start=0, extent=359, style="arc",
                width=ring, outline=self._hex("border"),
            )
            canvas.create_text(
                size / 2, size / 2, text="—",
                font=(FONT_FAMILY, _tk_font_size(14), "bold"),
                fill=self._hex("muted"),
            )
            return
        start = 90
        for count, color in segments:
            if count == 0:
                continue
            extent = 360 * count / total
            canvas.create_arc(
                bbox, start=start, extent=-extent, style="arc",
                width=ring, outline=color,
            )
            start -= extent
        summary = f"{wins}В-{draws}Н-{losses}П"
        canvas.create_text(
            size / 2, size / 2, text=summary,
            font=(FONT_FAMILY, _tk_font_size(11), "bold"),
            fill=self._hex("text"),
        )

    def _apply_history_theme(self):
        colors = self.app.theme_colors
        self.history_frame.configure(
            fg_color=colors["table"], border_color=colors["border"]
        )
        self.history_heading.configure(text_color=colors["text"])
        self.home_history_heading.configure(text_color=colors["text"])
        self.away_history_heading.configure(text_color=colors["text"])
        self.h2h_heading.configure(text_color=colors["text"])
        for subcard in self._history_subcards:
            subcard.configure(
                fg_color=colors["card"], border_color=colors["border"]
            )
        result_colors = {
            "W": colors["positive"],
            "D": colors["muted"],
            "L": colors["negative"],
        }
        badge_colors = {
            "W": (colors["positive"], colors["positive_badge"]),
            "D": (colors["muted"], colors["unpriced_badge"]),
            "L": (colors["negative"], colors["negative_badge"]),
        }
        for date_label, score_label, badge_label, result in (
            self._recent_rows
        ):
            date_label.configure(text_color=colors["muted"])
            score_label.configure(text_color=colors["text"])
            text_color, background = badge_colors[result]
            badge_label.configure(
                text_color=text_color, fg_color=background
            )
        for record in self._history_donuts:
            self._draw_history_donut(record)
        for label, result in self._history_row_labels:
            label.configure(text_color=result_colors[result])
        for label in self._history_muted_labels:
            label.configure(text_color=colors["muted"])
        if self._history_error_label is not None:
            self._history_error_label.configure(text_color=colors["negative"])

    def set_team_history(self, history, error=None):
        if self._history_error_label is not None:
            self._history_error_label.destroy()
            self._history_error_label = None
        if getattr(self, "_history_notice_label", None) is not None:
            self._history_notice_label.destroy()
            self._history_notice_label = None
        for frame in (
            self.home_history_column,
            self.away_history_column,
            self.h2h_rows_frame,
        ):
            for child in frame.winfo_children():
                child.destroy()
        self._history_row_labels.clear()
        self._history_muted_labels.clear()
        self._recent_rows.clear()

        if error is not None:
            self._history_error_label = ctk.CTkLabel(
                self.history_columns,
                text=f"Не удалось загрузить историю матчей: {error}",
                font=_font(11),
                text_color=self.app.theme_colors["negative"],
                anchor="w",
            )
            self._history_error_label.grid(
                row=1, column=0, columnspan=2, sticky="ew"
            )
            return

        self._render_recent_matches(
            self.home_history_column, history["home_recent"], "home"
        )
        self._render_recent_matches(
            self.away_history_column, history["away_recent"], "away"
        )
        # Честная причина: откуда история и почему её может быть
        # меньше запрошенной (данные источников, а не выдумка).
        notice = history.get("notice") if isinstance(history, dict) else None
        if notice:
            self._history_notice_label = ctk.CTkLabel(
                self.history_columns,
                text=notice,
                font=_font(10),
                text_color=self.app.theme_colors["muted"],
                anchor="w",
                wraplength=520,
                justify="left",
            )
            self._history_notice_label.grid(
                row=2, column=0, columnspan=2, sticky="ew", pady=(4, 0)
            )
            self._history_muted_labels.append(
                self._history_notice_label
            )
        self._update_history_donut("home", history["home_recent"])
        self._update_history_donut("away", history["away_recent"])
        head_to_head = history["head_to_head"]
        if head_to_head:
            self.h2h_frame.pack(
                fill="x", padx=SPACING["card"], pady=(0, SPACING["card"])
            )
            self._render_head_to_head(head_to_head)
        else:
            self.h2h_frame.pack_forget()
        self._apply_history_theme()

    def _render_recent_matches(self, parent, matches, side):
        # A fight has no meaningful "score": the 1:0/0:1 winner flag from
        # the results feed is replaced by the W/L badge alone.
        is_fight = self.card_sport in {"ufc", "mma"}
        for match in matches:
            result = self._result_for_side(
                match["home_score"], match["away_score"], match["team_side"]
            )
            opponent = (
                match["away_team"] if match["team_side"] == "home"
                else match["home_team"]
            )
            if is_fight:
                score = ""
            elif match["team_side"] == "home":
                score = f"{match['home_score']}:{match['away_score']}"
            else:
                score = f"{match['away_score']}:{match['home_score']}"
            self._add_recent_match_row(
                parent,
                format_local_datetime(match["match_date"]),
                display_team_name(opponent),
                score,
                result,
            )
        if not matches:
            label = ctk.CTkLabel(
                parent,
                text="Нет сыгранных матчей.",
                font=_font(11),
                text_color=self.app.theme_colors["muted"],
                anchor="w",
            )
            label.pack(fill="x")
            self._history_muted_labels.append(label)

    def _add_recent_match_row(self, parent, date_text, opponent, score, result):
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", pady=1)
        date_label = ctk.CTkLabel(
            row,
            text=date_text,
            font=_font(10),
            text_color=self.app.theme_colors["muted"],
            anchor="w",
            width=86,
        )
        date_label.pack(side="left")
        opponent_label = ctk.CTkLabel(
            row,
            text=opponent,
            font=_font(11),
            text_color=self.app.theme_colors["text"],
            anchor="w",
        )
        opponent_label.pack(side="left", fill="x", expand=True)
        score_label = ctk.CTkLabel(
            row,
            text=score,
            font=_font(11, "bold"),
            text_color=self.app.theme_colors["text"],
            anchor="e",
        )
        score_label.pack(side="left", padx=(6, 5))
        badge_colors = {
            "W": (
                self.app.theme_colors["positive"],
                self.app.theme_colors["positive_badge"],
            ),
            "D": (
                self.app.theme_colors["muted"],
                self.app.theme_colors["unpriced_badge"],
            ),
            "L": (
                self.app.theme_colors["negative"],
                self.app.theme_colors["negative_badge"],
            ),
        }
        text_color, background = badge_colors[result]
        badge_label = ctk.CTkLabel(
            row,
            text=RESULT_LABELS.get(result, result),
            font=_font(10, "bold"),
            text_color=text_color,
            fg_color=background,
            corner_radius=RADIUS["flat"],
            width=26,
            height=20,
        )
        badge_label.pack(side="right")
        self._recent_rows.append(
            (date_label, score_label, badge_label, result)
        )

    def _render_head_to_head(self, matches):
        for match in matches:
            home_side = "home" if match["home_team_is_home"] else "away"
            result = self._result_for_side(
                match["home_score"], match["away_score"], home_side
            )
            self._add_history_row(
                self.h2h_rows_frame,
                (
                    f"{format_local_datetime(match['match_date'])}  "
                    f"{display_team_name(match['home_team'])} "
                    f"{match['home_score']}:{match['away_score']} "
                    f"{display_team_name(match['away_team'])}  "
                    f"{RESULT_LABELS.get(result, result)}"
                ),
                result,
            )

    def _add_history_row(self, parent, text, result):
        label = ctk.CTkLabel(
            parent,
            text=text,
            font=_font(11),
            text_color=self.app.theme_colors["muted"],
            anchor="w",
        )
        label.pack(fill="x")
        self._history_row_labels.append((label, result))

    def update_favorite_button(self, card=None):
        card = card or self.app.event_cards.get(
            self.event_key, self.initial_card
        )
        key = favorite_match_key(
            card["sport"],
            card["match_date"],
            card["home_team"],
            card["away_team"],
        )
        is_favorite = key in self.app.favorites
        self.favorite_button.configure(
            text="★ В избранном" if is_favorite else "☆ В избранное",
            text_color=(
                self.app.theme_colors["favorite"]
                if is_favorite else self.app.theme_colors["text"]
            ),
        )

    def _toggle_favorite(self):
        card = self.app.event_cards.get(self.event_key, self.initial_card)
        self.app._toggle_favorite_match(card)

    def _resize_analysis_text(self, event):
        wraplength = max(280, event.width - 28)
        if wraplength == self._analysis_wraplength:
            return
        self._analysis_wraplength = wraplength
        self.analysis_label.configure(wraplength=wraplength)

    def _resize_advice_text(self, event):
        wraplength = max(280, event.width - 28)
        if wraplength == self._advice_wraplength:
            return
        self._advice_wraplength = wraplength
        self.advice_outcome.configure(wraplength=wraplength)
        self.advice_stake.configure(wraplength=wraplength)
        self.advice_note.configure(wraplength=wraplength)
        for section in (
            self.advice_factors_section,
            self.advice_reliability_section,
            self.advice_confident_section,
            self.advice_doubts_section,
            self.advice_stake_section,
        ):
            section.label.configure(wraplength=max(240, wraplength - 40))

    @staticmethod
    def _parse_deposit(value):
        try:
            deposit = float(value.strip().replace(" ", "").replace(",", "."))
        except (AttributeError, ValueError):
            return None
        if not math.isfinite(deposit) or deposit < 0:
            return None
        return deposit

    @staticmethod
    def _format_rubles(amount):
        return f"{amount:,.0f}".replace(",", " ") + " ₽"

    @staticmethod
    def _market_key(market):
        return (
            market.get("market_type"),
            market.get("market_line"),
            market.get("selection"),
            market.get("bookmaker"),
        )

    def _on_market_select(self, _event=None):
        if self._updating_market_tree:
            return
        selected_items = self.market_tree.selection()
        if not selected_items:
            return
        market = self._market_by_item.get(selected_items[0])
        if market is None:
            return
        self._selected_market_key = self._market_key(market)
        self._update_advice(
            market,
            self._parse_deposit(self.deposit_var.get()),
        )

    def _advice_card_context(self):
        """Card dict feeding the advice (sport/teams); safe on fake apps."""
        event_cards = getattr(self.app, "event_cards", None)
        card = (
            event_cards.get(self.event_key)
            if isinstance(event_cards, dict) else None
        )
        if card is None:
            card = getattr(self, "initial_card", None) or {}
        return card

    def _update_advice(self, market, deposit):
        card = self._advice_card_context()
        try:
            advice = build_main_advice(
                [market] if market is not None else [],
                focus_market=market,
                sport=card.get("sport"),
                home_team=card.get("home_team") or "",
                away_team=card.get("away_team") or "",
                strategy_mode=self.app.settings["strategy_mode"],
                deposit=deposit,
                risk_snapshot=card.get("risk_snapshot"),
                fixture_key=(
                    card.get("sport"),
                    str(self.event_key[1])
                    if getattr(self, "event_key", None) else None,
                ),
                league=card.get("league_name"),
            )
        except Exception:
            # Совет не должен ломать карточку: при любом сбое слоя
            # расчётов показываем честное «нет совета».
            advice = None
        self._render_advice(advice)

    def _render_advice(self, advice):
        if advice is None:
            advice = {
                "status": ADVICE_STATUS_NO_BET,
                "reason": "Не удалось рассчитать совет модели.",
                "outcome": None,
            }
        status = advice.get("status") or ADVICE_STATUS_NO_BET
        is_model_line = bool(advice.get("is_model_line"))
        if status == ADVICE_STATUS_VALUE:
            self._advice_status_tag = "positive"
        elif status == ADVICE_STATUS_WAITING:
            self._advice_status_tag = "model" if is_model_line else "waiting"
        else:
            self._advice_status_tag = "negative"
        self._advice_ev_positive = (
            status == ADVICE_STATUS_VALUE
            and advice.get("ev") is not None
            and advice["ev"] > 0
        )
        self.advice_status.configure(text=status)
        self.advice_outcome.configure(
            text=advice.get("outcome") or "Нет доступных прогнозов."
        )
        self.advice_win_condition.configure(
            text=advice.get("win_condition") or ""
        )
        model_prob = advice.get("model_prob")
        market_prob = advice.get("market_prob")
        self._advice_probs = {"model": model_prob, "market": market_prob}
        self.advice_prob_model.configure(
            text=(
                f"Модель  {model_prob * 100:.1f}%"
                if model_prob is not None else "Модель  —"
            )
        )
        self.advice_prob_market.configure(
            text=(
                f"Рынок (без маржи)  {market_prob * 100:.1f}%"
                if market_prob is not None else "Рынок (без маржи)  —"
            )
        )
        # Полосы вероятностей плавно «наливаются» при обновлении совета.
        self._animate_probability_bar()
        edge_pp = advice.get("edge_pp")
        self.advice_edge.configure(
            text=f"{edge_pp:+.1f} п.п." if edge_pp is not None else "п.п.  —",
            text_color=(
                self.app.theme_colors["positive"]
                if edge_pp is not None and edge_pp > 0
                else self.app.theme_colors["muted"]
            ),
        )
        ev = advice.get("ev")
        self.advice_ev.configure(
            text=(
                f"EV  {ev * 100:+.1f}%"
                if ev is not None else "EV  —"
            ),
            text_color=(
                self.app.theme_colors["positive"]
                if ev is not None and ev > 0 else self.app.theme_colors["muted"]
            ),
        )
        self.advice_ev_explanation.configure(
            text=advice.get("ev_explanation") or ""
        )
        stake_percent = advice.get("stake_percent") or 0.0
        stake_amount = advice.get("stake_amount")
        if stake_amount is not None and stake_amount > 0:
            stake_text = (
                f"Рекомендуемая ставка: {self._format_rubles(stake_amount)} "
                f"({stake_percent:.2f}% от банка)"
            )
        elif stake_percent > 0:
            stake_text = (
                f"Рекомендуемая ставка: {stake_percent:.2f}% от банка "
                "(сумма —)"
            )
        else:
            stake_text = "Ставка не рекомендуется"
        self.advice_stake.configure(text=stake_text)
        multiplier = advice.get("kelly_multiplier")
        cap = advice.get("kelly_cap_fraction")
        full_kelly = advice.get("full_kelly_fraction")
        kelly_parts = ["Kelly стратегии:"]
        if full_kelly is not None:
            kelly_parts.append(f"полный {full_kelly * 100:.2f}%")
        if multiplier is not None:
            kelly_parts.append(f"{multiplier:g}×")
        if cap is not None:
            kelly_parts.append(f"лимит {cap * 100:.2f}%")
        self.advice_kelly.configure(
            text="  ·  ".join(kelly_parts) if len(kelly_parts) > 1 else ""
        )
        note = advice.get("reason") or ""
        if is_model_line:
            note = (
                "Показана линия модели (fair odds): линия букмекера "
                "недоступна, поэтому EV не рассчитывается. "
                + note
            ).strip()
        deposit = advice.get("deposit")
        if deposit is None:
            note += " Укажите корректный депозит."
        self.advice_note.configure(text=note.strip())
        self.advice_factors_section.label.configure(
            text="\n".join(
                f"•  {factor}" for factor in advice.get("factors") or []
            )
            or "Числовых факторов расчёта недостаточно."
        )
        self.advice_reliability_section.label.configure(
            text=self._format_reliability(advice)
        )
        self.advice_confident_section.label.configure(
            text=self._format_confidence_reasons(advice)
        )
        self.advice_doubts_section.label.configure(
            text=self._format_model_doubts(advice)
        )
        self.advice_stake_section.label.configure(
            text=self._format_stake_details(advice)
        )
        self._apply_advice_theme()

    @staticmethod
    def _format_reliability(advice):
        lines = []
        sample_count = advice.get("sample_count")
        lines.append(
            f"Завершённых наблюдений по рынку: {sample_count}"
            if sample_count is not None
            else "Завершённых наблюдений по рынку: нет данных"
        )
        brier = advice.get("brier")
        lines.append(
            f"Brier Score: {brier:.4f}"
            if brier is not None else "Brier Score: —"
        )
        ece = advice.get("ece")
        lines.append(f"ECE: {ece:.4f}" if ece is not None else "ECE: —")
        lines.append(
            "Калибровка: "
            + (advice.get("calibration_status") or "нет данных")
        )
        uncertainty = advice.get("uncertainty_pp")
        if uncertainty is not None:
            lines.append(
                f"Неопределённость вероятности (95%): ±{uncertainty:.1f} п.п."
            )
        else:
            lines.append(
                "Неопределённость вероятности: недостаточно данных"
            )
        confidence = advice.get("confidence")
        lines.append(
            f"Уровень подтверждённости: {confidence}"
            if confidence
            else "Уровень подтверждённости: не определён"
        )
        lines.append(
            "Уровень подтверждённости — это качество данных и калибровки, "
            "а не гарантия прохода ставки."
        )
        return "\n".join(lines)

    @staticmethod
    def _format_confidence_reasons(advice):
        """Блок «Почему модель уверена»: только пройденные проверки."""
        lines = [f"•  {check}" for check in advice.get("admission_checks") or []]
        if advice.get("edge_confirmed"):
            lines.append(
                "•  Перевес больше неопределённости оценки (переживает "
                "статистический шум)."
            )
        if not lines:
            lines.append(
                "•  Ни одна проверка допуска пока не пройдена полностью."
            )
        return "\n".join(lines)

    def _format_model_doubts(self, advice):
        """Блок «Почему модель может ошибиться»: реальные ограничения."""
        lines = []
        for reason in advice.get("rejection_reasons") or []:
            lines.append(f"•  {reason}")
        uncertainty = advice.get("uncertainty_pp")
        if uncertainty is not None:
            lines.append(
                f"•  Оценка вероятности имеет интервал ±{uncertainty:.1f} п.п. "
                "— реальный перевес может быть меньше."
            )
        else:
            lines.append(
                "•  Неопределённость оценки не рассчитана (мало данных)."
            )
        for note in advice.get("risk_notes") or []:
            lines.append(f"•  {note}")
        market_quality = advice.get("market_quality") or {}
        quality_status = advice.get("market_quality_status")
        if quality_status and quality_status != "ok":
            lines.append(
                "•  Качество рынка: "
                + (market_quality.get("reason") or quality_status)
            )
        if advice.get("odds_stale"):
            lines.append("•  Коэффициент букмекера устарел.")
        if not lines:
            lines.append("•  Явных ограничений не обнаружено.")
        return "\n".join(lines)

    def _format_stake_details(self, advice):
        lines = []
        deposit = advice.get("deposit")
        lines.append(
            f"Банк (депозит): {self._format_rubles(deposit)}"
            if deposit is not None else "Банк (депозит): не указан"
        )
        full_kelly = advice.get("full_kelly_fraction")
        lines.append(
            f"Полный Kelly: {full_kelly * 100:.2f}%"
            if full_kelly is not None else "Полный Kelly: —"
        )
        multiplier = advice.get("kelly_multiplier")
        if multiplier is not None:
            lines.append(f"Доля Kelly стратегии: {multiplier:g}×")
        cap = advice.get("kelly_cap_fraction")
        if cap is not None:
            lines.append(f"Верхнее ограничение (cap): {cap * 100:.2f}%")
        stake_percent = advice.get("stake_percent") or 0.0
        stake_amount = advice.get("stake_amount")
        if stake_amount is not None and stake_amount > 0:
            lines.append(
                f"Итоговая ставка: {self._format_rubles(stake_amount)} "
                f"({stake_percent:.2f}% от банка)"
            )
        else:
            lines.append(
                f"Итоговая ставка: 0 ₽ ({stake_percent:.2f}% от банка)"
            )
        return "\n".join(lines)

    def _draw_probability_bar(self, fill_factor=1.0):
        """Компактная шкала: полоса модели над полосой рынка без маржи.

        ``fill_factor`` в [0, 1] — прогресс анимации заполнения.
        """
        canvas = getattr(self, "advice_prob_canvas", None)
        if canvas is None:
            return
        canvas.configure(background=self._hex("card"))
        canvas.delete("all")
        width = canvas.winfo_width()
        if width <= 2:
            width = 180
        height = 30
        bar_height = 9
        model_prob = self._advice_probs.get("model")
        market_prob = self._advice_probs.get("market")
        if model_prob is None and market_prob is None:
            canvas.create_text(
                width / 2,
                height / 2,
                text="Вероятности недоступны",
                font=(FONT_FAMILY, _tk_font_size(10)),
                fill=self._hex("muted"),
            )
            return
        track = self._hex("unpriced_badge")
        for row, (probability, color) in enumerate((
            (model_prob, "accent"),
            (market_prob, "muted"),
        )):
            y0 = row * (bar_height + 6) + 3
            canvas.create_rectangle(
                0, y0, width, y0 + bar_height, fill=track, width=0
            )
            if probability is None:
                continue
            filled = max(
                2, min(width, float(probability) * width * fill_factor)
            )
            canvas.create_rectangle(
                0, y0, filled, y0 + bar_height,
                fill=self._hex(color), width=0,
            )

    def _animate_probability_bar(self):
        """Плавное заполнение полос вероятностей (350 мс, ease-out)."""
        window = getattr(self, "window", None)
        if window is None:
            self._draw_probability_bar()
            return
        self._bar_fill_factor = 0.0
        ui_animations.animate_progress(
            window, duration_ms=350, steps=10,
            update=self._draw_probability_bar,
        )

    def _apply_advice_theme(self):
        colors = self.app.theme_colors
        status_colors = {
            "positive": (
                colors["positive"],
                colors["positive_badge"],
                colors["hero"],
                colors["hero_border"],
            ),
            "negative": (
                colors["negative"],
                colors["negative_badge"],
                colors["table"],
                colors["border"],
            ),
            "unpriced": (
                colors["unpriced"],
                colors["unpriced_badge"],
                colors["table"],
                colors["border"],
            ),
            "model": (
                colors["accent"],
                colors["unpriced_badge"],
                colors["table"],
                colors["border"],
            ),
            "waiting": (
                colors["warning"],
                colors["unpriced_badge"],
                colors["table"],
                colors["border"],
            ),
        }
        (
            status_color,
            status_background,
            advice_background,
            advice_border,
        ) = status_colors.get(
            self._advice_status_tag, status_colors["unpriced"]
        )
        self.advice_status.configure(
            fg_color=status_background,
            text_color=status_color,
        )
        self.advice_frame.configure(
            fg_color=advice_background,
            border_color=advice_border,
        )
        advice_text = (
            colors["hero_text"]
            if self._advice_status_tag == "positive" else colors["text"]
        )
        self.advice_title.configure(text_color=advice_text)
        self.advice_outcome.configure(text_color=advice_text)
        self.advice_stake.configure(text_color=advice_text)
        self.advice_win_condition.configure(text_color=colors["muted"])
        self.advice_prob_model.configure(text_color=colors["text"])
        self.advice_prob_market.configure(text_color=colors["text"])
        self.advice_edge.configure(
            fg_color=colors["card"],
            text_color=(
                colors["positive"]
                if self._advice_ev_positive else colors["muted"]
            ),
        )
        self.advice_ev.configure(fg_color=colors["card"])
        self.advice_ev.configure(
            text_color=(
                colors["positive"]
                if self._advice_ev_positive else colors["muted"]
            )
        )
        self.advice_ev_explanation.configure(text_color=colors["muted"])
        self.advice_kelly.configure(text_color=colors["muted"])
        self.advice_note.configure(text_color=colors["muted"])
        for section in (
            self.advice_factors_section,
            self.advice_reliability_section,
            self.advice_confident_section,
            self.advice_doubts_section,
            self.advice_stake_section,
        ):
            section.apply_theme(colors)
        self._draw_probability_bar()

    def _update(self, card):
        deposit = self._parse_deposit(self.deposit_var.get())
        markets = card["markets"]
        main_market = self._choose_main_advice(markets)
        selected_market = next(
            (
                market for market in markets
                if self._market_key(market) == self._selected_market_key
            ),
            main_market,
        )
        self._selected_market_key = (
            self._market_key(selected_market)
            if selected_market is not None else None
        )
        self._update_advice(selected_market, deposit)

        self._updating_market_tree = True
        selected_item = None
        scroll_position = self.market_tree.yview()
        try:
            items_by_key = {
                self._market_key(market): item
                for item, market in self._market_by_item.items()
            }
            updated_items = {}
            desired_order = []
            for market in markets:
                if market is main_market:
                    continue
                probability = market.get("model_prob")
                odds = market.get("odds")
                ev = market.get("ev")
                fraction = recommended_kelly_fraction(
                    probability,
                    odds,
                    strategy_mode=self.app.settings["strategy_mode"],
                    expected_value=ev,
                )
                amount = deposit * fraction if deposit is not None else None
                outcome_text = market.get("outcome", "—")
                suffix = _best_odds_suffix(market, odds)
                if suffix:
                    outcome_text = f"{outcome_text}{suffix}"
                movement = _movement_suffix(market, odds)
                if movement:
                    outcome_text = f"{outcome_text}{movement}"
                values = (
                    outcome_text,
                    f"{odds:.2f}" if odds is not None else "—",
                    f"{probability * 100:.1f}%"
                    if probability is not None else "—",
                    f"{ev * 100:+.1f}%" if ev is not None else "—",
                    (
                        f"{fraction * 100:.2f}% / "
                        f"{self._format_rubles(amount)}"
                        if amount is not None else f"{fraction * 100:.2f}% / —"
                    ),
                )
                market_key = self._market_key(market)
                status_tag = (
                    market.get("status_tag")
                    or verdict_status_tag(market.get("verdict"), odds)
                )
                item = items_by_key.pop(market_key, None)
                if item is None:
                    item = self.market_tree.insert(
                        "", "end", values=values, tags=(status_tag,)
                    )
                else:
                    if tuple(self.market_tree.item(item, "values")) != values:
                        self.market_tree.item(item, values=values)
                    if tuple(self.market_tree.item(item, "tags") or ()) != (
                        status_tag,
                    ):
                        self.market_tree.item(item, tags=(status_tag,))
                desired_order.append(item)
                updated_items[item] = market
                if self._market_key(market) == self._selected_market_key:
                    selected_item = item
            for item in items_by_key.values():
                self.market_tree.delete(item)
            for index, item in enumerate(desired_order):
                if self.market_tree.index(item) != index:
                    self.market_tree.move(item, "", index)
            self._market_by_item = updated_items
            if selected_item is not None:
                self.market_tree.selection_set(selected_item)
                self.market_tree.focus(selected_item)
            if scroll_position:
                self.market_tree.yview_moveto(scroll_position[0])
        finally:
            self._updating_market_tree = False
        if self.market_tree.get_children():
            self.empty_markets_label.grid_forget()
        else:
            self.empty_markets_label.grid(
                row=8, column=0, sticky="w", padx=4, pady=(5, 0)
            )
