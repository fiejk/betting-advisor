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
    "main": ("#F4F6FB", "#0B0D14"),
    "sidebar": ("#FFFFFF", "#11131E"),
    "toolbar": ("#FFFFFF", "#161926"),
    "table": ("#FFFFFF", "#161926"),
    "table_header": ("#F8FAFC", "#161926"),
    "text": ("#172033", "#F1F5F9"),
    "muted": ("#64748B", "#94A3B8"),
    "faint": ("#94A3B8", "#64748B"),
    "hover": ("#EEF2FF", "#1E2233"),
    "selected": ("#DBEAFE", "#1E2233"),
    "card": ("#FFFFFF", "#161926"),
    "border": ("#E2E8F0", "#23273A"),
    "accent": ("#5B5CE6", "#5B5CE6"),
    "accent_hover": ("#6E6FF5", "#6E6FF5"),
    "hero": ("#ECFDF5", "#0F2922"),
    "hero_border": ("#A7F3D0", "#10B981"),
    "hero_text": ("#047857", "#34D399"),
    "positive": ("#059669", "#34D399"),
    "positive_badge": ("#D1FAE5", "#0F2922"),
    "negative": ("#E11D48", "#FB7185"),
    "negative_badge": ("#FFE4E6", "#2A151D"),
    "negative_border": ("#FDA4AF", "#E11D48"),
    "unpriced": ("#B45309", "#FBBF24"),
    "unpriced_badge": ("#FEF3C7", "#292111"),
    "warning_border": ("#FCD34D", "#D97706"),
    "favorite": ("#B7791F", "#FBBF24"),
    "warning": ("#B45309", "#FBBF24"),
}

RADIUS = {
    "flat": 0,
    "compact": 8,
    "control": 10,
    "card": 12,
    "kpi": 14,
    "pill": 16,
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

# Приоритет гротесков для интерфейса: первый установленный в системе.
UI_FONT_CANDIDATES = (
    "Inter", "SF Pro Display", "Segoe UI", "Helvetica Neue",
)
# Моноширинные для числовых колонок таблицы и коэффициентов.
MONO_FONT_CANDIDATES = (
    "Cascadia Mono", "Consolas", "Menlo", "DejaVu Sans Mono",
    "Courier New",
)

FONT_FAMILY = "Segoe UI"
MONO_FONT_FAMILY = "Consolas"
TREE_FONT_SIZE = 12
TREE_HEADING_FONT_SIZE = 11
TREE_ROW_HEIGHT_PX = 42
BASE_TK_SCALING = 96 / 72

_fonts_resolved = False
_font_cache = {}


def resolve_fonts(root):
    """Выбрать установленные шрифты по реестру Tk (один раз за сессию).

    Требует живого корневого окна; до первого вызова используются
    безопасные значения по умолчанию (Segoe UI / Consolas).
    """
    global FONT_FAMILY, MONO_FONT_FAMILY, _fonts_resolved
    if _fonts_resolved:
        return
    try:
        import tkinter.font as tkfont

        installed = set(tkfont.families(root))
    except (tk.TclError, AttributeError):
        return
    if sys.platform == "darwin":
        ui_candidates = UI_FONT_CANDIDATES
    else:
        ui_candidates = ("Segoe UI",) + tuple(
            family for family in UI_FONT_CANDIDATES if family != "Segoe UI"
        )
    for family in ui_candidates:
        if family in installed:
            FONT_FAMILY = family
            break
    for family in MONO_FONT_CANDIDATES:
        if family in installed:
            MONO_FONT_FAMILY = family
            break
    _fonts_resolved = True
    _font_cache.clear()


def _tk_font_size(size_px):
    """Map DESIGN.md font sizes to Tk point units 1:1.

    The 72/96 conversion shrank every font by ~25% and was reported as
    too small by users, so sizes are used as points directly (the size
    the UI had before ui_theme.py existed).
    """
    return max(1, int(size_px))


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


def mono_font(size=TREE_FONT_SIZE, weight="normal"):
    """CTkFont моноширинным шрифтом: числа KPI, коэффициенты карточки."""
    key = ("mono", size, weight)
    font = _font_cache.get(key)
    if font is None:
        font = ctk.CTkFont(
            family=MONO_FONT_FAMILY,
            size=_tk_font_size(size),
            weight=weight,
        )
        _font_cache[key] = font
    return font


def _ttk_font(size=TREE_FONT_SIZE, weight=None):
    """Plain font tuple for ttk widgets (Treeview and its headings).

    Tk не умеет задавать шрифт отдельной колонке Treeview, поэтому
    числовые колонки выравниваются по центру, а моноширинный шрифт
    (MONO_FONT_FAMILY) применяется к числовым меткам карточки события
    и KPI-значениям.
    """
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
