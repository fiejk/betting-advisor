import customtkinter as ctk
import logging
import sys
import tkinter as tk
from pathlib import Path


THEME_LABELS = {"light": "Светлая", "dark": "Тёмная"}
THEME_MODE_BY_LABEL = {
    label: mode for mode, label in THEME_LABELS.items()
}
THEME_COLORS = {
    "main": ("#F4F6FA", "#0D1017"),
    "sidebar": ("#FFFFFF", "#0D1017"),
    "toolbar": ("#FFFFFF", "#141822"),
    "table": ("#FFFFFF", "#141822"),
    "table_header": ("#F8FAFC", "#1A1F2B"),
    "text": ("#172033", "#F1F5F9"),
    "muted": ("#64748B", "#94A3B8"),
    "hover": ("#EEF4FF", "#1D2637"),
    "selected": ("#DBEAFE", "#1E3A5F"),
    "card": ("#FFFFFF", "#141822"),
    "border": ("#E2E8F0", "#232A3B"),
    "accent": ("#2563EB", "#3B82F6"),
    "accent_hover": ("#1D4ED8", "#2563EB"),
    "hero": ("#ECFDF5", "#112A25"),
    "hero_border": ("#A7F3D0", "#10B981"),
    "hero_text": ("#047857", "#34D399"),
    "positive": ("#059669", "#10B981"),
    "positive_badge": ("#D1FAE5", "#12352B"),
    "negative": ("#DC2626", "#F87171"),
    "negative_badge": ("#FEE2E2", "#3B2028"),
    "unpriced": ("#64748B", "#94A3B8"),
    "unpriced_badge": ("#E2E8F0", "#252A35"),
    "favorite": ("#B7791F", "#FBBF24"),
    "warning": ("#B45309", "#F59E0B"),
}

RADIUS = {
    "flat": 0,
    "compact": 8,
    "control": 10,
    "card": 12,
}
SPACING = {
    "tight": 4,
    "compact": 8,
    "badge": 10,
    "control": 12,
    "card": 16,
    "section": 20,
    "shell": 24,
}

FONT_FAMILY = "Segoe UI"
TREE_FONT_SIZE = 13
TREE_HEADING_FONT_SIZE = 11
TREE_ROW_HEIGHT_PX = 36
BASE_TK_SCALING = 96 / 72


def _tk_font_size(size_px):
    """Map DESIGN.md font sizes to Tk point units 1:1.

    The 72/96 conversion shrank every font by ~25% and was reported as
    too small by users, so sizes are used as points directly (the size
    the UI had before ui_theme.py existed).
    """
    return max(1, int(size_px))


_font_cache = {}


def _font(size=13, weight="normal"):
    """Shared CTkFont per (size, weight); fonts are never reconfigured."""
    key = (size, weight)
    font = _font_cache.get(key)
    if font is None:
        font = ctk.CTkFont(
            family=FONT_FAMILY,
            size=_tk_font_size(size),
            weight=weight,
        )
        _font_cache[key] = font
    return font


def _ttk_font(size=TREE_FONT_SIZE, weight=None):
    """Plain font tuple for ttk widgets (Treeview and its headings)."""
    if weight is None:
        return (FONT_FAMILY, _tk_font_size(size))
    return (FONT_FAMILY, _tk_font_size(size), weight)


def _theme_color(name, theme):
    return THEME_COLORS[name][0 if theme == "light" else 1]


def tree_row_height(widget, base_height_px=TREE_ROW_HEIGHT_PX):
    """Scale a 96-DPI logical row height using Tk's current DPI scaling."""
    tk_scaling = float(widget.tk.call("tk", "scaling"))
    return max(1, round(base_height_px * tk_scaling / BASE_TK_SCALING))


def _icon_base():
    """Каталог assets внутри сборки PyInstaller или рядом с исходниками.

    Внутри сборки PyInstaller файлы распаковываются во временный каталог
    ``sys._MEIPASS`` (см. ``datas`` в build_exe.spec), вне сборки они лежат
    рядом с исходниками в ``assets/``.
    """
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", "")) or (
            Path(sys.executable).resolve().parent
        )
    else:
        base = Path(__file__).resolve().parent
    return base / "assets"


def app_icon_path():
    """Путь к .ico-иконке (Windows: iconbitmap)."""
    return _icon_base() / "app_icon.ico"


def app_icon_png_path():
    """Путь к PNG-иконке (macOS и Linux: iconphoto)."""
    return _icon_base() / "app_icon.png"


def apply_window_icon(window):
    """Best-effort установка иконки окна: сбой не должен мешать запуску.

    Windows использует iconbitmap с assets/app_icon.ico; на macOS и Linux
    .ico не поддерживается, поэтому окну назначается assets/app_icon.png
    через iconphoto.
    """
    try:
        if sys.platform == "win32":
            path = app_icon_path()
            if path.is_file():
                window.iconbitmap(str(path))
        else:
            path = app_icon_png_path()
            if path.is_file():
                window.iconphoto(True, tk.PhotoImage(file=str(path)))
    except Exception:
        logging.getLogger(__name__).debug(
            "Не удалось установить иконку окна", exc_info=True
        )
